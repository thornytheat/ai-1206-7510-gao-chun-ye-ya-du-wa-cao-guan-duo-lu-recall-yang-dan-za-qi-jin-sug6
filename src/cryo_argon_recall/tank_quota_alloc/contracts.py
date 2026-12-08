"""Data contracts for wafer puller bay slot and liquid argon volume conservation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class BayDemandSpec:
    """Demand weight and capacity bounds for a single Czochralski wafer puller bay."""

    bay_id: str
    demand_weight: Decimal
    min_slots: int = 0
    max_slots: int = 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "bay_id": self.bay_id,
            "demand_weight": str(self.demand_weight),
            "min_slots": self.min_slots,
            "max_slots": self.max_slots,
        }


@dataclass(frozen=True)
class BayAllocation:
    """Allocated Dewar slots, quantized argon volume, and assigned tank identifiers."""

    bay_id: str
    demand_weight: Decimal
    exact_slot_quota: Decimal
    allocated_slots: int
    exact_volume_m3: Decimal
    allocated_volume_m3: Decimal
    assigned_tank_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bay_id": self.bay_id,
            "demand_weight": str(self.demand_weight),
            "exact_slot_quota": str(self.exact_slot_quota),
            "allocated_slots": self.allocated_slots,
            "exact_volume_m3": str(self.exact_volume_m3),
            "allocated_volume_m3": str(self.allocated_volume_m3),
            "assigned_tank_ids": list(self.assigned_tank_ids),
        }


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Conserved multi-bay allocation plan verifying zero rounding drift."""

    total_slots_requested: int
    total_slots_allocated: int
    total_volume_requested_m3: Decimal
    total_volume_allocated_m3: Decimal
    slot_conservation_ok: bool
    volume_conservation_ok: bool
    bay_allocations: tuple[BayAllocation, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_slots_requested": self.total_slots_requested,
            "total_slots_allocated": self.total_slots_allocated,
            "total_volume_requested_m3": str(self.total_volume_requested_m3),
            "total_volume_allocated_m3": str(self.total_volume_allocated_m3),
            "slot_conservation_ok": self.slot_conservation_ok,
            "volume_conservation_ok": self.volume_conservation_ok,
            "bay_allocations": [item.to_dict() for item in self.bay_allocations],
        }
