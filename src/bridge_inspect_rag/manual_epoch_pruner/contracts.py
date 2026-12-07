"""Data contracts for maintenance manual temporal validity pruning."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ManualClauseRecord:
    """Single maintenance manual clause with half-open [effective_from, effective_to) validity."""

    clause_id: str
    family_id: str
    manual_version: int
    title: str
    text: str
    section_code: str
    contract_lot: str
    effective_from: str
    effective_to: str | None = None
    status: str = "ACTIVE"  # ACTIVE, ABOLISHED, REVOKED, SUPERSEDED
    component_type: str = ""
    thresholds: dict[str, Any] = field(default_factory=dict)
    ips_propensity: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "family_id": self.family_id,
            "manual_version": self.manual_version,
            "title": self.title,
            "text": self.text,
            "section_code": self.section_code,
            "contract_lot": self.contract_lot,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "status": self.status,
            "component_type": self.component_type,
            "thresholds": dict(self.thresholds),
            "ips_propensity": self.ips_propensity,
        }


@dataclass(frozen=True)
class EpochOverlapConflict:
    """Detected temporal overlap between two active clauses in the same clause family."""

    family_id: str
    clause_a: str
    clause_b: str
    overlap_start: float
    overlap_end: float | None
    winning_clause_id: str
    resolution: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "clause_a": self.clause_a,
            "clause_b": self.clause_b,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "winning_clause_id": self.winning_clause_id,
            "resolution": self.resolution,
        }


@dataclass(frozen=True)
class PrunedClauseOutcome:
    """Disposition for each evaluated manual clause at query timestamp."""

    clause_id: str
    family_id: str
    verdict: str  # "ACTIVE" or "PRUNED"
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "family_id": self.family_id,
            "verdict": self.verdict,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class EpochPruneReport:
    """Summary of active vs abolished/pruned clauses at a specific UTC inspection timestamp."""

    as_of_iso: str
    as_of_utc: float
    manual_epoch_hash: str
    active_clauses: list[ManualClauseRecord] = field(default_factory=list)
    pruned_outcomes: list[PrunedClauseOutcome] = field(default_factory=list)
    overlap_conflicts: list[EpochOverlapConflict] = field(default_factory=list)
    active_count: int = 0
    abolished_count: int = 0
    cache_hit: bool = False
    manual_epoch_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_iso": self.as_of_iso,
            "as_of_utc": self.as_of_utc,
            "manual_epoch_hash": self.manual_epoch_hash,
            "active_clauses": [c.to_dict() for c in self.active_clauses],
            "pruned_outcomes": [p.to_dict() for p in self.pruned_outcomes],
            "overlap_conflicts": [o.to_dict() for o in self.overlap_conflicts],
            "active_count": self.active_count,
            "abolished_count": self.abolished_count,
            "cache_hit": self.cache_hit,
            "manual_epoch_version": self.manual_epoch_version,
        }
