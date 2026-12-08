"""Command-line entrypoint supporting demo, degraded, recall, policy, and eval subcommands."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .argon_policy_vault import PolicyVaultError
from .argon_req_lexer import ReqLexerError
from .permit_wal_db import StalePolicyVersionError
from .pipeline import CryoArgonOrchestrator, default_repo_root
from .transfer_desk import (
    TransferDeskError,
    TransferDeskService,
    TransferOrder,
    WorkstationRegistry,
    load_transfer_manifest,
    write_bundle_artifacts,
)
from .vapor_ips_ranker import (
    BatchScoreItem,
    decimal_logsumexp_oracle,
    stable_logsumexp,
)


def _emit_json(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return exit_code


def _cmd_demo(args: argparse.Namespace) -> int:
    orch = CryoArgonOrchestrator(db_path=args.db)
    try:
        res = orch.run_dispatch_pipeline(
            raw_query="6N液氩 O2<=0.5ppm N2<=1.2ppm H2O<=0.8ppm 1.6MPa CZ-Bay-A",
            eval_time_utc=args.eval_time,
            top_k=args.top_k,
        )
        return _emit_json({"command": "demo", "ok": True, "result": res})
    finally:
        orch.close()


def _cmd_degraded(args: argparse.Namespace) -> int:
    root = default_repo_root()
    dirty_req_path = root / "sample_data" / "dirty_argon_requests.json"
    eval_bench_path = root / "sample_data" / "argon_eval_cases.json"

    with tempfile.TemporaryDirectory() as tmp_dir:
        blocker = Path(tmp_dir) / "blocker_file"
        blocker.write_text("regular-file-blocker", encoding="utf-8")
        unwritable_db = blocker / "nested.sqlite"

        orch = CryoArgonOrchestrator(db_path=unwritable_db)
        try:
            dirty_payload = (
                json.loads(dirty_req_path.read_text(encoding="utf-8-sig"))
                if dirty_req_path.is_file()
                else {"requests": [{"query": "\ufeff\u200b６Ｎ液氩 O2<=500ppb 16bar"}]}
            )
            first_query = dirty_payload["requests"][0]["query"]
            dispatch_res = orch.run_dispatch_pipeline(
                raw_query=first_query,
                eval_time_utc="2026-12-06T08:00:00Z",
                top_k=4,
            )

            eval_cases = (
                json.loads(eval_bench_path.read_text(encoding="utf-8-sig")).get("cases", [])
                if eval_bench_path.is_file()
                else [
                    {"query_id": "Q-EMPTY-REL", "bucket": "all_neg", "predicted_ids": ["DEWAR-AR-101"], "relevant_ids": []},
                    {"query_id": "Q-EMPTY-PRED", "bucket": "empty_pred", "predicted_ids": [], "relevant_ids": ["DEWAR-AR-101"]},
                ]
            )
            eval_res = orch.evaluate_cases(eval_cases, k=5)

            extreme_logits = [500.0, 499.0, -500.0]
            lse_float = stable_logsumexp(extreme_logits)
            lse_dec = float(decimal_logsumexp_oracle(extreme_logits))
            b1 = orch.ranker.score_batch([BatchScoreItem("S1", (1.2, 2.4, -0.5), (1, 1, 1))])
            b2 = orch.ranker.score_batch(
                [
                    BatchScoreItem("S1", (1.2, 2.4, -0.5, 999.0, -999.0), (1, 1, 1, 0, 0)),
                    BatchScoreItem("S2", (0.1, 0.2, 0.3, 0.4, 0.5), (1, 1, 1, 1, 1)),
                ]
            )
            batch_diff = abs(b1[0].invariant_score - b2[0].invariant_score)

            return _emit_json(
                {
                    "command": "degraded",
                    "ok": True,
                    "storage_fallback": {
                        "storage_mode": orch.db.storage_mode,
                        "degraded_reason": orch.db.degraded_reason,
                    },
                    "dispatch_degraded": dispatch_res,
                    "eval_degraded": eval_res,
                    "numerical_guards": {
                        "logsumexp_500_abs_err": abs(lse_float - lse_dec),
                        "batch_invariance_diff": batch_diff,
                    },
                }
            )
        finally:
            orch.close()


def _cmd_recall(args: argparse.Namespace) -> int:
    orch = CryoArgonOrchestrator(db_path=args.db)
    try:
        res = orch.run_dispatch_pipeline(
            raw_query=args.query,
            eval_time_utc=args.eval_time,
            bay_override=args.bay,
            top_k=args.top_k,
            export_path=args.export_json,
        )
        return _emit_json({"command": "recall", "ok": True, "result": res})
    except ReqLexerError as exc:
        return _emit_json({"command": "recall", "ok": False, "error": {"code": exc.code, "message": str(exc)}}, 2)
    finally:
        orch.close()


def _cmd_transfer_roster(args: argparse.Namespace) -> int:
    """Liquid-argon transfer entry: adjudicate order(s) into a shippable roster."""
    root = default_repo_root()
    try:
        desk = TransferDeskService()

        if args.manifest:
            manifest_path = Path(args.manifest)
            bundle = load_transfer_manifest(manifest_path, repo_root=root)
            bundle_result = desk.adjudicate_bundle(bundle, concurrency=not args.sequential)
            out_dir = Path(args.out_dir) if args.out_dir else (root / "output")
            artifacts = write_bundle_artifacts(bundle_result, out_dir)
            summary_orders = []
            for result in bundle_result.results:
                summary_orders.append(
                    {
                        "order_id": result.order_id,
                        "primary": result.primary,
                        "target_bay": result.target_bay,
                        "material_fingerprint": result.material_fingerprint,
                        "roster_ids": result.roster_ids(),
                        "banned_ids": result.banned_ids(),
                    }
                )
            return _emit_json(
                {
                    "command": "transfer-roster",
                    "ok": True,
                    "bundle_id": bundle_result.bundle_id,
                    "concurrency_mode": bundle_result.concurrency_mode,
                    "orders": summary_orders,
                    "artifacts": artifacts,
                }
            )

        if args.order:
            order_raw = json.loads(Path(args.order).read_text(encoding="utf-8-sig"))
            if args.workstations:
                registry = WorkstationRegistry.from_config_file(args.workstations)
            else:
                registry = WorkstationRegistry.from_config_file(
                    root / "configs" / "transfer_workstations.json"
                )
            order = TransferOrder.from_dict(order_raw)
            result = desk.adjudicate_order(order, registry)
            if args.output:
                out_path = Path(args.output)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            return _emit_json(
                {
                    "command": "transfer-roster",
                    "ok": True,
                    "order_id": result.order_id,
                    "material_fingerprint": result.material_fingerprint,
                    "roster_ids": result.roster_ids(),
                    "banned_ids": result.banned_ids(),
                    "result": result.to_dict(),
                    "output": str(args.output) if args.output else None,
                }
            )

        return _emit_json(
            {
                "command": "transfer-roster",
                "ok": False,
                "error": {"code": "MISSING_INPUT", "message": "provide --manifest or --order"},
            },
            2,
        )
    except TransferDeskError as exc:
        return _emit_json(
            {"command": "transfer-roster", "ok": False, "error": {"code": exc.code, "message": str(exc)}},
            2,
        )


def _cmd_policy(args: argparse.Namespace) -> int:
    orch = CryoArgonOrchestrator(db_path=args.db)
    try:
        if args.policy_action == "status":
            active = orch.vault.get_active_policy()
            revs = [r.to_dict() for r in orch.vault.list_revisions()]
            return _emit_json(
                {
                    "command": "policy",
                    "action": "status",
                    "ok": True,
                    "storage_mode": orch.db.storage_mode,
                    "active_policy": active.to_dict(),
                    "revisions": revs,
                }
            )
        if args.policy_action == "publish":
            res = orch.publish_policy(
                expected_version=args.expected_version,
                version_label=args.version_label,
                max_o2_ppm=args.max_o2_ppm,
                max_n2_ppm=args.max_n2_ppm,
                max_h2o_ppm=args.max_h2o_ppm,
                updated_by=args.updated_by,
            )
            return _emit_json({"command": "policy", "action": "publish", "ok": True, "result": res})
        if args.policy_action == "rollback":
            res = orch.rollback_policy(
                expected_version=args.expected_version,
                target_version=args.target_version,
                updated_by=args.updated_by,
            )
            return _emit_json({"command": "policy", "action": "rollback", "ok": True, "result": res})
        return _emit_json({"command": "policy", "ok": False, "error": "UNKNOWN_POLICY_ACTION"}, 2)
    except (StalePolicyVersionError, PolicyVaultError) as exc:
        return _emit_json({"command": "policy", "ok": False, "error": {"code": exc.code, "message": str(exc)}}, 2)
    finally:
        orch.close()


def _cmd_eval(args: argparse.Namespace) -> int:
    root = default_repo_root()
    input_path = Path(args.input) if args.input else (root / "sample_data" / "argon_eval_cases.json")
    if not input_path.is_file():
        return _emit_json(
            {"command": "eval", "ok": False, "error": {"code": "EVAL_INPUT_NOT_FOUND", "message": str(input_path)}},
            2,
        )
    raw = json.loads(input_path.read_text(encoding="utf-8-sig"))
    cases = raw.get("cases", raw) if isinstance(raw, dict) else raw
    orch = CryoArgonOrchestrator(db_path=args.db)
    try:
        summary = orch.evaluate_cases(cases, k=args.k)
        return _emit_json({"command": "eval", "ok": True, "result": summary})
    finally:
        orch.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cryo_argon_recall.cli",
        description="Cryogenic liquid argon Dewar recall, gating, IPS ranking, and audit CLI.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_demo = sub.add_parser("demo", help="Run full sample recall and quarantine pipeline.")
    p_demo.add_argument("--db", default=":memory:")
    p_demo.add_argument("--eval-time", default="2026-12-06T08:00:00Z")
    p_demo.add_argument("--top-k", type=int, default=5)
    p_demo.set_defaults(func=_cmd_demo)

    p_deg = sub.add_parser("degraded", help="Run dirty-input, expired/overlap, unwritable-path, and empty-eval scenarios.")
    p_deg.set_defaults(func=_cmd_degraded)

    p_rec = sub.add_parser("recall", help="Recall and gate liquid argon Dewars for a demand query.")
    p_rec.add_argument("--query", required=True)
    p_rec.add_argument("--bay", default=None)
    p_rec.add_argument("--eval-time", default="2026-12-06T08:00:00Z")
    p_rec.add_argument("--top-k", type=int, default=5)
    p_rec.add_argument("--db", default=":memory:")
    p_rec.add_argument("--export-json", default=None)
    p_rec.set_defaults(func=_cmd_recall)

    p_tr = sub.add_parser(
        "transfer-roster",
        help="Liquid-argon transfer entry: adjudicate a manifest/order into a shippable roster.",
    )
    p_tr.add_argument("--manifest", default=None, help="Transfer bundle JSON (orders + paths).")
    p_tr.add_argument("--order", default=None, help="Single transfer order JSON.")
    p_tr.add_argument("--workstations", default=None, help="Workstation connection-basis JSON for --order.")
    p_tr.add_argument("--out-dir", default=None, help="Directory for roster artifacts (manifest mode).")
    p_tr.add_argument("--output", default=None, help="Output JSON path for a single --order.")
    p_tr.add_argument("--sequential", action="store_true", help="Adjudicate bundle orders sequentially.")
    p_tr.set_defaults(func=_cmd_transfer_roster)

    p_pol = sub.add_parser("policy", help="Inspect, publish, or roll back inspection/impurity policy versions.")
    p_pol.add_argument("--db", default=":memory:")
    pol_sub = p_pol.add_subparsers(dest="policy_action", required=True)

    pol_status = pol_sub.add_parser("status", help="Show active policy revision and history.")
    pol_status.add_argument("--db", default=":memory:")
    pol_status.set_defaults(func=_cmd_policy)

    pol_pub = pol_sub.add_parser("publish", help="Publish new policy revision with optimistic version lock.")
    pol_pub.add_argument("--db", default=":memory:")
    pol_pub.add_argument("--expected-version", type=int, required=True)
    pol_pub.add_argument("--version-label", default=None)
    pol_pub.add_argument("--max-o2-ppm", type=float, default=None)
    pol_pub.add_argument("--max-n2-ppm", type=float, default=None)
    pol_pub.add_argument("--max-h2o-ppm", type=float, default=None)
    pol_pub.add_argument("--updated-by", default="cli-operator")
    pol_pub.set_defaults(func=_cmd_policy)

    pol_rb = pol_sub.add_parser("rollback", help="Roll back policy to an earlier version_seq.")
    pol_rb.add_argument("--db", default=":memory:")
    pol_rb.add_argument("--expected-version", type=int, required=True)
    pol_rb.add_argument("--target-version", type=int, required=True)
    pol_rb.add_argument("--updated-by", default="cli-operator")
    pol_rb.set_defaults(func=_cmd_policy)

    p_eval = sub.add_parser("eval", help="Run offline ranking evaluation metrics.")
    p_eval.add_argument("--input", default=None)
    p_eval.add_argument("--k", type=int, default=5)
    p_eval.add_argument("--db", default=":memory:")
    p_eval.set_defaults(func=_cmd_eval)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
