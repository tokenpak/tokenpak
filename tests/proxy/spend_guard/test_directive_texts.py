# SPDX-License-Identifier: Apache-2.0
"""Texts of TokenPak suggest ``[TPK: ...]``. The earlier ``[TIP: ...]`` still works as input."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import types
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.core.error_handling import SpendGuardBlocked, SpendGuardHardBlocked
from tokenpak.proxy.tokenpak_guard import block_response, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.contracts import PreflightDecision, RiskEstimate
from tokenpak.proxy.tokenpak_guard.directive import parse_directive
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig
from tokenpak.sdk.client import SessionRerouteError, parse_control_plane_error

ROOT = Path(__file__).resolve().parents[3]
EARLIER = "[TIP:"
MODEL = "claude-opus-5-5"
BIG = {"role": "user", "content": "x" * 80_000}
ANSWER = {"role": "assistant", "content": "ok"}
RISK = RiskEstimate(MODEL, 1, 1, 2, 3, 0.1, 0.0)
DECISION = PreflightDecision("block", "r", True, "t", RISK)


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1  # 10,000 tokens
    usage_anchor.reset_for_testing()
    yield config
    usage_anchor.reset_for_testing()


def ask(cfg, *messages):
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": messages}).encode()
    return orchestrator.evaluate(body, MODEL, "s", {}, config=cfg), body


def user(*texts):
    return {"role": "user", "content": [{"type": "text", "text": text} for text in texts]}


def message_of(outcome):
    return json.loads(outcome.response_body)["error"]["message"]


def in_form(message, form):
    """*message* as this version writes it, or as an earlier one did."""
    changed, count = re.subn(r"\[(?:TPK|TIP):", form, message)
    assert count == 1
    return changed


def test_guard_answers_suggest_a_form_that_works():
    pending = types.SimpleNamespace(
        pending_id="p", expires_at=1.0, projected_cost_usd=0.1, projected_tokens=2
    )
    answers = [
        block_response.block(DECISION, None),
        block_response.block_subagent(DECISION, True),
        block_response.block_store_unavailable(DECISION),
        block_response.block_session_identity_unavailable(DECISION),
        block_response.pending_waiting(pending),
    ]
    for raw in answers:
        text = json.loads(raw)["error"]["message"]
        [written] = re.findall(r"\[\w+: [^\]]*\]", text)
        assert written.startswith("[TPK: "), text
        directive, rest = parse_directive(written + " go on")
        assert directive is not None and not directive.unknown_keys and rest == "go on"
        assert directive.allow_scope or directive.cancel


def test_a_hold_has_each_reply_on_its_own_short_line(cfg):
    held, body = ask(cfg, BIG, ANSWER, user("what is next?"))
    first, *facts, yes, no, once, last = message_of(held).splitlines()
    lines = [yes, no, once]
    assert first == "TokenPakGuard blocked this request before provider send."
    replies = [re.findall(r"'([^']+)'", line) for line in lines]
    assert replies == [["yes"], ["no"], ["[TPK: allow=once]"]]
    # The numbers, the limit, the send and what was measured come first.
    assert len(facts) == 4 and "'" not in "".join(facts) and "Nothing was sent." in facts
    assert all(len(line) <= 100 for line in (first, *facts, *lines, last))
    # The text says so, and the proxy does so.
    assert last == "While the hold is open, words after the directive are not sent."
    said = user("[TPK: allow=once] go on with WORDS-MARKER")
    outcome, _ = ask(cfg, BIG, ANSWER, user("what is next?"), ANSWER, said)
    assert (outcome.kind, outcome.body) == ("replay", body) and b"WORDS-MARKER" not in body


@pytest.mark.parametrize("described", [False, True])
@pytest.mark.parametrize("answer", ["hold", "dollar limit", "unclear reply"])
def test_nothing_follows_on_the_line_of_a_reply(answer, described):
    reason = (
        "tip_dollar_limit_unavailable" if answer == "dollar limit" else "projected_cost_exceeded"
    )
    decision = PreflightDecision("block", reason, requires_approval=True, risk=RISK)
    if answer == "unclear reply":
        raw = block_response.reprompt(types.SimpleNamespace(pending_id="p"))
    else:
        raw = block_response.block(decision, None, prior_count=1_000 if described else None)
    text = json.loads(raw)["error"]["message"]
    replies = [line for line in text.splitlines() if "Reply '" in line]
    assert len(replies) == (2 if answer == "unclear reply" else 3)
    for line in replies:
        assert re.fullmatch(r"Reply '[^']+' to (send|cancel) [a-z ]+\.", line), line
    assert ("\nThe provider counted 1,000 input tokens" in text) is (
        described and answer != "unclear reply"
    )
    assert ("\nThe directive has a limit in dollars" in text) is (answer == "dollar limit")


def test_guard_errors_have_the_product_name():
    for error in (SpendGuardBlocked(), SpendGuardHardBlocked()):
        assert "TokenPakGuard" in str(error) and "TIP" not in str(error)


def test_sdk_error_keeps_the_directive_of_the_proxy():
    def read(**fields):
        error = {"type": "tokenpak_reroute_recommended", "message": "m", **fields}
        return parse_control_plane_error(402, {"error": error}).bypass_directive

    assert read() == SessionRerouteError("m").bypass_directive == "[TPK: reroute=skip]"
    for sent in ("[TIP: reroute=skip]", "[TPK: reroute=skip]"):
        assert read(bypass_directive=sent) == sent


@pytest.mark.parametrize("form", ["[TPK:", "[TIP:"])
@pytest.mark.parametrize(
    "reply, kind",
    [("yes", "replay"), ("{form} allow=once] go", "replay"), ("no", "cancel")],
)
@pytest.mark.parametrize("merged", [False, True])
def test_a_refusal_in_the_conversation_does_not_hide_the_reply(cfg, form, reply, kind, merged):
    """The client keeps the refusal as an answer, or puts the reply behind the question."""
    held, body = ask(cfg, BIG, ANSWER, user("what is next?"))
    assert held.kind == "block"
    refusal = {"role": "assistant", "content": in_form(message_of(held), form)}
    reply = reply.format(form=form)
    if merged:
        messages = [user("what is next?\n", reply)]
    else:
        messages = [user("what is next?"), refusal, user(reply)]
    outcome, _ = ask(cfg, BIG, ANSWER, *messages)
    assert outcome.kind == kind
    assert kind != "replay" or outcome.body == body


@pytest.mark.parametrize("form", ["[TPK:", "[TIP:"])
def test_a_quoted_refusal_approves_nothing(cfg, form):
    held, _ = ask(cfg, BIG, ANSWER, user("what is next?"))
    quoted = in_form(message_of(held), form)
    outcome, _ = ask(cfg, BIG, ANSWER, user("what is next?\n", quoted))
    assert outcome.kind in ("block", "reprompt")


@pytest.mark.parametrize("form", ["[TPK:", "[TIP:"])
def test_a_hold_stored_with_either_text_repeats_and_replays(cfg, form):
    """After an upgrade or a rollback, the database has the answer of the other version."""
    held, body = ask(cfg, BIG, ANSWER, user("what is next?"))
    answer = json.loads(held.response_body)
    answer["error"]["message"] = in_form(message_of(held), form)
    stored = json.dumps(answer).encode()
    with closing(sqlite3.connect(cfg.audit_db_path)) as connection, connection:
        changed = connection.execute("UPDATE pending_requests SET block_response = ?", (stored,))
        assert changed.rowcount == 1
    # Neither the same request nor a later one loses the hold.
    for messages in ([user("what is next?")], [user("what is next?"), ANSWER, user("and then?")]):
        again, _ = ask(cfg, BIG, ANSWER, *messages)
        assert again.kind in ("block", "reprompt") and again.pending_id == held.pending_id
    outcome, _ = ask(cfg, BIG, ANSWER, user("what is next?\n", "yes"))
    assert (outcome.kind, outcome.body) == ("replay", body)


def _shown_strings(source):
    """Each string of a module without its docstrings. Python joins the adjacent parts."""
    tree = ast.parse(source)
    hidden = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in hidden:
            value = node.value
            if isinstance(value, bytes):
                value = value.decode("latin-1")
            if isinstance(value, str):
                yield node.lineno, value


# ``tip_directive`` writes input for the proxy, no text for a person. An SDK can be newer
# than its proxy, and a proxy before 1.38 reads only this form.
NOT_SHOWN = {
    "tokenpak/sdk/client.py": 1,
    "sdk/src/ControlClient.ts": 1,
    "sdk/dist/ControlClient.js": 1,
    "tokenpak/proxy/upstream_retry.py": 1,  # This looks for the form in a request.
}


def test_no_shown_text_suggests_the_earlier_form():
    found = {}

    def add(path, place):
        found.setdefault(path.relative_to(ROOT).as_posix(), []).append(place)

    package = [p for p in (ROOT / "tokenpak").rglob("*") if "tests" not in p.parts and p.is_file()]
    for path in package:
        if path.suffix == ".py":
            source = path.read_text(encoding="utf-8")
            if "[TIP" in source.upper():  # The rest of the text can be in a second string.
                for line, value in _shown_strings(source):
                    if EARLIER in value.upper():
                        add(path, line)
    texts = [p for p in package if p.suffix in {".html", ".js", ".json", ".md", ".txt", ".yaml"}]
    texts += [p for p in (ROOT / "docs").rglob("*.md") if "release-log" not in p.parts]
    texts += [ROOT / "README.md", ROOT / "sdk" / "README.md"]
    texts += [*(ROOT / "sdk" / "src").glob("*.ts"), *(ROOT / "sdk" / "dist").glob("*.js")]
    assert len(package) > 100 and len(texts) > 20
    for path in texts:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            # A comment of the SDK explains the form that it sends. API_REFERENCE has it too.
            comment = path.suffix in {".ts", ".js"} and line.lstrip().startswith(("*", "//"))
            if EARLIER in line.upper() and not comment:
                add(path, number)
    assert {path: len(places) for path, places in found.items()} == NOT_SHOWN, found


@pytest.mark.parametrize(
    "source, shown",
    [
        ('x = "write [TIP: allow=once]"', True),
        ('x = f"write {a} [TIP" ": allow=once]"', True),
        ('def f():\n    """Reads [TIP: allow=once]."""', False),
        ('x = "write [TPK: allow=once]"  # not [TIP: allow=once]', False),
    ],
)
def test_the_check_reads_what_python_shows(source, shown):
    assert any(EARLIER in value for _, value in _shown_strings(source)) is shown
