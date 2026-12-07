"""Data contracts for optimistic WAL ledger mutations and epoch invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerMutationReceipt:
    """Result of committing a manual epoch or ACL rule mutation under optimistic locking."""

    event_type: str
    domain_key: str
    previous_version: int
    new_version: int
    epoch_hash: str
    affected_ids: list[str] = field(default_factory=list)
    invalidated_caches: dict[str, int] = field(default_factory=dict)
    audit_event_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "domain_key": self.domain_key,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "epoch_hash": self.epoch_hash,
            "affected_ids": list(self.affected_ids),
            "invalidated_caches": dict(self.invalidated_caches),
            "audit_event_id": self.audit_event_id,
        }


@dataclass(frozen=True)
class LedgerSnapshotState:
    """Current version and hash state across manual epoch and bridge ACL domains."""

    manual_version: int
    manual_epoch_hash: str
    acl_version: int
    acl_epoch_hash: str
    clause_count: int
    acl_rule_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "manual_version": self.manual_version,
            "manual_epoch_hash": self.manual_epoch_hash,
            "acl_version": self.acl_version,
            "acl_epoch_hash": self.acl_epoch_hash,
            "clause_count": self.clause_count,
            "acl_rule_count": self.acl_rule_count,
        }
