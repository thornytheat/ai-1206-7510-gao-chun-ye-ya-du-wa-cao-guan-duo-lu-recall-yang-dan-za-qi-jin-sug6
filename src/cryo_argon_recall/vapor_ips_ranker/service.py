"""IPS debiasing, Decimal-verified shifted LogSumExp, and batch-invariant scoring service."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Iterable, Sequence

from .contracts import (
    BatchScoreItem,
    BatchScoreOutput,
    RankCandidateInput,
    RankedTankScore,
    RankerDiagnostics,
)


def stable_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute shifted LogSumExp(logits / T) without overflow/underflow on +/-500 inputs."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    if not logits:
        return float("-inf")
    scaled = [float(x) / temperature for x in logits]
    max_val = max(scaled)
    if math.isinf(max_val):
        return max_val
    acc = sum(math.exp(x - max_val) for x in scaled)
    return max_val + math.log(acc)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute shifted Softmax(logits / T) invariant to large constant shifts."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    if not logits:
        return []
    scaled = [float(x) / temperature for x in logits]
    max_val = max(scaled)
    exps = [math.exp(x - max_val) for x in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        uniform = 1.0 / len(logits)
        return [uniform for _ in logits]
    return [val / denom for val in exps]


def decimal_logsumexp_oracle(logits: Sequence[float], temperature: float = 1.0, prec: int = 50) -> Decimal:
    """High-precision Decimal reference oracle for LogSumExp verification."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    if not logits:
        return Decimal("-Infinity")
    with localcontext() as ctx:
        ctx.prec = prec
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        m_val = max(scaled)
        total = sum((val - m_val).exp() for val in scaled)
        return m_val + total.ln()


def decimal_softmax_oracle(logits: Sequence[float], temperature: float = 1.0, prec: int = 50) -> list[Decimal]:
    """High-precision Decimal reference oracle for Softmax verification."""
    if not logits:
        return []
    with localcontext() as ctx:
        ctx.prec = prec
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        m_val = max(scaled)
        exps = [(val - m_val).exp() for val in scaled]
        denom = sum(exps)
        return [val / denom for val in exps]


class VaporIpsRankerService:
    """Debiases tank exposure propensity via IPS and enforces batch-invariant masked scoring."""

    def __init__(self, active_config_hash: str = "init", min_propensity: float = 0.15) -> None:
        self.active_config_hash = active_config_hash
        self.min_propensity = min_propensity
        self._cache: dict[tuple[str, float, tuple[tuple[str, float, float, float], ...]], RankerDiagnostics] = {}
        self.invalidation_count = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Invalidate cached ranker evaluations when policy config_hash rotates."""
        cleared = len(self._cache)
        self._cache.clear()
        self.active_config_hash = new_config_hash
        self.invalidation_count += 1
        return cleared

    def cache_size(self) -> int:
        return len(self._cache)

    def compute_ips_weight(self, propensity: float, min_propensity: float | None = None) -> float:
        """Compute clipped Inverse Propensity Score weight w = 1 / max(p, p_min)."""
        floor = self.min_propensity if min_propensity is None else min_propensity
        bounded = max(float(propensity), max(floor, 1e-6))
        return 1.0 / min(1.0, bounded)

    def score_batch(
        self,
        items: Sequence[BatchScoreItem],
        temperature: float = 1.0,
    ) -> list[BatchScoreOutput]:
        """Batch-invariant masked scoring: padding (mask=0) never alters valid positions or item outputs."""
        if temperature <= 0.0:
            raise ValueError("temperature must be strictly positive")

        outputs: list[BatchScoreOutput] = []
        for item in items:
            if len(item.logits) != len(item.mask):
                raise ValueError(f"logits/mask length mismatch for item {item.item_id}")

            valid_indices = [idx for idx, m in enumerate(item.mask) if int(m) != 0]
            if not valid_indices:
                outputs.append(
                    BatchScoreOutput(
                        item_id=item.item_id,
                        valid_length=0,
                        logsumexp_value=0.0,
                        masked_probs=tuple(0.0 for _ in item.logits),
                        invariant_score=0.0,
                    )
                )
                continue

            # Lock statistics strictly per item over unmasked positions only
            valid_vals = [float(item.logits[idx]) for idx in valid_indices]
            n_valid = len(valid_vals)
            mean_val = sum(valid_vals) / n_valid
            var_val = sum((v - mean_val) ** 2 for v in valid_vals) / n_valid
            std_val = math.sqrt(var_val)

            # Shifted normalization and masked softmax independent of batch size or trailing pads
            lse = stable_logsumexp(valid_vals, temperature=temperature)
            valid_probs = stable_softmax(valid_vals, temperature=temperature)

            full_probs = [0.0 for _ in item.logits]
            for pos, prob in zip(valid_indices, valid_probs):
                full_probs[pos] = prob

            # Expected calibrated score weighted by valid-only probabilities
            weighted_logit = sum(val * prob for val, prob in zip(valid_vals, valid_probs))
            norm_spread = std_val / (1.0 + abs(mean_val))
            invariant_score = weighted_logit + 0.1 * norm_spread

            outputs.append(
                BatchScoreOutput(
                    item_id=item.item_id,
                    valid_length=n_valid,
                    logsumexp_value=lse,
                    masked_probs=tuple(full_probs),
                    invariant_score=invariant_score,
                )
            )
        return outputs

    def rerank(
        self,
        candidates: Iterable[RankCandidateInput],
        config_hash: str | None = None,
        temperature: float = 1.0,
        min_propensity: float | None = None,
    ) -> RankerDiagnostics:
        """Apply SNIPS exposure debiasing and shifted Softmax probability calibration."""
        eff_hash = config_hash or self.active_config_hash
        if eff_hash != self.active_config_hash:
            self.invalidate_cache(eff_hash)

        items = list(candidates)
        if not items:
            return RankerDiagnostics(
                config_hash=eff_hash,
                temperature=temperature,
                logsumexp_total=0.0,
                cache_hit=False,
                ranked_tanks=(),
            )

        sig = tuple(
            (c.tank_id, round(c.fused_recall_score, 8), round(c.historical_ctr, 8), round(c.exposure_propensity, 8))
            for c in items
        )
        cache_key = (eff_hash, round(float(temperature), 8), sig)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return RankerDiagnostics(
                config_hash=cached.config_hash,
                temperature=cached.temperature,
                logsumexp_total=cached.logsumexp_total,
                cache_hit=True,
                ranked_tanks=cached.ranked_tanks,
            )

        raw_ips = [self.compute_ips_weight(c.exposure_propensity, min_propensity=min_propensity) for c in items]
        ips_sum = max(sum(raw_ips), 1e-9)
        snips = [w / ips_sum * len(items) for w in raw_ips]

        debiased_logits: list[float] = []
        for cand, sw in zip(items, snips):
            # Combines calibrated multi-channel recall with IPS-debiased historical fulfillment lift
            ips_lift = cand.historical_ctr * sw
            debiased = 0.65 * cand.fused_recall_score + 0.35 * ips_lift + 0.05 * math.tanh(cand.raw_logit / 100.0)
            debiased_logits.append(debiased)

        lse_total = stable_logsumexp(debiased_logits, temperature=temperature)
        probs = stable_softmax(debiased_logits, temperature=temperature)

        scored = [
            RankedTankScore(
                tank_id=cand.tank_id,
                fused_recall_score=cand.fused_recall_score,
                ips_weight=w_raw,
                snips_weight=w_snips,
                debiased_score=deb,
                calibrated_prob=prob,
                rank=0,
            )
            for cand, w_raw, w_snips, deb, prob in zip(items, raw_ips, snips, debiased_logits, probs)
        ]
        scored.sort(key=lambda r: (-round(r.debiased_score, 12), r.tank_id))
        ranked = tuple(
            RankedTankScore(
                tank_id=row.tank_id,
                fused_recall_score=row.fused_recall_score,
                ips_weight=row.ips_weight,
                snips_weight=row.snips_weight,
                debiased_score=row.debiased_score,
                calibrated_prob=row.calibrated_prob,
                rank=idx,
            )
            for idx, row in enumerate(scored, start=1)
        )

        result = RankerDiagnostics(
            config_hash=eff_hash,
            temperature=temperature,
            logsumexp_total=lse_total,
            cache_hit=False,
            ranked_tanks=ranked,
        )
        self._cache[cache_key] = result
        return result
