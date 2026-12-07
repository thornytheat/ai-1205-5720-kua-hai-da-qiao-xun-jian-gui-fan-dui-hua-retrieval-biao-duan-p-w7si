"""Unit tests for M1 cable_stay_resolver (including )."""

from __future__ import annotations

import unittest

from bridge_inspect_rag.cable_stay_resolver import CableStayResolverService, QueryTurn


class TestCableStayResolver(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CableStayResolverService()

    def test_nfkc_emoji_and_combining_marks_offset_alignment(self) -> None:
        # NFKC expansion (㎜ -> mm), full-width digits, emoji, and NFD combining mark
        raw = "⚠️北塔N12斜拉索实测索力偏差１４．２％，裂缝0.35㎜，护套e\u0301渗水"
        resolved = self.service.resolve_dialogue([raw])
        self.assertGreater(len(resolved.token_spans), 4)
        for sp in resolved.token_spans:
            self.assertEqual(raw[sp.start : sp.end], sp.raw_slice)
        for metric in resolved.metrics:
            self.assertEqual(raw[metric.start : metric.end], metric.raw_slice)
        # Verify exact raw slices survived emoji & NFKC length differences
        raw_slices = [m.raw_slice for m in resolved.metrics]
        self.assertIn("１４．２％", raw_slices)
        self.assertIn("0.35㎜", raw_slices)

    def test_naive_nfkc_before_indexing_would_drift_whereas_mapper_is_exact(self) -> None:
        #  anti-naive counterexample: '㎜' expands from 1 char to 2 chars under NFKC.
        raw = "腹板裂缝0.42㎜需检查"
        norm_text, spans = self.service.extract_span_tokens(raw)
        self.assertIn("0.42mm", norm_text)
        target = next(sp for sp in spans if sp.token == "检查")
        # In raw, '检查' starts at index 10; in NFKC norm_text it starts at index 11.
        self.assertEqual(raw[target.start : target.end], "检查")
        self.assertEqual(target.start, raw.index("检查"))

    def test_unit_canonicalization_across_kn_mn_cm_mm(self) -> None:
        raw = "主跨拉索张拉荷载2.5MN，箱梁裂缝0.042cm"
        resolved = self.service.resolve_dialogue([raw])
        by_unit = {m.raw_unit.lower(): m for m in resolved.metrics}
        self.assertAlmostEqual(by_unit["mn"].canonical_value, 2500.0, places=4)
        self.assertEqual(by_unit["mn"].canonical_unit, "kN")
        self.assertAlmostEqual(by_unit["cm"].canonical_value, 0.42, places=4)
        self.assertEqual(by_unit["cm"].canonical_unit, "mm")

    def test_multiturn_coreference_carries_section_and_component(self) -> None:
        turns = [
            QueryTurn(turn_index=0, raw_text="北塔斜拉段N8斜拉索出现PE护套开裂与索力偏差11.5%"),
            QueryTurn(turn_index=1, raw_text="那它的换索限值怎么查？"),
        ]
        resolved = self.service.resolve_dialogue(turns)
        self.assertTrue(resolved.coreference_used)
        self.assertIn("SEC-NORTH-TOWER", resolved.bridge_sections)
        self.assertIn("LOT-A1", resolved.contract_lots)
        self.assertIn("stay_cable", resolved.component_types)
        self.assertIn("索力偏差", resolved.defect_modes)

    def test_empty_dialogue_returns_safe_empty_contract(self) -> None:
        resolved = self.service.resolve_dialogue([])
        self.assertEqual(resolved.turn_count, 0)
        self.assertEqual(resolved.token_spans, [])
        self.assertEqual(resolved.expanded_terms, [])

    def test_history_window_respects_max_history_turns(self) -> None:
        svc = CableStayResolverService({"max_history_turns": 2})
        turns = [
            QueryTurn(turn_index=0, raw_text="海工深水墩台冲刷"),
            QueryTurn(turn_index=1, raw_text="引桥连续梁支座"),
            QueryTurn(turn_index=2, raw_text="南航道主跨钢箱梁裂缝0.25mm"),
        ]
        resolved = svc.resolve_dialogue(turns)
        self.assertEqual(resolved.turn_count, 2)
        self.assertIn("SEC-SOUTH-SPAN", resolved.bridge_sections)
        self.assertNotIn("SEC-MARINE-PIER", resolved.bridge_sections)


if __name__ == "__main__":
    unittest.main()
