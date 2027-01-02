# SPDX-License-Identifier: Apache-2.0
"""A report of usage is the same with and without requests that the provider refused."""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from tokenpak.cli import _impl, fleet
from tokenpak.cli.commands import cost, models, optimize, status
from tokenpak.core import _ledger_rows
from tokenpak.core._ledger_rows import answered_only, is_answered
from tokenpak.proxy import _dashboard_summary, _monitor_usage, app_endpoints, server
from tokenpak.proxy.cache_audit import run_cache_audit
from tokenpak.proxy.cache_stats import _get_cache_stats_by_window
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry import query_dsl
from tokenpak.telemetry.metrics.prometheus import PrometheusRegistry
from tokenpak.telemetry.pricing_rates import calculate_fleet_savings

#: model, input, output, cache read, compressed, cost, latency, status
ANSWERED = [
    ("claude-opus-5", 10_000, 200, 8_000, 500, 0.02, 4_000, 200),
    ("claude-opus-5", 12_000, 300, 0, 0, 0.07, 6_000, 200),
    ("gpt-5.4", 5_000, 100, 4_000, 0, 0.01, 2_000, 201),
    ("gpt-5.4", 5_000, 100, 4_000, 0, 0.01, 2_000, 200),
]
REFUSED = [
    ("claude-opus-5", 90_000, 0, 0, 7_000, 0.0, 103_000, 429),
    ("claude-opus-5", 90_000, 0, 0, 7_000, 0.0, 103_000, 429),
    ("gpt-5.4", 70_000, 0, 0, 900, 0.0, 60_000, 529),
    ("only-refused", 1_000, 0, 0, 0, 0.0, 50, 400),
    # The same numbers as an answered request, with a connection that broke.
    ("claude-opus-5", 10_000, 200, 8_000, 0, 0.0, 90_000, 0),
    ("gpt-5.4", 5_000, 100, 4_000, 0, 0.0, 90_000, 502),
]


def ledger(folder, rows, age=timedelta(seconds=5)):
    folder.mkdir(exist_ok=True)
    monitor = Monitor(str(folder / "monitor.db"))
    stamp = (datetime.now() - age).isoformat()
    with closing(sqlite3.connect(monitor.db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, session_id, endpoint, cache_origin, model, "
            "input_tokens, output_tokens, cache_read_tokens, compressed_tokens, estimated_cost, "
            "latency_ms, status_code) VALUES (?, 's', 'https://api.openai.com', 'proxy', "
            "?, ?, ?, ?, ?, ?, ?, ?)",
            [(stamp, *row) for row in rows],
        )
    return monitor


def dashboard(monitor):
    sent = []
    handler = SimpleNamespace(
        _ps=SimpleNamespace(monitor=monitor),
        path="/metrics/dashboard",
        _send_json=lambda body, *a, **k: sent.append(body),
    )
    server._ProxyHandler._handle_metrics_dashboard(handler)
    assert sent[0]["sessions"] and sent[0]["window_24h"]["available"]
    return sent[0]


def screen(monitor):
    """The text of ``tokenpak status`` while the proxy does not run."""
    no_proxy = mock.patch("urllib.request.urlopen", side_effect=OSError("no proxy in this test"))
    with no_proxy, contextlib.redirect_stdout(io.StringIO()) as out:
        status.run(no_meme=True, db_path=str(monitor.db_path))
    lines = out.getvalue().splitlines()
    assert any("3500ms (last hour)" in line for line in lines)
    return [line for line in lines if "Refused by provider" not in line]


def opened(query):
    def run(monitor):
        with closing(sqlite3.connect(monitor.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return query(conn)

    return run


REPORTS = {
    "cost": lambda m: cost.query_summary("today"),
    "cost of a model": lambda m: cost.query_summary("today", "claude-opus-5"),
    "cost by model": lambda m: cost.query_by_model("today"),
    "cost by agent": lambda m: cost.query_by_agent("today"),
    "agent table": opened(lambda conn: _impl._query_live_fallback(conn, 7)),
    "optimize model": lambda m: optimize._analyze_model({}),
    "status": lambda m: status._calculate_fleet_savings(str(m.db_path)),
    "status of a day": lambda m: status._calculate_fleet_savings(str(m.db_path), "24h"),
    "status on the screen": screen,
    "status lanes": lambda m: status._query_tip_cache_attribution(str(m.db_path)),
    "status lanes of a day": lambda m: status._query_tip_cache_attribution(str(m.db_path), days=1),
    "status by source": lambda m: status._query_breakdown(str(m.db_path), status._SOURCE_CASE),
    "cache": lambda m: _get_cache_stats_by_window(24, str(m.db_path)),
    "proxy stats": lambda m: m.get_stats(24),
    "proxy models": lambda m: m.get_by_model(),
    "proxy savings": lambda m: m.get_savings_report(),
    "proxy savings since": lambda m: m.get_savings_report("2020-01-01"),
    "metrics": lambda m: PrometheusRegistry({}, m)._query_tokens_by_model(),
    "savings by rates": lambda m: calculate_fleet_savings(str(m.db_path)),
    "savings by rates of a day": lambda m: calculate_fleet_savings(str(m.db_path), "24h"),
    "dashboard": dashboard,
    "models": lambda m: models._aggregate(Path(m.db_path), ""),
    "cache audit": lambda m: {**run_cache_audit(m.db_path), "db_path": None},
    "usage costs": lambda m: query_dsl.get_cost_summary(m.db_path),
    "usage models": lambda m: query_dsl.get_model_usage(m.db_path),
    "usage savings": lambda m: query_dsl.get_savings_report(m.db_path),
    "usage compression": lambda m: query_dsl.get_model_compression_breakdown(m.db_path),
    "usage trend": lambda m: query_dsl.get_daily_trend(m.db_path),
}


@pytest.mark.parametrize("name", REPORTS)
def test_a_refused_request_changes_no_report(name, tmp_path, monkeypatch):
    results = []
    for folder, rows in (("a", ANSWERED), ("b", [*REFUSED, *ANSWERED, *REFUSED])):
        monitor = ledger(tmp_path / folder, rows)
        path = str(monitor.db_path)
        monkeypatch.setattr(cost, "_monitor_db", lambda path=path: path)
        monkeypatch.setattr(optimize, "_monitor_db", lambda path=path: path)
        result = REPORTS[name](monitor)
        if isinstance(result, dict):
            assert result.pop("db_rows", len(rows)) == len(rows)  # it counts the whole table
            result.pop("refused_requests", None)
            assert not result.get("error")
        assert result
        results.append(repr(result).replace(repr(path), ""))
    assert results[0] == results[1]


def screen_text(monitor, command, stats=None):
    """What a command prints when the proxy does not run, or answers with these counters."""
    answers = {"/stats": stats, "/health": stats and {"status": "ok"}}

    def fetch(url, timeout=5):
        return next((value for end, value in answers.items() if url.endswith(end)), None)

    with (
        mock.patch.object(status, "_fetch", fetch),
        mock.patch("urllib.request.urlopen", side_effect=OSError("no proxy in this test")),
        contextlib.redirect_stdout(io.StringIO()) as out,
    ):
        command(db_path=str(monitor.db_path))
    return out.getvalue()


def test_the_status_screen_shows_how_many_requests_were_refused(tmp_path):
    monitor = ledger(tmp_path / "a", [*ANSWERED, *REFUSED])
    text = screen_text(monitor, partial(status.run, no_meme=True))
    assert re.search(r"Requests +4\n +Refused by provider +6 +not counted as usage", text)

    live = {name: 1_000 for name in ("input_tokens", "sent_input_tokens", "output_tokens")}
    live |= {"requests": 5, "refused_requests": 3, "start_time": 0}
    text = screen_text(monitor, partial(status.run, no_meme=True), {"session": live})
    assert re.search(r"Requests +2\n +Refused by provider +3 ", text)
    text = screen_text(monitor, partial(status._run_minimal, no_meme=True), {"session": live})
    assert "| 2 reqs, 3 refused |" in text
    del live["refused_requests"]  # an older proxy
    text = screen_text(monitor, partial(status._run_minimal, no_meme=True), {"session": live})
    assert "| 5 reqs |" in text


@pytest.mark.parametrize(
    "command",
    [
        partial(status.run, no_meme=True),
        partial(status._run_minimal, no_meme=True),
        status._run_by_source,
        status._run_by_provider,
    ],
    ids=["status", "minimal", "by source", "by provider"],
)
def test_a_history_with_only_refused_requests_says_so(tmp_path, command):
    """Not "no traffic": the client does reach the proxy."""
    text = screen_text(ledger(tmp_path / "a", REFUSED), command)
    minimal = getattr(command, "func", None) is status._run_minimal
    refused = "no usage, 6 refused" if minimal else "The provider refused all 6 requests"
    assert refused in text
    assert "no traffic" not in text and "No data available" not in text
    live = {"requests": 6, "refused_requests": 6, "start_time": 0}
    if getattr(command, "func", None) is status.run:
        text = screen_text(ledger(tmp_path / "b", REFUSED), command, {"session": live})
        assert "The provider refused all 6 requests" in text and "no traffic" not in text
    text = screen_text(ledger(tmp_path / "c", []), command)
    assert "refused" not in text


def test_the_number_of_refused_requests_is_for_the_same_days(tmp_path):
    monitor = ledger(tmp_path / "a", [*ANSWERED, *REFUSED])
    ledger(tmp_path / "a", REFUSED[:2], age=timedelta(days=10))
    for days, refused in ((1, 6), (30, 8)):
        text = screen_text(monitor, partial(status.run, no_meme=True, days=days))
        assert re.search(rf"Refused by provider +{refused} ", text), text


def test_a_restart_with_only_refused_requests_keeps_the_history_on_the_screen(tmp_path):
    live = {"requests": 3, "refused_requests": 3, "start_time": 0}
    monitor = ledger(tmp_path / "a", ANSWERED)
    text = screen_text(monitor, partial(status.run, no_meme=True), {"session": live})
    assert "The provider refused all 3 requests" in text
    assert re.search(r"Requests +0\n +Refused by provider +3 ", text)
    assert "Models (all time)" in text and "claude-opus-5" in text
    assert "Total saved" not in text


def test_the_dashboard_queries_have_the_shared_condition():
    """The sessions and their latency take their rows from one text with the shared rule."""
    assert "SELECT" not in inspect.getsource(server._ProxyHandler._handle_metrics_dashboard)
    source = inspect.getsource(_dashboard_summary.top_sessions)
    assert _dashboard_summary.ANSWERED is _ledger_rows.ANSWERED
    assert source.count("FROM requests") == 1 == source.count("{ANSWERED}")
    assert source.count("{usage}") == 2 == source.count("SELECT ")


def test_the_session_info_names_the_refused_requests(monkeypatch):
    session = {"requests": 5, "refused_requests": 3, "input_tokens": 10}
    handler = SimpleNamespace(server=SimpleNamespace(proxy_server=SimpleNamespace(session=session)))
    sent = []
    monkeypatch.setattr(app_endpoints, "_send_json", lambda _, code, body: sent.append(body))
    app_endpoints._handle_session_info_get(handler)
    assert (sent[0]["session"]["requests"], sent[0]["session"]["refused_requests"]) == (5, 3)


def test_other_readers_of_the_counters_leave_refused_requests_out(monkeypatch):
    session = {"session_requests": 5, "refused_requests": 3, "total_cost": 0.2, "tokens_raw": 10}
    monkeypatch.setattr(optimize, "_monitor_db", lambda: "missing.db")
    assert optimize._analyze_model(session)["cost_per_request"] == 0.1
    # No answered request: there is no cost per request.
    assert optimize._analyze_model({**session, "refused_requests": 5})["cost_per_request"] is None

    answers = {"/stats/session": session, "/health": {"status": "ok"}, "/degradation": None}
    monkeypatch.setattr(status, "_fetch", lambda url, **_: answers["/" + url.split("/", 3)[3]])
    with contextlib.redirect_stdout(io.StringIO()) as out:
        status.run_full(minimal=True)
    assert "| 2 req |" in out.getvalue()

    answers = {"/health": {}, "/stats": {"session": {"requests": 5, "refused_requests": 3}}}
    machine = fleet.FleetMachine("here", "127.0.0.1", 1)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda url, timeout: io.BytesIO(json.dumps(answers["/" + url.split("/", 3)[3]]).encode()),
    )
    assert fleet._query_machine(machine).requests == 2


def test_the_usage_reports_need_no_cost_of_zero_and_no_origin(tmp_path):
    """A refused row with a cost, in a history from before the origin of a cache hit."""
    refused = ("claude-opus-5", 90_000, 0, 0, 7_000, 9.0, 103_000, 429)
    results = []
    for folder, rows in (("a", ANSWERED), ("b", [*ANSWERED, refused])):
        monitor = ledger(tmp_path / folder, rows)
        with closing(sqlite3.connect(monitor.db_path)) as conn, conn:
            for (index,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND sql LIKE '%cache_origin%'"
            ).fetchall():
                conn.execute(f'DROP INDEX "{index}"')
            conn.execute("ALTER TABLE requests DROP COLUMN cache_origin")
        costs = query_dsl.get_cost_summary(monitor.db_path)
        savings = query_dsl.get_model_compression_breakdown(monitor.db_path)
        assert costs.total_cost and savings
        results.append((costs, savings))
    assert results[0] == results[1]


def test_a_broken_connection_is_not_a_successful_event(tmp_path):
    monitor = ledger(tmp_path / "a", [ANSWERED[0], REFUSED[0], REFUSED[-2]])
    events = query_dsl.get_recent_events(monitor.db_path)
    assert [event["error_class"] for event in events] == ["http_0", "http_429", None]


def test_a_request_without_a_status_counts_everywhere(tmp_path):
    rows = [ANSWERED[0], (*ANSWERED[1][:-1], None), REFUSED[0]]
    monitor = ledger(tmp_path / "a", rows)
    _by_model, total = models._aggregate(Path(monitor.db_path), "")
    assert (total.requests, total.cost) == (2, pytest.approx(0.09))
    assert run_cache_audit(monitor.db_path)["summary"]["requests"] == 2
    assert calculate_fleet_savings(str(monitor.db_path))["total_requests"] == 2


def test_a_subscription_has_no_cost_with_or_without_a_status():
    for state in (200, None):
        row = {"status_code": state, "estimated_cost": 0.5}
        assert _monitor_usage.estimated_cost(row) == 0.5
        row["cost_basis"] = "subscription_billed_cost_unknown"
        assert _monitor_usage.estimated_cost(row) is None
    assert _monitor_usage.estimated_cost({"status_code": 429, "estimated_cost": 0.5}) is None


@pytest.mark.parametrize("kind", ["INTEGER", "TEXT", ""])
def test_the_rule_is_the_same_for_a_row_and_for_the_database(kind):
    values = [
        None,
        0,
        199,
        200,
        201,
        204,
        299,
        299.5,
        300,
        429,
        502,
        -200,
        "200",
        "429",
        "x",
        b"200",
    ]
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"CREATE TABLE requests (status_code {kind})")
        conn.executemany("INSERT INTO requests VALUES (?)", [(value,) for value in values])
        rows = conn.execute(
            f"SELECT status_code, {answered_only(conn)} FROM requests ORDER BY rowid"
        ).fetchall()
    for value, answered in rows:
        if kind == "" and isinstance(value, str):
            continue  # SQLite does not compare a text with a number in a column without a type.
        assert is_answered(value) == bool(answered), value


def test_the_optional_columns_of_a_ledger_can_be_read():
    names = (*_monitor_usage.LIFETIME_COLUMNS, "proxy_overhead_ms", "proxy_compressed_tokens")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE requests (timestamp TEXT, model TEXT)")
        assert _monitor_usage.metadata_rows(conn, "requests", names) == ()
        for number, name in enumerate(names):
            conn.execute(f"ALTER TABLE requests ADD COLUMN {name} INTEGER DEFAULT {number}")
        conn.execute("INSERT INTO requests (timestamp, model) VALUES ('t', 'm')")
        (row,) = _monitor_usage.metadata_rows(conn, "requests", names)
        assert dict(row) == {name: number for number, name in enumerate(names)}


def test_an_error_counter_still_counts_refused_requests(tmp_path):
    monitor = ledger(tmp_path / "a", [*ANSWERED, *REFUSED])
    counted = PrometheusRegistry({}, monitor)._query_by_model_status()
    assert ("claude-opus-5", "error", 3) in counted and ("claude-opus-5", "success", 2) in counted


def test_a_history_without_a_status_counts_all_its_rows():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE requests (model TEXT)")
        conn.execute("INSERT INTO requests VALUES ('m')")
        query = "SELECT COUNT(*) FROM requests WHERE "
        assert conn.execute(query + answered_only(conn)).fetchone() == (1,)
        conn.execute("ALTER TABLE requests ADD COLUMN status_code INTEGER")
        conn.execute(
            "INSERT INTO requests VALUES ('m', 0), ('m', 199), ('m', 200), ('m', 299), ('m', 300), ('m', 429)"
        )
        assert conn.execute(query + answered_only(conn)).fetchone() == (3,)
        assert status._refused_requests(conn) == 4
        assert status._refused_requests(conn, "WHERE status_code > ?", [300]) == 1
        # Numbers in a text column, as some imports have them.
        conn.execute(
            "CREATE TABLE copy AS SELECT model, CAST(status_code AS TEXT) AS code FROM requests"
        )
        conn.execute("DROP TABLE requests")
        conn.execute("CREATE TABLE requests (model TEXT, status_code TEXT)")
        conn.execute("INSERT INTO requests SELECT model, code FROM copy")
        assert conn.execute(query + answered_only(conn)).fetchone() == (3,)
