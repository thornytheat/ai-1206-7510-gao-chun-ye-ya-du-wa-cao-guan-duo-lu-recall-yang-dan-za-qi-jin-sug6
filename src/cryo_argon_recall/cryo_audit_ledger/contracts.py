"""Data contracts for SHA-256 hash-chained dispatch/quarantine ledgers and atomic exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerRecord:
    """Single immutable hash-chained entry recording a dispatch pool or quarantine notice."""

    seq_no: int
    entry_id: str
    record_kind: str
    tank_id: str
    bay_id: str
    config_hash: str
    reason_codes: tuple[str, ...]
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    recorded_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "record_kind": self.record_kind,
            "tank_id": self.tank_id,
            "bay_id": self.bay_id,
            "config_hash": self.config_hash,
            "reason_codes": list(self.reason_codes),
            "payload": dict(self.payload),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_at_utc": self.recorded_at_utc,
        }


@dataclass(frozen=True)
class ChainVerificationReport:
    """Result of validating every prev_hash link and entry_hash digest across the ledger."""

    valid: bool
    total_entries: int
    head_hash: str
    broken_seq_no: int | None = None
    failure_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "head_hash": self.head_hash,
            "broken_seq_no": self.broken_seq_no,
            "failure_code": self.failure_code,
        }


@dataclass(frozen=True)
class AtomicExportReceipt:
    """Receipt returned after fsync + os.replace atomic JSON ledger export."""

    output_path: str
    entry_count: int
    head_hash: str
    config_hash: str
    bytes_written: int
    atomic_method: str = "NamedTemporaryFile+fsync+os.replace"
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "config_hash": self.config_hash,
            "bytes_written": self.bytes_written,
            "atomic_method": self.atomic_method,
            "warnings": list(self.warnings),
        }
