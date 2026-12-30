# SPDX-License-Identifier: Apache-2.0
"""Local text estimates with a bounded, process-wide cache of counts."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

_TOKEN_CACHE_HITS = 0
_TOKEN_CACHE_MISSES = 0
_TOKEN_COUNT_CACHE_MAX = 1024
_TOKEN_COUNT_CACHE: dict[tuple[int, int, int], int] = {}
_CACHE_LOCK = threading.Lock()
_ENCODER_LOCK = threading.Lock()
_ENC: Any = None
_LOADED = False
#: The name and the SHA-256 of the copy that tiktoken keeps of the vocabulary cl100k_base.
_COPY = "9b5ad71b2ce5302211f9c61530b329a4922fc6a4"
_COPY_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


def _encoder() -> Any:
    """Load lazily so importing the proxy never needs a vocabulary download."""
    global _LOADED, _ENC
    if not _LOADED:
        with _ENCODER_LOCK:
            if not _LOADED:
                try:
                    import tiktoken

                    _ENC = tiktoken.get_encoding("cl100k_base")
                except (ImportError, OSError, ValueError):
                    # The optional dependency can be installed without its data.
                    _ENC = None
                _LOADED = True
    return _ENC


def _copy_on_disk() -> bool:
    """Whether tiktoken finds a good copy of the vocabulary, so that it downloads nothing."""
    default = os.path.join(tempfile.gettempdir(), "data-gym-cache")
    folder = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR", default))
    try:
        data = Path(folder, _COPY).read_bytes() if folder else b""
    except (OSError, ValueError):
        return False
    return hashlib.sha256(data).hexdigest() == _COPY_SHA256


def encoder_without_network() -> Any:
    """The tokenizer of ``count_tokens`` if it needs no download, else ``None``."""
    return _encoder() if _LOADED or _copy_on_disk() else None


def counter_name() -> str:
    """Describe the local estimator without claiming a provider billing count."""
    return "cl100k_base" if _encoder() is not None else "chars/4"


def cache_stats() -> dict[str, int]:
    """Local tokenizer reuse is separate from provider prompt caching."""
    with _CACHE_LOCK:
        return {"token_cache_hits": _TOKEN_CACHE_HITS, "token_cache_misses": _TOKEN_CACHE_MISSES}


def _token_count_cached(text: str, encoder: Any) -> int:
    """Cache numbers, never prompt text. Do expensive work outside the lock."""
    global _TOKEN_CACHE_HITS, _TOKEN_CACHE_MISSES
    key = (id(encoder), len(text), hash(text))
    with _CACHE_LOCK:
        cached = _TOKEN_COUNT_CACHE.get(key)
        if cached is not None:
            _TOKEN_CACHE_HITS += 1
            return cached
        _TOKEN_CACHE_MISSES += 1

    if encoder is None:
        result = max(1, len(text) // 4) if text else 0
    else:
        # Strings like <|endoftext|> in documentation are ordinary input.
        ordinary = getattr(encoder, "encode_ordinary", None)
        result = len(ordinary(text) if callable(ordinary) else encoder.encode(text))

    with _CACHE_LOCK:
        if key not in _TOKEN_COUNT_CACHE:
            if len(_TOKEN_COUNT_CACHE) >= _TOKEN_COUNT_CACHE_MAX:
                _TOKEN_COUNT_CACHE.pop(next(iter(_TOKEN_COUNT_CACHE)))
            _TOKEN_COUNT_CACHE[key] = result
    return result


def estimate_tokens(text: str) -> int:
    """Estimate with chars/4 only, which never needs a vocabulary."""
    return _token_count_cached(text, None) if text else 0


def count_tokens(text: str) -> int:
    """Estimate nonempty text with the optional tokenizer or chars/4."""
    return _token_count_cached(text, _encoder()) if text else 0


# `estimate_tokens` is a helper of the proxy and stays out of the public API.
__all__ = [
    "cache_stats",
    "count_tokens",
    "counter_name",
]
