# SPDX-License-Identifier: Apache-2.0
"""The systemd settings in the deployment guide that show why a stop hangs."""

from __future__ import annotations

import inspect
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tokenpak.cli.commands.install import _systemd_unit_path
from tokenpak.core.runtime import lifecycle
from tokenpak.platform import process
from tokenpak.proxy import server
from tokenpak.proxy.connection_pool import PoolConfig
from tokenpak.proxy.memory_guard import MemoryGuard

ROOT = Path(__file__).resolve().parents[2]


def _section() -> str:
    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    return text.split("#### Find out why a stop hangs", 1)[1].split("\n### ", 1)[0]


def _settings() -> dict[str, str]:
    block = _section().split("```ini\n", 1)[1].split("```", 1)[0]
    lines = [line for line in block.splitlines() if line and line[0] not in "#["]
    return dict(line.split("=", 1) for line in lines)


def _free_port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return free.getsockname()[1]


def _default(function, name: str) -> float:
    return inspect.signature(function).parameters[name].default


def test_systemd_waits_longer_than_all_limits_of_the_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_SHUTDOWN_TIMEOUT", raising=False)
    drain = server.ProxyServer(host="127.0.0.1", port=0).shutdown_timeout
    flush = inspect.getsource(server.ProxyServer._flush_telemetry)
    cache = float(re.search(r"_flush_cache_invalidator_writes\(([\d.]+)\)", flush)[1])
    rows = float(re.search(r"monitor\.flush\(timeout=([\d.]+)\)", flush)[1])
    steps = (
        2 * _default(server._AsyncBackgroundTaskThread.stop, "timeout")
        + _default(MemoryGuard.stop, "timeout")
        + 2 * cache
        + rows
        + PoolConfig().close_timeout_seconds
    )
    settings = _settings()

    assert (drain, steps, server._EXIT_LIMIT_S) == (30, 35, 10)  # As in the table of the guide.
    assert int(settings["TimeoutStopSec"]) == drain + 90
    assert drain + 90 > drain + steps + server._EXIT_LIMIT_S + 5
    assert settings["TimeoutStopFailureMode"] == "abort"
    assert int(settings["TimeoutAbortSec"]) > 0
    # Linux ignores 0 when a program collects the core dumps. 1 also stops those.
    assert settings["LimitCORE"] == "1"


def test_the_commands_use_the_service_of_the_installer():
    unit = _systemd_unit_path().name
    section = _section()
    folders = re.findall(r"~/\.config/systemd/user/([^/\s`]+)", section)
    named = re.findall(r"--user (?:stop|start|show|-u) (\S+)", section)
    assert set(folders) == {f"{unit}.d"}
    assert len(named) == 6 and {f"{name}.service" for name in named} == {unit}


# The proxy imports an optional module ``db_migrations`` and finds this one. The stop then hangs
# before the exit limit starts. Windows has no signal from outside, so the proxy sends its own.
_HANGS_IN_THE_STOP = """
import os, signal, socketserver, threading

if os.name != "nt":  # No core dump, as with LimitCORE=1 in the guide.
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (1, 1))

def hold(self):
    text = "PROMPT" + "-CONTENT"
    print("HOLDS", flush=True)
    if os.name == "nt":
        signal.raise_signal(signal.SIGABRT)
    threading.Event().wait()

socketserver.BaseServer.shutdown = hold
raise ImportError("only a test")
"""


@pytest.mark.parametrize("command", [["tokenpak.proxy"], ["tokenpak", "serve"]])
def test_the_abort_signal_shows_where_the_stop_hangs(tmp_path, command):
    name, value = _settings()["Environment"].split("=")
    start = tmp_path / "start"
    start.mkdir()
    (start / "db_migrations.py").write_text(_HANGS_IN_THE_STOP, encoding="utf-8")
    port = _free_port()
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env |= {"TOKENPAK_HOME": str(tmp_path), "TOKENPAK_PORT": str(port), "PYTHONUTF8": "1"}
    env |= {"TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "journal"), name: value}
    env["PYTHONPATH"] = f"{start}{os.pathsep}{ROOT}"
    log = tmp_path / "log.txt"
    with log.open("wb") as output:
        proc = process.start_background(
            [sys.executable, "-m", *command], env=env, stdout=output, stderr=subprocess.STDOUT
        )
    try:
        started = lifecycle.await_start(proc, port, timeout=30)
        assert started.running, log.read_text(encoding="utf-8", errors="replace")
        assert process.request_stop(started.health_payload["pid"])
        deadline = time.monotonic() + 15
        while b"HOLDS" not in log.read_bytes():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        if os.name != "nt":
            os.kill(started.health_payload["pid"], signal.SIGABRT)
        code = proc.wait(15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
    said = log.read_text(encoding="utf-8", errors="replace")
    assert code != 0
    assert "Fatal Python error: Aborted" in said
    assert "in hold" in said and "in _stop_locked" in said  # The thread that hangs.
    assert "in serve_forever" in said  # The main thread too.
    assert "PROMPT-CONTENT" not in said
