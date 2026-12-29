# SPDX-License-Identifier: Apache-2.0
"""Money is counted in whole micro-dollars. Each request is rounded once.

An amount above zero is at least one micro-dollar. The sums are sums of integers, so
the order of the requests does not matter.

A dollar limit of a request or a session is reached at the limit. A rolling cap and
the ``max=$`` of an approval are the most that may be spent, so they allow the limit.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tests.proxy.spend_guard.conftest import insert_request
from tests.proxy.spend_guard.test_durable_reservations import _caps, _reserve, domain
from tokenpak.models import known_models
from tokenpak.proxy._cache_attribution import price_request
from tokenpak.proxy.tokenpak_guard import estimator, orchestrator, rolling_caps
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective, _micros
from tokenpak.proxy.tokenpak_guard.estimator import (
    _CREATES_BATCH,
    InputSize,
    _priced,
    estimate,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig, decide
from tokenpak.proxy.tokenpak_guard.reservation import Projection
from tokenpak.proxy.tokenpak_guard.session_state import _MICROS_SUM, session_cumulative_cost

_FIXTURES = (domain,)
HAIKU, OPUS, SONNET = "claude-3-5-haiku-20241022", "claude-opus-4-8", "claude-sonnet-4-6"
IMAGE = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
TINY = 0.0000004

#: Costs of requests in one session or window, and their exact sum against 0.50 dollars.
SUMS = [
    ([0.5], "at"),
    ([0.15, 0.35], "at"),
    ([0.35 - 0.2, 0.35], "at"),  # 0.49999999999999994
    ([0.1, 0.1, 0.1, 0.1, 0.1], "at"),
    ([0.05] * 10, "at"),  # 0.49999999999999994
    ([0.2, 0.2, 0.1 + 1e-16], "at"),
    ([0.3, 0.1, 0.1, 0.000001], "above"),
    ([0.5, 0.000001], "above"),
    ([0.3, 0.1, 0.099999], "below"),
    ([0.499999], "below"),
    ([0.25, 0.249999], "below"),
]


def _risk(cost: float) -> RiskEstimate:
    return RiskEstimate("m", 0, 10, 10, 10, cost, 0.0, {"input": 1.0, "output": 1.0})


def _params(content, max_tokens: int, model: str) -> dict:
    messages = [{"role": "user", "content": content}]
    return {"model": model, "max_tokens": max_tokens, "messages": messages}


def _one(content, max_tokens: int, model: str) -> RiskEstimate:
    return estimate(json.dumps(_params(content, max_tokens, model)).encode(), model)


def _fresh(model: str, tokens: int, output: int) -> RiskEstimate:
    """The estimate of a request with this many tokens of new input."""
    return _priced({"max_tokens": output}, model, InputSize(fresh=tokens))


def _batch(*params: dict) -> RiskEstimate:
    requests = [{"custom_id": f"r{n}", "params": one} for n, one in enumerate(params)]
    token = _CREATES_BATCH.set(True)
    try:
        return estimate(json.dumps({"requests": requests}).encode(), "")
    finally:
        _CREATES_BATCH.reset(token)


def _mixed(output: int) -> RiskEstimate:
    """Without its image allowance: 0.008 dollars, and 0.49125 + 0.00125 dollars at 19_630."""
    text = "a" * 1_000
    with_image = [{"type": "text", "text": text}, IMAGE]
    return _batch(_params(with_image, 1_950, HAIKU), _params(text, output, OPUS))


# --- hard limit, request limit and warning -------------------------------------------


@pytest.mark.parametrize(("output", "refused"), [(19_629, False), (19_630, True), (19_631, True)])
def test_a_mixed_batch_at_the_hard_limit_is_refused(output, refused):
    decision = decide(_mixed(output), SpendGuardConfig(hard_block_cost_usd=0.5))
    assert (decision.decision == "hard_block") is refused


@pytest.mark.parametrize(("output", "refused"), [(1_949, False), (1_950, True), (1_951, True)])
def test_a_request_with_an_image_at_the_hard_limit_is_refused(output, refused):
    content = [{"type": "text", "text": "a" * 1_000}, IMAGE]
    decision = decide(_one(content, output, HAIKU), SpendGuardConfig(hard_block_cost_usd=0.008))
    assert (decision.decision == "hard_block") is refused


@pytest.mark.parametrize(
    ("cost", "reached"),
    [(0.499999, False), (0.4999994, False), (0.49999999999999994, True), (0.5, True), (0.6, True)],
)
@pytest.mark.parametrize(
    ("name", "answer"),
    [("hard_block_cost_usd", "hard_block"), ("block_cost_usd", "block"), ("warn_cost_usd", "warn")],
)
def test_a_limit_of_one_request_is_reached_at_the_limit(name, answer, cost, reached):
    config = SpendGuardConfig(**{"warn_cost_usd": 0.0, name: 0.5})
    assert decide(_risk(cost), config).decision == (answer if reached else "allow")


def test_a_limit_below_one_micro_dollar_does_not_stop_a_free_request():
    config = SpendGuardConfig(hard_block_cost_usd=TINY)
    assert decide(_risk(0.0), config).decision == "allow"
    assert decide(_risk(0.000001), config).decision == "hard_block"


def test_the_total_of_a_batch_is_rounded_once():
    """Each request costs 0.0000054 dollars, and 0.000005 when it is rounded alone."""
    batch = _batch(*[_params("aaaa", 1, HAIKU)] * 10_000)
    one = _one("aaaa", 1, HAIKU)
    each = (one.projected_input_tokens * 0.8 + 4) / 1_000_000
    assert round(each, 6) != each
    assert batch.projected_cost_usd == round(each * 10_000, 6)
    config = SpendGuardConfig(session_block_cost_usd=batch.projected_cost_usd)
    assert decide(batch, config).reason == "session_cumulative_cost_exceeded"


# --- session limit -------------------------------------------------------------------


@pytest.mark.parametrize(("costs", "place"), SUMS)
def test_the_session_limit_is_reached_at_the_limit(costs, place):
    config = SpendGuardConfig(session_block_cost_usd=0.5)
    decision = decide(_risk(costs[-1]), config, session_running_cost_usd=sum(costs[:-1]))
    assert (decision.reason == "session_cumulative_cost_exceeded") is (place != "below")


def test_a_second_batch_at_the_session_limit_is_refused():
    batch = _batch(*[_params("a" * 1_000, 1_000, SONNET)] * 2)
    limit = 2 * batch.projected_cost_usd
    running = limit - batch.projected_cost_usd - 5e-17
    decision = decide(
        batch, SpendGuardConfig(session_block_cost_usd=limit), session_running_cost_usd=running
    )
    assert decision.reason == "session_cumulative_cost_exceeded"


def test_a_session_limit_between_two_micro_dollars_is_reached():
    """0.0004719 and 0.0005286 dollars are 0.0010005 dollars, and the limit is the same."""
    risk = _fresh("gpt-4o-mini", 3_124, 100)
    assert risk.projected_cost_usd == 0.000529
    decision = decide(
        risk, SpendGuardConfig(session_block_cost_usd=0.0010005), session_running_cost_usd=0.0004719
    )
    assert decision.reason == "session_cumulative_cost_exceeded"


def test_recorded_requests_below_one_micro_dollar_add_up_in_a_session(tmp_monitor_db):
    config = SpendGuardConfig(session_block_cost_usd=0.00001)
    for sent in range(10):
        running = session_cumulative_cost("s", monitor_db_path=tmp_monitor_db)
        assert running == sent / 1_000_000
        decision = decide(_risk(TINY), config, session_running_cost_usd=running)
        assert (decision.reason == "session_cumulative_cost_exceeded") is (sent == 9)
        insert_request(tmp_monitor_db, "s", TINY)


def _settled(model: str, tokens: int, output: int) -> float:
    """What the ledger records for an answer with this usage and no cache."""
    return price_request(
        model,
        prompt_tokens=tokens,
        output_tokens=output,
        read=0,
        written=0,
        written_5m=0,
        written_1h=0,
        removed=0,
    ).cost


def test_a_recorded_request_counts_as_its_estimate_did(tmp_monitor_db):
    risk, settled = _fresh("gpt-4o-mini", 446, 1), _settled("gpt-4o-mini", 446, 1)
    assert (risk.projected_cost_usd, settled) == (0.000068, 0.00006749999999999999)
    insert_request(tmp_monitor_db, "s", settled)
    running = session_cumulative_cost("s", monitor_db_path=tmp_monitor_db)
    config = SpendGuardConfig(session_block_cost_usd=0.000136)
    decision = decide(risk, config, session_running_cost_usd=running)
    assert decision.reason == "session_cumulative_cost_exceeded"
    cap = rolling_caps.RollingCapsConfig(per_agent_max_cost_usd=0, per_fleet_max_cost_usd=0.000135)
    assert rolling_caps.check_rolling_caps("a", risk.projected_cost_usd, 446, 1, 0, cap)


def test_every_model_counts_the_same_before_and_after_the_answer(tmp_monitor_db):
    usages = [(tokens, output) for tokens in range(1, 1_000, 37) for output in (1, 10, 333)]
    usages += [(tokens, 4_096) for tokens in (99_999, 199_999, 200_001, 272_001, 900_001)]
    with sqlite3.connect(tmp_monitor_db) as db:
        for model in known_models():
            for tokens, output in usages:
                shown = _fresh(model, tokens, output).projected_cost_usd
                settled = _settled(model, tokens, output)
                counted = db.execute(
                    f"SELECT {_MICROS_SUM} FROM (SELECT ? AS estimated_cost)", (settled,)
                ).fetchone()[0]
                assert counted == round(shown * 1_000_000), (model, tokens, output, settled)


@pytest.mark.parametrize(
    ("recorded", "counted"),
    [
        (0.0000674999, 0.000067),  # Below the half by an amount that a price can have.
        (0.000067499999, 0.000067),
        (0.0000675, 0.000068),
        (0.00006750000000000001, 0.000068),
        (0.000067, 0.000067),  # 1.38.0 and 1.39.0 write some costs with 6 decimals.
        (0.1 + 0.2, 0.3),
        (12.3456785, 12.345679),
        (5.5e-17, 0.0),
        (5e-13, 0.000001),  # Half of the 12th decimal.
        (0.00000001, 0.000001),
    ],
)
def test_a_recorded_cost_loses_only_the_error_of_binary_fractions(
    tmp_monitor_db, recorded, counted
):
    insert_request(tmp_monitor_db, "s", recorded)
    assert session_cumulative_cost("s", monitor_db_path=tmp_monitor_db) == counted
    assert _micros(recorded) == _micros(counted)


@pytest.mark.parametrize("cost", [9.3e12, 1e200])
def test_a_recorded_cost_beyond_the_integers_of_sqlite_still_counts(tmp_monitor_db, cost):
    for _ in range(3):
        insert_request(tmp_monitor_db, "s", cost)
    insert_request(tmp_monitor_db, "s", 0.5)
    total = session_cumulative_cost("s", monitor_db_path=tmp_monitor_db)
    assert total == pytest.approx(3 * cost)
    cap = rolling_caps.RollingCapsConfig(per_agent_max_cost_usd=0, per_fleet_max_cost_usd=60)
    breach = rolling_caps.check_rolling_caps("a", 0.1, 1, 1, 0, cap)
    assert breach is not None and breach.cap_dimension == "per_fleet_cost_usd"


# --- rolling caps --------------------------------------------------------------------


@pytest.mark.parametrize("pending", [False, True], ids=["recorded", "in-flight"])
@pytest.mark.parametrize("scope", ["agent", "fleet"])
@pytest.mark.parametrize(("costs", "place"), SUMS)
def test_a_rolling_cap_allows_the_cap(tmp_monitor_db, costs, place, scope, pending):
    config = rolling_caps.RollingCapsConfig(
        per_agent_max_cost_usd=0.5 if scope == "agent" else 0,
        per_fleet_max_cost_usd=0.5 if scope == "fleet" else 0,
    )
    rolling_caps.record_session_agent("s", "a")
    for cost in costs[:-1]:
        if pending:
            rolling_caps.admit_pending_spend("a", cost, 1, 0)
        else:
            insert_request(tmp_monitor_db, "s", cost)
    breach = rolling_caps.check_rolling_caps("a", costs[-1], 1, 1, 0, config)
    assert (breach is not None) is (place == "above")


@pytest.mark.parametrize(("costs", "place"), SUMS)
def test_a_durable_cap_allows_the_cap(domain, costs, place):
    store, _ = domain
    caps = _caps(per_fleet_max_cost_usd=0.5)
    answers = [
        _reserve(store, Projection(cost, 1, 1, 0), caps=caps, request_id=f"r{n}")[1]
        for n, cost in enumerate(costs)
    ]
    assert answers[:-1] == [None] * (len(costs) - 1)
    assert (answers[-1] is not None) is (place == "above")


#: Three requests of gpt-4o-mini. Their exact sum is 0.0009975 dollars.
THREE = [(1_796, 0.0003294), (1_796, 0.0003294), (1_858, 0.0003387)]
ORDERS = sorted(set(itertools.permutations(THREE)))
CAPS = [(0.0009975, True), (0.000997, True), (0.000996, False)]


@pytest.mark.parametrize(("cap", "allowed"), CAPS)
@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("pending", [False, True], ids=["recorded", "in-flight"])
def test_the_order_of_requests_changes_no_rolling_cap(tmp_monitor_db, pending, order, cap, allowed):
    config = rolling_caps.RollingCapsConfig(per_agent_max_cost_usd=0, per_fleet_max_cost_usd=cap)
    for tokens, exact in order[:-1]:
        shown = _fresh("gpt-4o-mini", tokens, 100).projected_cost_usd
        assert shown == round(exact, 6)
        if pending:
            rolling_caps.admit_pending_spend("a", shown, 1, 0)
        else:
            insert_request(tmp_monitor_db, "s", exact)
    last = _fresh("gpt-4o-mini", order[-1][0], 100).projected_cost_usd
    breach = rolling_caps.check_rolling_caps("a", last, 1, 1, 0, config)
    assert (breach is None) is allowed


@pytest.mark.parametrize(("cap", "allowed"), CAPS)
@pytest.mark.parametrize("order", ORDERS)
def test_the_order_of_requests_changes_no_durable_cap(domain, order, cap, allowed):
    store, _ = domain
    breaches = [
        _reserve(
            store,
            Projection(exact, 1, 1, 0),
            caps=_caps(per_fleet_max_cost_usd=cap),
            request_id=f"r{n}",
        )[1]
        for n, (_, exact) in enumerate(order)
    ]
    assert breaches[:2] == [None, None]
    assert (breaches[2] is None) is allowed


def test_requests_in_flight_below_one_micro_dollar_add_up(tmp_monitor_db, monkeypatch):
    _rates(monkeypatch, TINY)
    risk = _one("aaaa", 1, "m")
    assert risk.projected_cost_usd == 0.000001
    config = SpendGuardConfig(
        rolling_caps_per_agent_max_cost_usd=0.00001, rolling_caps_per_fleet_max_cost_usd=0
    )
    admitted = 0
    while True:
        check = orchestrator._rolling_cap_check(config, {"X-TokenPak-Agent": "a"}, risk)
        breach, _ = rolling_caps.check_rolling_caps_and_admit(**check, session_id="s")
        if breach is not None:
            break
        admitted += 1
        assert admitted < 100
    assert admitted == 10


# --- approvals with max=$ ------------------------------------------------------------


def _rates(monkeypatch, cost: float) -> None:
    """Each request with one output token costs ``cost``."""
    from tokenpak import models

    rates = {"input": 0.0, "output": cost * 1_000_000, "cached": 0.0}
    monkeypatch.setattr(models, "get_rates", lambda *_, **__: rates)
    assert estimator.estimate(b'{"max_tokens": 1}', "m").projected_output_tokens == 1


@pytest.mark.parametrize(
    ("cost", "allowed"),
    [(0.499999, True), (0.5, True), (0.5 + 1e-16, True), (0.5000004, True), (0.500001, False)],
)
def test_the_ceiling_of_a_directive_allows_the_ceiling(cost, allowed):
    decision = decide(_risk(cost), SpendGuardConfig(), TIPDirective(max_cost_usd=0.5))
    assert (decision.reason != "projected_exceeds_tip_ceiling") is allowed


def test_a_ceiling_that_is_not_a_number_approves_nothing():
    decision = decide(_risk(0.1), SpendGuardConfig(), TIPDirective(max_cost_usd=float("nan")))
    assert decision.reason == "projected_exceeds_tip_ceiling"


def _grant(tmp_path, ceiling: float, first: float) -> SimpleNamespace:
    store = ContextApprovals(tmp_path / "guard.db")
    tip = TIPDirective(allow_scope="session", max_cost_usd=ceiling)
    store.create("key", tip, _risk(first))

    def left() -> float:
        with sqlite3.connect(tmp_path / "guard.db") as db:
            return db.execute("SELECT remaining_cost FROM context_approvals").fetchone()[0]

    return SimpleNamespace(redeem=lambda risk: store.redeem("key", risk), left=left)


@pytest.mark.parametrize(("costs", "place"), [row for row in SUMS if len(row[0]) > 1])
def test_an_approval_pays_for_requests_up_to_its_ceiling(tmp_path, costs, place):
    grant = _grant(tmp_path, 0.5, costs[0])
    for cost in costs[1:-1]:
        assert grant.redeem(_risk(cost))
    assert grant.redeem(_risk(costs[-1])) is (place != "above")
    if place == "at":
        assert grant.left() == 0.0


def test_requests_below_one_micro_dollar_use_up_an_approval(tmp_path, monkeypatch):
    _rates(monkeypatch, TINY)
    risk = _one("aaaa", 1, "m")
    grant = _grant(tmp_path, 0.00001, 0.0)
    used = 0
    while grant.redeem(risk):
        used += 1
        assert used < 100
    assert used == 10


def test_three_requests_do_not_spend_more_than_the_ceiling(tmp_path):
    """0.0066676, 0.0066668 and 0.0066664 dollars count as 0.020001 dollars."""
    risks = [_fresh("gpt-4.1-mini", tokens, 10) for tokens in (16_629, 16_627, 16_626)]
    assert [risk.projected_cost_usd for risk in risks] == [0.006668, 0.006667, 0.006666]
    grant = _grant(tmp_path, 0.02, risks[0].projected_cost_usd)
    assert [grant.redeem(risk) for risk in risks[1:]] == [True, False]


def test_an_older_version_can_use_the_balance_of_an_approval(tmp_path):
    """1.38.0 and 1.39.0 refuse a request when ``projected_cost_usd > remaining_cost``."""
    first, second = (_fresh("gpt-4.1-mini", tokens, 10) for tokens in (12_501, 12_419))
    grant = _grant(tmp_path, 0.01, first.projected_cost_usd)
    assert grant.left() == second.projected_cost_usd == 0.004984
    assert grant.redeem(second) and grant.left() == 0.0


def test_the_balance_of_an_older_version_is_used_up(tmp_path):
    """The error of binary fractions in it is no money that is left."""
    grant = _grant(tmp_path, 0.5, 0.1)
    with sqlite3.connect(tmp_path / "guard.db") as db:
        db.execute("UPDATE context_approvals SET remaining_cost = ?", (0.7 - 0.6,))
    assert grant.redeem(_risk(0.1)) and grant.left() == 0.0
    with sqlite3.connect(tmp_path / "guard.db") as db:
        db.execute("UPDATE context_approvals SET remaining_cost = 5.5e-17")
    assert not grant.redeem(_risk(TINY))
