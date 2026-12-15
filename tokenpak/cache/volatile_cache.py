# SPDX-License-Identifier: Apache-2.0
"""
tokenpak/cache/volatile_cache.py

VolatileCache — Short-lived TTL cache for per-session or per-request data
(e.g. vault injection text, BM25 search results, per-session context).

Key properties:
  - Configurable TTL (default 270 s — matches proxy injection cache)
  - Thread-safe
  - Passive expiry (no background thread; expired entries are pruned on access
    and on explicit sweep())
  - Matches the existing _INJECTION_CACHE dict pattern in proxy.py so it can
    serve as a drop-in formalisation
"""

from __future__ import annotations

import time

from ._memory import _MemoryCache

_DEFAULT_TTL = 270.0  # 4.5 minutes — aligns with proxy injection cache
_DEFAULT_MAX_SIZE = 1000


class VolatileCache(_MemoryCache):
    """Short-lived TTL cache.

    >>> vc = VolatileCache(ttl=60)
    >>> vc.set("session-abc", {"text": "hello", "tokens": 42})
    >>> vc.is_cached("session-abc")
    True
    >>> vc.retrieve("session-abc")
    {'text': 'hello', 'tokens': 42}
    >>> vc.size()
    1
    """

    def __init__(
        self,
        ttl: float = _DEFAULT_TTL,
        max_size: int = _DEFAULT_MAX_SIZE,
        name: str = "volatile",
    ) -> None:
        super().__init__(ttl, max_size, name, lru=False)

    def sweep(self) -> int:
        """Remove all expired entries. Returns count removed."""
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (_, exp) in self._store.items() if now >= exp]
            for k in expired:
                del self._store[k]
        return len(expired)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<VolatileCache name={self._name!r} ttl={self._ttl}s size={self.size()}>"
