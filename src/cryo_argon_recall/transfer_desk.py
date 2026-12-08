"""Liquid-argon transfer adjudication entry (液氩调拨裁定入口).

This module is the dispatch-facing entry that turns a transfer order (调拨单)
plus its own material packet (tank telemetry, inspection certificates,
certificate revocation records, and the target workstation's connection
basis) into:

* a fine-scheduled shippable tank roster (可发运槽罐名单 / 精排名单), and
* a per-tank prohibition audit (禁发/隔离裁定), including retroactive
  re-checks at the original acceptance time for late certificate
  revocation records.

The four adjudication rules encoded here are deliberately strict:

1. Pressure admission uses the **workstation connection basis**
   (``WorkstationBasis.inlet_pressure_min/max_mpa`` — the physical inlet
   window of the furnace workstation). The process target pressure is used
   only for proximity ranking, never as an exact-match clamp; the broad
   plant policy safety band is not used as the connection criterion either.
2. Explicit process-order grade and minimum-volume requirements are **hard
   gates** applied before scoring/ranking; a tank that fails either can never
   enter the fine schedule regardless of its fused score.
3. A certificate revocation record carried by the order and effective at the
   adjudication time disqualifies the certificate; the desk re-checks the
   original acceptance timestamp and records a ban there as well (the late
   record is given retroactive effect for this shipment decision).
4. Every adjudication is scoped to one order's immutable material packet and
   carries a material fingerprint. Per-order lexer/gate/ranker instances are
   created inside ``adjudicate_order`` and no per-tank verdict cache is shared
   across orders, so concurrent verification of the same tank by different
   orders can never cross-wire a 精排 result with another order's 禁发 result.

The module is pure standard library and reuses the existing recall fusion,
permit gate, IPS ranker, and policy vault services.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from .argon_policy_vault import ArgonPolicyVaultService
from .argon_req_lexer import ArgonReqLexerService
from .cryo_tank_recall import (
    CryoTankRecallService,
    RecallChannelWeights,
    RecallQueryProfile,
)
from .impurity_permit_gate import (
    ImpurityPermitGateService,
    PolicyLimits,
    format_utc_iso,
    normalize_iso_to_utc,
)
from .pipeline import CryoArgonOrchestrator
from .permit_wal_db import PermitWalDb
from .vapor_ips_ranker import RankCandidateInput, VaporIpsRankerService

# ---------------------------------------------------------------------------
# Reason codes (new transfer-desk codes; gate codes are reused as-is)
# ---------------------------------------------------------------------------

RC_GRADE_NOT_MET = "ORDER_GRADE_REQUIREMENT_NOT_MET"
RC_VOLUME_NOT_MET = "ORDER_MIN_VOLUME_NOT_MET"
RC_WS_PRESSURE = "WORKSTATION_PRESSURE_NOT_CONNECTABLE"
RC_REVOKED = "CERTIFICATE_REVOKED"
RC_REVOCATION_PENDING = "REVOCATION_NOT_YET_EFFECTIVE"
RC_WS_NOT_FOUND = "WORKSTATION_BASIS_NOT_FOUND"

GRADE_RANK: dict[str, float] = {
    "4.8N": 4.8,
    "5N": 5.0,
    "5.5N": 5.5,
    "6N": 6.0,
    "6.5N": 6.5,
    "7N": 7.0,
}

_GRADE_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")


def grade_rank(grade: str | None) -> float:
    """Numeric purity-grade ordering (``6N`` > ``5.5N`` > ``5N``)."""
    key = (grade or "").strip().upper().replace(" ", "")
    if key in GRADE_RANK:
        return GRADE_RANK[key]
    match = _GRADE_NUMBER_RE.search(key)
    return float(match.group(1)) if match else 0.0


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _volume_decimal(raw_volume: Any) -> Decimal:
    """Parse volume_m3 whether the seed stores a string ('12.5') or a number."""
    if isinstance(raw_volume, Decimal):
        return raw_volume
    return Decimal(str(raw_volume))


class TransferDeskError(ValueError):
    """Raised when a transfer order cannot be adjudicated safely."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkstationBasis:
    """Workstation-available connection basis: the physical pressure window."""

    workstation_id: str
    bay_id: str
    name: str
    inlet_pressure_min_mpa: float
    inlet_pressure_max_mpa: float
    process_target_pressure_mpa: float | None = None
    coupler_spec: str = ""
    basis_ref: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "WorkstationBasis":
        return cls(
            workstation_id=str(raw["workstation_id"]),
            bay_id=str(raw["bay_id"]),
            name=str(raw.get("name", raw["workstation_id"])),
            inlet_pressure_min_mpa=float(raw["inlet_pressure_min_mpa"]),
            inlet_pressure_max_mpa=float(raw["inlet_pressure_max_mpa"]),
            process_target_pressure_mpa=(
                float(raw["process_target_pressure_mpa"])
                if raw.get("process_target_pressure_mpa") is not None
                else None
            ),
            coupler_spec=str(raw.get("coupler_spec", "")),
            basis_ref=str(raw.get("basis_ref", "")),
        )

    def pressure_basis(self, pressure_mpa: float, target_mpa: float | None = None) -> dict[str, Any]:
        target = (
            target_mpa
            if target_mpa is not None
            else self.process_target_pressure_mpa
            if self.process_target_pressure_mpa is not None
            else pressure_mpa
        )
        within = self.inlet_pressure_min_mpa <= pressure_mpa <= self.inlet_pressure_max_mpa
        return {
            "workstation_id": self.workstation_id,
            "bay_id": self.bay_id,
            "basis_ref": self.basis_ref,
            "window_mpa": [self.inlet_pressure_min_mpa, self.inlet_pressure_max_mpa],
            "target_pressure_mpa": round(float(target), 6),
            "pressure_mpa": float(pressure_mpa),
            "delta_to_target_mpa": round(float(pressure_mpa) - float(target), 6),
            "margin_to_min_mpa": round(float(pressure_mpa) - self.inlet_pressure_min_mpa, 6),
            "margin_to_max_mpa": round(self.inlet_pressure_max_mpa - float(pressure_mpa), 6),
            "within_connection_window": bool(within),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "workstation_id": self.workstation_id,
            "bay_id": self.bay_id,
            "name": self.name,
            "inlet_pressure_min_mpa": self.inlet_pressure_min_mpa,
            "inlet_pressure_max_mpa": self.inlet_pressure_max_mpa,
            "process_target_pressure_mpa": self.process_target_pressure_mpa,
            "coupler_spec": self.coupler_spec,
            "basis_ref": self.basis_ref,
        }


class WorkstationRegistry:
    """Lookup of workstation connection bases by workstation id or bay id."""

    def __init__(self, bases: Sequence[WorkstationBasis]) -> None:
        self._by_id: dict[str, WorkstationBasis] = {}
        self._by_bay: dict[str, WorkstationBasis] = {}
        for basis in bases:
            self._by_id[basis.workstation_id] = basis
            self._by_bay[basis.bay_id] = basis

    @classmethod
    def from_dicts(cls, raw: Sequence[Mapping[str, Any]]) -> "WorkstationRegistry":
        return cls([WorkstationBasis.from_dict(item) for item in raw])

    @classmethod
    def from_config_file(cls, path: str | Path) -> "WorkstationRegistry":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        items = raw.get("workstations") if isinstance(raw, dict) else raw
        return cls.from_dicts(list(items or []))

    def resolve(self, workstation_id: str | None, bay_id: str | None) -> WorkstationBasis:
        if workstation_id and workstation_id in self._by_id:
            return self._by_id[workstation_id]
        if bay_id and bay_id in self._by_bay:
            return self._by_bay[bay_id]
        raise TransferDeskError(
            RC_WS_NOT_FOUND,
            f"no workstation connection basis for workstation={workstation_id!r} bay={bay_id!r}; "
            "pressure admission must be adjudicated against the workstation's available connection basis",
        )

    def to_list(self) -> list[dict[str, Any]]:
        return [b.to_dict() for b in self._by_id.values()]


@dataclass(frozen=True)
class CertificateRevocation:
    """A (possibly late-arriving) certificate withdrawal record carried by one order."""

    revocation_id: str
    effective_from_utc: str
    cert_id: str | None = None
    tank_id: str | None = None
    received_at_utc: str | None = None
    authority: str = ""
    reason: str = ""
    arrival_note: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CertificateRevocation":
        return cls(
            revocation_id=str(raw["revocation_id"]),
            effective_from_utc=str(raw["effective_from_utc"]),
            cert_id=(str(raw["cert_id"]) if raw.get("cert_id") is not None else None),
            tank_id=(str(raw["tank_id"]) if raw.get("tank_id") is not None else None),
            received_at_utc=(str(raw["received_at_utc"]) if raw.get("received_at_utc") else None),
            authority=str(raw.get("authority", "")),
            reason=str(raw.get("reason", "")),
            arrival_note=str(raw.get("arrival_note", "")),
        )

    def effective_at(self, at_dt: datetime) -> bool:
        return normalize_iso_to_utc(self.effective_from_utc) <= at_dt

    def matches(self, tank_id: str, cert_ids: Sequence[str]) -> bool:
        if self.tank_id and self.tank_id == tank_id:
            return True
        if self.cert_id and self.cert_id in set(cert_ids):
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "revocation_id": self.revocation_id,
            "cert_id": self.cert_id,
            "tank_id": self.tank_id,
            "effective_from_utc": self.effective_from_utc,
            "received_at_utc": self.received_at_utc,
            "authority": self.authority,
            "reason": self.reason,
            "arrival_note": self.arrival_note,
        }


@dataclass(frozen=True)
class ProcessRequirement:
    """Explicit process-order requirements.

    ``required_grade`` / ``min_volume_m3`` being non-None means the process
    order explicitly mandates them and they act as hard gates.
    """

    raw_query: str | None = None
    required_grade: str | None = None
    min_volume_m3: float | None = None
    target_pressure_mpa: float | None = None
    max_o2_ppm: float | None = None
    max_n2_ppm: float | None = None
    max_h2o_ppm: float | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "ProcessRequirement":
        raw = raw or {}
        return cls(
            raw_query=(str(raw["raw_query"]) if raw.get("raw_query") is not None else None),
            required_grade=(str(raw["required_grade"]).upper() if raw.get("required_grade") else None),
            min_volume_m3=(float(raw["min_volume_m3"]) if raw.get("min_volume_m3") is not None else None),
            target_pressure_mpa=(
                float(raw["target_pressure_mpa"]) if raw.get("target_pressure_mpa") is not None else None
            ),
            max_o2_ppm=(float(raw["max_o2_ppm"]) if raw.get("max_o2_ppm") is not None else None),
            max_n2_ppm=(float(raw["max_n2_ppm"]) if raw.get("max_n2_ppm") is not None else None),
            max_h2o_ppm=(float(raw["max_h2o_ppm"]) if raw.get("max_h2o_ppm") is not None else None),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "required_grade": self.required_grade,
            "min_volume_m3": self.min_volume_m3,
            "target_pressure_mpa": self.target_pressure_mpa,
            "max_o2_ppm": self.max_o2_ppm,
            "max_n2_ppm": self.max_n2_ppm,
            "max_h2o_ppm": self.max_h2o_ppm,
        }


@dataclass(frozen=True)
class TransferOrder:
    """One liquid-argon transfer order with its own material packet."""

    order_id: str
    target_bay: str
    requirement: ProcessRequirement = field(default_factory=ProcessRequirement)
    tanks: tuple[dict[str, Any], ...] = ()
    revocations: tuple[CertificateRevocation, ...] = ()
    workstation_id: str | None = None
    acceptance_time_utc: str | None = None
    adjudication_time_utc: str | None = None
    top_k: int | None = 5
    order_no: str = ""
    title: str = ""
    primary: bool = False
    notes: str = ""

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        tanks_override: Sequence[Mapping[str, Any]] | None = None,
    ) -> "TransferOrder":
        tanks = list(tanks_override if tanks_override is not None else (raw.get("tanks") or []))
        return cls(
            order_id=str(raw["order_id"]),
            target_bay=str(raw["target_bay"]),
            requirement=ProcessRequirement.from_dict(raw.get("requirement")),
            tanks=tuple(dict(t) for t in tanks),
            revocations=tuple(CertificateRevocation.from_dict(r) for r in (raw.get("revocations") or [])),
            workstation_id=(str(raw["workstation_id"]) if raw.get("workstation_id") else None),
            acceptance_time_utc=(str(raw["acceptance_time_utc"]) if raw.get("acceptance_time_utc") else None),
            adjudication_time_utc=(
                str(raw["adjudication_time_utc"]) if raw.get("adjudication_time_utc") else None
            ),
            top_k=(int(raw["top_k"]) if raw.get("top_k") is not None else 5),
            order_no=str(raw.get("order_no", "")),
            title=str(raw.get("title", "")),
            primary=bool(raw.get("primary", False)),
            notes=str(raw.get("notes", "")),
        )

    def effective_adjudication_time(self, bundle_time: str | None = None) -> str:
        return self.adjudication_time_utc or bundle_time or _now_iso()


@dataclass
class TankAdjudication:
    """Per-tank ruling for one order, fully bound to that order's fingerprint."""

    tank_id: str
    order_id: str
    material_fingerprint: str
    grade: str
    volume_m3: float
    pressure_mpa: float
    home_bay: str
    pressure_basis: dict[str, Any]
    hard_reason_codes: list[str]
    gate_current: dict[str, Any]
    current_allowed: bool
    current_reason_codes: list[str]
    acceptance_recheck: dict[str, Any] | None
    revocation_records: list[dict[str, Any]]
    eligible: bool
    exclusion_reason_codes: list[str]
    fused_score: float | None = None
    debiased_score: float | None = None
    calibrated_prob: float | None = None
    fine_rank: int | None = None
    roster_rank: int | None = None
    selected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "order_id": self.order_id,
            "material_fingerprint": self.material_fingerprint,
            "grade": self.grade,
            "volume_m3": self.volume_m3,
            "pressure_mpa": self.pressure_mpa,
            "home_bay": self.home_bay,
            "pressure_basis": self.pressure_basis,
            "hard_reason_codes": list(self.hard_reason_codes),
            "gate_current": self.gate_current,
            "current_allowed": self.current_allowed,
            "current_reason_codes": list(self.current_reason_codes),
            "acceptance_recheck": self.acceptance_recheck,
            "revocation_records": self.revocation_records,
            "eligible_for_fine_schedule": self.eligible,
            "exclusion_reason_codes": list(self.exclusion_reason_codes),
            "fused_recall_score": (round(self.fused_score, 8) if self.fused_score is not None else None),
            "debiased_score": (round(self.debiased_score, 8) if self.debiased_score is not None else None),
            "calibrated_prob": (round(self.calibrated_prob, 8) if self.calibrated_prob is not None else None),
            "fine_rank": self.fine_rank,
            "roster_rank": self.roster_rank,
            "selected_for_roster": self.selected,
        }


@dataclass(frozen=True)
class RosterEntry:
    """One issued shippable roster line (精排入选槽罐)."""

    roster_rank: int
    fine_rank: int
    tank_id: str
    order_id: str
    material_fingerprint: str
    grade: str
    volume_m3: float
    pressure_mpa: float
    pressure_basis: dict[str, Any]
    home_bay: str
    target_bay: str
    cross_bay_transfer: bool
    fused_recall_score: float
    debiased_score: float
    calibrated_prob: float
    matched_cert_id: str | None
    permit_reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "roster_rank": self.roster_rank,
            "fine_rank": self.fine_rank,
            "tank_id": self.tank_id,
            "order_id": self.order_id,
            "material_fingerprint": self.material_fingerprint,
            "grade": self.grade,
            "volume_m3": self.volume_m3,
            "pressure_mpa": self.pressure_mpa,
            "pressure_basis": self.pressure_basis,
            "home_bay": self.home_bay,
            "target_bay": self.target_bay,
            "cross_bay_transfer": self.cross_bay_transfer,
            "fused_recall_score": round(self.fused_recall_score, 8),
            "debiased_score": round(self.debiased_score, 8),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "matched_cert_id": self.matched_cert_id,
            "permit_reason_codes": list(self.permit_reason_codes),
        }


@dataclass
class TransferRosterResult:
    """Complete adjudication result for one transfer order."""

    order_id: str
    order_no: str
    title: str
    primary: bool
    target_bay: str
    workstation: dict[str, Any]
    times: dict[str, str | None]
    requirement: dict[str, Any]
    material_fingerprint: str
    policy_config_hash: str
    roster: tuple[RosterEntry, ...]
    adjudications: tuple[TankAdjudication, ...]
    generated_at_utc: str
    notes: str = ""

    def roster_ids(self) -> list[str]:
        return [entry.tank_id for entry in self.roster]

    def adjudication(self, tank_id: str) -> TankAdjudication | None:
        for item in self.adjudications:
            if item.tank_id == tank_id:
                return item
        return None

    def banned_ids(self) -> list[str]:
        return [item.tank_id for item in self.adjudications if not item.eligible]

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_kind": "transfer_roster",
            "order_id": self.order_id,
            "order_no": self.order_no,
            "title": self.title,
            "primary": self.primary,
            "target_bay": self.target_bay,
            "workstation_basis": self.workstation,
            "times": self.times,
            "process_requirement": self.requirement,
            "material_fingerprint": self.material_fingerprint,
            "policy_config_hash": self.policy_config_hash,
            "generated_at_utc": self.generated_at_utc,
            "notes": self.notes,
            "roster_count": len(self.roster),
            "roster_ids": self.roster_ids(),
            "roster": [entry.to_dict() for entry in self.roster],
            "banned_ids": self.banned_ids(),
            "adjudications": [item.to_dict() for item in self.adjudications],
        }


@dataclass
class TransferBundleResult:
    """Adjudication results for a bundle of (possibly concurrent) orders."""

    bundle_id: str
    adjudication_time_utc: str | None
    results: tuple[TransferRosterResult, ...]
    concurrency_mode: str
    generated_at_utc: str

    def primary_result(self) -> TransferRosterResult | None:
        for result in self.results:
            if result.primary:
                return result
        return self.results[0] if self.results else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_kind": "transfer_roster_bundle",
            "bundle_id": self.bundle_id,
            "adjudication_time_utc": self.adjudication_time_utc,
            "concurrency_mode": self.concurrency_mode,
            "generated_at_utc": self.generated_at_utc,
            "order_count": len(self.results),
            "orders": [result.to_dict() for result in self.results],
        }


# ---------------------------------------------------------------------------
# Material fingerprinting
# ---------------------------------------------------------------------------


def order_material_fingerprint(order: TransferOrder, basis: WorkstationBasis) -> str:
    """Hash the exact order materials that drove this verdict (per-order scope)."""
    payload = {
        "order_id": order.order_id,
        "target_bay": order.target_bay,
        "workstation_basis": basis.to_dict(),
        "times": {
            "acceptance_time_utc": order.acceptance_time_utc,
            "adjudication_time_utc": order.adjudication_time_utc,
        },
        "requirement": order.requirement.to_dict(),
        "tanks": list(order.tanks),
        "revocations": [r.to_dict() for r in order.revocations],
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TransferDeskService:
    """Adjudicates transfer orders into fine-scheduled rosters and ban audits."""

    def __init__(
        self,
        policy: Any | None = None,
        *,
        policy_path: str | Path | None = None,
    ) -> None:
        self._db: PermitWalDb | None = None
        if policy is None:
            path = Path(policy_path) if policy_path is not None else (_repo_root() / "configs" / "argon_policy.json")
            self._db = PermitWalDb(":memory:")
            vault = ArgonPolicyVaultService.from_config_file(self._db, path)
            policy = vault.get_active_policy()
        self.policy = policy
        weights = policy.channel_weights or {}
        self.recaller = CryoTankRecallService(
            weights=RecallChannelWeights(
                purity=float(weights.get("purity", 0.45)),
                route=float(weights.get("route", 0.30)),
                boiloff=float(weights.get("boiloff", 0.25)),
                rrf_k=int(policy.rrf_k),
            )
        )

    # -- requirement normalization -----------------------------------------

    def _effective_requirement(self, order: TransferOrder, basis: WorkstationBasis) -> dict[str, Any]:
        req = order.requirement
        parsed = None
        if req.raw_query:
            # A fresh lexer per order keeps its alignment scratch state off the
            # shared request path (concurrent order isolation).
            parsed = ArgonReqLexerService().parse(req.raw_query, bay_override=order.target_bay)

        grade_explicit = req.required_grade is not None or (
            parsed is not None and any(tok.kind == "PURITY_GRADE" for tok in parsed.tokens)
        )
        volume_explicit = req.min_volume_m3 is not None or (
            parsed is not None and any(tok.kind == "VOLUME" for tok in parsed.tokens)
        )

        required_grade = req.required_grade or (parsed.required_grade if parsed else None) or "5.5N"
        min_volume = (
            float(req.min_volume_m3)
            if req.min_volume_m3 is not None
            else (float(parsed.min_volume_m3) if parsed else 5.0)
        )
        if req.target_pressure_mpa is not None:
            target_pressure = float(req.target_pressure_mpa)
        elif parsed is not None and parsed.pressure is not None:
            target_pressure = float(parsed.pressure.target_mpa)
        else:
            target_pressure = float(basis.process_target_pressure_mpa or 1.6)

        max_o2 = float(req.max_o2_ppm) if req.max_o2_ppm is not None else (
            float(parsed.max_o2_ppm) if parsed else float(self.policy.max_o2_ppm)
        )
        max_n2 = float(req.max_n2_ppm) if req.max_n2_ppm is not None else (
            float(parsed.max_n2_ppm) if parsed else float(self.policy.max_n2_ppm)
        )
        max_h2o = float(req.max_h2o_ppm) if req.max_h2o_ppm is not None else (
            float(parsed.max_h2o_ppm) if parsed else float(self.policy.max_h2o_ppm)
        )

        return {
            "required_grade": required_grade,
            "grade_explicit": bool(grade_explicit),
            "min_volume_m3": min_volume,
            "volume_explicit": bool(volume_explicit),
            "target_pressure_mpa": target_pressure,
            "max_o2_ppm": max_o2,
            "max_n2_ppm": max_n2,
            "max_h2o_ppm": max_h2o,
        }

    # -- single order adjudication -----------------------------------------

    def adjudicate_order(
        self,
        order: TransferOrder,
        workstations: WorkstationRegistry | Sequence[WorkstationBasis] | Mapping[str, WorkstationBasis],
        *,
        generated_at_utc: str | None = None,
    ) -> TransferRosterResult:
        if isinstance(workstations, WorkstationRegistry):
            registry = workstations
        elif isinstance(workstations, Mapping):
            registry = WorkstationRegistry(list(workstations.values()))
        else:
            registry = WorkstationRegistry(list(workstations))

        basis = registry.resolve(order.workstation_id, order.target_bay)
        adj_iso = order.effective_adjudication_time(None)
        adj_dt = normalize_iso_to_utc(adj_iso)
        adj_iso = format_utc_iso(adj_dt)
        acc_iso: str | None = None
        acc_dt = None
        if order.acceptance_time_utc:
            acc_dt = normalize_iso_to_utc(order.acceptance_time_utc)
            acc_iso = format_utc_iso(acc_dt)

        eff_req = self._effective_requirement(order, basis)
        fingerprint = order_material_fingerprint(order, basis)

        limits = PolicyLimits(
            config_hash=self.policy.config_hash,
            max_o2_ppm=float(self.policy.max_o2_ppm),
            max_n2_ppm=float(self.policy.max_n2_ppm),
            max_h2o_ppm=float(self.policy.max_h2o_ppm),
            max_jacket_vacuum_pa=float(self.policy.max_jacket_vacuum_pa),
            min_pressure_mpa=float(self.policy.min_pressure_mpa),
            max_pressure_mpa=float(self.policy.max_pressure_mpa),
        )

        # Order-local gate/ranker instances: no verdict cache is shared with
        # any other order, so same tank_id concurrent verifications stay scoped.
        gate = ImpurityPermitGateService(active_config_hash=self.policy.config_hash)

        adjudications: list[TankAdjudication] = []
        eligible_raw: list[dict[str, Any]] = []

        for raw_tank in order.tanks:
            tank_id = str(raw_tank["tank_id"])
            grade = str(raw_tank.get("grade", "5.5N"))
            volume = float(_volume_decimal(raw_tank.get("volume_m3", 0)))
            pressure = float(raw_tank["pressure_mpa"])
            home_bay = str(raw_tank.get("home_bay", order.target_bay))

            pressure_basis = basis.pressure_basis(pressure, eff_req["target_pressure_mpa"])

            # Rule 2: explicit process-order hard gates (grade / min volume).
            hard_reasons: list[str] = []
            if eff_req["grade_explicit"] and grade_rank(grade) < grade_rank(eff_req["required_grade"]):
                hard_reasons.append(RC_GRADE_NOT_MET)
            if eff_req["volume_explicit"] and _volume_decimal(raw_tank.get("volume_m3", 0)) < Decimal(
                str(eff_req["min_volume_m3"])
            ):
                hard_reasons.append(RC_VOLUME_NOT_MET)

            # Rule 1: workstation connection basis is the pressure eligibility
            # boundary (not the exact process target, not the wide policy band).
            if not pressure_basis["within_connection_window"]:
                hard_reasons.append(RC_WS_PRESSURE)

            compliance = CryoArgonOrchestrator.to_compliance_input(raw_tank)
            cert_ids = [cert.cert_id for cert in compliance.inspections]

            # Existing compliance gate: inspection half-open windows, overlap,
            # impurity ceilings (policy tighter-of order), vacuum, policy pressure.
            gate_current = gate.evaluate_tank(
                compliance,
                limits=limits,
                eval_time_utc=adj_iso,
                req_o2_limit=eff_req["max_o2_ppm"],
                req_n2_limit=eff_req["max_n2_ppm"],
                req_h2o_limit=eff_req["max_h2o_ppm"],
            )

            # Rule 3 evidence: re-check the ORIGINAL acceptance time with the
            # same materials (baseline gate verdict before revocation overlay).
            acceptance_recheck: dict[str, Any] | None = None
            baseline_at_acceptance = None
            if acc_iso is not None and acc_dt is not None:
                if acc_iso == adj_iso:
                    baseline_at_acceptance = gate_current
                else:
                    baseline_at_acceptance = gate.evaluate_tank(
                        compliance,
                        limits=limits,
                        eval_time_utc=acc_iso,
                        req_o2_limit=eff_req["max_o2_ppm"],
                        req_n2_limit=eff_req["max_n2_ppm"],
                        req_h2o_limit=eff_req["max_h2o_ppm"],
                    )
                acceptance_recheck = {
                    "at_utc": acc_iso,
                    "baseline_gate_verdict": baseline_at_acceptance.to_dict(),
                    "revocation_overlay": [],
                    "allowed": bool(baseline_at_acceptance.allowed),
                    "reason_codes": list(baseline_at_acceptance.reason_codes),
                    "retroactive_revocation_applied": False,
                }

            # Revocation records belong to THIS order's material packet only.
            rev_hits = [r for r in order.revocations if r.matches(tank_id, cert_ids)]
            revocation_records: list[dict[str, Any]] = []
            effective_rev_ids: list[str] = []
            for rev in rev_hits:
                is_effective = rev.effective_at(adj_dt)
                rev_dict = rev.to_dict()
                rev_dict["effective_at_adjudication"] = is_effective
                rev_dict["late_relative_to_acceptance"] = bool(
                    acc_dt is not None and normalize_iso_to_utc(rev.effective_from_utc) > acc_dt
                )
                if not is_effective:
                    rev_dict["advisory_code"] = RC_REVOCATION_PENDING
                revocation_records.append(rev_dict)
                if is_effective:
                    effective_rev_ids.append(rev.revocation_id)

            # Exclusion codes drive the ban audit; a not-yet-effective
            # revocation is advisory only (carried in revocation_records).
            current_reasons = list(dict.fromkeys([*hard_reasons, *gate_current.reason_codes]))
            if effective_rev_ids:
                current_reasons = list(dict.fromkeys([*current_reasons, RC_REVOKED]))

            current_allowed = not hard_reasons and gate_current.allowed and not effective_rev_ids

            if acceptance_recheck is not None and effective_rev_ids:
                overlay = [r for r in revocation_records if r["effective_at_adjudication"]]
                acceptance_recheck["revocation_overlay"] = overlay
                acceptance_recheck["retroactive_revocation_applied"] = True
                # The late revocation, once effective, voids the certificate for
                # this shipment decision: the original acceptance-time recheck
                # must also end in 禁发.
                acceptance_recheck["allowed"] = False
                acceptance_recheck["reason_codes"] = list(
                    dict.fromkeys([*acceptance_recheck["reason_codes"], RC_REVOKED])
                )

            eligible = current_allowed
            if eligible:
                eligible_raw.append(raw_tank)

            exclusion_codes = list(dict.fromkeys(current_reasons))
            adjudications.append(
                TankAdjudication(
                    tank_id=tank_id,
                    order_id=order.order_id,
                    material_fingerprint=fingerprint,
                    grade=grade,
                    volume_m3=volume,
                    pressure_mpa=pressure,
                    home_bay=home_bay,
                    pressure_basis=pressure_basis,
                    hard_reason_codes=hard_reasons,
                    gate_current=gate_current.to_dict(),
                    current_allowed=current_allowed,
                    current_reason_codes=exclusion_codes,
                    acceptance_recheck=acceptance_recheck,
                    revocation_records=revocation_records,
                    eligible=eligible,
                    exclusion_reason_codes=exclusion_codes,
                )
            )

        # Rule 1/2 survivors only enter 精排 scoring; banned tanks never rank.
        roster_entries: tuple[RosterEntry, ...] = ()
        if eligible_raw:
            candidates = [CryoArgonOrchestrator.to_tank_candidate(t) for t in eligible_raw]
            profile = RecallQueryProfile(
                target_bay=order.target_bay,
                required_grade=eff_req["required_grade"],
                max_o2_ppm=eff_req["max_o2_ppm"],
                max_n2_ppm=eff_req["max_n2_ppm"],
                max_h2o_ppm=eff_req["max_h2o_ppm"],
                target_pressure_mpa=eff_req["target_pressure_mpa"],
                min_volume_m3=eff_req["min_volume_m3"],
            )
            recall_res = self.recaller.recall(candidates, profile)
            score_by_id = {item.tank_id: item for item in recall_res.ranked_tanks}
            raw_by_id = {str(t["tank_id"]): t for t in eligible_raw}

            rank_inputs = [
                RankCandidateInput(
                    tank_id=item.tank_id,
                    fused_recall_score=item.fused_score,
                    historical_ctr=float(raw_by_id[item.tank_id].get("historical_ctr", 0.5)),
                    exposure_propensity=float(raw_by_id[item.tank_id].get("exposure_propensity", 0.5)),
                    historical_slot=int(raw_by_id[item.tank_id].get("historical_slot", 1)),
                    raw_logit=item.fused_score * 5.0,
                )
                for item in recall_res.ranked_tanks
            ]
            # Order-local ranker as well: ranking diagnostics never leak across
            # concurrently adjudicated orders.
            ranker = VaporIpsRankerService(
                active_config_hash=self.policy.config_hash,
                min_propensity=float(self.policy.min_propensity),
            )
            rank_diag = ranker.rerank(
                rank_inputs,
                config_hash=self.policy.config_hash,
                temperature=float(self.policy.temperature),
                min_propensity=float(self.policy.min_propensity),
            )

            adj_by_id = {a.tank_id: a for a in adjudications}
            fine_ranked = list(rank_diag.ranked_tanks)
            for fine_pos, scored in enumerate(fine_ranked, start=1):
                adj = adj_by_id[scored.tank_id]
                adj.fused_score = score_by_id[scored.tank_id].fused_score
                adj.debiased_score = scored.debiased_score
                adj.calibrated_prob = scored.calibrated_prob
                adj.fine_rank = fine_pos

            cut = len(fine_ranked) if order.top_k is None else max(0, int(order.top_k))
            selected = fine_ranked[:cut]
            entries: list[RosterEntry] = []
            for roster_pos, scored in enumerate(selected, start=1):
                adj = adj_by_id[scored.tank_id]
                adj.roster_rank = roster_pos
                adj.selected = True
                entries.append(
                    RosterEntry(
                        roster_rank=roster_pos,
                        fine_rank=scored.rank or roster_pos,
                        tank_id=scored.tank_id,
                        order_id=order.order_id,
                        material_fingerprint=fingerprint,
                        grade=adj.grade,
                        volume_m3=adj.volume_m3,
                        pressure_mpa=adj.pressure_mpa,
                        pressure_basis=adj.pressure_basis,
                        home_bay=adj.home_bay,
                        target_bay=order.target_bay,
                        cross_bay_transfer=adj.home_bay.upper() != order.target_bay.upper(),
                        fused_recall_score=scored.fused_recall_score,
                        debiased_score=scored.debiased_score,
                        calibrated_prob=scored.calibrated_prob,
                        matched_cert_id=adj.gate_current.get("matched_cert_id"),
                        permit_reason_codes=tuple(adj.gate_current.get("reason_codes") or ()),
                    )
                )
            roster_entries = tuple(entries)

        return TransferRosterResult(
            order_id=order.order_id,
            order_no=order.order_no,
            title=order.title,
            primary=order.primary,
            target_bay=order.target_bay,
            workstation=basis.to_dict(),
            times={
                "acceptance_time_utc": order.acceptance_time_utc,
                "adjudication_time_utc": adj_iso,
            },
            requirement={
                **order.requirement.to_dict(),
                "effective_required_grade": eff_req["required_grade"],
                "grade_explicit_hard_gate": eff_req["grade_explicit"],
                "effective_min_volume_m3": eff_req["min_volume_m3"],
                "volume_explicit_hard_gate": eff_req["volume_explicit"],
                "effective_target_pressure_mpa": eff_req["target_pressure_mpa"],
                "effective_max_o2_ppm": eff_req["max_o2_ppm"],
                "effective_max_n2_ppm": eff_req["max_n2_ppm"],
                "effective_max_h2o_ppm": eff_req["max_h2o_ppm"],
            },
            material_fingerprint=fingerprint,
            policy_config_hash=self.policy.config_hash,
            roster=roster_entries,
            adjudications=tuple(adjudications),
            generated_at_utc=_now_iso(),
            notes=order.notes,
        )

    # -- bundle / concurrency ---------------------------------------------

    def adjudicate_bundle(
        self,
        bundle: "TransferBundle",
        *,
        concurrency: bool = True,
        max_workers: int = 2,
    ) -> TransferBundleResult:
        """Adjudicate all orders in a bundle; concurrent orders stay isolated."""
        orders = list(bundle.orders)
        results: list[TransferRosterResult] = []
        mode = "sequential"

        if concurrency and len(orders) > 1:
            mode = "thread_pool"
            workers = max(1, min(max_workers, len(orders)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="transfer-desk") as pool:
                futures = [
                    pool.submit(self.adjudicate_order, order, bundle.workstations)
                    for order in orders
                ]
                results = [future.result() for future in futures]
        else:
            for order in orders:
                results.append(self.adjudicate_order(order, bundle.workstations))

        return TransferBundleResult(
            bundle_id=bundle.bundle_id,
            adjudication_time_utc=bundle.adjudication_time_utc,
            results=tuple(results),
            concurrency_mode=mode,
            generated_at_utc=_now_iso(),
        )


# ---------------------------------------------------------------------------
# Bundle loading
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransferBundle:
    bundle_id: str
    orders: tuple[TransferOrder, ...]
    workstations: WorkstationRegistry
    adjudication_time_utc: str | None = None


def _resolve_data_path(
    raw_path: str,
    *,
    manifest_path: Path | None,
    repo_root: Path | None,
) -> Path:
    path = Path(raw_path)
    if path.is_absolute() and path.is_file():
        return path
    candidates = [Path.cwd() / path]
    if manifest_path is not None:
        candidates.append(manifest_path.parent / path)
    if repo_root is not None:
        candidates.append(repo_root / path)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return (repo_root or Path.cwd()) / path


def load_transfer_bundle(
    raw_bundle: Mapping[str, Any],
    *,
    manifest_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> TransferBundle:
    """Materialize a manifest dict into a concrete :class:`TransferBundle`.

    The manifest may reference the canonical tank seed via
    ``seed_tanks_path``; each order's effective tank materials are the seed
    snapshot (when ``tank_source == "seed"`` or ``include_seed_tanks`` is set)
    plus inline ``tanks`` and ``extra_tanks``. The resulting order objects own
    their material tuples, so each adjudication is bound to its own packet.
    """
    manifest_file = Path(manifest_path) if manifest_path is not None else None
    root = Path(repo_root) if repo_root is not None else _repo_root()

    ws_raw = raw_bundle.get("workstations")
    if ws_raw is not None:
        registry = WorkstationRegistry.from_dicts(list(ws_raw))
    else:
        ws_path = raw_bundle.get("workstations_path") or (root / "configs" / "transfer_workstations.json")
        resolved_ws = _resolve_data_path(
            str(ws_path), manifest_path=manifest_file, repo_root=root
        )
        registry = WorkstationRegistry.from_config_file(resolved_ws)

    seed_tanks: list[dict[str, Any]] = []
    seed_path = raw_bundle.get("seed_tanks_path")
    if seed_path:
        resolved_seed = _resolve_data_path(
            str(seed_path), manifest_path=manifest_file, repo_root=root
        )
        seed_payload = json.loads(resolved_seed.read_text(encoding="utf-8-sig"))
        seed_tanks = [dict(t) for t in (seed_payload.get("tanks") or [])]

    order_raws = raw_bundle.get("orders")
    if order_raws is None:
        order_raws = [raw_bundle]
    if not isinstance(order_raws, list) or not order_raws:
        raise TransferDeskError("EMPTY_TRANSFER_BUNDLE", "manifest must contain at least one order")

    orders: list[TransferOrder] = []
    for order_raw in order_raws:
        material_tanks: list[dict[str, Any]] = []
        if order_raw.get("tank_source") == "seed" or order_raw.get("include_seed_tanks"):
            material_tanks.extend(dict(t) for t in seed_tanks)
        material_tanks.extend(dict(t) for t in (order_raw.get("tanks") or []))
        material_tanks.extend(dict(t) for t in (order_raw.get("extra_tanks") or []))
        orders.append(TransferOrder.from_dict(order_raw, tanks_override=material_tanks))

    return TransferBundle(
        bundle_id=str(raw_bundle.get("bundle_id", "TR-BUNDLE")),
        orders=tuple(orders),
        workstations=registry,
        adjudication_time_utc=raw_bundle.get("adjudication_time_utc"),
    )


def load_transfer_manifest(path: str | Path, *, repo_root: str | Path | None = None) -> TransferBundle:
    manifest_file = Path(path)
    raw = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
    return load_transfer_bundle(raw, manifest_path=manifest_file, repo_root=repo_root)


# ---------------------------------------------------------------------------
# Human-readable roster rendering and artifact export
# ---------------------------------------------------------------------------


def _reason_zh(code: str) -> str:
    mapping = {
        RC_GRADE_NOT_MET: "工艺单品级不达标（硬门槛）",
        RC_VOLUME_NOT_MET: "工艺单最小容积不达标（硬门槛）",
        RC_WS_PRESSURE: "超出工位接入压力窗口（炉区无法可靠接驳）",
        RC_REVOKED: "证书已撤回（生效后溯及原验收时点禁发）",
        RC_REVOCATION_PENDING: "撤回记录尚未生效（仅提示）",
        "INSPECTION_WINDOW_EXPIRED": "年检区间已过期",
        "INSPECTION_NOT_YET_EFFECTIVE": "年检尚未生效",
        "NO_INSPECTION_RECORD": "无年检凭证",
        "OVERLAP_INSPECTION_CONFLICT": "年检区间重叠冲突",
        "INVALID_INSPECTION_TIMESTAMP": "年检时间戳非法",
        "EMPTY_OR_INVERTED_INSPECTION_WINDOW": "年检区间为空或倒置",
        "IMPURITY_O2_EXCEEDED": "O2 超标",
        "IMPURITY_N2_EXCEEDED": "N2 超标",
        "IMPURITY_H2O_EXCEEDED": "H2O 超标",
        "VACUUM_JACKET_DEGRADED": "夹层真空度劣化",
        "PRESSURE_OUT_OF_RANGE": "压力超出全厂政策安全带",
    }
    return mapping.get(code, code)


def render_roster_markdown(result: TransferRosterResult) -> str:
    """Render the issued shippable roster plus the ban audit as Markdown."""
    ws = result.workstation
    req = result.requirement
    times = result.times
    lines: list[str] = []
    lines.append(f"# 液氩调拨可发运槽罐名单（精排）— {result.target_bay}")
    lines.append("")
    lines.append(f"- 调拨单：`{result.order_id}`" + (f"（{result.order_no}）" if result.order_no else ""))
    if result.title:
        lines.append(f"- 事由：{result.title}")
    lines.append(f"- 目标炉区工位：{ws.get('workstation_id')} / {ws.get('bay_id')}（{ws.get('name')}）")
    window = ws.get("inlet_pressure_min_mpa"), ws.get("inlet_pressure_max_mpa")
    lines.append(
        f"- 工位接入依据：{ws.get('basis_ref', '')}，"
        f"接入压力闭区间 **[{window[0]}, {window[1]}] MPa**，工艺目标 {req.get('effective_target_pressure_mpa')} MPa"
    )
    grade_gate = req.get("required_grade") or "未显式要求"
    vol_gate = req.get("min_volume_m3") if req.get("volume_explicit_hard_gate") else "未显式要求"
    lines.append(
        f"- 工艺单硬门槛：品级 ≥ **{grade_gate}**"
        f"（显式={req.get('grade_explicit_hard_gate')}）；最小容积 ≥ **{vol_gate} m³**"
        f"（显式={req.get('volume_explicit_hard_gate')}）"
    )
    lines.append(f"- 原验收时点：{times.get('acceptance_time_utc')}；裁定时点：{times.get('adjudication_time_utc')}")
    lines.append(f"- 本单资料指纹：`{result.material_fingerprint}`；策略 config_hash：`{result.policy_config_hash}`")
    lines.append("")
    lines.append(f"## 一、可发运名单（{len(result.roster)} 罐，按精排去偏分排序）")
    lines.append("")
    if result.roster:
        lines.append(
            "| 精排名次 | 槽罐号 | 品级 | 有效容积 m³ | 压力 MPa | 对目标偏差 | 工位窗口判定 | 台账所属 | 跨区调拨 | 融合分 | 去偏分 | 校准概率 | 匹配年检证 |"
        )
        lines.append("|---:|---|---|---:|---:|---:|---|---|---|---:|---:|---:|---|")
        for entry in result.roster:
            pb = entry.pressure_basis
            lines.append(
                "| {rank} | `{tid}` | {grade} | {vol} | {p} | {delta:+.2f} | {within} [{lo},{hi}] | {home} | {cross} | {fused:.4f} | {deb:.4f} | {prob:.4f} | {cert} |".format(
                    rank=entry.roster_rank,
                    tid=entry.tank_id,
                    grade=entry.grade,
                    vol=entry.volume_m3,
                    p=entry.pressure_mpa,
                    delta=pb["delta_to_target_mpa"],
                    within="可接入" if pb["within_connection_window"] else "不可接入",
                    lo=pb["window_mpa"][0],
                    hi=pb["window_mpa"][1],
                    home=entry.home_bay,
                    cross="是" if entry.cross_bay_transfer else "否",
                    fused=entry.fused_recall_score,
                    deb=entry.debiased_score,
                    prob=entry.calibrated_prob,
                    cert=entry.matched_cert_id or "—",
                )
            )
    else:
        lines.append("> 本单精排名单为空：所有候选槽罐均未通过硬门槛/合规/撤回裁定，见下方禁发明细。")
    lines.append("")
    lines.append("## 二、禁发与落选裁定明细")
    lines.append("")
    lines.append("| 槽罐号 | 品级 | 容积 | 压力 | 结论 | 原因码（中文裁定依据） | 撤回/验收复查 |")
    lines.append("|---|---|---:|---:|---|---|---|")
    for adj in result.adjudications:
        if adj.eligible and adj.selected:
            conclusion = "入选精排"
        elif adj.eligible:
            conclusion = "合格但未进本次cut"
        else:
            conclusion = "禁发/落选"
        reasons = "；".join(f"{code}（{_reason_zh(code)}）" for code in adj.exclusion_reason_codes) or "—"
        rev_note = "—"
        if adj.revocation_records:
            parts = []
            for rev in adj.revocation_records:
                parts.append(
                    f"{rev['revocation_id']}->{rev.get('cert_id') or rev.get('tank_id')}"
                    f"（生效 {rev['effective_from_utc']}，{'已生效' if rev['effective_at_adjudication'] else '未生效'}）"
                )
            if adj.acceptance_recheck and adj.acceptance_recheck.get("retroactive_revocation_applied"):
                recheck = adj.acceptance_recheck
                rev_note = (
                    f"撤回记录：{'；'.join(parts)}；原验收时点 {recheck['at_utc']} 复查结论="
                    f"{'禁发' if not recheck['allowed'] else '放行'}，原因含 {RC_REVOKED}"
                )
            else:
                rev_note = "撤回记录：" + "；".join(parts)
        elif adj.acceptance_recheck is not None and not adj.eligible:
            rb = adj.acceptance_recheck["baseline_gate_verdict"]
            rev_note = f"原验收 {adj.acceptance_recheck['at_utc']} 门禁基线 allowed={rb['allowed']}"
        lines.append(
            f"| `{adj.tank_id}` | {adj.grade} | {adj.volume_m3} | {adj.pressure_mpa} | {conclusion} | {reasons} | {rev_note} |"
        )
    lines.append("")
    lines.append("## 三、裁定口径与并发隔离声明")
    lines.append("")
    lines.append(
        "1. **压力接入依据**：以目标工位登记的接入压力闭区间为准；工艺目标压力仅参与精排贴近度排序。"
        "贴近目标但落在工位窗口内的罐（如偏差 ±0.05~0.06 MPa）不因卡死目标而漏选；超出窗口者即使在全厂政策安全带内也裁定不可接入。"
    )
    lines.append(
        "2. **硬门槛优先于分数**：工艺单显式要求的品级（"
        f"≥{req.get('required_grade') or '—'}）与最小容积（≥{req.get('min_volume_m3') or '—'} m³）先于融合排序裁定，不达标者不进入精排。"
    )
    lines.append(
        "3. **撤回溯及复查**：本单资料包中的证书撤回记录生效后，对原验收时点的复查同样叠加 `CERTIFICATE_REVOKED`，结论为禁发。"
    )
    lines.append(
        "4. **按单资料隔离**：每条裁定均携带本单资料指纹；并发核验同一槽罐的其他调拨单只使用其各自资料包与独立裁定上下文，"
        "精排入选与禁发结论互不串用。"
    )
    lines.append("")
    lines.append(f"_生成时间（UTC）：{result.generated_at_utc}_")
    return "\n".join(lines) + "\n"


def render_roster_csv(result: TransferRosterResult) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "roster_rank",
            "fine_rank",
            "tank_id",
            "order_id",
            "material_fingerprint",
            "grade",
            "volume_m3",
            "pressure_mpa",
            "pressure_target_mpa",
            "pressure_delta_to_target_mpa",
            "workstation_window_min_mpa",
            "workstation_window_max_mpa",
            "pressure_within_workstation",
            "home_bay",
            "target_bay",
            "cross_bay_transfer",
            "fused_recall_score",
            "debiased_score",
            "calibrated_prob",
            "matched_cert_id",
        ]
    )
    for entry in result.roster:
        pb = entry.pressure_basis
        writer.writerow(
            [
                entry.roster_rank,
                entry.fine_rank,
                entry.tank_id,
                entry.order_id,
                entry.material_fingerprint,
                entry.grade,
                entry.volume_m3,
                entry.pressure_mpa,
                pb["target_pressure_mpa"],
                pb["delta_to_target_mpa"],
                pb["window_mpa"][0],
                pb["window_mpa"][1],
                int(pb["within_connection_window"]),
                entry.home_bay,
                entry.target_bay,
                int(entry.cross_bay_transfer),
                f"{entry.fused_recall_score:.8f}",
                f"{entry.debiased_score:.8f}",
                f"{entry.calibrated_prob:.8f}",
                entry.matched_cert_id or "",
            ]
        )
    return buffer.getvalue()


def write_bundle_artifacts(bundle_result: TransferBundleResult, out_dir: str | Path) -> dict[str, str]:
    """Write bundle JSON plus the primary order's Markdown/CSV roster artifacts."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    bundle_json = out_path / f"transfer_roster_{bundle_result.bundle_id}.json"
    bundle_json.write_text(
        json.dumps(bundle_result.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    primary = bundle_result.primary_result()
    artifacts = {"bundle_json": str(bundle_json)}
    if primary is not None:
        primary_json = out_path / f"transfer_roster_{primary.order_id}.json"
        primary_json.write_text(
            json.dumps(primary.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        date_tag = (primary.times.get("adjudication_time_utc") or primary.generated_at_utc)[:10].replace("-", "")
        md_path = out_path / f"可发运槽罐名单_{primary.target_bay}_{date_tag}.md"
        md_path.write_text(render_roster_markdown(primary), encoding="utf-8")
        csv_path = out_path / f"可发运槽罐名单_{primary.target_bay}_{date_tag}.csv"
        # utf-8-sig lets spreadsheet tools detect Chinese headers correctly.
        csv_path.write_text(render_roster_csv(primary), encoding="utf-8-sig")
        artifacts.update(
            {
                "primary_order_json": str(primary_json),
                "markdown_roster": str(md_path),
                "csv_roster": str(csv_path),
            }
        )
    return artifacts
