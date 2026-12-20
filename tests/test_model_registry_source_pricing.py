"""Source-price provenance for model savings suggestions."""

import json
from datetime import datetime, timezone

import pytest

from tokenpak.models import _registry, get_cheaper_alternative
from tokenpak.models._quote import PricingQuoteUnavailable, quote_workload


@pytest.mark.parametrize(
    ("model", "prefix"),
    [
        ("gpt-4o-audio-preview", "gpt-4o"),
        ("gpt-5.2-codex-unlisted", "gpt-5.2-codex"),
    ],
)
def test_distinct_model_does_not_borrow_source_rates(model, prefix):
    registry = _registry.get_registry()
    assert registry.resolve(model) is registry.resolve(prefix)
    assert get_cheaper_alternative(prefix) is not None
    assert get_cheaper_alternative(model) is None


@pytest.fixture
def source_registry(tmp_path, monkeypatch):
    source = {"provider": "anthropic", "tier": 3, "input": 10, "output": 20}
    catalog = {
        "models": {
            "claude-source-1": {**source, "aliases": ["claude-source-alias"]},
            "claude-source-1-extended": {**source, "input": 20},
            "claude-source-1-2024-08-07": {**source, "input": 20},
            "claude-source-1-20240230": {
                **source,
                "input": 20,
                "aliases": ["claude-source-alias-2024-02-30"],
            },
            "claude-source-1-2024-08-08": None,
            "claude-source-1-20240808": None,
            "claude-budget-1": {**source, "tier": 1, "input": 2, "output": 4},
        }
    }
    path = tmp_path / "source-pricing.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", path)
    return _registry.ModelRegistry()


@pytest.mark.parametrize(
    ("model", "savings"),
    [
        ("claude-source-1", 0.8),
        ("claude-source-alias", 0.8),
        ("claude-source-alias-20240806", 0.8),
        ("claude-source-1-20240806", 0.8),
        ("claude-source-1-2024-08-06", 0.8),
        ("claude-source-1[1m]", 0.8),
        ("claude-source-1-extended", 0.9),
        ("claude-source-1-2024-08-07", 0.9),
        ("claude-source-1-2024-08-08", None),
        ("claude-source-1-20240808", None),
        ("claude-source-1-extended-unlisted", None),
        ("claude-source-1-extended-unlisted-20240806", None),
        ("claude-source-1-2024-02-30", None),
        ("claude-source-1x2024-08-06", None),
        ("claude-source-1-2024-8-06", None),
        ("claude-source-1-2024-08-06-extra", None),
        ("claude-source-1[1m]-extra", None),
        ("claude-source-1-surrogate-\ud800", None),
        ("", None),
        (None, None),
    ],
)
def test_suggestion_source_identity(source_registry, model, savings):
    expected = None if savings is None else ("claude-budget-1", savings)
    assert source_registry.get_cheaper_alternative(model) == expected


@pytest.mark.parametrize("base", ["claude-source-1", "claude-source-alias"])
@pytest.mark.parametrize("snapshot", ["20240229", "2024-02-29", "20000229", "2000-02-29"])
def test_suggestion_accepts_valid_snapshot_dates(source_registry, base, snapshot):
    assert source_registry.get_cheaper_alternative(f"{base}-{snapshot}") == (
        "claude-budget-1",
        0.8,
    )


@pytest.mark.parametrize("base", ["claude-source-1", "claude-source-alias"])
@pytest.mark.parametrize(
    "snapshot",
    [
        "20230229",
        "2023-02-29",
        "19000229",
        "1900-02-29",
        "20240231",
        "2024-02-31",
        "20241301",
        "2024-13-01",
        "20240001",
        "2024-00-01",
        "20240100",
        "2024-01-00",
        "00000000",
        "0000-00-00",
        "00000101",
        "0000-01-01",
        "２０２４０８０６",
        "２０２４-０８-０６",
        "２０240806",
        "２０24-08-06",
        "2024٠806",
        "2024-٠8-06",
        "202408٠6",
        "2024-08-٠6",
        "0240806",
        "024-08-06",
        "2024806",
        "2024-8-06",
        "2024086",
        "2024-08-6",
        "02024-08-06",
        "2024-008-06",
        "2024-08-006",
        "2024-0806",
        "202408-06",
        "2024/08/06",
        "20240229-extra",
        "2024-02-29-extra",
        "20240229\n",
        "2024-02-29\n",
    ],
)
def test_suggestion_rejects_malformed_snapshot_dates(source_registry, base, snapshot):
    assert source_registry.get_cheaper_alternative(f"{base}-{snapshot}") is None


@pytest.mark.parametrize("base", ["claude-source-1", "claude-source-alias"])
@pytest.mark.parametrize("snapshot", ["20240231", "00000000", "２０２４０８０６"])
def test_public_resolution_preserves_permissive_compact_fallback(source_registry, base, snapshot):
    assert source_registry.resolve(f"{base}-{snapshot}") is source_registry.resolve(base)


@pytest.mark.parametrize("model", ["claude-source-1-20240230", "claude-source-alias-2024-02-30"])
def test_exact_catalog_identity_precedes_snapshot_validation(source_registry, model):
    assert source_registry.resolve(model).model_id == "claude-source-1-20240230"
    assert source_registry.get_cheaper_alternative(model) == ("claude-budget-1", 0.9)


@pytest.mark.parametrize("snapshot", ["20240229", "2024-02-29"])
def test_suggestion_snapshot_requires_model_separator(source_registry, snapshot):
    assert source_registry.get_cheaper_alternative(f"claude-source-1{snapshot}") is None


def _without(band, part, name):
    return {**band, part: {k: v for k, v in band[part].items() if k != name}}


@pytest.mark.parametrize(
    "break_bands",
    [
        lambda bands: [*bands, {}],
        lambda bands: [*bands, None],
        lambda bands: [bands[0], _without(bands[1], "provenance", "source_url")],
        lambda bands: [bands[0], _without(bands[1], "rates", "input")],
        lambda bands: [bands[0], {**bands[1], "surprise": 1}],
        lambda bands: [bands[0], {**bands[1], "rates": {**bands[1]["rates"], "cache_write": -1}}],
        lambda bands: [bands[0], {**bands[1], "rates": {**bands[1]["rates"], "input": 10**400}}],
        lambda bands: [bands[0], {**bands[1], "selectors": {"cache_ttl_seconds": "3600"}}],
        lambda bands: None,
        lambda bands: "pricing",
        lambda bands: {"300": bands[0]},
        lambda bands: 5,
    ],
)
def test_a_wrong_price_band_keeps_the_catalog_and_gives_no_quote(
    tmp_path, monkeypatch, caplog, break_bands
):
    raw = json.loads(_registry._SEED_CATALOG_PATH.read_text(encoding="utf-8"))
    wrong, right = "claude-opus-5-5", "claude-fable-5-2"
    row = raw["models"][wrong]
    row["pricing_bands"] = break_bands(row["pricing_bands"])
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", path)
    registry = _registry.ModelRegistry()

    def quote(model):
        band = registry.resolve(right).rate_bands[0]  # The same workload for both models.
        return quote_workload(
            provider="anthropic",
            model=model,
            input_tokens=1_000,
            input_modality=band.input_modalities[0],
            output_modality=band.output_modalities[0],
            service_tier=band.service_tiers[0],
            region=band.regions[0],
            cache_ttl_seconds=300,
            as_of=datetime(2026, 12, 31, tzinfo=timezone.utc),
            max_age_seconds=10**9,
            registry=registry,
        )

    assert quote(right).band.cache_write_per_mtok == 10
    # The band for this workload is correct, but the row of the catalog is not.
    with pytest.raises(PricingQuoteUnavailable, match="no price band"):
        quote(wrong)
    info = registry.resolve(wrong)
    assert (info.rate_bands, info.input_per_mtok) == ((), row["input"])
    assert wrong in caplog.text and right not in caplog.text
    assert registry.resolve("gpt-6.3-astra").rate_bands
