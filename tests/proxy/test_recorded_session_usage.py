# SPDX-License-Identifier: Apache-2.0
"""A rejected request must stay visible without hiding measured usage."""

from datetime import datetime, timezone

import pytest

from tests.proxy.test_session_forecast_state import _config, _create_ledger, _fresh_rates
from tokenpak.core.contracts.session_economics import (
    SessionEconomics,
    SessionEconomicsContractError,
    ValueState,
)
from tokenpak.core.contracts.session_economics_renderer import render_block, render_line
from tokenpak.proxy.forecast_endpoint import resolve_default_session_id
from tokenpak.proxy.session_forecast import _build_session_economics
from tokenpak.proxy.time_forecast_calibration import read_time_history
from tokenpak.status.display import render
from tokenpak.status.snapshot import StatusSnapshot

REFUSED = {
    "status_code": 429,
    "reasoning_effort": "",
    "provider_usage_source": "unavailable",
    "provider_input_tokens": None,
    "provider_output_tokens": None,
    "provider_cache_read_tokens": None,
    "provider_cache_creation_tokens": None,
    "estimated_cost": 0.0,
    "cost_basis": "non_success_cost_unmeasured",
}


def _replay(tmp_path, bad):
    return _economics(
        tmp_path,
        [
            {"provider_usage_ref": "rejected", "model": "other-model", **bad},
            {"provider_usage_ref": "ok", "timestamp": "2026-08-10T12:01:00Z"},
        ],
    )


def _economics(tmp_path, rows, minute=3):
    db = _create_ledger(tmp_path, rows)
    return _build_session_economics(
        "session-golden",
        monitor_db_path=str(db),
        now=datetime(2026, 8, 10, 12, minute, tzinfo=timezone.utc),
        spend_guard_config=_config(),
        rate_provenance=_fresh_rates(),
    )


@pytest.mark.parametrize("status", [304, 400, 402, 429, 500, 529, 599])
def test_a_refused_request_stays_in_the_count_and_hides_nothing(tmp_path, status):
    data = _replay(tmp_path, {**REFUSED, "status_code": status})
    assert data.session.turns_observed == 2
    assert (data.session.model.id, data.session.model.effort) == ("claude-sonnet-4-5", "high")
    assert data.facts.input_tokens.value == 85
    assert data.facts.cost_usd.value == pytest.approx(0.01)
    assert data.state.context_tokens.value == 100
    assert data.forecast.status.value == "learning"
    recorded = data.recorded_usage
    failed = int(status >= 400)
    assert (recorded.requests_observed, recorded.requests_total, recorded.failed_requests) == (
        1,
        2,
        failed,
    )
    assert recorded.facts.input_tokens.value == 85
    assert recorded.facts.output_tokens.value == 20
    assert recorded.facts.cache_read_tokens.value == 10
    assert recorded.facts.cache_write_tokens.value == 5
    assert recorded.facts.cost_usd.value == pytest.approx(0.01)
    assert recorded.facts.cost_usd.state is ValueState.ESTIMATED
    assert SessionEconomics.from_json(data.to_json()) == data
    assert f"failed requests: {failed}" in render_block(data)
    assert "usage 1/2" in render(StatusSnapshot("session-golden", 0, "proxy", data), 80)
    for text in (
        render_block(data),
        render_line(data),
        render(StatusSnapshot("session-golden", 0, "proxy", data), 400),
    ):
        assert "subtotal" not in text and "recorded out" not in text


def test_one_refused_request_gives_the_numbers_of_the_session_without_it(tmp_path):
    turns = [
        {
            "provider_usage_ref": f"ok-{n}",
            "timestamp": f"2026-08-10T12:{n:02}:00Z",
            "provider_input_tokens": 85 + 100 * n,
        }
        for n in range(1, 11)
    ]
    clean = _economics(tmp_path / "clean", turns, 20)
    assert clean.facts.input_tokens.value == 6350
    assert clean.state.burn_tokens_per_turn.state is ValueState.OBSERVED
    assert clean.runway.status.value == "available", clean.runway.reason
    for place, at in (("first", "12:00:30"), ("middle", "12:05:30"), ("last", "12:10:30")):
        refused = {**REFUSED, "provider_usage_ref": "", "timestamp": f"2026-08-10T{at}Z"}
        data = _economics(
            tmp_path / place, sorted([refused, *turns], key=lambda r: r["timestamp"]), 20
        )
        assert (data.facts, data.state, data.runway) == (clean.facts, clean.state, clean.runway)
        assert (data.forecast, data.session.model) == (clean.forecast, clean.session.model)
        assert data.recorded_usage.failed_requests == 1


def test_a_session_of_refused_requests_only_has_no_numbers_but_shows_them(tmp_path):
    data = _economics(
        tmp_path, [{**REFUSED, "timestamp": f"2026-08-10T12:0{n}:00Z"} for n in range(3)]
    )
    assert data.facts.input_tokens.state is ValueState.NO_DATA
    assert data.session.turns_observed == 3
    recorded = data.recorded_usage
    assert (recorded.requests_observed, recorded.requests_total, recorded.failed_requests) == (
        0,
        3,
        3,
    )
    assert SessionEconomics.from_json(data.to_json()) == data
    assert (data.session.model.id, data.session.model.effort) == ("claude-sonnet-4-5", "unknown")
    assert data.forecast.reason == "every request of the session failed"
    block, line = render_block(data), render_line(data)
    status = render(StatusSnapshot("session-golden", 0, "proxy", data), 400)
    assert "usage coverage 0/3 requests" in block and "failed requests: 3" in block
    # Nothing was measured, so there is no part to show.
    for text in (block, line, status):
        assert "subtotal" not in text and "recorded out" not in text


def test_an_answered_request_without_a_count_still_makes_the_totals_incomplete(tmp_path):
    data = _replay(tmp_path, {**REFUSED, "status_code": 200})
    assert data.facts.input_tokens.state is ValueState.UNAVAILABLE
    assert "subtotal; full-session totals incomplete" in render_block(data)
    assert "(subtotal)" in render_line(data)
    assert "recorded out 20 tokens" in render(
        StatusSnapshot("session-golden", 0, "proxy", data), 400
    )


@pytest.mark.parametrize(
    "missing",
    [
        "provider_input_tokens",
        "provider_output_tokens",
        "provider_cache_read_tokens",
        "provider_cache_creation_tokens",
    ],
)
def test_a_count_that_is_missing_in_one_answer_shows_the_subtotal(tmp_path, missing):
    data = _replay(tmp_path, {"model": "claude-sonnet-4-5", missing: None})
    assert "recorded only  in 85 · out 20" in render_block(data)
    assert "recorded usage 1/2 requests: in 85, out 20 (subtotal)" in render_line(data)
    status = render(StatusSnapshot("session-golden", 0, "proxy", data), 400)
    assert "recorded out 20 tokens" in status


@pytest.mark.parametrize(
    "bad",
    [
        {"provider_output_tokens": None},
        {"provider_cache_read_tokens": -1},
        {"provider_usage_source": "estimated"},
    ],
)
def test_incomplete_or_estimated_usage_is_not_promoted_into_subtotal(tmp_path, bad):
    data = _replay(tmp_path, bad)
    assert data.recorded_usage.requests_observed == 1
    assert data.recorded_usage.requests_total == 2
    assert data.recorded_usage.facts.output_tokens.value == 20


def test_failed_response_with_real_usage_remains_in_observed_subtotal(tmp_path):
    data = _replay(tmp_path, {"status_code": 500})
    assert data.recorded_usage.requests_observed == 2
    assert data.recorded_usage.failed_requests == 1
    assert data.recorded_usage.facts.output_tokens.value == 40
    assert data.facts.output_tokens.value == 40


def test_recorded_coverage_rejects_malformed_counts_and_false_denominator(tmp_path):
    data = _replay(tmp_path, {"provider_usage_source": "unavailable"}).to_dict()
    for key, value in [
        ("requests_observed", True),
        ("requests_observed", 3),
        ("requests_total", 3),
        ("failed_requests", -1),
    ]:
        changed = {**data, "recorded_usage": {**data["recorded_usage"], key: value}}
        with pytest.raises(SessionEconomicsContractError):
            SessionEconomics.from_dict(changed)
    del data["recorded_usage"]
    assert SessionEconomics.from_dict(data).recorded_usage is None


@pytest.mark.parametrize("status", [304, 399, 400, 429, 599])
def test_the_default_session_is_the_last_one_with_an_answer(tmp_path, status):
    refused = {**REFUSED, "status_code": status}
    rows = [
        {"session_id": "answered", "timestamp": "2026-08-10T12:00:00Z"},
        {**refused, "session_id": "refused", "timestamp": "2026-08-10T12:05:00Z"},
        {**refused, "session_id": "refused later", "timestamp": "2026-08-10T12:06:00Z"},
    ]
    db = _create_ledger(tmp_path, rows)
    assert resolve_default_session_id(str(db))[0] == "answered"
    # Without any answer, the failed requests are what the user needs to see.
    only_refused = _create_ledger(tmp_path / "other", rows[1:])
    assert resolve_default_session_id(str(only_refused))[0] == "refused later"
    unknown = _create_ledger(tmp_path / "unknown", [{**rows[0], "status_code": 0}])
    assert resolve_default_session_id(str(unknown))[0] == ""


@pytest.mark.parametrize("status", [304, 399, 429])
def test_refused_requests_do_not_reach_the_time_history(tmp_path, status):
    def session(name, refused):
        rows = [
            {
                "session_id": name,
                "provider_usage_ref": f"{name}-{n}",
                "timestamp": f"2026-08-10T12:{n:02}:00Z",
                "ttfb_ms": 100,
                "stream_duration_ms": 900,
                "stream_mode": "stream",
            }
            for n in range(6)
        ]
        bad = {
            **REFUSED,
            **rows[0],
            "status_code": status,
            "reasoning_effort": "",
            "ttfb_ms": 50_000,
        }
        return [bad, *rows] if refused else rows

    db = _create_ledger(tmp_path, [*session("clean", False), *session("refused", True)])
    histories = read_time_history(str(db), now=datetime(2026, 8, 11, 12, tzinfo=timezone.utc))
    assert len(histories) == 2
    assert histories[0] == histories[1]
