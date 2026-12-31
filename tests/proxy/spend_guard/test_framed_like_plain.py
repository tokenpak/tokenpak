"""What the user types in a text of Claude Code is decided as in ordinary merged messages.

Each sequence goes out once as ordinary texts and once with the words of the client around
all or some of them. ``DIFFERENT`` lists every case with another result, and why. Each of
them is stricter than the ordinary one.
"""

from __future__ import annotations

import json
import time

import pytest

from tokenpak.proxy import tokenpak_guard
from tokenpak.proxy.tokenpak_guard import _transition, orchestrator
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .test_framed_replies import MODEL, QUEUED, REFUSED, hold, status, wire
from .test_reroute_limit_precedence import _isolated  # noqa: F401

ASK, STOP = "[TPK: estimate] ", "[TPK: cancel]"
LOW, HIGH, COST = "[TPK: max=1_tokens] ", "[TPK: max=900k_tokens] ", "[TPK: max=$5] "
#: The same directives alone in their text.
ASKS, LOWER, HIGHER, COSTS = (text.strip() for text in (ASK, LOW, HIGH, COST))
SEQUENCES = [
    # An estimate first, last, in the middle.
    (ASK + "A",),
    (ASK + "A", "B"),
    (ASK + "A", "B", "C"),
    ("A", ASK + "B"),
    ("A", ASK + "B", "C"),
    (ASK + "A", ASK + "B"),
    # A stricter and a looser limit, in front of the other and behind it.
    (LOW + "A",),
    (LOW + "A", "B"),
    ("A", LOW + "B"),
    ("A", LOW + "B", "C"),
    (HIGH + "A", "B"),
    (HIGH + "A", LOW + "B"),
    (LOW + "A", HIGH + "B"),
    (HIGH + "A", LOW + "B", "C"),
    (LOW + "A", HIGH + "B", "C"),
    (COST + "A", HIGH + "B"),
    (HIGH + "A", "B", COST + "C"),
    (HIGH + "A", ASK + "B"),
    (HIGH + "A", ASK + "B", "C"),
    # A cancel alone, with a text, and next to the others.
    (STOP,),
    (STOP, "A"),
    ("A", STOP),
    ("A", STOP, "B"),
    (COST + "A", STOP),
    (STOP, COST + "A"),
    (COST + "A", STOP, "B"),
    (STOP + " A",),
    (STOP + " A", "B"),
    ("A", STOP + " B"),
    ("A", STOP + " B", "C"),
    (HIGH + "A", STOP + " B"),
    (ASK + "A", STOP),
    (ASK + "A", STOP + " B"),
    (STOP + " A", ASK + "B"),
    (ASK + "A", STOP + " B", "C"),
    (STOP + " A", ASK + "B", "C"),
    # A plain "no".
    ("no",),
    ("no", "A"),
    ("A", "no"),
    ("A", "no", "B"),
    (LOW + "no",),
    (HIGH + "A", "no"),
    (ASK + "A", "no"),
    (ASK + "no",),
    ("no", ASK + "A"),
    ("no", ASK + "A", "B"),
    # Each directive alone in its text.
    (ASKS,),
    (ASKS, "A"),
    ("A", ASKS),
    ("A", ASKS, "B"),
    (LOWER,),
    (LOWER, "A"),
    ("A", LOWER),
    ("A", LOWER, "B"),
    (HIGHER, "A"),
    ("A", HIGHER),
    ("A", HIGHER, "B"),
    (COSTS, "A"),
    ("A", COSTS, "B"),
    (HIGHER, LOWER),
    (LOWER, HIGHER, "A"),
    (LOWER, "no"),
    (LOWER, STOP),
    (ASKS, STOP),
    (STOP, ASKS, "A"),
    (STOP, "no"),
]
FORMS = ("queued", "refused", "queued-first", "queued-last")

#: No request of this session, an earlier one with the first text only, an open hold of
#: another question, an open hold of a question in front of the texts, and a sub-agent.
STATES = ("new", "used", "held", "asked", "agent")


NONE = (None, None)
MOST = (900_000, None)
BOTH = (900_000, 5.0)
#: The texts, the states, and the answer to them in words of the client with the limits in force.
DIFFERENT = [
    # Each text counts. An ordinary one between two others is no directive, and it is sent.
    (("A", ASK + "B", "C"), STATES, "estimate", NONE),
    ((HIGH + "A", ASK + "B", "C"), STATES, "estimate", MOST),
    (("no", ASK + "A", "B"), ("new", "used", "agent"), "estimate", NONE),
    (("A", LOW + "B", "C"), ("new", "used"), "block", (1, None)),
    ((HIGH + "A", LOW + "B", "C"), ("new", "used"), "block", (1, None)),
    (("A", STOP, "B"), STATES, "cancel", NONE),
    ((COST + "A", STOP, "B"), STATES, "cancel", NONE),
    (("A", STOP + " B", "C"), ("new", "used", "agent"), "sent", NONE),
    (("A", STOP + " B", "C"), ("held", "asked"), "cancel", NONE),
    # The same behind a held question, where only the newest ordinary text is a reply.
    ((ASK + "A", "B"), ("asked",), "estimate", NONE),
    ((ASK + "A", "B", "C"), ("asked",), "estimate", NONE),
    ((STOP, "A"), ("asked",), "cancel", NONE),
    ((STOP, COST + "A"), ("asked",), "cancel", NONE),
    ((STOP + " A", "B"), ("asked",), "cancel", NONE),
    # A "no" ends an open hold, also in front of more text.
    (("no", "A"), ("held", "asked"), "cancel", NONE),
    (("A", "no", "B"), ("held", "asked"), "cancel", NONE),
    (("no", ASK + "A", "B"), ("held", "asked"), "cancel", NONE),
    # An estimate and a cancel: nothing is sent, and the hold ends.
    ((ASK + "A", STOP + " B"), ("new", "used", "agent"), "cancel", NONE),
    ((ASK + "A", STOP + " B", "C"), STATES, "cancel", NONE),
    ((STOP + " A", ASK + "B", "C"), ("new", "used", "asked", "agent"), "cancel", NONE),
    # A limit approves nothing, so it is never used up. It counts in each request of the turn.
    ((LOW + "A",), ("used",), "block", NONE),
    ((HIGH + "A", "B"), ("used",), "sent", MOST),
    ((HIGH + "A", "no"), ("used",), "sent", MOST),
    ((HIGH + "A", STOP + " B"), ("used",), "sent", MOST),
    ((COST + "A", HIGH + "B"), ("used",), "sent", BOTH),
    ((HIGH + "A", "B", COST + "C"), ("used",), "sent", BOTH),
    # The same with each directive alone in its text.
    ((ASKS, "A"), ("asked",), "estimate", NONE),
    (("A", ASKS, "B"), STATES, "estimate", NONE),
    ((STOP, ASKS, "A"), ("asked",), "cancel", NONE),
    ((LOWER,), ("used", "held"), "block", NONE),
    (("A", LOWER, "B"), ("new", "used"), "block", (1, None)),
    ((HIGHER, "A"), ("used",), "sent", MOST),
    (("A", HIGHER, "B"), ("new", "used"), "sent", MOST),
    ((COSTS, "A"), ("used",), "sent", (None, 5.0)),
    (("A", COSTS, "B"), ("new", "used"), "sent", (None, 5.0)),
]
#: Only an ordinary cancel in front of an estimate in words of the client stays a cancel.
KEPT = (STOP + " A", ASK + "B"), "queued-last", ("new", "used", "held", "agent")


def clean(text: str) -> str:
    """The text without its directive."""
    return text.partition("]")[2].strip() if text.startswith("[") else text


def forms(form: str, count: int) -> list[str]:
    """Which of ``count`` texts stand in words of the client."""
    kind, _, where = form.partition("-")
    if where == "first":
        return [kind] + ["plain"] * (count - 1)
    if where == "last":
        return ["plain"] * (count - 1) + [kind]
    return [kind] * count


def blocks(texts: tuple[str, ...], form: str, front: tuple[str, ...] = ()) -> list[dict]:
    """One message with the output of a tool, ``front`` and ``texts`` in the words of the client."""
    results = [{"type": "tool_result", "tool_use_id": "a", "content": "output"}]
    said = [{"type": "text", "text": text} for text in front]
    for number, (text, one) in enumerate(zip(texts, forms(form, len(texts)))):
        if one == "refused":
            result = {"type": "tool_result", "is_error": True, "tool_use_id": f"r{number}"}
            results.append({**result, "content": REFUSED % text})
            text = f"[Tool call refused by user] {text}"
        said.append({"type": "text", "text": QUEUED % text if one == "queued" else text})
    return [*results, *said]


def decided(folder, monkeypatch, texts, form, state):
    """What happens to the texts: the answer, the limits in force, the hold and what is sent."""
    config = SpendGuardConfig()
    config.audit_db_path = str(folder / f"{form}.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    headers = {"x-claude-code-agent-id": "a1"} if state == "agent" else {}
    front = ("x" * 80_000,) if state == "asked" else ()
    limits = []

    def send(blocks):
        return orchestrator.evaluate(wire(blocks), MODEL, "s", headers, config=config)

    def decide(*args, tip=None, **kwargs):
        limits.append((tip.max_tokens, tip.max_cost_usd) if tip else NONE)
        return real(*args, tip=tip, **kwargs)

    if state == "held":
        hold(config)
    if state == "asked":
        assert send(blocks((), form, front)).kind == "block"
    if state == "used":
        send(blocks(texts[:1], forms(form, len(texts))[0]))
    real = orchestrator.decide
    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "decide", decide)
        outcome = send(blocks(texts, form, front))
    kind = "sent" if outcome.kind.startswith("forward") else outcome.kind
    return (kind, limits[-1] if limits else NONE, status(config)), outcome.body


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("texts", SEQUENCES, ids=" + ".join)
def test_the_words_of_the_client_change_nothing_else(tmp_path, monkeypatch, texts, state):
    plain, _ = decided(tmp_path, monkeypatch, texts, "plain", state)
    different = [(kind, limits) for t, on, kind, limits in DIFFERENT if t == texts and state in on]
    for form in FORMS[: 2 if len(texts) == 1 else 4]:
        framed = [t for t, one in zip(texts, forms(form, len(texts))) if one != "plain"]
        expected = plain
        if different and any(text == "no" or text.startswith("[TPK:") for text in framed):
            (kind, limits) = different[0]
            still = kind == "block" or kind == "estimate" and state in ("held", "asked")
            expected = kind, limits, "pending" if still else None
        if (texts, form) == KEPT[:2] and state in KEPT[2]:
            expected = "cancel", NONE, None
        found, body = decided(tmp_path, monkeypatch, texts, form, state)
        assert found == expected, form
        if found[0] == "sent" and form in ("queued", "refused"):
            assert body == wire(blocks([*map(clean, texts)], form))


def test_each_difference_is_stricter(tmp_path, monkeypatch):
    for texts, states, kind, limits in DIFFERENT:
        for state in states:
            folder = tmp_path / f"{len(list(tmp_path.iterdir()))}"
            folder.mkdir()
            (was, had, _), body = decided(folder, monkeypatch, texts, "plain", state)
            assert was != "cancel"
            if kind == "sent":  # Then with a lower limit, or without a directive in the text.
                assert was == "sent" and (limits != had or b"TPK" in body)
                assert all(old is None or new <= old for old, new in zip(had, limits))


@pytest.mark.parametrize("form", ["queued", "refused"])
@pytest.mark.parametrize(
    "question",
    [
        ("x" * 80_000,),
        (HIGH + "x" * 80_000,),
        ("x" * 80_000, HIGHER),
        ("x" * 80_000, LOWER),
        ("x" * 80_000, "no"),
    ],
    ids=["plain", "limit", "limit-alone", "low-alone", "no"],
)
@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (("yes",), "replay"),
        (("[TPK: allow=once] go",), "replay"),
        (("Hm.", "yes"), "replay"),
        (("no",), "cancel"),
        ((STOP,), "cancel"),
        ((ASK + "yes",), "estimate"),
        (("Hm.",), "reprompt"),
    ],
)
def test_an_ordinary_reply_to_a_question_in_words_of_the_client(
    tmp_path, form, question, reply, kind
):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    held = blocks(question, form)
    asked = orchestrator.evaluate(wire(held), MODEL, "s", {}, config=config)
    assert asked.kind == "block"
    more = [{"type": "text", "text": text} for text in reply]
    outcome = orchestrator.evaluate(wire([*held, *more]), MODEL, "s", {}, config=config)
    assert outcome.kind == kind
    if kind == "replay":
        assert outcome.body == wire(blocks([*map(clean, question)], form))


#: What a new directive in a held question does with a "yes": the answer and the limits in force.
CHANGED = {
    "": ("replay", NONE),
    ASK: ("estimate", NONE),
    STOP: ("cancel", None),
    LOW: ("block", (1, None)),
    HIGH: ("replay", MOST),
    COST: ("replay", (None, 5.0)),
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("before", ["", STOP, LOW, HIGH, COST], ids=str.strip)
@pytest.mark.parametrize("after", CHANGED, ids=str.strip)
def test_a_directive_added_removed_or_changed_in_a_held_question(
    tmp_path, monkeypatch, form, before, after
):
    """A text of the client is the same question only with the same directives in it."""
    limits = []
    real = orchestrator.decide

    def decide(*args, tip=None, **kwargs):
        limits.append((tip.max_tokens, tip.max_cost_usd) if tip else NONE)
        return real(*args, tip=tip, **kwargs)

    def request(directive, reply=""):
        words, big = f"{directive} A".strip(), "x" * 80_000
        texts = {"queued-first": (words, big), "queued-last": (big, words)}
        more = [{"type": "text", "text": reply}] if reply else []
        return wire([*blocks(texts.get(form, (words + big,)), form), *more])

    monkeypatch.setattr(orchestrator, "decide", decide)
    for reply in ("yes", "no", ""):
        config = SpendGuardConfig()
        config.audit_db_path = str(tmp_path / f"{reply}.db")
        config.rolling_caps_enabled = False
        config.default_context_window_percent = 1
        asked = orchestrator.evaluate(request(before), MODEL, "s", {}, config=config)
        assert asked.kind == "block"
        limits.clear()
        found = orchestrator.evaluate(request(after, reply), MODEL, "s", {}, config=config)
        kind, had = CHANGED[after]
        if after == before:
            kind, had = "replay", NONE  # The reply answers the question with its limit.
        elif form == "refused" and "max=" in after:
            kind, had = "reprompt", None  # The result of the tool is another one too.
        if reply == "no":
            kind, had = "cancel", None
        elif not reply and (after == before or kind != "estimate" and kind != "cancel"):
            kind, had = "block", None
        assert found.kind == kind, reply
        assert status(config) == (None if kind in ("replay", "cancel") else "pending"), reply
        if reply == "yes":
            assert limits[-1:] == ([] if had is None else [had])
        if kind == "replay":
            assert found.body == request("")


@pytest.mark.parametrize("form", ["queued", "refused"])
@pytest.mark.parametrize("asked", ["plain", "queued"])
@pytest.mark.parametrize(
    ("words", "kind"),
    [
        (LOWER, "block"),
        (LOW + "Hm.", "block"),
        ("[TPK: max=$0.0001]", "block"),
        (HIGHER, "replay"),
        (ASKS, "estimate"),
        (STOP, "cancel"),
        ("no", "cancel"),
        ("[TPK: allow=once]", "replay"),
    ],
)
def test_a_text_of_the_client_between_a_question_and_the_reply(tmp_path, form, asked, words, kind):
    """A directive alone in its text is no part of the question in front of it."""
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    held = blocks(("x" * 80_000,), asked)
    assert orchestrator.evaluate(wire(held), MODEL, "s", {}, config=config).kind == "block"
    more = blocks((words,), form)[1:]
    reply = wire([*held, *more, {"type": "text", "text": "yes"}])
    assert orchestrator.evaluate(reply, MODEL, "s", {}, config=config).kind == kind


@pytest.mark.parametrize(
    ("words", "kind"),
    [
        (ASK + "A", "estimate"),
        (ASKS, "estimate"),
        (STOP, "cancel"),
        (LOW + "A", "block"),
        (LOWER, "block"),
    ],
)
def test_a_text_of_the_client_in_a_message_of_its_own(tmp_path, words, kind):
    """A system message can part the messages of one turn."""
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    body = json.loads(wire(blocks((words,), "queued")))
    body["messages"] += [{"role": "system", "content": "S"}, {"role": "user", "content": "B"}]
    sent = json.dumps(body).encode()
    assert orchestrator.evaluate(sent, MODEL, "s", {}, config=config).kind == kind


@pytest.mark.parametrize("texts", SEQUENCES, ids=" + ".join)
def test_a_guard_that_does_not_start_sends_no_directive_that_counts(texts):
    """It has a rule of its own: a limit, an estimate or a cancel in any text of the turn."""
    for form in ("plain", *FORMS):
        body = wire(blocks(texts, form))
        refusal = tokenpak_guard._unchecked_outcome(RuntimeError("bug"), {}, body)
        assert (refusal is not None) is any("[TPK:" in text for text in texts), form
        if refusal is not None:
            limits = any("max=" in text or "estimate" in text for text in texts)
            what = b"the limits that you set" if limits else b"what to cancel"
            assert (refusal.kind, refusal.http_status) == ("block", 402)
            assert b"could not check " + what in refusal.response_body


@pytest.mark.parametrize(("results", "texts"), [(1, 2), (2, 1), (2, 2), (2, 3)])
def test_equal_refusals_leave_no_directive(tmp_path, results, texts):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")

    def message(words: str) -> bytes:
        _, result, text = blocks((words,), "refused")
        return wire([*[result] * results, *[text] * texts])

    found = orchestrator.prepare_inbound(message(COST + "Go on"), MODEL, "s", {}, config=config)
    assert found.context.tip_directive.max_cost_usd == 5
    assert found.context.forward_body == message("Go on")


def test_many_texts_of_the_client_take_linear_time():
    body = wire(blocks(("Go on",) * 20_000, "queued"))
    began = time.perf_counter()
    assert len(_transition.read_turn(body).parts) == 20_001
    assert time.perf_counter() - began < 8  # Much longer with a search in each earlier block.
