# SPDX-License-Identifier: Apache-2.0
"""Contract tests for provider detection and model selection in ``tokenpak test``."""

from __future__ import annotations

import sys
from unittest.mock import Mock, patch

import pytest

from tokenpak import _cli_core, _paths
from tokenpak.cli.commands import test as test_command
from tokenpak.models import ModelRegistry, _registry
from tokenpak.prove import adapter


def test_detect_proxy_reads_provider_map_not_envelope_metadata() -> None:
    response = Mock(status_code=200)
    response.json.return_value = {
        "circuit_breakers": {
            "enabled": True,
            "any_open": False,
            "providers": {
                "anthropic": {"state": "closed"},
                "openai": {"state": "open"},
            },
        }
    }

    test_command._proxy_detection_cache = None
    with patch("tokenpak.cli.commands.test.httpx.get", return_value=response):
        running, providers = test_command._detect_proxy()

    assert running is True
    assert providers == ["anthropic", "openai"]


def test_detect_proxy_keeps_missing_provider_observations_empty() -> None:
    response = Mock(status_code=200)
    response.json.return_value = {
        "circuit_breakers": {"enabled": False, "any_open": False, "providers": {}}
    }

    test_command._proxy_detection_cache = None
    with patch("tokenpak.cli.commands.test.httpx.get", return_value=response):
        running, providers = test_command._detect_proxy()

    assert running is True
    assert providers == []


@pytest.mark.parametrize(
    ("provider", "model", "override", "expected"),
    [
        pytest.param("anthropic", "claude-opus-4-6", None, (5, 25), id="catalog"),
        pytest.param("anthropic", "claude-opus-4-6", (7, 31), (7, 31), id="yaml-override"),
        pytest.param("google", "gemini-2.5-pro", None, (1.25, 10), id="fallback"),
    ],
)
def test_model_picker_matches_prove_rates(
    monkeypatch, tmp_path, provider, model, override, expected
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    config_path = _paths.write_home() / "prove" / "providers.yaml"
    monkeypatch.setattr(adapter, "_USER_CONFIG_PATH", config_path)
    monkeypatch.setattr(adapter, "_user_providers", None)
    monkeypatch.setattr(_registry, "_instance", ModelRegistry())
    if override is not None:
        input_rate, output_rate = override
        config_path.parent.mkdir(parents=True)
        config_path.write_text(
            f"providers:\n  {provider}:\n    models:\n"
            f"      {model}: {{input: {input_rate}, output: {output_rate}, cached: 2}}\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(test_command, "_detect_platforms", lambda: [("api", "API")])
    monkeypatch.setattr(test_command, "_detect_providers", lambda: [(provider, provider)])
    monkeypatch.setattr(test_command, "_detect_proxy_running", lambda: False)
    monkeypatch.setattr(test_command, "_count_active_sessions", dict)
    run_test = Mock()
    monkeypatch.setattr(test_command, "run_test", run_test)
    labels = {}

    def pick(title, options, subtitle=""):
        if title == "Select model:":
            labels.update(options)
            assert list(labels) == list(adapter._BUILTIN_PROVIDERS[provider]["models"])
        return {
            "Select platform:": "api",
            "Select model:": model,
            "Select test:": "coding",
            "": "start",
        }[title]

    monkeypatch.setattr(test_command, "_pick", pick)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "test"])
    _cli_core.main()

    run_test.assert_called_once_with("api", provider, model, "coding")
    price = labels[model].removeprefix(f"{model}  ($").removesuffix(" per 1M tokens)")
    displayed = tuple(map(float, price.split("/")))
    estimated = (
        adapter.estimate_cost(provider, model, 1_000_000, 0),
        adapter.estimate_cost(provider, model, 0, 1_000_000),
    )
    print(f"{model}: picker {displayed}, estimator {estimated} USD per 1M tokens")
    assert estimated == expected
    assert displayed == estimated
