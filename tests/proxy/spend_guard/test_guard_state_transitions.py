# SPDX-License-Identifier: Apache-2.0
"""Parameterized Spend Guard state-transition & 8-invariant regression matrix.

Covers all 8 architectural invariants consolidated in
``tokenpak.proxy.tokenpak_guard._transition`` across:
  - default vs. wrapped ``evaluate``
  - standard (``reservations=0``) vs. durable (``reservations=1``) accounting
  - Chat Completions (``/v1/chat/completions``) vs. Responses (``/v1/responses``)
  - same-model vs. cross-model transitions
  - concurrent hold replacement, representation equivalence, surviving
    restrictions, and TRU-14 reply-boundary parity (R25-B1 / R25-B2).
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard._transition import (
    hold_ownership_transferred,
    non_bg_reply_offset,
    raw_reply_index,
    strip_superseded_history,
    void_approval,
)
from tokenpak.proxy.tokenpak_guard.contracts import PendingRequest, TIPDirective
from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore
from tokenpak.proxy.tokenpak_guard.rolling_caps import RollingCapsConfig

from .test_refused_approval import _no_slot
from .test_reroute_limit_precedence import (
    RESERVED,
    SOFT,
    _error,
    _isolated,  # noqa: F401
    _request,
    _Rig,
    _wrap_evaluate,
)
from .test_sgr05_followups import (
    _merged_blocks_request,
    _model_switch_hook,
    _responses_input_request,
)

pytestmark = pytest.mark.needs_proxy


@pytest.fixture
def rig(tmp_path: Path):
    made: list[_Rig] = []

    def make(hook: Callable[..., Any] | None = None) -> _Rig:
        made.append(_Rig(tmp_path, hook))
        return made[-1]

    try:
        yield make
    finally:
        for item in made:
            item.close()


def _pending_rows(r, model: str | None = None) -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        if model is not None:
            return db.execute(
                "SELECT pending_id, request_hash, status FROM pending_requests "
                "WHERE model = ? ORDER BY rowid",
                (model,),
            ).fetchall()
        return db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()


def _reply_msg(text: str, model: str = "gpt-4o") -> dict[str, Any]:
    return _request(messages=[{"role": "user", "content": text}], model=model)


def _wrap_copy_config(monkeypatch: pytest.MonkeyPatch) -> None:
    original = guard.evaluate

    def evaluate(*args, **kwargs):
        if kwargs.get("config") is not None:
            kwargs["config"] = replace(kwargs["config"])
        return original(*args, **kwargs)

    monkeypatch.setattr(guard, "evaluate", evaluate)


# ---------------------------------------------------------------------------
# Invariant 1 & 8: Ownership cannot silently transfer between holds
# (exact 4-variant replacement-survival defect + cross-model & default parity)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("answer", ["no", "[TPK: cancel]"], ids=["no", "cancel_directive"])
def test_replacement_survives_inbound_cancellation(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, answer: str
):
    """A merged cancel bound to hold A must never discard a concurrent same-model replacement B."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_copy_config(monkeypatch)

    model = "gpt-4o-mini"
    ready = []
    replaced = []

    def hook(body: bytes, *args: Any):
        if ready:
            ready.clear()
            cancelled = r.post(_reply_msg("no", model))
            new = r.post(_request("Replacement report.", model=model))
            replaced.append(
                (cancelled.status_code, new.status_code, new.json()["error"]["pending_id"])
            )
        return body, 100, 100, 0

    r = rig(hook)
    held = _request("First report.", model=model)
    first = _error(r.post(held))["pending_id"]
    merged = _merged_blocks_request(held["messages"][-1]["content"], answer, model=model)
    ready.append(True)
    r.post(merged)
    assert len(replaced) == 1 and replaced[0][:2] == (200, 402)
    second = replaced[0][2]
    assert first != second

    for attempt in range(2):
        if attempt:
            r.post(merged)
        assert not r.sent
        rows = {item[0]: item[2] for item in _pending_rows(r, model)}
        assert rows == {first: "discarded", second: "pending"}, (attempt, rows)

    # Positive control: a genuinely new standalone cancellation for B still cancels B.
    fresh_cancel = r.post(_reply_msg(answer, model))
    assert fresh_cancel.status_code == 200
    assert not r.sent
    rows_after = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows_after == {first: "discarded", second: "discarded"}


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("answer", ["no", "[TPK: cancel]"], ids=["no", "cancel_directive"])
@pytest.mark.parametrize("switched", [False, True], ids=["same_model", "cross_model"])
def test_inv1_settled_merged_cancel_retry_preserves_replacement_hold(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    wrapped: bool,
    answer: str,
    switched: bool,
):
    """Retrying a settled [A, no] or [A, [TPK: cancel]] never discards replacement hold B."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o")) if switched else rig()
    model_a = "gpt-4o-mini" if switched else "gpt-4o"

    req_a = _request("Original hold A.", model=model_a)
    pid_a = _error(r.post(req_a))["pending_id"]
    cancel_a = _merged_blocks_request(req_a["messages"][-1]["content"], answer, model=model_a)
    c_resp = r.post(cancel_a)
    assert c_resp.status_code == 200
    assert c_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    req_b = _request("Replacement hold B.", model="gpt-4o")
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    if switched:
        active["on"] = True
    retry = r.post(cancel_a)
    assert retry.status_code == 402
    assert r.sent == []
    assert _pending_rows(r) == [(pid_a, model_a, "discarded"), (pid_b, "gpt-4o", "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go"], ids=["yes", "allow_once"])
def test_inv1_concurrent_same_model_replacement_survives_inbound_approval(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, answer: str
):
    """A merged approval bound to hold A must never consume a concurrent same-model replacement B."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_copy_config(monkeypatch)

    model = "gpt-4o-mini"
    ready = []
    replaced = []

    def hook(body: bytes, *args: Any):
        if ready:
            ready.clear()
            cancelled = r.post(_reply_msg("no", model))
            new = r.post(_request("Replacement hold B.", model=model))
            replaced.append(
                (cancelled.status_code, new.status_code, new.json()["error"]["pending_id"])
            )
        return body, 100, 100, 0

    r = rig(hook)
    held = _request("First hold A.", model=model)
    first = _error(r.post(held))["pending_id"]
    merged = _merged_blocks_request(held["messages"][-1]["content"], answer, model=model)
    ready.append(True)
    resp = r.post(merged)
    assert resp.status_code == 402
    assert len(replaced) == 1 and replaced[0][:2] == (200, 402)
    second = replaced[0][2]
    assert first != second
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {first: "discarded", second: "pending"}


# ---------------------------------------------------------------------------
# Invariant 6: Expiry cannot restore previously displaced permission
# (TRU-14 R25-B1 raw-reply reroute authority + R25-B2 interior control cleanup)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ["chat", "responses"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_inv6_tru14_r25_b1_expired_hold_stripped_reply_cannot_bypass_reroute(
    rig, monkeypatch: pytest.MonkeyPatch, endpoint: str, wrapped: bool
):
    """Expired hold + interior [TPK: allow=once] + trailing [TPK: max=$1.00] never bypasses enforce."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    path = "/v1/responses" if endpoint == "responses" else "/v1/chat/completions"

    if endpoint == "responses":
        hist = _request("seed", model="gpt-4o")["messages"][:-1]
        resp_hist = [
            {
                "role": m["role"],
                "content": [
                    {
                        "type": "output_text" if m["role"] == "assistant" else "input_text",
                        "text": m["content"],
                    }
                ],
            }
            for m in hist
        ]
        lead = "[TPK: max=$0.01 reroute=skip] Q"
        first_req = {
            "model": "gpt-4o",
            "max_output_tokens": 1000,
            "input": [
                *resp_hist,
                {"role": "user", "content": [{"type": "input_text", "text": lead}]},
            ],
        }
    else:
        first_req = _request("[TPK: max=$0.01 reroute=skip] Q", model="gpt-4o")
        lead = first_req["messages"][-1]["content"]

    first_resp = r.post(first_req, path=path)
    assert first_resp.status_code == 402
    pid = _error(first_resp)["pending_id"]

    # Expire the hold in SQLite and raise context threshold so only reroute enforce pauses.
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 10, pid),
        )
        db.commit()
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "90")

    if endpoint == "responses":
        merged = {
            "model": "gpt-4o",
            "max_output_tokens": 1000,
            "input": [
                *resp_hist,
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": lead},
                        {"type": "input_text", "text": "[TPK: allow=once] yes"},
                        {"type": "input_text", "text": "[TPK: max=$1.00]"},
                    ],
                },
            ],
        }
    else:
        merged = _request(model="gpt-4o")
        merged["messages"][-1]["content"] = [
            {"type": "text", "text": lead},
            {"type": "text", "text": "[TPK: allow=once] yes"},
            {"type": "text", "text": "[TPK: max=$1.00]"},
        ]

    resp = r.post(merged, path=path)
    assert resp.status_code == 402
    assert _error(resp)["type"] == "tokenpak_reroute_recommended"
    assert resp.headers.get("X-TokenPak-Reroute-Bypassed") != "true"
    assert r.sent == []


@pytest.mark.parametrize("endpoint", ["chat", "responses"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_inv6_tru14_r25_b2_expired_hold_strips_interior_approval_before_upstream(
    rig, monkeypatch: pytest.MonkeyPatch, endpoint: str, wrapped: bool
):
    """Expired hold + interior [TPK: allow=once] yes + trailing 'next' never leaks [TPK:] upstream."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    path = "/v1/responses" if endpoint == "responses" else "/v1/chat/completions"

    if endpoint == "responses":
        pad = "Context filler paragraph for interior control cleanup parity. " * 900
        lead = f"[TPK: max=$0.01] {pad} Q"
        first_req = _responses_input_request(lead, model="gpt-4o")
    else:
        first_req = _request("[TPK: max=$0.01] Q", model="gpt-4o")
        lead = first_req["messages"][-1]["content"]

    first_resp = r.post(first_req, path=path)
    assert first_resp.status_code == 402
    pid = _error(first_resp)["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 10, pid),
        )
        db.commit()

    if endpoint == "responses":
        merged = _responses_input_request(
            lead,
            "[TPK: allow=once] yes",
            "next",
            model="gpt-4o",
        )
    else:
        merged = _request(model="gpt-4o")
        merged["messages"][-1]["content"] = [
            {"type": "text", "text": lead},
            {"type": "text", "text": "[TPK: allow=once] yes"},
            {"type": "text", "text": "next"},
        ]

    # Set high enough threshold / ceiling so if allowed or held+replayed, upstream has zero [TPK:].
    resp = r.post(merged, path=path)
    if resp.status_code == 200:
        assert len(r.sent) == 1
        assert b"[TPK:" not in r.sent[0]
    else:
        assert resp.status_code == 402
        assert r.sent == []
        # Even if approved afterward, the stored hold bytes must contain zero [TPK:] tokens.
        approve = (
            _responses_input_request("yes", model="gpt-4o")
            if endpoint == "responses"
            else _request("yes", model="gpt-4o")
        )
        ok = r.post(approve, path=path)
        assert ok.status_code == 200
        assert len(r.sent) == 1
        assert b"[TPK:" not in r.sent[0]


# ---------------------------------------------------------------------------
# Integration boundary parity checks (mirroring participation_boundary.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["preview", "after", "competing"])
@pytest.mark.parametrize("tagged", [False, True])
def test_boundary_same_hold_across_refusal_and_explicit_retry(
    rig, monkeypatch: pytest.MonkeyPatch, phase: str, tagged: bool
):
    """Refusal preview preserves hold; post-consumption fault marks approval_used cleanly."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_copy_config(monkeypatch)

    r = rig()
    headers = {"X_TokenPak_Agent": "test-stage"} if tagged else {}
    original = _request("Keep this exact synthetic report.", model="gpt-4o")
    assert _error(r.post(original, **headers))["type"] == SOFT
    prior = _pending_rows(r, "gpt-4o")
    assert len(prior) == 1 and prior[0][-1] == "pending"

    answer = _reply_msg("yes")
    if phase == "competing":
        answer["messages"] = [*original["messages"], *answer["messages"]]
    with monkeypatch.context() as mp:
        if phase != "preview":
            _no_slot(mp)
        else:
            mp.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.01")
        denied = r.post(answer, **headers)
        error = denied.json()["error"]
        assert r.sent == []
        if phase == "preview":
            assert denied.status_code == 402 and error["type"] == RESERVED
            assert not error.get("approval_used")
            assert _pending_rows(r, "gpt-4o") == prior
        else:
            assert denied.status_code == 503 and error["approval_used"] is True
            assert _pending_rows(r, "gpt-4o") == [(*prior[0][:2], "consumed")]

    assert "active" not in r.rows("budget_reservations", "status")
    if phase == "competing":
        new_hold = r.post(_request("A distinct protected action.", model="gpt-4o"), **headers)
        assert new_hold.status_code == 402

    again = r.post(answer, **headers)
    if phase == "preview":
        assert again.status_code == 200 and len(r.sent) == 1
        assert b"Keep this exact synthetic report." in r.sent[0]
        assert _pending_rows(r, "gpt-4o") == [(*prior[0][:2], "consumed")]
    elif phase == "competing":
        assert not r.sent and again.status_code == 402 and again.json() == new_hold.json()
    else:
        assert _pending_rows(r, "gpt-4o") == [(*prior[0][:2], "consumed")]
        assert not r.rows("context_approvals", "remaining_cost")
        assert again.status_code == 200 and len(r.sent) == 1
        assert json.loads(r.sent[0]) == answer


@pytest.mark.parametrize("mode", ["fresh", "replay"])
def test_boundary_rolling_limit_refusal_identifies_actual_gate(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str
):
    """Durable rolling-cap refusal reports reservation_block without mutating holds or grants."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_copy_config(monkeypatch)

    r = rig()
    headers = {"X_TokenPak_Agent": "qa-limit"}
    if mode == "replay":
        assert _error(r.post(_request("Held.", model="gpt-4o"), **headers))["type"] == SOFT
    before = _pending_rows(r, "gpt-4o") if mode == "replay" else []

    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "100000")
    store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
    ref, breach = store.reserve(
        session_id="synthetic-other-session",
        agent_id="qa-limit",
        owner_instance_id=r.proxy._guard_snapshot_owner_id,
        request_id="other",
        projection=Projection(
            cost_usd=0.01, input_tokens=99000, output_tokens=0, cache_read_tokens=0
        ),
        caps=RollingCapsConfig(
            enabled=True, window_seconds=3600, per_agent_max_tokens_total=100000
        ),
        ttl_seconds=300,
    )
    assert ref is not None and breach is None

    body = _reply_msg("yes") if mode == "replay" else _request("[TPK: allow=session] New.")
    response = r.post(body, **headers)
    assert response.status_code == 402 and not r.sent
    assert _error(response)["type"] == RESERVED
    assert "reservation_block" in r.audits
    assert not _error(response).get("approval_used")
    assert r.holds == [row[2] for row in before]
    if before:
        assert _pending_rows(r, "gpt-4o") == before
    assert not r.rows("context_approvals", "remaining_cost")
    assert r.rows("budget_reservations", "status") == ["active"]


@pytest.mark.parametrize("transition", ["expiry", "cancel"])
@pytest.mark.parametrize("lead", ["allow=session", "cancel"])
def test_boundary_revalidate_inbound_identity_across_switch(
    rig, monkeypatch: pytest.MonkeyPatch, transition: str, lead: str
):
    """Expiry or cancellation during a model-switching hook preserves target hold across retries."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_copy_config(monkeypatch)

    active = []
    changed = []

    def hook(body: bytes, *args: Any):
        if not active:
            return body, 100, 100, 0
        active.clear()
        if transition == "expiry":
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                result = db.execute(
                    "UPDATE pending_requests SET expires_at = ? "
                    "WHERE model = ? AND status = 'pending'",
                    (time.time() - 1, "gpt-4o-mini"),
                )
                db.commit()
                changed.append(result.rowcount == 1)
        else:
            changed.append(r.post(_reply_msg("no", "gpt-4o-mini")).status_code == 200)
        data = json.loads(body)
        data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    mini = _request("Repeated wording.", model="gpt-4o-mini")
    other = _request("Repeated wording.", model="gpt-4o")
    for req in (mini, other):
        assert _error(r.post(req))["type"] == SOFT
    target = _pending_rows(r, "gpt-4o")
    assert len(target) == 1 and target[0][2] == "pending"

    active.append(1)
    merged = _merged_blocks_request(
        f"[TPK: {lead}] " + mini["messages"][-1]["content"],
        "Please explain the difference.",
        model="gpt-4o-mini",
    )
    response = r.post(merged)
    assert changed == [True]
    assert not r.sent and response.status_code == 402
    for attempt in range(2):
        if attempt:
            response = r.post(merged)
        assert not r.sent and response.status_code == 402
        assert _pending_rows(r, "gpt-4o") == target
        assert not r.rows("context_approvals", "remaining_cost")


# ---------------------------------------------------------------------------
# Direct unit checks on the consolidated _transition contract (Invariants 1–6)
# ---------------------------------------------------------------------------


def test_transition_contract_invariants_unit():
    """Verify _transition primitives directly for ownership, media offsets, ceilings, and sweep."""
    # Invariant 1: hold_ownership_transferred enforces hold-ID identity on same & cross model.
    hold_a = PendingRequest(
        pending_id="tpg_a",
        session_id="s",
        created_at=1.0,
        expires_at=999.0,
        request_hash="ha",
        provider="openai",
        model="gpt-4o-mini",
        projected_tokens=100,
        projected_cost_usd=0.01,
        raw_request_blob=b"{}",
        raw_request_headers={},
        target_url="",
        status="pending",
    )
    hold_b = replace(hold_a, pending_id="tpg_b", request_hash="hb")
    hold_a_discarded = replace(hold_a, status="discarded")
    assert not hold_ownership_transferred(hold_a, hold_a, "gpt-4o-mini")
    assert hold_ownership_transferred(hold_a, hold_b, "gpt-4o-mini")
    assert hold_ownership_transferred(hold_a, hold_a, "gpt-4o")
    assert hold_ownership_transferred(hold_a_discarded, None, "gpt-4o-mini")

    # Invariant 2: non-background block offset counts image blocks and skips reminders.
    img = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
    body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>date</system-reminder>"},
                        img,
                        {"type": "text", "text": "yes"},
                    ],
                }
            ],
        }
    ).encode()
    assert non_bg_reply_offset(body, 2) == 1
    assert raw_reply_index(body, 1) == 2

    # Invariant 4: void_approval strips approval rights while keeping unspent ceilings & estimate.
    combined = TIPDirective(
        raw="[TPK: allow=session max=1k_tokens estimate=on]",
        allow_scope="session",
        max_tokens=1000,
        estimate_only=True,
    )
    cancelled = void_approval(combined, keep_ceilings=True)
    assert cancelled is not None
    assert cancelled.allow_scope is None
    assert cancelled.limit_only is True
    assert cancelled.max_tokens == 1000
    assert cancelled.estimate_only is True

    lead_cap = TIPDirective(raw="[TPK: max=500]", max_tokens=500, limit_only=True)
    consumed = void_approval(combined, keep_ceilings=False, surviving=lead_cap)
    assert consumed is not None
    assert consumed.allow_scope is None
    assert consumed.max_tokens == 500
    assert consumed.estimate_only is True

    # Invariant 5 & 6: strip_superseded_history removes all historical/interior directives.
    hist_body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[TPK: max=$0.01] Q"},
                        {"type": "text", "text": "[TPK: allow=once] yes"},
                        {"type": "text", "text": "[TPK: cancel]"},
                        {"type": "text", "text": "next"},
                    ],
                }
            ],
        }
    ).encode()
    cleaned, removed = strip_superseded_history(hist_body, 1)
    assert cleaned is not None and b"[TPK:" not in cleaned
    assert [slot for slot, _ in removed] == [0, 1, 2]


# ---------------------------------------------------------------------------
# Invariants 2, 3, 4, 5 matrix across endpoint, evaluator, and reservations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ["chat", "responses"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_inv2_inv3_inv4_inv5_matrix_representation_and_surviving_ceilings(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    wrapped: bool,
    reservations: str,
):
    """Matrix verifying switched approval isolation and surviving cancel ceilings across APIs."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    path = "/v1/responses" if endpoint == "responses" else "/v1/chat/completions"

    pad = "Context filler paragraph for transition matrix test. " * 900
    if endpoint == "responses":
        req_a = _responses_input_request(f"{pad} Matrix A.", model="gpt-4o-mini")
        cancel_a = _responses_input_request(
            f"{pad} Matrix A.",
            "[TPK: allow=session max=1k_tokens] no",
            model="gpt-4o-mini",
        )
        appended = _responses_input_request(
            f"{pad} Matrix A.",
            "[TPK: allow=session max=1k_tokens] no",
            "Translate.",
            model="gpt-4o-mini",
        )
    else:
        req_a = _request("Matrix A.", model="gpt-4o-mini")
        lead = req_a["messages"][-1]["content"]
        cancel_a = _merged_blocks_request(
            lead, "[TPK: allow=session max=1k_tokens] no", model="gpt-4o-mini"
        )
        appended = _request(model="gpt-4o-mini")
        appended["messages"][-1]["content"] = [
            {"type": "text", "text": lead},
            {"type": "text", "text": "[TPK: allow=session max=1k_tokens] no"},
            {"type": "text", "text": "Translate."},
        ]

    assert _error(r.post(req_a, path=path))["type"] == SOFT
    c_resp = r.post(cancel_a, path=path)
    assert c_resp.status_code == 200
    assert c_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    # Switch model and raise context threshold to 50% so only the surviving 1k ceiling blocks.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    active["on"] = True
    appended_resp = r.post(appended, path=path)
    assert appended_resp.status_code == 402
    assert _error(appended_resp)["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    assert not r.rows("context_approvals", "remaining_cost")


# ---------------------------------------------------------------------------
# DR-2 Round 23 + Modality-Aware Identity + Estimate-Only Immutability
# ---------------------------------------------------------------------------


def _table_snapshot(db_path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Capture exact rows of all durable guard state tables (excluding audit log)."""
    tables = ("pending_requests", "expired_approval_uses", "context_approvals")
    snap: dict[str, list[tuple[Any, ...]]] = {}
    with closing(sqlite3.connect(db_path)) as db:
        existing = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in tables:
            if table in existing:
                snap[table] = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            else:
                snap[table] = []
    return snap


def _png_block(tag: str, *, format: str = "chat") -> dict[str, Any]:
    """Build a synthetic image content block distinct per ``tag``."""
    import base64

    from .media_fixtures import synthetic_image

    raw = bytearray(base64.b64decode(synthetic_image("png", 1024, 1024, 4096)))
    marker = tag.encode("utf-8")[:32]
    raw[-len(marker) :] = marker
    b64 = base64.b64encode(bytes(raw)).decode("ascii")
    if format == "responses":
        return {"type": "input_image", "image_url": f"data:image/png;base64,{b64}"}
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64},
    }


def _doc_block(filename: str, payload: str) -> dict[str, Any]:
    import base64

    return {
        "type": "document",
        "title": filename,
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(
                f"%PDF-1.4\n1 0 obj << /Type /Pages /Count 2 >> % {payload}\n%%EOF".encode()
            ).decode("ascii"),
        },
    }


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "reply_kind",
    ["yes_split", "allow_once_split", "no_merged", "cancel_merged"],
)
def test_dr2_r23_p1_expired_hold_ownership_never_transfers_to_replacement(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, reply_kind: str
):
    """P1-1: Expired hold ownership must never transfer to a concurrent replacement B."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    _wrap_evaluate(monkeypatch)

    model = "gpt-4o-mini"
    ready: list[bool] = []
    replaced: list[tuple[int, int, str]] = []

    def hook(body: bytes, *args: Any):
        if ready:
            ready.clear()
            c_resp = r.post(_reply_msg("no", model))
            b_resp = r.post(_request("Replacement report B.", model=model))
            replaced.append((c_resp.status_code, b_resp.status_code, _error(b_resp)["pending_id"]))
        return body, 100, 100, 0

    r = rig(hook)
    held_a = _request("Expired report A.", model=model)
    first = _error(r.post(held_a))["pending_id"]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, first),
        )
        db.commit()

    if reply_kind == "yes_split":
        reply_req = _reply_msg("yes", model)
    elif reply_kind == "allow_once_split":
        reply_req = _reply_msg("[TPK: allow=once] go", model)
    elif reply_kind == "no_merged":
        reply_req = _merged_blocks_request(held_a["messages"][-1]["content"], "no", model=model)
    else:
        reply_req = _merged_blocks_request(
            held_a["messages"][-1]["content"], "[TPK: cancel]", model=model
        )

    ready.append(True)
    resp = r.post(reply_req)
    assert len(replaced) == 1 and replaced[0][:2] == (200, 402)
    second = replaced[0][2]
    assert second != first
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {first: "discarded", second: "pending"}, (reply_kind, rows)
    if reply_kind in ("yes_split", "allow_once_split"):
        assert resp.status_code == 402


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "case_kind",
    [
        "different_image_only",
        "same_text_different_attachment",
        "ordered_multimodal_parts",
        "changed_artifact_revision",
        "text_only_vs_text_plus_media",
    ],
)
def test_dr2_r23_p2_modality_aware_identity_isolates_settled_approvals(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    reservations: str,
    case_kind: str,
):
    """P1-2 + Modality-aware identity: settled multimodal approval never releases distinct hold."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "claude-opus-5-5"
    img_a = _png_block("image-alpha")
    img_b = _png_block("image-beta")
    doc_v1 = _doc_block("quarterly.pdf", "rev-1-initial")
    doc_v2 = _doc_block("quarterly.pdf", "rev-2-updated")
    pad = "Background context text for modality hold test. " * 2600
    prefix_msgs: list[dict[str, Any]] = [
        {"role": "user", "content": pad},
        {"role": "assistant", "content": "ok"},
    ]

    if case_kind == "different_image_only":
        blocks_a: list[Any] = [img_a]
        blocks_b: list[Any] = [img_b]
    elif case_kind == "same_text_different_attachment":
        blocks_a = [{"type": "text", "text": "Inspect this file."}, img_a]
        blocks_b = [{"type": "text", "text": "Inspect this file."}, img_b]
    elif case_kind == "ordered_multimodal_parts":
        blocks_a = [img_a, img_b]
        blocks_b = [img_b, img_a]
    elif case_kind == "changed_artifact_revision":
        blocks_a = [doc_v1]
        blocks_b = [doc_v2]
    else:
        blocks_a = [{"type": "text", "text": "Summarize this."}]
        blocks_b = [{"type": "text", "text": "Summarize this."}, img_a]

    req_a = {
        "model": model,
        "max_tokens": 16,
        "messages": [*prefix_msgs, {"role": "user", "content": blocks_a}],
    }
    err_a = _error(r.post(req_a))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    # Approve hold A using merged representation.
    approve_a_merged = {
        "model": model,
        "max_tokens": 16,
        "messages": [
            *prefix_msgs,
            {"role": "user", "content": [*blocks_a, {"type": "text", "text": "yes"}]},
        ],
    }
    ok_a = r.post(approve_a_merged)
    assert ok_a.status_code == 200
    assert len(r.sent) == 1

    # Hold distinct multimodal request B.
    req_b = {
        "model": model,
        "max_tokens": 16,
        "messages": [*prefix_msgs, {"role": "user", "content": blocks_b}],
    }
    err_b = _error(r.post(req_b))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]
    assert pid_b != pid_a

    # Retry A's approval in split two-user-message representation -> MUST NOT release B!
    r.sent.clear()
    retry_a_split = {
        "model": model,
        "max_tokens": 16,
        "messages": [
            *prefix_msgs,
            {"role": "user", "content": blocks_a},
            {"role": "user", "content": "yes"},
        ],
    }
    retry_resp = r.post(retry_a_split)
    assert retry_resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "consumed", pid_b: "pending"}


def test_modality_turn_identity_unit_all_six_cases():
    """Unit check for all six modality-aware identity requirements (a)-(f)."""
    from tokenpak.proxy.tokenpak_guard._transition import modality_turn_identity

    img_a = _png_block("unit-a")
    img_b = _png_block("unit-b")
    img_a_cached = {**img_a, "cache_control": {"type": "ephemeral"}}
    doc_v1 = _doc_block("spec.pdf", "revision-1")
    doc_v2 = _doc_block("spec.pdf", "revision-2")
    audio_a = {"type": "input_audio", "input_audio": {"data": "QUFB", "format": "wav"}}
    tool_a = {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a.py"}}
    reminder = {"type": "text", "text": "<system-reminder>bg</system-reminder>"}

    def w(msgs: list[dict[str, Any]], field: str = "messages") -> bytes:
        return json.dumps({"model": "gpt-4o", field: msgs}).encode()

    # (a) Different image-only inputs
    assert modality_turn_identity(w([{"role": "user", "content": [img_a]}])) != (
        modality_turn_identity(w([{"role": "user", "content": [img_b]}]))
    )
    # (b) Identical text with different attachments
    assert modality_turn_identity(
        w([{"role": "user", "content": [{"type": "text", "text": "Inspect"}, img_a]}])
    ) != modality_turn_identity(
        w([{"role": "user", "content": [{"type": "text", "text": "Inspect"}, img_b]}])
    )
    # (c) Ordered multimodal content parts (order is material)
    assert modality_turn_identity(w([{"role": "user", "content": [img_a, img_b]}])) != (
        modality_turn_identity(w([{"role": "user", "content": [img_b, img_a]}]))
    )
    assert modality_turn_identity(
        w([{"role": "user", "content": [{"type": "text", "text": "Q"}, img_a]}])
    ) != modality_turn_identity(
        w([{"role": "user", "content": [img_a, {"type": "text", "text": "Q"}]}])
    )
    # (d) Changed artifact revisions (same filename & media_type, changed content)
    assert modality_turn_identity(w([{"role": "user", "content": [doc_v1]}])) != (
        modality_turn_identity(w([{"role": "user", "content": [doc_v2]}]))
    )
    # (e) Equivalent representations (merged vs split, cache_control, reminder, input_text)
    merged = w([{"role": "user", "content": [img_a, {"type": "text", "text": "yes"}]}])
    split_str = w([{"role": "user", "content": [img_a]}, {"role": "user", "content": "yes"}])
    split_blk = w(
        [
            {"role": "user", "content": [reminder, img_a_cached]},
            {"role": "user", "content": [{"type": "input_text", "text": "yes\n"}]},
        ],
        field="input",
    )
    assert modality_turn_identity(merged) == modality_turn_identity(split_str)
    assert modality_turn_identity(merged) == modality_turn_identity(split_blk)
    # (f) Distinct requests with superficially identical text
    text_only = modality_turn_identity(w([{"role": "user", "content": "Explain."}]))
    for extra in (img_a, doc_v1, audio_a, tool_a):
        with_part = modality_turn_identity(
            w([{"role": "user", "content": [{"type": "text", "text": "Explain."}, extra]}])
        )
        assert with_part != text_only


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r23_p3_split_retry_preserves_unspent_ceiling_and_strips_lead_directive(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-3: Splitting a settled merged reply into two user messages keeps the ceiling & strips [TPK:]."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    lead_req = _request("[TPK: max=1k_tokens] Shared report.", model=model)
    err = _error(r.post(lead_req))
    assert err["type"] == SOFT
    assert err["reason"] == "projected_exceeds_tip_ceiling"

    lead_text = lead_req["messages"][-1]["content"]
    merged_ok = _merged_blocks_request(lead_text, "[TPK: allow=once] go", model=model)
    resp_ok = r.post(merged_ok)
    assert resp_ok.status_code == 200
    assert len(r.sent) == 1

    # Retry using two consecutive user messages instead of merged blocks.
    r.sent.clear()
    split_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *lead_req["messages"],
            {"role": "user", "content": "[TPK: allow=once] go"},
        ],
    }
    resp_split = r.post(split_retry)
    err_split = _error(resp_split)
    assert resp_split.status_code == 402
    assert err_split["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    # Verify stored hold blob contains zero [TPK: directives.
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    store = PendingStore(str(r.dir / "guard.db"))
    latest = store.get_by_id(err_split["pending_id"])
    assert latest is not None and b"[TPK:" not in latest.raw_request_blob

    # Also verify split-approve -> split-retry symmetry on a fresh ceiling hold.
    assert r.post(_reply_msg("no", model)).status_code == 200
    r.sent.clear()
    lead_req2 = _request("[TPK: max=1k_tokens] Second shared report.", model=model)
    assert _error(r.post(lead_req2))["reason"] == "projected_exceeds_tip_ceiling"
    split_approve = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *lead_req2["messages"],
            {"role": "user", "content": "[TPK: allow=once] proceed"},
        ],
    }
    assert r.post(split_approve).status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()
    split_retry2 = r.post(split_approve)
    assert split_retry2.status_code == 402
    assert _error(split_retry2)["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("switched", [False, True], ids=["same_model", "model_switch"])
def test_dr2_r23_p4_expired_reroute_skip_cannot_bypass_enforce_same_or_switched(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, switched: bool
):
    """P1-4: Expired [TPK: reroute=skip] Q followed by 'next' must pause in all 4 cells."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_REROUTE_MIN_HISTORY_TOKENS", "100")
    monkeypatch.setenv("TOKENPAK_REROUTE_MIN_SAVINGS_USD", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MIN_SAVINGS_PCT", "1")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o") if switched else None)

    hold_model = "gpt-4o"
    send_model = "gpt-4o-mini" if switched else "gpt-4o"

    # Build a multi-turn request large enough to trigger both spend guard hold & reroute enforce.
    first_req = _request("[TPK: reroute=skip] Original question Q.", model=hold_model)
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    hold_pid = first_err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, hold_pid),
        )
        db.commit()

    active["on"] = switched
    follow = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "next",
        model=send_model,
    )
    resp = r.post(follow)
    assert resp.status_code == 402
    assert _error(resp)["type"] == "tokenpak_reroute_recommended"
    assert resp.headers.get("X-TokenPak-Reroute-Bypassed") != "true"
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("answer", ["no", "[TPK: cancel]"], ids=["no", "cancel_directive"])
def test_dr2_r23_p5_split_two_message_cancel_retry_preserves_replacement_hold(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    reservations: str,
    answer: str,
):
    """P2-1: Retrying a settled two-message cancellation [A], [no/cancel] never discards B."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Hold A report.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    split_cancel_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": answer}],
    }
    c_resp = r.post(split_cancel_a)
    assert c_resp.status_code == 200
    assert c_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    req_b = _request("Hold B report.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    # Retry settled split cancellation of A -> must NOT discard B!
    retry = r.post(split_cancel_a)
    assert retry.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}

    # Positive control: fresh standalone cancellation still cancels B cleanly.
    fresh = r.post(_reply_msg(answer, model))
    assert fresh.status_code == 200
    assert fresh.headers.get("X-TokenPak-Guard") == "cancel"
    rows_after = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows_after == {pid_a: "discarded", pid_b: "discarded"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("tail_directive", ["[TPK: max=$1.00]", "[TPK: reason=review]"])
def test_dr2_r23_p6_directive_only_tail_strips_interior_control(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, tail_directive: str
):
    """P2-2: Directive-only tail must not prevent interior [TPK: allow=once] cleanup."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    first_req = _request("Question Q.", model=model)
    pid = _error(r.post(first_req))["pending_id"]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    # Raise threshold for reason=review so we also observe forwarded bytes cleanly.
    if tail_directive == "[TPK: reason=review]":
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")

    lead_text = first_req["messages"][-1]["content"]
    req = _request(model=model)
    req["messages"][-1]["content"] = [
        {"type": "text", "text": lead_text},
        {"type": "text", "text": "[TPK: allow=once] yes"},
        {"type": "text", "text": tail_directive},
    ]
    resp = r.post(req)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r23_p7_default_cross_model_expired_hold_strips_interior_approval(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P2-3: Cross-model resolution on an expired hold sweeps interior directives."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    hold_req = _request("Cross-model Q.", model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    active["on"] = True
    lead_text = hold_req["messages"][-1]["content"]
    switched_req = _request(model="gpt-4o-mini")
    switched_req["messages"][-1]["content"] = [
        {"type": "text", "text": lead_text},
        {"type": "text", "text": "[TPK: allow=once] yes"},
        {"type": "text", "text": "next"},
    ]
    resp = r.post(switched_req)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "scenario",
    ["active_hold", "expired_hold", "settled_superseded", "switched_expired_hold"],
)
def test_estimate_only_immutability_zero_durable_writes_and_post_estimate_enforcement(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    reservations: str,
    scenario: str,
):
    """Estimate-only calls must perform ZERO durable writes to guard state tables."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    switched = scenario == "switched_expired_hold"
    r = rig(_model_switch_hook(active, target_model="gpt-4o") if switched else None)
    hold_model = "gpt-4o-mini" if switched else "gpt-4o"
    base_req = _request("Estimate immutability report.", model=hold_model)
    first_err = _error(r.post(base_req))
    assert first_err["type"] == SOFT
    pid = first_err["pending_id"]
    plain_lead = base_req["messages"][-1]["content"]
    directed_lead = f"[TPK: allow=session max=1k_tokens] {plain_lead}"

    if switched:
        # Also create an unrelated active hold on gpt-4o before expiring mini so
        # mini remains expired (not discarded) when the switched estimate arrives.
        other_err = _error(r.post(_request("Unrelated GPT-4o report.", model="gpt-4o")))
        assert other_err["type"] == SOFT

    if scenario in ("expired_hold", "switched_expired_hold"):
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 60, pid),
            )
            db.commit()
    elif scenario == "settled_superseded":
        # Settle hold A with a merged cancel so supersession state exists before estimate.
        c_resp = r.post(_merged_blocks_request(directed_lead, "no", model=hold_model))
        assert c_resp.status_code == 200
        assert c_resp.headers.get("X-TokenPak-Guard") == "cancel"

    if switched:
        active["on"] = True

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    est_req = _merged_blocks_request(
        directed_lead,
        "[TPK: estimate=on max=900k_tokens]",
        model=hold_model,
    )
    est_resp = r.post(est_req)
    assert est_resp.status_code == 200
    assert est_resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert "estimate" in r.audits

    after = _table_snapshot(db_path)
    assert after == before, f"estimate-only mutated durable tables in scenario={scenario}"

    # Verify post-estimate enforcement: a subsequent real request still enforces restrictions
    # and never revives superseded permissions.
    if scenario == "settled_superseded":
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
        real_follow = _request(model=hold_model)
        real_follow["messages"][-1]["content"] = [
            {"type": "text", "text": directed_lead},
            {"type": "text", "text": "no"},
            {"type": "text", "text": "Translate next."},
        ]
        follow_resp = r.post(real_follow)
        assert follow_resp.status_code == 402
        assert _error(follow_resp)["reason"] == "projected_exceeds_tip_ceiling"
        assert r.sent == []
        assert not r.rows("context_approvals", "remaining_cost")


# ---------------------------------------------------------------------------
# DR-2 Round 24 regressions:
#   P1-1: legacy text-based _reply_to ownership records preserved after upgrade
#   P1-2: [TPK: estimate=on] no stays read-only estimate (no implicit cancel)
#   P1-3: historical estimate recovery has no 32-hold cutoff (35+ newer holds)
#   P1-4: mixed split/merged retry enforces ceiling & strips earlier directives
#   P1-5: split cancellation carrying a ceiling enforces it on appended turn
#   P1-6: expired hold's first split continuation after estimate keeps ceiling
#   P1-7: trailing [TPK: estimate=on] inside split retry stays local estimate
#   P2-1: prefix lookup filters by persisted offsets & avoids O(N) media hashing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r24_p1_upgrade_compat_legacy_reply_to_blocks_replacement(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-1: Pre-upgrade text-only _reply_to ownership rows still isolate replacement hold B."""
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Legacy upgraded hold A.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    split_yes_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    # Simulate a pre-upgrade settlement that wrote ONLY legacy text-based _reply_to keys.
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None
    raw_reply = json.dumps(split_yes_a).encode()
    legacy_reply = f"reply:{approval_turn(raw_reply, 0)}"
    legacy_pair = (legacy_reply, f"{legacy_reply}:{approval_turn(hold_a.raw_request_blob)}")
    approvals = ContextApprovals(store.path)
    assert approvals.consume_held(
        scope_key(hold_a.session_id, model, {}),
        "",
        pid_a,
        session_scope_key=scope_key(hold_a.session_id, "", {}),
        answer=legacy_pair,
    )

    # Create unrelated replacement hold B post-upgrade.
    req_b = _request("Unrelated replacement hold B.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    # Retrying A's split approval must NOT consume or send B!
    retry = r.post(split_yes_a)
    assert retry.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "consumed", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("expired", [False, True], ids=["active_hold", "expired_hold"])
def test_dr2_r24_p2_estimate_only_with_implicit_no_preserves_all_tables(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str, expired: bool
):
    """P1-2: [TPK: estimate=on] no must return local estimate and mutate ZERO durable tables."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    # Establish an active persistent session grant first.
    grant_req = _request("[TPK: allow=session max=$5] Grant seed.", model=model)
    assert r.post(grant_req).status_code == 200
    assert r.rows("context_approvals", "remaining_cost")
    r.sent.clear()

    # Create a pending ceiling hold.
    hold_req = _request("[TPK: max=1k_tokens] Ceiling hold report.", model=model)
    pid = _error(r.post(hold_req))["pending_id"]
    if expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 60, pid),
            )
            db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    merged_est_no = _merged_blocks_request(
        hold_req["messages"][-1]["content"],
        "[TPK: estimate=on] no",
        model=model,
    )
    resp = r.post(merged_est_no)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert "estimate" in r.audits

    after = _table_snapshot(db_path)
    assert after == before, "estimate=on with implicit 'no' mutated durable guard tables"


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r24_p3_historical_estimate_recovery_survives_past_32_settled_holds(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """P1-3: Merged estimate retry still resolves locally after 35 newer settled holds."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    first_req = _request("[TPK: max=1k_tokens] Historical report zero.", model=model)
    pid0 = _error(r.post(first_req))["pending_id"]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET created_at = ?, expires_at = ?, status = 'discarded' "
            "WHERE pending_id = ?",
            (time.time() - 240, time.time() - 120, pid0),
        )
        # Seed 35 newer settled holds in the same session to cross the old LIMIT 32 cutoff.
        row = db.execute(
            "SELECT session_id, provider, model, projected_tokens, projected_cost_usd, "
            "raw_request_blob, raw_request_headers, target_url, projected_input_tokens, "
            "block_response, held_route FROM pending_requests WHERE pending_id = ?",
            (pid0,),
        ).fetchone()
        assert row is not None
        import gzip

        base_t = time.time() - 60
        for i in range(35):
            other_body = json.dumps(
                _request(f"[TPK: max=1k_tokens] Newer unrelated report #{i}.", model=model)
            ).encode()
            db.execute(
                """INSERT INTO pending_requests
                   (pending_id, session_id, created_at, expires_at, request_hash,
                    provider, model, projected_tokens, projected_cost_usd,
                    raw_request_blob, raw_request_headers, target_url,
                    projected_input_tokens, status, block_response, held_route)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discarded', ?, ?)""",
                (
                    f"tpg_newer_{i:03d}",
                    row[0],
                    base_t + i,
                    base_t + i + 10,
                    f"hash_{i:03d}",
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    gzip.compress(other_body),
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                ),
            )
        db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    merged_est = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: estimate=on]",
        model=model,
    )
    resp = r.post(merged_est)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert _table_snapshot(db_path) == before


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r24_p4_mixed_split_merged_retry_enforces_ceiling_and_strips_directives(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-4: Settling [max=1k Q, detail, allow=once go] then retrying [max=1k Q] -> [detail, allow=once go]."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    lead_req = _request("[TPK: max=1k_tokens] Mixed parity Q.", model=model)
    assert _error(r.post(lead_req))["reason"] == "projected_exceeds_tip_ceiling"
    lead_text = lead_req["messages"][-1]["content"]

    merged_approve = _request(model=model)
    merged_approve["messages"][-1]["content"] = [
        {"type": "text", "text": lead_text},
        {"type": "text", "text": "Extra detail."},
        {"type": "text", "text": "[TPK: allow=once] go"},
    ]
    assert r.post(merged_approve).status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    # Retry using mixed split/merged shape: [max=1k Q] -> [detail, allow=once go].
    mixed_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *lead_req["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extra detail."},
                    {"type": "text", "text": "[TPK: allow=once] go"},
                ],
            },
        ],
    }
    resp = r.post(mixed_retry)
    err = _error(resp)
    assert resp.status_code == 402
    assert err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    store = PendingStore(str(r.dir / "guard.db"))
    latest = store.get_by_id(err["pending_id"])
    assert latest is not None and b"[TPK:" not in latest.raw_request_blob


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r24_p5_split_cancel_with_ceiling_enforces_ceiling_on_appended_request(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-5: Cancelling [Q] -> [cancel max=1k] then appending [Translate] enforces 1k ceiling."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    hold_req = _request("Split cancel ceiling Q.", model=model)
    assert _error(r.post(hold_req))["type"] == SOFT

    split_cancel = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {"role": "user", "content": "[TPK: cancel max=1k_tokens]"},
        ],
    }
    c_resp = r.post(split_cancel)
    assert c_resp.status_code == 200
    assert c_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    # Raise context threshold to 50% so ONLY the surviving 1k ceiling blocks.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    appended = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *split_cancel["messages"],
            {"role": "user", "content": "Translate."},
        ],
    }
    resp = r.post(appended)
    err = _error(resp)
    assert resp.status_code == 402
    assert err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    store = PendingStore(str(r.dir / "guard.db"))
    latest = store.get_by_id(err["pending_id"])
    assert latest is not None and b"[TPK:" not in latest.raw_request_blob


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r24_p6_expired_hold_first_split_continuation_after_estimate_keeps_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-6: Expiring [max=1k Q], running estimate, then [max=1k Q] -> [Translate] enforces ceiling."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    hold_req = _request("[TPK: max=1k_tokens] Expired split continuation Q.", model=model)
    err = _error(r.post(hold_req))
    assert err["reason"] == "projected_exceeds_tip_ceiling"
    pid = err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)
    est_resp = r.post(
        _merged_blocks_request(
            hold_req["messages"][-1]["content"], "[TPK: estimate=on]", model=model
        )
    )
    assert est_resp.status_code == 200
    assert est_resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert _table_snapshot(db_path) == before

    # First real split continuation after the read-only estimate must enforce 1k ceiling.
    split_cont = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {"role": "user", "content": "Translate."},
        ],
    }
    resp = r.post(split_cont)
    err = _error(resp)
    assert resp.status_code == 402
    assert err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    store = PendingStore(str(r.dir / "guard.db"))
    latest = store.get_by_id(err["pending_id"])
    assert latest is not None and b"[TPK:" not in latest.raw_request_blob


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r24_p7_split_trailing_estimate_after_settled_turn_stays_local(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """P1-7: Settling [Q, yes], then [Q] -> [yes, estimate=on] returns local estimate (0 sends)."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    # Hold Q under 5% threshold, settle via merged [Q, yes], then raise threshold to 50%.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    hold_req = _request("Settled split estimate Q.", model=model)
    assert _error(r.post(hold_req))["type"] == SOFT

    merged_yes = _merged_blocks_request(hold_req["messages"][-1]["content"], "yes", model=model)
    assert r.post(merged_yes).status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    split_est = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "yes"},
                    {"type": "text", "text": "[TPK: estimate=on]"},
                ],
            },
        ],
    }
    resp = r.post(split_est)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert _table_snapshot(db_path) == before


def test_dr2_r24_p8_prefix_lookup_avoids_repeated_large_attachment_hashing(tmp_path: Path):
    """P2-1: Lookup with 512 KiB earlier attachment + 256 trailing blocks avoids O(N) re-hashing."""
    from tokenpak.proxy.tokenpak_guard._transition import resolve_saved_superseded_offset
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key

    approvals = ContextApprovals(tmp_path / "guard.db")
    sess_key = scope_key("perf-sess", "", {})
    # One unrelated persisted entry at offset 1 (and another at offset 200).
    approvals.mark_superseded_lead(sess_key, "unrelated_lead_hash_a", 1)
    approvals.mark_superseded_lead(sess_key, "unrelated_lead_hash_b", 200)

    big_attachment = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "A" * (512 * 1024)},
    }
    blocks = [{"type": "text", "text": f"block-{i}"} for i in range(256)]
    body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "user", "content": [big_attachment]},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": blocks},
            ],
        }
    ).encode()

    # Warm once for module imports, then measure steady-state lookup time.
    assert resolve_saved_superseded_offset(approvals, "perf-sess", {}, body, "") == 0
    t0 = time.perf_counter()
    assert resolve_saved_superseded_offset(approvals, "perf-sess", {}, body, "") == 0
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"prefix lookup took {elapsed_ms:.1f}ms (expected < 50ms)"


# ---------------------------------------------------------------------------
# Codex DR-2 Round 25 regressions (6 P1 + 2 P2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r25_p1_active_split_reply_preserves_estimate_only_intent(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R25 P1-1: Active hold [Q] -> [allow=once go, estimate=on] matches merged local estimate."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_q = _request("Active split estimate report.", model=model)
    pid_q = _error(r.post(req_q))["pending_id"]

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    split_reply = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_q["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "[TPK: allow=once] go"},
                    {"type": "text", "text": "[TPK: estimate=on]"},
                ],
            },
        ],
    }
    resp = r.post(split_reply)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert _table_snapshot(db_path) == before
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_q: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r25_p2_split_superseded_reply_preserves_unrelated_replacement_hold(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R25 P1-2: After [A, no] + hold B, split [A] -> [yes] must NOT consume or send B."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Cancelled hold A report.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    cancel_a = _merged_blocks_request(req_a["messages"][-1]["content"], "no", model=model)
    assert r.post(cancel_a).status_code == 200
    assert r.sent == []

    req_b = _request("Unrelated replacement hold B report.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    # Split [A] -> [yes] must return 402 and leave B pending.
    split_yes = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    resp = r.post(split_yes)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("multimodal", [False, True], ids=["text", "image"])
def test_dr2_r25_p3_upgrade_compat_a893e533_ownership_and_supersession(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, multimodal: bool
):
    """R25 P1-3: Persisted a893e533 modality ownership & supersession rows stay valid after upgrade."""
    import hashlib

    from tokenpak.proxy.tokenpak_guard._transition import _user_parts_decomposition
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.usage_anchor import _add

    def _a893_identity(body: bytes, *, up_to: int | None = None) -> str:
        decomp = _user_parts_decomposition(body)
        assert decomp is not None
        earlier_meta, earlier_parts, trailing_parts, _ = decomp
        selected = trailing_parts[:up_to] if up_to is not None else trailing_parts
        d = hashlib.sha256()
        _add(d, [earlier_meta, [*earlier_parts, *(part for _, _, part in selected)]])
        return d.hexdigest()

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    if multimodal:
        img_a = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJDRA=="},
        }
        img_b = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "WFlZWg=="},
        }
        req_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "x" * 40_000},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [img_a]},
            ],
        }
        req_b = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "x" * 40_000},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [img_b]},
            ],
        }
        merged_yes_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *req_a["messages"][:-1],
                {"role": "user", "content": [img_a, {"type": "text", "text": "yes"}]},
            ],
        }
    else:
        req_a = _request("Parent a893e533 hold A.", model=model)
        req_b = _request("Post-upgrade hold B.", model=model)
        merged_yes_a = _merged_blocks_request(req_a["messages"][-1]["content"], "yes", model=model)

    pid_a = _error(r.post(req_a))["pending_id"]
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None

    # Seed exact a893e533 ownership + supersession records into SQLite.
    raw_merged = json.dumps(merged_yes_a).encode()
    a893_reply = f"reply:{_a893_identity(raw_merged)}"
    a893_pair = (a893_reply, f"{a893_reply}:{_a893_identity(hold_a.raw_request_blob)}")
    a893_lead = (_a893_identity(raw_merged, up_to=1), 1)
    approvals = ContextApprovals(store.path)
    assert approvals.consume_held(
        scope_key(hold_a.session_id, model, {}),
        "",
        pid_a,
        session_scope_key=scope_key(hold_a.session_id, "", {}),
        answer=a893_pair,
        superseded_lead=a893_lead,
    )

    # Create unrelated hold B under HEAD and retry [A] -> [yes].
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a
    split_yes_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    retry = r.post(split_yes_a)
    assert retry.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "consumed", pid_b: "pending"}

    # Supersession record from a893e533 also recovers trailing [TPK: estimate=on].
    split_est = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "yes"},
                    {"type": "text", "text": "[TPK: estimate=on]"},
                ],
            },
        ],
    }
    est_resp = r.post(split_est)
    assert est_resp.status_code == 200
    assert est_resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    rows_after = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows_after == {pid_a: "consumed", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r25_p4_upgrade_compat_d49e1636_offset_zero_responses_multiblock(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R25 P1-4: d49e1636 offset-0 legacy _reply_to key on Responses [A] -> [detail, yes] blocks B."""
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _responses_input_request("d49e1636 Responses hold A. " + ("x" * 40_000), model=model)
    pid_a = _error(r.post(req_a, path="/v1/responses"))["pending_id"]

    split_detail_yes = {
        "model": model,
        "max_output_tokens": 64,
        "input": [
            *req_a["input"],
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "detail"},
                    {"type": "input_text", "text": "yes"},
                ],
            },
        ],
    }
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None
    raw_reply = json.dumps(split_detail_yes).encode()
    # Exact d49e1636 _reply_to with reply_at=0 (distinct from approval_turn(..., None)!).
    assert approval_turn(raw_reply, 0) != approval_turn(raw_reply, None)
    legacy_reply = f"reply:{approval_turn(raw_reply, 0)}"
    legacy_pair = (legacy_reply, f"{legacy_reply}:{approval_turn(hold_a.raw_request_blob)}")
    approvals = ContextApprovals(store.path)
    assert approvals.consume_held(
        scope_key(hold_a.session_id, model, {}),
        "",
        pid_a,
        session_scope_key=scope_key(hold_a.session_id, "", {}),
        answer=legacy_pair,
    )

    req_b = _responses_input_request("Unrelated Responses hold B. " + ("x" * 40_000), model=model)
    pid_b = _error(r.post(req_b, path="/v1/responses"))["pending_id"]
    assert pid_b != pid_a

    retry = r.post(split_detail_yes, path="/v1/responses")
    assert retry.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "consumed", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r25_p5_expired_mixed_continuation_mid_earlier_msg_keeps_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R25 P1-5: Expired [max=1k Q] + estimate, then [max=1k Q, detail] -> [Translate] enforces max=1k."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    hold_req = _request("[TPK: max=1k_tokens] Expired mid-msg ceiling report.", model=model)
    pid = _error(r.post(hold_req))["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    # Read-only estimate writes zero supersession rows.
    est_req = _merged_blocks_request(
        hold_req["messages"][-1]["content"], "[TPK: estimate=on]", model=model
    )
    est = r.post(est_req)
    assert est.status_code == 200
    assert est.headers.get("X-TokenPak-Guard") == "estimate"

    # Raise threshold so only the recovered max=1k ceiling blocks.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    mixed_cont = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"][:-1],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": hold_req["messages"][-1]["content"]},
                    {"type": "text", "text": "detail"},
                ],
            },
            {"role": "user", "content": "Translate"},
        ],
    }
    resp = r.post(mixed_cont)
    assert resp.status_code == 402
    assert r.sent == []
    err = _error(resp)
    assert err.get("reason") == "projected_exceeds_tip_ceiling" or "max=" in str(err)
    new_pid = err.get("pending_id")
    if new_pid:
        stored = PendingStore(str(r.dir / "guard.db")).get_by_id(new_pid)
        assert stored is not None
        assert b"[TPK:" not in stored.raw_request_blob


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r25_p6_cross_model_expired_split_ceiling_parity(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R25 P1-6: Cross-model mini->4o expired [max=1k Q] + estimate + [max=1k Q] -> [Translate] enforces ceiling."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    hold_req = _request("[TPK: max=1k_tokens] Cross-model expired split report.", model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    est_req = _merged_blocks_request(
        hold_req["messages"][-1]["content"], "[TPK: estimate=on]", model="gpt-4o"
    )
    est = r.post(est_req)
    assert est.status_code == 200
    assert est.headers.get("X-TokenPak-Guard") == "estimate"

    # Raise threshold so only recovered max=1k ceiling blocks; switch gpt-4o-mini -> gpt-4o.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    active["on"] = True
    split_cont = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {"role": "user", "content": "Translate"},
        ],
    }
    resp = r.post(split_cont)
    assert resp.status_code == 402
    assert r.sent == []
    err = _error(resp)
    assert err.get("reason") == "projected_exceeds_tip_ceiling" or "max=" in str(err)
    new_pid = err.get("pending_id")
    if new_pid:
        stored = PendingStore(str(r.dir / "guard.db")).get_by_id(new_pid)
        assert stored is not None
        assert b"[TPK:" not in stored.raw_request_blob


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "reply_text",
    ["[TPK: estimate=on]", "[TPK: estimate=on] no", "[TPK: estimate=on] yes"],
    ids=["bare_estimate", "estimate_no", "estimate_yes"],
)
def test_dr2_r25_p7_estimate_only_precedence_on_recovered_positive_and_negative(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str, reply_text: str
):
    """R25 P2-1: Settled A + active B -> [A, estimate=on (no|yes)] returns read-only estimate."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Settled hold A for estimate precedence.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]
    assert (
        r.post(
            _merged_blocks_request(req_a["messages"][-1]["content"], "yes", model=model)
        ).status_code
        == 200
    )
    assert len(r.sent) == 1

    req_b = _request("Active unrelated hold B.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    est_reply = _merged_blocks_request(req_a["messages"][-1]["content"], reply_text, model=model)
    resp = r.post(est_reply)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert len(r.sent) == 1
    assert _table_snapshot(db_path) == before
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "consumed", pid_b: "pending"}


def test_dr2_r25_p8_historical_lookup_hashes_incoming_attachment_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R25 P2-2: find_historical_hold_reply hashes 512 KiB incoming attachment ONCE across 64 rows."""
    import gzip

    from tokenpak.proxy.tokenpak_guard import usage_anchor
    from tokenpak.proxy.tokenpak_guard._transition import (
        modality_turn_identity,
        resolve_superseded_flat_offset,
    )
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    db_path = tmp_path / "guard.db"
    store = PendingStore(str(db_path))
    approvals = ContextApprovals(store.path)
    sess = "hist-perf-sess"
    sess_key = scope_key(sess, "", {})

    # Seed 64 unmatched historical rows in pending_requests and 64 saved offsets.
    now = time.time()
    store.get_by_id("init")  # ensure schema
    blobs: list[bytes] = []
    with closing(sqlite3.connect(db_path)) as db:
        for i in range(64):
            blob = json.dumps(
                {
                    "model": "gpt-4o",
                    "messages": [{"role": "user", "content": f"Unrelated historical hold #{i}"}],
                }
            ).encode()
            blobs.append(blob)
            db.execute(
                "INSERT INTO pending_requests ("
                "pending_id, session_id, created_at, expires_at, request_hash, "
                "provider, model, projected_tokens, projected_cost_usd, "
                "raw_request_blob, raw_request_headers, target_url, status, held_route"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"hist-{i}",
                    sess,
                    now - (100 + i),
                    now - 10,
                    f"hash-{i}",
                    "openai",
                    "gpt-4o",
                    1000,
                    0.01,
                    gzip.compress(blob),
                    "{}",
                    "https://api.openai.com/v1/chat/completions",
                    "consumed",
                    "",
                ),
            )
        db.commit()
    for i, blob in enumerate(blobs):
        approvals.mark_superseded_lead(sess_key, modality_turn_identity(blob), i + 1)

    big_data = "A" * (512 * 1024)
    big_attachment = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": big_data},
    }
    incoming = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "user", "content": [big_attachment]},
                {"role": "assistant", "content": "ok"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": f"blk-{i}"} for i in range(80)],
                },
            ],
        }
    ).encode()

    # Count how many times usage_anchor._add hashes the 512 KiB incoming payload.
    orig_add = usage_anchor._add
    counts = {"big": 0}

    def counting_add(digest, value):
        if big_data in repr(value) if not isinstance(value, str) else value == big_data:
            # Count leaf-independent top-level invocations containing big_data.
            counts["big"] += 1
        return orig_add(digest, value)

    monkeypatch.setattr(usage_anchor, "_add", counting_add)

    # 1) Historical hold scan across 64 unmatched rows must hash incoming attachment ONCE.
    counts["big"] = 0
    assert store.find_historical_hold_reply(sess, {}, incoming) == 0
    assert counts["big"] == 1, (
        f"expected 1 incoming attachment hash across 64 rows, got {counts['big']}"
    )

    # 2) Superseded offset scan across 64 saved offsets must also hash incoming attachment ONCE.
    counts["big"] = 0
    assert resolve_superseded_flat_offset(approvals, sess, {}, incoming, "") == 0
    assert counts["big"] == 1, (
        f"expected 1 incoming attachment hash across 64 offsets, got {counts['big']}"
    )


# ---------------------------------------------------------------------------
# Codex DR-2 Round 26 regressions (3 P1 + 4 P2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r26_p1_split_cancel_with_detail_records_question_boundary(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R26 P1-1: Cancelling A with [A] -> [detail, no] records offset 1 so [A] -> [yes] preserves B."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Split detail cancel hold A.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    split_cancel = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "detail"},
                    {"type": "text", "text": "no"},
                ],
            },
        ],
    }
    assert r.post(split_cancel).status_code == 200
    assert r.sent == []

    req_b = _request("Unrelated replacement hold B after detail cancel.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    split_yes = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    resp = r.post(split_yes)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r26_p2_recovered_split_directive_loses_approval_and_grant_authority(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R26 P1-2: Recovered split [A] -> [[TPK: allow=*] ...] never consumes B or creates a grant."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    # Part A: With unrelated hold B active, split allow=once must reprompt and keep B pending.
    r = rig()
    model = "gpt-4o"
    req_a = _request("Cancelled hold A for split directive test.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]
    cancel_a = _merged_blocks_request(req_a["messages"][-1]["content"], "no", model=model)
    assert r.post(cancel_a).status_code == 200

    req_b = _request("Active unrelated hold B.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]

    split_allow_once = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"],
            {"role": "user", "content": "[TPK: allow=once] Please draft report A."},
        ],
    }
    resp = r.post(split_allow_once)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}

    # Part B: Without hold B, split allow=session must NOT create a persistent session grant.
    assert r.post(_reply_msg("no", model)).status_code == 200
    split_allow_session = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"],
            {"role": "user", "content": "[TPK: allow=session] Please draft report A."},
        ],
    }
    resp_sess = r.post(split_allow_session)
    assert resp_sess.status_code == 402
    assert r.sent == []
    assert r.rows("context_approvals", "scope_key") == []
    # Cancel that new hold and verify a fresh unrelated request is still held (no grant exists).
    assert r.post(_reply_msg("no", model)).status_code == 200
    unrelated = _request("Fresh unrelated request verifying no session grant.", model=model)
    assert r.post(unrelated).status_code == 402
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("kind", ["media_image", "two_text_blocks"])
def test_dr2_r26_p3_legacy_d49e1636_supersession_across_split_representations(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, kind: str
):
    """R26 P1-3: d49e1636 media: and multi-block text supersession rows block split [A] -> [yes]."""
    from tokenpak.proxy.tokenpak_guard._transition import media_lead_turn
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    if kind == "media_image":
        img_a = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJDRA=="},
        }
        img_b = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "WFlZWg=="},
        }
        req_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "x" * 40_000},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [img_a]},
            ],
        }
        req_b = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "x" * 40_000},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [img_b]},
            ],
        }
        merged_cancel_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *req_a["messages"][:-1],
                {"role": "user", "content": [img_a, {"type": "text", "text": "no"}]},
            ],
        }
        legacy_offset = 1
    else:
        req_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                {"role": "user", "content": "x" * 40_000},
                {"role": "assistant", "content": "ok"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Part one of question A."},
                        {"type": "text", "text": "Part two of question A."},
                    ],
                },
            ],
        }
        req_b = _request("Unrelated replacement hold B for two-block text.", model=model)
        merged_cancel_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *req_a["messages"][:-1],
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Part one of question A."},
                        {"type": "text", "text": "Part two of question A."},
                        {"type": "text", "text": "no"},
                    ],
                },
            ],
        }
        legacy_offset = 2

    pid_a = _error(r.post(req_a))["pending_id"]
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None
    raw_cancel = json.dumps(merged_cancel_a).encode()
    # Exact d49e1636 cancellation supersession + answer format.
    legacy_lead = (
        media_lead_turn(raw_cancel) if kind == "media_image" else approval_turn(raw_cancel, 0)
    )
    assert legacy_lead
    legacy_reply = f"reply:{approval_turn(raw_cancel, legacy_offset)}"
    legacy_answer = (legacy_reply, f"{legacy_reply}:{approval_turn(hold_a.raw_request_blob)}")
    approvals = ContextApprovals(store.path)
    approvals.cancel_hold(
        scope_key(hold_a.session_id, "", {}),
        scope_key(hold_a.session_id, model, {}),
        session_id=hold_a.session_id,
        pending_id=pid_a,
        revoke=True,
        superseded_lead=(legacy_lead, legacy_offset),
        answer=legacy_answer,
    )

    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    split_yes_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    retry = r.post(split_yes_a)
    assert retry.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("expired", [False, True], ids=["active_hold", "expired_hold"])
def test_dr2_r26_p4_cross_model_bare_estimate_succeeds(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, expired: bool
):
    """R26 P2-1: Cross-model mini->4o bare estimate [max=1k Q] -> [[TPK: estimate=on]] returns 200 estimate."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    hold_req = _request("[TPK: max=1k_tokens] Cross-model bare estimate report.", model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]
    if expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 60, pid),
            )
            db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    active["on"] = True
    # Test both [max=1k Q] -> [[TPK: estimate=on]] and stripped [Q] -> [[TPK: estimate=on]].
    plain_q_msgs = [
        *hold_req["messages"][:-1],
        {"role": "user", "content": "Cross-model bare estimate report."},
    ]
    for lead_msgs in (hold_req["messages"], plain_q_msgs):
        split_est = {
            "model": "gpt-4o-mini",
            "max_tokens": 64,
            "messages": [
                *lead_msgs,
                {"role": "user", "content": "[TPK: estimate=on]"},
            ],
        }
        resp = r.post(split_est)
        assert resp.status_code == 200, resp.text[:300]
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
        assert r.sent == []
        assert _table_snapshot(db_path) == before


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("capped", [True, False], ids=["capped_402", "uncapped_200"])
def test_dr2_r26_p5_cross_model_historical_cleanup_strips_interior_once(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str, capped: bool
):
    """R26 P2-2: Switched [Q] -> [detail, [TPK: allow=once] go, Translate] never double-strips interior controls."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    lead_text = (
        "[TPK: max=1k_tokens] Cross-model interior strip report."
        if capped
        else "Cross-model interior strip plain report."
    )
    hold_req = _request(lead_text, model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, pid),
        )
        db.commit()

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    active["on"] = True
    req = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "detail"},
                    {"type": "text", "text": "[TPK: allow=once] go"},
                    {"type": "text", "text": "Translate"},
                ],
            },
        ],
    }
    resp = r.post(req)
    if capped:
        assert resp.status_code == 402
        err = _error(resp)
        assert err.get("type") != "tokenpak_spend_guard_state_unavailable", err
        assert err.get("reason") == "projected_exceeds_tip_ceiling" or "max=" in str(err)
        assert r.sent == []
    else:
        assert resp.status_code == 200, resp.text[:300]
        assert len(r.sent) == 1
        assert b"[TPK:" not in r.sent[0]


def test_dr2_r26_p6_largest_matching_offset_across_mixed_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R26 P2-3: resolve_superseded_flat_offset picks max offset across formats & skips lower legacy work."""
    import hashlib

    from tokenpak.proxy.tokenpak_guard._transition import (
        legacy_a893_modality_identity,
        modality_turn_identity,
        resolve_superseded_flat_offset,
    )
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key

    approvals = ContextApprovals(tmp_path / "guard.db")
    sess = "mixed-fmt-sess"
    sess_key = scope_key(sess, "", {})
    body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Question A"},
                        {"type": "text", "text": "Follow-up B"},
                        {"type": "text", "text": "Reply C"},
                    ],
                }
            ],
        }
    ).encode()

    # 1) m2: matches offset 1, a893e533 matches offset 2 -> MUST return 2 (largest offset!).
    approvals.mark_superseded_lead(sess_key, modality_turn_identity(body, up_to_trailing_part=1), 1)
    approvals.mark_superseded_lead(
        sess_key, legacy_a893_modality_identity(body, up_to_trailing_part=2), 2
    )
    assert resolve_superseded_flat_offset(approvals, sess, {}, body, "") == 2

    # 2) m2: matches offset 2, a893e533 at offset 1 -> returns 2 with ZERO legacy a893 hashing.
    sess2 = "mixed-fmt-sess-2"
    sess_key2 = scope_key(sess2, "", {})
    big_data = "B" * (512 * 1024)
    big_body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": big_data,
                            },
                        }
                    ],
                },
                {"role": "assistant", "content": "ok"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": f"blk-{i}"} for i in range(70)],
                },
            ],
        }
    ).encode()
    # Seed 64 bare 182bd345 offsets with offset 64 matching -> 1 large SHA-256 update only!
    for i in range(1, 64):
        approvals.mark_superseded_lead(
            sess_key2, hashlib.sha256(f"bare-unmatched-{i}".encode()).hexdigest(), i
        )
    bare_182_match = modality_turn_identity(big_body, up_to_trailing_part=64).removeprefix("m2:")
    approvals.mark_superseded_lead(sess_key2, bare_182_match, 64)

    orig_sha256 = hashlib.sha256
    large_updates = {"n": 0}

    class _CountingHash:
        def __init__(self, inner):
            self._inner = inner

        def update(self, data):
            if len(data) >= 256 * 1024:
                large_updates["n"] += 1
            return self._inner.update(data)

        def copy(self):
            return _CountingHash(self._inner.copy())

        def digest(self):
            return self._inner.digest()

        def hexdigest(self):
            return self._inner.hexdigest()

    monkeypatch.setattr(hashlib, "sha256", lambda *a, **k: _CountingHash(orig_sha256(*a, **k)))
    assert resolve_superseded_flat_offset(approvals, sess2, {}, big_body, "") == 64
    assert large_updates["n"] == 1, f"expected 1 large SHA-256 update, got {large_updates['n']}"


def test_dr2_r26_p7_historical_pagination_uses_index_without_temp_btree(tmp_path: Path):
    """R26 P2-4: Historical lookup avoids USE TEMP B-TREE FOR ORDER BY and scales linearly (no schema change)."""
    import gzip

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    db_path = tmp_path / "guard.db"
    store = PendingStore(str(db_path))
    store.get_by_id("init")  # ensure schema

    with closing(sqlite3.connect(db_path)) as db:
        q_meta = (
            "EXPLAIN QUERY PLAN "
            "SELECT rowid, created_at, raw_request_headers "
            "FROM pending_requests "
            "WHERE session_id = ? AND status IN ('discarded', 'consumed', 'expired')"
        )
        q_blob = (
            "EXPLAIN QUERY PLAN "
            "SELECT rowid, raw_request_blob FROM pending_requests WHERE rowid IN (?,?,?)"
        )
        plan_meta = " | ".join(str(r[3]) for r in db.execute(q_meta, ("s",)).fetchall())
        plan_blob = " | ".join(str(r[3]) for r in db.execute(q_blob, (1, 2, 3)).fetchall())
        assert "TEMP B-TREE" not in plan_meta.upper(), plan_meta
        assert "TEMP B-TREE" not in plan_blob.upper(), plan_blob
        assert "idx_pending_session" in plan_meta, plan_meta

        # Functional check across 80 rows with tied created_at timestamps: oldest row still found.
        target_blob = json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Oldest tied hold"}]}
        ).encode()
        now = time.time() - 500
        db.execute(
            "INSERT INTO pending_requests ("
            "pending_id, session_id, created_at, expires_at, request_hash, "
            "provider, model, projected_tokens, projected_cost_usd, "
            "raw_request_blob, raw_request_headers, target_url, status, held_route"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "oldest-tied",
                "tied-sess",
                now,
                now + 60,
                "h-old",
                "openai",
                "gpt-4o",
                1000,
                0.01,
                gzip.compress(target_blob),
                "{}",
                "https://api.openai.com/v1/chat/completions",
                "consumed",
                "",
            ),
        )
        for i in range(80):
            other_blob = json.dumps(
                {"model": "gpt-4o", "messages": [{"role": "user", "content": f"Newer {i}"}]}
            ).encode()
            db.execute(
                "INSERT INTO pending_requests ("
                "pending_id, session_id, created_at, expires_at, request_hash, "
                "provider, model, projected_tokens, projected_cost_usd, "
                "raw_request_blob, raw_request_headers, target_url, status, held_route"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"newer-{i}",
                    "tied-sess",
                    now + (i // 10),
                    now + 60,
                    f"h-{i}",
                    "openai",
                    "gpt-4o",
                    1000,
                    0.01,
                    gzip.compress(other_blob),
                    "{}",
                    "https://api.openai.com/v1/chat/completions",
                    "consumed",
                    "",
                ),
            )
        db.commit()

    retry = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "user", "content": "Oldest tied hold"},
                {"role": "user", "content": "[TPK: estimate=on]"},
            ],
        }
    ).encode()
    assert store.find_historical_hold_reply("tied-sess", {}, retry) == 1

    # Linear SQLite VM scaling check: 1024 rows must stay < 2.6x VM ops of 512 rows (not ~4x quadratic).
    def _count_vm_ops(row_count: int) -> int:
        p = tmp_path / f"scale_{row_count}.db"
        s = PendingStore(str(p))
        s.get_by_id("init")
        blob = gzip.compress(
            json.dumps(
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "Unmatched"}]}
            ).encode()
        )
        with closing(sqlite3.connect(p)) as c:
            c.executemany(
                "INSERT INTO pending_requests ("
                "pending_id, session_id, created_at, expires_at, request_hash, "
                "provider, model, projected_tokens, projected_cost_usd, "
                "raw_request_blob, raw_request_headers, target_url, status, held_route"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"row-{i}",
                        "scale-sess",
                        float(i),
                        float(i + 60),
                        f"h-{i}",
                        "openai",
                        "gpt-4o",
                        1000,
                        0.01,
                        blob,
                        "{}",
                        "https://api.openai.com/v1/chat/completions",
                        "consumed",
                        "",
                    )
                    for i in range(row_count)
                ],
            )
            c.commit()
        from tokenpak.proxy.tokenpak_guard import _sqlite as guard_sqlite
        from tokenpak.proxy.tokenpak_guard import pending as pending_mod

        reader = guard_sqlite._reader(guard_sqlite._key(p), (pending_mod._ensure_schema,))
        steps = [0]

        def _prog() -> int:
            steps[0] += 1
            return 0

        reader.set_progress_handler(_prog, 100)
        try:
            assert s.find_historical_hold_reply("scale-sess", {}, retry) == 0
        finally:
            reader.set_progress_handler(None, 0)
        return steps[0] * 100

    ops_512 = _count_vm_ops(512)
    ops_1024 = _count_vm_ops(1024)
    assert ops_512 > 0
    assert ops_1024 < ops_512 * 2.6, (
        f"expected linear VM scaling: 512={ops_512}, 1024={ops_1024} (ratio={ops_1024 / ops_512:.2f})"
    )


# ---------------------------------------------------------------------------
# Codex DR-2 Round 27 regressions (4 P1 + 1 P2 + latest_hold perf)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r27_p1_mixed_split_cancel_records_held_question_boundary(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R27 P1-1: Cancelling hold A with [A, detail] -> [no] records offset 1 so [A] -> [yes] preserves B."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    req_a = _request("Mixed split cancel hold A.", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    mixed_cancel = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"][:-1],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": req_a["messages"][-1]["content"]},
                    {"type": "text", "text": "detail"},
                ],
            },
            {"role": "user", "content": "no"},
        ],
    }
    assert r.post(mixed_cancel).status_code == 200
    assert r.sent == []

    req_b = _request("Unrelated replacement hold B after mixed split cancel.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    split_yes = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    resp = r.post(split_yes)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("variant", ["lead_reason", "interior_reason"])
def test_dr2_r27_p2_recovered_directive_never_creates_session_grant_despite_hist_removed(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str, variant: str
):
    """R27 P1-2: Historical directives in lead or interior never unlock allow=session grant creation."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    if variant == "lead_reason":
        req_a = _request("[TPK: reason=original] Lead reason hold A.", model=model)
    else:
        req_a = _request("Plain hold A for interior reason test.", model=model)
    _error(r.post(req_a))["pending_id"]
    cancel_a = _merged_blocks_request(req_a["messages"][-1]["content"], "no", model=model)
    assert r.post(cancel_a).status_code == 200
    assert r.sent == []

    if variant == "lead_reason":
        retry = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *req_a["messages"],
                {"role": "user", "content": "[TPK: allow=session] Please draft report A."},
            ],
        }
    else:
        retry = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *req_a["messages"][:-1],
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": req_a["messages"][-1]["content"]},
                        {"type": "text", "text": "[TPK: reason=original] detail"},
                        {"type": "text", "text": "[TPK: allow=session] Please draft report A."},
                    ],
                },
            ],
        }
    resp = r.post(retry)
    assert resp.status_code == 402
    assert r.sent == []
    assert r.rows("context_approvals", "scope_key") == []

    # Cancel the newly created hold and verify a fresh unrelated request is still held (no grant).
    assert r.post(_reply_msg("no", model)).status_code == 200
    unrelated = _request("Unrelated follow-up confirming zero persistent grant.", model=model)
    assert r.post(unrelated).status_code == 402
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("kind", ["media_image", "text"])
def test_dr2_r27_p3_legacy_d49e1636_consecutive_user_prefix_supersession(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, kind: str
):
    """R27 P1-3: d49e1636 [Preface] -> [A, no] rows block split [Preface] -> [A] -> [yes] against B."""
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.usage_anchor import _prefixes, _shape

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    preface = {"role": "user", "content": "x" * 40_000}
    if kind == "media_image":
        img_a = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJDRA=="},
        }
        img_b = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "WFlZWg=="},
        }
        req_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [preface, {"role": "user", "content": [img_a]}],
        }
        req_b = {
            "model": model,
            "max_tokens": 64,
            "messages": [preface, {"role": "user", "content": [img_b]}],
        }
        merged_cancel_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                preface,
                {"role": "user", "content": [img_a, {"type": "text", "text": "no"}]},
            ],
        }
    else:
        req_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [preface, {"role": "user", "content": "Consecutive question A."}],
        }
        req_b = _request("Unrelated hold B after consecutive text cancel.", model=model)
        merged_cancel_a = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                preface,
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Consecutive question A."},
                        {"type": "text", "text": "no"},
                    ],
                },
            ],
        }

    pid_a = _error(r.post(req_a))["pending_id"]
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None
    raw_cancel = json.dumps(merged_cancel_a).encode()

    # Exact d49e1636 key format: media_lead_turn on last_u (msg 1) or approval_turn(raw, 0), local offset 1.
    if kind == "media_image":
        _, _, hist = _shape(raw_cancel)
        truncated = [hist[0], {**hist[1], "content": hist[1]["content"][:1]}]
        prefs = _prefixes(truncated, set(), skip_background=True)
        legacy_lead = f"media:{prefs[max(prefs)].digest.hex()}"
    else:
        legacy_lead = approval_turn(raw_cancel, 0)
    legacy_reply = f"reply:{approval_turn(raw_cancel, 1)}"
    legacy_answer = (legacy_reply, f"{legacy_reply}:{approval_turn(hold_a.raw_request_blob)}")
    approvals = ContextApprovals(store.path)
    approvals.cancel_hold(
        scope_key(hold_a.session_id, "", {}),
        scope_key(hold_a.session_id, model, {}),
        session_id=hold_a.session_id,
        pending_id=pid_a,
        revoke=True,
        superseded_lead=(legacy_lead, 1),
        answer=legacy_answer,
    )

    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    split_yes = {
        "model": model,
        "max_tokens": 64,
        "messages": [*req_a["messages"], {"role": "user", "content": "yes"}],
    }
    resp = r.post(split_yes)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r27_p4_removing_historical_directive_preserves_supersession_match(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reservations: str
):
    """R27 P1-4: Cancel [[TPK: max=1k] A] -> [detail, no], create B, retry [A] -> [yes] (no directive) -> 402."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    r = rig()
    model = "gpt-4o"
    plain_a_text = "Directive-normalized hold A report."
    req_a = _request(f"[TPK: max=1k_tokens] {plain_a_text}", model=model)
    pid_a = _error(r.post(req_a))["pending_id"]

    cancel_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "detail"},
                    {"type": "text", "text": "no"},
                ],
            },
        ],
    }
    assert r.post(cancel_a).status_code == 200
    assert r.sent == []

    req_b = _request("Unrelated replacement hold B for directive normalization.", model=model)
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a

    # Retry with the leading [TPK: max=1k_tokens] directive removed from historical lead A.
    retry_no_dir = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *req_a["messages"][:-1],
            {"role": "user", "content": plain_a_text},
            {"role": "user", "content": "yes"},
        ],
    }
    resp = r.post(retry_no_dir)
    assert resp.status_code == 402
    assert r.sent == []
    rows = {item[0]: item[2] for item in _pending_rows(r, model)}
    assert rows == {pid_a: "discarded", pid_b: "pending"}


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("expired", [False, True], ids=["active_hold", "expired_hold"])
def test_dr2_r27_p5_cross_model_bare_estimate_after_interior_controls(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, expired: bool
):
    """R27 P2-1: Switched mini->4o [max=1k Q] -> [allow=once go] -> [estimate=on] returns 200 estimate."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    hold_req = _request("[TPK: max=1k_tokens] Cross-model interior bare estimate.", model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]
    if expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 60, pid),
            )
            db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)

    active["on"] = True
    req = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {"role": "user", "content": "[TPK: allow=once] go"},
            {"role": "user", "content": "[TPK: estimate=on]"},
        ],
    }
    resp = r.post(req)
    assert resp.status_code == 200, resp.text[:300]
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert _table_snapshot(db_path) == before


def test_dr2_r27_p6_latest_hold_avoids_temp_btree_and_blob_materialization(tmp_path: Path):
    """R27 perf: PendingStore.latest_hold() avoids TEMP B-TREE FOR ORDER BY and fetches only the winning blob."""
    import gzip

    from tokenpak.proxy.tokenpak_guard import _sqlite as guard_sqlite
    from tokenpak.proxy.tokenpak_guard import pending as pending_mod
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    db_path = tmp_path / "latest_perf.db"
    store = PendingStore(str(db_path))
    store.get_by_id("init")

    # Seed 100 settled rows + 1 active pending row at the newest timestamp.
    big_blob = gzip.compress(
        json.dumps(
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "x" * 2048}]}
        ).encode()
    )
    now = time.time()
    with closing(sqlite3.connect(db_path)) as db:
        q_meta = (
            "EXPLAIN QUERY PLAN "
            "SELECT rowid, created_at, model, status, raw_request_headers "
            "FROM pending_requests WHERE session_id = ?"
        )
        q_row = "EXPLAIN QUERY PLAN SELECT * FROM pending_requests WHERE rowid = ?"
        plan_meta = " | ".join(str(r[3]) for r in db.execute(q_meta, ("s",)).fetchall())
        plan_row = " | ".join(str(r[3]) for r in db.execute(q_row, (1,)).fetchall())
        assert "TEMP B-TREE" not in plan_meta.upper(), plan_meta
        assert "TEMP B-TREE" not in plan_row.upper(), plan_row
        assert "idx_pending_session" in plan_meta, plan_meta

        rows = [
            (
                f"settled-{i}",
                "perf-latest",
                now - (200 - i),
                now + 60,
                f"h-{i}",
                "openai",
                "gpt-4o",
                1000,
                0.01,
                big_blob,
                "{}",
                "https://api.openai.com/v1/chat/completions",
                "consumed",
                "",
            )
            for i in range(100)
        ]
        rows.append(
            (
                "active-top",
                "perf-latest",
                now,
                now + 600,
                "h-top",
                "openai",
                "gpt-4o",
                1000,
                0.01,
                big_blob,
                "{}",
                "https://api.openai.com/v1/chat/completions",
                "pending",
                "",
            )
        )
        db.executemany(
            "INSERT INTO pending_requests ("
            "pending_id, session_id, created_at, expires_at, request_hash, "
            "provider, model, projected_tokens, projected_cost_usd, "
            "raw_request_blob, raw_request_headers, target_url, status, held_route"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        db.commit()

    # Verify latest_hold executes zero TEMP B-TREE queries (intercept via EXPLAIN on actual SQL).
    seen_sql: list[str] = []
    orig_query = store._query

    def _recording_query(sql: str, params: tuple[Any, ...] = ()):
        seen_sql.append(sql)
        return orig_query(sql, params)

    store._query = _recording_query  # type: ignore[method-assign]
    found = store.latest_hold("perf-latest", model="gpt-4o", headers={})
    assert found is not None and found.pending_id == "active-top"
    assert seen_sql
    reader = guard_sqlite._reader(guard_sqlite._key(db_path), (pending_mod._ensure_schema,))
    for sql in seen_sql:
        assert "ORDER BY" not in sql.upper(), sql
        plan = " | ".join(
            str(r[3])
            for r in reader.execute(f"EXPLAIN QUERY PLAN {sql}", ("perf-latest",)).fetchall()
        )
        assert "TEMP B-TREE" not in plan.upper(), (sql, plan)


# =========================================================================
# DR-2 R28 regression tests (P1-1..P1-4, P2-1..P2-3)
# =========================================================================


def _row_status(db_path: Path, pending_id: str) -> str:
    with closing(sqlite3.connect(db_path)) as db:
        row = db.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (pending_id,)
        ).fetchone()
    return str(row[0]) if row else ""


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("durable", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "shape",
    ["leading_directive_only", "interior_directive_only", "leading_directive_with_detail"],
)
def test_dr2_r28_p1_directive_only_blocks_normalized_supersession(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, durable: str, shape: str
):
    """R28 P1-1: Directive-only blocks are dropped consistently in supersession digests and offsets."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    model = "gpt-4o"
    r = rig(None)

    base_hist = [
        {"role": "user", "content": "R28 P1-1 context " + ("x" * 40_000)},
        {"role": "assistant", "content": "ok"},
    ]
    if shape == "leading_directive_only":
        hold_blocks = [
            {"type": "text", "text": "[TPK: reason=original]"},
            {"type": "text", "text": "Analyze report alpha."},
        ]
        stripped_msgs = [{"role": "user", "content": "Analyze report alpha."}]
    elif shape == "interior_directive_only":
        hold_blocks = [
            {"type": "text", "text": "Analyze report alpha."},
            {"type": "text", "text": "[TPK: reason=original]"},
            {"type": "text", "text": "Include appendix delta."},
        ]
        stripped_msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Analyze report alpha."},
                    {"type": "text", "text": "Include appendix delta."},
                ],
            }
        ]
    else:
        hold_blocks = [
            {"type": "text", "text": "[TPK: reason=original]"},
            {"type": "text", "text": "Analyze report alpha."},
            {"type": "text", "text": "Include appendix delta."},
        ]
        stripped_msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Analyze report alpha."},
                    {"type": "text", "text": "Include appendix delta."},
                ],
            }
        ]

    req_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": hold_blocks}],
    }
    pid_a = _error(r.post(req_a))["pending_id"]
    cancel_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {"role": "user", "content": [*hold_blocks, {"type": "text", "text": "no"}]},
        ],
    }
    cancel_resp = r.post(cancel_a)
    assert cancel_resp.status_code == 200
    assert _row_status(r.dir / "guard.db", pid_a) == "discarded"

    # Without replacement hold: retrying with [TPK: allow=session] must NOT create a persistent grant.
    if shape == "leading_directive_only":
        grant_retry = {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *base_hist,
                *stripped_msgs,
                {"role": "user", "content": "[TPK: allow=session] Draft A."},
            ],
        }
        grant_resp = r.post(grant_retry)
        assert grant_resp.status_code == 402
        assert r.sent == []
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            grant_count = db.execute("SELECT COUNT(*) FROM context_approvals").fetchone()[0]
        assert grant_count == 0

    # Create unrelated hold B, then retry stripped question + [yes] -> must preserve B.
    req_b = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Unrelated hold B."}],
    }
    pid_b = _error(r.post(req_b))["pending_id"]
    assert pid_b != pid_a
    retry_yes = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, *stripped_msgs, {"role": "user", "content": "yes"}],
    }
    retry_resp = r.post(retry_yes)
    assert retry_resp.status_code == 402
    assert _row_status(r.dir / "guard.db", pid_b) == "pending"
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("durable", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r28_p2_pre_r28_raw_m2_upgrade_recovery_after_directive_removal(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, durable: str
):
    """R28 P1-2: Pre-R28 raw m2: supersession row protects B when retry omits the directive."""
    from tokenpak.proxy.tokenpak_guard._transition import modality_turn_identity
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    model = "gpt-4o"
    r = rig(None)

    base_hist = [
        {"role": "user", "content": "R28 P1-2 context " + ("x" * 40_000)},
        {"role": "assistant", "content": "ok"},
    ]
    req_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {"role": "user", "content": "Preface note."},
            {"role": "user", "content": "[TPK: reason=original] Question A."},
        ],
    }
    pid_a = _error(r.post(req_a))["pending_id"]

    # Simulate exact 9d5f9270 cancellation persisting ONLY raw m2: digest (with directive text).
    raw_cancel_9d = json.dumps(
        {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *base_hist,
                {"role": "user", "content": "Preface note."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[TPK: reason=original] Question A."},
                        {"type": "text", "text": "no"},
                    ],
                },
            ],
        }
    ).encode()
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None
    raw_m2_lead = modality_turn_identity(
        raw_cancel_9d, up_to_trailing_part=2, normalize_directives=False
    )
    approvals = ContextApprovals(store.path)
    approvals.cancel_hold(
        scope_key(hold_a.session_id, "", {}),
        scope_key(hold_a.session_id, model, {}),
        session_id=hold_a.session_id,
        pending_id=pid_a,
        revoke=True,
        superseded_lead=(raw_m2_lead, 2),
    )
    assert _row_status(r.dir / "guard.db", pid_a) == "discarded"

    req_b = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Unrelated hold B."}],
    }
    pid_b = _error(r.post(req_b))["pending_id"]

    # Split retry omitting directive: [Preface] -> [A] -> [yes]
    split_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {"role": "user", "content": "Preface note."},
            {"role": "user", "content": "Question A."},
            {"role": "user", "content": "yes"},
        ],
    }
    resp1 = r.post(split_retry)
    assert resp1.status_code == 402
    assert _row_status(r.dir / "guard.db", pid_b) == "pending"
    assert r.sent == []

    # Regrouped retry omitting directive: [Preface, A] -> [yes]
    regrouped_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Preface note."},
                    {"type": "text", "text": "Question A."},
                ],
            },
            {"role": "user", "content": "yes"},
        ],
    }
    resp2 = r.post(regrouped_retry)
    assert resp2.status_code == 402
    assert _row_status(r.dir / "guard.db", pid_b) == "pending"
    assert r.sent == []

    # Estimate-only on retry must perform ZERO durable writes.
    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)
    est_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {"role": "user", "content": "Preface note."},
            {"role": "user", "content": "Question A."},
            {"role": "user", "content": "[TPK: estimate=on]"},
        ],
    }
    est_resp = r.post(est_retry)
    assert est_resp.status_code == 200
    assert est_resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert _table_snapshot(db_path) == before
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("durable", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("kind", ["text", "media_image"])
def test_dr2_r28_p3_legacy_d49e1636_bridge_survives_preface_regrouping(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, durable: str, kind: str
):
    """R28 P1-3: Legacy d49e1636 bridge recovers offset 2 for both [Preface]->[A]->[yes] and [Preface, A]->[yes]."""
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.intent import approval_turn
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore
    from tokenpak.proxy.tokenpak_guard.usage_anchor import _prefixes, _shape

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    model = "gpt-4o"
    r = rig(None)

    base_hist = [
        {"role": "user", "content": "R28 P1-3 context " + ("x" * 40_000)},
        {"role": "assistant", "content": "ok"},
    ]
    if kind == "media_image":
        a_block: dict[str, Any] = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": "R28P13IMAGEA" * 20,
            },
        }
        a_msg: dict[str, Any] = {"role": "user", "content": [a_block]}
        cancel_last: dict[str, Any] = {
            "role": "user",
            "content": [a_block, {"type": "text", "text": "no"}],
        }
    else:
        a_block = {"type": "text", "text": "Prefaced question A."}
        a_msg = {"role": "user", "content": "Prefaced question A."}
        cancel_last = {
            "role": "user",
            "content": [a_block, {"type": "text", "text": "no"}],
        }

    req_a = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Preface block."}, a_msg],
    }
    pid_a = _error(r.post(req_a))["pending_id"]
    store = PendingStore(str(r.dir / "guard.db"))
    hold_a = store.get_by_id(pid_a)
    assert hold_a is not None

    # Seed exact d49e1636 cancellation record: media: or approval_turn(raw, 0) with local_offset=1.
    raw_cancel = json.dumps(
        {
            "model": model,
            "max_tokens": 64,
            "messages": [*base_hist, {"role": "user", "content": "Preface block."}, cancel_last],
        }
    ).encode()
    if kind == "media_image":
        _, _, hist = _shape(raw_cancel)
        truncated = [*hist[:-1], {**hist[-1], "content": hist[-1]["content"][:1]}]
        prefs = _prefixes(truncated, set(), skip_background=True)
        legacy_lead = f"media:{prefs[max(prefs)].digest.hex()}"
    else:
        legacy_lead = approval_turn(raw_cancel, 0)
    approvals = ContextApprovals(store.path)
    approvals.cancel_hold(
        scope_key(hold_a.session_id, "", {}),
        scope_key(hold_a.session_id, model, {}),
        session_id=hold_a.session_id,
        pending_id=pid_a,
        revoke=True,
        superseded_lead=(legacy_lead, 1),
    )

    req_b = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Unrelated hold B."}],
    }
    pid_b = _error(r.post(req_b))["pending_id"]

    # Representation 1 (regrouped, tested FIRST before any backfill): [Preface, A] -> [yes]
    regrouped_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [{"type": "text", "text": "Preface block."}, a_block],
            },
            {"role": "user", "content": "yes"},
        ],
    }
    assert r.post(regrouped_retry).status_code == 402
    assert _row_status(r.dir / "guard.db", pid_b) == "pending"
    assert r.sent == []

    # Representation 2: [Preface] -> [A] -> [yes]
    split_retry = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {"role": "user", "content": "Preface block."},
            a_msg,
            {"role": "user", "content": "yes"},
        ],
    }
    assert r.post(split_retry).status_code == 402
    assert _row_status(r.dir / "guard.db", pid_b) == "pending"
    assert r.sent == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("durable", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r28_p4_longer_superseded_question_beats_shorter_active_hold(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, durable: str
):
    """R28 P1-4: Longer cancelled [A, detail] (offset 2) beats shorter active hold [A] (offset 1)."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    model = "gpt-4o"
    r = rig(None)

    base_hist = [
        {"role": "user", "content": "R28 P1-4 context " + ("x" * 40_000)},
        {"role": "assistant", "content": "ok"},
    ]
    # 1) Hold and cancel longer [A, detail].
    req_long = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Question A."},
                    {"type": "text", "text": "Extra detail block."},
                ],
            },
        ],
    }
    pid_long = _error(r.post(req_long))["pending_id"]
    cancel_long = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Question A."},
                    {"type": "text", "text": "Extra detail block."},
                    {"type": "text", "text": "no"},
                ],
            },
        ],
    }
    assert r.post(cancel_long).status_code == 200
    assert _row_status(r.dir / "guard.db", pid_long) == "discarded"

    # 2) Create shorter replacement hold [A].
    req_short = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Question A."}],
    }
    pid_short = _error(r.post(req_short))["pending_id"]

    # 3) All three representations of cancelled [A, detail] + yes must preserve shorter [A].
    retries = [
        # [A, detail, yes]
        {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *base_hist,
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Question A."},
                        {"type": "text", "text": "Extra detail block."},
                        {"type": "text", "text": "yes"},
                    ],
                },
            ],
        },
        # [A] -> [detail] -> [yes]
        {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *base_hist,
                {"role": "user", "content": "Question A."},
                {"role": "user", "content": "Extra detail block."},
                {"role": "user", "content": "yes"},
            ],
        },
        # [A, detail] -> [yes]
        {
            "model": model,
            "max_tokens": 64,
            "messages": [
                *base_hist,
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Question A."},
                        {"type": "text", "text": "Extra detail block."},
                    ],
                },
                {"role": "user", "content": "yes"},
            ],
        },
    ]
    for retry in retries:
        resp = r.post(retry)
        assert resp.status_code == 402
        assert _row_status(r.dir / "guard.db", pid_short) == "pending"
        assert r.sent == []

    # 4) Positive control (converse): cancel shorter [C], hold longer [C, extra], approve [C, extra, yes].
    assert (
        r.post(
            {**req_short, "messages": [*base_hist, {"role": "user", "content": "no"}]}
        ).status_code
        == 200
    )
    req_c_short = {
        "model": model,
        "max_tokens": 64,
        "messages": [*base_hist, {"role": "user", "content": "Question C."}],
    }
    pid_c_short = _error(r.post(req_c_short))["pending_id"]
    cancel_c = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Question C."},
                    {"type": "text", "text": "no"},
                ],
            },
        ],
    }
    assert r.post(cancel_c).status_code == 200
    assert _row_status(r.dir / "guard.db", pid_c_short) == "discarded"

    req_c_long = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Question C."},
                    {"type": "text", "text": "Follow-up detail C."},
                ],
            },
        ],
    }
    pid_c_long = _error(r.post(req_c_long))["pending_id"]
    approve_c_long = {
        "model": model,
        "max_tokens": 64,
        "messages": [
            *base_hist,
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Question C."},
                    {"type": "text", "text": "Follow-up detail C."},
                    {"type": "text", "text": "yes"},
                ],
            },
        ],
    }
    ok_resp = r.post(approve_c_long)
    assert ok_resp.status_code == 200
    assert _row_status(r.dir / "guard.db", pid_c_long) == "consumed"
    assert len(r.sent) == 1


def test_dr2_r28_p5_latest_hold_consistent_read_on_concurrent_discard(tmp_path: Path):
    """R28 P2-1: PendingStore.latest_hold() never returns a discarded row on concurrent discard."""
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    store = PendingStore(str(tmp_path / "consistent_latest.db"))
    held = store.store(
        session_id="race-sess",
        body=b'{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}]}',
        headers={},
        target_url="https://api.openai.com/v1/chat/completions",
        provider="openai",
        model="gpt-4o",
        projected_tokens=1000,
        projected_cost_usd=0.01,
        ttl_seconds=600,
    )

    orig_query = store._query
    calls = {"n": 0}

    def _race_query(sql: str, params: tuple[Any, ...] = ()):
        rows = orig_query(sql, params)
        calls["n"] += 1
        if calls["n"] == 1:
            # Deterministically discard the winning row between query 1 and query 2.
            assert store.discard(held.pending_id)
        return rows

    store._query = _race_query  # type: ignore[method-assign]
    found = store.latest_hold("race-sess", model="gpt-4o", headers={})
    # Either consistent snapshot (status=='pending') OR revalidate+retry (None); NEVER 'discarded'.
    assert found is None or found.status in ("pending", "expired"), (
        f"latest_hold returned settled status={found.status!r}"
    )
    # Subsequent lookup must observe the discard cleanly.
    store._query = orig_query  # type: ignore[method-assign]
    assert store.latest_hold("race-sess", model="gpt-4o", headers={}) is None


@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("expired", [False, True], ids=["active", "expired"])
@pytest.mark.parametrize("order", ["estimate_first", "image_first"])
def test_dr2_r28_p6_cross_model_emptied_estimate_with_sibling_media(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, expired: bool, order: str
):
    """R28 P2-2: Cross-model [Q]->[allow=once go]->[estimate=on, image] returns 200 estimate (0 DB writes)."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))
    hold_req = _request("[TPK: max=1k_tokens] Cross-model media estimate.", model="gpt-4o")
    pid = _error(r.post(hold_req))["pending_id"]
    if expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute(
                "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                (time.time() - 60, pid),
            )
            db.commit()

    db_path = r.dir / "guard.db"
    before = _table_snapshot(db_path)
    img_block = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgoAAA=="},
    }
    est_block = {"type": "text", "text": "[TPK: estimate=on]"}
    tail_blocks = [est_block, img_block] if order == "estimate_first" else [img_block, est_block]

    active["on"] = True
    req = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [
            *hold_req["messages"],
            {"role": "user", "content": "[TPK: allow=once] go"},
            {"role": "user", "content": tail_blocks},
        ],
    }
    resp = r.post(req)
    assert resp.status_code == 200, resp.text[:300]
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert _table_snapshot(db_path) == before


def test_dr2_r28_p7_linear_prefix_lookup_and_single_pass_legacy_media_hashing(
    tmp_path: Path, monkeypatch
):
    """R28 P2-3: Legacy media lookup hashes each attachment <= 1x; modern lookup scales linearly."""
    import hashlib

    from tokenpak.proxy.tokenpak_guard._transition import (
        modality_turn_identity,
        resolve_superseded_flat_offset,
    )
    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key

    approvals = ContextApprovals(tmp_path / "r28_perf.db")

    # Part (a): 1 earlier 512 KiB image + 64 trailing 512 KiB image messages + unmatched legacy media: row.
    sess_media = "r28-legacy-media-perf"
    key_media = scope_key(sess_media, "", {})
    approvals.mark_superseded_lead(key_media, "media:" + ("a" * 64), 1)
    earlier_blob = "E" * (512 * 1024)
    msgs: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": earlier_blob},
                }
            ],
        },
        {"role": "assistant", "content": "ok"},
    ]
    for i in range(64):
        msgs.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": f"{i:04d}" + ("T" * (512 * 1024 - 4)),
                        },
                    }
                ],
            }
        )
    media_body = json.dumps({"model": "gpt-4o", "messages": msgs}).encode()

    orig_sha256 = hashlib.sha256
    earlier_hits = {"n": 0}
    total_large = {"n": 0}
    earlier_marker = b"E" * 1024

    class _CountingHash:
        def __init__(self, inner):
            self._inner = inner

        def update(self, data):
            if len(data) >= 256 * 1024:
                total_large["n"] += 1
                if earlier_marker in data:
                    earlier_hits["n"] += 1
            return self._inner.update(data)

        def copy(self):
            return _CountingHash(self._inner.copy())

        def digest(self):
            return self._inner.digest()

        def hexdigest(self):
            return self._inner.hexdigest()

    monkeypatch.setattr(hashlib, "sha256", lambda *a, **k: _CountingHash(orig_sha256(*a, **k)))
    assert resolve_superseded_flat_offset(approvals, sess_media, {}, media_body, "") == 0
    assert earlier_hits["n"] <= 1, f"earlier attachment hashed {earlier_hits['n']} times"
    assert total_large["n"] <= 65, (
        f"expected <= 1 hash per attachment (<=65), got {total_large['n']}"
    )
    monkeypatch.setattr(hashlib, "sha256", orig_sha256)

    # Part (b): Modern-only lookup scales linearly across 512 -> 1024 -> 2048 -> 4096 user messages.
    timings: dict[int, float] = {}
    for n in (512, 1024, 2048, 4096):
        sess_n = f"r28-modern-linear-{n}"
        key_n = scope_key(sess_n, "", {})
        body_n = json.dumps(
            {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": f"msg-{i}"} for i in range(n)],
            }
        ).encode()
        lead_n = modality_turn_identity(
            body_n, up_to_trailing_part=n - 1, normalize_directives=True
        )
        approvals.mark_superseded_lead(key_n, lead_n, n - 1)
        # Warm once, then measure median of 3 calls.
        assert resolve_superseded_flat_offset(approvals, sess_n, {}, body_n, "") == n - 1
        samples = []
        for _ in range(3):
            t0 = time.perf_counter()
            got = resolve_superseded_flat_offset(approvals, sess_n, {}, body_n, "")
            samples.append(time.perf_counter() - t0)
            assert got == n - 1
        timings[n] = sorted(samples)[1]

    ratio = timings[4096] / max(timings[1024], 1e-6)
    assert ratio < 8.5, (
        f"modern-only lookup grew super-linearly: timings={timings}, ratio={ratio:.2f}"
    )
    assert timings[4096] < 0.25, f"modern-only 4096-msg lookup too slow: {timings}"
