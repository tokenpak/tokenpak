# SPDX-License-Identifier: Apache-2.0
"""Regression tests for SGR-05 post-1.38.0 TokenPakGuard follow-ups (items 1–5, 7–9).

(Item 6 is an installation-rehearsal operational note with no code change.)

Covers:
  1. ``held_route._replay_pause`` guard on ``None`` / empty ``held_route``.
  2. Replaced ``evaluate`` + open hold + new costly request: makes no new hold
     and uses no approval.
  3. Replaced ``evaluate`` enforced reroute pause when reply and held request
     have different models.
  4. Held-request reroute forecast failure in ``enforce`` mode: history-free
     fallback (``db_path=None``) when ``MONITOR_DB`` is unusable, and explicit
     ``[TPK: allow=once reroute=skip]`` recovery guidance if forecast still raises.
  5. Cache invalidator ``_ci_record`` runs after held-request reroute pause so
     unsent pauses never record false cache-change telemetry.
  7. Replaced ``evaluate`` + hook rewriting an unclear reply to ``yes``:
     built-in ``evaluate`` sees the original user reply, so ``off``, ``advise``,
     and ``enforce`` all ask again (``reprompt``) and send nothing, matching
     1.37.1, while genuine approvals and destination checks still apply
     (modeled on ``check176-rewrite-without-skip.py``,
     ``check167-replaced-evaluate-findings.py``, and ``check167-route.py``).
  8. Passthrough replacement ``evaluate`` + ``enforce`` + open hold: a short
     ``yes`` is NOT paused for the unreleased held request.
  9. Held-request reroute pauses emit ``X-TokenPak-Reroute*`` and
     ``X-TokenPak-Reroute-Mode: enforce`` headers consistently with fresh pauses
     (without ``X-TokenPak-Reroute-Handoff-Path``).
"""

from __future__ import annotations

import contextvars
import gzip
import json
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import (
    SOFT,
    _error,
    _isolated,  # noqa: F401
    _replace_history,
    _request,
    _Rig,
    _wrap_evaluate,
)
from tokenpak.proxy import config, held_route, reroute
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard.contracts import PendingRequest

pytestmark = pytest.mark.needs_proxy

REROUTE = reroute.ERR_REROUTE_RECOMMENDED
ROUTE_MISMATCH = "tokenpak_guard_replay_route_mismatch"
REPROMPT = "tokenpak_spend_guard_reprompt"


@pytest.fixture
def rig(tmp_path: Path):
    made: list[_Rig] = []

    def make(hook: Callable[..., Any] | None = None) -> _Rig:
        made.append(_Rig(tmp_path, hook))
        return made[-1]

    yield make
    for item in made:
        item.close()


# ---------------------------------------------------------------------------
# Item 1: _replay_pause guards None / empty stored held_route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored_route", ["", None], ids=["empty", "none"])
def test_item1_replay_pause_guards_empty_or_none_held_route(
    monkeypatch: pytest.MonkeyPatch, stored_route: Any
):
    """``_replay_pause`` handles empty or ``None`` ``held_route`` without crashing."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    body = json.dumps(_request()).encode()
    held = PendingRequest(
        pending_id="tpg_item1_unit",
        session_id="sess-item1",
        created_at=time.time(),
        expires_at=time.time() + 600,
        request_hash="hash-item1",
        provider="openai",
        model="gpt-4o",
        projected_tokens=25_000,
        projected_cost_usd=0.25,
        raw_request_blob=body,
        raw_request_headers={},
        target_url="https://api.openai.com/v1/chat/completions",
        held_route=stored_route,
    )
    advice: dict[str, str] = {}
    outcome = held_route._replay_pause(held, body, None, advice, lambda: None)
    assert outcome is not None
    assert outcome.kind == "block"
    assert outcome.http_status == 402
    assert outcome.pending_id == "tpg_item1_unit"
    payload = json.loads(outcome.response_body or b"{}")["error"]
    assert payload["type"] == REROUTE
    assert payload["bypass_directive"] == "[TPK: allow=once reroute=skip]"
    assert advice["X-TokenPak-Reroute"] == "reroute"
    assert advice["X-TokenPak-Reroute-Mode"] == "enforce"


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        ("__unset__", '["", "", {}]'),
        ("", ""),
        (None, None),
        (
            '["/v1/chat/completions", "https://api.openai.com/v1/chat/completions", {}]',
            '["/v1/chat/completions", "https://api.openai.com/v1/chat/completions", {}]',
        ),
        (
            '["/v1/chat/completions", "https://api.openai.com/v1/chat/completions", {}, "reroute=skip"]',
            '["/v1/chat/completions", "https://api.openai.com/v1/chat/completions", {}]',
        ),
    ],
    ids=["unset", "empty", "none", "without-skip", "with-skip"],
)
def test_item1_forget_spent_skip_handles_unset_empty_none_and_populated(
    initial: Any, expected: Any
):
    """``_forget_spent_skip`` guards unset/empty/None HELD_ROUTE and drops only a trailing skip."""
    from tokenpak.proxy.tokenpak_guard.pending import HELD_ROUTE

    def run() -> Any:
        if initial != "__unset__":
            HELD_ROUTE.set(initial)
        held_route._forget_spent_skip()
        return HELD_ROUTE.get()

    # An earlier test can leave a route in the context of this thread.
    assert contextvars.Context().run(run) == expected


# ---------------------------------------------------------------------------
# Item 2: Replaced evaluate + open hold + new costly request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("replacement", ["wrapped", "passthrough"])
@pytest.mark.parametrize(
    "prompt",
    [
        "Write a brand new poem about winter snow.",
        "[TPK: max=$5] Write a brand new poem about winter snow.",
    ],
    ids=["plain", "max-ceiling"],
)
def test_item2_replaced_evaluate_new_costly_request_with_open_hold(
    rig, monkeypatch: pytest.MonkeyPatch, replacement: str, prompt: str
):
    """A new costly request under an open hold creates no new hold and uses no approval."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    first = _error(r.post(_request()))
    assert first["type"] == SOFT
    initial_ids = r.rows("pending_requests", "pending_id")
    initial_uses = sorted(r.rows("expired_approval_uses", "reply_hash"))
    assert len(initial_ids) == 1

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    if replacement == "wrapped":
        _wrap_evaluate(monkeypatch)
    else:
        monkeypatch.setattr(
            guard,
            "evaluate",
            lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
        )

    resp = r.post(_request(prompt))
    error = _error(resp)
    expected_type = REPROMPT if replacement == "wrapped" else REROUTE
    assert error["type"] == expected_type
    assert r.sent == []
    assert r.holds == ["pending"]
    assert r.rows("pending_requests", "pending_id") == initial_ids
    assert sorted(r.rows("expired_approval_uses", "reply_hash")) == initial_uses
    assert r.rows("context_approvals", "scope_key") == []


# ---------------------------------------------------------------------------
# Item 3: Replaced evaluate enforced pause across different models
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("short_reply", [True, False], ids=["short-yes", "long-yes"])
@pytest.mark.parametrize("durable", ["0", "1"], ids=["standard", "durable"])
def test_item3_wrapped_enforced_pause_when_reply_and_hold_models_differ(
    rig, monkeypatch: pytest.MonkeyPatch, short_reply: bool, durable: str
):
    """A wrapped reply on another inbound model pauses on the held model's forecast."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def to_gpt_4o(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig()
    original = _request(model="gpt-4o")
    first = _error(r.post(original))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r.proxy.request_hook = to_gpt_4o
    if short_reply:
        reply = _request(model="gpt-4o-mini", messages=[{"role": "user", "content": "yes"}])
    else:
        reply = _request(model="gpt-4o-mini")
        reply["messages"].append({"role": "user", "content": "yes"})

    resp = r.post(reply)
    error = _error(resp)
    assert error["type"] == REROUTE
    assert error["pending_id"] == first["pending_id"]
    assert "[TPK: allow=once reroute=skip]" in error["message"]
    assert error["bypass_directive"] == "[TPK: allow=once reroute=skip]"
    assert resp.headers["X-TokenPak-Reroute"] == "reroute"
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert "X-TokenPak-Reroute-Handoff-Path" not in resp.headers
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert r.rows("budget_reservations", "status") == []

    # Combined continuation on the different inbound model releases the hold once.
    if short_reply:
        reply["messages"][0]["content"] = "[TPK: allow=once reroute=skip] continue"
    else:
        reply["messages"][-1]["content"] = "[TPK: allow=once reroute=skip] continue"
    assert r.post(reply).status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


# ---------------------------------------------------------------------------
# Item 4: Forecast failure on held request in enforce mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True])
def test_item4_unusable_monitor_db_falls_back_to_history_free_pause(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """Unusable MONITOR_DB path falls back to db_path=None and emits normal pause with way out."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    first = _error(r.post(_request()))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    def unavailable():
        raise PermissionError("monitor directory unavailable")

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.delattr(config, "MONITOR_DB", raising=False)
    monkeypatch.setattr(config, "_resolve_monitor_db", unavailable)

    reply = _request(messages=[{"role": "user", "content": "yes"}])
    resp = r.post(reply)
    error = _error(resp)
    assert error["type"] == REROUTE
    assert error["pending_id"] == first["pending_id"]
    assert "[TPK: allow=once reroute=skip]" in error["message"]
    assert error["bypass_directive"] == "[TPK: allow=once reroute=skip]"
    assert resp.headers["X-TokenPak-Reroute"] == "reroute"
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])

    # Following the named recovery action releases the hold cleanly.
    skip_reply = _request(
        messages=[{"role": "user", "content": "[TPK: allow=once reroute=skip] continue"}]
    )
    assert r.post(skip_reply).status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


@pytest.mark.parametrize("wrapped", [False, True])
def test_item4_forecast_exception_names_combined_skip_way_out(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """If ``evaluate_reroute`` itself raises in enforce mode, 402 names the way out."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    first = _error(r.post(_request()))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("sensitive internal forecast detail")

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(reroute, "evaluate_reroute", boom)

    reply = _request(messages=[{"role": "user", "content": "yes"}])
    resp = r.post(reply)
    error = _error(resp)
    assert error["pending_id"] == first["pending_id"]
    assert "[TPK: allow=once reroute=skip]" in error["message"]
    assert error["bypass_directive"] == "[TPK: allow=once reroute=skip]"
    assert "sensitive internal forecast detail" not in resp.text
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])

    # The named way out actually works even while evaluate_reroute raises.
    skip_reply = _request(
        messages=[{"role": "user", "content": "[TPK: allow=once reroute=skip] continue"}]
    )
    assert r.post(skip_reply).status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


# ---------------------------------------------------------------------------
# Item 5: _ci_record does not fire on an enforced held-request reroute pause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True])
def test_item5_enforced_held_pause_records_no_cache_invalidation(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """A paused approval sends nothing, so cache invalidation telemetry must not fire."""
    from tokenpak.proxy import cache_invalidator

    if wrapped:
        _wrap_evaluate(monkeypatch)
    queued: list[Any] = []
    monkeypatch.setattr(
        cache_invalidator,
        "_submit_cache_invalidator_events",
        lambda *args: queued.append(args[-1]),
    )
    cache = cache_invalidator._get_session_cache()
    cache._cache.clear()

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    # First, send a baseline request with tools so the session cache has a signature.
    baseline_tools = {
        "tool_choice": "auto",
        "tools": [{"type": "function", "function": {"name": "search"}}],
    }
    small = _request(messages=[{"role": "user", "content": "hello"}], **baseline_tools)
    assert r.post(small).status_code == 200
    assert queued == []
    before_sigs = dict(cache._cache)
    assert before_sigs  # Baseline request was recorded.

    # Hold a costly request with changed tools (held, never sent -> no cache event).
    changed_tools = {
        "tool_choice": "none",
        "tools": [{"type": "function", "function": {"name": "other"}}],
    }
    assert _error(r.post(_request(**changed_tools)))["type"] == SOFT
    assert queued == []
    assert dict(cache._cache) == before_sigs

    # Now enable enforce and send a short approval (different tools / no tools).
    # It pauses on the held request — ZERO cache-change events and cache untouched!
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    short_yes = _request(messages=[{"role": "user", "content": "yes"}])
    assert _error(r.post(short_yes))["type"] == REROUTE
    assert queued == []
    assert dict(cache._cache) == before_sigs
    assert (r.holds, len(r.sent)) == (["pending"], 1)

    # Releasing the hold with the combined skip DOES send and records the real change.
    skip = _request(messages=[{"role": "user", "content": "[TPK: allow=once reroute=skip] go"}])
    assert r.post(skip).status_code == 200
    assert (r.holds, len(r.sent)) == (["consumed"], 2)
    assert len(queued) == 1
    by_type = {ev.event_type: ev for ev in queued[0]}
    assert by_type["tool_choice_changed"].after_value == '"none"'


# ---------------------------------------------------------------------------
# Item 7: Replaced evaluate + hook rewriting unclear reply to "yes"
# (Modeled directly on check176-rewrite-without-skip.py,
#  check167-replaced-evaluate-findings.py test_f1, and check167-route.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply_text",
    ["maybe", "What is next?", "[TPK: reroute=skip] What is next?"],
    ids=["maybe", "what-is-next", "skip-what-is-next"],
)
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
def test_item7_f1_rewritten_unclear_reply_reprompts_and_sends_nothing_in_all_modes(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, mode: str, reply_text: str
):
    """A hook rewriting an unclear reply to 'yes' never releases a hold in any mode."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not calls["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "yes"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    first = _error(r.post(_request()))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": reply_text},
        ]
    )
    resp = r.post(reply)
    error = _error(resp)
    assert error["type"] == REPROMPT
    assert error["pending_id"] == first["pending_id"]
    assert stored not in r.sent
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("reply_text", ["no", "[TPK: cancel]"])
def test_item7_rewritten_negative_reply_still_cancels_hold_in_all_modes(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str, reply_text: str
):
    """A negative/cancel reply rewritten to 'yes' by a hook still cancels, never sends."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not calls["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "yes"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    assert _error(r.post(_request()))["type"] == SOFT

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": reply_text},
        ]
    )
    resp = r.post(reply)
    assert resp.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["discarded"], [], [])


@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
def test_item7_legitimate_approval_still_works_when_hook_transforms_reply(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str
):
    """Legitimate 'yes' and '[TPK: allow=once reroute=skip]' still work with a transform hook."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}

    def prefix_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not calls["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "[VAULT_CTX] " + data["messages"][-1]["content"]
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(prefix_hook)
    first = _error(r.post(_request()))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    yes_reply = _request(messages=[{"role": "user", "content": "yes"}])
    resp = r.post(yes_reply)
    if mode == "enforce":
        error = _error(resp)
        assert error["type"] == REROUTE
        assert error["pending_id"] == first["pending_id"]
        assert resp.headers["X-TokenPak-Reroute"] == "reroute"
        assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
        assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
        skip_reply = _request(
            messages=[{"role": "user", "content": "[TPK: allow=once reroute=skip] continue"}]
        )
        resp2 = r.post(skip_reply)
        assert resp2.status_code == 200
        assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])
    else:
        assert resp.status_code == 200
        assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])
        if mode == "advise":
            assert resp.headers["X-TokenPak-Reroute"] == "reroute"
            assert resp.headers["X-TokenPak-Reroute-Mode"] == "advise"


_ROUTE_TEXT = {
    "unclear": "[TPK: reroute=skip] What is next?",
    "plain question": "What is next?",
    "yes": "yes",
}


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("rewrite", [True, False])
@pytest.mark.parametrize("change", ["url", "key", "none"])
@pytest.mark.parametrize("text", list(_ROUTE_TEXT))
def test_item7_route_destination_check_all_check167_scenarios(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool, rewrite: bool, change: str, text: str
):
    """All 36 ``check167-route.py`` scenarios match built-in behavior and keep route checks."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}
    rep = _replace_history("yes")

    def hook(body: bytes, model: str, trace: Any) -> tuple[bytes, int, int, int]:
        return rep(body, model, trace) if calls["on"] and rewrite else (body, 100, 100, 0)

    r = rig(hook)
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    calls["on"] = True
    extra_headers: dict[str, str] = {}
    if change == "url":
        r.url = r.url + "?other=1"
    elif change == "key":
        extra_headers = {"X_Api_Key": "another"}

    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": _ROUTE_TEXT[text]},
        ]
    )
    resp = r.post(reply, **extra_headers)

    if text != "yes":
        assert _error(resp)["type"] == REPROMPT
        assert (r.holds, r.sent) == (["pending"], [])
    elif change == "url":
        assert _error(resp)["type"] == ROUTE_MISMATCH
        assert (r.holds, r.sent) == (["pending"], [])
    else:
        # change == "none" or extra X-Api-Key alongside matching Authorization credential
        assert resp.status_code == 200
        assert (r.holds, r.sent) == (["consumed"], [stored])


@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("change", ["url", "cred-kind"])
@pytest.mark.parametrize(
    ("reply_text", "expected_error"),
    [
        ("[TPK: reroute=skip] What is next?", REPROMPT),
        ("yes", ROUTE_MISMATCH),
        ("[TPK: allow=once reroute=skip] continue", ROUTE_MISMATCH),
    ],
    ids=["unclear-reprompt", "yes-mismatch", "combined-mismatch"],
)
def test_item7_destination_check_and_reprompt_in_all_reroute_modes(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    change: str,
    reply_text: str,
    expected_error: str,
):
    """Unclear replies reprompt; genuine approvals refuse destination mismatch in every mode."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not calls["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "yes"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    assert _error(r.post(_request()))["type"] == SOFT

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    extra_headers: dict[str, str] = {}
    if change == "url":
        r.url = r.url + "?other=1"
    else:
        extra_headers = {"Authorization": "Bearer sk-" + "proj-" + "different" * 4}

    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": reply_text},
        ]
    )
    resp = r.post(reply, **extra_headers)
    assert _error(resp)["type"] == expected_error
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


# ---------------------------------------------------------------------------
# Item 8: Passthrough replacement evaluate must NOT get held request's pause
# (Modeled directly on check167-replaced-evaluate-findings.py test_f2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("reply", ["yes", "no", "What is next?"])
def test_item8_f2_passthrough_evaluate_sends_short_reply_without_held_pause(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str, reply: str
):
    """A passthrough replacement that never releases the hold sends the short reply."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )
    short_req = _request(messages=[{"role": "user", "content": reply}])
    resp = r.post(short_req)
    assert resp.status_code == 200
    assert r.holds == ["pending"]
    assert len(r.sent) == 1
    assert stored not in r.sent
    assert json.loads(r.sent[0]) == short_req


def test_item8_passthrough_evaluate_still_pauses_costly_yes_on_its_own_merits(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """If a passthrough replacement forwards a costly 'yes', the costly reply itself pauses."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    first = _error(r.post(_request()))
    assert first["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )
    costly_yes = _request()
    costly_yes["messages"].append({"role": "user", "content": "yes"})
    resp = r.post(costly_yes)
    error = _error(resp)
    assert error["type"] == REROUTE
    # Paused on the new costly request (not the held pause which carries pending_id).
    assert "pending_id" not in error
    assert resp.headers["X-TokenPak-Reroute"] == "reroute"
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert (r.holds, r.sent) == (["pending"], [])


# ---------------------------------------------------------------------------
# Item 9: X-TokenPak-Reroute* headers on held-request reroute pauses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wrapped", [False, True])
def test_item9_held_pause_headers_match_fresh_pause_without_handoff_path(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """Held-request reroute pauses emit X-TokenPak-Reroute* headers matching fresh pauses."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r = rig()

    # 1. Capture headers from a fresh enforced reroute pause.
    fresh_resp = r.post(_request())
    assert _error(fresh_resp)["type"] == REROUTE
    fresh_rr_headers = {
        k.lower(): v
        for k, v in fresh_resp.headers.items()
        if k.lower().startswith("x-tokenpak-reroute")
    }
    assert fresh_rr_headers["x-tokenpak-reroute"] == "reroute"
    assert fresh_rr_headers["x-tokenpak-reroute-mode"] == "enforce"
    assert "x-tokenpak-reroute-handoff-path" in fresh_rr_headers

    # 2. Hold the same request with reroute off, then approve under enforce.
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    held_resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert _error(held_resp)["type"] == REROUTE
    held_rr_headers = {
        k.lower(): v
        for k, v in held_resp.headers.items()
        if k.lower().startswith("x-tokenpak-reroute")
    }

    expected_keys = set(fresh_rr_headers) - {"x-tokenpak-reroute-handoff-path"}
    assert set(held_rr_headers) == expected_keys
    assert "x-tokenpak-reroute-handoff-path" not in held_rr_headers
    assert held_rr_headers["x-tokenpak-reroute"] == "reroute"
    assert held_rr_headers["x-tokenpak-reroute-mode"] == "enforce"
    assert (
        held_rr_headers["x-tokenpak-reroute-cache-state"]
        == (fresh_rr_headers["x-tokenpak-reroute-cache-state"])
    )
    assert (
        held_rr_headers["x-tokenpak-reroute-savings-usd"]
        == (fresh_rr_headers["x-tokenpak-reroute-savings-usd"])
    )
    assert (
        held_rr_headers["x-tokenpak-reroute-savings-pct"]
        == (fresh_rr_headers["x-tokenpak-reroute-savings-pct"])
    )
    assert (
        held_rr_headers["x-tokenpak-reroute-drift"]
        == (fresh_rr_headers["x-tokenpak-reroute-drift"])
    )
    assert (
        held_rr_headers["x-tokenpak-reroute-break-even-turns"]
        == (fresh_rr_headers["x-tokenpak-reroute-break-even-turns"])
    )
    assert (r.holds, r.sent) == (["pending"], [])


def test_item9_mandatory_limit_on_held_replay_emits_no_reroute_headers(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """A mandatory hard stop preceding a held pause must not attach reroute headers."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "10")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert _error(resp)["type"] == "tokenpak_spend_guard_hard_blocked"
    assert not any(k.lower().startswith("x-tokenpak-reroute") for k in resp.headers)
    assert (r.holds, r.sent) == (["pending"], [])


# ---------------------------------------------------------------------------
# DR-2 review follow-ups: held-body DLP ordering, identity routing, and limits
# ---------------------------------------------------------------------------

_SYNTHETIC_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"


def test_dr2_passthrough_yes_to_a_held_secret_is_refused(rig, monkeypatch: pytest.MonkeyPatch):
    """An approval of a hold with a secret is refused before any evaluator runs."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    r = rig()
    assert _error(r.post(_request(f"key={_SYNTHETIC_SECRET} audit")))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )
    short_yes = _request(messages=[{"role": "user", "content": "yes"}])
    resp = r.post(short_yes)
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "dlp_block"
    assert (r.holds, r.sent) == (["pending"], [])


def test_dr2_wrapped_matching_route_replay_blocked_by_held_dlp(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """Wrapped matching-route replay of a now-ineligible held secret blocks with 403 DLP."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    r = rig()
    assert (
        _error(r.post(_request(f"[TPK: reroute=skip] key={_SYNTHETIC_SECRET} audit")))["type"]
        == SOFT
    )

    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert resp.status_code == 403
    err = resp.json()["error"]
    assert err["type"] == "dlp_block"
    assert "No approval was used" in err["message"]
    assert (r.holds, r.sent) == (["pending"], [])


@pytest.mark.parametrize("wrapped", [False, True])
def test_dr2_held_dlp_precedes_enforced_reroute_pause_without_skip(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """Held-body DLP blocks 403 before an applicable enforced reroute pause (no reroute=skip)."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    r = rig()
    assert _error(r.post(_request(f"key={_SYNTHETIC_SECRET} audit")))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert resp.status_code == 403
    err = resp.json()["error"]
    assert err["type"] == "dlp_block"
    assert not any(k.lower().startswith("x-tokenpak-reroute") for k in resp.headers)
    if wrapped:
        assert "No approval was used" in err["message"]
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.mark.parametrize("case", ["mismatch", "legacy"])
def test_dr2_wrapped_route_mismatch_and_legacy_hold_precede_held_dlp(
    rig, monkeypatch: pytest.MonkeyPatch, case: str
):
    """Destination check and legacy-route retirement run before held-body DLP scanning."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    r = rig()
    first = _error(r.post(_request(f"key={_SYNTHETIC_SECRET} audit")))
    assert first["type"] == SOFT

    if case == "mismatch":
        r.url = r.url + "?other=1"
    else:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute("UPDATE pending_requests SET held_route = ''")
            db.commit()

    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    error = _error(resp)
    assert error["type"] == ROUTE_MISMATCH
    assert error["pending_id"] == first["pending_id"]
    assert r.sent == []
    assert r.holds == (["pending"] if case == "mismatch" else ["retired"])


def test_dr2_wrapper_synthesized_block_does_not_inherit_replay_advice_headers(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """Only the proxy's own replay refusal object receives replay reroute headers."""
    original = guard.evaluate

    def replacing_wrapper(*args: Any, **kwargs: Any) -> guard.GuardOutcome:
        outcome = original(*args, **kwargs)
        if outcome.kind == "block" and outcome.pending_id:
            return guard.GuardOutcome(
                kind="block",
                response_body=json.dumps(
                    {"error": {"type": "custom_wrapper_block", "message": "wrapper blocked"}}
                ).encode(),
                http_status=402,
            )
        return outcome

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(guard, "evaluate", replacing_wrapper)
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert _error(resp)["type"] == "custom_wrapper_block"
    assert not any(k.lower().startswith("x-tokenpak-reroute") for k in resp.headers)
    assert (r.holds, r.sent) == (["pending"], [])


@pytest.mark.parametrize(
    ("directive", "expect_max"),
    [
        ("[TPK: max=$0.0001 reroute=skip] Go on.", 0.0001),
        ("[TPK: estimate=on reroute=skip] Go on.", None),
    ],
    ids=["max-ceiling", "estimate-on"],
)
def test_dr2_passthrough_costly_reply_preserves_tip_directive_and_enforces_mandatory_limits(
    rig, monkeypatch: pytest.MonkeyPatch, directive: str, expect_max: float | None
):
    """Passthrough costly replies enforce mandatory caps without dropping tip audit metadata."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.01")
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )
    resp = r.post(_request(directive))
    if expect_max is None:
        # The built-in guard answers an estimate, and a replaced evaluate cannot send it.
        assert resp.status_code == 200
        assert "Nothing was sent." in resp.text
        assert (r.holds, r.sent) == (["pending"], [])
        return
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert (r.holds, r.sent) == (["pending"], [])
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (tip_json,) = db.execute(
            "SELECT tip_directive_json FROM spend_guard_audit ORDER BY id DESC LIMIT 1"
        ).fetchone()
    parsed = json.loads(tip_json)
    assert parsed["reroute_skip"] is True
    assert parsed["max_cost_usd"] == pytest.approx(expect_max)


def _before_decision(monkeypatch: pytest.MonkeyPatch, act: Callable[[bytes], None]) -> None:
    """Run ``act`` between the lookup of a request and its decision.

    A replaced ``evaluate`` decides, but for an estimate the built-in guard does.
    """
    evaluate, admit_final = guard.evaluate, guard.admit_final

    def replaced(body: bytes, *args: Any, **kwargs: Any) -> Any:
        act(body)
        return evaluate(body, *args, **kwargs)

    def built_in(ctx: Any, body: bytes, *args: Any, **kwargs: Any) -> Any:
        act(body)
        return admit_final(ctx, body, *args, **kwargs)

    monkeypatch.setattr(guard, "evaluate", replaced)
    monkeypatch.setattr(guard, "admit_final", built_in)


# ---------------------------------------------------------------------------
# DR-2 Round 3 regressions: concurrent hold creation & post-expiry cancellation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "hold_prompt"),
    [
        ("off", "Hold me please."),
        ("advise", "Hold me please."),
        ("enforce", "[TPK: reroute=skip] Hold me please."),
    ],
    ids=["off", "advise", "enforce-with-stored-skip"],
)
@pytest.mark.parametrize("timing", ["during-lookup", "before-evaluate"])
@pytest.mark.parametrize(
    "reply_text",
    ["maybe", "[TPK: reroute=skip] What is next?"],
    ids=["maybe", "skip-what-is-next"],
)
def test_dr2_r3_concurrent_hold_created_between_lookups_or_before_evaluate_never_replays(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    hold_prompt: str,
    timing: str,
    reply_text: str,
):
    """A hold created concurrently after initial lookup cannot be approved by rewritten 'yes'."""
    import threading

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)

    rep = _replace_history("yes")
    created_hold: list[dict[str, Any]] = []
    race_state = {"armed": False, "fired": False}

    def hook(body: bytes, model: str, trace: Any) -> tuple[bytes, int, int, int]:
        if b"Hello." in body:
            return rep(body, model, trace)
        return body, 100, 100, 0

    r = rig(hook)

    def create_concurrent_hold() -> None:
        race_state["fired"] = True
        err_holder: list[dict[str, Any]] = []

        def worker() -> None:
            err_holder.append(_error(r.post(_request(hold_prompt))))

        t = threading.Thread(target=worker)
        t.start()
        t.join(15)
        assert not t.is_alive()
        assert err_holder and err_holder[0]["type"] == SOFT
        created_hold.append(err_holder[0])

    orig_lookup = guard._evaluator_bodies
    orig_eval = guard.evaluate

    def spy_lookup(body: bytes, *args: Any, **kwargs: Any) -> Any:
        result = orig_lookup(body, *args, **kwargs)
        if (
            timing == "during-lookup"
            and race_state["armed"]
            and not race_state["fired"]
            and b"Hello." in body
        ):
            create_concurrent_hold()
        return result

    def wrapped_eval(body: bytes, *args: Any, **kwargs: Any) -> Any:
        if (
            timing == "before-evaluate"
            and race_state["armed"]
            and not race_state["fired"]
            and b"Hello." in body
        ):
            create_concurrent_hold()
        return orig_eval(body, *args, **kwargs)

    monkeypatch.setattr(guard, "_evaluator_bodies", spy_lookup)
    monkeypatch.setattr(guard, "evaluate", wrapped_eval)

    race_state["armed"] = True
    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": reply_text},
        ]
    )
    resp = r.post(reply)
    assert len(created_hold) == 1
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    error = _error(resp)
    assert error["type"] == REPROMPT
    assert error["pending_id"] == created_hold[0]["pending_id"]
    assert stored not in r.sent
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("reply_text", ["no", "[TPK: cancel]"])
@pytest.mark.parametrize("costly_reply", [False, True], ids=["short", "costly"])
def test_dr2_r3_rewritten_cancel_after_hold_expiry_cancels_and_revokes_session_grant(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    mode: str,
    reply_text: str,
    costly_reply: bool,
):
    """Rewritten 'no' or '[TPK: cancel]' after expiry still cancels and revokes session grants."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    calls = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not calls["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "yes"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    first = _error(r.post(_request()))
    assert first["type"] == SOFT

    approvals = ContextApprovals(str(r.dir / "guard.db"))
    key = scope_key("sess-limits", "gpt-4o", {})
    approvals.create(
        key,
        TIPDirective(allow_scope="session"),
        RiskEstimate(
            model="gpt-4o",
            current_context_tokens=0,
            request_tokens=0,
            projected_input_tokens=100,
            projected_output_tokens=0,
            projected_cost_usd=0.01,
            cache_hit_ratio=0.0,
            rates={},
        ),
        "grant-turn",
        session_scope_key=scope_key("sess-limits", "", {}),
    )
    assert approvals.active(key)

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    if costly_reply:
        reply = _request()
        reply["messages"].append({"role": "user", "content": reply_text})
    else:
        reply = _request(
            messages=[
                {"role": "user", "content": "Hello."},
                {"role": "user", "content": reply_text},
            ]
        )
    resp = r.post(reply)
    assert resp.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["discarded"], [], [])
    assert not approvals.active(key)
    assert r.audits[-1] == "cancel"


def test_dr2_r3_disabled_guard_with_wrapped_evaluate_and_mutating_hook_forwards_transformed(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """Disabled TokenPakGuard + wrapped evaluate + mutating hook forwards transformed bytes."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def mutate(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        data["messages"][-1]["content"] = "[TRANSFORMED] " + data["messages"][-1]["content"]
        return json.dumps(data).encode(), 10, 10, 0

    r = rig(mutate)
    resp = r.post(_request(messages=[{"role": "user", "content": "hello"}]))
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert json.loads(r.sent[0])["messages"][-1]["content"] == "[TRANSFORMED] hello"


# ---------------------------------------------------------------------------
# DR-2 Round 4 regressions:
#   1. Concurrent hold with [TPK: cancel reroute=skip] / [TPK: estimate=on reroute=skip]
#   2. Genuine concurrent 'yes' + transform hook dispatches held bytes cleanly
#   3. Post-PendingStore.expire_old() costly 'no' under enforce (agent-scoped & merged)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply_text", "mode", "hold_prompt", "expected_audit", "expected_holds"),
    [
        (
            "[TPK: cancel reroute=skip] continue",
            "advise",
            "Hold me.",
            "reply_target_uncertain",
            ["pending"],
        ),
        (
            "[TPK: cancel reroute=skip] continue",
            "enforce",
            "[TPK: reroute=skip] Hold me.",
            "reply_target_uncertain",
            ["pending"],
        ),
        ("[TPK: estimate=on reroute=skip] continue", "off", "Hold me.", "estimate", ["pending"]),
        (
            "[TPK: estimate=on reroute=skip] continue",
            "advise",
            "Hold me.",
            "estimate",
            ["pending"],
        ),
        (
            "[TPK: estimate=on reroute=skip] continue",
            "enforce",
            "[TPK: reroute=skip] Hold me.",
            "estimate",
            ["pending"],
        ),
    ],
    ids=[
        "cancel-advise",
        "cancel-enforce",
        "estimate-off",
        "estimate-advise",
        "estimate-enforce",
    ],
)
def test_dr2_r4_directives_change_no_newer_hold_or_grant(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reply_text: str,
    mode: str,
    hold_prompt: str,
    expected_audit: str,
    expected_holds: list[str],
):
    """A directive changes no hold and no grant that are newer than its request."""
    import threading

    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)

    held_payload = json.dumps(_request("Hold me.")).encode()
    race_state = {"armed": False, "fired": False}
    created_hold: list[dict[str, Any]] = []

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        # Produce bytes identical to the concurrently held request on the reply turn.
        if b"Hello." in body:
            return held_payload, 100, 100, 0
        return body, 100, 100, 0

    r = rig(hook)
    approvals = ContextApprovals(str(r.dir / "guard.db"))
    key = scope_key("sess-limits", "gpt-4o", {})

    def race(body: bytes) -> None:
        if race_state["armed"] and not race_state["fired"] and body == held_payload:
            race_state["fired"] = True
            err_holder: list[dict[str, Any]] = []

            def worker() -> None:
                err_holder.append(_error(r.post(_request(hold_prompt))))

            t = threading.Thread(target=worker)
            t.start()
            t.join(15)
            assert not t.is_alive()
            assert err_holder and err_holder[0]["type"] == SOFT
            approvals.create(
                key,
                TIPDirective(allow_scope="session"),
                RiskEstimate(
                    model="gpt-4o",
                    current_context_tokens=0,
                    request_tokens=0,
                    projected_input_tokens=100,
                    projected_output_tokens=0,
                    projected_cost_usd=0.01,
                    cache_hit_ratio=0.0,
                    rates={},
                ),
                "grant-turn",
                session_scope_key=scope_key("sess-limits", "", {}),
            )
            assert approvals.active(key)
            created_hold.append(err_holder[0])

    _before_decision(monkeypatch, race)
    race_state["armed"] = True
    reply = _request(
        messages=[
            {"role": "user", "content": "Hello."},
            {"role": "user", "content": reply_text},
        ]
    )
    resp = r.post(reply)
    assert len(created_hold) == 1
    assert resp.status_code == (200 if expected_audit == "estimate" else 402)
    assert (r.holds, r.sent, r.handoffs) == (expected_holds, [], [])
    assert r.audits[-1] == expected_audit
    assert approvals.active(key)


@pytest.mark.parametrize(
    ("mode", "hold_prompt"),
    [
        ("off", "Hold me please."),
        ("advise", "Hold me please."),
        ("enforce", "[TPK: reroute=skip] Hold me please."),
    ],
    ids=["off", "advise", "enforce-with-stored-skip"],
)
def test_dr2_r4_yes_never_approves_a_hold_opened_after_it(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str, hold_prompt: str
):
    """A 'yes' never approves a hold that another request opened after it."""
    import threading

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)

    race_state = {"armed": False, "fired": False}
    created_hold: list[dict[str, Any]] = []

    def prefix_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        if data["messages"][-1]["content"] == "yes":
            data["messages"][-1]["content"] = "[VAULT_CTX] yes"
            return json.dumps(data).encode(), 10, 10, 0
        return body, 100, 100, 0

    r = rig(prefix_hook)
    orig_eval = guard.evaluate

    def wrapped_eval(body: bytes, *args: Any, **kwargs: Any) -> Any:
        if race_state["armed"] and not race_state["fired"] and b"[VAULT_CTX] yes" in body:
            race_state["fired"] = True
            err_holder: list[dict[str, Any]] = []

            def worker() -> None:
                err_holder.append(_error(r.post(_request(hold_prompt))))

            t = threading.Thread(target=worker)
            t.start()
            t.join(15)
            assert not t.is_alive()
            assert err_holder and err_holder[0]["type"] == SOFT
            created_hold.append(err_holder[0])
        return orig_eval(body, *args, **kwargs)

    monkeypatch.setattr(guard, "evaluate", wrapped_eval)
    race_state["armed"] = True
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert len(created_hold) == 1
    assert _error(resp)["reason"] == "reply_target_uncertain"
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


def test_dr2_r4_yes_in_enforce_never_approves_a_hold_opened_after_it(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """With an enforced reroute too, a 'yes' leaves a hold that was opened after it."""
    import threading

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    race_state = {"armed": False, "fired": False}
    created_hold: list[dict[str, Any]] = []

    def prefix_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        if data["messages"][-1]["content"] == "yes":
            data["messages"][-1]["content"] = "[VAULT_CTX] yes"
            return json.dumps(data).encode(), 10, 10, 0
        return body, 100, 100, 0

    r = rig(prefix_hook)
    orig_eval = guard.evaluate

    def wrapped_eval(body: bytes, *args: Any, **kwargs: Any) -> Any:
        if race_state["armed"] and not race_state["fired"] and b"[VAULT_CTX] yes" in body:
            race_state["fired"] = True
            err_holder: list[dict[str, Any]] = []

            def worker() -> None:
                monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
                err_holder.append(_error(r.post(_request("Hold me please."))))
                monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

            t = threading.Thread(target=worker)
            t.start()
            t.join(15)
            assert not t.is_alive()
            assert err_holder and err_holder[0]["type"] == SOFT
            created_hold.append(err_holder[0])
        return orig_eval(body, *args, **kwargs)

    monkeypatch.setattr(guard, "evaluate", wrapped_eval)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    race_state["armed"] = True
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert len(created_hold) == 1
    error = _error(resp)
    assert error["reason"] == "reply_target_uncertain"
    assert error["pending_id"] == created_hold[0]["pending_id"]
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(
    "shape",
    ["standalone", "agent-scoped", "merged", "agent-merged"],
)
@pytest.mark.parametrize("rewrite", [False, True], ids=["raw", "hook-rewrites-to-yes"])
def test_dr2_r4_expire_old_sweep_then_costly_no_under_enforce_cancels_and_revokes(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    wrapped: bool,
    shape: str,
    rewrite: bool,
):
    """After PendingStore.expire_old(), costly 'no' under enforce still cancels & revokes."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    agent_headers = {"X_TokenPak_Agent": "builder"} if "agent" in shape else {}
    scope_headers = {"X-TokenPak-Agent": "builder"} if "agent" in shape else {}
    calls = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not (calls["on"] and rewrite):
            return body, 100, 100, 0
        data = json.loads(body)
        data["messages"][-1]["content"] = "yes"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)
    question = "Audit the reconciliation ledger."
    first = _error(r.post(_request(question), **agent_headers))
    assert first["type"] == SOFT

    approvals = ContextApprovals(str(r.dir / "guard.db"))
    key = scope_key("sess-limits", "gpt-4o", scope_headers)
    approvals.create(
        key,
        TIPDirective(allow_scope="session"),
        RiskEstimate(
            model="gpt-4o",
            current_context_tokens=0,
            request_tokens=0,
            projected_input_tokens=100,
            projected_output_tokens=0,
            projected_cost_usd=0.01,
            cache_hit_ratio=0.0,
            rates={},
        ),
        "grant-turn",
        session_scope_key=scope_key("sess-limits", "", scope_headers),
    )
    assert approvals.active(key)

    # Backdate AND run the real expiry sweep so status='expired' in SQLite.
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    swept = PendingStore(str(r.dir / "guard.db")).expire_old()
    assert swept == 1
    assert r.holds == ["expired"]

    calls["on"] = True
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(question)
    if "merged" in shape:
        reply["messages"][-1]["content"] = [
            {"type": "text", "text": question},
            {"type": "text", "text": "no"},
        ]
    else:
        reply["messages"].append({"role": "user", "content": "no"})

    resp = r.post(reply, **agent_headers)
    assert resp.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["discarded"], [], [])
    assert not approvals.active(key)
    assert r.audits[-1] == "cancel"


# ---------------------------------------------------------------------------
# DR-2 Round 5 regressions:
#   1. Standalone max=$5 / max=100k_tokens with reroute=skip never bypasses fresh hold
#   2. Combined approval + ceiling + reroute=skip retains stored reroute skip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["advise", "enforce"])
@pytest.mark.parametrize(
    "directive",
    ["[TPK: max=$5 reroute=skip]", "[TPK: max=100k_tokens reroute=skip]"],
    ids=["max-usd", "max-tokens"],
)
def test_dr2_r5_fresh_wrapped_max_ceiling_with_reroute_skip_still_holds(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str, directive: str
):
    """Standalone max ceilings with reroute=skip do not bypass a fresh spend hold."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    r = rig()

    resp = r.post(_request(f"{directive} Go on."))
    error = _error(resp)
    assert error["type"] == SOFT
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert "tip_bypass" not in r.audits
    assert r.audits[-1] == "block"
    route = json.loads(r.rows("pending_requests", "held_route")[0])
    assert route[3:] == ["reroute=skip"]
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    # Subsequent 'yes' releases the hold without a second reroute pause.
    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert yes.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


def test_dr2_r5_fresh_wrapped_breached_max_ceiling_with_reroute_skip_still_blocks_on_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """A breached max ceiling with reroute=skip still blocks with projected_exceeds_tip_ceiling."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r = rig()

    resp = r.post(_request("[TPK: max=$0.0001 reroute=skip] Go on."))
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "projected_exceeds_tip_ceiling"
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.mark.parametrize(
    "directive",
    [
        "[TPK: allow=once max=$5 reroute=skip]",
        "[TPK: allow=once max=100k_tokens reroute=skip]",
        "[TPK: bypass max=$5 reroute=skip]",
        "[TPK: bypass max=100k_tokens reroute=skip]",
    ],
    ids=["allow-once-usd", "allow-once-tokens", "bypass-usd", "bypass-tokens"],
)
def test_dr2_r5_combined_approval_and_ceiling_preserves_stored_reroute_skip(
    rig, monkeypatch: pytest.MonkeyPatch, directive: str
):
    """Combined approval + ceiling + reroute=skip keeps the explicit skip on the new hold."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r = rig()

    first = r.post(_request(f"{directive} Go on."))
    assert _error(first)["type"] == SOFT
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    route = json.loads(r.rows("pending_requests", "held_route")[0])
    assert route[3:] == ["reroute=skip"]
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert yes.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


# ---------------------------------------------------------------------------
# DR-2 Round 6 regressions: superseded expired hold must normalize fresh-turn
# ceilings just like a no-hold turn, while preserving genuine late approvals.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "directive",
    ["[TPK: max=$5 reroute=skip]", "[TPK: max=100k_tokens reroute=skip]"],
    ids=["max-usd", "max-tokens"],
)
@pytest.mark.parametrize("mode", ["advise", "enforce"])
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r6_superseded_expired_hold_max_ceiling_still_holds_and_keeps_skip(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    directive: str,
    mode: str,
    reservations: str,
    swept: bool,
):
    """A new costly request with max ceiling superseding an expired hold still holds (402)."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first = _error(r.post(_request("Original report.")))
    assert first["type"] == SOFT
    assert r.holds == ["pending"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1
        assert r.holds == ["expired"]

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    resp = r.post(_request(f"{directive} Translate the new report."))
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["pending_id"] != first["pending_id"]
    assert sorted(r.holds) == ["discarded", "pending"]
    assert (r.sent, r.handoffs) == ([], [])
    assert "tip_bypass" not in r.audits
    assert r.audits[-1] == "block"
    assert r.rows("budget_reservations", "status") == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (new_route, new_blob) = db.execute(
            "SELECT held_route, raw_request_blob FROM pending_requests WHERE pending_id = ?",
            (error["pending_id"],),
        ).fetchone()
    assert json.loads(new_route)[3:] == ["reroute=skip"]
    new_stored = gzip.decompress(new_blob)

    # Subsequent 'yes' releases the new hold once without a second reroute pause.
    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert yes.status_code == 200
    assert sorted(r.holds) == ["consumed", "discarded"]
    assert (r.sent, r.handoffs) == ([new_stored], [])


@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
@pytest.mark.parametrize(
    "reply_text",
    ["yes", "[TPK: allow=once reroute=skip] continue"],
    ids=["yes", "allow-once-skip"],
)
def test_dr2_r6_expired_hold_genuine_late_approval_still_works(
    rig, monkeypatch: pytest.MonkeyPatch, swept: bool, reply_text: str
):
    """Genuine late approvals on an expired hold still succeed cleanly when wrapped."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first = _error(r.post(_request("Original report.")))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(messages=[{"role": "user", "content": reply_text}])
    resp = r.post(reply)
    assert resp.status_code == 200
    assert r.holds == ["consumed"]
    assert len(r.sent) == 1


# ---------------------------------------------------------------------------
# DR-2 Round 7 regressions: wrapped evaluation must strip recognized inbound
# control directives BEFORE prefix transforms run, while preserving original
# approval intent and never leaking [TPK: ...] tokens upstream or into holds.
# ---------------------------------------------------------------------------


def _vault_prefix_hook(active: dict[str, bool] | None = None):
    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if active is not None and not active["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        if isinstance(data.get("messages"), list) and data["messages"]:
            last = data["messages"][-1]
            if isinstance(last.get("content"), str):
                last["content"] = "[VAULT_CTX] " + last["content"]
        return json.dumps(data).encode(), 100, 100, 0

    return hook


def _sent_user_content(raw_body: bytes) -> str:
    return json.loads(raw_body)["messages"][-1]["content"]


@pytest.mark.parametrize(
    "directive",
    ["[TPK: max=$5 reroute=skip]", "[TPK: max=100k_tokens reroute=skip]"],
    ids=["max-usd-skip", "max-tokens-skip"],
)
@pytest.mark.parametrize("reroute_off", ["disabled", "mode-off"])
@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r7_expired_hold_reroute_disabled_prefix_hook_strips_directive(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    directive: str,
    reroute_off: str,
    swept: bool,
):
    """Expired hold + reroute disabled + prefix hook honors directive without forwarding [TPK:]."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    if reroute_off == "disabled":
        monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_vault_prefix_hook(active))

    first = _error(r.post(_request("Original report.")))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1

    active["on"] = True
    resp = r.post(_request(f"{directive} Translate the new report."))
    assert resp.status_code == 200
    assert r.holds == ["discarded"]
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    assert _sent_user_content(r.sent[0]).startswith("[VAULT_CTX] Translate the new report.")


@pytest.mark.parametrize(
    "directive",
    [
        "[TPK: allow=once]",
        "[TPK: bypass]",
        "[TPK: max=$5]",
        "[TPK: max=100k_tokens]",
        "[TPK: allow=once max=$5]",
    ],
    ids=["allow-once", "bypass", "max-usd", "max-tokens", "allow-once-max-usd"],
)
@pytest.mark.parametrize("reroute_off", ["disabled", "mode-off"])
def test_dr2_r7_prefix_hook_strips_approved_directives_when_reroute_disabled_or_off(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    directive: str,
    reroute_off: str,
):
    """Wrapped fresh turn + prefix hook + reroute off/disabled strips [TPK:] before transform."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    if reroute_off == "disabled":
        monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig(_vault_prefix_hook())

    resp = r.post(_request(f"{directive} Translate the new report."))
    assert resp.status_code == 200
    assert (r.holds, len(r.sent)) == ([], 1)
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    assert _sent_user_content(r.sent[0]).startswith("[VAULT_CTX] Translate the new report.")


@pytest.mark.parametrize(
    "directive",
    ["[TPK: max=$5]", "[TPK: max=100k_tokens]"],
    ids=["max-usd", "max-tokens"],
)
def test_dr2_r7_prefix_hook_strips_standalone_ceilings_in_advise_mode(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    directive: str,
):
    """Standalone ceiling directives in advise mode + prefix hook never leak [TPK:] upstream."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig(_vault_prefix_hook())

    resp = r.post(_request(f"{directive} Translate the new report."))
    assert resp.status_code == 200
    assert (r.holds, len(r.sent)) == ([], 1)
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    assert _sent_user_content(r.sent[0]).startswith("[VAULT_CTX] Translate the new report.")


@pytest.mark.parametrize(
    ("reroute_mode", "directive"),
    [
        ("disabled", "[TPK: max=$0.001]"),
        ("disabled", "[TPK: reason=audit]"),
        ("advise", "[TPK: allow=once]"),
    ],
    ids=["disabled-low-ceiling", "disabled-reason", "advise-allow-once"],
)
def test_dr2_r7_prefix_hook_held_turn_stores_and_replays_clean_bytes(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reroute_mode: str,
    directive: str,
):
    """A held turn with directive + prefix hook stores and replays clean bytes without [TPK:]."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    if reroute_mode == "disabled":
        monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", reroute_mode)
    r = rig(_vault_prefix_hook())

    first = r.post(_request(f"{directive} Translate the new report."))
    assert _error(first)["type"] == SOFT
    assert (r.holds, r.sent) == (["pending"], [])
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    assert b"[TPK:" not in stored
    assert b"[TIP:" not in stored
    assert _sent_user_content(stored).startswith("[VAULT_CTX] Translate the new report.")

    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    assert yes.status_code == 200
    assert r.holds == ["consumed"]
    assert r.sent == [stored]
    assert b"[TPK:" not in r.sent[0]


def test_dr2_r7_prefix_hook_cancel_with_text_strips_directive(rig, monkeypatch: pytest.MonkeyPatch):
    """[TPK: cancel] with message text (no hold) + prefix hook strips [TPK: cancel] before send."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "90")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    r = rig(_vault_prefix_hook())

    resp = r.post(_request(messages=[{"role": "user", "content": "[TPK: cancel] Short question."}]))
    assert resp.status_code == 200
    assert (r.holds, len(r.sent)) == ([], 1)
    assert b"[TPK:" not in r.sent[0]
    assert _sent_user_content(r.sent[0]) == "[VAULT_CTX] Short question."


# ---------------------------------------------------------------------------
# DR-2 Round 8 regressions: wrapped cross-model merged replies must verify
# removal of the specific final-model recognized directive before admission
# (for both direct forwarding and stored-hold creation/replay), and fail
# closed whenever removal cannot be established.
# ---------------------------------------------------------------------------


def _model_switch_hook(
    active: dict[str, bool],
    *,
    target_model: str = "gpt-4o",
    prefix_blocks: bool = False,
):
    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not active["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = target_model
        if prefix_blocks and isinstance(data.get("messages"), list) and data["messages"]:
            last = data["messages"][-1]
            if isinstance(last.get("content"), list):
                for blk in last["content"]:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        blk["text"] = "[VAULT_CTX] " + blk["text"]
        return json.dumps(data).encode(), 100, 100, 0

    return hook


def _merged_blocks_request(
    first_block: str,
    second_block: str,
    *,
    model: str = "gpt-4o-mini",
) -> dict[str, Any]:
    req = _request(model=model)
    req["messages"][-1]["content"] = [
        {"type": "text", "text": first_block},
        {"type": "text", "text": second_block},
    ]
    return req


@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r8_cross_model_merged_allow_once_reroute_off_strips_directive(
    rig, monkeypatch: pytest.MonkeyPatch, swept: bool
):
    """Reroute off + original ceiling + merged allow=once across model switch strips both."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert r.holds == ["consumed"]
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    assert sent_json["model"] == "gpt-4o"
    assert sent_json["messages"][-1]["content"][1]["text"] == "go"


@pytest.mark.parametrize("mode", ["advise", "off"])
@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r8_cross_model_merged_allow_once_advise_strips_directive(
    rig, monkeypatch: pytest.MonkeyPatch, mode: str, swept: bool
):
    """Plain original + merged allow=once across model switch never leaks [TPK:] (advise/off)."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    active["on"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert r.holds == ["consumed"]
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    assert sent_json["model"] == "gpt-4o"
    assert sent_json["messages"][-1]["content"][1]["text"] == "go"


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r8_cross_model_merged_ceiling_hold_and_replay_strip_directive(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, swept: bool
):
    """Reroute off + original ceiling + merged max=2k_tokens stores and replays clean bytes."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()
    if swept:
        assert PendingStore(str(r.dir / "guard.db")).expire_old() == 1

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        "[TPK: max=2k_tokens] Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "projected_exceeds_tip_ceiling"
    assert error["pending_id"] != first["pending_id"]
    assert sorted(r.holds) == ["discarded", "pending"]
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (new_blob,) = db.execute(
            "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
            (error["pending_id"],),
        ).fetchone()
    new_stored = gzip.decompress(new_blob)
    assert b"[TPK:" not in new_stored
    assert b"[TIP:" not in new_stored
    stored_json = json.loads(new_stored)
    assert stored_json["model"] == "gpt-4o"
    assert stored_json["messages"][-1]["content"][1]["text"] == "Translate the new report."

    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert yes.status_code == 200
    assert sorted(r.holds) == ["consumed", "discarded"]
    assert r.sent == [new_stored]
    assert b"[TPK:" not in r.sent[0]


@pytest.mark.parametrize(
    ("mode", "first_prefix", "second_block"),
    [
        ("off", "[TPK: max=$5] ", "[TPK: allow=once] go"),
        ("advise", "", "[TPK: allow=once] go"),
        ("off", "[TPK: max=$5] ", "[TPK: max=2k_tokens] Translate the new report."),
    ],
    ids=["off-ceiling-allow-once", "advise-plain-allow-once", "off-ceiling-max-tokens"],
)
def test_dr2_r8_cross_model_merged_directive_is_never_buried(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    first_prefix: str,
    second_block: str,
):
    """A hook cannot bury a merged directive, because the guard removes it before the hook."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active, prefix_blocks=True))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    active["on"] = True
    merged = _merged_blocks_request(
        first_prefix + first_req["messages"][-1]["content"],
        second_block,
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    if "allow=once" in second_block:
        # An explicit approval behind the expired question sends this request once.
        assert resp.status_code == 200
        [sent] = r.sent
    else:
        assert _error(resp)["reason"] == "projected_exceeds_tip_ceiling"
        assert (r.sent, sorted(r.holds)) == ([], ["discarded", "pending"])
        sent = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[-1])
    assert b"[TPK:" not in sent and b"[VAULT_CTX] " in sent


# ---------------------------------------------------------------------------
# DR-2 Round 9 regressions:
#   P1 #1: concurrent cancellation must not allow unverified directive into hold
#   P1 #2: active hold expiring before evaluate() must DLP-scan fresh bytes
#          before storing a new hold or consuming an expired hold
#   P1 #3: passthrough evaluator must fail closed when verified_stripped is None
#          (and never forward unstripped merged directives)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r9_p1_concurrent_cancel_still_rejects_unverified_directive(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Concurrent 'no' cancellation between lookup and evaluate still fails closed."""
    import sqlite3
    import threading
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active, prefix_blocks=True))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False, "cancel_status": 0}

    def racing_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            active["on"] = False
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    r.post(_request(messages=[{"role": "user", "content": "no"}], model="gpt-4o"))
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp, "concurrent cancel did not complete"
            race["cancel_status"] = cancel_resp[0].status_code
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", racing_eval)

    active["on"] = True
    race["armed"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: max=2k_tokens] Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert resp.status_code == 402
    assert r.sent == []
    # Original hold was discarded by 'no'. The new one has no directive in it.
    assert sorted(r.holds) == ["discarded", "pending"]
    assert b"[TPK:" not in gzip.decompress(r.rows("pending_requests", "raw_request_blob")[-1])


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r9_p2_expiring_hold_scans_fresh_ceiling_bytes_before_storing_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """When an active hold expires before evaluate(), fresh ceiling bytes pass DLP before storage."""
    import sqlite3
    from contextlib import closing

    from tokenpak.security.dlp import DLPScanner

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    scanned_texts: list[str] = []
    orig_scan = DLPScanner.scan_request_text

    def spy_scan(self, text: str):
        scanned_texts.append(text)
        return orig_scan(self, text)

    monkeypatch.setattr(DLPScanner, "scan_request_text", spy_scan)

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False}

    def expire_before_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
                db.commit()
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", expire_before_eval)

    active["on"] = True
    race["armed"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        "[TPK: max=2k_tokens] Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert race["fired"] is True
    assert error["type"] == SOFT
    assert error["reason"] == "projected_exceeds_tip_ceiling"
    assert sorted(r.holds) == ["discarded", "pending"]
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (new_blob,) = db.execute(
            "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
            (error["pending_id"],),
        ).fetchone()
    new_stored = gzip.decompress(new_blob)
    assert b"[TPK:" not in new_stored
    assert new_stored.decode("utf-8") in scanned_texts


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r9_p2_expiring_hold_dlp_error_preserves_hold_unconsumed(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """When an active hold expires before evaluate(), DLP error returns 403 without consuming."""
    import sqlite3
    from contextlib import closing

    from tokenpak.security.dlp import DLPScanner

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    orig_scan = DLPScanner.scan_request_text
    fail_on_stripped = {"on": False}

    def fail_scan(self, text: str):
        if fail_on_stripped["on"] and "TPK" not in text and '"text": "go"' in text:
            raise RuntimeError("simulated final-byte scanner failure")
        return orig_scan(self, text)

    monkeypatch.setattr(DLPScanner, "scan_request_text", fail_scan)

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False}

    def expire_before_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
                db.commit()
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", expire_before_eval)

    active["on"] = True
    fail_on_stripped["on"] = True
    race["armed"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert race["fired"] is False  # The scan comes before the evaluator.
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "dlp_scan_error"
    assert r.sent == []
    # Hold must remain unconsumed (matching the already-expired hold path).
    assert r.holds == ["pending"]
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "second_block",
    ["[TPK: allow=once] go", "[TPK: max=2k_tokens] Translate the new report."],
    ids=["allow-once", "max-tokens"],
)
def test_dr2_r9_p3_passthrough_evaluator_sends_no_merged_directive_behind_a_hook(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, second_block: str
):
    """A passthrough replacement sends a request without its directives, also with a hook."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active, prefix_blocks=True))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        second_block,
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    [sent] = r.sent
    assert b"[TPK:" not in sent and b"[VAULT_CTX] " in sent
    assert r.holds == ["pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r9_p3_passthrough_evaluator_strips_unburied_merged_directive(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """A passthrough replacement on an unburied cross-model merged directive never leaks [TPK:]."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active))

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    assert json.loads(r.sent[0])["messages"][-1]["content"][1]["text"] == "go"


# ---------------------------------------------------------------------------
# DR-2 Round 10 regressions:
#   P1 #1: unchanged-body merged reply + concurrent cancellation strips directive
#   P1 #2: active hold expiring before evaluate() enforces reroute pause with
#          zero guard-state mutations (matching expiry-before-lookup)
#   P1 #3: passthrough evaluators strip recognized directives on unchanged turns
#          (preserving disabled-guard passthrough)
#   P2 #4: passthrough GuardOutcome(kind="replay", body=body|None) selects
#          verified stripped body instead of returning body-refused 402
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("initially_expired", [False, True], ids=["active", "expired"])
def test_dr2_r10_p1_unchanged_body_concurrent_cancel_strips_merged_directive(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, initially_expired: bool
):
    """Unchanged-body merged reply + concurrent 'no' cancellation never stores [TPK:] in a hold."""
    import sqlite3
    import threading
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()  # No mutating hook -> unchanged-body path.

    first_req = _request("Original report.", model="gpt-4o")
    first = _error(r.post(first_req))
    assert first["type"] == SOFT

    if initially_expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
            db.commit()

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False, "cancel_status": 0}

    def racing_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    r.post(_request(messages=[{"role": "user", "content": "no"}], model="gpt-4o"))
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp, "concurrent cancel did not complete"
            race["cancel_status"] = cancel_resp[0].status_code
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", racing_eval)

    race["armed"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: max=2k_tokens] Translate the new report.",
        model="gpt-4o",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert error["type"] == SOFT
    assert sorted(r.holds) == ["discarded", "pending"]
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (new_blob,) = db.execute(
            "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
            (error["pending_id"],),
        ).fetchone()
    new_stored = gzip.decompress(new_blob)
    assert b"[TPK:" not in new_stored
    assert b"[TIP:" not in new_stored
    assert json.loads(new_stored)["messages"][-1]["content"][1]["text"] == (
        "Translate the new report."
    )

    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert yes.status_code == 200
    assert sorted(r.holds) == ["consumed", "discarded"]
    assert r.sent == [new_stored]
    assert b"[TPK:" not in r.sent[0]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("reply_kind", ["costly-yes", "fresh-costly"])
def test_dr2_r10_p2_expiring_hold_enforced_reroute_pause_mutates_no_guard_state(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, reply_kind: str
):
    """Hold expiry between lookup and evaluate() enforces reroute pause with zero guard writes."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first = _error(r.post(_request("Original report.", model="gpt-4o")))
    assert first["type"] == SOFT
    initial_ids = r.rows("pending_requests", "pending_id")
    initial_uses = sorted(r.rows("expired_approval_uses", "reply_hash"))

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False}

    def expire_before_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
                db.commit()
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", expire_before_eval)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    race["armed"] = True

    second = _request("yes" if reply_kind == "costly-yes" else "Translate the brand new report.")
    resp = r.post(second)
    error = _error(resp)
    assert race["fired"] is True
    assert error["type"] == REROUTE
    assert resp.headers["X-TokenPak-Reroute"] == "reroute"
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert r.sent == []
    assert r.holds == ["pending"]
    assert r.rows("pending_requests", "pending_id") == initial_ids
    assert sorted(r.rows("expired_approval_uses", "reply_hash")) == initial_uses
    assert r.rows("budget_reservations", "status") == []
    assert len(r.handoffs) == 1


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("return_none", [False, True], ids=["body", "none"])
@pytest.mark.parametrize("shape", ["standalone", "merged"])
def test_dr2_r10_p3_passthrough_unchanged_request_strips_recognized_directive(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, return_none: bool, shape: str
):
    """Passthrough evaluators never forward recognized [TPK:] directives on unchanged requests."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()  # Unchanged body path.

    if shape == "merged":
        first_req = _request("Original report.", model="gpt-4o")
        assert _error(r.post(first_req))["type"] == SOFT
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
            db.commit()
        req = _merged_blocks_request(
            first_req["messages"][-1]["content"],
            "[TPK: allow=once] go",
            model="gpt-4o",
        )
    else:
        req = _request(
            messages=[{"role": "user", "content": "[TPK: allow=once] Short clean question."}],
            model="gpt-4o",
        )

    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(
            kind="forward", body=None if return_none else body
        ),
    )

    resp = r.post(req)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    if shape == "merged":
        assert sent_json["messages"][-1]["content"][1]["text"] == "go"
    else:
        assert sent_json["messages"][-1]["content"] == "Short clean question."


def test_dr2_r10_p3_disabled_guard_passthrough_sends_no_directive(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """With TokenPakGuard off, the request goes out as it came, but without its directive.

    Up to 1.41.0 the directive went out too. It can have a private ``reason``, and the guide
    says that no directive of the newest message goes out.
    """
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
    )
    r = rig()
    req = _request(
        messages=[{"role": "user", "content": "[TPK: allow=once] Short clean question."}],
        model="gpt-4o",
    )
    resp = r.post(req)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert json.loads(r.sent[0])["messages"][-1]["content"] == "Short clean question."


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("return_none", [False, True], ids=["body", "none"])
@pytest.mark.parametrize("transformed", [True, False], ids=["transformed", "unchanged"])
def test_dr2_r10_p4_passthrough_replay_outcome_selects_verified_stripped_body(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, return_none: bool, transformed: bool
):
    """Passthrough GuardOutcome(kind='replay', body=body|None) forwards verified stripped body."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    r = rig(_model_switch_hook(active) if transformed else None)

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, **_k: guard.GuardOutcome(
            kind="replay", body=None if return_none else body
        ),
    )

    if transformed:
        active["on"] = True
        req = _merged_blocks_request(
            "[TPK: max=$5] " + first_req["messages"][-1]["content"],
            "[TPK: allow=once] go",
            model="gpt-4o-mini",
        )
    else:
        req = _merged_blocks_request(
            first_req["messages"][-1]["content"],
            "[TPK: allow=once] go",
            model="gpt-4o",
        )

    resp = r.post(req)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    assert sent_json["model"] == "gpt-4o"
    assert sent_json["messages"][-1]["content"][1]["text"] == "go"


# ---------------------------------------------------------------------------
# DR-2 Round 11 regressions:
#   P1 #1: concurrent cancellation preserves estimate=on and max_* constraints
#   P1 #2: earlier cancellation inside unchanged hook retains verified stripping
#          and non-approving constraints into Phase 3
#   P1 #3: same-model merged replies strip BOTH block-0 and block-reply_at
#          directives while keeping the reply directive's approval semantics
#   P1 #4: passthrough forward/replay enforces mandatory session cap on expired
#          holds (with or without reroute=skip), 0 sends, 0 handoffs
#   P2 #5: fresh pause sentinel checks exact outcome identity so a wrapper's
#          independent 403 refusal is never overwritten with a reroute 402
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "directive",
    ["[TPK: estimate=on]", "[TPK: max=2k_tokens]", "[TPK: cancel]"],
    ids=["estimate-on", "max-2k-tokens", "cancel"],
)
def test_dr2_r11_p1_concurrent_cancel_preserves_estimate_and_ceiling_constraints(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, directive: str
):
    """Concurrent 'no' before evaluate() still honors merged estimate=on and max=2k_tokens."""
    import sqlite3
    import threading
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    # Raise context threshold to 50% so the merged request would pass without the constraint.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")

    race = {"armed": False, "fired": False, "cancel_status": 0}

    def cancel_first(_body: bytes) -> None:
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    r.post(_request(messages=[{"role": "user", "content": "no"}], model="gpt-4o"))
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp, "concurrent cancel did not complete"
            race["cancel_status"] = cancel_resp[0].status_code

    _before_decision(monkeypatch, cancel_first)

    race["armed"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        f"{directive} Translate the new report.",
        model="gpt-4o",
    )
    resp = r.post(merged)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert r.sent == []
    if directive == "[TPK: estimate=on]":
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
        assert "Estimated" in resp.text or "estimate" in resp.text.lower()
        assert r.holds == ["discarded"]
    elif directive == "[TPK: cancel]":
        assert resp.status_code == 200
        assert r.holds == ["discarded"]
        assert "cancel" in r.audits
    else:
        error = _error(resp)
        assert error["type"] == SOFT
        assert error["reason"] == "projected_exceeds_tip_ceiling"
        assert sorted(r.holds) == ["discarded", "pending"]
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            (new_blob,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
                (error["pending_id"],),
            ).fetchone()
        assert b"[TPK:" not in gzip.decompress(new_blob)


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("threshold", ["5", "50"], ids=["hold-5pct", "ceiling-50pct"])
def test_dr2_r11_p2_earlier_cancel_inside_unchanged_hook_strips_and_enforces_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, threshold: str
):
    """Concurrent 'no' inside an unchanged request hook keeps pre-transform strip and ceiling."""
    import sqlite3
    import threading
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    race: dict[str, Any] = {
        "armed": False,
        "fired": False,
        "cancel_status": 0,
        "hook_saw": b"",
        "rig": None,
    }

    def unchanged_cancelling_hook(
        body: bytes, _model: str, _trace: Any
    ) -> tuple[bytes, int, int, int]:
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            race["hook_saw"] = body
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    race["rig"].post(
                        _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o")
                    )
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp, "concurrent cancel did not complete"
            race["cancel_status"] = cancel_resp[0].status_code
        return body, 100, 100, 0

    r = rig(unchanged_cancelling_hook)
    race["rig"] = r

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", threshold)
    race["armed"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: max=2k_tokens] Translate the new report.",
        model="gpt-4o",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert b"[TPK:" not in race["hook_saw"]
    assert error["type"] == SOFT
    if threshold == "50":
        assert error["reason"] == "projected_exceeds_tip_ceiling"
    assert sorted(r.holds) == ["discarded", "pending"]
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        (new_blob,) = db.execute(
            "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
            (error["pending_id"],),
        ).fetchone()
    new_stored = gzip.decompress(new_blob)
    assert b"[TPK:" not in new_stored
    assert b"[TIP:" not in new_stored
    assert json.loads(new_stored)["messages"][-1]["content"][1]["text"] == (
        "Translate the new report."
    )

    yes = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert yes.status_code == 200
    assert sorted(r.holds) == ["consumed", "discarded"]
    assert r.sent == [new_stored]
    assert b"[TPK:" not in r.sent[0]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "evaluator",
    [
        "wrapped",
        "passthrough-forward-body",
        "passthrough-forward-none",
        "passthrough-replay-body",
        "passthrough-replay-none",
    ],
)
def test_dr2_r11_p3_same_model_merged_reply_strips_block0_and_block1_directives(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, evaluator: str
):
    """Same-model merged reply strips BOTH block-0 and block-1 directives and keeps allow=once."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    if evaluator == "wrapped":
        _wrap_evaluate(monkeypatch)
    else:
        _, kind, body_mode = evaluator.split("-")
        return_none = body_mode == "none"
        monkeypatch.setattr(
            guard,
            "evaluate",
            lambda body, *_a, _k=kind, _rn=return_none, **_kw: guard.GuardOutcome(
                kind=_k, body=None if _rn else body
            ),
        )

    merged = _merged_blocks_request(
        "[TPK: max=2k_tokens] " + first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    assert sent_json["messages"][-1]["content"][0]["text"] == first_req["messages"][-1]["content"]
    assert sent_json["messages"][-1]["content"][1]["text"] == "go"


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("variant", ["replay-body", "replay-none", "forward-body"])
@pytest.mark.parametrize("with_skip", [False, True], ids=["no-skip", "with-skip"])
@pytest.mark.parametrize(
    "route_shape", ["prefix-same-model", "cross-model"], ids=["prefix", "cross"]
)
def test_dr2_r11_p4_passthrough_enforces_mandatory_session_cap_on_expired_hold(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    variant: str,
    with_skip: bool,
    route_shape: str,
):
    """Passthrough replay/forward enforces mandatory session cap on expired holds."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    active = {"on": False}
    if route_shape == "prefix-same-model":
        hook = _model_switch_hook(active, prefix_blocks=True)
        inbound_model = "gpt-4o"
    else:

        def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
            if not active["on"]:
                return body, 100, 100, 0
            data = json.loads(body)
            if data.get("model") == "claude-opus-4-6":
                data["model"] = "gpt-4o"
            return json.dumps(data).encode(), 100, 100, 0

        inbound_model = "claude-opus-4-6"
    r = rig(hook)

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")
    kind, body_mode = variant.split("-")
    return_none = body_mode == "none"
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, _k=kind, _rn=return_none, **_kw: guard.GuardOutcome(
            kind=_k, body=None if _rn else body
        ),
    )

    active["on"] = True
    directive = "[TPK: allow=once reroute=skip] go" if with_skip else "[TPK: allow=once] go"
    merged = _merged_blocks_request(
        "[TPK: max=$5] " + first_req["messages"][-1]["content"],
        directive,
        model=inbound_model,
    )
    resp = r.post(merged)
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert r.sent == []
    assert r.handoffs == []
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r11_p5_wrapper_independent_403_not_overridden_by_fresh_pause_sentinel(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """A wrapper's independent 403 block is preserved when hold expiry sets the pause sentinel."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    assert _error(r.post(_request("Original report.", model="gpt-4o")))["type"] == SOFT

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False}

    def wrapper_returning_403(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
                db.commit()
            _ = orig_eval(body, model, session_id, headers, **kwargs)
            return guard.GuardOutcome(
                kind="block",
                http_status=403,
                response_body=b'{"error":{"type":"custom_wrapper_denied","message":"denied"}}',
            )
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", wrapper_returning_403)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    race["armed"] = True

    resp = r.post(_request("yes"))
    assert race["fired"] is True
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "custom_wrapper_denied"
    assert r.sent == []
    assert r.handoffs == []
    assert r.holds == ["pending"]


# ---------------------------------------------------------------------------
# DR-2 Round 12 regressions:
#   P1 #1: carried constraints combined with non-authorizing reason=/reroute=skip
#          must keep limit_only=True and never grant tip_bypass_within_ceiling
#   P1 #2: previously spent allow=once dedup must never erase carried
#          estimate=on / max_* constraints on concurrent cancellation
#   P1 #3: model-switching hooks preserve inbound recognized constraints
#          (estimate=on, max=2k_tokens) including when cancelled inside hook
#   P1 #4: passthrough forward/replay enforces mandatory session cap even when
#          reroute forecasts continue (_reroute_enforced is None)
#   P1 #5: default (unwrapped) evaluator strips stale block-0 directive on
#          plain merged 'yes' after an expired hold
#   P2 #6: expired merged estimate=on skips premature reroute pause/handoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "lead_directive",
    ["[TPK: reason=original]", "[TPK: reroute=skip]"],
    ids=["reason", "reroute-skip"],
)
def test_dr2_r12_p1_carried_constraints_with_non_authorizing_lead_do_not_approve(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, lead_directive: str
):
    """Carried max=900k_tokens combined with reason=/reroute=skip keeps limit_only=True."""
    import threading

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request(f"{lead_directive} Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    orig_eval = guard.evaluate
    race = {"armed": False, "fired": False, "cancel_status": 0}

    def racing_eval(body, model, session_id, headers=None, **kwargs):
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    r.post(_request(messages=[{"role": "user", "content": "no"}], model="gpt-4o"))
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp
            race["cancel_status"] = cancel_resp[0].status_code
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", racing_eval)

    race["armed"] = True
    merged = _merged_blocks_request(
        f"{lead_directive} Original report.",
        "[TPK: max=900k_tokens] go",
        model="gpt-4o",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert error["type"] == SOFT
    assert r.sent == []
    assert sorted(r.holds) == ["discarded", "pending"]
    assert "tip_bypass" not in r.audits


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "merged_tip",
    ["[TPK: estimate=on max=2k_tokens]", "[TPK: max=2k_tokens]", "[TPK: estimate=on]"],
    ids=["estimate-and-max", "max-only", "estimate-only"],
)
def test_dr2_r12_p2_spent_allow_once_preserves_carried_estimate_and_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, merged_tip: str
):
    """Previously spent allow=once dedup must not erase carried estimate=on / max=2k_tokens."""
    import sqlite3
    import threading
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    # Step 1: spend allow=once on the original prompt.
    first_req = _request("[TPK: allow=once] Original report.", model="gpt-4o")
    assert r.post(first_req).status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    # Step 2: resend the now-spent prompt so it becomes held.
    assert _error(r.post(first_req))["type"] == SOFT

    # Raise threshold to 50% so the merged request would pass if constraints were erased.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")

    race = {"armed": False, "fired": False, "cancel_status": 0}

    def cancel_first(_body: bytes) -> None:
        if race["armed"] and not race["fired"]:
            race["fired"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    r.post(_request(messages=[{"role": "user", "content": "no"}], model="gpt-4o"))
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp
            race["cancel_status"] = cancel_resp[0].status_code

    _before_decision(monkeypatch, cancel_first)

    race["armed"] = True
    merged = _merged_blocks_request(
        "[TPK: allow=once] Original report.",
        f"{merged_tip} Translate the new report.",
        model="gpt-4o",
    )
    resp = r.post(merged)
    assert race["fired"] is True
    assert race["cancel_status"] == 200
    assert r.sent == []
    if "estimate=on" in merged_tip:
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
        assert r.holds == ["discarded"]
    else:
        error = _error(resp)
        assert error["type"] == SOFT
        assert error["reason"] == "projected_exceeds_tip_ceiling"
        assert sorted(r.holds) == ["discarded", "pending"]
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            (new_blob,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
                (error["pending_id"],),
            ).fetchone()
        assert b"[TPK:" not in gzip.decompress(new_blob)


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "directive",
    ["[TPK: estimate=on]", "[TPK: max=2k_tokens]"],
    ids=["estimate-on", "max-2k-tokens"],
)
@pytest.mark.parametrize("cancel_in_hook", [False, True], ids=["no-cancel", "cancel-in-hook"])
def test_dr2_r12_p3_model_switching_hook_preserves_inbound_constraints(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    directive: str,
    cancel_in_hook: bool,
):
    """A hook switching gpt-4o-mini -> gpt-4o retains inbound estimate=on and max=2k_tokens."""
    import sqlite3
    import threading
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    state: dict[str, Any] = {
        "active": False,
        "rig": None,
        "cancel_started": False,
        "cancel_status": 0,
    }

    def switching_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not state["active"]:
            return body, 100, 100, 0
        if cancel_in_hook and not state["cancel_started"]:
            state["cancel_started"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    state["rig"].post(
                        _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o-mini")
                    )
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp
            state["cancel_status"] = cancel_resp[0].status_code
        elif cancel_in_hook and state["cancel_status"] == 0:
            # Do not mutate the nested concurrent 'no' request itself.
            return body, 100, 100, 0
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(switching_hook)
    state["rig"] = r

    first_req = _request("Original report.", model="gpt-4o-mini")
    assert _error(r.post(first_req))["type"] == SOFT

    # Raise threshold to 50% so gpt-4o would forward if constraints were dropped.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    state["active"] = True
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        f"{directive} Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    if cancel_in_hook:
        assert state["cancel_status"] == 200
    assert r.sent == []
    if directive == "[TPK: estimate=on]":
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    else:
        error = _error(resp)
        if cancel_in_hook:
            assert error["type"] == SOFT
            assert error["reason"] == "projected_exceeds_tip_ceiling"
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                (new_blob,) = db.execute(
                    "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?",
                    (error["pending_id"],),
                ).fetchone()
            assert b"[TPK:" not in gzip.decompress(new_blob)
        else:
            # Active inbound hold takes ownership and reprompts (matching default).
            assert error["type"] == "tokenpak_spend_guard_reprompt"
            assert r.holds == ["pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("variant", ["forward-body", "replay-body", "replay-none"])
@pytest.mark.parametrize("reply_shape", ["plain-yes", "reroute-skip"])
def test_dr2_r12_p4_passthrough_enforces_mandatory_session_cap_on_continue_forecast(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    variant: str,
    reply_shape: str,
):
    """Passthrough forward/replay enforces session cap even when reroute forecasts continue."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    # gpt-4o-mini triggers a 'continue' reroute forecast (_reroute_enforced is None)
    # while still exceeding a $0.0001 session cap.
    first_req = _request("Original report.", model="gpt-4o-mini")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")
    kind, body_mode = variant.split("-")
    return_none = body_mode == "none"
    monkeypatch.setattr(
        guard,
        "evaluate",
        lambda body, *_a, _k=kind, _rn=return_none, **_kw: guard.GuardOutcome(
            kind=_k, body=None if _rn else body
        ),
    )

    reply = "yes" if reply_shape == "plain-yes" else "[TPK: reroute=skip] yes"
    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        reply,
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert r.sent == []
    assert r.handoffs == []
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r12_p5_default_evaluator_strips_stale_block0_on_plain_merged_yes(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Default (unwrapped) evaluator strips block-0 [TPK:] on plain merged 'yes' after expiry."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()  # Default unwrapped evaluator.

    first_req = _request("[TPK: max=2k_tokens] Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    merged = _merged_blocks_request(
        "[TPK: max=2k_tokens] Original report.",
        "yes",
        model="gpt-4o",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"[TIP:" not in r.sent[0]
    sent_json = json.loads(r.sent[0])
    assert sent_json["messages"][-1]["content"][0]["text"] == "Original report."
    assert sent_json["messages"][-1]["content"][1]["text"] == "yes"


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "evaluator",
    ["default", "wrapped", "passthrough-forward", "passthrough-replay"],
)
def test_dr2_r12_p6_expired_merged_estimate_only_skips_premature_reroute_handoff(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, evaluator: str
):
    """Expired merged estimate=on without reroute=skip writes 0 handoffs and sends nothing."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")
    if evaluator == "wrapped":
        _wrap_evaluate(monkeypatch)
    elif evaluator.startswith("passthrough-"):
        kind = evaluator.split("-")[1]
        monkeypatch.setattr(
            guard,
            "evaluate",
            lambda body, *_a, _k=kind, **_kw: guard.GuardOutcome(kind=_k, body=body),
        )

    merged = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: estimate=on] Translate the new report.",
        model="gpt-4o",
    )
    resp = r.post(merged)
    assert r.sent == []
    assert r.handoffs == []
    assert r.rows("budget_reservations", "status") == []
    # The built-in guard answers it, also for an evaluator that would send it.
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"


# ---------------------------------------------------------------------------
# DR-2 Round 13 regressions:
#   P1-1: model switching must never release an unrelated hold despite carried
#         estimate=on or max=2k_tokens constraints
#   P1-2: default evaluator spent-reply branch preserves non-approving
#         estimate=on constraints on expired holds
#   P1-3: model-switching cancellation discards the matched inbound hold
#   P1-4: was_admitted() binds admission evidence to authoritative mandatory
#         config (rejecting wrappers that delegate with a stale cached config)
#   P2-1: expired-hold >10% growth fallback preserves default estimate=on
#   P2-2: wrapped evaluation never reapplies a spent block-0 ceiling to
#         subsequent tool results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "directive",
    ["[TPK: estimate=on]", "[TPK: max=2k_tokens]"],
    ids=["estimate-on", "max-2k-tokens"],
)
def test_dr2_r13_p1_model_switch_does_not_release_unrelated_hold_on_carried_constraints(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, directive: str
):
    """Switching gpt-4o-mini -> gpt-4o with carried estimate/ceiling never releases unrelated hold."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: allow=once] " + mini_req["messages"][-1]["content"],
        f"{directive} Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert r.sent == []
    assert sorted(r.holds) == ["pending", "pending"]
    if directive == "[TPK: estimate=on]":
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    else:
        assert resp.status_code == 402


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r13_p2_default_spent_late_approval_preserves_new_estimate_on(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Default evaluator spent late-approval branch preserves new [TPK: estimate=on]."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()  # Default unwrapped evaluator.

    first_req = _request("[TPK: max=2k_tokens] Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    approved = r.post(
        _merged_blocks_request("[TPK: max=2k_tokens] Original report.", "yes", model="gpt-4o")
    )
    assert approved.status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    # Hold and expire the same original request a second time.
    assert _error(r.post(first_req))["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE status = 'pending'",
            (time.time() - 60,),
        )
        db.commit()

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    est_resp = r.post(
        _merged_blocks_request(
            "[TPK: max=2k_tokens] Original report.",
            "[TPK: estimate=on] yes",
            model="gpt-4o",
        )
    )
    assert est_resp.status_code == 200
    assert est_resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r13_p3_model_switching_cancel_discards_inbound_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Model-switching cancel discards the matched inbound hold so a later 'yes' cannot run it."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    active["on"] = True
    cancel_resp = r.post(
        _merged_blocks_request(mini_req["messages"][-1]["content"], "no", model="gpt-4o-mini")
    )
    assert cancel_resp.status_code == 200
    assert r.sent == []
    assert "cancel" in r.audits
    assert r.holds == ["discarded"]

    active["on"] = False
    after = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o-mini"))
    assert after.status_code == 200
    assert all(b"Mini report." not in sent for sent in r.sent)
    assert r.holds == ["discarded"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r13_p4_was_admitted_rejects_wrapper_using_stale_cached_config(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """A wrapper delegating with a stale cached config cannot bypass the current session cap."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    # Load a stale config BEFORE the $0.0001 session cap is configured.
    stale_cfg = _load_guard_config()
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)

    resp = r.post(_request("Fresh request over current session cap.", model="gpt-4o"))
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert r.sent == []
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r13_p5_expired_hold_growth_fallback_preserves_estimate_on(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Expired merged [TPK: estimate=on] yes that grew >10% returns 200 estimate with 0 new holds."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Original report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
        db.commit()

    # Grow input after the held question by >10% of gpt-4o's 128k context window (~15k tokens)
    # while preserving the held prefix so reply_start matches block 1.
    grown = _request(model="gpt-4o")
    grown["messages"][-1]["content"] = [
        {"type": "text", "text": first_req["messages"][-1]["content"]},
        {"type": "text", "text": "extra context " * 5_000},
        {"type": "text", "text": "[TPK: estimate=on] yes"},
    ]
    resp = r.post(grown)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert r.holds == ["pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r13_p6_wrapped_does_not_reapply_spent_block0_ceiling_on_tool_results(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Appending a 120k-char tool result after spent allow=once max=30k_tokens succeeds on both."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("[TPK: allow=once max=30k_tokens] Short question.", model="gpt-4o")
    first_resp = r.post(first_req)
    assert first_resp.status_code == 200
    assert len(r.sent) == 1

    follow = {
        **first_req,
        "messages": [
            *first_req["messages"],
            {"role": "tool", "tool_call_id": "1", "content": "x" * 120_000},
        ],
    }
    second_resp = r.post(follow)
    assert second_resp.status_code == 200
    assert len(r.sent) == 2
    assert b"[TPK:" not in r.sent[1]


# ---------------------------------------------------------------------------
# DR-2 Round 14 regressions:
#   P1-1: cached wrapper config enforces authoritative mandatory limits before
#         consuming a hold on 'yes' replay (0 sends, hold pending, 0 reservations)
#   P1-2: cached wrapper config refusal commits zero approval mutations (no
#         persistent session grant created; expired hold not consumed on late yes)
#   P1-3: model switching preserves inbound hold identity for standalone
#         yes/no/[TPK: cancel] and shared-question different-max_tokens merges
#   P1-4: active inbound hold rejects consuming an unrelated expired final-model
#         hold via ctx.late_pending
#   P1-5: model-switched merged [TPK: estimate=on] yes returns 200 estimate with
#         both holds pending, both with and without earlier [TPK: cancel] lead
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r14_p1_cached_config_blocks_over_cap_yes_replay(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Cached wrapper config cannot bypass authoritative session cap on 'yes' replay."""
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    assert _error(r.post(_request("Original report.", model="gpt-4o")))["type"] == SOFT

    stale_cfg = _load_guard_config()
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)

    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    error = _error(resp)
    assert error["type"] == SOFT
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert r.sent == []
    assert r.holds == ["pending"]
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("case", ["session-grant", "late-yes"])
def test_dr2_r14_p2_cached_config_refusal_leaves_no_approval_mutations(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, case: str
):
    """Cached wrapper refusal creates no session grant and consumes no expired hold."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    if case == "late-yes":
        assert _error(r.post(_request("Original report.", model="gpt-4o")))["type"] == SOFT
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            db.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 60,))
            db.commit()

    stale_cfg = _load_guard_config()
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.0001")

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)

    if case == "session-grant":
        resp = r.post(_request("[TPK: allow=session] Original report.", model="gpt-4o"))
        error = _error(resp)
        assert error["type"] == SOFT
        assert error["reason"] == "session_cumulative_cost_exceeded"
        assert r.sent == []
        assert r.rows("budget_reservations", "status") == []

        # Restore previous cap and verify no persistent grant was leaked.
        monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0")
        monkeypatch.setattr(guard, "evaluate", orig_eval)
        follow = r.post(_request("Unrelated follow-up after cap restored.", model="gpt-4o"))
        assert _error(follow)["type"] == SOFT
        assert r.sent == []
    else:
        before_uses = sorted(r.rows("expired_approval_uses", "reply_hash"))
        resp = r.post(_request("yes", model="gpt-4o"))
        error = _error(resp)
        assert error["type"] == SOFT
        assert error["reason"] == "session_cumulative_cost_exceeded"
        assert r.sent == []
        assert r.holds == ["pending"]
        assert sorted(r.rows("expired_approval_uses", "reply_hash")) == before_uses
        assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "action",
    ["standalone-yes", "standalone-no", "standalone-cancel", "shared-text-merged-yes"],
)
def test_dr2_r14_p3_model_switch_selects_inbound_hold_for_standalone_and_shared_text(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, action: str
):
    """Model switching resolves standalone yes/no/cancel and shared-text merges on inbound hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Original report.", model="gpt-4o-mini", max_tokens=128)
    assert _error(r.post(mini_req))["type"] == SOFT
    gpt4o_text = (
        "Original report." if action == "shared-text-merged-yes" else "Unrelated GPT-4o report."
    )
    gpt4o_req = _request(gpt4o_text, model="gpt-4o", max_tokens=4096)
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    if action == "standalone-yes":
        req = _request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o-mini")
    elif action == "standalone-no":
        req = _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o-mini")
    elif action == "standalone-cancel":
        req = _request(messages=[{"role": "user", "content": "[TPK: cancel]"}], model="gpt-4o-mini")
    else:
        req = _merged_blocks_request("Original report.", "yes", model="gpt-4o-mini")

    resp = r.post(req)
    assert resp.status_code == 200

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())

    if action in ("standalone-yes", "shared-text-merged-yes"):
        assert len(r.sent) == 1
        sent_json = json.loads(r.sent[0])
        assert sent_json["model"] == "gpt-4o-mini"
        assert sent_json["max_tokens"] == 128
        assert by_model == {"gpt-4o-mini": "consumed", "gpt-4o": "pending"}
    else:
        assert r.sent == []
        assert by_model == {"gpt-4o-mini": "discarded", "gpt-4o": "pending"}


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r14_p4_active_inbound_hold_does_not_consume_unrelated_expired_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Active mini hold + unrelated expired gpt-4o hold never consumes the expired hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE model = 'gpt-4o'",
            (time.time() - 60,),
        )
        db.commit()

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: allow=once] Mini report.",
        "Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())
    assert by_model == {"gpt-4o-mini": "pending", "gpt-4o": "pending"}


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("lead", ["with-cancel", "plain"])
def test_dr2_r14_p5_model_switch_estimate_on_overrides_earlier_cancel_and_reprompt(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, lead: str
):
    """Merged [TPK: estimate=on] yes on mini->4o returns 200 estimate with both holds pending."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT
    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    first_block = "[TPK: cancel] Mini report." if lead == "with-cancel" else "Mini report."
    merged = _merged_blocks_request(first_block, "[TPK: estimate=on] yes", model="gpt-4o-mini")
    resp = r.post(merged)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert sorted(r.holds) == ["pending", "pending"]


# ---------------------------------------------------------------------------
# DR-2 Round 15 regressions:
#   P1-1: merge_pre_lookup() preserves final-model directives, verification,
#         and non-approving constraints independently of inbound hold ownership
#   P1-2: stale-config refusal preserves InboundGuardContext.deferred_cancel
#         and revokes an active session grant before returning 402
#   P1-3: stale-config wrapper enforces newly configured rolling caps including
#         in-flight spend on both approved replays and fresh session grants
#   P1-4: expired inbound hold keeps switched standalone yes/no/[TPK: cancel]
#         bound to the inbound model instead of consuming/discarding an
#         unrelated active target-model hold
#   P1-5: ambiguous merged reply after [TPK: cancel] or [TPK: allow=session] on
#         an active inbound hold reprompts with 0 sends, 0 grants, and unrelated
#         holds preserved
#   P2-1: explicit [TPK: cancel estimate=on] resolves cancel before carried
#         estimate_only and discards the inbound hold
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("evaluator", ["wrapped", "passthrough", "passthrough-prefix"])
def test_dr2_r15_p1_model_switch_preserves_final_model_estimate_and_verification(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, evaluator: str
):
    """Switching mini->4o keeps final-model [TPK: estimate=on] and directive verification."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not active["on"]:
            return body, 100, 100, 0
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = "gpt-4o"
        if evaluator == "passthrough-prefix":
            for msg in data.get("messages", []):
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and isinstance(block.get("text"), str):
                            block["text"] = "[VAULT_CTX] " + block["text"]
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(hook)

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT
    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    if evaluator == "wrapped":
        _wrap_evaluate(monkeypatch)
    else:
        monkeypatch.setattr(
            guard,
            "evaluate",
            lambda body, *_a, **_kw: guard.GuardOutcome(kind="forward", body=body),
        )

    active["on"] = True
    merged = _merged_blocks_request(
        "[TPK: allow=once] " + gpt4o_req["messages"][-1]["content"],
        "[TPK: estimate=on] yes",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    # The built-in guard answers it, also for an evaluator that would send it.
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert sorted(r.holds) == ["pending", "pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r15_p2_stale_config_refusal_revokes_canceled_session_grant(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Stale-config hard-stop refusal still commits deferred [TPK: cancel] revocation."""
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    # Establish an active persistent session grant.
    first = r.post(_request("[TPK: allow=session] Initial report.", model="gpt-4o"))
    assert first.status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    # Cache config before tightening the hard stop.
    stale_cfg = _load_guard_config()
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)

    cancel_resp = r.post(_request("[TPK: cancel] Write a haiku instead.", model="gpt-4o"))
    assert cancel_resp.status_code == 402
    assert r.sent == []

    # Restore the hard stop and verify the session grant was revoked.
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0")
    monkeypatch.setattr(guard, "evaluate", orig_eval)
    after = r.post(_request("Unrelated costly request after cancel.", model="gpt-4o"))
    assert _error(after)["type"] == SOFT
    assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("case", ["replay", "session-grant"])
def test_dr2_r15_p3_stale_config_enforces_in_flight_agent_rolling_cap(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, case: str
):
    """Stale wrapper cannot bypass newly configured agent cap with 99k tokens in flight."""
    from tokenpak.proxy.tokenpak_guard import rolling_caps as _rc
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config
    from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    agent_headers = {"X_TokenPak_Agent": "agent-r15"}
    if case == "replay":
        assert (
            _error(r.post(_request("Original report.", model="gpt-4o"), **agent_headers))["type"]
            == SOFT
        )

    # Cache config BEFORE configuring the 100k per-agent rolling cap.
    stale_cfg = _load_guard_config()

    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "100000")

    ticket: str | None = None
    if reservations == "0":
        caps_cfg = _rc.RollingCapsConfig(
            enabled=True,
            window_seconds=3600,
            per_agent_max_tokens_total=100_000,
        )
        breach, ticket = _rc.check_rolling_caps_and_admit(
            agent_id="agent-r15",
            projected_cost_usd=0.01,
            projected_input_tokens=99_000,
            projected_output_tokens=0,
            projected_cache_read_tokens=0,
            config=caps_cfg,
            monitor_db_path=str(r.dir / "monitor.db"),
            session_id="inflight-sess",
        )
        assert breach is None
        assert ticket is not None
    else:
        res_store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
        res_caps = _rc.RollingCapsConfig(
            enabled=True,
            window_seconds=3600,
            per_agent_max_tokens_total=100_000,
        )
        ref, breach = res_store.reserve(
            session_id="inflight-sess",
            agent_id="agent-r15",
            owner_instance_id=r.proxy._guard_snapshot_owner_id,
            request_id="req-inflight-99k",
            projection=Projection(
                cost_usd=0.01,
                input_tokens=99_000,
                output_tokens=0,
                cache_read_tokens=0,
            ),
            caps=res_caps,
            ttl_seconds=300,
        )
        assert breach is None
        assert ref is not None

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)
    try:
        if case == "replay":
            resp = r.post(
                _request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"),
                **agent_headers,
            )
            assert resp.status_code == 402
            assert r.sent == []
            assert r.holds == ["pending"]
        else:
            resp = r.post(
                _request("[TPK: allow=session] Fresh costly report.", model="gpt-4o"),
                **agent_headers,
            )
            assert resp.status_code == 402
            assert r.sent == []

            # Disable rolling cap and verify no persistent session grant leaked.
            monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "0")
            monkeypatch.setattr(guard, "evaluate", orig_eval)
            follow = r.post(_request("Unrelated follow-up.", model="gpt-4o"), **agent_headers)
            assert _error(follow)["type"] == SOFT
            assert r.sent == []
    finally:
        if ticket is not None:
            _rc.settle_pending_spend(ticket)


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("reply", ["yes", "no", "[TPK: cancel]"])
@pytest.mark.parametrize("swept", [False, True], ids=["unswept", "swept"])
def test_dr2_r15_p4_expired_inbound_hold_blocks_switched_standalone_replies_hitting_target(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, reply: str, swept: bool
):
    """Expired mini hold keeps switched standalone yes/no/cancel off unrelated active 4o hold."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE model = 'gpt-4o-mini'",
            (time.time() - 60,),
        )
        db.commit()
    if swept:
        PendingStore(str(r.dir / "guard.db")).expire_old()

    active["on"] = True
    resp = r.post(_request(messages=[{"role": "user", "content": reply}], model="gpt-4o-mini"))
    assert resp.status_code == 200

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())

    assert by_model["gpt-4o"] == "pending"
    assert all(b"Unrelated GPT-4o report." not in sent for sent in r.sent)
    if reply == "yes":
        assert by_model["gpt-4o-mini"] == "consumed"
    else:
        assert r.sent == []
        assert by_model["gpt-4o-mini"] == "discarded"


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("scenario", ["cancel-with-target", "session-without-target"])
def test_dr2_r15_p5_ambiguous_merged_reply_after_cancel_or_session_reprompts(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, scenario: str
):
    """Ambiguous merged reply after [TPK: cancel]/[TPK: allow=session] reprompts on inbound hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT
    if scenario == "cancel-with-target":
        gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
        assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    lead = "[TPK: cancel] " if scenario == "cancel-with-target" else "[TPK: allow=session] "
    merged = _merged_blocks_request(
        lead + mini_req["messages"][-1]["content"],
        "Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 402
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())

    if scenario == "cancel-with-target":
        assert by_model == {"gpt-4o-mini": "pending", "gpt-4o": "pending"}
    else:
        assert by_model == {"gpt-4o-mini": "pending"}
        # Confirm no persistent session grant was created.
        active["on"] = False
        assert (
            r.post(
                _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o-mini")
            ).status_code
            == 200
        )
        follow = r.post(_request("Unrelated costly request.", model="gpt-4o"))
        assert _error(follow)["type"] == SOFT
        assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r15_p6_cancel_estimate_on_keeps_switched_inbound_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """An estimate changes nothing, so [TPK: cancel estimate=on] cancels nothing."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    active["on"] = True
    merged = _merged_blocks_request(
        mini_req["messages"][-1]["content"],
        "[TPK: cancel estimate=on]",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert "cancel" not in r.audits
    assert r.sent == []
    assert r.holds == ["pending"]

    # The hold still takes its answer.
    active["on"] = False
    after = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o-mini"))
    assert after.status_code == 200
    assert [b"Mini report." in sent for sent in r.sent] == [True]
    assert r.holds == ["consumed"]


# ---------------------------------------------------------------------------
# DR-2 Round 16 regressions:
#   P1-1: public guard.evaluate() applies authoritative config before its
#         disabled shortcut (covering estimate=on, rolling caps, and
#         hard-blocked deferred cancellation)
#   P1-2: ambiguous merged replies carrying ceilings on an active inbound hold
#         reprompt with 0 sends, 0 grants, and unrelated holds preserved
#   P1-3: merged [TPK: estimate=on] (bare or with text) behind a superseded
#         block-0 [TPK: cancel] returns 200 estimate with both holds pending
#   P1-4: inbound hold expiry occurring during a model-switching hook preserves
#         inbound hold ownership (mini consumed, unrelated gpt-4o pending)
#   P1-5: durable rolling-cap refusal prevents hold consumption and session
#         grant creation regardless of config object identity
#   P2-1: cached 600s standard config uses live 1s pending_ttl_seconds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("case", ["estimate-on", "rolling-cap", "hard-block-cancel"])
def test_dr2_r16_p1_cached_disabled_config_cannot_bypass_authoritative_guard(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, case: str
):
    """Cached enabled=False wrapper config cannot bypass the proxy's live guard."""
    from dataclasses import replace as _dc_replace

    from tokenpak.proxy.tokenpak_guard import rolling_caps as _rc
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config
    from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    disabled_cfg = _dc_replace(_load_guard_config(), enabled=False)
    orig_eval = guard.evaluate

    def disabled_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = disabled_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    if case == "estimate-on":
        monkeypatch.setattr(guard, "evaluate", disabled_wrapper)
        resp = r.post(_request("[TPK: estimate=on] Original report.", model="gpt-4o"))
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
        assert r.sent == []
    elif case == "rolling-cap":
        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "100000")
        agent_headers = {"X_TokenPak_Agent": "agent-r16-p1"}
        ticket: str | None = None
        if reservations == "0":
            caps_cfg = _rc.RollingCapsConfig(
                enabled=True,
                window_seconds=3600,
                per_agent_max_tokens_total=100_000,
            )
            breach, ticket = _rc.check_rolling_caps_and_admit(
                agent_id="agent-r16-p1",
                projected_cost_usd=0.01,
                projected_input_tokens=99_000,
                projected_output_tokens=0,
                projected_cache_read_tokens=0,
                config=caps_cfg,
                monitor_db_path=str(r.dir / "monitor.db"),
                session_id="inflight-r16",
            )
            assert breach is None
            assert ticket is not None
        else:
            res_store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
            res_caps = _rc.RollingCapsConfig(
                enabled=True,
                window_seconds=3600,
                per_agent_max_tokens_total=100_000,
            )
            ref, breach = res_store.reserve(
                session_id="inflight-r16",
                agent_id="agent-r16-p1",
                owner_instance_id=r.proxy._guard_snapshot_owner_id,
                request_id="req-inflight-r16",
                projection=Projection(
                    cost_usd=0.01,
                    input_tokens=99_000,
                    output_tokens=0,
                    cache_read_tokens=0,
                ),
                caps=res_caps,
                ttl_seconds=300,
            )
            assert breach is None
            assert ref is not None
        monkeypatch.setattr(guard, "evaluate", disabled_wrapper)
        try:
            resp = r.post(_request("Fresh costly report.", model="gpt-4o"), **agent_headers)
            error = _error(resp)
            if reservations == "0":
                assert error["type"] == "tokenpak_spend_guard_rolling_cap_blocked"
                assert "rolling_cap_block" in r.audits
            else:
                assert error["type"] == "tokenpak_spend_guard_reservation_blocked"
                assert "reservation_block" in r.audits
            assert r.holds == []
            assert r.sent == []
        finally:
            if ticket is not None:
                _rc.settle_pending_spend(ticket)
    else:
        first = r.post(_request("[TPK: allow=session] Initial report.", model="gpt-4o"))
        assert first.status_code == 200
        assert len(r.sent) == 1
        r.sent.clear()

        monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
        monkeypatch.setattr(guard, "evaluate", disabled_wrapper)
        cancel_resp = r.post(_request("[TPK: cancel] Write a haiku instead.", model="gpt-4o"))
        assert cancel_resp.status_code == 402
        assert r.sent == []

        monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0")
        monkeypatch.setattr(guard, "evaluate", orig_eval)
        follow = r.post(_request("Unrelated costly request.", model="gpt-4o"))
        assert _error(follow)["type"] == SOFT
        assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("scenario", ["session-no-target", "cancel-with-target"])
def test_dr2_r16_p2_ambiguous_merged_reply_with_ceiling_reprompts_on_inbound_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, scenario: str
):
    """Ambiguous merged reply with a ceiling reprompts on active inbound hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT
    if scenario == "cancel-with-target":
        gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
        assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    lead = "[TPK: allow=session] " if scenario == "session-no-target" else "[TPK: cancel] "
    merged = _merged_blocks_request(
        lead + mini_req["messages"][-1]["content"],
        "[TPK: max=100k_tokens] Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 402
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())

    if scenario == "cancel-with-target":
        assert by_model == {"gpt-4o-mini": "pending", "gpt-4o": "pending"}
    else:
        assert by_model == {"gpt-4o-mini": "pending"}
        active["on"] = False
        assert (
            r.post(
                _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o-mini")
            ).status_code
            == 200
        )
        follow = r.post(_request("Unrelated costly request.", model="gpt-4o"))
        assert _error(follow)["type"] == SOFT
        assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("reply_text", ["bare", "with-text"])
def test_dr2_r16_p3_estimate_only_merged_reply_after_cancel_preserves_unrelated_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, reply_text: str
):
    """Merged [TPK: estimate=on] (bare or with text) behind [TPK: cancel] preserves both holds."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT
    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    active["on"] = True
    second = (
        "[TPK: estimate=on]"
        if reply_text == "bare"
        else "[TPK: estimate=on] Translate the new report."
    )
    merged = _merged_blocks_request(
        "[TPK: cancel] " + mini_req["messages"][-1]["content"],
        second,
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    assert sorted(r.holds) == ["pending", "pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r16_p4_expiry_during_switching_hook_preserves_inbound_hold_ownership(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Inbound hold expiring during a model-switching hook consumes mini and keeps 4o pending."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    state = {"active": False, "delay": 0.0}

    def delayed_switch_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not state["active"]:
            return body, 100, 100, 0
        if state["delay"] > 0:
            time.sleep(state["delay"])
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(delayed_switch_hook)

    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "2")
    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "600")
    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    assert _error(r.post(gpt4o_req))["type"] == SOFT

    state["active"] = True
    state["delay"] = 2.3
    merged = _merged_blocks_request(
        "[TPK: cancel] " + mini_req["messages"][-1]["content"],
        "yes",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        by_model = dict(db.execute("SELECT model, status FROM pending_requests").fetchall())
    assert by_model == {"gpt-4o-mini": "consumed", "gpt-4o": "pending"}


@pytest.mark.parametrize("cfg_kind", ["original-object", "equal-copy"])
@pytest.mark.parametrize("case", ["replay", "session-grant"])
def test_dr2_r16_p5_durable_rolling_refusal_never_mutates_approval_state(
    rig, monkeypatch: pytest.MonkeyPatch, cfg_kind: str, case: str
):
    """Durable 99k/100k refusal keeps replay pending and leaks no grant for any config identity."""
    from dataclasses import replace as _dc_replace

    from tokenpak.proxy.tokenpak_guard import rolling_caps as _rc
    from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    agent_headers = {"X_TokenPak_Agent": "agent-r16-p5"}
    if case == "replay":
        assert (
            _error(r.post(_request("Original report.", model="gpt-4o"), **agent_headers))["type"]
            == SOFT
        )

    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "100000")

    res_store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
    res_caps = _rc.RollingCapsConfig(
        enabled=True,
        window_seconds=3600,
        per_agent_max_tokens_total=100_000,
    )
    ref, breach = res_store.reserve(
        session_id="inflight-r16-p5",
        agent_id="agent-r16-p5",
        owner_instance_id=r.proxy._guard_snapshot_owner_id,
        request_id="req-inflight-r16-p5",
        projection=Projection(
            cost_usd=0.01,
            input_tokens=99_000,
            output_tokens=0,
            cache_read_tokens=0,
        ),
        caps=res_caps,
        ttl_seconds=300,
    )
    assert breach is None
    assert ref is not None

    orig_eval = guard.evaluate

    def wrapper(body, model, session_id, headers=None, **kwargs):
        if cfg_kind == "equal-copy" and kwargs.get("config") is not None:
            kwargs["config"] = _dc_replace(kwargs["config"])
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", wrapper)
    if case == "replay":
        resp = r.post(
            _request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"),
            **agent_headers,
        )
        assert resp.status_code == 402
        assert r.sent == []
        assert r.holds == ["pending"]
    else:
        resp = r.post(
            _request("[TPK: allow=session] Fresh costly report.", model="gpt-4o"),
            **agent_headers,
        )
        assert resp.status_code == 402
        assert r.sent == []

        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "0")
        monkeypatch.setattr(guard, "evaluate", orig_eval)
        follow = r.post(_request("Unrelated follow-up.", model="gpt-4o"), **agent_headers)
        assert _error(follow)["type"] == SOFT
        assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r16_p6_cached_config_uses_live_pending_ttl(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Cached 600s config honors reduced live 1s pending_ttl_seconds on hold creation."""
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "600")
    r = rig()

    stale_cfg = _load_guard_config()
    assert stale_cfg.pending_ttl_seconds == 600
    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "1")

    orig_eval = guard.evaluate

    def stale_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = stale_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_wrapper)

    first_req = _request("Original 1s TTL report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    time.sleep(1.3)
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert resp.status_code == 200
    # After 1.3s the 1s hold expired; original held bytes must NOT be replayed.
    assert all(b"Original 1s TTL report." not in sent for sent in r.sent)


# ---------------------------------------------------------------------------
# DR-2 Round 17 regressions:
#   P1-1: expired inbound hold + unrelated active target hold keeps merged
#         replies bound to the inbound model (never replaying/discarding the
#         unrelated target hold or creating a session grant from block 0)
#   P1-2: inbound hold expiry during a model-switching hook never revives a
#         superseded block-0 [TPK: allow=session] on an ambiguous merged reply
#   P1-3: concurrent cancellation of the inbound hold during a switching hook
#         never lets a superseded block-0 [TPK: cancel] or [TPK: allow=session]
#         discard an unrelated target hold or create a session grant
#   P1-4: wrapped durable 402 refuses before spending bare max=100k_tokens or
#         debiting an existing persistent session grant's dollar balance
#   P1-5: wrapped untagged durable fleet refusal (14.999M / 15M default cap)
#         leaves the hold pending with 0 sends regardless of config identity
#   P2-1: cached enabled=True config cannot override a disabled live guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("variant", ["allow-session-max", "cancel-estimate"])
def test_dr2_r17_p1_expired_inbound_hold_keeps_merged_reply_off_unrelated_target(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, variant: str
):
    """Expired mini hold keeps merged ceiling/estimate replies off unrelated active 4o hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    mini_err = _error(r.post(mini_req))
    assert mini_err["type"] == SOFT
    mini_pid = mini_err["pending_id"]
    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    target_err = _error(r.post(gpt4o_req))
    assert target_err["type"] == SOFT
    target_pid = target_err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, mini_pid),
        )
        db.commit()

    active["on"] = True
    if variant == "allow-session-max":
        merged = _merged_blocks_request(
            "[TPK: allow=session] " + mini_req["messages"][-1]["content"],
            "[TPK: max=100k_tokens] Translate the new report.",
            model="gpt-4o-mini",
        )
        resp = r.post(merged)
        assert resp.status_code == 200
        assert len(r.sent) == 1
        assert all(b"Unrelated GPT-4o report." not in sent for sent in r.sent)
        assert all(b"[TPK:" not in sent for sent in r.sent)
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            rows = db.execute(
                "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
            ).fetchall()
            grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
        assert rows == [(mini_pid, "gpt-4o-mini", "discarded"), (target_pid, "gpt-4o", "pending")]
        assert grants == 0

        # Identical retry must neither revive block-0 allow=session nor replay/duplicate target.
        r.sent.clear()
        retry = r.post(merged)
        retry_err = _error(retry)
        assert retry.status_code == 402
        assert retry_err["pending_id"] == target_pid
        assert r.sent == []
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            rows_after = db.execute(
                "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
            ).fetchall()
            grants_after = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
        assert rows_after == [
            (mini_pid, "gpt-4o-mini", "discarded"),
            (target_pid, "gpt-4o", "pending"),
        ]
        assert grants_after == 0
    else:
        merged = _merged_blocks_request(
            "[TPK: cancel] " + mini_req["messages"][-1]["content"],
            "[TPK: estimate=on]",
            model="gpt-4o-mini",
        )
        for _ in range(2):
            resp = r.post(merged)
            assert resp.status_code == 200
            assert resp.headers.get("X-TokenPak-Guard") == "estimate"
            assert r.sent == []
            with closing(sqlite3.connect(r.dir / "guard.db")) as db:
                pending_rows = db.execute(
                    "SELECT pending_id, model, status FROM pending_requests "
                    "WHERE status = 'pending' ORDER BY rowid"
                ).fetchall()
            assert (target_pid, "gpt-4o", "pending") in pending_rows
            assert [row for row in pending_rows if row[1] == "gpt-4o"] == [
                (target_pid, "gpt-4o", "pending")
            ]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r17_p2_expiry_during_hook_never_revives_superseded_session_grant(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Ambiguous merged reply behind [TPK: allow=session] stays 402 on initial and retry."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    state = {"active": False, "delay": 0.0}

    def delayed_switch_hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        if not state["active"]:
            return body, 100, 100, 0
        if state["delay"] > 0:
            time.sleep(state["delay"])
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(delayed_switch_hook)

    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "2")
    mini_req = _request("Mini report.", model="gpt-4o-mini")
    mini_err = _error(r.post(mini_req))
    assert mini_err["type"] == SOFT
    mini_pid = mini_err["pending_id"]
    monkeypatch.setenv("TOKENPAK_GUARD_PENDING_TTL", "600")

    state["active"] = True
    state["delay"] = 2.3
    merged = _merged_blocks_request(
        "[TPK: allow=session] " + mini_req["messages"][-1]["content"],
        "Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    first_err = _error(resp)
    assert resp.status_code == 402
    assert r.sent == []
    new_pid = first_err["pending_id"]
    assert new_pid and new_pid != mini_pid
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows == [(mini_pid, "gpt-4o-mini", "discarded"), (new_pid, "gpt-4o", "pending")]
    assert grants == 0

    # Identical retry must never revive superseded block-0 allow=session or consume new_pid.
    state["delay"] = 0.0
    retry = r.post(merged)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["pending_id"] == new_pid
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows_after = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants_after = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows_after == [(mini_pid, "gpt-4o-mini", "discarded"), (new_pid, "gpt-4o", "pending")]
    assert grants_after == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("scenario", ["cancel-with-target", "session-no-target"])
def test_dr2_r17_p3_concurrent_cancel_in_hook_never_revives_superseded_block0(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, scenario: str
):
    """Cancelling mini hold mid-hook never revives block-0 cancel/allow=session on first or retry."""
    import sqlite3
    import threading
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    state: dict[str, Any] = {
        "active": False,
        "rig": None,
        "cancel_started": False,
        "cancel_status": 0,
    }

    def cancelling_switch_hook(
        body: bytes, _model: str, _trace: Any
    ) -> tuple[bytes, int, int, int]:
        if not state["active"]:
            return body, 100, 100, 0
        if not state["cancel_started"]:
            state["cancel_started"] = True
            cancel_resp: list[Any] = []

            def send_cancel() -> None:
                cancel_resp.append(
                    state["rig"].post(
                        _request(messages=[{"role": "user", "content": "no"}], model="gpt-4o-mini")
                    )
                )

            t = threading.Thread(target=send_cancel)
            t.start()
            t.join(timeout=15)
            assert cancel_resp
            state["cancel_status"] = cancel_resp[0].status_code
        elif state["cancel_status"] == 0:
            return body, 100, 100, 0
        data = json.loads(body)
        if data.get("model") == "gpt-4o-mini":
            data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(cancelling_switch_hook)
    state["rig"] = r

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    mini_err = _error(r.post(mini_req))
    assert mini_err["type"] == SOFT
    mini_pid = mini_err["pending_id"]
    target_pid = ""
    if scenario == "cancel-with-target":
        gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
        target_err = _error(r.post(gpt4o_req))
        assert target_err["type"] == SOFT
        target_pid = target_err["pending_id"]

    state["active"] = True
    lead = "[TPK: cancel] " if scenario == "cancel-with-target" else "[TPK: allow=session] "
    merged = _merged_blocks_request(
        lead + mini_req["messages"][-1]["content"],
        "Translate the new report.",
        model="gpt-4o-mini",
    )
    resp = r.post(merged)
    first_err = _error(resp)
    assert state["cancel_status"] == 200
    assert resp.status_code == 402
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]

    if scenario == "cancel-with-target":
        assert first_err["pending_id"] == target_pid
        assert rows == [(mini_pid, "gpt-4o-mini", "discarded"), (target_pid, "gpt-4o", "pending")]
        expected_pid = target_pid
    else:
        assert grants == 0
        expected_pid = first_err["pending_id"]
        assert expected_pid and expected_pid != mini_pid
        assert rows == [(mini_pid, "gpt-4o-mini", "discarded"), (expected_pid, "gpt-4o", "pending")]

    # Identical retry must never revive superseded block-0 cancel or allow=session.
    retry = r.post(merged)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["pending_id"] == expected_pid
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows_after = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants_after = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows_after == [
        (mini_pid, "gpt-4o-mini", "discarded"),
        (expected_pid, "gpt-4o", "pending"),
    ]
    assert grants_after == 0


@pytest.mark.parametrize("case", ["bare-ceiling", "session-grant-balance"])
def test_dr2_r17_p4_wrapped_durable_refusal_preserves_ceiling_claim_and_grant_balance(
    rig, monkeypatch: pytest.MonkeyPatch, case: str
):
    """Wrapped durable 402 neither spends bare max=100k_tokens nor debits a session grant."""
    import sqlite3
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard import rolling_caps as _rc
    from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    agent_headers = {"X_TokenPak_Agent": "agent-r17-p4"}
    before_balance: float | None = None
    if case == "session-grant-balance":
        first = r.post(
            _request("[TPK: allow=session max=$5] Initial report.", model="gpt-4o"),
            **agent_headers,
        )
        assert first.status_code == 200
        assert len(r.sent) == 1
        r.sent.clear()
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            (before_balance,) = db.execute(
                "SELECT remaining_cost FROM context_approvals"
            ).fetchone()
        assert before_balance is not None and before_balance > 0

    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "100000")
    res_store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
    res_caps = _rc.RollingCapsConfig(
        enabled=True,
        window_seconds=3600,
        per_agent_max_tokens_total=100_000,
    )
    reserve_tokens = 70_000 if case == "session-grant-balance" else 99_000
    ref, breach = res_store.reserve(
        session_id="inflight-r17-p4",
        agent_id="agent-r17-p4",
        owner_instance_id=r.proxy._guard_snapshot_owner_id,
        request_id="req-inflight-r17-p4",
        projection=Projection(
            cost_usd=0.01,
            input_tokens=reserve_tokens,
            output_tokens=0,
            cache_read_tokens=0,
        ),
        caps=res_caps,
        ttl_seconds=300,
    )
    assert breach is None and ref is not None

    if case == "bare-ceiling":
        req = _request("[TPK: max=100k_tokens] Fresh report.", model="gpt-4o")
        resp = r.post(req, **agent_headers)
        assert resp.status_code == 402
        assert _error(resp)["type"] == "tokenpak_spend_guard_reservation_blocked"
        assert r.sent == []
        # After releasing the rolling cap, the unspent bare ceiling still authorizes once.
        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "0")
        retry = r.post(req, **agent_headers)
        assert retry.status_code == 200
        assert len(r.sent) == 1
    else:
        resp = r.post(_request("Second costly report.", model="gpt-4o"), **agent_headers)
        assert resp.status_code == 402
        assert _error(resp)["type"] == "tokenpak_spend_guard_reservation_blocked"
        assert r.sent == []
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            (after_balance,) = db.execute("SELECT remaining_cost FROM context_approvals").fetchone()
        assert after_balance == before_balance


@pytest.mark.parametrize("cfg_kind", ["original-object", "equal-copy"])
def test_dr2_r17_p5_wrapped_untagged_default_fleet_cap_preserves_hold(
    rig, monkeypatch: pytest.MonkeyPatch, cfg_kind: str
):
    """Untagged 14.999M/15M default fleet refusal keeps hold pending regardless of config identity."""
    from dataclasses import replace as _dc_replace

    from tokenpak.proxy.tokenpak_guard import rolling_caps as _rc
    from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    assert _error(r.post(_request("Original report.", model="gpt-4o")))["type"] == SOFT

    res_store = ReservationStore(str(r.dir / "guard.db"), str(r.dir / "monitor.db"))
    res_caps = _rc.RollingCapsConfig(
        enabled=True,
        window_seconds=3600,
        per_fleet_max_tokens_total=15_000_000,
    )
    ref, breach = res_store.reserve(
        session_id="inflight-r17-p5",
        agent_id="",
        owner_instance_id=r.proxy._guard_snapshot_owner_id,
        request_id="req-inflight-r17-p5",
        projection=Projection(
            cost_usd=0.01,
            input_tokens=14_999_000,
            output_tokens=0,
            cache_read_tokens=0,
        ),
        caps=res_caps,
        ttl_seconds=300,
    )
    assert breach is None and ref is not None

    orig_eval = guard.evaluate

    def wrapper(body, model, session_id, headers=None, **kwargs):
        if cfg_kind == "equal-copy" and kwargs.get("config") is not None:
            kwargs["config"] = _dc_replace(kwargs["config"])
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", wrapper)
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    error = _error(resp)
    assert resp.status_code == 402
    assert error["type"] == "tokenpak_spend_guard_reservation_blocked"
    assert not error.get("approval_used")
    assert r.sent == []
    assert r.holds == ["pending"]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r17_p6_cached_enabled_config_cannot_override_disabled_live_guard(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """When live guard is disabled, cached enabled=True config forwards yes and keeps hold pending."""
    from tokenpak.proxy.tokenpak_guard.policy import load_config as _load_guard_config

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    assert _error(r.post(_request("Original held report.", model="gpt-4o")))["type"] == SOFT
    enabled_cfg = _load_guard_config()
    assert enabled_cfg.enabled is True

    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    orig_eval = guard.evaluate

    def stale_enabled_wrapper(body, model, session_id, headers=None, **kwargs):
        kwargs["config"] = enabled_cfg
        return orig_eval(body, model, session_id, headers, **kwargs)

    monkeypatch.setattr(guard, "evaluate", stale_enabled_wrapper)
    resp = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert resp.status_code == 200
    assert len(r.sent) == 1
    assert b"Original held report." not in r.sent[0]
    assert json.loads(r.sent[0])["messages"][-1]["content"] == "yes"
    assert r.holds == ["pending"]


# ---------------------------------------------------------------------------
# DR-2 Round 18 regressions:
#   P1-1: single-use merged approval fingerprint stays identical between
#         default and wrapped evaluators even when block 0 has a superseded
#         directive ([TPK: reason=original])
#   P1-2: retrying a merged reply after inbound hold discard never revives
#         superseded block-0 directives, and retrying a rejected oversized
#         late approval (earlier_hold_expired) never releases its replacement
#         hold
#   P2-1: expired inbound merged replies switched to a target model with an
#         existing active hold preserve that hold (reprompting its pending_id)
#         instead of creating duplicate pending target-model rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "sequence",
    ["default-to-wrapped", "wrapped-to-default"],
)
def test_dr2_r18_p1_single_use_merged_approval_consistent_across_evaluators(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, sequence: str
):
    """Same merged [TPK: reason=original] + [TPK: allow=once] reply cannot release two holds."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    orig_eval = guard.evaluate

    def _set_wrapped(enabled: bool) -> None:
        if enabled:
            _wrap_evaluate(monkeypatch)
        else:
            monkeypatch.setattr(guard, "evaluate", orig_eval)

    # Hold question 1 (distinct payload via max_tokens=128) and approve with merged reply.
    q1 = _request("Shared report.", model="gpt-4o")
    q1["max_tokens"] = 128
    q1_err = _error(r.post(q1))
    assert q1_err["type"] == SOFT
    q1_pid = q1_err["pending_id"]

    merged = _merged_blocks_request(
        "[TPK: reason=original] " + q1["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o",
    )

    _set_wrapped(sequence == "wrapped-to-default")
    first_reply = r.post(merged)
    assert first_reply.status_code == 200
    assert len(r.sent) == 1
    assert json.loads(r.sent[0])["max_tokens"] == 128
    r.sent.clear()

    # Hold question 2 (distinct payload via max_tokens=256) and replay the EXACT same merged reply
    # using the other evaluator: must be refused (402) and leave q2 pending.
    _set_wrapped(False)
    q2 = _request("Shared report.", model="gpt-4o")
    q2["max_tokens"] = 256
    q2_err = _error(r.post(q2))
    assert q2_err["type"] == SOFT
    q2_pid = q2_err["pending_id"]
    assert q2_pid != q1_pid

    _set_wrapped(sequence == "default-to-wrapped")
    second_reply = r.post(merged)
    assert second_reply.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(q1_pid, "consumed"), (q2_pid, "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize(
    "case",
    [
        "wrapped-same-model-reason-allow-once",
        "wrapped-same-model-session-yes",
        "wrapped-switched-plain-yes",
        "default-same-model-session-yes",
    ],
)
def test_dr2_r18_p2_oversized_late_approval_retry_never_releases_replacement_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, case: str
):
    """Identical retry of an oversized late approval (earlier_hold_expired) stays held."""
    import sqlite3
    from contextlib import closing

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    switched = case == "wrapped-switched-plain-yes"
    if not case.startswith("default-"):
        _wrap_evaluate(monkeypatch)
    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o") if switched else None)

    hold_model = "gpt-4o-mini" if switched else "gpt-4o"
    first_req = _request("Original report.", model=hold_model)
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    first_pid = first_err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, first_pid),
        )
        db.commit()

    # Grow by >10% of gpt-4o's 128k context window (~15k tokens).
    huge = "Extra grown context payload. " * 2600
    base_text = first_req["messages"][-1]["content"]
    if case == "wrapped-same-model-reason-allow-once":
        merged = _request(model=hold_model)
        merged["messages"][-1]["content"] = [
            {"type": "text", "text": "[TPK: reason=original] " + base_text},
            {"type": "text", "text": huge},
            {"type": "text", "text": "[TPK: allow=once] go"},
        ]
    elif case in ("wrapped-same-model-session-yes", "default-same-model-session-yes"):
        merged = _request(model=hold_model)
        merged["messages"][-1]["content"] = [
            {"type": "text", "text": "[TPK: allow=session] " + base_text},
            {"type": "text", "text": huge},
            {"type": "text", "text": "yes"},
        ]
    else:
        active["on"] = True
        merged = _request(model=hold_model)
        merged["messages"][-1]["content"] = [
            {"type": "text", "text": base_text},
            {"type": "text", "text": huge},
            {"type": "text", "text": "yes"},
        ]

    first_late = r.post(merged)
    first_late_err = _error(first_late)
    assert first_late.status_code == 402
    assert first_late_err["reason"] == "earlier_hold_expired"
    replacement_pid = first_late_err["pending_id"]
    assert replacement_pid and replacement_pid != first_pid
    assert r.sent == []

    retry = r.post(merged)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["pending_id"] == replacement_pid
    assert r.sent == []

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        pending_rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests "
            "WHERE status = 'pending' ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert pending_rows == [(replacement_pid, "gpt-4o", "pending")]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("reply_kind", ["plain", "max-2k-tokens"])
def test_dr2_r18_p3_expired_merged_reply_preserves_target_hold_without_duplicates(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, reply_kind: str
):
    """Switching an ambiguous merged reply off an expired mini hold preserves active 4o hold."""
    import sqlite3
    from contextlib import closing

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    mini_err = _error(r.post(mini_req))
    assert mini_err["type"] == SOFT
    mini_pid = mini_err["pending_id"]

    gpt4o_req = _request("Unrelated GPT-4o report.", model="gpt-4o")
    target_err = _error(r.post(gpt4o_req))
    assert target_err["type"] == SOFT
    target_pid = target_err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, mini_pid),
        )
        db.commit()

    active["on"] = True
    second_block = (
        "Translate the new report."
        if reply_kind == "plain"
        else "[TPK: max=2k_tokens] Translate the new report."
    )
    merged = _merged_blocks_request(
        mini_req["messages"][-1]["content"],
        second_block,
        model="gpt-4o-mini",
    )

    for _ in range(2):
        resp = r.post(merged)
        err = _error(resp)
        assert resp.status_code == 402
        if reply_kind == "plain":
            assert err["type"] == REPROMPT
        else:
            # A ceiling can approve, and the question before it is not the held one.
            assert err["type"] == REPROMPT or err["reason"] == "reply_target_uncertain"
        assert err["pending_id"] == target_pid
        assert r.sent == []
        with closing(sqlite3.connect(r.dir / "guard.db")) as db:
            rows = db.execute(
                "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
            ).fetchall()
        assert rows == [(mini_pid, "gpt-4o-mini", "discarded"), (target_pid, "gpt-4o", "pending")]

    # A subsequent yes consumes the original target hold, leaving zero pending rows.
    active["on"] = False
    approve = r.post(_request(messages=[{"role": "user", "content": "yes"}], model="gpt-4o"))
    assert approve.status_code == 200
    assert len(r.sent) == 1
    assert b"Unrelated GPT-4o report." in r.sent[0]
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        pending_after = db.execute(
            "SELECT pending_id, model, status FROM pending_requests WHERE status = 'pending'"
        ).fetchall()
    assert pending_after == []


# ---------------------------------------------------------------------------
# DR-2 Round 19 regressions:
#   P1-1: identical /v1/responses input_text approval never releases an
#         unrelated hold B after approving A
#   P1-2: default (and wrapped) cancellation retry never revives a superseded
#         block-0 [TPK: allow=session] grant
#   P1-3: cancellation retry preserves unspent non-approving spending ceilings
#         ([TPK: max=1k_tokens]) -> 402 projected_exceeds_tip_ceiling
#   P1-4: estimate-only retry after creating & expiring another hold returns
#         200 local estimate with 0 upstream sends
#   P1-5: leading <system-reminder> background blocks keep persisted reply
#         offset recovery invariant (never reviving allow=session or releasing B)
#   P1-6: supersession marker persists atomically inside the hold-consumption
#         transaction so pausing immediately after consume_held cannot let a
#         concurrent identical request revive allow=session
#   P2-1: concurrent switched merged replies against an expired mini hold
#         share one atomic PendingStore.store transaction -> single pending ID
#         and strictly 1 pending target-model row
# ---------------------------------------------------------------------------


def _responses_input_request(*blocks: str, model: str = "gpt-4o") -> dict[str, Any]:
    return {
        "model": model,
        "max_output_tokens": 64,
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": text} for text in blocks],
            }
        ],
    }


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r19_p1_responses_identical_approval_never_releases_unrelated_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Identical /v1/responses input_text approval for A never releases unrelated hold B."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    pad = "Context filler paragraph for responses approval test. " * 900
    req_a = _responses_input_request(f"{pad} Question A.")
    err_a = _error(r.post(req_a, path="/v1/responses"))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    approval_a = _responses_input_request(
        f"[TPK: reason=original] {pad} Question A.",
        "[TPK: allow=once] go",
    )
    ok_a = r.post(approval_a, path="/v1/responses")
    assert ok_a.status_code == 200
    assert r.paths == ["/v1/responses"]
    assert len(r.sent) == 1
    assert b"Question A." in r.sent[0]
    r.sent.clear()
    r.paths.clear()

    req_b = _responses_input_request(f"{pad} Unrelated Question B.")
    err_b = _error(r.post(req_b, path="/v1/responses"))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]
    assert pid_b != pid_a

    resubmit = r.post(approval_a, path="/v1/responses")
    assert resubmit.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, "consumed"), (pid_b, "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r19_p2_default_cancel_retry_never_revives_session_grant(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying a merged [TPK: allow=session] + no cancellation never creates a session grant."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT

    merged_cancel = _merged_blocks_request(
        "[TPK: allow=session] " + first_req["messages"][-1]["content"],
        "no",
        model="gpt-4o",
    )
    cancel_resp = r.post(merged_cancel)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    retry = r.post(merged_cancel)
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r19_p3_cancel_retry_preserves_explicit_token_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying merged [TPK: max=1k_tokens] + no preserves the unspent token ceiling."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("[TPK: max=1k_tokens] Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    assert first_err["reason"] == "projected_exceeds_tip_ceiling"

    merged_cancel = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "no",
        model="gpt-4o",
    )
    cancel_resp = r.post(merged_cancel)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    retry = r.post(merged_cancel)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r19_p4_estimate_only_retry_after_another_expired_hold_never_forwards(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying merged [TPK: max=1k_tokens] + [TPK: estimate=on] after another expired hold stays local."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("[TPK: max=1k_tokens] Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, first_err["pending_id"]),
        )
        db.commit()

    merged_est = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: estimate=on]",
        model="gpt-4o",
    )
    est1 = r.post(merged_est)
    assert est1.status_code == 200
    assert est1.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []

    # Create and expire another hold before retrying the identical estimate request.
    other_req = _request("[TPK: max=1k_tokens] Other report.", model="gpt-4o")
    other_err = _error(r.post(other_req))
    assert other_err["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, other_err["pending_id"]),
        )
        db.commit()

    est2 = r.post(merged_est)
    assert est2.status_code == 200
    assert est2.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r19_p5_background_reminder_block_preserves_supersession_recovery(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Adding a leading <system-reminder> block never revives allow=session or consumes B."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    req_a = _request("Question A.", model="gpt-4o")
    err_a = _error(r.post(req_a))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    approval_a = _merged_blocks_request(
        "[TPK: allow=session] " + req_a["messages"][-1]["content"],
        "yes",
        model="gpt-4o",
    )
    ok_a = r.post(approval_a)
    assert ok_a.status_code == 200
    assert len(r.sent) == 1
    assert b"Question A." in r.sent[0]
    r.sent.clear()

    req_b = _request("Unrelated Question B.", model="gpt-4o")
    err_b = _error(r.post(req_b))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]

    reminder_retry = _request(model="gpt-4o")
    reminder_retry["messages"][-1]["content"] = [
        {"type": "text", "text": "<system-reminder>\nDate: 2026-12-25\n</system-reminder>\n"},
        {"type": "text", "text": "[TPK: allow=session] " + req_a["messages"][-1]["content"]},
        {"type": "text", "text": "yes"},
    ]
    resubmit = r.post(reminder_retry)
    assert resubmit.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows == [(pid_a, "consumed"), (pid_b, "pending")]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r19_p6_atomic_supersession_with_consumption_prevents_race_revival(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Pausing right after consume_held cannot let a concurrent retry revive allow=session."""
    import sqlite3
    import threading
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    merged = _merged_blocks_request(
        "[TPK: allow=session] " + first_req["messages"][-1]["content"],
        "yes",
        model="gpt-4o",
    )

    orig_consume_held = ContextApprovals.consume_held
    consumed_ev = threading.Event()
    release_first_ev = threading.Event()

    def paused_consume_held(self, *args, **kwargs):
        result = orig_consume_held(self, *args, **kwargs)
        if result and not consumed_ev.is_set():
            consumed_ev.set()
            release_first_ev.wait(timeout=15)
        return result

    monkeypatch.setattr(ContextApprovals, "consume_held", paused_consume_held)

    first_out: list[Any] = []
    t1 = threading.Thread(target=lambda: first_out.append(r.post(merged)))
    t1.start()
    assert consumed_ev.wait(timeout=15)

    try:
        second_resp = r.post(merged)
    finally:
        release_first_ev.set()
        t1.join(timeout=15)

    assert len(first_out) == 1
    statuses = sorted([first_out[0].status_code, second_resp.status_code])
    assert statuses == [200, 402]
    assert len(r.sent) == 1
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
def test_dr2_r19_p7_concurrent_switched_retries_create_single_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """Two simultaneous identical switched merged replies create strictly 1 pending GPT-4o hold."""
    import sqlite3
    import threading
    from contextlib import closing

    from tokenpak.proxy.tokenpak_guard.pending import PendingStore

    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    mini_err = _error(r.post(mini_req))
    assert mini_err["type"] == SOFT
    mini_pid = mini_err["pending_id"]

    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 60, mini_pid),
        )
        db.commit()

    merged = _merged_blocks_request(
        mini_req["messages"][-1]["content"],
        "Translate the new report.",
        model="gpt-4o-mini",
    )

    orig_store = PendingStore.store
    barrier = threading.Barrier(2, timeout=15)

    def synced_store(self, *args, **kwargs):
        if kwargs.get("model") == "gpt-4o":
            barrier.wait()
        return orig_store(self, *args, **kwargs)

    monkeypatch.setattr(PendingStore, "store", synced_store)
    active["on"] = True

    results: list[Any] = [None, None]

    def worker(idx: int) -> None:
        results[idx] = r.post(merged)

    t1 = threading.Thread(target=worker, args=(0,))
    t2 = threading.Thread(target=worker, args=(1,))
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert results[0] is not None and results[1] is not None
    err0 = _error(results[0])
    err1 = _error(results[1])
    assert results[0].status_code == 402
    assert results[1].status_code == 402
    assert err0["pending_id"] and err0["pending_id"] == err1["pending_id"]
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        pending_rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests "
            "WHERE status = 'pending' ORDER BY rowid"
        ).fetchall()
    assert pending_rows == [(err0["pending_id"], "gpt-4o", "pending")]


# ---------------------------------------------------------------------------
# DR-2 Round 20 regressions:
#   P1-1: Phase 2b cross-model switch preserves recovered_superseded so a
#         switched /v1/responses retry never releases an unrelated hold B
#   P1-2: spent reply deduplication preserves unspent leading max= ceilings
#   P1-3: explicit [TPK: cancel] behind a leading directive persists
#         supersession so an appended 3rd block cannot revive allow=session
#   P1-4: cancelled reply approval ([TPK: allow=session] no) stays
#         non-approving on identical retry (no send, no session grant)
#   P1-5: leading <system-reminder> background blocks keep reply_start aligned
#         so [TPK: estimate=on] behind [TPK: allow=session] never sends
#   P2-1: /v1/responses regression tests actually hit POST /v1/responses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r20_p1_switched_responses_retry_never_releases_unrelated_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Switched /v1/responses retry of an approved mini turn never releases unrelated 4o hold."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    pad = "Context filler paragraph for switched responses test. " * 900
    req_a = _responses_input_request(f"{pad} Question A.", model="gpt-4o-mini")
    err_a = _error(r.post(req_a, path="/v1/responses"))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    approval_a = _responses_input_request(
        f"[TPK: reason=original] {pad} Question A.",
        "yes",
        model="gpt-4o-mini",
    )
    ok_a = r.post(approval_a, path="/v1/responses")
    assert ok_a.status_code == 200
    assert r.paths == ["/v1/responses"]
    assert len(r.sent) == 1
    assert b"Question A." in r.sent[0]
    r.sent.clear()
    r.paths.clear()

    req_b = _responses_input_request(f"{pad} Unrelated Question B.", model="gpt-4o")
    err_b = _error(r.post(req_b, path="/v1/responses"))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]
    assert pid_b != pid_a

    active["on"] = True
    retry = r.post(approval_a, path="/v1/responses")
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, "gpt-4o-mini", "consumed"), (pid_b, "gpt-4o", "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r20_p2_spent_reply_preserves_unspent_leading_ceiling(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying a spent merged [TPK: allow=once] reply preserves an unspent block-0 max= ceiling."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("[TPK: max=1k_tokens] Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    assert first_err["reason"] == "projected_exceeds_tip_ceiling"

    merged_approve = _merged_blocks_request(
        first_req["messages"][-1]["content"],
        "[TPK: allow=once] go",
        model="gpt-4o",
    )
    ok = r.post(merged_approve)
    assert ok.status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    retry = r.post(merged_approve)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r20_p3_explicit_cancel_persists_supersession_for_appended_turn(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Cancelling with [TPK: allow=session] A + [TPK: cancel] keeps allow=session suppressed."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    lead_text = "[TPK: allow=session] " + first_req["messages"][-1]["content"]
    cancel_req = _merged_blocks_request(lead_text, "[TPK: cancel]", model="gpt-4o")
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    appended = _request(model="gpt-4o")
    appended["messages"][-1]["content"] = [
        {"type": "text", "text": lead_text},
        {"type": "text", "text": "[TPK: cancel]"},
        {"type": "text", "text": "Translate the new report."},
    ]
    next_resp = r.post(appended)
    assert next_resp.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r20_p4_cancelled_reply_approval_stays_non_approving_on_retry(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Cancelling with [TPK: reason=original] A + [TPK: allow=session] no never grants on retry."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    merged_cancel = _merged_blocks_request(
        "[TPK: reason=original] " + first_req["messages"][-1]["content"],
        "[TPK: allow=session] no",
        model="gpt-4o",
    )
    cancel_resp = r.post(merged_cancel)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    retry = r.post(merged_cancel)
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r20_p5_leading_reminder_preserves_reply_start_for_estimate(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Leading <system-reminder> keeps reply_start aligned so allow=session + estimate never sends."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    pid = first_err["pending_id"]

    with_reminder = _request(model="gpt-4o")
    with_reminder["messages"][-1]["content"] = [
        {"type": "text", "text": "<system-reminder>date</system-reminder>"},
        {"type": "text", "text": "[TPK: allow=session] " + first_req["messages"][-1]["content"]},
        {"type": "text", "text": "[TPK: estimate=on]"},
    ]
    resp = r.post(with_reminder)
    assert resp.status_code in (200, 402)
    if resp.status_code == 200:
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows == [(pid, "pending")]
    assert grants == 0


# ---------------------------------------------------------------------------
# DR-2 Round 21 regressions:
#   P1-1: plain merged /v1/responses approval (no block-0 directive) persists
#         merged-reply ownership so retrying never releases unrelated hold B
#         (same-model and model-switched)
#   P1-2: cancelled reply ([TPK: max=1k_tokens] no / [TPK: allow=session
#         max=1k_tokens] no) strips approval authority without erasing its
#         spending ceiling on retry (402 projected_exceeds_tip_ceiling)
#   P1-3: cross-model explicit [TPK: cancel] resolves reply_at against the
#         actual target hold so supersession persists for appended blocks and
#         neither allow=session nor [TPK: cancel] leaks upstream
#   P1-4: cancelled standalone [TPK: allow=session] no stays non-approving
#         when retried through a model-switching hook (0 sends, 0 grants)
#   P1-5: string-valued /v1/responses input normalizes for reply_start so a
#         canonical input_text block resubmission with leading reminder and
#         [TPK: estimate=on] preserves the hold (0 sends, 0 grants)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("switched", [False, True], ids=["same_model", "model_switch"])
def test_dr2_r21_p1_plain_merged_responses_approval_never_releases_unrelated_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool, switched: bool
):
    """Retrying a plain merged /v1/responses approval (no block-0 directive) never releases B."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o")) if switched else rig()
    model_a = "gpt-4o-mini" if switched else "gpt-4o"

    pad = "Context filler paragraph for plain merged responses test. " * 900
    req_a = _responses_input_request(f"{pad} Question A.", model=model_a)
    err_a = _error(r.post(req_a, path="/v1/responses"))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    approval_a = _responses_input_request(
        f"{pad} Question A.",
        "yes",
        model=model_a,
    )
    ok_a = r.post(approval_a, path="/v1/responses")
    assert ok_a.status_code == 200
    assert r.paths == ["/v1/responses"]
    assert len(r.sent) == 1
    assert b"Question A." in r.sent[0]
    r.sent.clear()
    r.paths.clear()

    req_b = _responses_input_request(f"{pad} Unrelated Question B.", model="gpt-4o")
    err_b = _error(r.post(req_b, path="/v1/responses"))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]
    assert pid_b != pid_a

    if switched:
        active["on"] = True
    retry = r.post(approval_a, path="/v1/responses")
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, model_a, "consumed"), (pid_b, "gpt-4o", "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize(
    "cancel_prefix",
    ["[TPK: max=1k_tokens]", "[TPK: allow=session max=1k_tokens]"],
    ids=["ceiling_only", "session_and_ceiling"],
)
def test_dr2_r21_p2_cancelled_reply_preserves_spending_ceiling(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    wrapped: bool,
    cancel_prefix: str,
):
    """Retrying a cancelled reply preserves its own max=1k_tokens ceiling without granting."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("[TPK: max=1k_tokens] A.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    assert first_err["reason"] == "projected_exceeds_tip_ceiling"

    cancel_req = _request(f"{cancel_prefix} no", model="gpt-4o")
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    retry = r.post(cancel_req)
    retry_err = _error(retry)
    assert retry.status_code == 402
    assert retry_err["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r21_p3_cross_model_explicit_cancel_persists_supersession(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Cross-model explicit [TPK: cancel] records supersession so appended blocks cannot revive it."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    first_err = _error(r.post(first_req))
    assert first_err["type"] == SOFT
    pid_4o = first_err["pending_id"]

    lead_text = "[TPK: allow=session] " + first_req["messages"][-1]["content"]
    cancel_req = _merged_blocks_request(lead_text, "[TPK: cancel]", model="gpt-4o-mini")
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    appended = _request(model="gpt-4o-mini")
    appended["messages"][-1]["content"] = [
        {"type": "text", "text": lead_text},
        {"type": "text", "text": "[TPK: cancel]"},
        {"type": "text", "text": "Translate the new report."},
    ]
    next_resp = r.post(appended)
    next_err = _error(next_resp)
    assert next_resp.status_code == 402
    assert next_err["type"] == SOFT
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert grants == 0
    assert rows == [
        (pid_4o, "gpt-4o", "discarded"),
        (next_err["pending_id"], "gpt-4o-mini", "pending"),
    ]

    approve = r.post(_request("yes", model="gpt-4o-mini"))
    assert approve.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"Translate the new report." in r.sent[0]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r21_p4_switched_retry_never_revives_cancelled_standalone_approval(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying a cancelled standalone [TPK: allow=session] no via model switch never sends/grants."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    mini_req = _request("Mini report.", model="gpt-4o-mini")
    assert _error(r.post(mini_req))["type"] == SOFT

    cancel_req = _request("[TPK: allow=session] no", model="gpt-4o-mini")
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    active["on"] = True
    retry = r.post(cancel_req)
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize(
    "estimate_block",
    ["[TPK: estimate=on]", "[TPK: estimate=on] yes"],
    ids=["bare_estimate", "estimate_yes"],
)
def test_dr2_r21_p5_responses_string_input_matches_block_estimate_with_reminder(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    wrapped: bool,
    estimate_block: str,
):
    """String-valued /v1/responses hold matches block resubmission with reminder + estimate=on."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    pad = "Context filler paragraph for string-to-block responses test. " * 900
    question = f"{pad} Shared report."
    first_req = {"model": "gpt-4o", "max_output_tokens": 1000, "input": question}
    first_err = _error(r.post(first_req, path="/v1/responses"))
    assert first_err["type"] == SOFT
    pid = first_err["pending_id"]

    resubmitted = _responses_input_request(
        "<system-reminder>date</system-reminder>",
        f"[TPK: allow=session] {question}",
        estimate_block,
        model="gpt-4o",
    )
    resp = r.post(resubmitted, path="/v1/responses")
    if estimate_block.endswith("yes"):
        assert resp.status_code == 200
        assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    else:
        assert resp.status_code in (200, 402)
        if resp.status_code == 200:
            assert resp.headers.get("X-TokenPak-Guard") == "estimate"
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert rows == [(pid, "pending")]
    assert grants == 0


# ---------------------------------------------------------------------------
# DR-2 Round 22 regressions:
#   P1-1: newer merged approval offset ([A, yes, Next, yes]) must not shadow
#         earlier offset ([A, yes]) so retrying [A, yes] preserves unrelated C
#   P1-2: model switching preserves approval ownership for image-only merged
#         [image, yes] and equivalent two-message [A], [yes] representations
#   P1-3: appending text after a merged cancellation preserves unspent
#         max=1k_tokens ceilings from [TPK: cancel max=1k_tokens] do this and
#         [TPK: allow=session max=1k_tokens] no (402 projected_exceeds_tip_ceiling)
#   P2-1: retrying a negative merged reply [A, no] after opening unrelated B
#         preserves B as pending (402, 0 sends)
#   P2-2: appending text after [A, wait, [TPK: cancel]] or [A, [TPK: allow=session] no]
#         strips all historical control directives before hold storage / upstream
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r22_p1_newer_merged_approval_does_not_shadow_earlier_offset(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Approving [A, yes, Next, yes] must not let retrying [A, yes] release unrelated C."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    pad = "Context filler paragraph for multi-offset responses test. " * 900
    a_text = f"{pad} Question A."

    err_a = _error(r.post(_responses_input_request(a_text, model="gpt-4o"), path="/v1/responses"))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    approve_a = _responses_input_request(a_text, "yes", model="gpt-4o")
    assert r.post(approve_a, path="/v1/responses").status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    req_next = _responses_input_request(a_text, "yes", "Next.", model="gpt-4o")
    err_next = _error(r.post(req_next, path="/v1/responses"))
    assert err_next["type"] == SOFT
    pid_next = err_next["pending_id"]

    approve_next = _responses_input_request(a_text, "yes", "Next.", "yes", model="gpt-4o")
    assert r.post(approve_next, path="/v1/responses").status_code == 200
    assert len(r.sent) == 1
    r.sent.clear()

    req_c = _responses_input_request(f"{pad} Unrelated Question C.", model="gpt-4o")
    err_c = _error(r.post(req_c, path="/v1/responses"))
    assert err_c["type"] == SOFT
    pid_c = err_c["pending_id"]

    retry_a = r.post(approve_a, path="/v1/responses")
    assert retry_a.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, "consumed"), (pid_next, "consumed"), (pid_c, "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("shape", ["image_merged", "two_messages"])
def test_dr2_r22_p2_model_switch_preserves_image_and_two_message_approval_ownership(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool, shape: str
):
    """Model switch never releases unrelated B for [image, yes] or two-message [A], [yes]."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    active = {"on": False}
    r = rig(_model_switch_hook(active, target_model="gpt-4o"))

    if shape == "image_merged":
        img = {"type": "image", "source": {"type": "url", "url": "https://example.com/chart.png"}}
        req_a = _request(model="gpt-4o-mini")
        req_a["messages"][-1]["content"] = [img]
        err_a = _error(r.post(req_a))
        assert err_a["type"] == SOFT
        pid_a = err_a["pending_id"]

        approve_a = _request(model="gpt-4o-mini")
        approve_a["messages"][-1]["content"] = [img, {"type": "text", "text": "yes"}]
        assert r.post(approve_a).status_code == 200
        assert len(r.sent) == 1
        r.sent.clear()
        retry_req = approve_a
    else:
        req_a = _request("Question A.", model="gpt-4o-mini")
        err_a = _error(r.post(req_a))
        assert err_a["type"] == SOFT
        pid_a = err_a["pending_id"]

        approve_a = _merged_blocks_request(
            req_a["messages"][-1]["content"], "yes", model="gpt-4o-mini"
        )
        assert r.post(approve_a).status_code == 200
        assert len(r.sent) == 1
        r.sent.clear()

        retry_req = json.loads(json.dumps(req_a))
        retry_req["messages"].append({"role": "user", "content": "yes"})

    req_b = _request("Unrelated Question B.", model="gpt-4o")
    err_b = _error(r.post(req_b))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]

    active["on"] = True
    retry = r.post(retry_req)
    assert retry.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, model, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, "gpt-4o-mini", "consumed"), (pid_b, "gpt-4o", "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize(
    "cancel_reply",
    ["[TPK: cancel max=1k_tokens] do this", "[TPK: allow=session max=1k_tokens] no"],
    ids=["cancel_ceiling", "session_no_ceiling"],
)
@pytest.mark.parametrize("with_appended", [False, True], ids=["exact_retry", "appended_retry"])
def test_dr2_r22_p3_appended_text_after_cancel_preserves_unspent_ceiling(
    rig,
    monkeypatch: pytest.MonkeyPatch,
    reservations: str,
    wrapped: bool,
    cancel_reply: str,
    with_appended: bool,
):
    """Exact and appended retries after merged cancel preserve unspent max=1k_tokens ceilings."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    first_req = _request("Shared report.", model="gpt-4o")
    assert _error(r.post(first_req))["type"] == SOFT

    lead_text = first_req["messages"][-1]["content"]
    cancel_req = _merged_blocks_request(lead_text, cancel_reply, model="gpt-4o")
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    # Raise threshold to 50% so only the unspent 1k-token ceiling can block.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")

    if with_appended:
        follow_req = _request(model="gpt-4o")
        follow_req["messages"][-1]["content"] = [
            {"type": "text", "text": lead_text},
            {"type": "text", "text": cancel_reply},
            {"type": "text", "text": "Translate."},
        ]
    else:
        follow_req = cancel_req

    follow_resp = r.post(follow_req)
    assert follow_resp.status_code == 402
    assert _error(follow_resp)["reason"] == "projected_exceeds_tip_ceiling"
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
def test_dr2_r22_p4_retrying_negative_merged_reply_preserves_unrelated_hold(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool
):
    """Retrying a negative merged reply [A, no] after opening unrelated B keeps B pending."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    req_a = _request("Question A.", model="gpt-4o")
    err_a = _error(r.post(req_a))
    assert err_a["type"] == SOFT
    pid_a = err_a["pending_id"]

    cancel_a = _merged_blocks_request(req_a["messages"][-1]["content"], "no", model="gpt-4o")
    cancel_resp = r.post(cancel_a)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    req_b = _request("Unrelated Question B.", model="gpt-4o")
    err_b = _error(r.post(req_b))
    assert err_b["type"] == SOFT
    pid_b = err_b["pending_id"]

    retry_cancel = r.post(cancel_a)
    assert retry_cancel.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        rows = db.execute(
            "SELECT pending_id, status FROM pending_requests ORDER BY rowid"
        ).fetchall()
    assert rows == [(pid_a, "discarded"), (pid_b, "pending")]


@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["default", "wrapped"])
@pytest.mark.parametrize("case", ["later_cancel", "approval_negative"])
def test_dr2_r22_p5_appended_text_strips_all_historical_control_directives(
    rig, monkeypatch: pytest.MonkeyPatch, reservations: str, wrapped: bool, case: str
):
    """Appending 'Translate.' strips later [TPK: cancel] and [TPK: allow=session] no blocks."""
    import sqlite3
    from contextlib import closing

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    req_a = _request("Shared report.", model="gpt-4o")
    assert _error(r.post(req_a))["type"] == SOFT
    lead_text = req_a["messages"][-1]["content"]

    if case == "later_cancel":
        reprompt_req = _merged_blocks_request(lead_text, "wait", model="gpt-4o")
        assert r.post(reprompt_req).status_code == 402
        cancel_blocks = [lead_text, "wait", "[TPK: cancel]"]
    else:
        cancel_blocks = [lead_text, "[TPK: allow=session] no"]

    cancel_req = _request(model="gpt-4o")
    cancel_req["messages"][-1]["content"] = [{"type": "text", "text": b} for b in cancel_blocks]
    cancel_resp = r.post(cancel_req)
    assert cancel_resp.status_code == 200
    assert cancel_resp.headers.get("X-TokenPak-Guard") == "cancel"
    assert r.sent == []

    appended = _request(model="gpt-4o")
    appended["messages"][-1]["content"] = [
        {"type": "text", "text": b} for b in (*cancel_blocks, "Translate.")
    ]
    held_resp = r.post(appended)
    assert held_resp.status_code == 402
    assert r.sent == []
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        grants = db.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
    assert grants == 0

    approve_resp = r.post(_request("yes", model="gpt-4o"))
    assert approve_resp.status_code == 200
    assert len(r.sent) == 1
    assert b"[TPK:" not in r.sent[0]
    assert b"Translate." in r.sent[0]
