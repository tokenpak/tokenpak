# SPDX-License-Identifier: Apache-2.0
"""Shared access to the active compression event log."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO, Any, Optional

LOG_NAME = "compression_events.jsonl"
BACKUP_SUFFIX = ".jsonl.1"
_LOCK_NAME = f".{LOG_NAME}.lock"
# Each retry follows a home directory that appeared while the locks were taken.
_LOCK_ATTEMPTS = 5


class EventLogLinkError(OSError):
    """A linked event log or backup names a missing file or the wrong file."""


class EventLogLockError(OSError):
    """The lock file beside the event log cannot be opened or created."""


def _hold(handle: IO[bytes]) -> None:
    # The OS releases the lock when the handle closes, even if the writer
    # exits unexpectedly.
    if os.name == "nt":
        windows = importlib.import_module("msvcrt")
        handle.seek(0)
        windows.locking(handle.fileno(), windows.LK_LOCK, 1)
    else:
        posix = importlib.import_module("fcntl")
        posix.flock(handle.fileno(), posix.LOCK_EX)


@contextmanager
def _exclusive(lock: Path, *, create: bool = True) -> Iterator[bool]:
    """Hold *lock*. Without *create*, a missing lock file is not created or held."""
    try:
        handle: IO[bytes] = lock.open("a+b" if create else "rb")
    except FileNotFoundError:
        if create:
            raise
        yield False
        return
    except OSError as exc:
        raise EventLogLockError(f"Cannot open the event log lock {lock}: {exc}") from exc
    with handle:
        _hold(handle)
        yield True


@contextmanager
def event_writer(path: Path) -> Iterator[Path]:
    """Serialize changes to an explicitly chosen log with a lock beside it.

    The lock file is the one :func:`active_event_log` holds when *path* is the
    default log in a TokenPak home, so both kinds of writer exclude each other.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive(path.with_name(f".{path.name}.lock")):
        yield path


def _homes() -> list[Path]:
    """Every home that can hold the active log, in lock order."""
    from tokenpak import _paths

    scoped = os.environ.get(_paths.ENV_VAR, "").strip()
    if scoped:
        return [Path(scoped).expanduser()]
    return [_paths.canonical_home(), _paths.legacy_home()]


def _present(homes: list[Path]) -> list[Path]:
    return [home for home in homes if home.is_dir()]


@contextmanager
def active_event_log(*, create: bool = True) -> Iterator[Optional[Path]]:
    """Lock every home that can hold the log, then resolve the active log.

    The lock is taken before the path is chosen, so a concurrent writer or a
    ``tokenpak home migrate`` cannot move the log between the choice and the
    write. Only existing homes are locked, so this never creates a second home
    beside a legacy install. When a home appears while the locks are being
    taken, they are released and taken again in the same order.

    Without *create*, yields ``None`` instead of creating a home when no home
    exists yet (and so no log can exist).
    """
    from tokenpak import _paths
    from tokenpak.telemetry._proxy_stats import default_log_path

    homes = _homes()
    for _ in range(_LOCK_ATTEMPTS):
        present = _present(homes)
        if not present:
            if not create:
                yield None
                return
            _paths.write_home().mkdir(mode=0o700, parents=True, exist_ok=True)
            continue
        with ExitStack() as held:
            for home in present:
                held.enter_context(_exclusive(home / _LOCK_NAME))
            if _present(homes) == present:
                yield default_log_path()
                return
    raise OSError("TokenPak home directories kept changing. Retry the command.")


@contextmanager
def migration_lock(canonical: Path, legacy: Path) -> Iterator[None]:
    """Exclude event log writers while ``home migrate`` copies the log.

    The canonical home must exist. A lock file is never created in the legacy
    home, which migration does not write. A writer that creates the legacy
    lock after this check finds the canonical home when it checks the homes
    again, and then waits for the canonical lock.
    """
    with _exclusive(canonical / _LOCK_NAME), _exclusive(legacy / _LOCK_NAME, create=False):
        yield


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


def rotate_event_log(path: Path) -> None:
    """Move the active records into the single ``.jsonl.1`` backup.

    The caller holds the log's lock. Plain files are renamed as before. When
    the log or its backup is a link, the records are copied into the backup's
    target and the active target is then emptied, so both links stay in place.
    A failure leaves the records in the active file, at worst also in the backup.
    """
    backup = path.with_suffix(BACKUP_SUFFIX)
    if not path.is_symlink() and not backup.is_symlink():
        os.replace(path, backup)
        return
    source = record_file(path)
    if source is None:
        return
    destination = record_file(backup) or backup
    if destination.exists() and os.path.samefile(source, destination):
        raise EventLogLinkError(f"The event log {path} and its backup {backup} name the same file.")
    _publish(destination, source)
    _publish(source, None)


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
        for line in source:
            row = decode_event(line)
            if row is None or (row.get("is_demo") is True) != demo_only:
                continue
            name = row.get("model")
            if not isinstance(name, str) or not name.strip():
                continue
            if row.get("event") == "shutdown" or row.get("type") == "shutdown":
                continue
            yield row
