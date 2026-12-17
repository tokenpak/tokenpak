# SPDX-License-Identifier: Apache-2.0
"""Shared usage receipts for the standard-library proxy and optional API."""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import Any, BinaryIO

from tokenpak import _paths

MAX_ENTRIES = 1000
# Supported nesting of objects and arrays in one entry, the entry object being
# level 1. The query API renders this depth with room to spare.
MAX_DEPTH = 64
_APPEND_LOCK = threading.Lock()


def directory() -> Path:
    """Resolve the active profile when the request arrives."""
    value = os.environ.get("TOKENPAK_ENTRIES_DIR", "").strip()
    return Path(value).expanduser() if value else _paths.write_home() / "entries"


def _number(value: object) -> bool:
    try:
        return (
            isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)
        )
    except OverflowError:
        return False


def too_deep(value: object, limit: int = MAX_DEPTH) -> bool:
    """Return True when objects and arrays nest deeper than ``limit`` levels."""
    pending = [(value, 1)]
    while pending:
        item, level = pending.pop()
        children: Iterable[object]
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        if level > limit:
            return True
        pending.extend((child, level + 1) for child in children)
    return False


def _encode(entry: dict[str, Any]) -> bytes:
    try:
        return json.dumps(entry, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError("expected finite, UTF-8 encodable JSON") from None


def validate(entry: dict[str, Any]) -> None:
    """Validate before the first write, including fields read by the query API."""
    if too_deep(entry):
        raise ValueError(f"entry values must nest at most {MAX_DEPTH} levels")
    model = entry.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a nonempty string")
    tokens = entry.get("tokens")
    if not isinstance(tokens, int) or tokens < 0 or not _number(tokens):
        raise ValueError("tokens must be a nonnegative integer")
    cost = entry.get("cost")
    if not isinstance(cost, (int, float)) or not _number(cost) or cost < 0:
        raise ValueError("cost must be a finite nonnegative number")
    if "id" in entry and (not isinstance(entry["id"], str) or not entry["id"].strip()):
        raise ValueError("id must be a nonempty string")
    if "timestamp" in entry:
        stamp = entry["timestamp"]
        try:
            if not isinstance(stamp, str):
                raise ValueError
            datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            raise ValueError("timestamp must be an ISO 8601 string") from None
    for key in ("agent", "provider", "session_id"):
        if entry.get(key) is not None and not isinstance(entry[key], str):
            raise ValueError(f"{key} must be a string or null")
    extra = entry.get("extra")
    if extra is not None:
        if not isinstance(extra, dict):
            raise ValueError("extra must be an object or null")
        if "cache_tokens" in extra:
            cached = extra["cache_tokens"]
            if not isinstance(cached, int) or cached < 0 or not _number(cached):
                raise ValueError("extra.cache_tokens must be a nonnegative integer")
        for key in ("compression_pct", "compression_ratio"):
            if key in extra and not _number(extra[key]):
                raise ValueError(f"extra.{key} must be a finite number")
    _encode(entry)


# Directories whose new entries this process has not yet synced, in order.
# Only accessed under _writer. A failed sync stays here for the next writer.
_UNSYNCED: dict[Path, None] = {}


def _sync_directory(folder: Path) -> None:
    """Make a new directory entry in ``folder`` durable before a receipt."""
    if sys.platform == "win32":
        # Not supported: Windows cannot open a directory for fsync without
        # backup semantics. File data is still synced before every receipt.
        return
    descriptor = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_new_entries() -> None:
    for folder in list(_UNSYNCED):
        _sync_directory(folder)
        del _UNSYNCED[folder]


@contextmanager
def _writer(folder: Path) -> Iterator[None]:
    """Serialize whole records across threads and cooperating worker processes."""
    with _APPEND_LOCK:
        missing = []
        for candidate in (folder, *folder.parents):
            if candidate.exists():
                break
            missing.append(candidate)
        folder.mkdir(parents=True, exist_ok=True)
        # Each new directory is an entry in its parent, outermost first.
        for created in reversed(missing):
            _UNSYNCED[created.parent] = None
        # Keep this file in place so every writer locks the same inode.
        # Closing the descriptor releases either OS lock, including on errors.
        with (folder / ".ingest.lock").open("a+b") as lock:
            if sys.platform == "win32":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield


@contextmanager
def _day_file(path: Path) -> Iterator[BinaryIO]:
    """Append whole lines and sync them, with any new directory entry, before receipts."""
    if not path.exists():
        # A link to a missing file creates its target beside the target's path.
        _UNSYNCED[Path(os.path.realpath(path)).parent if path.is_symlink() else path.parent] = None
    with path.open("ab") as stream:
        # Another program can rewrite the log and keep its size and times, so
        # always check the final byte rather than trusting file metadata.
        if os.fstat(stream.fileno()).st_size:
            with path.open("rb") as prior:
                prior.seek(-1, os.SEEK_END)
                if prior.read(1) != b"\n":
                    if stream.write(b"\n") != 1:
                        raise OSError("short usage entry separator write")
        yield stream
        stream.flush()
        os.fsync(stream.fileno())
    _sync_new_entries()


def _with_time(entry: dict[str, Any]) -> dict[str, Any]:
    if "timestamp" in entry:
        return entry
    return {**entry, "timestamp": datetime.now(timezone.utc).isoformat()}


def _partition(entry: dict[str, Any]) -> str:
    stamp = entry["timestamp"]
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).date().isoformat()


def write_line(entry: dict[str, Any], stream: BinaryIO) -> str:
    """Stage one record. The caller must sync before releasing a receipt."""
    record = dict(entry)
    receipt = record.get("id") or str(uuid.uuid4())
    record["id"] = receipt
    data = _encode(record) + b"\n"
    if stream.write(data) != len(data):
        raise OSError("short usage entry write")
    return str(receipt)


def save(
    entries: Iterable[dict[str, Any]],
    folder: Path,
    write: Callable[[dict[str, Any], BinaryIO], str] = write_line,
) -> tuple[int, dict[str, Any]]:
    """Serialize one request. Sync consecutive entries for the same day together."""
    ids: list[str] = []
    attempted = 0
    try:
        with _writer(folder):
            for day, group in groupby(map(_with_time, entries), key=_partition):
                pending: list[str] = []
                with _day_file(folder / f"{day}.jsonl") as stream:
                    for entry in group:
                        attempted += 1
                        try:
                            pending.append(write(entry, stream))
                        except (OSError, ValueError, RuntimeError):
                            # Confirm the prefix only if it can be flushed safely.
                            break
                ids.extend(pending)
                if attempted != len(ids):
                    # A failed write can leave a partial line after the confirmed
                    # prefix. The next writer checks the final byte first.
                    break
            else:
                return 200, {"status": "ok", "ids": ids}
    except (OSError, ValueError, RuntimeError):
        # The open day can contain an unconfirmed suffix after an I/O error.
        logging.getLogger(__name__).warning(
            "Usage write stopped after %d confirmed entries", len(ids)
        )
    return 500, {
        "status": "partial" if ids else "error",
        "ids": ids,
        "failed_index": len(ids),
        "unconfirmed": attempted - len(ids),
        "error": "usage entry could not be confirmed",
    }


def append(entry: dict[str, Any], folder: Path) -> str:
    """Write a single pre-validated entry for compatibility callers."""
    status, result = save([entry], folder)
    if status != 200:
        raise OSError(result["error"])
    return str(result["ids"][0])
