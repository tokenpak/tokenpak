# SPDX-License-Identifier: Apache-2.0
"""Local reporting contracts from an isolated home, including legacy terminals."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from tokenpak.cli.forecast import get_burn_rate
from tokenpak.telemetry.budget import BudgetTracker


def run_cli(home: Path, *args: str, code: int = 0) -> str:
    env = dict(os.environ)
    for key in ("TOKENPAK_BUDGET_DB", "TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_CONFIG"):
        env.pop(key, None)
    env.update(
        HOME=str(home.parent),
        USERPROFILE=str(home.parent),
        TOKENPAK_HOME=str(home),
        TOKENPAK_NO_UPDATE_CHECK="1",
        TOKENPAK_NONINTERACTIVE="1",
        PYTHONIOENCODING="cp1252",
        NO_COLOR="1",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        encoding="cp1252",
        timeout=20,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr
    return result.stdout


def report(home: Path, *args: str, code: int = 0) -> dict:
    output = run_cli(home, *args, "--json", code=code)
    result = json.loads(output, parse_constant=lambda value: pytest.fail(value))
    assert result["section"] == args[0]
    return result


def day(ago: int) -> str:
    return (date.today() - timedelta(days=ago)).isoformat() + "T10:00:00"


@pytest.mark.parametrize("command", ["forecast", "usage", "requests"])
def test_first_run_is_one_document_and_leaves_no_ledger(tmp_path, command):
    home = tmp_path / "fresh"
    data = report(home, command)
    assert data["available"] is False
    if command == "forecast":
        assert not data["available"] and data["data_points"] == 0
        assert data["monthly_projection"] is None and data["alert_exceeded"] is None
    else:
        assert data["rows"] == []
    assert not list(home.glob("*.db*"))
    assert not (home / "requests.jsonl").exists()
    assert not (home / ".seen_intro").exists()


@pytest.mark.parametrize("days", [7, 30, 90])
def test_complete_periods_have_no_latest_n_cutoff(days):
    tracker = BudgetTracker()
    conn = tracker._conn()
    with conn:
        sql = "INSERT INTO tp_spend (request_id, timestamp, model, cost_usd, agent) VALUES (?,?,?,?,?)"
        now = day(0)
        conn.executemany(sql, ((str(i), now, "fast", 0.01, "chat") for i in range(10_000)))
        conn.executemany(
            sql,
            [
                ("first", day(days - 1), "tool", 40, "build"),
                ("previous_end", day(days), "old", 20, "previous"),
                ("previous_start", day(2 * days - 1), "old", 50, "previous"),
                ("expired", day(2 * days), "old", 300, "ignored"),
                ("future", day(-1), "future", 400, "ignored"),
            ],
        )
    reads = []
    conn.set_trace_callback(reads.append)
    result = get_burn_rate(tracker, days)
    assert len([sql for sql in reads if "SELECT" in sql.upper()]) == 1
    assert result.data_points == 10_001
    assert result.total_cost == 140
    assert result.monthly_projection == pytest.approx(140 * 30 / days)
    assert result.week_over_week_trend == 100
    assert result.by_model == {"fast": 100, "tool": 40}
    assert result.by_activity == {"chat": 100, "build": 40}


def test_legacy_forecast_deduplicates_without_migrating(tmp_path):
    home = tmp_path / "old #1"
    home.mkdir()
    path = home / "budget.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE tp_spend (request_id, timestamp, model, cost_usd, agent)")
        conn.executemany(
            "INSERT INTO tp_spend VALUES (?,?,?,?,?)",
            [
                ("same", day(0), "old", 250, ""),
                ("same", day(0), "新", 7, "build"),
                ("before", day(7), "old", 7, "build"),
            ],
        )
    before = path.read_bytes()
    result = report(home, "forecast", "--alert", "0")
    assert result["total_cost"] == 7
    assert result["data_points"] == 1 and result["by_model"] == {"新": 7}
    assert result["monthly_projection"] == 30 and result["alert_exceeded"] is True
    assert result["week_over_week_trend"] == 0
    assert result["start_date"] == day(6)[:10] and result["end_date"] == day(0)[:10]
    assert report(home, "forecast", "--alert", "30")["alert_exceeded"] is False
    assert run_cli(home, "forecast", "--alert", "0").count("Over budget") == 1
    assert path.read_bytes() == before


def test_fractional_projection_equal_to_alert_is_not_over_budget(tmp_path):
    tracker = BudgetTracker(db_path=str(tmp_path / "budget.db"))
    tracker.record_spend(0.91, request_id="fraction")
    args = ("forecast", "--period", "7d", "--alert", "3.90")
    data = report(tmp_path, *args)
    assert data["monthly_projection"] == 3.90
    assert data["alert_exceeded"] is False
    assert "Over budget" not in run_cli(tmp_path, *args)
    assert (
        report(tmp_path, "forecast", "--period", "7d", "--alert", "3.89")["alert_exceeded"] is True
    )


def test_measured_zero_is_distinct_from_no_history(tmp_path):
    path = tmp_path / "budget.db"
    tracker = BudgetTracker(db_path=str(path))
    tracker.record_spend(0, request_id="free")
    tracker._conn().close()
    result = report(tmp_path, "forecast", "--period", "30d", "--alert", "0")
    assert result["available"] and result["monthly_projection"] == 0
    assert result["alert_exceeded"] is False and result["week_over_week_trend"] is None
    assert result["window_days"] == 30


def test_usage_json_matches_successful_monitor_rows(tmp_path):
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, output_tokens, latency_ms)"
        )
        conn.executemany(
            "INSERT INTO requests VALUES (?,?,?,?,?,?)",
            [
                (day(0), "モデル", 200, 5, 3, 50),
                (day(0), "モデル", 200, 7, 2, 100),
                (day(0), "failed", 500, 100, 20, 10),
                (day(90), "stale", 200, 300, 20, 100),
            ],
        )
    result = report(tmp_path, "usage", "--days", "7")
    assert result["available"] is True and result["request_count"] == 2
    assert result["total_input_tokens"] == 12 and result["total_output_tokens"] == 5
    assert result["days"] == 7 and result["source"] == "monitor.db"
    assert len(result["rows"]) == 1 and result["rows"][0]["model"] == "モデル"
    assert result["rows"][0]["avg_latency_ms"] == 75


def test_usage_bounds_are_local_calendar_dates_even_without_latency(tmp_path):
    home = tmp_path / "monitor #1"
    home.mkdir()
    path = home / "monitor.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, output_tokens)"
        )
        conn.executemany(
            "INSERT INTO requests VALUES (?,?,?,?,?)",
            [
                (day(6), "first", 200, 3, 5),
                (day(7), "past", 200, 1, 1),
                (day(-1), "future", 200, 1, 1),
            ],
        )
    result = report(home, "usage", "--days", "7")
    assert result["request_count"] == 1 and result["rows"][0]["model"] == "first"
    assert result["rows"][0]["avg_latency_ms"] is None
    empty = report(home, "usage", "--days", "1")
    assert empty["available"] is True and empty["request_count"] == 0
    assert not (tmp_path / "monitor ").exists()


def test_requests_json_is_a_bounded_metadata_snapshot(tmp_path):
    path = tmp_path / "requests.jsonl"
    path.write_text(
        '\ufeff{"id":"old"}\r\n'
        "null\n{bad}\n[]\n"
        '{"id":"one","model":"α","session_id":"private","body":"private"}\n'
        '{"id":"two","model":{"prompt":"private"},"saved_cost":NaN,"completion":"private"}\n'
        '{"partial":',
        encoding="utf-8",
    )
    result = report(tmp_path, "requests", "--limit", "2")
    assert result["count"] == 2 and result["source"] == "requests.jsonl"
    assert [r["request_id"] for r in result["rows"]] == ["one", "two"]
    assert result["rows"][0]["model"] == "α"
    assert "private" not in str(result) and "session_id" not in str(result)
    assert report(tmp_path, "requests", "one") == report(tmp_path, "requests", "show", "one")
    assert report(tmp_path, "requests", "missing", code=5)["error"]
    assert "one" in run_cli(tmp_path, "requests", "--once")


@pytest.mark.parametrize(
    "args",
    [
        ("forecast", "--alert", "nan"),
        ("forecast", "--alert", "-1"),
        ("forecast", "--alert", "inf"),
        ("requests", "show"),
        ("usage", "--days", "0"),
        ("requests", "--limit", "-1"),
    ],
)
def test_bad_options_are_machine_readable(tmp_path, args):
    assert report(tmp_path, *args, code=2)["error"]


@pytest.mark.parametrize(
    "command,filename",
    [
        ("forecast", "budget.db"),
        ("usage", "monitor.db"),
        ("requests", "requests.jsonl"),
    ],
)
def test_read_failures_are_distinct_from_empty_history(tmp_path, command, filename):
    path = tmp_path / filename
    if command == "requests":
        path.mkdir()
    else:
        path.write_bytes(b"not a database")
    assert report(tmp_path, command, code=1)["error"]
