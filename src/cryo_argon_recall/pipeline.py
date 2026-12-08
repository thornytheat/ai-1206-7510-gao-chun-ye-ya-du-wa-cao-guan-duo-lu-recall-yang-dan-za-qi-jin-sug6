"""End-to-end orchestration pipeline linking all eight liquid argon recall and gating services."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .argon_eval_suite import ArgonEvalSuiteService, EvalQueryCase
from .argon_policy_vault import (
    ArgonPolicyVaultService,
    PolicyPublishRequest,
    PolicyRollbackRequest,
)
from .argon_req_lexer import ArgonReqLexerService
from .cryo_audit_ledger import CryoAuditLedgerService
from .cryo_tank_recall import (
    CryoTankRecallService,
    RecallChannelWeights,
    RecallQueryProfile,
    TankCandidate,
)
from .impurity_permit_gate import (
    ImpurityPermitGateService,
    InspectionCertificate,
    PolicyLimits,
    TankComplianceInput,
)
from .permit_wal_db import PermitWalDb
from .tank_quota_alloc import BayDemandSpec, TankQuotaAllocService
from .vapor_ips_ranker import RankCandidateInput, VaporIpsRankerService


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


class CryoArgonOrchestrator:
    """Wires the 8 independent domain subpackages and SQLite WAL store into a cohesive pipeline."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = default_repo_root()
        resolved_db = db_path or os.environ.get("CRYO_ARGON_DB_PATH") or ":memory:"
        resolved_policy = Path(
            policy_path or os.environ.get("CRYO_ARGON_POLICY_PATH") or (root / "configs" / "argon_policy.json")
        )
        resolved_seed = Path(
            seed_path or os.environ.get("CRYO_ARGON_SEED_PATH") or (root / "configs" / "cryo_tanks_seed.json")
        )

        self.db = PermitWalDb(resolved_db)
        self.vault = ArgonPolicyVaultService.from_config_file(self.db, resolved_policy)
        active = self.vault.get_active_policy()

        self.lexer = ArgonReqLexerService()
        self.recaller = CryoTankRecallService(
            weights=RecallChannelWeights(
                purity=active.channel_weights.get("purity", 0.45),
                route=active.channel_weights.get("route", 0.30),
                boiloff=active.channel_weights.get("boiloff", 0.25),
                rrf_k=active.rrf_k,
            )
        )
        self.gate = ImpurityPermitGateService(active_config_hash=active.config_hash)
        self.ranker = VaporIpsRankerService(
            active_config_hash=active.config_hash,
            min_propensity=active.min_propensity,
        )
        self.allocator = TankQuotaAllocService()
        self.ledger = CryoAuditLedgerService(db=self.db, active_config_hash=active.config_hash)
        self.evaluator = ArgonEvalSuiteService()

        # Register cache invalidation targets for config_hash updates
        self.vault.register_subscriber("impurity_permit_gate", self.gate)
        self.vault.register_subscriber("vapor_ips_ranker", self.ranker)
        self.vault.register_subscriber("cryo_audit_ledger", self.ledger)

        self.seed_path = resolved_seed
        self.seed_tanks, self.seed_bays = self._load_seed_bundle(resolved_seed)

    @staticmethod
    def _load_seed_bundle(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not path.is_file():
            return [], []
        raw = json.loads(path.read_text(encoding="utf-8"))
        return list(raw.get("tanks") or []), list(raw.get("bays") or [])

    @staticmethod
    def to_tank_candidate(raw: dict[str, Any]) -> TankCandidate:
        return TankCandidate(
            tank_id=str(raw["tank_id"]),
            grade=str(raw.get("grade", "5.5N")),
            o2_ppm=float(raw["o2_ppm"]),
            n2_ppm=float(raw["n2_ppm"]),
            h2o_ppm=float(raw["h2o_ppm"]),
            pressure_mpa=float(raw["pressure_mpa"]),
            jacket_vacuum_pa=float(raw["jacket_vacuum_pa"]),
            volume_m3=float(raw["volume_m3"]),
            boiloff_rate_pct_day=float(raw["boiloff_rate_pct_day"]),
            route_distance_km=float(raw["route_distance_km"]),
            home_bay=str(raw.get("home_bay", "CZ-Bay-A")),
            historical_slot=int(raw.get("historical_slot", 1)),
            exposure_propensity=float(raw.get("exposure_propensity", 0.5)),
            historical_ctr=float(raw.get("historical_ctr", 0.5)),
        )

    @staticmethod
    def to_compliance_input(raw: dict[str, Any]) -> TankComplianceInput:
        certs = tuple(
            InspectionCertificate(
                cert_id=str(c["cert_id"]),
                valid_from_utc=str(c["valid_from_utc"]),
                valid_until_utc=str(c["valid_until_utc"]),
            )
            for c in (raw.get("inspections") or [])
        )
        return TankComplianceInput(
            tank_id=str(raw["tank_id"]),
            o2_ppm=float(raw["o2_ppm"]),
            n2_ppm=float(raw["n2_ppm"]),
            h2o_ppm=float(raw["h2o_ppm"]),
            pressure_mpa=float(raw["pressure_mpa"]),
            jacket_vacuum_pa=float(raw["jacket_vacuum_pa"]),
            inspections=certs,
        )

    @staticmethod
    def to_bay_spec(raw: dict[str, Any]) -> BayDemandSpec:
        return BayDemandSpec(
            bay_id=str(raw["bay_id"]),
            demand_weight=Decimal(str(raw["demand_weight"])),
            min_slots=int(raw.get("min_slots", 0)),
            max_slots=int(raw.get("max_slots", 100)),
        )

    def run_dispatch_pipeline(
        self,
        raw_query: str,
        eval_time_utc: str | None = None,
        bay_override: str | None = None,
        top_k: int = 5,
        tanks_override: list[dict[str, Any]] | None = None,
        bays_override: list[dict[str, Any]] | None = None,
        export_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Run full recall -> compliance gate -> IPS debiasing -> bay allocation -> ledger pipeline."""
        policy = self.vault.get_active_policy()
        eval_ts = eval_time_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        req_spec = self.lexer.parse(raw_query, bay_override=bay_override)
        raw_tanks = tanks_override if tanks_override is not None else self.seed_tanks
        raw_bays = bays_override if bays_override is not None else self.seed_bays

        tank_by_id = {str(t["tank_id"]): t for t in raw_tanks}
        candidates = [self.to_tank_candidate(t) for t in raw_tanks]
        query_profile = RecallQueryProfile(
            target_bay=req_spec.target_bay,
            required_grade=req_spec.required_grade,
            max_o2_ppm=req_spec.max_o2_ppm,
            max_n2_ppm=req_spec.max_n2_ppm,
            max_h2o_ppm=req_spec.max_h2o_ppm,
            target_pressure_mpa=req_spec.target_pressure_mpa,
            min_volume_m3=req_spec.min_volume_m3,
        )
        weights = RecallChannelWeights(
            purity=policy.channel_weights.get("purity", 0.45),
            route=policy.channel_weights.get("route", 0.30),
            boiloff=policy.channel_weights.get("boiloff", 0.25),
            rrf_k=policy.rrf_k,
        )
        recall_res = self.recaller.recall(candidates, query_profile)
        score_by_id = {item.tank_id: item for item in recall_res.ranked_tanks}

        limits = PolicyLimits(
            config_hash=policy.config_hash,
            max_o2_ppm=policy.max_o2_ppm,
            max_n2_ppm=policy.max_n2_ppm,
            max_h2o_ppm=policy.max_h2o_ppm,
            max_jacket_vacuum_pa=policy.max_jacket_vacuum_pa,
            min_pressure_mpa=policy.min_pressure_mpa,
            max_pressure_mpa=policy.max_pressure_mpa,
        )
        compliance_inputs = [self.to_compliance_input(tank_by_id[s.tank_id]) for s in recall_res.ranked_tanks]
        gate_res = self.gate.gate_batch(
            compliance_inputs,
            limits=limits,
            eval_time_utc=eval_ts,
            req_o2_limit=req_spec.max_o2_ppm,
            req_n2_limit=req_spec.max_n2_ppm,
            req_h2o_limit=req_spec.max_h2o_ppm,
        )

        # Rerank permitted tanks via IPS exposure debiasing
        approved_set = set(gate_res.approved_ids)
        rank_inputs: list[RankCandidateInput] = []
        for s in recall_res.ranked_tanks:
            if s.tank_id not in approved_set:
                continue
            raw_t = tank_by_id[s.tank_id]
            rank_inputs.append(
                RankCandidateInput(
                    tank_id=s.tank_id,
                    fused_recall_score=s.fused_score,
                    historical_ctr=float(raw_t.get("historical_ctr", 0.5)),
                    exposure_propensity=float(raw_t.get("exposure_propensity", 0.5)),
                    historical_slot=int(raw_t.get("historical_slot", 1)),
                    raw_logit=s.fused_score * 5.0,
                )
            )

        rank_diag = self.ranker.rerank(
            rank_inputs,
            config_hash=policy.config_hash,
            temperature=policy.temperature,
            min_propensity=policy.min_propensity,
        )
        selected_ranked = rank_diag.ranked_tanks[: max(0, top_k)]
        selected_ids = [r.tank_id for r in selected_ranked]
        total_supply_vol = sum((Decimal(str(tank_by_id[tid]["volume_m3"])) for tid in selected_ids), Decimal("0"))

        bay_specs = [self.to_bay_spec(b) for b in raw_bays]
        if bay_specs:
            # Clamp bay bounds safely to available slot count
            min_sum = sum(b.min_slots for b in bay_specs)
            if len(selected_ids) < min_sum:
                bay_specs = [
                    BayDemandSpec(bay_id=b.bay_id, demand_weight=b.demand_weight, min_slots=0, max_slots=b.max_slots)
                    for b in bay_specs
                ]
            alloc_plan = self.allocator.allocate(
                bays=bay_specs,
                total_slots=len(selected_ids),
                total_volume_m3=total_supply_vol,
                ranked_tank_ids=selected_ids,
            )
        else:
            alloc_plan = self.allocator.allocate([], 0, Decimal("0"), ())

        # Record dispatch pool & quarantine notices into SHA-256 hash-chained ledger
        quarantine_records: list[dict[str, Any]] = []
        for verdict in gate_res.verdicts:
            if not verdict.allowed:
                q_rec = self.ledger.record_entry(
                    record_kind="QUARANTINE_NOTICE",
                    tank_id=verdict.tank_id,
                    bay_id=str(tank_by_id[verdict.tank_id].get("home_bay", req_spec.target_bay)),
                    config_hash=policy.config_hash,
                    reason_codes=verdict.reason_codes,
                    payload={
                        "eval_utc": verdict.eval_utc,
                        "overlap_pairs": [list(p) for p in verdict.overlap_pairs],
                        "o2_ppm": tank_by_id[verdict.tank_id]["o2_ppm"],
                        "n2_ppm": tank_by_id[verdict.tank_id]["n2_ppm"],
                        "h2o_ppm": tank_by_id[verdict.tank_id]["h2o_ppm"],
                    },
                )
                quarantine_records.append(q_rec.to_dict())

        dispatch_records: list[dict[str, Any]] = []
        for item in selected_ranked:
            d_rec = self.ledger.record_entry(
                record_kind="DISPATCH_POOL",
                tank_id=item.tank_id,
                bay_id=req_spec.target_bay,
                config_hash=policy.config_hash,
                reason_codes=("PERMITTED_FOR_CZ_SUPPLY",),
                payload={
                    "rank": item.rank,
                    "debiased_score": round(item.debiased_score, 6),
                    "calibrated_prob": round(item.calibrated_prob, 6),
                    "fused_recall_score": round(score_by_id[item.tank_id].fused_score, 6),
                },
            )
            dispatch_records.append(d_rec.to_dict())

        chain_report = self.ledger.verify_chain()
        export_receipt = self.ledger.export_atomic_json(export_path) if export_path else None

        return {
            "storage_mode": self.db.storage_mode,
            "degraded_reason": self.db.degraded_reason,
            "active_policy": policy.to_dict(),
            "request_spec": req_spec.to_dict(),
            "recall": recall_res.to_dict(),
            "gate": gate_res.to_dict(),
            "ips_ranking": rank_diag.to_dict(),
            "bay_allocation": alloc_plan.to_dict(),
            "quarantine_notices": quarantine_records,
            "dispatch_entries": dispatch_records,
            "ledger_verification": chain_report.to_dict(),
            "export_receipt": export_receipt.to_dict() if export_receipt is not None else None,
        }

    def publish_policy(
        self,
        expected_version: int,
        updated_by: str = "operator",
        **kwargs: Any,
    ) -> dict[str, Any]:
        req = PolicyPublishRequest(expected_version=expected_version, updated_by=updated_by, **kwargs)
        return self.vault.publish(req).to_dict()

    def rollback_policy(
        self,
        expected_version: int,
        target_version: int,
        updated_by: str = "operator",
    ) -> dict[str, Any]:
        req = PolicyRollbackRequest(
            expected_version=expected_version,
            target_version=target_version,
            updated_by=updated_by,
        )
        return self.vault.rollback(req).to_dict()

    def evaluate_cases(self, cases_payload: list[dict[str, Any]], k: int = 5) -> dict[str, Any]:
        cases = [
            EvalQueryCase(
                query_id=str(c["query_id"]),
                bucket=str(c.get("bucket", "default")),
                predicted_ids=tuple(str(x) for x in (c.get("predicted_ids") or [])),
                relevant_ids=tuple(str(x) for x in (c.get("relevant_ids") or [])),
                relevance_grades={str(key): float(val) for key, val in (c.get("relevance_grades") or {}).items()},
            )
            for c in cases_payload
        ]
        return self.evaluator.evaluate_suite(cases, k=k).to_dict()

    def close(self) -> None:
        self.db.close()
