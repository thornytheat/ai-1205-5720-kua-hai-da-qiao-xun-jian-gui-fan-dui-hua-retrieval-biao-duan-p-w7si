"""Service facade for WAL ledger mutations and downstream cache invalidation propagation."""

from __future__ import annotations

from typing import Any, Sequence

from bridge_inspect_rag.bridge_section_acl.contracts import AclRule
from bridge_inspect_rag.bridge_section_acl.service import BridgeSectionAclService
from bridge_inspect_rag.core import BridgeSQLiteStore
from bridge_inspect_rag.inspect_rag_receipt.service import InspectRagReceiptService
from bridge_inspect_rag.manual_epoch_pruner.contracts import ManualClauseRecord
from bridge_inspect_rag.manual_epoch_pruner.service import ManualEpochPrunerService
from bridge_inspect_rag.span_hybrid_retriever.service import SpanHybridRetrieverService

from .contracts import LedgerMutationReceipt, LedgerSnapshotState
from .doc_epoch_wal import (
    ACL_DOMAIN_KEY,
    MANUAL_DOMAIN_KEY,
    commit_acl_rules,
    commit_clause_revocation,
    commit_manual_clauses,
)
from .repeal_contracts import RepealMutationReceipt, RepealOrder, ReviewQueueReport
from .repeal_wal import (
    EVENT_RECORD_REPEAL_ORDER,
    EVENT_WITHDRAW_REPEAL_ORDER,
    coerce_repeal_order,
    get_repeal_order,
    list_repeal_orders,
    record_repeal_order_commit,
    withdraw_repeal_order_commit,
)
from .review_queue import adjudicate_review_queue, reproduce_receipt_judgment, verify_receipt_evidence


class BridgeDocLedgerService:
    """Manages optimistic WAL manual/ACL commits and propagates cache invalidation."""

    def __init__(
        self,
        store: BridgeSQLiteStore,
        acl_service: BridgeSectionAclService | None = None,
        pruner_service: ManualEpochPrunerService | None = None,
        retriever_service: SpanHybridRetrieverService | None = None,
        receipt_service: InspectRagReceiptService | None = None,
    ) -> None:
        self.store = store
        self.acl_service = acl_service
        self.pruner_service = pruner_service
        self.retriever_service = retriever_service
        self.receipt_service = receipt_service

    def snapshot_state(self) -> LedgerSnapshotState:
        """Return current version and epoch hashes for manuals and ACL rules."""
        m_state = self.store.get_epoch_state(MANUAL_DOMAIN_KEY)
        a_state = self.store.get_epoch_state(ACL_DOMAIN_KEY)
        return LedgerSnapshotState(
            manual_version=m_state["version"],
            manual_epoch_hash=m_state["epoch_hash"],
            acl_version=a_state["version"],
            acl_epoch_hash=a_state["epoch_hash"],
            clause_count=len(self.store.list_manual_clauses()),
            acl_rule_count=len(self.store.list_acl_rules()),
        )

    def _propagate_invalidation(
        self,
        event_type: str,
        domain_key: str,
        old_version: int,
        new_version: int,
        epoch_hash: str,
    ) -> tuple[dict[str, int], str]:
        invalidated: dict[str, int] = {}
        if domain_key == ACL_DOMAIN_KEY and self.acl_service is not None:
            invalidated["bridge_section_acl"] = self.acl_service.invalidate_cache(event_type)
        if domain_key == MANUAL_DOMAIN_KEY and self.pruner_service is not None:
            invalidated["manual_epoch_pruner"] = self.pruner_service.invalidate_cache(event_type)
        if self.retriever_service is not None:
            invalidated["span_hybrid_retriever"] = self.retriever_service.invalidate_cache(event_type)

        audit_event_id = ""
        if self.receipt_service is not None:
            rec = self.receipt_service.record_ledger_audit(
                event_type=event_type,
                domain_key=domain_key,
                old_version=old_version,
                new_version=new_version,
                epoch_hash=epoch_hash,
                invalidated_modules=sorted(invalidated.keys()),
            )
            audit_event_id = rec.event_id
        return invalidated, audit_event_id

    def publish_manual_clauses(
        self,
        expected_version: int,
        clauses: Sequence[ManualClauseRecord | dict[str, Any]],
        actor: str = "manual_editor",
        reason: str = "publish_new_epoch",
    ) -> LedgerMutationReceipt:
        """Publish new or updated manual clauses and invalidate pruner + retriever caches."""
        prev_ver, new_ver, epoch_hash, affected = commit_manual_clauses(
            store=self.store,
            expected_version=expected_version,
            clauses=clauses,
            actor=actor,
            reason=reason,
        )
        invalidated, audit_id = self._propagate_invalidation(
            "PUBLISH_MANUAL_CLAUSES",
            MANUAL_DOMAIN_KEY,
            prev_ver,
            new_ver,
            epoch_hash,
        )
        return LedgerMutationReceipt(
            event_type="PUBLISH_MANUAL_CLAUSES",
            domain_key=MANUAL_DOMAIN_KEY,
            previous_version=prev_ver,
            new_version=new_ver,
            epoch_hash=epoch_hash,
            affected_ids=affected,
            invalidated_caches=invalidated,
            audit_event_id=audit_id,
        )

    def revoke_manual_clause(
        self,
        expected_version: int,
        clause_id: str,
        effective_to: str,
        actor: str = "safety_director",
        reason: str = "clause_abolished",
    ) -> LedgerMutationReceipt:
        """Abolish an existing clause at effective_to and invalidate downstream caches."""
        prev_ver, new_ver, epoch_hash = commit_clause_revocation(
            store=self.store,
            expected_version=expected_version,
            clause_id=clause_id,
            effective_to=effective_to,
            actor=actor,
            reason=reason,
        )
        invalidated, audit_id = self._propagate_invalidation(
            "REVOKE_MANUAL_CLAUSE",
            MANUAL_DOMAIN_KEY,
            prev_ver,
            new_ver,
            epoch_hash,
        )
        return LedgerMutationReceipt(
            event_type="REVOKE_MANUAL_CLAUSE",
            domain_key=MANUAL_DOMAIN_KEY,
            previous_version=prev_ver,
            new_version=new_ver,
            epoch_hash=epoch_hash,
            affected_ids=[clause_id],
            invalidated_caches=invalidated,
            audit_event_id=audit_id,
        )

    def update_acl_rules(
        self,
        expected_version: int,
        rules: Sequence[AclRule | dict[str, Any]],
        actor: str = "acl_admin",
        reason: str = "section_acl_change",
    ) -> LedgerMutationReceipt:
        """Update bridge-section ACL rules and invalidate ACL + retriever caches."""
        prev_ver, new_ver, epoch_hash, affected = commit_acl_rules(
            store=self.store,
            expected_version=expected_version,
            rules=rules,
            actor=actor,
            reason=reason,
        )
        invalidated, audit_id = self._propagate_invalidation(
            "UPDATE_ACL_RULES",
            ACL_DOMAIN_KEY,
            prev_ver,
            new_ver,
            epoch_hash,
        )
        return LedgerMutationReceipt(
            event_type="UPDATE_ACL_RULES",
            domain_key=ACL_DOMAIN_KEY,
            previous_version=prev_ver,
            new_version=new_ver,
            epoch_hash=epoch_hash,
            affected_ids=affected,
            invalidated_caches=invalidated,
            audit_event_id=audit_id,
        )

    # ------------------------------------------------------------------ #
    # Back-filled repeal orders (废止单) and prior-work-order review queue
    # ------------------------------------------------------------------ #

    def record_repeal_order(
        self,
        order: RepealOrder | dict[str, Any],
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        """Record (补录) a repeal order atomically and idempotently by ``order_id``.

        A repeated identical submission is a no-op replay: the epoch version, hash and
        ledger event are unchanged and the cached invalidation propagation is skipped.
        """
        normalized = coerce_repeal_order(order)
        stored, prev_ver, new_ver, epoch_hash, replay = record_repeal_order_commit(
            store=self.store,
            order=normalized,
            expected_version=expected_version,
        )
        if replay:
            return RepealMutationReceipt(
                event_type=EVENT_RECORD_REPEAL_ORDER,
                domain_key=MANUAL_DOMAIN_KEY,
                previous_version=prev_ver,
                new_version=new_ver,
                epoch_hash=epoch_hash,
                order_id=stored.order_id,
                order_status=stored.status,
                idempotent_replay=True,
                affected_ids=list(stored.clause_ids),
                invalidated_caches={},
                audit_event_id="",
                repeal_order=stored.to_dict(),
            )

        invalidated, audit_id = self._propagate_invalidation(
            EVENT_RECORD_REPEAL_ORDER,
            MANUAL_DOMAIN_KEY,
            prev_ver,
            new_ver,
            epoch_hash,
        )
        return RepealMutationReceipt(
            event_type=EVENT_RECORD_REPEAL_ORDER,
            domain_key=MANUAL_DOMAIN_KEY,
            previous_version=prev_ver,
            new_version=new_ver,
            epoch_hash=epoch_hash,
            order_id=stored.order_id,
            order_status=stored.status,
            idempotent_replay=False,
            affected_ids=list(stored.clause_ids),
            invalidated_caches=invalidated,
            audit_event_id=audit_id,
            repeal_order=stored.to_dict(),
        )

    # Ergonomic aliases for callers using the domain's other Chinese/English spellings.
    def backfill_repeal_order(self, order: RepealOrder | dict[str, Any], expected_version: int | None = None) -> RepealMutationReceipt:
        return self.record_repeal_order(order, expected_version=expected_version)

    def submit_repeal_order(self, order: RepealOrder | dict[str, Any], expected_version: int | None = None) -> RepealMutationReceipt:
        return self.record_repeal_order(order, expected_version=expected_version)

    def create_abolition_order(self, order: RepealOrder | dict[str, Any], expected_version: int | None = None) -> RepealMutationReceipt:
        return self.record_repeal_order(order, expected_version=expected_version)

    def withdraw_repeal_order(
        self,
        order_id: str,
        actor: str = "safety_director",
        reason: str = "repeal_order_withdrawn",
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        """Withdraw (撤回) a repeal order; targeted clauses return to their prior basis."""
        stored, prev_ver, new_ver, epoch_hash, already = withdraw_repeal_order_commit(
            store=self.store,
            order_id=str(order_id),
            actor=actor,
            reason=reason,
            expected_version=expected_version,
        )
        if already:
            return RepealMutationReceipt(
                event_type=EVENT_WITHDRAW_REPEAL_ORDER,
                domain_key=MANUAL_DOMAIN_KEY,
                previous_version=prev_ver,
                new_version=new_ver,
                epoch_hash=epoch_hash,
                order_id=stored.order_id,
                order_status=stored.status,
                idempotent_replay=True,
                affected_ids=list(stored.clause_ids),
                invalidated_caches={},
                audit_event_id="",
                repeal_order=stored.to_dict(),
            )

        invalidated, audit_id = self._propagate_invalidation(
            EVENT_WITHDRAW_REPEAL_ORDER,
            MANUAL_DOMAIN_KEY,
            prev_ver,
            new_ver,
            epoch_hash,
        )
        return RepealMutationReceipt(
            event_type=EVENT_WITHDRAW_REPEAL_ORDER,
            domain_key=MANUAL_DOMAIN_KEY,
            previous_version=prev_ver,
            new_version=new_ver,
            epoch_hash=epoch_hash,
            order_id=stored.order_id,
            order_status=stored.status,
            idempotent_replay=False,
            affected_ids=list(stored.clause_ids),
            invalidated_caches=invalidated,
            audit_event_id=audit_id,
            repeal_order=stored.to_dict(),
        )

    def revoke_repeal_order(
        self,
        order_id: str,
        actor: str = "safety_director",
        reason: str = "repeal_order_withdrawn",
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        return self.withdraw_repeal_order(order_id, actor=actor, reason=reason, expected_version=expected_version)

    def cancel_repeal_order(
        self,
        order_id: str,
        actor: str = "safety_director",
        reason: str = "repeal_order_cancelled",
        expected_version: int | None = None,
    ) -> RepealMutationReceipt:
        return self.withdraw_repeal_order(order_id, actor=actor, reason=reason, expected_version=expected_version)

    def list_repeal_orders(self, status: str | None = None) -> list[RepealOrder]:
        return list_repeal_orders(self.store, status=status)

    def get_repeal_order(self, order_id: str) -> RepealOrder | None:
        return get_repeal_order(self.store, str(order_id))

    def build_review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
        now_iso: str | None = None,
    ) -> ReviewQueueReport:
        """Adjudicate and return the list of historical work orders needing re-review."""
        return adjudicate_review_queue(
            self.store,
            include_subsequent=include_subsequent,
            limit=limit,
            now_iso=now_iso,
        )

    def review_queue(self, include_subsequent: bool = False, limit: int = 200) -> ReviewQueueReport:
        return self.build_review_queue(include_subsequent=include_subsequent, limit=limit)

    def list_review_queue(self, include_subsequent: bool = False, limit: int = 200) -> ReviewQueueReport:
        return self.build_review_queue(include_subsequent=include_subsequent, limit=limit)

    def get_review_queue(self, include_subsequent: bool = False, limit: int = 200) -> ReviewQueueReport:
        return self.build_review_queue(include_subsequent=include_subsequent, limit=limit)

    def adjudicate_review_queue(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
        now_iso: str | None = None,
    ) -> ReviewQueueReport:
        """Alias matching the domain adjudication function name."""
        return self.build_review_queue(
            include_subsequent=include_subsequent, limit=limit, now_iso=now_iso
        )

    def list_review_required_work_orders(
        self,
        include_subsequent: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Return just the adjudicated needs-review work-order items as dicts."""
        return [item.to_dict() for item in self.build_review_queue(
            include_subsequent=include_subsequent, limit=limit
        ).items]

    def verify_receipt_evidence(self, receipt: dict[str, Any] | str) -> dict[str, Any]:
        """Check a receipt's recorded epoch version against its actual citation evidence."""
        if isinstance(receipt, str):
            loaded = self.store.get_receipt(receipt)
            if loaded is None:
                from bridge_inspect_rag.core import ReceiptNotFoundError

                raise ReceiptNotFoundError(receipt)
            receipt = loaded
        return verify_receipt_evidence(self.store, receipt)

    def reproduce_receipt_judgment(self, receipt: dict[str, Any] | str) -> dict[str, Any]:
        """Reproduce the then-judgment basis for handover (交班复现)."""
        if isinstance(receipt, str):
            loaded = self.store.get_receipt(receipt)
            if loaded is None:
                from bridge_inspect_rag.core import ReceiptNotFoundError

                raise ReceiptNotFoundError(receipt)
            receipt = loaded
        return reproduce_receipt_judgment(self.store, receipt)

    def bootstrap_from_data(
        self,
        clauses: Sequence[ManualClauseRecord | dict[str, Any]],
        rules: Sequence[AclRule | dict[str, Any]],
    ) -> LedgerSnapshotState:
        """Seed SQLite ledger idempotently if empty (version == 0)."""
        snap = self.snapshot_state()
        if snap.manual_version == 0 and clauses:
            self.publish_manual_clauses(
                expected_version=0,
                clauses=clauses,
                actor="bootstrap",
                reason="seed_initial_manuals",
            )
        snap = self.snapshot_state()
        if snap.acl_version == 0 and rules:
            self.update_acl_rules(
                expected_version=0,
                rules=rules,
                actor="bootstrap",
                reason="seed_initial_acl",
            )
        return self.snapshot_state()
