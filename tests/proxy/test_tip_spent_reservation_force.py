# SPDX-License-Identifier: Apache-2.0
"""A spent one-request TIP directive does not force past durable rolling caps.

OpenAI Chat and Responses tool loops resend the user turn, so the directive is
parsed again from every loop request. Preflight consumes it on the first
request (TPK-015); the durable reservation check reads the raw body too and
must not treat the spent directive as a force override on later requests.
"""

import json
import sqlite3
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, monitor, server
from tokenpak.proxy.spend_guard import usage_anchor
from tokenpak.proxy.spend_guard.contracts import GuardOutcome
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
                    # Every request exceeds this cap unless a directive forces it.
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


def _chat_loop(turns, tip="[TIP: allow=once] "):
    messages = [{"role": "user", "content": f"{tip}synthetic input"}]
    for i in range(turns - 1):
        messages += [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "ok"},
        ]
    return {"model": MODEL, "max_tokens": 16, "messages": messages}


def test_rolling_cap_refuses_an_unforced_request(proxy_domain):
    send, received = proxy_domain
    status, _ = send(_chat_loop(1, tip=""))
    assert status != 200
    assert received == []


@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] "])
def test_spent_directive_does_not_force_a_later_tool_loop_request(proxy_domain, tip):
    send, received = proxy_domain
    status, body = send(_chat_loop(1, tip))
    assert status == 200, body
    assert len(received) == 1
    for turns in (2, 3):
        status, body = send(_chat_loop(turns, tip))
        assert status != 200, body
    assert len(received) == 1


def test_persistent_grant_still_forces_every_request(proxy_domain):
    send, received = proxy_domain
    for turns in (1, 2):
        status, body = send(_chat_loop(turns, "[TIP: allow=15m] "))
        assert status == 200, body
    assert len(received) == 2


@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] ", "[TIP: allow=15m] "])
@pytest.mark.parametrize("before", [[], ["<system-reminder>today</system-reminder>"]])
def test_a_message_behind_a_used_directive_is_not_forced(proxy_domain, monkeypatch, tip, before):
    """A client merges it there, for example after an error of the provider."""
    send, received = proxy_domain
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda _: 10_000
    )

    def merged(*texts):
        blocks = [{"type": "text", "text": text} for text in (*before, *texts)]
        return {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": blocks}]}

    question = tip + "x" * 36_000
    assert send(merged(question))[0] == 200
    assert len(received) == 1
    for texts in (["next"], ["next\n", "yes"], ["next\n", "yes\n", "yes"]):
        status, body = send(merged(question + "\n", *texts))
        assert status != 200, body
    assert len(received) == 1


def test_a_merged_directive_forces_its_own_request(proxy_domain, monkeypatch):
    send, received = proxy_domain
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda _: 10_000
    )
    blocks = [{"type": "text", "text": "x" * 36_000}]
    request = {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": blocks}]}
    assert send(request)[0] == 402
    blocks.append({"type": "text", "text": "[TIP: allow=once] go"})
    assert send(request)[0] == 200
    assert len(received) == 1


def _accounting(force):
    accounting = object.__new__(RequestAccounting)
    accounting.force = force
    return accounting


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (GuardOutcome(kind="forward", tip_spent=True), False),
        (GuardOutcome(kind="forward_modified", tip_spent=True), False),
        (GuardOutcome(kind="forward"), True),
        (SimpleNamespace(kind="forward"), True),  # an outcome without the field
        (SimpleNamespace(kind="forward", tip_spent=1), True),
        (SimpleNamespace(kind="forward", tip_spent="yes"), True),
        (SimpleNamespace(kind="forward", tip_spent=None), True),
    ],
)
def test_observe_outcome_drops_force_only_for_a_spent_directive(outcome, expected):
    accounting = _accounting(True)
    accounting.observe_outcome(outcome)
    assert accounting.force is expected


def test_observe_outcome_never_grants_force():
    accounting = _accounting(False)
    accounting.observe_outcome(GuardOutcome(kind="forward", tip_spent=False))
    assert accounting.force is False


@pytest.mark.parametrize("stage", ["admit", "__init__"])
def test_lock_in_durable_accounting_is_a_retryable_503(proxy_domain, monkeypatch, stage):
    send, received = proxy_domain
    real = getattr(RequestAccounting, stage)

    def locked(self, *args, **kwargs):
        if stage == "__init__":
            real(self, *args, **kwargs)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RequestAccounting, stage, locked)
    status, body = send(_chat_loop(1, tip=""))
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
    status, body = send(_chat_loop(1, tip=""))
    assert status == 402, body
    assert not [h for h in send.headers if h[0].lower() == "retry-after"]
    assert json.loads(body)["error"]["retryable"] is False
    assert received == []
