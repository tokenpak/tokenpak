# SPDX-License-Identifier: Apache-2.0
"""Prices of current models, copied by hand from the official pages of 2026-12-18.

https://platform.claude.com/docs/en/about-claude/pricing
https://developers.openai.com/api/docs/pricing
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from tokenpak.companion.budget.tracker import BudgetTracker
from tokenpak.models import (
    PricingContext,
    get_model_costs,
    get_rates,
    get_registry,
    translate_model,
)
from tokenpak.telemetry.cost_tracker import estimate_cost

#: USD per million tokens: input, output, cache read, cache write.
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20, 10),
    "claude-mythos-5-2": (8, 40, 0.20, 10),
    "claude-opus-5-5": (4, 20, 0.20, 5),
    "claude-sonnet-5-5": (2, 10, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "gpt-6.3-astra": (8, 40, 0.40, 10),
    "gpt-6.2-astra": (8, 40, 0.40, 10),
    "gpt-6-astra": (10, 50, 1, 12.50),
    "gpt-6.2-sol": (2, 10, 0.10, 2.50),
    "gpt-6.1-sol": (2, 10, 0.10, 2.50),
    "gpt-6-sol": (2, 10, 0.20, 2.50),
    "gpt-6.1-terra": (1, 5, 0.05, 1.25),
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.125),
    "gpt-5.5-pro": (30, 180, None, None),
    "gpt-5.4-pro": (30, 180, None, None),
    "gpt-5.2-pro": (21, 168, None, None),
}
#: The same for a prompt of more tokens than the limit.
LONG = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05, 0.625)),
    "gpt-6.3-astra": (272_000, (16, 60, 0.80, 20)),
    "gpt-6.2-astra": (272_000, (16, 60, 0.80, 20)),
    "gpt-6-astra": (272_000, (20, 75, 2, 25)),
    "gpt-6.2-sol": (272_000, (4, 15, 0.20, 5)),
    "gpt-6.1-sol": (272_000, (4, 15, 0.20, 5)),
    "gpt-6-sol": (272_000, (4, 15, 0.40, 5)),
    "gpt-6.1-terra": (272_000, (2, 7.50, 0.10, 2.50)),
    "gpt-6-luna": (272_000, (0.20, 0.75, 0.02, 0.25)),
    "gpt-5.6-sol": (272_000, (10, 45, 1, 12.50)),
    "gpt-5.6-terra": (272_000, (4, 18, 0.40, 5)),
    "gpt-5.6-luna": (272_000, (0.40, 1.80, 0.04, 0.50)),
    "gpt-5.5": (272_000, (10, 45, 1, None)),
    "gpt-5.4": (272_000, (5, 22.50, 0.50, None)),
    "gpt-5.5-pro": (272_000, (60, 270, None, None)),
    "gpt-5.4-pro": (272_000, (60, 270, None, None)),
}


def rates(info):
    return (
        info.input_per_mtok,
        info.output_per_mtok,
        info.cache_read_per_mtok,
        info.cache_write_per_mtok,
    )


@pytest.mark.parametrize("model", PRICES)
def test_a_current_model_has_its_own_price(model):
    for name in (model, f"{model}-20261218"):
        info = get_registry().resolve(name)
        assert (info.model_id, info.source) == (model, "seed")
        assert rates(info) == PRICES[model]


@pytest.mark.parametrize("model", LONG)
def test_a_long_prompt_has_its_own_price(model):
    limit, high = LONG[model]
    info = get_registry().resolve(model)
    assert rates(info.for_prompt(limit)) == rates(info)
    for size in (limit + 1, 900_000, 50_000_000):
        assert rates(info.for_prompt(size)) == high


@pytest.mark.parametrize(
    "model, write, long_write",
    [
        ("claude-fable-5-2", 16, None),
        ("claude-mythos-5-2", 16, None),
        ("claude-opus-5-5", 8, None),
        ("claude-sonnet-5-5", 4, None),
        ("claude-haiku-5-5", 0.20, 1),
    ],
)
def test_a_one_hour_cache_write_has_its_own_price(model, write, long_write):
    info = get_registry().resolve(model)
    for size, expected in ((1_000, write), (100_000, write), (100_001, long_write or write)):
        band = info.rate_band_for(PricingContext(size, cache_ttl_seconds=3600))
        assert band.cache_write_per_mtok == expected
        assert band.input_per_mtok == info.for_prompt(size).input_per_mtok


def test_only_a_number_of_tokens_selects_the_price_of_a_long_prompt():
    info = get_registry().resolve("claude-haiku-5-5")
    for size in (None, 0, -1, True, 1e9, "200000", float("nan")):
        assert info.for_prompt(size) is info
    assert get_registry().resolve("claude-opus-5-5").for_prompt(10**30).input_per_mtok == 4


def test_the_price_of_another_workload_is_not_used():
    info = get_registry().resolve("claude-haiku-5-5")
    long = info.rate_bands[-1]
    for other in (
        {"service_tiers": ("batch",)},
        {"regions": ("us",)},
        {"input_modalities": ("audio",)},
        {"output_modalities": ("audio",)},
    ):
        changed = replace(info, rate_bands=(replace(long, **other),))
        assert changed.for_prompt(500_000) is changed
    steps = replace(info, rate_bands=(*info.rate_bands, replace(long, min_input_tokens=400_000)))
    assert steps.for_prompt(300_000).cache_write_per_mtok == 0.625
    assert steps.for_prompt(400_000).cache_write_per_mtok == long.cache_write_per_mtok == 1


def test_each_cost_of_one_request_uses_its_size(tmp_path):
    model = "claude-haiku-5-5"
    assert get_rates(model) == {"input": 0.10, "output": 0.50, "cached": 0.01}
    assert get_rates(model, input_tokens=100_001) == {"input": 0.50, "output": 2.50, "cached": 0.05}
    assert get_model_costs(model, input_tokens=100_001) == {"input": 0.50, "output": 2.50}
    assert estimate_cost(model, 200_000, 1_000) == pytest.approx(0.1025)
    tracker = BudgetTracker(db_path=tmp_path / "costs.db")
    assert tracker.estimate(200_000, 150_000, model).estimated_cost_usd == pytest.approx(0.0325)
    tracker.record(200_000, 1_000, 150_000, model)
    assert tracker.session_cost == pytest.approx(0.035)


@pytest.mark.parametrize(
    "model, bedrock",
    [
        ("claude-fable-5-2", "global.anthropic.claude-fable-5-2"),
        ("claude-opus-5-5", "anthropic.claude-opus-5-5"),
        ("claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
        ("claude-haiku-5-5", "anthropic.claude-haiku-5-5"),
    ],
)
def test_a_current_model_has_its_window_and_its_bedrock_name(model, bedrock):
    assert get_registry().get_max_context(model) == 1_000_000
    assert translate_model(model, "bedrock") == bedrock
