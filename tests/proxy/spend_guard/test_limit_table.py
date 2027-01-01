"""Each way that a limit or an estimate comes, with each value, each next reply and a full disk,
also when the user sent that reply before in the session.

One rule for each cell: nothing goes out above the lowest limit that the user set for the
hold, nothing after an estimate without an explicit approval, and each reply that an answer
offers works.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from itertools import product

import pytest

from tokenpak.proxy import held_route
from tokenpak.proxy.tokenpak_guard import evaluate
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

from .test_framed_replies import cfg  # noqa: F401
from .test_limits_since_the_question import BIG, Client

#: What a text does to a later approval: ``above`` stops each one, ``unread`` each one without
#: a limit that TokenPak can read, ``asked`` a plain "yes".
STOPS = {
    "[TPK: max=$5]": set(),
    "[TPK: max=$0.0001]": {"above"},
    "[TPK: max=1_tokens]": {"above"},
    "[TPK: max=$0]": {"above"},
    "[TPK: max=0_tokens]": {"above"},
    "[TPK: max=1k]": {"unread"},
    "[TPK: max=$5] [TPK: max=1_tokens]": {"above"},
    "[TPK: reason=x] [TPK: max=1k]": {"unread"},
    "[TPK: estimate]": {"asked"},
    "[TPK: estimate max=$5]": {"asked"},
    "[TPK: estimate max=$0]": {"asked", "above"},
    "[TPK: estimate max=0_tokens]": {"asked", "above"},
    "[TPK: estimate max=1k]": {"asked", "unread"},
}
VALUES = [
    (),
    *((text,) for text in STOPS),
    ("[TPK: max=$5]", "[TPK: max=1k]"),
    ("[TPK: max=1k]", "[TPK: max=$5]"),
    ("[TPK: max=$0]", "[TPK: max=1k]"),
]
#: The next reply of the user, and what stops it.
REPLIES = {
    "yes": {"above", "unread", "asked"},
    "[TPK: allow=once]": {"above", "unread"},
    "[TPK: allow=once max=$5]": {"above"},
    "no": set(),
}
REFUSED = "[TPK: allow=once max=1_tokens]"  # An approval that never sends the held request.

#: The texts of the request that has the limit, when it is not the one with the next reply.
PLACES = {
    "in the question": None,
    "before the reply": None,
    "own request": lambda *said: said,
    "behind a yes": lambda *said: ("yes", *said),
    "beside a yes": lambda *said: (*said[:-1], f"{said[-1]} yes"),
    "with other words": lambda *said: (*said[:-1], f"{said[-1]} Hm."),
    "with a refused approval": lambda *said: (*said, REFUSED),
}
#: What the client sends of its earlier texts.
SHAPES = ("all in one message", "all in own messages", "only the new texts")


def kept(place, said, shape, full):
    """What restricts the next reply, without the known exceptions."""
    if place == "in the question":
        return set()  # Each approval answers this limit. See ``test_guard_state_transitions``.
    if full and shape == "only the new texts" and place != "before the reply":
        return set()  # The refusal of that request offered nothing, and no text comes again.
    if place in ("beside a yes", "with other words"):
        # It was for that text only. See ``test_reply_target``. But while the client sends its
        # texts again, the limit counts, except that of an approval.
        *said, last = said
        approval = place == "beside a yes" and "asked" not in STOPS[last]
        if shape != "only the new texts" and not approval:
            return set().union(*(STOPS[text] for text in said), STOPS[last] - {"asked"})
    return set().union(*(STOPS[text] for text in said))


class Chat(Client):
    """A client that sends one or more texts in a request, and its guard with a full disk."""

    def __init__(self, cfg, shape, session):  # noqa: F811
        super().__init__(cfg)
        self.shape, self.session = shape, session

    def send(self, turns, **headers):
        return evaluate(self.body(turns), self.model, self.session, headers, config=self.cfg)

    @property
    def status(self):
        found = PendingStore(self.cfg.audit_db_path).latest_hold(
            self.session, model=self.model, headers={}
        )
        return found.status if found else None

    def request(self, *texts):
        self.said += texts
        if self.shape == "all in one message":
            return self.send([("user", (*self.question, *self.said))])
        if self.shape == "all in own messages":
            texts = self.said
        first = [("user", self.question)] if self.shape == "all in own messages" else []
        return self.send([*first, *(("user", [text]) for text in texts)])

    def disk(self, full):
        """No row about a limit and no audit row can be written, or each one again."""
        with closing(sqlite3.connect(self.cfg.audit_db_path)) as db, db:
            for table, rows in (
                ("expired_approval_uses", "NEW.scope_key LIKE 'limit:%'"),
                ("spend_guard_audit", "1"),
            ):
                db.execute(f"DROP TRIGGER IF EXISTS full_{table}")
                if full:
                    db.execute(
                        f"CREATE TRIGGER full_{table} BEFORE INSERT ON {table} WHEN {rows} "
                        "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
                    )


@pytest.fixture
def offers(cfg, tmp_path, monkeypatch):  # noqa: F811
    """The replies that an answer offers in its text, its prompt and its actions."""
    monkeypatch.setenv("TOKENPAK_REROUTE_HANDOFF_MODE", "advise")
    places = cfg.audit_db_path, str(tmp_path / "handoffs")
    monkeypatch.setattr(held_route, "_transfer_places", lambda _cfg: places)

    def read(outcome):
        body = json.loads(held_route._with_handoff(outcome).response_body)
        answer = body.get("error") or body["spend_guard"]
        found = set(re.findall(r"^Reply '(.+?)' to send ", answer["message"], re.MULTILINE))
        if answer.get("approval_prompt"):
            found.add("yes")
        if outcome.kind != "estimate":
            assert answer.get("requires_approval", bool(found)) is bool(found)
            actions = {one["id"]: one.get("reply") for one in answer.get("actions", ())}
            if outcome.pending_id:
                assert {*actions} == {"cancel", "reroute"} | ({"continue_once"} if found else set())
                found |= {actions["continue_once"]} if found else set()
        return found

    return read


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("said", VALUES, ids=lambda said: " + ".join(said) or "nothing")
@pytest.mark.parametrize("place", PLACES)
def test_each_cell(cfg, offers, place, said, shape):  # noqa: F811
    stops = set().union(*(STOPS[text] for text in said))
    if place == "in the question" and (said == ("[TPK: max=$5]",) or "asked" in stops):
        pytest.skip("it opens no hold")
    if not said and place not in ("in the question", "with a refused approval"):
        pytest.skip("the same cell as in the question")

    def check(answer, stops):
        """An answer that sends nothing offers a reply when one works, and none that does not."""
        assert (answer.body, client.status) == (None, "pending")
        found = offers(answer)
        if found or answer.kind != "estimate":  # One that restricts nothing is only a number.
            assert bool(found) is ("above" not in stops)
        for reply in found:
            kind = re.sub(r"max=[^]]+", "max=$5", re.sub(r" reason=\w+", "", reply))
            assert not stops & REPLIES[kind]
        return found - {"yes"}

    disks = ("free", "full", "free, used")
    for number, (disk, reply) in enumerate(product(disks, REPLIES)):
        full, used = disk == "full", disk == "free, used"
        client = Chat(cfg, shape, f"session {number}")
        for before in ("yes", "[TPK: allow=once]") if used else ():
            client.ask(f"Before. {BIG}")  # A "yes" behind the same question counts again.
            assert client.request(before).kind == "replay"
        client.ask(" ".join((*said, BIG)) if place == "in the question" else BIG)
        texts, now = [reply], kept(place, said, shape, full)
        client.disk(full)
        if place == "before the reply":
            texts = [*said, reply]
        elif PLACES[place]:
            first = client.request(*PLACES[place](*said))
            if first.kind == "replay":  # Within the limit in the text of the "yes" or behind it.
                assert STOPS[said[-1]] == set() and "above" not in stops
                client.disk(False)
                continue
            if "state_unavailable" in str(first.response_body):
                assert full and said and offers(first) == set()
                assert (first.body, client.status) == (None, "pending")
                assert "Send the limit again before you approve" in str(first.response_body)
            else:
                check(first, now)
            client.disk(False)
        answer = client.request(*texts)
        if "state_unavailable" in str(answer.response_body):
            assert full and place == "before the reply" and offers(answer) == set()
            assert (answer.body, client.status) == (None, "pending")
        elif reply == "no":
            assert (answer.kind, client.status) == ("cancel", None)
        elif now & REPLIES[reply]:
            for offer in check(answer, now):
                assert client.request(offer).kind == "replay"
                break
        elif used and answer.kind != "replay":
            # It was used, so it sends nothing again. The answer offers another one, which sends.
            assert reply in ("yes", "[TPK: allow=once]")
            [offer] = check(answer, now)
            assert offer != reply and client.request(offer).kind == "replay"
        else:
            assert (answer.kind, client.status) == ("replay", None)
            assert not (used and shape == "only the new texts" and texts == ["yes"])
        client.disk(False)
