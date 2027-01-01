"""A limit or an estimate that the user typed since a held question restricts a later "yes".

It counts in a text of its own, in the same request as the "yes" and in an earlier one, also
when the client does not send that text again.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing

import pytest

from tokenpak.proxy.tokenpak_guard import _explain, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, ReplyClaimLost, scope_key
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing

from .test_framed_replies import QUEUED, cfg  # noqa: F401
from .test_reroute_limit_precedence import (  # noqa: F401
    _error,
    _isolated,
    _replace_history,
    _request,
    _wrap_evaluate,
    rig,
)

BIG = "x" * 80_000
LOW, HIGH, ASK = "[TPK: max=$0.0001]", "[TPK: max=$5]", "[TPK: estimate]"
ONCE = "[TPK: allow=once]"
MODELS = {"messages": "claude-opus-5-5", "gemini": "gemini-3.6-flash"}
APIS = ("messages", "chat", "responses", "gemini")
THREAD = {"session-id": "s", "thread-id": "11111111-1111-4111-8111-111111111111"}

#: How a client sends the texts behind the question. With "each" a text also went out before
#: the next one came. A refusal is no answer of the model, an estimate is one.
FORMS = {
    "one message": ("blocks", False),
    "own messages": ("messages", False),
    "one message, each": ("blocks", True),
    "own messages, each": ("messages", True),
    "refusals stay as answers": ("answers", True),
    "only the newest text": ("newest", True),
    "no question": ("dropped", False),
    "no question, each": ("dropped", True),
}


class Client:
    def __init__(self, cfg, api="messages", form="only the newest text", headers=None):  # noqa: F811
        self.cfg, self.api, self.headers = cfg, api, headers or {}
        self.shape, self.each = FORMS[form]
        self.model = MODELS.get(api, "gpt-6.3-astra")
        self.question, self.said = (BIG,), []

    def body(self, turns):
        if self.api == "gemini":
            roles = {"assistant": "model"}
            contents = [
                {"role": roles.get(role, role), "parts": [{"text": text} for text in texts]}
                for role, texts in turns
            ]
            return json.dumps({"contents": contents}).encode()
        kinds = {"user": "text", "assistant": "text"}
        if self.api == "responses":
            kinds = {"user": "input_text", "assistant": "output_text"}
        messages = [
            {"role": role, "content": [{"type": kinds[role], "text": text} for text in texts]}
            for role, texts in turns
        ]
        field = "input" if self.api == "responses" else "messages"
        return json.dumps({"model": self.model, field: messages}).encode()

    def send(self, turns, **headers):
        body = self.body(turns)
        found = {**self.headers, **headers}
        return orchestrator.evaluate(body, self.model, "s", found, config=self.cfg)

    def ask(self, *question):
        """The held question."""
        self.question, self.said = question or (BIG,), []
        held = self.send([("user", self.question)])
        assert held.kind == "block"
        return held

    def turns(self):
        question = ("user", self.question)
        if self.shape == "newest":
            return [("user", self.said[-1:])]
        if self.shape == "dropped":
            return [("user", [text]) for text in self.said]
        if self.shape == "blocks":
            return [("user", (*self.question, *self.said))]
        between = [("assistant", ("Nothing was sent.",))] if self.shape == "answers" else []
        return [question, *(turn for text in self.said for turn in (*between, ("user", [text])))]

    def say(self, *texts):
        """The answer to the last of these texts."""
        for number, text in enumerate(texts, 1):
            self.said.append(text)
            if self.each or number == len(texts):
                outcome = self.send(self.turns())
        return outcome

    @property
    def status(self):
        found = PendingStore(self.cfg.audit_db_path).latest_hold(
            "s", model=self.model, headers=self.headers
        )
        return found.status if found else None


@pytest.fixture
def limits(monkeypatch):
    """The limit in tokens and the one in dollars of each decision."""
    found, real = [], orchestrator.decide

    def decide(*args, tip=None, **kwargs):
        found.append((tip.max_tokens, tip.max_cost_usd) if tip else (None, None))
        return real(*args, tip=tip, **kwargs)

    monkeypatch.setattr(orchestrator, "decide", decide)
    return found


every_form = pytest.mark.parametrize("form", FORMS)
every_api = pytest.mark.parametrize("api", APIS)


@every_api
@every_form
@pytest.mark.parametrize(
    ("words", "had"),
    [
        ([LOW], (None, 0.0001)),
        (["[TPK: max=1_tokens]"], (1, None)),
        ([HIGH], (None, 5.0)),
        ([LOW, HIGH], (None, 0.0001)),
        ([HIGH, LOW], (None, 0.0001)),
        ([HIGH, "[TPK: max=1_tokens]"], (1, 5.0)),
        (["[TPK: max=$0.0001 max=$5]"], (None, 0.0001)),
        (["[TPK: max=9k_tokens max=1_tokens max=2]"], (1, None)),
        (['[TPK: reason="[ABC-1] for now" max=1_tokens]'], (1, None)),
    ],
    ids=["low", "tokens", "high", "low high", "high low", "dollars and tokens"]
    + ["two in one", "three in one", "behind a bracket"],
)
def test_a_yes_sends_only_within_the_lowest_limit(cfg, limits, api, form, words, had):  # noqa: F811
    client = Client(cfg, api, form)
    client.ask()
    outcome = client.say(*words, "yes")
    assert limits[-1] == had
    if had == (None, 5.0):
        assert (outcome.kind, client.status) == ("replay", None)
        assert outcome.body == client.body([("user", client.question)])
        return
    assert (outcome.kind, outcome.http_status, client.status) == ("block", 402, "pending")
    error = json.loads(outcome.response_body)["error"]
    assert error["reason"] == "projected_exceeds_tip_ceiling"
    assert error["pending_id"] == outcome.pending_id
    assert "not within the limit that you set: max=" in error["message"]
    assert client.say("yes").kind == "block"  # Another "yes" does not lift it.
    assert client.say("no").kind == "cancel" and client.status is None


@every_api
@every_form
def test_a_yes_sends_nothing_after_an_estimate(cfg, api, form):  # noqa: F811
    client = Client(cfg, api, form)
    client.ask()
    outcome = client.say(ASK, "yes")
    assert (outcome.kind, client.status) == ("estimate", "pending")
    message = json.loads(outcome.response_body)["spend_guard"]["message"]
    assert "Nothing was sent.\n" in message
    assert message.endswith(
        "\nAfter an estimate, a 'yes' does not send the held request.\n"
        "Reply '[TPK: allow=once]' to send it once."
    )
    assert client.say("yes").kind == "estimate"
    assert (client.say(ONCE).kind, client.status) == ("replay", None)


@pytest.mark.parametrize("words", [LOW, ASK])
@pytest.mark.parametrize("text", ["{0}\n{1}", "{1}\n{0}"], ids=["behind", "in front"])
def test_a_directive_beside_a_text_of_the_client_is_alone(cfg, words, text):  # noqa: F811
    client = Client(cfg)
    client.ask()
    client.say(text.format("<system-reminder>Today is Sunday.</system-reminder>", words))
    assert client.say("yes").kind == ("block" if words == LOW else "estimate")


@every_form
@pytest.mark.parametrize("reply", [ONCE, "[TPK: allow=session]", "[TPK: bypass]", HIGH + " yes"])
def test_a_limit_restricts_each_approval(cfg, limits, form, reply):  # noqa: F811
    client = Client(cfg, "chat", form)
    client.ask()
    assert client.say(LOW, reply).kind == "block"
    assert limits[-1] == (None, 0.0001) and client.status == "pending"


def test_a_grant_has_the_limit(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    assert client.say("[TPK: max=$1]", "[TPK: allow=session]").kind == "replay"
    store = ContextApprovals(PendingStore(cfg.audit_db_path).path)
    risk = RiskEstimate(client.model, 0, 0, 1, 0, 1.01, 0.0, {})
    assert not store.redeem(scope_key("s", client.model, {}), risk)


@pytest.mark.parametrize("headers", [{}, THREAD], ids=["Claude Code", "Codex"])
@pytest.mark.parametrize("words", [LOW, ASK])
def test_a_client_that_keeps_an_estimate_as_an_answer(cfg, headers, words):  # noqa: F811
    """Claude Code and Codex keep a refused text in the turn, and an estimate ends the turn."""
    client = Client(cfg, "responses" if headers else "messages", headers=headers)
    client.ask()
    turns = [("user", [BIG, words])]
    client.send(turns)
    if words == ASK:
        turns += [("assistant", ["An estimate."]), ("user", ["yes"])]
    else:
        turns = [("user", [BIG, words, "yes"])]
    assert client.send(turns).kind == ("estimate" if words == ASK else "block")
    assert client.status == "pending"


def test_the_hold_keeps_the_limit_over_a_restart(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    client.say(LOW)
    reset_schema_cache_for_testing()
    assert client.say("yes").kind == "block"


def test_a_limit_that_cannot_be_stored_is_no_silent_loss(cfg, monkeypatch):  # noqa: F811
    client = Client(cfg)
    client.ask()

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ContextApprovals, "remember_reply", full)
    with pytest.raises(OSError):  # The caller of ``evaluate`` refuses the request.
        client.say(LOW)
    assert client.status == "pending"


# --- What does not count more than before ---------------------------------------------------


@every_form
@pytest.mark.parametrize(
    "words",
    [
        LOW + " yes",
        "[TPK: allow=once max=$0.0001]",
        "[TPK: reroute=skip]",
        ASK + " Write a poem.",
        "[TPK: cancel estimate=on]",
        "Hm.",
        "Go " + LOW,
        "> " + LOW,
        f"<system-reminder>{LOW}</system-reminder>",
        f"<system-reminder>{ASK}</system-reminder>",
    ],
)
def test_other_words_restrict_no_later_yes(cfg, limits, form, words):  # noqa: F811
    client = Client(cfg, "chat", form)
    client.ask()
    assert client.say(words, "yes").kind == "replay"
    assert limits[-1] == (None, None)


def test_the_limit_of_a_new_question_is_for_that_question(cfg, limits):  # noqa: F811
    client = Client(cfg)
    client.ask()
    assert client.say(LOW + " Write a poem.").kind == "reprompt"
    assert client.say("yes").kind == "replay"
    assert limits[-1] == (None, None)


@pytest.mark.parametrize("form", ["one message", "own messages", "only the newest text"])
@pytest.mark.parametrize("question", [(LOW + " " + BIG,), (BIG, LOW), (LOW, BIG), (BIG, HIGH, LOW)])
@pytest.mark.parametrize(("words", "had"), [([], None), ([HIGH], 5.0), ([LOW], 0.0001)])
def test_the_answer_to_a_question_with_a_limit_answers_that_limit(
    cfg,  # noqa: F811
    limits,
    form,
    question,
    words,
    had,
):
    client = Client(cfg, "messages", form)
    client.ask(*question)
    assert client.say(*words, "yes").kind == ("block" if had == 0.0001 else "replay")
    assert limits[-1] == (None, had)


@pytest.mark.parametrize("form", ["one message", "own messages"])
@pytest.mark.parametrize("words", [LOW, ASK])
def test_an_older_question_keeps_its_limit_for_itself(cfg, limits, form, words):  # noqa: F811
    client = Client(cfg, "messages", form)
    client.ask(BIG + "older")
    client.say(words)
    assert client.say("no").kind == "cancel"
    client.ask(*client.question, *client.said, BIG)
    assert client.say("yes").kind == "replay"
    assert limits[-1] == (None, None)


@pytest.mark.parametrize("words", [LOW, ASK])
@pytest.mark.parametrize("who", ["sub-agent", "thread", "session", "model"])
def test_the_words_for_another_hold_do_not_count(cfg, limits, words, who):  # noqa: F811
    client = Client(cfg, "responses", headers=THREAD)
    client.ask()
    turns = [("user", [words])]
    if who == "sub-agent":
        client.send(turns, **{"x-openai-subagent": "review"})
    elif who == "thread":
        client.send(turns, **{"thread-id": "22222222-2222-4222-8222-222222222222"})
    else:
        model = "gpt-5.5" if who == "model" else client.model
        session = "t" if who == "session" else "s"
        for texts in ([BIG], [words]):
            body = client.body([("user", texts)])
            orchestrator.evaluate(body, model, session, THREAD, config=cfg)
    assert client.say("yes").kind == "replay"
    assert limits[-1] == (None, None)


@pytest.mark.parametrize("place", ["tool result", "answer of the model"])
def test_words_that_the_user_did_not_type_do_not_count(cfg, limits, place):  # noqa: F811
    client = Client(cfg)
    client.ask()
    use = {"type": "tool_use", "id": "a", "name": "Bash", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "a", "content": LOW}
    messages = [{"role": "user", "content": BIG}]
    if place == "tool result":
        messages += [
            {"role": "assistant", "content": [use]},
            {"role": "user", "content": [result, {"type": "text", "text": "Hm."}]},
        ]
    else:
        messages += [{"role": "assistant", "content": LOW}, {"role": "user", "content": "Hm."}]
    for text in ("Hm.", "yes"):
        messages.append({"role": "user", "content": text})
        body = json.dumps({"model": client.model, "messages": messages}).encode()
        outcome = orchestrator.evaluate(body, client.model, "s", {}, config=cfg)
    assert (outcome.kind, limits[-1]) == ("replay", (None, None))


def test_words_at_a_refused_tool_call_count_in_a_later_request(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    result = {"type": "tool_result", "tool_use_id": "a", "content": "output"}
    said = [result, {"type": "text", "text": QUEUED % LOW}]
    body = json.dumps({"model": client.model, "messages": [{"role": "user", "content": said}]})
    outcome = orchestrator.evaluate(body.encode(), client.model, "s", {}, config=cfg)
    assert (outcome.audit_event, client.status) == ("pending_waiting", "pending")
    assert client.say("yes").kind == "block"


@pytest.mark.parametrize(
    ("question", "words", "kind"),
    [((BIG,), LOW, "block"), ((BIG,), ASK, "estimate"), ((LOW, BIG), "Hm.", "replay")],
    ids=["limit", "estimate", "only in the question"],
)
def test_a_hold_without_the_record_of_its_question(cfg, question, words, kind):  # noqa: F811
    """An earlier version stored it. The held request shows where the reply starts."""
    client = Client(cfg, "messages", "one message, each")
    client.ask(*question)
    with closing(sqlite3.connect(cfg.audit_db_path)) as db, db:
        db.execute("UPDATE pending_requests SET expired_question = NULL")
        db.execute("DELETE FROM expired_approval_uses")
    client.say(words)
    assert client.say("yes").kind == kind


# --- An expired hold, and a "yes" that was used -----------------------------------------------


@pytest.mark.parametrize("form", ["one message", "own messages, each", "only the newest text"])
def test_a_late_yes_has_the_limit(cfg, monkeypatch, form):  # noqa: F811
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])
    for words, kinds in ((HIGH, ("forward", "forward_modified")), (LOW, ("block",))):
        client = Client(cfg, "messages", form)
        client.ask()
        if client.each:
            client.say(words)
        else:
            client.said.append(words)
        late[0] += 700
        client.said.append("yes")
        # The "yes" now approves the request that it is in, so it needs a size to refuse.
        client.shape = "blocks" if client.shape == "newest" else client.shape
        outcome = client.send(client.turns())
        assert outcome.kind in kinds
        if words == LOW:
            error = json.loads(outcome.response_body)["error"]
            assert error["reason"] == "projected_exceeds_tip_ceiling"
        else:
            assert b"TPK" not in outcome.body


@every_form
@pytest.mark.parametrize("reply", ["yes", HIGH + " yes"])
def test_a_late_estimate_stops_a_late_yes(cfg, monkeypatch, form, reply):  # noqa: F811
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])
    client = Client(cfg, "messages", form)
    client.ask()
    late[0] = 700
    assert client.say(ASK).kind == "estimate"
    assert client.say(reply).body is None


def test_a_limit_does_not_renew_a_used_yes(cfg, monkeypatch):  # noqa: F811
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])
    client = Client(cfg)
    client.ask()
    late[0] = 700
    assert client.say("yes").kind == "forward"
    client.ask(BIG + "another")
    client.say(HIGH)
    assert (client.say("yes").kind, client.status) == ("block", "pending")


def test_a_held_yes_does_not_approve_itself_with_a_limit(cfg):  # noqa: F811
    client = Client(cfg)
    held = client.send([("user", [BIG]), ("assistant", ["ok"]), ("user", ["continue"])])
    client.say(HIGH)
    again = client.send([("user", [BIG]), ("assistant", ["ok"]), ("user", ["continue"])])
    assert (again.kind, again.pending_id, client.status) == ("block", held.pending_id, "pending")


# --- The answer, and the proxy ----------------------------------------------------------------


def test_the_answer_names_the_limits_and_what_to_do(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    outcome = client.say("[TPK: max=$2.5]", "[TPK: max=1_tokens]", "yes")
    error = json.loads(outcome.response_body)["error"]
    assert error["approval_prompt"] is None
    assert error["message"].startswith(
        "TokenPakGuard did not send the held request, because it is not within the limit that "
        "you set: max=$2.5 max=1_tokens.\n"
    )
    assert error["message"].endswith(
        "\nReply 'no' to cancel it.\n"
        "After that, send it again with a higher limit, or send a smaller request."
    )


def test_a_limit_in_dollars_without_prices(cfg):  # noqa: F811
    cfg.accounting_basis = "provider_tokens"
    client = Client(cfg)
    client.ask()
    error = json.loads(client.say(HIGH, "yes").response_body)["error"]
    assert error["reason"] == "tip_dollar_limit_unavailable"
    assert error["message"].endswith("Use max=Nk_tokens for a limit.")


def told(outcome):
    """The approvals that an answer offers above the user's own limit. The text and the field
    say that this limit stops the request, and that no "yes" sends it."""
    error = json.loads(outcome.response_body)["error"]
    message, record = error["message"], error["explanation"]
    assert (record["state"], record["limit"]["kind"]) == ("hard_stop", "directive")
    assert "The request will not be sent with this limit.\n" in message
    assert not any(words in message for words in ("yes", "requires approval", ONCE))
    assert "\nReply 'no' to cancel it.\nAfter that, send it again with a " in message
    return re.findall(r"^Reply '(.+ max=.+)' to send it once with a ", message, re.MULTILINE)


#: The texts that lead to an answer about the limit in the question itself.
OWN = {"first": (), "unclear": ("Hm.",), "again": ("no", None), "with a yes": ("{0} yes",)}
TOO_LOW = pytest.mark.parametrize("low", [LOW, "[TPK: max=1_tokens]"], ids=["dollars", "tokens"])


@every_api
@TOO_LOW
@pytest.mark.parametrize("state", OWN)
def test_above_the_own_limit_of_a_question(cfg, api, low, state):  # noqa: F811
    """Each way that the answer names works."""

    def refused():
        client = Client(cfg, api)
        outcome = client.ask(BIG if state == "with a yes" else f"{low} {BIG}")
        for text in OWN[state]:
            outcome = client.say(text.format(low)) if text else client.ask(*client.question)
        return client, outcome

    client, outcome = refused()
    [offer] = told(outcome)
    assert client.say(offer).kind == "replay"
    for again in (f"[TPK: max=900k_tokens] {BIG}", f"{HIGH} {BIG}", "A smaller request."):
        client, outcome = refused()
        assert client.say("no").kind == "cancel"
        assert client.send([("user", [again])]).kind in ("forward", "forward_modified")


@every_api
@TOO_LOW
@pytest.mark.parametrize("form", ["only the newest text", "one message", "own messages, each"])
def test_above_a_limit_since_the_question(cfg, api, low, form):  # noqa: F811
    client = Client(cfg, api, form)
    held = json.loads(client.ask().response_body)["error"]["explanation"]
    for text in (low, "Hm.", "yes", ONCE, "[TPK: allow=once max=900k_tokens]", None):
        outcome = client.say(text) if text else client.send([("user", client.question)])
        assert told(outcome) == []  # The lowest limit counts until the hold is cancelled.
        error = json.loads(outcome.response_body)["error"]
        assert not error.get("requires_approval") and error["approval_prompt"] is None
        same = ("uncertain_input_tokens", "output_allowance_tokens", "sent")
        assert [error["explanation"][name] for name in same] == [held[name] for name in same]
    message = json.loads(client.say(ASK).response_body)["spend_guard"]["message"]
    assert (
        "\nThe held request will not be sent with the limit that you set.\nReply 'no' to" in message
    )
    assert "yes" not in message and "allow=once" not in message
    assert client.say("no").kind == "cancel"
    assert client.send([("user", [f"{HIGH} {BIG}"])]).kind in ("forward", "forward_modified")


def test_a_late_yes_above_the_limit(cfg, monkeypatch):  # noqa: F811
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])
    client = Client(cfg, form="one message")
    client.ask()
    late[0] = 700
    [offer] = told(client.say(LOW, "yes"))
    assert client.say(offer).kind == "replay"


def test_a_limit_that_cannot_be_checked(cfg):  # noqa: F811
    cfg.accounting_basis = "provider_tokens"
    client = Client(cfg)
    outcome = client.ask(f"{HIGH} {BIG}")
    [offer] = told(outcome)
    assert "$5.00 limit of your directive cannot be checked here." in str(outcome.response_body)
    assert "k_tokens]" in offer and client.say(offer).kind == "replay"


def test_the_other_answers_stay(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    error = json.loads(client.say(HIGH).response_body)["error"]
    assert "Reply 'yes' to send the held request once.\n" in error["message"]
    assert error["explanation"]["state"] == "approval_required" and error["approval_prompt"]
    client.say(ASK)
    message = json.loads(client.say("Hm.").response_body)["error"]["message"]
    assert "Reply 'yes'" not in message and f"\nReply '{ONCE}' to send it once.\n" in message


@pytest.mark.parametrize(
    "session, headers, said",
    [
        ("", {}, "Retry the original request with a session identifier, or send it with a higher"),
        ("s", {"x-claude-code-agent-id": "a"}, "Set a higher limit there, or give the subagent"),
    ],
)
def test_where_nobody_can_answer(cfg, session, headers, said):  # noqa: F811
    def ask(text):
        body = Client(cfg).body([("user", [f"{text} {BIG}"])])
        return orchestrator.evaluate(body, MODELS["messages"], session, headers, config=cfg)

    error = json.loads(ask("[TPK: max=1_tokens]").response_body)["error"]
    assert said in error["message"] and "allow=once" not in error["message"]
    assert error["explanation"]["state"] == "blocked"
    if not session:
        assert ask("[TPK: max=900k_tokens]").kind in ("forward", "forward_modified")


def test_the_row_of_an_answer_says_the_same(cfg):  # noqa: F811
    client = Client(cfg)
    for low in (LOW, "[TPK: max=1_tokens]"):
        client.ask(f"{low} {BIG}")
        client.say("Hm.")
        client.say("no")
    assert flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM spend_guard_audit ORDER BY id").fetchall()
        shown = _explain.shown_events(db, rows)
    texts = [event["text"] for event in shown if event["event_type"] in ("block", "reprompt")]
    assert len(texts) == 4
    for text in texts:
        assert "The request will not be sent with this limit." in text and "approv" not in text


@pytest.mark.parametrize("reply", ["[TPK: max=1_tokens] yes", "[TPK: allow=once max=5$]", None])
def test_a_refused_approval_has_a_row(cfg, reply):  # noqa: F811
    """The row says the same as the answer, and it has the limit, also one of 0."""
    client = Client(cfg)
    client.ask()
    outcome = client.say(reply) if reply else client.say("[TPK: max=0_tokens]", "yes")
    error = json.loads(outcome.response_body)["error"]
    assert flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM spend_guard_audit ORDER BY id DESC").fetchone()
        [shown] = _explain.shown_events(db, [row])
    assert (row["event_type"], row["reason"]) == ("pending_waiting", error["reason"])
    assert row["pending_id"] == outcome.pending_id
    assert shown["explanation"] == error["explanation"]
    assert json.loads(row["tip_directive_json"]).get("max_tokens") == {
        "[TPK: max=1_tokens] yes": 1,
        None: 0,
    }.get(reply)


def test_an_approval_that_another_request_used_first_after_the_end_of_the_hold(cfg, monkeypatch):  # noqa: F811
    """Between the check and the claim, the hold can end. The row says the same as the answer."""
    client = Client(cfg)
    held = client.ask()
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])

    def lost(*_args, **_kwargs):
        late[0] = 700
        raise ReplyClaimLost

    monkeypatch.setattr(ContextApprovals, "consume_held", lost)
    outcome = client.say("[TPK: allow=once] go")
    error = json.loads(outcome.response_body)["error"]
    assert (outcome.body, error["reason"]) == (None, "pending_hold_expired")
    assert flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM spend_guard_audit ORDER BY id DESC").fetchone()
        [shown] = _explain.shown_events(db, [row])
    assert (row["event_type"], row["pending_id"]) == ("pending_expired", held.pending_id)
    assert shown["explanation"] == error["explanation"]


def test_a_closed_question_behind_a_transform_is_not_held_again(rig, monkeypatch):  # noqa: F811
    """The hold has the changed request, so only the check behind the transform finds it."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    r = rig(_replace_history("x" * 100_000))
    held = _error(r.post(_request()))["pending_id"]
    question = _request()
    question["messages"].append({"role": "user", "content": "no"})
    assert r.post(question).status_code == 200
    again = _error(r.post(_request()))
    assert again["pending_id"] == held and r.sent == []
    assert "the same request was held and closed a moment ago." in again["message"]


@pytest.mark.parametrize("wrapped", [False, True], ids=["built-in", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("switched", [False, True], ids=["same model", "other model"])
@pytest.mark.parametrize("words", [LOW, HIGH, ASK])
def test_the_proxy(rig, monkeypatch, wrapped, reservations, switched, words):  # noqa: F811
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    r = rig(_replace_history("x" * 100_000, "gpt-4o-mini") if switched else None)
    question = _request()
    _error(r.post(question))
    question["messages"].append({"role": "user", "content": words})
    assert r.post(question).status_code == (200 if words == ASK else 402)
    question["messages"].append({"role": "user", "content": "yes"})
    found = r.post(question)
    assert found.status_code == (402 if words == LOW else 200)
    assert len(r.sent) == (words == HIGH)
    assert r.holds == (["consumed"] if words == HIGH else ["pending"])
    if words == LOW:
        assert "that you set: max=$0.0001" in _error(found)["message"]


def test_a_directive_with_a_limit_and_no_estimate_stays_as_it_is(cfg):  # noqa: F811
    """What a hold keeps is only what it needs: a limit alone, no approval and no text."""
    client = Client(cfg)
    held = client.ask()
    client.say("[TPK: max=$2 reason=secret-words]")
    store = ContextApprovals(PendingStore(cfg.audit_db_path).path)
    [row] = store._rows(
        "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
        f"limit:{held.pending_id}",
    )
    assert json.loads(row[0]) == {
        "max_cost_usd": 2.0,
        "max_tokens": None,
        "unread_max": "",
        "estimate_only": False,
    }
    hold = PendingStore(cfg.audit_db_path).get_by_id(held.pending_id)
    assert store.limits_of_hold(hold) == TIPDirective(max_cost_usd=2.0, limit_only=True)
    usage_anchor.reset_for_testing()
