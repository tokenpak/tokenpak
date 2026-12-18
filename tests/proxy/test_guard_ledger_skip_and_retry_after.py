# SPDX-License-Identifier: Apache-2.0
"""Proxy handler: no ledger failure write after a completed plan, and
``Retry-After`` on a retryable Spend Guard refusal (TPK-008)."""

from __future__ import annotations

import http.client
import json
from contextlib import contextmanager

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy import server as proxy_server_module
from tokenpak.proxy import spend_guard
from tokenpak.proxy.circuit_breaker import CircuitBreakerRegistry
from tokenpak.proxy.server import ProxyServer, _send_retry_after
from tokenpak.proxy.spend_guard.contracts import GuardOutcome

pytestmark = pytest.mark.needs_proxy

_OK = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-4-8",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 3, "output_tokens": 1},
}


class _OkPool:
    def __init__(self, fail: bool = False):
        self.attempts = 0
        self.fail = fail

    def _response(self):
        self.attempts += 1
        if self.fail:
            raise RuntimeError("mock-upstream-failure")
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
            headers={"Content-Type": "application/json"},
            content=json.dumps(_OK).encode(),
        )

    def request(self, *args, **kwargs):
        return self._response()

    @contextmanager
    def stream(self, *args, **kwargs):
        response = self._response()
        try:
            yield response
        finally:
            response.close()

    def close(self):
        pass


def _start(monkeypatch, tmp_path, pool, *, guard: bool):
    registry = CircuitBreakerRegistry()
    monkeypatch.setattr(proxy_server_module, "get_circuit_breaker_registry", lambda: registry)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1" if guard else "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    proxy._connection_pool.close()
    proxy._connection_pool = pool
    proxy.start(blocking=False)
    return proxy


def _post(conn):
    conn.request(
        "POST",
        "https://api.anthropic.com/v1/messages",
        body=json.dumps(
            {
                "model": "claude-sonnet-4-8",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ),
        headers={"Content-Type": "application/json", "x-api-key": "mock-client-key"},
    )
    return conn.getresponse()


@pytest.mark.parametrize(
    ("fail", "complete_write_fails"),
    [(False, False), (True, False), (False, True)],
    ids=["completed", "failed", "completion-write-failed"],
)
def test_fail_plan_runs_only_for_a_plan_that_did_not_complete(
    monkeypatch, tmp_path, fail, complete_write_fails
):
    calls = {"begin": 0, "complete": 0, "fail": 0}
    for name, key in (
        ("_execution_ledger_begin_plan", "begin"),
        ("_execution_ledger_complete_plan", "complete"),
        ("_execution_ledger_fail_plan", "fail"),
    ):
        original = getattr(proxy_server_module, name)

        def wrapped(*args, _original=original, _key=key, **kwargs):
            calls[_key] += 1
            if _key == "complete" and complete_write_fails:
                return False  # complete_plan's fail-open path
            return _original(*args, **kwargs)

        monkeypatch.setattr(proxy_server_module, name, wrapped)

    pool = _OkPool(fail=fail)
    proxy = _start(monkeypatch, tmp_path, pool, guard=False)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        response = _post(conn)
        response.read()
        assert response.status == (502 if fail else 200)
        # A second request on the same connection starts only after the
        # first handler, including its ``finally`` block, has returned.
        conn.request("GET", "/trace/last")
        conn.getresponse().read()
    finally:
        conn.close()
        proxy.stop()
    assert pool.attempts == 1
    assert calls["begin"] == 1
    if fail:
        assert calls == {"begin": 1, "complete": 0, "fail": 1}
    elif complete_write_fails:
        # The exit safety net records the plan, as it did before the skip.
        assert calls == {"begin": 1, "complete": 1, "fail": 1}
    else:
        assert calls == {"begin": 1, "complete": 1, "fail": 0}


def test_complete_plan_reports_a_failed_write(monkeypatch, tmp_path):
    import sqlite3

    from tokenpak.proxy import execution_ledger

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr(execution_ledger, "_enabled", lambda: True)
    monkeypatch.setattr(execution_ledger, "_db_path", lambda: tmp_path / "execution_ledger.db")
    execution_ledger.begin_plan("plan-1", request_id="r")
    assert execution_ledger.complete_plan("plan-1") is True
    assert execution_ledger.complete_plan("") is True

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(execution_ledger, "_connect", locked)
    assert execution_ledger.complete_plan("plan-2") is False
    monkeypatch.setattr(execution_ledger, "_enabled", lambda: False)
    assert execution_ledger.complete_plan("plan-2") is True


def test_busy_guard_store_returns_503_with_retry_after(monkeypatch, tmp_path):
    busy = spend_guard._state_busy_outcome(Exception("database is locked"), retries=3)
    monkeypatch.setattr(spend_guard, "evaluate", lambda *a, **k: busy)
    pool = _OkPool()
    proxy = _start(monkeypatch, tmp_path, pool, guard=True)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        response = _post(conn)
        body = json.loads(response.read())
        assert response.status == 503
        assert response.getheader("Retry-After") == "5"
        assert body["error"]["retryable"] is True
    finally:
        conn.close()
        proxy.stop()
    assert pool.attempts == 0


def test_a_budget_block_has_no_retry_after(monkeypatch, tmp_path):
    blocked = GuardOutcome(kind="block", response_body=b'{"error": {}}', http_status=402)
    monkeypatch.setattr(spend_guard, "evaluate", lambda *a, **k: blocked)
    pool = _OkPool()
    proxy = _start(monkeypatch, tmp_path, pool, guard=True)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        response = _post(conn)
        response.read()
        assert response.status == 402
        assert response.getheader("Retry-After") is None
    finally:
        conn.close()
        proxy.stop()
    assert pool.attempts == 0


class _Headers:
    def __init__(self):
        self.sent = []

    def send_header(self, name, value):
        self.sent.append((name, value))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (5, [("Retry-After", "5")]),
        (0, [("Retry-After", "0")]),
        (10**400, [("Retry-After", str(10**400))]),
        (None, []),
        (-1, []),
        (True, []),
        (False, []),
        (5.0, []),
        (float("nan"), []),
        (float("inf"), []),
        ("5", []),
        ([], []),
        ({}, []),
    ],
)
def test_send_retry_after_accepts_only_non_negative_ints(value, expected):
    handler = _Headers()

    class Outcome:
        retry_after_seconds = value

    _send_retry_after(handler, Outcome())
    assert handler.sent == expected


def test_send_retry_after_ignores_an_outcome_without_the_field():
    handler = _Headers()
    _send_retry_after(handler, object())
    assert handler.sent == []
