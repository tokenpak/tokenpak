# SPDX-License-Identifier: Apache-2.0
"""Shared expiration and capacity semantics for the in-process SDK caches."""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

from tokenpak.core._limits import check_count

_MISSING = object()


def _make_key(key: Any) -> Any:
    """Keep common string keys fast and separate them from serialized objects."""
    if isinstance(key, str):
        return key
    if isinstance(key, (dict, list, tuple)):
        return type(key), json.dumps(key, sort_keys=True, separators=(",", ":"), default=str)
    return type(key), str(key)


def _seconds(value: float, name: str = "ttl") -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value < float("inf")
        or value > 2**53 - 1
    ):
        raise ValueError(f"{name} must be a finite, non-negative duration in seconds")
    return value


class _MemoryCache:
    def __init__(self, ttl: float, max_size: int, name: str, *, lru: bool) -> None:
        check_count(max_size, "max_size")
        self._ttl = _seconds(ttl)
        self._max_size = max_size
        self._name = name
        self._lru = lru
        self._store: OrderedDict[Any, tuple[Any, float]] = OrderedDict()
        self._lock = threading.Lock()

    def is_cached(self, key: Any) -> bool:
        """Return whether a live entry is present, including cached None."""
        return self.get(key, _MISSING) is not _MISSING

    def retrieve(self, key: Any) -> Optional[Any]:
        """Return the cached value, or None for an expired or missing entry."""
        return self.get(key)

    def get(self, key: Any, default: Any = None) -> Any:
        k = _make_key(key)
        with self._lock:
            entry = self._store.get(k)
            if entry is None:
                return default
            value, expires_at = entry
            if time.monotonic() >= expires_at:
                del self._store[k]
                return default
            if self._lru:
                self._store.move_to_end(k)
            return value

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        """Store an entry for the requested duration. Zero expires it immediately."""
        k = _make_key(key)
        lifetime = self._ttl if ttl is None else _seconds(ttl)
        with self._lock:
            if not lifetime or not self._max_size:
                self._store.pop(k, None)
                return
            self._store[k] = (value, time.monotonic() + lifetime)
            if self._lru:
                self._store.move_to_end(k)
            if len(self._store) > self._max_size:
                self._store.popitem(last=False)

    def invalidate(self, key: Any) -> bool:
        """Remove one key and indicate whether it was present."""
        k = _make_key(key)
        with self._lock:
            return self._store.pop(k, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def size(self) -> int:
        """Count live entries without refreshing their recency."""
        with self._lock:
            now = time.monotonic()
            return sum(now < exp for _, exp in self._store.values())
