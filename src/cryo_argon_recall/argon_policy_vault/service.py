"""SQLite WAL optimistic policy vault with config_hash rotation and subscriber invalidation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..permit_wal_db import PermitWalDb, StalePolicyVersionError
from .contracts import (
    CacheInvalidationTarget,
    PolicyMutationResult,
    PolicyPublishRequest,
    PolicyRollbackRequest,
    PolicySnapshot,
)

DEFAULT_SEED_POLICY: dict[str, Any] = {
    "version_seq": 1,
    "version_label": "2026.12-cz-baseline",
    "max_o2_ppm": 0.8,
    "max_n2_ppm": 2.0,
    "max_h2o_ppm": 1.0,
    "max_jacket_vacuum_pa": 1.5,
    "min_pressure_mpa": 0.6,
    "max_pressure_mpa": 2.8,
    "min_propensity": 0.15,
    "rrf_k": 60,
    "channel_weights": {"purity": 0.45, "route": 0.30, "boiloff": 0.25},
    "temperature": 1.0,
    "updated_by": "plant-safety-board",
    "updated_at_utc": "2026-12-01T00:00:00Z",
}


class PolicyVaultError(ValueError):
    """Raised on invalid policy threshold values or missing rollback target."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class ArgonPolicyVaultService:
    """Manages versioned inspection & impurity rules with optimistic WAL locking."""

    def __init__(
        self,
        db: PermitWalDb,
        seed_policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self._subscribers: dict[str, CacheInvalidationTarget] = {}
        initial = dict(DEFAULT_SEED_POLICY)
        if seed_policy:
            initial.update(seed_policy)
        self.db.ensure_seed_policy(initial)

    @classmethod
    def from_config_file(cls, db: PermitWalDb, policy_path: str | Path) -> "ArgonPolicyVaultService":
        path = Path(policy_path)
        seed = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        return cls(db=db, seed_policy=seed)

    def register_subscriber(self, name: str, target: CacheInvalidationTarget) -> None:
        """Register a downstream service whose cache must clear on config_hash change."""
        self._subscribers[name] = target

    def subscriber_names(self) -> list[str]:
        return list(self._subscribers.keys())

    @staticmethod
    def _to_snapshot(raw: dict[str, Any]) -> PolicySnapshot:
        return PolicySnapshot(
            version_seq=int(raw["version_seq"]),
            version_label=str(raw.get("version_label", "")),
            config_hash=str(raw["config_hash"]),
            max_o2_ppm=float(raw["max_o2_ppm"]),
            max_n2_ppm=float(raw["max_n2_ppm"]),
            max_h2o_ppm=float(raw["max_h2o_ppm"]),
            max_jacket_vacuum_pa=float(raw["max_jacket_vacuum_pa"]),
            min_pressure_mpa=float(raw["min_pressure_mpa"]),
            max_pressure_mpa=float(raw["max_pressure_mpa"]),
            min_propensity=float(raw.get("min_propensity", 0.15)),
            rrf_k=int(raw.get("rrf_k", 60)),
            temperature=float(raw.get("temperature", 1.0)),
            channel_weights={str(k): float(v) for k, v in (raw.get("channel_weights") or {}).items()},
            updated_by=str(raw.get("updated_by", "system")),
            updated_at_utc=str(raw.get("updated_at_utc", "")),
        )

    def get_active_policy(self) -> PolicySnapshot:
        raw = self.db.get_active_policy()
        if raw is None:
            raise PolicyVaultError("NO_ACTIVE_POLICY", "active policy pointer is uninitialized")
        return self._to_snapshot(raw)

    def list_revisions(self) -> list[PolicySnapshot]:
        return [self._to_snapshot(row) for row in self.db.list_policy_revisions()]

    @staticmethod
    def _validate_updates(req: PolicyPublishRequest) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        for field_name in ("max_o2_ppm", "max_n2_ppm", "max_h2o_ppm", "max_jacket_vacuum_pa"):
            val = getattr(req, field_name)
            if val is not None:
                if val <= 0:
                    raise PolicyVaultError("INVALID_THRESHOLD", f"{field_name} must be positive")
                updates[field_name] = float(val)
        if req.min_pressure_mpa is not None:
            if req.min_pressure_mpa < 0:
                raise PolicyVaultError("INVALID_PRESSURE_MIN", "min_pressure_mpa must be non-negative")
            updates["min_pressure_mpa"] = float(req.min_pressure_mpa)
        if req.max_pressure_mpa is not None:
            if req.max_pressure_mpa <= 0:
                raise PolicyVaultError("INVALID_PRESSURE_MAX", "max_pressure_mpa must be positive")
            updates["max_pressure_mpa"] = float(req.max_pressure_mpa)
        if (
            req.min_pressure_mpa is not None
            and req.max_pressure_mpa is not None
            and req.min_pressure_mpa >= req.max_pressure_mpa
        ):
            raise PolicyVaultError("INVERTED_PRESSURE_BAND", "min_pressure_mpa must be < max_pressure_mpa")
        if req.min_propensity is not None:
            if not (0.0 < req.min_propensity <= 1.0):
                raise PolicyVaultError("INVALID_PROPENSITY_FLOOR", "min_propensity must be in (0, 1]")
            updates["min_propensity"] = float(req.min_propensity)
        if req.rrf_k is not None:
            if req.rrf_k < 1:
                raise PolicyVaultError("INVALID_RRF_K", "rrf_k must be >= 1")
            updates["rrf_k"] = int(req.rrf_k)
        if req.temperature is not None:
            if req.temperature <= 0:
                raise PolicyVaultError("INVALID_TEMPERATURE", "temperature must be positive")
            updates["temperature"] = float(req.temperature)
        if req.channel_weights is not None:
            if not req.channel_weights or any(v < 0 for v in req.channel_weights.values()):
                raise PolicyVaultError("INVALID_CHANNEL_WEIGHTS", "channel_weights must be non-empty and >= 0")
            updates["channel_weights"] = {str(k): float(v) for k, v in req.channel_weights.items()}
        if req.version_label is not None:
            updates["version_label"] = req.version_label.strip()
        return updates

    def _broadcast_invalidation(self, new_config_hash: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for name, target in self._subscribers.items():
            counts[name] = int(target.invalidate_cache(new_config_hash))
        return counts

    def publish(self, req: PolicyPublishRequest) -> PolicyMutationResult:
        """Publish a new revision under optimistic version control and invalidate downstream caches."""
        updates = self._validate_updates(req)
        updated_raw = self.db.publish_policy(
            expected_version=req.expected_version,
            updates=updates,
            updated_by=req.updated_by,
            invalidated_modules=self.subscriber_names(),
        )
        snapshot = self._to_snapshot(updated_raw)
        invalidated = self._broadcast_invalidation(snapshot.config_hash)
        return PolicyMutationResult(
            action="PUBLISH",
            snapshot=snapshot,
            invalidated_targets=invalidated,
            storage_mode=self.db.storage_mode,
            degraded_reason=self.db.degraded_reason,
        )

    def rollback(self, req: PolicyRollbackRequest) -> PolicyMutationResult:
        """Roll back to an earlier policy revision under optimistic version control."""
        try:
            updated_raw = self.db.rollback_policy(
                expected_version=req.expected_version,
                target_version=req.target_version,
                updated_by=req.updated_by,
                invalidated_modules=self.subscriber_names(),
            )
        except KeyError as exc:
            raise PolicyVaultError("TARGET_VERSION_NOT_FOUND", str(exc)) from exc
        snapshot = self._to_snapshot(updated_raw)
        invalidated = self._broadcast_invalidation(snapshot.config_hash)
        return PolicyMutationResult(
            action="ROLLBACK",
            snapshot=snapshot,
            invalidated_targets=invalidated,
            storage_mode=self.db.storage_mode,
            degraded_reason=self.db.degraded_reason,
        )
