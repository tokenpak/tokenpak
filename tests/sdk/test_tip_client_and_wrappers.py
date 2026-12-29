# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit and live-proxy tests for the TIP Control-Plane Python SDK,
drop-in Anthropic/OpenAI wrappers, adapter upgrades, TIP-1.x contracts, and
proxy read endpoints (/v1/cache-audit, /v1/paks/handoffs).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import socket
import threading
import time
import types
from operator import attrgetter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from tokenpak.orchestration.handoff import HandoffManager
from tokenpak.proxy._handoff_check import handoff_name
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.spend_guard.tip_header import DIRECTIVE_REGISTRY, parse_tip_header
from tokenpak.sdk import (
    DEFAULT_PROXY_URL,
    AnthropicAdapter,
    AsyncTokenPakClient,
    OpenAIAdapter,
    RerouteHeaderSummary,
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakClient,
    parse_control_plane_error,
    parse_reroute_headers,
    prepend_tip_directive,
    tip_directive,
    wrap_anthropic,
    wrap_openai,
)
from tokenpak.sdk.base import TokenPakAdapterError
from tokenpak.sdk.client import _HARD_STOPS, _KNOWN_CONTROL_PLANE_ERROR_TYPES
from tokenpak.tip import (
    ALL_OPTIMIZATION_CAPABILITIES,
    CONTROL_PLANE_CAPABILITIES,
    ERR_SESSION_REROUTE_RECOMMENDED,
    ERR_SPEND_GUARD_BLOCKED,
    ERR_SPEND_GUARD_HARD_BLOCKED,
    TIP_CACHE_AUDIT_V1,
    TIP_DIRECTIVE_KEYS,
    TIP_SESSION_REROUTE_V1,
    TIP_SPEND_GUARD_V1,
    CacheInvalidationReason,
    RerouteHeaderContract,
    SessionReroutePayload,
    SpendGuardBlockPayload,
)

# ---------------------------------------------------------------------------
# Live local ProxyServer fixture
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def live_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    handoff_dir = tmp_path / "handoffs"
    (handoff_dir / "checked").mkdir(parents=True)
    pak_file = handoff_dir / "checked" / handoff_name("sess-demo")
    pak_file.write_text(
        json.dumps(
            {
                "pak": {
                    "pak_id": "pak_demo_001",
                    "pak_type": "handoff",
                    "title": "Handoff from sess-demo",
                    "source": {"created_at": "2026-12-11T00:00:00Z"},
                    "reroute_metadata": {"source_session_id": "sess-demo"},
                },
                "seed_prompt": "## Resumed Context\nContinue API migration.",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TOKENPAK_REROUTE_HANDOFF_DIR", str(handoff_dir))

    port = _free_port()
    srv = ProxyServer(host="127.0.0.1", port=port, intercept_hosts={"127.0.0.1"})
    t = threading.Thread(target=srv.start, kwargs={"blocking": True}, daemon=True)
    t.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=0.5)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("ProxyServer did not become healthy in time")

    try:
        yield base_url
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# Live proxy integration: TokenPakClient & AsyncTokenPakClient
# ---------------------------------------------------------------------------


def test_sync_client_live_control_plane_endpoints(live_proxy: str):
    with TokenPakClient(live_proxy, session_id="sess-sdk-sync", agent_id="coder") as tp:
        health = tp.health()
        assert health.get("status") in ("ok", "degraded")

        status = tp.status()
        assert isinstance(status, dict)

        forecast = tp.forecast(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Refactor the auth middleware."}],
        )
        assert isinstance(forecast, dict)
        assert "projected_input_tokens" in forecast or "cost_usd" in forecast or "model" in forecast

        decision = tp.reroute(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Switch to debugging a Kubernetes ingress."}],
            include_handoff=False,
        )
        assert decision["action"] in ("continue", "warn_reroute", "reroute")

        audit = tp.cache_audit(hours=24)
        assert isinstance(audit, dict)
        assert "error" not in audit or audit.get("total_requests", 0) == 0

        handoffs = tp.handoffs(limit=10)
        assert handoffs["count"] == 1
        assert handoffs["handoffs"][0]["pak_id"] == "pak_demo_001"
        assert handoffs["handoffs"][0]["source_session_id"] == "sess-demo"

        filtered = tp.handoffs(session_id="sess-demo")
        assert filtered["count"] == 1
        empty = tp.handoffs(session_id="does-not-exist")
        assert empty["count"] == 0


def test_async_client_live_control_plane_endpoints(live_proxy: str):
    async def _run():
        async with AsyncTokenPakClient(live_proxy, session_id="sess-sdk-async") as tp:
            health = await tp.health()
            assert health.get("status") in ("ok", "degraded")

            decision = await tp.reroute(
                model="claude-sonnet-4-6",
                messages=[{"role": "user", "content": "Hello"}],
                include_handoff=False,
            )
            assert "action" in decision

            handoffs = await tp.handoffs(limit=5)
            assert handoffs["count"] == 1

            audit = await tp.cache_audit(hours=12)
            assert isinstance(audit, dict)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Typed 402 decoding, headers, directives, and TIP-1.x contracts
# ---------------------------------------------------------------------------


def test_parse_control_plane_errors_and_headers():
    sg_payload = SpendGuardBlockPayload(
        error_type=ERR_SPEND_GUARD_BLOCKED,
        message="Turn exceeds $1.00 cap",
        reason="projected_cost_exceeded",
        threshold_hit="max_cost_usd",
        projected_input_tokens=80_000,
        projected_cost_usd=1.45,
        pending_id="pend-42",
        retryable=True,
    ).to_dict()
    sg_err = parse_control_plane_error(402, sg_payload)
    assert isinstance(sg_err, SpendGuardBlockedError)
    assert not sg_err.is_hard_stop
    assert sg_err.projected_cost_usd == pytest.approx(1.45)
    assert sg_err.pending_id == "pend-42"

    hard_payload = SpendGuardBlockPayload(
        error_type=ERR_SPEND_GUARD_HARD_BLOCKED,
        message="Daily hard cap exceeded",
        reason="daily_hard_cap",
        retryable=False,
    ).to_dict()
    hard_err = parse_control_plane_error(402, hard_payload)
    assert isinstance(hard_err, SpendGuardBlockedError)
    assert hard_err.is_hard_stop

    rr_payload = SessionReroutePayload(
        action="reroute",
        message="Cold-start saves 76%",
        cache_state="expired",
        continue_horizon_usd=0.50,
        cold_start_horizon_usd=0.12,
        savings_usd=0.38,
        savings_pct=76.0,
        break_even_turns=1,
        tokens_shed=52_000,
        reasons=("cache_ttl_expired", "topic_pivot"),
        handoff_pak_path="/tmp/reroute.pak.json",
        seed_prompt="Resume work.",
    ).to_dict()
    rr_err = parse_control_plane_error(402, rr_payload)
    assert isinstance(rr_err, SessionRerouteError)
    assert rr_err.error_type == ERR_SESSION_REROUTE_RECOMMENDED
    assert rr_err.savings_usd == pytest.approx(0.38)
    assert rr_err.tokens_shed == 52_000
    assert rr_err.seed_prompt == "Resume work."

    hdrs = RerouteHeaderContract(
        action="warn_reroute",
        savings_usd=0.25,
        savings_pct=62.5,
        cache_state="expired",
        drift="0.82:topic_pivot",
        handoff_pak_path="/tmp/h.pak.json",
    ).to_headers()
    summary = parse_reroute_headers(hdrs)
    assert isinstance(summary, RerouteHeaderSummary)
    assert summary.action == "warn_reroute"
    assert summary.savings_usd == pytest.approx(0.25)
    assert summary.savings_pct == pytest.approx(62.5)
    assert summary.drift_label == "0.82:topic_pivot"
    assert summary.handoff_pak_path == "/tmp/h.pak.json"


@pytest.mark.parametrize("sent", ["false", "true", 1, 0, "", [], {}, None])
def test_only_true_is_a_promise_that_the_request_can_pass(sent):
    """The TypeScript SDK reads the field in the same way."""
    for error_type in ("tokenpak_spend_guard_blocked", "tokenpak_spend_guard_rolling_cap_blocked"):
        body = {"error": {"type": error_type, "message": "Not sent.", "retryable": sent}}
        found = parse_control_plane_error(402, body)
        assert isinstance(found, SpendGuardBlockedError)
        assert found.retryable is False and found.is_hard_stop
        assert SpendGuardBlockPayload.from_dict(body).retryable is False


def test_tip_directive_formatting_and_reroute_registration():
    assert "reroute" in DIRECTIVE_REGISTRY
    assert TIP_DIRECTIVE_KEYS == frozenset(DIRECTIVE_REGISTRY.keys())
    assert CONTROL_PLANE_CAPABILITIES == frozenset(
        {TIP_SPEND_GUARD_V1, TIP_SESSION_REROUTE_V1, TIP_CACHE_AUDIT_V1}
    )
    assert CONTROL_PLANE_CAPABILITIES.issubset(ALL_OPTIMIZATION_CAPABILITIES)
    assert CacheInvalidationReason.TTL_EXPIRY.value == "ttl_expiry"

    prefix = tip_directive(allow="once", reroute="skip", max_cost=2.5, reason="planned refactor")
    assert prefix == '[TIP: allow=once max=$2.50 reroute=skip reason="planned refactor"]'

    msgs = prepend_tip_directive(
        [{"role": "user", "content": "Proceed with migration"}],
        tip_directive(reroute="skip", allow="once"),
    )
    parsed, remainder = parse_tip_header(msgs[0]["content"])
    assert parsed is not None
    assert parsed.reroute_skip is True
    assert parsed.allow_scope == "once"
    assert parsed.unknown_keys == []
    assert remainder == "Proceed with migration"


# ---------------------------------------------------------------------------
# Drop-in wrappers: wrap_anthropic & wrap_openai (sync + async)
# ---------------------------------------------------------------------------


class _FakeProviderError(Exception):
    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.body = body


class _FakeAnthropicClient:
    def __init__(self, *, async_mode: bool = False) -> None:
        self.base_url = "https://api.anthropic.com"
        self._custom_headers: dict[str, str] = {}
        self._client = MagicMock()
        self._client.headers = {}
        self._client.event_hooks = {"response": []}
        if not async_mode:
            del self._client.aclose

        class _Messages:
            def __init__(self, outer: "_FakeAnthropicClient") -> None:
                self._outer = outer

            def create(self, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("trigger_402") == "reroute":
                    raise _FakeProviderError(
                        402,
                        SessionReroutePayload(savings_usd=0.41, savings_pct=80.0).to_dict(),
                    )
                if kwargs.get("trigger_402") == "spend":
                    raise _FakeProviderError(
                        402,
                        SpendGuardBlockPayload(
                            reason="max_cost_usd", projected_cost_usd=3.2
                        ).to_dict(),
                    )
                resp = MagicMock()
                resp.headers = {
                    "X-TokenPak-Reroute": "warn_reroute",
                    "X-TokenPak-Reroute-Savings-USD": "0.19",
                }
                for hook in self._outer._client.event_hooks["response"]:
                    hook(resp)
                return {"id": "msg_1", "content": [{"type": "text", "text": "ok"}]}

        class _AsyncMessages:
            def __init__(self, outer: "_FakeAnthropicClient") -> None:
                self._outer = outer

            async def create(self, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("trigger_402") == "reroute":
                    raise _FakeProviderError(
                        402,
                        SessionReroutePayload(savings_usd=0.55).to_dict(),
                    )
                return {"id": "msg_async", "content": []}

        self.messages = _AsyncMessages(self) if async_mode else _Messages(self)


class _FakeOpenAIClient:
    def __init__(self) -> None:
        self.base_url = "https://api.openai.com/v1"
        self._custom_headers: dict[str, str] = {}
        self._client = MagicMock()
        self._client.headers = {}
        self._client.event_hooks = {"response": []}
        del self._client.aclose

        class _Completions:
            def create(self, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("trigger_402"):
                    raise _FakeProviderError(
                        402,
                        SpendGuardBlockPayload(
                            error_type=ERR_SPEND_GUARD_HARD_BLOCKED,
                            reason="daily_cap",
                            retryable=False,
                        ).to_dict(),
                    )
                return {"id": "chatcmpl_1", "choices": []}

        class _Chat:
            completions = _Completions()

        class _Responses:
            def create(self, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("trigger_402"):
                    raise _FakeProviderError(
                        402,
                        SessionReroutePayload(savings_usd=0.22).to_dict(),
                    )
                return {"id": "resp_1", "output": []}

        self.chat = _Chat()
        self.responses = _Responses()


def test_wrap_anthropic_sync_and_async():
    fake = _FakeAnthropicClient()
    wrapped = wrap_anthropic(fake, session_id="sess-a", agent_id="reviewer")
    assert wrapped is fake
    assert str(wrapped.base_url) == DEFAULT_PROXY_URL
    assert wrapped._custom_headers["X-TokenPak-Session"] == "sess-a"
    assert wrapped._custom_headers["X-TokenPak-Agent"] == "reviewer"
    assert isinstance(wrapped.tokenpak, TokenPakClient)

    res = wrapped.messages.create(model="claude-sonnet-4-6", messages=[])
    assert res["id"] == "msg_1"
    assert wrapped.tokenpak_last_reroute is not None
    assert wrapped.tokenpak_last_reroute.action == "warn_reroute"
    assert wrapped.tokenpak_last_reroute.savings_usd == pytest.approx(0.19)

    with pytest.raises(SessionRerouteError) as rr_exc:
        wrapped.messages.create(trigger_402="reroute")
    assert rr_exc.value.savings_usd == pytest.approx(0.41)

    with pytest.raises(SpendGuardBlockedError) as sg_exc:
        wrapped.messages.create(trigger_402="spend")
    assert sg_exc.value.projected_cost_usd == pytest.approx(3.2)

    async_fake = _FakeAnthropicClient(async_mode=True)
    async_wrapped = wrap_anthropic(async_fake, session_id="sess-async")

    async def _call():
        with pytest.raises(SessionRerouteError):
            await async_wrapped.messages.create(trigger_402="reroute")

    asyncio.run(_call())


def test_wrap_openai_chat_and_responses():
    fake = _FakeOpenAIClient()
    wrapped = wrap_openai(fake, session_id="sess-oai")
    assert str(wrapped.base_url) == f"{DEFAULT_PROXY_URL}/v1"
    assert wrapped._custom_headers["X-TokenPak-Session"] == "sess-oai"

    with pytest.raises(SpendGuardBlockedError) as sg:
        wrapped.chat.completions.create(trigger_402=True)
    assert sg.value.is_hard_stop

    with pytest.raises(SessionRerouteError) as rr:
        wrapped.responses.create(trigger_402=True)
    assert rr.value.savings_usd == pytest.approx(0.22)


class _VendorError(Exception):
    """``openai`` keeps only the inner object of the body, ``anthropic`` all of it."""

    def __init__(self, response: httpx.Response, inner: bool) -> None:
        super().__init__(f"HTTP {response.status_code}")
        self.response, self.status_code = response, response.status_code
        try:
            self.body = response.json()
        except ValueError:
            self.body = None
        if inner and isinstance(self.body, dict):
            self.body = self.body.get("error", self.body)


class _Stream:
    """Sends the request when the ``with`` block starts, as the helpers of both packages do."""

    def __init__(self, send: Any) -> None:
        self.send = send

    def __enter__(self) -> Any:
        return self.send()

    async def __aenter__(self) -> Any:
        return await self.send()

    def __exit__(self, *_: Any) -> None: ...

    async def __aexit__(self, *_: Any) -> None: ...


class _VendorClient:
    """A client with the calls of ``openai`` 3.63 and ``anthropic`` 0.46, and no network."""

    def __init__(self, vendor: str, is_async: bool, response: httpx.Response) -> None:
        self.base_url = "https://provider.invalid"
        self._custom_headers: dict[str, str] = {}
        self.vendor, self.response = vendor, response
        self.chat = self.completions = self.responses = self.messages = self
        self._post = self._async_post if is_async else self._sync_post

    def _sync_post(self) -> Any:
        if self.response.status_code != 200:
            raise _VendorError(self.response, self.vendor == "openai")
        return self.response

    async def _async_post(self) -> Any:
        return self._sync_post()

    def create(self, stream: bool = False) -> Any:
        """No coroutine function, also in the async client: a decorator hides it."""
        return self._post()

    def stream(self) -> _Stream:
        return _Stream(self.create if self.vendor == "openai" else self._post)


def _vendor_call(vendor: str, is_async: bool, call: str, response: httpx.Response) -> Any:
    wrap = wrap_openai if vendor == "openai" else wrap_anthropic
    client = wrap(_VendorClient(vendor, is_async, response))
    if not is_async:
        if call != "helper":
            return client.create(stream=call == "stream")
        with client.stream() as answer:
            return answer

    async def run() -> Any:
        if call != "helper":
            return await client.create(stream=call == "stream")
        async with client.stream() as answer:
            return answer

    return asyncio.run(run())


_EVERY_CALL = [
    pytest.param(vendor, is_async, call, id=f"{vendor}-{'async' if is_async else 'sync'}-{call}")
    for vendor in ("openai", "anthropic")
    for is_async in (False, True)
    for call in ("create", "stream", "helper")
]


@pytest.mark.parametrize(("vendor", "is_async", "call"), _EVERY_CALL)
@pytest.mark.parametrize("error_type", sorted(_KNOWN_CONTROL_PLANE_ERROR_TYPES))
def test_wrappers_give_each_guard_error_its_type(error_type, vendor, is_async, call):
    body = {"error": {"type": error_type, "message": "Not sent."}}
    with pytest.raises(TokenPakAdapterError) as found:
        _vendor_call(vendor, is_async, call, httpx.Response(402, json=body))
    reroute = error_type == "tokenpak_reroute_recommended"
    assert type(found.value) is (SessionRerouteError if reroute else SpendGuardBlockedError)
    assert (str(found.value), found.value.raw) == ("Not sent.", body)
    assert isinstance(found.value.__cause__, _VendorError)
    if not reroute:
        assert found.value.error_type == error_type
        assert found.value.is_hard_stop is (error_type in _HARD_STOPS)


@pytest.mark.parametrize(("vendor", "is_async", "call"), _EVERY_CALL)
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(402, json={"error": {"type": "insufficient_quota", "message": "Pay."}}),
        httpx.Response(402, json={"error": "tokenpak_spend_guard_blocked"}),
        httpx.Response(402, json={"message": "Pay."}),
        httpx.Response(402, json=["tokenpak_spend_guard_blocked"]),
        httpx.Response(402, text="Pay."),
        httpx.Response(429, json={"error": {"type": "tokenpak_spend_guard_blocked"}}),
    ],
    ids=["provider_type", "text_error", "no_error", "list", "no_json", "other_status"],
)
def test_wrappers_leave_another_error_alone(response, vendor, is_async, call):
    with pytest.raises(_VendorError) as found:
        _vendor_call(vendor, is_async, call, response)
    assert found.value.response is response


@pytest.mark.parametrize(("vendor", "is_async", "call"), _EVERY_CALL)
def test_wrappers_return_the_answer(vendor, is_async, call):
    response = httpx.Response(200, json={"id": "1"})
    assert _vendor_call(vendor, is_async, call, response) is response


@pytest.mark.parametrize("hooks", [False, True], ids=["no_hooks", "hooks"])
@pytest.mark.parametrize("call", ["create", "stream"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("wrap", [wrap_openai, wrap_anthropic])
def test_wrappers_report_a_reroute_once_for_each_call(wrap, is_async, call, hooks):
    """``create`` returns the response of ``_post``, with its headers, as a raw response does."""
    response = httpx.Response(200, headers={"X-TokenPak-Reroute": "warn_reroute"})
    seen: list[RerouteHeaderSummary] = []
    client = _VendorClient("anthropic" if wrap is wrap_anthropic else "openai", is_async, response)
    client.responses = None  # Else the one ``create`` of this client is wrapped twice.
    if hooks:
        kind = httpx.AsyncClient if is_async else httpx.Client
        client._client = kind(transport=httpx.MockTransport(lambda _: response))
    wrap(client, on_reroute=seen.append)

    async def run() -> None:
        for _ in range(2):
            if hooks:
                await client._client.get("http://proxy.invalid")
            await client.create(stream=call == "stream")

    if is_async:
        asyncio.run(run())
    else:
        for _ in range(2):
            if hooks:
                client._client.get("http://proxy.invalid")
            client.create(stream=call == "stream")
    assert len(seen) == 2


class _Resource:
    """A resource of both packages: it keeps ``client.post``, and this calls ``client.request``."""

    def __init__(self, client: Any) -> None:
        self._post = client.post

    def create(self, stream: bool = False) -> Any:
        return self._post()

    def parse(self) -> Any:
        return self._post()

    def stream(self) -> _Stream:
        return _Stream(self._post)


class _ClientWithBeta:
    """Has ``beta`` and ``parse``. ``beta`` makes its own objects, as in both packages."""

    def __init__(self, vendor: str, is_async: bool, response: httpx.Response) -> None:
        self.base_url = "https://provider.invalid"
        self.vendor, self.response = vendor, response
        self.sent = 0
        if is_async:
            self.request = self._async_request  # type: ignore[method-assign]
        self.messages = self.responses = _Resource(self)
        self.chat = SimpleNamespace(completions=_Resource(self))
        self.batches = _Resource(self)
        self.beta = SimpleNamespace(
            messages=_Resource(self), chat=SimpleNamespace(completions=_Resource(self))
        )

    def post(self) -> Any:
        return self.request()

    def request(self) -> Any:
        self.sent += 1
        if self.response.status_code != 200:
            raise _VendorError(self.response, self.vendor == "openai")
        return self.response

    async def _async_request(self) -> Any:
        return _ClientWithBeta.request(self)


_BETA_PATHS = {
    "openai": ["chat.completions", "responses", "beta.chat.completions"],
    "anthropic": ["messages", "beta.messages", "batches"],
}


@pytest.mark.parametrize("call", ["create", "parse", "stream"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("vendor", "path"), [(vendor, path) for vendor, paths in _BETA_PATHS.items() for path in paths]
)
def test_wrappers_cover_parse_and_beta(vendor, path, is_async, call):
    wrap = wrap_openai if vendor == "openai" else wrap_anthropic

    def answer(response: httpx.Response) -> tuple[Any, Any]:
        client = wrap(_ClientWithBeta(vendor, is_async, response))
        method = getattr(attrgetter(path)(client), call)

        async def run() -> Any:
            if call != "stream":
                return await method()
            async with method() as found:
                return found

        if is_async:
            return client, asyncio.run(run())
        if call != "stream":
            return client, method()
        with method() as found:
            return client, found

    ok = httpx.Response(200, json={"id": "1"})
    client, found = answer(ok)
    assert found is ok and client.sent == 1

    body = {"error": {"type": "tokenpak_spend_guard_blocked", "message": "Not sent."}}
    with pytest.raises(SpendGuardBlockedError) as refused:
        answer(httpx.Response(402, json=body))
    assert refused.value.raw == body and isinstance(refused.value.__cause__, _VendorError)

    with pytest.raises(_VendorError):  # An error of the provider keeps its type.
        answer(httpx.Response(402, json={"error": {"type": "insufficient_quota"}}))


@pytest.mark.parametrize("hooks", [False, True], ids=["no_hooks", "hooks"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("wrap", [wrap_openai, wrap_anthropic])
def test_wrapping_again_replaces_the_first_wrapper(wrap, is_async, hooks):
    response = httpx.Response(200, headers={"X-TokenPak-Reroute": "warn_reroute"})
    vendor = "openai" if wrap is wrap_openai else "anthropic"
    client = _ClientWithBeta(vendor, is_async, response)
    if hooks:
        kind = httpx.AsyncClient if is_async else httpx.Client
        client._client = kind(transport=httpx.MockTransport(lambda _: response))
    first: list[RerouteHeaderSummary] = []
    second: list[RerouteHeaderSummary] = []
    send = client.request
    wrap(client, on_reroute=first.append)
    wrap(client, on_reroute=second.append)
    if hooks:
        assert len(client._client.event_hooks["response"]) == 1
    assert client.request._tokenpak_wraps == send
    create = client.responses.create if vendor == "openai" else client.messages.create

    async def run() -> None:
        if hooks:
            await client._client.get("http://proxy.invalid")
        await create()

    if is_async:
        asyncio.run(run())
    else:
        if hooks:
            client._client.get("http://proxy.invalid")
        create()
    assert (len(first), len(second)) == (0, 1)


def _client_with_headers(headers: dict[str, str], **http: Any) -> Any:
    """Keeps default headers in both places of the official packages."""
    return SimpleNamespace(
        base_url="https://provider.invalid",
        _custom_headers=dict(headers),
        _client=httpx.Client(headers=headers, **http),
    )


def _sent_headers(client: Any) -> dict[str, str]:
    """The own headers of a request, built as the official packages do it."""
    request = client._client.build_request(
        "POST", "http://proxy.invalid", headers=client._custom_headers
    )
    return {key: value for key, value in request.headers.items() if key.startswith("x-")}


@pytest.mark.parametrize("copied", [False, True], ids=["same_client", "copy"])
@pytest.mark.parametrize("wrap", [wrap_anthropic, wrap_openai])
def test_wrapping_again_removes_the_headers_of_the_first_wrapper(wrap, copied):
    client = _client_with_headers({"X-Trace": "mine", "X-TokenPak-Agent": "my-agent"})
    wrap(
        client,
        base_url="http://first.invalid",
        session_id="first",
        agent_id="first-agent",
        auth_token="first-token",
    )
    assert _sent_headers(client) == {
        "x-trace": "mine",
        "x-tokenpak-session": "first",
        "x-tokenpak-agent": "first-agent",
        "x-tokenpak-auth": "first-token",
    }
    if copied:  # with_options() of both packages: the same headers and HTTP client.
        client = SimpleNamespace(
            base_url=client.base_url,
            _custom_headers=client._custom_headers,
            _client=client._client,
        )
    wrap(client, base_url="http://second.invalid", session_id="second")
    assert _sent_headers(client) == {
        "x-trace": "mine",
        "x-tokenpak-session": "second",
        "x-tokenpak-agent": "my-agent",
    }
    wrap(client, base_url="http://third.invalid")
    assert _sent_headers(client) == {"x-trace": "mine", "x-tokenpak-agent": "my-agent"}


@pytest.mark.parametrize("wrap", [wrap_anthropic, wrap_openai])
def test_wrapping_again_keeps_a_header_that_the_user_changed(wrap):
    client = _client_with_headers({})
    wrap(client, session_id="first", auth_token="first-token")
    for store in (client._custom_headers, client._client.headers):
        store["X-TokenPak-Session"] = "mine"
    wrap(client)
    assert _sent_headers(client) == {"x-tokenpak-session": "mine"}


class _Copyable:
    """Shares its headers and its HTTP client with a copy, as both packages do."""

    def __init__(self, http: Any, headers: dict[str, str], base_url: str) -> None:
        self.base_url, self._custom_headers, self._client = base_url, headers or {}, http

    def with_options(self) -> Any:
        return _Copyable(self._client, self._custom_headers, self.base_url)

    def post(self, path: str, **_: Any) -> Any:
        return self._client.post(self.base_url + path, headers=self._custom_headers)


@pytest.mark.parametrize("own", [{}, {"X-Trace": "mine"}], ids=["no_headers", "own_headers"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("real", [False, True], ids=["model", "package"])
@pytest.mark.parametrize("vendor", ["anthropic", "openai"])
def test_only_the_wrapped_copy_sends_the_tokenpak_headers(vendor, real, is_async, own):
    package = pytest.importorskip(vendor) if real else None
    web: Any = httpx
    if real:  # New versions of the packages use httpx2.
        base = importlib.import_module(vendor + "._base_client")
        web = getattr(base, "httpx2", None) or base.httpx
    sent: list[tuple[str, dict[str, str]]] = []

    def respond(request: Any) -> Any:
        found = {k: v for k, v in request.headers.items() if k.startswith(("x-tokenpak", "x-tr"))}
        sent.append((request.url.host, found))
        return web.Response(200, json={})

    http = (web.AsyncClient if is_async else web.Client)(transport=web.MockTransport(respond))
    address, given = "http://provider.invalid", dict(own)
    if real:
        kind = {"anthropic": "Anthropic", "openai": "OpenAI"}[vendor]
        original = getattr(package, "Async" * is_async + kind)(
            api_key="fixture", base_url=address, default_headers=given, http_client=http
        )
    else:
        original = _Copyable(http, given, address)
    wrap = wrap_openai if vendor == "openai" else wrap_anthropic

    async def send(*clients: Any) -> list[tuple[str, dict[str, str]]]:
        sent.clear()
        for client in clients:
            pending = client.post("/x", cast_to=object, body={})
            if is_async:
                await pending
        return list(sent)

    async def run() -> None:
        direct = ("provider.invalid", {k.lower(): v for k, v in own.items()})
        first = wrap(
            original.with_options(),
            base_url="http://first.invalid",
            session_id="first",
            agent_id="agent",
            auth_token="first-token",
        )
        wrapped = {
            "x-tokenpak-session": "first",
            "x-tokenpak-agent": "agent",
            "x-tokenpak-auth": "first-token",
        }
        via_first = ("first.invalid", {**direct[1], **wrapped})
        assert await send(original, first, original.with_options()) == [direct, via_first, direct]

        second = wrap(first.with_options(), base_url="http://second.invalid", session_id="second")
        via_second = ("second.invalid", {**direct[1], "x-tokenpak-session": "second"})
        assert await send(original, first, second) == [direct, via_first, via_second]

        wrap(first, base_url="http://third.invalid")
        assert await send(original, first, second) == [
            direct,
            ("third.invalid", direct[1]),
            via_second,
        ]
        assert given == own  # Also the dictionary of the user stays as it was.
        assert not [name for name in http.headers if name.lower().startswith("x-")]

    asyncio.run(run())


@pytest.mark.parametrize("wrap", [wrap_anthropic, wrap_openai])
@pytest.mark.parametrize("kind", [dict, httpx.Headers, types.MappingProxyType])
def test_headers_of_the_user_can_be_any_mapping(wrap, kind):
    given = kind({"x-trace": "mine", "x-tokenpak-session": "user"})
    client = _Copyable(httpx.Client(), given, "http://provider.invalid")
    wrap(client, session_id="first", auth_token="token")
    assert client._custom_headers == {
        "x-trace": "mine",
        "X-TokenPak-Session": "first",
        "X-TokenPak-Auth": "token",
    }
    wrap(client)
    assert httpx.Headers(client._custom_headers) == httpx.Headers(dict(given))
    assert dict(given) == {"x-trace": "mine", "x-tokenpak-session": "user"}


@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("wrap", [wrap_anthropic, wrap_openai])
def test_a_wrapped_client_keeps_its_redirect_setting(wrap, follow):
    client = wrap(_client_with_headers({}, follow_redirects=follow))
    assert client._client.follow_redirects is follow


# ---------------------------------------------------------------------------
# Adapter upgrades (AnthropicAdapter & OpenAIAdapter)
# ---------------------------------------------------------------------------


def test_adapters_decode_402_capture_headers_and_support_responses():
    mock_resp_402 = MagicMock()
    mock_resp_402.status_code = 402
    mock_resp_402.ok = False
    mock_resp_402.headers = {
        "X-TokenPak-Reroute": "reroute",
        "X-TokenPak-Reroute-Savings-USD": "0.31",
        "X-TokenPak-Request-ID": "req-123",
    }
    mock_resp_402.json.return_value = SessionReroutePayload(savings_usd=0.31).to_dict()

    ant = AnthropicAdapter(
        base_url="http://127.0.0.1:8766",
        api_key="sk-ant-test",
        session_id="sess-ant",
    )
    with patch("tokenpak.sdk.anthropic._requests.post", return_value=mock_resp_402) as mock_post:
        with pytest.raises(SessionRerouteError):
            ant.call(
                {
                    "model": "claude-sonnet-4-6",
                    "max_tokens": 128,
                    "messages": [{"role": "user", "content": "hi"}],
                }
            )
        sent_headers = mock_post.call_args.kwargs["headers"]
        assert sent_headers["X-TokenPak-Session"] == "sess-ant"
    assert ant.last_reroute is not None and ant.last_reroute.action == "reroute"
    assert ant.last_request_id == "req-123"

    mock_resp_ok = MagicMock()
    mock_resp_ok.status_code = 200
    mock_resp_ok.ok = True
    mock_resp_ok.headers = {"X-TokenPak-Reroute": "continue"}
    mock_resp_ok.json.return_value = {
        "id": "resp_ok",
        "output": [],
        "usage": {
            "input_tokens": 500,
            "output_tokens": 100,
            "input_tokens_details": {"cached_tokens": 300},
        },
    }
    oai = OpenAIAdapter(base_url="http://127.0.0.1:8766", api_key="sk-oai-test", agent_id="bot")
    with patch("tokenpak.sdk.openai._requests.post", return_value=mock_resp_ok) as mock_post:
        res = oai.call_responses({"model": "gpt-4.1", "input": "hello"})
        assert mock_post.call_args.args[0] == "http://127.0.0.1:8766/v1/responses"
        assert mock_post.call_args.kwargs["headers"]["X-TokenPak-Agent"] == "bot"
    tokens = oai.extract_tokens(res)
    assert tokens == {
        "input_tokens": 500,
        "output_tokens": 100,
        "cache_read": 300,
        "cache_write": 0,
        "total": 600,
    }


# ---------------------------------------------------------------------------
# Hygiene: HandoffManager accepts arbitrary agents by default & lazy exports
# ---------------------------------------------------------------------------


def test_handoff_manager_open_by_default_and_optional_allowlist(tmp_path: Path):
    mgr = HandoffManager(handoff_dir=tmp_path / "h1")
    h = mgr.create_handoff(from_agent="planner", to_agent="reviewer", what_was_done="spec")
    assert h.from_agent == "planner"
    assert h.to_agent == "reviewer"

    strict = HandoffManager(handoff_dir=tmp_path / "h2", allowed_agents={"planner", "reviewer"})
    strict.create_handoff(from_agent="planner", to_agent="reviewer")
    with pytest.raises(ValueError, match="Unknown to_agent"):
        strict.create_handoff(from_agent="planner", to_agent="stranger")


def test_top_level_lazy_exports():
    import tokenpak

    assert tokenpak.TokenPakClient is TokenPakClient
    assert tokenpak.AsyncTokenPakClient is AsyncTokenPakClient
    assert tokenpak.SpendGuardBlockedError is SpendGuardBlockedError
    assert tokenpak.SessionRerouteError is SessionRerouteError
    assert tokenpak.wrap_anthropic is wrap_anthropic
    assert tokenpak.wrap_openai is wrap_openai
    assert tokenpak.tip_directive is tip_directive
    assert tokenpak.Pak.__name__ == "Pak"
    assert tokenpak.PakSubtype.__name__ == "PakSubtype"
    assert callable(tokenpak.evaluate_reroute)
