"""Unit tests for M7 inspect_rag_receipt."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bridge_inspect_rag.bridge_section_acl.contracts import AclEvaluationDecision
from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery
from bridge_inspect_rag.core import BridgeSQLiteStore, ReasonCode
from bridge_inspect_rag.defect_cite_verifier.contracts import DispositionWorkOrder, GroundedCitation
from bridge_inspect_rag.inspect_rag_receipt import InspectRagReceiptService
from bridge_inspect_rag.manual_epoch_pruner.contracts import EpochPruneReport, PrunedClauseOutcome
from bridge_inspect_rag.span_hybrid_retriever.contracts import RetrievalCalibrationReport


class TestInspectRagReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = BridgeSQLiteStore(Path(self.tmp_dir.name) / "receipt_test.sqlite3")
        self.service = InspectRagReceiptService(self.store)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _record_sample(self, trace_id: str, cite_clause_id: str = "MC-V2", pruned_ids: list[str] | None = None):
        pruned = [
            PrunedClauseOutcome(cid, "FAM-1", "PRUNED", ReasonCode.CLAUSE_ABOLISHED.value)
            for cid in (pruned_ids or ["MC-V1"])
        ]
        q = ResolvedStayQuery(raw_latest_text="北塔斜拉索", normalized_text="北塔斜拉索")
        acl = AclEvaluationDecision("ENG-1", "senior_inspector", "acl-ep", ["SEC-NORTH-TOWER"], ["LOT-A1"])
        ep = EpochPruneReport("2026-07-01T00:00:00Z", 1782864000.0, "man-ep", [], pruned, [], 1, len(pruned))
        ret = RetrievalCalibrationReport("idx-ep", 1, 0, len(pruned), -2.0, 0.85, 0.65, 0.5, False, "OK", [])
        wo = DispositionWorkOrder(
            work_order_id="WO-TEST01",
            verdict="ISSUED",
            severity="SCHEDULED_REPAIR",
            reason_code=ReasonCode.OK.value,
            grounded_citations=[
                GroundedCitation(
                    clause_id=cite_clause_id,
                    manual_version=2,
                    section_code="SEC-NORTH-TOWER",
                    contract_lot="LOT-A1",
                    clause_span_start=0,
                    clause_span_end=4,
                    clause_excerpt="北塔斜拉",
                    query_raw_slice="北塔",
                    calibrated_prob=0.85,
                )
            ],
            span_coverage_ratio=1.0,
        )
        export_file = Path(self.tmp_dir.name) / f"{trace_id}.json"
        return self.service.record_pipeline_receipt(trace_id, q, acl, ep, ret, wo, export_path=export_file), export_file

    def test_records_and_exports_atomic_json_receipt(self) -> None:
        receipt, out_file = self._record_sample("TRC-001")
        self.assertTrue(out_file.is_file())
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["receipt_id"], receipt.receipt_id)
        self.assertEqual(parsed["receipt_digest"], receipt.receipt_digest)

    def test_reconcile_confirms_zero_abolished_citation_leaks(self) -> None:
        self._record_sample("TRC-002", cite_clause_id="MC-V2", pruned_ids=["MC-V1"])
        rec = self.service.reconcile_receipts()
        self.assertEqual(rec.total_receipts, 1)
        self.assertEqual(rec.issued_count, 1)
        self.assertEqual(rec.digest_valid_count, 1)
        self.assertEqual(rec.abolished_citation_leaks, [])

    def test_reconcile_flags_abolished_citation_leak_if_injected(self) -> None:
        receipt, _ = self._record_sample("TRC-LEAK", cite_clause_id="MC-V1", pruned_ids=["MC-V1"])
        rec = self.service.reconcile_receipts()
        self.assertIn(f"{receipt.receipt_id}:MC-V1", rec.abolished_citation_leaks)

    def test_ledger_audit_events_recorded_in_order(self) -> None:
        r1 = self.service.record_ledger_audit("PUBLISH", "manual_epoch", 0, 1, "h1", ["manual_epoch_pruner"])
        r2 = self.service.record_ledger_audit("ACL", "acl_epoch", 0, 1, "h2", ["bridge_section_acl"])
        logs = self.service.list_ledger_audits()
        self.assertEqual([r.event_id for r in logs], [r1.event_id, r2.event_id])

    def test_list_recent_receipts_respects_limit(self) -> None:
        for i in range(4):
            self._record_sample(f"TRC-LIM-{i}")
        recent = self.service.list_recent_receipts(limit=2)
        self.assertEqual(len(recent), 2)

    def test_reconcile_handles_empty_store_cleanly(self) -> None:
        rec = self.service.reconcile_receipts()
        self.assertEqual(rec.total_receipts, 0)
        self.assertEqual(rec.digest_tampered_ids, [])


if __name__ == "__main__":
    unittest.main()
