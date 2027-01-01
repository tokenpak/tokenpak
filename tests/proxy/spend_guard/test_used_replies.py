"""Each reply that an answer offers sends the held request, also when the user sent it before.

A reply counts once. A client that sends only its newest text sends the same request for the
second "yes" of a session as for the first one, so an answer offers another reply then.
"""

from __future__ import annotations

import json
import re
import time

import pytest

from tokenpak.proxy import held_route
from tokenpak.proxy.tokenpak_guard import evaluate, orchestrator
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

from .test_framed_replies import cfg  # noqa: F401
from .test_limit_table import offers  # noqa: F401
from .test_limits_since_the_question import APIS, BIG, Client
from .test_reroute_limit_precedence import _error, _isolated, _request, rig  # noqa: F401

ONCE = "[TPK: allow=once]"
HERE = "[TPK: allow=once reroute=skip] continue"
LIMIT = "[TPK: max=1k]"
THREAD = "00000000-0000-4000-8000-000000000001"
#: What the user sent before in the session, each for a request of its own. The one with the
#: limit is what an answer offers after that limit.
BEFORE = [(), ("yes",), (ONCE,), ("yes", ONCE), (LIMIT,), ("yes", ONCE, LIMIT, HERE)]
#: What the user says to the held request before the reply, if anything.
STATES = {
    "asked": None,
    "asked again": "",
    "unclear": "Hm.",
    "estimate": "[TPK: estimate]",
    "limit": LIMIT,
    "estimate and limit": "[TPK: estimate max=1k]",
    "refused approval": "[TPK: allow=once max=1_tokens]",
    "used reply": "again",
}


class Session(Client):
    def __init__(self, cfg, session, **more):  # noqa: F811
        super().__init__(cfg, **more)
        self.session = session

    def send(self, turns, **headers):
        found = {**self.headers, **headers}
        return evaluate(self.body(turns), self.model, self.session, found, config=self.cfg)

    @property
    def status(self):
        found = PendingStore(self.cfg.audit_db_path).latest_hold(
            self.session, model=self.model, headers=self.headers
        )
        return found.status if found else None

    def before(self, offers, *replies):  # noqa: F811
        """Each reply sends a request of its own. Returns these replies."""
        used = []
        for number, reply in enumerate(replies):
            self.ask(f"{number} {BIG}")
            if reply == LIMIT:
                [reply] = offers(self.say(LIMIT))
            used.append(reply)
            assert self.say(reply).kind == "replay", reply
        return used

    def answer(self, state, used=()):
        """The last answer about a held request in this state."""
        held = self.ask(f"now {BIG}")
        said = STATES[state]
        if said == "again":  # A reply that was used does nothing.
            if not used:
                pytest.skip("nothing was used")
            return self.say(used[0])
        if said == "":
            return self.send([("user", self.question)])
        return held if said is None else self.say(said)


@pytest.mark.parametrize("form", ["only the newest text", "one message", "own messages"])
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("before", BEFORE, ids=lambda said: " + ".join(said) or "nothing")
def test_each_offered_reply_sends_once(cfg, offers, before, state, form):  # noqa: F811
    newest = form == "only the newest text"
    if state == "used reply" and not newest:
        pytest.skip("with its history the client sends a new one")

    def held(session):
        client = Session(cfg, session, form=form)
        used = client.before(offers, *before)
        return client, client.answer(state, used), used

    count = len(offers(held("first")[1]))
    assert count
    for number in range(count):
        client, answer, used = held(f"copy {number}")
        reply = sorted(offers(answer))[number]
        assert not (newest and reply in used)
        sent = client.say(reply)
        assert (sent.kind, client.status) == ("replay", None), reply
        assert sent.body == client.body([("user", client.question)])
        if newest:  # The same text for the next request is a repeated one, and its answer helps.
            client.ask(f"next {BIG}")
            again = client.say(reply)
            assert (again.body, client.status) == (None, "pending")
            other = sorted(offers(again))
            assert other and reply not in other
            assert client.say(other[0]).kind == "replay"


@pytest.mark.parametrize("form", ["only the newest text", "one message"])
@pytest.mark.parametrize("state", [state for state in STATES if state != "used reply"])
@pytest.mark.parametrize("before", [("yes",), (ONCE,), ("yes", ONCE)], ids=" + ".join)
def test_the_same_question_again(cfg, offers, before, state, form):  # noqa: F811
    """A client that forgets an exchange sends the same history again, with the same reply."""

    def held(session):
        client = Session(cfg, session, form=form)
        for reply in before:
            client.ask(f"now {BIG}")
            if client.say(reply).kind != "replay":  # The hold is for the next reply.
                assert client.say("no").kind == "cancel"
        return client, client.answer(state)

    for number in range(len(offers(held("first")[1]))):
        client, answer = held(f"copy {number}")
        reply = sorted(offers(answer))[number]
        assert client.say(reply).kind == "replay", reply


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("late", [False, True], ids=["open", "expired"])
def test_a_used_yes_in_each_request_form(cfg, offers, monkeypatch, api, late):  # noqa: F811
    client = Session(cfg, "s", api=api)
    client.before(offers, "yes", ONCE)
    client.ask()
    if late:
        real = orchestrator.time.time
        monkeypatch.setattr(orchestrator.time, "time", lambda: real() + 700)
        assert client.ask().pending_id  # The user sends the question again.
    answer = client.say("yes")
    [reply] = offers(answer)
    assert re.fullmatch(r"\[TPK: allow=once reason=[0-9a-f]{8}\]", reply)
    assert answer.pending_id.endswith(reply[-9:-1])
    assert client.say(reply).kind == "replay"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("headers", [{}, {"thread-id": THREAD}], ids=["session", "thread"])
def test_a_yes_behind_the_same_question_counts_again(cfg, offers, api, headers):  # noqa: F811
    """So the answer offers it, and does not say that it was used."""
    client = Session(cfg, "s", api=api, headers=headers)
    for _ in range(3):
        held = client.ask(f"now {BIG}")
        assert "yes" in offers(held) and b"already used" not in held.response_body
        assert client.say("yes").kind == "replay"
    # Behind another question it is a repeated reply.
    assert "yes" not in offers(client.ask(f"next {BIG}"))
    assert client.say("yes").body is None


def test_the_yes_of_another_thread_is_not_used(cfg, offers):  # noqa: F811
    first = Session(cfg, "s", headers={"thread-id": THREAD})
    first.before(offers, "yes")
    second = Session(cfg, "s", headers={"thread-id": THREAD[:-1] + "2"})
    assert "yes" in offers(second.ask())
    assert second.say("yes").kind == "replay"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("headers", [{}, {"thread-id": THREAD}], ids=["session", "thread"])
@pytest.mark.parametrize("form", ["only the newest text", "one message", "own messages"])
@pytest.mark.parametrize("reply", ["yes", "ok", ONCE])
def test_the_same_question_after_a_late_approval(
    cfg,  # noqa: F811
    offers,  # noqa: F811
    monkeypatch,
    api,
    headers,
    form,
    reply,
):
    """The store also keeps the fingerprint of a late reply, so it never counts again."""
    client = Session(cfg, "s", api=api, headers=headers, form=form)
    client.ask()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 700)
    late = client.say(reply)
    if form == "only the newest text" and reply == ONCE:
        # Nothing is left to send, so this approval is not used.
        assert (late.kind, late.body) == ("reprompt", None)
        assert ONCE in offers(client.ask()) and client.say(ONCE).kind == "replay"
        return
    assert late.body is not None and client.status is None
    # The client forgets the exchange and sends the question again.
    held = client.ask()
    found = offers(held)
    assert found and reply not in found
    assert ("already used 'yes'" in json.loads(held.response_body)["error"]["message"]) is (
        reply == "yes"
    )
    # The protection stays: the same request as before sends nothing.
    assert client.say(reply).body is None
    for number, offered in enumerate(sorted(found)):
        if number:
            client.ask(f"next {BIG}")
            found = offers(client.ask(f"next {BIG}"))
        client.said = []
        assert offered in found and client.say(offered).kind == "replay", offered


def test_two_threads_use_the_same_approval_at_once(cfg, offers):  # noqa: F811
    """A directive counts once in the session. The second thread gets one that still counts."""
    threads = [
        Session(cfg, "s", headers={"thread-id": THREAD[:-1] + number}) for number in ("1", "2")
    ]
    for client in threads:
        client.ask()
    body = threads[0].body([("user", (ONCE,))])
    read = [
        orchestrator.prepare_inbound(body, one.model, "s", one.headers, config=cfg).context
        for one in threads
    ]
    first, second = (
        orchestrator.admit_final(one, one.scope_replay.raw_request_blob, threads[0].model)
        for one in read
    )
    assert (first.kind, second.kind, second.body) == ("replay", "block", None)
    assert ONCE not in offers(second)
    assert "yes" in offers(second) and threads[1].say("yes").kind == "replay"


def test_the_answer_says_why_a_yes_does_not_count(cfg):  # noqa: F811
    def text(outcome):
        body = json.loads(outcome.response_body)
        return (body.get("error") or body["spend_guard"])["message"]

    client = Session(cfg, "s")
    client.before(None, "yes")
    used = "You already used 'yes' in this session. It can count only once."
    asked = "After an estimate, a 'yes' does not send the held request."
    for answer in (client.ask(), client.say("yes"), client.say("Hm.")):
        assert used in text(answer) and "Reply 'yes'" not in text(answer)
    assert asked in text(client.say("[TPK: estimate]"))
    for answer in (client.say("yes"), client.say("Hm.")):
        assert asked in text(answer) and used not in text(answer)


def test_an_expired_question_that_grew(cfg, offers, monkeypatch):  # noqa: F811
    """The new question for a larger request offers no "yes" that was used before."""
    cfg.default_context_window_percent = 90
    cfg.block_cost_usd = 0.01
    client = Session(cfg, "s")
    client.before(offers, "yes")
    client.ask()
    real = orchestrator.time.time
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + 700)
    grown = client.send([("user", (BIG, "y" * 900_000, "yes"))])
    message = json.loads(grown.response_body)["error"]["message"]
    assert "The earlier hold expired" in message and "reply yes" not in message
    [reply] = offers(grown)
    assert client.say(reply).kind == "replay"


@pytest.mark.parametrize("headers", [{}, {"thread-id": THREAD}], ids=["session", "thread"])
def test_the_grown_question_comes_again(cfg, offers, monkeypatch, headers):  # noqa: F811
    """The late reply to it approved nothing, but its fingerprint stops the same request."""
    cfg.default_context_window_percent = 90
    cfg.block_cost_usd = 0.01
    client = Session(cfg, "s", form="one message", headers=headers)
    client.ask()
    now, real = [700], time.time
    monkeypatch.setattr(time, "time", lambda: real() + now[0])
    client.question = (BIG, "y" * 900_000)
    assert client.say("yes").kind == "block"
    assert client.say("no").kind == "cancel"
    now[0] += 60
    [reply] = offers(client.ask(*client.question))
    assert reply != "yes" and client.say(reply).kind == "replay"


def test_a_closed_request_goes_out_with_the_offered_directive(cfg):  # noqa: F811
    client = Session(cfg, "s")
    assert client.send([("user", (f"{ONCE} {BIG}",))]).body is not None
    client.ask()
    assert client.say("no").kind == "cancel"
    message = json.loads(client.send([("user", (BIG,))]).response_body)["error"]["message"]
    [directive] = re.findall(r"Or put '(.+?)' in front of it to send it once\.", message)
    assert client.send([("user", (f"{directive} {BIG}",))]).body == client.body([("user", (BIG,))])


@pytest.mark.parametrize("limit", ["", "[TPK: max=1k]", "[TPK: max=1_tokens]"])
@pytest.mark.parametrize("used", [False, True])
@pytest.mark.parametrize("forecast", [True, False], ids=["reroute", "no forecast"])
def test_the_pause_of_session_reroute(rig, monkeypatch, forecast, used, limit):  # noqa: F811
    """It offers one reply that answers both questions, and none above a limit of the user."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    def say(text):
        return r.post(_request(messages=[{"role": "user", "content": text}]))

    if used:
        for reply in (HERE, HERE.replace("once", "once max=30k_tokens")):
            _error(r.post(_request()))
            assert say(reply).status_code == 200
    sends = len(r.sent)
    _error(r.post(_request()))
    if limit:
        _error(say(limit))
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    if not forecast:

        def fail(*_args, **_kwargs):
            raise RuntimeError("no forecast")

        monkeypatch.setattr(held_route, "_forecast", fail)
    paused = _error(say(ONCE if limit else "yes"))
    offered = re.findall(r"Reply '([^']+)' to continue here once", paused["message"])
    assert "reroute" in paused["type"] and len(r.sent) == sends
    if limit == "[TPK: max=1_tokens]":
        assert offered == [] and paused["bypass_directive"] is None
        assert "Reply 'no' to cancel." in paused["message"]
        return
    [reply] = offered
    assert reply == f"{paused['bypass_directive']} continue"
    assert used is (reply.find("reason=") > 0)
    assert say(reply).status_code == 200
    assert (len(r.sent), r.holds[-1]) == (sends + 1, "consumed")
