"""Exact span grounding, query-offset alignment, and threshold severity evaluator."""

from __future__ import annotations

from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery
from bridge_inspect_rag.core import ReasonCode, compute_config_hash
from bridge_inspect_rag.span_hybrid_retriever.contracts import (
    CandidateRetrievalHit,
    RetrievalCalibrationReport,
)

from .contracts import (
    DispositionWorkOrder,
    GroundedCitation,
    ThresholdAssessment,
)


def verify_query_offsets(resolved_query: ResolvedStayQuery) -> bool:
    """Confirm every token span slices identically back to raw_latest_text."""
    raw = resolved_query.raw_latest_text
    for span in resolved_query.token_spans:
        if span.start < 0 or span.end > len(raw) or span.start >= span.end:
            return False
        if raw[span.start : span.end] != span.raw_slice:
            return False
    turn_texts = resolved_query.turn_texts or [raw]
    for metric in resolved_query.metrics:
        src_text = turn_texts[metric.turn_index] if 0 <= metric.turn_index < len(turn_texts) else raw
        if metric.start < 0 or metric.end > len(src_text) or metric.start >= metric.end:
            return False
        if src_text[metric.start : metric.end] != metric.raw_slice:
            return False
    return True


def _ground_single_hit(
    hit: CandidateRetrievalHit,
    resolved_query: ResolvedStayQuery,
) -> GroundedCitation | None:
    if not hit.matched_clause_spans:
        return None
    best_span = hit.matched_clause_spans[0]
    start = int(best_span["start"])
    end = int(best_span["end"])
    expected_slice = str(best_span["slice"])
    if start < 0 or end > len(hit.text) or start >= end:
        return None
    if hit.text[start:end] != expected_slice:
        return None

    # Expand excerpt window safely around the verified span without breaking character indices.
    win_start = max(0, start - 16)
    win_end = min(len(hit.text), end + 48)
    excerpt = hit.text[win_start:win_end]

    matching_q = next(
        (sp.raw_slice for sp in resolved_query.token_spans if sp.token == best_span.get("term")),
        resolved_query.token_spans[0].raw_slice if resolved_query.token_spans else resolved_query.raw_latest_text[:24],
    )
    return GroundedCitation(
        clause_id=hit.clause_id,
        manual_version=hit.manual_version,
        section_code=hit.section_code,
        contract_lot=hit.contract_lot,
        clause_span_start=start,
        clause_span_end=end,
        clause_excerpt=excerpt,
        query_raw_slice=matching_q,
        calibrated_prob=hit.calibrated_prob,
    )


def _assess_thresholds(
    resolved_query: ResolvedStayQuery,
    hits: list[CandidateRetrievalHit],
) -> tuple[list[ThresholdAssessment], str]:
    assessments: list[ThresholdAssessment] = []
    highest_severity = "ROUTINE_WATCH"
    severity_rank = {"ROUTINE_WATCH": 0, "SCHEDULED_REPAIR": 1, "EMERGENCY_CLOSURE": 2}

    for metric in resolved_query.metrics:
        for hit in hits:
            th = hit.thresholds or {}
            th_unit = str(th.get("unit", ""))
            if not th_unit:
                continue
            if th_unit.lower() != metric.canonical_unit.lower():
                continue
            warn_val = float(th["warn"]) if "warn" in th else None
            crit_val = float(th["critical"]) if "critical" in th else None
            obs = metric.canonical_value
            sev = "ROUTINE_WATCH"
            if crit_val is not None and obs >= crit_val:
                sev = "EMERGENCY_CLOSURE"
            elif warn_val is not None and obs >= warn_val:
                sev = "SCHEDULED_REPAIR"
            if severity_rank[sev] > severity_rank[highest_severity]:
                highest_severity = sev
            assessments.append(
                ThresholdAssessment(
                    metric_name=metric.metric_name,
                    observed_value=obs,
                    observed_unit=metric.canonical_unit,
                    limit_warn=warn_val,
                    limit_critical=crit_val,
                    severity=sev,
                    clause_id=hit.clause_id,
                )
            )
            break
    return assessments, highest_severity


def build_verified_work_order(
    resolved_query: ResolvedStayQuery,
    retrieval_report: RetrievalCalibrationReport,
    min_span_coverage: float = 0.60,
    require_exact_offset_match: bool = True,
) -> DispositionWorkOrder:
    """Verify retrieved citations and construct a disposition work-order or explicit rejection."""
    work_order_id = "WO-" + compute_config_hash(
        {
            "query": resolved_query.raw_latest_text,
            "index_key": retrieval_report.index_epoch_key,
            "hits": [h.clause_id for h in retrieval_report.hits],
        }
    )[:10].upper()

    if require_exact_offset_match and not verify_query_offsets(resolved_query):
        return DispositionWorkOrder(
            work_order_id=work_order_id,
            verdict="REJECTED",
            severity="BLOCKED",
            reason_code=ReasonCode.CITATION_UNGROUNDED.value,
            action_summary="Query offset verification failed; cannot bind spans safely.",
        )

    if retrieval_report.is_ood or not retrieval_report.hits:
        reason = retrieval_report.ood_reason or ReasonCode.OOD_REJECTED.value
        return DispositionWorkOrder(
            work_order_id=work_order_id,
            verdict="REJECTED",
            severity="BLOCKED",
            reason_code=reason,
            action_summary=f"Query rejected prior to disposition issuance ({reason}).",
        )

    grounded: list[GroundedCitation] = []
    ungrounded: list[str] = []
    for hit in retrieval_report.hits:
        cited = _ground_single_hit(hit, resolved_query)
        if cited is None:
            ungrounded.append(hit.clause_id)
        else:
            grounded.append(cited)

    total_hits = len(retrieval_report.hits)
    coverage = (len(grounded) / total_hits) if total_hits > 0 else 0.0

    if not grounded or coverage < min_span_coverage:
        return DispositionWorkOrder(
            work_order_id=work_order_id,
            verdict="REJECTED",
            severity="BLOCKED",
            reason_code=ReasonCode.CITATION_UNGROUNDED.value,
            grounded_citations=grounded,
            span_coverage_ratio=coverage,
            ungrounded_clauses=ungrounded,
            action_summary="Insufficient span-grounded clause coverage to issue maintenance disposition.",
        )

    assessments, severity = _assess_thresholds(resolved_query, retrieval_report.hits)
    primary = grounded[0]
    summary = (
        f"[{severity}] Bound to active clause {primary.clause_id} (v{primary.manual_version}, "
        f"{primary.section_code}/{primary.contract_lot}) at span [{primary.clause_span_start}, "
        f"{primary.clause_span_end})."
    )
    return DispositionWorkOrder(
        work_order_id=work_order_id,
        verdict="ISSUED",
        severity=severity,
        reason_code=ReasonCode.OK.value,
        grounded_citations=grounded,
        threshold_assessments=assessments,
        span_coverage_ratio=coverage,
        action_summary=summary,
        ungrounded_clauses=ungrounded,
    )
