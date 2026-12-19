# SPDX-License-Identifier: Apache-2.0
"""The history cache reads little after an append and always equals a full parse."""

from __future__ import annotations

import random
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from tokenpak.proxy import session_forecast_calibration as cal

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
COLUMNS = (
    "session_id",
    "model",
    "reasoning_effort",
    "timestamp",
    "status_code",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
)


def _ledger(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, session_id TEXT, model TEXT,"
        " reasoning_effort TEXT, timestamp TEXT, status_code INTEGER,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_creation_tokens INTEGER, provider_input_tokens INTEGER,"
        " provider_output_tokens INTEGER, provider_cache_read_tokens INTEGER,"
        " provider_cache_creation_tokens INTEGER)"
    )
    return conn


def _add(conn, session, minute, *, model="m", effort="high", status=200, turns=1):
    for turn in range(turns):
        when = minute if isinstance(minute, str) else START + timedelta(minutes=minute + turn)
        stamp = when if isinstance(when, str) else when.isoformat()
        conn.execute(
            f"INSERT INTO requests ({', '.join(COLUMNS)}) VALUES (?,?,?,?,?,?,1,0,0)",
            (session, model, effort, stamp, status, 10 + turn),
        )
    conn.commit()


@pytest.fixture(autouse=True)
def _empty_cache():
    cal._CORPUS_CACHE.clear()
    yield
    cal._CORPUS_CACHE.clear()


@pytest.fixture
def parses(monkeypatch) -> list[int]:
    """Counts full parses that go through the cache."""
    calls: list[int] = []
    real = cal._parse_corpus
    monkeypatch.setattr(cal, "_parse_corpus", lambda conn: calls.append(1) or real(conn))
    return calls


def _full_parse(path):
    conn = cal._connect_ro(str(path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(cal._corpus_query(conn)).fetchall()
        return cal._retained_corpus(
            cal._corpus_entries(rows), complete=True, exact_ids=True
        ).entries
    finally:
        conn.close()


def test_append_re_reads_only_the_changed_session(tmp_path, parses):
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    for number in range(20):
        _add(conn, f"s{number}", number * 10, turns=5)
    before = cal._corpus_for(str(db))
    assert len(parses) == 1

    _add(conn, "s3", 900)
    _add(conn, "new", 901, turns=4)
    after = cal._corpus_for(str(db))

    assert len(parses) == 1
    assert after == _full_parse(db)
    assert [entry.session_id for entry in after[-2:]] == ["s3", "new"]
    assert {id(e) for e in before if e.session_id != "s3"} <= {id(e) for e in after}
    conn.close()


@pytest.mark.parametrize("seed", range(24))
def test_cache_equals_a_full_parse_after_every_change(tmp_path, monkeypatch, seed):
    rng = random.Random(seed)
    monkeypatch.setattr(cal, "MAX_SESSIONS", rng.choice([2, 3, 400]))
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    odd = ["", None, " s1 "] if seed % 4 == 0 else []
    minute = 0
    for _ in range(30):
        for _ in range(rng.randrange(1, 6)):
            minute += rng.randrange(3)
            _add(
                conn,
                rng.choice([f"s{n}" for n in range(12)] * 3 + odd),
                "not a time" if rng.random() < 0.01 else minute - rng.choice([0, 0, 40]),
                model=rng.choice(["m"] * 12 + ["other"]),
                effort=rng.choice(["high"] * 25 + ["low"]),
                status=rng.choice([200] * 9 + [None]),
            )
        if rng.random() < 0.05:
            conn.execute("DELETE FROM requests WHERE id = (SELECT MIN(id) + 3 FROM requests)")
            conn.commit()
        assert cal._corpus_for(str(db)) == _full_parse(db)
    conn.close()


def test_session_leaving_a_full_cell_brings_back_the_dropped_one(tmp_path, monkeypatch, parses):
    monkeypatch.setattr(cal, "MAX_SESSIONS", 2)
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    for number in range(3):
        _add(conn, f"s{number}", number * 10, turns=4)
    assert [e.session_id for e in cal._corpus_for(str(db))] == ["s1", "s2"]

    _add(conn, "s2", 50, model="other")  # now crosses models, so it is not eligible
    assert [e.session_id for e in cal._corpus_for(str(db))] == ["s0", "s1"]
    assert len(parses) == 2
    conn.close()


def test_replaced_ledger_is_read_in_full(tmp_path, parses):
    """A larger file at the same path must not pass for an append."""
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    _add(conn, "old", 0, turns=5)
    cal._corpus_for(str(db))
    conn.execute("DELETE FROM requests")
    _add(conn, "replacement", 100, turns=5)
    _add(conn, "second", 200, turns=5)

    assert [e.session_id for e in cal._corpus_for(str(db))] == ["replacement", "second"]
    assert len(parses) == 2
    conn.close()


def test_many_changed_sessions_use_one_full_parse(tmp_path, parses):
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    _add(conn, "first", 0, turns=4)
    cal._corpus_for(str(db))
    for number in range(cal._MAX_EXTENDED_SESSIONS + 1):
        _add(conn, f"s{number}", 10 + number, turns=4)
    assert cal._corpus_for(str(db)) == _full_parse(db)
    assert len(parses) == 2
    conn.close()


def test_simultaneous_readers_share_one_parse(tmp_path, parses):
    """Regression: each abandoned status read ran its own parse of the ledger."""
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    for number in range(30):
        _add(conn, f"s{number}", number * 10, turns=5)
    conn.close()
    results: list[object] = []
    start = threading.Barrier(8)

    def read() -> None:
        start.wait(timeout=10)
        results.append(cal._corpus_for(str(db)))

    threads = [threading.Thread(target=read, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert len(results) == 8
    assert all(result is results[0] for result in results)
    assert len(parses) == 1


def test_cached_signature_keeps_sessions_equal():
    costs = (1.0, 2.0, 3.0, 4.0)
    used = cal.HistorySession("m", "high", START, costs)
    assert used.signature == ("m", "high", START.isoformat(), 4, 10.0, costs)
    assert used == cal.HistorySession("m", "high", START, costs)


def test_session_that_moves_back_in_time_brings_back_the_dropped_one(tmp_path, monkeypatch, parses):
    """Rows sort by their text, so another time zone can end a session earlier."""
    monkeypatch.setattr(cal, "MAX_SESSIONS", 1)
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    _add(conn, "s1", 600, turns=4)
    _add(conn, "s2", 660, turns=4)
    assert [e.session_id for e in cal._corpus_for(str(db))] == ["s2"]

    _add(conn, "s2", "2026-12-01T23:00:00+14:00")  # 09:00 UTC, before s1 ended
    assert cal._corpus_for(str(db)) == _full_parse(db)
    assert [e.session_id for e in cal._corpus_for(str(db))] == ["s1"]
    assert len(parses) == 2
    conn.close()


def test_readers_do_not_queue_behind_a_blocked_one(tmp_path, monkeypatch):
    monkeypatch.setattr(cal, "_READ_WAIT_SECONDS", 0.05)
    db = tmp_path / "monitor.db"
    conn = _ledger(db)
    _add(conn, "s1", 0, turns=4)
    conn.close()
    with cal._CORPUS_READ_LOCK:
        assert cal._corpus_for(str(db)) == ()
    assert len(cal._corpus_for(str(db))) == 1


@pytest.mark.parametrize("status", [304, 399, 400, 429, 500, 599])
def test_refused_requests_do_not_reach_the_history(tmp_path, status):
    """Their sent tokens are no use, and their missing effort must not drop the session."""
    path = tmp_path / "monitor.db"
    conn = _ledger(path)
    _add(conn, "clean", 0, turns=6)
    _add(conn, "refused", 0, turns=6)
    for minute in (-1, 3, 9):
        _add(conn, "refused", minute, effort="", status=status)
    _add(conn, "nothing but refusals", 0, turns=6, status=status)
    conn.close()
    entries = {entry.session_id: entry.session for entry in cal._corpus_for(str(path))}
    assert set(entries) == {"clean", "refused"}
    assert entries["refused"] == entries["clean"]
