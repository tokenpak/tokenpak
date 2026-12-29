# SPDX-License-Identifier: Apache-2.0
"""Prices of current models, copied by hand from the official pages of 2026-12-18, 2026-12-19 and 2026-12-29.

https://platform.claude.com/docs/en/about-claude/pricing
https://developers.openai.com/api/docs/pricing
https://ai.google.dev/gemini-api/docs/pricing
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from tokenpak import _cli_core
from tokenpak.companion.budget.tracker import BudgetTracker
from tokenpak.companion.codex import rates_snapshot
from tokenpak.models import (
    PricingContext,
    get_model_costs,
    get_rates,
    get_registry,
    known_models,
    translate_model,
)
from tokenpak.prove import adapter
from tokenpak.proxy import router
from tokenpak.proxy.spend_guard.estimator import estimate
from tokenpak.telemetry import query_dsl
from tokenpak.telemetry.cost import CostEngine
from tokenpak.telemetry.cost_tracker import estimate_cost
from tokenpak.telemetry.pricing import PricingCatalog

#: USD per million tokens: input, output, cache read, cache write.
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20, 10),
    "claude-mythos-5-2": (8, 40, 0.20, 10),
    "claude-opus-5-6": (4, 20, 0.20, 5),
    "claude-sonnet-5-6": (2, 10, 0.10, 2.50),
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
    "gpt-5.6-cyber": (12.50, 75, 1.25, 15.625),
    # OpenAI lists no cached price for these: a cached token has the input price.
    "gpt-5.5-pro": (30, 180, 30, None),
    "gpt-5.4-pro": (30, 180, 30, None),
    "gpt-5.2-pro": (21, 168, 21, None),
    "gemini-4-carbon": (4, 20, 0.20, 4.0),
    "gemini-4-neon": (3, 15, 0.15, 3.0),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075, 1.50),
    "gemini-helium": (1.50, 7.50, 0.075, None),
    # The price from 2027-01-01 on. Until then Google asks half of it.
    "gemini-3.8-flash": (1.50, 7.50, 0.15, None),
    "gemini-3.6-flash": (1.50, 7.50, 0.15, None),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03, None),
    "gemini-3.1-pro-preview": (2, 12, 0.20, None),
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025, None),
    "gemini-3-flash-preview": (0.50, 3, 0.05, None),
    "gemini-2.5-flash-lite": (0.10, 0.40, 0.01, None),
}
#: Google sends requests for these to another model and asks the price of that one.
REPLACED = {
    "gemini-4-argon": "gemini-4-carbon",
    "gemini-3.7-flash": "gemini-3.8-flash",
    "gemini-3.5-flash": "gemini-3.6-flash",
    "gemini-2.5-pro": "gemini-3.8-flash",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
}
PRICES |= {old: PRICES[new] for old, new in REPLACED.items()}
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
    "gpt-5.5-pro": (272_000, (60, 270, 60, None)),
    "gpt-5.4-pro": (272_000, (60, 270, 60, None)),
    "gemini-3.1-pro-preview": (200_000, (4, 18, 0.40, None)),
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
        ("claude-opus-5-6", 8, None),
        ("claude-sonnet-5-6", 4, None),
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
        ("claude-mythos-5-2", "global.anthropic.claude-mythos-5-2"),
        ("claude-opus-5-6", "global.anthropic.claude-opus-5-6"),
        ("claude-sonnet-5-6", "global.anthropic.claude-sonnet-5-6"),
        ("claude-opus-5-5", "anthropic.claude-opus-5-5"),
        ("claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
        ("claude-haiku-5-5", "anthropic.claude-haiku-5-5"),
    ],
)
def test_a_current_model_has_its_window_and_its_bedrock_name(model, bedrock):
    assert get_registry().get_max_context(model) == 1_000_000
    assert translate_model(model, "bedrock") == bedrock


@pytest.mark.parametrize("model", [name for name in PRICES if name.startswith("gemini")])
def test_a_current_gemini_model_has_its_window_under_each_name(model):
    assert model in get_registry().context_window_models()
    for name in (model, f"models/{model}", f"google/{model}"):
        assert get_registry().get_max_context(name) == 1_048_576
        assert get_rates(name) == get_rates(model)


@pytest.mark.parametrize("model", [name for name in PRICES if name.startswith("claude")])
def test_a_current_claude_model_has_its_price_under_its_gateway_name(model):
    for name in (f"anthropic/{model}", f"anthropic/{model}-20261220"):
        assert get_registry().resolve(name).model_id == model
        assert get_registry().get_max_context(name) == 1_000_000
        assert estimate_cost(name, 1_000, 1_000) == estimate_cost(model, 1_000, 1_000)


#: A name with a date or another suffix, and the model whose price it has.
VARIANTS = {
    "gemini-3.1-pro-preview-customtools": "gemini-3.1-pro-preview",
    "gemini-2.5-flash-lite-preview-09-2025": "gemini-2.5-flash-lite",
    "gemini-2.5-pro-preview-03-25": "gemini-2.5-pro",
    "claude-opus-4-5-20251101": "claude-opus-4-5",
    "claude-opus-4-8[1m]": "claude-opus-4-8",
    "claude-opus-5-6[1m]": "claude-opus-5-6",
    "claude-haiku-5-5[1m]": "claude-haiku-5-5",
    "gpt-5.5-2026-04-23": "gpt-5.5",
    "gpt-5.5-pro-2026-04-23": "gpt-5.5-pro",
    "gpt-5.4-mini-2026-03-17": "gpt-5.4-mini",
    "gpt-6-luna-2026-12-01": "gpt-6-luna",
}


@pytest.mark.parametrize("name", VARIANTS)
def test_a_variant_never_gets_the_price_of_a_neighbour(name, tmp_path):
    model = VARIANTS[name]
    catalog = PricingCatalog.load()
    assert catalog.get_model(name) == catalog.get_model(model) is not None
    priced = CostEngine(db_path=str(tmp_path / "telemetry.db")).get_pricing(name)
    expected = rates(get_registry().resolve(model))[:2]
    assert (priced.input_rate * 1_000, priced.output_rate * 1_000) == pytest.approx(expected)


@pytest.mark.parametrize(
    "name, price",
    [
        ("claude-sonnet-4", (3, 15)),
        ("claude-sonnet-4-20250514", (3, 15)),
        ("claude-sonnet-4.6", (3, 15)),
        ("claude-opus-4.8", (5, 25)),
        ("claude-opus-4-latest", (5, 25)),
    ],
)
def test_a_name_without_a_row_gets_its_nearest_neighbour(name, price, tmp_path):
    """Each lookup took Sonnet 5.5 or an old Opus model for one of these names."""
    model = PricingCatalog.load().get_model(name)
    found = (model.input_per_token * 1e6, model.output_per_token * 1e6)
    assert found == pytest.approx(price)
    info = get_registry().resolve(name)
    assert (info.input_per_mtok, info.output_per_mtok) == price


def test_a_part_of_a_name_finds_the_shortest_stored_name(tmp_path):
    engine = CostEngine(db_path=str(tmp_path / "telemetry.db"))
    assert engine.get_pricing("").version == "fallback"
    assert engine.get_pricing("provider/claude-opus-5-5").input_rate == pytest.approx(0.004)
    assert engine.get_pricing("gemini-1.5").model == "gemini-1.5-pro"  # not the longer flash
    assert engine.get_pricing("gpt-5.4-n").model == "gpt-5.4"
    # A dated name of the same model counts more than the name of its family.
    assert engine.get_pricing("claude-3-opus").input_rate == pytest.approx(0.015)


def test_a_refresh_brings_the_prices_into_the_database_of_an_older_release(tmp_path):
    path = str(tmp_path / "telemetry.db")
    with closing(sqlite3.connect(CostEngine(db_path=path).db_path)) as conn, conn:
        conn.execute("UPDATE tp_pricing SET version='2026.12', input_rate=0.003")
    engine = CostEngine(db_path=path)
    assert engine.get_pricing("claude-haiku-5-5").input_rate == pytest.approx(0.003)
    key = "anthropic/claude-haiku-5-5"
    engine.apply_seed_refresh(engine.plan_seed_refresh([key], overrides={key: True}))
    assert engine.get_pricing("claude-haiku-5-5").input_rate == pytest.approx(0.0001)


def test_the_telemetry_engine_knows_the_price_of_a_long_prompt(tmp_path):
    engine = CostEngine(db_path=str(tmp_path / "telemetry.db"))
    for model, size, cost in (
        ("claude-haiku-5-5", 100_000, 0.0105),
        ("claude-haiku-5-5", 200_000, 0.1025),
        ("claude-haiku-5-5", 1_200_000, 0.6025),  # above its window, so above each band
        ("gpt-5.5", 200_000, 1.03),
        ("gpt-5.5", 300_000, 3.045),
        # The bands of these have a cache lifetime, and the engine does not know it.
        ("gpt-6-luna", 272_000, 0.0277),
        ("gpt-6-luna", 272_001, 0.0551502),
        ("gpt-6.2-astra", 300_000, 4.86),
        ("gpt-5.6-sol", 300_000, 3.045),
    ):
        assert engine.calculate(model, size, size, 1_000).actual_cost == pytest.approx(cost)


def test_no_paid_model_is_free_in_the_rate_file_of_the_hooks(tmp_path):
    path = rates_snapshot.refresh(tmp_path / "model_rates.tsv")
    written = dict(line.split("\t") for line in path.read_text().splitlines())
    assert set(written) == set(known_models())
    for model, rate in written.items():
        assert (int(rate) > 0) == (get_rates(model)["input"] > 0), model
    assert [written[m] for m in ("claude-haiku-5-5", "gpt-6-luna", "gpt-5-mini")] == ["1"] * 3
    assert [written[m] for m in ("claude-opus-5-5", "gpt-6-astra")] == ["4", "10"]


def test_a_free_model_stays_free_in_the_rate_file(tmp_path, monkeypatch):
    monkeypatch.setattr(rates_snapshot, "known_models", lambda: ["local"])
    monkeypatch.setattr(rates_snapshot, "get_rates", lambda model: {"input": 0.0})
    assert rates_snapshot.refresh(tmp_path / "rates.tsv").read_text() == "local\t0\n"


@pytest.mark.parametrize(
    "model, size, price",
    [
        ("gpt-5.5-pro", 1, 30),
        ("gpt-5.4-pro", 1, 30),
        ("gpt-5.2-pro", 1, 21),
        ("gpt-5.5-pro", 300_000, 60),
    ],
)
def test_a_pro_model_has_no_discount_for_cached_input(model, size, price):
    assert get_rates(model, input_tokens=size)["cached"] == price
    assert router.estimate_cost(model, size, 0, size) == pytest.approx(size * price / 1_000_000)


def test_the_spend_guard_gives_a_pro_model_no_discount():
    def cost(model):
        body = b'{"model": "m", "max_output_tokens": 1, "input": "hello"}'
        return estimate(body, model, fallback_session_tokens=100_000).rates

    assert cost("gpt-5.5-pro")["cached"] == cost("gpt-5.5-pro")["input"] == 30
    assert cost("gpt-5.5")["cached"] < cost("gpt-5.5")["input"]


def test_prove_uses_the_catalog_for_a_model_outside_its_own_list():
    assert adapter._get_model_rates("anthropic", "claude-opus-5-5") == get_rates("claude-opus-5-5")
    for model, cached in (
        ("gpt-5.5-pro", 30),
        ("gpt-4-turbo", 10),
    ):  # the second has no cache price
        assert adapter._get_model_rates("openai", model)["cached"] == cached
    assert adapter.estimate_cost("anthropic", "claude-haiku-5-5", 200_000, 1_000) == pytest.approx(
        0.1025
    )
    default = {"input": 3.0, "output": 15.0, "cached": 0.30}
    for provider, model in (("openai", "claude-opus-5-5"), ("anthropic", "claude-opus-99")):
        assert adapter._get_model_rates(provider, model) == default


def test_prove_counts_the_cached_tokens_of_a_prompt():
    """Anthropic reports them outside the input tokens, and OpenAI inside."""
    haiku = adapter.estimate_cost("anthropic", "claude-haiku-5-5", 500, 1_000, 150_000)
    assert haiku == pytest.approx((500 * 0.50 + 150_000 * 0.05 + 1_000 * 2.50) / 1e6)
    written = adapter.estimate_cost("anthropic", "claude-haiku-5-5", 500, 0, 0, 100_000)
    assert written == pytest.approx((500 * 0.50 + 100_000 * 0.625) / 1e6)
    luna = adapter.estimate_cost("openai", "gpt-6-luna", 150_500, 1_000, 150_000, 100)
    assert luna == pytest.approx((500 * 0.10 + 150_000 * 0.01 + 1_000 * 0.50) / 1e6)


@pytest.mark.parametrize(
    "read, written, cost",
    [(20_000, 100_000, 0.526), (None, 100_000, 0.522), (20_000, None, 0.026)],
)
def test_prove_takes_the_cached_tokens_from_the_answer(monkeypatch, read, written, cost):
    usage = {
        "input_tokens": 500,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": written,
    }
    events = (
        {"type": "message_start", "message": {"usage": usage}},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1_000},
        },
    )
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=stream)))
    monkeypatch.setattr(adapter.httpx, "Client", lambda **_: client)
    arm = adapter.ArmConfig(
        name="a",
        platform="proxy",
        provider="anthropic",
        model="claude-opus-5-5",
        base_url="http://provider.invalid",
    )
    turn = SimpleNamespace(number=1, label="one", prompt="hello")
    result = adapter.run_arm(arm, [turn], "system", 100)
    assert result.turns[0].cost_usd == pytest.approx(cost)


def test_compare_uses_the_size_of_the_request(monkeypatch, capsys):
    event = {"model": "claude-haiku-5-5", "input_tokens": 200_000, "output_tokens": 1_000}
    monkeypatch.setattr(query_dsl, "get_recent_events", lambda limit: [event])
    _cli_core.cmd_compare(argparse.Namespace(last=1))
    assert "$0.1025" in capsys.readouterr().out


def test_a_sum_of_many_requests_has_the_price_of_a_short_one():
    from tokenpak.telemetry.pricing_rates import calculate_request_cost_baseline

    assert calculate_request_cost_baseline("claude-haiku-5-5", 1_000_000) == pytest.approx(0.10)
