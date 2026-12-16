"""Provider wrappers must leave retries, responses and stream ownership with the provider."""

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tokenpak.sdk import (
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakClient,
    TokenPakConfigError,
    wrap_anthropic,
    wrap_openai,
)


class Pause(Exception):
    status_code = 402
    body = {"type": "tokenpak_spend_guard_pending", "pending_id": "held"}


def test_wrapping_again_updates_session_without_leaving_stale_hooks():
    alerts = []
    original_hook = Mock()

    def send(request):
        assert request.headers["X-TokenPak-Session"] == "second"
        assert "X-TokenPak-Agent" not in request.headers
        return httpx.Response(200, headers={"X-TokenPak-Reroute": "warn_reroute"})

    http = httpx.Client(
        transport=httpx.MockTransport(send), event_hooks={"response": [original_hook]}
    )
    client = SimpleNamespace(
        base_url="http://provider.test",
        _client=http,
        _custom_headers={},
        close=http.close,
        request=http.request,
    )
    wrap_openai(client, session_id="first", agent_id="planner", on_reroute=alerts.append)
    previous = client.tokenpak
    wrap_openai(client, session_id="second", base_url="http://other.test", on_reroute=alerts.append)
    assert client.tokenpak is previous
    assert client.tokenpak.base_url == "http://other.test"
    response = client.request("POST", "/chat/completions")
    assert str(response.url) == "http://other.test/v1/chat/completions"
    original_hook.assert_called_once()
    assert len(alerts) == 1
    assert alerts[0] == client.tokenpak_last_reroute
    assert len(http.event_hooks["response"]) == 2
    client.close()
    assert http.is_closed and previous._client.is_closed
    assert http.event_hooks["response"] == [original_hook]


def test_wrap_rejects_unsupported_client_instead_of_silently_skipping_proxy():
    with pytest.raises(TokenPakConfigError, match="base_url"):
        wrap_openai(SimpleNamespace())


def test_provider_request_is_the_translation_point_even_for_deferred_streams():
    def request():
        raise Pause()

    # Entering a stream calls the provider's request after stream() returned.
    class Stream:
        def __enter__(self):
            return client.request()

        def __exit__(self, *exc):
            pass

    client = SimpleNamespace(
        base_url="http://provider.test",
        request=request,
        close=Mock(),
        messages=SimpleNamespace(stream=Stream),
    )
    wrap_anthropic(client)
    with pytest.raises(SpendGuardBlockedError, match="402") as error:
        with client.messages.stream():
            pytest.fail("a paused request cannot yield a stream")
    assert error.value.pending_id == "held"
    assert isinstance(error.value.__cause__, Pause)
    client.close()
    assert client.tokenpak._client.is_closed


def test_async_provider_control_cleanup_and_decorated_calls():
    async def run():
        async def perform():
            raise Pause()

        def decorated_create():
            return perform()

        http = httpx.AsyncClient()
        close = AsyncMock(side_effect=http.aclose)
        client = SimpleNamespace(
            base_url="http://provider.test",
            _client=http,
            close=close,
            messages=SimpleNamespace(create=decorated_create),
        )
        wrap_anthropic(client)
        assert isinstance(client.tokenpak, TokenPakClient)
        with pytest.raises(SpendGuardBlockedError):
            await client.messages.create()
        await client.close()
        close.assert_awaited_once()
        assert http.is_closed and client.tokenpak._client.is_closed

    asyncio.run(run())


def test_no_translation_for_non_tip_exceptions_and_method_metadata_survives():
    class ProviderError(Exception):
        status_code = "unavailable"

    def create(*, model):
        """A provider-specific API."""
        raise ProviderError(model)

    client = SimpleNamespace(
        base_url="http://provider.test", responses=SimpleNamespace(create=create), close=Mock()
    )
    wrap_openai(client)
    assert inspect.signature(client.responses.create) == inspect.signature(create)
    with pytest.raises(ProviderError):
        client.responses.create(model="m")
    client.close()


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_optional_provider_sdk_402(provider, asynchronous):
    """Run with installed client libraries, using their matching in-memory HTTP transport."""
    library = pytest.importorskip(provider)
    http = __import__("httpx2" if hasattr(library._client, "httpx2") else "httpx")
    name, wrapper, route = (
        ("OpenAI", wrap_openai, "/v1/chat/completions")
        if provider == "openai"
        else ("Anthropic", wrap_anthropic, "/v1/messages")
    )
    paths = []

    def respond(request):
        paths.append(request.url.path)
        assert request.url.host == "local.test"
        assert request.headers["X-TokenPak-Session"] == "editor"
        return http.Response(
            402, json={"error": {"type": "tokenpak_reroute_recommended", "savings_usd": 0.11}}
        )

    transport = http.MockTransport(respond)
    cls = getattr(library, ("Async" if asynchronous else "") + name)
    inner = (http.AsyncClient if asynchronous else http.Client)(transport=transport)
    client = wrapper(
        cls(api_key="mock", http_client=inner, max_retries=0),
        base_url="http://local.test",
        session_id="editor",
    )
    kwargs = {"model": "example", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
    api = client.chat.completions if provider == "openai" else client.messages

    async def check():
        async with client:
            with pytest.raises(SessionRerouteError):
                await api.create(**kwargs)
            with pytest.raises(SessionRerouteError):
                if provider == "anthropic":
                    async with api.stream(**kwargs):
                        pytest.fail("blocked")
                else:
                    await client.responses.create(model="example", input="x")

    if asynchronous:
        asyncio.run(check())
    else:
        with client:
            with pytest.raises(SessionRerouteError):
                api.create(**kwargs)
            with pytest.raises(SessionRerouteError):
                if provider == "anthropic":
                    with api.stream(**kwargs):
                        pytest.fail("blocked")
                else:
                    client.responses.create(model="example", input="x")
    assert paths == [route, "/v1/responses" if provider == "openai" else route]
    assert client.tokenpak._client.is_closed


def test_reuse_replaces_only_owned_labels_and_clears_the_previous_result():
    old = Mock()
    fresh = Mock()
    http = httpx.Client(headers={"X-TokenPak-Agent": "original"})
    client = SimpleNamespace(
        base_url="http://local.test", _client=http, _custom_headers={}, close=http.close
    )
    try:
        wrap_openai(client, agent_id="first", on_reroute=old)
        (hook,) = http.event_hooks["response"]
        hook(httpx.Response(200, headers={"X-TokenPak-Reroute": "warn_reroute"}))
        assert old.call_count == 1 and client.tokenpak_last_reroute
        wrap_openai(client, session_id="new", on_reroute=fresh, base_url="http://local.test/v1/")
        assert client.tokenpak_last_reroute is None
        assert client.tokenpak.base_url == "http://local.test"
        assert client.base_url == "http://local.test/v1"
        assert http.headers["X-TokenPak-Agent"] == "original"
        hook(httpx.Response(200, headers={"X-TokenPak-Reroute": "warn_reroute"}))
        assert old.call_count == fresh.call_count == 1
        hook(httpx.Response(200))
        assert client.tokenpak_last_reroute is None
        http.headers["X-TokenPak-Session"] = "app-owned"
    finally:
        client.close()
    assert http.headers["X-TokenPak-Session"] == "app-owned"
    assert client.tokenpak._client.is_closed
    assert not http.event_hooks["response"]


def test_bad_402_data_preserves_the_provider_exception():
    class Unparseable(Exception):
        status_code = 402
        body = {"type": "tokenpak_reroute_recommended", "savings_usd": "unpriced"}

    problem = Unparseable()
    client = SimpleNamespace(
        base_url="http://local.test", close=Mock(), request=Mock(side_effect=problem)
    )
    wrap_openai(client)
    try:
        with pytest.raises(Unparseable) as error:
            client.request()
        assert error.value is problem
    finally:
        client.close()


def test_cleanup_even_if_provider_close_raises():
    http = httpx.Client()
    client = SimpleNamespace(
        base_url="http://local.test",
        _client=http,
        close=Mock(side_effect=RuntimeError("close failed")),
    )
    try:
        wrap_anthropic(client, session_id="editor")
        with pytest.raises(RuntimeError, match="close failed"):
            client.close()
        assert client.tokenpak._client.is_closed
        assert not http.event_hooks["response"] and "X-TokenPak-Session" not in http.headers
    finally:
        http.close()
