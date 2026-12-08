"""Unit tests for vapor_ips_ranker subpackage."""

from __future__ import annotations

import math
import unittest

from cryo_argon_recall.vapor_ips_ranker import (
    BatchScoreItem,
    RankCandidateInput,
    VaporIpsRankerService,
    decimal_logsumexp_oracle,
    decimal_softmax_oracle,
    stable_logsumexp,
    stable_softmax,
)


class TestVaporIpsRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.ranker = VaporIpsRankerService(active_config_hash="hash-r1", min_propensity=0.15)

    def test_shifted_logsumexp_matches_decimal(self) -> None:
        extreme_pos = [500.0, 498.5, -500.0, 499.2]
        extreme_neg = [-500.0, -499.0, -505.0]
        for vec in (extreme_pos, extreme_neg):
            lse_val = stable_logsumexp(vec, temperature=1.0)
            oracle = float(decimal_logsumexp_oracle(vec, temperature=1.0, prec=50))
            self.assertFalse(math.isnan(lse_val) or math.isinf(lse_val))
            self.assertLess(abs(lse_val - oracle), 1e-6)

            probs = stable_softmax(vec, temperature=1.0)
            p_oracle = [float(x) for x in decimal_softmax_oracle(vec, temperature=1.0, prec=50)]
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            for p, po in zip(probs, p_oracle):
                self.assertLess(abs(p - po), 1e-6)

    def test_batch_invariance_single_vs_padded_batch8(self) -> None:
        single_vectors = [
            BatchScoreItem("ITEM-0", (1.8, -0.4, 2.3), (1, 1, 1)),
            BatchScoreItem("ITEM-1", (4.5, 4.5, 4.5, 4.5, 4.5), (1, 1, 1, 1, 1)),
            BatchScoreItem("ITEM-2", (-12.0, 0.5), (1, 1)),
            BatchScoreItem("ITEM-3", (3.1, 2.2, 1.1, 0.0, -1.0, -2.0), (1, 1, 1, 1, 1, 1)),
            BatchScoreItem("ITEM-4", (0.25,), (1,)),
            BatchScoreItem("ITEM-5", (10.0, 9.0, 8.0, 7.0), (1, 1, 1, 1)),
            BatchScoreItem("ITEM-6", (-500.0, 500.0, 499.0), (1, 1, 1)),
            BatchScoreItem("ITEM-7", (0.0, 1.5, -1.5, 2.5, -2.5, 3.5, 4.5, 5.5), (1, 1, 1, 1, 1, 1, 1, 1)),
        ]
        # Run batch=1 independently for each item
        batch1_results = {
            item.item_id: self.ranker.score_batch([item], temperature=1.2)[0]
            for item in single_vectors
        }

        # Pad all items to length 8 with extreme garbage in masked positions (mask=0)
        padded_batch8 = []
        for idx, item in enumerate(single_vectors):
            pad_len = 8 - len(item.logits)
            padded_logits = item.logits + tuple(999.0 if idx % 2 == 0 else -999.0 for _ in range(pad_len))
            padded_mask = item.mask + (0,) * pad_len
            padded_batch8.append(BatchScoreItem(item.item_id, padded_logits, padded_mask))

        batch8_results = self.ranker.score_batch(padded_batch8, temperature=1.2)
        for out8 in batch8_results:
            out1 = batch1_results[out8.item_id]
            self.assertEqual(out8.valid_length, out1.valid_length)
            self.assertLess(abs(out8.logsumexp_value - out1.logsumexp_value), 1e-9)
            self.assertLess(abs(out8.invariant_score - out1.invariant_score), 1e-9)
            for pos in range(out1.valid_length):
                self.assertLess(abs(out8.masked_probs[pos] - out1.masked_probs[pos]), 1e-9)
            for pad_pos in range(out1.valid_length, 8):
                self.assertEqual(out8.masked_probs[pad_pos], 0.0)

    def test_ips_debiasing_promotes_underexposed_tail_tank(self) -> None:
        # Both tanks have identical fused recall & CTR, but T-TAIL had low exposure propensity (0.18 vs 0.95)
        cands = [
            RankCandidateInput("T-TOP", fused_recall_score=1.0, historical_ctr=0.75, exposure_propensity=0.95, historical_slot=1, raw_logit=2.0),
            RankCandidateInput("T-TAIL", fused_recall_score=1.0, historical_ctr=0.75, exposure_propensity=0.18, historical_slot=7, raw_logit=2.0),
        ]
        diag = self.ranker.rerank(cands, config_hash="hash-r1")
        self.assertEqual(diag.ranked_tanks[0].tank_id, "T-TAIL")
        self.assertGreater(diag.ranked_tanks[0].ips_weight, diag.ranked_tanks[1].ips_weight)

    def test_propensity_floor_prevents_explosion(self) -> None:
        w_zero = self.ranker.compute_ips_weight(0.0, min_propensity=0.2)
        self.assertAlmostEqual(w_zero, 5.0, places=6)

    def test_cache_invalidation_on_config_hash_change(self) -> None:
        cands = [RankCandidateInput("T1", 1.0, 0.8, 0.5, 2, 1.5)]
        d1 = self.ranker.rerank(cands, config_hash="hash-r1")
        d2 = self.ranker.rerank(cands, config_hash="hash-r1")
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)

        self.ranker.invalidate_cache("hash-r2")
        self.assertEqual(self.ranker.cache_size(), 0)
        d3 = self.ranker.rerank(cands, config_hash="hash-r2")
        self.assertFalse(d3.cache_hit)

    def test_all_masked_batch_item_safe(self) -> None:
        out = self.ranker.score_batch([BatchScoreItem("ALL-PAD", (10.0, 20.0), (0, 0))])
        self.assertEqual(out[0].valid_length, 0)
        self.assertEqual(out[0].invariant_score, 0.0)
        self.assertEqual(out[0].masked_probs, (0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
