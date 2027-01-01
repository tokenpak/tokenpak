# SPDX-License-Identifier: Apache-2.0
"""TokenPakGuard contracts (dataclasses) — the typed surface of the subsystem.

Kept minimal and free of internal dependencies so estimator/policy can run in
contexts that don't import the full proxy stack (e.g. unit tests, the
``[TPK: estimate=on]`` dry-run path, or future MCP/Pro consumers).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any, Literal, Optional

if _TYPE_CHECKING:
    from .usage_anchor import _Question

# ---------------------------------------------------------------------------
# Estimator output
# ---------------------------------------------------------------------------


@dataclass
class RiskEstimate:
    """Projection of a single inbound request's cost.

    All token figures are *projected* totals for the upcoming provider call.
    ``current_context_tokens`` represents the running context the model will
    have after this request lands (cached + new).
    """

    model: str
    current_context_tokens: int
    request_tokens: int  # uncached new content in this request
    projected_input_tokens: int  # current_context_tokens + request_tokens
    projected_output_tokens: int  # heuristic: max_tokens hint or default
    projected_cost_usd: float  # full input+output cost at model rates
    cache_hit_ratio: float  # 0.0..1.0 — fraction we expect cached
    rates: dict[str, float] = field(default_factory=dict)  # per-MTok rates
    # Share of projected_input_tokens that is only an allowance, for files and
    # images whose size the request does not show.
    unreadable_input_tokens: int = 0
    # Of a batch: its largest requests for each model. Each has a context window of its own.
    _largest: tuple[RiskEstimate, ...] = field(default=(), repr=False, compare=False)
    # Of a batch: the body as one request, without a look into the requests.
    _whole: RiskEstimate | None = field(default=None, repr=False, compare=False)
    # The cost without the allowance for unreadable input. Only a hard limit compares it.
    _readable_cost_usd: float | None = field(default=None, repr=False, compare=False)
    # Share of projected_input_tokens that only the length of encrypted reasoning
    # gives, most often too high. It is not in unreadable_input_tokens: it counts in
    # each hold and each dollar limit, but not in a hard stop by tokens.
    encrypted_reasoning_tokens: int = 0


# ---------------------------------------------------------------------------
# Money
#
# An amount becomes a whole number of micro-dollars once. All sums, differences and
# comparisons with a dollar limit use these integers, so their order does not matter.
# Stored and shown amounts are the same integers as dollars, with at most 6 decimals.
# ---------------------------------------------------------------------------


def _micros(usd: float | Decimal) -> int | float:
    """The nearest whole micro-dollar, read from the decimal text of a float.

    A half goes up. What comes after 12 decimals is the error of binary fractions: a
    recorded 0.00006749999999999999 is 67.5 micro-dollars, as in the estimate. An amount
    above zero is at least 1, so that nothing is free. An infinite amount and one that
    is not a number stay as they are.
    """
    if not math.isfinite(usd):
        return float(usd)
    exact = usd if isinstance(usd, Decimal) else Decimal(repr(float(usd)))
    exact = exact.scaleb(12).to_integral_value(ROUND_HALF_UP).scaleb(-6)  # In micro-dollars.
    whole = int(exact.to_integral_value(ROUND_HALF_UP))
    return max(whole, 1) if exact > 0 else whole


def _usd(micros: int | float) -> float:
    """Whole micro-dollars as dollars. :func:`_micros` gives the same number back."""
    return micros / 1_000_000


def _cost(*parts: tuple[int, float]) -> Decimal:
    """The exact cost in dollars of (tokens, dollars for a million tokens)."""
    return (
        sum((tokens * Decimal(repr(float(rate))) for tokens, rate in parts), Decimal()) / 1_000_000
    )


def _readable_micros(estimate: RiskEstimate) -> int | float:
    """The cost of an estimate without its allowance for unreadable input."""
    if not estimate.unreadable_input_tokens:
        return _micros(estimate.projected_cost_usd)
    known = getattr(estimate, "_readable_cost_usd", None)
    if known is not None:
        return _micros(known)
    allowance = _cost((estimate.unreadable_input_tokens, estimate.rates.get("input", 0.0)))
    return _micros(Decimal(repr(float(estimate.projected_cost_usd))) - allowance)


# ---------------------------------------------------------------------------
# Policy output
# ---------------------------------------------------------------------------

DecisionKind = Literal["allow", "warn", "block", "hard_block", "estimate_only", "cancel"]


@dataclass
class PreflightDecision:
    """Policy verdict on a RiskEstimate."""

    decision: DecisionKind
    reason: str  # short machine token, e.g. ``projected_tokens_exceeded``
    requires_approval: bool  # True when caller can unblock with yes/[TPK]
    threshold_hit: Optional[str] = None  # the named threshold, for logging
    risk: Optional[RiskEstimate] = None
    approved: bool = False  # Only an approval released this request.
    # Without its encrypted reasoning, the request stays below the limit that held it.
    held_by_encrypted_reasoning: bool = False
    # For the text of the answer only, see ``_explain``: the limit that was compared and
    # the last measured input.
    _limit: Any = field(default=None, repr=False, compare=False)
    _measured: Optional[int] = field(default=None, repr=False, compare=False)


# ---------------------------------------------------------------------------
# Pending store
# ---------------------------------------------------------------------------


@dataclass
class PendingRequest:
    """A request held back from the provider, awaiting approval."""

    pending_id: str
    session_id: str
    created_at: float
    expires_at: float
    request_hash: str
    provider: str
    model: str
    projected_tokens: int
    projected_cost_usd: float
    raw_request_blob: bytes  # decompressed original body (gzipped in SQLite) — replay verbatim
    raw_request_headers: dict[str, str]  # forwarded as-is on replay (auth etc.)
    target_url: str  # provider URL to replay to
    status: Literal["pending", "consumed", "discarded", "expired", "retired", "transferred"] = (
        "pending"
    )
    projected_input_tokens: Optional[int] = None
    block_response: Optional[bytes] = None
    held_route: str = ""  # empty if an earlier version stored it
    question: str = ""  # see pending._asked; empty if an earlier version stored it
    _expired_question: Optional[_Question] = field(default=None, init=False, repr=False)
    #: What the user set since the question, and the refusal of a "yes" that it causes, if any.
    _set_since: Optional[tuple[TIPDirective, Optional[PreflightDecision]]] = field(
        default=None, init=False, repr=False, compare=False
    )
    #: The replies that the user sent before, so they do not count for this hold.
    _used: frozenset[str] = field(default=frozenset(), init=False, repr=False, compare=False)


# ---------------------------------------------------------------------------
# TPK directive
# ---------------------------------------------------------------------------


@dataclass
class TIPDirective:
    """Parsed ``[TPK: ...]`` control directive.

    All fields default-empty; presence indicates the directive set them. The
    raw text is preserved for audit.
    """

    raw: str = ""
    bare: bool = False  # the user typed nothing behind it
    limit_only: bool = False  # its limits approve nothing here, but they still count
    allow_scope: Optional[Literal["once", "15m", "session"]] = None
    bypass: bool = False
    max_cost_usd: Optional[float] = None
    max_tokens: Optional[int] = None
    unread_max: str = ""  # a limit that TokenPak cannot read, short and without secrets
    estimate_only: bool = False
    cancel: bool = False
    reroute_skip: bool = False
    reason: Optional[str] = None
    unknown_keys: list[str] = field(default_factory=list)  # for warning audit


# ---------------------------------------------------------------------------
# Guard outcome — what the orchestrator returns to proxy/server.py
# ---------------------------------------------------------------------------

OutcomeKind = Literal[
    "forward",  # forward_body to provider unchanged
    "forward_modified",  # forward_body with TPK-stripped bytes
    "block",  # return block_response_body to client; no provider call
    "hard_block",  # like block but explicitly cannot be bypassed
    "replay",  # forward_body is the consumed pending blob
    "estimate",  # return estimate_response_body to client
    "cancel",  # return cancel_response_body to client; pending discarded
    "reprompt",  # return reprompt_response_body to client; pending kept
]


@dataclass
class GuardOutcome:
    """Tagged result returned by ``evaluate``.

    The proxy hook reads ``kind`` and acts accordingly:
    - ``forward`` / ``forward_modified`` / ``replay`` → write ``body`` upstream
    - ``block`` / ``hard_block`` / ``estimate`` / ``cancel`` / ``reprompt`` →
      write ``response_body`` to the client with ``http_status``
    """

    kind: OutcomeKind
    body: Optional[bytes] = None  # bytes to forward upstream (forward/replay)
    headers: Optional[dict[str, str]] = None  # headers to forward (replay only — original)
    target_url: Optional[str] = None  # provider URL for replay
    response_body: Optional[bytes] = None  # JSON to return to client now
    http_status: int = 200
    decision: Optional[PreflightDecision] = None
    pending_id: Optional[str] = None
    audit_event: Optional[str] = None  # event_type for audit row
    # In-flight admission ticket (rolling-cap accounting). Present only on
    # forward outcomes that were admitted past the rolling caps; the proxy
    # settles it once the request's actual cost is recorded (or it fails).
    admission_ticket: Optional[str] = None
    # Seconds for a ``Retry-After`` header on a retryable refusal (HTTP 503
    # when the local guard state store stays locked). None sends no header.
    retry_after_seconds: Optional[int] = None
    # True when the request carried a one-request TPK directive (``allow=once``,
    # ``bypass`` or a ``max=`` ceiling) that an earlier request of the same
    # user turn already used. The directive authorizes nothing further.
    tip_spent: bool = False
    # What a local refusal after this admission tells the user, when the admission
    # used up a one-request approval or a hold.
    approval_used: str = ""
    # True on a forward outcome that used up an approval for one request. The
    # proxy handles each ``replay`` outcome, which used up a hold, the same way.
    approved_once: bool = False

    @classmethod
    def passthrough(cls, body: bytes) -> "GuardOutcome":
        """Default no-op outcome — guard disabled or estimator allowed."""
        return cls(kind="forward", body=body)


# Canonical TokenPak Protocol alias for TIPDirective.
ProtocolDirective = TIPDirective
