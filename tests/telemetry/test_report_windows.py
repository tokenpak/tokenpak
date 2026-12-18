# SPDX-License-Identifier: Apache-2.0
"""Reports that combine monitor queries count the same local dates.

A request yesterday with $3 of compression savings and one today must not
produce a one-request leaderboard next to two savings observations, or API
endpoints that disagree for the same ``days`` value.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import unquote_to_bytes

import pytest

from tokenpak import _cli_core
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry import query_dsl

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL = "claude-sonnet-4-6"
# claude-sonnet-4-6 input is $3 per million tokens: this many removed tokens is $3.
SAVED_TOKENS = 1_000_000


def stamp(ago: int) -> str:
    return (date.today() - timedelta(days=ago)).isoformat() + "T12:00:00"


def seed(path: Path) -> Path:
    Monitor(db_path=str(path))
    rows = [
        (stamp(2), 1.0, 0),  # outside both windows below
        (stamp(1), 0.5, SAVED_TOKENS),  # yesterday, with $3 of savings
        (stamp(0), 0.015, 0),  # today, nothing saved
        (stamp(-1), 9.0, SAVED_TOKENS),  # a future date is never reported
    ]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, "
            "estimated_cost, compressed_tokens, cache_read_tokens, cache_origin, "
            "status_code, agent_id) VALUES (?, ?, 1000, 100, ?, ?, 0, 'proxy', 200, '')",
            [(ts, MODEL, cost, saved) for ts, cost, saved in rows],
        )
    return path


@pytest.fixture()
def monitor(tmp_path: Path) -> Path:
    return seed(tmp_path / "monitor.db")


@pytest.mark.parametrize(
    "days,requests,cost,saved",
    [(1, 1, 0.015, 0.0), (2, 2, 0.515, 3.0)],
)
def test_every_windowed_query_counts_the_same_dates(
    monitor, monkeypatch, days, requests, cost, saved
):
    usage = query_dsl.get_model_usage(monitor, days=days)
    assert [(u.model, u.request_count) for u in usage] == [(MODEL, requests)]

    savings = query_dsl.get_savings_report(monitor, days=days)
    assert savings.observations == requests
    assert savings.total_cost == pytest.approx(cost)
    assert savings.savings_amount == pytest.approx(saved)

    summary = query_dsl.get_cost_summary(monitor, days=days)
    assert summary.total_cost == pytest.approx(cost)
    assert [d["date"] for d in summary.daily] == [stamp(i)[:10] for i in range(days - 1, -1, -1)]

    trend = query_dsl.get_daily_trend(monitor, days=days)
    assert sum(t.request_count for t in trend) == requests
    assert max(t.date for t in trend) == date.today().isoformat()

    (breakdown,) = query_dsl.get_model_compression_breakdown(monitor, days=days)
    assert breakdown.request_count == requests
    assert breakdown.tokens_saved == SAVED_TOKENS * (days - 1)

    # `tokenpak savings` reads monitor.db first and falls back to the report.
    monkeypatch.setattr(_cli_core, "_get_monitor_db_path", lambda: monitor)
    direct = _cli_core._monitor_db_savings(days=days)
    assert direct is not None and direct["actual_cost"] == pytest.approx(cost)
    assert direct["compressed_tokens"] == SAVED_TOKENS * (days - 1)


@pytest.mark.parametrize(
    "days,first",
    [
        (1, 0),
        (2, 1),
        (0, 0),
        (-3, 0),
        (True, 0),
        (2.9, 1),
    ],
)
def test_window_is_n_local_dates_ending_today(days, first):
    start, stop = query_dsl._date_window(days)
    assert start == (date.today() - timedelta(days=first)).isoformat()
    assert stop == (date.today() + timedelta(days=1)).isoformat()


@pytest.mark.parametrize("extra", [0, 1, 10**6, 10**400])
def test_window_longer_than_the_calendar_starts_at_its_first_date(extra):
    start, _ = query_dsl._date_window(date.today().toordinal() + extra)
    assert start == "0001-01-01"


def test_api_endpoints_agree_for_the_same_days(monitor, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from tokenpak.telemetry import api

    monkeypatch.setattr(api, "_get_db_path", lambda: monitor)
    client = TestClient(api.create_app())
    for days, requests, cost in ((1, 1, 0.015), (2, 2, 0.515)):
        query = {"days": days}
        usage = client.get("/api/v1/telemetry/model-usage", params=query).json()
        summary = client.get("/api/v1/telemetry/cost-summary", params=query).json()
        savings = client.get("/api/v1/telemetry/savings", params=query).json()
        trend = client.get("/api/v1/telemetry/daily-trend", params=query).json()
        assert [row["request_count"] for row in usage] == [requests]
        assert summary["total_cost"] == pytest.approx(cost)
        assert savings["observations"] == requests
        assert sum(row["request_count"] for row in trend) == requests


def _cli(home: Path, *args: str, io_encoding: str = "utf-8") -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TOKENPAK_") and key not in ("HOME", "USERPROFILE")
    }
    env.update(
        HOME=str(home.parent),
        USERPROFILE=str(home.parent),
        TOKENPAK_HOME=str(home),
        TOKENPAK_NO_UPDATE_CHECK="1",
        TOKENPAK_NONINTERACTIVE="1",
        # Never reach a proxy that happens to run on this machine.
        TOKENPAK_PORT="0",
        PYTHONIOENCODING=io_encoding,
        NO_COLOR="1",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        encoding=io_encoding,
        errors="replace",
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr
    return result


def _leaderboard_row(output: str) -> list[str]:
    (row,) = [line.split() for line in output.splitlines() if line.startswith(MODEL)]
    return row


def test_leaderboard_rows_and_savings_share_the_window(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    seed(home / "monitor.db")

    today = _cli(home, "leaderboard").stdout
    assert _leaderboard_row(today)[1] == "1"
    assert "$0.0000 (0.0%) over 1 observation(s)" in today

    both = _cli(home, "leaderboard", "--days", "2").stdout
    row = _leaderboard_row(both)
    assert row[1] == "2" and row[-2:] == ["$", "3.0000"]
    assert "Total savings:  $3.0000" in both and "over 2 observation(s)" in both


@pytest.mark.parametrize("io_encoding", ["utf-8", "cp1252"])
@pytest.mark.parametrize(
    "column, value",
    [
        (None, None),
        ("cache_origin", "proxy"),
        ("compressed_tokens", SAVED_TOKENS),
        # SQLite matches column names without regard to case.
        ("COMPRESSED_TOKENS", SAVED_TOKENS),
    ],
)
def test_leaderboard_reads_tables_without_compression_columns(tmp_path, column, value, io_encoding):
    # usage reads these older tables, so leaderboard lists the same requests.
    home = tmp_path / "home"
    home.mkdir()
    columns = "timestamp, model, status_code, input_tokens, output_tokens"
    row: tuple[object, ...] = (f"{date.today().isoformat()}T10:00:00", MODEL, 200, 10, 5)
    if column is not None:
        columns, row = f"{columns}, {column}", (*row, value)
    with closing(sqlite3.connect(home / "monitor.db")) as conn, conn:
        conn.execute(f"CREATE TABLE requests ({columns})")
        conn.execute(f"INSERT INTO requests VALUES ({', '.join('?' * len(row))})", row)
    # A legacy Windows console encoding must not stop the report.
    line = _leaderboard_row(_cli(home, "leaderboard", io_encoding=io_encoding).stdout)
    assert line[1] == "1"
    if column is not None and column.lower() == "compressed_tokens":
        # Without cache_origin, every compressed token counts as the proxy's.
        assert line[-2:] == ["$", "3.0000"]
    else:
        assert line[-1] == "\u2014"


@pytest.mark.parametrize("column", ["latency_ms", "LATENCY_MS"])
def test_model_usage_reads_latency_in_any_letter_case(tmp_path, column):
    db = tmp_path / "monitor.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, "
            f"output_tokens, {column})"
        )
        conn.execute(
            "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?)",
            (f"{date.today().isoformat()}T10:00:00", MODEL, 200, 10, 5, 71),
        )
    (usage,) = query_dsl.get_model_usage(db, days=1)
    assert usage.avg_latency_ms == 71.0


def test_default_summary_reports_today_only(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    seed(home / "monitor.db")
    # A global option with no command prints the savings summary.
    output = _cli(home, "--db", str(tmp_path / "registry.db")).stdout
    assert "$0.00 saved today" in output
    assert f"Most used: {MODEL} across 1 requests" in output


def readonly_uri(path: str | os.PathLike[str]) -> str:
    from tokenpak.telemetry._sqlite_uri import readonly_uri as build

    return build(path)


def _decoded(uri: str) -> bytes:
    assert uri.startswith("file:") and uri.endswith("?mode=ro")
    body = uri[len("file:") : -len("?mode=ro")]
    # Nothing is left for SQLite to read as an authority, query or fragment.
    assert not body.startswith("/") and not set("/?#\\ ") & set(body)
    return unquote_to_bytes(body)


@pytest.mark.parametrize(
    "name",
    ["plain.db", "a #1.db", "100% sure.db", "a?b.db", "モデル.db", "a%2Fb.db"],
)
def test_readonly_uri_names_the_native_path(tmp_path, name):
    path = tmp_path / name
    try:
        path.write_bytes(b"")
    except OSError:
        pytest.skip(f"this file system cannot name {name!r}")
    path.unlink()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (7)")
    uri = readonly_uri(path)
    assert _decoded(uri) == os.fsencode(os.path.abspath(path))
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        assert conn.execute("SELECT x FROM t").fetchall() == [(7,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO t VALUES (8)")


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
@pytest.mark.parametrize(
    "native",
    [
        r"\\?\C:\data\budget.db",
        r"\\server\share\dir #1\monitor.db",
        r"\\?\UNC\server\share\100% sure\monitor.db",
        r"C:\Users\a b\monitor.db",
    ],
)
def test_readonly_uri_keeps_windows_prefixes(native):
    assert _decoded(readonly_uri(native)) == native.encode("utf-8")


def test_daily_report_and_savings_command_share_the_window(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    seed(home / "monitor.db")
    daily = json.loads(_cli(home, "report", "--json").stdout)
    assert daily["top_model"] == MODEL and daily["savings_amount"] == 0.0
    assert [(row["request_count"], row["tokens_saved"]) for row in daily["model_compression"]] == [
        (1, 0)
    ]
    for days, cost in (("1", 0.015), ("2", 0.515)):
        savings = json.loads(_cli(home, "savings", "--days", days, "--json").stdout)
        assert savings["actual_cost"] == pytest.approx(cost)
