"""The provider gets no directive of the newest user turn, in no text, form or place."""

from __future__ import annotations

import json
import time

import pytest

from tokenpak.proxy.tokenpak_guard import evaluate, usage_anchor
from tokenpak.proxy.tokenpak_guard._transition import read_turn, strip_directives, strip_turn

from .test_framed_replies import QUEUED, cfg  # noqa: F401
from .test_limits_since_the_question import APIS, BIG, Client
from .test_reroute_limit_precedence import _isolated, _request, _wrap_evaluate, rig  # noqa: F401

ALLOW, LIMIT, NOTE = "[TPK: allow=once]", '[TPK: max=$5 reason="private"]', "[TIP: reason=private]"
FRONT = "<system-reminder>Today is Sunday.</system-reminder>"
#: The texts of each message of the turn, and what the provider gets.
TURNS = {
    "two in a text": ([[f"{ALLOW} {LIMIT} Sum."]], [["Sum."]]),
    "a note behind an approval": ([[f"{ALLOW} {NOTE} Sum."]], [["Sum."]]),
    "a note behind a skip": ([[f"[TPK: reroute=skip] {NOTE} Sum."]], [["Sum."]]),
    "three in a text": ([[f"{LIMIT}\n{ALLOW}{NOTE} Sum."]], [["Sum."]]),
    "two in the first text": ([[f"{ALLOW} {LIMIT} Sum.", "Short."]], [["Sum.", "Short."]]),
    "one in each text": ([[f"{ALLOW} Sum.", f"{NOTE} Short."]], [["Sum.", "Short."]]),
    "two in each text": (
        [[f"{ALLOW} {NOTE} Sum.", f"{NOTE} {NOTE} Short."]],
        [["Sum.", "Short."]],
    ),
    "only in the last text": ([["Sum.", f"{NOTE} Short."]], [["Sum.", "Short."]]),
    "in the middle": ([["Sum.", f"{NOTE} All.", "Short."]], [["Sum.", "All.", "Short."]]),
    "behind background text": ([[f"{FRONT}\n{ALLOW} {NOTE} Sum."]], [[f"{FRONT}\nSum."]]),
    "in own messages": ([[f"{ALLOW} {NOTE} Sum."], [f"{NOTE} Short."]], [["Sum."], ["Short."]]),
    "alone in front": ([[f"{ALLOW} {NOTE}", "Sum."]], [["Sum."]]),
    "alone behind": ([["Sum.", f"{ALLOW} {NOTE}"]], [["Sum."]]),
    "alone in own messages": ([[NOTE], ["Sum."], [LIMIT]], [["Sum."]]),
    "in a sentence": ([[f"{NOTE} Explain {ALLOW}."]], [[f"Explain {ALLOW}."]]),
    "nothing else": ([[NOTE]], [[""]]),
}
HISTORY = [("user", ("Hello.",)), ("assistant", ("Hi.",))]


@pytest.fixture(params=APIS)
def client(request, cfg):  # noqa: F811
    return Client(cfg, request.param)


def turns(client, messages):
    return client.body([*HISTORY, *(("user", texts) for texts in messages)])


@pytest.mark.parametrize("name", TURNS)
def test_no_directive_goes_out(client, name):
    said, left = TURNS[name]
    outcome = evaluate(turns(client, said), client.model, "s", {}, config=client.cfg)
    assert outcome.body == turns(client, left)
    assert strip_directives(outcome.body) is outcome.body or name == "in a sentence"


@pytest.mark.parametrize("content", ["string", "input"])
@pytest.mark.parametrize("name", [n for n, (said, _) in TURNS.items() if len(said[0]) == 1])
def test_a_text_without_blocks(cfg, name, content):  # noqa: F811
    said, left = TURNS[name]
    if content == "input" and len(said) > 1:
        pytest.skip("a request with one text has one message")

    def body(messages):
        if content == "input":
            return json.dumps({"model": "gpt-6.3-astra", "input": messages[0][0]}).encode()
        history = [{"role": "user", "content": texts[0]} for texts in messages]
        return json.dumps({"model": "gpt-6.3-astra", "messages": history}).encode()

    outcome = evaluate(body(said), "gpt-6.3-astra", "s", {}, config=cfg)
    assert outcome.body == body(left)


@pytest.mark.parametrize("reply", ["yes", f"{ALLOW} {NOTE}"])
@pytest.mark.parametrize("late", [False, True], ids=["open", "expired"])
def test_a_held_request_goes_out_without_them(client, monkeypatch, reply, late):
    """Also in a late approval, where the client sends the question again."""
    held = client.send(
        [*HISTORY, ("user", (f"[TPK: reroute=skip] {NOTE} {BIG}", f"{NOTE} Short."))]
    )
    assert held.kind == "block"
    if late:
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 700)
    texts = (f"[TPK: reroute=skip] {NOTE} {BIG}", f"{NOTE} Short.", reply)
    outcome = client.send([*HISTORY, ("user", texts)])
    left = (BIG, "Short.", reply) if late and reply == "yes" else (BIG, "Short.")
    assert outcome.body == client.body([*HISTORY, ("user", left)])


def test_the_words_of_a_client_around_a_text_keep_their_place(cfg):  # noqa: F811
    """A note in a message that came while the agent worked counts for nothing and goes away."""

    def body(text):
        content = [
            {"type": "tool_result", "tool_use_id": "a", "content": "output"},
            {"type": "text", "text": QUEUED % text},
        ]
        return json.dumps({"messages": [{"role": "user", "content": content}]}).encode()

    said = body(f"{NOTE} {LIMIT} Go on.")
    outcome = evaluate(said, "claude-opus-5-5", "s", {}, config=cfg)
    assert outcome.body == body("Go on.")


def test_a_gemini_request_with_one_object_for_a_list(cfg):  # noqa: F811
    def body(*texts):
        parts = [{"text": text} for text in texts]
        return json.dumps({"contents": {"role": "user", "parts": parts}}).encode()

    said = body(NOTE, "Sum.", f"{NOTE} {NOTE}")
    assert strip_turn(said, read_turn(said)) == body("Sum.")


@pytest.mark.parametrize("spelled", ["{} {} Sum.", FRONT + "\n{} {} Sum."])
def test_the_next_request_continues_the_measured_one(cfg, spelled):  # noqa: F811
    """The client sends the directives again in its history. The measured input still counts."""
    client = Client(cfg)
    first = [("user", (spelled.format("[TPK: reroute=skip]", NOTE),))]
    sent = client.send(first).body
    assert sent is not None and b"private" not in sent
    usage_anchor.record_completed(
        sent,
        client.model,
        "s",
        {"input_tokens": 1_234, "output_tokens": 5},
        provider="anthropic",
        started_at=time.time(),
    )
    following = client.body([*first, ("assistant", ("Done.",)), ("user", ("More.",))])
    found = usage_anchor.project(following, client.model, "s")
    assert found is not None and found.counted_tokens == 1_234


@pytest.mark.parametrize("guard", ["on", "off", "wrapped"])
def test_the_proxy_sends_none_of_them(rig, monkeypatch, guard):  # noqa: F811
    """Session Reroute takes the directives out when TokenPakGuard did not do it."""
    if guard == "wrapped":
        _wrap_evaluate(monkeypatch)
    if guard == "off":
        monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    r = rig()
    assert r.post(_request(f"[TPK: reroute=skip] {NOTE} Go on.")).status_code == 200
    assert [json.loads(sent) for sent in r.sent] == [_request("Go on.")]
