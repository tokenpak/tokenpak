"""Tests for tokenpak.sdk.openclaw multi-config discovery + setup.

Covers the 2026-04-18 regression where `setup_openclaw()` only ever
touched the `openclaw.json` of the usual folder and missed sibling installs like
`~/.openclaw-governor/openclaw.json` (the governor install).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from tokenpak._cli_core import main
from tokenpak.cli.commands import install
from tokenpak.sdk.openclaw import (
    detect_openclaw,
    discover_openclaw_configs,
    setup_openclaw,
)


def _write_stub_config(path: Path) -> None:
    """Write a minimal but realistic openclaw.json stub at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "models": {
                    "mode": "merge",
                    "providers": {
                        # pre-existing non-tokenpak provider should survive untouched
                        "anthropic": {
                            "baseUrl": "https://api.anthropic.com",
                            "api": "anthropic-messages",
                            "models": [
                                {
                                    "id": "claude-opus-4-7",
                                    "name": "Opus 4.7",
                                    "cost": {
                                        "input": 0,
                                        "output": 0,
                                        "cacheRead": 0,
                                        "cacheWrite": 0,
                                    },
                                },
                            ],
                        },
                    },
                },
            }
        )
    )


def test_discover_finds_multiple_configs(tmp_path, monkeypatch):
    """Both `.openclaw/` and `.openclaw-governor/` configs are discovered."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)

    main_cfg = home / ".openclaw" / "openclaw.json"
    governor_cfg = home / ".openclaw-governor" / "openclaw.json"
    _write_stub_config(main_cfg)
    _write_stub_config(governor_cfg)

    found = discover_openclaw_configs()

    assert main_cfg in found
    assert governor_cfg in found
    assert len(found) == 2
    assert detect_openclaw() is True


def test_discover_honors_env_var(tmp_path, monkeypatch):
    """OPENCLAW_CONFIG_PATH pins discovery to a single target."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    main_cfg = home / ".openclaw" / "openclaw.json"
    governor_cfg = home / ".openclaw-governor" / "openclaw.json"
    _write_stub_config(main_cfg)
    _write_stub_config(governor_cfg)

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(governor_cfg))
    found = discover_openclaw_configs()

    assert found == [governor_cfg]


def test_discover_empty_when_nothing_installed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)

    assert discover_openclaw_configs() == []
    assert detect_openclaw() is False


def test_setup_updates_all_configs(tmp_path, monkeypatch):
    """Default setup iterates every discovered install."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)

    main_cfg = home / ".openclaw" / "openclaw.json"
    governor_cfg = home / ".openclaw-governor" / "openclaw.json"
    _write_stub_config(main_cfg)
    _write_stub_config(governor_cfg)

    # Use a localhost URL that won't answer — forces template fallback path.
    result = setup_openclaw(proxy_url="http://127.0.0.1:1")

    assert "error" not in result, result
    assert len(result["configs"]) == 2

    for path in (main_cfg, governor_cfg):
        loaded = json.loads(path.read_text())
        providers = loaded["models"]["providers"]
        # sanity: original non-tokenpak provider preserved
        assert "anthropic" in providers, path
        # template providers added too
        assert "tokenpak-anthropic" in providers, path
        # auth profiles for every templated provider
        profiles = loaded.get("auth", {}).get("profiles", {})
        assert "tokenpak-anthropic:manual" in profiles, path
        assert "tokenpak-gemini:manual" in profiles, path


def test_setup_with_explicit_path_targets_one(tmp_path, monkeypatch):
    """Explicit config_path does not touch sibling installs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)

    main_cfg = home / ".openclaw" / "openclaw.json"
    governor_cfg = home / ".openclaw-governor" / "openclaw.json"
    _write_stub_config(main_cfg)
    _write_stub_config(governor_cfg)

    governor_before = governor_cfg.read_text()

    result = setup_openclaw(proxy_url="http://127.0.0.1:1", config_path=main_cfg)

    assert "error" not in result
    assert len(result["configs"]) == 1
    assert result["configs"][0]["path"] == str(main_cfg)

    # main updated
    assert "tokenpak-anthropic" in json.loads(main_cfg.read_text())["models"]["providers"]
    # governor untouched (byte-for-byte)
    assert governor_cfg.read_text() == governor_before


def test_setup_no_install_returns_error(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)

    result = setup_openclaw(proxy_url="http://127.0.0.1:1")

    assert "error" in result
    assert "No OpenClaw install detected" in result["error"]


SCRIPT = Path(__file__).parents[1] / "integrations" / "openclaw" / "tokenpak-inject.sh"
OLD = "tokenpak-claude-code"


def _run_setup(path: Path) -> str:
    result = setup_openclaw(proxy_url="http://127.0.0.1:1", config_path=path)
    return json.dumps(result["configs"][0]["providers_removed"])


def _run_script(path: Path) -> str:
    env = {**os.environ, "HOME": str(path.parents[1]), "TOKENPAK_URL": "http://127.0.0.1:1"}
    env.pop("OPENCLAW_CONFIG_PATH", None)
    done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return " ".join(line for line in done.stdout.splitlines() if "Removed" in line)


@pytest.mark.parametrize(
    "run",
    [
        _run_setup,
        pytest.param(
            _run_script, marks=pytest.mark.skipif(os.name == "nt", reason="a script for bash")
        ),
    ],
)
@pytest.mark.parametrize("header", ["claude-code", "my-own"])
def test_only_the_provider_of_the_old_backend_goes(tmp_path, monkeypatch, run, header):
    """TokenPak wrote this provider up to 1.36.1. The proxy now answers 410 to it."""
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)
    path = tmp_path / ".openclaw" / "openclaw.json"
    _write_stub_config(path)
    config = json.loads(path.read_text())
    models = config["models"]["providers"]["anthropic"]["models"]
    config["models"]["providers"][OLD] = {
        "baseUrl": "http://localhost:8766",
        "api": "anthropic-messages",
        "headers": {"X-TokenPak-Backend": header},
        "models": models,
    }
    config["auth"] = {
        "profiles": {f"{OLD}:manual": {"provider": OLD}, "own:manual": {"provider": "own"}},
        "order": {OLD: [f"{OLD}:manual"], "own": ["own:manual"]},
    }
    used = {"primary": f"{OLD}/claude-opus-4-7"}
    allowed = {f"{OLD}/claude-opus-4-7": {}, "own/model": {"alias": "o"}}
    config["agents"] = {"defaults": {"model": used, "models": allowed}}
    path.write_text(json.dumps(config))
    sign_in = path.parent / "agents" / "one" / "agent" / "auth-profiles.json"
    sign_in.parent.mkdir(parents=True)
    sign_in.write_text(json.dumps({"profiles": {f"{OLD}:manual": {"provider": OLD, "token": "t"}}}))

    assert (OLD in run(path)) == (header == "claude-code")
    first = path.read_bytes()
    assert OLD not in run(path)  # The second time, nothing is left to remove.
    assert path.read_bytes() == first
    assert json.loads(sign_in.read_text())["profiles"][f"{OLD}:manual"]["token"] == "t"

    after = json.loads(path.read_text())
    defaults = after["agents"]["defaults"]
    kept = header != "claude-code"
    assert (OLD in after["models"]["providers"]) == kept
    assert (f"{OLD}:manual" in after["auth"]["profiles"]) == kept
    assert (OLD in after["auth"]["order"]) == kept
    assert (f"{OLD}/claude-opus-4-7" in defaults["models"]) == kept
    assert defaults["model"] == used  # Only the user can choose another model.
    assert defaults["models"]["own/model"] == {"alias": "o"}
    assert after["auth"]["profiles"]["own:manual"] == {"provider": "own"}


@pytest.mark.parametrize("config", [{}, {"models": {"providers": {}}}, {"agents": [], "auth": []}])
def test_a_configuration_without_the_old_provider(tmp_path, config):
    from tokenpak.sdk.openclaw import _remove_claude_code_provider

    assert _remove_claude_code_provider(dict(config)) is False


def test_the_commands_name_the_removed_provider(tmp_path, monkeypatch, capsys):
    result = {"configs": [{"path": "a.json", "providers_removed": [OLD]}]}
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr("tokenpak.sdk.openclaw.setup_openclaw", lambda **_options: result)
    monkeypatch.setattr("tokenpak.sdk.openclaw.detect_openclaw", lambda: True)
    install._setup_openclaw_if_present("http://127.0.0.1:1")
    assert f"-1 ({OLD}: choose another model)" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["tokenpak", "openclaw", "refresh-models"])
    with contextlib.suppress(SystemExit):
        main()
    output = capsys.readouterr().out
    assert f"Providers -   {OLD}" in output and "Choose another model" in output
    assert "No changes" not in output


@pytest.mark.skipif(os.name == "nt", reason="a script for bash")
@pytest.mark.parametrize("headers", [None, [], "text", 7])
def test_the_script_passes_over_damaged_headers(tmp_path, headers):
    path = tmp_path / ".openclaw" / "openclaw.json"
    _write_stub_config(path)
    config = json.loads(path.read_text())
    config["models"]["providers"][OLD] = {"baseUrl": "http://x", "headers": headers, "models": []}
    path.write_text(json.dumps(config))
    assert _run_script(path) == ""
    assert OLD in json.loads(path.read_text())["models"]["providers"]


@pytest.mark.skipif(os.name == "nt", reason="a script for bash")
def test_the_exclusive_mode_keeps_the_fallbacks_of_the_old_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_INJECT_EXCLUSIVE", "1")
    path = tmp_path / ".openclaw" / "openclaw.json"
    _write_stub_config(path)
    config = json.loads(path.read_text())
    used = {"primary": f"{OLD}/claude-opus-4-7", "fallbacks": ["anthropic/claude-opus-4-7"]}
    config["agents"] = {"defaults": {"model": used}}
    path.write_text(json.dumps(config))
    _run_script(path)
    assert json.loads(path.read_text())["agents"]["defaults"]["model"] == used
