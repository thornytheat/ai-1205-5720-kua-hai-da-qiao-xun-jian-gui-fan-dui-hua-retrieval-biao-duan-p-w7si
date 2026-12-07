"""Convenience top-level facade for prior-work-order review adjudication.

Canonical implementation: :mod:`bridge_inspect_rag.bridge_doc_ledger.review_queue`.
"""

from __future__ import annotations

from bridge_inspect_rag.bridge_doc_ledger.repeal_contracts import (
    ReviewQueueReport,
    ReviewWorkOrderItem,
    CitationReview,
)
from bridge_inspect_rag.bridge_doc_ledger.review_queue import (
    adjudicate_review_queue,
    reproduce_receipt_judgment,
    verify_receipt_evidence,
)

__all__ = [
    "ReviewQueueReport",
    "ReviewWorkOrderItem",
    "CitationReview",
    "adjudicate_review_queue",
    "verify_receipt_evidence",
    "reproduce_receipt_judgment",
]
