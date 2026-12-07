"""Service facade for multi-turn bridge stay-cable query resolution."""

from __future__ import annotations

from typing import Any, Sequence

from bridge_inspect_rag.core import compute_config_hash

from .contracts import MeasuredMetric, QueryTurn, ResolvedStayQuery, TokenOffsetSpan
from .stay_query_lexer import (
    extract_metrics_with_offsets,
    merge_dialogue_context,
    tokenize_with_offsets,
)


class CableStayResolverService:
    """Resolves multi-turn bridge inspection questions into normalized queries with exact offsets."""

    def __init__(self, tokenizer_config: dict[str, Any] | None = None) -> None:
        cfg = tokenizer_config or {}
        self.nfkc_normalize = bool(cfg.get("nfkc_normalize", True))
        self.unit_canonicalization = bool(cfg.get("unit_canonicalization", True))
        self.max_history_turns = max(1, int(cfg.get("max_history_turns", 6)))
        self.coreference_decay = float(cfg.get("coreference_decay", 0.72))
        self.tokenizer_hash = compute_config_hash(
            {
                "nfkc_normalize": self.nfkc_normalize,
                "unit_canonicalization": self.unit_canonicalization,
                "max_history_turns": self.max_history_turns,
                "coreference_decay": self.coreference_decay,
            }
        )

    def extract_span_tokens(self, raw_text: str) -> tuple[str, list[TokenOffsetSpan]]:
        """Tokenize single raw text preserving exact [start, end) raw character indices."""
        return tokenize_with_offsets(raw_text, enable_nfkc=self.nfkc_normalize)

    def resolve_dialogue(self, turns: Sequence[QueryTurn | dict[str, Any] | str]) -> ResolvedStayQuery:
        """Resolve a multi-turn inspection dialogue into structured query & spans."""
        normalized_turns: list[QueryTurn] = []
        for idx, item in enumerate(turns):
            if isinstance(item, QueryTurn):
                normalized_turns.append(item)
            elif isinstance(item, str):
                normalized_turns.append(QueryTurn(turn_index=idx, raw_text=item))
            else:
                normalized_turns.append(
                    QueryTurn(
                        turn_index=int(item.get("turn_index", idx)),
                        raw_text=str(item.get("raw_text", "")),
                        role=str(item.get("role", "engineer")),
                        timestamp=str(item.get("timestamp", "")),
                    )
                )

        if not normalized_turns:
            return ResolvedStayQuery(
                raw_latest_text="",
                normalized_text="",
                tokenizer_hash=self.tokenizer_hash,
                turn_count=0,
            )

        window = sorted(normalized_turns, key=lambda t: t.turn_index)[-self.max_history_turns :]
        latest = window[-1]
        turn_texts = [t.raw_text for t in window]
        norm_latest, token_spans = tokenize_with_offsets(
            latest.raw_text,
            enable_nfkc=self.nfkc_normalize,
        )
        coref_used, sections, lots, components, defects, term_weights = merge_dialogue_context(
            window,
            coreference_decay=self.coreference_decay,
        )
        metrics: list[MeasuredMetric] = []
        if self.unit_canonicalization:
            latest_metrics = extract_metrics_with_offsets(latest.raw_text, enable_nfkc=self.nfkc_normalize)
            if latest_metrics:
                metrics = [
                    MeasuredMetric(
                        metric_name=m.metric_name,
                        value=m.value,
                        raw_unit=m.raw_unit,
                        canonical_value=m.canonical_value,
                        canonical_unit=m.canonical_unit,
                        start=m.start,
                        end=m.end,
                        raw_slice=m.raw_slice,
                        turn_index=len(window) - 1,
                    )
                    for m in latest_metrics
                ]
            elif coref_used:
                for pos in range(len(window) - 2, -1, -1):
                    prior_metrics = extract_metrics_with_offsets(
                        window[pos].raw_text,
                        enable_nfkc=self.nfkc_normalize,
                    )
                    if prior_metrics:
                        metrics = [
                            MeasuredMetric(
                                metric_name=m.metric_name,
                                value=m.value,
                                raw_unit=m.raw_unit,
                                canonical_value=m.canonical_value,
                                canonical_unit=m.canonical_unit,
                                start=m.start,
                                end=m.end,
                                raw_slice=m.raw_slice,
                                turn_index=pos,
                            )
                            for m in prior_metrics
                        ]
                        break
        expanded_terms = sorted(term_weights.keys(), key=lambda t: (-term_weights[t], t))

        return ResolvedStayQuery(
            raw_latest_text=latest.raw_text,
            normalized_text=norm_latest,
            token_spans=token_spans,
            expanded_terms=expanded_terms,
            term_weights=term_weights,
            bridge_sections=sections,
            contract_lots=lots,
            component_types=components,
            defect_modes=defects,
            metrics=metrics,
            turn_texts=turn_texts,
            coreference_used=coref_used,
            turn_count=len(window),
            tokenizer_hash=self.tokenizer_hash,
        )
