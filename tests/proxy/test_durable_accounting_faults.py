# SPDX-License-Identifier: Apache-2.0
"""What the client gets when the store of the durable reservations has a fault."""

import json
import sqlite3
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, monitor, server
from tokenpak.proxy.spend_guard import usage_anchor
from tokenpak.proxy.spend_guard.request_accounting import RequestAccounting

MODEL = "claude-sonnet-4-6"
URL = "https://api.anthropic.com/v1/messages"


@pytest.fixture
def proxy_domain(tmp_path, monkeypatch):
    usage_anchor.reset_for_testing()
    assert monitor._stop_db_write_queue(timeout=3)
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "spend_guard": {
                    "enabled": True,
                    "reservations_enabled": True,
                    "audit_db_path": str(tmp_path / "guard.db"),
                    "rolling_caps_enabled": True,
                    "rolling_caps_per_agent_max_cost_usd": 0,
                    "rolling_caps_per_fleet_max_cost_usd": 0,
                    # Every request exceeds this cap.
                    "rolling_caps_per_fleet_max_tokens_total": 1,
                }
            }
        )
    )
    for key, value in {
        "TOKENPAK_HOME": str(tmp_path / "state"),
        "TOKENPAK_CONFIG": str(config),
        "TOKENPAK_PASSTHROUGH": "1",
        "TOKENPAK_CAPSULE_BUILDER": "0",
        "TOKENPAK_UPSTREAM_RETRIES": "1",
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    received = []

    def transport(request):
        received.append(bytes(request.content))
        return httpx.Response(
            200,
            json={
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "usage": {"input_tokens": 5, "output_tokens": 1},
                "stop_reason": "end_turn",
            },
        )

    proxy = server.ProxyServer(port=0)
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(transport)
    )

    def send(payload):
        raw = json.dumps(payload).encode()
        handler = object.__new__(server._ProxyHandler)
        handler.server = SimpleNamespace(proxy_server=proxy)
        handler.headers = Message()
        for key, value in {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "x-api-key": "synthetic-only",
            "X-TokenPak-Session": "fixture",
        }.items():
            handler.headers[key] = value
        handler.path = URL
        handler.client_address = ("127.0.0.1", 12345)
        handler.rfile, handler.wfile = BytesIO(raw), BytesIO()
        statuses = []
        send.headers = []
        handler.send_response = lambda status, *args: statuses.append(status)
        handler.send_header = lambda name, value: send.headers.append((name, value))
        handler.end_headers = lambda: None
        handler._proxy_to(URL, "POST")
        return statuses[-1], handler.wfile.getvalue()

    yield send, received
    proxy.stop()
    assert monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = None
        monitor._DB_CONNECTION_PATH = None
    usage_anchor.reset_for_testing()


REQUEST = {
    "model": MODEL,
    "max_tokens": 16,
    "messages": [{"role": "user", "content": "synthetic input"}],
}


def test_rolling_cap_refuses_the_request(proxy_domain):
    send, received = proxy_domain
    status, _ = send(REQUEST)
    assert status != 200
    assert received == []


@pytest.mark.parametrize("stage", ["admit", "__init__"])
def test_lock_in_durable_accounting_is_a_retryable_503(proxy_domain, monkeypatch, stage):
    send, received = proxy_domain
    real = getattr(RequestAccounting, stage)

    def locked(self, *args, **kwargs):
        if stage == "__init__":
            real(self, *args, **kwargs)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RequestAccounting, stage, locked)
    status, body = send(REQUEST)
    assert status == 503, body
    assert ("Retry-After", "5") in send.headers
    error = json.loads(body)["error"]
    assert error["retryable"] is True and error["reason"] == "guard_state_busy"
    assert received == []


@pytest.mark.parametrize(
    "exc",
    [sqlite3.DatabaseError("database disk image is malformed"), RuntimeError("database is locked")],
)
def test_other_durable_accounting_faults_stay_a_final_402(proxy_domain, monkeypatch, exc):
    send, received = proxy_domain

    def broken(self, *args, **kwargs):
        raise exc

    monkeypatch.setattr(RequestAccounting, "admit", broken)
    status, body = send(REQUEST)
    assert status == 402, body
    assert not [h for h in send.headers if h[0].lower() == "retry-after"]
    assert json.loads(body)["error"]["retryable"] is False
    assert received == []
