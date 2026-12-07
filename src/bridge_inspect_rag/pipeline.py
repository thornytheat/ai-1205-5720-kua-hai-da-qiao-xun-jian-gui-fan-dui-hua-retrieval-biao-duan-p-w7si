"""Top-level orchestration pipeline wiring all 7 independent domain subpackages."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from bridge_inspect_rag.bridge_doc_ledger import (
    BridgeDocLedgerService,
    LedgerMutationReceipt,
    LedgerSnapshotState,
    RepealMutationReceipt,
    RepealOrder,
    ReviewQueueReport,
)
from bridge_inspect_rag.bridge_section_acl import BridgeSectionAclService, EngineerIdentity
from bridge_inspect_rag.cable_stay_resolver import CableStayResolverService, QueryTurn
from bridge_inspect_rag.core import (
    BridgeSQLiteStore,
    StaleVersionError,
    compute_config_hash,
    load_policy_config,
)
from bridge_inspect_rag.defect_cite_verifier import DefectCiteVerifierService
from bridge_inspect_rag.inspect_rag_receipt import InspectRagReceiptService, PipelineAuditReceipt
from bridge_inspect_rag.manual_epoch_pruner import ManualEpochPrunerService
from bridge_inspect_rag.span_hybrid_retriever import SpanHybridRetrieverService


def default_data_dir() -> Path:
    env_dir = os.environ.get("BRIDGE_RAG_DATA_DIR")
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root / "sample_data"
    if candidate.is_dir():
        return candidate
    return Path.cwd() / "sample_data"


class BridgeInspectionPipeline:
    """Coordinates query resolution, ACL gating, epoch pruning, hybrid retrieval, citation verification, and ledger receipts."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_path: str | Path | None = None,
        data_dir: str | Path | None = None,
        auto_seed: bool = True,
    ) -> None:
        self.policy = load_policy_config(config_path)
        self.store = BridgeSQLiteStore(db_path=db_path)
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()

        self.resolver = CableStayResolverService(self.policy.get("tokenizer"))
        self.acl = BridgeSectionAclService(self.policy.get("acl"))
        self.pruner = ManualEpochPrunerService()
        self.retriever = SpanHybridRetrieverService(
            retrieval_config=self.policy.get("retrieval"),
            calibration_config=self.policy.get("calibration"),
        )
        self.verifier = DefectCiteVerifierService(self.policy.get("verification"))
        self.receipts = InspectRagReceiptService(self.store)
        self.ledger = BridgeDocLedgerService(
            store=self.store,
            acl_service=self.acl,
            pruner_service=self.pruner,
            retriever_service=self.retriever,
            receipt_service=self.receipts,
        )
        # Let reconciliation embed the repeal-driven review queue (M6 adjudicates, M7
        # reports it) without introducing an M7 -> M6 import cycle.
        self.receipts.review_queue_provider = lambda: self.ledger.build_review_queue().to_dict()
        if auto_seed:
            self.seed_from_directory(self.data_dir)

    def seed_from_directory(self, data_dir: str | Path) -> None:
        base = Path(data_dir)
        clauses_file = base / "bridge_manuals_corpus.json"
        acl_file = base / "section_acl_matrix.json"
        clauses: list[dict[str, Any]] = []
        rules: list[dict[str, Any]] = []
        if clauses_file.is_file():
            payload = json.loads(clauses_file.read_text(encoding="utf-8"))
            clauses = list(payload.get("clauses", []))
        if acl_file.is_file():
            payload = json.loads(acl_file.read_text(encoding="utf-8"))
            rules = list(payload.get("rules", []))
        if clauses or rules:
            self.ledger.bootstrap_from_data(clauses=clauses, rules=rules)

    def ask_inspection(
        self,
        turns: Sequence[QueryTurn | dict[str, Any] | str],
        engineer: EngineerIdentity | dict[str, Any],
        as_of_iso: str,
        trace_id: str | None = None,
        bm25_scale: float = 1.0,
        dense_scale: float = 1.0,
    ) -> PipelineAuditReceipt:
        """Execute full pre-filtered conversational bridge RAG and persist an audit receipt."""
        resolved_query = self.resolver.resolve_dialogue(turns)
        # One read-transaction snapshot for epoch versions + clauses + ACL rules so a
        # concurrent ledger commit can never mix a recorded epoch version with evidence
        # from a different generation (receipt version == actual cited content).
        snapshot = self.store.load_ledger_snapshot()
        m_state = snapshot["manual"]
        a_state = snapshot["acl"]
        snap = LedgerSnapshotState(
            manual_version=int(m_state["version"]),
            manual_epoch_hash=str(m_state["epoch_hash"]),
            acl_version=int(a_state["version"]),
            acl_epoch_hash=str(a_state["epoch_hash"]),
            clause_count=len(snapshot["clauses"]),
            acl_rule_count=len(snapshot["rules"]),
        )
        raw_clauses = snapshot["clauses"]
        raw_rules = snapshot["rules"]

        candidate_targets = sorted(
            {(str(c.get("section_code", "*")), str(c.get("contract_lot", "*"))) for c in raw_clauses}
        )
        acl_decision = self.acl.evaluate_access(
            identity=engineer,
            rules=raw_rules,
            candidate_targets=candidate_targets,
            acl_epoch_hash=snap.acl_epoch_hash,
            as_of_iso=as_of_iso,
        )
        epoch_report = self.pruner.prune_for_timestamp(
            clauses=raw_clauses,
            as_of_iso=as_of_iso,
            manual_epoch_hash=snap.manual_epoch_hash,
            manual_epoch_version=snap.manual_version,
        )
        retrieval_report = self.retriever.retrieve(
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            epoch_report=epoch_report,
            bm25_scale=bm25_scale,
            dense_scale=dense_scale,
        )
        work_order = self.verifier.verify_and_build_order(
            resolved_query=resolved_query,
            retrieval_report=retrieval_report,
        )
        eff_trace = trace_id or (
            "TRC-"
            + compute_config_hash(
                {
                    "engineer": acl_decision.engineer_id,
                    "as_of": as_of_iso,
                    "query": resolved_query.raw_latest_text,
                }
            )[:10].upper()
        )
        return self.receipts.record_pipeline_receipt(
            trace_id=eff_trace,
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            epoch_report=epoch_report,
            retrieval_report=retrieval_report,
            work_order=work_order,
        )

    def publish_clauses(
        self,
        expected_version: int,
        clauses: Sequence[dict[str, Any]],
        actor: str = "manual_editor",
        reason: str = "publish_revision",
    ) -> LedgerMutationReceipt:
        return self.ledger.publish_manual_clauses(
            expected_version=expected_version,
            clauses=clauses,
            actor=actor,
            reason=reason,
        )

    def revoke_clause(
        self,
        expected_version: int,
        clause_id: str,
        effective_to: str,
        actor: str = "safety_director",
        reason: str = "clause_abolished",
    ) -> LedgerMutationReceipt:
        return self.ledger.revoke_manual_clause(
            expected_version=expected_version,
            clause_id=clause_id,
            effective_to=effective_to,
            actor=actor,
            reason=reason,
        )

    def update_acl(
        self,
        expected_version: int,
        rules: Sequence[dict[str, Any]],
        actor: str = "acl_admin",
        reason: str = "acl_update",
    ) -> LedgerMutationReceipt:
        return self.ledger.update_acl_rules(
            expected_version=expected_version,
            rules=rules,
            actor=actor,
            reason=reason,
        )

    # ------------------------------------------------------------------ #
    # Repeal orders (废止单补录/撤回) and prior-work-order review queue
    # ------------------------------------------------------------------ #

    def record_repeal_order(
        self,
        order: RepealOrder | dict[str, Any],
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        """Back-fill a repeal order; identical retries take effect exactly once."""
        return self.ledger.record_repeal_order(order, expected_version=expected_version)

    def backfill_repeal_order(
        self,
        order: RepealOrder | dict[str, Any],
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        return self.ledger.backfill_repeal_order(order, expected_version=expected_version)

    def withdraw_repeal_order(
        self,
        order_id: str,
        actor: str = "safety_director",
        reason: str = "repeal_order_withdrawn",
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        """Withdraw a repeal order; the review queue recomputes from effective regulations."""
        return self.ledger.withdraw_repeal_order(
            order_id, actor=actor, reason=reason, expected_version=expected_version
        )

    def list_repeal_orders(self, status: str | None = None) -> list[RepealOrder]:
        return self.ledger.list_repeal_orders(status=status)

    def get_repeal_order(self, order_id: str) -> RepealOrder | None:
        return self.ledger.get_repeal_order(order_id)

    def review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
    ) -> ReviewQueueReport:
        """Adjudicate which historical disposition work orders need re-review."""
        return self.ledger.build_review_queue(
            include_subsequent=include_subsequent, limit=limit
        )

    def build_review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
        now_iso: str | None = None,
    ) -> ReviewQueueReport:
        return self.ledger.build_review_queue(
            include_subsequent=include_subsequent, limit=limit, now_iso=now_iso
        )

    def list_review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
    ) -> ReviewQueueReport:
        return self.ledger.list_review_queue(include_subsequent=include_subsequent, limit=limit)

    def adjudicate_review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
        now_iso: str | None = None,
    ) -> ReviewQueueReport:
        return self.ledger.adjudicate_review_queue(
            include_subsequent=include_subsequent, limit=limit, now_iso=now_iso
        )

    def list_review_required_work_orders(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self.ledger.list_review_required_work_orders(
            include_subsequent=include_subsequent, limit=limit
        )

    def reconcile_snapshot(self, limit: int = 100) -> dict[str, Any]:
        """Reconcile receipts together with the derived repeal review queue."""
        report = self.receipts.reconcile_receipts(limit=limit)
        return report.to_dict()

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        """Retrieve an original issuance record (receipt/work-order) for traceability."""
        return self.store.get_receipt(receipt_id)

    def verify_receipt_evidence(self, receipt: dict[str, Any] | str) -> dict[str, Any]:
        return self.ledger.verify_receipt_evidence(receipt)

    def reproduce_receipt_judgment(self, receipt: dict[str, Any] | str) -> dict[str, Any]:
        """Reproduce the then-judgment basis for shift handover."""
        return self.ledger.reproduce_receipt_judgment(receipt)

    def run_demo_suite(self, data_dir: str | Path | None = None) -> dict[str, Any]:
        """Run realistic multi-turn bridge engineer cases from sample_data/ and summarize receipts."""
        base = Path(data_dir) if data_dir is not None else self.data_dir
        dialog_file = base / "engineer_dialog_cases.json"
        if not dialog_file.is_file():
            return {"cases": [], "reconcile": self.receipts.reconcile_receipts().to_dict()}

        payload = json.loads(dialog_file.read_text(encoding="utf-8"))
        results: list[dict[str, Any]] = []
        for case in payload.get("cases", []):
            receipt = self.ask_inspection(
                turns=case["turns"],
                engineer=case["engineer"],
                as_of_iso=case["as_of_iso"],
                trace_id=case.get("case_id"),
            )
            results.append(
                {
                    "case_id": case["case_id"],
                    "expected_verdict": case.get("expected_verdict"),
                    "actual_verdict": receipt.verdict,
                    "reason_code": receipt.reason_code,
                    "severity": receipt.work_order.get("severity"),
                    "citations": [
                        c["clause_id"] for c in receipt.work_order.get("grounded_citations", [])
                    ],
                }
            )
        return {
            "mode": "demo",
            "state": self.ledger.snapshot_state().to_dict(),
            "cases_run": len(results),
            "results": results,
            "reconcile": self.receipts.reconcile_receipts().to_dict(),
        }

    def run_degraded_suite(self) -> dict[str, Any]:
        """Exercise boundary, stale-version, extreme-logit, scaling, and invalidation paths."""
        # 1. NFKC + emoji + full-width unit exact raw offset verification
        dirty_text = "⚠️北塔N12斜拉索实测索力偏差１４．２％，护套渗水e\u0301"
        resolved = self.resolver.resolve_dialogue([dirty_text])
        offset_ok = self.verifier.check_query_offsets(resolved)

        # 2. Extreme logits +/-500 LogSumExp stability
        lse_val = self.retriever.compute_logsumexp([500.0, -500.0, 498.0])
        softmax_vals = self.retriever.compute_softmax([500.0, 498.0, -500.0], temperature=1.5)

        # 3. Optimistic concurrency stale-version rejection
        snap = self.ledger.snapshot_state()
        stale_rejected = False
        try:
            self.revoke_clause(
                expected_version=max(0, snap.manual_version - 1) if snap.manual_version > 0 else 999,
                clause_id="MC-CABLE-TENSION-V1",
                effective_to="2026-06-01T00:00:00Z",
            )
        except StaleVersionError:
            stale_rejected = True

        # 4. 100x BM25 raw score scaling invariance
        eng = {
            "engineer_id": "ENG-NORTH-01",
            "role": "senior_inspector",
            "assigned_sections": ["SEC-NORTH-TOWER"],
            "assigned_lots": ["LOT-A1"],
        }
        r_base = self.ask_inspection(
            turns=["北塔斜拉索索力偏差14.2%，如何处置？"],
            engineer=eng,
            as_of_iso="2026-07-01T08:00:00+08:00",
            trace_id="DEGRADED-SCALE-1X",
            bm25_scale=1.0,
        )
        r_scaled = self.ask_inspection(
            turns=["北塔斜拉索索力偏差14.2%，如何处置？"],
            engineer=eng,
            as_of_iso="2026-07-01T08:00:00+08:00",
            trace_id="DEGRADED-SCALE-100X",
            bm25_scale=100.0,
        )
        top_1x = [c["clause_id"] for c in r_base.work_order.get("grounded_citations", [])]
        top_100x = [c["clause_id"] for c in r_scaled.work_order.get("grounded_citations", [])]

        # 5. OOD rejection check
        r_ood = self.ask_inspection(
            turns=["如何申报个人所得税专项附加扣除？"],
            engineer=eng,
            as_of_iso="2026-07-01T08:00:00+08:00",
            trace_id="DEGRADED-OOD",
        )

        # 6. Cache invalidation via live ACL epoch mutation
        new_rule = {
            "rule_id": "ACL-DEGRADED-TEMP-DENY",
            "role": "senior_inspector",
            "section_code": "SEC-CLASSIFIED-FENDER",
            "contract_lot": "LOT-S0",
            "effect": "DENY",
            "priority_tier": 99,
            "policy_version": snap.acl_version + 1,
            "reason": "Degraded probe temporary lock",
        }
        mut = self.update_acl(expected_version=snap.acl_version, rules=[new_rule], actor="degraded_cli")

        return {
            "mode": "degraded",
            "offset_alignment_ok": offset_ok,
            "extreme_logsumexp": round(lse_val, 6),
            "extreme_softmax_sum": round(sum(softmax_vals), 6),
            "stale_version_rejected": stale_rejected,
            "bm25_100x_rank_invariant": top_1x == top_100x,
            "ood_verdict": r_ood.verdict,
            "ood_reason_code": r_ood.reason_code,
            "acl_mutation_invalidated": mut.invalidated_caches,
            "reconcile": self.receipts.reconcile_receipts().to_dict(),
        }
