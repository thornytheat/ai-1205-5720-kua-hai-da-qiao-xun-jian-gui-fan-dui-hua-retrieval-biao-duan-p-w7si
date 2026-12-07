"""Service facade for hybrid span retrieval, calibration, and epoch-keyed index caching."""

from __future__ import annotations

from typing import Any, Sequence

from bridge_inspect_rag.bridge_section_acl.contracts import AclEvaluationDecision
from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery
from bridge_inspect_rag.core import ReasonCode, compute_config_hash
from bridge_inspect_rag.manual_epoch_pruner.contracts import EpochPruneReport

from .contracts import IndexedClauseSpan, RetrievalCalibrationReport
from .span_retriever import HybridClauseIndex, expected_calibration_error, stable_logsumexp, stable_softmax


class SpanHybridRetrieverService:
    """Pre-filtered hybrid BM25 + dense retriever with temperature calibration and OOD gating."""

    def __init__(
        self,
        retrieval_config: dict[str, Any] | None = None,
        calibration_config: dict[str, Any] | None = None,
    ) -> None:
        r_cfg = retrieval_config or {}
        c_cfg = calibration_config or {}
        self.bm25_k1 = float(r_cfg.get("bm25_k1", 1.45))
        self.bm25_b = float(r_cfg.get("bm25_b", 0.75))
        self.dense_dim = int(r_cfg.get("dense_dim", 64))
        self.rrf_k = int(r_cfg.get("rrf_k", 60))
        self.bm25_z_weight = float(r_cfg.get("bm25_z_weight", 0.42))
        self.dense_z_weight = float(r_cfg.get("dense_z_weight", 0.38))
        self.rrf_weight = float(r_cfg.get("rrf_weight", 0.20))
        self.ips_gamma = float(r_cfg.get("ips_gamma", 0.35))
        self.top_k = max(1, int(r_cfg.get("top_k", 5)))

        self.temperature = float(c_cfg.get("temperature", 1.65))
        self.ood_energy_threshold = float(c_cfg.get("ood_energy_threshold", -1.15))
        self.ood_min_hybrid_sim = float(c_cfg.get("ood_min_hybrid_sim", 0.14))
        self.ood_min_lexical_overlap = float(c_cfg.get("ood_min_lexical_overlap", 0.08))
        self.ece_bins = int(c_cfg.get("ece_bins", 5))

        self.retriever_cfg_hash = compute_config_hash(
            {
                "bm25_k1": self.bm25_k1,
                "bm25_b": self.bm25_b,
                "dense_dim": self.dense_dim,
                "rrf_k": self.rrf_k,
                "bm25_z_weight": self.bm25_z_weight,
                "dense_z_weight": self.dense_z_weight,
                "rrf_weight": self.rrf_weight,
                "ips_gamma": self.ips_gamma,
                "temperature": self.temperature,
            }
        )
        self._index_cache: dict[str, HybridClauseIndex] = {}

    def invalidate_cache(self, reason: str = "epoch_or_acl_changed") -> int:
        """Clear cached hybrid indices when manual epochs or ACL policies mutate."""
        cleared = len(self._index_cache)
        self._index_cache.clear()
        return cleared

    def cache_stats(self) -> dict[str, int]:
        return {"cached_indices": len(self._index_cache)}

    def update_calibration_temperature(self, new_temperature: float) -> None:
        """Update temperature and invalidate cached indices via updated config hash."""
        self.temperature = max(0.1, float(new_temperature))
        self.retriever_cfg_hash = compute_config_hash(
            {
                "bm25_k1": self.bm25_k1,
                "bm25_b": self.bm25_b,
                "dense_dim": self.dense_dim,
                "rrf_k": self.rrf_k,
                "bm25_z_weight": self.bm25_z_weight,
                "dense_z_weight": self.dense_z_weight,
                "rrf_weight": self.rrf_weight,
                "ips_gamma": self.ips_gamma,
                "temperature": self.temperature,
            }
        )
        self.invalidate_cache("temperature_updated")

    def retrieve(
        self,
        resolved_query: ResolvedStayQuery,
        acl_decision: AclEvaluationDecision,
        epoch_report: EpochPruneReport,
        bm25_scale: float = 1.0,
        dense_scale: float = 1.0,
    ) -> RetrievalCalibrationReport:
        """Pre-filter active & authorized clauses, build/reuse epoch index, and score with OOD gate."""
        blocked_by_acl = 0
        authorized_clauses: list[IndexedClauseSpan] = []

        # If query explicitly targets an unauthorized section/lot, block immediately before retrieval.
        explicit_denied_targets = [
            sec for sec in resolved_query.bridge_sections
            if sec not in acl_decision.allowed_sections
        ] + [
            lot for lot in resolved_query.contract_lots
            if lot not in acl_decision.allowed_lots
        ]

        for clause in epoch_report.active_clauses:
            if not acl_decision.allows(clause.section_code, clause.contract_lot):
                blocked_by_acl += 1
                continue
            authorized_clauses.append(
                IndexedClauseSpan(
                    clause_id=clause.clause_id,
                    family_id=clause.family_id,
                    title=clause.title,
                    text=clause.text,
                    section_code=clause.section_code,
                    contract_lot=clause.contract_lot,
                    manual_version=clause.manual_version,
                    component_type=clause.component_type,
                    thresholds=dict(clause.thresholds),
                    ips_propensity=clause.ips_propensity,
                )
            )

        scope_hash = compute_config_hash(
            {
                "allowed_sections": sorted(acl_decision.allowed_sections),
                "allowed_lots": sorted(acl_decision.allowed_lots),
                "clause_ids": [c.clause_id for c in authorized_clauses],
            }
        )
        index_epoch_key = compute_config_hash(
            {
                "manual_epoch": epoch_report.manual_epoch_hash,
                "acl_epoch": acl_decision.acl_epoch_hash,
                "retriever_cfg": self.retriever_cfg_hash,
                "tokenizer": resolved_query.tokenizer_hash,
                "scope": scope_hash,
            }
        )

        if explicit_denied_targets:
            return RetrievalCalibrationReport(
                index_epoch_key=index_epoch_key,
                candidate_pool_size=0,
                blocked_by_acl_count=blocked_by_acl + len(authorized_clauses),
                blocked_by_epoch_count=epoch_report.abolished_count,
                energy_score=0.0,
                max_calibrated_prob=0.0,
                max_hybrid_sim=0.0,
                max_lexical_overlap=0.0,
                is_ood=True,
                ood_reason=ReasonCode.ACL_DENIED.value,
                hits=[],
                cache_hit=False,
            )

        if not authorized_clauses:
            return RetrievalCalibrationReport(
                index_epoch_key=index_epoch_key,
                candidate_pool_size=0,
                blocked_by_acl_count=blocked_by_acl,
                blocked_by_epoch_count=epoch_report.abolished_count,
                energy_score=0.0,
                max_calibrated_prob=0.0,
                max_hybrid_sim=0.0,
                max_lexical_overlap=0.0,
                is_ood=True,
                ood_reason=ReasonCode.EMPTY_CANDIDATE_POOL.value,
                hits=[],
                cache_hit=False,
            )

        cache_hit = index_epoch_key in self._index_cache
        if cache_hit:
            index = self._index_cache[index_epoch_key]
        else:
            index = HybridClauseIndex(
                clauses=authorized_clauses,
                dense_dim=self.dense_dim,
                bm25_k1=self.bm25_k1,
                bm25_b=self.bm25_b,
            )
            self._index_cache[index_epoch_key] = index

        term_weights = dict(resolved_query.term_weights)
        if not term_weights and resolved_query.token_spans:
            for sp in resolved_query.token_spans:
                term_weights[sp.token] = 1.0

        hits, energy_score, max_hybrid_sim, max_overlap = index.score_all(
            query_term_weights=term_weights,
            rrf_k=self.rrf_k,
            bm25_z_weight=self.bm25_z_weight,
            dense_z_weight=self.dense_z_weight,
            rrf_weight=self.rrf_weight,
            ips_gamma=self.ips_gamma,
            temperature=self.temperature,
            bm25_scale=bm25_scale,
            dense_scale=dense_scale,
        )

        max_prob = max((h.calibrated_prob for h in hits), default=0.0)
        is_ood = (
            energy_score > self.ood_energy_threshold
            or max_hybrid_sim < self.ood_min_hybrid_sim
            or max_overlap < self.ood_min_lexical_overlap
        )
        ood_reason = ReasonCode.OOD_REJECTED.value if is_ood else ReasonCode.OK.value

        return RetrievalCalibrationReport(
            index_epoch_key=index_epoch_key,
            candidate_pool_size=len(authorized_clauses),
            blocked_by_acl_count=blocked_by_acl,
            blocked_by_epoch_count=epoch_report.abolished_count,
            energy_score=energy_score,
            max_calibrated_prob=max_prob,
            max_hybrid_sim=max_hybrid_sim,
            max_lexical_overlap=max_overlap,
            is_ood=is_ood,
            ood_reason=ood_reason,
            hits=[] if is_ood else hits[: self.top_k],
            cache_hit=cache_hit,
        )

    @staticmethod
    def compute_logsumexp(logits: Sequence[float]) -> float:
        return stable_logsumexp(logits)

    @staticmethod
    def compute_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        return stable_softmax(logits, temperature=temperature)

    @staticmethod
    def compute_ece(probs: Sequence[float], labels: Sequence[int], n_bins: int = 5) -> float:
        return expected_calibration_error(probs, labels, n_bins=n_bins)
