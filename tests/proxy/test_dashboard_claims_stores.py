# SPDX-License-Identifier: Apache-2.0
"""What the dashboard answers say when a store is missing, empty, locked, damaged or large.

A store that cannot be read is not an empty store. So the answer says that it does not
know, and it gives no zero. One damaged record does not hide the others, and a count that
is not complete says so.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.proxy.test_dashboard_claims import HOUR, _requests
from tests.proxy.test_dashboard_new_routes import _fake_handler, _get, _make_server
from tokenpak.core import config_loader
from tokenpak.core._ledger_time import request_epoch
from tokenpak.proxy import _dashboard_access, _dashboard_summary, config, reroute
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.tokenpak_guard.audit import _ensure_schema

SUMMARY = "/v1/dashboard/summary?hours="
GUARD = "/v1/guard/summary?hours="
SCAN = "/v1/reroute/scan?hours="
SESSIONS = "/metrics/dashboard"

# The page waits 9 seconds for an answer (FETCH_TIMEOUT_MS). It asks for the summary
# every 10 seconds, so that one must take much less.
PAGE_WAITS = 9.0


@contextmanager
def _locked(path):
    """Another program holds the database, so that nobody else can read it."""
    with closing(sqlite3.connect(str(path), isolation_level=None)) as conn:
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        yield


@pytest.fixture
def server(tmp_path):
    """A proxy with an empty ledger that nobody has open."""
    ps = _make_server(tmp_path)
    assert ps.monitor.stop(timeout=5)
    return ps


def _unreadable(ps, tmp_path, state):
    """Make the ledger of *ps* damaged, or give the block in which it is locked."""
    if state == "locked":
        return _locked(ps.monitor.db_path)
    path = tmp_path / "damaged.db"
    path.write_bytes(b"no database " * 100)
    ps.monitor.db_path = str(path)
    return nullcontext()


def _sessions(ps, hours="24"):
    """The answer with the top sessions, also of a server that knows no window for them."""
    handler = _fake_handler(ps, f"{SESSIONS}?hours={hours}")
    proxy_server._ProxyHandler.do_GET(handler)
    if handler._status == 404:
        return _get(ps, SESSIONS)
    assert handler._status == 200
    return json.loads(handler.wfile.getvalue().decode())


# ── a. Retry-boundary failure records ────────────────────────────────────────


@pytest.fixture
def records(tmp_path, monkeypatch):
    """Write a record, or another file, into the folder of the records."""
    folder = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(folder))

    def write(name, created_at=None, *, text=None, changed=None):
        folder.mkdir(exist_ok=True)
        path = folder / name
        if text is None:
            text = json.dumps({"request_id": path.stem, "created_at": created_at})
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        if changed is not None:
            os.utime(path, (changed, changed))
        return path

    return write


def _failed_sends(ps, hours="24"):
    return _get(ps, SUMMARY + hours)["failed_sends"]


@pytest.mark.parametrize("hours", ["24", "all"])
def test_no_folder_and_an_empty_one_have_no_records(server, records, tmp_path, hours):
    assert _failed_sends(server, hours) == {"retry_boundary_records": 0, "complete": True}
    assert not (tmp_path / "recovery").exists()
    (tmp_path / "recovery").mkdir()
    assert _failed_sends(server, hours) == {"retry_boundary_records": 0, "complete": True}


@pytest.mark.parametrize("hours", ["24", "all"])
def test_a_folder_that_cannot_be_read_is_not_zero_records(server, records, tmp_path, hours):
    (tmp_path / "recovery").write_text("a file, and no folder", encoding="utf-8")
    answer = _get(server, SUMMARY + hours)
    assert answer["failed_sends"] == {"retry_boundary_records": None, "complete": False}
    assert answer["window"]["available"] is True


@pytest.mark.parametrize(
    "text",
    [
        *(
            pytest.param(json.dumps({"created_at": value}), id=name)
            for name, value in {
                "null": None,
                "text": "2026-12-31",
                "bool": True,
                "NaN": float("nan"),
                "infinity": float("inf"),
                "negative": -1,
                "huge": 10**400,
                "list": [1],
            }.items()
        ),
        pytest.param("{}", id="missing"),
        pytest.param("[1]", id="no object"),
        pytest.param('{"created_at": 1', id="cut off"),
        pytest.param("", id="empty"),
        pytest.param(b'{"created_at": \xff\xfe}', id="no text"),
        pytest.param("[" * 100_000, id="deep"),
    ],
)
def test_a_damaged_record_hides_no_other_and_is_not_ignored(server, records, text):
    records("good.json", time.time())
    records("damaged.json", text=text)
    assert _failed_sends(server) == {"retry_boundary_records": 1, "complete": False}


def test_a_name_and_a_field_with_a_lone_surrogate(server, records):
    text = json.dumps({"request_id": "\ud800", "created_at": time.time()})
    assert "\\ud800" in text
    records("good.json", text=text)
    assert _failed_sends(server) == {"retry_boundary_records": 1, "complete": True}


@pytest.mark.parametrize("hours", ["24", "all"])
def test_only_records_count(server, records, tmp_path, hours):
    records("good.json", time.time())
    records("tmp1234", text='{"created_at": 1}')  # The writer stopped before the rename.
    (tmp_path / "recovery" / "folder.json").mkdir()
    assert _failed_sends(server, hours) == {"retry_boundary_records": 1, "complete": True}


def test_the_time_of_the_failure_counts_and_not_that_of_the_file(server, records):
    """`tokenpak cleanup --recovery-record` writes an old record again."""
    now = time.time()
    records("old.json", now - 48 * HOUR, changed=now)
    records("new.json", now - 2 * HOUR, changed=now - 2 * HOUR)
    assert _failed_sends(server) == {"retry_boundary_records": 1, "complete": True}


def test_a_damaged_file_from_before_the_window_changes_nothing(server, records):
    """No record is newer than its file. So the proxy does not open the old ones."""
    now = time.time()
    records("good.json", now)
    records("old.json", text="damaged", changed=now - 48 * HOUR)
    assert _failed_sends(server) == {"retry_boundary_records": 1, "complete": True}


def test_a_record_that_is_too_large_or_gone_is_not_ignored(server, records, tmp_path):
    record = {"created_at": time.time(), "more": "x" * 1_100_000}
    records("large.json", text=json.dumps(record))
    assert _failed_sends(server) == {"retry_boundary_records": 0, "complete": False}
    with os.scandir(tmp_path / "recovery") as entries:
        (entry,) = entries
    os.remove(entry.path)
    assert _dashboard_summary._failed_since(entry, 0.0) is None


def test_the_count_stops_when_its_time_is_over(server, records, monkeypatch):
    records("good.json", time.time())
    monkeypatch.setattr(_dashboard_summary, "_SECONDS_FOR_RECORDS", -1.0)
    assert _failed_sends(server) == {"retry_boundary_records": 0, "complete": False}
    # Without a window no file is opened, so all of them count.
    assert _failed_sends(server, "all") == {"retry_boundary_records": 1, "complete": True}


def test_many_records_do_not_stop_the_summary(server, records):
    """On Windows the first read of a new file can take milliseconds."""
    now = time.time()
    for number in range(1_500):
        records(f"r{number}.json", now)
    start = time.perf_counter()
    found = _failed_sends(server)
    assert time.perf_counter() - start < 5
    count = found["retry_boundary_records"]
    assert count == 1_500 or (0 <= count < 1_500 and found["complete"] is False)


# ── b. Cost ──────────────────────────────────────────────────────────────────


def test_a_window_without_requests_has_no_subscription_use(server):
    _requests(
        server.monitor.db_path,
        [(500, "s", 3.0, {"cost_basis": "subscription_billed_cost_unknown"})],
    )
    window = _get(server, SUMMARY + "24")["window"]
    assert (window["requests"], window["spend_usd"], window["subscription_usd"]) == (0, 0.0, 0.0)


def test_a_ledger_that_does_not_say_what_is_subscription_use(server):
    """An older ledger has no such column. That is unknown, and not zero."""
    path = server.monitor.db_path
    _requests(path, [(1, "s", 3.0, {})])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ALTER TABLE requests DROP COLUMN cost_basis")
    window = _get(server, SUMMARY + "24")["window"]
    assert window["spend_usd"] == 3.0
    assert window["subscription_usd"] is None


@pytest.mark.parametrize("basis", [None, "", "route_cost_unknown", "other", 7])
def test_another_basis_is_not_subscription_use(server, basis):
    rows = [(1, "s", 3.0, {"cost_basis": "subscription_billed_cost_unknown"})]
    _requests(server.monitor.db_path, [*rows, (1, "s", 5.0, {"cost_basis": basis})])
    window = _get(server, SUMMARY + "24")["window"]
    assert (window["spend_usd"], window["subscription_usd"]) == (8.0, 3.0)


# ── e. Guard ─────────────────────────────────────────────────────────────────


@pytest.fixture
def audit(tmp_path, monkeypatch):
    """The path of the audit store that the guard and the dashboard use."""
    path, settings = tmp_path / "guard.db", tmp_path / "config.yaml"
    text = f"tokenpak_guard: {{audit_db_path: {json.dumps(str(path))}}}\n"
    settings.write_text(text, encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(settings))
    monkeypatch.setattr(config_loader, "_config", None)
    config_loader.load_config()
    return path


def _events(path, *events) -> None:
    """Rows of the audit store: hours ago and type. No writer keeps the file open."""
    with closing(sqlite3.connect(path)) as conn, conn:
        _ensure_schema(conn)
        conn.executemany(
            "INSERT INTO spend_guard_audit (ts, session_id, event_type) VALUES (?, 's', ?)",
            [(time.time() - hours * HOUR, event) for hours, event in events],
        )


@pytest.mark.parametrize("state", ["damaged", "locked"])
def test_guard_events_that_cannot_be_read_are_not_zero_events(server, audit, state):
    if state == "damaged":
        audit.write_bytes(b"no database " * 100)
    else:
        _events(audit, (1, "block"))
    with _locked(audit) if state == "locked" else nullcontext():
        answer = _get(server, GUARD + "24")
    assert answer["audit_available"] is False
    assert set(answer["counts"].values()) == {None} and answer["recent_events"] == []


def test_each_event_has_its_count(server, audit):
    kinds = {
        "blocks": ["block"],
        "hard_blocks": ["hard_block"],
        "limit_blocks": ["rolling_cap_block", "reservation_block", "limit_unmeasurable"],
        "warns": ["warn"],
        "approvals": ["approve_yes", "tip_bypass", "replay"],
        "cancels": ["cancel", "cancel_no"],
        "total": ["estimate", "reroute_pause"],
    }
    events = [event for names in kinds.values() for event in names]
    _events(audit, *((1, event) for event in events), (48, "block"))
    counts = _get(server, GUARD + "24")["counts"]
    assert counts == {**{kind: len(names) for kind, names in kinds.items()}, "total": len(events)}


@pytest.mark.parametrize("state", ["missing", "no table", "nothing in the window"])
def test_a_guard_without_events_has_zero_events(server, audit, state):
    if state == "no table":
        with closing(sqlite3.connect(audit)) as conn, conn:
            conn.execute("CREATE TABLE other (x)")
    elif state != "missing":
        _events(audit, (48, "block"))
    answer = _get(server, GUARD + "24")
    assert answer.get("audit_available", True) is True
    assert set(answer["counts"].values()) == {0} and answer["recent_events"] == []
    assert audit.exists() is (state != "missing")


@pytest.mark.parametrize("column", ["event_type", "session_id", "reason"])
def test_a_damaged_guard_event_does_not_hide_the_counts(server, audit, column):
    """The bytes are those of a lone surrogate, which is no text in UTF-8."""
    _events(audit, *[(1, "block")] * 3, (0, "warn"))
    with closing(sqlite3.connect(audit)) as conn, conn:
        change = f"UPDATE spend_guard_audit SET {column} = CAST(X'EDA080' AS TEXT)"
        conn.execute(f"{change} WHERE event_type = 'warn'")
    counts = _get(server, GUARD + "24")["counts"]
    assert (counts["blocks"], counts["total"]) == (3, 4)


# ── f. Reroute ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("hours", ["24", "all"])
@pytest.mark.parametrize("state", ["damaged", "locked"])
def test_a_ledger_that_cannot_be_read_is_no_scan(server, tmp_path, state, hours):
    _requests(server.monitor.db_path, [(1, "s", 0.1, {"input_tokens": 90_000})])
    with _unreadable(server, tmp_path, state):
        answer = _get(server, SCAN + hours)
    assert answer["scan"]["available"] is False


def test_a_ledger_that_cannot_be_opened_is_no_scan(server, monkeypatch):
    """The file has no read permission, for example."""

    def refused(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(reroute, "connect_readonly", refused)
    scan = _get(server, SCAN + "24")["scan"]
    assert (scan["available"], scan["complete"]) == (False, False)


def test_a_ledger_without_sessions_cannot_be_scanned(server):
    with closing(sqlite3.connect(server.monitor.db_path)) as conn, conn:
        conn.execute("DROP TABLE requests")
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
    assert _get(server, SCAN + "24")["scan"]["available"] is False


@pytest.mark.parametrize("hours", ["24", "all"])
def test_no_ledger_and_an_empty_one_have_zero_sessions(server, tmp_path, hours):
    for path in (server.monitor.db_path, str(tmp_path / "none.db")):
        server.monitor.db_path = path
        scan = _get(server, SCAN + hours)["scan"]
        assert scan.get("available", True) is True and scan.get("complete", True) is True
        assert (scan["sessions_scanned"], scan["reroute_candidates"]) == (0, 0)
    assert not (tmp_path / "none.db").exists()


@pytest.mark.parametrize(("requests", "complete"), [(2, True), (3, True), (4, False)])
def test_only_a_scan_that_leaves_requests_out_is_not_complete(
    server, monkeypatch, requests, complete
):
    monkeypatch.setattr(reroute, "_SCANNED_REQUESTS", 3)
    rows = [(100 - number, f"s{number}", 0.1, {}) for number in range(requests)]
    _requests(server.monitor.db_path, rows)
    scan = _get(server, SCAN + "all")["scan"]
    assert (scan["complete"], scan["sessions_scanned"]) == (complete, min(requests, 3))
    if not complete:
        age = time.time() - request_epoch(scan["scanned_from"])
        assert age == pytest.approx(99 * HOUR, abs=60)


def test_a_scan_that_starts_without_a_time_does_not_know_its_period(server, monkeypatch):
    monkeypatch.setattr(reroute, "_SCANNED_REQUESTS", 1)
    with closing(sqlite3.connect(server.monitor.db_path)) as conn, conn:
        conn.execute("DROP TABLE requests")
        columns = "id INTEGER PRIMARY KEY, session_id TEXT, model TEXT, input_tokens INTEGER"
        conn.execute(f"CREATE TABLE requests ({columns})")
        conn.execute("INSERT INTO requests (session_id) VALUES ('a'), ('b')")
    scan = _get(server, SCAN + "all")["scan"]
    assert (scan["complete"], scan["scanned_from"], scan["sessions_scanned"]) == (False, None, 1)


# ── g. Top Sessions ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["damaged", "locked"])
def test_sessions_that_cannot_be_read_are_not_an_empty_list(server, tmp_path, monkeypatch, state):
    """A second wait for a locked ledger would take longer than the page waits."""
    _requests(server.monitor.db_path, [(1, "s", 0.1, {})])
    asked = []
    monkeypatch.setattr(server.monitor, "get_stats", lambda **window: asked.append(window) or {})
    with _unreadable(server, tmp_path, state):
        answer = _sessions(server)
    assert (answer["sessions"], answer["sessions_available"]) == ([], False)
    assert len(asked) == (state != "locked") == answer["window_24h"]["available"]


def test_without_a_window_the_sessions_are_those_of_all_time(server):
    """Another program can use this address as it was."""
    _requests(server.monitor.db_path, [(500, "old", 2.0, {}), (1, "new", 1.0, {})])
    answer = _get(server, SESSIONS)
    assert [row["session_id"] for row in answer["sessions"]] == ["old", "new"]
    assert answer["window_hours"] is None


def test_a_window_without_requests_has_no_sessions(server):
    _requests(server.monitor.db_path, [(500, "old", 0.1, {})])
    answer = _sessions(server)
    assert (answer["sessions"], answer["sessions_available"]) == ([], True)


def test_the_sessions_make_no_ledger(server, tmp_path):
    """An empty file in its place would be a ledger that cannot be read."""
    path = tmp_path / "none.db"
    server.monitor = SimpleNamespace(db_path=str(path))
    answer = _sessions(server)
    assert not path.exists()
    assert (answer["sessions"], answer["sessions_available"]) == ([], True)


@pytest.mark.parametrize("value", ["no number", float("inf"), float("-inf"), b"\xff", -5])
def test_one_damaged_latency_hides_no_session(server, value):
    rows = [(1, "good", 1.0, {"latency_ms": 40}), (1, "damaged", 2.0, {"latency_ms": value})]
    _requests(server.monitor.db_path, rows)
    sessions = {row["session_id"]: row for row in _sessions(server)["sessions"]}
    assert set(sessions) == {"good", "damaged"}
    assert sessions["good"]["latency_p50"] == 40


def test_a_session_name_that_is_no_text_hides_no_other(server):
    """The bytes are those of a lone surrogate, which is no text in UTF-8."""
    path = server.monitor.db_path
    _requests(path, [(1, "good", 1.0, {}), (1, "damaged", 2.0, {})])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE requests SET session_id = CAST(X'EDA080' AS TEXT) WHERE session_id = 'damaged'"
        )
    answer = _sessions(server)
    assert "good" in {row["session_id"] for row in answer["sessions"]}


def test_a_cost_that_nobody_can_count_is_not_zero(server):
    rows = [(1, "good", 1.0, {}), (1, "damaged", float("inf"), {})]
    _requests(server.monitor.db_path, rows)
    costs = {row["session_id"]: row["cost"] for row in _sessions(server)["sessions"]}
    assert costs == {"good": 1.0, "damaged": None}


def test_the_sessions_of_a_window_need_the_access_token(monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_AUTH_ENABLED", True)
    refused = _dashboard_access.refusal(
        SESSIONS + "?hours=24", {"Origin": "http://example.invalid"}
    )
    assert refused is not None and refused.status in (401, 503)


# ── Very large stores ────────────────────────────────────────────────────────

MANY = 120_000


@pytest.fixture(scope="module")
def large(tmp_path_factory):
    """A ledger and an audit store with many rows. The first and last request are alone."""
    folder = tmp_path_factory.mktemp("large")
    path, events = folder / "monitor.db", folder / "guard.db"
    assert Monitor(db_path=str(path)).stop(timeout=5)
    now = datetime.now()
    start = now - timedelta(days=60)

    def rows():
        yield (start.isoformat(), "first", 0.01, 190_000)
        for number in range(1, MANY - 1):
            when = start + timedelta(days=59) * (number / MANY)
            yield (when.isoformat(), f"s{number % 100}", 0.01, 90_000)
        yield (now.isoformat(), "last", 9_999.0, 190_000)

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, model, session_id, estimated_cost, input_tokens,"
            " latency_ms, status_code) VALUES (?, 'claude-sonnet-4-6', ?, ?, ?, 50, 200)",
            rows(),
        )
    _events(events, (60 * 24, "block"), *[(1, "warn")] * MANY)
    return path, events


def _timed(read, ps, address):
    start = time.perf_counter()
    answer = read(ps, address)
    assert time.perf_counter() - start < PAGE_WAITS, address
    return answer


@pytest.fixture
def large_server(large, audit, tmp_path):
    ps = _make_server(tmp_path)
    ps.monitor.db_path = str(large[0])
    text = f"tokenpak_guard: {{audit_db_path: {json.dumps(str(large[1]))}}}\n"
    audit.with_name("config.yaml").write_text(text, encoding="utf-8")
    config_loader._config = None
    config_loader.load_config()
    return ps


def test_the_guard_counts_every_event_of_a_large_store(large_server):
    counts = _timed(_get, large_server, GUARD + "all")["counts"]
    assert (counts["blocks"], counts["warns"], counts["total"]) == (1, MANY, MANY + 1)
    assert len(_get(large_server, GUARD + "all")["recent_events"]) == 20


def test_a_scan_of_a_large_ledger_has_the_newest_session_and_its_period(large_server):
    scan = _timed(_get, large_server, SCAN + "all")["scan"]
    names = {session["session_id"] for session in scan["sessions"]}
    assert "last" in names
    if "first" not in names:
        assert scan["complete"] is False
        assert request_epoch(scan["scanned_from"]) is not None


@pytest.mark.parametrize("hours", ["24", "all"])
def test_the_most_expensive_session_of_a_large_ledger(large_server, hours):
    sessions = _timed(_sessions, large_server, hours)["sessions"]
    assert "last" in {session["session_id"] for session in sessions}


@pytest.mark.parametrize("hours", ["24", "all"])
def test_the_summary_of_a_large_ledger(large_server, hours):
    window = _timed(_get, large_server, SUMMARY + hours)["window"]
    assert window["requests"] == (MANY if hours == "all" else 1)
