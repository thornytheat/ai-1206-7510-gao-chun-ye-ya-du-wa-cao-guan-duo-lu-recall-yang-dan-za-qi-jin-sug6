"""Unit tests for tank_quota_alloc subpackage."""

from __future__ import annotations

import unittest
from decimal import Decimal

from cryo_argon_recall.tank_quota_alloc import (
    BayDemandSpec,
    QuotaAllocationError,
    TankQuotaAllocService,
)


class TestTankQuotaAlloc(unittest.TestCase):
    def setUp(self) -> None:
        self.alloc = TankQuotaAllocService(volume_quantum_m3=Decimal("0.1"))
        self.bays = [
            BayDemandSpec("CZ-Bay-A", Decimal("0.3333"), min_slots=0, max_slots=10),
            BayDemandSpec("CZ-Bay-B", Decimal("0.3333"), min_slots=0, max_slots=10),
            BayDemandSpec("CZ-Bay-C", Decimal("0.3334"), min_slots=0, max_slots=10),
        ]

    def test_hamilton_exact_conservation(self) -> None:
        # 10 slots split roughly 1/3 each must sum strictly to 10 (no 3+3+3=9 drift)
        plan = self.alloc.allocate(
            bays=self.bays,
            total_slots=10,
            total_volume_m3=Decimal("100.3"),
            ranked_tank_ids=[f"T-{i}" for i in range(10)],
        )
        self.assertTrue(plan.slot_conservation_ok)
        self.assertTrue(plan.volume_conservation_ok)
        self.assertEqual(plan.total_slots_allocated, 10)
        self.assertEqual(plan.total_volume_allocated_m3, Decimal("100.3"))
        assigned_all = [tid for bay in plan.bay_allocations for tid in bay.assigned_tank_ids]
        self.assertEqual(len(assigned_all), 10)
        self.assertEqual(len(set(assigned_all)), 10)

    def test_bounded_min_max_water_filling(self) -> None:
        bounded = [
            BayDemandSpec("CZ-Bay-A", Decimal("0.8"), min_slots=1, max_slots=3),
            BayDemandSpec("CZ-Bay-B", Decimal("0.15"), min_slots=2, max_slots=5),
            BayDemandSpec("CZ-Bay-C", Decimal("0.05"), min_slots=0, max_slots=5),
        ]
        plan = self.alloc.allocate(bounded, total_slots=7, total_volume_m3=Decimal("70.0"))
        by_bay = {b.bay_id: b for b in plan.bay_allocations}
        self.assertLessEqual(by_bay["CZ-Bay-A"].allocated_slots, 3)
        self.assertGreaterEqual(by_bay["CZ-Bay-B"].allocated_slots, 2)
        self.assertEqual(plan.total_slots_allocated, 7)

    def test_tie_breaking_deterministic_by_bay_id(self) -> None:
        equal_bays = [
            BayDemandSpec("CZ-Bay-C", Decimal("1")),
            BayDemandSpec("CZ-Bay-A", Decimal("1")),
            BayDemandSpec("CZ-Bay-B", Decimal("1")),
        ]
        plan = self.alloc.allocate(equal_bays, total_slots=4, total_volume_m3=Decimal("10.0"))
        by_bay = {b.bay_id: b.allocated_slots for b in plan.bay_allocations}
        self.assertEqual(by_bay["CZ-Bay-A"], 2)
        self.assertEqual(by_bay["CZ-Bay-B"], 1)
        self.assertEqual(by_bay["CZ-Bay-C"], 1)

    def test_infeasible_bounds_raise_explicit_error(self) -> None:
        tight = [BayDemandSpec("CZ-Bay-A", Decimal("1"), min_slots=2, max_slots=3)]
        with self.assertRaises(QuotaAllocationError) as ctx:
            self.alloc.allocate(tight, total_slots=5, total_volume_m3=Decimal("10.0"))
        self.assertEqual(ctx.exception.code, "INFEASIBLE_QUOTA_SUM")

    def test_zero_supply_allocates_zero_cleanly(self) -> None:
        plan = self.alloc.allocate(self.bays, total_slots=0, total_volume_m3=Decimal("0.0"))
        self.assertTrue(plan.slot_conservation_ok)
        self.assertTrue(plan.volume_conservation_ok)
        self.assertEqual(plan.total_slots_allocated, 0)

    def test_negative_inputs_rejected(self) -> None:
        with self.assertRaises(QuotaAllocationError):
            self.alloc.allocate(self.bays, total_slots=-1, total_volume_m3=Decimal("1.0"))


if __name__ == "__main__":
    unittest.main()
