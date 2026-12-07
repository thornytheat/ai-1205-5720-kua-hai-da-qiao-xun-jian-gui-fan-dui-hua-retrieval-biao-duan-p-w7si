"""Adjudicate which historical disposition work orders need re-review after repeal backfill.

The adjudication is a pure, deterministic derivation over:

* persisted inspection receipts (the immutable original issuance records, including the
  judgment timestamp ``as_of_iso`` and grounded citations with clause versions/offsets);
* the current manual clause intervals/statuses, which reflect every *active* repeal order
  (withdrawn orders are restored by :mod:`repeal_wal` and therefore disappear from the rule);
* immutable ``manual_epoch_history`` snapshots used to reproduce the then-judgment and to
  prove that the version recorded on a receipt matches the actual cited evidence.

Decision rule for a cited clause at the work-order judgment time ``T = receipt.as_of_iso``
with the half-open interval ``[effective_from, effective_to)`` currently in the ledger:

* ``T < effective_from`` or ``T >= effective_to``  -> the basis was already lost at issuance;
  when an active repeal's back-dated ``invalidated_at <= T`` this is the
  ``REPEAL_BACKDATED_BEFORE_ISSUANCE`` critical case.  The work order enters the queue.
* interval covers ``T`` but the clause is no longer effective at wall-clock now -> the
  judgment was valid when made (handover-reproducible); such items are only included when
  ``include_subsequent=True`` (ordinary follow-up review), never in the default retroactive
  queue.
"""

from __future__ import annotations

import time
from typing import Any

from bridge_inspect_rag.core import parse_utc_timestamp
from bridge_inspect_rag.manual_epoch_pruner.epoch_pruner import ABOLISHED_STATUSES

from .repeal_contracts import (
    PRIORITY_CRITICAL,
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    REVIEW_REASON_BACKDATED_BEFORE_ISSUANCE,
    REVIEW_REASON_BASIS_ABOLISHED_AFTER_ISSUANCE,
    REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE,
    REVIEW_REASON_CITED_CLAUSE_MISSING,
    CitationReview,
    ReviewQueueReport,
    ReviewWorkOrderItem,
)
from .repeal_wal import list_repeal_orders

_PRIORITY_RANK = {PRIORITY_CRITICAL: 0, PRIORITY_HIGH: 1, PRIORITY_NORMAL: 2}


def _now_utc() -> float:
    return time.time()


def verify_receipt_evidence(store: Any, receipt: dict[str, Any]) -> dict[str, Any]:
    """Verify that the receipt's recorded manual epoch version matches its cited evidence.

    Uses the immutable ``manual_epoch_history`` snapshot pinned by
    ``receipt.manual_epoch_version``; falls back to the current epoch only when the receipt
    records the current version (e.g. in-process tests without history).
    """
    wo = receipt.get("work_order") or {}
    citations = wo.get("grounded_citations") or []
    version = int(receipt.get("manual_epoch_version") or 0)
    recorded_hash = str(receipt.get("manual_epoch_hash") or "")

    history = store.get_manual_epoch_history(version) if version else None
    snapshot_clauses: list[dict[str, Any]] | None = None
    hash_match = False
    snapshot_source = "epoch_history"
    if history is not None:
        snapshot_clauses = list(history["clauses"])
        hash_match = str(history["epoch_hash"]) == recorded_hash
    elif version:
        current = store.get_epoch_state("manual_epoch")
        if current.get("version") == version:
            snapshot_clauses = store.list_manual_clauses()
            hash_match = str(current.get("epoch_hash", "")) == recorded_hash
            snapshot_source = "current_epoch_fallback"
        else:
            snapshot_source = "version_history_missing"
    else:
        snapshot_source = "receipt_without_epoch_version"

    clauses_by_id = {str(c.get("clause_id")): c for c in (snapshot_clauses or [])}
    citation_checks: list[dict[str, Any]] = []
    all_match = True
    for cite in citations:
        cid = str(cite.get("clause_id", ""))
        clause = clauses_by_id.get(cid)
        version_match = (
            clause is not None
            and int(clause.get("manual_version", -1)) == int(cite.get("manual_version", -1))
        )
        offset_match = False
        excerpt_match = False
        if clause is not None:
            text = str(clause.get("text", ""))
            start = int(cite.get("clause_span_start", -1))
            end = int(cite.get("clause_span_end", -1))
            if 0 <= start < end <= len(text):
                matched_slice = text[start:end]
                excerpt = str(cite.get("clause_excerpt", ""))
                # clause_excerpt is an expanded window around the verified span; the exact
                # span slice must be contained in both the clause text and the excerpt.
                offset_match = bool(matched_slice) and matched_slice in excerpt and matched_slice in text
                excerpt_match = bool(excerpt) and excerpt in text
        check = {
            "clause_id": cid,
            "cited_manual_version": int(cite.get("manual_version", -1)),
            "snapshot_manual_version": int(clause["manual_version"]) if clause is not None else None,
            "epoch_version_match": bool(version_match),
            "span_offset_match": bool(offset_match),
            "excerpt_in_clause_text": bool(excerpt_match),
        }
        citation_checks.append(check)
        if not (version_match and offset_match and excerpt_match):
            all_match = False

    evidence_consistent = bool(hash_match and all_match) if citations else bool(hash_match)
    return {
        "manual_epoch_version": version,
        "recorded_epoch_hash": recorded_hash,
        "history_available": history is not None,
        "snapshot_source": snapshot_source,
        "epoch_hash_match": bool(hash_match),
        "citation_checks": citation_checks,
        "evidence_consistent": evidence_consistent,
    }


def reproduce_receipt_judgment(store: Any, receipt: dict[str, Any]) -> dict[str, Any]:
    """Reproduce the then-judgment basis from the pinned epoch snapshot (交班复现).

    Re-runs the half-open effectiveness check for every cited clause at the receipt's
    own judgment timestamp against the ledger generation recorded on the receipt.
    """
    evidence = verify_receipt_evidence(store, receipt)
    as_of_iso = str(receipt.get("as_of_iso") or "")
    as_of_utc = parse_utc_timestamp(as_of_iso) if as_of_iso else None
    version = int(receipt.get("manual_epoch_version") or 0)
    history = store.get_manual_epoch_history(version) if version else None
    snapshot_clauses = history["clauses"] if history is not None else None
    if snapshot_clauses is None and version:
        current = store.get_epoch_state("manual_epoch")
        if current.get("version") == version:
            snapshot_clauses = store.list_manual_clauses()

    clauses_by_id = {str(c.get("clause_id")): c for c in (snapshot_clauses or [])}
    basis_checks: list[dict[str, Any]] = []
    all_was_effective = True
    for cite in (receipt.get("work_order") or {}).get("grounded_citations") or []:
        cid = str(cite.get("clause_id", ""))
        clause = clauses_by_id.get(cid) if clauses_by_id else None
        was_effective = False
        reason = "EPOCH_SNAPSHOT_UNAVAILABLE"
        if clause is not None and as_of_utc is not None:
            status = str(clause.get("status", "ACTIVE")).upper()
            start = parse_utc_timestamp(str(clause["effective_from"]))
            end = parse_utc_timestamp(str(clause["effective_to"])) if clause.get("effective_to") else float("inf")
            if status in ABOLISHED_STATUSES:
                reason = "CLAUSE_ABOLISHED"
            elif as_of_utc < start:
                reason = "CLAUSE_NOT_YET_EFFECTIVE"
            elif as_of_utc >= end:
                reason = "CLAUSE_ABOLISHED"
            else:
                was_effective = True
                reason = "OK"
        basis_checks.append(
            {
                "clause_id": cid,
                "effective_at_issuance_in_recorded_epoch": was_effective,
                "reason_code": reason,
            }
        )
        if not was_effective:
            all_was_effective = False

    return {
        "as_of_iso": as_of_iso,
        "manual_epoch_version": version,
        "evidence": evidence,
        "basis_checks": basis_checks,
        "judgment_reproducible": bool(evidence["evidence_consistent"] and all_was_effective),
        "note": (
            "The receipt preserves the exact cited clause version/offsets and epoch hash; "
            "the recorded epoch snapshot reproduces the basis evaluated at issuance."
        ),
    }


def _adjudicate_citation(
    cite: dict[str, Any],
    receipt: dict[str, Any],
    clauses_by_id: dict[str, dict[str, Any]],
    active_orders: list[Any],
    now_utc: float,
    evidence_by_cid: dict[str, dict[str, Any]],
    include_subsequent: bool,
) -> CitationReview:
    cid = str(cite.get("clause_id", ""))
    issued_at_iso = str(receipt.get("as_of_iso") or "")
    t_issue = parse_utc_timestamp(issued_at_iso) if issued_at_iso else now_utc
    ev = evidence_by_cid.get(cid, {})

    orders_for = [o for o in active_orders if cid in o.clause_ids]
    order_ids = [o.order_id for o in orders_for]
    repeal_dates = [parse_utc_timestamp(o.invalidated_at) for o in orders_for]
    earliest_repeal = min(repeal_dates) if repeal_dates else None
    backdated = earliest_repeal is not None and earliest_repeal <= t_issue

    clause = clauses_by_id.get(cid)
    if clause is None:
        return CitationReview(
            clause_id=cid,
            manual_version=int(cite.get("manual_version", -1) or -1),
            issued_at_iso=issued_at_iso,
            relation="CLAUSE_NOT_FOUND",
            needs_review=True,
            review_reason_code=REVIEW_REASON_CITED_CLAUSE_MISSING,
            priority=PRIORITY_HIGH,
            active_repeal_order_ids=order_ids,
            evidence_consistent=bool(ev.get("epoch_version_match") and ev.get("span_offset_match")),
            epoch_version_match=bool(ev.get("epoch_version_match")),
            offset_match=bool(ev.get("span_offset_match")),
        )

    effective_from = str(clause.get("effective_from", ""))
    effective_to = clause.get("effective_to")
    status = str(clause.get("status", "ACTIVE")).upper()
    start_utc = parse_utc_timestamp(effective_from)
    end_utc = parse_utc_timestamp(str(effective_to)) if effective_to else float("inf")
    covers_issuance = start_utc <= t_issue < end_utc
    currently_effective = status not in ABOLISHED_STATUSES and start_utc <= now_utc < end_utc

    evidence_ok = bool(ev.get("epoch_version_match") and ev.get("span_offset_match") and ev.get("excerpt_in_clause_text"))

    if not covers_issuance:
        if t_issue < start_utc:
            reason = REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE
            priority = PRIORITY_HIGH
            relation = "NOT_YET_EFFECTIVE_AT_ISSUANCE"
        elif backdated:
            reason = REVIEW_REASON_BACKDATED_BEFORE_ISSUANCE
            priority = PRIORITY_CRITICAL
            relation = "BACKDATED_REPEAL_INVALID_BASIS_AT_ISSUANCE"
        else:
            reason = REVIEW_REASON_BASIS_NOT_EFFECTIVE_AT_ISSUANCE
            priority = PRIORITY_HIGH
            relation = "BASIS_INTERVAL_ENDED_BEFORE_ISSUANCE"
        return CitationReview(
            clause_id=cid,
            manual_version=int(cite.get("manual_version", -1) or -1),
            issued_at_iso=issued_at_iso,
            relation=relation,
            needs_review=True,
            review_reason_code=reason,
            priority=priority,
            active_repeal_order_ids=order_ids,
            invalidated_at=str(effective_to) if effective_to is not None else None,
            effective_from=effective_from,
            effective_to=str(effective_to) if effective_to is not None else None,
            current_status=status,
            backdated_before_issuance=bool(backdated),
            evidence_consistent=evidence_ok,
            epoch_version_match=bool(ev.get("epoch_version_match")),
            offset_match=bool(ev.get("span_offset_match")),
        )

    if not currently_effective:
        return CitationReview(
            clause_id=cid,
            manual_version=int(cite.get("manual_version", -1) or -1),
            issued_at_iso=issued_at_iso,
            relation="ABOLISHED_AFTER_ISSUANCE",
            needs_review=bool(include_subsequent),
            review_reason_code=REVIEW_REASON_BASIS_ABOLISHED_AFTER_ISSUANCE if include_subsequent else "",
            priority=PRIORITY_NORMAL,
            active_repeal_order_ids=order_ids,
            invalidated_at=str(effective_to) if effective_to is not None else None,
            effective_from=effective_from,
            effective_to=str(effective_to) if effective_to is not None else None,
            current_status=status,
            backdated_before_issuance=False,
            evidence_consistent=evidence_ok,
            epoch_version_match=bool(ev.get("epoch_version_match")),
            offset_match=bool(ev.get("span_offset_match")),
        )

    return CitationReview(
        clause_id=cid,
        manual_version=int(cite.get("manual_version", -1) or -1),
        issued_at_iso=issued_at_iso,
        relation="VALID_AT_ISSUANCE",
        needs_review=False,
        active_repeal_order_ids=order_ids,
        invalidated_at=str(effective_to) if effective_to is not None else None,
        effective_from=effective_from,
        effective_to=str(effective_to) if effective_to is not None else None,
        current_status=status,
        backdated_before_issuance=False,
        evidence_consistent=evidence_ok,
        epoch_version_match=bool(ev.get("epoch_version_match")),
        offset_match=bool(ev.get("span_offset_match")),
    )


def adjudicate_review_queue(
    store: Any,
    *,
    include_subsequent: bool = False,
    limit: int = 200,
    now_iso: str | None = None,
) -> ReviewQueueReport:
    """Build the deterministic review list of past dispositions needing re-review."""
    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    now_utc = parse_utc_timestamp(now_iso) if now_iso else _now_utc()

    receipts = store.list_receipts(limit=limit)
    clauses = store.list_manual_clauses()
    clauses_by_id = {str(c.get("clause_id")): c for c in clauses}
    orders = list_repeal_orders(store)
    active_orders = [o for o in orders if o.status == "APPLIED"]
    withdrawn_count = sum(1 for o in orders if o.status == "WITHDRAWN")
    epoch_state = store.get_epoch_state("manual_epoch")

    items: list[ReviewWorkOrderItem] = []
    total_issued = 0
    critical = high = normal = 0

    for receipt in receipts:
        verdict = str(receipt.get("verdict", ""))
        work_order = receipt.get("work_order") or {}
        citations = work_order.get("grounded_citations") or []
        if verdict != "ISSUED" or not citations:
            continue
        total_issued += 1

        evidence = verify_receipt_evidence(store, receipt)
        evidence_by_cid: dict[str, dict[str, Any]] = {
            check["clause_id"]: check for check in evidence.get("citation_checks", [])
        }
        reproduction = reproduce_receipt_judgment(store, receipt)

        citation_reviews = [
            _adjudicate_citation(
                cite=cite,
                receipt=receipt,
                clauses_by_id=clauses_by_id,
                active_orders=active_orders,
                now_utc=now_utc,
                evidence_by_cid=evidence_by_cid,
                include_subsequent=include_subsequent,
            )
            for cite in citations
        ]
        flagged = [c for c in citation_reviews if c.needs_review]
        if not flagged:
            continue

        reason_codes = sorted({c.review_reason_code for c in flagged if c.review_reason_code})
        priority = min((c.priority for c in flagged), key=lambda p: _PRIORITY_RANK.get(p, 9))
        if priority == PRIORITY_CRITICAL:
            critical += 1
        elif priority == PRIORITY_HIGH:
            high += 1
        else:
            normal += 1

        item = ReviewWorkOrderItem(
            work_order_id=str(work_order.get("work_order_id", receipt.get("trace_id", ""))),
            receipt_id=str(receipt.get("receipt_id", "")),
            trace_id=str(receipt.get("trace_id", "")),
            engineer_id=str(receipt.get("engineer_id", "")),
            issued_at=str(receipt.get("as_of_iso", "")),
            recorded_at=str(receipt.get("created_at", "")),
            verdict=verdict,
            severity=str(work_order.get("severity", "")),
            reason_code=str(work_order.get("reason_code", "")),
            cited_clause_ids=[str(c.get("clause_id", "")) for c in citations],
            review_reason_codes=reason_codes,
            priority=priority,
            needs_review=True,
            citation_reviews=[c.to_dict() for c in citation_reviews],
            reproduction=reproduction,
            receipt_ref={
                "receipt_id": str(receipt.get("receipt_id", "")),
                "trace_id": str(receipt.get("trace_id", "")),
                "work_order_id": str(work_order.get("work_order_id", "")),
                "receipt_lookup": f"/api/v1/bridge/receipts/{receipt.get('receipt_id', '')}",
            },
        )
        items.append(item)

    items.sort(
        key=lambda it: (
            _PRIORITY_RANK.get(it.priority, 9),
            parse_utc_timestamp(it.issued_at) if it.issued_at else 0.0,
            it.receipt_id,
        )
    )

    return ReviewQueueReport(
        generated_at=generated_at,
        manual_epoch_version=int(epoch_state.get("version", 0)),
        manual_epoch_hash=str(epoch_state.get("epoch_hash", "")),
        total_receipts=len(receipts),
        total_issued_work_orders=total_issued,
        active_repeal_orders=len(active_orders),
        withdrawn_repeal_orders=withdrawn_count,
        review_required_count=len(items),
        critical_count=critical,
        high_count=high,
        normal_count=normal,
        items=items,
    )
