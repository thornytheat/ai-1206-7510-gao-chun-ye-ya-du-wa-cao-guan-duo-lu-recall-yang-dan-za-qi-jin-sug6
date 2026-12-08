"""Tests for the liquid-argon transfer adjudication entry (transfer_desk).

Covers the four adjudication rules from the dispatch task:
1. Workstation connection-basis pressure window (not exact-target clamp,
   not the wide plant safety band) decides fine-schedule admission.
2. Explicit process-order grade / minimum-volume are hard gates that beat
   any fused score.
3. Effective late certificate revocation records ban the tank even when the
   original acceptance timestamp is re-checked.
4. Concurrent verification of the same tank by different orders yields
   per-order-material results; shared caches cannot cross-wire verdicts.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from cryo_argon_recall.cli import main as cli_main
from cryo_argon_recall.impurity_permit_gate import (
    ImpurityPermitGateService,
    InspectionCertificate,
    PolicyLimits,
    TankComplianceInput,
)
from cryo_argon_recall.cryo_tank_recall import RecallQueryProfile, TankCandidate
from cryo_argon_recall.pipeline import CryoArgonOrchestrator, default_repo_root
from cryo_argon_recall.server import CryoArgonHttpServer
from cryo_argon_recall.transfer_desk import (
    RC_GRADE_NOT_MET,
    RC_REVOKED,
    RC_VOLUME_NOT_MET,
    RC_WS_NOT_FOUND,
    RC_WS_PRESSURE,
    CertificateRevocation,
    ProcessRequirement,
    TransferBundle,
    TransferDeskError,
    TransferDeskService,
    TransferOrder,
    WorkstationBasis,
    WorkstationRegistry,
    load_transfer_manifest,
)

ROOT = default_repo_root()
MANIFEST = ROOT / "sample_data" / "transfer_dispatch_20261208.json"
WORKSTATIONS_CONFIG = ROOT / "configs" / "transfer_workstations.json"

CLEAN_CERT = (
    InspectionCertificate("C-SHARED", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
)


def make_tank(tank_id: str, **overrides) -> dict:
    tank = {
        "tank_id": tank_id,
        "grade": "6N",
        "o2_ppm": 0.22,
        "n2_ppm": 0.60,
        "h2o_ppm": 0.30,
        "pressure_mpa": 1.62,
        "jacket_vacuum_pa": 0.10,
        "volume_m3": "12.0",
        "boiloff_rate_pct_day": 0.18,
        "route_distance_km": 1.0,
        "home_bay": "CZ-Bay-A",
        "historical_slot": 2,
        "exposure_propensity": 0.6,
        "historical_ctr": 0.85,
        "inspections": [
            {"cert_id": "C-SHARED", "valid_from_utc": "2026-01-01T00:00:00Z", "valid_until_utc": "2027-01-01T00:00:00Z"}
        ],
    }
    tank.update(overrides)
    return tank


def make_registry() -> WorkstationRegistry:
    return WorkstationRegistry(
        [
            WorkstationBasis(
                workstation_id="WS-T",
                bay_id="CZ-Bay-A",
                name="Test workstation",
                inlet_pressure_min_mpa=1.45,
                inlet_pressure_max_mpa=1.80,
                process_target_pressure_mpa=1.60,
                basis_ref="TEST-WS-1",
            )
        ]
    )


def make_order(
    order_id: str = "ORD-TEST",
    *,
    tanks=None,
    revocations=(),
    grade: str | None = "6N",
    min_volume: float | None = 10.0,
    acceptance: str | None = "2026-12-01T08:00:00Z",
    adjudication: str = "2026-12-08T08:00:00Z",
    top_k: int | None = 10,
) -> TransferOrder:
    req = ProcessRequirement(
        required_grade=grade,
        min_volume_m3=min_volume,
        target_pressure_mpa=1.60,
        max_o2_ppm=0.5,
        max_n2_ppm=1.2,
        max_h2o_ppm=0.8,
    )
    return TransferOrder(
        order_id=order_id,
        target_bay="CZ-Bay-A",
        workstation_id="WS-T",
        acceptance_time_utc=acceptance,
        adjudication_time_utc=adjudication,
        requirement=req,
        tanks=tuple(tanks if tanks is not None else [make_tank("T-SHARED")]),
        revocations=tuple(revocations),
        top_k=top_k,
    )


class TestShippedScenarioBundle(unittest.TestCase):
    """End-to-end adjudication of the committed 2026-12-08 scenario bundle."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_transfer_manifest(MANIFEST, repo_root=ROOT)
        cls.desk = TransferDeskService()
        cls.bundle_result = cls.desk.adjudicate_bundle(cls.bundle)
        cls.primary = cls.bundle_result.primary_result()
        cls.concurrent = next(r for r in cls.bundle_result.results if not r.primary)

    def test_bundle_ran_concurrently_with_two_orders(self) -> None:
        self.assertEqual(self.bundle_result.concurrency_mode, "thread_pool")
        self.assertEqual([r.order_id for r in self.bundle_result.results],
                         ["TR-20261208-CZA-01", "TR-20261208-CZA-02"])
        self.assertIsNotNone(self.primary)

    def test_primary_roster_matches_adjudication_rules(self) -> None:
        # Primary packet carries the late revocation for DEWAR-AR-101 and the
        # four rule-witness tanks. The issued fine roster is exactly these
        # three survivors in deterministic IPS order.
        self.assertEqual(
            self.primary.roster_ids(),
            ["DEWAR-AR-103", "DEWAR-TR-201", "DEWAR-AR-106"],
        )
        ids_in_roster = set(self.primary.roster_ids())
        self.assertNotIn("DEWAR-AR-101", ids_in_roster)
        self.assertNotIn("DEWAR-TR-203", ids_in_roster)  # grade 5.5N < 6N
        self.assertNotIn("DEWAR-TR-204", ids_in_roster)  # volume 8.6 < 10
        self.assertNotIn("DEWAR-TR-202", ids_in_roster)  # pressure 2.05 > ws max 1.80
        self.assertNotIn("DEWAR-AR-102", ids_in_roster)  # grade 5.5N
        self.assertNotIn("DEWAR-AR-108", ids_in_roster)  # overlapping certs

    def test_revocation_bans_at_current_and_original_acceptance(self) -> None:
        adj = self.primary.adjudication("DEWAR-AR-101")
        self.assertIsNotNone(adj)
        self.assertFalse(adj.eligible)
        self.assertIn(RC_REVOKED, adj.exclusion_reason_codes)
        self.assertTrue(any(r["revocation_id"] == "REV-20261207-INSP101A" and r["effective_at_adjudication"]
                           for r in adj.revocation_records))

        recheck = adj.acceptance_recheck
        self.assertIsNotNone(recheck)
        self.assertEqual(recheck["at_utc"], "2026-12-01T08:00:00Z")
        # Without the overlay the acceptance-time gate itself permitted the tank
        # (cert window covers 2026-12-01) ...
        self.assertTrue(recheck["baseline_gate_verdict"]["allowed"])
        # ... but after the effective late revocation the recheck must ban it.
        self.assertTrue(recheck["retroactive_revocation_applied"])
        self.assertFalse(recheck["allowed"])
        self.assertIn(RC_REVOKED, recheck["reason_codes"])

    def test_hard_gate_reasons_are_explicit_and_score_independent(self) -> None:
        grade_violator = self.primary.adjudication("DEWAR-TR-203")
        self.assertIn(RC_GRADE_NOT_MET, grade_violator.hard_reason_codes)
        self.assertFalse(grade_violator.eligible)
        # The grade violator is the strongest all-channel tank; prove the
        # recall fusion itself would rank it first, i.e. the hard gate (not
        # the score) is what excludes it.
        candidate = TankCandidate(
            tank_id="DEWAR-TR-203", grade="5.5N", o2_ppm=0.19, n2_ppm=0.48, h2o_ppm=0.24,
            pressure_mpa=1.61, jacket_vacuum_pa=0.05, volume_m3=14.0,
            boiloff_rate_pct_day=0.12, route_distance_km=0.5, home_bay="CZ-Bay-A",
            historical_slot=1, exposure_propensity=0.95, historical_ctr=0.95,
        )
        profile = RecallQueryProfile(
            target_bay="CZ-Bay-A", required_grade="6N", max_o2_ppm=0.5, max_n2_ppm=1.2,
            max_h2o_ppm=0.8, target_pressure_mpa=1.6, min_volume_m3=10.0,
        )
        solo = self.desk.recaller.recall([candidate], profile)
        self.assertEqual(solo.ranked_tanks[0].tank_id, "DEWAR-TR-203")

        volume_violator = self.primary.adjudication("DEWAR-TR-204")
        self.assertIn(RC_VOLUME_NOT_MET, volume_violator.hard_reason_codes)
        self.assertFalse(volume_violator.eligible)

        pressure_violator = self.primary.adjudication("DEWAR-TR-202")
        self.assertIn(RC_WS_PRESSURE, pressure_violator.hard_reason_codes)
        self.assertFalse(pressure_violator.pressure_basis["within_connection_window"])
        self.assertEqual(pressure_violator.pressure_basis["window_mpa"], [1.45, 1.80])

    def test_concurrent_order_same_tank_keeps_its_own_result(self) -> None:
        # Order 02's packet has no revocation: the same DEWAR-AR-101 enters
        # its fine schedule, while order 01 bans it via its own revocation.
        self.assertIn("DEWAR-AR-101", self.concurrent.roster_ids())
        other = self.concurrent.adjudication("DEWAR-AR-101")
        self.assertTrue(other.eligible)
        self.assertEqual(other.revocation_records, [])

        primary_101 = self.primary.adjudication("DEWAR-AR-101")
        self.assertFalse(primary_101.eligible)

        # Fingerprints are bound to each order's material packet and differ.
        self.assertNotEqual(self.primary.material_fingerprint,
                            self.concurrent.material_fingerprint)
        for entry in self.primary.roster:
            self.assertEqual(entry.order_id, self.primary.order_id)
            self.assertEqual(entry.material_fingerprint, self.primary.material_fingerprint)
        for entry in self.concurrent.roster:
            self.assertEqual(entry.order_id, self.concurrent.order_id)
            self.assertEqual(entry.material_fingerprint, self.concurrent.material_fingerprint)

    def test_artifacts_written_by_cli(self) -> None:
        with TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "transfer-roster",
                    "--manifest", str(MANIFEST),
                    "--out-dir", tmp,
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["orders"][0]["roster_ids"],
                             ["DEWAR-AR-103", "DEWAR-TR-201", "DEWAR-AR-106"])
            artifacts = payload["artifacts"]
            for key in ("bundle_json", "primary_order_json", "markdown_roster", "csv_roster"):
                self.assertTrue(Path(artifacts[key]).is_file(), key)
            md = Path(artifacts["markdown_roster"]).read_text(encoding="utf-8")
            self.assertIn("可发运名单（3 罐", md)
            self.assertIn("CERTIFICATE_REVOKED", md)
            csv_text = Path(artifacts["csv_roster"]).read_text(encoding="utf-8-sig")
            self.assertIn("DEWAR-TR-201", csv_text)


class TestPressureWorkstationBasis(unittest.TestCase):
    """Rule 1: workstation window is the admission boundary."""

    def setUp(self) -> None:
        self.desk = TransferDeskService()
        self.ws = make_registry()

    def test_near_target_tank_inside_window_is_rostered_though_tight_clamp_would_drop(self) -> None:
        # +0.06 from the 1.60 target: a rigid +/-0.05 target lock excludes it,
        # but the workstation window [1.45, 1.80] confirms connectability.
        order = make_order("ORD-PRESS-NEAR", tanks=[make_tank("T-NEAR", pressure_mpa=1.66)])
        result = self.desk.adjudicate_order(order, self.ws)
        self.assertEqual(result.roster_ids(), ["T-NEAR"])
        adj = result.adjudication("T-NEAR")
        self.assertTrue(adj.pressure_basis["within_connection_window"])
        self.assertAlmostEqual(adj.pressure_basis["delta_to_target_mpa"], 0.06, places=6)
        # Explicit counterfactual: naive tight target band rejects this tank.
        self.assertFalse(abs(1.66 - 1.60) <= 0.05)

    def test_tank_inside_policy_band_but_outside_workstation_window_rejected(self) -> None:
        # 2.05 MPa is legal under the plant policy safety band [0.6, 2.8] but
        # the CZ-Bay-A workstation inlet cannot connect it.
        order = make_order("ORD-PRESS-WIDE", tanks=[make_tank("T-TOO-HIGH", pressure_mpa=2.05)])
        result = self.desk.adjudicate_order(order, self.ws)
        self.assertEqual(result.roster_ids(), [])
        adj = result.adjudication("T-TOO-HIGH")
        self.assertIn(RC_WS_PRESSURE, adj.hard_reason_codes)
        self.assertFalse(adj.eligible)

    def test_window_boundary_is_closed(self) -> None:
        order = make_order("ORD-PRESS-EDGE", tanks=[make_tank("T-EDGE", pressure_mpa=1.80)])
        result = self.desk.adjudicate_order(order, self.ws)
        self.assertEqual(result.roster_ids(), ["T-EDGE"])

    def test_missing_workstation_basis_fails_loudly(self) -> None:
        registry = WorkstationRegistry([])
        order = make_order("ORD-NO-WS")
        with self.assertRaises(TransferDeskError) as ctx:
            self.desk.adjudicate_order(order, registry)
        self.assertEqual(ctx.exception.code, RC_WS_NOT_FOUND)


class TestRevocationTemporalSemantics(unittest.TestCase):
    """Rule 3: effective late revocation retroactively bans at acceptance."""

    def setUp(self) -> None:
        self.desk = TransferDeskService()
        self.ws = make_registry()

    def test_future_revocation_is_advisory_and_does_not_ban(self) -> None:
        rev = CertificateRevocation(
            revocation_id="REV-FUTURE",
            cert_id="C-SHARED",
            tank_id="T-SHARED",
            effective_from_utc="2026-12-20T00:00:00Z",  # after adjudication 12-08
            received_at_utc="2026-12-08T07:00:00Z",
        )
        order = make_order("ORD-REV-PENDING", revocations=[rev])
        result = self.desk.adjudicate_order(order, self.ws)
        self.assertEqual(result.roster_ids(), ["T-SHARED"])
        adj = result.adjudication("T-SHARED")
        self.assertTrue(adj.eligible)
        self.assertFalse(adj.acceptance_recheck["retroactive_revocation_applied"])
        self.assertNotIn(RC_REVOKED, adj.acceptance_recheck["reason_codes"])

    def test_revocation_keyed_by_tank_id_also_matches(self) -> None:
        rev = CertificateRevocation(
            revocation_id="REV-BY-TANK",
            cert_id=None,
            tank_id="T-SHARED",
            effective_from_utc="2026-12-05T00:00:00Z",
            received_at_utc="2026-12-07T00:00:00Z",
        )
        order = make_order("ORD-REV-BYTANK", revocations=[rev])
        result = self.desk.adjudicate_order(order, self.ws)
        self.assertEqual(result.roster_ids(), [])
        recheck = result.adjudication("T-SHARED").acceptance_recheck
        self.assertFalse(recheck["allowed"])
        self.assertIn(RC_REVOKED, recheck["reason_codes"])


class TestConcurrentPerOrderIsolation(unittest.TestCase):
    """Rule 4: concurrent same-tank verification binds results to each packet."""

    def setUp(self) -> None:
        self.desk = TransferDeskService()
        self.ws = make_registry()

    def _clean_order(self, order_id: str) -> TransferOrder:
        return make_order(order_id, tanks=[make_tank("T-SHARED")])

    def _revoked_order(self, order_id: str) -> TransferOrder:
        rev = CertificateRevocation(
            revocation_id=f"REV-{order_id}",
            cert_id="C-SHARED",
            tank_id="T-SHARED",
            effective_from_utc="2026-12-05T00:00:00Z",
            received_at_utc="2026-12-07T14:00:00Z",
        )
        return make_order(order_id, tanks=[make_tank("T-SHARED")], revocations=[rev])

    def test_barrier_concurrent_orders_do_not_cross_wire(self) -> None:
        clean = self._clean_order("ORD-CONC-CLEAN")
        revoked = self._revoked_order("ORD-CONC-REV")
        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}
        errors: list[BaseException] = []

        def run(order: TransferOrder) -> None:
            try:
                barrier.wait(timeout=10)
                outcomes[order.order_id] = self.desk.adjudicate_order(order, self.ws)
            except BaseException as exc:  # noqa: BLE001 - propagate assertion context
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(clean,)),
                   threading.Thread(target=run, args=(revoked,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertIn("ORD-CONC-CLEAN", outcomes)
        self.assertIn("ORD-CONC-REV", outcomes)

        clean_res = outcomes["ORD-CONC-CLEAN"]
        rev_res = outcomes["ORD-CONC-REV"]
        self.assertEqual(clean_res.roster_ids(), ["T-SHARED"])
        self.assertTrue(clean_res.adjudication("T-SHARED").eligible)
        self.assertEqual(rev_res.roster_ids(), [])
        rev_adj = rev_res.adjudication("T-SHARED")
        self.assertFalse(rev_adj.eligible)
        self.assertIn(RC_REVOKED, rev_adj.exclusion_reason_codes)
        # Each result carries its own order id and distinct material fingerprint.
        self.assertEqual(clean_res.roster[0].order_id, "ORD-CONC-CLEAN")
        self.assertEqual(rev_res.adjudication("T-SHARED").order_id, "ORD-CONC-REV")
        self.assertNotEqual(clean_res.material_fingerprint, rev_res.material_fingerprint)

    def test_mixed_concurrent_stress_keeps_each_packet_result(self) -> None:
        orders = []
        for idx in range(12):
            orders.append(self._clean_order(f"ORD-STRESS-{idx:02d}") if idx % 2 == 0
                          else self._revoked_order(f"ORD-STRESS-{idx:02d}"))
        bundle = TransferBundle(
            bundle_id="STRESS",
            orders=tuple(orders),
            workstations=self.ws,
            adjudication_time_utc="2026-12-08T08:00:00Z",
        )
        bundle_result = self.desk.adjudicate_bundle(bundle, concurrency=True, max_workers=6)
        self.assertEqual(bundle_result.concurrency_mode, "thread_pool")
        for result, order in zip(bundle_result.results, orders):
            with self.subTest(order=order.order_id):
                if order.revocations:
                    self.assertEqual(result.roster_ids(), [])
                    adj = result.adjudication("T-SHARED")
                    self.assertFalse(adj.eligible)
                    self.assertIn(RC_REVOKED, adj.acceptance_recheck["reason_codes"])
                else:
                    self.assertEqual(result.roster_ids(), ["T-SHARED"])
                    self.assertTrue(result.adjudication("T-SHARED").eligible)

    def test_identical_materials_are_deterministic(self) -> None:
        first = self.desk.adjudicate_order(self._clean_order("ORD-DUP-A"), self.ws)
        second = self.desk.adjudicate_order(self._clean_order("ORD-DUP-B"), self.ws)
        # order_id differs but material content is identical except order id,
        # so fingerprints differ by order id; roster ordering is identical.
        self.assertEqual(first.roster_ids(), second.roster_ids())
        self.assertEqual([e.debiased_score for e in first.roster],
                         [e.debiased_score for e in second.roster])


class TestGateCacheMaterialIsolation(unittest.TestCase):
    """The shared gate cache must key on tank materials, not only tank_id."""

    def test_same_tank_id_different_cert_packets_do_not_share_verdict(self) -> None:
        limits = PolicyLimits(
            config_hash="hash-v1", max_o2_ppm=0.8, max_n2_ppm=2.0, max_h2o_ppm=1.0,
            max_jacket_vacuum_pa=1.5, min_pressure_mpa=0.6, max_pressure_mpa=2.8,
        )
        gate = ImpurityPermitGateService(active_config_hash="hash-v1")
        clean = TankComplianceInput(
            tank_id="T-SAME", o2_ppm=0.2, n2_ppm=0.5, h2o_ppm=0.3, pressure_mpa=1.6,
            jacket_vacuum_pa=0.1, inspections=CLEAN_CERT,
        )
        expired = TankComplianceInput(
            tank_id="T-SAME", o2_ppm=0.2, n2_ppm=0.5, h2o_ppm=0.3, pressure_mpa=1.6,
            jacket_vacuum_pa=0.1,
            inspections=(InspectionCertificate("C-OLD", "2025-01-01T00:00:00Z",
                                               "2026-10-01T00:00:00Z"),),
        )
        first = gate.evaluate_tank(clean, limits, "2026-12-08T08:00:00Z")
        self.assertTrue(first.allowed)
        # Same tank_id / eval time / limits, but a different (expired) cert
        # packet from another order: must compute a fresh verdict.
        second = gate.evaluate_tank(expired, limits, "2026-12-08T08:00:00Z")
        self.assertFalse(second.allowed)
        self.assertIn("INSPECTION_WINDOW_EXPIRED", second.reason_codes)
        self.assertFalse(second.cache_hit)
        self.assertEqual(gate.cache_size(), 2)
        # Identical materials still hit the cache.
        third = gate.evaluate_tank(clean, limits, "2026-12-08T08:00:00Z")
        self.assertTrue(third.cache_hit)
        self.assertEqual(gate.cache_size(), 2)


class TestTransferHttpEndpoint(unittest.TestCase):
    def test_http_route_returns_roster(self) -> None:
        with TemporaryDirectory() as tmp:
            orch = CryoArgonOrchestrator(db_path=Path(tmp) / "transfer_http.sqlite")
            server = CryoArgonHttpServer(
                ("127.0.0.1", 0), orchestrator=orch, export_dir=Path(tmp) / "exports"
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                body = {
                    "order": {
                        "order_id": "ORD-HTTP-1",
                        "target_bay": "CZ-Bay-A",
                        "workstation_id": "WS-T",
                        "adjudication_time_utc": "2026-12-08T08:00:00Z",
                        "acceptance_time_utc": "2026-12-01T08:00:00Z",
                        "top_k": 5,
                        "requirement": {
                            "required_grade": "6N", "min_volume_m3": 10.0,
                            "target_pressure_mpa": 1.6,
                            "max_o2_ppm": 0.5, "max_n2_ppm": 1.2, "max_h2o_ppm": 0.8,
                        },
                        "tanks": [make_tank("T-HTTP")],
                        "revocations": [],
                    },
                    "workstations": [
                        {
                            "workstation_id": "WS-T", "bay_id": "CZ-Bay-A",
                            "inlet_pressure_min_mpa": 1.45, "inlet_pressure_max_mpa": 1.80,
                            "process_target_pressure_mpa": 1.60,
                        }
                    ],
                }
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/transfer/roster",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["transfer_roster"]["roster_ids"], ["T-HTTP"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                orch.close()


class TestCliSubprocessEntry(unittest.TestCase):
    def test_module_cli_runs_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-m", "cryo_argon_recall.cli", "transfer-roster",
                 "--manifest", str(MANIFEST), "--out-dir", tmp],
                cwd=str(ROOT),
                env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["orders"][0]["roster_ids"],
                             ["DEWAR-AR-103", "DEWAR-TR-201", "DEWAR-AR-106"])


if __name__ == "__main__":
    unittest.main()
