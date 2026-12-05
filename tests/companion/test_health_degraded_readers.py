# SPDX-License-Identifier: Apache-2.0
"""Exercise the native launchers and dashboard health check over HTTP."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tokenpak.cli.commands.dashboard_tunnel import _health_response_ok, wait_for_dashboard_health
from tokenpak.companion import launcher, windows_claude
from tokenpak.companion._proxy_endpoint import health_is_live
from tokenpak.companion.codex import windows_launcher

pytestmark = pytest.mark.slow


@pytest.fixture(params=["ok", "degraded", "shutting_down", "error"])
def health_server(request):
    payload = {"status": request.param, "version": "1.0"}
    body = json.dumps(payload).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/health":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port, payload, body, request.param in ("ok", "degraded")
        finally:
            server.shutdown()
            thread.join()


def test_health_payload(health_server):
    _, payload, body, live = health_server
    assert health_is_live(payload) is live
    assert _health_response_ok(body) is live


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "ok",
        1,
        True,
        {},
        {"version": "1.0"},
        {"status": "ok"},
        {"status": "ok", "version": ""},
        {"status": "ok", "version": None},
        {"status": "ok", "version": []},
        {"status": "ok", "version": {}},
        {"status": [], "version": "1.0"},
        {"status": {}, "version": "1.0"},
        {"status": "DEGRADED", "version": "1.0"},
    ],
)
def test_launcher_health_rejects_incomplete_or_unsupported_payloads(payload):
    assert not health_is_live(payload)


@pytest.mark.parametrize("body", [b" OK ", b'{"status":"DEGRADED"}', b'{"status":"OK"}'])
def test_dashboard_health_retains_case_insensitive_matching(body):
    assert _health_response_ok(body)


@pytest.mark.parametrize("body", [b"", b"null", b"[]", b"1", b"true", b"{}", b'{"status":[]}'])
def test_dashboard_health_rejects_unrecognized_payloads(body):
    assert not _health_response_ok(body)


def test_dashboard_health_wait(health_server):
    port, _, _, live = health_server
    assert wait_for_dashboard_health(port, timeout_seconds=0) is live


@pytest.mark.parametrize("native_launcher", [windows_launcher, windows_claude])
def test_windows_launcher_health(health_server, native_launcher, monkeypatch, tmp_path):
    port, _, _, live = health_server
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(sys, "argv", ["launcher"])
    calls = []

    def call(args, **kwargs):
        calls.append(args)
        return 0

    monkeypatch.setattr(native_launcher.subprocess, "call", call)
    if native_launcher is windows_launcher:
        monkeypatch.setattr(windows_launcher, "codex_binary", lambda env: "codex.exe")
        binary = "codex.exe"
    else:
        monkeypatch.setattr(launcher, "main", lambda args: call(["claude.exe", *args]))
        binary = "claude.exe"

    assert native_launcher.main() == (0 if live else 1)
    assert len(calls) == 1
    if live:
        assert calls[0][0] == binary
    else:
        assert calls[0][-5:] == ["-m", "tokenpak", "start", "--port", str(port)]
