"""Data contracts for IPS exposure debiasing and batch-invariant cryogenic scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RankCandidateInput:
    """Candidate tank telemetry and historical exposure propensity for IPS reranking."""

    tank_id: str
    fused_recall_score: float
    historical_ctr: float
    exposure_propensity: float
    historical_slot: int
    raw_logit: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "fused_recall_score": self.fused_recall_score,
            "historical_ctr": self.historical_ctr,
            "exposure_propensity": self.exposure_propensity,
            "historical_slot": self.historical_slot,
            "raw_logit": self.raw_logit,
        }


@dataclass(frozen=True)
class BatchScoreItem:
    """Single sequence or candidate feature vector with explicit validity mask (1=valid, 0=pad)."""

    item_id: str
    logits: tuple[float, ...]
    mask: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "logits": list(self.logits),
            "mask": list(self.mask),
        }


@dataclass(frozen=True)
class BatchScoreOutput:
    """Batch-invariant per-item logsumexp, masked probabilities, and aggregated utility score."""

    item_id: str
    valid_length: int
    logsumexp_value: float
    masked_probs: tuple[float, ...]
    invariant_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "valid_length": self.valid_length,
            "logsumexp_value": self.logsumexp_value,
            "masked_probs": list(self.masked_probs),
            "invariant_score": self.invariant_score,
        }


@dataclass(frozen=True)
class RankedTankScore:
    """Final IPS-debiased and calibrated tank ranking entry."""

    tank_id: str
    fused_recall_score: float
    ips_weight: float
    snips_weight: float
    debiased_score: float
    calibrated_prob: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "tank_id": self.tank_id,
            "fused_recall_score": round(self.fused_recall_score, 6),
            "ips_weight": round(self.ips_weight, 6),
            "snips_weight": round(self.snips_weight, 6),
            "debiased_score": round(self.debiased_score, 8),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "rank": self.rank,
        }


@dataclass(frozen=True)
class RankerDiagnostics:
    """Output bundle containing ranked tanks, logsumexp stability check, and cache state."""

    config_hash: str
    temperature: float
    logsumexp_total: float
    cache_hit: bool
    ranked_tanks: tuple[RankedTankScore, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "temperature": self.temperature,
            "logsumexp_total": round(self.logsumexp_total, 8),
            "cache_hit": self.cache_hit,
            "ranked_tanks": [item.to_dict() for item in self.ranked_tanks],
        }
