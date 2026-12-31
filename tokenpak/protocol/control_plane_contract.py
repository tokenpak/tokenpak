# SPDX-License-Identifier: Apache-2.0
"""TokenPak Protocol (TPK-1.0) Control-Plane Wire Contracts.

Defines the formal, transport-agnostic TPK-1.0 protocol schemas for:
  - Pre-send TokenPakGuard HTTP 402 envelopes (``TokenPakGuardBlockPayload``)
  - Automatic Session Reroute HTTP 402 envelopes (``SessionReroutePayload``)
  - ``X-TokenPak-Reroute*`` advisory response headers (``RerouteHeaderContract``)
  - Canonical ``[TPK: ...]`` inline directive vocabulary (``TPK_DIRECTIVE_KEYS``)
  - Prompt-cache invalidation taxonomy (``CacheInvalidationReason``)

Architecture boundary: this module depends ONLY on the Python standard library
so any proxy stage, SDK, MCP tool, or third-party protocol consumer can import
it without pulling in proxy or adapter code. Live proxy emitters
(``tokenpak.proxy.tokenpak_guard.block_response`` and ``tokenpak.proxy.reroute``)
are authoritative for wire serialization; parity tests pin this contract to
real emitter output.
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

# Canonical wire error.type identifiers emitted by the local proxy.
# Wire strings remain ``tokenpak_spend_guard_*`` on the v1.x wire so existing
# clients and SDK parsers keep matching deterministically.
ERR_TOKENPAK_GUARD_BLOCKED: str = "tokenpak_spend_guard_blocked"
ERR_TOKENPAK_GUARD_HARD_BLOCKED: str = "tokenpak_spend_guard_hard_blocked"
ERR_TOKENPAK_GUARD_PENDING: str = "tokenpak_spend_guard_pending"
ERR_TOKENPAK_GUARD_CANCELLED: str = "tokenpak_spend_guard_cancelled"
ERR_TOKENPAK_GUARD_REPROMPT: str = "tokenpak_spend_guard_reprompt"
ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED: str = "tokenpak_spend_guard_rolling_cap_blocked"
INFO_TOKENPAK_GUARD_ESTIMATE: str = "tokenpak_spend_guard_estimate"
#: Refusals that no answer releases, also when the proxy sends no ``retryable``.
_HARD_STOPS = (
    ERR_TOKENPAK_GUARD_HARD_BLOCKED,
    ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED,
    "tokenpak_guard_cancel_incomplete",
    "tokenpak_guard_hold_already_settled",
)

# Backwards-compatible aliases for legacy imports.
ERR_SPEND_GUARD_BLOCKED: str = ERR_TOKENPAK_GUARD_BLOCKED
ERR_SPEND_GUARD_HARD_BLOCKED: str = ERR_TOKENPAK_GUARD_HARD_BLOCKED
ERR_SESSION_REROUTE_RECOMMENDED: str = "tokenpak_reroute_recommended"

#: Each ``error.type`` of TokenPak that the proxy can send with 402 or 503.
_ERROR_TYPES: frozenset[str] = frozenset(
    {
        *_HARD_STOPS,
        ERR_TOKENPAK_GUARD_BLOCKED,
        ERR_TOKENPAK_GUARD_PENDING,
        ERR_TOKENPAK_GUARD_REPROMPT,
        # These two only when the format of the request is unknown.
        ERR_TOKENPAK_GUARD_CANCELLED,
        INFO_TOKENPAK_GUARD_ESTIMATE,
        ERR_SESSION_REROUTE_RECOMMENDED,
        "tokenpak_guard_evaluator_body_refused",
        "tokenpak_guard_replay_route_mismatch",
        "tokenpak_reroute_unavailable",
        "tokenpak_spend_guard_reservation_blocked",
        "tokenpak_spend_guard_unavailable",
    }
)

# Canonical inline directive keys ratified in TPK-1.0.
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
    """Formal wire contract for a TokenPakGuard HTTP 402 response body.

    Matches the live ``{"error": {...}}`` envelope emitted by
    ``tokenpak.proxy.tokenpak_guard.block_response`` (``block``, ``hard_block``,
    ``block_subagent``, ``block_store_unavailable``, and
    ``block_session_identity_unavailable``).
    """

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
    # Callers can pass the fields above by position. Add new fields only at the end.
    cache_hit_ratio: Optional[float] = None
    model: Optional[str] = None
    expires_at: Optional[float] = None
    requires_approval: Optional[bool] = None
    approval_prompt_available: Optional[bool] = None
    recovery_status: Optional[str] = None
    # The numbers, the limit that applied and whether something was sent. Not in older answers.
    explanation: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "type": self.error_type,
            "message": self.message,
            "reason": self.reason,
            "threshold_hit": self.threshold_hit,
            "projected_input_tokens": self.projected_input_tokens,
            "projected_output_tokens": self.projected_output_tokens,
            "projected_cost_usd": self.projected_cost_usd,
            "retryable": self.retryable,
        }
        if self.cache_hit_ratio is not None:
            err["cache_hit_ratio"] = self.cache_hit_ratio
        if self.model is not None:
            err["model"] = self.model
        if self.pending_id is not None:
            err["pending_id"] = self.pending_id
        if self.expires_at is not None:
            err["expires_at"] = self.expires_at
        if self.requires_approval is not None:
            err["requires_approval"] = self.requires_approval
        if self.approval_prompt is not None:
            err["approval_prompt"] = self.approval_prompt
        if self.approval_prompt_available is not None:
            err["approval_prompt_available"] = self.approval_prompt_available
        if self.recovery_status is not None:
            err["recovery_status"] = self.recovery_status
        if self.explanation is not None:
            err["explanation"] = self.explanation
        return {"error": err}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TokenPakGuardBlockPayload":
        given = payload.get("error")
        err: Mapping[str, Any] = given if isinstance(given, Mapping) else payload
        err_type = str(err.get("type") or ERR_TOKENPAK_GUARD_BLOCKED)
        return cls(
            error_type=err_type,
            message=str(err.get("message") or ""),
            reason=str(err.get("reason") or ""),
            threshold_hit=err.get("threshold_hit"),
            projected_input_tokens=err.get("projected_input_tokens"),
            projected_output_tokens=err.get("projected_output_tokens"),
            projected_cost_usd=err.get("projected_cost_usd"),
            cache_hit_ratio=err.get("cache_hit_ratio"),
            model=err.get("model"),
            pending_id=err.get("pending_id"),
            expires_at=err.get("expires_at"),
            requires_approval=err.get("requires_approval"),
            approval_prompt=err.get("approval_prompt"),
            approval_prompt_available=err.get("approval_prompt_available"),
            # Only ``true`` promises that the request can pass, as in both SDKs.
            retryable=(
                err["retryable"] is True if "retryable" in err else err_type not in _HARD_STOPS
            ),
            recovery_status=err.get("recovery_status"),
            explanation=err.get("explanation"),
        )


# Backwards-compatible alias for TokenPakGuardBlockPayload.
SpendGuardBlockPayload = TokenPakGuardBlockPayload


@dataclass(frozen=True)
class SessionReroutePayload:
    """Formal wire contract for a Session Reroute HTTP 402 response body.

    Matches the live ``{"error": {...}}`` envelope emitted by
    ``tokenpak.proxy.reroute.build_reroute_block_response``.
    """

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
    #: ``None`` if no directive skips the pause, as in a sub-agent.
    bypass_directive: Optional[str] = "[TPK: reroute=skip]"
    # Callers can pass the fields above by position. Add new fields only at the end.
    topic_drift: Optional[dict[str, Any]] = None
    retryable: bool = True

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {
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
            "retryable": self.retryable,
            "bypass_directive": self.bypass_directive,
        }
        if self.topic_drift is not None:
            err["topic_drift"] = dict(self.topic_drift)
        return {"error": err}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SessionReroutePayload":
        err = payload.get("error") if isinstance(payload.get("error"), Mapping) else payload
        reasons_raw = err.get("reasons") or ()
        drift_raw = err.get("topic_drift")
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
            topic_drift=dict(drift_raw) if isinstance(drift_raw, Mapping) else None,
            reasons=tuple(str(r) for r in reasons_raw),
            handoff_pak_path=err.get("handoff_pak_path"),
            seed_prompt=err.get("seed_prompt"),
            retryable=bool(err.get("retryable", True)),
            # An explicit null says that no directive works. Only an absent one gets the default.
            bypass_directive=(
                None
                if err.get("bypass_directive", "") is None
                else str(err.get("bypass_directive") or "[TPK: reroute=skip]")
            ),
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

    @classmethod
    def from_headers(cls, headers: Mapping[str, Any]) -> "RerouteHeaderContract":
        """Parse ``X-TokenPak-Reroute*`` headers emitted by the live proxy."""
        low = {str(k).lower(): str(v) for k, v in headers.items()}

        def _get(field_key: str) -> Optional[str]:
            val = low.get(REROUTE_HEADER_NAMES[field_key].lower())
            if val is None:
                return None
            stripped = val.strip()
            return stripped if stripped else None

        savings_usd: Optional[float] = None
        raw_usd = _get("savings_usd")
        if raw_usd is not None:
            try:
                savings_usd = float(raw_usd)
            except ValueError:
                pass

        savings_pct: Optional[float] = None
        raw_pct = _get("savings_pct")
        if raw_pct is not None:
            try:
                savings_pct = float(raw_pct)
            except ValueError:
                pass

        break_even_turns: Optional[int] = None
        raw_be = _get("break_even_turns")
        if raw_be is not None:
            try:
                break_even_turns = int(raw_be)
            except ValueError:
                pass

        raw_bypassed = _get("bypassed")
        bypassed = bool(raw_bypassed and raw_bypassed.lower() in ("true", "1", "yes"))

        return cls(
            action=_get("action") or "continue",
            mode=_get("mode"),
            savings_usd=savings_usd,
            savings_pct=savings_pct,
            cache_state=_get("cache_state"),
            drift=_get("drift"),
            break_even_turns=break_even_turns,
            handoff_pak_path=_get("handoff_path"),
            bypassed=bypassed,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


__all__ = [
    "PROTOCOL_VERSION",
    "TPK_CONTROL_PLANE_VERSION",
    "TIP_CONTROL_PLANE_VERSION",
    "PROTOCOL_VERSION_HEADER",
    "LEGACY_TIP_VERSION_HEADER",
    "ERR_TOKENPAK_GUARD_BLOCKED",
    "ERR_TOKENPAK_GUARD_HARD_BLOCKED",
    "ERR_TOKENPAK_GUARD_PENDING",
    "ERR_TOKENPAK_GUARD_CANCELLED",
    "ERR_TOKENPAK_GUARD_REPROMPT",
    "ERR_TOKENPAK_GUARD_ROLLING_CAP_BLOCKED",
    "INFO_TOKENPAK_GUARD_ESTIMATE",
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
