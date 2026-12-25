# SPDX-License-Identifier: Apache-2.0
"""Replies that the client merges into the held question, as Claude Code does."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tokenpak.proxy.spend_guard import audit, orchestrator, session_state, usage_anchor
from tokenpak.proxy.spend_guard.intent import Intent, human_block, parse_intent
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig
from tokenpak.proxy.spend_guard.provider_answer import render
from tokenpak.proxy.spend_guard.tip_header import parse_and_strip_tip_header
from tokenpak.proxy.spend_guard.usage_anchor import reply_start
from tokenpak.proxy.streaming import iter_sse_events

MODEL = "claude-opus-5-5"
REMINDER = "<system-reminder>\nToday's date is 2026-12-18.\n</system-reminder>\n"
ANSWER = {"role": "assistant", "content": "ok"}


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    usage_anchor.reset_for_testing()
    yield config
    usage_anchor.reset_for_testing()


def text(value, kind="text"):
    return {"type": kind, "text": value}


def user(*blocks):
    return {"role": "user", "content": [text(b) if isinstance(b, str) else b for b in blocks]}


BIG = user("x" * 80_000)


def wire(*messages, field="messages", model=MODEL):
    return json.dumps({"model": model, "max_tokens": 10, field: list(messages)}).encode()


def run(body, cfg, session="s", model=MODEL):
    return orchestrator.evaluate(body, model, session, {}, config=cfg)


@pytest.mark.parametrize(
    "reply, kind",
    [
        (["yes"], "replay"),
        (["Yes!\n"], "replay"),
        (["yes", REMINDER], "replay"),
        (["[TIP: allow=once] go"], "replay"),
        (["maybe\n", "yes"], "replay"),
        (["yes please\n", "[TIP: allow=once] next question"], "replay"),
        (["no"], "cancel"),
        (["yes please\n", "no"], "cancel"),
        (["[TIP: cancel]"], "cancel"),
        (["[TIP: allow=once] go\n", "no"], "cancel"),
        (["maybe"], "reprompt"),
        (["yes\n", "but first tell me more"], "reprompt"),
        (["[TIP: allow=once] go\n", "what is this?"], "reprompt"),
        ([REMINDER], "block"),
        ([{"type": "image", "source": {"type": "url", "url": "https://example.com/a"}}], "block"),
    ],
)
@pytest.mark.parametrize("question", ["plain", "reminder", "tool"])
def test_a_merged_reply_is_understood(cfg, reply, kind, question):
    first = {
        "plain": ["what is next?"],
        "reminder": [REMINDER, "what is next?"],
        "tool": [{"type": "tool_result", "tool_use_id": "1", "content": "yes"}],
    }[question]
    held = wire(BIG, ANSWER, user(*first))
    assert run(held, cfg).kind == "block"
    # The client ends the held text with a line break when it merges another one.
    ended = [*first[:-1], first[-1] + "\n"] if isinstance(first[-1], str) else first
    outcome = run(wire(BIG, ANSWER, user(*ended, *reply)), cfg)
    assert outcome.kind == kind
    if kind == "replay":
        assert outcome.body == held


def test_a_system_message_behind_the_question_does_not_matter(cfg):
    """Claude Code sends one with the first question of a conversation."""
    system = {"role": "system", "content": "environment"}
    held = wire(user(REMINDER, "x" * 80_000), system)
    assert run(held, cfg).kind == "block"
    assert run(wire(user(REMINDER, "x" * 80_000 + "\n", "yes"), system), cfg).body == held


def test_the_held_question_never_approves_itself(cfg):
    """Its own last block is not a reply, also when a tool loop sends it again."""
    held = wire(BIG, ANSWER, user("first part", "yes"))
    assert run(held, cfg).kind == "block"
    assert run(held, cfg).kind == "block"
    again = json.loads(held)
    again["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
    assert run(json.dumps(again).encode(), cfg).kind in ("block", "reprompt")


def test_a_held_yes_is_no_reply_in_another_shape(cfg):
    assert run(wire(BIG, ANSWER, {"role": "user", "content": "continue"}), cfg).kind == "block"
    marked = text("continue") | {"cache_control": {"type": "ephemeral"}}
    for same in (user("continue"), user(marked), user(REMINDER, marked)):
        assert run(wire(BIG, ANSWER, same), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user("continue\n", "continue")), cfg).kind == "replay"


def test_a_held_yes_with_an_id_is_no_reply(cfg):
    question = {"type": "message", **user(text("Q", "input_text"), text("yes", "input_text"))}
    assert run(wire(BIG, question, field="input"), cfg).kind == "block"
    again = question | {"id": "m1", "status": "completed"}
    assert run(wire(BIG, again, field="input"), cfg).kind == "block"


@pytest.mark.parametrize(
    "messages",
    [
        [BIG, ANSWER, user("another question\n", "yes")],
        [user("y" * 80_000), ANSWER, user("what is next?\n", "yes")],
        [BIG, ANSWER, user("what", " is next?\n", "yes")],
        [BIG, ANSWER, user("what is next?"), ANSWER, user("x", "yes")],
        [BIG, ANSWER, user("what is next?\n", "hm"), ANSWER, user("x", "yes")],
        [BIG, ANSWER, {"role": "user", "content": None}],
        [None, 5, {"role": "user"}],
    ],
)
def test_text_behind_another_question_is_no_reply(cfg, messages):
    """A "yes" at the end of a new message must not release the held request."""
    assert run(wire(BIG, ANSWER, user("what is next?")), cfg).kind == "block"
    assert run(wire(*messages), cfg).kind in ("reprompt", "block")


def test_a_reply_ends_the_last_message(cfg):
    """The client merged two old messages. The end of a new one is no reply."""
    question = user("x" * 80_000), user("Q")
    assert run(wire(*question), cfg).kind == "block"
    merged = user("x" * 80_000 + "\n", "Q\n", "more")
    for last in ("yes", "[TIP: allow=once] from a document"):
        other = user("Summarise this contract", "Contract clause text", last)
        assert run(wire(merged, other), cfg).kind == "reprompt"
    assert run(wire(merged, user("[TIP: allow=once] read it", "text")), cfg).kind == "replay"
    assert run(wire(*question), cfg).kind == "block"
    # Here the reply is behind the held question, in the same merged message.
    assert run(wire(user("x" * 80_000 + "\n", "Q\n", "yes")), cfg).body == wire(*question)


def test_the_history_of_another_format_has_no_reply():
    both = {"model": MODEL, "messages": [user("Q\n", "yes")], "input": [user("Q\n", "yes")]}
    held = {"model": MODEL, "input": [user("Q")]}
    assert reply_start(json.dumps(both).encode(), json.dumps(held).encode()) == 0


@pytest.mark.parametrize("tip", ["allow=once", "bypass=on", "max=$900"])
@pytest.mark.parametrize("before", [[], [REMINDER]])
def test_a_directive_approves_only_the_message_that_has_it(cfg, tip, before):
    """After an error of the provider, the client merges the next message behind it."""
    first = f"[TIP: {tip}] " + "x" * 80_000
    assert run(wire(user(*before, first)), cfg).kind == "forward_modified"
    marked = text(first + "\n") | {"cache_control": {"type": "ephemeral"}}
    other = REMINDER.replace("18", "19")
    bodies = [wire(user(*before, marked, "never approved\n"))]
    bodies += [wire(user(other, first + "\n", "never approved\n", "also not"))]
    assert [run(body, cfg).kind for body in bodies] == ["block", "reprompt"]
    assert run(wire(user(*before, marked, "never approved\n", "yes")), cfg).kind == "replay"
    # The same directive, typed again, is a new approval.
    again = wire(user(*before, marked, "never approved\n", "yes\n"), ANSWER, user(first))
    assert run(again, cfg).kind == "forward_modified"


def test_a_changed_message_with_its_own_directive_is_approved(cfg):
    for question in ("first", "second"):
        body = wire(BIG, ANSWER, user(f"[TIP: allow=once] {question}"))
        assert run(body, cfg).kind == "forward_modified"
        assert run(body, cfg).kind == "block"
        assert run(wire(BIG, ANSWER, user("no")), cfg).kind == "cancel"


def test_each_merged_directive_is_its_own_approval(cfg):
    blocks = ["question"]
    for number in (1, 2):
        assert run(wire(BIG, ANSWER, user(*blocks)), cfg).kind == "block"
        blocks = [block.rstrip() + "\n" for block in blocks] + [f"[TIP: allow=once] go {number}"]
        assert run(wire(BIG, ANSWER, user(*blocks)), cfg).kind == "replay"
        blocks = [*blocks, f"more {number}"]


def test_a_late_directive_that_was_refused_stays_refused(cfg, monkeypatch):
    """It came after the hold expired, and the conversation has grown a lot."""
    assert run(wire(BIG, ANSWER, user("question")), cfg).kind == "block"
    later = orchestrator.time.time() + 4_000
    monkeypatch.setattr(orchestrator.time, "time", lambda: later)
    grown = [BIG, ANSWER, user("y" * 600_000), ANSWER]
    reply = ["[TIP: allow=once] go", "with this text"]
    assert run(wire(*grown, user(*reply)), cfg).kind == "block"
    assert run(wire(*grown, user(*reply, "and more")), cfg).kind != "replay"
    assert run(wire(*grown, user("[TIP: allow=once] go")), cfg).kind != "replay"


def test_two_directives_without_text_are_two_approvals(cfg):
    question = wire(BIG, ANSWER, user("Q"))
    for count in (1, 2):
        assert run(question, cfg).kind == "block"
        replies = [user("[TIP: allow=once]")] * count
        assert run(wire(BIG, ANSWER, user("Q"), *replies), cfg).kind == "replay"
    assert run(question, cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user("Q"), user("[TIP: bypass=on]")), cfg).kind == "replay"
    assert human_block([text("one")], 1) is None


@pytest.mark.parametrize("reply, kind", [("no", "cancel"), ("[TIP: cancel]", "cancel")])
def test_no_ends_a_hold_behind_any_message(cfg, reply, kind):
    """Else a changed question blocks the session until the hold expires."""
    assert run(wire(BIG, ANSWER, user("question")), cfg).kind == "block"
    changed = ["changed question\n", "yes\n"]
    assert run(wire(BIG, ANSWER, user(changed[0])), cfg).kind == "reprompt"
    assert run(wire(BIG, ANSWER, user(*changed)), cfg).kind == "reprompt"
    assert run(wire(BIG, ANSWER, user(*changed, reply)), cfg).kind == kind
    assert run(wire(BIG, ANSWER, user("changed question")), cfg).kind == "block"


def later(monkeypatch, seconds=4_000):
    now = orchestrator.time.time() + seconds
    monkeypatch.setattr(orchestrator.time, "time", lambda: now)


@pytest.mark.parametrize("last, kind", [("stop", "block"), ("[TIP: cancel]", "cancel")])
def test_an_expired_hold_does_not_change_a_new_message(cfg, monkeypatch, last, kind):
    assert run(wire(BIG, ANSWER, user("question")), cfg).kind == "block"
    later(monkeypatch)
    assert run(wire(BIG, ANSWER, user("Translate this", last)), cfg).kind == kind


CALL = {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "f", "input": {}}]}
THOUGHT = {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": ""}]}
IMAGE = {"type": "image", "source": {"type": "url", "url": "https://example.com/a"}}


def result(content):
    return {"type": "tool_result", "tool_use_id": "1", "content": content}


@pytest.mark.parametrize(
    "before, after",
    [
        ([CALL, user(result("output")), ANSWER], [CALL, user(result("[cleared]")), ANSWER]),
        ([THOUGHT], [ANSWER]),
        ([CALL], [ANSWER]),
        ([ANSWER, user(REMINDER), ANSWER], [ANSWER]),
    ],
)
@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_a_used_directive_stays_used_when_the_history_changes(cfg, before, after, first):
    """Claude Code clears old tool results, for example. The user types none of that."""
    directive = "[TIP: allow=once] Q"
    assert run(wire(BIG, *before, user(*first, directive)), cfg).kind == "forward_modified"
    merged = user(*first, directive + "\n", "never approved")
    assert run(wire(BIG, *after, merged), cfg).kind == "block"


@pytest.mark.parametrize("gone", [IMAGE, result("output")])
def test_a_used_directive_stays_used_without_the_file_before_it(cfg, gone):
    directive = "[TIP: allow=once] Q"
    assert run(wire(BIG, ANSWER, user(gone, directive)), cfg).kind == "forward_modified"
    for same in (user(directive), user(IMAGE, directive, IMAGE), user(REMINDER, directive)):
        assert run(wire(BIG, ANSWER, same), cfg).kind == "block"


@pytest.mark.parametrize("before, after", [("output", "[cleared]"), ("a", "a\n" + REMINDER)])
def test_a_held_yes_is_no_reply_when_the_history_changes(cfg, before, after):
    def body(output):
        return wire(BIG, CALL, user(result(output)), ANSWER, user("continue"))

    assert run(body(before), cfg).kind == "block"
    assert run(body(after), cfg).kind == "block"


def test_a_held_yes_is_no_reply_in_a_changed_responses_request(cfg):
    def body(text, **more):
        content = {"model": "gpt-4.1", "instructions": "x" * 100_000, "input": text, **more}
        return run(json.dumps(content).encode(), cfg, model="gpt-4.1").kind

    assert body("continue") == "block"
    assert body("continue", metadata={"a": "b"}) == "block"
    assert body([user(text("continue", "input_text"))]) == "block"


def test_a_directive_of_the_next_response_is_a_new_one(cfg):
    """With ``previous_response_id`` a request has only the new message."""

    def body(previous):
        content = {
            "model": "gpt-4.1",
            "instructions": "x" * 100_000,
            "input": "[TIP: allow=once] go",
        }
        content |= {"previous_response_id": previous}
        return run(json.dumps(content).encode(), cfg, model="gpt-4.1").kind

    assert [body(name) for name in ("a", "a", "b")] == ["forward_modified", "block", "replay"]


@pytest.mark.parametrize("tip", ["allow=once", "bypass", "allow=session"])
@pytest.mark.parametrize("field, kind", [("messages", "text"), ("input", "input_text")])
def test_a_directive_before_the_held_question_counts(cfg, tip, field, kind):
    """Also when the client puts a background block or a file behind the question."""
    big = {"role": "user", "content": [text("x" * 80_000, kind)]}
    for number, last in enumerate((text(REMINDER, kind), IMAGE)):
        session = f"s{number}"
        question = {"role": "user", "content": [text("Q", kind)]}
        assert run(wire(big, ANSWER, question, field=field), cfg, session).kind == "block"
        approved = {"role": "user", "content": [text(f"[TIP: {tip}] Q", kind), last]}
        outcome = run(wire(big, ANSWER, approved, field=field), cfg, session)
        assert (outcome.kind, outcome.body) == ("replay", wire(big, ANSWER, question, field=field))
        assert run(wire(big, ANSWER, question, field=field), cfg, f"{session}c").kind == "block"
        cancel = {"role": "user", "content": [text("[TIP: cancel] Q", kind), last]}
        assert run(wire(big, ANSWER, cancel, field=field), cfg, f"{session}c").kind == "cancel"


@pytest.mark.parametrize("tip", ["allow=once", "allow=15m", "allow=session"])
@pytest.mark.parametrize("first", [[], [REMINDER]])
@pytest.mark.parametrize("behind", [[], ["more"]])
def test_a_refused_directive_approves_no_text_that_comes_later(
    cfg, monkeypatch, tip, first, behind
):
    question = [*first, f"[TIP: {tip}] Q", *behind]
    cfg.session_block_cost_usd = 1.0
    with monkeypatch.context() as patch:
        patch.setattr(session_state, "session_cumulative_cost", lambda *a, **k: 50.0)
        for session in "st":
            assert run(wire(BIG, ANSWER, user(*question)), cfg, session).kind == "block"
    later(monkeypatch)  # The hold has expired.
    added = wire(BIG, ANSWER, user(*question[:-1], question[-1] + "\n", "next"))
    assert run(added, cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user(*question)), cfg, "t").kind == "forward_modified"


@pytest.mark.parametrize(
    "tip", ["max=1k_tokens", "bypass max=1k_tokens", "allow=15m max=1k_tokens"]
)
def test_a_message_behind_a_refused_limit_is_held_once(cfg, tip):
    cfg.default_context_window_percent = 20
    assert run(wire(BIG, ANSWER, user(f"[TIP: {tip}] Q")), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user(f"[TIP: {tip}] Q", "no")), cfg).kind == "cancel"
    merged = wire(BIG, ANSWER, user(f"[TIP: {tip}] Q", "no", "next"))
    first, again = run(merged, cfg), run(merged, cfg)
    assert (first.kind, again.kind) == ("block", "block")
    assert first.pending_id == again.pending_id


@pytest.mark.parametrize("tip", ["allow=once", "bypass", "allow=15m", "allow=session", "max=$900"])
@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_a_model_change_approves_no_text_that_comes_later(cfg, tip, first):
    """The provider failed, the user changed the model, and the client merged the next message."""
    other = "claude-sonnet-5-5"
    question = user(*first, f"[TIP: {tip}] Q")
    assert run(wire(BIG, ANSWER, question), cfg).kind == "forward_modified"
    added = wire(BIG, ANSWER, user(*first, f"[TIP: {tip}] Q\n", "next"), model=other)
    assert run(added, cfg, model=other).kind == "block"
    same = wire(BIG, ANSWER, question, model=other)
    assert run(same, cfg, "new", model=other).kind == "forward_modified"


def test_the_same_message_on_another_model_is_approved(cfg):
    other, question = "claude-sonnet-5-5", user("[TIP: allow=once] Q")
    for model in (MODEL, other):
        body = wire(BIG, ANSWER, question, model=model)
        assert run(body, cfg, model=model).kind == "forward_modified"


def test_a_used_directive_has_no_limit_for_the_tool_results_behind_it(cfg):
    cfg.default_context_window_percent = 50
    question = user("[TIP: allow=once max=30k_tokens] Q")
    assert run(wire(BIG, ANSWER, question), cfg).kind == "forward_modified"
    output = {"role": "tool", "tool_call_id": "1", "content": "x" * 120_000}
    outcome = run(wire(BIG, ANSWER, question, output), cfg)
    assert outcome.kind == "forward_modified" and outcome.tip_spent


@pytest.mark.parametrize("merged", [False, True])
def test_a_late_grant_is_made_once_for_its_message(cfg, monkeypatch, merged):
    """The directive approves a hold that has expired, and its message comes again later."""
    question, reply = user("Q"), user("[TIP: allow=15m] go")
    if merged:
        question, reply = user("Q\n"), None
    assert run(wire(BIG, ANSWER, question), cfg).kind == "block"
    body = (
        wire(BIG, ANSWER, question, reply)
        if reply
        else wire(BIG, ANSWER, user("Q\n", "[TIP: allow=15m] go"))
    )
    later(monkeypatch, 700)
    assert run(body, cfg).kind in ("forward", "forward_modified", "replay")
    later(monkeypatch, 5_000)
    assert run(body, cfg).kind in ("block", "reprompt")


def test_a_refused_directive_keeps_its_limit(cfg):
    """Text that comes later is not approved, but it also does not remove the limit."""
    cfg.default_context_window_percent = 20
    limit = "[TIP: allow=once max=1k_tokens] Q"
    assert run(wire(BIG, ANSWER, user(limit)), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user(limit, "no")), cfg).kind == "cancel"
    for texts in (["no", "next"], ["no", "next", "more"]):
        outcome = run(wire(BIG, ANSWER, user(limit, *texts)), cfg)
        assert outcome.kind in ("block", "reprompt")
    assert run(wire(BIG, ANSWER, user(limit, *texts, "yes")), cfg).kind == "replay"
    # Within the limit the text is evaluated as usual.
    wide = "[TIP: max=900k_tokens] Q"
    cfg.default_context_window_percent = 1
    assert run(wire(BIG, ANSWER, user("[TIP: estimate=on max=900k_tokens] Q")), cfg).kind == (
        "estimate"
    )
    merged = wire(BIG, ANSWER, user("[TIP: estimate=on max=900k_tokens] Q", "next"))
    assert run(merged, cfg).kind == "estimate"
    cfg.hard_block_cost_usd = 0.01
    assert run(wire(BIG, ANSWER, user(wide)), cfg, "w").kind == "hard_block"
    cfg.hard_block_cost_usd = 0
    outcome = run(wire(BIG, ANSWER, user(wide, "next")), cfg, "w")
    assert (outcome.kind, outcome.decision.reason) == (
        "block",
        "projected_exceeds_context_window_percent",
    )


@pytest.mark.parametrize("tip", ["max=1k_tokens", "allow=once max=1k_tokens", "bypass max=$0.01"])
@pytest.mark.parametrize("reply", ["next", "[TIP: reason=x] next"])
@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_a_refused_limit_counts_after_its_hold_has_expired(cfg, monkeypatch, tip, reply, first):
    cfg.default_context_window_percent = 20
    question = [*first, f"[TIP: {tip}] Q"]
    assert run(wire(BIG, ANSWER, user(*question)), cfg).kind == "block"
    later(monkeypatch, 700)
    added = wire(BIG, ANSWER, user(*question, reply))
    assert run(added, cfg).decision.reason == "projected_exceeds_tip_ceiling"
    assert run(added, cfg).kind in ("block", "reprompt")
    approved = run(wire(BIG, ANSWER, user(*question, reply, "yes")), cfg)
    assert approved.kind == "replay" and b"TIP" not in approved.body


@pytest.mark.parametrize(
    "reply, kind",
    [
        ("yes", "forward_modified"),
        ("no", "cancel"),
        ("[TIP: cancel]", "cancel"),
        ("[TIP: cancel] do this", "cancel"),
        ("[TIP: allow=once] do this", "forward_modified"),
        ("[TIP: max=900k_tokens] do this", "forward_modified"),
    ],
)
def test_an_answer_to_an_expired_hold_still_counts(cfg, monkeypatch, reply, kind):
    cfg.default_context_window_percent = 20
    question = "[TIP: max=1k_tokens] Q"
    assert run(wire(BIG, ANSWER, user(question)), cfg).kind == "block"
    later(monkeypatch, 700)
    outcome = run(wire(BIG, ANSWER, user(question, reply)), cfg)
    assert outcome.kind == kind
    if kind == "forward_modified":
        assert outcome.body is not None and b"[TIP:" not in outcome.body


@pytest.mark.parametrize("field", ["messages", "input"])
@pytest.mark.parametrize("elapsed", [0, 700], ids=["active", "expired"])
def test_no_records_one_cancel_for_the_original_hold(cfg, monkeypatch, elapsed, field):
    question = wire(BIG, ANSWER, user("question"), field=field)
    hold = run(question, cfg)
    assert hold.kind == "block" and hold.pending_id
    if elapsed:
        later(monkeypatch, elapsed)
    reply = run(wire(user("no"), field=field), cfg)
    assert (reply.kind, reply.http_status, reply.pending_id) == ("cancel", 200, hold.pending_id)
    audit.flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        [(status, projected)] = db.execute(
            "SELECT status, projected_tokens FROM pending_requests WHERE pending_id = ?",
            (hold.pending_id,),
        ).fetchall()
        assert status == "discarded" and projected > 0
        rows = db.execute(
            "SELECT session_id, decision, reason, pending_id, projected_tokens "
            "FROM spend_guard_audit WHERE event_type = 'cancel'"
        ).fetchall()
    assert rows == [("s", "cancel", "pending_intent_resolved:negative", hold.pending_id, projected)]


@pytest.mark.parametrize("field", ["messages", "input"])
@pytest.mark.parametrize("merged", [False, True], ids=["standalone", "merged-behind-question"])
def test_expired_hold_conflicting_allow_and_no_never_replays(cfg, monkeypatch, field, merged):
    """An expired hold receiving conflicting allow + negative cancels and never replays."""
    question = wire(BIG, ANSWER, user("question"), field=field)
    hold = run(question, cfg)
    assert hold.kind == "block" and hold.pending_id
    later(monkeypatch, 700)
    reply_body = (
        wire(BIG, ANSWER, user("question\n", "[TPK: allow=once] go\n", "no"), field=field)
        if merged
        else wire(user("[TPK: allow=once] no"), field=field)
    )
    reply = run(reply_body, cfg)
    assert (reply.kind, reply.http_status, reply.pending_id) == ("cancel", 200, hold.pending_id)
    assert reply.body is None
    audit.flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        [(status, projected)] = db.execute(
            "SELECT status, projected_tokens FROM pending_requests WHERE pending_id = ?",
            (hold.pending_id,),
        ).fetchall()
        assert status == "discarded" and projected > 0
        rows = db.execute(
            "SELECT session_id, decision, reason, pending_id, projected_tokens "
            "FROM spend_guard_audit WHERE event_type = 'cancel'"
        ).fetchall()
    assert rows == [("s", "cancel", "pending_intent_resolved:negative", hold.pending_id, projected)]


def test_no_after_expiry_revokes_session_approval(cfg, monkeypatch):
    """A negative reply cancelling an expired hold also revokes an active session grant."""
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective

    question = wire(BIG, ANSWER, user("question"))
    hold = run(question, cfg)
    assert hold.kind == "block" and hold.pending_id
    approvals = ContextApprovals(cfg.audit_db_path)
    approvals.create(
        scope_key("s", MODEL, {}),
        TIPDirective(allow_scope="session"),
        RiskEstimate(
            model=MODEL,
            current_context_tokens=0,
            request_tokens=0,
            projected_input_tokens=100,
            projected_output_tokens=0,
            projected_cost_usd=0.01,
            cache_hit_ratio=0.0,
            rates={},
        ),
        "grant-turn",
        session_scope_key=scope_key("s", "", {}),
    )
    assert approvals.active(scope_key("s", MODEL, {}))
    later(monkeypatch, 700)
    reply = run(wire(user("no")), cfg)
    assert (reply.kind, reply.http_status, reply.pending_id) == ("cancel", 200, hold.pending_id)
    assert not approvals.active(scope_key("s", MODEL, {}))


def test_expired_hold_standalone_allow_then_no_never_replays_expired_bytes(cfg, monkeypatch):
    """A new standalone message with allow+no after expiry never replays the expired hold."""
    question = wire(BIG, ANSWER, user("question"))
    hold = run(question, cfg)
    assert hold.kind == "block" and hold.pending_id
    later(monkeypatch, 700)
    reply = run(wire(user("[TPK: allow=once] go", "no")), cfg)
    assert reply.kind == "forward_modified"
    assert reply.body != question


def test_a_directive_with_a_limit_approves_no_text_after_its_hold_has_expired(cfg, monkeypatch):
    """The next request asks for a shorter answer, so it is within the limit."""
    question = "[TIP: allow=once max=$1] Q"

    def ask(limit, *texts):
        body = json.loads(wire(BIG, ANSWER, user(question, *texts)))
        return run(json.dumps({**body, "max_tokens": limit}).encode(), cfg)

    assert ask(100_000).decision.reason == "projected_exceeds_tip_ceiling"
    later(monkeypatch, 700)
    assert ask(10, "next").decision.reason == "projected_exceeds_context_window_percent"


@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_a_used_cancel_does_not_cancel_the_text_after_its_hold_has_expired(cfg, monkeypatch, first):
    question = [*first, "[TIP: cancel] Q"]
    assert run(wire(BIG, ANSWER, user(*question)), cfg).kind == "block"
    later(monkeypatch, 700)
    assert run(wire(BIG, ANSWER, user(*question, "next")), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user(*question, "next", "yes")), cfg).kind == "replay"


LIMITED = [
    (["[TIP: max=1k_tokens] Q", "[TIP: cancel] do this"], "block"),
    (["[TIP: allow=once max=$0.01] Q", "[TIP: cancel] do this"], "block"),
    ([REMINDER, "[TIP: bypass max=1k_tokens] Q", "go", "[TIP: cancel] do this"], "block"),
    (["[TIP: cancel max=1k_tokens] do this"], "block"),
    (["[TIP: max=900k_tokens] Q", "[TIP: cancel max=1k_tokens] do this"], "block"),
    (["[TIP: max=1k_tokens] Q", "[TIP: cancel max=900k_tokens] do this"], "forward_modified"),
    (["[TIP: max=900k_tokens] Q", "[TIP: cancel] do this"], "forward_modified"),
    (["[TIP: estimate=on] Q", "[TIP: cancel] do this"], "forward_modified"),
]


@pytest.mark.parametrize("texts, kind", LIMITED)
@pytest.mark.parametrize("field", ["messages", "input"])
def test_cancel_does_not_lift_a_limit(cfg, texts, kind, field):
    """Nothing is held, for example because the user changed the model."""
    cfg.default_context_window_percent = 20
    body = wire(BIG, ANSWER, user(*texts), field=field)
    outcome = run(body, cfg)
    assert outcome.kind == kind
    if kind == "block":
        assert outcome.decision.reason == "projected_exceeds_tip_ceiling"
        approved = wire(BIG, ANSWER, user(*texts, "yes"), field=field)
        assert run(approved, cfg).kind == "replay"


def test_the_note_in_a_reply_to_an_expired_hold_is_kept(cfg, monkeypatch):
    assert run(wire(BIG, ANSWER, user("Q")), cfg).kind == "block"
    later(monkeypatch, 700)
    outcome = run(wire(BIG, ANSWER, user("Q", '[TIP: reason="more"] next')), cfg)
    assert outcome.kind == "block"
    audit.flush_audit_queue()
    with sqlite3.connect(cfg.audit_db_path) as db:
        (tip,) = db.execute(
            "SELECT tip_directive_json FROM spend_guard_audit ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert json.loads(tip)["reason"] == "more"


def test_cancel_with_text_approves_nothing(cfg):
    for texts in (
        ["[TIP: cancel allow=once] Q"],
        ["[TIP: allow=once] Q", "[TIP: cancel bypass] go"],
    ):
        outcome = run(wire(BIG, ANSWER, user(*texts)), cfg, str(len(texts)))
        assert outcome.decision.reason == "projected_exceeds_context_window_percent"


def test_the_same_text_in_another_session_is_a_new_message(cfg):
    question = "[TIP: allow=once] Q"
    assert run(wire(BIG, ANSWER, user(question)), cfg, "a").kind == "forward_modified"
    merged = wire(BIG, ANSWER, user(question, "next"))
    assert run(merged, cfg, "b").kind == "forward_modified"
    assert run(merged, cfg, "a").kind == "block"


@pytest.mark.parametrize("tip", ["allow=once max=1k_tokens", "estimate=on allow=session"])
def test_a_directive_of_a_subagent_keeps_its_limit(cfg, tip):
    cfg.default_context_window_percent = 20
    body = wire(BIG, ANSWER, user(f"[TIP: {tip}] Q"))
    outcome = orchestrator.evaluate(body, MODEL, "s", {"x-claude-code-agent-id": "a"}, config=cfg)
    assert outcome.kind == ("estimate" if "estimate" in tip else "block")


def test_a_directive_in_another_conversation_is_a_new_one(cfg):
    def ask(name):
        body = {"model": MODEL, "conversation": name, "instructions": "x" * 80_000}
        return run(json.dumps({**body, "input": "[TIP: allow=once] go"}).encode(), cfg)

    assert [ask(name).kind for name in "aba"] == ["forward_modified", "forward_modified", "block"]


@pytest.mark.parametrize("tip", ["allow=once max=$900", "bypass", "allow=session"])
def test_each_run_of_a_script_without_a_session_is_a_new_message(cfg, tip):
    def night(number):
        data = {"type": "text", "media_type": "text/plain", "data": f"{number} " + "x" * 80_000}
        return wire(user(f"[TIP: {tip}] Review", {"type": "document", "source": data}))

    assert [run(night(n), cfg, "").kind for n in range(3)] == ["forward_modified"] * 3
    if tip != "allow=session":
        assert run(night(0), cfg, "").kind == "block"


@pytest.mark.parametrize("scope", ["15m", "session"])
@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_a_grant_is_made_once_for_its_message(cfg, monkeypatch, scope, first):
    directive = f"[TIP: allow={scope}] " + "x" * 80_000
    assert run(wire(user(*first, directive)), cfg).kind == "forward_modified"
    assert run(wire(user(*first, directive + "\n", "next")), cfg).kind == "forward_modified"
    other = wire(user("y" * 80_000))
    assert run(other, cfg).kind == "forward"
    later(monkeypatch, 600)
    assert run(wire(user(*first, directive)), cfg).kind == "forward_modified"
    later(monkeypatch, 400)  # 1,000 seconds after the first request
    kinds = {"session": ["forward", "forward_modified"], "15m": ["block", "reprompt"]}[scope]
    merged = wire(user(*first, directive + "\n", "next\n", "later"))
    assert [run(other, cfg).kind, run(merged, cfg).kind] == kinds


def test_the_message_of_an_expired_grant_asks(cfg, monkeypatch):
    body = wire(user("[TIP: allow=15m] " + "x" * 80_000))
    assert run(body, cfg).kind == "forward_modified"
    later(monkeypatch, 901)
    assert run(body, cfg).kind == "block"


def test_each_late_grant_is_saved(cfg, monkeypatch):
    for question in ("first", "second"):
        assert run(wire(BIG, ANSWER, user(question)), cfg).kind == "block"
        later(monkeypatch)
        reply = wire(BIG, ANSWER, user(question), user("[TIP: allow=session] yes"))
        assert run(reply, cfg).kind == "forward_modified"
        assert run(wire(user("y" * 80_000)), cfg).kind == "forward"
        assert run(wire(user("[TIP: cancel]")), cfg).kind == "cancel"


def test_a_grant_does_not_renew_a_one_request_directive(cfg):
    once = wire(BIG, ANSWER, user("[TIP: allow=once] go"))
    assert run(once, cfg).tip_spent is False
    assert run(wire(BIG, ANSWER, user("[TIP: allow=session] go")), cfg).tip_spent is False
    outcome = run(once, cfg)
    assert (outcome.kind, outcome.tip_spent) == ("forward_modified", True)


def test_the_text_behind_an_expired_directive_approves_nothing(cfg, monkeypatch):
    reply = wire(BIG, ANSWER, user("[TIP: allow=15m] go"))
    assert run(reply, cfg).kind == "forward_modified"
    later(monkeypatch, 901)
    held = wire(BIG, ANSWER, user("another question"))
    assert run(held, cfg).kind == "block"
    assert run(reply, cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user("another question\n", "yes")), cfg).body == held


def test_a_grant_does_not_get_its_dollars_again(cfg):
    from tokenpak.proxy.spend_guard.approvals import ContextApprovals

    def left():
        import sqlite3

        with sqlite3.connect(ContextApprovals(cfg.audit_db_path).path) as connection:
            return connection.execute("SELECT remaining_cost FROM context_approvals").fetchone()[0]

    body = wire(user("[TIP: allow=session max=$5] " + "x" * 80_000))
    assert run(body, cfg).kind == "forward_modified"
    assert run(wire(user("y" * 80_000)), cfg).kind == "forward"
    used = left()
    assert run(body, cfg).kind == "forward_modified"
    assert left() == used < 5


def test_a_message_behind_a_grant_has_only_the_grant(cfg):
    """The directive itself would also skip the durable rolling caps."""
    directive = "[TIP: allow=session] " + "x" * 80_000
    for turn in (1, 2):
        outcome = run(wire(user(REMINDER, directive)), cfg)
        assert (outcome.kind, outcome.tip_spent) == ("forward_modified", False)
    outcome = run(wire(user(REMINDER, directive + "\n", "next")), cfg)
    assert (outcome.kind, outcome.tip_spent) == ("forward_modified", True)


@pytest.mark.parametrize("first", [[], [REMINDER]])
def test_cancel_ends_a_grant_behind_its_own_directive(cfg, first):
    """After an error of the provider, the client merges it behind ``allow=session``."""
    blocks = [*first, "[TIP: allow=session] " + "x" * 80_000]
    assert run(wire(user(*blocks)), cfg).kind == "forward_modified"
    blocks = [*first, blocks[-1] + "\n", "[TIP: cancel] stop that"]
    outcome = run(wire(user(*blocks)), cfg)
    assert outcome.kind == "block"
    assert run(wire(user(*blocks, "next")), cfg).kind == "reprompt"
    assert run(wire(user(*blocks, "next\n", "no")), cfg).kind == "cancel"
    assert run(wire(user("y" * 80_000)), cfg).kind == "block"


@pytest.mark.parametrize("before", [[], [REMINDER], ["question\n"]])
@pytest.mark.parametrize("behind", ["", " ", "\n" + REMINDER])
def test_cancel_alone_without_a_hold_sends_nothing(cfg, before, behind):
    """Nothing is left to send, and providers refuse an empty text."""
    for body in (wire(BIG, ANSWER, user(*before, "[TIP: cancel]" + behind)),) * 2:
        outcome = run(body, cfg)
        assert (outcome.kind, outcome.pending_id) == ("cancel", None)
        details = json.loads(outcome.response_body)["spend_guard"]
        assert "holds no request" in details["message"] and details["pending_id"] is None
    assert run(wire(BIG, ANSWER, user("Q")), cfg).kind == "block"
    outcome = run(body, cfg)
    assert (
        "cancelled the held request" in json.loads(outcome.response_body)["spend_guard"]["message"]
    )


@pytest.mark.parametrize("before", [[], [REMINDER], ["question\n"]])
@pytest.mark.parametrize("agent", [False, True])
def test_cancel_without_a_hold_does_not_skip_the_guard(cfg, before, agent):
    headers = {"X-Claude-Code-Agent-Id": "a1"} if agent else {}

    def evaluate(size):
        body = wire(user(*before, "[TIP: cancel] " + "x" * size))
        return orchestrator.evaluate(body, MODEL, "s", headers, config=cfg)

    small = evaluate(10)
    assert (small.kind, small.tip_spent) == ("forward_modified", True)
    assert json.loads(small.body)["messages"] == [user(*before, "x" * 10)]
    cfg.default_context_window_percent = 0
    cfg.hard_block_cost_usd = 0.01
    assert evaluate(80_000).kind == "hard_block"
    cfg.hard_block_cost_usd = 0
    cfg.default_context_window_percent = 1
    assert evaluate(80_000).kind == "block"


@pytest.mark.parametrize("agent", [[], [REMINDER], ["Q\n"]])
def test_a_held_message_with_cancel_does_not_cancel_itself(cfg, agent):
    message = [*agent, "[TIP: cancel] do it"]
    assert run(wire(BIG, ANSWER, user(*message)), cfg).kind == "block"
    for body in (message, [*message, REMINDER]):
        assert run(wire(BIG, ANSWER, user(*body)), cfg).kind in ("block", "reprompt")
    assert run(wire(BIG, ANSWER, user(*message), ANSWER, user("yes")), cfg).kind == "replay"
    assert run(wire(BIG, ANSWER, user("Q")), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user("Q"), user("[TIP: cancel]")), cfg).kind == "cancel"


@pytest.mark.parametrize("tip", ["allow=once", "bypass", "allow=15m", "allow=session", "max=$900"])
@pytest.mark.parametrize("behind", [[], [" go"]])
def test_a_refused_message_does_not_approve_itself(cfg, monkeypatch, tip, behind):
    """A merged directive came when nothing was held. So the guard asked about all of it."""
    directive = f"[TIP: {tip}]" + "".join(behind)
    assert run(wire(BIG, ANSWER, user("Q")), cfg).kind == "block"
    assert run(wire(BIG, ANSWER, user("Q\n", "yes")), cfg).kind == "replay"  # the provider fails
    refused = wire(BIG, ANSWER, user("Q\n", "yes\n", directive))
    assert run(refused, cfg).kind == "block"
    noted = wire(BIG, ANSWER, user("Q\n", "yes\n", directive + "\n", REMINDER))
    assert [run(body, cfg).kind for body in (refused, noted, refused)] == ["block"] * 3
    later(monkeypatch, 60)
    assert run(refused, cfg).kind == "block"
    later(monkeypatch)
    assert [run(body, cfg).kind for body in (refused, noted)] == ["block"] * 2
    again = [directive + "\n", "[TIP: allow=once]"]
    assert run(wire(BIG, ANSWER, user("Q\n", "yes\n", *again)), cfg).kind == "replay"


def test_a_refused_message_behind_a_used_directive_does_not_approve_itself(cfg):
    first, second = "[TIP: allow=once]", "[TIP: bypass]"
    assert run(wire(BIG, ANSWER, user(REMINDER, first)), cfg).kind == "forward_modified"
    for _ in range(3):
        assert run(wire(BIG, ANSWER, user(REMINDER, first, second)), cfg).kind == "block"


@pytest.mark.parametrize("reply", [[user("Q"), user("yes")], [user("Q\n", "yes")]])
def test_the_same_reply_to_a_new_hold_counts(cfg, monkeypatch, reply):
    """A client can forget a failed exchange. Then each request looks like an earlier one."""
    question, reply = wire(BIG, ANSWER, user("Q")), wire(BIG, ANSWER, *reply)
    assert [run(body, cfg).kind for body in (question, reply)] == ["block", "replay"]
    assert run(reply, cfg).kind == "block"  # sent again after an error
    assert run(wire(BIG, ANSWER, user("no")), cfg).kind == "cancel"
    later(monkeypatch, 60)
    assert [run(body, cfg).kind for body in (question, reply)] == ["block", "replay"]


def test_a_record_that_cannot_be_written_keeps_the_request_refused(cfg, monkeypatch):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(orchestrator.ContextApprovals, "remember_reply", fail)
    outcome = run(wire(BIG, ANSWER, user("Q")), cfg)
    assert (outcome.kind, outcome.pending_id) == ("block", None)


AGENT = {"X-Claude-Code-Agent-Id": "a1"}


@pytest.mark.parametrize(
    "tip", ["allow=once", "allow=15m", "allow=session", "bypass=on", "max=$900"]
)
def test_a_subagent_cannot_approve_its_own_request(cfg, tip):
    """A model writes the first message of a subagent."""
    body = wire(user(REMINDER, f"[TIP: {tip}] " + "x" * 80_000))
    outcome = orchestrator.evaluate(body, MODEL, "s", AGENT, config=cfg)
    assert outcome.kind == "block"
    nobody = {"X-Claude-Code-Agent-Id": " "}
    assert orchestrator.evaluate(body, MODEL, "main", nobody, config=cfg).kind == "forward_modified"
    small = wire(user(REMINDER, f"[TIP: {tip}] task"))
    outcome = orchestrator.evaluate(small, MODEL, "other", AGENT, config=cfg)
    assert (outcome.kind, outcome.tip_spent) == ("forward_modified", True)
    assert b"TIP" not in outcome.body
    assert run(wire(user(REMINDER, "y" * 80_000)), cfg, session="other").kind == "block"


def test_a_subagent_cannot_release_a_held_request(cfg):
    held = wire(BIG, ANSWER, user("question"))
    assert run(held, cfg).kind == "block"
    for reply in ("continue", "[TIP: allow=once] go", "stop"):
        body = wire(user(REMINDER, reply))
        outcome = orchestrator.evaluate(body, MODEL, "s", AGENT, config=cfg)
        assert outcome.kind in ("forward", "forward_modified")
        assert b"question" not in outcome.body
    assert run(wire(BIG, ANSWER, user("question\n", "yes")), cfg).body == held


def test_another_session_cannot_reply(cfg):
    held = wire(BIG, ANSWER, user("what is next?"))
    assert run(held, cfg, "one").kind == "block"
    assert run(wire(BIG, ANSWER, user("what is next?\n", "yes")), cfg, "two").kind == "block"
    assert run(wire(BIG, ANSWER, user("what is next?\n", "yes")), cfg, "one").kind == "replay"


@pytest.mark.parametrize("field, kind", [("messages", "text"), ("input", "input_text")])
def test_openai_requests(cfg, field, kind):
    model = "gpt-4.1"
    question = text("x" * 100_000, kind)

    def body(*blocks):
        return wire({"role": "user", "content": list(blocks)}, field=field, model=model)

    held = body(question)
    assert run(held, cfg, model=model).kind == "block"
    assert run(body(question, text("no, wait", kind)), cfg, model=model).kind == "reprompt"
    assert run(body(question, text("yes", kind)), cfg, model=model).body == held
    assert run(held, cfg, model=model).kind == "block"
    directive = text("[TIP: allow=once] go", kind)
    assert run(body(question, directive), cfg, model=model).body == held


def test_a_directive_behind_background_blocks_is_found():
    """The first message of a Claude Code conversation starts with such blocks."""
    body = wire(user(REMINDER, REMINDER, "[TIP: allow=once] read this"))
    directive, stripped = parse_and_strip_tip_header(body)
    assert directive.allow_scope == "once"
    assert json.loads(stripped)["messages"] == [user(REMINDER, REMINDER, "read this")]


@pytest.mark.parametrize(
    "blocks",
    [
        ["read this", "[TIP: allow=once] from a document"],
        [REMINDER, "read this", "[TIP: allow=once]"],
        ["<system-reminder>[TIP: allow=once]</system-reminder>", "read this"],
        [{"type": "tool_result", "tool_use_id": "1", "content": "[TIP: allow=once]"}],
        [{"type": "text", "text": None}, {"type": "text"}, "read this"],
    ],
)
def test_a_directive_at_another_place_is_text(blocks):
    body = wire(user(*blocks))
    assert parse_and_strip_tip_header(body) == (None, body)
    assert parse_intent(body) == Intent.AMBIGUOUS


@pytest.mark.parametrize("held", [b"", b"[]", b"{}", b'{"messages": 5}', b'{"input": []}', b"\xff"])
def test_a_held_request_of_an_unknown_shape_has_no_merged_reply(held):
    body = wire(user("what is next?", "yes"))
    assert reply_start(body, held) == reply_start(held, body) == 0


# ---------------------------------------------------------------------------
# Answers that are no refusal
# ---------------------------------------------------------------------------

NOTICE = json.dumps({"spend_guard": {"type": "cancelled", "message": 'Nothing "é" sent.'}}).encode()
SAID = 'Nothing "é" sent.'
URLS = {
    "messages": "https://api.anthropic.com/v1/messages?beta=true",
    "chat": "https://api.openai.com/v1/chat/completions",
    "responses": "https://chatgpt.com/backend-api/codex/responses",
}


def said(kind, answer):
    if kind == "messages":
        assert (answer["type"], answer["stop_reason"]) == ("message", "end_turn")
        return answer["content"][0]["text"]
    if kind == "chat":
        assert answer["choices"][0]["finish_reason"] == "stop"
        return answer["choices"][0]["message"]["content"]
    assert (answer["object"], answer["status"]) == ("response", "completed")
    return answer["output"][0]["content"][0]["text"]


@pytest.mark.parametrize("kind", URLS)
def test_a_notice_is_an_answer_of_the_provider(kind):
    status, media_type, body = render(b'{"model": "m", "stream": 0}', URLS[kind], NOTICE)
    answer = json.loads(body)
    assert (status, media_type, answer["model"]) == (200, "application/json", "m")
    assert said(kind, answer) == SAID
    assert answer["spend_guard"]["type"] == "cancelled"


@pytest.mark.parametrize("kind", URLS)
def test_a_notice_is_a_complete_stream(kind):
    status, media_type, body = render(b'{"model": "m", "stream": true}', URLS[kind], NOTICE)
    assert (status, media_type) == (200, "text/event-stream")
    events = list(iter_sse_events(body))
    if kind == "messages":
        assert [event["type"] for event in events] == [
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
        assert events[2]["delta"]["text"] == SAID
        names = [line[7:] for line in body.decode().splitlines() if line.startswith("event: ")]
        assert names == [event["type"] for event in events]
    elif kind == "chat":
        assert usage_anchor.stream_finished(body)
        assert "".join(e["choices"][0]["delta"].get("content", "") for e in events) == SAID
    else:
        assert [event["sequence_number"] for event in events] == list(range(len(events)))
        assert events[0]["type"] == "response.created"
        assert events[-1]["type"] == "response.completed"
        assert said(kind, events[-1]["response"]) == SAID
        assert [e["delta"] for e in events if e["type"] == "response.output_text.delta"] == [SAID]


def test_a_responses_answer_names_the_tools_of_the_request():
    tools = [{"type": "function", "name": "read"}]
    request = {"model": "m", "tools": tools, "tool_choice": "none", "parallel_tool_calls": False}
    for body, expected in (
        (request, (tools, "none", False)),
        ({"model": "m", "tools": None}, ([], "auto", True)),
    ):
        answer = json.loads(render(json.dumps(body).encode(), URLS["responses"], NOTICE)[2])
        found = (answer["tools"], answer["tool_choice"], answer["parallel_tool_calls"])
        assert found == expected


@pytest.mark.parametrize("wanted", [True, False])
def test_a_chat_stream_reports_usage_only_when_asked(wanted):
    body = {"model": "m", "stream": True, "stream_options": {"include_usage": wanted}}
    _, _, answer = render(json.dumps(body).encode(), URLS["chat"], NOTICE)
    assert any(event.get("usage") for event in iter_sse_events(answer)) == wanted


@pytest.mark.parametrize(
    "request_body, url",
    [
        (b"{}", "https://generativelanguage.googleapis.com/v1beta/models/m:embedContent"),
        (b"not json", URLS["messages"]),
        (b"[]", URLS["messages"]),
        (b"{}", ""),
    ],
)
def test_a_notice_for_an_unknown_format_is_an_error(request_body, url):
    status, media_type, body = render(request_body, url, NOTICE)
    assert (status, media_type) == (402, "application/json")
    assert json.loads(body)["error"]["message"] == SAID
