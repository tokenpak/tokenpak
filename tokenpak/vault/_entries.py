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


def _encode(entry: dict[str, Any]) -> bytes:
    try:
        return json.dumps(entry, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError("expected finite, UTF-8 encodable JSON") from None


def validate(entry: dict[str, Any]) -> None:
    """Validate before the first write, including fields read by the query API."""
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


@contextmanager
def _writer(folder: Path) -> Iterator[None]:
    """Serialize whole records across threads and cooperating worker processes."""
    with _APPEND_LOCK:
        folder.mkdir(parents=True, exist_ok=True)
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


# A single file identity and size, never a path, payload or open descriptor.
# Only accessed under _writer. Any external modification triggers a fresh read.
_last_synced: tuple[int, int, int, int, int] | None = None


def _identity(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def _day_file(path: Path) -> Iterator[BinaryIO]:
    """Avoid reopening the log for reading on every single-entry append."""
    global _last_synced
    with path.open("ab") as stream:
        current = os.fstat(stream.fileno())
        if current.st_size and (not current.st_ino or _identity(current) != _last_synced):
            with path.open("rb") as prior:
                prior.seek(-1, os.SEEK_END)
                if prior.read(1) != b"\n":
                    if stream.write(b"\n") != 1:
                        raise OSError("short usage entry separator write")
        _last_synced = None
        yield stream
        stream.flush()
        os.fsync(stream.fileno())
        written = os.fstat(stream.fileno())
    _last_synced = _identity(written)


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
    global _last_synced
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
                    # prefix. Recheck the tail before the next writer appends.
                    _last_synced = None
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
