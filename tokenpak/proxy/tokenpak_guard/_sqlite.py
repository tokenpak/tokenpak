# SPDX-License-Identifier: Apache-2.0
"""Shared SQLite access for the TokenPakGuard stores.

Every TokenPakGuard request reads and writes ``spend_guard.db``. Opening a
connection, running schema DDL and committing with the default
``synchronous=FULL`` on each call made concurrent requests queue behind
one another's fsyncs and DDL locks until they hit ``database is locked``.

This module keeps one writer connection per database path for the process.
A ``threading.Lock`` serializes it, so the connection is never used by two
threads at once. Each writer runs in autocommit mode (``isolation_level=None``)
and wraps its statements in ``BEGIN IMMEDIATE`` / ``COMMIT``. The database
runs in WAL mode with ``synchronous=NORMAL``: a commit no longer waits for
an fsync, and a crash can lose at most the last commits, never corrupt the
file. Schema setup runs once per writer connection, so no request runs DDL
after the first.

Reads use a read-only (``mode=ro``) connection that each thread keeps for
itself. Queries return fully fetched rows, so no read transaction stays open
on a cached connection.

When the database file is deleted or replaced, the next call sees the
changed device and inode and reopens both connections, then runs the schema
setup again.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from tokenpak.core._sqlite_wal import _use_wal

__all__ = [
    "BUSY_TIMEOUT_MS",
    "SchemaFn",
    "ensure_schema",
    "is_writable",
    "query",
    "query_one",
    "reset_for_testing",
    "writer",
]

SchemaFn = Callable[[sqlite3.Connection], None]

# SQLite waits this long for another process's lock before it raises
# "database is locked". The proxy's lock-retry wrapper retries the whole
# evaluation, then answers HTTP 503 with Retry-After.
BUSY_TIMEOUT_MS = 3000
# How long a thread waits for this process's writer before it raises the
# same transient error.
_WRITER_WAIT_SEC = BUSY_TIMEOUT_MS / 1000
# Tests create many databases. Keep the open writers bounded.
_MAX_HANDLES = 16
_MAX_READERS_PER_THREAD = 16


class _Handle:
    __slots__ = ("conn", "ident", "lock", "schemas", "scrub_pending")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.conn: Optional[sqlite3.Connection] = None
        self.ident: Optional[tuple[int, int]] = None
        self.schemas: set[SchemaFn] = set()
        self.scrub_pending: bool = False


_HANDLES: OrderedDict[str, _Handle] = OrderedDict()
_HANDLES_LOCK = threading.Lock()
_LOCAL = threading.local()


def _key(path: Path | str) -> str:
    return os.path.abspath(os.fspath(path))


def _file_ident(key: str) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(key)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _close(conn: Optional[sqlite3.Connection]) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _handle(key: str) -> _Handle:
    with _HANDLES_LOCK:
        handle = _HANDLES.get(key)
        if handle is not None:
            _HANDLES.move_to_end(key)
            return handle
        handle = _HANDLES[key] = _Handle()
        # Evict the least recently used idle writers above the bound. A
        # writer another thread holds stays open.
        for old_key in list(_HANDLES)[:-1]:
            if len(_HANDLES) <= _MAX_HANDLES:
                break
            old = _HANDLES[old_key]
            if old.lock.acquire(blocking=False):
                try:
                    _close(old.conn)
                    old.conn = None
                    old.ident = None
                    old.schemas.clear()
                    del _HANDLES[old_key]
                finally:
                    old.lock.release()
        return handle


def _open_writer(key: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        key,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
        check_same_thread=False,  # serialized by _Handle.lock
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        try:
            # WAL persists in the file. A file system that cannot hold it
            # keeps the rollback journal, as before.
            _use_wal(conn)
        except sqlite3.OperationalError as exc:
            if _is_transient(exc):
                raise
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA secure_delete=ON")
    except BaseException:
        conn.close()
        raise
    # The database holds request metadata. Keep it owner-only (0600), like
    # credentials.toml. Best-effort; never fail a connect over permissions.
    try:
        os.chmod(key, 0o600)
    except OSError:
        pass
    return conn


def _ready(handle: _Handle, key: str, schemas: Sequence[SchemaFn]) -> sqlite3.Connection:
    """Return the open writer with ``schemas`` applied. Caller holds the lock."""
    if handle.conn is not None and _file_ident(key) != handle.ident:
        _close(handle.conn)
        handle.conn = None
    if handle.conn is None:
        handle.schemas.clear()
        handle.conn = _open_writer(key)
        handle.ident = _file_ident(key)
    conn = handle.conn
    for schema in schemas:
        if schema in handle.schemas:
            continue
        try:
            schema(conn)
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        if conn.in_transaction:
            conn.execute("COMMIT")
        handle.schemas.add(schema)
    return conn


def _acquire(handle: _Handle) -> None:
    if not handle.lock.acquire(timeout=_WRITER_WAIT_SEC):
        raise sqlite3.OperationalError("database is locked: the spend guard writer is busy")


@contextmanager
def writer(path: Path | str, schemas: Sequence[SchemaFn] = ()) -> Iterator[sqlite3.Connection]:
    """Run the block as one ``BEGIN IMMEDIATE`` transaction on the shared writer.

    The transaction commits when the block exits normally, including through
    ``return``, and rolls back when it raises.
    """
    key = _key(path)
    handle = _handle(key)
    _acquire(handle)
    try:
        try:
            conn = _ready(handle, key, schemas)
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.DatabaseError as exc:
            if not _is_transient(exc):
                _close(handle.conn)
                handle.conn = None
            raise
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                # A connection that cannot roll back is reopened next time.
                _close(handle.conn)
                handle.conn = None
            raise
    finally:
        handle.lock.release()


_SCRUB_LOG = logging.getLogger(__name__)


def _truncate_wal(conn: sqlite3.Connection) -> str:
    """Try a non-blocking WAL truncate and return ``scrubbed``, ``deferred_busy``, or ``failed``.

    Never waits for an active reader or turns a committed claim into a retry.
    """
    try:
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            conn.execute("PRAGMA busy_timeout=0")
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.execute(f"PRAGMA busy_timeout={timeout}")
        if row is None:
            return "scrubbed"
        busy, log_frames, checkpointed_frames = row[0], row[1], row[2]
        if busy or checkpointed_frames < log_frames:
            return "deferred_busy"
        return "scrubbed"
    except sqlite3.Error as exc:
        if _is_transient(exc):
            return "deferred_busy"
        _SCRUB_LOG.debug("spend_guard: WAL truncate failed (%s)", type(exc).__name__)
        return "failed"


def _truncate_wal_startup(conn: sqlite3.Connection) -> str:
    """Run startup WAL truncation once per opened handle and preserve pending status."""
    status = _truncate_wal(conn)
    with _HANDLES_LOCK:
        for handle in _HANDLES.values():
            if handle.conn is conn:
                handle.scrub_pending = status != "scrubbed"
                break
    return status


def _purge_if_needed(path: Path | str, *, changed: bool) -> str:
    """Truncate WAL when rows changed or a prior scrub is still pending."""
    handle = _handle(_key(path))
    if changed:
        handle.scrub_pending = True
    if not handle.scrub_pending:
        return "skipped"
    if handle.lock.acquire(blocking=False):
        try:
            if handle.conn is not None:
                status = _truncate_wal(handle.conn)
                if status == "scrubbed":
                    handle.scrub_pending = False
                return status
        finally:
            handle.lock.release()
    return "deferred_busy"


def _wal_has_frames(path: Path | str) -> bool:
    """Whether the WAL holds bytes, for example those another process could not remove."""
    try:
        return os.path.getsize(f"{_key(path)}-wal") > 0
    except OSError:
        return False


@contextmanager
def _purge_after(path: Path | str) -> Iterator[None]:
    """After a terminal transaction commits, remove obsolete WAL frames if idle."""
    yield
    _purge_if_needed(path, changed=True)


def is_writable(path: Path | str) -> bool:
    """Whether a request can get the write lock and write. Waits like a request. Changes nothing."""
    try:
        conn = sqlite3.connect(_key(path), timeout=_WRITER_WAIT_SEC, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            # For a file that is read-only, the lock alone is no error.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute(f"PRAGMA user_version = {version}")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return True


def _is_transient(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _ensure_ready(key: str, schemas: Sequence[SchemaFn]) -> Optional[tuple[int, int]]:
    """Create the database and its schema through the writer, once.

    A read-only connection cannot create the file, the WAL index or the
    tables, so the writer does that first.
    """
    handle = _handle(key)
    ident = _file_ident(key)
    if (
        handle.conn is not None
        and ident is not None
        and ident == handle.ident
        and all(s in handle.schemas for s in schemas)
    ):
        return ident
    _acquire(handle)
    try:
        try:
            _ready(handle, key, schemas)
        except sqlite3.DatabaseError as exc:
            if not _is_transient(exc):
                _close(handle.conn)
                handle.conn = None
            raise
        return handle.ident
    finally:
        handle.lock.release()


def _reader(key: str, schemas: Sequence[SchemaFn]) -> sqlite3.Connection:
    ident = _ensure_ready(key, schemas)
    readers: OrderedDict[str, tuple[sqlite3.Connection, Optional[tuple[int, int]]]]
    readers = getattr(_LOCAL, "readers", None)
    if readers is None:
        readers = _LOCAL.readers = OrderedDict()
    entry = readers.get(key)
    if entry is not None and entry[1] == ident:
        readers.move_to_end(key)
        return entry[0]
    if entry is not None:
        _close(entry[0])
        del readers[key]
    conn = sqlite3.connect(
        f"file:{quote(key)}?mode=ro",
        uri=True,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    except BaseException:
        conn.close()
        raise
    readers[key] = (conn, ident)
    while len(readers) > _MAX_READERS_PER_THREAD:
        _old_key, (old, _ident) = readers.popitem(last=False)
        _close(old)
    return conn


def ensure_schema(path: Path | str, schemas: Sequence[SchemaFn]) -> None:
    """Create the database and run ``schemas`` on it, once per writer connection."""
    _ensure_ready(_key(path), schemas)


def query(
    path: Path | str, sql: str, params: Sequence[Any] = (), schemas: Sequence[SchemaFn] = ()
) -> list[sqlite3.Row]:
    """Run one read-only query and return every row."""
    key = _key(path)
    conn = _reader(key, schemas)
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as exc:
        if not _is_transient(exc):
            readers = getattr(_LOCAL, "readers", {})
            entry = readers.pop(key, None)
            if entry is not None:
                _close(entry[0])
        raise


def query_one(
    path: Path | str, sql: str, params: Sequence[Any] = (), schemas: Sequence[SchemaFn] = ()
) -> Optional[sqlite3.Row]:
    rows = query(path, sql, params, schemas)
    return rows[0] if rows else None


def query_unchanged(path: Path | str, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """Read an existing store and leave it as it is: no schema, checkpoint or access rights."""
    conn = sqlite3.connect(
        f"file:{quote(_key(path))}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000
    )
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        _close(conn)


def reset_for_testing() -> None:
    """Test-only: close every writer and this thread's readers.

    The next call reopens the database and runs its schema setup again.
    Readers held by other threads reopen when they see the file change.
    """
    with _HANDLES_LOCK:
        handles = list(_HANDLES.values())
        _HANDLES.clear()
    for handle in handles:
        with handle.lock:
            _close(handle.conn)
            handle.conn = None
            handle.ident = None
            handle.schemas.clear()
    readers = getattr(_LOCAL, "readers", None)
    if readers:
        for conn, _ident in readers.values():
            _close(conn)
        readers.clear()
