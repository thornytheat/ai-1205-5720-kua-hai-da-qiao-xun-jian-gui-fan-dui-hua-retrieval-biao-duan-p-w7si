"""Service facade for temporal manual clause pruning and epoch cache invalidation."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import EpochPruneReport, ManualClauseRecord
from .epoch_pruner import prune_clauses_at_epoch


class ManualEpochPrunerService:
    """Filters maintenance manual clauses using half-open intervals and epoch-hash caching."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], EpochPruneReport] = {}

    def invalidate_cache(self, reason: str = "manual_epoch_updated") -> int:
        """Drop cached pruning snapshots when a manual version is published or revoked."""
        cleared = len(self._cache)
        self._cache.clear()
        return cleared

    def cache_stats(self) -> dict[str, int]:
        return {"cached_prune_reports": len(self._cache)}

    @staticmethod
    def _coerce_clause(item: ManualClauseRecord | dict[str, Any]) -> ManualClauseRecord:
        if isinstance(item, ManualClauseRecord):
            return item
        return ManualClauseRecord(
            clause_id=str(item["clause_id"]),
            family_id=str(item["family_id"]),
            manual_version=int(item.get("manual_version", 1)),
            title=str(item.get("title", "")),
            text=str(item["text"]),
            section_code=str(item.get("section_code", "*")),
            contract_lot=str(item.get("contract_lot", "*")),
            effective_from=str(item["effective_from"]),
            effective_to=item.get("effective_to"),
            status=str(item.get("status", "ACTIVE")),
            component_type=str(item.get("component_type", "")),
            thresholds=dict(item.get("thresholds", {})),
            ips_propensity=float(item.get("ips_propensity", 1.0)),
        )

    def prune_for_timestamp(
        self,
        clauses: Sequence[ManualClauseRecord | dict[str, Any]],
        as_of_iso: str,
        manual_epoch_hash: str,
        manual_epoch_version: int = 0,
    ) -> EpochPruneReport:
        """Return only active, non-abolished clauses at as_of_iso with overlap conflict traces."""
        key = (manual_epoch_hash, as_of_iso.strip())
        if key in self._cache:
            cached = self._cache[key]
            return EpochPruneReport(
                as_of_iso=cached.as_of_iso,
                as_of_utc=cached.as_of_utc,
                manual_epoch_hash=cached.manual_epoch_hash,
                active_clauses=list(cached.active_clauses),
                pruned_outcomes=list(cached.pruned_outcomes),
                overlap_conflicts=list(cached.overlap_conflicts),
                active_count=cached.active_count,
                abolished_count=cached.abolished_count,
                cache_hit=True,
                manual_epoch_version=cached.manual_epoch_version or manual_epoch_version,
            )

        parsed = [self._coerce_clause(item) for item in clauses]
        report = prune_clauses_at_epoch(
            clauses=parsed,
            as_of_iso=as_of_iso,
            manual_epoch_hash=manual_epoch_hash,
            cache_hit=False,
            manual_epoch_version=manual_epoch_version,
        )
        self._cache[key] = report
        return report
