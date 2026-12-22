"""The 402 payload contracts keep the positional arguments of v1.37.0."""

from __future__ import annotations

from dataclasses import MISSING, fields

import pytest

from tokenpak.protocol.control_plane_contract import (
    SessionReroutePayload,
    SpendGuardBlockPayload,
    TokenPakGuardBlockPayload,
)

# Field names in the order of v1.37.0, each with a value that no other field has.
GUARD_1_37_0 = {
    "error_type": "blocked",
    "message": "message",
    "reason": "reason",
    "threshold_hit": "threshold",
    "projected_input_tokens": 1,
    "projected_output_tokens": 2,
    "projected_cost_usd": 0.5,
    "pending_id": "pending",
    "approval_prompt": "prompt",
    "retryable": False,
}
REROUTE_1_37_0 = {
    "action": "handoff",
    "message": "message",
    "cache_state": "cold",
    "continue_horizon_usd": 1.0,
    "cold_start_horizon_usd": 2.0,
    "savings_usd": 3.0,
    "savings_pct": 4.0,
    "break_even_turns": 5,
    "tokens_shed": 6,
    "reasons": ("why",),
    "handoff_pak_path": "path",
    "seed_prompt": "seed",
    "bypass_directive": "bypass",
}


@pytest.mark.parametrize(
    ("payload", "released"),
    [
        (SpendGuardBlockPayload, GUARD_1_37_0),
        (TokenPakGuardBlockPayload, GUARD_1_37_0),
        (SessionReroutePayload, REROUTE_1_37_0),
    ],
)
def test_positional_arguments_of_1_37_0_keep_their_meaning(payload, released) -> None:
    assert [field.name for field in fields(payload)][: len(released)] == list(released)
    made = payload(*released.values())
    assert {name: getattr(made, name) for name in released} == released
    for field in fields(payload)[len(released) :]:
        assert field.default is not MISSING or field.default_factory is not MISSING
