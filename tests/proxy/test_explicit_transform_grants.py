# SPDX-License-Identifier: Apache-2.0
"""Regression tests for explicit normalized-route transform grants.

Verifies:
1. ``NORMALIZED_ROUTE_TRANSFORMS`` is an explicit 6-member allowlist literal
   (never derived dynamically via ``frozenset(Transform)`` or enum iteration).
2. Hypothetical future ``Transform`` enum members (such as ``MODEL_FIELD_SWAP``
   or an arbitrary ``FUTURE_TRANSFORM``) are denied by default on normalized
   and byte-exact routes unless explicitly granted.
3. Byte-exact routes grant zero transforms and preserve outbound wire bytes
   through the shipping ``ProxyServer`` handler except supported explicit user
   control directives (``[TPK:]`` / ``[TIP:]``).
4. All six current normalized transforms are exercised through the shipping
   ``ProxyServer`` handler against a loopback upstream, while final privacy
   scans run independently of ``Transform.DLP_REDACT``, approved replays do not
   reapply mutations, and existing ``RouteExecutionReceipt`` fields stay intact.
5. Transform grant policy stays independent of proxy dispatch.
"""

from __future__ import annotations

import ast
import dataclasses
import http.server
import inspect
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from tokenpak.core import route_plan as route_plan_mod
from tokenpak.core.route_plan import (
    BYTE_EXACT_TRANSFORMS,
    NORMALIZED_ROUTE_TRANSFORMS,
    RouteExecutionReceipt,
    RoutePlan,
    Transform,
)
from tokenpak.proxy import config as proxy_config
from tokenpak.proxy import server as proxy_server_mod
from tokenpak.proxy import tool_schema_registry as tsr
from tokenpak.proxy import vault_bridge
from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_SDK
from tokenpak.proxy.route_policy import ROUTE_DEFAULT, build_route_plan
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard import usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import reset_schema_cache_for_testing

EXPECTED_NORMALIZED_MEMBER_NAMES: frozenset[str] = frozenset(
    {
        "TPK_DIRECTIVE_STRIP",
        "TOOL_SCHEMA_NORMALIZE",
        "CACHE_MARKERS",
        "CAPSULE",
        "VAULT_INJECT",
        "DLP_REDACT",
    }
)

EXPECTED_NORMALIZED_TRANSFORMS: frozenset[Transform] = frozenset(
    {
        Transform.TPK_DIRECTIVE_STRIP,
        Transform.TOOL_SCHEMA_NORMALIZE,
        Transform.CACHE_MARKERS,
        Transform.CAPSULE,
        Transform.VAULT_INJECT,
        Transform.DLP_REDACT,
    }
)

EXPECTED_RECEIPT_FIELDS: tuple[str, ...] = (
    "route_plan",
    "outcome",
    "applied_transforms",
    "skipped_transforms",
    "decision_reason",
    "session_id",
    "connection_class",
    "cache_window",
    "cache_creation_ephemeral_1h_input_tokens",
    "cache_creation_ephemeral_5m_input_tokens",
    "ttl_seconds",
    "directive_stripped",
)

# Synthetic secret split across literals to satisfy static secret scanners.
_SYNTHETIC_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_ANTHROPIC_KEY = "sk-" + "ant-api03-test"
_OAUTH_BEARER = "Bearer sk-" + "ant-oat01-placeholder"
_OPENAI_BEARER = "Bearer sk-" + "proj-test"


@pytest.fixture(autouse=True)
def _isolate_env_and_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate filesystem state, guard stores, and process-global registries."""
    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(env_key, raising=False)
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()
    monkeypatch.setattr(tsr, "_registry", tsr.ToolSchemaRegistry())
    monkeypatch.setattr(proxy_config, "VAULT_INJECTION_ENABLED", False)

    home_dir = tmp_path / "tpk_home"
    audit_db = tmp_path / "spend_guard.db"
    monitor_db = tmp_path / "monitor.db"
    ledger_db = tmp_path / "execution_ledger.db"
    session_dir = tmp_path / "companion_run"

    monkeypatch.setenv("TOKENPAK_HOME", str(home_dir))
    monkeypatch.setenv("TOKENPAK_DB", str(monitor_db))
    monkeypatch.setenv("TOKENPAK_MONITOR_DB", str(monitor_db))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(ledger_db))
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(session_dir))
    monkeypatch.setenv("TOKENPAK_ENABLE_PLUGINS", "0")
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_MODE", "hybrid")
    monkeypatch.setenv("TOKENPAK_COMPILATION_MODE", "hybrid")
    yield
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_receipt(proxy_srv: ProxyServer, *, timeout: float = 2.0) -> RouteExecutionReceipt:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = proxy_srv.last_execution_receipt
        if rec is not None:
            return rec
        time.sleep(0.02)
    pytest.fail("ProxyServer did not publish last_execution_receipt within timeout")


def _wait_for_session_receipt(
    proxy_srv: ProxyServer, session_id: str, *, timeout: float = 2.0
) -> RouteExecutionReceipt:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = proxy_srv.get_session_receipt(session_id)
        if rec is not None:
            return rec
        time.sleep(0.02)
    pytest.fail(f"ProxyServer did not publish receipt for session {session_id!r} within timeout")


def _start_mock_upstream(
    responder: Callable[[int, str, dict[str, str], bytes], tuple[int, bytes]],
) -> tuple[http.server.ThreadingHTTPServer, int, list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            captured.append({"path": self.path, "headers": hdrs, "body": raw})
            status, resp_body = responder(len(captured), self.path, hdrs, raw)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

    port = _free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, captured


def _anthropic_ok(idx: int, _path: str, _hdrs: dict[str, str], _raw: bytes) -> tuple[int, bytes]:
    return (
        200,
        json.dumps(
            {
                "id": f"msg_{idx}",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 10,
                    "cache_creation_input_tokens": 420,
                    "cache_read_input_tokens": 0,
                    "cache_creation": {
                        "ephemeral_1h_input_tokens": 0,
                        "ephemeral_5m_input_tokens": 420,
                    },
                },
            }
        ).encode("utf-8"),
    )


def _openai_ok(idx: int, _path: str, _hdrs: dict[str, str], _raw: bytes) -> tuple[int, bytes]:
    return (
        200,
        json.dumps(
            {
                "id": f"chatcmpl-{idx}",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 10},
            }
        ).encode("utf-8"),
    )


def _start_proxy(
    monkeypatch: pytest.MonkeyPatch,
    upstream_port: int,
    *,
    request_hook: Callable[..., Any] | None = None,
    spend_guard_enabled: bool = False,
    compilation_mode: str = "hybrid",
) -> tuple[ProxyServer, str]:
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1" if spend_guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1" if spend_guard_enabled else "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{upstream_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{upstream_port}")

    port = _free_port()
    srv = ProxyServer(
        host="127.0.0.1",
        port=port,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com"},
        request_hook=request_hook,
        compilation_mode=compilation_mode,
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


def _route_plan_source() -> tuple[Path, str, ast.Module]:
    path = Path(inspect.getsourcefile(route_plan_mod) or route_plan_mod.__file__)
    source = path.read_text(encoding="utf-8")
    return path, source, ast.parse(source, filename=str(path))


def _exec_route_plan_with_extra_transforms(extra_members: dict[str, str]) -> dict[str, Any]:
    """Execute the actual ``route_plan.py`` AST with additional ``Transform`` members.

    Simulates adding future ``Transform`` members (such as ``MODEL_FIELD_SWAP``
    or an arbitrary ``FUTURE_TRANSFORM``) directly to the real module source in
    an isolated namespace without touching global state or production files.
    """
    path, _source, tree = _route_plan_source()
    found_transform_cls = False
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Transform":
            found_transform_cls = True
            for member_name, member_val in extra_members.items():
                node.body.append(
                    ast.Assign(
                        targets=[ast.Name(id=member_name, ctx=ast.Store())],
                        value=ast.Constant(value=member_val),
                    )
                )
            break
    assert found_transform_cls, "Transform class definition not found in route_plan.py"
    ast.fix_missing_locations(tree)
    mod_name = "_simulated_route_plan"
    sim_mod = types.ModuleType(mod_name)
    sim_mod.__file__ = str(path)
    sys.modules[mod_name] = sim_mod
    try:
        exec(compile(tree, filename=str(path), mode="exec"), sim_mod.__dict__)
        return dict(sim_mod.__dict__)
    finally:
        sys.modules.pop(mod_name, None)


# ---------------------------------------------------------------------------
# 1. Explicit allowlist & AST / runtime future-member denial proofs
# ---------------------------------------------------------------------------


def test_normalized_route_transforms_matches_exact_six_members():
    assert isinstance(NORMALIZED_ROUTE_TRANSFORMS, frozenset)
    assert len(NORMALIZED_ROUTE_TRANSFORMS) == 6
    assert NORMALIZED_ROUTE_TRANSFORMS == EXPECTED_NORMALIZED_TRANSFORMS
    assert {t.name for t in NORMALIZED_ROUTE_TRANSFORMS} == EXPECTED_NORMALIZED_MEMBER_NAMES

    assert isinstance(BYTE_EXACT_TRANSFORMS, frozenset)
    assert BYTE_EXACT_TRANSFORMS == frozenset()
    assert len(BYTE_EXACT_TRANSFORMS) == 0


def test_normalized_route_transforms_is_explicit_literal_not_enum_wide_ast():
    """AST proof: NORMALIZED_ROUTE_TRANSFORMS MUST enumerate members explicitly, never frozenset(Transform)."""
    _path, _source, tree = _route_plan_source()

    assign_rhs: ast.expr | None = None
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "NORMALIZED_ROUTE_TRANSFORMS"
        ):
            assign_rhs = node.value
            break
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "NORMALIZED_ROUTE_TRANSFORMS":
                    assign_rhs = node.value
                    break

    assert assign_rhs is not None, "NORMALIZED_ROUTE_TRANSFORMS assignment not found"
    assert isinstance(assign_rhs, ast.Call), (
        f"Expected frozenset({{...}}) call for NORMALIZED_ROUTE_TRANSFORMS, got {ast.dump(assign_rhs)}"
    )
    assert isinstance(assign_rhs.func, ast.Name) and assign_rhs.func.id == "frozenset"
    assert len(assign_rhs.args) == 1 and not assign_rhs.keywords

    arg = assign_rhs.args[0]
    assert not (isinstance(arg, ast.Name) and arg.id == "Transform"), (
        "NORMALIZED_ROUTE_TRANSFORMS must not be derived via enum-wide frozenset(Transform)"
    )
    assert isinstance(arg, ast.Set), (
        f"NORMALIZED_ROUTE_TRANSFORMS must use an explicit set literal frozenset({{...}}), "
        f"not {type(arg).__name__} ({ast.dump(arg)})"
    )

    literal_names: list[str] = []
    for elt in arg.elts:
        assert (
            isinstance(elt, ast.Attribute)
            and isinstance(elt.value, ast.Name)
            and elt.value.id == "Transform"
        ), f"Each member must be an explicit Transform.<MEMBER> reference, got {ast.dump(elt)}"
        literal_names.append(elt.attr)

    assert len(literal_names) == len(set(literal_names)), "Duplicate member in allowlist literal"
    assert frozenset(literal_names) == EXPECTED_NORMALIZED_MEMBER_NAMES


def test_future_transform_members_denied_by_default_on_normalized_routes():
    """Runtime proof: adding MODEL_FIELD_SWAP or FUTURE_TRANSFORM to Transform does NOT auto-grant them."""
    sim = _exec_route_plan_with_extra_transforms(
        {
            "MODEL_FIELD_SWAP": "model_field_swap",
            "FUTURE_TRANSFORM": "future_transform",
        }
    )
    SimTransform = sim["Transform"]
    sim_normalized = sim["NORMALIZED_ROUTE_TRANSFORMS"]
    sim_byte_exact = sim["BYTE_EXACT_TRANSFORMS"]
    SimRoutePlan = sim["RoutePlan"]

    assert len(list(SimTransform)) == 8
    assert len(sim_normalized) == 6
    assert {t.name for t in sim_normalized} == EXPECTED_NORMALIZED_MEMBER_NAMES
    assert SimTransform.MODEL_FIELD_SWAP not in sim_normalized
    assert SimTransform.FUTURE_TRANSFORM not in sim_normalized
    assert sim_byte_exact == frozenset()

    normalized_plan = SimRoutePlan(
        provider="openai",
        destination="https://api.openai.com/v1/chat/completions",
        credential_class="api",
        billing_mode="api_metered",
        client_profile="default",
        allowed_transforms=sim_normalized,
        policy_reason="normalized_route:default",
    )
    assert normalized_plan.body_policy == "normalized"
    assert normalized_plan.is_byte_exact is False
    # Hypothetical future members are DENIED by default without an explicit grant.
    assert normalized_plan.permits(SimTransform.MODEL_FIELD_SWAP) is False
    assert normalized_plan.permits(SimTransform.FUTURE_TRANSFORM) is False
    assert "model_field_swap" not in normalized_plan.to_dict()["allowed_transforms"]
    assert "future_transform" not in normalized_plan.to_dict()["allowed_transforms"]
    # All six explicitly granted transforms remain allowed.
    for member_name in EXPECTED_NORMALIZED_MEMBER_NAMES:
        assert normalized_plan.permits(getattr(SimTransform, member_name)) is True

    # Byte-exact plan denies all 8 members (6 existing + 2 future).
    byte_exact_plan = SimRoutePlan(
        provider="anthropic",
        destination="https://api.anthropic.com/v1/messages",
        credential_class="subscription",
        billing_mode="subscription",
        client_profile="claude-code",
        allowed_transforms=sim_byte_exact,
        policy_reason="route_policy:claude-code",
    )
    assert byte_exact_plan.is_byte_exact is True
    for member in SimTransform:
        assert byte_exact_plan.permits(member) is False

    # Only an explicit opt-in grant authorizes MODEL_FIELD_SWAP, while FUTURE_TRANSFORM stays denied.
    explicit_gateway_plan = SimRoutePlan(
        provider="openai",
        destination="https://api.openai.com/v1/chat/completions",
        credential_class="api",
        billing_mode="api_metered",
        client_profile="gateway",
        allowed_transforms=sim_normalized | {SimTransform.MODEL_FIELD_SWAP},
        policy_reason="explicit_gateway_grant",
    )
    assert explicit_gateway_plan.permits(SimTransform.MODEL_FIELD_SWAP) is True
    assert explicit_gateway_plan.permits(SimTransform.FUTURE_TRANSFORM) is False


# ---------------------------------------------------------------------------
# 2. Policy independence from dispatch
# ---------------------------------------------------------------------------


def test_route_plan_module_is_independent_of_proxy_dispatch():
    """route_plan.py must not import proxy dispatch, server, pipeline, or stage modules."""
    _path, _source, tree = _route_plan_source()
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    forbidden_prefixes = ("tokenpak.proxy", "tokenpak.services")
    disallowed = [
        mod
        for mod in sorted(imported_modules)
        if any(mod == p or mod.startswith(f"{p}.") for p in forbidden_prefixes)
    ]
    assert disallowed == [], f"route_plan.py must stay independent of dispatch: {disallowed}"


# ---------------------------------------------------------------------------
# 3. Byte-exact routes: zero grants, exact bytes, explicit control handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "kwargs"),
    [
        (
            "claude_code_route",
            {
                "route": ROUTE_CLAUDE_CODE,
                "provider": "anthropic",
                "target_url": "https://api.anthropic.com/v1/messages",
                "headers": {"x-api-key": _ANTHROPIC_KEY},
            },
        ),
        (
            "anthropic_oauth_subscription",
            {
                "route": ROUTE_DEFAULT,
                "provider": "anthropic",
                "target_url": "https://api.anthropic.com/v1/messages",
                "headers": {"Authorization": _OAUTH_BEARER},
            },
        ),
        (
            "transparent_mode",
            {
                "route": ROUTE_DEFAULT,
                "provider": "openai",
                "target_url": "https://api.openai.com/v1/chat/completions",
                "headers": {"Authorization": _OPENAI_BEARER},
                "compilation_mode": "transparent",
            },
        ),
        (
            "unintercepted_passthrough",
            {
                "route": ROUTE_DEFAULT,
                "provider": "openai",
                "target_url": "https://api.openai.com/v1/chat/completions",
                "headers": {"Authorization": _OPENAI_BEARER},
                "should_intercept_host": False,
            },
        ),
    ],
)
def test_all_byte_exact_triggers_grant_zero_transforms(case_name: str, kwargs: dict[str, Any]):
    plan = build_route_plan(**kwargs)
    assert plan.is_byte_exact is True, case_name
    assert plan.body_policy == "byte_exact", case_name
    assert plan.allowed_transforms == frozenset(), case_name
    for transform in Transform:
        assert plan.permits(transform) is False, f"{case_name} must deny {transform}"


def test_byte_exact_handler_preserves_outbound_bytes_bit_for_bit(monkeypatch: pytest.MonkeyPatch):
    upstream_srv, upstream_port, captured = _start_mock_upstream(_anthropic_ok)
    hook_calls = 0
    vault_calls = 0

    def _mutating_hook(body: bytes, model: str, trace: Any):
        nonlocal hook_calls
        hook_calls += 1
        return body + b" ", 10, 10, 0

    def _fake_vault_inject(body_bytes: bytes, adapter: Any = None, *, request: Any = None):
        nonlocal vault_calls
        vault_calls += 1
        return body_bytes, 10, ["vault://doc.md"], "vault-text"

    monkeypatch.setattr(proxy_config, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", _fake_vault_inject)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")

    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        request_hook=_mutating_hook,
        spend_guard_enabled=False,
    )
    try:
        # Deliberately non-canonical formatting + unsorted keys + unsorted tools.
        raw_bytes = (
            b"{\n"
            b'  "model" : "claude-sonnet-4-6",\n'
            b'  "max_tokens" : 64,\n'
            b'  "system" : "Keep exact bytes untouched.",\n'
            b'  "tools" : [ {"name":"z_tool","description":"z"}, {"name":"a_tool","description":"a"} ],\n'
            b'  "messages" : [ {"role":"user", "content":"hello exact world"} ]\n'
            b"}\n"
        )

        # Case 1: Claude Code route header
        r1 = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": _ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
                "X-Claude-Code-Session-Id": "sess-be-cc",
                "Content-Type": "application/json",
            },
            content=raw_bytes,
            timeout=5.0,
        )
        assert r1.status_code == 200
        assert captured[0]["body"] == raw_bytes
        rec1 = _wait_for_session_receipt(proxy_srv, "sess-be-cc")
        assert rec1.route_plan.is_byte_exact is True
        assert rec1.route_plan.allowed_transforms == frozenset()
        assert rec1.applied_transforms == ()
        assert rec1.directive_stripped is False

        # Case 2: Anthropic OAuth subscription token without Claude Code header
        r2 = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "Authorization": _OAUTH_BEARER,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-be-oauth",
                "Content-Type": "application/json",
            },
            content=raw_bytes,
            timeout=5.0,
        )
        assert r2.status_code == 200
        assert captured[1]["body"] == raw_bytes
        rec2 = _wait_for_session_receipt(proxy_srv, "sess-be-oauth")
        assert rec2.route_plan.is_byte_exact is True
        assert rec2.route_plan.allowed_transforms == frozenset()
        assert rec2.applied_transforms == ()
        assert rec2.directive_stripped is False

        assert hook_calls == 0
        assert vault_calls == 0
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_byte_exact_handler_strips_explicit_tpk_and_tip_control_directives(
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(_anthropic_ok)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        spend_guard_enabled=True,
    )
    try:
        for idx, (prefix, sess_id) in enumerate(
            [("[TPK: allow=once] ", "sess-be-tpk"), ("[TIP: allow=once] ", "sess-be-tip")]
        ):
            payload = {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"{prefix}keep exact body"}],
            }
            resp = httpx.post(
                f"{base_url}/v1/messages",
                headers={
                    "x-api-key": _ANTHROPIC_KEY,
                    "anthropic-version": "2023-06-01",
                    "X-Claude-Code-Session-Id": sess_id,
                },
                json=payload,
                timeout=5.0,
            )
            assert resp.status_code == 200
            sent = captured[idx]["body"]
            assert b"[TPK:" not in sent
            assert b"[TIP:" not in sent
            parsed = json.loads(sent.decode("utf-8"))
            assert parsed["messages"][0]["content"] == "keep exact body"

            rec = _wait_for_session_receipt(proxy_srv, sess_id)
            assert rec.route_plan.is_byte_exact is True
            assert rec.route_plan.allowed_transforms == frozenset()
            assert rec.directive_stripped is True
            # Byte-exact route grants zero proxy transforms.
            assert rec.applied_transforms == ()

        # Both [TPK:] and legacy [TIP:] strip to the exact same outbound bytes.
        assert captured[0]["body"] == captured[1]["body"]
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


# ---------------------------------------------------------------------------
# 4. Exercise all 6 normalized transforms + receipt invariants through handler
# ---------------------------------------------------------------------------


def test_handler_exercises_all_six_normalized_transforms_and_receipt_fields(
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(_anthropic_ok)

    def _fake_vault_inject(body_bytes: bytes, adapter: Any = None, *, request: Any = None):
        data = json.loads(body_bytes.decode("utf-8"))
        data["messages"][0]["content"] = "[VAULT_CTX] " + data["messages"][0]["content"]
        return (
            json.dumps(data).encode("utf-8"),
            12,
            ["vault://runbook.md"],
            "[VAULT_CTX]",
        )

    def _capsule_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] = data["messages"][0]["content"] + " [CAPSULE_OK]"
        mutated = json.dumps(data).encode("utf-8")
        return mutated, 150, 200, 0

    monkeypatch.setattr(proxy_config, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", _fake_vault_inject)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")

    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        request_hook=_capsule_hook,
        spend_guard_enabled=True,
    )
    try:
        api_key = "sk-" + "ant-api03-synthetic-key-value-7777"
        req_payload = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "system": "You are a concise engineering assistant.",
            "tools": [
                {"name": "z_tool", "description": "last alphabetically"},
                {"name": "a_tool", "description": "first alphabetically"},
            ],
            "messages": [
                {
                    "role": "user",
                    "content": f"[TPK: allow=once] inspect key={_SYNTHETIC_AWS_KEY}",
                }
            ],
        }
        resp = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-all-six",
            },
            json=req_payload,
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert len(captured) == 1

        sent_raw = captured[0]["body"]
        sent_json = json.loads(sent_raw.decode("utf-8"))
        msg_content = sent_json["messages"][0]["content"]
        if isinstance(msg_content, list):
            msg_text = "".join(
                str(block.get("text", "")) for block in msg_content if isinstance(block, dict)
            )
        else:
            msg_text = str(msg_content)

        # 1. TPK_DIRECTIVE_STRIP
        assert b"[TPK:" not in sent_raw
        # 2. DLP_REDACT
        assert _SYNTHETIC_AWS_KEY.encode("utf-8") not in sent_raw
        # 3. VAULT_INJECT
        assert "[VAULT_CTX]" in msg_text
        # 4. TOOL_SCHEMA_NORMALIZE
        assert [t["name"] for t in sent_json["tools"]] == ["a_tool", "z_tool"]
        # 5. CAPSULE
        assert "[CAPSULE_OK]" in msg_text
        # 6. CACHE_MARKERS
        assert isinstance(sent_json["system"], list)
        assert sent_json["system"][0].get("cache_control", {}).get("type") == "ephemeral"

        rec = _wait_for_session_receipt(proxy_srv, "sess-all-six")
        assert set(rec.applied_transforms) == EXPECTED_NORMALIZED_TRANSFORMS
        assert rec.route_plan.body_policy == "normalized"
        assert rec.route_plan.allowed_transforms == NORMALIZED_ROUTE_TRANSFORMS
        assert rec.directive_stripped is True
        assert rec.outcome == "forwarded"
        assert rec.connection_class == "api"
        assert rec.cache_window == "5m"
        assert rec.ttl_seconds == 300
        assert rec.cache_creation_ephemeral_5m_input_tokens == 420

        # Verify RouteExecutionReceipt preserves all existing fields & hides credentials.
        field_names = tuple(f.name for f in dataclasses.fields(RouteExecutionReceipt))
        assert field_names == EXPECTED_RECEIPT_FIELDS
        rec_dict = rec.to_dict()
        assert tuple(rec_dict.keys()) == EXPECTED_RECEIPT_FIELDS
        serialized = json.dumps(rec_dict)
        assert api_key not in serialized
        assert _SYNTHETIC_AWS_KEY not in serialized

        # Also verify legacy [TIP: allow=once] directive on normalized route.
        resp_tip = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-all-six-tip",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "[TIP: allow=once] legacy alias"}],
            },
            timeout=5.0,
        )
        assert resp_tip.status_code == 200
        assert b"[TIP:" not in captured[1]["body"]
        rec_tip = _wait_for_session_receipt(proxy_srv, "sess-all-six-tip")
        assert rec_tip.directive_stripped is True
        assert Transform.TPK_DIRECTIVE_STRIP in rec_tip.applied_transforms
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


def test_handler_respects_restricted_normalized_transform_grants(monkeypatch: pytest.MonkeyPatch):
    """A normalized RoutePlan granting only CAPSULE must skip VAULT_INJECT, TOOL_SCHEMA_NORMALIZE, and CACHE_MARKERS."""
    upstream_srv, upstream_port, captured = _start_mock_upstream(_anthropic_ok)
    vault_calls = 0

    def _fake_vault_inject(body_bytes: bytes, adapter: Any = None, *, request: Any = None):
        nonlocal vault_calls
        vault_calls += 1
        return body_bytes, 10, ["vault://doc.md"], "vault-text"

    def _capsule_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += " [ONLY_CAPSULE]"
        return json.dumps(data).encode("utf-8"), 80, 100, 0

    orig_build_route_plan = proxy_server_mod.build_route_plan

    def _capsule_only_plan(**kwargs: Any) -> RoutePlan:
        base = orig_build_route_plan(**kwargs)
        return dataclasses.replace(
            base,
            allowed_transforms=frozenset({Transform.CAPSULE}),
            policy_reason="restricted_capsule_only",
        )

    monkeypatch.setattr(proxy_server_mod, "build_route_plan", _capsule_only_plan)
    monkeypatch.setattr(proxy_config, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", _fake_vault_inject)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")

    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        request_hook=_capsule_hook,
        spend_guard_enabled=False,
    )
    try:
        resp = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": _ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-capsule-only",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "system": "Plain system prompt",
                "tools": [
                    {"name": "z_tool", "description": "z"},
                    {"name": "a_tool", "description": "a"},
                ],
                "messages": [{"role": "user", "content": "hello"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert len(captured) == 1
        assert vault_calls == 0

        sent = json.loads(captured[0]["body"].decode("utf-8"))
        assert "[ONLY_CAPSULE]" in sent["messages"][0]["content"]
        # Tools were NOT reordered because TOOL_SCHEMA_NORMALIZE was not granted.
        assert [t["name"] for t in sent["tools"]] == ["z_tool", "a_tool"]
        # Cache markers were NOT injected because CACHE_MARKERS was not granted.
        assert sent["system"] == "Plain system prompt"

        rec = _wait_for_session_receipt(proxy_srv, "sess-capsule-only")
        assert rec.applied_transforms == (Transform.CAPSULE,)
        assert (Transform.VAULT_INJECT, "disallowed_by_route_plan") in rec.skipped_transforms
        assert (
            Transform.TOOL_SCHEMA_NORMALIZE,
            "disallowed_by_route_plan",
        ) in rec.skipped_transforms
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


# ---------------------------------------------------------------------------
# 5. Final privacy scans run independently of DLP_REDACT grant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dlp_mode,expected_error_type", [("block", "dlp_block"), ("redact", "dlp_block_byte_exact")]
)
def test_privacy_scan_blocks_on_byte_exact_route_without_dlp_redact_grant(
    monkeypatch: pytest.MonkeyPatch,
    dlp_mode: str,
    expected_error_type: str,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(_anthropic_ok)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp_mode)

    proxy_srv, base_url = _start_proxy(monkeypatch, upstream_port, spend_guard_enabled=False)
    try:
        resp = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "x-api-key": _ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
                "X-Claude-Code-Session-Id": f"sess-be-dlp-{dlp_mode}",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": f"secret={_SYNTHETIC_AWS_KEY}"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["type"] == expected_error_type
        assert captured == []
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


@pytest.mark.parametrize(
    "dlp_mode,expected_error_type", [("block", "dlp_block"), ("redact", "dlp_block_byte_exact")]
)
def test_final_privacy_scan_blocks_post_transform_secret_without_dlp_redact_grant(
    monkeypatch: pytest.MonkeyPatch,
    dlp_mode: str,
    expected_error_type: str,
):
    """Final outbound DLP scans and fails closed even on a normalized RoutePlan lacking DLP_REDACT."""
    upstream_srv, upstream_port, captured = _start_mock_upstream(_openai_ok)

    def _secret_injecting_hook(body: bytes, model: str, trace: Any):
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += f" leaked={_SYNTHETIC_AWS_KEY}"
        return json.dumps(data).encode("utf-8"), 50, 50, 0

    orig_build_route_plan = proxy_server_mod.build_route_plan

    def _no_dlp_redact_plan(**kwargs: Any) -> RoutePlan:
        base = orig_build_route_plan(**kwargs)
        return dataclasses.replace(
            base,
            allowed_transforms=frozenset({Transform.CAPSULE}),
            policy_reason="normalized_without_dlp_redact",
        )

    monkeypatch.setattr(proxy_server_mod, "build_route_plan", _no_dlp_redact_plan)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp_mode)

    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        request_hook=_secret_injecting_hook,
        spend_guard_enabled=False,
    )
    try:
        resp = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": _OPENAI_BEARER,
                "X-TokenPak-Session": f"sess-final-dlp-{dlp_mode}",
            },
            json={
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "clean inbound prompt"}],
            },
            timeout=5.0,
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["type"] == expected_error_type
        assert captured == []
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()


# ---------------------------------------------------------------------------
# 6. Approved replay does not reapply mutations and still runs final DLP
# ---------------------------------------------------------------------------


def test_approved_replay_does_not_reapply_mutations_and_runs_final_dlp(
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_srv, upstream_port, captured = _start_mock_upstream(_openai_ok)
    hook_calls = 0

    def _once_only_capsule_hook(body: bytes, model: str, trace: Any):
        nonlocal hook_calls
        hook_calls += 1
        data = json.loads(body.decode("utf-8"))
        data["messages"][0]["content"] += f" [MUTATION_{hook_calls}]"
        mutated = json.dumps(data).encode("utf-8")
        return mutated, 5000, 5000, 0

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.005")

    proxy_srv, base_url = _start_proxy(
        monkeypatch,
        upstream_port,
        request_hook=_once_only_capsule_hook,
        spend_guard_enabled=True,
    )
    try:
        # Turn 1: triggers hold after transform runs once.
        session_id = "sess-replay-once"
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": _OPENAI_BEARER,
                "X-TokenPak-Session": session_id,
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 512,
                "tools": [
                    {"name": "z_tool", "description": "z"},
                    {"name": "a_tool", "description": "a"},
                ],
                "messages": [{"role": "user", "content": "word " * 2500}],
            },
            timeout=5.0,
        )
        assert r1.status_code == 402
        assert r1.json()["error"].get("pending_id")
        assert hook_calls == 1
        assert len(captured) == 0

        # Turn 2: approve with "yes" -> replays exact held post-transform bytes without re-running hook.
        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": _OPENAI_BEARER,
                "X-TokenPak-Session": session_id,
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r2.status_code == 200
        assert hook_calls == 1, "Approved replay must NOT reapply mutating request_hook"
        assert len(captured) == 1

        sent = json.loads(captured[0]["body"].decode("utf-8"))
        assert sent["messages"][0]["content"].count("[MUTATION_1]") == 1
        assert "[MUTATION_2]" not in sent["messages"][0]["content"]
        assert [t["name"] for t in sent["tools"]] == ["a_tool", "z_tool"]

        rec = _wait_for_session_receipt(proxy_srv, session_id)
        assert rec.applied_transforms == ()
        assert (Transform.VAULT_INJECT, "guard_replay") in rec.skipped_transforms

        # Turn 3: hold a secret under warn, then switch to block before replay -> final DLP blocks replay.
        dlp_session = "sess-replay-dlp-block"
        r3 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": _OPENAI_BEARER,
                "X-TokenPak-Session": dlp_session,
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 512,
                "messages": [
                    {
                        "role": "user",
                        "content": ("word " * 2500) + f" key={_SYNTHETIC_AWS_KEY}",
                    }
                ],
            },
            timeout=5.0,
        )
        assert r3.status_code == 402
        assert len(captured) == 1

        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        r4 = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": _OPENAI_BEARER,
                "X-TokenPak-Session": dlp_session,
            },
            json={
                "model": "gpt-4o",
                "max_tokens": 512,
                "messages": [{"role": "user", "content": "yes"}],
            },
            timeout=5.0,
        )
        assert r4.status_code == 403
        assert r4.json()["error"]["type"] == "dlp_block"
        assert len(captured) == 1
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()
