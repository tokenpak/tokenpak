# SPDX-License-Identifier: Apache-2.0
"""Offline coverage for upstream stream failure phases in pipeline traces."""

import http.client
import json
from contextlib import contextmanager

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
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
    ids=["before-headers", "after-empty-chunk", "after-body-chunk", "retry-drain"],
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
        assert response.read().startswith(_BODY_CHUNK) == (len(responses) == 1)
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
    finally:
        conn.close()
        proxy.stop()
