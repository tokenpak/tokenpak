"""Unit and CLI tests for ``tokenpak cache-audit``."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from tokenpak.cli.commands.cache_audit import cmd_cache_audit, run_cache_audit
from tokenpak.proxy.monitor import Monitor


def _seed_cache_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE requests (
               id INTEGER PRIMARY KEY,
               model TEXT,
               session_id TEXT,
               status_code INTEGER,
               input_tokens INTEGER,
               output_tokens INTEGER,
               cache_read_tokens INTEGER,
               cache_creation_tokens INTEGER,
               ttfb_ms REAL,
               stream_duration_ms REAL,
               timestamp TEXT
           )"""
    )
    conn.execute(
        """CREATE TABLE cache_invalidations (
               id INTEGER PRIMARY KEY,
               session_id TEXT,
               event_type TEXT,
               estimated_lost_savings_usd REAL,
               timestamp TEXT
           )"""
    )
    for i in range(10):
        cr = 80_000 if i < 8 else 0
        cc = 10_000 if i >= 8 else 500
        conn.execute(
            """INSERT INTO requests
               (model, session_id, status_code, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens, ttfb_ms, stream_duration_ms, timestamp)
               VALUES (?, ?, 200, ?, ?, ?, ?, ?, ?, datetime('now', '-1 hour'))""",
            ("claude-sonnet-4-6", "sess-1", 5_000, 300, cr, cc, 1200.0 + i * 10, 2400.0),
        )
    conn.execute(
        """INSERT INTO cache_invalidations
           (session_id, event_type, estimated_lost_savings_usd, timestamp)
           VALUES ('sess-1', 'mcp_server_added', 1.45, datetime('now', '-1 hour'))"""
    )
    conn.execute(
        """INSERT INTO cache_invalidations
           (session_id, event_type, estimated_lost_savings_usd, timestamp)
           VALUES ('sess-1', 'tools_changed', 0.80, datetime('now', '-1 hour'))"""
    )
    conn.commit()
    conn.close()


def test_run_cache_audit_missing_db(tmp_path: Path) -> None:
    rep = run_cache_audit(tmp_path / "missing.db")
    assert rep["summary"]["requests"] == 0
    assert rep["recommendations"]


def test_run_cache_audit_computes_hits_savings_and_invalidations(tmp_path: Path) -> None:
    db = tmp_path / "monitor.db"
    _seed_cache_db(db)
    rep = run_cache_audit(db, hours=24)

    s = rep["summary"]
    assert s["requests"] == 10
    assert s["cache_hit_requests"] == 8
    assert s["cache_hit_rate"] == 0.8
    assert s["cache_read_tokens"] == 640_000
    assert s["cache_saved_usd"] > 0
    assert s["net_cache_savings_usd"] > 0

    assert len(rep["models"]) == 1
    m = rep["models"][0]
    assert m["model"] == "claude-sonnet-4-6"
    assert m["ttfb_p50_ms"] is not None and 1200 <= m["ttfb_p50_ms"] <= 1300
    assert m["median_cache_read_share"] > 0.9

    inv_types = {i["event_type"] for i in rep["invalidations"]}
    assert inv_types == {"mcp_server_added", "tools_changed"}
    assert any("Tool/MCP schema churn" in r for r in rep["recommendations"])


def test_cmd_cache_audit_json_and_text(tmp_path: Path, capsys) -> None:
    db = tmp_path / "monitor.db"
    _seed_cache_db(db)

    args_json = type(
        "A",
        (),
        {
            "db": str(db),
            "hours": 24,
            "all_time": False,
            "model": "",
            "session": "",
            "json_out": True,
        },
    )()
    cmd_cache_audit(args_json)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["requests"] == 10

    args_txt = type(
        "A",
        (),
        {
            "db": str(db),
            "hours": 24,
            "all_time": False,
            "model": "",
            "session": "",
            "json_out": False,
        },
    )()
    cmd_cache_audit(args_txt)
    out = capsys.readouterr().out
    assert "Prompt-Cache Audit" in out
    assert "mcp_server_added" in out


#: USD per million tokens: input 8, cache read 0.20, write for 5 minutes 10 and for 1 hour 16.
FABLE = "claude-fable-5-2"


def _audit(folder: Path, *rows: dict, events: int = 0) -> dict:
    """The audit of a ledger of the proxy with these requests."""
    folder.mkdir(exist_ok=True)
    monitor = Monitor(str(folder / "monitor.db"))
    now = datetime.now().isoformat()
    with closing(sqlite3.connect(monitor.db_path)) as conn, conn:
        for row in rows:
            row = {"timestamp": now, "status_code": 200, "model": FABLE, **row}
            conn.execute(
                f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
        if events:
            conn.execute("CREATE TABLE cache_invalidations (event_type TEXT, timestamp TEXT)")
            conn.executemany("INSERT INTO cache_invalidations VALUES ('x', ?)", [(now,)] * events)
    return run_cache_audit(monitor.db_path)


def _tokens(prompt: int, read: int = 0, short: int = 0, long: int = 0, unknown: int = 0) -> dict:
    return {
        "input_tokens": prompt,
        "cache_read_tokens": read,
        "cache_creation_tokens": short + long + unknown,
        "cache_creation_ephemeral_5m_tokens": short,
        "cache_creation_ephemeral_1h_tokens": long,
    }


def _usd(report: dict) -> tuple[float, float, float]:
    s = report["summary"]
    assert sum(m["net_cache_savings_usd"] for m in report["models"]) == pytest.approx(
        s["net_cache_savings_usd"], abs=1e-3
    )
    return s["cache_saved_usd"], s["cache_write_overhead_usd"], s["net_cache_savings_usd"]


@pytest.mark.parametrize(
    ("tokens", "overhead"),
    [
        (_tokens(1_000_000, short=100_000), 0.2),
        (_tokens(1_000_000, long=100_000), 0.8),
        (_tokens(1_000_000, short=100_000, long=100_000), 1.0),
        (_tokens(1_000_000, unknown=100_000), 0.2),
        (_tokens(1_000_000, long=100_000, unknown=100_000), 1.0),
        # A part that is larger than the whole tells nothing about the lifetime.
        ({**_tokens(1_000_000, unknown=100_000), "cache_creation_ephemeral_1h_tokens": 10**9}, 0.2),
    ],
)
def test_a_write_for_one_hour_costs_more(tmp_path: Path, tokens: dict, overhead: float) -> None:
    report = _audit(tmp_path, tokens, {**_tokens(1_000_000, 100_000)})
    assert _usd(report) == pytest.approx((0.78, overhead, 0.78 - overhead))


def test_only_the_long_prompts_have_the_long_price(tmp_path: Path) -> None:
    # Above 100,000 tokens, each token of this model costs five times as much.
    model = {"model": "claude-haiku-5-5"}
    short = _usd(_audit(tmp_path / "a", {**model, **_tokens(100_000, 50_000, 50_000)}))
    long = _usd(_audit(tmp_path / "b", {**model, **_tokens(100_001, 50_000, 50_000)}))
    assert long == pytest.approx([5 * usd for usd in short], rel=0.05)
    many = [{**model, **_tokens(100_000, 50_000, 50_000)}] * 10
    assert _usd(_audit(tmp_path / "c", *many)) == pytest.approx(
        [10 * usd for usd in short], abs=1e-3
    )


def test_the_size_of_a_prompt_follows_what_its_provider_counts(tmp_path: Path) -> None:
    def seen(provider: str, model: str, prompt: int, read: int) -> dict:
        return {
            "model": model,
            "input_tokens": 10,  # an estimate of the proxy
            "cache_read_tokens": read,
            "cache_creation_tokens": 0,
            "provider_usage_source": "provider_usage_object",
            "provider_usage_provider": provider,
            "provider_input_tokens": prompt,
            "provider_cache_read_tokens": read,
            "provider_cache_creation_tokens": 0,
        }

    # OpenAI counts cached tokens in the input: this prompt has 200,000 tokens.
    report = _audit(tmp_path / "a", seen("openai", "gpt-6.3-astra", 200_000, 150_000))
    assert _usd(report)[0] == pytest.approx(0.15 * (8 - 0.4))
    assert report["summary"]["uncached_input_tokens"] == 50_000
    # Anthropic does not: this one has 110,000, above the limit of the model.
    report = _audit(tmp_path / "b", seen("anthropic", "claude-haiku-5-5", 60_000, 50_000))
    within = _audit(tmp_path / "c", seen("anthropic", "claude-haiku-5-5", 50_000, 50_000))
    assert _usd(report)[0] == pytest.approx(5 * _usd(within)[0], rel=0.05)
    assert report["summary"]["uncached_input_tokens"] == 60_000
    # Google counts them in the input too, and has no price for a write.
    report = _audit(tmp_path / "d", seen("google", "gemini-3.5-flash", 200_000, 150_000))
    assert report["summary"]["uncached_input_tokens"] == 50_000
    saved, overhead, _net = _usd(report)
    assert saved > 0 and overhead == 0


def test_the_audit_counts_answered_requests(tmp_path: Path) -> None:
    statuses = [200, 201, 299, None, 300, 429, 502, 0, 199]
    report = _audit(tmp_path, *({**_tokens(10), "status_code": s} for s in statuses))
    assert report["summary"]["requests"] == 4


def test_a_lost_prefix_is_written_again_for_the_same_time(tmp_path: Path) -> None:
    rows = [_tokens(1_000_000, 500_000, long=100_000)]
    (event,) = _audit(tmp_path / "a", *rows, events=2)["invalidations"]
    assert event["lost_savings_source"] == "estimated"
    assert event["estimated_lost_savings_usd"] == pytest.approx(2 * 0.5 * (16 - 0.2))
    (event,) = _audit(tmp_path / "b", _tokens(1_000_000, 500_000), events=1)["invalidations"]
    assert event["estimated_lost_savings_usd"] == pytest.approx(0.5 * (10 - 0.2))


def test_a_lost_prefix_has_the_price_of_each_prompt(tmp_path: Path) -> None:
    """This model costs five times as much for prompts above 100,000 tokens."""

    def lost(name: str, *rows: dict) -> float:
        rows = tuple({**row, "model": "claude-haiku-5-5"} for row in rows)
        (event,) = _audit(tmp_path / name, *rows, events=100)["invalidations"]
        return event["estimated_lost_savings_usd"] / 100

    # 90,000 tokens, read in a short prompt: 1.15 times the input price of $0.10.
    # A long prompt that only wrote them does not count.
    reads = [_tokens(90_000, 90_000)] * 9
    assert lost("a", _tokens(150_000, unknown=150_000), *reads) == pytest.approx(0.09 * 0.115)
    # 110,000 tokens, read in a long prompt: five times this price.
    assert lost("b", _tokens(90_000, unknown=90_000), *[_tokens(110_000, 110_000)] * 5) == (
        pytest.approx(0.11 * 0.575)
    )
    # Without any read, the written tokens are the prefix.
    assert lost("c", _tokens(90_000, short=90_000), _tokens(10)) == pytest.approx(0.045 * 0.115)
    # A model that wrote nothing has the price without a known lifetime.
    assert lost("d", _tokens(90_000, 90_000)) == pytest.approx(0.09 * 0.115)
    assert lost("e", _tokens(10)) == 0


@pytest.mark.parametrize(
    ("request_", "said"),
    [
        (_tokens(1_000, read=90_000), "net value of cache reads at list rates"),
        (_tokens(1_000, read=10, short=100_000), "write overhead of the cache"),
    ],
)
def test_the_findings_call_no_provider_discount_a_saving(tmp_path, request_, said):
    """The dashboard shows them below the net value of the cache reads."""
    (finding,) = _audit(tmp_path / "a", request_)["recommendations"]
    assert said in finding
    assert "saving" not in finding
