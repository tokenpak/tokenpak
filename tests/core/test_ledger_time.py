# SPDX-License-Identifier: Apache-2.0
"""Readers of ``requests.timestamp`` agree with its writer in every time zone.

The zone of a process is fixed when it starts, so each zone runs in a child
that writes rows the way ``Monitor`` does and reports what its readers see.
The zone strings have no daylight saving time, which both the Windows and the
POSIX C library accept.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tokenpak.core._ledger_time import local_cutoff, request_epoch, requests_since

_CHILD = r"""
import contextlib, io, json, sqlite3, sys, time, urllib.request
from contextlib import closing
from datetime import datetime, timedelta

from tokenpak.cli import _impl
from tokenpak.cli.commands import optimize, savings, status
from tokenpak.proxy import app_endpoints, forecast_endpoint, reroute
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard import rolling_caps, session_state
from tokenpak.telemetry.pricing_rates import calculate_fleet_savings

db = sys.argv[1]
model = "claude-sonnet-4-6"
monitor = Monitor(db)
assert monitor.log(
    model=model, input_tokens=1, output_tokens=1, cost=1.0, latency_ms=100,
    status_code=200, endpoint="/v1/messages", session_id="writer", cache_read_tokens=1_000_000,
) is None
assert monitor.flush(timeout=10)

now = datetime.now()
with closing(sqlite3.connect(db)) as conn:
    stamp = conn.execute("SELECT timestamp FROM requests").fetchone()[0]
    for hours in (2, 23, 25, 30 * 24 - 3, 30 * 24 + 3):
        conn.execute(
            "INSERT INTO requests (timestamp, model, request_type, input_tokens, output_tokens,"
            " estimated_cost, latency_ms, status_code, endpoint, session_id, cache_read_tokens)"
            " VALUES (?, ?, 'chat', ?, 1, 1.0, 900, 200, '', 'old', 1000000)",
            ((now - timedelta(hours=hours)).isoformat(), model if hours < 100 else f"claude-opus-9-{hours}", hours),
        )
    conn.commit()

def count(where, params):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM requests {where}", params).fetchone()[0]

def requests(period):
    # Without a row in the window the report has no model list.
    return sum(row["requests"] for row in status._calculate_fleet_savings(db, period).get("models", []))

def forecast_rows(hours):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        cols = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
        return len(forecast_endpoint._fetch_recent_rows(conn, cols, model=model, window_hours=hours))

def fleet_days(query, days):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return sum(row["requests"] for row in query(conn, days))

def rollup_status(**window):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return status._query_rollup_daily_tip_attribution(conn, **window)["requests"]

def rollup_expected(start):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT SUM(requests) FROM rollup_daily WHERE date >= ?", (start.date().isoformat(),)
        ).fetchone()[0]

def no_proxy(*args, **kwargs):
    raise OSError("no proxy in this test")

def request_time():
    # The report takes the latency from the ledger when the proxy does not run.
    urllib.request.urlopen = no_proxy
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        status.run(db_path=db)
    return next(x for x in out.getvalue().splitlines() if "Request time" in x).split()[2:]

def calendar():
    # Pairs of reported and expected counts, all for one local day.
    while True:
        now = datetime.now()
        since_yesterday = count(
            "WHERE date(timestamp) >= ?", ((now - timedelta(days=1)).date().isoformat(),)
        )
        pairs = {
            "fleet": [
                fleet_days(_impl._query_live_fallback, 0),
                count("WHERE date(timestamp) = ?", (now.date().isoformat(),)),
            ],
            "fleet_rollup": [fleet_days(_impl._query_rollup, 0), rollup_expected(now)],
            "fleet_rollup_all": [fleet_days(_impl._query_rollup, 10**12), 100],
            "fleet_all": [fleet_days(_impl._query_live_fallback, 10**12), count("", ())],
            "savings": [savings._query_savings("24h")["requests"], since_yesterday],
            "savings_models": [
                sum(row["requests"] for row in savings._query_by_model("24h")), since_yesterday,
            ],
            "rollup_hour": [rollup_status(hours=1), rollup_expected(now - timedelta(hours=1))],
            "rollup_day": [rollup_status(days=1), rollup_expected(now - timedelta(days=1))],
            "rollup_week": [rollup_status(days=7), rollup_expected(now - timedelta(days=7))],
            "rollup_all": [rollup_status(days=10**12), 100],
        }
        if datetime.now().date() == now.date():
            return pairs

def redundancy():
    # Two equal requests today, and a group of rows on each side of the limit of seven days.
    while True:
        now = datetime.now()
        noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
        stamps = [now] * 2 + [noon - timedelta(days=7)] * 50 + [noon - timedelta(days=8)] * 50
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM requests WHERE session_id = 'extra'")
            conn.executemany(
                "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, session_id)"
                " VALUES (?, 'equal', 70, 7, 'extra')",
                [(stamp.isoformat(),) for stamp in stamps],
            )
            conn.commit()
        found = optimize._analyze_redundancy()
        if datetime.now().date() == now.date():
            return found

# Without the table of days, which has its own numbers.
status_window = {h: status._query_tip_cache_attribution(db, hours=h)["requests"] for h in (1, 24)}

with closing(sqlite3.connect(db)) as conn:
    conn.execute(
        "CREATE TABLE rollup_daily (date TEXT, agent_id TEXT, host TEXT, model TEXT,"
        " requests INTEGER, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_creation_tokens INTEGER, estimated_cost REAL, would_have_saved INTEGER,"
        " platform_cache_tokens INTEGER)"
    )
    conn.executemany(
        "INSERT INTO rollup_daily VALUES (?, 'a', 'h', 'm', 10, 1, 1, 1, 1, 1.0, 1, 1)",
        [((now - timedelta(days=d)).date().isoformat(),) for d in range(10)],
    )
    conn.commit()

sent = []
app_endpoints._send_json = lambda handler, code, body: sent.append(body)
app_endpoints._handle_models_list(None, {})
optimize._monitor_db = lambda: db
savings._MONITOR_DB = db
pricing = {period: calculate_fleet_savings(db, period) for period in ("1h", "24h")}
print(json.dumps({
    "offset": datetime.now().astimezone().utcoffset().total_seconds(),
    "writer_stamp": stamp,
    "status": {period: requests(period) for period in ("1h", "24h", "3h_custom")},
    "status_window": status_window,
    "pricing": {period: pricing[period]["total_requests"] for period in pricing},
    "saved": [pricing["1h"]["velocity"][key] for key in ("last_hour_saved", "last_24h_saved")],
    "forecast": {h: forecast_rows(h) for h in (1, 24)},
    "observed_models": sorted(m["id"] for m in json.loads(json.dumps(sent[0], default=list)).get("models", []) if "opus-9-" in m["id"]),
    "reroute_age": reroute._read_session_cache_context(db, "writer")[:2],
    "rolling": rolling_caps.compute_rolling_usage("", 3600, monitor_db_path=db)["fleet_cost_usd"],
    "session_cost": session_state.session_cumulative_cost("writer", window_seconds=3600, monitor_db_path=db),
    "request_time": request_time(),
    "calendar": calendar(),
    "redundancy": redundancy(),
}))
monitor.stop()
"""


def _other_day_zone() -> str:
    """A zone whose local date is not the UTC date right now."""
    return "AAA12" if datetime.now(timezone.utc).hour < 12 else "AAA-14"


@pytest.fixture(scope="module", params=["UTC0", "PST8", "JST-9", "other-day"])
def report(request, tmp_path_factory):
    home = tmp_path_factory.mktemp("zone")
    zone = _other_day_zone() if request.param == "other-day" else request.param
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TOKENPAK_") and key != "TZ"
    }
    env.update(TZ=zone, HOME=str(home), USERPROFILE=str(home), TOKENPAK_HOME=str(home / "tpk"))
    (home / "tpk").mkdir()
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, str(home / "tpk" / "monitor.db")],
        env=env,
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.splitlines()[-1])
    expected = {"UTC0": 0, "PST8": -8, "JST-9": 9, "AAA12": -12, "AAA-14": 14}[zone]
    assert result["offset"] == expected * 3600, "the child did not run in the requested zone"
    return result


def test_writer_still_stamps_a_local_clock_without_zone(report):
    assert report["writer_stamp"][10] == "T"
    assert datetime.fromisoformat(report["writer_stamp"]).tzinfo is None


def test_windows_hold_only_their_own_hours(report):
    assert report["status"] == {"1h": 1, "24h": 3, "3h_custom": 2}
    assert report["status_window"] == {"1": 1, "24": 3}
    assert report["pricing"] == {"1h": 1, "24h": 3}
    assert report["forecast"] == {"1": 1, "24": 3}
    last_hour, last_day = report["saved"]
    assert 0 < last_hour < last_day


def test_models_seen_in_the_last_thirty_days(report):
    assert report["observed_models"] == ["claude-opus-9-717"]


def test_a_request_from_this_moment_is_a_warm_session(report):
    state, age = report["reroute_age"]
    assert state == "warm"
    assert 0 <= age < 60


def test_spend_limits_see_the_last_hour_only(report):
    assert report["rolling"] == 1.0
    assert report["session_cost"] == 1.0


def test_calendar_days_are_local(report):
    assert {name: found for name, (found, _) in report["calendar"].items()} == {
        name: expected for name, (_, expected) in report["calendar"].items()
    }


def test_the_status_report_measures_the_last_hour_only(report):
    assert report["request_time"] == ["100ms", "(last", "hour)"]


def test_redundancy_is_counted_per_local_day(report):
    found = report["redundancy"]
    assert found["duplicate_memory_blocks"] == 1
    assert found["redundant_tokens"] == 2 * 77
    assert found["expired_telemetry_caches"] == 1


def test_a_window_that_starts_in_the_repeated_hour_holds_all_of_it():
    """On 2026-11-01 the clock in this zone goes from 01:59 PDT back to 01:00 PST."""
    child = """
import json
from tokenpak.core._ledger_time import local_cutoff, requests_since
second_pass = 1793525400  # 09:30 UTC, 01:30 PST
print(json.dumps([
    [local_cutoff(3600, now=now), requests_since(3600, now=now)[1][1]]
    for now in (second_pass - 3600, second_pass, second_pass + 3600, second_pass + 86400)
]))
"""
    # The POSIX C library needs the rule: without it some hosts stay on standard
    # time. The Windows one knows only the short form.
    zone = "PST8PDT" if os.name == "nt" else "PST8PDT,M3.2.0,M11.1.0"
    env = {**os.environ, "TZ": zone}
    done = subprocess.run(
        [sys.executable, "-c", child],
        env=env,
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    expected = [
        "2026-11-01T00:30:00",  # 01:30 PDT, the first pass
        "2026-11-01T01:00:00",  # 01:30 PST: the window began in the first pass
        "2026-11-01T01:30:00",  # 02:30 PST
        "2026-11-02T00:30:00",
    ]
    assert json.loads(done.stdout) == [[start, start] for start in expected]


def test_epoch_reads_each_recorded_shape():
    moment = 1_765_000_000.0
    utc = datetime.fromtimestamp(moment, timezone.utc)
    shapes = [
        datetime.fromtimestamp(moment).isoformat(),  # Monitor
        utc.strftime("%Y-%m-%d %H:%M:%S"),  # SQLite datetime('now')
        utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        utc.isoformat(),
        f"  {utc.isoformat()}  ",
    ]
    assert [request_epoch(shape) for shape in shapes] == [moment] * len(shapes)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        " ",
        "Z",
        "now",
        "2026-13-01T00:00:00",
        "\ud800",
        0,
        1.5,
        float("nan"),
        True,
        b"2026",
        [],
    ],
)
def test_epoch_of_an_unreadable_value_is_none(value):
    assert request_epoch(value) is None


def test_since_covers_both_naive_shapes_and_keeps_the_index(tmp_path):
    import sqlite3
    from contextlib import closing

    now = 1_765_000_000.0

    def rows(age):
        at = now - age
        return [
            datetime.fromtimestamp(at).isoformat(),
            datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        ]

    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn:
        conn.execute("CREATE TABLE requests (timestamp TEXT, age INTEGER)")
        conn.execute("CREATE INDEX idx_ts ON requests(timestamp)")
        for age in (10, 3590, 3610, 86_390, 86_410):
            conn.executemany("INSERT INTO requests VALUES (?, ?)", [(t, age) for t in rows(age)])
        conn.execute("INSERT INTO requests VALUES (NULL, -1)")
        for seconds, ages in ((3600, [10, 3590]), (86_400, [10, 3590, 3610, 86_390])):
            condition, params = requests_since(seconds, now=now)
            found = conn.execute(
                f"SELECT age FROM requests WHERE {condition} ORDER BY age", params
            ).fetchall()
            assert [age for (age,) in found] == sorted(ages * 2)
            plan = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT age FROM requests WHERE {condition}", params
            ).fetchall()
            assert "idx_ts" in str(plan)


@pytest.mark.parametrize("seconds", [10**12, 10**400, float("inf"), float("nan")])
def test_since_a_time_before_every_request_selects_all(seconds):
    assert requests_since(seconds) == ("timestamp IS NOT NULL", [])
    assert local_cutoff(seconds) == ""
