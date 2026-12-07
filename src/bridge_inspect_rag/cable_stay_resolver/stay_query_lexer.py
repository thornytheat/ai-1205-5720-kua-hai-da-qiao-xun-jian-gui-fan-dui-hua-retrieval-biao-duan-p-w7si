"""Exact character-offset NFKC lexer, unit canonicalizer, and coreference resolver."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .contracts import MeasuredMetric, QueryTurn, TokenOffsetSpan

SECTION_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("北塔斜拉段", "SEC-NORTH-TOWER", "LOT-A1"),
    ("北塔", "SEC-NORTH-TOWER", "LOT-A1"),
    ("A1标段", "SEC-NORTH-TOWER", "LOT-A1"),
    ("南航道主跨", "SEC-SOUTH-SPAN", "LOT-B2"),
    ("南主跨", "SEC-SOUTH-SPAN", "LOT-B2"),
    ("B2标段", "SEC-SOUTH-SPAN", "LOT-B2"),
    ("海工深水墩台", "SEC-MARINE-PIER", "LOT-C3"),
    ("深水墩台", "SEC-MARINE-PIER", "LOT-C3"),
    ("C3标段", "SEC-MARINE-PIER", "LOT-C3"),
    ("引桥连续梁", "SEC-APPROACH-VIADUCT", "LOT-D4"),
    ("D4标段", "SEC-APPROACH-VIADUCT", "LOT-D4"),
    ("涉密防撞监控区", "SEC-CLASSIFIED-FENDER", "LOT-S0"),
    ("S0特级标段", "SEC-CLASSIFIED-FENDER", "LOT-S0"),
    ("S0标段", "SEC-CLASSIFIED-FENDER", "LOT-S0"),
)

COMPONENT_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("斜拉索", "stay_cable"),
    ("拉索", "stay_cable"),
    ("吊杆", "suspender_hanger"),
    ("短吊杆", "suspender_hanger"),
    ("箱梁", "box_girder"),
    ("钢箱梁", "box_girder"),
    ("墩台", "marine_pier"),
    ("承台", "marine_pier"),
    ("阻尼器", "damper"),
    ("锚头", "anchor_head"),
    ("支座", "bridge_bearing"),
    ("防撞设施", "fender_system"),
)

DEFECT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "索力偏差": ("索力", "超限", "换索", "张拉", "tension_deviation"),
    "索力": ("索力偏差", "换索", "tension_deviation"),
    "断丝": ("疲劳", "锚头", "换索", "wire_break"),
    "疲劳": ("断丝", "振幅", "阻尼器", "fatigue"),
    "裂缝": ("箱梁", "挠度", "灌浆", "crack_width"),
    "冲刷": ("掏空", "护底", "抛石", "pier_scour"),
    "锈蚀": ("PE护套", "除湿", "防腐", "corrosion"),
    "渗水": ("排水", "密封", "裂缝", "seepage"),
    "振动": ("涡振", "阻尼器", "风致", "vibration"),
}

ANAPHORA_MARKERS: tuple[str, ...] = (
    "它", "该索", "该构件", "上述", "那个", "这条", "该处", "同标段", "其限值", "对应规程", "怎么处理", "怎么办",
)

UNIT_CONVERSIONS: dict[str, tuple[str, float, str]] = {
    "kn": ("force", 1.0, "kN"),
    "mn": ("force", 1000.0, "kN"),
    "mpa": ("stress", 1.0, "MPa"),
    "gpa": ("stress", 1000.0, "MPa"),
    "mm": ("length", 1.0, "mm"),
    "cm": ("length", 10.0, "mm"),
    "m": ("length", 1000.0, "mm"),
    "m/s": ("velocity", 1.0, "m/s"),
    "%": ("ratio", 1.0, "%"),
}

_UNIT_REGEX = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>m/s|MPa|GPa|kN|MN|mm|cm|m|%)",
    re.IGNORECASE,
)
_WORD_REGEX = re.compile(r"[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")


def build_nfkc_offset_map(raw_text: str) -> tuple[str, list[tuple[int, int]]]:
    """Normalize raw text via NFKC while keeping exact [start, end) spans in raw_text.

    Handles full-width characters, ligatures/units (e.g. '㎜' -> 'mm'), combining marks
    (NFD sequences like 'e\\u0301'), and surrogate/emoji symbols without offset drift.
    """
    norm_chars: list[str] = []
    norm_to_raw: list[tuple[int, int]] = []
    idx = 0
    length = len(raw_text)
    while idx < length:
        end = idx + 1
        while end < length and unicodedata.combining(raw_text[end]):
            end += 1
        cluster = raw_text[idx:end]
        normalized = unicodedata.normalize("NFKC", cluster)
        if not normalized:
            idx = end
            continue
        for ch in normalized:
            norm_chars.append(ch)
            norm_to_raw.append((idx, end))
        idx = end
    return "".join(norm_chars), norm_to_raw


def _raw_span(norm_to_raw: list[tuple[int, int]], n_start: int, n_end: int) -> tuple[int, int]:
    if n_start >= n_end or not norm_to_raw:
        return 0, 0
    safe_start = max(0, min(n_start, len(norm_to_raw) - 1))
    safe_end = max(safe_start, min(n_end - 1, len(norm_to_raw) - 1))
    return norm_to_raw[safe_start][0], norm_to_raw[safe_end][1]


def tokenize_with_offsets(raw_text: str, enable_nfkc: bool = True) -> tuple[str, list[TokenOffsetSpan]]:
    """Tokenize CJK+ASCII mixed text and retain exact original [start, end) coordinates."""
    if not raw_text:
        return "", []
    if enable_nfkc:
        norm_text, norm_to_raw = build_nfkc_offset_map(raw_text)
    else:
        norm_text = raw_text
        norm_to_raw = [(i, i + 1) for i in range(len(raw_text))]

    spans: list[TokenOffsetSpan] = []
    seen_ranges: set[tuple[int, int, str]] = set()

    for match in _WORD_REGEX.finditer(norm_text):
        seg = match.group(0)
        n_start, n_end = match.start(), match.end()
        if seg.isascii():
            r_start, r_end = _raw_span(norm_to_raw, n_start, n_end)
            canon = seg.lower()
            key = (r_start, r_end, canon)
            if key not in seen_ranges:
                seen_ranges.add(key)
                spans.append(
                    TokenOffsetSpan(
                        token=seg,
                        canonical=canon,
                        start=r_start,
                        end=r_end,
                        raw_slice=raw_text[r_start:r_end],
                        kind="ascii",
                    )
                )
            continue

        # Emit known domain compound tokens first, plus CJK bigrams for fine lexical overlap.
        for kw, canonical in COMPONENT_KEYWORDS:
            pos = 0
            while True:
                found = seg.find(kw, pos)
                if found < 0:
                    break
                r_start, r_end = _raw_span(norm_to_raw, n_start + found, n_start + found + len(kw))
                key = (r_start, r_end, kw)
                if key not in seen_ranges:
                    seen_ranges.add(key)
                    spans.append(
                        TokenOffsetSpan(
                            token=kw,
                            canonical=canonical,
                            start=r_start,
                            end=r_end,
                            raw_slice=raw_text[r_start:r_end],
                            kind="component",
                        )
                    )
                pos = found + 1

        for defect in DEFECT_SYNONYMS:
            pos = 0
            while True:
                found = seg.find(defect, pos)
                if found < 0:
                    break
                r_start, r_end = _raw_span(norm_to_raw, n_start + found, n_start + found + len(defect))
                key = (r_start, r_end, defect)
                if key not in seen_ranges:
                    seen_ranges.add(key)
                    spans.append(
                        TokenOffsetSpan(
                            token=defect,
                            canonical=defect,
                            start=r_start,
                            end=r_end,
                            raw_slice=raw_text[r_start:r_end],
                            kind="defect",
                        )
                    )
                pos = found + 1

        if len(seg) == 1:
            r_start, r_end = _raw_span(norm_to_raw, n_start, n_end)
            spans.append(
                TokenOffsetSpan(
                    token=seg,
                    canonical=seg,
                    start=r_start,
                    end=r_end,
                    raw_slice=raw_text[r_start:r_end],
                    kind="cjk_char",
                )
            )
        else:
            for offset in range(len(seg) - 1):
                gram = seg[offset : offset + 2]
                r_start, r_end = _raw_span(norm_to_raw, n_start + offset, n_start + offset + 2)
                key = (r_start, r_end, gram)
                if key not in seen_ranges:
                    seen_ranges.add(key)
                    spans.append(
                        TokenOffsetSpan(
                            token=gram,
                            canonical=gram,
                            start=r_start,
                            end=r_end,
                            raw_slice=raw_text[r_start:r_end],
                            kind="cjk_bigram",
                        )
                    )
    spans.sort(key=lambda item: (item.start, item.end, item.token))
    return norm_text, spans


def extract_metrics_with_offsets(raw_text: str, enable_nfkc: bool = True) -> list[MeasuredMetric]:
    """Extract numeric measurements and convert units while preserving raw [start, end) slices."""
    if not raw_text:
        return []
    if enable_nfkc:
        norm_text, norm_to_raw = build_nfkc_offset_map(raw_text)
    else:
        norm_text = raw_text
        norm_to_raw = [(i, i + 1) for i in range(len(raw_text))]

    metrics: list[MeasuredMetric] = []
    for match in _UNIT_REGEX.finditer(norm_text):
        num_val = float(match.group("num"))
        raw_unit = match.group("unit")
        conv = UNIT_CONVERSIONS.get(raw_unit.lower())
        if conv is None:
            continue
        metric_name, factor, canon_unit = conv
        r_start, r_end = _raw_span(norm_to_raw, match.start(), match.end())
        metrics.append(
            MeasuredMetric(
                metric_name=metric_name,
                value=num_val,
                raw_unit=raw_unit,
                canonical_value=num_val * factor,
                canonical_unit=canon_unit,
                start=r_start,
                end=r_end,
                raw_slice=raw_text[r_start:r_end],
            )
        )
    return metrics


def detect_entities(norm_text: str) -> tuple[list[str], list[str], list[str], list[str]]:
    """Identify bridge sections, contract lots, components, and defect keywords in normalized text."""
    sections: list[str] = []
    lots: list[str] = []
    components: list[str] = []
    defects: list[str] = []

    for phrase, sec_code, lot_code in SECTION_PATTERNS:
        if phrase in norm_text:
            if sec_code not in sections:
                sections.append(sec_code)
            if lot_code not in lots:
                lots.append(lot_code)

    for kw, comp_code in COMPONENT_KEYWORDS:
        if kw in norm_text and comp_code not in components:
            components.append(comp_code)

    for defect in DEFECT_SYNONYMS:
        if defect in norm_text and defect not in defects:
            defects.append(defect)

    return sections, lots, components, defects


def merge_dialogue_context(
    turns: Iterable[QueryTurn],
    coreference_decay: float = 0.72,
) -> tuple[bool, list[str], list[str], list[str], list[str], dict[str, float]]:
    """Propagate prior turn bridge section, component, and defect terms for follow-up questions."""
    turn_list = sorted(turns, key=lambda t: t.turn_index)
    if not turn_list:
        return False, [], [], [], [], {}

    latest_norm, latest_spans = tokenize_with_offsets(turn_list[-1].raw_text)
    needs_coref = any(marker in latest_norm for marker in ANAPHORA_MARKERS)

    sections: list[str] = []
    lots: list[str] = []
    components: list[str] = []
    defects: list[str] = []
    weights: dict[str, float] = {}

    total_turns = len(turn_list)
    for idx, turn in enumerate(turn_list):
        age = total_turns - 1 - idx
        if age > 0 and not needs_coref and idx < total_turns - 1:
            decay = (coreference_decay ** age) * 0.45
        else:
            decay = coreference_decay ** age

        norm_t, spans_t = tokenize_with_offsets(turn.raw_text)
        sec_t, lot_t, comp_t, def_t = detect_entities(norm_t)

        if age == 0 or needs_coref:
            for item in sec_t:
                if item not in sections:
                    sections.append(item)
            for item in lot_t:
                if item not in lots:
                    lots.append(item)
            for item in comp_t:
                if item not in components:
                    components.append(item)
            for item in def_t:
                if item not in defects:
                    defects.append(item)

        for sp in spans_t:
            weights[sp.token] = max(weights.get(sp.token, 0.0), decay)
            if sp.canonical != sp.token:
                weights[sp.canonical] = max(weights.get(sp.canonical, 0.0), decay * 0.85)

        for defect in def_t:
            for syn in DEFECT_SYNONYMS.get(defect, ()):
                weights[syn] = max(weights.get(syn, 0.0), decay * 0.65)

    for sp in latest_spans:
        weights[sp.token] = max(weights.get(sp.token, 0.0), 1.0)

    return needs_coref and len(turn_list) > 1, sections, lots, components, defects, weights
