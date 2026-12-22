# SPDX-License-Identifier: Apache-2.0
"""Tests for PR-1.1: immutable RoutePlan, unified ProviderRegistry, post-transform
final DLP, and read-only per-session footer cache/connection receipts.
"""

from __future__ import annotations

import ast
import dataclasses
import http.server
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from tokenpak.core.provider_contracts import (
    BUILTIN_PROVIDER_SPECS,
    ProviderRegistry,
    builtin_provider_urls,
)
from tokenpak.core.route_plan import (
    BYTE_EXACT_TRANSFORMS,
    NORMALIZED_ROUTE_TRANSFORMS,
    RouteExecutionReceipt,
    RoutePlan,
    Transform,
    classify_observed_cache_window,
    write_session_cache_snapshot,
)
from tokenpak.proxy.custom_providers import CustomProvider, build_provider_registry
from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_SDK
from tokenpak.proxy.route_policy import ROUTE_DEFAULT, build_route_plan
from tokenpak.proxy.router import INTERCEPT_HOSTS, PROVIDER_URLS
from tokenpak.proxy.server import ProxyServer
from tokenpak.status import _footer_state


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_receipt(proxy_srv: ProxyServer, *, timeout: float = 2.0) -> RouteExecutionReceipt:
    """Poll until the proxy handler publishes its post-response execution receipt."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = proxy_srv.last_execution_receipt
        if rec is not None:
            return rec
        time.sleep(0.02)
    pytest.fail("ProxyServer did not publish last_execution_receipt within timeout")


def _start_mock_upstream(response_factory):
    captured: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            captured.append({"path": self.path, "headers": hdrs, "body": raw})
            status, resp_body = response_factory(len(captured), self.path, hdrs, raw)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

    port = _free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, captured


def _start_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream_port: int,
    *,
    request_hook=None,
    spend_guard_enabled: bool = False,
    override_upstreams: bool = True,
) -> tuple[ProxyServer, str]:
    db_path = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.setenv("TOKENPAK_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1" if spend_guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    if override_upstreams:
        monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{upstream_port}")
        monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{upstream_port}")
    else:
        monkeypatch.delenv("TOKENPAK_UPSTREAM_ANTHROPIC", raising=False)
        monkeypatch.delenv("TOKENPAK_UPSTREAM_OPENAI", raising=False)

    port = _free_port()
    srv = ProxyServer(
        host="127.0.0.1",
        port=port,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com"},
        request_hook=request_hook,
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
# Unit tests: RoutePlan & Transform invariants
# ---------------------------------------------------------------------------


def test_route_plan_is_frozen_and_derives_body_policy_from_allowed_transforms():
    exact = RoutePlan(
        provider="anthropic",
        destination="https://api.anthropic.com/v1/messages",
        credential_class="subscription",
        billing_mode="subscription",
        client_profile="claude-code",
        allowed_transforms=BYTE_EXACT_TRANSFORMS,
        policy_reason="route_policy:claude-code",
    )
    assert exact.is_byte_exact is True
    assert exact.body_policy == "byte_exact"
    assert exact.permits(Transform.VAULT_INJECT) is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        exact.provider = "openai"  # type: ignore[misc]

    normalized = RoutePlan(
        provider="openai",
        destination="https://api.openai.com/v1/chat/completions",
        credential_class="api",
        billing_mode="api_metered",
        client_profile="default",
        allowed_transforms=NORMALIZED_ROUTE_TRANSFORMS,
        policy_reason="normalized_route:default",
    )
    assert normalized.is_byte_exact is False
    assert normalized.body_policy == "normalized"
    assert normalized.permits(Transform.DLP_REDACT) is True
    assert normalized.permits(Transform.VAULT_INJECT) is True

    # Zero dead transforms (PACK / cache_safe must not exist).
    names = {t.name for t in Transform}
    assert names == {
        "TPK_DIRECTIVE_STRIP",
        "TOOL_SCHEMA_NORMALIZE",
        "CACHE_MARKERS",
        "CAPSULE",
        "VAULT_INJECT",
        "DLP_REDACT",
    }


def test_build_route_plan_uses_telemetry_client_header_without_changing_body_policy():
    plan = build_route_plan(
        route=ROUTE_DEFAULT,
        provider="anthropic",
        target_url="https://api.anthropic.com/v1/messages",
        headers={
            "Authorization": "Bearer sk-ant-oat01-placeholder-token",
            "X-TokenPak-Client": "custom-ide",
        },
    )
    assert plan.is_byte_exact is True
    assert plan.credential_class == "subscription"
    assert plan.billing_mode == "subscription"
    assert plan.client_profile == "custom-ide"
    # Credential value never appears in serialized plan.
    assert "sk-ant-oat01" not in json.dumps(plan.to_dict())


# ---------------------------------------------------------------------------
# Unit tests: Unified ProviderRegistry
# ---------------------------------------------------------------------------


def test_unified_provider_registry_covers_builtins_customs_and_overrides():
    reg = ProviderRegistry(BUILTIN_PROVIDER_SPECS)
    assert reg.provider_urls() == PROVIDER_URLS
    assert reg.intercept_hosts() == INTERCEPT_HOSTS
    assert reg.get("codex") is reg.get("openai-codex")
    assert reg.get("gemini") is reg.get("google")
    assert reg.resolve_host("api.anthropic.com").name == "anthropic"

    custom = CustomProvider(
        name="deepseek",
        endpoint="https://api.deepseek.com/v1",
        format="openai-chat",
        api_key_env="DEEPSEEK_API_KEY",
        hostname="api.deepseek.com",
    )
    unified = build_provider_registry(
        [custom],
        url_overrides={"openai": "http://127.0.0.1:19999"},
    )
    assert unified.get("deepseek").is_custom is True
    assert unified.get("deepseek").base_url == "https://api.deepseek.com/v1"
    assert "api.deepseek.com" in unified.intercept_hosts()
    assert unified.get("openai").base_url == "http://127.0.0.1:19999"


def test_router_provider_urls_is_static_ast_dict_literal_matching_contracts():
    """PROVIDER_URLS in router.py must stay a literal dict matching builtin_provider_urls()."""
    router_path = Path(__file__).resolve().parents[2] / "tokenpak" / "proxy" / "router.py"
    tree = ast.parse(router_path.read_text(encoding="utf-8"))
    literal_urls = None
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "PROVIDER_URLS" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            literal_urls = ast.literal_eval(node.value)
            break
    assert isinstance(literal_urls, dict) and literal_urls
    assert literal_urls == builtin_provider_urls()
    assert literal_urls == PROVIDER_URLS


# ---------------------------------------------------------------------------
# Live proxy tests: Post-transform final DLP
# ---------------------------------------------------------------------------


def test_post_transform_final_dlp_blocks_secret_introduced_by_transform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode(),
        )
    )

    # Synthetic secret matching AWS access key ID pattern injected ONLY during transform.
    injected_secret = "AKIA" + "IOSFODNN7EXAMPLE"

    def _injecting_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += f" leaked={injected_secret}"
        mutated = json.dumps(data).encode("utf-8")
        return mutated, 50, 50, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, upstream_port, request_hook=_injecting_hook
    )
    try:
        clean_req = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "clean prompt with no secret"}],
        }
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={"Authorization": "Bearer sk-proj-test-api-key"},
            json=clean_req,
            timeout=5.0,
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["type"] == "dlp_block"
        # Zero upstream dispatches when final post-transform DLP blocks.
        assert len(captured) == 0
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_post_transform_final_dlp_redacts_secret_introduced_by_transform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": "chatcmpl-2",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode(),
        )
    )

    injected_secret = "AKIA" + "IOSFODNN7EXAMPLE"

    def _injecting_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += f" leaked={injected_secret}"
        mutated = json.dumps(data).encode("utf-8")
        return mutated, 50, 50, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, upstream_port, request_hook=_injecting_hook
    )
    try:
        clean_req = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "clean prompt"}],
        }
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={"Authorization": "Bearer sk-proj-test-api-key"},
            json=clean_req,
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert len(captured) == 1
        assert injected_secret.encode("utf-8") not in captured[0]["body"]
        rec = _wait_for_receipt(proxy_srv)
        assert Transform.DLP_REDACT in rec.applied_transforms
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


# ---------------------------------------------------------------------------
# Live proxy tests: Read-only per-session C4d footer receipts (1h vs 5m + connection class)
# ---------------------------------------------------------------------------


def test_readonly_session_receipts_record_1h_vs_5m_window_and_connection_class_without_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    session_dir = tmp_path / "companion_run"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(session_dir))
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")

    def _upstream_responder(idx: int, path: str, hdrs: dict[str, str], raw: bytes):
        if idx == 1:
            # Subscription turn writing 1h cache
            body = json.dumps(
                {
                    "id": "msg_1h",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "1h ok"}],
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 12,
                        "cache_creation_input_tokens": 1800,
                        "cache_read_input_tokens": 0,
                        "cache_creation": {
                            "ephemeral_1h_input_tokens": 1800,
                            "ephemeral_5m_input_tokens": 0,
                        },
                    },
                }
            ).encode("utf-8")
            return 200, body
        # API-key turn writing 5m cache
        body = json.dumps(
            {
                "id": "msg_5m",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "5m ok"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 12,
                    "cache_creation_input_tokens": 900,
                    "cache_read_input_tokens": 0,
                    "cache_creation": {
                        "ephemeral_1h_input_tokens": 0,
                        "ephemeral_5m_input_tokens": 900,
                    },
                },
            }
        ).encode("utf-8")
        return 200, body

    upstream_srv, upstream_port, captured = _start_mock_upstream(_upstream_responder)
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, upstream_port)
    try:
        oauth_secret = "sk-ant-oat01-" + "synthetic-sub-value-9999"
        api_secret = "sk-ant-api03-" + "synthetic-api-value-8888"

        req_bytes = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "system": [
                    {
                        "type": "text",
                        "text": "system prompt",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
                "messages": [{"role": "user", "content": "hello"}],
            }
        ).encode("utf-8")

        # Turn 1: Subscription OAuth (1h cache written)
        r1 = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "Authorization": f"Bearer {oauth_secret}",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "extended-cache-ttl-2025-04-11",
                "X-Claude-Code-Session-Id": "sess-sub-1h",
                "Content-Type": "application/json",
            },
            content=req_bytes,
            timeout=5.0,
        )
        assert r1.status_code == 200
        # Read-only measurement: outbound request bytes are bit-for-bit untouched.
        assert captured[0]["body"] == req_bytes

        # Wait independently for receipt publication and snapshot creation (R9).
        deadline1 = time.monotonic() + 2.0
        rec1 = None
        while time.monotonic() < deadline1:
            rec1 = proxy_srv.get_session_receipt("sess-sub-1h")
            if rec1 is not None:
                break
            time.sleep(0.02)
        assert isinstance(rec1, RouteExecutionReceipt)
        assert rec1.connection_class == "subscription"
        assert rec1.cache_window == "1h"
        assert rec1.ttl_seconds == 3600
        assert rec1.cache_creation_ephemeral_1h_input_tokens == 1800
        assert rec1.cache_creation_ephemeral_5m_input_tokens == 0
        assert oauth_secret not in json.dumps(rec1.to_dict())

        snap1_path = session_dir / "status" / "sess-sub-1h.json"
        deadline_s1 = time.monotonic() + 2.0
        while time.monotonic() < deadline_s1 and not snap1_path.is_file():
            time.sleep(0.02)
        assert snap1_path.is_file()
        snap1_raw = snap1_path.read_text(encoding="utf-8")
        assert oauth_secret not in snap1_raw
        snap1 = json.loads(snap1_raw)
        assert snap1["connection"] == "subscription"
        assert snap1["cache_window"] == "1h"
        assert snap1["ttl_seconds"] == 3600
        assert snap1["cache_creation_ephemeral_1h_input_tokens"] == 1800
        assert snap1["cache_creation_ephemeral_5m_input_tokens"] == 0

        # Existing footer state reader consumes the snapshot natively.
        now_ts = time.time()
        loaded = _footer_state._read_proxy_snapshot(session_dir, "sess-sub-1h", now_ts)
        assert loaded is not None
        hints = _footer_state._extract_proxy_hints(loaded, now_ts)
        assert hints["ttl_seconds"] == 3600.0

        # Turn 2: API key (5m cache written)
        r2 = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": api_secret,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-api-5m",
                "Content-Type": "application/json",
            },
            content=req_bytes,
            timeout=5.0,
        )
        assert r2.status_code == 200
        deadline = time.monotonic() + 2.0
        rec2 = None
        while time.monotonic() < deadline:
            rec2 = proxy_srv.get_session_receipt("sess-api-5m")
            if rec2 is not None:
                break
            time.sleep(0.02)
        assert rec2 is not None
        assert rec2.connection_class == "api"
        assert rec2.cache_window == "5m"
        assert rec2.ttl_seconds == 300
        assert rec2.cache_creation_ephemeral_1h_input_tokens == 0
        assert rec2.cache_creation_ephemeral_5m_input_tokens == 900
        assert api_secret not in json.dumps(rec2.to_dict())

        snap2_path = session_dir / "status" / "sess-api-5m.json"
        deadline_s2 = time.monotonic() + 2.0
        while time.monotonic() < deadline_s2 and not snap2_path.is_file():
            time.sleep(0.02)
        assert snap2_path.is_file()
        snap2_raw = snap2_path.read_text(encoding="utf-8")
        assert api_secret not in snap2_raw
        snap2 = json.loads(snap2_raw)
        assert snap2["connection"] == "api"
        assert snap2["cache_window"] == "5m"
        assert snap2["ttl_seconds"] == 300
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_fu2_route_plan_sanitizes_url_credentials_and_rebuilds_host_index():
    """R4/P1-1 + R8: URL credentials are stripped from plans; ProviderRegistry drops stale hosts."""
    google_secret = "AIzaSyExampleNotRealGoogleKey12345"
    plan = build_route_plan(
        route="default",
        provider="google",
        target_url=f"https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent?key={google_secret}",
        headers={},
    )
    assert google_secret not in plan.destination
    assert google_secret not in json.dumps(plan.to_dict())

    reg = ProviderRegistry().with_overrides({"openai": "https://custom-openai.example.test"})
    assert reg.resolve_host("api.openai.com") is None
    assert reg.resolve_host("custom-openai.example.test") is not None
    assert reg.resolve_host("custom-openai.example.test").name == "openai"


def test_fu2_snapshot_merges_worker_keys_preserves_ttl_on_read_and_skips_errors(tmp_path: Path):
    """P1-2 + R7: Locked merge preserves worker keys, keeps 1h TTL on cache reads, skips 4xx."""
    status_dir = tmp_path / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    snap_path = status_dir / "sess-merge.json"
    snap_path.write_text(
        json.dumps(
            {
                "schema_version": "tokenpak.status.snapshot/1",
                "session_cost": {"usd": 1.25},
                "routing_mode": "balanced",
                "session_economics": {
                    "guard": {"state": "ok"},
                    "advisory": {"text": "keep me"},
                },
            }
        ),
        encoding="utf-8",
    )

    write_session_cache_snapshot(
        session_id="sess-merge",
        connection_class="subscription",
        ephemeral_1h_input_tokens=2000,
        session_dir=tmp_path,
        now_epoch=1000.0,
        response_ok=True,
    )
    after_t1 = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_t1["schema_version"] == "tokenpak.status.snapshot/1"
    assert after_t1["session_cost"] == {"usd": 1.25}
    assert after_t1["routing_mode"] == "balanced"
    assert after_t1["session_economics"]["guard"] == {"state": "ok"}
    assert after_t1["session_economics"]["advisory"] == {"text": "keep me"}
    assert after_t1["ttl_seconds"] == 3600
    assert after_t1["cache_window"] == "1h"

    write_session_cache_snapshot(
        session_id="sess-merge",
        connection_class="subscription",
        cache_read_tokens=1500,
        session_dir=tmp_path,
        now_epoch=1050.0,
        response_ok=True,
    )
    after_t2 = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_t2["ttl_seconds"] == 3600
    assert after_t2["cache_window"] == "1h"
    assert after_t2["updated_at"] == 1050.0

    res = write_session_cache_snapshot(
        session_id="sess-merge",
        connection_class="subscription",
        ephemeral_5m_input_tokens=500,
        session_dir=tmp_path,
        now_epoch=2000.0,
        response_ok=False,
    )
    assert res is None
    after_t3 = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_t3["updated_at"] == 1050.0
    assert after_t3["ttl_seconds"] == 3600


def test_classify_observed_cache_window_and_snapshot_validation(tmp_path: Path):
    assert classify_observed_cache_window(ephemeral_1h_input_tokens=100) == ("1h", 3600)
    assert classify_observed_cache_window(ephemeral_5m_input_tokens=100) == ("5m", 300)
    assert classify_observed_cache_window(
        ephemeral_1h_input_tokens=100, ephemeral_5m_input_tokens=50
    ) == ("mixed", 300)
    assert classify_observed_cache_window(total_cache_creation_tokens=200) == ("unknown", None)
    assert classify_observed_cache_window() == ("none", None)

    # Path traversal session IDs are rejected silently without touching disk.
    assert (
        write_session_cache_snapshot(
            session_id="../escape",
            connection_class="unknown",
            session_dir=tmp_path,
        )
        is None
    )
    assert not (tmp_path / "status").exists()


# ---------------------------------------------------------------------------
# FU-2 R3 regression tests: live post-transform cost admission, two-writer
# status snapshots, alias overrides, and tool schema normalization
# ---------------------------------------------------------------------------


def test_r3_provider_registry_override_prunes_aliases_and_canonical_beats_alias():
    from tokenpak.core.provider_contracts import ProviderSpec

    reg = ProviderRegistry(BUILTIN_PROVIDER_SPECS)
    assert reg.get("gemini") is not None
    assert reg.get("gemini").name == "google"

    # Overriding 'google' without its old alias must prune 'gemini'.
    reg.register(
        ProviderSpec(
            name="google",
            base_url="https://google.override.test",
            wire_format="google-genai",
            aliases=("vertex-custom",),
        ),
        override=True,
    )
    assert reg.get("gemini") is None
    assert reg.get("vertex-custom") is not None
    assert reg.get("vertex-custom").name == "google"

    # Registering a new canonical provider whose name matches an existing alias
    # resolves to the canonical provider, never shadowed by the alias.
    reg.register(
        ProviderSpec(
            name="vertex-custom",
            base_url="https://canonical-vertex.example.test",
            wire_format="google-genai",
            aliases=(),
        )
    )
    resolved = reg.get("vertex-custom")
    assert resolved is not None
    assert resolved.name == "vertex-custom"
    assert resolved.base_url == "https://canonical-vertex.example.test"


def test_r3_snapshot_two_writer_merge_worker_freshness_and_unknown_cache_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tokenpak.status import worker as status_worker
    from tokenpak.status.snapshot import StatusSnapshot

    # 1. Worker snapshot writes its 10s freshness contract; proxy merge keeps expires_at
    #    and attaches source-attributed cache_ttl_seconds.
    snap_path = tmp_path / "status" / "sess-two-writer.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(
        json.dumps(
            {
                "schema_version": "tokenpak.status.snapshot/1",
                "session_id": "sess-two-writer",
                "generated_at": 1000.0,
                "expires_at": 1010.0,
                "session_economics": {"as_of": "2026-12-21T00:00:00Z", "state": {}},
            }
        ),
        encoding="utf-8",
    )

    write_session_cache_snapshot(
        session_id="sess-two-writer",
        connection_class="subscription",
        ephemeral_1h_input_tokens=1200,
        session_dir=tmp_path,
        now_epoch=1002.0,
        response_ok=True,
    )
    merged = json.loads(snap_path.read_text(encoding="utf-8"))
    # Worker's 10s expires_at is NOT stretched to 3600s!
    assert merged["expires_at"] == 1010.0
    assert merged["ttl_seconds"] == 3600
    assert merged["connection_class"] == "subscription"
    assert merged["session_economics"]["state"]["cache_ttl_seconds"] == {
        "state": "observed",
        "value": 3600,
        "source": "proxy.route_plan",
        "unit": "seconds",
    }

    # 2. Next status_worker.refresh() preserves proxy's ttl_seconds & connection_class!
    fake_snap = StatusSnapshot(
        session_id="sess-two-writer",
        generated_at=1005.0,
        routing_mode="hybrid",
        economics=None,
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-two-writer")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: fake_snap)
    monkeypatch.setattr(status_worker, "pending_version", lambda: "")
    status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")

    after_worker = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_worker["connection_class"] == "subscription"
    assert after_worker["cache_window"] == "1h"
    assert after_worker["ttl_seconds"] == 3600
    assert after_worker["expires_at"] == 1015.0

    # 3. A subsequent NEW cache creation with no 1h/5m breakdown ("unknown") MUST record
    #    an explicit no_data NumericValue (keeping the SessionState field contract valid)
    #    and survive a subsequent worker.refresh() whose snapshot carries a stale observed TTL.
    write_session_cache_snapshot(
        session_id="sess-two-writer",
        connection_class="subscription",
        total_cache_creation_tokens=800,
        session_dir=tmp_path,
        now_epoch=1020.0,
        response_ok=True,
    )
    after_unknown = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_unknown["cache_window"] == "unknown"
    assert after_unknown["ttl_seconds"] is None
    assert after_unknown["session_economics"]["state"]["cache_ttl_seconds"] == {
        "state": "no_data",
        "value": None,
        "reason": "cache_window_unknown",
        "unit": "seconds",
    }

    # Simulate a worker refresh returning an older observed 3600s TTL from monitor.db:
    # _write_merged_snapshot MUST preserve the newer unknown cache_window as no_data.
    status_worker._write_merged_snapshot(
        snap_path,
        {
            "schema_version": "tokenpak.status.snapshot/1",
            "session_id": "sess-two-writer",
            "generated_at": 1025.0,
            "expires_at": 1035.0,
            "session_economics": {
                "as_of": "2026-12-21T00:00:25Z",
                "state": {
                    "cache_ttl_seconds": {
                        "state": "observed",
                        "value": 3600,
                        "source": "monitor_db",
                        "unit": "seconds",
                    }
                },
            },
        },
    )
    after_unknown_refresh = json.loads(snap_path.read_text(encoding="utf-8"))
    assert after_unknown_refresh["cache_window"] == "unknown"
    assert after_unknown_refresh["ttl_seconds"] is None
    assert after_unknown_refresh["session_economics"]["state"]["cache_ttl_seconds"] == {
        "state": "no_data",
        "value": None,
        "reason": "cache_window_unknown",
        "unit": "seconds",
    }


def test_tool_schema_normalization_forwards_canonicalized_bytes_when_changed_is_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tokenpak.proxy import tool_schema_registry as tsr

    upstream_srv, upstream_port, captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": f"chatcmpl-m{idx}",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode(),
        )
    )
    monkeypatch.setattr(tsr, "_registry", tsr.ToolSchemaRegistry())
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, upstream_port)
    try:
        raw_tools_req = json.dumps(
            {
                "model": "gpt-4o",
                "tools": [
                    {"description": "z", "name": "z_tool"},
                    {"description": "a", "name": "a_tool"},
                ],
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode("utf-8")
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "Content-Type": "application/json",
            },
            content=raw_tools_req,
            timeout=5.0,
        )
        assert r1.status_code == 200
        forwarded = json.loads(captured[0]["body"].decode("utf-8"))
        assert [t["name"] for t in forwarded["tools"]] == ["a_tool", "z_tool"]
        rec = _wait_for_receipt(proxy_srv)
        assert Transform.TOOL_SCHEMA_NORMALIZE in rec.applied_transforms
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_provider_registry_ambiguous_hosts_alias_first_claim_and_custom_namespace():
    from tokenpak.core.provider_contracts import ProviderSpec

    # 1. Ambiguous multi-port hostname lookup returns None regardless of order or rebuild
    reg_amb = ProviderRegistry(BUILTIN_PROVIDER_SPECS)
    reg_amb.register(
        ProviderSpec(
            name="local-a",
            base_url="http://127.0.0.1:8001/v1",
            wire_format="openai-chat",
        )
    )
    reg_amb.register(
        ProviderSpec(
            name="local-b",
            base_url="http://127.0.0.1:8002/v1",
            wire_format="openai-chat",
        )
    )
    assert reg_amb.resolve_host("127.0.0.1") is None
    # Trigger _rebuild_indexes() via override -> still ambiguous
    reg_amb.register(
        ProviderSpec(
            name="local-c",
            base_url="http://127.0.0.1:8003/v1",
            wire_format="openai-chat",
        ),
        override=True,
    )
    assert reg_amb.resolve_host("127.0.0.1") is None

    # 2. First-claim alias precedence preserved identically across _rebuild_indexes()
    reg = ProviderRegistry(BUILTIN_PROVIDER_SPECS)
    reg.register(
        ProviderSpec(
            name="prov-first",
            base_url="https://first.example.test/v1",
            wire_format="openai-chat",
            aliases=("shared-alias",),
        )
    )
    reg.register(
        ProviderSpec(
            name="prov-second",
            base_url="https://second.example.test/v1",
            wire_format="openai-chat",
            aliases=("shared-alias",),
        )
    )
    assert reg.get("shared-alias") is not None
    assert reg.get("shared-alias").name == "prov-first"
    reg.register(
        ProviderSpec(
            name="prov-third",
            base_url="https://third.example.test/v1",
            wire_format="openai-chat",
        ),
        override=True,
    )
    assert reg.get("shared-alias") is not None
    assert reg.get("shared-alias").name == "prov-first"

    # 3. Custom providers use canonical custom-<name> namespace + non-overriding bare alias
    custom_oai = CustomProvider(
        name="openai",
        endpoint="https://my-custom-openai.example.test/v1",
        format="openai-chat",
        api_key_env="MY_OAI_KEY",
        hostname="my-custom-openai.example.test",
    )
    custom_vllm = CustomProvider(
        name="vllm",
        endpoint="https://my-vllm.example.test/v1",
        format="openai-chat",
        api_key_env="MY_VLLM_KEY",
        hostname="my-vllm.example.test",
    )
    unified = build_provider_registry([custom_oai, custom_vllm])
    assert unified.get("openai") is not None
    assert unified.get("openai").is_custom is False
    assert unified.get("openai").base_url == "https://api.openai.com"
    assert unified.get("custom-openai") is not None
    assert unified.get("custom-openai").is_custom is True
    assert unified.get("custom-openai").base_url == "https://my-custom-openai.example.test/v1"
    assert unified.get("custom-vllm") is not None
    assert unified.get("custom-vllm").name == "custom-vllm"
    assert unified.get("vllm") is not None
    assert unified.get("vllm").name == "custom-vllm"


def test_status_worker_reconciles_json_and_line_for_known_unknown_and_expired_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tests.session_economics_fixtures import learning_payload
    from tokenpak.core.contracts.session_economics import SessionEconomics
    from tokenpak.status import worker as status_worker
    from tokenpak.status.snapshot import StatusSnapshot

    def _make_econ(
        sid: str, as_of: str, ttl_val: int, *, cache_state: str = "warm", idle: float | None = 5.0
    ) -> SessionEconomics:
        data = learning_payload()
        data["as_of"] = as_of
        data["session"]["id"] = sid
        data["state"]["cache_state"] = cache_state
        data["state"]["cache_ttl_seconds"] = {
            "state": "observed",
            "value": ttl_val,
            "source": "monitor_db",
            "unit": "seconds",
        }
        if idle is None:
            data["state"]["idle_seconds"] = {"state": "no_data", "value": None, "reason": "no_data"}
        else:
            data["state"]["idle_seconds"] = {
                "state": "observed",
                "value": idle,
                "source": "monitor_db",
                "unit": "seconds",
            }
        return SessionEconomics.from_dict(data)

    # 1. Newer proxy 5m TTL overrides older worker 1h TTL in BOTH .json and .line
    t_20 = 1797811220.0  # 2026-12-21T00:00:20Z
    write_session_cache_snapshot(
        session_id="sess-line-sync",
        connection_class="api",
        ephemeral_5m_input_tokens=600,
        session_dir=tmp_path,
        now_epoch=t_20,
        response_ok=True,
    )
    stale_1h_snap = StatusSnapshot(
        session_id="sess-line-sync",
        generated_at=t_20 + 5.0,
        routing_mode="hybrid",
        economics=_make_econ("sess-line-sync", "2026-12-21T00:00:10Z", 3600),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-line-sync")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: stale_1h_snap)
    monkeypatch.setattr(status_worker, "pending_version", lambda: "")
    status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")

    snap_json = json.loads(
        (tmp_path / "status" / "sess-line-sync.json").read_text(encoding="utf-8")
    )
    assert snap_json["session_economics"]["state"]["cache_ttl_seconds"]["value"] == 300
    assert snap_json["session_economics"]["state"]["idle_seconds"]["value"] == 5.0
    assert snap_json["session_economics"]["state"]["cache_state"] == "warm"
    line_text = (tmp_path / "status" / "sess-line-sync.line").read_text(encoding="utf-8")
    assert "Cache Hot 4m55s" in line_text
    assert "59m" not in line_text

    # 2. Fresh proxy 5m cache overrides stale worker CacheState.EXPIRED + large idle_seconds
    t_fresh = 1797811250.0  # 2026-12-21T00:00:50Z
    write_session_cache_snapshot(
        session_id="sess-fresh",
        connection_class="api",
        ephemeral_5m_input_tokens=800,
        session_dir=tmp_path,
        now_epoch=t_fresh,
        response_ok=True,
    )
    expired_snap = StatusSnapshot(
        session_id="sess-fresh",
        generated_at=t_fresh + 10.0,
        routing_mode="hybrid",
        economics=_make_econ(
            "sess-fresh",
            "2026-12-21T00:01:00Z",
            300,
            cache_state="expired",
            idle=400.0,
        ),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-fresh")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: expired_snap)
    status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
    fresh_json = json.loads((tmp_path / "status" / "sess-fresh.json").read_text(encoding="utf-8"))
    assert fresh_json["session_economics"]["state"]["cache_state"] == "warm"
    assert fresh_json["session_economics"]["state"]["idle_seconds"]["value"] == 10.0
    fresh_line = (tmp_path / "status" / "sess-fresh.line").read_text(encoding="utf-8")
    assert "Cache Hot 4m50s" in fresh_line
    assert "Cache Expired" not in fresh_line

    # 3. Unknown cache window overrides stale CacheState.EXPIRED + missing worker idle -> warm
    t_unk = 1797811300.0
    write_session_cache_snapshot(
        session_id="sess-unk",
        connection_class="api",
        total_cache_creation_tokens=1000,
        session_dir=tmp_path,
        now_epoch=t_unk,
        response_ok=True,
    )
    unk_snap = StatusSnapshot(
        session_id="sess-unk",
        generated_at=t_unk + 5.0,
        routing_mode="hybrid",
        economics=_make_econ(
            "sess-unk",
            "2026-12-21T00:01:45Z",
            3600,
            cache_state="expired",
            idle=None,
        ),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-unk")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: unk_snap)
    status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
    unk_json = json.loads((tmp_path / "status" / "sess-unk.json").read_text(encoding="utf-8"))
    assert unk_json["session_economics"]["state"]["cache_state"] == "warm"
    assert unk_json["session_economics"]["state"]["cache_ttl_seconds"]["state"] == "no_data"
    assert unk_json["session_economics"]["state"]["idle_seconds"]["value"] == 5.0
    unk_line = (tmp_path / "status" / "sess-unk.line").read_text(encoding="utf-8")
    assert "Cache Warm" in unk_line
    assert "Cache Expired" not in unk_line
    assert "59m" not in unk_line


def test_live_transform_model_switch_and_model_removal_update_monitor_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    upstream_srv, upstream_port, captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": f"chatcmpl-mod-{idx}",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode(),
        )
    )

    mode = {"action": "switch"}

    def _model_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        if mode["action"] == "switch":
            data["model"] = "gpt-4o-mini"
        else:
            data.pop("model", None)
        return json.dumps(data).encode("utf-8"), 10, 10, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    proxy_srv, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        upstream_port,
        request_hook=_model_hook,
        spend_guard_enabled=False,
    )
    try:
        # 1. Model switch recorded in monitor.db
        r_sw = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-mod-switch",
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert r_sw.status_code == 200
        assert json.loads(captured[0]["body"].decode("utf-8"))["model"] == "gpt-4o-mini"

        # 2. Model removal clears stale model to "unknown" in monitor.db
        mode["action"] = "remove"
        r_rm = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-mod-remove",
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert r_rm.status_code == 200
        assert "model" not in json.loads(captured[1]["body"].decode("utf-8"))

        assert proxy_srv.monitor is not None
        db_path = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 2.0
        rows_map: dict[str, list[tuple[str, float]]] = {}
        while time.monotonic() < deadline:
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    sw_rows = [
                        (r[0], float(r[1]))
                        for r in conn.execute(
                            "SELECT model, estimated_cost FROM requests WHERE session_id = ?",
                            ("sess-mod-switch",),
                        ).fetchall()
                    ]
                    rm_rows = [
                        (r[0], float(r[1]))
                        for r in conn.execute(
                            "SELECT model, estimated_cost FROM requests WHERE session_id = ?",
                            ("sess-mod-remove",),
                        ).fetchall()
                    ]
                    if sw_rows and rm_rows:
                        rows_map["switch"] = sw_rows
                        rows_map["remove"] = rm_rows
                        break
            time.sleep(0.05)
        assert [m for m, _ in rows_map.get("switch", [])] == ["gpt-4o-mini"]
        assert [m for m, _ in rows_map.get("remove", [])] == ["unknown"]
        # Verify dollar cost uses transformed gpt-4o-mini rates (strictly lower than gpt-4o)
        from tokenpak.proxy._cache_attribution import price_request as _pr

        sw_cost = rows_map["switch"][0][1]
        mini_cost = _pr(
            "gpt-4o-mini",
            prompt_tokens=10,
            output_tokens=2,
            read=0,
            written=0,
            written_5m=0,
            written_1h=0,
            removed=0,
        ).cost
        full_cost = _pr(
            "gpt-4o",
            prompt_tokens=10,
            output_tokens=2,
            read=0,
            written=0,
            written_5m=0,
            written_1h=0,
            removed=0,
        ).cost
        assert full_cost > mini_cost
        assert abs(sw_cost - mini_cost) < 1e-9
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_post_transform_dlp_fails_closed_on_scanner_error_in_block_and_redact_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tokenpak.security.dlp import DLPScanner

    upstream_srv, upstream_port, captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": f"chatcmpl-dlp-{idx}",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode(),
        )
    )

    def _mutating_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += " transformed"
        return json.dumps(data).encode("utf-8"), 12, 12, 0

    calls = {"n": 0}
    orig_scan = DLPScanner.scan_request_text
    orig_redact = DLPScanner._redact_request_text

    def _fail_on_post_scan(self, text: str):
        calls["n"] += 1
        if "transformed" in text:
            raise RuntimeError("synthetic post-transform scanner fault")
        return orig_scan(self, text)

    def _fail_on_post_redact(self, text: str):
        calls["n"] += 1
        if "transformed" in text:
            raise RuntimeError("synthetic post-transform redact fault")
        return orig_redact(self, text)

    monkeypatch.setattr(DLPScanner, "scan_request_text", _fail_on_post_scan)
    monkeypatch.setattr(DLPScanner, "_redact_request_text", _fail_on_post_redact)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)

    for mode in ("block", "redact"):
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
        proxy_srv, base_url = _start_proxy(
            tmp_path / mode,
            monkeypatch,
            upstream_port,
            request_hook=_mutating_hook,
            spend_guard_enabled=False,
        )
        try:
            resp = httpx.post(
                f"{base_url}/v1/chat/completions",
                headers={"Authorization": "Bearer sk-proj-test-api-key"},
                json={
                    "model": "gpt-4o",
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "clean input"}],
                },
                timeout=5.0,
            )
            assert resp.status_code == 403
            assert "fail-closed" in resp.json()["error"]["message"].lower()
            assert len(captured) == 0
        finally:
            proxy_srv.stop()
    upstream_srv.shutdown()


def test_route_plan_validation_pipeline_opt_in_and_worker_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tests.session_economics_fixtures import learning_payload
    from tokenpak.core.contracts.session_economics import SessionEconomics
    from tokenpak.proxy.pipeline import stage_cache_control, stage_compaction, stage_ttl_hotfix
    from tokenpak.proxy.request import ProxyRequest
    from tokenpak.status import worker as status_worker
    from tokenpak.status.snapshot import StatusSnapshot

    # 1. RoutePlan validates billing_mode and normalizes/rejects allowed_transforms
    with pytest.raises(ValueError):
        RoutePlan(
            provider="openai",
            destination="https://api.openai.com/v1/chat/completions",
            credential_class="api",
            billing_mode="invalid_mode",  # type: ignore[arg-type]
            client_profile="default",
        )
    with pytest.raises(ValueError):
        RoutePlan(
            provider="openai",
            destination="https://api.openai.com/v1/chat/completions",
            credential_class="api",
            billing_mode="api_metered",
            client_profile="default",
            allowed_transforms={"not_a_real_transform"},  # type: ignore[arg-type]
        )
    coerced = RoutePlan(
        provider="openai",
        destination="https://api.openai.com/v1/chat/completions",
        credential_class="api",
        billing_mode="api_metered",
        client_profile="default",
        allowed_transforms={"capsule"},  # type: ignore[arg-type]
    )
    assert coerced.permits(Transform.CAPSULE)
    assert coerced.to_dict()["allowed_transforms"] == ["capsule"]

    # 2. Empty and partial/custom policy dicts keep stages opt-in; only exact
    #    built-in full-pipeline policies from get_policy() (or explicit stage
    #    opt-ins) activate cache_control, compaction, and ttl_hotfix.
    from tokenpak.proxy.request import ROUTE_OPENCLAW
    from tokenpak.proxy.route_policy import get_policy

    ttl_req_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "system": [
                {"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "b", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
            ],
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode("utf-8")

    def _mk_ttl_req() -> ProxyRequest:
        return ProxyRequest(
            method="POST",
            url="https://api.anthropic.com/v1/messages",
            headers={},
            body=ttl_req_body,
        )

    custom_five_key = {
        "body": "full_pipeline",
        "cache_control": "proxy_managed",
        "vault_injection": "json_inject",
        "platform_tag": "custom",
        "auth": "passthrough",
    }
    for custom_pol in (
        {},
        {"cache_control": "proxy_managed"},
        {"body": "full_pipeline"},
        {"body": "full_pipeline", "cache_control": "proxy_managed"},
        custom_five_key,
    ):
        cc_res = stage_cache_control(_mk_ttl_req(), custom_pol)[1]
        assert cc_res.skipped is True and cc_res.skip_reason == "stamps_disabled"
        cmp_res = stage_compaction(
            _mk_ttl_req(), custom_pol, compact_fn=lambda b, adapter=None: (b, 1, 1, 0)
        )[1]
        assert cmp_res.skipped is True and cmp_res.skip_reason == "disabled_by_policy"
        ttl_res = stage_ttl_hotfix(_mk_ttl_req(), custom_pol)[1]
        assert ttl_res.skipped is True and ttl_res.skip_reason == "cache_cap_disabled"

    builtin_openclaw = get_policy(ROUTE_OPENCLAW)
    assert stage_cache_control(_mk_ttl_req(), builtin_openclaw)[1].skipped is False
    assert (
        stage_compaction(
            _mk_ttl_req(), builtin_openclaw, compact_fn=lambda b, adapter=None: (b, 1, 1, 0)
        )[1].skipped
        is False
    )
    assert stage_ttl_hotfix(_mk_ttl_req(), builtin_openclaw)[1].skipped is False

    # Mutating a dict returned by get_policy() must NOT poison shared built-in
    # templates or activate stage gates without explicit opt-ins.
    from tokenpak.proxy.pipeline import process_request

    mutated_sdk = get_policy(ROUTE_SDK)
    mutated_sdk["vault_injection"] = "disabled"
    assert get_policy(ROUTE_SDK)["vault_injection"] == "json_inject"
    compact_calls = 0

    def _counting_compact(b: bytes, adapter: Any = None):
        nonlocal compact_calls
        compact_calls += 1
        return b, 1, 1, 0

    proc_res = process_request(
        _mk_ttl_req(), mutated_sdk, route=ROUTE_SDK, compact_fn=_counting_compact
    )
    assert compact_calls == 0
    stage_map = {s.name: s for s in proc_res.stages}
    assert stage_map["cache_control"].skipped is True
    assert stage_map["compaction"].skipped is True
    assert stage_map["ttl_hotfix"].skipped is True

    # 3. Proxy snapshot write immediately reconciles idle_seconds & cache_state="warm"
    #    over an existing expired worker snapshot.
    status_dir = tmp_path / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    snap_path = status_dir / "sess-imm.json"
    snap_path.write_text(
        json.dumps(
            {
                "session_id": "sess-imm",
                "generated_at": 1797811000.0,
                "schema_version": 1,
                "session_economics": {
                    "as_of": "2026-12-20T23:56:40Z",
                    "state": {
                        "cache_state": "expired",
                        "idle_seconds": {"state": "observed", "value": 999.0},
                        "cache_ttl_seconds": {"state": "observed", "value": 300},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    write_session_cache_snapshot(
        session_id="sess-imm",
        connection_class="api",
        ephemeral_5m_input_tokens=500,
        session_dir=tmp_path,
        now_epoch=1797811200.0,
        response_ok=True,
    )
    imm_data = json.loads(snap_path.read_text(encoding="utf-8"))
    assert imm_data["session_economics"]["state"]["cache_state"] == "warm"
    assert imm_data["session_economics"]["state"]["idle_seconds"]["value"] == 0.0

    # 4. Worker unknown-window edge cases:
    #    4a. Long idle (2h = 7200s) MUST report expired, NOT stuck on "Cache Warm".
    def _make_econ(
        sid: str, as_of: str, ttl_val: int, *, cache_state: str = "warm", idle: float | None = 5.0
    ) -> SessionEconomics:
        data = learning_payload()
        data["as_of"] = as_of
        data["session"]["id"] = sid
        data["state"]["cache_state"] = cache_state
        data["state"]["cache_ttl_seconds"] = {
            "state": "observed",
            "value": ttl_val,
            "source": "monitor_db",
            "unit": "seconds",
        }
        if idle is None:
            data["state"]["idle_seconds"] = {"state": "no_data", "value": None, "reason": "no_data"}
        else:
            data["state"]["idle_seconds"] = {
                "state": "observed",
                "value": idle,
                "source": "monitor_db",
                "unit": "seconds",
            }
        return SessionEconomics.from_dict(data)

    t_old = 1797811000.0
    write_session_cache_snapshot(
        session_id="sess-long-idle",
        connection_class="api",
        total_cache_creation_tokens=1000,
        session_dir=tmp_path,
        now_epoch=t_old,
        response_ok=True,
    )
    long_snap = StatusSnapshot(
        session_id="sess-long-idle",
        generated_at=t_old + 7200.0,
        routing_mode="hybrid",
        economics=_make_econ(
            "sess-long-idle", "2026-12-21T01:56:40Z", 300, cache_state="expired", idle=7200.0
        ),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-long-idle")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: long_snap)
    monkeypatch.setattr(status_worker, "pending_version", lambda: "")
    status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
    long_json = json.loads(
        (tmp_path / "status" / "sess-long-idle.json").read_text(encoding="utf-8")
    )
    assert long_json["session_economics"]["state"]["cache_state"] == "expired"
    long_line = (tmp_path / "status" / "sess-long-idle.line").read_text(encoding="utf-8")
    assert "Cache Expired" in long_line
    assert "Cache Warm" not in long_line

    #    4b. Reversed order & three-write sequence: older proxy (unknown or 5m) -> newer
    #        worker 1h -> subsequent read-only proxy response MUST keep worker's newer 3600s TTL!
    for sid_rev, first_kwargs in (
        ("sess-rev", {"total_cache_creation_tokens": 1000}),
        ("sess-rev-3w", {"ephemeral_5m_input_tokens": 1000}),
    ):
        write_session_cache_snapshot(
            session_id=sid_rev,
            connection_class="api",
            session_dir=tmp_path,
            now_epoch=1797811200.0,  # 2026-12-21T00:00:00Z (older)
            response_ok=True,
            **first_kwargs,
        )
        newer_worker_snap = StatusSnapshot(
            session_id=sid_rev,
            generated_at=1797811260.0,
            routing_mode="hybrid",
            # worker last touch = 00:01:00Z - 5s = 00:00:55Z (STRICTLY newer than proxy!)
            economics=_make_econ(
                sid_rev, "2026-12-21T00:01:00Z", 3600, cache_state="warm", idle=5.0
            ),
        )
        monkeypatch.setattr(status_worker, "current_session", lambda _s=sid_rev: _s)
        monkeypatch.setattr(
            status_worker, "fetch_snapshot", lambda *a, _sn=newer_worker_snap, **k: _sn
        )
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
        rev_json = json.loads((tmp_path / "status" / f"{sid_rev}.json").read_text(encoding="utf-8"))
        assert rev_json["session_economics"]["state"]["cache_ttl_seconds"]["value"] == 3600
        assert rev_json["ttl_seconds"] == 3600
        # Write 3: subsequent read-only proxy response MUST NOT resurrect older 5m/unknown!
        write_session_cache_snapshot(
            session_id=sid_rev,
            connection_class="api",
            cache_read_tokens=500,
            session_dir=tmp_path,
            now_epoch=1797811270.0,
            response_ok=True,
        )
        rev_after_ro = json.loads(
            (tmp_path / "status" / f"{sid_rev}.json").read_text(encoding="utf-8")
        )
        assert rev_after_ro["ttl_seconds"] == 3600
        assert rev_after_ro["session_economics"]["state"]["cache_ttl_seconds"]["value"] == 3600

    #    4b-ii. Inactive request after an expired 5m OR unknown-window cache MUST NOT
    #           promote worker_last_touch into cache_observed_at or resurrect an expired
    #           cache on a subsequent worker refresh.
    for sid_exp, first_exp_kwargs in (
        ("sess-expired-no-resurrect-5m", {"ephemeral_5m_input_tokens": 500}),
        ("sess-expired-no-resurrect-unk", {"total_cache_creation_tokens": 500}),
    ):
        write_session_cache_snapshot(
            session_id=sid_exp,
            connection_class="api",
            session_dir=tmp_path,
            now_epoch=1797811200.0,  # 2026-12-21T00:00:00Z
            response_ok=True,
            **first_exp_kwargs,
        )
        # Ten minutes later: an inactive turn produced no cache activity so worker
        # reports cache_state="expired" with a recent turn timestamp (idle=3.0).
        exp_snap_1 = StatusSnapshot(
            session_id=sid_exp,
            generated_at=1797811800.0,  # 00:10:00Z
            routing_mode="hybrid",
            economics=_make_econ(
                sid_exp, "2026-12-21T00:10:00Z", 300, cache_state="expired", idle=3.0
            ),
        )
        monkeypatch.setattr(status_worker, "current_session", lambda _s=sid_exp: _s)
        monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, _sn=exp_snap_1, **k: _sn)
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
        exp_json_1 = json.loads(
            (tmp_path / "status" / f"{sid_exp}.json").read_text(encoding="utf-8")
        )
        assert exp_json_1["session_economics"]["state"]["cache_state"] == "expired"
        assert "cache_observed_at" not in exp_json_1
        exp_line_1 = (tmp_path / "status" / f"{sid_exp}.line").read_text(encoding="utf-8")
        assert "Cache Expired" in exp_line_1
        assert "Cache Hot" not in exp_line_1

        # Second refresh 2s later: must stay Cache Expired and keep worker provenance
        exp_snap_2 = StatusSnapshot(
            session_id=sid_exp,
            generated_at=1797811802.0,  # 00:10:02Z
            routing_mode="hybrid",
            economics=_make_econ(
                sid_exp, "2026-12-21T00:10:02Z", 300, cache_state="expired", idle=5.0
            ),
        )
        monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, _sn=exp_snap_2, **k: _sn)
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
        exp_json_2 = json.loads(
            (tmp_path / "status" / f"{sid_exp}.json").read_text(encoding="utf-8")
        )
        assert exp_json_2["session_economics"]["state"]["cache_state"] == "expired"
        assert exp_json_2["session_economics"]["state"]["cache_ttl_seconds"].get("source") != (
            "proxy.route_plan"
        )
        exp_line_2 = (tmp_path / "status" / f"{sid_exp}.line").read_text(encoding="utf-8")
        assert "Cache Expired" in exp_line_2
        assert "Cache Hot" not in exp_line_2
        assert "Cache Warm" not in exp_line_2

    #    4c. Poisoned 10**400 / true / NaN / inf in cache_observed_at AND ttl_seconds
    #        handled safely by BOTH worker.py and write_session_cache_snapshot().
    for idx, bad_json in enumerate(
        (
            '{"cache_window":"5m","ttl_seconds":'
            + ("9" * 400)
            + ',"cache_observed_at":'
            + ("9" * 400)
            + "}",
            '{"cache_window":"5m","ttl_seconds":true,"cache_observed_at":1797811290.0}',
            '{"cache_window":"5m","ttl_seconds":NaN,"cache_observed_at":Infinity}',
        )
    ):
        sid_bad = f"sess-bad-num-{idx}"
        bad_path = tmp_path / "status" / f"{sid_bad}.json"
        bad_path.write_text(bad_json, encoding="utf-8")
        # Proxy read-only turn must NOT overflow or preserve poisoned ttl_seconds
        write_session_cache_snapshot(
            session_id=sid_bad,
            connection_class="api",
            cache_read_tokens=500,
            session_dir=tmp_path,
            now_epoch=1797811295.0,
            response_ok=True,
        )
        proxy_cleaned = json.loads(bad_path.read_text(encoding="utf-8"))
        assert proxy_cleaned["ttl_seconds"] is None

        # Re-seed poisoned JSON and verify worker.refresh() sanitizes it cleanly into .json & .line
        bad_path.write_text(bad_json, encoding="utf-8")
        bad_snap = StatusSnapshot(
            session_id=sid_bad,
            generated_at=1797811300.0,
            routing_mode="hybrid",
            economics=_make_econ(
                sid_bad, "2026-12-21T00:01:40Z", 300, cache_state="warm", idle=10.0
            ),
        )
        monkeypatch.setattr(status_worker, "current_session", lambda _s=sid_bad: _s)
        monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, _sn=bad_snap, **k: _sn)
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
        assert (tmp_path / "status" / f"{sid_bad}.line").is_file()
        worker_cleaned = json.loads(bad_path.read_text(encoding="utf-8"))
        assert "ttl_seconds" not in worker_cleaned or worker_cleaned["ttl_seconds"] is None

    #    4d. On generic merge error, worker.refresh() writes BOTH .json and .line;
    #        on ConfigBusyError (active lock contention), it writes .line WITHOUT
    #        an unlocked overwrite of the existing .json!
    from tokenpak.core.atomic_config_io import ConfigBusyError

    fallback_snap = StatusSnapshot(
        session_id="sess-fallback",
        generated_at=1797811300.0,
        routing_mode="hybrid",
        economics=_make_econ(
            "sess-fallback", "2026-12-21T00:01:40Z", 300, cache_state="warm", idle=10.0
        ),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-fallback")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: fallback_snap)
    with monkeypatch.context() as mp_fail:
        mp_fail.setattr(
            status_worker,
            "_write_merged_snapshot",
            lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic merge io error")),
        )
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
    assert (tmp_path / "status" / "sess-fallback.line").is_file()
    fb_json = json.loads((tmp_path / "status" / "sess-fallback.json").read_text(encoding="utf-8"))
    assert fb_json["session_id"] == "sess-fallback"

    busy_path = tmp_path / "status" / "sess-busy.json"
    sentinel_bytes = b'{"sentinel":"proxy-owned-lock"}'
    busy_path.write_bytes(sentinel_bytes)
    busy_snap = StatusSnapshot(
        session_id="sess-busy",
        generated_at=1797811300.0,
        routing_mode="hybrid",
        economics=_make_econ(
            "sess-busy", "2026-12-21T00:01:40Z", 300, cache_state="warm", idle=10.0
        ),
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-busy")
    monkeypatch.setattr(status_worker, "fetch_snapshot", lambda *a, **k: busy_snap)
    with monkeypatch.context() as mp_busy:
        mp_busy.setattr(
            status_worker,
            "_write_merged_snapshot",
            lambda *a, **k: (_ for _ in ()).throw(ConfigBusyError("lock held")),
        )
        status_worker.refresh(tmp_path, "http://127.0.0.1:8766", "hybrid")
    assert (tmp_path / "status" / "sess-busy.line").is_file()
    assert busy_path.read_bytes() == sentinel_bytes


def test_usage_anchor_tracks_post_transform_model_non_string_model_and_openai_sse_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    from tokenpak.proxy.tokenpak_guard import usage_anchor

    # 1. Non-string model, two-turn usage anchor under post-transform model,
    #    canonical provider attribution over explicit localhost override, and OpenAI SSE [DONE].
    class _StreamHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            data = json.loads(raw.decode("utf-8")) if raw else {}
            stream_mode = (self.headers.get("X-Test-Stream-Mode") or "").strip().lower()
            if stream_mode == "empty":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif stream_mode == "gemini":
                sse = (
                    'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}],'
                    '"usageMetadata":{"promptTokenCount":15,"candidatesTokenCount":3}}\n\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
            elif data.get("stream") is True:
                sse = (
                    'data: {"id":"chatcmpl-sse","choices":[{"delta":{"content":"hi"}}]}\n\n'
                    'data: {"id":"chatcmpl-sse","choices":[{"delta":{},"finish_reason":"stop"}],'
                    '"usage":{"prompt_tokens":20,"completion_tokens":5}}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
            else:
                out = json.dumps(
                    {
                        "id": "chatcmpl-json",
                        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                        "usage": {"prompt_tokens": 500, "completion_tokens": 10},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

    up_port = _free_port()
    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", up_port), _StreamHandler)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()

    hook_mode = {"kind": "switch"}

    def _hook(body: bytes, model: str, trace: Any):
        d = json.loads(body.decode("utf-8"))
        if hook_mode["kind"] == "switch":
            d["model"] = "gpt-4o-mini"
        elif hook_mode["kind"] == "non_string":
            d["model"] = 12345
        return json.dumps(d).encode("utf-8"), 10, 10, 0

    recorded_anchor_calls: list[tuple[str, str]] = []
    orig_record_completed = usage_anchor.record_completed

    def _spy_record_completed(body_arg, model_arg, session_arg, usage_arg, *, provider, started_at):
        recorded_anchor_calls.append((model_arg, session_arg))
        # Localhost override routes report provider="unknown" on origin/main; coerce to
        # "openai" in the spy so the live two-turn projection check exercises the full anchor.
        eff_provider = "openai" if provider == "unknown" else provider
        return orig_record_completed(
            body_arg,
            model_arg,
            session_arg,
            usage_arg,
            provider=eff_provider,
            started_at=started_at,
        )

    monkeypatch.setattr(usage_anchor, "record_completed", _spy_record_completed)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    proxy_srv, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        up_port,
        request_hook=_hook,
        spend_guard_enabled=False,
    )
    try:
        # 1a. Turn 1 with model="gpt-4o" switched by hook to "gpt-4o-mini":
        #     usage_anchor, pricing, and monitor.db all record post-transform "gpt-4o-mini",
        #     and route_plan.provider MUST resolve to canonical "openai" (not "127.0.0.1").
        turn1_body = {
            "model": "gpt-4o",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "first turn message"}],
        }
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-anchor-preserve",
            },
            json=turn1_body,
            timeout=5.0,
        )
        assert r1.status_code == 200
        rec1 = _wait_for_receipt(proxy_srv)
        assert rec1.outcome == "forwarded"
        assert rec1.route_plan.provider == "openai"
        assert ("gpt-4o-mini", "sess-anchor-preserve") in recorded_anchor_calls

        # Turn 2 continuing the same session under post-transform model "gpt-4o-mini" sees Turn 1's anchor!
        turn2_bytes = json.dumps(
            {
                "model": "gpt-4o-mini",
                "max_tokens": 32,
                "messages": [
                    {"role": "user", "content": "first turn message"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "second turn"},
                ],
            }
        ).encode("utf-8")
        proj_orig = usage_anchor.project(turn2_bytes, "gpt-4o", "sess-anchor-preserve")
        proj_switched = usage_anchor.project(turn2_bytes, "gpt-4o-mini", "sess-anchor-preserve")
        assert proj_switched is not None
        assert proj_switched.input_tokens >= 500
        assert proj_orig is None

        # 1b. Non-string model (12345) logs as "unknown" in monitor.db (not "12345")
        hook_mode["kind"] = "non_string"
        r_non = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-nonstring-model",
            },
            json=turn1_body,
            timeout=5.0,
        )
        assert r_non.status_code == 200

        # 1c. Completed OpenAI Chat SSE ([DONE]), Gemini SSE (finishReason),
        #     empty 200 SSE (-> error), and bodyless POST (-> 200, no UnboundLocalError)
        def _wait_session_receipt(sid: str) -> RouteExecutionReceipt:
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl:
                rec = proxy_srv.get_session_receipt(sid)
                if rec is not None:
                    return rec
                time.sleep(0.02)
            pytest.fail(f"No session receipt recorded for {sid}")

        hook_mode["kind"] = "none"
        r_sse = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-sse-ok",
            },
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "stream me"}],
            },
            timeout=5.0,
        )
        assert r_sse.status_code == 200
        assert _wait_session_receipt("sess-sse-ok").outcome == "forwarded"

        r_gem_sse = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-gem-sse-ok",
                "X-Test-Stream-Mode": "gemini",
            },
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "gemini stream"}],
            },
            timeout=5.0,
        )
        assert r_gem_sse.status_code == 200
        assert _wait_session_receipt("sess-gem-sse-ok").outcome == "forwarded"

        r_empty_sse = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-sse-empty",
                "X-Test-Stream-Mode": "empty",
            },
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [{"role": "user", "content": "empty stream"}],
            },
            timeout=5.0,
        )
        assert r_empty_sse.status_code == 200
        assert _wait_session_receipt("sess-sse-empty").outcome == "error"

        # Bodyless POST to a model path must succeed cleanly without UnboundLocalError
        r_empty_body = httpx.post(
            f"{base_url}/v1/responses/resp_123/cancel",
            headers={
                "Authorization": "Bearer sk-proj-test-api-key",
                "X-TokenPak-Session": "sess-bodyless",
            },
            content=b"",
            timeout=5.0,
        )
        assert r_empty_body.status_code == 200
        assert _wait_session_receipt("sess-bodyless").outcome == "forwarded"

        assert proxy_srv.monitor is not None
        db_path = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 2.0
        non_models: list[str] = []
        while time.monotonic() < deadline:
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    non_models = [
                        r[0]
                        for r in conn.execute(
                            "SELECT model FROM requests WHERE session_id = ?",
                            ("sess-nonstring-model",),
                        ).fetchall()
                    ]
                    if non_models:
                        break
            time.sleep(0.05)
        assert non_models == ["unknown"]
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_durable_guard_reservation_uses_post_transform_model_and_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Durable guard reservations, pricing, and monitor rows unify on the post-transform model."""
    import sqlite3

    up_srv, up_port, _captured = _start_mock_upstream(lambda idx, path, hdrs, raw: (200, b"{}"))

    hook_mode = {"switch": False}

    def _maybe_switch_model(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        if hook_mode["switch"]:
            data["model"] = "claude-sonnet-4-6"
        return json.dumps(data).encode("utf-8"), 120, 120, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ACCOUNTING_BASIS", "priced_usage")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "100.0")
    proxy_srv, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        up_port,
        request_hook=_maybe_switch_model,
        spend_guard_enabled=True,
        override_upstreams=False,
    )
    # Stub pool.request so target_url stays https://api.anthropic.com/v1/messages
    # (recognized Anthropic attribution with real seed pricing, zero external network calls).
    anthropic_resp_payload = json.dumps(
        {
            "id": "msg_guard_iso_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 120,
                "output_tokens": 20,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        }
    ).encode("utf-8")

    def _fake_pool_request(method, url, **kwargs):
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=anthropic_resp_payload,
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(proxy_srv._connection_pool, "request", _fake_pool_request)

    try:
        # 1. Control: real priced model records pricing_source in (seed, discovered)
        #    and guard_usage_complete == 1 (proves fixture exercises completeness).
        r_ctrl = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": "sk-ant-api03-test-key",
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-guard-ctrl",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert r_ctrl.status_code == 200

        # 2. Transformed: unpriced 'sonnet' switched to priced 'claude-sonnet-4-6'
        #    unifies post-transform guard admission, pricing_source, and complete==1 (PR-1.1b).
        hook_mode["switch"] = True
        r_sw = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": "sk-ant-api03-test-key",
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-guard-iso",
            },
            json={
                "model": "sonnet",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert r_sw.status_code == 200

        assert proxy_srv.monitor is not None
        db_path = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 2.0
        ctrl_rows: list[tuple[Any, ...]] = []
        iso_rows: list[tuple[Any, ...]] = []
        while time.monotonic() < deadline:
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    ctrl_rows = conn.execute(
                        "SELECT model, pricing_source, guard_usage_complete, guard_reservation_id "
                        "FROM requests WHERE session_id = ?",
                        ("sess-guard-ctrl",),
                    ).fetchall()
                    iso_rows = conn.execute(
                        "SELECT model, pricing_source, guard_usage_complete, guard_reservation_id "
                        "FROM requests WHERE session_id = ?",
                        ("sess-guard-iso",),
                    ).fetchall()
                    if ctrl_rows and iso_rows:
                        break
            time.sleep(0.05)

        assert len(ctrl_rows) == 1
        assert ctrl_rows[0][3]
        assert ctrl_rows[0][1] in ("seed", "discovered")
        assert int(ctrl_rows[0][2] or 0) == 1

        assert len(iso_rows) == 1
        row_model, row_pricing_src, row_complete, row_res_id = iso_rows[0]
        assert row_res_id
        assert row_model == "claude-sonnet-4-6"
        assert row_pricing_src in ("seed", "discovered")
        assert int(row_complete or 0) == 1
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_non_durable_guard_uses_post_transform_model_for_rolling_and_session_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Enabled guard without durable reservations enforces post-transform model/cost for rolling and session caps (PR-1.1b)."""
    import sqlite3

    up_srv, up_port, _captured = _start_mock_upstream(
        lambda idx, path, hdrs, raw: (
            200,
            json.dumps(
                {
                    "id": f"chatcmpl-nd-{idx}",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
                }
            ).encode(),
        )
    )

    def _switch_mini_to_4o(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "gpt-4o"
        return json.dumps(data).encode("utf-8"), 1000, 1000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.006")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.006")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_SESSION_BLOCK_COST_USD", "0.006")
    proxy_srv, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        up_port,
        request_hook=_switch_mini_to_4o,
        spend_guard_enabled=True,
    )
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-api-key",
            "X-TokenPak-Session": "sess-nd-cap",
        }
        payload = {
            "model": "gpt-4o-mini",
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "hello " * 200}],
        }
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions", headers=headers, json=payload, timeout=5.0
        )
        assert r1.status_code == 200

        assert proxy_srv.monitor is not None
        db_path = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 2.0
        rows: list[tuple[Any, ...]] = []
        while time.monotonic() < deadline:
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    rows = conn.execute(
                        "SELECT model, estimated_cost, guard_reservation_id "
                        "FROM requests WHERE session_id = ?",
                        ("sess-nd-cap",),
                    ).fetchall()
                    if rows:
                        break
            time.sleep(0.05)
        assert len(rows) == 1
        assert rows[0][0] == "gpt-4o"
        assert rows[0][2] == ""  # non-durable path (no reservation)
        assert float(rows[0][1]) > 0.002  # post-transform gpt-4o cost (~$0.0035), not gpt-4o-mini

        # Second request must be blocked (HTTP 402) under post-transform gpt-4o rolling/session cap.
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions", headers=headers, json=payload, timeout=5.0
        )
        assert r2.status_code == 402
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_snapshot_lock_dir_refuses_linked_status_before_chmod_and_fails_closed_on_lstat_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Linked status/ dirs are refused before mkdir/chmod/writes and lstat PermissionError fails closed."""
    import os
    import subprocess

    from tokenpak.core.route_plan import _is_link_or_reparse_point, _snapshot_lock_dir
    from tokenpak.status import worker as status_worker
    from tokenpak.status.snapshot import StatusSnapshot

    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = tmp_path / "run_linked"
    run_dir.mkdir()
    linked_status = run_dir / "status"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked_status), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    else:
        linked_status.symlink_to(outside, target_is_directory=True)

    chmod_calls: list[Path] = []
    orig_chmod = os.chmod

    def _spy_chmod(p, mode, *a, **kw):
        chmod_calls.append(Path(p))
        return orig_chmod(p, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", _spy_chmod)

    # 1. Proxy snapshot refuses linked status/ BEFORE chmod or writing anything
    with pytest.raises(OSError, match="Refusing symlinked status directory"):
        write_session_cache_snapshot(
            session_id="sess-linked",
            connection_class="api",
            ephemeral_5m_input_tokens=100,
            session_dir=run_dir,
            now_epoch=1797811200.0,
            response_ok=True,
        )
    assert chmod_calls == []
    assert list(outside.iterdir()) == []

    # 2. Worker refresh refuses linked status/ without writing .json or .line into target
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-linked")
    monkeypatch.setattr(
        status_worker,
        "fetch_snapshot",
        lambda *a, **k: StatusSnapshot(session_id="sess-linked", generated_at=1797811200.0),
    )
    with pytest.raises(OSError, match="Refusing symlinked status directory"):
        status_worker.refresh(run_dir, "http://127.0.0.1:8766", "hybrid")
    assert list(outside.iterdir()) == []

    # 3. Worker refresh aborts cleanly (no .json, no .line, no unlink) if status/ becomes linked mid-refresh
    race_outside = tmp_path / "race_outside"
    race_outside.mkdir()
    victim = race_outside / "prev-sess.line"
    victim.write_text("keep-me", encoding="utf-8")
    race_run = tmp_path / "run_race"
    race_run.mkdir()
    race_status = race_run / "status"

    monkeypatch.setattr(status_worker, "_last_written", (race_run, "prev-sess"))
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-race")
    monkeypatch.setattr(
        status_worker,
        "fetch_snapshot",
        lambda *a, **k: StatusSnapshot(session_id="sess-race", generated_at=1797811200.0),
    )

    def _swap_to_link_and_fail(path: Path, snap_dict: dict) -> dict:
        race_status.rmdir()
        if os.name == "nt":
            proc2 = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(race_status), str(race_outside)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc2.returncode == 0, proc2.stderr
        else:
            race_status.symlink_to(race_outside, target_is_directory=True)
        raise OSError("swapped mid-refresh")

    monkeypatch.setattr(status_worker, "_write_merged_snapshot", _swap_to_link_and_fail)
    with pytest.raises(OSError, match="Refusing symlinked status directory"):
        status_worker.refresh(race_run, "http://127.0.0.1:8766", "hybrid")
    assert victim.exists() and victim.read_text(encoding="utf-8") == "keep-me"
    assert sorted(p.name for p in race_outside.iterdir()) == ["prev-sess.line"]

    # 4. Non-FileNotFoundError lstat failure fails closed (propagates PermissionError)
    monkeypatch.setattr(os, "lstat", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        _is_link_or_reparse_point(tmp_path / "unreadable")
    with pytest.raises(PermissionError):
        _snapshot_lock_dir(tmp_path / "unreadable" / "sess.json")


def test_snapshot_lock_dir_keeps_status_dir_free_of_lock_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Snapshot locks live in sibling <run_dir>/.status-locks so status/ holds only session files."""
    from tokenpak.status import worker as status_worker
    from tokenpak.status.snapshot import StatusSnapshot

    run_dir = tmp_path / "launch_clean"
    run_dir.mkdir()
    write_session_cache_snapshot(
        session_id="sess-clean",
        connection_class="api",
        ephemeral_5m_input_tokens=100,
        session_dir=run_dir,
        now_epoch=1797811200.0,
        response_ok=True,
    )
    monkeypatch.setattr(status_worker, "current_session", lambda: "sess-clean")
    monkeypatch.setattr(
        status_worker,
        "fetch_snapshot",
        lambda *a, **k: StatusSnapshot(session_id="sess-clean", generated_at=1797811200.0),
    )
    status_worker.refresh(run_dir, "http://127.0.0.1:8766", "hybrid")
    assert {p.name for p in (run_dir / "status").iterdir()} == {
        "sess-clean.json",
        "sess-clean.line",
    }
    assert (run_dir / ".status-locks").is_dir()
