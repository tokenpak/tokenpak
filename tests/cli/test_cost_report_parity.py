# SPDX-License-Identifier: Apache-2.0
"""Cases the reports on origin/main already got right.

These tests use only interfaces that also exist on origin/main, so they pass
against its code. They guard the budget alert and monitor selection changes
on this branch against regressions.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sqlite3
from contextlib import closing
from datetime import date

import pytest

from tokenpak import _cli_core
from tokenpak.core.paths import get_db_path
from tokenpak.telemetry import budget as budget_module
from tokenpak.telemetry.budget import BudgetConfig, BudgetTracker, save_budget_config


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB", "TOKENPAK_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TOKENPAK_PORT", "0")
    # Never reach a running proxy. Report that none is running.
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda *args, **kwargs: None)
    monkeypatch.setattr(budget_module, "_tracker", None, raising=False)
    return tmp_path


def run(*argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    _cli_core._build_budget_parser(sub)
    _cli_core._build_cost_parser(sub)
    args = parser.parse_args(list(argv))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        args.func(args)
    return out.getvalue()


def monitor(db, amounts):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT,"
            " estimated_cost REAL, status_code INTEGER, cost_basis TEXT,"
            " input_tokens INTEGER DEFAULT 100, output_tokens INTEGER DEFAULT 20,"
            " agent_id TEXT DEFAULT 'a')"
        )
        conn.executemany(
            "INSERT INTO requests(timestamp, model, estimated_cost, status_code, cost_basis)"
            " VALUES (?, 'model', ?, 200, '')",
            [(date.today().isoformat(), amount) for amount in amounts],
        )
        conn.commit()


# Exactly 80 percent of $1.00 in decimal. SQLite 3.40 adds both to
# 0.7999999999999999; main's float ratio then rounded up to 80.0.
SUMMED = {"0.70 + 0.10": [0.70, 0.10], "8 x 0.10": [0.10] * 8}


@pytest.mark.parametrize("case", list(SUMMED))
def test_ledger_alert_counts_spend_from_several_records(case):
    amounts = SUMMED[case]
    config = BudgetConfig(1.0, 1.0, 80.0)
    save_budget_config(config)
    with closing(BudgetTracker(config, db_path=str(get_db_path("budget.db")))) as tracker:
        for n, amount in enumerate(amounts):
            tracker.record_spend(amount, request_id=str(n), model="model")
        for period in ("daily", "monthly"):
            status = tracker.get_status(period)
            assert status is not None and status.alert_triggered is True
    assert "ALERT" in run("budget", "status").splitlines()[0]
    payload = json.loads(run("cost", "--json"))
    assert payload["budget"]["daily"]["alert_triggered"] is True


@pytest.mark.parametrize("case", list(SUMMED))
def test_monitor_status_labels_count_spend_from_several_records(home, case):
    from tokenpak.cli.commands import budget as command

    (home / "budget_config.yaml").write_text(
        "daily_limit_usd: 1.0\nmonthly_limit_usd: 1.0\nalert_at_percent: 80\n", encoding="utf-8"
    )
    monitor(home / "monitor.db", SUMMED[case])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        command.print_budget_status()
    progress = [line for line in out.getvalue().splitlines() if "Progress:" in line]
    assert len(progress) == 2 and all("WARNING" in line for line in progress)


def test_missing_override_reads_the_monitor_the_proxy_writes(home, monkeypatch):
    monitor(home / "monitor.db", [4.52])
    monkeypatch.setenv("TOKENPAK_DB", str(home / "missing" / "monitor.db"))
    assert json.loads(run("cost", "--json"))["spent_usd"] == 4.52
