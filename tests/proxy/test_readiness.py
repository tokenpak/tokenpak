# SPDX-License-Identifier: Apache-2.0
"""``GET /ready`` says whether a request can be served now, and ``GET /health`` is honest."""

from __future__ import annotations

import errno
import http.client
import json
import os
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.cli.commands.doctor import _proxy_problems
from tokenpak.cli.commands.status import run_full
from tokenpak.proxy import circuit_breaker, degradation, monitor, readiness, server
from tokenpak.proxy.spend_guard import _sqlite

BODY = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}


@pytest.fixture
def proxy(tmp_path, monkeypatch, forwarding_proxy):
    from tokenpak.core import config_loader

    config = tmp_path / "config.json"

    def settings(**guard):
        guard = {"enabled": True, "audit_db_path": str(tmp_path / "guard.db"), **guard}
        config.write_text(json.dumps({"spend_guard": guard}))
        monkeypatch.setattr(config_loader, "_config", None)

    settings()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    running = forwarding_proxy()
    running._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(lambda request: running.answer())
    )
    running.answer = lambda: httpx.Response(200, json={})
    running.start(blocking=False)

    def ask(method, path, body=None, key="k", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=20)
        headers = {"content-type": "application/json", **(headers or {})}
        if key:
            headers["x-api-key"] = key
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
    running.settings, running.config = settings, config
    yield running
    running.stop()


def test_a_healthy_proxy_is_ready(proxy):
    assert proxy.state() == (200, [], "ok")
    assert proxy.ask("GET", "/ready?a=1")[1]["ready"] is True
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


STORE, SETTINGS = "spend_guard_store_unavailable", "spend_guard_settings_invalid"


def agrees(proxy, code=None):
    """``/ready`` and a real request give the same answer."""
    status, problems, health = proxy.state()
    assert (status, problems) == ((503, [code]) if code else (200, []))
    assert health == "ok", "/health does not ask Spend Guard"
    request = proxy.ask("POST", "/v1/messages", BODY)[0]
    assert request in (402, 503) if code else request == 200


@pytest.mark.parametrize("reservations", [False, True])
def test_a_locked_store_stops_only_requests_that_write_to_it(proxy, reservations):
    proxy.settings(reservations_enabled=reservations)
    agrees(proxy)
    other = sqlite3.connect(proxy.guard_db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert proxy.state()[0] == (503 if reservations else 200)
        assert time.monotonic() - started < 8, "doctor waits 8 seconds"
        agrees(proxy, STORE if reservations else None)
    finally:
        other.close()
    agrees(proxy)


def test_a_lock_of_one_second_is_no_problem(proxy):
    proxy.settings(reservations_enabled=True)
    agrees(proxy)
    other = sqlite3.connect(proxy.guard_db, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(1, other.close)
    release.start()
    assert proxy.state()[:2] == (200, [])
    release.join()


def test_reservations_need_the_ledger(proxy, monkeypatch, tmp_path):
    proxy.settings(reservations_enabled=True)
    agrees(proxy)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"no database " * 500)
    with monkeypatch.context() as patch:
        patch.setattr(proxy.monitor, "db_path", str(broken))
        agrees(proxy, STORE)
        proxy.settings(reservations_enabled=False)
        assert proxy.state()[0] == 200
    proxy.settings(reservations_enabled=True)
    with monkeypatch.context() as patch:
        patch.setattr(proxy, "monitor", None)
        agrees(proxy, STORE)
    agrees(proxy)


def test_a_store_that_cannot_be_used_is_not_ready(proxy, monkeypatch, tmp_path):
    proxy.guard_db.write_bytes(b"no database " * 500)
    agrees(proxy, STORE)
    with monkeypatch.context() as off:
        off.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
        agrees(proxy)
    (tmp_path / "file").write_text("x")
    proxy.settings(audit_db_path=str(tmp_path / "file" / "guard.db"))
    agrees(proxy, STORE)
    # The settings template has a path that starts with "~".
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    proxy.settings(audit_db_path="~/guard.db")
    agrees(proxy, STORE)
    proxy.settings(audit_db_path="~/new/guard.db")
    agrees(proxy)
    assert (tmp_path / "new" / "guard.db").exists()


def test_changed_settings_count_when_requests_use_them(proxy, tmp_path):
    agrees(proxy)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"no database " * 500)
    changed = {"enabled": True, "audit_db_path": str(broken)}
    proxy.config.write_text(json.dumps({"spend_guard": changed}))
    agrees(proxy)
    proxy.config.write_text(json.dumps({"spend_guard": {**changed, "reservations_enabled": True}}))
    agrees(proxy, STORE)


def test_a_store_that_is_read_only_is_not_writable(tmp_path):
    path = tmp_path / "guard.db"
    with sqlite3.connect(path) as made:
        made.execute("PRAGMA user_version = 7")
    made.close()
    assert _sqlite.is_writable(path)
    path.chmod(0o444)
    try:
        if not os.access(path, os.W_OK):  # root can write to it
            assert not _sqlite.is_writable(path)
    finally:
        path.chmod(0o644)
    again = sqlite3.connect(path)
    assert again.execute("PRAGMA user_version").fetchone() == (7,)
    again.close()


@pytest.mark.parametrize(
    "text",
    [
        '{"spend_guard": {"unknown": 1}}',
        '{"spend_guard": [1]}',
        '{"spend_guard": {"default_context_window_percent": 200}}',
        "{no json",
    ],
)
def test_settings_that_cannot_be_used_are_not_ready(proxy, text):
    proxy.config.write_text(text)
    agrees(proxy, SETTINGS)


def open_circuit(provider):
    """A circuit whose wait is over: the next request tests the provider."""
    registry = circuit_breaker.get_circuit_breaker_registry()
    for _ in range(5):
        registry.record_failure(provider)
    circuit = registry._get_or_create(provider)
    assert circuit.state.value == "open"
    circuit._opened_at -= 61


def test_a_test_of_the_provider_refuses_the_other_requests(proxy):
    open_circuit("anthropic")
    assert proxy.state() == (200, [], "ok")
    sent, answer = threading.Event(), threading.Event()

    def provider():
        sent.set()
        answer.wait(10)
        return httpx.Response(200, json={})

    proxy.answer = provider
    request = threading.Thread(target=proxy.ask, args=("POST", "/v1/messages", BODY))
    request.start()
    try:
        assert sent.wait(10)
        assert proxy.ask("POST", "/v1/messages", BODY)[0] == 503
        assert proxy.state() == (200, ["provider_failures"], "degraded")
    finally:
        answer.set()
        request.join(10)
    agrees(proxy)


def test_a_request_that_is_refused_does_not_keep_the_test(proxy):
    """Before, the proxy refused a healthy provider until it was started again."""
    open_circuit("anthropic")
    assert proxy.ask("POST", "/v1/messages", BODY, key=None)[0] == 401
    agrees(proxy)


def test_a_circuit_that_is_off_refuses_nothing(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_CB_ENABLED", "0")
    registry = circuit_breaker.get_circuit_breaker_registry()
    registry.reload_config()
    for _ in range(5):
        registry.record_failure("anthropic")
    agrees(proxy)


def test_the_limits():
    assert (readiness.STALL_SECONDS, readiness.RECENT_SECONDS) == (60, 600)
    assert readiness.MOST_OPEN_FILES == 0.9


def test_status_names_the_problems(proxy, capsys):
    for _ in range(5):
        circuit_breaker.get_circuit_breaker_registry().record_failure("openai")
    run_full(f"http://127.0.0.1:{proxy.port}")
    text = capsys.readouterr().out
    assert "openai had many failures" in text
    assert "running normally" not in text and "still served" not in text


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
    assert _proxy_problems(f"http://127.0.0.1:{proxy.port}") == []
    monitor._record_dropped_row("test", OSError("disk is full"))
    assert [code for code, _ in _proxy_problems(f"http://127.0.0.1:{proxy.port}")] == [
        "ledger_rows_lost"
    ]
    proxy.shutdown.begin()
    try:
        codes = [code for code, _ in _proxy_problems(f"http://127.0.0.1:{proxy.port}")]
        assert codes == ["shutting_down", "ledger_rows_lost"]
    finally:
        proxy.shutdown._shutting_down = False


def test_a_full_proxy_still_answers(proxy):
    while proxy._admission.acquire(blocking=False):
        pass
    assert proxy.state() == (200, [], "ok")


def test_open_files_is_a_share():
    assert 0 <= readiness._open_files() < 1


@pytest.mark.parametrize("counted, names, share", [(50, None, 0.5), (0, 20, 0.2)])
def test_the_names_of_the_open_files_are_read_only_without_a_count(
    monkeypatch, counted, names, share
):
    system = SimpleNamespace(
        stat=lambda _path: SimpleNamespace(st_size=counted),
        listdir=lambda _path: range(names),  # fails for None
    )
    limits = SimpleNamespace(RLIMIT_NOFILE=7, getrlimit=lambda _name: (100, 100))
    monkeypatch.setattr(readiness, "os", system)
    monkeypatch.setitem(sys.modules, "resource", limits)
    assert readiness._open_files() == share


@pytest.mark.parametrize(
    "error, answer",
    [
        (errno.EMFILE, (503, ["too_many_open_files"], "degraded")),
        (errno.ENFILE, (503, ["too_many_open_files"], "degraded")),
        (errno.EACCES, (200, [], "ok")),
        (errno.ENOENT, (200, [], "ok")),
    ],
)
def test_a_proxy_without_a_free_file_is_not_ready(proxy, monkeypatch, error, answer):
    # Linux before 6.2 has no count, and the names cannot be read without a free file.
    def listdir(_path):
        raise OSError(error, "test")

    system = SimpleNamespace(stat=lambda _path: SimpleNamespace(st_size=0), listdir=listdir)
    limits = SimpleNamespace(RLIMIT_NOFILE=7, getrlimit=lambda _name: (100, 100))
    monkeypatch.setattr(readiness, "os", system)
    monkeypatch.setitem(sys.modules, "resource", limits)
    assert proxy.state() == answer
