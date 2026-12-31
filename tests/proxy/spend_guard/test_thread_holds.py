# SPDX-License-Identifier: Apache-2.0
"""A hold and its answer belong to one thread, the conversation of one agent in a session.

A Codex sub-agent sends the ``session-id`` of its lead and its own ``thread-id``. The
header names are those of the client; no request of a real client was recorded here.
Claude Code marks a sub-agent with ``x-claude-code-agent-id``, and a request of that
agent never waits for an answer.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import (
    _CHUNK,
    _isolated,  # noqa: F401
    _Rig,
)
from tokenpak.proxy.tokenpak_guard import orchestrator

pytestmark = pytest.mark.needs_proxy

LEAD, A, B = "lead", "agent-a", "agent-b"
SMALL = "Write a haiku about autumn leaves."
CLIENTS = ["codex_responses", "codex_chat", "claude"]
#: What TokenPak 1.38.0 stored. The header of the file names the sessions.
PUBLISHED = Path(__file__).resolve().parents[2] / "fixtures/guard_threads_v1380.sql"
ALLOW, MAX = "[TPK: allow=once] go", "[TPK: max=30k_tokens] go"


@pytest.fixture(params=["0", "1"], ids=["reservations_off", "reservations_on"])
def reservations(request, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", request.param)
    return request.param


class _Client:
    """The agents of one session behind the proxy. An agent keeps no history here."""

    def __init__(self, rig: _Rig, kind: str) -> None:
        self.rig, self.kind = rig, kind
        self.session = LEAD  # The thread of a lead has the id of its session.
        self.http = httpx.Client(proxy=f"http://127.0.0.1:{rig.proxy.port}", timeout=30)

    def body(self, text: str, large: str = "") -> dict[str, Any]:
        """A request with this newest text, and with ``large`` one that is held."""
        texts = [("user", f"Audit {large}."), ("assistant", _CHUNK * 600)] if large else []
        if self.kind == "codex_responses":
            kinds = {"user": "input_text", "assistant": "output_text"}
            return {
                "model": "gpt-4o",
                "max_output_tokens": 16,
                "input": [
                    {"type": "message", "role": r, "content": [{"type": kinds[r], "text": t}]}
                    for r, t in [*texts, ("user", text)]
                ],
            }
        model = "claude-sonnet-4-5" if self.kind == "claude" else "gpt-4o"
        messages = [{"role": r, "content": t} for r, t in [*texts, ("user", text)]]
        return {"model": model, "max_tokens": 16, "messages": messages}

    def headers(self, agent: str) -> list[tuple[str, str]]:
        if self.kind == "claude":
            own = [] if agent == LEAD else [("X-Claude-Code-Agent-Id", agent)]
            return [("X-Claude-Code-Session-Id", LEAD), *own]
        return self.named(agent)

    def named(self, *agents: str) -> list[tuple[str, str]]:
        """The headers with the thread of each of these agents. None is an unnamed request."""
        threads = [self.session if agent == LEAD else agent for agent in agents]
        return [("session-id", self.session), *(("thread-id", name) for name in threads)]

    def post(self, body: dict[str, Any], headers: list[tuple[str, str]]) -> httpx.Response:
        paths = {"codex_responses": "/v1/responses", "claude": "/v1/messages"}
        path = paths.get(self.kind, "/v1/chat/completions")
        return self.http.post(
            f"http://127.0.0.1:{self.rig.upstream.server_address[1]}{path}",
            json=body,
            headers=[("Authorization", "Bearer " + "sk-" + "test"), *headers],
        )

    def ask(self, agent: str, text: str, large: str = "") -> httpx.Response:
        return self.post(self.body(text, large), self.headers(agent))

    def answer(self, agent: str, text: str, large: str = "", headers: Any = None):
        """Answer the held question of this agent, with its history as a client sends it."""
        large = large or agent
        body = self.body(f"Question of {agent}", large=large)
        key = "input" if self.kind == "codex_responses" else "messages"
        old = body[key][1]["content"]
        said = "ok" if isinstance(old, str) else [{**old[0], "text": "ok"}]
        body[key] += [{**body[key][1], "content": said}, self.body(text)[key][0]]
        return self.post(body, self.headers(agent) if headers is None else headers)

    def hold(self, agent: str) -> str:
        """Let the guard hold a request of this agent. The result is the id of the hold."""
        error = _error(self.ask(agent, f"Question of {agent}", large=agent))
        assert error["pending_id"]
        return error["pending_id"]

    def status(self) -> dict[str, str]:
        return dict(
            row.split() for row in self.rig.rows("pending_requests", "pending_id || ' ' || status")
        )

    def sql(self, *statement: Any) -> None:
        with closing(sqlite3.connect(self.rig.dir / "guard.db")) as conn, conn:
            conn.execute(*statement)

    def expire(self) -> None:
        self.sql("UPDATE pending_requests SET expires_at = ?", (time.time() - 1,))

    @property
    def sent(self) -> list[str]:
        return [raw.decode() for raw in self.rig.sent]


def _error(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 402, response.text[:300]
    return response.json()["error"]


@pytest.fixture
def client(tmp_path, monkeypatch: pytest.MonkeyPatch, reservations: str):
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    # The guard marks overdue holds every five minutes, which can be during any test.
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", time.time())
    made: list[_Rig] = []
    clients: list[_Client] = []

    def make(kind: str, published: str = "", hook: Any = None) -> _Client:
        """With ``published``, the agents go on in this session of TokenPak 1.38.0."""
        if published:
            with closing(sqlite3.connect(tmp_path / "guard.db")) as conn:
                conn.executescript(PUBLISHED.read_text(encoding="utf-8"))
                conn.execute("PRAGMA user_version = 2")
                # As in an upgrade within the lifetime of the hold that still waits.
                conn.execute(
                    "UPDATE pending_requests SET expires_at = ? WHERE status = 'pending'",
                    (time.time() + 600,),
                )
                conn.commit()
        made.append(_Rig(tmp_path, hook))
        c = _Client(made[-1], kind)
        clients.append(c)
        c.session = published or LEAD
        return c

    yield make
    for c in clients:
        c.http.close()
    for rig in made:
        rig.close()


@pytest.mark.parametrize("kind", CLIENTS)
def test_a_hold_of_the_lead_stops_no_sub_agent_and_gets_no_answer_from_one(client, kind):
    c = client(kind)
    held = c.hold(LEAD)
    for agent in (A, B):
        for text in (SMALL, "yes", "continue", "go ahead", "no"):
            assert c.ask(agent, text).status_code == 200, (agent, text)
            assert text in c.sent[-1] and "Audit lead" not in c.sent[-1]
    assert c.status() == {held: "pending"}
    before = len(c.sent)
    assert c.ask(LEAD, "yes").status_code == 200
    assert "Question of lead" in c.sent[-1]
    assert (len(c.sent), c.status()) == (before + 1, {held: "consumed"})


@pytest.mark.parametrize("kind", CLIENTS[:2])
def test_each_open_hold_gets_only_the_answer_of_its_own_thread(client, kind):
    c = client(kind)
    lead, a, b = (c.hold(agent) for agent in (LEAD, A, B))
    assert c.status() == dict.fromkeys((lead, a, b), "pending")
    assert _error(c.ask(LEAD, SMALL))["pending_id"] == lead
    assert c.answer(A, "no").status_code == 200
    assert c.sent == []
    assert c.status() == {lead: "pending", a: "discarded", b: "pending"}
    assert c.answer(B, "yes").status_code == 200
    assert c.status() == {lead: "pending", a: "discarded", b: "consumed"}
    assert c.answer(LEAD, "yes").status_code == 200
    assert ["Question of agent-b" in c.sent[0], "Question of lead" in c.sent[1]] == [True, True]
    assert len(c.sent) == 2


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("answer", ["yes", ALLOW, "no", "[TPK: cancel]"])
def test_two_open_holds_of_claude_code(client, answer, late):
    """Two conversations are two sessions. A sub-agent of one gets no hold and answers neither."""
    c = client("claude")
    sessions = {name: [("X-Claude-Code-Session-Id", name)] for name in (LEAD, "other")}
    held = {
        name: _error(c.post(c.body("Question.", large="same"), headers))["pending_id"]
        for name, headers in sessions.items()
    }
    assert held[LEAD] != held["other"]
    if late:
        c.expire()
    for name, headers in sessions.items():
        agent = [*headers, ("X-Claude-Code-Agent-Id", A)]
        assert _error(c.post(c.body("Question.", large="same"), agent))["pending_id"] is None
        c.answer(LEAD, answer, large="same", headers=agent)
    assert (c.status(), c.sent) == (dict.fromkeys(held.values(), "pending"), [])
    approved = answer in ("yes", ALLOW)
    for count, (name, other) in enumerate(((LEAD, "pending"), ("other", None)), 1):
        assert c.post(c.body(answer), sessions[name]).status_code == 200
        assert c.status()[held[name]] == ("consumed" if approved else "discarded")
        assert other is None or c.status()[held["other"]] == other
        assert len(c.sent) == (count if approved else 0)


@pytest.mark.parametrize("kind", CLIENTS[:2])
@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("questions", ["same", "different"])
def test_agents_with_the_same_answer(client, kind, questions, late):
    """Neither the repeat check nor the record of a used answer mixes the agents."""
    c = client(kind)

    def ask(agent: str) -> str:
        words = ("Go.", "one") if questions == "same" else (f"Question of {agent}", agent)
        return _error(c.ask(agent, words[0], large=words[1]))["pending_id"]

    held = {agent: ask(agent) for agent in (LEAD, A, B)}
    assert len(set(held.values())) == 3
    for agent in (A, LEAD, B):
        assert ask(agent) == held[agent]
    if late:
        c.expire()
    for count, agent in enumerate((A, B, LEAD), 1):
        assert c.ask(agent, "yes").status_code == 200
        assert (len(c.sent), c.status()[held[agent]]) == (count, "consumed")


@pytest.mark.parametrize("kind", CLIENTS)
@pytest.mark.parametrize("swept", [False, True])
def test_a_late_answer_still_counts_after_requests_of_other_agents(client, kind, swept):
    c = client(kind)
    held = c.hold(LEAD)
    c.expire()
    if swept:
        from tokenpak.proxy.tokenpak_guard.pending import PendingStore

        PendingStore(str(c.rig.dir / "guard.db")).expire_old()
    for agent, text in ((A, SMALL), (B, "yes"), (A, "no")):
        assert c.ask(agent, text).status_code == 200
    assert c.status()[held] == ("expired" if swept else "pending")
    _error(c.ask(A, "yes", large=A))  # It is new, and not approved by the hold of the lead.
    before = len(c.sent)
    assert c.answer(LEAD, "yes").status_code == 200
    assert (len(c.sent), c.status()[held]) == (before + 1, "consumed")


@pytest.mark.parametrize(
    ("ids", "text"),
    [
        ([], "yes"),
        ([], "no"),
        ([], "[TPK: cancel]"),
        ([""], "yes"),
        (["a b"], "no"),
        (["lead,agent-a"], "[TPK: cancel]"),
        (["lead", "agent-a"], "yes"),
        (["agent-a", "lead"], "no"),
    ],
)
def test_an_answer_without_one_thread_changes_nothing(client, ids, text):
    c = client("codex_responses")
    held = c.hold(LEAD)
    headers = [("session-id", LEAD), *(("thread-id", name) for name in ids)]
    response = c.post(c.body(text), headers)
    assert _error(response)["reason"] == "reply_target_uncertain"
    assert held not in response.text
    assert (c.sent, c.status()) == ([], {held: "pending"})
    if ids:  # A hold for a malformed id could get no answer.
        assert _error(c.post(c.body("Other", large="x"), headers))["pending_id"] is None
        assert c.status() == {held: "pending"}


@pytest.mark.parametrize("text", ["yes", "no", "[TPK: cancel]", "[TPK: allow=once]"])
def test_an_unnamed_answer_changes_nothing_while_a_named_hold_is_open(client, text):
    c = client("codex_responses")
    unnamed = [("session-id", LEAD)]
    own = _error(c.post(c.body("Question", large="x"), unnamed))["pending_id"]
    named = c.hold(A)
    assert _error(c.post(c.body(text), unnamed))["reason"] == "reply_target_uncertain"
    assert (c.sent, c.status()) == ([], {own: "pending", named: "pending"})
    assert c.answer(A, "no").status_code == 200
    assert c.post(c.body(text), unnamed).status_code == 200  # As before without a named hold.
    ends = "consumed" if text in ("yes", "[TPK: allow=once]") else "discarded"
    assert c.status() == {own: ends, named: "discarded"}
    assert len(c.sent) == (ends == "consumed")


@pytest.mark.parametrize("stored", ['["lead"]', '{"a": 1}', "1", "null"])
def test_a_stored_thread_that_is_no_text_is_damage(client, stored):
    c = client("codex_responses")
    held = c.hold(LEAD)
    c.sql(
        "UPDATE pending_requests SET raw_request_headers = "
        "json_set(raw_request_headers, '$.thread-id', json(?))",
        (stored,),
    )
    assert c.rig.rows("pending_requests", "json_type(raw_request_headers, '$.thread-id')") != [
        "text"
    ]
    response = c.ask(LEAD, "yes")
    assert _error(response)["reason"] == "reply_target_uncertain"
    assert (c.sent, c.status()) == ([], {held: "pending"})


def test_a_damaged_hold_stops_only_its_own_thread(client):
    c = client("codex_responses")
    c.hold(LEAD)
    c.sql("UPDATE pending_requests SET raw_request_blob = X'00'")
    assert c.ask(A, "yes").status_code == 200
    assert c.ask(A, "no").status_code == 200
    assert _error(c.ask(LEAD, "yes"))["reason"] == "reply_target_uncertain"
    assert (len(c.sent), c.rig.holds) == (2, ["pending"])


@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize("text", ["yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"])
def test_an_answer_needs_the_thread_and_the_conversation_field_of_its_hold(client, text, ended):
    """The header names the agent, and the body can name a conversation of the API."""
    c = client("codex_responses")
    body = {**c.body("Question", large="x"), "conversation": "conv_1"}
    held = _error(c.post(body, c.headers(A)))["pending_id"]
    if ended:
        c.expire()

    def answer(headers: Any, name: str, words: str = text, **other: str) -> httpx.Response:
        return c.post({**c.body(words), "conversation": name, **other}, headers)

    before = _rows(c)
    unnamed = [("session-id", LEAD)]
    for headers, name in ((c.headers(A), "conv_2"), (unnamed, "conv_1"), (unnamed, "conv_2")):
        assert _error(answer(headers, name))["reason"] == "reply_target_uncertain"
        if text == "[TPK: cancel]" and not ended:  # It reaches a hold of another model.
            assert _error(answer(headers, name, model="gpt-4o-mini"))["reason"]
        assert (c.sent, _rows(c)) == ([], before)
    # The words of another named thread are no answer to this hold, so they just go on.
    assert answer(c.headers(B), "conv_1", "yes").status_code == 200
    assert (len(c.sent), "Question" in c.sent[0]) == (1, False)
    assert c.status() == {held: "pending"}
    assert answer(c.headers(A), "conv_1").status_code == 200
    approved = text in ("yes", "[TPK: allow=once] go")
    assert c.status() == {held: "consumed" if approved else "discarded"}
    assert len(c.sent) == 1 + approved


def _rows(c: _Client) -> tuple[list[Any], ...]:
    names = ("pending_requests", "context_approvals", "expired_approval_uses")
    with closing(sqlite3.connect(c.rig.dir / "guard.db")) as conn:
        return tuple(conn.execute(f"SELECT * FROM {n} ORDER BY rowid").fetchall() for n in names)


def test_a_grant_and_a_used_directive_are_for_the_whole_session(client):
    c = client("codex_responses")
    assert c.ask(LEAD, "[TPK: allow=once] go", large="one").status_code == 200
    for agent in (LEAD, A):  # The same words approve nothing more, whoever sends them.
        assert _error(c.ask(agent, "[TPK: allow=once] go", large="one"))["pending_id"]
        assert c.ask(agent, "yes").status_code == 200
    assert len(c.sent) == 3
    assert c.ask(LEAD, "[TPK: allow=session] on", large="two").status_code == 200
    assert c.ask(B, "more", large="three").status_code == 200


@pytest.mark.parametrize("ids", [[A], [B], [A, A], [LEAD, LEAD], [""], []])
@pytest.mark.parametrize("words", [ALLOW, MAX], ids=["allow", "max"])
@pytest.mark.parametrize("upgraded", [False, True])
def test_a_used_directive_stays_used_after_an_upgrade_or_with_another_id(
    client, ids, words, upgraded
):
    first = LEAD if LEAD in ids else A
    session = f"{'lead' if first == LEAD else 'agent'}-{'allow' if words == ALLOW else 'max'}"
    c = client("codex_responses", session if upgraded else "")
    if not upgraded:
        assert c.ask(first, words, large="one").status_code == 200
    before = len(c.sent)
    assert c.post(c.body(words, large="one"), c.named(*ids)).status_code == 402
    assert len(c.sent) == before


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("upgraded", [False, True])
def test_a_used_reply_releases_no_other_hold(client, late, upgraded):
    """A client can send the request with the old "yes" again after its next question."""
    c = client("codex_responses", f"answered-{'late' if late else 'live'}" if upgraded else "")
    if not upgraded:
        c.hold(A)
        if late:
            c.expire()
        assert c.answer(A, "yes").status_code == 200
    other = _error(c.ask(A, "Another question", large="other"))["pending_id"]
    before = len(c.sent)
    assert c.answer(A, "yes").status_code == 402
    assert (len(c.sent), c.status()[other]) == (before, "pending")
    assert c.ask(A, "go ahead").status_code == 200
    assert (len(c.sent), c.status()[other]) == (before + 1, "consumed")


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
def test_an_earlier_version_still_knows_a_used_answer_after_a_rollback(client, late):
    """It looks for the records that 1.38.0 itself wrote for the same answer."""
    session = f"answered-{'late' if late else 'live'}"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(PUBLISHED.read_text(encoding="utf-8"))
        find = "SELECT scope_key, reply_hash FROM expired_approval_uses WHERE reply_hash LIKE 'reply:%'"
        written = set(conn.execute(find))
    c = client("codex_responses")
    c.session = session
    c.hold(A)
    if late:
        c.expire()
    assert c.answer(A, "yes").status_code == 200
    with closing(sqlite3.connect(c.rig.dir / "guard.db")) as conn:
        found = set(conn.execute(find))
    ((key, _), *_) = found
    known = {row for row in written if row[0] == key}
    assert len(known) == 2 and known < found


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
def test_the_record_for_an_earlier_version_counts_for_no_unnamed_client(client, late):
    """An unnamed "yes" answers its own hold after the same "yes" of a named thread."""
    c = client("codex_responses")
    for headers in (c.named(A), c.named()):
        asked = c.body(f"Question {len(c.sent)}", large=f"x{len(c.sent)}")
        held = _error(c.post(asked, headers))["pending_id"]
        if late:
            c.expire()
        before = len(c.sent)
        assert c.post(c.body("yes"), headers).status_code == 200
        assert (len(c.sent), c.status()[held]) == (before + 1, "consumed")


#: Which thread can answer a hold, by the thread of the hold.
OWNERS = {"named": A, "session": LEAD, "none": None, "published": A}


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("text", ["yes", "no", "[TPK: cancel]", ALLOW])
def test_which_thread_can_answer_a_hold(client, owner, late, text):
    """The thread of the hold against the thread of the reply."""
    published = ("ended" if late else "open") if owner == "published" else ""
    c = client("codex_responses", published)

    def names(agent: Any) -> list[tuple[str, str]]:
        return c.named(*([agent] if agent else []))

    def reply(agent: Any, words: str) -> httpx.Response:
        return c.post(c.body(words), names(agent))

    if published:
        stored = c.rig.rows("pending_requests", "session_id || ' ' || pending_id")
        held = dict(row.split() for row in stored)[published]
        url = f"http://127.0.0.1:{c.rig.upstream.server_address[1]}/v1/responses"
        c.sql(  # The provider had another port.
            "UPDATE pending_requests SET target_url = ?, "
            "held_route = replace(held_route, target_url, ?)",
            (url, url),
        )
    else:
        held = _error(c.post(c.body("Question", large="x"), names(OWNERS[owner])))["pending_id"]
        _expire(c, "swept" if late else "live")

    for asking in (None, B, A, LEAD):
        if asking == OWNERS[owner]:
            continue
        before, sent = _rows(c), len(c.sent)
        # A directive counts once in the session, so each agent has its own words.
        response = reply(asking, f"{text} {asking}" if text == ALLOW else text)
        if asking is None:  # It can be from the thread of the hold.
            assert _error(response)["reason"] == "reply_target_uncertain"
            assert (len(c.sent), _rows(c)) == (sent, before)
            continue
        # Another agent said it. It is no answer, and goes on as a message.
        assert response.status_code == 200, (asking, response.text)
        assert (len(c.sent), "question" in "".join(c.sent).lower()) == (
            sent + (text != "[TPK: cancel]"),
            False,
        )
        assert c.status()[held] == ("expired" if late else "pending")
    # The hold still waits for its own thread.
    sent, approved = len(c.sent), text not in ("no", "[TPK: cancel]")
    response = reply(OWNERS[owner], text)
    assert response.status_code == 200, response.text
    assert (len(c.sent) - sent, c.status()[held]) == (
        approved,
        "consumed" if approved else "discarded",
    )
    assert late or not approved or "question" in c.sent[-1].lower()


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("text", ["yes", "no", ALLOW])
def test_the_lead_answers_its_own_hold_and_not_a_newer_unnamed_one(client, text, late):
    c = client("codex_responses")
    own = c.hold(LEAD)
    unnamed = _error(c.post(c.body("Unnamed question", large="x"), c.named()))["pending_id"]
    if late:
        c.expire()
    assert c.ask(LEAD, text).status_code == 200
    ends = "discarded" if text == "no" else "consumed"
    assert c.status()[own] == ends and _waits(c, unnamed)
    assert "Unnamed question" not in "".join(c.sent)
    before = len(c.sent)
    assert c.post(c.body("yes"), c.named()).status_code == 200
    assert (len(c.sent), c.status()) == (before + 1, {own: ends, unnamed: "consumed"})


#: What a Codex request has behind the user text when a tool loop goes on.
TOOL = [
    {"type": "function_call", "call_id": "c1", "name": "inspect", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "c1", "output": "ok"},
]


@pytest.mark.parametrize("tool", [[], TOOL], ids=["text", "tool_result"])
@pytest.mark.parametrize("large", ["", "big"], ids=["small", "large"])
@pytest.mark.parametrize(
    "text",
    ["[TPK: allow=session]", "[TPK: allow=15m] go", "[TPK: bypass]", "[TPK: allow=once] Do this"],
)
def test_an_unnamed_approval_waits_until_the_named_hold_has_its_answer(client, text, large, tool):
    """It can be for the named hold, so it opens no grant and sends nothing."""
    c = client("codex_responses")
    held = c.hold(LEAD)
    before = _rows(c)
    body = c.body(text, large=large)
    body["input"] += tool
    error = _error(c.post(body, c.named()))
    assert error["reason"] == "reply_target_uncertain"
    assert "answer yes or no in the thread" in error["message"]
    assert (c.sent, _rows(c)) == ([], before)
    assert c.answer(LEAD, "no").status_code == 200
    assert c.post(body, c.named()).status_code == 200
    # Without a text or the result of a tool, nothing is left to send.
    sent = int(bool(tool) or not text.endswith("]"))
    assert (len(c.sent), c.status()) == (sent, {held: "discarded"})


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize(
    "text", [ALLOW, "[TPK: allow=session max=1k_tokens] go", "[TPK: bypass] go", MAX]
)
def test_an_accepted_unnamed_tool_loop_goes_on_beside_a_named_hold(client, text, late):
    """Its directive came before the hold, so it is no answer to it.

    The hold is above the ceiling of the session grant, so it ended that grant.
    """
    c = client("codex_responses")
    body = c.body(text)
    assert c.post(body, c.named()).status_code == 200
    held = c.hold(LEAD)
    if late:
        c.expire()
    before = _rows(c)
    body["input"] += TOOL
    assert c.post(body, c.named()).status_code == 200
    assert (len(c.sent), _rows(c)) == (2, before)
    assert c.answer(LEAD, "yes").status_code == 200
    assert c.status() == {held: "consumed"}


def _switch(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
    """A transform that sends the requests for one model to another one."""
    data = json.loads(body)
    data["model"] = data["model"].replace("gpt-4o", "gpt-4o-mini")
    return json.dumps(data).encode(), 100, 100, 0


@pytest.mark.parametrize("before", ["no_hold", "live", "late"])
@pytest.mark.parametrize("words", ["allow=session", "allow=15m"])
@pytest.mark.parametrize("hook", [None, _switch], ids=["same_model", "other_model"])
def test_an_unnamed_grant_goes_on_beside_a_named_hold(client, words, before, hook):
    """The grant, also of an expired hold, is for the model that the transform chose."""
    c = client("codex_responses", hook=hook)
    body = c.body("Question", large="x")
    if before != "no_hold":
        _error(c.post(body, c.named()))
    if before == "late":
        c.expire()
    body["input"] += c.body(f"[TPK: {words}] go")["input"]
    assert c.post(body, c.named()).status_code == 200
    other = {**c.body("Question of the agent", large="y"), "model": "gpt-4-turbo"}
    held = _error(c.post(other, c.named(A)))["pending_id"]
    body["input"] += TOOL
    assert c.post(body, c.named()).status_code == 200
    # The same text with a new reply in front of the tool result is another directive.
    body["input"][-3:-2] = c.body(f"[TPK: {words}] go on")["input"]
    assert _error(c.post(body, c.named()))["reason"] == "reply_target_uncertain"
    assert (len(c.sent), c.status()[held]) == (2, "pending")


def _switching(on: list[bool]) -> Any:
    return lambda *a: _switch(*a) if on[0] else (a[0], 100, 100, 0)


@pytest.mark.parametrize("first", [False, True], ids=["to_other_model", "from_other_model"])
@pytest.mark.parametrize(
    ("words", "ended"),
    [
        ("allow=15m", "active"),
        ("allow=session", "active"),
        ("allow=15m", "expired"),
        ("allow=15m", "cancelled"),
        ("allow=session", "cancelled"),
        ("allow=15m max=$0.07", "consumed"),
        ("allow=session max=$0.07", "consumed"),
    ],
)
def test_an_unnamed_directive_opens_no_grant_for_another_model(client, words, ended, first):
    """The model of its first request had the grant. The transform now chooses another one."""
    on = [first]
    c = client("codex_responses", hook=_switching(on))
    body = c.body(f"[TPK: {words}] go", large="x")
    assert c.post(body, c.named()).status_code == 200
    if ended == "expired":
        c.sql("UPDATE context_approvals SET expires_at = ?", (time.time() - 1,))
    elif ended == "cancelled":
        assert c.post(c.body("[TPK: cancel]"), c.named()).status_code == 200
    elif ended == "consumed":
        c.sql("UPDATE context_approvals SET remaining_cost = 0")
    other = {**c.body("Question of the agent", large="y"), "model": "gpt-4-turbo"}
    held = _error(c.post(other, c.named(A)))["pending_id"]
    before, sent = _rows(c), len(c.sent)
    on[0] = not first
    body["input"] += TOOL
    assert _error(c.post(body, c.named()))["reason"] == "reply_target_uncertain"
    assert (_rows(c), len(c.sent), c.status()[held]) == (before, sent, "pending")
    assert c.rig.rows("budget_reservations", "status").count("active") == 0


@pytest.mark.parametrize("on", [[False], [True]], ids=["same_model", "other_model"])
@pytest.mark.parametrize("words", ["allow=once", "bypass", "allow=15m", "allow=session"])
def test_a_used_directive_is_no_answer_to_a_named_hold(client, words, on):
    """Its small tool loop goes on for the model that the transform chose, and gets no approval."""
    c = client("codex_responses", hook=_switching(on))
    body = c.body(f"[TPK: {words}] go")
    assert c.post(body, c.named()).status_code == 200
    other = {**c.body("Question of the agent", large="y"), "model": "gpt-4-turbo"}
    held = _error(c.post(other, c.named(A)))["pending_id"]
    grants = c.rig.rows("context_approvals", "scope_key")
    body["input"] += TOOL
    assert c.post(body, c.named()).status_code == 200
    assert (len(c.sent), c.status()) == (2, {held: "pending"})
    assert c.rig.rows("context_approvals", "scope_key") == grants


@pytest.mark.parametrize("words", ["allow=once", "bypass"])
def test_a_used_one_request_directive_approves_no_request_for_another_model(client, words):
    on = [False]
    c = client("codex_responses", hook=_switching(on))
    body = c.body(f"[TPK: {words}] go", large="x")
    assert c.post(body, c.named()).status_code == 200
    other = {**c.body("Question of the agent", large="y"), "model": "gpt-4-turbo"}
    held = _error(c.post(other, c.named(A)))["pending_id"]
    on[0] = True
    body["input"] += TOOL
    _error(c.post(body, c.named()))
    assert (len(c.sent), c.status()[held]) == (1, "pending")


def _long_loop(body: dict[str, Any]) -> dict[str, Any]:
    """The tool loop of ``body`` with a result that needs an approval."""
    return {**body, "input": [*body["input"], TOOL[0], {**TOOL[1], "output": "word " * 16_000}]}


@pytest.mark.parametrize("hook", [None, _switch], ids=["same_model", "other_model"])
@pytest.mark.parametrize("named", [False, True], ids=["alone", "beside_a_named_hold"])
@pytest.mark.parametrize("cancel", [False, True], ids=["renewed", "cancelled"])
@pytest.mark.parametrize(
    ("limit", "status"),
    [("max=1k_tokens", 402), ("max=$0.002", 402), ("max=90k_tokens", 200), ("max=$1", 200)],
)
def test_a_used_directive_gets_only_the_limit_of_a_newer_grant(
    client, limit, status, cancel, named, hook
):
    c = client("codex_responses", hook=hook)
    first, newer = c.body("[TPK: allow=15m] go"), c.body(f"[TPK: allow=session {limit}] short")
    assert c.post(first, c.named()).status_code == 200
    if cancel:
        assert c.post(c.body("[TPK: cancel]"), c.named()).status_code == 200
    time.sleep(0.05)  # The clock of Windows has steps of 16 ms.
    assert c.post(newer, c.named()).status_code == 200
    if named:
        other = {**c.body("Question of the agent", large="y"), "model": "gpt-4-turbo"}
        _error(c.post(other, c.named(A)))
    money, sent = c.rig.rows("context_approvals", "remaining_cost"), len(c.sent)
    assert c.post(_long_loop(first), c.named()).status_code == status
    assert len(c.sent) == sent + (status == 200)
    left = c.rig.rows("context_approvals", "remaining_cost")
    if status == 402:
        assert left == []  # As for each request above the limit of the grant.
    else:
        assert left[0] < money[0] if "$" in limit else left == money == [None]
        assert c.post(_long_loop(newer), c.named()).status_code == 200


@pytest.mark.parametrize("hook", [None, _switch], ids=["same_model", "other_model"])
@pytest.mark.parametrize("words", ["allow=15m max=$1", "allow=session max=90k_tokens"])
@pytest.mark.parametrize("agent", [None, LEAD, A], ids=["unnamed", "lead", "agent"])
@pytest.mark.parametrize("late", [False, True], ids=["at_once", "late_answer"])
def test_the_tool_loop_of_the_newest_grant_goes_on(client, words, agent, late, hook):
    """The older grant had ended or not, and an answer to an expired hold opens one too."""
    c = client("codex_responses", hook=hook)
    headers = c.named() if agent is None else c.named(agent)
    assert c.post(c.body("[TPK: allow=session] older"), headers).status_code == 200
    if late:
        assert c.post(c.body("[TPK: cancel]"), headers).status_code == 200
        _error(c.post(c.body("Question", large="x"), headers))
        c.expire()
    time.sleep(0.05)
    body = c.body(f"[TPK: {words}] go", large="x" if late else "")
    assert c.post(body, headers).status_code == 200
    grants = c.rig.rows("context_approvals", "remaining_cost")
    for _ in range(2):
        assert c.post(_long_loop(body), headers).status_code == 200
    assert c.rig.rows("context_approvals", "remaining_cost") == grants


@pytest.mark.parametrize("agent", [LEAD, A])
def test_a_used_directive_of_one_thread_gets_the_newer_grant_of_another(client, agent):
    c = client("codex_responses")
    first = c.body("[TPK: allow=15m] go")
    assert c.post(first, c.named(agent)).status_code == 200
    assert c.post(_long_loop(first), c.named(agent)).status_code == 200
    time.sleep(0.05)
    newer = c.body("[TPK: allow=session max=1k_tokens] short")
    assert c.post(newer, c.named(B)).status_code == 200
    _error(c.post(_long_loop(first), c.named(agent)))
    assert len(c.sent) == 3


@pytest.mark.parametrize(("limit", "status"), [("max=1k_tokens", 402), ("max=$1", 200)])
def test_a_sub_agent_uses_the_newer_grant_of_the_lead(client, limit, status):
    """The directive in its own text approves nothing, before and after the newer grant."""
    c = client("claude")
    text = "[TPK: allow=15m] " + "word " * 16_000
    assert c.ask(LEAD, "[TPK: allow=15m] go").status_code == 200
    assert c.ask(A, text).status_code == 200
    time.sleep(0.05)
    assert c.ask(LEAD, f"[TPK: allow=session {limit}] short").status_code == 200
    assert c.ask(A, text).status_code == status
    assert len(c.rig.rows("context_approvals", "scope_key")) == 1


@pytest.mark.parametrize("renewed", [False, True], ids=["first", "renewed"])
def test_the_grant_of_an_older_version_goes_on_after_the_upgrade(client, renewed):
    """TokenPak 1.38.0 kept the time of the first grant of a model when another one followed."""
    c = client("codex_responses")
    body = c.body("[TPK: allow=session max=$1] go")
    assert c.post(body, c.named()).status_code == 200
    if renewed:
        c.sql(
            "UPDATE expired_approval_uses SET used_at = used_at - 60 WHERE reply_hash LIKE 'grant:%'"
        )
    before = c.rig.rows("context_approvals", "remaining_cost")
    assert c.post(_long_loop(body), c.named()).status_code == 200
    # Then the request uses the grant as one without the directive does.
    charged = c.rig.rows("context_approvals", "remaining_cost") != before
    assert charged == renewed


@pytest.mark.parametrize("ended", ["", "cancelled", "late"])
@pytest.mark.parametrize("words", ["allow=session", "allow=15m", "allow=once", "bypass"])
def test_a_refused_directive_starts_no_unnamed_tool_loop(client, words, ended):
    """The guard saw it, but its request was held. The same text without a thread is refused."""
    c = client("codex_responses")
    body = c.body(f"[TPK: {words} max=10k_tokens] go")
    body["input"] += TOOL
    body["max_output_tokens"] = 12000
    own = _error(c.post(body, c.named(A)))["pending_id"]
    if ended == "cancelled":
        assert c.ask(A, "no").status_code == 200
        own = c.hold(B)
    elif ended == "late":
        c.expire()
    before = _rows(c)
    body["max_output_tokens"] = 16
    assert _error(c.post(body, c.named()))["reason"] == "reply_target_uncertain"
    assert (c.sent, _rows(c)) == ([], before)
    assert c.status()[own] in ("pending", "expired")


@pytest.mark.parametrize("tool", [[], TOOL], ids=["text", "tool_result"])
@pytest.mark.parametrize(
    "text",
    ["[TPK: max=30k_tokens] Do this", "[TPK: allow=session estimate=on] go"],
    ids=["max", "estimate"],
)
def test_an_unnamed_limit_or_estimate_is_no_answer_to_a_named_hold(client, text, tool):
    """A limit approves only its own request, and an estimate approves nothing."""
    c = client("codex_responses")
    held = c.hold(LEAD)
    before = _rows(c)
    body = c.body(text)
    body["input"] += tool
    assert c.post(body, c.named()).status_code == 200
    assert "Question" not in "".join(c.sent)
    assert (len(c.sent), c.status()) == (int("max" in text), {held: "pending"})
    assert "max" in text or _rows(c) == before
    assert c.answer(LEAD, "yes").status_code == 200
    assert "Question of lead" in c.sent[-1] and c.status() == {held: "consumed"}


#: The first answer of a client without threads, and whether its hold had ended.
FIRST = [("yes", False), ("yes", True), ("[TPK: allow=once] yes", True), (ALLOW, True)]
#: How many records its two answers leave, by the second answer and in the order of
#: FIRST. Measured before a hold had a thread, which must change nothing here.
RECORDS = {
    "yes": (4, 5, 9, 9),
    "[TPK: allow=once] yes": (9, 10, 7, 12),
    "[TPK: allow=session] yes": (10, 11, 13, 13),
    "[TPK: bypass] yes": (9, 10, 12, 12),
    "[TPK: max=30k_tokens] yes": (9, 10, 12, 12),
    "ok": (6, 7, 9, 9),
    "no": (5, 6, 8, 8),
    ALLOW: (9, 10, 12, 7),
}


@pytest.mark.parametrize("kind", CLIENTS)
@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("n", range(len(FIRST)), ids=["yes", "late_yes", "allow_yes", "allow_go"])
def test_a_client_without_threads_can_answer_its_next_question(client, kind, n, late):
    """Only the same text again is a used reply."""
    c = client(kind)
    first, ended = FIRST[n]
    records = 0
    for second, counts in RECORDS.items():
        session = f"s{list(RECORDS).index(second)}"
        name = "X-Claude-Code-Session-Id" if kind == "claude" else "session-id"

        def send(text: str, large: str = "") -> httpx.Response:
            return c.post(c.body(text, large), [(name, session)])

        one = _error(send("Question one", "one"))["pending_id"]
        if ended:
            c.expire()
        assert send(first).status_code == 200
        two = _error(send("Question two", "two"))["pending_id"]
        if late:
            c.expire()
        sent, used = len(c.sent), second == first
        response = send(second)
        assert response.status_code == (402 if used and not late else 200), second
        waits = "discarded" if late else "pending"
        ends = waits if used else "discarded" if second == "no" else "consumed"
        assert (c.status()[one], c.status()[two]) == ("consumed", ends), second
        released = [] if second == "no" or (used and not late) else [not late]
        assert ["Question two" in raw for raw in c.sent[sent:]] == released, second
        extra = int(late and second in ("yes", "ok") and not used)
        # Each approval of an expired hold also has a mark, so that no answer offers it again.
        extra += int(ended) + int(late and second != "no" and not used)
        stored = len(_rows(c)[2])
        assert stored - records == counts[n] + extra, second
        records = stored


def test_an_estimate_of_a_sub_agent_changes_no_hold(client):
    c = client("codex_responses")
    held = c.hold(LEAD)
    assert c.ask(A, "[TPK: estimate=on] yes", large=A).status_code == 200
    assert (c.sent, c.status()) == ([], {held: "pending"})


@pytest.mark.parametrize("limit", ["SESSION_BLOCK_COST_USD", "ROLLING_PER_FLEET_COST_USD"])
def test_limits_count_all_agents_of_the_session(client, monkeypatch, limit):
    """The spend of the lead and one sub-agent, each below the limit, stops the other one."""
    c = client("codex_chat")
    costs: list[float] = []
    for count, agent in enumerate((LEAD, A), 1):
        assert c.ask(agent, SMALL).status_code == 200
        deadline = time.monotonic() + 10
        while len(costs) < count and time.monotonic() < deadline:
            time.sleep(0.05)
            costs = _costs(c)
        assert len(costs) == count
    most = 0.75 * sum(costs)
    assert 0 < max(costs) < most
    monkeypatch.setenv(f"TOKENPAK_GUARD_{limit}", str(most))
    _error(c.ask(B, SMALL))
    assert len(c.sent) == 2


def _costs(c: _Client) -> list[float]:
    with closing(sqlite3.connect(c.rig.dir / "monitor.db")) as conn:
        query = "SELECT estimated_cost FROM requests WHERE session_id = ? AND output_tokens > 0"
        return [row[0] for row in conn.execute(query, (LEAD,))]


def _waits(c: _Client, hold_id: str) -> bool:
    """The sweep of the proxy can mark a due hold at any moment. It still waits."""
    return c.status()[hold_id] in ("pending", "expired")


def _expire(c: _Client, ended: str) -> None:
    if ended != "live":
        c.expire()
    if ended == "swept":
        from tokenpak.proxy.tokenpak_guard.pending import PendingStore

        PendingStore(str(c.rig.dir / "guard.db")).expire_old()


@pytest.mark.parametrize("ended", ["live", "due", "swept"])
@pytest.mark.parametrize("text", ["yes", "[TPK: allow=once] go", "no", "[TPK: cancel]"])
def test_a_hold_of_a_tool_result_keeps_its_thread(client, text, ended):
    """It has no text of the user, so its thread and its conversation find the answer."""
    c = client("codex_responses")
    result = {"type": "function_call_output", "call_id": "call_1", "output": "word " * 16_000}
    asked = {**c.body(""), "conversation": "conv_1", "input": [result]}
    held = _error(c.post(asked, c.headers(A)))["pending_id"]
    _expire(c, ended)
    (stored,) = c.rig.rows("pending_requests", "raw_request_headers")
    assert json.loads(stored)["thread-id"] == A

    def answer(headers: Any, name: str, words: str = text) -> httpx.Response:
        return c.post({**c.body(words), "conversation": name}, headers)

    before = _rows(c)
    for headers, name in ((c.headers(A), "conv_2"), ([("session-id", LEAD)], "conv_1")):
        assert _error(answer(headers, name))["reason"] == "reply_target_uncertain"
        assert c.sent == [] and _waits(c, held)
        assert ended == "due" or _rows(c) == before
    assert answer(c.headers(B), "conv_1", "yes").status_code == 200
    assert (len(c.sent), "call_1" in c.sent[0], _waits(c, held)) == (1, False, True)
    assert answer(c.headers(A), "conv_1").status_code == 200
    approved = text in ("yes", "[TPK: allow=once] go")
    assert c.status() == {held: "consumed" if approved else "discarded"}
    assert len(c.sent) == 1 + approved


@pytest.mark.parametrize("ended", ["due", "swept"])
def test_a_larger_late_answer_replaces_only_the_hold_of_its_thread(client, ended):
    c = client("codex_responses")
    held = {agent: c.hold(agent) for agent in (A, B)}
    _expire(c, ended)

    def larger(agent: str, words: str) -> str:
        """The late answer to the question of A, too large for its approval."""
        body = c.body(f"Question of {A}", large=A)
        said = {**body["input"][1], "content": [{"type": "output_text", "text": "ok"}]}
        body["input"] += [said, *c.body(words)["input"]]
        body["instructions"] = "word " * 20_000
        return _error(c.post(body, c.headers(agent)))["pending_id"]

    # A third agent sends the same words. That is a new question, and no answer.
    other = larger("agent-c", "yes")
    assert _waits(c, held[A]) and _waits(c, held[B])
    new = larger(A, "ok")
    assert len({*held.values(), other, new}) == len(c.status()) == 4
    assert c.status()[held[A]] == "discarded" and _waits(c, held[B])
    assert (c.status()[other], c.status()[new]) == ("pending", "pending")
    assert c.sent == []
    assert c.answer(B, "yes").status_code == 200
    assert (len(c.sent), c.status()[held[B]]) == (1, "consumed")
