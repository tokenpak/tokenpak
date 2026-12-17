# SPDX-License-Identifier: Apache-2.0
"""Reports read subscription-only and pre-1.19 monitor histories correctly.

Monitor writers stored the request's full input in ``input_tokens``, with the
provider's cache counts beside it. Releases before 1.19.0 stored a message-text
estimate, which can be smaller than the provider's cache counts for the system
prompt and tools; such a row keeps the separate-count reading, in which its
input is uncached. Tests named ``test_same_as_main_*`` pin values that
origin/main also returns. This file imports only modules that exist there.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from tokenpak.proxy import forecast_endpoint as forecast
from tokenpak.proxy.cache_audit import run_cache_audit

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL = "claude-sonnet-4-5"
_EMPTY = "No savings data yet. Run your first request through the proxy to start tracking."

# The requests table that TokenPak 1.18.2 created (tokenpak/proxy/monitor.py).
_TABLE_1_18_2 = """CREATE TABLE requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, model TEXT NOT NULL,
    request_type TEXT, input_tokens INTEGER, output_tokens INTEGER, estimated_cost REAL,
    latency_ms INTEGER, status_code INTEGER, endpoint TEXT, compilation_mode TEXT,
    protected_tokens INTEGER, compressed_tokens INTEGER, injected_tokens INTEGER DEFAULT 0,
    injected_sources TEXT DEFAULT '', cache_read_tokens INTEGER DEFAULT 0,
    cache_creation_tokens INTEGER DEFAULT 0, would_have_saved INTEGER DEFAULT 0,
    cache_origin TEXT DEFAULT 'unknown', user_id TEXT DEFAULT '',
    cache_creation_ephemeral_1h_tokens INTEGER DEFAULT 0,
    cache_creation_ephemeral_5m_tokens INTEGER DEFAULT 0, ttl_attribution TEXT DEFAULT NULL,
    session_id TEXT DEFAULT '', agent_id TEXT DEFAULT '', cycle_id TEXT DEFAULT '',
    attribution_source TEXT DEFAULT '', reasoning_tokens INTEGER DEFAULT NULL,
    visible_output_tokens INTEGER DEFAULT NULL, total_billable_tokens INTEGER DEFAULT NULL,
    reasoning_effort TEXT DEFAULT '', reasoning_usage_source TEXT DEFAULT '',
    provider_usage_ref TEXT DEFAULT '', stream_mode TEXT DEFAULT '',
    event_transform_applied INTEGER DEFAULT 0, stop_reason TEXT DEFAULT '')"""

# (input, cache read, cache write): reuse of 80% of a full input, cache counts
# that exceed the recorded input (read as separate counts: 8,000 of 14,000),
# and a request without a cache hit.
_FULL = (10_000, 8_000, 1_000)
_INCONSISTENT = (5_000, 8_000, 1_000)
_MISS = (4_000, 0, 0)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".tpk").mkdir(parents=True)
    (home / ".tpk" / ".seen_intro").touch()  # suppress the first-run banner
    return home


def _history_1_18_2(path: Path, rows, *, migrate: bool = False) -> Path:
    """Write rows the way the 1.18.2 proxy did, optionally opened by today's monitor."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(_TABLE_1_18_2)
        conn.executemany(
            """INSERT INTO requests (timestamp, model, request_type, input_tokens, output_tokens,
               estimated_cost, latency_ms, status_code, endpoint, compressed_tokens,
               cache_read_tokens, cache_creation_tokens, cache_origin, session_id)
               VALUES (?, ?, 'chat', ?, 50, 0.25, 400, 200, 'never-shown', 0, ?, ?, 'proxy', 's')""",
            [(datetime.now().isoformat(), MODEL, *row) for row in rows],
        )
        conn.commit()
    if migrate:
        from tokenpak.proxy.monitor import Monitor

        Monitor(path).stop()  # adds the provider columns with their '' defaults
        with closing(sqlite3.connect(path)) as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
            assert {"provider_usage_source", "provider_usage_provider"} <= columns
            assert conn.execute(
                "SELECT DISTINCT provider_usage_source FROM requests"
            ).fetchall() == [("",)]
    return path


def _tokenpak(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_PORT="1",  # nothing listens here
        TOKENPAK_NONINTERACTIVE="1",
        NO_COLOR="1",
        PYTHONIOENCODING="utf-8:strict",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        env=env,
        capture_output=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        timeout=90,
    )
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _strict_json(text: str):
    def reject(value):
        raise ValueError(f"Nonstandard JSON number: {value}")

    return json.loads(text, parse_constant=reject)


# ---------------------------------------------------------------------------
# Input reuse on histories from the 1.18.2 proxy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("migrate", [False, True], ids=["1.18.2-table", "migrated-table"])
def test_input_reuse_subtracts_cache_counts_from_full_input(tmp_path, migrate):
    """Regression: 10,000 input, 8,000 read and 1,000 written was 42.11% reuse, not 80%."""
    home = _home(tmp_path)
    db = _history_1_18_2(home / ".tpk" / "monitor.db", [_FULL, _MISS], migrate=migrate)

    report = run_cache_audit(db, hours=24)
    summary = report["summary"]
    assert summary["cache_read_share"] == round(8_000 / 14_000, 4)
    assert summary["share_samples"] == 2
    assert summary["input_mix"] == {
        "cache_read_tokens": 8_000,
        "cache_creation_tokens": 1_000,
        "uncached_input_tokens": 5_000,
    }
    assert summary["uncached_input_tokens"] == 5_000
    assert report["models"][0]["median_cache_read_share"] == 0.8

    (model,) = json.loads(_tokenpak(home, "models", "--raw").stdout)
    assert model["cache_read_share"] == summary["cache_read_share"]
    assert model["share_samples"] == 2 and model["input_tokens"] == 14_000

    assert forecast.estimate_cache_read_share(MODEL, db) == 0.8
    assert forecast.estimate_cache_read_share(MODEL, db, session_id="s") == 0.8


@pytest.mark.parametrize("migrate", [False, True], ids=["1.18.2-table", "migrated-table"])
def test_cache_counts_above_the_recorded_input_use_separate_counts(tmp_path, migrate):
    home = _home(tmp_path)
    db = _history_1_18_2(home / ".tpk" / "monitor.db", [_FULL, _INCONSISTENT], migrate=migrate)

    report = run_cache_audit(db, hours=24)
    summary = report["summary"]
    assert summary["requests"] == summary["cache_hit_requests"] == 2
    assert summary["cache_read_share"] == round(16_000 / 24_000, 4)
    assert summary["share_samples"] == 2
    assert summary["input_mix"] == {
        "cache_read_tokens": 16_000,
        "cache_creation_tokens": 2_000,
        "uncached_input_tokens": 6_000,
    }
    assert summary["uncached_input_tokens"] == 6_000
    assert report["models"][0]["median_cache_read_share"] == round((0.8 + 8 / 14) / 2, 4)

    (model,) = json.loads(_tokenpak(home, "models", "--raw").stdout)
    assert model["cache_read_share"] == summary["cache_read_share"]
    assert model["share_samples"] == 2
    assert model["requests"] == 2 and model["input_tokens"] == 15_000

    assert forecast.estimate_cache_read_share(MODEL, db) == round((0.8 + 8 / 14) / 2, 4)


def test_forecast_reads_both_conventions_on_a_schema_without_the_cache_write_column(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE requests (model TEXT, input_tokens INTEGER, cache_read_tokens INTEGER)"
        )
        # A full input of 10,000 with 8,000 read (0.8), and a read above the
        # recorded input, read as separate counts (6,000 of 8,000).
        conn.executemany(
            "INSERT INTO requests VALUES (?, ?, ?)", [(MODEL, 10_000, 8_000), (MODEL, 2_000, 6_000)]
        )
        conn.commit()
    assert forecast.estimate_cache_read_share(MODEL, path) == round((0.8 + 0.75) / 2, 4)


@pytest.mark.parametrize("migrate", [False, True], ids=["1.18.2-table", "migrated-table"])
def test_same_as_main_shares_when_cache_exceeds_the_recorded_input(tmp_path, migrate):
    db = _history_1_18_2(tmp_path / "monitor.db", [_INCONSISTENT, _MISS], migrate=migrate)
    report = run_cache_audit(db, hours=24)
    assert report["summary"]["uncached_input_tokens"] == 9_000
    assert report["models"][0]["median_cache_read_share"] == round(8 / 14, 4)
    assert forecast.estimate_cache_read_share(MODEL, db) == round(8 / 14, 4)
    assert forecast.estimate_cache_read_share(MODEL, db, session_id="s") == round(8 / 14, 4)


@pytest.mark.parametrize(
    ("source", "provider"),
    [("provider_usage_object", "example-gateway"), ("unavailable", "anthropic")],
    ids=["undeclared-provider", "usage-unavailable"],
)
def test_same_as_main_shares_for_provenance_rows_on_the_recorded_input(tmp_path, source, provider):
    """Rows with provenance but no provider total use the recorded input, as main does."""
    db = _history_1_18_2(tmp_path / "monitor.db", [_INCONSISTENT, _MISS], migrate=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            """UPDATE requests SET provider_usage_source = ?, provider_usage_provider = ?,
               provider_input_tokens = input_tokens,
               provider_cache_read_tokens = cache_read_tokens,
               provider_cache_creation_tokens = cache_creation_tokens""",
            (source, provider),
        )
        conn.commit()
    report = run_cache_audit(db, hours=24)
    assert report["summary"]["uncached_input_tokens"] == 9_000
    assert report["models"][0]["median_cache_read_share"] == round(8 / 14, 4)
    assert forecast.estimate_cache_read_share(MODEL, db) == round(8 / 14, 4)
    assert forecast.estimate_cache_read_share(MODEL, db, session_id="s") == round(8 / 14, 4)


def test_same_as_main_cache_audit_counts_on_a_1_18_2_history(tmp_path):
    db = _history_1_18_2(tmp_path / "monitor.db", [_FULL, _INCONSISTENT, _MISS])
    summary = run_cache_audit(db, hours=24)["summary"]
    assert {key: summary[key] for key in (
        "requests",
        "cache_hit_requests",
        "cache_hit_rate",
        "cache_read_tokens",
        "cache_creation_tokens",
    )} == {
        "requests": 3,
        "cache_hit_requests": 2,
        "cache_hit_rate": 0.6667,
        "cache_read_tokens": 16_000,
        "cache_creation_tokens": 2_000,
    }  # fmt: skip


def test_same_as_main_model_totals_on_a_1_18_2_history(tmp_path):
    home = _home(tmp_path)
    _history_1_18_2(home / ".tpk" / "monitor.db", [_FULL, _INCONSISTENT, _MISS])
    (model,) = json.loads(_tokenpak(home, "models", "--raw").stdout)
    assert {key: model[key] for key in (
        "model",
        "requests",
        "input_tokens",
        "output_tokens",
        "cache_read",
        "cost",
        "compressed",
        "avg_latency",
    )} == {
        "model": MODEL,
        "requests": 3,
        "input_tokens": 19_000,
        "output_tokens": 150,
        "cache_read": 16_000,
        "cost": 0.75,
        "compressed": 0,
        "avg_latency": 400,
    }  # fmt: skip


def test_same_as_main_forecast_hit_likelihood_and_no_hit_default(tmp_path):
    db = _history_1_18_2(tmp_path / "monitor.db", [_FULL, _INCONSISTENT, _MISS])
    assert forecast.estimate_cache_hit_likelihood(MODEL, db) == 0.6667
    assert forecast.estimate_cache_hit_likelihood(MODEL, db, session_id="s") == 0.6667
    misses = _history_1_18_2(tmp_path / "misses.db", [_MISS, _MISS])
    assert forecast.estimate_cache_read_share(MODEL, misses) == 1.0


# ---------------------------------------------------------------------------
# Savings on histories without an estimated price
# ---------------------------------------------------------------------------


def _monitor_rows(home: Path, rows, cache_read: int = 850) -> None:
    """Record successful requests through today's monitor writer."""
    from tokenpak.proxy.monitor import Monitor

    monitor = Monitor(home / ".tpk" / "monitor.db")
    try:
        for basis, cost in rows:
            monitor.log(
                model="gpt-4o",
                input_tokens=1000,
                output_tokens=20,
                cost=cost,
                latency_ms=100,
                status_code=200,
                endpoint="never-shown",
                cache_read_tokens=0,
                cache_origin="proxy",
                provider_usage_provider="openai",
                provider_usage_source="provider_usage_object",
                provider_input_tokens=1000,
                provider_output_tokens=20,
                provider_cache_read_tokens=cache_read,
                provider_cache_creation_tokens=0,
                cost_basis=basis,
            )
        assert monitor.flush()
    finally:
        monitor.stop()


_UNKNOWN = {
    "actual_cost": None,
    "savings_amount": None,
    "savings_pct": None,
    "estimated_without_compression": None,
}


@pytest.mark.parametrize("basis", ["subscription_billed_cost_unknown", "route_cost_unknown"])
def test_requests_without_a_price_are_history_with_unknown_dollars(tmp_path, basis):
    """Regression: a subscription-only history said "make your first request"."""
    home = _home(tmp_path)
    _monitor_rows(home, [(basis, 0.5), (basis, 0.0)])

    data = _strict_json(_tokenpak(home, "savings", "--json").stdout)
    assert data == {"section": "savings", "days": 30, "cache_hit_rate": 1.0, **_UNKNOWN}

    text = _tokenpak(home, "savings").stdout
    assert "No savings data yet" not in text and "$" not in text
    assert _fields(text) == {
        "Actual Cost (est.)": "n/a",
        "Est. Baseline": "n/a",
        "Est. Savings": "n/a",
        "Cache Hit Rate": "100.0%",
        "Compressed Tokens": "0",
    }


def _fields(text: str) -> dict[str, str]:
    pairs = (line.split(" : ", 1) for line in text.splitlines() if " : " in line)
    return {key.strip(): value.strip() for key, value in pairs}


def test_a_priced_history_that_cost_nothing_is_not_empty(tmp_path):
    """Regression: a measured zero was reported as an empty history."""
    home = _home(tmp_path)
    _monitor_rows(home, [("local_usage_rate_estimate", 0.0)], cache_read=0)

    data = _strict_json(_tokenpak(home, "savings", "--json").stdout)
    assert data == {
        "section": "savings",
        "days": 30,
        "actual_cost": 0.0,
        "savings_amount": 0.0,
        "savings_pct": 0,
        "cache_hit_rate": 0.0,
        "estimated_without_compression": 0.0,
    }
    text = _tokenpak(home, "savings").stdout
    assert "No savings data yet" not in text
    assert _fields(text)["Actual Cost (est.)"] == "$0.00"


def test_a_store_without_cache_origin_that_cost_nothing_is_not_empty(tmp_path):
    """The telemetry fallback also detects an empty history by its request count."""
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / ".tpk" / "monitor.db")) as conn:
        conn.execute(
            """CREATE TABLE requests (timestamp TEXT, model TEXT, status_code INTEGER,
               estimated_cost REAL, input_tokens INTEGER, output_tokens INTEGER,
               cache_read_tokens INTEGER, compressed_tokens INTEGER)"""
        )
        conn.execute(
            "INSERT INTO requests VALUES (?, 'local-model', 200, 0.0, 1000, 20, 0, 0)",
            (datetime.now().isoformat(),),
        )
        conn.commit()
    text = _tokenpak(home, "savings").stdout
    assert "No savings data yet" not in text
    assert _fields(text)["Actual Cost"] == "$0.00"
    data = _strict_json(_tokenpak(home, "savings", "--json").stdout)
    assert data["observations"] == 1 and data["total_cost"] == 0.0


def test_same_as_main_savings_on_a_priced_history(tmp_path):
    home = _home(tmp_path)
    with closing(sqlite3.connect(home / ".tpk" / "monitor.db")) as conn:
        conn.execute(
            """CREATE TABLE requests (timestamp TEXT, model TEXT, status_code INTEGER,
               estimated_cost REAL, input_tokens INTEGER, output_tokens INTEGER,
               cache_read_tokens INTEGER, cache_creation_tokens INTEGER,
               compressed_tokens INTEGER, protected_tokens INTEGER, cache_origin TEXT,
               cost_basis TEXT)"""
        )
        conn.executemany(
            "INSERT INTO requests VALUES (?, 'gpt-4o', 200, ?, ?, 20, 0, 0, 0, 0, 'proxy', ?)",
            [
                (datetime.now().isoformat(), 0.25, 1000, "provider_usage_rate_estimate"),
                (datetime.now().isoformat(), 0.5, 2000, "local_usage_rate_estimate"),
            ],
        )
        conn.commit()
    assert _strict_json(_tokenpak(home, "savings", "--json").stdout) == {
        "section": "savings",
        "days": 30,
        "actual_cost": 0.75,
        "savings_amount": 0.0,
        "savings_pct": 0.0,
        "cache_hit_rate": 0.0,
        "estimated_without_compression": 0.75,
    }


@pytest.mark.parametrize("store", ["absent", "empty-table"])
def test_same_as_main_savings_on_an_empty_history(tmp_path, store):
    home = _home(tmp_path)
    if store == "empty-table":
        with closing(sqlite3.connect(home / ".tpk" / "monitor.db")) as conn:
            conn.execute(
                """CREATE TABLE requests (timestamp TEXT, model TEXT, status_code INTEGER,
                   estimated_cost REAL, input_tokens INTEGER, output_tokens INTEGER,
                   cache_read_tokens INTEGER, cache_creation_tokens INTEGER,
                   compressed_tokens INTEGER, protected_tokens INTEGER, cache_origin TEXT)"""
            )
            conn.commit()
    assert _tokenpak(home, "savings").stdout.strip() == _EMPTY
    data = _strict_json(_tokenpak(home, "savings", "--json").stdout)
    assert data["observations"] == 0 and data["total_cost"] == data["savings_amount"] == 0.0
    assert data["available"] is (store == "empty-table")


# ---------------------------------------------------------------------------
# Column names in any letter case, and invalidations without completed requests
# ---------------------------------------------------------------------------


def _history_with_case(path: Path, names, rows, failed_latency: int = 9_999) -> Path:
    """A 1.18.2 table whose listed columns are declared in upper case, plus one failed request."""
    table = _TABLE_1_18_2
    for name in names:
        assert f" {name} " in table
        table = table.replace(f" {name} ", f" {name.upper()} ", 1)
    insert = """INSERT INTO requests (timestamp, model, request_type, input_tokens, output_tokens,
               estimated_cost, latency_ms, status_code, endpoint, compressed_tokens,
               cache_read_tokens, cache_creation_tokens, cache_origin, session_id)
               VALUES (?, ?, 'chat', ?, 50, 0.25, ?, ?, 'never-shown', 0, ?, ?, 'proxy', 's')"""
    now = datetime.now().isoformat()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(table)
        for tokens, read, write in rows:
            conn.execute(insert, (now, MODEL, tokens, 400, 200, read, write))
        conn.execute(insert, (now, MODEL, 1_000, failed_latency, 500, 0, 0))
        conn.commit()
    return path


@pytest.mark.parametrize(
    "names",
    [(), ("status_code",), ("latency_ms",), ("status_code", "latency_ms")],
    ids=["lower", "STATUS_CODE", "LATENCY_MS", "both"],
)
def test_same_as_main_model_totals_whatever_the_column_case(tmp_path, names):
    home = _home(tmp_path)
    _history_with_case(home / ".tpk" / "monitor.db", names, [_FULL, _INCONSISTENT, _MISS])
    (model,) = json.loads(_tokenpak(home, "models", "--raw").stdout)
    # The failed request stays out, as on main, whatever case the schema uses.
    assert (model["requests"], model["output_tokens"], model["avg_latency"]) == (3, 150, 400)


@pytest.mark.parametrize("name", ["cache_origin", "CACHE_ORIGIN"])
def test_unpriced_savings_whatever_the_cache_origin_case(tmp_path, name):
    home = _home(tmp_path)
    _monitor_rows(home, [("subscription_billed_cost_unknown", 0.5)])
    if name != "cache_origin":
        with closing(sqlite3.connect(home / ".tpk" / "monitor.db")) as conn:
            conn.execute("ALTER TABLE requests RENAME COLUMN cache_origin TO origin_tmp")
            conn.execute(f"ALTER TABLE requests RENAME COLUMN origin_tmp TO {name}")
            conn.commit()
    data = _strict_json(_tokenpak(home, "savings", "--json").stdout)
    assert data == {"section": "savings", "days": 30, "cache_hit_rate": 1.0, **_UNKNOWN}


def test_cache_audit_text_shows_invalidations_without_completed_requests(tmp_path):
    home = _home(tmp_path)
    db = _history_with_case(home / ".tpk" / "monitor.db", (), [])
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE cache_invalidations (id INTEGER PRIMARY KEY, session_id TEXT, "
            "event_type TEXT, estimated_lost_savings_usd REAL, timestamp TEXT)"
        )
        conn.execute(
            "INSERT INTO cache_invalidations (session_id, event_type, "
            "estimated_lost_savings_usd, timestamp) VALUES ('s', 'system_changed', 0.5, ?)",
            (datetime.now().isoformat(),),
        )
        conn.commit()
    assert run_cache_audit(db)["summary"]["requests"] == 0
    text = _tokenpak(home, "cache-audit", "--db", str(db)).stdout
    assert "system_changed" in text
