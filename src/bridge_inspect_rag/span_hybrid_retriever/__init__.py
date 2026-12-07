"""Public facade for M4 span_hybrid_retriever."""

from .contracts import (
    CandidateRetrievalHit,
    IndexedClauseSpan,
    RetrievalCalibrationReport,
)
from .service import SpanHybridRetrieverService

__all__ = [
    "CandidateRetrievalHit",
    "IndexedClauseSpan",
    "RetrievalCalibrationReport",
    "SpanHybridRetrieverService",
]
