# SPDX-License-Identifier: Apache-2.0
"""Which rows of ``requests`` in ``monitor.db`` count as usage.

A request that the provider refused (HTTP 429, for example) keeps its row. The
row has the estimated input and the time until the error, but the provider
processed and charged nothing. A report of usage must leave it out. A report
of errors, and a raw export, must not. A row without a status counts as usage,
because nothing says that it was refused.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

ANSWERED = "(status_code IS NULL OR status_code BETWEEN 200 AND 299)"


def answered_only(conn: sqlite3.Connection) -> str:
    """Return the SQL condition for answered requests, for any age of the database."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    return ANSWERED if "status_code" in columns else "1"


def refused_requests(
    conn: sqlite3.Connection, where: str = "", params: Sequence[object] = ()
) -> int:
    """How many requests a report of usage leaves out, for the same ``WHERE`` clause."""
    query = f"SELECT COUNT(*) FROM requests {where or 'WHERE 1'} AND NOT {answered_only(conn)}"
    return int(conn.execute(query, params).fetchone()[0])
