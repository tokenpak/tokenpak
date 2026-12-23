# SPDX-License-Identifier: Apache-2.0
"""An approved request that is refused before its send needs a new approval."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from typing import Any

import pytest

from tokenpak.proxy import circuit_breaker
from tokenpak.proxy import server as server_module
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard import rolling_caps
from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

from .test_reroute_limit_precedence import _isolated, _request, _Rig, rig  # noqa: F401

pytestmark = pytest.mark.needs_proxy

AGENT = {"X_TokenPak_Agent": "builder"}


@pytest.fixture(autouse=True)
def _soft_band(_isolated, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """Every request here is above the context question and needs an approval."""
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")


# Each refusal comes after the admission took the approval.


def _circuit(mp: pytest.MonkeyPatch) -> int:
    mp.setattr(circuit_breaker.CircuitBreakerRegistry, "allow_request", lambda *_a, **_k: False)
    return 503


def _rate_limit(mp: pytest.MonkeyPatch) -> int:
    registry = type(server_module.get_rate_limit_registry())
    mp.setattr(registry, "is_open", lambda *_a: True)
    return 503


def _no_slot(mp: pytest.MonkeyPatch) -> int:
    class Full:
        def acquire(self, timeout: float = 0) -> bool:
            return False

    mp.setattr(server_module, "_get_upstream_semaphore", lambda *_a: Full())
    return 503


def _durable_cap(mp: pytest.MonkeyPatch) -> int:
    mp.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    mp.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.01")
    return 402


def _busy_store(mp: pytest.MonkeyPatch) -> int:
    def locked(*_a: Any, **_k: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    mp.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    mp.setattr(ReservationStore, "reserve", locked)
    return 503


def _strict_validation(mp: pytest.MonkeyPatch) -> int:
    class Strict:
        mode = "strict"
        valid = False

        def validate_bytes(self, *_a: Any) -> Any:
            return self

        def to_error_response(self) -> dict[str, Any]:
            return {"error": {"type": "validation_error", "message": "Wrong field."}}

    mp.setattr("tokenpak.core.validation.request_validator.get_request_validator", Strict)
    return 400


def _no_credential(mp: pytest.MonkeyPatch) -> int:
    mp.setattr(server_module, "validate_auth", lambda _headers: (False, "No key."))
    return 401


_REFUSALS: dict[str, Callable[[pytest.MonkeyPatch], int]] = {
    "open_circuit": _circuit,
    "open_rate_limit_circuit": _rate_limit,
    "no_free_slot": _no_slot,
    "durable_cap": _durable_cap,
    "busy_store": _busy_store,
    "strict_validation": _strict_validation,
    "no_credential": _no_credential,
}


def _yes(r: _Rig, reply: str = "yes", last: str = "Go on.") -> dict[str, Any]:
    body = _request(last)
    assert r.post(body, **AGENT).status_code == 402
    body["messages"].append({"role": "user", "content": reply})
    return body


def _late_yes(r: _Rig, reply: str = "yes") -> dict[str, Any]:
    body = _yes(r, reply)
    with closing(sqlite3.connect(r.dir / "guard.db")) as conn:
        conn.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 5,))
        conn.commit()
    return body


_APPROVALS: dict[str, Callable[[_Rig], dict[str, Any]]] = {
    "one_time": lambda _r: _request("[TPK: allow=once] Go on."),
    "one_time_ceiling": lambda _r: _request("[TPK: bypass max=$1] Go on."),
    "held_yes": _yes,
    "held_yes_once": lambda r: _yes(r, "[TPK: allow=once] yes"),
    "expired_yes": _late_yes,
}


@pytest.mark.parametrize("refusal", sorted(_REFUSALS))
@pytest.mark.parametrize("approval", sorted(_APPROVALS))
def test_refused_request_needs_a_new_approval_and_says_so(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    approval: str,
    refusal: str,
):
    r = rig()
    body = _APPROVALS[approval](r)
    with monkeypatch.context() as mp:
        status = _REFUSALS[refusal](mp)
        resp = r.post(body, **AGENT)
        assert resp.status_code == status, resp.text[:300]
        error = resp.json()["error"]
        assert error["approval_used"] is True
        # One instruction only, also for a client that repeats a request by itself.
        assert error["message"].endswith("Send a new request and approve it again.")
        assert "retry" not in json.dumps(error).lower().replace("retryable", "")
        assert "retried" not in error["message"]
        assert error["retryable"] is False
        assert "Retry-After" not in resp.headers
        # Nothing of the request that was not sent stays reserved.
        assert rolling_caps._INFLIGHT == {}
        assert "active" not in r.rows("budget_reservations", "status")
    assert r.post(body, **AGENT).status_code == 402
    assert r.sent == []
    assert r.post(_yes(r, last="Go on with the next part."), **AGENT).status_code == 200
    assert len(r.sent) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Hello.",
        "[TPK: allow=once] Hello.",
        "[TPK: bypass] Hello.",
        "[TPK: max=$1] Hello.",
        "[TPK: allow=session max=$1] Go on.",
    ],
)
def test_refusal_that_used_no_single_approval_does_not_ask_for_one(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    text: str,
):
    """An ordinary request took none, and a grant with a balance is still active."""
    if "Hello." in text:
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    r = rig()
    with monkeypatch.context() as mp:
        _circuit(mp)
        resp = r.post(_request(text), **AGENT)
    assert resp.status_code == 503
    assert "approval" not in resp.text
    assert resp.headers["Retry-After"] == "30"
    assert r.post(_request(text), **AGENT).status_code == 200


@pytest.mark.parametrize("reply", ["yes", "go", "[TPK: allow=once] yes"])
@pytest.mark.parametrize("resent", ["same", "other_marker"])
@pytest.mark.parametrize("late", [False, True])
def test_used_approval_does_not_release_another_request(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
    resent: str,
    late: bool,
):
    """Request B waits for its own answer when the approval of A is sent again."""
    r = rig()
    first = _late_yes(r, reply) if late else _yes(r, reply)
    with monkeypatch.context() as mp:
        _circuit(mp)
        assert r.post(first, **AGENT).status_code == 503
    second = _request("Delete the old ledger.")
    held = r.post(second, **AGENT)
    assert held.status_code == 402
    if resent == "other_marker":  # A client can move its cache marker in the same message.
        text = first["messages"][-1]["content"]
        block = {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}
        first["messages"][-1]["content"] = [block]
    again = r.post(first, **AGENT)
    assert (again.status_code, again.json()) == (402, held.json())
    assert r.sent == []
    # A new "yes" to B is another message.
    second["messages"].append({"role": "user", "content": "yes"})
    assert r.post(second, **AGENT).status_code == 200
    assert b"Delete the old ledger." in r.sent[0]


@pytest.mark.parametrize("refusal", ["open_circuit", "no_free_slot"])
def test_used_hold_gives_no_retry_advice_beside_a_grant(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
):
    r = rig()
    reply = _yes(r, "[TPK: allow=session max=$1] yes")
    with monkeypatch.context() as mp:
        _REFUSALS[refusal](mp)
        resp = r.post(reply, **AGENT)
    error = resp.json()["error"]
    assert error["message"].endswith("Send that request itself again, not the approval.")
    assert "retried" not in error["message"] and "Retry shortly" not in error["message"]
    assert (error["retryable"], "Retry-After" in resp.headers) == (False, False)
    assert r.post(_request("Go on. "), **AGENT).status_code == 200
    assert len(r.sent) == 1


def test_prepared_copy_of_a_used_reply_releases_nothing(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    r = rig()
    body = _yes(r, "[TPK: allow=session max=$1] yes")
    headers = {
        "Authorization": "Bearer " + "sk-" + "test",
        "X-TokenPak-Session": "sess-limits",
        "X-TokenPak-Agent": "builder",
    }
    copy = guard.prepare_inbound(json.dumps(body).encode(), "gpt-4o", "sess-limits", headers)
    assert copy.context is not None and copy.context.scope_replay is not None
    with monkeypatch.context() as mp:
        _circuit(mp)
        assert r.post(body, **AGENT).status_code == 503
    outcome = guard.admit_final(copy.context, copy.context.forward_body, "gpt-4o")
    assert outcome.kind == "block"
    assert r.holds == ["consumed"]
