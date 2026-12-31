# SPDX-License-Identifier: Apache-2.0
"""What compression removed is the same number in every report of the ledger."""

from __future__ import annotations

import inspect
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tokenpak.cli.commands import status
from tokenpak.core._usage_facts import ORIGINS, origin_sql, removed_sql
from tokenpak.proxy import bootstrap, monitor
from tokenpak.proxy.cache_stats import _get_cache_stats_by_window
from tokenpak.telemetry import query_dsl
from tokenpak.telemetry.metrics.prometheus import PrometheusRegistry
from tokenpak.telemetry.monitoring.metrics import ProxyMetricsCollector

MODEL = "claude-sonnet-4-6"

#: cache_origin, compressed_tokens, proxy_compressed_tokens, what compression removed
ROWS = [
    # A row of an older version: the origin decides.
    ("proxy", 1_000, None, 1_000),
    ("provider_auto", 200, None, 200),
    ("client", 7_000, None, 0),
    ("unknown", 8_000, None, 0),
    (None, 9_000, None, 0),
    ("something new", 9_000, None, 0),
    ("proxy", -5, None, 0),
    ("proxy", None, None, 0),
    # A row with the count of the proxy.
    ("proxy", 1_000, 30, 30),
    ("client", 7_000, 4, 4),
    ("unknown", 0, 5, 5),
    ("proxy", 1_000, 0, 0),
    # A damaged count is none.
    ("proxy", 60, -1, 60),
    ("proxy", 70, "many", 70),
]
REMOVED = sum(row[3] for row in ROWS)


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "monitor.db"
    monitor.Monitor(str(path))
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, status_code,"
            " cache_read_tokens, cache_origin, compressed_tokens, proxy_compressed_tokens)"
            f" VALUES (datetime('now', 'localtime'), '{MODEL}', 10000, 1, 200, 100, ?, ?, ?)",
            [row[:3] for row in ROWS],
        )
        # The provider refused this one, so nothing was saved.
        conn.execute(
            "INSERT INTO requests (timestamp, model, input_tokens, status_code, cache_origin,"
            " proxy_compressed_tokens)"
            f" VALUES (datetime('now', 'localtime'), '{MODEL}', 10000, 429, 'proxy', 50000)"
        )
        conn.commit()
    return path


def test_each_row(ledger):
    with closing(sqlite3.connect(ledger)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
        counts = conn.execute(f"SELECT {removed_sql(columns)} FROM requests ORDER BY id").fetchall()
    assert [count for (count,) in counts[:-1]] == [row[3] for row in ROWS]


def metric(text, name):
    return sum(float(line.rsplit(" ", 1)[1]) for line in text.splitlines() if line.startswith(name))


def test_every_report_says_the_same(ledger):
    (model,) = query_dsl.get_model_compression_breakdown(str(ledger))
    assert model.tokens_saved == REMOVED

    with closing(sqlite3.connect(ledger)) as conn:
        conn.row_factory = sqlite3.Row
        window = query_dsl._date_window(1)
        assert query_dsl._savings_totals(conn, window).compressed == REMOVED

    reads = sum(100 for row in ROWS if row[0] == "proxy")
    assert (
        monitor.Monitor(str(ledger)).get_savings_report()["total_tokens_saved"] == REMOVED + reads
    )

    proxy = SimpleNamespace(monitor=SimpleNamespace(db_path=str(ledger)), session={})
    live = ProxyMetricsCollector(proxy_server=proxy).collect()
    assert metric(live, "tokenpak_tokens_saved_total{") == REMOVED
    registry = PrometheusRegistry({"saved_tokens": 3}, proxy.monitor).render()
    assert metric(registry, "tokenpak_tokens_saved_total ") == REMOVED

    attribution = status._query_tip_cache_attribution(str(ledger))
    assert attribution["lines"]["tokenpak_compression"]["tokens"] == REMOVED
    (row,) = status._calculate_fleet_savings(str(ledger))["models"]
    assert row["compressed_tokens"] == REMOVED

    # Caching by the client and automatic caching are no work of TokenPak.
    assert attribution["lines"]["platform_cache"]["tokens"] == 300
    assert attribution["unknown_cache_tokens"] == 400


def test_the_origins_add_up(ledger):
    stats = _get_cache_stats_by_window(hours=24, db_path=str(ledger))
    detail = stats["cache_read_by_origin_detail"]
    assert detail == {"proxy": 700, "client": 200, "provider_auto": 100, "unknown": 400}
    assert tuple(detail) == ORIGINS
    assert sum(detail.values()) == stats["cache_read_tokens"] == 1_400
    assert stats["cache_read_by_origin"] == {"client": 200, "proxy": 700, "unknown": 500}
    nothing = _get_cache_stats_by_window(hours=24, db_path=None)
    assert nothing["cache_read_by_origin_detail"] == dict.fromkeys(ORIGINS, 0)


@pytest.mark.parametrize(
    ("columns", "origin", "removed"),
    [
        ((), "'unknown'", 0),
        (("compressed_tokens",), "'unknown'", 12),
        (("compressed_tokens", "cache_origin"), None, 0),
    ],
)
def test_older_tables(columns, origin, removed):
    """A table without the origin has only rows that TokenPak changed."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"CREATE TABLE requests ({', '.join(('id', *columns))})")
        conn.execute(
            f"INSERT INTO requests VALUES ({', '.join('?' * (1 + len(columns)))})",
            (1, 12, "client")[: 1 + len(columns)],
        )
        assert conn.execute(f"SELECT {removed_sql(columns)} FROM requests").fetchone() == (removed,)
        assert origin in (None, origin_sql(columns))


@pytest.mark.parametrize("kind", [monitor.Monitor, bootstrap.Monitor])
@pytest.mark.parametrize("known", [0, 1, 2])
def test_both_writers_fill_the_new_columns(tmp_path, monkeypatch, kind, known):
    """A fresh ledger, one of an older version, and one that stopped in the middle."""
    path = tmp_path / "monitor.db"
    migrations = monitor._REQUEST_MIGRATIONS
    first = [name for name, _ in migrations].index("proxy_overhead_ms")
    with monkeypatch.context() as patch:
        patch.setattr(monitor, "_REQUEST_MIGRATIONS", migrations[: first + known])
        kind(str(path))
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO requests (timestamp, model) VALUES ('2026-12-01', 'old')")
        conn.commit()

    ledger = kind(str(path))
    for values in (
        {},
        {"proxy_overhead_ms": 0, "proxy_compressed_tokens": 0},
        {"proxy_overhead_ms": 12, "proxy_compressed_tokens": 345},
    ):
        ledger.log("new", 10, 1, 0.0, 5, 200, "/v1/messages", **values)
    assert monitor._stop_db_write_queue(timeout=5)
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT model, proxy_overhead_ms, proxy_compressed_tokens FROM requests ORDER BY id"
        ).fetchall()
    assert rows == [("old", None, None), ("new", None, None), ("new", 0, 0), ("new", 12, 345)]
    assert monitor.Monitor(str(path)).recent(1)[0]["proxy_compressed_tokens"] == 345


def test_the_writer_without_a_queue_fills_them_too(tmp_path, monkeypatch):
    ledger = monitor.Monitor(str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=5)
    ledger.log("m", 1, 1, 0.0, 5, 200, "/", proxy_overhead_ms=7, proxy_compressed_tokens=8)
    (row,) = ledger.recent(1)
    assert (row["proxy_overhead_ms"], row["proxy_compressed_tokens"]) == (7, 8)


def test_the_columns_and_the_values_stay_in_step():
    names = list(inspect.signature(monitor.Monitor.log).parameters)
    last = ["proxy_overhead_ms", "proxy_compressed_tokens", "is_subagent"]
    assert names[-3:] == last
    assert list(monitor._REQUEST_INSERT_COLUMNS[-3:]) == last
