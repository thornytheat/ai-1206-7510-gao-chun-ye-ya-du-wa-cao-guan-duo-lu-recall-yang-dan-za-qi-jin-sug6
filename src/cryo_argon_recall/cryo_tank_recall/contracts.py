"""Data contracts for heterogeneous three-channel Dewar tank recall and fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RecallQueryProfile:
    """Query constraints passed into the three heterogeneous Dewar recall channels."""

    target_bay: str
    required_grade: str
    max_o2_ppm: float
    max_n2_ppm: float
    max_h2o_ppm: float
    target_pressure_mpa: float
    min_volume_m3: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_bay": self.target_bay,
            "required_grade": self.required_grade,
            "max_o2_ppm": self.max_o2_ppm,
            "max_n2_ppm": self.max_n2_ppm,
            "max_h2o_ppm": self.max_h2o_ppm,
            "target_pressure_mpa": self.target_pressure_mpa,
            "min_volume_m3": self.min_volume_m3,
        }


@dataclass(frozen=True)
class TankCandidate:
    """Dewar tank inventory record with purity, vacuum jacket, route, and boiloff attributes."""

    tank_id: str
    grade: str
    o2_ppm: float
    n2_ppm: float
    h2o_ppm: float
    pressure_mpa: float
    jacket_vacuum_pa: float
    volume_m3: float
    boiloff_rate_pct_day: float
    route_distance_km: float
    home_bay: str
    historical_slot: int = 1
    exposure_propensity: float = 0.5
    historical_ctr: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "grade": self.grade,
            "o2_ppm": self.o2_ppm,
            "n2_ppm": self.n2_ppm,
            "h2o_ppm": self.h2o_ppm,
            "pressure_mpa": self.pressure_mpa,
            "jacket_vacuum_pa": self.jacket_vacuum_pa,
            "volume_m3": self.volume_m3,
            "boiloff_rate_pct_day": self.boiloff_rate_pct_day,
            "route_distance_km": self.route_distance_km,
            "home_bay": self.home_bay,
            "historical_slot": self.historical_slot,
            "exposure_propensity": self.exposure_propensity,
            "historical_ctr": self.historical_ctr,
        }


@dataclass(frozen=True)
class RecallChannelWeights:
    """Normalized fusion weights and RRF damping factor."""

    purity: float = 0.45
    route: float = 0.30
    boiloff: float = 0.25
    rrf_k: int = 60
    zscore_blend: float = 0.35
    rrf_blend: float = 0.65


@dataclass(frozen=True)
class ChannelScores:
    """Raw, Z-Score calibrated, and RRF rank metrics per candidate tank."""

    tank_id: str
    raw_purity: float
    raw_route: float
    raw_boiloff: float
    z_purity: float
    z_route: float
    z_boiloff: float
    rank_purity: int
    rank_route: int
    rank_boiloff: int
    rrf_score: float
    calibrated_z_score: float
    fused_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "raw_purity": round(self.raw_purity, 6),
            "raw_route": round(self.raw_route, 6),
            "raw_boiloff": round(self.raw_boiloff, 6),
            "z_purity": round(self.z_purity, 6),
            "z_route": round(self.z_route, 6),
            "z_boiloff": round(self.z_boiloff, 6),
            "rank_purity": self.rank_purity,
            "rank_route": self.rank_route,
            "rank_boiloff": self.rank_boiloff,
            "rrf_score": round(self.rrf_score, 8),
            "calibrated_z_score": round(self.calibrated_z_score, 8),
            "fused_score": round(self.fused_score, 8),
        }


@dataclass(frozen=True)
class RecallFusionResult:
    """Ranked multi-channel recall pool plus channel calibration statistics."""

    ranked_tanks: tuple[ChannelScores, ...] = field(default_factory=tuple)
    channel_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    total_candidates: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_candidates": self.total_candidates,
            "channel_stats": self.channel_stats,
            "ranked_tanks": [item.to_dict() for item in self.ranked_tanks],
        }
