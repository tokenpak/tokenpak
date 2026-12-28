# SPDX-License-Identifier: Apache-2.0
"""Each hold, its approval, its one send and the recorded result, through a real proxy."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import (
    _isolated,  # noqa: F401
    _request,
    _Rig,
    rig,  # noqa: F401
)

pytestmark = pytest.mark.needs_proxy

SOFT = "tokenpak_spend_guard_blocked"
PAUSE = "tokenpak_reroute_recommended"


class _Link(NamedTuple):
    """One hold and all that it led to. The lists are empty while it waits."""

    hold: sqlite3.Row
    asked: list[sqlite3.Row]  # The audit rows that explain the hold.
    approved: list[sqlite3.Row]  # The audit rows of its release.
    reserved: list[sqlite3.Row]  # Found by the request id of the approval.
    results: list[sqlite3.Row]  # The usage rows, found by the reservation.


class _Trace:
    """A client that keeps its history. It asks until something is refused, and says yes."""

    def __init__(self, made: _Rig) -> None:
        self.rig = made
        self.history: list[dict[str, str]] = _request()["messages"][:-1]
        self.codes: list[int] = []
        self.approvals: dict[str, str] = {}  # The hold and the request id of its approval.

    def say(self, text: str) -> httpx.Response:
        messages = [*self.history, {"role": "user", "content": text}]
        answer = self.rig.post({**_request(), "messages": messages})
        self.codes.append(answer.status_code)
        return answer

    def ask(self, text: str) -> dict[str, Any]:
        error = self.say(text).json()["error"]
        self.history.append({"role": "user", "content": text})
        return error

    def approve(self, hold_id: str) -> httpx.Response:
        answer = self.say("yes")
        self.approvals[hold_id] = answer.headers["X-TokenPak-Request-Id"]
        if answer.status_code == 200:
            self.history.append(answer.json()["choices"][0]["message"])
        return answer

    @property
    def sent(self) -> list[str]:
        """The newest text of each request that the provider got."""
        return [json.loads(raw)["messages"][-1]["content"] for raw in self.rig.sent]

    def rows(self, file: str, sql: str, *values: Any) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.rig.dir / file)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(sql, values).fetchall()

    def links(self) -> list[_Link]:
        assert self.rig.proxy.monitor.flush(timeout=5)
        audit = "SELECT * FROM spend_guard_audit WHERE pending_id = ? AND event_type = ?"
        found = []
        for hold in self.rows("guard.db", "SELECT * FROM pending_requests ORDER BY rowid"):
            name = hold["pending_id"]
            reserved = self.rows(
                "guard.db",
                "SELECT * FROM budget_reservations WHERE request_id = ?",
                self.approvals.get(name, "none"),
            )
            results = [
                row
                for one in reserved
                for row in self.rows(
                    "monitor.db",
                    "SELECT * FROM requests WHERE guard_reservation_id = ?",
                    one["reservation_id"],
                )
            ]
            asked, approved = (
                self.rows("guard.db", audit, name, event) for event in ("block", "replay")
            )
            found.append(_Link(hold, asked, approved, reserved, results))
        return found


@pytest.fixture
def trace(rig, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    return lambda: _Trace(rig())


@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize("reroute", ["off", "advise"])
def test_each_question_is_held_and_each_yes_sends_it_once(
    trace, monkeypatch: pytest.MonkeyPatch, reservations: str, reroute: str
):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", reroute)
    t = trace()
    holds = []
    for question in ("Question 1", "Question 2"):
        error = t.ask(question)
        assert error["type"] == SOFT
        holds.append(error["pending_id"])
        assert t.approve(holds[-1]).status_code == 200
    holds.append(t.ask("Question 3")["pending_id"])
    assert t.codes == [402, 200, 402, 200, 402]
    assert t.sent == ["Question 1", "Question 2"]
    assert len(set(holds)) == 3
    status = dict(t.rows("guard.db", "SELECT pending_id, status FROM pending_requests"))
    assert status == dict(zip(holds, ["consumed", "consumed", "pending"], strict=True))
    audits = t.rows("guard.db", "SELECT event_type, pending_id FROM spend_guard_audit ORDER BY id")
    assert [tuple(row) for row in audits] == [
        ("block", holds[0]),
        ("replay", holds[0]),
        ("block", holds[1]),
        ("replay", holds[1]),
        ("block", holds[2]),
    ]


def test_an_enforced_pause_sends_nothing(trace):
    t = trace()
    for question in ("Question 1", "Question 2"):
        assert t.ask(question)["type"] == PAUSE
        assert t.say("yes").json()["error"]["type"] == PAUSE  # It answers no hold.
    assert t.ask("Question 3")["type"] == PAUSE
    assert t.codes == [402] * 5
    assert (t.sent, t.rig.holds, t.rig.audits) == ([], [], [])
    assert t.rig.rows("budget_reservations", "status") == []


def test_an_enforced_pause_of_a_held_request_sends_nothing(trace, monkeypatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    t = trace()
    held = t.ask("Question 1")["pending_id"]
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    for _ in range(4):
        error = t.approve(held).json()["error"]
        assert (error["type"], error["pending_id"]) == (PAUSE, held)
    assert (t.codes, t.sent) == ([402] * 5, [])
    (link,) = t.links()
    assert link.hold["status"] == "pending"
    assert (link.approved, link.reserved, link.results) == ([], [], [])


def test_the_records_link_each_hold_to_its_one_send_and_its_result(trace, monkeypatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    t = trace()
    for question in ("Question 1", "Question 2"):
        t.approve(t.ask(question)["pending_id"])
    waiting = t.ask("Question 3")["pending_id"]
    assert t.ask("Question 3")["pending_id"] == waiting  # A retry opens no other hold.

    first, second, third = links = t.links()
    for link in links:  # The cause of each hold is its own size.
        (asked,) = link.asked
        assert asked["reason"] == "projected_exceeds_context_window_percent"
        assert asked["projected_tokens"] == link.hold["projected_tokens"]
    sizes = [link.hold["projected_input_tokens"] for link in links]
    assert sizes == sorted(set(sizes))
    for link in (first, second):
        assert link.hold["status"] == "consumed"
        assert [len(part) for part in link[1:]] == [1, 1, 1, 1]
        (reserved,), (result,) = link.reserved, link.results
        assert link.asked[0]["ts"] <= link.approved[0]["ts"]
        assert reserved["status"] == "settled"
        assert reserved["reserved_input_tokens"] == link.hold["projected_input_tokens"]
        assert result["status_code"] == 200
        assert result["session_id"] == link.hold["session_id"]
        assert result["estimated_cost"] == pytest.approx(reserved["actual_cost_usd"])
    assert first.results[0]["id"] != second.results[0]["id"]
    assert (third.hold["pending_id"], third.hold["status"]) == (waiting, "pending")
    assert (third.approved, third.reserved, third.results) == ([], [], [])
    # Nothing was sent or recorded that belongs to no hold.
    assert len(t.sent) == len(t.rows("monitor.db", "SELECT id FROM requests")) == 2
    assert len(t.rows("guard.db", "SELECT 1 FROM budget_reservations")) == 2
