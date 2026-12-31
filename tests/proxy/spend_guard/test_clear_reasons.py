# SPDX-License-Identifier: Apache-2.0
"""Each answer of the guard says why, with its numbers, and whether something was sent."""

from __future__ import annotations

import json
import math
import sqlite3
import time
import types
from contextlib import closing
from dataclasses import replace
from pathlib import Path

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
from tokenpak.proxy.tokenpak_guard import _explain, block_response, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue
from tokenpak.proxy.tokenpak_guard.contracts import (
    PendingRequest,
    PreflightDecision,
    RiskEstimate,
    TIPDirective,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig, decide, load_config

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
        "499,274 estimated input + 4,096 reserved output = 503,370 projected total tokens.",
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
    end = "requires approval." if compared else "cannot be checked here."
    assert f"\n{said} of your directive {end}\n" in error["message"]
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
    cost = risk(unreadable_input_tokens=100_000, _readable_cost_usd=1.4)
    error = answer(decide(cost, settings(hard_block_cost_usd=1)))
    assert "The estimated cost is $1.40 without the allowance." in error["message"]


def test_a_batch_names_the_request_that_reached_the_limit():
    batch = risk(1_500_000)
    batch._largest = (RiskEstimate("claude-opus-5-5", 0, 0, 950_000, 50, 0.1, 0.0),)
    error = answer(decide(batch, settings()))
    assert error["message"].startswith("TokenPakGuard blocked")
    assert "1,500,000 estimated input + 4,096 reserved output = 1,504,096 " in error["message"]
    assert (
        "The largest request of this batch has 950,000 estimated input tokens." in error["message"]
    )
    limit = error["explanation"]["limit"]
    assert (limit["scope"], limit["compared"]) == ("largest_request_of_batch", 950_000)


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
    assert "0" not in said and "The estimated input and the reserved output are unknown." in said
    assert "Last measured input: unknown. Uncertain part of the input: unknown." in said
    assert "The limit that applied is unknown." in said
    only_output = _explain.text(_explain.explanation(risk(bad), "hard_stop"))
    assert (
        "unknown estimated input + 4,096 reserved output = unknown projected total" in only_output
    )


def test_zero_one_and_very_large_numbers():
    zero = _explain.text(_explain.explanation(risk(0, 0), "hard_stop", measured=0))
    assert "0 estimated input + 0 reserved output = 0 projected total tokens." in zero
    assert "Last measured input: 0. Uncertain part of the input: none." in zero
    one = risk(1, 1, unreadable_input_tokens=1)
    assert "input: 1 token. Uncertain part of the input: 1 token." in _explain.text(
        _explain.explanation(one, "hard_stop", measured=1)
    )
    for huge in (10**15, 10**400, 10**5_000):  # Python writes no number of 5,000 digits.
        verdict = decide(risk(huge, cost=1e300), settings(block_cost_usd=1), None)
        said = _explain.text(_explain.explanation(verdict.risk, "hard_stop", limit=verdict._limit))
        assert said.startswith("more than 999,999,999,999,999 estimated input + 4,096 reserved")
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
    assert "The unknown limit of your directive requires approval." in _explain.text(record)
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
    line = f"{facts['estimated_input_tokens']:,} estimated input + 1,000 reserved output = "
    assert f"\n{line}{total:,} projected total tokens.\n" in held["message"]

    # The same request again, and an answer that is neither yes nor no.
    again = said_by(ask(cfg, kind, HELD), "approval_required")
    assert again["explanation"] == facts and again["message"] == held["message"]
    assert again["projected_input_tokens"] == held["projected_input_tokens"]
    unclear = said_by(ask(cfg, kind, after("well, perhaps")), "approval_required")
    assert unclear["explanation"] == facts and line in unclear["message"]

    estimate = ask(cfg, kind, [("user", BIG), ("user", "[TPK: estimate=on] go")], session="other")
    shown = said_by(estimate, "estimate")
    assert " reserved output = " in shown["message"] and shown["explanation"]["limit"] is None
    assert shown["message"].count("Nothing was sent.") == 1

    assert ask(cfg, kind, after("yes")).kind == "replay"
    rows = audit_rows(cfg)
    assert {"block", "replay"} <= {event for event, _ in rows}
    assert PRIVATE not in str(rows) and SECRET not in str(rows)
    assert [extra["explanation"] for event, extra in rows if event == "block"] == [facts]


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


def test_requests_that_nobody_can_approve(cfg, monkeypatch):
    subagent = {"x-claude-code-agent-id": "a1"}
    error = said_by(ask(cfg, "claude", HELD, subagent), "blocked")
    assert "Your limit of 1% of the context window (10,000 input tokens) stopped" in str(error)
    error = said_by(ask(cfg, "claude", HELD, session=""), "blocked")
    assert "[TPK: allow=once]" in error["message"]
    again = [*HELD[:2], ("user", "[TPK: allow=once] what is next?")]
    assert ask(cfg, "claude", again, session="").kind == "forward_modified"

    def broken(self, **_fields):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(guard.orchestrator.PendingStore, "store", broken)
    error = said_by(ask(cfg, "claude", HELD), "blocked")
    assert "Repair the guard state store" in error["message"]
    assert "to bypass once" not in error["message"]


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
        f"7 already counted + {needed:,} for this request = {needed + 7:,} tokens."
    ) in error["message"]
    limit = error["explanation"]["limit"]
    assert (limit["scope"], limit["source"], limit["already_used"]) == ("agent", "user_setting", 7)
    monkeypatch.setattr(guard.rolling_caps, "compute_rolling_usage", lambda *_a, **_k: None)
    error = said_by(ask(cfg, "claude", HELD, {"X-TokenPak-Agent": "worker"}), "blocked")
    assert error["cap_dimension"] == "rolling_cap_unmeasurable"

    cfg.rolling_caps_enabled = False
    cfg.session_block_cost_usd = 0.05
    monkeypatch.setattr(orchestrator, "_session_spend", lambda *_a: 0.04)
    error = said_by(ask(cfg, "claude", HELD), "hard_stop")
    assert "$0.04 already counted + $" in error["message"]


def usage(**values):
    names = ("cost_usd", "tokens_total", "cache_read_tokens")
    empty = {f"{who}_{name}": 0 for who in ("agent", "fleet") for name in names}
    return {**empty, **values}


def test_answers_without_an_estimate(cfg):
    busy = sqlite3.OperationalError("database is locked")
    for outcome in (
        guard._state_busy_outcome(busy, 2),
        guard._fail_closed_outcome(RuntimeError(PRIVATE)),
        guard._unmeasured_outcome("the session cap", RuntimeError(PRIVATE)),
        orchestrator._uncertain_response(None),
        orchestrator._cancel_incomplete_outcome("corrupt_expires_at"),
        orchestrator._already_settled_outcome("hold_already_transferred", "tpg_1"),
    ):
        raw = outcome.response_body.decode()
        error = json.loads(raw)["error"]
        assert PRIVATE not in raw and "not sent" in raw or "Nothing was sent" in raw or "did not"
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
        assert "499,274 estimated input + 4,096 reserved output = 503,370" in error["message"]
        assert "The limit that applied is unknown." in error["message"]
        assert error["explanation"]["uncertain_input_tokens"] is None
    # Without the input, or with one that cannot be, only the sum is known.
    for value in (None, 503_371, -1, 1.5, "9"):
        held.projected_input_tokens = value
        for raw in (orchestrator._repeat_block(held), block_response.reprompt(held)):
            error = json.loads(raw)["error"]
            assert "\n503,370 projected total tokens.\n" in error["message"]
            assert error["explanation"]["output_allowance_tokens"] is None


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
    for part in ("reserved output", "Your limit of 5% of the context window", "Nothing was sent."):
        assert part in held["message"]
    refused = c.ask(A, "Question.", large=PRIVATE)
    if kind == "claude":
        assert refused.json()["error"]["explanation"]["state"] == "blocked"
    assert c.sent == [] and PRIVATE not in held["message"]

    for stream in (False, True):
        value = {**c.body("[TPK: estimate=on] go", large="x"), "stream": stream}
        shown = c.post(value, c.headers("estimate"))
        assert shown.status_code == 200 and " reserved output = " in shown.text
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


@pytest.mark.needs_proxy
def test_a_request_without_a_warning_has_no_notice(client):  # noqa: F811
    c = client("claude")
    response = c.ask(LEAD, "Hello.")
    assert response.status_code == 200 and "X-TokenPak-Guard-Notice" not in response.headers


@pytest.mark.needs_proxy
@pytest.mark.parametrize("reservations", ["1"], indirect=True)
def test_the_refusal_of_a_durable_cap(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_TOKENS", "10")
    c = client("codex_responses")
    error = c.ask(LEAD, "Hello.").json()["error"]
    assert error["type"] == "tokenpak_spend_guard_reservation_blocked" and c.sent == []
    assert "Your 10-token limit for all agents in 3,600 seconds" in error["message"]
    assert "Nothing was sent." in error["message"] and "yes" not in error["message"]
    record = error["explanation"]
    assert record["state"] == "hard_stop" and record["limit"]["already_used"] == 0
    assert record["limit"]["compared"] == record["projected_total_tokens"]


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
        ([("recorded", None), ("recorded", None)], "yes"),
        ([("recorded", None), ("unsent", None)], "unknown"),  # Two requests with one name.
        ([], "unknown"),
    ],
)
def test_the_send_of_a_warned_request_comes_from_the_durable_record(records, sent):
    record = _explain.of_decision(
        PreflightDecision("warn", "projected_in_warn_band", False, risk=risk()), "unknown"
    )
    extra = json.dumps({"request_id": "r1", "explanation": record})
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE budget_reservations (request_id, reservation_id, ledger_key)")
        db.execute(
            "CREATE TABLE budget_guard_coverage (reservation_id, ledger_key, state, workload_json)"
        )
        for number, (state, workload) in enumerate(records):
            db.execute("INSERT INTO budget_reservations VALUES ('r1', ?, 'k')", (number,))
            values = (number, state, workload)
            db.execute("INSERT INTO budget_guard_coverage VALUES (?, 'k', ?, ?)", values)
        [event] = _explain.shown_events(db, [{"extra_json": extra}])
    assert event["explanation"]["sent"] == sent


def test_the_dashboard_shows_the_text():
    page = Path(guard.__file__).resolve().parents[2] / "dashboard" / "index.html"
    assert "esc(e.text || e.reason || e.decision || '—')" in page.read_text(encoding="utf-8")


def test_a_stub_of_a_rolling_answer_stays_as_it_is():
    breach = types.SimpleNamespace(cap_dimension="cost")
    for raw in (b"{}", b"no json", b"[]", b""):
        assert _explain.describe_rolling_cap(raw, breach, risk()) == raw
