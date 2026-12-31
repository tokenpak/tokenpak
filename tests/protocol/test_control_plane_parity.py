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

import ast
import json
import re
from dataclasses import fields
from pathlib import Path

import pytest

from tokenpak.protocol import control_plane_contract as contract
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
from tokenpak.sdk.client import _KNOWN_CONTROL_PLANE_ERROR_TYPES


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


_ROOT = Path(__file__).resolve().parents[2]
_TYPE = r"tokenpak_(?:spend_guard|guard|reroute)_[a-z_]+"


def _sent_types() -> set[str]:
    """Each error type in the code of the proxy, also one that no test sends."""
    found: set[str] = set()
    other: set[str] = set()
    for path in (_ROOT / "tokenpak/proxy").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "tokenpak_" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and re.fullmatch(_TYPE, str(node.value)):
                found.add(node.value)
            elif isinstance(node, ast.Dict):  # A type with a name of another form.
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "type":
                        names = {
                            str(n.value) for n in ast.walk(value) if isinstance(n, ast.Constant)
                        }
                        found |= {name for name in names if name.startswith("tokenpak_")}
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ContextVar":
                other.add(node.args[0].value)  # type: ignore[attr-defined]
    return found - other


def _typescript(path: str, name: str) -> set[str]:
    text = (_ROOT / path).read_text(encoding="utf-8")
    listed = re.search(rf"const {name}[^=]*= \[(.*?)\];", text, re.S)
    assert listed, f"{path} has no list {name}"
    return set(re.findall(r"'(\w+)'", listed[1]))


@pytest.mark.parametrize("path", ["sdk/src/ControlClient.ts", "sdk/dist/ControlClient.js"])
def test_the_contract_and_both_sdks_know_each_type_that_the_proxy_sends(path):
    sent = _sent_types()
    assert len(sent) >= 15
    assert contract._ERROR_TYPES == sent
    assert _KNOWN_CONTROL_PLANE_ERROR_TYPES == sent
    assert _typescript(path, "GUARD_ERROR_TYPES") == sent - {ERR_SESSION_REROUTE_RECOMMENDED}
    assert _typescript(path, "HARD_STOPS") == set(contract._HARD_STOPS) < sent


@pytest.mark.parametrize("status", [402, 503])
@pytest.mark.parametrize("error_type", sorted(contract._ERROR_TYPES))
def test_each_type_has_one_class_and_one_default(error_type, status):
    for sent in ({}, {"retryable": True}, {"retryable": False}):
        body = {"error": {"type": error_type, "message": "Not sent.", **sent}}
        found = parse_control_plane_error(status, body)
        assert found is not None and found.status_code == status
        if error_type == ERR_SESSION_REROUTE_RECOMMENDED:
            assert isinstance(found, SessionRerouteError)
            continue
        assert isinstance(found, SpendGuardBlockedError) and found.error_type == error_type
        expected = sent.get("retryable", error_type not in contract._HARD_STOPS)
        assert found.retryable is expected
        assert TokenPakGuardBlockPayload.from_dict(body).retryable is expected
    assert parse_control_plane_error(500, body) is None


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


def test_the_pause_of_a_sub_agent_keeps_null_and_false_in_each_reader():
    live = json.loads(reroute._subagent_block_response(_sample_reroute_decision()))
    assert (live["error"]["bypass_directive"], live["error"]["retryable"]) == (None, False)
    parsed = SessionReroutePayload.from_dict(live)
    assert (parsed.bypass_directive, parsed.retryable) == (None, False)
    assert parsed.to_dict() == live
    found = parse_control_plane_error(402, live)
    assert isinstance(found, SessionRerouteError)
    assert (found.bypass_directive, found.retryable) == ("", False)
    assert found.raw["error"]["bypass_directive"] is None


@pytest.mark.parametrize(
    "sent, directive, retryable",
    [
        ({}, "[TPK: reroute=skip]", True),  # An earlier proxy.
        ({"bypass_directive": "[TIP: reroute=skip]"}, "[TIP: reroute=skip]", True),
        ({"bypass_directive": None}, None, True),
        ({"retryable": True}, "[TPK: reroute=skip]", True),
        ({"retryable": False}, "[TPK: reroute=skip]", False),
        ({"retryable": None}, "[TPK: reroute=skip]", False),
    ],
)
def test_an_absent_field_of_a_reroute_answer_keeps_its_default(sent, directive, retryable):
    body = {"error": {"type": ERR_SESSION_REROUTE_RECOMMENDED, "message": "Paused.", **sent}}
    parsed = SessionReroutePayload.from_dict(body)
    assert (parsed.bypass_directive, parsed.retryable) == (directive, retryable)
    found = parse_control_plane_error(402, body)
    assert isinstance(found, SessionRerouteError)
    # The type of the SDK is ``str``, so no directive is an empty one.
    assert (found.bypass_directive, found.retryable) == (directive or "", retryable)
    assert SessionRerouteError("Paused.").retryable is True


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
