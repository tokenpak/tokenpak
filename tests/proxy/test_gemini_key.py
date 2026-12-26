# SPDX-License-Identifier: Apache-2.0
"""Gemini requests with Google's own key go through the proxy, and no file keeps the key."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from tests.proxy._stored_files import read_files
from tokenpak.proxy.url_credentials import error_text, take_google_key, without_credentials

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
def proxy(recording_proxy):
    recording_proxy.answer = _answer
    return recording_proxy


def _files_with_the_key(server, tmp_path):
    deadline = time.monotonic() + 5
    while not (tmp_path / "monitor.db").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    server.monitor.flush(timeout=5)
    files = read_files(tmp_path)
    assert any(path.name == "monitor.db" for path in files)
    assert any(path.name.startswith("execution_ledger.db") for path in files)
    return [path.name for path, content in files.items() if KEY.encode() in content]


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


def _refused_header(_request):
    raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {KEY}'")


def test_an_error_about_a_header_does_not_show_its_value(proxy, tmp_path, capfd):
    proxy.answer = _refused_header
    response = proxy.send("POST", f"/v1beta{MODEL}:generateContent", GEMINI, {"x-api-key": KEY})
    assert response.status == 502
    assert KEY.encode() not in response.body
    printed = "".join(capfd.readouterr())
    assert "LocalProtocolError |" in printed
    assert KEY not in printed
    assert [path for path in tmp_path.rglob("*.json") if KEY in path.read_text("utf-8")] == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.LocalProtocolError("Illegal header value b'Bearer it\\'s'"), "Illegal header value"),
        (httpx.LocalProtocolError("Illegal header value 'k'"), "Illegal header value"),
        (httpx.LocalProtocolError("Too little data"), "Too little data"),
        (httpx.ConnectError("no 'route'"), "no 'route'"),
    ],
)
def test_error_text(error, expected):
    assert error_text(error) == expected


@pytest.mark.parametrize("name", ["x-goog-api-key", "Authorization"])
@pytest.mark.parametrize("url", [f"/v1beta{MODEL}:generateContent", "/v1/messages"])
def test_space_around_a_key_header_is_not_sent(proxy, url, name):
    value = f"Bearer {KEY}" if name == "Authorization" else KEY
    headers = {"x-api-key": "k", name: f"{value} \t"}
    assert proxy.send("POST", url, GEMINI, headers).status == 200
    (request,) = proxy.received
    sent = request.headers.get_list(name)
    assert sent == ([value] if name == "Authorization" or "v1beta" in url else [])


@pytest.mark.parametrize("value", ["", "  ", None])
def test_a_request_without_a_key_gets_401(proxy, value):
    headers = {} if value is None else {"x-goog-api-key": value}
    for url in (f"/v1beta{MODEL}:generateContent", f"/v1beta{MODEL}:generateContent?key="):
        response = proxy.send("POST", url, GEMINI, headers)
        assert response.status == 401
        assert b"x-goog-api-key" in response.body
        assert (b"present but empty" in response.body) is (value is not None)
    assert proxy.received == []


@pytest.mark.parametrize("name", ["x-goog-api-key", "x-api-key"])
def test_an_empty_key_header_does_not_refuse_another_key(proxy, name):
    headers = {name: "", "Authorization": "Bearer t"}
    assert proxy.send("POST", f"/v1beta{MODEL}:generateContent", GEMINI, headers).status == 200
    assert proxy.received[0].headers["authorization"] == "Bearer t"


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
    assert proxy.send(method, f"{path}?key={KEY}", body).status == 200
    assert [(r.method, str(r.url)) for r in proxy.received] == [(method, GOOGLE + path)] * 3
    assert [r.headers["x-goog-api-key"] for r in proxy.received] == [KEY] * 3


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("url", ["/v1beta/files/a", "/upload/v1/files", f"{GOOGLE}/v1/files/a"])
def test_a_proxy_that_stops_sends_nothing(proxy, monkeypatch, method, url):
    monkeypatch.setattr(type(proxy.shutdown), "is_shutting_down", True)
    assert proxy.send(method, url, None, {"x-goog-api-key": KEY}).status == 503
    assert proxy.received == []


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("headers", [{"x-api-key": "k"}, {"Authorization": "Bearer t"}, {}])
def test_a_short_path_of_another_provider_is_not_forwarded(proxy, method, headers):
    assert proxy.send(method, "/v1/cachedContents/a", None, headers).status == 404
    assert proxy.send(method, "/other/v1beta/files/a", None, {"x-goog-api-key": KEY}).status == 404
    assert proxy.received == []


def test_a_google_key_never_goes_to_another_provider(proxy):
    body = {"model": "gpt-5.5", "messages": [{"role": "user", "content": "x"}]}
    headers = {"Authorization": f"Bearer {KEY}", "x-api-key": KEY, "anthropic-version": "1"}
    assert proxy.send("POST", "/v1beta/openai/chat/completions", body, headers).status == 200
    (request,) = proxy.received
    assert str(request.url) == GOOGLE + "/v1beta/openai/chat/completions"

    google_key = {"x-goog-api-key": KEY}
    for url in (
        "/v1/chat/completions",
        "/v1/responses",
        "/codex/responses",
        "/v1/messages",
        f"{OPENAI}/v1/chat/completions",
    ):
        assert proxy.send("POST", url, body, google_key).status == 401
    # Requests that the proxy does not read.
    for url in (f"{OPENAI}/v1/embeddings", f"{ANTHROPIC}/v1/files"):
        assert proxy.send("POST", url, {}, google_key).status == 200
    assert len(proxy.received) == 3
    assert not [r for r in proxy.received[1:] if KEY in str(r.headers.raw)]
    # Another host can be a gateway to Google, so there the key stays.
    proxy._intercept_hosts = {"gateway.test"}
    assert proxy.send("POST", "https://gateway.test/v1/files", {}, google_key).status == 200
    assert proxy.received[-1].headers["x-goog-api-key"] == KEY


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


def test_the_asgi_server_does_the_same(proxy, monkeypatch, tmp_path):
    from tokenpak.proxy import server_async

    received = []

    error = []

    def upstream(request):
        if error:
            error[0](request)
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
                ("POST", "/v1/messages", anthropic, {"x-api-key": "k ", "x-goog-api-key": KEY}),
            ):
                assert (
                    await user.request(method, path, json=body, headers=headers)
                ).status_code == 200
            error.append(_refused_header)
            response = await user.post("/v1/messages", json=anthropic, headers={"x-api-key": KEY})
            assert (response.status_code, KEY in response.text) == (502, False)
            (record,) = (tmp_path / "home").rglob("recovery/**/*.json")
            assert KEY not in record.read_text("utf-8")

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
    assert received[-1].headers["x-api-key"] == "k"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{GOOGLE}/v1/x?key=a%2Bb", (f"{GOOGLE}/v1/x", "a+b")),
        (f"{GOOGLE}/v1/x?alt=sse&key=a&q=%20z", (f"{GOOGLE}/v1/x?alt=sse&q=%20z", "a")),
        (f"{GOOGLE}/v1/x?%6Bey=a", (f"{GOOGLE}/v1/x", "a")),
        (f"{GOOGLE}/v1/x?$key=a&key=b", (f"{GOOGLE}/v1/x", "a")),
        (f"{GOOGLE}/v1/x?key=&key=%20&key=b", (f"{GOOGLE}/v1/x", "b")),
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
        ("https://h.test/x?X-Api-Key=s", "https://h.test/x?X-Api-Key=REDACTED"),
        ("https://h.test/x?x-goog-api-key=s", "https://h.test/x?x-goog-api-key=REDACTED"),
        ("https://h.test/x?subscription-key=s", "https://h.test/x?subscription-key=REDACTED"),
        ("https://h.test/x?client_secret=s", "https://h.test/x?client_secret=REDACTED"),
        ("https://h.test/x?auth_token=s", "https://h.test/x?auth_token=REDACTED"),
        ("https://user:s@h.test:8443/x", "https://h.test:8443/x"),
        ("https://user:s@h.test/x?token=s", "https://h.test/x?token=REDACTED"),
        ("https://[bad/x?key=s", "https://[bad/x"),
    ],
)
def test_without_credentials(url, expected):
    assert without_credentials(url) == expected
