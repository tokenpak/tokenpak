# SPDX-License-Identifier: Apache-2.0
"""A subagent shares the session of the main conversation, but not its questions.

Claude Code sends the requests of both with one session id, and marks those of a
subagent with ``x-claude-code-agent-id``.
"""

import json
import sqlite3
import time
from contextlib import closing

import pytest

from tokenpak.proxy.spend_guard import orchestrator, usage_anchor
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig

MODEL = "claude-opus-5-5"
SUBAGENT = {"X-Claude-Code-Agent-Id": "a1"}
ANSWER = {"role": "assistant", "content": "ok"}
LARGE = {"role": "user", "content": "x" * 80_000}
CALL = {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "A", "input": {}}]}
RESULT = {"type": "tool_result", "tool_use_id": "1", "content": "the subagent failed"}


@pytest.fixture
def ask(tmp_path):
    """The outcome for a request with these messages, of the user or of a subagent."""
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1  # 10,000 tokens
    usage_anchor.reset_for_testing()

    def send(*messages, subagent=False, model=MODEL):
        messages = [m if isinstance(m, dict) else {"role": "user", "content": m} for m in messages]
        body = json.dumps({"model": model, "max_tokens": 10, "messages": messages}).encode()
        headers = SUBAGENT if subagent else {}
        return orchestrator.evaluate(body, model, "s", headers, config=config)

    send.config = config
    yield send
    usage_anchor.reset_for_testing()


def text(outcome):
    return json.loads(outcome.response_body)["error"]["message"]


def holds(ask):
    with closing(sqlite3.connect(ask.config.audit_db_path)) as connection:
        return connection.execute("SELECT status FROM pending_requests").fetchall()


@pytest.mark.parametrize("message", ["next question", "yes", "no", [RESULT]])
def test_a_blocked_subagent_does_not_stop_the_main_conversation(ask, message):
    assert ask(LARGE, subagent=True).kind == "block"
    before = [CALL] if message == [RESULT] else [ANSWER]
    outcome = ask("question", *before, {"role": "user", "content": message})
    assert outcome.kind == "forward"


@pytest.mark.parametrize("late", [False, True])
def test_a_question_in_the_main_conversation_does_not_stop_a_subagent(ask, late, monkeypatch):
    """A background subagent goes on, and the question waits for its answer."""
    assert ask(LARGE).kind == "block"
    if late:
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + ask.config.pending_ttl_seconds + 1)
    for message in ("go on", "yes", "no", "stop", "[TIP: cancel]"):
        assert ask(message, subagent=True).kind in ("forward", "forward_modified", "cancel")
    assert ask("question", CALL, {"role": "user", "content": [RESULT]}, subagent=True).body
    assert ask(LARGE, ANSWER, "yes").kind == ("forward" if late else "replay")


def test_a_blocked_subagent_is_not_held(ask):
    """Its text tells the main conversation what to do, because ``yes`` does nothing."""
    outcome = ask(LARGE, subagent=True)
    error = json.loads(outcome.response_body)["error"]
    assert (outcome.kind, outcome.http_status, outcome.pending_id) == ("block", 402, None)
    assert not any(error[name] for name in ("requires_approval", "approval_prompt", "retryable"))
    assert "subagent" in error["message"] and "[TIP: allow=15m]" in error["message"]
    assert "'yes'" not in error["message"]
    assert ask(LARGE, ANSWER, "yes", subagent=True).kind == "block"
    assert holds(ask) == []


@pytest.mark.parametrize("scope", ["15m", "session"])
def test_a_grant_of_the_main_conversation_counts_for_its_subagents(ask, scope):
    assert ask(LARGE, subagent=True).kind == "block"
    assert ask(f"[TIP: allow={scope}] try again").kind == "forward_modified"
    assert ask(LARGE, subagent=True).kind == "forward"
    assert ask("[TIP: cancel]", subagent=True).kind == "cancel"
    assert ask(LARGE, subagent=True).kind == "forward", "only the user can end the grant"
    assert ask(LARGE, subagent=True, model="claude-sonnet-5-5").kind == "block"
    ask("[TIP: cancel]")
    assert ask(LARGE, subagent=True).kind == "block"


def test_the_text_for_another_limit_offers_no_directive(ask):
    ask.config.default_context_window_percent = 90
    ask.config.block_cost_usd = 0.01
    outcome = ask(LARGE, subagent=True)
    assert (outcome.kind, "TIP:" in text(outcome)) == ("block", False)
    assert "Raise the limit" in text(outcome)
    ask.config.accounting_basis = "provider_tokens"
    limited = text(ask("[TIP: max=$5] question", subagent=True))
    assert "max=Nk_tokens." in limited and "'yes'" not in limited
