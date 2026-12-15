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

from collections import OrderedDict as _OrderedDict
from collections import namedtuple as _namedtuple
from hashlib import sha256 as _sha256
from threading import RLock as _RLock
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
        except (ImportError, OSError):
            # Encoding files may be unavailable on an offline first run.
            _FALLBACK_MODE = True
    return _ENC


def tokenizer_name() -> Optional[str]:
    """Name of the live tokenizer, or ``None`` when the chars/4 fallback is
    active. Callers that report token counts to a user should disclose which
    estimator produced the number."""
    return "tiktoken:cl100k_base" if _get_encoder() is not None else None


# Bound both the entry count and the size of each key. A long-running
# worker otherwise keeps entire source files and assembled prompts alive.
_MAX_ENTRIES = 8192
_MAX_TEXT_KEY = 1024
_counts: _OrderedDict[str | bytes, int] = _OrderedDict()
_lock = _RLock()
_hits = _misses = 0
_Info = _namedtuple("CacheInfo", "hits misses maxsize currsize")


def count_tokens(text: str) -> int:
    """Memoize counts in a bounded LRU. Large text is represented by its digest.

    For a large input without a tokenizer, length is cheaper than hashing.
    That path bypasses the cache and does not affect hit/miss statistics.
    """
    global _hits, _misses
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    # A small str subclass can carry a reference to an entire document tree.
    # Cache the actual text, without retaining the parent or its custom hash.
    if type(text) is not str:
        text = str.__str__(text)
    key: str | bytes = text
    if len(text) > _MAX_TEXT_KEY:
        if _get_encoder() is None:
            return len(text) // 4
        key = _sha256(text.encode("utf-8", "surrogatepass")).digest()
    with _lock:
        found = _counts.get(key)
        if found is not None:
            _counts.move_to_end(key)
            _hits += 1
            return found
        _misses += 1
    # Do not hold a process-wide cache lock while encoding a document.
    value = count_tokens_uncached(text)
    with _lock:
        _counts[key] = value
        if len(_counts) > _MAX_ENTRIES:
            _counts.popitem(last=False)
    return value


def count_tokens_uncached(text: str) -> int:
    """Count tokens without caching (for benchmarking)."""
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        # Source code, logs and examples may quote model control tokens.
        # Treat their spellings literally, as part of the user's document.
        encode = getattr(enc, "encode_ordinary", enc.encode)
        return len(encode(text))
    return max(1, len(text) // 4)


def _token_prefix(enc: _Encoder, text: str, limit: int) -> tuple[str, int] | None:
    """Use the tokenizer's byte decoder when available. Verify the rendered prefix."""
    decode = getattr(enc, "decode_bytes", None)
    if not callable(decode):
        return None
    encode = getattr(enc, "encode_ordinary", enc.encode)
    # Grow a prefix instead of re-encoding the entire tail for a small excerpt.
    end = min(len(text), max(64, limit * 4))
    while True:
        ids = encode(text[:end])
        if len(ids) > limit:
            break
        if end == len(text):
            return text, len(ids)
        end = min(len(text), end * 2)
    # One character may span several tokens. Drop only a dangling partial
    # code point. A non-prefix or an oversized re-encoding uses the fallback.
    prefix = decode(ids[:limit]).decode("utf-8", errors="ignore")
    if not text.startswith(prefix):
        return None
    used = count_tokens_uncached(prefix)
    return (prefix, used) if used <= limit else None


def truncate_to_tokens(text: str, max_tokens: int) -> Tuple[str, int]:
    """
    Truncate text to approximately max_tokens.

    Returns: (truncated_text, actual_token_count)

    Hardened for edge cases:
    - max_tokens <= 0 returns empty
    - Empty text returns ("", 0)
    - CJK text and emoji are never cut through a UTF-8 code point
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

    # Search character offsets, so a cut cannot split UTF-8 bytes. Avoid
    # filling the shared LRU with transient slices of a large source file.
    enc = _get_encoder()
    if enc is None:
        best_text = text[: max_tokens * 4]
        best_count = count_tokens_uncached(best_text)
    elif (direct := _token_prefix(enc, text, max_tokens)) is not None:
        best_text, best_count = direct
    else:
        left, right = 0, len(text) - 1
        best_count = 0
        while left < right:
            mid = (left + right + 1) // 2
            used = count_tokens_uncached(text[:mid])
            if used <= max_tokens:
                left, best_count = mid, used
            else:
                right = mid - 1
        best_text = text[:left]

    # A marker can cost several tokens. Keep the verified prefix when a
    # word boundary would waste most of it or the marker does not fit.
    if len(best_text) > 10:
        boundary = best_text.rfind(" ")
        if boundary * 4 >= len(best_text) * 3 and not best_text[boundary - 1].isspace():
            marked = best_text[:boundary] + "…"
            marked_count = count_tokens_uncached(marked)
            if marked_count <= max_tokens:
                return marked, marked_count

    return best_text, best_count


def estimate_tokens(text: str) -> int:
    """Fast token estimate — ~4 chars per token for English text."""
    if not text:
        return 0
    # len(encode) handles multibyte correctly; still O(n) but no Python-level loop
    byte_len = len(text.encode("utf-8"))
    return max(1, byte_len // 4)


def clear_cache() -> None:
    """Discard both short text keys and long document digests."""
    global _hits, _misses
    with _lock:
        _counts.clear()
        _hits = _misses = 0


def cache_info() -> CacheStats:
    """Report lookup counts and capacity for the local token count cache."""
    with _lock:
        return _Info(_hits, _misses, _MAX_ENTRIES, len(_counts))


def _cache_parameters() -> dict[str, int | bool]:
    return {"maxsize": _MAX_ENTRIES, "typed": False}


# Preserve the original functools-style diagnostics for direct callers.
count_tokens.cache_clear = clear_cache  # type: ignore[attr-defined]
count_tokens.cache_info = cache_info  # type: ignore[attr-defined]
count_tokens.cache_parameters = _cache_parameters  # type: ignore[attr-defined]
count_tokens.__wrapped__ = count_tokens_uncached  # type: ignore[attr-defined]
