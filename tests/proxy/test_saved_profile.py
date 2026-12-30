# SPDX-License-Identifier: Apache-2.0
"""The proxy uses the profile that ``tokenpak setup`` saved."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests._profile_env import isolated_profile
from tokenpak import _cli_core
from tokenpak.core.profiles import PROFILES
from tokenpak.proxy.config import _PROFILE_PRESETS, _SAVED_PROFILE_SETTINGS

ROOT = Path(__file__).resolve().parents[2]

# What the running proxy uses, each from the place where it reads it. The
# server starts no listener: the probe ends where ``main`` makes it.
PROBE = """
import json, os, sys
from types import SimpleNamespace
from tokenpak.proxy import app_endpoints, config, server

class Server(server.ProxyServer):
    def __init__(self, **options):
        super().__init__(**options)
        from tokenpak.proxy import capsule_integration, vault_bridge
        app_endpoints._send_json = lambda _handler, _status, payload: page.update(payload)
        page = {}
        app_endpoints._handle_session_info_get(SimpleNamespace(server=SimpleNamespace()))
        print("PROBE" + json.dumps({
            "profile": config.ACTIVE_PROFILE,
            "page": [page["profile"], page["mode"]],
            "mode": self.compilation_mode,
            "capsules": capsule_integration._is_capsule_enabled(),
            "vault_capsules": vault_bridge.ENABLE_CAPSULE_BUILDER,
            "skeleton": vault_bridge.SKELETON_ENABLED,
            "constants": {name: getattr(config, name) for name in CONSTANTS},
            "origin": config.setting_origin("TOKENPAK_MODE"),
        }))
        raise SystemExit(0)

CONSTANTS = [
    "BUDGET_CONTROLLER_ENABLED", "COMPACT_THRESHOLD_TOKENS", "COMPILATION_MODE",
    "ENABLE_CAPSULE_BUILDER", "ROUTER_ENABLED", "SHADOW_ENABLED", "SKELETON_ENABLED",
    "STABLE_CACHE_CONTROL_AUTO", "TRACE_ENABLED",
]
server.ProxyServer = Server
config.apply_profile_to_environ()  # As ``python -m tokenpak.proxy`` does.
server.main()
"""


def start(home: Path, *options: str, saved: object = None, **variables: str) -> dict:
    """Start the proxy program with *saved* as its configuration and return what it uses."""
    folder = home / ".tpk"
    folder.mkdir(exist_ok=True)
    if saved is not None:
        text = saved if isinstance(saved, str) else yaml.safe_dump(saved)
        (folder / "config.yaml").write_text(text, encoding="utf-8")
    env = {**isolated_profile(home), "TOKENPAK_HOME": str(folder), "PYTHONUTF8": "1", **variables}
    done = subprocess.run(
        [sys.executable, "-c", PROBE, "--port", "1", *options],
        capture_output=True,
        encoding="utf-8",
        cwd=ROOT,
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    banner, _, answer = done.stdout.partition("PROBE")
    found = json.loads(answer)
    assert found["page"] == [found["profile"], found["mode"]]
    assert f"Profile:    {found['profile']}\n" in banner
    assert f"Mode:       {found['mode']} — " in banner and "— ?" not in banner
    found["warnings"] = done.stderr
    return found


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_setup_saves_the_profile_that_the_proxy_uses(tmp_path, monkeypatch, name):
    for variable in ("TOKENPAK_PROFILE", "TOKENPAK_PORT", "TOKENPAK_CONFIG"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    args = _cli_core.build_parser().parse_args(["setup", "--profile", name, "--yes"])
    assert _cli_core.cmd_setup(args) == 0
    saved = yaml.safe_load((tmp_path / ".tpk" / "config.yaml").read_text(encoding="utf-8"))
    assert saved["profile"] == name
    assert "modules" not in saved, "nothing reads these switches"

    found = start(tmp_path)
    assert found["profile"] == name
    assert found["mode"] == _PROFILE_PRESETS[name]["TOKENPAK_MODE"]
    assert found["capsules"] is found["vault_capsules"] is (name == "aggressive")
    assert found["skeleton"] is (name != "minimal")
    assert found["origin"] == "profile"


@pytest.mark.parametrize("name", list(_PROFILE_PRESETS))
def test_the_option_of_the_proxy_program_works_as_the_variable(tmp_path, name):
    """``--profile`` comes after the import of the configuration and after a first profile."""
    by_option = start(tmp_path, "--profile", name, saved={"profile": "aggressive"})
    by_variable = start(tmp_path, saved={"profile": "aggressive"}, TOKENPAK_PROFILE=name)
    assert by_option == by_variable
    assert by_option["profile"] == name


@pytest.mark.parametrize(
    "saved, variable, expected",
    [
        ({"profile": "aggressive"}, {"TOKENPAK_PROFILE": "agentic"}, "agentic"),
        ({"profile": "aggressive"}, {"TOKENPAK_PROFILE": " "}, "aggressive"),
        ({"profile": " Aggressive "}, {}, "aggressive"),
        ({"profile": None}, {}, "balanced"),
        ({"profile": ""}, {}, "balanced"),
        ({"profile": ["aggressive"]}, {}, "balanced"),
        ({"profile": {"name": "aggressive"}}, {}, "balanced"),
        ({}, {}, "balanced"),
        ("- a list\n", {}, "balanced"),
        (None, {}, "balanced"),
    ],
)
def test_which_profile_applies(tmp_path, saved, variable, expected):
    assert start(tmp_path, saved=saved, **variable)["profile"] == expected


@pytest.mark.parametrize("saved, variable", [("turbo", {}), (3, {}), ("safe", {"a": "turbo"})])
def test_an_unknown_profile_gives_a_warning_and_no_settings(tmp_path, saved, variable):
    variables = {"TOKENPAK_PROFILE": value for value in variable.values()}
    found = start(tmp_path, saved={"profile": saved}, **variables)
    assert found["profile"] == "custom"
    assert found["mode"] == "hybrid"
    assert (
        "Unknown profile in " + ("TOKENPAK_PROFILE" if variable else "saved profile")
        in (found["warnings"])
    )


def test_a_saved_setting_goes_before_the_profile(tmp_path):
    saved = {"profile": "aggressive", "mode": "strict", "features": {"capsule_builder": False}}
    found = start(tmp_path, saved=saved)
    assert (found["mode"], found["capsules"], found["vault_capsules"]) == ("strict", False, False)
    assert found["constants"]["COMPILATION_MODE"] == "strict"
    assert found["origin"] == "config"

    saved = {"capsule_builder": {"enabled": True}, "mode": "Transparent"}
    found = start(tmp_path, saved=saved, TOKENPAK_MODE="hybrid")
    assert (found["mode"], found["capsules"]) == ("hybrid", True)
    assert found["origin"] == "env"
    assert start(tmp_path, saved=saved)["mode"] == "transparent"


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
def test_a_chosen_profile_goes_before_the_file(tmp_path):
    """``tokenpak config init`` writes a value for each setting. ``serve --profile`` must still work."""
    from tokenpak.core.config_loader import generate_default_yaml

    template = generate_default_yaml()
    assert (start(tmp_path, saved=template)["mode"]) == "hybrid"
    for name in _PROFILE_PRESETS:
        chosen = start(tmp_path, saved=template, TOKENPAK_PROFILE=name)
        (tmp_path / ".tpk" / "config.yaml").unlink()
        assert chosen == start(tmp_path, TOKENPAK_PROFILE=name)
        assert chosen["origin"] == "profile"
    found = start(tmp_path, "--profile", "aggressive", saved=template, TOKENPAK_MODE="strict")
    assert (found["mode"], found["capsules"], found["origin"]) == ("strict", True, "env")


def test_there_is_one_set_of_names():
    parser = _cli_core.build_parser()
    for name in _PROFILE_PRESETS:
        assert parser.parse_args(["serve", "--profile", name]).profile == name
    assert set(PROFILES) <= set(_PROFILE_PRESETS)
    for preset in _PROFILE_PRESETS.values():
        assert set(preset) <= set(_SAVED_PROFILE_SETTINGS)
