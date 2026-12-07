"""Half-open [effective_from, effective_to) interval evaluation and overlap conflict detector."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from bridge_inspect_rag.core import ReasonCode, parse_utc_timestamp

from .contracts import (
    EpochOverlapConflict,
    EpochPruneReport,
    ManualClauseRecord,
    PrunedClauseOutcome,
)

ABOLISHED_STATUSES = {"ABOLISHED", "REVOKED", "SUPERSEDED", "RETIRED"}


def is_effective_at(clause: ManualClauseRecord, as_of_utc: float) -> tuple[bool, str]:
    """Check half-open [effective_from, effective_to) membership and revocation status."""
    status_upper = clause.status.upper()
    if status_upper in ABOLISHED_STATUSES:
        return False, ReasonCode.CLAUSE_ABOLISHED.value

    start_utc = parse_utc_timestamp(clause.effective_from)
    if as_of_utc < start_utc:
        return False, ReasonCode.CLAUSE_NOT_YET_EFFECTIVE.value

    if clause.effective_to is not None:
        end_utc = parse_utc_timestamp(clause.effective_to)
        if as_of_utc >= end_utc:
            return False, ReasonCode.CLAUSE_ABOLISHED.value

    return True, ReasonCode.OK.value


def detect_family_overlaps(
    clauses: Iterable[ManualClauseRecord],
) -> tuple[list[EpochOverlapConflict], dict[str, str]]:
    """Detect overlapping validity intervals inside each clause family and pick deterministic winner."""
    by_family: dict[str, list[ManualClauseRecord]] = defaultdict(list)
    for clause in clauses:
        if clause.status.upper() in ABOLISHED_STATUSES:
            continue
        by_family[clause.family_id].append(clause)

    conflicts: list[EpochOverlapConflict] = []
    losers_by_clause: dict[str, str] = {}

    for family_id, group in sorted(by_family.items()):
        if len(group) < 2:
            continue
        parsed_rows = []
        for item in group:
            s_utc = parse_utc_timestamp(item.effective_from)
            e_utc = parse_utc_timestamp(item.effective_to) if item.effective_to is not None else float("inf")
            parsed_rows.append((s_utc, e_utc, item))
        parsed_rows.sort(key=lambda row: (row[0], row[1], row[2].clause_id))

        for i in range(len(parsed_rows)):
            s1, e1, c1 = parsed_rows[i]
            for j in range(i + 1, len(parsed_rows)):
                s2, e2, c2 = parsed_rows[j]
                ov_start = max(s1, s2)
                ov_end = min(e1, e2)
                if ov_start < ov_end:
                    # Deterministic winner: higher manual_version, then later effective_from, then clause_id.
                    winner, loser = sorted(
                        [c1, c2],
                        key=lambda c: (-int(c.manual_version), -parse_utc_timestamp(c.effective_from), c.clause_id),
                    )
                    losers_by_clause[loser.clause_id] = winner.clause_id
                    conflicts.append(
                        EpochOverlapConflict(
                            family_id=family_id,
                            clause_a=c1.clause_id,
                            clause_b=c2.clause_id,
                            overlap_start=ov_start,
                            overlap_end=None if ov_end == float("inf") else ov_end,
                            winning_clause_id=winner.clause_id,
                            resolution=f"Selected higher manual_version ({winner.clause_id}) over overlapping {loser.clause_id}",
                        )
                    )
    return conflicts, losers_by_clause


def prune_clauses_at_epoch(
    clauses: list[ManualClauseRecord],
    as_of_iso: str,
    manual_epoch_hash: str,
    cache_hit: bool = False,
    manual_epoch_version: int = 0,
) -> EpochPruneReport:
    """Filter manual clauses to only those active at as_of_iso under half-open semantics."""
    as_of_utc = parse_utc_timestamp(as_of_iso)
    conflicts, losers = detect_family_overlaps(clauses)

    active: list[ManualClauseRecord] = []
    outcomes: list[PrunedClauseOutcome] = []
    abolished_count = 0

    for clause in sorted(clauses, key=lambda c: c.clause_id):
        effective, reason = is_effective_at(clause, as_of_utc)
        if not effective:
            abolished_count += 1
            outcomes.append(
                PrunedClauseOutcome(
                    clause_id=clause.clause_id,
                    family_id=clause.family_id,
                    verdict="PRUNED",
                    reason_code=reason,
                )
            )
            continue

        if clause.clause_id in losers:
            # Check whether the winning clause is also active at as_of_utc; if so, suppress loser.
            winner_id = losers[clause.clause_id]
            winner = next((c for c in clauses if c.clause_id == winner_id), None)
            if winner is not None and is_effective_at(winner, as_of_utc)[0]:
                abolished_count += 1
                outcomes.append(
                    PrunedClauseOutcome(
                        clause_id=clause.clause_id,
                        family_id=clause.family_id,
                        verdict="PRUNED",
                        reason_code=ReasonCode.EPOCH_OVERLAP_CONFLICT.value,
                    )
                )
                continue

        active.append(clause)
        outcomes.append(
            PrunedClauseOutcome(
                clause_id=clause.clause_id,
                family_id=clause.family_id,
                verdict="ACTIVE",
                reason_code=ReasonCode.OK.value,
            )
        )

    return EpochPruneReport(
        as_of_iso=as_of_iso,
        as_of_utc=as_of_utc,
        manual_epoch_hash=manual_epoch_hash,
        active_clauses=active,
        pruned_outcomes=outcomes,
        overlap_conflicts=conflicts,
        active_count=len(active),
        abolished_count=abolished_count,
        cache_hit=cache_hit,
        manual_epoch_version=int(manual_epoch_version or 0),
    )
