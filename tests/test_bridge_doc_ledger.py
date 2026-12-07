"""Unit tests for M6 bridge_doc_ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bridge_inspect_rag.bridge_doc_ledger import BridgeDocLedgerService
from bridge_inspect_rag.bridge_section_acl import AclRule, BridgeSectionAclService, EngineerIdentity
from bridge_inspect_rag.cable_stay_resolver import CableStayResolverService
from bridge_inspect_rag.core import BridgeSQLiteStore, EpochConflictError, StaleVersionError
from bridge_inspect_rag.inspect_rag_receipt import InspectRagReceiptService
from bridge_inspect_rag.manual_epoch_pruner import ManualClauseRecord, ManualEpochPrunerService
from bridge_inspect_rag.span_hybrid_retriever import SpanHybridRetrieverService


class TestBridgeDocLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "ledger_test.sqlite3"
        self.store = BridgeSQLiteStore(self.db_path)
        self.acl = BridgeSectionAclService()
        self.pruner = ManualEpochPrunerService()
        self.retriever = SpanHybridRetrieverService()
        self.receipts = InspectRagReceiptService(self.store)
        self.ledger = BridgeDocLedgerService(
            store=self.store,
            acl_service=self.acl,
            pruner_service=self.pruner,
            retriever_service=self.retriever,
            receipt_service=self.receipts,
        )
        self.base_clause = ManualClauseRecord(
            clause_id="MC-L-1",
            family_id="FAM-L",
            manual_version=1,
            title="斜拉索索力巡检",
            text="北塔斜拉段斜拉索索力偏差达10%应安排计划维修。",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2026-01-01T00:00:00Z",
            status="ACTIVE",
            component_type="stay_cable",
        )
        self.base_rule = AclRule(
            rule_id="ACL-L-1",
            role="senior_inspector",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effect="ALLOW",
            priority_tier=40,
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_optimistic_lock_rejects_stale_manual_publish(self) -> None:
        # stale expected_version=0 rejected after version advances to 1
        mut1 = self.ledger.publish_manual_clauses(0, [self.base_clause], actor="ed1")
        self.assertEqual(mut1.new_version, 1)
        updated = ManualClauseRecord(
            clause_id="MC-L-2",
            family_id="FAM-L",
            manual_version=2,
            title="斜拉索新版",
            text="北塔斜拉段斜拉索索力偏差达8%预警。",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2026-06-01T00:00:00Z",
            status="ACTIVE",
        )
        with self.assertRaises(StaleVersionError) as ctx:
            self.ledger.publish_manual_clauses(0, [updated], actor="stale_client")
        self.assertEqual(ctx.exception.expected, 0)
        self.assertEqual(ctx.exception.actual, 1)

    def test_optimistic_lock_rejects_stale_acl_update(self) -> None:
        mut1 = self.ledger.update_acl_rules(0, [self.base_rule], actor="admin1")
        self.assertEqual(mut1.new_version, 1)
        with self.assertRaises(StaleVersionError):
            self.ledger.update_acl_rules(0, [self.base_rule], actor="stale_admin")

    def test_revoke_clause_persists_abolished_state_and_rejects_stale_revoke(self) -> None:
        self.ledger.publish_manual_clauses(0, [self.base_clause], actor="ed1")
        mut = self.ledger.revoke_manual_clause(1, "MC-L-1", "2026-05-01T00:00:00Z", actor="director")
        self.assertEqual(mut.new_version, 2)
        clauses = self.store.list_manual_clauses()
        self.assertEqual(clauses[0]["status"], "ABOLISHED")
        with self.assertRaises(StaleVersionError):
            self.ledger.revoke_manual_clause(1, "MC-L-1", "2026-05-02T00:00:00Z", actor="stale")

    def test_invalid_half_open_interval_rejected_before_commit(self) -> None:
        bad_clause = ManualClauseRecord(
            clause_id="MC-BAD-INT",
            family_id="FAM-BAD",
            manual_version=1,
            title="Bad",
            text="无效时间区间",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-05-01T00:00:00Z",
            status="ACTIVE",
        )
        with self.assertRaises(EpochConflictError):
            self.ledger.publish_manual_clauses(0, [bad_clause])
        self.assertEqual(self.ledger.snapshot_state().manual_version, 0)

    def test_publish_and_acl_update_propagate_cache_invalidation(self) -> None:
        # downstream ACL, pruner, and retriever caches must invalidate upon ledger commits
        self.ledger.bootstrap_from_data([self.base_clause], [self.base_rule])
        snap = self.ledger.snapshot_state()
        eng = EngineerIdentity("ENG-1", "senior_inspector", ["SEC-NORTH-TOWER"], ["LOT-A1"])
        resolver = CableStayResolverService()
        q = resolver.resolve_dialogue(["北塔斜拉索索力偏差"])

        acl_dec = self.acl.evaluate_access(
            eng, self.store.list_acl_rules(), [("SEC-NORTH-TOWER", "LOT-A1")], snap.acl_epoch_hash
        )
        ep_rep = self.pruner.prune_for_timestamp(
            self.store.list_manual_clauses(), "2026-07-01T00:00:00Z", snap.manual_epoch_hash
        )
        self.retriever.retrieve(q, acl_dec, ep_rep)
        self.assertGreater(self.acl.cache_stats()["cached_decisions"], 0)
        self.assertGreater(self.pruner.cache_stats()["cached_prune_reports"], 0)
        self.assertGreater(self.retriever.cache_stats()["cached_indices"], 0)

        mut_acl = self.ledger.update_acl_rules(
            snap.acl_version,
            [AclRule("ACL-DENY-NEW", "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", "DENY", priority_tier=90)],
        )
        self.assertGreater(mut_acl.invalidated_caches["bridge_section_acl"], 0)
        self.assertGreater(mut_acl.invalidated_caches["span_hybrid_retriever"], 0)
        self.assertEqual(self.acl.cache_stats()["cached_decisions"], 0)
        self.assertEqual(self.retriever.cache_stats()["cached_indices"], 0)

        # Re-warm retriever and verify manual revocation invalidates pruner & retriever
        snap2 = self.ledger.snapshot_state()
        acl_dec2 = self.acl.evaluate_access(
            eng, self.store.list_acl_rules(), [("SEC-NORTH-TOWER", "LOT-A1")], snap2.acl_epoch_hash
        )
        self.assertEqual(acl_dec2.allowed_sections, [])
        mut_rev = self.ledger.revoke_manual_clause(snap2.manual_version, "MC-L-1", "2026-06-15T00:00:00Z")
        self.assertGreater(mut_rev.invalidated_caches["manual_epoch_pruner"], 0)
        self.assertEqual(self.pruner.cache_stats()["cached_prune_reports"], 0)
        self.assertGreaterEqual(len(self.receipts.list_ledger_audits()), 2)

    def test_bootstrap_is_idempotent_when_already_seeded(self) -> None:
        s1 = self.ledger.bootstrap_from_data([self.base_clause], [self.base_rule])
        s2 = self.ledger.bootstrap_from_data([self.base_clause], [self.base_rule])
        self.assertEqual(s1.manual_version, 1)
        self.assertEqual(s2.manual_version, 1)
        self.assertEqual(s1.manual_epoch_hash, s2.manual_epoch_hash)


if __name__ == "__main__":
    unittest.main()
