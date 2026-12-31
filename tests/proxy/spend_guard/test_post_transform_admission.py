# SPDX-License-Identifier: Apache-2.0
"""Failing-first regression suite for post-transform TokenPakGuard admission (PR-1.1b).

Verifies the three design invariants:
1. One authoritative cost admission per request, strictly after the last permitted
   transform and after final outbound DLP.
2. Approval carried once (zero guard-state mutation on DLP blocks, zero double-debit
   or cache-marker re-blocks, strict final-model isolation for persistent grants,
   exact byte-preserving replay without re-running mutating transforms).
3. Fail closed on malformed transformed JSON/model or internal guard faults.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard import usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing

pytestmark = pytest.mark.needs_proxy


@pytest.fixture(autouse=True)
def _clean_guard_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate guard DB, proxy env, and usage anchors per test."""
    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(env_key, raising=False)
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()
    audit_db = tmp_path / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    yield
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()


def _start_upstream(
    responder: Callable[[int, str, dict[str, str], bytes], tuple[int, bytes]],
) -> tuple[HTTPServer, int, list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(n) if n > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            idx = len(captured)
            captured.append({"path": self.path, "headers": hdrs, "body": raw})
            status, payload = responder(idx, self.path, hdrs, raw)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, captured


def _ok_openai(idx: int, _path: str, _hdrs: dict[str, str], _raw: bytes) -> tuple[int, bytes]:
    return (
        200,
        json.dumps(
            {
                "id": f"chatcmpl-{idx}",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 50},
            }
        ).encode(),
    )


def _ok_anthropic(idx: int, _path: str, _hdrs: dict[str, str], _raw: bytes) -> tuple[int, bytes]:
    return (
        200,
        json.dumps(
            {
                "id": f"msg-{idx}",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 50,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            }
        ).encode(),
    )


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream_port: int,
    *,
    request_hook: Callable[..., Any] | None = None,
    override_upstreams: bool = True,
) -> tuple[ProxyServer, str]:
    db_path = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.setenv("TOKENPAK_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_MONITOR_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_MODE", "hybrid")
    monkeypatch.setenv("TOKENPAK_COMPILATION_MODE", "hybrid")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    if override_upstreams:
        monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{upstream_port}")
        monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{upstream_port}")
    else:
        monkeypatch.delenv("TOKENPAK_UPSTREAM_OPENAI", raising=False)
        monkeypatch.delenv("TOKENPAK_UPSTREAM_ANTHROPIC", raising=False)
    port = _free_port()
    srv = ProxyServer(
        host="127.0.0.1",
        port=port,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com"},
        request_hook=request_hook,
    )
    threading.Thread(target=srv.start, kwargs={"blocking": True}, daemon=True).start()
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


def test_post_transform_expansion_is_blocked_before_upstream_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A small inbound request expanded past the block threshold by a transform is blocked (402)."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _expand_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        # Expand user content past 1500-token threshold (well over 6000 chars)
        data["messages"][0]["content"] = "expand " * 4000
        new_body = json.dumps(data).encode("utf-8")
        return new_body, 4000, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    # 1% of gpt-4o's 128k window (~1280 tokens): small inbound "hi" passes; expanded ~7k blocks
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_expand_hook)
    try:
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-key",
                "X-TokenPak-Session": "sess-expand-1",
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hi"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 402
        err = resp.json()["error"]
        assert err.get("reason") != "spend_guard_state_unavailable", err
        assert err.get("pending_id"), err
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_post_transform_model_switch_to_expensive_model_blocks_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Switching from a cheap inbound model to an expensive post-transform model enforces the final model's cost."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _switch_to_expensive(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "claude-opus-5-5"
        new_body = json.dumps(data).encode("utf-8")
        return new_body, 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    # gpt-4o-mini for ~2k tokens costs ~$0.0005; claude-opus-5-5 costs >$0.015 -> cap at $0.005
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, up_port, request_hook=_switch_to_expensive
    )
    try:
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-key",
                "X-TokenPak-Session": "sess-switch-cost",
            },
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "word " * 1500}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 402
        err = resp.json()["error"]
        assert err.get("reason") != "spend_guard_state_unavailable", err
        assert err.get("pending_id"), err
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_post_transform_malformed_model_or_json_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If a transform produces a non-string model or corrupt JSON while guard is enabled, fail closed (402)."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    mode = {"case": "non_string_model"}

    def _corrupt_hook(body: bytes, model: str, trace: Any):
        if mode["case"] == "non_string_model":
            data = json.loads(body.decode("utf-8"))
            data["model"] = 12345
            return json.dumps(data).encode("utf-8"), 100, 100, 0
        return b"{not valid json", 100, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_corrupt_hook)
    try:
        for case in ("non_string_model", "corrupt_json"):
            mode["case"] = case
            resp = httpx.post(
                f"{base_url}/v1/chat/completions",
                headers={
                    "Authorization": "Bearer sk-proj-test-key",
                    "X-TokenPak-Session": f"sess-bad-{case}",
                },
                json={
                    "model": "gpt-4o-mini",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "hello"}],
                },
                timeout=5.0,
            )
            assert resp.status_code == 402, f"expected fail-closed 402 for {case}"
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_post_transform_dlp_block_mutates_zero_guard_approvals_or_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When final outbound DLP blocks a transformed request (403), neither [TPK: allow=once] nor [TPK: allow=15m] mutates spend_guard.db."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    inject_secret = {"enabled": True}

    def _secret_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        if inject_secret["enabled"]:
            data["messages"][0]["content"] += "\nAWS_SECRET=" + "AKIA" + "IOSFODNN7EXAMPLE"
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    # 1% of gpt-4o's 128k context window (~1280 tokens) so [TPK: allow=once] / [TPK: allow=15m] is genuinely required
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_secret_hook)
    audit_db = tmp_path / "spend_guard.db"

    def _guard_row_counts() -> tuple[int, int, int]:
        if not audit_db.is_file():
            return (0, 0, 0)
        with sqlite3.connect(str(audit_db)) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            c_app = (
                conn.execute("SELECT COUNT(*) FROM context_approvals").fetchone()[0]
                if "context_approvals" in tables
                else 0
            )
            c_use = (
                conn.execute("SELECT COUNT(*) FROM expired_approval_uses").fetchone()[0]
                if "expired_approval_uses" in tables
                else 0
            )
            c_pend = (
                conn.execute("SELECT COUNT(*) FROM pending_requests").fetchone()[0]
                if "pending_requests" in tables
                else 0
            )
            return (c_app, c_use, c_pend)

    try:
        headers_once = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-dlp-no-spend-once",
        }
        headers_15m = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-dlp-no-spend-15m",
        }
        big_once = "[TPK: allow=once] " + ("big " * 3000)
        big_15m = "[TPK: allow=15m] " + ("big " * 3000)

        # 1. Both allow=once AND allow=15m blocked by post-transform DLP (403) leave ZERO rows in guard DB.
        r_dlp_once = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers_once,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": big_once}],
            },
            timeout=5.0,
        )
        assert r_dlp_once.status_code == 403
        r_dlp_15m = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers_15m,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": big_15m}],
            },
            timeout=5.0,
        )
        assert r_dlp_15m.status_code == 403
        assert captured == []
        assert _guard_row_counts() == (0, 0, 0), "DLP 403 must leave zero guard DB mutations"

        # 2. Retry after removing secret -> BOTH allow=once AND allow=15m still work!
        inject_secret["enabled"] = False
        r_ok_once = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers_once,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": big_once}],
            },
            timeout=5.0,
        )
        assert r_ok_once.status_code == 200
        r_ok_15m = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers_15m,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": big_15m}],
            },
            timeout=5.0,
        )
        assert r_ok_15m.status_code == 200
        assert len(captured) == 2
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_persistent_grant_scoped_to_final_model_cannot_unlock_switched_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A [TPK: allow=15m] grant unlocks unswitched requests for its model but NOT a transformed different model."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    switch_model = {"target": None}

    def _maybe_switch(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        if switch_model["target"]:
            data["model"] = switch_model["target"]
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    # Trigger context-window percent threshold (1% of window) so persistent context grant applies
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_maybe_switch)
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-grant-scope",
        }
        big_text = "context " * 3000  # >1% of 128k/200k context window
        # 1. Create a 15m grant on gpt-4o-mini (no switch)
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"[TPK: allow=15m] {big_text}"}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 200
        assert len(captured) == 1

        # 2. Positive control: a second unswitched request to gpt-4o-mini IS unlocked by the 15m grant.
        r_pos = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"positive control {big_text}"}],
            },
            timeout=5.0,
        )
        assert r_pos.status_code == 200
        assert len(captured) == 2

        # 3. Request comes in as gpt-4o-mini, transform switches to gpt-4o -> must BLOCK (402)!
        switch_model["target"] = "gpt-4o"
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"switched turn {big_text}"}],
            },
            timeout=5.0,
        )
        assert r2.status_code == 402
        assert len(captured) == 2
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_expanded_hold_replays_once_without_rerunning_mutating_transform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Hold after transform -> user replies 'yes' -> replays exact held post-transform bytes once without re-running hook."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    hook_calls = {"count": 0}
    held_exact_bytes: list[bytes] = []

    def _expand_once(body: bytes, model: str, trace: Any):
        hook_calls["count"] += 1
        data = json.loads(body.decode("utf-8"))
        data["system"] = "INJECTED_VAULT " * 1200
        new_body = json.dumps(data).encode("utf-8")
        held_exact_bytes.append(new_body)
        return new_body, 2500, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    # 1% of gpt-4o's 128k window (~1280 tokens): small inbound passes; expanded ~4.5k blocks
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_expand_once)
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-replay-once",
        }
        # Turn 1: expanded past threshold -> held (402)
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Analyze repo"}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 402
        assert hook_calls["count"] == 1
        assert captured == []

        # Turn 2: user replies "yes" -> replays EXACT held post-transform bytes WITHOUT re-running hook!
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [
                    {"role": "user", "content": "Analyze repo"},
                    {"role": "assistant", "content": "Blocked"},
                    {"role": "user", "content": "yes"},
                ],
            },
            timeout=5.0,
        )
        assert r2.status_code == 200
        assert hook_calls["count"] == 1, "replay must not re-run mutating transforms"
        assert len(captured) == 1
        assert captured[0]["body"] == held_exact_bytes[0], "replay must transmit exact held bytes"
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_subagent_max_ceiling_enforced_on_post_transform_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A subagent's [TPK: max=$X] limit is enforced against the post-transform expanded payload."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _expand_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += "\n" + ("expanded context " * 3000)
        return json.dumps(data).encode("utf-8"), 12000, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_expand_hook)
    try:
        # Use normalized OpenAI route so RoutePlan permits transforms while subagent header is active
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-key",
                "X-TokenPak-Session": "sess-sub-max",
                "X-Claude-Code-Agent-Id": "subagent-42",
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 64,
                # Small inbound prompt costs ~$0.001 (< $0.01); expanded ~12k prompt costs ~$0.03 (> $0.01)
                "messages": [{"role": "user", "content": "[TPK: max=$0.01] small prompt"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 402
        err = resp.json()["error"]
        assert err.get("reason") != "spend_guard_state_unavailable", err
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_single_admission_no_double_debit_and_cache_markers_do_not_reblock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An approved Anthropic request with proxy-added cache_control markers invokes estimate/decide/admit exactly once."""
    from tokenpak.proxy.tokenpak_guard import orchestrator as orch_mod
    from tokenpak.proxy.tokenpak_guard import rolling_caps as rc_mod

    up_srv, up_port, captured = _start_upstream(_ok_anthropic)

    def _passthrough_hook(body: bytes, model: str, trace: Any):
        return body, 500, 500, 0

    counts = {"estimate": 0, "decide": 0, "rolling_admit": 0}
    orig_est = orch_mod.run_estimate
    orig_dec = orch_mod.decide
    orig_rc_admit = rc_mod.check_rolling_caps_and_admit

    def _spy_est(*a, **kw):
        counts["estimate"] += 1
        return orig_est(*a, **kw)

    def _spy_dec(*a, **kw):
        counts["decide"] += 1
        return orig_dec(*a, **kw)

    def _spy_rc(*a, **kw):
        counts["rolling_admit"] += 1
        return orig_rc_admit(*a, **kw)

    monkeypatch.setattr(orch_mod, "run_estimate", _spy_est)
    monkeypatch.setattr(orch_mod, "decide", _spy_dec)
    monkeypatch.setattr(rc_mod, "check_rolling_caps_and_admit", _spy_rc)

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    # 1% of claude-sonnet-4-6's 200k window (~2000 tokens) so [TPK: allow=once] is required
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    # Rolling fleet token cap allows 1 request (~5300 tokens), NOT 2 (~10600 tokens)
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_TOKENS", "7500")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, up_port, request_hook=_passthrough_hook
    )
    try:
        headers = {
            "x-api-key": "sk-ant-api03-test-key",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-cache-markers",
        }
        payload = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "system": "System instructions " * 600,
            "messages": [{"role": "user", "content": "[TPK: allow=once] " + ("hello " * 1500)}],
        }
        r1 = httpx.post(f"{base_url}/v1/messages", headers=headers, json=payload, timeout=5.0)
        assert r1.status_code == 200
        assert len(captured) == 1
        assert counts == {"estimate": 1, "decide": 1, "rolling_admit": 1}
        sent = json.loads(captured[0]["body"].decode("utf-8"))
        # Verify proxy-added cache markers actually ran on this non-Claude-Code request
        assert "cache_control" in json.dumps(sent)
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_durable_guard_unifies_switched_model_across_reservation_pricing_and_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Durable reservations reuse Phase 3 estimate/decision (1 call each) and unify on post-transform model."""
    from tokenpak.proxy.tokenpak_guard import estimator as est_mod
    from tokenpak.proxy.tokenpak_guard import orchestrator as orch_mod
    from tokenpak.proxy.tokenpak_guard import policy as pol_mod
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

    up_srv, up_port, _captured = _start_upstream(_ok_anthropic)

    def _switch_to_sonnet(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "claude-sonnet-4-6"
        return json.dumps(data).encode("utf-8"), 500, 500, 0

    counts = {"estimate": 0, "decide": 0, "res_admit": 0}
    orig_est = est_mod.estimate
    orig_dec = pol_mod.decide
    orig_res_reserve = ReservationStore.reserve

    def _spy_est(*a, **kw):
        counts["estimate"] += 1
        return orig_est(*a, **kw)

    def _spy_dec(*a, **kw):
        counts["decide"] += 1
        return orig_dec(*a, **kw)

    def _spy_res_reserve(self, *a, **kw):
        counts["res_admit"] += 1
        return orig_res_reserve(self, *a, **kw)

    monkeypatch.setattr(est_mod, "estimate", _spy_est)
    monkeypatch.setattr(orch_mod, "run_estimate", _spy_est)
    monkeypatch.setattr(pol_mod, "decide", _spy_dec)
    monkeypatch.setattr(orch_mod, "decide", _spy_dec)
    monkeypatch.setattr(ReservationStore, "reserve", _spy_res_reserve)

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "1")
    proxy_srv, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        up_port,
        request_hook=_switch_to_sonnet,
        override_upstreams=False,
    )

    anthropic_resp = json.dumps(
        {
            "id": "msg-durable-11b",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 500,
                "output_tokens": 50,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        }
    ).encode()

    def _fake_pool_request(method, url, **kwargs):
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=anthropic_resp,
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(proxy_srv._connection_pool, "request", _fake_pool_request)
    try:
        resp = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": "sk-ant-api03-test-key",
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-durable-11b",
            },
            json={
                "model": "sonnet",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert counts == {"estimate": 1, "decide": 1, "res_admit": 1}
        assert proxy_srv.monitor is not None
        db_path = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 2.0
        rows: list[tuple[Any, ...]] = []
        while time.monotonic() < deadline:
            if db_path.is_file():
                with sqlite3.connect(str(db_path)) as conn:
                    rows = conn.execute(
                        "SELECT model, pricing_source, guard_usage_complete, guard_reservation_id "
                        "FROM requests WHERE session_id = ?",
                        ("sess-durable-11b",),
                    ).fetchall()
                    if rows:
                        break
            time.sleep(0.05)
        assert len(rows) == 1
        row_model, row_pricing_src, row_complete, row_res_id = rows[0]
        assert row_res_id
        assert row_model == "claude-sonnet-4-6"
        assert row_pricing_src in ("seed", "discovered")
        assert int(row_complete or 0) == 1
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_model_switched_hold_resolves_and_replays_on_yes_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Hold caused by a model-switching transform resolves when the user replies 'yes' and replays the switched body."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _switch_to_expensive(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "claude-opus-5-5"
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, up_port, request_hook=_switch_to_expensive
    )
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-switch-replay",
        }
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "word " * 1500}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 402
        assert r1.json()["error"].get("pending_id")
        assert captured == []

        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [
                    {"role": "user", "content": "word " * 1500},
                    {"role": "assistant", "content": "Blocked"},
                    {"role": "user", "content": "yes"},
                ],
            },
            timeout=5.0,
        )
        assert r2.status_code == 200
        assert len(captured) == 1
        sent = json.loads(captured[0]["body"].decode("utf-8"))
        assert sent["model"] == "claude-opus-5-5"
        assert sent["messages"] == [{"role": "user", "content": "word " * 1500}]

        # Verify monitor.db persisted the cross-model replay row cleanly (string
        # _injected_sources, never a Python list that triggers sqlite3.ProgrammingError).
        assert proxy_srv.monitor is not None
        monitor_db = Path(proxy_srv.monitor.db_path)
        deadline = time.monotonic() + 3.0
        row = None
        while time.monotonic() < deadline:
            if monitor_db.is_file():
                with sqlite3.connect(str(monitor_db)) as conn:
                    row = conn.execute(
                        "SELECT model, injected_sources, protected_tokens FROM requests "
                        "WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                        ("sess-switch-replay",),
                    ).fetchone()
                if row is not None:
                    break
            time.sleep(0.05)
        assert row is not None, "cross-model replay must record a monitor.db row"
        assert row[0] == "claude-opus-5-5"
        assert row[1] == ""
        assert int(row[2] or 0) == 0
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_post_transform_model_removal_uses_default_class_rates_not_cheap_inbound_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Removing 'model' in a transform must not silently inherit the cheap inbound model's rates."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _remove_model(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data.pop("model", None)
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    # gpt-4o-mini for ~2k input + 512 output is ~$0.0006; default-class fallback rates are ~$0.01+
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.003")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_remove_model)
    try:
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-test-key",
                "X-TokenPak-Session": "sess-remove-model",
            },
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "word " * 1500}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 402
        err = resp.json()["error"]
        assert err.get("reason") != "spend_guard_state_unavailable", err
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_held_continue_resend_after_dlp_redaction_never_self_approves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """TPK-015: a held 'continue' turn altered by DLP redact must NEVER self-approve when resent."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port)
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-redact-hold",
        }
        payload = {
            "model": "gpt-4o",
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": ("padding " * 2500) + " key=" + "AKIA" + "IOSFODNN7EXAMPLE",
                },
                {"role": "assistant", "content": "Ready"},
                {"role": "user", "content": "continue"},
            ],
        }
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions", headers=headers, json=payload, timeout=5.0
        )
        assert r1.status_code == 402
        assert captured == []

        # Identical resend (even after DLP redacted the held blob) must stay 402, never replay!
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions", headers=headers, json=payload, timeout=5.0
        )
        assert r2.status_code == 402
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_cancel_revokes_persistent_grant_created_under_switched_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """[TPK: cancel] revokes persistent grants across all models in the session/principal scope."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _switch_to_gpt4o(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "gpt-4o"
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, up_port, request_hook=_switch_to_gpt4o
    )
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cancel-switched",
        }
        big = "context " * 3000
        # 1. Establish allow=session grant (stored under switched final model gpt-4o)
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"[TPK: allow=session] {big}"}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 200
        assert len(captured) == 1

        # 2. Bare [TPK: cancel] arrives with inbound model gpt-4o-mini -> must revoke gpt-4o grant too!
        r_cancel = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "[TPK: cancel]"}],
            },
            timeout=5.0,
        )
        assert r_cancel.status_code == 200
        assert len(captured) == 1

        # 3. Subsequent switched request over context band MUST block (402)!
        r_after = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"after cancel {big}"}],
            },
            timeout=5.0,
        )
        assert r_after.status_code == 402
        assert len(captured) == 1
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_cross_model_replay_blocked_by_dlp_leaves_hold_unconsumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When final outbound DLP blocks a cross-model replay (403), the pending hold stays 'pending' (not consumed)."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)

    def _switch_and_inject_secret(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "claude-opus-5-5"
        if len(data["messages"]) == 1:
            data["messages"][0]["content"] += " secret=" + "AKIA" + "IOSFODNN7EXAMPLE"
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    # DLP starts off so turn 1 gets held with secret in held body, then DLP tightens to 'block' before turn 2!
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")
    proxy_srv, base_url = _start_proxy(
        tmp_path, monkeypatch, up_port, request_hook=_switch_and_inject_secret
    )
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cross-dlp-unconsumed",
        }
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "word " * 1500}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 402
        pid = r1.json()["error"]["pending_id"]
        assert pid

        # Tighten DLP to block before user approves replay
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [
                    {"role": "user", "content": "word " * 1500},
                    {"role": "assistant", "content": "Blocked"},
                    {"role": "user", "content": "yes"},
                ],
            },
            timeout=5.0,
        )
        assert r2.status_code == 403
        assert captured == []

        # Hold MUST still be pending (NOT consumed) because DLP refused BEFORE Phase 3!
        store = PendingStore(tmp_path / "spend_guard.db")
        held = store.get_by_id(pid)
        assert held is not None and held.status == "pending"
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_sqlite_lock_retry_cancels_rolling_ticket_and_stores_single_hold_and_estimate_preserves_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify rolling ticket cancel on lock retry, atomic hold rollback/retry, and estimate_only preserving grants."""
    from tokenpak.proxy.tokenpak_guard import admit_final, prepare_inbound
    from tokenpak.proxy.tokenpak_guard import rolling_caps as rc_mod
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db_path = tmp_path / "retry_guard.db"
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db_path),
        default_context_window_percent=1,
        hard_stop_context_window_percent=99,
        rolling_caps_enabled=True,
        rolling_caps_per_fleet_max_cost_usd=100.0,
        reservations_enabled=False,
    )
    rc_mod.reset_caches_for_testing()
    monkeypatch.setattr("tokenpak.proxy.tokenpak_guard._LOCK_RETRY_BACKOFF_SEC", (0.01,))

    # 1. Transient lock in claim_reply after rolling_caps admission cancels first ticket before retry.
    agent_headers = {"X-TokenPak-Agent": "agent-lock-retry"}
    body_once = json.dumps(
        {
            "model": "gpt-4o",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "[TPK: allow=once] " + ("w " * 2500)}],
        }
    ).encode()
    prep = prepare_inbound(body_once, "gpt-4o", "sess-lock-retry", agent_headers, config=cfg)
    assert prep.context is not None

    fired = {"n": 0}
    orig_claim = ContextApprovals.claim_reply

    def _flaky_claim(self, *a, **kw):
        fired["n"] += 1
        if fired["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig_claim(self, *a, **kw)

    monkeypatch.setattr(ContextApprovals, "claim_reply", _flaky_claim)
    out = admit_final(prep.context, prep.context.forward_body, "gpt-4o")
    assert out.kind in ("forward", "forward_modified")
    assert fired["n"] == 2
    assert out.admission_ticket is not None
    # Strictly ONE active in-flight ticket (the first attempt's ticket was cancelled on lock).
    assert len(rc_mod._INFLIGHT) == 1
    rc_mod.settle_pending_spend(out.admission_ticket)
    assert len(rc_mod._INFLIGHT) == 0

    # 2. Atomic hold storage: an error inside PendingStore.store() rolls back BOTH pending_requests
    #    and expired_approval_uses so zero partial rows remain, and a clean store creates exactly 1 row.
    cfg_hold = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(tmp_path / "atomic_hold.db"),
        default_context_window_percent=1,
        hard_stop_context_window_percent=99,
        rolling_caps_enabled=False,
        reservations_enabled=False,
    )
    store_atomic = PendingStore(cfg_hold.audit_db_path)
    hold_body = json.dumps(
        {
            "model": "gpt-4o",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "atomic hold " * 2500}],
        }
    ).encode()
    prep_h = prepare_inbound(hold_body, "gpt-4o", "sess-atomic-hold", {}, config=cfg_hold)
    assert prep_h.context is not None
    with sqlite3.connect(cfg_hold.audit_db_path) as conn:
        conn.execute(
            "CREATE TRIGGER fail_q_insert BEFORE INSERT ON expired_approval_uses "
            "BEGIN SELECT RAISE(ABORT, 'simulated_question_failure'); END;"
        )
    out_fail = admit_final(prep_h.context, prep_h.context.forward_body, "gpt-4o")
    assert out_fail.kind == "block"
    assert out_fail.pending_id is None
    with sqlite3.connect(cfg_hold.audit_db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_requests").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM expired_approval_uses").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_q_insert")

    out_ok = admit_final(prep_h.context, prep_h.context.forward_body, "gpt-4o")
    assert out_ok.kind == "block" and out_ok.pending_id is not None
    with sqlite3.connect(cfg_hold.audit_db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_requests").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM expired_approval_uses").fetchone()[0] == 1
        row_resp = conn.execute(
            "SELECT block_response FROM pending_requests WHERE pending_id = ?",
            (out_ok.pending_id,),
        ).fetchone()[0]
        assert row_resp is not None
    assert store_atomic.get_by_id(out_ok.pending_id) is not None

    # 3. [TPK: estimate=on] must NOT decrement a persistent grant's remaining_cost.
    body_grant = json.dumps(
        {
            "model": "gpt-4o",
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "[TPK: allow=15m max=$5.00] " + ("g " * 2500)}
            ],
        }
    ).encode()
    prep_g = prepare_inbound(body_grant, "gpt-4o", "sess-est-grant", {}, config=cfg)
    assert prep_g.context is not None
    out_g = admit_final(prep_g.context, prep_g.context.forward_body, "gpt-4o")
    assert out_g.kind in ("forward", "forward_modified")
    if out_g.admission_ticket:
        rc_mod.settle_pending_spend(out_g.admission_ticket)

    key_g = scope_key("sess-est-grant", "gpt-4o", {})
    with sqlite3.connect(str(db_path)) as conn:
        rem_before = conn.execute(
            "SELECT remaining_cost FROM context_approvals WHERE scope_key = ?", (key_g,)
        ).fetchone()[0]
    assert rem_before is not None and rem_before > 0

    body_est = json.dumps(
        {
            "model": "gpt-4o",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "[TPK: estimate=on] " + ("e " * 2500)}],
        }
    ).encode()
    prep_e = prepare_inbound(body_est, "gpt-4o", "sess-est-grant", {}, config=cfg)
    assert prep_e.context is not None
    out_e = admit_final(prep_e.context, prep_e.context.forward_body, "gpt-4o")
    assert out_e.kind == "estimate"
    with sqlite3.connect(str(db_path)) as conn:
        rem_after = conn.execute(
            "SELECT remaining_cost FROM context_approvals WHERE scope_key = ?", (key_g,)
        ).fetchone()[0]
    assert rem_after == rem_before, "[TPK: estimate=on] must not decrement persistent grant budget"
    assert len(rc_mod._INFLIGHT) == 0


def test_cross_model_cancel_principal_isolation_expiry_atomicity_lost_claim_and_single_replay_dlp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify principal-scoped cross-model cancel, legacy grant revocation, atomic replay expiry
    and persistent-grant transactions, non-forwarding lost-claim replays, and single DLP scan."""
    from tokenpak.proxy.tokenpak_guard import admit_final, prepare_inbound
    from tokenpak.proxy.tokenpak_guard import orchestrator as orch_mod
    from tokenpak.proxy.tokenpak_guard import rolling_caps as rc_mod
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, ReplyClaimLost, scope_key
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db_path = tmp_path / "isolation_atomicity.db"
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db_path),
        default_context_window_percent=1,
        hard_stop_context_window_percent=99,
        rolling_caps_enabled=True,
        rolling_caps_per_fleet_max_cost_usd=100.0,
        reservations_enabled=False,
    )
    rc_mod.reset_caches_for_testing()
    monkeypatch.setattr(orch_mod, "_LAST_EXPIRE_SWEEP", time.time())
    monkeypatch.setattr("tokenpak.proxy.tokenpak_guard._LOCK_RETRY_BACKOFF_SEC", (0.01,))

    store = PendingStore(str(db_path))
    approvals = ContextApprovals(store.path)
    hdr_a = {"X-TokenPak-Fleet": "f1", "X-TokenPak-Agent": "agent-a"}
    hdr_b = {"X-TokenPak-Fleet": "f1", "X-TokenPak-Agent": "agent-b"}

    # 1. Agent A holds a pending request on claude-opus-5-5 and also has a newer settled row on
    #    gpt-4o-mini; Agent B's cancel MUST NOT touch Agent A's hold or grant, while Agent A's
    #    cancel finds Agent A's claude-opus-5-5 hold past the newer settled gpt-4o-mini row and
    #    also revokes a legacy pre-upgrade grant lacking a grant: index row.
    hold_a_body = json.dumps(
        {
            "model": "claude-opus-5-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "agent a big " * 2500}],
        }
    ).encode()
    hold_a = store.store(
        session_id="sess-iso",
        body=hold_a_body,
        headers=hdr_a,
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-opus-5-5",
        projected_tokens=3000,
        projected_cost_usd=0.05,
    )
    settled_a = store.store(
        session_id="sess-iso",
        body=b'{"model":"gpt-4o-mini","messages":[{"role":"user","content":"done"}]}',
        headers=hdr_a,
        target_url="https://api.openai.com/v1/chat/completions",
        provider="openai",
        model="gpt-4o-mini",
        projected_tokens=100,
        projected_cost_usd=0.001,
    )
    store.consume(settled_a.pending_id)
    # Seed a legacy grant (without a grant:* row in expired_approval_uses) for Agent A
    # and a same-model grant for Agent B.
    key_a_opus = scope_key("sess-iso", "claude-opus-5-5", hdr_a)
    key_b_mini = scope_key("sess-iso", "gpt-4o-mini", hdr_b)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO context_approvals VALUES (?, NULL, NULL, NULL)", (key_a_opus,))
        conn.execute("INSERT INTO context_approvals VALUES (?, NULL, NULL, NULL)", (key_b_mini,))

    cancel_b = json.dumps(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "[TPK: cancel]"}]}
    ).encode()
    prep_cb = prepare_inbound(cancel_b, "gpt-4o-mini", "sess-iso", hdr_b, config=cfg)
    assert prep_cb.outcome is not None and prep_cb.outcome.kind == "cancel"
    assert prep_cb.outcome.pending_id is None
    assert store.get_by_id(hold_a.pending_id).status == "pending"
    assert approvals.active(key_a_opus) is True
    assert approvals.active(key_b_mini) is False

    # Re-seed Agent B grant and verify Agent B's "[TPK: cancel] hello" continues (not terminal on A's hold).
    cancel_b_text = json.dumps(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "[TPK: cancel] hello"}]}
    ).encode()
    prep_cbt = prepare_inbound(cancel_b_text, "gpt-4o-mini", "sess-iso", hdr_b, config=cfg)
    assert prep_cbt.outcome is None and prep_cbt.context is not None
    assert store.get_by_id(hold_a.pending_id).status == "pending"

    # Now Agent A cancels from gpt-4o-mini: finds claude-opus-5-5 hold past settled gpt-4o-mini row
    # AND revokes Agent A's legacy grant!
    prep_ca = prepare_inbound(cancel_b, "gpt-4o-mini", "sess-iso", hdr_a, config=cfg)
    assert prep_ca.outcome is not None and prep_ca.outcome.kind == "cancel"
    assert prep_ca.outcome.pending_id == hold_a.pending_id
    assert store.get_by_id(hold_a.pending_id).status == "discarded"
    assert approvals.active(key_a_opus) is False

    # 2. Replay expiry enforced atomically at Phase 3 consumption (never replays expired bytes),
    #    including when a hold expires WHILE waiting for the SQLite writer lock across yes,
    #    allow=once, and allow=15m replies.
    hdr_exp = {"X-TokenPak-Agent": "agent-exp"}
    hold_exp = store.store(
        session_id="sess-exp-race",
        body=json.dumps(
            {
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "expiring " * 2500}],
            }
        ).encode(),
        headers=hdr_exp,
        target_url="https://api.openai.com/v1/chat/completions",
        provider="openai",
        model="gpt-4o",
        projected_tokens=3000,
        projected_cost_usd=0.05,
        ttl_seconds=60.0,
    )
    yes_body = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "yes"}]}
    ).encode()
    prep_exp = prepare_inbound(yes_body, "gpt-4o", "sess-exp-race", hdr_exp, config=cfg)
    assert prep_exp.context is not None and prep_exp.context.scope_replay is not None
    # Hold expires between Phase 1 resolution and Phase 3 consumption.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 5.0, hold_exp.pending_id),
        )
    out_exp = admit_final(prep_exp.context, prep_exp.context.forward_body, "gpt-4o")
    assert out_exp.kind == "block" and out_exp.http_status == 402
    assert out_exp.audit_event == "pending_expired"
    assert json.loads(out_exp.response_body)["error"]["reason"] == "pending_hold_expired"
    assert store.get_by_id(hold_exp.pending_id).status == "pending"
    assert len(rc_mod._INFLIGHT) == 0

    # Writer-wait expiry race: hold is still live when consume_held/consume enters, then
    # clock advances past expires_at specifically while acquiring the writer lock INSIDE
    # consume_held / store.consume (not during earlier text_added() calls).
    import contextlib as _cl

    from tokenpak.proxy.tokenpak_guard import approvals as approvals_mod
    from tokenpak.proxy.tokenpak_guard import pending as pending_mod

    for idx_mode, reply_txt in enumerate(("yes", "[TPK: allow=once] go", "[TPK: allow=15m] go")):
        sess_w = f"sess-writer-wait-{idx_mode}"
        hdr_w = {"X-TokenPak-Agent": f"agent-wait-{idx_mode}"}
        base_now = time.time()
        hold_w = store.store(
            session_id=sess_w,
            body=json.dumps(
                {
                    "model": "gpt-4o",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": f"wait {idx_mode} " * 2500}],
                }
            ).encode(),
            headers=hdr_w,
            target_url="https://api.openai.com/v1/chat/completions",
            provider="openai",
            model="gpt-4o",
            projected_tokens=3000,
            projected_cost_usd=0.05,
            ttl_seconds=60.0,
        )
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (base_now + 1.0, hold_w.pending_id),
            )
        reply_w = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": reply_txt}]}
        ).encode()
        prep_w = prepare_inbound(reply_w, "gpt-4o", sess_w, hdr_w, config=cfg)
        assert prep_w.context is not None and prep_w.context.scope_replay is not None

        clock = {"t": base_now, "in_consume": False}
        orig_connect = ContextApprovals._connect
        orig_write = PendingStore._write
        orig_consume_held = ContextApprovals.consume_held
        orig_store_consume = PendingStore.consume

        def _wrap_consume_held(self, *a, **kw):
            clock["in_consume"] = True
            try:
                return orig_consume_held(self, *a, **kw)
            finally:
                clock["in_consume"] = False

        def _wrap_store_consume(self, *a, **kw):
            clock["in_consume"] = True
            try:
                return orig_store_consume(self, *a, **kw)
            finally:
                clock["in_consume"] = False

        @_cl.contextmanager
        def _advancing_connect(self):
            if clock["in_consume"]:
                clock["t"] = base_now + 2.0  # Expires strictly during consume writer acquisition!
            with orig_connect(self) as conn:
                yield conn

        @_cl.contextmanager
        def _advancing_write(self):
            if clock["in_consume"]:
                clock["t"] = base_now + 2.0
            with orig_write(self) as conn:
                yield conn

        with monkeypatch.context() as mp:
            mp.setattr(approvals_mod.time, "time", lambda: clock["t"])
            mp.setattr(pending_mod.time, "time", lambda: clock["t"])
            mp.setattr(orch_mod.time, "time", lambda: clock["t"])
            mp.setattr(ContextApprovals, "consume_held", _wrap_consume_held)
            mp.setattr(PendingStore, "consume", _wrap_store_consume)
            mp.setattr(ContextApprovals, "_connect", _advancing_connect)
            mp.setattr(PendingStore, "_write", _advancing_write)
            out_w = admit_final(prep_w.context, prep_w.context.forward_body, "gpt-4o")
        assert out_w.kind == "block" and out_w.http_status == 402
        assert out_w.audit_event == "pending_expired"
        assert store.get_by_id(hold_w.pending_id).status == "pending"
        assert approvals.active(scope_key(sess_w, "gpt-4o", hdr_w)) is False
        assert len(rc_mod._INFLIGHT) == 0

    # 3. Lost claim on a replay returns a non-forward block (never forwards unscanned fresh body),
    #    cancels the rolling-cap ticket, and leaves the hold pending.
    hdr_lc = {"X-TokenPak-Agent": "agent-lc"}
    hold_lc = store.store(
        session_id="sess-lost-claim",
        body=json.dumps(
            {
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "held payload " * 2500}],
            }
        ).encode(),
        headers=hdr_lc,
        target_url="https://api.openai.com/v1/chat/completions",
        provider="openai",
        model="gpt-4o",
        projected_tokens=3000,
        projected_cost_usd=0.05,
        ttl_seconds=60.0,
    )
    once_reply = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "[TPK: allow=once] go"}]}
    ).encode()
    prep_lc = prepare_inbound(once_reply, "gpt-4o", "sess-lost-claim", hdr_lc, config=cfg)
    assert prep_lc.context is not None and prep_lc.context.scope_replay is not None
    with monkeypatch.context() as mp:
        mp.setattr(
            ContextApprovals,
            "consume_held",
            lambda *a, **kw: (_ for _ in ()).throw(ReplyClaimLost("lost")),
        )
        out_lc = admit_final(prep_lc.context, prep_lc.context.forward_body, "gpt-4o")
    assert out_lc.kind == "block" and out_lc.http_status == 402
    assert store.get_by_id(hold_lc.pending_id).status == "pending"
    assert len(rc_mod._INFLIGHT) == 0

    # 3b. TRUE block-merged cross-model late [TPK: allow=once] approval (reply_at > 0):
    #     - Prior spent block-0 directive does not poison the fresh merged reply at block 1.
    #     - SQLite lock exhaustion on consume_expired returns 503 with ZERO partial commit.
    #     - End-to-end proxy with block-collapsing model switch strips the directive cleanly
    #       (setting directive_stripped=True), fails closed (402) if the directive cannot be
    #       stripped cleanly, and fails closed (402) if stripping reserializes 1e400 -> Infinity.
    from tokenpak.proxy.tokenpak_guard import resolve_cross_model_hold
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn as _appr_turn

    hdr_cm = {"X-TokenPak-Agent": "agent-cross-late"}
    held_text = "cross expired " * 2500
    block0_text = "[TPK: max=1k_tokens] " + held_text
    merged_cm_in = json.dumps(
        {
            "model": "gpt-4o-mini",
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": block0_text},
                        {"type": "text", "text": "[TPK: allow=once] proceed"},
                    ],
                }
            ],
        }
    ).encode()
    # Mark block-0 as spent on inbound model so Phase 1 sets ctx.spent=True.
    approvals.claim_reply(
        scope_key("sess-cross-late", "gpt-4o-mini", hdr_cm), _appr_turn(merged_cm_in, 0)
    )
    hold_cm2 = store.store(
        session_id="sess-cross-late",
        body=json.dumps(
            {
                "model": "claude-opus-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": [{"type": "text", "text": block0_text}]}],
            }
        ).encode(),
        headers=hdr_cm,
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-opus-5-5",
        projected_tokens=3000,
        projected_cost_usd=0.05,
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 5.0, hold_cm2.pending_id),
        )
    merged_cm_transformed = json.dumps(
        {
            "model": "claude-opus-5-5",
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": block0_text},
                        {"type": "text", "text": "[TPK: allow=once] proceed"},
                    ],
                }
            ],
        }
    ).encode()
    prep_cm = prepare_inbound(merged_cm_in, "gpt-4o-mini", "sess-cross-late", hdr_cm, config=cfg)
    assert prep_cm.context is not None and prep_cm.context.spent is True
    assert b"[TPK: allow=once]" in prep_cm.context.forward_body
    cross_cm = resolve_cross_model_hold(prep_cm.context, "claude-opus-5-5", merged_cm_transformed)
    assert cross_cm.context is not None and cross_cm.context.late_pending is not None
    assert cross_cm.context.reply_at == 1
    assert cross_cm.context.tip_directive is not None
    assert cross_cm.context.tip_directive.allow_scope == "once"
    assert b"[TPK: allow=once]" not in cross_cm.context.forward_body
    # Lock exhaustion during consume_expired returns 503 with ZERO partial commit.
    with monkeypatch.context() as mp:
        mp.setattr(
            ContextApprovals,
            "consume_expired",
            lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        out_cm_busy = admit_final(
            cross_cm.context, cross_cm.context.forward_body, "claude-opus-5-5"
        )
    assert out_cm_busy.http_status == 503
    assert store.get_by_id(hold_cm2.pending_id).status == "pending"
    assert len(rc_mod._INFLIGHT) == 0
    key_cm = scope_key("sess-cross-late", "claude-opus-5-5", hdr_cm)
    with sqlite3.connect(str(db_path)) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM expired_approval_uses WHERE scope_key = ?", (key_cm,)
            ).fetchone()[0]
            == 0
        )
    out_cm_ok = admit_final(cross_cm.context, cross_cm.context.forward_body, "claude-opus-5-5")
    assert out_cm_ok.kind in ("forward", "forward_modified")
    assert store.get_by_id(hold_cm2.pending_id).status == "consumed"
    if out_cm_ok.admission_ticket:
        rc_mod.settle_pending_spend(out_cm_ok.admission_ticket)
    assert len(rc_mod._INFLIGHT) == 0

    # End-to-end proxy test for Phase 2b merged directive stripping across block collapse,
    # unstrippable mutation (402), and 1e400 -> Infinity post-strip revalidation (402).
    up_cm, up_cm_port, cap_cm = _start_upstream(_ok_openai)
    cm_mode = {"kind": "collapse"}

    def _cm_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "claude-opus-5-5"
        if cm_mode["kind"] == "collapse":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [blocks[1]]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "unstrippable":
            data["messages"] = [{"role": "user", "content": "plain text"}]
            data["extra"] = "[TPK: allow=once]"
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "overflow_literal":
            raw_json = json.dumps(data).replace(
                '"max_tokens": 64', '"max_tokens": 64, "temp": 1e400'
            )
            return raw_json.encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "wrong_dir_unstrippable":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [
                    {"type": "text", "text": "[TPK: reason=other] changed"},
                    {"type": "text", "text": "prefix [TPK: allow=once] go"},
                ]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "ambiguous_dup":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [
                    {"type": "text", "text": "[TPK: allow=once] changed"},
                    {"type": "text", "text": "[TPK: allow=once] go"},
                ]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "dup_keep_prefix":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [
                    {"type": "text", "text": f"[TPK: allow=once] {blocks[0]['text']}"},
                    blocks[1],
                ]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "dup_prefix_and_midtext":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [
                    {"type": "text", "text": "[TPK: allow=once] changed"},
                    {"type": "text", "text": "prefix [TPK: allow=once] go"},
                ]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        if cm_mode["kind"] == "wrong_dir_b0_valid_b1":
            blocks = data["messages"][0]["content"]
            if isinstance(blocks, list) and len(blocks) == 2:
                data["messages"][0]["content"] = [
                    {"type": "text", "text": "[TPK: reason=other] changed"},
                    blocks[1],
                ]
            return json.dumps(data).encode("utf-8"), 2000, 2000, 0
        return json.dumps(data).encode("utf-8"), 2000, 2000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")
    proxy_cm, base_cm = _start_proxy(
        tmp_path / "cm_e2e", monkeypatch, up_cm_port, request_hook=_cm_hook
    )
    try:
        cm_headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cm-e2e",
            "X-TokenPak-Agent": "agent-cm-e2e",
        }
        held_blk = "merged e2e " * 1500
        cm_mode["kind"] = "keep"
        r_cm1 = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": [{"type": "text", "text": held_blk}]}],
            },
            timeout=5.0,
        )
        assert r_cm1.status_code == 402
        cm_pid = r_cm1.json()["error"]["pending_id"]
        from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_cm_cfg

        cm_db = Path(_load_cm_cfg().audit_db_path)

        with sqlite3.connect(str(cm_db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 5.0, cm_pid),
            )

        # Unstrippable transformed body -> fails closed 402, 0 sends, hold stays pending!
        cm_mode["kind"] = "unstrippable"
        r_cm_unstrip = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": held_blk},
                            {"type": "text", "text": "[TPK: allow=once] go"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_cm_unstrip.status_code == 402 and cap_cm == []

        # 1e400 literal becoming Infinity on post-strip reserialization -> fails closed 402!
        cm_mode["kind"] = "overflow_literal"
        r_cm_inf = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": held_blk},
                            {"type": "text", "text": "[TPK: allow=once] go"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_cm_inf.status_code == 402 and cap_cm == []

        # Unrelated block-0 directive + unstrippable mid-text approval -> fails closed 402!
        cm_mode["kind"] = "wrong_dir_unstrippable"
        r_cm_wrong = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": held_blk},
                            {"type": "text", "text": "[TPK: allow=once] go"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_cm_wrong.status_code == 402 and cap_cm == []

        # Ambiguous duplicate approval directive across two blocks -> fails closed 402!
        for dup_kind in ("ambiguous_dup", "dup_keep_prefix", "dup_prefix_and_midtext"):
            cm_mode["kind"] = dup_kind
            r_cm_dup = httpx.post(
                f"{base_cm}/v1/chat/completions",
                headers=cm_headers,
                json={
                    "model": "gpt-4o-mini",
                    "max_tokens": 64,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": held_blk},
                                {"type": "text", "text": "[TPK: allow=once] go"},
                            ],
                        }
                    ],
                },
                timeout=5.0,
            )
            assert r_cm_dup.status_code == 402 and cap_cm == [], f"failed for {dup_kind}"

        # Unrelated block-0 directive + valid block-1 approval -> strips ONLY block-1 approval!
        cm_mode["kind"] = "wrong_dir_b0_valid_b1"
        r_cm_b1 = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": held_blk},
                            {"type": "text", "text": "[TPK: allow=once] go"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_cm_b1.status_code == 200
        assert len(cap_cm) == 1
        assert b"[TPK: allow=once]" not in cap_cm[0]["body"]
        assert b"[TPK: reason=other]" in cap_cm[0]["body"]
        assert cap_cm[0]["headers"].get("x-tokenpak-directive-stripped") != "false"
        # Check execution receipt recorded directive stripping cleanly.
        assert proxy_cm.last_execution_receipt is not None
        assert proxy_cm.last_execution_receipt.directive_stripped is True

        # Fresh expired hold for block-collapsing transform case.
        cm_headers_col = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cm-collapse",
            "X-TokenPak-Agent": "agent-cm-collapse",
        }
        cm_mode["kind"] = "keep"
        r_cm_c1 = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_col,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": [{"type": "text", "text": held_blk}]}],
            },
            timeout=5.0,
        )
        assert r_cm_c1.status_code == 402
        cm_c_pid = r_cm_c1.json()["error"]["pending_id"]
        with sqlite3.connect(str(cm_db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 5.0, cm_c_pid),
            )

        # Block-collapsing transform -> strips directive cleanly, 200 OK, zero [TPK: upstream!
        cm_mode["kind"] = "collapse"
        r_cm_ok = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_col,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": held_blk},
                            {"type": "text", "text": "[TPK: allow=once] go"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_cm_ok.status_code == 200
        assert len(cap_cm) == 2
        assert b"[TPK:" not in cap_cm[1]["body"]

        # Plain merged "yes" behind a Phase-1-stripped block-0 directive -> 200 OK, hold consumed!
        cm_headers_yes = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cm-plain-yes",
            "X-TokenPak-Agent": "agent-cm-plain-yes",
        }
        cm_mode["kind"] = "keep"
        r_yes_hold = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_yes,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": f"[TPK: max=1k_tokens] {held_blk}"}],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_yes_hold.status_code == 402
        yes_pid = r_yes_hold.json()["error"]["pending_id"]
        with sqlite3.connect(str(cm_db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 5.0, yes_pid),
            )
        r_yes_ok = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_yes,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"[TPK: max=1k_tokens] {held_blk}"},
                            {"type": "text", "text": "yes"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_yes_ok.status_code == 200
        assert len(cap_cm) == 3
        assert b"[TPK:" not in cap_cm[2]["body"]
        with sqlite3.connect(str(cm_db)) as conn:
            yes_status = conn.execute(
                "SELECT status FROM pending_requests WHERE pending_id = ?", (yes_pid,)
            ).fetchone()[0]
        assert yes_status == "consumed"

        # Ambiguous-reply fallback on expired hold with a non-acting merged directive at block 1
        # resets reply_at to 0, yet Phase 2b MUST still strip the block-1 directive.
        cm_headers_amb = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-cm-amb-fallback",
            "X-TokenPak-Agent": "agent-cm-amb-fallback",
        }
        cm_mode["kind"] = "keep"
        r_amb_hold = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_amb,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": held_blk}],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_amb_hold.status_code == 402
        amb_pid = r_amb_hold.json()["error"]["pending_id"]
        with sqlite3.connect(str(cm_db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 5.0, amb_pid),
            )
        r_amb_ok = httpx.post(
            f"{base_cm}/v1/chat/completions",
            headers=cm_headers_amb,
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 64,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"[TPK: allow=once] {held_blk}"},
                            {"type": "text", "text": "[TPK: reason=retry] unrelated follow-up"},
                        ],
                    }
                ],
            },
            timeout=5.0,
        )
        assert r_amb_ok.status_code == 200
        assert len(cap_cm) == 4
        assert b"[TPK:" not in cap_cm[3]["body"]
    finally:
        proxy_cm.stop()
        up_cm.shutdown()

    # 4. Atomic replay consumption + persistent grant creation rolls back cleanly on SQLite lock
    #    and succeeds on retry without losing the hold or leaking rolling-cap tickets.
    hdr_tx = {"X-TokenPak-Agent": "agent-tx"}
    hold_tx = store.store(
        session_id="sess-atomic-replay-grant",
        body=json.dumps(
            {
                "model": "gpt-4o",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "atomic replay grant " * 2500}],
            }
        ).encode(),
        headers=hdr_tx,
        target_url="https://api.openai.com/v1/chat/completions",
        provider="openai",
        model="gpt-4o",
        projected_tokens=3000,
        projected_cost_usd=0.05,
        ttl_seconds=60.0,
    )
    grant_reply = json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "[TPK: allow=15m] go"}]}
    ).encode()
    prep_tx = prepare_inbound(grant_reply, "gpt-4o", "sess-atomic-replay-grant", hdr_tx, config=cfg)
    assert prep_tx.context is not None and prep_tx.context.scope_replay is not None

    orig_insert_grant = ContextApprovals._insert_grant_in_tx
    tx_calls = {"n": 0}

    def _flaky_grant_in_tx(self, conn, *a, **kw):
        tx_calls["n"] += 1
        if tx_calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig_insert_grant(self, conn, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(ContextApprovals, "_insert_grant_in_tx", _flaky_grant_in_tx)
        out_tx = admit_final(prep_tx.context, prep_tx.context.forward_body, "gpt-4o")
    assert out_tx.kind == "replay"
    assert tx_calls["n"] == 2
    assert store.get_by_id(hold_tx.pending_id).status == "consumed"
    assert approvals.active(scope_key("sess-atomic-replay-grant", "gpt-4o", hdr_tx)) is True
    assert len(rc_mod._INFLIGHT) == 1
    rc_mod.settle_pending_spend(out_tx.admission_ticket)
    assert len(rc_mod._INFLIGHT) == 0

    # 5. Same-model replay scans held bytes STRICTLY ONCE with DLP (not twice).
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")
    proxy_srv, base_url = _start_proxy(tmp_path / "dlp_once", monkeypatch, up_port)
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-dlp-once-replay",
        }
        r_hold = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "word " * 1500}],
            },
            timeout=5.0,
        )
        assert r_hold.status_code == 402

        from tokenpak.security.dlp import DLPScanner

        scan_calls = {"n": 0}
        orig_scan = DLPScanner.scan_request_text

        def _counting_scan(self, text):
            scan_calls["n"] += 1
            return orig_scan(self, text)

        with monkeypatch.context() as mp:
            mp.setattr(DLPScanner, "scan_request_text", _counting_scan)
            r_rep = httpx.post(
                f"{base_url}/v1/chat/completions",
                headers=headers,
                json={
                    "model": "claude-opus-5-5",
                    "max_tokens": 512,
                    "messages": [
                        {"role": "user", "content": "word " * 1500},
                        {"role": "assistant", "content": "Blocked"},
                        {"role": "user", "content": "yes"},
                    ],
                },
                timeout=5.0,
            )
        assert r_rep.status_code == 200
        assert len(captured) == 1
        assert scan_calls["n"] == 1, (
            f"expected 1 DLP scan on same-model replay, got {scan_calls['n']}"
        )
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_malformed_transformed_model_edge_cases_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Lone-surrogate, non-string, empty, UTF-16, and array bodies fail closed (402) both with and without transforms."""
    up_srv, up_port, captured = _start_upstream(_ok_openai)
    case = {"raw": b""}

    def _emit_bad(body: bytes, model: str, trace: Any):
        return case["raw"], 100, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    proxy_srv, base_url = _start_proxy(tmp_path, monkeypatch, up_port, request_hook=_emit_bad)
    try:
        headers = {
            "Authorization": "Bearer sk-proj-test-key",
            "X-TokenPak-Session": "sess-malformed-edges",
        }
        bad_payloads = [
            b'{"model": "\\ud800", "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": ["gpt-4o"], "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": {"name": "gpt-4o"}, "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": true, "messages": [{"role": "user", "content": "hi"}]}',
            b'[{"role": "user", "content": "top-level array"}]',
            b'{"model": "gpt-4o", "temperature": NaN, "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": "gpt-4o", "temperature": Infinity, "messages": [{"role": "user", "content": "hi"}]}',
            b"",
            '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'.encode("utf-16"),
            '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'.encode(
                "utf-16-le"
            ),
            '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'.encode(
                "utf-16-be"
            ),
            '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'.encode(
                "utf-32-le"
            ),
            '{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}'.encode(
                "utf-32-be"
            ),
        ]
        for raw in bad_payloads:
            case["raw"] = raw
            resp = httpx.post(
                f"{base_url}/v1/chat/completions",
                headers=headers,
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
            assert resp.status_code == 402, f"expected 402 for {raw!r}, got {resp.status_code}"
        assert captured == []
    finally:
        proxy_srv.stop()
        up_srv.shutdown()

    # Untransformed inbound lone-surrogate / non-string model also fails closed (402).
    up_srv2, up_port2, captured2 = _start_upstream(_ok_openai)
    proxy_srv2, base_url2 = _start_proxy(tmp_path / "untransformed_bad", monkeypatch, up_port2)
    try:
        headers2 = {
            "Authorization": "Bearer sk-proj-test-key",
            "Content-Type": "application/json",
            "X-TokenPak-Session": "sess-untransformed-bad",
        }
        for raw_in in (
            b'{"model": "\\ud800", "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": ["gpt-4o"], "messages": [{"role": "user", "content": "hi"}]}',
            b'{"model": "gpt-4o", "temp": 1e400, "messages": [{"role": "user", "content": "[TPK: reason=test] hi"}]}',
        ):
            r_bad = httpx.post(
                f"{base_url2}/v1/chat/completions",
                headers=headers2,
                content=raw_in,
                timeout=5.0,
            )
            assert r_bad.status_code == 402, f"expected 402 on untransformed {raw_in!r}"
        assert captured2 == []
    finally:
        proxy_srv2.stop()
        up_srv2.shutdown()

    # Post-DLP redaction of model updates the admitted/logged model before Phase 3 admission.
    up_srv3, up_port3, captured3 = _start_upstream(_ok_openai)

    def _inject_email_model(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["model"] = "user@example.com"
        return json.dumps(data).encode("utf-8"), 100, 100, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", "1")
    seen_admit_models: list[str] = []
    from tokenpak.proxy import tokenpak_guard as _tg_mod
    from tokenpak.security.dlp import DLPScanner as _DlpCls

    orig_admit_fn = _tg_mod.admit_final

    def _spy_admit(ctx, final_body, final_model, **kw):
        seen_admit_models.append(final_model)
        return orig_admit_fn(ctx, final_body, final_model, **kw)

    proxy_srv3, base_url3 = _start_proxy(
        tmp_path / "post_dlp_model", monkeypatch, up_port3, request_hook=_inject_email_model
    )
    try:
        with monkeypatch.context() as mp:
            mp.setattr(_tg_mod, "admit_final", _spy_admit)
            r_red = httpx.post(
                f"{base_url3}/v1/chat/completions",
                headers={
                    "Authorization": "Bearer sk-proj-test-key",
                    "X-TokenPak-Session": "sess-post-dlp-model",
                },
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
        assert r_red.status_code == 200
        assert len(captured3) == 1
        sent_model = json.loads(captured3[0]["body"].decode("utf-8"))["model"]
        assert sent_model != "user@example.com"
        assert seen_admit_models == [sent_model]

        # Fail-closed 403 if ONLY the final post-transform DLP redaction pass yields malformed JSON
        # (initial DLP pass runs normally so the transform hook succeeds and final DLP executes).
        # The scan refuses it before the guard: nobody can tell its names from its values.
        orig_redact = _DlpCls._redact_request_text
        final_dlp_corrupted = {"count": 0}

        def _corrupt_final_dlp_only(self, text: str) -> str:
            if "user@example.com" in text:
                final_dlp_corrupted["count"] += 1
                return "{malformed json"
            return orig_redact(self, text)

        with monkeypatch.context() as mp:
            mp.setattr(_tg_mod, "admit_final", _spy_admit)
            mp.setattr(_DlpCls, "_redact_request_text", _corrupt_final_dlp_only)
            r_bad_dlp = httpx.post(
                f"{base_url3}/v1/chat/completions",
                headers={
                    "Authorization": "Bearer sk-proj-test-key",
                    "X-TokenPak-Session": "sess-post-dlp-bad",
                },
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5.0,
            )
        assert final_dlp_corrupted["count"] == 1
        assert r_bad_dlp.status_code == 403
        assert r_bad_dlp.json()["error"]["type"] == "dlp_block"
        assert len(seen_admit_models) == 1
        assert len(captured3) == 1
    finally:
        proxy_srv3.stop()
        up_srv3.shutdown()


def test_replay_cache_origin_uses_held_route_plan_for_anthropic_and_gemini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay marker attribution derives from the held request's hold-time eligibility:

    1. Normalized Anthropic replay reports ``unknown`` (even when approved via a
       byte-exact Claude Code session header on the same session ID).
    2. Normalized Gemini replay with ``cachedContent`` keeps ``client``.
    3. OAuth-only Anthropic hold (no ``X-Claude-Code-Session-Id``) keeps ``client``.
    4. Hybrid hold approved after switching to transparent keeps ``unknown``
       (ignoring any client-supplied spoof header regardless of case).
    5. Transparent hold approved after switching back to hybrid keeps ``client``.
    """

    def _dual_upstream(idx: int, path: str, headers: dict[str, str], body: bytes):
        if "generateContent" in path:
            return (
                200,
                json.dumps(
                    {
                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                        "usageMetadata": {
                            "promptTokenCount": 9000,
                            "candidatesTokenCount": 50,
                            "totalTokenCount": 9050,
                            "cachedContentTokenCount": 6000,
                        },
                    }
                ).encode(),
            )
        return (
            200,
            json.dumps(
                {
                    "id": "msg_replay_attr",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "cache_read_input_tokens": 6000,
                    },
                }
            ).encode(),
        )

    up_srv, up_port, captured = _start_upstream(_dual_upstream)
    monkeypatch.setenv("TOKENPAK_UPSTREAM_GOOGLE", f"http://127.0.0.1:{up_port}")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.0005")
    proxy_srv, base_url = _start_proxy(tmp_path / "replay_attr", monkeypatch, up_port)
    try:
        # 1. Normalized Anthropic hold approved via byte-exact Claude Code header -> "unknown".
        norm_anth_headers = {
            "x-api-key": "sk-ant-synthetic-test",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-route-switch",
        }
        held_anth = {
            "model": "claude-opus-5-5",
            "max_tokens": 64,
            "system": "You help.",
            "messages": [{"role": "user", "content": "word " * 1500}],
        }
        r1 = httpx.post(
            f"{base_url}/v1/messages", headers=norm_anth_headers, json=held_anth, timeout=5.0
        )
        assert r1.status_code == 402
        cc_approve_headers = {
            "x-api-key": "sk-ant-synthetic-test",
            "anthropic-version": "2023-06-01",
            "X-Claude-Code-Session-Id": "sess-route-switch",
        }
        r2 = httpx.post(
            f"{base_url}/v1/messages",
            headers=cc_approve_headers,
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r2.status_code == 200
        assert len(captured) == 1
        assert b"cache_control" in captured[0]["body"]

        # 2. Normalized Gemini hold with cachedContent -> approved -> "client" (never "proxy").
        gem_headers = {
            "Authorization": "Bearer synthetic-google-token",
            "x-goog-api-key": "k",
            "X-TokenPak-Session": "sess-gemini-cached",
        }
        gem_path = "/v1beta/models/gemini-2.5-pro:generateContent"
        r3 = httpx.post(
            f"{base_url}{gem_path}",
            headers=gem_headers,
            json={
                "cachedContent": "cachedContents/test-123",
                "contents": [{"role": "user", "parts": [{"text": "gemini " * 2500}]}],
            },
            timeout=5.0,
        )
        assert r3.status_code == 402
        r4 = httpx.post(
            f"{base_url}{gem_path}",
            headers=gem_headers,
            json={"contents": [{"role": "user", "parts": [{"text": "yes"}]}]},
            timeout=5.0,
        )
        assert r4.status_code == 200
        assert len(captured) == 2

        # 3. OAuth-only Anthropic hold (no X-Claude-Code-Session-Id) approved via OAuth -> "client".
        oauth_headers = {
            "Authorization": "Bearer sk-ant-oat01-synthetic-oauth-token",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-oauth-only",
        }
        held_oauth = {
            "model": "claude-opus-5-5",
            "max_tokens": 64,
            "system": "You help.",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "oauth " * 1500,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            ],
        }
        r5 = httpx.post(
            f"{base_url}/v1/messages", headers=oauth_headers, json=held_oauth, timeout=5.0
        )
        assert r5.status_code == 402
        r6 = httpx.post(
            f"{base_url}/v1/messages",
            headers=oauth_headers,
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r6.status_code == 200
        assert len(captured) == 3
        assert "x-tokenpak-held-cache-markers-eligible" not in captured[2]["headers"]

        # 4. Hybrid hold approved after switching proxy to transparent mode -> still "unknown"
        #    (and lowercase client-supplied spoof header "0" on hybrid hold is stripped).
        spoof_headers = {
            "x-api-key": "sk-ant-synthetic-test",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-hybrid-to-transparent",
            "x-tokenpak-held-cache-markers-eligible": "0",
        }
        r7 = httpx.post(
            f"{base_url}/v1/messages", headers=spoof_headers, json=held_anth, timeout=5.0
        )
        assert r7.status_code == 402
        proxy_srv.compilation_mode = "transparent"
        r8 = httpx.post(
            f"{base_url}/v1/messages",
            headers=spoof_headers,
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r8.status_code == 200
        assert len(captured) == 4
        assert "x-tokenpak-held-cache-markers-eligible" not in captured[3]["headers"]

        # 5. Transparent hold approved after switching proxy back to hybrid mode -> "client".
        trans_headers = {
            "x-api-key": "sk-ant-synthetic-test",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-transparent-to-hybrid",
        }
        r9 = httpx.post(
            f"{base_url}/v1/messages", headers=trans_headers, json=held_oauth, timeout=5.0
        )
        assert r9.status_code == 402
        proxy_srv.compilation_mode = "hybrid"
        r10 = httpx.post(
            f"{base_url}/v1/messages",
            headers=trans_headers,
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r10.status_code == 200
        assert len(captured) == 5
        assert "x-tokenpak-held-cache-markers-eligible" not in captured[4]["headers"]

        assert proxy_srv.monitor.flush(timeout=5.0)
        with sqlite3.connect(str(proxy_srv.monitor.db_path)) as conn:
            origins = conn.execute(
                "SELECT model, cache_origin FROM requests ORDER BY id"
            ).fetchall()
        assert origins == [
            ("claude-opus-5-5", "unknown"),
            ("gemini-2.5-pro", "client"),
            ("claude-opus-5-5", "client"),
            ("claude-opus-5-5", "unknown"),
            ("claude-opus-5-5", "client"),
        ]
    finally:
        proxy_srv.stop()
        up_srv.shutdown()


def test_repeated_agent_header_keeps_first_value_for_guard_and_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated ``X-TokenPak-Agent`` headers preserve first-value-wins semantics
    so guard rolling-cap attribution and monitor.db agree on ``alpha``.
    """
    from tokenpak.proxy import tokenpak_guard

    def _ok_responder(idx: int, path: str, headers: dict[str, str], body: bytes):
        return (
            200,
            json.dumps(
                {
                    "id": "msg_dup_agent",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            ).encode(),
        )

    up_srv, up_port, captured = _start_upstream(_ok_responder)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "10.0")
    proxy_srv, base_url = _start_proxy(tmp_path / "dup_agent_hdr", monkeypatch, up_port)
    seen_guard_headers: list[dict[str, str]] = []
    orig_prepare = tokenpak_guard.prepare_inbound

    def _spy_prepare(body, model, session, headers, **kwargs):
        seen_guard_headers.append(dict(headers))
        return orig_prepare(body, model, session, headers, **kwargs)

    monkeypatch.setattr(tokenpak_guard, "prepare_inbound", _spy_prepare)
    try:
        resp = httpx.post(
            f"{base_url}/v1/messages",
            headers=[
                ("x-api-key", "sk-ant-synthetic-test"),
                ("anthropic-version", "2023-06-01"),
                ("X-TokenPak-Session", "sess-dup-agent"),
                ("X-TokenPak-Agent", "alpha"),
                ("X-TokenPak-Agent", "beta"),
                ("x-tokenpak-held-cache-markers-eligible", "0"),
            ],
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert len(captured) == 1
        assert len(seen_guard_headers) == 1
        guard_hdrs = seen_guard_headers[0]
        assert guard_hdrs.get("X-TokenPak-Agent") == "alpha"
        assert "x-tokenpak-held-cache-markers-eligible" not in guard_hdrs
        assert guard_hdrs.get("X-TokenPak-Held-Cache-Markers-Eligible") == "1"
        assert proxy_srv.monitor.flush(timeout=5.0)
        with sqlite3.connect(str(proxy_srv.monitor.db_path)) as conn:
            rows = conn.execute("SELECT agent_id FROM requests ORDER BY id").fetchall()
        assert rows == [("alpha",)]
    finally:
        proxy_srv.stop()
        up_srv.shutdown()
