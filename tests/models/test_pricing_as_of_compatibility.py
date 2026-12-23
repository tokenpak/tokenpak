# SPDX-License-Identifier: Apache-2.0
"""Caller-supplied quote times and pre-as_of ModelInfo overrides."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timezone

import pytest

from tokenpak import models
from tokenpak.models import ModelInfo, PricingContext, PricingQuoteUnavailable, RateBand

MODEL = "test-dated-requote-model"
BEFORE = datetime(2027, 1, 11, 23, 59, tzinfo=timezone.utc)
CUTOFF = datetime(2027, 1, 12, tzinfo=timezone.utc)
CONTEXT = PricingContext(10_000, "text", "text", "standard", "global", 300)
# Synthetic source evidence, using the same transition as test_seed_catalog_cache_bands.
EARLY = RateBand(
    band_id="early",
    input_per_mtok=3.0,
    output_per_mtok=15.0,
    cache_read_per_mtok=0.3,
    cache_write_per_mtok=3.0,
    source="official",
    source_url="https://developers.openai.com/example",
    verified_at="2026-12-21T00:00:00Z",
    expires_at="2027-01-12T00:00:00Z",
    input_modalities=("text",),
    output_modalities=("text",),
    service_tiers=("standard",),
    regions=("global",),
    cache_ttl_seconds=300,
    max_input_tokens=1_000_000,
)
LATE = replace(
    EARLY,
    band_id="late",
    cache_write_per_mtok=3.75,
    expires_at=None,
    effective_from=EARLY.expires_at,
)


def _model(cls=ModelInfo, bands=(EARLY, LATE)):
    return cls(
        model_id=MODEL,
        provider="openai",
        tier=2,
        input_per_mtok=3.0,
        output_per_mtok=15.0,
        cache_write_per_mtok=3.0,
        rate_bands=bands,
    )


@pytest.fixture
def registry(monkeypatch):
    class Registry:
        info = _model()

        def resolve(self, model):
            assert model == MODEL
            return self.info

    fixture = Registry()
    monkeypatch.setattr(models, "get_registry", lambda: fixture)
    return fixture


def _quote(registry, timestamp=BEFORE):
    return models.quote_workload(
        provider="openai",
        model=MODEL,
        registry=registry,
        **asdict(CONTEXT),
        as_of=timestamp,
        max_age_seconds=86400 * 365,
    )


def _call(helper, registry, timestamp):
    if helper is models.quote_workload:
        return _quote(registry, timestamp)
    return helper(MODEL, context=CONTEXT, as_of=timestamp)


SELECTORS = [models.quote_workload, models.get_rates, models.get_model_costs]


@pytest.mark.parametrize("helper", SELECTORS)
def test_legacy_model_override_gets_only_the_six_context_fields(registry, helper):
    calls = []

    class Legacy(ModelInfo):
        def rate_band_for(self, context):
            calls.append(context)
            return self.rate_bands[0]

    expected = _call(helper, registry, BEFORE)
    registry.info = _model(Legacy)
    assert _call(helper, registry, BEFORE) == expected
    assert calls == [CONTEXT]
    assert set(asdict(calls[0])) == {
        "input_tokens",
        "input_modality",
        "output_modality",
        "service_tier",
        "region",
        "cache_ttl_seconds",
    }


def test_legacy_override_cannot_make_an_expired_quote_current(registry):
    class Legacy(ModelInfo):
        def rate_band_for(self, context):
            return EARLY

    registry.info = _model(Legacy)
    with pytest.raises(PricingQuoteUnavailable, match="expired"):
        _quote(registry, CUTOFF)


def test_legacy_selector_does_not_gain_historical_coverage(registry):
    class Legacy(ModelInfo):
        def rate_band_for(self, context):
            return None

    registry.info = _model(Legacy)
    with pytest.raises(PricingQuoteUnavailable, match="no price band"):
        _quote(registry, BEFORE)


@pytest.mark.parametrize("helper", SELECTORS)
@pytest.mark.parametrize("style", ["keyword", "kwargs", "positional_or_keyword"])
def test_supported_overrides_receive_the_original_timestamp(registry, helper, style):
    calls = []

    def select(info, context, timestamp):
        calls.append(timestamp)
        return ModelInfo.rate_band_for(info, context, as_of=timestamp)

    class Keyword(ModelInfo):
        def rate_band_for(self, context, *, as_of):
            return select(self, context, as_of)

    class Keywords(ModelInfo):
        def rate_band_for(self, context, **kwargs):
            return select(self, context, kwargs["as_of"])

    class Either(ModelInfo):
        def rate_band_for(self, context, as_of=None):
            return select(self, context, as_of)

    cls = {"keyword": Keyword, "kwargs": Keywords, "positional_or_keyword": Either}[style]
    registry.info = _model(cls)
    for timestamp in (BEFORE, CUTOFF):
        result = _call(helper, registry, timestamp)
        assert calls[-1] is timestamp
        if helper is models.quote_workload:
            assert result.band == (EARLY if timestamp == BEFORE else LATE)
    assert len(calls) == 2


@pytest.mark.parametrize("helper", SELECTORS)
def test_internal_type_error_is_not_retried_as_a_legacy_signature(registry, helper):
    calls = []

    class Broken(ModelInfo):
        def rate_band_for(self, context, *, as_of=None):
            calls.append(as_of)
            raise TypeError("selector failed internally")

    registry.info = _model(Broken)
    with pytest.raises(TypeError, match="selector failed internally"):
        _call(helper, registry, BEFORE)
    assert calls == [BEFORE]


@pytest.mark.parametrize("helper", [models.get_rates, models.get_model_costs, models.estimate_cost])
def test_old_prompt_override(registry, helper):
    class Legacy(ModelInfo):
        def for_prompt(self, input_tokens):
            return self

    registry.info = _model(Legacy, bands=())
    if helper is models.estimate_cost:
        assert helper(MODEL, 10_000, 0) == pytest.approx(0.03)
    else:
        assert helper(MODEL, input_tokens=10_000)["input"] == 3.0


@pytest.mark.parametrize("helper", [models.get_rates, models.get_model_costs, models.estimate_cost])
def test_prompt_override_gets_the_original_time_and_cannot_be_retried(registry, helper):
    calls = []
    stamp = "2027-01-11T19:00:00-05:00"

    class Broken(ModelInfo):
        def for_prompt(self, input_tokens, *, as_of=None):
            calls.append((input_tokens, as_of))
            raise TypeError("prompt failed internally")

    registry.info = _model(Broken)
    with pytest.raises(TypeError, match="prompt failed internally"):
        if helper is models.estimate_cost:
            helper(MODEL, 10_000, 0, as_of=stamp)
        else:
            helper(MODEL, input_tokens=10_000, as_of=stamp)
    assert calls == [(10_000, stamp)]


@pytest.mark.parametrize("helper", [models.get_rates, models.get_model_costs, models.estimate_cost])
def test_invalid_unicode_separator_in_timestamp_is_not_a_valid_clock(registry, helper):
    stamp = "2027-01-12\ud80000:00:00Z"
    with pytest.raises(ValueError, match="as_of"):
        if helper is models.estimate_cost:
            _estimate(stamp)
        else:
            helper(MODEL, context=CONTEXT, as_of=stamp)


def _estimate(timestamp):
    return models.estimate_cost(MODEL, 10_000, 0, cache_creation_tokens=10_000, as_of=timestamp)


@pytest.mark.parametrize(
    "bad",
    [
        "bogus",
        "",
        " ",
        "2027-01-12",
        "2027-01-12T00:00:00",
        "2027-02-30T00:00:00Z",
        "2027-01-12T00:00:00Z ",
        "\ud800",
        date(2027, 1, 12),
        [],
        {},
        True,
        False,
        -1,
        0,
        0.5,
        10**400,
        float("nan"),
        float("inf"),
        object(),
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
    ],
)
@pytest.mark.parametrize("case", ["rates", "costs", "estimate", "multiple", "scalar", "no_model"])
def test_explicit_invalid_timestamp_never_selects_a_fallback(registry, bad, case):
    with pytest.raises(ValueError, match="as_of|pricing timestamp"):
        if case == "rates":
            models.get_rates(MODEL, context=CONTEXT, as_of=bad)
        elif case == "costs":
            models.get_model_costs(MODEL, context=CONTEXT, as_of=bad)
        elif case == "estimate":
            _estimate(bad)
        elif case == "multiple":
            models.estimate_cost(MODEL, 1, 1, cache_write_multiple=1.0, as_of=bad)
        elif case == "scalar":
            registry.info = _model(bands=())
            models.get_model_costs(MODEL, as_of=bad)
        else:
            models.get_rates(None, as_of=bad)


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (BEFORE, 0.03),
        (CUTOFF, 0.0375),
        (BEFORE.replace(tzinfo=None), 0.03),
        (CUTOFF.replace(tzinfo=None), 0.0375),
        ("2027-01-11T23:59:59Z", 0.03),
        ("2027-01-12T00:00:00Z", 0.0375),
        ("2027-01-12T00:59:59+01:00", 0.03),
        ("2027-01-11T19:00:00-05:00", 0.0375),
    ],
)
def test_valid_times_keep_the_existing_cache_write_boundary(registry, stamp, expected):
    assert models.get_rates(MODEL, context=CONTEXT, as_of=stamp)["input"] == 3.0
    assert models.get_model_costs(MODEL, context=CONTEXT, as_of=stamp)["input"] == 3.0
    assert _estimate(stamp) == pytest.approx(expected)


def test_missing_time_and_explicit_none_preserve_scalar_defaults(registry):
    registry.info = _model(bands=())
    for helper in (models.get_rates, models.get_model_costs):
        assert helper(MODEL) == helper(MODEL, as_of=None)
    assert models.estimate_cost(MODEL, 10_000, 0) == _estimate(None) == pytest.approx(0.03)
    assert models.estimate_cost("", 10_000, 0, as_of=None) == pytest.approx(0.03)
