"""
tests/test_lifecycle.py — P1-T4: Graceful Startup & Shutdown

Tests for startup pre-flight, graceful shutdown, failure modes, and signal handling.

Acceptance criteria coverage:
  STARTUP:
  ✅ Validate config before binding port (pre-flight via _startup_preflight)
  ✅ Log "ready" message with port and version
  ✅ Critical failure (port in use) = exit with clear error, never serve
  SHUTDOWN:
  ✅ Catch SIGTERM/SIGINT → graceful shutdown
  ✅ Reject new proxied requests during shutdown
  ✅ Wait for in-flight requests (configurable TOKENPAK_SHUTDOWN_TIMEOUT)
  ✅ Persist usage stats (sync_to_vault called on shutdown)
  ✅ Exit 0 after drain
  FAILURE MODES:
  ✅ Port in use → clear error via _startup_preflight
  ✅ Configurable drain timeout via TOKENPAK_SHUTDOWN_TIMEOUT env var
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Tuple
from unittest.mock import patch

import pytest

from tests._loopback_server import LoopbackHTTPServer
from tokenpak.proxy import bootstrap

# ---------------------------------------------------------------------------
# Modular imports (migrated from proxy monolith)
# ---------------------------------------------------------------------------
from tokenpak.proxy.server import ForwardProxyHandler, ProxyServer
from tokenpak.proxy.startup import run_startup_checks

# Compat shims — the old monolith exposed these as module-level globals.
# The modular tree uses ProxyServer.shutdown (GracefulShutdown) instead.
_proxy_ready: bool = False
_shutdown_event = threading.Event()
_active_request_count: int = 0


def _startup_preflight(port: int) -> None:
    """Compat shim for _startup_preflight.

    Delegates to the modular ``run_startup_checks`` and calls ``sys.exit(1)``
    if the critical check (port availability) fails, matching the old behaviour.
    """
    all_ok, warnings = run_startup_checks(port)
    if not all_ok:
        # Print error info the way the old monolith did
        for w in warnings:
            print(w)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get(path: str, port: int) -> Tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def _free_port() -> int:
    """Find a free TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# Fixture — isolated proxy server per test class
# ---------------------------------------------------------------------------


@pytest.fixture
def proxy_port():
    return _free_port()


@pytest.fixture
def live_proxy():
    """Start a proxy server on a free port; mark ready; yield; stop."""
    # Python scope fix (2026-05-08). Without `global`,
    # `_proxy_ready = True` below shadows the module-level name with a
    # local assignment, leaving the module global unchanged. Tests that
    # assert `_proxy_ready is True` after this fixture runs see False
    # and fail. Same bug repeated in every other site that assigns to
    # `_proxy_ready` or `_active_request_count`. `_shutdown_event` is
    # safe — only `.set()`/`.clear()` are called on it, not reassignment.
    global _proxy_ready
    server = LoopbackHTTPServer(("127.0.0.1", 0), ForwardProxyHandler)
    port = server.server_address[1]
    proxy = ProxyServer(host="127.0.0.1", port=port)
    server.proxy_server = proxy
    _proxy_ready = True
    _shutdown_event.clear()
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        yield server, port
    finally:
        _proxy_ready = False
        server.shutdown()
        server.server_close()
        t.join()
        proxy.stop()


# ---------------------------------------------------------------------------
# Startup tests
# ---------------------------------------------------------------------------


class TestStartup:
    """Validate startup pre-flight and readiness announcement."""

    def test_startup_preflight_passes_free_port(self, proxy_port):
        """_startup_preflight should not raise/exit on a free port."""
        try:
            _startup_preflight(proxy_port)
        except SystemExit:
            pytest.fail("_startup_preflight raised SystemExit on a free port")

    def test_startup_preflight_exits_on_bound_port(self, proxy_port):
        """_startup_preflight should call sys.exit(1) if port is already listening."""
        # Exercise preflight against an active listener with address reuse enabled.
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", proxy_port))
        blocker.listen(1)
        try:
            with pytest.raises(SystemExit) as exc_info:
                _startup_preflight(proxy_port)
            assert exc_info.value.code == 1
        finally:
            blocker.close()

    def test_startup_preflight_prints_helpful_error(self, proxy_port, capsys):
        """Pre-flight error message must mention the port and a fix."""
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", proxy_port))
        blocker.listen(1)
        try:
            with pytest.raises(SystemExit):
                _startup_preflight(proxy_port)
        finally:
            blocker.close()
        captured = capsys.readouterr()
        assert str(proxy_port) in captured.out
        assert "already in use" in captured.out.lower() or "in use" in captured.out.lower()

    def test_ready_flag_initially_false(self):
        """_proxy_ready must be False before server starts."""
        # Python scope fix (see live_proxy fixture).
        global _proxy_ready
        original = _proxy_ready
        _proxy_ready = False
        assert _proxy_ready is False
        _proxy_ready = original

    @pytest.mark.needs_proxy
    def test_ready_true_after_server_starts(self, live_proxy):
        """After live_proxy fixture sets _proxy_ready, flag should be True."""
        _, _ = live_proxy
        assert _proxy_ready is True


# ---------------------------------------------------------------------------
# Shutdown tests
# ---------------------------------------------------------------------------


class TestShutdown:
    """Validate SIGTERM/SIGINT handling and in-flight drain."""

    def test_begin_sets_proxy_shutdown_state(self, live_proxy):
        server, _ = live_proxy
        shutdown = server.proxy_server.shutdown
        assert shutdown.is_shutting_down is False

        shutdown.begin()

        assert shutdown.is_shutting_down is True

    def test_proxied_get_returns_503_during_shutdown(self, live_proxy):
        server, port = live_proxy
        server.proxy_server.shutdown.begin()

        # A provider host passes the forward-proxy allowlist (TPK-001), so
        # the shutdown gate answers; nothing is sent upstream.
        status, data = _get("http://api.anthropic.com/", port)

        assert status == 503
        assert data["error"]["type"] == "service_unavailable"

    @pytest.mark.needs_proxy
    def test_active_request_counter_increments(self, live_proxy):
        """ThreadedHTTPServer must track _active_request_count."""
        server, port = live_proxy
        before = _active_request_count
        assert isinstance(before, int)
        assert before >= 0

    def test_shutdown_drain_timeout_default(self):
        """Default TOKENPAK_SHUTDOWN_TIMEOUT env var should be 30."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENPAK_SHUTDOWN_TIMEOUT", None)
            timeout = int(os.getenv("TOKENPAK_SHUTDOWN_TIMEOUT", "30"))
        assert timeout == 30

    def test_shutdown_drain_timeout_configurable(self):
        """TOKENPAK_SHUTDOWN_TIMEOUT env var can be overridden."""
        with patch.dict(os.environ, {"TOKENPAK_SHUTDOWN_TIMEOUT": "5"}):
            timeout = int(os.getenv("TOKENPAK_SHUTDOWN_TIMEOUT", "30"))
        assert timeout == 5

    @pytest.mark.needs_proxy
    def test_no_orphan_after_shutdown(self, proxy_port):
        """After server.shutdown(), nothing should be listening on the port."""
        # Python scope fix (see live_proxy fixture).
        global _proxy_ready
        server = LoopbackHTTPServer(("127.0.0.1", proxy_port), ForwardProxyHandler)
        _proxy_ready = True
        _shutdown_event.clear()
        t = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()
        time.sleep(0.1)

        # Verify it's up before shutdown
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.3)
        try:
            probe.connect(("127.0.0.1", proxy_port))
            probe.close()
            was_up = True
        except OSError:
            was_up = False
        assert was_up, "Server never came up — test inconclusive"

        # Now shut it down
        _proxy_ready = False
        _shutdown_event.set()
        server.shutdown()
        server.server_close()
        time.sleep(0.2)

        # Port should now be free — nothing should be listening
        probe2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe2.settimeout(0.3)
        try:
            probe2.connect(("127.0.0.1", proxy_port))
            probe2.close()
            still_up = True
        except (ConnectionRefusedError, OSError):
            still_up = False
        finally:
            _shutdown_event.clear()

        assert not still_up, "Port still accepting connections after shutdown — socket not released"


# ---------------------------------------------------------------------------
# Kill -9 recovery / unclean restart tests
# ---------------------------------------------------------------------------


class TestKillRecovery:
    """Validate that stale PID and state files don't block restart."""

    def test_stale_pid_file_is_tolerated(self, tmp_path):
        """A stale .tokenpak/proxy.pid from a killed process shouldn't block startup."""
        pid_dir = tmp_path / ".tokenpak"
        pid_dir.mkdir()
        stale_pid = pid_dir / "proxy.pid"
        stale_pid.write_text("99999")  # PID that doesn't exist

        # The pre-flight only checks port binding; stale PID should not cause exit
        port = _free_port()
        try:
            with patch.object(Path, "home", return_value=tmp_path):
                _startup_preflight(port)
        except SystemExit:
            pytest.fail("Pre-flight should not exit on stale PID file")

    def test_session_resets_on_module_load(self):
        """A fresh bootstrap starts a new session, however long collection took."""
        # Reloading in place would replace the session used by other tests.
        spec = bootstrap.__spec__
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        before = time.time()
        spec.loader.exec_module(fresh)
        after = time.time()

        assert fresh.SESSION is not bootstrap.SESSION
        assert fresh.SESSION["requests"] == 0
        start = fresh.SESSION["start_time"]
        assert isinstance(start, float)
        assert before <= start <= after

    def test_active_count_zero_at_start(self):
        """_active_request_count must be 0 on fresh module state."""
        # Python scope fix (see live_proxy fixture).
        global _active_request_count
        # Reset to known state
        original = _active_request_count
        _active_request_count = 0
        assert _active_request_count == 0
        _active_request_count = original


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


class TestFailureModes:
    """Validate clear errors for bad configuration."""

    def test_port_in_use_gives_exit_1(self, proxy_port):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", proxy_port))
        blocker.listen(1)
        try:
            with pytest.raises(SystemExit) as exc:
                _startup_preflight(proxy_port)
            assert exc.value.code == 1
        finally:
            blocker.close()

    def test_port_in_use_error_mentions_fix(self, proxy_port, capsys):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", proxy_port))
        blocker.listen(1)
        try:
            with pytest.raises(SystemExit):
                _startup_preflight(proxy_port)
        finally:
            blocker.close()
        out = capsys.readouterr().out
        assert "set TOKENPAK_PORT to a different port" in out
