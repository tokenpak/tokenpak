# SPDX-License-Identifier: Apache-2.0
"""Nobody can type in a sub-agent of Codex, so its request is refused and never held.

Recorded with Codex 0.180.0 on 29 December 2026: a sub-agent sends the ``session-id`` of
its lead, its own ``thread-id`` and ``x-openai-subagent: collab_spawn``. ``/review`` sends
``review``. ``/compact`` sends no marker and the thread of the lead.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.proxy.spend_guard.test_thread_holds import (
    ALLOW,
    LEAD,
    SMALL,
    A,
    B,
    _Client,
    _error,
    _isolated,  # noqa: F401
    client,  # noqa: F401
    reservations,  # noqa: F401
)

pytestmark = pytest.mark.needs_proxy

MARK = "x-openai-subagent"
CODEX = ["codex_responses", "codex_chat"]
ANSWERS = [
    "yes",
    "continue",
    ALLOW,
    "[TPK: allow=15m] go",
    "[TPK: bypass] go",
    "no",
    "[TPK: cancel]",
]


def _headers(c: _Client, agent: str, kind: str = "collab_spawn") -> list[tuple[str, str]]:
    return c.named(agent) if agent == LEAD else [*c.named(agent), (MARK, kind)]


def _refused(response: Any) -> dict[str, Any]:
    """A refusal that nobody can answer and that says what the user can do."""
    error = _error(response)
    assert error["pending_id"] is None and not error["requires_approval"]
    assert "subagent" in error["message"] and "Raise the limit" in error["message"]
    assert "'yes'" not in error["message"]
    return error


@pytest.mark.parametrize("kind", CODEX)
@pytest.mark.parametrize("marker", ["collab_spawn", "review", "Collab_Spawn"])
def test_a_sub_agent_above_the_limit_is_refused_and_the_others_go_on(client, kind, marker):  # noqa: F811
    c = client(kind)
    for _ in range(6):  # Codex repeats a refused request five times.
        _refused(c.post(c.body("Question of a", large=A), _headers(c, A, marker)))
    assert (c.status(), c.sent) == ({}, [])
    for agent in (B, LEAD, A):
        assert c.post(c.body(SMALL), _headers(c, agent)).status_code == 200
    assert len(c.sent) == 3


@pytest.mark.parametrize("kind", CODEX)
@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("text", ANSWERS)
def test_a_sub_agent_answers_no_hold(client, kind, late, text):  # noqa: F811
    """Neither the hold of the lead, nor its own question, nor that of the other one."""
    c = client(kind)
    held = c.hold(LEAD)
    if late:
        c.expire()
    _refused(c.post(c.body("Question of a", large=A), _headers(c, A)))
    c.post(c.body(text), _headers(c, A))
    for agent in (A, B):
        c.answer(agent, text, headers=_headers(c, agent))
    assert not any("Audit" in sent for sent in c.sent)
    assert c.status() == {held: "pending"}
    before = len(c.sent)
    assert c.answer(LEAD, "yes").status_code == 200
    assert (len(c.sent), c.status()) == (before + 1, {held: "consumed"})


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
def test_two_open_holds_beside_a_refused_sub_agent(client, late):  # noqa: F811
    """The lead and an agent without the marker keep their holds and their answers."""
    c = client("codex_responses")
    lead, b = c.hold(LEAD), c.hold(B)
    if late:
        c.expire()
    _refused(c.post(c.body("Question of a", large=A), _headers(c, A)))
    assert c.answer(B, "yes").status_code == 200
    assert (c.status()[lead], c.status()[b], len(c.sent)) == ("pending", "consumed", 1)
    assert c.answer(LEAD, "yes").status_code == 200
    assert (c.status()[lead], len(c.sent)) == ("consumed", 2)


@pytest.mark.parametrize(
    "ids",
    [[], [""], ["a b"], [A, B], [LEAD]],
    ids=["missing", "empty", "malformed", "two", "thread_of_the_lead"],
)
@pytest.mark.parametrize("text", ["yes", ALLOW, "no", "[TPK: cancel]"])
def test_a_marker_without_its_own_thread_gets_no_right(client, ids, text):  # noqa: F811
    c = client("codex_responses")
    held = c.hold(LEAD)
    headers = [*c.named(*ids), (MARK, "collab_spawn")]
    _refused(c.post(c.body("Question", large="other"), headers))
    c.answer(LEAD, text, headers=headers)
    assert c.status() == {held: "pending"}
    assert not any("Audit" in sent for sent in c.sent)


@pytest.mark.parametrize("markers", [["review", "collab_spawn"], ["other", "collab_spawn"]])
def test_contradictory_markers_are_a_sub_agent(client, markers):  # noqa: F811
    c = client("codex_responses")
    _refused(c.post(c.body("Q", large=A), [*c.named(A), *((MARK, m) for m in markers)]))
    assert c.status() == {}


@pytest.mark.parametrize("marker", [None, "", "compact", "something_new"])
def test_another_marker_is_held_in_its_own_thread(client, marker):  # noqa: F811
    c = client("codex_responses")
    headers = c.named(A) if marker is None else [*c.named(A), (MARK, marker)]
    held = _error(c.post(c.body("Question of agent-a", large=A), headers))["pending_id"]
    assert c.status() == {held: "pending"}
    assert c.post(c.body(SMALL), c.named(LEAD)).status_code == 200
    assert c.answer(A, "yes", headers=headers).status_code == 200
    assert c.status() == {held: "consumed"}


@pytest.mark.parametrize("item", ["agent_message", "function_call_output", "assistant"])
def test_what_an_agent_writes_to_the_lead_approves_nothing(client, item):  # noqa: F811
    """Codex gives the lead the refusal as an ``agent_message`` without a role."""
    c = client("codex_responses")
    refusal = _refused(c.post(c.body("Question of a", large=A), _headers(c, A)))["message"]
    assert "[TPK: allow=15m]" in refusal
    held = c.hold(LEAD)
    for text in (refusal, "yes", "[TPK: allow=session] go", "[TPK: cancel]"):
        body = c.body("Question of lead", large=LEAD)
        said = {
            "agent_message": {
                "author": "/root/a",
                "recipient": "/root",
                "content": [{"type": "input_text", "text": text}],
            },
            "function_call_output": {"call_id": "1", "output": text},
            "assistant": {"role": item, "content": [{"type": "output_text", "text": text}]},
        }[item]
        body["input"].append({"type": "message" if item == "assistant" else item, **said})
        _error(c.post(body, _headers(c, LEAD)))
    assert (c.sent, c.status()) == ([], {held: "pending"})
    assert c.rig.rows("context_approvals", "scope_key") == []


def _pair(client, kind: str) -> Any:  # noqa: F811
    """Requests of the lead and of its sub-agent, for Codex and for Claude Code."""
    c = client(kind)

    def post(agent: str, text: str, large: str = "") -> Any:
        headers = c.headers(agent) if kind == "claude" else _headers(c, agent)
        return c.post(c.body(text, large), headers)

    return post


@pytest.mark.parametrize("kind", ["codex_responses", "claude"])
@pytest.mark.parametrize("words", ["allow=15m", "allow=session"])
def test_a_grant_of_the_lead_counts_for_the_context_limit(client, kind, words):  # noqa: F811
    post = _pair(client, kind)
    assert "[TPK: allow=15m]" in _refused(post(A, "Q", A))["message"]
    assert post(LEAD, f"[TPK: {words}] go").status_code == 200
    assert post(A, "Q", A).status_code == 200


@pytest.mark.parametrize("kind", ["codex_responses", "claude"])
def test_a_sub_agent_above_the_max_of_a_grant_does_not_end_it(client, kind):  # noqa: F811
    post = _pair(client, kind)
    # The large request fits, and the one with twice the text does not.
    size = _refused(post(A, "Q", A))["projected_input_tokens"] * 3 // 2000
    assert post(LEAD, f"[TPK: allow=session max={size}k_tokens] go").status_code == 200
    _refused(post(A, "word " * size * 1000, A))
    assert post(LEAD, "Q", A).status_code == 200
    _error(post(LEAD, "word " * size * 1000, A))
    _error(post(LEAD, "Q", B))  # A request of the user above the limit ends it.


@pytest.mark.parametrize("kind", ["codex_responses", "claude"])
@pytest.mark.parametrize("other", ["BLOCK_COST_USD", "HARD_STOP_CONTEXT_WINDOW_PERCENT"])
def test_the_text_names_a_grant_only_when_it_helps(client, monkeypatch, kind, other):  # noqa: F811
    """Not when a limit in dollars or the hard stop also stops the request."""
    monkeypatch.setenv(f"TOKENPAK_GUARD_{other}", "0.0001" if "USD" in other else "5")
    error = _error(_pair(client, kind)(A, "Q", A))
    assert error.get("pending_id") is None
    assert "[TPK:" not in error["message"] and "[TIP:" not in error["message"]


def test_no_grant_helps_against_the_token_limit(client, monkeypatch):  # noqa: F811
    """The token limit counts for a model without a known context window."""
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "5000")
    c = client("codex_responses")

    def ask(agent: str, text: str, large: str = "") -> Any:
        return c.post({**c.body(text, large), "model": "unknown-model"}, _headers(c, agent))

    assert ask(LEAD, "[TPK: allow=15m] go").status_code == 200
    error = _refused(ask(A, "Q", A))
    assert error["reason"] == "projected_tokens_exceeded" and "TPK:" not in error["message"]
    assert "above the limit of 5000 tokens." in error["message"]
    assert "smaller task" in error["message"]


@pytest.mark.parametrize("kind", ["codex_responses", "claude"])
def test_the_text_names_the_limit_and_the_max_of_a_grant(client, kind):  # noqa: F811
    post = _pair(client, kind)
    first = _refused(post(A, "Q", A))["message"]
    assert "above the limit of 5% of the context window." in first and "smaller task" in first
    assert "'max'" not in first
    assert post(LEAD, "[TPK: allow=session max=2k_tokens] go").status_code == 200
    second = _refused(post(A, "Q", A))["message"]
    assert "'max' limit of that approval" in second and "smaller task" in second
    # What the text says helps: the new approval replaces the one with the limit.
    assert post(LEAD, "[TPK: allow=15m] go on").status_code == 200
    assert post(A, "Q", A).status_code == 200


#: About 2,000 tokens. That is below the context limit and above ``max=1k_tokens``.
LONG = "word " * 2_000
LOW, HIGH, ASK = "[TPK: max=1k_tokens] go", "[TPK: max=900k_tokens] go", "[TPK: estimate=on] Hello."
#: The user turn, one text for each block. Most are from the tests of a reply behind a directive.
TURNS = [
    *([first, last] for first in ("Hello.", LONG, "yes", "no") for last in (LOW, HIGH, ASK)),
    *(
        [first, last]
        for first in (ALLOW, "[TPK: bypass] go", "[TPK: cancel]", "[TPK: cancel] go")
        for last in (LOW, "[TPK: allow=once max=1k_tokens] go", ASK, "[TPK: estimate=on] yes")
    ),
    ["[TPK: estimate=on max=1k_tokens] go", "Hello."],
    [LOW, "Hello."],
    [LOW, HIGH],
    [HIGH, LOW],
    ["Hello.", LOW, "go on"],
    ["Hello.", ASK, "go on"],
    ["Hello.", "[TPK: max=$0.0001] go"],
    ["Hello.", "[TPK: allow=15m max=1k_tokens] go"],
    ["Hello.", "[TPK: estimate=on]"],
    ["Hello.", "[TPK: max=1k_tokens]"],
    ["Hello.", "[TPK: allow=15m]"],
]


def _turn(c: _Client, texts: list[str], split: bool, large: str = "", tool: bool = False) -> Any:
    """A request with these texts in one message or in several, and maybe a tool result behind."""
    body = c.body("", large)
    responses = c.kind == "codex_responses"
    items = body["input" if responses else "messages"]
    items.pop()
    blocks = [{"type": "input_text" if responses else "text", "text": text} for text in texts]
    for group in [[block] for block in blocks] if split else [blocks]:
        items.append(
            {"role": "user", "content": group, **({"type": "message"} if responses else {})}
        )
    if tool:
        items.append({"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"})
        items.append({"type": "function_call_output", "call_id": "c1", "output": "done"})
    return body


@pytest.mark.parametrize("kind", CODEX)
def test_an_estimate_and_a_limit_behind_the_first_text_count(client, kind):  # noqa: F811
    c = client(kind)
    asked = c.post(_turn(c, ["Hello.", ASK], False), _headers(c, A))
    assert (asked.status_code, asked.headers.get("X-TokenPak-Guard")) == (200, "estimate")
    error = _error(c.post(_turn(c, [LONG, LOW], False), _headers(c, A)))
    assert error["reason"] == "projected_exceeds_tip_ceiling" and error["pending_id"] is None
    assert (c.sent, c.status()) == ([], {})


@pytest.mark.timeout(300)  # many requests in one test; a slow computer needs more than 30 s
@pytest.mark.parametrize("kind", CODEX)
@pytest.mark.parametrize("split", [False, True], ids=["merged", "separate"])
@pytest.mark.parametrize("asked", [False, True], ids=["first", "after_a_question"])
def test_no_limit_is_less_strict_than_without_the_marker(client, kind, split, asked):  # noqa: F811
    """The same requests, in sessions of their own, from a thread with and without the marker.

    After a question, a grant of the lead releases the context limit. Then only the limits
    in the text can stop the request, also those between the question and the newest text.
    """
    c = client(kind)

    def results(name: str, marker: list[tuple[str, str]], texts: list[str], **more: Any) -> Any:
        headers = [("session-id", name), ("thread-id", name + "-agent"), *marker]
        if asked:
            more["large"] = name
            _error(c.post(_turn(c, ["Question."], split, large=name), headers))
            lead = [("session-id", name), ("thread-id", name)]
            assert c.post(c.body("[TPK: allow=15m] go"), lead).status_code == 200
        first = ["Question."] if asked else []
        before = len(c.sent)
        response = c.post(_turn(c, [*first, *texts], split, **more), headers)
        guard = response.headers.get("X-TokenPak-Guard")
        return response.status_code, guard == "estimate", c.sent[before:]

    refused = estimates = 0
    for number, texts in enumerate(TURNS):
        for size, more in {
            "small": {},
            "long": {"tool": kind == "codex_responses" and number % 2 == 1},
            "large": {"large": "other"},
        }.items():
            if asked and size != "small":
                continue  # The question itself is large.
            turn = [LONG, *texts] if size == "long" else texts
            plain = results(f"p{number}{size}", [], turn, **more)
            marked = results(f"m{number}{size}", [(MARK, "collab_spawn")], turn, **more)
            # A hold also refuses a request that it cannot connect with its question.
            low = any("max=1k" in text or "max=$" in text for text in texts)
            limited = plain[0] == 402 and (low or not asked)
            if limited or plain[1]:
                assert marked[:2] == plain[:2], (size, texts)
                assert marked[2] == [], (size, texts)
            refused += limited
            estimates += plain[1]
    assert refused >= 10 and estimates > 10
    assert not any(name.startswith("m") for name in c.rig.rows("pending_requests", "session_id"))
