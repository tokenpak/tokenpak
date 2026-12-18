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


@pytest.mark.parametrize(
    ("status", "health", "visible", "message"),
    [
        pytest.param(
            200,
            {
                "circuit_breakers": {
                    "providers": {
                        "anthropic": {"state": "closed"},
                        "openai": {"state": "open"},
                        "caf\xe9": {"state": "half_open"},
                    }
                }
            },
            ["anthropic", "openai", "caf\xe9"],
            None,
            id="valid",
        ),
        pytest.param(
            200,
            {
                "circuit_breakers": {
                    "enabled": True,
                    "any_open": True,
                    "providers": {
                        "anthropic": {"state": "closed"},
                        "missing-state": {},
                        "null-record": None,
                        "list-record": [],
                        "scalar-record": "closed",
                        "bool-record": True,
                        "number-record": 1,
                        "null-state": {"state": None},
                        "list-state": {"state": []},
                        "object-state": {"state": {}},
                        "bool-state": {"state": False},
                        "number-state": {"state": 1},
                        "unknown-state": {"state": "OPEN"},
                        "empty-state": {"state": ""},
                        "": {"state": "closed"},
                        42: {"state": "closed"},
                        "\ud800": {"state": "closed"},
                        "openai": {"state": "open"},
                    },
                }
            },
            ["anthropic", "openai"],
            None,
            id="mixed",
        ),
        pytest.param(
            200,
            {"circuit_breakers": {"providers": {"invalid": {"state": []}}}},
            [],
            "No providers detected.",
            id="malformed-records-only",
        ),
        pytest.param(503, {}, [], "No platforms available.", id="unavailable"),
        *[
            pytest.param(200, payload, [], "No platforms available.", id=f"root-{name}")
            for name, payload in [
                ("list", []),
                ("null", None),
                ("string", ""),
                ("number", 1),
                ("bool", True),
            ]
        ],
        pytest.param(200, {}, [], "No providers detected.", id="missing-breakers"),
        pytest.param(
            200, {"circuit_breakers": {}}, [], "No providers detected.", id="missing-providers"
        ),
        *[
            pytest.param(200, payload, [], "No providers detected.", id=f"{field}-{name}")
            for field in ("breakers", "providers")
            for name, value in [
                ("list", []),
                ("null", None),
                ("string", ""),
                ("number", 1),
                ("bool", True),
            ]
            for payload in [
                {"circuit_breakers": value if field == "breakers" else {"providers": value}}
            ]
        ],
    ],
)
def test_cli_routed_provider_picker(
    monkeypatch, tmp_path, capsys, status, health, visible, message
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://localhost:8766")
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(test_command, "_proxy_detection_cache", None)
    monkeypatch.setattr(test_command, "_claude_auth_cache", False)
    monkeypatch.setattr(test_command, "_codex_auth_cache", False)
    health_get = Mock(return_value=Mock(status_code=status, json=Mock(return_value=health)))
    monkeypatch.setattr(test_command.httpx, "get", health_get)
    selections = {}

    def pick(title, options, subtitle=""):
        for _, label in options:
            label.encode("utf-8")
        selections[title] = options
        return "proxy" if title == "Select platform:" else None

    monkeypatch.setattr(test_command, "_pick", pick)
    monkeypatch.setattr(test_command, "_clear_exit", lambda: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "test"])
    _cli_core.main()

    health_get.assert_called_once_with("http://localhost:8766/health", timeout=2.0)
    if message:
        assert message in capsys.readouterr().out
        assert selections == {}
    else:
        assert selections["Select platform:"] == [
            ("proxy", f"API via TokenPak Proxy  ({', '.join(visible)})")
        ]
        assert [name for name, _ in selections["Select provider:"]] == visible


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
