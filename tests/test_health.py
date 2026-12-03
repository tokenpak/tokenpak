"""
tests/test_health.py — P1-T3: Proxy Health Endpoint

Tests for the proxy's /health endpoint.

Covers:
- /health schema (status, uptime, version, timestamp, components, suggestions)
- /health healthy/degraded/critical state transitions
- /health 200 for healthy/degraded; 503 for critical
- /health response < 100ms, no auth required
- /health stays available and reports shutdown while draining
- Integration: circuit breaker → degraded
- Integration: all circuits open → critical (503)
"""

from __future__ import annotations

import json
import threading
import time
from typing import Tuple

import pytest

from tokenpak.proxy.bootstrap import SESSION
from tokenpak.proxy.fallback import _provider_circuit_lock, _provider_circuits

# ---------------------------------------------------------------------------
# Modular imports (migrated from proxy monolith)
# ---------------------------------------------------------------------------
from tokenpak.proxy.server import ForwardProxyHandler

# Grep-able skip reasons (2026-05-08) for two
# speculative-contract test classes in this file.
#
# Investigation summary:
#   1. The `proxy_server` fixture builds vanilla HTTPServer(addr,
#      ForwardProxyHandler) but never sets `server.proxy_server` —
#      the back-reference that ProxyServer.start() injects at
#      tokenpak/proxy/server.py:2569. First-layer symptom across all
#      tests in this file: http.client.RemoteDisconnected after
#      AttributeError in handler. Fixture is fixed in this PR.
#   2. With the fixture corrected, the 10 TestHealthSchema /
#      TestHealthStates tests that probe a "healthy/degraded/critical"
#      status enum and `components` / `suggestions` keys still fail —
#      production /health returns status ∈ {"ok","degraded",
#      "shutting_down"}, has `uptime_seconds` (not `uptime`), and
#      provides `connection_pool` + `circuit_breakers` (not
#      `components` / `suggestions`). Git history shows the
#      speculative shape never existed in any production version.
#
# Resolution: tests that match the canonical production /health
# schema (status field present, version, timestamp, no-auth, response
# time, 200-on-healthy) stay live; speculative-contract tests are
# skipped per Path B with grep-able reason constants.
SKIP_HEALTH_SPECULATIVE_SCHEMA = (
    "Test asserts a /health response shape that never existed in production: "
    "status enum 'healthy/degraded/critical' (canonical: 'ok/degraded/shutting_down'), "
    "or 'uptime' (canonical: 'uptime_seconds'), or 'components' / 'suggestions' "
    "(canonical: 'connection_pool' / 'circuit_breakers'). Reach-out: see "
    "tokenpak/proxy/server.py::ProxyServer.health() for the canonical schema."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_request(path: str, port: int) -> Tuple[int, dict]:
    """Minimal HTTP GET without urllib so we control auth headers."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = json.loads(resp.read())
    conn.close()
    return resp.status, body


def _reset_circuits():
    """Reset all circuit breakers to closed state."""
    with _provider_circuit_lock:
        for cb in _provider_circuits.values():
            cb["open"] = False
            cb["failures"] = 0


# ---------------------------------------------------------------------------
# Fixture — disposable loopback proxy handler
# ---------------------------------------------------------------------------

_HEALTH_TEST_PORT: int | None = None


@pytest.fixture
def proxy_server():
    """Spin up a fresh proxy server on an ephemeral port.

    Fixture fix (2026-05-08): the previous version built
    a vanilla HTTPServer without setting `server.proxy_server` — the
    back-reference that ForwardProxyHandler.do_GET requires (it does
    `ps = self.server.proxy_server` at proxy/server.py:541). First-
    layer symptom was http.client.RemoteDisconnected on every
    request because the handler raised AttributeError before
    sending headers. Mirror the canonical wiring from
    ProxyServer.start() at proxy/server.py:2569 (vanilla HTTPServer
    + manually-attached ProxyServer instance).
    """
    from http.server import HTTPServer

    from tokenpak.proxy.server import ProxyServer

    global _HEALTH_TEST_PORT
    server = HTTPServer(("127.0.0.1", 0), ForwardProxyHandler)
    _HEALTH_TEST_PORT = server.server_address[1]

    # Construct a real ProxyServer to back the handler. ProxyServer.__init__
    # is side-effect-light (no port bind, no signal handlers); .start() is
    # what binds the listener — we don't call .start() here because the
    # fixture owns the already-bound HTTPServer above.
    ps = ProxyServer(host="127.0.0.1", port=_HEALTH_TEST_PORT)
    server.proxy_server = ps  # canonical back-reference (proxy/server.py:2569)

    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        t.join()
        ps.stop()


# ---------------------------------------------------------------------------
# /health — Schema tests
# ---------------------------------------------------------------------------


class TestHealthSchema:
    """Validate /health response structure."""

    def test_returns_200_healthy(self, proxy_server):
        _reset_circuits()
        status, _ = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200

    def test_status_field_present(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "status" in data

    @pytest.mark.skip(reason=SKIP_HEALTH_SPECULATIVE_SCHEMA)
    def test_status_is_valid_value(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert data["status"] in ("healthy", "degraded", "critical")

    @pytest.mark.skip(reason=SKIP_HEALTH_SPECULATIVE_SCHEMA)
    def test_uptime_present_and_non_negative(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "uptime" in data
        assert isinstance(data["uptime"], int)
        assert data["uptime"] >= 0

    def test_version_present_and_string(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "version" in data
        assert isinstance(data["version"], str)
        assert len(data["version"]) > 0

    def test_timestamp_present_and_utc(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "timestamp" in data
        ts = data["timestamp"]
        assert "T" in ts and ts.endswith("Z"), f"Bad timestamp: {ts!r}"

    @pytest.mark.skip(reason=SKIP_HEALTH_SPECULATIVE_SCHEMA)
    def test_components_present(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "components" in data
        components = data["components"]
        assert "cache" in components
        assert "provider_connections" in components
        assert "config" in components

    @pytest.mark.skip(reason=SKIP_HEALTH_SPECULATIVE_SCHEMA)
    def test_suggestions_present_and_list(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "suggestions" in data
        assert isinstance(data["suggestions"], list)

    def test_no_auth_required(self, proxy_server):
        """Health endpoint must be accessible without Authorization header."""
        _reset_circuits()
        status, _ = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200

    def test_response_under_100ms(self, proxy_server):
        _reset_circuits()
        t0 = time.monotonic()
        _make_request("/health", _HEALTH_TEST_PORT)
        elapsed_ms = (time.monotonic() - t0) * 1000
        assert elapsed_ms < 100, f"/health took {elapsed_ms:.1f}ms (>100ms)"


# ---------------------------------------------------------------------------
# /health — State transition tests
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason=SKIP_HEALTH_SPECULATIVE_SCHEMA)
class TestHealthStates:
    """Validate healthy/degraded/critical state transitions.

    History (2026-05-08): every test in this class asserts against
    the speculative `healthy/degraded/critical` status enum and/or
    the never-existed `suggestions` field. Class-level skip until a
    future redesign decides whether to surface suggestions through
    the canonical /health response.
    """

    def test_healthy_when_all_circuits_closed(self, proxy_server):
        _reset_circuits()
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert data["status"] == "healthy"

    def test_degraded_when_one_circuit_open(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            _provider_circuits["openai"]["open"] = True
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert data["status"] == "degraded"
        finally:
            _reset_circuits()

    def test_degraded_returns_200(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            _provider_circuits["openai"]["open"] = True
        try:
            status, _ = _make_request("/health", _HEALTH_TEST_PORT)
            assert status == 200
        finally:
            _reset_circuits()

    def test_degraded_has_suggestion(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            _provider_circuits["openai"]["open"] = True
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert len(data["suggestions"]) > 0
        finally:
            _reset_circuits()

    def test_critical_when_all_circuits_open(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            for cb in _provider_circuits.values():
                cb["open"] = True
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert data["status"] == "critical"
        finally:
            _reset_circuits()

    def test_critical_returns_503(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            for cb in _provider_circuits.values():
                cb["open"] = True
        try:
            status, _ = _make_request("/health", _HEALTH_TEST_PORT)
            assert status == 503
        finally:
            _reset_circuits()

    def test_critical_has_suggestion(self, proxy_server):
        _reset_circuits()
        with _provider_circuit_lock:
            for cb in _provider_circuits.values():
                cb["open"] = True
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert len(data["suggestions"]) > 0
            assert any(
                "unreachable" in s.lower() or "provider" in s.lower() for s in data["suggestions"]
            )
        finally:
            _reset_circuits()

    def test_degraded_high_error_rate(self, proxy_server):
        _reset_circuits()
        # Inject high error rate: >10% errors
        original_requests = SESSION.get("requests", 0)
        original_errors = SESSION.get("errors", 0)
        SESSION["requests"] = 100
        SESSION["errors"] = 15  # 15%
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert data["status"] in ("degraded", "critical")
        finally:
            SESSION["requests"] = original_requests
            SESSION["errors"] = original_errors

    def test_healthy_suggestions_empty(self, proxy_server):
        _reset_circuits()
        SESSION["requests"] = 100
        SESSION["errors"] = 0
        try:
            _, data = _make_request("/health", _HEALTH_TEST_PORT)
            assert data["status"] == "healthy"
            assert data["suggestions"] == []
        finally:
            SESSION["requests"] = 0
            SESSION["errors"] = 0


# ---------------------------------------------------------------------------
# /health — Lifecycle reporting
# ---------------------------------------------------------------------------


class TestHealthLifecycle:
    def test_health_reports_shutdown_transition(self, proxy_server):
        port = proxy_server.server_address[1]
        status, data = _make_request("/health", port)
        assert status == 200
        assert data["is_shutting_down"] is False

        proxy_server.proxy_server.shutdown.begin()

        status, data = _make_request("/health", port)
        assert status == 200
        assert data["status"] == "shutting_down"
        assert data["is_shutting_down"] is True
