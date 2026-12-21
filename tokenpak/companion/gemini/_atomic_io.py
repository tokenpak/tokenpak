# SPDX-License-Identifier: Apache-2.0
"""Backwards-compatible Gemini/Antigravity facade over ``tokenpak.core`` config I/O.

Delegates locking, symlink-preserving atomic writes, strict JSON I/O, and
digest-only ownership tracking to :mod:`tokenpak.core.atomic_config_io` and
:mod:`tokenpak.core.config_ownership`, while keeping the Gemini companion's
``.tpk-companion`` sidecar folder and legacy multi-generation digest
compatibility until Gemini migrates onto the unified harness adapter.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from tokenpak.core.atomic_config_io import (
    LOCK_TIMEOUT_SECONDS,
    ConfigBusyError,
    SymlinkPolicy,
    _acquire,
    read_json_object,
    remove_or_empty,
    sidecar_state_dir_for,
)
from tokenpak.core.atomic_config_io import (
    atomic_write_text as _core_atomic_write_text,
)
from tokenpak.core.atomic_config_io import (
    locked as _core_locked,
)
from tokenpak.core.atomic_config_io import (
    resolve_write_target as _core_resolve_write_target,
)
from tokenpak.core.atomic_config_io import (
    write_json_object as _core_write_json_object,
)
from tokenpak.core.config_ownership import (
    OwnershipRecord as _CoreOwnershipRecord,
)
from tokenpak.core.config_ownership import (
    value_digest,
)

STATE_DIR_NAME = ".tpk-companion"
_LOCK_SUFFIX = ".lock"
_RECORD_SUFFIX = ".owned.json"
_RECORD_VERSION = 1
_DIGEST_HISTORY = 8


def resolve_write_target(path: Path) -> Path:
    """Resolve symlinks on *path* so atomic replacement writes through links."""
    return _core_resolve_write_target(path, symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET)


def state_dir_for(target: Path) -> Path:
    """Folder that holds the lock and ownership record for *target*."""
    return sidecar_state_dir_for(target, dir_name=STATE_DIR_NAME)


@contextlib.contextmanager
def locked(path: Path, *, timeout: float | None = None) -> Iterator[Path]:
    """Hold the interprocess lock of *path*'s real file; yield that real file."""
    target = resolve_write_target(path)
    wait = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
    with _core_locked(
        path,
        timeout=wait,
        state_dir=state_dir_for(target),
        symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
        acquire_fn=_acquire,
    ) as real:
        yield real


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> Path:
    """Atomically write UTF-8 text to *path*, preserving symlinks."""
    return _core_atomic_write_text(
        path,
        content,
        mode=mode,
        symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
    )


def write_json_object(path: Path, data: dict[str, Any]) -> Path:
    """Serialize *data* as deterministic indented UTF-8 JSON and write atomically."""
    return _core_write_json_object(
        path,
        data,
        symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
    )


class OwnershipRecord(_CoreOwnershipRecord):
    """Gemini/Antigravity sidecar ownership record with legacy multi-generation compat."""

    def __init__(self, target: Path) -> None:
        super().__init__(
            target,
            state_dir=state_dir_for(target),
            allow_historical_digests=True,
        )


__all__ = [
    "ConfigBusyError",
    "LOCK_TIMEOUT_SECONDS",
    "OwnershipRecord",
    "STATE_DIR_NAME",
    "atomic_write_text",
    "locked",
    "read_json_object",
    "remove_or_empty",
    "resolve_write_target",
    "state_dir_for",
    "value_digest",
    "write_json_object",
]
