# SPDX-License-Identifier: Apache-2.0
"""Token counting utilities with caching, lazy loading, and robust truncation."""

__all__ = (
    "cache_info",
    "clear_cache",
    "count_tokens",
    "count_tokens_uncached",
    "estimate_tokens",
    "truncate_to_tokens",
)

from collections.abc import Iterator as _Iterator
from contextlib import contextmanager as _contextmanager
from contextvars import ContextVar as _ContextVar
from functools import lru_cache
from typing import Optional, Protocol, Sequence, Tuple


class _Encoder(Protocol):
    """Minimal interface used from a tiktoken encoder."""

    def encode(self, text: str) -> Sequence[int]: ...


class CacheStats(Protocol):
    """Public fields exposed by ``functools.lru_cache`` statistics."""

    @property
    def hits(self) -> int: ...

    @property
    def misses(self) -> int: ...

    @property
    def maxsize(self) -> int | None: ...

    @property
    def currsize(self) -> int: ...


# Lazy-loaded encoder (tiktoken init is slow ~100ms)
_ENC: Optional[_Encoder] = None
_FALLBACK_MODE = False


def _get_encoder() -> Optional[_Encoder]:
    """Lazy-load tiktoken encoder on first use."""
    global _ENC, _FALLBACK_MODE
    if _ENC is None and not _FALLBACK_MODE:
        try:
            import tiktoken

            _ENC = tiktoken.get_encoding("cl100k_base")
        except ImportError:
            _FALLBACK_MODE = True
    return _ENC


# Strict prompt estimates are local to the calling context. They must never
# change the process-wide encoder or feed approximate values to count_tokens.
_estimate_prompt: _ContextVar[bool] = _ContextVar("tokenpak_estimate_prompt", default=False)


def _prompt_encoder() -> Optional[_Encoder]:
    return None if _estimate_prompt.get() else _get_encoder()


def tokenizer_name() -> Optional[str]:
    """Name of the live tokenizer, or ``None`` when the chars/4 fallback is
    active. Callers that report token counts to a user should disclose which
    estimator produced the number."""
    return "tiktoken:cl100k_base" if _prompt_encoder() is not None else None


@_contextmanager
def _prompt_counting(mode: str) -> _Iterator[str]:
    """Scope a single strict compilation or CLI workflow to its requested counter."""
    if not isinstance(mode, str) or mode not in ("auto", "estimate", "cl100k_base"):
        raise ValueError("tokenizer must be auto, estimate or cl100k_base.")
    # The CLI may already have selected an estimator for its log recipes.
    estimate = mode == "estimate" or (mode == "auto" and _estimate_prompt.get())
    flag = _estimate_prompt.set(estimate)
    try:
        try:
            counter = tokenizer_name()
        except (OSError, ValueError) as exc:
            raise ValueError(
                "Could not load cl100k_base. Cache the vocabulary with tiktoken while "
                "online or use tokenizer='estimate' (--tokenizer estimate) offline."
            ) from exc
        if mode == "cl100k_base" and counter is None:
            raise ValueError(
                "Exact counts require tiktoken. Install tokenpak[tokens] and cache cl100k_base "
                "or use tokenizer='estimate' (--tokenizer estimate)."
            )
        yield counter or "character estimate"
    finally:
        _estimate_prompt.reset(flag)


def _count_ordinary(text: str) -> int:
    """Count control-token spellings such as ``<|endoftext|>`` as plain text.

    Only the opt-in bounded prompt paths use this; ``count_tokens`` and
    ``count_tokens_uncached`` keep their behavior.
    """
    if not text:
        return 0
    enc = _prompt_encoder()
    if enc is not None:
        encode = getattr(enc, "encode_ordinary", enc.encode)
        return len(encode(text))
    return max(1, len(text) // 4)


@lru_cache(maxsize=8192)
def count_tokens(text: str) -> int:
    """
    Count tokens with LRU cache (8192 entries).

    Cache key is the text itself. Python interns short strings,
    and for longer texts the hash collision rate is negligible.
    """
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        return len(enc.encode(text))
    # Fallback: ~4 chars per token
    return max(1, len(text) // 4)


def count_tokens_uncached(text: str) -> int:
    """Count tokens without caching (for benchmarking)."""
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        return len(enc.encode(text))
    return max(1, len(text) // 4)


def truncate_to_tokens(text: str, max_tokens: int) -> Tuple[str, int]:
    """
    Truncate text to approximately max_tokens.

    Returns: (truncated_text, actual_token_count)

    Hardened for edge cases:
    - max_tokens <= 0 returns empty
    - Empty text returns ("", 0)
    - High token-density text (CJK, emoji) handled via full-range search
    - Always respects max_tokens constraint
    """
    # Edge cases
    if not text:
        return "", 0
    if max_tokens <= 0:
        return "", 0

    current_tokens = count_tokens(text)
    if current_tokens <= max_tokens:
        return text, current_tokens

    # Binary search for optimal truncation point
    # Use full text length as upper bound (handles high token-density text)
    left = 0
    right = len(text)
    best_text = ""
    best_count = 0

    # Optimization: start with estimate to reduce iterations
    estimate = min(len(text), max(1, max_tokens * 4))
    est_tokens = count_tokens(text[:estimate])
    if est_tokens <= max_tokens:
        left = estimate
        best_text = text[:estimate]
        best_count = est_tokens
    else:
        right = estimate

    while left < right:
        mid = (left + right + 1) // 2
        candidate = text[:mid]
        token_count = count_tokens(candidate)

        if token_count <= max_tokens:
            best_text = candidate
            best_count = token_count
            left = mid
        else:
            right = mid - 1

    # Clean up at word boundary (only if we have content and spaces)
    if best_text and len(best_text) > 10 and " " in best_text:
        truncated = best_text.rsplit(" ", 1)[0]
        if truncated:  # Don't truncate to empty
            best_text = truncated + "…"
            best_count = count_tokens(best_text)
            # Safety: ensure we didn't exceed max_tokens with ellipsis
            if best_count > max_tokens and len(truncated) > 1:
                best_text = truncated[:-1] + "…"
                best_count = count_tokens(best_text)

    return best_text, best_count


def estimate_tokens(text: str) -> int:
    """Fast token estimate — ~4 chars per token for English text."""
    if not text:
        return 0
    # len(encode) handles multibyte correctly; still O(n) but no Python-level loop
    byte_len = len(text.encode("utf-8"))
    return max(1, byte_len // 4)


def clear_cache() -> None:
    """Clear the token count cache."""
    count_tokens.cache_clear()


def cache_info() -> CacheStats:
    """Get cache statistics."""
    return count_tokens.cache_info()
