# SPDX-License-Identifier: Apache-2.0
"""Isolated loopback HTTP regression suite for TRU-05:
Provider Resource Paths, Request IDs, Streaming/Cancellation/Error Fidelity,
and Native vs Local-Estimate Token Counting.

Uses three local loopback fake upstream servers (OpenAI, Anthropic, Google)
wired via TOKENPAK_UPSTREAM_* overrides — zero external network traffic,
zero live credentials, and full TCP/HTTP wire fidelity.
"""

from __future__ import annotations

import gzip
import http.client
import json
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import quote

import pytest

from tokenpak.proxy import circuit_breaker, monitor
from tokenpak.proxy.provider_paths import (
    TOKEN_COUNT_SOURCE_HEADER,
    TOKEN_COUNTER_HEADER,
    has_unsafe_short_path,
    is_azure_api_key_target,
    is_dlp_scanned_target,
    is_model_inference_target,
    is_models_catalog_path,
    is_token_count_target,
    match_short_resource_path,
    resolve_count_tokens_mode,
    resource_stream_mode,
)
from tokenpak.proxy.router import ProviderRouter
from tokenpak.proxy.server import ProxyServer, _new_session

pytestmark = [pytest.mark.needs_proxy, pytest.mark.timeout(120)]

PROXY_ID_HEADER = "X-TokenPak-Request-ID"

# Synthetic, clearly non-live test keys matching vendor prefix shapes only.
ANTHROPIC_KEY = "sk-ant-api03-example-not-real-0000"
OPENAI_KEY = "sk-proj-example-not-real-000000"
GOOGLE_KEY = "AIzaSyExampleNotRealGoogleKey12345"
CODEX_OAUTH_BEARER = "oauth-session-token-not-real-0000"

ANTHROPIC_HEADERS = {
    "x-api-key": ANTHROPIC_KEY,
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "files-api-2025-04-14",
}
OPENAI_HEADERS = {
    "Authorization": f"Bearer {OPENAI_KEY}",
}
GOOGLE_HEADERS = {
    "x-goog-api-key": GOOGLE_KEY,
}


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class FakeVendorBehavior:
    """Mutable per-test upstream response specification."""

    status: int = 200
    body: bytes = b'{"ok":true}'
    content_type: str = "application/json"
    extra_headers: list[tuple[str, str]] = field(default_factory=list)
    chunks: list[bytes] | None = None
    declared_content_length: int | None = None
    chunked_transfer: bool = False
    chunk_delay: float = 0.0
    drop_after_first_chunk: bool = False
    gzip_body: bool = False
    cancel_event: threading.Event | None = None
    client_disconnected: threading.Event = field(default_factory=threading.Event)
    first_chunk_sent: threading.Event = field(default_factory=threading.Event)


class FakeUpstreamServer:
    """Local loopback HTTP upstream representing one provider destination."""

    def __init__(self, vendor: str) -> None:
        self.vendor = vendor
        self.recorded: list[RecordedRequest] = []
        self.behavior = FakeVendorBehavior()
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", 0))
                raw_body = self.rfile.read(length) if length > 0 else b""
                hdr_map = {k.lower(): v for k, v in self.headers.items()}
                with owner._lock:
                    owner.recorded.append(
                        RecordedRequest(
                            method=method,
                            path=self.path,
                            headers=hdr_map,
                            body=raw_body,
                        )
                    )
                    b = owner.behavior

                if b.chunks is not None:
                    self.send_response(b.status)
                    if b.content_type:
                        self.send_header("Content-Type", b.content_type)
                    if b.gzip_body:
                        self.send_header("Content-Encoding", "gzip")
                    if b.chunked_transfer:
                        self.send_header("Transfer-Encoding", "chunked")
                    elif b.declared_content_length is not None:
                        self.send_header("Content-Length", str(b.declared_content_length))
                    for hk, hv in b.extra_headers:
                        self.send_header(hk, hv)
                    # Force EOF / close after response for clean raw streaming/drop tests.
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    for idx, chunk in enumerate(b.chunks):
                        if idx > 0 and b.drop_after_first_chunk:
                            # Abruptly drop socket mid-stream without sending remaining chunks
                            # (and without sending final 0\r\n\r\n when chunked).
                            try:
                                self.connection.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            return
                        if idx > 0 and b.cancel_event is not None:
                            b.cancel_event.wait(timeout=3.0)
                        if idx > 0 and b.chunk_delay > 0:
                            time.sleep(b.chunk_delay)
                        try:
                            if b.chunked_transfer:
                                frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
                                self.wfile.write(frame)
                            else:
                                self.wfile.write(chunk)
                            self.wfile.flush()
                        except OSError:
                            b.client_disconnected.set()
                            return
                        if idx == 0:
                            b.first_chunk_sent.set()
                    if b.chunked_transfer:
                        try:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        except OSError:
                            b.client_disconnected.set()
                    return

                payload = gzip.compress(b.body) if b.gzip_body else b.body
                self.send_response(b.status)
                if b.content_type:
                    self.send_header("Content-Type", b.content_type)
                if b.gzip_body:
                    self.send_header("Content-Encoding", "gzip")
                for hk, hv in b.extra_headers:
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                if method != "HEAD" and b.status not in (204, 304):
                    self.wfile.write(payload)
                    self.wfile.flush()

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_PUT(self) -> None:
                self._handle("PUT")

            def do_PATCH(self) -> None:
                self._handle("PATCH")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def reset(self, behavior: FakeVendorBehavior | None = None) -> None:
        with self._lock:
            self.recorded.clear()
            self.behavior = behavior or FakeVendorBehavior()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


@dataclass
class LoopbackEnv:
    proxy: ProxyServer
    port: int
    openai: FakeUpstreamServer
    codex: FakeUpstreamServer
    anthropic: FakeUpstreamServer
    google: FakeUpstreamServer

    def reset_all(self) -> None:
        self.openai.reset()
        self.codex.reset()
        self.anthropic.reset()
        self.google.reset()
        with self.proxy._session_lock:
            self.proxy.session.clear()
            self.proxy.session.update(_new_session())

    def total_upstream_requests(self) -> int:
        return (
            len(self.openai.recorded)
            + len(self.codex.recorded)
            + len(self.anthropic.recorded)
            + len(self.google.recorded)
        )

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            raw_body: bytes | None
            req_headers = dict(headers or {})
            if isinstance(body, dict):
                raw_body = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            else:
                raw_body = body
            conn.request(method, target, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            resp_headers = resp.headers
            status = resp.status
            data = resp.read()
            return status, resp_headers, data
        finally:
            conn.close()


@pytest.fixture(scope="module")
def _module_loopback_env(tmp_path_factory):
    """Module-scoped loopback ProxyServer + 3 fake provider servers (zero external I/O)."""
    from tokenpak.core import config as core_config

    tmp_path = tmp_path_factory.mktemp("tru05_loopback")
    openai_up = FakeUpstreamServer("openai")
    codex_up = FakeUpstreamServer("openai-codex")
    anthropic_up = FakeUpstreamServer("anthropic")
    google_up = FakeUpstreamServer("google")

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"spend_guard": {"enabled": False}}), encoding="utf-8")

    mp = pytest.MonkeyPatch()
    mp.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    mp.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    mp.setenv("TOKENPAK_CONFIG", str(cfg))
    mp.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    mp.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    mp.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0.01")
    mp.setenv("TOKENPAK_UPSTREAM_OPENAI", openai_up.base_url)
    mp.setenv("TOKENPAK_UPSTREAM_OPENAI_CODEX", codex_up.base_url)
    mp.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", anthropic_up.base_url)
    mp.setenv("TOKENPAK_UPSTREAM_GOOGLE", google_up.base_url)
    mp.delenv("TOKENPAK_NATIVE_COUNT_TOKENS", raising=False)
    mp.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=3)

    settings = core_config.get_config()
    auth = dict(settings.get("auth") or {})
    auth.update(oauth_auto_refresh=False, auto_clear_cooldowns=False)
    with mp.context() as local:
        local.setattr(core_config, "get_config", lambda: {**settings, "auth": auth})
        proxy = ProxyServer(host="127.0.0.1", port=0)
    proxy.start(blocking=False)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.05)

    env = LoopbackEnv(
        proxy=proxy,
        port=proxy.port,
        openai=openai_up,
        codex=codex_up,
        anthropic=anthropic_up,
        google=google_up,
    )
    try:
        yield env
    finally:
        proxy.stop()
        openai_up.stop()
        codex_up.stop()
        anthropic_up.stop()
        google_up.stop()
        monitor._stop_db_write_queue(timeout=3)
        with monitor._DB_LOCK:
            if monitor._DB_CONNECTION is not None:
                monitor._DB_CONNECTION.close()
            monitor._DB_CONNECTION = None
            monitor._DB_CONNECTION_PATH = None
        mp.undo()


@pytest.fixture()
def loopback_env(_module_loopback_env: LoopbackEnv, monkeypatch) -> LoopbackEnv:
    """Clean per-test view of the module loopback servers and proxy."""
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.delenv("TOKENPAK_NATIVE_COUNT_TOKENS", raising=False)
    _module_loopback_env.reset_all()
    return _module_loopback_env


# ---------------------------------------------------------------------------
# 1. Pure unit tests for allowlist, path safety, count-mode & router rules
# ---------------------------------------------------------------------------


class TestProviderPathPolicyUnit:
    @pytest.mark.parametrize(
        ("path", "expected_template", "expected_methods"),
        [
            ("/v1/files", "/v1/files", {"GET", "POST"}),
            ("/v1/files?purpose=batch&limit=10", "/v1/files", {"GET", "POST"}),
            ("/v1/files/file-abc_123", "/v1/files/{id}", {"GET", "DELETE"}),
            ("/v1/files/file-abc_123/content", "/v1/files/{id}/content", {"GET"}),
            ("/v1/batches", "/v1/batches", {"GET", "POST"}),
            ("/v1/batches/batch_123", "/v1/batches/{id}", {"GET"}),
            ("/v1/batches/batch_123/cancel", "/v1/batches/{id}/cancel", {"POST"}),
            ("/v1/messages/batches", "/v1/messages/batches", {"GET", "POST"}),
            ("/v1/messages/batches/msgbatch_01", "/v1/messages/batches/{id}", {"GET", "DELETE"}),
            (
                "/v1/messages/batches/msgbatch_01/results",
                "/v1/messages/batches/{id}/results",
                {"GET"},
            ),
            (
                "/v1/messages/batches/msgbatch_01/cancel",
                "/v1/messages/batches/{id}/cancel",
                {"POST"},
            ),
            ("/v1/responses/resp_01", "/v1/responses/{id}", {"GET", "DELETE"}),
            (
                "/v1/responses/resp_01/input_items?limit=20",
                "/v1/responses/{id}/input_items",
                {"GET"},
            ),
            ("/v1/responses/resp_01/cancel", "/v1/responses/{id}/cancel", {"POST"}),
            ("/v1/responses/input_tokens", "/v1/responses/input_tokens", {"POST"}),
            ("/v1/responses/compact", "/v1/responses/compact", {"POST"}),
        ],
    )
    def test_allowlisted_short_paths_match_expected_methods(
        self, path: str, expected_template: str, expected_methods: set[str]
    ) -> None:
        spec = match_short_resource_path(path)
        assert spec is not None
        assert spec.template == expected_template
        assert set(spec.allowed_methods) == expected_methods

    @pytest.mark.parametrize(
        "unsafe_path",
        [
            "/v1/files/../admin",
            "/v1/files/%2e%2e/admin",
            "/v1/files/%252e%252e/admin",
            "/v1/files/file_1%2fcontent",
            "/v1/files/file_1%5cfoo",
            "/v1/files/file_1#fragment",
            "/v1/files//file_1",
            "/v1/files/.",
            "/v1/files/..",
            "/v1/files/file_1%00x",
            "/v1/files/a..b",
            "/v1/files/bad$id",
            "/v1/files/bad@id",
            "/v1/files/bad%20id",
        ],
    )
    def test_unsafe_paths_are_rejected(self, unsafe_path: str) -> None:
        assert match_short_resource_path(unsafe_path) is None
        if any(
            tok in unsafe_path
            for tok in ("..", "/.", "%2e", "%252e", "%2f", "%5c", "#", "//", "%00")
        ):
            assert has_unsafe_short_path(unsafe_path) is True

    def test_router_routes_batches_to_openai_and_anthropic_beta_to_anthropic(self) -> None:
        router = ProviderRouter()
        assert router.route("/v1/batches", OPENAI_HEADERS).provider == "openai"
        assert router.route("/v1/batches/batch_1", {}).provider == "openai"
        assert (
            router.route("/v1/files/f1", {"anthropic-beta": "files-api-2025-04-14"}).provider
            == "anthropic"
        )
        with pytest.raises(ValueError, match="Credential vendor mismatch"):
            router.route("/v1/batches/batch_1", ANTHROPIC_HEADERS)

    def test_token_count_target_and_stream_mode_helpers(self) -> None:
        assert is_token_count_target("/v1/messages/count_tokens?beta=true") is True
        assert is_token_count_target("https://api.openai.com/v1/responses/input_tokens") is True
        assert is_token_count_target("/v1beta/models/gemini-2.5-flash:countTokens") is True
        assert is_token_count_target("/v1/messages") is False
        assert is_token_count_target("/v1/responses/resp_1") is False

        assert resource_stream_mode("GET", "https://api.openai.com/v1/files/f1/content") == (
            True,
            False,
        )
        assert resource_stream_mode(
            "GET", "https://api.anthropic.com/v1/messages/batches/mb_1/results"
        ) == (True, False)
        assert resource_stream_mode(
            "GET", "https://api.openai.com/v1/responses/resp_1?stream=true"
        ) == (True, True)
        assert resource_stream_mode("GET", "https://api.openai.com/v1/responses/resp_1") == (
            False,
            False,
        )
        assert resource_stream_mode("DELETE", "https://api.openai.com/v1/responses/resp_1") == (
            False,
            False,
        )

    def test_count_mode_resolution_precedence_and_fail_closed(self, monkeypatch) -> None:
        monkeypatch.delenv("TOKENPAK_NATIVE_COUNT_TOKENS", raising=False)
        assert resolve_count_tokens_mode({}) == "local"
        monkeypatch.setenv("TOKENPAK_NATIVE_COUNT_TOKENS", "auto")
        assert resolve_count_tokens_mode({}) == "auto"
        assert resolve_count_tokens_mode({"X-TokenPak-Count-Mode": "native"}) == "native"
        assert resolve_count_tokens_mode({"x-tokenpak-count-mode": "local"}) == "local"
        with pytest.raises(ValueError, match="Unsupported count_tokens mode"):
            resolve_count_tokens_mode({"X-TokenPak-Count-Mode": "invalid-mode"})


# ---------------------------------------------------------------------------
# 2. Supported OpenAI & Anthropic & Google short resource paths (loopback)
# ---------------------------------------------------------------------------


class TestShortResourcePathsLoopback:
    @pytest.mark.parametrize(
        ("method", "path", "body", "resp_payload"),
        [
            (
                "GET",
                "/v1/files?purpose=batch&limit=10",
                None,
                b'{"object":"list","data":[{"id":"file-1"}]}',
            ),
            (
                "GET",
                "/v1/files/file-123?include=status",
                None,
                b'{"id":"file-123","object":"file","bytes":42}',
            ),
            (
                "DELETE",
                "/v1/files/file-123?force=true",
                None,
                b'{"id":"file-123","object":"file","deleted":true}',
            ),
            (
                "GET",
                "/v1/batches?after=batch_0&limit=5",
                None,
                b'{"object":"list","data":[{"id":"batch_1"}]}',
            ),
            (
                "GET",
                "/v1/batches/batch_1?verbose=1",
                None,
                b'{"id":"batch_1","status":"completed"}',
            ),
            (
                "POST",
                "/v1/batches",
                {
                    "input_file_id": "file-123",
                    "endpoint": "/v1/responses",
                    "completion_window": "24h",
                },
                b'{"id":"batch_new","status":"validating"}',
            ),
            (
                "POST",
                "/v1/batches/batch_1/cancel",
                b"",
                b'{"id":"batch_1","status":"cancelling"}',
            ),
            (
                "GET",
                "/v1/responses/resp_123?include[]=message.input_image.image_url",
                None,
                b'{"id":"resp_123","status":"completed","usage":{"input_tokens":5000,"output_tokens":900}}',
            ),
            (
                "GET",
                "/v1/responses/resp_123/input_items?limit=25&order=asc",
                None,
                b'{"object":"list","data":[{"id":"item_1"}]}',
            ),
            (
                "DELETE",
                "/v1/responses/resp_123",
                None,
                b'{"id":"resp_123","object":"response","deleted":true}',
            ),
        ],
    )
    def test_openai_short_resource_paths_forward_cleanly(
        self, loopback_env: LoopbackEnv, method: str, path: str, body: Any, resp_payload: bytes
    ) -> None:
        client_rid = f"cli-{uuid.uuid4().hex[:8]}"
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=resp_payload,
            extra_headers=[
                ("X-Request-ID", "oai-req-001"),
                ("X-TokenPak-Request-ID", "spoofed-upstream-hop"),
            ],
        )

        status, headers, raw = loopback_env.request(
            method,
            path,
            body=body,
            headers={**OPENAI_HEADERS, "X-Request-ID": client_rid},
        )
        assert status == 200
        assert raw == resp_payload
        assert headers.get_all("X-Request-ID") == ["oai-req-001"]
        assert headers.get_all(PROXY_ID_HEADER) == [client_rid]
        assert len(loopback_env.openai.recorded) == 1
        assert loopback_env.anthropic.recorded == []
        assert loopback_env.google.recorded == []
        sent = loopback_env.openai.recorded[0]
        assert sent.method == method
        assert sent.path == path
        assert sent.headers["authorization"] == OPENAI_HEADERS["Authorization"]

        # GET/DELETE resource reads must NEVER bill historical usage to session stats.
        if method in ("GET", "DELETE"):
            assert loopback_env.proxy.session["requests"] == 0
            assert loopback_env.proxy.session["input_tokens"] == 0
            assert loopback_env.proxy.session["cost"] == 0.0

    @pytest.mark.parametrize(
        ("method", "path", "body", "resp_payload"),
        [
            (
                "GET",
                "/v1/files?limit=20&after_id=file_0",
                None,
                b'{"data":[{"id":"file_anth_1"}],"has_more":false}',
            ),
            (
                "GET",
                "/v1/files/file_anth_1",
                None,
                b'{"id":"file_anth_1","type":"file","size_bytes":128}',
            ),
            (
                "DELETE",
                "/v1/files/file_anth_1",
                None,
                b'{"id":"file_anth_1","type":"file_deleted"}',
            ),
            (
                "GET",
                "/v1/messages/batches?before_id=msgbatch_0&limit=10",
                None,
                b'{"data":[{"id":"msgbatch_1"}],"has_more":false}',
            ),
            (
                "GET",
                "/v1/messages/batches/msgbatch_1",
                None,
                b'{"id":"msgbatch_1","processing_status":"ended"}',
            ),
            (
                "DELETE",
                "/v1/messages/batches/msgbatch_1",
                None,
                b'{"id":"msgbatch_1","type":"message_batch_deleted"}',
            ),
            (
                "POST",
                "/v1/messages/batches/msgbatch_1/cancel",
                b"",
                b'{"id":"msgbatch_1","processing_status":"canceling"}',
            ),
        ],
    )
    def test_anthropic_short_resource_paths_forward_cleanly(
        self, loopback_env: LoopbackEnv, method: str, path: str, body: Any, resp_payload: bytes
    ) -> None:
        client_rid = f"cli-{uuid.uuid4().hex[:8]}"
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=resp_payload,
            extra_headers=[
                ("Request-ID", "req_anth_001"),
                ("Request-ID", "req_anth_dup"),
                ("X-TokenPak-Request-ID", "spoofed-hop"),
            ],
        )

        status, headers, raw = loopback_env.request(
            method,
            path,
            body=body,
            headers={**ANTHROPIC_HEADERS, "X-Request-ID": client_rid},
        )
        assert status == 200
        assert raw == resp_payload
        assert headers.get_all("Request-ID") == ["req_anth_001"]
        # Provider omitted X-Request-ID -> falls back to proxy ID once.
        assert headers.get_all("X-Request-ID") == [client_rid]
        assert headers.get_all(PROXY_ID_HEADER) == [client_rid]
        assert len(loopback_env.anthropic.recorded) == 1
        assert loopback_env.openai.recorded == []
        assert loopback_env.google.recorded == []
        sent = loopback_env.anthropic.recorded[0]
        assert sent.method == method
        assert sent.path == path
        assert sent.headers["x-api-key"] == ANTHROPIC_KEY
        assert sent.headers["anthropic-version"] == "2023-06-01"
        assert sent.headers["anthropic-beta"] == "files-api-2025-04-14"

    def test_google_short_file_paths_route_to_google_and_move_query_key(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # 1. /v1beta/files/abc?key=... on gateway moves key to header and keeps ?alt=json.
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"name":"files/abc","state":"ACTIVE"}',
            extra_headers=[("X-Request-ID", "goog-req-1")],
        )
        status, headers, raw = loopback_env.request(
            "GET", f"/v1beta/files/abc?key={GOOGLE_KEY}&alt=json"
        )
        assert status == 200
        assert json.loads(raw)["name"] == "files/abc"
        assert headers.get_all("X-Request-ID") == ["goog-req-1"]
        assert len(loopback_env.google.recorded) == 1
        sent = loopback_env.google.recorded[0]
        assert sent.path == "/v1beta/files/abc?alt=json"
        assert sent.headers["x-goog-api-key"] == GOOGLE_KEY
        assert GOOGLE_KEY not in sent.path

        # 2. /v1/files/abc with x-goog-api-key routes to Google for GET and DELETE.
        for method in ("GET", "DELETE"):
            loopback_env.reset_all()
            loopback_env.google.behavior = FakeVendorBehavior(
                status=200,
                body=b'{"name":"files/abc"}',
                extra_headers=[("X-Request-ID", f"goog-{method}")],
            )
            status, headers, _ = loopback_env.request(
                method, "/v1/files/abc?alt=json", headers=GOOGLE_HEADERS
            )
            assert status == 200
            assert headers.get_all("X-Request-ID") == [f"goog-{method}"]
            assert len(loopback_env.google.recorded) == 1
            assert loopback_env.google.recorded[0].method == method
            assert loopback_env.google.recorded[0].path == "/v1/files/abc?alt=json"
            assert loopback_env.openai.recorded == []
            assert loopback_env.anthropic.recorded == []

    def test_file_upload_post_preserves_multipart_bytes_for_openai_and_anthropic(
        self, loopback_env: LoopbackEnv
    ) -> None:
        multipart = (
            b'--B\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n'
            b'--B\r\nContent-Disposition: form-data; name="file"; filename="in.jsonl"\r\n'
            b'Content-Type: application/jsonl\r\n\r\n{"custom_id":"1"}\n\r\n--B--\r\n'
        )
        for vendor_up, hdrs in (
            (loopback_env.openai, OPENAI_HEADERS),
            (loopback_env.anthropic, ANTHROPIC_HEADERS),
        ):
            loopback_env.reset_all()
            vendor_up.behavior = FakeVendorBehavior(
                status=200,
                body=b'{"id":"file-up-1"}',
                extra_headers=[("X-Request-ID", f"{vendor_up.vendor}-up-1")],
            )
            status, headers, raw = loopback_env.request(
                "POST",
                "/v1/files",
                body=multipart,
                headers={**hdrs, "Content-Type": "multipart/form-data; boundary=B"},
            )
            assert status == 200
            assert json.loads(raw) == {"id": "file-up-1"}
            assert headers.get_all("X-Request-ID") == [f"{vendor_up.vendor}-up-1"]
            assert len(vendor_up.recorded) == 1
            assert vendor_up.recorded[0].body == multipart


# ---------------------------------------------------------------------------
# 3. Binary downloads, JSONL streaming, SSE streaming, gzip & cancellation
# ---------------------------------------------------------------------------


class TestStreamingBinaryCompressionAndCancellation:
    def test_file_content_download_preserves_exact_binary_bytes_and_headers(
        self, loopback_env: LoopbackEnv
    ) -> None:
        binary_chunks = [
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
            bytes(range(256)),
            b"\x00\xffEND_MARKER",
        ]
        expected = b"".join(binary_chunks)
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/octet-stream",
            chunks=binary_chunks,
            extra_headers=[
                ("Content-Disposition", 'attachment; filename="report.png"'),
                ("X-Request-ID", "oai-bin-1"),
                ("X-Request-ID", "oai-bin-dup"),
            ],
        )

        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/files/file-bin-1/content?download=1",
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert raw == expected
        assert headers.get("Content-Type") == "application/octet-stream"
        assert headers.get("Content-Disposition") == 'attachment; filename="report.png"'
        assert headers.get_all("X-Request-ID") == ["oai-bin-1"]
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1
        assert loopback_env.openai.recorded[0].path == "/v1/files/file-bin-1/content?download=1"

    def test_anthropic_batch_results_streams_jsonl_chunks_faithfully(
        self, loopback_env: LoopbackEnv
    ) -> None:
        jsonl_chunks = [
            b'{"custom_id":"req-1","result":{"type":"succeeded"}}\n',
            b'{"custom_id":"req-2","result":{"type":"succeeded"}}\n',
        ]
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=jsonl_chunks,
            extra_headers=[("Request-ID", "req_batch_res_1"), ("X-Request-ID", "anth-res-1")],
        )
        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/messages/batches/msgbatch_42/results?format=jsonl",
            headers=ANTHROPIC_HEADERS,
        )
        assert status == 200
        assert raw == b"".join(jsonl_chunks)
        assert headers.get("Content-Type") == "application/x-jsonl"
        assert headers.get_all("X-Request-ID") == ["anth-res-1"]
        assert headers.get_all("Request-ID") == ["req_batch_res_1"]
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1
        assert (
            loopback_env.anthropic.recorded[0].path
            == "/v1/messages/batches/msgbatch_42/results?format=jsonl"
        )
        assert loopback_env.proxy.session["requests"] == 0
        assert loopback_env.proxy.session["input_tokens"] == 0
        assert loopback_env.proxy.session["cost"] == 0.0

    def test_response_get_stream_true_streams_sse_with_distinct_ids(
        self, loopback_env: LoopbackEnv
    ) -> None:
        sse_chunks = [
            b'event: response.created\ndata: {"type":"response.created","id":"resp_9"}\n\n',
            b'event: response.completed\ndata: {"type":"response.completed","id":"resp_9","usage":{"input_tokens":500,"output_tokens":90}}\n\n',
        ]
        client_rid = "client-sse-get-1"
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            content_type="text/event-stream",
            chunks=sse_chunks,
            extra_headers=[("X-Request-ID", "oai-sse-9")],
        )
        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/responses/resp_9?stream=true&starting_after=0",
            headers={**OPENAI_HEADERS, "X-Request-ID": client_rid},
        )
        assert status == 200
        assert raw == b"".join(sse_chunks)
        assert headers.get("Content-Type") == "text/event-stream"
        assert headers.get_all("X-Request-ID") == ["oai-sse-9"]
        assert headers.get_all(PROXY_ID_HEADER) == [client_rid]
        assert (
            loopback_env.openai.recorded[0].path
            == "/v1/responses/resp_9?stream=true&starting_after=0"
        )
        assert loopback_env.proxy.session["requests"] == 0
        assert loopback_env.proxy.session["input_tokens"] == 0
        assert loopback_env.proxy.session["cost"] == 0.0

    def test_compressed_buffered_and_compressed_stream_preserve_ids(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # 1. Buffered gzip response (decoded for client, content-encoding removed)
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"batch_gz","status":"in_progress"}',
            gzip_body=True,
            extra_headers=[("X-Request-ID", "   "), ("X-Request-ID", "oai-gz-buf")],
        )
        status, headers, raw = loopback_env.request(
            "GET", "/v1/batches/batch_gz", headers=OPENAI_HEADERS
        )
        assert status == 200
        assert json.loads(raw) == {"id": "batch_gz", "status": "in_progress"}
        assert headers.get("Content-Encoding") is None
        assert headers.get_all("X-Request-ID") == ["oai-gz-buf"]
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1

        # 2. Streaming gzip download (Content-Encoding stays paired with raw compressed bytes)
        raw_plain = b'{"line":1}\n{"line":2}\n' * 10
        gz_bytes = gzip.compress(raw_plain)
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            gzip_body=True,
            chunks=[gz_bytes[:20], gz_bytes[20:]],
            extra_headers=[("X-Request-ID", "anth-gz-stream")],
        )
        status, headers, raw = loopback_env.request(
            "GET", "/v1/messages/batches/mb_gz/results", headers=ANTHROPIC_HEADERS
        )
        assert status == 200
        assert headers.get("Content-Encoding") == "gzip"
        assert gzip.decompress(raw) == raw_plain
        assert headers.get_all("X-Request-ID") == ["anth-gz-stream"]
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1

    @pytest.mark.parametrize(
        ("path", "content_type", "first_chunk"),
        [
            (
                "/v1/responses/resp_cancel?stream=true",
                "text/event-stream",
                b'event: response.created\ndata: {"id":"resp_cancel"}\n\n',
            ),
            (
                "/v1/files/file_cancel/content",
                "application/octet-stream",
                b"\x89PNG_CHUNK_1" * 16,
            ),
        ],
        ids=["sse-response-cancel", "binary-download-cancel"],
    )
    def test_midstream_client_cancellation_stops_upstream_cleanly(
        self, loopback_env: LoopbackEnv, path: str, content_type: str, first_chunk: bytes
    ) -> None:
        gate = threading.Event()
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            content_type=content_type,
            chunks=[first_chunk] + [b"X" * 32768 for _ in range(80)],
            cancel_event=gate,
            chunk_delay=0.01,
            extra_headers=[("X-Request-ID", "oai-cancel-1")],
        )

        conn = http.client.HTTPConnection("127.0.0.1", loopback_env.port, timeout=10)
        resp: http.client.HTTPResponse | None = None
        try:
            conn.request("GET", path, headers={**OPENAI_HEADERS, "X-Request-ID": "cli-cancel-1"})
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get_all("X-Request-ID") == ["oai-cancel-1"]
            assert resp.headers.get_all(PROXY_ID_HEADER) == ["cli-cancel-1"]
            received = resp.read(len(first_chunk))
            assert received == first_chunk
        finally:
            if resp is not None:
                resp.close()
            conn.close()
            gate.set()

        assert loopback_env.openai.behavior.client_disconnected.wait(timeout=5.0), (
            "Upstream handler did not observe mid-stream client disconnect"
        )

        # Proxy must stay responsive after a cancelled stream.
        h_status, h_headers, _ = loopback_env.request("GET", "/health")
        assert h_status == 200
        assert h_headers.get(PROXY_ID_HEADER)

    def test_midstream_upstream_drop_does_not_corrupt_binary_download_or_duplicate_headers(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # 1. Binary download drop with declared Content-Length > sent bytes:
        # proxy preserves Content-Length framing so the client detects truncation
        # via IncompleteRead (never silent data loss!), with NO SSE `event: error`
        # and NO second HTTP head, and ZERO retries.
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/octet-stream",
            chunks=[b"\x01\x02\x03\x04", b"\x05\x06"],
            declared_content_length=1024,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "oai-drop-bin")],
        )
        conn = http.client.HTTPConnection("127.0.0.1", loopback_env.port, timeout=10)
        try:
            conn.request("GET", "/v1/files/file_drop/content", headers=OPENAI_HEADERS)
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get_all("Content-Length") == ["1024"]
            assert resp.headers.get_all("X-Request-ID") == ["oai-drop-bin"]
            assert len(resp.headers.get_all(PROXY_ID_HEADER) or []) == 1
            with pytest.raises(http.client.IncompleteRead) as exc_info:
                resp.read()
            assert exc_info.value.partial == b"\x01\x02\x03\x04"
            assert b"event: error" not in exc_info.value.partial
            assert b"HTTP/1." not in exc_info.value.partial
        finally:
            conn.close()
        assert len(loopback_env.openai.recorded) == 1

        # 2. Chunked batch-results JSONL drop (no Content-Length): proxy streams
        # HTTP/1.1 chunked and omits the terminating 0-length chunk on upstream
        # drop so the client raises IncompleteRead instead of seeing a clean EOF.
        loopback_env.reset_all()
        first_jsonl = b'{"custom_id":"req-1","result":{"type":"succeeded"}}\n'
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[first_jsonl, b'{"custom_id":"req-2"}\n'],
            chunked_transfer=True,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "anth-drop-jsonl")],
        )
        conn = http.client.HTTPConnection("127.0.0.1", loopback_env.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/v1/messages/batches/mb_drop/results",
                headers=ANTHROPIC_HEADERS,
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get("Transfer-Encoding") == "chunked"
            assert resp.headers.get_all("X-Request-ID") == ["anth-drop-jsonl"]
            assert len(resp.headers.get_all(PROXY_ID_HEADER) or []) == 1
            with pytest.raises(http.client.IncompleteRead) as exc_info:
                resp.read()
            assert exc_info.value.partial == first_jsonl
            assert b"event: error" not in exc_info.value.partial
            assert b"HTTP/1." not in exc_info.value.partial
        finally:
            conn.close()
        assert len(loopback_env.anthropic.recorded) == 1

        # 3. SSE response stream drop with declared Content-Length > sent bytes:
        # must emit synthetic `event: error` without emitting a second HTTP status line.
        loopback_env.reset_all()
        first_sse = b'event: response.created\ndata: {"id":"resp_drop"}\n\n'
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            content_type="text/event-stream",
            chunks=[first_sse, b"never"],
            declared_content_length=2048,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "oai-drop-sse")],
        )
        status, headers, raw = loopback_env.request(
            "GET", "/v1/responses/resp_drop?stream=true", headers=OPENAI_HEADERS
        )
        assert status == 200
        assert first_sse in raw
        assert b"event: error\n" in raw
        assert b"upstream_stream_terminal_failure" in raw
        assert b"HTTP/1." not in raw
        assert headers.get_all("X-Request-ID") == ["oai-drop-sse"]
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1
        assert len(loopback_env.openai.recorded) == 1


# ---------------------------------------------------------------------------
# 4. Native vs local-estimate token counting (Anthropic, OpenAI, Google)
# ---------------------------------------------------------------------------


class TestTokenCountingModesAndFidelity:
    def _sample_messages_body(self) -> dict[str, Any]:
        return {
            "model": "claude-sonnet-4-5",
            "system": "You are a concise assistant.",
            "messages": [{"role": "user", "content": "Count these exact tokens."}],
            "tools": [
                {
                    "name": "lookup",
                    "description": "Lookup record",
                    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                }
            ],
        }

    def test_anthropic_count_tokens_defaults_to_labelled_local_estimate(
        self, loopback_env: LoopbackEnv
    ) -> None:
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens?beta=true",
            body=self._sample_messages_body(),
            headers=ANTHROPIC_HEADERS,
        )
        assert status == 200
        data = json.loads(raw)
        assert set(data) == {"input_tokens"} and data["input_tokens"] > 0
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["local-estimate"]
        assert headers.get(TOKEN_COUNTER_HEADER)
        assert len(headers.get_all(PROXY_ID_HEADER) or []) == 1
        assert loopback_env.total_upstream_requests() == 0

    def test_anthropic_local_count_bad_bodies_omit_estimate_headers(
        self, loopback_env: LoopbackEnv
    ) -> None:
        for bad_body in (b"{not-json", b'{"model":"claude-sonnet-4-5"}'):
            loopback_env.reset_all()
            status, headers, raw = loopback_env.request(
                "POST",
                "/v1/messages/count_tokens",
                body=bad_body,
                headers={"Content-Type": "application/json"},
            )
            assert status == 400
            assert json.loads(raw)["error"]["type"] == "invalid_request_error"
            assert headers.get(TOKEN_COUNT_SOURCE_HEADER) is None
            assert headers.get(TOKEN_COUNTER_HEADER) is None
            assert headers.get(PROXY_ID_HEADER)
            assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize("via", ["env", "header"])
    def test_anthropic_count_tokens_native_forwards_unmutated_and_labels_provider(
        self, loopback_env: LoopbackEnv, monkeypatch, via: str
    ) -> None:
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"input_tokens":777}',
            extra_headers=[
                ("X-Request-ID", "anth-cnt-777"),
                ("Request-ID", "req_anth_cnt_777"),
                ("X-TokenPak-Token-Count-Source", "spoofed-local"),
                ("X-TokenPak-Token-Counter", "spoofed-counter"),
            ],
        )
        req_headers = dict(ANTHROPIC_HEADERS)
        req_headers["X-Request-ID"] = "cli-cnt-1"
        if via == "env":
            monkeypatch.setenv("TOKENPAK_NATIVE_COUNT_TOKENS", "native")
        else:
            req_headers["X-TokenPak-Count-Mode"] = "native"

        payload = self._sample_messages_body()
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens?beta=true",
            body=payload,
            headers=req_headers,
        )
        assert status == 200
        assert json.loads(raw) == {"input_tokens": 777}
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        assert headers.get_all("X-Request-ID") == ["anth-cnt-777"]
        assert headers.get_all("Request-ID") == ["req_anth_cnt_777"]
        assert headers.get_all(PROXY_ID_HEADER) == ["cli-cnt-1"]

        assert len(loopback_env.anthropic.recorded) == 1
        sent = loopback_env.anthropic.recorded[0]
        assert sent.path == "/v1/messages/count_tokens?beta=true"
        assert "x-tokenpak-count-mode" not in sent.headers
        # Body must NOT gain cache_control markers or other mutations!
        assert json.loads(sent.body) == payload
        assert b"cache_control" not in sent.body
        # Free token-count call must not be billed as a model request.
        assert loopback_env.proxy.session["requests"] == 0

    def test_anthropic_count_tokens_absolute_url_forwards_natively_and_labels_provider(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"input_tokens":321}',
            extra_headers=[("X-Request-ID", "anth-abs-321")],
        )
        payload = self._sample_messages_body()
        status, headers, raw = loopback_env.request(
            "POST",
            f"{loopback_env.anthropic.base_url}/v1/messages/count_tokens?beta=true",
            body=payload,
            headers=ANTHROPIC_HEADERS,
        )
        assert status == 200
        assert json.loads(raw) == {"input_tokens": 321}
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        assert headers.get_all("X-Request-ID") == ["anth-abs-321"]
        assert json.loads(loopback_env.anthropic.recorded[0].body) == payload
        assert b"cache_control" not in loopback_env.anthropic.recorded[0].body

    def test_anthropic_count_tokens_auto_forwards_with_key_and_falls_back_without_key(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_NATIVE_COUNT_TOKENS", "auto")

        # 1. With real Anthropic key -> forwards natively to upstream.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"input_tokens":512}',
            extra_headers=[("X-Request-ID", "anth-auto-512")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens",
            body=self._sample_messages_body(),
            headers=ANTHROPIC_HEADERS,
        )
        assert status == 200
        assert json.loads(raw) == {"input_tokens": 512}
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        assert len(loopback_env.anthropic.recorded) == 1

        # 2. Without credential (or placeholder) -> clearly labelled local estimate.
        for no_cred_headers in ({}, {"Authorization": "Bearer placeholder"}):
            loopback_env.reset_all()
            status, headers, raw = loopback_env.request(
                "POST",
                "/v1/messages/count_tokens",
                body=self._sample_messages_body(),
                headers=no_cred_headers,
            )
            assert status == 200
            assert json.loads(raw)["input_tokens"] > 0
            assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["local-estimate"]
            assert headers.get(TOKEN_COUNTER_HEADER)
            assert loopback_env.total_upstream_requests() == 0

    def test_native_count_upstream_error_never_silently_falls_back_to_estimate(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_NATIVE_COUNT_TOKENS", "auto")
        loopback_env.reset_all()
        err_json = (
            b'{"type":"error","error":{"type":"invalid_request_error","message":"bad model"}}'
        )
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=400,
            body=err_json,
            extra_headers=[("X-Request-ID", "anth-err-400")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens",
            body=self._sample_messages_body(),
            headers=ANTHROPIC_HEADERS,
        )
        assert status == 400
        assert raw == err_json
        assert headers.get_all("X-Request-ID") == ["anth-err-400"]
        assert headers.get(TOKEN_COUNT_SOURCE_HEADER) is None
        assert headers.get(TOKEN_COUNTER_HEADER) is None

    def test_invalid_count_mode_fails_closed_with_400(self, loopback_env: LoopbackEnv) -> None:
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens",
            body=self._sample_messages_body(),
            headers={**ANTHROPIC_HEADERS, "X-TokenPak-Count-Mode": "bogus"},
        )
        assert status == 400
        assert json.loads(raw)["error"]["type"] == "invalid_count_mode"
        assert headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    def test_openai_responses_input_tokens_preserves_query_errors_and_labels_provider(
        self, loopback_env: LoopbackEnv
    ) -> None:
        payload = {"model": "gpt-4o", "input": "Count input tokens."}
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"object":"response.input_tokens","input_tokens":19}',
            extra_headers=[("X-Request-ID", "oai-cnt-19")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/responses/input_tokens?trace=1",
            body=payload,
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert json.loads(raw)["input_tokens"] == 19
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        assert headers.get_all("X-Request-ID") == ["oai-cnt-19"]
        assert len(loopback_env.openai.recorded) == 1
        assert loopback_env.openai.recorded[0].path == "/v1/responses/input_tokens?trace=1"
        assert json.loads(loopback_env.openai.recorded[0].body) == payload
        assert loopback_env.proxy.session["requests"] == 0

        # Error from upstream omits count-source header and preserves error body + IDs.
        loopback_env.reset_all()
        err_body = b'{"error":{"message":"invalid model","type":"invalid_request_error"}}'
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=400,
            body=err_body,
            extra_headers=[("X-Request-ID", "oai-cnt-err")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/responses/input_tokens?trace=2",
            body=payload,
            headers=OPENAI_HEADERS,
        )
        assert status == 400
        assert raw == err_body
        assert headers.get(TOKEN_COUNT_SOURCE_HEADER) is None
        assert headers.get_all("X-Request-ID") == ["oai-cnt-err"]

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/models/gemini-2.5-flash:countTokens?extra=1",
            "/v1beta/models/gemini-2.5-flash:countTokens?extra=1",
        ],
    )
    def test_google_count_tokens_preserves_query_strips_key_and_labels_provider(
        self, loopback_env: LoopbackEnv, path: str
    ) -> None:
        payload = {"contents": [{"role": "user", "parts": [{"text": "hello gemini"}]}]}
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"totalTokens":11}',
            extra_headers=[("X-Request-ID", "goog-cnt-11")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            f"{path}&key={GOOGLE_KEY}",
            body=payload,
        )
        assert status == 200
        assert json.loads(raw) == {"totalTokens": 11}
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        assert headers.get_all("X-Request-ID") == ["goog-cnt-11"]
        assert len(loopback_env.google.recorded) == 1
        sent = loopback_env.google.recorded[0]
        assert sent.path == path
        assert sent.headers["x-goog-api-key"] == GOOGLE_KEY
        assert GOOGLE_KEY not in sent.path
        assert json.loads(sent.body) == payload

    @pytest.mark.parametrize(
        "path, answer",
        [
            (f"/{version}/projects/p/locations/us-central1/{resource}{colon}{op}", answer)
            for version in ("v1", "v1beta1")
            for resource, op, answer in (
                ("endpoints/123", "countTokens", b'{"totalTokens":11}'),
                ("publishers/google/models/gemini-2.5-flash", "countTokens", b'{"totalTokens":11}'),
                ("publishers/anthropic/models/count-tokens", "rawPredict", b'{"input_tokens":11}'),
            )
            for colon in (":", "%3A")
        ],
    )
    def test_vertex_token_counts_are_free_and_labelled_provider(
        self, loopback_env: LoopbackEnv, monkeypatch, path: str, answer: bytes
    ) -> None:
        # Vertex has an address for each region, so a client names the host.
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        url = loopback_env.google.base_url + path
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(status=200, body=answer)
        payload = {"contents": [{"role": "user", "parts": [{"text": "hello gemini"}]}]}
        status, headers, raw = loopback_env.request(
            "POST", url, body=payload, headers={"Authorization": "Bearer synthetic"}
        )
        assert (status, raw) == (200, answer)
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["provider"]
        assert headers.get(TOKEN_COUNTER_HEADER) is None
        (sent,) = loopback_env.google.recorded
        assert (sent.path, json.loads(sent.body)) == (path, payload)
        assert loopback_env.proxy.session["requests"] == 0

    @pytest.mark.parametrize("delimiter", ["%3F", "%23", "%3B", "%20"])
    @pytest.mark.parametrize(
        "count, model_request",
        [
            ("/v1beta/models/g:countTokens", "/g2:generateContent"),
            ("/v1/projects/p/locations/l/endpoints/123:countTokens", "/g2:streamGenerateContent"),
        ],
    )
    def test_a_path_that_can_be_a_model_request_is_no_free_count(
        self,
        loopback_env: LoopbackEnv,
        monkeypatch,
        count: str,
        model_request: str,
        delimiter: str,
    ) -> None:
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        path = count + delimiter + model_request
        assert is_token_count_target(path) is False
        assert is_model_inference_target("POST", path) is True
        assert is_token_count_target(count + delimiter + "route=blue") is True
        loopback_env.reset_all()
        answer = b'{"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}'
        loopback_env.google.behavior = FakeVendorBehavior(status=200, body=answer)
        status, headers, _ = loopback_env.request(
            "POST",
            loopback_env.google.base_url + path,
            body={"contents": [{"role": "user", "parts": [{"text": "hello gemini"}]}]},
            headers={"Authorization": "Bearer synthetic"},
        )
        assert status == 200
        assert headers.get(TOKEN_COUNT_SOURCE_HEADER) is None
        assert loopback_env.proxy.session["requests"] == 1


# ---------------------------------------------------------------------------
# 5. Vendor isolation, Codex OAuth refusal, upstream errors, & 404/405 policy
# ---------------------------------------------------------------------------


class TestPolicyIsolationAndErrorExplanations:
    @pytest.mark.parametrize(
        ("method", "path", "headers"),
        [
            ("GET", "/v1/batches", ANTHROPIC_HEADERS),
            ("GET", "/v1/batches/batch_1", ANTHROPIC_HEADERS),
            ("GET", "/v1/messages/batches", OPENAI_HEADERS),
            ("GET", "/v1/messages/batches/mb_1/results", OPENAI_HEADERS),
            ("DELETE", "/v1/messages/batches/mb_1", GOOGLE_HEADERS),
            ("GET", "/v1/responses/resp_1", ANTHROPIC_HEADERS),
            ("GET", "/v1/responses/resp_1/input_items", GOOGLE_HEADERS),
            ("DELETE", "/v1/responses/resp_1", ANTHROPIC_HEADERS),
            ("POST", "/v1/responses/input_tokens", ANTHROPIC_HEADERS),
            ("POST", "/v1/responses/input_tokens", GOOGLE_HEADERS),
            ("POST", "/v1/models/gemini-2.5-flash:countTokens", ANTHROPIC_HEADERS),
            ("POST", "/v1beta/models/gemini-2.5-flash:countTokens", OPENAI_HEADERS),
            ("GET", "/v1/files/f1", {"x-api-key": OPENAI_KEY}),
            ("DELETE", "/v1/files/f1", {"anthropic-version": "2023-06-01", **OPENAI_HEADERS}),
            (
                "POST",
                "/v1/messages/count_tokens",
                {**OPENAI_HEADERS, "X-TokenPak-Count-Mode": "auto"},
            ),
            (
                "POST",
                "/v1/messages/count_tokens",
                {**GOOGLE_HEADERS, "X-TokenPak-Count-Mode": "native"},
            ),
        ],
    )
    def test_cross_vendor_credentials_are_refused_without_touching_upstream(
        self, loopback_env: LoopbackEnv, method: str, path: str, headers: dict[str, str]
    ) -> None:
        loopback_env.reset_all()
        body = {"messages": [{"role": "user", "content": "hi"}]} if method == "POST" else None
        status, resp_headers, raw = loopback_env.request(method, path, body=body, headers=headers)
        assert status == 400
        err = json.loads(raw)["error"]
        assert err["type"] == "credential_vendor_mismatch"
        assert "mismatch" in err["message"].lower()
        # Credential text must never appear in error output.
        for secret in (ANTHROPIC_KEY, OPENAI_KEY, GOOGLE_KEY):
            assert secret.encode() not in raw
        assert resp_headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/responses/input_tokens"),
            ("GET", "/v1/responses/resp_123"),
            ("GET", "/v1/responses/resp_123/input_items"),
            ("DELETE", "/v1/responses/resp_123"),
            ("POST", "/v1/responses/resp_123/cancel"),
        ],
    )
    def test_codex_oauth_bearer_is_refused_on_platform_responses_subpaths(
        self, loopback_env: LoopbackEnv, method: str, path: str
    ) -> None:
        loopback_env.reset_all()
        body = {"model": "gpt-4o", "input": "hi"} if method == "POST" else None
        status, resp_headers, raw = loopback_env.request(
            method,
            path,
            body=body,
            headers={"Authorization": f"Bearer {CODEX_OAUTH_BEARER}"},
        )
        assert status == 404
        err = json.loads(raw)["error"]
        assert err["type"] == "unsupported_provider_path"
        assert "Codex OAuth" in err["message"]
        assert CODEX_OAUTH_BEARER.encode() not in raw
        assert resp_headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/v1/files"),
            ("POST", "/v1/files"),
            ("GET", "/v1/files/file-123"),
            ("GET", "/v1/files/file-123/content"),
            ("DELETE", "/v1/files/file-123"),
        ],
    )
    def test_ambiguous_headerless_shared_file_paths_return_actionable_400(
        self, loopback_env: LoopbackEnv, method: str, path: str
    ) -> None:
        loopback_env.reset_all()
        body = b"{}" if method == "POST" else None
        status, resp_headers, raw = loopback_env.request(method, path, body=body)
        assert status == 400
        err = json.loads(raw)["error"]
        assert err["type"] == "ambiguous_provider_path"
        assert "shared across OpenAI, Anthropic, and Google" in err["message"]
        assert resp_headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("method", "path", "headers", "expected_allow"),
        [
            ("PUT", "/v1/files/file-123", OPENAI_HEADERS, "DELETE, GET"),
            ("PATCH", "/v1/files/file-123", ANTHROPIC_HEADERS, "DELETE, GET"),
            ("POST", "/v1/files/file-123", OPENAI_HEADERS, "DELETE, GET"),
            ("DELETE", "/v1/files/file-123/content", OPENAI_HEADERS, "GET"),
            ("POST", "/v1/files/file-123/content", ANTHROPIC_HEADERS, "GET"),
            ("DELETE", "/v1/batches/batch_1", OPENAI_HEADERS, "GET"),
            ("PUT", "/v1/batches/batch_1", OPENAI_HEADERS, "GET"),
            ("GET", "/v1/batches/batch_1/cancel", OPENAI_HEADERS, "POST"),
            ("DELETE", "/v1/messages/batches/mb_1/results", ANTHROPIC_HEADERS, "GET"),
            ("POST", "/v1/messages/batches/mb_1/results", ANTHROPIC_HEADERS, "GET"),
            ("PUT", "/v1/responses/resp_1", OPENAI_HEADERS, "DELETE, GET"),
            ("POST", "/v1/responses/resp_1", OPENAI_HEADERS, "DELETE, GET"),
            ("DELETE", "/v1/responses/resp_1/input_items", OPENAI_HEADERS, "GET"),
            ("GET", "/v1/responses/input_tokens", OPENAI_HEADERS, "POST"),
            ("GET", "/v1/messages/count_tokens", ANTHROPIC_HEADERS, "POST"),
            ("GET", "/v1/messages", ANTHROPIC_HEADERS, "POST"),
            ("DELETE", "/v1/chat/completions", OPENAI_HEADERS, "POST"),
            ("OPTIONS", "/v1/files/file-123", OPENAI_HEADERS, "DELETE, GET"),
            ("HEAD", "/v1/files/file-123", OPENAI_HEADERS, "DELETE, GET"),
        ],
    )
    def test_unsupported_methods_on_known_paths_return_actionable_405_with_allow(
        self,
        loopback_env: LoopbackEnv,
        method: str,
        path: str,
        headers: dict[str, str],
        expected_allow: str,
    ) -> None:
        loopback_env.reset_all()
        status, resp_headers, raw = loopback_env.request(method, path, headers=headers)
        assert status == 405
        assert resp_headers.get("Allow") == expected_allow
        assert resp_headers.get(PROXY_ID_HEADER)
        if method == "HEAD":
            assert raw == b""
        else:
            err = json.loads(raw)["error"]
            assert err["type"] == "method_not_allowed"
            assert err["method"] == method
            assert expected_allow in err["message"]
        assert loopback_env.total_upstream_requests() == 0

    def test_head_and_options_enforce_target_policy_and_never_forward_absolute_urls(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        # Disallowed host gets 403 policy refusal first; HEAD writes zero body.
        for verb in ("HEAD", "OPTIONS"):
            status, headers, raw = loopback_env.request(
                verb, "https://not-allowed.example.invalid/v1/files"
            )
            assert status == 403
            assert headers.get(PROXY_ID_HEADER)
            if verb == "HEAD":
                assert raw == b""
            else:
                assert json.loads(raw)["error"]["type"] == "forward_target_not_allowed"

        # Allowed host gets 405 Method Not Allowed WITH an Allow header (even empty),
        # and HEAD writes zero body.
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        for verb in ("HEAD", "OPTIONS"):
            status, headers, raw = loopback_env.request(
                verb, f"{loopback_env.openai.base_url}/v1/files", headers=OPENAI_HEADERS
            )
            assert status == 405
            assert "Allow" in headers
            assert headers.get(PROXY_ID_HEADER)
            if verb == "HEAD":
                assert raw == b""
            else:
                assert json.loads(raw)["error"]["type"] == "method_not_allowed"
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("method", "path", "headers"),
        [
            ("GET", "/v1/unknown/resource", OPENAI_HEADERS),
            ("DELETE", "/v1/admin/keys", ANTHROPIC_HEADERS),
            ("GET", "/other/v1beta/files/a", GOOGLE_HEADERS),
            ("GET", "/v1/files/../admin", OPENAI_HEADERS),
            ("GET", "/v1/files/%2e%2e/admin", OPENAI_HEADERS),
            ("DELETE", "/v1/files/id%2f..%2fadmin", ANTHROPIC_HEADERS),
            ("GET", "/v1/files/file-1#frag", OPENAI_HEADERS),
            ("GET", "/v1/models/../admin", OPENAI_HEADERS),
            ("POST", "/unknown/endpoint", OPENAI_HEADERS),
        ],
    )
    def test_unsupported_and_traversal_paths_return_actionable_404(
        self, loopback_env: LoopbackEnv, method: str, path: str, headers: dict[str, str]
    ) -> None:
        loopback_env.reset_all()
        status, resp_headers, raw = loopback_env.request(method, path, headers=headers)
        assert status == 404
        err = json.loads(raw)["error"]
        assert err["type"] == "unsupported_path"
        assert err["method"] == method
        assert "hint" in err
        assert resp_headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    def test_unknown_http_method_is_refused_with_501_json_and_never_forwarded(
        self, loopback_env: LoopbackEnv
    ) -> None:
        loopback_env.reset_all()
        status, resp_headers, raw = loopback_env.request(
            "TRACE", "/v1/files/file-1", headers=OPENAI_HEADERS
        )
        assert status == 501
        assert json.loads(raw)["error"]["code"] == 501
        assert resp_headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    def test_upstream_4xx_and_non_json_5xx_errors_preserve_ids_on_resource_paths(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # 1. Upstream JSON 404 preserved verbatim
        loopback_env.reset_all()
        oai_404 = (
            b'{"error":{"message":"No such file: file-missing",'
            b'"type":"invalid_request_error","code":null}}'
        )
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=404,
            body=oai_404,
            extra_headers=[("X-Request-ID", "oai-404-id")],
        )
        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/files/file-missing",
            headers={**OPENAI_HEADERS, "X-Request-ID": "cli-404-id"},
        )
        assert status == 404
        assert raw == oai_404
        assert headers.get_all("X-Request-ID") == ["oai-404-id"]
        assert headers.get_all(PROXY_ID_HEADER) == ["cli-404-id"]

        # 2. Upstream HTML 500 normalized cleanly to JSON error envelope
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=500,
            content_type="text/html",
            body=b"<html><body>500 Internal Server Error</body></html>",
            extra_headers=[("X-Request-ID", "anth-500-id"), ("Request-ID", "req_anth_500")],
        )
        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/messages/batches/mb_broken",
            headers={**ANTHROPIC_HEADERS, "X-Request-ID": "cli-500-id"},
        )
        assert status == 500
        err = json.loads(raw)["error"]
        assert err["upstream_status"] == 500
        assert headers.get_all("X-Request-ID") == ["anth-500-id"]
        assert headers.get_all("Request-ID") == ["req_anth_500"]
        assert headers.get_all(PROXY_ID_HEADER) == ["cli-500-id"]


# ---------------------------------------------------------------------------
# 6. DR-2 regression coverage: /v1/responses/compact, DLP on native counts,
#    non-billing resource POSTs, Google 405s, and auto-mode creds error handling
# ---------------------------------------------------------------------------


class TestDR2ReviewRegressions:
    def test_post_responses_compact_forwards_for_openai_and_codex_oauth(
        self, loopback_env: LoopbackEnv
    ) -> None:
        payload = {"model": "gpt-5", "input": [{"role": "user", "content": "compact this"}]}

        # 1. OpenAI API key -> OpenAI Platform /v1/responses/compact
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"cmp_1","object":"response.compaction","output":[]}',
            extra_headers=[("X-Request-ID", "oai-cmp-1")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/responses/compact?beta=1",
            body=payload,
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert json.loads(raw)["id"] == "cmp_1"
        assert headers.get_all("X-Request-ID") == ["oai-cmp-1"]
        assert len(loopback_env.openai.recorded) == 1
        assert loopback_env.openai.recorded[0].path == "/v1/responses/compact?beta=1"
        assert loopback_env.codex.recorded == []

        # 2. Codex OAuth bearer -> ChatGPT Codex backend /codex/responses/compact
        loopback_env.reset_all()
        loopback_env.codex.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"cmp_codex","object":"response.compaction","output":[]}',
            extra_headers=[("X-Request-ID", "codex-cmp-1")],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/responses/compact",
            body=payload,
            headers={"Authorization": f"Bearer {CODEX_OAUTH_BEARER}"},
        )
        assert status == 200
        assert json.loads(raw)["id"] == "cmp_codex"
        assert headers.get_all("X-Request-ID") == ["codex-cmp-1"]
        assert len(loopback_env.codex.recorded) == 1
        assert loopback_env.codex.recorded[0].path == "/codex/responses/compact"
        assert loopback_env.openai.recorded == []

        # 3. GET /v1/responses/compact -> 405 Allow: POST
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "GET", "/v1/responses/compact", headers=OPENAI_HEADERS
        )
        assert status == 405
        assert headers.get("Allow") == "POST"
        assert json.loads(raw)["error"]["type"] == "method_not_allowed"
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("vendor", "path", "headers", "payload_fn"),
        [
            (
                "anthropic-native",
                "/v1/messages/count_tokens",
                {**ANTHROPIC_HEADERS, "X-TokenPak-Count-Mode": "native"},
                lambda s: {
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": s}],
                },
            ),
            (
                "anthropic-auto",
                "/v1/messages/count_tokens",
                {**ANTHROPIC_HEADERS, "X-TokenPak-Count-Mode": "auto"},
                lambda s: {
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": s}],
                },
            ),
            (
                "openai-input-tokens",
                "/v1/responses/input_tokens",
                OPENAI_HEADERS,
                lambda s: {"model": "gpt-4o", "input": s},
            ),
            (
                "google-count-tokens",
                "/v1beta/models/gemini-2.5-flash:countTokens",
                GOOGLE_HEADERS,
                lambda s: {"contents": [{"role": "user", "parts": [{"text": s}]}]},
            ),
        ],
    )
    def test_outbound_dlp_blocks_and_redacts_secrets_on_native_token_counts(
        self,
        loopback_env: LoopbackEnv,
        monkeypatch,
        vendor: str,
        path: str,
        headers: dict,
        payload_fn,
    ) -> None:
        from tokenpak.proxy import server as proxy_server

        secret = "AKIA" + "Q3EXAMPLE7KEYZ2W"
        redacted_mark = "[REDACTED:aws-access-key]"
        body = payload_fn(f"check secret {secret}")

        # 1. Block mode refuses before reaching upstream.
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        loopback_env.reset_all()
        status, _, raw = loopback_env.request("POST", path, body=body, headers=headers)
        assert status == 403, vendor
        err = json.loads(raw)["error"]
        assert err["type"] == "dlp_block"
        assert secret not in raw.decode("utf-8", errors="replace")
        assert loopback_env.total_upstream_requests() == 0

        # 2. Even bodies larger than _DLP_MAX_OTHER_BODY must be DLP-scanned on native count paths!
        monkeypatch.setattr(proxy_server, "_DLP_MAX_OTHER_BODY", 10)
        loopback_env.reset_all()
        status, _, raw = loopback_env.request("POST", path, body=body, headers=headers)
        assert status == 403, f"native count bypassed DLP above _DLP_MAX_OTHER_BODY for {vendor}"
        assert loopback_env.total_upstream_requests() == 0

        # 3. Redact mode scrubs the secret before forwarding upstream.
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
        loopback_env.reset_all()
        status, _, _ = loopback_env.request("POST", path, body=body, headers=headers)
        assert status == 200, vendor
        all_sent = (
            loopback_env.openai.recorded
            + loopback_env.anthropic.recorded
            + loopback_env.google.recorded
        )
        assert len(all_sent) == 1
        sent_text = all_sent[0].body.decode("utf-8")
        assert secret not in sent_text
        assert redacted_mark in sent_text

    @pytest.mark.parametrize(
        ("vendor", "path", "headers", "body"),
        [
            ("openai", "/v1/responses/resp_77/cancel", OPENAI_HEADERS, b""),
            ("anthropic", "/v1/messages/batches/mb_77/cancel", ANTHROPIC_HEADERS, b""),
            ("openai", "/v1/batches/batch_77/cancel", OPENAI_HEADERS, b""),
            ("openai", "/v1/files", OPENAI_HEADERS, b'{"purpose":"batch"}'),
        ],
    )
    def test_resource_management_posts_do_not_bill_session_or_trigger_guard_holds(
        self,
        loopback_env: LoopbackEnv,
        monkeypatch,
        vendor: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        # Echo historical usage in upstream response and verify zero billing increment.
        echo = (
            b'{"id":"obj_77","status":"cancelled",'
            b'"usage":{"input_tokens":8000,"output_tokens":2000}}'
        )
        loopback_env.reset_all()
        target_up = loopback_env.openai if vendor == "openai" else loopback_env.anthropic
        target_up.behavior = FakeVendorBehavior(
            status=200,
            body=echo,
            extra_headers=[("X-Request-ID", "res-post-77")],
        )
        status, resp_headers, raw = loopback_env.request(
            "POST", path, body=body, headers={**headers, "X-TokenPak-Session": "sess-res-post"}
        )
        assert status == 200
        assert raw == echo
        assert resp_headers.get_all("X-Request-ID") == ["res-post-77"]
        assert loopback_env.proxy.session["requests"] == 0
        assert loopback_env.proxy.session["input_tokens"] == 0
        assert loopback_env.proxy.session["output_tokens"] == 0
        assert loopback_env.proxy.session["cost"] == 0.0

    @pytest.mark.parametrize(
        ("method", "path", "expected_allow"),
        [
            ("GET", "/v1beta/models/gemini-2.5-flash:countTokens", "POST"),
            ("DELETE", "/v1/models/gemini-2.5-flash:generateContent", "POST"),
            ("PUT", "/v1/files/abc", "DELETE, GET"),
            ("PATCH", "/v1beta/files/abc", "DELETE, GET"),
            ("DELETE", "/v1beta/cachedContents", "GET, POST"),
            ("PUT", "/v1beta/cachedContents/c1", "DELETE, GET, PATCH"),
            ("GET", "/upload/v1/files", "POST, PUT"),
            ("POST", "/v1beta/models", "GET"),
            ("HEAD", "/v1beta/files/abc", "DELETE, GET"),
            ("OPTIONS", "/v1beta/models/gemini-2.5-flash:countTokens", "POST"),
        ],
    )
    def test_google_unsupported_methods_return_consistent_405_with_allow(
        self, loopback_env: LoopbackEnv, method: str, path: str, expected_allow: str
    ) -> None:
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(method, path, headers=GOOGLE_HEADERS)
        assert status == 405
        assert headers.get("Allow") == expected_allow
        assert headers.get(PROXY_ID_HEADER)
        if method == "HEAD":
            assert raw == b""
        else:
            err = json.loads(raw)["error"]
            assert err["type"] == "method_not_allowed"
        assert loopback_env.total_upstream_requests() == 0

    def test_auto_count_mode_does_not_swallow_unexpected_creds_router_errors(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.creds import router as creds_router

        payload = {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}]}
        monkeypatch.setenv("TOKENPAK_NATIVE_COUNT_TOKENS", "auto")
        monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
        # Use an https Anthropic route so the creds-router branch executes.
        monkeypatch.setitem(
            loopback_env.proxy.router.provider_urls, "anthropic", "https://api.anthropic.com"
        )

        # 1. NoRoute -> genuinely absent credential -> cleanly falls back to local-estimate.
        def _raise_no_route(_ctx):
            raise creds_router.NoRoute("no-anthropic-cred", "none")

        monkeypatch.setattr(creds_router, "select", _raise_no_route)
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST", "/v1/messages/count_tokens", body=payload, headers={}
        )
        assert status == 200
        assert json.loads(raw)["input_tokens"] > 0
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["local-estimate"]
        assert headers.get(TOKEN_COUNTER_HEADER)

        # 2. Unexpected RuntimeError -> must NOT be swallowed as local-estimate; fails closed 500.
        def _raise_unexpected(_ctx):
            raise RuntimeError("corrupt credential store secret-details")

        monkeypatch.setattr(creds_router, "select", _raise_unexpected)
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST", "/v1/messages/count_tokens", body=payload, headers={}
        )
        assert status == 500
        err = json.loads(raw)["error"]
        assert err["type"] == "credential_resolution_error"
        assert "secret-details" not in raw.decode("utf-8")
        assert headers.get(TOKEN_COUNT_SOURCE_HEADER) is None
        assert headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

        # 3. Resolved credential with usable key -> _has_configured_upstream_credential returns True.
        from types import SimpleNamespace

        from tokenpak.creds import providers as creds_providers

        monkeypatch.setattr(
            creds_router,
            "select",
            lambda _ctx: SimpleNamespace(credential=SimpleNamespace(id="anth-test")),
        )
        monkeypatch.setattr(creds_providers, "resolve_secret", lambda _cred: ANTHROPIC_KEY)
        # Verify the helper itself returns True cleanly without NameError on usable_key.
        fake_handler = SimpleNamespace(headers={})
        fake_route = SimpleNamespace(
            provider="anthropic", full_url="https://api.anthropic.com/v1/messages/count_tokens"
        )
        from tokenpak.proxy.server import _ProxyHandler

        assert (
            _ProxyHandler._has_configured_upstream_credential(
                fake_handler, loopback_env.proxy, fake_route
            )
            is True
        )


# ---------------------------------------------------------------------------
# 7. DR-2 Round 2 regression coverage: DLP/billing separation, dot-segment
#    traversal & /codex/* safety, strict Google/models allowlists, explicit
#    inference shapes, shared-file GET/DELETE creds parity, chunked raw-stream
#    integrity, and E1-E6 verification.
# ---------------------------------------------------------------------------


class TestDR2Round2Regressions:
    def test_anthropic_batch_create_is_dlp_scanned_without_billing_from_its_answer(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.proxy import server as proxy_server

        secret = "AKIA" + "Q3EXAMPLE7KEYZ2W"
        redacted_mark = "[REDACTED:aws-access-key]"
        batch_payload = {
            "requests": [
                {
                    "custom_id": "req-1",
                    "params": {
                        "model": "claude-sonnet-4-5",
                        "max_tokens": 32,
                        "messages": [{"role": "user", "content": f"batch secret {secret}"}],
                    },
                }
            ]
        }

        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        # Must scan even when body exceeds _DLP_MAX_OTHER_BODY.
        monkeypatch.setattr(proxy_server, "_DLP_MAX_OTHER_BODY", 10)
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST", "/v1/messages/batches", body=batch_payload, headers=ANTHROPIC_HEADERS
        )
        assert status == 403
        assert json.loads(raw)["error"]["type"] == "dlp_block"
        assert secret not in raw.decode("utf-8", errors="replace")
        assert headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

        # Redact mode scrubs nested batch prompt, forwards, and bills nothing from the usage of the answer.
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"msgbatch_dlp","processing_status":"in_progress","usage":{"input_tokens":4000}}',
            extra_headers=[("X-Request-ID", "anth-batch-dlp")],
        )
        status, _, _ = loopback_env.request(
            "POST", "/v1/messages/batches", body=batch_payload, headers=ANTHROPIC_HEADERS
        )
        assert status == 200
        assert len(loopback_env.anthropic.recorded) == 1
        sent_text = loopback_env.anthropic.recorded[0].body.decode("utf-8")
        assert secret not in sent_text
        assert redacted_mark in sent_text
        # The guard estimates the input of the batch. The answer names 4,000 tokens.
        assert loopback_env.proxy.session["requests"] == 1
        assert 0 < loopback_env.proxy.session["input_tokens"] < 50
        assert 0.0 < loopback_env.proxy.session["cost"] < 0.001

    def test_codex_traversal_rejected_and_normalized_paths_get_dlp_and_inference_class(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.proxy import server as proxy_server
        from tokenpak.proxy.provider_paths import (
            is_dlp_scanned_target,
            is_model_inference_target,
        )

        # 1. Short /codex/* traversal is rejected with 404 unsupported_path.
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "POST",
            "/codex/batches/../responses",
            body={"model": "gpt-5", "input": "hi"},
            headers={"Authorization": f"Bearer {CODEX_OAUTH_BEARER}"},
        )
        assert status == 404
        assert json.loads(raw)["error"]["type"] == "unsupported_path"
        assert headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

        # 2. Normalized classifier treats absolute dot-segment and percent-encoded paths
        #    identically to what httpx sends on the wire.
        assert (
            is_model_inference_target(
                "POST", "https://chatgpt.com/backend-api/codex/batches/../responses"
            )
            is True
        )
        assert (
            is_dlp_scanned_target(
                "POST", "https://chatgpt.com/backend-api/codex/batches/../responses"
            )
            is True
        )
        assert is_model_inference_target("POST", "https://api.anthropic.com/v1/%6Dessages") is True
        assert is_dlp_scanned_target("POST", "https://api.anthropic.com/v1/%6Dessages") is True

        # 3. Live loopback DLP blocks secrets on absolute dot-segment and percent-encoded targets.
        secret = "AKIA" + "Q3EXAMPLE7KEYZ2W"
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        monkeypatch.setattr(proxy_server, "_DLP_MAX_OTHER_BODY", 10)

        for target, hdrs, payload in (
            (
                f"{loopback_env.codex.base_url}/codex/batches/../responses",
                {"Authorization": f"Bearer {CODEX_OAUTH_BEARER}"},
                {"model": "gpt-5", "input": f"leak {secret}"},
            ),
            (
                f"{loopback_env.anthropic.base_url}/v1/%6Dessages",
                ANTHROPIC_HEADERS,
                {
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": secret}],
                },
            ),
        ):
            loopback_env.reset_all()
            status, headers, raw = loopback_env.request("POST", target, body=payload, headers=hdrs)
            assert status == 403, target
            assert json.loads(raw)["error"]["type"] == "dlp_block"
            assert loopback_env.total_upstream_requests() == 0

    def test_explicit_inference_shapes_and_resource_post_non_billing(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.proxy.provider_paths import is_model_inference_target

        assert is_model_inference_target("POST", "/v1/completions") is True
        assert is_model_inference_target("POST", "/v1/chat/completions") is True
        assert is_model_inference_target("POST", "/v1/chat/completions/chatcmpl_123") is False
        assert is_model_inference_target("POST", "/v1/threads/thread_123/messages") is False
        assert is_model_inference_target("POST", "/v1/messages") is True
        assert is_model_inference_target("POST", "/v1/messages/batches") is False
        assert is_model_inference_target("POST", "/v1/responses") is True
        assert is_model_inference_target("POST", "/v1/responses/compact") is True
        assert is_model_inference_target("POST", "/v1/responses/resp_1/cancel") is False

        # Stored completion metadata update & thread message POST must NOT bill inference
        # and MUST still run outbound DLP.
        secret = "AKIA" + "Q3EXAMPLE7KEYZ2W"
        for path, clean_body, secret_body in (
            (
                "/v1/chat/completions/chatcmpl_123",
                {"metadata": {"tag": "ok"}},
                {"metadata": {"tag": secret}},
            ),
            (
                "/v1/threads/thread_123/messages",
                {"role": "user", "content": "hello thread"},
                {"role": "user", "content": f"thread {secret}"},
            ),
        ):
            monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
            monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
            loopback_env.reset_all()
            status, _, raw = loopback_env.request(
                "POST", path, body=secret_body, headers=OPENAI_HEADERS
            )
            assert status == 403, path
            assert json.loads(raw)["error"]["type"] == "dlp_block"
            assert loopback_env.total_upstream_requests() == 0

            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=200,
                body=b'{"id":"obj_1","usage":{"input_tokens":3000,"output_tokens":500}}',
            )
            status, _, _ = loopback_env.request(
                "POST", path, body=clean_body, headers=OPENAI_HEADERS
            )
            assert status == 200, path
            assert loopback_env.proxy.session["requests"] == 0
            assert loopback_env.proxy.session["input_tokens"] == 0
            assert loopback_env.proxy.session["cost"] == 0.0

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/v1beta/openai/models"),
            ("GET", "/v1beta/openai/models/gemini-2.5-flash"),
            ("GET", "/v1beta/openai/batches/b_1"),
            ("DELETE", "/v1beta/openai/files/f_1"),
            ("GET", "/v1beta/models/veo-3.0/operations/op_1"),
            ("GET", "/v1beta/tunedModels?pageSize=5"),
            ("PATCH", "/v1beta/tunedModels/t_1"),
            ("DELETE", "/v1beta/fileSearchStores/s_1"),
            ("GET", "/v1beta/files/f_1:download?alt=media"),
            ("POST", "/v1beta/operations/op_1:cancel"),
            ("POST", "/v1beta/cachedContents/c_1:other"),
            ("GET", "/v1alpha/auth_tokens"),
            ("GET", "/v1/models/m:predictLongRunning"),
            ("GET", "/v1/batches/b_1"),
        ],
    )
    def test_a_google_path_that_tokenpak_does_not_name_goes_to_google(
        self, loopback_env: LoopbackEnv, method: str, path: str
    ) -> None:
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(status=200, body=b'{"ok":true}')
        status, _, raw = loopback_env.request(
            method, path, body={} if method in ("POST", "PATCH") else None, headers=GOOGLE_HEADERS
        )
        assert (status, json.loads(raw)) == (200, {"ok": True})
        assert [(r.method, r.path) for r in loopback_env.google.recorded] == [(method, path)]
        assert loopback_env.total_upstream_requests() == 1

    @pytest.mark.parametrize(
        "headers",
        [
            GOOGLE_HEADERS,
            {"Authorization": "Bearer ya29.test-token-that-is-not-real"},
            {"Authorization": f"Bearer {GOOGLE_KEY}"},
            {},
        ],
        ids=["header", "oauth", "bearer-key", "query"],
    )
    def test_batches_with_a_google_credential_go_to_google(
        self, loopback_env: LoopbackEnv, headers: dict[str, str]
    ) -> None:
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(status=200, body=b'{"ok":true}')
        path = "/v1/batches/b_1" + ("" if headers else f"?key={GOOGLE_KEY}")
        status, _, raw = loopback_env.request("GET", path, headers=headers)
        assert (status, json.loads(raw)) == (200, {"ok": True})
        assert [r.path for r in loopback_env.google.recorded] == [path]
        assert loopback_env.total_upstream_requests() == 1

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/v1beta/../admin"),
            ("GET", "/v1beta/openai/%2e%2e/models"),
            ("DELETE", "/v1beta/files/a%2f..%2fb"),
            ("PUT", "/v1alpha/x%0d%0ay"),
        ],
    )
    def test_an_unsafe_google_path_returns_404_unsupported_path(
        self, loopback_env: LoopbackEnv, method: str, path: str
    ) -> None:
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(method, path, headers=GOOGLE_HEADERS)
        assert status == 404
        assert json.loads(raw)["error"]["type"] == "unsupported_path"
        assert headers.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        "name",
        [
            "llama3.2:3b",
            "llama3.2%3A3b",
            "meta-llama/Llama-3.1-8B",
            "meta-llama%2FLlama-3.1-8B",
            "hf.co/org/model:Q4_K_M",
            "org/model@2026-01-01",
        ],
    )
    def test_model_names_of_compatible_servers_go_to_the_provider(
        self, loopback_env: LoopbackEnv, name: str
    ) -> None:
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(status=200, body=b'{"id":"m"}')
        path = f"/v1/models/{name}"
        status, _, raw = loopback_env.request("GET", path, headers=OPENAI_HEADERS)
        assert status == 200, raw
        assert [r.path for r in loopback_env.openai.recorded] == [path]
        # The other methods stay refused for the same name.
        status, headers, _ = loopback_env.request("DELETE", path, headers=OPENAI_HEADERS)
        assert (status, headers.get("Allow")) == (405, "GET")
        assert loopback_env.total_upstream_requests() == 1

    @pytest.mark.parametrize("op", ["batchGenerateContent", "predict"])
    def test_google_batch_generate_and_predict_reject_get_with_405(
        self, loopback_env: LoopbackEnv, op: str
    ) -> None:
        loopback_env.reset_all()
        status, headers, raw = loopback_env.request(
            "GET", f"/v1beta/models/gemini-2.5-flash:{op}", headers=GOOGLE_HEADERS
        )
        assert status == 405
        assert headers.get("Allow") == "POST"
        assert json.loads(raw)["error"]["type"] == "method_not_allowed"
        assert loopback_env.total_upstream_requests() == 0

    def test_models_catalog_enforces_exact_single_id_shape_and_method_405(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # Valid single-ID model lookup forwards cleanly.
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200, body=b'{"id":"gpt-4o","object":"model"}'
        )
        status, _, raw = loopback_env.request("GET", "/v1/models/gpt-4o", headers=OPENAI_HEADERS)
        assert status == 200
        assert json.loads(raw)["id"] == "gpt-4o"

        # A path that can leave /v1/models returns 404 unsupported_path.
        for bad_path in ("/v1/models/a//b", "/v1/models/a%2f..%2fb", "/v1/models/a..b"):
            loopback_env.reset_all()
            status, headers, raw = loopback_env.request("GET", bad_path, headers=OPENAI_HEADERS)
            assert status == 404, bad_path
            assert json.loads(raw)["error"]["type"] == "unsupported_path"
            assert headers.get(PROXY_ID_HEADER)
            assert loopback_env.total_upstream_requests() == 0

        # Non-GET verbs on /v1/models/{id} consistently return 405 Allow: GET.
        for verb in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            loopback_env.reset_all()
            status, headers, raw = loopback_env.request(
                verb, "/v1/models/gpt-4o", headers=OPENAI_HEADERS
            )
            assert status == 405, verb
            assert headers.get("Allow") == "GET"
            assert headers.get(PROXY_ID_HEADER)
            if verb == "HEAD":
                assert raw == b""
            else:
                assert json.loads(raw)["error"]["type"] == "method_not_allowed"
            assert loopback_env.total_upstream_requests() == 0

    def test_shared_files_get_delete_post_share_configured_credential_and_error_handling(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.creds import router as creds_router

        monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
        monkeypatch.setitem(
            loopback_env.proxy.router.provider_urls, "anthropic", "https://api.anthropic.com"
        )

        # 1. Unexpected creds-router failure returns 500 across GET, DELETE, and POST.
        def _boom(_ctx):
            raise RuntimeError("keychain unavailable")

        monkeypatch.setattr(creds_router, "select", _boom)
        for method, path in (
            ("GET", "/v1/files"),
            ("GET", "/v1/files/file_1"),
            ("DELETE", "/v1/files/file_1"),
            ("POST", "/v1/files"),
        ):
            loopback_env.reset_all()
            body = b"{}" if method == "POST" else None
            status, headers, raw = loopback_env.request(method, path, body=body, headers={})
            assert status == 500, (method, path)
            assert json.loads(raw)["error"]["type"] == "credential_resolution_error"
            assert "keychain unavailable" not in raw.decode("utf-8")
            assert headers.get(PROXY_ID_HEADER)
            assert loopback_env.total_upstream_requests() == 0

        # 2. NoRoute -> 400 ambiguous_provider_path across GET, DELETE, and POST.
        def _no_route(_ctx):
            raise creds_router.NoRoute("none", "none")

        monkeypatch.setattr(creds_router, "select", _no_route)
        for method, path in (
            ("GET", "/v1/files/file_1"),
            ("DELETE", "/v1/files/file_1"),
            ("POST", "/v1/files"),
        ):
            loopback_env.reset_all()
            body = b"{}" if method == "POST" else None
            status, _, raw = loopback_env.request(method, path, body=body, headers={})
            assert status == 400, (method, path)
            assert json.loads(raw)["error"]["type"] == "ambiguous_provider_path"

    def test_resource_stream_mode_handles_id_named_v1_and_google_beta_files(self) -> None:
        assert resource_stream_mode("GET", "https://api.openai.com/v1/files/v1/content") == (
            True,
            False,
        )
        assert resource_stream_mode(
            "GET", "https://generativelanguage.googleapis.com/v1beta/files/v1/content"
        ) == (True, False)
        assert resource_stream_mode(
            "GET", "https://api.anthropic.com/v1/messages/batches/v1/results"
        ) == (True, False)
        assert resource_stream_mode(
            "GET", "https://api.openai.com/v1/responses/v1?stream=true"
        ) == (True, True)

    def test_chunked_batch_results_complete_download_and_non_model_receipt(
        self, loopback_env: LoopbackEnv
    ) -> None:
        chunks = [
            b'{"custom_id":"r1","result":{"type":"succeeded"}}\n',
            b'{"custom_id":"r2","result":{"type":"succeeded"}}\n',
        ]
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=chunks,
            chunked_transfer=True,
            extra_headers=[("X-Request-ID", "anth-chunked-ok")],
        )
        sid = f"sess-raw-ok-{uuid.uuid4().hex[:6]}"
        status, headers, raw = loopback_env.request(
            "GET",
            "/v1/messages/batches/mb_ok/results",
            headers={**ANTHROPIC_HEADERS, "X-TokenPak-Session": sid},
        )
        assert status == 200
        assert raw == b"".join(chunks)
        assert headers.get("Transfer-Encoding") == "chunked"
        assert headers.get_all("X-Request-ID") == ["anth-chunked-ok"]
        deadline = time.monotonic() + 2.0
        rec = loopback_env.proxy.get_session_receipt(sid)
        while rec is None and time.monotonic() < deadline:
            time.sleep(0.01)
            rec = loopback_env.proxy.get_session_receipt(sid)
        assert rec is not None and rec.outcome == "forwarded"
        assert loopback_env.proxy.session["requests"] == 0

    def test_e1_to_e6_and_chained_local_estimate_preservation(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.proxy.headers import filter_anthropic_headers, forward_headers
        from tokenpak.proxy.request import ROUTE_CLAUDE_CODE

        # E1: X-TokenPak-Count-Mode is stripped on every header-forwarding strategy.
        raw_hdrs = {
            **ANTHROPIC_HEADERS,
            "X-Claude-Code-Session-Id": "sess-e1",
            "X-TokenPak-Count-Mode": "native",
        }
        for result in (
            filter_anthropic_headers(raw_hdrs, route=ROUTE_CLAUDE_CODE, client_has_auth=True),
            filter_anthropic_headers(raw_hdrs, route="tokenpak", client_has_auth=True),
            forward_headers(raw_hdrs, route="sdk", client_has_auth=True),
        ):
            assert all(k.lower() != "x-tokenpak-count-mode" for k in result)

        # E3: HEAD refused by _enforce_proxy_auth (401) writes zero body and carries proxy ID.
        from tokenpak.proxy import server as proxy_server
        from tokenpak.proxy.proxy_auth import check_proxy_auth

        with monkeypatch.context() as mp:
            mp.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "secret-proxy-tok")
            mp.setattr(
                proxy_server,
                "_check_proxy_auth",
                lambda _ip, hdrs: check_proxy_auth("198.51.100.7", hdrs),
            )
            status, headers, raw = loopback_env.request("HEAD", "/v1/files/file_1")
            assert status == 401
            assert raw == b""
            assert headers.get(PROXY_ID_HEADER)

        # E4: Buffered and streaming upstream errors omitting X-Request-ID emit fallback proxy ID.
        for stream_path, is_raw in (
            ("/v1/files/missing_buf", False),
            ("/v1/files/missing_stream/content", True),
        ):
            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=404,
                body=b'{"error":{"message":"not found"}}',
                extra_headers=[],  # upstream omits X-Request-ID
            )
            cid = f"cli-e4-{uuid.uuid4().hex[:6]}"
            status, headers, _ = loopback_env.request(
                "GET", stream_path, headers={**OPENAI_HEADERS, "X-Request-ID": cid}
            )
            assert status == 404, is_raw
            assert headers.get_all(PROXY_ID_HEADER) == [cid]
            assert headers.get_all("X-Request-ID") == [cid]

        # E6: Pure x-api-key: sk-ant-* (without anthropic-version) on /v1/batches*
        # returns 400 credential_vendor_mismatch with ZERO dispatch to OpenAI.
        for method, path in (
            ("GET", "/v1/batches"),
            ("GET", "/v1/batches/batch_1"),
            ("POST", "/v1/batches"),
            ("POST", "/v1/batches/batch_1/cancel"),
        ):
            loopback_env.reset_all()
            body = b"{}" if method == "POST" else None
            status, headers, raw = loopback_env.request(
                method, path, body=body, headers={"x-api-key": ANTHROPIC_KEY}
            )
            assert status == 400, (method, path)
            assert json.loads(raw)["error"]["type"] == "credential_vendor_mismatch"
            assert ANTHROPIC_KEY.encode() not in raw
            assert headers.get(PROXY_ID_HEADER)
            assert loopback_env.total_upstream_requests() == 0

        # N1: Chained upstream returning X-TokenPak-Token-Count-Source: local-estimate
        # must NEVER be upgraded to "provider".
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"input_tokens":99}',
            extra_headers=[
                ("X-Request-ID", "hop-1-id"),
                ("X-TokenPak-Token-Count-Source", "local-estimate"),
                ("X-TokenPak-Token-Counter", "chars/4"),
            ],
        )
        status, headers, raw = loopback_env.request(
            "POST",
            "/v1/messages/count_tokens",
            body={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}]},
            headers={**ANTHROPIC_HEADERS, "X-TokenPak-Count-Mode": "native"},
        )
        assert status == 200
        assert json.loads(raw) == {"input_tokens": 99}
        assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["local-estimate"]
        assert headers.get_all(TOKEN_COUNTER_HEADER) == ["chars/4"]

    def test_head_allow_header_distinguishes_openai_vs_google_batch_item(
        self, loopback_env
    ) -> None:
        loopback_env.reset_all()
        status_oai, hdrs_oai, raw_oai = loopback_env.request(
            "HEAD", "/v1/batches/batch_123", headers=OPENAI_HEADERS
        )
        assert status_oai == 405
        assert raw_oai == b""
        assert hdrs_oai.get("Allow") == "GET"

        status_goog, hdrs_goog, raw_goog = loopback_env.request(
            "HEAD", "/v1/batches/batch_123", headers=GOOGLE_HEADERS
        )
        assert status_goog == 405
        assert raw_goog == b""
        assert hdrs_goog.get("Allow") == "DELETE, GET"


# ---------------------------------------------------------------------------
# 8. DR-2 Round 3 regressions: gzip raw streams, fine-tuned model IDs,
#    anchored inference structures, HTTP/1.0 spooling, raw-socket HEAD, N1/N3
# ---------------------------------------------------------------------------


def _raw_socket_exchange(port: int, raw_request: bytes) -> tuple[bytes, bytes]:
    """Send raw HTTP bytes over loopback TCP and return ``(head_bytes, body_bytes)``."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    wire = b"".join(chunks)
    head, sep, body = wire.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n", f"Missing HTTP header terminator in {wire!r}"
    return head, body


class TestDR2Round3Regressions:
    @pytest.mark.parametrize(
        ("vendor", "path", "headers", "content_type", "plain"),
        [
            (
                "openai",
                "/v1/files/file_gz/content",
                OPENAI_HEADERS,
                "application/octet-stream",
                b"binary-file-payload-" * 80,
            ),
            (
                "anthropic",
                "/v1/messages/batches/mb_gz/results",
                ANTHROPIC_HEADERS,
                "application/x-jsonl",
                b'{"custom_id":"r1","result":{"type":"succeeded"}}\n' * 40,
            ),
        ],
    )
    def test_gzip_raw_downloads_preserve_exact_bytes_and_detect_truncation(
        self,
        loopback_env: LoopbackEnv,
        vendor: str,
        path: str,
        headers: dict[str, str],
        content_type: str,
        plain: bytes,
    ) -> None:
        upstream = loopback_env.openai if vendor == "openai" else loopback_env.anthropic
        gz_full = gzip.compress(plain)
        split_at = max(1, len(gz_full) // 2)
        req_headers = {**headers, "Accept-Encoding": "gzip"}

        # 1. Complete gzip raw download with declared Content-Length: byte-exact wire match.
        loopback_env.reset_all()
        upstream.behavior = FakeVendorBehavior(
            status=200,
            content_type=content_type,
            gzip_body=True,
            chunks=[gz_full[:split_at], gz_full[split_at:]],
            declared_content_length=len(gz_full),
            extra_headers=[("X-Request-ID", f"{vendor}-gz-ok")],
        )
        status, resp_hdrs, raw = loopback_env.request("GET", path, headers=req_headers)
        assert status == 200
        assert resp_hdrs.get("Content-Encoding") == "gzip"
        assert resp_hdrs.get_all("Content-Length") == [str(len(gz_full))]
        assert raw == gz_full
        assert gzip.decompress(raw) == plain
        assert resp_hdrs.get_all("X-Request-ID") == [f"{vendor}-gz-ok"]

        # 2. Mid-stream drop on gzip raw download: client raises IncompleteRead.
        loopback_env.reset_all()
        upstream.behavior = FakeVendorBehavior(
            status=200,
            content_type=content_type,
            gzip_body=True,
            chunks=[gz_full[:split_at], gz_full[split_at:]],
            declared_content_length=len(gz_full),
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", f"{vendor}-gz-drop")],
        )
        conn = http.client.HTTPConnection("127.0.0.1", loopback_env.port, timeout=10)
        try:
            conn.request("GET", path, headers=req_headers)
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get("Content-Encoding") == "gzip"
            assert resp.headers.get_all("Content-Length") == [str(len(gz_full))]
            with pytest.raises(http.client.IncompleteRead) as exc_info:
                resp.read()
            assert exc_info.value.partial == gz_full[:split_at]
            assert b"event: error" not in exc_info.value.partial
        finally:
            conn.close()
        assert len(upstream.recorded) == 1

    def test_openai_fine_tuned_and_dotted_model_ids_allowed_while_gemini_op_rejected(
        self, loopback_env: LoopbackEnv
    ) -> None:
        ft_id = "ft:gpt-4o-mini-2024-07-18:example:demo:abc123"
        for model_id in (ft_id, "gpt-4.1"):
            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=200, body=json.dumps({"id": model_id, "object": "model"}).encode()
            )
            status, _, raw = loopback_env.request(
                "GET", f"/v1/models/{model_id}", headers=OPENAI_HEADERS
            )
            assert status == 200, model_id
            assert json.loads(raw)["id"] == model_id
            assert len(loopback_env.openai.recorded) == 1
            assert loopback_env.openai.recorded[0].path == f"/v1/models/{model_id}"

        # Non-GET verbs on fine-tuned model ID still return 405 Allow: GET.
        for verb in ("POST", "DELETE", "HEAD"):
            loopback_env.reset_all()
            status, hdrs, raw = loopback_env.request(
                verb, f"/v1/models/{ft_id}", headers=OPENAI_HEADERS
            )
            assert status == 405, verb
            assert hdrs.get("Allow") == "GET"
            if verb == "HEAD":
                assert raw == b""
            assert loopback_env.total_upstream_requests() == 0

        # Gemini RPC operation suffixes are never treated as catalog model IDs:
        assert not is_models_catalog_path("/v1/models/x:generateContent")
        assert match_short_resource_path("/v1/models/x:generateContent") is None
        assert not is_models_catalog_path("/v1/models/x:predict")
        assert match_short_resource_path("/v1/models/x:predict") is None

        # On an OpenAI route: :predict returns 404 unsupported_path, and :generateContent
        # (routed to Google by router.py) refuses the OpenAI key with 400 vendor mismatch.
        loopback_env.reset_all()
        status, _, raw = loopback_env.request("GET", "/v1/models/x:predict", headers=OPENAI_HEADERS)
        assert status == 404
        assert json.loads(raw)["error"]["type"] == "unsupported_path"
        assert loopback_env.total_upstream_requests() == 0

        loopback_env.reset_all()
        status, _, raw = loopback_env.request(
            "GET", "/v1/models/x:generateContent", headers=OPENAI_HEADERS
        )
        assert status == 400
        assert json.loads(raw)["error"]["type"] == "credential_vendor_mismatch"
        assert loopback_env.total_upstream_requests() == 0

        # Same :generateContent path on Google route returns 405 Allow: POST.
        loopback_env.reset_all()
        status, hdrs, raw = loopback_env.request(
            "GET", "/v1/models/x:generateContent", headers=GOOGLE_HEADERS
        )
        assert status == 405
        assert hdrs.get("Allow") == "POST"
        assert loopback_env.total_upstream_requests() == 0

    def test_inference_classifier_matches_exact_anchored_structures_without_double_decode(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        # Codex B1 & Claude NB2/NB3 exact structure unit checks:
        assert not is_model_inference_target(
            "POST", "https://api.openai.com/v1/chat/completions/messages"
        )
        assert not is_model_inference_target(
            "POST", "https://api.openai.com/v1/chat/completions/completions"
        )
        assert not is_model_inference_target(
            "POST", "https://api.openai.com/v1/threads/thread_123/messages"
        )
        assert not is_model_inference_target(
            "POST", "https://api.anthropic.com/v1/messages/unknown-subpath"
        )
        # Double-encoded %256D must decode once (to %6D), NOT twice (to m):
        assert not is_model_inference_target("POST", "https://api.anthropic.com/v1/%256Dessages")

        # An encoded delimiter never takes a model request out of the spending limits.
        for path in (
            "/v1/chat/completions%3Froute=blue",
            "/v1/messages%23part",
            "/v1/responses%3Bv=1",
            "/v1/messages%20",
            "/v1beta/models/m:generateContent%3Fa=b",
            "/v1/messages%3Fa=/v1/messages/count_tokens",
            "/gateway%3Fa/v1/chat/completions",
            # A gateway can mount the Gemini models at any prefix.
            "/team/gateway/gemini-2.5-flash:generateContent",
            "/team/gateway/eu/gemini-2.5-flash:streamGenerateContent",
        ):
            assert is_model_inference_target("POST", "https://gw.example.com" + path), path
        assert not is_model_inference_target(
            "POST", "https://gw.example.com/v1/messages/count_tokens%3Fbeta=true"
        )

        assert is_model_inference_target(
            "POST", "https://custom.example.com/threads/v1/chat/completions"
        )
        assert is_model_inference_target("POST", "https://custom.example.com/files/v1/messages")
        assert is_model_inference_target("POST", "https://custom.example.com/batches/v1/responses")
        assert is_model_inference_target(
            "POST", "https://api.anthropic.com/v1/messages/missing-cache"
        )
        assert is_model_inference_target("POST", "https://api.openai.com/v1/completions")
        assert is_model_inference_target("POST", "https://api.openai.com/v1/chat/completions")
        assert is_model_inference_target("POST", "https://api.openai.com/v1/responses")
        assert is_model_inference_target("POST", "https://api.openai.com/v1/responses/compact")
        assert is_model_inference_target("POST", "https://api.anthropic.com/v1/messages")
        assert is_model_inference_target("POST", "https://chatgpt.com/backend-api/codex/responses")
        assert is_model_inference_target(
            "POST", "https://chatgpt.com/backend-api/codex/responses/compact"
        )
        assert is_model_inference_target(
            "POST", "https://example.openai.azure.com/openai/deployments/gpt-4o/chat/completions"
        )
        assert is_model_inference_target(
            "POST", "https://custom.example.com/gateway/models/m:streamGenerateContent/?alt=sse"
        )

        # Loopback: /v1/chat/completions/messages must NOT bill inference.
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=json.dumps(
                {
                    "id": "messages",
                    "object": "chat.completion",
                    "usage": {"prompt_tokens": 50, "completion_tokens": 25},
                }
            ).encode(),
        )
        status, _, _ = loopback_env.request(
            "POST",
            "/v1/chat/completions/messages",
            body={"metadata": {"tag": "v1"}},
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert loopback_env.proxy.session["requests"] == 0

        # Loopback: prefixed upstream /threads/v1/chat/completions DOES bill inference.
        loopback_env.reset_all()
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=json.dumps(
                {
                    "id": "chatcmpl-prefixed",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 10},
                }
            ).encode(),
        )
        status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}/threads/v1/chat/completions",
            body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert loopback_env.proxy.session["requests"] == 1

    def test_http10_raw_download_unknown_length_buffers_complete_and_refuses_truncated_or_oversized(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from tokenpak.proxy import server as proxy_server

        def _send_http10(path: str) -> tuple[bytes, bytes]:
            req = (
                f"GET {path} HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{loopback_env.port}\r\n"
                f"x-api-key: {ANTHROPIC_KEY}\r\n"
                f"anthropic-version: 2023-06-01\r\n"
                "\r\n"
            ).encode("ascii")
            return _raw_socket_exchange(loopback_env.port, req)

        # 1. Complete chunked upstream -> HTTP/1.0 client gets 200 with exact Content-Length.
        chunks = [b'{"id":"1"}\n', b'{"id":"2"}\n']
        expected = b"".join(chunks)
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=chunks,
            chunked_transfer=True,
            extra_headers=[("X-Request-ID", "anth-h10-ok")],
        )
        head, body = _send_http10("/v1/messages/batches/mb_h10_ok/results")
        head_text = head.decode("latin-1")
        assert head_text.startswith("HTTP/1.0 200 ")
        assert f"Content-Length: {len(expected)}" in head_text
        assert "Transfer-Encoding:" not in head_text
        assert body == expected

        # 2. Interrupted chunked upstream -> HTTP/1.0 client gets 502 JSON (NEVER 200!),
        # with ZERO hidden retries and X-TokenPak-Request-ID present.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b'{"id":"partial"}\n', b'{"id":"lost"}\n'],
            chunked_transfer=True,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "anth-h10-drop")],
        )
        head, body = _send_http10("/v1/messages/batches/mb_h10_drop/results")
        head_text = head.decode("latin-1")
        assert head_text.startswith("HTTP/1.0 502 ")
        assert "X-TokenPak-Request-ID:" in head_text
        assert json.loads(body)["error"]
        assert len(loopback_env.anthropic.recorded) == 1

        # 3. Oversized chunked upstream over HTTP/1.0 -> 502 raw_stream_requires_http11.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b"a" * 32, b"b" * 32],
            chunked_transfer=True,
        )
        with monkeypatch.context() as mp:
            mp.setattr(proxy_server, "_RAW_HTTP10_SPOOL_LIMIT", 40)
            head, body = _send_http10("/v1/messages/batches/mb_h10_big/results")
        head_text = head.decode("latin-1")
        assert head_text.startswith("HTTP/1.0 502 ")
        assert "X-TokenPak-Request-ID:" in head_text
        assert json.loads(body)["error"]["type"] == "raw_stream_requires_http11"

        # 4. Close-delimited upstream (neither Content-Length nor Transfer-Encoding: chunked):
        # HTTP transport cannot distinguish unexpected close from normal EOF, so both HTTP/1.0
        # spooled and HTTP/1.1 chunked delivery treat the received bytes as complete.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b"abc"],
            chunked_transfer=False,
            declared_content_length=None,
            extra_headers=[("X-Request-ID", "anth-close-delim")],
        )
        head10, body10 = _send_http10("/v1/messages/batches/mb_close_h10/results")
        head10_text = head10.decode("latin-1")
        assert head10_text.startswith("HTTP/1.0 200 ")
        assert "Content-Length: 3" in head10_text
        assert body10 == b"abc"

        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b"abc"],
            chunked_transfer=False,
            declared_content_length=None,
            extra_headers=[("X-Request-ID", "anth-close-delim-11")],
        )
        status11, hdrs11, body11 = loopback_env.request(
            "GET", "/v1/messages/batches/mb_close_h11/results", headers=ANTHROPIC_HEADERS
        )
        assert status11 == 200
        assert hdrs11.get("Transfer-Encoding") == "chunked"
        assert body11 == b"abc"

        # 5. HTTP/1.0 with declared upstream Content-Length: streams directly with exact
        # Content-Length (complete download byte-exact; drop delivers short body < CL).
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b"hello-", b"world"],
            declared_content_length=11,
            extra_headers=[("X-Request-ID", "anth-h10-cl-ok")],
        )
        head_cl, body_cl = _send_http10("/v1/messages/batches/mb_h10_cl/results")
        head_cl_text = head_cl.decode("latin-1")
        assert head_cl_text.startswith("HTTP/1.0 200 ")
        assert "Content-Length: 11" in head_cl_text
        assert body_cl == b"hello-world"

        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            chunks=[b"part", b"rest"],
            declared_content_length=512,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "anth-h10-cl-drop")],
        )
        head_cl_drop, body_cl_drop = _send_http10("/v1/messages/batches/mb_h10_cl_drop/results")
        head_cl_drop_text = head_cl_drop.decode("latin-1")
        assert head_cl_drop_text.startswith("HTTP/1.0 200 ")
        assert "Content-Length: 512" in head_cl_drop_text
        assert len(body_cl_drop) == 4 < 512
        assert len(loopback_env.anthropic.recorded) == 1

    def test_duplicate_chained_local_estimate_headers_never_upgrade_to_provider(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # Both repeated header lines and mixed comma-separated values keep local-estimate.
        for extra in (
            [
                ("X-Request-ID", "hop-dup-id"),
                ("X-TokenPak-Token-Count-Source", "local-estimate"),
                ("X-TokenPak-Token-Count-Source", "local-estimate"),
                ("X-TokenPak-Token-Counter", "chars/4"),
            ],
            [
                ("X-Request-ID", "hop-mixed-id"),
                ("X-TokenPak-Token-Count-Source", "provider, local-estimate"),
                ("X-TokenPak-Token-Counter", "chars/4"),
            ],
        ):
            loopback_env.reset_all()
            loopback_env.anthropic.behavior = FakeVendorBehavior(
                status=200,
                body=b'{"input_tokens":77}',
                extra_headers=extra,
            )
            status, headers, raw = loopback_env.request(
                "POST",
                "/v1/messages/count_tokens",
                body={
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={**ANTHROPIC_HEADERS, "X-TokenPak-Count-Mode": "native"},
            )
            assert status == 200
            assert json.loads(raw) == {"input_tokens": 77}
            assert headers.get_all(TOKEN_COUNT_SOURCE_HEADER) == ["local-estimate"]
            assert headers.get_all(TOKEN_COUNTER_HEADER) == ["chars/4"]

    def test_head_refusal_sends_zero_wire_bytes_over_raw_socket(
        self, loopback_env: LoopbackEnv
    ) -> None:
        loopback_env.reset_all()
        req = (
            f"HEAD /v1/batches/batch_123 HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{loopback_env.port}\r\n"
            f"Authorization: Bearer {OPENAI_KEY}\r\n"
            f"Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        head, body = _raw_socket_exchange(loopback_env.port, req)
        head_text = head.decode("latin-1")
        assert " 405 " in head_text.splitlines()[0]
        assert "Allow: GET" in head_text
        assert body == b""
        assert loopback_env.total_upstream_requests() == 0

    def test_shared_files_configured_credential_forwards_get_delete_post_to_selected_upstream(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from types import SimpleNamespace

        import httpx

        from tokenpak.creds import providers as creds_providers
        from tokenpak.creds import router as creds_router
        from tokenpak.proxy.router import _endpoint_identity

        # 1. Configured custom provider credential forwards headerless GET, DELETE, and POST
        # on /v1/files* to the resolved Anthropic upstream AND injects x-api-key.
        configured_cred = SimpleNamespace(
            has_api_key=True,
            api_key_env="TOKENPAK_TEST_ANTHROPIC_KEY",
            api_key=ANTHROPIC_KEY,
            format="anthropic-messages",
        )
        anth_endpoint = _endpoint_identity(loopback_env.anthropic.base_url)
        with monkeypatch.context() as mp:
            mp.setitem(
                loopback_env.proxy._custom_provider_credentials, "anthropic", configured_cred
            )
            mp.setitem(loopback_env.proxy.router.custom_endpoints, anth_endpoint, "anthropic")
            for method, path, body in (
                ("GET", "/v1/files", None),
                ("GET", "/v1/files/file_cfg_1", None),
                ("DELETE", "/v1/files/file_cfg_1", None),
                ("POST", "/v1/files", b'{"purpose":"batch"}'),
            ):
                loopback_env.reset_all()
                loopback_env.anthropic.behavior = FakeVendorBehavior(
                    status=200,
                    body=b'{"id":"file_cfg_1","ok":true}',
                    extra_headers=[("X-Request-ID", "anth-cfg-ok")],
                )
                status, hdrs, raw = loopback_env.request(method, path, body=body, headers={})
                assert status == 200, (method, path, raw)
                assert json.loads(raw)["ok"] is True
                assert hdrs.get_all("X-Request-ID") == ["anth-cfg-ok"]
                assert len(loopback_env.anthropic.recorded) == 1
                assert loopback_env.anthropic.recorded[0].method == method
                assert loopback_env.anthropic.recorded[0].path == path
                assert loopback_env.anthropic.recorded[0].headers.get("x-api-key") == ANTHROPIC_KEY
                assert loopback_env.openai.recorded == []
                assert loopback_env.google.recorded == []

        # 2. Creds-router HTTPS configured credential exercises full GET, DELETE, and POST
        # forwarding over a mocked HTTPS transport and verifies injected x-api-key.
        https_recorded: list[httpx.Request] = []

        def _https_handler(request: httpx.Request) -> httpx.Response:
            https_recorded.append(request)
            return httpx.Response(
                200,
                json={"id": "file_https_1", "ok": True},
                headers={"X-Request-ID": "anth-https-cfg"},
            )

        mock_transport = httpx.MockTransport(_https_handler)
        pool = loopback_env.proxy._connection_pool
        with monkeypatch.context() as mp:
            mp.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
            mp.setitem(
                loopback_env.proxy.router.provider_urls, "anthropic", "https://api.anthropic.com"
            )
            mp.setattr(
                creds_router,
                "select",
                lambda _ctx: SimpleNamespace(
                    credential=SimpleNamespace(
                        id="cred-anth", platform="anthropic", kind="api_key"
                    ),
                    layer="default",
                    reason="test",
                ),
            )
            mp.setattr(creds_providers, "resolve_secret", lambda _cred: ANTHROPIC_KEY)
            mp.setattr(pool, "_make_client", lambda: httpx.Client(transport=mock_transport))
            # Evict any cached client for api.anthropic.com before & after this block.
            with pool._lock:
                old_client = pool._clients.pop("api.anthropic.com", None)
            try:
                for method, path, body in (
                    ("GET", "/v1/files", None),
                    ("GET", "/v1/files/file_https_1", None),
                    ("DELETE", "/v1/files/file_https_1", None),
                    ("POST", "/v1/files", b'{"purpose":"batch"}'),
                ):
                    https_recorded.clear()
                    status, hdrs, raw = loopback_env.request(method, path, body=body, headers={})
                    assert status == 200, (method, path, raw)
                    assert json.loads(raw)["ok"] is True
                    assert hdrs.get_all("X-Request-ID") == ["anth-https-cfg"]
                    assert len(https_recorded) == 1
                    assert https_recorded[0].method == method
                    assert str(https_recorded[0].url) == f"https://api.anthropic.com{path}"
                    assert https_recorded[0].headers.get("x-api-key") == ANTHROPIC_KEY
            finally:
                with pool._lock:
                    mock_client = pool._clients.pop("api.anthropic.com", None)
                    if old_client is not None:
                        pool._clients["api.anthropic.com"] = old_client
                if mock_client is not None:
                    mock_client.close()


# ---------------------------------------------------------------------------
# 9. DR-2 Round 4 regressions: Vertex/Azure/Cloudflare/Mistral inference
#    routes, strict Google catalog matching, gzip chunked HTTP/1.1, NB2 DLP
# ---------------------------------------------------------------------------


class TestDR2Round4Regressions:
    @pytest.mark.parametrize(
        "url",
        [
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent",
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            "https://us-central1-aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-pro:generateContent",
            "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/endpoints/openapi/chat/completions",
            "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/openai/models/gpt-4o:generateContent",
            "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/openai/chat/completions",
            "https://my-resource.openai.azure.com/openai/responses?api-version=2025-04-01-preview",
            "https://gateway.ai.cloudflare.com/v1/acct123/my-gw/groq/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/my-gw/deepseek/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/my-gw/perplexity-ai/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/my-gw/compat/chat/completions",
            "https://gateway.example.com/api/deepseek/chat/completions",
            "https://api.mistral.ai/v1/fim/completions",
            "https://api.anthropic.com/v1/x/%2e%2e/messages",
        ],
    )
    def test_legitimate_multi_provider_inference_routes_classify_true(self, url: str) -> None:
        assert is_model_inference_target("POST", url)
        assert is_dlp_scanned_target("POST", url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.openai.com/v1/chat/completions/messages",
            "https://api.openai.com/v1/chat/completions/completions",
            "https://api.openai.com/v1/chat/completions/responses",
            "https://api.openai.com/v1/threads/thread_123/messages",
            "https://api.openai.com/v1/threads/thread_123/completions",
            "https://api.openai.com/v1/responses/resp_1/messages",
            "https://api.openai.com/v1/batches/batch_1/responses",
            "https://api.openai.com/v1/files/file_1/messages",
            "https://api.anthropic.com/v1/messages/unknown-subpath",
            "https://api.anthropic.com/v1/messages/messages",
        ],
    )
    def test_resource_subpath_false_positives_remain_excluded_from_inference(
        self, url: str
    ) -> None:
        assert not is_model_inference_target("POST", url)

    def test_double_encoded_path_skips_inference_billing_but_stays_dlp_scanned(self) -> None:
        url = "https://api.anthropic.com/v1/%256Dessages"
        assert not is_model_inference_target("POST", url)
        assert is_dlp_scanned_target("POST", url)

    @pytest.mark.parametrize(
        ("path_suffix", "req_body", "resp_body"),
        [
            (
                "/openai/responses?api-version=2025-04-01-preview",
                {"model": "gpt-4o", "input": "hello"},
                {
                    "id": "resp_az",
                    "object": "response",
                    "output": [],
                    "usage": {"input_tokens": 12, "output_tokens": 8},
                },
            ),
            (
                "/v1beta1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent",
                {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
                {
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}}],
                    "usageMetadata": {"promptTokenCount": 14, "candidatesTokenCount": 6},
                },
            ),
            (
                "/v1/projects/p/locations/us-central1/endpoints/openapi/chat/completions",
                {"model": "google/gemini-2.5-pro", "messages": [{"role": "user", "content": "hi"}]},
                {
                    "id": "chatcmpl-vtx",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 5},
                },
            ),
            (
                "/v1/acct123/my-gw/compat/chat/completions",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                {
                    "id": "chatcmpl-cf",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                },
            ),
            (
                "/v1/fim/completions",
                {"model": "codestral-latest", "prompt": "def f():", "suffix": "return 1"},
                {
                    "id": "cmpl-fim",
                    "object": "text_completion",
                    "choices": [{"text": " pass"}],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 3},
                },
            ),
        ],
    )
    def test_restored_inference_routes_record_session_usage_via_proxy(
        self,
        loopback_env: LoopbackEnv,
        monkeypatch,
        path_suffix: str,
        req_body: dict[str, Any],
        resp_body: dict[str, Any],
    ) -> None:
        loopback_env.reset_all()
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200, body=json.dumps(resp_body).encode()
        )
        status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}{path_suffix}",
            body=req_body,
            headers=OPENAI_HEADERS,
        )
        assert status == 200
        assert loopback_env.proxy.session["requests"] == 1
        assert loopback_env.proxy.session["output_tokens"] > 0

        # Negative control in the same forward-proxy setup: thread message POST does not bill.
        loopback_env.reset_all()
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"msg_1","object":"thread.message","usage":{"prompt_tokens":10,"completion_tokens":5}}',
        )
        neg_status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}/v1/threads/t/messages",
            body={"role": "user", "content": "note"},
            headers=OPENAI_HEADERS,
        )
        assert neg_status == 200
        assert loopback_env.proxy.session["requests"] == 0

    def test_google_catalog_rejects_unrecognized_colon_ops_and_ft_ids_while_openai_allows_ft(
        self, loopback_env: LoopbackEnv
    ) -> None:
        # Positive OpenAI catalog checks directly in this test: ft: fine-tuned & dotted IDs -> 200.
        for oai_model_id in ("ft:gpt-4o-mini-2024-07-18:example:demo:abc123", "gpt-4.1"):
            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=200,
                body=json.dumps({"id": oai_model_id, "object": "model"}).encode(),
            )
            status, _, raw = loopback_env.request(
                "GET", f"/v1/models/{oai_model_id}", headers=OPENAI_HEADERS
            )
            assert status == 200, oai_model_id
            assert json.loads(raw)["id"] == oai_model_id
            assert len(loopback_env.openai.recorded) == 1

        # Google known POST RPC :predict returns 405 Allow: POST.
        loopback_env.reset_all()
        status, hdrs, raw = loopback_env.request(
            "GET", "/v1/models/m:predict", headers=GOOGLE_HEADERS
        )
        assert status == 405
        assert hdrs.get("Allow") == "POST"
        assert json.loads(raw)["error"]["type"] == "method_not_allowed"
        assert loopback_env.total_upstream_requests() == 0

    def test_gzip_chunked_raw_download_over_http11_complete_and_interrupted(
        self, loopback_env: LoopbackEnv
    ) -> None:
        plain = b'{"custom_id":"gz-chunked","ok":true}\n' * 30
        gz_full = gzip.compress(plain)
        split_at = max(1, len(gz_full) // 2)
        req_headers = {**ANTHROPIC_HEADERS, "Accept-Encoding": "gzip"}

        # 1. Complete gzip + chunked (no Content-Length) over HTTP/1.1 -> byte-exact.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            gzip_body=True,
            chunks=[gz_full[:split_at], gz_full[split_at:]],
            chunked_transfer=True,
            extra_headers=[("X-Request-ID", "anth-gz-chunk-ok")],
        )
        status, hdrs, raw = loopback_env.request(
            "GET", "/v1/messages/batches/mb_gz_chunk_ok/results", headers=req_headers
        )
        assert status == 200
        assert hdrs.get("Content-Encoding") == "gzip"
        assert hdrs.get("Transfer-Encoding") == "chunked"
        assert hdrs.get("Content-Length") is None
        assert raw == gz_full
        assert gzip.decompress(raw) == plain

        # 2. Interrupted gzip + chunked over HTTP/1.1 -> raises IncompleteRead.
        loopback_env.reset_all()
        loopback_env.anthropic.behavior = FakeVendorBehavior(
            status=200,
            content_type="application/x-jsonl",
            gzip_body=True,
            chunks=[gz_full[:split_at], gz_full[split_at:]],
            chunked_transfer=True,
            drop_after_first_chunk=True,
            extra_headers=[("X-Request-ID", "anth-gz-chunk-drop")],
        )
        conn = http.client.HTTPConnection("127.0.0.1", loopback_env.port, timeout=10)
        try:
            conn.request(
                "GET", "/v1/messages/batches/mb_gz_chunk_drop/results", headers=req_headers
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get("Content-Encoding") == "gzip"
            assert resp.headers.get("Transfer-Encoding") == "chunked"
            with pytest.raises(http.client.IncompleteRead) as exc_info:
                resp.read()
            assert exc_info.value.partial == gz_full[:split_at]
        finally:
            conn.close()
        assert len(loopback_env.anthropic.recorded) == 1


# ---------------------------------------------------------------------------
# 10. DR-2 Round 5 regressions: Azure api-key auth, resource-namespace
#     exclusions vs Cloudflare gateway names, positive Google GETs & ?key= strip
# ---------------------------------------------------------------------------


class TestDR2Round5Regressions:
    def test_azure_native_api_key_forwards_and_records_inference_accounting(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        azure_key = "azure-test-key-synthetic-0001"

        # 1. Azure Responses preview with native api-key header -> 200, preserved, billed.
        for path, req_body, resp_body in (
            (
                "/openai/responses?api-version=2025-04-01-preview",
                {"model": "gpt-4o", "input": "hello azure"},
                {
                    "id": "resp_az_key",
                    "object": "response",
                    "output": [],
                    "usage": {"input_tokens": 11, "output_tokens": 7},
                },
            ),
            (
                "/openai/deployments/gpt-4o/chat/completions?api-version=2024-10-21",
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi azure"}]},
                {
                    "id": "chatcmpl-az-key",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 13, "completion_tokens": 5},
                },
            ),
        ):
            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=200, body=json.dumps(resp_body).encode()
            )
            status, _, _ = loopback_env.request(
                "POST",
                f"{loopback_env.openai.base_url}{path}",
                body=req_body,
                headers={"api-key": azure_key},
            )
            assert status == 200, path
            assert len(loopback_env.openai.recorded) == 1
            assert loopback_env.openai.recorded[0].headers.get("api-key") == azure_key
            assert loopback_env.proxy.session["requests"] == 1

        # 2. Non-Azure OpenAI Platform /v1/responses rejects bare api-key with 401 (0 sends).
        loopback_env.reset_all()
        status, _, raw = loopback_env.request(
            "POST",
            "/v1/responses",
            body={"model": "gpt-4o", "input": "hello"},
            headers={"api-key": azure_key},
        )
        assert status == 401
        assert azure_key.encode() not in raw
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/messages/responses",
            "/v1/messages/completions",
            "/v1/threads/thread_1/messages/responses",
            "/v1/chat/completions/cm_1/messages",
        ],
    )
    def test_resource_namespace_post_subpaths_excluded_from_inference_and_accounting(
        self, loopback_env: LoopbackEnv, monkeypatch, path: str
    ) -> None:
        assert not is_model_inference_target("POST", f"https://api.openai.com{path}")

        loopback_env.reset_all()
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=json.dumps(
                {
                    "id": "res_1",
                    "usage": {"prompt_tokens": 25, "completion_tokens": 10},
                }
            ).encode(),
        )
        status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}{path}",
            body={"note": "resource update"},
            headers=OPENAI_HEADERS,
        )
        assert status == 200, path
        assert len(loopback_env.openai.recorded) == 1
        assert loopback_env.proxy.session["requests"] == 0

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/acct123/files/groq/chat/completions",
            "/v1/acct123/batches/groq/chat/completions",
            "/v1/acct123/threads/groq/chat/completions",
            "/v1/acct123/responses/groq/chat/completions",
        ],
    )
    def test_cloudflare_gateway_names_matching_resource_words_still_bill_inference(
        self, loopback_env: LoopbackEnv, monkeypatch, path: str
    ) -> None:
        assert is_model_inference_target("POST", f"https://gateway.ai.cloudflare.com{path}")

        loopback_env.reset_all()
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=json.dumps(
                {
                    "id": "chatcmpl-cf-gw",
                    "object": "chat.completion",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 6},
                }
            ).encode(),
        )
        status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}{path}",
            body={"model": "llama-3.3-70b", "messages": [{"role": "user", "content": "hi"}]},
            headers=OPENAI_HEADERS,
        )
        assert status == 200, path
        assert len(loopback_env.openai.recorded) == 1
        assert loopback_env.proxy.session["requests"] == 1

    @pytest.mark.parametrize(
        "path",
        [
            "/v1beta/models",
            "/v1beta/models/gemini-2.5-pro",
            "/v1beta/models?pageSize=10&pageToken=abc",
            "/v1beta/cachedContents/cc_1",
            "/v1beta/operations/op_1",
            "/v1beta/batches/b_1",
            "/v1beta/files/file_g_1",
        ],
    )
    def test_positive_google_get_short_paths_forward_cleanly_with_200(
        self, loopback_env: LoopbackEnv, path: str
    ) -> None:
        loopback_env.reset_all()
        loopback_env.google.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"ok":true}',
            extra_headers=[("X-Request-ID", "goog-get-ok")],
        )
        status, hdrs, raw = loopback_env.request("GET", path, headers=GOOGLE_HEADERS)
        assert status == 200, (path, status, raw)
        assert json.loads(raw) == {"ok": True}
        assert hdrs.get_all("X-Request-ID") == ["goog-get-ok"]
        assert len(loopback_env.google.recorded) == 1
        assert loopback_env.google.recorded[0].method == "GET"
        assert loopback_env.google.recorded[0].path == path
        assert loopback_env.openai.recorded == []
        assert loopback_env.anthropic.recorded == []

    def test_google_404_error_strips_query_key_and_never_leaks_secret(
        self, loopback_env: LoopbackEnv
    ) -> None:
        secret_key = "AIzaSySecretTestKeyDoNotEcho12345"
        loopback_env.reset_all()
        status, hdrs, raw = loopback_env.request(
            "GET", f"/v1/models/m..x?key={secret_key}", headers={}
        )
        assert status == 404
        assert secret_key.encode() not in raw
        assert all(secret_key not in str(v) for _, v in hdrs.items())
        err = json.loads(raw)["error"]
        assert err["type"] == "unsupported_path"
        assert err["path"] == "/v1/models/m..x"
        assert hdrs.get(PROXY_ID_HEADER)
        assert loopback_env.total_upstream_requests() == 0


# ---------------------------------------------------------------------------
# 11. DR-2 Round 6 regressions: Groq /openai/v1 api-key exclusion, Azure
#     host coverage, and openai/codex scope anchors + version-like ID guard
# ---------------------------------------------------------------------------


class TestDR2Round6Regressions:
    def test_azure_api_key_target_excludes_groq_and_covers_foundry_and_sovereign_hosts(
        self, loopback_env: LoopbackEnv, monkeypatch
    ) -> None:
        from types import SimpleNamespace

        # Positive Azure hosts (commercial, AI Foundry, sovereign US/CN) + custom_provider.base_url
        for url in (
            "https://my-res.openai.azure.com/openai/responses?api-version=2025-04-01-preview",
            "https://my-res.openai.azure.com/openai/v1/responses",
            "https://my-res.cognitiveservices.azure.com/openai/deployments/gpt-4o/chat/completions",
            "https://my-res.services.ai.azure.com/models/chat/completions",
            "https://my-res.openai.azure.us/openai/deployments/gpt-4o/chat/completions",
            "https://my-res.openai.azure.cn/openai/deployments/gpt-4o/chat/completions",
        ):
            assert is_azure_api_key_target(url), url

        foundry_custom = SimpleNamespace(base_url="https://my-res.services.ai.azure.com")
        assert is_azure_api_key_target(
            "http://127.0.0.1:9999/models/chat/completions", custom_provider=foundry_custom
        )

        # Negative cases: Groq /openai/v1/..., OpenAI, Anthropic, loopback /openai/v1/...
        for bad_url in (
            "https://api.groq.com/openai/v1/chat/completions",
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/openai/responses",
            "https://api.anthropic.com/v1/messages",
            "http://127.0.0.1:9999/openai/v1/chat/completions",
        ):
            assert not is_azure_api_key_target(bad_url), bad_url

        # Loopback: Groq /openai/v1/chat/completions (intercepted) with bare api-key -> 401, 0 sends.
        import httpx

        groq_recorded: list[httpx.Request] = []
        mock_transport = httpx.MockTransport(
            lambda req: (groq_recorded.append(req), httpx.Response(200, json={"ok": True}))[1]
        )
        pool = loopback_env.proxy._connection_pool
        with monkeypatch.context() as mp:
            mp.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "api.groq.com,127.0.0.1")
            mp.setattr(
                loopback_env.proxy,
                "_intercept_hosts",
                set(loopback_env.proxy._intercept_hosts) | {"api.groq.com"},
            )
            mp.setattr(pool, "_make_client", lambda: httpx.Client(transport=mock_transport))
            with pool._lock:
                old_groq = pool._clients.pop("api.groq.com", None)
            try:
                status, _, raw = loopback_env.request(
                    "POST",
                    "https://api.groq.com/openai/v1/chat/completions",
                    body={
                        "model": "llama-3.3-70b-versatile",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                    headers={"api-key": "groq-bogus-key-synthetic"},
                )
                assert status == 401
                assert b"groq-bogus-key-synthetic" not in raw
                assert groq_recorded == []

                # Positive control: valid Bearer auth reaches the mocked Groq transport with 200.
                status_ok, _, _ = loopback_env.request(
                    "POST",
                    "https://api.groq.com/openai/v1/chat/completions",
                    body={
                        "model": "llama-3.3-70b-versatile",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                    headers={"Authorization": "Bearer gsk_synthetic_test_token_0001"},
                )
                assert status_ok == 200
                assert len(groq_recorded) == 1
                assert (
                    groq_recorded[0].headers.get("authorization")
                    == "Bearer gsk_synthetic_test_token_0001"
                )
            finally:
                with pool._lock:
                    mock_client = pool._clients.pop("api.groq.com", None)
                    if old_groq is not None:
                        pool._clients["api.groq.com"] = old_groq
                if mock_client is not None:
                    mock_client.close()

        # Also verify loopback /openai/v1/chat/completions rejects bare api-key with 401.
        loopback_env.reset_all()
        with monkeypatch.context() as mp:
            mp.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
            status, _, _ = loopback_env.request(
                "POST",
                f"{loopback_env.openai.base_url}/openai/v1/chat/completions",
                body={"model": "llama-3.3-70b", "messages": [{"role": "user", "content": "hi"}]},
                headers={"api-key": "groq-bogus-key-synthetic"},
            )
        assert status == 401
        assert loopback_env.total_upstream_requests() == 0

    @pytest.mark.parametrize(
        ("url_for_unit", "loopback_path", "req_headers"),
        [
            (
                "https://res.openai.azure.com/openai/threads/thread_123/messages?api-version=2024-05-01-preview",
                "/openai/threads/thread_123/messages?api-version=2024-05-01-preview",
                {"api-key": "azure-test-key-synthetic-0002"},
            ),
            (
                "https://gateway.ai.cloudflare.com/v1/acct123/my-gw/openai/threads/thread_123/messages",
                "/v1/acct123/my-gw/openai/threads/thread_123/messages",
                OPENAI_HEADERS,
            ),
            (
                "https://api.openai.com/v1/threads/v1/messages",
                "/v1/threads/v1/messages",
                OPENAI_HEADERS,
            ),
        ],
    )
    def test_prefixed_resource_namespaces_and_version_like_ids_do_not_bill_inference(
        self,
        loopback_env: LoopbackEnv,
        monkeypatch,
        url_for_unit: str,
        loopback_path: str,
        req_headers: dict[str, str],
    ) -> None:
        assert not is_model_inference_target("POST", url_for_unit)

        loopback_env.reset_all()
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        loopback_env.openai.behavior = FakeVendorBehavior(
            status=200,
            body=b'{"id":"msg_1","object":"thread.message","content":[]}',
        )
        sid = f"sess-r6-noninf-{uuid.uuid4().hex[:6]}"
        status, _, _ = loopback_env.request(
            "POST",
            f"{loopback_env.openai.base_url}{loopback_path}",
            body={"role": "user", "content": "hello thread"},
            headers={**req_headers, "X-TokenPak-Session": sid},
        )
        assert status == 200, loopback_path
        assert len(loopback_env.openai.recorded) == 1
        deadline = time.monotonic() + 2.0
        rec = loopback_env.proxy.get_session_receipt(sid)
        while rec is None and time.monotonic() < deadline:
            time.sleep(0.01)
            rec = loopback_env.proxy.get_session_receipt(sid)
        assert rec is not None and rec.outcome == "forwarded"
        assert loopback_env.proxy.session["requests"] == 0

    def test_scope_anchors_preserve_all_legitimate_inference_routes_and_ft_empty_suffix_ids(
        self, loopback_env: LoopbackEnv
    ) -> None:
        for url in (
            "https://gateway.ai.cloudflare.com/v1/acct123/files/groq/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/batches/groq/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/threads/groq/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/responses/groq/chat/completions",
            "https://gateway.ai.cloudflare.com/v1/acct123/openai/groq/chat/completions",
            "https://my-res.openai.azure.com/openai/deployments/d/chat/completions",
            "https://my-res.openai.azure.com/openai/responses?api-version=2025-04-01-preview",
            "https://api.groq.com/openai/v1/chat/completions",
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "https://custom.example.com/threads/v1/chat/completions",
            "https://chatgpt.com/backend-api/codex/responses",
            "https://chatgpt.com/backend-api/codex/responses/compact",
        ):
            assert is_model_inference_target("POST", url), url

        # Unversioned resource container with openai/codex as ID stays excluded from inference.
        assert not is_model_inference_target(
            "POST", "https://custom.example.com/threads/openai/messages"
        )
        assert not is_model_inference_target(
            "POST", "https://custom.example.com/threads/codex/messages"
        )

        # OpenAI fine-tuned IDs with empty optional suffix (::) and checkpoint suffix are allowed.
        valid_ft_ids = (
            "ft:gpt-4.1-mini-2025-04-14:openai::7p4lURel",
            "ft:gpt-3.5-turbo-0613:personal::7qtq1Ylb",
            "ft:gpt-4o-mini-2024-07-18:personal::abc123:ckpt-step-100",
            "ft:gpt-4o-mini-2024-07-18:example:demo:abc123",
        )
        for ft_id in valid_ft_ids:
            assert is_models_catalog_path(f"/v1/models/{ft_id}"), ft_id
            loopback_env.reset_all()
            loopback_env.openai.behavior = FakeVendorBehavior(
                status=200,
                body=json.dumps({"id": ft_id, "object": "model"}).encode(),
            )
            status, _, raw = loopback_env.request(
                "GET", f"/v1/models/{ft_id}", headers=OPENAI_HEADERS
            )
            assert status == 200, (ft_id, raw)
            assert json.loads(raw)["id"] == ft_id
            assert len(loopback_env.openai.recorded) == 1
            assert loopback_env.openai.recorded[0].path == f"/v1/models/{ft_id}"
            # A client that encodes the ID gets the same answer, and its spelling is kept.
            encoded = "/v1/models/" + quote(ft_id, safe="")
            loopback_env.openai.recorded.clear()
            status, _, raw = loopback_env.request("GET", encoded, headers=OPENAI_HEADERS)
            assert status == 200, (encoded, raw)
            assert [r.path for r in loopback_env.openai.recorded] == [encoded]
