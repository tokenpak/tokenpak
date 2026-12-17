# SPDX-License-Identifier: Apache-2.0
"""Real setup output must work in the next CLI invocation."""

from __future__ import annotations

import argparse
import os
import sys
from types import SimpleNamespace

import pytest

from tokenpak import _cli_core as cli
from tokenpak.cli.exit_codes import (
    EXIT_CORRUPT_STATE,
    EXIT_NOT_CONFIGURED,
    EXIT_RUNTIME_UNAVAILABLE,
)
from tokenpak.core import config_loader
from tokenpak.core.runtime import lifecycle


@pytest.fixture
def profile(monkeypatch, tmp_path):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (
        "TOKENPAK_CONFIG",
        "TOKENPAK_PORT",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_USE_MONOLITH",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "profile"
    monkeypatch.setenv("TOKENPAK_HOME", str(root))
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    return root / "config.yaml"


def _setup():
    assert cli.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=19566)) == 0


def _alive(monkeypatch):
    seen = []

    def observe(port):
        seen.append(port)
        return SimpleNamespace(running=True, health_payload={})

    monkeypatch.setattr(lifecycle, "snapshot", observe)
    monkeypatch.setattr(cli, "_proxy_get", lambda *_a, **_kw: {})
    return seen


def test_start_and_serve_respect_setup_and_overrides(profile, monkeypatch):
    _setup()
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [19566]
    assert cli._resolve_serve_port(None) == 19566
    monkeypatch.setenv("TOKENPAK_PORT", "19567")
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert cli.cmd_start(argparse.Namespace(port=19568)) == 0
    assert seen == [19566, 19567, 19568]


def test_legacy_top_level_port_takes_precedence(profile, monkeypatch):
    profile.parent.mkdir()
    profile.write_text("api_keys: {}\nport: 19567\nproxy:\n  port: 19566\n", encoding="utf8")
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [19567]
    assert cli._resolve_serve_port(None) == 19567


def test_empty_profile_guides_to_setup_without_dummy_keys(profile, capsys):
    assert cli.cmd_start(argparse.Namespace()) == EXIT_NOT_CONFIGURED
    out = capsys.readouterr().err
    assert "tokenpak setup --profile balanced" in out
    assert "tokenpak serve" in out
    assert "placeholder" not in out and "sk-" not in out
    assert not profile.exists()


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_invalid_setup_port_cannot_overwrite_the_file(profile, port):
    _setup()
    original = profile.read_bytes()
    assert cli.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=port)) == 2
    assert profile.read_bytes() == original


@pytest.mark.parametrize("port", ["not-a-port", "65536", "-2", "0"])
def test_invalid_port_does_not_probe_a_fallback_listener(profile, monkeypatch, port, capsys):
    _setup()
    seen = _alive(monkeypatch)
    monkeypatch.setenv("TOKENPAK_PORT", port)
    assert cli.cmd_start(argparse.Namespace()) != 0
    assert not seen
    assert "TOKENPAK_PORT" in capsys.readouterr().err


def test_restart_validates_config_before_stopping(profile, monkeypatch):
    profile.parent.mkdir()
    profile.write_text("proxy: [\n", encoding="utf8")
    monkeypatch.setattr(cli, "cmd_stop", lambda args: pytest.fail("stopped before validation"))
    assert cli.cmd_restart(argparse.Namespace()) == EXIT_CORRUPT_STATE


def test_restart_propagates_failed_stop(profile, monkeypatch):
    _setup()
    seen = _alive(monkeypatch)
    monkeypatch.setattr(cli, "cmd_stop", lambda args: EXIT_RUNTIME_UNAVAILABLE)
    assert cli.cmd_restart(argparse.Namespace()) == EXIT_RUNTIME_UNAVAILABLE
    assert not seen


def test_restart_propagates_failed_boot(profile, monkeypatch):
    _setup()
    monkeypatch.setattr(cli, "cmd_stop", lambda args: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        lifecycle,
        "snapshot",
        lambda port: SimpleNamespace(
            running=False, health_ok=False, pid_alive=False, foreign_listener=True
        ),
    )
    assert cli.cmd_restart(argparse.Namespace()) == EXIT_RUNTIME_UNAVAILABLE


def test_status_targets_saved_port_without_migrating_or_leaking_settings(profile, monkeypatch):
    _setup()
    seen = []

    def show(*args, **kwargs):
        seen.append(cli._proxy_base_url())

    monkeypatch.setattr(cli, "cmd_status", show)
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "status", "--json"])
    cli.main()
    assert seen == ["http://127.0.0.1:19566"]
    assert "TOKENPAK_PORT" not in os.environ
    monkeypatch.setenv("TOKENPAK_PORT", "19569")
    cli.main()
    assert seen[-1] == "http://127.0.0.1:19569"
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:19570/")
    cli.main()
    assert seen[-1] == "http://127.0.0.1:19570"
    assert os.environ["TOKENPAK_PORT"] == "19569"


@pytest.mark.parametrize(
    "command", ["stats", "status", "watch", "claude", "codex", "dashboard", "--no-tui"]
)
def test_command_scope_restores_environment_on_exit(profile, monkeypatch, command):
    from tokenpak.cli._proxy_port import saved_proxy_port

    _setup()
    monkeypatch.setenv("TOKENPAK_PORT", "  ")
    with pytest.raises(SystemExit), saved_proxy_port([command]):
        assert os.environ["TOKENPAK_PORT"] == "19566"
        raise SystemExit(1)
    assert os.environ["TOKENPAK_PORT"] == "  "


def test_readers_never_migrate_config_or_use_another_scoped_home(profile, monkeypatch, tmp_path):
    from tokenpak.cli._proxy_port import saved_proxy_port

    other = tmp_path / ".tpk"
    other.mkdir(exist_ok=True)
    (other / "config.yaml").write_text("port: 13001", encoding="utf-8")
    profile.parent.mkdir()
    legacy = profile.with_suffix(".json")
    legacy.write_text('{"port": 10020}', encoding="utf-8")
    with saved_proxy_port(["stats"]):
        assert "TOKENPAK_PORT" not in os.environ
    assert not profile.exists()
    assert legacy.read_text(encoding="utf-8") == '{"port": 10020}'
    monkeypatch.setenv("TOKENPAK_CONFIG", str(other / "config.yaml"))
    with saved_proxy_port(["stats"]):
        assert os.environ["TOKENPAK_PORT"] == "13001"


def test_offline_stats_help_and_explicit_url_skip_configuration(profile, monkeypatch):
    from tokenpak.cli import _proxy_port

    monkeypatch.setattr(_proxy_port, "_saved_port", lambda: pytest.fail("unexpected config read"))
    for argv in (
        ["stats", "--local"],
        ["stats", "--db", "store.db"],
        ["stats", "--db=store.db"],
        ["status", "-h"],
        ["version", "--help"],
    ):
        with _proxy_port.saved_proxy_port(argv):
            assert "TOKENPAK_PORT" not in os.environ
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:12345")
    with _proxy_port.saved_proxy_port(["stats"]):
        assert "TOKENPAK_PORT" not in os.environ


def test_idle_gate_detects_busy_proxy_on_saved_port(profile, monkeypatch):
    from tokenpak.cli.commands import update_apply

    _setup()
    monkeypatch.setattr(
        lifecycle, "probe_health", lambda port, timeout: (port == 19566, {"in_flight_requests": 1})
    )
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: None)
    sample = update_apply.sample()
    assert update_apply._sample_busy(sample) == "1 request in flight"
    assert set(sample["inbound"]) == {19566}
    assert not update_apply.sample(port=19568)["up"]
    monkeypatch.setenv("TOKENPAK_PORT", "19567")
    assert not update_apply.sample()["up"]


def test_stop_without_pid_rejects_invalid_port(profile, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PORT", "65536")
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (None, None))
    assert cli.cmd_stop(argparse.Namespace()) == EXIT_NOT_CONFIGURED


def test_doctor_and_integration_instructions_follow_selection(profile, monkeypatch):
    from tokenpak.cli.commands import doctor, integrate

    _setup()
    assert doctor._proxy_port() == 19566
    assert doctor._selected_proxy_url() == "http://127.0.0.1:19566"
    assert "TOKENPAK_PORT" not in os.environ
    seen = []
    monkeypatch.setattr(integrate, "run_integrate", lambda args: seen.append(args.proxy_url))
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "integrate"])
    cli.main()
    assert seen == ["http://127.0.0.1:19566"]
    monkeypatch.setattr(
        sys, "argv", ["tokenpak", "integrate", "--proxy-url", "http://127.0.0.1:18000"]
    )
    cli.main()
    assert seen[-1] == "http://127.0.0.1:18000"
