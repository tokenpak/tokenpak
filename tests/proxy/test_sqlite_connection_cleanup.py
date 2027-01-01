"""Monitor DB connections close even when references survive the request."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.dashboard.session_filter import SESSION_COLUMNS, FilterParams, SessionFilter
from tokenpak.proxy.cache_invalidator import (
    CacheInvalidatorEvent,
    _write_cache_invalidator_events,
)

PROC_FDS = Path("/proc/self/fd")


def _db_fds(db: Path) -> int:
    try:
        entries = list(PROC_FDS.iterdir())
    except (FileNotFoundError, PermissionError) as exc:
        pytest.skip(f"cannot list {PROC_FDS}: {exc}")
    count = 0
    for entry in entries:
        try:
            count += entry.readlink() == db
        except FileNotFoundError:
            # The directory enumeration descriptor is already closed.
            pass
    return count


@pytest.fixture
def monitor_db(tmp_path):
    db = (tmp_path / "monitor.db").resolve()
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute(f"CREATE TABLE requests ({', '.join(SESSION_COLUMNS)})")
        writer.execute("INSERT INTO requests (id, model) VALUES (1, 'synthetic')")
        writer.execute(
            "CREATE TABLE cache_invalidator_events (request_id, session_id, timestamp, "
            "event_type CHECK(event_type = 'tools_changed'), before_value, after_value)"
        )
        writer.commit()
        yield db, writer


@pytest.fixture
def connections(monkeypatch):
    connect = sqlite3.connect
    opened = []

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        # Keep real connections alive so collection cannot hide a missing close.
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    yield opened
    for conn in opened:
        conn.close()


@pytest.mark.parametrize("operation", ["query", "distinct_models", "invalidator_write_failure"])
@pytest.mark.parametrize(
    "check_descriptors",
    [
        pytest.param(False, id="closed"),
        pytest.param(
            True,
            id="descriptors",
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="requires Linux /proc/self/fd"
            ),
        ),
    ],
)
def test_monitor_db_connection_cleanup(monitor_db, connections, operation, check_descriptors):
    db, writer = monitor_db
    sessions = SessionFilter(db)
    if check_descriptors:
        assert _db_fds(db) == 1

    for _ in range(5):
        if operation == "query":
            result = sessions.query(FilterParams(model="synthetic"))
            assert result["total"] == 1
            assert [row["id"] for row in result["sessions"]] == [1]
        elif operation == "distinct_models":
            assert sessions.distinct_models() == ["synthetic"]
        else:
            events = [
                CacheInvalidatorEvent("tools_changed", "before", "after"),
                CacheInvalidatorEvent("system_changed", "before", "after"),
            ]
            # The first insert succeeds and the second violates the CHECK.
            _write_cache_invalidator_events(str(db), 1, "synthetic", events)
            assert writer.execute("SELECT COUNT(*) FROM cache_invalidator_events").fetchone() == (
                0,
            )

    assert len(connections) == 5
    if check_descriptors:
        # SQLite may retain a descriptor for reuse while the writer is open.
        assert _db_fds(db) <= 2
    else:
        for conn in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                conn.execute("SELECT 1")


def test_metrics_dashboard_closes_connection_after_failed_query(tmp_path, connections, caplog):
    from types import SimpleNamespace

    from tokenpak.proxy.server import _ProxyHandler

    db = tmp_path / "monitor.db"
    # The empty database has no requests table, so the first query fails.
    db.touch()
    handler = SimpleNamespace(
        _ps=SimpleNamespace(
            monitor=SimpleNamespace(db_path=db, get_stats=lambda **kwargs: {"requests": 1})
        ),
        path="/metrics/dashboard",
        _send_json=lambda payload: responses.append(payload),
    )
    responses = []

    _ProxyHandler._handle_metrics_dashboard(handler)

    assert "no such table: requests" in caplog.text
    assert responses[0]["sessions"] == []
    assert responses[0]["window_24h"]["requests"] == 1
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connections[0].execute("SELECT 1")
