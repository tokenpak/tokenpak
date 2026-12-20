"""Workload pricing remains coherent across persistence, updates and thresholds."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tokenpak.core import _usage_facts
from tokenpak.models import (
    PricingContext,
    RateBand,
    _cache_pricing,
    estimate_cost,
    get_registry,
)
from tokenpak.proxy.cache_audit import run_cache_audit
from tokenpak.proxy.monitor import Monitor
from tokenpak.services.providers import _registry
from tokenpak.telemetry import pricing
from tokenpak.telemetry.cost import (
    UNIT_BASIS_USD_PER_1K,
    CostEngine,
    Pricing,
    StalePricingRefreshPlanError,
    calculate_actual,
)
from tokenpak.telemetry.pricing_rates import calculate_fleet_savings, calculate_request_cost


@pytest.fixture
def bands():
    short = RateBand(
        "short",
        4,
        20,
        "fixture",
        "https://example.com/pricing",
        cache_read_per_mtok=0.4,
        cache_write_per_mtok=5,
        max_input_tokens=272001,
        service_tiers=("standard",),
    )
    return (
        short,
        replace(
            short,
            band_id="long",
            input_per_mtok=8,
            output_per_mtok=30,
            cache_read_per_mtok=0.8,
            cache_write_per_mtok=10,
            min_input_tokens=272001,
            max_input_tokens=None,
        ),
    )


@pytest.fixture
def engine(tmp_path, bands):
    engine = CostEngine(str(tmp_path / "pricing.db"), strict_unknown_units=True)
    engine.add_pricing(
        "example",
        "context-model",
        0.012,
        0.040,
        version="fixture",
        effective_date="2026-01-01",
        rate_bands=bands,
    )
    return engine


def test_roundtrip_bands_and_scalar_compatibility(engine, bands):
    restarted = CostEngine(engine.db_path, strict_unknown_units=True)
    scalar = restarted.get_pricing("context-model")
    assert scalar.rate_bands == bands
    assert scalar.input_rate == 0.012
    assert scalar.unit_basis == UNIT_BASIS_USD_PER_1K
    assert scalar.selected_band is None
    for tokens, expected, rate in [(272000, "short", 0.004), (272001, "long", 0.008)]:
        contextual = restarted.get_pricing("context-model", context=PricingContext(tokens))
        assert contextual.selected_band == expected
        assert contextual.input_rate == rate
        assert contextual.source_url == "https://example.com/pricing"


def test_compression_crosses_threshold_and_prices_output_at_each_band(engine):
    result = engine.calculate(
        "context-model", 300000, 250000, 10000, cache_read_tokens=100000, cache_write_tokens=20000
    )
    assert result.baseline_cost == pytest.approx(300000 * 8e-6 + 10000 * 30e-6)
    assert result.actual_cost == pytest.approx(
        130000 * 4e-6 + 100000 * 0.4e-6 + 20000 * 5e-6 + 10000 * 20e-6
    )
    assert result.baseline_rate_band == "long"
    assert result.actual_rate_band == "short"
    assert result.to_dict()["actual_rate_band"] == "short"


def test_context_count_cannot_select_a_cheaper_band(engine):
    with pytest.raises(ValueError, match="differs"):
        engine.calculate(
            "context-model", 300000, 300000, 0, context=PricingContext(input_tokens=200000)
        )


def test_resolved_discount_cannot_survive_an_unmatched_workload(engine):
    price = engine.get_pricing("context-model", context=PricingContext(1000))
    with pytest.raises(ValueError, match="does not match"):
        price.for_context(PricingContext(1000, service_tier="batch"))


def test_a_workload_without_a_lifetime_gets_the_long_price_of_the_shortest_one(bands):
    short, long = bands
    price = Pricing(
        provider="example",
        model="m",
        input_rate=0.012,
        output_rate=0.02,
        version="v",
        effective_date="2026-01-01",
        rate_bands=(
            replace(long, band_id="batch", service_tiers=("batch",)),  # no lifetime
            replace(short, band_id="short-1h", cache_ttl_seconds=3600),
            replace(long, band_id="long-1h", cache_ttl_seconds=3600),
            replace(long, band_id="long-5m", cache_ttl_seconds=300),
        ),
    )

    def selected(tokens, **context):
        return price.for_context(PricingContext(tokens, **context)).selected_band

    assert selected(272_001) == "long-5m"
    assert selected(272_000) is None  # a short prompt keeps the rates of the row
    assert price.for_context(PricingContext(1_000)).input_rate == 0.012
    assert selected(272_001, cache_ttl_seconds=3600) == "long-1h"
    assert selected(272_001, cache_ttl_seconds=600) is None  # a known lifetime never changes
    assert selected(272_001, service_tier="flex") is None


def test_equal_overlap_refuses_cost_instead_of_using_scalar(engine, bands):
    engine.add_pricing(
        "example",
        "ambiguous",
        0.001,
        0.002,
        rate_bands=(bands[0], replace(bands[0], band_id="overlap")),
    )
    with pytest.raises(ValueError, match="ambiguous"):
        engine.calculate("ambiguous", 1000, 1000, 100)


def test_actual_cache_components_are_charged_in_per_thousand_units(engine):
    engine.add_pricing("example", "scalar-cache", 3, 15, cache_read_rate=0.3, cache_write_rate=3.75)
    result = engine.calculate(
        "scalar-cache", 1000, 1000, 100, cache_read_tokens=400, cache_write_tokens=200
    )
    assert result.actual_cost == pytest.approx(1.2 + 0.12 + 0.75 + 1.5)
    assert result.baseline_cost == pytest.approx(4.5)


def test_unknown_cache_discount_is_not_free(engine):
    engine.add_pricing("example", "no-cache-rate", 3, 15)
    result = engine.calculate("no-cache-rate", 1000, 1000, 100, cache_read_tokens=400)
    assert result.actual_cost == pytest.approx(result.baseline_cost)
    assert result.savings_amount == 0


def test_fresh_seed_uses_current_bands_and_cache_rates(engine):
    price = engine.get_pricing(
        "gpt-5.6-sol", context=PricingContext(300000, cache_ttl_seconds=1800)
    )
    assert price.input_rate == 0.010
    assert price.output_rate == 0.045
    assert price.cache_read_rate == 0.001
    result = engine.calculate("claude-sonnet-4-6", 1000, 1000, 100, cache_read_tokens=400)
    assert result.actual_cost == pytest.approx(600 * 3e-6 + 400 * 0.3e-6 + 100 * 15e-6)


def test_explicit_refresh_inserts_bands_without_rewriting_legacy_row(tmp_path):
    db = tmp_path / "existing.db"
    engine = CostEngine(str(db))
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE tp_pricing SET rate_bands_json=NULL, cache_read_rate=NULL, cache_write_rate=NULL"
        )
        old = conn.execute("SELECT * FROM tp_pricing ORDER BY id").fetchall()
    restarted = CostEngine(str(db))
    assert restarted.get_pricing("gpt-5.6-sol").rate_bands == ()
    key = "openai/gpt-5.6-sol"
    plan = restarted.plan_seed_refresh(
        selected_models=[key], overrides={key: True}, version="with-bands"
    )
    assert restarted.apply_seed_refresh(plan)["inserted"] == 1
    with sqlite3.connect(db) as conn:
        current = conn.execute("SELECT * FROM tp_pricing ORDER BY id").fetchall()
    assert current[:-1] == old
    assert restarted.get_pricing("gpt-5.6-sol").rate_bands


@pytest.mark.parametrize(
    "read,write,expected", [(2000, 2000, 0.3), (-20, -50, 3.0), (0, 2000, 3.75)]
)
def test_cache_subsets_never_double_count_or_exceed_final_input(read, write, expected):
    price = Pricing(
        "example",
        "model",
        3,
        15,
        "fixture",
        "2026-01-01",
        cache_read_rate=0.3,
        cache_write_rate=3.75,
    )
    assert calculate_actual(1000, 0, price, read, cache_write_tokens=write) == pytest.approx(
        expected
    )


def test_other_process_band_update_is_visible_without_restart(engine, bands):
    assert engine.get_pricing("context-model", context=PricingContext(1000)).input_rate == 0.004
    changed = [replace(bands[0], input_per_mtok=7), bands[1]]
    with sqlite3.connect(engine.db_path) as conn:
        conn.execute(
            "UPDATE tp_pricing SET rate_bands_json=? WHERE model=?",
            (json.dumps([b.to_mapping() for b in changed]), "context-model"),
        )
    assert engine.get_pricing("context-model", context=PricingContext(1000)).input_rate == 0.007


@pytest.mark.parametrize("payload", ["{}", "null", '[{"id":"broken"}]'])
def test_corrupt_persisted_bands_never_fall_back_to_cheap_scalar(engine, payload):
    with sqlite3.connect(engine.db_path) as conn:
        conn.execute(
            "UPDATE tp_pricing SET rate_bands_json=? WHERE model=?", (payload, "context-model")
        )
    with pytest.raises(ValueError):
        engine.calculate("context-model", 1000, 1000, 10)


@pytest.mark.parametrize("applied", [False, True])
def test_band_change_invalidates_refresh_plan_and_applied_receipt(engine, bands, applied):
    key = "anthropic/claude-sonnet-4-6"
    plan = engine.plan_seed_refresh(
        selected_models=[key], overrides={key: True}, version="test-refresh"
    )
    if applied:
        engine.apply_seed_refresh(plan)
        assert engine.apply_seed_refresh(plan)["status"] == "already_applied"
    changed = [replace(bands[0], input_per_mtok=7), bands[1]]
    with sqlite3.connect(engine.db_path) as conn:
        conn.execute(
            "UPDATE tp_pricing SET rate_bands_json=? WHERE model=?",
            (json.dumps([b.to_mapping() for b in changed]), "context-model"),
        )
    with pytest.raises(StalePricingRefreshPlanError):
        engine.apply_seed_refresh(plan)


def test_additive_upgrade_preserves_scalar_history_and_does_not_seed(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE tp_pricing (
            id INTEGER PRIMARY KEY, version TEXT, effective_date TEXT, provider TEXT,
            model TEXT, input_rate REAL, output_rate REAL, source TEXT, currency TEXT)""")
        conn.execute(
            "INSERT INTO tp_pricing VALUES (1,'old','2025-01-01','example','old',3,15,'custom','USD')"
        )
    engine = CostEngine(str(db))
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT * FROM tp_pricing").fetchall()
        assert len(row) == 1
        assert row[0][:9] == (1, "old", "2025-01-01", "example", "old", 3, 15, "custom", "USD")
    assert engine.get_pricing("old").rate_bands == ()


@pytest.mark.parametrize("value", [True, -1, float("inf"), float("nan"), 10**400])
def test_custom_cache_rates_must_be_finite_non_negative(engine, value):
    with pytest.raises(ValueError):
        engine.add_pricing("example", "bad-rate", 1, 2, cache_read_rate=value)


#: USD per million tokens: input 8, cache read 0.20, write for 5 minutes 10 and for 1 hour 16.
FABLE = "claude-fable-5-2"
#: 600 uncached, 200 read, 100 written for 5 minutes and 100 for 1 hour.
FIXTURE_COST = 0.00744


def ledger(folder, rows):
    """A ledger of the proxy with these values for each request."""
    monitor = Monitor(str(folder / "monitor.db"))
    with closing(sqlite3.connect(monitor.db_path)) as conn, conn:
        for row in rows:
            row = {"timestamp": datetime.now().isoformat(), "status_code": 200, **row}
            conn.execute(
                f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
    return str(monitor.db_path)


def request(model, prompt, read=0, short=0, long=0, output=0, unknown=0):
    return {
        "model": model,
        "input_tokens": prompt,
        "output_tokens": output,
        "cache_read_tokens": read,
        "cache_creation_tokens": short + long + unknown,
        "cache_creation_ephemeral_5m_tokens": short,
        "cache_creation_ephemeral_1h_tokens": long,
    }


def by_catalog(model, prompt, read=0, short=0, long=0, output=0, unknown=0):
    written = short + long + unknown
    return (
        pricing.PricingCatalog.load()
        .compute_cost(
            model, prompt, prompt, output, read, written, cache_write_5m=short, cache_write_1h=long
        )
        .actual_cost
    )


def by_request(model, prompt, read=0, short=0, long=0, output=0, unknown=0):
    written = short + long + unknown
    return calculate_request_cost(
        model,
        prompt - read - written,
        read,
        written,
        output,
        cache_creation_5m_tokens=short,
        cache_creation_1h_tokens=long,
    )


PRICED_BY = {"catalog": by_catalog, "request": by_request}


@pytest.fixture(params=PRICED_BY)
def price(request):
    return PRICED_BY[request.param]


def test_each_token_of_a_request_counts_once_at_its_own_price(price):
    assert price(FABLE, 1_000, 200, 100, 100) == pytest.approx(FIXTURE_COST)
    assert price(FABLE, 1_000, 200, 100, 100, output=1_000) == pytest.approx(FIXTURE_COST + 0.04)


def test_counts_can_be_floats(price):
    """As in the output of a report. `main` took them too."""
    parts = (200.0, 100.0, 100.0)
    assert price(FABLE, 1_000.0, *parts) == pytest.approx(FIXTURE_COST)
    assert pricing.compute_baseline_cost(FABLE, 1_000.0) == pytest.approx(0.008)


def test_the_cost_engine_prices_both_lifetimes(tmp_path):
    engine = CostEngine(str(tmp_path / "pricing.db"))
    tokens = dict(cache_read_tokens=200, cache_write_tokens=200, cache_write_1h_tokens=100)
    result = engine.calculate(FABLE, 1_000, 1_000, 0, **tokens)
    assert result.actual_cost == pytest.approx(FIXTURE_COST)
    # A write that nobody told a lifetime for has the price of the shortest one.
    tokens["cache_write_1h_tokens"] = 0
    result = engine.calculate(FABLE, 1_000, 1_000, 0, **tokens)
    assert result.actual_cost == pytest.approx(FIXTURE_COST - 100 * 6e-6)
    # More one-hour tokens than written tokens are not possible: the count tells nothing.
    for impossible in (900, -1):
        tokens["cache_write_1h_tokens"] = impossible
        result = engine.calculate(FABLE, 1_000, 1_000, 0, **tokens)
        assert result.actual_cost == pytest.approx(FIXTURE_COST - 100 * 6e-6)


def test_the_cost_engine_prices_a_long_write_in_a_long_prompt(tmp_path):
    engine, model = CostEngine(str(tmp_path / "pricing.db")), "claude-haiku-5-5"
    for tokens in (100_000, 100_001):
        (band,) = (
            band
            for band in get_registry().resolve(model).rate_bands
            if band.cache_ttl_seconds == 3600 and bool(band.min_input_tokens) == (tokens > 100_000)
        )
        result = engine.calculate(
            model, tokens, tokens, 0, cache_write_tokens=tokens, cache_write_1h_tokens=tokens
        )
        assert result.actual_cost == pytest.approx(tokens * band.cache_write_per_mtok / 1e6)


def test_the_cost_engine_takes_the_one_hour_price_of_the_same_workload(bands):
    short = replace(bands[0], cache_ttl_seconds=300, service_tiers=("standard", "batch"))
    hour = replace(short, cache_ttl_seconds=3600, service_tiers=("standard",), band_id="hour")
    price = Pricing(
        provider="example",
        model="m",
        input_rate=0.004,
        output_rate=0.02,
        cache_write_rate=0.005,
        version="v",
        effective_date="2026-01-01",
        rate_bands=(
            short,
            replace(hour, cache_write_per_mtok=8),
            replace(hour, band_id="b", cache_write_per_mtok=3, service_tiers=("batch",)),
        ),
    )

    def written_for_an_hour(**context):
        return calculate_actual(
            200_000,
            0,
            price,
            cache_write_tokens=200_000,
            cache_write_1h_tokens=200_000,
            context=PricingContext(**context) if context else None,
        )

    result = CostEngine._calculate_with_pricing(
        "m",
        200_000,
        200_000,
        0,
        price,
        cache_write_tokens=200_000,
        cache_write_1h_tokens=200_000,
        context=PricingContext(service_tier="batch"),
    )
    assert result.actual_cost == pytest.approx(0.2 * 3)
    assert written_for_an_hour() == pytest.approx(0.2 * 8)
    assert written_for_an_hour(service_tier="batch") == pytest.approx(0.2 * 3)
    assert written_for_an_hour(service_tier="flex") == pytest.approx(0.2 * 5)  # no band for it


def test_a_ledger_adds_the_costs_of_requests(tmp_path):
    rows = [request(FABLE, 100_000, 20_000, 10_000, 10_000), request(FABLE, 100_000, 100_000)]
    result = calculate_fleet_savings(ledger(tmp_path, rows))
    assert result["cost_with_tokenpak"] == pytest.approx(100 * FIXTURE_COST + 0.02)
    # The same tokens without a cache read cost 7.8 more for each million.
    assert result["total_saved"] == pytest.approx(0.12 * 7.8)
    assert result["cost_without_tokenpak"] == pytest.approx(
        result["cost_with_tokenpak"] + result["total_saved"]
    )
    (model,) = result["per_model"]
    assert model["cache_hit_percent"] == 60.0  # 120,000 of 200,000 tokens of both prompts
    assert result["velocity"] == {
        name: result["total_saved"]
        for name in ("last_hour_saved", "last_24h_saved", "all_time_saved")
    }


def observed(provider, model, estimate, counted, **tokens):
    """A request as the proxy writes it: its own estimate, and the counts of the provider."""
    row = {**request(model, counted, **tokens), "provider_usage_source": "provider_usage_object"}
    names = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
    row |= {f"provider_{name}": row[name] for name in names}
    return {**row, "provider_usage_provider": provider, "input_tokens": estimate}


def test_a_ledger_has_the_counts_of_the_provider_first(tmp_path):
    """The estimate has no system prompt and no tools, so most prompts are larger."""

    def costs(name, *rows):
        (tmp_path / name).mkdir()
        db = ledger(tmp_path / name, rows)
        result, audit = calculate_fleet_savings(db), run_cache_audit(db)["summary"]
        assert result["total_saved"] == pytest.approx(audit["cache_saved_usd"], abs=1e-3)
        return result["cost_with_tokenpak"]

    # Claude counts cached tokens apart from the input: 600 of 1,000 tokens are new.
    claude = observed("anthropic", FABLE, 550, 600, read=200, short=100, long=100)
    assert costs("claude", *[claude] * 1_000) == pytest.approx(1_000 * FIXTURE_COST)
    # OpenAI and Google count them in the input.
    astra = observed("openai", "gpt-6.3-astra", 9_000, 300_000, read=150_000)
    price = get_registry().resolve("gpt-6.3-astra").for_prompt(300_000)
    expected = 0.15 * (price.input_per_mtok + price.cache_read_per_mtok)
    assert costs("astra", astra) == pytest.approx(expected)
    flash = observed("google", "gemini-3.5-flash", 9_000, 10_000, read=5_000)
    price = get_registry().resolve("gemini-3.5-flash")
    expected = 0.005 * (price.input_per_mtok + price.cache_read_per_mtok)
    assert costs("flash", *[flash] * 100) == pytest.approx(100 * expected, abs=1e-3)


def test_reports_know_each_provider_that_registers():
    """Also one that does not load the parsers, as the reports of `telemetry`."""
    program = (
        "from tokenpak.core._usage_facts import INPUT_INCLUDES_CACHE as known; before = dict(known);"
        "from tokenpak.services.providers import _registry as r;"
        "assert before == {n: r.get_input_tokens_include_cache(n) for n in r._REGISTRY}, before"
    )
    subprocess.run([sys.executable, "-c", program], check=True, cwd=Path(__file__).parents[2])
    assert _registry._INPUT_TOKENS_INCLUDE_CACHE is _usage_facts.INPUT_INCLUDES_CACHE


def test_many_short_prompts_do_not_get_the_price_of_a_long_one(tmp_path):
    # Above 100,000 tokens, each token of this model costs five times as much.
    short = request("claude-haiku-5-5", 60_000)
    one, ten = ledger(tmp_path, [short]), tmp_path / "ten"
    ten.mkdir()
    expected = calculate_fleet_savings(one)["cost_with_tokenpak"]
    result = calculate_fleet_savings(ledger(ten, [short] * 10))["cost_with_tokenpak"]
    assert result == pytest.approx(10 * expected)


@pytest.mark.parametrize("sizes", [(99_999, 100_000, 100_001), (100_001, 100_000, 1)])
def test_a_ledger_prices_short_and_long_prompts_side_by_side(tmp_path, sizes):
    model = "claude-haiku-5-5"
    low, high = (get_registry().resolve(model).for_prompt(n).input_per_mtok for n in (1, 100_001))
    result = calculate_fleet_savings(ledger(tmp_path, [request(model, n) for n in sizes]))
    expected = sum(n * (low if n <= 100_000 else high) for n in sizes) / 1_000_000
    assert low < high and result["cost_with_tokenpak"] == pytest.approx(expected, abs=1e-4)


def test_a_long_prompt_without_compression_has_the_long_price():
    model = "claude-haiku-5-5"
    low, high = (get_registry().resolve(model).for_prompt(n).input_per_mtok for n in (1, 200_000))
    cost = pricing.PricingCatalog.load().compute_cost(model, 200_000, 50_000, 0)
    assert cost.baseline_cost == pytest.approx(0.2 * high)
    assert cost.actual_cost == pytest.approx(0.05 * low)
    assert pricing.compute_baseline_cost(model, 200_000) == pytest.approx(0.2 * high)
    assert pricing.compute_baseline_cost(model, 50_000) == pytest.approx(0.05 * low)


@pytest.mark.parametrize("prompt", [1_000, 150_000, 300_000])
def test_a_report_and_the_proxy_have_the_same_price_for_each_model(prompt):
    """Without a lifetime, both take the standard price of a write."""
    models = [info.model_id for info in get_registry().all_models()] + ["no-such-model"]
    for model in models:
        for read, written in ((0, 0), (prompt, 0), (0, prompt), (prompt // 2, prompt // 4)):
            reported = calculate_request_cost(model, prompt - read - written, read, written, 500)
            expected = estimate_cost(model, prompt, 500, read, written)
            assert reported == pytest.approx(expected, abs=1e-6), (model, read, written)


def test_each_lifetime_of_a_ledger_has_its_own_price(tmp_path):
    rows = [request(FABLE, 400_000, short=300_000, long=100_000)]
    result = calculate_fleet_savings(ledger(tmp_path, rows))
    assert result["cost_with_tokenpak"] == pytest.approx(0.3 * 10 + 0.1 * 16)


def test_the_most_used_model_of_a_ledger_comes_first(tmp_path):
    models = ["claude-haiku-5-5", FABLE, FABLE, "gpt-5.4", FABLE, "gpt-5.4"]
    result = calculate_fleet_savings(ledger(tmp_path, [request(m, 10) for m in models]))
    assert [row["model"] for row in result["per_model"]] == [FABLE, "gpt-5.4", models[0]]


@pytest.mark.parametrize(("period", "days"), [("1h", 0.04), ("24h", 1), ("7d", 7), ("30d", 30)])
def test_each_period_of_a_ledger_has_its_own_length(tmp_path, period, days):
    now = datetime.now()
    rows = [
        {**request(FABLE, 10), "timestamp": (now - timedelta(days=age)).isoformat()}
        for age in (days * 0.9, days * 1.1)
    ]
    assert calculate_fleet_savings(ledger(tmp_path, rows), period)["total_requests"] == 1


def test_a_window_of_a_ledger_has_only_its_requests(tmp_path):
    old = {**request(FABLE, 10_000, 10_000), "timestamp": "2026-01-01T00:00:00"}
    db = ledger(tmp_path, [request(FABLE, 10_000, 10_000), old, old])
    assert calculate_fleet_savings(db)["total_requests"] == 3
    day = calculate_fleet_savings(db, "24h")
    assert day["total_requests"] == 1
    assert day["velocity"]["last_24h_saved"] == pytest.approx(0.078)
    assert day["velocity"]["all_time_saved"] == pytest.approx(3 * 0.078)


def test_an_old_or_strange_ledger_still_has_a_report(tmp_path):
    db = tmp_path / "old.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp TEXT, model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cache_read_tokens INTEGER, cache_creation_tokens INTEGER)"
        )
        conn.executemany(
            "INSERT INTO requests VALUES (datetime('now'), ?, ?, ?, ?, ?)",
            [(FABLE, 100_000, 0, 0, 100_000), (None, None, None, None, None), (FABLE, "x", 0, 0, 0)]
            # An estimate of the prompt that is smaller than its cached part, so it is the
            # other part, and the prompt has the long price of this model.
            + [(FABLE, 100_000, 0, 1_000_000, 0), ("claude-haiku-5-5", 60_000, 0, 90_000, 0)],
        )
    result = calculate_fleet_savings(str(db))
    costs = {row["model"]: row["cost"] for row in result["per_model"]}
    long = get_registry().resolve("claude-haiku-5-5").for_prompt(150_000)
    haiku = 0.06 * long.input_per_mtok + 0.09 * long.cache_read_per_mtok
    expected = {FABLE: 1.0 + 0.8 + 0.2, "claude-haiku-5-5": haiku, None: 0.0}
    assert costs == pytest.approx(expected, abs=1e-4)
    assert calculate_fleet_savings(str(tmp_path / "none.db"))["total_requests"] == 0


@pytest.mark.parametrize(
    ("short", "long", "unknown", "cost"),
    [
        (1_000, 0, 0, 10),
        (0, 1_000, 0, 16),
        (500, 500, 0, 13),
        (0, 0, 1_000, 10),  # no lifetime known: the standard price of the catalog
        (0, 500, 500, 13),
        (0, 0, 0, 0),
        # Parts that cannot be parts of the written tokens tell nothing.
        (900, 900, -800, 10),
        (-100, 100, 1_000, 10),
    ],
)
def test_each_lifetime_has_its_own_write_price(price, short, long, unknown, cost):
    written = short + long + unknown
    assert price(FABLE, written, 0, short, long, unknown=unknown) == pytest.approx(cost / 1_000)


@pytest.mark.parametrize(
    ("model", "limit"), [("claude-haiku-5-5", 100_000), ("gpt-6.3-astra", 272_000)]
)
def test_a_long_prompt_has_the_long_price_from_its_limit_on(price, model, limit):
    info = get_registry().resolve(model)
    low = {band.cache_ttl_seconds: band for band in info.rate_bands if not band.min_input_tokens}
    high = {band.cache_ttl_seconds: band for band in info.rate_bands if band.min_input_tokens}
    assert low.keys() == high.keys()
    for tokens, bands in ((limit - 1, low), (limit, low), (limit + 1, high)):
        shortest, longest = bands[min(bands)], bands[max(bands)]
        for args, rate in (
            ({}, shortest.input_per_mtok),
            ({"read": tokens}, shortest.cache_read_per_mtok),
            ({"short": tokens}, shortest.cache_write_per_mtok),
            ({"long": tokens}, longest.cache_write_per_mtok),
            ({"unknown": tokens}, shortest.cache_write_per_mtok),
        ):
            assert price(model, tokens, **args) == pytest.approx(tokens * rate / 1e6, abs=1e-6)
    assert high[min(high)].input_per_mtok > low[min(low)].input_per_mtok


def test_the_one_hour_price_of_a_claude_model_without_bands_is_twice_the_input_price(price):
    models = [info for info in get_registry().all_models() if info.provider == "anthropic"]
    assert 5 < len([info for info in models if not info.rate_bands]) < len(models)
    for info in models:
        cost = price(info.model_id, 1_000, long=1_000)
        assert cost == pytest.approx(2 * info.input_per_mtok / 1_000), info.model_id


def test_a_model_without_a_cache_price_never_has_free_tokens():
    def cost(**prices):
        data = {"provider": "example", "input": 2, "output": 4, **prices}
        catalog = pricing.PricingCatalog("v", {"m": pricing.ModelPricing.from_dict("m", data)})
        tokens = (1_000_000, 1_000_000, 0, 400_000, 400_000)
        return catalog.compute_cost("m", *tokens, cache_write_1h=100_000).actual_cost

    assert cost() == pytest.approx(2)
    assert cost(cache_read=0, cache_write=0) == pytest.approx(0.4)  # a price of zero is a price


def test_an_unknown_model_keeps_the_default_prices():
    assert calculate_request_cost("no-such-model", 1_000_000) == 3.0
    assert calculate_request_cost("no-such-model", 0, 1_000_000) == 0.3
    assert calculate_request_cost("no-such-model", 0, 0, 1_000_000) == 3.75
    assert calculate_request_cost("", 1_000_000, output_tokens=1_000_000) == 18.0


def test_two_prices_for_one_lifetime_are_no_price(bands):
    hour = replace(bands[0], cache_ttl_seconds=3600)
    rates = dict(input_rate=4, output_rate=20, read_rate=0.4, write_rate=5)
    both = (hour, replace(hour, band_id="other", cache_write_per_mtok=1))
    found = _cache_pricing.request_rates(both, PricingContext(10), provider="example", **rates)
    assert found.write_1h == 5
    found = _cache_pricing.request_rates(both, PricingContext(10), provider="anthropic", **rates)
    assert found.write_1h == 8


def test_each_rate_comes_from_the_band_of_its_lifetime(bands):
    rates = dict(input_rate=4, output_rate=20, read_rate=0.4, write_rate=5)
    any_time = replace(bands[0], cache_write_per_mtok=7)  # it names no lifetime
    short = replace(bands[0], band_id="5m", cache_ttl_seconds=300, cache_write_per_mtok=6)
    found = _cache_pricing.request_rates(
        (any_time, short), PricingContext(10), provider="anthropic", **rates
    )
    assert (found.write, found.write_5m, found.write_1h) == (5, 6, 8)
    assert found.write_cost(10, 3, 2) == 5 * 5 + 3 * 6 + 2 * 8


def test_a_wrong_price_band_takes_the_bands_of_its_model_only(tmp_path, monkeypatch, caplog):
    raw = json.loads(pricing._CATALOG_PATH.read_text(encoding="utf-8"))
    raw["models"][FABLE]["pricing_bands"][1]["rates"]["cache_write"] = "16"
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    catalog = pricing.PricingCatalog.load(path)
    assert catalog.models[FABLE].rate_bands == ()
    assert len(catalog.models["claude-opus-5-5"].rate_bands) == 2
    assert FABLE in caplog.text and "cache_write" in caplog.text
    # The standard price for one hour counts, not the one for five minutes.
    cost = catalog.compute_cost(FABLE, 1_000, 1_000, 0, 200, 200, cache_write_1h=100)
    assert cost.actual_cost == pytest.approx(FIXTURE_COST)

    monkeypatch.setitem(
        __import__("tokenpak.telemetry.cost", fromlist=["x"])._BUNDLED_MODELS,
        FABLE,
        raw["models"][FABLE],
    )
    engine = CostEngine(str(tmp_path / "pricing.db"))
    assert engine.get_pricing(FABLE).rate_bands == ()
    assert engine.get_pricing("claude-opus-5-5").rate_bands
