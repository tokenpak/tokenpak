"""Connection lifetime tests for companion decision memory."""

import sqlite3

import pytest

from tokenpak.companion.memory.decision_memory import DecisionMemoryDB


def test_decision_memory_closes_connections(tmp_path, monkeypatch):
    connect = sqlite3.connect
    opened = []

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    try:
        memory = DecisionMemoryDB(str(tmp_path / "decisions.db"))
        record_id = memory.record("Which cache?", "Use SQLite")
        assert memory.get(record_id).decision == "Use SQLite"
        assert len(opened) == 3
        for conn in opened:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                conn.execute("SELECT 1")
    finally:
        for conn in opened:
            conn.close()
