# SPDX-License-Identifier: Apache-2.0
"""Synthetic document estimates, holds and approvals through the production Guard (TRU-06)."""

import base64
import json
import socket

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.estimator import estimate
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .media_fixtures import image_block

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


def inline_pdf_source(pages: int) -> dict:
    raw = f"%PDF-1.5\n1 0 obj\n<< /Type /Pages /Count {pages} >>\nendobj\n%%EOF\n".encode()
    return {
        "type": "base64",
        "media_type": "application/pdf",
        "data": base64.b64encode(raw).decode(),
    }


def damaged_pdf_source() -> dict:
    # Indirect page count (/Count 9 0 R) makes the PDF page count unreadable.
    raw = b"%PDF-1.5\n1 0 obj\n<< /Type /Pages /Count 9 0 R >>\nendobj\n%%EOF\n"
    return {
        "type": "base64",
        "media_type": "application/pdf",
        "data": base64.b64encode(raw).decode(),
    }


def request(source, *, text="Read", model=MODEL):
    content = [{"type": "text", "text": text}, {"type": "document", "source": source}]
    return {"messages": [{"role": "user", "content": content}], "model": model, "max_tokens": 50}


def run(value, cfg, *, session="s", headers=None, model=None):
    # Keep noncanonical whitespace to detect a re-encoded request on forward/replay.
    body = json.dumps(value, indent=2).encode()
    resolved_model = model or value["model"]
    expected = estimate(
        body, resolved_model, projection=usage_anchor.project_or_none(body, resolved_model, session)
    )
    result = orchestrator.evaluate(body, resolved_model, session, headers or {}, config=cfg)
    assert result.decision.risk == expected
    if result.kind == "forward":
        assert result.body == body
    return result


@pytest.mark.parametrize("pages", [1, 20])
def test_inline_pages_use_the_existing_per_page_allowance(cfg, pages):
    out = run(request(inline_pdf_source(pages)), cfg)
    assert out.kind == "forward"
    assert out.decision.risk.unreadable_input_tokens == 3068 * pages
    assert out.decision.risk.projected_input_tokens == 1 + 4568 * pages


def test_large_inline_pdf_separates_known_floor_from_page_allowance_and_replays_exact_bytes(cfg):
    # 40 pages: known floor = 60,000; per-page uncertain allowance = 122,720; total = 182,721 >= 180k.
    value = request(inline_pdf_source(40))
    original = json.dumps(value, indent=2).encode()
    out = run(value, cfg)
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is True
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 60_001,
        "allowance_tokens": 122_720,
        "prior_provider_input_tokens": None,
    }
    assert error["projected_input_tokens"] == 182_721
    value["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    approved = orchestrator.evaluate(json.dumps(value).encode(), MODEL, "s", {}, config=cfg)
    assert approved.kind == "replay"
    assert approved.body == original


def test_unreadable_inline_pdf_separates_known_text_from_unknown_size_allowance(cfg):
    value = request(damaged_pdf_source(), text="x" * 4000)
    original = json.dumps(value, indent=2).encode()
    out = run(value, cfg)
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is True
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 1_000,
        "allowance_tokens": 200_000,
        "prior_provider_input_tokens": None,
    }
    assert error["projected_input_tokens"] == 201_000
    assert "1,000 tokens before the allowance" in error["message"]
    assert "200,000 tokens are an allowance" in error["message"]
    value["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "[TPK: allow=once] continue"},
    ]
    approved = orchestrator.evaluate(json.dumps(value).encode(), MODEL, "s", {}, config=cfg)
    assert approved.kind == "replay"
    assert approved.body == original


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


def test_mixed_attachments_separate_known_tokens_from_uncertain_allowance_and_replay_exact(cfg):
    # Text (1,000) + inline 200x200 image (64) + valid 5-page inline PDF (7,500 known + 15,340 unc)
    # + URL PDF reference (0 known + 2,740,800 unc -> total allowance capped at 200,000).
    content = [
        {"type": "text", "text": "x" * 4000},
        image_block(width=200, height=200, size=10_000),
        {"type": "document", "source": inline_pdf_source(5)},
        {"type": "document", "source": URL},
    ]
    value = {"messages": [{"role": "user", "content": content}], "model": MODEL, "max_tokens": 50}
    original = json.dumps(value, indent=2).encode()
    out = run(value, cfg)
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is True
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 8_564,
        "allowance_tokens": 200_000,
        "prior_provider_input_tokens": None,
    }
    assert error["projected_input_tokens"] == 208_564
    assert "8,564 tokens before the allowance" in error["message"]
    assert "synthetic-private" not in out.response_body.decode()
    value["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    approved = orchestrator.evaluate(json.dumps(value).encode(), MODEL, "s", {}, config=cfg)
    assert approved.kind == "replay"
    assert approved.body == original


@pytest.mark.parametrize("prefix", ["", "[TPK: allow=once] ", "[TPK: bypass=on] "])
def test_known_text_and_mixed_attachments_never_relax_hard_ceiling(cfg, prefix):
    # Known text (192,500) + 5-page inline PDF known floor (7,500) = 200,000 == hard ceiling.
    content = [
        {"type": "text", "text": prefix + ("a" * 770_000)},
        {"type": "document", "source": inline_pdf_source(5)},
        {"type": "document", "source": URL},
    ]
    value = {"messages": [{"role": "user", "content": content}], "model": MODEL, "max_tokens": 50}
    body = json.dumps(value, indent=2).encode()
    out = orchestrator.evaluate(body, MODEL, "s", {}, config=cfg)
    assert (out.kind, out.http_status, out.body) == ("hard_block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is False
    assert error["input_breakdown"]["estimated_input_without_allowance"] >= 200_000
    assert error["input_breakdown"]["allowance_tokens"] == 200_000
    assert "even without the allowance" in error["message"]
    assert "yes" not in error["message"]
    assert "synthetic-private" not in out.response_body.decode()


def test_known_text_reaches_the_hard_ceiling_without_the_allowance(cfg):
    out = run(request(URL, text="a" * 800_000), cfg)
    assert (out.kind, out.http_status, out.body) == ("hard_block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is False
    assert error["projected_input_tokens"] == 400_000
    assert error["input_breakdown"]["estimated_input_without_allowance"] == 200_000
    assert "even without the allowance" in error["message"]
    assert "yes" not in error["message"]


@pytest.mark.parametrize(
    "model,window,payload,reply_append",
    [
        (
            "gpt-4.1",
            1_047_576,
            {
                "model": "gpt-4.1",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "x" * 400},
                            {"type": "input_file", "file_id": "synthetic-private-resp-id"},
                        ],
                    }
                ],
            },
            "input",
        ),
        (
            "gpt-4.1",
            1_047_576,
            {
                "model": "gpt-4.1",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "x" * 400},
                            {
                                "type": "input_file",
                                "file_url": "https://example.invalid/synthetic-private-resp.pdf",
                            },
                        ],
                    }
                ],
            },
            "input",
        ),
        (
            "gpt-5.3-codex",
            1_000_000,
            {
                "model": "gpt-5.3-codex",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "x" * 400},
                            {"type": "input_file", "file_id": "synthetic-private-codex-id"},
                        ],
                    }
                ],
            },
            "input",
        ),
        (
            "gpt-4o",
            128_000,
            {
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "x" * 400},
                            {"type": "file", "file": {"file_id": "synthetic-private-chat-id"}},
                        ],
                    }
                ],
            },
            "messages",
        ),
    ],
)
def test_openai_and_codex_file_references_explain_allowance_and_replay_exact_bytes(
    cfg, model, window, payload, reply_append
):
    original = json.dumps(payload, indent=2).encode()
    out = run(payload, cfg, model=model)
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is True
    assert error["input_breakdown"]["allowance_tokens"] == window
    assert 100 <= error["input_breakdown"]["estimated_input_without_allowance"] < 150
    assert (
        error["input_breakdown"]["estimated_input_without_allowance"]
        + error["input_breakdown"]["allowance_tokens"]
        == error["projected_input_tokens"]
    )
    assert "synthetic-private" not in out.response_body.decode()

    follow = json.loads(original)
    follow[reply_append] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    approved = orchestrator.evaluate(json.dumps(follow).encode(), model, "s", {}, config=cfg)
    assert approved.kind == "replay"
    assert approved.body == original


def test_gemini_file_uri_reference_never_fetches_and_separates_allowance(cfg):
    # Four PDF fileUri references exceed the 1M window allowance on gemini-2.0-flash (4 * 258k -> 1M cap).
    parts = [{"text": "x" * 400}] + [
        {
            "fileData": {
                "mimeType": "application/pdf",
                "fileUri": f"https://example.invalid/synthetic-private-{i}.pdf",
            }
        }
        for i in range(4)
    ]
    value = {"contents": [{"role": "user", "parts": parts}]}
    original = json.dumps(value, indent=2).encode()
    out = run(value, cfg, model="gemini-2.0-flash")
    assert (out.kind, out.http_status, out.body) == ("block", 402, None)
    error = json.loads(out.response_body)["error"]
    assert error["requires_approval"] is True
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 101,
        "allowance_tokens": 1_000_000,
        "prior_provider_input_tokens": None,
    }
    assert "synthetic-private" not in out.response_body.decode()
    follow = json.loads(original)
    follow["contents"] += [
        {"role": "model", "parts": [{"text": "approve?"}]},
        {"role": "user", "parts": [{"text": "yes"}]},
    ]
    approved = orchestrator.evaluate(
        json.dumps(follow).encode(), "gemini-2.0-flash", "s", {}, config=cfg
    )
    assert approved.kind == "replay"
    assert approved.body == original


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
    value = request(URL, text="[TPK: estimate=on] Read")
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
    content = [
        {"type": "text", "text": "x" * 400},
        {"type": "document", "source": inline_pdf_source(2)},
        {"type": "document", "source": URL},
    ]
    value = {"messages": [{"role": "user", "content": content}], "model": MODEL, "max_tokens": 50}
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
    assert error["input_breakdown"] == {
        "estimated_input_without_allowance": 3_100,
        "allowance_tokens": 200_000,
        "prior_provider_input_tokens": None,
    }
    assert "synthetic-private" not in blocked.body.decode()


def test_earlier_hold_expired_message_requires_live_pending_and_approval(cfg):
    """V1: earlier_hold_expired override fires only with requires_approval=True and a live pending row."""
    import sqlite3

    from tokenpak.proxy.tokenpak_guard import block_response
    from tokenpak.proxy.tokenpak_guard.contracts import PreflightDecision, RiskEstimate

    risk = RiskEstimate(
        model=MODEL,
        current_context_tokens=0,
        request_tokens=200_001,
        projected_input_tokens=200_001,
        projected_output_tokens=50,
        projected_cost_usd=0.6,
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    # Without a live pending row, the earlier_hold_expired override never fires.
    for req_approval in (False, True):
        dec = PreflightDecision(
            decision="block",
            reason="earlier_hold_expired",
            requires_approval=req_approval,
            risk=risk,
        )
        body = json.loads(block_response.block(dec, pending=None))["error"]
        assert "The earlier hold expired" not in body["message"]
        if not req_approval:
            assert "reply yes" not in body["message"].lower()

    # Live expired hold that grew >10% preserves the expired-hold message AND breakdown.
    first = request(FILE, text="x" * 400)
    held = run(first, cfg)
    assert held.kind == "block" and held.pending_id is not None
    with sqlite3.connect(cfg.audit_db_path) as db:
        db.execute("UPDATE pending_requests SET expires_at = 0, status = 'expired'")
    grown = request(FILE, text="x" * 160_000)
    grown["messages"] += [
        {"role": "assistant", "content": "approve?"},
        {"role": "user", "content": "yes"},
    ]
    reheld = orchestrator.evaluate(json.dumps(grown).encode(), MODEL, "s", {}, config=cfg)
    assert reheld.kind == "block" and reheld.pending_id is not None
    err = json.loads(reheld.response_body)["error"]
    assert err["reason"] == "earlier_hold_expired"
    assert "The earlier hold expired" in err["message"]
    assert err["input_breakdown"]["allowance_tokens"] == 200_000


def test_describe_input_is_crash_proof_including_unhashable_reasons_and_all_v4_reasons():
    """V2 + Codex B2 + V4 + N4: _describe_input handles unhashable reasons and all 3 hard reasons."""
    from tokenpak.proxy.tokenpak_guard import block_response, policy
    from tokenpak.proxy.tokenpak_guard.contracts import PreflightDecision, RiskEstimate

    one_allowance = RiskEstimate(
        model=MODEL,
        current_context_tokens=0,
        request_tokens=2,
        projected_input_tokens=2,
        projected_output_tokens=50,
        projected_cost_usd=0.001,
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=1,
    )
    # V2 + Codex B2: malformed dicts and unhashable list/dict reasons never raise.
    for malformed in (
        None,
        {},
        {"message": 123},
        {"type": block_response.ERR_BLOCKED},
        {"type": block_response.ERR_HARD_BLOCKED, "message": "Blocked.", "reason": []},
        {"type": block_response.ERR_HARD_BLOCKED, "message": "Blocked.", "reason": {}},
    ):
        block_response._describe_input(malformed, one_allowance, 1)
        if isinstance(malformed, dict) and isinstance(malformed.get("message"), str):
            assert "even without the allowance" not in malformed["message"]

    # Singular grammar + Gemini thought signatures retained.
    payload = {"type": block_response.ERR_BLOCKED, "message": "Blocked."}
    block_response._describe_input(payload, one_allowance, None)
    assert "1 token is an allowance for files, images, thought signatures" in payload["message"]

    # V4 + N4: hard-block without-allowance sentence appears ONLY for allowance-excluding reasons,
    # and policy.decide() excludes unreadable_input_tokens for all three.
    custom_hard = PreflightDecision(
        decision="hard_block",
        reason="custom_non_allowance_hard_stop",
        requires_approval=False,
        risk=one_allowance,
    )
    custom_body = json.loads(block_response.hard_block(custom_hard))["error"]
    assert custom_body["input_breakdown"]["allowance_tokens"] == 1
    assert "even without the allowance" not in custom_body["message"]

    for reason in (
        "projected_exceeds_context_window_hard_stop",
        "projected_tokens_exceed_hard_block",
        "projected_cost_exceeds_hard_block",
    ):
        dec = PreflightDecision(
            decision="hard_block",
            reason=reason,
            requires_approval=False,
            risk=one_allowance,
        )
        body = json.loads(block_response.hard_block(dec))["error"]
        assert "even without the allowance" in body["message"]

    # Confirm policy.decide() excludes allowance for cost hard-block too (N4).
    cost_cfg = SpendGuardConfig(hard_block_cost_usd=0.10)
    allowance_only_cost = RiskEstimate(
        model=MODEL,
        current_context_tokens=0,
        request_tokens=200_001,
        projected_input_tokens=200_001,
        projected_output_tokens=10,
        projected_cost_usd=0.600153,  # 200k * $3/MTok = $0.60 from allowance alone
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    assert (
        policy.decide(allowance_only_cost, cost_cfg, model_max_context_tokens=200_000).decision
        == "block"
    )
    known_cost_hard = RiskEstimate(
        model=MODEL,
        current_context_tokens=0,
        request_tokens=250_000,
        projected_input_tokens=250_000,
        projected_output_tokens=10,
        projected_cost_usd=0.75015,  # 50k known * $3/MTok = $0.15 >= $0.10 even without allowance
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    cost_dec = policy.decide(known_cost_hard, cost_cfg, model_max_context_tokens=1_000_000)
    assert cost_dec.decision == "hard_block"
    assert cost_dec.reason == "projected_cost_exceeds_hard_block"

    # Confirm policy.decide() excludes allowance for token hard-block too (Claude O6).
    # Token-band hard-block applies when the model's context window is unknown (None).
    tok_cfg = SpendGuardConfig(block_tokens=50_000, hard_block_tokens=100_000)
    allowance_only_tokens = RiskEstimate(
        model="gpt-5.3-codex",
        current_context_tokens=0,
        request_tokens=200_001,
        projected_input_tokens=200_001,
        projected_output_tokens=10,
        projected_cost_usd=0.01,
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    assert (
        policy.decide(allowance_only_tokens, tok_cfg, model_max_context_tokens=None).decision
        == "block"
    )
    known_tokens_hard = RiskEstimate(
        model="gpt-5.3-codex",
        current_context_tokens=0,
        request_tokens=305_000,
        projected_input_tokens=305_000,
        projected_output_tokens=10,
        projected_cost_usd=0.01,
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    tok_dec = policy.decide(known_tokens_hard, tok_cfg, model_max_context_tokens=None)
    assert tok_dec.decision == "hard_block"
    assert tok_dec.reason == "projected_tokens_exceed_hard_block"


def test_repeat_block_preserves_input_breakdown_and_mandatory_refusal_keeps_prior_count(cfg):
    """N5 + N6: _repeat_block keeps input_breakdown via _json_output; mandatory_refusal keeps prior_count."""
    from types import SimpleNamespace

    from tokenpak.proxy.tokenpak_guard.contracts import PreflightDecision, RiskEstimate
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

    # N6: _repeat_block preserves cached input_breakdown as UTF-8 JSON bytes.
    held_val = request(FILE)
    held_out = run(held_val, cfg)
    assert held_out.kind == "block" and held_out.pending_id is not None
    pending_row = PendingStore(cfg.audit_db_path).get_by_id(held_out.pending_id)
    assert pending_row is not None
    repeated_bytes = orchestrator._repeat_block(pending_row)
    assert isinstance(repeated_bytes, bytes)
    repeated_err = json.loads(repeated_bytes)["error"]
    assert repeated_err["reason"] == "anti_loop_cache"
    assert repeated_err["input_breakdown"] == {
        "estimated_input_without_allowance": 1,
        "allowance_tokens": 200_000,
        "prior_provider_input_tokens": None,
    }

    # N5: end-to-end mandatory_refusal preserves prior_count on anchored hard_block.
    first_val = request(FILE, text="x" * 400)
    usage_anchor.record_completed(
        json.dumps(first_val).encode(),
        MODEL,
        "s-mandatory",
        {"input_tokens": 9_000},
        provider="anthropic",
        started_at=1.0,
    )
    hard_val = json.loads(json.dumps(first_val))
    hard_val["messages"] += [
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "a" * 800_000},
    ]
    hard_bytes = json.dumps(hard_val).encode()
    prep = orchestrator.prepare_inbound(hard_bytes, MODEL, "s-mandatory", {}, config=cfg)
    assert prep.context is not None
    acct = RequestAccounting(SimpleNamespace(_guard_serving_basis=None), {})
    acct.config = cfg
    refused = orchestrator.mandatory_refusal(
        prep.context, hard_bytes, MODEL, accounting=acct, headers={}, request_id="req-m1"
    )
    assert refused is not None and refused.kind == "hard_block"
    ref_err = json.loads(refused.response_body)["error"]
    assert ref_err["input_breakdown"]["prior_provider_input_tokens"] == 9_000

    # Direct precomputed admit() preserves caller prior_count; non-precomputed ignores stale caller prior_count.
    risk = RiskEstimate(
        model=MODEL,
        current_context_tokens=0,
        request_tokens=400_000,
        projected_input_tokens=400_000,
        projected_output_tokens=50,
        projected_cost_usd=1.2,
        cache_hit_ratio=0.0,
        rates={"input": 3.0, "output": 15.0, "cached": 0.3},
        unreadable_input_tokens=200_000,
    )
    hard_dec = PreflightDecision(
        decision="hard_block",
        reason="projected_exceeds_context_window_hard_stop",
        requires_approval=False,
        risk=risk,
    )
    outcome = acct.admit(
        b"{}",
        MODEL,
        "req-1",
        {},
        precomputed_estimate=risk,
        precomputed_decision=hard_dec,
        prior_count=9_000,
        preview=True,
    )
    assert outcome is not None and outcome.kind == "hard_block"
    err = json.loads(outcome.response_body)["error"]
    assert err["input_breakdown"]["prior_provider_input_tokens"] == 9_000
    assert "9,000" in err["message"]

    fresh_outcome = acct.admit(
        json.dumps(request(URL, text="a" * 800_000)).encode(),
        MODEL,
        "req-2",
        {},
        prior_count=99_999,
        preview=True,
    )
    assert fresh_outcome is not None and fresh_outcome.kind == "hard_block"
    fresh_err = json.loads(fresh_outcome.response_body)["error"]
    assert fresh_err["input_breakdown"]["prior_provider_input_tokens"] is None

    # Positive anchor test on non-precomputed admit() path (Claude O2).
    anchor_headers = {"X-TokenPak-Session": "s-admit-anchor"}
    usage_anchor.record_completed(
        json.dumps(first_val).encode(),
        MODEL,
        "s-admit-anchor",
        {"input_tokens": 9_000},
        provider="anthropic",
        started_at=1.0,
    )
    anchored_acct = RequestAccounting(SimpleNamespace(_guard_serving_basis=None), anchor_headers)
    anchored_acct.config = cfg
    anchored_outcome = anchored_acct.admit(
        hard_bytes,
        MODEL,
        "req-3",
        anchor_headers,
        preview=True,
    )
    assert anchored_outcome is not None and anchored_outcome.kind == "hard_block"
    anchored_err = json.loads(anchored_outcome.response_body)["error"]
    assert anchored_err["input_breakdown"]["prior_provider_input_tokens"] == 9_000
