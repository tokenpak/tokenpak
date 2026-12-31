# SPDX-License-Identifier: Apache-2.0
"""The switch of a database to WAL, for a store that several programs open."""

from __future__ import annotations

import sqlite3
import time

#: Seconds to repeat the switch. Two programs that open a new store need much less.
_WAL_WAIT_S = 1.0


def _use_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL. SQLite does not wait here if another program writes at that moment.

    Its busy timeout does not count for this statement, so it is repeated for a short time.
    """
    deadline = time.monotonic() + _WAL_WAIT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(0.02)
