# SPDX-License-Identifier: Apache-2.0
"""TIP-1.x Control-Plane Wire Contracts.

Defines the formal, transport-agnostic TIP-1.x protocol schemas for:
  - Pre-send TokenPakGuard HTTP 402 envelopes (``TokenPakGuardBlockPayload``)
  - Automatic Session Reroute HTTP 402 envelopes (``SessionReroutePayload``)
  - ``X-TokenPak-Reroute*`` advisory response headers (``RerouteHeaderContract``)
  - Canonical ``[TIP: ...]`` inline directive vocabulary (``TIP_DIRECTIVE_KEYS``)
  - Prompt-cache invalidation taxonomy (``CacheInvalidationReason``)

Architecture boundary: this module depends ONLY on the Python standard library
so any proxy stage, SDK, MCP tool, or third-party TIP consumer can import it
without pulling in proxy or adapter code.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional

PROTOCOL_VERSION: str = "TPK-1.0"
TPK_CONTROL_PLANE_VERSION: str = "1.1"
TIP_CONTROL_PLANE_VERSION: str = TPK_CONTROL_PLANE_VERSION
PROTOCOL_VERSION_HEADER: str = "X-TokenPak-Protocol-Version"
LEGACY_TIP_VERSION_HEADER: str = "X-TokenPak-TIP-Version"

# Canonical HTTP 402 error.type identifiers emitted by the local TIP proxy.
ERR_TOKENPAK_GUARD_BLOCKED: str = "tokenpak_spend_guard_blocked"
ERR_TOKENPAK_GUARD_HARD_BLOCKED: str = "tokenpak_spend_guard_hard_blocked"
ERR_SPEND_GUARD_BLOCKED: str = ERR_TOKENPAK_GUARD_BLOCKED
ERR_SPEND_GUARD_HARD_BLOCKED: str = ERR_TOKENPAK_GUARD_HARD_BLOCKED
ERR_SESSION_REROUTE_RECOMMENDED: str = "tokenpak_reroute_recommended"

# Canonical [TIP: ...] directive keys ratified in TIP-1.x.
TPK_DIRECTIVE_KEYS: frozenset[str] = frozenset(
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
TIP_DIRECTIVE_KEYS: frozenset[str] = TPK_DIRECTIVE_KEYS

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
class TokenPakGuardBlockPayload:
    """Formal wire contract for a TokenPakGuard HTTP 402 response body."""

    error_type: str = ERR_TOKENPAK_GUARD_BLOCKED
    message: str = ""
    reason: str = ""
    threshold_hit: Optional[str] = None
    projected_input_tokens: Optional[int] = None
    projected_output_tokens: Optional[int] = None
    projected_cost_usd: Optional[float] = None
    pending_id: Optional[str] = None
    approval_prompt: Optional[str] = None
    retryable: bool = True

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
    def from_dict(cls, payload: Mapping[str, Any]) -> "TokenPakGuardBlockPayload":
        err = payload.get("error") if isinstance(payload.get("error"), Mapping) else payload
        err_type = str(err.get("type") or ERR_TOKENPAK_GUARD_BLOCKED)
        return cls(
            error_type=err_type,
            message=str(err.get("message") or ""),
            reason=str(err.get("reason") or ""),
            threshold_hit=err.get("threshold_hit"),
            projected_input_tokens=err.get("projected_input_tokens"),
            projected_output_tokens=err.get("projected_output_tokens"),
            projected_cost_usd=err.get("projected_cost_usd"),
            pending_id=err.get("pending_id"),
            approval_prompt=err.get("approval_prompt"),
            retryable=bool(err.get("retryable", err_type != ERR_TOKENPAK_GUARD_HARD_BLOCKED)),
        )


# Backwards-compatible alias for TokenPakGuardBlockPayload.
SpendGuardBlockPayload = TokenPakGuardBlockPayload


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
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SessionReroutePayload":
        err = payload.get("error") if isinstance(payload.get("error"), Mapping) else payload
        reasons_raw = err.get("reasons") or ()
        return cls(
            action=str(err.get("action") or "reroute"),
            message=str(err.get("message") or ""),
            cache_state=str(err.get("cache_state") or "unknown"),
            continue_horizon_usd=float(err.get("continue_horizon_usd") or 0.0),
            cold_start_horizon_usd=float(err.get("cold_start_horizon_usd") or 0.0),
            savings_usd=float(err.get("savings_usd") or 0.0),
            savings_pct=float(err.get("savings_pct") or 0.0),
            break_even_turns=err.get("break_even_turns"),
            tokens_shed=int(err.get("tokens_shed") or 0),
            reasons=tuple(str(r) for r in reasons_raw),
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
    "PROTOCOL_VERSION",
    "PROTOCOL_VERSION_HEADER",
    "LEGACY_TIP_VERSION_HEADER",
    "TPK_CONTROL_PLANE_VERSION",
    "TIP_CONTROL_PLANE_VERSION",
    "ERR_TOKENPAK_GUARD_BLOCKED",
    "ERR_TOKENPAK_GUARD_HARD_BLOCKED",
    "ERR_SPEND_GUARD_BLOCKED",
    "ERR_SPEND_GUARD_HARD_BLOCKED",
    "ERR_SESSION_REROUTE_RECOMMENDED",
    "TPK_DIRECTIVE_KEYS",
    "TIP_DIRECTIVE_KEYS",
    "REROUTE_HEADER_NAMES",
    "CacheInvalidationReason",
    "TokenPakGuardBlockPayload",
    "SpendGuardBlockPayload",
    "SessionReroutePayload",
    "RerouteHeaderContract",
]
