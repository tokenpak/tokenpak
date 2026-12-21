# SPDX-License-Identifier: Apache-2.0
"""Pricing coverage for prove runs and their callers."""

import json
import sys
from dataclasses import replace
from functools import partial

import pytest

from tokenpak import _cli_core, _paths
from tokenpak.cli.commands import test as interactive_test
from tokenpak.models import ModelRegistry, _registry
from tokenpak.prove import adapter, arm, scenario

OPUS = "claude-opus-4-6"
BUILTIN_MODELS = [
    (provider, model)
    for provider, config in adapter._BUILTIN_PROVIDERS.items()
    for model in config["models"]
]


@pytest.fixture(autouse=True)
def isolated_providers(monkeypatch, tmp_path):
    path = tmp_path / "providers.yaml"
    monkeypatch.setattr(adapter, "_USER_CONFIG_PATH", path)
    monkeypatch.setattr(adapter, "_user_providers", None)
    return path


@pytest.fixture
def catalog(monkeypatch):
    registry = ModelRegistry()
    monkeypatch.setattr(_registry, "_instance", registry)
    return registry


@pytest.fixture
def opus_cost(catalog):
    info = catalog.resolve(OPUS)
    assert info.source == "seed"
    return info.input_per_mtok + info.output_per_mtok


@pytest.fixture
def local_run(monkeypatch, tmp_path):
    def execute(*args):
        return adapter.TurnResult(
            input_tokens=1_000_000, output_tokens=1_000_000, response_text="hello"
        )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setitem(adapter._PLATFORM_DISPATCH, "api", execute)
    monkeypatch.setattr(_paths, "write_home", lambda: tmp_path)
    # Keep transcript writes independent of the Windows ANSI code page.
    monkeypatch.setattr(adapter, "open", partial(open, encoding="utf-8"), raising=False)
    return adapter.ArmConfig(name="Direct", platform="api", provider="anthropic", model=OPUS)


@pytest.mark.parametrize(("provider", "model"), BUILTIN_MODELS)
def test_builtin_rates(provider, model, catalog):
    info = catalog.resolve(model)
    fallback = adapter._BUILTIN_PROVIDERS[provider]["models"][model]
    expected = fallback
    if info.source == "seed" and (model == info.model_id or model in info.aliases):
        expected = {
            "input": info.input_per_mtok,
            "output": info.output_per_mtok,
            "cached": (
                fallback["cached"] if info.cache_read_per_mtok is None else info.cache_read_per_mtok
            ),
        }
    assert adapter._get_model_rates(provider, model) == expected


@pytest.mark.parametrize(("cache_read", "expected_cache"), [(None, 0.01875), (0.0, 0.0)])
def test_seed_alias_uses_catalog_rates(catalog, cache_read, expected_cache):
    model = "gemini-2.0-flash"
    info = catalog.resolve(model)
    assert info.source == "seed" and model in info.aliases
    catalog.register(
        replace(info, input_per_mtok=0.4, output_per_mtok=0.8, cache_read_per_mtok=cache_read)
    )
    assert adapter._get_model_rates("google", model) == {
        "input": 0.4,
        "output": 0.8,
        "cached": expected_cache,
    }


@pytest.mark.parametrize(
    ("provider", "model", "row"),
    [
        ("google", "gemini-2.5-flash-lite", "gemini-2.5-flash-lite"),
        ("google", "gemini-2.5-flash-lite-preview-09-2025", "gemini-2.5-flash-lite"),
        ("google", "gemini-2.5-flash-preview-05-20", "gemini-2.5-flash"),
        ("google", "gemini-2.0-flash-001", "gemini-2.0-flash"),
        ("openai", "gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("openai", "o3-mini-2025-01-31", "o3-mini"),
        ("openai", "gpt-5.5", "gpt-5.5"),
    ],
)
def test_a_model_has_the_price_of_the_closest_name(catalog, provider, model, row):
    info = catalog.resolve(row)
    assert info.source == "seed" and row in (info.model_id, *info.aliases)
    rates = adapter._get_model_rates(provider, model)
    assert (rates["input"], rates["output"]) == (info.input_per_mtok, info.output_per_mtok)


def test_a_closer_name_in_the_list_wins_over_the_catalog(catalog, monkeypatch):
    listed = {"input": 9.0, "output": 90.0, "cached": 0.9}
    models = adapter._BUILTIN_PROVIDERS["anthropic"]["models"]
    monkeypatch.setitem(models, f"{OPUS}-turbo", listed)
    assert catalog.resolve(f"{OPUS}-turbo-1").model_id == OPUS
    assert adapter._get_model_rates("anthropic", f"{OPUS}-turbo-1") == listed


def test_a_model_without_a_row_has_the_price_of_the_list(catalog):
    info = catalog.resolve("grok-3-mini-fast")
    assert info.source != "seed"
    listed = adapter._BUILTIN_PROVIDERS["xai"]["models"]["grok-3-mini"]
    assert adapter._get_model_rates("xai", "grok-3-mini-fast") == listed
    assert adapter._get_model_rates("anthropic", "gpt-5.5") == adapter._get_model_rates("a", "b")


def test_the_prompt_size_selects_the_price_of_a_listed_model(catalog):
    model = "gemini-2.5-pro"
    info = catalog.resolve(model)
    catalog.register(replace(info, rate_bands=catalog.resolve("gemini-3.1-pro-preview").rate_bands))
    assert adapter._get_model_rates("google", model, 200_001)["input"] == 4
    assert adapter._get_model_rates("google", model, 200_000)["input"] == 1.5


def test_yaml_override_wins_for_exact_and_prefixed_ids(isolated_providers, catalog):
    isolated_providers.write_text(
        "providers:\n  anthropic:\n    models:\n"
        "      claude-opus-4-6: {input: 7, output: 31, cached: 2}\n",
        encoding="utf-8",
    )
    for model in (OPUS, f"{OPUS}-20260101"):
        assert adapter._get_model_rates("anthropic", model) == {
            "input": 7,
            "output": 31,
            "cached": 2,
        }
    other = catalog.resolve("claude-opus-4-5")
    assert adapter._get_model_rates("anthropic", other.model_id)["input"] == other.input_per_mtok


def test_estimate_cost_uses_opus_catalog_rate(opus_cost):
    assert adapter.estimate_cost("anthropic", OPUS, 1_000_000, 1_000_000) == pytest.approx(
        opus_cost
    )


def test_prove_cli_reports_catalog_cost(monkeypatch, tmp_path, local_run, opus_cost):
    scenario_path = tmp_path / "pricing.md"
    scenario_path.write_text(
        "---\nname: Pricing\nmatrix:\n"
        f"  - {{name: Direct, platform: api, provider: anthropic, model: {OPUS}}}\n"
        "---\n## Turn 1: Usage\nCount the tokens.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(scenario, "_USER_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "prove", "run", "pricing", "--no-live"])
    _cli_core.main()
    (result_path,) = (tmp_path / "prove" / "results").glob("*.json")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["arms"][0]["total_cost_usd"] == pytest.approx(opus_cost)


def test_interactive_runner_reports_catalog_cost(monkeypatch, tmp_path, local_run, opus_cost):
    monkeypatch.setattr(interactive_test, "_map_platform_to_adapter", lambda *args: [local_run])
    monkeypatch.setitem(
        interactive_test._SCENARIOS,
        "pricing",
        {"name": "Pricing", "turns": [("Usage", "Count.")], "system": ""},
    )
    interactive_test.run_test("api", "anthropic", OPUS, "pricing")
    (result_path,) = (tmp_path / "test" / "results").glob("*.json")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["arms"][0]["total_cost_usd"] == pytest.approx(opus_cost)


def test_legacy_arm_reports_catalog_cost(local_run, opus_cost):
    proof = scenario.Scenario(
        name="Pricing", model=OPUS, turns=[scenario.Turn(1, "Usage", "Count.")]
    )
    assert arm.run_arm(proof).total_cost_usd == pytest.approx(opus_cost)
