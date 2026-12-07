"""Convenience top-level facade for back-filled repeal orders (废止单).

The canonical implementation lives in :mod:`bridge_inspect_rag.bridge_doc_ledger`;
this module re-exports the public contract and transaction helpers for callers that
import the feature by its domain name.
"""

from __future__ import annotations

from bridge_inspect_rag.bridge_doc_ledger.repeal_contracts import (
    PRIORITY_CRITICAL,
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    REPEAL_STATUS_APPLIED,
    REPEAL_STATUS_WITHDRAWN,
    REVIEW_REASON_BACKDATED_BEFORE_ISSUANCE,
    REVIEW_REASON_BASIS_ABOLISHED_AFTER_ISSUANCE,
    REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE,
    REVIEW_REASON_CITED_CLAUSE_MISSING,
    CitationReview,
    RepealMutationReceipt,
    RepealOrder,
    ReviewQueueReport,
    ReviewWorkOrderItem,
)
from bridge_inspect_rag.bridge_doc_ledger.repeal_wal import (
    EVENT_RECORD_REPEAL_ORDER,
    EVENT_WITHDRAW_REPEAL_ORDER,
    coerce_repeal_order,
    get_repeal_order,
    list_repeal_orders,
    record_repeal_order_commit,
    withdraw_repeal_order_commit,
)

__all__ = [
    "RepealOrder",
    "RepealMutationReceipt",
    "CitationReview",
    "ReviewWorkOrderItem",
    "ReviewQueueReport",
    "REPEAL_STATUS_APPLIED",
    "REPEAL_STATUS_WITHDRAWN",
    "REVIEW_REASON_BACKDATED_BEFORE_ISSUANCE",
    "REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE",
    "REVIEW_REASON_BASIS_ABOLISHED_AFTER_ISSUANCE",
    "REVIEW_REASON_CITED_CLAUSE_MISSING",
    "PRIORITY_CRITICAL",
    "PRIORITY_HIGH",
    "PRIORITY_NORMAL",
    "EVENT_RECORD_REPEAL_ORDER",
    "EVENT_WITHDRAW_REPEAL_ORDER",
    "coerce_repeal_order",
    "record_repeal_order_commit",
    "withdraw_repeal_order_commit",
    "list_repeal_orders",
    "get_repeal_order",
]
