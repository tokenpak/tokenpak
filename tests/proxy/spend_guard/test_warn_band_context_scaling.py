# SPDX-License-Identifier: Apache-2.0
"""The advisory warn band scales with the model's context window (TPK-008).

A fixed 100k-token warn band put every ordinary request of a long
large-context session in the warn band, and each one wrote a synchronous
audit row before the request was sent. When ``warn_tokens`` is left at its
default and the context window is known, the band is three quarters of the
window. A configured value is always used as given.
"""

from __future__ import annotations

import pytest

from tokenpak.proxy.spend_guard.contracts import RiskEstimate
from tokenpak.proxy.spend_guard.policy import (
    SpendGuardConfig,
    _effective_warn_tokens,
    decide,
    load_config,
)


def _est(tokens: int) -> RiskEstimate:
    return RiskEstimate(
        model="claude-opus-4-7",
        current_context_tokens=0,
        request_tokens=tokens,
        projected_input_tokens=tokens,
        projected_output_tokens=0,
        projected_cost_usd=0.0,
        cache_hit_ratio=0.0,
        rates={"input": 15.0, "output": 75.0, "cached": 1.5},
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "TOKENPAK_SPEND_GUARD_ENABLED"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (200_000, 150_000),
        (1_000_000, 750_000),
        (1, 0),
        (3, 2),
        (10**400, 10**400 * 3 // 4),
    ],
)
def test_default_band_is_three_quarters_of_a_known_window(context, expected):
    assert _effective_warn_tokens(SpendGuardConfig(), context) == expected


@pytest.mark.parametrize(
    "context",
    [None, 0, -1, -(10**400), True, False, 200_000.0, float("nan"), float("inf"), "200000", [], {}],
)
def test_unknown_or_malformed_window_keeps_the_fixed_default(context):
    assert _effective_warn_tokens(SpendGuardConfig(), context) == 100_000


def test_a_value_other_than_the_default_is_used_as_given():
    cfg = SpendGuardConfig()
    cfg.warn_tokens = 50_000
    assert _effective_warn_tokens(cfg, 1_000_000) == 50_000


def test_yaml_value_equal_to_the_default_is_explicit():
    cfg = load_config({"spend_guard": {"warn_tokens": 100_000}})
    assert cfg.warn_tokens_explicit is True
    assert _effective_warn_tokens(cfg, 1_000_000) == 100_000


def test_canonical_section_value_is_explicit():
    cfg = load_config({"tip_spend_guard": {"warn_tokens": 100_000}})
    assert cfg.warn_tokens_explicit is True


def test_env_value_equal_to_the_default_is_explicit(monkeypatch):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "100000")
    cfg = load_config({})
    assert cfg.warn_tokens_explicit is True
    assert _effective_warn_tokens(cfg, 1_000_000) == 100_000


def test_missing_key_is_not_explicit():
    cfg = load_config({"spend_guard": {"enabled": True}})
    assert cfg.warn_tokens_explicit is False
    assert cfg.warn_tokens == 100_000


@pytest.mark.parametrize("bad", ["abc", None, [], {}, "nan", float("nan"), "", "1.5e3"])
def test_malformed_yaml_value_keeps_the_fixed_default(bad):
    # A set but unparsable value keeps the fixed band it had before scaling.
    cfg = load_config({"spend_guard": {"warn_tokens": bad}})
    assert cfg.warn_tokens == 100_000
    assert cfg.warn_tokens_explicit is True
    assert _effective_warn_tokens(cfg, 1_000_000) == 100_000
    cfg.warn_cost_usd = 0.0
    assert decide(_est(120_000), cfg, model_max_context_tokens=200_000).decision == "warn"


@pytest.mark.parametrize("bad", ["lots", "", "nan", "1.5"])
def test_malformed_env_value_keeps_the_fixed_default(monkeypatch, bad):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_WARN_TOKENS", bad)
    cfg = load_config({})
    assert cfg.warn_tokens == 100_000
    assert cfg.warn_tokens_explicit is True
    assert _effective_warn_tokens(cfg, 1_000_000) == 100_000


def test_explicit_flag_is_not_part_of_the_config_repr():
    assert "warn_tokens_explicit" not in repr(SpendGuardConfig())


@pytest.mark.parametrize(
    ("tokens", "context", "expected"),
    [
        (120_000, 200_000, "allow"),  # was "warn" with the fixed 100k band
        (150_000, 200_000, "warn"),
        (120_000, None, "warn"),  # unknown window: fixed band
        (99_999, None, "allow"),
    ],
)
def test_decide_uses_the_scaled_band(tokens, context, expected):
    cfg = SpendGuardConfig()
    cfg.warn_cost_usd = 0.0
    out = decide(_est(tokens), cfg, model_max_context_tokens=context)
    assert out.decision == expected


def test_decide_keeps_an_explicit_band(monkeypatch):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "100000")
    cfg = load_config({})
    cfg.warn_cost_usd = 0.0
    assert decide(_est(120_000), cfg, model_max_context_tokens=200_000).decision == "warn"
