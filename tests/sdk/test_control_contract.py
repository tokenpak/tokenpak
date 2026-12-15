"""Exercise the SDK against real TIP payloads and both httpx transports."""

import asyncio
import json

import httpx
import pytest

from tokenpak.proxy.spend_guard.tip_header import parse_tip_header
from tokenpak.sdk import (
    AsyncTokenPakClient,
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakClient,
    TokenPakConfigError,
    parse_control_plane_error,
    parse_reroute_headers,
    prepend_tip_directive,
    tip_directive,
)

TOOLS = [{"name": "read_file", "description": "Read source", "input_schema": {"type": "object"}}]
TURNS = [{"role": "user", "content": "Why did CI fail?"}]


def test_sync_async_same_requests_for_coding_sessions():
    sent = []

    def respond(req):
        sent.append(
            (str(req.url), req.headers.get("X-TokenPak-Session"), json.loads(req.content or "{}"))
        )
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(respond)
    opts = dict(model="test", messages=TURNS, system="review", tools=TOOLS, session_id="editor")
    with httpx.Client(transport=transport, base_url="http://local.test") as http:
        with TokenPakClient(session_id="default", http_client=http) as sdk:
            sdk.count_tokens(**opts)
            sdk.forecast(**opts, max_tokens=100)
            sdk.reroute(**opts, include_handoff=False, drift=0, history_tokens=0)
            sdk.session_economics(session_id="editor")
            sdk.health(deep=True)
            sdk.stats()
            sdk.status()
            sdk.savings(since="today")
            sdk.cache_audit(hours=None, session_id="editor", model="m")
            sdk.handoffs(session_id="editor", limit=3)
        assert not http.is_closed

    async def run():
        async with httpx.AsyncClient(transport=transport, base_url="http://local.test") as http:
            async with AsyncTokenPakClient(session_id="default", http_client=http) as sdk:
                await sdk.count_tokens(**opts)
                await sdk.forecast(**opts, max_tokens=100)
                await sdk.reroute(**opts, include_handoff=False, drift=0, history_tokens=0)
                await sdk.session_economics(session_id="editor")
                await sdk.health(deep=True)
                await sdk.stats()
                await sdk.status()
                await sdk.savings(since="today")
                await sdk.cache_audit(hours=None, session_id="editor", model="m")
                await sdk.handoffs(session_id="editor", limit=3)
            assert not http.is_closed

    asyncio.run(run())
    assert sent[:10] == sent[10:]
    for _, sid, payload in sent[:3]:
        assert sid == "editor"
        assert payload["tools"] == TOOLS
        assert payload["messages"] == TURNS
    assert sent[2][2]["include_handoff"] is False
    assert sent[2][2]["history_tokens"] == sent[2][2]["drift"] == 0
    assert sent[3][1] == sent[3][2]["session_id"] == "editor"
    assert sent[4][0].endswith("/health?deep=true")
    assert "hours=all" in sent[8][0]


@pytest.mark.parametrize(
    "suffix,retryable",
    [
        ("blocked", True),
        ("hard_blocked", False),
        ("pending", True),
        ("reprompt", True),
        ("rolling_cap_blocked", False),
        ("reservation_blocked", True),
        ("unavailable", True),
    ],
)
def test_proxy_and_provider_error_envelopes(suffix, retryable):
    kind = f"tokenpak_spend_guard_{suffix}"
    for payload in [{"type": kind}, {"error": {"type": kind}}]:
        exc = parse_control_plane_error(402, payload)
        assert isinstance(exc, SpendGuardBlockedError)
        assert exc.raw is payload
        assert exc.error_type == kind
        assert exc.retryable is retryable
        assert exc.is_hard_stop is not retryable
        assert parse_control_plane_error(400, payload) is None
    assert parse_control_plane_error(402, {"type": "payment_required"}) is None


@pytest.mark.parametrize(
    "bad", [None, [], {}, object(), "error", True, 10**400, float("inf"), float("nan"), "1e500"]
)
def test_optional_metadata_never_masks_a_402(bad):
    err = parse_control_plane_error(
        402,
        {
            "type": "tokenpak_reroute_recommended",
            "savings_usd": bad,
            "savings_pct": bad,
            "tokens_shed": bad,
            "topic_drift": bad,
            "break_even_turns": bad,
            "reasons": [bad, 1, "pivot"],
        },
    )
    assert isinstance(err, SessionRerouteError)
    assert (err.savings_usd, err.savings_pct, err.tokens_shed) == (0, 0, 0)
    assert err.break_even_turns is None
    assert err.topic_drift == {}
    assert err.reasons[-1] == "pivot"
    assert all(isinstance(s, str) for s in err.reasons)
    error = parse_control_plane_error(
        402,
        {
            "error": {
                "type": "tokenpak_spend_guard_hard_blocked",
                "retryable": bad,
                "projected_input_tokens": bad,
                "projected_cost_usd": bad,
            }
        },
    )
    assert isinstance(error, SpendGuardBlockedError)
    assert error.is_hard_stop and not error.retryable
    assert error.projected_input_tokens is error.projected_cost_usd is None


@pytest.mark.parametrize("bad", ["nan", "inf", "-Infinity", "-1.5e400", "wrong", " "])
def test_optional_header_amounts_are_finite(bad):
    summary = parse_reroute_headers(
        {
            "X-TokenPak-Reroute": "warn_reroute",
            "X-TokenPak-Reroute-Savings-USD": bad,
            "X-TokenPak-Reroute-Savings-Pct": bad,
            "X-TokenPak-Reroute-Break-Even-Turns": bad,
        }
    )
    assert summary.should_reroute
    assert summary.savings_usd is summary.savings_pct is summary.break_even_turns is None


def test_both_ceilings_survive_the_real_parser():
    for cost in (0, 0.0015, 1e-7, 5.25, 100.0):
        directive = tip_directive(max_cost_usd=cost, max_tokens=900, bypass=False)
        parsed, text = parse_tip_header(directive + " build")
        assert parsed.max_cost_usd == cost
        assert parsed.max_tokens == 900
        assert not parsed.bypass
        assert parsed.unknown_keys == []
        assert text == "build"
    assert tip_directive() == ""
    assert tip_directive(max_cost=5.0) == "[TIP: max=$5.00]"


@pytest.mark.parametrize("field", ["max_cost", "max_cost_usd", "max_tokens"])
@pytest.mark.parametrize(
    "value", [-1, 10**400, "5", float("nan"), float("inf"), -float("inf"), [], {}, object(), True]
)
def test_bad_ceilings_raise_field_errors(field, value):
    with pytest.raises((ValueError, TokenPakConfigError), match=field):
        tip_directive(**{field: value})


@pytest.mark.parametrize("value", [1.5, 2**53])
def test_token_ceilings_are_not_truncated(value):
    with pytest.raises((ValueError, TokenPakConfigError), match="max_tokens"):
        tip_directive(max_tokens=value)


def test_prefix_does_not_modify_caller_owned_blocks():
    source = [*TURNS, {"role": "user", "content": [{"type": "input_text", "text": "Run"}]}]
    output = prepend_tip_directive(source, tip_directive(estimate=True))
    assert output[-1]["content"][0]["text"] == "[TIP: estimate=on] Run"
    assert source[-1]["content"][0]["text"] == "Run"


@pytest.mark.parametrize(
    "field,bad",
    [
        ("allow", "occasionally"),
        ("allow", True),
        ("reroute", "sometimes"),
        ("estimate", "off"),
        ("cancel", 1),
        ("bypass", "false"),
        ("reason", ["oops"]),
        ("reason", "\ud800"),
    ],
)
def test_rejects_unrecognized_directive_values(field, bad):
    with pytest.raises(TokenPakConfigError, match=field):
        tip_directive(**{field: bad})


@pytest.mark.parametrize(
    "method,field,bad",
    [
        ("cache_audit", "hours", -1),
        ("cache_audit", "hours", 1.2),
        ("handoffs", "limit", -1),
        ("handoffs", "limit", True),
        ("forecast", "max_tokens", 1.4),
        ("forecast", "max_tokens", -2),
        ("reroute", "drift", 1.1),
        ("reroute", "drift", float("nan")),
        ("reroute", "history_tokens", -1),
        ("reroute", "system_tokens", 2**53),
        ("reroute", "include_handoff", "false"),
        ("reroute", "include_handoff", None),
        ("reroute", "horizon_turns", 0),
        ("reroute", "horizon_turns", 1001),
        ("reroute", "max_tokens", 2.1),
        ("reroute", "cache_state", "medium"),
    ],
)
def test_bad_request_options_never_reach_transport(method, field, bad):
    def unexpected(_):
        pytest.fail("invalid options reached the proxy")

    args = ("test", TURNS) if method in ("forecast", "reroute") else ()
    transport = httpx.MockTransport(unexpected)
    with httpx.Client(transport=transport) as http:
        sdk = TokenPakClient(http_client=http)
        with pytest.raises(TokenPakConfigError, match=field):
            getattr(sdk, method)(*args, **{field: bad})

    async def check():
        async with httpx.AsyncClient(transport=transport) as http:
            sdk = AsyncTokenPakClient(http_client=http)
            with pytest.raises(TokenPakConfigError, match=field):
                await getattr(sdk, method)(*args, **{field: bad})

    asyncio.run(check())


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), False])
def test_control_clients_validate_timeout(timeout):
    for client in (TokenPakClient, AsyncTokenPakClient):
        with pytest.raises(TokenPakConfigError, match="timeout_s"):
            client(timeout_s=timeout)


@pytest.mark.parametrize(
    "explicit,injected,expected",
    [
        ("http://first.test/api/", "http://second.test", "http://first.test/api"),
        (None, "http://local.test/tip/", "http://local.test/tip"),
        (None, "", "http://env.test/prefix"),
    ],
)
def test_injected_transport_url_and_failed_request_state(monkeypatch, explicit, injected, expected):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://env.test/prefix")

    def respond(request):
        assert str(request.url) == expected + (
            "/health" if request.method == "GET" else "/v1/messages/forecast"
        )
        return httpx.Response(200, json={"ok": True}, headers={"X-TokenPak-Reroute": "continue"})

    transport = httpx.MockTransport(respond)
    bad = [{"role": "user", "content": {"nested": object()}}]
    with httpx.Client(transport=transport, base_url=injected) as http:
        sdk = TokenPakClient(explicit, http_client=http)
        assert sdk.base_url == expected
        assert sdk.health()["ok"] and sdk.forecast("test", TURNS)["ok"]
        assert sdk.last_reroute is not None
        with pytest.raises(TokenPakConfigError, match=r"messages\[0\].content.nested"):
            sdk.forecast("test", bad)
        assert sdk.last_reroute is None

    async def check():
        async with httpx.AsyncClient(transport=transport, base_url=injected) as http:
            sdk = AsyncTokenPakClient(explicit, http_client=http)
            assert sdk.base_url == expected
            assert (await sdk.health())["ok"] and (await sdk.forecast("test", TURNS))["ok"]
            assert sdk.last_reroute is not None
            with pytest.raises(TokenPakConfigError, match=r"messages\[0\].content.nested"):
                await sdk.forecast("test", bad)
            assert sdk.last_reroute is None

    asyncio.run(check())
