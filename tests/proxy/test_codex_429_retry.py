"""Loopback-only probes for Codex HTTP rate-limit retry amplification."""

from __future__ import annotations

import asyncio
import gzip
import inspect
import json
import socket
import threading
import time
import zlib
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, server, server_async
from tokenpak.proxy.upstream_retry import UpstreamRetryPolicy


def _policy_for_target(target):
    # Permit the identical behavioral probes on the pre-fix API, which has
    # no endpoint context. No patched policy is substituted on the base.
    kwargs = (
        {"target_url": target}
        if "target_url" in inspect.signature(UpstreamRetryPolicy.from_env).parameters
        else {}
    )
    return UpstreamRetryPolicy.from_env(**kwargs)


@pytest.fixture(params=["sync", "async"])
def exchange(tmp_path, monkeypatch, request):
    """Real temporary proxy, upstream and ledger; only retry sleeps are virtual."""
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_MODE", "strict")
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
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
    state = SimpleNamespace(replies=[], attempts=[], requests=[])

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            state.requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            status, headers, body = state.replies[
                min(len(state.attempts) - 1, len(state.replies) - 1)
            ]
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            chunked = headers.get("Transfer-Encoding") == "chunked"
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
        state.attempts.append({"url": url, "waited": sum(waits)})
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
        async with httpx.AsyncClient(trust_env=False) as client:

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
            return response.status_code, dict(response.headers), body

    def run(replies, *, stream=True, target="https://chatgpt.com/backend-api/codex/responses"):
        state.replies = replies
        state.requests.clear()
        state.attempts.clear()
        waits.clear()
        payload = {"model": "fixture-model", "stream": stream, "input": "hello"}
        connection = HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        started = time.monotonic()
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
                received_headers = {key.lower(): value for key, value in response.getheaders()}
            result = {
                "status": status,
                "body": body,
                "headers": received_headers,
                "retry_after": received_headers.get("retry-after"),
                "attempts": len(state.attempts),
                "waits": list(waits),
                "attempt_waited": [item["waited"] for item in state.attempts],
                "elapsed": round(time.monotonic() - started, 3),
                "backend": request.param,
                "provider_circuits": circuit_breaker.get_circuit_breaker_registry().all_statuses(),
                "rate_circuits": circuit_breaker.get_rate_limit_registry().all_statuses(),
            }
            print(result)
            return result
        finally:
            connection.close()

    try:
        yield run
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=2)
        circuit_breaker._reset_registry_for_testing()
        circuit_breaker._reset_rl_registry_for_testing()


@pytest.mark.parametrize("stream", [True, False])
def test_codex_429_is_returned_without_proxy_retry(exchange, stream):
    body = b'{"error":{"message":"At capacity","code":"model_capacity","type":"capacity"}}'
    result = exchange(
        [(429, {"Retry-After": "60", "Content-Type": "application/json"}, body)], stream=stream
    )
    assert result["status"] == 429
    assert result["attempts"] == 1
    assert result["waits"] == []
    assert result["retry_after"] == "60"
    assert result["body"] == body


@pytest.mark.parametrize("stream", [True, False])
def test_success_needs_one_attempt(exchange, stream):
    body = b'data: {"type":"response.completed"}\n\n' if stream else b'{"id":"fixture-response"}'
    result = exchange([(200, {}, body)], stream=stream)
    assert result["status"] == 200
    assert result["attempts"] == 1
    assert result["waits"] == []
    assert result["body"] == body


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "retry_after",
    [
        None,
        "",
        "0",
        "0.5",
        "120",
        "-1",
        "NaN",
        "Infinity",
        "nonsense",
        "Fri, 05 Dec 2026 10:00:00 GMT",
        "1" + "0" * 400,
    ],
)
def test_codex_429_retry_advice_is_opaque(exchange, stream, retry_after):
    headers = {
        "Content-Type": "application/json",
        "Retry-After-Ms": "1250",
        "X-Should-Retry": "false",
        "X-RateLimit-Remaining": "0",
    }
    if retry_after is not None:
        headers["rEtRy-AfTeR"] = retry_after
    body = b'{"error":{"code":"insufficient_quota","message":"Quota exhausted"}}'
    result = exchange([(429, headers, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["retry_after"] == retry_after
    assert result["body"] == body
    for key in ("content-type", "retry-after-ms", "x-should-retry", "x-ratelimit-remaining"):
        assert result["headers"][key] == {k.lower(): v for k, v in headers.items()}[key]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"busy",
        b"\xff\x00",
        b"{}",
        b"[]",
        b"null",
        b'{"error":null}',
        b'{"error":[]}',
        b'{"error":{"code":"new_kind","message":"\\ud800","count":NaN}}',
    ],
)
def test_codex_429_body_is_not_parsed_or_rewritten(exchange, stream, body):
    result = exchange([(429, {"Content-Type": "application/octet-stream"}, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["body"] == body
    assert result["headers"]["content-type"] == "application/octet-stream"


@pytest.mark.parametrize("stream", [True, False])
def test_reverse_proxy_codex_route_uses_resolved_target(exchange, stream):
    result = exchange(
        [(429, {"Retry-After": "60"}, b"busy")], stream=stream, target="/v1/responses"
    )
    assert (result["status"], result["attempts"], result["waits"], result["body"]) == (
        429,
        1,
        [],
        b"busy",
    )


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "target",
    [
        "https://api.anthropic.com/v1/messages",
        "https://api.openai.com/v1/responses",
        "https://generativelanguage.googleapis.com/v1/models/fixture:generateContent",
        "https://chatgpt.com/backend-api/codex/models",
        "https://example.test/backend-api/codex/responses",
    ],
)
def test_other_provider_429_can_still_recover(exchange, stream, target):
    # API keys would select the API route; these absolute targets already
    # select it, independently of the fixture's bearer spelling.
    body = b'{"id":"fixture-response"}'
    result = exchange(
        [(429, {"Retry-After": "60"}, b"busy"), (200, {}, body)], stream=stream, target=target
    )
    assert (result["status"], result["attempts"], result["waits"]) == (200, 2, [60])
    assert result["body"] == body


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("status", [502, 503, 504])
def test_codex_gateway_errors_can_still_recover(exchange, stream, status):
    body = b'{"id":"fixture-response"}'
    result = exchange([(status, {}, b"unavailable"), (200, {}, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (200, 2, [0.2])
    assert result["body"] == body


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "error", [httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadTimeout]
)
def test_codex_transport_errors_can_still_recover(exchange, stream, error):
    body = b'{"id":"fixture-response"}'
    result = exchange([error("fixture transport failure"), (200, {}, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (200, 2, [0.2])
    assert result["body"] == body


@pytest.mark.parametrize("stream", [True, False])
def test_exhausted_codex_transport_error_is_terminal(exchange, stream):
    result = exchange([httpx.ReadError("fixture transport failure")], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (502, 3, [0.2, 0.4])
    assert json.loads(result["body"])["error"]["recovery_status"] == "terminally_failed"


@pytest.mark.parametrize("stream", [True, False])
def test_sync_rate_circuit_still_counts_final_requests_and_isolates_anthropic(exchange, stream):
    for _ in range(5):
        result = exchange([(429, {}, b"busy")], stream=stream)
        assert result["status"] == 429
    # The async server does not use the sync rate-limit registry.
    if result["backend"] == "async":
        assert result["rate_circuits"] == {}
        return
    assert result["rate_circuits"]["openai"]["recent_429s_in_window"] == 5
    assert result["provider_circuits"]["openai"]["total_failures"] == 0
    blocked = exchange([(200, {}, b"{}")], stream=stream)
    assert (blocked["status"], blocked["attempts"], blocked["retry_after"]) == (503, 0, "30")
    other = exchange(
        [(200, {}, b"{}")], stream=stream, target="https://api.anthropic.com/v1/messages"
    )
    assert (other["status"], other["attempts"]) == (200, 1)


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
    policy = _policy_for_target(target)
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
    policy = _policy_for_target(target)
    for status in (200, 400, 401, 403, 404, 500, 502, 503, 504):
        decision = policy.retry_for_response(status, {}, 0, stream_started=False)
        assert decision.should_retry == (status in {502, 503, 504})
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
    policy = _policy_for_target("https://chatgpt.com/backend-api/codex/responses")
    decision = policy.retry_for_response(429, {"Retry-After": value}, 0, stream_started=False)
    assert not decision.should_retry


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
def test_sync_codex_429_decodes_entity_and_rebuilds_framing(exchange, stream):
    body = b'{"error":{"code":"rate_limit_exceeded"}}'
    result = exchange(
        [
            (
                429,
                {
                    "Content-Encoding": "gzip",
                    "Content-Type": "application/json",
                    "Retry-After": "0",
                    "Keep-Alive": "timeout=5",
                },
                gzip.compress(body),
            )
        ],
        stream=stream,
    )
    assert result["body"] == body
    assert "content-encoding" not in result["headers"]
    assert "keep-alive" not in result["headers"]
    if stream:
        assert result["headers"]["content-length"] == str(len(body))


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("representation", ["gzip", "deflate", "unsupported", "untyped"])
def test_review_429_representation(exchange, stream, representation):
    body = b'{"error":{"code":"rate_limit_exceeded"}}'
    headers = {"Retry-After": "60", "Keep-Alive": "timeout=5"}
    wire_body = body
    if representation != "untyped":
        headers["Content-Type"] = "application/json"
        headers["Content-Encoding"] = representation
    if representation == "gzip":
        wire_body = gzip.compress(body)
    elif representation == "deflate":
        wire_body = zlib.compress(body)
    result = exchange([(429, headers, wire_body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["body"] == body
    assert result["headers"].get("content-type") == headers.get("Content-Type")
    assert result["headers"].get("content-encoding") == (
        "unsupported" if representation == "unsupported" else None
    )
    assert "keep-alive" not in result["headers"]
    assert "transfer-encoding" not in result["headers"]
    if "content-length" in result["headers"]:
        assert result["headers"]["content-length"] == str(len(body))


ENCODING_CASES = [
    (None, None, b"", False),
    (None, "", b"\xff\x00", True),
    ("", None, b"busy", False),
    ("identity", "text/plain; charset=iso-8859-1", b"busy", True),
    ("GZip", None, b"busy", True),
    ("gzip, deflate", None, b"busy", False),
    ("unsupported, gzip", None, b"\xff\x00", True),
    ("first-unknown, second-unknown", "application/octet-stream", b"\xff\x00", False),
    ("deflate", "application/problem+json", b"null", True),
    ("gzip", None, b"", False),
]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "encoding,content_type,body,chunked",
    ENCODING_CASES,
)
def test_codex_429_encoding_chains_and_framing(
    exchange, stream, encoding, content_type, body, chunked
):
    headers = {"Retry-After": "60", "Connection": "close", "Keep-Alive": "timeout=5"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    if encoding is not None:
        headers["Content-Encoding"] = encoding
    if chunked:
        headers["Transfer-Encoding"] = "chunked"
    wire_body = body
    remaining = []
    for coding in (encoding or "").split(","):
        coding = coding.strip()
        if coding.lower() == "gzip":
            wire_body = gzip.compress(wire_body)
        elif coding == "deflate":
            wire_body = zlib.compress(wire_body)
        elif coding and coding != "identity":
            remaining.append(coding)
    result = exchange([(429, headers, wire_body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["body"] == body
    assert result["headers"].get("content-type") == content_type
    assert result["headers"].get("content-encoding") == (", ".join(remaining) or None)
    assert "transfer-encoding" not in result["headers"]
    assert "keep-alive" not in result["headers"]
    assert "connection" not in result["headers"]
    if "content-length" in result["headers"]:
        assert result["headers"]["content-length"] == str(len(body))
    elif not stream or result["backend"] == "sync":
        pytest.fail("Buffered Codex 429 responses must frame the emitted body length")


@pytest.mark.parametrize("stream", [True, False])
def test_codex_429_unavailable_decoder_preserves_encoding(exchange, stream, monkeypatch):
    from httpx._decoders import SUPPORTED_DECODERS

    # Optional codecs depend on the HTTPX install. Simulate an unavailable
    # decoder without making the test depend on an optional codec package.
    monkeypatch.delitem(SUPPORTED_DECODERS, "gzip")
    body = gzip.compress(b"busy")
    result = exchange([(429, {"Content-Encoding": "gzip"}, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["body"] == body
    assert result["headers"].get("content-encoding") == "gzip"
    assert "content-type" not in result["headers"]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("encoding", ["br", "zstd"])
def test_codex_429_optional_decoders(exchange, stream, encoding):
    from httpx._decoders import SUPPORTED_DECODERS

    if encoding not in SUPPORTED_DECODERS:
        pytest.skip(f"HTTPX has no {encoding} decoder in this environment")
    body = b'{"error":{"code":"rate_limit_exceeded"}}'
    if encoding == "br":
        try:
            import brotli
        except ImportError:
            import brotlicffi as brotli
        wire_body = brotli.compress(body)
    else:
        import zstandard

        wire_body = zstandard.ZstdCompressor().compress(body)
    result = exchange([(429, {"Content-Encoding": encoding}, wire_body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"]) == (429, 1, [])
    assert result["body"] == body
    assert "content-encoding" not in result["headers"]
    assert "content-type" not in result["headers"]


@pytest.mark.parametrize("stream", [True, False])
def test_success_keeps_default_content_type(exchange, stream):
    result = exchange([(200, {}, b"{}")], stream=stream)
    expected = None
    if stream:
        expected = (
            "text/event-stream; charset=utf-8"
            if result["backend"] == "async"
            else "text/event-stream"
        )
    assert result["headers"].get("content-type") == expected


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


@pytest.mark.parametrize("exchange", ["async"], indirect=True)
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("representation", ["gzip", "untyped"])
def test_review_non_codex_429_representation(exchange, stream, representation):
    body = b'{"error":{"code":"rate_limit_exceeded"}}'
    headers = {"Retry-After": "60"}
    if representation == "gzip":
        headers.update({"Content-Encoding": "gzip", "Content-Type": "application/json"})
    result = exchange(
        [(429, headers, gzip.compress(body) if representation == "gzip" else body)],
        stream=stream,
        target="https://api.openai.com/v1/responses",
    )
    assert (result["status"], result["attempts"], result["waits"], result["body"]) == (
        429,
        3,
        [60, 60],
        body,
    )
    assert result["headers"].get("content-type") == headers.get("Content-Type")
    assert "content-encoding" not in result["headers"]


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
@pytest.mark.parametrize("stream", [True, False])
def test_review_success_unsupported_encoding(exchange, stream):
    body = b"opaque bytes"
    result = exchange([(200, {"Content-Encoding": "unsupported"}, body)], stream=stream)
    assert (result["status"], result["attempts"], result["waits"], result["body"]) == (
        200,
        1,
        [],
        body,
    )
    assert result["headers"].get("content-encoding") == "unsupported"


@pytest.mark.parametrize("exchange,status", [("async", 429), ("sync", 200)], indirect=["exchange"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("encoding,content_type,body,chunked", ENCODING_CASES)
def test_non_codex_encoding_chains_and_framing(
    exchange, status, stream, encoding, content_type, body, chunked
):
    headers = {"Retry-After": "60"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    if encoding is not None:
        headers["Content-Encoding"] = encoding
    if chunked:
        headers["Transfer-Encoding"] = "chunked"
    wire_body = body
    remaining = []
    for coding in (encoding or "").split(","):
        coding = coding.strip()
        if coding.lower() == "gzip":
            wire_body = gzip.compress(wire_body)
        elif coding == "deflate":
            wire_body = zlib.compress(wire_body)
        elif coding and coding != "identity":
            remaining.append(coding)
    result = exchange(
        [(status, headers, wire_body)],
        stream=stream,
        target="https://api.openai.com/v1/responses",
    )
    raw_stream = status == 200 and stream
    assert (result["status"], result["attempts"], result["waits"]) == (
        (429, 3, [60, 60]) if status == 429 else (200, 1, [])
    )
    assert result["body"] == (wire_body if raw_stream else body)
    expected_type = "text/event-stream" if raw_stream and content_type is None else content_type
    assert result["headers"].get("content-type") == expected_type
    assert result["headers"].get("content-encoding") == (
        encoding if raw_stream else (", ".join(remaining) or None)
    )
    if "content-length" in result["headers"]:
        assert result["headers"]["content-length"] == str(len(result["body"]))


@pytest.mark.parametrize("exchange,status", [("async", 429), ("sync", 200)], indirect=["exchange"])
@pytest.mark.parametrize("stream", [True, False])
def test_non_codex_unavailable_decoder_preserves_encoding(exchange, status, stream, monkeypatch):
    from httpx._decoders import SUPPORTED_DECODERS

    monkeypatch.delitem(SUPPORTED_DECODERS, "gzip")
    body = gzip.compress(b"busy")
    result = exchange(
        [(status, {"Content-Encoding": "gzip"}, body)],
        stream=stream,
        target="https://api.openai.com/v1/responses",
    )
    assert (result["status"], result["attempts"], result["waits"]) == (
        (429, 3, [0.2, 0.4]) if status == 429 else (200, 1, [])
    )
    assert result["body"] == body
    assert result["headers"].get("content-encoding") == "gzip"


@pytest.mark.parametrize("exchange", ["sync"], indirect=True)
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("status", [400, 429, 500])
def test_non_codex_errors_keep_normalized_envelope(exchange, stream, status):
    result = exchange(
        [(status, {"Content-Encoding": "unsupported", "Content-Type": "text/plain"}, b"busy")],
        stream=stream,
        target="https://api.openai.com/v1/responses",
    )
    assert result["status"] == status
    assert result["attempts"] == (3 if status == 429 else 1)
    assert "content-encoding" not in result["headers"]
    assert result["headers"]["content-type"] == "application/json"
    assert isinstance(json.loads(result["body"])["error"], dict)
