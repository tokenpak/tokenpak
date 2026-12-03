# SPDX-License-Identifier: Apache-2.0
"""Cached token counting with a lazy optional tokenizer."""

from functools import lru_cache
from typing import Optional, Protocol, Sequence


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


def tokenizer_name() -> Optional[str]:
    """Name of the live tokenizer, or ``None`` when the chars/4 fallback is
    active. Callers that report token counts to a user should disclose which
    estimator produced the number."""
    return "tiktoken:cl100k_base" if _get_encoder() is not None else None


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


def clear_cache() -> None:
    """Clear the token count cache."""
    count_tokens.cache_clear()


def cache_info() -> CacheStats:
    """Get cache statistics."""
    return count_tokens.cache_info()
