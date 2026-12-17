# SPDX-License-Identifier: Apache-2.0
"""Keep the cost summary, budgets, model breakdown, history and CSV in agreement."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta

import pytest

from tokenpak import _cli_core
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


def test_changing_overrides_do_not_fall_back_to_another_monitor(home, capsys, monkeypatch):
    monitor(home / "monitor.db", [("default", 3, 200, "")])
    other = home / "other.db"
    monitor(other, [("other", 7, 200, "")])
    monkeypatch.setenv("TOKENPAK_MONITOR_DB", str(other))
    assert report(capsys, "cost", "--local")["spent_usd"] == 7

    empty = home / "unused" / "monitor.db"
    monkeypatch.setenv("TOKENPAK_DB", str(empty))
    assert report(capsys, "cost", "--local")["spent_usd"] is None
    assert report(capsys, "budget", "history")["entries"] == []
    assert not empty.parent.exists()

    monkeypatch.delenv("TOKENPAK_DB")
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "other"
    monkeypatch.delenv("TOKENPAK_MONITOR_DB")
    assert report(capsys, "budget", "history")["entries"][0]["model"] == "default"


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
