# SPDX-License-Identifier: Apache-2.0
"""Live-emitter parity tests for ``tokenpak.protocol.control_plane_contract``.

Enforces the contract-truthfulness invariant: **live proxy emitters win**.
Every HTTP 402 JSON envelope, ``X-TokenPak-Reroute*`` header, error identifier,
and inline directive key declared in ``tokenpak.protocol.control_plane_contract``
must round-trip cleanly against the real bytes/headers produced by:

- ``tokenpak.proxy.tokenpak_guard.block_response`` (``block``, ``hard_block``,
  ``block_subagent``, ``block_store_unavailable``,
  ``block_session_identity_unavailable``)
- ``tokenpak.proxy.reroute`` (``build_reroute_block_response``,
  ``RerouteDecision.response_headers``)
- ``tokenpak.proxy.tokenpak_guard.directive`` (``DIRECTIVE_REGISTRY``)
- ``tokenpak.sdk.client`` (``parse_control_plane_error``, ``parse_reroute_headers``)
"""

from __future__ import annotations

import json
from dataclasses import fields

from tokenpak.protocol.control_plane_contract import (
    ERR_SESSION_REROUTE_RECOMMENDED,
    ERR_SPEND_GUARD_BLOCKED,
    ERR_SPEND_GUARD_HARD_BLOCKED,
    ERR_TOKENPAK_GUARD_BLOCKED,
    ERR_TOKENPAK_GUARD_CANCELLED,
    ERR_TOKENPAK_GUARD_HARD_BLOCKED,
    ERR_TOKENPAK_GUARD_PENDING,
    ERR_TOKENPAK_GUARD_REPROMPT,
    ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED,
    INFO_TOKENPAK_GUARD_ESTIMATE,
    REROUTE_HEADER_NAMES,
    TIP_DIRECTIVE_KEYS,
    TPK_DIRECTIVE_KEYS,
    RerouteHeaderContract,
    SessionReroutePayload,
    TokenPakGuardBlockPayload,
)
from tokenpak.proxy import reroute
from tokenpak.proxy.tokenpak_guard import block_response, directive
from tokenpak.proxy.tokenpak_guard.contracts import (
    PendingRequest,
    PreflightDecision,
    RiskEstimate,
)
from tokenpak.proxy.tokenpak_guard.rolling_caps import CapBreach
from tokenpak.sdk import (
    SessionRerouteError,
    SpendGuardBlockedError,
    parse_control_plane_error,
    parse_reroute_headers,
)


def _sample_risk() -> RiskEstimate:
    return RiskEstimate(
        model="claude-sonnet-4-6",
        current_context_tokens=100_000,
        request_tokens=20_000,
        projected_input_tokens=120_000,
        projected_output_tokens=4_096,
        projected_cost_usd=0.62,
        cache_hit_ratio=0.45,
    )


def _sample_pending() -> PendingRequest:
    return PendingRequest(
        pending_id="pend-live-001",
        session_id="sess-live-001",
        created_at=1_700_000_000.0,
        expires_at=1_700_000_300.0,
        request_hash="deadbeef",
        provider="anthropic",
        model="claude-sonnet-4-6",
        projected_tokens=120_000,
        projected_cost_usd=0.62,
        raw_request_blob=b"{}",
        raw_request_headers={},
        target_url="https://api.anthropic.com/v1/messages",
    )


def _sample_reroute_decision() -> reroute.RerouteDecision:
    return reroute.RerouteDecision(
        action="reroute",
        model="claude-sonnet-4-6",
        session_id="sess-live-001",
        cache_state="expired",
        caching_active=False,
        seconds_since_last_turn=900.0,
        system_tokens=4_000,
        history_tokens=64_000,
        current_turn_tokens=2_000,
        total_input_tokens=70_000,
        effective_handoff_tokens=3_200,
        tokens_shed=64_000,
        output_tokens_p50=1_024,
        horizon_turns=5,
        continue_cost_usd=0.84,
        cold_start_cost_usd=0.19,
        turn1_continue_usd=0.22,
        turn1_cold_start_usd=0.05,
        turn1_savings_usd=0.17,
        savings_usd=0.65,
        savings_pct=77.38,
        break_even_turns=1,
        context_utilization_pct=35.0,
        topic_drift=reroute.TopicDriftResult(
            score=0.84,
            label="topic_pivot",
            reason="low overlap",
            explicit_pivot_cue=False,
            shared_terms=(),
            current_terms=("kubernetes", "ingress"),
            new_files=("infra/ingress.yaml",),
            history_files=("src/auth.py",),
        ),
        reasons=("cache_ttl_expired", "topic_pivot"),
        handoff_pak_path="/tmp/reroute_live.pak.json",
        seed_prompt="Resume Kubernetes ingress fix.",
    )


def test_error_type_and_directive_constants_match_live_emitters():
    assert ERR_TOKENPAK_GUARD_BLOCKED == block_response.ERR_BLOCKED
    assert ERR_TOKENPAK_GUARD_HARD_BLOCKED == block_response.ERR_HARD_BLOCKED
    assert ERR_TOKENPAK_GUARD_PENDING == block_response.ERR_PENDING_WAITING
    assert ERR_TOKENPAK_GUARD_CANCELLED == block_response.ERR_CANCELLED
    assert ERR_TOKENPAK_GUARD_REPROMPT == block_response.ERR_REPROMPT
    assert ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED == block_response.ERR_ROLLING_CAP_BLOCKED
    assert INFO_TOKENPAK_GUARD_ESTIMATE == block_response.INFO_ESTIMATE
    assert ERR_SPEND_GUARD_BLOCKED == block_response.ERR_BLOCKED
    assert ERR_SPEND_GUARD_HARD_BLOCKED == block_response.ERR_HARD_BLOCKED
    assert ERR_SESSION_REROUTE_RECOMMENDED == reroute.ERR_REROUTE_RECOMMENDED
    assert (
        TPK_DIRECTIVE_KEYS == TIP_DIRECTIVE_KEYS == frozenset(directive.DIRECTIVE_REGISTRY.keys())
    )


def test_guard_block_payload_parity_with_live_block_response_emitters():
    risk = _sample_risk()
    pending = _sample_pending()

    approvable = PreflightDecision(
        decision="block",
        reason="turn_cost_exceeded",
        threshold_hit="per_turn_cost_usd",
        risk=risk,
        requires_approval=True,
    )
    hard = PreflightDecision(
        decision="hard_block",
        reason="hard_ceiling_exceeded",
        threshold_hit="hard_max_cost_usd",
        risk=risk,
        requires_approval=False,
    )

    live_bodies = [
        ("block", block_response.block(approvable, pending)),
        ("hard_block", block_response.hard_block(hard)),
        ("block_subagent", block_response.block_subagent(approvable, grant_helps=True)),
        ("block_store_unavailable", block_response.block_store_unavailable(approvable)),
        (
            "block_session_identity_unavailable",
            block_response.block_session_identity_unavailable(approvable),
        ),
    ]

    contract_error_keys = {
        "type",
        *(f.name for f in fields(TokenPakGuardBlockPayload) if f.name != "error_type"),
    }

    for label, raw in live_bodies:
        live_dict = json.loads(raw.decode("utf-8"))
        # Live emitter envelope is strictly {"error": {...}} with no spurious outer "type".
        assert set(live_dict.keys()) == {"error"}, f"{label}: unexpected top-level keys"
        live_err = live_dict["error"]

        # Every key emitted by the live emitter must be represented in the contract.
        unmapped = set(live_err.keys()) - contract_error_keys
        assert not unmapped, f"{label}: live emitter keys missing from contract: {sorted(unmapped)}"

        parsed = TokenPakGuardBlockPayload.from_dict(live_dict)
        re_emitted = parsed.to_dict()
        assert set(re_emitted.keys()) == {"error"}

        # Every non-None live field round-trips identically through contract serialization.
        for key, live_val in live_err.items():
            if live_val is not None:
                assert re_emitted["error"].get(key) == live_val, (
                    f"{label}: mismatch on key {key!r}: "
                    f"contract={re_emitted['error'].get(key)!r} vs live={live_val!r}"
                )

        # SDK parser agrees with live emitter and contract.
        sdk_err = parse_control_plane_error(402, live_dict)
        assert isinstance(sdk_err, SpendGuardBlockedError)
        assert sdk_err.error_type == parsed.error_type
        assert sdk_err.is_hard_stop == (
            parsed.error_type == ERR_TOKENPAK_GUARD_HARD_BLOCKED or not parsed.retryable
        )
        assert sdk_err.reason == parsed.reason
        assert sdk_err.pending_id == parsed.pending_id


def test_a_rolling_cap_is_a_hard_stop_for_each_reader():
    breach = CapBreach("per_agent_cost_usd", "coder", 3600, 9.0, 10.0, 2.0, 60)
    live = json.loads(block_response.build_rolling_cap_block(breach))
    assert live["error"]["type"] == ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED
    assert live["error"]["retryable"] is False
    earlier = {"error": {k: v for k, v in live["error"].items() if k != "retryable"}}
    for body in (live, earlier):  # An earlier proxy did not send the field.
        assert TokenPakGuardBlockPayload.from_dict(body).retryable is False
        found = parse_control_plane_error(402, body)
        assert isinstance(found, SpendGuardBlockedError)
        assert found.error_type == ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED
        assert found.is_hard_stop and not found.retryable
        assert found.pending_id is None and found.approval_prompt is None
        assert str(found) == live["error"]["message"] and found.raw == body


def test_session_reroute_payload_parity_with_live_reroute_emitter():
    decision = _sample_reroute_decision()
    raw = reroute.build_reroute_block_response(decision)
    live_dict = json.loads(raw.decode("utf-8"))

    assert set(live_dict.keys()) == {"error"}

    parsed = SessionReroutePayload.from_dict(live_dict)
    re_emitted = parsed.to_dict()

    # Exact dict parity between live reroute 402 emitter and protocol contract round-trip.
    assert re_emitted == live_dict

    # SDK parser agrees with live emitter and contract.
    sdk_err = parse_control_plane_error(402, live_dict)
    assert isinstance(sdk_err, SessionRerouteError)
    assert sdk_err.error_type == ERR_SESSION_REROUTE_RECOMMENDED
    assert sdk_err.action == parsed.action
    assert sdk_err.cache_state == parsed.cache_state
    assert sdk_err.savings_usd == parsed.savings_usd
    assert sdk_err.savings_pct == parsed.savings_pct
    assert sdk_err.tokens_shed == parsed.tokens_shed
    assert sdk_err.topic_drift == parsed.topic_drift
    assert sdk_err.reasons == parsed.reasons
    assert sdk_err.handoff_pak_path == parsed.handoff_pak_path
    assert sdk_err.seed_prompt == parsed.seed_prompt
    assert sdk_err.bypass_directive == parsed.bypass_directive


def test_reroute_header_contract_parity_with_live_response_headers():
    decision = _sample_reroute_decision()
    # Live headers from RerouteDecision.response_headers() + server.py mode/bypass headers.
    live_headers = decision.response_headers()
    live_headers["X-TokenPak-Reroute-Mode"] = "advise"
    live_headers["X-TokenPak-Reroute-Bypassed"] = "true"

    known_header_names = set(REROUTE_HEADER_NAMES.values())
    assert set(live_headers.keys()) == known_header_names

    parsed = RerouteHeaderContract.from_headers(live_headers)
    assert parsed.to_headers() == live_headers

    # SDK header parser agrees with live emitter and contract.
    sdk_summary = parse_reroute_headers(live_headers)
    assert sdk_summary is not None
    assert sdk_summary.action == parsed.action
    assert sdk_summary.mode == parsed.mode
    assert sdk_summary.cache_state == parsed.cache_state
    assert sdk_summary.savings_usd == parsed.savings_usd
    assert sdk_summary.savings_pct == parsed.savings_pct
    assert sdk_summary.drift_label == parsed.drift
    assert sdk_summary.break_even_turns == parsed.break_even_turns
    assert sdk_summary.handoff_pak_path == parsed.handoff_pak_path
    assert sdk_summary.bypassed is parsed.bypassed is True
