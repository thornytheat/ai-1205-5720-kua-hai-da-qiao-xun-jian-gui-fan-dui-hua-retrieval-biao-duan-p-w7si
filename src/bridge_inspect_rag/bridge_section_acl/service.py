"""Service facade for bridge-section ACL evaluation and epoch-hash cache invalidation."""

from __future__ import annotations

from typing import Any, Sequence

from bridge_inspect_rag.core import compute_config_hash, parse_utc_timestamp

from .contracts import AclEvaluationDecision, AclRule, EngineerIdentity
from .section_acl import arbitrate_target_rules, evaluate_section_matrix


class BridgeSectionAclService:
    """Pre-retrieval bridge section & contract lot ACL evaluator with epoch-keyed caching."""

    def __init__(self, acl_config: dict[str, Any] | None = None) -> None:
        cfg = acl_config or {}
        self.deny_overrides_allow = bool(cfg.get("deny_overrides_allow", True))
        self.default_effect = str(cfg.get("default_effect", "DENY")).upper()
        self.policy_hash = compute_config_hash(
            {
                "deny_overrides_allow": self.deny_overrides_allow,
                "default_effect": self.default_effect,
            }
        )
        self._compiled_cache: dict[str, tuple[AclRule, ...]] = {}
        self._decision_cache: dict[tuple[str, str, str, str], AclEvaluationDecision] = {}

    def invalidate_cache(self, reason: str = "epoch_changed") -> int:
        """Clear compiled rules and cached decisions on ACL epoch updates."""
        cleared = len(self._compiled_cache) + len(self._decision_cache)
        self._compiled_cache.clear()
        self._decision_cache.clear()
        return cleared

    def cache_stats(self) -> dict[str, int]:
        return {
            "compiled_epochs": len(self._compiled_cache),
            "cached_decisions": len(self._decision_cache),
        }

    def _compile_rules(self, rules: Sequence[AclRule | dict[str, Any]], acl_epoch_hash: str) -> tuple[tuple[AclRule, ...], bool]:
        if acl_epoch_hash in self._compiled_cache:
            return self._compiled_cache[acl_epoch_hash], True
        parsed: list[AclRule] = []
        for raw in rules:
            if isinstance(raw, AclRule):
                parsed.append(raw)
            else:
                parsed.append(
                    AclRule(
                        rule_id=str(raw["rule_id"]),
                        role=str(raw["role"]),
                        section_code=str(raw["section_code"]),
                        contract_lot=str(raw["contract_lot"]),
                        effect=str(raw["effect"]).upper(),
                        priority_tier=int(raw.get("priority_tier", 10)),
                        policy_version=int(raw.get("policy_version", 1)),
                        valid_from=raw.get("valid_from"),
                        valid_to=raw.get("valid_to"),
                        reason=str(raw.get("reason", "")),
                    )
                )
        compiled = tuple(sorted(parsed, key=lambda r: r.rule_id))
        self._compiled_cache[acl_epoch_hash] = compiled
        return compiled, False

    def evaluate_access(
        self,
        identity: EngineerIdentity | dict[str, Any],
        rules: Sequence[AclRule | dict[str, Any]],
        candidate_targets: Sequence[tuple[str, str]],
        acl_epoch_hash: str,
        as_of_iso: str | None = None,
    ) -> AclEvaluationDecision:
        """Compute deterministic section/lot authorization decision keyed by acl_epoch_hash."""
        eng = (
            identity
            if isinstance(identity, EngineerIdentity)
            else EngineerIdentity(
                engineer_id=str(identity["engineer_id"]),
                role=str(identity["role"]),
                assigned_sections=list(identity.get("assigned_sections", [])),
                assigned_lots=list(identity.get("assigned_lots", [])),
                clearance_level=int(identity.get("clearance_level", 1)),
            )
        )
        compiled, compiled_hit = self._compile_rules(rules, acl_epoch_hash)
        targets_key = compute_config_hash(sorted(set(candidate_targets)))
        cache_key = (acl_epoch_hash, self.policy_hash, eng.engineer_id, targets_key + ":" + (as_of_iso or ""))
        if compiled_hit and cache_key in self._decision_cache:
            cached = self._decision_cache[cache_key]
            return AclEvaluationDecision(
                engineer_id=cached.engineer_id,
                role=cached.role,
                acl_epoch_hash=cached.acl_epoch_hash,
                allowed_sections=list(cached.allowed_sections),
                allowed_lots=list(cached.allowed_lots),
                denied_sections=list(cached.denied_sections),
                denied_lots=list(cached.denied_lots),
                conflicts=list(cached.conflicts),
                matched_rule_ids=list(cached.matched_rule_ids),
                reason_code=cached.reason_code,
                cache_hit=True,
            )

        as_of_utc = parse_utc_timestamp(as_of_iso) if as_of_iso else None
        decision = evaluate_section_matrix(
            identity=eng,
            rules=list(compiled),
            candidate_targets=list(candidate_targets),
            acl_epoch_hash=acl_epoch_hash,
            as_of_utc=as_of_utc,
            deny_overrides_allow=self.deny_overrides_allow,
            cache_hit=False,
        )
        self._decision_cache[cache_key] = decision
        return decision

    def check_single_target(
        self,
        role: str,
        section_code: str,
        contract_lot: str,
        rules: Sequence[AclRule | dict[str, Any]],
        acl_epoch_hash: str,
        as_of_iso: str | None = None,
    ) -> tuple[str, list[str], Any]:
        """Arbitrate a single (role, section, lot) tuple directly."""
        compiled, _ = self._compile_rules(rules, acl_epoch_hash)
        as_of_utc = parse_utc_timestamp(as_of_iso) if as_of_iso else None
        effect, matched, conflict = arbitrate_target_rules(
            rules=compiled,
            role=role,
            section_code=section_code,
            contract_lot=contract_lot,
            as_of_utc=as_of_utc,
            deny_overrides_allow=self.deny_overrides_allow,
        )
        return effect, [r.rule_id for r in matched], conflict
