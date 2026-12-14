# SPDX-License-Identifier: Apache-2.0
"""Atomic, symlink-preserving file I/O helpers for the Gemini/Antigravity companion."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def resolve_write_target(path: Path) -> Path:
    """Resolve symlinks on *path* so atomic replacement writes through links.

    Preserves symlinks (rather than replacing a symlink with a regular file)
    when the user keeps dotfiles in a synced or dotfile-managed directory.
    """
    if path.is_symlink():
        return path.resolve(strict=False)
    return path


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> Path:
    """Atomically write UTF-8 text to *path*, preserving symlinks.

    Raises ``ValueError`` before touching the filesystem if *content* cannot be
    encoded as UTF-8 (for example, lone surrogates).
    """
    encoded = content.encode("utf-8")
    target = resolve_write_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return target


def read_json_object(path: Path, *, allow_empty: bool = True) -> dict[str, Any]:
    """Read a JSON object from *path*, returning ``{}`` when absent or blank.

    Fails closed (raises ``ValueError``) if an existing non-empty file contains
    invalid JSON or a non-object root, so callers never clobber corrupted user
    configuration.
    """
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if allow_empty and not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} contains invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} root must be a JSON object")
    return parsed


def write_json_object(path: Path, data: dict[str, Any]) -> Path:
    """Serialize *data* as deterministic indented UTF-8 JSON and write atomically."""
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_text(path, serialized)
