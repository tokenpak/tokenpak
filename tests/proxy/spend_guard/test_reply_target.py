# SPDX-License-Identifier: Apache-2.0
"""A reply acts on the last question of its turn, and on nothing when that is not the hold.

There is one record of an earlier question, ``expired_question``. A record that this
version cannot read, a changed question or a question of another hold refuses the
reply: nothing is sent, and no hold and no grant changes.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest

from tokenpak.proxy.tokenpak_guard import _transition, approvals, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard._transition import (
    limits_of,
    published_turns,
    read_turn,
    strip_turn,
    with_limits,
)
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
from tokenpak.proxy.tokenpak_guard.directive import parse_directive
from tokenpak.proxy.tokenpak_guard.intent import approval_turn
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .test_reroute_limit_precedence import (
    SOFT,
    _error,
    _isolated,  # noqa: F401
    _request,
    _Rig,
    _wrap_evaluate,
)

SESSION = "sess-limits"
WRAPPED = pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
IMAGE = {"type": "image", "source": {"type": "url", "url": "https://example.com/a"}}


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    made: list[_Rig] = []

    def make(hook: Callable[..., Any] | None = None) -> _Rig:
        made.append(_Rig(tmp_path, hook))
        return made[-1]

    yield make
    for item in made:
        item.close()


def _turn(*texts: str, split: bool = False, answer: str = "", model: str = "gpt-4o"):
    """A costly request whose newest user turn has these texts."""
    body = _request(model=model)
    if answer:
        body["messages"][1]["content"] = answer
    del body["messages"][-1]
    if split:
        body["messages"] += [{"role": "user", "content": text} for text in texts]
    else:
        blocks = [{"type": "text", "text": text} for text in texts]
        body["messages"].append({"role": "user", "content": blocks})
    return body


def _responses(*texts: str, **extra: Any) -> dict[str, Any]:
    body = _turn(*texts)
    items = [
        {**item, "content": [{**b, "type": "input_text"} for b in item["content"]]}
        if isinstance(item["content"], list)
        else item
        for item in body["messages"]
    ]
    return {"model": "gpt-4o", "max_output_tokens": 128, "input": items, **extra}


def _tables(r: _Rig) -> dict[str, list[Any]]:
    names = ("pending_requests", "expired_approval_uses", "context_approvals")
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        return {
            name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names
        }


def _status(r: _Rig, pending_id: str) -> str:
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        query = "SELECT status FROM pending_requests WHERE pending_id = ?"
        return db.execute(query, (pending_id,)).fetchone()[0]


def _run_sql(r: _Rig, sql: str, *params: Any) -> None:
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(sql, params)
        db.commit()


def _grant(path: Path, model: str = "gpt-4o", session: str = SESSION) -> str:
    key = scope_key(session, model, {})
    risk = RiskEstimate(model, 0, 0, 1, 0, 0.01, 0.0, {})
    ContextApprovals(path).create(
        key,
        TIPDirective(allow_scope="session"),
        risk,
        session_scope_key=scope_key(session, "", {}),
    )
    return key


def _refused(r: _Rig, body: dict[str, Any], hold: str, **post: Any) -> None:
    """The reply is refused, with the way out in the text, and nothing changed."""
    before = _tables(r)
    error = _error(r.post(body, **post))
    assert (error["type"], error["reason"]) == (SOFT, "reply_target_uncertain")
    assert error["pending_id"] == hold
    assert "message of its own" in error["message"] and "new session" in error["message"]
    assert _tables(r) == before
    assert r.sent == []


#: Makes the holds of this version look like those of v1.37.1.
FORGET = "UPDATE pending_requests SET expired_question = NULL"


# ── Records that no release wrote ─────────────────────────────────────────────

_D = "ab" * 32
FOREIGN = [
    ("", f"superseded_lead:m2:{_D}:1"),
    ("", f"superseded_lead:media:{_D}:1"),
    ("", f"superseded_lead:{_D}:0"),
    ("", f"cancelled_turn:{_D}"),
    ("", f"media:{_D}"),
    ("", f"asked:v2:{_D}:{_D}:tpg_1"),
    ("", f"asked:{_D}"),
    ("gpt-4o", f"reply:m2:{_D}"),
    ("", f"reply:media:{_D}"),
]


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("split", [False, True], ids=["merged", "split"])
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=session] go", "no", "[TPK: cancel]"])
@pytest.mark.parametrize("model, record", FOREIGN, ids=[record[:24] for _, record in FOREIGN])
def test_an_unreadable_record_refuses_every_reply(
    rig, monkeypatch, wrapped, split, answer, model, record
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    hold = _error(r.post(_turn("Question A.")))["pending_id"]
    _grant(r.dir / "guard.db")
    _run_sql(
        r,
        "INSERT INTO expired_approval_uses VALUES (?, ?, 0)",
        scope_key(SESSION, model, {}),
        record,
    )
    _refused(r, _turn("Question A.", answer, split=split), hold)
    # Also a reply on its own, because the record can be about this hold.
    _refused(r, {**_request(), "messages": [{"role": "user", "content": answer}]}, hold)


@pytest.mark.needs_proxy
@WRAPPED
def test_the_records_of_a_release_are_readable(rig, monkeypatch, wrapped):
    """v1.37.1 wrote ``<hold>:<turn>``, turns, ``:seen`` and grants, and no question."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    for number, split in enumerate((False, True), 1):
        question = f"Question {number}."
        hold = _error(r.post(_turn(question)))["pending_id"]
        _run_sql(r, FORGET)
        assert r.post(_turn(question, "yes", split=split)).status_code == 200
        assert (_status(r, hold), len(r.sent)) == ("consumed", number)


@pytest.mark.needs_proxy
@WRAPPED
def test_a_longer_question_of_a_release_is_known(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    _error(r.post(_turn("A.", "Detail.")))
    assert r.post(_turn("no")).status_code == 200
    hold = _error(r.post(_turn("A.")))["pending_id"]
    _run_sql(r, FORGET)
    for split in (False, True):
        _refused(r, _turn("A.", "Detail.", "yes", split=split), hold)


# ── Another question than that of the hold ────────────────────────────────────


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("retry", ["same", "summary", "responses", "split"])
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"])
def test_r29_p1_1_a_reply_to_a_cancelled_question_leaves_another_hold(
    rig, monkeypatch, wrapped, reservations, retry, answer
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    r = rig()
    _error(r.post(_turn("[TPK: max=1k_tokens] Question A.")))
    assert r.post(_turn("[TPK: max=1k_tokens] Question A.", "no")).status_code == 200
    hold = _error(r.post(_turn("Unrelated B.")))["pending_id"]
    if retry == "responses":
        _refused(r, _responses("Question A.", answer), hold, path="/v1/responses")
    else:
        summary = "Another summary. " * 6_000 if retry == "summary" else ""
        body = _turn("Question A.", answer, split=retry == "split", answer=summary)
        _refused(r, body, hold)


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("split", [False, True], ids=["merged", "split"])
def test_r29_p1_2_a_longer_cancelled_question_never_approves_a_shorter_one(
    rig, monkeypatch, wrapped, reservations, split
):
    """Cancel [A], cancel [A, detail] across a model switch, hold [A], retry [A, detail, yes]."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    switch = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any):
        data = json.loads(body)
        if switch["on"] and data["model"] == "gpt-4o-mini":
            data["model"] = "gpt-4o"
            body = json.dumps(data).encode()
        return body, 100, 100, 0

    r = rig(hook)
    _error(r.post(_turn("A.")))
    assert r.post(_turn("A.", "no")).status_code == 200
    longer = _error(r.post(_turn("A.", "Detail.")))["pending_id"]
    switch["on"] = True
    cancel = r.post(_turn("A.", "Detail.", "no", split=split, model="gpt-4o-mini"))
    assert cancel.headers["X-TokenPak-Guard"] == "cancel"
    assert _status(r, longer) == "discarded"
    hold = _error(r.post(_responses("A."), path="/v1/responses"))["pending_id"]
    _refused(r, _turn("A.", "Detail.", "yes", split=split), hold)
    _refused(r, _responses("A.", "Detail.", "yes"), hold, path="/v1/responses")


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go"])
@pytest.mark.parametrize("middle", ["[TPK: cancel]", "[TPK: cancel] stop that", "no"])
def test_a_stop_in_the_middle_makes_an_approval_uncertain(
    rig, monkeypatch, wrapped, answer, middle
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    hold = _error(r.post(_turn("A.")))["pending_id"]
    for split in (False, True):
        _refused(r, _turn("A.", middle, answer, split=split), hold)
    # An unclear reply in the middle stops nothing.
    assert r.post(_turn("A.", "Hm.", answer)).status_code == 200
    assert (_status(r, hold), len(r.sent)) == ("consumed", 1)


@pytest.mark.needs_proxy
@WRAPPED
def test_an_unknown_file_in_front_of_an_approval_refuses_it(rig, monkeypatch, wrapped):
    """The identity of a file depends on the API format, so its question can be unknown."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    hold = _error(r.post(_turn("A.")))["pending_id"]
    body = _turn("x")
    image = {"type": "image_url", "image_url": {"url": "https://example.com/a"}}
    body["messages"][-1:] = [
        {"role": "user", "content": [image]},
        {"role": "user", "content": "yes"},
    ]
    _refused(r, body, hold)


@pytest.mark.needs_proxy
@WRAPPED
def test_r29_p2_1_another_conversation_keeps_its_own_approval(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()

    def ask(previous: str, *texts: str):
        body = _responses(*texts, previous_response_id=previous)
        body["input"][-1:] = [{"role": "user", "content": text} for text in texts]
        return r.post(body, path="/v1/responses")

    _error(ask("resp_1", "Question A."))
    assert ask("resp_1", "Question A.", "no").status_code == 200
    assert ask("resp_2", "Question A.", "[TPK: allow=once] go").status_code == 200
    assert (r.holds, len(r.sent)) == (["discarded"], 1)


# ── The newest turn of the user ───────────────────────────────────────────────


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    usage_anchor.reset_for_testing()
    yield config
    usage_anchor.reset_for_testing()


def _run(cfg, *messages: Any, field: str = "messages"):
    history = [{"role": "user", "content": "x" * 80_000}, {"role": "assistant", "content": "ok"}]
    body = {"model": "claude-opus-5-5", "max_tokens": 10, field: [*history, *messages]}
    return orchestrator.evaluate(json.dumps(body).encode(), "claude-opus-5-5", "s", {}, config=cfg)


def _say(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


@pytest.mark.parametrize("answer", ["yes", "no", "[TPK: allow=once] go"])
@pytest.mark.parametrize(
    "field, behind",
    [
        ("messages", [{"role": "assistant", "content": None, "tool_calls": []}]),
        ("messages", [{"role": "tool", "tool_call_id": "1", "content": "yes"}]),
        ("input", [{"type": "function_call_output", "call_id": "1", "output": "yes"}]),
    ],
)
def test_a_text_in_front_of_a_tool_result_is_no_reply(cfg, answer, field, behind):
    hold = _run(cfg, _say("Question A."), field=field).pending_id
    outcome = _run(cfg, _say("Question A."), _say(answer), *behind, field=field)
    assert outcome.http_status == 402
    row = PendingStore(cfg.audit_db_path).get_by_id(hold)
    assert row is not None and row.status == "pending"


def test_each_hold_has_its_versioned_question(cfg):
    hold = _run(cfg, _say("Question A.")).pending_id
    row = PendingStore(cfg.audit_db_path).get_by_id(hold)
    assert row is not None and row.raw_request_headers == {}
    version, key, before = row.question.split(":")
    assert (version, len(key), len(before)) == ("v1", 64, 64)


def test_a_settled_hold_keeps_only_the_identity_of_its_question(cfg):
    store = PendingStore(cfg.audit_db_path)

    def record(pending_id: str) -> list[Any]:
        with closing(sqlite3.connect(cfg.audit_db_path)) as db:
            query = "SELECT expired_question FROM pending_requests WHERE pending_id = ?"
            return json.loads(db.execute(query, (pending_id,)).fetchone()[0])

    first = _run(cfg, _say("Question A.")).pending_id
    question = store.get_by_id(first).question
    assert record(first)[0] == question and len(record(first)) == 5
    assert _run(cfg, _say("no")).kind == "cancel"
    assert record(first) == [question]
    assert store.get_by_id(first).question == question
    second = _run(cfg, _say("Question B.")).pending_id
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.execute("UPDATE pending_requests SET expires_at = 1 WHERE pending_id = ?", (second,))
        db.commit()
    assert store.expire_old() == 1
    assert len(record(second)) == 5
    # The record of the settled hold still tells that this reply is for another question.
    third = _run(cfg, _say("Question C.")).pending_id
    outcome = _run(cfg, _say("Question A."), _say("yes"))
    assert b"reply_target_uncertain" in (outcome.response_body or b"")
    assert store.get_by_id(third).status == "pending"


def test_a_yes_beside_a_damaged_open_hold_is_not_sent(cfg):
    _run(cfg, _say("Question A."))
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.execute("UPDATE pending_requests SET raw_request_blob = X''")
        db.commit()
    body = json.dumps({"model": "claude-opus-5-5", "messages": [_say("yes")]}).encode()
    outcome = orchestrator.evaluate(body, "claude-opus-5-5", "s", {}, config=cfg)
    assert outcome.http_status == 402
    assert b"reply_target_uncertain" in (outcome.response_body or b"")


def test_a_client_cannot_choose_the_question_of_a_hold(tmp_path):
    store = PendingStore(tmp_path / "guard.db")
    row = store.store(
        session_id="s",
        body=b"{}",
        headers={"x-tokenpak-held-QUESTION": "v2:x"},
        target_url="",
        provider="",
        model="m",
        projected_tokens=1,
        projected_cost_usd=0.0,
    )
    stored = store.get_by_id(row.pending_id)
    assert stored is not None
    assert stored.question == ""


@pytest.mark.parametrize(
    "record",
    ["garbage", "1", "[]", "{}", '["v2:a:b"]', f'["v2:{_D}:{_D}"]', f'["v1:{_D}:{_D}", 1]'],
)
@pytest.mark.parametrize("answer", ["yes", "no", "[TPK: allow=once] go", "[TPK: cancel]"])
def test_a_question_of_another_version_refuses_every_reply(cfg, record, answer):
    hold = _run(cfg, _say("Question A.")).pending_id
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.execute("UPDATE pending_requests SET expired_question = ?", (record,))
        db.commit()
    for messages in ([_say(answer)], [_say("Question A."), _say(answer)]):
        outcome = _run(cfg, *messages)
        assert outcome.http_status == 402
        assert b"reply_target_uncertain" in (outcome.response_body or b"")
    row = PendingStore(cfg.audit_db_path).get_by_id(hold)
    assert row is not None and row.status == "pending"


# ── Compare and set ───────────────────────────────────────────────────────────


def test_a_stale_cancel_changes_no_newer_hold_or_grant(cfg):
    hold = _run(cfg, _say("Question A.")).pending_id
    store = PendingStore(cfg.audit_db_path)
    guard = ContextApprovals(store.path)

    def cancel(at: float) -> tuple[bool, str]:
        return store._cancel_hold(
            hold,
            revoke_session_approvals=True,
            require_open_transition=True,
            reply_revoke_scope=(session_key, grant),
            seen_at=at,
        )[:2]

    seen_at = time.time()
    session_key = scope_key("s", "", {})
    time.sleep(0.02)
    grant = _grant(store.path, "claude-opus-5-5", "s")
    # The grant is newer than the cancel, and goes only with a later one.
    assert cancel(seen_at) == (True, "hold_cancelled")
    assert guard.active(grant)
    # The hold is settled, so this cancel changes nothing at all.
    assert cancel(time.time() + 1) == (False, "hold_already_cancelled")
    assert guard.active(grant)
    guard.revoke_session(session_key, grant, session_id="s", seen_at=time.time() + 1)
    assert not guard.active(grant)


@pytest.mark.parametrize("answer", ["no", "[TPK: cancel]", "[TPK: cancel] and go on"])
def test_a_cancel_that_loses_the_race_is_refused(cfg, monkeypatch, answer):
    hold = _run(cfg, _say("Question A.")).pending_id
    store = PendingStore(cfg.audit_db_path)
    grant = _grant(store.path, "claude-opus-5-5", "s")
    original = PendingStore._cancel_hold

    def slow(self, pending_id, *args, **kwargs):
        store.consume(pending_id)
        return original(self, pending_id, *args, **kwargs)

    monkeypatch.setattr(PendingStore, "_cancel_hold", slow)
    outcome = _run(cfg, _say(answer))
    assert (outcome.kind, outcome.http_status) == ("block", 402)
    assert b"tokenpak_guard_hold_already_settled" in (outcome.response_body or b"")
    row = store.get_by_id(hold)
    assert row is not None and row.status == "consumed"
    assert ContextApprovals(store.path).active(grant)


# ── The turn itself ───────────────────────────────────────────────────────────


def _body(*messages: Any, field: str = "messages", **extra: Any) -> bytes:
    return json.dumps({field: list(messages), **extra}).encode()


def _text(text: str, kind: str = "text") -> dict[str, str]:
    return {"type": kind, "text": text}


def test_a_turn_has_one_identity_in_every_shape():
    blocks = {"role": "user", "content": [_text("A\n"), _text("yes")]}
    shapes = [
        _body(blocks),
        _body(_say("A"), _say("yes")),
        _body(_say("[TPK: allow=once] A"), _say("yes")),
        _body(_say("A"), {"role": "system", "content": "s"}, _say("yes")),
        _body(_say("<system-reminder>x</system-reminder>"), blocks),
        _body(
            {"role": "user", "content": [_text("A", "input_text"), _text("yes", "input_text")]},
            field="input",
        ),
    ]
    assert len({read_turn(shape).keys for shape in shapes}) == 1
    assert read_turn(_body(field="input", input="A")).keys == read_turn(_body(_say("A"))).keys
    for other in (_say("B"), {"role": "user", "content": [_text("A"), IMAGE]}):
        assert read_turn(_body(other)).keys[-1] != read_turn(_body(_say("A"))).keys[-1]


def test_a_turn_starts_behind_the_last_answer():
    answer = {"role": "assistant", "content": "ok"}
    turn = read_turn(_body(_say("old"), answer, _say("A"), _say("yes")))
    assert [part.text for part in turn.parts] == ["A", "yes"] and turn.newest
    assert not read_turn(_body(_say("A"), _say("yes"), answer)).newest
    assert read_turn(b"no json").keys == read_turn(b"[]").keys == ()


def test_the_turns_of_a_release_match_its_own_function():
    answer = {"role": "assistant", "content": "ok"}
    for extra in ({}, {"previous_response_id": "r1", "conversation": {"id": "c"}}):
        history = [_say("old"), answer, _say("[TPK: max=5] \u00c9"), _say("B")]
        body = _body(*history, _say("yes"), field="input", **extra)
        expected = [approval_turn(_body(*history[:end], field="input", **extra)) for end in (3, 4)]
        assert published_turns(body, read_turn(body))[:-1] == expected


def test_stripping_removes_each_directive_of_the_turn_only():
    answer = {"role": "assistant", "content": "ok"}
    old = _say("[TPK: max=5] old")
    blocks = [
        _text("[TPK: max=1] A"),
        _text("[TPK: cancel]"),
        _text("see [TPK: x]"),
        _text("[TPK: allow=once] go"),
    ]
    body = _body(old, answer, _say("[TPK: cancel]"), {"role": "user", "content": blocks})
    stripped = json.loads(strip_turn(body, read_turn(body)))["messages"]
    kept = {"role": "user", "content": [_text("A"), _text("see [TPK: x]"), _text("go")]}
    assert stripped == [old, answer, kept]
    plain = _body(_say("A"))
    assert strip_turn(plain, read_turn(plain)) is plain


def test_a_ceiling_survives_and_an_approval_does_not():
    tip = parse_directive("[TPK: allow=session max=5k_tokens reroute=skip] go")[0]
    limits = limits_of(tip)
    assert limits is not None
    assert (limits.max_tokens, limits.allow_scope, limits.reroute_skip) == (5000, None, False)
    assert not orchestrator._tip_acts(limits)
    assert limits_of(parse_directive("[TPK: allow=once] go")[0]) is None
    once = parse_directive("[TPK: allow=once max=9k_tokens] go")[0]
    lower = with_limits(once, limits)
    assert lower is not None and (lower.max_tokens, lower.allow_scope) == (5000, "once")
    reason = with_limits(parse_directive("[TPK: reason=x] go")[0], limits)
    assert reason is not None and reason.max_tokens == 5000 and not orchestrator._tip_acts(reason)


def test_r29_p2_2_the_history_is_read_once(monkeypatch):
    """The hashed bytes and the lookups grow with the turn, not with its square."""
    hashed = [0]
    original = hashlib.sha256

    class Counting:
        def __init__(self, data: bytes = b"", inner: Any = None) -> None:
            self.inner = inner or original()
            self.update(data)

        def update(self, data: bytes) -> None:
            hashed[0] += len(data)
            self.inner.update(data)

        def copy(self) -> "Counting":
            return Counting(inner=self.inner.copy())

        def digest(self) -> bytes:
            return self.inner.digest()

        def hexdigest(self) -> str:
            return self.inner.hexdigest()

    monkeypatch.setattr(_transition.hashlib, "sha256", Counting)
    data = {"type": "base64", "media_type": "image/png", "data": "A" * 524_288}
    costs = []
    for count in (128, 1_024):
        blocks = [{"type": "image", "source": data}, *(_text(f"part {n}") for n in range(count))]
        body = _body({"role": "user", "content": blocks})
        hashed[0] = 0
        turn = read_turn(body)
        published_turns(body, turn)
        assert len(turn.keys) == count + 1
        costs.append(hashed[0] - 524_288)
    assert 0 < costs[0] and costs[1] < 10 * costs[0]


def test_the_lookup_does_not_grow_with_the_turn(cfg, monkeypatch):
    _run(cfg, _say("Question A."))
    guard = ContextApprovals(Path(cfg.audit_db_path))
    body = _body({"role": "user", "content": [_text(f"part {n}") for n in range(300)]})
    turn = read_turn(body)
    calls: list[str] = []
    original = approvals._sqlite.query

    def query(path, sql, *args):
        calls.append(sql)
        return original(path, sql, *args)

    monkeypatch.setattr(approvals._sqlite, "query", query)
    assert guard.last_question(scope_key("s", "", {}), "k", turn, "s", body) == (0, {})
    assert len(calls) < 20


def test_a_reply_never_reaches_a_hold_opened_after_it(cfg):
    """Every path compares the time of the request with that of the hold."""
    hold = _run(cfg, _say("Question A.")).pending_id
    store = PendingStore(cfg.audit_db_path)
    row = store.get_by_id(hold)
    assert row is not None
    for answer in ("yes", "no", "[TPK: allow=once] go", "[TPK: cancel]"):
        body = _body(_say(answer))
        seen = (row.created_at - 1, "")
        found = orchestrator.prepare_inbound(
            body, "claude-opus-5-5", "s", {}, config=cfg, _seen=seen
        )
        assert found.outcome is not None and found.outcome.http_status == 402
        assert b"reply_target_uncertain" in (found.outcome.response_body or b"")
        after = store.get_by_id(hold)
        assert after is not None and after.status == "pending"


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_a_restart_keeps_the_question_of_each_hold(rig, monkeypatch, wrapped, reservations):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    first = rig()
    _error(first.post(_turn("Question A.")))
    assert first.post(_turn("Question A.", "no")).status_code == 200
    hold = _error(first.post(_turn("Question B.")))["pending_id"]
    first.proxy.stop()
    second = rig()
    second.url = first.url  # A hold goes only to the address that it was for.
    _refused(second, _turn("Question A.", "yes"), hold)
    assert second.post(_turn("Question B.", "yes")).status_code == 200
    assert (_status(second, hold), len(first.sent)) == ("consumed", 1)


# ── Review round 1 ────────────────────────────────────────────────────────────


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("split", [False, True], ids=["merged", "split"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize("shape", ["responses", "chat"])
def test_a_reply_in_another_conversation_leaves_the_same_question(
    rig, monkeypatch, wrapped, split, ended, shape
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()

    def ask(conversation: str, *texts: str):
        if shape == "chat":
            body = _turn(*texts, split=split)
            body["messages"][0]["content"] = f"Audit {conversation}."
            return r.post(body)
        body = _responses(*texts, previous_response_id=conversation)
        if split:
            body["input"][-1:] = [{"role": "user", "content": text} for text in texts]
        return r.post(body, path="/v1/responses")

    _error(ask("resp_1", "Question A."))
    assert ask("resp_1", "Question A.", "no").status_code == 200
    hold = _error(ask("resp_2", "Question A."))["pending_id"]
    if ended:
        _run_sql(r, "UPDATE pending_requests SET expires_at = 1 WHERE pending_id = ?", hold)
        assert PendingStore(r.dir / "guard.db").expire_old() == 1
    before = _tables(r)
    for answer in ("yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"):
        error = _error(ask("resp_1", "Question A.", answer))
        assert (error["reason"], error["pending_id"]) == ("reply_target_uncertain", hold)
        assert (_tables(r), r.sent) == (before, [])


def _with_file(texts: list[str], place: str) -> list[dict[str, Any]]:
    """The newest messages of the user, with a file behind the first of these texts."""
    image = {"type": "image_url", "image_url": {"url": "https://example.com/a"}}
    blocks: list[dict[str, Any]] = [{"type": "text", "text": text} for text in texts]
    if place == "own message":
        return [{"role": "user", "content": blocks}, {"role": "user", "content": [image]}]
    blocks.insert(len(blocks) - 1 if place == "before" else len(blocks), image)
    if place == "both":
        blocks.insert(len(blocks) - 2, image)
    return [{"role": "user", "content": blocks}]


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("place", ["before", "behind", "both", "own message"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize(
    "answer", ["[TPK: estimate=on] no", "[TPK: estimate=on] yes", "[TPK: cancel estimate=on]"]
)
def test_an_estimate_beside_a_file_changes_nothing(rig, monkeypatch, wrapped, place, ended, answer):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    hold = _error(r.post(_turn("Question A.")))["pending_id"]
    _grant(r.dir / "guard.db", "gpt-4o-mini")
    if ended:
        _run_sql(r, "UPDATE pending_requests SET expires_at = 1 WHERE pending_id = ?", hold)
        assert PendingStore(r.dir / "guard.db").expire_old() == 1
    before = _tables(r)
    body = _turn("x")
    body["messages"][-1:] = _with_file(["Question A.", answer], place)
    response = r.post(body)
    assert (_tables(r), r.sent) == (before, [])
    assert "Nothing was sent." in response.text


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("place", ["before", "behind", "both", "own message"])
def test_an_estimate_beside_a_file_after_a_settled_question_is_not_sent(
    rig, monkeypatch, wrapped, place
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    _error(r.post(_turn("Question A.")))
    assert r.post(_turn("Question A.", "yes")).status_code == 200
    r.sent.clear()
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    before = _tables(r)
    body = _turn("Question A.")
    body["messages"] += _with_file(["yes", "[TPK: estimate=on]"], place)
    response = r.post(body)
    assert (_tables(r), r.sent) == (before, [])
    assert "Nothing was sent." in response.text


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize(
    "answer, lookup",
    [
        ("[TPK: cancel]", "latest_hold"),
        ("[TPK: cancel] What is next?", "latest_hold"),
        ("no", "latest_hold"),
        ("yes", "earlier_hold"),
        ("[TPK: allow=once] go", "earlier_hold"),
    ],
)
def test_a_reply_leaves_a_hold_that_opened_after_it(rig, monkeypatch, wrapped, answer, lookup):
    """The lookup that takes a hold of another model or version runs after the reply came."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    original = getattr(PendingStore, lookup)
    opened: list[str] = []

    def late(self: PendingStore, session_id: str, *args: Any, **kwargs: Any):
        any_model = lookup == "earlier_hold" or kwargs.get("model") is None or answer == "no"
        if any_model and not opened:
            opened.append("")  # The next request looks for a hold too.
            model = "gpt-4o" if answer == "no" else "gpt-4o-mini"
            opened[0] = _error(r.post(_turn("Question B.", model=model)))["pending_id"]
            if lookup == "earlier_hold":
                _run_sql(r, "UPDATE pending_requests SET held_route = '', expired_question = NULL")
        return original(self, session_id, *args, **kwargs)

    monkeypatch.setattr(PendingStore, lookup, late)
    body = {**_request(), "messages": [{"role": "user", "content": answer}]}
    _error(r.post(body))
    assert (_status(r, opened[0]), r.sent) == ("pending", [])


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize(
    "at, value",
    [
        (1, "x"),
        (1, None),
        (2, "contents"),
        (2, ""),
        (3, -1),
        (3, True),
        (4, "x"),
        (4, None),
        (4, ...),
        (1, ...),
    ],
)
def test_a_damaged_question_record_refuses_every_reply(rig, monkeypatch, wrapped, ended, at, value):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    _error(r.post(_turn("Question A.")))
    if ended:
        _run_sql(r, "UPDATE pending_requests SET expires_at = 1")
        assert PendingStore(r.dir / "guard.db").expire_old() == 1
    record = json.loads(r.rows("pending_requests", "expired_question")[0])
    record[at:] = record[:0] if value is ... else [value, *record[at + 1 :]]
    _run_sql(r, "UPDATE pending_requests SET expired_question = ?", json.dumps(record))
    before = _tables(r)
    for answer in ("yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"):
        alone = {**_request(), "messages": [{"role": "user", "content": answer}]}
        merged, split = (_turn("Question A.", answer, split=split) for split in (False, True))
        for body in (alone, merged, split):
            _error(r.post(body))
            assert (_tables(r), r.sent) == (before, [])


@pytest.mark.needs_proxy
@WRAPPED
@pytest.mark.parametrize("split", [False, True], ids=["merged", "split"])
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go"])
@pytest.mark.parametrize("limit", ["1k_tokens", "$0.001"])
def test_the_limit_of_a_refused_approval_is_not_for_the_next_one(
    rig, monkeypatch, wrapped, split, answer, limit
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig()
    hold = _error(r.post(_turn("Question A.")))["pending_id"]
    for refused in (f"[TPK: max={limit}] yes", f"[TPK: allow=once max={limit}] go"):
        _error(r.post(_turn("Question A.", refused, split=split)))
    # A limit with other words is no approval, so it counts for the later reply.
    _error(r.post(_turn("Question A.", f"[TPK: max={limit}] Be brief.", answer, split=split)))
    assert (_status(r, hold), r.sent) == ("pending", [])
    assert r.post(_turn("Question A.", refused, answer, split=split)).status_code == 200
    assert (_status(r, hold), len(r.sent)) == ("consumed", 1)
