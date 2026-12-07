"""Service facade for inspection RAG receipt persistence and reconciliation."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from bridge_inspect_rag.bridge_section_acl.contracts import AclEvaluationDecision
from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery
from bridge_inspect_rag.core import BridgeSQLiteStore, compute_config_hash
from bridge_inspect_rag.defect_cite_verifier.contracts import DispositionWorkOrder
from bridge_inspect_rag.manual_epoch_pruner.contracts import EpochPruneReport
from bridge_inspect_rag.span_hybrid_retriever.contracts import RetrievalCalibrationReport

from .contracts import LedgerAuditRecord, PipelineAuditReceipt, ReceiptReconcileReport
from .rag_receipt import (
    build_pipeline_receipt,
    export_receipt_snapshot,
    reconcile_stored_receipts,
)


class InspectRagReceiptService:
    """Persists query disposition receipts, ledger audit trails, and integrity checks."""

    def __init__(self, store: BridgeSQLiteStore) -> None:
        self.store = store
        self._ledger_audit_log: list[LedgerAuditRecord] = []
        # Optional hook wired by the pipeline/M6 facade so reconciliation can embed the
        # derived repeal-driven review queue without M7 importing the M6 subpackage.
        self.review_queue_provider: Callable[[], dict[str, Any]] | None = None

    def record_pipeline_receipt(
        self,
        trace_id: str,
        resolved_query: ResolvedStayQuery,
        acl_decision: AclEvaluationDecision,
        epoch_report: EpochPruneReport,
        retrieval_report: RetrievalCalibrationReport,
        work_order: DispositionWorkOrder,
        export_path: str | Path | None = None,
    ) -> PipelineAuditReceipt:
        """Build and persist an audit receipt into SQLite WAL store (and optional JSON file)."""
        receipt = build_pipeline_receipt(
            trace_id=trace_id,
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            epoch_report=epoch_report,
            retrieval_report=retrieval_report,
            work_order=work_order,
        )
        payload = receipt.to_dict()
        payload["_body_digest"] = receipt.receipt_digest
        combined_epoch = compute_config_hash(
            {
                "manual_epoch_hash": receipt.manual_epoch_hash,
                "acl_epoch_hash": receipt.acl_epoch_hash,
                "index_epoch_key": receipt.index_epoch_key,
            }
        )
        self.store.save_receipt(
            receipt_id=receipt.receipt_id,
            trace_id=receipt.trace_id,
            verdict=receipt.verdict,
            epoch_hash=combined_epoch,
            payload=payload,
        )
        if export_path is not None:
            export_receipt_snapshot(receipt, export_path)
        return receipt

    def record_ledger_audit(
        self,
        event_type: str,
        domain_key: str,
        old_version: int,
        new_version: int,
        epoch_hash: str,
        invalidated_modules: list[str],
    ) -> LedgerAuditRecord:
        """Record an in-memory and structured audit trail entry for cache invalidation."""
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        event_id = "EVT-" + compute_config_hash(
            {
                "event_type": event_type,
                "domain_key": domain_key,
                "new_version": new_version,
                "epoch_hash": epoch_hash,
            }
        )[:10].upper()
        record = LedgerAuditRecord(
            event_id=event_id,
            event_type=event_type,
            domain_key=domain_key,
            old_version=old_version,
            new_version=new_version,
            epoch_hash=epoch_hash,
            invalidated_modules=list(invalidated_modules),
            created_at=created_at,
        )
        self._ledger_audit_log.append(record)
        return record

    def list_ledger_audits(self) -> list[LedgerAuditRecord]:
        return list(self._ledger_audit_log)

    def reconcile_receipts(self, limit: int = 100) -> ReceiptReconcileReport:
        """Verify stored receipt integrity and confirm zero abolished clause leaks."""
        review_queue: dict[str, Any] | None = None
        if self.review_queue_provider is not None:
            try:
                review_queue = self.review_queue_provider()
            except Exception:
                review_queue = None
        if review_queue is None:
            # Standalone usage (receipt service wired without the full pipeline): derive
            # the repeal-driven review queue directly from the shared SQLite store via a
            # lazy import to keep the M7 -> M6 package DAG acyclic at import time.
            try:
                from bridge_inspect_rag.bridge_doc_ledger.review_queue import adjudicate_review_queue

                review_queue = adjudicate_review_queue(self.store, limit=limit).to_dict()
            except Exception:
                review_queue = {}
        return reconcile_stored_receipts(self.store, limit=limit, review_queue=review_queue)

    def list_recent_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.list_receipts(limit=limit)
