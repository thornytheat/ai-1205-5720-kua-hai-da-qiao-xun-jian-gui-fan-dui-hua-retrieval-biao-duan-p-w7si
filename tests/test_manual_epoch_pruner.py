"""Unit tests for M3 manual_epoch_pruner (including )."""

from __future__ import annotations

import unittest

from bridge_inspect_rag.core import ReasonCode
from bridge_inspect_rag.manual_epoch_pruner import ManualClauseRecord, ManualEpochPrunerService


class TestManualEpochPruner(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ManualEpochPrunerService()

    def test_half_open_boundary_blocks_old_and_activates_new(self) -> None:
        # [effective_from, effective_to) boundary at exact switchover timestamp
        v1 = ManualClauseRecord(
            clause_id="MC-CABLE-V1",
            family_id="FAM-CABLE",
            manual_version=1,
            title="V1",
            text="旧版12%",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2025-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            status="ACTIVE",
        )
        v2 = ManualClauseRecord(
            clause_id="MC-CABLE-V2",
            family_id="FAM-CABLE",
            manual_version=2,
            title="V2",
            text="新版10%",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2026-06-01T00:00:00Z",
            effective_to=None,
            status="ACTIVE",
        )
        report = self.service.prune_for_timestamp(
            [v1, v2], as_of_iso="2026-06-01T00:00:00Z", manual_epoch_hash="ep-boundary"
        )
        active_ids = [c.clause_id for c in report.active_clauses]
        self.assertEqual(active_ids, ["MC-CABLE-V2"])
        self.assertEqual(report.abolished_count, 1)

    def test_timezone_offset_normalizes_identically_to_utc(self) -> None:
        c = ManualClauseRecord(
            clause_id="MC-TZ",
            family_id="FAM-TZ",
            manual_version=1,
            title="TZ",
            text="支座位移",
            section_code="SEC-APPROACH-VIADUCT",
            contract_lot="LOT-D4",
            effective_from="2026-06-01T00:00:00Z",
            effective_to=None,
            status="ACTIVE",
        )
        r_utc = self.service.prune_for_timestamp([c], "2026-06-01T00:00:00Z", "ep-tz-1")
        r_cst = self.service.prune_for_timestamp([c], "2026-06-01T08:00:00+08:00", "ep-tz-2")
        self.assertEqual(r_utc.as_of_utc, r_cst.as_of_utc)
        self.assertEqual(r_utc.active_count, 1)
        self.assertEqual(r_cst.active_count, 1)

    def test_explicit_abolished_or_revoked_status_always_blocked(self) -> None:
        revoked = ManualClauseRecord(
            clause_id="MC-REV",
            family_id="FAM-SCOUR",
            manual_version=1,
            title="Revoked",
            text="已撤销条文",
            section_code="SEC-MARINE-PIER",
            contract_lot="LOT-C3",
            effective_from="2024-01-01T00:00:00Z",
            effective_to=None,
            status="REVOKED",
        )
        report = self.service.prune_for_timestamp([revoked], "2026-07-01T00:00:00Z", "ep-rev")
        self.assertEqual(report.active_count, 0)
        self.assertEqual(report.pruned_outcomes[0].reason_code, ReasonCode.CLAUSE_ABOLISHED.value)

    def test_overlap_conflict_detected_and_order_invariant(self) -> None:
        # two active clauses in same family with overlapping windows
        c_old = ManualClauseRecord(
            clause_id="MC-OV-1",
            family_id="FAM-OV",
            manual_version=1,
            title="OV1",
            text="旧版区间未截断",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2025-01-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            status="ACTIVE",
        )
        c_new = ManualClauseRecord(
            clause_id="MC-OV-2",
            family_id="FAM-OV",
            manual_version=2,
            title="OV2",
            text="新版提前生效",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2026-06-01T00:00:00Z",
            effective_to=None,
            status="ACTIVE",
        )
        rep_a = self.service.prune_for_timestamp([c_old, c_new], "2026-07-01T00:00:00Z", "ep-ov-a")
        rep_b = self.service.prune_for_timestamp([c_new, c_old], "2026-07-01T00:00:00Z", "ep-ov-b")
        self.assertEqual(len(rep_a.overlap_conflicts), 1)
        self.assertEqual([c.clause_id for c in rep_a.active_clauses], ["MC-OV-2"])
        self.assertEqual([c.clause_id for c in rep_b.active_clauses], ["MC-OV-2"])

    def test_future_clause_blocked_as_not_yet_effective(self) -> None:
        future = ManualClauseRecord(
            clause_id="MC-FUT",
            family_id="FAM-FUT",
            manual_version=3,
            title="Future",
            text="2027年条文",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2027-01-01T00:00:00Z",
            effective_to=None,
            status="ACTIVE",
        )
        report = self.service.prune_for_timestamp([future], "2026-07-01T00:00:00Z", "ep-fut")
        self.assertEqual(report.active_count, 0)
        self.assertEqual(report.pruned_outcomes[0].reason_code, ReasonCode.CLAUSE_NOT_YET_EFFECTIVE.value)

    def test_cache_invalidation_clears_prune_cache(self) -> None:
        c = ManualClauseRecord(
            clause_id="MC-C1",
            family_id="FAM-C1",
            manual_version=1,
            title="C1",
            text="测试缓存",
            section_code="SEC-NORTH-TOWER",
            contract_lot="LOT-A1",
            effective_from="2025-01-01T00:00:00Z",
            effective_to=None,
            status="ACTIVE",
        )
        r1 = self.service.prune_for_timestamp([c], "2026-07-01T00:00:00Z", "ep-c1")
        r2 = self.service.prune_for_timestamp([c], "2026-07-01T00:00:00Z", "ep-c1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.service.invalidate_cache("test_clear")
        r3 = self.service.prune_for_timestamp([c], "2026-07-01T00:00:00Z", "ep-c1")
        self.assertFalse(r3.cache_hit)


if __name__ == "__main__":
    unittest.main()
