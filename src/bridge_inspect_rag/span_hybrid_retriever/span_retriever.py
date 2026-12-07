"""BM25 + dense semantic RRF/Z-score fusion, stabilized LogSumExp, and OOD rejection."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from typing import Iterable, Sequence

from .contracts import CandidateRetrievalHit, IndexedClauseSpan

_DOC_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) without overflow/underflow under extreme logits."""
    if not logits:
        return float("-inf")
    finite = [float(x) for x in logits if math.isfinite(x)]
    if not finite:
        if any(x == float("inf") for x in logits):
            return float("inf")
        return float("-inf")
    m = max(finite)
    total = sum(math.exp(x - m) for x in finite)
    return m + math.log(total)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute numerically stable temperature-scaled softmax probabilities."""
    if not logits:
        return []
    temp = max(float(temperature), 1e-6)
    scaled = [float(x) / temp for x in logits]
    m = max(scaled)
    exps = [math.exp(max(x - m, -700.0)) for x in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(logits)
        return [uniform] * len(logits)
    return [val / denom for val in exps]


def expected_calibration_error(probs: Sequence[float], labels: Sequence[int], n_bins: int = 5) -> float:
    """Compute Expected Calibration Error (ECE) over equal-width confidence bins."""
    if not probs or len(probs) != len(labels):
        return 0.0
    n = len(probs)
    bins: list[list[tuple[float, int]]] = [[] for _ in range(max(1, n_bins))]
    for p, y in zip(probs, labels):
        clipped = min(max(float(p), 0.0), 1.0)
        b_idx = min(int(clipped * len(bins)), len(bins) - 1)
        bins[b_idx].append((clipped, int(y)))
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(p for p, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_conf - avg_acc)
    return ece


def welford_z_scores(values: Sequence[float], std_floor: float = 1e-6) -> list[float]:
    """Compute single-pass Welford mean/std and Z-score normalize heterogeneous scores."""
    n = len(values)
    if n == 0:
        return []
    if n == 1:
        return [0.0]
    mean = 0.0
    m2 = 0.0
    for i, raw in enumerate(values, start=1):
        val = float(raw)
        delta = val - mean
        mean += delta / i
        m2 += delta * (val - mean)
    variance = m2 / n
    std = math.sqrt(max(variance, 0.0))
    if std < std_floor:
        return [0.0] * n
    return [(float(v) - mean) / std for v in values]


def tokenize_clause_text(text: str) -> list[str]:
    """Tokenize clause text into normalized ASCII tokens and CJK bigrams/unigrams."""
    norm = unicodedata.normalize("NFKC", text)
    tokens: list[str] = []
    for match in _DOC_WORD_RE.finditer(norm):
        seg = match.group(0)
        if seg.isascii():
            tokens.append(seg.lower())
        elif len(seg) == 1:
            tokens.append(seg)
        else:
            for i in range(len(seg) - 1):
                tokens.append(seg[i : i + 2])
    return tokens


def find_clause_matched_spans(clause_text: str, query_terms: Iterable[str]) -> list[dict[str, object]]:
    """Locate exact [start, end) character spans in clause_text for query evidence alignment."""
    norm_clause = unicodedata.normalize("NFKC", clause_text)
    if len(norm_clause) != len(clause_text):
        # Clause bodies are stored cleanly, but keep safe search on clause_text first.
        search_text = clause_text
    else:
        search_text = clause_text
    lowered = search_text.lower()
    hits: list[dict[str, object]] = []
    seen: set[tuple[int, int]] = set()
    for term in query_terms:
        clean = term.strip()
        if len(clean) < 2:
            continue
        needle = clean.lower()
        pos = lowered.find(needle)
        if pos >= 0:
            end = pos + len(clean)
            if (pos, end) not in seen:
                seen.add((pos, end))
                hits.append(
                    {
                        "term": clean,
                        "start": pos,
                        "end": end,
                        "slice": clause_text[pos:end],
                    }
                )
    hits.sort(key=lambda item: (int(item["start"]), int(item["end"])))
    return hits[:12]


def _hash_feature_vector(weighted_terms: Iterable[tuple[str, float]], dim: int = 64) -> list[float]:
    """Build deterministic L2-normalized signed feature-hashed vector (pure Python 3.11)."""
    vec = [0.0] * dim
    for term, weight in weighted_terms:
        if not term or weight == 0.0:
            continue
        digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * float(weight)
        # Add character trigrams for subword semantic robustness.
        if len(term) >= 3:
            for i in range(len(term) - 2):
                tri = term[i : i + 3]
                d2 = hashlib.blake2b(tri.encode("utf-8"), digest_size=8).digest()
                b2 = int.from_bytes(d2[:4], "big") % dim
                s2 = 1.0 if (d2[4] & 1) == 0 else -1.0
                vec[b2] += s2 * float(weight) * 0.35
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [v / norm for v in vec]


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(vec_a, vec_b))


class HybridClauseIndex:
    """In-memory BM25 + dense semantic index over pre-filtered authorized clauses."""

    def __init__(
        self,
        clauses: Sequence[IndexedClauseSpan],
        dense_dim: int = 64,
        bm25_k1: float = 1.45,
        bm25_b: float = 0.75,
    ) -> None:
        self.clauses = list(clauses)
        self.dense_dim = dense_dim
        self.bm25_k1 = bm25_k1
        self.bm25_b = bm25_b
        self.doc_tokens: list[Counter[str]] = []
        self.doc_lengths: list[int] = []
        self.df: Counter[str] = Counter()
        self.dense_vectors: list[list[float]] = []

        for clause in self.clauses:
            combined = f"{clause.title} {clause.component_type} {clause.text}"
            toks = tokenize_clause_text(combined)
            tf = Counter(toks)
            self.doc_tokens.append(tf)
            self.doc_lengths.append(len(toks))
            for tok in tf:
                self.df[tok] += 1
            weighted = [(tok, 1.0 + math.log1p(cnt)) for tok, cnt in tf.items()]
            self.dense_vectors.append(_hash_feature_vector(weighted, dim=self.dense_dim))

        n_docs = len(self.clauses)
        self.avg_dl = (sum(self.doc_lengths) / n_docs) if n_docs > 0 else 1.0
        self.idf: dict[str, float] = {
            tok: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for tok, freq in self.df.items()
        }

    def score_all(
        self,
        query_term_weights: dict[str, float],
        rrf_k: int = 60,
        bm25_z_weight: float = 0.42,
        dense_z_weight: float = 0.38,
        rrf_weight: float = 0.20,
        ips_gamma: float = 0.35,
        temperature: float = 1.65,
        bm25_scale: float = 1.0,
        dense_scale: float = 1.0,
    ) -> tuple[list[CandidateRetrievalHit], float, float, float]:
        """Compute hybrid Z-score + RRF + IPS scores and calibrated probabilities."""
        if not self.clauses:
            return [], 0.0, 0.0, 0.0

        q_vec = _hash_feature_vector(query_term_weights.items(), dim=self.dense_dim)
        q_terms = set(query_term_weights.keys())

        bm25_raws: list[float] = []
        dense_raws: list[float] = []
        overlaps: list[float] = []

        for idx, clause in enumerate(self.clauses):
            tf_map = self.doc_tokens[idx]
            dl = self.doc_lengths[idx]
            bm25 = 0.0
            matched_weight = 0.0
            total_q_weight = sum(query_term_weights.values()) or 1.0

            for term, q_w in query_term_weights.items():
                tf = tf_map.get(term, 0)
                if tf <= 0:
                    continue
                matched_weight += q_w
                idf = self.idf.get(term, 0.25)
                denom = tf + self.bm25_k1 * (1.0 - self.bm25_b + self.bm25_b * (dl / max(self.avg_dl, 1.0)))
                bm25 += q_w * idf * (tf * (self.bm25_k1 + 1.0)) / max(denom, 1e-9)

            cos_val = max(0.0, cosine_similarity(q_vec, self.dense_vectors[idx]))
            bm25_raws.append(bm25 * bm25_scale)
            dense_raws.append(cos_val * dense_scale)
            overlaps.append(matched_weight / total_q_weight)

        bm25_zs = welford_z_scores(bm25_raws)
        dense_zs = welford_z_scores(dense_raws)

        bm25_order = sorted(range(len(self.clauses)), key=lambda i: (-bm25_raws[i], self.clauses[i].clause_id))
        dense_order = sorted(range(len(self.clauses)), key=lambda i: (-dense_raws[i], self.clauses[i].clause_id))
        bm25_ranks = {idx: rank + 1 for rank, idx in enumerate(bm25_order)}
        dense_ranks = {idx: rank + 1 for rank, idx in enumerate(dense_order)}

        rrf_scores: list[float] = []
        ips_weights: list[float] = []
        fused_logits: list[float] = []
        relevance_logits: list[float] = []

        for idx, clause in enumerate(self.clauses):
            rrf = (1.0 / (rrf_k + bm25_ranks[idx])) + (1.0 / (rrf_k + dense_ranks[idx]))
            ips_w = (1.0 / max(clause.ips_propensity, 0.25)) ** ips_gamma
            # Scale-invariant Z-score + RRF fusion multiplied by bounded IPS debiasing factor.
            z_rrf_score = (
                bm25_z_weight * bm25_zs[idx]
                + dense_z_weight * dense_zs[idx]
                + rrf_weight * (rrf * rrf_k)
            ) * ips_w
            # Unscaled intrinsic relevance logit for OOD energy + null-class calibration.
            raw_bm25_unscaled = bm25_raws[idx] / max(bm25_scale, 1e-9)
            raw_dense_unscaled = dense_raws[idx] / max(dense_scale, 1e-9)
            rel_logit = (4.8 * raw_dense_unscaled) + (2.0 * min(raw_bm25_unscaled / 4.0, 2.5)) + (1.5 * overlaps[idx])
            rrf_scores.append(rrf)
            ips_weights.append(ips_w)
            fused_logits.append(z_rrf_score)
            relevance_logits.append(rel_logit)

        # Include explicit null/OOD background logit so low-relevance OOD queries collapse safely.
        null_logit = 2.15
        probs_with_null = stable_softmax([*relevance_logits, null_logit], temperature=temperature)
        clause_probs = probs_with_null[:-1]
        energy_score = -max(temperature, 1e-6) * stable_logsumexp([l / max(temperature, 1e-6) for l in relevance_logits])

        hits: list[CandidateRetrievalHit] = []
        for idx, clause in enumerate(self.clauses):
            matched_spans = find_clause_matched_spans(clause.text, q_terms)
            hits.append(
                CandidateRetrievalHit(
                    clause_id=clause.clause_id,
                    family_id=clause.family_id,
                    section_code=clause.section_code,
                    contract_lot=clause.contract_lot,
                    manual_version=clause.manual_version,
                    title=clause.title,
                    text=clause.text,
                    bm25_raw=bm25_raws[idx],
                    bm25_z=bm25_zs[idx],
                    dense_raw=dense_raws[idx],
                    dense_z=dense_zs[idx],
                    rrf_score=rrf_scores[idx],
                    ips_weight=ips_weights[idx],
                    fused_logit=fused_logits[idx],
                    calibrated_prob=clause_probs[idx],
                    matched_clause_spans=matched_spans,
                    thresholds=dict(clause.thresholds),
                )
            )

        hits.sort(
            key=lambda h: (
                -h.fused_logit,
                -h.calibrated_prob,
                h.clause_id,
            )
        )
        max_hybrid_sim = max(
            (0.55 * (dense_raws[i] / max(dense_scale, 1e-9)) + 0.45 * min((bm25_raws[i] / max(bm25_scale, 1e-9)) / 6.0, 1.0))
            for i in range(len(self.clauses))
        )
        max_overlap = max(overlaps) if overlaps else 0.0
        return hits, energy_score, max_hybrid_sim, max_overlap
