"""Deterministic deny-overrides-allow ACL arbitration and epoch-keyed rule cache."""

from __future__ import annotations

from typing import Iterable

from bridge_inspect_rag.core import ReasonCode, parse_utc_timestamp

from .contracts import (
    AclConflictRecord,
    AclEvaluationDecision,
    AclRule,
    EngineerIdentity,
)


def _rule_active_at(rule: AclRule, as_of_utc: float | None) -> bool:
    if as_of_utc is None:
        return True
    if rule.valid_from is not None and as_of_utc < parse_utc_timestamp(rule.valid_from):
        return False
    if rule.valid_to is not None and as_of_utc >= parse_utc_timestamp(rule.valid_to):
        return False
    return True


def _rule_specificity(rule: AclRule) -> int:
    score = 0
    score += 4 if rule.role != "*" else 1
    score += 4 if rule.section_code != "*" else 1
    score += 4 if rule.contract_lot != "*" else 1
    return score


def _matches_target(rule: AclRule, role: str, section_code: str, contract_lot: str) -> bool:
    role_ok = rule.role == "*" or rule.role == role
    sec_ok = rule.section_code == "*" or rule.section_code == section_code
    lot_ok = rule.contract_lot == "*" or rule.contract_lot == contract_lot
    return role_ok and sec_ok and lot_ok


def arbitrate_target_rules(
    rules: Iterable[AclRule],
    role: str,
    section_code: str,
    contract_lot: str,
    as_of_utc: float | None = None,
    deny_overrides_allow: bool = True,
) -> tuple[str, list[AclRule], AclConflictRecord | None]:
    """Resolve all rules matching (role, section, lot) independent of rule input order."""
    matched = [
        r for r in rules
        if _rule_active_at(r, as_of_utc) and _matches_target(r, role, section_code, contract_lot)
    ]
    if not matched:
        return "DENY", [], None

    def sort_key(rule: AclRule) -> tuple[int, int, int, str]:
        effect_rank = 1 if (deny_overrides_allow and rule.effect.upper() == "DENY") else 0
        return (-int(rule.priority_tier), -effect_rank, -_rule_specificity(rule), rule.rule_id)

    ordered = sorted(matched, key=sort_key)

    # Under deny-overrides-allow, any DENY whose tier >= highest ALLOW tier wins even if specificity differs.
    if deny_overrides_allow:
        denies = [r for r in ordered if r.effect.upper() == "DENY"]
        allows = [r for r in ordered if r.effect.upper() == "ALLOW"]
        if denies and allows:
            top_deny = denies[0]
            top_allow = allows[0]
            if top_deny.priority_tier >= top_allow.priority_tier:
                winner = top_deny
            else:
                winner = top_allow
        else:
            winner = ordered[0]
    else:
        winner = ordered[0]

    effect = winner.effect.upper()
    overridden = [r.rule_id for r in ordered if r.rule_id != winner.rule_id]
    conflict = None
    if overridden:
        conflict = AclConflictRecord(
            section_code=section_code,
            contract_lot=contract_lot,
            winning_rule_id=winner.rule_id,
            winning_effect=effect,
            overridden_rule_ids=overridden,
            reason=winner.reason or f"Deterministic arbitration selected {winner.rule_id} ({effect})",
        )
    return effect, ordered, conflict


def evaluate_section_matrix(
    identity: EngineerIdentity,
    rules: list[AclRule],
    candidate_targets: list[tuple[str, str]],
    acl_epoch_hash: str,
    as_of_utc: float | None = None,
    deny_overrides_allow: bool = True,
    cache_hit: bool = False,
) -> AclEvaluationDecision:
    """Evaluate all candidate (section, lot) pairs for an engineer before retrieval."""
    allowed_sections: list[str] = []
    allowed_lots: list[str] = []
    denied_sections: list[str] = []
    denied_lots: list[str] = []
    conflicts: list[AclConflictRecord] = []
    matched_ids: list[str] = []

    scope_pairs: list[tuple[str, str]] = list(candidate_targets)
    for sec in identity.assigned_sections:
        for lot in (identity.assigned_lots or ["*"]):
            if (sec, lot) not in scope_pairs:
                scope_pairs.append((sec, lot))

    for sec, lot in sorted(set(scope_pairs)):
        effect, matched, conflict = arbitrate_target_rules(
            rules=rules,
            role=identity.role,
            section_code=sec,
            contract_lot=lot,
            as_of_utc=as_of_utc,
            deny_overrides_allow=deny_overrides_allow,
        )
        for r in matched:
            if r.rule_id not in matched_ids:
                matched_ids.append(r.rule_id)
        if conflict is not None:
            conflicts.append(conflict)

        # Also check engineer's declared section/lot assignment when no explicit wildcard rule overrides.
        in_assignment = (
            (not identity.assigned_sections or sec in identity.assigned_sections or "*" in identity.assigned_sections)
            and (not identity.assigned_lots or lot in identity.assigned_lots or "*" in identity.assigned_lots)
        )
        if effect == "ALLOW" and in_assignment:
            if sec not in allowed_sections:
                allowed_sections.append(sec)
            if lot not in allowed_lots:
                allowed_lots.append(lot)
        else:
            if sec not in denied_sections and sec not in allowed_sections:
                denied_sections.append(sec)
            if lot not in denied_lots and lot not in allowed_lots:
                denied_lots.append(lot)

    # Ensure denied_sections never overlaps with allowed_sections on lot-specific denials.
    denied_sections = [s for s in denied_sections if s not in allowed_sections]
    denied_lots = [l for l in denied_lots if l not in allowed_lots]

    reason_code = ReasonCode.OK.value
    if not allowed_sections:
        reason_code = (
            ReasonCode.ACL_DENIED.value if matched_ids else ReasonCode.ACL_NO_MATCH_DEFAULT_DENY.value
        )

    return AclEvaluationDecision(
        engineer_id=identity.engineer_id,
        role=identity.role,
        acl_epoch_hash=acl_epoch_hash,
        allowed_sections=allowed_sections,
        allowed_lots=allowed_lots,
        denied_sections=denied_sections,
        denied_lots=denied_lots,
        conflicts=conflicts,
        matched_rule_ids=matched_ids,
        reason_code=reason_code,
        cache_hit=cache_hit,
    )
