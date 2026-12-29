# SPDX-License-Identifier: Apache-2.0
"""Read and lock the local update-check cache."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional, Tuple, cast

JsonObject = dict[str, object]

#: The field with the ``Requires-Python`` of the cached version. Empty means any Python.
LATEST_REQUIRES = "latest_requires_python"

_UPDATE_NUDGE_OPTOUT_ENV = "TOKENPAK_NO_UPDATE_CHECK"


def _json_object(value: object) -> JsonObject:
    """Validate a dynamic JSON value as an object with string keys."""
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return cast(JsonObject, value)
    return {}


def _as_float(value: object, default: float = 0.0) -> float:
    """Convert a dynamic scalar to float without accepting containers."""
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            return float(value)
        except ValueError:
            pass
    return default


def _update_nudge_opted_out() -> bool:
    """True when ``TOKENPAK_NO_UPDATE_CHECK`` is set to a truthy value."""
    return os.environ.get(_UPDATE_NUDGE_OPTOUT_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _update_cache_path() -> Path:
    """Path to the cached update-check result under the resolved TokenPak home."""
    from tokenpak import _paths

    return _paths.home() / "update_check.json"


def _ensure_update_cache_parent(path: Path) -> None:
    """Create and harden the TokenPak home for private update-check state."""
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass


def _lock_update_cache_fd(fd: int, platform_name: Optional[str] = None) -> None:
    """Acquire an exclusive one-byte lock on POSIX or Windows."""
    platform_name = os.name if platform_name is None else platform_name
    if platform_name == "nt":
        import msvcrt

        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt_api = cast(Any, msvcrt)
        msvcrt_api.locking(fd, msvcrt_api.LK_LOCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_update_cache_fd(fd: int, platform_name: Optional[str] = None) -> None:
    """Release a lock acquired by :func:`_lock_update_cache_fd`."""
    platform_name = os.name if platform_name is None else platform_name
    if platform_name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt_api = cast(Any, msvcrt)
        msvcrt_api.locking(fd, msvcrt_api.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _update_cache_lock() -> Iterator[Path]:
    """Serialize cache probes and read-modify-write updates across processes."""
    path = _update_cache_path()
    _ensure_update_cache_parent(path)
    lock_path = path.with_suffix(".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        _lock_update_cache_fd(fd)
        locked = True
        yield path
    finally:
        try:
            if locked:
                _unlock_update_cache_fd(fd)
        finally:
            os.close(fd)


def _read_update_cache_state(path: Optional[Path] = None) -> JsonObject:
    """Return the complete update-check cache, or an empty mapping on failure."""
    try:
        cache_path = _update_cache_path() if path is None else path
        return _json_object(json.loads(cache_path.read_text()))
    except Exception:
        return {}


def _read_update_cache() -> Tuple[float, Optional[str]]:
    """Return ``(checked_at_epoch, cached_latest_version)``.

    Reads the cached result only — never issues a network probe. Returns
    ``(0.0, None)`` on any failure (no cache yet, unreadable, malformed). The
    version is None if this Python cannot install it, or if that is not known.
    """
    data = _read_update_cache_state()
    latest = data.get("latest")
    if not isinstance(latest, str) or not _cached_version_fits(data):
        latest = None
    return _as_float(data.get("checked_at")), latest


def _cached_version_fits(state: JsonObject) -> Optional[bool]:
    """Tell if this Python can install the cached version. None: the entry does not say.

    Installations of TokenPak for different Pythons can share this cache, also with a
    TokenPak that does not write the field.
    """
    requires = state.get(LATEST_REQUIRES)
    if not isinstance(requires, str):
        return None
    from tokenpak.core._update_check import runs_on_this_python

    return runs_on_this_python(requires)
