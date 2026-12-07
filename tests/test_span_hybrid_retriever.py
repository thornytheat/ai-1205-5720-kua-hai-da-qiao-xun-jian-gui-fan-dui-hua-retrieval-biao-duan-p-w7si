"""Unit tests for M4 span_hybrid_retriever."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal, getcontext

from bridge_inspect_rag.bridge_section_acl.contracts import AclEvaluationDecision
from bridge_inspect_rag.cable_stay_resolver import CableStayResolverService
from bridge_inspect_rag.core import ReasonCode
from bridge_inspect_rag.manual_epoch_pruner.contracts import EpochPruneReport, ManualClauseRecord
from bridge_inspect_rag.span_hybrid_retriever import SpanHybridRetrieverService


class TestSpanHybridRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self.resolver = CableStayResolverService()
        self.retriever = SpanHybridRetrieverService()
        self.clauses = [
            ManualClauseRecord(
                clause_id="MC-CABLE-V2",
                family_id="FAM-CABLE",
                manual_version=2,
                title="北塔斜拉索索力偏差规程",
                text="北塔斜拉段斜拉索索力偏差超10.0%列入计划维修，超15.0%执行换索限值应急管制。",
                section_code="SEC-NORTH-TOWER",
                contract_lot="LOT-A1",
                effective_from="2026-06-01T00:00:00Z",
                status="ACTIVE",
                component_type="stay_cable",
                thresholds={"unit": "%", "warn": 10.0, "critical": 15.0},
                ips_propensity=0.90,
            ),
            ManualClauseRecord(
                clause_id="MC-SHEATH-V1",
                family_id="FAM-SHEATH",
                manual_version=1,
                title="斜拉索PE护套除湿规程",
                text="北塔斜拉段斜拉索PE护套开裂达1.5mm应热熔修补并检查除湿风压。",
                section_code="SEC-NORTH-TOWER",
                contract_lot="LOT-A1",
                effective_from="2025-06-01T00:00:00Z",
                status="ACTIVE",
                component_type="stay_cable",
                thresholds={"unit": "mm", "warn": 1.5, "critical": 3.0},
                ips_propensity=0.30,
            ),
            ManualClauseRecord(
                clause_id="MC-S0-SECRET",
                family_id="FAM-S0",
                manual_version=1,
                title="涉密防撞区阈值",
                text="涉密防撞监控区防撞设施雷达预警阈值与斜拉索无关。",
                section_code="SEC-CLASSIFIED-FENDER",
                contract_lot="LOT-S0",
                effective_from="2025-01-01T00:00:00Z",
                status="ACTIVE",
                component_type="fender_system",
                ips_propensity=0.50,
            ),
        ]
        self.acl = AclEvaluationDecision(
            engineer_id="ENG-A1",
            role="senior_inspector",
            acl_epoch_hash="acl-ep-1",
            allowed_sections=["SEC-NORTH-TOWER"],
            allowed_lots=["LOT-A1"],
            denied_sections=["SEC-CLASSIFIED-FENDER"],
            denied_lots=["LOT-S0"],
        )
        self.epoch = EpochPruneReport(
            as_of_iso="2026-07-01T00:00:00Z",
            as_of_utc=1782864000.0,
            manual_epoch_hash="man-ep-1",
            active_clauses=self.clauses,
            active_count=len(self.clauses),
            abolished_count=1,
        )

    def test_extreme_logits_logsumexp_and_softmax_decimal_oracle(self) -> None:
        # naive math.exp(800) raises OverflowError; stabilized LogSumExp matches Decimal oracle < 1e-6
        logits = [800.0, 798.5, -800.0, 0.0]
        with self.assertRaises(OverflowError):
            _ = sum(math.exp(x) for x in logits)

        lse = self.retriever.compute_logsumexp(logits)
        probs = self.retriever.compute_softmax(logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        getcontext().prec = 80
        dec_sum = sum(Decimal(str(x)).exp() for x in logits)
        dec_lse = float(dec_sum.ln())
        self.assertLess(abs(lse - dec_lse), 1e-6)

        # Also verify +/-500 logits
        lse_500 = self.retriever.compute_logsumexp([500.0, -500.0, 498.0])
        self.assertTrue(math.isfinite(lse_500))
        self.assertAlmostEqual(sum(self.retriever.compute_softmax([500.0, 498.0, -500.0])), 1.0, places=9)

    def test_rrf_zscore_scale_invariance_100x_bm25(self) -> None:
        # scaling raw BM25 scores by 100x must not distort Z-score + RRF fused ranking
        q = self.resolver.resolve_dialogue(["北塔斜拉段斜拉索索力偏差14.2%，换索限值多少？"])
        rep_1x = self.retriever.retrieve(q, self.acl, self.epoch, bm25_scale=1.0)
        rep_100x = self.retriever.retrieve(q, self.acl, self.epoch, bm25_scale=100.0)
        self.assertFalse(rep_1x.is_ood)
        self.assertEqual(
            [h.clause_id for h in rep_1x.hits],
            [h.clause_id for h in rep_100x.hits],
        )
        self.assertAlmostEqual(rep_1x.hits[0].fused_logit, rep_100x.hits[0].fused_logit, places=6)

    def test_temperature_calibration_reduces_ece_and_rejects_ood(self) -> None:
        # overconfident logits [6.0, 1.0] yield high ECE when accuracy is ~0.75; T > 1 lowers ECE
        raw_logits = [[5.5, 0.2], [5.2, 0.4], [4.8, 0.5], [5.0, 0.1]]
        labels = [1, 1, 0, 1]  # 75% positive empirical rate while T=1.0 gives ~99% confidence
        probs_uncal = [self.retriever.compute_softmax(l, temperature=1.0)[0] for l in raw_logits]
        probs_cal = [self.retriever.compute_softmax(l, temperature=4.5)[0] for l in raw_logits]
        ece_uncal = self.retriever.compute_ece(probs_uncal, labels, n_bins=5)
        ece_cal = self.retriever.compute_ece(probs_cal, labels, n_bins=5)
        self.assertLess(ece_cal, ece_uncal)

        # Synthetic OOD non-bridge query must trigger explicit OOD_REJECTED
        q_ood = self.resolver.resolve_dialogue(["请计算企业所得税研发费用加计扣除比例"])
        rep_ood = self.retriever.retrieve(q_ood, self.acl, self.epoch)
        self.assertTrue(rep_ood.is_ood)
        self.assertEqual(rep_ood.ood_reason, ReasonCode.OOD_REJECTED.value)
        self.assertEqual(rep_ood.hits, [])

    def test_pre_retrieval_acl_blocks_classified_clause_leakage(self) -> None:
        q = self.resolver.resolve_dialogue(["斜拉索索力偏差"])
        rep = self.retriever.retrieve(q, self.acl, self.epoch)
        self.assertEqual(rep.blocked_by_acl_count, 1)
        returned_ids = {h.clause_id for h in rep.hits}
        self.assertNotIn("MC-S0-SECRET", returned_ids)

    def test_explicit_denied_section_in_query_blocks_prior_to_scoring(self) -> None:
        q = self.resolver.resolve_dialogue(["涉密防撞监控区S0特级标段防撞设施阈值"])
        rep = self.retriever.retrieve(q, self.acl, self.epoch)
        self.assertTrue(rep.is_ood)
        self.assertEqual(rep.ood_reason, ReasonCode.ACL_DENIED.value)
        self.assertEqual(rep.candidate_pool_size, 0)

    def test_temperature_update_invalidates_retriever_cache(self) -> None:
        q = self.resolver.resolve_dialogue(["北塔斜拉索索力偏差12%"])
        r1 = self.retriever.retrieve(q, self.acl, self.epoch)
        r2 = self.retriever.retrieve(q, self.acl, self.epoch)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.retriever.update_calibration_temperature(2.0)
        r3 = self.retriever.retrieve(q, self.acl, self.epoch)
        self.assertFalse(r3.cache_hit)
        self.assertNotEqual(r1.index_epoch_key, r3.index_epoch_key)


if __name__ == "__main__":
    unittest.main()
