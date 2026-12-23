"""Answers of the provider on their way to the client, in both proxy servers.

Codex gets its 429 answers at once and unchanged, and no answer names an encoding
that the proxy has already removed. Each request goes over loopback only.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import socket
import sqlite3
import threading
import time
import zlib
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
import zstandard
from httpx._decoders import SUPPORTED_DECODERS

from tokenpak.proxy import circuit_breaker, monitor, server, server_async
from tokenpak.proxy.upstream_retry import UpstreamRetryPolicy, client_headers

CODEX = "https://chatgpt.com/backend-api/codex/responses"
OPENAI = "https://api.openai.com/v1/responses"
BUSY = b'{"error":{"code":"rate_limit_exceeded"}}'
DONE = b'{"id":"fixture-response"}'


@pytest.fixture(params=["sync", "async"])
def exchange(tmp_path, monkeypatch, request):
    """Real temporary proxy, upstream and ledger; only retry sleeps are virtual."""
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_MODE", "strict")
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
    monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "example.test")
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    from tokenpak.core.config import get_config

    monkeypatch.setitem(
        get_config(), "auth", {"oauth_auto_refresh": False, "auto_clear_cooldowns": False}
    )

    def no_credentials():
        pytest.fail("A fixture request must never load upstream credentials")

    monkeypatch.setattr(server, "_load_codex_credentials", no_credentials)
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] in {"127.0.0.1", "::1"}, address
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    waits = []
    fake_time = SimpleNamespace(**{name: getattr(time, name) for name in dir(time)})
    fake_time.sleep = waits.append
    monkeypatch.setattr(server, "time", fake_time)
    async_time = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio)})

    async def sleep(delay):
        waits.append(delay)

    async_time.sleep = sleep
    monkeypatch.setattr(server_async, "asyncio", async_time)
    circuit_breaker._reset_registry_for_testing()
    circuit_breaker._reset_rl_registry_for_testing()
    state = SimpleNamespace(replies=[], attempts=[])

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            status, headers, body = state.replies[
                min(len(state.attempts) - 1, len(state.replies) - 1)
            ]
            self.send_response(status)
            headers = list(getattr(headers, "items", lambda: headers)())
            for key, value in headers:
                self.send_header(key, value)
            chunked = ("Transfer-Encoding", "chunked") in headers
            if not chunked:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if chunked:
                for chunk in (body[:3], body[3:]):
                    if chunk:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(
        target=lambda: upstream.serve_forever(poll_interval=0.01), daemon=True
    )
    thread.start()
    proxy = server.ProxyServer(host="127.0.0.1", port=0)
    pool = proxy._connection_pool

    def local_url(url):
        state.attempts.append(url)
        reply = state.replies[min(len(state.attempts) - 1, len(state.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return f"http://127.0.0.1:{upstream.server_port}{urlsplit(url).path}"

    class LocalPool:
        def request(self, method, url, **kwargs):
            return pool.request(method, local_url(url), **kwargs)

        @contextmanager
        def stream(self, method, url, **kwargs):
            with pool.stream(method, local_url(url), **kwargs) as response:
                yield response

        def __getattr__(self, name):
            return getattr(pool, name)

    proxy._connection_pool = LocalPool()
    proxy.start(blocking=False)
    assert proxy.monitor is not None
    assert str(tmp_path) in str(proxy.monitor.db_path)

    async def async_request(target, payload, headers):
        from starlette.requests import Request

        monkeypatch.setattr(server_async, "_proxy_server_ref", proxy)
        async with httpx.AsyncClient(trust_env=False, verify=False) as client:

            class LocalAsyncClient:
                async def request(self, method, url, **kwargs):
                    return await client.request(method, local_url(url), **kwargs)

                def stream(self, method, url, **kwargs):
                    return client.stream(method, local_url(url), **kwargs)

            monkeypatch.setattr(server_async, "_async_client", LocalAsyncClient())

            async def receive():
                return {"type": "http.request", "body": json.dumps(payload).encode()}

            incoming = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": target,
                    "headers": [
                        (key.lower().encode(), value.encode()) for key, value in headers.items()
                    ],
                },
                receive,
            )
            if target.startswith("/v1/"):
                incoming.scope.update(
                    {"scheme": "http", "server": ("127.0.0.1", proxy.port), "query_string": b""}
                )
                response = await server_async.handle_v1_proxy(incoming)
            else:
                response = await server_async._forward_request(incoming, target)
            if hasattr(response, "body_iterator"):
                body = b"".join([chunk async for chunk in response.body_iterator])
            else:
                body = response.body
            return response.status_code, response.headers.items(), body

    def run(*replies, stream, target=CODEX, keep_circuits=False):
        if not keep_circuits:
            circuit_breaker._reset_registry_for_testing()
            circuit_breaker._reset_rl_registry_for_testing()
        state.replies = replies
        state.attempts.clear()
        waits.clear()
        payload = {"model": "fixture-model", "stream": stream, "input": "hello"}
        connection = HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            headers = {
                "Authorization": "Bearer fixture-credential",
                "Content-Type": "application/json",
            }
            if request.param == "async":
                status, received_headers, body = asyncio.run(
                    async_request(target, payload, headers)
                )
            else:
                connection.request("POST", target, json.dumps(payload), headers)
                response = connection.getresponse()
                body = response.read()
                status = response.status
                received_headers = [(key.lower(), value) for key, value in response.getheaders()]
            return SimpleNamespace(
                status=status,
                body=body,
                headers=dict(received_headers),
                header_lines=received_headers,
                tried=(status, len(state.attempts), list(waits)),
            )
        finally:
            connection.close()

    try:
        run.backend, run.ledger = request.param, proxy.monitor.db_path
        run.wait = lambda: proxy.shutdown.wait_for_drain(timeout=5)
        yield run
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=2)
        circuit_breaker._reset_registry_for_testing()
        circuit_breaker._reset_rl_registry_for_testing()


STREAMS = (True, False)
RETRY_AFTER = [
    *(None, "", "0", "0.5", "120", "-1", "NaN", "Infinity", "nonsense"),
    *("Fri, 05 Dec 2026 10:00:00 GMT", "1" + "0" * 400),
]


def test_codex_gets_a_429_at_once_with_the_advice_of_the_provider(exchange):
    for stream, advice in product(STREAMS, RETRY_AFTER):
        sent = {
            "content-type": "application/json",
            "retry-after-ms": "1250",
            "x-should-retry": "false",
            "x-ratelimit-remaining": "0",
            **({} if advice is None else {"rEtRy-AfTeR": advice}),
        }
        result = exchange((429, sent, BUSY), stream=stream)
        assert (result.tried, result.body) == ((429, 1, []), BUSY), (stream, advice)
        assert result.headers.get("retry-after") == advice
        assert {k: v for k, v in sent.items() if k.islower()}.items() <= result.headers.items()


BODIES = [
    *(b"", b"busy", b"\xff\x00", b"{}", b"[]", b"null", b'{"error":null}', b'{"error":[]}'),
    b'{"error":{"code":"new_kind","message":"\\ud800","count":NaN}}',
]


def test_the_body_of_a_codex_429_is_not_changed(exchange):
    kind = "application/octet-stream"
    for stream, body in product(STREAMS, BODIES):
        result = exchange((429, {"Content-Type": kind}, body), stream=stream)
        assert (result.tried, result.body) == ((429, 1, []), body), (stream, body)
        assert result.headers["content-type"] == kind


def test_the_codex_path_of_the_reverse_proxy_is_codex(exchange):
    for stream in STREAMS:
        result = exchange(
            (429, {"Retry-After": "60"}, b"busy"), stream=stream, target="/v1/responses"
        )
        assert (result.tried, result.body) == ((429, 1, []), b"busy")


@pytest.mark.parametrize(
    "target",
    [
        "https://api.anthropic.com/v1/messages",
        OPENAI,
        "https://generativelanguage.googleapis.com/v1/models/fixture:generateContent",
        "https://chatgpt.com/backend-api/codex/models",
        "https://example.test/backend-api/codex/responses",
    ],
)
def test_the_proxy_still_repeats_a_429_of_another_target(exchange, target):
    for stream in STREAMS:
        replies = (429, {"Retry-After": "60"}, b"busy"), (200, {}, DONE)
        result = exchange(*replies, stream=stream, target=target)
        assert (result.tried, result.body) == ((200, 2, [60]), DONE)


def test_the_proxy_still_repeats_other_errors_of_codex(exchange):
    errors = [(503, {}, b"unavailable"), httpx.ConnectError("fixture transport failure")]
    for stream, error in product(STREAMS, errors):
        result = exchange(error, (200, {}, DONE), stream=stream)
        assert (result.tried, result.body) == ((200, 2, [0.2]), DONE), error
    for stream in STREAMS:
        result = exchange(httpx.ConnectError("fixture transport failure"), stream=stream)
        assert result.tried == (502, 3, [0.2, 0.4])
        assert json.loads(result.body)["error"]["recovery_status"] == "terminally_failed"


def test_the_proxy_never_repeats_a_request_with_an_unknown_outcome(exchange):
    for stream, status in product(STREAMS, (502, 504)):
        result = exchange((status, {}, b"unavailable"), (200, {}, DONE), stream=stream)
        assert result.tried == (status, 1, [])
    for stream, kind in product(STREAMS, (httpx.RemoteProtocolError, httpx.ReadTimeout)):
        result = exchange(kind("fixture transport failure"), (200, {}, DONE), stream=stream)
        assert result.tried == (502, 1, [])
        assert json.loads(result.body)["error"]["recovery_status"] == "terminally_failed"


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
@pytest.mark.parametrize("stream", STREAMS)
def test_codex_and_the_api_have_separate_rate_limits(exchange, stream):
    """Only the synchronous server has this circuit. It counts requests with an API key."""
    codex, api = {"stream": stream}, {"stream": stream, "target": OPENAI}
    for _ in range(6):
        result = exchange((429, {}, b"busy"), **codex, keep_circuits=True)
        assert (result.status, result.body) == (429, b"busy")
    failures = circuit_breaker.get_circuit_breaker_registry().all_statuses()["openai"]
    assert failures["total_failures"] == 0
    for _ in range(5):
        assert exchange((429, {}, b"busy"), **api, keep_circuits=True).status == 429
    blocked = exchange((200, {}, b"{}"), **api, keep_circuits=True)
    assert (blocked.tried, blocked.headers["retry-after"]) == ((503, 0, []), "30")
    assert exchange((200, {}, b"{}"), **codex, keep_circuits=True).tried == (200, 1, [])


@pytest.mark.parametrize("target, status", [(CODEX, 429), (CODEX, 200), (OPENAI, 400)])
def test_the_headers_of_the_provider_keep_their_bytes(exchange, target, status):
    sent = [
        ("x-codex-promo-message", "You\u2019re out".encode().decode("latin-1")),
        ("x-city", "Z\xfcrich"),
        ("cache-control", "private"),
        ("set-cookie", "a=1; Expires=Fri, 05 Dec 2026 10:00:00 GMT"),
        ("set-cookie", "b=2"),
        ("connection", "x-city"),
    ]
    for stream in STREAMS:
        result = exchange((status, sent, b"{}"), stream=stream, target=target)
        assert result.tried == (status, 1, [])
        names = {name for name, _ in sent}
        if exchange.backend == "async" and stream:
            names.remove("cache-control")  # It has one fixed value here.
        expected = [line for line in sent[:-1] if line[0] in names]
        assert [line for line in result.header_lines if line[0] in names] == expected


@pytest.mark.parametrize("bad", [b"a\r\nset-cookie: b=2", b"a\nb", b"a\rb", b"a\0b"])
def test_a_header_value_cannot_add_a_header(bad):
    """HTTP/2 can carry such a value."""
    provider = httpx.Headers(
        [(b"X-One", b"1"), (b"x-bad", bad), (b"content-encoding", bad), (b"x-two", b"2")]
    )
    for decoded in (True, False):
        assert client_headers(provider, decoded=decoded) == [("x-one", "1"), ("x-two", "2")]


def test_a_coding_with_other_characters_is_kept():
    provider = httpx.Headers([(b"content-encoding", b"gzip, \xe2\x80\x99")])
    assert client_headers(provider) == [("content-encoding", "\xe2\x80\x99")]


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
@pytest.mark.parametrize("stream", STREAMS)
def test_the_ledger_says_that_the_answer_is_unchanged(exchange, stream):
    for status, body in ((429, b"busy"), (400, b"busy"), (400, b"{}")):
        exchange((status, {}, body), stream=stream)
        assert exchange.wait(), "the row comes after the answer"
    assert monitor._stop_db_write_queue(timeout=3)
    with closing(sqlite3.connect(exchange.ledger)) as conn:
        rows = conn.execute(
            "SELECT status_code, event_transform_applied FROM requests ORDER BY id"
        ).fetchall()
    assert rows == [(429, 0), (400, 1), (400, 0)]


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
@pytest.mark.parametrize("stream", STREAMS)
def test_a_count_in_an_error_is_not_usage(exchange, stream):
    """Else it would fill the limits of Spend Guard with tokens that nobody used."""
    numbers = {"input_tokens": 1_000, "output_tokens": 5_000, "cache_read_input_tokens": 70_000}
    huge = {**numbers, "output_tokens": 10**400}
    for usage in (numbers, huge):
        body = json.dumps({"type": "error", "error": {}, "usage": usage}).encode()
        sent = {"content-type": "application/json"}
        assert exchange((400, sent, body), stream=stream, target=ANTHROPIC).body == body
        assert exchange.wait(), "the row comes after the answer"
    assert monitor._stop_db_write_queue(timeout=3)
    with closing(sqlite3.connect(exchange.ledger)) as conn:
        rows = conn.execute(
            "SELECT status_code, output_tokens, cache_read_tokens, provider_usage_source,"
            " estimated_cost FROM requests"
        ).fetchall()
    assert rows == [(400, 0, 0, "unavailable", 0.0)] * 2


ENCODINGS = [  # Content-Encoding, Content-Type, body, and whether it comes in chunks.
    (None, None, b"", False),
    (None, "", b"\xff\x00", True),
    ("", None, b"busy", False),
    ("identity", "text/plain; charset=iso-8859-1", b"busy", True),
    ("GZip", None, b"busy", True),
    ("gzip", "application/json", BUSY, False),
    ("gzip", None, b"", False),
    ("gzip, deflate", None, b"busy", False),
    ("deflate", "application/problem+json", b"null", True),
    ("br", None, b"busy", False),
    ("zstd", None, b"busy", True),
    ("unsupported, gzip", None, b"\xff\x00", True),
    ("first-unknown, second-unknown", "application/octet-stream", b"\xff\x00", False),
]


def encode(body, encoding):
    """The body on the wire, and the codings that the proxy cannot remove."""
    unknown = []
    for coding in filter(None, (part.strip() for part in (encoding or "").split(","))):
        if coding.lower() == "gzip":
            body = gzip.compress(body)
        elif coding == "deflate":
            body = zlib.compress(body)
        elif coding == "zstd":
            body = zstandard.ZstdCompressor().compress(body)
        elif coding != "identity":
            unknown.append(coding)
    return body, ", ".join(unknown) or None


@pytest.mark.parametrize(
    "exchange, target, status",
    [
        ("sync", CODEX, 429),
        ("sync", OPENAI, 200),
        ("async", CODEX, 429),
        ("async", OPENAI, 429),
        ("async", OPENAI, 400),
        ("async", OPENAI, 200),
    ],
    indirect=["exchange"],
)
def test_the_client_can_read_each_answer(exchange, target, status, monkeypatch):
    # HTTPX has this decoder only with an optional package.
    monkeypatch.delitem(SUPPORTED_DECODERS, "br", raising=False)
    repeated = status == 429 and target == OPENAI
    for stream, (encoding, kind, body, chunked) in product(STREAMS, ENCODINGS):
        case = (stream, encoding, kind, body)
        wire, unknown = encode(body, encoding)
        sent = {"Retry-After": "60", "Keep-Alive": "timeout=5", "Connection": "close"}
        for name, value in (("Content-Type", kind), ("Content-Encoding", encoding)):
            if value is not None:
                sent[name] = value
        if chunked:
            sent["Transfer-Encoding"] = "chunked"
        result = exchange((status, sent, wire), stream=stream, target=target)
        assert result.tried == ((429, 3, [60, 60]) if repeated else (status, 1, [])), case
        if status == 200 and stream:
            kind = kind if kind is not None else "text/event-stream"
            if exchange.backend == "sync":  # It sends the stream as it is.
                body, unknown = wire, encoding
        headers = result.headers
        assert result.body == body, case
        assert headers.get("content-encoding") == unknown, case
        assert (headers.get("content-type") or "").partition("; charset=utf-8")[0] == (kind or "")
        assert ("content-type" in headers) == (kind is not None), case
        # The end of the connection is the end of the other answers.
        framed = (status != 200 and stream) if exchange.backend == "sync" else not stream
        assert headers.get("content-length") == (str(len(body)) if framed else None), case
        assert not headers.keys() & {"connection", "keep-alive", "transfer-encoding"}, case


ANTHROPIC = "https://api.anthropic.com/v1/messages"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/m:streamGenerateContent"
ERRORS = [  # Fields that clients read, and an older form of the proxy did not have.
    (ANTHROPIC, 529, {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}),
    (OPENAI, 400, {"error": {"code": "context_length_exceeded", "param": "input"}}),
    (OPENAI, 429, {"error": {"code": "insufficient_quota", "message": "x"}}),
    (GOOGLE, 400, [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "details": [{}]}}]),
    (OPENAI, 500, {}),
]


@pytest.mark.parametrize("target, status, error", ERRORS)
def test_the_client_gets_the_error_of_the_provider(exchange, target, status, error):
    body = json.dumps(error, indent=1).encode()
    sent = {
        "content-type": "application/json; charset=utf-8",
        "retry-after": "7",
        "anthropic-ratelimit-requests-remaining": "0",
        "x-ratelimit-reset-tokens": "6ms",
        "request-id": "req_1",
    }
    for stream in STREAMS:
        result = exchange((status, sent, body), stream=stream, target=target)
        assert (result.status, result.body) == (status, body)
        assert sent.items() <= result.headers.items()


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
def test_an_error_that_is_not_json_gets_the_form_of_the_proxy(exchange):
    bodies = [b"<html>busy</html>", b"", b"null", b'"busy"', b"{", b"[" * 200_000]
    for stream, status, body in product(STREAMS, (400, 429, 500), bodies):
        sent = {
            "Content-Encoding": "unsupported",
            "Content-Type": "text/html",
            "retry-after": "7",
            "cf-ray": "1",
            "etag": "e",
            "digest": "d",
            "content-md5": "m",
            "content-language": "de",
        }
        result = exchange((status, sent, body), stream=stream, target=OPENAI)
        assert result.tried[:2] == (status, 3 if status == 429 else 1)
        old = {"content-encoding", "etag", "digest", "content-md5", "content-language"}
        assert not old & result.headers.keys()
        assert (result.headers["retry-after"], result.headers["cf-ray"]) == ("7", "1")
        types = [value for name, value in result.header_lines if name == "content-type"]
        assert types == ["application/json"]
        assert isinstance(json.loads(result.body)["error"], dict)
        assert not stream or result.headers["content-length"] == str(len(result.body))


@pytest.mark.parametrize("status", [204, 304])
def test_an_answer_without_a_body_has_no_length(exchange, status):
    result = exchange((status, {}, b""), stream=False, target=OPENAI)
    assert (result.tried, result.body) == ((status, 1, []), b"")
    assert "content-length" not in result.headers


@pytest.mark.parametrize(
    "target",
    [
        None,
        "",
        [],
        {},
        object(),
        0,
        -1,
        0.5,
        True,
        float("nan"),
        float("inf"),
        10**400,
        "0",
        "\ud800",
        "https://[bad",
        "ftp://chatgpt.com/backend-api/codex/responses",
        "https://chatgpt.com.example.test/backend-api/codex/responses",
        "https://chatgpt.com@example.test/backend-api/codex/responses",
        "https://example.test/?path=https://chatgpt.com/backend-api/codex/responses",
        "https://chatgpt.com/backend-api/codex/models",
    ],
)
def test_only_resolved_codex_http_response_targets_opt_in(target):
    policy = UpstreamRetryPolicy.from_env(target_url=target)
    decision = policy.retry_for_response(429, {"Retry-After": "60"}, 0, stream_started=False)
    assert decision.should_retry and decision.delay_seconds == 60


@pytest.mark.parametrize(
    "target",
    [
        "https://chatgpt.com/backend-api/codex/responses",
        "http://chatgpt.com/backend-api/codex/responses",
        "https://CHATGPT.COM/backend-api/codex/responses?include=usage",
    ],
)
def test_resolved_codex_target_returns_only_rate_limits_directly(target):
    policy = UpstreamRetryPolicy.from_env(target_url=target)
    for status in (200, 400, 401, 403, 404, 500, 502, 503, 504):
        decision = policy.retry_for_response(status, {}, 0, stream_started=False)
        assert decision.should_retry == (status == 503)
    assert not policy.retry_for_response(
        429, {"Retry-After": "60"}, 0, stream_started=False
    ).should_retry


def test_missing_target_keeps_legacy_policy_interface():
    policy = UpstreamRetryPolicy.from_env()
    assert policy.retry_for_response(
        429, {"Retry-After": "60"}, 0, stream_started=False
    ).should_retry


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        object(),
        0,
        -1,
        0.5,
        True,
        float("nan"),
        float("inf"),
        10**400,
        "unknown",
        "\ud800",
    ],
)
def test_codex_does_not_parse_retry_after_values(value):
    policy = UpstreamRetryPolicy.from_env(target_url=CODEX)
    decision = policy.retry_for_response(429, {"Retry-After": value}, 0, stream_started=False)
    assert not decision.should_retry


@pytest.mark.parametrize("mode", ["deterministic", "invalid", "stream_started", "one_attempt"])
def test_existing_retry_suppression_still_applies(monkeypatch, mode):
    if mode == "one_attempt":
        monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    body = b"invalid" if mode == "invalid" else b"{}"
    headers = {"Content-Type": "application/json"}
    if mode == "deterministic":
        headers["X-Tokenpak-Deterministic"] = "true"
    policy = UpstreamRetryPolicy.from_env(body=body, headers=headers)
    assert not policy.retry_for_response(
        503, {}, 0, stream_started=mode == "stream_started"
    ).should_retry
    assert not policy.retry_for_exception(
        httpx.ConnectError("fixture"), 0, stream_started=mode == "stream_started"
    ).should_retry
