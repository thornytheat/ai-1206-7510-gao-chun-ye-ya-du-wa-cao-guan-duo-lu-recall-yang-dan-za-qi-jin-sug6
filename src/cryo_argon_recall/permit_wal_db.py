"""SQLite WAL persistence layer with optimistic version locking and unwritable-path memory fallback."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StalePolicyVersionError(RuntimeError):
    """Raised when an optimistic version check fails inside BEGIN IMMEDIATE."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.code = "STALE_VERSION_CONFLICT"
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"STALE_VERSION_CONFLICT: expected version {expected_version}, active version is {actual_version}"
        )


def compute_policy_config_hash(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of policy parameters excluding runtime timestamps."""
    canonical = {
        "version_seq": int(payload.get("version_seq", 1)),
        "version_label": str(payload.get("version_label", "")),
        "max_o2_ppm": round(float(payload.get("max_o2_ppm", 0.8)), 8),
        "max_n2_ppm": round(float(payload.get("max_n2_ppm", 2.0)), 8),
        "max_h2o_ppm": round(float(payload.get("max_h2o_ppm", 1.0)), 8),
        "max_jacket_vacuum_pa": round(float(payload.get("max_jacket_vacuum_pa", 1.5)), 8),
        "min_pressure_mpa": round(float(payload.get("min_pressure_mpa", 0.6)), 8),
        "max_pressure_mpa": round(float(payload.get("max_pressure_mpa", 2.8)), 8),
        "min_propensity": round(float(payload.get("min_propensity", 0.15)), 8),
        "rrf_k": int(payload.get("rrf_k", 60)),
        "channel_weights": {
            str(k): round(float(v), 8)
            for k, v in sorted((payload.get("channel_weights") or {}).items())
        },
        "temperature": round(float(payload.get("temperature", 1.0)), 8),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class PermitWalDb:
    """Thread-safe SQLite WAL store for argon policy revisions and hash-chained quarantine ledgers."""

    def __init__(self, db_path: str | Path) -> None:
        self.requested_path = str(db_path)
        self.storage_mode = "sqlite_wal"
        self.degraded_reason: str | None = None
        self._lock = threading.RLock()
        self._conn = self._open_with_fallback(self.requested_path)
        self._init_schema()

    def _open_with_fallback(self, target: str) -> sqlite3.Connection:
        if target == ":memory:":
            self.storage_mode = "memory_explicit"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        path = Path(target)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.storage_mode = "memory_fallback"
            self.degraded_reason = f"STORAGE_MEMORY_FALLBACK: {type(exc).__name__}: {exc}"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS argon_policy_revisions (
                    version_seq INTEGER PRIMARY KEY,
                    version_label TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS argon_active_pointer (
                    slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS argon_ledger_records (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    record_kind TEXT NOT NULL,
                    tank_id TEXT NOT NULL,
                    bay_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    reason_codes_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS argon_cache_epochs (
                    epoch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version_seq INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    action TEXT NOT NULL,
                    invalidated_modules_json TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );
                """
            )

    def ensure_seed_policy(self, seed_payload: dict[str, Any]) -> dict[str, Any]:
        """Insert initial policy revision atomically if no active pointer exists yet."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT active_version, active_config_hash FROM argon_active_pointer WHERE slot_id = 1;"
                ).fetchone()
                if row is not None:
                    rev = self._conn.execute(
                        "SELECT payload_json, config_hash FROM argon_policy_revisions WHERE version_seq = ?;",
                        (row["active_version"],),
                    ).fetchone()
                    self._conn.execute("COMMIT;")
                    payload = json.loads(rev["payload_json"])
                    payload["config_hash"] = rev["config_hash"]
                    return payload

                version_seq = int(seed_payload.get("version_seq", 1))
                payload = dict(seed_payload)
                payload["version_seq"] = version_seq
                config_hash = compute_policy_config_hash(payload)
                now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                payload.setdefault("updated_at_utc", now_utc)
                self._conn.execute(
                    """
                    INSERT INTO argon_policy_revisions (
                        version_seq, version_label, config_hash, payload_json, updated_by, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        version_seq,
                        str(payload.get("version_label", f"v{version_seq}")),
                        config_hash,
                        json.dumps(payload, sort_keys=True, ensure_ascii=False),
                        str(payload.get("updated_by", "system-seed")),
                        now_utc,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO argon_active_pointer (slot_id, active_version, active_config_hash, updated_at_utc)
                    VALUES (1, ?, ?, ?);
                    """,
                    (version_seq, config_hash, now_utc),
                )
                self._conn.execute("COMMIT;")
                payload["config_hash"] = config_hash
                return payload
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_active_policy(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT r.payload_json, r.config_hash, r.version_seq
                FROM argon_active_pointer p
                JOIN argon_policy_revisions r ON p.active_version = r.version_seq
                WHERE p.slot_id = 1;
                """
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload_json"])
            payload["config_hash"] = row["config_hash"]
            payload["version_seq"] = row["version_seq"]
            return payload

    def list_policy_revisions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT version_seq, version_label, config_hash, payload_json, updated_by, created_at_utc
                FROM argon_policy_revisions
                ORDER BY version_seq ASC;
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = json.loads(row["payload_json"])
                item["config_hash"] = row["config_hash"]
                item["version_seq"] = row["version_seq"]
                item["created_at_utc"] = row["created_at_utc"]
                out.append(item)
            return out

    def publish_policy(
        self,
        expected_version: int,
        updates: dict[str, Any],
        updated_by: str,
        invalidated_modules: list[str],
    ) -> dict[str, Any]:
        """Publish a new policy revision with BEGIN IMMEDIATE optimistic version lock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                ptr = self._conn.execute(
                    "SELECT active_version FROM argon_active_pointer WHERE slot_id = 1;"
                ).fetchone()
                if ptr is None:
                    raise StalePolicyVersionError(expected_version, 0)
                active_version = int(ptr["active_version"])
                if active_version != expected_version:
                    raise StalePolicyVersionError(expected_version, active_version)

                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version_seq), 0) AS max_ver FROM argon_policy_revisions;"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1

                cur_row = self._conn.execute(
                    "SELECT payload_json FROM argon_policy_revisions WHERE version_seq = ?;",
                    (active_version,),
                ).fetchone()
                merged = json.loads(cur_row["payload_json"])
                for key, value in updates.items():
                    if value is not None:
                        merged[key] = value
                now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                merged["version_seq"] = next_version
                merged["updated_by"] = updated_by
                merged["updated_at_utc"] = now_utc
                if not updates.get("version_label"):
                    merged["version_label"] = f"rev-{next_version}"
                config_hash = compute_policy_config_hash(merged)

                self._conn.execute(
                    """
                    INSERT INTO argon_policy_revisions (
                        version_seq, version_label, config_hash, payload_json, updated_by, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        next_version,
                        str(merged["version_label"]),
                        config_hash,
                        json.dumps(merged, sort_keys=True, ensure_ascii=False),
                        updated_by,
                        now_utc,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE argon_active_pointer
                    SET active_version = ?, active_config_hash = ?, updated_at_utc = ?
                    WHERE slot_id = 1;
                    """,
                    (next_version, config_hash, now_utc),
                )
                self._conn.execute(
                    """
                    INSERT INTO argon_cache_epochs (
                        version_seq, config_hash, action, invalidated_modules_json, recorded_at_utc
                    ) VALUES (?, ?, 'PUBLISH', ?, ?);
                    """,
                    (next_version, config_hash, json.dumps(invalidated_modules), now_utc),
                )
                self._conn.execute("COMMIT;")
                merged["config_hash"] = config_hash
                return merged
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def rollback_policy(
        self,
        expected_version: int,
        target_version: int,
        updated_by: str,
        invalidated_modules: list[str],
    ) -> dict[str, Any]:
        """Roll back active policy pointer to target_version by creating a monotonic new pointer state."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                ptr = self._conn.execute(
                    "SELECT active_version FROM argon_active_pointer WHERE slot_id = 1;"
                ).fetchone()
                if ptr is None:
                    raise StalePolicyVersionError(expected_version, 0)
                active_version = int(ptr["active_version"])
                if active_version != expected_version:
                    raise StalePolicyVersionError(expected_version, active_version)

                target_row = self._conn.execute(
                    "SELECT payload_json, config_hash, version_seq FROM argon_policy_revisions WHERE version_seq = ?;",
                    (target_version,),
                ).fetchone()
                if target_row is None:
                    raise KeyError(f"TARGET_VERSION_NOT_FOUND: {target_version}")

                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version_seq), 0) AS max_ver FROM argon_policy_revisions;"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1
                now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                rolled_payload = json.loads(target_row["payload_json"])
                rolled_payload["version_seq"] = next_version
                rolled_payload["version_label"] = f"{rolled_payload.get('version_label', '')}-rollback-from-{active_version}"
                rolled_payload["updated_by"] = updated_by
                rolled_payload["updated_at_utc"] = now_utc
                rolled_payload["rollback_source_version"] = target_version
                new_hash = compute_policy_config_hash(rolled_payload)

                self._conn.execute(
                    """
                    INSERT INTO argon_policy_revisions (
                        version_seq, version_label, config_hash, payload_json, updated_by, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        next_version,
                        str(rolled_payload["version_label"]),
                        new_hash,
                        json.dumps(rolled_payload, sort_keys=True, ensure_ascii=False),
                        updated_by,
                        now_utc,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE argon_active_pointer
                    SET active_version = ?, active_config_hash = ?, updated_at_utc = ?
                    WHERE slot_id = 1;
                    """,
                    (next_version, new_hash, now_utc),
                )
                self._conn.execute(
                    """
                    INSERT INTO argon_cache_epochs (
                        version_seq, config_hash, action, invalidated_modules_json, recorded_at_utc
                    ) VALUES (?, ?, 'ROLLBACK', ?, ?);
                    """,
                    (next_version, new_hash, json.dumps(invalidated_modules), now_utc),
                )
                self._conn.execute("COMMIT;")
                rolled_payload["config_hash"] = new_hash
                return rolled_payload
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def append_ledger_record(
        self,
        entry_id: str,
        record_kind: str,
        tank_id: str,
        bay_id: str,
        config_hash: str,
        reason_codes: list[str],
        payload: dict[str, Any],
        prev_hash: str,
        entry_hash: str,
        recorded_at_utc: str,
    ) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO argon_ledger_records (
                        entry_id, record_kind, tank_id, bay_id, config_hash,
                        reason_codes_json, payload_json, prev_hash, entry_hash, recorded_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        entry_id,
                        record_kind,
                        tank_id,
                        bay_id,
                        config_hash,
                        json.dumps(reason_codes, ensure_ascii=False),
                        json.dumps(payload, sort_keys=True, ensure_ascii=False),
                        prev_hash,
                        entry_hash,
                        recorded_at_utc,
                    ),
                )
                self._conn.execute("COMMIT;")
                return int(cur.lastrowid)
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def fetch_ledger_records(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq_no, entry_id, record_kind, tank_id, bay_id, config_hash,
                       reason_codes_json, payload_json, prev_hash, entry_hash, recorded_at_utc
                FROM argon_ledger_records
                ORDER BY seq_no ASC;
                """
            ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "entry_id": r["entry_id"],
                    "record_kind": r["record_kind"],
                    "tank_id": r["tank_id"],
                    "bay_id": r["bay_id"],
                    "config_hash": r["config_hash"],
                    "reason_codes": json.loads(r["reason_codes_json"]),
                    "payload": json.loads(r["payload_json"]),
                    "prev_hash": r["prev_hash"],
                    "entry_hash": r["entry_hash"],
                    "recorded_at_utc": r["recorded_at_utc"],
                }
                for r in rows
            ]

    def last_ledger_hash(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_hash FROM argon_ledger_records ORDER BY seq_no DESC LIMIT 1;"
            ).fetchone()
            return str(row["entry_hash"]) if row is not None else "0" * 64

    def close(self) -> None:
        with self._lock:
            self._conn.close()
