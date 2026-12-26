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
