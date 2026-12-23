# SPDX-License-Identifier: Apache-2.0
"""Offline minimization of pre-upgrade upstream recovery records."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
from contextlib import nullcontext
from pathlib import Path

from tokenpak.core.atomic_config_io import SymlinkPolicy, locked
from tokenpak.core.runtime._storage_safety import is_link

from . import upstream_retry as retry

__all__: list[str] = []

# Require an exact match to one of the two historical recording formats.
_LEGACY_FIELDS = frozenset(
    "request_id tip_plan_id target_url method headers body_sha256 body_bytes "
    "body_preview_utf8 stream_started recovery_status error_type error_message "
    "created_at supports_hidden_replay continue_requires_visible_turn".split()
)


def _checked_directory() -> Path:
    directory = retry._recovery_dir()
    if (
        not directory.is_absolute()
        or directory.parent == directory
        or ".." in directory.parts
        or any(is_link(part) for part in (directory, *directory.parents))
    ):
        raise OSError("recovery directory cannot be verified")
    return directory


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate field")
    return values


def _minimal(raw: bytes, name: str) -> bytes | None:
    """Match an old writer's complete record, including the file's request ID."""
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.keys() not in (
        _LEGACY_FIELDS,
        _LEGACY_FIELDS | {"body_utf8"},
    ):
        return None
    if "body_utf8" in data and not isinstance(data["body_utf8"], str):
        return None
    size, digest, created = data["body_bytes"], data["body_sha256"], data["created_at"]
    if not (
        retry._valid_recovery_request_id(data["request_id"])
        and name == data["request_id"] + ".json"
        and all(
            isinstance(data[k], str)
            for k in (
                "tip_plan_id",
                "target_url",
                "method",
                "error_message",
                "error_type",
                "body_preview_utf8",
            )
        )
        and len(data["body_preview_utf8"]) <= 2048
        and isinstance(data["headers"], dict)
        and all(isinstance(v, str) for v in data["headers"].values())
        and type(data["stream_started"]) is bool
        and data["continue_requires_visible_turn"] is data["stream_started"]
        and data["recovery_status"] == "terminally_failed"
        and data["supports_hidden_replay"] is False
        and type(created) in (int, float)
        and 0 < created < 2**63
        and math.isfinite(created)
        and type(size) is int
        and 0 < size < 2**63
        and isinstance(digest, str)
        and re.fullmatch("[a-f0-9]{64}", digest)
    ):
        return None
    cleaned = {
        key: data[key]
        for key in (
            "request_id",
            "body_sha256",
            "body_bytes",
            "created_at",
            "recovery_status",
            "stream_started",
            "continue_requires_visible_turn",
            "supports_hidden_replay",
        )
    }
    cleaned["headers"] = retry._recovery_headers(data["headers"])
    return (json.dumps(cleaned, indent=2, sort_keys=True) + "\n").encode()


def _record(path: Path) -> tuple[os.stat_result, bytes, bytes] | None:
    info = path.lstat()
    if (
        is_link(path)
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1_048_576
    ):
        return None
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        raw = stream.read(info.st_size + 1)
    if len(raw) != info.st_size:
        return None
    minimized = _minimal(raw, path.name)
    return None if minimized is None else (info, raw, minimized)


def _identity(info: os.stat_result, raw: bytes) -> tuple[int, int, bytes]:
    return info.st_dev, info.st_ino, hashlib.sha256(raw).digest()


def previews() -> dict[Path, tuple[int, int, bytes]]:
    """Inspect without creating a directory, lock or backup."""
    directory = _checked_directory()
    found = {}
    if directory.is_dir():
        for path in directory.iterdir():
            if path.suffix == ".json" and (record := _record(path)) is not None:
                found[path] = _identity(record[0], record[1])
    return found


def remove_preview(path: Path, identity: tuple[int, int, bytes]) -> int:
    """Recheck while locked and replace one recognized legacy record atomically."""
    with locked(path, symlink_policy=SymlinkPolicy.REFUSE):
        directory = _checked_directory()
        if path.parent != directory or not directory.is_dir():
            raise OSError("recovery directory changed")
        guard = retry._windows_recovery_directory(directory) if os.name == "nt" else nullcontext()
        with guard:
            record = _record(path)
            if record is None or _identity(record[0], record[1]) != identity:
                raise OSError("recovery record changed")
            info, raw, minimized = record
            temp = tempfile.NamedTemporaryFile(dir=directory, delete=False)
            staged = Path(temp.name)
            try:
                with temp:
                    if os.name == "nt":
                        retry._set_windows_recovery_acl(staged, retry._windows_recovery_sddl())
                    temp.write(minimized)
                    temp.flush()
                    os.fsync(temp.fileno())
                current = _record(path)
                if current is None or not os.path.samestat(info, current[0]) or raw != current[1]:
                    raise OSError("recovery record changed during cleanup")
                staged.replace(path)
                return max(0, len(raw) - len(minimized))
            finally:
                staged.unlink(missing_ok=True)
