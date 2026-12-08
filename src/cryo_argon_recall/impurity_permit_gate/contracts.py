"""Data contracts for pressure-vessel UTC inspection intervals and gas impurity gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class InspectionCertificate:
    """Pressure vessel periodic inspection window represented as half-open [start, end)."""

    cert_id: str
    valid_from_utc: str
    valid_until_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cert_id": self.cert_id,
            "valid_from_utc": self.valid_from_utc,
            "valid_until_utc": self.valid_until_utc,
        }


@dataclass(frozen=True)
class PolicyLimits:
    """Active safety policy thresholds bound to a specific policy config_hash."""

    config_hash: str
    max_o2_ppm: float
    max_n2_ppm: float
    max_h2o_ppm: float
    max_jacket_vacuum_pa: float
    min_pressure_mpa: float
    max_pressure_mpa: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "max_o2_ppm": self.max_o2_ppm,
            "max_n2_ppm": self.max_n2_ppm,
            "max_h2o_ppm": self.max_h2o_ppm,
            "max_jacket_vacuum_pa": self.max_jacket_vacuum_pa,
            "min_pressure_mpa": self.min_pressure_mpa,
            "max_pressure_mpa": self.max_pressure_mpa,
        }


@dataclass(frozen=True)
class TankComplianceInput:
    """Tank telemetry and inspection certificate list submitted for gating."""

    tank_id: str
    o2_ppm: float
    n2_ppm: float
    h2o_ppm: float
    pressure_mpa: float
    jacket_vacuum_pa: float
    inspections: tuple[InspectionCertificate, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class GateVerdict:
    """Permit decision for a single cryogenic liquid argon Dewar tank."""

    tank_id: str
    allowed: bool
    status: str
    reason_codes: tuple[str, ...]
    matched_cert_id: str | None
    eval_utc: str
    config_hash: str
    overlap_pairs: tuple[tuple[str, str], ...] = ()
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "allowed": self.allowed,
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "matched_cert_id": self.matched_cert_id,
            "eval_utc": self.eval_utc,
            "config_hash": self.config_hash,
            "overlap_pairs": [list(p) for p in self.overlap_pairs],
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class GateBatchSummary:
    """Partitioned permit verdicts separating approved supply pool from quarantined tanks."""

    eval_utc: str
    config_hash: str
    approved_ids: tuple[str, ...]
    quarantined_ids: tuple[str, ...]
    verdicts: tuple[GateVerdict, ...]
    cache_hits: int
    cache_misses: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_utc": self.eval_utc,
            "config_hash": self.config_hash,
            "approved_ids": list(self.approved_ids),
            "quarantined_ids": list(self.quarantined_ids),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "verdicts": [v.to_dict() for v in self.verdicts],
        }
