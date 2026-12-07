"""End-to-end integration tests across pipeline, CLI, HTTP dispatch, and sample_data."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bridge_inspect_rag.cli import main as cli_main
from bridge_inspect_rag.pipeline import BridgeInspectionPipeline
from bridge_inspect_rag.server import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DATA = PROJECT_ROOT / "sample_data"
POLICY_CFG = PROJECT_ROOT / "configs" / "bridge_rag_policy.json"


class TestPipelineEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e.sqlite3"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_demo_suite_passes_all_sample_data_cases_with_zero_leaks(self) -> None:
        pipeline = BridgeInspectionPipeline(
            db_path=self.db_path,
            config_path=POLICY_CFG,
            data_dir=SAMPLE_DATA,
        )
        summary = pipeline.run_demo_suite(SAMPLE_DATA)
        self.assertEqual(summary["cases_run"], 6)
        for item in summary["results"]:
            self.assertEqual(
                item["actual_verdict"],
                item["expected_verdict"],
                f"Case {item['case_id']} verdict mismatch: {item}",
            )
        # Ensure abolished V1 clauses were never cited
        all_cited = [cid for item in summary["results"] for cid in item["citations"]]
        self.assertNotIn("MC-CABLE-TENSION-V1", all_cited)
        self.assertNotIn("MC-PIER-SCOUR-V1", all_cited)
        self.assertEqual(summary["reconcile"]["abolished_citation_leaks"], [])

    def test_degraded_suite_verifies_all_safety_and_numerical_invariants(self) -> None:
        pipeline = BridgeInspectionPipeline(
            db_path=self.db_path,
            config_path=POLICY_CFG,
            data_dir=SAMPLE_DATA,
        )
        res = pipeline.run_degraded_suite()
        self.assertTrue(res["offset_alignment_ok"])
        self.assertTrue(res["stale_version_rejected"])
        self.assertTrue(res["bm25_100x_rank_invariant"])
        self.assertEqual(res["ood_verdict"], "REJECTED")
        self.assertEqual(res["ood_reason_code"], "OOD_REJECTED")
        self.assertGreaterEqual(res["extreme_softmax_sum"], 0.999)

    def test_http_app_dispatch_covers_health_ask_publish_conflict_and_reconcile(self) -> None:
        app = create_app(db_path=self.db_path, config_path=POLICY_CFG, data_dir=SAMPLE_DATA)
        status, health = app.dispatch("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status_r, routes_body = app.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        self.assertGreaterEqual(len(routes_body["routes"]), 8)

        ask_status, ask_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ask",
            {
                "turns": ["北塔斜拉索实测索力偏差15.8%"],
                "engineer": {
                    "engineer_id": "ENG-HTTP-1",
                    "role": "senior_inspector",
                    "assigned_sections": ["SEC-NORTH-TOWER"],
                    "assigned_lots": ["LOT-A1"],
                },
                "as_of_iso": "2026-07-01T08:00:00+08:00",
            },
        )
        self.assertEqual(ask_status, 200)
        self.assertEqual(ask_body["verdict"], "ISSUED")
        self.assertEqual(ask_body["work_order"]["severity"], "EMERGENCY_CLOSURE")

        # Stale version publish via HTTP returns 409 CONFLICT
        conflict_status, conflict_body = app.dispatch(
            "POST",
            "/api/v1/bridge/ledger/revoke",
            {
                "expected_version": 0,
                "clause_id": "MC-CABLE-TENSION-V2",
                "effective_to": "2026-08-01T00:00:00Z",
            },
        )
        self.assertEqual(conflict_status, 409)
        self.assertEqual(conflict_body["error"], "STALE_VERSION_CONFLICT")

    def test_live_revoke_and_acl_mutation_invalidate_and_block_subsequent_query(self) -> None:
        app = create_app(db_path=self.db_path, config_path=POLICY_CFG, data_dir=SAMPLE_DATA)
        eng = {
            "engineer_id": "ENG-A1",
            "role": "senior_inspector",
            "assigned_sections": ["SEC-NORTH-TOWER"],
            "assigned_lots": ["LOT-A1"],
        }
        s1, b1 = app.dispatch(
            "POST",
            "/api/v1/bridge/ask",
            {"turns": ["北塔斜拉索索力偏差11.0%"], "engineer": eng, "as_of_iso": "2026-07-01T00:00:00Z"},
        )
        self.assertEqual(s1, 200)
        self.assertEqual(b1["verdict"], "ISSUED")

        _, state_body = app.dispatch("GET", "/api/v1/bridge/state")
        acl_ver = state_body["state"]["acl_version"]
        s_mut, mut_body = app.dispatch(
            "POST",
            "/api/v1/bridge/acl/update",
            {
                "expected_version": acl_ver,
                "rules": [
                    {
                        "rule_id": "ACL-EMERGENCY-LOCK-A1",
                        "role": "senior_inspector",
                        "section_code": "SEC-NORTH-TOWER",
                        "contract_lot": "LOT-A1",
                        "effect": "DENY",
                        "priority_tier": 95,
                        "reason": "Temporary typhoon closure lock on A1",
                    }
                ],
            },
        )
        self.assertEqual(s_mut, 200)
        self.assertGreater(mut_body["invalidated_caches"]["bridge_section_acl"], 0)

        s2, b2 = app.dispatch(
            "POST",
            "/api/v1/bridge/ask",
            {"turns": ["北塔斜拉索索力偏差11.0%"], "engineer": eng, "as_of_iso": "2026-07-01T00:00:00Z"},
        )
        self.assertEqual(s2, 200)
        self.assertEqual(b2["verdict"], "REJECTED")
        self.assertEqual(b2["reason_code"], "ACL_DENIED")

    def test_cli_demo_and_inspect_commands_exit_zero(self) -> None:
        rc_demo = cli_main(
            [
                "--db-path",
                str(self.db_path),
                "--config",
                str(POLICY_CFG),
                "--data-dir",
                str(SAMPLE_DATA),
                "demo",
            ]
        )
        rc_inspect = cli_main(
            [
                "--db-path",
                str(self.db_path),
                "--config",
                str(POLICY_CFG),
                "--data-dir",
                str(SAMPLE_DATA),
                "inspect",
            ]
        )
        self.assertEqual(rc_demo, 0)
        self.assertEqual(rc_inspect, 0)

    def test_rerun_idempotence_same_query_produces_same_work_order_id(self) -> None:
        pipeline = BridgeInspectionPipeline(
            db_path=self.db_path,
            config_path=POLICY_CFG,
            data_dir=SAMPLE_DATA,
        )
        eng = {
            "engineer_id": "ENG-IDEM",
            "role": "senior_inspector",
            "assigned_sections": ["SEC-MARINE-PIER"],
            "assigned_lots": ["LOT-C3"],
        }
        r1 = pipeline.ask_inspection(["海工深水墩台C3标段桩基冲刷1400mm"], eng, "2026-07-01T00:00:00Z")
        r2 = pipeline.ask_inspection(["海工深水墩台C3标段桩基冲刷1400mm"], eng, "2026-07-01T00:00:00Z")
        self.assertEqual(r1.work_order["work_order_id"], r2.work_order["work_order_id"])
        self.assertTrue(r2.acl_summary["cache_hit"])
        self.assertTrue(r2.epoch_summary["cache_hit"])
        self.assertTrue(r2.retrieval_summary["cache_hit"])
        # Verify persisted JSON matches
        reconcile = pipeline.receipts.reconcile_receipts()
        self.assertEqual(reconcile.digest_tampered_ids, [])


if __name__ == "__main__":
    unittest.main()
