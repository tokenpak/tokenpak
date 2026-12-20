# SPDX-License-Identifier: Apache-2.0
"""Tests for the settings that the companion MCP server gets from Codex.

``mcp_config`` stores some of them once. ``_mcp_env`` passes all of them at each launch.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak._python_spawn import python_module_command
from tokenpak.companion.codex import _mcp_env, mcp_config
from tokenpak.companion.config import CompanionConfig

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class _FakeCompleted:
    returncode = 0
    stdout = ""
    stderr = ""


def _capture_register_cmd(monkeypatch, env_vars=None):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeCompleted()

    monkeypatch.setattr(mcp_config, "_is_registered", lambda codex_home=None: False)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert mcp_config._register(env_vars) is True
    return captured["cmd"]


def test_register_spawn_uses_safe_path_mode_on_py311_plus(monkeypatch) -> None:
    """The registered server spawn must carry -P so a tokenpak/ directory in
    the user's cwd cannot shadow the installed package."""
    if sys.version_info < (3, 11):
        monkeypatch.setattr(sys, "version_info", (3, 11, 0, "final", 0))
    cmd = _capture_register_cmd(monkeypatch)
    exe_idx = cmd.index(sys.executable)
    assert cmd[exe_idx + 1] == "-P"
    assert cmd[exe_idx + 2 : exe_idx + 4] == ["-m", "tokenpak.companion.mcp.server"]


def test_register_spawn_omits_safe_path_flag_on_py310(monkeypatch) -> None:
    """-P does not exist on Python 3.10; tests/test_start_outside_project.py runs the command."""
    monkeypatch.setattr(sys, "version_info", (3, 10, 13, "final", 0))
    cmd = _capture_register_cmd(monkeypatch)
    assert "-P" not in cmd
    command = python_module_command("tokenpak.companion.mcp.server", version_info=(3, 10))
    assert cmd[cmd.index("--") + 1 :] == command


def test_register_env_vars_precede_separator(monkeypatch) -> None:
    """--env pairs must stay before the -- separator regardless of the
    safe-path flag."""
    cmd = _capture_register_cmd(monkeypatch, {"TOKENPAK_COMPANION_PROFILE": "lean"})
    sep = cmd.index("--")
    env_idx = cmd.index("--env")
    assert env_idx < sep
    assert cmd[env_idx + 1] == "TOKENPAK_COMPANION_PROFILE=lean"


def test_the_stored_settings_are_only_the_ones_that_differ_from_the_defaults(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_COMPANION_JOURNAL_DIR", raising=False)
    usual = CompanionConfig(journal_dir=tmp_path / "companion")
    assert mcp_config.get_env_vars(usual) == {}
    other = CompanionConfig(budget_daily_usd=5.0, profile="lean", journal_dir=tmp_path / "x")
    assert mcp_config.get_env_vars(other) == {
        "TOKENPAK_COMPANION_BUDGET": "5.0",
        "TOKENPAK_COMPANION_PROFILE": "lean",
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "x"),
    }


# -- The settings of one launch -------------------------------------------------

TABLE = f"mcp_servers.{mcp_config.SERVER_NAME}.env"
PROXY = "http://127.0.0.1:8123"


def passed(args=(), environ=None, **other) -> dict[str, str]:
    """What the options say to Codex, which reads the value of each one as TOML."""
    environ = {"TOKENPAK_PROXY_URL": PROXY} if environ is None else environ
    given = {
        "session_dir": Path("/run/launch-1"),
        "journal_dir": Path("/journal"),
        "profile": "balanced",
        "budget": 0.0,
        **other,
    }
    options = _mcp_env.options(list(args), environ, **given)
    assert options[::2] == ["-c"] * (len(options) // 2)
    found = {}
    for option in options[1::2]:
        key, _, value = option.partition("=")
        assert key.startswith(TABLE + ".")
        found[key[len(TABLE) + 1 :]] = tomllib.loads(f"x = {value}")["x"]
    return found


def test_every_launch_passes_the_settings_of_today() -> None:
    """Also the ones with the usual value: an older value can be stored for the server."""
    assert passed() == {
        "TOKENPAK_COMPANION_SESSION_DIR": str(Path("/run/launch-1")),
        "TOKENPAK_COMPANION_JOURNAL_DIR": os.path.abspath("/journal"),
        "TOKENPAK_COMPANION_PROFILE": "balanced",
        "TOKENPAK_COMPANION_BUDGET": "0",
        "TOKENPAK_PROXY_URL": PROXY,
    }


@pytest.mark.parametrize(
    "budget,text",
    [(5.0, "5.0"), (0.5, "0.5"), ("7", "7.0"), (0, "0"), (-1, "0"), ("", "0"), ("x", "0")]
    + [(float("nan"), "0"), ("nan", "0")],
)
def test_the_budget_is_always_there(budget, text) -> None:
    assert passed(budget=budget)["TOKENPAK_COMPANION_BUDGET"] == text


@pytest.mark.parametrize("profile,text", [("lean", "lean"), ("", "balanced"), (" ", "balanced")])
def test_the_profile_is_always_there(profile, text) -> None:
    assert passed(profile=profile)["TOKENPAK_COMPANION_PROFILE"] == text


def test_paths_do_not_depend_on_the_working_folder(monkeypatch, tmp_path) -> None:
    """Codex starts the server in the folder of ``--cd``."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    found = passed(environ={"TOKENPAK_HOME": "state"}, journal_dir=Path("~/journal"))
    assert found["TOKENPAK_HOME"] == str(tmp_path / "state")
    assert found["TOKENPAK_COMPANION_JOURNAL_DIR"] == str(tmp_path / "me" / "journal")


@pytest.mark.parametrize("home", [None, "", "  "])
def test_the_home_is_passed_only_if_the_user_chose_one(home) -> None:
    assert "TOKENPAK_HOME" not in passed(environ={} if home is None else {"TOKENPAK_HOME": home})


@pytest.mark.parametrize(
    "name",
    ["TOKENPAK_FOOTER_ITEMS", "TOKENPAK_FOOTER_PRESET", "TOKENPAK_CODEX_STATUSLINE"]
    + ["TOKENPAK_CACHE_TTL", "TOKENPAK_FORECAST_ROUTING", "TOKENPAK_PROXY_OFFLINE"],
)
def test_the_settings_of_the_footer(name) -> None:
    assert passed(environ={name: "a,b"})[name] == "a,b"
    assert name not in passed(environ={name: " "})


def test_nothing_else_of_the_environment_is_passed() -> None:
    secret = {"OPENAI_API_KEY": "x", "TOKENPAK_PROXY_KEY": "x", "TOKENPAK_COMPANION_STYLE": "lean"}
    assert passed(environ={**secret, "TOKENPAK_PROXY_URL": PROXY}) == passed()


@pytest.mark.parametrize(
    "url",
    ["http://me:pw" + "@proxy.test", "http://me" + "@proxy.test", "http://h.test?token=x"]
    + ["http://h.test#token=x", "http://[broken"],
)
def test_an_address_that_can_hold_a_secret_is_not_passed(url) -> None:
    found = _mcp_env.options(
        [],
        {"TOKENPAK_PROXY_URL": url},
        session_dir=Path("x"),
        journal_dir=Path("x"),
        profile="",
        budget=0,
    )
    assert found and not any("PROXY_URL" in option or "test" in option for option in found)


@pytest.mark.parametrize(
    "text", ["\u6771", "\U0001f600", 'a "b" \\ c', "C:\\new\\table", "a\nb\tc"]
)
def test_every_text_arrives_as_it_is(text) -> None:
    assert passed(session_dir=text)["TOKENPAK_COMPANION_SESSION_DIR"] == text


def test_a_path_that_is_not_utf8_does_not_stop_codex() -> None:
    usual = passed()
    del usual["TOKENPAK_COMPANION_SESSION_DIR"]
    assert passed(session_dir="/run/\udcff") == usual


BUDGET = "TOKENPAK_COMPANION_BUDGET"


@pytest.mark.parametrize(
    "args",
    [
        ["-c", f'{TABLE}.{BUDGET}="9"'],
        ["--config", f'{TABLE}.{BUDGET}="9"'],
        [f'--config={TABLE}.{BUDGET}="9"'],
        [f'-c{TABLE}.{BUDGET}="9"'],
        [f'-c={TABLE}.{BUDGET}="9"'],
        ["exec", "--json", "-c", f'{TABLE}.{BUDGET} = "9"', "hello"],
        ["-c", f"mcp_servers.'{mcp_config.SERVER_NAME}'.env.\"{BUDGET}\"=9"],
    ],
)
def test_a_setting_of_the_user_stays(args) -> None:
    usual = passed()
    del usual[BUDGET]
    assert passed(args) == usual


@pytest.mark.parametrize("table", [TABLE, TABLE.removesuffix(".env"), "mcp_servers"])
def test_a_whole_table_of_the_user_stays(table) -> None:
    assert passed(["-c", f'{table}={{A="1"}}']) == {}


@pytest.mark.parametrize(
    "args",
    [
        ["--", "-c", f'{TABLE}.{BUDGET}="9"'],
        ["-c"],
        ["-c", ""],
        ["-c", f'{TABLE}.{BUDGET}_2="9"'],
        ["-c", 'mcp_servers.other.env.A="1"'],
        ["-c", f'x="{TABLE}.{BUDGET}"'],
        ["--color", f"{TABLE}.{BUDGET}=9"],
        ["--cd", "-x"],
    ],
)
def test_other_arguments_change_nothing(args) -> None:
    assert passed(args) == passed()
