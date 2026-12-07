"""Data contracts for bridge-section and contract-lot ACL arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AclRule:
    """Single bridge-section / contract-lot access control rule."""

    rule_id: str
    role: str
    section_code: str
    contract_lot: str
    effect: str  # "ALLOW" or "DENY"
    priority_tier: int = 10
    policy_version: int = 1
    valid_from: str | None = None
    valid_to: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "role": self.role,
            "section_code": self.section_code,
            "contract_lot": self.contract_lot,
            "effect": self.effect,
            "priority_tier": self.priority_tier,
            "policy_version": self.policy_version,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EngineerIdentity:
    """Authenticated bridge maintenance engineer identity and assigned scope."""

    engineer_id: str
    role: str
    assigned_sections: list[str] = field(default_factory=list)
    assigned_lots: list[str] = field(default_factory=list)
    clearance_level: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "engineer_id": self.engineer_id,
            "role": self.role,
            "assigned_sections": list(self.assigned_sections),
            "assigned_lots": list(self.assigned_lots),
            "clearance_level": self.clearance_level,
        }


@dataclass(frozen=True)
class AclConflictRecord:
    """Trace of multiple matching ACL rules resolved by deny-overrides-allow priority."""

    section_code: str
    contract_lot: str
    winning_rule_id: str
    winning_effect: str
    overridden_rule_ids: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "section_code": self.section_code,
            "contract_lot": self.contract_lot,
            "winning_rule_id": self.winning_rule_id,
            "winning_effect": self.winning_effect,
            "overridden_rule_ids": list(self.overridden_rule_ids),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AclEvaluationDecision:
    """Pre-retrieval bridge section & contract lot authorization snapshot."""

    engineer_id: str
    role: str
    acl_epoch_hash: str
    allowed_sections: list[str] = field(default_factory=list)
    allowed_lots: list[str] = field(default_factory=list)
    denied_sections: list[str] = field(default_factory=list)
    denied_lots: list[str] = field(default_factory=list)
    conflicts: list[AclConflictRecord] = field(default_factory=list)
    matched_rule_ids: list[str] = field(default_factory=list)
    reason_code: str = "OK"
    cache_hit: bool = False

    def allows(self, section_code: str, contract_lot: str) -> bool:
        """Check whether a clause's section and contract lot are both authorized."""
        if section_code in self.denied_sections or contract_lot in self.denied_lots:
            return False
        sec_ok = section_code == "*" or section_code in self.allowed_sections
        lot_ok = contract_lot == "*" or contract_lot in self.allowed_lots
        return sec_ok and lot_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "engineer_id": self.engineer_id,
            "role": self.role,
            "acl_epoch_hash": self.acl_epoch_hash,
            "allowed_sections": list(self.allowed_sections),
            "allowed_lots": list(self.allowed_lots),
            "denied_sections": list(self.denied_sections),
            "denied_lots": list(self.denied_lots),
            "conflicts": [c.to_dict() for c in self.conflicts],
            "matched_rule_ids": list(self.matched_rule_ids),
            "reason_code": self.reason_code,
            "cache_hit": self.cache_hit,
        }
