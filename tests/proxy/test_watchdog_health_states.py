import json
import shutil
import socket
from unittest.mock import Mock
from urllib.request import urlopen

import pytest

from tokenpak.proxy import proxy_watchdog, server


@pytest.fixture(params=["ok", "degraded", "shutting_down", "no_listener"])
def watchdog_health(request, monkeypatch):
    if shutil.which("curl") is None:
        pytest.skip("The proxy watchdog needs curl on PATH")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")

    state = request.param
    watchdog = proxy_watchdog.ProxyWatchdog()
    if state == "no_listener":
        # Reserve the port without listening so no other server can claim it.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            monkeypatch.setattr(proxy_watchdog, "PROXY_PORT", reserved.getsockname()[1])
            yield watchdog, False
        return

    tracker = server.get_degradation_tracker()
    monkeypatch.setattr(tracker, "is_degraded", lambda: state == "degraded")
    proxy = server.ProxyServer(host="127.0.0.1", port=0, shutdown_timeout=1.0)
    proxy.start(blocking=False)
    try:
        if state == "shutting_down":
            proxy.shutdown.begin()
        monkeypatch.setattr(proxy_watchdog, "PROXY_PORT", proxy.port)
        with urlopen(f"http://127.0.0.1:{proxy.port}/health", timeout=5) as response:
            assert response.status == 200
            assert json.load(response)["status"] == state
        yield watchdog, True
    finally:
        proxy.stop()


def test_is_proxy_running(watchdog_health):
    watchdog, running = watchdog_health
    assert watchdog.is_proxy_running() is running


def test_run_restarts_only_when_proxy_is_absent(watchdog_health, monkeypatch):
    watchdog, running = watchdog_health
    restart = Mock()
    monkeypatch.setattr(watchdog, "restart_proxy", restart)
    for check in ("check_memory_usage", "check_error_rate", "clear_cooldowns", "log_stats"):
        monkeypatch.setattr(watchdog, check, Mock())
    sleep = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(proxy_watchdog, "time", Mock(sleep=sleep))

    watchdog.run()

    sleep.assert_called_once_with(proxy_watchdog.HEALTH_CHECK_INTERVAL)
    assert restart.call_count == int(not running)
