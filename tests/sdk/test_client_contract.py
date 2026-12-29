# SPDX-License-Identifier: Apache-2.0
"""What the Python clients send, and what they keep of an answer. No network."""

from __future__ import annotations

import asyncio
import io
import math
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import requests

from tokenpak.proxy.tokenpak_guard.tip_header import parse_tip_header
from tokenpak.sdk import (
    AnthropicAdapter,
    AsyncTokenPakClient,
    OpenAIAdapter,
    TokenPakAdapterError,
    TokenPakClient,
    TokenPakConfigError,
    TokenPakTimeoutError,
    parse_reroute_headers,
    tip_directive,
)
from tokenpak.sdk.claude_cli import ClaudeCLIAdapter
from tokenpak.sdk.generic import GenericAdapter
from tokenpak.sdk.openclaw import OpenClawAdapter

BOTH = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


def _calls(is_async: bool, respond: Any, *methods: str, http_base: str = "", **options: Any):
    """Call ``methods`` on one client. Gives the client and each answer or error."""
    transport = httpx.MockTransport(respond)
    results: list[Any] = []
    if not is_async:
        with httpx.Client(transport=transport, base_url=http_base) as http:
            client = TokenPakClient(http_client=http, **options)
            for name in methods:
                try:
                    results.append((getattr(client, name)(), client.last_reroute))
                except TokenPakAdapterError as exc:
                    results.append((exc, client.last_reroute))
        return client, results

    async def run() -> Any:
        async with httpx.AsyncClient(transport=transport, base_url=http_base) as http:
            client = AsyncTokenPakClient(http_client=http, **options)
            for name in methods:
                try:
                    results.append((await getattr(client, name)(), client.last_reroute))
                except TokenPakAdapterError as exc:
                    results.append((exc, client.last_reroute))
            return client

    return asyncio.run(run()), results


@BOTH
@pytest.mark.parametrize(
    ("base_url", "http_base", "expected"),
    [
        ("http://proxy.invalid/dev/", "", "http://proxy.invalid/dev"),
        (None, "http://client.invalid/base", "http://client.invalid/base"),
        ("http://proxy.invalid", "http://client.invalid", "http://client.invalid"),
        (None, "", "http://127.0.0.1:8766"),
    ],
    ids=["argument", "client", "client_wins", "default"],
)
def test_requests_go_to_the_address_that_base_url_names(
    base_url, http_base, expected, is_async, monkeypatch
):
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    monkeypatch.delenv("TOKENPAK_PORT", raising=False)
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, str(request.url)))
        return httpx.Response(200, json={"ok": True})

    client, results = _calls(
        is_async, respond, "health", "session_economics", http_base=http_base, base_url=base_url
    )
    assert client.base_url == expected
    assert [found for found, _ in results] == [{"ok": True}] * 2
    assert sent == [
        ("GET", expected + "/health"),
        ("POST", expected + "/v1/messages/session-economics"),
    ]


@BOTH
def test_the_credentials_of_an_http_client_stay_at_its_address(is_async):
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers["x-api-key"]))
        return httpx.Response(200, json={})

    options: dict[str, Any] = {
        "base_url": "http://client.invalid",
        "headers": {"x-api-key": "fixture"},
        "transport": httpx.MockTransport(respond),
    }
    if is_async:
        async_client = AsyncTokenPakClient(
            "http://proxy.invalid", http_client=httpx.AsyncClient(**options)
        )
        asyncio.run(async_client.health())
        asyncio.run(async_client.session_economics())
        address = async_client.base_url
    else:
        client = TokenPakClient("http://proxy.invalid", http_client=httpx.Client(**options))
        client.health()
        client.session_economics()
        address = client.base_url
    assert address == "http://client.invalid"
    assert seen == [("client.invalid", "fixture")] * 2


@BOTH
def test_a_request_without_an_answer_leaves_no_earlier_recommendation(is_async):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stats":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={}, headers={"X-TokenPak-Reroute": "reroute"})

    _, results = _calls(is_async, respond, "health", "stats", base_url="http://proxy.invalid")
    assert results[0][1].should_reroute
    assert isinstance(results[1][0], TokenPakTimeoutError) and results[1][1] is None


@BOTH
def test_a_refusal_keeps_its_own_recommendation(is_async):
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={}, headers={"X-TokenPak-Reroute": "reroute"})

    _, results = _calls(is_async, respond, "health", base_url="http://proxy.invalid")
    assert isinstance(results[0][0], TokenPakAdapterError) and results[0][1].should_reroute


_TARGET = "http://other.invalid/next?key=in-the-target"
_REDIRECTS = pytest.mark.parametrize("status", [301, 302, 303, 307, 308])


def _is_redirect_error(error: Any, status: int) -> bool:
    text = f"{error} {error!r} {error.__cause__!r}"
    return error.status_code == status and "other.invalid" not in text and "key=" not in text


@BOTH
@_REDIRECTS
def test_a_redirect_is_no_answer_and_is_not_followed(status, is_async):
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        return httpx.Response(status, headers={"Location": _TARGET})

    kind: Any = httpx.AsyncClient if is_async else httpx.Client
    http = kind(
        transport=httpx.MockTransport(respond),
        headers={"X-Own-Key": "fixture"},
        follow_redirects=True,
    )
    client: Any = (AsyncTokenPakClient if is_async else TokenPakClient)(
        "http://proxy.invalid", http_client=http
    )
    message = [{"role": "user", "content": "private"}]
    calls: list[tuple[str, tuple[Any, ...]]] = [
        ("health", ()),
        ("status", ()),
        ("stats", ()),
        ("savings", ()),
        ("cache_audit", ()),
        ("list_handoffs", ()),
        ("session_economics", ()),
        ("forecast", ("example", message)),
        ("reroute", ("example", message)),
    ]
    if not is_async:
        calls.append(("count_tokens", ("example", message)))
    for name, args in calls:
        with pytest.raises(TokenPakAdapterError) as caught:
            pending = getattr(client, name)(*args)
            if is_async:
                asyncio.run(pending)
        assert _is_redirect_error(caught.value, status), name
    assert sent == ["proxy.invalid"] * len(calls)
    assert http.follow_redirects is True  # The setting of the user stays.


@BOTH
def test_a_redirect_with_a_malformed_target_has_the_typed_error(is_async):
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "other:next?key=in-the-target"})

    _, results = _calls(
        is_async, respond, "health", "session_economics", base_url="http://p.invalid"
    )
    for error, _ in results:
        assert isinstance(error, TokenPakAdapterError) and "key=" not in str(error)


@_REDIRECTS
@pytest.mark.parametrize(
    ("adapter", "method"),
    [
        (AnthropicAdapter, "send"),
        (OpenAIAdapter, "send"),
        (OpenAIAdapter, "send_responses"),
        (GenericAdapter, "send"),
        (ClaudeCLIAdapter, "send"),
        (OpenClawAdapter, "send"),
    ],
)
def test_an_adapter_does_not_follow_a_redirect(adapter, method, status, monkeypatch):
    sent = []

    def respond(_self: Any, request: Any, **_: Any) -> requests.Response:
        sent.append(request.url)
        answer = requests.Response()
        answer.status_code = status if len(sent) == 1 else 200
        answer.headers["Location"] = _TARGET
        answer.raw = io.BytesIO(b"{}")
        answer.url, answer.request = request.url, request
        return answer

    def respond_httpx(_self: Any, request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(status, headers={"Location": _TARGET}, json={})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", respond)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond_httpx)
    client = adapter(base_url="http://proxy.invalid", api_key="fixture")
    with pytest.raises(TokenPakAdapterError) as caught:
        getattr(client, method)({"model": "example", "messages": []})
    assert _is_redirect_error(caught.value, status)
    assert len(sent) == 1 and sent[0].startswith("http://proxy.invalid/")


@pytest.mark.parametrize("bad", ["nan", "inf", "-Infinity", "1e999", "much"])
def test_a_saving_that_is_no_finite_number_is_left_out(bad):
    found = parse_reroute_headers(
        {
            "X-TokenPak-Reroute": "reroute",
            "X-TokenPak-Reroute-Savings-USD": bad,
            "X-TokenPak-Reroute-Savings-Pct": bad,
        }
    )
    assert found is not None and found.should_reroute
    assert found.savings_usd is None and found.savings_pct is None


@pytest.mark.parametrize("cost", [0.0, 0.00001, 0.004, 0.009, 1.999, 2.5, 20.25, 7])
def test_a_cost_limit_reaches_the_guard_as_it_is(cost):
    directive, rest = parse_tip_header(tip_directive(max_cost=cost) + " hello")
    assert directive is not None and directive.max_cost_usd == cost and rest == "hello"


@pytest.mark.parametrize("cost", [math.nan, math.inf, -math.inf, 10**400])
def test_a_cost_limit_that_is_not_finite_is_refused(cost):
    for name in ("max_cost", "max_cost_usd"):
        with pytest.raises(TokenPakConfigError):  # The guard would find no request above it.
            tip_directive(**{name: cost})


@pytest.mark.parametrize("adapter", [AnthropicAdapter, OpenAIAdapter])
def test_an_adapter_keeps_nothing_of_an_earlier_answer(monkeypatch, adapter):
    first = Mock(status_code=200, ok=True)
    first.headers = {"X-TokenPak-Request-ID": "a", "X-TokenPak-Reroute": "reroute"}
    first.json.return_value = {}
    second = Mock(status_code=200, ok=True, headers={})
    second.json.return_value = {}
    answers = [first, second, first, requests.exceptions.Timeout()]
    monkeypatch.setattr(requests, "post", Mock(side_effect=answers))
    client = adapter("http://proxy.invalid", api_key="fixture")
    client.send({})
    assert client.last_request_id == "a" and client.last_reroute.should_reroute
    client.send({})
    assert client.last_request_id is None and client.last_reroute is None
    client.send({})
    with pytest.raises(TokenPakTimeoutError):
        client.send({})
    assert client.last_request_id is None and client.last_reroute is None
