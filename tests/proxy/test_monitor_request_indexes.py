# SPDX-License-Identifier: Apache-2.0
"""Session and model reads use an index and do not sort the whole ledger."""

from __future__ import annotations

import sqlite3

import pytest

from tokenpak.proxy.monitor import Monitor


def _plan(path, where: str) -> str:
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            f"EXPLAIN QUERY PLAN SELECT * FROM requests WHERE {where} ORDER BY id DESC LIMIT 200",
            ("value",),
        ).fetchall()
    finally:
        conn.close()
    return "\n".join(str(row[3]) for row in rows)


@pytest.mark.parametrize(
    ("where", "index"),
    [("session_id = ?", "idx_requests_session"), ("model = ?", "idx_requests_model")],
)
def test_recent_rows_read_uses_the_index_without_a_sort(tmp_path, where, index):
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    plan = _plan(db, where)
    assert index in plan
    assert "TEMP B-TREE" not in plan


def test_indexes_are_added_to_an_older_ledger(tmp_path):
    """A ledger from before the session column gets the column, then the index."""
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    with sqlite3.connect(str(db)) as conn:
        conn.execute("DROP INDEX idx_requests_session")
        conn.execute("DROP INDEX idx_requests_model")
        conn.execute("ALTER TABLE requests DROP COLUMN session_id")
    conn.close()
    Monitor(str(db))
    Monitor(str(db))  # opening it again changes nothing
    assert "idx_requests_session" in _plan(db, "session_id = ?")
    assert "idx_requests_model" in _plan(db, "model = ?")
