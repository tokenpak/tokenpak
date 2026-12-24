# SPDX-License-Identifier: Apache-2.0
"""Caller-supplied quote times and pre-as_of ModelInfo overrides."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone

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


@pytest.mark.parametrize(
    "bad_offset",
    [
        "2027-01-12T00:30:00+00:60",
        "2027-01-12T00:30:00-00:60",
        "2027-01-12T00:30:00+00:99",
        "2027-01-12T00:30:00+0060",
        "2027-01-12T00:30:00+00:00:60",
        "2027-01-12T00:30:00+00:00:99",
        "2027-01-12T00:30:00+000060",
        "2027-01-12T00:30:00+00:00:60.5",
        "2027-01-12T00:30:00+00:60:00",
        "2027-01-12T00:00:00+24:00",
        "2027-01-12T00:00:00-24:00",
        "2027-01-12T00:00:00+25:00",
        "2027-01-12T00:30:00+01:0000",
        "2027-01-12T00:30:00+0100:00",
        "2027-01-12T00:30.5Z",
        "2027-01-12T00:00:00ZZ",
        "2027-01-12T24:00:00Z",
        "2027-01-12T24:00Z",
        "2027-01-12\ud80000:00:00Z",
    ],
)
@pytest.mark.parametrize("case", ["parse", "rates", "costs", "estimate", "scalar", "no_model"])
def test_out_of_range_timezone_offsets_are_rejected_everywhere(registry, bad_offset, case):
    """Out-of-range offset minutes/seconds (e.g. +00:60, +00:99) must not normalize."""
    from tokenpak.models._pricing import parse_pricing_timestamp

    with pytest.raises(ValueError, match="as_of|pricing timestamp"):
        if case == "parse":
            parse_pricing_timestamp(bad_offset)
        elif case == "rates":
            models.get_rates(MODEL, context=CONTEXT, as_of=bad_offset)
        elif case == "costs":
            models.get_model_costs(MODEL, context=CONTEXT, as_of=bad_offset)
        elif case == "estimate":
            _estimate(bad_offset)
        elif case == "scalar":
            registry.info = _model(bands=())
            models.get_model_costs(MODEL, as_of=bad_offset)
        else:
            models.get_rates(None, as_of=bad_offset)


@pytest.mark.parametrize(
    ("valid_offset", "expected_utc"),
    [
        ("2027-01-12T00:30:00+00:59", datetime(2027, 1, 11, 23, 31, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00-00:59", datetime(2027, 1, 12, 1, 29, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+05:30", datetime(2027, 1, 11, 19, 0, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+0100", datetime(2027, 1, 11, 23, 30, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+01", datetime(2027, 1, 11, 23, 30, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+010000", datetime(2027, 1, 11, 23, 30, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+010030", datetime(2027, 1, 11, 23, 29, 30, tzinfo=timezone.utc)),
        ("2027-01-12T00:30:00+23:59:59", datetime(2027, 1, 11, 0, 30, 1, tzinfo=timezone.utc)),
        (
            "2027-01-12T00:30:00.5Z",
            datetime(2027, 1, 12, 0, 30, 0, 500_000, tzinfo=timezone.utc),
        ),
        (
            "2027-01-12T00:30:00.123456789Z",
            datetime(2027, 1, 12, 0, 30, 0, 123_456, tzinfo=timezone.utc),
        ),
        (
            "2027-01-12T00:30:00.5+01:00",
            datetime(2027, 1, 11, 23, 30, 0, 500_000, tzinfo=timezone.utc),
        ),
        (
            "2027-01-12T00:30:00+01:00:59.5",
            datetime(2027, 1, 11, 23, 29, 0, 500_000, tzinfo=timezone.utc),
        ),
        ("2027-01-12T00:30+01:00", datetime(2027, 1, 11, 23, 30, tzinfo=timezone.utc)),
        (
            "2027-01-12T00:00:00+00:00:00.5",
            datetime(2027, 1, 11, 23, 59, 59, 500_000, tzinfo=timezone.utc),
        ),
        (
            "2027-01-11T23:59:59.75-00:00:00.5",
            datetime(2027, 1, 12, 0, 0, 0, 250_000, tzinfo=timezone.utc),
        ),
        (
            "2027-01-12T00:00:00+000000.5",
            datetime(2027, 1, 11, 23, 59, 59, 500_000, tzinfo=timezone.utc),
        ),
        (
            "2027-01-11T23:59:59.75-000000.5",
            datetime(2027, 1, 12, 0, 0, 0, 250_000, tzinfo=timezone.utc),
        ),
        ("2027-01-12T00:30:00Z", datetime(2027, 1, 12, 0, 30, tzinfo=timezone.utc)),
    ],
)
def test_valid_boundary_timezone_offsets_remain_accepted(valid_offset, expected_utc):
    from tokenpak.models._pricing import parse_pricing_timestamp

    parsed = parse_pricing_timestamp(valid_offset)
    assert parsed.astimezone(timezone.utc) == expected_utc


def test_subsecond_zero_second_offsets_select_exact_pricing_band_boundary(registry):
    """Subsecond offsets (+00:00:00.5 / -00:00:00.5) must shift across the cutoff."""
    from tokenpak.models._pricing import parse_pricing_timestamp

    just_before = "2027-01-12T00:00:00+00:00:00.5"  # 2027-01-11T23:59:59.500000Z (early)
    just_after = "2027-01-11T23:59:59.75-00:00:00.5"  # 2027-01-12T00:00:00.250000Z (late)

    assert _estimate(just_before) == pytest.approx(0.03)
    assert _estimate(just_after) == pytest.approx(0.0375)
    assert _quote(registry, parse_pricing_timestamp(just_before)).band == EARLY
    assert _quote(registry, parse_pricing_timestamp(just_after)).band == LATE


def test_cache_pricing_normalize_as_of_rejects_malformed_offsets_and_hour_24():
    """_normalize_as_of must not normalize invalid compact/extended offsets or hour 24."""
    from tokenpak.models._cache_pricing import _normalize_as_of

    for bad in (
        "2027-01-12T00:30:00+0060",
        "2027-01-12T00:30:00+00:60",
        "2027-01-12T00:30:00-00:60",
        "2027-01-12T00:30:00+00:00:60",
        "2027-01-12T00:00:00+24:00",
        "2027-01-12T24:00:00Z",
        "2027-01-12T24:00:00",
        "2027-01-12T00:30:00+01:0000",
        "2027-01-12\ud80000:00:00Z",
    ):
        assert _normalize_as_of(bad) is None, bad

    # Valid naive local timestamp with arbitrary fractional digits still normalizes cleanly.
    assert _normalize_as_of("2027-01-12T12:00:00.5") is not None
    assert _normalize_as_of("2027-01-12T00:00:00+00:00:00.5") == "2027-01-11T23:59:59.500000Z"
    assert _normalize_as_of("2027-01-12T00:30:00+0100") == "2027-01-11T23:30:00Z"


def test_quote_workload_overflow_as_of_raises_unavailable_never_raw_overflow(registry):
    """Boundary UTC conversions in quote_workload must never leak raw OverflowError."""
    # String as_of fails validation cleanly with PricingQuoteUnavailable.
    with pytest.raises(PricingQuoteUnavailable):
        _quote(registry, "9999-12-31T23:59:59-01:00")  # type: ignore[arg-type]

    # Exercise valid_until.astimezone(timezone.utc) overflow directly:
    # verified=20:00-02:00 <= as_of=21:30-02:00 < valid_until=22:00-02:00 (= 10000-01-01T00:00Z).
    near_max_band = replace(
        LATE,
        band_id="max-valid-until",
        verified_at="9999-12-31T20:00:00-02:00",
        effective_from=None,
        expires_at=None,
    )
    registry.info = _model(bands=(near_max_band,))
    with pytest.raises(PricingQuoteUnavailable, match="date value out of range"):
        models.quote_workload(
            provider="openai",
            model=MODEL,
            registry=registry,
            **asdict(CONTEXT),
            as_of=datetime(9999, 12, 31, 21, 30, 0, tzinfo=timezone(timedelta(hours=-2))),
            max_age_seconds=7200,
        )

    # Exercise as_of.astimezone(timezone.utc) overflow directly:
    # verified=22:00-02:00 <= as_of=22:30-02:00 < valid_until=23:00-02:00.
    over_max_band = replace(
        LATE,
        band_id="max-as-of",
        verified_at="9999-12-31T22:00:00-02:00",
        effective_from=None,
        expires_at=None,
    )
    registry.info = _model(bands=(over_max_band,))
    with pytest.raises(PricingQuoteUnavailable, match="date value out of range"):
        models.quote_workload(
            provider="openai",
            model=MODEL,
            registry=registry,
            **asdict(CONTEXT),
            as_of=datetime(9999, 12, 31, 22, 30, 0, tzinfo=timezone(timedelta(hours=-2))),
            max_age_seconds=3600,
        )

    # Exercise low-year as_of.astimezone(timezone.utc) overflow directly:
    # verified=00:00+02:00 <= as_of=00:30+02:00 < valid_until=01:00+02:00 (UTC < year 1).
    low_band = replace(
        LATE,
        band_id="min-year",
        verified_at="0001-01-01T00:00:00+02:00",
        effective_from=None,
        expires_at=None,
    )
    registry.info = _model(bands=(low_band,))
    with pytest.raises(PricingQuoteUnavailable, match="date value out of range"):
        models.quote_workload(
            provider="openai",
            model=MODEL,
            registry=registry,
            **asdict(CONTEXT),
            as_of=datetime(1, 1, 1, 0, 30, 0, tzinfo=timezone(timedelta(hours=2))),
            max_age_seconds=3600,
        )


def test_pricing_context_six_field_contract_and_unpacked_quote_digest():
    """PricingContext keeps its 6 released fields so **asdict(ctx) + as_of= works."""
    ctx_pos = PricingContext(10_000, "text", "text", "standard", "global", 300)
    ctx_kw = PricingContext(input_tokens=10_000, cache_ttl_seconds=300)
    assert ctx_pos == ctx_kw
    assert list(asdict(ctx_pos)) == [
        "input_tokens",
        "input_modality",
        "output_modality",
        "service_tier",
        "region",
        "cache_ttl_seconds",
    ]
    with pytest.raises(TypeError):
        PricingContext(input_tokens=10_000, as_of=BEFORE)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        PricingContext(10_000, "text", "text", "standard", "global", 300, BEFORE)  # type: ignore[misc]

    reg = models.ModelRegistry()
    sonnet = reg.resolve("claude-sonnet-4-6")
    from tokenpak.models._pricing import parse_pricing_timestamp

    verified = parse_pricing_timestamp(sonnet.rate_bands[0].verified_at)
    quote_instant = verified.replace(second=min(59, verified.second + 1))
    quote = models.quote_workload(
        provider="anthropic",
        model="claude-sonnet-4-6",
        **asdict(ctx_pos),
        as_of=quote_instant,
        max_age_seconds=86400 * 365,
        registry=reg,
    )
    assert quote.sha256 == "7188351f00cb5e58a69466f571a2ea5a61e7f4863cf9c953f022c35322f59f47"


def test_c2_paid_frozen_model_compatibility_and_catalog_scope_guard():
    """Verify MOD-08-C2 boundary between OSS quote_workload and 1-arg vs 2-arg frozen stubs.

    External frozen-rate readers that implement a 1-arg ``rate_band_for(self, context)``
    cannot receive ``as_of`` and therefore evaluate dated bands against wall-clock time.
    OSS keeps this latent by scoping ``quote_workload`` to official anthropic/openai
    hosts where bundled seed bands remain undated, while failing closed if a 1-arg
    stub ever encounters an out-of-window dated band.
    """
    from dataclasses import dataclass

    from tokenpak.models._pricing import parse_pricing_timestamp, select_rate_band
    from tokenpak.models._quote import _OFFICIAL_HOSTS

    reg = models.ModelRegistry()
    assert sorted(_OFFICIAL_HOSTS) == ["anthropic", "openai"]

    dated_official = [
        (info.provider, info.model_id, band.band_id)
        for info in reg.all_models()
        if info.provider in _OFFICIAL_HOSTS
        for band in info.rate_bands
        if band.effective_from is not None or band.expires_at is not None
    ]
    assert dated_official == []

    # Google dated bands remain refused by quote_workload.
    with pytest.raises(PricingQuoteUnavailable, match="provider pricing is not verified"):
        models.quote_workload(
            provider="google",
            model="gemini-4-neon",
            **asdict(CONTEXT),
            as_of=CUTOFF,
            max_age_seconds=86400 * 365,
            registry=reg,
        )

    @dataclass(frozen=True)
    class _FrozenModel1Arg:
        model_id: str
        provider: str
        rate_bands: tuple[RateBand, ...]
        source: str = "seed"

        def rate_band_for(self, context: PricingContext) -> RateBand | None:
            return select_rate_band(self.rate_bands, context)

    @dataclass(frozen=True)
    class _FrozenModel2Arg:
        model_id: str
        provider: str
        rate_bands: tuple[RateBand, ...]
        source: str = "seed"

        def rate_band_for(
            self, context: PricingContext, *, as_of: str | datetime | None = None
        ) -> RateBand | None:
            return select_rate_band(self.rate_bands, context, as_of=as_of)

    class _SingleReg:
        def __init__(self, info: object) -> None:
            self._info = info

        def resolve(self, _model_id: str) -> object:
            return self._info

    # Undated official anthropic band succeeds identically on 1-arg and native models.
    sonnet = reg.resolve("claude-sonnet-4-6")
    verified = parse_pricing_timestamp(sonnet.rate_bands[0].verified_at)
    quote_instant = verified.replace(second=min(59, verified.second + 1))
    native_quote = models.quote_workload(
        provider="anthropic",
        model="claude-sonnet-4-6",
        **asdict(CONTEXT),
        as_of=quote_instant,
        max_age_seconds=86400 * 365,
        registry=reg,
    )
    stub1_quote = models.quote_workload(
        provider="anthropic",
        model="claude-sonnet-4-6",
        **asdict(CONTEXT),
        as_of=quote_instant,
        max_age_seconds=86400 * 365,
        registry=_SingleReg(_FrozenModel1Arg("claude-sonnet-4-6", "anthropic", sonnet.rate_bands)),
    )
    assert stub1_quote.sha256 == native_quote.sha256

    # Dated future effective_from band: 1-arg stub fails closed, 2-arg stub succeeds.
    future_band = RateBand(
        band_id="future-effective-300s",
        input_per_mtok=4.0,
        output_per_mtok=20.0,
        cache_read_per_mtok=0.4,
        cache_write_per_mtok=5.0,
        min_input_tokens=0,
        max_input_tokens=200_000,
        input_modalities=("text",),
        output_modalities=("text",),
        service_tiers=("standard",),
        regions=("global",),
        cache_ttl_seconds=300,
        source="official",
        source_url="https://platform.claude.com/docs/en/about-claude/pricing",
        verified_at="2026-12-20T00:00:00Z",
        effective_from="2099-06-01T00:00:00Z",
    )
    future_as_of = datetime(2099, 6, 15, tzinfo=timezone.utc)
    with pytest.raises(PricingQuoteUnavailable, match="no price band"):
        models.quote_workload(
            provider="anthropic",
            model="claude-sonnet-4-6",
            **asdict(CONTEXT),
            as_of=future_as_of,
            max_age_seconds=86400 * 365 * 100,
            registry=_SingleReg(_FrozenModel1Arg("claude-sonnet-4-6", "anthropic", (future_band,))),
        )
    future_quote = models.quote_workload(
        provider="anthropic",
        model="claude-sonnet-4-6",
        **asdict(CONTEXT),
        as_of=future_as_of,
        max_age_seconds=86400 * 365 * 100,
        registry=_SingleReg(_FrozenModel2Arg("claude-sonnet-4-6", "anthropic", (future_band,))),
    )
    assert future_quote.band.band_id == "future-effective-300s"

    # Past historical window [effective_from, expires_at): 1-arg fails closed, 2-arg succeeds.
    past_band = replace(
        future_band,
        band_id="past-window-300s",
        verified_at="2025-02-01T00:00:00Z",
        effective_from="2025-01-01T00:00:00Z",
        expires_at="2025-06-01T00:00:00Z",
    )
    past_as_of = datetime(2025, 3, 1, tzinfo=timezone.utc)
    with pytest.raises(PricingQuoteUnavailable, match="no price band"):
        models.quote_workload(
            provider="anthropic",
            model="claude-sonnet-4-6",
            **asdict(CONTEXT),
            as_of=past_as_of,
            max_age_seconds=86400 * 365,
            registry=_SingleReg(_FrozenModel1Arg("claude-sonnet-4-6", "anthropic", (past_band,))),
        )
    past_quote = models.quote_workload(
        provider="anthropic",
        model="claude-sonnet-4-6",
        **asdict(CONTEXT),
        as_of=past_as_of,
        max_age_seconds=86400 * 365,
        registry=_SingleReg(_FrozenModel2Arg("claude-sonnet-4-6", "anthropic", (past_band,))),
    )
    assert past_quote.band.band_id == "past-window-300s"


def test_router_provider_urls_matches_builtin_provider_urls_runtime_and_ast():
    """Confirm router.PROVIDER_URLS literal stays equal to builtin_provider_urls()."""
    import ast
    from pathlib import Path

    from tokenpak.core.provider_contracts import builtin_provider_urls
    from tokenpak.proxy.router import PROVIDER_URLS

    assert PROVIDER_URLS == builtin_provider_urls()
    router_file = Path(__file__).resolve().parents[2] / "tokenpak" / "proxy" / "router.py"
    tree = ast.parse(router_file.read_text(encoding="utf-8"))
    literal = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "PROVIDER_URLS" for t in node.targets)
        and isinstance(node.value, ast.Dict)
    )
    assert literal == builtin_provider_urls() == PROVIDER_URLS
