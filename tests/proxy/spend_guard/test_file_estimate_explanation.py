# SPDX-License-Identifier: Apache-2.0
"""Synthetic document estimates, holds and approvals through the production Guard."""

import base64
import json
import socket

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.estimator import estimate
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

MODEL = "claude-sonnet-4-5"
FILE = {"type": "file", "file_id": "synthetic-private-id"}
URL = {"type": "url", "url": "https://example.invalid/synthetic-private.pdf"}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    def unexpected_lookup(*args, **kwargs):
        pytest.fail("A reference must not trigger a lookup")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_lookup)
    monkeypatch.setattr(socket.socket, "connect", unexpected_lookup)
    usage_anchor.reset_for_testing()
    config = SpendGuardConfig()
    config.rolling_caps_enabled = False
    config.audit_db_path = str(tmp_path / "guard.db")
    yield config
    usage_anchor.reset_for_testing()


def request(source, *, text="Read", model=MODEL):
    content = [{"type": "text", "text": text}, {"type": "document", "source": source}]
    return {"messages": [{"role": "user", "content": content}], "model": model, "max_tokens": 50}


def run(value, cfg, *, session="s", headers=None):
    # Keep noncanonical whitespace to detect a re-encoded request on forward/replay.
    body = json.dumps(value, indent=2).encode()
    model = value["model"]
    expected = estimate(body, model, projection=usage_anchor.project_or_none(body, model, session))
    result = orchestrator.evaluate(body, model, session, headers or {}, config=cfg)
    assert result.decision.risk == expected
    if result.kind == "forward":
        assert result.body == body
    return result


@pytest.mark.parametrize("pages", [1, 20])
def test_inline_pages_use_the_existing_per_page_allowance(cfg, pages):
    raw = f"%PDF-1.5\n1 0 obj\n<< /Type /Pages /Count {pages} >>\nendobj\n%%EOF\n".encode()
    source = {
        "type": "base64",
        "media_type": "application/pdf",
        "data": base64.b64encode(raw).decode(),
    }
    out = run(request(source), cfg)
    assert out.kind == "forward"
    assert out.decision.risk.unreadable_input_tokens == 3068 * pages
    assert out.decision.risk.projected_input_tokens == 1 + 4568 * pages


def test_inline_text_needs_no_allowance(cfg):
    source = {"type": "base64", "media_type": "text/plain", "data": "aGVsbG8gd29ybGQ="}
    out = run(request(source), cfg)
    assert out.kind == "forward"
    assert out.decision.risk.unreadable_input_tokens == 0
    assert out.decision.risk.projected_input_tokens == 3


@pytest.mark.parametrize("source", [FILE, URL])
@pytest.mark.parametrize("model,window", [(MODEL, 200_000), ("claude-opus-5-5", 1_000_000)])
def test_unverified_reference_explains_window_allowance_and_replays_exact_bytes(
    cfg, source, model, window
):
    value = request(source, model=model)
    original = json.dumps(value, indent=2).encode()
    out = run(value, cfg)
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"]
    assert error["projected_input_tokens"] == window + 1
    again = orchestrator.evaluate(original, model, "s", {}, config=cfg)
    assert again.kind == "block" and again.pending_id == out.pending_id
    repeated = json.loads(again.response_body)["error"]
    assert repeated["reason"] == "anti_loop_cache"
    value["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    approved = orchestrator.evaluate(json.dumps(value).encode(), model, "s", {}, config=cfg)
    assert approved.kind == "replay"
    assert approved.body == original

    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 1,
        "allowance_tokens": window,
        "prior_provider_input_tokens": None,
    }
    message = error["message"]
    assert "1 token " in message
    assert f"{window:,} tokens are an allowance for files" in message
    assert "cannot verify" in message and "limit" in message
    assert "synthetic-private" not in out.response_body.decode()
    assert repeated["input_breakdown"] == error["input_breakdown"]
    assert repeated["projected_input_tokens"] == error["projected_input_tokens"]


def test_known_text_reaches_the_hard_ceiling_without_the_allowance(cfg):
    out = run(request(URL, text="a" * 800_000), cfg)
    assert (out.kind, out.http_status, out.body) == ("hard_block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is False
    assert error["projected_input_tokens"] == 400_000
    assert error["input_breakdown"]["estimated_input_without_allowance"] == 200_000
    assert "even without the allowance" in error["message"]
    assert "yes" not in error["message"]


def test_exact_previous_count_replaces_the_allowance_without_measuring_a_new_request(
    cfg, monkeypatch
):
    value = request(FILE)
    usage_anchor.record_completed(
        json.dumps(value).encode(),
        MODEL,
        "s",
        {"input_tokens": 9000},
        provider="anthropic",
        started_at=1.0,
    )
    cfg.session_block_cost_usd = 0.001
    monkeypatch.setattr(orchestrator, "_session_spend", lambda *args: 0)
    out = run(value, cfg)
    assert out.kind == "block" and out.pending_id is None
    error = json.loads(out.response_body)["error"]
    assert error["projected_input_tokens"] == 9000
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 9000,
        "allowance_tokens": 0,
        "prior_provider_input_tokens": 9000,
    }
    assert "earlier request" in error["message"]
    assert "allowance" not in error["message"]


def test_provider_count_only_describes_the_matching_prefix(cfg):
    value = request(FILE)
    usage_anchor.record_completed(
        json.dumps(value, indent=2).encode(),
        MODEL,
        "s",
        {"input_tokens": 5, "cache_read_input_tokens": 8995},
        provider="anthropic",
        started_at=1.0,
    )
    counted = run(value, cfg)
    assert counted.kind == "forward"
    assert counted.decision.risk.projected_input_tokens == 9000
    assert counted.decision.risk.unreadable_input_tokens == 0
    value["messages"] += [{"role": "assistant", "content": "ok"}, request(URL)["messages"][0]]
    out = run(value, cfg)
    assert out.kind == "block"
    error = json.loads(out.response_body)["error"]
    parts = error["input_breakdown"]
    assert parts["prior_provider_input_tokens"] == 9000
    assert parts["allowance_tokens"] == 200_000
    assert (
        parts["estimated_input_without_allowance"] + parts["allowance_tokens"]
        == error["projected_input_tokens"]
    )
    assert "9,000" in error["message"] and "earlier request" in error["message"]
    other = run(value, cfg, session="unrelated")
    assert (
        json.loads(other.response_body)["error"]["input_breakdown"]["prior_provider_input_tokens"]
        is None
    )


@pytest.mark.parametrize("session,headers", [("", {}), ("s", {"X-Claude-Code-Agent-Id": "a1"})])
def test_unavailable_approval_still_explains_the_allowance(cfg, session, headers):
    out = run(request(FILE), cfg, session=session, headers=headers)
    assert out.kind == "block"
    error = json.loads(out.response_body)["error"]
    assert error["pending_id"] is None
    assert error["approval_prompt"] is None
    assert error["input_breakdown"]["allowance_tokens"] == 200_000
    assert "cannot verify" in error["message"] and "yes" not in error["message"]


@pytest.mark.parametrize("cap", ["session", "rolling"])
def test_unverified_allowance_still_counts_toward_non_approvable_caps(cfg, monkeypatch, cap):
    from tokenpak.proxy.tokenpak_guard import rolling_caps

    if cap == "session":
        cfg.session_block_cost_usd = 0.50
        monkeypatch.setattr(orchestrator, "_session_spend", lambda *args: 0)
    else:
        cfg.rolling_caps_enabled = True

        def check(**kwargs):
            assert kwargs["projected_input_tokens"] == 200_001
            return rolling_caps.CapBreach(
                "per_agent_tokens_total", "local", 60, 0, 200_000, 200_051, 60
            ), None

        monkeypatch.setattr(rolling_caps, "check_rolling_caps_and_admit", check)
    out = run(request(FILE), cfg, headers={"X-TokenPak-Agent": "local"})
    assert (out.kind, out.pending_id, out.body) == ("block", None, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is False
    assert error["input_breakdown"]["allowance_tokens"] == 200_000
    assert "cap includes the allowance" in error["message"] and "yes" not in error["message"]


def test_estimate_only_reports_uncertainty_without_creating_a_hold(cfg):
    value = request(URL, text="[TIP: estimate=on] Read")
    out = orchestrator.evaluate(json.dumps(value).encode(), MODEL, "s", {}, config=cfg)
    assert (out.kind, out.pending_id, out.body) == ("estimate", None, None)
    detail = json.loads(out.response_body)["spend_guard"]
    assert (
        detail["input_breakdown"]["allowance_tokens"]
        == detail["estimate"]["unreadable_input_tokens"]
        == 200_000
    )
    assert "allowance" in detail["message"] and "yes" not in detail["message"]


def test_proxy_returns_the_breakdown_and_preserves_approved_wire_bytes(
    recording_proxy, tmp_path, monkeypatch
):
    """The loopback proxy can only forward to the in-process recording transport."""
    import httpx

    proxy = recording_proxy
    proxy._intercept_hosts = {"api.anthropic.com"}
    proxy.answer = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(b"{}"), headers={"Content-Type": "application/json"}
    )
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    headers = {"X-TokenPak-Session": "file-projection-loopback", "x-api-key": "synthetic"}
    endpoint = "https://api.anthropic.com/v1/messages"
    value = request(URL)
    original = json.dumps(value, indent=2).encode()
    blocked = proxy.send("POST", endpoint, original, headers)
    assert (blocked.status, proxy.received) == (402, [])
    error = json.loads(blocked.body)["error"]
    value["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    approved = proxy.send("POST", endpoint, value, headers)
    assert approved.status == 200
    assert [req.content for req in proxy.received] == [original]
    assert "cannot verify" in error["message"]
    assert error["input_breakdown"]["allowance_tokens"] == 200_000
