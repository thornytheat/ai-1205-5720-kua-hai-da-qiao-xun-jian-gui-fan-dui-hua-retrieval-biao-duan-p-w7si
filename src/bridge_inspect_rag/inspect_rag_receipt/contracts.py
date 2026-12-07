"""Data contracts for tamper-evident inspection RAG receipts and ledger audit records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerAuditRecord:
    """Audit event emitted whenever manual epochs or section ACL policies change."""

    event_id: str
    event_type: str
    domain_key: str
    old_version: int
    new_version: int
    epoch_hash: str
    invalidated_modules: list[str] = field(default_factory=list)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "domain_key": self.domain_key,
            "old_version": self.old_version,
            "new_version": self.new_version,
            "epoch_hash": self.epoch_hash,
            "invalidated_modules": list(self.invalidated_modules),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PipelineAuditReceipt:
    """Complete end-to-end audit receipt bound to ACL, manual epoch, and span citations."""

    receipt_id: str
    trace_id: str
    created_at: str
    engineer_id: str
    as_of_iso: str
    manual_epoch_hash: str
    acl_epoch_hash: str
    index_epoch_key: str
    verdict: str
    reason_code: str
    receipt_digest: str
    acl_summary: dict[str, Any] = field(default_factory=dict)
    epoch_summary: dict[str, Any] = field(default_factory=dict)
    retrieval_summary: dict[str, Any] = field(default_factory=dict)
    work_order: dict[str, Any] = field(default_factory=dict)
    manual_epoch_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "trace_id": self.trace_id,
            "created_at": self.created_at,
            "engineer_id": self.engineer_id,
            "as_of_iso": self.as_of_iso,
            "manual_epoch_hash": self.manual_epoch_hash,
            "acl_epoch_hash": self.acl_epoch_hash,
            "index_epoch_key": self.index_epoch_key,
            "verdict": self.verdict,
            "reason_code": self.reason_code,
            "receipt_digest": self.receipt_digest,
            "acl_summary": dict(self.acl_summary),
            "epoch_summary": dict(self.epoch_summary),
            "retrieval_summary": dict(self.retrieval_summary),
            "work_order": dict(self.work_order),
            "manual_epoch_version": self.manual_epoch_version,
        }


@dataclass(frozen=True)
class ReceiptReconcileReport:
    """Integrity and safety verification across persisted inspection receipts."""

    total_receipts: int
    issued_count: int
    rejected_count: int
    digest_valid_count: int
    digest_tampered_ids: list[str] = field(default_factory=list)
    abolished_citation_leaks: list[str] = field(default_factory=list)
    recent_ledger_events: int = 0
    review_queue: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_receipts": self.total_receipts,
            "issued_count": self.issued_count,
            "rejected_count": self.rejected_count,
            "digest_valid_count": self.digest_valid_count,
            "digest_tampered_ids": list(self.digest_tampered_ids),
            "abolished_citation_leaks": list(self.abolished_citation_leaks),
            "recent_ledger_events": self.recent_ledger_events,
            "review_queue": dict(self.review_queue),
        }
