"""
tests/test_health.py — P1-T3: Proxy Health Endpoint

Tests for the proxy's /health endpoint.

Covers the actual ProxyServer.health() schema, circuit summaries, degradation
signals, session counters, and availability while shutting down. All HTTP
requests use a disposable loopback listener; no upstream request is made.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Tuple

import pytest

from tokenpak.proxy import circuit_breaker, degradation
from tokenpak.proxy.circuit_breaker import CircuitBreakerConfig, CircuitBreakerRegistry
from tokenpak.proxy.degradation import DegradationTracker
from tokenpak.proxy.readiness import find_problems
from tokenpak.proxy.server import ForwardProxyHandler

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


# ---------------------------------------------------------------------------
# Fixture — disposable loopback proxy handler
# ---------------------------------------------------------------------------

_HEALTH_TEST_PORT: int | None = None


@pytest.fixture
def circuit_registry(monkeypatch):
    registry = CircuitBreakerRegistry(
        CircuitBreakerConfig(failure_threshold=1, recovery_timeout=3600)
    )
    for provider in ("openai", "anthropic", "google"):
        registry.get_state(provider)
    monkeypatch.setattr(circuit_breaker, "_registry", registry)
    return registry


@pytest.fixture
def degradation_tracker(monkeypatch):
    tracker = DegradationTracker()
    monkeypatch.setattr(degradation, "_tracker", tracker)
    return tracker


@pytest.fixture
def proxy_server(monkeypatch, tmp_path, circuit_registry, degradation_tracker):
    """Serve the real handler/health method without starting background services."""
    for name in (
        "HOME",
        "USERPROFILE",
        "TOKENPAK_HOME",
        "XDG_CONFIG_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    ):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_MEMORY_GUARD", "0")
    from http.server import HTTPServer

    from tokenpak.proxy.server import ProxyServer

    global _HEALTH_TEST_PORT
    server = HTTPServer(("127.0.0.1", 0), ForwardProxyHandler)
    _HEALTH_TEST_PORT = server.server_address[1]

    ps = ProxyServer(host="127.0.0.1", port=_HEALTH_TEST_PORT)
    server.proxy_server = ps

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
        status, _ = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200

    def test_status_field_present(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "status" in data

    def test_status_is_valid_value(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert data["status"] in ("ok", "degraded", "shutting_down")

    def test_uptime_present_and_non_negative(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "uptime_seconds" in data
        assert isinstance(data["uptime_seconds"], int)
        assert data["uptime_seconds"] >= 0

    def test_version_present_and_string(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "version" in data
        assert isinstance(data["version"], str)
        assert len(data["version"]) > 0

    def test_timestamp_present_and_utc(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert "timestamp" in data
        ts = data["timestamp"]
        assert "T" in ts and ts.endswith("Z"), f"Bad timestamp: {ts!r}"

    def test_connection_pool_present(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        pool = data["connection_pool"]
        assert isinstance(pool["http2_enabled"], bool)
        assert pool["active_providers"] == []
        assert pool["total_requests"] == 0

    def test_circuit_breakers_present(self, proxy_server):
        _, data = _make_request("/health", _HEALTH_TEST_PORT)
        breakers = data["circuit_breakers"]
        assert breakers["enabled"] is True
        assert breakers["any_open"] is False
        assert set(breakers["providers"]) == {"openai", "anthropic", "google"}
        assert all(info["state"] == "closed" for info in breakers["providers"].values())

    def test_no_auth_required(self, proxy_server):
        """Health endpoint must be accessible without Authorization header."""
        status, _ = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200

    def test_response_under_100ms(self, proxy_server):
        t0 = time.monotonic()
        _make_request("/health", _HEALTH_TEST_PORT)
        elapsed_ms = (time.monotonic() - t0) * 1000
        assert elapsed_ms < 100, f"/health took {elapsed_ms:.1f}ms (>100ms)"


# ---------------------------------------------------------------------------
# /health — State transition tests
# ---------------------------------------------------------------------------


class TestHealthStates:
    """Exercise real state owners rather than the obsolete fallback globals."""

    def test_ok_when_all_circuits_closed(self, proxy_server):
        status, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200
        assert data["status"] == "ok", find_problems(proxy_server.proxy_server)
        assert data["is_degraded"] is False

    @pytest.mark.parametrize(
        "open_providers",
        [("openai",), ("openai", "anthropic", "google")],
        ids=["one_open", "all_open"],
    )
    def test_open_circuits_reported_without_changing_liveness(
        self, proxy_server, circuit_registry, open_providers
    ):
        for provider in open_providers:
            circuit_registry.record_failure(provider)

        # Neither one nor all open circuits changes the HTTP status: the proxy
        # is alive. The body says that a part of the requests is refused.
        # The per-provider map distinguishes all *registered* circuits open;
        # it is not proof that every configured provider is unreachable.
        direct = proxy_server.proxy_server.health()
        status, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200
        for reply in (direct, data):
            assert reply["status"] == "degraded"
            assert reply["is_degraded"] is True
            assert reply["circuit_breakers"]["any_open"] is True
            providers = reply["circuit_breakers"]["providers"]
            assert set(providers) == {"openai", "anthropic", "google"}
            for provider, info in providers.items():
                assert info["state"] == ("open" if provider in open_providers else "closed")

        circuit_registry.reset_all()
        status, recovered = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200
        assert recovered["status"] == "ok", find_problems(proxy_server.proxy_server)
        assert recovered["circuit_breakers"]["any_open"] is False
        assert all(
            info["state"] == "closed"
            for info in recovered["circuit_breakers"]["providers"].values()
        )

    def test_degradation_event_returns_degraded_200(self, proxy_server, degradation_tracker):
        degradation_tracker.record_compression_failure(RuntimeError("test compression failure"))
        status, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200
        assert data["status"] == "degraded"
        assert data["is_degraded"] is True
        assert data["circuit_breakers"]["any_open"] is False

    @pytest.mark.parametrize("errors", [0, 15], ids=["no_errors", "high_error_rate"])
    def test_session_counters_do_not_drive_degradation(self, proxy_server, errors):
        ps = proxy_server.proxy_server
        with ps._session_lock:
            ps.session["requests"] = 100
            ps.session["errors"] = errors
        status, data = _make_request("/health", _HEALTH_TEST_PORT)
        assert status == 200
        assert data["requests_total"] == 100
        assert data["requests_errors"] == errors
        assert data["status"] == "ok", find_problems(proxy_server.proxy_server)
        assert data["is_degraded"] is False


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
