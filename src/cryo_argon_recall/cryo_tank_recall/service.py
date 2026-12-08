"""Three-channel cryogenic Dewar recall with Welford Z-Score calibration and RRF fusion."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from .contracts import (
    ChannelScores,
    RecallChannelWeights,
    RecallFusionResult,
    RecallQueryProfile,
    TankCandidate,
)

GRADE_NUMERIC_MAP: dict[str, float] = {
    "6N": 6.0,
    "5.5N": 5.5,
    "5N": 5.0,
    "4.8N": 4.8,
}


def welford_mean_std(values: Sequence[float], eps: float = 1e-12) -> tuple[float, float]:
    """Compute numerically stable mean and population std in a single Welford pass."""
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = 0.0
    m2 = 0.0
    for idx, val in enumerate(values, start=1):
        delta = val - mean
        mean += delta / idx
        delta2 = val - mean
        m2 += delta * delta2
    variance = max(0.0, m2 / n)
    std = math.sqrt(variance)
    return mean, (0.0 if std < eps else std)


def zscore_normalize(values: Sequence[float], eps: float = 1e-12) -> tuple[list[float], float, float]:
    """Calibrate heterogeneous channel scores into zero-mean unit-variance Z-Scores."""
    mean, std = welford_mean_std(values, eps=eps)
    if std <= eps:
        return [0.0 for _ in values], mean, 0.0
    return [(v - mean) / std for v in values], mean, std


def assign_dense_ranks(values: Sequence[float], ids: Sequence[str]) -> dict[str, int]:
    """Assign deterministic 1-based ranks in descending score order (tie-broken by tank_id)."""
    ordered = sorted(zip(values, ids), key=lambda pair: (-pair[0], pair[1]))
    return {tank_id: rank for rank, (_, tank_id) in enumerate(ordered, start=1)}


class CryoTankRecallService:
    """Computes 3 heterogeneous Dewar recall channels and fuses via Z-Score + RRF."""

    def __init__(self, weights: RecallChannelWeights | None = None) -> None:
        self.weights = weights or RecallChannelWeights()

    @staticmethod
    def score_purity_vacuum_channel(tank: TankCandidate, query: RecallQueryProfile) -> float:
        """Channel 1: impurity margin against demand ceiling + MLI vacuum jacket quality."""
        o2_margin = (query.max_o2_ppm - tank.o2_ppm) / max(query.max_o2_ppm, 1e-4)
        n2_margin = (query.max_n2_ppm - tank.n2_ppm) / max(query.max_n2_ppm, 1e-4)
        h2o_margin = (query.max_h2o_ppm - tank.h2o_ppm) / max(query.max_h2o_ppm, 1e-4)
        impurity_score = 0.45 * o2_margin + 0.35 * n2_margin + 0.20 * h2o_margin

        vac_pa = max(tank.jacket_vacuum_pa, 1e-4)
        vacuum_score = -math.log10(vac_pa)

        req_grade = GRADE_NUMERIC_MAP.get(query.required_grade.upper(), 5.5)
        tank_grade = GRADE_NUMERIC_MAP.get(tank.grade.upper(), 5.0)
        grade_bonus = 1.0 if tank_grade >= req_grade else -1.5 * (req_grade - tank_grade)

        return impurity_score * 2.5 + vacuum_score * 1.2 + grade_bonus

    @staticmethod
    def score_route_capacity_channel(tank: TankCandidate, query: RecallQueryProfile) -> float:
        """Channel 2: plant pipeline/cryo-cart distance, bay affinity, pressure, and liquid volume."""
        dist_score = 1.0 / (1.0 + max(0.0, tank.route_distance_km))
        bay_match = 1.0 if tank.home_bay.upper() == query.target_bay.upper() else 0.0
        vol_ratio = min(2.0, tank.volume_m3 / max(query.min_volume_m3, 0.5))
        pressure_gap = abs(tank.pressure_mpa - query.target_pressure_mpa)
        pressure_fit = math.exp(-0.8 * pressure_gap)
        return 40.0 * dist_score + 25.0 * bay_match + 20.0 * vol_ratio + 15.0 * pressure_fit

    @staticmethod
    def score_boiloff_channel(tank: TankCandidate, query: RecallQueryProfile) -> float:
        """Channel 3: historical daily boiloff rate stability and pressure-normalized hold."""
        rate = max(0.01, tank.boiloff_rate_pct_day)
        hold_efficiency = 1.0 / (rate + 0.05)
        pressure_stability = 1.0 / (1.0 + abs(tank.pressure_mpa - query.target_pressure_mpa))
        return hold_efficiency * 0.8 + pressure_stability * 0.4

    def fuse_from_raw_channels(
        self,
        tank_ids: Sequence[str],
        purity_raw: Sequence[float],
        route_raw: Sequence[float],
        boiloff_raw: Sequence[float],
        weights: RecallChannelWeights | None = None,
    ) -> RecallFusionResult:
        """Calibrate raw multi-scale channels via Z-Score and fuse with RRF ranks."""
        n = len(tank_ids)
        if n == 0:
            return RecallFusionResult(ranked_tanks=(), channel_stats={}, total_candidates=0)
        if not (len(purity_raw) == len(route_raw) == len(boiloff_raw) == n):
            raise ValueError("Channel score arrays must share identical length with tank_ids")

        cfg = weights or self.weights
        total_w = max(cfg.purity + cfg.route + cfg.boiloff, 1e-9)
        wp = cfg.purity / total_w
        wr = cfg.route / total_w
        wb = cfg.boiloff / total_w

        z_p, mean_p, std_p = zscore_normalize(purity_raw)
        z_r, mean_r, std_r = zscore_normalize(route_raw)
        z_b, mean_b, std_b = zscore_normalize(boiloff_raw)

        rank_p = assign_dense_ranks(purity_raw, tank_ids)
        rank_r = assign_dense_ranks(route_raw, tank_ids)
        rank_b = assign_dense_ranks(boiloff_raw, tank_ids)

        k = max(1, int(cfg.rrf_k))
        fused_entries: list[ChannelScores] = []
        for idx, tid in enumerate(tank_ids):
            rp = rank_p[tid]
            rr = rank_r[tid]
            rb = rank_b[tid]
            rrf = wp / (k + rp) + wr / (k + rr) + wb / (k + rb)
            cal_z = wp * z_p[idx] + wr * z_r[idx] + wb * z_b[idx]
            # Scale RRF into comparable range with calibrated Z-score
            fused = cfg.rrf_blend * (rrf * (k + 1)) + cfg.zscore_blend * cal_z
            fused_entries.append(
                ChannelScores(
                    tank_id=tid,
                    raw_purity=purity_raw[idx],
                    raw_route=route_raw[idx],
                    raw_boiloff=boiloff_raw[idx],
                    z_purity=z_p[idx],
                    z_route=z_r[idx],
                    z_boiloff=z_b[idx],
                    rank_purity=rp,
                    rank_route=rr,
                    rank_boiloff=rb,
                    rrf_score=rrf,
                    calibrated_z_score=cal_z,
                    fused_score=fused,
                )
            )

        fused_entries.sort(key=lambda item: (-round(item.fused_score, 12), item.tank_id))
        stats = {
            "purity": {"mean": round(mean_p, 6), "std": round(std_p, 6)},
            "route": {"mean": round(mean_r, 6), "std": round(std_r, 6)},
            "boiloff": {"mean": round(mean_b, 6), "std": round(std_b, 6)},
        }
        return RecallFusionResult(
            ranked_tanks=tuple(fused_entries),
            channel_stats=stats,
            total_candidates=n,
        )

    def recall(
        self,
        tanks: Iterable[TankCandidate],
        query: RecallQueryProfile,
        top_k: int | None = None,
        channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0),
    ) -> RecallFusionResult:
        """Evaluate all three heterogeneous channels and return fused candidates."""
        items = list(tanks)
        if not items:
            return RecallFusionResult(ranked_tanks=(), channel_stats={}, total_candidates=0)

        sp, sr, sb = channel_scales
        if sp <= 0 or sr <= 0 or sb <= 0:
            raise ValueError("channel_scales must be strictly positive")

        tank_ids = [t.tank_id for t in items]
        purity_raw = [sp * self.score_purity_vacuum_channel(t, query) for t in items]
        route_raw = [sr * self.score_route_capacity_channel(t, query) for t in items]
        boiloff_raw = [sb * self.score_boiloff_channel(t, query) for t in items]

        result = self.fuse_from_raw_channels(tank_ids, purity_raw, route_raw, boiloff_raw)
        if top_k is not None and top_k >= 0:
            return RecallFusionResult(
                ranked_tanks=result.ranked_tanks[:top_k],
                channel_stats=result.channel_stats,
                total_candidates=result.total_candidates,
            )
        return result
