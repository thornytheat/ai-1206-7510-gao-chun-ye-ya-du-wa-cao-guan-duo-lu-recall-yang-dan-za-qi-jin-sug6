"""Unit tests for cryo_tank_recall subpackage."""

from __future__ import annotations

import unittest

from cryo_argon_recall.cryo_tank_recall import (
    CryoTankRecallService,
    RecallChannelWeights,
    RecallQueryProfile,
    TankCandidate,
)
from cryo_argon_recall.cryo_tank_recall.service import welford_mean_std, zscore_normalize


class TestCryoTankRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CryoTankRecallService()
        self.query = RecallQueryProfile(
            target_bay="CZ-Bay-A",
            required_grade="6N",
            max_o2_ppm=0.5,
            max_n2_ppm=1.2,
            max_h2o_ppm=0.8,
            target_pressure_mpa=1.6,
            min_volume_m3=8.0,
        )
        self.tanks = [
            TankCandidate("T1", "6N", 0.2, 0.5, 0.3, 1.65, 0.06, 12.0, 0.15, 1.2, "CZ-Bay-A"),
            TankCandidate("T2", "5.5N", 0.4, 0.9, 0.4, 1.55, 0.25, 10.0, 0.22, 0.7, "CZ-Bay-A"),
            TankCandidate("T3", "6N", 0.18, 0.45, 0.2, 1.75, 0.04, 15.0, 0.12, 2.5, "CZ-Bay-B"),
            TankCandidate("T4", "5N", 0.9, 1.8, 0.9, 1.45, 0.60, 7.5, 0.35, 3.8, "CZ-Bay-C"),
        ]

    def test_channel_scaling_invariance(self) -> None:
        base = self.service.recall(self.tanks, self.query, channel_scales=(1.0, 1.0, 1.0))
        scaled_route = self.service.recall(self.tanks, self.query, channel_scales=(1.0, 10000.0, 1.0))
        scaled_purity = self.service.recall(self.tanks, self.query, channel_scales=(500.0, 1.0, 0.01))

        base_order = [r.tank_id for r in base.ranked_tanks]
        self.assertEqual(base_order, [r.tank_id for r in scaled_route.ranked_tanks])
        self.assertEqual(base_order, [r.tank_id for r in scaled_purity.ranked_tanks])
        for b, sr in zip(base.ranked_tanks, scaled_route.ranked_tanks):
            self.assertAlmostEqual(b.fused_score, sr.fused_score, places=7)

    def test_welford_large_offset_and_zero_variance(self) -> None:
        shifted = [1e6 + 1.0, 1e6 + 2.0, 1e6 + 3.0]
        mean, std = welford_mean_std(shifted)
        self.assertAlmostEqual(mean, 1e6 + 2.0, places=6)
        self.assertAlmostEqual(std, (2.0 / 3.0) ** 0.5, places=6)

        z_const, c_mean, c_std = zscore_normalize([42.0, 42.0, 42.0])
        self.assertEqual(z_const, [0.0, 0.0, 0.0])
        self.assertAlmostEqual(c_mean, 42.0)
        self.assertEqual(c_std, 0.0)

    def test_empty_candidates_returns_empty_result(self) -> None:
        res = self.service.recall([], self.query)
        self.assertEqual(res.total_candidates, 0)
        self.assertEqual(res.ranked_tanks, ())

    def test_top_k_truncation_preserves_total_count(self) -> None:
        res = self.service.recall(self.tanks, self.query, top_k=2)
        self.assertEqual(res.total_candidates, 4)
        self.assertEqual(len(res.ranked_tanks), 2)

    def test_rrf_ranks_match_channel_scores(self) -> None:
        res = self.service.fuse_from_raw_channels(
            tank_ids=["A", "B", "C"],
            purity_raw=[10.0, 5.0, 1.0],
            route_raw=[100.0, 200.0, 300.0],
            boiloff_raw=[0.5, 0.8, 0.2],
            weights=RecallChannelWeights(purity=0.5, route=0.3, boiloff=0.2, rrf_k=60),
        )
        by_id = {row.tank_id: row for row in res.ranked_tanks}
        self.assertEqual(by_id["A"].rank_purity, 1)
        self.assertEqual(by_id["C"].rank_route, 1)
        self.assertEqual(by_id["B"].rank_boiloff, 1)

    def test_invalid_non_positive_channel_scale_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.service.recall(self.tanks, self.query, channel_scales=(1.0, 0.0, 1.0))


if __name__ == "__main__":
    unittest.main()
