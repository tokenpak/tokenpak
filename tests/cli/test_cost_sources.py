# SPDX-License-Identifier: Apache-2.0
"""Keep the cost summary, budgets, model breakdown, history and CSV in agreement."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from tokenpak import _cli_core, _paths
from tokenpak.cli._spend import _session
from tokenpak.telemetry._spend_report import period_bounds, spend_view
from tokenpak.telemetry.budget import BudgetConfig, BudgetTracker, save_budget_config


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda *args: pytest.fail("unexpected proxy call"))
    return tmp_path


def run(capsys, *options):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    _cli_core._build_budget_parser(sub)
    _cli_core._build_cost_parser(sub)
    args = parser.parse_args(options)
    assert args.func(args) in (None, 0)
    return capsys.readouterr().out


def report(capsys, *args):
    return json.loads(run(capsys, *args, "--json"))


def monitor(db, rows):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY,timestamp TEXT,model TEXT,"
            "estimated_cost REAL,status_code INTEGER,cost_basis TEXT,"
            "input_tokens INTEGER DEFAULT 100,output_tokens INTEGER DEFAULT 20,"
            "agent_id TEXT DEFAULT 'a',body TEXT DEFAULT 'do-not-export')"
        )
        conn.executemany(
            "INSERT INTO requests(timestamp,model,estimated_cost,status_code,cost_basis) VALUES(?,?,?,?,?)",
            [(date.today().isoformat(), *row) for row in rows],
        )
        conn.commit()


def ledger(db, amount=99.0):
    with closing(BudgetTracker(db_path=str(db))) as tracker:
        tracker.record_spend(amount, request_id="old", model="ledger-only")


def test_reports_agree_ignore_overlapping_ledger_and_export_only_metadata(home, capsys):
    save_budget_config(BudgetConfig(10, 10))
    ledger(home / "budget.db")
    monitor(
        home / "monitor.db",
        [
            ("model-a", 7.0, 200, "provider_usage_rate_estimate"),
            ("model-b", 1.25, 201, "local_usage_rate_estimate"),
        ],
    )
    cost = report(capsys, "cost", "--local")
    models = report(capsys, "cost", "--month", "--by-model")
    for limits in (
        report(capsys, "budget", "status"),
        report(capsys, "budget", "show"),
        report(capsys, "cost", "show-budget"),
        cost["budget"],
    ):
        for period in ("daily", "monthly"):
            budget = limits[period]
            assert budget["source"] == "monitor"
            assert budget["spent_usd"] == 8.25
            assert budget["remaining_usd"] == 1.75
            assert budget["percent_used"] == 82.5
            assert budget["alert_triggered"] is True
    assert models["total_cost_usd"] == cost["spent_usd"] == 8.25
    assert [row["model"] for row in models["by_model"]] == ["model-a", "model-b"]
    intelligence = json.loads(run(capsys, "budget", "intelligence", "--raw"))
    assert intelligence["spent_mtd_usd"] == 8.25
    assert intelligence["complete"] and intelligence["source"] == "monitor"
    history = report(capsys, "budget", "history", "--month", "--limit", "1")
    assert history["records"] == 2 and history["records_returned"] == 1
    assert history["entries"][0]["model"] == "model-b"
    exported = run(capsys, "cost", "--month", "--export-csv")
    assert "do-not-export" not in exported + json.dumps(history)
    rows = list(csv.DictReader(io.StringIO(exported)))
    assert [row["request_id"] for row in rows] == ["2", "1"]
    assert sum(float(row["cost_usd"]) for row in rows) == 8.25
    assert "ALERT" in run(capsys, "budget", "status")


def test_absent_profile_is_untouched(home, capsys):
    before = set(home.iterdir())
    assert report(capsys, "cost", "--local")["spent_usd"] is None
    assert report(capsys, "budget", "history")["entries"] == []
    assert report(capsys, "budget", "show")["monthly"] is None
    assert report(capsys, "cost", "--by-model")["source"] == "none"
    assert set(home.iterdir()) == before


@pytest.mark.parametrize("priced", [None, 0.0, 2.0, 9.0, 12.0])
def test_unknown_costs_are_not_zeroes_or_replaced_by_old_ledger(home, capsys, priced):
    ledger(home / "budget.db")
    save_budget_config(BudgetConfig(monthly_limit_usd=10))
    rows = [
        ("unknown", 0.0, 200, "unknown"),
        ("error", 90.0, 503, ""),
        ("uncertain", 9, None, None),
        ("negative", -8, 200, None),
        ("bad", "x", 200, None),
        ("infinite", float("inf"), 200, ""),
        ("missing", None, 200, ""),
    ]
    if priced is not None:
        rows.append(("priced", priced, 200, "mixed_usage_rate_estimate"))
    monitor(home / "monitor.db", rows)
    result = report(capsys, "cost", "--local")
    assert result["spent_usd"] == priced and not result["complete"]
    assert result["source"] == "monitor"
    assert result["available"] is (priced is not None)
    assert result["unpriced"] == 6 and result["failed"] == 1
    monthly = result["budget"]["monthly"]
    assert monthly["alert_triggered"] is (True if (priced or 0) >= 8 else None)
    assert monthly["remaining_usd"] == (0 if (priced or 0) >= 10 else None)
    raw = json.loads(run(capsys, "budget", "intelligence", "--raw"))
    assert raw["spent_mtd_usd"] == priced
    assert raw["remaining_usd"] == monthly["remaining_usd"]
    assert raw["depletion_eta"] is None and not raw["complete"]
    assert "Incomplete" in run(capsys, "budget", "status")


def test_utf8_and_spreadsheet_safe_csv(home, capsys):
    monitor(home / "monitor.db", [("  =1+2", 1, 200, ""), ('用"戶,名', 2, 200, "")])
    exported = run(capsys, "cost", "--export-csv")
    assert [r["model"] for r in csv.DictReader(io.StringIO(exported))] == ['用"戶,名', "'  =1+2"]


def test_empty_monitor_falls_back_and_legacy_deduplication_is_read_only(home, capsys):
    monitor(home / "monitor.db", [])
    path = home / "budget.db"
    today = date.today()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE tp_spend(request_id TEXT,timestamp TEXT,model TEXT,cost_usd REAL)")
        db.executemany(
            "INSERT INTO tp_spend VALUES (?,?,?,?)",
            [
                ("a", today.isoformat(), "a", 19),
                ("a", today.isoformat(), "a", 3),
                ("b", today.isoformat(), "b", 2),
                ("b", (today + timedelta(days=1)).isoformat(), "b", 5),
            ],
        )
        db.commit()
    before = path.read_bytes()
    payload = report(capsys, "cost", "--local")
    assert payload["source"] == "budget" and payload["spent_usd"] == 3
    assert payload["complete"]
    assert report(capsys, "cost", "--by-model")["by_model"][0]["requests"] == 1
    assert path.read_bytes() == before


def test_explicit_database_wins_even_with_uri_characters(home, capsys, monkeypatch):
    monitor(home / "monitor.db", [("wrong", 1, 200, "")])
    db = home / "db #100% 測試.sqlite"
    monitor(db, [("chosen", 7, 200, "")])
    monkeypatch.setenv("TOKENPAK_MONITOR_DB", str(db))
    assert report(capsys, "cost", "--local")["spent_usd"] == 7
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "chosen"


def test_changing_overrides_follow_the_monitor_the_proxy_writes(home, capsys, monkeypatch):
    monitor(home / "monitor.db", [("default", 3, 200, "")])
    other = home / "other.db"
    monitor(other, [("other", 7, 200, "")])
    monkeypatch.setenv("TOKENPAK_MONITOR_DB", str(other))
    assert report(capsys, "cost", "--local")["spent_usd"] == 7

    # TOKENPAK_DB replaces TOKENPAK_MONITOR_DB. While it names a missing file,
    # the proxy keeps writing to the profile's monitor, so reports read that.
    empty = home / "unused" / "monitor.db"
    monkeypatch.setenv("TOKENPAK_DB", str(empty))
    assert _paths.monitor_db(mode="write") == home / "monitor.db"
    assert report(capsys, "cost", "--local")["spent_usd"] == 3
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "default"
    assert not empty.parent.exists()

    monkeypatch.delenv("TOKENPAK_DB")
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "other"
    monkeypatch.delenv("TOKENPAK_MONITOR_DB")
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "default"


def test_missing_override_stays_inside_the_scoped_home(home, capsys, monkeypatch):
    profile = home / "profile"
    profile.mkdir()
    (home / ".tpk").mkdir()
    monitor(home / ".tpk" / "monitor.db", [("other profile", 5, 200, "")])
    monkeypatch.setenv("TOKENPAK_HOME", str(profile))
    monkeypatch.setenv("TOKENPAK_DB", str(home / "missing.db"))
    assert report(capsys, "cost", "--local")["spent_usd"] is None
    monitor(profile / "monitor.db", [("profile", 4.52, 200, "")])
    assert _paths.monitor_db(mode="write") == profile / "monitor.db"
    assert report(capsys, "cost", "--local")["spent_usd"] == 4.52
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "profile"
    assert not (home / "missing.db").exists()


def test_one_snapshot_during_wal_write(home):
    path = home / "monitor.db"
    monitor(path, [("one", 5, 200, "")])
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        with spend_view("daily") as view:
            writer.execute("UPDATE requests SET estimated_cost = 6")
            writer.commit()
            assert view.summary.spent_usd == 5
            assert view.by_model()[0]["cost_usd"] == 5
            assert list(view.entries())[0]["cost_usd"] == 5
    with spend_view("daily") as fresh:
        assert fresh.summary.spent_usd == 6


@pytest.mark.parametrize("failure", ["corrupt", "missing_column", "overflow", "exclusive"])
def test_bad_store_returns_one_error_without_partial_rows(home, capsys, failure):
    path = home / "budget.db"
    if failure == "corrupt":
        path.write_bytes(b"invalid storage private-value")
    with closing(sqlite3.connect(path)) as conn:
        if failure == "missing_column":
            conn.execute("CREATE TABLE tp_spend(model TEXT)")
        if failure == "overflow":
            conn.execute("CREATE TABLE tp_spend(timestamp TEXT,cost_usd REAL)")
            conn.executemany(
                "INSERT INTO tp_spend VALUES (?, 1e308)", [(date.today().isoformat(),)] * 2
            )
            conn.commit()
        if failure == "exclusive":
            conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises(SystemExit) as error:
            run(capsys, "cost", "--local", "--json")
        assert error.value.code == 8
        out, err = capsys.readouterr()
        assert json.loads(out)["available"] is False
        assert "private-value" not in out + err


def test_time_windows_use_stored_calendar_dates_and_stop_after_today(home):
    today = date.today()
    with closing(BudgetTracker(db_path=str(home / "budget.db"))) as tracker:
        for days in (1, 0, -6, -7, -45):
            timestamp = datetime.combine(today + timedelta(days=days), time(23, 59))
            tracker.record_spend(1, request_id=str(days), timestamp=timestamp, model="test")
        for period, expected in (
            ("weekly", 2),
            ("daily", 1),
            ("monthly", 1 + int(today.day > 6) + int(today.day > 7)),
        ):
            assert tracker.total_spent(period) == expected
            assert tracker.by_model_summary(period)[0]["requests"] == expected
            assert len(tracker.list_spend(period=period)) == expected
            assert len(tracker.export_csv(period=period).splitlines()) == expected + 1
            with spend_view(period) as view:
                assert view.summary.spent_usd == expected
    assert period_bounds("weekly", date(2024, 3, 5)) == ("2024-02-28", "2024-03-06")


@pytest.mark.parametrize("invalid", [-1, True, float("nan"), float("-inf"), 10**400])
def test_invalid_sdk_receipt_cannot_replace_original(invalid):
    with closing(BudgetTracker()) as tracker:
        tracker.record_spend(3, request_id="original")
        with pytest.raises(ValueError):
            tracker.record_spend(invalid, request_id="original")
        assert tracker.total_spent("all") == 3


def test_session_values_must_be_finite_measurements():
    assert _session({"session": {"cost": True, "saved_tokens": 10**400}}) is None
    assert _session({"session": {"cost": 1, "cost_saved": float("inf"), "saved_tokens": -4}}) == {
        "cost_usd": 1.0,
        "cost_saved_usd": None,
        "saved_tokens": None,
    }


def test_by_model_csv_is_an_aggregate(home, capsys):
    monitor(home / "monitor.db", [("same", 0.25, 200, ""), ("same", 1.0, 200, "")])
    rows = list(csv.DictReader(io.StringIO(run(capsys, "cost", "--by-model", "--export-csv"))))
    assert rows == [
        {
            "model": "same",
            "cost_usd": "1.25",
            "tokens_input": "200",
            "tokens_output": "40",
            "requests": "2",
        }
    ]


def test_explicit_legacy_config_remains_inspectable(home, capsys):
    settings = home / "legacy.json"
    settings.write_text(
        json.dumps({"cost_budget": {"daily_limit": 12.5, "enabled": True}}), encoding="utf-8"
    )
    data = report(capsys, "cost", "show-budget", "--config", str(settings))
    assert data["source"] == "cost_budget" and data["daily_limit"] == 12.5


def test_large_ledger_exports_all_rows(home):
    path = home / "budget.db"
    with closing(BudgetTracker(db_path=str(path))) as tracker:
        with closing(sqlite3.connect(path)) as db:
            db.executemany(
                "INSERT INTO tp_spend(request_id,timestamp,model,cost_usd) VALUES (?,?,?,?)",
                ((str(i), "2024-03-01", "model", 0.25) for i in range(100_001)),
            )
            db.commit()
        assert tracker.export_csv().count("\n") == 100_002
        with spend_view("monthly", today=date(2024, 3, 10)) as view:
            assert sum(1 for _ in view.entries()) == 100_001
            assert view.summary.spent_usd == 25_000.25


def test_unreadable_monitor_is_not_a_fresh_profile_or_ledger(home, capsys):
    ledger(home / "budget.db")
    (home / "monitor.db").write_bytes(b"damaged")
    with pytest.raises(SystemExit) as exc:
        run(capsys, "cost", "--local", "--json")
    assert exc.value.code == 8
    assert not json.loads(capsys.readouterr().out)["available"]


def test_text_reports_escape_unprintable_model_and_legacy_encoding(home):
    import contextlib

    class LegacyOutput(io.StringIO):
        @property
        def encoding(self):
            return "cp1252"

        def write(self, value):
            value.encode(self.encoding)
            return super().write(value)

    monitor(home / "monitor.db", [("測試\nmodel", 2, 200, "")])
    out = LegacyOutput()
    with contextlib.redirect_stdout(out):
        for cmd in (["cost", "--by-model"], ["budget", "history"], ["budget", "intelligence"]):
            parser = argparse.ArgumentParser()
            sub = parser.add_subparsers()
            _cli_core._build_budget_parser(sub)
            _cli_core._build_cost_parser(sub)
            args = parser.parse_args(cmd)
            args.func(args)
    assert "2.0000" in out.getvalue()
    assert out.getvalue().count(r"\u6e2c\u8a66\nmodel") == 2


# Spend exactly at the alert percentage in decimal. In binary floating point
# each ratio but the 50 and 100 percent controls falls just below it, so
# 4.52 / 5.65 * 100 is 79.99999999999999.
AT_THRESHOLD = [
    (5.65, 80.0, 4.52),
    (0.2, 75.0, 0.15),
    (0.1, 90.0, 0.09),
    (2.2, 95.0, 2.09),
    (10.0, 50.0, 5.0),
    (3.3, 100.0, 3.3),
]
NEAR_THRESHOLD = {
    "cent below": (lambda at: round(at - 0.01, 2), False),
    "float below": (lambda at: math.nextafter(at, 0), False),
    "exactly at": (lambda at: at, True),
    "float above": (lambda at: math.nextafter(at, math.inf), True),
    "cent above": (lambda at: round(at + 0.01, 2), True),
}


@pytest.mark.parametrize("where", list(NEAR_THRESHOLD))
@pytest.mark.parametrize("limit,percent,at", AT_THRESHOLD)
def test_inclusive_alert_compares_decimal_amounts(home, capsys, limit, percent, at, where):
    move, expected = NEAR_THRESHOLD[where]
    spent = move(at)
    save_budget_config(BudgetConfig(limit, limit, percent))
    monitor(home / "monitor.db", [("model", spent, 200, "provider_usage_rate_estimate")])
    for limits in (
        report(capsys, "budget", "status"),
        report(capsys, "budget", "show"),
        report(capsys, "cost", "show-budget"),
        report(capsys, "cost", "--local")["budget"],
    ):
        for period in ("daily", "monthly"):
            assert limits[period]["spent_usd"] == spent
            assert limits[period]["alert_triggered"] is expected
    assert ("ALERT" in run(capsys, "budget", "status")) is expected
    assert ("ALERT" in run(capsys, "cost", "--local")) is expected
    with closing(BudgetTracker(BudgetConfig(limit, limit, percent))) as tracker:
        tracker.record_spend(spent, request_id="boundary")
        for period in ("daily", "monthly"):
            status = tracker.get_status(period)
            assert status is not None and status.alert_triggered is expected
            assert status.to_dict()["alert_triggered"] is expected


def sqlite_total(amounts):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE t(v REAL)")
        conn.executemany("INSERT INTO t VALUES (?)", [(a,) for a in amounts])
        return conn.execute("SELECT TOTAL(v) FROM t").fetchone()[0]


# Records whose decimal amounts add up to exactly 80 percent of $1.00, and
# controls one cent or one float step away. SQLite 3.40 (Python 3.10) adds
# both exact cases to 0.7999999999999999; later versions add 8 x 0.10 to 0.8.
SUMMED = {
    "0.70 + 0.10": ([0.70, 0.10], True),
    "8 x 0.10": ([0.10] * 8, True),
    "0.70 + 0.09": ([0.70, 0.09], False),
    "float below": ([0.10] * 7 + [math.nextafter(0.10, 0)], False),
    "float above": ([0.10] * 7 + [math.nextafter(0.10, 1)], True),
}


@pytest.mark.parametrize("source", ["monitor", "budget"])
@pytest.mark.parametrize("case", list(SUMMED))
def test_inclusive_alert_adds_records_in_decimal(home, capsys, source, case):
    from tokenpak.cli.commands import budget as command

    amounts, expected = SUMMED[case]
    save_budget_config(BudgetConfig(1.0, 1.0, 80.0))
    if source == "monitor":
        monitor(home / "monitor.db", [("model", amount, 200, "") for amount in amounts])
    else:
        with closing(BudgetTracker(db_path=str(home / "budget.db"))) as tracker:
            for n, amount in enumerate(amounts):
                tracker.record_spend(amount, request_id=str(n), model="model")
    for limits in (
        report(capsys, "budget", "status"),
        report(capsys, "budget", "show"),
        report(capsys, "cost", "show-budget"),
        report(capsys, "cost", "--local")["budget"],
    ):
        for period in ("daily", "monthly"):
            assert limits[period]["source"] == source
            # The total shown stays SQLite's float sum. Only the decision changed.
            assert limits[period]["spent_usd"] == sqlite_total(amounts)
            assert limits[period]["alert_triggered"] is expected
    assert ("ALERT" in run(capsys, "budget", "status")) is expected
    assert ("ALERT" in run(capsys, "cost", "--local")) is expected
    command.print_budget_status()
    progress = [line for line in capsys.readouterr().out.splitlines() if "Progress:" in line]
    assert len(progress) == 2
    assert all(("WARNING" in line) is expected for line in progress)
    with closing(BudgetTracker(BudgetConfig(1.0, 1.0, 80.0))) as tracker:
        for n, amount in enumerate(amounts):
            tracker.record_spend(amount, request_id=str(n))
        for period in ("daily", "monthly"):
            status = tracker.get_status(period)
            assert status is not None and status.alert_triggered is expected
            assert status.spent_usd == tracker.total_spent(period) == sqlite_total(amounts)


@pytest.mark.parametrize(
    "stored,expected",
    [
        ([0.70, 0.10, None], True),  # a missing amount adds nothing, as in SUM
        ([0.70, 0.10, float("nan")], True),  # SQLite stores NaN as NULL
        ([0.70, 0.10, "not a number"], True),  # SUM reads text as 0
        ([0.70, 0.20, -0.10], True),  # a negative correction still counts
        ([0.70, 0.09, False], False),
        ([0.70, True], True),
        ([0.70, 0.10, float("inf")], ValueError),
        ([0.70, 0.10, float("-inf")], ValueError),
    ],
)
def test_sdk_status_adds_stored_amounts_as_sum_reads_them(home, stored, expected):
    # An older ledger without the NOT NULL constraint can hold any of these.
    path = home / "budget.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE tp_spend(request_id TEXT,timestamp TEXT,model TEXT,cost_usd REAL)"
        )
        conn.executemany(
            "INSERT INTO tp_spend VALUES (?, ?, 'm', ?)",
            [(str(n), datetime.now().isoformat(), value) for n, value in enumerate(stored)],
        )
        conn.commit()
    with closing(BudgetTracker(BudgetConfig(1.0, 1.0, 80.0), db_path=str(path))) as tracker:
        if expected is ValueError:
            with pytest.raises(ValueError, match="numeric range"):
                tracker.get_status("daily")
            return
        status = tracker.get_status("daily")
        assert status is not None and status.alert_triggered is expected
        assert status.spent_usd == tracker.total_spent("daily")


def test_decimal_total_adds_printed_amounts_exactly():
    from tokenpak.telemetry._budget_settings import decimal_total

    big, tiny = sys.float_info.max, 5e-324
    assert decimal_total([]) == 0
    assert decimal_total([0.70, 0.10]) == decimal_total([0.10] * 8) == Decimal("0.8")
    assert decimal_total([0.70, -0.10]) == Decimal("0.6")
    assert decimal_total([10**400, 1]) == 10**400 + 1
    assert Fraction(decimal_total([big, tiny])) == Fraction(repr(big)) + Fraction(repr(tiny))
    for invalid in (float("nan"), float("inf"), float("-inf"), True, "0.1", None, Decimal("0.1")):
        assert decimal_total([0.70, invalid]) is None


@pytest.mark.parametrize(
    "spent,label",
    [
        (4.519, ""),  # 79.98 percent is shown as 80.0
        (4.52, "WARNING"),  # exactly 80 percent
        (5.3674, "WARNING"),  # 94.998 percent is shown as 95.0
        (5.3675, "ALERT"),  # exactly 95 percent
        (5.6499, "ALERT"),  # 99.998 percent is shown as 100.0
        (5.65, "OVER BUDGET"),
    ],
)
def test_status_labels_use_unrounded_decimal_spend(home, capsys, spent, label):
    from tokenpak.cli.commands import budget as command

    save_budget_config(BudgetConfig(daily_limit_usd=5.65, alert_at_percent=80))
    monitor(home / "monitor.db", [("model", spent, 200, "")])
    command.print_budget_status()
    progress = next(line for line in capsys.readouterr().out.splitlines() if "Progress:" in line)
    found = [name for name in ("WARNING", "OVER BUDGET", "ALERT") if name in progress]
    assert found == ([label] if label else [])


@pytest.mark.parametrize(
    "projected,status",
    [(0.5599, "OK"), (0.56, "OK"), (0.5601, "CLOSE"), (0.7, "CLOSE"), (0.7001, "OVER BUDGET")],
)
def test_forecast_thresholds_compare_decimal_amounts(monkeypatch, capsys, projected, status):
    from tokenpak.cli.commands import budget as command

    # 0.56 / 0.7 * 100 is 80.00000000000001 in binary floating point.
    forecast = dict.fromkeys(
        ("daily_avg_usd", "already_spent_usd", "projected_additional_usd"), 0.0
    )
    forecast.update(basis_days=7, days_remaining=0, projected_total_usd=projected)
    monkeypatch.setattr(command, "_budget_forecast", lambda period: dict(forecast))
    monkeypatch.setattr(command, "_load_config", lambda: {"monthly_limit_usd": 0.7})
    command.run_budget_cmd(argparse.Namespace(budget_cmd="forecast", raw=False))
    line = next(row for row in capsys.readouterr().out.splitlines() if "Forecast vs" in row)
    assert line.rstrip().endswith(status)


BIG = "1" + "0" * 400  # 10**400 after YAML parsing


@pytest.mark.parametrize("field", ["daily_limit_usd", "alert_at_percent", "warn_at_percent"])
@pytest.mark.parametrize("value", [".nan", ".inf", "-.inf", "-1", BIG, "true", "[]"])
def test_invalid_saved_threshold_fails_closed_in_every_report(home, capsys, field, value):
    values = {"daily_limit_usd": "5.65", "monthly_limit_usd": "5.65", "alert_at_percent": "80"}
    values[field] = value
    path = home / "budget_config.yaml"
    path.write_text("".join(f"{k}: {v}\n" for k, v in values.items()), encoding="utf-8")
    monitor(home / "monitor.db", [("model", 4.52, 200, "")])
    before = path.read_bytes()
    for command in (
        ("budget", "status", "--json"),
        ("cost", "--local", "--json"),
        ("cost", "show-budget", "--json"),
        ("budget", "intelligence", "--raw"),
    ):
        with pytest.raises(SystemExit) as exc:
            run(capsys, *command)
        assert exc.value.code == 8
        payload = json.loads(capsys.readouterr().out)
        assert payload["available"] is False and field in payload["error"]
    assert path.read_bytes() == before


def test_missing_values_on_each_side_of_the_alert_comparison(home, capsys):
    path = home / "budget_config.yaml"
    # No alert percentage: the documented default of 80 applies at its boundary.
    path.write_text("daily_limit_usd: 5.65\n", encoding="utf-8")
    daily = report(capsys, "budget", "status")["daily"]
    assert daily["spent_usd"] is None and daily["alert_triggered"] is None
    monitor(home / "monitor.db", [("model", 4.52, 200, "")])
    daily = report(capsys, "budget", "status")["daily"]
    assert daily["alert_at_percent"] == 80 and daily["alert_triggered"] is True
    # No limit: no budget entry and no alert, whatever was spent.
    path.write_text("alert_at_percent: 0\n", encoding="utf-8")
    assert report(capsys, "budget", "status") == {
        "section": "budget",
        "daily": None,
        "monthly": None,
    }
    assert report(capsys, "cost", "--local")["budget"] == {"daily": None, "monthly": None}
    # No usable spend: neither a measured zero nor an alert.
    path.write_text("daily_limit_usd: 5.65\nalert_at_percent: 0\n", encoding="utf-8")
    (home / "monitor.db").unlink()
    monitor(home / "monitor.db", [("model", None, 200, "")])
    daily = report(capsys, "budget", "status")["daily"]
    assert daily["spent_usd"] is None and daily["alert_triggered"] is None


INVALID = [float("nan"), float("inf"), float("-inf"), -1, 10**400, True, [], None]


@pytest.mark.parametrize(
    "field,value",
    [("daily_limit_usd", v) for v in [*INVALID[:-1], 0]]
    + [("monthly_limit_usd", v) for v in [*INVALID[:-1], 0]]
    + [("alert_at_percent", v) for v in [*INVALID, 100.5]],
)
def test_sdk_status_refuses_values_the_settings_file_refuses(field, value):
    from tokenpak.telemetry._budget_settings import BudgetSettingsError

    config = BudgetConfig(5.65, 5.65, 80.0)
    setattr(config, field, value)
    period = "monthly" if field == "monthly_limit_usd" else "daily"
    with closing(BudgetTracker(config)) as tracker:
        tracker.record_spend(4.52, request_id="r")
        with pytest.raises(BudgetSettingsError, match=field):
            tracker.get_status(period)


def test_sdk_status_reads_numeric_text_like_the_settings_file():
    with closing(BudgetTracker(BudgetConfig("5.65", "5.65", "80"))) as tracker:
        tracker.record_spend(4.52, request_id="r")
        status = tracker.get_status("daily")
        assert status is not None and status.alert_triggered is True
        assert status.limit_usd == 5.65


def test_sdk_status_missing_limit_and_overflowing_spend():
    with closing(BudgetTracker(BudgetConfig(daily_limit_usd=None, monthly_limit_usd=10))) as t:
        assert t.get_status("daily") is None
        t.record_spend(sys.float_info.max, request_id="a")
        t.record_spend(sys.float_info.max, request_id="b")
        with pytest.raises(ValueError, match="numeric range"):
            t.get_status("monthly")


@pytest.mark.parametrize(
    "args,expected",
    [
        ((4.52, 5.65, 80), 0),
        ((4.52, 5.65, 80.0), 0),
        ((math.nextafter(4.52, 0), 5.65, 80), -1),
        ((math.nextafter(4.52, 9), 5.65, 80), 1),
        ((0, 5.65, 0), 0),
        ((0, 5.65, 1e-300), -1),
        ((10**400, 10**400, 100), 0),
        ((10**400 - 1, 10**400, 100), -1),
        ((1.0, 10**400, 0), 1),
        ((1.0, 1e-300, 10**400), -1),
        ((sys.float_info.max, 5e-324, 100), 1),
        ((float("nan"), 5.65, 80), None),
        ((4.52, float("inf"), 80), None),
        ((4.52, 5.65, float("-inf")), None),
        ((-0.01, 5.65, 80), None),
        ((4.52, 0, 80), None),
        ((4.52, -5.65, 80), None),
        ((4.52, 5.65, -1), None),
        ((True, 5.65, 80), None),
        ((4.52, "5.65", 80), None),
        ((4.52, 5.65, None), None),
        ((None, 5.65, 80), None),
        ((4.52, [], 80), None),
        ((Decimal("0.8"), 1.0, 80), 0),
        ((Fraction(4, 5), 1, 80), 0),
        ((Decimal("0.79999999999999999"), 1.0, 80), -1),
        ((4.52, Decimal("5.65"), Fraction(80)), 0),
        ((Decimal("NaN"), 1.0, 80), None),
        ((Decimal("Infinity"), 1.0, 80), None),
        ((Decimal("-0.01"), 1.0, 80), None),
        ((Fraction(-1, 100), 1.0, 80), None),
    ],
)
def test_compare_share_accepts_only_finite_numbers(args, expected):
    from tokenpak.telemetry._budget_settings import compare_share, share_reached

    assert compare_share(*args) == expected
    assert share_reached(*args) is (expected is not None and expected >= 0)


def test_ledger_corrections_from_older_writers_count(home, capsys):
    # 1.35.0's SDK stored negative corrections and its reports added them.
    save_budget_config(BudgetConfig(1.0, 1.0, 80.0))
    ledger(home / "budget.db", 0.90)
    with closing(sqlite3.connect(home / "budget.db")) as conn, conn:
        conn.execute(
            "INSERT INTO tp_spend(request_id, timestamp, model, cost_usd) "
            "SELECT 'correction', timestamp, model, -0.20 FROM tp_spend"
        )
    result = report(capsys, "cost", "--local")
    assert result["source"] == "budget" and result["complete"]
    assert result["spent_usd"] == pytest.approx(0.70)
    assert not result["budget"]["monthly"]["alert_triggered"]
    assert not report(capsys, "budget", "status")["monthly"]["alert_triggered"]
    amounts = sorted(
        float(row["cost_usd"])
        for row in csv.DictReader(io.StringIO(run(capsys, "cost", "--export-csv")))
    )
    assert amounts == [-0.20, 0.90]


def test_a_period_with_only_a_correction_is_below_the_alert(home, capsys):
    save_budget_config(BudgetConfig(1.0, 1.0, 80.0))
    ledger(home / "budget.db", 0.90)
    with closing(sqlite3.connect(home / "budget.db")) as conn, conn:
        (stamp,) = conn.execute("SELECT timestamp FROM tp_spend").fetchone()
        yesterday = (date.fromisoformat(stamp[:10]) - timedelta(days=1)).isoformat()
        conn.execute("UPDATE tp_spend SET timestamp = ?", (yesterday + stamp[10:],))
        conn.execute(
            "INSERT INTO tp_spend(request_id, timestamp, model, cost_usd) "
            "VALUES ('correction', ?, 'ledger-only', -0.20)",
            (stamp,),
        )
    daily = report(capsys, "budget", "status")["daily"]
    assert daily["complete"] and daily["spent_usd"] == pytest.approx(-0.20)
    assert daily["alert_triggered"] is False
    assert report(capsys, "cost", "--local")["budget"]["daily"]["alert_triggered"] is False
    bars = [line.strip() for line in run(capsys, "budget", "status").splitlines() if "[" in line]
    assert bars and all(len(bar) == 32 for bar in bars)


@pytest.mark.parametrize("content", ["empty", "no requests table"])
def test_override_without_monitor_records_reads_the_ledger(home, capsys, monkeypatch, content):
    override = home / "override.db"
    if content == "empty":
        override.write_bytes(b"")
    else:
        with closing(sqlite3.connect(override)) as conn:
            conn.execute("CREATE TABLE notes(x)")
    monkeypatch.setenv("TOKENPAK_DB", str(override))
    save_budget_config(BudgetConfig(10.0, 10.0, 80.0))
    ledger(home / "budget.db", 2.0)
    assert report(capsys, "cost", "--local")["spent_usd"] == 2.0
    monthly = report(capsys, "budget", "status")["monthly"]
    assert monthly["source"] == "budget" and monthly["spent_usd"] == 2.0
    assert monthly["alert_triggered"] is False
    rows = list(csv.DictReader(io.StringIO(run(capsys, "cost", "--export-csv"))))
    assert [float(row["cost_usd"]) for row in rows] == [2.0]
