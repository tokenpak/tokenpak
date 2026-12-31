# SPDX-License-Identifier: Apache-2.0
"""What the Python clients send, and what they keep of an answer. No network."""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import requests

import tokenpak
from tokenpak import sdk
from tokenpak.proxy._handoff_seed import _LINE_DIRECTIVE
from tokenpak.proxy.tokenpak_guard import admit_final, prepare_inbound
from tokenpak.proxy.tokenpak_guard.directive import parse_and_strip_directive
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig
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
    tpk_directive,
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


# The TypeScript tests read the same table: a reason, and what the directive says.
REASONS = Path(__file__).resolve().parents[1] / "fixtures" / "directive_reasons.json"


@pytest.mark.parametrize(
    ("reason", "said"), json.loads(REASONS.read_text(encoding="utf-8")), ids=ascii
)
def test_no_part_of_a_reason_leaves_the_directive(reason, said):
    text = tpk_directive(max_cost=5, reason=reason)
    assert text == f'[TIP: max=$5.00 reason="{said}"]'
    directive, rest = parse_tip_header(text + " hello")
    assert directive is not None and rest == "hello" and directive.unknown_keys == []
    assert (directive.max_cost_usd, directive.reason or "") == (5, said.strip())
    assert _LINE_DIRECTIVE.sub("", text + "hello") == "hello"  # The reader of a handoff.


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


def test_the_earlier_names_of_the_directive_helpers_are_the_same_functions():
    assert tokenpak.tpk_directive is tokenpak.tip_directive is sdk.tpk_directive is tip_directive
    assert sdk.prepend_tpk_directive is sdk.prepend_tip_directive
    assert tpk_directive(max_cost=5) == "[TIP: max=$5.00]"  # Each proxy version reads this form.


PICTURE = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
RESULT = {"type": "tool_result", "tool_use_id": "a", "content": "42"}


@pytest.mark.parametrize(
    ("field", "kind", "block"),
    [
        ("messages", "text", PICTURE),
        ("messages", "text", {"type": "document", "source": {"type": "text", "data": "a"}}),
        ("messages", "text", RESULT),
        ("messages", "text", {"type": "image_url", "image_url": {"url": "https://example.com/a"}}),
        ("messages", "text", {"type": "input_audio", "input_audio": {"format": "wav"}}),
        ("input", "input_text", {"type": "input_image", "image_url": "https://example.com/a"}),
        ("input", "input_text", {"type": "input_file", "file_data": "data:text/plain;base64,YQ=="}),
        ("input", "input_text", {"type": "input_video", "video_url": "https://example.com/a"}),
    ],
    ids=lambda value: value["type"] if isinstance(value, dict) else value,
)
@pytest.mark.parametrize(
    "options",
    [
        *({"max_cost": 5}, {"max_tokens": 9000000}, {"max_cost": 5, "reason": "a b"}),
        *({"max_cost": 5, "allow": "once"}, {"max_cost": 5, "bypass": True}),
        *({"max_cost": 5, "reroute": "skip"}, {"max_cost": 5, "cancel": True}),
        *({"estimate": True}, {"max_cost": 5, "estimate": True}),
        *({"allow": scope} for scope in ("once", "15m", "session")),
        *({"bypass": True}, {"cancel": True}, {"reroute": "skip"}),
        {"allow": "once", "reason": "max=5 'estimate=on"},
    ],
    ids=str,
)
def test_no_directive_leaves_an_empty_text_in_a_turn_without_a_text(
    field, kind, block, options, tmp_path
):
    before = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "ok"}]
    messages = [*before, {"role": "user", "content": [block]}]
    kept, text = json.dumps(messages), tpk_directive(**options)
    out = sdk.prepend_tpk_directive(messages, text)
    assert json.dumps(messages) == kept  # The messages of the user stay as they are.
    has_limit = bool(options.keys() & {"max_cost", "max_tokens", "estimate"})
    own = [{"type": kind, "text": text}] if has_limit else []
    assert out == [*before, {"role": "user", "content": [*own, block]}]

    # What the proxy reads, and what it sends to the provider.
    request, model = json.dumps({"model": "claude-sonnet-4-6", field: out}).encode(), "claude"
    found, _ = parse_and_strip_directive(request)
    assert (found is not None) is has_limit
    if found is not None:
        assert found.max_cost_usd == options.get("max_cost")
        assert found.max_tokens == options.get("max_tokens")
        assert found.estimate_only is options.get("estimate", False)
    config = SpendGuardConfig(
        enabled=True, audit_db_path=str(tmp_path / "guard.db"), reservations_enabled=False
    )
    inbound = prepare_inbound(request, model, "session", {}, config=config)
    outcome = inbound.outcome
    if inbound.context is not None:
        outcome = admit_final(inbound.context, inbound.context.forward_body, model)
    if has_limit and (own_answer := options.keys() & {"estimate", "cancel"}):
        assert {outcome.kind} == own_answer and outcome.body is None
    else:
        assert json.loads(outcome.body)[field] == messages


@pytest.mark.parametrize("kind", [["image"], {"image": 1}, None], ids=repr)
def test_a_block_of_an_unknown_type_is_no_error(kind):
    block, text = {"type": kind}, {"type": "text", "text": "hello"}
    (out,) = sdk.prepend_tpk_directive([{"role": "user", "content": [block, text]}], TIP)
    assert out["content"] == [block, {"type": "text", "text": TIP + " hello"}]
    (out,) = sdk.prepend_tpk_directive([{"role": "user", "content": [block]}], TIP)
    assert out["content"] == [{"type": "text", "text": TIP}, block]


def test_an_item_of_a_responses_request_gets_a_block_of_its_kind():
    sound = {"type": "input_audio", "input_audio": {"format": "wav"}}
    (out,) = sdk.prepend_tpk_directive(
        [{"type": "message", "role": "user", "content": [sound]}], TIP
    )
    assert out["content"] == [{"type": "input_text", "text": TIP}, sound]


def test_a_text_of_the_turn_holds_the_directive():
    for content, expected in (
        ("hello", TIP + " hello"),
        ([PICTURE, {"type": "text", "text": "hello"}, {"type": "text", "text": "two"}], None),
    ):
        (out,) = sdk.prepend_tpk_directive([{"role": "user", "content": content}], TIP)
        text = {"type": "text", "text": TIP + " hello"}
        assert out["content"] == (expected or [PICTURE, text, content[2]])


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "assistant", "content": "hello"}],
        [{"role": "user"}],
        [{"role": "user", "content": None}],
        [{"role": "user", "content": {"type": "text", "text": "hello"}}],
        [{"role": "user", "parts": [{"text": "hello"}]}],
        [{"role": "user", "content": "first"}, {"role": "user", "parts": [{"text": "hello"}]}],
        [{"role": "user", "content": []}],
        # The proxy would leave an empty text in these.
        [{"role": "user", "content": [PICTURE]}, {"role": "assistant", "content": "The"}],
        [{"role": "user", "content": [PICTURE]}, {"role": "tool", "content": "42"}],
        [{"role": "user", "content": [PICTURE]}, {"type": "function_call_output", "output": "42"}],
    ],
    ids=json.dumps,
)
def test_a_directive_that_no_message_can_hold_is_an_error(messages):
    with pytest.raises(TokenPakConfigError, match="needs a user message"):
        sdk.prepend_tpk_directive(messages, TIP)
    for text in ("", tpk_directive(allow="once"), tpk_directive(bypass=True, reason="max=5")):
        assert sdk.prepend_tpk_directive(messages, text) == messages  # No limit gets lost.


def test_a_system_message_behind_a_turn_without_a_text_is_no_answer():
    system = {"role": "system", "content": "Be short."}
    out = sdk.prepend_tpk_directive([{"role": "user", "content": [PICTURE]}, system], TIP)
    assert out == [{"role": "user", "content": [{"type": "text", "text": TIP}, PICTURE]}, system]


# How the proxies of 1.36.0 to 1.37.1 find a directive.
EARLIER_READER = re.compile(r"^\s*\[TIP:([^\]]*)\]\s*", re.IGNORECASE)
TIP, TPK = "[TIP: max=$5.00]", "[TPK: max=$5.00]"
GUARD, ON = "/v1/spend-guard/summary", {"config": {"enabled": True}}


@contextmanager
def _asking(is_async: bool, respond: Any):
    """A client, and its ``tpk_directive`` as a plain call."""
    options: dict[str, Any] = {
        "transport": httpx.MockTransport(respond),
        "base_url": "http://proxy.invalid",
    }
    if not is_async:
        with httpx.Client(**options) as http:
            client = TokenPakClient(http_client=http)
            yield client, client.tpk_directive
        return
    with asyncio.Runner() as runner:
        http = httpx.AsyncClient(**options)
        client = AsyncTokenPakClient(http_client=http)
        yield client, lambda **limits: runner.run(client.tpk_directive(**limits))
        runner.run(http.aclose())


@BOTH
@pytest.mark.parametrize(
    ("version", "expected"),
    [
        *((v, TPK) for v in ("1.38.0", "1.38", "1.38.0.post1", "1.38.0+local.1", "1.38.1rc1")),
        *((v, TPK) for v in ("1.39.2", "1.41.0rc1", "1.41.0.dev3+g1a2b3c", "1.100.0", "2.0.0")),
        *((v, TIP) for v in ("1.38.0.dev1", "1.38.0a1", "1.38.0rc1", "1.37.1", "1.37.1.post1")),
        *((v, TIP) for v in ("1.36.0", "1.4.0", "1.5.38", "0.99.0", "", " ", "unknown", "1.x")),
        *((v, TIP) for v in ("1.41.0 or 1.37.1", "1.41.0\n1.37.1", "1.41.0\ud800", "9" * 5000)),
        *((v, TIP) for v in (None, True, 141, 1.41, math.inf, ["1.41.0"], {"version": "1.41.0"})),
    ],
    ids=lambda value: repr(value)[:24],
)
def test_a_client_writes_the_form_that_the_version_of_the_proxy_reads(version, expected, is_async):
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == GUARD:
            return httpx.Response(200, json=ON)
        assert request.url.path == "/health"
        return httpx.Response(200, content=json.dumps({"status": "ok", "version": version}))

    with _asking(is_async, respond) as (_client, directive):
        text = directive(max_cost=5)
    assert text == expected
    found, rest = parse_tip_header(text + " hello")
    assert found is not None and found.max_cost_usd == 5 and rest == "hello"
    if expected == TIP:
        assert EARLIER_READER.match(text)


CLEAR = '{"version": "1.41.0"}'


@BOTH
@pytest.mark.parametrize("version", ["1.41.0", "1.37.1", "unknown"])
def test_a_client_refuses_a_directive_that_a_proxy_without_its_guard_would_send_on(
    version, is_async
):
    asked, state = [], {"config": {"enabled": False}}

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json={"version": version} if asked[-1] == "/health" else state)

    with _asking(is_async, respond) as (client, directive):
        client.last_reroute = kept = parse_reroute_headers({"X-TokenPak-Reroute": "reroute"})
        for options in ({"estimate": True}, {"max_cost": 5}, {"max_cost": 5, "reroute": "skip"}):
            for _ in range(2):  # It asks each time, also a proxy whose version it remembers.
                with pytest.raises(TokenPakConfigError, match="guard of this proxy is off"):
                    directive(**options)
        with pytest.raises(TokenPakConfigError):
            directive(reroute="skip", reason="private")  # Reroute can be off as well.
        assert asked.count(GUARD) == 7 and client.last_reroute is kept is not None
        # Session Reroute reads this one without the guard.
        assert directive(reroute="skip")[4:] == ": reroute=skip]" and asked.count(GUARD) == 7
        state["config"]["enabled"] = True
        assert directive(max_cost=5) == (TPK if version == "1.41.0" else TIP)


@BOTH
@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("late"),
        *((200, text) for text in ("", "[]", "{}", '{"config": []}', '{"config": {}}')),
        *((200, '{"config": {"enabled": %s}}' % text) for text in ("true", "null", "0", '"off"')),
        *((status, '{"config": {"enabled": false}}') for status in (302, 401, 402, 404, 503)),
    ],
    ids=repr,
)
def test_a_proxy_that_does_not_say_that_its_guard_is_off_gets_the_directive(answer, is_async):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, text=CLEAR)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], text=answer[1])

    with _asking(is_async, respond) as (_client, directive):
        assert directive(max_cost=5) == TPK


@BOTH
@pytest.mark.parametrize(
    "answer",
    [
        *(httpx.ConnectError("refused"), httpx.ReadTimeout("late")),
        httpx.RemoteProtocolError("closed"),
        *((200, text) for text in ("", "1.41.0", '"1.41.0"', '{"status": "ok"}', f"[{CLEAR}]")),
        *((status, CLEAR) for status in (307, 401, 402, 403, 404, 503)),
    ],
    ids=repr,
)
def test_a_client_without_a_clear_answer_writes_the_form_that_each_proxy_reads(answer, is_async):
    answers, state = [answer, answer, (200, CLEAR)], {"config": {"enabled": False}}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == GUARD:
            return httpx.Response(200, json=state)
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return httpx.Response(found[0], text=found[1])

    with _asking(is_async, respond) as (_client, directive):
        with pytest.raises(TokenPakConfigError, match="guard of this proxy is off"):
            directive(max_cost=5)
        state["config"]["enabled"] = True
        assert directive(max_cost=5) == TIP
        assert directive(max_cost=5) == TPK  # It asked again.


@BOTH
def test_a_limit_stays_when_an_earlier_proxy_takes_the_place_of_a_later_one(is_async):
    versions = ["1.41.0", "1.41.0", "1.37.1"]

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=ON if request.url.path == GUARD else {"version": versions.pop(0)}
        )

    with _asking(is_async, respond) as (_client, directive):
        assert [directive(max_cost=5) for _ in range(3)] == [TPK, TPK, TIP]
        # It remembers the earlier version, and does not ask again: each version reads this.
        assert versions == [] and directive(max_cost=5) == TIP


@BOTH
def test_a_directive_of_a_client_differs_only_in_its_name(is_async):
    asked = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json={"version": "1.41.0"})

    limits = {"allow": "once", "max_cost": 0.004, "reroute": "skip", "reason": "a [TIP: b"}
    with _asking(is_async, respond) as (client, directive):
        client.last_reroute = kept = parse_reroute_headers({"X-TokenPak-Reroute": "reroute"})
        assert directive(**limits) == "[TPK:" + tpk_directive(**limits).removeprefix("[TIP:")
        assert client.last_reroute is kept is not None  # The question is no call of the user.
        asked.clear()
        assert directive() == directive(max_cost=None) == ""
        with pytest.raises(TokenPakConfigError):
            directive(max_cost=math.nan)
        with pytest.raises(TypeError):
            directive(maximum=5)
    assert asked == []  # Without a directive there is no question.
