"""Exercise the external probes against a synthetic loopback listener."""

import os
import shutil
import socket
import subprocess
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=[200, 503, None], ids=["healthy", "pressured", "absent"])
def endpoint(request):
    status = request.param
    if status is None:
        # Reserve an ephemeral port without listening, so the probe is refused.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            yield reserved.getsockname()[1], status
        return

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in {"/health", "/ready"}:
                self.send_error(404)
                return
            self.send_response(status)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_port, status
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize(
    ("endpoint", "curl_config"),
    [
        pytest.param(200, None, id="healthy"),
        pytest.param(503, None, id="pressured"),
        pytest.param(503, "fail", id="pressured-curlrc-fail"),
        pytest.param(503, "fail-with-body", id="pressured-curlrc-fail-with-body"),
        pytest.param(None, None, id="absent"),
    ],
    indirect=["endpoint"],
)
def test_shell_watchdog_restarts_only_when_absent(endpoint, curl_config, tmp_path):
    port, status = endpoint
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("requires bash")
    (tmp_path / "tokenpak").mkdir()
    if curl_config is not None:
        (tmp_path / ".curlrc").write_text(f"{curl_config}\n", encoding="utf-8")
    commands = {
        # Keep curl's first argument intact: only a leading -q disables .curlrc.
        "curl": (
            'first="$1"\n'
            "shift\n"
            f'exec "$PROBE_CURL" "$first" --noproxy "*" --connect-to "::127.0.0.1:{port}" "$@"'
        ),
        "date": 'printf "%s\n" "synthetic time"',
        "systemctl": 'printf "%s\n" "$*" >> "$HOME/restart.log"',
    }
    for name, command in commands.items():
        shim = tmp_path / name
        shim.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        shim.chmod(0o700)
    result = subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-c",
            'export PROBE_CURL="$(type -P curl)"\n'
            'test -x "$PROBE_CURL" || exit 125\n'
            'export HOME="$PWD" CURL_HOME="$PWD" PATH="$PWD"\n'
            'exec "$BASH" "$1"',
            "watchdog-test",
            (ROOT / "scripts/tokenpak-watchdog.sh").as_posix(),
        ],
        cwd=tmp_path,
        env={key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert not result.stderr
    recorded = tmp_path / "restart.log"
    if status is None:
        assert recorded.read_text(encoding="utf-8").splitlines() == [
            "--user restart tokenpak-proxy"
        ]
    else:
        assert not recorded.exists(), f"restart requested after HTTP {status}"


def _documented_probes():
    docs = (ROOT / "docs/DOCKER.md").read_text(encoding="utf-8")
    section = docs.split("### Kubernetes Liveness Probe\n", 1)[1].split("\n## ", 1)[0]
    return yaml.safe_load(section.split("```yaml\n", 1)[1].split("```", 1)[0])


def _run_kubernetes_probe(probe, port):
    """Apply kubelet TCP connect and HTTP status semantics to the fixture port."""
    timeout = probe["timeoutSeconds"]
    if "tcpSocket" in probe:
        assert probe["tcpSocket"]["port"] == 8766
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout):
                return True
        except ConnectionRefusedError:
            return False

    http = probe["httpGet"]
    assert http["port"] == 8766
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", http["path"])
        with connection.getresponse() as response:
            return 200 <= response.status < 400
    except ConnectionRefusedError:
        return False
    finally:
        connection.close()


def test_kubernetes_liveness_keeps_pressured_proxy_running(endpoint):
    port, status = endpoint
    assert _run_kubernetes_probe(_documented_probes()["livenessProbe"], port) == (
        status is not None
    )


def test_kubernetes_readiness_reports_health(endpoint):
    port, status = endpoint
    readiness = _documented_probes()["readinessProbe"]
    assert readiness["httpGet"]["path"] == "/ready"
    # A kubelet does not connect from loopback, so the proxy needs the token.
    assert [h["name"] for h in readiness["httpGet"]["httpHeaders"]] == ["Authorization"]
    assert _run_kubernetes_probe(readiness, port) == (status == 200)
