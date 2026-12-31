# SPDX-License-Identifier: Apache-2.0
"""The record of an answer when its verdict or its stored row is damaged or of another version."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tokenpak.proxy.tokenpak_guard import _explain, block_response
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective

RISK = RiskEstimate("m", 0, 1_000, 1_000, 100, 0.5, 0.0, {})


def test_a_cost_that_no_number_can_hold_has_no_limit():
    tip = TIPDirective(max_cost_usd=1.0)
    limit = _explain.of_directive(tip, 1, 10**400, tokens_ok=True, priced=True)
    assert limit is None


def test_a_stored_part_above_the_whole_input_is_unknown():
    """An earlier version stored the parts and the sum in two places."""
    parts = {
        "prior_provider_input_tokens": 7,
        "allowance_tokens": 90,
        "encrypted_reasoning_tokens": 20,
    }
    stored = json.dumps({"error": {"input_breakdown": parts}})
    held = SimpleNamespace(block_response=stored, projected_tokens=110, projected_input_tokens=100)
    record = _explain.facts_of_hold(held)
    assert record["estimated_input_tokens"] == 100
    assert record["last_measured_input_tokens"] == 7
    assert record["uncertain_input_tokens"] is None


def test_a_verdict_of_another_kind_has_no_record():
    """A replaced evaluator can return each kind of object."""
    _explain.remember_measured(None, 5)
    other = SimpleNamespace(decision="warn")
    assert _explain.of_decision(other, "yes") is None
    assert _explain.warning_headers(other) == {}
    assert _explain.for_warning(other, "one") == {"send_id": "one"}


@pytest.mark.parametrize(("used", "compared"), [(900, None), (-1, 400)])
def test_a_row_is_shown_without_the_sum_that_cannot_be(used, compared):
    """More was used before than in all, or less than nothing. The database of this row also
    has no durable reservations."""
    limit = _explain.Limit(
        "rolling_cap", "input_tokens", _explain.USER, 500, 400, scope="agent", already_used=used
    )
    record = _explain.explanation(RISK, _explain.HARD_STOP, limit=limit, sent="unknown")
    extra = {_explain.FIELD: record, "send_id": f"tpc_{'0' * 32}"}
    with closing(sqlite3.connect(":memory:")) as db:
        [shown] = _explain.shown_events(db, [{"extra_json": json.dumps(extra)}])
    found = shown[_explain.FIELD]
    assert (found["limit"]["compared"], found["limit"]["already_used"]) == (compared, None)
    assert found["sent"] == "unknown"
    assert "already counted" not in shown["text"]
    assert "1,000 estimated input + 100 estimated output" in shown["text"]


def test_a_failure_of_the_text_drops_no_row_and_no_answer(monkeypatch):
    """The explanation never decides if there is an answer."""
    record = _explain.explanation(RISK, _explain.BLOCKED)
    held = SimpleNamespace(block_response=None, projected_tokens=110, projected_input_tokens=100)

    def broken(*_args, **_kwargs):
        raise RuntimeError

    monkeypatch.setattr(_explain, "text", broken)
    monkeypatch.setattr(_explain, "_of_hold", broken)
    row = {"extra_json": json.dumps({_explain.FIELD: record}), "event_type": "block"}
    with closing(sqlite3.connect(":memory:")) as db:
        [shown] = _explain.shown_events(db, [row])
    assert shown == {"event_type": "block", _explain.FIELD: None, "text": None}
    assert _explain.facts_of_hold(held) == _explain.without_numbers()
    answer = json.loads(block_response.estimate_only(RISK))["spend_guard"]
    assert answer["message"].startswith("TokenPakGuard estimate: 1,000 input tokens")
