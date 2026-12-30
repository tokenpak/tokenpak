# SPDX-License-Identifier: Apache-2.0
"""One way to add up recorded amounts in SQL.

SQLite has no number for a sum that leaves the numeric range. It gives infinity or
NULL, and which one depends on its version. ``COALESCE(SUM(x), 0)`` turns that NULL
into 0, so a budget would read an amount that nobody can count as no spend.
"""

from __future__ import annotations


def sum_sql(amount: str, empty: str = "0") -> str:
    """Return the SQL for the sum of *amount*, which has no parameters (``?``) in it.

    Without a value to add, the sum is *empty*. If there are values but no finite sum,
    also because one of them is infinite, it is positive infinity: above each limit,
    and ``null`` in JSON. SQLite computes the equal ``SUM`` once.
    """
    total = f"SUM({amount})"
    return (
        f"CASE WHEN {total} > -9e999 THEN {total} WHEN COUNT({amount}) THEN 9e999 ELSE {empty} END"
    )


def total_sql(amount: str) -> str:
    """Return the SQL for the sum of *amount* as a REAL, 0.0 without a value to add.

    It is infinite when ``sum_sql`` is. It needs one aggregate, so a check of a limit
    takes no longer than with a plain ``SUM``. *amount* must not be a count: a large
    integer loses digits.
    """
    total = f"TOTAL({amount})"
    return f"CASE WHEN {total} > -9e999 THEN {total} ELSE 9e999 END"
