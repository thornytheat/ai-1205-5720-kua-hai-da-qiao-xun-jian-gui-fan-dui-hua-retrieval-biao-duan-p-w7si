"""Contracts for back-filled repeal orders (废止单) and prior-work-order review adjudication.

A repeal order is an auditable ledger document that records a regulation abolition,
including a back-dated invalidation instant (`invalidated_at`, the half-open end of
the targeted clause interval).  Repeal orders are idempotent by ``order_id`` and can
be withdrawn; the review queue is always *derived* from the currently effective
regulation set plus the immutable inspection receipts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Review reason codes (stable strings consumed by HTTP/CLI/analytics).
REVIEW_REASON_BACKDATED_BEFORE_ISSUANCE = "REPEAL_BACKDATED_BEFORE_ISSUANCE"
REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE = "BASIS_NOT_EFFECTIVE_AT_ISSUANCE"
REVIEW_REASON_CITED_CLAUSE_MISSING = "CITED_CLAUSE_MISSING_FROM_LEDGER"
REVIEW_REASON_BASIS_ABOLISHED_AFTER_ISSUANCE = "BASIS_ABOLISHED_AFTER_ISSUANCE"

PRIORITY_CRITICAL = "CRITICAL"
PRIORITY_HIGH = "HIGH"
PRIORITY_NORMAL = "NORMAL"

REPEAL_STATUS_APPLIED = "APPLIED"
REPEAL_STATUS_WITHDRAWN = "WITHDRAWN"


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class RepealOrder:
    """A single 废止单 (repeal/abolition order) supplementing the manual ledger."""

    order_id: str
    clause_ids: list[str]
    invalidated_at: str
    recorded_at: str = field(default_factory=_utc_now_iso)
    actor: str = "safety_director"
    reason: str = "backfilled_repeal_order"
    status: str = REPEAL_STATUS_APPLIED
    idempotency_key: str = ""
    order_kind: str = "REPEAL_ORDER"
    document_version: int = 1
    family_ids: list[str] = field(default_factory=list)
    content_hash: str = ""
    prior_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    applied_epoch_version: int = 0
    withdrawn_epoch_version: int = 0
    withdrawn_at: str | None = None
    withdraw_actor: str = ""
    withdraw_reason: str = ""

    def effect_fingerprint(self) -> dict[str, Any]:
        """Content that defines the order's ledger effect (used for retry mismatch checks)."""
        return {
            "order_id": self.order_id,
            "clause_ids": sorted(str(c) for c in self.clause_ids),
            "family_ids": sorted(str(f) for f in self.family_ids),
            "invalidated_at": self.invalidated_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "order_kind": self.order_kind,
            "document_version": self.document_version,
            "clause_ids": list(self.clause_ids),
            "family_ids": list(self.family_ids),
            "invalidated_at": self.invalidated_at,
            "recorded_at": self.recorded_at,
            "actor": self.actor,
            "reason": self.reason,
            "status": self.status,
            "idempotency_key": self.idempotency_key or self.order_id,
            "content_hash": self.content_hash,
            "prior_states": {k: dict(v) for k, v in self.prior_states.items()},
            "applied_epoch_version": self.applied_epoch_version,
            "withdrawn_epoch_version": self.withdrawn_epoch_version,
            "withdrawn_at": self.withdrawn_at,
            "withdraw_actor": self.withdraw_actor,
            "withdraw_reason": self.withdraw_reason,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RepealOrder":
        return cls(
            order_id=str(raw["order_id"]),
            clause_ids=[str(c) for c in raw.get("clause_ids", [])],
            invalidated_at=str(raw["invalidated_at"]),
            recorded_at=str(raw.get("recorded_at", _utc_now_iso())),
            actor=str(raw.get("actor", "safety_director")),
            reason=str(raw.get("reason", "backfilled_repeal_order")),
            status=str(raw.get("status", REPEAL_STATUS_APPLIED)).upper(),
            idempotency_key=str(raw.get("idempotency_key", "")),
            order_kind=str(raw.get("order_kind", "REPEAL_ORDER")),
            document_version=int(raw.get("document_version", 1)),
            family_ids=[str(f) for f in raw.get("family_ids", [])],
            content_hash=str(raw.get("content_hash", "")),
            prior_states={str(k): dict(v) for k, v in (raw.get("prior_states") or {}).items()},
            applied_epoch_version=int(raw.get("applied_epoch_version", 0) or 0),
            withdrawn_epoch_version=int(raw.get("withdrawn_epoch_version", 0) or 0),
            withdrawn_at=raw.get("withdrawn_at"),
            withdraw_actor=str(raw.get("withdraw_actor", "")),
            withdraw_reason=str(raw.get("withdraw_reason", "")),
        )


@dataclass(frozen=True)
class RepealMutationReceipt:
    """Result of recording or withdrawing a repeal order (also works as a ledger receipt)."""

    event_type: str
    domain_key: str
    previous_version: int
    new_version: int
    epoch_hash: str
    order_id: str
    order_status: str
    idempotent_replay: bool = False
    affected_ids: list[str] = field(default_factory=list)
    invalidated_caches: dict[str, int] = field(default_factory=dict)
    audit_event_id: str = ""
    repeal_order: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "domain_key": self.domain_key,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "epoch_hash": self.epoch_hash,
            "order_id": self.order_id,
            "order_status": self.order_status,
            "idempotent_replay": self.idempotent_replay,
            "already_applied": self.idempotent_replay,
            "affected_ids": list(self.affected_ids),
            "invalidated_caches": dict(self.invalidated_caches),
            "audit_event_id": self.audit_event_id,
            "repeal_order": dict(self.repeal_order),
        }


@dataclass(frozen=True)
class CitationReview:
    """Adjudication of a single citation inside a past work order."""

    clause_id: str
    manual_version: int
    issued_at_iso: str
    relation: str
    needs_review: bool
    review_reason_code: str = ""
    priority: str = PRIORITY_NORMAL
    active_repeal_order_ids: list[str] = field(default_factory=list)
    invalidated_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    current_status: str = ""
    backdated_before_issuance: bool = False
    evidence_consistent: bool = False
    epoch_version_match: bool = False
    offset_match: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "manual_version": self.manual_version,
            "issued_at_iso": self.issued_at_iso,
            "relation": self.relation,
            "needs_review": self.needs_review,
            "review_reason_code": self.review_reason_code,
            "priority": self.priority,
            "active_repeal_order_ids": list(self.active_repeal_order_ids),
            "invalidated_at": self.invalidated_at,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "current_status": self.current_status,
            "backdated_before_issuance": self.backdated_before_issuance,
            "evidence_consistent": self.evidence_consistent,
            "epoch_version_match": self.epoch_version_match,
            "offset_match": self.offset_match,
        }


@dataclass(frozen=True)
class ReviewWorkOrderItem:
    """One past disposition (issued work order) adjudicated as needing re-review."""

    work_order_id: str
    receipt_id: str
    trace_id: str
    engineer_id: str
    issued_at: str
    recorded_at: str
    verdict: str
    severity: str
    reason_code: str
    cited_clause_ids: list[str]
    review_reason_codes: list[str]
    priority: str
    needs_review: bool
    citation_reviews: list[dict[str, Any]] = field(default_factory=list)
    reproduction: dict[str, Any] = field(default_factory=dict)
    receipt_ref: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_order_id": self.work_order_id,
            "receipt_id": self.receipt_id,
            "trace_id": self.trace_id,
            "engineer_id": self.engineer_id,
            "issued_at": self.issued_at,
            "recorded_at": self.recorded_at,
            "verdict": self.verdict,
            "severity": self.severity,
            "reason_code": self.reason_code,
            "cited_clause_ids": list(self.cited_clause_ids),
            "review_reason_codes": list(self.review_reason_codes),
            "priority": self.priority,
            "needs_review": self.needs_review,
            "citation_reviews": [dict(c) for c in self.citation_reviews],
            "reproduction": dict(self.reproduction),
            "receipt_ref": dict(self.receipt_ref),
        }


@dataclass(frozen=True)
class ReviewQueueReport:
    """Deterministic adjudication output: which historical work orders need re-review."""

    generated_at: str
    manual_epoch_version: int
    manual_epoch_hash: str
    total_receipts: int
    total_issued_work_orders: int
    active_repeal_orders: int
    withdrawn_repeal_orders: int
    review_required_count: int
    critical_count: int
    high_count: int
    normal_count: int
    items: list[ReviewWorkOrderItem] = field(default_factory=list)
    adjudication_rule: str = (
        "Flag an ISSUED work order when any grounded citation's clause interval "
        "[effective_from, effective_to) does not cover the receipt's judgment timestamp "
        "(receipt.as_of_iso) under the currently effective ledger after active repeal orders."
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "manual_epoch_version": self.manual_epoch_version,
            "manual_epoch_hash": self.manual_epoch_hash,
            "total_receipts": self.total_receipts,
            "total_issued_work_orders": self.total_issued_work_orders,
            "active_repeal_orders": self.active_repeal_orders,
            "withdrawn_repeal_orders": self.withdrawn_repeal_orders,
            "review_required_count": self.review_required_count,
            "critical_count": self.critical_count,
            "high_count": self.high_count,
            "normal_count": self.normal_count,
            "adjudication_rule": self.adjudication_rule,
            "items": [item.to_dict() for item in self.items],
            # Convenience aliases for callers expecting a queue/list payload.
            "review_queue": [item.to_dict() for item in self.items],
            "review_items": [item.to_dict() for item in self.items],
            "work_orders": [item.to_dict() for item in self.items],
        }
