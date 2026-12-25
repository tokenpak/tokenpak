# SPDX-License-Identifier: Apache-2.0
"""AC-S6: soft uninstall reverses recognized Claude Code routing.

Restore prior routing values from the newest readable unrouted backup when
available. Remove recognized routes with no prior value, and preserve unrelated
settings and unrecognized gateways.
"""

import json
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tests.cli.test_uninstall_claude_settings import settings_path as settings_path
from tokenpak.cli.commands import install, integrate, setup, uninstall

LOCALHOST = "http://localhost:8766"


def test_soft_uninstall_manual_localhost_route(settings_path):
    settings = {"env": {"ANTHROPIC_BASE_URL": LOCALHOST, "USER_SETTING": "keep"}}
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {"USER_SETTING": "keep"}}


def test_soft_uninstall_after_repeated_localhost_integration(settings_path):
    original = {"env": {"ANTHROPIC_BASE_URL": "https://gateway.example", "USER_SETTING": "keep"}}
    settings_path.write_text(json.dumps(original), encoding="utf-8")

    seed_legacy_claude_route("integrate", LOCALHOST)
    second = integrate._apply_claude_code(LOCALHOST)
    assert second.ok
    assert second.backup_path is not None
    backup = json.loads(Path(second.backup_path).read_bytes())
    assert backup["env"]["ANTHROPIC_BASE_URL"] == LOCALHOST
    assert install._load_settings_for_update()["env"]["ANTHROPIC_BASE_URL"] == LOCALHOST

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == original


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://openai-proxy.example:9000", id="configured-proxy"),
        pytest.param("http://127.0.0.1:8767", id="default-openai-proxy"),
        pytest.param("http://127.0.0.1:8766", id="loopback"),
        pytest.param(LOCALHOST, id="localhost"),
        pytest.param("http://127.0.0.1:8766/v1", id="loopback-v1"),
        pytest.param(f"{LOCALHOST}/v1", id="localhost-v1"),
        pytest.param("http://LOCALHOST:8767/", id="default-openai-proxy-spelled"),
        pytest.param("http://LOCALHOST:8766/", id="localhost-spelled"),
        pytest.param("HTTP://LocalHost:8766/v1/", id="localhost-v1-spelled"),
    ],
)
def test_soft_uninstall_recognized_openai_route(settings_path, monkeypatch, url):
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", "http://openai-proxy.example:9000")
    # Unreceipted OPENAI_BASE_URL is never deleted by address match alone (TRU-02).
    unreceipted = {"OPENAI_BASE_URL": url, "ANTHROPIC_BASE_URL": "https://gateway.example"}
    settings_path.write_text(json.dumps({"env": unreceipted}), encoding="utf-8")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": unreceipted}

    # With affirmative ownership receipt, uninstall removes both keys cleanly.
    receipted = {
        "OPENAI_BASE_URL": url,
        install._INSTALLED_OPENAI_BASE_URL_KEY: url,
        "ANTHROPIC_BASE_URL": "https://gateway.example",
    }
    settings_path.write_text(json.dumps({"env": receipted}), encoding="utf-8")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {
        "env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}
    }


def test_soft_uninstall_preserves_unrecognized_gateway(settings_path, capsys):
    original = b'{"env": {"OPENAI_BASE_URL": "http://localhost:8767/v1"}}\n'
    settings_path.write_bytes(original)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "noop"
    assert settings_path.read_bytes() == original


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://LOCALHOST:8766/V1", id="path-case"),
        pytest.param("http://127.0.0.1:8768", id="other-loopback-port"),
        pytest.param("http://localhost.example.invalid:8767", id="lookalike-host"),
        pytest.param("https://localhost:8767", id="other-scheme"),
        pytest.param("http://openai-proxy.example:9000/", id="configured-proxy-spelled"),
        pytest.param(8767, id="non-string"),
    ],
)
def test_soft_uninstall_preserves_unrelated_openai_endpoint(settings_path, monkeypatch, url):
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", "http://openai-proxy.example:9000")
    original = json.dumps({"env": {"OPENAI_BASE_URL": url}}).encode()
    settings_path.write_bytes(original)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert settings_path.read_bytes() == original
