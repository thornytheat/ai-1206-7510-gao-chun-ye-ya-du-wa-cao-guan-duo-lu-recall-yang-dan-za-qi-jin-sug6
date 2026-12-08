"""Unit tests for argon_policy_vault subpackage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cryo_argon_recall.argon_policy_vault import (
    ArgonPolicyVaultService,
    PolicyPublishRequest,
    PolicyRollbackRequest,
    PolicyVaultError,
)
from cryo_argon_recall.cryo_audit_ledger import CryoAuditLedgerService
from cryo_argon_recall.impurity_permit_gate import (
    ImpurityPermitGateService,
    InspectionCertificate,
    PolicyLimits,
    TankComplianceInput,
)
from cryo_argon_recall.permit_wal_db import PermitWalDb, StalePolicyVersionError
from cryo_argon_recall.vapor_ips_ranker import RankCandidateInput, VaporIpsRankerService


class TestArgonPolicyVault(unittest.TestCase):
    def test_stale_version_rejected_and_cache_invalidated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = PermitWalDb(Path(tmp_dir) / "vault.sqlite")
            try:
                vault = ArgonPolicyVaultService(db)
                init_snap = vault.get_active_policy()

                gate = ImpurityPermitGateService(active_config_hash=init_snap.config_hash)
                ranker = VaporIpsRankerService(active_config_hash=init_snap.config_hash)
                ledger = CryoAuditLedgerService(db=db, active_config_hash=init_snap.config_hash)

                vault.register_subscriber("impurity_permit_gate", gate)
                vault.register_subscriber("vapor_ips_ranker", ranker)
                vault.register_subscriber("cryo_audit_ledger", ledger)

                # Populate caches in all three downstream modules
                tank = TankComplianceInput(
                    "T1", 0.5, 1.0, 0.4, 1.6, 0.1,
                    (InspectionCertificate("C1", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),),
                )
                limits = PolicyLimits(
                    init_snap.config_hash, init_snap.max_o2_ppm, init_snap.max_n2_ppm,
                    init_snap.max_h2o_ppm, init_snap.max_jacket_vacuum_pa,
                    init_snap.min_pressure_mpa, init_snap.max_pressure_mpa,
                )
                gate.evaluate_tank(tank, limits, "2026-12-06T08:00:00Z")
                ranker.rerank([RankCandidateInput("T1", 1.0, 0.8, 0.5, 1, 1.0)], config_hash=init_snap.config_hash)
                ledger.list_entries()

                self.assertEqual(gate.cache_size(), 1)
                self.assertEqual(ranker.cache_size(), 1)
                self.assertEqual(ledger.cache_size(), 1)

                # Publish v2
                pub = vault.publish(
                    PolicyPublishRequest(
                        expected_version=1,
                        version_label="v2-strict-o2",
                        max_o2_ppm=0.35,
                        updated_by="safety-lead",
                    )
                )
                self.assertEqual(pub.snapshot.version_seq, 2)
                self.assertNotEqual(pub.snapshot.config_hash, init_snap.config_hash)
                self.assertEqual(gate.cache_size(), 0)
                self.assertEqual(ranker.cache_size(), 0)
                self.assertEqual(ledger.cache_size(), 0)
                self.assertEqual(gate.active_config_hash, pub.snapshot.config_hash)
                self.assertEqual(ranker.active_config_hash, pub.snapshot.config_hash)
                self.assertEqual(ledger.active_config_hash, pub.snapshot.config_hash)

                # Stale publish using expected_version=1 must fail with STALE_VERSION_CONFLICT
                with self.assertRaises(StalePolicyVersionError) as ctx:
                    vault.publish(PolicyPublishRequest(expected_version=1, max_o2_ppm=0.9))
                self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")
                self.assertEqual(vault.get_active_policy().version_seq, 2)
            finally:
                db.close()

    def test_rollback_creates_monotonic_version_and_rotates_hash(self) -> None:
        db = PermitWalDb(":memory:")
        try:
            vault = ArgonPolicyVaultService(db)
            v1 = vault.get_active_policy()
            v2 = vault.publish(PolicyPublishRequest(expected_version=1, max_n2_ppm=1.1)).snapshot
            self.assertEqual(v2.version_seq, 2)

            rb = vault.rollback(PolicyRollbackRequest(expected_version=2, target_version=1, updated_by="lead"))
            self.assertEqual(rb.action, "ROLLBACK")
            self.assertEqual(rb.snapshot.version_seq, 3)
            self.assertAlmostEqual(rb.snapshot.max_n2_ppm, v1.max_n2_ppm, places=6)
            self.assertNotEqual(rb.snapshot.config_hash, v2.config_hash)
        finally:
            db.close()

    def test_unwritable_blocker_file_falls_back_to_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocker = Path(tmp_dir) / "blocker_file"
            blocker.write_text("cannot-be-a-directory", encoding="utf-8")
            nested_db = blocker / "nested.sqlite"

            db = PermitWalDb(nested_db)
            try:
                self.assertEqual(db.storage_mode, "memory_fallback")
                self.assertIsNotNone(db.degraded_reason)
                self.assertIn("STORAGE_MEMORY_FALLBACK", db.degraded_reason or "")
                vault = ArgonPolicyVaultService(db)
                pub = vault.publish(PolicyPublishRequest(expected_version=1, max_o2_ppm=0.6))
                self.assertEqual(pub.storage_mode, "memory_fallback")
                self.assertEqual(pub.snapshot.version_seq, 2)
            finally:
                db.close()

    def test_invalid_policy_thresholds_rejected(self) -> None:
        db = PermitWalDb(":memory:")
        try:
            vault = ArgonPolicyVaultService(db)
            with self.assertRaises(PolicyVaultError):
                vault.publish(PolicyPublishRequest(expected_version=1, max_o2_ppm=-0.1))
            with self.assertRaises(PolicyVaultError):
                vault.publish(
                    PolicyPublishRequest(expected_version=1, min_pressure_mpa=2.5, max_pressure_mpa=1.2)
                )
        finally:
            db.close()

    def test_rollback_missing_target_version_raises(self) -> None:
        db = PermitWalDb(":memory:")
        try:
            vault = ArgonPolicyVaultService(db)
            with self.assertRaises(PolicyVaultError) as ctx:
                vault.rollback(PolicyRollbackRequest(expected_version=1, target_version=999))
            self.assertEqual(ctx.exception.code, "TARGET_VERSION_NOT_FOUND")
        finally:
            db.close()

    def test_reopen_wal_persists_revisions_across_connections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = Path(tmp_dir) / "persist.sqlite"
            db1 = PermitWalDb(db_file)
            vault1 = ArgonPolicyVaultService(db1)
            vault1.publish(PolicyPublishRequest(expected_version=1, max_h2o_ppm=0.65))
            db1.close()

            db2 = PermitWalDb(db_file)
            try:
                vault2 = ArgonPolicyVaultService(db2)
                active = vault2.get_active_policy()
                self.assertEqual(active.version_seq, 2)
                self.assertAlmostEqual(active.max_h2o_ppm, 0.65, places=6)
                self.assertEqual(len(vault2.list_revisions()), 2)
            finally:
                db2.close()


if __name__ == "__main__":
    unittest.main()
