"""Largest-remainder Hamilton quota allocation across wafer puller bays with exact conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Iterable, Sequence

from .contracts import BayAllocation, BayDemandSpec, QuotaAllocationPlan


class QuotaAllocationError(ValueError):
    """Raised when bay capacity constraints make exact conservation infeasible."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class TankQuotaAllocService:
    """Allocates Dewar slots and quantized liquid argon volumes via Hamilton largest remainder."""

    def __init__(self, volume_quantum_m3: Decimal = Decimal("0.1")) -> None:
        if volume_quantum_m3 <= Decimal("0"):
            raise QuotaAllocationError("INVALID_QUANTUM", "volume_quantum_m3 must be positive")
        self.volume_quantum_m3 = volume_quantum_m3

    @staticmethod
    def _hamilton_integer_allocate(
        total_units: int,
        weights: Sequence[Decimal],
        keys: Sequence[str],
        mins: Sequence[int] | None = None,
        maxs: Sequence[int] | None = None,
    ) -> tuple[list[int], list[Decimal]]:
        """Allocate integer units using bounded Hamilton largest-remainder with exact sum preservation."""
        n = len(weights)
        if n == 0:
            if total_units != 0:
                raise QuotaAllocationError("EMPTY_BAYS", "cannot allocate positive units to zero bays")
            return [], []

        lows = list(mins) if mins is not None else [0] * n
        highs = list(maxs) if maxs is not None else [total_units] * n
        for idx in range(n):
            if lows[idx] < 0 or highs[idx] < lows[idx]:
                raise QuotaAllocationError("INVALID_BAY_BOUNDS", f"invalid bounds for bay {keys[idx]}")

        min_sum = sum(lows)
        max_sum = sum(highs)
        if total_units < min_sum or total_units > max_sum:
            raise QuotaAllocationError(
                "INFEASIBLE_QUOTA_SUM",
                f"total_units={total_units} outside feasible bounds [{min_sum}, {max_sum}]",
            )

        weight_sum = sum(weights)
        if weight_sum <= Decimal("0"):
            raise QuotaAllocationError("NON_POSITIVE_WEIGHT_SUM", "sum of bay demand weights must be positive")

        alloc = list(lows)
        exact_quotas = [Decimal("0") for _ in range(n)]
        remaining = total_units - min_sum

        # Compute uncapped ideal quotas for reporting
        for idx in range(n):
            exact_quotas[idx] = (Decimal(total_units) * weights[idx]) / weight_sum

        # Water-filling Hamilton allocation within [lows, highs]
        active = [idx for idx in range(n) if alloc[idx] < highs[idx]]
        while remaining > 0 and active:
            active_weight = sum(weights[idx] for idx in active)
            if active_weight <= Decimal("0"):
                # Fall back to uniform distribution across unsaturated bays
                for idx in active:
                    if remaining == 0:
                        break
                    cap = highs[idx] - alloc[idx]
                    give = min(cap, 1)
                    alloc[idx] += give
                    remaining -= give
                active = [idx for idx in range(n) if alloc[idx] < highs[idx]]
                continue

            floors: dict[int, int] = {}
            remainders: dict[int, Decimal] = {}
            capped_hit = False
            for idx in active:
                share = (Decimal(remaining) * weights[idx]) / active_weight
                floor_val = int(share.to_integral_value(rounding=ROUND_DOWN))
                cap = highs[idx] - alloc[idx]
                if floor_val >= cap:
                    alloc[idx] += cap
                    remaining -= cap
                    capped_hit = True
                else:
                    floors[idx] = floor_val
                    remainders[idx] = share - Decimal(floor_val)

            if capped_hit:
                active = [idx for idx in range(n) if alloc[idx] < highs[idx]]
                continue

            for idx, fval in floors.items():
                alloc[idx] += fval
                remaining -= fval

            if remaining > 0:
                order = sorted(
                    active,
                    key=lambda idx: (-remainders[idx], -weights[idx], keys[idx]),
                )
                for idx in order:
                    if remaining == 0:
                        break
                    if alloc[idx] < highs[idx]:
                        alloc[idx] += 1
                        remaining -= 1
            break

        return alloc, exact_quotas

    def allocate(
        self,
        bays: Iterable[BayDemandSpec],
        total_slots: int,
        total_volume_m3: Decimal | str | float,
        ranked_tank_ids: Sequence[str] = (),
    ) -> QuotaAllocationPlan:
        """Allocate Dewar slots and quantized liquid argon volume with exact sum conservation."""
        bay_list = list(bays)
        if total_slots < 0:
            raise QuotaAllocationError("NEGATIVE_TOTAL_SLOTS", "total_slots must be non-negative")

        vol_dec = Decimal(str(total_volume_m3))
        if vol_dec < Decimal("0"):
            raise QuotaAllocationError("NEGATIVE_TOTAL_VOLUME", "total_volume_m3 must be non-negative")

        # Quantize total volume strictly to quantum units to guarantee exact conservation
        quanta_exact = (vol_dec / self.volume_quantum_m3).to_integral_value(rounding=ROUND_DOWN)
        total_quanta = int(quanta_exact)
        conserved_total_vol = Decimal(total_quanta) * self.volume_quantum_m3

        if not bay_list:
            if total_slots > 0 or total_quanta > 0:
                raise QuotaAllocationError("EMPTY_BAYS", "no puller bays provided for non-zero supply")
            return QuotaAllocationPlan(
                total_slots_requested=0,
                total_slots_allocated=0,
                total_volume_requested_m3=Decimal("0"),
                total_volume_allocated_m3=Decimal("0"),
                slot_conservation_ok=True,
                volume_conservation_ok=True,
                bay_allocations=(),
            )

        weights = [b.demand_weight for b in bay_list]
        keys = [b.bay_id for b in bay_list]
        mins = [b.min_slots for b in bay_list]
        maxs = [b.max_slots for b in bay_list]

        slot_allocs, exact_slots = self._hamilton_integer_allocate(
            total_units=total_slots,
            weights=weights,
            keys=keys,
            mins=mins,
            maxs=maxs,
        )

        # Allocate volume quanta proportionally to demand weights (or 0 if slot_allocs is 0 and total_quanta > 0)
        vol_alloc_quanta, exact_vol_quanta = self._hamilton_integer_allocate(
            total_units=total_quanta,
            weights=weights,
            keys=keys,
        )

        cursor = 0
        allocations: list[BayAllocation] = []
        for idx, bay in enumerate(bay_list):
            take = slot_allocs[idx]
            assigned = tuple(ranked_tank_ids[cursor : cursor + take])
            cursor += take
            alloc_vol = Decimal(vol_alloc_quanta[idx]) * self.volume_quantum_m3
            exact_vol = exact_vol_quanta[idx] * self.volume_quantum_m3
            allocations.append(
                BayAllocation(
                    bay_id=bay.bay_id,
                    demand_weight=bay.demand_weight,
                    exact_slot_quota=exact_slots[idx].quantize(Decimal("0.0001")),
                    allocated_slots=take,
                    exact_volume_m3=exact_vol.quantize(Decimal("0.0001")),
                    allocated_volume_m3=alloc_vol,
                    assigned_tank_ids=assigned,
                )
            )

        sum_slots = sum(a.allocated_slots for a in allocations)
        sum_vol = sum((a.allocated_volume_m3 for a in allocations), Decimal("0"))
        if sum_slots != total_slots or sum_vol != conserved_total_vol:
            raise QuotaAllocationError(
                "CONSERVATION_INVARIANT_FAILED",
                f"slots={sum_slots}/{total_slots}, volume={sum_vol}/{conserved_total_vol}",
            )

        return QuotaAllocationPlan(
            total_slots_requested=total_slots,
            total_slots_allocated=sum_slots,
            total_volume_requested_m3=conserved_total_vol,
            total_volume_allocated_m3=sum_vol,
            slot_conservation_ok=sum_slots == total_slots,
            volume_conservation_ok=sum_vol == conserved_total_vol,
            bay_allocations=tuple(allocations),
        )
