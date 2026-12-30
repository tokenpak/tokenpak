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

#: Many real processes: more than 30 seconds on a busy computer.
pytestmark = pytest.mark.timeout(120)


def run_cli(home: Path, *args: str, code: int = 0, **extra: str) -> str:
    return run(home, *args, code=code, **extra).stdout


def run(home: Path, *args: str, code: int = 0, **extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in (
        "TOKENPAK_BUDGET_DB",
        "TOKENPAK_DB",
        "TOKENPAK_MONITOR_DB",
        "TOKENPAK_CONFIG",
        "TOKENPAK_PROXY_URL",
    ):
        env.pop(key, None)
    env.update(
        HOME=str(home.parent),
        USERPROFILE=str(home.parent),
        TOKENPAK_HOME=str(home),
        # Never reach a proxy that happens to run on this machine.
        TOKENPAK_PORT="0",
        TOKENPAK_NO_UPDATE_CHECK="1",
        TOKENPAK_NONINTERACTIVE="1",
        PYTHONIOENCODING="cp1252",
        NO_COLOR="1",
        **extra,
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
    return result


def report(home: Path, *args: str, code: int = 0, **extra: str) -> dict:
    output = run_cli(home, *args, "--json", code=code, **extra)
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


ALIAS_JOURNAL = [
    # The shape tokenpak/tests/test_request_ledger.py round-trips.
    {
        "request_id": "req-full",
        "model": "claude-opus",
        "tokens_in": 1500,
        "tokens_out": 800,
        "cache_read_tokens": 300,
        "cost": 0.045,
        "status": "success",
        "metadata": {"region": "us-west"},
        "timestamp": "2026-03-27T10:00:00+00:00",
    },
    {"id": 42, "input_tokens": 5, "output_tokens": 2},
    {"id": None, "request_id": "fallback", "input_tokens": None, "tokens_in": 9},
    {"id": "both", "request_id": "shadowed", "input_tokens": 7, "tokens_in": 99},
    {"id": True, "input_tokens": True, "tokens_out": False, "saved_cost": True},
    {"id": 1.5, "input_tokens": -5, "output_tokens": 2.9, "cache_read": 10**400},
    {"id": "\ud800", "input_tokens": "12"},
]


def test_request_ids_and_token_aliases_match_lookup_and_export(tmp_path):
    lines = (json.dumps(entry) for entry in ALIAS_JOURNAL)
    (tmp_path / "requests.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    rows = report(tmp_path, "requests", "--limit", "10")["rows"]
    assert [
        (r["request_id"], r["input_tokens"], r["output_tokens"], r["cache_read"]) for r in rows
    ] == [
        ("req-full", 1500, 800, 300),
        ("42", 5, 2, 0),
        ("fallback", 9, 0, 0),
        ("both", 7, 0, 0),
        ("", 0, 0, 0),
        ("", 0, 2, 0),
        ("\ud800", 12, 0, 0),
    ]
    assert rows[4]["saved_cost"] == 0.0
    for request_id, index in (("req-full", 0), ("42", 1), ("fallback", 2), ("both", 3)):
        assert report(tmp_path, "requests", "show", request_id)["rows"] == [rows[index]]
        assert report(tmp_path, "requests", request_id)["rows"] == [rows[index]]
    for missing in ("shadowed", "True", "1.5", "1"):
        assert report(tmp_path, "requests", "show", missing, code=5)["error"]

    shown = run_cli(tmp_path, "requests", "show", "req-full")
    assert "Input:   1,500" in shown and "Output:  800" in shown and "Cache:   300" in shown
    listing = run_cli(tmp_path, "requests", "--once", "--limit", "10")
    assert "req-full" in listing and "42 " in listing

    receipt = json.loads(run_cli(tmp_path, "debug", "receipt", "42"))
    assert receipt["receipt_id"] == "rcpt_42"
    assert json.loads(run_cli(tmp_path, "debug", "receipt", "req-full"))["receipt_id"] == (
        "rcpt_req-full"
    )


def seed_spend(path: Path, *rows: tuple[str, str, object, object, object]) -> None:
    tracker = BudgetTracker(db_path=str(path))
    conn = tracker._conn()
    with conn:
        conn.executemany(
            "INSERT INTO tp_spend (request_id, timestamp, model, cost_usd, agent) "
            "VALUES (?,?,?,?,?)",
            rows,
        )
    conn.close()


@pytest.mark.parametrize(
    "costs,message",
    [
        ((1.5e308, 1.5e308), "too large"),
        ((float("inf"),), "not a finite number"),
    ],
)
def test_unreportable_spend_is_named_in_both_modes(tmp_path, costs, message):
    rows = [(str(i), day(0), "m", cost, "a") for i, cost in enumerate(costs)]
    seed_spend(tmp_path / "budget.db", *rows)
    assert message in report(tmp_path, "forecast", code=1)["error"]
    assert message in report(tmp_path, "forecast", "--period", "90d", code=1)["error"]
    text = run(tmp_path, "forecast", code=1)
    assert message in text.stderr and "Burn Rate" not in text.stdout


def seed_requests(home: Path, *rows: tuple[str, str, object, object, str]) -> None:
    home.mkdir(exist_ok=True)
    with closing(sqlite3.connect(home / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp, model, status_code, "
            "estimated_cost, cost_basis)"
        )
        conn.executemany(
            "INSERT INTO requests (timestamp, model, status_code, estimated_cost, cost_basis) "
            "VALUES (?,?,?,?,?)",
            rows,
        )


RATE = "provider_usage_rate_estimate"


def test_forecast_reads_the_recorded_requests(tmp_path):
    """Nothing writes budget.db, so the command had no data on every installation."""
    rows = [(day(n), "opus" if n % 2 else "haiku", 200, 10.0, RATE) for n in range(5)]
    rows += [(day(0), "opus", 200, 5.0, RATE), (day(0), "opus", 429, 99.0, RATE)]
    rows += [(day(1), "gpt", 200, None, "subscription"), (day(-1), "opus", 200, 400.0, RATE)]
    seed_requests(tmp_path, *rows)
    for period in ("7d", "30d", "90d"):
        data = report(tmp_path, "forecast", "--period", period, "--alert", "329")
        assert data["source"] == "monitor.db" and data["available"] is True
        assert data["total_cost"] == 55 and data["data_points"] == 6 and data["unpriced"] == 1
        assert data["by_model"] == {"opus": 25, "haiku": 30}
        # Five days of history, so the average is not spread over the whole period.
        assert data["observed_days"] == 5 and data["daily_avg"] == 11
        assert data["weekly_avg"] == 77 and data["monthly_projection"] == 330
        assert data["alert_exceeded"] is True and data["week_over_week_trend"] is None
    assert report(tmp_path, "cost", "--week")["spent_usd"] == 55
    text = run_cli(tmp_path, "forecast")
    assert "Based on 5 days of history." in text
    assert "Incomplete. Requests without a usable cost estimate: 1" in text
    assert "by activity" not in text


def test_forecast_spreads_spend_over_days_without_requests(tmp_path):
    """A break is part of the history, unlike the time before the first request."""
    rows = [(day(0), "m", 200, 14.0, RATE), (day(60), "m", 200, 1.0, RATE)]
    seed_requests(tmp_path, *rows)
    data = report(tmp_path, "forecast")
    assert data["observed_days"] == 7 and data["daily_avg"] == 2
    assert data["week_over_week_trend"] is None
    assert "history." not in run_cli(tmp_path, "forecast")
    assert report(tmp_path, "forecast", "--period", "90d")["observed_days"] == 61


@pytest.mark.parametrize("first, trend", [(13, None), (14, 100), (12, None)])
def test_forecast_compares_only_with_a_complete_period(tmp_path, first, trend):
    rows = [(day(n), "m", 200, 10.0, RATE) for n in (0, 6, first)]  # both ends of the period
    if first == 14:
        rows.append((day(7), "m", 200, 10.0, RATE))
    seed_requests(tmp_path, *rows)
    assert report(tmp_path, "forecast")["week_over_week_trend"] == trend


@pytest.mark.parametrize(
    "now, before, trend", [((9, 1), (9, 1), 0), ((10, 0), (9, 2), None), ((9, 2), (10, 0), None)]
)
def test_forecast_compares_only_periods_with_prices(tmp_path, now, before, trend):
    """A week on a subscription, and then a week at list prices, is no growth."""
    rows = [(day(20), "m", 200, 1.0, RATE)]
    for age, (priced, unpriced) in ((1, now), (8, before)):
        rows += [(day(age), "m", 200, 1.0, RATE)] * priced
        rows += [(day(age), "m", 200, None, "subscription_billed_cost_unknown")] * unpriced
        rows += [(day(age), "m", 429, None, RATE)] * 5
    seed_requests(tmp_path, *rows)
    data = report(tmp_path, "forecast")
    assert data["week_over_week_trend"] == trend
    assert (data["unpriced"], data["unpriced_before"]) == (now[1], before[1])
    # Equal labels on one day are still separate requests.
    assert data["data_points"] == now[0]
    text = run_cli(tmp_path, "forecast")
    assert ("The prior days have 1 without a cost estimate." in text) is (trend is not None)


@pytest.mark.parametrize("ages, source", [(None, None), ((15, 20), "monitor.db")])
def test_forecast_without_data_names_the_store_that_it_read(tmp_path, ages, source):
    if ages:
        seed_requests(tmp_path, *[(day(age), "m", 200, 5.0, RATE) for age in ages])
    data = report(tmp_path, "forecast")
    assert (data["available"], data["source"], data["observed_days"]) == (False, source, None)


def test_forecast_at_the_alert_is_not_over_it(tmp_path):
    """The float sum of these amounts gives a projection of 4.500000000000001."""
    rows = [(day(n), "m", 200, cost, RATE) for n in range(7) for cost in (0.01, 0.07, 0.07)]
    # SQLite accepts this day. The calendar of Python does not.
    seed_requests(tmp_path, *rows, ("0000-01-01T00:00:00", "m", 200, 1.0, RATE))
    assert report(tmp_path, "forecast", "--alert", "4.5")["alert_exceeded"] is False
    assert report(tmp_path, "forecast", "--alert", "4.49")["alert_exceeded"] is True


def test_forecast_keeps_the_cost_of_very_small_requests(tmp_path):
    seed_requests(tmp_path, *[(day(n), "m", 200, 0.00003, RATE) for n in range(7)])
    data = report(tmp_path, "forecast")
    assert data["total_cost"] == pytest.approx(0.00021)
    assert data["by_model"] == {"m": pytest.approx(0.00021)}


def test_forecast_prints_short_and_clean_labels(tmp_path):
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute("CREATE TABLE requests (timestamp, model, agent_id, estimated_cost)")
        conn.executemany(
            "INSERT INTO requests VALUES (?, ?, ?, ?)",
            [(day(0), "m\x1b[31m\nfake", f"agent\n{n:02}", n + 1) for n in range(12)],
        )
    text = run_cli(tmp_path, "forecast")
    assert "\x1b" not in text and "\nfake" not in text
    assert "agent\\n11" in text and "agent\\n02" in text and "agent\\n01" not in text
    assert "... and 2 more" in text and "Based on 1 day of history." in text
    assert len(report(tmp_path, "forecast")["by_activity"]) == 12


def test_forecast_of_requests_without_a_price(tmp_path):
    seed_requests(tmp_path, (day(0), "gpt", 200, None, "subscription"), (day(0), "m", 500, 1, ""))
    data = report(tmp_path, "forecast")
    assert data["available"] is False and data["monthly_projection"] is None
    assert (data["source"], data["unpriced"]) == ("monitor.db", 1)
    text = run_cli(tmp_path, "forecast")
    assert "No spend data" in text and "Requests without a usable cost estimate: 1" in text


@pytest.mark.parametrize("requests", [[], [(0, 20)]])
def test_forecast_falls_back_to_the_older_ledger_for_a_period_without_requests(tmp_path, requests):
    rows = [(day(age), "m", 200, cost, RATE) for cost, age in requests]
    seed_requests(tmp_path, *rows)
    seed_spend(tmp_path / "budget.db", ("one", day(0), "old", 7, "a"))
    data = report(tmp_path, "forecast")
    assert (data["source"], data["total_cost"], data["by_model"]) == ("budget.db", 7, {"old": 7})
    seed = [(day(1), "m", 200, 3.0, RATE)]
    (tmp_path / "monitor.db").unlink()
    seed_requests(tmp_path, *seed)
    data = report(tmp_path, "forecast")
    assert (data["source"], data["total_cost"]) == ("monitor.db", 3)


def test_sub_cent_overage_is_not_shown_as_zero(tmp_path):
    seed_spend(tmp_path / "budget.db", ("one", day(0), "m", 0.07, "a"))
    assert report(tmp_path, "forecast", "--alert", "0.299")["monthly_projection"] == 0.3
    assert "Over budget: +<$0.01" in run_cli(tmp_path, "forecast", "--alert", "0.299")
    assert "Over budget: +$0.01" in run_cli(tmp_path, "forecast", "--alert", "0.29")
    assert "Over budget" not in run_cli(tmp_path, "forecast", "--alert", "0.3")


def test_legacy_blob_and_numeric_labels_render(tmp_path):
    path = tmp_path / "budget.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE tp_spend (request_id, timestamp, model, cost_usd, agent)")
        conn.executemany(
            "INSERT INTO tp_spend VALUES (?,?,?,?,?)",
            [
                ("a", day(0), sqlite3.Binary("模型".encode()), 2, sqlite3.Binary(b"\xff")),
                ("b", day(0), 5, 1, 7.5),
                ("c", day(0), None, 1, None),
            ],
        )
    data = report(tmp_path, "forecast")
    assert data["by_model"] == {"模型": 2, "5": 1, "unknown": 1}
    assert data["by_activity"] == {"\ufffd": 2, "7.5": 1, "other": 1}
    text = run_cli(tmp_path, "forecast")
    assert "Recorded spend:" in text and "(3 records)" in text


def test_usage_days_beyond_the_calendar_is_a_usage_error(tmp_path):
    longest = date.today().toordinal()
    for days in ("800000", str(longest + 1), str(10**400)):
        assert str(longest) in report(tmp_path, "usage", "--days", days, code=2)["error"]
        assert str(longest) in run(tmp_path, "usage", "--days", days, code=2).stderr
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, output_tokens)"
        )
        conn.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?)", ("0001-01-01T00:00", "m", 200, 1, 1)
        )
        conn.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (day(0), "m", 200, 2, 2))
    assert report(tmp_path, "usage", "--days", str(longest))["request_count"] == 2
    assert report(tmp_path, "usage", "--days", "1")["request_count"] == 1


@pytest.mark.parametrize("tokens", [(2**63 - 1, 1), (1e308, 1e308), (float("inf"), 1)])
def test_usage_totals_beyond_a_number_are_named(tmp_path, tokens):
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, output_tokens)"
        )
        conn.executemany(
            "INSERT INTO requests VALUES (?,?,?,?,?)",
            [(day(0), "m", 200, count, 0) for count in tokens],
        )
    assert "too large" in report(tmp_path, "usage", code=1)["error"]
    assert "too large" in run(tmp_path, "usage", code=1).stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
@pytest.mark.parametrize("form", ["extended", "unc", "extended-unc"])
def test_windows_path_forms_read_like_native_paths(tmp_path, form):
    folder = tmp_path / "data #1 100% é"
    folder.mkdir()
    seed_spend(folder / "budget.db", ("one", day(0), "m", 2.5, "a"))
    with closing(sqlite3.connect(folder / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, input_tokens, output_tokens)"
        )
        conn.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (day(0), "m", 200, 3, 4))

    def native(path: Path) -> str:
        text = str(path)
        share = f"localhost\\{text[0]}${text[2:]}"
        spelled = {
            "extended": "\\\\?\\" + text,
            "unc": "\\\\" + share,
            "extended-unc": "\\\\?\\UNC\\" + share,
        }[form]
        if not os.path.exists(spelled):
            pytest.skip("the administrative share is not reachable")
        return spelled

    home = tmp_path / "home"
    spend = report(home, "forecast", TOKENPAK_BUDGET_DB=native(folder / "budget.db"))
    assert spend["total_cost"] == 2.5 and spend["data_points"] == 1
    usage = report(home, "usage", TOKENPAK_DB=native(folder / "monitor.db"))
    assert usage["request_count"] == 1 and usage["total_output_tokens"] == 4
