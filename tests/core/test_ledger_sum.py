"""A total that cannot be counted is never 0, whatever the SQLite version says."""

from __future__ import annotations

import datetime
import math
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.core._ledger_sum import sum_sql, total_sql

BIG, INF = sys.float_info.max, math.inf
#: The first sum is NULL on some versions of SQLite and infinity on others, the second is
#: NULL on all versions, and the others are infinity, also a negative one.
UNCOUNTABLE = [(BIG, BIG), (INF, -INF), (INF, 1.0), (-INF, 1.0), (-BIG, -BIG)]
ROOT = Path(__file__).resolve().parents[2]


def _sum(values, **kwargs):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.executemany("INSERT INTO t VALUES (?)", [(value,) for value in values])
        return conn.execute(
            f"SELECT {sum_sql('x', **kwargs)}, SUM(x), {total_sql('x')} FROM t"
        ).fetchone()


@pytest.mark.parametrize("values", UNCOUNTABLE)
def test_a_sum_that_cannot_be_counted_is_infinite(values):
    ours, _, total = _sum(values)
    assert ours == total == INF


@pytest.mark.parametrize("values", [(0.1, 0.2, 0.7), (1, 2), (None, 1.5), (-1.5, 1), (0,), (BIG,)])
def test_a_normal_sum_is_the_sum_of_sqlite(values):
    ours, theirs, total = _sum(values)
    assert (total, type(total)) == (theirs, float)
    assert (ours, type(ours)) == (theirs, type(theirs))


@pytest.mark.parametrize("values", [(), (None, None)])
def test_no_amount_is_the_empty_value(values):
    assert _sum(values)[0] == _sum(values)[2] == 0
    assert _sum(values, empty="NULL")[0] is None


@pytest.mark.parametrize("values", UNCOUNTABLE)
def test_the_budget_does_not_pass(tmp_path, values):
    from tokenpak.telemetry.budget import BudgetConfig, BudgetTracker

    with closing(BudgetTracker(BudgetConfig(5.0, 5.0, 80.0), str(tmp_path / "b.db"))) as tracker:
        for number in range(2):
            tracker.record_spend(1.0, request_id=str(number))
        with closing(sqlite3.connect(tmp_path / "b.db")) as conn, conn:
            for number, value in enumerate(values):
                conn.execute("UPDATE tp_spend SET cost_usd=? WHERE request_id=?", (value, number))
        assert tracker.total_spent("daily") == INF
        assert tracker.is_budget_exceeded()
        with pytest.raises(ValueError, match="numeric range"):
            tracker.get_status("daily")


@pytest.mark.parametrize("values", UNCOUNTABLE)
def test_the_alert_of_the_proxy_fires(tmp_path, values):
    from tokenpak.proxy.monitor import Monitor

    path = tmp_path / "monitor.db"
    monitor = Monitor(str(path))
    try:
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executemany(
                "INSERT INTO requests (timestamp, model, estimated_cost) VALUES (?, 'm', ?)",
                [(datetime.datetime.now().isoformat(), value) for value in values],
            )
        monitor._check_budget_alert(0.0, 5.0, 80.0)
        status = monitor.get_budget_alert_status(5.0, 80.0)
        assert status["alert_triggered"] and status["last_alert_at"]
        assert status["remaining_usd"] == 0.0
    finally:
        monitor.stop(timeout=20)


@pytest.mark.parametrize("values", UNCOUNTABLE)
def test_the_daily_spend_of_the_companion_is_above_each_budget(tmp_path, values):
    from tokenpak.companion import _sqlite

    today = datetime.date.today().isoformat()
    with closing(sqlite3.connect(tmp_path / "budget.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE companion_costs (session_id, timestamp, model, estimated_cost, date, kind)"
        )
        conn.executemany(
            "INSERT INTO companion_costs VALUES ('s', 1, 'm', ?, ?, 'actual')",
            [(value, today) for value in values],
        )
        assert conn.execute(_sqlite.DAILY_SPEND_SQL, (today,)).fetchone()[0] == INF
    assert _sqlite.daily_spend_with_pending(tmp_path / "budget.db", tmp_path, today) == INF


@pytest.mark.parametrize("values", [(2**63 - 1, 1), *UNCOUNTABLE])
def test_the_dashboard_says_that_its_totals_are_not_available(tmp_path, values):
    """Only whole numbers can be too large for a sum. Other values are no counts of tokens."""
    from tokenpak.proxy._dashboard_summary import window_totals

    path = tmp_path / "monitor.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp, model, status_code, estimated_cost,"
            " cache_read_tokens, compressed_tokens, input_tokens)"
        )
        conn.executemany(
            "INSERT INTO requests VALUES (?, 'm', 200, 1.0, ?, 0, 1)",
            [(datetime.datetime.now().isoformat(), value) for value in values],
        )
    totals = window_totals(str(path), 24, 0.0)
    assert totals["window"]["available"] is (values in UNCOUNTABLE)
    if values in UNCOUNTABLE:
        assert totals["savings"]["other_cache"] == {"tokens": 0, "usd": 0.0}


def test_the_savings_command_shows_no_number(tmp_path, monkeypatch, capsys):
    from tokenpak import _cli_core

    totals = {"actual_cost": INF, "savings_amount": 0.0, "observations": 2}
    totals |= dict.fromkeys(
        ("priced_observations", "cache_hit_rate", "compressed_tokens", "cache_read"), 0
    )
    totals |= {"priced_observations": 2, "total_input": 2, "total_output": 2}
    monkeypatch.setattr(_cli_core, "_monitor_db_savings", lambda days: totals)
    _cli_core.cmd_savings(SimpleNamespace())
    output = capsys.readouterr().out
    assert "n/a" in output and "inf" not in output and "$" not in output


def test_a_cost_trigger_fires():
    from tokenpak.orchestration.triggers.matcher import match_event

    assert match_event("cost:daily>5", f"cost:daily>{INF:.2f}")
    assert not match_event("cost:daily>5", "cost:daily>4.99")


def test_savings_that_cannot_be_counted_reach_no_milestone(tmp_path):
    from tokenpak.telemetry import milestones
    from tokenpak.telemetry.storage import TelemetryDB

    path = str(tmp_path / "telemetry.db")
    TelemetryDB(path).close()
    with closing(sqlite3.connect(path)) as conn, conn:
        for number in range(2):
            conn.execute(
                "INSERT INTO tp_events (trace_id, ts, event_type) VALUES (?, 1, 'request_end')",
                (str(number),),
            )
            conn.execute(
                "INSERT INTO tp_costs (trace_id, savings_total) VALUES (?, ?)", (str(number), BIG)
            )
    found = milestones.check_and_create_milestones(path)
    assert "savings_usd" not in {milestone.milestone_type for milestone in found}


#: Sums that no price or usage count goes into. SQLite refuses an integer sum that is too
#: large with an error, so these cannot become 0.
_INTEGERS_ONLY = {
    "core/registry/__init__.py": 2,  # Tokens of the indexed files.
    "vault/sqlite_backend.py": 2,  # Terms and tokens of the indexed blocks.
    "proxy/embedding_cache.py": 1,  # Bytes of the cached vectors.
    "proxy/cache_stats.py": 2,  # Number of cache hits.
    "telemetry/_spend_report.py": 1,  # Number of failed requests.
    "telemetry/storage.py": 1,  # Tokens of the segments of one trace.
    "telemetry/storage_usage.py": 1,  # The same.
}


def test_no_other_sum_reads_an_uncountable_total_as_zero():
    found = {}
    for path in sorted((ROOT / "tokenpak").rglob("*.py")):
        name = path.relative_to(ROOT / "tokenpak").as_posix()
        if name.startswith("proxy/tokenpak_guard/"):
            continue
        count = len(re.findall(r"COALESCE\(\s*SUM\(", path.read_text(encoding="utf-8")))
        if count:
            found[name] = count
    found.pop("core/_ledger_sum.py")  # Its text names the fault.
    assert found == _INTEGERS_ONLY
