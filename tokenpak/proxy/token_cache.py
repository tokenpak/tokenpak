"""
tokenpak.proxy.token_cache — LRU token count cache + counters.

Extracted from runtime/proxy.py (L1143-1176, L6260-6270) during the proxy modularization.
"""

from typing import Any, Dict

# ---------------------------------------------------------------------------
# Token count counters (module-level)
# ---------------------------------------------------------------------------

_TOKEN_CACHE_HITS: int = 0
_TOKEN_CACHE_MISSES: int = 0


def _inc_token_cache_hit() -> None:
    global _TOKEN_CACHE_HITS
    _TOKEN_CACHE_HITS += 1


def _inc_token_cache_miss() -> None:
    global _TOKEN_CACHE_MISSES
    _TOKEN_CACHE_MISSES += 1


# ---------------------------------------------------------------------------
# Hash-keyed FIFO token count cache
# ---------------------------------------------------------------------------

_TOKEN_COUNT_CACHE: Dict[int, int] = {}  # hash(text) -> token_count
_TOKEN_COUNT_CACHE_MAX = 1024


def _token_count_cached(text: str, encoder: Any) -> int:
    """Count tokens with hash-keyed FIFO cache. Avoids re-encoding repeated text."""
    key = hash(text)
    if key in _TOKEN_COUNT_CACHE:
        _inc_token_cache_hit()
        return _TOKEN_COUNT_CACHE[key]
    _inc_token_cache_miss()
    # Count special-token markup such as <|endoftext|> as text. encode() refuses it.
    result = len(encoder.encode_ordinary(text))
    if len(_TOKEN_COUNT_CACHE) >= _TOKEN_COUNT_CACHE_MAX:
        # Evict oldest key (dict insertion order preserved in Python 3.7+)
        _TOKEN_COUNT_CACHE.pop(next(iter(_TOKEN_COUNT_CACHE)))
    _TOKEN_COUNT_CACHE[key] = result
    return result


# ---------------------------------------------------------------------------
# Public count_tokens() — tiktoken if available, else cheap fallback
# ---------------------------------------------------------------------------

try:
    import tiktoken

    _ENC = tiktoken.get_encoding("cl100k_base")

    def count_tokens(text: str) -> int:
        return _token_count_cached(text, _ENC)

except ImportError:

    def count_tokens(text: str) -> int:
        return len(text) // 4
