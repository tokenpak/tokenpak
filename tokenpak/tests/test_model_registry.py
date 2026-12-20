# SPDX-License-Identifier: Apache-2.0
"""Tests for the dynamic model registry (tokenpak.models)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

from tokenpak.models import (
    ModelRegistry,
    PricingContext,
    _registry,
    detect_provider,
    get_all_tiers,
    get_cheaper_alternative,
    get_default_routes,
    get_model_costs,
    get_pricing,
    get_rates,
    get_shadow_target,
    get_tier,
    known_models,
    translate_model,
)
from tokenpak.telemetry.pricing import PricingCatalog


@pytest.fixture
def cheaper_catalog(tmp_path, monkeypatch):
    def load(rows, missing=None):
        path = tmp_path / "catalog.json"
        models = {"gpt-source-1": {"provider": "openai", "tier": 3, "input": 10, "output": 20}}
        for model, overrides in rows.items():
            models[model] = {"provider": "openai", "tier": 2, "input": 8, "output": 16}
            models[model].update(overrides)
        if missing:
            model, fields = missing
            for field in fields:
                del models[model][field]
        path.write_text(json.dumps({"models": models}), encoding="utf-8")
        monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", path)
        return ModelRegistry(), path

    return load


@pytest.mark.parametrize("reload", [False, True], ids=["lazy-load", "reload"])
@pytest.mark.parametrize(
    "bad_value",
    ["unsupported", "20270101", "", [], {}, True, -1, 1.5, float("nan"), float("inf")],
)
def test_catalog_warns_about_rejected_optional_metadata(cheaper_catalog, caplog, reload, bad_value):
    registry, path = cheaper_catalog(
        {
            "gpt-bad-status-1": {"price_status": bad_value, "input": 1},
            "gpt-bad-retirement-1": {"retired_on": bad_value, "input": 2},
            "gpt-estimate-1": {"price_status": "estimate", "input": 3},
            "gpt-null-metadata-1": {"price_status": None, "retired_on": None, "tier": 3},
            "gpt-eligible-1": {"price_status": "historical", "retired_on": "9999-12-31"},
        }
    )
    if reload:
        registry.resolve("gpt-source-1")
        caplog.clear()
        registry.reload(path)
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-eligible-1", 0.2)
    assert registry.resolve("gpt-bad-status-1").input_per_mtok == 1
    assert registry.resolve("gpt-bad-retirement-1").input_per_mtok == 2
    assert registry.resolve("gpt-null-metadata-1").price_status == "official"
    assert registry.resolve("gpt-source-1").retired_on is None
    catalog = PricingCatalog.load(path)
    assert catalog.get_model("gpt-bad-status-1").input_per_token == 1 / 1_000_000
    assert catalog.get_model("gpt-bad-retirement-1").input_per_token == 2 / 1_000_000
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.WARNING, "Model gpt-bad-status-1: unsupported price_status"),
        (logging.WARNING, "Model gpt-bad-retirement-1: invalid retired_on"),
    ]


def test_invalid_candidate_price_status_preserves_catalog_rates(cheaper_catalog):
    invalid_statuses = [
        "estimate",
        "Official",
        "HISTORICAL",
        "Estimate",
        "estimated",
        "historic",
        "official_estimate",
        " official",
        "historical ",
        "",
        True,
        False,
        0,
        1,
        1.5,
        [],
        ["official"],
        {},
    ]
    rows = {
        f"gpt-invalid-status-{i}": {"price_status": status, "input": i + 1, "output": i + 2}
        for i, status in enumerate(invalid_statuses)
    }
    registry, _ = cheaper_catalog(rows)
    for model, row in rows.items():
        info = registry.resolve(model)
        assert info.model_id == model
        assert (info.input_per_mtok, info.output_per_mtok) == (row["input"], row["output"])


@pytest.mark.parametrize(
    "ineligible",
    [
        {"retired_on": "2000-01-01", "price_status": "historical"},
        {"price_status": "estimate"},
        {"input": 12},
        {"input": 10},
        {"output": 22},
        {"output": 20},
    ],
    ids=["retired", "estimated", "higher-input", "equal-input", "higher-output", "equal-output"],
)
def test_cheaper_alternative_filters_catalog_candidates(cheaper_catalog, ineligible):
    registry, _ = cheaper_catalog(
        {
            "gpt-rejected-1": ineligible,
            "gpt-eligible-1": {"input": 3.5, "output": 7, "tier": 1},
        }
    )
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-eligible-1", 0.65)


def test_cheaper_alternative_no_eligible_model(cheaper_catalog):
    registry, _ = cheaper_catalog({"gpt-rejected-1": {"price_status": "estimate"}})
    assert registry.get_cheaper_alternative("gpt-source-1") is None


@pytest.mark.parametrize("rate", [None, float("nan"), float("inf"), -1, True])
@pytest.mark.parametrize("field", ["input", "output"])
def test_cheaper_alternative_filters_invalid_catalog_candidates(cheaper_catalog, field, rate):
    registry, _ = cheaper_catalog({"gpt-rejected-1": {field: rate}})
    assert registry.get_cheaper_alternative("gpt-source-1") is None


@pytest.mark.parametrize("fields", [("input",), ("output",), ("input", "output")])
@pytest.mark.parametrize("model", ["gpt-source-1", "gpt-candidate-1"])
def test_missing_catalog_rates_are_ineligible(cheaper_catalog, model, fields):
    registry, _ = cheaper_catalog(
        {"gpt-candidate-1": {"input": 2, "output": 10}}, missing=(model, fields)
    )
    # Other pricing readers keep seeing the legacy defaults for missing rates.
    info = registry.resolve(model)
    if "input" in fields:
        assert info.input_per_mtok == 3.0
    if "output" in fields:
        assert info.output_per_mtok == 15.0
    assert registry.get_cheaper_alternative("gpt-source-1") is None


@pytest.mark.parametrize("rate", [None, "8", "invalid", True, float("nan"), float("inf")])
@pytest.mark.parametrize("field", ["input", "output"])
@pytest.mark.parametrize("model", ["gpt-source-1", "gpt-candidate-1"])
def test_malformed_explicit_rates_are_ineligible(cheaper_catalog, model, field, rate):
    source = {field: rate} if model == "gpt-source-1" else {}
    candidate = {"input": 2, "output": 10}
    if model == "gpt-candidate-1":
        candidate[field] = rate
    registry, _ = cheaper_catalog(
        {"gpt-source-1": {"tier": 3, **source}, "gpt-candidate-1": candidate}
    )
    assert registry.get_cheaper_alternative("gpt-source-1") is None


def test_inferred_source_has_no_explicit_catalog_rates(cheaper_catalog):
    registry, _ = cheaper_catalog(
        {"claude-budget-1": {"provider": "anthropic", "tier": 1, "input": 1, "output": 2}}
    )
    assert registry.resolve("claude-sonnet-unlisted").source == "inferred"
    assert registry.get_cheaper_alternative("claude-sonnet-unlisted") is None


@pytest.mark.parametrize(
    ("source_rates", "candidate_rates"),
    [
        ({"input": 10**310}, {"input": 0.5}),
        ({"input": 10**310}, {"input": 0.0}),
        ({"input": 10**311}, {"input": 10**310}),
        ({"output": 10**311}, {"output": 10**310}),
    ],
    ids=[
        "fractional-input",
        "zero-input",
        "oversized-candidate-input",
        "oversized-candidate-output",
    ],
)
def test_oversized_rates_are_ineligible(cheaper_catalog, source_rates, candidate_rates):
    registry, _ = cheaper_catalog(
        {
            "gpt-source-1": {"tier": 3, **source_rates},
            "gpt-pricier-output-1": {
                "input": 10**309,
                "output": source_rates.get("output", 16) + 1,
            },
            "gpt-candidate-1": {"input": 2, "output": 6, **candidate_rates},
            "gpt-normal-source-1": {"tier": 3, "input": 10, "output": 10},
            "gpt-normal-candidate-1": {"tier": 1, "input": 3, "output": 7},
        }
    )
    assert registry.get_cheaper_alternative("gpt-source-1") is None
    assert registry.resolve("gpt-source-1").input_per_mtok == source_rates.get("input", 8)
    assert registry.resolve("gpt-candidate-1").output_per_mtok == candidate_rates.get("output", 6)
    assert registry.get_cheaper_alternative("gpt-normal-source-1") is not None


def test_zero_rate_candidate_qualifies(cheaper_catalog):
    registry, _ = cheaper_catalog({"gpt-free-1": {"input": 0.0, "output": 0.0}})
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-free-1", 1.0)


@pytest.mark.parametrize("value", ["", " ", "invalid", "2027-02-29", 20270101, 1.5, True, [], {}])
def test_malformed_retirement_does_not_hide_eligible_catalog_rows(cheaper_catalog, value):
    registry, path = cheaper_catalog(
        {
            "gpt-malformed-1": {"retired_on": value},
            "gpt-eligible-1": {"input": 7, "retired_on": None},
        }
    )
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-eligible-1", 0.3)
    assert registry.resolve("gpt-malformed-1").input_per_mtok == 8
    assert PricingCatalog.load(path).get_model("gpt-malformed-1").input_per_token == 8 / 1_000_000


def test_cheaper_alternative_preserves_eligible_tier_and_price_ranking(cheaper_catalog):
    registry, _ = cheaper_catalog(
        {
            "gpt-lower-price-1": {"input": 6},
            "gpt-higher-price-1": {"input": 7, "price_status": "historical"},
            "gpt-lower-tier-1": {"input": 9, "tier": 1},
        }
    )
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-higher-price-1", 0.3)


def test_cheaper_alternative_retirement_at_utc_midnight(cheaper_catalog, monkeypatch):
    instant = datetime(2026, 12, 3, 23, 59, 59, tzinfo=timezone.utc)
    local_zone = timezone(timedelta(hours=-8))

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return instant.astimezone(local_zone).replace(tzinfo=None)
            return instant.astimezone(tz)

    class FrozenLocalDate(date):
        @classmethod
        def today(cls):
            return instant.astimezone(local_zone).date()

    monkeypatch.setattr(_registry, "datetime", FrozenDateTime, raising=False)
    monkeypatch.setattr(_registry, "date", FrozenLocalDate, raising=False)
    registry, _ = cheaper_catalog(
        {
            "gpt-retires-first-1": {"retired_on": "2026-12-04"},
            "gpt-retires-next-1": {"retired_on": "2026-12-05", "input": 7},
        }
    )
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-retires-first-1", 0.2)
    instant += timedelta(seconds=1)
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-retires-next-1", 0.3)


def test_catalog_pricing_readers_preserve_rates_and_aliases(cheaper_catalog):
    registry, path = cheaper_catalog(
        {
            "gpt-first-1": {
                "aliases": ["gpt-alias"],
                "retired_on": "2000-01-01",
                "price_status": "historical",
            },
            "gpt-second-1": {
                "aliases": ["gpt-alias"],
                "input": 7,
                "retired_on": None,
                "price_status": None,
            },
            "gpt-estimated-1": {"price_status": "estimate"},
        }
    )
    catalog = PricingCatalog.load(path)
    for model in ("gpt-alias", "gpt-first-1", "gpt-estimated-1", "gpt-source-1"):
        info = registry.resolve(model)
        rates = catalog.get_model(model)
        assert rates.model == info.model_id
        assert rates.input_per_token * 1_000_000 == pytest.approx(info.input_per_mtok)
        assert rates.output_per_token * 1_000_000 == pytest.approx(info.output_per_mtok)
    retired = registry.resolve("gpt-first-1")
    assert retired.retired_on == date(2000, 1, 1)
    assert retired.price_status == "historical"
    assert registry.resolve("gpt-estimated-1").price_status == "estimate"
    for model in ("gpt-alias", "gpt-source-1"):
        assert registry.resolve(model).retired_on is None
        assert registry.resolve(model).price_status == "official"


def test_real_catalog_cheaper_alternatives_reduce_both_rates():
    registry = ModelRegistry()
    violations = []
    for model in registry.all_models():
        result = registry.get_cheaper_alternative(model.model_id)
        if result is None:
            continue
        alternative_id, savings = result
        alternative = registry.resolve(alternative_id)
        if not (
            savings >= 0
            and alternative.input_per_mtok < model.input_per_mtok
            and alternative.output_per_mtok < model.output_per_mtok
        ):
            violations.append((model.model_id, alternative_id, savings))
    assert violations == []


# ---------------------------------------------------------------------------
# Known models: exact match from seed catalog
# ---------------------------------------------------------------------------


class TestKnownModels:
    def test_opus_4_6_rates(self):
        rates = get_rates("claude-opus-4-6")
        assert rates["input"] == 5.0
        assert rates["output"] == 25.0
        assert rates["cached"] == 0.5

    def test_sonnet_4_6_rates(self):
        rates = get_rates("claude-sonnet-4-6")
        assert rates["input"] == 3.0
        assert rates["output"] == 15.0
        assert rates["cached"] == 0.3

    def test_haiku_4_5_rates(self):
        rates = get_rates("claude-haiku-4-5")
        assert rates["input"] == 1.0
        assert rates["output"] == 5.0
        assert rates["cached"] == 0.10

    def test_gpt_4o_rates(self):
        rates = get_rates("gpt-4o")
        assert rates["input"] == 2.5
        assert rates["output"] == 10.0

    def test_default_no_model(self):
        rates = get_rates()
        assert rates["input"] == 3.0
        assert rates["output"] == 15.0

    def test_tier_opus_4_6(self):
        assert get_tier("claude-opus-4-6") == 4

    def test_tier_sonnet(self):
        assert get_tier("claude-sonnet-4-6") == 2

    def test_tier_haiku(self):
        assert get_tier("claude-haiku-4-5") == 1


# ---------------------------------------------------------------------------
# Unknown models: family-based inference (THE KEY TEST)
# ---------------------------------------------------------------------------


class TestUnknownModels:
    """These tests verify that completely new models resolve correctly
    through family-pattern matching — the core capability that makes
    the system dynamic.
    """

    def test_opus_4_7_rates(self):
        """A current Opus release should use its verified catalog pricing."""
        rates = get_rates("claude-opus-4-7")
        assert rates["input"] == 5.0
        assert rates["output"] == 25.0
        assert rates["cached"] == 0.5

    def test_opus_4_7_tier(self):
        assert get_tier("claude-opus-4-7") == 4

    def test_opus_4_7_bedrock(self):
        result = translate_model("claude-opus-4-7", "bedrock")
        assert result == "anthropic.claude-opus-4-7-v1:0"

    def test_opus_4_7_vertex(self):
        result = translate_model("claude-opus-4-7", "vertex")
        assert result == "claude-opus-4-7@latest"

    def test_sonnet_5_0_rates(self):
        """A Sonnet 5 dot-release prefix-matches the explicit sonnet-5 seed row
        (specific pricing wins over generic Sonnet-family pricing)."""
        rates = get_rates("claude-sonnet-5-0")
        assert rates["input"] == 2.0
        assert rates["output"] == 10.0

    def test_sonnet_5_0_tier(self):
        assert get_tier("claude-sonnet-5-0") == 2

    def test_haiku_5_0_rates(self):
        rates = get_rates("claude-haiku-5-0")
        assert rates["input"] == 0.8
        assert rates["output"] == 4.0
        assert rates["cached"] == 0.08

    def test_haiku_5_0_tier(self):
        assert get_tier("claude-haiku-5-0") == 1

    def test_gpt_5_tier(self):
        """A new gpt-5 model should resolve to frontier tier."""
        assert get_tier("gpt-5-turbo") == 4

    def test_completely_unknown_model(self):
        """A model from an unknown family defaults to sonnet-class pricing."""
        rates = get_rates("some-random-model-v2")
        assert rates["input"] == 3.0
        assert rates["output"] == 15.0

    def test_completely_unknown_tier(self):
        assert get_tier("some-random-model-v2") == 2


# ---------------------------------------------------------------------------
# Resolution chain
# ---------------------------------------------------------------------------


class TestResolution:
    def test_alias_resolution(self):
        """Aliases (like 'claude-3-5-sonnet-latest') resolve to the canonical model."""
        info = get_pricing("claude-3-5-sonnet-latest")
        assert info is not None
        assert info.provider == "anthropic"
        assert info.tier == 2

    def test_date_suffix_stripping(self):
        """Model IDs with date suffixes resolve to the base model."""
        rates = get_rates("claude-opus-4-6-20260515")
        assert rates["input"] == 5.0

    def test_prefix_match(self):
        """Models sharing a prefix with a known model resolve via prefix matching."""
        info = get_pricing("claude-opus-4-6-extended")
        assert info is not None
        assert info.input_per_mtok == 5.0

    def test_empty_string(self):
        assert get_pricing("") is None
        assert get_pricing(None) is None

    def test_none_model_rates(self):
        rates = get_rates(None)
        assert rates["input"] == 3.0


class TestContextAwareRateBands:
    @staticmethod
    def _registry(tmp_path):
        catalog = {
            "models": {
                "tiered-model": {
                    "provider": "example",
                    "tier": 2,
                    "input": 1.0,
                    "output": 4.0,
                    "pricing_bands": [
                        {
                            "id": "long-context",
                            "selectors": {"min_input_tokens": 200_000},
                            "rates": {
                                "input": 2.0,
                                "output": 6.0,
                                "cache_read": 0.5,
                            },
                            "provenance": {
                                "source": "official",
                                "source_url": "https://example.com/pricing",
                            },
                        },
                        {
                            "id": "very-long-context",
                            "selectors": {"min_input_tokens": 400_000},
                            "rates": {"input": 2.5, "output": 7.0},
                            "provenance": {
                                "source": "official",
                                "source_url": "https://example.com/pricing",
                            },
                        },
                        {
                            "id": "batch",
                            "selectors": {"service_tiers": ["batch"]},
                            "rates": {"input": 0.5, "output": 2.0},
                            "provenance": {
                                "source": "official",
                                "source_url": "https://example.com/pricing",
                            },
                        },
                        {
                            "id": "audio-input",
                            "selectors": {"input_modalities": ["audio"]},
                            "rates": {"input": 3.0, "output": 4.0},
                            "provenance": {
                                "source": "official",
                                "source_url": "https://example.com/pricing",
                            },
                        },
                    ],
                }
            }
        }
        path = tmp_path / "catalog.json"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        registry = ModelRegistry()
        registry.reload(path)
        return registry

    def test_scalar_callers_keep_base_rate(self, tmp_path, monkeypatch):
        registry = self._registry(tmp_path)
        monkeypatch.setattr("tokenpak.models.get_registry", lambda: registry)

        assert get_rates("tiered-model") == {"input": 1.0, "output": 4.0, "cached": 0.1}
        assert get_model_costs("tiered-model") == {"input": 1.0, "output": 4.0}

    def test_context_selects_threshold_modality_and_service_rates(self, tmp_path, monkeypatch):
        registry = self._registry(tmp_path)
        monkeypatch.setattr("tokenpak.models.get_registry", lambda: registry)

        long_rates = get_rates("tiered-model", context=PricingContext(input_tokens=200_000))
        batch_rates = get_rates(
            "tiered-model", context=PricingContext(input_tokens=10_000, service_tier="batch")
        )
        audio_rates = get_rates(
            "tiered-model", context=PricingContext(input_tokens=10_000, input_modality="audio")
        )
        very_long_rates = get_rates("tiered-model", context=PricingContext(input_tokens=400_000))

        assert long_rates == {"input": 2.0, "output": 6.0, "cached": 0.5}
        assert batch_rates == {"input": 0.5, "output": 2.0, "cached": 0.5}
        assert audio_rates == {"input": 3.0, "output": 4.0, "cached": 3.0}
        assert very_long_rates == {"input": 2.5, "output": 7.0, "cached": 2.5}

    def test_overlapping_equal_specificity_is_rejected(self, tmp_path):
        registry = self._registry(tmp_path)
        info = registry.resolve("tiered-model")

        with pytest.raises(ValueError, match="ambiguous pricing rate bands"):
            info.rate_band_for(PricingContext(input_tokens=200_000, service_tier="batch"))

    def test_band_requires_complete_provenance(self, tmp_path, caplog):
        catalog = {
            "models": {
                "invalid-model": {
                    "pricing_bands": [
                        {
                            "id": "missing-source-url",
                            "rates": {"input": 1.0, "output": 2.0},
                            "provenance": {"source": "official"},
                        }
                    ]
                }
            }
        }
        path = tmp_path / "catalog.json"
        path.write_text(json.dumps(catalog), encoding="utf-8")

        registry = ModelRegistry()
        registry.reload(path)
        assert registry.resolve("invalid-model").model_id == "invalid-model"
        assert registry.resolve("invalid-model").rate_bands == ()
        assert "invalid-model" in caplog.text and "source_url" in caplog.text


# ---------------------------------------------------------------------------
# Provider detection
# ---------------------------------------------------------------------------


class TestProviderDetection:
    def test_anthropic(self):
        assert detect_provider("claude-opus-4-7") == "anthropic"

    def test_openai(self):
        assert detect_provider("gpt-4o") == "openai"

    def test_google(self):
        assert detect_provider("gemini-2-flash") == "google"

    def test_ollama(self):
        assert detect_provider("llama-3-70b") == "ollama"

    def test_unknown(self):
        assert detect_provider("some-random-model") == "unknown"


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------


class TestTranslation:
    def test_known_bedrock(self):
        result = translate_model("claude-sonnet-4-6", "bedrock")
        assert result == "anthropic.claude-sonnet-4-6-20260101-v1:0"

    def test_known_vertex(self):
        result = translate_model("claude-sonnet-4-6", "vertex")
        assert result == "claude-sonnet-4-6@20260101"

    def test_unknown_model_bedrock(self):
        """Family template generates a bedrock translation for unknown models
        (a genuinely unseeded id — claude-sonnet-5-0 now prefix-matches the
        explicit sonnet-5 seed row instead, see TestKnownModels.test_sonnet_5_0_rates)."""
        result = translate_model("claude-sonnet-6-0", "bedrock")
        assert result == "anthropic.claude-sonnet-6-0-v1:0"

    def test_no_translation(self):
        """Pass-through when no translation exists."""
        result = translate_model("gpt-4o", "bedrock")
        assert result == "gpt-4o"  # no bedrock translation for OpenAI models


# ---------------------------------------------------------------------------
# Shadow targets
# ---------------------------------------------------------------------------


class TestShadowTargets:
    def test_haiku(self):
        url, model = get_shadow_target("haiku")
        assert url == "https://api.anthropic.com/v1/messages"
        assert model == "claude-haiku-4-5"

    def test_sonnet(self):
        url, model = get_shadow_target("anthropic-sonnet")
        assert url == "https://api.anthropic.com/v1/messages"
        assert model == "claude-sonnet-4-6"

    def test_unknown(self):
        url, model = get_shadow_target("gemini-flash")
        assert url == ""
        assert model == ""


# ---------------------------------------------------------------------------
# Cheaper alternatives
# ---------------------------------------------------------------------------


class TestCheaperAlternative:
    def test_opus_has_cheaper(self):
        result = get_cheaper_alternative("claude-opus-4-5")
        assert result is not None
        model, savings = result
        assert savings > 0

    def test_haiku_no_cheaper(self):
        assert get_cheaper_alternative("claude-haiku-4-5") is None

    def test_unknown_opus_has_cheaper(self):
        """Even an unknown opus model should find a cheaper alternative."""
        result = get_cheaper_alternative("claude-opus-4-7")
        assert result is not None


# ---------------------------------------------------------------------------
# Registry introspection
# ---------------------------------------------------------------------------


class TestIntrospection:
    def test_known_models_not_empty(self):
        models = known_models()
        assert len(models) > 20

    def test_default_routes(self):
        routes = get_default_routes()
        assert routes["claude-opus-4-6"] == "anthropic"
        assert routes["gpt-4o"] == "openai"

    def test_all_tiers(self):
        tiers = get_all_tiers()
        assert tiers["claude-opus-4-6"] == 4
        # Provider-prefixed version
        assert tiers["anthropic/claude-opus-4-6"] == 4

    def test_model_costs(self):
        costs = get_model_costs("claude-sonnet-4-6")
        assert costs == {"input": 3.0, "output": 15.0}


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


class TestThreadSafety:
    def test_concurrent_resolve(self):
        """Registry is safe under concurrent reads."""
        results = []
        errors = []

        def resolve_model(model_id):
            try:
                info = get_pricing(model_id)
                results.append(info)
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=resolve_model, args=(f"claude-opus-{i}",)) for i in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert len(results) == 10


# ---------------------------------------------------------------------------
# Regression: verify existing model data matches old hardcoded values
# ---------------------------------------------------------------------------


class TestRegressionValues:
    """Ensure the registry returns the expected current catalog values."""

    def test_opus_4_6_matches_current_catalog(self):
        costs = get_model_costs("claude-opus-4-6")
        assert costs["input"] == 5.0
        assert costs["output"] == 25.0

    def test_sonnet_4_6_matches_old_proxy(self):
        costs = get_model_costs("claude-sonnet-4-6")
        assert costs["input"] == 3.0
        assert costs["output"] == 15.0

    def test_haiku_4_5_matches_old_companion(self):
        rates = get_rates("claude-haiku-4-5")
        assert rates["input"] == 1.0
        assert rates["output"] == 5.0
        assert rates["cached"] == 0.10

    def test_gpt_4o_matches_old_catalog(self):
        costs = get_model_costs("gpt-4o")
        assert costs["input"] == 2.5
        assert costs["output"] == 10.0

    def test_o3_matches_current_catalog(self):
        costs = get_model_costs("o3")
        assert costs["input"] == 2.0
        assert costs["output"] == 8.0
