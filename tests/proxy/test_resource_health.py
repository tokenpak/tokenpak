"""Health must not certify a descriptor-starved proxy as healthy."""

from __future__ import annotations

import asyncio
import errno
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def resource_health():
    return pytest.importorskip("tokenpak.proxy.resource_health")


@pytest.mark.parametrize("platform,directory", [("linux", "/proc/self/fd"), ("darwin", "/dev/fd")])
@pytest.mark.parametrize(
    "count,limit,pressure",
    [
        (0, 128, False),
        (114, 128, False),
        (115, 128, False),
        (116, 128, True),
        (128, 128, True),
        (90, 100, True),
        (89, 100, False),
        (0, 0, True),
        (128, 10**400, False),
        (128, -1, False),
    ],
)
def test_pressure_threshold(
    resource_health, monkeypatch, platform, directory, count, limit, pressure
):
    monkeypatch.setattr(resource_health, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setitem(
        sys.modules,
        "resource",
        SimpleNamespace(RLIMIT_NOFILE=7, RLIM_INFINITY=-1, getrlimit=lambda _: (limit, limit)),
    )

    def listdir(path):
        assert path == directory
        return ["fd"] * (count + 1)

    monkeypatch.setattr(resource_health, "os", SimpleNamespace(listdir=listdir))
    assert resource_health.descriptor_pressure() is pressure


@pytest.mark.parametrize(
    "error,pressure",
    [
        (errno.EMFILE, True),
        (errno.ENFILE, True),
        (errno.EACCES, False),
        (errno.ENOENT, False),
        (errno.EIO, False),
    ],
)
def test_probe_failure(resource_health, monkeypatch, error, pressure):
    monkeypatch.setattr(resource_health, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(
        sys.modules,
        "resource",
        SimpleNamespace(RLIMIT_NOFILE=7, RLIM_INFINITY=-1, getrlimit=lambda _: (128, 128)),
    )

    def listdir(_):
        raise OSError(error, "synthetic")

    monkeypatch.setattr(resource_health, "os", SimpleNamespace(listdir=listdir))
    assert resource_health.descriptor_pressure() is pressure


def test_unsupported_platform(resource_health, monkeypatch):
    monkeypatch.setattr(resource_health, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(resource_health, "os", SimpleNamespace())
    assert resource_health.descriptor_pressure() is False


def test_missing_resource_module(resource_health, monkeypatch):
    monkeypatch.setattr(resource_health, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(sys.modules, "resource", None)
    assert resource_health.descriptor_pressure() is False


@pytest.mark.skipif(sys.platform != "linux", reason="real RLIMIT and procfs probe")
def test_low_limit_health_in_separate_process(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "TOKENPAK_HOME": str(tmp_path),
        "TOKENPAK_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_SPEND_GUARD_ENABLED": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    result = subprocess.run(
        [sys.executable, __file__], env=env, capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observations = json.loads(
        next(line for line in result.stdout.splitlines() if line.startswith("["))
    )
    assert [row["status"] for row in observations] == [200, 503, 200]
    assert [row["body"]["status"] for row in observations] == ["ok", "unhealthy", "ok"]
    assert observations[1]["body"]["is_degraded"] is True
    # Both transports call the same canonical health method, with the same HTTP status.
    assert [row["async_status"] for row in observations] == [200, 503, 200]
    assert set(observations[0]["body"]) == set(observations[1]["body"])


@pytest.mark.skipif(sys.platform != "linux", reason="requires /dev/full and procfs probes")
@pytest.mark.parametrize(
    "script", ["test_resource_health.py", "test_session_economics_resources.py"]
)
def test_resource_probe_output_failure_is_not_success(tmp_path, script):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "TOKENPAK_HOME": str(tmp_path),
        "TOKENPAK_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_SPEND_GUARD_ENABLED": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    with open("/dev/full", "wb") as output:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name(script))],
            env=env,
            stdout=output,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
        )
    assert result.returncode != 0
    assert "No space left on device" in result.stderr


def _probe():
    import resource

    from tokenpak.proxy import server_async
    from tokenpak.proxy.server import ProxyServer

    proxy = ProxyServer(host="127.0.0.1", port=0)
    proxy.start(blocking=False)
    server_async._ps = lambda: proxy
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    held = []
    observations = []

    def sample():
        conn = http.client.HTTPConnection("127.0.0.1", proxy._server.server_port, timeout=3)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            body = json.loads(response.read())
            async_response = asyncio.run(server_async.handle_health(None))
            observations.append(
                {
                    "status": response.status,
                    "body": body,
                    "async_status": async_response.status_code,
                }
            )
        finally:
            conn.close()

    try:
        sample()
        while len(os.listdir("/proc/self/fd")) < 119:
            held.append(open(os.devnull))
        sample()
        for handle in held:
            handle.close()
        held.clear()
        sample()
        print(json.dumps(observations))
    finally:
        for handle in held:
            handle.close()
        proxy.stop()


if __name__ == "__main__":
    _probe()
