"""An approval with a limit that TokenPak cannot read sends nothing without a limit."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue
from tokenpak.proxy.tokenpak_guard.directive import parse_directive

from .test_audit_directive_text import NAME, SECRET
from .test_framed_replies import cfg  # noqa: F401
from .test_limits_since_the_question import BIG, Client, every_api
from .test_reroute_limit_precedence import _error, _isolated, _request, rig  # noqa: F401

#: The limit as the user wrote it, and what the answer names.
UNREAD = {
    "max=5$": "max=5$",
    "max=five": "max=five",
    "max=$1,000": "max=$1,000",
    "max=100k": "max=100k",
    "max=$inf": "max=$inf",
    "max=1e999": "max=1e999",
    "max=$nan": "max=$nan",
    "max=": "max=",
    "max = $5": "max=",
    "max:$5": "max:$5",
    "max_tokens=5": "max_tokens=5",
    "max='five dollars'": "max='five dollars'",
}
#: With a correct one beside it, which can be for another unit. That one is an approval.
BESIDE = {
    "max=5$ max=100000_tokens": "max=5$",
    "max=$5 max=100k": "max=100k",
    "max=five max=$5": "max=five",
}
APPROVALS = [
    "[TPK: allow=once {0}]",
    "[TPK: allow=15m {0}] go",
    "[TPK: {0} allow=session] go",
    "[TIP: bypass {0}]",
    "[TPK: {0}] yes",
]
SENT = ("forward", "forward_modified", "replay")


def refused(outcome, named=None):
    """The approval that the answer offers."""
    assert (outcome.kind, outcome.http_status, outcome.body) == ("block", 402, None)
    error = json.loads(outcome.response_body)["error"]
    message = error["message"]
    assert error["reason"] == "tip_limit_unreadable"
    assert error["explanation"]["state"] == "hard_stop"
    assert "The request will not be sent with this limit.\nNothing was sent.\n" in message
    assert "yes" not in message and "[TPK: allow=once]" not in message
    if named is not None:
        assert f"\nTokenPak cannot read the limit '{named}' of your directive." in message
    [offer] = re.findall(r"^Reply '(.+ max=.+)' to send it once with a ", message, re.MULTILINE)
    return offer


@every_api
@pytest.mark.parametrize("approval", APPROVALS)
@pytest.mark.parametrize("limit", {**UNREAD, **BESIDE})
def test_an_approval_of_a_hold(cfg, api, approval, limit):  # noqa: F811
    client = Client(cfg, api)
    client.ask()
    offer = refused(client.say(approval.format(limit)), {**UNREAD, **BESIDE}[limit])
    assert client.status == "pending"
    assert client.say(offer).kind == "replay" and client.status is None
    client.ask(f"{BIG} another")  # No grant is left for the next request.


def test_the_value_has_a_field_of_its_own(cfg):  # noqa: F811
    """``setting`` is the name of a setting. Each later answer about the hold has the value too."""
    client = Client(cfg)
    first = client.ask(f"[TPK: allow=once max=5$] {BIG}")
    for outcome in (first, client.say("Hm.")):
        error = json.loads(outcome.response_body)["error"]
        limit = error["explanation"]["limit"]
        assert (limit["unreadable"], limit["setting"]) == ("max=5$", None)
        assert "cannot read the limit 'max=5$' of your directive." in error["message"]
    client.say("no")
    other = json.loads(client.ask(f"{BIG} another").response_body)["error"]["explanation"]["limit"]
    assert other["kind"] == "context_window_percent" and "unreadable" not in other


@pytest.mark.parametrize("words", [BIG, "Hello."], ids=["large", "small"])
@pytest.mark.parametrize("approval", APPROVALS[:4])
def test_an_approval_in_a_new_request(cfg, approval, words):  # noqa: F811
    client = Client(cfg)
    outcome = client.send([("user", [f"{approval.format('max=5$')} {words}"])])
    assert client.say(refused(outcome, "max=5$")).kind == "replay"


@every_api
@pytest.mark.parametrize("words", ["go", ""])
@pytest.mark.parametrize("between", ["", "[TPK: reason=test] ", "\n"])
def test_a_limit_in_a_second_directive(cfg, api, words, between):  # noqa: F811
    """It counts as in one directive, and no other word of the user is shown."""
    client = Client(cfg, api)
    text = f"[TPK: allow=once] {between}[TPK: {{0}}] {words}"
    client.ask()
    refused(client.say(text.format('reason="maximum latency" max=1k')), "max=1k")
    above = json.loads(client.say(text.format("max=1_tokens")).response_body)["error"]
    assert above["reason"] == "projected_exceeds_tip_ceiling" and client.status == "pending"
    assert client.say(text.format('reason="maximum latency"')).kind == "replay"
    client.ask(f"{BIG} another")
    assert client.say(text.format("max=$5 reason='max'")).kind == "replay"


@pytest.mark.parametrize(
    "text, found",
    [
        ("[TPK: max=$5] [TPK: max=$1] [TPK: max=9k_tokens]", (1.0, 9_000, "", False)),
        ("[TPK: max=$1] [TPK: max=$5]", (1.0, None, "", False)),
        ("[TPK: allow=once max=$5] [TPK: max=1k]", (5.0, None, "max=1k", False)),
        # Such a limit approves nothing that the first directive does not approve.
        ("[TPK: bypass] [TPK: max=$5]", (5.0, None, "", True)),
        ("[TPK: reason=x] [TPK: max=$5]", (5.0, None, "", True)),
        ("[TPK: reason=x] [TPK: allow=once]", (None, None, "", False)),
        ("[TPK: allow=once] Then [TPK: max=$5]", (None, None, "", False)),
    ],
)
def test_the_lowest_limit_of_all_directives_in_front(text, found):
    tip, rest = parse_directive(text + " Hello.")
    assert (tip.max_cost_usd, tip.max_tokens, tip.unread_max, tip.limit_only) == found
    assert rest == text.partition("] ")[2] + " Hello." and not tip.bare


@every_api
@pytest.mark.parametrize("form", ["only the newest text", "one message", "own messages, each"])
def test_a_limit_alone_and_then_an_approval(cfg, api, form):  # noqa: F811
    """Only an approval with a limit of its own releases the hold."""
    for release in ("[TPK: allow=once max=$5]", "[TPK: max=900k_tokens] yes", None):
        client = Client(cfg, api, form)
        client.ask()
        client.say("[TPK: max=5$]")
        for approval in ("yes", "[TPK: allow=once]", "[TPK: allow=session] go", "[TPK: bypass]"):
            offer = refused(client.say(approval), "max=5$")
        assert client.say(release or offer).kind == "replay"


def test_a_late_approval(cfg, monkeypatch):  # noqa: F811
    real, late = orchestrator.time.time, [0.0]
    monkeypatch.setattr(orchestrator.time, "time", lambda: real() + late[0])
    client = Client(cfg, form="one message")
    client.ask()
    late[0] = 700
    refused(client.say("[TPK: max=5$] yes"), "max=5$")


@pytest.mark.parametrize(
    "limit, read",
    [
        ("max=$5", (5.0, None)),
        ("max='$5'", (5.0, None)),
        ("MAX=$5.50", (5.5, None)),
        ("max=5", (None, 5)),
        ("max=1e6", (None, 1_000_000)),
        ("max=100000tokens", (None, 100_000)),
        ("max=100K_Tokens", (None, 100_000)),
        ("max=0.5m_tokens", (None, 500_000)),
        ("max=$0", (0.0, None)),
        ("reason='max=five' max=$5", (5.0, None)),
    ],
)
def test_the_limits_that_count_as_before(limit, read):
    found, _ = parse_directive(f"[TPK: allow=once {limit}] go")
    assert (found.max_cost_usd, found.max_tokens) == read
    assert not getattr(found, "unread_max", "")


@pytest.mark.parametrize("limit", UNREAD)
def test_a_new_request_without_an_approval_goes_on_as_before(cfg, limit):  # noqa: F811
    assert Client(cfg).send([("user", [f"[TPK: {limit}] Hello."])]).kind in SENT
    held = Client(cfg).send([("user", [f"[TPK: {limit}] {BIG}"])])  # The limit approves nothing.
    assert json.loads(held.response_body)["error"]["reason"] != "tip_limit_unreadable"


@pytest.mark.parametrize("name", ["max={0}", "max='{0} x'", "max:{0}", "max={1}", "max-{1}=5"])
def test_the_value_is_shown_and_stored_without_secrets(cfg, name):  # noqa: F811
    client = Client(cfg)
    client.ask()
    limit = name.format(SECRET, NAME)
    said = [client.say(f"[TPK: {limit}]"), client.say("Hm."), client.say("yes")]
    said += [client.say(f"[TPK: allow=once {limit}]"), client.say("[TPK: allow=once]")]
    refused(said[-1])
    assert flush_audit_queue()
    places = [outcome.response_body for outcome in said]
    places += [path.read_bytes() for path in Path(cfg.audit_db_path).parent.glob("*.db*")]
    for secret in (SECRET, SECRET[-20:], NAME, NAME[-20:]):
        found = [number for number, place in enumerate(places) if secret.encode() in place]
        assert found == [], "a secret is shown or stored"


def test_a_long_or_strange_value(cfg):  # noqa: F811
    client = Client(cfg)
    client.ask()
    refused(client.say(f"[TPK: allow=once max={'5' * 500}$]"), f"max={'5' * 33}...")
    refused(client.say("[TPK: allow=once max='5\x1b[31m\n$']"), "max='5 [31m $'")
    began = time.perf_counter()
    for text in (
        f"[TPK: allow=once {'max ' * 50_000}]",
        "[TPK: allow=once] [TPK: " + "max " * 9**5,
        "[TPK: allow=once] " + "[TPK: max=1k] " * 9_000,
    ):
        parse_directive(text)
    assert time.perf_counter() - began < 5  # The time grows with the length, not with its square.


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "reply", ["[TPK: allow=once max=5$]", "[TPK: max=5$] yes", "[TPK: allow=once] [TPK: max=1k] go"]
)
def test_the_proxy_sends_nothing(rig, monkeypatch, reservations, reply):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    r = rig(None)
    question = _request()
    _error(r.post(question))
    question["messages"].append({"role": "user", "content": reply})
    assert _error(r.post(question))["reason"] == "tip_limit_unreadable"
    assert (r.sent, r.holds) == ([], ["pending"])
    question["messages"].append({"role": "user", "content": "[TPK: allow=once max=$5]"})
    assert r.post(question).status_code == 200 and len(r.sent) == 1
