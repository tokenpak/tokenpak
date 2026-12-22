# SPDX-License-Identifier: Apache-2.0
"""Regression tests for preserving injected observer StageRegistry instances.

Covers:
- Identity preservation for empty and populated injected ``StageRegistry``
  instances, and fresh isolated defaults when ``registry=None``.
- Identity preservation for falsy injected ``OptimizationPipeline`` instances
  passed to ``run_observe_only(..., pipeline=...)``.
- Late registration onto each injected empty registry observed by subsequent
  ``pipeline.run_observe_only(ctx)`` and ``run_observe_only(..., pipeline=...)``
  calls.
- Replacement by stage name, deterministic execution order, and removal /
  clear semantics on the injected registry.
- Isolation of mutable registry state across independent pipelines and the
  module-level default pipeline.
- Fail-safe stage exception handling, strict separation of eligibility from
  application (``apply()`` never called), zero request-body mutation, and no
  raw payload leakage in debug logs.
- Live ``ProxyServer`` observe-only comparison (normalized and byte-exact
  routes against an isolated fake upstream), including unchanged route plans.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

import tokenpak.services.optimization as opt_pkg
import tokenpak.services.optimization.pipeline as opt_pipeline
from tokenpak.core.route_plan import RouteExecutionReceipt
from tokenpak.proxy.server import ProxyServer
from tokenpak.services.optimization import (
    OptimizationContext,
    OptimizationPipeline,
    OptimizationTrace,
    StageRegistry,
    run_observe_only,
)
from tokenpak.services.optimization.pipeline import _get_default_pipeline
from tokenpak.services.optimization.stage import EligibilityResult, NoOpStage


@dataclass
class _SpyStage:
    """Observer stage recording eligibility/apply calls without mutating bytes."""

    name: str
    required_capabilities: frozenset[str] = field(default_factory=frozenset)
    verdict: bool = True
    skip_reason: str = ""
    detail: str = ""
    execution_log: list[str] | None = None
    eligible_calls: list[str] = field(default_factory=list)
    apply_calls: list[str] = field(default_factory=list)

    def eligible(self, ctx: OptimizationContext) -> EligibilityResult:
        self.eligible_calls.append(ctx.request_id)
        if self.execution_log is not None:
            self.execution_log.append(f"{self.name}:{self.detail}")
        return EligibilityResult(
            eligible=self.verdict,
            skip_reason=self.skip_reason,
            detail=self.detail,
        )

    def apply(self, ctx: OptimizationContext) -> OptimizationContext:
        self.apply_calls.append(ctx.request_id)
        ctx.raw_body = b'{"mutated_by_apply": true}'
        return ctx


class _ExplodingStage:
    """Observer stage that raises inside eligible() and records any apply()."""

    required_capabilities: frozenset[str] = frozenset()

    def __init__(self, name: str = "exploder", message: str = "observer boom") -> None:
        self.name = name
        self.message = message
        self.eligible_calls: list[str] = []
        self.apply_calls: list[str] = []

    def eligible(self, ctx: OptimizationContext) -> EligibilityResult:
        self.eligible_calls.append(ctx.request_id)
        raise ValueError(self.message)

    def apply(self, ctx: OptimizationContext) -> OptimizationContext:
        self.apply_calls.append(ctx.request_id)
        ctx.raw_body = b'{"mutated_by_exploder": true}'
        return ctx


class _FalsyPipeline(OptimizationPipeline):
    """OptimizationPipeline subclass whose truthiness mirrors registry length."""

    def __len__(self) -> int:
        return len(self.registry)


def _make_ctx(body: bytes, *, request_id: str = "req-1") -> OptimizationContext:
    trace = OptimizationTrace(request_id=request_id, mode="observe")
    return OptimizationContext(request_id=request_id, raw_body=body, trace=trace)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. Registry and pipeline identity preservation
# ---------------------------------------------------------------------------


def test_empty_injected_registry_identity_is_preserved():
    empty_reg = StageRegistry()
    assert len(empty_reg) == 0
    assert bool(empty_reg) is False

    pipeline = OptimizationPipeline(registry=empty_reg)

    assert pipeline.registry is empty_reg


def test_populated_injected_registry_identity_is_preserved():
    reg = StageRegistry()
    reg.register(NoOpStage(name="seed"))
    assert len(reg) == 1
    assert bool(reg) is True

    pipeline = OptimizationPipeline(registry=reg)

    assert pipeline.registry is reg
    assert "seed" in pipeline.registry


def test_none_registry_creates_fresh_isolated_default_registries():
    p_default = OptimizationPipeline()
    p_explicit_none = OptimizationPipeline(registry=None)

    assert isinstance(p_default.registry, StageRegistry)
    assert isinstance(p_explicit_none.registry, StageRegistry)
    assert len(p_default.registry) == 0
    assert len(p_explicit_none.registry) == 0
    assert p_default.registry is not p_explicit_none.registry

    p_default.register(NoOpStage(name="only-in-first"))
    assert "only-in-first" in p_default.registry
    assert "only-in-first" not in p_explicit_none.registry


def test_run_observe_only_preserves_falsy_injected_pipeline(env_observe):
    default_stage = _SpyStage(name="default-stage", verdict=True)
    _get_default_pipeline().register(default_stage)

    falsy_pipeline = _FalsyPipeline()
    assert bool(falsy_pipeline) is False

    body_in = b'{"model":"gpt-4o-mini","input":"hello"}'
    body_out, trace = run_observe_only(
        request_id="req-falsy-pipeline",
        body=body_in,
        method="POST",
        path="/v1/responses",
        pipeline=falsy_pipeline,
        env=env_observe,
    )

    assert body_out is body_in
    assert trace.mode == "observe"
    assert trace.stages == []
    assert default_stage.eligible_calls == []


# ---------------------------------------------------------------------------
# 2. Late registration against each injected registry
# ---------------------------------------------------------------------------


def test_late_registration_on_injected_empty_registry_observed_by_pipeline():
    empty_reg = StageRegistry()
    pipeline = OptimizationPipeline(registry=empty_reg)

    body = b'{"model":"gpt-4o-mini","input":"turn 1"}'
    trace_before = pipeline.run_observe_only(_make_ctx(body, request_id="r-before"))
    assert trace_before.stages == []
    assert trace_before.body_unchanged is True

    late_stage = _SpyStage(name="late-observer", verdict=True, detail="registered-after-init")
    empty_reg.register(late_stage)

    trace_after = pipeline.run_observe_only(_make_ctx(body, request_id="r-after"))
    assert [s.name for s in trace_after.stages] == ["late-observer"]
    assert trace_after.stages[0].eligible is True
    assert trace_after.stages[0].applied is False
    assert trace_after.stages[0].detail == "registered-after-init"
    assert trace_after.body_unchanged is True
    assert late_stage.eligible_calls == ["r-after"]
    assert late_stage.apply_calls == []


def test_late_registration_isolated_across_multiple_injected_empty_registries(env_observe):
    reg_a = StageRegistry()
    reg_b = StageRegistry()
    pipeline_a = OptimizationPipeline(registry=reg_a)
    pipeline_b = OptimizationPipeline(registry=reg_b)

    assert pipeline_a.registry is reg_a
    assert pipeline_b.registry is reg_b
    assert reg_a is not reg_b

    stage_a = _SpyStage(name="observer-a", verdict=True, detail="for-a")
    stage_b = _SpyStage(name="observer-b", verdict=False, skip_reason="policy-off", detail="for-b")
    reg_a.register(stage_a)
    reg_b.register(stage_b)

    body = b'{"model":"gpt-4o-mini","input":"isolated"}'
    out_a, trace_a = run_observe_only(
        request_id="req-a",
        body=body,
        method="POST",
        path="/v1/responses",
        pipeline=pipeline_a,
        env=env_observe,
    )
    out_b, trace_b = run_observe_only(
        request_id="req-b",
        body=body,
        method="POST",
        path="/v1/responses",
        pipeline=pipeline_b,
        env=env_observe,
    )

    assert out_a is body
    assert out_b is body
    assert [s.name for s in trace_a.stages] == ["observer-a"]
    assert [s.name for s in trace_b.stages] == ["observer-b"]
    assert trace_a.stages[0].eligible is True
    assert trace_a.stages[0].applied is False
    assert trace_b.stages[0].eligible is False
    assert trace_b.stages[0].skip_reason == "policy-off"
    assert trace_b.stages[0].applied is False
    assert stage_a.eligible_calls == ["req-a"]
    assert stage_b.eligible_calls == ["req-b"]
    assert stage_a.apply_calls == []
    assert stage_b.apply_calls == []


# ---------------------------------------------------------------------------
# 3. Replacement by name, deterministic order, and removal
# ---------------------------------------------------------------------------


def test_replacement_by_name_preserves_deterministic_execution_order():
    empty_reg = StageRegistry()
    pipeline = OptimizationPipeline(registry=empty_reg)
    order_log: list[str] = []

    alpha_v1 = _SpyStage(name="alpha", detail="v1", execution_log=order_log)
    beta = _SpyStage(name="beta", detail="v1", execution_log=order_log)
    gamma = _SpyStage(name="gamma", detail="v1", execution_log=order_log)
    empty_reg.register(alpha_v1)
    empty_reg.register(beta)
    empty_reg.register(gamma)

    body = b'{"model":"gpt-4o-mini","input":"ordered"}'
    trace_1 = pipeline.run_observe_only(_make_ctx(body, request_id="run-1"))
    assert [s.name for s in trace_1.stages] == ["alpha", "beta", "gamma"]
    assert order_log == ["alpha:v1", "beta:v1", "gamma:v1"]

    order_log.clear()
    alpha_v2 = _SpyStage(
        name="alpha",
        verdict=False,
        skip_reason="replaced",
        detail="v2",
        execution_log=order_log,
    )
    empty_reg.register(alpha_v2)

    trace_2 = pipeline.run_observe_only(_make_ctx(body, request_id="run-2"))
    assert [s.name for s in trace_2.stages] == ["alpha", "beta", "gamma"]
    assert order_log == ["alpha:v2", "beta:v1", "gamma:v1"]
    assert trace_2.stages[0].eligible is False
    assert trace_2.stages[0].skip_reason == "replaced"
    assert trace_2.stages[0].detail == "v2"
    assert alpha_v1.eligible_calls == ["run-1"]
    assert alpha_v2.eligible_calls == ["run-2"]


def test_stage_removal_and_clear_on_injected_registry_take_effect():
    empty_reg = StageRegistry()
    pipeline = OptimizationPipeline(registry=empty_reg)

    first = _SpyStage(name="first")
    second = _SpyStage(name="second")
    third = _SpyStage(name="third")
    empty_reg.register(first)
    empty_reg.register(second)
    empty_reg.register(third)

    body = b'{"model":"gpt-4o-mini","input":"removal"}'
    trace_full = pipeline.run_observe_only(_make_ctx(body, request_id="r-full"))
    assert [s.name for s in trace_full.stages] == ["first", "second", "third"]

    empty_reg.unregister("second")
    trace_removed = pipeline.run_observe_only(_make_ctx(body, request_id="r-removed"))
    assert [s.name for s in trace_removed.stages] == ["first", "third"]
    assert second.eligible_calls == ["r-full"]

    # Unregistering an absent stage is a safe no-op.
    empty_reg.unregister("nonexistent")
    trace_noop = pipeline.run_observe_only(_make_ctx(body, request_id="r-noop"))
    assert [s.name for s in trace_noop.stages] == ["first", "third"]

    empty_reg.clear()
    trace_cleared = pipeline.run_observe_only(_make_ctx(body, request_id="r-cleared"))
    assert trace_cleared.stages == []
    assert trace_cleared.body_unchanged is True


# ---------------------------------------------------------------------------
# 4. Independent pipelines do not share mutable registry state
# ---------------------------------------------------------------------------


def test_independent_pipelines_do_not_share_mutable_registry_state():
    reg_1 = StageRegistry()
    reg_2 = StageRegistry()
    p1 = OptimizationPipeline(registry=reg_1)
    p2 = OptimizationPipeline(registry=reg_2)
    p3 = OptimizationPipeline()
    default = _get_default_pipeline()

    reg_1.register(NoOpStage(name="s1"))
    p2.register(NoOpStage(name="s2"))
    p3.register(NoOpStage(name="s3"))
    default.register(NoOpStage(name="s-default"))

    assert p1.registry.names() == ["s1"]
    assert p2.registry.names() == ["s2"]
    assert p3.registry.names() == ["s3"]
    assert default.registry.names() == ["s-default"]

    reg_1.clear()
    assert p1.registry.names() == []
    assert p2.registry.names() == ["s2"]
    assert p3.registry.names() == ["s3"]
    assert default.registry.names() == ["s-default"]


# ---------------------------------------------------------------------------
# 5. Stage exception isolation, eligibility-only separation, and no mutation
# ---------------------------------------------------------------------------


def test_stage_exception_is_isolated_without_request_mutation_or_payload_leak(env_observe, caplog):
    empty_reg = StageRegistry()
    pipeline = OptimizationPipeline(registry=empty_reg)

    before = _SpyStage(name="before", verdict=True, detail="ok-before")
    exploder = _ExplodingStage(name="exploder", message="synthetic observer failure")
    after_mutator = _SpyStage(name="after-mutator", verdict=True, detail="would-apply")
    empty_reg.register(before)
    empty_reg.register(exploder)
    empty_reg.register(after_mutator)

    secret_marker = "TOP-SECRET-PROMPT-BODY-MARKER-98765"
    body_in = json.dumps({"model": "gpt-4o-mini", "input": f"never log {secret_marker}"}).encode(
        "utf-8"
    )
    digest_before = _sha256(body_in)

    with caplog.at_level(logging.DEBUG, logger="tokenpak.services.optimization.pipeline"):
        body_out, trace = run_observe_only(
            request_id="req-exc",
            body=body_in,
            method="POST",
            path="/v1/responses",
            pipeline=pipeline,
            env=env_observe,
        )

    assert body_out is body_in
    assert body_out == body_in
    assert _sha256(body_out) == digest_before
    assert trace.body_unchanged is True
    assert trace.body_bytes_in == len(body_in)
    assert trace.body_bytes_out == len(body_in)

    assert [s.name for s in trace.stages] == ["before", "exploder", "after-mutator"]
    assert trace.stages[0].eligible is True
    assert trace.stages[0].applied is False
    assert trace.stages[1].eligible is False
    assert trace.stages[1].skip_reason == "eligible-exception"
    assert trace.stages[1].applied is False
    assert "ValueError: synthetic observer failure" in trace.stages[1].detail
    assert trace.stages[2].eligible is True
    assert trace.stages[2].applied is False

    # Eligibility stays strictly separate from application.
    assert before.eligible_calls == ["req-exc"]
    assert exploder.eligible_calls == ["req-exc"]
    assert after_mutator.eligible_calls == ["req-exc"]
    assert before.apply_calls == []
    assert exploder.apply_calls == []
    assert after_mutator.apply_calls == []

    # Exception debug log must never contain raw request payload text.
    assert any("exploder.eligible raised ValueError" in r.getMessage() for r in caplog.records)
    assert all(secret_marker not in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 6. ProxyServer live observe-only path
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_receipt(proxy_srv: ProxyServer, *, timeout: float = 2.0) -> RouteExecutionReceipt:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = proxy_srv.last_execution_receipt
        if rec is not None:
            return rec
        time.sleep(0.02)
    pytest.fail("ProxyServer did not publish last_execution_receipt within timeout")


def _start_fake_upstream():
    captured: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            captured.append({"path": self.path, "headers": hdrs, "body": raw})
            if self.path.startswith("/v1/messages"):
                resp = json.dumps(
                    {
                        "id": "msg_obs_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [{"type": "text", "text": "ok-anthropic"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 12, "output_tokens": 3},
                    }
                ).encode("utf-8")
            else:
                resp = json.dumps(
                    {
                        "id": "chatcmpl_obs_1",
                        "object": "chat.completion",
                        "model": "gpt-4o-mini",
                        "choices": [{"message": {"role": "assistant", "content": "ok-openai"}}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 2},
                    }
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    port = _free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, captured


def _start_isolated_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream_port: int,
) -> tuple[ProxyServer, str]:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk_home"))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{upstream_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{upstream_port}")

    port = _free_port()
    srv = ProxyServer(
        host="127.0.0.1",
        port=port,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com"},
    )
    thread = threading.Thread(target=srv.start, kwargs={"blocking": True}, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=0.5)
            if resp.status_code == 200:
                return srv, base_url
        except Exception:
            time.sleep(0.05)
    srv.stop()
    pytest.fail("ProxyServer did not become healthy")


def test_proxy_server_observe_only_preserves_late_registered_observer_and_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Compare live ProxyServer handler results & traces across off vs observe+late-observer.

    Verifies both a normalized route (/v1/chat/completions) and a byte-exact
    route (/v1/messages with Anthropic OAuth bearer token):
    - Late registration on an injected empty StageRegistry is observed by the
      live ProxyServer observe-only call site.
    - Outbound upstream bytes, HTTP responses, and RouteExecutionReceipts are
      identical between pipeline-off and pipeline-observe runs.
    """
    upstream_srv, upstream_port, captured = _start_fake_upstream()
    proxy_srv, base_url = _start_isolated_proxy(tmp_path, monkeypatch, upstream_port)

    recorded_traces: list[OptimizationTrace] = []
    real_run_observe_only = opt_pipeline.run_observe_only

    def _spy_run_observe_only(*args: Any, **kwargs: Any):
        out_body, trace = real_run_observe_only(*args, **kwargs)
        recorded_traces.append(trace)
        return out_body, trace

    monkeypatch.setattr(opt_pkg, "run_observe_only", _spy_run_observe_only)

    injected_reg = StageRegistry()
    injected_pipeline = OptimizationPipeline(registry=injected_reg)
    monkeypatch.setattr(opt_pipeline, "_default_pipeline", injected_pipeline)

    late_observer = _SpyStage(name="late-proxy-observer", verdict=True, detail="live-handler")
    injected_reg.register(late_observer)

    openai_body = json.dumps(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "check observer parity"}],
        },
        sort_keys=False,
    ).encode("utf-8")
    oauth_token = "sk-ant-oat01-" + "synthetic-observer-check-0001"
    anthropic_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "byte exact parity"}],
        },
        sort_keys=False,
    ).encode("utf-8")

    try:
        # --- Baseline: TOKENPAK_OPTIMIZATION_PIPELINE unset (off) ---
        monkeypatch.delenv("TOKENPAK_OPTIMIZATION_PIPELINE", raising=False)

        proxy_srv.last_execution_receipt = None
        resp_norm_off = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-synthetic-key",
                "Content-Type": "application/json",
            },
            content=openai_body,
            timeout=5.0,
        )
        receipt_norm_off = _wait_for_receipt(proxy_srv)
        upstream_norm_off = captured[-1]["body"]
        trace_norm_off = recorded_traces[-1]

        proxy_srv.last_execution_receipt = None
        resp_exact_off = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "Authorization": f"Bearer {oauth_token}",
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            content=anthropic_body,
            timeout=5.0,
        )
        receipt_exact_off = _wait_for_receipt(proxy_srv)
        upstream_exact_off = captured[-1]["body"]
        trace_exact_off = recorded_traces[-1]

        assert trace_norm_off.mode == "off"
        assert trace_exact_off.mode == "off"
        assert trace_norm_off.stages == []
        assert trace_exact_off.stages == []
        assert late_observer.eligible_calls == []

        # --- Observe mode with late-registered observer on injected empty registry ---
        monkeypatch.setenv("TOKENPAK_OPTIMIZATION_PIPELINE", "observe")

        proxy_srv.last_execution_receipt = None
        resp_norm_on = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-proj-synthetic-key",
                "Content-Type": "application/json",
            },
            content=openai_body,
            timeout=5.0,
        )
        receipt_norm_on = _wait_for_receipt(proxy_srv)
        upstream_norm_on = captured[-1]["body"]
        trace_norm_on = recorded_traces[-1]

        proxy_srv.last_execution_receipt = None
        resp_exact_on = httpx.post(
            f"{base_url}/v1/messages",
            headers={
                "Authorization": f"Bearer {oauth_token}",
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            content=anthropic_body,
            timeout=5.0,
        )
        receipt_exact_on = _wait_for_receipt(proxy_srv)
        upstream_exact_on = captured[-1]["body"]
        trace_exact_on = recorded_traces[-1]

        # Handler responses & upstream bytes must be identical across off vs observe.
        assert resp_norm_off.status_code == resp_norm_on.status_code == 200
        assert resp_norm_off.content == resp_norm_on.content
        assert upstream_norm_off == upstream_norm_on

        assert resp_exact_off.status_code == resp_exact_on.status_code == 200
        assert resp_exact_off.content == resp_exact_on.content
        assert upstream_exact_off == upstream_exact_on == anthropic_body

        # RouteExecutionReceipts must retain identical route policy across off vs observe.
        assert receipt_norm_off.route_plan == receipt_norm_on.route_plan
        assert receipt_exact_off.route_plan == receipt_exact_on.route_plan
        assert receipt_norm_on.route_plan.body_policy == "normalized"
        assert receipt_exact_on.route_plan.body_policy == "byte_exact"
        assert receipt_norm_off.applied_transforms == receipt_norm_on.applied_transforms
        assert receipt_exact_off.applied_transforms == receipt_exact_on.applied_transforms
        assert receipt_norm_off.outcome == receipt_norm_on.outcome
        assert receipt_exact_off.outcome == receipt_exact_on.outcome

        # Late-registered observer MUST appear in both observe-mode traces, never applied.
        for trace in (trace_norm_on, trace_exact_on):
            assert trace.mode == "observe"
            assert trace.body_unchanged is True
            assert [s.name for s in trace.stages] == ["late-proxy-observer"]
            assert trace.stages[0].eligible is True
            assert trace.stages[0].applied is False

        assert len(late_observer.eligible_calls) == 2
        assert late_observer.apply_calls == []
    finally:
        proxy_srv.stop()
        upstream_srv.shutdown()
        upstream_srv.server_close()
