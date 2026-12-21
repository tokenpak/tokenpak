# SPDX-License-Identifier: Apache-2.0
"""Empirical regression tests for all retrospective security audit findings on #873, #894, and #900.

Every test in this module reproduces a specific defect reported in
``retro-review/{CODEX,CLAUDE}-REVIEW.md`` (FU-4): each test fails on base
``origin/main`` (``eb89d346``) before the fix and passes after it.
"""

from __future__ import annotations

import asyncio
import gzip
import http.client
import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tokenpak.core.config_schema_validator import validate_config_dict
from tokenpak.proxy import config as proxy_config
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy import spend_guard as legacy_spend_guard
from tokenpak.proxy import tokenpak_guard
from tokenpak.proxy import websocket as ws_mod
from tokenpak.proxy.headers import filter_anthropic_headers
from tokenpak.proxy.router import ProviderRouter, _is_codex_oauth_authorization
from tokenpak.proxy.tokenpak_guard import policy as guard_policy
from tokenpak.proxy.tokenpak_guard import request_accounting, serving_basis
from tokenpak.proxy.url_credentials import credential_vendor_hint

# Synthetic non-live credentials shaped solely to exercise prefix/pattern logic.
_SYNTH_ANTHROPIC_KEY = "sk-ant-api03-example-not-real-0000"
_SYNTH_ANTHROPIC_OAUTH = "sk-ant-oat01-example-not-real-0000"
_SYNTH_OPENAI_KEY = "sk-proj-example-not-real-000000"
_SYNTH_GOOGLE_KEY = "AIzaSyExampleNotRealGoogleKey12345"
_SYNTH_GOOGLE_OAUTH = "ya29.a0AfBExampleNotRealGoogleOAuthToken99"
# Assemble synthetic AWS key dynamically so secret scanners never treat test fixture as live.
_SYNTH_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_SYNTH_AWS_ESCAPED = r"\u0041KIA" + "IOSFODNN7EXAMPLE"


class _CapturedUpstream:
    """In-memory mock upstream recording every received HTTP request."""

    def __init__(self, response_body: bytes | None = None, status: int = 200) -> None:
        self.requests: list[dict[str, Any]] = []
        self.response_body = response_body or json.dumps(
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 5,
                    "output_tokens": 2,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            }
        ).encode("utf-8")
        self.status = status
        self.sse_mode = False

    def start(self) -> tuple[HTTPServer, int]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _record(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length > 0 else b""
                owner.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": list(self.headers.items()),
                        "headers_lower": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                self.send_response(owner.status)
                if owner.sse_mode:
                    sse = (
                        b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n'
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                    )
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                else:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(owner.response_body)))
                    self.end_headers()
                    self.wfile.write(owner.response_body)

            def do_POST(self) -> None:
                self._record()

            def do_GET(self) -> None:
                self._record()

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, port


@contextmanager
def _running_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream: _CapturedUpstream,
    *,
    guard_enabled: bool = False,
    reservations_enabled: bool = False,
    dlp_mode: str = "warn",
    dlp_enabled: bool = True,
):
    srv, up_port = upstream.start()
    up_base = f"http://127.0.0.1:{up_port}"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1" if guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1" if guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1" if reservations_enabled else "0")
    monkeypatch.setenv(
        "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "1" if reservations_enabled else "0"
    )
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1" if dlp_enabled else "0")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp_mode)
    monkeypatch.delenv("TOKENPAK_PROXY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TOKENPAK_COMPILATION_MODE", raising=False)
    # Local loopback stub must never route through ambient HTTP(S)_PROXY settings.
    for _proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(_proxy_var, raising=False)
    # Route provider hosts to our local stub without touching external networks.
    monkeypatch.setattr(
        proxy_server,
        "INTERCEPT_HOSTS",
        {"127.0.0.1", "api.anthropic.com", "api.openai.com", "chatgpt.com"},
    )
    orig_provider_from_url = proxy_server.provider_from_url

    def _patched_provider_from_url(url: str) -> str:
        if f"127.0.0.1:{up_port}/v1/messages" in url:
            return "anthropic"
        return orig_provider_from_url(url)

    monkeypatch.setattr(proxy_server, "provider_from_url", _patched_provider_from_url)

    ps = proxy_server.ProxyServer(
        host="127.0.0.1",
        port=0,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com", "chatgpt.com"},
    )
    ps.router = ProviderRouter(
        custom_urls={
            "anthropic": up_base,
            "openai": up_base,
            "openai-codex": up_base,
            "google": up_base,
        }
    )
    # Patch connection pool only for requests targeting real external hostnames so
    # an accidental upstream dispatch is caught locally without hitting the network.
    orig_pool_request = ps._connection_pool.request
    orig_pool_stream = ps._connection_pool.stream

    def _guarded_request(method: str, url: str, **kwargs: Any):
        if not url.startswith(up_base):
            upstream.requests.append(
                {
                    "method": method,
                    "path": url,
                    "headers": list((kwargs.get("headers") or {}).items()),
                    "headers_lower": {
                        k.lower(): v for k, v in (kwargs.get("headers") or {}).items()
                    },
                    "body": kwargs.get("content") or b"",
                }
            )
            import httpx

            return httpx.Response(
                200, content=upstream.response_body, headers={"content-type": "application/json"}
            )
        return orig_pool_request(method, url, **kwargs)

    @contextmanager
    def _guarded_stream(method: str, url: str, **kwargs: Any):
        if not url.startswith(up_base):
            upstream.requests.append(
                {
                    "method": method,
                    "path": url,
                    "headers": list((kwargs.get("headers") or {}).items()),
                    "headers_lower": {
                        k.lower(): v for k, v in (kwargs.get("headers") or {}).items()
                    },
                    "body": kwargs.get("content") or b"",
                }
            )
            import httpx

            yield httpx.Response(
                200,
                content=b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
            return
        with orig_pool_stream(method, url, **kwargs) as resp:
            yield resp

    monkeypatch.setattr(ps._connection_pool, "request", _guarded_request)
    monkeypatch.setattr(ps._connection_pool, "stream", _guarded_stream)

    ps.start(blocking=False)
    try:
        yield ps, ps.port, up_base
    finally:
        ps.stop()
        srv.shutdown()
        srv.server_close()


def _send_raw_http(port: int, request_bytes: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request_bytes)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            part = sock.recv(4096)
            if not part:
                break
            chunks.append(part)
    raw = b"".join(chunks)
    assert raw, "Proxy disconnected without sending an HTTP response"
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def _post(
    port: int, path: str, body: bytes, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


# ===========================================================================
# PR #873 Findings — Credential-to-Vendor Isolation
# ===========================================================================


def test_873_codex_route_refuses_anthropic_bearer_before_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        body = json.dumps({"model": "gpt-5-codex", "input": "hi"}).encode()
        status, _, resp_body = _post(
            port,
            "/codex/responses",
            body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_KEY}",
            },
        )
    assert status == 400
    assert "credential_vendor_mismatch" in resp_body.decode()
    assert _SYNTH_ANTHROPIC_KEY not in resp_body.decode()
    assert len(upstream.requests) == 0


def test_873_absolute_url_refuses_anthropic_bearer_before_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        body = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        status, _, resp_body = _post(
            port,
            "https://api.openai.com/v1/chat/completions",
            body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_KEY}",
            },
        )
    assert status == 400
    assert "credential_vendor_mismatch" in resp_body.decode()
    assert len(upstream.requests) == 0


def test_873_duplicate_auth_headers_rejected_before_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        payload = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        raw_req = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"x-api-key: {_SYNTH_ANTHROPIC_KEY}\r\n"
            f"X-API-Key: {_SYNTH_OPENAI_KEY}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        status, _, resp_body = _send_raw_http(port, raw_req)
    assert status == 400
    assert "duplicate_credential_header" in resp_body.decode()
    assert len(upstream.requests) == 0


def test_873_google_query_key_rejected_on_non_google_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        payload = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        status, _, resp_body = _post(
            port,
            f"/v1/messages?key={_SYNTH_GOOGLE_KEY}",
            payload,
            {
                "Content-Type": "application/json",
                "x-api-key": _SYNTH_ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
            },
        )
    assert status == 400
    assert _SYNTH_GOOGLE_KEY not in resp_body.decode()
    assert len(upstream.requests) == 0


def test_873_google_oauth_ya29_rejected_not_routed_to_chatgpt() -> None:
    assert credential_vendor_hint(_SYNTH_GOOGLE_OAUTH) == "google"
    headers = {"Authorization": f"Bearer {_SYNTH_GOOGLE_OAUTH}"}
    assert _is_codex_oauth_authorization(headers) is False
    with pytest.raises(ValueError, match="google"):
        ProviderRouter().route("/v1/responses", headers)


def test_873_ordinary_vendor_mismatch_returns_http_400_not_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        payload = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        status, _, resp_body = _post(
            port,
            "/v1/chat/completions",
            payload,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_KEY}",
            },
        )
    assert status == 400
    assert "mismatch" in resp_body.decode().lower()
    assert len(upstream.requests) == 0


def test_873_placeholder_bearer_does_not_suppress_legacy_codex_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for sentinel in ("placeholder", "tokenpak", "custom-local"):
        assert (
            proxy_server._has_upstream_credential(
                {"Authorization": f"Bearer {sentinel}"},
                "https://chatgpt.com/backend-api/codex/responses",
                ignore_placeholders=True,
            )
            is False
        )
    # Live proxy path: with creds router off and placeholder bearer, Codex loader is called.
    upstream = _CapturedUpstream()
    codex_loader_calls: list[int] = []

    def _fake_codex_creds():
        codex_loader_calls.append(1)
        return ("injected-codex-jwt-token", "acct_test")

    monkeypatch.setattr(proxy_server, "_load_codex_credentials", _fake_codex_creds)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        payload = json.dumps({"model": "gpt-5-codex", "input": "hi"}).encode()
        status, _, _ = _post(
            port,
            "/codex/responses",
            payload,
            {
                "Content-Type": "application/json",
                "authorization": "Bearer placeholder",
            },
        )
    assert status == 200
    assert len(codex_loader_calls) == 1
    auth_headers = [
        (k, v) for k, v in upstream.requests[0]["headers"] if k.lower() == "authorization"
    ]
    assert len(auth_headers) == 1
    assert auth_headers[0][1] == "Bearer injected-codex-jwt-token"


# ===========================================================================
# PR #894 Findings — TokenPakGuard Canonical Precedence & Shim Parity
# ===========================================================================


def test_894_canonical_reservations_override_legacy_disabled_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "tokenpak_guard:\n  enabled: true\n  reservations_enabled: true\n", encoding="utf-8"
    )
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_file))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "0")

    assert serving_basis.explicitly_disabled() is False
    cfg = request_accounting._request_config()
    assert cfg.reservations_enabled is True


def test_894_canonical_provider_tokens_basis_captured_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenpak.core import config_loader

    # 1. Pure env override (TOKENPAK_GUARD_ACCOUNTING_BASIS without YAML accounting_basis)
    # MUST be honored even in a fresh process where config_loader has no cached state.
    cfg_env_only = tmp_path / "config_env_only.yaml"
    cfg_env_only.write_text(
        "tokenpak_guard:\n"
        "  enabled: true\n"
        "  reservations_enabled: true\n"
        "  rolling_caps:\n"
        "    enabled: true\n"
        "    per_agent:\n"
        "      max_cost_usd: 0\n"
        "    per_fleet:\n"
        "      max_cost_usd: 0\n"
        "      max_tokens_total: 1000000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_env_only))
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_ENABLED", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_ACCOUNTING_BASIS", "provider_tokens")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")

    intent = serving_basis.capture_serving_basis()
    assert intent.accounting_basis == "provider_tokens"

    # 2. Canonical TOKENPAK_GUARD_ENABLED=0 MUST be refused while provider_tokens is active.
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    with pytest.raises(ValueError, match="enabled guard and reservations"):
        serving_basis.check_environment(intent)
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")

    # 3. Pure YAML tokenpak_guard.accounting_basis without env override MUST be honored
    # even when startup cached config has no rolling caps.
    monkeypatch.setattr(config_loader, "_config", {})
    cfg_yaml_only = tmp_path / "config_yaml_only.yaml"
    cfg_yaml_only.write_text(
        "tokenpak_guard:\n"
        "  enabled: true\n"
        "  reservations_enabled: true\n"
        "  accounting_basis: provider_tokens\n"
        "  rolling_caps:\n"
        "    enabled: true\n"
        "    per_agent:\n"
        "      max_cost_usd: 0\n"
        "    per_fleet:\n"
        "      max_cost_usd: 0\n"
        "      max_tokens_total: 1000000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_yaml_only))
    monkeypatch.delenv("TOKENPAK_GUARD_ACCOUNTING_BASIS", raising=False)
    intent_yaml = serving_basis.capture_serving_basis()
    assert intent_yaml.accounting_basis == "provider_tokens"


def test_894_canonical_reservations_refuses_missing_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKENPAK_CONFIG", str(tmp_path / "does_not_exist.yaml"))
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")

    with pytest.raises(FileNotFoundError):
        request_accounting._request_config()


def test_894_malformed_canonical_enabled_bool_raises_not_disables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "treu")
    with pytest.raises(ValueError, match="TOKENPAK_GUARD_ENABLED"):
        guard_policy.load_config(raw_config={})


def test_894_spend_guard_shim_supports_dict_monkeypatch_and_patch_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig = tokenpak_guard.evaluate
    sentinel_a = object()
    sentinel_b = object()

    with monkeypatch.context() as mp:
        mp.setitem(vars(legacy_spend_guard), "evaluate", sentinel_a)
        assert legacy_spend_guard.evaluate is sentinel_a
        assert tokenpak_guard.evaluate is sentinel_a
    assert tokenpak_guard.evaluate is orig

    with patch.dict(legacy_spend_guard.__dict__, {"evaluate": sentinel_b}):
        assert legacy_spend_guard.evaluate is sentinel_b
        assert tokenpak_guard.evaluate is sentinel_b
    assert tokenpak_guard.evaluate is orig


def test_894_config_schema_validator_accepts_tokenpak_guard_section() -> None:
    is_valid, errors = validate_config_dict({"tokenpak_guard": {"enabled": True}})
    assert is_valid is True
    assert errors == []


# ===========================================================================
# PR #900 Findings — Byte-Exact Passthrough, Fail-Closed DLP & Headers
# ===========================================================================


def test_900_duplicate_content_encoding_rejected_before_dlp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream, dlp_mode="block") as (_ps, port, _up):
        inner = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": f"aws={_SYNTH_AWS_KEY}"}],
            }
        ).encode()
        gz = gzip.compress(inner)
        raw_req = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Authorization: Bearer {_SYNTH_ANTHROPIC_OAUTH}\r\n"
            f"anthropic-version: 2023-06-01\r\n"
            f"Content-Encoding: identity\r\n"
            f"Content-Encoding: gzip\r\n"
            f"Content-Length: {len(gz)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + gz
        status, _, _ = _send_raw_http(port, raw_req)
    assert status == 415
    assert len(upstream.requests) == 0


@pytest.mark.parametrize("mode", ["redact", "block"])
def test_900_escaped_json_secret_blocked_on_byte_exact_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream, dlp_mode=mode) as (_ps, port, _up):
        # Raw JSON containing \u0041 escape for 'A' in synthetic AWS key.
        raw_body = (
            '{"model":"claude-sonnet-4-6","max_tokens":32,'
            f'"messages":[{{"role":"user","content":"key={_SYNTH_AWS_ESCAPED}"}}]}}'
        ).encode("utf-8")
        status, _, _ = _post(
            port,
            "/v1/messages",
            raw_body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
    assert status == 403
    assert len(upstream.requests) == 0


def test_900_websocket_enforces_dlp_and_strips_proxy_auth_and_upgrade_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "local-ws-secret-token")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    upstream_calls: list[dict[str, Any]] = []

    class _FakeResp:
        status = 200

        def __init__(self) -> None:
            self._done = False

        def read(self, n: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return b"data: ok\n\n"

    class _FakeHTTPSConnection:
        def __init__(self, host: str, timeout: float = 10, context: Any = None) -> None:
            self.host = host

        def request(
            self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None
        ) -> None:
            upstream_calls.append(
                {"host": self.host, "path": path, "body": body, "headers": dict(headers or {})}
            )

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(ws_mod.http.client, "HTTPSConnection", _FakeHTTPSConnection)

    class _FakeWS:
        def __init__(self, payload: str, headers: dict[str, str]) -> None:
            self._payload = payload
            self.closed: list[tuple[int, str]] = []
            self.sent: list[str] = []
            self.request = type("Req", (), {"path": "/ws", "headers": headers})()

        async def recv(self) -> str:
            return self._payload

        async def send(self, msg: str) -> None:
            self.sent.append(msg)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed.append((code, reason))

    # 1. Secret blocked before upstream dispatch.
    ws_secret = _FakeWS(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": _SYNTH_AWS_KEY}],
            }
        ),
        {
            "Authorization": "Bearer local-ws-secret-token",
            "Sec-WebSocket-Key": "sample-ws-nonce",
        },
    )
    asyncio.run(ws_mod._ws_handler(ws_secret, lambda b: (b, 1, 1, 0)))
    assert ws_secret.closed and ws_secret.closed[0][0] == 1008
    assert len(upstream_calls) == 0

    # 2. Clean request strips proxy auth bearer and WebSocket upgrade headers.
    ws_clean = _FakeWS(
        json.dumps(
            {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hello"}]}
        ),
        {
            "Authorization": "Bearer local-ws-secret-token",
            "x-api-key": _SYNTH_ANTHROPIC_KEY,
            "Sec-WebSocket-Key": "sample-ws-nonce",
            "Sec-WebSocket-Version": "13",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Proxy-Authorization": "Basic c2VjcmV0",
        },
    )
    asyncio.run(ws_mod._ws_handler(ws_clean, lambda b: (b, 1, 1, 0)))
    assert len(upstream_calls) == 1
    fwd_lower = {k.lower(): v for k, v in upstream_calls[0]["headers"].items()}
    assert "authorization" not in fwd_lower
    assert "proxy-authorization" not in fwd_lower
    assert "sec-websocket-key" not in fwd_lower
    assert "upgrade" not in fwd_lower
    assert fwd_lower.get("x-api-key") == _SYNTH_ANTHROPIC_KEY


def test_900_anthropic_forward_all_strips_proxy_auth_cookie_and_connection_nominated() -> None:
    fwd = filter_anthropic_headers(
        {
            "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
            "anthropic-version": "2023-06-01",
            "Proxy-Authorization": "Basic dXNlcjpwYXNz",
            "Proxy-Connection": "keep-alive",
            "Cookie": "session=secret",
            "Keep-Alive": "timeout=5",
            "Trailer": "X-Trailer",
            "Connection": "keep-alive, X-Secret-Hop",
            "X-Secret-Hop": "must-strip",
            "X-Keep-Me": "allowed",
        },
        route="claude-code",
        client_has_auth=True,
    )
    lower = {k.lower(): v for k, v in fwd.items()}
    for forbidden in (
        "proxy-authorization",
        "proxy-connection",
        "cookie",
        "keep-alive",
        "trailer",
        "connection",
        "x-secret-hop",
    ):
        assert forbidden not in lower
    assert lower.get("x-keep-me") == "allowed"


def test_900_openai_upstream_overrides_independent_per_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TOKENPAK_UPSTREAM_OPENAI", raising=False)
    monkeypatch.delenv("TOKENPAK_UPSTREAM_OPENAI_CHAT", raising=False)
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI_RESPONSES", "https://responses.example.test")

    overrides = proxy_config.env_provider_upstream_overrides()
    router = ProviderRouter(custom_urls=overrides)
    chat_route = router.route(
        "/v1/chat/completions", {"Authorization": f"Bearer {_SYNTH_OPENAI_KEY}"}
    )
    resp_route = router.route("/v1/responses", {"Authorization": f"Bearer {_SYNTH_OPENAI_KEY}"})
    assert chat_route.full_url == "https://api.openai.com/v1/chat/completions"
    assert resp_route.full_url == "https://responses.example.test/v1/responses"

    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI_CHAT", "https://chat.example.test")
    overrides_both = proxy_config.env_provider_upstream_overrides()
    router_both = ProviderRouter(custom_urls=overrides_both)
    assert (
        router_both.route(
            "/v1/chat/completions", {"Authorization": f"Bearer {_SYNTH_OPENAI_KEY}"}
        ).full_url
        == "https://chat.example.test/v1/chat/completions"
    )
    assert (
        router_both.route(
            "/v1/responses", {"Authorization": f"Bearer {_SYNTH_OPENAI_KEY}"}
        ).full_url
        == "https://responses.example.test/v1/responses"
    )


def test_900_gzip_byte_exact_passes_durable_guard_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"tokenpak_guard:\n  enabled: true\n  reservations_enabled: true\n  audit_db_path: {tmp_path / 'guard.db'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_file))
    upstream = _CapturedUpstream()
    with _running_proxy(
        tmp_path, monkeypatch, upstream, guard_enabled=True, reservations_enabled=True
    ) as (_ps, port, _up):
        raw_json = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello durable gzip"}],
            }
        ).encode("utf-8")
        gz_bytes = gzip.compress(raw_json)
        status, _, _ = _post(
            port,
            "/v1/messages",
            gz_bytes,
            {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
    assert status == 200
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == gz_bytes
    assert upstream.requests[0]["headers_lower"].get("content-encoding") == "gzip"


def test_900_repeated_anthropic_beta_headers_preserved_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        payload = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        raw_req = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Authorization: Bearer {_SYNTH_ANTHROPIC_OAUTH}\r\n"
            f"anthropic-version: 2023-06-01\r\n"
            f"anthropic-beta: extended-cache-ttl-2025-04-11\r\n"
            f"anthropic-beta: oauth-2025-04-20\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        status, _, _ = _send_raw_http(port, raw_req)
    assert status == 200
    assert len(upstream.requests) == 1
    assert (
        upstream.requests[0]["headers_lower"].get("anthropic-beta")
        == "extended-cache-ttl-2025-04-11,oauth-2025-04-20"
    )


def test_900_session_marker_scrub_skipped_on_byte_exact_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        # Non-canonical spacing + literal "[TP-ECON " substring inside assistant message.
        raw_body = (
            b'{\n  "model" : "claude-sonnet-4-6",\n  "max_tokens": 32,\n'
            b'  "messages": [{"role": "assistant", "content": "Literal [TP-ECON prefix here"}]\n}\n'
        )
        status, _, _ = _post(
            port,
            "/v1/messages",
            raw_body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
        assert status == 200
        assert upstream.requests[0]["body"] == raw_body

        # Gzip version must also keep its exact compressed bytes and Content-Encoding.
        gz_body = gzip.compress(raw_body)
        status2, _, _ = _post(
            port,
            "/v1/messages",
            gz_body,
            {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
        assert status2 == 200
        assert upstream.requests[1]["body"] == gz_body
        assert upstream.requests[1]["headers_lower"].get("content-encoding") == "gzip"


def test_900_streaming_detection_parses_top_level_json_boolean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _CapturedUpstream()
    with _running_proxy(tmp_path, monkeypatch, upstream) as (ps, port, _up):
        pool_calls: list[str] = []
        orig_req = ps._connection_pool.request
        orig_str = ps._connection_pool.stream

        def _track_req(*args: Any, **kwargs: Any):
            pool_calls.append("request")
            return orig_req(*args, **kwargs)

        @contextmanager
        def _track_str(*args: Any, **kwargs: Any):
            pool_calls.append("stream")
            with orig_str(*args, **kwargs) as resp:
                yield resp

        monkeypatch.setattr(ps._connection_pool, "request", _track_req)
        monkeypatch.setattr(ps._connection_pool, "stream", _track_str)

        # 1. Spaced `"stream" : true` must select streaming (SSE) path.
        upstream.sse_mode = True
        raw_stream = (
            b'{"model":"claude-sonnet-4-6","max_tokens":16,"stream" : true,'
            b'"messages":[{"role":"user","content":"hi"}]}'
        )
        status1, headers1, _ = _post(
            port,
            "/v1/messages",
            raw_stream,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
        assert status1 == 200
        assert pool_calls[-1] == "stream"
        assert "text/event-stream" in headers1.get("content-type", "")
        assert upstream.requests[0]["body"] == raw_stream

        # 2. Nested JSON object `"stream":true` with top-level `"stream":false` must NOT select SSE.
        upstream.sse_mode = False
        raw_non_stream = (
            b'{"model":"claude-sonnet-4-6","max_tokens":16,"stream":false,'
            b'"metadata":{"stream":true},'
            b'"messages":[{"role":"user","content":"hi"}]}'
        )
        status2, headers2, _ = _post(
            port,
            "/v1/messages",
            raw_non_stream,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
        assert status2 == 200
        assert pool_calls[-1] == "request"
        assert "application/json" in headers2.get("content-type", "")
        assert upstream.requests[1]["body"] == raw_non_stream


def test_fu2_codex_908_followups_yaml_bools_precedence_and_ws_raw_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover Codex #908 review items: YAML strict bools, flat-vs-nested precedence, WS raw_items & Connection."""
    # 1. Malformed YAML bools on dollar_cap / rolling_caps MUST raise ValueError.
    with pytest.raises(ValueError, match="rolling_caps_enabled"):
        guard_policy.load_config(raw_config={"tokenpak_guard": {"rolling_caps_enabled": "treu"}})
    with pytest.raises(ValueError, match="rolling_caps_enabled"):
        guard_policy.load_config(
            raw_config={"tokenpak_guard": {"rolling_caps": {"enabled": "treu"}}}
        )
    with pytest.raises(ValueError, match="dollar_cap_enabled_by_default"):
        guard_policy.load_config(
            raw_config={"tokenpak_guard": {"dollar_cap_enabled_by_default": "treu"}}
        )

    # 2. Canonical flat tokenpak_guard setting MUST beat legacy nested spend_guard.rolling_caps.
    cfg = guard_policy.load_config(
        raw_config={
            "spend_guard": {"rolling_caps": {"per_agent": {"max_cost_usd": 5.0}}},
            "tokenpak_guard": {"rolling_caps_per_agent_max_cost_usd": 42.0},
        }
    )
    assert cfg.rolling_caps_per_agent_max_cost_usd == 42.0

    # 3. WebSocket raw_items() duplicate auth rejection + Connection-nominated stripping.
    class _RawHeaders:
        def raw_items(self):
            return [
                ("x-api-key", _SYNTH_ANTHROPIC_KEY),
                ("X-API-Key", _SYNTH_OPENAI_KEY),
            ]

    class _FakeWS:
        def __init__(self, headers):
            self.closed: list[tuple[int, str]] = []
            self.request = type("Req", (), {"path": "/ws", "headers": headers})()

        async def recv(self) -> str:
            return json.dumps(
                {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]}
            )

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed.append((code, reason))

    ws_dup = _FakeWS(_RawHeaders())
    asyncio.run(ws_mod._ws_handler(ws_dup, lambda b: (b, 1, 1, 0)))
    assert ws_dup.closed and ws_dup.closed[0][0] == 1008

    # Connection-nominated custom header stripped before upstream forwarding.
    cleaned = ws_mod._strip_ws_handshake_and_proxy_headers(
        [
            ("Connection", "Upgrade, X-Hop-Secret"),
            ("X-Hop-Secret", "drop-me"),
            ("x-api-key", _SYNTH_ANTHROPIC_KEY),
        ]
    )
    cleaned_names = {k.lower() for k, _ in cleaned}
    assert "x-hop-secret" not in cleaned_names
    assert "x-api-key" in cleaned_names


def test_fu2_claude_908_followups_forecast_decoration_dup_json_and_semicolon_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover Claude #908 items: skip forecast decoration on byte-exact, dup JSON keys, ; query."""
    from tokenpak.proxy.url_credentials import credential_vendor_mismatch
    from tokenpak.security.dlp import DLPScanner

    # 1. Semicolon-separated query credential mismatch must be caught.
    err = credential_vendor_mismatch(
        {"x-api-key": _SYNTH_ANTHROPIC_KEY},
        "anthropic",
        target_url=f"https://api.anthropic.com/v1/messages?x=1;key={_SYNTH_GOOGLE_KEY}",
    )
    assert err is not None and "google" in err.lower()

    # 2. Duplicate JSON keys: escaped secret in earlier duplicate key must still be caught.
    dup_json = (
        '{"model":"claude-sonnet-4-6","messages":['
        f'{{"role":"user","content":"{_SYNTH_AWS_ESCAPED}","content":"benign"}}'
        "]}"
    )
    assert len(DLPScanner().scan_request_text(dup_json)) >= 1

    # 3. With TOKENPAK_SESSION_FORECAST_INJECTION=1, byte-exact OAuth reply MUST NOT
    # be decorated with [TP-ECON] since the next turn skips stripping on byte-exact routes.
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "1")
    upstream = _CapturedUpstream()
    called: list[int] = []

    def _spy_decorate(body: bytes, *args: Any, **kwargs: Any) -> bytes:
        called.append(1)
        return body + b"[TP-ECON marker]"

    import tokenpak.proxy.session_forecast_injection as sfi

    monkeypatch.setattr(sfi, "maybe_decorate_response", _spy_decorate)
    with _running_proxy(tmp_path, monkeypatch, upstream) as (_ps, port, _up):
        raw_body = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        status, _, resp_body = _post(
            port,
            "/v1/messages",
            raw_body,
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
                "x-claude-code-session-id": "sess-byte-exact-1",
            },
        )
    assert status == 200
    assert called == []
    assert b"[TP-ECON" not in resp_body


def test_fu2_codex_round2_908_precedence_ws_auth_semicolon_import_error_and_gzip_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover Codex round-2 #908 items: config_loader precedence, WS proxy auth, ; redaction, DLP ImportError, custom-host beta, gzip provider_tokens."""
    import builtins

    from tokenpak.core import config_loader
    from tokenpak.proxy.url_credentials import has_google_key, take_google_key, without_credentials

    # 1. Production config_loader.guard_settings() + request_accounting._request_config():
    # canonical flat tokenpak_guard.* MUST beat legacy nested spend_guard.rolling_caps.*.
    cfg_prec = tmp_path / "prec.yaml"
    cfg_prec.write_text(
        "spend_guard:\n"
        "  rolling_caps:\n"
        "    enabled: false\n"
        "    per_agent:\n"
        "      max_cost_usd: 5\n"
        "tokenpak_guard:\n"
        "  enabled: true\n"
        "  reservations_enabled: true\n"
        "  rolling_caps_enabled: true\n"
        "  rolling_caps_per_agent_max_cost_usd: 42\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_prec"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_prec))
    for k in (
        "TOKENPAK_GUARD_ENABLED",
        "TOKENPAK_SPEND_GUARD_ENABLED",
        "TOKENPAK_GUARD_RESERVATIONS_ENABLED",
        "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED",
        "TOKENPAK_GUARD_ROLLING_CAPS_ENABLED",
        "TOKENPAK_SPEND_GUARD_ROLLING_CAPS_ENABLED",
    ):
        monkeypatch.delenv(k, raising=False)
    acct_cfg = request_accounting._request_config()
    assert acct_cfg.rolling_caps_enabled is True
    assert acct_cfg.rolling_caps_per_agent_max_cost_usd == 42.0

    # Same-section conflicting flat vs nested spellings MUST agree between
    # direct policy.load_config() and config_loader.guard_settings() (nested wins).
    same_sec = {
        "tokenpak_guard": {
            "rolling_caps_enabled": True,
            "rolling_caps": {"enabled": False},
        }
    }
    assert guard_policy.load_config(raw_config=same_sec).rolling_caps_enabled is False
    assert config_loader.guard_settings(same_sec)["rolling_caps_enabled"] is False

    # Mixed multi-section rolling_caps MUST also agree between direct policy.load_config()
    # and config_loader.guard_settings(): earlier nested switch/window is ignored when
    # a later section defines a rolling_caps block.
    mixed_sec = {
        "spend_guard": {
            "rolling_caps_enabled": True,
            "rolling_caps": {"enabled": False},
        },
        "tokenpak_guard": {
            "rolling_caps": {"window_seconds": 7200},
        },
    }
    mixed_cfg = guard_policy.load_config(raw_config=mixed_sec)
    mixed_loader = config_loader.guard_settings(mixed_sec)
    assert mixed_cfg.rolling_caps_enabled is True
    assert mixed_loader["rolling_caps_enabled"] is True
    assert mixed_cfg.rolling_caps_window_seconds == 7200
    assert mixed_loader["rolling_caps_window_seconds"] == 7200

    # 2. WebSocket proxy-auth stripping uses shared _is_proxy_credential predicate across
    # bare, nested-Bearer, and mixed-Authorization forms.
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "local-ws-secret-token")
    for auth_lines in (
        [("Authorization", "local-ws-secret-token")],
        [("Authorization", "Bearer Bearer local-ws-secret-token")],
        [
            ("Authorization", "Bearer provider-key"),
            ("Authorization", "Bearer local-ws-secret-token"),
        ],
    ):
        cleaned = ws_mod._strip_ws_handshake_and_proxy_headers(
            [*auth_lines, ("x-api-key", _SYNTH_ANTHROPIC_KEY)]
        )
        names = {k.lower() for k, _ in cleaned}
        assert "authorization" not in names
        assert "x-api-key" in names

    # 3. Semicolon query extraction and redaction in url_credentials.py.
    semi_url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent"
        f"?x=1;key={_SYNTH_GOOGLE_KEY}&y=2"
    )
    assert has_google_key(semi_url) is True
    stripped_url, extracted_key = take_google_key(semi_url)
    assert extracted_key == _SYNTH_GOOGLE_KEY
    assert _SYNTH_GOOGLE_KEY not in stripped_url
    redacted_url = without_credentials(semi_url)
    assert _SYNTH_GOOGLE_KEY not in redacted_url
    assert "key=REDACTED" in redacted_url
    # Preserve unrelated semicolon-delimited query values (e.g. Google $alt=json;enum-encoding=int).
    g_base = "https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent"
    alt_url_after = f"{g_base}?$alt=json;enum-encoding=int&key={_SYNTH_GOOGLE_KEY}"
    alt_stripped_after, alt_key_after = take_google_key(alt_url_after)
    assert alt_key_after == _SYNTH_GOOGLE_KEY
    assert alt_stripped_after == f"{g_base}?$alt=json;enum-encoding=int"
    alt_url_before = f"{g_base}?key={_SYNTH_GOOGLE_KEY}&$alt=json;enum-encoding=int"
    alt_stripped_before, alt_key_before = take_google_key(alt_url_before)
    assert alt_key_before == _SYNTH_GOOGLE_KEY
    assert alt_stripped_before == f"{g_base}?$alt=json;enum-encoding=int"

    # 4. Scanner ImportError fails closed on BOTH HTTP and WebSocket (0 upstream sends).
    real_import = builtins.__import__

    def _fail_dlp_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "tokenpak.security.dlp" or (
            name == "tokenpak.security" and fromlist and "dlp" in fromlist
        ):
            raise ImportError("simulated dlp unavailable")
        return real_import(name, globals, locals, fromlist, level)

    upstream_imp = _CapturedUpstream()
    with _running_proxy(tmp_path / "imp", monkeypatch, upstream_imp, dlp_mode="block") as (
        _ps,
        port,
        _up,
    ):
        with monkeypatch.context() as mp:
            mp.setattr(builtins, "__import__", _fail_dlp_import)
            body = json.dumps(
                {
                    "model": "claude-sonnet-4-6",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode()
            status_imp, _, _ = _post(
                port,
                "/v1/messages",
                body,
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                    "anthropic-version": "2023-06-01",
                },
            )
            assert status_imp in (403, 503)
            assert len(upstream_imp.requests) == 0

            ws_upstream_calls: list[dict[str, Any]] = []

            class _SpyWSHTTPSConnection:
                def __init__(self, host: str, timeout: float = 10, context: Any = None) -> None:
                    self.host = host

                def request(self, method: str, path: str, body: bytes = b"", headers=None) -> None:
                    ws_upstream_calls.append({"host": self.host, "path": path})

            mp.setattr(ws_mod.http.client, "HTTPSConnection", _SpyWSHTTPSConnection)

            class _FakeWSImp:
                def __init__(self) -> None:
                    self.closed: list[tuple[int, str]] = []
                    self.request = type(
                        "Req",
                        (),
                        {
                            "path": "/ws",
                            "headers": {"x-api-key": _SYNTH_ANTHROPIC_KEY},
                        },
                    )()

                async def recv(self) -> str:
                    return body.decode()

                async def close(self, code: int = 1000, reason: str = "") -> None:
                    self.closed.append((code, reason))

            ws_imp = _FakeWSImp()
            asyncio.run(ws_mod._ws_handler(ws_imp, lambda b: (b, 1, 1, 0)))
            assert ws_imp.closed and ws_imp.closed[0][0] == 1008
            assert "dlp" in ws_imp.closed[0][1].lower()
            assert ws_upstream_calls == []

    # 5. Custom-host repeated anthropic-beta headers preserved in exact order.
    upstream_beta = _CapturedUpstream()
    with _running_proxy(tmp_path / "beta", monkeypatch, upstream_beta) as (ps, port, _up):
        ps.router = ProviderRouter(custom_urls={"anthropic": "https://custom-anth.example.test"})
        payload = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        raw_req = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Authorization: Bearer {_SYNTH_ANTHROPIC_OAUTH}\r\n"
            f"anthropic-version: 2023-06-01\r\n"
            f"anthropic-beta: extended-cache-ttl-2025-04-11\r\n"
            f"anthropic-beta: oauth-2025-04-20\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        status_b, _, _ = _send_raw_http(port, raw_req)
    assert status_b == 200
    assert (
        upstream_beta.requests[0]["headers_lower"].get("anthropic-beta")
        == "extended-cache-ttl-2025-04-11,oauth-2025-04-20"
    )

    # 6. Gzip byte-exact durable guard admission under provider_tokens accounting basis.
    cfg_tok = tmp_path / "tok.yaml"
    cfg_tok.write_text(
        f"tokenpak_guard:\n"
        f"  enabled: true\n"
        f"  reservations_enabled: true\n"
        f"  accounting_basis: provider_tokens\n"
        f"  audit_db_path: {tmp_path / 'tok_guard.db'}\n"
        f"  rolling_caps:\n"
        f"    enabled: true\n"
        f"    per_agent:\n"
        f"      max_cost_usd: 0\n"
        f"    per_fleet:\n"
        f"      max_cost_usd: 0\n"
        f"      max_tokens_total: 5000000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_tok))
    monkeypatch.setenv("TOKENPAK_GUARD_ACCOUNTING_BASIS", "provider_tokens")
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS", raising=False)
    upstream_tok = _CapturedUpstream()
    with _running_proxy(
        tmp_path / "tok", monkeypatch, upstream_tok, guard_enabled=True, reservations_enabled=True
    ) as (ps_tok, port, _up):
        ps_tok.router = ProviderRouter(custom_urls={"anthropic": "https://api.anthropic.com"})
        raw_json = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello gzip provider tokens"}],
            }
        ).encode("utf-8")
        gz_bytes = gzip.compress(raw_json)
        status_t, _, _ = _post(
            port,
            "/v1/messages",
            gz_bytes,
            {
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Authorization": f"Bearer {_SYNTH_ANTHROPIC_OAUTH}",
                "anthropic-version": "2023-06-01",
            },
        )
    assert status_t == 200
    assert len(upstream_tok.requests) == 1
    assert upstream_tok.requests[0]["body"] == gz_bytes
    assert upstream_tok.requests[0]["headers_lower"].get("content-encoding") == "gzip"
