"""Data contracts for span-grounded citation verification and maintenance work-orders."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GroundedCitation:
    """Verified citation backed by exact character offsets inside an active authorized clause."""

    clause_id: str
    manual_version: int
    section_code: str
    contract_lot: str
    clause_span_start: int
    clause_span_end: int
    clause_excerpt: str
    query_raw_slice: str
    calibrated_prob: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "manual_version": self.manual_version,
            "section_code": self.section_code,
            "contract_lot": self.contract_lot,
            "clause_span_start": self.clause_span_start,
            "clause_span_end": self.clause_span_end,
            "clause_excerpt": self.clause_excerpt,
            "query_raw_slice": self.query_raw_slice,
            "calibrated_prob": round(self.calibrated_prob, 6),
        }


@dataclass(frozen=True)
class ThresholdAssessment:
    """Comparison between measured defect metric and verified manual threshold."""

    metric_name: str
    observed_value: float
    observed_unit: str
    limit_warn: float | None
    limit_critical: float | None
    severity: str
    clause_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "observed_value": round(self.observed_value, 4),
            "observed_unit": self.observed_unit,
            "limit_warn": self.limit_warn,
            "limit_critical": self.limit_critical,
            "severity": self.severity,
            "clause_id": self.clause_id,
        }


@dataclass(frozen=True)
class DispositionWorkOrder:
    """Maintenance disposition work-order generated from verified bridge manual citations."""

    work_order_id: str
    verdict: str  # "ISSUED" or "REJECTED"
    severity: str  # "ROUTINE_WATCH", "SCHEDULED_REPAIR", "EMERGENCY_CLOSURE", "BLOCKED"
    reason_code: str
    grounded_citations: list[GroundedCitation] = field(default_factory=list)
    threshold_assessments: list[ThresholdAssessment] = field(default_factory=list)
    span_coverage_ratio: float = 0.0
    action_summary: str = ""
    ungrounded_clauses: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_order_id": self.work_order_id,
            "verdict": self.verdict,
            "severity": self.severity,
            "reason_code": self.reason_code,
            "grounded_citations": [c.to_dict() for c in self.grounded_citations],
            "threshold_assessments": [t.to_dict() for t in self.threshold_assessments],
            "span_coverage_ratio": round(self.span_coverage_ratio, 4),
            "action_summary": self.action_summary,
            "ungrounded_clauses": list(self.ungrounded_clauses),
        }
