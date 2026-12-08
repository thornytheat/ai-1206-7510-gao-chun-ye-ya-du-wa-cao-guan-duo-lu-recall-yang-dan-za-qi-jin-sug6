"""SHA-256 hash-chained ledger service with config_hash query cache and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from ..permit_wal_db import PermitWalDb
from .contracts import AtomicExportReceipt, ChainVerificationReport, LedgerRecord

GENESIS_HASH = "0" * 64


def compute_entry_hash(
    entry_id: str,
    record_kind: str,
    tank_id: str,
    bay_id: str,
    config_hash: str,
    reason_codes: Sequence[str],
    payload: dict[str, Any],
    prev_hash: str,
    recorded_at_utc: str,
) -> str:
    """Compute canonical SHA-256 digest linking the record to prev_hash."""
    canonical = {
        "entry_id": entry_id,
        "record_kind": record_kind,
        "tank_id": tank_id,
        "bay_id": bay_id,
        "config_hash": config_hash,
        "reason_codes": list(reason_codes),
        "payload": payload,
        "prev_hash": prev_hash,
        "recorded_at_utc": recorded_at_utc,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class CryoAuditLedgerService:
    """Records supply pool dispatches and quarantine blocks into a SHA-256 hash chain."""

    def __init__(self, db: PermitWalDb | None = None, active_config_hash: str = "init") -> None:
        self.db = db
        self.active_config_hash = active_config_hash
        self._memory_records: list[LedgerRecord] = []
        self._query_cache: dict[tuple[str, str], list[LedgerRecord]] = {}
        self.invalidation_count = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached ledger read projections when policy config_hash changes."""
        cleared = len(self._query_cache)
        self._query_cache.clear()
        self.active_config_hash = new_config_hash
        self.invalidation_count += 1
        return cleared

    def cache_size(self) -> int:
        return len(self._query_cache)

    def _current_head_hash(self) -> str:
        if self.db is not None:
            return self.db.last_ledger_hash()
        return self._memory_records[-1].entry_hash if self._memory_records else GENESIS_HASH

    def record_entry(
        self,
        record_kind: str,
        tank_id: str,
        bay_id: str,
        config_hash: str,
        reason_codes: Sequence[str],
        payload: dict[str, Any],
        recorded_at_utc: str | None = None,
        entry_id: str | None = None,
    ) -> LedgerRecord:
        """Append a new hash-chained dispatch or quarantine record and clear read cache."""
        if record_kind not in {"DISPATCH_POOL", "QUARANTINE_NOTICE"}:
            raise ValueError(f"INVALID_RECORD_KIND: {record_kind}")
        if config_hash != self.active_config_hash:
            self.invalidate_cache(config_hash)

        eid = entry_id or f"LDG-{uuid.uuid4().hex[:12].upper()}"
        ts = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_hash = self._current_head_hash()
        reasons = tuple(reason_codes)
        entry_hash = compute_entry_hash(
            entry_id=eid,
            record_kind=record_kind,
            tank_id=tank_id,
            bay_id=bay_id,
            config_hash=config_hash,
            reason_codes=reasons,
            payload=payload,
            prev_hash=prev_hash,
            recorded_at_utc=ts,
        )

        if self.db is not None:
            seq_no = self.db.append_ledger_record(
                entry_id=eid,
                record_kind=record_kind,
                tank_id=tank_id,
                bay_id=bay_id,
                config_hash=config_hash,
                reason_codes=list(reasons),
                payload=payload,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_at_utc=ts,
            )
        else:
            seq_no = len(self._memory_records) + 1

        rec = LedgerRecord(
            seq_no=seq_no,
            entry_id=eid,
            record_kind=record_kind,
            tank_id=tank_id,
            bay_id=bay_id,
            config_hash=config_hash,
            reason_codes=reasons,
            payload=dict(payload),
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_at_utc=ts,
        )
        if self.db is None:
            self._memory_records.append(rec)
        self._query_cache.clear()
        return rec

    def list_entries(self, config_hash_filter: str | None = None) -> list[LedgerRecord]:
        """Return ordered ledger records, cached under active_config_hash."""
        cache_key = (self.active_config_hash, config_hash_filter or "*")
        if cache_key in self._query_cache:
            return list(self._query_cache[cache_key])

        if self.db is not None:
            raw_rows = self.db.fetch_ledger_records()
            records = [
                LedgerRecord(
                    seq_no=row["seq_no"],
                    entry_id=row["entry_id"],
                    record_kind=row["record_kind"],
                    tank_id=row["tank_id"],
                    bay_id=row["bay_id"],
                    config_hash=row["config_hash"],
                    reason_codes=tuple(row["reason_codes"]),
                    payload=row["payload"],
                    prev_hash=row["prev_hash"],
                    entry_hash=row["entry_hash"],
                    recorded_at_utc=row["recorded_at_utc"],
                )
                for row in raw_rows
            ]
        else:
            records = list(self._memory_records)

        if config_hash_filter:
            records = [r for r in records if r.config_hash == config_hash_filter]

        self._query_cache[cache_key] = records
        return list(records)

    @staticmethod
    def verify_records(records: Sequence[LedgerRecord]) -> ChainVerificationReport:
        """Verify genesis anchor, prev_hash continuity, and SHA-256 entry_hash integrity."""
        expected_prev = GENESIS_HASH
        for rec in records:
            if rec.prev_hash != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(records),
                    head_hash=records[-1].entry_hash if records else GENESIS_HASH,
                    broken_seq_no=rec.seq_no,
                    failure_code="LEDGER_PREV_HASH_BROKEN",
                )
            recomputed = compute_entry_hash(
                entry_id=rec.entry_id,
                record_kind=rec.record_kind,
                tank_id=rec.tank_id,
                bay_id=rec.bay_id,
                config_hash=rec.config_hash,
                reason_codes=rec.reason_codes,
                payload=rec.payload,
                prev_hash=rec.prev_hash,
                recorded_at_utc=rec.recorded_at_utc,
            )
            if recomputed != rec.entry_hash:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(records),
                    head_hash=records[-1].entry_hash if records else GENESIS_HASH,
                    broken_seq_no=rec.seq_no,
                    failure_code="LEDGER_HASH_MISMATCH",
                )
            expected_prev = rec.entry_hash

        return ChainVerificationReport(
            valid=True,
            total_entries=len(records),
            head_hash=expected_prev,
        )

    def verify_chain(self) -> ChainVerificationReport:
        return self.verify_records(self.list_entries())

    def export_atomic_json(self, output_path: str | Path) -> AtomicExportReceipt:
        """Export the full ledger snapshot atomically via temp file + fsync + os.replace."""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_entries()
        report = self.verify_records(entries)

        bundle = {
            "schema": "cryo_argon_audit_ledger.v1",
            "active_config_hash": self.active_config_hash,
            "chain_verification": report.to_dict(),
            "entries": [entry.to_dict() for entry in entries],
        }
        payload_bytes = (json.dumps(bundle, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(target.parent),
                prefix=f".{target.stem}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(payload_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, str(target))
            tmp_path = None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                os.unlink(tmp_path)

        return AtomicExportReceipt(
            output_path=str(target),
            entry_count=len(entries),
            head_hash=report.head_hash,
            config_hash=self.active_config_hash,
            bytes_written=len(payload_bytes),
        )
