"""UTC half-open inspection gating, overlap detection, impurity checks, and config-hash caching."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from .contracts import (
    GateBatchSummary,
    GateVerdict,
    InspectionCertificate,
    PolicyLimits,
    TankComplianceInput,
)


def normalize_iso_to_utc(timestamp_str: str) -> datetime:
    """Parse an ISO-8601 timestamp with timezone offset and normalize strictly to UTC."""
    text = timestamp_str.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"INVALID_TIMEZONE: timestamp must include explicit offset or Z: {timestamp_str}")
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tank_material_cache_key(tank: TankComplianceInput) -> tuple[Any, ...]:
    """Canonical fingerprint of the tank materials that determine a verdict.

    The cache is shared across concurrent orders that may verify the same
    ``tank_id`` with different telemetry or certificate packets. Keying only
    on ``tank_id`` + evaluation time could serve order A's verdict to order B;
    the full verdict-relevant material tuple prevents that cross-order reuse.
    """
    cert_key = tuple(
        sorted(
            (str(cert.cert_id), str(cert.valid_from_utc), str(cert.valid_until_utc))
            for cert in tank.inspections
        )
    )
    return (
        float(tank.o2_ppm),
        float(tank.n2_ppm),
        float(tank.h2o_ppm),
        float(tank.pressure_mpa),
        float(tank.jacket_vacuum_pa),
        cert_key,
    )


class ImpurityPermitGateService:
    """Evaluates half-open UTC vessel inspection validity and O2/N2/H2O ppm exceedance blocks."""

    def __init__(self, active_config_hash: str = "init") -> None:
        self.active_config_hash = active_config_hash
        self._cache: dict[tuple[Any, ...], GateVerdict] = {}
        self.invalidation_count = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached permit verdicts whenever upstream policy config_hash changes."""
        cleared = len(self._cache)
        self._cache.clear()
        self.active_config_hash = new_config_hash
        self.invalidation_count += 1
        return cleared

    def cache_size(self) -> int:
        return len(self._cache)

    @staticmethod
    def detect_inspection_overlaps(
        certificates: Sequence[InspectionCertificate],
    ) -> tuple[list[tuple[InspectionCertificate, datetime, datetime]], list[tuple[str, str]], list[str]]:
        """Normalize [start, end) intervals to UTC and flag invalid bounds or pairwise overlaps."""
        parsed: list[tuple[InspectionCertificate, datetime, datetime]] = []
        errors: list[str] = []
        for cert in certificates:
            try:
                start_dt = normalize_iso_to_utc(cert.valid_from_utc)
                end_dt = normalize_iso_to_utc(cert.valid_until_utc)
            except ValueError:
                errors.append("INVALID_INSPECTION_TIMESTAMP")
                continue
            if end_dt <= start_dt:
                errors.append("EMPTY_OR_INVERTED_INSPECTION_WINDOW")
                continue
            parsed.append((cert, start_dt, end_dt))

        parsed.sort(key=lambda item: (item[1], item[2], item[0].cert_id))
        overlaps: list[tuple[str, str]] = []
        for i in range(len(parsed)):
            cert_a, start_a, end_a = parsed[i]
            for j in range(i + 1, len(parsed)):
                cert_b, start_b, end_b = parsed[j]
                # Half-open intervals [start_a, end_a) and [start_b, end_b) overlap iff start_a < end_b and start_b < end_a
                if start_a < end_b and start_b < end_a:
                    overlaps.append((cert_a.cert_id, cert_b.cert_id))
        return parsed, overlaps, errors

    def evaluate_tank(
        self,
        tank: TankComplianceInput,
        limits: PolicyLimits,
        eval_time_utc: str,
        req_o2_limit: float | None = None,
        req_n2_limit: float | None = None,
        req_h2o_limit: float | None = None,
    ) -> GateVerdict:
        """Evaluate a single tank against UTC inspection intervals and gas impurity thresholds."""
        eval_dt = normalize_iso_to_utc(eval_time_utc)
        eval_iso = format_utc_iso(eval_dt)

        eff_o2 = min(limits.max_o2_ppm, req_o2_limit) if req_o2_limit is not None else limits.max_o2_ppm
        eff_n2 = min(limits.max_n2_ppm, req_n2_limit) if req_n2_limit is not None else limits.max_n2_ppm
        eff_h2o = min(limits.max_h2o_ppm, req_h2o_limit) if req_h2o_limit is not None else limits.max_h2o_ppm

        cache_key = (
            limits.config_hash,
            tank.tank_id,
            eval_iso,
            eff_o2,
            eff_n2,
            eff_h2o,
            tank_material_cache_key(tank),
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            return GateVerdict(
                tank_id=cached.tank_id,
                allowed=cached.allowed,
                status=cached.status,
                reason_codes=cached.reason_codes,
                matched_cert_id=cached.matched_cert_id,
                eval_utc=cached.eval_utc,
                config_hash=cached.config_hash,
                overlap_pairs=cached.overlap_pairs,
                cache_hit=True,
            )

        reasons: list[str] = []
        matched_cert: str | None = None
        overlap_pairs: list[tuple[str, str]] = []

        if not tank.inspections:
            reasons.append("NO_INSPECTION_RECORD")
        else:
            parsed, overlaps, parse_errors = self.detect_inspection_overlaps(tank.inspections)
            reasons.extend(parse_errors)
            if overlaps:
                overlap_pairs.extend(overlaps)
                reasons.append("OVERLAP_INSPECTION_CONFLICT")
            active_matches = [
                cert.cert_id
                for cert, start_dt, end_dt in parsed
                if start_dt <= eval_dt < end_dt
            ]
            if active_matches:
                matched_cert = active_matches[0]
            elif parsed:
                if all(eval_dt < start_dt for _, start_dt, _ in parsed):
                    reasons.append("INSPECTION_NOT_YET_EFFECTIVE")
                else:
                    reasons.append("INSPECTION_WINDOW_EXPIRED")

        if tank.o2_ppm > eff_o2:
            reasons.append("IMPURITY_O2_EXCEEDED")
        if tank.n2_ppm > eff_n2:
            reasons.append("IMPURITY_N2_EXCEEDED")
        if tank.h2o_ppm > eff_h2o:
            reasons.append("IMPURITY_H2O_EXCEEDED")
        if tank.jacket_vacuum_pa > limits.max_jacket_vacuum_pa:
            reasons.append("VACUUM_JACKET_DEGRADED")
        if tank.pressure_mpa < limits.min_pressure_mpa or tank.pressure_mpa > limits.max_pressure_mpa:
            reasons.append("PRESSURE_OUT_OF_RANGE")

        # Deduplicate while preserving deterministic priority order
        dedup_reasons = tuple(dict.fromkeys(reasons))
        allowed = len(dedup_reasons) == 0
        status = "PERMITTED" if allowed else "QUARANTINED"

        verdict = GateVerdict(
            tank_id=tank.tank_id,
            allowed=allowed,
            status=status,
            reason_codes=dedup_reasons,
            matched_cert_id=matched_cert,
            eval_utc=eval_iso,
            config_hash=limits.config_hash,
            overlap_pairs=tuple(overlap_pairs),
            cache_hit=False,
        )
        self._cache[cache_key] = verdict
        return verdict

    def gate_batch(
        self,
        tanks: Iterable[TankComplianceInput],
        limits: PolicyLimits,
        eval_time_utc: str,
        req_o2_limit: float | None = None,
        req_n2_limit: float | None = None,
        req_h2o_limit: float | None = None,
    ) -> GateBatchSummary:
        """Gate a pool of tanks and partition into approved and quarantined sets."""
        if limits.config_hash != self.active_config_hash:
            self.invalidate_cache(limits.config_hash)

        eval_iso = format_utc_iso(normalize_iso_to_utc(eval_time_utc))
        verdicts: list[GateVerdict] = []
        approved: list[str] = []
        quarantined: list[str] = []
        hits = 0
        misses = 0

        for tank in tanks:
            verdict = self.evaluate_tank(
                tank=tank,
                limits=limits,
                eval_time_utc=eval_iso,
                req_o2_limit=req_o2_limit,
                req_n2_limit=req_n2_limit,
                req_h2o_limit=req_h2o_limit,
            )
            verdicts.append(verdict)
            if verdict.cache_hit:
                hits += 1
            else:
                misses += 1
            if verdict.allowed:
                approved.append(tank.tank_id)
            else:
                quarantined.append(tank.tank_id)

        return GateBatchSummary(
            eval_utc=eval_iso,
            config_hash=limits.config_hash,
            approved_ids=tuple(approved),
            quarantined_ids=tuple(quarantined),
            verdicts=tuple(verdicts),
            cache_hits=hits,
            cache_misses=misses,
        )
