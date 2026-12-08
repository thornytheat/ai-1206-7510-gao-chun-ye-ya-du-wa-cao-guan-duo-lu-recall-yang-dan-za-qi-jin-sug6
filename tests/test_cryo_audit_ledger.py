"""Unit tests for cryo_audit_ledger subpackage."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from cryo_argon_recall.cryo_audit_ledger import CryoAuditLedgerService
from cryo_argon_recall.permit_wal_db import PermitWalDb


class TestCryoAuditLedger(unittest.TestCase):
    def test_hash_chain_continuity_and_verification(self) -> None:
        ledger = CryoAuditLedgerService(active_config_hash="cfg-1")
        r1 = ledger.record_entry("DISPATCH_POOL", "DEWAR-AR-101", "CZ-Bay-A", "cfg-1", ("PERMITTED",), {"rank": 1})
        r2 = ledger.record_entry("QUARANTINE_NOTICE", "DEWAR-AR-104", "CZ-Bay-A", "cfg-1", ("IMPURITY_O2_EXCEEDED",), {"o2": 1.35})
        self.assertEqual(r1.prev_hash, "0" * 64)
        self.assertEqual(r2.prev_hash, r1.entry_hash)
        report = ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.head_hash, r2.entry_hash)

    def test_tampered_payload_detected(self) -> None:
        ledger = CryoAuditLedgerService(active_config_hash="cfg-1")
        r1 = ledger.record_entry("DISPATCH_POOL", "DEWAR-AR-101", "CZ-Bay-A", "cfg-1", ("PERMITTED",), {"rank": 1})
        r2 = ledger.record_entry("QUARANTINE_NOTICE", "DEWAR-AR-104", "CZ-Bay-A", "cfg-1", ("IMPURITY_O2_EXCEEDED",), {"o2": 1.35})
        tampered = replace(r1, payload={"rank": 99})
        report = CryoAuditLedgerService.verify_records([tampered, r2])
        self.assertFalse(report.valid)
        self.assertEqual(report.failure_code, "LEDGER_HASH_MISMATCH")
        self.assertEqual(report.broken_seq_no, 1)

    def test_broken_prev_hash_link_detected(self) -> None:
        ledger = CryoAuditLedgerService(active_config_hash="cfg-1")
        r1 = ledger.record_entry("DISPATCH_POOL", "DEWAR-AR-101", "CZ-Bay-A", "cfg-1", ("PERMITTED",), {"rank": 1})
        r2 = ledger.record_entry("DISPATCH_POOL", "DEWAR-AR-102", "CZ-Bay-B", "cfg-1", ("PERMITTED",), {"rank": 2})
        broken_r2 = replace(r2, prev_hash="f" * 64)
        report = CryoAuditLedgerService.verify_records([r1, broken_r2])
        self.assertFalse(report.valid)
        self.assertEqual(report.failure_code, "LEDGER_PREV_HASH_BROKEN")

    def test_atomic_json_export_replaces_cleanly_without_leftover_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = CryoAuditLedgerService(active_config_hash="cfg-export")
            ledger.record_entry("DISPATCH_POOL", "DEWAR-AR-101", "CZ-Bay-A", "cfg-export", ("PERMITTED",), {"vol": "12.5"})
            target = Path(tmp_dir) / "exports" / "snapshot.json"
            receipt = ledger.export_atomic_json(target)
            self.assertTrue(target.is_file())
            self.assertEqual(receipt.entry_count, 1)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertTrue(loaded["chain_verification"]["valid"])
            self.assertEqual(len(loaded["entries"]), 1)
            leftover_tmps = list(target.parent.glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_config_hash_query_cache_and_invalidation(self) -> None:
        db = PermitWalDb(":memory:")
        try:
            ledger = CryoAuditLedgerService(db=db, active_config_hash="cfg-a")
            ledger.record_entry("DISPATCH_POOL", "T1", "CZ-Bay-A", "cfg-a", ("OK",), {})
            _ = ledger.list_entries()
            self.assertEqual(ledger.cache_size(), 1)
            cleared = ledger.invalidate_cache("cfg-b")
            self.assertEqual(cleared, 1)
            self.assertEqual(ledger.cache_size(), 0)
            self.assertEqual(ledger.active_config_hash, "cfg-b")
        finally:
            db.close()

    def test_invalid_record_kind_rejected(self) -> None:
        ledger = CryoAuditLedgerService()
        with self.assertRaises(ValueError):
            ledger.record_entry("UNKNOWN_KIND", "T1", "CZ-Bay-A", "cfg-a", (), {})


if __name__ == "__main__":
    unittest.main()
