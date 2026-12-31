# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home migrate`` — consolidate a split home, merging and never overwriting.

An install can end up with state in both the legacy home and the canonical
home: a companion that started writing the canonical home while the proxy
stayed on the legacy one. This module merges the legacy home into the
canonical one.

Rules, in one place:

* The product-state set comes from :mod:`tokenpak._paths`. Anything else in the
  legacy home is reported as left in place and is never read or copied.
* The legacy tree is never written. SQLite sources are snapshotted into a
  private temporary directory first, so a database with un-checkpointed WAL
  rows is read completely and no ``-wal``/``-shm`` file is touched in place.
* Symbolic links are never followed or copied through; they are recreated as
  links with the same target. A junction in the legacy home is reported instead.
* New content is written to a new, private file beside the target and then moved
  there, so nothing that already has a temporary-looking name is used or replaced.
* Nothing is copied byte-for-byte onto a live database. A missing database is
  created from a snapshot through the SQLite backup API; an existing one gets
  rows merged in a transaction. Two request ledgers of different versions get the
  schema of this version first, the legacy one in its snapshot only.
* The entries of a context store (``ctx_store.db``) form a chain of hashes, so two
  stores are never mixed. A store that continues the other one is kept or taken as a
  whole. Two stores with different histories are a conflict.
* Every target file is backed up under ``<canonical>/backups/home-migrate-<utc>/``
  immediately before it is first modified. A backup never replaces an earlier one:
  when the place is taken, the run goes on in a new ``home-migrate-<utc>-<random>/``.
* The default is a dry run. ``--apply`` writes, and only while TokenPak is idle and
  no other ``--apply`` runs (:func:`_apply_lock`).
* Only a clean apply is a finished migration. Any conflict (or a merge that kept
  differing canonical values) leaves the run incomplete: it exits non-zero, says
  which legacy data was not carried over, and records that in the receipt.
  Any earlier receipt is removed before an apply starts, so a run that stops
  part-way cannot leave an old success standing.
"""

from __future__ import annotations

import errno
import filecmp
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from codecs import BOM_UTF8
from contextlib import closing, contextmanager, redirect_stdout, suppress
from dataclasses import dataclass, field
from os import fstat
from pathlib import Path
from typing import Any, Iterator, Optional

from tokenpak._paths import _open_here
from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_FAILURE, EXIT_OK

COPY = "COPY"
MERGE = "MERGE"
SKIP_IDENTICAL = "SKIP-identical"
SKIP_CANONICAL = "SKIP-canonical"
SKIP_LOG = "SKIP-log"
SKIP_RUNTIME = "SKIP-runtime"
KEEP_LEGACY = "KEEP-legacy-only"
CONFLICT = "CONFLICT"
LINK = "LINK"

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_BATCH = 5000
_LICENSE = "license.json"
_LEDGER = "monitor.db"
_CONTEXT = "ctx_store.db"
_LEGACY_SUFFIX = ".legacy"

#: ``outcome`` in the JSON report. Only ``complete`` is a finished migration.
OUTCOME_PLANNED = "planned"
OUTCOME_COMPLETE = "complete"
OUTCOME_INCOMPLETE = "incomplete"  # applied, but items still need the user
OUTCOME_UNRECORDED = "unrecorded"  # merged cleanly, but the receipt was not written


class _Busy(Exception):
    """Something is using TokenPak or a target database right now."""


class _IdleProbeError(Exception):
    """The activity check found no known activity but could not establish idle."""


class _ApplyStopped(Exception):
    """An item failed during apply and was recorded in the plan."""


#: How a file system says that it has no locks at all.
_NO_LOCKS = {errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP}
_NO_NEW_FILES = {errno.EACCES, errno.EPERM, errno.EROFS}
_LOCK_NAME = ".home-migrate.lock"


def _lock_file(fd: int) -> None:
    """Lock *fd* until it is closed, or raise :class:`OSError` when another holds it."""
    try:
        import fcntl
    except ImportError:
        try:
            import msvcrt
        except ImportError:
            raise OSError(errno.ENOTSUP, "this platform has no file locks") from None
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _note_no_lock(reason: str) -> None:
    _emit(
        f"Note: {reason}, so nothing stops a second home migration. Do not start one now.",
        file=sys.stderr,
    )


def _open_lock(path: Path) -> int:
    """Open and lock *path*, which an earlier run may be removing right now."""
    for _ in range(10):
        _write_stat(path)  # Do not create the target of a dangling link.
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0), 0o600)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(errno.EINVAL, "the lock must be a regular file", str(path))
            try:
                _lock_file(fd)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    raise _Busy("another home migration is running") from error
                if error.errno not in _NO_LOCKS:
                    raise
                _note_no_lock("this file system has no locks")
            # Windows does not remove an open file. Elsewhere the last holder may
            # have removed this one, and then the lock keeps nobody out.
            with suppress(FileNotFoundError):
                if os.name == "nt" or os.path.samestat(opened, os.stat(path)):
                    return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    raise _Busy("another home migration is running")


_apply_mutex = threading.RLock()
_apply_locked = False  # only read and written by the thread that holds _apply_mutex


@contextmanager
def _apply_lock(home: Path) -> Iterator[None]:
    """Let one ``--apply`` at a time write to the canonical *home*; else :class:`_Busy`.

    Two applies would both read the canonical records before either appended to
    them. The empty lock file is in the home, and goes when the apply ends. So does
    a home that was made for it and is still empty, because an existing home
    changes where other code looks for an install. The system releases the lock of
    a process that dies; the file it leaves is used again. ``run`` and the
    ``build`` it calls share one lock.
    """
    global _apply_locked

    if not _apply_mutex.acquire(blocking=False):
        raise _Busy("another home migration is running")
    try:
        if _apply_locked or (os.path.lexists(home) and not home.is_dir()):
            yield  # Nothing can be written below a file or a dangling link.
            return
        path = home / _LOCK_NAME
        made = False
        fd = None
        try:
            for attempt in range(10):
                try:
                    if _write_stat(home) is None:
                        _mkdirs(home)
                        made = True
                    fd = _open_lock(path)
                    break
                except (FileExistsError, FileNotFoundError):
                    # Another run made or removed the home in between.
                    if attempt == 9 or os.path.lexists(path):
                        raise
                except OSError as error:
                    if error.errno not in _NO_NEW_FILES or os.path.lexists(path):
                        raise
                    # The run may still reach its folders, and reports what it cannot write.
                    _note_no_lock(f"{home} takes no new files")
                    break
        except (OSError, _Busy) as error:
            if made:
                with suppress(OSError):
                    home.rmdir()
            if isinstance(error, _Busy):
                raise
            raise _Busy(f"could not take the migration lock {path} ({error})") from error
        _apply_locked = True
        try:
            yield
        finally:
            _apply_locked = False
            if fd is not None:
                _remove_lock(path, fd)
            if made:
                with suppress(OSError):
                    home.rmdir()  # Fails unless it is still empty.
    finally:
        _apply_mutex.release()


def _remove_lock(path: Path, fd: int) -> None:
    """Remove the lock file and release the lock."""
    empty = os.fstat(fd).st_size == 0  # Anything else is not from this command.
    if os.name == "nt":
        os.close(fd)  # An open file cannot be removed, also not by the next run.
    try:
        if empty:
            with suppress(OSError):
                path.unlink()
    finally:
        if os.name != "nt":
            os.close(fd)


@dataclass
class Item:
    """One line of the plan."""

    path: str
    action: str
    detail: str = ""
    rows: int = 0
    #: Name of the ``.legacy`` copy kept beside the canonical file, when there is one.
    side: str = ""
    #: Something here still needs the user. Always true for a conflict; also set
    #: for a merge that kept differing canonical values.
    unresolved: bool = False

    def __post_init__(self) -> None:
        if self.action == CONFLICT:
            self.unresolved = True

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "action": self.action, "detail": self.detail, "rows": self.rows}


@dataclass
class _Ctx:
    legacy: Path
    canonical: Path
    apply: bool
    scratch: Path
    stamp: str
    items: list[Item] = field(default_factory=list)
    backed_up: set[Path] = field(default_factory=set)
    #: Archives this run wrote to. The last one takes the next backup.
    archives: list[Path] = field(default_factory=list)
    counter: int = 0

    @property
    def backup_root(self) -> Path:
        if self.archives:
            return self.archives[-1]
        return self.canonical / "backups" / f"home-migrate-{self.stamp}"

    def tmp(self, suffix: str = "") -> Path:
        self.counter += 1
        return self.scratch / f"{self.counter}{suffix}"


# --------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------


def _private_mode(path: Path) -> int:
    """Source mode with group and other bits cleared (the home is private)."""
    try:
        return stat.S_IMODE(path.stat().st_mode) & 0o700
    except OSError:
        return 0o600


def _write_stat(path: Path) -> Optional[os.stat_result]:
    """Inspect a destination without treating a broken link as a vacant name."""
    try:
        return path.stat()
    except (FileNotFoundError, NotADirectoryError):
        if os.path.lexists(path):
            raise FileNotFoundError(errno.ENOENT, f"destination is a dangling link: {path}")
        return None


def _is_special(path: Path) -> bool:
    """A FIFO, socket or device, also behind a link. Opening one can block for good."""
    try:
        mode = path.stat().st_mode
    except OSError:
        return False  # The caller meets the same error and reports it.
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))


def _mkdirs(path: Path) -> None:
    """Create *path* and any missing parents with mode 0700."""
    todo: list[Path] = []
    cur = path
    while _write_stat(cur) is None:
        todo.append(cur)
        cur = cur.parent
    for d in reversed(todo):
        d.mkdir(mode=0o700)
        os.chmod(d, 0o700)


def _is_sqlite(path: Path, *, strict: bool = False) -> bool:
    return path.name.endswith(_SQLITE_SUFFIXES) and _is_sqlite_content(path, strict=strict)


def _snapshot(src: Path, ctx: _Ctx) -> Path:
    """A consistent private copy of a SQLite database, WAL rows included.

    Copies the database, its ``-wal`` and its ``-journal`` into the scratch directory
    (never the ``-shm``, which is rebuilt), opens that copy, and backs it up into a
    clean single file. SQLite takes back there what a crash left uncommitted, and
    ignores a journal that is empty or was finished. The source files are only read.
    """
    work = ctx.tmp("-snap")
    work.mkdir()
    copy = work / src.name
    for _ in range(3):
        before = _sizes(src)
        shutil.copyfile(src, copy)
        for suffix in ("-wal", "-journal"):
            side, private = Path(f"{src}{suffix}"), Path(f"{copy}{suffix}")
            private.unlink(missing_ok=True)  # From an attempt before a change.
            if not side.exists():
                continue
            try:
                shutil.copyfile(side, private)
            except FileNotFoundError:
                continue  # Just finished: the sizes differ now.
            except OSError as error:
                if suffix == "-wal":
                    raise
                # Without it, uncommitted rows would pass for good ones.
                raise sqlite3.DatabaseError(f"cannot read its {suffix}: {error}") from error
        if before == _sizes(src):
            break
    else:
        raise _Busy(f"{src.name} is changing while being read")
    out = work / "snapshot.db"
    source = sqlite3.connect(str(copy))
    try:
        target = sqlite3.connect(str(out))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return out


def _sizes(src: Path) -> tuple[int, ...]:
    wal = Path(str(src) + "-wal")
    journal = Path(str(src) + "-journal")
    sizes = (src.stat().st_size, wal.stat().st_size if wal.exists() else -1)
    try:
        info = journal.stat()
    except OSError:
        return sizes
    # A database and a journal of two different transactions must not be paired.
    return (*sizes, info.st_size, info.st_mtime_ns, src.stat().st_mtime_ns)


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------


@contextmanager
def _staged(dest: Path) -> Iterator[Path]:
    """A new file (0600) beside *dest* that replaces it when the block succeeds.

    A fixed name could already belong to a link, and a write would go through it.
    """
    fd, name = tempfile.mkstemp(
        prefix=f".{dest.name[:60]}.", suffix=".migrate-tmp", dir=dest.parent
    )
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        os.replace(tmp, dest)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def _backup(dest: Path, ctx: _Ctx) -> None:
    """Back up *dest* (once) before it is modified. Apply mode only."""
    if not ctx.apply or dest in ctx.backed_up or _write_stat(dest) is None:
        return
    rel = dest.relative_to(ctx.canonical)
    root = ctx.backup_root
    target = root / rel
    _mkdirs(target.parent)
    existing = _write_stat(target)
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode):
            raise OSError(errno.EINVAL, "backup destination must be a regular file", str(target))
        # A run in the same second, or a link, put a file here. Keep it.
        root = Path(tempfile.mkdtemp(prefix=f"{root.name}-", dir=root.parent))
        target = root / rel
        _mkdirs(target.parent)
    if _is_sqlite(dest):
        src = sqlite3.connect(str(dest), timeout=1.0)
        try:
            out = sqlite3.connect(str(target))
            try:
                src.backup(out)
            finally:
                out.close()
        finally:
            src.close()
    else:
        shutil.copy2(dest, target)
    os.chmod(target, _private_mode(dest) or 0o600)
    ctx.backed_up.add(dest)
    if root not in ctx.archives:
        ctx.archives.append(root)


# --------------------------------------------------------------------------
# SQLite merge
# --------------------------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return word if n == 1 else word + "s"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection, schema: str = "main") -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        f"SELECT name, sql FROM {schema}.sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    for name, sql in rows:
        info = conn.execute(f"PRAGMA {schema}.table_info({_quote(name)})").fetchall()
        unique = any(
            r[2] for r in conn.execute(f"PRAGMA {schema}.index_list({_quote(name)})").fetchall()
        )
        out[name] = {
            "virtual": "VIRTUAL" in (sql or "").upper().split("(")[0],
            "without_rowid": "WITHOUT ROWID" in (sql or "").upper(),
            "cols": [(r[1], (r[2] or "").upper(), r[3], r[5]) for r in info],
            "unique": unique,
        }
    return out


def _alias_col(meta: dict[str, Any]) -> Optional[str]:
    """The rowid-alias column (``INTEGER PRIMARY KEY``), if the table has one."""
    pks = [c for c in meta["cols"] if c[3]]
    if len(pks) == 1 and pks[0][1] == "INTEGER" and not meta["without_rowid"]:
        return pks[0][0]
    return None


def _row_key(cols: list[str], row: tuple[Any, ...]) -> tuple[Any, ...]:
    """Dedupe key: ``(session, type, content_hash)`` when hashed, else the whole row."""
    if "content_hash" in cols:
        value = row[cols.index("content_hash")]
        if value is not None:
            parts = [row[cols.index(c)] for c in ("session_id", "entry_type") if c in cols]
            return ("hash", *parts, value)
    return ("row", hashlib.blake2b(repr(row).encode(), digest_size=16).digest())


def _schema_difference(
    theirs: dict[str, dict[str, Any]], ours: dict[str, dict[str, Any]]
) -> Optional[str]:
    if set(theirs) != set(ours):
        return "table set differs"
    for name, meta in theirs.items():
        # A column that was added later is at the end, so the order depends on the
        # history of the database. Every statement of a merge names its columns.
        if (
            sorted(meta["cols"]) != sorted(ours[name]["cols"])
            or meta["without_rowid"] != ours[name]["without_rowid"]
        ):
            return f"schema differs in table {name}"
    return None


def _files_differ(one: Path, other: Path) -> bool:
    with closing(sqlite3.connect(str(one))) as a, closing(sqlite3.connect(str(other))) as b:
        return _schema_difference(_tables(a), _tables(b)) is not None


def _mergeable(path: Path) -> bool:
    """False, or an error of SQLite, if a merge of *path* cannot work with any columns."""
    with closing(sqlite3.connect(str(path))) as conn:
        tables = _tables(conn)
        if any(meta["virtual"] for meta in tables.values()):
            return False
        if conn.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
            return False
        for name in tables:  # The check does not see a damaged text.
            for _row in conn.execute(f"SELECT * FROM {_quote(name)}"):
                pass
        return True


def _upgrade_ledger(path: Path) -> None:
    """Add what this version has and the ledger *path* lacks, as a start of the proxy does."""
    from tokenpak.proxy.monitor import Monitor

    with redirect_stdout(io.StringIO()):  # ``--json`` owns stdout.
        Monitor(str(path))


def _same_version(legacy: Path, target: Path, ctx: _Ctx) -> None:
    """Give two ledgers of different versions the schema of this version.

    A copy of *target* goes first: if the two still differ then, or if one is
    damaged, they are not merged and *target* stays as it is. *legacy* is a snapshot.
    """
    if not _files_differ(legacy, target):
        return
    trial = _snapshot(target, ctx)
    try:
        if not (_mergeable(legacy) and _mergeable(trial)):
            return
        _upgrade_ledger(legacy)
        _upgrade_ledger(trial)
    except sqlite3.Error:
        return  # Damaged, or no ledger of TokenPak. The comparison says what differs.
    if not _files_differ(legacy, trial):
        _upgrade_ledger(target)


def _merge_db(snapshot: Path, dest: sqlite3.Connection) -> tuple[Optional[str], int]:
    """Merge *snapshot* rows into the open *dest*. Returns ``(conflict, new_rows)``.

    Schema is compared before anything is written; a mismatch writes nothing.
    """
    src = sqlite3.connect(str(snapshot))
    try:
        theirs = _tables(src)
        ours = _tables(dest)
        if any(m["virtual"] for m in theirs.values()):
            return _VIRTUAL, 0
        if difference := _schema_difference(theirs, ours):
            return difference, 0
        dest.execute("ATTACH DATABASE ? AS _legacy", (str(snapshot),))
        try:
            dest.execute("BEGIN IMMEDIATE")
            total = 0
            try:
                for name, meta in theirs.items():
                    total += _merge_table(src, dest, name, meta)
                dest.execute("COMMIT")
            except BaseException:
                dest.execute("ROLLBACK")
                raise
        finally:
            dest.execute("DETACH DATABASE _legacy")
        return None, total
    finally:
        src.close()


def _merge_table(
    src: sqlite3.Connection, dest: sqlite3.Connection, name: str, meta: dict[str, Any]
) -> int:
    alias = _alias_col(meta)
    cols = [c[0] for c in meta["cols"] if c[0] != alias]
    if not cols:
        return 0
    quoted = ", ".join(_quote(c) for c in cols)
    before = dest.total_changes
    if alias is None and (any(c[3] for c in meta["cols"]) or meta["unique"]):
        # Natural primary key or unique constraint: the database dedupes.
        dest.execute(
            f"INSERT OR IGNORE INTO main.{_quote(name)} ({quoted}) "
            f"SELECT {quoted} FROM _legacy.{_quote(name)}"
        )
        return dest.total_changes - before
    # Autoincrement id (collides across homes) or no key at all: dedupe by
    # content hash where present, else by the whole row, and let ids be reassigned.
    seen: set[tuple[Any, ...]] = set()
    for row in dest.execute(f"SELECT {quoted} FROM {_quote(name)}"):
        seen.add(_row_key(cols, row))
    insert = (
        f"INSERT OR IGNORE INTO {_quote(name)} ({quoted}) VALUES ({', '.join('?' * len(cols))})"
    )
    cursor = src.execute(
        f"SELECT {quoted} FROM {_quote(name)}" + (f" ORDER BY {_quote(alias)}" if alias else "")
    )
    while True:
        batch = cursor.fetchmany(_BATCH)
        if not batch:
            break
        fresh = []
        for row in batch:
            key = _row_key(cols, row)
            if key not in seen:
                seen.add(key)
                fresh.append(row)
        if fresh:
            dest.executemany(insert, fresh)
    return dest.total_changes - before


def _merge_context(snapshot: Path, dest: sqlite3.Connection) -> tuple[Optional[str], int]:
    """Take the context store *snapshot* as a whole if it continues *dest*, as ``_merge_db``.

    The audit is the history of all tables, so they go together and in one transaction.
    If each store has entries of its own, *dest* stays as it is.
    """
    from tokenpak.context.store import _audit_hashes

    with closing(sqlite3.connect(str(snapshot))) as src:
        tables = _tables(src)
        if difference := _schema_difference(tables, _tables(dest)):
            return difference, 0
        if _digest(src) == _digest(dest):
            return None, 0
        # Stores of older versions do not have the tables of the signed handoffs.
        kept = [name for name in _CONTEXT_TABLES if name in tables]

        def rows(conn: sqlite3.Connection) -> int:
            return sum(
                conn.execute(f"SELECT COUNT(*) FROM main.{name}").fetchone()[0] for name in kept
            )

        # A store without content has at most refusals in its audit. It counts as empty.
        if not rows(src):
            return None, 0
        theirs = _audit_hashes(src)
        dest.execute("PRAGMA secure_delete=ON")  # Revoked bytes must not stay in the file.
        dest.execute("ATTACH DATABASE ? AS _legacy", (str(snapshot),))
        try:
            dest.execute("BEGIN IMMEDIATE")
            try:
                ours = _audit_hashes(dest)
                before = rows(dest)
                if theirs is None or ours is None:
                    which = "legacy" if theirs is None else "canonical"
                    return f"{_HISTORY} (the {which} audit chain is broken)", 0
                if not theirs or (before and not ours):
                    which = "canonical" if theirs else "legacy"
                    return f"{_HISTORY} (the {which} audit chain is empty)", 0
                if theirs == ours[: len(theirs)]:
                    mended = _mend_context(dest) if "ctx_scoped_grants" in kept else 0
                    dest.execute("COMMIT")
                    return None, mended
                if before and ours != theirs[: len(ours)]:
                    return f"{_HISTORY} (both have entries of their own)", 0
                for name in (*kept, "ctx_audit"):
                    cols = ", ".join(row[1] for row in dest.execute(f"PRAGMA table_info({name})"))
                    dest.execute(f"DELETE FROM main.{name}")
                    dest.execute(
                        f"INSERT INTO main.{name} ({cols}) SELECT {cols} FROM _legacy.{name}"
                    )
                after = rows(dest)
                dest.execute("COMMIT")
            finally:
                if dest.in_transaction:
                    dest.execute("ROLLBACK")
        finally:
            dest.execute("DETACH DATABASE _legacy")
        return None, max(0, len(theirs) - len(ours)) + max(0, after - before)


def _mend_context(dest: sqlite3.Connection) -> int:
    """Take what *dest* lacks of the signed handoffs in ``_legacy``. Returns the changed rows.

    *dest* knows the whole history of ``_legacy``. It never deletes a manifest or a grant, so
    one that is missing or not revoked comes from a migration before 1.42.0, which left these
    tables out. A row that both have only changes from valid to revoked.
    """
    cols = {
        name: ", ".join(row[1] for row in dest.execute(f"PRAGMA table_info({name})"))
        for name in _CONTEXT_TABLES
    }
    changed, now = 0, (time.time(),)
    # The bytes first, while it is still known which grants are missing. An object whose
    # grants *dest* knows can lack its bytes, because they were removed there at their end.
    changed += dest.execute(
        f"INSERT OR IGNORE INTO main.ctx_scoped_blobs ({cols['ctx_scoped_blobs']}) "
        f"SELECT {cols['ctx_scoped_blobs']} FROM _legacy.ctx_scoped_blobs WHERE sha256 IN ("
        "SELECT digest FROM _legacy.ctx_scoped_grants AS theirs WHERE expires_at > ? "
        f"AND NOT EXISTS (SELECT 1 FROM main.ctx_scoped_grants AS ours WHERE {_SAME_GRANT}))",
        now,
    ).rowcount
    for name in ("ctx_manifests", "ctx_scoped_grants"):
        changed += dest.execute(
            f"INSERT OR IGNORE INTO main.{name} ({cols[name]}) "
            f"SELECT {cols[name]} FROM _legacy.{name}"
        ).rowcount
    changed += dest.execute(
        "UPDATE main.ctx_manifests SET revoked_at = (SELECT theirs.revoked_at "
        "FROM _legacy.ctx_manifests AS theirs "
        "WHERE theirs.manifest_id = main.ctx_manifests.manifest_id) "
        "WHERE revoked_at IS NULL AND manifest_id IN ("
        "SELECT manifest_id FROM _legacy.ctx_manifests WHERE revoked_at IS NOT NULL)"
    ).rowcount
    changed += dest.execute(
        "UPDATE main.ctx_scoped_grants AS ours SET summary = '', revoked_at = ("
        f"SELECT theirs.revoked_at FROM _legacy.ctx_scoped_grants AS theirs WHERE {_SAME_GRANT}) "
        "WHERE revoked_at IS NULL AND EXISTS (SELECT 1 FROM _legacy.ctx_scoped_grants AS theirs "
        f"WHERE {_SAME_GRANT} AND theirs.revoked_at IS NOT NULL)"
    ).rowcount
    # A claim that only *dest* has ends with the grant it comes from, as in ``revoke_grant``.
    source = (
        "FROM main.ctx_scoped_grants AS source WHERE source.grant_id = ours.parent_grant_id "
        "AND source.parent_grant_id = '' AND source.digest = ours.digest "
        "AND source.writer = ours.writer AND source.revoked_at IS NOT NULL"
    )
    changed += dest.execute(
        "UPDATE main.ctx_scoped_grants AS ours SET summary = '', revoked_at = ("
        f"SELECT source.revoked_at {source}) "
        f"WHERE revoked_at IS NULL AND parent_grant_id <> '' AND EXISTS (SELECT 1 {source})"
    ).rowcount
    if changed:  # As a revocation does it: no bytes stay that no valid grant needs.
        dest.execute(
            "DELETE FROM main.ctx_scoped_blobs WHERE NOT EXISTS ("
            "SELECT 1 FROM main.ctx_scoped_grants AS g LEFT JOIN main.ctx_manifests AS m "
            "ON m.manifest_id = g.grant_id WHERE g.digest = main.ctx_scoped_blobs.sha256 "
            "AND g.parent_grant_id = '' AND g.revoked_at IS NULL AND m.revoked_at IS NULL "
            "AND g.expires_at > ?)",
            now,
        )
    return changed


#: The content of a context store, without its audit. Its later tables are for signed handoffs.
_CONTEXT_TABLES = ("ctx_objects", "ctx_manifests", "ctx_scoped_grants", "ctx_scoped_blobs")
_SAME_GRANT = (
    "ours.grant_id = theirs.grant_id AND ours.parent_grant_id = theirs.parent_grant_id "
    "AND ours.digest = theirs.digest"
)
_HISTORY = "two context stores cannot be mixed"
_VIRTUAL = "virtual tables cannot be merged"


def _digest(conn: sqlite3.Connection) -> dict[str, tuple[Any, ...]]:
    """Order-independent content digest of every real table (shadow tables included)."""
    out: dict[str, tuple[Any, ...]] = {}
    for name, meta in _tables(conn).items():
        if meta["virtual"]:
            continue  # its content lives in the shadow tables, which are real tables
        hashes = sorted(
            hashlib.blake2b(repr(row).encode(), digest_size=16).digest()
            for row in conn.execute(f"SELECT * FROM {_quote(name)}")
        )
        top = hashlib.blake2b(b"".join(hashes), digest_size=16).digest()
        out[name] = (tuple(c[0] for c in meta["cols"]), len(hashes), top)
    return out


def _digest_path(path: Path) -> dict[str, tuple[Any, ...]]:
    conn = sqlite3.connect(str(path))
    try:
        return _digest(conn)
    finally:
        conn.close()


def _write_db(snap: Path, tmp: Path) -> None:
    with closing(sqlite3.connect(str(snap))) as reader, closing(sqlite3.connect(str(tmp))) as out:
        reader.backup(out)


def _database_beside(snap: Path, dest: Path, rel: str, ctx: _Ctx, reason: str) -> Item:
    """Keep the canonical database and save the legacy one beside it.

    For a database that is not merged row by row, as for any other file that differs.
    """
    side = dest.with_name(dest.name + _LEGACY_SUFFIX)
    if taken := _side_taken(side):
        return Item(rel, CONFLICT, f"{reason}; canonical kept, {side.name} {taken}")
    detail = f"{reason}; canonical kept, legacy copy beside it as {side.name}"
    if side.exists() and _is_sqlite_content(side) and _digest_path(side) == _digest_path(snap):
        return Item(rel, CONFLICT, detail, side=side.name)
    if ctx.apply:
        _backup(side, ctx)
        with _staged(side) as tmp:
            _write_db(snap, tmp)
    return Item(rel, CONFLICT, detail, side=side.name)


def _is_sqlite_content(path: Path, *, strict: bool = False) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == _SQLITE_MAGIC
    except OSError:
        if strict:
            raise
        return False


def _sqlite_lock_error(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (5, 6)  # SQLITE_BUSY and SQLITE_LOCKED, including extended codes
    return str(error).split(":", 1)[0] in (
        "database is locked",
        "database table is locked",
        "database schema is locked",
    )


def _check_unlocked(path: Path) -> None:
    """Raise :class:`_Busy` when another connection holds a write lock on *path*."""
    try:
        conn = sqlite3.connect(str(path), timeout=0.3)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
    except sqlite3.OperationalError as error:
        if _sqlite_lock_error(error):
            raise _Busy(f"{path.name} is locked ({error})") from error
        raise


#: SQLite's lock bytes (``os_unix.c``, ``os_win.c``): PENDING, RESERVED and the
#: 510-byte SHARED range of the database file, and the WAL writer lock in its
#: ``-shm`` file.
_PENDING_BYTE = 0x40000000
_DB_LOCK_BYTES = 512
_SHM_WRITER_BYTE = 120


def _posix_lock_held(fd: int, start: int, length: int) -> bool:
    """Whether another process holds a write lock on bytes of *fd* (POSIX).

    Asks for a read lock and releases it at once. SQLite readers take read
    locks too, so only a write lock, which only a writer holds, refuses it.
    """
    import fcntl

    try:
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, length, start)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return True
        raise
    fcntl.lockf(fd, fcntl.LOCK_UN, length, start)
    return False


def _windows_lock_held(fd: int, start: int, length: int) -> bool:
    """Whether another handle holds a lock on bytes of *fd* (Windows).

    The lock asked for here is exclusive, so it is asked only of bytes that
    SQLite readers do not hold: PENDING (a reader holds it only for the moment
    it takes its shared lock, and retries), RESERVED and the WAL writer byte.
    """
    import msvcrt

    os.lseek(fd, start, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, length)
    except OSError as error:
        if error.errno == errno.EACCES:
            return True
        raise
    os.lseek(fd, start, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, length)
    return False


def _refuse_if_open_here(path: str) -> None:
    """Raise :class:`OSError` when this process already has *path* open.

    POSIX record locks belong to the process, and closing any descriptor of a
    file drops every lock the process holds on it, a SQLite connection's
    included. A file this process holds is therefore not opened to read its
    header or its locks. Windows locks belong to the handle, so this is POSIX
    only. A missing *path* raises :class:`FileNotFoundError`.
    """
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return
    info = os.stat(path)
    if (info.st_dev, info.st_ino) in _open_here():
        raise OSError(
            f"{path} is already open in this process, and reading it would release "
            "this process's SQLite locks on it"
        )


def _lock_held(path: str, held: Any, start: int, length: int) -> bool:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode) and held(fd, start, length)
    finally:
        os.close(fd)


def _check_no_writer(path: Path) -> None:
    """Raise :class:`_Busy` when another process holds a SQLite write lock on *path*.

    Unlike :func:`_check_unlocked`, this opens no SQLite connection, so it
    leaves the database, its ``-wal`` and its ``-shm`` exactly as they were: a
    connection that closes last checkpoints the WAL and deletes both files. It
    reads the locks a writer holds instead: RESERVED, PENDING or EXCLUSIVE on
    the database file, or the WAL writer lock in the ``-shm`` file. The dry run
    and ``doctor`` use it; ``--apply`` keeps :func:`_check_unlocked`.

    POSIX record locks belong to the process, and closing any descriptor of a
    file drops them, so a database or ``-shm`` that this process already has
    open is reported as unverifiable (:func:`_refuse_if_open_here`) rather
    than opened.
    """
    try:
        import fcntl  # noqa: F401
    except ImportError:
        try:
            import msvcrt  # noqa: F401
        except ImportError:
            raise OSError(
                "this platform cannot check for a SQLite write lock without opening the database"
            ) from None
        held, db_bytes = _windows_lock_held, (_PENDING_BYTE, 2)
    else:
        held, db_bytes = _posix_lock_held, (_PENDING_BYTE, _DB_LOCK_BYTES)
    _refuse_if_open_here(str(path))
    if _lock_held(str(path), held, *db_bytes):
        raise _Busy(f"{path.name} is locked")
    shms = dict.fromkeys((f"{path}-shm", f"{os.path.realpath(path)}-shm"))
    for shm in shms:
        try:
            _refuse_if_open_here(shm)
            locked = _lock_held(shm, held, _SHM_WRITER_BYTE, 1)
        except FileNotFoundError:
            # No -shm means no connection is using the WAL.
            continue
        if locked:
            raise _Busy(f"{path.name} is locked")


def _process_sqlite(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Item:
    try:
        snap = _snapshot(src, ctx)
    except sqlite3.DatabaseError as error:
        return Item(rel, CONFLICT, f"legacy database is unreadable ({error})")
    if not dest.exists():
        if ctx.apply:
            _mkdirs(dest.parent)
            with _staged(dest) as tmp:
                _write_db(snap, tmp)
                os.chmod(tmp, _private_mode(src))
        count = _count_rows(snap)
        return Item(rel, COPY, f"{count} {_plural(count, 'row')}", count)
    if not _is_sqlite(dest):
        return Item(rel, CONFLICT, "canonical file is not a SQLite database")
    if ctx.apply:
        _check_unlocked(dest)
        _backup(dest, ctx)
    target = dest if ctx.apply else _snapshot(dest, ctx)
    try:
        if dest.name == _LEDGER:
            _same_version(snap, target, ctx)
    except sqlite3.OperationalError as error:
        if ctx.apply and _sqlite_lock_error(error):
            raise _Busy(f"{dest.name} is locked ({error})") from error
        raise
    conn = sqlite3.connect(str(target), timeout=1.0, isolation_level=None)
    try:
        try:
            merge = _merge_context if dest.name == _CONTEXT else _merge_db
            reason, added = merge(snap, conn)
            if reason == _VIRTUAL:
                same = _digest(conn) == _digest_path(snap)
            else:
                same = False
        except sqlite3.OperationalError as error:
            if ctx.apply and _sqlite_lock_error(error):
                raise _Busy(f"{dest.name} is locked ({error})") from error
            raise
    finally:
        conn.close()
    if same:
        return Item(rel, SKIP_IDENTICAL, "same content")
    if reason and reason.startswith((_VIRTUAL, _HISTORY)):
        return _database_beside(snap, dest, rel, ctx, reason)
    if reason:
        return Item(rel, CONFLICT, f"{reason}; nothing copied")
    if added == 0:
        return Item(rel, SKIP_IDENTICAL, "0 new rows")
    return Item(rel, MERGE, f"{added} new {_plural(added, 'row')}", added)


def _count_rows(snap: Path) -> int:
    conn = sqlite3.connect(str(snap))
    try:
        return sum(
            conn.execute(f"SELECT COUNT(*) FROM {_quote(n)}").fetchone()[0] for n in _tables(conn)
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Per-entry rules
# --------------------------------------------------------------------------


def _json_equal(a: Path, b: Path) -> bool:
    try:
        return json.loads(a.read_text(encoding="utf-8")) == json.loads(
            b.read_text(encoding="utf-8")
        )
    except (OSError, ValueError, RecursionError):
        return False


def _copy_file(src: Path, dest: Path, ctx: _Ctx, *, force_private: bool = False) -> None:
    if not ctx.apply:
        return
    _mkdirs(dest.parent)
    with _staged(dest) as tmp:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o600 if force_private else _private_mode(src))


_SPECIAL = "is a FIFO, socket or device; nothing copied"
_LINKED = "is a link, kept as it is; nothing copied"


def _side_taken(side: Path) -> str:
    """Why the place of a ``.legacy`` copy belongs to something else, or ``""``.

    A dangling link is left to :func:`_backup`, which refuses it.
    """
    if _is_special(side):
        return _SPECIAL
    return _LINKED if side.is_symlink() and side.exists() else ""


_BROKEN_LINK = "canonical entry is a broken symbolic link"
_WINDOWS_LOOP = 1921  # ERROR_CANT_RESOLVE_FILENAME
_DANGLING_ENTRY = "canonical entry is a dangling junction or link; nothing copied"


def _is_dangling(path: Path) -> bool:
    """Detect an existing directory entry whose target is missing or a link loop."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return os.path.lexists(path)
    except OSError as error:
        # Let the normal migration path handle errors other than a missing target.
        return error.errno == errno.ELOOP or getattr(error, "winerror", None) == _WINDOWS_LOOP
    return False


def _is_junction(path: Path) -> bool:
    """An NTFS junction or mounted folder, which Python does not report as a link."""
    try:
        tag = getattr(path.lstat(), "st_reparse_tag", 0)
    except OSError:
        return False
    return bool(tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None))


def _process_file(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Item:
    from tokenpak import _paths

    name = src.name
    if name.endswith(".log"):
        return Item(rel, SKIP_LOG, "logs are not carried over")
    for path, which in ((src, "legacy"), (dest, "canonical")):
        if _is_special(path):
            return Item(rel, CONFLICT, f"{which} entry {_SPECIAL}")
    if _is_dangling(src):
        return Item(rel, CONFLICT, "legacy entry is a dangling junction or link")
    if _is_dangling(dest):
        if not dest.is_symlink():
            return Item(rel, CONFLICT, _DANGLING_ENTRY)
        # A broken link is still the user's entry. Writing to its path would
        # replace it with a regular file and detach whatever it is meant to name.
        if _is_sqlite(src):
            return Item(rel, CONFLICT, f"{_BROKEN_LINK}; nothing copied")
        return _keep_beside(src, dest, rel, ctx, kept=f"{_BROKEN_LINK}, kept as it is")
    if _is_sqlite(src):
        return _process_sqlite(src, dest, rel, ctx)
    is_license = rel == _LICENSE
    if not dest.exists():
        _copy_file(src, dest, ctx, force_private=is_license)
        return Item(rel, COPY, "")
    if dest.is_dir():
        return Item(rel, CONFLICT, "canonical entry is a directory; nothing copied")
    if filecmp.cmp(src, dest, shallow=False) or (name.endswith(".json") and _json_equal(src, dest)):
        return Item(rel, SKIP_IDENTICAL, "")
    if is_license:
        return Item(rel, SKIP_CANONICAL, "canonical license kept")
    if name.endswith(".jsonl"):
        return _merge_lines(src, dest, rel, ctx)
    if rel == _paths.CONFIG_CANONICAL:
        merged = _merge_config(src, dest, rel, ctx)
        if merged is not None:
            return merged
    return _keep_beside(src, dest, rel, ctx)


def _keep_beside(
    src: Path, dest: Path, rel: str, ctx: _Ctx, *, kept: str = "canonical kept"
) -> Item:
    """Leave the canonical entry exactly as it is and save the legacy file beside it.

    The item stays unresolved: the user decides what, if anything, to carry over.
    """
    side = dest.with_name(dest.name + _LEGACY_SUFFIX)
    if taken := _side_taken(side):
        return Item(rel, CONFLICT, f"{kept}; {side.name} {taken}")
    detail = f"{kept}; legacy copy beside it as {side.name}"
    if side.exists() and filecmp.cmp(src, side, shallow=False):
        return Item(rel, CONFLICT, detail, side=side.name)
    if ctx.apply:
        _backup(side, ctx)
        _copy_file(src, side, ctx)
    return Item(rel, CONFLICT, detail, side=side.name)


def _jsonl_record_key(line: str) -> str:
    # Keep whitespace-only lines distinct from empty lines and from one another.
    return line.rstrip(" \t") or line


def _merge_lines(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Item:
    """Append legacy lines the canonical file lacks (append-only record files)."""
    # read_text normalizes CRLF and CR to LF. Other Unicode separators can be
    # part of the record itself. Ignore a file-leading BOM and compare without
    # trailing JSON whitespace, retaining the original text for new records.
    canonical = dest.read_text(encoding="utf-8-sig", errors="replace").split("\n")
    legacy = src.read_text(encoding="utf-8-sig", errors="replace").split("\n")
    have = {_jsonl_record_key(line) for line in canonical}
    new = [line for line in legacy if line and _jsonl_record_key(line) not in have]
    if not new:
        return Item(rel, SKIP_IDENTICAL, "0 new lines")
    if ctx.apply:
        _backup(dest, ctx)
        existing = dest.read_bytes()
        # Match the YAML migration convention for mixed or missing line endings.
        ending = re.search(rb"\r\n|\r|\n", existing)
        newline = ending.group() if ending else b"\n"
        with open(dest, "ab") as handle:
            if existing not in (b"", BOM_UTF8) and not existing.endswith((b"\r", b"\n")):
                handle.write(newline)
            handle.write(newline.join(line.encode("utf-8") for line in new) + newline)
    return Item(rel, MERGE, f"{len(new)} new {_plural(len(new), 'line')}", len(new))


# --------------------------------------------------------------------------
# config.yaml: settings merge
# --------------------------------------------------------------------------


#: YAML aliases let a small file describe an endless or exponential amount of
#: settings. Work on one document, or on one pair of them, stops at these limits.
_YAML_WORK = 100_000
_YAML_DEPTH = 64


class _YamlLimit(Exception):
    def __init__(self) -> None:
        super().__init__("too many or too deeply nested YAML settings to compare")


class _YamlWork:
    """Counts the entries visited and refuses to go on past the limit."""

    def __init__(self) -> None:
        self.left = _YAML_WORK

    def charge(self, entries: int) -> None:
        self.left -= entries
        if self.left < 0:
            raise _YamlLimit()


def _parse_mapping(text: str) -> Optional[dict[Any, Any]]:
    """The settings in one YAML document, or ``None`` when *text* is not exactly that.

    An empty, comment-only or null document holds no settings. Anything else
    that is not a single mapping (a list, a scalar, several documents, invalid
    YAML), or has distinct key types that Python dictionaries conflate, is
    ``None``. Raises :class:`_YamlLimit` for a document past the limits.
    """
    try:
        import yaml
    except ImportError:
        return None

    composed, merged = _YamlWork(), _YamlWork()

    class _SettingsLoader(yaml.SafeLoader):
        depth = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            composed.charge(1)
            if self.depth >= _YAML_DEPTH:
                raise _YamlLimit()
            self.depth += 1
            try:
                return super().compose_node(parent, index)
            finally:
                self.depth -= 1

        def flatten_mapping(self, node: Any) -> None:
            # Runs for each source of a merge key, before its entries are copied.
            super().flatten_mapping(node)
            merged.charge(len(node.value))

        def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
            mapping = super().construct_mapping(node, deep=deep)
            key_types: dict[Any, type] = {}
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if key in key_types and key_types[key] is not type(key):
                    # SafeLoader would silently discard one of e.g. true / 1.
                    # Leave such a document intact for the user to resolve.
                    raise ValueError("distinct YAML key types collide")
                key_types[key] = type(key)
            return mapping

    try:
        loader = _SettingsLoader(text)
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except RecursionError as error:
        raise _YamlLimit() from error
    except (ValueError, yaml.YAMLError, AttributeError, LookupError, TypeError):
        return None  # The last three come from a value that does not fit its tag.
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


def _load_mapping(path: Path) -> Optional[dict[Any, Any]]:
    """:func:`_parse_mapping` of a file, or ``None`` when it cannot be read."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return _parse_mapping(text)


def _same(a: Any, b: Any, work: Optional[_YamlWork] = None) -> bool:
    """Equal values of the same types: ``1`` is not ``True`` or ``1.0`` here.

    A setting is carried over only when its own value arrives, not one that
    merely compares equal. Mappings and lists YAML anchors share are compared
    once per pair. Aliases can nest without end in a flat text, so no recursion.
    """
    work = _YamlWork() if work is None else work
    seen: set[tuple[int, int]] = set()
    pending = [(a, b)]
    while pending:
        a, b = pending.pop()
        if type(a) is not type(b):
            return False
        if not isinstance(a, (dict, list, tuple)):
            work.charge(1 + _size(a) + _size(b))
            if a != b:
                return False
            continue
        work.charge(1 + len(a) + len(b))
        if (id(a), id(b)) in seen:
            continue
        seen.add((id(a), id(b)))
        if len(a) != len(b):
            return False
        if isinstance(a, (list, tuple)):  # ``!!omap`` and ``!!pairs`` give tuples.
            pending += zip(a, b)
        elif {(type(k), k) for k in a} != {(type(k), k) for k in b}:
            return False
        else:
            pending += [(value, b[key]) for key, value in a.items()]
    return True


def _size(value: Any) -> int:
    """Work that one scalar or set adds: aliases can repeat a long text many times."""
    if isinstance(value, (str, bytes)):
        return len(value) // 64
    return len(value) if isinstance(value, (set, frozenset)) else 0


def _compare_settings(
    canonical: dict[Any, Any],
    legacy: dict[Any, Any],
    prefix: str = "",
    ancestors: Optional[set[tuple[int, int]]] = None,
    work: Optional[_YamlWork] = None,
) -> tuple[list[str], list[str]]:
    """Dotted names of settings only in *legacy*, and of those set differently.

    Stop cycles on the current path, while still visiting shared nodes reached
    through another key so that each affected setting path is reported.
    """
    pair = (id(canonical), id(legacy))
    ancestors = set() if ancestors is None else ancestors
    if pair in ancestors:
        return [], []
    if len(ancestors) >= _YAML_DEPTH:
        raise _YamlLimit()
    work = _YamlWork() if work is None else work
    work.charge(1 + len(canonical) + len(legacy))
    ancestors = ancestors | {pair}
    keys = {(type(k), k) for k in canonical}
    missing: list[str] = []
    differ: list[str] = []
    for key, value in legacy.items():
        name = f"{prefix}{key}"
        work.charge(_size(name))
        if (type(key), key) not in keys:
            missing.append(name)
        elif isinstance(canonical[key], dict) and isinstance(value, dict):
            more, other = _compare_settings(canonical[key], value, name + ".", ancestors, work)
            missing += more
            differ += other
        elif not _same(canonical[key], value, work):
            differ.append(name)
    return missing, differ


def _with_missing(
    canonical: dict[Any, Any],
    legacy: dict[Any, Any],
    ancestors: Optional[dict[tuple[int, int], dict[Any, Any]]] = None,
    work: Optional[_YamlWork] = None,
) -> dict[Any, Any]:
    """*canonical* plus the settings only *legacy* has, canonical values winning.

    Builds new mappings along every path it extends and changes neither
    argument, so a mapping YAML anchors share between two keys is never written
    through one key into the other. Cycles reuse the mapping already being
    built on this path. Raises ``ValueError`` when differently typed keys
    cannot coexist in the dictionary that the config loader would read.
    """
    pair = (id(canonical), id(legacy))
    ancestors = {} if ancestors is None else ancestors
    if pair in ancestors:
        return ancestors[pair]
    if len(ancestors) >= _YAML_DEPTH:
        raise _YamlLimit()
    work = _YamlWork() if work is None else work
    work.charge(1 + len(canonical) + len(legacy))
    out = dict(canonical)
    ancestors = {**ancestors, pair: out}
    keys = {(type(k), k) for k in canonical}
    for key, value in legacy.items():
        if (type(key), key) not in keys:
            if key in canonical:
                raise ValueError("distinct YAML key types collide")
            out[key] = value
        elif isinstance(canonical[key], dict) and isinstance(value, dict):
            out[key] = _with_missing(canonical[key], value, ancestors, work)
    return out


def _uses_references(text: str) -> bool:
    """True when *text* has YAML anchors, aliases, merge keys or tags (or cannot be scanned).

    A rewrite cannot keep these: PyYAML renames anchors, re-shares only what is
    shared after the merge and expands merge keys. Such a file is only appended to.
    """
    import yaml

    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            if isinstance(token, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken)):
                return True
            if isinstance(token, yaml.ScalarToken) and token.value == "<<":
                return True
    except yaml.YAMLError:
        return True
    return False


def _merged_text(
    text: str, canonical: dict[Any, Any], legacy: dict[Any, Any], missing: list[str]
) -> tuple[Optional[str], bool]:
    """New text for the canonical ``config.yaml``, and whether it is a full rewrite.

    The result must parse to exactly the canonical settings plus the missing
    legacy ones. Appending whole missing sections keeps the file's comments and
    layout, so it is tried first; a plain rewrite follows, unless the file uses
    anchors, aliases or merge keys. Whichever is tried is parsed back and
    compared before it is used. ``(None, False)`` when neither holds every
    setting: the caller keeps the canonical file as it is.
    """
    import yaml

    work = _YamlWork()

    class _SettingsDumper(yaml.SafeDumper):
        def represent_data(self, data: Any) -> Any:
            # Shared mappings and lists become aliases; shared texts are written out.
            work.charge(1 + _size(data))
            return super().represent_data(data)

    def dump(data: dict[Any, Any]) -> str:
        return str(yaml.dump(data, Dumper=_SettingsDumper, sort_keys=False, line_break=newline))

    try:
        expected = _with_missing(canonical, legacy)
    except ValueError:
        return None, False
    top = [k for k in legacy if k not in canonical]
    # Preserve existing bytes on append; new lines follow the first line ending.
    ending = re.search(r"\r\n|\r|\n", text)
    newline = ending.group() if ending else "\n"
    tries: list[tuple[str, bool]] = []
    try:
        if len(top) == len(missing):
            head = text if not text or text.endswith(("\r", "\n")) else text + newline
            chunk = dump({k: legacy[k] for k in top})
            tries.append((head + chunk, False))
        if not _uses_references(text):
            tries.append((dump(expected), True))
    except yaml.YAMLError:
        pass  # a value safe_dump cannot write: nothing written is tried
    for candidate, rewrite in tries:
        merged = _parse_mapping(candidate)
        if merged is not None and _same(merged, expected):
            return candidate, rewrite
    return None, False


def shadowed_settings(legacy: Path, canonical: Path) -> list[str]:
    """Settings in the legacy ``config.yaml`` that the canonical one lacks.

    Only the canonical file is read once both exist, so these are ignored.
    Empty when either file is missing or does not parse. Raises :class:`_YamlLimit`
    when the two files are past the limits of a comparison.
    """
    from tokenpak import _paths

    name = _paths.CONFIG_CANONICAL
    old = _load_mapping(legacy / name) if (legacy / name).is_file() else None
    new = _load_mapping(canonical / name) if (canonical / name).is_file() else None
    if old is None or new is None:
        return []
    try:
        return _compare_settings(new, old)[0]
    except RecursionError as error:
        raise _YamlLimit() from error


def _preview(names: list[str], limit: int = 3) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _is_link(path: Path) -> bool:
    """A symbolic link, or a file with more than one hard link."""
    try:
        return path.is_symlink() or path.stat().st_nlink > 1
    except OSError:
        return True


def _merge_config(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Optional[Item]:
    """Add settings only the legacy ``config.yaml`` has; canonical values always win.

    Returns ``None`` when either file does not parse, or when nothing is missing
    but values differ, so the caller keeps the legacy copy beside the canonical one.
    A canonical file that is a link, or whose settings no write would keep exactly,
    is kept as it is with the legacy copy beside it, and the item stays unresolved.
    So are two files past the limits of a comparison.
    """
    try:
        return _merge_settings(src, dest, rel, ctx)
    except (_YamlLimit, RecursionError):  # Only raised before the first write.
        return _keep_beside(src, dest, rel, ctx, kept=f"{_YamlLimit()}; canonical kept")


def _merge_settings(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Optional[Item]:
    old = _load_mapping(src)
    try:
        text = dest.read_bytes().decode("utf-8")
    except (OSError, ValueError):
        return None
    new = _parse_mapping(text)
    if old is None or new is None:
        return None
    missing, differ = _compare_settings(new, old)
    if not missing:
        return None if differ else Item(rel, SKIP_IDENTICAL, "same settings")
    count = f"{len(missing)} {_plural(len(missing), 'setting')}"
    if _is_link(dest):
        # Replacing the file would turn the link into a regular file and detach
        # the config it points at; writing through it would change that config.
        return _keep_beside(
            src, dest, rel, ctx, kept=f"{count} not added: canonical is a link, kept as it is"
        )
    side = dest.with_name(dest.name + _LEGACY_SUFFIX)
    if differ and _side_taken(side):
        return _keep_beside(src, dest, rel, ctx)
    merged, rewrite = _merged_text(text, new, old, missing)
    if merged is None:
        return _keep_beside(
            src,
            dest,
            rel,
            ctx,
            kept=(
                f"{count} not added ({_preview(missing)}): this file's anchors, aliases "
                "or form cannot take them without changing other settings; canonical kept"
            ),
        )
    detail = f"{count} added: {_preview(missing)}"
    if rewrite:
        detail += " (file rewritten as plain YAML; comments are not kept)"
    side_name = ""
    if differ:
        side_name = side.name
        detail += f"; canonical kept for {_preview(differ)}, legacy copy beside it as {side.name}"
        if ctx.apply and not (side.exists() and filecmp.cmp(src, side, shallow=False)):
            _backup(side, ctx)
            _copy_file(src, side, ctx)
    if ctx.apply:
        _backup(dest, ctx)
        with _staged(dest) as tmp:
            tmp.write_bytes(merged.encode("utf-8"))
            os.chmod(tmp, _private_mode(dest))
    return Item(rel, MERGE, detail, len(missing), side=side_name, unresolved=bool(differ))


def _process_link(src: Path, dest: Path, rel: str, ctx: _Ctx) -> Item:
    """Recreate a symbolic link in the canonical home. Never follows or copies through it.

    A relative target that stays inside the legacy home is recreated exactly as
    written, so it points at the migrated sibling. One that leaves the legacy
    home is resolved against the directory the link sits in and recreated as an
    absolute link, so it keeps pointing at the same file.
    """
    target = os.readlink(src)
    note = ""
    if not os.path.isabs(target):
        resolved = os.path.normpath(os.path.join(os.path.dirname(src), target))
        legacy_root = os.path.normpath(str(ctx.legacy))
        if resolved == legacy_root or resolved.startswith(legacy_root + os.sep):
            note = " (relative, stays inside the home)"  # keep the link as written
        else:
            target = resolved
            note = " (relative target made absolute)"
    if os.path.lexists(dest):
        if dest.is_symlink() and os.readlink(dest) == target:
            return Item(rel, SKIP_IDENTICAL, f"same link -> {target}")
        return Item(rel, CONFLICT, "canonical already has a different entry here; link not created")
    if ctx.apply:
        _mkdirs(dest.parent)
        os.symlink(target, dest)
    return Item(rel, LINK, f"-> {target}{note}")


def _process(src: Path, dest: Path, rel: str, ctx: _Ctx) -> None:
    try:
        _process_entry(src, dest, rel, ctx)
    except (OSError, sqlite3.Error) as error:
        if not ctx.apply:
            raise
        ctx.items.append(Item(rel, CONFLICT, f"migration stopped: {error}"))
        raise _ApplyStopped from error


def _process_entry(src: Path, dest: Path, rel: str, ctx: _Ctx) -> None:
    from tokenpak import _paths

    name = src.name
    if _paths.is_runtime_entry(name):
        ctx.items.append(Item(rel, SKIP_RUNTIME, "live process state is not carried over"))
        return
    if src.is_symlink():
        ctx.items.append(_process_link(src, dest, rel, ctx))
        return
    if _is_junction(src):
        detail = "legacy entry is a dangling junction or link"
        if not _is_dangling(src):
            detail = f"legacy entry is a junction -> {os.readlink(src)}; not followed"
        ctx.items.append(Item(rel, CONFLICT, detail))
        return
    if src.is_dir():
        if _is_dangling(dest):
            detail = f"{_BROKEN_LINK}; nothing copied" if dest.is_symlink() else _DANGLING_ENTRY
            ctx.items.append(Item(rel, CONFLICT, detail))
            return
        if dest.exists() and not dest.is_dir():
            ctx.items.append(Item(rel, CONFLICT, "canonical entry is a file; nothing copied"))
            return
        for child in sorted(src.iterdir(), key=lambda p: p.name):
            _process(child, dest / child.name, f"{rel}/{child.name}", ctx)
        return
    if name.endswith(_LEGACY_SUFFIX):
        return
    ctx.items.append(_process_file(src, dest, rel, ctx))


# --------------------------------------------------------------------------
# Busy gate
# --------------------------------------------------------------------------


def _open_by_others(roots: list[Path]) -> list[str]:
    """Names of database files under *roots* that another process holds open."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    mine = os.getpid()
    prefixes = tuple(str(r.resolve()) + os.sep for r in roots if r.exists())
    held: set[str] = set()
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == mine:
            continue
        try:
            for fd in (entry / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith(prefixes) and target.endswith(_SQLITE_SUFFIXES):
                    held.add(target)
        except OSError:
            continue
    return sorted(held)


def _written_ports(text: str) -> list[int]:
    """Values of ``port`` and ``proxy.port`` in *text*, without building its settings."""
    from tokenpak.core.runtime._proxy_port import SavedPortError, checked_port

    try:
        import yaml
    except ImportError:
        return []
    ports: list[int] = []
    open_maps: list[Optional[list[Any]]] = []  # [key, whether a key is next]; None: a list
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.CollectionEndEvent):
                open_maps.pop()
                continue
            if not isinstance(event, yaml.NodeEvent):
                continue
            value = event.value if isinstance(event, yaml.ScalarEvent) else None
            top = open_maps[-1] if open_maps else None
            if top is not None and top[1]:
                top[:] = [value, False]
            elif top is not None:
                names = [m and m[0] for m in open_maps] if len(open_maps) < 3 else []
                if value is not None and names in (["port"], ["proxy", "port"]):
                    with suppress(SavedPortError):
                        ports.append(checked_port(value, "port"))
                top[1] = True
            if isinstance(event, yaml.MappingStartEvent):
                open_maps.append([None, True])
            elif isinstance(event, yaml.SequenceStartEvent):
                open_maps.append(None)
    except (ValueError, yaml.YAMLError):
        pass  # What was found before the damage is still worth asking.
    return ports


def _ports_to_ask() -> Optional[list[int]]:
    """Where the proxy may listen when the saved port cannot be looked up safely.

    The lookup reads each settings file that may hold the port. A special file
    would block it for good, and a file past the YAML limits can keep it busy
    without end. Then every port the other files name is asked, and the default.
    ``None`` when the normal lookup is safe.
    """
    from tokenpak import _paths
    from tokenpak.core import config_loader
    from tokenpak.core.runtime._proxy_port import DEFAULT_PORT

    if os.environ.get("TOKENPAK_PORT", "").strip():
        return None  # Decides alone; no file is read.
    override = _paths._config_override()
    names = (_paths.CONFIG_CANONICAL, *_paths.CONFIG_COMPAT)
    files = [override] if override else [b / n for b in _paths.read_candidates() for n in names]
    safe = not any(_is_special(path) for path in files)
    texts = []
    for path in files:
        if path.is_file():
            with suppress(OSError, ValueError):  # The lookup handles the same error.
                texts.append(config_loader._decoded(config_loader._content(path)))
    if safe:
        try:
            for text in texts:
                _parse_mapping(text)
            return None
        except _YamlLimit:
            pass
    ports = [port for text in texts for port in _written_ports(text)]
    return list(dict.fromkeys([*ports, DEFAULT_PORT]))


def _proxy_reason(*, wait: bool) -> Optional[str]:
    """Why the proxy is in use, or ``None``."""
    from tokenpak.cli.commands import update_apply
    from tokenpak.licensing.daemon_probe import sock_info_path

    if _is_special(sock_info_path()):
        raise OSError(errno.EINVAL, "is a FIFO, socket or device", str(sock_info_path()))
    ports = _ports_to_ask()
    if ports is None:
        return update_apply.idle_gate()[0] if wait else update_apply.busy_reason()

    def observe() -> dict[str, Any]:
        first, *others = [update_apply.sample(port) for port in ports]
        return {**first, "also": others}

    if wait:
        return update_apply.idle_gate(observe=observe)[0]
    return update_apply._sample_busy(observe())


def busy_reasons(
    legacy: Path, canonical: Path, *, wait: bool = True, read_only: bool = False
) -> list[str]:
    """Why a migration must not write right now. Empty means clear.

    With ``read_only``, database locks are read without opening a SQLite
    connection (:func:`_check_no_writer`), so the check changes no file.
    """
    reasons: list[str] = []
    errors: list[str] = []
    try:
        reason = _proxy_reason(wait=wait)
        if reason:
            reasons.append(f"the proxy is in use ({reason})")
    except OSError as error:
        errors.append(f"proxy activity probe: {error}")
    try:
        for held in _open_by_others([legacy, canonical]):
            reasons.append(f"a running process has {held} open (a companion session is active)")
    except OSError as error:
        errors.append(f"open database probe: {error}")
    check = _check_no_writer if read_only else _check_unlocked
    guard = _refuse_if_open_here if read_only else None
    for locked in _locked_targets(canonical, errors, check=check, guard=guard):
        reasons.append(f"{locked} is locked by another connection")
    if errors and not reasons:
        raise _IdleProbeError("; ".join(errors))
    return reasons


def _preview_idle_check(legacy: Path, canonical: Path) -> tuple[list[str], Optional[str]]:
    """Report activity or an unverifiable idle check without waiting or writing.

    Activity wins over a probe failure: the failure is reported only when no
    activity was found.
    """
    try:
        return busy_reasons(legacy, canonical, wait=False, read_only=True), None
    except _IdleProbeError as error:
        return [], str(error)
    except Exception as error:
        return [], f"{legacy} -> {canonical}: {error}"


def _locked_targets(
    canonical: Path, errors: list[str], *, check: Any = None, guard: Any = None
) -> Iterator[str]:
    """Existing canonical state databases that cannot take a write lock now.

    *check* raises :class:`_Busy` for a locked database (default :func:`_check_unlocked`).
    *guard*, when given, runs on each candidate file before its header is read
    and raises :class:`OSError` when the file must not be opened.
    """
    from tokenpak import _paths

    check = check or _check_unlocked

    def visit(path: Path, *, top: bool = False) -> Iterator[str]:
        try:
            mode = path.stat().st_mode
            if stat.S_ISDIR(mode) and (top or not path.is_symlink()):
                for child in sorted(path.iterdir()):
                    yield from visit(child)
            elif stat.S_ISREG(mode) and path.name.endswith(_SQLITE_SUFFIXES):
                if guard is not None:
                    guard(str(path))
                if _is_sqlite_content(path, strict=True):
                    check(path)
        except _Busy:
            yield str(path.relative_to(canonical))
        except (FileNotFoundError, NotADirectoryError):
            # A missing entry or dangling link cannot hold an open database.
            pass
        except (OSError, sqlite3.Error) as error:
            errors.append(f"{path}: {error}")

    for name in sorted(_paths.product_state_names()):
        yield from visit(canonical / name, top=True)


# --------------------------------------------------------------------------
# Plan / run
# --------------------------------------------------------------------------


def _is_sidecar(name: str, state: frozenset[str]) -> bool:
    """A ``-wal``/``-shm``/``-journal`` file that belongs to a state database."""
    for suffix in ("-wal", "-shm", "-journal"):
        if name.endswith(suffix) and name[: -len(suffix)] in state:
            return True
    return False


def build(legacy: Path, canonical: Path, *, apply: bool) -> tuple[list[Item], Optional[Path]]:
    """Compute (and with ``apply``, execute) the migration.

    Returns the plan and the backup directory used (``None`` if nothing needed one).
    """
    if apply:
        with _apply_lock(canonical):
            return _build(legacy, canonical, apply=True)
    return _build(legacy, canonical, apply=False)


def _build(legacy: Path, canonical: Path, *, apply: bool) -> tuple[list[Item], Optional[Path]]:
    from tokenpak import _paths

    state = _paths.product_state_names()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    with tempfile.TemporaryDirectory(prefix="tokenpak-home-migrate-") as scratch:
        ctx = _Ctx(legacy, canonical, apply, Path(scratch), stamp)
        for entry in sorted(legacy.iterdir(), key=lambda p: p.name):
            if entry.name in state:
                try:
                    _process(entry, canonical / entry.name, entry.name, ctx)
                except _ApplyStopped:
                    break
            elif entry.name.endswith(_LEGACY_SUFFIX) or _is_sidecar(entry.name, state):
                continue
            else:
                ctx.items.append(Item(entry.name, KEEP_LEGACY, "not TokenPak state; left in place"))
        built = ctx.backup_root if ctx.archives else None
        if len(ctx.archives) > 1:
            built = canonical / "backups"
        return ctx.items, built


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _escape_surrogate(match: re.Match[str]) -> str:
    code = ord(match.group())
    if 0xDC80 <= code <= 0xDCFF:  # an undecodable filename byte (surrogateescape)
        return f"\\x{code - 0xDC00:02x}"
    return f"\\u{code:04x}"


def _shown(text: object) -> str:
    """*text* for display: undecodable filename bytes are written as ``\\xNN``.

    Python decodes a filename byte that is not UTF-8 to a lone surrogate, which a
    strict UTF-8 stream cannot encode and JSON readers may reject. Valid Unicode
    is returned unchanged. Only output uses this; file operations keep the path.
    """
    return _SURROGATE.sub(_escape_surrogate, str(text))


def _shown_tree(value: Any) -> Any:
    """A JSON-ready copy of *value* with every string passed through :func:`_shown`."""
    if isinstance(value, str):
        return _shown(value)
    if isinstance(value, dict):
        return {_shown_tree(k): _shown_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shown_tree(v) for v in value]
    return value


def _emit(text: object = "", *, file: Any = None) -> None:
    """Print one line of ``home migrate`` output safely (see :func:`_shown`)."""
    print(_shown(text), file=file)


def _collapse(items: list[Item]) -> Iterator[tuple[str, str, str]]:
    """Yield ``(action, path, detail)`` lines; quiet repeats collapse per directory."""
    quiet = {COPY, SKIP_IDENTICAL, SKIP_LOG, SKIP_RUNTIME}
    groups: dict[tuple[str, str], list[Item]] = {}
    order: list[Any] = []
    for item in items:
        parent = item.path.rsplit("/", 1)[0] if "/" in item.path else ""
        if item.action in quiet and parent:
            key = (parent, item.action)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(item)
        else:
            order.append(item)
    for entry in order:
        if isinstance(entry, Item):
            yield entry.action, entry.path, entry.detail
            continue
        members = groups[entry]
        if len(members) > 3:
            rows = sum(m.rows for m in members)
            extra = f", {rows} rows" if rows else ""
            yield entry[1], f"{entry[0]}/", f"{len(members)} files{extra}"
        else:
            for m in members:
                yield m.action, m.path, m.detail


def _print_plan(items: list[Item], *, apply: bool, legacy: Path, canonical: Path) -> None:
    verb = "Applied" if apply else "Plan (dry run, nothing was changed)"
    _emit(f"{verb}: {legacy} -> {canonical}\n")
    state_items = [i for i in items if i.action != KEEP_LEGACY]
    for action, path, detail in _collapse(state_items):
        tail = f"  {detail}" if detail else ""
        _emit(f"  {action:<17} {path}{tail}")
    kept = [i.path for i in items if i.action == KEEP_LEGACY]
    if kept:
        _emit(f"\nLeft in place (not TokenPak state, {len(kept)} entries):")
        line = "  "
        for name in kept:
            if len(line) + len(name) + 2 > 78:
                _emit(line.rstrip(", "))
                line = "  "
            line += name + ", "
        _emit(line.rstrip(", "))


def _summary(items: list[Item]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.action] = counts.get(item.action, 0) + 1
    return counts


def run(args: Any) -> int:
    """Entry point for ``tokenpak home migrate``."""
    from tokenpak import _paths

    if (
        not getattr(args, "apply", False)
        or os.environ.get(_paths.ENV_VAR, "").strip()
        or not _paths.legacy_home().is_dir()
    ):
        return _run(args)  # Nothing is written, so nothing needs the lock.
    try:
        with _apply_lock(_paths.canonical_home()):
            return _run(args)
    except _Busy as error:
        _emit(
            f"✗ tokenpak home migrate - {error}. Nothing was changed.\n\n"
            "  Run it again when the other migration has finished and the lock can be taken:\n"
            "  tokenpak home migrate --apply",
            file=sys.stderr,
        )
        return EXIT_BUSY


def _run(args: Any) -> int:
    from tokenpak import _paths

    apply = bool(getattr(args, "apply", False))
    as_json = bool(getattr(args, "as_json", False))
    legacy = _paths.legacy_home()
    canonical = _paths.canonical_home()

    if os.environ.get(_paths.ENV_VAR, "").strip():
        _emit(f"✗ tokenpak home migrate - {_paths.ENV_VAR} is set.", file=sys.stderr)
        _emit(
            f"\n  This command moves state between the two default homes (~/{_paths.LEGACY_DIRNAME} and "
            f"~/{_paths.CANONICAL_DIRNAME}),\n  and a custom home is a separate install.\n"
            f"  Unset it and run again: env -u {_paths.ENV_VAR} tokenpak home migrate",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    # An entry that leads nowhere is not an absent home: its data may be elsewhere.
    blocked_root = next((home for home in (legacy, canonical) if _is_dangling(home)), None)

    if not legacy.is_dir() and blocked_root != legacy:
        if as_json:
            print(json.dumps({"applied": False, "items": [], "message": "nothing to migrate"}))
        else:
            _emit(f"Nothing to migrate: there is no legacy home at {legacy}.")
        return EXIT_OK

    notes: list[str] = []
    idle_check_error = None
    probe_error = None
    if blocked_root is not None:
        which = "legacy" if blocked_root == legacy else "canonical"
        items = [Item(".", CONFLICT, f"{which} home is a dangling link or junction")]
        backup_dir = None
    elif apply:
        try:
            reasons = busy_reasons(legacy, canonical)
        except _IdleProbeError as error:
            probe_error = error
            reasons = []
        except Exception as error:  # a failed probe must not read as "idle"
            reasons = [f"the idle check could not complete ({error})"]
        if reasons:
            _emit(
                "✗ tokenpak home migrate - TokenPak is in use. Nothing was changed.\n",
                file=sys.stderr,
            )
            for reason in reasons:
                _emit(f"  - {reason}", file=sys.stderr)
            _emit(
                "\n  Close companion sessions and let the proxy go idle, then run:\n"
                "  tokenpak home migrate --apply",
                file=sys.stderr,
            )
            return EXIT_BUSY
        stale = _invalidate_receipt()
        if stale:
            _emit(
                "✗ tokenpak home migrate - could not clear the earlier migration receipt "
                f"({stale}). Nothing was changed.\n",
                file=sys.stderr,
            )
            _emit(
                "  A receipt that says an earlier run finished must not outlive a run that\n"
                f"  stops part-way. Make {_paths.migration_receipt_path()} removable, then run:\n"
                "  tokenpak home migrate --apply",
                file=sys.stderr,
            )
            return EXIT_FAILURE
    else:
        notes, idle_check_error = _preview_idle_check(legacy, canonical)

    if probe_error is not None:
        items = [Item(".", CONFLICT, f"the idle check could not complete: {probe_error}")]
        backup_dir = None
    elif blocked_root is None:
        try:
            items, backup_dir = build(legacy, canonical, apply=apply)
        except _Busy as error:
            _emit(
                f"✗ tokenpak home migrate - {error}. Stopped; check the backups, then retry.",
                file=sys.stderr,
            )
            return EXIT_BUSY
        except (OSError, sqlite3.Error) as error:
            _emit(f"✗ tokenpak home migrate - {error}", file=sys.stderr)
            _emit(
                "\n  Nothing in the legacy home was changed. Re-run with --apply once fixed.",
                file=sys.stderr,
            )
            return EXIT_FAILURE

    counts = _summary(items)
    unresolved = [i for i in items if i.unresolved]
    receipt_error = ""
    receipt = None
    if apply:
        if blocked_root is None:
            try:
                _write_receipt(legacy, canonical, counts, unresolved)
            except OSError as error:
                receipt_error = str(error) or error.__class__.__name__
            receipt = "failed" if receipt_error else "written"
        if unresolved:
            outcome = OUTCOME_INCOMPLETE
        elif receipt_error:
            outcome = OUTCOME_UNRECORDED
        else:
            outcome = OUTCOME_COMPLETE
    else:
        outcome = OUTCOME_PLANNED
    code = EXIT_OK if outcome in (OUTCOME_PLANNED, OUTCOME_COMPLETE) else EXIT_FAILURE

    if as_json:
        if receipt_error:
            _emit(
                f"Note: could not write the migration receipt ({receipt_error}).",
                file=sys.stderr,
            )
        report = {
            "applied": apply,
            "legacy": str(legacy),
            "canonical": str(canonical),
            "items": [i.as_dict() for i in items],
            "summary": counts,
            "busy": notes,
            **({"idle_check_error": idle_check_error} if idle_check_error else {}),
            "outcome": outcome,
            "unresolved": [_unresolved_entry(i) for i in unresolved],
            "receipt": receipt,
        }
        print(json.dumps(_shown_tree(report), indent=2))
        return code

    if blocked_root is not None:
        _emit(f"CONFLICT  {blocked_root}  {items[0].detail}. Nothing was changed.")
        _emit("Restore the target or repair the link before retrying.")
        return code

    _print_plan(items, apply=apply, legacy=legacy, canonical=canonical)
    _emit()
    _emit("Summary: " + ", ".join(f"{n} {a}" for a, n in sorted(counts.items())))
    if not apply:
        if unresolved:
            _emit(f"\nNeeds review ({len(unresolved)}). The canonical copy is always kept.")
            for line in _review_lines(unresolved, apply=False):
                _emit(line)
            _emit(
                "\n--apply merges the rest, then reports these as not finished (exit "
                f"{EXIT_FAILURE}) and records the migration as incomplete."
            )
        for note in notes:
            _emit(f"\nNote: --apply would be refused right now: {note}.")
        if idle_check_error:
            _emit(f"\nNote: the idle check could not complete: {idle_check_error}")
        _emit("\nRe-run with --apply to write these changes.")
        return code

    if backup_dir is not None:
        _emit(f"Backups of every changed target: {backup_dir}")
    if outcome == OUTCOME_COMPLETE:
        _emit(
            f"\n✅ Done. {legacy} is untouched. Once you have run TokenPak from {canonical} "
            "for a while and are satisfied, you can remove the legacy home yourself;"
            "\n   this command never does."
        )
        return code
    if unresolved:
        many = len(unresolved) != 1
        _emit(
            f"\n✗ tokenpak home migrate - not finished: {len(unresolved)} "
            f"{_plural(len(unresolved), 'item')} still {'need' if many else 'needs'} review.\n",
            file=sys.stderr,
        )
        for line in _review_lines(unresolved, apply=True):
            _emit(line, file=sys.stderr)
        _emit(
            f"\n  {legacy} was not changed. Keep it; do not remove it until this "
            "finishes cleanly.\n  Resolve each item above, then run again (it is safe to "
            "repeat):\n  tokenpak home migrate --apply",
            file=sys.stderr,
        )
        if receipt_error:
            _emit(
                f"\n  The migration receipt could not be written ({receipt_error}), so "
                "`tokenpak doctor` cannot confirm the migration finished until a run records it.",
                file=sys.stderr,
            )
        return code
    _emit(
        "\n✗ tokenpak home migrate - merged, but the migration receipt could not be "
        f"written ({receipt_error}).\n\n  {legacy} was not changed. `tokenpak doctor` cannot "
        "tell the migration finished until a receipt exists.\n"
        "  Fix the cause (permissions or disk space in the canonical home), then run "
        "again (it is safe to repeat):\n  tokenpak home migrate --apply",
        file=sys.stderr,
    )
    return code


def _side_path(item: Item) -> str:
    """Where the ``.legacy`` copy of *item* sits, relative to the canonical home."""
    return str(Path(item.path).with_name(item.side)) if item.side else ""


def _unresolved_entry(item: Item) -> dict[str, Any]:
    return {"path": item.path, "detail": item.detail, "legacy_copy": _side_path(item) or None}


def _review_lines(unresolved: list[Item], *, apply: bool) -> list[str]:
    """Per-item guidance: what happened to the legacy data depends on the kind of item."""
    stuck = [i for i in unresolved if not i.side]
    beside = [i for i in unresolved if i.side]
    lines: list[str] = []
    if stuck:
        lines.append(
            f"  Nothing {'was' if apply else 'would be'} copied for these; "
            "data unique to them remains only in the legacy home:"
        )
        lines += [f"    {i.path}  {i.detail}" for i in stuck]
    if beside:
        lines.append(
            "  The canonical copy is kept and the legacy one is saved beside it:"
            if apply
            else "  The canonical copy is kept; --apply saves the legacy one beside it:"
        )
        lines += [f"    {i.path}  as {_side_path(i)}" for i in beside]
    return lines


def _invalidate_receipt() -> str:
    """Remove an earlier receipt before ``--apply`` writes anything.

    A receipt that says an earlier run finished must not outlive a run that dies
    part-way. Returns an empty string when none remains, else the reason it could not
    be removed.
    """
    from tokenpak import _paths

    try:
        _paths.migration_receipt_path().unlink()
    except FileNotFoundError:
        return ""
    except OSError as error:
        return str(error) or error.__class__.__name__
    return ""


def _write_receipt(
    legacy: Path, canonical: Path, counts: dict[str, int], unresolved: list[Item]
) -> None:
    """Record an ``--apply`` in the canonical home (0600, atomic).

    ``status`` is ``complete`` only when nothing is left unresolved; ``doctor``
    reads it, and the unresolved items, to tell a finished migration from one
    that still needs the user.
    """
    from tokenpak import __version__, _paths

    now_ns = time.time_ns()
    body = {
        "migrated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ns // 10**9)),
        "source": str(legacy),
        "target": str(canonical),
        "summary": counts,
        "tokenpak_version": __version__,
        "status": "incomplete" if unresolved else "complete",
        "unresolved": [_unresolved_entry(i) for i in unresolved],
    }
    path = _paths.migration_receipt_path()
    affected = canonical
    tmp = None

    def open_stage(_filename: str, flags: int) -> int:
        nonlocal affected, tmp
        for _ in range(10):
            affected = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                fd = os.open(affected, flags, 0o600)
            except FileExistsError:
                pass
            except PermissionError:
                # Windows can report EACCES with O_EXCL for an existing directory or
                # for a junction whose target is gone.
                if os.name != "nt" or not os.path.lexists(affected):
                    raise
            else:
                tmp = affected
                return fd
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), affected)

    try:
        canonical.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8", opener=open_stage) as stream:
            # Sample the filesystem clock when the staging file is created.
            # Linux file mtimes can lag the higher-resolution wall clock.
            cutoff_ns = fstat(stream.fileno()).st_mtime_ns
            # Store exact decimal seconds in the format older readers understand.
            body["epoch"] = f"{cutoff_ns}e-9"
            stream.write(json.dumps(body, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
    except OSError as error:
        filename = os.fsdecode(error.filename) if error.filename is not None else affected
        detail = error.strerror
        if not detail:
            if error.errno is not None:
                detail = os.strerror(error.errno)
            elif error.filename is None and len(error.args) == 1:
                detail = str(error)
            detail = detail or type(error).__name__
        message = f"{filename}: {detail}"
        if error.errno is not None:
            raise OSError(error.errno, message) from error
        raise OSError(message) from error
    finally:
        if tmp is not None:
            with suppress(OSError):
                tmp.unlink()


def add_arguments(parser: Any) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes (default: print the plan only)",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan without writing (this is the default)",
    )
    parser.add_argument(
        "--json", dest="as_json", action="store_true", help="Machine-readable output"
    )


__all__ = [
    "COPY",
    "CONFLICT",
    "KEEP_LEGACY",
    "LINK",
    "MERGE",
    "OUTCOME_COMPLETE",
    "OUTCOME_INCOMPLETE",
    "OUTCOME_PLANNED",
    "OUTCOME_UNRECORDED",
    "SKIP_IDENTICAL",
    "Item",
    "add_arguments",
    "build",
    "busy_reasons",
    "run",
]
