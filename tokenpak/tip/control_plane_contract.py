# SPDX-License-Identifier: Apache-2.0
"""TIP-1.x Control-Plane Wire Contracts.

Defines the formal, transport-agnostic TIP-1.x protocol schemas for:
  - Pre-send Spend Guard HTTP 402 envelopes (``SpendGuardBlockPayload``)
  - Automatic Session Reroute HTTP 402 envelopes (``SessionReroutePayload``)
  - ``X-TokenPak-Reroute*`` advisory response headers (``RerouteHeaderContract``)
  - Canonical ``[TIP: ...]`` inline directive vocabulary (``TIP_DIRECTIVE_KEYS``)
  - Prompt-cache invalidation taxonomy (``CacheInvalidationReason``)

Architecture boundary: this module depends ONLY on the Python standard library
so any proxy stage, SDK, MCP tool, or third-party TIP consumer can import it
without pulling in proxy or adapter code.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional

TIP_CONTROL_PLANE_VERSION: str = "1.1"
# Each forecast materializes one cost point per turn in the response.
MAX_REROUTE_TURNS = 1000

# Canonical HTTP 402 error.type identifiers emitted by the local TIP proxy.
ERR_SPEND_GUARD_BLOCKED: str = "tokenpak_spend_guard_blocked"
ERR_SPEND_GUARD_HARD_BLOCKED: str = "tokenpak_spend_guard_hard_blocked"
ERR_SESSION_REROUTE_RECOMMENDED: str = "tokenpak_reroute_recommended"

_GUARD_STOPS = frozenset((ERR_SPEND_GUARD_HARD_BLOCKED, "tokenpak_spend_guard_rolling_cap_blocked"))
_GUARD_ERRORS = _GUARD_STOPS | {
    ERR_SPEND_GUARD_BLOCKED,
    "tokenpak_spend_guard_unavailable",
    "tokenpak_spend_guard_reservation_blocked",
    "tokenpak_spend_guard_pending",
    "tokenpak_spend_guard_reprompt",
}


def _finite_amount(value: Any) -> float | None:
    """Accept finite numbers and decimal strings from older proxy releases."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = float(value)
    except (OverflowError, ValueError):
        return None
    return amount if math.isfinite(amount) else None


def _count(value: Any) -> int | None:
    n = _finite_amount(value)
    return int(n) if n is not None and n.is_integer() and 0 <= n < 2**53 else None


# Canonical [TIP: ...] directive keys ratified in TIP-1.x.
TIP_DIRECTIVE_KEYS: frozenset[str] = frozenset(
    {
        "allow",
        "bypass",
        "max",
        "estimate",
        "cancel",
        "reroute",
        "reason",
    }
)

# Canonical response header names emitted by the local proxy for Session Reroute.
REROUTE_HEADER_NAMES: dict[str, str] = {
    "action": "X-TokenPak-Reroute",
    "mode": "X-TokenPak-Reroute-Mode",
    "cache_state": "X-TokenPak-Reroute-Cache-State",
    "savings_usd": "X-TokenPak-Reroute-Savings-Usd",
    "savings_pct": "X-TokenPak-Reroute-Savings-Pct",
    "drift": "X-TokenPak-Reroute-Drift",
    "break_even_turns": "X-TokenPak-Reroute-Break-Even-Turns",
    "handoff_path": "X-TokenPak-Reroute-Handoff-Path",
    "bypassed": "X-TokenPak-Reroute-Bypassed",
}


class CacheInvalidationReason(str, Enum):
    """Canonical reasons a prompt-cache prefix broke or missed."""

    SYSTEM_DRIFT = "system_drift"
    TOOL_SCHEMA_MUTATION = "tool_schema_mutation"
    TTL_EXPIRY = "ttl_expiry"
    PREFIX_MUTATION = "prefix_mutation"
    COLD_START = "cold_start"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SpendGuardBlockPayload:
    """Formal wire contract for a TIP Spend Guard HTTP 402 response body."""

    error_type: str = ERR_SPEND_GUARD_BLOCKED
    message: str = ""
    reason: str = ""
    threshold_hit: Optional[str] = None
    projected_input_tokens: Optional[int] = None
    projected_output_tokens: Optional[int] = None
    projected_cost_usd: Optional[float] = None
    pending_id: Optional[str] = None
    approval_prompt: Optional[str] = None
    retryable: bool = True

    def __post_init__(self) -> None:
        if self.error_type in _GUARD_STOPS or self.retryable is not True:
            object.__setattr__(self, "retryable", False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "error",
            "error": {
                "type": self.error_type,
                "message": self.message,
                "reason": self.reason,
                "threshold_hit": self.threshold_hit,
                "projected_input_tokens": self.projected_input_tokens,
                "projected_output_tokens": self.projected_output_tokens,
                "projected_cost_usd": self.projected_cost_usd,
                "pending_id": self.pending_id,
                "approval_prompt": self.approval_prompt,
                "retryable": self.retryable,
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SpendGuardBlockPayload":
        inner = payload.get("error")
        err = inner if isinstance(inner, Mapping) else payload
        err_type = str(err.get("type") or ERR_SPEND_GUARD_BLOCKED)
        return cls(
            error_type=err_type,
            message=str(err.get("message") or ""),
            reason=str(err.get("reason") or ""),
            threshold_hit=err.get("threshold_hit"),
            projected_input_tokens=_count(err.get("projected_input_tokens")),
            projected_output_tokens=_count(err.get("projected_output_tokens")),
            projected_cost_usd=_finite_amount(err.get("projected_cost_usd")),
            pending_id=err.get("pending_id"),
            approval_prompt=err.get("approval_prompt"),
            retryable=err.get("retryable", True) is True,
        )


@dataclass(frozen=True)
class SessionReroutePayload:
    """Formal wire contract for a TIP Session Reroute HTTP 402 response body."""

    action: str = "reroute"
    message: str = ""
    cache_state: str = "unknown"
    continue_horizon_usd: float = 0.0
    cold_start_horizon_usd: float = 0.0
    savings_usd: float = 0.0
    savings_pct: float = 0.0
    break_even_turns: Optional[int] = None
    tokens_shed: int = 0
    reasons: tuple[str, ...] = field(default_factory=tuple)
    handoff_pak_path: Optional[str] = None
    seed_prompt: Optional[str] = None
    bypass_directive: str = "[TIP: reroute=skip]"
    topic_drift: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "error",
            "error": {
                "type": ERR_SESSION_REROUTE_RECOMMENDED,
                "message": self.message,
                "action": self.action,
                "cache_state": self.cache_state,
                "continue_horizon_usd": self.continue_horizon_usd,
                "cold_start_horizon_usd": self.cold_start_horizon_usd,
                "savings_usd": self.savings_usd,
                "savings_pct": self.savings_pct,
                "break_even_turns": self.break_even_turns,
                "tokens_shed": self.tokens_shed,
                "reasons": list(self.reasons),
                "handoff_pak_path": self.handoff_pak_path,
                "seed_prompt": self.seed_prompt,
                "bypass_directive": self.bypass_directive,
                **({"topic_drift": dict(self.topic_drift)} if self.topic_drift else {}),
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SessionReroutePayload":
        inner = payload.get("error")
        err = inner if isinstance(inner, Mapping) else payload
        reasons_raw = err.get("reasons")
        drift = err.get("topic_drift")
        return cls(
            action=str(err.get("action") or "reroute"),
            message=str(err.get("message") or ""),
            cache_state=str(err.get("cache_state") or "unknown"),
            continue_horizon_usd=_finite_amount(err.get("continue_horizon_usd")) or 0.0,
            cold_start_horizon_usd=_finite_amount(err.get("cold_start_horizon_usd")) or 0.0,
            savings_usd=_finite_amount(err.get("savings_usd")) or 0.0,
            savings_pct=_finite_amount(err.get("savings_pct")) or 0.0,
            break_even_turns=_count(err.get("break_even_turns")),
            tokens_shed=_count(err.get("tokens_shed")) or 0,
            reasons=tuple(r for r in reasons_raw if isinstance(r, str))
            if isinstance(reasons_raw, (list, tuple))
            else (),
            topic_drift=dict(drift) if isinstance(drift, Mapping) else {},
            handoff_pak_path=err.get("handoff_pak_path"),
            seed_prompt=err.get("seed_prompt"),
            bypass_directive=str(err.get("bypass_directive") or "[TIP: reroute=skip]"),
        )


@dataclass(frozen=True)
class RerouteHeaderContract:
    """Typed view of ``X-TokenPak-Reroute*`` response headers."""

    action: str = "continue"
    mode: Optional[str] = None
    savings_usd: Optional[float] = None
    savings_pct: Optional[float] = None
    cache_state: Optional[str] = None
    drift: Optional[str] = None
    break_even_turns: Optional[int] = None
    handoff_pak_path: Optional[str] = None
    bypassed: bool = False

    def to_headers(self) -> dict[str, str]:
        headers = {REROUTE_HEADER_NAMES["action"]: self.action}
        if self.mode:
            headers[REROUTE_HEADER_NAMES["mode"]] = self.mode
        if self.savings_usd is not None:
            headers[REROUTE_HEADER_NAMES["savings_usd"]] = f"{self.savings_usd:.4f}"
        if self.savings_pct is not None:
            headers[REROUTE_HEADER_NAMES["savings_pct"]] = f"{self.savings_pct:.1f}"
        if self.cache_state:
            headers[REROUTE_HEADER_NAMES["cache_state"]] = self.cache_state
        if self.drift:
            headers[REROUTE_HEADER_NAMES["drift"]] = self.drift
        if self.break_even_turns is not None:
            headers[REROUTE_HEADER_NAMES["break_even_turns"]] = str(self.break_even_turns)
        if self.handoff_pak_path:
            headers[REROUTE_HEADER_NAMES["handoff_path"]] = self.handoff_pak_path
        if self.bypassed:
            headers[REROUTE_HEADER_NAMES["bypassed"]] = "true"
        return headers

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


__all__ = [
    "TIP_CONTROL_PLANE_VERSION",
    "MAX_REROUTE_TURNS",
    "ERR_SPEND_GUARD_BLOCKED",
    "ERR_SPEND_GUARD_HARD_BLOCKED",
    "ERR_SESSION_REROUTE_RECOMMENDED",
    "TIP_DIRECTIVE_KEYS",
    "REROUTE_HEADER_NAMES",
    "CacheInvalidationReason",
    "SpendGuardBlockPayload",
    "SessionReroutePayload",
    "RerouteHeaderContract",
]
