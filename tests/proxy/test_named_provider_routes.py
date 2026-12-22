# SPDX-License-Identifier: Apache-2.0
"""Tests for PR-1.2: Named Provider Surface ``/p/<provider>/`` & Headless Guard Profile."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from tokenpak.core.provider_contracts import ProviderSpec
from tokenpak.proxy.custom_providers import CustomProvider
from tokenpak.proxy.router import (
    is_literal_tokenpak_key,
    parse_named_provider_path,
    resolve_named_provider_credential,
    resolve_named_provider_url,
    strip_literal_tokenpak_headers,
)
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate as guard_evaluate
from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_multi_verb_upstream(response_factory=None):
    captured: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            record = {"method": method, "path": self.path, "headers": hdrs, "body": raw}
            captured.append(record)
            if response_factory is not None:
                status, resp_body = response_factory(record)
            else:
                status = 200
                resp_body = json.dumps(
                    {
                        "ok": True,
                        "method": method,
                        "path": self.path,
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    }
                ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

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

    port = _free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, captured


def _start_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    openai_port: int,
    anthropic_port: int,
    google_port: int,
    custom_providers: list[CustomProvider] | None = None,
    guard_enabled: bool = False,
) -> tuple[ProxyServer, str]:
    db_path = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1" if guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1" if guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{openai_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{anthropic_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_GOOGLE", f"http://127.0.0.1:{google_port}")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))

    port = _free_port()
    srv = ProxyServer(
        host="127.0.0.1",
        port=port,
        intercept_hosts={
            "127.0.0.1",
            "api.openai.com",
            "api.anthropic.com",
            "generativelanguage.googleapis.com",
        },
        custom_providers=custom_providers if custom_providers is not None else [],
    )
    t = threading.Thread(target=srv.start, kwargs={"blocking": True}, daemon=True)
    t.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=0.5)
            if r.status_code == 200:
                return srv, base_url
        except Exception:
            time.sleep(0.05)
    srv.stop()
    pytest.fail("ProxyServer did not become healthy")


# ---------------------------------------------------------------------------
# Unit tests: path parsing, URL resolution, literal "tokenpak" sentinel
# ---------------------------------------------------------------------------


def test_parse_and_resolve_named_provider_paths():
    assert parse_named_provider_path("/v1/messages") is None
    assert parse_named_provider_path("/health") is None
    assert parse_named_provider_path("/p/openai/v1/chat/completions") == (
        "openai",
        "/v1/chat/completions",
    )
    assert parse_named_provider_path(
        "/p/Google/v1beta/models/gemini-2.5-pro:generateContent?alt=sse"
    ) == (
        "google",
        "/v1beta/models/gemini-2.5-pro:generateContent?alt=sse",
    )
    assert parse_named_provider_path("/p/openai") == ("openai", "/")

    with pytest.raises(ValueError):
        parse_named_provider_path("/p/")
    with pytest.raises(ValueError):
        parse_named_provider_path("/p/openai/v1/../secret")
    with pytest.raises(ValueError):
        parse_named_provider_path("/p/bad$slug/v1/models")

    # Duplicate /v1 collapsed when custom provider base_url already ends with /v1
    deepseek = ProviderSpec(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        wire_format="openai-chat",
        api_key_env="DEEPSEEK_API_KEY",
        is_custom=True,
    )
    assert (
        resolve_named_provider_url(deepseek, "/v1/chat/completions")
        == "https://api.deepseek.com/v1/chat/completions"
    )
    assert (
        resolve_named_provider_url(deepseek, "/v1/models?limit=10")
        == "https://api.deepseek.com/v1/models?limit=10"
    )


def test_literal_tokenpak_key_helpers():
    assert is_literal_tokenpak_key({"Authorization": "Bearer tokenpak"}) is True
    assert is_literal_tokenpak_key({"x-api-key": "tokenpak"}) is True
    assert is_literal_tokenpak_key({"x-goog-api-key": "TOKENPAK"}) is True
    assert is_literal_tokenpak_key({}, query_key="tokenpak") is True
    assert is_literal_tokenpak_key({"Authorization": "Bearer sk-real-key-12345"}) is False

    hdrs = {
        "Authorization": "Bearer tokenpak",
        "x-api-key": "tokenpak",
        "Content-Type": "application/json",
    }
    strip_literal_tokenpak_headers(hdrs)
    assert hdrs == {"Content-Type": "application/json"}

    openai_spec = ProviderSpec("openai", "https://api.openai.com", "openai-chat", "OPENAI_API_KEY")
    anthropic_spec = ProviderSpec(
        "anthropic", "https://api.anthropic.com", "anthropic-messages", "ANTHROPIC_API_KEY"
    )
    google_spec = ProviderSpec(
        "google",
        "https://generativelanguage.googleapis.com",
        "google-generative-ai",
        "GOOGLE_API_KEY",
    )
    env = {
        "OPENAI_API_KEY": "sk-proj-openai-secret",
        "ANTHROPIC_API_KEY": "sk-ant-api03-secret",
        "GOOGLE_API_KEY": "AIzaSyExampleKey1234567890",
    }
    assert resolve_named_provider_credential(openai_spec, env=env) == (
        "Authorization",
        "Bearer sk-proj-openai-secret",
    )
    assert resolve_named_provider_credential(anthropic_spec, env=env) == (
        "x-api-key",
        "sk-ant-api03-secret",
    )
    assert resolve_named_provider_credential(google_spec, env=env) == (
        "x-goog-api-key",
        "AIzaSyExampleKey1234567890",
    )
    # Never crosses vendors when own env var is unset
    assert (
        resolve_named_provider_credential(openai_spec, env={"ANTHROPIC_API_KEY": "sk-ant-only"})
        is None
    )


# ---------------------------------------------------------------------------
# End-to-end HTTP tests: all verbs, built-in + custom providers, unknown 404
# ---------------------------------------------------------------------------


def test_named_provider_routes_all_verbs_and_custom_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, an_cap = _start_multi_verb_upstream(
        lambda rec: (
            (200, json.dumps({"input_tokens": 7777}).encode())
            if rec["path"] == "/v1/messages/count_tokens"
            else (
                200,
                json.dumps(
                    {"id": "msg_1", "usage": {"input_tokens": 9, "output_tokens": 4}}
                ).encode(),
            )
        )
    )
    gg_srv, gg_port, gg_cap = _start_multi_verb_upstream()
    cu_srv, cu_port, cu_cap = _start_multi_verb_upstream()

    custom_deepseek = CustomProvider(
        name="deepseek",
        endpoint=f"http://127.0.0.1:{cu_port}/v1",
        format="openai-chat",
        api_key_env="DEEPSEEK_API_KEY",
        hostname="127.0.0.1",
    )
    custom_ollama = CustomProvider(
        name="ollama",
        endpoint=f"http://127.0.0.1:{cu_port}/v1",
        format="openai-chat",
        api_key_env="",
        hostname="127.0.0.1",
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-test-openai-0001")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-anth-0001")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaSyTestGoogleKey00000001")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-secret-0001")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=[custom_deepseek, custom_ollama],
    )
    try:
        # 1. OpenAI: GET /v1/models, POST /v1/chat/completions, POST /v1/batches,
        #    PUT/PATCH/DELETE /v1/files/<id>
        r_models = httpx.get(
            f"{base}/p/openai/v1/models",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Client": "openai-sdk"},
            timeout=5.0,
        )
        assert r_models.status_code == 200
        assert oa_cap[-1]["method"] == "GET"
        assert oa_cap[-1]["path"] == "/v1/models"
        assert oa_cap[-1]["headers"]["authorization"] == "Bearer sk-proj-test-openai-0001"
        assert "x-tokenpak-client" not in oa_cap[-1]["headers"]

        r_chat = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer tokenpak",
                "X-TokenPak-Client": "my-harness",
                "X-TokenPak-Session": "sess-openai-1",
            },
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_chat.status_code == 200
        assert oa_cap[-1]["method"] == "POST"
        assert oa_cap[-1]["path"] == "/v1/chat/completions"
        assert oa_cap[-1]["headers"]["authorization"] == "Bearer sk-proj-test-openai-0001"
        assert "x-tokenpak-client" not in oa_cap[-1]["headers"]

        # Verify telemetry-only client_profile in execution receipt
        receipt = proxy.get_session_receipt("sess-openai-1")
        assert receipt is not None
        assert receipt.route_plan.provider == "openai"
        assert receipt.route_plan.client_profile == "my-harness"

        for verb, path in (
            ("POST", "/p/openai/v1/batches"),
            ("PUT", "/p/openai/v1/files/file_1"),
            ("PATCH", "/p/openai/v1/files/file_1"),
            ("DELETE", "/p/openai/v1/files/file_1"),
        ):
            r = httpx.request(
                verb,
                f"{base}{path}",
                headers={"Authorization": "Bearer sk-proj-direct-user-key"},
                json={"name": "f1"} if verb in ("POST", "PUT", "PATCH") else None,
                timeout=5.0,
            )
            assert r.status_code == 200, f"{verb} {path} failed: {r.text}"
            assert oa_cap[-1]["method"] == verb
            assert oa_cap[-1]["path"] == path[len("/p/openai") :]
            assert oa_cap[-1]["headers"]["authorization"] == "Bearer sk-proj-direct-user-key"

        # 2. Anthropic: /p/anthropic/v1/messages AND passthrough /v1/messages/count_tokens
        r_count_named = httpx.post(
            f"{base}/p/anthropic/v1/messages/count_tokens",
            headers={"x-api-key": "tokenpak", "anthropic-version": "2023-06-01"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_count_named.status_code == 200
        assert r_count_named.json() == {"input_tokens": 7777}
        assert an_cap[-1]["path"] == "/v1/messages/count_tokens"
        assert an_cap[-1]["headers"]["x-api-key"] == "sk-ant-api03-test-anth-0001"

        # Root /v1/messages/count_tokens remains byte-for-byte local stub (does NOT hit upstream)
        an_before = len(an_cap)
        r_count_root = httpx.post(
            f"{base}/v1/messages/count_tokens",
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_count_root.status_code == 200
        assert len(an_cap) == an_before
        assert r_count_root.json()["input_tokens"] != 7777

        # 3. Google: /p/google/v1beta/... with ?key=tokenpak stripped from URL & injected as header
        r_google = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?key=tokenpak",
            json={"contents": [{"parts": [{"text": "hello"}]}]},
            timeout=5.0,
        )
        assert r_google.status_code == 200
        assert gg_cap[-1]["path"] == "/v1beta/models/gemini-2.5-pro:generateContent"
        assert "tokenpak" not in gg_cap[-1]["path"]
        assert gg_cap[-1]["headers"]["x-goog-api-key"] == "AIzaSyTestGoogleKey00000001"

        # 4. Custom provider with /v1 base URL: no duplicate /v1/v1, literal tokenpak uses DEEPSEEK_API_KEY
        r_ds = httpx.post(
            f"{base}/p/deepseek/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_ds.status_code == 200
        assert cu_cap[-1]["path"] == "/v1/chat/completions"
        assert cu_cap[-1]["headers"]["authorization"] == "Bearer ds-secret-0001"

        # Local custom provider with api_key_env="" strips literal "tokenpak" and forwards without auth
        r_ol = httpx.post(
            f"{base}/p/ollama/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "llama3", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_ol.status_code == 200
        assert "authorization" not in cu_cap[-1]["headers"]

        # 5. Unknown /p/<typo>/ returns local 404 and NEVER leaves localhost
        counts_before = (len(oa_cap), len(an_cap), len(gg_cap), len(cu_cap))
        for bad_path in ("/p/openaai/v1/chat/completions", "/p/", "/p/openai/v1/%2e%2e/etc"):
            r_bad = httpx.post(f"{base}{bad_path}", json={"model": "gpt-4o"}, timeout=5.0)
            assert r_bad.status_code == 404, f"{bad_path} returned {r_bad.status_code}"
            assert r_bad.json()["error"]["type"] == "unknown_provider"
        # Also verify raw wire-level '..' without client-side RFC 3986 normalization
        import http.client

        raw_conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5.0)
        try:
            raw_conn.request("POST", "/p/openai/v1/../etc", body=b"{}")
            raw_resp = raw_conn.getresponse()
            assert raw_resp.status == 404
        finally:
            raw_conn.close()
        assert (len(oa_cap), len(an_cap), len(gg_cap), len(cu_cap)) == counts_before
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()
        cu_srv.shutdown()


def test_named_provider_credential_safety_and_no_codex_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-unrelated-vendor")

    # Even if Codex OAuth credentials exist, /p/openai MUST NEVER inject them or switch backends
    import tokenpak.proxy.server as proxy_server_mod

    monkeypatch.setattr(
        proxy_server_mod,
        "_load_codex_credentials",
        lambda: ("codex-oauth-secret-jwt", "acct_should_never_leak"),
    )

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
    )
    try:
        # 1. Literal "tokenpak" with unset OPENAI_API_KEY -> local 401 (never leaks "tokenpak" or Anthropic key)
        r_missing = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_missing.status_code == 401
        assert len(oa_cap) == 0

        # 2. Cross-vendor Anthropic key sent to /p/openai -> refused locally with 400 credential_vendor_mismatch
        r_cross = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"x-api-key": "sk-ant-api03-cross-vendor-key-001"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_cross.status_code == 400
        assert r_cross.json()["error"]["type"] == "credential_vendor_mismatch"
        assert len(oa_cap) == 0

        # 3. /p/openai/v1/responses with codex model & no auth -> 401, NEVER Codex OAuth switch
        r_codex = httpx.post(
            f"{base}/p/openai/v1/responses",
            headers={"OpenAI-Beta": "responses=experimental"},
            json={"model": "gpt-5.3-codex", "input": "hello"},
            timeout=5.0,
        )
        assert r_codex.status_code == 401
        assert len(oa_cap) == 0

        # 4. Browser Origin with literal "tokenpak" -> local 401 even when OPENAI_API_KEY is set
        monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-openai-browser-guard")
        r_browser = httpx.post(
            f"{base}/p/openai/v1/models",
            headers={"Authorization": "Bearer tokenpak", "Origin": "https://evil.example"},
            timeout=5.0,
        )
        assert r_browser.status_code == 401
        assert len(oa_cap) == 0
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


# ---------------------------------------------------------------------------
# Headless TokenPakGuard profile tests (unit + live HTTP)
# ---------------------------------------------------------------------------


def test_headless_guard_profile_unit_advisory_vs_hard_and_operator_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))
    base_cfg = TokenPakGuardConfig(
        enabled=True,
        default_context_window_percent=90,
        hard_stop_context_window_percent=100,
        audit_db_path=str(tmp_path / "audit.db"),
    )

    # gpt-4o has a 128k context window; ~94% (~120k tokens ≈ 480k chars) triggers
    # default_context_window_percent>=90 without hitting hard_stop_context_window_percent>=100.
    soft_payload = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": ("word " * 95_000)}],
        }
    ).encode()

    # Interactive (headless=False) blocks with HTTP 402
    interactive = guard_evaluate(
        soft_payload, "gpt-4o", "sess-int", {}, config=base_cfg, headless=False
    )
    assert interactive.kind == "block"
    assert interactive.http_status == 402

    # Headless (headless=True, default headless_enforce_soft=False) downgrades ONLY
    # the inherited default 90% soft threshold to an advisory forward
    headless_adv = guard_evaluate(
        soft_payload, "gpt-4o", "sess-hd", {}, config=base_cfg, headless=True
    )
    assert headless_adv.kind == "forward"
    assert headless_adv.advisory is not None
    assert "default_context_window_percent" in headless_adv.advisory

    # Opt-in headless_enforce_soft=True enforces HTTP 402 on headless routes too
    strict_cfg = TokenPakGuardConfig(
        enabled=True,
        default_context_window_percent=90,
        hard_stop_context_window_percent=100,
        headless_enforce_soft=True,
        audit_db_path=str(tmp_path / "audit.db"),
    )
    enforced = guard_evaluate(
        soft_payload, "gpt-4o", "sess-hd-strict", {}, config=strict_cfg, headless=True
    )
    assert enforced.kind == "block"
    assert enforced.http_status == 402

    # Operator-set explicit dollar limit stays ENFORCED even on headless routes
    op_cap_cfg = TokenPakGuardConfig(
        enabled=True,
        default_context_window_percent=90,
        hard_stop_context_window_percent=100,
        block_cost_usd=0.01,
        audit_db_path=str(tmp_path / "audit.db"),
    )
    op_blocked = guard_evaluate(
        soft_payload, "gpt-4o", "sess-hd-op", {}, config=op_cap_cfg, headless=True
    )
    assert op_blocked.kind == "block"
    assert op_blocked.http_status == 402

    # 100% hard ceiling stays ENFORCED (hard_block, HTTP 402) on headless routes
    hard_payload = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": ("token " * 135_000)}],
        }
    ).encode()
    hard_res = guard_evaluate(
        hard_payload, "gpt-4o", "sess-hd-hard", {}, config=base_cfg, headless=True
    )
    assert hard_res.kind == "hard_block"
    assert hard_res.http_status == 402


def test_named_provider_live_headless_advisory_header_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tokenpak.proxy.tokenpak_guard import _context_window as cw_mod
    from tokenpak.proxy.tokenpak_guard.audit import query_recent

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-live-headless-key")
    monkeypatch.delenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "0")
    # Pin model max context to 2,000 so a modest body hits the INHERITED default
    # 90% threshold (1,800..1,999 input tokens) without overriding the percent env var.
    orig_max_ctx = cw_mod.get_model_max_context
    monkeypatch.setattr(
        cw_mod,
        "get_model_max_context",
        lambda m: 2_000 if m == "gpt-4o" else orig_max_ctx(m),
    )

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        # ~1,850 tokens (92.5% of 2,000 -> above inherited 90% soft, below 100% hard)
        body = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": ("alpha beta " * 680)}],
        }
        r = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer tokenpak",
                "X-TokenPak-Session": "sess-headless-adv",
                "X-TokenPak-Client": "crewai-runner",
            },
            json=body,
            timeout=10.0,
        )
        assert r.status_code == 200, r.text
        assert r.headers.get("x-tokenpak-guard") == "advisory"
        assert "default_context_window_percent>=90" in (
            r.headers.get("x-tokenpak-guard-advisory") or ""
        )
        assert len(oa_cap) == 1
        assert "tokenpak" not in oa_cap[-1]["headers"].get("authorization", "").lower()

        receipt = proxy.get_session_receipt("sess-headless-adv")
        assert receipt is not None
        assert "default_context_window_percent>=90" in receipt.guard_advisory
        assert receipt.route_plan.client_profile == "crewai-runner"
        assert receipt.connection_class == "api"

        # Verify persisted headless_advisory row in SQLite audit log
        audit_db = tmp_path / "tpk_home" / "spend_guard.db"
        rows = query_recent(str(audit_db), session_id="sess-headless-adv", limit=20)
        adv_rows = [row for row in rows if row.get("event_type") == "headless_advisory"]
        assert len(adv_rows) == 1
        assert adv_rows[0]["decision"] == "advisory"

        # Interactive (non-/p/) route keeps the 90% HTTP 402 hold unchanged
        r_interactive = httpx.post(
            f"{base}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-interactive-key",
                "X-TokenPak-Session": "sess-interactive-90",
            },
            json=body,
            timeout=10.0,
        )
        assert r_interactive.status_code == 402
        assert len(oa_cap) == 1

        # Explicit operator-set context_window_percent=90 is NOT inherited -> 402 on headless
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "90")
        r_explicit = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer tokenpak",
                "X-TokenPak-Session": "sess-hd-exp",
            },
            json=body,
            timeout=10.0,
        )
        assert r_explicit.status_code == 402
        assert len(oa_cap) == 1
        monkeypatch.delenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", raising=False)

        # Opt-in headless_enforce_soft=1 enforces HTTP 402 on headless routes too
        monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
        r_blocked = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer tokenpak",
                "X-TokenPak-Session": "sess-headless-strict",
            },
            json=body,
            timeout=10.0,
        )
        assert r_blocked.status_code == 402
        assert len(oa_cap) == 1
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_headless_guard_explicit_caps_allowance_fallback_and_grant_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tokenpak.proxy.tokenpak_guard import orchestrator as orch_mod
    from tokenpak.proxy.tokenpak_guard import policy as policy_mod
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))
    monkeypatch.delenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_BLOCK_TOKENS", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", raising=False)

    # 1. Explicit default_context_window_percent=90 in YAML config stays enforced (402)
    yaml_explicit_90 = load_config(
        {
            "spend_guard": {
                "enabled": True,
                "default_context_window_percent": 90,
                "audit_db_path": str(tmp_path / "audit_yaml90.db"),
            }
        }
    )
    assert yaml_explicit_90.default_context_window_percent_explicit is True

    # Malformed headless_enforce_soft raises ValueError in config and env
    for bad_val in ("treu", 2, None):
        with pytest.raises(ValueError, match="headless_enforce_soft"):
            load_config({"spend_guard": {"enabled": True, "headless_enforce_soft": bad_val}})
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "treu")
    with pytest.raises(ValueError, match="TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT"):
        load_config({"spend_guard": {"enabled": True}})
    monkeypatch.delenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", raising=False)

    soft_payload = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": ("word " * 95_000)}]}
    ).encode()
    res_yaml90 = guard_evaluate(
        soft_payload, "gpt-4o", "sess-yaml90", {}, config=yaml_explicit_90, headless=True
    )
    assert res_yaml90.kind == "block"
    assert res_yaml90.http_status == 402

    # 2. Explicit block_tokens stays enforced on known-context models BOTH above AND below
    #    the context-window-% band (while inherited default block_tokens is not).
    explicit_tok_cfg = TokenPakGuardConfig(
        enabled=True,
        block_tokens=10_000,
        audit_db_path=str(tmp_path / "audit_exptok.db"),
    )
    assert explicit_tok_cfg.block_tokens_explicit is True
    res_known_exptok = guard_evaluate(
        soft_payload, "gpt-4o", "sess-known-exptok", {}, config=explicit_tok_cfg, headless=True
    )
    assert res_known_exptok.kind == "block"
    assert res_known_exptok.http_status == 402

    # Below the 90% context band on known-context gpt-4o (128k): 12k tokens >= explicit 10k -> 402
    below_pct_payload = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": ("alpha " * 11_000)}]}
    ).encode()
    res_below_pct_exptok = guard_evaluate(
        below_pct_payload,
        "gpt-4o",
        "sess-below-pct-exptok",
        {},
        config=explicit_tok_cfg,
        headless=True,
    )
    assert res_below_pct_exptok.kind == "block"
    assert res_below_pct_exptok.http_status == 402
    assert res_below_pct_exptok.decision is not None
    assert res_below_pct_exptok.decision.reason == "projected_tokens_exceeded"

    # Explicit block_tokens=500_000 on 1M-context model (500k < 90% of 1M) -> 402 on headless;
    # inherited block_tokens=500_000 on same 1M-context model -> forward.
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=500_000,
            projected_input_tokens=500_000,
            projected_output_tokens=0,
            projected_cost_usd=0.10,
            cache_hit_ratio=0.0,
            rates={},
        ),
    )
    from tokenpak.proxy.tokenpak_guard import _context_window as cw_mod

    orig_cw = cw_mod.get_model_max_context
    monkeypatch.setattr(
        cw_mod, "get_model_max_context", lambda m: 1_000_000 if m == "gpt-1m-test" else orig_cw(m)
    )
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "500000")
    exp_500k_cfg = load_config(
        {"spend_guard": {"enabled": True, "audit_db_path": str(tmp_path / "audit_exp500k.db")}}
    )
    monkeypatch.delenv("TOKENPAK_GUARD_BLOCK_TOKENS", raising=False)
    inh_500k_cfg = TokenPakGuardConfig(
        enabled=True, audit_db_path=str(tmp_path / "audit_inh500k.db")
    )
    res_1m_exp = guard_evaluate(
        b'{"model":"gpt-1m-test","messages":[{"role":"user","content":"x"}]}',
        "gpt-1m-test",
        "sess-1m-exp",
        {},
        config=exp_500k_cfg,
        headless=True,
    )
    assert res_1m_exp.kind == "block"
    assert res_1m_exp.http_status == 402
    assert res_1m_exp.decision is not None
    assert res_1m_exp.decision.reason == "projected_tokens_exceeded"
    res_1m_inh = guard_evaluate(
        b'{"model":"gpt-1m-test","messages":[{"role":"user","content":"x"}]}',
        "gpt-1m-test",
        "sess-1m-inh",
        {},
        config=inh_500k_cfg,
        headless=True,
    )
    assert res_1m_inh.kind == "forward"
    monkeypatch.setattr(cw_mod, "get_model_max_context", orig_cw)

    # 3. Unknown-context model: inherited default 500k fallback downgrades to advisory;
    #    explicit block_tokens=500_000 (via env) stays 402; >= hard_block_tokens stays hard_block
    unknown_body = json.dumps(
        {"model": "unknown-custom-model-x", "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=600_000,
            projected_input_tokens=600_000,
            projected_output_tokens=0,
            projected_cost_usd=0.10,
            cache_hit_ratio=0.0,
            rates={},
        ),
    )
    inherited_cfg = TokenPakGuardConfig(enabled=True, audit_db_path=str(tmp_path / "audit_unk.db"))
    assert inherited_cfg.block_tokens_explicit is False
    unk_int = guard_evaluate(
        unknown_body,
        "unknown-custom-model-x",
        "sess-unk-int",
        {},
        config=inherited_cfg,
        headless=False,
    )
    assert unk_int.kind == "block"
    unk_hd = guard_evaluate(
        unknown_body,
        "unknown-custom-model-x",
        "sess-unk-hd",
        {},
        config=inherited_cfg,
        headless=True,
    )
    assert unk_hd.kind == "forward"
    assert unk_hd.advisory and "block_tokens_fallback>=500000" in unk_hd.advisory

    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "500000")
    env_explicit_tok = load_config(
        {"spend_guard": {"enabled": True, "audit_db_path": str(tmp_path / "audit_unk_exp.db")}}
    )
    monkeypatch.delenv("TOKENPAK_GUARD_BLOCK_TOKENS", raising=False)
    assert env_explicit_tok.block_tokens_explicit is True
    unk_hd_exp = guard_evaluate(
        unknown_body,
        "unknown-custom-model-x",
        "sess-unk-hd-exp",
        {},
        config=env_explicit_tok,
        headless=True,
    )
    assert unk_hd_exp.kind == "block"
    assert unk_hd_exp.http_status == 402

    # 4. Unreadable-input allowance sparing a >= 100% hard-ceiling request stays 402 on headless
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=130_000,
            projected_input_tokens=130_000,  # > 100% of gpt-4o (128k)
            projected_output_tokens=0,
            projected_cost_usd=0.20,
            cache_hit_ratio=0.0,
            rates={},
            unreadable_input_tokens=10_000,  # 130k - 10k = 120k < 128k -> spares hard_block
        ),
    )
    allowance_hd = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
        "gpt-4o",
        "sess-allowance-100",
        {},
        config=inherited_cfg,
        headless=True,
    )
    assert allowance_hd.kind == "block"
    assert allowance_hd.http_status == 402
    assert allowance_hd.audit_event == "block"
    assert allowance_hd.decision is not None
    assert allowance_hd.decision.reason == "projected_exceeds_context_window_percent"

    # 5. Active context grant is NOT burned when headless forwards via inherited advisory
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=120_000,  # 93.75% of 128k
            projected_input_tokens=120_000,
            projected_output_tokens=0,
            projected_cost_usd=0.20,
            cache_hit_ratio=0.0,
            rates={},
        ),
    )
    grant_db = str(tmp_path / "audit_grant.db")
    grant_cfg = TokenPakGuardConfig(enabled=True, audit_db_path=grant_db)
    approvals = ContextApprovals(grant_db)
    akey = orch_mod.scope_key("sess-grant", "gpt-4o", {})
    skey = orch_mod.scope_key("sess-grant", "", {})
    approvals.create(
        akey,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(
            model="gpt-4o",
            current_context_tokens=0,
            request_tokens=120_000,
            projected_input_tokens=120_000,
            projected_output_tokens=0,
            projected_cost_usd=0.20,
            cache_hit_ratio=0.0,
            rates={},
        ),
        "turn-1",
        session_scope_key=skey,
    )
    assert approvals.active(akey)
    redeem_calls: list[Any] = []
    orig_redeem = ContextApprovals.redeem

    def _spy_redeem(self, *args, **kwargs):
        redeem_calls.append((args, kwargs))
        return orig_redeem(self, *args, **kwargs)

    monkeypatch.setattr(ContextApprovals, "redeem", _spy_redeem)
    adv_with_grant = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
        "gpt-4o",
        "sess-grant",
        {},
        config=grant_cfg,
        headless=True,
    )
    assert adv_with_grant.kind == "forward"
    assert adv_with_grant.advisory is not None
    assert redeem_calls == []
    assert approvals.active(akey)

    # 5b. Active persistent grants (15m AND session) NEVER lift an explicit headless block_tokens cap
    for scope_val in ("15m", "session"):
        exp_grant_db = str(tmp_path / f"audit_exp_grant_{scope_val}.db")
        exp_grant_cfg = TokenPakGuardConfig(
            enabled=True, block_tokens=10_000, audit_db_path=exp_grant_db
        )
        exp_approvals = ContextApprovals(exp_grant_db)
        exp_akey = orch_mod.scope_key(f"sess-exp-{scope_val}", "gpt-4o", {})
        exp_skey = orch_mod.scope_key(f"sess-exp-{scope_val}", "", {})
        exp_approvals.create(
            exp_akey,
            TIPDirective(allow_scope=scope_val),
            RiskEstimate(
                model="gpt-4o",
                current_context_tokens=0,
                request_tokens=120_000,
                projected_input_tokens=120_000,
                projected_output_tokens=0,
                projected_cost_usd=0.20,
                cache_hit_ratio=0.0,
                rates={},
            ),
            "turn-exp-1",
            session_scope_key=exp_skey,
        )
        exp_res = guard_evaluate(
            b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
            "gpt-4o",
            f"sess-exp-{scope_val}",
            {},
            config=exp_grant_cfg,
            headless=True,
        )
        assert exp_res.kind == "block"
        assert exp_res.http_status == 402
        assert exp_approvals.active(exp_akey)

    # 5c. Inline persistent directives WITH max= (tokens or dollars) NEVER lift an explicit
    #     headless block_tokens cap — neither on a new request nor as a reply to a held request.
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=12_000,  # below 90% of 128k, above explicit block_tokens=10_000
            projected_input_tokens=12_000,
            projected_output_tokens=0,
            projected_cost_usd=0.05,
            cache_hit_ratio=0.0,
            rates={},
        ),
    )
    for idx, directive in enumerate(
        (
            "[TPK: allow=15m max=1000000_tokens] run",
            "[TPK: allow=session max=$5] run",
            "[TPK: allow=session max=20000_tokens] run",
        )
    ):
        inline_db = str(tmp_path / f"audit_inline_pers_{idx}.db")
        inline_cfg = TokenPakGuardConfig(enabled=True, block_tokens=10_000, audit_db_path=inline_db)
        inline_body = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": directive}]}
        ).encode()
        inline_res = guard_evaluate(
            inline_body,
            "gpt-4o",
            f"sess-inline-pers-{idx}",
            {},
            config=inline_cfg,
            headless=True,
        )
        assert inline_res.kind == "block", f"directive {directive!r} unexpectedly allowed"
        assert inline_res.http_status == 402
        assert not ContextApprovals(inline_db).active(
            orch_mod.scope_key(f"sess-inline-pers-{idx}", "gpt-4o", {})
        )

    # Reply to an existing hold with a constrained persistent directive ALSO stays blocked (402)
    hold_db = str(tmp_path / "audit_hold_pers_max.db")
    hold_cfg = TokenPakGuardConfig(enabled=True, block_tokens=10_000, audit_db_path=hold_db)
    hold_init = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"initial prompt"}]}',
        "gpt-4o",
        "sess-hold-pers-max",
        {},
        config=hold_cfg,
        headless=True,
    )
    assert hold_init.kind == "block" and hold_init.http_status == 402
    hold_reply = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"[TPK: allow=session max=$5] yes"}]}',
        "gpt-4o",
        "sess-hold-pers-max",
        {},
        config=hold_cfg,
        headless=True,
    )
    assert hold_reply.kind == "block"
    assert hold_reply.http_status == 402
    assert not ContextApprovals(hold_db).active(
        orch_mod.scope_key("sess-hold-pers-max", "gpt-4o", {})
    )

    # Restore 120k estimator for section 6 below
    monkeypatch.setattr(
        orch_mod,
        "_estimate_anchored",
        lambda _body, m, _sid: RiskEstimate(
            model=m,
            current_context_tokens=0,
            request_tokens=120_000,
            projected_input_tokens=120_000,
            projected_output_tokens=0,
            projected_cost_usd=0.20,
            cache_hit_ratio=0.0,
            rates={},
        ),
    )

    # 6. Rolling caps, session_block_cost_usd, and [TPK: max=] stay enforced on headless;
    #    passing rolling cap keeps its admission_ticket on headless advisory forward.
    rc_cfg = TokenPakGuardConfig(
        enabled=True,
        rolling_caps_enabled=True,
        rolling_caps_per_agent_max_cost_usd=10.0,
        audit_db_path=str(tmp_path / "audit_rc.db"),
    )
    rc_adv = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
        "gpt-4o",
        "sess-rc-ok",
        {"X-TokenPak-Agent": "worker-1"},
        config=rc_cfg,
        headless=True,
    )
    assert rc_adv.kind == "forward"
    assert rc_adv.advisory is not None
    assert rc_adv.admission_ticket is not None
    # Clean up the in-flight ticket
    from tokenpak.proxy.tokenpak_guard.rolling_caps import settle_pending_spend

    settle_pending_spend(rc_adv.admission_ticket)

    rc_tight = TokenPakGuardConfig(
        enabled=True,
        rolling_caps_enabled=True,
        rolling_caps_per_agent_max_cost_usd=0.05,
        audit_db_path=str(tmp_path / "audit_rc_tight.db"),
    )
    rc_blk = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
        "gpt-4o",
        "sess-rc-blk",
        {"X-TokenPak-Agent": "worker-tight"},
        config=rc_tight,
        headless=True,
    )
    assert rc_blk.kind == "block"
    assert rc_blk.http_status == 402

    sess_cap_cfg = TokenPakGuardConfig(
        enabled=True,
        session_block_cost_usd=0.05,
        audit_db_path=str(tmp_path / "audit_sesscap.db"),
    )
    sess_blk = guard_evaluate(
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"x"}]}',
        "gpt-4o",
        "sess-cap",
        {},
        config=sess_cap_cfg,
        headless=True,
    )
    assert sess_blk.kind == "block"
    assert sess_blk.http_status == 402

    tip_ceiling_body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "[TPK: max=$0.01] run"}],
        }
    ).encode()
    tip_blk = guard_evaluate(
        tip_ceiling_body, "gpt-4o", "sess-tip-max", {}, config=inherited_cfg, headless=True
    )
    assert tip_blk.kind == "block"
    assert tip_blk.http_status == 402
    assert policy_mod.TokenPakGuardConfig().default_context_window_percent_explicit is False


def test_named_provider_path_smuggling_mixed_credentials_and_plain_http_custom_key_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify encoded traversal/smuggling, control chars, mixed literal+real credentials,
    case-variant custom providers, fixed custom query params, OpenAI endpoint overrides,
    keyless custom providers, post-injection vendor mismatch, and remote plain-HTTP
    custom provider key injection.
    """
    for bad_path in (
        "/p/openai/%2e%2e/admin",
        "/p/openai/%252e%252e/admin",
        "/p/openai/%25252e%25252e/admin",
        "/p/openai/..%2fadmin",
        "/p/openai/v1/\\..\\admin",
        "/p/openai//evil.example/v1/models",
        "/p/openai/@evil.example/v1/models",
        "/p/openai/v1/models#frag",
        "/p/openai/v1/models\r\nX-Injected: 1",
        "/p/openai/v1/models\x01bad",
        "/p/openai/v1/models\x7fbad",
        "/p/openai/v1/%01bad",
        "/p/openai/v1/%7fbad",
    ):
        with pytest.raises(ValueError):
            parse_named_provider_path(bad_path)

    # Fixed base query params on custom provider win over conflicting client query params
    gw_spec = ProviderSpec(
        name="custom-gw",
        base_url="https://gw.example/api/v1?tenant=blue",
        wire_format="openai-chat",
        api_key_env="GW_KEY",
        is_custom=True,
    )
    assert (
        resolve_named_provider_url(gw_spec, "/v1/chat/completions?trace=1&tenant=evil")
        == "https://gw.example/api/v1/chat/completions?tenant=blue&trace=1"
    )

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    oa_chat_srv, oa_chat_port, oa_chat_cap = _start_multi_verb_upstream()
    oa_resp_srv, oa_resp_port, oa_resp_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, gg_cap = _start_multi_verb_upstream()
    cu_srv, cu_port, cu_cap = _start_multi_verb_upstream()

    remote_plain_custom = CustomProvider(
        name="remoteplain",
        endpoint="http://remote-custom.example/v1",
        format="openai-chat",
        api_key_env="REMOTE_PLAIN_KEY",
        hostname="remote-custom.example",
    )
    keyless_local = CustomProvider(
        name="ollama",
        endpoint=f"http://127.0.0.1:{cu_port}/v1?tenant=local",
        format="openai-chat",
        api_key_env="",
        hostname="127.0.0.1",
    )
    fixed_key_google = CustomProvider(
        name="gfixed",
        endpoint=f"http://127.0.0.1:{gg_port}/v1beta?key=fixed-base-key-01",
        format="google-generative-ai",
        api_key_env="GOOGLE_API_KEY",
        hostname="127.0.0.1",
    )
    # Colliding case-variant custom providers MUST NOT crash ProxyServer startup
    west_upper = CustomProvider(
        name="West",
        endpoint=f"http://127.0.0.1:{cu_port}/west-a",
        format="openai-chat",
        api_key_env="",
        hostname="127.0.0.1",
    )
    west_lower = CustomProvider(
        name="west",
        endpoint=f"http://127.0.0.1:{cu_port}/west-b",
        format="openai-chat",
        api_key_env="",
        hostname="127.0.0.1",
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-live-openai-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaSyLiveGoogleKey000001")
    monkeypatch.setenv("REMOTE_PLAIN_KEY", "sk-remote-plain-secret")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI_CHAT", f"http://127.0.0.1:{oa_chat_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI_RESPONSES", f"http://127.0.0.1:{oa_resp_port}")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=[
            remote_plain_custom,
            keyless_local,
            fixed_key_google,
            west_upper,
            west_lower,
        ],
    )
    try:
        # 1. Mixed literal "tokenpak" + ANY upstream credential header -> 400 (no literal echo!)
        for extra_hdr in ("api-key", "openai-api-key", "anthropic-api-key", "Authorization"):
            headers = {extra_hdr: "sk-proj-client-real", "x-api-key": "tokenpak"}
            if extra_hdr == "Authorization":
                headers[extra_hdr] = "Bearer sk-proj-client-real"
            r_mix = httpx.post(
                f"{base}/p/openai/v1/chat/completions",
                headers=headers,
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert r_mix.status_code == 400, f"failed for {extra_hdr}: {r_mix.text}"
            assert r_mix.json()["error"]["type"] == "ambiguous_credential_header"
            assert "tokenpak" not in r_mix.text.lower()

        # Mixed ?key=tokenpak&key=real and ?key=real + x-goog-api-key: tokenpak on Google -> 400
        r_gmix1 = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?key=tokenpak&key=AIzaSyRealKey",
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_gmix1.status_code == 400
        assert r_gmix1.json()["error"]["type"] == "ambiguous_credential_header"
        assert "tokenpak" not in r_gmix1.text.lower()

        r_gmix2 = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?key=AIzaSyRealKey",
            headers={"x-goog-api-key": "tokenpak"},
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_gmix2.status_code == 400
        assert r_gmix2.json()["error"]["type"] == "ambiguous_credential_header"
        assert "tokenpak" not in r_gmix2.text.lower()
        assert len(gg_cap) == 0

        # ?key=tokenpak on non-Google named routes -> 400 invalid_credential_transport
        for non_g in ("/p/openai/v1/chat/completions", "/p/anthropic/v1/messages"):
            r_ng = httpx.post(
                f"{base}{non_g}?key=tokenpak",
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert r_ng.status_code == 400
            assert r_ng.json()["error"]["type"] == "invalid_credential_transport"
            assert "tokenpak" not in r_ng.text.lower()

        # 2. Case-variant /p/west/ was skipped cleanly -> local 404, zero upstream calls
        r_west = httpx.post(
            f"{base}/p/west/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_west.status_code == 404
        assert r_west.json()["error"]["type"] == "unknown_provider"

        # 3. Keyless local custom provider works with NO Authorization header + preserves fixed base query
        r_ol_noauth = httpx.post(
            f"{base}/p/ollama/v1/chat/completions?trace=1&tenant=evil",
            json={"model": "llama3", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_ol_noauth.status_code == 200, r_ol_noauth.text
        assert cu_cap[-1]["path"] == "/v1/chat/completions?tenant=local&trace=1"
        assert "authorization" not in cu_cap[-1]["headers"]

        # 4. TOKENPAK_UPSTREAM_OPENAI_CHAT & _RESPONSES honored on /p/openai/
        r_chat_ov = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_chat_ov.status_code == 200
        assert len(oa_chat_cap) == 1
        assert len(oa_cap) == 0

        r_resp_ov = httpx.post(
            f"{base}/p/openai/v1/responses",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "input": "hi"},
            timeout=5.0,
        )
        assert r_resp_ov.status_code == 200
        assert len(oa_resp_cap) == 1

        # Sub-paths under /v1/responses/... also honor TOKENPAK_UPSTREAM_OPENAI_RESPONSES
        r_resp_sub = httpx.post(
            f"{base}/p/openai/v1/responses/resp_1/cancel",
            headers={"Authorization": "Bearer tokenpak"},
            json={},
            timeout=5.0,
        )
        assert r_resp_sub.status_code == 200
        assert len(oa_resp_cap) == 2
        assert oa_resp_cap[-1]["path"] == "/v1/responses/resp_1/cancel"

        # All 6 credential headers treat literal "tokenpak" as sentinel (solo & mixed)
        for lit_hdr in ("api-key", "openai-api-key", "anthropic-api-key"):
            r_lit_solo = httpx.get(
                f"{base}/p/openai/v1/models",
                headers={lit_hdr: "tokenpak"},
                timeout=5.0,
            )
            assert r_lit_solo.status_code == 200, f"{lit_hdr} solo failed: {r_lit_solo.text}"
            assert lit_hdr not in oa_cap[-1]["headers"]
            assert oa_cap[-1]["headers"]["authorization"] == "Bearer sk-proj-live-openai-key"

            r_lit_mix = httpx.post(
                f"{base}/p/openai/v1/chat/completions",
                headers={"Authorization": "Bearer sk-proj-real", lit_hdr: "tokenpak"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert r_lit_mix.status_code == 400
            assert r_lit_mix.json()["error"]["type"] == "ambiguous_credential_header"
            assert "tokenpak" not in r_lit_mix.text.lower()

        # Placeholder env key ("tokenpak" / "placeholder") is rejected (401), never sent upstream
        for bad_env in ("tokenpak", "placeholder"):
            monkeypatch.setenv("OPENAI_API_KEY", bad_env)
            r_ph = httpx.post(
                f"{base}/p/openai/v1/chat/completions",
                headers={"Authorization": "Bearer tokenpak"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert r_ph.status_code == 401
        monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-live-openai-key")

        # Semicolon matrix param on model path selects the OpenAI override AND enforces auth/guard
        r_semi = httpx.post(
            f"{base}/p/openai/v1/chat/completions;x=1",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_semi.status_code == 401

        chat_before = len(oa_chat_cap)
        r_semi_auth = httpx.post(
            f"{base}/p/openai/v1/chat/completions;x=1",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_semi_auth.status_code == 200
        assert len(oa_chat_cap) == chat_before + 1

        resp_before = len(oa_resp_cap)
        r_semi_resp = httpx.post(
            f"{base}/p/openai/v1/responses;x=1",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "input": "hi"},
            timeout=5.0,
        )
        assert r_semi_resp.status_code == 200
        assert len(oa_resp_cap) == resp_before + 1

        # Percent-encoded model paths still classify as model requests AND select OpenAI overrides
        for enc_path in (
            "/p/openai/v1/chat/completion%73",
            "/p/openai/v1/respons%65s",
            "/p/anthropic/v1/messag%65s",
            "/p/google/v1beta/models/gemini-2.5-pro%3AgenerateContent",
        ):
            r_enc_unauth = httpx.post(
                f"{base}{enc_path}",
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert r_enc_unauth.status_code == 401, (
                f"{enc_path} bypassed auth: {r_enc_unauth.status_code}"
            )

        chat_before_enc = len(oa_chat_cap)
        r_enc_chat = httpx.post(
            f"{base}/p/openai/v1/chat/completion%73",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_enc_chat.status_code == 200
        assert len(oa_chat_cap) == chat_before_enc + 1

        resp_before_enc = len(oa_resp_cap)
        r_enc_resp = httpx.post(
            f"{base}/p/openai/v1/respons%65s",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "input": "hi"},
            timeout=5.0,
        )
        assert r_enc_resp.status_code == 200
        assert len(oa_resp_cap) == resp_before_enc + 1

        # Semicolon-delimited query keys (solo Google, mixed Google, non-Google) & fixed-base conflict
        r_g_semi_mix = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?foo=1;key=tokenpak&key=AIzaSyRealKey",
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_g_semi_mix.status_code == 400
        assert r_g_semi_mix.json()["error"]["type"] == "ambiguous_credential_header"
        assert "tokenpak" not in r_g_semi_mix.text.lower()

        r_ng_semi = httpx.post(
            f"{base}/p/openai/v1/chat/completions?foo=1;key=tokenpak",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_ng_semi.status_code == 400
        assert r_ng_semi.json()["error"]["type"] == "invalid_credential_transport"
        assert "tokenpak" not in r_ng_semi.text.lower()

        r_g_semi_solo = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?foo=1;key=tokenpak",
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_g_semi_solo.status_code == 200, r_g_semi_solo.text
        assert "tokenpak" not in gg_cap[-1]["path"].lower()
        assert gg_cap[-1]["headers"]["x-goog-api-key"] == "AIzaSyLiveGoogleKey000001"

        # Fixed base query ?key=fixed conflicts with incoming ?key=tokenpak -> 400 ambiguous
        r_g_fixed_conflict = httpx.post(
            f"{base}/p/gfixed/v1beta/models/gemini-2.5-pro:generateContent?key=tokenpak",
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_g_fixed_conflict.status_code == 400
        assert r_g_fixed_conflict.json()["error"]["type"] == "ambiguous_credential_header"
        assert "tokenpak" not in r_g_fixed_conflict.text.lower()

        # Browser Origin on keyless local custom provider GET is refused (401)
        r_ol_browser = httpx.get(
            f"{base}/p/ollama/v1/models",
            headers={"Origin": "https://evil.example"},
            timeout=5.0,
        )
        assert r_ol_browser.status_code == 401

        # 5. Post-injection vendor mismatch: OPENAI_API_KEY holds an Anthropic key -> 400
        chat_before_mis = len(oa_chat_cap)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-ant-api03-wrong-vendor-in-env")
        r_post_mis = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_post_mis.status_code == 400
        assert r_post_mis.json()["error"]["type"] == "credential_vendor_mismatch"
        assert len(oa_chat_cap) == chat_before_mis
        monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-live-openai-key")

        # 6. Remote non-HTTPS non-loopback custom provider with api_key_env + literal "tokenpak" -> refused (TPK-001)
        r_plain = httpx.post(
            f"{base}/p/remoteplain/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "custom-model", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_plain.status_code == 401
        assert "non-HTTPS" in r_plain.text
    finally:
        proxy.stop()
        oa_srv.shutdown()
        oa_chat_srv.shutdown()
        oa_resp_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()
        cu_srv.shutdown()


def test_case_variant_custom_providers_sharing_authority_return_404_in_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Case-variant providers in config.yaml sharing host:port must skip /p/west/ in BOTH orders
    through BOTH build_provider_registry() AND production ProxyServer(..., custom_providers=None).
    """
    from tokenpak.core import config_loader as cl_mod
    from tokenpak.proxy import config as proxy_cfg_mod
    from tokenpak.proxy.custom_providers import build_provider_registry, load_custom_providers

    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))
    for ordered in (
        {
            "West": {"endpoint": "http://127.0.0.1:9911/a", "format": "openai"},
            "west": {"endpoint": "http://127.0.0.1:9911/b", "format": "openai"},
        },
        {
            "west": {"endpoint": "http://127.0.0.1:9911/b", "format": "openai"},
            "West": {"endpoint": "http://127.0.0.1:9911/a", "format": "openai"},
        },
    ):
        monkeypatch.setattr(cl_mod, "load_config", lambda cfg=ordered: {"providers": cfg})
        reg = build_provider_registry(None)
        assert reg.get("west") is None
        assert reg.get("custom-west") is None

        # Production ProxyServer(..., custom_providers=None) uses REGISTERED_CUSTOM_PROVIDERS
        # (already deduplicated by load_custom_providers) plus raw slug counts.
        loaded = load_custom_providers()
        assert len(loaded) == 1  # load_custom_providers dropped the duplicate authority
        monkeypatch.setattr(proxy_cfg_mod, "REGISTERED_CUSTOM_PROVIDERS", loaded)
        srv = ProxyServer(host="127.0.0.1", port=_free_port(), custom_providers=None)
        assert srv.provider_registry.get("west") is None
        assert srv.provider_registry.get("custom-west") is None
        assert "custom-west" not in srv._named_custom_provider_credentials


def test_named_provider_custom_patched_guard_evaluate_without_headless_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Monkeypatching tokenpak_guard.evaluate with a 4-arg stub without ``headless`` or ``config``
    must not crash even when durable reservations are enabled.
    """
    from tokenpak.proxy import tokenpak_guard as tg_mod
    from tokenpak.proxy.tokenpak_guard.contracts import GuardOutcome

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    seen: list[tuple[str, str]] = []

    def _stub_evaluate(body: bytes, model: str, session_id: str, headers: dict[str, Any]):
        seen.append((model, session_id))
        return GuardOutcome.passthrough(body)

    monkeypatch.setattr(tg_mod, "evaluate", _stub_evaluate)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-stub-eval-key")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        r = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-stub"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r.status_code == 200, r.text
        assert len(oa_cap) == 1
        assert seen == [("gpt-4o", "sess-stub")]
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_named_provider_pending_hold_does_not_replay_across_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A guard hold created on /p/alpha/ must NEVER replay to /p/beta/ for the same
    session and model, and must remain pending until approved on /p/alpha/ itself.
    """
    from tokenpak.proxy.custom_providers import CustomProvider
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    alpha_srv, alpha_port, alpha_cap = _start_multi_verb_upstream()
    beta_srv, beta_port, beta_cap = _start_multi_verb_upstream()
    oa_srv, oa_port, _ = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("ALPHA_KEY", "sk-alpha-test-key")
    monkeypatch.setenv("BETA_KEY", "sk-beta-test-key")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    custom = [
        CustomProvider(
            name="alpha",
            endpoint=f"http://127.0.0.1:{alpha_port}",
            hostname="127.0.0.1",
            api_key_env="ALPHA_KEY",
            format="openai",
        ),
        CustomProvider(
            name="beta",
            endpoint=f"http://127.0.0.1:{beta_port}",
            hostname="127.0.0.1",
            api_key_env="BETA_KEY",
            format="openai",
        ),
    ]
    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=custom,
        guard_enabled=True,
    )
    try:
        big_msg = "hello world " * 40
        r_hold = httpx.post(
            f"{base}/p/alpha/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-xp"},
            json={
                "model": "custom-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": big_msg}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402, r_hold.text
        assert len(alpha_cap) == 0

        # Sending "yes" on /p/beta/ with the same session & model must NOT replay /p/alpha/'s hold.
        r_beta = httpx.post(
            f"{base}/p/beta/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-xp"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_beta.status_code == 200, r_beta.text
        assert len(beta_cap) == 1
        assert b"hello world" not in beta_cap[0]["body"]
        assert b"yes" in beta_cap[0]["body"]

        # /p/alpha/'s hold must STILL be pending (not consumed by /p/beta/).
        db_path = tmp_path / "tpk_home" / "spend_guard.db"
        store = PendingStore(str(db_path))
        held = store.get_by_session("sess-xp")
        assert held is not None and held.status == "pending"

        # Now approving on /p/alpha/ itself replays the original held payload to /p/alpha/.
        r_alpha_yes = httpx.post(
            f"{base}/p/alpha/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-xp"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_alpha_yes.status_code == 200, r_alpha_yes.text
        assert len(alpha_cap) == 1
        assert b"hello world" in alpha_cap[0]["body"]
        assert "x-tokenpak-route-scope" not in alpha_cap[0]["headers"]
        assert store.get_by_session("sess-xp") is None
    finally:
        proxy.stop()
        alpha_srv.shutdown()
        beta_srv.shutdown()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_headless_enforced_thresholds_ignore_active_context_grant(tmp_path: Path):
    """An active 15-minute interactive context grant must NEVER lift enforced headless
    402 restrictions: explicit context %, headless_enforce_soft=True, or projected input
    (including unreadable allowance) hitting the 100% context ceiling.
    """
    from unittest.mock import patch

    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
    from tokenpak.proxy.tokenpak_guard.orchestrator import admit_final, prepare_inbound
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    headers = {
        "X-TokenPak-Session": "sess-grant-hd",
        "X-TokenPak-Route-Scope": "p:openai:https://api.openai.com/v1/chat/completions",
    }

    for idx, (label, cfg_kwargs, est_input, est_unreadable) in enumerate(
        (
            (
                "explicit_90_pct",
                {
                    "default_context_window_percent": 90,
                    "default_context_window_percent_explicit": True,
                },
                118_000,
                0,
            ),
            (
                "headless_enforce_soft",
                {"headless_enforce_soft": True},
                118_000,
                0,
            ),
            (
                "unreadable_hits_100_pct",
                {"headless_enforce_soft": False},
                120_000,
                10_000,
            ),
        )
    ):
        db_path = tmp_path / f"guard_{idx}_{label}.db"
        cfg = SpendGuardConfig(
            enabled=True,
            audit_db_path=str(db_path),
            reservations_enabled=False,
            **cfg_kwargs,
        )
        approvals = ContextApprovals(db_path)
        key = scope_key("sess-grant-hd", "gpt-4o", headers)
        approvals.create(
            key,
            TIPDirective(allow_scope="15m", max_cost_usd=50.0),
            RiskEstimate(
                model="gpt-4o",
                current_context_tokens=0,
                request_tokens=1_000,
                projected_input_tokens=1_000,
                projected_output_tokens=100,
                projected_cost_usd=0.01,
                cache_hit_ratio=0.0,
            ),
            turn=f"seed-turn-{idx}",
            session_scope_key=scope_key("sess-grant-hd", "", headers),
        )
        assert approvals.active(key)

        body = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        prep = prepare_inbound(body, "gpt-4o", "sess-grant-hd", headers, config=cfg)
        assert prep.context is not None

        fake_est = RiskEstimate(
            model="gpt-4o",
            current_context_tokens=0,
            request_tokens=est_input,
            projected_input_tokens=est_input + est_unreadable,
            projected_output_tokens=500,
            projected_cost_usd=0.50,
            cache_hit_ratio=0.0,
            unreadable_input_tokens=est_unreadable,
        )
        with (
            patch(
                "tokenpak.proxy.tokenpak_guard.orchestrator._estimate_anchored",
                return_value=fake_est,
            ),
            patch(
                "tokenpak.proxy.tokenpak_guard._context_window.get_model_max_context",
                return_value=128_000,
            ),
        ):
            outcome = admit_final(
                prep.context,
                body,
                "gpt-4o",
                target_url="https://api.openai.com/v1/chat/completions",
                headless=True,
            )
        assert outcome.kind == "block" and outcome.http_status == 402, (
            f"{label}: expected 402 block, got {outcome.kind}/{outcome.http_status}"
        )


def test_openai_endpoint_override_does_not_redirect_custom_provider_named_openai_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """TOKENPAK_UPSTREAM_OPENAI_CHAT must override built-in /p/openai/v1/chat/completions
    without redirecting a custom provider literally named ``openai-chat``.
    """
    from tokenpak.proxy.custom_providers import CustomProvider

    custom_srv, custom_port, custom_cap = _start_multi_verb_upstream()
    override_srv, override_port, override_cap = _start_multi_verb_upstream()
    oa_srv, oa_port, _ = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-builtin-oa")
    monkeypatch.setenv("CUSTOM_OACHAT_KEY", "sk-custom-oachat-key")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI_CHAT", f"http://127.0.0.1:{override_port}")

    custom = [
        CustomProvider(
            name="openai-chat",
            endpoint=f"http://127.0.0.1:{custom_port}",
            hostname="127.0.0.1",
            api_key_env="CUSTOM_OACHAT_KEY",
            format="openai",
        )
    ]
    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=custom,
    )
    try:
        r_custom = httpx.post(
            f"{base}/p/openai-chat/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "custom-m", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_custom.status_code == 200, r_custom.text
        assert len(custom_cap) == 1
        assert len(override_cap) == 0

        r_builtin = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_builtin.status_code == 200, r_builtin.text
        assert len(override_cap) == 1

        # Double-slash normalization must also select TOKENPAK_UPSTREAM_OPENAI_CHAT.
        r_dbl = httpx.post(
            f"{base}/p/openai/v1/chat//completions",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert r_dbl.status_code == 200, r_dbl.text
        assert len(override_cap) == 2
    finally:
        proxy.stop()
        custom_srv.shutdown()
        override_srv.shutdown()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_named_provider_responses_compact_and_batches_enforce_guard_and_dlp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Named /p/ routes must enforce guard admission on /v1/responses/compact and
    DLP block on /v1/messages/batches while preserving GET/DELETE resource passthrough.
    """
    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, an_cap = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-compact-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-batches-test")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.0001")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        # 1. /p/openai/v1/responses/compact must be classified as a model request and blocked by guard.
        r_compact = httpx.post(
            f"{base}/p/openai/v1/responses/compact",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-cmp"},
            json={"model": "gpt-4o", "input": "summarize this " * 200},
            timeout=5.0,
        )
        assert r_compact.status_code == 402, r_compact.text
        assert len(oa_cap) == 0

        # 2. /p/anthropic/v1/messages/batches with a secret must be blocked by DLP with 0 upstream calls.
        fake_secret = "sk-ant-api03-" + ("A" * 40)
        r_batch = httpx.post(
            f"{base}/p/anthropic/v1/messages/batches",
            headers={"x-api-key": "tokenpak", "X-TokenPak-Session": "sess-dlp"},
            json={
                "requests": [
                    {
                        "custom_id": "req-1",
                        "params": {
                            "model": "claude-sonnet-4-6",
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": f"leak {fake_secret}"}],
                        },
                    }
                ]
            },
            timeout=5.0,
        )
        assert r_batch.status_code == 403, r_batch.text
        assert len(an_cap) == 0

        # 3. Resource GET/DELETE on /p/openai/v1/responses/<id> stays passthrough (not guard-blocked).
        r_get = httpx.get(
            f"{base}/p/openai/v1/responses/resp_123",
            headers={"Authorization": "Bearer tokenpak"},
            timeout=5.0,
        )
        assert r_get.status_code == 200, r_get.text
        assert len(oa_cap) == 1
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_guard_config_positional_args_preserved():
    """New headless/explicitness fields must be keyword-only and not shift positional args."""
    import dataclasses

    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig

    fields = dataclasses.fields(TokenPakGuardConfig)
    pos_names = [f.name for f in fields if not f.kw_only]
    kw_names = {f.name for f in fields if f.kw_only}
    assert "headless_enforce_soft" in kw_names
    assert "default_context_window_percent_explicit" in kw_names
    assert "block_tokens_explicit" in kw_names
    # warn_tokens_explicit must still immediately precede pending_ttl_seconds and audit_db_path.
    w_idx = pos_names.index("warn_tokens_explicit")
    assert pos_names[w_idx + 1] == "pending_ttl_seconds"
    assert pos_names[w_idx + 2] == "audit_db_path"
    assert pos_names[w_idx + 3] == "audit_min_cost_usd"
    assert pos_names[w_idx + 4] == "rolling_caps_enabled"


def test_named_provider_proxy_auth_token_coexists_with_tokenpak_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Authorization carrying TOKENPAK_PROXY_AUTH_TOKEN must not trigger
    ambiguous_credential_header when paired with literal ``tokenpak`` sentinel.
    """
    import http.client

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, an_cap = _start_multi_verb_upstream()
    gg_srv, gg_port, gg_cap = _start_multi_verb_upstream()

    proxy_tok = "tok-proxy-auth-demo"
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", proxy_tok)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-oa-real")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-an-real")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza" + "SyProxyAuthDemoKey")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
    )
    try:
        # 1. Proxy auth in Authorization + x-api-key: tokenpak on Anthropic.
        r_an = httpx.post(
            f"{base}/p/anthropic/v1/messages",
            headers={
                "Authorization": f"Bearer {proxy_tok}",
                "x-api-key": "tokenpak",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
            timeout=5.0,
        )
        assert r_an.status_code == 200, r_an.text
        assert len(an_cap) == 1
        assert an_cap[0]["headers"].get("x-api-key") == "sk-ant-an-real"
        assert "authorization" not in an_cap[0]["headers"]

        # 2. Proxy auth in Authorization + ?key=tokenpak on Google.
        r_gg = httpx.post(
            f"{base}/p/google/v1beta/models/gemini-2.5-pro:generateContent?key=tokenpak",
            headers={"Authorization": f"Bearer {proxy_tok}"},
            json={"contents": [{"parts": [{"text": "hi"}]}]},
            timeout=5.0,
        )
        assert r_gg.status_code == 200, r_gg.text
        assert len(gg_cap) == 1
        assert gg_cap[0]["headers"].get("x-goog-api-key") == "AIzaSyProxyAuthDemoKey"
        assert "authorization" not in gg_cap[0]["headers"]

        # 3. Two Authorization lines: proxy token + Bearer tokenpak on OpenAI.
        host_port = base.removeprefix("http://")
        conn = http.client.HTTPConnection(host_port, timeout=5.0)
        payload = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        conn.putrequest("POST", "/p/openai/v1/chat/completions")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(payload)))
        conn.putheader("Authorization", f"Bearer {proxy_tok}")
        conn.putheader("Authorization", "Bearer tokenpak")
        conn.endheaders(payload)
        resp = conn.getresponse()
        resp_body = resp.read()
        conn.close()
        assert resp.status == 200, resp_body
        assert len(oa_cap) == 1
        assert oa_cap[0]["headers"].get("authorization") == "Bearer sk-proj-oa-real"
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_named_provider_completions_and_embeddings_enforce_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Named /p/openai/v1/completions and /p/openai/v1/embeddings must run TokenPakGuard
    and block when exceeding an explicit block_tokens ceiling.
    """
    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-comp-emb")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "6000")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        big_text = "tokenpak " * 6000  # well over 6,000 tokens
        r_comp = httpx.post(
            f"{base}/p/openai/v1/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-cmp-1"},
            json={"model": "gpt-3.5-turbo-instruct", "prompt": big_text, "max_tokens": 16},
            timeout=5.0,
        )
        assert r_comp.status_code == 402, r_comp.text

        r_emb = httpx.post(
            f"{base}/p/openai/v1/embeddings",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-emb-1"},
            json={"model": "text-embedding-3-small", "input": big_text},
            timeout=5.0,
        )
        assert r_emb.status_code == 402, r_emb.text
        assert len(oa_cap) == 0
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_named_provider_anthropic_batch_aggregates_item_tokens_and_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Anthropic /p/anthropic/v1/messages/batches must aggregate tokens & cost across all
    requests[].params items rather than estimating 0 input tokens.
    """
    from tokenpak.proxy.tokenpak_guard.estimator import estimate as guard_estimate

    single_msg = "alpha beta gamma delta " * 600
    single_payload = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": single_msg}],
        }
    ).encode()
    batch_payload = json.dumps(
        {
            "requests": [
                {
                    "custom_id": f"req-{i}",
                    "params": {
                        "model": "claude-sonnet-4-6",
                        "max_tokens": 128,
                        "messages": [{"role": "user", "content": single_msg}],
                    },
                }
                for i in range(4)
            ]
        }
    ).encode()

    single_est = guard_estimate(single_payload, "claude-sonnet-4-6")
    batch_est = guard_estimate(batch_payload, "claude-sonnet-4-6")
    assert single_est.projected_input_tokens > 1000
    assert batch_est.projected_input_tokens == single_est.projected_input_tokens * 4
    assert batch_est.projected_output_tokens == single_est.projected_output_tokens * 4
    assert batch_est.projected_cost_usd >= single_est.projected_cost_usd * 3.9

    oa_srv, oa_port, _ = _start_multi_verb_upstream()
    an_srv, an_port, an_cap = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-batch-guard")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "5000")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        r_batch = httpx.post(
            f"{base}/p/anthropic/v1/messages/batches",
            headers={"x-api-key": "tokenpak", "X-TokenPak-Session": "sess-batch-guard"},
            content=batch_payload,
            timeout=5.0,
        )
        assert r_batch.status_code == 402, r_batch.text
        assert len(an_cap) == 0
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_wrapped_guard_evaluate_preserves_provider_route_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A functools.wraps wrapper around tokenpak_guard.evaluate must still receive
    X-TokenPak-Route-Scope so /p/alpha/ holds never replay to /p/beta/.
    """
    import functools

    from tokenpak.proxy import tokenpak_guard as tg_mod
    from tokenpak.proxy.custom_providers import CustomProvider
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    alpha_srv, alpha_port, alpha_cap = _start_multi_verb_upstream()
    beta_srv, beta_port, beta_cap = _start_multi_verb_upstream()
    oa_srv, oa_port, _ = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    orig_eval = tg_mod.evaluate

    @functools.wraps(orig_eval)
    def _wrapped_eval(*args, **kwargs):
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(tg_mod, "evaluate", _wrapped_eval)
    monkeypatch.setenv("ALPHA_KEY", "sk-alpha-wrap")
    monkeypatch.setenv("BETA_KEY", "sk-beta-wrap")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    custom = [
        CustomProvider(
            name="alpha",
            endpoint=f"http://127.0.0.1:{alpha_port}",
            hostname="127.0.0.1",
            api_key_env="ALPHA_KEY",
            format="openai",
        ),
        CustomProvider(
            name="beta",
            endpoint=f"http://127.0.0.1:{beta_port}",
            hostname="127.0.0.1",
            api_key_env="BETA_KEY",
            format="openai",
        ),
    ]
    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=custom,
        guard_enabled=True,
    )
    try:
        r_hold = httpx.post(
            f"{base}/p/alpha/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-wrap"},
            json={
                "model": "custom-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "secret alpha payload " * 30}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402, r_hold.text

        r_beta = httpx.post(
            f"{base}/p/beta/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-wrap"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_beta.status_code == 200, r_beta.text
        assert len(beta_cap) == 1
        assert b"secret alpha payload" not in beta_cap[0]["body"]
        store = PendingStore(str(tmp_path / "tpk_home" / "spend_guard.db"))
        held = store.get_by_session("sess-wrap")
        assert held is not None and held.status == "pending"
        assert len(alpha_cap) == 0
    finally:
        proxy.stop()
        alpha_srv.shutdown()
        beta_srv.shutdown()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_failed_credential_resolution_does_not_consume_pending_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Removing OPENAI_API_KEY before approving a /p/openai/ hold must return 401
    without consuming the pending approval; restoring the key then replays cleanly.
    """
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-cred-hold")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        r_hold = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-cred"},
            json={
                "model": "custom-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "important held prompt " * 30}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402, r_hold.text

        # Remove key before approving -> must fail 401 and leave hold pending!
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        r_missing = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-cred"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_missing.status_code == 401, r_missing.text
        assert len(oa_cap) == 0
        store = PendingStore(str(tmp_path / "tpk_home" / "spend_guard.db"))
        held = store.get_by_session("sess-cred")
        assert held is not None and held.status == "pending"

        # Restore key and approve -> original held payload replays cleanly!
        monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-cred-hold")
        r_ok = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-cred"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_ok.status_code == 200, r_ok.text
        assert len(oa_cap) == 1
        assert b"important held prompt" in oa_cap[0]["body"]
        assert store.get_by_session("sess-cred") is None
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_cross_model_negative_reply_on_named_route_does_not_discard_root_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A Phase 2b cross-model negative reply ('no') on /p/<provider>/ after a
    request_hook switches model A -> model B must NEVER discard an interactive
    root-route hold for (S, model B).
    """
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-cross-neg")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    def _switch_model_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        if data.get("model") == "model-a":
            data["model"] = "model-b"
            return (json.dumps(data).encode(), 10, 10, 0)
        return (body, 10, 10, 0)

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    proxy.request_hook = _switch_model_hook
    try:
        # 1. Seed a root-route pending hold for (sess-xneg, model-b) with no route scope.
        db_path = tmp_path / "tpk_home" / "spend_guard.db"
        store = PendingStore(str(db_path))
        root_hold = store.store(
            session_id="sess-xneg",
            provider="openai",
            model="model-b",
            projected_tokens=500,
            projected_cost_usd=0.05,
            body=json.dumps(
                {"model": "model-b", "messages": [{"role": "user", "content": "root held"}]}
            ).encode(),
            headers={"X-TokenPak-Session": "sess-xneg"},
            target_url=f"http://127.0.0.1:{oa_port}/v1/chat/completions",
            ttl_seconds=600,
        )

        # 2. Send "no" on /p/openai/ with model-a; request_hook switches it to model-b.
        r_no = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-xneg"},
            json={
                "model": "model-a",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "no"}],
            },
            timeout=5.0,
        )
        assert r_no.status_code == 200, r_no.text
        # Must forward upstream with switched model-b (NOT answer with guard cancel)
        # and leave root_hold pending!
        assert len(oa_cap) == 1
        assert json.loads(oa_cap[0]["body"])["model"] == "model-b"
        reloaded = store.get_by_id(root_hold.pending_id)
        assert reloaded is not None and reloaded.status == "pending"
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_dlp_redact_preserves_clean_binary_multipart_and_blocks_secret_binary_multipart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Under TOKENPAK_DLP_MODE=redact, a clean binary multipart upload to /p/openai/v1/files
    must arrive upstream bit-for-bit intact (zero UTF-8 replacement corruption), while a
    binary multipart upload containing a secret must fail closed with 403 and 0 upstream calls.
    """
    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-multipart-dlp")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
    )
    try:
        boundary = "----TokenPakBoundary123"
        raw_bin = b"\x89PNG\r\n\x1a\n\x00\x00\x80\xff\xfe\xfd"
        clean_multipart = (
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="purpose"\r\n\r\n'
                "assistants\r\n"
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="img.png"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
            + raw_bin
            + f"\r\n--{boundary}--\r\n".encode()
        )

        r_clean = httpx.post(
            f"{base}/p/openai/v1/files",
            headers={
                "Authorization": "Bearer tokenpak",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            content=clean_multipart,
            timeout=5.0,
        )
        assert r_clean.status_code == 200, r_clean.text
        assert len(oa_cap) == 1
        assert oa_cap[0]["body"] == clean_multipart
        assert raw_bin in oa_cap[0]["body"]

        fake_secret = "sk-ant-api03-" + ("B" * 40)
        secret_multipart = (
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="note"\r\n\r\n'
                f"leak {fake_secret}\r\n"
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="img.png"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
            + raw_bin
            + f"\r\n--{boundary}--\r\n".encode()
        )

        r_secret = httpx.post(
            f"{base}/p/openai/v1/files",
            headers={
                "Authorization": "Bearer tokenpak",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            content=secret_multipart,
            timeout=5.0,
        )
        assert r_secret.status_code == 403, r_secret.text
        assert "dlp_block_binary_redact" in r_secret.text
        assert len(oa_cap) == 1
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_durable_batch_reservation_sums_per_item_output_limits_and_costs(tmp_path: Path):
    """Durable reservations on Message Batches must sum per-item declared output
    limits and costs rather than capping at a single 32k request reservation.
    """
    from tokenpak.proxy.monitor import Monitor
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig
    from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

    db_path = tmp_path / "durable_batch.db"
    mon_path = tmp_path / "monitor.db"
    mon = Monitor(str(mon_path))
    cfg = TokenPakGuardConfig(
        enabled=True,
        reservations_enabled=True,
        audit_db_path=str(db_path),
        rolling_caps_enabled=True,
        rolling_caps_per_agent_max_tokens_total=50_000,
        rolling_caps_per_fleet_max_tokens_total=50_000,
        explicit_fleet_caps=("rolling_caps_per_fleet_max_tokens_total",),
    )
    store = ReservationStore(str(db_path), str(mon_path))
    try:
        acct = object.__new__(RequestAccounting)
        acct.config = cfg
        acct.store = store
        acct.ref = None
        acct.session_id = "sess-dbatch"
        acct.agent_id = "agent-dbatch"
        acct.owner_id = "owner-dbatch"

        batch_body = json.dumps(
            {
                "requests": [
                    {
                        "custom_id": f"r-{i}",
                        "params": {
                            "model": "claude-sonnet-4-6",
                            "max_tokens": 8192,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    }
                    for i in range(10)
                ]
            }
        ).encode()
        outcome = acct.admit(
            batch_body,
            "claude-sonnet-4-6",
            "req-dbatch-1",
            {"X-TokenPak-Session": "sess-dbatch", "X-TokenPak-Agent": "agent-dbatch"},
            target_url="https://api.anthropic.com/v1/messages/batches",
        )
        assert outcome is not None and outcome.http_status == 402
    finally:
        if hasattr(mon, "stop"):
            mon.stop()


def test_google_embed_and_openai_embeddings_enforce_guard_with_zero_output_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Google :embedContent and :batchEmbedContents must enter guard admission with
    accurate input estimation, and all embedding endpoints must project 0 output tokens.
    """
    from tokenpak.proxy.tokenpak_guard.estimator import estimate as guard_estimate

    emb_hello = json.dumps({"model": "text-embedding-3-small", "input": "hello"}).encode()
    est_hello = guard_estimate(
        emb_hello,
        "text-embedding-3-small",
        target_url="https://api.openai.com/v1/embeddings",
    )
    assert est_hello.projected_output_tokens == 0
    assert est_hello.projected_input_tokens < 10

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, gg_cap = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-emb-zero")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza" + "SyEmbedZeroOutKey")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "1000")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        # Tiny OpenAI embedding must pass under 1,000-token cap (no 4096/32000 output inflation).
        r_small = httpx.post(
            f"{base}/p/openai/v1/embeddings",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-emb-ok"},
            content=emb_hello,
            timeout=5.0,
        )
        assert r_small.status_code == 200, r_small.text
        assert len(oa_cap) == 1

        big_text = "embedding payload token " * 800  # > 1,500 tokens
        r_g1 = httpx.post(
            f"{base}/p/google/v1beta/models/text-embedding-004:embedContent?key=tokenpak",
            headers={"X-TokenPak-Session": "sess-gemb-1"},
            json={"model": "models/text-embedding-004", "content": {"parts": [{"text": big_text}]}},
            timeout=5.0,
        )
        assert r_g1.status_code == 402, r_g1.text

        r_g2 = httpx.post(
            f"{base}/p/google/v1beta/models/text-embedding-004:batchEmbedContents?key=tokenpak",
            headers={"X-TokenPak-Session": "sess-gemb-2"},
            json={
                "requests": [
                    {
                        "model": "models/text-embedding-004",
                        "content": {"parts": [{"text": big_text}]},
                    },
                    {
                        "model": "models/text-embedding-004",
                        "content": {"parts": [{"text": big_text}]},
                    },
                ]
            },
            timeout=5.0,
        )
        assert r_g2.status_code == 402, r_g2.text
        assert len(gg_cap) == 0
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_batch_context_limits_non_bypass_and_negative_max_tokens():
    """Verify: (1) non-batch body with requests: [] or [0] still counts messages and blocks;
    (2) legitimate large batches evaluate context per item (no false 200k hard stop);
    (3) mixed Haiku/Sonnet batch context checks are order-independent;
    (4) negative/bool per-item max_tokens cannot reduce batch cost or output.
    """
    from tokenpak.proxy.tokenpak_guard.estimator import estimate as guard_estimate
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig, decide

    cfg_default = TokenPakGuardConfig(enabled=True)

    # 1. Non-batch payload smuggling "requests": [] or [0] must NOT bypass messages count.
    huge_text = "word " * 1_100_000
    for extra in ([], [0]):
        smuggled = json.dumps(
            {
                "model": "claude-opus-4-7",
                "messages": [{"role": "user", "content": huge_text}],
                "requests": extra,
            }
        ).encode()
        est_smug = guard_estimate(smuggled, "claude-opus-4-7")
        assert est_smug.projected_input_tokens >= 1_000_000
        dec_smug = decide(est_smug, cfg_default, model_max_context_tokens=1_000_000)
        assert dec_smug.decision == "hard_block"

    # 2. Legitimate batch of 2 x 105k Haiku items (200k window each) must NOT hard-block.
    chunk_105k = "abcd " * 105_000
    two_haiku = json.dumps(
        {
            "requests": [
                {
                    "custom_id": f"h-{i}",
                    "params": {
                        "model": "claude-haiku-4-5",
                        "max_tokens": 128,
                        "messages": [{"role": "user", "content": chunk_105k}],
                    },
                }
                for i in range(2)
            ]
        }
    ).encode()
    est_2h = guard_estimate(two_haiku, "claude-haiku-4-5")
    assert est_2h.projected_input_tokens > 200_000
    dec_2h = decide(est_2h, cfg_default, model_max_context_tokens=200_000)
    assert dec_2h.decision in ("allow", "warn"), dec_2h

    # 3. Order independence on mixed Haiku (200k window) / Sonnet (1M window) batch at 50% threshold.
    cfg_50 = TokenPakGuardConfig(enabled=True, default_context_window_percent=50)
    haiku_item = {
        "custom_id": "h",
        "params": {
            "model": "claude-haiku-4-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": chunk_105k}],
        },
    }
    sonnet_item = {
        "custom_id": "s",
        "params": {
            "model": "claude-sonnet-4-6",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "small prompt"}],
        },
    }
    dec_hs = decide(
        guard_estimate(
            json.dumps({"requests": [haiku_item, sonnet_item]}).encode(), "claude-haiku-4-5"
        ),
        cfg_50,
        model_max_context_tokens=200_000,
    )
    dec_sh = decide(
        guard_estimate(
            json.dumps({"requests": [sonnet_item, haiku_item]}).encode(), "claude-sonnet-4-6"
        ),
        cfg_50,
        model_max_context_tokens=1_000_000,
    )
    assert dec_hs.decision == "block" and dec_sh.decision == "block"

    # 4. Negative or boolean per-item max_tokens cannot cancel batch cost.
    cfg_cost = TokenPakGuardConfig(enabled=True, block_cost_usd=0.5)
    valid_items = [
        {
            "custom_id": f"v-{i}",
            "params": {
                "model": "claude-opus-4-7",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": "alpha " * 5000}],
            },
        }
        for i in range(5)
    ]
    poisoned = [
        *valid_items,
        {
            "custom_id": "bad-neg",
            "params": {
                "model": "claude-opus-4-7",
                "max_tokens": -10_000_000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        },
        {
            "custom_id": "bad-bool",
            "params": {
                "model": "claude-opus-4-7",
                "max_tokens": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        },
    ]
    est_clean = guard_estimate(json.dumps({"requests": valid_items}).encode(), "claude-opus-4-7")
    est_poison = guard_estimate(json.dumps({"requests": poisoned}).encode(), "claude-opus-4-7")
    assert est_poison.projected_output_tokens > est_clean.projected_output_tokens
    assert est_poison.projected_cost_usd > est_clean.projected_cost_usd
    dec_poison = decide(est_poison, cfg_cost, model_max_context_tokens=1_000_000)
    assert dec_poison.decision == "block"


def test_missing_auth_header_and_case_variant_named_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify: (1) replying 'yes' with NO auth headers on /p/openai/ returns 401
    without consuming the pending hold; (2) case-variant /p/openai/v1/Chat/Completions
    and billed /p/openai/v1/images/generations enter guard admission.
    """
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-nohdr-hold")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        r_hold = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-nohdr"},
            json={
                "model": "custom-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "held prompt " * 30}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402, r_hold.text

        # Send "yes" with NO auth headers at all -> 401 BEFORE guard consumes the hold!
        r_nohdr = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={"X-TokenPak-Session": "sess-nohdr"},
            json={
                "model": "custom-model",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_nohdr.status_code == 401, r_nohdr.text
        store = PendingStore(str(tmp_path / "tpk_home" / "spend_guard.db"))
        held = store.get_by_session("sess-nohdr")
        assert held is not None and held.status == "pending"

        # Case-variant /Chat/Completions and billed /images/generations must enter guard (402).
        r_case = httpx.post(
            f"{base}/p/openai/v1/Chat/Completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-case"},
            json={
                "model": "custom-model",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "case test " * 30}],
            },
            timeout=5.0,
        )
        assert r_case.status_code == 402, r_case.text

        r_img = httpx.post(
            f"{base}/p/openai/v1/images/generations",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-img"},
            json={"model": "dall-e-3", "prompt": "draw a cat " * 30},
            timeout=5.0,
        )
        assert r_img.status_code == 402, r_img.text
        assert len(oa_cap) == 0
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_non_conversational_endpoints_never_hold_or_replay_on_yes_or_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Non-conversational endpoints (/embeddings, /completions) must NEVER enter
    conversational approval/replay: (1) embedding 'yes' after a blocked embedding
    never replays the blocked payload; (2) subsequent small completion after a
    blocked completion succeeds without waiting on or locking behind an expired hold;
    (3) expired conversational holds with no human text expire cleanly instead of
    permanently returning 402.
    """
    from tokenpak.proxy.tokenpak_guard.orchestrator import prepare_inbound
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, _ = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-nonconv")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        guard_enabled=True,
    )
    try:
        # 1. Blocked embedding stores NO pending hold; embedding "yes" forwards "yes" (never replays).
        big_emb = "sensitive document " * 150
        r_big = httpx.post(
            f"{base}/p/openai/v1/embeddings",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-nc-emb"},
            json={"model": "text-embedding-3-small", "input": big_emb},
            timeout=5.0,
        )
        assert r_big.status_code == 402, r_big.text
        store = PendingStore(str(tmp_path / "tpk_home" / "spend_guard.db"))
        assert store.get_by_session("sess-nc-emb") is None

        r_yes = httpx.post(
            f"{base}/p/openai/v1/embeddings",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-nc-emb"},
            json={"model": "text-embedding-3-small", "input": "yes"},
            timeout=5.0,
        )
        assert r_yes.status_code == 200, r_yes.text
        assert len(oa_cap) == 1
        assert b"sensitive document" not in oa_cap[0]["body"]
        assert b'"yes"' in oa_cap[0]["body"]

        # 2. Blocked legacy completion stores NO hold; follow-up tiny completion succeeds immediately.
        r_comp_big = httpx.post(
            f"{base}/p/openai/v1/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-nc-cmp"},
            json={
                "model": "gpt-3.5-turbo-instruct",
                "prompt": "long prompt " * 100,
                "max_tokens": 16,
            },
            timeout=5.0,
        )
        assert r_comp_big.status_code == 402, r_comp_big.text
        assert store.get_by_session("sess-nc-cmp") is None

        r_comp_small = httpx.post(
            f"{base}/p/openai/v1/completions",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-nc-cmp"},
            json={"model": "gpt-3.5-turbo-instruct", "prompt": "hi", "max_tokens": 5},
            timeout=5.0,
        )
        assert r_comp_small.status_code == 200, r_comp_small.text

        # 3. Direct unit check: expired conversational hold + non-human body discards expired hold.
        db_exp = tmp_path / "exp_nonhuman.db"
        exp_store = PendingStore(str(db_exp))
        exp_hold = exp_store.store(
            session_id="sess-exp-nh",
            provider="openai",
            model="gpt-4o",
            projected_tokens=100,
            projected_cost_usd=0.01,
            body=b'{"model":"gpt-4o","messages":[{"role":"user","content":"old"}]}',
            headers={"X-TokenPak-Session": "sess-exp-nh"},
            target_url="https://api.openai.com/v1/chat/completions",
            ttl_seconds=-1,
        )
        cfg_exp = TokenPakGuardConfig(enabled=True, audit_db_path=str(db_exp))
        prep = prepare_inbound(
            b'{"model":"gpt-4o","prompt":"tiny"}',
            "gpt-4o",
            "sess-exp-nh",
            {"X-TokenPak-Session": "sess-exp-nh"},
            config=cfg_exp,
        )
        assert prep.outcome is None and prep.context is not None
        assert prep.context.expired_to_discard == exp_hold.pending_id
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()


def test_batch_order_independence_total_caps_gemini_batch_and_audit_advisory(tmp_path: Path):
    """Verify: (1) mixed known/unknown batch context decisions are order-independent;
    (2) durable batch reservations are order-independent across Haiku/Opus;
    (3) large batches obey total block_tokens/hard_block_tokens;
    (4) Gemini :batchGenerateContent nested inline requests are measured;
    (5) session_state audit total includes headless_advisory rows.
    """
    from tokenpak.proxy.monitor import Monitor
    from tokenpak.proxy.tokenpak_guard.estimator import estimate as guard_estimate
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate as orch_evaluate
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig, decide
    from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore
    from tokenpak.proxy.tokenpak_guard.session_state import (
        session_cumulative_cost_from_audit,
    )

    # 1. Known + unknown model batch must yield identical decisions in both orders.
    cfg_default = TokenPakGuardConfig(enabled=True)
    haiku_small = {
        "custom_id": "h",
        "params": {
            "model": "claude-haiku-4-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}],
        },
    }
    unknown_210k = {
        "custom_id": "u",
        "params": {
            "model": "unknown-custom-model-xyz",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "abcd " * 210_000}],
        },
    }
    dec_hu = decide(
        guard_estimate(
            json.dumps({"requests": [haiku_small, unknown_210k]}).encode(), "claude-haiku-4-5"
        ),
        cfg_default,
        model_max_context_tokens=200_000,
    )
    dec_uh = decide(
        guard_estimate(
            json.dumps({"requests": [unknown_210k, haiku_small]}).encode(),
            "unknown-custom-model-xyz",
        ),
        cfg_default,
        model_max_context_tokens=None,
    )
    assert dec_hu.decision == dec_uh.decision, (dec_hu, dec_uh)

    # 2. Durable reservations for [Haiku, Opus] vs [Opus, Haiku] must reserve identical cost.
    haiku_it = {
        "custom_id": "h",
        "params": {
            "model": "claude-haiku-4-5",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hello world " * 50}],
        },
    }
    opus_it = {
        "custom_id": "o",
        "params": {
            "model": "claude-opus-4-7",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hello world " * 50}],
        },
    }
    costs: list[float] = []
    for idx, (order_items, first_model) in enumerate(
        (([haiku_it, opus_it], "claude-haiku-4-5"), ([opus_it, haiku_it], "claude-opus-4-7"))
    ):
        dbp = tmp_path / f"res_ord_{idx}.db"
        monp = tmp_path / f"mon_ord_{idx}.db"
        mon = Monitor(str(monp))
        try:
            st = ReservationStore(str(dbp), str(monp))
            acct = object.__new__(RequestAccounting)
            acct.config = TokenPakGuardConfig(
                enabled=True,
                reservations_enabled=True,
                audit_db_path=str(dbp),
                rolling_caps_enabled=True,
                rolling_caps_per_agent_max_cost_usd=100.0,
                rolling_caps_per_fleet_max_cost_usd=100.0,
            )
            acct.store = st
            acct.ref = None
            acct.session_id = f"sess-ord-{idx}"
            acct.agent_id = f"agent-ord-{idx}"
            acct.owner_id = f"owner-ord-{idx}"
            out = acct.admit(
                json.dumps({"requests": order_items}).encode(),
                first_model,
                f"req-ord-{idx}",
                {"X-TokenPak-Session": acct.session_id, "X-TokenPak-Agent": acct.agent_id},
                target_url="https://api.anthropic.com/v1/messages/batches",
            )
            assert out is None and acct.ref is not None
            import sqlite3 as _sq

            with _sq.connect(str(dbp)) as _rc:
                _row = _rc.execute(
                    "SELECT reserved_cost_usd FROM budget_reservations WHERE reservation_id = ?",
                    (acct.ref.reservation_id,),
                ).fetchone()
            assert _row is not None
            costs.append(round(float(_row[0]), 8))
        finally:
            if hasattr(mon, "stop"):
                mon.stop()
    assert costs[0] == costs[1], f"Order-dependent reservation costs: {costs}"

    # 3. Large known-context batch must honor total block_tokens and hard_block_tokens.
    cfg_tot = TokenPakGuardConfig(enabled=True, block_tokens=100_000, hard_block_tokens=300_000)
    batch_items_150k = [
        {
            "custom_id": f"s-{i}",
            "params": {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "word " * 40_000}],
            },
        }
        for i in range(4)
    ]
    est_tot = guard_estimate(
        json.dumps({"requests": batch_items_150k}).encode(), "claude-sonnet-4-6"
    )
    dec_soft = decide(est_tot, cfg_tot, model_max_context_tokens=1_000_000)
    assert dec_soft.decision == "block" and dec_soft.reason == "projected_tokens_exceeded"
    cfg_hard_tot = TokenPakGuardConfig(
        enabled=True, block_tokens=100_000, hard_block_tokens=120_000
    )
    dec_hard = decide(est_tot, cfg_hard_tot, model_max_context_tokens=1_000_000)
    assert (
        dec_hard.decision == "hard_block"
        and dec_hard.reason == "projected_tokens_exceed_hard_block"
    )

    # 4. Gemini :batchGenerateContent nested batch.input_config.requests.requests[].request
    gem_batch = json.dumps(
        {
            "batch": {
                "display_name": "test-batch",
                "input_config": {
                    "requests": {
                        "requests": [
                            {
                                "request": {
                                    "contents": [{"parts": [{"text": "gemini batch text " * 400}]}]
                                }
                            }
                            for _ in range(3)
                        ]
                    }
                },
            }
        }
    ).encode()
    est_gem = guard_estimate(
        gem_batch,
        "gemini-2.5-pro",
        target_url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:batchGenerateContent",
    )
    assert est_gem.projected_input_tokens > 2_000
    assert len(est_gem.batch_items) == 3

    # 5. Audit-based session total includes headless_advisory rows.
    adv_db = tmp_path / "adv_audit.db"
    adv_cfg = TokenPakGuardConfig(enabled=True, audit_db_path=str(adv_db))
    soft_body = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "word " * 95_000}]}
    ).encode()
    adv_out = orch_evaluate(
        soft_body,
        "gpt-4o",
        "sess-adv-sum",
        {},
        config=adv_cfg,
        target_url="https://api.openai.com/v1/chat/completions",
        headless=True,
    )
    assert adv_out.audit_event == "headless_advisory"
    import time as _time

    # Give background audit thread a brief moment to flush.
    total_usd = 0.0
    for _ in range(20):
        total_usd = session_cumulative_cost_from_audit("sess-adv-sum", audit_db_path=str(adv_db))
        if total_usd > 0.0:
            break
        _time.sleep(0.05)
    assert total_usd > 0.0


def test_strict_validation_wrapped_embed_keyless_bad_auth_and_post_dlp_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify: (1) strict request validation allows valid /p/openai/v1/responses,
    /p/openai/v1/responses/compact, and /p/anthropic/v1/messages/batches;
    (2) functools.wraps around tokenpak_guard.evaluate preserves zero-output embeddings;
    (3) malformed auth header on keyless custom provider returns 401 BEFORE guard hold;
    (4) post-transform DLP on binary/multipart body reports dlp_block_binary_redact.
    """
    import functools

    from tokenpak.proxy import tokenpak_guard as tg_mod
    from tokenpak.proxy.custom_providers import CustomProvider
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    oa_srv, oa_port, oa_cap = _start_multi_verb_upstream()
    an_srv, an_port, an_cap = _start_multi_verb_upstream()
    gg_srv, gg_port, _ = _start_multi_verb_upstream()
    local_srv, local_port, _ = _start_multi_verb_upstream()

    orig_eval = tg_mod.evaluate

    @functools.wraps(orig_eval)
    def _wrapped_eval(*args, **kwargs):
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(tg_mod, "evaluate", _wrapped_eval)
    monkeypatch.setenv("TOKENPAK_REQUEST_VALIDATION", "strict")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-strict-ok")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-strict-ok")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "1000")
    monkeypatch.setenv("TOKENPAK_GUARD_HEADLESS_ENFORCE_SOFT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")

    custom = [
        CustomProvider(
            name="ollama-local",
            endpoint=f"http://127.0.0.1:{local_port}",
            hostname="127.0.0.1",
            api_key_env="",
            format="openai",
        )
    ]
    proxy, base = _start_proxy(
        tmp_path,
        monkeypatch,
        openai_port=oa_port,
        anthropic_port=an_port,
        google_port=gg_port,
        custom_providers=custom,
        guard_enabled=True,
    )
    try:
        # 1. Strict validation allows valid /responses, /responses/compact, and /messages/batches.
        r_resp = httpx.post(
            f"{base}/p/openai/v1/responses",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "input": "hi", "max_output_tokens": 16},
            timeout=5.0,
        )
        assert r_resp.status_code == 200, r_resp.text

        r_cmp = httpx.post(
            f"{base}/p/openai/v1/responses/compact",
            headers={"Authorization": "Bearer tokenpak"},
            json={"model": "gpt-4o", "input": "hi", "max_output_tokens": 16},
            timeout=5.0,
        )
        assert r_cmp.status_code == 200, r_cmp.text

        r_batch = httpx.post(
            f"{base}/p/anthropic/v1/messages/batches",
            headers={"x-api-key": "tokenpak"},
            json={
                "requests": [
                    {
                        "custom_id": "r1",
                        "params": {
                            "model": "claude-sonnet-4-6",
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    }
                ]
            },
            timeout=5.0,
        )
        assert r_batch.status_code == 200, r_batch.text
        assert len(an_cap) == 1

        # 2. Wrapped evaluate() preserves target_url -> tiny embedding passes under 1000 cap.
        r_emb = httpx.post(
            f"{base}/p/openai/v1/embeddings",
            headers={"Authorization": "Bearer tokenpak", "X-TokenPak-Session": "sess-wemb"},
            json={"model": "text-embedding-3-small", "input": "hello"},
            timeout=5.0,
        )
        assert r_emb.status_code == 200, r_emb.text

        # 3. Malformed Authorization on keyless custom provider returns 401 BEFORE guard hold.
        r_hold = httpx.post(
            f"{base}/p/ollama-local/v1/chat/completions",
            headers={"X-TokenPak-Session": "sess-keyless"},
            json={
                "model": "llama3",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "big prompt " * 600}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402, r_hold.text
        r_bad_auth = httpx.post(
            f"{base}/p/ollama-local/v1/chat/completions",
            headers={"Authorization": "Basic dXNlcjpwYXNz", "X-TokenPak-Session": "sess-keyless"},
            json={
                "model": "llama3",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r_bad_auth.status_code == 401, r_bad_auth.text
        store = PendingStore(str(tmp_path / "tpk_home" / "spend_guard.db"))
        held = store.get_by_session("sess-keyless")
        assert held is not None and held.status == "pending"

        # 4. Post-transform DLP on binary/multipart body reports dlp_block_binary_redact.
        proxy.stop()
        monkeypatch.setattr(tg_mod, "evaluate", orig_eval)
        monkeypatch.setenv("TOKENPAK_REQUEST_VALIDATION", "off")
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
        fake_secret = "sk-ant-api03-" + ("C" * 40)

        def _inject_secret_hook(
            body: bytes, _model: str, _trace: Any
        ) -> tuple[bytes, int, int, int]:
            return (body + f"\r\n{fake_secret}".encode(), 10, 10, 0)

        proxy, base = _start_proxy(
            tmp_path / "post_dlp_bin",
            monkeypatch,
            openai_port=oa_port,
            anthropic_port=an_port,
            google_port=gg_port,
            guard_enabled=False,
        )
        proxy.request_hook = _inject_secret_hook
        boundary = "----TokenPakPostBin"
        raw_bin = b"\x89PNG\r\n\x1a\n\x80\xff\xfe"
        clean_mp = (
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="a.png"\r\n\r\n'
            ).encode()
            + raw_bin
            + f"\r\n--{boundary}--\r\n".encode()
        )
        oa_before = len(oa_cap)
        r_post_bin = httpx.post(
            f"{base}/p/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer tokenpak",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            content=clean_mp,
            timeout=5.0,
        )
        assert r_post_bin.status_code == 403, r_post_bin.text
        assert "dlp_block_binary_redact" in r_post_bin.text
        assert len(oa_cap) == oa_before
    finally:
        proxy.stop()
        oa_srv.shutdown()
        an_srv.shutdown()
        gg_srv.shutdown()
        local_srv.shutdown()
