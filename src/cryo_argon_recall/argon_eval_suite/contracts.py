"""Data contracts for offline MRR, NDCG@k, Recall@k, and empty/all-negative diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline evaluation query with predicted tank IDs and ground-truth relevance."""

    query_id: str
    bucket: str
    predicted_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]
    relevance_grades: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "predicted_ids": list(self.predicted_ids),
            "relevant_ids": list(self.relevant_ids),
            "relevance_grades": dict(self.relevance_grades),
        }


@dataclass(frozen=True)
class QueryEvalMetrics:
    """Per-query ranking metrics and explicit empty-set status."""

    query_id: str
    bucket: str
    status: str
    k: int
    mrr: float
    ndcg_at_k: float
    recall_at_k: float
    precision_at_k: float
    hit_count: int
    relevant_count: int
    prediction_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "status": self.status,
            "k": self.k,
            "mrr": round(self.mrr, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
            "prediction_count": self.prediction_count,
        }


@dataclass(frozen=True)
class EvalSuiteSummary:
    """Aggregate offline evaluation summary with slice breakdown and degenerate counts."""

    k: int
    total_queries: int
    evaluable_queries: int
    empty_relevant_count: int
    empty_predictions_count: int
    all_negative_buckets: tuple[str, ...]
    mean_mrr: float
    mean_ndcg_at_k: float
    mean_recall_at_k: float
    mean_precision_at_k: float
    bucket_summaries: dict[str, dict[str, Any]]
    per_query: tuple[QueryEvalMetrics, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluable_queries": self.evaluable_queries,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_predictions_count": self.empty_predictions_count,
            "all_negative_buckets": list(self.all_negative_buckets),
            "mean_mrr": round(self.mean_mrr, 6),
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "mean_precision_at_k": round(self.mean_precision_at_k, 6),
            "bucket_summaries": self.bucket_summaries,
            "per_query": [q.to_dict() for q in self.per_query],
        }
