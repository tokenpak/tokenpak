"""Replies at the edges of the rule that a reply acts on one certain hold only."""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

from ..test_named_provider_routes import (
    _BEARER,
    _expire,
    _guard_state,
    _send,
    guard,  # noqa: F401
    proxy,  # noqa: F401
)
from .test_reroute_limit_precedence import (
    _error,
    _isolated,  # noqa: F401
    _request,
    _Rig,
    _wrap_evaluate,
)

pytestmark = pytest.mark.needs_proxy
SESSION = "sess-limits"


@pytest.fixture(params=[False, True], ids=["default", "wrapped"])
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    if request.param:
        _wrap_evaluate(monkeypatch)
    made: list[_Rig] = []

    def start(reservations: str) -> _Rig:
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
        made.append(_Rig(tmp_path))
        return made[-1]

    yield start
    for item in made:
        item.close()


RESERVATIONS = pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
SHAPES = pytest.mark.parametrize("shape", ["merged", "separate", "mixed"])
ENDED = pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])


def _body(shape: str, *texts: str, model: str = "gpt-4o") -> dict[str, Any]:
    """The held question and its replies. "mixed" has the question in its own message."""
    body = _request(model=model)
    del body["messages"][-1]
    groups = {
        "merged": [texts],
        "separate": [(text,) for text in texts],
        "mixed": [texts[:1], texts[1:]],
    }[shape]
    for group in groups:
        if group:
            blocks = [{"type": "text", "text": text} for text in group]
            body["messages"].append({"role": "user", "content": blocks})
    return body


def _responses(body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    items = [
        {**item, "content": [{**b, "type": "input_text"} for b in item["content"]]}
        if isinstance(item["content"], list)
        else item
        for item in body["messages"]
    ]
    return {"model": body["model"], "max_output_tokens": 128, "input": items, **extra}


def _state(r: _Rig) -> tuple[list[Any], ...]:
    names = ("pending_requests", "context_approvals", "expired_approval_uses")
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        return tuple(db.execute(f"SELECT * FROM {n} ORDER BY rowid").fetchall() for n in names)


def _hold(r: _Rig, body: dict[str, Any], *, ended: bool = False, **post: Any) -> None:
    """Hold a request, next to a saved grant that only a cancel removes."""
    _error(r.post(body, **post))
    risk = RiskEstimate("gpt-4.1", 0, 0, 1, 0, 0.01, 0.0, {})
    ContextApprovals(r.dir / "guard.db").create(
        scope_key(SESSION, "gpt-4.1", {}),
        TIPDirective(allow_scope="session"),
        risk,
        session_scope_key=scope_key(SESSION, "", {}),
    )
    if ended:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expires_at = 1")
        assert PendingStore(r.dir / "guard.db").expire_old() == 1


def _refused(r: _Rig, body: dict[str, Any], reason: str = "", **post: Any) -> None:
    before = _state(r)
    error = _error(r.post(body, **post))
    assert not reason or error["reason"] == reason
    assert (_state(r), r.sent) == (before, [])


@RESERVATIONS
@ENDED
@pytest.mark.parametrize("named", ["conv_B", {"id": "conv_B"}], ids=["id", "object"])
def test_a_reply_alone_that_names_another_conversation(make, reservations, ended, named):
    r = make(reservations)
    path = "/v1/responses"
    held = _responses(_body("merged", "Question A."), conversation="conv_A")
    _hold(r, held, ended=ended, path=path)
    for model in ("gpt-4o", "gpt-4o-mini"):
        for answer in ("yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"):
            if model != "gpt-4o" and answer != "[TPK: cancel]":
                continue  # Only a cancel reaches a hold of another model.
            blocks = [{"role": "user", "content": [{"type": "input_text", "text": answer}]}]
            for reply in (answer, blocks):
                body = {"model": model, "conversation": named, "input": reply}
                if model == "gpt-4o" or not ended:
                    _refused(r, body, "reply_target_uncertain", path=path)


@RESERVATIONS
@pytest.mark.parametrize("answer, end", [("yes", "consumed"), ("[TPK: cancel]", "discarded")])
@pytest.mark.parametrize(
    "held, named",
    [
        ({}, {}),
        ({}, {"conversation": "conv_B"}),
        ({"conversation": "conv_A"}, {}),
        ({"conversation": "conv_A"}, {"conversation": {"id": "conv_A"}}),
        ({"previous_response_id": "resp_1"}, {"previous_response_id": "resp_2"}),
    ],
    ids=["none", "reply-only", "hold-only", "same", "next-response"],
)
def test_a_reply_alone_without_another_name_answers(make, reservations, answer, end, held, named):
    r = make(reservations)
    path = "/v1/responses"
    _hold(r, _responses(_body("merged", "Question A."), **held), path=path)
    assert r.post({"model": "gpt-4o", "input": answer, **named}, path=path).status_code == 200
    assert (r.holds, len(r.sent)) == ([end], int(answer == "yes"))


@RESERVATIONS
@SHAPES
@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini"])
@pytest.mark.parametrize("name", ["previous_response_id", "conversation"])
def test_a_cancel_in_another_conversation(make, reservations, shape, model, name):
    r = make(reservations)
    path = "/v1/responses"
    _hold(r, _responses(_body(shape, "Question A."), **{name: "two"}), path=path)
    body = _body(shape, "Question A.", "Hm.", "[TPK: cancel]", model=model)
    _refused(r, _responses(body, **{name: "one"}), "reply_target_uncertain", path=path)
    assert r.post(_responses(body, **{name: "two"}), path=path).status_code == 200
    assert (r.holds, r.rows("context_approvals", "scope_key")) == (["discarded"], [])


@RESERVATIONS
@SHAPES
@pytest.mark.parametrize("first", ["[TPK: allow=once] go", "[TPK: bypass] go", "yes"])
def test_the_newest_approval_keeps_its_limit(make, reservations, shape, first):
    r = make(reservations)
    _hold(r, _body(shape, "Question A."))
    before = _state(r)[:2]  # The guard remembers a refused reply.
    for newest in ("[TPK: max=1k_tokens] yes", "[TPK: allow=once max=1k_tokens] go"):
        _error(r.post(_body(shape, "Question A.", first, newest)))
        assert (_state(r)[:2], r.sent) == (before, [])


@RESERVATIONS
@SHAPES
@ENDED
@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini"])
def test_an_estimate_wins_over_an_earlier_stop(make, reservations, shape, ended, model):
    r = make(reservations)
    _hold(r, _body(shape, "Question A."), ended=ended)
    before = _state(r)
    for stop in ("[TPK: cancel] stop that", "[TPK: cancel]", "no"):
        for newest in ("[TPK: estimate=on] yes", "[TPK: estimate=on] no"):
            response = r.post(_body(shape, "Question A.", stop, newest, model=model))
            assert (_state(r), r.sent) == (before, []), (stop, newest)
            assert response.headers["X-TokenPak-Guard"] == "estimate", (stop, newest)
            alone = _body("merged", stop, newest)["messages"][-1]
            response = r.post({"model": model, "max_tokens": 64, "messages": [alone]})
            assert (_state(r), r.sent) == (before, []), (stop, newest)
            assert response.headers["X-TokenPak-Guard"] == "estimate", (stop, newest)


@RESERVATIONS
@ENDED
@pytest.mark.parametrize("earlier", [False, True], ids=["this-version", "earlier-version"])
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"])
def test_a_hold_without_a_text_keeps_its_conversation(make, reservations, ended, earlier, answer):
    r = make(reservations)
    path = "/v1/responses"
    result = {"type": "function_call_output", "call_id": "call_1", "output": "word " * 16_000}
    held = {"model": "gpt-4o", "conversation": "conv_A", "input": [result]}
    _hold(r, held, ended=ended and not earlier, path=path)
    if earlier:  # It recorded no question. Its body has the name, until the sweep.
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expired_question = NULL")
            if ended:
                db.execute("UPDATE pending_requests SET expires_at = 1")
    reply = {"model": "gpt-4o", "input": answer}
    _refused(r, {**reply, "conversation": "conv_B"}, "reply_target_uncertain", path=path)
    assert r.post({**reply, "conversation": "conv_A"}, path=path).status_code == 200
    approved = answer in ("yes", "[TPK: allow=once] go")
    end = "consumed" if approved else "discarded"
    assert (r.holds, len(r.sent)) == ([end], int(approved))


def _alone(shape: str, *texts: str) -> dict[str, Any]:
    """Texts of the user without the question in front of them."""
    body = _body(shape, *texts)
    return {**body, "messages": [m for m in body["messages"] if isinstance(m["content"], list)]}


@RESERVATIONS
@SHAPES
@pytest.mark.parametrize("first", ["[TPK: allow=once] go", "[TPK: bypass] go", "yes", "Hm."])
def test_the_newest_limit_counts_without_the_question(make, reservations, shape, first):
    r = make(reservations)
    _hold(r, _body(shape, "Question A."))
    before = _state(r)[:2]
    for newest in ("[TPK: max=1k_tokens] yes", "[TPK: allow=once max=1k_tokens] go"):
        _error(r.post(_alone(shape, first, newest)))
        assert (_state(r)[:2], r.sent) == (before, [])


@RESERVATIONS
@SHAPES
@pytest.mark.parametrize("first", ["[TPK: allow=once] go", "[TPK: bypass] go"])
def test_a_newest_limit_that_is_enough_approves(make, reservations, shape, first):
    r = make(reservations)
    _hold(r, _body(shape, "Question A."))
    enough = _alone(shape, first, "[TPK: max=900k_tokens] yes")
    assert r.post(enough).status_code == 200
    assert (r.holds, len(r.sent)) == (["consumed"], 1)


@RESERVATIONS
@SHAPES
@pytest.mark.parametrize("session", [False, True], ids=["no-session", "session"])
def test_the_newest_estimate_is_never_sent(make, reservations, shape, session):
    r = make(reservations)
    headers = {"Authorization": "Bearer " + "sk-" + "test"}
    if session:
        headers["X-TokenPak-Session"] = SESSION
    with httpx.Client(proxy=f"http://127.0.0.1:{r.proxy.port}", timeout=30) as client:
        for first in ("no", "yes", "Hello.", "[TPK: allow=once] go", "[TPK: cancel]"):
            for newest in ("[TPK: estimate=on] yes", "[TPK: estimate=on] Hello."):
                response = client.post(r.url, json=_alone(shape, first, newest), headers=headers)
                assert response.headers.get("X-TokenPak-Guard") == "estimate", (first, newest)
    assert (r.sent, r.holds) == ([], [])


@RESERVATIONS
@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
@pytest.mark.parametrize(
    ("other", "stop"),
    [("/v1/responses", "10"), ("/v1/responses", "99"), ("/p/openai/v1/responses", "10")],
    ids=["other-route-stopped", "other-route", "stopped"],
)
def test_a_larger_late_reply_keeps_the_hold(
    proxy,  # noqa: F811
    guard,  # noqa: F811
    tmp_path,
    monkeypatch,
    reservations,
    swept,
    other,
    stop,
):
    """Neither another route nor a hard stop ends the hold for a valid reply."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", stop)
    named = "/p/openai/v1/responses"
    question = "word " * 4_000

    def late(answer: str) -> dict[str, Any]:
        texts = [("user", question), ("assistant", "Proceed?"), ("user", answer)]
        items = [{"role": role, "content": text} for role, text in texts]
        return {"model": "gpt-4o", "conversation": "conv_1", "input": items}

    asked = {"model": "gpt-4o", "conversation": "conv_1", "input": question}
    assert _send(proxy, named, asked, _BEARER)[0] == 402
    _expire(tmp_path, swept)
    before = _guard_state(tmp_path)
    larger = {**late("yes"), "instructions": "word " * 20_000}
    assert _send(proxy, other, larger, _BEARER)[0] == 402
    assert (proxy.received, _guard_state(tmp_path)) == ([], before)
    assert _send(proxy, named, late("ok"), _BEARER)[0] == 200
    assert len(proxy.received) == 1


_USED = "[TPK: allow=once] Original report."


def _small(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request of these tests, of about 25,000 tokens, needs no approval of its own."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")


def _send_in(r: _Rig, session: bool, *texts: str) -> httpx.Response:
    headers = {"Authorization": "Bearer " + "sk-" + "test"}
    if session:
        headers["X-TokenPak-Session"] = SESSION
    with httpx.Client(proxy=f"http://127.0.0.1:{r.proxy.port}", timeout=30) as client:
        return client.post(r.url, json=_body("merged", *texts), headers=headers)


@RESERVATIONS
@pytest.mark.parametrize("session", [False, True], ids=["no-session", "session"])
@pytest.mark.parametrize(
    "first",
    [_USED, "[TPK: allow=once max=90k_tokens] Original report.", "[TPK: bypass] Original report."],
    ids=["allow", "allow-max", "bypass"],
)
@pytest.mark.parametrize(
    "newest",
    ["[TPK: max=1k_tokens] Translate it.", "[TPK: allow=once max=1k_tokens] Translate it."],
    ids=["max", "max-allow"],
)
def test_a_new_limit_holds_behind_a_used_approval(
    make, monkeypatch, reservations, session, first, newest
):
    """The client merges the next text behind an approval that it sent before."""
    r = make(reservations)
    _small(monkeypatch)
    assert _send_in(r, session, first).status_code == 200
    error = _error(_send_in(r, session, first, newest))
    assert error["reason"] == "projected_exceeds_tip_ceiling"
    # Without a session no reply can find a hold, so the guard stores none.
    assert (len(r.sent), r.holds) == (1, ["pending"] if session else [])
    _error(_send_in(r, session, first, newest))
    assert len(r.sent) == 1


@RESERVATIONS
def test_a_new_limit_holds_when_the_used_approval_had_the_same(make, monkeypatch, reservations):
    r = make(reservations)
    _small(monkeypatch)
    first = "[TPK: allow=once max=30k_tokens] Original report."
    assert _send_in(r, True, first).status_code == 200
    _error(_send_in(r, True, first, "[TPK: max=30k_tokens] " + "word " * 12_000))
    assert (len(r.sent), r.holds) == (1, ["pending"])


@RESERVATIONS
def test_a_new_limit_holds_behind_a_saved_approval(make, monkeypatch, reservations):
    r = make(reservations)
    _small(monkeypatch)
    first = "[TPK: allow=session] Original report."
    assert _send_in(r, True, first).status_code == 200
    _error(_send_in(r, True, first, "[TPK: max=1k_tokens] Translate it."))
    assert (len(r.sent), r.holds) == (1, ["pending"])


@RESERVATIONS
@pytest.mark.parametrize("session", [False, True], ids=["no-session", "session"])
@pytest.mark.parametrize(
    "newest",
    ["Translate it.", "[TPK: max=900k_tokens] Translate it."],
    ids=["no-limit", "enough"],
)
def test_a_used_approval_without_a_lower_limit_changes_nothing(
    make, monkeypatch, reservations, session, newest
):
    r = make(reservations)
    _small(monkeypatch)
    for texts in ((_USED,), (_USED,), (_USED, newest), (_USED, newest)):
        assert _send_in(r, session, *texts).status_code == 200, texts
    assert (len(r.sent), r.holds) == (4, [])
    assert b"TPK" not in b"".join(r.sent)


@RESERVATIONS
def test_a_new_limit_behind_a_used_approval_approves_nothing(make, monkeypatch, reservations):
    r = make(reservations)
    _small(monkeypatch)
    assert _send_in(r, True, _USED).status_code == 200
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    _error(_send_in(r, True, _USED, "[TPK: max=900k_tokens] Translate it."))
    assert (len(r.sent), r.holds) == (1, ["pending"])


@RESERVATIONS
def test_a_new_limit_alone_holds(make, monkeypatch, reservations):
    r = make(reservations)
    _small(monkeypatch)
    assert _send_in(r, True, _USED).status_code == 200
    _error(_send_in(r, True, "Original report.", "[TPK: max=1k_tokens] Translate it."))
    assert (len(r.sent), r.holds) == (1, ["pending"])


_REMINDER = "<system-reminder>Today's date is Sunday.</system-reminder>"
#: What the newest text says, and what then happens to a request of about 25,000 tokens
#: that needs no approval: its limit refuses it, or it is only counted, or it is sent.
_NEWEST = {
    "[TPK: max=1k_tokens]": "refused",
    "[TPK: max=$0.0001]": "refused",
    "[TPK: max=900k_tokens max=$0.0001]": "refused",
    "[TPK: max=1k_tokens max=$90]": "refused",
    "[TPK: allow=once max=1k_tokens]": "refused",
    "[TPK: allow=session max=1k_tokens]": "refused",
    "[TPK: cancel max=1k_tokens]": "refused",
    "[TPK: estimate=on]": "counted",
    "[TPK: estimate=on max=1k_tokens]": "counted",
    "[TPK: max=900k_tokens]": "sent",
    "[TPK: cancel max=900k_tokens]": "sent",
    "[TPK: allow=once]": "sent",
    "": "sent",
}

_FIRST = ("allow=once", "allow=session", "bypass", "allow=once max=90k_tokens")


@RESERVATIONS
@pytest.mark.parametrize("trailing", ["nothing", "block", "message"])
def test_the_limit_of_the_newest_text_always_counts(make, monkeypatch, reservations, trailing):
    """Behind a used or a saved approval, in one message or in two, also with background
    text behind it."""
    r = make(reservations)
    _small(monkeypatch)
    found, expected = {}, {}
    # One client for all rows, because each new one loads the certificates again.
    with httpx.Client(proxy=f"http://127.0.0.1:{r.proxy.port}", timeout=30) as client:
        for number, (first, newest) in enumerate(itertools.product(_FIRST, _NEWEST)):
            row = (first, ("merged", "separate")[(number + number // len(_NEWEST)) % 2], newest)
            headers = {
                "Authorization": "Bearer " + "sk-" + "test",
                "X-TokenPak-Session": f"row-{number}",
            }
            used = f"[TPK: {first}] Original report."
            body = _body("merged", used)
            assert client.post(r.url, json=body, headers=headers).status_code == 200
            body = _body(row[1], used, f"{newest} Translate it.".strip())
            block = {"type": "text", "text": _REMINDER}
            if trailing == "block":
                body["messages"][-1]["content"].append(block)
            elif trailing == "message":
                body["messages"].append({"role": "user", "content": [block]})
            results = []
            for again in (False, True):
                before = len(r.sent)
                answer = client.post(r.url, json=body, headers=headers)
                result = "sent" if len(r.sent) > before else "counted"
                if answer.status_code == 402 and result == "counted":
                    # A client that repeats it gets the hold again, with another reason.
                    reason = _error(answer).get("reason")
                    result = "refused"
                    if not again and reason != "projected_exceeds_tip_ceiling":
                        result = str(answer.json())
                results.append(result)
            found[row], expected[row] = results, [_NEWEST[newest]] * 2
    assert found == expected
