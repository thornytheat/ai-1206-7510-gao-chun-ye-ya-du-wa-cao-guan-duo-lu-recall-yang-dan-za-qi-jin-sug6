"""End-to-end integration tests for pipeline, CLI, HTTP server, and fallback resilience."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cryo_argon_recall.cli import main as cli_main
from cryo_argon_recall.pipeline import CryoArgonOrchestrator, default_repo_root
from cryo_argon_recall.server import CryoArgonHttpServer


class TestEndToEnd(unittest.TestCase):
    def test_pipeline_separates_supply_pool_and_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            export_file = Path(tmp_dir) / "ledger.json"
            orch = CryoArgonOrchestrator(db_path=Path(tmp_dir) / "e2e.sqlite")
            try:
                res = orch.run_dispatch_pipeline(
                    raw_query="\ufeff\u200b6N液氩 O2<=0.5ppm N2<=1.2ppm H2O<=0.8ppm 1.6MPa CZ-Bay-A",
                    eval_time_utc="2026-12-06T08:00:00Z",
                    top_k=4,
                    export_path=export_file,
                )
                approved = set(res["gate"]["approved_ids"])
                quarantined = set(res["gate"]["quarantined_ids"])

                # DEWAR-AR-104 (O2=1.35), DEWAR-AR-105 (expired 2026-10-01), DEWAR-AR-107 (N2=2.45), DEWAR-AR-108 (overlap)
                self.assertTrue({"DEWAR-AR-104", "DEWAR-AR-105", "DEWAR-AR-107", "DEWAR-AR-108"}.issubset(quarantined))
                self.assertIn("DEWAR-AR-101", approved)
                self.assertIn("DEWAR-AR-103", approved)
                self.assertTrue(res["bay_allocation"]["slot_conservation_ok"])
                self.assertTrue(res["bay_allocation"]["volume_conservation_ok"])
                self.assertTrue(res["ledger_verification"]["valid"])
                self.assertTrue(export_file.is_file())
            finally:
                orch.close()

    def test_policy_publish_invalidates_downstream_and_changes_gate_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            orch = CryoArgonOrchestrator(db_path=Path(tmp_dir) / "policy_e2e.sqlite")
            try:
                # Initially DEWAR-AR-102 (o2=0.35) passes default 0.8 ppm query
                res1 = orch.run_dispatch_pipeline(
                    raw_query="5.5N 液氩 1.6MPa",
                    eval_time_utc="2026-12-06T08:00:00Z",
                )
                self.assertIn("DEWAR-AR-102", res1["gate"]["approved_ids"])

                # Publish stricter O2 policy (0.30 ppm) -> invalidates gate, ranker, ledger caches
                pub = orch.publish_policy(expected_version=1, max_o2_ppm=0.30, version_label="ultra-strict-o2")
                self.assertEqual(pub["snapshot"]["version_seq"], 2)
                self.assertIn("impurity_permit_gate", pub["invalidated_targets"])
                self.assertIn("vapor_ips_ranker", pub["invalidated_targets"])
                self.assertIn("cryo_audit_ledger", pub["invalidated_targets"])

                res2 = orch.run_dispatch_pipeline(
                    raw_query="5.5N 液氩 1.6MPa",
                    eval_time_utc="2026-12-06T08:00:00Z",
                )
                self.assertIn("DEWAR-AR-102", res2["gate"]["quarantined_ids"])
            finally:
                orch.close()

    def test_unwritable_blocker_file_fallback_in_orchestrator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocker = Path(tmp_dir) / "blocker_file"
            blocker.write_text("regular-file", encoding="utf-8")
            orch = CryoArgonOrchestrator(db_path=blocker / "nested.sqlite")
            try:
                self.assertEqual(orch.db.storage_mode, "memory_fallback")
                res = orch.run_dispatch_pipeline("6N 1.6MPa", eval_time_utc="2026-12-06T08:00:00Z")
                self.assertEqual(res["storage_mode"], "memory_fallback")
                self.assertTrue(res["ledger_verification"]["valid"])
            finally:
                orch.close()

    def test_cli_subcommands_return_structured_json(self) -> None:
        root = default_repo_root()
        for cmd in (["demo"], ["degraded"], ["eval", "--k", "4"], ["recall", "--query", "6N 1.6MPa"]):
            proc = subprocess.run(
                [sys.executable, "-m", "cryo_argon_recall.cli", *cmd],
                cwd=str(root),
                env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed["ok"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = str(Path(tmp_dir) / "cli_pol.sqlite")
            rc_pub = cli_main(
                ["policy", "publish", "--db", db_path, "--expected-version", "1", "--max-o2-ppm", "0.45"]
            )
            self.assertEqual(rc_pub, 0)
            rc_stale = cli_main(
                ["policy", "publish", "--db", db_path, "--expected-version", "1", "--max-o2-ppm", "0.9"]
            )
            self.assertEqual(rc_stale, 2)

    def test_http_server_routes_and_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            orch = CryoArgonOrchestrator(db_path=Path(tmp_dir) / "http.sqlite")
            server = CryoArgonHttpServer(("127.0.0.1", 0), orchestrator=orch, export_dir=Path(tmp_dir) / "exports")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))["routes"]
                    self.assertGreaterEqual(len(routes), 12)

                req = urllib.request.Request(
                    f"{base}/api/dispatch/recommend",
                    data=json.dumps({"query": "6N O2<=0.5ppm 1.6MPa", "eval_time_utc": "2026-12-06T08:00:00Z"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ledger_verification"]["valid"])

                # Invalid empty query must return HTTP 400
                bad_req = urllib.request.Request(
                    f"{base}/api/lexer/parse",
                    data=json.dumps({"query": "\ufeff\u200b   "}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(http_err.exception.code, 400)

                # Malformed JSON must return HTTP 400
                malformed_req = urllib.request.Request(
                    f"{base}/api/eval/run",
                    data=b"{not-valid-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as json_err:
                    urllib.request.urlopen(malformed_req, timeout=3)
                self.assertEqual(json_err.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                orch.close()
                thread.join(timeout=2)

    def test_sample_dirty_files_load_and_evaluate(self) -> None:
        root = default_repo_root()
        dirty_reqs = json.loads((root / "sample_data" / "dirty_argon_requests.json").read_text(encoding="utf-8-sig"))
        dirty_tanks = json.loads((root / "sample_data" / "dirty_dewar_inventory.json").read_text(encoding="utf-8-sig"))
        eval_cases = json.loads((root / "sample_data" / "argon_eval_cases.json").read_text(encoding="utf-8-sig"))

        orch = CryoArgonOrchestrator(db_path=":memory:")
        try:
            for item in dirty_reqs["requests"]:
                res = orch.run_dispatch_pipeline(
                    raw_query=item["query"],
                    eval_time_utc=dirty_tanks["eval_time_utc"],
                    tanks_override=dirty_tanks["tanks"],
                )
                self.assertEqual(len(res["gate"]["quarantined_ids"]), 3)
            ev = orch.evaluate_cases(eval_cases["cases"], k=5)
            self.assertIn("all_negative_quarantined", ev["all_negative_buckets"])
        finally:
            orch.close()


if __name__ == "__main__":
    unittest.main()
