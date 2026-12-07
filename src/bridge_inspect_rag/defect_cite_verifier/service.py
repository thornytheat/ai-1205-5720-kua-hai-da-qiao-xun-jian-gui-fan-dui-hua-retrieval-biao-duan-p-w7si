"""Service facade for span-grounded maintenance citation verification."""

from __future__ import annotations

from typing import Any

from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery
from bridge_inspect_rag.span_hybrid_retriever.contracts import RetrievalCalibrationReport

from .cite_verifier import build_verified_work_order, verify_query_offsets
from .contracts import DispositionWorkOrder


class DefectCiteVerifierService:
    """Verifies exact character-offset grounding and threshold compliance for retrieved clauses."""

    def __init__(self, verification_config: dict[str, Any] | None = None) -> None:
        cfg = verification_config or {}
        self.min_span_coverage = float(cfg.get("min_span_coverage", 0.60))
        self.allow_abolished_fallback = bool(cfg.get("allow_abolished_fallback", False))
        self.require_exact_offset_match = bool(cfg.get("require_exact_offset_match", True))

    def verify_and_build_order(
        self,
        resolved_query: ResolvedStayQuery,
        retrieval_report: RetrievalCalibrationReport,
    ) -> DispositionWorkOrder:
        """Validate span grounding and generate a maintenance disposition work-order."""
        return build_verified_work_order(
            resolved_query=resolved_query,
            retrieval_report=retrieval_report,
            min_span_coverage=self.min_span_coverage,
            require_exact_offset_match=self.require_exact_offset_match,
        )

    @staticmethod
    def check_query_offsets(resolved_query: ResolvedStayQuery) -> bool:
        """Check whether every token/metric span aligns with raw_latest_text."""
        return verify_query_offsets(resolved_query)
