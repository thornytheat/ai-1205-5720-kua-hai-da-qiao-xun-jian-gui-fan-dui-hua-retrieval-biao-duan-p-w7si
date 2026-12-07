"""Data contracts for multi-turn bridge inspection query resolution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryTurn:
    """Single engineer or system turn in an inspection dialogue."""

    turn_index: int
    raw_text: str
    role: str = "engineer"
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "raw_text": self.raw_text,
            "role": self.role,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class TokenOffsetSpan:
    """Normalized token mapped back to exact [start, end) raw character coordinates."""

    token: str
    canonical: str
    start: int
    end: int
    raw_slice: str
    kind: str = "term"

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "canonical": self.canonical,
            "start": self.start,
            "end": self.end,
            "raw_slice": self.raw_slice,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class MeasuredMetric:
    """Extracted physical inspection measurement normalized to SI/bridge units."""

    metric_name: str
    value: float
    raw_unit: str
    canonical_value: float
    canonical_unit: str
    start: int
    end: int
    raw_slice: str
    turn_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "value": self.value,
            "raw_unit": self.raw_unit,
            "canonical_value": round(self.canonical_value, 6),
            "canonical_unit": self.canonical_unit,
            "start": self.start,
            "end": self.end,
            "raw_slice": self.raw_slice,
            "turn_index": self.turn_index,
        }


@dataclass(frozen=True)
class ResolvedStayQuery:
    """Structured resolution output across dialogue turns with exact character spans."""

    raw_latest_text: str
    normalized_text: str
    token_spans: list[TokenOffsetSpan] = field(default_factory=list)
    expanded_terms: list[str] = field(default_factory=list)
    term_weights: dict[str, float] = field(default_factory=dict)
    bridge_sections: list[str] = field(default_factory=list)
    contract_lots: list[str] = field(default_factory=list)
    component_types: list[str] = field(default_factory=list)
    defect_modes: list[str] = field(default_factory=list)
    metrics: list[MeasuredMetric] = field(default_factory=list)
    turn_texts: list[str] = field(default_factory=list)
    coreference_used: bool = False
    turn_count: int = 1
    tokenizer_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_latest_text": self.raw_latest_text,
            "normalized_text": self.normalized_text,
            "token_spans": [t.to_dict() for t in self.token_spans],
            "expanded_terms": list(self.expanded_terms),
            "term_weights": {k: round(v, 4) for k, v in self.term_weights.items()},
            "bridge_sections": list(self.bridge_sections),
            "contract_lots": list(self.contract_lots),
            "component_types": list(self.component_types),
            "defect_modes": list(self.defect_modes),
            "metrics": [m.to_dict() for m in self.metrics],
            "coreference_used": self.coreference_used,
            "turn_count": self.turn_count,
            "tokenizer_hash": self.tokenizer_hash,
        }
