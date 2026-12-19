# SPDX-License-Identifier: Apache-2.0
"""``GET /ready`` says whether a request can be served now, and ``GET /health`` is honest."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.cli.commands.doctor import _proxy_problems
from tokenpak.proxy import circuit_breaker, degradation, monitor, readiness, server

BODY = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}


@pytest.fixture
def proxy(tmp_path, monkeypatch, forwarding_proxy):
    config = tmp_path / "config.json"
    guard = {"enabled": True, "audit_db_path": str(tmp_path / "guard.db")}
    config.write_text(json.dumps({"spend_guard": guard}))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    from tokenpak.core import config_loader

    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    running = forwarding_proxy()
    running._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(lambda request: running.answer())
    )
    running.answer = lambda: httpx.Response(200, json={})
    running.start(blocking=False)

    def ask(method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=20)
        headers = {"x-api-key": "k", "content-type": "application/json"}
        connection.request(method, path, body and json.dumps(body), headers)
        response = connection.getresponse()
        answer = json.loads(response.read())
        connection.close()
        return response.status, answer

    def state():
        """The status of /ready, the codes of its problems, and the status in /health."""
        status, answer = ask("GET", "/ready")
        assert answer["ready"] == (status == 200)
        assert any(problem["blocking"] for problem in answer["problems"]) == (status == 503)
        expected = {200: {"ready"}, 503: {"not_ready", "shutting_down"}}
        assert answer["status"] in expected[status]
        health_status, health = ask("GET", "/health")
        assert health_status == 200
        assert health["is_degraded"] == (health["status"] == "degraded")
        return status, [problem["code"] for problem in answer["problems"]], health["status"]

    running.ask, running.state, running.guard_db = ask, state, tmp_path / "guard.db"
    yield running
    running.stop()


def test_a_healthy_proxy_is_ready(proxy):
    assert proxy.state() == (200, [], "ok")
    assert not proxy.guard_db.exists(), "a question makes no store"
    assert proxy.ask("POST", "/v1/messages", BODY)[0] == 200
    assert proxy.state() == (200, [], "ok")


def test_a_refused_provider_does_not_stop_the_proxy(proxy, monkeypatch):
    failures = circuit_breaker.get_circuit_breaker_registry()
    for _ in range(5):
        failures.record_failure("openai")
        circuit_breaker.get_rate_limit_registry().record_429("anthropic")
    assert proxy.state() == (200, ["provider_failures", "provider_rate_limits"], "degraded")
    assert proxy.ask("GET", "/ready")[1]["problems"][0]["message"].startswith("openai had")
    # After the wait, the next request goes to the provider again.
    now = time.monotonic() + 61
    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
    monkeypatch.setattr(circuit_breaker, "time", clock)
    assert proxy.state() == (200, [], "ok")


def test_a_lost_ledger_row_is_news_for_ten_minutes(proxy, monkeypatch):
    monitor._record_dropped_row("test", OSError("disk is full"))
    assert proxy.state() == (200, ["ledger_rows_lost"], "degraded")
    monkeypatch.setattr(monitor, "_DB_LAST_DROP", time.monotonic() - 601)
    assert proxy.state() == (200, [], "ok")


def test_a_function_that_failed_is_a_problem(proxy):
    event = degradation.DegradationEventType.COMPRESSION_FAILURE
    degradation.get_degradation_tracker().record(event, "test")
    assert proxy.state() == (200, ["function_failed"], "degraded")


def test_a_stopped_memory_guard_is_a_problem(proxy, monkeypatch):
    proxy._memory_guard = SimpleNamespace(
        stats={"enabled": True, "state": "running", "thread_alive": False}, stop=lambda: None
    )
    assert proxy.state() == (200, ["memory_guard_stopped"], "degraded")
    monkeypatch.setattr(proxy, "_lifecycle_state", "starting")
    assert proxy.state() == (200, [], "ok"), "it starts after the listener"


def test_a_locked_guard_store_is_not_ready(proxy, monkeypatch):
    assert proxy.ask("POST", "/v1/messages", BODY)[0] == 200
    other = sqlite3.connect(proxy.guard_db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert proxy.state()[:2] == (503, ["spend_guard_store_unavailable"])
        assert time.monotonic() - started < 3
        with monkeypatch.context() as off:
            off.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
            assert proxy.state() == (200, [], "ok"), "nothing uses the store"
    finally:
        other.close()
    assert proxy.state() == (200, [], "ok")


def test_a_request_that_does_not_go_to_the_provider_is_a_stall(proxy, monkeypatch):
    monkeypatch.setattr(readiness, "STALL_SECONDS", 0.3)
    entered, go_on, sent, answer = (threading.Event() for _ in range(4))
    read = server.extract_tip_plan_id

    def hang(*args):
        entered.set()
        go_on.wait(10)
        return read(*args)

    def provider():
        sent.set()
        answer.wait(10)
        return httpx.Response(200, json={})

    monkeypatch.setattr(server, "extract_tip_plan_id", hang)
    proxy.answer = provider
    request = threading.Thread(target=proxy.ask, args=("POST", "/v1/messages", BODY))
    request.start()
    try:
        assert entered.wait(10)
        time.sleep(0.05)
        assert proxy.state() == (200, [], "ok")
        time.sleep(0.4)
        assert proxy.state() == (503, ["request_stalled"], "degraded")
        go_on.set()
        assert sent.wait(10)
        time.sleep(0.4)
        assert proxy.state() == (200, [], "ok"), "a slow provider is no problem of the proxy"
    finally:
        go_on.set()
        answer.set()
        request.join(10)
    assert proxy.local_work._since == {}


def test_a_request_that_fails_inside_the_proxy_does_not_stay(proxy, monkeypatch):
    monkeypatch.setattr(server, "extract_tip_plan_id", lambda *_: 1 / 0)
    try:
        proxy.ask("POST", "/v1/messages", BODY)
    except (http.client.HTTPException, OSError, ValueError):
        pass
    assert proxy.local_work._since == {}


def test_the_oldest_request_counts():
    work = readiness.LocalWork()
    assert work.longest() == 0
    old, new = object(), object()
    work.start(old)
    time.sleep(0.1)
    work.start(new)
    assert work.longest() > 0.05
    work.stop(old)
    assert work.longest() < 0.05


def test_no_free_connection_and_no_free_files_are_not_ready(proxy, monkeypatch):
    metrics = proxy._connection_pool.metrics
    monkeypatch.setattr(
        proxy._connection_pool, "metrics", lambda: {**metrics(), "cleanup_saturated": True}
    )
    monkeypatch.setattr(readiness, "_open_files", lambda: 0.95)
    codes = ["no_free_connection", "too_many_open_files"]
    assert proxy.state() == (503, codes, "degraded")


def test_a_proxy_that_stops_is_not_ready(proxy):
    proxy.shutdown.begin()
    try:
        assert proxy.state() == (503, ["shutting_down"], "shutting_down")
        assert proxy.ask("GET", "/ready")[1]["status"] == "shutting_down"
    finally:
        proxy.shutdown._shutting_down = False


def test_doctor_reads_both_answers(proxy):
    assert _proxy_problems(proxy.port) == []
    monitor._record_dropped_row("test", OSError("disk is full"))
    assert [code for code, _ in _proxy_problems(proxy.port)] == ["ledger_rows_lost"]
    proxy.shutdown.begin()
    try:
        codes = [code for code, _ in _proxy_problems(proxy.port)]
        assert codes == ["shutting_down", "ledger_rows_lost"]
    finally:
        proxy.shutdown._shutting_down = False


def test_a_full_proxy_still_answers(proxy):
    while proxy._admission.acquire(blocking=False):
        pass
    assert proxy.state() == (200, [], "ok")


def test_open_files_is_a_share():
    assert 0 <= readiness._open_files() < 1
