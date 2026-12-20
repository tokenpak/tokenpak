# SPDX-License-Identifier: Apache-2.0
"""One ledger gives the same totals in each report."""

from __future__ import annotations

import argparse
import re
import sqlite3
import urllib.request
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import pytest

from tokenpak.cli import _impl
from tokenpak.cli.commands import last, models, stats, status
from tokenpak.core._usage_facts import removed_tokens
from tokenpak.proxy.cache_audit import run_cache_audit
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry.monitoring.metrics import ProxyMetricsCollector
from tokenpak.telemetry.pricing_rates import calculate_fleet_savings

#: USD for a million tokens: 8 input, 40 output, 0.2 cache read, 10 cache write.
MODEL = "claude-fable-5-2"
COUNTS = {
    "model": MODEL,
    "endpoint": "https://api.anthropic.com/v1/messages",
    "input_tokens": 10_000,
    "output_tokens": 100,
    "cache_read_tokens": 8_000,
    "cache_creation_tokens": 1_000,
    "provider_usage_source": "provider_usage_object",
    "provider_usage_provider": "anthropic",
    "provider_input_tokens": 1_000,
    "provider_output_tokens": 100,
    "provider_cache_read_tokens": 8_000,
    "provider_cache_creation_tokens": 1_000,
    "estimated_cost": 0.0236,
    "cost_basis": "provider_usage_rate_estimate",
    "status_code": 200,
}
ROWS = [
    # TokenPak set the cache markers and removed 700 tokens.
    {"cache_origin": "proxy", "compressed_tokens": 700, "latency_ms": 1_000, "proxy_overhead_ms": 10},
    # The body was passed on: the difference of two estimates is no saving.
    {
        "cache_origin": "client",
        "compressed_tokens": 9_000,
        "would_have_saved": 9_000,
        "latency_ms": 3_000,
        "proxy_overhead_ms": 30,
    },
    {
        "cache_origin": "client",
        "compressed_tokens": 9_000,
        "proxy_compressed_tokens": 50,
        "latency_ms": 2_000,
    },
    {"cache_origin": "proxy", "compressed_tokens": 5_000, "status_code": 429, "latency_ms": 60_000},
]  # fmt: skip
TIMES = 100
REQUESTS = 3 * TIMES
PROMPTS = 10_000 * REQUESTS
READS = 8_000 * REQUESTS
REMOVED = 750 * TIMES


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "monitor.db"
    Monitor(str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        for row in ROWS * TIMES:
            values = {"timestamp": datetime.now().isoformat(), **COUNTS, **row}
            conn.execute(
                f"INSERT INTO requests ({', '.join(values)}) VALUES"
                f" ({', '.join('?' * len(values))})",
                list(values.values()),
            )
    return path


def metric(text, name):
    return sum(float(line.rsplit(" ", 1)[1]) for line in text.splitlines() if line.startswith(name))


def test_the_totals_of_each_report(ledger):
    report = status._calculate_fleet_savings(str(ledger), "24h")
    (row,) = report["models"]
    assert report["refused_requests"] == TIMES
    _models, total = models._aggregate(ledger, "")
    assert (row["requests"], total.requests) == (REQUESTS, REQUESTS)
    assert (row["input_tokens"], total.input_tokens) == (PROMPTS, PROMPTS)
    assert (row["output_tokens"], total.output_tokens) == (100 * REQUESTS, 100 * REQUESTS)
    assert (row["cache_read_tokens"], total.cache_read) == (READS, READS)
    assert (row["cache_hit_rate"], total.mix.share) == (80.0, 0.8)
    assert (row["compressed_tokens"], total.compressed) == (REMOVED, REMOVED)
    assert row["with_cost"] == 7.08 == pytest.approx(total.cost)

    proxy = SimpleNamespace(monitor=SimpleNamespace(db_path=str(ledger)), session={})
    live = ProxyMetricsCollector(proxy_server=proxy).collect()
    assert metric(live, "tokenpak_tokens_saved_total{") == REMOVED

    assert run_cache_audit(ledger)["summary"]["cache_read_tokens"] == READS
    fleet = calculate_fleet_savings(str(ledger), "24h")
    assert fleet["total_requests"] == REQUESTS
    assert fleet["cost_with_tokenpak"] == pytest.approx(7.08)

    with closing(sqlite3.connect(ledger)) as conn:
        conn.row_factory = sqlite3.Row
        (agents,) = _impl._query_live_fallback(conn, 1)
    assert agents["would_have_saved"] == REMOVED
    for group, label in ((status._SOURCE_CASE, "API Direct"), (status._PROVIDER_CASE, "Anthropic")):
        ((name, part),) = status._query_breakdown(str(ledger), group)
        assert (name, part.models, part.requests) == (label, {MODEL}, REQUESTS)
        assert (part.prompt_tokens, part.reads, part.removed_tokens) == (PROMPTS, READS, REMOVED)
        assert part.cost == pytest.approx(7.08)
    lanes = status._query_tip_cache_attribution(str(ledger))
    assert (lanes["requests"], lanes["unknown_cache_tokens"]) == (REQUESTS, 0)
    assert {name: (line["tokens"], line["usd"]) for name, line in lanes["lines"].items()} == {
        "platform_cache": (READS * 2 // 3, 12.48),
        "tokenpak_managed_cache": (READS // 3, 6.24),
        "tokenpak_compression": (REMOVED, 0.6),
        "companion_enrichment": (None, None),
    }


def test_tokenpak_gets_credit_for_its_own_work_only(ledger):
    """The other 200 requests read 1.6 million tokens from the cache of the client."""
    totals = status._calculate_fleet_savings(str(ledger))["totals"]
    assert totals["cache_savings"] == 6.24  # 800,000 tokens, 8 - 0.2 USD for a million
    assert totals["claude_code_cache_savings"] == 12.48
    assert totals["compression_savings"] == 0.6
    assert totals["saved"] == 6.84
    assert totals["without_cost"] == 13.92
    assert totals["routing_savings"] == 0


def test_the_screen_without_a_proxy(ledger, monkeypatch, capsys):
    def no_proxy(*_args, **_options):
        raise OSError("no proxy in this test")

    monkeypatch.setattr(urllib.request, "urlopen", no_proxy)
    status.run(db_path=str(ledger), no_meme=True)
    screen = capsys.readouterr().out
    for line in (
        r"Wire-side \(proxy\) +\$6\.84",
        r"Compression +\$0\.60 +2\.4% token reduction",
        r"Proxy cache +\$6\.24 +800\.0K tokens",
        r"Input tokens +3\.0M",
        r"Cost +\$7\.08",
        r"Token cache rate +80% +2\.4M of 3\.0M input tokens",
        r"client: 1\.6M +proxy: 800\.0K",
        rf"{MODEL} +300 +3\.0M +80% +75\.0K",
        # The proxy's own time is not the time of the whole request.
        r"Proxy overhead +20ms \(last hour\)",
        r"Request time +2000ms \(last hour\)",
    ):
        assert re.search(line, screen), line


@pytest.mark.parametrize(
    ("option", "lines"),
    [
        ("by_source", [r"API Direct +300 +3\.0M +80% +75\.0K +\$7\.08"]),
        ("by_provider", [r"Anthropic +300 +3\.0M +80% +75\.0K +\$7\.08"]),
        ("full", [r"API Direct +300 +\$7\.08 +80%", r"Anthropic +300 +\$7\.08 +80%"]),
    ],
)
def test_the_tables_by_group(ledger, monkeypatch, capsys, option, lines):
    monkeypatch.setattr(status, "_fetch", lambda *_args, **_options: None)
    status.run(db_path=str(ledger), no_meme=True, **{option: True})
    screen = capsys.readouterr().out
    assert all(re.search(line, screen) for line in lines), screen


@pytest.mark.parametrize("option", ["by_source", "full"])
def test_a_table_without_the_column_of_a_group(ledger, monkeypatch, capsys, option):
    """A very old ledger. One model has a name that is no text."""
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute("DROP INDEX IF EXISTS idx_session_timestamp")
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND sql LIKE '%session_id%'"
            )
        ]
        for name in names:
            conn.execute(f'DROP INDEX "{name}"')
        conn.execute("ALTER TABLE requests DROP COLUMN session_id")
        conn.execute("UPDATE requests SET model = x'ff' WHERE id = 1")
    monkeypatch.setattr(status, "_fetch", lambda *_args, **_options: None)
    status.run(db_path=str(ledger), no_meme=True, **{option: True})
    screen = capsys.readouterr().out
    assert "the ledger cannot be read: no such column: session_id" in screen.replace("The", "the")
    assert (MODEL in screen) == (option == "full")


def test_a_long_prompt_has_one_price_everywhere(tmp_path):
    """280,000 tokens: 2 times the normal price for the input and the cache."""
    path = tmp_path / "monitor.db"
    Monitor(str(path))
    row = {"timestamp": datetime.now().isoformat(), "status_code": 200, "cache_origin": "proxy"}
    row |= {"model": "gpt-6.2-sol", "input_tokens": 280_000, "cache_read_tokens": 200_000}
    row |= {"cache_creation_tokens": 0, "compressed_tokens": 10_000}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        )
    totals = status._calculate_fleet_savings(str(path))["totals"]
    assert (totals["cache_savings"], totals["compression_savings"]) == (0.76, 0.04)
    lanes = status._query_tip_cache_attribution(str(path), days=1)["lines"]
    assert lanes["tokenpak_managed_cache"] == {"tokens": 200_000, "usd": 0.76, "status": "observed"}
    assert lanes["tokenpak_compression"] == {"tokens": 10_000, "usd": 0.04, "status": "observed"}


@pytest.mark.parametrize("options", [{"by_source": True}, {"by_provider": True}, {"minimal": True}])
def test_a_damaged_ledger_is_not_an_empty_one(tmp_path, monkeypatch, capsys, options):
    monkeypatch.setattr(status, "_fetch", lambda *_args, **_options: None)
    ledger = tmp_path / "monitor.db"
    ledger.write_bytes(b"not a database" * 100)
    status.run(db_path=str(ledger), no_meme=True, **options)
    assert "file is not a database" in capsys.readouterr().out
    ledger.unlink()
    status.run(db_path=str(ledger), no_meme=True, **options)
    screen = capsys.readouterr().out
    assert "No data available" in screen or "no recent data" in screen


def test_a_ledger_without_the_time_of_the_proxy(ledger):
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute("ALTER TABLE requests DROP COLUMN proxy_overhead_ms")
    times = [("Proxy overhead", "n/a"), ("Request time", "2000ms (last hour)")]
    assert status._recent_times(str(ledger)) == times
    nothing = [("Proxy overhead", "n/a"), ("Request time", "n/a")]
    assert status._recent_times(str(ledger.with_name("absent.db"))) == nothing
    ledger.write_bytes(b"not a database" * 100)
    assert status._recent_times(str(ledger)) == nothing


def test_single_requests(ledger):
    args = argparse.Namespace(verbose=False, model=None, session=None, limit=4)
    receipts = last._recent(ledger, args)
    assert [receipt["compressed_tokens"] for receipt in receipts] == [5_000, 50, 0, 700]
    # 700, 0 and 50 of 10,000 tokens, without the refused request.
    assert stats._local(ledger).ratio == pytest.approx(0.025)


@pytest.mark.parametrize(
    ("row", "removed"),
    [
        ({"compressed_tokens": 12}, 12),  # a table without the origin
        ({"compressed_tokens": 12, "cache_origin": None}, 0),
        ({"compressed_tokens": 12, "cache_origin": ["proxy"]}, 0),
        ({"compressed_tokens": None, "cache_origin": "proxy"}, None),
        ({"compressed_tokens": -1, "cache_origin": "client"}, None),
        ({"compressed_tokens": 12, "proxy_compressed_tokens": "x", "cache_origin": "proxy"}, 12),
        ({}, None),
    ],
)
def test_a_row_of_an_older_version(row, removed):
    assert removed_tokens(row) == removed
