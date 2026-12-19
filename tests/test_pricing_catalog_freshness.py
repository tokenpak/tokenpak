# SPDX-License-Identifier: Apache-2.0
"""Freshness and coherence guards for current provider pricing."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tokenpak.models import get_rates, translate_model
from tokenpak.models._families import get_sorted_families
from tokenpak.models._registry import ModelRegistry
from tokenpak.telemetry.cost import CURRENT_EFFECTIVE_DATE, SEED_PRICING, CostEngine
from tokenpak.telemetry.pricing import _STALENESS_DAYS, PricingCatalog

ROOT = Path(__file__).resolve().parents[1]
SEED_CATALOG = ROOT / "tokenpak" / "models" / "data" / "seed_catalog.json"


def test_sqlite_seed_pricing_matches_every_catalog_id_and_alias(tmp_path):
    registry = ModelRegistry()
    engine = CostEngine(str(tmp_path / "catalog-pricing.db"))
    mismatches = {}
    for model in registry.all_models():
        for name in (model.model_id, *model.aliases):
            info = registry.resolve(name)
            read = info.cache_read_per_mtok
            write = info.cache_write_per_mtok
            expected = (
                info.input_per_mtok / 1_000_000,
                info.output_per_mtok / 1_000_000,
                (info.input_per_mtok if read is None else read) / 1_000_000,
                (info.input_per_mtok if write is None else write) / 1_000_000,
            )
            price = engine.get_pricing(name, CURRENT_EFFECTIVE_DATE)
            actual = (
                price.input_per_token,
                price.output_per_token,
                price.cache_read_per_token,
                price.cache_write_per_token,
            )
            if actual != pytest.approx(expected, rel=1e-12, abs=0):
                mismatches[name] = {"ledger": actual, "catalog": expected}

    assert registry.all_models()
    assert not mismatches, mismatches


def _seed_pricing(model: str) -> dict:
    for row in SEED_PRICING:
        if row["model"] == model:
            return row
    raise AssertionError(f"missing seed pricing row for {model}")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _catalog_age_days(updated: date, now: datetime) -> int:
    """Return the catalog age in UTC calendar days.

    ``_meta.updated`` is the UTC date of the refresh, so the age uses the UTC
    date of ``now`` whatever zone ``now`` is expressed in.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return (now.astimezone(timezone.utc).date() - updated).days


def test_seed_catalog_is_inside_ci_staleness_window():
    data = json.loads(SEED_CATALOG.read_text(encoding="utf-8"))
    updated = date.fromisoformat(data["_meta"]["updated"])
    now = _utc_now()
    age_days = _catalog_age_days(updated, now)
    assert 0 <= age_days <= _STALENESS_DAYS, (
        f"_meta.updated ({updated}) is {age_days} UTC days old at {now.isoformat()}; "
        f"the window is 0 to {_STALENESS_DAYS} days"
    )


_REFRESH_DAY = date(2026, 12, 4)
_UTC_MIDNIGHT = datetime(2026, 12, 4, tzinfo=timezone.utc)
_ONE_SECOND = timedelta(seconds=1)


@pytest.mark.parametrize(
    "zone",
    [
        timezone.utc,
        timezone(timedelta(hours=-8)),  # America/Los_Angeles in December
        timezone(timedelta(hours=-12)),
        timezone(timedelta(hours=14)),
    ],
    ids=["utc", "utc-8", "utc-12", "utc+14"],
)
@pytest.mark.parametrize(
    ("instant", "updated", "accepted"),
    [
        (_UTC_MIDNIGHT - _ONE_SECOND, _REFRESH_DAY, False),
        (_UTC_MIDNIGHT, _REFRESH_DAY, True),
        (_UTC_MIDNIGHT + _ONE_SECOND, _REFRESH_DAY, True),
        (
            _UTC_MIDNIGHT - _ONE_SECOND,
            _REFRESH_DAY - timedelta(days=_STALENESS_DAYS + 1),
            True,
        ),
        (_UTC_MIDNIGHT, _REFRESH_DAY - timedelta(days=_STALENESS_DAYS + 1), False),
        (
            _UTC_MIDNIGHT + _ONE_SECOND,
            _REFRESH_DAY - timedelta(days=_STALENESS_DAYS + 1),
            False,
        ),
    ],
    ids=[
        "future-before-midnight",
        "fresh-at-midnight",
        "fresh-after-midnight",
        "oldest-before-midnight",
        "stale-at-midnight",
        "stale-after-midnight",
    ],
)
def test_staleness_window_uses_utc_date_around_midnight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    zone: timezone,
    instant: datetime,
    updated: date,
    accepted: bool,
):
    catalog = tmp_path / "seed_catalog.json"
    catalog.write_text(json.dumps({"_meta": {"updated": updated.isoformat()}}), encoding="utf-8")
    monkeypatch.setitem(globals(), "SEED_CATALOG", catalog)
    monkeypatch.setitem(globals(), "_utc_now", lambda: instant.astimezone(zone))

    if accepted:
        test_seed_catalog_is_inside_ci_staleness_window()
    else:
        with pytest.raises(AssertionError):
            test_seed_catalog_is_inside_ci_staleness_window()


def test_staleness_clock_is_utc_and_rejects_naive_times():
    assert _utc_now().utcoffset() == timedelta(0)
    with pytest.raises(ValueError):
        _catalog_age_days(_REFRESH_DAY, _UTC_MIDNIGHT.replace(tzinfo=None))


def test_seed_catalog_records_current_official_sources():
    data = json.loads(SEED_CATALOG.read_text(encoding="utf-8"))
    assert data["_meta"]["version"] == "v5"
    assert data["_meta"]["sources"][:8] == [
        {
            "url": "https://platform.claude.com/docs/en/about-claude/pricing",
            "fetched_at": "2026-09-04T15:51:18Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/pricing",
            "fetched_at": "2026-09-04T15:51:18Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/pricing",
            "fetched_at": "2026-09-05T20:31:58Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
            "fetched_at": "2026-09-05T20:31:58Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/guides/prompt-caching",
            "fetched_at": "2026-09-05T20:31:58Z",
        },
        {
            "url": "https://platform.claude.com/docs/en/about-claude/pricing",
            "fetched_at": "2026-12-04T00:48:31Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/pricing",
            "fetched_at": "2026-12-04T00:48:31Z",
        },
        {
            "url": "https://developers.openai.com/api/docs/models/gpt-5.6-sol",
            "fetched_at": "2026-12-04T00:48:31Z",
        },
    ]


@pytest.mark.parametrize(
    ("model", "input_rate", "output_rate", "cache_read", "cache_write"),
    [
        ("claude-fable-5-1", 10.0, 50.0, 0.25, 12.5),
        ("claude-fable-5", 10.0, 50.0, 1.0, 12.5),
        ("claude-mythos-5-1", 10.0, 50.0, 0.25, 12.5),
        ("claude-mythos-5", 10.0, 50.0, 1.0, 12.5),
        ("claude-opus-5", 5.0, 25.0, 0.5, 6.25),
        ("claude-opus-4-8", 5.0, 25.0, 0.5, 6.25),
        ("claude-opus-4-7", 5.0, 25.0, 0.5, 6.25),
        ("claude-opus-4-6", 5.0, 25.0, 0.5, 6.25),
        ("claude-opus-4-5", 5.0, 25.0, 0.5, 6.25),
        ("claude-sonnet-5", 2.0, 10.0, 0.2, 2.5),
        ("claude-sonnet-4-6", 3.0, 15.0, 0.3, 3.75),
        ("claude-sonnet-4-5", 3.0, 15.0, 0.3, 3.75),
        ("claude-haiku-4-5", 1.0, 5.0, 0.1, 1.25),
        ("claude-haiku-3-5", 0.8, 4.0, 0.08, 1.0),
        ("gpt-4o", 2.5, 10.0, 1.25, None),
        ("gpt-5.6-sol", 5.0, 30.0, 0.5, 6.25),
        ("gpt-5.6-terra", 2.0, 12.0, 0.2, 2.5),
        ("gpt-5.6-luna", 0.2, 1.2, 0.02, 0.25),
        ("gpt-5.5", 5.0, 30.0, 0.5, None),
        ("gpt-5.4", 2.5, 15.0, 0.25, None),
        ("gpt-5.4-mini", 0.75, 4.5, 0.075, None),
        ("gpt-5.4-nano", 0.2, 1.25, 0.02, None),
        ("gpt-5.3-codex", 1.75, 14.0, 0.175, None),
        ("gpt-5.2", 1.75, 14.0, 0.175, None),
        ("gpt-5.1", 1.25, 10.0, 0.125, None),
        ("gpt-5", 1.25, 10.0, 0.125, None),
        ("gpt-5-mini", 0.25, 2.0, 0.025, None),
        ("gpt-5-nano", 0.05, 0.4, 0.005, None),
    ],
)
def test_current_rates_match_every_load_bearing_catalog(
    model: str,
    input_rate: float,
    output_rate: float,
    cache_read: float,
    cache_write: float | None,
):
    registry_rates = get_rates(model)
    assert registry_rates["input"] == input_rate
    assert registry_rates["output"] == output_rate
    assert registry_rates["cached"] == cache_read

    catalog_rates = PricingCatalog.load().get_model(model)
    assert catalog_rates is not None
    assert catalog_rates.input_per_token * 1_000_000 == pytest.approx(input_rate)
    assert catalog_rates.output_per_token * 1_000_000 == pytest.approx(output_rate)
    assert catalog_rates.cache_read_per_token is not None
    assert catalog_rates.cache_read_per_token * 1_000_000 == pytest.approx(cache_read)
    if cache_write is None:
        assert catalog_rates.cache_write_per_token is None
    else:
        assert catalog_rates.cache_write_per_token is not None
        assert catalog_rates.cache_write_per_token * 1_000_000 == pytest.approx(cache_write)

    seed_row = _seed_pricing(model)
    assert seed_row["input_rate"] == input_rate
    assert seed_row["output_rate"] == output_rate


@pytest.mark.parametrize(
    ("variant", "base"),
    [
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
        ("claude-opus-4-8[1m]", "claude-opus-4-8"),
        ("claude-opus-4-7[1m]", "claude-opus-4-7"),
        ("claude-fable-5[1m]", "claude-fable-5"),
    ],
)
def test_live_variants_resolve_without_redundant_aliases(variant: str, base: str):
    assert get_rates(variant) == get_rates(base)


@pytest.mark.parametrize("model", ["claude-opus-4-7", "claude-opus-4-8"])
def test_explicit_opus_rows_preserve_family_translations(model: str):
    assert translate_model(model, "bedrock") == f"anthropic.{model}-v1:0"
    assert translate_model(model, "vertex") == f"{model}@latest"


def test_documented_gpt_5_6_alias_resolves_to_sol():
    assert get_rates("gpt-5.6") == get_rates("gpt-5.6-sol")
    catalog = PricingCatalog.load()
    assert catalog.get_model("gpt-5.6") is catalog.get_model("gpt-5.6-sol")


def test_family_fallbacks_are_anchored_to_current_base_rates():
    families = {rule.pattern: rule for rule in get_sorted_families()}
    opus = families["claude-opus"]
    gpt5 = families["gpt-5"]

    assert (opus.input_per_mtok, opus.output_per_mtok) == (5.0, 25.0)
    assert opus.infer_cache_read(opus.input_per_mtok) == 0.5
    assert (gpt5.input_per_mtok, gpt5.output_per_mtok) == (1.25, 10.0)
    assert gpt5.infer_cache_read(gpt5.input_per_mtok) == 0.125


@pytest.fixture(scope="module")
def retained_catalogs():
    return (
        json.loads(SEED_CATALOG.read_text(encoding="utf-8"))["models"],
        ModelRegistry(),
        PricingCatalog.load(),
    )


@pytest.mark.parametrize(
    ("model", "status", "retired_on", "input_rate", "output_rate", "read", "write"),
    [
        ("claude-sonnet-4-5", "historical", "2026-11-30", 3, 15, 0.3, 3.75),
        ("claude-opus-4-1", "historical", "2026-08-05", 15, 75, 1.5, 18.75),
        ("claude-opus-4", "historical", "2026-06-15", 15, 75, 1.5, 18.75),
        ("claude-haiku-3-5", "historical", "2026-02-19", 0.8, 4, 0.08, 1),
        ("claude-3-5-haiku-20241022", "historical", "2026-02-19", 0.8, 4, 0.08, 1),
        ("claude-3-5-sonnet-20241022", "historical", "2025-10-28", 3, 15, 0.3, 3.75),
        ("claude-3-opus-20240229", "historical", "2026-01-05", 15, 75, 1.5, 18.75),
        ("claude-3-sonnet-20240229", "historical", "2025-07-21", 3, 15, None, None),
        ("claude-3-haiku-20240307", "estimate", "2026-04-20", 0.25, 1.25, 0.03, 0.3),
        ("gpt-4-turbo", "historical", "2026-10-23", 10, 30, None, None),
        ("gpt-4.1-nano", "historical", "2026-10-23", 0.1, 0.4, 0.025, None),
        ("o3-mini", "historical", "2026-10-23", 1.1, 4.4, 0.55, None),
        ("o4-mini", "historical", "2026-10-23", 1.1, 4.4, 0.275, None),
        ("o1", "historical", "2026-10-23", 15, 60, 7.5, None),
        ("gpt-3.5-turbo", "historical", "2026-10-23", 0.5, 1.5, None, None),
        ("o1-mini", "historical", "2025-10-27", 1.1, 4.4, 0.55, None),
        ("gpt-5.2-codex", "historical", "2026-07-23", 1.75, 14, 0.175, None),
        ("gpt-5.3", "historical", "2026-08-10", 1.75, 14, 0.175, None),
        ("codex", "historical", "2026-02-12", 1.5, 6, 0.375, None),
        ("gpt-5.3-codex-spark", "estimate", None, 1.5, 6, None, None),
        ("gemini-2-flash", "historical", "2026-06-01", 0.1, 0.4, None, None),
        ("gemini-3-pro", "historical", "2026-03-09", 2, 12, None, None),
        ("gemini-1.5-pro", "historical", "2025-09-29", 1.25, 5, None, None),
        ("gemini-1.5-flash", "historical", "2025-09-29", 0.075, 0.3, None, None),
    ],
)
def test_retained_catalog_rows(
    retained_catalogs, model, status, retired_on, input_rate, output_rate, read, write
):
    rows, registry, catalog = retained_catalogs
    row = rows[model]
    assert (row["input"], row["output"], row["cache_read"], row["cache_write"]) == (
        input_rate,
        output_rate,
        read,
        write,
    )

    resolved = registry.resolve(model)
    assert resolved.model_id == model
    assert resolved.source == "seed"
    assert (
        resolved.input_per_mtok,
        resolved.output_per_mtok,
        resolved.cache_read_per_mtok,
        resolved.cache_write_per_mtok,
    ) == (input_rate, output_rate, read, write)

    rates = catalog.get_model(model)
    assert rates is not None
    for actual, expected in (
        (rates.input_per_token, input_rate),
        (rates.output_per_token, output_rate),
        (rates.cache_read_per_token, read),
        (rates.cache_write_per_token, write),
    ):
        if expected is None:
            assert actual is None
        else:
            assert actual == pytest.approx(expected / 1_000_000)

    assert row["price_status"] == status
    if retired_on is None:
        assert "retired_on" not in row
    else:
        assert row["retired_on"] == retired_on


def test_retired_catalog_rows_declare_price_status(retained_catalogs):
    rows, _, _ = retained_catalogs
    for model, row in rows.items():
        if "retired_on" in row:
            assert row.get("price_status") in {"historical", "estimate"}, model
            date.fromisoformat(row["retired_on"])


@pytest.mark.parametrize(
    ("alias", "model"),
    [("gpt-5.3-chat-latest", "gpt-5.3"), ("codex-mini-latest", "codex")],
)
def test_retained_aliases_resolve_to_exact_seed_rows(retained_catalogs, alias, model):
    rows, registry, catalog = retained_catalogs
    assert alias in rows[model]["aliases"]
    assert registry.resolve(alias) is registry.resolve(model)
    assert catalog.get_model(alias) is catalog.get_model(model)


@pytest.mark.parametrize(
    ("provider", "model_id"),
    [
        ("bedrock", "anthropic.claude-sonnet-4-5-20250929-v1:0"),
        ("vertex", "claude-sonnet-4-5"),
    ],
)
def test_retained_sonnet_4_5_translations(provider, model_id):
    assert translate_model("claude-sonnet-4-5", provider) == model_id


def test_retained_catalog_records_official_sources():
    data = json.loads(SEED_CATALOG.read_text(encoding="utf-8"))
    expected_urls = {
        "https://developers.openai.com/api/docs/models/gpt-5.2-codex",
        "https://developers.openai.com/api/docs/models/gpt-5.3-chat-latest",
        "https://developers.openai.com/api/docs/models/codex-mini-latest",
        "https://developers.openai.com/api/docs/models/gpt-4.1-nano",
        "https://developers.openai.com/api/docs/models/o3-mini",
        "https://developers.openai.com/api/docs/models/o4-mini",
        "https://developers.openai.com/api/docs/models/o1",
        "https://developers.openai.com/api/docs/models/o1-mini",
        "https://developers.openai.com/api/docs/deprecations",
        "https://www-cdn.anthropic.com/files/4zrzovbb/website/3684c2faafb97418665782cea0001f439f74b1d2.pdf",
        "https://platform.claude.com/docs/en/about-claude/model-deprecations",
        "https://platform.claude.com/docs/en/about-claude/pricing",
        "https://www.anthropic.com/news/claude-3-haiku",
        "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-4-5.md",
        "https://developers.googleblog.com/en/gemini-2-family-expands/",
        "https://storage.googleapis.com/gweb-developer-goog-blog-assets/images/Gemini-family-pricing-comparison-2.0-flash-lite.original_ndNIfQR.png",
        "https://blog.google/innovation-and-ai/technology/developers-tools/gemini-3-developers/",
        "https://ai.google.dev/gemini-api/docs/changelog",
        "https://developers.googleblog.com/en/updated-gemini-models-reduced-15-pro-pricing-increased-rate-limits-and-more/",
        "https://storage.googleapis.com/gweb-developer-goog-blog-assets/images/Gemini_Pro_Price_Chart_GRHV7Tk.original.png",
        "https://developers.googleblog.com/en/gemini-15-flash-updates-google-ai-studio-gemini-api/",
        "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/deprecations/partner-models",
        "https://platform.claude.com/docs/en/build-with-claude/claude-models-on-google-cloud/google-managed",
        "https://developers.openai.com/api/docs/models/gpt-4-turbo",
        "https://developers.openai.com/api/docs/models/gpt-3.5-turbo",
        "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/partner-models/claude/sonnet-4-5",
        "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/partner-models/claude/use-claude?hl=en",
    }
    sources = {entry["url"]: entry["fetched_at"] for entry in data["_meta"]["sources"]}
    assert expected_urls <= sources.keys()
    for url in expected_urls:
        fetched_at = sources[url]
        assert (
            datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
            == fetched_at
        )
