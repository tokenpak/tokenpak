"""Read-only SQLite URIs that name the same file as a native open."""

from __future__ import annotations

import os
import sqlite3
from urllib.parse import quote


def readonly_uri(path: str | os.PathLike[str]) -> str:
    """Return a ``mode=ro`` SQLite URI for the file ``sqlite3.connect(path)`` opens.

    ``Path.as_uri()`` turns Windows extended-length (``\\\\?\\C:\\...``) and UNC
    (``\\\\server\\share\\...``) paths into URI authorities that SQLite rejects or
    reads as a local path, and an unencoded ``file:`` string ends the path at
    ``?`` or ``#``. Percent-encoding every byte of the absolute native path
    leaves nothing for SQLite to parse: it decodes the bytes back to that path.

    ``os.path.abspath()`` removes ``..`` from the text. That is how Windows reads a path.
    Elsewhere the system follows a linked folder first, so ``link/..`` is another folder.
    """
    native = os.fsencode(path)
    if os.name == "nt":
        native = os.path.abspath(native)
    elif not os.path.isabs(native):  # The current folder can be gone; a full path needs none.
        native = os.path.join(os.getcwdb(), native)
    return f"file:{quote(native, safe='')}?mode=ro"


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
