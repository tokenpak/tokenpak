"""
tests/proxy/conftest.py

Shared fixtures for proxy-level regression tests.

Provides:
  - stub_upstream: a lightweight HTTP server that replays canned SSE or JSON
    responses based on the request body's `stream` field. No real Anthropic API
    calls are made.
  - proxy_handler_class: returns the ProxyHandler class from proxy.py with a
    patched upstream URL pointing at the stub.
"""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Generator

import pytest


@pytest.fixture
def forwarding_proxy(monkeypatch):
    """Build a loopback proxy without the independent auth maintenance loop.

    On Windows an asyncio event loop opens its own ephemeral TCP socket pair.
    The forwarding tests intentionally restrict connections to their listener
    ports. Keep that restriction and exercise the maintenance loop separately
    in test_oauth_refresher_lifecycle.py.
    """
    from tokenpak.core import config
    from tokenpak.proxy import server

    def create():
        settings = config.get_config()
        auth = dict(settings.get("auth") or {})
        auth.update(oauth_auto_refresh=False, auto_clear_cooldowns=False)
        with monkeypatch.context() as local:
            local.setattr(config, "get_config", lambda: {**settings, "auth": auth})
            proxy = server.ProxyServer(host="127.0.0.1", port=0)
        assert not proxy._oauth_refresher_snapshot()["enabled"]
        return proxy

    return create


@pytest.fixture
def recording_proxy(tmp_path, monkeypatch, forwarding_proxy):
    """``send(method, url, body, headers)`` through a real proxy, and what the provider got."""
    import httpx

    from tokenpak.proxy import circuit_breaker, monitor

    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"spend_guard": {"enabled": False}}))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=20)  # A slow disk needs some seconds.
    server = forwarding_proxy()
    server.received = []
    server.answer = lambda request: httpx.Response(200, json={})

    def upstream(request):
        request.read()
        server.received.append(request)
        return server.answer(request)

    monkeypatch.setattr(
        server._connection_pool,
        "_make_client",
        lambda: httpx.Client(transport=httpx.MockTransport(upstream), trust_env=False),
    )
    server.start(blocking=False)

    def send(method, url, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, url, data, headers)
        response = connection.getresponse()
        response.body = response.read()
        connection.close()
        return response

    server.send = send
    yield server
    server.stop()
    monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = None
        monitor._DB_CONNECTION_PATH = None


# ---------------------------------------------------------------------------
# FTS5 availability — shared with the /pak/v1/list HTTP coverage which opens
# RecallStore (FTS5 virtual table is created at open time).
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def fts5_available() -> bool:
    """``True`` iff the linked SQLite build has FTS5 compiled in."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()
    return True


@pytest.fixture
def require_fts5(fts5_available: bool) -> None:
    """Skip a /pak/v1/list test that needs FTS5 when it isn't compiled in."""
    if not fts5_available:
        pytest.skip(
            "FTS5 extension not compiled into this SQLite build; "
            "skipping /pak/v1/list HTTP coverage that opens RecallStore."
        )


# ---------------------------------------------------------------------------
# Paths to canned fixture responses
# ---------------------------------------------------------------------------
_FIXTURES_DIR = Path(__file__).parent.parent / "fixtures"

_SSE_BODY = (_FIXTURES_DIR / "sse_response_message_delta.txt").read_bytes()
_JSON_BODY = (_FIXTURES_DIR / "json_response_messages.json").read_bytes()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """Return an available ephemeral TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# Stub upstream server
# ---------------------------------------------------------------------------


class _StubUpstreamHandler(BaseHTTPRequestHandler):
    """
    Minimal Anthropic-shaped upstream stub.

    Behaviour:
      - POST /v1/messages
          * If body contains `"stream": true`  → SSE response (text/event-stream)
          * Otherwise                           → JSON response (application/json)
      - GET  /health → 200 OK
      - Anything else → 404

    Request count is tracked in self.server.request_count so tests can assert
    how many upstream calls were made.
    """

    def log_message(self, fmt: str, *args: object) -> None:  # silence test output
        pass

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""

        self.server.request_count += 1  # type: ignore[attr-defined]
        self.server.last_request_body = raw  # type: ignore[attr-defined]

        is_streaming = False
        try:
            parsed = json.loads(raw)
            is_streaming = bool(parsed.get("stream"))
        except Exception:
            pass

        if is_streaming:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Content-Length", str(len(_SSE_BODY)))
            self.end_headers()
            self.wfile.write(_SSE_BODY)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_JSON_BODY)))
            self.end_headers()
            self.wfile.write(_JSON_BODY)


class _CountingHTTPServer(HTTPServer):
    """HTTPServer with a request_count attribute for test assertions."""

    request_count: int = 0
    last_request_body: bytes | None = None


@pytest.fixture()
def stub_upstream() -> Generator[_CountingHTTPServer, None, None]:
    """
    Spin up the stub upstream on a free port, yield it, then shut it down.

    Usage in tests:
        def test_foo(stub_upstream):
            url = f"http://127.0.0.1:{stub_upstream.server_port}"
            # point proxy at this URL
    """
    port = _free_port()
    server = _CountingHTTPServer(("127.0.0.1", port), _StubUpstreamHandler)
    server.server_port = port  # type: ignore[attr-defined]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server
    server.shutdown()
    t.join(timeout=2)


@pytest.fixture(autouse=True)
def _close_stores_after_each_test(close_companion_stores):
    """See :func:`close_companion_stores`."""
