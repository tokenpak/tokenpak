# SPDX-License-Identifier: Apache-2.0
"""
tokenpak/cache/stable_cache.py

StableCache — Long-lived, size-bounded LRU cache for content that rarely
changes between sessions (e.g. compiled pack schemas, tool definitions,
static vault index snapshots).

Key properties:
  - 24-hour TTL by default
  - LRU eviction when max_size is reached
  - Thread-safe
  - Serialisable key/value store (strings, bytes, or JSON-able dicts)
"""

from __future__ import annotations

from ._memory import _MemoryCache

_DEFAULT_MAX_SIZE = 500
_DEFAULT_TTL = 24 * 3600  # 24 hours — effectively "stable"


class StableCache(_MemoryCache):
    """LRU cache with a long (default 24 h) TTL.

    >>> sc = StableCache(max_size=10)
    >>> sc.set("k", "v")
    >>> sc.get("k")
    'v'
    >>> sc.size()
    1
    >>> sc.is_cached("k")
    True
    """

    def __init__(
        self,
        max_size: int = _DEFAULT_MAX_SIZE,
        ttl: float = _DEFAULT_TTL,
        name: str = "stable",
    ) -> None:
        super().__init__(ttl, max_size, name, lru=True)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<StableCache name={self._name!r} size={self.size()}/{self._max_size}>"
