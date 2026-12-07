"""Feature tests: back-filled repeal orders (废止单), review adjudication, idempotency,
withdrawal recomputation, and concurrent receipt-version/evidence consistency."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bridge_inspect_rag.cli import main as cli_main
from bridge_inspect_rag.core import BridgeSQLiteStore, RepealOrderConflictError, RepealOrderNotFoundError
from bridge_inspect_rag.pipeline import BridgeInspectionPipeline
from bridge_inspect_rag.server import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DATA = PROJECT_ROOT / "sample_data"
POLICY_CFG = PROJECT_ROOT / "configs" / "bridge_rag_policy.json"

ENG_NORTH = {
    "engineer_id": "ENG-REVIEW-01",
    "role": "senior_inspector",
    "assigned_sections": ["SEC-NORTH-TOWER"],
    "assigned_lots": ["LOT-A1"],
}

CABLE_QUERY = "北塔斜拉索索力偏差11.0%，如何处置？"
TARGET_CLAUSE = "MC-CABLE-TENSION-V2"
BACKDATED_AT = "2026-06-15T00:00:00Z"
ISSUE_AS_OF_AFTER = "2026-07-01T00:00:00Z"
ISSUE_AS_OF_BEFORE = "2026-06-10T00:00:00Z"


class TestRepealReviewQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "repeal_review.sqlite3"
        self.pipeline = BridgeInspectionPipeline(
            db_path=self.db_path,
            config_path=POLICY_CFG,
            data_dir=SAMPLE_DATA,
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _issue(self, trace_id: str, as_of: str = ISSUE_AS_OF_AFTER, query: str = CABLE_QUERY):
        return self.pipeline.ask_inspection(
            turns=[query],
            engineer=ENG_NORTH,
            as_of_iso=as_of,
            trace_id=trace_id,
        )

    def _record_backdated_repeal(self, order_id: str = "REP-2026-001", invalidated_at: str = BACKDATED_AT):
        return self.pipeline.record_repeal_order(
            {
                "order_id": order_id,
                "clause_ids": [TARGET_CLAUSE],
                "invalidated_at": invalidated_at,
                "actor": "safety_director",
                "reason": "补录废止单：北塔索力V2倒填失效",
            }
        )

    # ------------------------------------------------------------------ #
    # 1. Back-filled repeal yields the needs-review list in queue + reconcile
    # ------------------------------------------------------------------ #

    def test_backdated_repeal_flags_prior_work_order_with_critical_reason(self) -> None:
        receipt = self._issue("TRC-REVIEW-001")
        self.assertEqual(receipt.verdict, "ISSUED")
        self.assertIn(TARGET_CLAUSE, receipt.work_order["grounded_citations"][0]["clause_id"])
        self.assertGreaterEqual(receipt.manual_epoch_version, 1)

        mut = self._record_backdated_repeal()
        self.assertEqual(mut.event_type, "RECORD_REPEAL_ORDER")
        self.assertFalse(mut.idempotent_replay)
        self.assertEqual(mut.order_status, "APPLIED")
        # Seed epoch is 1; the repeal commit advances the manual epoch exactly once.
        self.assertEqual(mut.previous_version, 1)
        self.assertEqual(mut.new_version, 2)
        # The preceding ask warmed pruner + retriever caches; the repeal propagates invalidation.
        self.assertGreaterEqual(mut.invalidated_caches.get("manual_epoch_pruner", 0), 1)
        self.assertGreaterEqual(mut.invalidated_caches.get("span_hybrid_retriever", 0), 1)
        self.assertEqual(self.pipeline.pruner.cache_stats()["cached_prune_reports"], 0)
        self.assertEqual(self.pipeline.retriever.cache_stats()["cached_indices"], 0)

        queue = self.pipeline.review_queue()
        self.assertEqual(queue.active_repeal_orders, 1)
        self.assertEqual(queue.review_required_count, 1)
        self.assertEqual(queue.critical_count, 1)
        item = queue.items[0]
        self.assertEqual(item.trace_id, "TRC-REVIEW-001")
        self.assertEqual(item.receipt_id, receipt.receipt_id)
        self.assertEqual(item.work_order_id, receipt.work_order["work_order_id"])
        self.assertTrue(item.needs_review)
        self.assertEqual(item.priority, "CRITICAL")
        self.assertIn("REPEAL_BACKDATED_BEFORE_ISSUANCE", item.review_reason_codes)

        cite_review = next(c for c in item.citation_reviews if c["clause_id"] == TARGET_CLAUSE)
        self.assertTrue(cite_review["backdated_before_issuance"])
        self.assertEqual(cite_review["relation"], "BACKDATED_REPEAL_INVALID_BASIS_AT_ISSUANCE")
        self.assertEqual(cite_review["invalidated_at"], BACKDATED_AT)
        # Handover reproduction: the pinned issuance epoch snapshot still proves the then-judgment.
        self.assertTrue(item.reproduction["evidence"]["evidence_consistent"])
        self.assertTrue(item.reproduction["judgment_reproducible"])
        self.assertTrue(item.reproduction["basis_checks"][0]["effective_at_issuance_in_recorded_epoch"])

        # Reconciliation (对账) embeds the same review list.
        report = self.pipeline.receipts.reconcile_receipts().to_dict()
        self.assertEqual(report["abolished_citation_leaks"], [])
        self.assertEqual(report["review_queue"]["review_required_count"], 1)
        self.assertEqual(
            report["review_queue"]["items"][0]["receipt_id"], receipt.receipt_id
        )

        # The original issuance record remains fully queryable.
        fetched = self.pipeline.get_receipt(receipt.receipt_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["trace_id"], "TRC-REVIEW-001")
        self.assertEqual(fetched["work_order"]["work_order_id"], receipt.work_order["work_order_id"])
        self.assertEqual(fetched["manual_epoch_version"], receipt.manual_epoch_version)

    # ------------------------------------------------------------------ #
    # 2. Date comparison adjudicates exactly the work orders after the back-date
    # ------------------------------------------------------------------ #

    def test_only_work_orders_issued_after_backdated_invalidation_are_flagged(self) -> None:
        # WO before the repeal's back-dated invalidation: basis was valid at issuance.
        r_before = self._issue("TRC-BEFORE-DATE", as_of=ISSUE_AS_OF_BEFORE)
        # WO after the back-dated invalidation: basis was already lost at issuance.
        r_after = self._issue("TRC-AFTER-DATE", as_of=ISSUE_AS_OF_AFTER)
        self.assertEqual(r_before.verdict, "ISSUED")
        self.assertEqual(r_after.verdict, "ISSUED")

        # Repeal effective 2026-06-20 (between the two judgment timestamps).
        self._record_backdated_repeal(order_id="REP-DATE-CONTROL", invalidated_at="2026-06-20T00:00:00Z")

        queue = self.pipeline.review_queue()
        flagged_traces = {item.trace_id for item in queue.items}
        self.assertEqual(flagged_traces, {"TRC-AFTER-DATE"})
        self.assertNotIn("TRC-BEFORE-DATE", flagged_traces)

        before_item_repro = self.pipeline.ledger.reproduce_receipt_judgment(r_before.receipt_id)
        self.assertTrue(before_item_repro["judgment_reproducible"])

        # Opt-in view also reports the merely-subsequently-abolished case, but the
        # default retroactive queue keeps the precise adjudication.
        queue_all = self.pipeline.review_queue(include_subsequent=True)
        all_traces = {item.trace_id for item in queue_all.items}
        self.assertIn("TRC-AFTER-DATE", all_traces)

    # ------------------------------------------------------------------ #
    # 3. Same repeal order retry takes effect exactly once (sequential + concurrent)
    # ------------------------------------------------------------------ #

    def test_identical_retry_is_idempotent_single_effect(self) -> None:
        self._issue("TRC-IDEM-001")
        payload = {
            "order_id": "REP-IDEM-001",
            "clause_ids": [TARGET_CLAUSE],
            "invalidated_at": BACKDATED_AT,
            "actor": "director",
            "reason": "retry test",
        }
        first = self.pipeline.record_repeal_order(payload)
        second = self.pipeline.record_repeal_order(dict(payload))
        third = self.pipeline.ledger.record_repeal_order(
            {"order_id": "REP-IDEM-001", "clause_id": TARGET_CLAUSE, "effective_to": BACKDATED_AT}
        )
        self.assertFalse(first.idempotent_replay)
        self.assertTrue(second.idempotent_replay)
        self.assertTrue(third.idempotent_replay)
        self.assertEqual(first.new_version, 2)
        self.assertEqual(second.new_version, 2)
        self.assertEqual(third.new_version, 2)

        events = self.pipeline.store.list_ledger_events(limit=100)
        repeal_events = [
            e
            for e in events
            if e["event_type"] == "RECORD_REPEAL_ORDER"
            and e["detail"].get("order_id") == "REP-IDEM-001"
        ]
        self.assertEqual(len(repeal_events), 1)
        self.assertEqual(self.pipeline.ledger.snapshot_state().manual_version, 2)

        # Different content under the same order id is a conflict, not a second effect.
        with self.assertRaises(RepealOrderConflictError):
            self.pipeline.record_repeal_order(
                {
                    "order_id": "REP-IDEM-001",
                    "clause_ids": [TARGET_CLAUSE],
                    "invalidated_at": "2026-08-01T00:00:00Z",
                }
            )
        self.assertEqual(self.pipeline.ledger.snapshot_state().manual_version, 2)

    def test_concurrent_same_order_submission_applies_once(self) -> None:
        self._issue("TRC-CONC-IDEM")
        payload = {
            "order_id": "REP-CONC-IDEM",
            "clause_ids": [TARGET_CLAUSE],
            "invalidated_at": BACKDATED_AT,
        }
        results: list[object] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def submit() -> object:
            barrier.wait()
            try:
                return self.pipeline.record_repeal_order(dict(payload))
            except BaseException as exc:  # noqa: BLE001 - collect for assertion
                errors.append(exc)
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [r for r in pool.map(lambda _: submit(), range(8)) if r is not None]

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        applied = [r for r in results if not r.idempotent_replay]
        replays = [r for r in results if r.idempotent_replay]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(replays), 7)
        self.assertTrue(all(r.new_version == 2 for r in results))

        events = self.pipeline.store.list_ledger_events(limit=200)
        repeal_events = [
            e
            for e in events
            if e["event_type"] == "RECORD_REPEAL_ORDER"
            and e["detail"].get("order_id") == "REP-CONC-IDEM"
        ]
        self.assertEqual(len(repeal_events), 1)
        order = self.pipeline.get_repeal_order("REP-CONC-IDEM")
        self.assertIsNotNone(order)
        self.assertEqual(order.status, "APPLIED")

    # ------------------------------------------------------------------ #
    # 4. Withdrawal recomputes the queue against effective regulations; records persist
    # ------------------------------------------------------------------ #

    def test_withdraw_repeal_clears_queue_but_keeps_issuance_records(self) -> None:
        receipt = self._issue("TRC-WITHDRAW-001")
        apply_mut = self._record_backdated_repeal("REP-WITHDRAW-001")
        self.assertEqual(self.pipeline.review_queue().review_required_count, 1)

        withdraw_mut = self.pipeline.withdraw_repeal_order(
            "REP-WITHDRAW-001", actor="safety_director", reason="废止单撤回：依据恢复"
        )
        self.assertEqual(withdraw_mut.event_type, "WITHDRAW_REPEAL_ORDER")
        self.assertFalse(withdraw_mut.idempotent_replay)
        self.assertEqual(withdraw_mut.order_status, "WITHDRAWN")
        self.assertEqual(withdraw_mut.previous_version, apply_mut.new_version)
        self.assertEqual(withdraw_mut.new_version, apply_mut.new_version + 1)

        # Clause basis restored to its pre-repeal state.
        clause = next(c for c in self.pipeline.store.list_manual_clauses() if c["clause_id"] == TARGET_CLAUSE)
        self.assertEqual(clause["status"], "ACTIVE")
        self.assertIsNone(clause["effective_to"])

        # Queue follows the actually effective regulation: the old WO is no longer flagged.
        queue = self.pipeline.review_queue()
        self.assertEqual(queue.active_repeal_orders, 0)
        self.assertEqual(queue.withdrawn_repeal_orders, 1)
        self.assertEqual(queue.review_required_count, 0)
        self.assertEqual(queue.items, [])

        # Original签发记录 remains回查able via receipts list and direct lookup.
        recent = self.pipeline.receipts.list_recent_receipts(limit=20)
        self.assertTrue(any(r["receipt_id"] == receipt.receipt_id for r in recent))
        fetched = self.pipeline.get_receipt(receipt.receipt_id)
        self.assertEqual(fetched["trace_id"], "TRC-WITHDRAW-001")
        self.assertEqual(
            fetched["work_order"]["grounded_citations"][0]["clause_id"], TARGET_CLAUSE
        )

        # Withdrawal is itself idempotent.
        again = self.pipeline.withdraw_repeal_order("REP-WITHDRAW-001")
        self.assertTrue(again.idempotent_replay)
        self.assertEqual(again.new_version, withdraw_mut.new_version)

        with self.assertRaises(RepealOrderNotFoundError):
            self.pipeline.withdraw_repeal_order("REP-DOES-NOT-EXIST")

    def test_overlapping_repeal_orders_withdraw_independently(self) -> None:
        self._issue("TRC-MULTI-1")
        self._record_backdated_repeal("REP-MULTI-1", invalidated_at="2026-06-15T00:00:00Z")
        # Second active repeal on the same clause with an earlier (but post-effective_from) date.
        self.pipeline.record_repeal_order(
            {
                "order_id": "REP-MULTI-2",
                "clause_ids": [TARGET_CLAUSE],
                "invalidated_at": "2026-06-05T00:00:00Z",
            }
        )

        def clause_state() -> dict:
            return next(c for c in self.pipeline.store.list_manual_clauses() if c["clause_id"] == TARGET_CLAUSE)

        self.assertEqual(clause_state()["status"], "ABOLISHED")
        self.assertEqual(clause_state()["effective_to"], "2026-06-05T00:00:00Z")

        # Withdraw the FIRST order while the second stays active: clause stays abolished,
        # governed by the remaining order's invalidation date; WO still on the queue.
        self.pipeline.withdraw_repeal_order("REP-MULTI-1")
        state = clause_state()
        self.assertEqual(state["status"], "ABOLISHED")
        self.assertEqual(state["effective_to"], "2026-06-05T00:00:00Z")
        queue = self.pipeline.review_queue()
        self.assertEqual(queue.active_repeal_orders, 1)
        self.assertEqual(queue.review_required_count, 1)
        self.assertEqual(queue.items[0].citation_reviews[0]["active_repeal_order_ids"], ["REP-MULTI-2"])

        # Withdraw the last active order: baseline ACTIVE/open interval restored, queue clears.
        self.pipeline.withdraw_repeal_order("REP-MULTI-2")
        state = clause_state()
        self.assertEqual(state["status"], "ACTIVE")
        self.assertIsNone(state["effective_to"])
        queue = self.pipeline.review_queue()
        self.assertEqual(queue.active_repeal_orders, 0)
        self.assertEqual(queue.withdrawn_repeal_orders, 2)
        self.assertEqual(queue.review_required_count, 0)
        # Original issuance record remains回查able throughout.
        recent_traces = [r["trace_id"] for r in self.pipeline.receipts.list_recent_receipts(20)]
        self.assertIn("TRC-MULTI-1", recent_traces)

    # ------------------------------------------------------------------ #
    # 5. Concurrent reads/writes: receipt version always matches actual evidence
    # ------------------------------------------------------------------ #

    def test_concurrent_read_write_receipt_version_matches_evidence(self) -> None:
        stop = threading.Event()
        writer_errors: list[BaseException] = []
        writer_counter = {"i": 0}
        writer_lock = threading.Lock()

        def writer_loop() -> None:
            while not stop.is_set():
                try:
                    with writer_lock:
                        writer_counter["i"] += 1
                        i = writer_counter["i"]
                    snap = self.pipeline.store.load_ledger_snapshot()
                    version = int(snap["manual"]["version"])
                    unique_clause = {
                        "clause_id": f"MC-CONC-ISOLATED-{i:03d}",
                        "family_id": "FAM-CONC-ISOLATED",
                        "manual_version": 1,
                        "title": f"并发隔离条文 {i}",
                        "text": f"并发读写一致性压测专用隔离条文编号 {i}，不参与北塔索力检索。",
                        "section_code": "SEC-CONC-ISOLATED",
                        "contract_lot": "LOT-Z9",
                        "effective_from": "2026-01-01T00:00:00Z",
                        "effective_to": None,
                        "status": "ACTIVE",
                        "component_type": "test",
                        "thresholds": {"unit": "mm", "warn": 1.0, "critical": 2.0},
                    }
                    self.pipeline.publish_clauses(expected_version=version, clauses=[unique_clause], actor="conc-writer")
                except BaseException as exc:  # noqa: BLE001
                    writer_errors.append(exc)
                    stop.set()
                    return

        writer_thread = threading.Thread(target=writer_loop, daemon=True)
        writer_thread.start()

        receipt_dicts: list[dict] = []
        receipt_lock = threading.Lock()
        reader_errors: list[BaseException] = []

        def reader_worker(worker_id: int) -> None:
            try:
                for j in range(6):
                    receipt = self.pipeline.ask_inspection(
                        turns=[CABLE_QUERY],
                        engineer=ENG_NORTH,
                        as_of_iso=ISSUE_AS_OF_AFTER,
                        trace_id=f"TRC-CONC-R{worker_id}-{j}",
                    )
                    with receipt_lock:
                        receipt_dicts.append(receipt.to_dict())
            except BaseException as exc:  # noqa: BLE001
                reader_errors.append(exc)

        reader_threads = [threading.Thread(target=reader_worker, args=(wid,)) for wid in range(6)]
        for t in reader_threads:
            t.start()
        for t in reader_threads:
            t.join(timeout=60)
        stop.set()
        writer_thread.join(timeout=30)

        self.assertEqual(reader_errors, [])
        self.assertEqual(writer_errors, [])
        self.assertGreaterEqual(len(receipt_dicts), 30)

        checked = 0
        for receipt in receipt_dicts:
            self.assertGreaterEqual(int(receipt["manual_epoch_version"]), 1)
            evidence = self.pipeline.verify_receipt_evidence(receipt)
            self.assertTrue(
                evidence["evidence_consistent"],
                f"receipt {receipt['receipt_id']} evidence mismatch: {evidence}",
            )
            self.assertTrue(evidence["epoch_hash_match"])
            history = self.pipeline.store.get_manual_epoch_history(int(receipt["manual_epoch_version"]))
            self.assertIsNotNone(history)
            self.assertEqual(history["epoch_hash"], receipt["manual_epoch_hash"])
            for check in evidence["citation_checks"]:
                self.assertTrue(check["epoch_version_match"], check)
                self.assertTrue(check["span_offset_match"], check)
                self.assertTrue(check["excerpt_in_clause_text"], check)
            checked += 1
        self.assertEqual(checked, len(receipt_dicts))

    # ------------------------------------------------------------------ #
    # 6. HTTP API surface: endpoints, aliases, reconcile embedding, lookup
    # ------------------------------------------------------------------ #

    def test_http_repeal_lifecycle_review_and_reconcile(self) -> None:
        app = create_app(db_path=self.db_path, config_path=POLICY_CFG, data_dir=SAMPLE_DATA)

        status, ask_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ask",
            {"turns": [CABLE_QUERY], "engineer": ENG_NORTH, "as_of_iso": ISSUE_AS_OF_AFTER, "trace_id": "TRC-HTTP-001"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(ask_body["verdict"], "ISSUED")
        receipt_id = ask_body["receipt_id"]

        status, routes_body = app.dispatch("GET", "/routes")
        self.assertEqual(status, 200)
        paths = {r["path"] for r in routes_body["routes"]}
        self.assertIn("/api/v1/bridge/review-queue", paths)
        self.assertIn("/api/v1/bridge/ledger/repeal", paths)
        self.assertIn("/api/v1/bridge/ledger/repeal/withdraw", paths)

        # Canonical repeal submission.
        status, rep_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ledger/repeal",
            {
                "order_id": "REP-HTTP-001",
                "clause_ids": [TARGET_CLAUSE],
                "invalidated_at": BACKDATED_AT,
                "actor": "http_director",
            },
        )
        self.assertEqual(status, 200, rep_body)
        self.assertFalse(rep_body["idempotent_replay"])
        self.assertEqual(rep_body["order_status"], "APPLIED")

        # Retry via alias route + alias field spellings -> idempotent replay.
        status, retry_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ledger/repeals",
            {"repeal_id": "REP-HTTP-001", "clause_id": TARGET_CLAUSE, "abolished_at": BACKDATED_AT},
        )
        self.assertEqual(status, 200, retry_body)
        self.assertTrue(retry_body["idempotent_replay"])
        self.assertEqual(retry_body["new_version"], rep_body["new_version"])

        # Dedicated review queue endpoint (also reachable via /reviews alias).
        status, queue_body = app.dispatch("GET", "/api/v1/bridge/review-queue")
        self.assertEqual(status, 200)
        self.assertEqual(queue_body["review_required_count"], 1)
        self.assertEqual(queue_body["items"][0]["receipt_id"], receipt_id)

        status, alias_queue = app.dispatch("GET", "/api/v1/bridge/reviews")
        self.assertEqual(status, 200)
        self.assertEqual(alias_queue["review_required_count"], 1)

        # Reconcile embeds the queue; receipts filter annotation works.
        status, recon_body = app.dispatch("GET", "/api/v1/bridge/reconcile")
        self.assertEqual(status, 200)
        self.assertEqual(recon_body["review_queue"]["review_required_count"], 1)

        status, flagged = app.dispatch("GET", "/api/v1/bridge/receipts?needs_review=true")
        self.assertEqual(status, 200)
        self.assertEqual(len(flagged["receipts"]), 1)
        self.assertTrue(flagged["receipts"][0]["needs_review"])

        # Repeal order listing + detail via alias path.
        status, orders_body = app.dispatch("GET", "/api/v1/bridge/repeal-orders?status=APPLIED")
        self.assertEqual(status, 200)
        self.assertEqual(orders_body["count"], 1)
        status, detail_body = app.dispatch("GET", "/api/v1/bridge/repeals/REP-HTTP-001")
        self.assertEqual(status, 200)
        self.assertEqual(detail_body["repeal_order"]["order_id"], "REP-HTTP-001")

        # Original receipt lookup by id.
        status, rcpt_body = app.dispatch("GET", f"/api/v1/bridge/receipts/{receipt_id}")
        self.assertEqual(status, 200)
        self.assertEqual(rcpt_body["receipt"]["receipt_id"], receipt_id)

        # Evidence / handover reproduction endpoint proves version == actual content.
        status, ev_body = app.dispatch("GET", f"/api/v1/bridge/receipts/{receipt_id}/evidence")
        self.assertEqual(status, 200)
        self.assertTrue(ev_body["evidence"]["evidence_consistent"], ev_body["evidence"])
        self.assertTrue(ev_body["evidence"]["epoch_hash_match"])
        self.assertTrue(ev_body["reproduction"]["judgment_reproducible"])

        # Withdraw through the API alias endpoint; queue updates; record still there.
        status, wd_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ledger/abolition/withdraw",
            {"abolition_order_id": "REP-HTTP-001", "actor": "http_director"},
        )
        self.assertEqual(status, 200, wd_body)
        self.assertEqual(wd_body["order_status"], "WITHDRAWN")

        status, queue_after = app.dispatch("GET", "/api/v1/bridge/review-queue")
        self.assertEqual(status, 200)
        self.assertEqual(queue_after["review_required_count"], 0)

        status, rcpt_after = app.dispatch("GET", f"/api/v1/bridge/receipts/{receipt_id}")
        self.assertEqual(status, 200)
        self.assertEqual(rcpt_after["receipt"]["trace_id"], "TRC-HTTP-001")

        # Unknown receipt -> 404 mapped from the domain error.
        status, missing = app.dispatch("GET", "/api/v1/bridge/receipts/RCPT-NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"], "RECEIPT_NOT_FOUND")

    def test_http_repeal_validation_errors(self) -> None:
        app = create_app(db_path=self.db_path, config_path=POLICY_CFG, data_dir=SAMPLE_DATA)
        status, body = app.dispatch("POST", "/api/v1/bridge/ledger/repeal", {"order_id": "REP-BAD"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "INVALID_REQUEST")

        status, body = app.dispatch(
            "POST",
            "/api/v1/bridge/ledger/repeal",
            {
                "order_id": "REP-BAD2",
                "clause_ids": [TARGET_CLAUSE],
                # Back-dated before the clause's effective_from -> malformed interval.
                "invalidated_at": "2026-01-01T00:00:00Z",
            },
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "EPOCH_OVERLAP_CONFLICT")

    # ------------------------------------------------------------------ #
    # 7. CLI entry points
    # ------------------------------------------------------------------ #

    def test_cli_repeal_review_and_withdraw_commands_exit_zero(self) -> None:
        base_args = [
            "--db-path",
            str(self.db_path),
            "--config",
            str(POLICY_CFG),
            "--data-dir",
            str(SAMPLE_DATA),
        ]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_ask = cli_main(base_args + [
                "ask",
                "--engineer-id", "ENG-CLI-1",
                "--role", "senior_inspector",
                "--sections", "SEC-NORTH-TOWER",
                "--lots", "LOT-A1",
                "--as-of", ISSUE_AS_OF_AFTER,
                "--turn", CABLE_QUERY,
            ])
        self.assertEqual(rc_ask, 0)
        ask_json = json.loads(buf.getvalue())
        self.assertEqual(ask_json["verdict"], "ISSUED")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_repeal = cli_main(base_args + [
                "repeal",
                "--order-id", "REP-CLI-001",
                "--clause-id", TARGET_CLAUSE,
                "--invalidated-at", BACKDATED_AT,
            ])
        self.assertEqual(rc_repeal, 0)
        repeal_json = json.loads(buf.getvalue())
        self.assertEqual(repeal_json["order_status"], "APPLIED")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_review = cli_main(base_args + ["review"])
        self.assertEqual(rc_review, 0)
        review_json = json.loads(buf.getvalue())
        self.assertEqual(review_json["review_required_count"], 1)
        self.assertIn(TARGET_CLAUSE, review_json["items"][0]["cited_clause_ids"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_wd = cli_main(base_args + ["repeal-withdraw", "--order-id", "REP-CLI-001"])
        self.assertEqual(rc_wd, 0)
        self.assertEqual(json.loads(buf.getvalue())["order_status"], "WITHDRAWN")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_review2 = cli_main(base_args + ["review"])
        self.assertEqual(rc_review2, 0)
        self.assertEqual(json.loads(buf.getvalue())["review_required_count"], 0)


class TestReviewQueueStoreDirect(unittest.TestCase):
    """Direct store-level sanity: new tables exist and snapshot is consistent."""

    def test_schema_tables_and_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BridgeSQLiteStore(Path(tmp) / "store.sqlite3")
            snap = store.load_ledger_snapshot()
            self.assertEqual(snap["manual"]["version"], 0)
            self.assertEqual(snap["clauses"], [])
            # Repeal document helpers work on an empty store.
            self.assertEqual(store.list_repeal_order_documents(), [])
            self.assertIsNone(store.get_repeal_order_document("NOPE"))
            self.assertIsNone(store.get_manual_epoch_history(1))


if __name__ == "__main__":
    unittest.main()
