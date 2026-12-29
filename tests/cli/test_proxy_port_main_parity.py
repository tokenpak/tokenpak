# SPDX-License-Identifier: Apache-2.0
"""Where the saved proxy port changes nothing, readers answer as before.

Every case here passes on the code before the saved-port lookup as well:
these are the results that the lookup must keep. The cases where the saved
port changes the answer are in ``test_setup_port_handoff.py``.
"""

from __future__ import annotations

import argparse
import errno
import importlib
import json
import socket
import subprocess
import sys
import urllib.request
from urllib.parse import urlsplit

import pytest

from tokenpak import _cli_core as cli
from tokenpak.core import config_loader
from tokenpak.core.runtime import _installation, lifecycle, update_pending

_REMOTE = "http://192.0.2.10:9999"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No case may reach a real proxy, such as one on this machine's 8766."""

    def refuse(self, address, *args):
        raise ConnectionRefusedError(f"no network in this test: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, *a: errno.ECONNREFUSED)


@pytest.fixture
def home(monkeypatch, tmp_path):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (
        "TOKENPAK_CONFIG",
        "TOKENPAK_PORT",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_USE_MONOLITH",
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "profile"
    monkeypatch.setenv("TOKENPAK_HOME", str(root))
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    monkeypatch.setattr(cli, "_maybe_prompt_for_update", lambda *a, **kw: None)
    return root / "config.yaml"


def _save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("api_keys: {}\n" + text, encoding="utf-8")


def _urls(monkeypatch, healthy=()):
    """Record every URL opened; answer /health only for the *healthy* bases."""
    asked = []

    class Answer:
        status = 200

        def read(self):
            return json.dumps({"status": "ok", "version": "9.9.9"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(url, *args, **kwargs):
        url = url if isinstance(url, str) else url.full_url
        asked.append(url)
        if any(url.startswith(base) for base in healthy):
            return Answer()
        raise OSError("no proxy in this test")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return None


def _is_local_default(url):
    parts = urlsplit(url)
    return parts.hostname in ("localhost", "127.0.0.1") and parts.port == 8766


# -- config_loader.get: a malformed proxy.port reads as the default ---------


@pytest.mark.parametrize("raw", ["abc", "0", "65536", "19566.0", ".nan", "true", "[]", "''"])
def test_malformed_nested_port_reads_as_the_default(home, monkeypatch, capsys, raw):
    _save(home, f"proxy:\n  port: {raw}\n")
    assert config_loader.get("port", 8766, "TOKENPAK_PORT", int) == 8766
    assert config_loader.get_all()["port"] == 8766
    assert _run(monkeypatch, "config", "show", "--json") in (None, 0)
    assert json.loads(capsys.readouterr().out)["port"] == 8766
    # An explicit --port still selects the port to serve on.
    assert cli._resolve_serve_port(19566) == 19566


# -- diagnose, report, check-alerts: the default port without a saved one ---


@pytest.mark.parametrize("command", ["diagnose", "report", "check-alerts"])
def test_unsaved_readers_probe_the_default_port(home, monkeypatch, capsys, command):
    from tokenpak.alerts import channels

    monkeypatch.setattr(channels, "dispatch", lambda *a, **kw: None)
    asked = _urls(monkeypatch)
    _run(monkeypatch, command)
    capsys.readouterr()
    proxy = [u for u in asked if urlsplit(u).hostname in ("localhost", "127.0.0.1")]
    assert proxy and all(_is_local_default(u) for u in proxy)


# -- test, optimize, companion: the default port, or TOKENPAK_PROXY_URL -----


@pytest.mark.parametrize("url", [None, _REMOTE])
def test_detection_and_rest_clients_keep_their_targets(home, monkeypatch, url):
    import httpx

    from tokenpak.cli.commands import optimize
    from tokenpak.cli.commands import test as test_cmd
    from tokenpak.companion.mcp import tools

    if url:
        monkeypatch.setenv("TOKENPAK_PROXY_URL", url)
    asked = _urls(monkeypatch)
    seen = []

    def get(target, *args, **kwargs):
        seen.append(target)
        raise httpx.ConnectError("no proxy in this test")

    monkeypatch.setattr(test_cmd, "_proxy_detection_cache", None)
    monkeypatch.setattr(test_cmd.httpx, "get", get)
    assert test_cmd._detect_proxy() == (False, [])
    expected = url or "http://localhost:8766"
    assert seen == [f"{expected}/health"]
    assert tools._proxy_base_url() == (url or "http://127.0.0.1:8766")
    # optimize read TOKENPAK_PROXY_URL when the module loaded, so load it again.
    try:
        importlib.reload(optimize)
        assert optimize._proxy_get("/stats") is None
        assert asked == [f"{url or 'http://127.0.0.1:8766'}/stats"]
    finally:
        monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
        importlib.reload(optimize)


# -- update apply: a busy proxy on 8766 stops it -----------------------------


@pytest.mark.parametrize("saved", [None, 19566])
def test_update_apply_refuses_while_the_service_port_is_busy(home, monkeypatch, capsys, saved):
    from tokenpak.cli.commands import update_apply
    from tokenpak.cli.exit_codes import EXIT_BUSY

    if saved:
        _save(home, f"proxy:\n  port: {saved}\n")
    monkeypatch.setattr(
        update_pending,
        "detect",
        lambda **kw: update_pending.PendingUpdate(True, "staged", "1.0.0", "1.0.1"),
    )
    monkeypatch.setattr(
        lifecycle,
        "probe_health",
        lambda port, timeout: (port == 8766, {"in_flight_requests": 1} if port == 8766 else {}),
    )
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "established_connections", lambda port: 0)
    monkeypatch.setattr(update_apply, "_units_loaded", lambda units: True)
    monkeypatch.setattr(update_apply, "_systemctl", lambda *a: pytest.fail("restarted"))
    assert update_apply.run(argparse.Namespace(apply_check=False)) == EXIT_BUSY
    assert "1 request in flight" in capsys.readouterr().out


@pytest.mark.parametrize("saved", [None, 19566])
def test_update_detection_reads_the_service_version(home, monkeypatch, saved):
    if saved:
        _save(home, f"proxy:\n  port: {saved}\n")
    monkeypatch.setattr(
        lifecycle,
        "probe_health",
        lambda port, timeout: (port == 8766, {"version": "1.2.3"} if port == 8766 else {}),
    )
    assert update_pending._health_version(0.1) == "1.2.3"


# -- integrate and status: Claude Code routed through the default port -------


@pytest.mark.parametrize("saved", [None, 8766])
def test_integrated_client_counts_as_routed(home, monkeypatch, capsys, saved):
    if saved:
        _save(home, f"proxy:\n  port: {saved}\n")
    _urls(monkeypatch)
    _run(monkeypatch, "integrate", "claude-code", "--apply")
    capsys.readouterr()
    settings = home.parent.parent / ".claude" / "settings.json"
    env = json.loads(settings.read_text(encoding="utf-8"))["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://localhost:8766"
    assert lifecycle._client_routed(8766) is True
    assert lifecycle.snapshot(8766, probe=False).routed is True
    assert lifecycle._client_routed(19566) is False


# -- version, update and status with TOKENPAK_PROXY_URL ----------------------


def test_version_probe_asks_the_local_proxy(home, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", _REMOTE)
    asked = _urls(monkeypatch, healthy=[_REMOTE])
    assert "error" in cli._get_proxy_version()
    assert len(asked) == 1 and _is_local_default(asked[0])


def test_update_does_not_restart_for_a_remote_proxy(home, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", _REMOTE)
    _urls(monkeypatch, healthy=[_REMOTE])
    monkeypatch.setattr(update_pending, "detect", lambda **kw: update_pending.PendingUpdate())
    monkeypatch.setattr(cli, "_fetch_latest_pypi_version", lambda timeout=5: "999.0.0")
    monkeypatch.setattr(cli, "_pip_upgrade_tokenpak", lambda *a, **kw: (True, "pip", ""))
    monkeypatch.setattr(cli, "_installed_version", lambda: "999.0.0")
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)
    monkeypatch.setattr(cli, "_write_update_cache", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_TOKENPAK_CFG", tmp_path / "absent.json")
    monkeypatch.setattr(cli, "_LOCK_FILE", tmp_path / "lock.json")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: started.append(a))
    args = argparse.Namespace(check=False, force=False, core_only=False, dry_run=False)
    cli.cmd_update(args)
    capsys.readouterr()
    assert started == []


def test_status_reads_the_selected_proxy_with_a_remote_url(home, monkeypatch):
    from tokenpak.cli.commands import status as status_surface

    monkeypatch.setenv("TOKENPAK_PROXY_URL", _REMOTE)
    probed = []
    monkeypatch.setattr(status_surface, "run", lambda **kw: probed.append(kw["proxy_base"]))
    _run(monkeypatch, "status")
    assert probed == [_REMOTE]


# -- stop without a PID: a saved configuration that start refuses ------------


@pytest.mark.parametrize("text", ["proxy: [\n", "proxy:\n  port: abc\n", "port: 19566.0\n"])
def test_stop_without_pid_reports_on_the_default_port(home, monkeypatch, capsys, text):
    _save(home, text)
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (None, None))
    asked = []
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port, *a: asked.append(port) or False)
    assert cli.cmd_stop(argparse.Namespace()) in (None, 0)
    assert asked == [8766]
    assert "tokenpak status" in capsys.readouterr().out
