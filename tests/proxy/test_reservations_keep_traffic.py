# SPDX-License-Identifier: Apache-2.0
"""One request with unknown usage must not stop the requests after it.

Each case sends one request to a local stand-in for the provider, and then a
normal one, through the request path of the proxy with ``reservations_enabled``.
"""

import json
import sqlite3
import time
from contextlib import closing
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, server
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.spend_guard import usage_anchor

CLAUDE = "https://api.anthropic.com/v1/messages"
CHAT = "https://api.openai.com/v1/chat/completions"
RESPONSES = "https://api.openai.com/v1/responses"


def claude(text="hello", **extra):
    messages = [{"role": "user", "content": text}]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages, **extra}


def chat(**extra):
    messages = [{"role": "user", "content": "hello"}]
    return {"model": "gpt-5.4", "max_completion_tokens": 16, "messages": messages, **extra}


GPT_TEXT = {"model": "gpt-5.4", "max_output_tokens": 16, "input": "hello"}
CLAUDE_USAGE = {
    "input_tokens": 5,
    "output_tokens": 1,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "service_tier": "standard",
    "inference_geo": "global",
}
CLAUDE_ANSWER = {
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-4-6",
    "content": [],
    "usage": CLAUDE_USAGE,
    "stop_reason": "end_turn",
}
CHAT_USAGE = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
CHAT_PART = {
    "id": "c",
    "model": "gpt-5.4",
    "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}],
}


def answer(code=200, /, **body):
    return lambda: httpx.Response(code, json=body)


def stream(*events, lost=False):
    def parts():
        for event in events:
            yield (
                b"data: "
                + (event if type(event) is bytes else json.dumps(event).encode())
                + b"\n\n"
            )
        if lost:
            raise httpx.ReadError("lost")

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            return parts()

    headers = {"content-type": "text/event-stream"}
    return lambda: httpx.Response(200, stream=Stream(), headers=headers)


def lost():
    raise httpx.ReadError("lost")


NORMAL = (CLAUDE, claude(), answer(**CLAUDE_ANSWER))
START = {"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": CLAUDE_USAGE}}
CASES = {
    "claude": NORMAL,
    "claude, no cache counts": (
        CLAUDE,
        claude(),
        answer(**{**CLAUDE_ANSWER, "usage": {"input_tokens": 5, "output_tokens": 1}}),
    ),
    "claude, stream without an end": (CLAUDE, claude(stream=True), stream(START)),
    "claude, lost stream": (CLAUDE, claude(stream=True), stream(START, lost=True)),
    "claude, lost connection": (CLAUDE, claude(), lost),
    "claude, rate limit": (CLAUDE, claude(), answer(429, type="error")),
    "claude, bad request": (CLAUDE, claude(), answer(400, type="error")),
    "claude, server error": (CLAUDE, claude(), answer(500, type="error")),
    "chat": (
        CHAT,
        chat(),
        answer(
            id="c",
            model="gpt-5.4",
            choices=[{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
            usage=CHAT_USAGE,
        ),
    ),
    "chat, stream with usage": (
        CHAT,
        chat(stream=True, stream_options={"include_usage": True}),
        stream(CHAT_PART, {**CHAT_PART, "choices": [], "usage": CHAT_USAGE}, b"[DONE]"),
    ),
    "chat, stream without usage": (CHAT, chat(stream=True), stream(CHAT_PART, b"[DONE]")),
    "responses": (
        RESPONSES,
        GPT_TEXT,
        answer(
            id="r",
            model="gpt-5.4",
            status="completed",
            output=[],
            usage={"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
        ),
    ),
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    usage_anchor.reset_for_testing()
    assert monitor_module._stop_db_write_queue(timeout=3)
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr(
        circuit_breaker, "_rl_registry", circuit_breaker.RateLimitCircuitBreakerRegistry()
    )
    config = tmp_path / "config.json"
    guard = tmp_path / "guard.db"
    base = {
        "enabled": True,
        "reservations_enabled": True,
        "audit_db_path": str(guard),
        "rolling_caps_per_agent_max_cost_usd": 0,
        "rolling_caps_per_agent_max_tokens_total": 0,
        "rolling_caps_per_fleet_max_cost_usd": 0,
        "rolling_caps_per_fleet_max_tokens_total": 0,
    }
    for key, value in {
        "TOKENPAK_HOME": str(tmp_path / "state"),
        "TOKENPAK_CONFIG": str(config),
        "TOKENPAK_CAPSULE_BUILDER": "0",
        "TOKENPAK_UPSTREAM_RETRIES": "0",
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    next_answer = []
    proxy = server.ProxyServer(port=0)
    proxy._connection_pool._make_client = lambda *_, **__: httpx.Client(
        transport=httpx.MockTransport(lambda _: next_answer[0]())
    )

    def send(case, **settings):
        url, body, reply = case
        config.write_text(json.dumps({"spend_guard": {**base, **settings}}))
        next_answer[:] = [reply]
        raw = json.dumps(body).encode()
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
        handler.path, handler.client_address = url, ("127.0.0.1", 12345)
        handler.rfile, handler.wfile = BytesIO(raw), BytesIO()
        statuses = []
        handler.send_response = lambda status, *_: statuses.append(status)
        handler.send_header = lambda *_: None
        handler.end_headers = lambda: None
        handler._proxy_to(url, "POST")
        assert proxy.monitor.flush(timeout=3)
        return statuses[-1], handler.wfile.getvalue()

    def change(statement, *values):
        with closing(sqlite3.connect(guard)) as conn, conn:
            return conn.execute(statement, values).fetchall()

    yield SimpleNamespace(send=send, guard=change, ledger=str(tmp_path / "monitor.db"))
    proxy.stop()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None
    usage_anchor.reset_for_testing()


CAPS = {
    "tokens": {"rolling_caps_per_fleet_max_tokens_total": 1_000_000},
    "cost": {"rolling_caps_per_fleet_max_cost_usd": 100},
}


@pytest.mark.parametrize("cap", CAPS)
@pytest.mark.parametrize("name", CASES)
def test_the_next_requests_go_through(world, name, cap):
    world.send(CASES[name], **CAPS[cap])
    status, body = world.send(NORMAL, **CAPS[cap])
    assert status == 200, body
    world.guard("UPDATE budget_reservations SET expires_at = ?", time.time() - 1)
    status, body = world.send(NORMAL, **CAPS[cap])
    assert status == 200, body


@pytest.mark.parametrize("cap", CAPS)
def test_a_request_that_was_sent_twice_lets_the_next_one_through(world, monkeypatch, cap):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "2")
    first = [answer(503, type="error")]
    url, body, normal = NORMAL
    assert (
        world.send((url, body, lambda: (first.pop() if first else normal)()), **CAPS[cap])[0] == 200
    )
    assert not first
    assert world.send(NORMAL, **CAPS[cap])[0] == 200


@pytest.mark.parametrize(
    "name", ["claude, rate limit", "claude, bad request", "claude, server error"]
)
def test_a_refused_request_uses_nothing_of_the_cap(world, name):
    url, _, reply = CASES[name]
    cap = {"rolling_caps_per_fleet_max_tokens_total": 8_000}
    large = claude("word " * 4_000)  # two of them do not fit under the cap
    sent = [world.send((url, large, reply), **cap)[0] for _ in range(2)]
    assert 402 not in sent
    assert world.send((CLAUDE, large, NORMAL[2]), **cap)[0] == 200


@pytest.mark.parametrize("name", ["chat", "responses", "claude, no cache counts"])
def test_a_request_without_complete_usage_still_counts(world, name):
    """Its projection stops to count, and the numbers in its row start."""
    cap = {"rolling_caps_per_fleet_max_tokens_total": 60}
    sent = [world.send(CASES[name], **cap)[0] for _ in range(12)]
    assert sent[0] == 200 and sent[-1] == 402
    assert 60 - 30 <= 6 * sent.count(200) <= 60
    assert {row[0] for row in world.guard("SELECT status FROM budget_reservations")} == {"settled"}


@pytest.mark.parametrize(
    "reply",
    [lost, answer(502, type="error"), answer(504, type="error")],
    ids=["lost", "502", "504"],
)
def test_a_lost_request_holds_its_projection_until_the_time_limit(world, reply):
    url = CLAUDE
    cap = {"rolling_caps_per_fleet_max_tokens_total": 6_000}
    assert world.send((url, claude("word " * 4_000), reply), **cap)[0] != 200
    assert world.send((CLAUDE, claude("word " * 2_000), NORMAL[2]), **cap)[0] == 402
    world.guard("UPDATE budget_reservations SET expires_at = ?", time.time() - 1)
    assert world.send((CLAUDE, claude("word " * 2_000), NORMAL[2]), **cap)[0] == 200


@pytest.mark.parametrize("retries", ["0", "2"])
def test_a_request_that_did_not_reach_the_provider_holds_nothing(world, monkeypatch, retries):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", retries)

    def not_reached():
        raise httpx.ConnectError("not reached")

    cap = {"rolling_caps_per_fleet_max_tokens_total": 6_000}
    large = claude("word " * 4_000)
    for _ in range(2):
        assert world.send((CLAUDE, large, not_reached), **cap)[0] not in (200, 402)
    assert world.send((CLAUDE, large, NORMAL[2]), **cap)[0] == 200


@pytest.mark.parametrize("tip", ["allow=once", "allow=15m", "allow=session", "bypass=on"])
def test_no_directive_skips_the_rolling_caps(world, tip):
    case = (CLAUDE, claude(f"[TIP: {tip}] go"), NORMAL[2])
    status, body = world.send(case, rolling_caps_per_fleet_max_tokens_total=1)
    assert status == 402
    assert json.loads(body)["error"]["type"] == "tokenpak_spend_guard_reservation_blocked"
    assert world.send(case, rolling_caps_per_fleet_max_tokens_total=1_000)[0] == 200


def test_a_history_from_before_the_switch_does_not_stop_the_first_request(world):
    assert world.send(NORMAL, reservations_enabled=False)[0] == 200
    with closing(sqlite3.connect(world.ledger)) as conn:
        assert conn.execute("SELECT guard_price_json FROM requests").fetchall() == [(None,)]
    assert world.send(NORMAL, **CAPS["cost"])[0] == 200
