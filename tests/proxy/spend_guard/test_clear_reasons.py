# SPDX-License-Identifier: Apache-2.0
"""Each answer of the guard says why, with its numbers, and whether something was sent."""

from __future__ import annotations

import json
import math
import socket
import sqlite3
import threading
import time
import types
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tests.proxy.spend_guard.test_thread_holds import (
    LEAD,
    A,
    _isolated,  # noqa: F401
    client,  # noqa: F401
    reservations,  # noqa: F401
)
from tokenpak.proxy import held_route
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard import (
    _context_window,
    _explain,
    block_response,
    orchestrator,
    policy,
    usage_anchor,
)
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue
from tokenpak.proxy.tokenpak_guard.contracts import (
    GuardOutcome,
    PendingRequest,
    PreflightDecision,
    RiskEstimate,
    TIPDirective,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig, decide, load_config
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
from tokenpak.proxy.tokenpak_guard.reservation import ReservationBreach

WINDOW = 922_000
SECRET = "sk-" + "test"
PRIVATE = "PRIVATE-WORDS"
PERCENT = ("default_context_window_percent", "hard_stop_context_window_percent")


def risk(tokens=499_274, output=4_096, cost=1.5, **more):
    return RiskEstimate("m", 0, tokens, tokens, output, cost, 0.0, {"input": 1.0}, **more)


def settings(**values):
    return load_config({"tokenpak_guard": values})


def answer(decision, **more):
    """The answer that the guard gives to this verdict."""
    build = block_response.hard_block if decision.decision == "hard_block" else block_response.block
    return json.loads(build(decision, **more))["error"]


# ---------------------------------------------------------------------------
# The limits
# ---------------------------------------------------------------------------


def test_the_example_of_the_decision():
    verdict = decide(risk(), settings(block_tokens=500_000))
    error = answer(verdict, prior_count=480_000)
    assert error["message"].split("\n")[:5] == [
        "TokenPakGuard blocked this request before provider send.",
        "499,274 estimated input + 4,096 estimated output = 503,370 projected total tokens.",
        "Your 500,000-token limit (block_tokens) requires approval.",
        "Nothing was sent.",
        "Last measured input: 480,000 tokens. Uncertain part of the input: none.",
    ]
    assert error["explanation"] == {
        "state": "approval_required",
        "sent": "no",
        "last_measured_input_tokens": 480_000,
        "estimated_input_tokens": 499_274,
        "uncertain_input_tokens": 0,
        "output_allowance_tokens": 4_096,
        "projected_total_tokens": 503_370,
        "limit": {
            "kind": "tokens",
            "counts": "input_and_output_tokens",
            "source": "user_setting",
            "value": 500_000,
            "compared": 503_370,
            "setting": "block_tokens",
            "scope": "request",
            "leaves_out": None,
            "already_used": None,
            "percent": None,
            "window_tokens": None,
            "window_seconds": None,
            "reserved_input_tokens": None,
            "reserved_output_tokens": None,
        },
    }


@pytest.mark.parametrize(
    "values, window, more, state, said",
    [
        ({}, None, {}, "approval_required", "The built-in 500,000-token limit (block_tokens)"),
        (
            {"block_tokens": 9_000_000},
            None,
            {"tokens": 9_000_000},
            "hard_stop",
            "Your 9,000,000-token limit (block_tokens) stops this request.",
        ),
        (
            {"hard_block_tokens": 400_000},
            None,
            {},
            "hard_stop",
            "Your 400,000-token limit (hard_block_tokens) stops this request.",
        ),
        (
            {},
            WINDOW,
            {"tokens": 829_800},
            "approval_required",
            "The built-in limit of 90% of the context window (829,800 input tokens) requires",
        ),
        (
            {"default_context_window_percent": 50},
            WINDOW,
            {},
            "approval_required",
            "Your limit of 50% of the context window (461,000 input tokens) requires approval.",
        ),
        (
            {},
            WINDOW,
            {"tokens": WINDOW},
            "hard_stop",
            "The built-in limit of 100% of the context window (922,000 input tokens) stops",
        ),
        (
            {"block_cost_usd": 1.25},
            WINDOW,
            {},
            "approval_required",
            "Your $1.25 limit for one request (block_cost_usd) requires approval.\n"
            "The estimated cost is $1.50.",
        ),
        (
            {"hard_block_cost_usd": 0.000001},
            WINDOW,
            {},
            "hard_stop",
            "Your $0.000001 limit for one request (hard_block_cost_usd) stops this request.\n"
            "The estimated cost is $1.50.",
        ),
        (
            {"session_block_cost_usd": 5},
            WINDOW,
            {},
            "hard_stop",
            "Your $5.00 limit for one session (session_block_cost_usd) stops this request.\n"
            "$4.20 already counted + $1.50 for this request = $5.70.",
        ),
    ],
)
def test_the_text_names_the_limit_that_was_compared(values, window, more, state, said):
    cfg = settings(**values)
    verdict = decide(
        risk(**more), cfg, session_running_cost_usd=4.2, model_max_context_tokens=window
    )
    error = answer(verdict)
    assert said in error["message"] and error["message"].count("Nothing was sent.") == 1
    assert (error["explanation"]["state"], error["explanation"]["sent"]) == (state, "no")
    limit = error["explanation"]["limit"]
    assert limit["source"] == ("user_setting" if values else "built_in")
    assert limit["setting"] in (*values, "block_tokens", *PERCENT)
    assert limit["compared"] >= limit["value"]


@pytest.mark.parametrize(
    "tip, basis, said, compared",
    [
        (TIPDirective(max_tokens=400_000), "priced_usage", "The 400,000-token limit", 503_370),
        (TIPDirective(max_cost_usd=0.5), "priced_usage", "The $0.50 limit", 1.5),
        (TIPDirective(max_cost_usd=0.5), "provider_tokens", "The $0.50 limit", None),
    ],
)
def test_the_limit_of_a_directive(tip, basis, said, compared):
    cfg = settings()
    cfg.accounting_basis = basis
    error = answer(decide(risk(), cfg, tip, model_max_context_tokens=WINDOW))
    end = "stops this request." if compared else "cannot be checked here."
    end += " The request will not be sent with this limit."
    assert f"\n{said} of your directive {end}\n" in error["message"]
    assert error["explanation"]["state"] == "hard_stop" and "'yes'" not in error["message"]
    limit = error["explanation"]["limit"]
    assert (limit["kind"], limit["source"], limit["compared"]) == ("directive",) * 2 + (compared,)


def test_an_uncertain_part_asks_at_the_hard_stop_and_a_hard_stop_leaves_it_out():
    cfg = settings()
    cfg.default_context_window_percent, cfg.hard_stop_context_window_percent = 95, 60
    more = {"unreadable_input_tokens": 1_000, "encrypted_reasoning_tokens": 500}
    error = answer(decide(risk(554_000, **more), cfg, model_max_context_tokens=WINDOW))
    assert "Your limit of 60% of the context window (553,200 input tokens) req" in error["message"]
    assert "Uncertain part of the input: 1,500 tokens." in error["message"]
    assert error["explanation"]["uncertain_input_tokens"] == 1_500
    error = answer(decide(risk(560_000, **more), cfg, model_max_context_tokens=WINDOW))
    assert error["type"] == block_response.ERR_HARD_BLOCKED
    limit = error["explanation"]["limit"]
    assert (limit["compared"], limit["leaves_out"]) == (558_500, "uncertain_input")
    assert (
        "\nWithout the uncertain part, this limit counts 558,500 input tokens.\n"
        in error["message"]
    )
    error = answer(decide(risk(1_004_000, **more), settings()))
    total = "Without the uncertain part, this limit counts 1,006,596 input and output tokens."
    assert f"\n{total}\n" in error["message"]
    cost = risk(unreadable_input_tokens=100_000, _readable_cost_usd=1.4)
    error = answer(decide(cost, settings(hard_block_cost_usd=1)))
    without = "The estimated cost is $1.40 without the allowance for input of uncertain size."
    assert without in error["message"]


def test_a_batch_names_the_request_that_reached_the_limit():
    batch = risk(1_500_000)
    batch._largest = (RiskEstimate("claude-opus-5-5", 0, 0, 950_000, 50, 0.1, 0.0),)
    error = answer(decide(batch, settings()))
    assert error["message"].startswith("TokenPakGuard blocked")
    assert "1,500,000 estimated input + 4,096 estimated output = 1,504,096 " in error["message"]
    assert (
        "The largest request of this batch has 950,000 estimated input tokens." in error["message"]
    )
    limit = error["explanation"]["limit"]
    assert (limit["scope"], limit["compared"]) == ("largest_request_of_batch", 950_000)
    batch._largest = (
        RiskEstimate("claude-opus-5-5", 0, 0, 1_001_000, 50, 0.1, 0.0, unreadable_input_tokens=900),
    )
    said = "has 1,000,100 estimated input tokens without their uncertain part."
    assert said in answer(decide(batch, settings()))["message"]


#: Each limit that a message can name, with its built-in value.
LIMITS = [
    (name, SpendGuardConfig.__dataclass_fields__[name].default)
    for name in (*policy._LIMIT_FIELDS, "warn_tokens", "warn_cost_usd")
]


@pytest.mark.parametrize("name, built_in", LIMITS)
def test_a_limit_that_the_user_wrote_is_never_called_built_in(monkeypatch, name, built_in):
    def source(cfg):
        assert getattr(cfg, name) == built_in
        return _explain.of_setting(cfg, name, 1).source

    assert source(settings()) == "built_in"
    written = settings(**{name: built_in})
    assert source(written) == source(replace(written, enabled=False)) == "user_setting"
    # Code made these settings. Nobody knows who chose the value.
    assert source(SpendGuardConfig()) == "unknown"
    if not name.endswith("_percent"):  # Those refuse to start.
        assert source(settings(**{name: "no number"})) == "built_in"
    variable = f"TOKENPAK_GUARD_{name.upper()}"
    for part, short in (("DEFAULT_", ""), ("CAPS_", ""), ("MAX_", ""), ("TOKENS_TOTAL", "TOKENS")):
        variable = variable.replace(part, short)
    monkeypatch.setenv(variable.replace("READ_TOKENS", "READ"), str(built_in))
    assert source(settings()) == "user_setting"


def test_a_level_without_a_known_source_has_no_owner():
    verdict = decide(risk(cost=2.5), SpendGuardConfig(), model_max_context_tokens=WINDOW)
    said = _explain.text(_explain.of_decision(verdict, "yes"))
    assert "\nThe $2.00 warning level for one request (warn_cost_usd) is reached.\n" in said
    written = decide(risk(cost=2.5), settings(warn_cost_usd=2), model_max_context_tokens=WINDOW)
    assert "\nYour $2.00 warning level" in _explain.text(_explain.of_decision(written, "yes"))


@pytest.mark.parametrize(
    "dimension, added, said",
    [
        ("tokens_total", 503_370, "7 already counted + 503,370 projected total = 503,377 tokens"),
        (
            "tokens_total",
            1_052_672,
            "7 already counted + 1,052,672 for this request = 1,052,679 tokens for this limit.\n"
            "This limit counts more for the request than its projected total.",
        ),
        (
            "cache_read_tokens",
            499_274,
            "7 already counted + 499,274 cached input of this request = 499,281 tokens",
        ),
        ("cost_usd", 1.5, "$7.00 already counted + $1.50 for this request = $8.50."),
    ],
)
def test_two_totals_never_have_one_name(dimension, added, said):
    breach = types.SimpleNamespace(
        cap_dimension=f"per_fleet_{dimension}",
        used=7,
        cap=8,
        projected_add=added,
        window_seconds=60,
    )
    raw = _explain.describe_rolling_cap(b'{"error":{"message":"a"}}', breach, risk())
    message = json.loads(raw)["error"]["message"]
    assert said in message and message.count("projected total tokens.") == 1
    # Each sum has its own result.
    results = [line.rpartition(" = ")[2] for line in message.split("\n") if " = " in line]
    assert len(results) == len(set(results)) == 2


@pytest.mark.parametrize(
    "values, window, cost, said",
    [
        ({}, None, 0.1, "The built-in 100,000-token warning level (warn_tokens) is reached."),
        (
            {},
            600_000,
            0.1,
            "The built-in warning level of 75% of the context window (450,000 tokens) is reached.",
        ),
        ({"warn_tokens": 7}, 600_000, 0.1, "Your 7-token warning level (warn_tokens) is reached."),
        (
            {},
            WINDOW,
            2.5,
            "The built-in $2.00 warning level for one request (warn_cost_usd) is reached.\n"
            "The estimated cost is $2.50.",
        ),
    ],
)
def test_a_warning_has_its_level_and_what_is_known_about_the_send(values, window, cost, said):
    estimate = risk(cost=cost, tokens=460_000)
    verdict = decide(estimate, settings(**values), model_max_context_tokens=window)
    assert verdict.decision == "warn"
    for sent, last in {
        "yes": "The request was sent.",
        "unknown": "It is unknown whether the request was sent.",
    }.items():
        record = _explain.of_decision(verdict, sent)
        assert f"\n{said}\n{last}\n" in _explain.text(record)
        assert (record["state"], record["sent"]) == ("warning", sent)


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, True, -1, 1.5, math.nan, math.inf, "9", [1], {}])
def test_a_number_that_is_missing_or_damaged_is_unknown_and_never_zero(bad):
    damaged = RiskEstimate("m", 0, 0, bad, bad, 0.1, 0.0)
    damaged.unreadable_input_tokens = bad
    record = _explain.explanation(damaged, "approval_required", measured=bad)
    numbers = [value for name, value in record.items() if name.endswith("_tokens")]
    assert numbers == [None] * 5
    said = _explain.text(record)
    assert "0" not in said and "The estimated input and output are unknown." in said
    assert "Last measured input: unknown. Uncertain part of the input: unknown." in said
    assert "The limit that applied is unknown." in said
    only_output = _explain.text(_explain.explanation(risk(bad), "hard_stop"))
    assert (
        "unknown estimated input + 4,096 estimated output = unknown projected total" in only_output
    )


def test_zero_one_and_very_large_numbers():
    zero = _explain.text(_explain.explanation(risk(0, 0), "hard_stop", measured=0))
    assert "0 estimated input + 0 estimated output = 0 projected total tokens." in zero
    assert "Last measured input: 0. Uncertain part of the input: none." in zero
    one = risk(1, 1, unreadable_input_tokens=1)
    assert "input: 1 token. Uncertain part of the input: 1 token." in _explain.text(
        _explain.explanation(one, "hard_stop", measured=1)
    )
    for huge in (10**15, 10**400, 10**5_000):  # Python writes no number of 5,000 digits.
        verdict = decide(risk(huge, cost=1e300), settings(block_cost_usd=1), None)
        said = _explain.text(_explain.explanation(verdict.risk, "hard_stop", limit=verdict._limit))
        assert said.startswith("more than 999,999,999,999,999 estimated input + 4,096 estimated")
        assert len(said) < 600
        # The header is left out, or it is one line that a program can read.
        warned = PreflightDecision("warn", "projected_in_warn_band", False, risk=risk(huge))
        for value in _explain.warning_headers(warned).values():
            assert huge < 10**5_000 and value.isascii() and "\n" not in value
            assert json.loads(value)["estimated_input_tokens"] == huge
    assert _explain._dollars(1e300) == "more than $999,999,999,999,999"
    assert _explain._dollars(1234.5) == "$1,234.50"
    assert _explain._dollars(0.0000675) == "$0.000068"


@pytest.mark.parametrize("limit", [math.inf, math.nan, -1.0, True])
def test_a_limit_without_a_usable_value(limit):
    tip = TIPDirective(max_cost_usd=limit)
    record = _explain.explanation(
        risk(),
        "approval_required",
        limit=_explain.of_directive(tip, 5, 7, tokens_ok=True, priced=True),
    )
    assert record["limit"]["value"] is None
    assert "The unknown limit of your directive stops this request." in _explain.text(record)
    json.dumps(record, allow_nan=False)


# ---------------------------------------------------------------------------
# Only actions that work
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "values, window, raises",
    [
        ({}, 400_000, False),
        (dict.fromkeys(PERCENT, 50), WINDOW, True),
        ({"hard_block_tokens": 400_000}, None, True),
        ({"hard_block_cost_usd": 1}, WINDOW, True),
    ],
)
def test_a_hard_stop_offers_no_approval(values, window, raises):
    verdict = decide(risk(), settings(**values), model_max_context_tokens=window)
    assert verdict.decision == "hard_block"
    error = answer(verdict, prior_count=5)
    for word in ("yes", "Reply", "[TPK", "[TIP", "approve"):
        assert word not in error["message"]
    assert "An approval cannot release it. To go on, make the request smaller" in error["message"]
    # Above its context window, the model itself refuses the request.
    assert ("raise this limit" in error["message"]) is raises
    assert error["requires_approval"] is error["retryable"] is False


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1
    config.block_tokens = 5_000
    usage_anchor.reset_for_testing()
    yield config
    usage_anchor.reset_for_testing()


BIG = PRIVATE + " word" * 24_000


def _claude(turns):
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 1_000,
        "messages": [{"role": role, "content": text} for role, text in turns],
    }


def _chat(turns):
    return {**_claude(turns), "model": "gpt-4o"}


def _codex(turns):
    kinds = {"user": "input_text", "assistant": "output_text"}
    items = [
        {"type": "message", "role": role, "content": [{"type": kinds[role], "text": text}]}
        for role, text in turns
    ]
    return {"model": "gpt-6.3-astra", "max_output_tokens": 1_000, "input": items}


def _gemini(turns):
    roles = {"user": "user", "assistant": "model"}
    return {
        "contents": [{"role": roles[role], "parts": [{"text": text}]} for role, text in turns],
        "generationConfig": {"maxOutputTokens": 1_000},
    }


FORMATS = {"claude": _claude, "chat": _chat, "codex": _codex, "gemini": _gemini}
HELD = [("user", BIG), ("assistant", "ok"), ("user", "what is next?")]


def ask(cfg, kind, turns, headers=None, session="s"):
    value = FORMATS[kind](turns)
    model = value.get("model", "gemini-3.6-flash")
    headers = {"authorization": "Bearer " + SECRET, **(headers or {})}
    return guard.evaluate(json.dumps(value).encode(), model, session, headers, config=cfg)


def said_by(outcome, state, sent="no"):
    """The answer, after the checks that each one passes."""
    raw = outcome.response_body.decode()
    assert PRIVATE not in raw and SECRET not in raw and outcome.body is None
    parts = json.loads(raw)
    error = parts.get("error") or parts["spend_guard"]
    record = error["explanation"]
    assert (record["state"], record["sent"]) == (state, sent)
    assert ("'yes'" in error["message"]) is (state == "approval_required")
    if sent == "no":
        assert "Nothing was sent." in error["message"]
    return error


def after(text):
    return [*HELD, ("assistant", "held"), ("user", text)]


@pytest.mark.parametrize("kind", FORMATS)
def test_the_states_of_a_hold_for_each_client(cfg, kind):
    held = said_by(ask(cfg, kind, HELD), "approval_required")
    facts = held["explanation"]
    total = facts["projected_total_tokens"]
    assert facts["output_allowance_tokens"] == 1_000
    assert total == held["projected_input_tokens"] + held["projected_output_tokens"]
    line = f"{facts['estimated_input_tokens']:,} estimated input + 1,000 estimated output = "
    assert f"\n{line}{total:,} projected total tokens.\n" in held["message"]

    # The same request again, and an answer that is neither yes nor no.
    again = said_by(ask(cfg, kind, HELD), "approval_required")
    assert again["explanation"] == facts and again["message"] == held["message"]
    assert again["projected_input_tokens"] == held["projected_input_tokens"]
    assert audit_rows(cfg)[-1][1] == {"cause": "retry", "explanation": facts}
    unclear = said_by(ask(cfg, kind, after("well, perhaps")), "approval_required")
    assert unclear["explanation"] == facts and line in unclear["message"]

    estimate = ask(cfg, kind, [("user", BIG), ("user", "[TPK: estimate=on] go")], session="other")
    shown = said_by(estimate, "estimate")
    assert " estimated output = " in shown["message"] and shown["explanation"]["limit"] is None
    assert shown["message"].count("Nothing was sent.") == 1

    assert ask(cfg, kind, after("yes")).kind == "replay"
    rows = audit_rows(cfg)
    assert {"block", "replay"} <= {event for event, _ in rows}
    assert PRIVATE not in str(rows) and SECRET not in str(rows)
    assert [extra["explanation"] for event, extra in rows if event == "block"] == [facts]


@pytest.mark.parametrize("kind", FORMATS)
def test_a_later_repeat_has_a_row_like_its_answer(cfg, kind):
    """After the 30 seconds in which the same body is a repeat, and with another body."""
    held = said_by(ask(cfg, kind, HELD), "approval_required")
    with closing(sqlite3.connect(cfg.audit_db_path)) as db, db:
        db.execute("UPDATE pending_requests SET created_at = created_at - 31")
    for _ in range(2):  # Two rows with one content are one row.
        again = said_by(ask(cfg, kind, HELD), "approval_required")
        assert again["explanation"] == held["explanation"]
        text = shown_row(cfg, again)
        assert "Your limit of 1% of the context window" in text and "Nothing was sent." in text
    assert audit_rows(cfg)[1:] == [
        ("pending_waiting", {"cause": "retry", "explanation": held["explanation"]})
    ]
    unclear = said_by(ask(cfg, kind, after("well, perhaps")), "approval_required")
    shown_row(cfg, unclear)
    assert audit_rows(cfg)[-1][0] == "reprompt"


def test_an_expired_hold_has_a_row_like_its_answer(cfg):
    """The hold expires between the reply and the admission."""
    held = said_by(ask(cfg, "claude", HELD), "approval_required")
    body, headers = (
        json.dumps(_claude(after("yes"))).encode(),
        {"authorization": "Bearer " + SECRET},
    )
    model = "claude-opus-5-5"
    found = orchestrator.prepare_inbound(body, model, "s", headers, config=cfg)
    assert found.context.scope_replay is not None
    with closing(sqlite3.connect(cfg.audit_db_path)) as db, db:
        db.execute("UPDATE pending_requests SET expires_at = 1")
    outcome = orchestrator.admit_final(
        found.context, found.context.scope_replay.raw_request_blob, model
    )
    error = said_by(outcome, "blocked")
    assert error["reason"] == "pending_hold_expired"
    assert error["explanation"]["limit"] == held["explanation"]["limit"]
    assert audit_rows(cfg)[-1] == ("pending_expired", {"explanation": error["explanation"]})


def test_the_row_of_a_warning_has_a_directive_only_as_before(cfg):
    """The reason of a directive is in its own column. The record repeats no words."""
    cfg.default_context_window_percent, cfg.warn_tokens = 90, 1
    words = '[TPK: max_tokens=900000 reason="my-own-words"] go'
    assert ask(cfg, "claude", [("user", words)]).kind == "forward_modified"
    assert flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        db.row_factory = sqlite3.Row
        [row] = db.execute("SELECT * FROM spend_guard_audit WHERE event_type = 'warn'")
    assert row["session_id"] == "s"
    assert [name for name in row.keys() if "my-own-words" in str(row[name])] == [
        "tip_directive_json"
    ]


def audit_rows(cfg):
    assert flush_audit_queue()
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        rows = db.execute("SELECT event_type, extra_json FROM spend_guard_audit ORDER BY id")
        return [(event, json.loads(extra or "{}")) for event, extra in rows]


@pytest.mark.parametrize("kind", FORMATS)
def test_a_cancelled_request_that_comes_again_is_offered_only_what_works(cfg, kind):
    assert ask(cfg, kind, HELD).kind == "block"
    assert ask(cfg, kind, after("no")).kind == "cancel"
    error = said_by(ask(cfg, kind, HELD), "blocked")
    assert (error["requires_approval"], error["approval_prompt"]) == (False, None)
    assert error["retryable"] is True and "in 30 seconds" in error["message"]
    assert error["projected_output_tokens"] == 1_000
    again = [*HELD[:2], ("user", "[TPK: allow=once] what is next?")]
    assert ask(cfg, kind, again).kind in ("forward", "forward_modified")


@pytest.mark.parametrize("grown", [True, False])
def test_a_late_approval_says_why_it_does_not_count(cfg, monkeypatch, grown):
    assert ask(cfg, "claude", HELD).kind == "block"
    with closing(sqlite3.connect(cfg.audit_db_path)) as db, db:
        db.execute("UPDATE pending_requests SET expires_at = 1")
    turns = after("yes")
    if grown:
        turns[0] = ("user", BIG * 6)
    else:
        monkeypatch.setattr(
            "tokenpak.proxy.tokenpak_guard._context_window.get_model_max_context", lambda _: None
        )
    outcome = ask(cfg, "claude", turns)
    error = json.loads(outcome.response_body)["error"]
    assert error["reason"] == "earlier_hold_expired" and "Nothing was sent." in error["message"]
    assert ("grew by more than 10%" in error["message"]) is grown
    limit = error["explanation"]["limit"]
    assert limit["kind"] == "late_approval"
    if grown:
        assert limit["compared"] > limit["value"] > 100_000
        assert f"counts for up to {limit['value']:,} input tokens." in error["message"]
    else:
        assert limit["value"] is None
        assert "does not know the context window of this model" in error["message"]


def shown_row(cfg, error):
    """The last row as the summary shows it, with the same record as the answer."""
    event, extra = audit_rows(cfg)[-1]
    assert extra["explanation"] == error["explanation"], event
    with closing(sqlite3.connect(cfg.audit_db_path)) as db:
        [shown] = _explain.shown_events(db, [{"extra_json": json.dumps(extra)}])
    assert shown["explanation"] == error["explanation"]
    assert _explain.text(error["explanation"]) in error["message"]
    return shown["text"]


NO_REPLY = "\nA reply cannot approve this request."


def test_requests_that_nobody_can_approve(cfg, monkeypatch):
    subagent = {"x-claude-code-agent-id": "a1"}
    error = said_by(ask(cfg, "claude", HELD, subagent), "blocked")
    assert "Your limit of 1% of the context window (10,000 input tokens) stopped" in str(error)
    assert shown_row(cfg, error).endswith(NO_REPLY)
    error = said_by(ask(cfg, "claude", HELD, session=""), "blocked")
    assert "[TPK: allow=once]" in error["message"]
    assert shown_row(cfg, error).endswith(NO_REPLY)
    again = [*HELD[:2], ("user", "[TPK: allow=once] what is next?")]
    assert ask(cfg, "claude", again, session="").kind == "forward_modified"

    def broken(self, **_fields):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(guard.orchestrator.PendingStore, "store", broken)
    error = said_by(ask(cfg, "claude", HELD), "blocked")
    assert "Repair the guard state store" in error["message"]
    assert "to bypass once" not in error["message"]
    assert shown_row(cfg, error).endswith(NO_REPLY)


def test_a_request_that_is_too_large_to_keep_does_not_blame_the_store(cfg, monkeypatch):
    monkeypatch.setattr("tokenpak.proxy.tokenpak_guard.pending._MAX_RAW_REQUEST_BYTES", 10_000)
    error = json.loads(ask(cfg, "claude", HELD).response_body)["error"]
    assert (error["explanation"]["state"], error["pending_id"]) == ("blocked", None)
    assert "it is too large to keep for a later approval" in error["message"]
    assert "epair" not in error["message"] and "store" not in error["message"]
    assert shown_row(cfg, error).endswith(NO_REPLY)
    # What the message offers works.
    again = [*HELD[:2], ("user", "[TPK: allow=once] what is next?")]
    assert ask(cfg, "claude", again).kind == "forward_modified"


def test_a_limit_of_the_session_and_rolling_caps(cfg, monkeypatch):
    cfg.rolling_caps_enabled = True
    cfg.rolling_caps_per_agent_max_tokens_total = 20_000
    monkeypatch.setattr(
        guard.rolling_caps, "compute_rolling_usage", lambda *_a, **_k: usage(agent_tokens_total=7)
    )
    outcome = ask(cfg, "claude", HELD, {"X-TokenPak-Agent": "worker"})
    error = said_by(outcome, "hard_stop")
    needed = error["explanation"]["projected_total_tokens"]
    assert (
        "Your 20,000-token limit for one agent in 3,600 seconds"
        " (rolling_caps.per_agent.max_tokens_total) stops this request.\n"
        f"7 already counted + {needed:,} projected total = {needed + 7:,} tokens for this limit."
    ) in error["message"]
    released = "\nNo approval releases this request."
    assert shown_row(cfg, error).endswith(released)
    limit = error["explanation"]["limit"]
    assert (limit["scope"], limit["source"], limit["already_used"]) == ("agent", "user_setting", 7)
    monkeypatch.setattr(guard.rolling_caps, "compute_rolling_usage", lambda *_a, **_k: None)
    error = said_by(ask(cfg, "claude", HELD, {"X-TokenPak-Agent": "worker"}), "blocked")
    assert error["cap_dimension"] == "rolling_cap_unmeasurable"
    assert shown_row(cfg, error).endswith(NO_REPLY)

    cfg.rolling_caps_enabled = False
    cfg.session_block_cost_usd = 0.05
    monkeypatch.setattr(orchestrator, "_session_spend", lambda *_a: 0.04)
    error = said_by(ask(cfg, "claude", HELD), "hard_stop")
    assert "$0.04 already counted + $" in error["message"]
    assert shown_row(cfg, error).endswith(released)

    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(orchestrator, "_session_spend", broken)
    error = json.loads(ask(cfg, "claude", HELD).response_body)["error"]
    assert audit_rows(cfg)[-1] == (
        "limit_unmeasurable",
        {"explanation": _explain.without_numbers()},
    )
    assert error["explanation"] == _explain.without_numbers()


def usage(**values):
    names = ("cost_usd", "tokens_total", "cache_read_tokens")
    empty = {f"{who}_{name}": 0 for who in ("agent", "fleet") for name in names}
    return {**empty, **values}


def test_answers_without_an_estimate(cfg):
    busy = sqlite3.OperationalError("database is locked")
    unsent = "Nothing was sent"
    for outcome, said in (
        (guard._state_busy_outcome(busy, 2), unsent),
        (guard._fail_closed_outcome(RuntimeError(PRIVATE)), unsent),
        (
            guard._unmeasured_outcome("the session cap", RuntimeError(PRIVATE)),
            "The request was not sent",
        ),
        (orchestrator._uncertain_response(None), unsent),
        (
            orchestrator._cancel_incomplete_outcome("corrupt_expires_at"),
            "This message was not sent.",
        ),
        (
            orchestrator._already_settled_outcome("hold_already_transferred", "tpg_1"),
            "TokenPakGuard did not send it.",
        ),
    ):
        raw = outcome.response_body.decode()
        error = json.loads(raw)["error"]
        assert PRIVATE not in raw
        assert said in error["message"]
        record = dict(error["explanation"])
        assert (record.pop("state"), record.pop("sent")) == ("blocked", "no")
        assert set(record.values()) == {None}
    # Every refusal by the guard has the record, also one about a replaced evaluator.
    raw = guard._evaluator_refusal("t", "m", explanation=_explain.without_numbers()).response_body
    assert json.loads(raw)["error"]["explanation"]["sent"] == "no"
    # An approval sent it or not. Nothing here knows.
    outcome = orchestrator._already_settled_outcome("hold_already_consumed", "tpg_1")
    error = json.loads(outcome.response_body)["error"]
    assert error["explanation"]["sent"] == "unknown"
    assert "It is unknown whether the held request was sent." in error["message"]


def test_a_held_request_that_an_approval_cannot_send_keeps_its_numbers(cfg):
    held = ask(cfg, "claude", HELD)
    facts = json.loads(held.response_body)["error"]["explanation"]
    pending = orchestrator.PendingStore(cfg.audit_db_path).get_by_id(held.pending_id)
    there = json.dumps(["claude", "https://a.invalid/v1/messages", {}])
    here = json.dumps(["claude", "https://b.invalid/v1/messages", {}])
    for outcome in (
        orchestrator._expired_hold_response(pending),
        held_route.refuse_other_route(replace(pending, held_route=there), here, ""),
    ):
        error = json.loads(outcome.response_body)["error"]
        assert error["explanation"] == {**facts, "state": "blocked"}
        assert "sent nothing" in error["message"] or "Nothing was sent" in error["message"]


@pytest.mark.parametrize("stored", [None, b"", b"no json", b'{"error": {"message": "earlier"}}'])
def test_a_hold_of_an_earlier_version_has_only_what_it_stored(stored):
    held = PendingRequest(
        "tpg_1", "s", 0, time.time() + 60, "h", "p", "m", 503_370, 1.5, b"", {}, "", "pending"
    )
    held.block_response = stored
    held.projected_input_tokens = 499_274
    for raw in (orchestrator._repeat_block(held), block_response.reprompt(held)):
        error = json.loads(raw)["error"]
        assert "499,274 estimated input + 4,096 estimated output = 503,370" in error["message"]
        assert "The limit that applied is unknown." in error["message"]
        assert error["explanation"]["uncertain_input_tokens"] is None
    # Without the input, or with one that cannot be, only the sum is known.
    for value in (None, 503_371, -1, 1.5, "9"):
        held.projected_input_tokens = value
        for raw in (orchestrator._repeat_block(held), block_response.reprompt(held)):
            error = json.loads(raw)["error"]
            assert "\n503,370 projected total tokens.\n" in error["message"]
            assert error["explanation"]["output_allowance_tokens"] is None


@pytest.mark.parametrize("encrypted", [None, 40])
def test_an_open_hold_of_an_earlier_version_keeps_its_breakdown(cfg, encrypted):
    held = ask(cfg, "claude", HELD)
    store = orchestrator.PendingStore(cfg.audit_db_path)
    parts = {
        "estimated_input_without_allowance": 10,
        "allowance_tokens": 2,
        "prior_provider_input_tokens": 9,
    }
    if encrypted is not None:
        parts["encrypted_reasoning_tokens"] = encrypted
    old = json.loads(held.response_body)["error"]
    del old["explanation"]
    old |= {"message": "Blocked.\nReply 'yes'.", "input_breakdown": parts}
    with closing(sqlite3.connect(cfg.audit_db_path)) as db, db:
        raw = json.dumps({"error": old}).encode()
        db.execute("UPDATE pending_requests SET block_response = ?", (raw,))
    pending = store.get_by_id(held.pending_id)
    for raw in (
        ask(cfg, "claude", HELD).response_body,
        orchestrator._held_response(pending).response_body,
    ):
        error = json.loads(raw)["error"]
        assert error["input_breakdown"] == parts
        first, *lines = error["message"].split("\n")
        assert (first, lines[-1]) == ("Blocked.", "Reply 'yes'.")
        assert "This request requires approval. The limit that applied is unknown." in lines
        assert "Nothing was sent." in lines
        record = error["explanation"]
        assert (record["state"], record["sent"], record["limit"]) == (
            "approval_required",
            "no",
            None,
        )
        assert record["last_measured_input_tokens"] == 9
        assert record["estimated_input_tokens"] == pending.projected_input_tokens
        # Without its own number, nobody knows if there was encrypted reasoning.
        assert record["uncertain_input_tokens"] == (None if encrypted is None else 42)
    # An answer that has the record, or that is damaged, stays byte for byte.
    for raw in (held.response_body, b"no json", b"[]", b'{"error": 1}'):
        pending.block_response = raw
        assert orchestrator._held_response(pending).response_body == raw


DAMAGED = [None, True, -1, 1.5, math.nan, math.inf, "9", "words", [1], {}, 10**400]


@pytest.mark.parametrize("bad", DAMAGED)
def test_a_damaged_record_is_unknown_and_drops_no_other_row(bad):
    verdict = decide(risk(), settings(hard_block_cost_usd=1), model_max_context_tokens=WINDOW)
    good = _explain.of_decision(verdict, "no")
    records = [{**good, name: bad} for name in good]
    records += [{**good, "limit": {**good["limit"], name: bad}} for name in good["limit"]]
    records += [bad, {}, good]
    rows = [
        {"reason": number, "extra_json": json.dumps({"explanation": record})}
        for number, record in enumerate(records)
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        events = _explain.shown_events(db, rows)
    assert [event["reason"] for event in events] == list(range(len(rows)))
    assert events[-1]["explanation"] == good and _explain.text(good) in events[-1]["text"]
    json.dumps(events, allow_nan=False)
    for name, event in zip(good, events, strict=False):
        record = event["explanation"]
        if name == "state":
            assert record is None
        elif name == "sent":
            assert record["sent"] == "unknown" and "It is unknown whether" in event["text"]
        elif name == "limit":
            assert record["limit"] is None and "The limit that applied is unknown" in event["text"]
        elif bad != 10**400:
            assert record[name] is None and "unknown" in event["text"]
    # The numbers of a hold pass the same check.
    held = PendingRequest(
        "tpg_1", "s", 0, time.time() + 60, "h", "p", "m", 503_370, 1.5, b"", {}, "", "pending"
    )
    for record in records:
        held.block_response = json.dumps({"error": {"message": "a", "explanation": record}})
        json.dumps(_explain.facts_of_hold(held), allow_nan=False)
        error = json.loads(orchestrator._held_response(held).response_body)["error"]
        assert error["message"] == "a"


def test_a_failure_of_the_explanation_changes_no_decision(cfg, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError

    def outcomes(session):
        texts = ("yes", "well, perhaps", "no")
        steps = [ask(cfg, "claude", HELD, session=session)]
        steps += [ask(cfg, "claude", after(text), session=session) for text in texts[1:]]
        cfg.hard_stop_context_window_percent = 1
        steps.append(ask(cfg, "claude", HELD, session=session + "hard"))
        cfg.hard_stop_context_window_percent = 100
        cfg.warn_tokens = 1
        steps.append(ask(cfg, "claude", [("user", "hi")], session=session + "small"))
        return [(step.kind, step.http_status, step.body is None) for step in steps]

    good = outcomes("a")
    monkeypatch.setattr(_explain, "text", broken)
    monkeypatch.setattr(_explain, "explanation", broken)
    monkeypatch.setattr(_explain, "_source", broken)
    assert outcomes("b") == good
    assert [kind for kind, *_ in good] == ["block", "reprompt", "cancel", "hard_block", "forward"]


# ---------------------------------------------------------------------------
# Through the proxy
# ---------------------------------------------------------------------------


@pytest.mark.needs_proxy
@pytest.mark.parametrize("kind", ["codex_responses", "codex_chat", "claude"])
def test_what_a_client_gets_and_what_the_summary_shows(client, monkeypatch, kind, reservations):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_WARN_TOKENS", "1")
    c = client(kind)
    held = c.ask(LEAD, "Question.", large=PRIVATE).json()["error"]
    for part in ("estimated output", "Your limit of 5% of the context window", "Nothing was sent."):
        assert part in held["message"]
    refused = c.ask(A, "Question.", large=PRIVATE)
    if kind == "claude":
        assert refused.json()["error"]["explanation"]["state"] == "blocked"
    assert c.sent == [] and PRIVATE not in held["message"]

    for stream in (False, True):
        value = {**c.body("[TPK: estimate=on] go", large="x"), "stream": stream}
        shown = c.post(value, c.headers("estimate"))
        assert shown.status_code == 200 and " estimated output = " in shown.text
        assert "Last measured input: unknown." in shown.text and "Nothing was sent." in shown.text
        assert stream or shown.json()["spend_guard"]["explanation"]["state"] == "estimate"
    assert c.sent == []

    warned = c.ask("warned", "Hello.")
    assert warned.status_code == 200 and len(c.sent) == 1
    notice = json.loads(warned.headers["X-TokenPak-Guard-Notice"])
    assert (notice["state"], notice["sent"]) == ("warning", "yes")
    assert notice["limit"]["setting"] == "warn_tokens" and notice["output_allowance_tokens"] == 16

    assert flush_audit_queue() and c.rig.proxy.monitor.flush(timeout=5)
    summary = c.http.get(f"http://127.0.0.1:{c.rig.proxy.port}/v1/guard/summary").json()
    events = {event["event_type"]: event for event in summary["recent_events"]}
    block, warning = events["block"], events["warn"]
    assert "extra_json" not in block and PRIVATE not in str(summary)
    assert "Nothing was sent." in block["text"] and block["explanation"]["sent"] == "no"
    known = reservations == "1"
    assert warning["explanation"]["sent"] == ("yes" if known else "unknown")
    assert ("The request was sent." in warning["text"]) is known
    assert "Your 1-token warning level (warn_tokens) is reached." in warning["text"]


NOTICE = "X-TokenPak-Guard-Notice"
FLEET_CAP = "TOKENPAK_GUARD_ROLLING_PER_FLEET_TOKENS"
ALL = ["codex_responses", "codex_chat", "claude", "gemini"]


def send(c, kind, stream, **more):
    """A small request in the format of this client."""
    if kind == "gemini":
        do = "streamGenerateContent?alt=sse" if stream else "generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": "Hello."}]}]}
        url = f"/v1beta/models/gemini-3.6-flash:{do}"
    else:
        url = {"codex_responses": "/v1/responses", "claude": "/v1/messages"}.get(
            kind, "/v1/chat/completions"
        )
        body = {**c.body("Hello."), "stream": stream}
    return c.http.post(
        f"http://127.0.0.1:{c.rig.upstream.server_address[1]}{url}",
        json=body,
        headers=[("Authorization", "Bearer " + SECRET), *c.headers(LEAD)],
        **more,
    )


def summary_of(c):
    assert flush_audit_queue() and c.rig.proxy.monitor.flush(timeout=5)
    summary = c.http.get(f"http://127.0.0.1:{c.rig.proxy.port}/v1/guard/summary").json()
    return [event for event in summary["recent_events"] if event["event_type"] == "warn"]


@pytest.mark.needs_proxy
@pytest.mark.parametrize("reservations", ["0"], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ALL)
def test_each_answer_of_the_provider_has_one_notice(client, monkeypatch, kind, stream):  # noqa: F811
    """An error of the provider too. A notice from the other side is not passed on."""
    c = client(kind)
    handler = c.rig.upstream.RequestHandlerClass
    end = handler.end_headers

    def forged(self):
        self.send_header(NOTICE, "forged")
        end(self)

    monkeypatch.setattr(handler, "end_headers", forged)
    for level, notices in (("0.0000001", 1), ("0", 0)):
        monkeypatch.setenv("TOKENPAK_GUARD_WARN_COST_USD", level)
        for status in (200, 400, 429, 500):
            c.rig.status = status
            before = len(c.sent)
            response = send(c, kind, stream)
            assert (response.status_code, len(c.sent) > before) == (status, True)
            found = response.headers.get_list(NOTICE)
            assert len(found) == notices and "forged" not in found, status
            for notice in map(json.loads, found):
                assert (notice["state"], notice["sent"]) == ("warning", "yes")


@pytest.mark.needs_proxy
@pytest.mark.parametrize("reservations", ["1"], indirect=True)
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ALL)
def test_without_an_answer_nothing_claims_a_send(client, monkeypatch, kind, stream, cancel):  # noqa: F811
    """The provider resets the connection, or the client goes, before the first byte."""
    monkeypatch.setenv("TOKENPAK_GUARD_WARN_TOKENS", "1")
    c = client(kind)
    gone, done = threading.Event(), threading.Event()

    def reset(self):
        c.rig.sent.append(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        assert not cancel or gone.wait(20)
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)
        done.set()

    monkeypatch.setattr(c.rig.upstream.RequestHandlerClass, "do_POST", reset)
    if cancel:
        with pytest.raises(httpx.TimeoutException):
            send(c, kind, stream, timeout=1)
        gone.set()
    else:
        response = send(c, kind, stream)
        assert response.status_code == 502 and NOTICE not in response.headers
    assert done.wait(20) and len(c.sent) == 1
    [warned] = summary_of(c)
    assert warned["explanation"]["sent"] == "unknown"
    assert "It is unknown whether the request was sent." in warned["text"]


@pytest.mark.needs_proxy
@pytest.mark.parametrize("name", ["same", "A Person", "C:\\work\\a person\\plan", "x" * 500])
def test_a_name_of_the_client_is_no_evidence_and_in_no_row(client, monkeypatch, name, reservations):  # noqa: F811
    """The second request has the ID of the first, and durable admission refuses it."""
    monkeypatch.setenv("TOKENPAK_GUARD_WARN_TOKENS", "1")
    c = client("codex_chat")
    named = [*c.headers(LEAD), ("X-Request-ID", name)]
    assert c.post(c.body("Hello."), named).status_code == 200
    durable = reservations == "1"
    if durable:
        # Another request took the rest of the limit after the check before the admission.
        monkeypatch.setenv(FLEET_CAP, "10")
        monkeypatch.setattr(RequestAccounting, "preview_admit", lambda *_args, **_kwargs: None)
        assert c.post(c.body("Hello."), named).status_code == 402
    assert len(c.sent) == 1
    sent = [event["explanation"]["sent"] for event in summary_of(c)]
    assert sent == (["no", "yes"] if durable else ["unknown"])
    with closing(sqlite3.connect(c.rig.dir / "guard.db")) as db:
        rows = str(db.execute("SELECT * FROM spend_guard_audit").fetchall())
    assert name not in rows and json.dumps(name)[1:-1] not in rows and "request_id" not in rows
    assert LEAD in rows  # The session of the row.


@pytest.mark.needs_proxy
def test_a_request_without_a_warning_has_no_notice(client):  # noqa: F811
    c = client("claude")
    response = c.ask(LEAD, "Hello.")
    assert response.status_code == 200 and NOTICE not in response.headers


@pytest.mark.needs_proxy
@pytest.mark.parametrize("reservations", ["1"], indirect=True)
def test_the_refusal_of_a_durable_cap(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv(FLEET_CAP, "10")
    c = client("codex_responses")
    error = c.ask(LEAD, "Hello.").json()["error"]
    assert error["type"] == "tokenpak_spend_guard_reservation_blocked" and c.sent == []
    assert "Your 10-token limit for all agents in 3,600 seconds" in error["message"]
    assert "Nothing was sent." in error["message"] and "yes" not in error["message"]
    record = error["explanation"]
    assert record["state"] == "hard_stop" and record["limit"]["already_used"] == 0
    assert record["limit"]["compared"] == record["projected_total_tokens"]


@pytest.mark.needs_proxy
def test_a_request_without_an_output_limit(client, monkeypatch, reservations):  # noqa: F811
    """What is called reserved is the reservation. The estimate has a number of its own."""
    monkeypatch.setenv("TOKENPAK_GUARD_WARN_TOKENS", "1")
    c = client("codex_responses")
    value = c.body("Hello.")
    del value["max_output_tokens"]
    warned = c.post(value, c.headers(LEAD))
    notice = json.loads(warned.headers[NOTICE])
    assert (warned.status_code, notice["output_allowance_tokens"]) == (200, 4_096)
    [event] = summary_of(c)
    assert " + 4,096 estimated output = " in event["text"] and "reserve" not in event["text"]
    if reservations == "0":
        return
    assert c.rig.rows("budget_reservations", "reserved_output_tokens") == [32_000]
    monkeypatch.setenv(FLEET_CAP, "10")
    error = c.post(value, c.headers(LEAD)).json()["error"]
    record = error["explanation"]
    limit = record["limit"]
    assert (record["output_allowance_tokens"], limit["reserved_output_tokens"]) == (4_096, 32_000)
    added = limit["reserved_input_tokens"] + 32_000
    assert limit["compared"] == limit["already_used"] + added
    assert f" + {added:,} reserved for this request = " in error["message"]
    assert "\nTokenPak reserves 32,000 tokens for the output.\n" in error["message"]


WAIT = "wait until other requests end or older use leaves the time window"
SMALLER = "make the request smaller"
LOWER = "set a lower output limit in the request"
SET = "set an output limit in the request (if its API has one)"
RAISE = "raise this limit in the TokenPakGuard settings"
FULL = "because accounting_basis is provider_tokens. This is the full context window of the model."
HIDDEN = "because nobody knows before the send how much of the input is cached."


@pytest.mark.parametrize(
    "what, basis, output, used, cap, ways, said",
    [
        # The full window is reserved, so only what changes the limit or the rest works.
        (
            "cache_read_tokens",
            "provider_tokens",
            500,
            0,
            9_000,
            [],
            "{window} tokens for cached input, " + FULL,
        ),
        (
            "cache_read_tokens",
            "provider_tokens",
            500,
            9,
            WINDOW,
            [WAIT],
            "{window} tokens for cached input, " + FULL,
        ),
        (
            "tokens_total",
            "provider_tokens",
            500,
            0,
            9_000,
            [],
            "{window} tokens for the input, " + FULL,
        ),
        (
            "tokens_total",
            "provider_tokens",
            500,
            0,
            WINDOW + 9,
            [LOWER],
            "{window} tokens for the input, " + FULL,
        ),
        (
            "tokens_total",
            "provider_tokens",
            500,
            600,
            WINDOW + 700,
            [WAIT, LOWER],
            "{window} tokens for the input, " + FULL,
        ),
        # The estimated input is reserved.
        (
            "cache_read_tokens",
            "priced_usage",
            500,
            0,
            2,
            [SMALLER],
            "tokens for cached input, " + HIDDEN,
        ),
        (
            "cache_read_tokens",
            "priced_usage",
            500,
            9,
            9_000,
            None,
            "tokens for cached input, " + HIDDEN,
        ),
        ("tokens_total", "priced_usage", 500, 0, 2, [], "projected total"),
        ("tokens_total", "priced_usage", 500, 0, 501, [SMALLER], "projected total"),
        (
            "tokens_total",
            "priced_usage",
            None,
            0,
            9_000,
            [SET],
            "TokenPak reserves 32,000 tokens for the output.",
        ),
        (
            "tokens_total",
            "priced_usage",
            None,
            0,
            32_001,
            [SET, SMALLER],
            "TokenPak reserves 32,000 tokens for the output.",
        ),
        (
            "cost_usd",
            "priced_usage",
            None,
            0,
            0.1,
            [SET],
            "TokenPak reserves 32,000 tokens for the output.",
        ),
        ("cost_usd", "priced_usage", 500, 0, 1e-6, [], "reserved for this request"),
    ],
)
def test_a_durable_cap_offers_only_what_can_work(
    monkeypatch, what, basis, output, used, cap, ways, said
):
    """Synthetic use. The check is the one of the store: what is used and added is above the cap."""
    monkeypatch.setattr(_context_window, "_reservation_window", lambda _model: WINDOW)
    accounting = RequestAccounting(types.SimpleNamespace(_guard_serving_basis=None), {})
    accounting.config = SpendGuardConfig(reservations_enabled=True, accounting_basis=basis)
    accounting.owner_id = "owner"

    def refused(limit, words):
        """Whether a request with this output limit and length does not fit."""

        def reserve(*, projection, **_):
            added = {
                "cost_usd": projection.cost_usd,
                "tokens_total": projection.input_tokens + projection.output_tokens,
                "cache_read_tokens": projection.cache_read_tokens,
            }[what]
            breach = ReservationBreach(f"per_fleet_{what}", "", 3_600, used, cap, added, 0)
            return None, breach if used + added > cap else None

        accounting.store = types.SimpleNamespace(reserve=reserve)
        body = {"input": "word " * words} | ({"max_output_tokens": limit} if limit else {})
        return accounting.admit(json.dumps(body).encode(), "gpt-6.3-astra", "r", {})

    if ways is None:
        assert refused(output, 900) is None
        return
    error = json.loads(refused(output, 900).response_body)["error"]
    listed = [*ways, RAISE]
    joined = " or ".join([", ".join(listed[:-1]), listed[-1]] if ways else listed)
    assert f"An approval cannot release it. To go on, {joined}." in error["message"]
    assert said.format(window=f"{WINDOW:,}") in error["message"]
    assert "cached input of this request" not in error["message"]
    record = error["explanation"]
    assert _explain.text(_explain._checked(record)) == _explain.text(record)
    # Each way is enough alone, and what is not in the text is not.
    assert (refused(1, 900) is None) is (LOWER in ways or SET in ways)
    assert (refused(output, 1) is None) is (SMALLER in ways)


def test_a_smaller_request_that_gets_more_output_is_not_offered():
    """Near the end of the window, less input leaves more room for the output."""
    breach = ReservationBreach("per_fleet_tokens_total", "", 3_600, 0, 20_000, 921_000, 0)
    for smaller in (False, True):
        said = _explain.reservation_help(breach, 920_000, limited=False, smaller=smaller)
        assert (SMALLER in said) is smaller and SET not in said and WAIT not in said


def test_the_row_of_a_durable_cap_says_the_same_as_its_answer(cfg):
    breach = types.SimpleNamespace(
        cap_dimension="per_fleet_tokens_total", used=7, cap=8, projected_add=9, window_seconds=60
    )
    raw = _explain.describe_rolling_cap(b'{"error":{"message":"a"}}', breach, risk())
    refusal = GuardOutcome(
        "block", response_body=raw, http_status=402, audit_event="reservation_block"
    )
    accounting = types.SimpleNamespace(
        preview_admit=lambda *_args, **_more: refusal, store=1, config=cfg, session_id="s"
    )
    found = orchestrator.mandatory_refusal(
        None, b"{}", "m", accounting=accounting, headers={}, request_id="r"
    )
    record = json.loads(found.response_body)["error"]["explanation"]
    assert record["state"] == "hard_stop"
    assert audit_rows(cfg) == [("reservation_block", {"explanation": record})]


def test_the_summary_reads_rows_of_other_versions():
    with closing(sqlite3.connect(":memory:")) as db:
        rows = [
            {"reason": "r", "extra_json": extra}
            for extra in ("", "no json", "[]", '{"explanation": 1}', '{"explanation": {}}', None)
        ]
        rows.append({"reason": "r", "extra_json": '{"explanation": {"sent": "unknown"}}'})
        events = _explain.shown_events(db, rows)
    assert len(events) == 7
    assert all("extra_json" not in event and event["text"] is None for event in events)


@pytest.mark.parametrize(
    "records, sent",
    [
        ([("recorded", None)], "yes"),
        ([("unsent", None)], "no"),
        ([("sending", None)], "unknown"),
        ([("awaiting_usage", '{"response_complete": true}')], "yes"),
        ([("awaiting_usage", '{"response_complete": false}')], "unknown"),
        ([("awaiting_usage", '{"response_complete": 1}')], "unknown"),
        ([("awaiting_usage", "no json")], "unknown"),
        ([("awaiting_usage", "[]")], "unknown"),
        ([], "unknown"),
    ],
)
def test_the_send_of_a_warned_request_comes_from_the_durable_record(records, sent):
    record = _explain.of_decision(
        PreflightDecision("warn", "projected_in_warn_band", False, risk=risk()), "unknown"
    )
    own, other = ("tpc_" + digit * 32 for digit in "a1")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE budget_guard_coverage (coverage_id, state, workload_json)")
        # Another request, which was sent.
        db.execute("INSERT INTO budget_guard_coverage VALUES (?, 'recorded', NULL)", [other])
        for values in records:
            db.execute("INSERT INTO budget_guard_coverage VALUES (?, ?, ?)", (own, *values))
        # A damaged name is no name. The text of a broken pair cannot even be asked for.
        damaged = (7, None, [own], "\ud800", own + "\ud800", own[:-1], own.upper(), own + "\n", "x")
        names = [{"send_id": own}, {"request_id": other}, {}, *({"send_id": n} for n in damaged)]
        rows = [{"extra_json": json.dumps({**name, "explanation": record})} for name in names]
        event, *others = _explain.shown_events(db, rows)
    assert [other["explanation"]["sent"] for other in others] == ["unknown"] * 11
    assert event["explanation"]["sent"] == sent


def test_the_dashboard_shows_the_text():
    page = Path(guard.__file__).resolve().parents[2] / "dashboard" / "index.html"
    assert "esc(e.text || e.reason || e.decision || '—')" in page.read_text(encoding="utf-8")


def test_a_stub_of_a_rolling_answer_stays_as_it_is():
    breach = types.SimpleNamespace(cap_dimension="cost")
    for raw in (b"{}", b"no json", b"[]", b""):
        assert _explain.describe_rolling_cap(raw, breach, risk()) == raw
