# SPDX-License-Identifier: Apache-2.0
"""Real setup output must work in the next CLI invocation."""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import socket
import subprocess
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

_PROXY_GET = cli._proxy_get
_SNAPSHOT = lifecycle.snapshot


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No case may reach a real proxy, such as one on this machine's 8766."""

    def refuse(self, address, *args):
        raise ConnectionRefusedError(f"no network in this test: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, *a: errno.ECONNREFUSED)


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

    def observe(port, **_options):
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


def test_start_needs_no_configuration(profile, monkeypatch):
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [8766]
    assert not profile.exists()


@pytest.mark.parametrize("command", ["setup", "config init", "home init"])
def test_start_accepts_each_configuration_that_a_command_writes(profile, monkeypatch, command):
    """No provider key is in any of them: the client has its own key or sign-in."""
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    if command == "setup":
        _setup()
    else:
        args = cli.build_parser().parse_args(command.split())
        assert not args.func(args)
    assert list(profile.parent.glob("config.*"))
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [19566 if command == "setup" else 8766]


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


@pytest.mark.parametrize("command", ["claude", "codex", "gemini"])
def test_a_client_does_not_get_the_saved_port_as_its_own_setting(profile, monkeypatch, command):
    """In the client it would win over a port that setup saves later."""
    _setup()
    seen = []
    monkeypatch.setattr(
        cli, "_main", lambda: seen.append((os.environ.get("TOKENPAK_PORT"), _endpoint()))
    )
    monkeypatch.setattr(sys, "argv", ["tokenpak", "--db", "x.db", command])
    cli.main()
    assert seen == [(None, "http://127.0.0.1:19566")]
    assert cli.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=19571)) == 0
    assert _endpoint() == "http://127.0.0.1:19571"


def _endpoint():
    from tokenpak.companion import _proxy_endpoint

    return _proxy_endpoint.proxy_base_url()


def test_no_reader_moves_the_configuration(profile, monkeypatch, tmp_path):
    other = tmp_path / ".tpk"
    other.mkdir(exist_ok=True)
    (other / "config.yaml").write_text("api_keys: {}\nport: 13001\n", encoding="utf-8")
    profile.parent.mkdir()
    legacy = profile.with_suffix(".json")
    legacy.write_text('{"api_keys": {}, "port": 10020}', encoding="utf-8")
    # No command moves the file of the older version only to read it.
    assert cli._proxy_base_url() == "http://127.0.0.1:10020"
    assert not profile.exists()
    assert legacy.read_text(encoding="utf-8") == '{"api_keys": {}, "port": 10020}'
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [10020]
    assert not profile.exists() and legacy.exists()
    monkeypatch.setenv("TOKENPAK_CONFIG", str(other / "config.yaml"))
    assert cli._proxy_base_url() == "http://127.0.0.1:13001"


def test_unreadable_legacy_json_does_not_hide_the_configuration(profile, monkeypatch, tmp_path):
    _write_config(tmp_path / ".tpk" / "config.yaml", 13001)
    profile.parent.mkdir()
    legacy = profile.with_suffix(".json")
    legacy.write_text("{not json", encoding="utf-8")
    assert cli._proxy_base_url() == "http://127.0.0.1:13001"
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == 0
    assert seen == [13001]
    assert legacy.read_text(encoding="utf-8") == "{not json"


def test_idle_gate_detects_busy_proxy_on_saved_port(profile, monkeypatch):
    from tokenpak.cli.commands import update_apply

    _setup()
    monkeypatch.setattr(
        lifecycle, "probe_health", lambda port, timeout: (port == 19566, {"in_flight_requests": 1})
    )
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: None)
    sample = update_apply.sample()
    assert update_apply._sample_busy(sample) == "1 request in flight (port 19566)"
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
    assert seen == ["http://localhost:19566"]
    monkeypatch.setattr(
        sys, "argv", ["tokenpak", "integrate", "--proxy-url", "http://127.0.0.1:18000"]
    )
    cli.main()
    assert seen[-1] == "http://127.0.0.1:18000"


# ── One saved-port lookup for every reader ───────────────────────────────────
#
# Each layout names where the saved configuration lives and the port that
# `tokenpak start` selects from it. Every reader must probe the same port.
_LAYOUTS = {
    # TOKENPAK_HOME unset: the default home.
    "home-unset": 19566,
    # TOKENPAK_HOME set to whitespace counts as unset.
    "home-blank": 19566,
    # TOKENPAK_HOME set to an empty directory: start reads ~/.tpk/config.yaml.
    "home-empty-dir": 19566,
    # TOKENPAK_HOME set to a directory that does not exist yet.
    "home-missing-dir": 19566,
    # TOKENPAK_HOME set with its own config: that config wins over ~/.tpk.
    "home-with-config": 19571,
    # Only the legacy ~/.tokenpak/config.yaml exists.
    "legacy-home": 19572,
    # TOKENPAK_HOME set to an empty directory, only the legacy config exists.
    "home-empty-legacy": 19572,
}


def _write_config(path, port):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"api_keys: {{}}\nproxy:\n  port: {port}\n", encoding="utf-8")


@pytest.fixture(params=sorted(_LAYOUTS))
def saved(request, monkeypatch, tmp_path):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (
        "TOKENPAK_HOME",
        "TOKENPAK_CONFIG",
        "TOKENPAK_PORT",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_USE_MONOLITH",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    name = request.param
    canonical, legacy, scoped = tmp_path / ".tpk", tmp_path / ".tokenpak", tmp_path / "scoped"
    if name in ("home-unset", "home-blank", "home-empty-dir", "home-missing-dir"):
        _write_config(canonical / "config.yaml", 19566)
    if name in ("legacy-home", "home-empty-legacy"):
        _write_config(legacy / "config.yaml", 19572)
    if name == "home-with-config":
        _write_config(canonical / "config.yaml", 19566)
        _write_config(scoped / "config.yaml", 19571)
    if name in ("home-empty-dir", "home-empty-legacy"):
        scoped.mkdir()
    if name == "home-blank":
        monkeypatch.setenv("TOKENPAK_HOME", "   ")
    elif name not in ("home-unset", "legacy-home"):
        monkeypatch.setenv("TOKENPAK_HOME", str(scoped))
    return _LAYOUTS[name]


def _refuse_urls(monkeypatch):
    import urllib.request

    asked = []

    def refuse(url, *args, **kwargs):
        asked.append(url if isinstance(url, str) else url.full_url)
        raise OSError("no proxy in this test")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    return asked


def _run_cli(monkeypatch, *argv):
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
    before = os.environ.get("TOKENPAK_PORT")
    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code in (None, 0), exc.code
    assert os.environ.get("TOKENPAK_PORT") == before


def _configs(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("config.*")
        if p.is_file()
    }


def test_start_serve_and_restart_select_the_saved_port(saved, monkeypatch):
    seen = _alive(monkeypatch)
    assert cli._resolve_serve_port(None) == saved
    assert cli.cmd_start(argparse.Namespace()) == 0
    monkeypatch.setattr(cli, "cmd_stop", lambda args: 0)
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    assert cli.cmd_restart(argparse.Namespace()) == 0
    assert seen == [saved, saved]


def test_status_probes_the_port_start_selects(saved, monkeypatch, tmp_path):
    from tokenpak.cli.commands import status as status_surface

    before = _configs(tmp_path)
    probed = []
    monkeypatch.setattr(status_surface, "run", lambda **kwargs: probed.append(kwargs["proxy_base"]))
    _run_cli(monkeypatch, "status")
    assert probed == [f"http://127.0.0.1:{saved}"]
    # The lookup reads only: no configuration is written, moved or migrated.
    assert _configs(tmp_path) == before


def test_doctor_probes_the_port_start_selects(saved, monkeypatch, capsys):
    from tokenpak.cli.commands import doctor

    asked = _refuse_urls(monkeypatch)
    assert doctor._proxy_port() == saved
    assert doctor.run_doctor(output_json=True) in (0, 1, 2)
    report = json.loads(capsys.readouterr().out)
    checks = {check["check"]: check for check in report["checks"]}
    assert f"port {saved}" in checks["proxy_health"]["message"]
    assert f"http://127.0.0.1:{saved}/health" in asked
    # Only update detection may ask 8766, where the service unit listens,
    # and only after the saved port did not answer.
    others = [url for url in asked if ":8766/" in url]
    assert others in ([], ["http://127.0.0.1:8766/health"])
    if others:
        assert asked.index(others[0]) == asked.index(f"http://127.0.0.1:{saved}/health") + 1
    # `doctor --claude-code` checks the same proxy when the client has no
    # base URL of its own.
    from tokenpak.cli.commands import doctor_claude_code

    asked.clear()
    assert doctor_claude_code._check_proxy_reachable()["status"] != "pass"
    assert asked == [f"http://127.0.0.1:{saved}/health"]


def test_idle_gate_samples_the_port_start_selects(saved, monkeypatch):
    from tokenpak.cli.commands import update_apply

    probed = []

    def probe(port, timeout):
        probed.append(port)
        return (False, {})

    monkeypatch.setattr(lifecycle, "probe_health", probe)
    assert update_apply._port() == saved
    assert not update_apply.sample()["up"]
    assert update_apply.busy_reason() is None
    # Update detection reads the running version from the same proxy.
    from tokenpak.core.runtime import update_pending

    assert update_pending._health_version(0.1) is None
    # Each probe asks the saved port first, then 8766, where the service unit
    # that `tokenpak install` writes listens.
    assert probed and set(probed[::2]) == {saved} and set(probed[1::2]) == {8766}


def test_the_clients_use_the_port_start_selects(saved):
    assert _endpoint() == f"http://127.0.0.1:{saved}"


def test_version_update_and_menu_ask_the_port_start_selects(saved, monkeypatch, capsys):
    from tokenpak.cli.commands import menu_status

    asked = _refuse_urls(monkeypatch)
    # `tokenpak update` decides whether to restart the proxy from this probe.
    assert "error" in cli._get_proxy_version()
    assert asked == [f"http://127.0.0.1:{saved}/health"]
    # The doctor lifecycle panel, `tokenpak menu` and `tokenpak --json`.
    assert menu_status._port() == saved
    _run_cli(monkeypatch, "version")
    capsys.readouterr()
    assert asked[1:] == [f"http://127.0.0.1:{saved}/health"]


@pytest.mark.parametrize("argv", [[], ["--no-tui"]])
def test_bare_overview_reads_the_saved_port_without_exporting_it(saved, monkeypatch, argv):
    asked = _refuse_urls(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
    environment = []

    def overview():
        # The menu starts doctor and other commands from here; they must not
        # see the saved port as a TOKENPAK_PORT setting.
        environment.append(os.environ.get("TOKENPAK_PORT"))
        assert cli._fetch_proxy_uptime() == "unknown"

    monkeypatch.setattr(cli, "_main", overview)
    cli.main()
    assert environment == [None]
    assert asked == [f"http://127.0.0.1:{saved}/health"]


def test_cost_live_session_reads_the_port_start_selects(saved, monkeypatch, capsys):
    asked = _refuse_urls(monkeypatch)
    _run_cli(monkeypatch, "cost", "--json")
    assert json.loads(capsys.readouterr().out)["live_session"] is None
    stats = [url for url in asked if url.endswith("/stats")]
    assert stats == [f"http://127.0.0.1:{saved}/stats"]


@pytest.mark.parametrize("reader", ["start", "status", "doctor", "idle", "cost"])
def test_explicit_port_overrides_the_saved_port(saved, monkeypatch, capsys, reader):
    from tokenpak.cli.commands import doctor, update_apply
    from tokenpak.cli.commands import status as status_surface

    monkeypatch.setenv("TOKENPAK_PORT", "19580")
    asked = _refuse_urls(monkeypatch)
    if reader == "start":
        seen = _alive(monkeypatch)
        assert cli.cmd_start(argparse.Namespace()) == 0
        assert cli.cmd_start(argparse.Namespace(port=19581)) == 0
        assert seen == [19580, 19581]
        assert cli._resolve_serve_port(19582) == 19582
    elif reader == "status":
        probed = []
        monkeypatch.setattr(
            status_surface, "run", lambda **kwargs: probed.append(kwargs["proxy_base"])
        )
        monkeypatch.setattr(sys, "argv", ["tokenpak", "status"])
        monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
        cli.main()
        assert probed == ["http://127.0.0.1:19580"]
    elif reader == "doctor":
        assert doctor._proxy_port() == 19580
        doctor.run_doctor(output_json=True)
        assert "http://127.0.0.1:19580/health" in asked
    elif reader == "idle":
        assert update_apply._port() == 19580
    else:
        monkeypatch.setattr(sys, "argv", ["tokenpak", "cost", "--json"])
        monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
        cli.main()
        assert [u for u in asked if u.endswith("/stats")] == ["http://127.0.0.1:19580/stats"]
    capsys.readouterr()
    assert os.environ["TOKENPAK_PORT"] == "19580"


@pytest.mark.parametrize("reader", ["status", "cost"])
def test_explicit_proxy_url_overrides_the_saved_port(saved, monkeypatch, capsys, reader):
    from tokenpak.cli.commands import status as status_surface

    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:19583/")
    asked = _refuse_urls(monkeypatch)
    probed = []
    monkeypatch.setattr(status_surface, "run", lambda **kwargs: probed.append(kwargs["proxy_base"]))
    _run_cli(monkeypatch, reader, *(["--json"] if reader == "cost" else []))
    capsys.readouterr()
    if reader == "status":
        assert probed == ["http://127.0.0.1:19583"]
    else:
        assert [u for u in asked if u.endswith("/stats")] == ["http://127.0.0.1:19583/stats"]


_MALFORMED_PORTS = {
    "zero": "0",
    "negative": "-1",
    "too-large": "65536",
    "huge": "1" + "0" * 400,
    "fraction": "1.5",
    "integral-float": "19566.0",
    "nan": ".nan",
    "infinity": ".inf",
    "negative-infinity": "-.inf",
    "boolean": "true",
    "text": "abc",
    "empty-text": '""',
    "list": "[19566]",
    "mapping": "{value: 19566}",
}


def _readers_port(monkeypatch):
    """The port that status, doctor, the idle check and cost would probe."""
    from tokenpak.cli.commands import dashboard, doctor, update_apply

    # `tokenpak status` probes this base URL.
    status_port = cli._proxy_base_url().rsplit(":", 1)[1]
    asked = _refuse_urls(monkeypatch)
    monkeypatch.setattr(cli, "_proxy_get", _PROXY_GET)
    assert cli._proxy_get("/stats") is None
    (cost_url,) = asked
    from tokenpak.core.runtime import update_pending

    probed = []
    monkeypatch.setattr(
        lifecycle, "probe_health", lambda port, timeout: probed.append(port) or (False, {})
    )
    update_pending._health_version(0.1)
    update_port = probed[0]
    from tokenpak.cli.commands import menu_status

    asked.clear()
    cli._get_proxy_version()
    (version_url,) = asked
    # `tokenpak test` detection, `tokenpak optimize` and the companion tools.
    import httpx

    from tokenpak.cli.commands import optimize
    from tokenpak.cli.commands import test as test_cmd
    from tokenpak.companion.mcp import tools

    detected = []

    def get(url, *args, **kwargs):
        detected.append(url)
        raise httpx.ConnectError("no proxy in this test")

    monkeypatch.setattr(test_cmd, "_proxy_detection_cache", None)
    monkeypatch.setattr(test_cmd.httpx, "get", get)
    test_cmd._detect_proxy()
    asked.clear()
    optimize._proxy_get("/stats")
    (optimize_url,) = asked
    from tokenpak.prove.adapter import ArmConfig

    arm = ArmConfig(name="a", platform="proxy", provider="anthropic", model="m").resolve()
    return {
        "prove": int(arm.base_url.rsplit(":", 1)[1]),
        "snapshot": _SNAPSHOT(probe=False).port,
        "status": int(status_port),
        "dashboard": dashboard._proxy_port(),
        "menu": menu_status._port(),
        "version": int(version_url.rsplit(":", 1)[1].split("/")[0]),
        "doctor": doctor._proxy_port(),
        "idle": update_apply._port(),
        "update": update_port,
        "cost": int(cost_url.rsplit(":", 1)[1].split("/")[0]),
        "test": int(detected[0].rsplit(":", 1)[1].split("/")[0]),
        "optimize": int(optimize_url.rsplit(":", 1)[1].split("/")[0]),
        "companion": int(tools._proxy_base_url().rsplit(":", 1)[1]),
    }


@pytest.mark.parametrize("key", ["port", "proxy.port"])
@pytest.mark.parametrize("value", sorted(_MALFORMED_PORTS))
def test_malformed_saved_port_stops_launches_and_readers_keep_the_default(
    profile, monkeypatch, capsys, key, value
):
    raw = _MALFORMED_PORTS[value]
    profile.parent.mkdir()
    line = f"port: {raw}\n" if key == "port" else f"proxy:\n  port: {raw}\n"
    profile.write_text("api_keys: {}\n" + line, encoding="utf-8")
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == EXIT_NOT_CONFIGURED
    assert not seen
    assert "Configured proxy port" in capsys.readouterr().err
    with pytest.raises(ValueError, match="Configured proxy port"):
        cli._resolve_serve_port(None)
    # Stop without a PID only reports on the port, so it keeps the default.
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (None, None))
    stopped = []
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port, *a: stopped.append(port) or False)
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert stopped == [8766]
    # Explicit overrides still win over the bad saved value.
    assert cli._resolve_serve_port(19584) == 19584
    monkeypatch.setenv("TOKENPAK_PORT", "19585")
    assert cli._resolve_serve_port(None) == 19585
    monkeypatch.delenv("TOKENPAK_PORT")
    assert set(_readers_port(monkeypatch).values()) == {8766}


@pytest.mark.parametrize(
    "text, port",
    [
        ("api_keys: {}\n", 8766),
        ("api_keys: {}\nport: null\nproxy:\n  port: 19566\n", 19566),
        ("api_keys: {}\nport: '19566'\n", 19566),
        ("api_keys: {}\nproxy: 19566\n", 8766),
        ("api_keys: {}\nproxy: []\n", 8766),
        ("", 8766),
    ],
    ids=[
        "missing",
        "null-top-level",
        "digits-text",
        "scalar-proxy",
        "empty-proxy",
        "empty",
    ],
)
def test_saved_port_shapes_match_start(profile, monkeypatch, text, port):
    profile.parent.mkdir()
    profile.write_text(text, encoding="utf-8")
    assert cli._resolve_serve_port(None) == port
    assert set(_readers_port(monkeypatch).values()) == {port}


@pytest.mark.parametrize("text", ["proxy: [\n", "- port\n", "port:19566\n", "1: x\n"])
def test_unparseable_saved_config_stops_launches_and_readers_keep_the_default(
    profile, monkeypatch, capsys, text
):
    profile.parent.mkdir()
    profile.write_text(text, encoding="utf-8")
    seen = _alive(monkeypatch)
    assert cli.cmd_start(argparse.Namespace()) == EXIT_CORRUPT_STATE
    assert not seen
    with pytest.raises(ValueError, match="cannot be read"):
        cli._resolve_serve_port(None)
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (None, None))
    stopped = []
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port, *a: stopped.append(port) or False)
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert stopped == [8766]
    capsys.readouterr()
    assert set(_readers_port(monkeypatch).values()) == {8766}


@pytest.mark.parametrize("value", ["abc", "1.5", "1\udcff", "1" + "0" * 5000])
def test_non_integer_port_setting_keeps_readers_running(saved, monkeypatch, capsys, value):
    # Explicit settings win, so the readers do not fall back to the saved port;
    # they probe the default instead of failing, as doctor already does.
    try:
        monkeypatch.setenv("TOKENPAK_PORT", value)
    except (UnicodeEncodeError, ValueError):
        pytest.skip("this platform cannot hold the value in the environment")
    asked = _refuse_urls(monkeypatch)
    _run_cli(monkeypatch, "cost", "--json")
    assert json.loads(capsys.readouterr().out)["live_session"] is None
    assert [u for u in asked if u.endswith("/stats")] == ["http://127.0.0.1:8766/stats"]
    assert set(_readers_port(monkeypatch).values()) == {8766}


# ── Round two: the rest of the readers, the service port, routing ───────────
#
# test_proxy_port_main_parity.py holds the cases where these readers must
# answer as they did before the saved-port lookup.


@pytest.mark.parametrize("command", ["diagnose", "report", "check-alerts"])
def test_diagnose_report_and_alerts_probe_the_port_start_selects(
    saved, monkeypatch, capsys, command
):
    from urllib.parse import urlsplit

    from tokenpak.alerts import channels

    sent = []
    monkeypatch.setattr(channels, "dispatch", lambda *a, **kw: sent.append(a))
    asked = _refuse_urls(monkeypatch)
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", command])
    try:
        cli.main()
    except SystemExit as exc:
        # diagnose exits 1 when unhealthy, check-alerts when an alert fired.
        assert command != "report" and exc.code in (0, 1), exc.code
    capsys.readouterr()
    ports = {urlsplit(u).port for u in asked if urlsplit(u).hostname == "127.0.0.1"}
    assert ports == {saved}
    assert "TOKENPAK_PORT" not in os.environ


@pytest.mark.parametrize("command", ["diagnose", "report", "check-alerts", "dashboard --json"])
def test_the_reports_follow_an_explicit_proxy_url(saved, monkeypatch, capsys, command):
    from tokenpak.alerts import channels

    monkeypatch.setattr(channels, "dispatch", lambda *a, **kw: None)
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:19583")
    asked = _refuse_urls(monkeypatch)
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["tokenpak", *command.split()])
    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code in (None, 0, 1), exc.code
    capsys.readouterr()
    assert asked and all(url.startswith("http://127.0.0.1:19583/") for url in asked)


def test_diagnose_names_a_wrong_proxy_url(saved, monkeypatch):
    from tokenpak.cli import cli_diagnose

    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:abc")
    found = cli_diagnose._check_proxy(False, cli._proxy_base_url())
    assert found.severity == cli_diagnose.ERROR and "not a valid address" in found.message


@pytest.mark.parametrize("value", ["0", "70000"])
def test_integrate_does_not_write_an_impossible_port(saved, monkeypatch, capsys, value):
    from tokenpak.cli.commands import integrate

    monkeypatch.setenv("TOKENPAK_PORT", value)
    monkeypatch.setattr(integrate, "run_integrate", lambda args: pytest.fail(args.proxy_url))
    monkeypatch.setattr(sys, "argv", ["tokenpak", "integrate", "claude-code", "--apply"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    assert "TOKENPAK_PORT must be an integer port" in capsys.readouterr().err


def test_a_second_setup_keeps_the_saved_port(profile):
    _setup()
    assert cli.cmd_setup(argparse.Namespace(profile="aggressive", yes=True, port=None)) == 0
    assert lifecycle.snapshot(probe=False).port == 19566


_REFUSED_BY_THE_GUARD = {
    "unknown key": "spend_guard: {block_tokns: 5}\n",
    "no settings": "spend_guard: many\n",
}


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("text", _REFUSED_BY_THE_GUARD.values(), ids=list(_REFUSED_BY_THE_GUARD))
def test_start_refuses_settings_with_which_the_guard_refuses_every_request(
    profile, monkeypatch, capsys, text, restart
):
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

    profile.parent.mkdir()
    profile.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        _effective_config()
    monkeypatch.setattr(cli, "cmd_stop", lambda args: pytest.fail("the running proxy was stopped"))
    monkeypatch.setattr(lifecycle, "snapshot", lambda *a, **kw: pytest.fail("a start was tried"))
    assert cli._start_proxy(argparse.Namespace(), restart=restart) == EXIT_NOT_CONFIGURED
    told = capsys.readouterr().err
    assert "Could not validate" in told
    assert "spend_guard" in told


@pytest.mark.parametrize("text", _REFUSED_BY_THE_GUARD.values(), ids=list(_REFUSED_BY_THE_GUARD))
def test_start_refuses_them_also_without_the_guard(profile, monkeypatch, text):
    from tokenpak.proxy.spend_guard.policy import load_config

    profile.parent.mkdir()
    profile.write_text(text, encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    with pytest.raises(ValueError):  # This also stops each request.
        load_config()
    monkeypatch.setattr(lifecycle, "snapshot", lambda *a, **kw: pytest.fail("a start was tried"))
    assert cli._start_proxy(argparse.Namespace(), restart=False) == EXIT_NOT_CONFIGURED


def test_an_empty_file_does_not_hide_the_limits_of_the_older_home(profile, monkeypatch, tmp_path):
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config
    from tokenpak.proxy.spend_guard.policy import load_config

    monkeypatch.delenv("TOKENPAK_HOME")
    limits = "spend_guard: {reservations_enabled: true, rolling_caps_per_fleet_max_tokens_total: 1}"
    for name, text in ((".tokenpak", limits), (".tpk", "# empty\n")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    for guard in (_effective_config(), load_config()):
        assert guard.reservations_enabled
        assert guard.rolling_caps_per_fleet_max_tokens_total == 1
    seen = _alive(monkeypatch)
    assert cli._start_proxy(argparse.Namespace(), restart=False) == 0
    assert seen


def test_start_with_a_port_ignores_a_wrong_port_variable(profile, tmp_path):
    """The modules of the proxy load with a wrong TOKENPAK_PORT, and `--port` wins."""
    code = (
        "import tokenpak.proxy.config as c, tokenpak.proxy.proxy_watchdog as w;"
        "import tokenpak._cli_core as cli;"
        "print(c.PROXY_PORT, w.PROXY_PORT, cli._resolve_serve_port(19567))"
    )
    env = {**os.environ, "TOKENPAK_PORT": "abc", "TOKENPAK_HOME": str(tmp_path)}
    ran = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert ran.stdout.split() == ["8766", "8766", "19567"], ran.stderr


def test_the_async_proxy_loads_with_a_wrong_port_variable(tmp_path):
    pytest.importorskip("starlette")
    code = "import tokenpak.proxy.server_async as a; print(a.PROXY_PORT)"
    env = {**os.environ, "TOKENPAK_PORT": "abc", "TOKENPAK_HOME": str(tmp_path)}
    ran = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert ran.stdout.split() == ["8766"], ran.stderr


@pytest.mark.parametrize("text", ["port: [\n", "proxy: {port: 70000}\n"])
def test_integrate_restores_a_client_without_a_usable_port(profile, monkeypatch, text):
    from tokenpak.cli.commands import integrate

    profile.parent.mkdir()
    profile.write_text(text, encoding="utf-8")
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    seen = []
    monkeypatch.setattr(integrate, "run_integrate", lambda args: seen.append(args.revert) or 0)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "integrate", "claude-code", "--revert"])
    try:
        cli.main()
    except SystemExit as stopped:
        assert not stopped.code
    assert seen == [True]


@pytest.mark.parametrize("command", ["config init", "home init", "setup"])
def test_the_guard_accepts_each_file_that_a_command_writes(profile, command):
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

    if command == "setup":
        _setup()
    else:
        args = cli.build_parser().parse_args(command.split())
        assert not args.func(args)
    assert _effective_config().enabled
    for path in profile.parent.glob("config.*"):
        path.read_bytes().decode("utf-8")


@pytest.mark.parametrize("field", ["log_dir", "cache_dir"])
def test_an_empty_folder_setting_does_not_stop_a_start(profile, monkeypatch, capsys, field):
    profile.parent.mkdir()
    seen = _alive(monkeypatch)
    for text in (f"{field}:\n", f'{field}: ""\n'):
        profile.write_text(text, encoding="utf-8")
        monkeypatch.setattr(config_loader, "_config", None)
        assert cli.cmd_start(argparse.Namespace()) == 0
    assert len(seen) == 2
    profile.write_text(f"{field}: [a]\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_config", None)
    assert cli.cmd_start(argparse.Namespace()) == EXIT_NOT_CONFIGURED
    assert field in capsys.readouterr().err


@pytest.mark.parametrize("name", ["TOKENPAK_PORT", "TOKENPAK_INJECT_TOP_K"])
def test_a_blank_number_in_the_environment_is_no_setting(profile, monkeypatch, name):
    monkeypatch.setenv(name, " ")
    assert config_loader.get_all()["port"] == 8766
    assert config_loader.get_all()["vault.inject_top_k"] == 5


def _service(monkeypatch, busy_ports, versions=None):
    """Answer /health on each port in *versions*; *busy_ports* have a request in flight."""
    from tokenpak.cli.commands import update_apply

    versions = versions or {}
    probed = []

    def probe(port, timeout):
        probed.append(port)
        up = port in busy_ports or port in versions
        body = {"in_flight_requests": 1} if port in busy_ports else {}
        if port in versions:
            body["version"] = versions[port]
        return (up, body if up else {})

    monkeypatch.setattr(lifecycle, "probe_health", probe)
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: 0)
    return probed


@pytest.mark.parametrize("busy", ["saved", "service"])
def test_idle_gate_checks_the_saved_port_and_the_service_port(saved, monkeypatch, busy):
    from tokenpak.cli.commands import update_apply

    _service(monkeypatch, {saved if busy == "saved" else 8766})
    port = saved if busy == "saved" else 8766
    expected = f"1 request in flight (port {port})"
    assert update_apply._sample_busy(update_apply.sample()) == expected
    reason, _last = update_apply.idle_gate(interval=0, sleeper=lambda _s: None)
    assert reason == expected


def test_idle_gate_counts_a_shared_daemon_once(profile, monkeypatch):
    from tokenpak.cli.commands import update_apply

    _setup()
    monkeypatch.setattr(
        lifecycle, "probe_health", lambda port, timeout: (True, {"requests_total": 1})
    )
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port, 19999])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: int(port == 19999))
    obs = update_apply.sample()
    assert obs["inbound"] == {19566: 0, 19999: 1}
    assert obs["also"][0]["inbound"] == {8766: 0}
    assert update_apply._sample_busy(obs) == "1 client is connected to TokenPak (port 19566)"


def test_idle_gate_reports_a_restart_on_the_service_port(profile, monkeypatch):
    from tokenpak.cli.commands import update_apply

    _setup()
    pids = iter([1, 2])
    monkeypatch.setattr(
        lifecycle,
        "probe_health",
        lambda port, timeout: (port == 8766, {"pid": next(pids)} if port == 8766 else {}),
    )
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: 0)
    reason, _last = update_apply.idle_gate(interval=0, sleeper=lambda _s: None)
    assert reason == "the proxy process changed during the check"


def test_update_detection_prefers_the_saved_port(saved, monkeypatch):
    from tokenpak.core.runtime import update_pending

    probed = _service(monkeypatch, set(), {saved: "1.2.4", 8766: "1.2.3"})
    assert update_pending._health_version(0.1) == "1.2.4"
    assert probed == [saved]


@pytest.mark.parametrize("spelling", ["localhost", "127.0.0.1"])
def test_routing_accepts_both_loopback_spellings(profile, monkeypatch, tmp_path, spelling):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    env = {"ANTHROPIC_BASE_URL": f"http://{spelling}:19566"}
    settings.write_text(json.dumps({"env": env}), encoding="utf-8")
    for var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_API_URL"):
        monkeypatch.delenv(var, raising=False)
    assert lifecycle._client_routed(19566) is True
    assert lifecycle._client_routed(8766) is False


@pytest.mark.parametrize(
    ("address", "routed"),
    [
        ("http://localhost:3000", True),
        ("http://localhost:3000/", True),
        ("http://localhost:3000/v1", True),
        (" http://LOCALHOST:3000 ", True),
        ("http://localhost:30001", False),
        ("http://127.0.0.1:30001/v1", False),
        ("http://localhost:13000", False),
        ("http://localhost:8766/?next=http://localhost:3000", False),
        ("http://localhost:3000@example.com", False),
        ("http://127.0.0.2:3000", sys.platform != "darwin"),
        ("http://192.0.2.7:3000", False),
        ("http://[2001:db8::7]:3000", False),
        ("http://gateway.example:3000/v1", False),
        ("https://localhost:3000", False),
        ("http://localhost:99999", False),
        ("http://[::1", False),
        ("http://localhost", False),
        ("", False),
        (3000, False),
        (None, False),
        (["http://localhost:3000"], False),
    ],
)
def test_routing_compares_the_whole_port(profile, monkeypatch, tmp_path, address, routed):
    for var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_API_URL"):
        monkeypatch.delenv(var, raising=False)
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    env = {"OTHER": "x", "ANTHROPIC_BASE_URL": address}
    settings.write_text(json.dumps({"env": env}), encoding="utf-8")
    assert lifecycle._client_routed(3000) is routed
    settings.unlink()
    if isinstance(address, str):
        monkeypatch.setenv("OPENAI_BASE_URL", address)
        assert lifecycle._client_routed(3000) is routed


def test_integration_on_the_saved_port_counts_as_routed(saved, monkeypatch, tmp_path, capsys):
    _refuse_urls(monkeypatch)
    _run_cli(monkeypatch, "integrate", "claude-code", "--apply")
    capsys.readouterr()
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["env"]["ANTHROPIC_BASE_URL"] == f"http://localhost:{saved}"
    assert lifecycle.snapshot(saved, probe=False).routed is True


def test_nested_port_is_read_and_a_malformed_one_warned_once(profile, capsys):
    profile.parent.mkdir()
    profile.write_text("api_keys: {}\nproxy:\n  port: '19566'\n", encoding="utf-8")
    assert config_loader.get("port", 8766, "TOKENPAK_PORT", int) == 19566
    profile.write_text("api_keys: {}\nproxy:\n  port: abc\n", encoding="utf-8")
    config_loader._config = None
    config_loader._warned_nested_ports.discard("'abc'")
    assert config_loader.get("port", 8766, "TOKENPAK_PORT", int) == 8766
    assert config_loader.get_all()["port"] == 8766
    err = capsys.readouterr().err
    assert err.count("ignoring proxy.port 'abc'") == 1


def test_version_and_update_ask_the_local_proxy_despite_a_proxy_url(
    saved, monkeypatch, capsys, tmp_path
):
    import subprocess

    from tokenpak.core.runtime import _installation, update_pending

    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://192.0.2.10:9999")
    asked = _refuse_urls(monkeypatch)
    assert "error" in cli._get_proxy_version()
    assert asked == [f"http://127.0.0.1:{saved}/health"]

    # The local proxy is up: update restarts it.
    monkeypatch.setattr(cli, "_get_proxy_version", lambda: {"version": "1.0.0"})
    monkeypatch.setattr(update_pending, "detect", lambda **kw: update_pending.PendingUpdate())
    monkeypatch.setattr(cli, "_fetch_latest_pypi_version", lambda timeout=5: "999.0.0")
    monkeypatch.setattr(cli, "_pip_upgrade_tokenpak", lambda *a, **kw: (True, "pip", ""))
    monkeypatch.setattr(cli, "_installed_version", lambda: "999.0.0")
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)
    monkeypatch.setattr(cli, "_write_update_cache", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_TOKENPAK_CFG", tmp_path / "absent.json")
    monkeypatch.setattr(cli, "_LOCK_FILE", tmp_path / "lock.json")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: started.append(a[0]))
    args = argparse.Namespace(check=False, force=False, core_only=False, dry_run=False)
    cli.cmd_update(args)
    capsys.readouterr()
    assert started and started[0][-1] == "restart"


@pytest.mark.parametrize(
    "environment, port",
    [
        ({}, None),
        ({"TOKENPAK_PORT": " "}, None),
        ({"TOKENPAK_PORT": "19567"}, 19567),
        ({"TOKENPAK_PORT": "0"}, 0),
    ],
)
def test_the_proxy_program_uses_the_saved_port(saved, monkeypatch, environment, port):
    from tokenpak.proxy import server

    monkeypatch.setattr(sys, "argv", ["tokenpak.proxy"])
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    class Started(Exception):
        pass

    def proxy(*, host, port):
        raise Started(port)

    monkeypatch.setattr(server, "ProxyServer", proxy)
    with monkeypatch.context() as patch, pytest.raises(Started) as started:
        patch.setattr(os, "environ", dict(os.environ))
        server.main()
    assert started.value.args == (saved if port is None else port,)


def test_the_proxy_program_refuses_a_bad_saved_port(profile, monkeypatch, capsys):
    from tokenpak.proxy import server

    profile.parent.mkdir()
    profile.write_text("proxy:\n  port: abc\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["tokenpak.proxy"])
    monkeypatch.setattr(server, "ProxyServer", lambda **_: pytest.fail("started"))
    with monkeypatch.context() as patch, pytest.raises(SystemExit) as ended:
        patch.setattr(os, "environ", dict(os.environ))
        server.main()
    assert ended.value.code == 2
    assert "Configured proxy port must be an integer" in capsys.readouterr().err


def test_stop_without_pid_reports_on_the_saved_port(saved, monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (None, None))
    asked = []
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port, *a: asked.append(port) or True)
    assert cli.cmd_stop(argparse.Namespace()) == 0
    assert asked == [saved]
    assert f"listening on port {saved}" in capsys.readouterr().out
