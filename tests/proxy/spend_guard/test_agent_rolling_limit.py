# SPDX-License-Identifier: Apache-2.0
"""The rolling limit of an agent counts every recorded request that names this agent."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from tests.proxy._proxy_subprocess import ProxyProc
from tests.proxy.spend_guard.conftest import insert_request
from tokenpak.core.contracts.session_economics import BindingConstraint
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.session_forecast import _build_session_economics
from tokenpak.proxy.tokenpak_guard import rolling_caps
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

LIMIT = rolling_caps.RollingCapsConfig(per_agent_max_cost_usd=5.0, per_fleet_max_cost_usd=0.0)
MESSAGES = "https://api.anthropic.com/v1/messages"


def forget():
    """The process has nothing in memory, as after its start."""
    rolling_caps.reset_caches_for_testing()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """A usage database as the proxy makes it, and a guard without anything in memory."""
    path = str(tmp_path / "monitor.db")
    monitor = Monitor(path)
    monkeypatch.setattr(rolling_caps, "_DEFAULT_MONITOR_DB", path)
    forget()
    yield path
    forget()
    assert monitor.stop()


def add_row(path, session="", agent="", cost=2.0, seconds_ago=0.0):
    insert_request(path, session, cost, seconds_ago=seconds_ago)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE requests SET agent_id = ? WHERE id = (SELECT MAX(id) FROM requests)", (agent,)
        )


def admit(path, session, agent="a", cost=2.0, config=LIMIT):
    return rolling_caps.check_rolling_caps_and_admit(
        agent, cost, 1000, 100, 0, config, monitor_db_path=path, session_id=session
    )


def request(path, session, agent="a", cost=2.0, config=LIMIT):
    """One request from its check to its row. The spending that refused it, or None."""
    breach, ticket = admit(path, session, agent, cost, config)
    if breach is not None:
        return breach.cap_dimension, breach.used
    add_row(path, session, agent, cost)
    rolling_caps.recorded_spend_committed(ticket)
    return None


def spent(agent, path):
    return rolling_caps.compute_rolling_usage(agent, 3600, monitor_db_path=path)["agent_cost_usd"]


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)  # Two cold starts of a proxy.
def test_a_new_process_counts_what_the_agent_spent_before(stub_upstream):
    """Two real proxy processes, one after the other, on one usage database.

    A request reserves 33 tokens here, and its row has 13.
    """
    proxy = ProxyProc(
        f"http://127.0.0.1:{stub_upstream.server_port}",
        extra_env={
            "TOKENPAK_SPEND_GUARD_ENABLED": "1",
            "TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS": "65",
        },
    )

    def send(number, agent="a"):
        headers = {"X-TokenPak-Agent": agent, "X-TokenPak-Session": f"session-{number}"}
        status, _, body = proxy.post_message("hi", extra_headers=headers)
        return status, b"per_agent_tokens_total" in body

    try:
        proxy.wait_ready()
        for number in range(3):
            assert send(number) == (200, False)
            assert proxy.wait_row_count(number + 1) == number + 1
        assert send(3) == (402, True)
        proxy.restart()
        assert send(4) == (402, True)
        assert stub_upstream.request_count == 3
        assert send(5, agent="b") == (200, False)
    finally:
        proxy.cleanup()


@pytest.mark.parametrize("reservations", ["0", "1"])
def test_requests_without_a_session_count_for_their_agent(
    recording_proxy, monkeypatch, tmp_path, reservations
):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "3500")
    proxy = recording_proxy
    monkeypatch.setattr(rolling_caps, "_DEFAULT_MONITOR_DB", str(proxy.monitor.db_path))
    forget()
    usage = {"input_tokens": 999, "output_tokens": 1}
    usage |= {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    answer = {"id": "m", "type": "message", "content": [], "usage": usage}
    proxy.answer = lambda _request: httpx.Response(200, json=answer)
    statuses = []
    for number in range(5):
        body = {"model": "claude-sonnet-4-6", "max_tokens": 600}
        body["messages"] = [{"role": "user", "content": f"question {number}"}]
        headers = {"X-TokenPak-Agent": "a", "x-api-key": "synthetic"}
        statuses.append(proxy.send("POST", MESSAGES, body, headers).status)
        # The answer can arrive before the server has written the row.
        end = time.monotonic() + 10
        while rolling_caps._INFLIGHT and time.monotonic() < end:
            time.sleep(0.01)
        assert proxy.monitor.flush()
    forget()
    assert (statuses, len(proxy.received)) == ([200, 200, 200, 402, 402], 3)


@pytest.mark.parametrize("session", ["same", "new", ""])
def test_the_limit_holds_after_a_restart(ledger, session):
    names = {"same": ["s", "s", "s"], "new": ["s1", "s2", "s3"], "": ["", "", ""]}[session]
    assert [request(ledger, name) for name in names[:2]] == [None, None]
    forget()
    assert request(ledger, names[2]) == ("per_agent_cost_usd", 4.0)


def test_a_session_that_names_another_agent_leaves_its_spending_behind(ledger):
    assert [request(ledger, name) for name in ("s1", "s2")] == [None, None]
    assert request(ledger, "s1", agent="b") is None
    assert (spent("a", ledger), spent("b", ledger)) == (4.0, 2.0)
    assert request(ledger, "s3") == ("per_agent_cost_usd", 4.0)


def test_an_answer_counts_from_its_end_and_not_from_its_question(ledger):
    """A question of 61 minutes ago, whose answer has just ended."""
    _, ticket = admit(ledger, "s1", cost=4.0)
    add_row(ledger, "s1", "a", 4.0)
    rolling_caps.recorded_spend_committed(ticket)
    rolling_caps._SESSION_AGENT["s1"] = ("a", time.time() - 3660)
    assert request(ledger, "s2") == ("per_agent_cost_usd", 4.0)


def test_one_request_counts_once_from_its_admission_to_its_row(ledger):
    """The row, the session in memory and the projection all know it."""
    add_row(ledger, "s1", "A")  # As an older version or another program can write it.
    _, ticket = admit(ledger, "s1", cost=1.0)
    breach, _ = admit(ledger, "s1", cost=2.5)
    assert breach.used == 3.0  # 2 recorded, 1 still on its way.
    add_row(ledger, "s1", "a", 1.0)
    rolling_caps.recorded_spend_committed(ticket)
    breach, _ = admit(ledger, "s1", cost=2.5)
    assert (breach.used, spent("a", ledger)) == (3.0, 3.0)


@pytest.mark.parametrize("session", ["s1", ""])
def test_a_request_is_never_missing_while_its_row_is_written(ledger, session):
    """The row is there before its projection ends, so for a moment both can count."""
    _, ticket = admit(ledger, session)
    add_row(ledger, session, "a")
    breach, _ = admit(ledger, "s2", cost=3.5)
    assert breach.used >= 2.0
    rolling_caps.recorded_spend_committed(ticket)
    assert request(ledger, "s3") is None
    assert spent("a", ledger) == 4.0


def test_rows_without_an_agent_count_only_for_a_session_that_is_known(ledger):
    """Nobody can say whose they are. As before, a session brings its own to its agent."""
    for agent in ("", None):
        add_row(ledger, "s1", agent, 1.0)
        add_row(ledger, "never seen again", agent, 1.0)
        add_row(ledger, "", agent, 1.0)
    for other in ("b", b"b", 5):
        add_row(ledger, "s1", other, 8.0)  # The same session, but another agent.
    assert spent("a", ledger) == 0.0
    breach, _ = admit(ledger, "s1", cost=3.5)
    assert (breach.cap_dimension, breach.used) == ("per_agent_cost_usd", 2.0)
    forget()
    assert spent("a", ledger) == 0.0


def test_an_older_database_without_the_column_counts_known_sessions(tmp_monitor_db):
    for session in ("s1", "s2"):
        rolling_caps.record_session_agent(session, "a")
        insert_request(tmp_monitor_db, session, 2.0)
    assert spent("a", tmp_monitor_db) == 4.0


def test_a_question_about_the_limit_sees_what_the_admission_sees(ledger):
    """`[TPK: estimate]` and the second check of a changed request change nothing in memory."""
    for session in ("s1", ""):
        add_row(ledger, session, "a")
    check = dict(
        agent_id="a",
        projected_cost_usd=2.0,
        projected_input_tokens=1,
        projected_output_tokens=1,
        projected_cache_read_tokens=0,
        config=LIMIT,
        monitor_db_path=ledger,
    )
    for session in ("s1", "s2", ""):
        forget()
        preview = rolling_caps._preview_rolling_caps(session, **check)
        assert rolling_caps._SESSION_AGENT == {}
        assert preview is not None and preview == admit(ledger, session)[0]


def test_the_forecast_of_a_new_process_has_the_spending_of_the_agent(ledger):
    for seconds, session in enumerate(("s1", "s1", "earlier", "earlier")):
        add_row(ledger, session, "a", seconds_ago=seconds)  # 1100 tokens.
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute(
            "UPDATE requests SET status_code = 200, provider_usage_ref = 'answer-' || id, "
            "provider_usage_provider = 'anthropic', provider_usage_confidence = 'high', "
            "provider_usage_source = 'provider_usage_object', provider_input_tokens = 1000, "
            "provider_output_tokens = 100, provider_cache_read_tokens = 0, "
            "provider_cache_creation_tokens = 0"
        )
    only_tokens = SpendGuardConfig(  # The other limits need prices.
        rolling_caps_per_agent_max_cost_usd=0,
        rolling_caps_per_agent_max_tokens_total=4000,
        rolling_caps_per_agent_max_cache_read_tokens=0,
        rolling_caps_per_fleet_max_cost_usd=0,
        rolling_caps_per_fleet_max_tokens_total=0,
        rolling_caps_per_fleet_max_cache_read_tokens=0,
    )
    runway = _build_session_economics(
        "s1", monitor_db_path=ledger, spend_guard_config=only_tokens
    ).runway
    assert (runway.binding_constraint, runway.turns) == (BindingConstraint.ROLLING_CAP, 0)
