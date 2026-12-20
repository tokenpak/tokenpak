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

ANSWERED = "(status_code IS NULL OR status_code BETWEEN 200 AND 299)"


def is_answered(status: object) -> bool:
    """The same rule for a value of ``status_code`` that was read already."""
    if status is None:
        return True
    if not isinstance(status, (int, float, str)):
        return False
    try:
        return 200 <= float(status) <= 299
    except (OverflowError, ValueError):
        return False


def answered_only(conn: sqlite3.Connection) -> str:
    """Return the SQL condition for answered requests, for any age of the database."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    return ANSWERED if "status_code" in columns else "1"
