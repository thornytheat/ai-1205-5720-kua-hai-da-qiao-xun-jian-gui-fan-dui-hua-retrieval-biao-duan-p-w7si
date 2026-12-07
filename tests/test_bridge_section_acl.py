"""Unit tests for M2 bridge_section_acl (including )."""

from __future__ import annotations

import unittest

from bridge_inspect_rag.bridge_section_acl import (
    AclRule,
    BridgeSectionAclService,
    EngineerIdentity,
)
from bridge_inspect_rag.core import ReasonCode


class TestBridgeSectionAcl(unittest.TestCase):
    def setUp(self) -> None:
        self.service = BridgeSectionAclService({"deny_overrides_allow": True})

    def test_deny_overrides_allow_order_invariant(self) -> None:
        # shuffling rule input order must never change deterministic arbitration
        rules_a = [
            AclRule("R-ALLOW-B2", "junior_inspector", "SEC-SOUTH-SPAN", "LOT-B2", "ALLOW", priority_tier=50),
            AclRule("R-DENY-B2", "junior_inspector", "SEC-SOUTH-SPAN", "LOT-B2", "DENY", priority_tier=50),
        ]
        rules_b = list(reversed(rules_a))
        eff_a, _, conf_a = self.service.check_single_target(
            "junior_inspector", "SEC-SOUTH-SPAN", "LOT-B2", rules_a, "epoch-1"
        )
        eff_b, _, conf_b = self.service.check_single_target(
            "junior_inspector", "SEC-SOUTH-SPAN", "LOT-B2", rules_b, "epoch-2"
        )
        self.assertEqual(eff_a, "DENY")
        self.assertEqual(eff_b, "DENY")
        self.assertEqual(conf_a.winning_rule_id, "R-DENY-B2")
        self.assertEqual(conf_b.winning_rule_id, "R-DENY-B2")
        self.assertIn("R-ALLOW-B2", conf_a.overridden_rule_ids)

    def test_higher_priority_allow_can_override_lower_wildcard_deny(self) -> None:
        rules = [
            AclRule("R-WILDCARD-DENY", "*", "SEC-CLASSIFIED-FENDER", "LOT-S0", "DENY", priority_tier=90),
            AclRule("R-CHIEF-ALLOW", "chief_safety_officer", "SEC-CLASSIFIED-FENDER", "LOT-S0", "ALLOW", priority_tier=100),
        ]
        eff, _, conflict = self.service.check_single_target(
            "chief_safety_officer", "SEC-CLASSIFIED-FENDER", "LOT-S0", rules, "epoch-s0"
        )
        self.assertEqual(eff, "ALLOW")
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict.winning_rule_id, "R-CHIEF-ALLOW")

    def test_unmatched_target_defaults_to_deny(self) -> None:
        eng = EngineerIdentity("ENG-01", "intern", ["SEC-NORTH-TOWER"], ["LOT-A1"])
        rules = [
            AclRule("R-OTHER", "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", "ALLOW", priority_tier=40)
        ]
        decision = self.service.evaluate_access(eng, rules, [("SEC-NORTH-TOWER", "LOT-A1")], "epoch-none")
        self.assertEqual(decision.allowed_sections, [])
        self.assertEqual(decision.reason_code, ReasonCode.ACL_NO_MATCH_DEFAULT_DENY.value)

    def test_assignment_boundary_blocks_unassigned_section_even_if_role_allowed(self) -> None:
        eng = EngineerIdentity("ENG-NORTH", "senior_inspector", ["SEC-NORTH-TOWER"], ["LOT-A1"])
        rules = [
            AclRule("R-ALLOW-A1", "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", "ALLOW", priority_tier=40),
            AclRule("R-ALLOW-B2", "senior_inspector", "SEC-SOUTH-SPAN", "LOT-B2", "ALLOW", priority_tier=40),
        ]
        decision = self.service.evaluate_access(
            eng,
            rules,
            [("SEC-NORTH-TOWER", "LOT-A1"), ("SEC-SOUTH-SPAN", "LOT-B2")],
            "epoch-scope",
        )
        self.assertTrue(decision.allows("SEC-NORTH-TOWER", "LOT-A1"))
        self.assertFalse(decision.allows("SEC-SOUTH-SPAN", "LOT-B2"))

    def test_temporal_rule_window_respected(self) -> None:
        rules = [
            AclRule(
                "R-TEMP-ALLOW",
                "senior_inspector",
                "SEC-NORTH-TOWER",
                "LOT-A1",
                "ALLOW",
                priority_tier=50,
                valid_from="2026-06-01T00:00:00Z",
                valid_to="2026-06-15T00:00:00Z",
            )
        ]
        eff_inside, _, _ = self.service.check_single_target(
            "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", rules, "ep-1", as_of_iso="2026-06-10T00:00:00Z"
        )
        eff_outside, _, _ = self.service.check_single_target(
            "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", rules, "ep-1", as_of_iso="2026-06-15T00:00:00Z"
        )
        self.assertEqual(eff_inside, "ALLOW")
        self.assertEqual(eff_outside, "DENY")

    def test_cache_hit_and_epoch_invalidation(self) -> None:
        eng = EngineerIdentity("ENG-02", "senior_inspector", ["SEC-NORTH-TOWER"], ["LOT-A1"])
        rules = [AclRule("R1", "senior_inspector", "SEC-NORTH-TOWER", "LOT-A1", "ALLOW", priority_tier=40)]
        d1 = self.service.evaluate_access(eng, rules, [("SEC-NORTH-TOWER", "LOT-A1")], "epoch-v1")
        d2 = self.service.evaluate_access(eng, rules, [("SEC-NORTH-TOWER", "LOT-A1")], "epoch-v1")
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        cleared = self.service.invalidate_cache("acl_updated")
        self.assertGreaterEqual(cleared, 2)
        d3 = self.service.evaluate_access(eng, rules, [("SEC-NORTH-TOWER", "LOT-A1")], "epoch-v1")
        self.assertFalse(d3.cache_hit)


if __name__ == "__main__":
    unittest.main()
