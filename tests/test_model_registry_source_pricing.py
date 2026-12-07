"""Source-price provenance for model savings suggestions."""

import json

import pytest

from tokenpak.models import _registry, get_cheaper_alternative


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
