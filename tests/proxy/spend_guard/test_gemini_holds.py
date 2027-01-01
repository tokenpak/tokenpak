# SPDX-License-Identifier: Apache-2.0
"""Held Gemini requests: each answer, a lead and two sub-agents, late answers, the handoff.

A request of the Gemini API names no conversation and no agent. So the guard can never

- hold it for an answer, if the user did not configure ``X-TokenPak-Session``. Then nothing
  is sent for a "yes", because no hold is there that it can belong to,
- know that it is from a sub-agent, or tell two agents of one configured session apart. The
  guide says that they are one thread, and that each agent needs a session of its own.

A handoff reads the text of ``messages`` and ``input``, not of ``contents``. So a Gemini hold
has a preview, but no request that a transfer could replace.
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
from tokenpak.proxy import held_route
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

    def send(self, contents: list[dict[str, Any]], session: str | None) -> Any:
        headers = {"x-goog-api-key": "synthetic-key", "X-Goog-Api-Client": "fixture"}
        if session:
            headers["X-TokenPak-Session"] = session
        path = f"/v1beta/models/{MODEL}:{self.action}"
        return self.server.send("POST", path, {"contents": contents, **FIXED}, headers)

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
    """Each mode offers "yes" and "no" as before. None offers a transfer of this request."""
    gemini.configure(mode=policy, **({"handoff_mode": value} if value else {}))
    applies = "" if policy == "off" else MODES[value]
    for text, ends in (("yes", "consumed"), ("no", "discarded"), (ALLOW, "consumed")):
        found = error(gemini.send(asked(LEAD), text))
        assert "'yes'" in found["message"] and "'no'" in found["message"]
        assert "--confirm" not in found["message"]
        if applies:
            send, cancel, fresh = found["actions"]
            assert (send["reply"], cancel["reply"]) == ("yes", "no")
            assert found["pending_id"] in fresh["preview_command"] and "command" not in fresh
            assert found["handoff"]["effective"] == applies
            assert found["handoff"]["recommended"] is False
        else:
            assert not {"actions", "handoff"} & set(found)
            assert "reroute transfer" not in found["message"]
        before = len(gemini.sent)
        assert gemini.answer(LEAD, text, text).status == 200
        assert gemini.sent[before:] == [held_text(LEAD)] * (ends == "consumed")
        assert gemini.status()[found["pending_id"]] == ends
    assert gemini.open_reservations() == 0


@pytest.mark.parametrize("value", ["advise", "confirm"])
def test_without_a_session_there_is_no_offer(gemini, value):
    gemini.configure(mode="advise", handoff_mode=value)
    found = error(gemini.send(asked(LEAD), None))
    assert not {"actions", "handoff"} & set(found)
    assert "reroute transfer" not in found["message"]


@pytest.mark.parametrize("value", ["advise", "confirm"])
@pytest.mark.parametrize("end", ["yes", "no", "--cancel"])
def test_a_gemini_hold_has_a_preview_and_no_transfer(gemini, capsys, value, end):
    """The handoff would be empty, so the confirmation is refused and the hold still waits."""
    gemini.configure(mode="advise", handoff_mode=value)
    found = error(gemini.send(asked(LEAD), "one"))
    held, look = found["pending_id"], found["actions"][2]["preview_command"]
    shown = run_command(look, capsys)
    assert shown.code == 0 and "No request is visible" in shown.out
    assert "cannot be confirmed" in shown.out and "Question of lead" not in shown.out
    binding = json.loads(run_command(look + " --json", capsys).out)["binding"]
    digest = f" --confirmation-digest {binding['confirmation_digest']} --confirm"
    refused = run_command(look + digest, capsys)
    assert refused.code == 1 and "no_task" in refused.err
    assert (gemini.sent, gemini.status()) == ([], {held: "pending"})
    if end == "--cancel":
        store = f"tokenpak reroute transfer --db '{gemini.folder / 'guard.db'}' --hold-id {held}"
        assert run_command(f"{store} --cancel", capsys).code == 0
        error(gemini.answer(LEAD, "yes", "one"))  # Without a hold it is a new large request.
    else:
        assert gemini.answer(LEAD, end, "one").status == 200
    assert gemini.sent == [held_text(LEAD)] * (end == "yes")
    assert gemini.status()[held] == ("consumed" if end == "yes" else "discarded")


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
