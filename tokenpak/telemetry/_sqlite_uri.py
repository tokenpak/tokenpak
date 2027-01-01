"""Read-only SQLite URIs that name the same file as a native open."""

from __future__ import annotations

import os
import sqlite3

from tokenpak._paths import sqlite_uri


def readonly_uri(path: str | os.PathLike[str]) -> str:
    """Return a ``mode=ro`` SQLite URI for the file ``sqlite3.connect(path)`` opens."""
    return sqlite_uri(path, "mode=ro")


def is_absent(path: str | os.PathLike[str]) -> bool:
    """Say that there is no file at *path*, but not when the system refuses to tell it.

    ``Path.exists`` of Python 3.14 is false in both cases.
    """
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def connect_readonly(path: str | os.PathLike[str], *, timeout: float = 5.0) -> sqlite3.Connection:
    """Open an existing database only to read it. An absent file is not created.

    An ordinary connection that is the last one to close moves the ``-wal`` into the database
    and deletes it. A ``mode=ro`` connection cannot do that, also when no program has the
    database open. SQLite can still create or rebuild the ``-shm``, its index of the ``-wal``.

    A ``mode=ro`` connection cannot repair a database, for example after a crash in a
    transaction without a ``-wal``. Such a file is opened as an ordinary connection does it,
    so its rows stay readable. Other errors come from the first query, as they do there.
    """
    conn = sqlite3.connect(readonly_uri(path), uri=True, timeout=0)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):  # A lock ends. The query of the caller waits for it.
            conn.close()
            conn = sqlite3.connect(os.fspath(path), timeout=timeout)
    except sqlite3.DatabaseError:
        pass
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    conn.execute("PRAGMA query_only = ON")
    return conn


def begin_read(conn: sqlite3.Connection) -> None:
    """Let all queries of *conn* read one state of the database, until it is closed.

    Only with a ``-wal``, where a reader stops no writer. In another journal mode a writer
    would wait for all queries together, so there each query stays on its own.
    """
    if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
        conn.execute("BEGIN")
