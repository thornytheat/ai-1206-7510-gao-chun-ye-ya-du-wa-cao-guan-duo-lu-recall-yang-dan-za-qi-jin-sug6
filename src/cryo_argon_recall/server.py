"""Standard-library ThreadingHTTPServer exposing cryogenic liquid argon recall & compliance APIs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .argon_policy_vault import PolicyVaultError
from .argon_req_lexer import ReqLexerError
from .cryo_tank_recall import RecallQueryProfile
from .impurity_permit_gate import PolicyLimits
from .permit_wal_db import StalePolicyVersionError
from .pipeline import CryoArgonOrchestrator
from .tank_quota_alloc import BayDemandSpec, QuotaAllocationError
from .transfer_desk import (
    TransferDeskService,
    TransferOrder,
    WorkstationRegistry,
)
from .vapor_ips_ranker import BatchScoreItem, RankCandidateInput

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service liveness, storage mode, and active config_hash"},
    {"method": "GET", "path": "/routes", "summary": "Complete HTTP endpoint catalog"},
    {"method": "POST", "path": "/api/lexer/parse", "summary": "Normalize demand text, ppm impurities, and MPa pressure"},
    {"method": "POST", "path": "/api/recall/fuse", "summary": "Three-channel Dewar recall with Z-Score + RRF fusion"},
    {"method": "POST", "path": "/api/gate/check", "summary": "UTC half-open inspection and impurity ppm gating"},
    {"method": "POST", "path": "/api/ranker/score", "summary": "IPS propensity debiasing and batch-invariant scoring"},
    {"method": "POST", "path": "/api/alloc/assign", "summary": "Hamilton largest-remainder puller bay quota allocation"},
    {"method": "GET", "path": "/api/policy/active", "summary": "Fetch active policy version and config_hash"},
    {"method": "GET", "path": "/api/policy/revisions", "summary": "List historical policy revisions"},
    {"method": "POST", "path": "/api/policy/publish", "summary": "Publish policy revision with optimistic version lock"},
    {"method": "POST", "path": "/api/policy/rollback", "summary": "Roll back policy to an earlier revision"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "Read hash-chained dispatch and quarantine entries"},
    {"method": "GET", "path": "/api/ledger/verify", "summary": "Verify SHA-256 hash chain integrity"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomically export ledger JSON snapshot"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Run offline MRR/NDCG@k/Recall@k evaluation"},
    {"method": "POST", "path": "/api/dispatch/recommend", "summary": "Run full end-to-end recall and quarantine pipeline"},
    {"method": "POST", "path": "/api/transfer/roster", "summary": "Transfer-desk adjudication: hard grade/volume gates, workstation pressure basis, revocation recheck, per-order isolated roster"},
]


class ApiBadRequestError(ValueError):
    """Raised when an HTTP request carries invalid JSON or domain arguments."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class CryoArgonHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared CryoArgonOrchestrator instance."""

    def __init__(
        self,
        server_address: tuple[str, int],
        orchestrator: CryoArgonOrchestrator,
        export_dir: str | Path = "/app/data/exports",
    ) -> None:
        self.orchestrator = orchestrator
        self.export_dir = Path(export_dir)
        super().__init__(server_address, CryoArgonRequestHandler)


class CryoArgonRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request router for CryoArgon Recall."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ApiBadRequestError("MISSING_CONTENT_LENGTH", "Content-Length header is required")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ApiBadRequestError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer") from exc
        if length <= 0 or length > 2_000_000:
            raise ApiBadRequestError("INVALID_BODY_SIZE", "Request body must be between 1 and 2,000,000 bytes")
        raw_bytes = self.rfile.read(length)
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiBadRequestError("INVALID_JSON", f"Malformed JSON body: {exc}") from exc
        if not isinstance(decoded, dict):
            raise ApiBadRequestError("JSON_OBJECT_REQUIRED", "JSON payload must be an object")
        return decoded

    @property
    def _orch(self) -> CryoArgonOrchestrator:
        return self.server.orchestrator  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            policy = self._orch.vault.get_active_policy()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "cryo_argon_recall",
                    "storage_mode": self._orch.db.storage_mode,
                    "degraded_reason": self._orch.db.degraded_reason,
                    "active_version": policy.version_seq,
                    "config_hash": policy.config_hash,
                    "ledger_entries": len(self._orch.ledger.list_entries()),
                },
            )
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
            return
        if path == "/api/policy/active":
            self._send_json(HTTPStatus.OK, {"policy": self._orch.vault.get_active_policy().to_dict()})
            return
        if path == "/api/policy/revisions":
            revs = [item.to_dict() for item in self._orch.vault.list_revisions()]
            self._send_json(HTTPStatus.OK, {"revisions": revs})
            return
        if path == "/api/ledger/entries":
            entries = [e.to_dict() for e in self._orch.ledger.list_entries()]
            self._send_json(HTTPStatus.OK, {"entries": entries, "count": len(entries)})
            return
        if path == "/api/ledger/verify":
            report = self._orch.ledger.verify_chain()
            self._send_json(HTTPStatus.OK, {"verification": report.to_dict()})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": {"code": "NOT_FOUND", "message": f"Unknown route {path}"}})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/lexer/parse":
                self._handle_lexer(body)
            elif path == "/api/recall/fuse":
                self._handle_recall(body)
            elif path == "/api/gate/check":
                self._handle_gate(body)
            elif path == "/api/ranker/score":
                self._handle_ranker(body)
            elif path == "/api/alloc/assign":
                self._handle_alloc(body)
            elif path == "/api/policy/publish":
                self._handle_policy_publish(body)
            elif path == "/api/policy/rollback":
                self._handle_policy_rollback(body)
            elif path == "/api/ledger/export":
                self._handle_ledger_export(body)
            elif path == "/api/eval/run":
                self._handle_eval(body)
            elif path == "/api/dispatch/recommend":
                self._handle_dispatch(body)
            elif path == "/api/transfer/roster":
                self._handle_transfer_roster(body)
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": {"code": "NOT_FOUND", "message": f"Unknown route {path}"}},
                )
        except StalePolicyVersionError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": {"code": exc.code, "message": str(exc)}})
        except (
            ApiBadRequestError,
            ReqLexerError,
            QuotaAllocationError,
            PolicyVaultError,
            ValueError,
            KeyError,
            TypeError,
            InvalidOperation,
        ) as exc:
            code = getattr(exc, "code", "BAD_REQUEST")
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"code": code, "message": str(exc)}})

    def _handle_lexer(self, body: dict[str, Any]) -> None:
        if "query" not in body:
            raise ApiBadRequestError("MISSING_QUERY", "field 'query' is required")
        spec = self._orch.lexer.parse(
            str(body["query"]),
            bay_override=body.get("bay"),
            min_volume_override=body.get("min_volume_m3"),
        )
        self._send_json(HTTPStatus.OK, {"request_spec": spec.to_dict()})

    def _handle_recall(self, body: dict[str, Any]) -> None:
        if "query" not in body:
            raise ApiBadRequestError("MISSING_QUERY", "field 'query' is required")
        spec = self._orch.lexer.parse(str(body["query"]), bay_override=body.get("bay"))
        raw_tanks = body.get("tanks") if body.get("tanks") is not None else self._orch.seed_tanks
        if not isinstance(raw_tanks, list):
            raise ApiBadRequestError("INVALID_TANKS", "'tanks' must be a list")
        candidates = [self._orch.to_tank_candidate(t) for t in raw_tanks]
        q_prof = RecallQueryProfile(
            target_bay=spec.target_bay,
            required_grade=spec.required_grade,
            max_o2_ppm=spec.max_o2_ppm,
            max_n2_ppm=spec.max_n2_ppm,
            max_h2o_ppm=spec.max_h2o_ppm,
            target_pressure_mpa=spec.target_pressure_mpa,
            min_volume_m3=spec.min_volume_m3,
        )
        top_k = int(body["top_k"]) if body.get("top_k") is not None else None
        res = self._orch.recaller.recall(candidates, q_prof, top_k=top_k)
        self._send_json(HTTPStatus.OK, {"recall": res.to_dict()})

    def _handle_gate(self, body: dict[str, Any]) -> None:
        eval_time = body.get("eval_time_utc")
        if not eval_time or not isinstance(eval_time, str):
            raise ApiBadRequestError("MISSING_EVAL_TIME", "field 'eval_time_utc' is required")
        raw_tanks = body.get("tanks") if body.get("tanks") is not None else self._orch.seed_tanks
        if not isinstance(raw_tanks, list):
            raise ApiBadRequestError("INVALID_TANKS", "'tanks' must be a list")
        policy = self._orch.vault.get_active_policy()
        limits = PolicyLimits(
            config_hash=policy.config_hash,
            max_o2_ppm=policy.max_o2_ppm,
            max_n2_ppm=policy.max_n2_ppm,
            max_h2o_ppm=policy.max_h2o_ppm,
            max_jacket_vacuum_pa=policy.max_jacket_vacuum_pa,
            min_pressure_mpa=policy.min_pressure_mpa,
            max_pressure_mpa=policy.max_pressure_mpa,
        )
        inputs = [self._orch.to_compliance_input(t) for t in raw_tanks]
        summary = self._orch.gate.gate_batch(inputs, limits=limits, eval_time_utc=eval_time)
        self._send_json(HTTPStatus.OK, {"gate": summary.to_dict()})

    def _handle_ranker(self, body: dict[str, Any]) -> None:
        policy = self._orch.vault.get_active_policy()
        temperature = float(body.get("temperature", policy.temperature))
        if "batch_items" in body:
            batch_items = [
                BatchScoreItem(
                    item_id=str(item["item_id"]),
                    logits=tuple(float(v) for v in item["logits"]),
                    mask=tuple(int(m) for m in item["mask"]),
                )
                for item in body["batch_items"]
            ]
            outputs = [o.to_dict() for o in self._orch.ranker.score_batch(batch_items, temperature=temperature)]
            self._send_json(HTTPStatus.OK, {"batch_scores": outputs})
            return
        raw_cands = body.get("candidates")
        if not isinstance(raw_cands, list):
            raise ApiBadRequestError("MISSING_CANDIDATES", "'candidates' or 'batch_items' is required")
        inputs = [
            RankCandidateInput(
                tank_id=str(c["tank_id"]),
                fused_recall_score=float(c["fused_recall_score"]),
                historical_ctr=float(c.get("historical_ctr", 0.5)),
                exposure_propensity=float(c.get("exposure_propensity", 0.5)),
                historical_slot=int(c.get("historical_slot", 1)),
                raw_logit=float(c.get("raw_logit", c["fused_recall_score"])),
            )
            for c in raw_cands
        ]
        diag = self._orch.ranker.rerank(
            inputs,
            config_hash=policy.config_hash,
            temperature=temperature,
            min_propensity=policy.min_propensity,
        )
        self._send_json(HTTPStatus.OK, {"ranking": diag.to_dict()})

    def _handle_alloc(self, body: dict[str, Any]) -> None:
        if "total_slots" not in body or "total_volume_m3" not in body:
            raise ApiBadRequestError("MISSING_ALLOC_FIELDS", "'total_slots' and 'total_volume_m3' are required")
        raw_bays = body.get("bays") if body.get("bays") is not None else self._orch.seed_bays
        bays = [self._orch.to_bay_spec(b) for b in raw_bays]
        plan = self._orch.allocator.allocate(
            bays=bays,
            total_slots=int(body["total_slots"]),
            total_volume_m3=Decimal(str(body["total_volume_m3"])),
            ranked_tank_ids=[str(t) for t in (body.get("ranked_tank_ids") or [])],
        )
        self._send_json(HTTPStatus.OK, {"allocation": plan.to_dict()})

    def _handle_policy_publish(self, body: dict[str, Any]) -> None:
        if "expected_version" not in body:
            raise ApiBadRequestError("MISSING_EXPECTED_VERSION", "field 'expected_version' is required")
        res = self._orch.publish_policy(
            expected_version=int(body["expected_version"]),
            version_label=body.get("version_label"),
            max_o2_ppm=body.get("max_o2_ppm"),
            max_n2_ppm=body.get("max_n2_ppm"),
            max_h2o_ppm=body.get("max_h2o_ppm"),
            max_jacket_vacuum_pa=body.get("max_jacket_vacuum_pa"),
            min_pressure_mpa=body.get("min_pressure_mpa"),
            max_pressure_mpa=body.get("max_pressure_mpa"),
            min_propensity=body.get("min_propensity"),
            rrf_k=body.get("rrf_k"),
            temperature=body.get("temperature"),
            channel_weights=body.get("channel_weights"),
            updated_by=str(body.get("updated_by", "http-operator")),
        )
        self._send_json(HTTPStatus.OK, {"policy_mutation": res})

    def _handle_policy_rollback(self, body: dict[str, Any]) -> None:
        if "expected_version" not in body or "target_version" not in body:
            raise ApiBadRequestError("MISSING_VERSION_FIELDS", "'expected_version' and 'target_version' are required")
        res = self._orch.rollback_policy(
            expected_version=int(body["expected_version"]),
            target_version=int(body["target_version"]),
            updated_by=str(body.get("updated_by", "http-operator")),
        )
        self._send_json(HTTPStatus.OK, {"policy_mutation": res})

    def _handle_ledger_export(self, body: dict[str, Any]) -> None:
        filename = Path(str(body.get("filename", "argon_ledger_snapshot.json"))).name
        if not filename.endswith(".json"):
            raise ApiBadRequestError("INVALID_EXPORT_FILENAME", "export filename must end with .json")
        out_path = self.server.export_dir / filename  # type: ignore[attr-defined]
        receipt = self._orch.ledger.export_atomic_json(out_path)
        self._send_json(HTTPStatus.OK, {"export_receipt": receipt.to_dict()})

    def _handle_eval(self, body: dict[str, Any]) -> None:
        cases = body.get("cases")
        if not isinstance(cases, list):
            raise ApiBadRequestError("MISSING_EVAL_CASES", "field 'cases' must be a list")
        k = int(body.get("k", 5))
        summary = self._orch.evaluate_cases(cases, k=k)
        self._send_json(HTTPStatus.OK, {"eval_summary": summary})

    def _handle_dispatch(self, body: dict[str, Any]) -> None:
        if "query" not in body:
            raise ApiBadRequestError("MISSING_QUERY", "field 'query' is required")
        res = self._orch.run_dispatch_pipeline(
            raw_query=str(body["query"]),
            eval_time_utc=body.get("eval_time_utc"),
            bay_override=body.get("bay"),
            top_k=int(body.get("top_k", 5)),
            tanks_override=body.get("tanks"),
            bays_override=body.get("bays"),
        )
        self._send_json(HTTPStatus.OK, res)

    def _handle_transfer_roster(self, body: dict[str, Any]) -> None:
        """Adjudicate one transfer order packet via the transfer desk.

        Body is either the order object itself or ``{"order": {...},
        "workstations": [...]}``. Workstation basis may be supplied inline;
        otherwise the shipped ``configs/transfer_workstations.json`` registry
        is used.
        """
        order_raw = body.get("order", body)
        if not isinstance(order_raw, dict) or "order_id" not in order_raw:
            raise ApiBadRequestError("MISSING_ORDER", "transfer order object with 'order_id' is required")
        ws_raw = body.get("workstations")
        if ws_raw is not None:
            if not isinstance(ws_raw, list):
                raise ApiBadRequestError("INVALID_WORKSTATIONS", "'workstations' must be a list")
            registry = WorkstationRegistry.from_dicts(ws_raw)
        else:
            registry = WorkstationRegistry.from_config_file(
                Path(__file__).resolve().parents[2] / "configs" / "transfer_workstations.json"
            )
        order = TransferOrder.from_dict(order_raw)
        desk = TransferDeskService(policy=self._orch.vault.get_active_policy())
        result = desk.adjudicate_order(order, registry)
        self._send_json(HTTPStatus.OK, {"ok": True, "transfer_roster": result.to_dict()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run CryoArgon Recall HTTP API server.")
    parser.add_argument("--host", default=os.environ.get("CRYO_ARGON_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CRYO_ARGON_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("CRYO_ARGON_DB_PATH", ":memory:"))
    parser.add_argument("--export-dir", default=os.environ.get("CRYO_ARGON_EXPORT_DIR", "/tmp/cryo_argon_exports"))
    args = parser.parse_args(argv)

    orch = CryoArgonOrchestrator(db_path=args.db)
    server = CryoArgonHttpServer((args.host, args.port), orchestrator=orch, export_dir=args.export_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        orch.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
