# SPDX-License-Identifier: Apache-2.0
"""Held Gemini requests: each answer, a lead and two sub-agents, late answers, the handoff.

A request of the Gemini API names no conversation and no agent. So the guard can never

- hold it for an answer, if the user did not configure ``X-TokenPak-Session``. Then nothing
  is sent for a "yes", because no hold is there that it can belong to,
- know that it is from a sub-agent, or tell two agents of one configured session apart. The
  guide says that they are one thread, and that each agent needs a session of its own.

A handoff reads ``contents`` as the messages of another client. So a Gemini hold moves into a
new session under the same rules: a preview, one confirmation of the user, and no send.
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

from tests.proxy.test_handoff_mode import run_command
from tests.security.test_dlp import _key
from tokenpak.proxy import _handoff_seed, held_route
from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing

pytestmark = pytest.mark.needs_proxy

MODEL = "gemini-2.5-pro"
ACTIONS = ["generateContent", "streamGenerateContent?alt=sse", "streamGenerateContent"]
LEAD, A, B = "lead", "agent-a", "agent-b"
AGENTS = (LEAD, A, B)
#: 12,000 tokens. The limit below is 1% of the window, about 10,500 tokens.
LARGE = "word " * 9_600
SMALL = "Write a haiku about autumn leaves."
ALLOW, CANCEL = "[TPK: allow=once] go", "[TPK: cancel]"
FIXED = {
    "systemInstruction": {"parts": [{"text": "You are a coding agent."}]},
    "tools": [
        {
            "functionDeclarations": [
                {
                    "name": "read_file",
                    "description": "Read a file.",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                }
            ]
        }
    ],
    "generationConfig": {"temperature": 0, "maxOutputTokens": 16},
}


def user(*parts: Any) -> dict[str, Any]:
    return {"role": "user", "parts": [{"text": p} if isinstance(p, str) else p for p in parts]}


def model(*parts: Any) -> dict[str, Any]:
    return {**user(*parts), "role": "model"}


CALL = {"functionCall": {"name": "read_file", "args": {"path": "ledger.py"}}}


def result(text: str) -> dict[str, Any]:
    return user({"functionResponse": {"name": "read_file", "response": {"output": text}}})


def asked(agent: str) -> list[dict[str, Any]]:
    """The conversation of an agent. A tool result in it is above the limit."""
    read = [user(f"Audit of {agent}"), model("I read it.", CALL), result(LARGE), model("Done.")]
    return [*read, user(f"Question of {agent}")]


class _Gemini:
    """Agents that send each request with their whole conversation, as the API needs it."""

    def __init__(self, server: Any, folder: Path) -> None:
        self.server, self.folder, self.action = server, folder, ACTIONS[0]

    def configure(self, **reroute: Any) -> None:
        text = json.dumps({"reroute": reroute})
        (self.folder / "config.json").write_text(text, encoding="utf-8")

    def send(self, contents: list[dict[str, Any]], session: str | None, more: Any = FIXED) -> Any:
        headers = {"x-goog-api-key": "synthetic-key", "X-Goog-Api-Client": "fixture"}
        if session:
            headers["X-TokenPak-Session"] = session
        path = f"/v1beta/models/{MODEL}:{self.action}"
        return self.server.send("POST", path, {"contents": contents, **more}, headers)

    def hold(self, agent: str, session: str) -> str:
        found = error(self.send(asked(agent), session))
        assert found["pending_id"] and found["requires_approval"]
        return found["pending_id"]

    def answer(self, agent: str, text: str, session: str | None) -> Any:
        """The answer of the user in the conversation of this agent."""
        return self.send([*asked(agent), model("ok"), user(text)], session)

    def say(self, text: str, session: str | None) -> Any:
        """A short new conversation, such as the one of a sub-agent."""
        return self.send([user(text)], session)

    @property
    def sent(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.server.received]

    def rows(self, query: str) -> list[Any]:
        with closing(sqlite3.connect(self.folder / "guard.db")) as conn:
            return conn.execute(query).fetchall()

    def status(self) -> dict[str, str]:
        return dict(self.rows("SELECT pending_id, status FROM pending_requests"))

    def sql(self, *statement: Any) -> None:
        with closing(sqlite3.connect(self.folder / "guard.db")) as conn, conn:
            conn.execute(*statement)

    def expire(self, swept: bool = False) -> None:
        self.sql("UPDATE pending_requests SET expires_at = ?", (time.time() - 1,))
        if swept:
            assert PendingStore(str(self.folder / "guard.db")).expire_old()

    def stored(self) -> list[Path]:
        """The files of confirmed or unfinished transfers."""
        return sorted(path for path in self.folder.rglob("transfers/*") if path.is_file())

    def open_reservations(self) -> int:
        assert self.server.monitor.flush(timeout=20)
        if not self.rows("SELECT 1 FROM sqlite_master WHERE name = 'budget_reservations'"):
            return 0
        ((count,),) = self.rows("SELECT count(*) FROM budget_reservations WHERE status = 'active'")
        return count


def error(response: Any) -> dict[str, Any]:
    assert response.status == 402, response.body[:300]
    return json.loads(response.body)["error"]


def _provider(request: httpx.Request) -> httpx.Response:
    answer = {
        "candidates": [{"content": model("hi"), "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 6},
    }
    raw, url = json.dumps(answer).encode(), str(request.url)
    if ":streamGenerateContent" not in url:
        return httpx.Response(200, json=answer)
    if "alt=sse" in url:
        kind, raw = "text/event-stream", b"data: " + raw + b"\r\n\r\n"
    else:
        kind, raw = "application/json", b"[" + raw + b"]"
    return httpx.Response(200, stream=httpx.ByteStream(raw), headers={"content-type": kind})


@pytest.fixture(params=["0", "1"], ids=["reservations_off", "reservations_on"])
def gemini(request, tmp_path, monkeypatch):
    settings = {
        "TOKENPAK_GUARD_ENABLED": "1",
        "TOKENPAK_GUARD_RESERVATIONS_ENABLED": request.param,
        "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT": "1",
        "TOKENPAK_GUARD_AUDIT_DB": str(tmp_path / "guard.db"),
        "TOKENPAK_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_MONITOR_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_UPSTREAM_RETRIES": "1",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    for name in ("ENABLED", "MODE", "HANDOFF_MODE"):
        monkeypatch.delenv(f"TOKENPAK_REROUTE_{name}", raising=False)
    # The offer does not depend on the speed of the machine.
    monkeypatch.setattr(held_route, "_RECOMMENDATION_SECONDS", 60.0)
    # The guard marks overdue holds every five minutes, which can be during any test.
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", time.time())
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()
    server = request.getfixturevalue("recording_proxy")
    server.answer = _provider
    yield _Gemini(server, tmp_path)
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()


def held_text(agent: str) -> dict[str, Any]:
    """The request that waits, as the provider has to get it."""
    return {"contents": asked(agent), **FIXED}


# ---------------------------------------------------------------------------
# One conversation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("text", ["yes", "continue", ALLOW])
def test_an_approval_sends_the_held_request_once(gemini, action, text):
    gemini.action = action
    held = gemini.hold(LEAD, "one")
    assert (gemini.sent, gemini.open_reservations()) == ([], 0)
    assert gemini.answer(LEAD, text, "one").status == 200
    assert gemini.sent == [held_text(LEAD)]  # Also each function call and its result.
    assert str(gemini.server.received[0].url).endswith(f"/v1beta/models/{MODEL}:{action}")
    assert gemini.status() == {held: "consumed"}
    # The client sends the same answer again, for example after a lost connection.
    assert gemini.answer(LEAD, text, "one").status == 402
    assert (len(gemini.sent), gemini.status()[held]) == (1, "consumed")
    assert gemini.open_reservations() == 0


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("text", ["no", CANCEL])
def test_a_refusal_sends_nothing_and_ends_the_hold(gemini, action, text):
    gemini.action = action
    held = gemini.hold(LEAD, "one")
    response = gemini.answer(LEAD, text, "one")
    assert response.status == 200 and b"cancelled the held request" in response.body
    assert (gemini.sent, gemini.status()) == ([], {held: "discarded"})
    # A "yes" after it finds no hold. It is an ordinary message without the old request.
    assert gemini.say("yes", "one").status == 200
    assert gemini.sent == [{"contents": [user("yes")], **FIXED}]
    # The same question can be held again. For 30 seconds the guard repeats its first answer.
    gemini.sql("UPDATE pending_requests SET created_at = created_at - 60")
    assert gemini.hold(LEAD, "one") != held
    assert (len(gemini.sent), gemini.open_reservations()) == (1, 0)


@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
@pytest.mark.parametrize("text", ["yes", ALLOW, "no", CANCEL])
def test_a_late_answer_counts_once(gemini, text, swept):
    """The answer has the whole conversation, so it approves the request that it is in."""
    held = gemini.hold(LEAD, "one")
    gemini.expire(swept)
    approved = text in ("yes", ALLOW)
    assert gemini.answer(LEAD, text, "one").status == 200
    assert [sent["contents"][:5] for sent in gemini.sent] == [asked(LEAD)] * approved
    assert gemini.status() == {held: "consumed" if approved else "discarded"}
    if approved:
        error(gemini.answer(LEAD, text, "one"))
    assert (len(gemini.sent), gemini.open_reservations()) == (approved, 0)


def test_the_result_of_a_function_can_be_held_and_never_answers(gemini):
    """The request of a tool loop ends with a function response and not with words."""
    loop = [user("Audit"), model(CALL), result(LARGE)]
    held = error(gemini.send(loop, "one"))["pending_id"]
    for words in ("yes", ALLOW, "no", CANCEL):
        for answer in (result(words), {**result(words), "role": "function"}):
            found = error(gemini.send([*loop, model(CALL), answer], "one"))
            assert found["pending_id"] == held
    assert (gemini.sent, gemini.status()) == ([], {held: "pending"})
    assert gemini.send([*loop, user("yes")], "one").status == 200
    assert (gemini.sent, gemini.status()) == ([{"contents": loop, **FIXED}], {held: "consumed"})


# ---------------------------------------------------------------------------
# A lead and two sub-agents
# ---------------------------------------------------------------------------


def test_without_a_session_no_answer_sends_a_request_of_another_agent(gemini):
    """What the client itself sends. Nobody owns an answer here, so nothing is held."""
    for agent in AGENTS:
        found = error(gemini.send(asked(agent), None))
        assert found["pending_id"] is None and not found["approval_prompt_available"]
        assert "session identifier" in found["message"] and "'yes'" not in found["message"]
    for text in (SMALL, "yes", "continue", "go ahead", "no", "[TPK: max=30k_tokens] yes"):
        assert gemini.say(text, None).status == 200
    assert gemini.say(CANCEL, None).status == 200
    assert len(gemini.sent) == 6 and "Question" not in json.dumps(gemini.sent)
    for agent in AGENTS:  # The conversation is still too large, so its "yes" is a new request.
        for text in ("yes", "no"):
            assert error(gemini.answer(agent, text, None))["pending_id"] is None
    assert len(gemini.sent) == 6
    # Only a directive approves, and only the request that it is in.
    assert gemini.answer(A, ALLOW, None).status == 200
    assert gemini.sent[6]["contents"][:5] == asked(A)
    for agent in (LEAD, B):
        error(gemini.send(asked(agent), None))
    assert (len(gemini.sent), gemini.open_reservations()) == (7, 0)
    assert gemini.rows("SELECT * FROM pending_requests") == []
    assert gemini.rows("SELECT * FROM context_approvals") == []


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("action", ACTIONS)
def test_each_hold_gets_only_the_answer_of_its_own_session(gemini, action, late):
    gemini.action = action
    held = {agent: gemini.hold(agent, agent) for agent in AGENTS}
    assert len(set(held.values())) == 3
    if late:
        gemini.expire()
    assert gemini.answer(A, "no", A).status == 200
    assert gemini.sent == []
    assert gemini.answer(B, "yes", B).status == 200
    assert gemini.status() == {held[LEAD]: "pending", held[A]: "discarded", held[B]: "consumed"}
    assert gemini.answer(LEAD, "yes", LEAD).status == 200
    assert [sent["contents"][:5] for sent in gemini.sent] == [asked(B), asked(LEAD)]
    for agent in (B, LEAD):
        error(gemini.answer(agent, "yes", agent))
    assert (len(gemini.sent), gemini.open_reservations()) == (2, 0)


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
def test_a_hold_stops_no_agent_with_a_session_of_its_own(gemini, late):
    """A lead gives such short words to a sub-agent. They are no answer to its own hold."""
    held = gemini.hold(LEAD, LEAD)
    if late:
        gemini.expire()
    words = (SMALL, "yes", "continue", "go ahead", "no")
    for agent in (A, B):
        for text in words:
            assert gemini.say(text, agent).status == 200
            assert gemini.sent[-1]["contents"] == [user(text)]
        assert gemini.say(CANCEL, agent).status == 200
    assert (len(gemini.sent), gemini.status()) == (10, {held: "pending"})
    assert gemini.answer(LEAD, "yes", LEAD).status == 200
    assert gemini.sent[-1]["contents"][:5] == asked(LEAD)
    assert (len(gemini.sent), gemini.status()) == (11, {held: "consumed"})


def test_the_same_question_and_the_same_answer_in_two_sessions(gemini):
    """Neither the repeat check nor the record of a used answer mixes them."""
    held = {name: error(gemini.send(asked(LEAD), name))["pending_id"] for name in (A, B)}
    assert held[A] != held[B]
    for count, name in enumerate((A, B), 1):
        assert error(gemini.send(asked(LEAD), name))["pending_id"] == held[name]
        assert gemini.answer(LEAD, "yes", name).status == 200
        assert (len(gemini.sent), gemini.status()[held[name]]) == (count, "consumed")


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("text", ["yes", ALLOW, "no", CANCEL])
def test_agents_that_share_a_session_are_one_thread(gemini, text, late):
    """A limit that the guide names. The guard cannot see that another agent answers.

    So this answer of a sub-agent counts. It never counts twice, and it approves nothing else.
    """
    held = gemini.hold(LEAD, "shared")
    assert error(gemini.say(SMALL, "shared"))["pending_id"] == held
    assert error(gemini.send(asked(A), "shared"))["pending_id"] == held
    assert (gemini.sent, gemini.status()) == ([], {held: "pending"})
    if late:
        gemini.expire()
    assert gemini.say(text, "shared").status == 200
    approved = text in ("yes", ALLOW)
    assert gemini.status() == {held: "consumed" if approved else "discarded"}
    # After its time a hold sends nothing by itself, only what is in the answer.
    whole = approved and not late
    assert [sent["contents"] for sent in gemini.sent].count(asked(LEAD)) == whole
    before = len(gemini.sent)
    error(gemini.send(asked(A), "shared"))
    assert (len(gemini.sent), gemini.open_reservations()) == (before, 0)
    assert gemini.answer(A, "no", "shared").status == 200
    for _agent in (A, B):
        gemini.say("yes", "shared")
    assert json.dumps(gemini.sent).count("Question of lead") == whole
    assert gemini.rows("SELECT * FROM context_approvals") == []


# ---------------------------------------------------------------------------
# The handoff
# ---------------------------------------------------------------------------

#: What applies for each written preference, if Session Reroute is on.
MODES = {None: "", "advise": "advise", "confirm": "confirm", "auto": "confirm", "always": "advise"}


@pytest.mark.parametrize("policy", ["off", "advise", "enforce"])
@pytest.mark.parametrize("value", MODES)
def test_each_handoff_mode_keeps_the_answers(gemini, policy, value):
    """Each mode offers "yes" and "no" as before. Only "confirm" offers the command of a transfer."""
    gemini.configure(mode=policy, **({"handoff_mode": value} if value else {}))
    applies = "" if policy == "off" else MODES[value]
    for text, ends in (("yes", "consumed"), ("no", "discarded"), (ALLOW, "consumed")):
        found = error(gemini.send(asked(LEAD), text))
        assert "'yes'" in found["message"] and "'no'" in found["message"]
        offers = applies == "confirm"
        assert ("--confirm" in found["message"]) is offers
        if applies:
            send, cancel, fresh = found["actions"]
            assert (send["reply"], cancel["reply"]) == ("yes", "no")
            assert found["pending_id"] in fresh["preview_command"]
            assert ("command" in fresh) is offers
            assert found["handoff"]["effective"] == applies
            assert found["handoff"]["recommended"] is offers
        else:
            assert not {"actions", "handoff"} & set(found)
            assert "reroute transfer" not in found["message"]
        before = len(gemini.sent)
        assert gemini.answer(LEAD, text, text).status == 200
        assert gemini.sent[before:] == [held_text(LEAD)] * (ends == "consumed")
        assert gemini.status()[found["pending_id"]] == ends
    assert gemini.open_reservations() == 0


@pytest.mark.parametrize("value", ["advise", "confirm"])
def test_without_a_session_there_is_no_offer(gemini, capsys, value):
    gemini.configure(mode="advise", handoff_mode=value)
    found = error(gemini.send(asked(LEAD), None))
    assert not {"actions", "handoff"} & set(found) and found["pending_id"] is None
    assert "reroute transfer" not in found["message"]
    holds = run_command(f"tokenpak reroute transfer --db '{gemini.folder / 'guard.db'}'", capsys)
    assert holds.code == 0 and "tpg_" not in holds.out
    assert (gemini.rows("SELECT * FROM pending_requests"), gemini.stored()) == ([], [])
    assert gemini.say(SMALL, None).status == 200
    assert gemini.sent == [{"contents": [user(SMALL)], **FIXED}]


TASK = "Migrate billing/ledger.py to WAL mode. Never drop historical rows."
#: The tests that read only the text of a handoff need one of the two settings.
without_reservations = pytest.mark.parametrize(
    "gemini", ["0"], ids=["reservations_off"], indirect=True
)


def moving(*parts: Any) -> list[dict[str, Any]]:
    """Work above the limit, then a new task. *parts* are more of the last message."""
    return [user("Review billing."), model(LARGE), user("Switch gears: " + TASK, *parts)]


def look_at(found: dict[str, Any], capsys: Any) -> tuple[str, Any]:
    """The preview command of a 402, and what it shows."""
    look = found["actions"][2]["preview_command"]
    return look, run_command(look, capsys)


def confirmation(shown: Any) -> str:
    """The command that the preview offers."""
    assert shown.code == 0 and "cannot be confirmed" not in shown.out
    (command,) = [line for line in shown.out.splitlines() if line.endswith("--confirm")]
    return command


@pytest.mark.parametrize("value", ["advise", "confirm"])
@pytest.mark.parametrize("action", ACTIONS)
def test_a_gemini_hold_moves_once_into_a_new_session(gemini, capsys, action, value):
    """Preview, one confirmation, then only the handoff goes out, and only from the client."""
    gemini.action = action
    gemini.configure(mode="advise", handoff_mode=value)
    found = error(gemini.send(moving(), "one"))
    held = found["pending_id"]
    look, shown = look_at(found, capsys)
    assert TASK in shown.out and "word word" not in shown.out
    command = confirmation(shown)
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {held: "pending"}, [])
    done = run_command(command, capsys)
    assert done.code == 0 and TASK in done.out and "word word" not in done.out
    assert (gemini.sent, gemini.status()) == ([], {held: "transferred"})
    again = run_command(command, capsys)
    assert again.code == 1 and "hold_already_transferred" in again.err and TASK not in again.out
    kept = run_command(look.replace(" --destination new-session", "") + " --retrieve", capsys)
    assert kept.code == 0 and TASK in kept.out
    # A "yes" in the old session is a new large request there. It does not send the old one.
    error(gemini.send([*moving(), model("ok"), user("yes")], "one"))
    assert (gemini.sent, gemini.status()[held]) == ([], "transferred")
    assert gemini.say(done.out, "new").status == 200
    (sent,) = gemini.sent
    assert TASK in json.dumps(sent) and "word word" not in json.dumps(sent)
    assert str(gemini.server.received[0].url).endswith(f"/v1beta/models/{MODEL}:{action}")
    assert gemini.rows("SELECT * FROM context_approvals") == []
    assert gemini.open_reservations() == 0


@pytest.mark.parametrize("value", ["advise", "confirm"])
@pytest.mark.parametrize("end", ["yes", "no", "--cancel"])
def test_a_preview_of_a_gemini_hold_is_no_consent(gemini, capsys, value, end):
    """It changes nothing. Only its digest confirms, and not after the hold has ended."""
    gemini.configure(mode="advise", handoff_mode=value)
    found = error(gemini.send(asked(LEAD), "one"))
    held = found["pending_id"]
    look, shown = look_at(found, capsys)
    assert "Audit of lead" in shown.out and "Question of lead" in shown.out
    command = confirmation(shown)
    assert run_command(look + " --confirm", capsys).code == 2
    wrong = run_command(f"{look} --confirmation-digest {'0' * 64} --confirm", capsys)
    assert wrong.code == 1 and "confirmation_digest_mismatch" in wrong.err
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {held: "pending"}, [])
    if end == "--cancel":
        store = f"tokenpak reroute transfer --db '{gemini.folder / 'guard.db'}' --hold-id {held}"
        assert run_command(f"{store} --cancel", capsys).code == 0
        error(gemini.answer(LEAD, "yes", "one"))  # Without a hold it is a new large request.
    else:
        assert gemini.answer(LEAD, end, "one").status == 200
    assert gemini.sent == [held_text(LEAD)] * (end == "yes")
    ended = "consumed" if end == "yes" else "discarded"
    assert gemini.status()[held] == ended
    late = run_command(command, capsys)
    reason = "hold_already_consumed" if end == "yes" else "hold_cancelled"
    assert late.code == 1 and reason in late.err and "Question of lead" not in late.out
    assert (gemini.status()[held], gemini.stored()) == (ended, [])


@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
def test_an_expired_gemini_hold_does_not_move(gemini, capsys, swept):
    gemini.configure(mode="advise", handoff_mode="advise")
    look, shown = look_at(error(gemini.send(moving(), "one")), capsys)
    assert TASK in shown.out
    command = confirmation(shown)
    gemini.expire(swept)
    for line in (look, command):
        late = run_command(line, capsys)
        assert late.code == 1 and "hold_expired" in late.err and TASK not in late.out
    assert (gemini.sent, gemini.stored()) == ([], [])


@without_reservations
@pytest.mark.parametrize("action", ACTIONS)
def test_an_approved_gemini_request_is_not_repeated_after_a_failure(
    gemini, capsys, monkeypatch, action
):
    """Google can have done the work before such an answer. So the approval stays used."""
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0.01")
    gemini.server.answer = lambda _request: httpx.Response(503, json={"error": {"code": 503}})
    gemini.action = action
    gemini.configure(mode="advise", handoff_mode="confirm")
    found = error(gemini.send(asked(LEAD), "one"))
    _look, shown = look_at(found, capsys)
    assert "Question of lead" in shown.out
    assert gemini.answer(LEAD, "yes", "one").status == 503
    assert gemini.sent == [held_text(LEAD)]
    assert run_command(confirmation(shown), capsys).code == 1
    error(gemini.answer(LEAD, "yes", "one"))
    assert gemini.sent == [held_text(LEAD)]
    assert gemini.status()[found["pending_id"]] == "consumed"


@without_reservations
def test_confirm_recommends_the_transfer_of_a_gemini_hold(gemini, capsys):
    gemini.configure(mode="advise", handoff_mode="confirm")
    found = error(gemini.send(moving(), "one"))
    fresh, handoff = found["actions"][2], found["handoff"]
    assert handoff["recommended"] is True and handoff["has_task"] is True
    assert handoff["messages"] == 3 and handoff["savings_usd"] > 0
    assert " lists 1 request to choose from, " in found["message"]
    assert fresh["command"] in found["message"].split("\n")
    assert fresh["command"] == confirmation(run_command(fresh["preview_command"], capsys))
    done = run_command(fresh["command"], capsys)
    assert done.code == 0 and TASK in done.out
    assert (gemini.sent, gemini.status()) == ([], {found["pending_id"]: "transferred"})


@without_reservations
def test_a_gemini_handoff_leaves_out_what_each_handoff_leaves_out(gemini, capsys):
    """Contact details, instructions, reasoning, and what a tool got or wrote."""
    mail, phone = "@".join(("billing-owner", "example.com")), "-".join(("415", "555", "0134"))
    thought = {"text": "THOUGHT-MARKER", "thought": True, "thoughtSignature": "U0lHTkFUVVJF"}
    call = {"functionCall": {"name": "migrate", "args": {"note": "ARGUMENT-MARKER"}}}
    done = {"functionResponse": {"name": "migrate", "response": {"output": "OUTPUT-MARKER"}}}
    picture = {"inlineData": {"mimeType": "image/png", "data": "UElDVFVSRQ=="}}
    contents = [
        user("Review billing."),
        model(thought, LARGE + "I have a plan.", call),
        user(done),
        user(f"Switch gears: {TASK} Ask {mail} or {phone}.", picture),
    ]
    gemini.configure(mode="advise", handoff_mode="advise")
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    assert "Migrate billing/ledger.py to WAL mode." in shown.out
    moved = run_command(confirmation(shown), capsys)
    assert moved.code == 0
    files = [path.read_text(encoding="utf-8") for path in gemini.stored()]
    assert any("Migrate billing/ledger.py to WAL mode." in text for text in files)
    system = FIXED["systemInstruction"]["parts"][0]["text"]
    private = (mail, phone, "MARKER", system, "UElDVFVSRQ", "U0lHTkFUVVJF", "word word")
    for text in (shown.out, moved.out, *files):
        assert not [item for item in private if item in text]
    for text in (shown.out, moved.out):
        assert "Private instructions omitted." in text
        assert "Attachments that are not included: 1." in text
        assert "Earlier approvals are not part of this handoff." in text


@without_reservations
@pytest.mark.parametrize("names", ["camelCase", "snake_case"])
@pytest.mark.parametrize(
    "calls_with, results_with",
    [("", ""), ("12345", ""), ("", "12345"), ("12345", "12345"), ("12345", "124"), ("12", "12")],
    ids=["no IDs", "IDs of the calls", "IDs of the results", "all IDs", "one without", "some"],
)
def test_gemini_calls_find_their_results(gemini, capsys, names, calls_with, results_with):
    """By the ID, or else by the name and the order: Google accepts a result without an ID."""
    call, response = "functionCall", "functionResponse"
    if names == "snake_case":
        call, response = "function_call", "function_response"

    def started(name: str, number: int) -> dict[str, Any]:
        found = {"name": name, "args": {"path": f"{name}{number}.txt"}}
        return {call: found | ({"id": f"id-{number}"} if str(number) in calls_with else {})}

    def ended(name: str, number: int, answer: Any) -> dict[str, Any]:
        found = {"name": name, "response": answer}
        return {response: found | ({"id": f"id-{number}"} if str(number) in results_with else {})}

    ends = [ended("deploy", 1, {"output": "ok"}), ended("deploy", 2, {"error": "No rights."})]
    if calls_with and results_with:
        ends.reverse()  # Only the IDs say which one failed.
    contents = [
        user("Deploy build 41."),
        model(LARGE, started("deploy", 1), started("deploy", 2), started("mail", 3)),
        user(*ends),
        model(started("tag", 4), started("notify", 5)),
        {**user(ended("notify", 5, {"error": None}), ended("tag", 4, {})), "role": "function"},
        user("Report what is still open."),
    ]
    gemini.configure(mode="advise", handoff_mode="advise")
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    assert "1. Deploy build 41." in shown.out
    lines = [line.strip("- ") for line in shown.out.splitlines()]
    assert sorted(line for line in lines if " result is " in line) == [
        "deploy (deploy2.txt): the result is an error",
        "mail (mail3.txt): no result is recorded",
    ]


OK, DENIED = {"response": {"output": "ok"}}, {"response": {"error": "No rights."}}
ERROR, UNKNOWN = "the result is an error", "no result is recorded"
BOTH = {"(a.txt)": UNKNOWN, "(b.txt)": UNKNOWN}


def started(path: str, **more: Any) -> dict[str, Any]:
    return {"functionCall": {"name": "deploy", "args": {"path": path}, **more}}


def ended(answer: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"functionResponse": {"name": "deploy", **answer, **more}}


def look_at_work(gemini: Any, capsys: Any, *turns: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """The 402 and the preview of a request with these turns between two requests of the user."""
    contents = [user("Deploy build 41."), model(LARGE), user("Use the log."), *turns]
    gemini.configure(mode="advise", handoff_mode="advise")
    found = error(gemini.send([*contents, user("Report what is still open.")], "one"))
    return found, look_at(found, capsys)[1]


def warnings(gemini: Any, capsys: Any, *turns: dict[str, Any]) -> dict[str, str]:
    """What the handoff warns about the deploys in these turns."""
    _found, shown = look_at_work(gemini, capsys, *turns)
    assert shown.code == 0 and "1. Deploy build 41." in shown.out
    warned = (
        line for line in shown.out.splitlines() if line.startswith("- deploy (") and ": " in line
    )
    return dict(line.removeprefix("- deploy ").split(": ") for line in warned)


def deploys(
    gemini: Any, capsys: Any, ids: str, answers: list[Any], apart: bool = True
) -> dict[str, str]:
    """What the handoff warns about two deploys. *ids* has "c" for a call ID and "r" for a result.

    All IDs are the same. An answer is the function response, or None for no result.
    """
    first, second = ids.split()
    same = {"id": "id-1"}
    a = started("a.txt", **(same if "c" in first else {}))
    b = started("b.txt", **(same if "c" in second else {}))
    results = [
        user("Go on.") if answer is None else user(ended(answer, **(same if "r" in kind else {})))
        for kind, answer in zip((first, second), answers, strict=True)
    ]
    turns = [model(a), results[0], model(b), results[1]] if apart else [model(a, b), *results]
    return warnings(gemini, capsys, *turns)


@without_reservations
@pytest.mark.parametrize(
    "ids", ["- -", "c c", "c cr", "cr c", "cr cr"], ids=lambda ids: ids.replace("-", "none")
)
@pytest.mark.parametrize("missing", ["first", "second", "no"])
def test_a_gemini_result_belongs_to_the_turn_before_it(gemini, capsys, ids, missing):
    """An ID or a name comes back in a later turn. It is not the call of the earlier one."""
    answers: list[Any] = [{"response": {"output": "ok"}}, {"response": {"error": "No rights."}}]
    failed, unknown = "the result is an error", "no result is recorded"
    if missing == "no":
        answers.reverse()
        assert deploys(gemini, capsys, ids, answers) == {"(a.txt)": failed}
    elif missing == "first":
        answers = [None, answers[0]]
        assert deploys(gemini, capsys, ids, answers) == {"(a.txt)": unknown}
    else:
        answers[1] = None
        assert deploys(gemini, capsys, ids, answers) == {"(b.txt)": unknown}


@without_reservations
@pytest.mark.parametrize(
    "answer",
    [
        {},
        *({"response": value} for value in (None, "ok", ["ok"], 7)),
        *({"response": {"output": "ok", "error": value}} for value in ({}, "", [], False, 0)),
    ],
    ids=json.dumps,
)
def test_a_gemini_result_that_does_not_show_success_proves_no_effect(gemini, capsys, answer):
    """No response object, or an error that is not null: an exception as JSON can be empty.

    The warning stays with this call, and not with the next one.
    """
    answers = [answer, {"response": {"output": "ok", "error": None}}]
    warned = deploys(gemini, capsys, "- -", answers, apart=False)
    assert warned == {"(a.txt)": "the result is an error"}


#: The IDs of two deploys in one turn, their results as (ID, answer), and what stays uncertain.
#: Without an ID only the order says which result belongs to which call. So it has to be certain.
SHIFTS: dict[str, tuple[tuple[Any, Any], list[tuple[Any, Any]], dict[str, str]]] = {
    "no IDs": ((None, None), [(None, OK), (None, DENIED)], {"(b.txt)": ERROR}),
    "no IDs, one missing": ((None, None), [(None, OK)], BOTH),
    "no IDs, one failed and one missing": ((None, None), [(None, DENIED)], BOTH),
    "no IDs, one more": ((None, None), [(None, DENIED), (None, OK), (None, OK)], BOTH),
    "null and empty IDs": ((None, ""), [("", OK), (None, DENIED)], {"(b.txt)": ERROR}),
    "IDs": (("1", "2"), [("1", OK), ("2", DENIED)], {"(b.txt)": ERROR}),
    "IDs, another order": (("1", "2"), [("2", DENIED), ("1", OK)], {"(b.txt)": ERROR}),
    "IDs, first missing": (("1", "2"), [("2", OK)], {"(a.txt)": UNKNOWN}),
    "IDs, second missing": (("1", "2"), [("1", OK)], {"(b.txt)": UNKNOWN}),
    "IDs, one of no call": (("1", "2"), [("3", OK), ("2", OK)], {"(a.txt)": UNKNOWN}),
    "IDs, one more": (("1", "2"), [("3", OK), ("1", OK), ("2", DENIED)], {"(b.txt)": ERROR}),
    "IDs, one doubled": (("1", "2"), [("1", OK), ("1", OK)], BOTH),
    "IDs, one doubled and one more": (("1", "2"), [("1", OK), ("1", DENIED), ("2", OK)], BOTH),
    "one ID for two calls": (("1", "1"), [("1", OK), ("1", DENIED)], BOTH),
    "one ID for two calls, results without": (("1", "1"), [(None, OK), (None, OK)], BOTH),
    "only calls": (("1", "2"), [(None, OK), (None, DENIED)], {"(b.txt)": ERROR}),
    "only calls, one missing": (("1", "2"), [(None, OK)], BOTH),
    "only calls, one more": (("1", "2"), [(None, OK), (None, OK), (None, DENIED)], BOTH),
    "only results": ((None, None), [("1", OK), ("2", DENIED)], {"(b.txt)": ERROR}),
    "only results, one missing": ((None, None), [("2", OK)], BOTH),
    "only results, one doubled": ((None, None), [("1", OK), ("1", OK)], BOTH),
    "only results, one more": ((None, None), [("1", OK), ("2", OK), ("3", DENIED)], BOTH),
    "first result without": (("1", "2"), [(None, OK), ("2", DENIED)], {"(b.txt)": ERROR}),
    "second result without": (("1", "2"), [("1", OK), (None, DENIED)], {"(b.txt)": ERROR}),
    "first result without, moved": (("1", "2"), [(None, DENIED), ("1", OK)], BOTH),
    "second result without, moved": (("1", "2"), [("2", OK), (None, DENIED)], BOTH),
    "result without, one missing": (("1", "2"), [(None, OK)], BOTH),
    "result without, one more": (("1", "2"), [("1", OK), (None, DENIED), ("2", OK)], BOTH),
    "result without, one of no call": (("1", "2"), [(None, OK), ("3", OK)], BOTH),
    "second call without": (("1", None), [("1", OK), (None, DENIED)], {"(b.txt)": ERROR}),
    "second call without, moved": (("1", None), [(None, DENIED), ("1", OK)], BOTH),
    "second call without, one of no call": (("1", None), [("3", OK), (None, DENIED)], BOTH),
    "first call without": ((None, "2"), [(None, OK), ("2", DENIED)], {"(b.txt)": ERROR}),
    "first call without, moved": ((None, "2"), [("2", DENIED), (None, OK)], BOTH),
    "first call without, all results with": ((None, "2"), [("2", DENIED), ("1", OK)], BOTH),
}


@without_reservations
@pytest.mark.parametrize("case", SHIFTS)
@pytest.mark.parametrize("split", [False, True], ids=["one content", "a content for each"])
def test_a_gemini_result_goes_to_no_other_call_of_the_same_name(gemini, capsys, case, split):
    """A wrong pairing shows a failed or unknown deploy as done. So a doubt counts for both."""
    (a, b), answers, expected = SHIFTS[case]
    calls = [started("a.txt", id=a), started("b.txt", id=b)]
    results = [ended(answer, id=number) for number, answer in answers]
    turns = [model(*calls), user(*results)]
    if split:
        turns = [*map(model, calls), *map(user, results)]
    assert warnings(gemini, capsys, *turns) == expected


#: Two deploys and results that are in another turn or of another name.
PLACED: dict[str, tuple[list[dict[str, Any]], dict[str, str]]] = {
    "a late result": (
        [
            model(started("a.txt"), started("b.txt")),
            user(ended(OK)),
            model("Wait."),
            user(ended(OK)),
        ],
        BOTH,
    ),
    "a late result with an ID": (
        [
            model(started("a.txt", id="1"), started("b.txt", id="2")),
            user(ended(OK, id="1")),
            model("Wait."),
            user(ended(OK, id="2")),
        ],
        {"(b.txt)": UNKNOWN},
    ),
    "both results in the second turn": (
        [
            model(started("a.txt")),
            user("Go on."),
            model(started("b.txt")),
            user(ended(OK), ended(OK)),
        ],
        BOTH,
    ),
    "both results in the first turn": (
        [
            model(started("a.txt")),
            user(ended(OK), ended(OK)),
            model(started("b.txt")),
            user("Go on."),
        ],
        BOTH,
    ),
    "each in its turn": (
        [model(started("a.txt")), user(ended(OK)), model(started("b.txt")), user(ended(DENIED))],
        {"(b.txt)": ERROR},
    ),
    "a result of another name": (
        [model(started("a.txt"), started("b.txt")), user(ended(DENIED, name="Deploy"), ended(OK))],
        BOTH,
    ),
    "the name of another call": (
        [
            model(started("a.txt", id="1"), started("b.txt", id="2")),
            user(ended(OK, id="1", name="mail"), ended(OK, id="2")),
        ],
        {"(a.txt)": UNKNOWN},
    ),
    "the name of another call and one more": (
        [
            model(started("a.txt", id="1"), started("b.txt", id="2")),
            user(ended(OK, id="1", name="mail"), ended(OK), ended(OK, id="2")),
        ],
        BOTH,
    ),
    "the result of another call": (
        [model(started("a.txt"), started("b.txt", name="mail")), user(ended(OK, name="mail"))],
        {"(a.txt)": UNKNOWN},
    ),
    "the ID of another call": (
        [
            model(
                {"functionCall": {"name": "mail", "id": "1"}}, started("a.txt"), started("b.txt")
            ),
            user(ended(DENIED, id="1"), ended(OK)),
        ],
        BOTH,
    ),
}


@without_reservations
@pytest.mark.parametrize("case", PLACED)
def test_a_gemini_result_out_of_its_place_settles_no_call(gemini, capsys, case):
    turns, expected = PLACED[case]
    assert warnings(gemini, capsys, *turns) == expected


@without_reservations
@pytest.mark.parametrize("place", [0, 1], ids=["first", "second"])
@pytest.mark.parametrize("what", ["call", "result"])
@pytest.mark.parametrize(
    "field, value",
    [
        *(("name", value) for value in (None, "", " ", 7, False, {}, ["deploy"])),
        *(("id", value) for value in (7, 0, False, {}, [], ["1"])),
    ],
    ids=json.dumps,
)
def test_a_gemini_hold_with_an_unusable_name_or_id_has_no_transfer(
    gemini, capsys, field, value, what, place
):
    """Skipped, it would move the next result to the call of this one."""
    calls, results = [started("a.txt"), started("b.txt")], [ended(DENIED), ended(OK)]
    (changed,) = (calls if what == "call" else results)[place].values()
    changed[field] = value
    found, shown = look_at_work(gemini, capsys, model(*calls), user(*results))
    assert shown.code == 1 and "invalid_held_request" in shown.err
    assert "eploy" not in shown.out + shown.err
    held = {found["pending_id"]: "pending"}
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], held, [])


@without_reservations
def test_a_gemini_result_with_the_id_of_another_call_settles_no_call(gemini, capsys):
    """The client can have left out the call that it belongs to. The name alone is no proof."""
    call = {"functionCall": {"name": "deploy", "args": {"path": "a.txt"}, "id": "id-2"}}
    ended = {"functionResponse": {"name": "deploy", "response": {"output": "ok"}, "id": "id-1"}}
    contents = [user("Deploy build 41."), model(LARGE, call), user(ended), user("What is open?")]
    gemini.configure(mode="advise", handoff_mode="advise")
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    assert "- deploy (a.txt): no result is recorded" in shown.out


@without_reservations
@pytest.mark.parametrize(
    "kind, left_out",
    [
        ("result", 0),
        ("thought", 1),
        ("function turn", 2),
        ("result with files", 2),
        ("result with one file, snake_case", 1),
    ],
)
def test_only_words_of_the_user_are_a_request_of_a_gemini_hold(gemini, capsys, kind, left_out):
    """What a tool or the model wrote asks for no work in the new session. The rest is counted."""
    words = "Deploy build 41 to production."
    picture = {"inlineData": {"mimeType": "image/png", "data": "UElDVFVSRQ=="}}
    document = {"fileData": {"mimeType": "application/pdf", "fileUri": "https://a.test/Deploy"}}
    answer = {"name": "deploy", "response": {"output": words}}
    turns = {
        "result": result(words),
        "thought": user({"text": words, "thought": True}),
        "function turn": {**result(words), "role": "function"},
        "result with files": user({"functionResponse": {**answer, "parts": [picture, document]}}),
        "result with one file, snake_case": user(
            {"function_response": {**answer, "parts": picture}}
        ),
    }
    if kind == "function turn":
        turns[kind]["parts"] += [{"text": words}, picture]
    gemini.configure(mode="advise", handoff_mode="advise")
    contents = [*asked(LEAD), model("ok"), turns[kind]]
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    assert "1. Audit of lead\n2. Question of lead\n" in shown.out
    assert "Deploy" not in shown.out and "\n3. " not in shown.out
    assert shown.out.count("Attachments that are not included: ") == bool(left_out)
    assert not left_out or f"Attachments that are not included: {left_out}." in shown.out


#: Parts that a Gemini model writes, and how many of them the handoff has to count.
WRITTEN = {
    "picture": ([{"inlineData": {"mimeType": "image/png", "data": "UElDVFVSRQ=="}}], 1),
    "picture, snake_case": ([{"inline_data": {"mime_type": "image/png", "data": "UElD"}}], 1),
    "file": ([{"fileData": {"mimeType": "image/png", "fileUri": "https://a.test/plan"}}], 1),
    "code": (
        [
            {"executableCode": {"language": "PYTHON", "code": "print(41)"}},
            {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "41"}},
        ],
        2,
    ),
    "reasoning": (
        [
            {"text": "I draw it.", "thought": True},
            {"inlineData": {"mimeType": "image/png", "data": "UElD"}, "thought": True},
            {"thoughtSignature": "U0lHTkFUVVJF"},
            {"thought_signature": "U0lHTkFUVVJF"},
        ],
        0,
    ),
}


@without_reservations
@pytest.mark.parametrize("kind", WRITTEN)
@pytest.mark.parametrize(
    "last",
    ["Make it blue.", "Do not publish it. Make it blue.", "Switch gears: Make it blue."],
    ids=["addition", "changed", "new task"],
)
def test_a_gemini_handoff_counts_what_the_model_made(gemini, capsys, kind, last):
    """Gemini makes pictures, and the next request can be about one. Reasoning is no attachment."""
    parts, left_out = WRITTEN[kind]
    contents = [user("Draw the plan."), model(LARGE, *parts), user(last)]
    gemini.configure(mode="advise", handoff_mode="advise")
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    moved = run_command(confirmation(shown), capsys)
    for text in (shown.out, moved.out):
        assert "Make it blue." in text
        assert text.count("Attachments that are not included: ") == bool(left_out)
        assert not left_out or f"Attachments that are not included: {left_out}." in text


@without_reservations
@pytest.mark.parametrize("name", ["cachedContent", "cached_content", None])
def test_a_gemini_handoff_says_what_only_the_cache_has(gemini, capsys, name):
    """Google allows no instructions next to a cache. So they are in it, with the first messages."""
    contents = [user("Use a smaller batch."), model(LARGE)]
    gemini.configure(mode="advise", handoff_mode="advise")
    found = error(gemini.send(contents, "one", {name: "cachedContents/a"} if name else {}))
    _look, shown = look_at(found, capsys)
    moved = run_command(confirmation(shown), capsys)
    files = [path.read_text(encoding="utf-8") for path in gemini.stored()]
    assert moved.code == 0 and any("Use a smaller batch." in text for text in files)
    said = [text for text in files if "Use a smaller batch." in text]
    for text in (shown.out, moved.out, *said):
        assert "Use a smaller batch." in text and "cachedContents/a" not in text
        assert ("Earlier messages or files are missing" in text) == bool(name)
        assert ("Private instructions omitted." in text) == bool(name)
    assert (gemini.sent, gemini.status()) == ([], {found["pending_id"]: "transferred"})


def test_only_a_gemini_request_has_a_cache_and_parts_that_the_model_made():
    """The first request after a cache is not clear, as after a ``previous_response_id``."""
    words = "Migrate billing/ledger.py to WAL mode."
    made = [{"type": "text", "text": "Done."}, {"type": "image"}, {"type": "other"}]
    messages = [{"role": "user", "content": words}, {"role": "assistant", "content": made}]
    for field, clear in (("previous_response_id", False), ("gemini_cache", False), ("x", True)):
        found = _handoff_seed._read({"messages": messages, field: "a"})
        assert [thread.clear for thread in _handoff_seed._threads(found)] == [clear], field
    # Another client that sends such a field gets the same handoff as before.
    plain = _handoff_seed.select_handoff_seed({"messages": messages})
    other = _handoff_seed.select_handoff_seed({"messages": messages, "cachedContent": "a"})
    assert other == plain
    assert (plain.reason, plain.attachments_omitted) == ("single_request", 0)
    # For another client, a picture from before a change of the task is not counted.
    pictures = [{"type": "text", "text": words}, {"type": "image"}]
    messages = [{"role": "user", "content": pictures}, messages[1]]
    for more, left_out in (([], 1), ([{"role": "user", "content": "Do not publish it."}], 0)):
        seed = _handoff_seed.select_handoff_seed({"messages": [*messages, *more]})
        assert seed.attachments_omitted == left_out


#: Where a Gemini request can have a secret.
PLACES = {
    "user": lambda text: moving(text),
    "model": lambda text: [*moving(), model(text), user("Go on with the migration.")],
    "thought": lambda text: [*moving(), model({"text": text, "thought": True}), user("Go on.")],
    "call": lambda text: [
        *moving(),
        model({"functionCall": {"name": "deploy", "args": {"with": text}}}),
        user("Go on with the migration."),
    ],
    "result": lambda text: [*moving(), model(CALL), result(text), user("Go on.")],
}


@without_reservations
@pytest.mark.parametrize("place", PLACES)
def test_a_gemini_hold_with_a_credential_has_no_handoff(gemini, capsys, monkeypatch, place):
    """With ``warn`` the request is held. The handoff refuses it as for each other client."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    secret = "gh" + "p_" + _key(36)
    gemini.configure(mode="advise", handoff_mode="confirm")
    found = error(gemini.send(PLACES[place](f"Use {secret} there."), "one"))
    held = found["pending_id"]
    assert secret not in json.dumps(found)
    line = f"tokenpak reroute transfer --db '{gemini.folder / 'guard.db'}' --hold-id {held}"
    shown = run_command(f"{line} --destination new-session", capsys)
    assert shown.code == 1 and "credential_check_omitted" in shown.err
    assert secret not in shown.out + shown.err and TASK not in shown.out
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {held: "pending"}, [])


@pytest.mark.parametrize("value", ["advise", "confirm"])
def test_block_keys_still_refuses_a_gemini_request(gemini, monkeypatch, value):
    """The default mode answers before the guard. So there is no hold that could move."""
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    secret = "gh" + "p_" + _key(36)
    gemini.configure(mode="advise", handoff_mode=value)
    words = f"Use {secret} there."
    for contents in ([user(words)], moving(words), [*moving(words), model("ok"), user("yes")]):
        refused = gemini.send(contents, "one")
        assert refused.status == 403 and secret.encode() not in refused.body
        assert json.loads(refused.body)["error"]["type"] == "dlp_block"
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {}, [])


#: Contents that have no words of the user.
NO_REQUEST = {
    "no parts": [{"role": "user"}, model(LARGE), {"role": "user", "parts": None}],
    "empty parts": [model(LARGE), user({}, {"text": None})],
    "only results": [model(CALL), result(LARGE)],
    "only a reply": [model(LARGE), user("yes")],
}


@without_reservations
@pytest.mark.parametrize("case", NO_REQUEST)
def test_a_gemini_hold_without_a_request_stays_where_it_is(gemini, capsys, case):
    """The preview says so, the confirmation is refused, and the hold still waits."""
    gemini.configure(mode="advise", handoff_mode="confirm")
    found = error(gemini.send(NO_REQUEST[case], "one"))
    held = found["pending_id"]
    look, shown = look_at(found, capsys)
    assert shown.code == 0 and "No request is visible" in shown.out
    assert "cannot be confirmed" in shown.out and "Deploy" not in shown.out
    binding = json.loads(run_command(look + " --json", capsys).out)["binding"]
    digest = f" --confirmation-digest {binding['confirmation_digest']} --confirm"
    refused = run_command(look + digest, capsys)
    assert refused.code == 1 and "no_task" in refused.err
    assert "command" not in found["actions"][2]
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {held: "pending"}, [])
    assert gemini.say("no", "one").status == 200
    assert gemini.status() == {held: "discarded"}


#: Contents that Google would refuse. Words in them can be the last ones of the user.
WORDS = "Do not publish. Review only."
UNREADABLE = {
    "text": WORDS,
    "null": None,
    "list": [WORDS],
    "text in place of parts": {"role": "user", "parts": WORDS},
    "text in place of a part": {"role": "user", "parts": [{"text": "Note."}, WORDS]},
    "null in place of a part": {"role": "user", "parts": [None]},
    "no parts, but another field": {"role": "user", "content": WORDS},
    "text of another type": user({"text": [WORDS]}),
    "call of another type": model({"functionCall": "deploy"}),
    "result of another type": user({"functionResponse": [WORDS]}),
    "call of the user": user({"functionCall": {"name": "deploy", "args": {"text": WORDS}}}),
    "call without a role": {"parts": [CALL]},
    "result of the model": model(
        {"functionResponse": {"name": "x", "response": {"output": WORDS}}}
    ),
    "thought of another type": user({"text": WORDS, "thought": "false"}),
    "picture of another type": user({"inlineData": WORDS}),
    "text and a call": model({"text": "Done.", **CALL}),
    "text and a picture": user({"text": WORDS, "inlineData": {"mimeType": "image/png"}}),
    **{
        f"role {json.dumps(role)}": {"role": role, "parts": [{"text": WORDS}]}
        for role in (False, 0, [], {}, "User")
    },
}


@without_reservations
@pytest.mark.parametrize("place", ["start", "middle", "end", "alone"])
@pytest.mark.parametrize("case", UNREADABLE)
def test_a_gemini_hold_that_cannot_be_read_has_no_transfer(gemini, capsys, case, place):
    """Else the handoff could list an older request that the user changed in those words."""
    old, new, bad = user("Publish build 41."), user("Check the log."), UNREADABLE[case]
    contents = {
        "start": [bad, old, model(LARGE), new],
        "middle": [old, model(LARGE), bad, new],
        "end": [old, model(LARGE), bad],
        "alone": [model(LARGE), bad],
    }[place]
    gemini.configure(mode="advise", handoff_mode="advise")
    found = error(gemini.send(contents, "one"))
    look, shown = look_at(found, capsys)
    sure = run_command(f"{look} --confirmation-digest {'0' * 64} --confirm", capsys)
    for refused in (shown, sure):
        assert refused.code == 1 and "invalid_held_request" in refused.err
        assert not [
            word for word in ("ublish", "log", "deploy") if word in refused.out + refused.err
        ]
    held = found["pending_id"]
    assert (gemini.sent, gemini.status(), gemini.stored()) == ([], {held: "pending"}, [])
    # A preference for a recommendation does not change this. The hold can still be ended.
    gemini.configure(mode="advise", handoff_mode="confirm")
    again = error(gemini.send(contents, "one"))
    assert again["pending_id"] == held and "--confirm" not in again["message"]
    assert gemini.say("no", "one").status == 200
    assert (gemini.sent, gemini.status()) == ([], {held: "discarded"})


#: Text that UTF-8 cannot encode, and why there is no handoff with it. A tool name gets "_".
HALF = "half \ud800 of a pair"
UNUSUAL = {
    "user": (moving(HALF), "seed_build_failed"),
    "result": ([*moving(), model(CALL), result(HALF), user("Go on.")], None),
    "call": ([*moving(), model({"functionCall": {"name": "x" + HALF, "args": HALF}})], None),
    "thought": ([*moving(), model({"text": HALF, "thought": True}), user("Go on.")], None),
}


@without_reservations
@pytest.mark.parametrize("place", UNUSUAL)
def test_text_that_utf_8_cannot_encode_in_a_gemini_hold(gemini, capsys, place):
    """In the words of the user it gives no handoff, as for each other client."""
    contents, reason = UNUSUAL[place]
    gemini.configure(mode="advise", handoff_mode="advise")
    found = error(gemini.send(contents, "one"))
    _look, shown = look_at(found, capsys)
    if reason:
        assert shown.code == 1 and reason in shown.err and shown.out == ""
        assert (gemini.status(), gemini.stored()) == ({found["pending_id"]: "pending"}, [])
    else:
        assert TASK in shown.out
        assert run_command(confirmation(shown), capsys).code == 0
        assert gemini.status() == {found["pending_id"]: "transferred"}
    assert gemini.sent == []


@without_reservations
@pytest.mark.parametrize("role", [None, ""])
@pytest.mark.parametrize("single", ["contents", "parts"])
def test_one_object_in_place_of_a_list_has_a_handoff(gemini, capsys, single, role):
    """Google accepts it, and a content without a role is from the user."""
    parts = [{"text": "Review billing. " + LARGE}]
    contents: Any = [{"parts": parts}, model("Done."), {"role": role, "parts": {"text": TASK}}]
    if single == "contents":
        contents = {"role": role, "parts": [{"text": TASK}, {"text": LARGE}]}
    gemini.configure(mode="advise", handoff_mode="advise")
    _look, shown = look_at(error(gemini.send(contents, "one")), capsys)
    assert "Migrate billing/ledger.py to WAL mode." in shown.out
    assert run_command(confirmation(shown), capsys).code == 0


@pytest.mark.parametrize("value", ["advise", "confirm"])
def test_the_chat_format_of_google_has_a_transfer(gemini, capsys, value):
    """Here the text is in ``messages``. The fresh request goes out, and the old one never."""
    gemini.configure(mode="advise", handoff_mode=value)
    task = "Migrate billing/ledger.py to WAL mode. Never drop historical rows."
    turns = [("user", "Review billing."), ("assistant", LARGE), ("user", "Switch gears: " + task)]

    def chat(session, *more):
        messages = [{"role": role, "content": text} for role, text in (*turns, *more)]
        body = {"model": MODEL, "messages": messages, "max_tokens": 16}
        headers = {"Authorization": "Bearer synthetic", "X-TokenPak-Session": session}
        return gemini.server.send("POST", "/v1beta/openai/chat/completions", body, headers)

    found = error(chat("one"))
    held, look = found["pending_id"], found["actions"][2]["preview_command"]
    shown = run_command(look, capsys)
    assert shown.code == 0 and task in shown.out
    (command,) = [line for line in shown.out.splitlines() if line.endswith("--confirm")]
    assert (gemini.sent, gemini.status()) == ([], {held: "pending"})
    done = run_command(command, capsys)
    assert done.code == 0 and task in done.out
    assert (gemini.sent, gemini.status()) == ([], {held: "transferred"})
    assert run_command(command, capsys).code == 1  # One confirmation, one transfer.
    error(chat("one", ("assistant", "ok"), ("user", "yes")))
    assert gemini.sent == []
    # The new session can use the Gemini format, with the handoff as its first text.
    assert gemini.say(done.out, "new").status == 200
    ((sent),) = gemini.sent
    assert task in json.dumps(sent) and "word word" not in json.dumps(sent)
