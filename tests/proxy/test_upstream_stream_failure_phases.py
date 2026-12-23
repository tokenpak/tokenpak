# SPDX-License-Identifier: Apache-2.0
"""Offline coverage for upstream stream failure phases in pipeline traces."""

import http.client
import json
from contextlib import contextmanager
from threading import Event

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy import inflight_registry
from tokenpak.proxy import server as proxy_server_module
from tokenpak.proxy.circuit_breaker import CircuitBreakerRegistry
from tokenpak.proxy.server import ProxyServer

pytestmark = pytest.mark.needs_proxy
_BODY_CHUNK = b"data: mock-upstream-body\n\n"


class _FailingBody(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks
        raise httpx.ReadError("mock-upstream-error-detail")


class _MockPool:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.attempts = 0

    @contextmanager
    def stream(self, *args, **kwargs):
        self.attempts += 1
        status, chunks = next(self.responses)
        if status is None:
            raise httpx.ConnectError("mock-upstream-error-detail")
        if status == 0:
            raise httpx.ReadError("mock-upstream-error-detail")
        response = httpx.Response(
            status,
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
            headers={"Content-Type": "text/event-stream"},
            stream=_FailingBody(chunks),
        )
        try:
            yield response
        finally:
            response.close()

    def close(self):
        pass


@pytest.mark.parametrize(
    ("responses", "phases", "status"),
    [
        (
            [(None, ()), (None, ())],
            ["before_response_headers", "before_response_headers"],
            502,
        ),
        ([(0, ())], ["before_response_headers"], 502),
        (
            [(None, ()), (200, (b"",))],
            ["before_response_headers", "before_first_body_chunk"],
            200,
        ),
        ([(200, (_BODY_CHUNK,))], ["after_body_chunk"], 200),
        (
            [(503, (_BODY_CHUNK,)), (200, (b"",))],
            ["after_body_chunk", "before_first_body_chunk"],
            200,
        ),
    ],
    ids=[
        "before-headers",
        "unknown-outcome",
        "after-empty-chunk",
        "after-body-chunk",
        "retry-drain",
    ],
)
def test_upstream_stream_failure_phases(monkeypatch, tmp_path, responses, phases, status):
    registry = CircuitBreakerRegistry()
    monkeypatch.setattr(proxy_server_module, "get_circuit_breaker_registry", lambda: registry)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "2")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0.01")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    pool = _MockPool(responses)
    proxy._connection_pool.close()
    proxy._connection_pool = pool
    proxy.start(blocking=False)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        conn.request(
            "POST",
            "https://api.anthropic.com/v1/messages",
            body=json.dumps({"model": "claude-sonnet-4-8", "stream": True, "messages": []}),
            headers={"Content-Type": "application/json", "x-api-key": "mock-client-key"},
        )
        response = conn.getresponse()
        assert response.status == status
        assert response.read().startswith(_BODY_CHUNK) == (responses[0][0] == 200)
        assert pool.attempts == len(responses)

        conn.request("GET", "/trace/last")
        response = conn.getresponse()
        trace = json.loads(response.read())
        assert trace["status"] == "error"
        assert trace["model"] == "claude-sonnet-4-8"
        assert [
            stage["details"]
            for stage in trace["stages"]
            if stage["name"] == "upstream_stream_failure"
        ] == [{"attempt": attempt, "phase": phase} for attempt, phase in enumerate(phases, start=1)]
        assert all(stage["name"] != "upstream_attempt_unrecorded" for stage in trace["stages"])
        for private_value in (
            "mock-client-key",
            "mock-upstream-error-detail",
            "mock-upstream-body",
        ):
            assert private_value not in json.dumps(trace)
    finally:
        conn.close()
        proxy.stop()


class _UnrecordedPool:
    attempts = 0

    def request(self, *args, **kwargs):
        self.attempts += 1
        raise RuntimeError("mock-private-exception-detail")

    @contextmanager
    def stream(self, *args, **kwargs):
        yield self.request(*args, **kwargs)

    def close(self):
        pass


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("trace_mode", ["enabled", "disabled", "broken_sink"])
def test_attempt_exit_without_recorded_outcome(monkeypatch, tmp_path, streaming, trace_mode):
    # The in-flight registry finish() is the last cleanup step on every exit
    # path, so it signals that the handler's exit safety nets have run.
    cleaned_up = Event()
    original_finish = inflight_registry.finish

    def finish(*args, **kwargs):
        try:
            return original_finish(*args, **kwargs)
        finally:
            cleaned_up.set()

    monkeypatch.setattr(inflight_registry, "finish", finish)
    original_fail_plan = proxy_server_module._execution_ledger_fail_plan
    fail_plan_reasons = []

    def fail_plan(*args, **kwargs):
        fail_plan_reasons.append(kwargs.get("reason"))
        return original_fail_plan(*args, **kwargs)

    monkeypatch.setattr(proxy_server_module, "_execution_ledger_fail_plan", fail_plan)
    original_begin_plan = proxy_server_module._execution_ledger_begin_plan
    begun_plans = []

    def begin_plan(*args, **kwargs):
        begun_plans.append(args[0] if args else kwargs.get("plan_id"))
        return original_begin_plan(*args, **kwargs)

    monkeypatch.setattr(proxy_server_module, "_execution_ledger_begin_plan", begin_plan)
    registry = CircuitBreakerRegistry()
    monkeypatch.setattr(proxy_server_module, "get_circuit_breaker_registry", lambda: registry)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    if trace_mode == "disabled":
        proxy._intercept_hosts = set()
    elif trace_mode == "broken_sink":

        def broken_store(trace):
            raise RuntimeError("mock-trace-store-failure")

        monkeypatch.setattr(proxy.trace_storage, "store", broken_store)
    pool = _UnrecordedPool()
    proxy._connection_pool.close()
    proxy._connection_pool = pool
    proxy.start(blocking=False)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        conn.request(
            "POST",
            "https://api.anthropic.com/v1/messages",
            body=json.dumps(
                {
                    "model": "claude-sonnet-4-8",
                    "stream": streaming,
                    "messages": [{"role": "user", "content": "mock-private-request-content"}],
                }
            ),
            headers={"Content-Type": "application/json", "x-api-key": "mock-private-key"},
        )
        response = conn.getresponse()
        assert response.status == 502
        response.read()
        assert pool.attempts == 1
        assert cleaned_up.wait(5), "handler cleanup did not run"
        # The exit safety net fails only a plan this request began.
        assert fail_plan_reasons == ["handler_exit_unrecorded"] * len(begun_plans)
        conn.request("GET", "/trace/last")
        response = conn.getresponse()
        raw_trace = response.read().decode()
        if trace_mode != "enabled":
            assert json.loads(raw_trace) == {"error": "no_traces"}
            return
        assert response.status == 200
        trace = json.loads(raw_trace)
        assert trace["status"] == "error"
        assert trace["model"] == "claude-sonnet-4-8"
        assert [
            stage["details"]
            for stage in trace["stages"]
            if stage["name"] == "upstream_attempt_unrecorded"
        ] == [{"attempt": 1, "streaming": streaming, "reason": "handler_exit_unrecorded"}]
        for private_value in (
            "mock-private-exception-detail",
            "mock-private-request-content",
            "mock-private-key",
        ):
            assert private_value not in raw_trace
    finally:
        conn.close()
        proxy.stop()
