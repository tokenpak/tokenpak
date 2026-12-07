# SPDX-License-Identifier: Apache-2.0
"""Check POSIX Codex routing and bypass receipts against real health replies."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tokenpak.companion.codex import launcher
from tokenpak.proxy.spend_guard.audit import query_recent


@pytest.fixture
def check_route(monkeypatch, tmp_path):
    """Keep proxy selection and audit writes local to this test."""
    audit_db = tmp_path / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    def check(url, expected):
        monkeypatch.setenv("TOKENPAK_PROXY_URL", url)
        args, routed = launcher._with_tokenpak_proxy_route(["exec", "hi"])
        assert routed is expected
        if expected:
            assert args[-2:] == ["exec", "hi"]
            assert 'model_provider="tokenpak"' in args
            assert f'model_providers.tokenpak.base_url="{url}/v1"' in args
            assert not audit_db.exists()
        else:
            assert args == ["exec", "hi"]
            rows = query_recent(str(audit_db))
            assert len(rows) == 1
            assert rows[0]["event_type"] == "guard_bypassed_proxy_unhealthy"

    return check


@pytest.mark.slow
@pytest.mark.parametrize(
    "payload,http_status,routed",
    [
        pytest.param({"status": "ok"}, 200, True, id="ok"),
        pytest.param({"status": "healthy"}, 200, True, id="healthy"),
        pytest.param({"status": "degraded"}, 200, True, id="degraded"),
        pytest.param({"status": "shutting_down"}, 200, False, id="shutting_down"),
        pytest.param({"status": "error"}, 200, False, id="error"),
        pytest.param({"status": "unknown"}, 200, False, id="unknown"),
        pytest.param({"status": "DEGRADED"}, 200, False, id="uppercase"),
        pytest.param({"status": " degraded "}, 200, False, id="padded"),
        pytest.param({"status": ""}, 200, False, id="empty-status"),
        pytest.param({"status": "\ud800"}, 200, False, id="surrogate-status"),
        pytest.param({"status": None}, 200, False, id="null-status"),
        pytest.param({"status": []}, 200, False, id="list-status"),
        pytest.param({"status": {}}, 200, False, id="object-status"),
        pytest.param({"status": True}, 200, False, id="bool-status"),
        pytest.param({"status": 1}, 200, False, id="integer-status"),
        pytest.param({"status": -1}, 200, False, id="negative-status"),
        pytest.param({"status": 0.5}, 200, False, id="fraction-status"),
        pytest.param({"status": 10**400}, 200, False, id="huge-status"),
        pytest.param({"status": float("nan")}, 200, False, id="nan-status"),
        pytest.param({"status": float("inf")}, 200, False, id="infinite-status"),
        pytest.param({}, 200, False, id="missing-status"),
        pytest.param([], 200, False, id="list-root"),
        pytest.param(None, 200, False, id="null-root"),
        pytest.param("ok", 200, False, id="string-root"),
        pytest.param(1, 200, False, id="number-root"),
        pytest.param(True, 200, False, id="bool-root"),
        pytest.param({"status": "ok"}, 503, False, id="http-error"),
        pytest.param({"status": "degraded"}, 201, False, id="http-not-200"),
    ],
)
def test_health_response_routes_or_records_bypass(check_route, payload, http_status, routed):
    """Regression: degraded proxies must retain the Codex proxy route."""
    body = json.dumps(payload).encode("utf-8")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(http_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            check_route(f"http://127.0.0.1:{server.server_port}", routed)
            assert requests == ["/health"]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.slow
def test_no_listener_records_bypass(check_route):
    """Reserve a port without listening so another process cannot claim it."""
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        check_route(f"http://127.0.0.1:{reserved.getsockname()[1]}", False)
