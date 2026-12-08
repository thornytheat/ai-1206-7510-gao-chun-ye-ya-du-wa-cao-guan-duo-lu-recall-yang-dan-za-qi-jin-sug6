"""Unit tests for argon_eval_suite subpackage."""

from __future__ import annotations

import math
import unittest

from cryo_argon_recall.argon_eval_suite import ArgonEvalSuiteService, EvalQueryCase


class TestArgonEvalSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = ArgonEvalSuiteService()

    def test_empty_and_all_negative_buckets(self) -> None:
        cases = [
            EvalQueryCase("Q1", "nominal", ("T1", "T2"), ("T1",), {"T1": 1.0}),
            EvalQueryCase("Q2", "empty_pred_slice", (), ("T1", "T2")),
            EvalQueryCase("Q3", "all_neg_slice", ("T1", "T2"), ()),
            EvalQueryCase("Q4", "all_neg_slice", (), ()),
        ]
        summary = self.evaluator.evaluate_suite(cases, k=5)
        self.assertEqual(summary.total_queries, 4)
        self.assertEqual(summary.evaluable_queries, 2)
        self.assertEqual(summary.empty_relevant_count, 2)
        self.assertEqual(summary.empty_predictions_count, 1)
        self.assertIn("all_neg_slice", summary.all_negative_buckets)
        self.assertEqual(summary.bucket_summaries["all_neg_slice"]["bucket_status"], "ALL_NEGATIVE_BUCKET")
        # Evaluable queries are Q1 (1.0) and Q2 (0.0), so macro mean must be 0.5
        self.assertAlmostEqual(summary.mean_mrr, 0.5, places=6)
        self.assertAlmostEqual(summary.mean_ndcg_at_k, 0.5, places=6)

    def test_all_empty_suite_does_not_divide_by_zero(self) -> None:
        cases = [
            EvalQueryCase("Q-ONLY-EMPTY-1", "neg_only", ("T1",), ()),
            EvalQueryCase("Q-ONLY-EMPTY-2", "neg_only", (), ()),
        ]
        summary = self.evaluator.evaluate_suite(cases, k=3)
        self.assertEqual(summary.evaluable_queries, 0)
        self.assertEqual(summary.mean_mrr, 0.0)
        self.assertEqual(summary.mean_ndcg_at_k, 0.0)
        self.assertEqual(summary.mean_recall_at_k, 0.0)
        self.assertEqual(summary.all_negative_buckets, ("neg_only",))

    def test_ndcg_graded_relevance_exact_math(self) -> None:
        case = EvalQueryCase(
            query_id="Q-GRADED",
            bucket="graded",
            predicted_ids=("T2", "T1", "T3"),
            relevant_ids=("T1", "T2"),
            relevance_grades={"T1": 2.0, "T2": 1.0},
        )
        m = self.evaluator.evaluate_case(case, k=3)
        # DCG = (2^1-1)/log2(2) + (2^2-1)/log2(3) = 1.0 + 3.0 / log2(3)
        # IDCG = (2^2-1)/log2(2) + (2^1-1)/log2(3) = 3.0 + 1.0 / log2(3)
        expected_dcg = 1.0 + 3.0 / math.log2(3)
        expected_idcg = 3.0 + 1.0 / math.log2(3)
        self.assertAlmostEqual(m.ndcg_at_k, expected_dcg / expected_idcg, places=6)
        self.assertAlmostEqual(m.mrr, 1.0, places=6)
        self.assertAlmostEqual(m.recall_at_k, 1.0, places=6)

    def test_duplicate_predictions_deduplicated(self) -> None:
        case = EvalQueryCase("Q-DUP", "dup", ("T1", "T1", "T2"), ("T1", "T2"))
        m = self.evaluator.evaluate_case(case, k=3)
        self.assertEqual(m.prediction_count, 2)
        self.assertAlmostEqual(m.precision_at_k, 1.0, places=6)

    def test_empty_suite_list_returns_zeros(self) -> None:
        summary = self.evaluator.evaluate_suite([], k=5)
        self.assertEqual(summary.total_queries, 0)
        self.assertEqual(summary.mean_mrr, 0.0)

    def test_invalid_k_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.evaluator.evaluate_suite([], k=0)


if __name__ == "__main__":
    unittest.main()
