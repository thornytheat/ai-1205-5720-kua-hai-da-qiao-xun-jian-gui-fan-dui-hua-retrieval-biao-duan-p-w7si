"""Unit tests for M5 defect_cite_verifier."""

from __future__ import annotations

import unittest

from bridge_inspect_rag.cable_stay_resolver import CableStayResolverService
from bridge_inspect_rag.cable_stay_resolver.contracts import ResolvedStayQuery, TokenOffsetSpan
from bridge_inspect_rag.core import ReasonCode
from bridge_inspect_rag.defect_cite_verifier import DefectCiteVerifierService
from bridge_inspect_rag.span_hybrid_retriever.contracts import (
    CandidateRetrievalHit,
    RetrievalCalibrationReport,
)


class TestDefectCiteVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self.resolver = CableStayResolverService()
        self.verifier = DefectCiteVerifierService({"min_span_coverage": 0.5, "require_exact_offset_match": True})

    def _sample_hit(self, span_slice: str = "索力偏差", start: int = 8) -> CandidateRetrievalHit:
        text = "北塔斜拉段斜拉索索力偏差达到10.0%列入计划维修，达到15.0%执行应急交通管制。"
        return CandidateRetrievalHit(
            clause_id="MC-CABLE-V2",
            family_id="FAM-CABLE",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            manual_version=2,
            title="索力偏差规程",
            text=text,
            bm25_raw=3.2,
            bm25_z=1.1,
            dense_raw=0.65,
            dense_z=1.0,
            rrf_score=0.032,
            ips_weight=1.05,
            fused_logit=1.35,
            calibrated_prob=0.84,
            matched_clause_spans=[{"term": "索力", "start": start, "end": start + len(span_slice), "slice": span_slice}],
            thresholds={"unit": "%", "warn": 10.0, "critical": 15.0},
        )

    def test_issues_scheduled_repair_when_metric_exceeds_warn(self) -> None:
        q = self.resolver.resolve_dialogue(["北塔斜拉索实测索力偏差14.2%"])
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-1",
            candidate_pool_size=2,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=1,
            energy_score=-2.4,
            max_calibrated_prob=0.84,
            max_hybrid_sim=0.62,
            max_lexical_overlap=0.50,
            is_ood=False,
            ood_reason=ReasonCode.OK.value,
            hits=[self._sample_hit(span_slice="索力", start=8)],
        )
        wo = self.verifier.verify_and_build_order(q, rep)
        self.assertEqual(wo.verdict, "ISSUED")
        self.assertEqual(wo.severity, "SCHEDULED_REPAIR")
        self.assertEqual(len(wo.grounded_citations), 1)
        self.assertEqual(wo.grounded_citations[0].clause_id, "MC-CABLE-V2")

    def test_issues_emergency_closure_when_metric_exceeds_critical(self) -> None:
        q = self.resolver.resolve_dialogue(["北塔斜拉索实测索力偏差16.8%"])
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-2",
            candidate_pool_size=1,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=0,
            energy_score=-2.8,
            max_calibrated_prob=0.90,
            max_hybrid_sim=0.70,
            max_lexical_overlap=0.60,
            is_ood=False,
            ood_reason=ReasonCode.OK.value,
            hits=[self._sample_hit(span_slice="索力", start=8)],
        )
        wo = self.verifier.verify_and_build_order(q, rep)
        self.assertEqual(wo.verdict, "ISSUED")
        self.assertEqual(wo.severity, "EMERGENCY_CLOSURE")
        self.assertEqual(wo.threshold_assessments[0].severity, "EMERGENCY_CLOSURE")

    def test_routine_watch_when_metric_below_warn_threshold(self) -> None:
        q = self.resolver.resolve_dialogue(["北塔斜拉索实测索力偏差4.5%"])
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-3",
            candidate_pool_size=1,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=0,
            energy_score=-2.1,
            max_calibrated_prob=0.81,
            max_hybrid_sim=0.58,
            max_lexical_overlap=0.45,
            is_ood=False,
            ood_reason=ReasonCode.OK.value,
            hits=[self._sample_hit(span_slice="索力", start=8)],
        )
        wo = self.verifier.verify_and_build_order(q, rep)
        self.assertEqual(wo.verdict, "ISSUED")
        self.assertEqual(wo.severity, "ROUTINE_WATCH")

    def test_rejects_ood_report_without_issuing_order(self) -> None:
        q = self.resolver.resolve_dialogue(["无关查询"])
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-ood",
            candidate_pool_size=2,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=0,
            energy_score=0.4,
            max_calibrated_prob=0.12,
            max_hybrid_sim=0.05,
            max_lexical_overlap=0.0,
            is_ood=True,
            ood_reason=ReasonCode.OOD_REJECTED.value,
            hits=[],
        )
        wo = self.verifier.verify_and_build_order(q, rep)
        self.assertEqual(wo.verdict, "REJECTED")
        self.assertEqual(wo.reason_code, ReasonCode.OOD_REJECTED.value)

    def test_rejects_mismatched_clause_span_slice(self) -> None:
        q = self.resolver.resolve_dialogue(["北塔斜拉索索力偏差"])
        bad_hit = self._sample_hit(span_slice="不存在词", start=0)
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-bad-span",
            candidate_pool_size=1,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=0,
            energy_score=-2.0,
            max_calibrated_prob=0.80,
            max_hybrid_sim=0.50,
            max_lexical_overlap=0.40,
            is_ood=False,
            ood_reason=ReasonCode.OK.value,
            hits=[bad_hit],
        )
        wo = self.verifier.verify_and_build_order(q, rep)
        self.assertEqual(wo.verdict, "REJECTED")
        self.assertEqual(wo.reason_code, ReasonCode.CITATION_UNGROUNDED.value)
        self.assertIn("MC-CABLE-V2", wo.ungrounded_clauses)

    def test_rejects_drifted_query_token_offsets(self) -> None:
        drifted_q = ResolvedStayQuery(
            raw_latest_text="北塔斜拉索",
            normalized_text="北塔斜拉索",
            token_spans=[
                TokenOffsetSpan(token="北塔", canonical="北塔", start=1, end=3, raw_slice="北塔", kind="cjk")
            ],
        )
        rep = RetrievalCalibrationReport(
            index_epoch_key="idx-drift",
            candidate_pool_size=1,
            blocked_by_acl_count=0,
            blocked_by_epoch_count=0,
            energy_score=-2.0,
            max_calibrated_prob=0.80,
            max_hybrid_sim=0.50,
            max_lexical_overlap=0.40,
            is_ood=False,
            ood_reason=ReasonCode.OK.value,
            hits=[self._sample_hit(span_slice="索力", start=8)],
        )
        wo = self.verifier.verify_and_build_order(drifted_q, rep)
        self.assertEqual(wo.verdict, "REJECTED")
        self.assertEqual(wo.reason_code, ReasonCode.CITATION_UNGROUNDED.value)


if __name__ == "__main__":
    unittest.main()
