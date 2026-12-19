# SPDX-License-Identifier: Apache-2.0
"""Requests without an agent header are held to the fleet caps the operator set."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from tokenpak.proxy import guard_snapshot_endpoint
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard import orchestrator
from tokenpak.proxy.spend_guard import rolling_caps as rc
from tokenpak.proxy.spend_guard.contracts import RiskEstimate
from tokenpak.proxy.spend_guard.policy import load_config

MODEL = "claude-sonnet-4-6"
COST = "rolling_caps_per_fleet_max_cost_usd"
TOKENS = "rolling_caps_per_fleet_max_tokens_total"
CACHE = "rolling_caps_per_fleet_max_cache_read_tokens"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    for name in ("COST_USD", "TOKENS", "CACHE_READ"):
        monkeypatch.delenv(f"TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_{name}", raising=False)
    db = tmp_path / "monitor #1.db"
    monitor = Monitor(db)
    monkeypatch.setattr(rc, "_DEFAULT_MONITOR_DB", str(db))
    monkeypatch.setattr(
        orchestrator,
        "run_estimate",
        lambda *a, **kw: RiskEstimate(
            model=MODEL,
            current_context_tokens=0,
            request_tokens=1000,
            projected_input_tokens=1000,
            projected_output_tokens=100,
            projected_cost_usd=1.0,
            cache_hit_ratio=0.0,
        ),
    )
    rc.reset_caches_for_testing()
    yield db
    rc.reset_caches_for_testing()
    assert monitor.stop()


def spend(db, **values):
    row = {
        "timestamp": datetime.now().isoformat(),
        "model": MODEL,
        "input_tokens": 0,
        "output_tokens": 0,
        "estimated_cost": 0.0,
        **values,
    }
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            f"INSERT INTO requests ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            list(row.values()),
        )
        conn.commit()
    rc.reset_caches_for_testing()


def send(tmp_path, guard, headers=None):
    cfg = load_config({"spend_guard": {"audit_db_path": str(tmp_path / "guard.db"), **guard}})
    body = {"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
    return orchestrator.evaluate(
        json.dumps(body).encode(), MODEL, "session", headers or {}, config=cfg
    )


def test_built_in_caps_do_not_block_untagged_traffic(ledger, tmp_path):
    spend(ledger, estimated_cost=500.0, input_tokens=600_000_000)
    assert send(tmp_path, {}).kind == "forward"


def test_built_in_caps_still_hold_tagged_traffic(ledger, tmp_path):
    spend(ledger, estimated_cost=500.0)
    outcome = send(tmp_path, {}, {"X-TokenPak-Agent": "worker"})
    assert (outcome.kind, outcome.http_status) == ("block", 402)
    assert b"per_fleet_cost_usd" in outcome.response_body


@pytest.mark.parametrize(
    ("guard", "used", "dimension"),
    [
        (
            {"rolling_caps": {"per_fleet": {"max_cost_usd": 10}}},
            {"estimated_cost": 9.5},
            "cost_usd",
        ),
        ({COST: 10}, {"estimated_cost": 9.5}, "cost_usd"),
        ({TOKENS: 5000}, {"input_tokens": 4000}, "tokens_total"),
    ],
)
def test_a_configured_cap_blocks_untagged_traffic_at_its_limit(
    ledger, tmp_path, guard, used, dimension
):
    assert send(tmp_path, guard).kind == "forward"
    spend(ledger, **used)
    outcome = send(tmp_path, guard)
    assert (outcome.kind, outcome.http_status) == ("block", 402)
    assert f"per_fleet_{dimension}".encode() in outcome.response_body


def test_setting_one_cap_leaves_the_other_built_in_caps_off(ledger, tmp_path):
    spend(ledger, estimated_cost=1.0, input_tokens=600_000_000)
    assert send(tmp_path, {COST: 1000}).kind == "forward"


def test_caps_stay_off_when_rolling_caps_are_disabled(ledger, tmp_path):
    spend(ledger, estimated_cost=500.0)
    assert send(tmp_path, {COST: 10, "rolling_caps_enabled": False}).kind == "forward"


def test_durable_reservations_keep_their_own_check(ledger, tmp_path):
    """The reservation store applies the fleet caps and its override rule."""
    spend(ledger, estimated_cost=500.0)
    assert send(tmp_path, {COST: 10, "reservations_enabled": True}).kind == "forward"


def test_unreadable_ledger_blocks_only_where_a_cap_applies(ledger, tmp_path, monkeypatch):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    monkeypatch.setattr(rc, "_DEFAULT_MONITOR_DB", str(broken))
    assert send(tmp_path, {}).kind == "forward"
    outcome = send(tmp_path, {COST: 10})
    assert (outcome.kind, outcome.http_status) == ("block", 402)
    assert broken.read_bytes() == b"not a database" * 100


def test_usage_is_read_while_another_process_writes(ledger):
    spend(ledger, estimated_cost=3.0)
    with closing(sqlite3.connect(ledger, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO requests (timestamp, model) VALUES ('2026', 'm')")
        usage = rc.compute_rolling_usage("", 3600, monitor_db_path=str(ledger))
        writer.execute("ROLLBACK")
    assert usage is not None and usage["fleet_cost_usd"] == 3.0


def test_usage_reader_cannot_write(ledger, monkeypatch):
    opened = []
    connect = sqlite3.connect

    def observed(*args, **kwargs):
        conn = connect(*args, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM requests")
        opened.append(args[0])
        return conn

    monkeypatch.setattr(rc.sqlite3, "connect", observed)
    assert rc.compute_rolling_usage("", 3600, monitor_db_path=str(ledger)) is not None
    assert len(opened) == 1


def provider_row(provider, total, read, write=0, **values):
    return {
        "input_tokens": 7,
        "cache_read_tokens": read if isinstance(read, int) else 0,
        "provider_usage_source": "provider_usage_object",
        "provider_usage_provider": provider,
        "provider_input_tokens": total,
        "provider_cache_read_tokens": read,
        "provider_cache_creation_tokens": write,
        **values,
    }


@pytest.mark.parametrize(
    ("row", "counted"),
    [
        # OpenAI-style counts include the cache reads; Anthropic counts leave them out.
        (provider_row("openai-codex", 100_000, 95_000), 5_000),
        (provider_row("openai", 100_000, 0), 100_000),
        (provider_row("anthropic", 300, 90_000, 2_000), 2_300),
        # Without one complete, consistent set the recorded input counts.
        (provider_row("openai-codex", 100, 95_000), 7),
        (provider_row("anthropic", 300, 90_000, None), 7),
        (provider_row("someone-new", 100_000, 95_000), 7),
        (provider_row(None, 100_000, 95_000), 7),
        (provider_row("openai-codex", None, 95_000), 7),
        (provider_row("openai-codex", 100_000, None), 7),
        (provider_row("openai-codex", -5, 0), 7),
        (provider_row("openai-codex", "many", 0), 7),
        (provider_row("openai-codex", 1.5, 0), 7),
        (provider_row("openai-codex", 10, 5, provider_usage_source="unavailable"), 7),
        ({"input_tokens": 7}, 7),
        ({"input_tokens": None}, 0),
    ],
)
def test_token_usage_leaves_cache_reads_out(ledger, row, counted):
    spend(ledger, **{**row, "output_tokens": 10})
    usage = rc.compute_rolling_usage("", 3600, monitor_db_path=str(ledger))
    assert usage["fleet_tokens_total"] == counted + 10


@pytest.mark.parametrize(
    ("status", "counted"),
    [(200, 7), (0, 7), (None, 7), ("text", 7), (400, 0), (429, 0), (503, 0)],
)
def test_input_of_a_refused_request_is_not_usage(ledger, status, counted):
    spend(ledger, input_tokens=7, status_code=status)
    usage = rc.compute_rolling_usage("", 3600, monitor_db_path=str(ledger))
    assert usage["fleet_tokens_total"] == counted


@pytest.mark.parametrize("window", [10**10, 10**18])
def test_a_window_longer_than_the_calendar_holds_all_usage(ledger, tmp_path, window):
    spend(ledger, estimated_cost=70.0, timestamp="2001-01-01T00:00:00")
    guard = {COST: 50, "rolling_caps_window_seconds": window}
    assert send(tmp_path, guard).kind == "block"


def test_cached_codex_input_does_not_fill_the_token_cap(ledger, tmp_path):
    spend(ledger, **provider_row("openai-codex", 9_000_000, 8_900_000, input_tokens=9_000_000))
    assert send(tmp_path, {TOKENS: 200_000}).kind == "forward"
    assert send(tmp_path, {TOKENS: 100_500}).kind == "block"


@pytest.mark.parametrize(
    ("guard", "expected"),
    [
        ({}, ()),
        ({COST: 60.0}, (COST,)),
        ({COST: 0}, (COST,)),
        ({COST: "lots"}, ()),
        ({COST: "none"}, ()),
        ({COST: "$100"}, ()),
        ({COST: []}, ()),
        ({COST: True}, ()),
        ({TOKENS: "5e7"}, ()),
        ({TOKENS: "50_000_000"}, (TOKENS,)),
        ({TOKENS: 10**40}, (TOKENS,)),
        ({"rolling_caps": {"per_fleet": {"max_tokens_total": "50M"}}}, ()),
        ({COST: None}, ()),
        ({COST: ""}, ()),
        ({CACHE: 5, TOKENS: 6}, (CACHE, TOKENS)),
        ({"rolling_caps": {"per_fleet": {"max_tokens_total": 5}}, COST: 1}, (COST, TOKENS)),
        ({"rolling_caps": {"per_fleet": {"max_cost_usd": None}}}, ()),
        ({"rolling_caps": {"per_agent": {"max_cost_usd": 5}}}, ()),
    ],
)
def test_policy_records_the_fleet_caps_that_were_set(ledger, guard, expected):
    cfg = load_config({"spend_guard": guard})
    assert cfg.explicit_fleet_caps == expected
    names = {COST: "max_cost_usd", TOKENS: "max_tokens_total", CACHE: "max_cache_read_tokens"}
    for attr, name in names.items():
        assert cfg.fleet_cap(name, tagged=True) == getattr(cfg, attr)
        assert cfg.fleet_cap(name, tagged=False) == (getattr(cfg, attr) if attr in expected else 0)


@pytest.mark.parametrize("text", ["off", "none", "5e7x"])
def test_a_value_that_is_no_number_is_reported_once_and_limits_nothing(
    ledger, tmp_path, monkeypatch, caplog, text
):
    from tokenpak.proxy.spend_guard import policy

    monkeypatch.setattr(policy, "_REPORTED_CAPS", set())
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_COST_USD", text)
    spend(ledger, estimated_cost=500.0)
    assert send(tmp_path, {}).kind == "forward"
    assert send(tmp_path, {}).kind == "forward"
    warnings = [r.getMessage() for r in caplog.records if COST in r.getMessage()]
    assert len(warnings) == 1 and text in warnings[0]


def test_an_environment_override_counts_as_set(ledger, monkeypatch):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_COST_USD", "5")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_TOKENS", " ")
    cfg = load_config({})
    assert cfg.explicit_fleet_caps == (COST,)
    assert cfg.fleet_cap("max_cost_usd", tagged=False) == 5.0


def test_the_policy_snapshot_still_serializes(ledger):
    policy, digest = guard_snapshot_endpoint._effective_policy(
        load_config({"spend_guard": {COST: 5}})
    )
    assert policy[COST] == 5.0 and len(digest) == 64
