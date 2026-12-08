"""Data contracts for SQLite WAL policy publishing, rollback, and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class CacheInvalidationTarget(Protocol):
    """Protocol implemented by downstream modules subscribing to config_hash rotation."""

    def invalidate_cache(self, new_config_hash: str) -> int:
        ...


@dataclass(frozen=True)
class PolicySnapshot:
    """Immutable view of an active or historical inspection/impurity policy revision."""

    version_seq: int
    version_label: str
    config_hash: str
    max_o2_ppm: float
    max_n2_ppm: float
    max_h2o_ppm: float
    max_jacket_vacuum_pa: float
    min_pressure_mpa: float
    max_pressure_mpa: float
    min_propensity: float
    rrf_k: int
    temperature: float
    channel_weights: dict[str, float]
    updated_by: str
    updated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_seq": self.version_seq,
            "version_label": self.version_label,
            "config_hash": self.config_hash,
            "max_o2_ppm": self.max_o2_ppm,
            "max_n2_ppm": self.max_n2_ppm,
            "max_h2o_ppm": self.max_h2o_ppm,
            "max_jacket_vacuum_pa": self.max_jacket_vacuum_pa,
            "min_pressure_mpa": self.min_pressure_mpa,
            "max_pressure_mpa": self.max_pressure_mpa,
            "min_propensity": self.min_propensity,
            "rrf_k": self.rrf_k,
            "temperature": self.temperature,
            "channel_weights": dict(self.channel_weights),
            "updated_by": self.updated_by,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class PolicyPublishRequest:
    """Optimistic-locked mutation payload to publish a new policy revision."""

    expected_version: int
    version_label: str | None = None
    max_o2_ppm: float | None = None
    max_n2_ppm: float | None = None
    max_h2o_ppm: float | None = None
    max_jacket_vacuum_pa: float | None = None
    min_pressure_mpa: float | None = None
    max_pressure_mpa: float | None = None
    min_propensity: float | None = None
    rrf_k: int | None = None
    temperature: float | None = None
    channel_weights: dict[str, float] | None = None
    updated_by: str = "operator"


@dataclass(frozen=True)
class PolicyRollbackRequest:
    """Optimistic-locked rollback request pointing to an earlier version_seq."""

    expected_version: int
    target_version: int
    updated_by: str = "operator"


@dataclass(frozen=True)
class PolicyMutationResult:
    """Audit result returned after publish or rollback with downstream invalidation counts."""

    action: str
    snapshot: PolicySnapshot
    invalidated_targets: dict[str, int] = field(default_factory=dict)
    storage_mode: str = "sqlite_wal"
    degraded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "snapshot": self.snapshot.to_dict(),
            "invalidated_targets": dict(self.invalidated_targets),
            "storage_mode": self.storage_mode,
            "degraded_reason": self.degraded_reason,
        }
