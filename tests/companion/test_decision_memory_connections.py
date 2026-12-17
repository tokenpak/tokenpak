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


def test_identical_queries_at_the_same_instant_get_distinct_ids(tmp_path, monkeypatch):
    """Independent writers can receive the same query within one clock tick."""
    from datetime import datetime, timezone

    from tokenpak.companion.memory import decision_memory

    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    monkeypatch.setattr(decision_memory, "datetime", FrozenClock)
    path = str(tmp_path / "decisions.db")
    first = DecisionMemoryDB(path)
    second = DecisionMemoryDB(path)
    a = first.record("Which cache?", "In memory")
    b = second.record("Which cache?", "On disk")

    assert a.startswith("dec_") and b.startswith("dec_")
    assert a != b
    assert first.get(a).decision == "In memory"
    assert first.get(b).decision == "On disk"
    assert second.get(a).timestamp == second.get(b).timestamp
    assert second.get(a).query_hash == second.get(b).query_hash
    assert {row.id for row in second.retrieve("Which cache?")} == {a, b}


def test_new_writes_preserve_existing_short_ids(tmp_path):
    path = str(tmp_path / "decisions.db")
    memory = DecisionMemoryDB(path)
    previous = memory.record("Question", "Existing answer")
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("UPDATE decisions SET id='dec_1234abcd' WHERE id=?", (previous,))
    finally:
        conn.close()

    current = DecisionMemoryDB(path)
    new_id = current.record("Question", "Next answer")
    assert current.get("dec_1234abcd").decision == "Existing answer"
    assert current.get(new_id).decision == "Next answer"
    assert current.count() == 2
