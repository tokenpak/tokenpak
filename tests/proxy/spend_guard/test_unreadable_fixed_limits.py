# SPDX-License-Identifier: Apache-2.0
"""A fixed limit that is not a number never makes the guard weaker."""

from __future__ import annotations

import logging

import pytest

from tokenpak.config.check import check_settings
from tokenpak.core import config_loader
from tokenpak.proxy import guard_snapshot_endpoint
from tokenpak.proxy._guard_limit_rules import model_limits
from tokenpak.proxy.tokenpak_guard import policy
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate

LARGE = "gpt-6.3-astra"  # A window of 922,000 tokens.
VALID = {
    "block_tokens": 300_000,
    "hard_block_tokens": 600_000,
    "block_cost_usd": 2.0,
    "hard_block_cost_usd": 5.0,
    "session_block_cost_usd": 5.0,
    "session_window_seconds": 86_400,
}
NO_NUMBERS = ["600,000", "$5", "", None, [], float("nan"), "nan", True]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in VALID:
        for prefix in ("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"):
            monkeypatch.delenv(prefix + name.upper(), raising=False)
    monkeypatch.setattr(policy, "_REPORTED_CAPS", set())


def verdict(cfg, tokens, model=LARGE):
    risk = RiskEstimate(model, tokens, tokens, tokens, 1_000, 0.0, 0.0)
    return policy.decide(risk, cfg, model_max_context_tokens=get_model_max_context(model)).decision


@pytest.mark.parametrize("bad", NO_NUMBERS)
@pytest.mark.parametrize("name", VALID)
def test_a_value_that_is_no_number_keeps_the_valid_one(monkeypatch, name, bad):
    old = {"spend_guard": {name: VALID[name]}}
    found = [policy.load_config({**old, "tokenpak_guard": {name: bad}})]
    found.append(policy.load_config(config_loader.with_guard_settings({}, old)))
    found.append(
        policy.load_config(config_loader.with_guard_settings({"tokenpak_guard": {name: bad}}, old))
    )
    if isinstance(bad, str):
        monkeypatch.setenv(f"TOKENPAK_GUARD_{name.upper()}", bad)
        found.append(policy.load_config(old))
    for cfg in found:
        assert getattr(cfg, name) == VALID[name]
        assert not cfg.fixed_limit_unreadable
        if name.endswith("_tokens"):
            assert getattr(cfg, f"user_{name}") == VALID[name]


def test_a_later_number_still_replaces_the_earlier_one():
    both = {"spend_guard": VALID, "tokenpak_guard": dict.fromkeys(VALID, 0)}
    cfg = policy.load_config(both)
    assert [getattr(cfg, name) for name in ("block_tokens", "hard_block_cost_usd")] == [0, 0]
    assert cfg.user_hard_block_tokens == 0


def test_the_hard_stop_of_an_earlier_section_still_refuses():
    raw = {
        "spend_guard": {"hard_block_tokens": 600_000},
        "tokenpak_guard": {"hard_block_tokens": "600,000"},
    }
    assert verdict(policy.load_config(raw), 610_000) == "hard_block"


@pytest.mark.parametrize("place", ["file", "environment"])
@pytest.mark.parametrize("name", ["block_tokens", "hard_block_tokens"])
def test_without_a_valid_value_the_built_in_limits_count(monkeypatch, caplog, name, place):
    """As before these models had a window. Other settings that are valid still count."""
    raw = {"tokenpak_guard": {name: "600,000"}} if place == "file" else {}
    if place == "environment":
        monkeypatch.setenv(f"TOKENPAK_GUARD_{name.upper()}", "600,000")
    with caplog.at_level(logging.WARNING):
        cfg = policy.load_config(raw)
        policy.load_config(raw)
    assert [verdict(cfg, n) for n in (490_000, 610_000, 1_000_000)] == [
        "allow",
        "block",
        "hard_block",
    ]
    assert len([r for r in caplog.records if name in r.getMessage()]) == 1
    limits = model_limits(cfg, LARGE)
    assert "500,000 input + output tokens (default fixed limit)" in limits["text"]
    assert limits["rules"] == ["window_percent", "default_fixed_limit"]
    # A limit of the user has priority over the built-in one.
    other = "hard_block_tokens" if name == "block_tokens" else "block_tokens"
    raw = {"tokenpak_guard": {**raw.get("tokenpak_guard", {}), other: 550_000}}
    cfg = policy.load_config(raw)
    assert verdict(cfg, 560_000) == ("hard_block" if other == "hard_block_tokens" else "block")
    # No change for a model whose window alone counts.
    assert verdict(cfg, 610_000, "claude-opus-5-5") == "allow"


@pytest.mark.parametrize("name", ["block_tokens", "hard_block_tokens"])
def test_an_infinite_token_limit_does_not_stop_the_load(name):
    cfg = policy.load_config({"tokenpak_guard": {name: float("inf")}})
    assert cfg.fixed_limit_unreadable and verdict(cfg, 610_000) == "block"


@pytest.mark.parametrize("empty", [None, "", " "])
def test_an_empty_value_sets_no_limit(empty):
    cfg = policy.load_config({"tokenpak_guard": {"hard_block_tokens": empty}})
    assert not cfg.fixed_limit_unreadable and verdict(cfg, 610_000) == "allow"


def test_the_check_still_names_the_value_that_is_ignored():
    raw = {
        "spend_guard": {"hard_block_tokens": 600_000},
        "tokenpak_guard": {"hard_block_tokens": "600,000"},
    }
    assert [p.name for p in check_settings(raw) if p.error] == ["tokenpak_guard.hard_block_tokens"]


def test_a_damaged_limit_in_the_file_keeps_the_one_from_the_start(monkeypatch, tmp_path):
    """With durable reservations each request reads the file again."""
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    path.write_text("tokenpak_guard: {hard_block_tokens: 600000}\n", encoding="utf-8")
    config_loader.load_config()
    for value, expected in (('"600,000"', 600_000), ("700000", 700_000)):
        path.write_text(f"tokenpak_guard: {{hard_block_tokens: {value}}}\n", encoding="utf-8")
        cfg = guard_snapshot_endpoint._effective_config()
        assert cfg.user_hard_block_tokens == expected
    path.write_text("{}\n", encoding="utf-8")  # A removed line still removes this limit.
    assert guard_snapshot_endpoint._effective_config().user_hard_block_tokens is None


def test_only_an_unreadable_limit_changes_the_digest_of_the_policy():
    def digest(guard):
        return guard_snapshot_endpoint._effective_policy(policy.load_config(guard))[1]

    assert digest({}) == digest({"tokenpak_guard": {"hard_block_tokens": None}})
    assert digest({}) != digest({"tokenpak_guard": {"hard_block_tokens": "600,000"}})
