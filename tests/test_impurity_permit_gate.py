"""Unit tests for impurity_permit_gate subpackage."""

from __future__ import annotations

import unittest

from cryo_argon_recall.impurity_permit_gate import (
    ImpurityPermitGateService,
    InspectionCertificate,
    PolicyLimits,
    TankComplianceInput,
    normalize_iso_to_utc,
)


class TestImpurityPermitGate(unittest.TestCase):
    def setUp(self) -> None:
        self.limits = PolicyLimits(
            config_hash="hash-v1",
            max_o2_ppm=0.8,
            max_n2_ppm=2.0,
            max_h2o_ppm=1.0,
            max_jacket_vacuum_pa=1.5,
            min_pressure_mpa=0.6,
            max_pressure_mpa=2.8,
        )
        self.gate = ImpurityPermitGateService(active_config_hash="hash-v1")

    def test_half_open_utc_and_overlap_conflict(self) -> None:
        # 2026-12-06T16:00:00+08:00 == 2026-12-06T08:00:00Z
        self.assertEqual(
            normalize_iso_to_utc("2026-12-06T16:00:00+08:00"),
            normalize_iso_to_utc("2026-12-06T08:00:00Z"),
        )
        # At exact valid_until boundary, half-open [start, end) must be EXPIRED
        boundary_tank = TankComplianceInput(
            tank_id="T-BOUND",
            o2_ppm=0.2,
            n2_ppm=0.5,
            h2o_ppm=0.3,
            pressure_mpa=1.6,
            jacket_vacuum_pa=0.1,
            inspections=(
                InspectionCertificate("C1", "2026-01-01T00:00:00Z", "2026-12-06T16:00:00+08:00"),
            ),
        )
        verdict_end = self.gate.evaluate_tank(boundary_tank, self.limits, "2026-12-06T08:00:00Z")
        self.assertFalse(verdict_end.allowed)
        self.assertIn("INSPECTION_WINDOW_EXPIRED", verdict_end.reason_codes)

        # Exactly at valid_from_utc is PERMITTED
        verdict_start = self.gate.evaluate_tank(boundary_tank, self.limits, "2026-01-01T08:00:00+08:00")
        self.assertTrue(verdict_start.allowed)

        # Overlapping inspection windows must trigger OVERLAP_INSPECTION_CONFLICT
        overlap_tank = TankComplianceInput(
            tank_id="T-OVL",
            o2_ppm=0.2,
            n2_ppm=0.5,
            h2o_ppm=0.3,
            pressure_mpa=1.6,
            jacket_vacuum_pa=0.1,
            inspections=(
                InspectionCertificate("C-A", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
                InspectionCertificate("C-B", "2026-11-01T00:00:00Z", "2027-06-01T00:00:00Z"),
            ),
        )
        verdict_ovl = self.gate.evaluate_tank(overlap_tank, self.limits, "2026-12-06T08:00:00Z")
        self.assertFalse(verdict_ovl.allowed)
        self.assertIn("OVERLAP_INSPECTION_CONFLICT", verdict_ovl.reason_codes)
        self.assertEqual(verdict_ovl.overlap_pairs, (("C-A", "C-B"),))

    def test_o2_n2_h2o_and_vacuum_exceedance_quarantined(self) -> None:
        bad_tank = TankComplianceInput(
            tank_id="T-IMP",
            o2_ppm=1.2,
            n2_ppm=2.5,
            h2o_ppm=1.4,
            pressure_mpa=1.6,
            jacket_vacuum_pa=2.0,
            inspections=(InspectionCertificate("C1", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),),
        )
        v = self.gate.evaluate_tank(bad_tank, self.limits, "2026-12-06T08:00:00Z")
        self.assertFalse(v.allowed)
        self.assertIn("IMPURITY_O2_EXCEEDED", v.reason_codes)
        self.assertIn("IMPURITY_N2_EXCEEDED", v.reason_codes)
        self.assertIn("IMPURITY_H2O_EXCEEDED", v.reason_codes)
        self.assertIn("VACUUM_JACKET_DEGRADED", v.reason_codes)

    def test_no_inspection_and_future_inspection_blocked(self) -> None:
        no_cert = TankComplianceInput("T-NONE", 0.2, 0.5, 0.2, 1.6, 0.1, ())
        v_none = self.gate.evaluate_tank(no_cert, self.limits, "2026-12-06T08:00:00Z")
        self.assertIn("NO_INSPECTION_RECORD", v_none.reason_codes)

        future = TankComplianceInput(
            "T-FUT", 0.2, 0.5, 0.2, 1.6, 0.1,
            (InspectionCertificate("C-FUT", "2027-01-01T00:00:00Z", "2028-01-01T00:00:00Z"),),
        )
        v_fut = self.gate.evaluate_tank(future, self.limits, "2026-12-06T08:00:00Z")
        self.assertIn("INSPECTION_NOT_YET_EFFECTIVE", v_fut.reason_codes)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        ok_tank = TankComplianceInput(
            "T-OK", 0.45, 1.0, 0.4, 1.6, 0.1,
            (InspectionCertificate("C1", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),),
        )
        first = self.gate.evaluate_tank(ok_tank, self.limits, "2026-12-06T08:00:00Z")
        second = self.gate.evaluate_tank(ok_tank, self.limits, "2026-12-06T08:00:00Z")
        self.assertTrue(first.allowed)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.gate.cache_size(), 1)

        strict_limits = PolicyLimits("hash-v2", 0.3, 2.0, 1.0, 1.5, 0.6, 2.8)
        self.gate.invalidate_cache("hash-v2")
        self.assertEqual(self.gate.cache_size(), 0)
        third = self.gate.evaluate_tank(ok_tank, strict_limits, "2026-12-06T08:00:00Z")
        self.assertFalse(third.allowed)
        self.assertIn("IMPURITY_O2_EXCEEDED", third.reason_codes)

    def test_adjacent_half_open_certificates_do_not_overlap(self) -> None:
        adj_tank = TankComplianceInput(
            "T-ADJ", 0.2, 0.5, 0.2, 1.6, 0.1,
            (
                InspectionCertificate("C1", "2026-01-01T00:00:00Z", "2026-07-01T00:00:00Z"),
                InspectionCertificate("C2", "2026-07-01T00:00:00Z", "2027-01-01T00:00:00Z"),
            ),
        )
        v = self.gate.evaluate_tank(adj_tank, self.limits, "2026-07-01T00:00:00Z")
        self.assertTrue(v.allowed)
        self.assertEqual(v.matched_cert_id, "C2")
        self.assertEqual(v.overlap_pairs, ())

    def test_naive_timestamp_without_timezone_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_iso_to_utc("2026-12-06T08:00:00")


if __name__ == "__main__":
    unittest.main()
