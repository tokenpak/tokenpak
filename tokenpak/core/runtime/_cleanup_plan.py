# SPDX-License-Identifier: Apache-2.0
"""What ``tokenpak cleanup`` can remove from the TokenPak home, and how.

Looking changes nothing. It reads sizes from the files and opens a database only
in a way that cannot write. A change needs proof that nobody uses the target:

- A launch folder goes if the process of its lease has ended. A folder without a
  lease (made by an older TokenPak) goes if nothing in it changed for 14 days, and
  one from another computer after 90 days. No running program may name the folder in
  its command line, and no client of the ended process may still run.
- A database becomes smaller only while this process is the only one that has it
  open. SQLite itself moves the rows of the ``-wal`` file into the database. These
  files are never deleted here, because they can hold the newest rows.
- Rows are deleted only from the request ledger, and only with a limit of age that
  the user gives. The rows that a budget or a spend limit still counts stay.
- Unfinished spending records of TokenPakGuard are deleted only when the user chooses
  them (``--unfinished-spending``), after 30 days.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Iterator, Optional

from tokenpak import _paths
from tokenpak.core.runtime import _launch_lease
from tokenpak.core.runtime._storage_safety import delete, is_link
from tokenpak.platform import process

RECLAIMABLE = "reclaimable"
RETAINED = "retained"
BUSY = "busy"
UNVERIFIABLE = "unverifiable"

FOLDER = "launch_folder"
DATABASE = "database"
ROWS = "ledger_rows"

#: What a change came to.
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"

KEEP_DAYS = 14
#: The programs of another computer are not visible here, so its folders stay longer.
KEEP_DAYS_ELSEWHERE = 90
#: A launch folder has the name that ``tempfile.mkdtemp`` gives it.
_FOLDER_NAME = re.compile(r"(?:launch|session)-[a-z0-9_]{8}")
#: A client and its helpers get the place of their folder in this variable.
_SESSION_DIR_ENV = "TOKENPAK_COMPANION_SESSION_DIR"
_NOT_VISIBLE = "the running programs are not visible"
_ELSEWHERE = "made on another computer or in another container"

_MAGIC = b"SQLite format 3\0"
_LOCK_WAIT_S = 0.5
_PROGRAMS_WAIT_S = 20
#: A rewrite must free this much, and this part of the file.
_WORTH_BYTES = 1 << 20
_WORTH_PART = 20

JOURNAL = "journal.db"
#: A row without a date is never old.
_DATED = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*"
#: The tables of the ledger that grow with each request.
_DELETE_OLD = {
    "requests": "DELETE FROM requests WHERE timestamp < ? AND timestamp GLOB ?",
    "mutation_audit": "DELETE FROM mutation_audit WHERE timestamp < ? AND timestamp GLOB ?",
    "cache_invalidator_events": (
        "DELETE FROM cache_invalidator_events WHERE timestamp < ? AND timestamp GLOB ?"
    ),
}


@dataclass
class Target:
    """One thing that cleanup looked at."""

    kind: str
    path: Path
    state: str
    reason: str = ""
    bytes: int = 0
    count: int = 1
    outcome: str = ""


class Stopped(Exception):
    """The user said stop before something was deleted."""


class InUse(Exception):
    """Another program uses the target."""


# -- launch folders ----------------------------------------------------------


def running_programs() -> Optional[str]:
    """The command lines of all programs in one text. ``None`` if they are not visible.

    On Windows each line also has the number of the process that started the program.
    It stays the same when that process ends.
    """
    if process.is_windows():
        root = os.environ.get("SystemRoot", r"C:\Windows")
        command = [
            rf"{root}\System32\WindowsPowerShell\v1.0\powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-CimInstance Win32_Process | "
            "ForEach-Object { 'parent={0} {1}' -f $_.ParentProcessId, $_.CommandLine }",
        ]
    else:
        found = []
        for entry in Path("/proc").glob("[0-9]*"):
            for name in ("cmdline", "environ"):
                with contextlib.suppress(OSError):  # It has ended, or another user runs it.
                    found.append((entry / name).read_bytes())
        if found:
            return b"\n".join(found).decode("utf-8", "replace")
        command = ["ps", "-axww", "-o", "command="]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=_PROGRAMS_WAIT_S
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # This process is always in the list.
    return result.stdout if result.returncode == 0 and result.stdout.strip() else None


def _measure(folder: Path) -> tuple[int, float]:
    """The size of *folder* and the time of its newest change. Links are not followed."""
    size, newest, open_folders = 0, os.lstat(folder).st_mtime, [folder]
    while open_folders:
        for path in open_folders.pop().iterdir():
            info = os.lstat(path)
            newest = max(newest, info.st_mtime)
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
            elif stat.S_ISDIR(info.st_mode) and not is_link(path):
                open_folders.append(path)
    return size, newest


def _look_at_folder(folder: Path, programs: Callable[[], Optional[str]]) -> Target:
    def target(state: str, reason: str = "", size: int = 0) -> Target:
        return Target(FOLDER, folder, state, reason, size)

    try:
        if is_link(folder):
            return target(UNVERIFIABLE, "is a link")
        size, newest = _measure(folder)
    except OSError as exc:
        return target(UNVERIFIABLE, f"is not readable ({exc.strerror or exc})")
    use, pid = _launch_lease.use(folder)
    unchanged_days = (time.time() - newest) / 86_400
    if use == _launch_lease.RUNNING or os.environ.get(_SESSION_DIR_ENV) == str(folder):
        return target(BUSY, "in use by a running client", size)
    if use == _launch_lease.ELSEWHERE and unchanged_days < KEEP_DAYS_ELSEWHERE:
        return target(UNVERIFIABLE, _ELSEWHERE, size)
    if use == _launch_lease.UNKNOWN and unchanged_days < KEEP_DAYS:
        return target(RETAINED, f"changed in the last {KEEP_DAYS} days", size)
    text = programs()
    if text is None:
        return target(UNVERIFIABLE, _NOT_VISIBLE, size)
    if folder.name in text:
        return target(BUSY, "named by a running program", size)
    if use == _launch_lease.ENDED and f"parent={pid} " in text:
        return target(BUSY, "its client still runs", size)
    return target(RECLAIMABLE, "", size)


def launch_folders(programs: Optional[Callable[[], Optional[str]]] = None) -> list[Target]:
    """Each launch folder of this home. Other files beside them are never a target."""
    companion = _paths.companion_write_dir()
    place = _paths.companion_run_dir()
    try:
        for folder in (companion, place):
            if is_link(folder):
                return [Target(FOLDER, folder, UNVERIFIABLE, "is a link")]
        names = sorted(path.name for path in place.iterdir() if _FOLDER_NAME.fullmatch(path.name))
        folders = [place / name for name in names if not (place / name).is_file()]
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [Target(FOLDER, place, UNVERIFIABLE, f"is not readable ({exc.strerror or exc})")]
    programs = programs or functools.lru_cache(maxsize=1)(running_programs)
    return [_look_at_folder(folder, programs) for folder in folders]


def may_have_a_client(folder: Target) -> bool:
    """Whether a client of this computer can still use *folder*."""
    return folder.state != RECLAIMABLE and folder.reason != _ELSEWHERE


def remove_folder(target: Target, programs: Callable[[], Optional[str]]) -> None:
    """Delete the folder if it is still free, and note the result in *target*."""
    now = _look_at_folder(target.path, programs)
    target.state, target.reason, target.bytes = now.state, now.reason, now.bytes
    if now.state != RECLAIMABLE:
        target.outcome = SKIPPED
        return
    # Windows does not rename a folder with an open file, so it stays complete.
    prefix = target.path.name.partition("-")[0]
    away = target.path.with_name(f"{prefix}-{secrets.token_hex(4)}")
    place, lease = target.path, None
    try:
        with contextlib.suppress(FileNotFoundError):
            lease = (target.path / _launch_lease.NAME).read_bytes()
        target.path.rename(away)
        place = away
        delete(away)
        target.outcome = DONE
    except FileNotFoundError:
        target.outcome, target.reason, target.bytes = SKIPPED, "another cleanup deleted it", 0
    except OSError as exc:
        target.outcome, target.reason, target.path = FAILED, exc.strerror or str(exc), place
        if lease is not None:  # The next cleanup can then delete the rest.
            with contextlib.suppress(OSError):
                (place / _launch_lease.NAME).write_bytes(lease)


# -- databases ---------------------------------------------------------------


def _pages(path: Path) -> Optional[tuple[int, int]]:
    """The bytes of all pages and of the free pages, from the first bytes of the file.

    ``None`` if it is no SQLite database. Opening it with SQLite could change it.
    """
    with path.open("rb") as stream:
        head = stream.read(100)
    if len(head) < 100 or not head.startswith(_MAGIC):
        return None
    page = int.from_bytes(head[16:18], "big")
    page = 65_536 if page == 1 else page
    return path.stat().st_size, page * int.from_bytes(head[36:40], "big")


def _size(path: Path) -> int:
    """The size of a database with its ``-wal`` file."""
    size = 0
    for file in (path, path.with_name(path.name + "-wal")):
        with contextlib.suppress(FileNotFoundError):
            size += file.stat().st_size
    return size


def _worth_a_rewrite(total: int, free: int) -> bool:
    return free >= _WORTH_BYTES and free * _WORTH_PART >= total


def _open_to_read(path: Path, options: str = "") -> sqlite3.Connection:
    where = f"{path.absolute().as_uri()}?mode=ro{options}"
    return sqlite3.connect(where, uri=True, timeout=_LOCK_WAIT_S)


def _read(path: Path, question: Callable[[sqlite3.Connection], int]) -> int:
    """Ask the database at *path* strictly read-only without mutating source or ``-shm`` files."""
    with _paths._open_monitor_readonly(path, immutable=True) as connection:
        return question(connection)


def _has_requests(path: Path) -> bool:
    return bool(_read(path, lambda connection: "requests" in _aging_tables(connection)))


def _same_path(left: Path, right: Path) -> bool:
    """True when *left* and *right* identify the same database as opened by the OS.

    All Guard-side paths (env, config, and default) are lexically normalized via
    ``_guard_path._expand_guard_path`` (matching ``_sqlite._key``) before reaching
    this check, whereas raw ledger/journal paths are opened directly by the OS.
    Checking raw OS identity (``os.stat`` with non-zero inodes, then
    ``Path.resolve(strict=False)``, reserving lexical ``abspath`` strictly for
    resolution failures) handles both directions:
    - Guard YAML ``/a/link/../guard.db`` -> normalized to ``/a/guard.db`` != ``/b/guard.db``
    - Ledger ``/a/link/../monitor.db`` -> OS identity ``/b/monitor.db`` == Guard ``/b/monitor.db``
    """
    if os.path.normcase(str(left.absolute())) == os.path.normcase(str(right.absolute())):
        return True
    with contextlib.suppress(OSError):
        st_left = os.stat(left)
        st_right = os.stat(right)
        # Only trust (st_dev, st_ino) identity when both inodes are non-zero (avoids 0-inode VFS collisions).
        if st_left.st_ino != 0 and st_right.st_ino != 0:
            return os.path.samestat(st_left, st_right)
    try:
        resolved_left = left.resolve(strict=False)
        resolved_right = right.resolve(strict=False)
    except (OSError, RuntimeError):
        raw_left, raw_right = str(left), str(right)
        if not raw_left.startswith("\\\\") and not raw_right.startswith("\\\\"):
            return os.path.normcase(os.path.abspath(raw_left)) == os.path.normcase(
                os.path.abspath(raw_right)
            )
        return False
    return os.path.normcase(str(resolved_left)) == os.path.normcase(str(resolved_right))


def _probe_ledger_file() -> tuple[Optional[Path], Optional[str]]:
    """Return ``(path, None)`` when positively identified as a ledger, or ``(path, problem)``."""
    for path in _paths._monitor_db_candidates():
        with contextlib.suppress(OSError):
            if not path.is_file() or not _pages(path):
                continue
            try:
                if not _has_requests(path):
                    continue
            except (OSError, sqlite3.Error) as exc:
                return path, f"cannot verify ledger schema ({exc})"
            return path, None
    return None, None


def ledger_file() -> Optional[Path]:
    """The request ledger, only when positively verified to contain a ``requests`` table."""
    path, problem = _probe_ledger_file()
    if problem is not None:
        return None
    return path


@dataclass(frozen=True)
class _PlannedDatabase:
    """Discovered database target with all applicable roles preserved across look -> apply."""

    path: Path
    roles: frozenset[str]  # subset of {"ledger", "journal", "guard_default", "guard_configured"}
    guard_source: str = ""


_PLANNED_DB_CONTEXT: ContextVar[Optional[_PlannedDatabase]] = ContextVar(
    "tokenpak_cleanup_planned_db", default=None
)


@contextlib.contextmanager
def _with_planned_database(
    path: Path, roles: frozenset[str], guard_source: str = ""
) -> Iterator[None]:
    """Bind a discovered database target's planned roles for the duration of tidy_database()."""
    token = _PLANNED_DB_CONTEXT.set(
        _PlannedDatabase(path=path, roles=roles, guard_source=guard_source)
    )
    try:
        yield
    finally:
        _PLANNED_DB_CONTEXT.reset(token)


def _planned_databases_for(ledger: Optional[Path]) -> list[_PlannedDatabase]:
    from tokenpak.core._guard_path import resolve_configured_guard_db_path

    guard_path, guard_source = resolve_configured_guard_db_path()
    guard_role = "guard_configured" if guard_source in ("config", "env") else "guard_default"
    candidates: list[tuple[Path, str, str]] = []
    if ledger is not None:
        candidates.append((ledger, "ledger", ""))
    candidates.append((_paths.companion_write_dir() / JOURNAL, "journal", ""))
    candidates.append((guard_path, guard_role, guard_source))
    planned: list[_PlannedDatabase] = []
    for cand_path, cand_role, cand_source in candidates:
        if not cand_path.is_file():
            continue
        for idx, existing in enumerate(planned):
            if _same_path(cand_path, existing.path):
                planned[idx] = _PlannedDatabase(
                    path=existing.path,
                    roles=existing.roles | {cand_role},
                    guard_source=cand_source or existing.guard_source,
                )
                break
        else:
            planned.append(
                _PlannedDatabase(
                    path=cand_path,
                    roles=frozenset({cand_role}),
                    guard_source=cand_source,
                )
            )
    return planned


def _database_files_for(ledger: Optional[Path]) -> list[Path]:
    return [entry.path for entry in _planned_databases_for(ledger)]


def database_files() -> list[Path]:
    """The request ledger, the journal and the store of held requests, if they exist."""
    return _database_files_for(ledger_file())


def look_at_database(path: Path, busy: Optional[str]) -> Target:
    """*busy* is the reason why a program can have it open, or ``None``."""
    try:
        if is_link(path):
            return Target(DATABASE, path, UNVERIFIABLE, "it is a link")
        pages = _pages(path)
        if pages is None:
            return Target(DATABASE, path, UNVERIFIABLE, "it is no SQLite database")
        total, free = pages
        wal = _size(path) - total
    except OSError as exc:
        return Target(DATABASE, path, UNVERIFIABLE, f"it cannot be read ({exc.strerror or exc})")
    win = (free if _worth_a_rewrite(total, free) else 0) + (wal if wal >= _WORTH_BYTES else 0)
    if not win:
        return Target(DATABASE, path, RETAINED, "it has little free space")
    if busy:
        return Target(DATABASE, path, BUSY, busy, win)
    return Target(DATABASE, path, RECLAIMABLE, "", win)


def first_day_to_keep(days: int, counted_s: float = 0, today: Optional[date] = None) -> str:
    """Rows of *days* days, of this month, and of the last *counted_s* seconds stay."""
    today = today or date.today()
    with contextlib.suppress(OverflowError):
        counted = timedelta(seconds=counted_s, days=1)
        return min(today - timedelta(days=days), today.replace(day=1), today - counted).isoformat()
    return date.min.isoformat()


def look_at_old_rows(path: Path, first_day: str, busy: Optional[str]) -> Target:
    """The requests in the ledger from before *first_day*."""

    def target(state: str, reason: str = "", count: int = 0) -> Target:
        return Target(ROWS, path, state, reason, count=count)

    if busy:
        return target(BUSY, busy)
    if is_link(path):
        return target(UNVERIFIABLE, "it is a link")
    try:
        count = _read(path, lambda connection: _count_old_rows(connection, first_day))
    except (OSError, sqlite3.Error) as exc:
        return target(UNVERIFIABLE, f"it cannot be read ({exc})")
    if count < 0:
        return target(RETAINED, "it has no requests")
    if not count:
        return target(RETAINED, f"no request is from before {first_day}")
    return target(RECLAIMABLE, "", count)


def _count_old_rows(connection: sqlite3.Connection, first_day: str) -> int:
    if "requests" not in _aging_tables(connection):
        return -1
    count: int = connection.execute(
        "SELECT count(*) FROM requests WHERE timestamp < ? AND timestamp GLOB ?",
        (first_day, _DATED),
    ).fetchone()[0]
    return count


def _aging_tables(connection: sqlite3.Connection) -> list[str]:
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    return [name for name in _DELETE_OLD if name in tables]


@contextlib.contextmanager
def _maintenance_lock(path: Path) -> Iterator[sqlite3.Connection]:
    """The only connection to the database at *path*, up to the end of the block.

    Raise :class:`InUse` if another program has it open. A program that comes later
    waits for its own time limit and then gets "locked".
    """
    where = f"{path.absolute().as_uri()}?mode=rw"
    connection = sqlite3.connect(where, uri=True, timeout=_LOCK_WAIT_S, isolation_level=None)
    with closing(connection):
        connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        try:
            connection.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc):
                raise InUse("another program has it open") from exc
            raise
        connection.execute("COMMIT")  # The lock stays until the connection is closed.
        yield connection


def _lacks_room(path: Path, needed: int) -> str:
    if shutil.disk_usage(path.parent).free >= needed:
        return ""
    return f"this needs {needed:,} free bytes on the disk"


def _rewrite_needs(path: Path, used: int) -> int:
    """A rewrite makes a second and a third copy of the data for a short time."""
    copies = 2
    with contextlib.suppress(OSError):
        copies += os.stat(tempfile.gettempdir()).st_dev == os.stat(path).st_dev
    return copies * used


def _check(connection: sqlite3.Connection) -> None:
    state = connection.execute("PRAGMA quick_check(1)").fetchone()[0]
    if state != "ok":
        raise sqlite3.DatabaseError(f"it is damaged ({state})")


def _check_without_a_change(path: Path) -> bool:
    """Look for damage before SQLite moves the rows of the ``-wal`` file.

    Return ``False`` if only a connection that writes can read the database.
    """
    with closing(_open_to_read(path)) as connection:
        try:
            _check(connection)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc):
                raise InUse("another program has it open") from exc
            return False
    return True


def _schema_problem_without_a_change(
    path: Path, *, is_ledger: bool, is_configured_guard: bool
) -> str:
    """Inspect schema read-only before acquiring an exclusive write lock."""
    try:
        with _paths._open_monitor_readonly(path, immutable=True) as connection:
            return _schema_problem_for_tidy(
                connection,
                is_ledger=is_ledger,
                is_configured_guard=is_configured_guard,
            )
    except (OSError, sqlite3.Error):
        pass
    try:
        with closing(_open_to_read(path)) as connection:
            return _schema_problem_for_tidy(
                connection,
                is_ledger=is_ledger,
                is_configured_guard=is_configured_guard,
            )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc):
            raise InUse("another program has it open") from exc
        return ""
    except sqlite3.Error:
        return ""


def _guard_schema_problem(connection: sqlite3.Connection, *, require_affirmative: bool) -> str:
    """Return a refusal reason if Guard schema rules disallow compaction, else ``""``."""
    from tokenpak.core._guard_schema import GUARD_TABLE_SPECS, verify_companion_guard_tables

    tables = {
        str(row[0]).lower()
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not str(row[0]).startswith("sqlite_")
    }
    if not (tables & GUARD_TABLE_SPECS.keys()):
        if require_affirmative:
            return (
                "is not a recognized TokenPakGuard database (no Guard tables found); "
                "skipped compaction"
            )
        return ""
    if not verify_companion_guard_tables(connection):
        return (
            "contains unrelated tables or unrecognized schema beside Guard tables; "
            "skipped compaction"
        )
    has_trigger = (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='pending_requests' COLLATE NOCASE"
        ).fetchone()
        is not None
    )
    if has_trigger:
        return "contains triggers on pending_requests; skipped compaction"
    return ""


def _has_mixed_guard_tables(connection: sqlite3.Connection) -> bool:
    """True when *connection* has any Guard table name alongside unrelated tables or bad schemas."""
    return bool(_guard_schema_problem(connection, require_affirmative=False))


def _schema_problem_for_tidy(
    connection: sqlite3.Connection,
    *,
    is_ledger: bool,
    is_configured_guard: bool,
) -> str:
    if is_ledger and "requests" not in _aging_tables(connection):
        return "is not a TokenPak request ledger (missing requests table); skipped compaction"
    return _guard_schema_problem(connection, require_affirmative=is_configured_guard)


def tidy_database(
    path: Path, first_day: Optional[str] = None, stopped: Callable[[], bool] = lambda: False
) -> tuple[int, int, str]:
    """Make the database smaller.

    Return the number of deleted requests, the freed bytes, and why the file did not
    become smaller (empty if it did). *first_day* deletes the older rows of the ledger
    first. Raise :class:`InUse`, :class:`Stopped`, ``sqlite3.Error`` or ``OSError`` if
    nothing changed. The other rows are safe in each case, also if the computer stops in the
    middle. If *stopped* says so after the delete, the file keeps its size.
    """
    if is_link(path):
        raise OSError("it is a link")
    from tokenpak.core._guard_path import resolve_configured_guard_db_path

    planned = _PLANNED_DB_CONTEXT.get()
    if planned is not None and not _same_path(planned.path, path):
        planned = None

    def _refuse_before_change(reason: str) -> tuple[int, int, str]:
        if first_day is not None:
            raise OSError(reason)
        return 0, 0, reason

    config_error: Optional[Exception] = None
    current_guard_path: Optional[Path] = None
    current_guard_source = ""
    try:
        current_guard_path, current_guard_source = resolve_configured_guard_db_path(strict=True)
    except Exception as exc:
        config_error = exc

    is_configured_guard = False
    is_ledger = first_day is not None
    if planned is not None:
        if "ledger" in planned.roles:
            is_ledger = True
        if "guard_configured" in planned.roles:
            is_configured_guard = True
            if config_error is not None or current_guard_path is None:
                return _refuse_before_change(
                    "configured Guard database configuration became unavailable since planning; "
                    "skipped compaction"
                )
            if current_guard_source != planned.guard_source or not _same_path(
                path, current_guard_path
            ):
                return _refuse_before_change(
                    "configured Guard database target changed since planning; skipped compaction"
                )
        elif config_error is not None:
            return _refuse_before_change(
                "configured Guard database configuration became unavailable since planning; "
                "skipped compaction"
            )
        elif (
            current_guard_path is not None
            and current_guard_source in ("config", "env")
            and _same_path(path, current_guard_path)
        ):
            # Target became a configured Guard database between planning and application.
            is_configured_guard = True
    else:
        default_guard = _paths.write_home().absolute() / "spend_guard.db"
        default_journal = (_paths.companion_write_dir() / JOURNAL).absolute()
        is_ledger = is_ledger or any(
            _same_path(path, candidate) for candidate in _paths._monitor_db_candidates()
        )
        if config_error is not None:
            return _refuse_before_change(
                "configured Guard database configuration is unavailable; skipped compaction"
            )
        # Enforce configured Guard verification independently of ledger/journal classification.
        if (
            current_guard_path is not None
            and current_guard_source in ("config", "env")
            and _same_path(path, current_guard_path)
        ):
            is_configured_guard = True
        elif (
            not is_ledger
            and not _same_path(path, default_guard)
            and not _same_path(path, default_journal)
        ):
            is_configured_guard = True
    before, deleted, problem = _size(path), 0, ""
    checked = _check_without_a_change(path)
    if stopped():
        raise Stopped
    schema_problem = _schema_problem_without_a_change(
        path,
        is_ledger=is_ledger,
        is_configured_guard=is_configured_guard,
    )
    if schema_problem:
        return _refuse_before_change(schema_problem)
    if stopped():
        raise Stopped
    with _maintenance_lock(path) as connection:
        connection.execute("PRAGMA secure_delete=ON")
        if not checked:
            _check(connection)
        schema_problem = _schema_problem_for_tidy(
            connection,
            is_ledger=is_ledger,
            is_configured_guard=is_configured_guard,
        )
        if schema_problem:
            return _refuse_before_change(schema_problem)
        if first_day is not None:
            problem = _lacks_room(path, before)  # SQLite first notes each change.
            if problem:
                raise OSError(problem)
            deleted = _delete_old_rows(connection, first_day, stopped)
        elif stopped():
            raise Stopped
        page, total, free = (
            connection.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("page_size", "page_count", "freelist_count")
        )
        try:
            if stopped():
                problem = "stopped"
            elif _worth_a_rewrite(page * total, page * free):
                problem = _lacks_room(path, _rewrite_needs(path, page * (total - free)))
                if not problem:
                    connection.execute("PRAGMA temp_store=MEMORY")
                    connection.execute("VACUUM")
            if not problem:
                ckpt = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if ckpt is not None and (ckpt[0] or ckpt[2] < ckpt[1]):
                    problem = "WAL checkpoint incomplete; close readers and rerun"
        except (OSError, sqlite3.Error) as exc:
            problem = str(exc)
    return deleted, max(0, before - _size(path)), problem


def _delete_old_rows(
    connection: sqlite3.Connection, first_day: str, stopped: Callable[[], bool]
) -> int:
    """Delete all of them or, after an error or a stop, none."""
    deleted = 0
    connection.execute("BEGIN")
    try:
        for table in _aging_tables(connection):
            if stopped():
                raise Stopped
            count = connection.execute(_DELETE_OLD[table], (first_day, _DATED)).rowcount
            deleted += count if table == "requests" else 0
        if stopped():
            raise Stopped
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:  # After some errors SQLite has done this itself.
            connection.execute("ROLLBACK")
        raise
    return deleted
