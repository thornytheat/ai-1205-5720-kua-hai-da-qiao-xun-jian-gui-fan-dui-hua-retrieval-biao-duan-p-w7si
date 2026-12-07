"""Facade module for the repeal-order (废止单) feature inside M6.

The implementation is split into :mod:`repeal_contracts` (dataclasses),
:mod:`repeal_wal` (SQLite transactions and idempotency) and
:mod:`review_queue` (adjudication and evidence reproduction).  This module
re-exports the public surface under the domain's natural file name.
"""

from __future__ import annotations

from .repeal_contracts import (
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
from .repeal_wal import (
    EVENT_RECORD_REPEAL_ORDER,
    EVENT_WITHDRAW_REPEAL_ORDER,
    coerce_repeal_order,
    get_repeal_order,
    list_repeal_orders,
    record_repeal_order_commit,
    withdraw_repeal_order_commit,
)
from .review_queue import (
    adjudicate_review_queue,
    reproduce_receipt_judgment,
    verify_receipt_evidence,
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
    "adjudicate_review_queue",
    "verify_receipt_evidence",
    "reproduce_receipt_judgment",
]
