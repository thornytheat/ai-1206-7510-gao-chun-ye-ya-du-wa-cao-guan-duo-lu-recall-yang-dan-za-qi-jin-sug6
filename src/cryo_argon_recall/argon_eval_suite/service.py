"""Offline ranking evaluator for MRR, NDCG@k, Recall@k with empty-set & all-negative safety."""

from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

from .contracts import EvalQueryCase, EvalSuiteSummary, QueryEvalMetrics


class ArgonEvalSuiteService:
    """Computes MRR, NDCG@k, Recall@k and guards against empty sets and all-negative slices."""

    @staticmethod
    def _dcg_at_k(gains: Sequence[float], k: int) -> float:
        total = 0.0
        for rank, rel in enumerate(gains[:k], start=1):
            if rel > 0.0:
                total += (2.0 ** rel - 1.0) / math.log2(rank + 1)
        return total

    @staticmethod
    def _extract_positive_grades(case: EvalQueryCase) -> dict[str, float]:
        grades: dict[str, float] = {}
        for tid in case.relevant_ids:
            val = float(case.relevance_grades.get(tid, 1.0))
            if val > 0.0:
                grades[tid] = val
        for tid, raw_val in case.relevance_grades.items():
            val = float(raw_val)
            if val > 0.0 and tid not in grades:
                grades[tid] = val
        return grades

    def evaluate_case(self, case: EvalQueryCase, k: int = 5) -> QueryEvalMetrics:
        """Score a single query case with explicit EMPTY_RELEVANT_SET / EMPTY_PREDICTIONS handling."""
        if k < 1:
            raise ValueError("k must be >= 1")

        pos_grades = self._extract_positive_grades(case)
        rel_count = len(pos_grades)
        # Deduplicate predictions preserving order
        dedup_preds = list(dict.fromkeys(case.predicted_ids))
        pred_count = len(dedup_preds)

        if rel_count == 0:
            return QueryEvalMetrics(
                query_id=case.query_id,
                bucket=case.bucket,
                status="EMPTY_RELEVANT_SET",
                k=k,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                precision_at_k=0.0,
                hit_count=0,
                relevant_count=0,
                prediction_count=pred_count,
            )

        if pred_count == 0:
            return QueryEvalMetrics(
                query_id=case.query_id,
                bucket=case.bucket,
                status="EMPTY_PREDICTIONS",
                k=k,
                mrr=0.0,
                ndcg_at_k=0.0,
                recall_at_k=0.0,
                precision_at_k=0.0,
                hit_count=0,
                relevant_count=rel_count,
                prediction_count=0,
            )

        mrr = 0.0
        for rank, tid in enumerate(dedup_preds, start=1):
            if tid in pos_grades:
                mrr = 1.0 / rank
                break

        top_preds = dedup_preds[:k]
        hits = sum(1 for tid in top_preds if tid in pos_grades)
        recall = hits / rel_count
        precision = hits / len(top_preds)

        actual_gains = [pos_grades.get(tid, 0.0) for tid in top_preds]
        ideal_gains = sorted(pos_grades.values(), reverse=True)
        idcg = self._dcg_at_k(ideal_gains, k)
        ndcg = (self._dcg_at_k(actual_gains, k) / idcg) if idcg > 0.0 else 0.0

        status = "OK" if hits > 0 else "ZERO_HIT"
        return QueryEvalMetrics(
            query_id=case.query_id,
            bucket=case.bucket,
            status=status,
            k=k,
            mrr=mrr,
            ndcg_at_k=ndcg,
            recall_at_k=recall,
            precision_at_k=precision,
            hit_count=hits,
            relevant_count=rel_count,
            prediction_count=pred_count,
        )

    def evaluate_suite(self, cases: Iterable[EvalQueryCase], k: int = 5) -> EvalSuiteSummary:
        """Evaluate all queries and group diagnostics by bucket without zero-division errors."""
        if k < 1:
            raise ValueError("k must be >= 1")

        case_list = list(cases)
        per_query = tuple(self.evaluate_case(c, k=k) for c in case_list)
        if not per_query:
            return EvalSuiteSummary(
                k=k,
                total_queries=0,
                evaluable_queries=0,
                empty_relevant_count=0,
                empty_predictions_count=0,
                all_negative_buckets=(),
                mean_mrr=0.0,
                mean_ndcg_at_k=0.0,
                mean_recall_at_k=0.0,
                mean_precision_at_k=0.0,
                bucket_summaries={},
                per_query=(),
            )

        empty_rel = sum(1 for q in per_query if q.status == "EMPTY_RELEVANT_SET")
        empty_pred = sum(1 for q in per_query if q.status == "EMPTY_PREDICTIONS")
        evaluable = [q for q in per_query if q.status != "EMPTY_RELEVANT_SET"]

        if evaluable:
            mean_mrr = sum(q.mrr for q in evaluable) / len(evaluable)
            mean_ndcg = sum(q.ndcg_at_k for q in evaluable) / len(evaluable)
            mean_recall = sum(q.recall_at_k for q in evaluable) / len(evaluable)
            mean_precision = sum(q.precision_at_k for q in evaluable) / len(evaluable)
        else:
            mean_mrr = 0.0
            mean_ndcg = 0.0
            mean_recall = 0.0
            mean_precision = 0.0

        grouped: dict[str, list[QueryEvalMetrics]] = {}
        for item in per_query:
            grouped.setdefault(item.bucket, []).append(item)

        bucket_summaries: dict[str, dict[str, Any]] = {}
        all_negative_buckets: list[str] = []
        for bucket_name, items in sorted(grouped.items()):
            b_eval = [q for q in items if q.status != "EMPTY_RELEVANT_SET"]
            b_empty_rel = sum(1 for q in items if q.status == "EMPTY_RELEVANT_SET")
            b_empty_pred = sum(1 for q in items if q.status == "EMPTY_PREDICTIONS")
            b_hits = sum(q.hit_count for q in items)

            if not b_eval:
                b_status = "ALL_NEGATIVE_BUCKET"
                all_negative_buckets.append(bucket_name)
                b_mrr = 0.0
                b_ndcg = 0.0
                b_recall = 0.0
            else:
                b_status = "OK" if b_hits > 0 else "ZERO_HIT_BUCKET"
                b_mrr = sum(q.mrr for q in b_eval) / len(b_eval)
                b_ndcg = sum(q.ndcg_at_k for q in b_eval) / len(b_eval)
                b_recall = sum(q.recall_at_k for q in b_eval) / len(b_eval)

            bucket_summaries[bucket_name] = {
                "bucket_status": b_status,
                "total_queries": len(items),
                "evaluable_queries": len(b_eval),
                "empty_relevant_count": b_empty_rel,
                "empty_predictions_count": b_empty_pred,
                "total_hits": b_hits,
                "mean_mrr": round(b_mrr, 6),
                "mean_ndcg_at_k": round(b_ndcg, 6),
                "mean_recall_at_k": round(b_recall, 6),
            }

        return EvalSuiteSummary(
            k=k,
            total_queries=len(per_query),
            evaluable_queries=len(evaluable),
            empty_relevant_count=empty_rel,
            empty_predictions_count=empty_pred,
            all_negative_buckets=tuple(all_negative_buckets),
            mean_mrr=mean_mrr,
            mean_ndcg_at_k=mean_ndcg,
            mean_recall_at_k=mean_recall,
            mean_precision_at_k=mean_precision,
            bucket_summaries=bucket_summaries,
            per_query=per_query,
        )
