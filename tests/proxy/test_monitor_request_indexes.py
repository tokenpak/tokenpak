# SPDX-License-Identifier: Apache-2.0
"""The session index speeds up session reads and never costs the ledger."""

from __future__ import annotations

import sqlite3
import time

import pytest

from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard import session_state


def _plan(path, query: str, *values: object) -> str:
    conn = sqlite3.connect(str(path))
    try:
        return "\n".join(str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {query}", values))
    finally:
        conn.close()


def _count(path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT COUNT(*) FROM requests NOT INDEXED").fetchone()[0]
    finally:
        conn.close()


def _fill(path, rows: int) -> None:
    conn = sqlite3.connect(str(path))
    conn.executemany(
        "INSERT INTO requests (timestamp, model, session_id, endpoint, estimated_cost)"
        " VALUES (?, 'm', ?, ?, 0.5)",
        (
            (time.strftime("%Y-%m-%dT%H:%M:%S"), f"s{number % 40}", "x" * 400)
            for number in range(rows)
        ),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


def test_recent_session_rows_use_the_index_without_a_sort(tmp_path):
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    plan = _plan(db, "SELECT * FROM requests WHERE session_id = ? ORDER BY id DESC LIMIT 200", "s")
    assert "idx_requests_session" in plan
    assert "TEMP B-TREE" not in plan


def test_index_is_added_to_a_ledger_without_the_session_column(tmp_path):
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    conn = sqlite3.connect(str(db))
    conn.execute("DROP INDEX idx_requests_session")
    conn.execute("ALTER TABLE requests DROP COLUMN session_id")
    conn.close()
    Monitor(str(db))
    Monitor(str(db))  # opening it again changes nothing
    assert "idx_requests_session" in _plan(db, "SELECT * FROM requests WHERE session_id = ?", "s")


def test_damaged_old_rows_do_not_stop_recording(tmp_path, capsys):
    """The index build reads old rows. Its failure must not lose new ones."""
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    conn = sqlite3.connect(str(db))
    conn.execute("DROP INDEX idx_requests_session")
    conn.close()
    _fill(db, 2000)
    conn = sqlite3.connect(str(db))
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with open(db, "r+b") as file:
        file.seek(0, 2)
        file.seek(file.tell() // size // 2 * size)
        file.write(b"\0" * size)
    with pytest.raises(sqlite3.DatabaseError):
        _count(db)  # the damage is in the table itself

    monitor = Monitor(str(db))
    assert "session index unavailable" in capsys.readouterr().err
    monitor.log("m", 1, 1, 0.5, 1, 200, "/v1/messages", session_id="after-damage")
    deadline = time.monotonic() + 10
    found = None
    while found is None and time.monotonic() < deadline:
        conn = sqlite3.connect(str(db))
        found = conn.execute("SELECT session_id FROM requests ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        if found != ("after-damage",):
            found = None
            time.sleep(0.05)
    assert found == ("after-damage",)


def test_session_cost_searches_the_time_window(tmp_path, monkeypatch):
    """A long session must not make the spend guard read all of its rows."""
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    _fill(db, 80)
    statements: list[str] = []
    real = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(session_state.sqlite3, "connect", traced)
    assert session_state.session_cumulative_cost("s1", monitor_db_path=str(db)) == 1.0
    monkeypatch.undo()
    # Another connection does not know the function. It changes no query plan.
    query = next(s for s in statements if "tokenpak_micros" in s)
    query = query.replace("tokenpak_micros(estimated_cost)", "estimated_cost")
    assert "idx_ts" in _plan(db, query)
