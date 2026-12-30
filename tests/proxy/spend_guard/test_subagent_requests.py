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

from tests.proxy.spend_guard.test_codex_subagents import ASK, HIGH, LONG, LOW, TURNS
from tokenpak.proxy.spend_guard import orchestrator, usage_anchor
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig

MODEL = "claude-opus-5-5"
ANSWER = {"role": "assistant", "content": "ok"}
LARGE = {"role": "user", "content": "x" * 80_000}
CALL = {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "A", "input": {}}]}
EVENTS = "SELECT event_type, decision, reason FROM spend_guard_audit WHERE session_id = 's'"
RESULT = {"type": "tool_result", "tool_use_id": "1", "content": "the subagent failed"}


@pytest.fixture
def ask(tmp_path):
    """The outcome for a request with these messages, of the user or of a subagent."""
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1  # 10,000 tokens
    usage_anchor.reset_for_testing()

    def send(*messages, subagent=False, model=MODEL, session="s"):
        messages = [m if isinstance(m, dict) else {"role": "user", "content": m} for m in messages]
        body = json.dumps({"model": model, "max_tokens": 10, "messages": messages}).encode()
        agent = "a1" if subagent is True else subagent
        headers = {"X-Claude-Code-Agent-Id": agent} if agent else {}
        return orchestrator.evaluate(body, model, session, headers, config=config)

    send.config = config
    yield send
    usage_anchor.reset_for_testing()


def text(outcome):
    return json.loads(outcome.response_body)["error"]["message"]


def rows(ask, query):
    with closing(sqlite3.connect(ask.config.audit_db_path)) as connection:
        return connection.execute(query).fetchall()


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
    assert error["recovery_status"] == "operator_action_required"
    assert "subagent" in error["message"] and "[TPK: allow=15m]" in error["message"]
    assert "'yes'" not in error["message"]
    assert ask(LARGE, ANSWER, "yes", subagent=True).kind == "block"
    ask(LARGE, session="other")
    assert rows(ask, "SELECT session_id FROM pending_requests") == [("other",)]
    [event] = set(rows(ask, EVENTS))
    assert event == ("block", "block", "projected_exceeds_context_window_percent:subagent")


def test_a_subagent_that_sends_the_question_of_the_user_gets_its_own_text(ask):
    assert "'yes'" in text(ask(LARGE))
    outcome = ask(LARGE, subagent=True)
    assert (outcome.kind, outcome.pending_id) == ("block", None)
    assert "'yes'" not in text(outcome)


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


@pytest.mark.parametrize("limit", ["max=21k_tokens", "max=$0.15"])
def test_a_subagent_above_the_limit_of_a_grant_does_not_end_it(ask, limit):
    assert ask(f"[TIP: allow=session {limit}] go").kind == "forward_modified"
    larger = {"role": "user", "content": "x" * 160_000}
    assert ask(larger, subagent=True).kind == "block"
    assert ask(LARGE).kind == "forward"
    assert ask(larger).kind == "block"
    assert ask(larger, ANSWER, "yes").kind == "replay"
    assert ask(LARGE).kind == "block", "a request of the user above the limit ends it"


@pytest.mark.parametrize("session", ["s", ""])
def test_the_same_directive_counts_once_for_each_subagent_and_the_user(ask, session):
    words = "[TIP: max=2k_tokens] question"
    long = {"role": "assistant", "content": "x" * 12_000}  # Not part of the user's words.
    assert ask(words, subagent="a1", session=session).kind == "forward_modified"
    if session:  # Without one, only the same request is the same turn.
        # The limit in the newest text stays, also when its approval is used, as for the user.
        for agent in ("a1", "a2"):
            outcome = ask(long, words, subagent=agent)
            assert outcome.decision.reason == "projected_exceeds_tip_ceiling"
    assert ask(words, session=session).decision.reason == "tip_bypass_within_ceiling"


@pytest.mark.parametrize("percent, session", [(90, "s"), (1, "s"), (1, "")])
def test_the_text_offers_a_directive_only_when_it_helps(ask, percent, session):
    """Not for a limit in dollars, with or without the context limit, and not without a session."""
    ask.config.default_context_window_percent = percent
    if session:
        ask.config.block_cost_usd = 0.01
    outcome = ask(LARGE, subagent=True, session=session)
    assert (outcome.kind, "TPK:" in text(outcome)) == ("block", False)
    assert "Raise the limit" in text(outcome)


def test_a_warning_about_the_cost_does_not_change_the_advice(ask):
    ask.config.warn_cost_usd = 0.01
    assert "[TPK: allow=15m]" in text(ask(LARGE, subagent=True))
    assert ask("[TIP: allow=15m] try again").kind == "forward_modified"
    assert ask(LARGE, subagent=True).kind == "forward"


def test_the_text_names_the_files_of_unknown_size(ask):
    source = {"type": "url", "url": "https://example.com/a.pdf"}
    file = {"role": "user", "content": [{"type": "document", "source": source}]}
    assert "are an allowance for files" in text(ask(file, subagent=True))
    assert "allowance" not in text(ask(LARGE, subagent=True))


@pytest.mark.parametrize("name", ["TIP", "TPK"])
def test_the_text_for_a_limit_in_the_prompt_of_the_subagent(ask, name):
    message = text(ask(f"[{name}: max=1k_tokens] " + "x" * 8_000, subagent=True))
    assert "'max' limit" in message and "settings" not in message
    # The prompt can have either form, so the text names neither.
    assert "[TIP:" not in message and "[TPK:" not in message
    ask.config.accounting_basis = "provider_tokens"
    message = text(ask(f"[{name}: max=$5] question", subagent=True))
    assert "max=Nk_tokens." in message and "settings" not in message
    assert "'yes'" not in message


def blocks(*texts, split=False):
    """The user turn with these texts in one message, or in one for each text."""
    items = [{"type": "text", "text": words} for words in texts]
    groups = [[item] for item in items] if split else [items]
    return [{"role": "user", "content": group} for group in groups]


@pytest.mark.parametrize("split", [False, True], ids=["merged", "separate"])
def test_an_estimate_and_a_limit_behind_the_first_text_count(ask, split):
    assert ask(*blocks("Hello.", ASK, split=split), subagent=True).kind == "estimate"
    outcome = ask(*blocks(LONG, LOW, split=split), subagent=True)
    assert (outcome.kind, outcome.pending_id) == ("block", None)
    assert outcome.decision.reason == "projected_exceeds_tip_ceiling"
    # The same after a refusal, when a grant of the user releases the context limit.
    assert ask(LARGE, subagent=True).kind == "block"
    assert ask("[TPK: allow=15m] go").kind == "forward_modified"
    assert ask(LARGE, *blocks("[TPK: max=30k_tokens] go", split=split), subagent=True).body
    outcome = ask(LARGE, *blocks(LOW, "go on", split=split), subagent=True)
    assert outcome.decision.reason == "projected_exceeds_tip_ceiling"


@pytest.mark.parametrize("split", [False, True], ids=["merged", "separate"])
@pytest.mark.parametrize("size", ["small", "long", "large"])
def test_no_limit_is_less_strict_than_for_the_user(ask, size, split):
    """The same requests, each in a session of its own, of a subagent and of the user."""
    stopped = 0
    before = [LARGE, ANSWER] if size == "large" else []
    for number, turn in enumerate(TURNS):
        messages = [*before, *blocks(*([LONG] if size == "long" else []), *turn, split=split)]
        user = ask(*messages, session=f"u{number}")
        agent = ask(*messages, session=f"a{number}", subagent=True)
        if user.kind in ("block", "estimate"):
            assert agent.kind == user.kind, turn
            stopped += 1
    assert stopped > 10
    assert not rows(ask, "SELECT 1 FROM pending_requests WHERE session_id LIKE 'a%'")


@pytest.mark.parametrize("split", [False, True], ids=["merged", "separate"])
@pytest.mark.parametrize("place", [0, 1, 2], ids=["first", "middle", "last"])
def test_an_estimate_counts_in_the_first_and_the_last_text(ask, place, split):
    """A text between the two can be quoted, so its estimate counts for neither of them.

    Of separate messages, only the newest one counts.
    """
    counts = place == 2 or (place == 0 and not split)
    texts = ["Review this change.", "Here is the source code."]
    texts.insert(place, "[TPK: estimate=on] Estimate the following.")
    for name, subagent in (("u", False), ("a", True)):
        kind = ask(*blocks(*texts, split=split), session=name, subagent=subagent).kind
        assert (kind == "estimate") == counts, name


@pytest.mark.parametrize(
    "words", ["yes", "[TPK: allow=once] go", "[TPK: bypass] go", "no", "[TPK: cancel]", HIGH]
)
def test_a_later_text_of_a_subagent_answers_nothing(ask, words):
    """Neither the question of the user nor its own. A cancel only stops its own request."""
    assert ask(LARGE).kind == "block"
    for first in ("Hello.", "x" * 80_000):
        outcome = ask(*blocks(first, words), subagent=True)
        if words == "[TPK: cancel]":
            assert outcome.kind == "cancel"
        else:
            assert (outcome.kind == "block") == (first != "Hello."), first[:9]
    assert rows(ask, "SELECT status FROM pending_requests") == [("pending",)]
    assert ask(LARGE, ANSWER, "yes").kind == "replay"
