# SPDX-License-Identifier: Apache-2.0
"""Gemini requests with Google's own key go through the proxy, and no file keeps the key."""

from __future__ import annotations

import asyncio
import http.client
import json
import time

import httpx
import pytest

from tokenpak.proxy import circuit_breaker
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.url_credentials import take_google_key, without_credentials

KEY = "AIzaTESTKEY"
GOOGLE = "https://generativelanguage.googleapis.com"
OPENAI = "https://api.openai.com"
ANTHROPIC = "https://api.anthropic.com"
MODEL = "/models/gemini-2.5-flash"
TOOL = {"name": "f", "description": "d", "parameters": {"type": "object", "properties": {}}}
GEMINI = {
    "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
    "systemInstruction": {"parts": [{"text": "s"}]},
    "tools": [{"functionDeclarations": [TOOL]}],
}


class _Stream(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    def __iter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


def _answer(request):
    if "streamGenerateContent" in str(request.url):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_Stream(b"data: {}\n\n")
        )
    return httpx.Response(200, json={})


@pytest.fixture
def proxy(tmp_path, monkeypatch, forwarding_proxy):
    """``send(method, url, body, headers)`` through a real proxy, and what the provider got."""
    monkeypatch.setattr(
        circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry(), raising=True
    )
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"spend_guard": {"enabled": False}}))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor_module._stop_db_write_queue(timeout=3)
    server = forwarding_proxy()
    server.received = []
    server.answer = _answer

    def upstream(request):
        request.read()
        server.received.append(request)
        return server.answer(request)

    server._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(upstream)
    )
    server.start(blocking=False)

    def send(method, url, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        data = None if body is None else json.dumps(body).encode()
        connection.request(method, url, data, {"Content-Type": "application/json", **headers})
        response = connection.getresponse()
        response.body = response.read()
        connection.close()
        return response

    server.send = send
    yield server
    server.stop()
    monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def _files_with_the_key(server, tmp_path):
    deadline = time.monotonic() + 5
    while not (tmp_path / "monitor.db").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    server.monitor.flush(timeout=5)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert any(path.name == "monitor.db" for path in files)
    assert any(path.name.startswith("execution_ledger.db") for path in files)
    return [path.name for path in files if KEY.encode() in path.read_bytes()]


@pytest.mark.parametrize("base", [GOOGLE, ""], ids=["full-url", "path"])
@pytest.mark.parametrize("version", ["v1", "v1beta", "v1alpha"])
@pytest.mark.parametrize("operation", ["generateContent", "streamGenerateContent?alt=sse"])
@pytest.mark.parametrize("place", ["header", "query", "query-and-bearer"])
def test_google_accepts_the_request_and_no_file_has_the_key(
    proxy, tmp_path, place, operation, version, base
):
    url = f"/{version}{MODEL}:{operation}"
    headers = {"header": {"x-goog-api-key": KEY}, "query-and-bearer": {"Authorization": "Bearer t"}}
    sent_url = url if place == "header" else f"{url}{'&' if '?' in url else '?'}key={KEY}"
    response = proxy.send("POST", base + sent_url, GEMINI, headers.get(place, {}))

    assert response.status == 200, response.body
    (request,) = proxy.received
    assert str(request.url) == GOOGLE + url
    assert request.headers.get_list("x-goog-api-key") == [KEY]
    assert request.headers.get("authorization") == headers.get(place, {}).get("Authorization")
    assert json.loads(request.content) == GEMINI
    assert _files_with_the_key(proxy, tmp_path) == []


CHAT = {
    "model": "gpt-5.5",
    "messages": [{"role": "user", "content": "x"}],
    "tools": [{"type": "function", "function": TOOL}],
}


def test_no_file_has_a_key_from_the_url_of_another_provider(proxy, tmp_path):
    url = f"{OPENAI}/v1/chat/completions?api_key={KEY}"
    assert proxy.send("POST", url, CHAT, {"Authorization": "Bearer t"}).status == 200
    assert str(proxy.received[0].url) == url
    assert _files_with_the_key(proxy, tmp_path) == []


@pytest.mark.parametrize("chunks", [[], [b"data: {}\n\n"]], ids=["before", "in-the-answer"])
def test_the_recovery_record_of_a_broken_request_has_no_key(proxy, tmp_path, monkeypatch, chunks):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_MAX_RETRIES", "0")
    proxy.answer = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_Stream(*chunks, httpx.ReadError("connection lost")),
    )
    url = f"{OPENAI}/v1/chat/completions?api_key={KEY}"
    proxy.send("POST", url, {**CHAT, "stream": True}, {"Authorization": "Bearer t"})
    records = list((tmp_path / "home").rglob("recovery/**/*.json"))
    assert records
    assert not [path for path in records if KEY in path.read_text(encoding="utf-8")]


@pytest.mark.parametrize("value", ["", "  ", None])
def test_a_request_without_a_key_gets_401(proxy, value):
    headers = {} if value is None else {"x-goog-api-key": value}
    for url in (f"/v1beta{MODEL}:generateContent", f"/v1beta{MODEL}:generateContent?key="):
        response = proxy.send("POST", url, GEMINI, headers)
        assert response.status == 401
        assert b"x-goog-api-key" in response.body
    assert proxy.received == []


@pytest.mark.parametrize(("header", "query"), [(KEY, "other"), ("", KEY)])
def test_a_key_header_wins_over_a_key_in_the_url(proxy, header, query):
    url = f"/v1beta{MODEL}:generateContent?key={query}"
    assert proxy.send("POST", url, GEMINI, {"x-goog-api-key": header}).status == 200
    (request,) = proxy.received
    assert request.headers.get_list("x-goog-api-key") == [KEY]
    assert request.url.query == b""


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1beta/models"),
        ("GET", "/v1/models"),
        ("GET", "/v1/files/a"),
        ("GET", "/v1beta/cachedContents"),
        ("POST", "/v1beta/cachedContents"),
        ("POST", "/upload/v1beta/files"),
        ("POST", "/upload/v1/files"),
        ("PATCH", "/v1beta/cachedContents/a"),
        ("PATCH", "/v1/cachedContents/a"),
        ("DELETE", "/v1beta/files/a"),
        ("DELETE", "/v1/files/a"),
    ],
)
def test_files_caches_and_models_reach_google(proxy, method, path):
    body = None if method in ("GET", "DELETE") else {"ttl": "60s"}
    assert proxy.send(method, path, body, {"x-goog-api-key": KEY}).status == 200
    assert proxy.send(method, GOOGLE + path, body, {"x-goog-api-key": KEY}).status == 200
    assert [(r.method, str(r.url)) for r in proxy.received] == [(method, GOOGLE + path)] * 2


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("headers", [{"x-api-key": "k"}, {"Authorization": "Bearer t"}, {}])
def test_a_short_path_of_another_provider_is_not_forwarded(proxy, method, headers):
    assert proxy.send(method, "/v1/files/a", None, headers).status == 404
    assert proxy.send(method, "/other/v1beta/files/a", None, {"x-goog-api-key": KEY}).status == 404
    assert proxy.received == []


def test_a_google_key_never_goes_to_another_provider(proxy):
    body = {"model": "gpt-5.5", "messages": [{"role": "user", "content": "x"}]}
    headers = {"Authorization": f"Bearer {KEY}", "x-api-key": KEY, "anthropic-version": "1"}
    assert proxy.send("POST", "/v1beta/openai/chat/completions", body, headers).status == 200
    (request,) = proxy.received
    assert str(request.url) == GOOGLE + "/v1beta/openai/chat/completions"


@pytest.mark.parametrize(
    ("url", "body", "marked"),
    [
        (f"{GOOGLE}/v1beta{MODEL}:generateContent", GEMINI, False),
        (f"{OPENAI}/v1/chat/completions", CHAT, False),
        (
            f"{OPENAI}/v1/responses",
            {"model": "gpt-5.5", "input": "x", "tools": [{"type": "function", **TOOL}]},
            False,
        ),
        (
            f"{ANTHROPIC}/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 5,
                "system": "s",
                "messages": [{"role": "user", "content": "x"}],
                "tools": [{"name": "f", "input_schema": {"type": "object"}}],
            },
            True,
        ),
    ],
    ids=["gemini", "chat", "responses", "messages"],
)
@pytest.mark.parametrize("query", ["", "?beta=true"])
def test_only_anthropic_requests_get_cache_markers(proxy, url, body, marked, query):
    headers = {"Authorization": "Bearer t"}
    assert proxy.send("POST", url + query, body, headers).status == 200
    (request,) = proxy.received
    assert (b"cache_control" in request.content) is marked
    if not marked:
        assert json.loads(request.content) == body


def test_the_asgi_server_does_the_same(proxy, monkeypatch):
    from tokenpak.proxy import server_async

    received = []

    def upstream(request):
        received.append(request)
        return _answer(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    monkeypatch.setattr(server_async, "_async_client", client)
    monkeypatch.setattr(server_async, "_proxy_server_ref", None)
    transport = httpx.ASGITransport(app=server_async.create_async_app(proxy))
    anthropic = {"model": "claude-sonnet-4-6", "system": "s", "messages": []}

    async def run():
        async with httpx.AsyncClient(transport=transport, base_url="http://proxy.test") as user:
            for method, path, body, headers in (
                ("POST", f"/v1beta{MODEL}:generateContent?key={KEY}", GEMINI, {}),
                ("POST", f"/v1{MODEL}:generateContent", GEMINI, {"x-goog-api-key": KEY}),
                ("POST", "/upload/v1beta/files", {}, {"x-goog-api-key": KEY}),
                ("DELETE", "/v1beta/files/a", None, {"x-goog-api-key": KEY}),
                ("POST", "/v1/chat/completions", CHAT, {"Authorization": "Bearer t"}),
                ("POST", "/v1/messages", anthropic, {"x-api-key": "k"}),
            ):
                assert (
                    await user.request(method, path, json=body, headers=headers)
                ).status_code == 200

    asyncio.run(run())
    assert [str(request.url) for request in received] == [
        f"{GOOGLE}/v1beta{MODEL}:generateContent",
        f"{GOOGLE}/v1{MODEL}:generateContent",
        f"{GOOGLE}/upload/v1beta/files",
        f"{GOOGLE}/v1beta/files/a",
        f"{OPENAI}/v1/chat/completions",
        f"{ANTHROPIC}/v1/messages",
    ]
    assert [request.headers.get("x-goog-api-key") for request in received] == [KEY] * 4 + [None] * 2
    assert [b"cache_control" in request.content for request in received] == [False] * 5 + [True]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{GOOGLE}/v1/x?key=a%2Bb", (f"{GOOGLE}/v1/x", "a+b")),
        (f"{GOOGLE}/v1/x?alt=sse&key=a&q=%20z", (f"{GOOGLE}/v1/x?alt=sse&q=%20z", "a")),
        (f"{GOOGLE}/v1/x?%6Bey=a", (f"{GOOGLE}/v1/x", "a")),
        (f"{GOOGLE}/v1/x?$key=a&key=b", (f"{GOOGLE}/v1/x", "a")),
        (f"{GOOGLE}/v1/x?key=&key=b", (f"{GOOGLE}/v1/x", "b")),
        # No key to move: the URL stays as it is.
        (f"{GOOGLE}/v1/x?key=", (f"{GOOGLE}/v1/x?key=", "")),
        (f"{GOOGLE}/v1/x?key=a%0D%0Ab", (f"{GOOGLE}/v1/x?key=a%0D%0Ab", "")),
        (f"{GOOGLE}/v1/x?key=%C3%A9", (f"{GOOGLE}/v1/x?key=%C3%A9", "")),
        (f"{GOOGLE}/v1/key:x?monkey=1", (f"{GOOGLE}/v1/key:x?monkey=1", "")),
        (f"{OPENAI}/v1/x?key=a", (f"{OPENAI}/v1/x?key=a", "")),
        ("https://h.test/googleapis.com?key=a", ("https://h.test/googleapis.com?key=a", "")),
    ],
)
def test_take_google_key(url, expected):
    assert take_google_key(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", ""),
        ("https://h.test/v1/x", "https://h.test/v1/x"),
        ("https://h.test/v1/x?alt=sse&n=1", "https://h.test/v1/x?alt=sse&n=1"),
        ("https://h.test/x?key=s", "https://h.test/x?key=REDACTED"),
        ("https://h.test/x?a=1&API-Key=s&b=2", "https://h.test/x?a=1&API-Key=REDACTED&b=2"),
        ("https://h.test/x?access%5Ftoken=s", "https://h.test/x?access%5Ftoken=REDACTED"),
        ("https://user:s@h.test:8443/x", "https://h.test:8443/x"),
        ("https://user:s@h.test/x?token=s", "https://h.test/x?token=REDACTED"),
        ("https://[bad/x?key=s", "https://[bad/x"),
    ],
)
def test_without_credentials(url, expected):
    assert without_credentials(url) == expected
