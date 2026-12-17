# SPDX-License-Identifier: Apache-2.0
"""Shared access to the active compression event log."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Optional

LOG_NAME = "compression_events.jsonl"
BACKUP_SUFFIX = ".jsonl.1"
# A demo change retries when the active log moved while it took the lock.
_LOCK_ATTEMPTS = 5
# Seconds a demo change waits for another writer before it gives up.
_DEMO_WAIT = 10.0
# Seconds proxy shutdown waits before it appends without the lock.
_SHUTDOWN_WAIT = 2.0
_POLL = 0.05
# A record ends at LF, CRLF or a CR that no LF follows.
_AFTER_CR = re.compile(rb"(?<=\r)(?!\n)")


class EventLogLinkError(OSError):
    """A linked event log or backup names a missing file or the wrong file."""


class EventLogLockError(OSError):
    """The event log lock cannot be opened or is held for too long."""


def lock_path(path: Path) -> Path:
    """The lock file for *path*. It sits beside the name, not a link's target."""
    return path.with_name(f".{path.name}.lock")


def _try_hold(handle: IO[bytes]) -> bool:
    """Take the lock without waiting. The OS releases it when the handle closes."""
    if os.name == "nt":
        windows = importlib.import_module("msvcrt")
        handle.seek(0)
        try:
            windows.locking(handle.fileno(), windows.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True
    posix = importlib.import_module("fcntl")
    try:
        posix.flock(handle.fileno(), posix.LOCK_EX | posix.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _hold(handle: IO[bytes], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not _try_hold(handle):
        if time.monotonic() >= deadline:
            raise EventLogLockError("Another TokenPak process is updating the event log.")
        time.sleep(_POLL)


@contextmanager
def demo_event_log(*, create: bool) -> Iterator[Optional[Path]]:
    """Lock the active log, then confirm under the lock that it is still active.

    Yields ``None`` without creating anything when *create* is false and the
    home for a new log does not exist, because no log can exist then.
    """
    from tokenpak.telemetry._proxy_stats import default_log_path

    for _ in range(_LOCK_ATTEMPTS):
        path = default_log_path()
        if not path.parent.is_dir():
            if not create:
                yield None
                return
            path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = lock_path(path).open("a+b")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise EventLogLockError(f"Cannot open the event log lock: {exc}") from exc
        with handle:
            _hold(handle, _DEMO_WAIT)
            if default_log_path() == path:
                yield path
                return
    raise EventLogLockError("The active event log kept moving. Retry the command.")


@contextmanager
def shutdown_lock(path: Path) -> Iterator[bool]:
    """Try to lock *path* for a shutdown append.

    Yields ``False`` instead of raising or waiting longer than a short limit,
    so shutdown can always append its record. The caller must not rotate the
    log then.
    """
    try:
        handle = lock_path(path).open("a+b")
    except OSError:
        yield False
        return
    with handle:
        try:
            _hold(handle, _SHUTDOWN_WAIT)
        except OSError:
            held = False
        else:
            held = True
        yield held


def record_file(path: Path) -> Optional[Path]:
    """The regular file that holds *path*'s records, following links.

    Returns ``None`` when nothing exists at *path*. Raises
    :class:`EventLogLinkError` for a link whose target is missing, so a
    write never creates a file where the link points.
    """
    if not path.is_symlink():
        return path if path.exists() else None
    target = Path(os.path.realpath(path))
    if not target.exists():
        raise EventLogLinkError(
            f"The event log link {path} points to a missing file ({target}). "
            "Restore the file or remove the link, then retry."
        )
    if not target.is_file():
        raise EventLogLinkError(
            f"The event log link {path} points to {target}, which is not a file."
        )
    return target


def stage_beside(target: Path) -> tuple[IO[bytes], Path]:
    """Open a temporary file in *target*'s directory, so a replace is atomic."""
    handle = tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    )
    return handle, Path(handle.name)


def _publish(target: Path, source: Optional[Path]) -> None:
    """Replace the file *target* with a copy of *source*, or with an empty file."""
    handle, staged = stage_beside(target)
    try:
        with handle as output:
            if source is not None:
                with source.open("rb") as data:
                    shutil.copyfileobj(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def is_linked(path: Path) -> bool:
    """True when the log or its ``.jsonl.1`` backup is a symbolic link."""
    return path.is_symlink() or path.with_suffix(BACKUP_SUFFIX).is_symlink()


def rotate_linked(path: Path) -> None:
    """Move the active records into the backup without replacing either link.

    The caller holds the log's lock. The records are copied into the file the
    backup names, then the file the log names is emptied. A failure leaves the
    records in the active file, at worst also in the backup.
    """
    backup = path.with_suffix(BACKUP_SUFFIX)
    source = record_file(path)
    if source is None:
        return
    destination = record_file(backup) or backup
    if destination.exists() and os.path.samefile(source, destination):
        raise EventLogLinkError(f"The event log {path} and its backup {backup} name the same file.")
    _publish(destination, source)
    _publish(source, None)


def ends_open(path: Path) -> bool:
    """True when *path* has bytes and its last record has no line ending."""
    try:
        with path.open("rb") as data:
            if data.seek(0, os.SEEK_END) == 0:
                return False
            data.seek(-1, os.SEEK_END)
            return data.read(1) not in (b"\n", b"\r")
    except OSError:
        return False


def iter_records(source: IO[bytes]) -> Iterator[bytes]:
    """Yield each record with its own line ending (LF, CRLF or CR), byte for byte."""
    for line in source:
        for record in _AFTER_CR.split(line):
            if record:
                yield record


def decode_event(line: bytes) -> dict[str, Any] | None:
    """Return a JSON object, leaving malformed and non-object records unclassified."""
    try:
        event = json.loads(line.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def model_events(path: Path, *, demo_only: bool) -> Iterator[dict[str, Any]]:
    """Keep fixtures separate from measured data and skip shutdown summaries."""
    try:
        source = path.open("rb")
    except FileNotFoundError:
        return
    with source:
        for line in iter_records(source):
            row = decode_event(line)
            if row is None or (row.get("is_demo") is True) != demo_only:
                continue
            name = row.get("model")
            if not isinstance(name, str) or not name.strip():
                continue
            if row.get("event") == "shutdown" or row.get("type") == "shutdown":
                continue
            yield row
