# SPDX-License-Identifier: Apache-2.0
"""PR-0.3 regression suite: byte-exact invariant, fail-closed DLP, headers & upstreams.

Covers:
1. Bit-for-bit outbound == inbound bytes for:
   - Anthropic subscription OAuth (with or without ``X-Claude-Code-Session-Id``),
   - Claude Code even when ``VAULT_INJECTION_ENABLED`` and ``request_hook`` are active,
   - Transparent compilation mode (bypassing capsule/hook/cache-marker mutations),
   - Compressed (gzip) byte-exact requests preserving raw bytes + ``Content-Encoding``,
   - WebSocket ``/ws`` handler on byte-exact requests.
2. Claude 1-hour prompt-cache survival: ``tokenpak claude`` traffic forwards
   ``anthropic-beta`` byte-for-byte, keeps ``cache_control`` markers and block-form
   ``system`` content unchanged, and on turn 2 the response shows
   ``usage.cache_creation.ephemeral_1h_input_tokens > 0``.
3. Fail-closed DLP:
   - ``redact`` mode on byte-exact routes returns HTTP 403 with recovery instructions
     (0 upstream dispatches), never mutating the body.
   - Scanner exceptions fail CLOSED (HTTP 403, 0 upstream dispatches) in ``redact``
     and ``block`` modes, while ``warn`` mode continues to fail open.
4. Anthropic header forwarding (``anthropic-*`` & ``x-claude-code-*`` prefixes,
   internal-namespace stripping, and dropped-header name logging without values).
5. Explicit ``TOKENPAK_UPSTREAM_*`` overrides honored on HTTP and gateway mirrors
   (``openrouter`` / ``litellm`` / ``vercel-ai-gateway``) never auto-activated.
"""

from __future__ import annotations

import asyncio
import gzip
import http.client
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Iterator

import pytest

from tokenpak.proxy import config as proxy_config
from tokenpak.proxy.headers import filter_anthropic_headers, forward_headers
from tokenpak.proxy.passthrough import LEGACY_HEADER_ALLOWLIST
from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_SDK
from tokenpak.proxy.route_policy import get_policy, is_byte_exact_request
from tokenpak.proxy.url_credentials import classify_connection_class, is_anthropic_oauth_headers


class _RecordingAnthropicUpstream(BaseHTTPRequestHandler):
    """Stateful mock Anthropic upstream that records raw headers and body bytes.

    Simulates Anthropic 1h prompt-cache creation: returns
    ``usage.cache_creation.ephemeral_1h_input_tokens > 0`` ONLY when
    ``anthropic-beta`` contains ``extended-cache-ttl-2025-04-11`` AND the
    request carries block-form ``system`` with ``cache_control.ttl == "1h"``.
    Otherwise falls back to 5m-only creation.
    """

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length else b""
        raw_headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.records.append(  # type: ignore[attr-defined]
            {
                "method": self.command,
                "path": self.path,
                "headers": raw_headers,
                "body": raw_body,
            }
        )

        decoded = raw_body
        if raw_headers.get("content-encoding", "").lower() == "gzip":
            decoded = gzip.decompress(raw_body)
        try:
            parsed = json.loads(decoded.decode("utf-8"))
        except Exception:
            parsed = {}

        beta = raw_headers.get("anthropic-beta", "")
        system = parsed.get("system")
        has_1h_block = isinstance(system, list) and any(
            isinstance(block, dict)
            and isinstance(block.get("cache_control"), dict)
            and block["cache_control"].get("ttl") == "1h"
            for block in system
        )
        turn_index = len(self.server.records)  # type: ignore[attr-defined]
        if "extended-cache-ttl-2025-04-11" in beta and has_1h_block:
            cache_creation = {
                "ephemeral_1h_input_tokens": 1200 if turn_index >= 2 else 900,
                "ephemeral_5m_input_tokens": 0,
            }
            cache_creation_total = cache_creation["ephemeral_1h_input_tokens"]
        else:
            cache_creation = {
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 900,
            }
            cache_creation_total = 900

        payload = json.dumps(
            {
                "id": f"msg_turn_{turn_index}",
                "type": "message",
                "role": "assistant",
                "model": parsed.get("model", "claude-sonnet-4-6"),
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 150,
                    "output_tokens": 12,
                    "cache_creation_input_tokens": cache_creation_total,
                    "cache_read_input_tokens": 900 if turn_index >= 2 else 0,
                    "cache_creation": cache_creation,
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def upstream() -> Iterator[HTTPServer]:
    server = HTTPServer(("127.0.0.1", 0), _RecordingAnthropicUpstream)
    server.records = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _proxy_instance(
    tmp_path,
    monkeypatch,
    upstream_server: HTTPServer,
    *,
    dlp_mode: str | None = None,
    compilation_mode: str = "hybrid",
    request_hook: Any = None,
    use_env_upstream: bool = False,
):
    from tokenpak.proxy import cache_invalidator, circuit_breaker, degradation, router
    from tokenpak.proxy import server as server_module
    from tokenpak.proxy.monitor import Monitor

    for env_key in (
        "TOKENPAK_DLP_MODE",
        "TOKENPAK_DLP_ENABLED",
        "TOKENPAK_UPSTREAM_ANTHROPIC_MESSAGES",
        "TOKENPAK_UPSTREAM_ANTHROPIC",
        "TOKENPAK_CREDS_ROUTER_ENABLED",
        "TOKENPAK_PROXY_AUTH_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setattr(degradation, "_tracker", degradation.DegradationTracker())
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr(
        circuit_breaker, "_rl_registry", circuit_breaker.RateLimitCircuitBreakerRegistry()
    )
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    monkeypatch.setenv("TOKENPAK_DB", str(db))
    monkeypatch.setitem(vars(proxy_config), "MONITOR_DB", str(db))
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setattr(cache_invalidator, "_SESSION_CACHE", None)

    if dlp_mode is None:
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp_mode)

    target_base = f"http://127.0.0.1:{upstream_server.server_port}"
    if use_env_upstream:
        monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC_MESSAGES", target_base)
    else:
        monkeypatch.setitem(router.PROVIDER_URLS, "anthropic", target_base)

    http_server_type = server_module._ThreadedHTTPServer
    monkeypatch.setattr(
        server_module,
        "_ThreadedHTTPServer",
        lambda address, handler: http_server_type((address[0], 0), handler),
    )

    proxy = server_module.ProxyServer(
        host="127.0.0.1",
        port=0,
        compilation_mode=compilation_mode,
        request_hook=request_hook,
    )
    if not use_env_upstream:
        proxy._intercept_hosts = set(router.INTERCEPT_HOSTS) | {"127.0.0.1"}
    proxy.start(blocking=False)
    try:
        assert proxy._server is not None
        yield int(proxy._server.server_address[1]), proxy, db
    finally:
        proxy.stop()


def _post(
    port: int,
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def _synthetic_secret() -> str:
    # Constructed at runtime so no key-shaped literal appears in source.
    return "AKIA" + "Q3EXAMPLE7KEYZ2W"


def _synthetic_anthropic_oauth_bearer() -> str:
    # Constructed at runtime to avoid static secret scanner false positives.
    return "Bearer " + "sk-ant-" + "oat01-example-session-value-0001"


# ---------------------------------------------------------------------------
# 1. Pure helpers: credential classification & byte-exact policy
# ---------------------------------------------------------------------------


def test_anthropic_oauth_and_connection_classification() -> None:
    oauth = _synthetic_anthropic_oauth_bearer()
    assert is_anthropic_oauth_headers({"Authorization": oauth}) is True
    assert classify_connection_class({"Authorization": oauth}) == "subscription"

    # Generic Bearer on Anthropic /v1/messages without x-api-key -> OAuth subscription
    assert (
        is_anthropic_oauth_headers(
            {"Authorization": "Bearer opaque-session-credential-12345"},
            "https://api.anthropic.com/v1/messages",
        )
        is True
    )
    # Static x-api-key is API, not OAuth
    assert (
        is_anthropic_oauth_headers(
            {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"},
            "https://api.anthropic.com/v1/messages",
        )
        is False
    )
    assert (
        classify_connection_class(
            {"x-api-key": "example-api-cred"},
            "https://api.anthropic.com/v1/messages",
        )
        == "api"
    )
    # Claude Code route policy disables vault injection (no byte_splice contradiction)
    assert get_policy(ROUTE_CLAUDE_CODE)["vault_injection"] == "disabled"
    assert (
        is_byte_exact_request(
            route=ROUTE_SDK,
            headers={"Authorization": oauth},
            target_url="https://api.anthropic.com/v1/messages",
        )
        is True
    )
    assert (
        is_byte_exact_request(
            route=ROUTE_SDK,
            headers={"x-api-key": "example-api-cred"},
            target_url="https://api.anthropic.com/v1/messages",
            compilation_mode="transparent",
        )
        is True
    )


# ---------------------------------------------------------------------------
# 2. Byte-exact preservation: OAuth, Claude Code, transparent mode, gzip, WS
# ---------------------------------------------------------------------------


def test_anthropic_oauth_without_session_header_is_bit_for_bit_exact(
    tmp_path, monkeypatch, upstream
) -> None:
    """Anthropic OAuth must stay byte-exact even WITHOUT X-Claude-Code-Session-Id."""
    hook_calls: list[bytes] = []

    def mutating_hook(body: bytes, model: str, trace: Any):
        hook_calls.append(body)
        return b'{"mutated":true}', 10, 20, 0

    # Non-canonical spacing and key order prove zero JSON re-serialization.
    inbound = (
        b'{\n  "model" : "claude-sonnet-4-6",\n  "max_tokens":  64,\n'
        b'  "system": [{"type": "text", "text": "Keep me exact.", '
        b'"cache_control": {"type": "ephemeral", "ttl": "1h"}}],\n'
        b'  "messages": [{"role": "user", "content": "hello"}]\n}\n'
    )
    headers = {
        "Content-Type": "application/json",
        "Authorization": _synthetic_anthropic_oauth_bearer(),
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "prompt-caching-2024-07-31,extended-cache-ttl-2025-04-11",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream, request_hook=mutating_hook) as (
        port,
        _,
        _,
    ):
        status, _, _ = _post(port, "/v1/messages", inbound, headers)

    assert status == 200
    assert hook_calls == []
    assert len(upstream.records) == 1
    assert upstream.records[0]["body"] == inbound


def test_transparent_mode_bypasses_all_mutating_hooks_and_cache_stamps(
    tmp_path, monkeypatch, upstream
) -> None:
    hook_calls: list[bytes] = []

    def mutating_hook(body: bytes, model: str, trace: Any):
        hook_calls.append(body)
        return b'{"mutated":true}', 10, 20, 0

    inbound = (
        b'{  "model": "claude-sonnet-4-6", "max_tokens": 32, '
        b'"messages": [{"role": "user", "content": "transparent check"}]  }'
    )
    headers = {
        "Content-Type": "application/json",
        "x-api-key": "example-api-cred",
        "anthropic-version": "2023-06-01",
    }
    with _proxy_instance(
        tmp_path,
        monkeypatch,
        upstream,
        compilation_mode="transparent",
        request_hook=mutating_hook,
    ) as (port, _, _):
        status, _, _ = _post(port, "/v1/messages", inbound, headers)

    assert status == 200
    assert hook_calls == []
    assert upstream.records[0]["body"] == inbound


def test_byte_exact_gzip_request_preserves_raw_encoded_bytes_and_header(
    tmp_path, monkeypatch, upstream
) -> None:
    raw_json = (
        b'{"model":"claude-sonnet-4-6","max_tokens":32,'
        b'"messages":[{"role":"user","content":"gzip exact"}]}'
    )
    gz_bytes = gzip.compress(raw_json)
    headers = {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Authorization": _synthetic_anthropic_oauth_bearer(),
        "anthropic-version": "2023-06-01",
        "X-Claude-Code-Session-Id": "cc-gzip-1",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream) as (port, _, _):
        status, _, _ = _post(port, "/v1/messages", gz_bytes, headers)

    assert status == 200
    assert upstream.records[0]["body"] == gz_bytes
    assert upstream.records[0]["headers"].get("content-encoding") == "gzip"


def test_websocket_byte_exact_skips_reserialization_and_compaction(monkeypatch) -> None:
    from tokenpak.proxy import websocket as ws_mod

    sent_upstream: dict[str, Any] = {}
    compact_calls: list[bytes] = []

    class _FakeResp:
        status = 200

        def __init__(self) -> None:
            self._chunks = [b"data: {}\n\n", b""]

        def read(self, _n: int = 4096) -> bytes:
            return self._chunks.pop(0)

    class _FakeConn:
        def __init__(self, host: str, timeout: int, context: Any) -> None:
            sent_upstream["host"] = host

        def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
            sent_upstream["body"] = body
            sent_upstream["headers"] = headers

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(ws_mod.http.client, "HTTPSConnection", _FakeConn)

    raw_payload = (
        '{\n  "model" : "claude-sonnet-4-6",\n  "max_tokens": 16,\n'
        '  "messages": [{"role": "user", "content": "ws exact"}]\n}'
    )

    class _FakeWS:
        def __init__(self) -> None:
            self.request = type(
                "Req",
                (),
                {
                    "path": "/ws",
                    "headers": {
                        "Authorization": _synthetic_anthropic_oauth_bearer(),
                        "anthropic-beta": "prompt-caching-2024-07-31,extended-cache-ttl-2025-04-11",
                        "x-claude-code-custom": "keep-me",
                        "x-tokenpak-internal": "strip-me",
                    },
                },
            )()
            self.sent: list[str] = []
            self.closed: tuple[int, str] | None = None

        async def recv(self) -> str:
            return raw_payload

        async def send(self, text: str) -> None:
            self.sent.append(text)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed = (code, reason)

    def _compact(data: bytes) -> tuple[bytes, int, int, int]:
        compact_calls.append(data)
        return b'{"compacted":true}', 1, 2, 0

    ws = _FakeWS()
    asyncio.run(ws_mod._ws_handler(ws, _compact))

    assert ws.closed == (1000, "Done")
    assert compact_calls == []
    assert sent_upstream["body"] == raw_payload.encode("utf-8")
    lower_fwd = {k.lower(): v for k, v in sent_upstream["headers"].items()}
    assert lower_fwd["anthropic-beta"] == "prompt-caching-2024-07-31,extended-cache-ttl-2025-04-11"
    assert lower_fwd["x-claude-code-custom"] == "keep-me"
    assert "x-tokenpak-internal" not in lower_fwd


# ---------------------------------------------------------------------------
# 3. Required Claude 1h prompt-cache survival test
# ---------------------------------------------------------------------------


def test_claude_traffic_preserves_anthropic_beta_cache_control_and_1h_cache_on_turn_2(
    tmp_path, monkeypatch, upstream
) -> None:
    """tokenpak claude traffic forwards anthropic-beta byte-for-byte, keeps
    cache_control markers and block-form system content unchanged, and on the
    second turn returns usage.cache_creation.ephemeral_1h_input_tokens > 0.
    """
    beta_value = (
        "claude-code-20250219,prompt-caching-2024-07-31,"
        "extended-cache-ttl-2025-04-11,interleaved-thinking-2025-05-14"
    )
    system_blocks = [
        {
            "type": "text",
            "text": "You are Claude Code.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        },
        {
            "type": "text",
            "text": "Project rules block.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        },
    ]

    def _turn_body(user_text: str) -> bytes:
        return json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 128,
                "system": system_blocks,
                "messages": [{"role": "user", "content": user_text}],
            },
            indent=2,
        ).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Authorization": _synthetic_anthropic_oauth_bearer(),
        "anthropic-version": "2023-06-01",
        "anthropic-beta": beta_value,
        "X-Claude-Code-Session-Id": "claude-1h-cache-sess",
        "x-claude-code-trace": "trace-abc",
        "x-tokenpak-managed": "1",
    }

    turn1_body = _turn_body("Turn 1: read the workspace")
    turn2_body = _turn_body("Turn 2: follow up with 1h cache")

    with _proxy_instance(tmp_path, monkeypatch, upstream) as (port, _, db_path):
        st1, _, _ = _post(port, "/v1/messages", turn1_body, headers)
        st2, _, resp2_raw = _post(port, "/v1/messages", turn2_body, headers)

    assert (st1, st2) == (200, 200)
    assert len(upstream.records) == 2

    for idx, expected_body in enumerate((turn1_body, turn2_body)):
        rec = upstream.records[idx]
        # anthropic-beta forwarded byte-for-byte
        assert rec["headers"]["anthropic-beta"] == beta_value
        # x-claude-code-* forwarded, internal x-tokenpak-* stripped
        assert rec["headers"]["x-claude-code-trace"] == "trace-abc"
        assert "x-tokenpak-managed" not in rec["headers"]
        # Exact body bytes preserved: block-form system and cache_control unchanged
        assert rec["body"] == expected_body
        parsed = json.loads(rec["body"].decode("utf-8"))
        assert parsed["system"] == system_blocks

    # Second turn response proves 1h cache creation succeeded!
    resp2 = json.loads(resp2_raw.decode("utf-8"))
    assert resp2["usage"]["cache_creation"]["ephemeral_1h_input_tokens"] > 0

    # Proxy telemetry also recorded 1h cache tokens read-only in monitor.db.
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT cache_creation_ephemeral_1h_tokens FROM requests ORDER BY id"
        ).fetchall()
    assert rows and rows[-1][0] > 0


# ---------------------------------------------------------------------------
# 4. Fail-closed DLP & HTTP 403 on byte-exact routes in redact mode
# ---------------------------------------------------------------------------


def test_dlp_redact_on_byte_exact_route_returns_403_with_recovery_and_zero_upstream(
    tmp_path, monkeypatch, upstream
) -> None:
    secret = _synthetic_secret()
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": f"deploy using {secret}"}],
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": _synthetic_anthropic_oauth_bearer(),
        "anthropic-version": "2023-06-01",
        "X-Claude-Code-Session-Id": "cc-dlp-byte-exact",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream, dlp_mode="redact") as (port, _, _):
        status, _, resp_body = _post(port, "/v1/messages", body, headers)

    assert status == 403
    assert upstream.records == []
    assert secret.encode() not in resp_body
    err = json.loads(resp_body)["error"]
    assert err["type"] == "dlp_block_byte_exact"
    assert "aws-access-key" in err["rule_ids"]
    assert {"rewind", "new_session", "change_mode"} <= set(err["recovery"])


@pytest.mark.parametrize("mode", ["redact", "block"])
def test_dlp_scanner_exception_fails_closed_in_redact_and_block_modes(
    tmp_path, monkeypatch, upstream, mode: str
) -> None:
    from tokenpak.security.dlp import DLPScanner

    def _boom(self, text: str):
        raise RuntimeError("simulated scanner crash")

    monkeypatch.setattr(DLPScanner, "scan", _boom)
    monkeypatch.setattr(DLPScanner, "_redact_request_text", _boom)

    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "normal prompt"}],
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-api-key": "example-api-cred",
        "anthropic-version": "2023-06-01",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream, dlp_mode=mode) as (port, _, _):
        status, _, resp_body = _post(port, "/v1/messages", body, headers)

    assert status == 403
    assert upstream.records == []
    assert json.loads(resp_body)["error"]["type"] == "dlp_scan_error"


def test_dlp_scanner_exception_fails_open_in_warn_mode(tmp_path, monkeypatch, upstream) -> None:
    from tokenpak.security.dlp import DLPScanner

    def _boom(self, text: str):
        raise RuntimeError("simulated scanner crash")

    monkeypatch.setattr(DLPScanner, "scan", _boom)

    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "normal prompt"}],
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-api-key": "example-api-cred",
        "anthropic-version": "2023-06-01",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream, dlp_mode="warn") as (port, _, _):
        status, _, _ = _post(port, "/v1/messages", body, headers)

    assert status == 200
    assert len(upstream.records) == 1


# ---------------------------------------------------------------------------
# 5. Header prefix forwarding & dropped-header name logging
# ---------------------------------------------------------------------------


def test_anthropic_header_prefixes_forwarded_and_drops_logged_without_values(caplog) -> None:
    raw = {
        "x-api-key": "example-api-cred",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "prompt-caching-2024-07-31,extended-cache-ttl-2025-04-11",
        "anthropic-future-flag": "enabled-v2",
        "x-claude-code-custom-id": "cid-42",
        "x-unlisted-custom-header": "sensitive-value-must-not-appear-in-log",
        "x-tokenpak-internal": "never-forward",
    }
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.headers"):
        fwd = filter_anthropic_headers(
            raw,
            route=ROUTE_SDK,
            client_has_auth=True,
            allowlist=LEGACY_HEADER_ALLOWLIST,
        )

    assert fwd["anthropic-beta"] == raw["anthropic-beta"]
    assert fwd["anthropic-future-flag"] == "enabled-v2"
    assert fwd["x-claude-code-custom-id"] == "cid-42"
    assert "x-tokenpak-internal" not in fwd
    assert "x-unlisted-custom-header" not in fwd

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "x-unlisted-custom-header" in log_text
    assert "sensitive-value-must-not-appear-in-log" not in log_text

    # Claude Code allowlist (client_has_auth=False) also permits prefixes.
    cc_fwd = forward_headers(raw, ROUTE_CLAUDE_CODE, client_has_auth=False)
    assert cc_fwd["anthropic-future-flag"] == "enabled-v2"
    assert cc_fwd["x-claude-code-custom-id"] == "cid-42"
    assert "x-tokenpak-internal" not in cc_fwd


# ---------------------------------------------------------------------------
# 6. Explicit TOKENPAK_UPSTREAM_* on HTTP & non-auto-activated gateway mirrors
# ---------------------------------------------------------------------------


def test_explicit_tokenpak_upstream_env_honored_on_http(tmp_path, monkeypatch, upstream) -> None:
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "env upstream route"}],
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-api-key": "example-api-cred",
        "anthropic-version": "2023-06-01",
    }
    with _proxy_instance(tmp_path, monkeypatch, upstream, use_env_upstream=True) as (port, _, _):
        status, _, _ = _post(port, "/v1/messages", body, headers)

    assert status == 200
    assert len(upstream.records) == 1


def test_gateway_mirrors_are_not_auto_activated_and_are_detected_for_doctor() -> None:
    cfg = {
        "providers": {
            "openrouter": {"base_url": "https://openrouter.ai/api/v1"},
            "tokenpak-openrouter": {"source_provider": "openrouter"},
            "litellm": {"base_url": "http://localhost:4000/v1"},
            "tokenpak-litellm": {"source_provider": "litellm"},
            "vercel-ai-gateway": {"base_url": "https://ai-gateway.vercel.sh/v1"},
            "tokenpak-vercel-ai-gateway": {"source_provider": "vercel-ai-gateway"},
        }
    }
    mirrors = proxy_config.detect_inactive_gateway_mirrors(cfg)
    assert [m["source_provider"] for m in mirrors] == [
        "litellm",
        "openrouter",
        "vercel-ai-gateway",
    ]
    assert all(m["status"] == "inactive_by_design" for m in mirrors)

    # Verify _load_tokenpak_upstream_overrides ignores gateway mirrors completely.
    from unittest.mock import patch

    with patch("tokenpak.core.config_loader.load_config", return_value=cfg):
        with patch("pathlib.Path.exists", return_value=False):
            overrides = proxy_config._load_tokenpak_upstream_overrides()
    assert "openai-chat" not in overrides
    assert "openai-responses" not in overrides
