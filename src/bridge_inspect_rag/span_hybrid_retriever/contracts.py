"""Data contracts for hybrid BM25 + dense semantic retrieval and calibrated OOD scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class IndexedClauseSpan:
    """Authorized, temporally active manual clause chunk prepared for hybrid indexing."""

    clause_id: str
    family_id: str
    title: str
    text: str
    section_code: str
    contract_lot: str
    manual_version: int
    component_type: str = ""
    thresholds: dict[str, Any] = field(default_factory=dict)
    ips_propensity: float = 1.0


@dataclass(frozen=True)
class CandidateRetrievalHit:
    """Single retrieved manual clause with decomposed BM25, dense, RRF, and calibrated scores."""

    clause_id: str
    family_id: str
    section_code: str
    contract_lot: str
    manual_version: int
    title: str
    text: str
    bm25_raw: float
    bm25_z: float
    dense_raw: float
    dense_z: float
    rrf_score: float
    ips_weight: float
    fused_logit: float
    calibrated_prob: float
    matched_clause_spans: list[dict[str, Any]] = field(default_factory=list)
    thresholds: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "family_id": self.family_id,
            "section_code": self.section_code,
            "contract_lot": self.contract_lot,
            "manual_version": self.manual_version,
            "title": self.title,
            "text": self.text,
            "bm25_raw": round(self.bm25_raw, 6),
            "bm25_z": round(self.bm25_z, 6),
            "dense_raw": round(self.dense_raw, 6),
            "dense_z": round(self.dense_z, 6),
            "rrf_score": round(self.rrf_score, 6),
            "ips_weight": round(self.ips_weight, 6),
            "fused_logit": round(self.fused_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "matched_clause_spans": list(self.matched_clause_spans),
            "thresholds": dict(self.thresholds),
        }


@dataclass(frozen=True)
class RetrievalCalibrationReport:
    """Hybrid retrieval results paired with calibration energy and OOD rejection diagnostics."""

    index_epoch_key: str
    candidate_pool_size: int
    blocked_by_acl_count: int
    blocked_by_epoch_count: int
    energy_score: float
    max_calibrated_prob: float
    max_hybrid_sim: float
    max_lexical_overlap: float
    is_ood: bool
    ood_reason: str
    hits: list[CandidateRetrievalHit] = field(default_factory=list)
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_epoch_key": self.index_epoch_key,
            "candidate_pool_size": self.candidate_pool_size,
            "blocked_by_acl_count": self.blocked_by_acl_count,
            "blocked_by_epoch_count": self.blocked_by_epoch_count,
            "energy_score": round(self.energy_score, 6),
            "max_calibrated_prob": round(self.max_calibrated_prob, 6),
            "max_hybrid_sim": round(self.max_hybrid_sim, 6),
            "max_lexical_overlap": round(self.max_lexical_overlap, 6),
            "is_ood": self.is_ood,
            "ood_reason": self.ood_reason,
            "hits": [h.to_dict() for h in self.hits],
            "cache_hit": self.cache_hit,
        }
