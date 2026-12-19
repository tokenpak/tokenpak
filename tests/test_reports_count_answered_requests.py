# SPDX-License-Identifier: Apache-2.0
"""A report of usage is the same with and without requests that the provider refused."""

from __future__ import annotations

import contextlib
import io
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from tokenpak.cli import _impl
from tokenpak.cli.commands import cost, optimize, status
from tokenpak.core._ledger_rows import answered_only
from tokenpak.proxy import server
from tokenpak.proxy.cache_stats import _get_cache_stats_by_window
from tokenpak.proxy.monitor import Monitor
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


def ledger(folder, rows):
    folder.mkdir()
    monitor = Monitor(str(folder / "monitor.db"))
    stamp = (datetime.now() - timedelta(seconds=5)).isoformat()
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
    assert "3000ms (db)" in out.getvalue() or "3500ms (db)" in out.getvalue()
    return out.getvalue()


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
    "optimize repeats": lambda m: optimize._analyze_redundancy(),
    "status": lambda m: status._calculate_fleet_savings(str(m.db_path)),
    "status of a day": lambda m: status._calculate_fleet_savings(str(m.db_path), "24h"),
    "status on the screen": screen,
    "status lanes": lambda m: status._query_tip_cache_attribution(str(m.db_path)),
    "status lanes of a day": lambda m: status._query_tip_cache_attribution(str(m.db_path), days=1),
    "status by source": lambda m: [
        tuple(row) for row in status._query_breakdown(str(m.db_path), status._SOURCE_CASE)
    ],
    "cache": lambda m: _get_cache_stats_by_window(24, str(m.db_path)),
    "proxy stats": lambda m: m.get_stats(24),
    "proxy models": lambda m: m.get_by_model(),
    "proxy savings": lambda m: m.get_savings_report(),
    "proxy savings since": lambda m: m.get_savings_report("2020-01-01"),
    "metrics": lambda m: PrometheusRegistry({}, m)._query_tokens_by_model(),
    "savings by rates": lambda m: calculate_fleet_savings(str(m.db_path)),
    "savings by rates of a day": lambda m: calculate_fleet_savings(str(m.db_path), "24h"),
    "dashboard": dashboard,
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
            assert not result.get("error")
        assert result
        results.append(repr(result).replace(repr(path), ""))
    assert results[0] == results[1]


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
