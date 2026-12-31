# SPDX-License-Identifier: Apache-2.0
"""Exercise the native launchers and dashboard health check over HTTP."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

import pytest

from tokenpak._python_spawn import python_module_command
from tokenpak.cli.commands.dashboard_tunnel import _health_response_ok, wait_for_dashboard_health
from tokenpak.companion import _proxy_endpoint, launcher, windows_claude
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
    assert _proxy_endpoint.health_is_live(payload) is live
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
    assert not _proxy_endpoint.health_is_live(payload)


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
        monkeypatch.setattr(windows_launcher, "_run_codex", call)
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
        assert calls[0] == _start_command(port)


def _start_command(port):
    executable, *start = python_module_command("tokenpak")
    return [executable, "-X", "utf8", *start, "start", "--port", str(port)]


_BAD_VERSIONS = [
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param(" \t\r\n\u2003", id="blank"),
    pytest.param(False, id="false"),
    pytest.param(True, id="true"),
    pytest.param(0, id="zero"),
    pytest.param(1, id="integer"),
    pytest.param(-1, id="negative"),
    pytest.param(0.5, id="fraction"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param(10**400, id="huge-integer"),
    pytest.param([], id="empty-list"),
    pytest.param(["1.0"], id="list"),
    pytest.param({}, id="empty-object"),
    pytest.param({"value": "1.0"}, id="object"),
]


@pytest.fixture(params=[windows_launcher, windows_claude], ids=["codex", "claude"])
def native_session(request, monkeypatch, tmp_path):
    """Stub HTTP transport and child processes, keeping the real health readers."""
    native = request.param
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:18766")
    monkeypatch.setenv("TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS", "3")
    monkeypatch.setattr(sys, "argv", ["launcher"])
    calls = []
    probes = []

    def call(args, **kwargs):
        calls.append(args)
        return 0

    monkeypatch.setattr(native.subprocess, "call", call)
    if native is windows_launcher:
        monkeypatch.setattr(native, "_run_codex", call)
        monkeypatch.setattr(native, "codex_binary", lambda env: "codex.exe")
        binary = "codex.exe"
    else:
        monkeypatch.setattr(launcher, "main", lambda args: call(["claude.exe", *args]))
        binary = "claude.exe"

    def run(bodies, *, live, restarted=False):
        responses = iter(bodies)

        def urlopen(url, *, timeout):
            probes.append((url, timeout))
            return BytesIO(next(responses))

        monkeypatch.setattr(native, "urlopen", urlopen)
        assert native.main() == (0 if live else 1)
        assert probes == [("http://127.0.0.1:18766/health", 3.0)] * len(bodies)
        assert len(calls) == int(live) + int(restarted)
        if restarted:
            assert calls[0] == _start_command(18766)
        if live:
            assert calls[-1][0] == binary

    return run


@pytest.mark.parametrize("status", ["ok", "degraded"])
@pytest.mark.parametrize("version", ["1.0", " 1.0 ", "0", "-0", " 0 ", "\ud800"])
def test_native_entry_accepts_nonblank_version(native_session, status, version):
    # Version is an identity marker, not parsed as a number or copied to output.
    body = json.dumps({"status": status, "version": version}).encode()
    native_session([body], live=True)


@pytest.mark.parametrize("status", ["ok", "degraded"])
@pytest.mark.parametrize("version", _BAD_VERSIONS)
def test_native_entry_rejects_malformed_version(native_session, status, version):
    body = json.dumps({"status": status, "version": version}).encode()
    native_session([body, body], live=False, restarted=True)


@pytest.mark.parametrize("status", ["ok", "degraded"])
def test_native_entry_rejects_missing_version(native_session, status):
    body = json.dumps({"status": status}).encode()
    native_session([body, body], live=False, restarted=True)


@pytest.mark.parametrize(
    "status",
    ["shutting_down", "error", "unknown", "OK", "DEGRADED", " ok ", "\ud800", *_BAD_VERSIONS],
)
def test_native_entry_rejects_invalid_status(native_session, status):
    body = json.dumps({"status": status, "version": "1.0"}).encode()
    native_session([body, body], live=False, restarted=True)


@pytest.mark.parametrize("payload", [*_BAD_VERSIONS, "ok", {}, {"version": "1.0"}])
def test_native_entry_rejects_invalid_payload(native_session, payload):
    body = json.dumps(payload).encode()
    native_session([body, body], live=False, restarted=True)


@pytest.mark.parametrize("body", [b"", b"OK", b"{", b"\xff"])
def test_native_entry_rejects_unreadable_response(native_session, body):
    native_session([body, body], live=False, restarted=True)


@pytest.mark.parametrize("version", _BAD_VERSIONS)
def test_native_entry_recovers_after_rejected_version(native_session, version):
    bad = json.dumps({"status": "ok", "version": version}).encode()
    good = b'{"status":"ok","version":"1.0"}'
    native_session([bad, good], live=True, restarted=True)


@pytest.mark.parametrize(
    "payload",
    [object(), {"status": object(), "version": "1.0"}, {"status": "ok", "version": object()}],
)
def test_health_helper_rejects_non_json_objects(payload):
    assert _proxy_endpoint.health_is_live(payload) is False


@pytest.mark.parametrize(
    "status,live", [("ok", True), ("degraded", True), ("shutting_down", False), ("error", False)]
)
@pytest.mark.parametrize("version", _BAD_VERSIONS)
def test_dashboard_status_contract_does_not_require_version(status, live, version):
    assert _health_response_ok(json.dumps({"status": status, "version": version}).encode()) is live


@pytest.mark.parametrize("status", ["unknown", " ok ", "\ud800", *_BAD_VERSIONS])
def test_dashboard_rejects_invalid_status(status):
    assert _health_response_ok(json.dumps({"status": status}).encode()) is False


@pytest.mark.parametrize(
    "body,live",
    [
        (b" OK ", True),
        (b"ok", True),
        (b'{"status":"ok"}', True),
        (b'{"status":"degraded"}', True),
        (b'{"status":"error"}', False),
        (b'{"status":"shutting_down"}', False),
    ],
)
def test_dashboard_wait_status_and_legacy_contract(monkeypatch, body, live):
    from tokenpak.cli.commands import dashboard_tunnel

    probes = []

    def urlopen(url, *, timeout):
        probes.append(url)
        return BytesIO(body)

    monkeypatch.setattr(dashboard_tunnel.urllib.request, "urlopen", urlopen)
    assert wait_for_dashboard_health(18766, timeout_seconds=0) is live
    assert probes == ["http://127.0.0.1:18766/health"]
