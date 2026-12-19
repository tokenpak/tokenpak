# SPDX-License-Identifier: Apache-2.0
"""SDK requests, response metadata and exceptions without upstream HTTP calls."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import requests

from tokenpak.proxy.bootstrap import _resolve_session_id
from tokenpak.proxy.spend_guard.tip_header import parse_tip_header
from tokenpak.sdk import (
    AnthropicAdapter,
    AsyncTokenPakClient,
    OpenAIAdapter,
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakClient,
    TokenPakConfigError,
    TokenPakTimeoutError,
    parse_control_plane_error,
    parse_reroute_headers,
    tip_directive,
    wrap_anthropic,
)

MESSAGES = [{"role": "user", "content": [{"type": "text", "text": "測試"}]}]
OPTIONS = {"model": "example", "messages": MESSAGES, "system": "instructions"}
CALLS = [
    ("health", {}, "/health"),
    ("status", {}, "/status"),
    ("stats", {}, "/stats"),
    ("savings", {"since": "2026-01-01"}, "/savings"),
    ("count_tokens", OPTIONS, "/v1/messages/count_tokens"),
    ("forecast", {**OPTIONS, "max_tokens": 120, "session_id": "other"}, "/v1/messages/forecast"),
    ("reroute", {**OPTIONS, "drift": 0.2, "include_handoff": False}, "/v1/messages/reroute"),
    ("session_economics", {"session_id": "second"}, "/v1/messages/session-economics"),
    ("cache_audit", {"hours": None, "model": "a b"}, "/v1/cache-audit"),
    ("list_handoffs", {"limit": 3, "session_id": "abc"}, "/v1/paks/handoffs"),
    ("handoffs", {"limit": 1}, "/v1/paks/handoffs"),
]


def test_all_sync_and_async_methods_have_matching_public_signatures():
    sync = {
        key for key, fn in vars(TokenPakClient).items() if not key.startswith("_") and callable(fn)
    }
    asynchronous = {
        key
        for key, fn in vars(AsyncTokenPakClient).items()
        if not key.startswith("_") and callable(fn)
    }
    assert sync - {"close"} == asynchronous - {"aclose"} == {name for name, _, _ in CALLS}
    for name in sync - {"close"}:
        assert inspect.signature(getattr(TokenPakClient, name)) == inspect.signature(
            getattr(AsyncTokenPakClient, name)
        )


@pytest.mark.parametrize(("method", "options", "path"), CALLS)
def test_sync_and_async_send_identical_requests(method, options, path):
    received = []

    def record(request):
        received.append((request.method, request.url, request.headers, request.content))
        return httpx.Response(200, json={"ok": True}, headers={"X-TokenPak-Request-ID": "req-19"})

    kw = dict(
        base_url="https://local.invalid/dev/",
        auth_token="",
        session_id="default",
        agent_id="tester",
    )
    with httpx.Client(transport=httpx.MockTransport(record)) as transport:
        with TokenPakClient(http_client=transport, **kw) as sync:
            assert getattr(sync, method)(**options) == {"ok": True}
            assert sync.last_request_id == "req-19"
        assert not transport.is_closed
        assert str(transport.base_url) == ""

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as transport:
            async with AsyncTokenPakClient(http_client=transport, **kw) as client:
                assert await getattr(client, method)(**options) == {"ok": True}
                assert client.last_request_id == "req-19"
            assert not transport.is_closed

    asyncio.run(run())
    assert len(received) == 2 and received[0] == received[1]
    verb, url, headers, payload = received[0]
    assert url.path == "/dev" + path and url.host == "local.invalid"
    assert headers["x-tokenpak-agent"] == "tester"
    expected = options.get("session_id", "default") if verb == "POST" else "default"
    assert headers["x-tokenpak-session"] == expected
    if method == "count_tokens":
        assert verb == "POST" and json.loads(payload) == OPTIONS
    if method == "cache_audit":
        assert url.params["hours"] == "all" and url.params["model"] == "a b"


def test_injected_client_base_with_no_explicit_override_and_fresh_metadata():
    def respond(request):
        assert request.url.host == "client.invalid" and request.url.path.startswith("/base/")
        if request.url.path.endswith("stats"):
            raise httpx.ReadTimeout("stub timeout")
        return httpx.Response(
            200, json={}, headers={"X-TokenPak-Reroute": "reroute", "X-Request-ID": "first"}
        )

    with httpx.Client(
        base_url="https://client.invalid/base", transport=httpx.MockTransport(respond)
    ) as http:
        with TokenPakClient(http_client=http, auth_token="") as client:
            client.health()
            assert client.last_reroute.should_reroute and client.last_request_id == "first"
            with pytest.raises(TokenPakTimeoutError):
                client.stats()
            assert client.last_reroute is None and client.last_request_id is None


@pytest.mark.parametrize(
    ("code", "error"),
    [
        (302, TokenPakAdapterError),
        (401, TokenPakAuthError),
        (403, TokenPakAuthError),
        (500, TokenPakAdapterError),
    ],
)
def test_errors_are_never_reported_as_a_successful_document(code, error):
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(code, json={}))
    ) as http:
        with TokenPakClient(http_client=http, auth_token="") as client:
            with pytest.raises(error) as exc:
                client.health()
            assert exc.value.status_code == code


@pytest.mark.parametrize(
    "bad", [False, True, None, "", {}, [3], float("nan"), float("inf"), 10**400]
)
def test_invalid_optional_fields_never_hide_a_typed_error(bad):
    body = {
        "error": {
            "type": "tokenpak_reroute_recommended",
            "savings_usd": bad,
            "savings_pct": bad,
            "topic_drift": bad,
            "break_even_turns": bad,
            "tokens_shed": bad,
        }
    }
    err = parse_control_plane_error(402, body)
    assert isinstance(err, SessionRerouteError)
    assert err.raw is body and err.topic_drift == {}
    assert err.savings_usd == err.savings_pct == 0 and err.break_even_turns is None
    body = {
        "error": {
            "type": "tokenpak_spend_guard_blocked",
            "retryable": "false",
            "projected_cost_usd": bad,
            "projected_input_tokens": bad,
        }
    }
    err = parse_control_plane_error(402, body)
    assert isinstance(err, SpendGuardBlockedError) and not err.retryable
    assert err.projected_cost_usd is None and err.projected_input_tokens is None


def test_reroute_headers_ignore_invalid_numbers_and_normalize_case():
    summary = parse_reroute_headers(
        {
            "X-TOKENPAK-REROUTE": " REROUTE ",
            "X-TokenPak-Reroute-Savings-USD": "nan",
            "X-TokenPak-Reroute-Savings-Pct": "Inf",
            "X-TokenPak-Reroute-Break-Even-Turns": "-5",
            "X-Request-ID": "tag",
        }
    )
    assert summary.should_reroute and summary.request_id == "tag"
    assert summary.savings_usd is summary.savings_pct is summary.break_even_turns is None
    assert parse_reroute_headers({}) is None
    assert parse_reroute_headers(Mock()) is None
    assert _resolve_session_id({"X-TOKENPAK-SESSION": "  sdk  "}, "fallback") == "sdk"
    assert _resolve_session_id({"X-TokenPak-Session": "  "}, "fallback") == "fallback"


@pytest.mark.parametrize("adapter", [AnthropicAdapter, OpenAIAdapter])
def test_adapter_metadata_is_cleared_on_each_attempt(monkeypatch, adapter):
    client = adapter("http://test.invalid", api_key="fixture")
    first = Mock(
        status_code=200,
        ok=True,
        headers={"X-TOKENPAK-REQUEST-ID": "a", "X-TokenPak-Reroute": "reroute"},
    )
    first.json.return_value = {"ok": True}
    second = Mock(status_code=200, ok=True, headers={})
    second.json.return_value = {"ok": True}
    post = Mock(side_effect=[first, second, first, requests.exceptions.Timeout()])
    monkeypatch.setattr(requests, "post", post)
    assert client.send({}) == {"ok": True}
    assert client.last_request_id == "a" and client.last_reroute.should_reroute
    client.send({})
    assert client.last_request_id is client.last_reroute is None
    client.send({})
    with pytest.raises(TokenPakTimeoutError):
        client.send({})
    assert client.last_request_id is client.last_reroute is None


@pytest.mark.parametrize(
    "bad",
    [
        {"max_cost": float("nan")},
        {"max_cost_usd": float("inf")},
        {"max_cost": -1},
        {"max_cost": True},
        {"max_tokens": True},
        {"max_tokens": -3},
        {"max_tokens": 2.7},
        {"max_tokens": 2**53},
        {"max_tokens": 0, "max_cost": 0},
        {"max_cost": 2, "max_cost_usd": 3},
    ],
)
def test_directive_rejects_ambiguous_or_invalid_limits(bad):
    with pytest.raises(TokenPakConfigError):
        tip_directive(**bad)


@pytest.mark.parametrize("price", [0.0, 0.00001, 0.009, 2.5, 20.25])
def test_cost_caps_round_trip_without_being_rounded_up_or_down(price):
    directive, remainder = parse_tip_header(tip_directive(max_cost=price) + " hello")
    assert directive and math.isclose(directive.max_cost_usd, price) and remainder == "hello"


def test_wrapper_delivers_one_callback_per_response_and_preserves_signature():
    signals = []
    transport = SimpleNamespace(event_hooks={"response": []}, headers={})

    def create(model, content=""):
        response = SimpleNamespace(headers={"X-TokenPak-Reroute": "reroute"} if content else {})
        for hook in transport.event_hooks["response"]:
            hook(response)
        return response

    provider = SimpleNamespace(
        messages=SimpleNamespace(create=create), _client=transport, base_url=""
    )
    wrap_anthropic(
        provider, auth_token="", base_url="http://test.invalid", on_reroute=signals.append
    )
    try:
        assert inspect.signature(provider.messages.create) == inspect.signature(create)
        provider.messages.create("model", "first")
        provider.messages.create("model", "second")
        assert len(signals) == 2
        provider.messages.create("model")
        assert provider.tokenpak_last_reroute is None
    finally:
        provider.tokenpak.close()
