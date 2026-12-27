# SPDX-License-Identifier: Apache-2.0
"""``/gateway/v1`` serves the listed models through the usual named route.

The model names the provider. The gateway changes no model, has no guard of its
own, and shows a request only the models that the same request could use.
"""

from __future__ import annotations

import gzip
import json
import logging
import socket
import sqlite3
import time
from contextlib import closing
from typing import Any

import httpx
import pytest

from tokenpak.creds.model import KIND_OAUTH, REFRESH_NONE, Credential
from tokenpak.proxy import _model_gateway, _named_routes, config, server
from tokenpak.proxy.custom_providers import CustomProvider
from tokenpak.proxy.router import ProviderRouter
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.url_credentials import CREDENTIAL_HEADERS

_OPENAI_KEY = "sk-" + "proj-" + "synthetic" * 4
_CLAUDE_KEY = "sk-" + "ant-api03-" + "synthetic"
_OPENAI = {"Authorization": "Bearer " + _OPENAI_KEY}
_OPAQUE = {"Authorization": "Bearer key-of-a-gateway"}
_CHAT, _RESPONSES = "/gateway/v1/chat/completions", "/gateway/v1/responses"
_MODELS = "/gateway/v1/models"
_WEST = "https://west.example.com/v1/chat/completions"
_LONG = "word " * 16_000
_LIST = ["openai/gpt-4o", "west/meta/llama-3", "local/llama-3", "locked/llama-3"]


def _custom(name: str, endpoint: str, key: str = "", wire: str = "openai-chat") -> CustomProvider:
    return CustomProvider(name, endpoint, wire, key, httpx.URL(endpoint).host)


_PROVIDERS = (
    _custom("West", "https://west.example.com/v1", "GATEWAY_WEST"),
    _custom("local", "http://127.0.0.1:18081/v1"),
    _custom("locked", "https://locked.example.com/v1", "GATEWAY_NOT_SET"),
)


def _configure(proxy, models: object, *custom: CustomProvider, urls=None) -> None:
    """Give the running proxy the state that ``ProxyServer`` builds at its start."""
    custom = custom or _PROVIDERS
    proxy.router = ProviderRouter(
        custom_urls={**{f"custom-{p.name}": p.endpoint for p in custom}, **(urls or {})},
        custom_hosts={p.endpoint_identity: f"custom-{p.name}" for p in custom},
    )
    proxy._custom_provider_credentials = {f"custom-{p.name}": p for p in custom}
    proxy.named_routes = _named_routes.NamedRoutes(custom, proxy.router)
    proxy.model_gateway = _model_gateway.ModelGateway(
        models, proxy.named_routes, proxy.router, custom
    )


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy):
    recording_proxy.answer = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(b"{}"), headers={"Content-Type": "application/json"}
    )
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("GATEWAY_WEST", "west-key")
    monkeypatch.delenv("GATEWAY_NOT_SET", raising=False)
    monkeypatch.setattr(server, "_load_codex_credentials", lambda: ("sign-in", "account"))
    _configure(recording_proxy, _LIST)
    return recording_proxy


def _chat(model: str, text: str = "hi") -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": text}]}


def _send(proxy, path: str, body: Any, headers=None, method="POST"):
    response = proxy.send(method, path, body, {"X-TokenPak-Session": "gateway", **(headers or {})})
    try:
        return response.status, json.loads(response.body)
    except ValueError:
        return response.status, {}


def _refused(proxy, path: str, body: Any, headers=None, method="POST") -> tuple[int, str]:
    """The answer to a request that must not reach a provider."""
    before = len(proxy.received)
    status, answer = _send(proxy, path, body, headers, method)
    assert len(proxy.received) == before
    return status, answer["error"]["type"]


def _visible(proxy, headers=None) -> list[str]:
    status, answer = _send(proxy, _MODELS, None, headers, "GET")
    assert (status, answer["object"], proxy.received) == (200, "list", [])
    return [model["id"] for model in answer["data"]]


def _rows(tmp_path, query: str) -> list[Any]:
    with closing(sqlite3.connect(tmp_path / "guard.db")) as connection, connection:
        return [row[0] for row in connection.execute(query)]


# ── Without a list there is no gateway ───────────────────────────────────────


@pytest.mark.parametrize("models", [None, _LIST])
def test_a_named_provider_may_have_its_own_gateway_path(proxy, models):
    """Its API is below ``/gateway``. The list changes nothing for the named route."""
    _configure(proxy, models, _custom("own", "https://own.example.com/gateway/v1"))
    assert _send(proxy, "/p/own" + _CHAT, _chat("llama-3"), _OPAQUE)[0] == 200
    [request] = proxy.received
    assert str(request.url) == "https://own.example.com" + _CHAT
    assert json.loads(request.content)["model"] == "llama-3"


@pytest.mark.parametrize("models", [None, [], "openai/gpt-4o", ["nobody/x"]])
def test_without_a_usable_list_the_paths_are_unknown(proxy, models):
    _configure(proxy, models)
    assert _refused(proxy, _MODELS, None, _OPENAI, "GET") == (404, "unsupported_path")
    assert _refused(proxy, _CHAT, _chat("openai/gpt-4o"), _OPENAI) == (404, "unsupported_path")


def test_the_proxy_reads_the_list_when_it_starts(monkeypatch, forwarding_proxy):
    monkeypatch.setattr(config, "REGISTERED_CUSTOM_PROVIDERS", [])
    loaded: dict[str, Any] = {"gateway": {"models": ["openai/gpt-4o"]}}
    monkeypatch.setattr("tokenpak.core.config_loader.load_config", lambda: loaded)
    started = server.ProxyServer(host="127.0.0.1", port=0)
    loaded["gateway"]["models"].append("openai/gpt-5")
    assert list(started.model_gateway.models) == ["openai/gpt-4o"]
    for section in ("text", ["openai/gpt-4o"], None):
        loaded["gateway"] = section
        assert _model_gateway.configured_models() is None


def test_an_entry_that_no_request_could_use_is_left_out(proxy, caplog):
    second = _custom("second", "https://api.openai.com/v1")
    claude = _custom("claude", "https://claude.test", wire="anthropic-messages")
    shadow = _custom("google", "https://shadow.example.com/v1")
    bad = [
        None,
        True,
        7,
        10**400,
        ["openai/gpt-4o"],
        "",
        "gpt-4o",
        "/gpt-4o",
        "local/",
        " local/llama-3",
        "local/a\nb",
        "nobody/llama-3",
        "codex/gpt-5",  # Only a ChatGPT sign-in works there.
        "anthropic/claude-sonnet-4-6",  # Not the OpenAI API.
        "claude/claude-sonnet-4-6",
        "google/gemini-2.5-flash",  # Two providers have this name.
        "openai/gpt-4o",  # "second" has the same address, with a key of its own.
    ]
    with caplog.at_level(logging.WARNING, _model_gateway.__name__):
        _configure(proxy, [*bad, "local/llama-3"], *_PROVIDERS, second, claude, shadow)
    assert list(proxy.model_gateway.models) == ["local/llama-3"]
    assert len(caplog.records) == len(bad)


# ── The model and the destination agree ──────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "model", "headers", "url", "sent"),
    [
        (_CHAT, "openai/gpt-4o", _OPENAI, "https://api.openai.com/v1/chat/completions", "gpt-4o"),
        (_RESPONSES, "openai/gpt-4o", _OPENAI, "https://api.openai.com/v1/responses", "gpt-4o"),
        # Only the first slash ends the name of the provider.
        (_CHAT, "west/meta/llama-3", {}, _WEST, "meta/llama-3"),
        (_CHAT, "local/llama-3", {}, "http://127.0.0.1:18081/v1/chat/completions", "llama-3"),
    ],
)
def test_the_provider_in_the_model_gets_its_own_model_name(proxy, path, model, headers, url, sent):
    body = {"input": "hi", "model": model} if path == _RESPONSES else _chat(model)
    assert _send(proxy, path, body, headers)[0] == 200
    (request,) = proxy.received
    assert str(request.url) == url
    assert json.loads(request.content) == {**body, "model": sent}
    provider = "custom-West" if model.startswith("west") else model.partition("/")[0]
    plan = proxy.get_session_receipt("gateway").route_plan
    assert plan.provider == provider.replace("local", "custom-local")


def test_an_endpoint_of_the_owner_for_openai_is_used(proxy):
    _configure(proxy, _LIST, urls={"openai-chat": "https://c.test", "openai": "https://o.test"})
    assert _send(proxy, _CHAT, _chat("openai/gpt-4o"), _OPENAI)[0] == 200
    assert _send(proxy, _RESPONSES, {"model": "openai/gpt-4o", "input": "hi"}, _OPENAI)[0] == 200
    assert [str(request.url) for request in proxy.received] == [
        "https://c.test/v1/chat/completions",
        "https://o.test/v1/responses",
    ]


@pytest.mark.parametrize("coding", ["", "gzip", "chunked"])
def test_only_the_name_of_the_provider_leaves_the_body(proxy, coding):
    # The key of another object has the same name, and the first slash is escaped here.
    raw = (
        '{ "metadata": {"model": "west/x"},\n\t"\\u006dodel" : "west\\/meta/llama-3" ,'
        ' "messages":[{"role":"user","content":"\u00e9 \\u00e9  west/meta/llama-3"}]}'
    ).encode()
    named = raw.replace(b'"west\\/meta/llama-3"', b'"meta/llama-3"')
    headers = {**_OPAQUE, "X-Claude-Code-Session-Id": "s"}
    assert _send(proxy, "/p/west/v1/chat/completions", named, headers)[0] == 200
    if coding == "gzip":
        body: Any = gzip.compress(raw)
        assert _send(proxy, _CHAT, body, {**headers, "Content-Encoding": "gzip"})[0] == 200
    elif coding == "chunked":
        with httpx.Client(trust_env=False) as client:
            answer = client.post(
                f"http://127.0.0.1:{proxy.port}{_CHAT}",
                content=iter([raw[:30], raw[30:]]),
                headers={**headers, "Content-Type": "application/json"},
            )
        assert answer.status_code == 200
    else:
        assert _send(proxy, _CHAT, raw, headers)[0] == 200
    direct, gateway = proxy.received
    assert gateway.content == direct.content
    assert gateway.url == direct.url
    assert gateway.headers["content-length"] == str(len(gateway.content))
    if not coding:
        assert gateway.headers == direct.headers


@pytest.mark.parametrize(
    "body",
    [
        _chat("gpt-4o"),
        _chat("openai/gpt-5"),
        _chat("OPENAI/gpt-4o"),
        _chat("openai/gpt-4o "),
        {"messages": []},
        {"model": None},
        {"model": ["openai/gpt-4o"]},
        {"model": 1},
    ],
)
def test_a_model_that_is_not_in_the_list_goes_nowhere(proxy, body):
    assert _refused(proxy, _CHAT, body, _OPENAI) == (404, "model_not_found")


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b"{",
        b'"openai/gpt-4o"',
        b'{"model": "openai/gpt-4o"} {}',
        b'{"model": "openai/gpt-4o", "model": "west/meta/llama-3"}',
        b'{"model": "openai/gpt-4o", "\\u006dodel": "west/meta/llama-3"}',
        b'{"model": "openai/gpt-4o", "temperature": NaN}',
        b'\xff{"model": "openai/gpt-4o"}',
        b'{"model": "openai/gpt-4o", "a": ' + b"[" * 200_000,
    ],
)
def test_a_body_with_two_meanings_goes_nowhere(proxy, raw):
    assert _refused(proxy, _CHAT, raw, _OPENAI) == (400, "invalid_request_body")


@pytest.mark.parametrize("coding", ["gzip", "br", "gzip, gzip"])
def test_a_body_that_cannot_be_decoded_goes_nowhere(proxy, coding):
    headers = {**_OPENAI, "Content-Encoding": coding}
    assert _refused(proxy, _CHAT, _chat("openai/gpt-4o"), headers) == (
        415,
        "unsupported_request_encoding",
    )


def test_a_body_that_is_too_large_after_decompression_goes_nowhere(proxy, monkeypatch):
    raw = json.dumps(_chat("openai/gpt-4o", "a" * 5_000)).encode()
    packed = gzip.compress(raw)
    headers = {**_OPENAI, "Content-Encoding": "gzip"}
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", str(len(raw) - 1))
    assert len(packed) < len(raw) - 1
    assert _refused(proxy, _CHAT, packed, headers) == (413, "request_too_large")
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", str(len(raw)))
    assert _send(proxy, _CHAT, packed, headers)[0] == 200


class _Endless(httpx.SyncByteStream):
    """An answer that goes on until the proxy closes it, or for 20 seconds."""

    closed = False

    def __iter__(self):
        for number in range(2_000):
            if self.closed:
                return
            yield f'data: {{"choices": [], "n": {number}}}\n\n'.encode()
            time.sleep(0.01)
        raise AssertionError("the proxy did not close the answer")

    def close(self) -> None:
        self.closed = True


def test_a_client_that_leaves_ends_the_streamed_answer(proxy):
    answer = _Endless()
    proxy.answer = lambda request: httpx.Response(
        200, stream=answer, headers={"Content-Type": "text/event-stream"}
    )
    body = json.dumps({**_chat("west/meta/llama-3"), "stream": True}).encode()
    head = f"POST {_CHAT} HTTP/1.1\r\nHost: 127.0.0.1:{proxy.port}\r\n"
    head += f"Content-Length: {len(body)}\r\n\r\n"
    with closing(socket.create_connection(("127.0.0.1", proxy.port), timeout=10)) as client:
        client.sendall(head.encode() + body)
        received = b""
        while b'"n": 3' not in received:
            piece = client.recv(4096)
            assert piece, received
            received += piece
    # An HTTP/1.0 answer, so no client uses this connection again.
    assert received.startswith(b"HTTP/1.0 200")
    assert proxy.shutdown.wait_for_drain(10)
    assert answer.closed
    assert json.loads(proxy.received[0].content)["model"] == "meta/llama-3"


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/gateway", 404),
        ("GET", "/gateway/v1/files", 404),
        ("POST", "/gateway/v1/embeddings", 404),
        ("POST", "/gateway/v1/messages", 404),
        ("POST", "/gateway/v1/%2e%2e/chat/completions", 404),
        ("POST", _CHAT + "?api_key=synthetic", 400),
        ("POST", _MODELS, 405),
        ("DELETE", _MODELS, 405),
        ("GET", _CHAT, 405),
        ("OPTIONS", _RESPONSES, 405),
    ],
)
def test_there_are_three_endpoints(proxy, method, path, status):
    response = proxy.send(method, path, _chat("openai/gpt-4o"), _OPENAI)
    assert (response.status, proxy.received) == (status, [])
    allowed = {_MODELS: "GET"}.get(path, "POST") if status == 405 else None
    assert response.getheader("Allow") == allowed


# ── Who sees and uses which model ────────────────────────────────────────────

_WEB = {"Origin": "https://page.example.com"}


def _usable(proxy, models: list[str], path: str, headers: dict[str, str]) -> list[str]:
    """The models for which a request reaches the provider."""
    usable = []
    for model in models:
        before = len(proxy.received)
        body = {"model": model, "input": "hi"} if path == _RESPONSES else _chat(model)
        status, _ = _send(proxy, path, body, headers)
        sent = len(proxy.received) - before
        assert (status, sent) == (200, 1) or (status in (400, 401) and sent == 0), model
        usable += [model] * sent
    return usable


@pytest.mark.parametrize(
    ("headers", "visible"),
    [
        # Without a key: a configured key, or a provider that needs none.
        ({}, ["west/meta/llama-3", "local/llama-3"]),
        ({"Authorization": "Bearer tokenpak"}, ["west/meta/llama-3", "local/llama-3"]),
        # A key that shows its vendor stays with that vendor.
        (_OPENAI, ["openai/gpt-4o"]),
        ({"x-api-key": _CLAUDE_KEY}, []),
        # Nobody can tell whose key this is. The client decides with the model.
        (_OPAQUE, _LIST),
        ({**_OPAQUE, "x-api-key": "another-key"}, []),
        # A web page gets no configured key and no local model.
        (_WEB, []),
        ({**_WEB, **_OPENAI}, ["openai/gpt-4o"]),
    ],
    ids=["none", "placeholder", "openai", "claude", "opaque", "two", "web", "web-openai"],
)
def test_the_list_shows_what_the_same_request_can_use(proxy, headers, visible):
    assert _visible(proxy, headers) == visible
    assert _usable(proxy, _LIST, _CHAT, headers) == visible


@pytest.mark.parametrize(
    "urls", [{}, {"openai-responses": "https://other.openai.azure.com/openai"}]
)
@pytest.mark.parametrize("header", [*sorted(CREDENTIAL_HEADERS), "authorization-bearer"])
def test_the_list_knows_which_header_a_provider_reads(proxy, header, urls):
    models = ["openai/m", "west/m", "local/m", "azure/m"]
    _configure(
        proxy,
        models,
        *_PROVIDERS,
        _custom("azure", "https://team.openai.azure.com/openai/v1", "GATEWAY_WEST"),
        urls=urls,
    )
    name = header.removesuffix("-bearer")
    headers = {name: ("Bearer " if header.endswith("-bearer") else "") + "an-opaque-key"}
    visible = _visible(proxy, headers)
    chat = _usable(proxy, models, _CHAT, headers)
    responses = _usable(proxy, models, _RESPONSES, headers)
    assert visible == [model for model in models if model in chat or model in responses]
    everywhere = header in ("authorization-bearer", "x-api-key")
    azure = ["azure/m"] if header == "api-key" else []
    assert chat == (models if everywhere else azure)
    # The owner can give OpenAI an Azure address for one of the two endpoints.
    if header == "api-key" and urls:
        assert responses == visible == ["openai/m", "azure/m"]
    else:
        assert responses == chat


def test_a_digest_of_the_old_body_does_not_leave(proxy):
    for body in (_chat("west/meta/llama-3"), gzip.compress(b'{"model": "west/meta/llama-3"}')):
        coding = {"Content-Encoding": "gzip"} if isinstance(body, bytes) else {}
        assert _send(proxy, _CHAT, body, {"Content-MD5": "b2xk", **coding})[0] == 200
        assert "content-md5" not in proxy.received[-1].headers


def test_each_provider_gets_only_its_own_key(proxy):
    assert _send(proxy, _CHAT, _chat("west/meta/llama-3"))[0] == 200
    assert _send(proxy, _CHAT, _chat("local/llama-3"), {"x-api-key": "tokenpak"})[0] == 200
    assert _send(proxy, _CHAT, _chat("openai/gpt-4o"), _OPENAI)[0] == 200
    west, local, openai = (request.headers for request in proxy.received)
    assert west["authorization"] == "Bearer west-key"
    assert "authorization" not in local and "x-api-key" not in local
    assert openai["authorization"] == _OPENAI["Authorization"]
    # The ChatGPT sign-in on this computer is no key of the gateway.
    body = {"model": "openai/gpt-4o", "input": "hi"}
    assert _refused(proxy, _RESPONSES, body) == (401, "credential_required")


def test_the_credential_router_adds_no_stored_sign_in(proxy, monkeypatch):
    stored = Credential(
        "codex", "openai", KIND_OAUTH, "test", "codex-cli", REFRESH_NONE, secret_ref="codex"
    )
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setattr("tokenpak.creds.router.discover_all", lambda: [stored])
    monkeypatch.setattr("tokenpak.creds.router.load_rules", list)
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "stored-sign-in")
    selected = {"X-Tokenpak-Credential": "codex"}
    body = {"model": "openai/gpt-4o", "input": "hi"}
    assert _refused(proxy, _RESPONSES, body, selected) == (401, "credential_required")
    assert "openai/gpt-4o" not in _visible(proxy, selected)
    # The key of the client stays, also when the client names the stored one.
    assert _send(proxy, _RESPONSES, body, {**_OPENAI, **selected})[0] == 200
    assert proxy.received[0].headers["authorization"] == _OPENAI["Authorization"]
    # An ordinary request gets the stored one, so the router did have it to give.
    ordinary = {**body, "model": "gpt-4o"}
    assert _send(proxy, "/v1/responses", ordinary, {**_OPENAI, **selected})[0] == 200
    assert proxy.received[1].headers["authorization"] == "Bearer stored-sign-in"


@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
def test_a_late_reply_does_not_follow_a_provider_to_another_address(proxy, tmp_path, swept):
    """The owner gives the provider another address and starts the proxy again."""
    old, new = (f"https://west.example.com/v1?team={team}" for team in ("blue", "red"))
    _configure(proxy, ["west/gpt-4o"], _custom("west", old))
    _hold(proxy, _CHAT, "west/gpt-4o")
    _expire(tmp_path, swept)
    _configure(proxy, ["west/gpt-4o"], _custom("west", new))
    assert _send(proxy, _CHAT, _late("west/gpt-4o"), _OPAQUE)[0] == 402
    assert proxy.received == []
    _configure(proxy, ["west/gpt-4o"], _custom("west", old))
    assert _send(proxy, _CHAT, _late("west/gpt-4o"), _OPAQUE)[0] == 200
    assert [str(request.url) for request in proxy.received] == [f"{_WEST}?team=blue"]


def test_a_second_account_at_openai_takes_an_openai_key(proxy):
    _configure(proxy, ["second/gpt-4o"], _custom("second", "https://api.openai.com/v1", "NOT_SET"))
    assert _visible(proxy, _OPENAI) == ["second/gpt-4o"]
    assert _send(proxy, _CHAT, _chat("second/gpt-4o"), _OPENAI)[0] == 200


def test_the_token_of_the_proxy_opens_the_gateway_and_stays_here(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "proxy-token")
    token = {"Authorization": "Bearer proxy-token"}
    assert _visible(proxy, token) == ["west/meta/llama-3", "local/llama-3"]
    assert _send(proxy, _CHAT, _chat("west/meta/llama-3"), token)[0] == 200
    assert proxy.received[0].headers["authorization"] == "Bearer west-key"


def test_no_answer_has_a_key_or_a_prompt(proxy, caplog):
    caplog.set_level(logging.DEBUG)
    headers = {**_OPAQUE, "x-api-key": "another-secret"}
    answers = [
        proxy.send("GET", _MODELS, None, _OPAQUE).body,
        proxy.send("GET", _MODELS).body,
        proxy.send("POST", _CHAT, _chat("west/meta/llama-3", "private text"), headers).body,
        proxy.send("POST", _CHAT, _chat("west/secret-model", "private text"), _OPENAI).body,
        proxy.send("POST", _CHAT, _chat("west/meta/llama-3", "private text"), _OPENAI).body,
        proxy.send("POST", _CHAT, b'{"private text": ', _OPAQUE).body,
    ]
    shown = b"".join(answers).decode() + caplog.text
    for secret in ("west-key", "key-of-a-gateway", "another-secret", _OPENAI_KEY, "private text"):
        assert secret not in shown
    assert "west.example.com" not in shown and "GATEWAY_WEST" not in shown
    assert proxy.received == []


# ── The guard, the scan and the count are the ones of every request ──────────


def _hold(proxy, path: str, model: str) -> str:
    before = len(proxy.received)
    status, answer = _send(proxy, path, _chat(model, _LONG), _OPAQUE)
    assert (status, len(proxy.received)) == (402, before)
    return answer["error"]["pending_id"]


def _late(model: str) -> dict[str, Any]:
    body = _chat(model, _LONG)
    body["messages"] += [
        {"role": "assistant", "content": "The request is held. Proceed?"},
        {"role": "user", "content": "yes"},
    ]
    return body


def _expire(tmp_path, swept: bool) -> None:
    _rows(tmp_path, f"UPDATE pending_requests SET expires_at = {time.time() - 5}")
    if swept:
        assert PendingStore(str(tmp_path / "guard.db")).expire_old() == 1


_ROUTES = {
    "gateway": (_CHAT, "west/gpt-4o"),
    "named": ("/p/west/v1/chat/completions", "gpt-4o"),
    "other-model": (_CHAT, "local/gpt-4o"),
}


@pytest.mark.parametrize(
    ("held", "other"), [("gateway", "named"), ("named", "gateway"), ("gateway", "other-model")]
)
@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
def test_only_the_same_route_releases_a_hold(proxy, tmp_path, held, other, reply):
    _configure(proxy, ["west/gpt-4o", "local/gpt-4o"])
    (path, model), (other_path, other_model) = _ROUTES[held], _ROUTES[other]
    _hold(proxy, path, model)
    assert _refused(proxy, other_path, _chat(other_model, reply), _OPAQUE) == (
        402,
        "tokenpak_guard_replay_route_mismatch",
    )
    assert _rows(tmp_path, "SELECT status FROM pending_requests") == ["pending"]
    assert _rows(tmp_path, "SELECT count(*) FROM context_approvals") == [0]
    assert _send(proxy, path, _chat(model, reply), _OPAQUE)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [_chat("gpt-4o", _LONG)]
    assert proxy.received[0].url == _WEST


@pytest.mark.parametrize("other", ["named", "other-model"])
def test_another_route_does_not_use_a_saved_approval_of_the_gateway(proxy, tmp_path, other):
    _configure(proxy, ["west/gpt-4o", "local/gpt-4o"])
    path, model = _ROUTES["gateway"]
    _hold(proxy, path, model)
    assert _send(proxy, path, _chat(model, "[TPK: allow=session max=$5] go"), _OPAQUE)[0] == 200
    left = "SELECT remaining_cost FROM context_approvals"
    before = _rows(tmp_path, left)
    assert len(before) == 1
    other_path, other_model = _ROUTES[other]
    assert _send(proxy, other_path, _chat(other_model, "more " + _LONG), _OPAQUE)[0] == 402
    assert _rows(tmp_path, left) == before
    assert _send(proxy, other_path, _chat(other_model, "[TPK: cancel]"), _OPAQUE)[0] == 200
    assert _rows(tmp_path, left) == []
    assert len(proxy.received) == 1


def test_a_saved_approval_counts_for_one_endpoint_on_the_gateway(proxy, tmp_path):
    _configure(proxy, ["west/gpt-4o"])
    _hold(proxy, _CHAT, "west/gpt-4o")
    approval = _chat("west/gpt-4o", "[TPK: allow=session max=$5] go")
    assert _send(proxy, _CHAT, approval, _OPAQUE)[0] == 200
    assert _send(proxy, _CHAT, _chat("west/gpt-4o", "more " + _LONG), _OPAQUE)[0] == 200
    left = "SELECT remaining_cost FROM context_approvals"
    before = _rows(tmp_path, left)
    assert len(before) == 1
    other = {"model": "west/gpt-4o", "input": "more " + _LONG}
    assert _send(proxy, _RESPONSES, other, _OPAQUE)[0] == 402
    assert (len(proxy.received), _rows(tmp_path, left)) == (2, before)


@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
@pytest.mark.parametrize(
    ("path", "model"),
    [("/v1/chat/completions", "gpt-4o"), _ROUTES["named"], _ROUTES["other-model"]],
    ids=["ordinary", "named", "other-provider"],
)
def test_a_late_reply_approves_only_the_same_gateway_endpoint(proxy, tmp_path, path, model, swept):
    _configure(proxy, ["west/gpt-4o", "local/gpt-4o"])

    _hold(proxy, _CHAT, "west/gpt-4o")
    _expire(tmp_path, swept)
    if swept:
        [stored] = _rows(tmp_path, "SELECT held_route FROM pending_requests")
        # The mark says that the gateway was used. It has no provider and no address.
        assert json.loads(stored)[0].startswith("/gateway/p/#")
        assert "west" not in stored and "completions" not in stored
    assert _send(proxy, path, _late(model), _OPAQUE)[0] == 402
    assert proxy.received == []
    assert _send(proxy, _CHAT, _late("west/gpt-4o"), _OPAQUE)[0] == 200
    assert [str(request.url) for request in proxy.received] == [_WEST]


def test_a_refused_request_uses_no_directive(proxy):
    """A key of another vendor is refused before the guard reads the message."""
    _configure(proxy, ["west/gpt-4o"])
    approved = _chat("west/gpt-4o", "[TPK: allow=once] " + _LONG)
    assert _refused(proxy, _CHAT, approved, _OPENAI) == (400, "credential_vendor_mismatch")
    assert _send(proxy, _CHAT, approved, _OPAQUE)[0] == 200
    assert _send(proxy, _CHAT, approved, _OPAQUE)[0] == 402
    assert len(proxy.received) == 1


def test_the_scan_of_the_sent_text_applies(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    body = _chat("west/meta/llama-3", "AWS key " + "AKIA" + "Z7Q4W8E2R5T9Y3U6")
    assert _send(proxy, _CHAT, body, _OPAQUE)[0] == 403
    assert proxy.received == []


def test_the_session_counts_a_gateway_request(proxy):
    before = proxy.session["requests"]
    assert _send(proxy, _CHAT, _chat("west/meta/llama-3"), _OPAQUE)[0] == 200
    assert proxy.shutdown.wait_for_drain(10)
    assert proxy.session["requests"] == before + 1


def test_a_proxy_that_stops_takes_no_gateway_request(proxy):
    proxy.shutdown.begin()
    assert _refused(proxy, _CHAT, _chat("local/llama-3")) == (503, "service_unavailable")
