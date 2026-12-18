# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests for the full TIP Spend Guard pipeline.

Drives ``evaluate()`` (the orchestrator) directly. Verifies that all the
primitives compose correctly: estimator → policy →
pending → block_response → intent → replay → tip_header → audit.
"""

from __future__ import annotations

import json

import pytest

from tokenpak.proxy.spend_guard import evaluate
from tokenpak.proxy.spend_guard.audit import query_recent
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig

# This fixture uses the same character estimator as the model's text-only
# input path. Opus 4.7 has a 1M context window and the soft band starts at
# 90%. The older 740,000-character sample is only about 185,000 tokens.
_SOFT_BLOCK_CHARS = 3_800_000


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """Isolated audit/pending DB so e2e tests don't touch live state."""
    db = str(tmp_path / "spend_guard.db")
    # Force the orchestrator's SpendGuardConfig to use our temp DB by
    # disabling session-cumulative (which would read live monitor.db) and
    # pointing audit_db_path at a writable temp.
    cfg = SpendGuardConfig()
    cfg.audit_db_path = db
    cfg.session_block_cost_usd = 0.0  # isolate per-request behavior
    return cfg, db


def _opus_body(content: str | int = "hi", max_tokens: int = 4000) -> bytes:
    if isinstance(content, int):
        content = "x" * content
    return json.dumps(
        {
            "model": "claude-opus-4-7",
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
    ).encode()


class TestSmallRequestForwards:
    def test_small_request_passthrough(self, tmp_db):
        cfg, _ = tmp_db
        out = evaluate(_opus_body("hi", 1000), "claude-opus-4-7", "sess-1", {}, config=cfg)
        assert out.kind == "forward"
        assert out.body is not None


class TestRunawayBlocks:
    def test_runaway_blocks_then_replay(self, tmp_db):
        cfg, _ = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS, max_tokens=4000)
        out_block = evaluate(runaway, "claude-opus-4-7", "sess-replay", {}, config=cfg)
        assert out_block.kind == "block"
        # Approve
        yes = _opus_body("yes")
        out_replay = evaluate(yes, "claude-opus-4-7", "sess-replay", {}, config=cfg)
        assert out_replay.kind == "replay"
        # Body must be byte-identical to the original runaway request
        assert out_replay.body == runaway

    def test_runaway_blocks_then_cancel(self, tmp_db):
        cfg, _ = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS, max_tokens=4000)
        out_block = evaluate(runaway, "claude-opus-4-7", "sess-cancel", {}, config=cfg)
        assert out_block.kind == "block"
        no = _opus_body("no")
        out_cancel = evaluate(no, "claude-opus-4-7", "sess-cancel", {}, config=cfg)
        assert out_cancel.kind == "cancel"
        # Session unblocked — fresh small request forwards
        out_after = evaluate(_opus_body("hello"), "claude-opus-4-7", "sess-cancel", {}, config=cfg)
        assert out_after.kind == "forward"

    def test_ambiguous_re_prompts(self, tmp_db):
        cfg, _ = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS, max_tokens=4000)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-amb", {}, config=cfg)
        assert blocked.kind == "block"
        out = evaluate(
            _opus_body("I'm thinking about it"), "claude-opus-4-7", "sess-amb", {}, config=cfg
        )
        assert out.kind == "reprompt"


class TestTIPDirectivesE2E:
    def test_tip_allow_once_bypasses(self, tmp_db):
        cfg, _ = tmp_db
        # The same input without a directive must actually require approval.
        original = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(original, "claude-opus-4-7", "sess-tip-control", {}, config=cfg)
        assert blocked.kind == "block"
        body = _opus_body("[TIP: allow=once max=$15] " + "x" * _SOFT_BLOCK_CHARS, max_tokens=4000)
        out = evaluate(body, "claude-opus-4-7", "sess-tip-allow", {}, config=cfg)
        assert out.kind == "forward_modified"
        # Forwarded body has [TIP:...] stripped
        forwarded = json.loads(out.body.decode("utf-8"))
        assert forwarded["messages"][0]["content"] == "x" * _SOFT_BLOCK_CHARS

    def test_tip_estimate_returns_riskestimate(self, tmp_db):
        cfg, _ = tmp_db
        body = _opus_body("[TIP: estimate=on] " + "x" * 100_000)
        out = evaluate(body, "claude-opus-4-7", "sess-tip-est", {}, config=cfg)
        assert out.kind == "estimate"
        assert out.http_status == 200
        payload = json.loads(out.response_body)
        assert payload["spend_guard"]["type"] == "tokenpak_spend_guard_estimate"
        assert "estimate" in payload["spend_guard"]

    def test_tip_cancel_discards_pending(self, tmp_db):
        cfg, _ = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-tip-cancel", {}, config=cfg)
        assert blocked.kind == "block"
        out = evaluate(
            _opus_body("[TIP: cancel] never mind"),
            "claude-opus-4-7",
            "sess-tip-cancel",
            {},
            config=cfg,
        )
        assert out.kind == "cancel"


class TestHardBlock:
    def test_hard_block_not_bypassed_by_tip(self, tmp_db):
        cfg, _ = tmp_db
        # 4M chars / 4 = 1M tokens, which crosses hard_block_tokens=1M
        body = _opus_body("[TIP: bypass=on] " + "x" * 4_000_000, max_tokens=50_000)
        out = evaluate(body, "claude-opus-4-7", "sess-hard", {}, config=cfg)
        assert out.kind == "hard_block"
        payload = json.loads(out.response_body)
        assert payload["error"]["type"] == "tokenpak_spend_guard_hard_blocked"
        assert payload["error"]["recovery_status"] == "terminally_blocked"


class TestAntiLoop:
    def test_repeated_blocked_request_anti_loops(self, tmp_db):
        cfg, db = tmp_db
        session = "sess-loop-A"
        runaway = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(runaway, "claude-opus-4-7", session, {}, config=cfg)
        assert blocked.kind == "block" and blocked.pending_id
        # While a hold is active, another message gets intent handling. A
        # canceled request can reach the recent-block lookup on retry.
        canceled = evaluate(_opus_body("no"), "claude-opus-4-7", session, {}, config=cfg)
        assert canceled.kind == "cancel"
        for _ in range(3):
            retry = evaluate(runaway, "claude-opus-4-7", session, {}, config=cfg)
            assert retry.kind == "block"
            assert retry.audit_event == "anti_loop_hit"
            assert retry.pending_id == blocked.pending_id
            assert retry.body is None
        events = [row["event_type"] for row in query_recent(db, session_id=session, limit=20)]
        assert events.count("anti_loop_hit") == 3
        assert events.count("block") == 1

    def test_identical_requests_in_separate_sessions_get_independent_holds(self, tmp_db):
        cfg, db = tmp_db
        request = _opus_body(_SOFT_BLOCK_CHARS)
        holds = set()
        for session in ("one", "two"):
            result = evaluate(request, "claude-opus-4-7", session, {}, config=cfg)
            assert result.kind == "block" and result.pending_id
            holds.add(result.pending_id)
            events = [row["event_type"] for row in query_recent(db, session_id=session)]
            assert "block" in events and "anti_loop_hit" not in events
        assert len(holds) == 2
        assert evaluate(_opus_body("no"), "claude-opus-4-7", "one", {}, config=cfg).kind == "cancel"
        replay = evaluate(_opus_body("yes"), "claude-opus-4-7", "two", {}, config=cfg)
        assert replay.kind == "replay" and replay.body == request


class TestConcurrentSessions:
    def test_session_a_blocked_does_not_affect_session_b(self, tmp_db):
        cfg, _ = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS, max_tokens=4000)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-A", {}, config=cfg)
        assert blocked.kind == "block"
        # Session B small request — must still pass.
        out = evaluate(_opus_body("hi"), "claude-opus-4-7", "sess-B", {}, config=cfg)
        assert out.kind == "forward"


class TestDisabled:
    def test_enabled_false_passthrough(self):
        cfg = SpendGuardConfig()
        cfg.enabled = False
        runaway = _opus_body(4_000_000, max_tokens=50_000)
        out = evaluate(runaway, "claude-opus-4-7", "sess-disabled", {}, config=cfg)
        assert out.kind == "forward"
        assert out.body == runaway


class TestAuditTrail:
    def test_block_writes_audit_row(self, tmp_db):
        cfg, db = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-audit", {}, config=cfg)
        assert blocked.kind == "block"
        rows = query_recent(db, session_id="sess-audit", limit=10)
        assert any(r["event_type"] == "block" for r in rows)

    def test_replay_writes_audit_row(self, tmp_db):
        cfg, db = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-audit2", {}, config=cfg)
        assert blocked.kind == "block"
        replay = evaluate(_opus_body("yes"), "claude-opus-4-7", "sess-audit2", {}, config=cfg)
        assert replay.kind == "replay" and replay.body == runaway
        rows = query_recent(db, session_id="sess-audit2", limit=10)
        events = [r["event_type"] for r in rows]
        assert "block" in events
        assert "replay" in events

    def test_block_audit_row_has_reason_and_projected_tokens(self, tmp_db):
        """Regression for backbone audit finding 4.2-3: the audit row for a
        block must be reconstructable after the fact — it needs a specific
        (non-empty) reason and the projected token count that drove the
        decision, not the hardcoded '' / 0 placeholders.

        Sized to land in the context-window-% soft-block band (>=90% but
        <100% of claude-opus-4-7's known 1M-token context) rather than
        reusing the smaller legacy fixture size, which no longer crosses
        the block threshold now that this model resolves to a known
        million-token context window.
        """
        cfg, db = tmp_db
        runaway = _opus_body(_SOFT_BLOCK_CHARS)
        blocked = evaluate(runaway, "claude-opus-4-7", "sess-audit-fields", {}, config=cfg)
        assert blocked.kind == "block"
        rows = query_recent(db, session_id="sess-audit-fields", limit=10)
        block_rows = [r for r in rows if r["event_type"] == "block"]
        assert block_rows
        row = block_rows[0]
        assert row["reason"] != ""
        assert row["projected_tokens"] > 0

    def test_hard_block_audit_row_has_reason_and_projected_tokens(self, tmp_db):
        """Same regression, for the hard-block branch called out explicitly
        in finding 4.2-3 (orchestrator's hard-block audit call never passed
        projected_tokens, so every hard_block row stored 0)."""
        cfg, db = tmp_db
        body = _opus_body("[TIP: bypass=on] " + "x" * 4_000_000, max_tokens=50_000)
        out = evaluate(body, "claude-opus-4-7", "sess-audit-hard", {}, config=cfg)
        assert out.kind == "hard_block"
        rows = query_recent(db, session_id="sess-audit-hard", limit=10)
        hard_block_rows = [r for r in rows if r["event_type"] == "hard_block"]
        assert hard_block_rows
        row = hard_block_rows[0]
        assert row["reason"] != ""
        assert row["projected_tokens"] > 0
