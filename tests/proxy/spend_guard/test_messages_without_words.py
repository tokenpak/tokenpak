"""A message with only background information or a file behind the newest text of the user.

A client can send such a message after the one with the text. What the user stops, limits or
asks in that text is decided as if nothing stood behind it.
"""

from __future__ import annotations

import json

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .test_framed_like_plain import ASK, ASKS, LOW, STOP, blocks
from .test_framed_replies import MODEL, hold, status, wire
from .test_reply_target import IMAGE, _grant
from .test_reroute_limit_precedence import _isolated  # noqa: F401

REMINDER = {"type": "text", "text": "<system-reminder>Today's date is Sunday.</system-reminder>"}
FILE = {
    "type": "document",
    "source": {"type": "text", "media_type": "text/plain", "data": "Some notes."},
}
#: What stands behind the text: blocks of the same message, and messages of their own.
BEHIND = {
    "nothing": ([], []),
    "block": ([REMINDER], []),
    "message": ([], [[REMINDER]]),
    "string": ([], [REMINDER["text"]]),
    "two messages": ([], [[REMINDER], [REMINDER]]),
    "file": ([], [[FILE]]),
    "image": ([], [[IMAGE]]),
}
STOPS = [(STOP,), (STOP + " Go on",), ("A", STOP), ("no",), (LOW + "no",), ("A", "no")]
ASKED = [(ASKS,), (ASK + "Go on",), (LOW + "Go on",), ("Go on",)]
APPROVALS = [("yes",), ("[TPK: allow=once]",), ("[TPK: allow=session]",), ("[TPK: bypass]",)]
NOT_SENT = {"block": "refused", "reprompt": "refused", "estimate": "counted"}


def decided(path, texts, form, behind, held, granted):
    """What happens to the request, its hold and the grant of the session, and what is sent."""
    config = SpendGuardConfig()
    config.audit_db_path = str(path)
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    front = ("x" * 80_000,) if held == "asked" else ()
    if held == "other":
        hold(config)
    if held == "asked":
        asked = orchestrator.evaluate(wire(blocks((), form, front)), MODEL, "s", {}, config=config)
        assert asked.kind == "block"
    grant = _grant(path, MODEL, "s") if granted else None
    more, messages = BEHIND[behind]
    body = json.loads(wire([*blocks(texts, form, front), *more]))
    body["messages"] += [{"role": "user", "content": content} for content in messages]
    outcome = orchestrator.evaluate(json.dumps(body).encode(), MODEL, "s", {}, config=config)
    kept = grant is not None and ContextApprovals(path).active(grant)
    sent = outcome.kind.startswith("forward") or outcome.kind == "replay"
    kind = "sent" if sent else NOT_SENT.get(outcome.kind, outcome.kind)
    return (kind, status(config), kept), outcome.body


@pytest.mark.parametrize("held", ["", "other", "asked"])
@pytest.mark.parametrize("form", ["plain", "queued", "refused"])
@pytest.mark.parametrize("texts", [*STOPS, *ASKED, *APPROVALS], ids=" + ".join)
def test_a_message_without_words_changes_nothing(tmp_path, texts, form, held):
    for granted in (False, True):
        found = {}
        for behind in BEHIND:
            path = tmp_path / f"{behind}-{granted}.db"
            found[behind], body = decided(path, texts, form, behind, held, granted)
            if found[behind][0] == "sent" and texts not in APPROVALS:
                assert b"TPK" not in body, behind
        expected = dict.fromkeys(BEHIND, found["nothing"])
        if texts in STOPS and (held or texts[-1] == STOP):
            assert found["nothing"] == ("cancel", None, False)
        if texts in APPROVALS and form == "plain" and held:
            # An approval counts in the last message only. The question stays open.
            assert found["nothing"] == ("sent", None, granted)
            expected |= {
                behind: ("refused", "pending", granted)
                for behind, (_, messages) in BEHIND.items()
                if messages
            }
        assert found == expected


@pytest.mark.parametrize("behind", BEHIND)
@pytest.mark.parametrize("form", ["queued", "refused"])
def test_a_no_in_words_of_the_client_in_front_of_more_text(tmp_path, form, behind):
    for number, held in enumerate(("other", "asked")):
        path = tmp_path / f"{number}.db"
        found, _ = decided(path, ("no", "A"), form, behind, held, True)
        assert found == ("cancel", None, False)
