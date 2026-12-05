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
