"""
TokenPak — Deterministic Retrieval Injection
============================================

Provides cache-stable retrieval by:
- Sorting results deterministically (score desc, path asc, chunk_id asc)
- Hard-capping injected tokens to a fixed budget
- Always emitting the same section header ("## Retrieved Context")

This ensures that repeated requests with semantically identical queries
produce byte-identical prompt injections, maximising Anthropic prompt cache hits.

Usage::

    from tokenpak.vault.retrieval import sort_retrieval_results, inject_retrieved_context

    results = vault_index.search(query, top_k=10)
    injection = inject_retrieved_context(results, max_tokens=4000)
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Dict, List, Optional, Tuple

from tokenpak.companion.memory.session_capsules import capsule_retrieval_score
from tokenpak.vault.ingest.schema_converter import should_serve_schema
from tokenpak.vault.progressive_disclosure import assess_intent, disclose

# ---------------------------------------------------------------------------
# Query expansion — optional; falls back to plain re.findall when unavailable
# ---------------------------------------------------------------------------
try:
    from tokenpak.vault.query_expansion import (
        expand_query as _qe_expand,
    )
    from tokenpak.vault.query_expansion import (
        tokenize as _qe_tokenize,
    )

    _QUERY_EXPANSION_AVAILABLE = True
except ImportError:
    _QUERY_EXPANSION_AVAILABLE = False

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

RETRIEVED_CONTEXT_HEADER = "## Retrieved Context"
DEFAULT_MAX_TOKENS = 4000
DEFAULT_TOP_K = 10


def _fallback_count_tokens(text: str) -> int:
    """Return a deterministic token estimate when telemetry helpers are absent."""
    return max(1, len(text) // 4)


def sort_retrieval_results(
    results: List[Tuple[Dict[str, Any], float]],
) -> List[Tuple[Dict[str, Any], float]]:
    """Sort retrieval results for cache stability.

    Ordering:
    1. BM25 score — highest first (primary)
    2. ``source_path`` — ascending (tie-break A)
    3. ``block_id`` — ascending (tie-break B)

    This guarantees byte-identical ordering across repeated requests, even
    when two blocks receive the same BM25 score.

    Args:
        results: List of (block_dict, score) tuples as returned by
                 :meth:`VaultIndex.search`.

    Returns:
        Sorted list with the same (block_dict, score) structure.
    """
    return sorted(
        results,
        key=lambda item: (
            -capsule_retrieval_score(
                item[1],
                (item[0].get("metadata") or {}).get("session_capsule")
                if isinstance(item[0].get("metadata"), dict)
                else None,
            ),
            item[0].get("source_path", ""),  # path asc
            item[0].get("block_id", ""),  # chunk_id asc
        ),
    )


def inject_retrieved_context(
    results: List[Tuple[Dict[str, Any], float]],
    max_tokens: int = DEFAULT_MAX_TOKENS,
    count_tokens_fn: Optional[Callable[[str], int]] = None,
    intent: Optional[str] = None,
) -> Tuple[str, int, List[str]]:
    """Return stable text, its complete token count and the included sources.

    The budget includes the title, source labels, separators and any ellipsis.
    An explicit overview can use a section map when no schema is available.
    Precision requests use source text. A partial source ends with an ellipsis.
    If even a labeled excerpt will not fit, return ("", 0, []).
    """
    if not results or max_tokens <= 0:
        return "", 0, []
    return _render_injection(
        sort_retrieval_results(results),
        max_tokens,
        _counter(count_tokens_fn),
        intent=intent,
        prefer_schema=should_serve_schema(intent) and not assess_intent(intent),
    )


def _counter(count_tokens_fn: Callable[[str], int] | None) -> Callable[[str], int]:
    # Any supplied callable is the counter, even a falsy one such as an empty mapping.
    return _default_counter() if count_tokens_fn is None else count_tokens_fn


def _default_counter() -> Callable[[str], int]:
    # The token LRU retains the entire input as its key. Avoid filling it with
    # overlapping excerpts of a potentially large document during a search.
    try:
        from tokenpak.core.tokens import count_tokens_uncached
    except ImportError:
        return _fallback_count_tokens
    return count_tokens_uncached


def _schema_text(block: Mapping[str, Any]) -> str | None:
    metadata = block.get("metadata")
    if not isinstance(metadata, dict):
        return None
    schema = metadata.get("schema")
    if not isinstance(schema, dict) or not schema:
        return None
    try:
        return json.dumps(
            {"doc_type": metadata.get("doc_type"), "schema": schema},
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        # A malformed optional summary need not hide a readable source.
        return None


_FIRST_WINDOW = 64

# Characters counted when an overview request compares a note with its section
# map. Shorter notes are counted whole. A longer note only needs to be shown to
# cost more than its map, and its leading part already does.
_DISCLOSURE_SAMPLE = 200_000


def _sampled(count: Callable[[str], int]) -> Callable[[str], int]:
    def measure(text: str) -> int:
        return count(text[:_DISCLOSURE_SAMPLE])

    return measure


def _measure_whole(
    prefix: str, text: str, budget: int, count: Callable[[str], int], room: int
) -> tuple[int | None, int]:
    """Return the framed count if all of *text* fits, and a length bound for an excerpt.

    Leading windows that double in size are measured first, so a source that
    cannot fit costs work in proportion to the budget, not to its size. A cut
    can cost more than the complete text, so the complete text is measured
    too when it is at most twice the window that did not fit.
    """
    window = max(_FIRST_WINDOW, room * 4)
    while window < len(text):
        if count(prefix + text[:window]) > budget:
            if len(text) <= 2 * window:
                break
            return None, window
        window *= 2
    total = count(prefix + text)
    return (total if total <= budget else None), len(text)


def _fit_excerpt(
    prefix: str, content: str, budget: int, count: Callable[[str], int], room: int
) -> tuple[str, int]:
    """Measure complete candidates. Never split a Unicode code point or a label."""
    if not content or content.isspace():
        return "", 0
    total, limit = _measure_whole(prefix, content, budget, count, room)
    if total is not None:
        return prefix + content, total

    # An estimate is useful for choosing the first probe, never for acceptance.
    # Expand for compressible input and shrink for dense text. Even a non-additive
    # tokenizer only returns a candidate that has been measured with its framing.
    best = ("", 0)
    low, high = 1, min(limit, len(content) - 1)
    probe = min(high, max(1, room * 4))
    while low <= high:
        part = content[:probe].rstrip()
        candidate = prefix + part + "…"
        used = count(candidate)
        if used <= budget:
            if part:
                best = (candidate, used)
            low = probe + 1
        else:
            high = probe - 1
        probe = (low + high) // 2
    return best


def _render_injection(
    rows: Iterable[tuple[Mapping[str, Any], float]],
    budget: int,
    count: Callable[[str], int],
    *,
    intent: str | None = None,
    prefer_schema: bool = False,
) -> tuple[str, int, list[str]]:
    """Fit ranked sources without reordering, trusting cached sizes or mutating blocks."""
    if budget <= 0:
        return "", 0, []
    header = f"\n\n{RETRIEVED_CONTEXT_HEADER}\n"
    text = ""
    used = 0
    refs: list[str] = []
    for block, score in rows:
        path = str(block.get("source_path") or block.get("block_id") or "unknown")
        prefix = (
            text + "\n\n" if text else header
        ) + f"--- [{path}] (relevance: {score:.1f}) ---\n"
        prefix_tokens = count(prefix)
        if prefix_tokens > budget:
            # Measure no source text when even its label cannot fit. A shorter
            # path or a later result might still fit.
            continue
        room = budget - prefix_tokens
        schema = _schema_text(block) if prefer_schema else None
        candidate, total = "", 0
        if schema is not None:
            fitted, _ = _measure_whole(prefix, schema, budget, count, room)
            if fitted is not None:
                candidate, total = prefix + schema, fitted

        if not candidate:
            raw = block.get("content")
            if raw is None:
                continue
            content = raw if isinstance(raw, str) else str(raw)
            if prefer_schema and intent and content and not content.isspace():
                content, _ = disclose(
                    content, request=intent, source_path=path, count_tokens_fn=_sampled(count)
                )
            candidate, total = _fit_excerpt(prefix, content, budget, count, room)

        if not candidate:
            # A shorter path or later result might still fit.
            continue
        text, used = candidate, total
        refs.append(path)
        if used == budget:
            break
    return text, used, refs


def measure_injection_consistency(
    injection_fn: Callable[[str], Tuple[str, int, List[str]]],
    query: str,
    runs: int = 5,
) -> Dict[str, Any]:
    """Run the injection function N times and measure consistency.

    Args:
        injection_fn: Callable(query) -> (text, tokens, refs)
        query: The search query to use.
        runs: Number of repeated runs.

    Returns:
        Dict with keys:
            - ``consistent``: bool — True if all injections are identical
            - ``unique_texts``: number of distinct injection texts
            - ``tokens_per_run``: list of token counts
            - ``avg_tokens``: float average
    """
    texts = []
    token_counts = []

    for _ in range(runs):
        text, tokens, _ = injection_fn(query)
        texts.append(text)
        token_counts.append(tokens)

    unique_texts = len(set(texts))
    return {
        "consistent": unique_texts == 1,
        "unique_texts": unique_texts,
        "tokens_per_run": token_counts,
        "avg_tokens": sum(token_counts) / len(token_counts) if token_counts else 0,
    }


# ===========================================================================
# Multi-Signal Scoring + Coverage Score
# ===========================================================================


# ---------------------------------------------------------------------------
# Scoring constants
# ---------------------------------------------------------------------------

_W_SEM = 0.45
_W_BM25 = 0.45
_W_META = 0.10

_BOOST_SYMBOL = 0.15
_BOOST_PATH = 0.10
_BOOST_RECENCY = 0.05

_PENALTY_STALE = 0.15
_PENALTY_NOISE = 0.10

# Boilerplate/noise patterns
_NOISE_PATTERNS = re.compile(r"(^import\s|^#\s*-+|^pass$|^\.\.\.|\bTODO\b|\bFIXME\b)", re.MULTILINE)
_NOISE_THRESHOLD = 0.60  # If >60% of lines are noise → noise penalty applies

# Coverage thresholds
COVERAGE_STRONG = 0.75
COVERAGE_OK = 0.55


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _is_noisy(content: str) -> bool:
    """Return True if the chunk is mostly boilerplate."""
    lines = [l for l in content.splitlines() if l.strip()]
    if not lines:
        return True
    noise_lines = sum(1 for l in lines if _NOISE_PATTERNS.search(l.strip()))
    return (noise_lines / len(lines)) > _NOISE_THRESHOLD


def compute_final_score(
    *,
    sem_norm: float = 0.0,
    bm25_norm: float = 0.0,
    meta_norm: float = 0.0,
    symbol_hit: bool = False,
    path_hit: bool = False,
    is_recent: bool = False,
    is_stale: bool = False,
    is_noisy: bool = False,
) -> float:
    """Compute the multi-signal final score for a single chunk.

    Parameters
    ----------
    sem_norm : float
        Normalised semantic similarity in [0, 1].
    bm25_norm : float
        Normalised BM25 score in [0, 1].
    meta_norm : float
        Normalised metadata score in [0, 1].
    symbol_hit : bool
        True if the chunk contains query identifiers (function/class names).
    path_hit : bool
        True if the query explicitly references this chunk's file path.
    is_recent : bool
        True if the chunk is from the current commit / latest artifact.
    is_stale : bool
        True if the chunk is from an old artifact and the repo has a newer version.
    is_noisy : bool
        True if the chunk is mostly boilerplate / noise.

    Returns
    -------
    float
        Unclamped final score (may be slightly negative for noisy+stale chunks).
    """
    score = _W_SEM * sem_norm + _W_BM25 * bm25_norm + _W_META * meta_norm
    if symbol_hit:
        score += _BOOST_SYMBOL
    if path_hit:
        score += _BOOST_PATH
    if is_recent:
        score += _BOOST_RECENCY
    if is_stale:
        score -= _PENALTY_STALE
    if is_noisy:
        score -= _PENALTY_NOISE
    return score


# ---------------------------------------------------------------------------
# Must-hit term extraction
# ---------------------------------------------------------------------------

# Identifier pattern: function names, class names, error codes (e.g. E501, TypeError)
_IDENTIFIER_RE = re.compile(
    r"\b([A-Z][a-zA-Z0-9]*(?:Error|Exception|Warning|Type|Config|Manager|Handler)?|"
    r"[a-z_][a-z0-9_]{2,}|"
    r"[A-Z][A-Z0-9_]{2,}|"
    r"[A-Z]\d{3,})\b"
)
_STOP_WORDS = frozenset(
    "the a an is are was were be been being have has had do does did "
    "will would could should may might must shall can i you he she we they "
    "it its this that these those and or not but if for in on at to of by "
    "with from as about into through during before after above below "
    "what how when where why who which "
    # programming keywords / generic terms (not identifiers)
    "function method class type var let const def return import from pass "
    "true false none null undefined void int str float bool list dict set "
    "value key name item result output input code file path query search "
    "use using show explain how does work".split()
)


def extract_must_hit_terms(query: str) -> list[str]:
    """Extract identifier tokens from *query* that must appear in results.

    Returns a list of unique identifiers (function names, class names, error
    codes, etc.) found in the query.

    Parameters
    ----------
    query : str
        The search query text.

    Returns
    -------
    list[str]
        Unique must-hit identifiers.
    """
    tokens = _IDENTIFIER_RE.findall(query)
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in _STOP_WORDS and tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def chunks_contain_term(chunks: list[dict[str, Any]], term: str) -> bool:
    """Return True if at least one chunk contains *term* (case-insensitive)."""
    low = term.lower()
    return any(low in chunk.get("content", "").lower() for chunk in chunks)


def all_must_hits_found(
    chunks: list[dict[str, Any]],
    must_hit_terms: list[str],
) -> bool:
    """Return True if every must-hit term appears in at least one chunk."""
    return all(chunks_contain_term(chunks, t) for t in must_hit_terms)


# ---------------------------------------------------------------------------
# Coverage score
# ---------------------------------------------------------------------------


def compute_coverage_score(
    scored_chunks: list[tuple[dict[str, Any], float]],
    must_hit_terms: list[str],
) -> float:
    """Compute the retrieval coverage score.

    Coverage = must_hit_factor + concentration_factor + mass_factor

    - must_hit_factor:       0.45 if all must-hit terms found, else 0.0
    - concentration_factor:  clamp(1 - (unique_files - 1) * 0.15, 0.0, 0.25)
    - mass_factor:           clamp(sum_top5_scores / 4.0, 0.0, 0.30)

    Parameters
    ----------
    scored_chunks : list[tuple[dict, float]]
        (block_dict, score) pairs, already scored by :func:`compute_final_score`.
    must_hit_terms : list[str]
        Identifiers that must appear in the retrieved chunks.

    Returns
    -------
    float
        Coverage score in [0.0, 1.0].
    """
    if not scored_chunks:
        return 0.0

    chunks_only = [c for c, _ in scored_chunks]
    scores_only = [s for _, s in scored_chunks]

    # must_hit_factor
    if must_hit_terms:
        must_hit_factor = 0.45 if all_must_hits_found(chunks_only, must_hit_terms) else 0.0
    else:
        # No must-hit terms → full must_hit_factor by default
        must_hit_factor = 0.45

    # concentration_factor: fewer unique source files = more focused
    unique_files = len({c.get("source_path", c.get("block_id", "?")) for c in chunks_only})
    concentration_factor = _clamp(1.0 - (unique_files - 1) * 0.15, 0.0, 0.25)

    # mass_factor: sum of top-5 scores / 4
    top5_scores = sorted(scores_only, reverse=True)[:5]
    mass_factor = _clamp(sum(top5_scores) / 4.0, 0.0, 0.30)

    return must_hit_factor + concentration_factor + mass_factor


def interpret_coverage(coverage: float) -> str:
    """Return a human-readable coverage interpretation."""
    if coverage >= COVERAGE_STRONG:
        return "strong"
    elif coverage >= COVERAGE_OK:
        return "ok"
    else:
        return "weak"


# ---------------------------------------------------------------------------
# Score-aware sort (extends existing sort_retrieval_results)
# ---------------------------------------------------------------------------


def score_and_sort(
    raw_results: List[Tuple[Dict[str, Any], float]],
    *,
    query: str = "",
    semantic_scores: Optional[Dict[str, float]] = None,
    meta_scores: Optional[Dict[str, float]] = None,
    recent_ids: Optional[set[str]] = None,
    stale_ids: Optional[set[str]] = None,
) -> List[Tuple[Dict[str, Any], float]]:
    """Apply multi-signal scoring to raw retrieval results and sort.

    Wraps :func:`compute_final_score` for each chunk in *raw_results*.

    Parameters
    ----------
    raw_results : list
        (block_dict, bm25_score) pairs as returned by the vault index.
    query : str
        The original search query (used for symbol/path boost detection).
    semantic_scores : dict, optional
        Map of block_id → normalised semantic similarity [0, 1].
    meta_scores : dict, optional
        Map of block_id → normalised metadata score [0, 1].
    recent_ids : set, optional
        Set of block_ids considered recent/current.
    stale_ids : set, optional
        Set of block_ids considered stale.

    Returns
    -------
    list
        (block_dict, final_score) pairs sorted by final_score desc, then
        deterministically by source_path and block_id.
    """
    if not raw_results:
        return []

    semantic_scores = semantic_scores or {}
    meta_scores = meta_scores or {}
    recent_ids = recent_ids or set()
    stale_ids = stale_ids or set()

    # Normalise BM25 scores to [0, 1]
    bm25_values = [s for _, s in raw_results]
    bm25_max = max(bm25_values) if bm25_values else 1.0
    bm25_min = min(bm25_values) if bm25_values else 0.0
    bm25_range = bm25_max - bm25_min or 1.0

    # Query-level signal: identifiers and path references
    query_terms = set(t.lower() for t in extract_must_hit_terms(query))
    query_lower = query.lower()

    rescored: List[Tuple[Dict[str, Any], float]] = []
    for block, raw_bm25 in raw_results:
        block_id = block.get("block_id", block.get("source_path", ""))
        content = block.get("content", "")
        source = block.get("source_path", "")

        bm25_norm = (raw_bm25 - bm25_min) / bm25_range
        sem_norm = semantic_scores.get(block_id, 0.0)
        meta_norm = meta_scores.get(block_id, 0.0)

        symbol_hit = bool(query_terms and any(t in content.lower() for t in query_terms))
        path_hit = bool(source and source.lower() in query_lower)
        is_recent = block_id in recent_ids
        is_stale = block_id in stale_ids
        is_noisy = _is_noisy(content)

        final = compute_final_score(
            sem_norm=sem_norm,
            bm25_norm=bm25_norm,
            meta_norm=meta_norm,
            symbol_hit=symbol_hit,
            path_hit=path_hit,
            is_recent=is_recent,
            is_stale=is_stale,
            is_noisy=is_noisy,
        )
        rescored.append((block, final))

    return sorted(
        rescored,
        key=lambda item: (
            -item[1],
            item[0].get("source_path", ""),
            item[0].get("block_id", ""),
        ),
    )


# ---------------------------------------------------------------------------
# BM25 query tokenizer with expansion (A2b transfer from monolith)
# ---------------------------------------------------------------------------


def _bm25_tokenize_query(query: str) -> List[Tuple[str, float]]:
    """Tokenize a search query with expansion (aliases + stems + weights).

    Returns list of (term, weight) tuples. Original terms get weight 1.0,
    aliases get 0.5, stems get 0.8.
    """
    if _QUERY_EXPANSION_AVAILABLE:
        tokens = list(_qe_tokenize(query, mode="query"))
        return _qe_expand(tokens)
    # Fallback: all terms weighted equally at 1.0
    terms = re.findall(r"[a-z0-9_]+", query.lower())
    return [(t, 1.0) for t in terms]


# ---------------------------------------------------------------------------
# Injection text builder from pre-scored results (A2b transfer from monolith)
# ---------------------------------------------------------------------------


def _compile_from_results(
    results: List[Tuple[Dict[str, Any], float]],
    budget: int,
    count_tokens_fn: Callable[[str], int] | None = None,
) -> Tuple[str, int, List[str]]:
    """Keep Augment's fused ranking while counting every part of the injection."""
    return _render_injection(results, budget, _counter(count_tokens_fn))
