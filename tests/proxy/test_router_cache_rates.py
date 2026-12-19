"""Proxy rate estimates must honor explicit catalog cache prices."""

from dataclasses import replace

import pytest

from tokenpak import models
from tokenpak.proxy.router import estimate_cost


@pytest.mark.parametrize(
    "model,reads,writes,expected",
    [
        ("claude-fable-5-1", 1_000_000, 0, 0.25),
        # Registered alias for the catalog entry, with its price for a long prompt.
        ("gpt-5.6", 0, 1_000_000, 12.5),
        ("gpt-4o", 1_000_000, 0, 1.25),
        ("gpt-4o-mini", 1_000_000, 0, 0.075),
        ("gpt-4.1", 1_000_000, 0, 0.50),
        ("gpt-4.1-mini", 1_000_000, 0, 0.10),
        ("o3", 1_000_000, 0, 0.50),
        ("claude-mythos-5-1", 1_000_000, 0, 0.25),
        ("claude-3-haiku-20240307", 1_000_000, 0, 0.03),
        ("claude-3-haiku-20240307", 0, 1_000_000, 0.30),
        # Separate uncached, cached-read, and cached-write partitions.
        ("claude-3-haiku-20240307", 500_000, 250_000, 0.1525),
    ],
)
def test_explicit_catalog_cache_prices(model, reads, writes, expected):
    assert estimate_cost(model, 1_000_000, 0, reads, writes) == pytest.approx(expected)


@pytest.mark.parametrize(
    "model, limit, low, high",
    [
        ("claude-haiku-5-5", 100_000, (0.10, 0.50, 0.01, 0.125), (0.50, 2.50, 0.05, 0.625)),
        ("gpt-6.2-astra", 272_000, (8, 40, 0.40, 10), (16, 60, 0.80, 20)),
        ("gpt-5.5", 272_000, (5, 30, 0.50, 6.25), (10, 45, 1, 12.5)),
    ],
)
def test_a_prompt_over_the_limit_costs_more_for_all_its_tokens(model, limit, low, high):
    for size, (fresh, output, read, write) in (
        (limit, low),
        (limit + 1, high),
        (5_000_000, high),
    ):
        expected = (size - 90_000) * fresh + 1_000 * output + 80_000 * read + 10_000 * write
        cost = estimate_cost(model, size, 1_000, 80_000, 10_000)
        assert cost == pytest.approx(expected / 1_000_000)


def test_explicit_zero_cache_prices_are_not_replaced_by_multipliers(monkeypatch):
    pricing = models.get_pricing("claude-sonnet-4-5")
    assert pricing is not None
    free_cache = replace(pricing, cache_read_per_mtok=0.0, cache_write_per_mtok=0.0)
    monkeypatch.setattr(models, "get_pricing", lambda _model: free_cache)

    assert estimate_cost("claude-sonnet-4-5", 1_000_000, 0, 500_000, 500_000) == 0.0


def test_explicit_cache_rates_preserve_uncached_input_and_output_costs():
    # Published catalog: input 0.25, output 1.25, read 0.03, write 0.30 per million.
    assert estimate_cost("claude-3-haiku-20240307", 1_000_000, 1_000_000) == 1.50


@pytest.mark.parametrize("model,expected", [("", 0.30), ("test-missing-cache", 0.25)])
def test_absent_explicit_cache_rate_preserves_legacy_estimate(model, expected, monkeypatch):
    pricing = models.ModelInfo("test-missing-cache", "openai", 2, 2.5, 10.0)
    monkeypatch.setattr(models, "get_pricing", lambda _model: pricing)
    assert estimate_cost(model, 1_000_000, 0, 1_000_000, 0) == pytest.approx(expected)
