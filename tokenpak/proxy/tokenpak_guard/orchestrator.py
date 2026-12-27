# SPDX-License-Identifier: Apache-2.0
"""Glue layer that turns guard primitives into a single ``GuardOutcome``.

The proxy hook (``proxy/server.py``) drives post-transform admission through:
  1. :func:`prepare_inbound` — Phase 1 inbound control resolution before transforms/DLP.
  2. :func:`resolve_cross_model_hold` — Phase 2b cross-model hold lookup before final outbound DLP (read-only on its continuation path).
  3. :func:`admit_final` — Phase 3 single authoritative post-transform cost admission.

Direct callers can continue calling :func:`evaluate`, which delegates cleanly
to ``prepare_inbound`` + ``admit_final`` with no intervening transforms.
"""

from __future__ import annotations

__all__ = (
    "GuardOutcome",
    "InboundGuardContext",
    "InboundGuardResult",
    "PendingRequest",
    "PendingStore",
    "SpendGuardConfig",
    "admit_final",
    "build_block",
    "build_block_store_unavailable",
    "build_cancelled",
    "build_estimate",
    "build_hard_block",
    "build_pending_waiting",
    "build_reprompt",
    "decide",
    "evaluate",
    "hash_request",
    "load_config",
    "prepare_inbound",
    "resolve_cross_model_hold",
    "run_estimate",
)


import json
import logging
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from tokenpak import _json_output
from tokenpak.proxy.safe_log import log_safely

from .approvals import ContextApprovals, ReplyClaimLost, scope_key
from .block_response import (
    ERR_BLOCKED,
)
from .block_response import (
    block as build_block,
)
from .block_response import (
    block_session_identity_unavailable as build_block_session_identity_unavailable,
)
from .block_response import (
    block_store_unavailable as build_block_store_unavailable,
)
from .block_response import (
    block_subagent as build_block_subagent,
)
from .block_response import (
    cancelled as build_cancelled,
)
from .block_response import (
    estimate_only as build_estimate,
)
from .block_response import (
    hard_block as build_hard_block,
)
from .block_response import (
    pending_waiting as build_pending_waiting,
)
from .block_response import (
    reprompt as build_reprompt,
)
from .contracts import (
    GuardOutcome,
    OutcomeKind,
    PendingRequest,
    PreflightDecision,
    RiskEstimate,
    TIPDirective,
)
from .estimator import estimate as run_estimate
from .intent import Intent, approval_fingerprint, approval_turn, has_human_text, parse_intent
from .pending import HoldDataError, PendingStore, hash_request
from .policy import SpendGuardConfig, decide, load_config
from .usage_anchor import _Question, project_or_none, reply_start

if TYPE_CHECKING:
    from .request_accounting import RequestAccounting
    from .rolling_caps import CapBreach
    from .usage_anchor import Projection

_log = logging.getLogger(__name__)

# The names of limits in a refusal.
_SESSION_CAP = "the session cap (session_block_cost_usd)"
_ROLLING_CAPS = "the rolling caps (rolling_caps)"

# While the proxy runs a replaced ``evaluate``: the body, model, session and
# headers of the request, and the holds that the built-in one released for it.
_REPLACED: ContextVar[tuple[tuple[bytes, str, str, dict[str, str]], list[str]] | None] = ContextVar(
    "tokenpak_guard_replaced", default=None
)


def _log_failure(step: str, error: str) -> None:
    """Log a failed best-effort step, if any. Call this outside the ``except`` block."""
    if error:
        log_safely(_log.debug, "spend_guard: %s failed: %s", step, error)


# Pending-row reconciliation: crashed/abandoned sessions leave rows in
# status='pending' forever unless someone sweeps them. The sweep piggybacks
# on evaluate() — it runs on the first evaluation in a process ("init") and
# at most once per interval thereafter, so the hot path pays one timestamp
# comparison in the common case.
_EXPIRE_SWEEP_INTERVAL_SEC = 300.0
_EXPIRE_SWEEP_LOCK = threading.Lock()
_LAST_EXPIRE_SWEEP = 0.0


def _estimate_anchored(body: bytes, model: str, projection: "Projection | None") -> RiskEstimate:
    return (
        run_estimate(body, model, projection=projection)
        if projection
        else run_estimate(body, model)
    )


_APPROVAL_USED = (
    "The request was not sent, but its approval is used up. "
    "Send a new request and approve it again."
)
_HOLD_USED = (
    "The held request was not sent and is no longer held. "
    "Send that request itself again, not the approval."
)


def _held_response(pending: PendingRequest) -> GuardOutcome:
    return GuardOutcome(
        kind="block",
        response_body=pending.block_response or build_block(_synthetic_decision(pending), pending),
        http_status=402,
        pending_id=pending.pending_id,
        audit_event="pending_waiting",
    )


def _expired_hold_response(pending: PendingRequest) -> GuardOutcome:
    """Distinct 402 response when a hold expires before replay consumption."""
    payload = {
        "error": {
            "type": ERR_BLOCKED,
            "message": (
                "The held request expired before it could be replayed. "
                "Nothing was sent. Resend your request to evaluate it cleanly."
            ),
            "reason": "pending_hold_expired",
            "pending_id": pending.pending_id,
            "expires_at": pending.expires_at,
            "requires_approval": False,
            "retryable": True,
            "recovery_status": "user_action_required",
        }
    }
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        http_status=402,
        pending_id=pending.pending_id,
        audit_event="pending_expired",
    )


def _maybe_expire_pending(store: "PendingStore") -> None:
    """Best-effort TTL sweep of stale pending rows, rate-limited per process."""
    global _LAST_EXPIRE_SWEEP
    now = time.time()
    if now - _LAST_EXPIRE_SWEEP < _EXPIRE_SWEEP_INTERVAL_SEC:
        return
    with _EXPIRE_SWEEP_LOCK:
        if now - _LAST_EXPIRE_SWEEP < _EXPIRE_SWEEP_INTERVAL_SEC:
            return
        _LAST_EXPIRE_SWEEP = now
    failure = ""
    try:
        expired = store.expire_old()
        if expired:
            _log.info("spend_guard: expired %d stale pending request(s)", expired)
    except Exception as e:
        failure = type(e).__name__
    _log_failure("pending expiry sweep", failure)


# Provider hostnames keyed off the target_url for audit/store metadata.
def _provider_from_url(url: str) -> str:
    if not url:
        return ""
    if "anthropic" in url:
        return "anthropic"
    if "openai" in url or "codex" in url:
        return "openai"
    if "googleapis" in url or "vertex" in url:
        return "google"
    return "unknown"


@dataclass(frozen=True)
class InboundGuardContext:
    """Immutable Phase 1 inbound-control state passed to Phase 3 ``admit_final``.

    Holds only ``bytes`` and lightweight scalar/dataclass values — never parsed
    JSON dicts — so ``shared_json`` single-parse GC invariants hold across sends.
    """

    cfg: SpendGuardConfig
    raw_body: bytes
    forward_body: bytes
    inbound_model: str
    session_id: str
    headers: dict[str, str]
    subagent: str
    tip_directive: Optional[TIPDirective]
    tip_turn: str
    directive_turn: str
    spent: bool
    scope_replay: Optional[PendingRequest]
    late_pending: Optional[PendingRequest]
    late_reply_hash: str
    reply_at: int
    existing_pending_id: str
    expired_to_discard: str = ""
    replay_from_directive: bool = False
    deferred_cancel: bool = False
    resent_hold: bool = False
    cross_merged_directive: Optional[TIPDirective] = None
    cross_merged_held_blob: bytes | _Question = b""


@dataclass(frozen=True)
class InboundGuardResult:
    """Outcome of Phase 1 / Phase 2b inbound control resolution.

    Exactly one of ``outcome`` (short-circuit / passthrough) or ``context``
    (continue through transforms + final DLP to Phase 3 ``admit_final``) is set.
    """

    outcome: Optional[GuardOutcome] = None
    context: Optional[InboundGuardContext] = None


def _cancel_incomplete_outcome(reason: str, *, pending_id: Optional[str] = None) -> GuardOutcome:
    """Fail-closed HTTP 402 outcome when session cancellation or revocation is incomplete."""
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(
            {
                "error": {
                    "type": "tokenpak_guard_cancel_incomplete",
                    "reason": reason,
                    "pending_id": pending_id,
                    "message": (
                        "Cannot cleanly cancel: revocation was incomplete or an "
                        "unreadable open hold remains in this session."
                    ),
                }
            }
        ).encode("utf-8"),
        http_status=402,
        pending_id=pending_id,
        audit_event="cancel_incomplete",
    )


def _already_settled_outcome(reason: str, pending_id: str) -> GuardOutcome:
    """Local answer to a cancellation after another transition settled the hold.

    HTTP 402 (not 409, which SDKs auto-retry into a false cancel).
    """
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(
            {
                "error": {
                    "type": "tokenpak_guard_hold_already_settled",
                    "reason": reason,
                    "pending_id": pending_id,
                    "message": (
                        "Held request was already transferred or settled and cannot be cancelled."
                    ),
                }
            }
        ).encode("utf-8"),
        http_status=402,
        pending_id=pending_id,
        audit_event="cancel_race",
    )


def _resolve_pending_step(
    *,
    store: PendingStore,
    approvals: ContextApprovals,
    cfg: SpendGuardConfig,
    existing_pending: PendingRequest,
    raw_body: bytes,
    forward_body: bytes,
    model: str,
    session_id: str,
    approval_key: str,
    session_scope_key: str,
    reply_at: int,
    any_no: bool,
    resent: bool,
    tip_directive: Optional[TIPDirective],
    directive_turn: str,
    spent: list[bool],
    request_hash: str,
    defer_expired_discard: bool = False,
    later: Optional[list[Callable[[], None]]] = None,
) -> tuple[
    Optional[GuardOutcome],
    bytes,
    Optional[PendingRequest],
    Optional[PendingRequest],
    str,
    Optional[TIPDirective],
    str,
    bool,
]:
    """Resolve an existing hold for Phase 1 (inbound) or Phase 2b (cross-model).

    Returns ``(short_circuit_outcome, forward_body, scope_replay, late_pending,
    late_reply_hash, tip_directive, expired_to_discard, replay_from_directive)``.
    """
    scope_replay = None
    late_pending = None
    late_reply_hash = ""
    expired_to_discard = ""
    replay_from_directive = False
    try:
        from .replay import resolve_pending

        intent = parse_intent(forward_body, reply_at)
        if any_no and parse_intent(forward_body, 1) == Intent.NEGATIVE:
            intent = Intent.NEGATIVE
        if not has_human_text(forward_body) and not _tip_acts(tip_directive):
            return (
                _held_response(existing_pending),
                forward_body,
                None,
                None,
                "",
                tip_directive,
                "",
                False,
            )
        reply_hash = directive_turn or approval_fingerprint(forward_body)
        expired = existing_pending.expires_at <= time.time()
        if tip_directive is not None and tip_directive.estimate_only:
            # An estimate changes nothing: "no" or "cancel" with it does not end the hold.
            # Admission answers with the estimate of the held request, as for "yes", and
            # with the one of this request when the held bytes are gone.
            if expired:
                return None, forward_body, None, None, "", tip_directive, "", False
            if intent == Intent.NEGATIVE or tip_directive.cancel:
                held_body = existing_pending.raw_request_blob
                return None, held_body, existing_pending, None, "", tip_directive, "", True
        approving = intent == Intent.POSITIVE or (
            tip_directive is not None
            and (tip_directive.allow_scope or tip_directive.bypass)
            and intent != Intent.NEGATIVE
        )
        if not _tip_acts(tip_directive) and (
            resent
            or existing_pending.request_hash == request_hash
            or _held_turn(existing_pending) == approval_turn(forward_body)
        ):
            # The held request itself, resent after the anti-loop window or
            # after a transform (e.g. DLP redact) altered the held blob, or a
            # later request of the same user turn, is never a reply to the
            # hold: a held "continue" turn never approves itself (TPK-015).
            if not expired:
                return (
                    _held_response(existing_pending),
                    forward_body,
                    None,
                    None,
                    "",
                    tip_directive,
                    "",
                    False,
                )
            approving = False
        # The text behind a used directive ("go") is used too.
        if approving and (
            spent
            or approvals.reply_used(approval_key, reply_hash)
            or approvals.answered_another(
                approval_key, _reply_to(existing_pending, raw_body, reply_at)
            )
        ):
            if not expired:
                return (
                    _held_response(existing_pending),
                    forward_body,
                    None,
                    None,
                    "",
                    tip_directive,
                    "",
                    False,
                )
            # A used reply cannot authorize another send, but it must
            # not pin an expired hold forever either.
            approving = False
            tip_directive = None
        if expired and approving:
            late_pending = existing_pending
            late_reply_hash = reply_hash
        elif expired:
            if intent == Intent.NEGATIVE:
                c_ok, c_reason, _ = store._cancel_hold(
                    existing_pending.pending_id,
                    revoke_session_approvals=True,
                    require_open_transition=True,
                    reply_revoke_scope=(session_scope_key, approval_key),
                )
                if not c_ok and c_reason not in (
                    "corrupted_hold_headers",
                    "corrupted_session_hold_headers",
                    "corrupt_expires_at",
                ):
                    _audit(
                        cfg,
                        "cancel_race",
                        session_id,
                        decision_str="cancel_race",
                        reason=f"pending_intent_cancel_race:{c_reason}",
                        pending_id=existing_pending.pending_id,
                        projected_tokens=existing_pending.projected_tokens,
                        tip=tip_directive,
                    )
                    return (
                        _already_settled_outcome(c_reason, existing_pending.pending_id),
                        forward_body,
                        None,
                        None,
                        "",
                        tip_directive,
                        "",
                        False,
                    )
                if not c_ok or store._has_corrupt_open_hold(session_id):
                    inc_reason = c_reason if not c_ok else "corrupt_open_hold_in_session"
                    _audit(
                        cfg,
                        "revocation_incomplete",
                        session_id,
                        decision_str="block",
                        reason=inc_reason,
                        pending_id=existing_pending.pending_id,
                        projected_tokens=existing_pending.projected_tokens,
                        tip=tip_directive,
                    )
                    return (
                        _cancel_incomplete_outcome(
                            inc_reason, pending_id=existing_pending.pending_id
                        ),
                        forward_body,
                        None,
                        None,
                        "",
                        tip_directive,
                        "",
                        False,
                    )
                return (
                    GuardOutcome(
                        kind="cancel",
                        response_body=build_cancelled(existing_pending),
                        http_status=200,
                        pending_id=existing_pending.pending_id,
                        audit_event="cancel",
                    ),
                    forward_body,
                    None,
                    None,
                    "",
                    tip_directive,
                    "",
                    False,
                )
            # A new human request supersedes an expired hold and is evaluated
            # normally. Defer the SQLite discard until Phase 3 so Phase 1 stays
            # read-only if Reroute or DLP later refuses the request.
            if defer_expired_discard:
                expired_to_discard = existing_pending.pending_id
            else:
                store.discard(existing_pending.pending_id)
        if not expired and approving:
            # All replay approvals use the same estimation and cap path
            # as fresh requests before consuming the held bytes.
            scope_replay = existing_pending
            replay_from_directive = intent != Intent.POSITIVE
            forward_body = existing_pending.raw_request_blob
            outcome = None
        elif expired:
            outcome = None  # Expired bytes are never replayed.
        elif intent == Intent.NEGATIVE:
            c_ok, c_reason, _ = store._cancel_hold(
                existing_pending.pending_id,
                revoke_session_approvals=True,
                require_open_transition=True,
                reply_revoke_scope=(session_scope_key, approval_key),
            )
            if not c_ok and c_reason not in (
                "corrupted_hold_headers",
                "corrupted_session_hold_headers",
                "corrupt_expires_at",
            ):
                _audit(
                    cfg,
                    "cancel_race",
                    session_id,
                    decision_str="cancel_race",
                    reason=f"pending_intent_cancel_race:{c_reason}",
                    pending_id=existing_pending.pending_id,
                    projected_tokens=existing_pending.projected_tokens,
                    tip=tip_directive,
                )
                return (
                    _already_settled_outcome(c_reason, existing_pending.pending_id),
                    forward_body,
                    None,
                    None,
                    "",
                    tip_directive,
                    "",
                    False,
                )
            if not c_ok or store._has_corrupt_open_hold(session_id):
                inc_reason = c_reason if not c_ok else "corrupt_open_hold_in_session"
                _audit(
                    cfg,
                    "revocation_incomplete",
                    session_id,
                    decision_str="block",
                    reason=inc_reason,
                    pending_id=existing_pending.pending_id,
                    projected_tokens=existing_pending.projected_tokens,
                    tip=tip_directive,
                )
                return (
                    _cancel_incomplete_outcome(inc_reason, pending_id=existing_pending.pending_id),
                    forward_body,
                    None,
                    None,
                    "",
                    tip_directive,
                    "",
                    False,
                )
            outcome = GuardOutcome(
                kind="cancel",
                response_body=build_cancelled(existing_pending),
                http_status=200,
                pending_id=existing_pending.pending_id,
                audit_event="cancel",
            )
        else:
            outcome = resolve_pending(
                store=store,
                pending=existing_pending,
                intent=intent,
                tip=tip_directive,
                cfg=cfg,
                builders={
                    "cancelled": build_cancelled,
                    "reprompt": build_reprompt,
                    "pending_waiting": build_pending_waiting,
                },
            )
        if outcome is not None:
            write = partial(
                _audit,
                cfg,
                outcome.audit_event or "pending",
                session_id,
                decision_str=outcome.kind,
                reason=f"pending_intent_resolved:{intent.value}",
                pending_id=existing_pending.pending_id,
                projected_tokens=existing_pending.projected_tokens,
                tip=tip_directive,
            )
            if later is None or outcome.kind == "cancel":
                write()
            else:
                later.append(write)
            return outcome, forward_body, None, None, "", tip_directive, "", False
        return (
            None,
            forward_body,
            scope_replay,
            late_pending,
            late_reply_hash,
            tip_directive,
            expired_to_discard,
            replay_from_directive,
        )
    except ImportError:
        # Fallback before the intent parser lands: subsequent requests
        # during a pending block are themselves blocked with a
        # "waiting approval" message.
        _audit(
            cfg,
            "pending_waiting",
            session_id,
            decision_str="block",
            reason="pending_waiting:intent_parser_module_unavailable",
            pending_id=existing_pending.pending_id,
            projected_tokens=existing_pending.projected_tokens,
            tip=tip_directive,
        )
        return (
            GuardOutcome(
                kind="block",
                response_body=build_pending_waiting(existing_pending),
                http_status=402,
                pending_id=existing_pending.pending_id,
                audit_event="pending_waiting",
            ),
            forward_body,
            None,
            None,
            "",
            tip_directive,
            "",
            False,
        )


def _inbound_hold(
    store: PendingStore,
    approvals: ContextApprovals,
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
) -> tuple[Optional[PendingRequest], bool, Optional[TIPDirective], bytes, int]:
    """The hold in scope, whether ``body`` resends its question, and :func:`_strip_inbound`.

    An approval also finds a hold of an earlier version for another model. Such
    a hold is never sent, but its approval gets an answer and is not forwarded.
    """
    subagent = _subagent(headers)
    hold = None if subagent else store.latest_hold(session_id, model=model, headers=headers)
    if hold is None:
        reply = _strip_inbound(body, None, 0)
        if not subagent and _approves(*reply):
            hold = store.earlier_hold(session_id, headers)
        if hold is None:
            return None, False, *reply
    elif approvals.reply_used(scope_key(session_id, model, headers), _question(hold, body)):
        return hold, True, *_strip_inbound(body, hold, 0)
    return (
        hold,
        False,
        *_strip_inbound(
            body, hold, reply_start(body, hold._expired_question or hold.raw_request_blob)
        ),
    )


def _approves(tip: Optional[TIPDirective], stripped: bytes, reply_at: int) -> bool:
    """Whether the reply approves a hold."""
    if tip is not None and (tip.cancel or tip.estimate_only):
        return False
    intent = parse_intent(stripped, reply_at)
    return intent == Intent.POSITIVE or (
        intent != Intent.NEGATIVE and bool(tip and (tip.allow_scope or tip.bypass))
    )


def _strip_inbound(
    body: bytes, hold: Optional[PendingRequest], reply_at: int
) -> tuple[Optional[TIPDirective], bytes, int]:
    """Remove the control directive. Returns it, the body without it and the reply position."""
    tip_directive = None
    forward_body = body
    failure = ""
    try:
        from .tip_header import parse_and_strip_tip_header

        tip_directive, forward_body = parse_and_strip_tip_header(body, reply_at)
        if (
            reply_at
            and hold is not None
            and hold.expires_at <= time.time()
            and not _tip_acts(tip_directive)
            and not (tip_directive and tip_directive.cancel)
            and parse_intent(forward_body, reply_at) == Intent.AMBIGUOUS
        ):
            first, stripped = parse_and_strip_tip_header(forward_body)
            if first is not None and not first.cancel:
                reply_at, tip_directive, forward_body = 0, first, stripped
    except ImportError:
        pass
    except Exception as e:
        failure = type(e).__name__
    _log_failure("TIP header parse", failure)
    return _estimate_alone(tip_directive), forward_body, reply_at


@dataclass(frozen=True)
class _ReplayLimits:
    """Inputs for checking a wrapped replay without consuming the approval."""

    cfg: SpendGuardConfig
    session_id: str
    headers: dict[str, str]
    tip_directive: Optional[TIPDirective]


@dataclass(frozen=True)
class _EvaluatorBodies:
    """The bodies that a replaced ``evaluate`` may send instead of the scanned one."""

    stripped: bytes
    held: Optional[PendingRequest]
    # The one that the built-in ``evaluate`` would admit for this request, or
    # None for the scanned body. The proxy checks it before an approval is used.
    expected: Optional[bytes]
    limits: _ReplayLimits
    local_reply: bool = False
    released: list[str] = field(default_factory=list)
    control: Optional[bytes] = field(default=None, repr=False)

    @property
    def is_estimate(self) -> bool:
        """Whether the request only asks for an estimate, so nothing may be sent or saved."""
        tip = self.limits.tip_directive
        return tip is not None and tip.estimate_only

    @property
    def is_control(self) -> bool:
        """Whether the request answers a hold or asks for an estimate."""
        return self.is_estimate or (
            self.held is not None and (self.expected is not None or self.local_reply)
        )

    def after_strip(self, original: bytes, transformed: bytes) -> _EvaluatorBodies:
        """Keep a control reply private to the built-in evaluator for this hold.

        The final model can find a hold that the inbound model did not see.
        Only the scanned, transformed body and an approved hold are candidates
        for forwarding. The original provides the directive and reply identity.
        """
        return replace(
            self,
            stripped=transformed,
            expected=self.expected if self.held is not None else None,
            control=original if self.is_control else None,
        )

    def run(
        self,
        evaluate: Any,
        body: bytes,
        model: str,
        session_id: str,
        headers: dict[str, str],
        **kwargs: Any,
    ) -> Any:
        """Call ``evaluate`` and note the holds that the built-in guard releases in it.

        The built-in one decides this request, whatever a wrapper passes to it.
        """
        request = self.control if self.control is not None else body
        token = _REPLACED.set(((request, model, session_id, dict(headers)), self.released))
        try:
            return evaluate(body, model, session_id, headers, **kwargs)
        finally:
            _REPLACED.reset(token)

    def is_approved_hold(self, chosen: bytes) -> bool:
        """Whether ``chosen`` is the held request and the built-in guard released it."""
        held = self.held
        return (
            held is not None
            and chosen == held.raw_request_blob
            and held.pending_id in self.released
        )


def _directive_usage(
    approvals: ContextApprovals,
    session_id: str,
    subagent: str,
    approval_key: str,
    session_scope_key: str,
    body: bytes,
    reply_at: int,
) -> tuple[str, bool, bool]:
    """Return the turn, whether text was added and whether the turn was used."""
    if session_id:
        turn = subagent + approval_turn(body, reply_at)
        added = approvals.text_added_readonly(session_scope_key, turn, approval_turn(body))
    else:
        turn, added = subagent + approval_fingerprint(body), False
    return turn, added, approvals.reply_used(approval_key, turn)


def _evaluator_bodies(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
) -> _EvaluatorBodies:
    """Find what a replaced ``evaluate`` may send, without a change to a guard row.

    Uses the hold lookup and the directive removal of :func:`prepare_inbound`.
    """
    # Match prepare_inbound. With durable reservations the proxy supplies
    # the preflight config and the accounting store previews the rolling caps.
    cfg = config or replace(load_config(), reservations_enabled=False)
    if not cfg.enabled:
        limits = _ReplayLimits(cfg, session_id, headers, None)
        return _EvaluatorBodies(_strip_inbound(body, None, 0)[1], None, None, limits)
    store = PendingStore(cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    hold, resent, tip, stripped, reply_at = _inbound_hold(
        store, approvals, body, model, session_id, headers
    )
    if hold is not None and (hold.status != "pending" or hold.expires_at <= time.time()):
        hold = None
    expected = None
    local_reply = False
    if hold is None:
        if stripped != body and not (tip and (tip.cancel or tip.estimate_only)):
            expected = stripped
        # A wrapped evaluator sees the stripped fresh request. Do not copy
        # an already spent reply's explicit skip into a new hold of that turn.
        if tip and tip.reroute_skip and _one_request_tip(tip):
            _, added, used = _directive_usage(
                approvals,
                session_id,
                _subagent(headers),
                scope_key(session_id, model, headers),
                scope_key(session_id, "", headers),
                body,
                reply_at,
            )
            if added or used:
                tip = _without_approval(tip)
    else:
        # Match _resolve_pending_step. A final negative text block withdraws
        # an earlier affirmative in the same merged turn.
        local_reply = (
            bool(tip and (tip.cancel or tip.estimate_only))
            or parse_intent(stripped, reply_at) == Intent.NEGATIVE
            or parse_intent(stripped, 1) == Intent.NEGATIVE
        )
        if not local_reply and not resent and _approves(tip, stripped, reply_at):
            expected = hold.raw_request_blob
    limits = _ReplayLimits(cfg, session_id, headers, tip)
    return _EvaluatorBodies(stripped, hold, expected, limits, local_reply=local_reply)


def prepare_inbound(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
    _spent: Optional[list[bool]] = None,
) -> InboundGuardResult:
    """Phase 1: inbound control resolution on the raw client body.

    Strips ``[TPK:]`` control directives and handles pure terminal control
    short-circuits (disabled passthrough, cancel, reprompt, pending_waiting,
    inbound anti-loop). Once initial SQLite schema creation has run, any request
    that continues to Phase 2 (Reroute / transforms / final outbound DLP)
    performs zero guard row mutations in Phase 1 — expiry sweeps, deferred
    cancellations, turn-dedup commits, grant mutations, hold consumption, and
    rolling-cap admission all defer to Phase 3 ``admit_final``.
    """
    spent = _spent if _spent is not None else []
    cfg = config or replace(load_config(), reservations_enabled=False)

    # Disabled → forward unchanged. This is the soft-launch path.
    if not cfg.enabled:
        return InboundGuardResult(outcome=GuardOutcome.passthrough(body))

    store = PendingStore(cfg.audit_db_path)
    subagent = _subagent(headers)
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, model, headers)
    session_scope_key = scope_key(session_id, "", headers)
    existing_pending, resent, tip_directive, forward_body, reply_at = _inbound_hold(
        store, approvals, body, model, session_id, headers
    )
    any_no = bool(existing_pending and existing_pending.expires_at > time.time())
    if subagent and _tip_acts(tip_directive):
        tip_directive = _without_approval(tip_directive)
        spent.append(True)

    # [TPK: cancel] — terminal cancel revokes all model grants in this
    # session/principal scope and discards any pending hold (including
    # cross-model holds). When cancel carries additional message text that
    # continues to Phase 2, defer revocation to Phase 3 so a DLP/Reroute
    # refusal still mutates zero guard state.
    deferred_cancel = False
    if tip_directive is not None and tip_directive.cancel and not tip_directive.estimate_only:
        existing = existing_pending
        if not subagent and existing is None:
            existing = store.latest_hold(session_id, headers=headers)
            if existing is None:
                existing = store.latest_hold(session_id, model=model, headers={})
        if not resent and (existing or tip_directive.bare):
            cancel_lost_race = False
            cancel_race_reason = ""
            cancel_incomplete = False
            cancel_incomplete_reason = ""
            if not subagent:
                if existing is not None:
                    c_ok, c_reason, _ = store._cancel_hold(
                        existing.pending_id,
                        revoke_session_approvals=True,
                        require_open_transition=True,
                        reply_revoke_scope=(session_scope_key, approval_key),
                    )
                    if not c_ok and c_reason not in (
                        "corrupted_hold_headers",
                        "corrupted_session_hold_headers",
                        "corrupt_expires_at",
                    ):
                        cancel_lost_race = True
                        cancel_race_reason = c_reason
                    else:
                        if not c_ok:
                            cancel_incomplete = True
                            cancel_incomplete_reason = c_reason
                        elif store._has_corrupt_open_hold(session_id):
                            cancel_incomplete = True
                            cancel_incomplete_reason = "corrupt_open_hold_in_session"
                        if not cancel_incomplete:
                            store.discard_expired(session_id, keep_id=existing.pending_id)
                else:
                    corrupted = approvals.revoke_session(
                        session_scope_key, approval_key, session_id=session_id
                    )
                    if store._has_corrupt_open_hold(session_id):
                        cancel_incomplete = True
                        cancel_incomplete_reason = "corrupt_open_hold_in_session"
                    elif corrupted > 0:
                        cancel_incomplete = True
                        cancel_incomplete_reason = "corrupted_session_hold_headers"
                    if not cancel_incomplete:
                        store.discard_expired(session_id, keep_id="")
            if cancel_lost_race:
                _audit(
                    cfg,
                    "cancel_race",
                    session_id,
                    decision_str="cancel_race",
                    reason=f"tip_directive_cancel:{cancel_race_reason}",
                    pending_id=existing.pending_id if existing else "",
                    projected_tokens=existing.projected_tokens if existing else 0,
                    tip=tip_directive,
                )
                if tip_directive.bare and existing is not None:
                    return InboundGuardResult(
                        outcome=_already_settled_outcome(cancel_race_reason, existing.pending_id)
                    )
                if not subagent:
                    deferred_cancel = True
                tip_directive = _without_approval(tip_directive)
                spent.append(True)
            elif cancel_incomplete:
                _audit(
                    cfg,
                    "revocation_incomplete",
                    session_id,
                    decision_str="block",
                    reason=cancel_incomplete_reason,
                    pending_id=existing.pending_id if existing else "",
                    projected_tokens=existing.projected_tokens if existing else 0,
                    tip=tip_directive,
                )
                return InboundGuardResult(
                    outcome=_cancel_incomplete_outcome(
                        cancel_incomplete_reason,
                        pending_id=existing.pending_id if existing else None,
                    )
                )
            else:
                _audit(
                    cfg,
                    "cancel",
                    session_id,
                    decision_str="cancel",
                    reason="tip_directive_cancel",
                    pending_id=existing.pending_id if existing else "",
                    projected_tokens=existing.projected_tokens if existing else 0,
                    tip=tip_directive,
                )
                return InboundGuardResult(
                    outcome=GuardOutcome(
                        kind="cancel",
                        response_body=build_cancelled(existing),
                        http_status=200,
                        pending_id=existing.pending_id if existing else None,
                        audit_event="cancel",
                    )
                )
        if not subagent:
            deferred_cancel = True
        tip_directive = _without_approval(tip_directive)
        spent.append(True)

    if (
        not subagent
        and existing_pending is None
        and not _estimate_only(tip_directive)
        and parse_intent(forward_body) == Intent.NEGATIVE
    ):
        existing_pending = store.latest_hold(session_id, model=model, headers={})
        if existing_pending is None and store._has_corrupt_open_hold(session_id):
            approvals.revoke_session(session_scope_key, approval_key, session_id=session_id)
            _audit(
                cfg,
                "revocation_incomplete",
                session_id,
                decision_str="block",
                reason="corrupt_open_hold_in_session",
                pending_id="",
                projected_tokens=0,
                tip=tip_directive,
            )
            return InboundGuardResult(
                outcome=_cancel_incomplete_outcome("corrupt_open_hold_in_session", pending_id=None)
            )

    # Read-only directive turn-dedup check in Phase 1 (commits strictly in
    # Phase 3). For persistent grants (`15m`/`session`), defer the `used &&
    # !active(final_approval_key)` check to Phase 3 where `final_model` is
    # known so a model-switching transform never drops an active grant.
    tip_turn = directive_turn = ""
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        directive_turn, added, used = _directive_usage(
            approvals, session_id, subagent, approval_key, session_scope_key, body, reply_at
        )
        if added or (not persistent and used):
            tip_directive = None if used else _without_approval(tip_directive)
            directive_turn = ""
            spent.append(True)
        elif not persistent:
            tip_turn = directive_turn

    # Inbound anti-loop dedup (fast path for untransformed byte-identical retries).
    h = hash_request(forward_body, model)
    recent = (
        None
        if subagent
        else store.recent_block_by_hash(h, within_seconds=30.0, session_id=session_id)
    )
    if (
        recent is not None
        and recent.status in ("pending", "expired", "discarded")
        and recent.expires_at > time.time()
        and scope_key(session_id, recent.model, recent.raw_request_headers) == approval_key
        and not _tip_acts(tip_directive)
    ):
        _audit(
            cfg,
            "anti_loop_hit",
            session_id,
            decision_str="block",
            reason="anti_loop_cache_hit:recent_block_same_request_hash",
            pending_id=recent.pending_id,
            projected_tokens=recent.projected_tokens,
            tip=tip_directive,
        )
        return InboundGuardResult(
            outcome=GuardOutcome(
                kind="block",
                response_body=_repeat_block(recent),
                http_status=402,
                pending_id=recent.pending_id,
                audit_event="anti_loop_hit",
            )
        )

    scope_replay = None
    late_pending = None
    late_reply_hash = ""
    expired_to_discard = ""
    replay_from_directive = False
    if existing_pending is not None:
        (
            short_outcome,
            forward_body,
            scope_replay,
            late_pending,
            late_reply_hash,
            tip_directive,
            expired_to_discard,
            replay_from_directive,
        ) = _resolve_pending_step(
            store=store,
            approvals=approvals,
            cfg=cfg,
            existing_pending=existing_pending,
            raw_body=body,
            forward_body=forward_body,
            model=model,
            session_id=session_id,
            approval_key=approval_key,
            session_scope_key=session_scope_key,
            reply_at=reply_at,
            any_no=any_no,
            resent=resent,
            tip_directive=tip_directive,
            directive_turn=directive_turn,
            spent=spent,
            request_hash=h,
            defer_expired_discard=True,
        )
        if short_outcome is not None:
            return InboundGuardResult(outcome=short_outcome)

    return InboundGuardResult(
        context=InboundGuardContext(
            cfg=cfg,
            raw_body=body,
            forward_body=forward_body,
            inbound_model=model,
            session_id=session_id,
            headers=dict(headers),
            subagent=subagent,
            tip_directive=tip_directive,
            tip_turn=tip_turn,
            directive_turn=directive_turn,
            spent=bool(spent),
            scope_replay=scope_replay,
            late_pending=late_pending,
            late_reply_hash=late_reply_hash,
            reply_at=reply_at,
            existing_pending_id=existing_pending.pending_id if existing_pending else "",
            expired_to_discard=expired_to_discard,
            replay_from_directive=replay_from_directive,
            deferred_cancel=deferred_cancel,
            resent_hold=resent,
        )
    )


def resolve_cross_model_hold(
    ctx: InboundGuardContext,
    final_model: str,
    final_body: bytes,
    *,
    later: Optional[list[Callable[[], None]]] = None,
) -> InboundGuardResult:
    """Phase 2b: cross-model hold lookup BEFORE final outbound DLP.

    Runs ONLY when transforms switched the model (``final_model != ctx.inbound_model``)
    and Phase 1 found no hold on ``inbound_model``. Read-only on its continuation
    path (terminal ``cancel`` / expired-hold ``NEGATIVE`` short-circuits discard
    the hold and revoke grants immediately, matching Phase 1). Resolving the held
    replay payload BEFORE final outbound DLP guarantees:
      - outbound DLP scans the actual replayed bytes ONCE, and
      - a DLP 403 block never consumes a hold or creates a persistent grant.

    With ``later``, the audit row of a question goes there. The caller writes it
    when it answers with the question, and not when a limit answers instead.
    """
    cfg = ctx.cfg
    if (
        not cfg.enabled
        or final_model == ctx.inbound_model
        or ctx.subagent
        or ctx.scope_replay is not None
        or ctx.late_pending is not None
        or ctx.existing_pending_id
    ):
        return InboundGuardResult(context=ctx)

    store = PendingStore(cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    session_id = ctx.session_id
    headers = ctx.headers
    approval_key = scope_key(session_id, final_model, headers)
    session_scope_key = scope_key(session_id, "", headers)

    model_pending = store.latest_hold(session_id, model=final_model, headers=headers)
    if (
        model_pending is None
        and not _estimate_only(ctx.tip_directive)
        and parse_intent(ctx.forward_body) == Intent.NEGATIVE
    ):
        model_pending = store.latest_hold(session_id, model=final_model, headers={})
    if model_pending is None:
        return InboundGuardResult(context=ctx)

    held_question = model_pending._expired_question or model_pending.raw_request_blob
    reply_at = reply_start(ctx.raw_body, held_question)
    resent = approvals.reply_used(approval_key, _question(model_pending, ctx.raw_body))
    if resent:
        reply_at = 0
    any_no = bool(model_pending.expires_at > time.time())
    inbound_fwd = ctx.forward_body
    tip_directive = ctx.tip_directive
    cross_merged_directive: Optional[TIPDirective] = None
    cross_merged_held_blob: bytes | _Question = b""
    if reply_at:
        try:
            from .tip_header import parse_and_strip_tip_header

            merged_dir, merged_fwd = parse_and_strip_tip_header(ctx.raw_body, reply_at)
            if merged_dir is not None and merged_fwd != ctx.raw_body:
                tip_directive = merged_dir
                inbound_fwd = merged_fwd
                cross_merged_directive = merged_dir
                cross_merged_held_blob = held_question
                tip_directive = _estimate_alone(merged_dir)
            else:
                tip_directive = None
                inbound_fwd = ctx.forward_body
            if (
                model_pending.expires_at <= time.time()
                and not _tip_acts(tip_directive)
                and not (tip_directive and tip_directive.cancel)
                and parse_intent(inbound_fwd, reply_at) == Intent.AMBIGUOUS
            ):
                if cross_merged_directive is not None:
                    first, stripped = parse_and_strip_tip_header(inbound_fwd)
                else:
                    first, _ = parse_and_strip_tip_header(ctx.raw_body)
                    stripped = ctx.forward_body
                if first is not None and not first.cancel:
                    reply_at, tip_directive, inbound_fwd = 0, _estimate_alone(first), stripped
        except Exception:
            pass

    # When reply_at > 0, Phase 2b is evaluating a fresh merged reply segment
    # rather than an earlier directive at block 0, so do not inherit Phase 1's
    # block-0 spent flag.
    spent_list: list[bool] = [] if reply_at else ([True] if ctx.spent else [])
    cross_directive_turn = ctx.directive_turn
    cross_tip_turn = ctx.tip_turn
    if reply_at:
        persistent_cross = tip_directive is not None and tip_directive.allow_scope in (
            "15m",
            "session",
        )
        if persistent_cross or _one_request_tip(tip_directive):
            if session_id:
                cross_directive_turn = ctx.subagent + approval_turn(ctx.raw_body, reply_at)
                added_cross = approvals.text_added_readonly(
                    session_scope_key, cross_directive_turn, approval_turn(ctx.raw_body)
                )
            else:
                cross_directive_turn = ctx.subagent + approval_fingerprint(ctx.raw_body)
                added_cross = False
            used_cross = approvals.reply_used(approval_key, cross_directive_turn)
            if added_cross or (not persistent_cross and used_cross):
                tip_directive = None if used_cross else _without_approval(tip_directive)
                cross_directive_turn = ""
                cross_tip_turn = ""
                spent_list.append(True)
            elif not persistent_cross:
                cross_tip_turn = cross_directive_turn
        else:
            cross_directive_turn = ""
            cross_tip_turn = ""

    (
        short_outcome,
        resolved_body,
        scope_replay,
        late_pending,
        late_reply_hash,
        tip_directive,
        expired_to_discard,
        replay_from_directive,
    ) = _resolve_pending_step(
        store=store,
        approvals=approvals,
        cfg=cfg,
        existing_pending=model_pending,
        raw_body=ctx.raw_body,
        forward_body=inbound_fwd,
        model=final_model,
        session_id=session_id,
        approval_key=approval_key,
        session_scope_key=session_scope_key,
        reply_at=reply_at,
        any_no=any_no,
        resent=resent,
        tip_directive=tip_directive,
        directive_turn=cross_directive_turn,
        spent=spent_list,
        request_hash=hash_request(final_body, final_model),
        defer_expired_discard=True,
        later=later,
    )
    if short_outcome is not None:
        return InboundGuardResult(outcome=short_outcome)

    return InboundGuardResult(
        context=replace(
            ctx,
            forward_body=(
                resolved_body
                if (scope_replay is not None or resolved_body != ctx.forward_body)
                else ctx.forward_body
            ),
            tip_directive=tip_directive,
            tip_turn=cross_tip_turn,
            directive_turn=cross_directive_turn,
            spent=bool(spent_list),
            scope_replay=scope_replay,
            late_pending=late_pending,
            late_reply_hash=late_reply_hash,
            reply_at=reply_at,
            existing_pending_id=model_pending.pending_id,
            expired_to_discard=expired_to_discard or ctx.expired_to_discard,
            replay_from_directive=replay_from_directive,
            resent_hold=resent,
            cross_merged_directive=cross_merged_directive,
            cross_merged_held_blob=cross_merged_held_blob,
        )
    )


def _agent(headers: Optional[dict[str, str]]) -> str:
    """The agent that the request names, or ""."""
    for name, value in (headers or {}).items():
        if str(name).lower() == "x-tokenpak-agent":
            return str(value).strip().lower()
    return ""


def _rolling_cap_check(
    cfg: SpendGuardConfig,
    headers: Optional[dict[str, str]],
    est: RiskEstimate,
) -> Optional[dict[str, Any]]:
    """Arguments of the rolling-cap check for this request, or None without a cap."""
    from .rolling_caps import RollingCapsConfig

    agent_id = _agent(headers)
    # A request without the header has no agent to charge, so only the
    # fleet caps can restrain it, and only those that the operator set.
    # With durable reservations the store checks such a request itself.
    fleet_caps = {
        name: cfg.fleet_cap(name, tagged=bool(agent_id))
        for name in ("max_cost_usd", "max_tokens_total", "max_cache_read_tokens")
    }
    if not cfg.rolling_caps_enabled or not (
        agent_id or (not cfg.reservations_enabled and any(cap > 0 for cap in fleet_caps.values()))
    ):
        return None
    if cfg.has_user_limit(tagged=bool(agent_id), rolling_only=True):
        from .session_state import require_recording

        require_recording()
    return {
        "agent_id": agent_id,
        "projected_cost_usd": float(est.projected_cost_usd),
        "projected_input_tokens": int(est.projected_input_tokens),
        "projected_output_tokens": int(est.projected_output_tokens),
        # Estimator doesn't directly project cache_read; use ratio
        # from est.cache_hit_ratio applied to projected_input_tokens
        # as a conservative estimate.
        "projected_cache_read_tokens": int(
            est.projected_input_tokens * float(getattr(est, "cache_hit_ratio", 0.0) or 0.0)
        ),
        "config": RollingCapsConfig(
            enabled=cfg.rolling_caps_enabled,
            window_seconds=cfg.rolling_caps_window_seconds,
            per_agent_max_cost_usd=cfg.rolling_caps_per_agent_max_cost_usd,
            per_agent_max_tokens_total=cfg.rolling_caps_per_agent_max_tokens_total,
            per_agent_max_cache_read_tokens=cfg.rolling_caps_per_agent_max_cache_read_tokens,
            per_fleet_max_cost_usd=fleet_caps["max_cost_usd"],
            per_fleet_max_tokens_total=int(fleet_caps["max_tokens_total"]),
            per_fleet_max_cache_read_tokens=int(fleet_caps["max_cache_read_tokens"]),
        ),
    }


def _refuse_rolling_cap(
    cfg: SpendGuardConfig,
    session_id: str,
    breach: "CapBreach",
    est: RiskEstimate,
    tip: Optional[TIPDirective],
    *,
    prior_count: int | None = None,
) -> GuardOutcome:
    """Audit and return the refusal of a rolling cap."""
    from .block_response import build_rolling_cap_block

    reason = f"rolling_cap_breach:{breach.cap_dimension}"
    _audit(
        cfg,
        "rolling_cap_block",
        session_id,
        decision_str="rolling_cap_block",
        reason=reason,
        projected_cost=est.projected_cost_usd,
        projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
        tip=tip,
    )
    # Keep the 1-arg call when neither an allowance nor a prior count exists so
    # callers or tests that stub ``build_rolling_cap_block(breach)`` remain compatible.
    response_body = (
        build_rolling_cap_block(breach, risk=est, prior_count=prior_count)
        if est.unreadable_input_tokens or prior_count is not None
        else build_rolling_cap_block(breach)
    )
    return GuardOutcome(
        kind="block",
        response_body=response_body,
        http_status=402,
        decision=PreflightDecision(
            decision="block", reason=reason, requires_approval=False, risk=est
        ),
        audit_event="rolling_cap_block",
    )


def _refuse_limit(
    cfg: SpendGuardConfig,
    session_id: str,
    decision: PreflightDecision,
    est: RiskEstimate,
    tip: Optional[TIPDirective],
    *,
    prior_count: int | None = None,
) -> GuardOutcome:
    """Audit and return the refusal of a hard stop or of a cap without approval."""
    hard = decision.decision == "hard_block"
    kind: OutcomeKind = "hard_block" if hard else "block"
    _audit(
        cfg,
        kind,
        session_id,
        decision_str=kind,
        reason=decision.reason,
        projected_cost=est.projected_cost_usd,
        projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
        tip=tip,
    )
    return GuardOutcome(
        kind=kind,
        response_body=build_hard_block(decision, prior_count=prior_count)
        if hard
        else build_block(decision, prior_count=prior_count),
        http_status=402,
        decision=decision,
        audit_event=kind,
    )


def _session_spend(cfg: SpendGuardConfig, session_id: str) -> float:
    """The recorded spend for the session cap. Raises when it is not known."""
    from .session_state import require_recording, session_cumulative_cost

    require_recording()
    return session_cumulative_cost(session_id, window_seconds=cfg.session_window_seconds)


def _refuse_unmeasured(
    cfg: SpendGuardConfig,
    session_id: str,
    limit: str,
    exc: Exception,
    est: RiskEstimate,
    tip: Optional[TIPDirective],
) -> GuardOutcome:
    """Audit and return the refusal of a limit of the user that cannot be measured."""
    from . import _unmeasured_outcome

    outcome = _unmeasured_outcome(limit, exc)
    _audit(
        cfg,
        "limit_unmeasurable",
        session_id,
        decision_str="block",
        reason=f"limit_unmeasurable:{limit}:{type(exc).__name__}",
        projected_cost=est.projected_cost_usd,
        projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
        tip=tip,
    )
    return outcome


def _rolling_cap_fault(
    cfg: SpendGuardConfig,
    headers: dict[str, str],
    session_id: str,
    exc: Exception,
    est: RiskEstimate,
    tip: Optional[TIPDirective],
) -> Optional[GuardOutcome]:
    """The refusal after an error in the rolling check, or None to go on.

    A request goes on without the check only when no rolling cap of the user
    applies to it.
    """
    log_safely(_log.warning, "spend_guard: rolling-cap check failed: %s", type(exc).__name__)
    if not cfg.has_user_limit(tagged=bool(_agent(headers)), rolling_only=True):
        return None
    return _refuse_unmeasured(cfg, session_id, _ROLLING_CAPS, exc, est, tip)


def _commit_cancel(ctx: InboundGuardContext, approvals: ContextApprovals, final_model: str) -> None:
    """Carry out the ``cancel`` that Phase 1 left for the end of the request."""
    if ctx.deferred_cancel and not ctx.subagent:
        approvals.revoke_session(
            scope_key(ctx.session_id, "", ctx.headers),
            scope_key(ctx.session_id, final_model, ctx.headers),
            session_id=ctx.session_id,
        )


def mandatory_refusal(
    ctx: InboundGuardContext | _ReplayLimits | None,
    final_body: bytes,
    final_model: str,
    *,
    accounting: "RequestAccounting",
    headers: Any,
    request_id: str,
) -> Optional[GuardOutcome]:
    """The refusal of a limit that no approval can release, or None.

    Covers the hard stops, the rolling caps, the session cap and the durable
    caps. A ``cancel`` of the request is carried out first, whatever the answer
    is. Apart from that nothing changes while the answer is None: no spend is
    registered or reserved, no approval, hold or session mapping is touched and
    no audit row is written. A request that goes on still needs
    :func:`admit_final`. A refusal is final and writes its audit row.
    """
    from .audit import write_audit

    if isinstance(ctx, InboundGuardContext) and ctx.cfg.enabled and ctx.deferred_cancel:
        store = PendingStore(ctx.cfg.audit_db_path)
        _commit_cancel(ctx, ContextApprovals(store.path), final_model)

    est: Optional[RiskEstimate] = None
    decision: Optional[PreflightDecision] = None
    prior_count: int | None = None
    if ctx is not None and ctx.cfg.enabled:
        from ._context_window import get_model_max_context
        from .rolling_caps import _preview_rolling_caps

        cfg, tip = ctx.cfg, ctx.tip_directive
        projection = project_or_none(final_body, final_model, ctx.session_id)
        est = _estimate_anchored(final_body, final_model, projection)
        prior_count = projection.counted_tokens if projection else None
        breach = None
        try:
            cap_check = _rolling_cap_check(cfg, ctx.headers, est)
            if cap_check is not None:
                breach = _preview_rolling_caps(ctx.session_id, **cap_check)
        except Exception as exc:
            fault = _rolling_cap_fault(cfg, ctx.headers, ctx.session_id, exc, est, tip)
            if fault is not None:
                return fault
        if breach is not None:
            return _refuse_rolling_cap(
                cfg, ctx.session_id, breach, est, tip, prior_count=prior_count
            )
        running = 0.0
        if cfg.session_block_cost_usd > 0:
            try:
                running = _session_spend(cfg, ctx.session_id)
            except Exception as exc:
                return _refuse_unmeasured(cfg, ctx.session_id, _SESSION_CAP, exc, est, tip)
        decision = decide(
            est,
            cfg,
            tip=tip,
            session_running_cost_usd=running,
            model_max_context_tokens=get_model_max_context(final_model),
        )
        estimate_only = tip is not None and tip.estimate_only
        if decision.decision == "hard_block" or (
            decision.decision == "block" and not decision.requires_approval and not estimate_only
        ):
            return _refuse_limit(cfg, ctx.session_id, decision, est, tip, prior_count=prior_count)
        if estimate_only:
            return None  # Admission answers with the estimate and sends nothing.
    refusal = accounting.admit(
        final_body,
        final_model,
        request_id,
        headers,
        precomputed_estimate=est,
        precomputed_decision=decision,
        prior_count=prior_count,
        preview=True,
    )
    if refusal is None:
        return None
    risk = est or (refusal.decision.risk if refusal.decision is not None else None)
    # Without reservations the accounting does not read the config.
    config = accounting.config if accounting.store is not None else load_config()
    write_audit(
        config.audit_db_path,
        event_type=refusal.audit_event or refusal.kind,
        session_id=accounting.session_id,
        decision_str=refusal.kind,
        reason=refusal.decision.reason if refusal.decision else "durable_cap_breach",
        projected_cost=risk.projected_cost_usd if risk else None,
        projected_tokens=(
            int(risk.projected_input_tokens) + int(risk.projected_output_tokens) if risk else None
        ),
        tip=ctx.tip_directive if ctx is not None else None,
    )
    return refusal


def admit_final(
    ctx: InboundGuardContext,
    final_body: bytes,
    final_model: str,
    *,
    target_url: str = "",
) -> GuardOutcome:
    """Phase 3: single authoritative post-transform cost admission.

    Runs ONCE on the final post-transform, post-DLP ``(final_body, final_model)``:
    performs deferred expiry sweeps and cancellations, commits directive turn
    tracking, runs post-transform anti-loop dedup, estimates, checks rolling &
    session caps (with guaranteed ticket cancellation on any exception),
    redeems/creates persistent grants strictly under ``final_model``, claims
    approvals and consumes live holds atomically inside one transaction, and
    atomically stores post-transform bytes + block response + anti-self-approval
    question record on 402 hold.
    """
    spent: list[bool] = [True] if ctx.spent else []
    outcome = _admit_final(
        ctx,
        final_body,
        final_model,
        target_url=target_url,
        _spent=spent,
    )
    if spent and outcome.kind in ("forward", "forward_modified", "replay"):
        outcome.tip_spent = True
    return outcome


def _admit_final(
    ctx: InboundGuardContext,
    final_body: bytes,
    final_model: str,
    *,
    target_url: str,
    _spent: list[bool],
) -> GuardOutcome:
    cfg = ctx.cfg
    if not cfg.enabled:
        return GuardOutcome.passthrough(final_body)

    session_id = ctx.session_id
    headers = ctx.headers
    subagent = ctx.subagent
    store = PendingStore(cfg.audit_db_path)
    if not _estimate_only(ctx.tip_directive):  # an estimate changes no hold
        _maybe_expire_pending(store)
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, final_model, headers)
    session_scope_key = scope_key(session_id, "", headers)

    tip_directive = ctx.tip_directive
    tip_turn = ctx.tip_turn
    directive_turn = ctx.directive_turn
    scope_replay = ctx.scope_replay
    late_pending = ctx.late_pending
    late_reply_hash = ctx.late_reply_hash
    earlier_hold_expired = False
    eval_body = final_body
    reply_at = ctx.reply_at

    # Execute deferred Phase 1 maintenance writes now that Phase 2 (Reroute /
    # transforms / final outbound DLP) has succeeded.
    _commit_cancel(ctx, approvals, final_model)
    if ctx.expired_to_discard:
        store.discard(ctx.expired_to_discard)
    if not subagent and not _estimate_only(tip_directive):
        keep_id = (
            scope_replay.pending_id
            if scope_replay is not None
            else (late_pending.pending_id if late_pending is not None else "")
        )
        store.discard_expired(session_id, keep_id=keep_id)

    # Commit directive turn-dedup tracking and enforce final_model approval_key.
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        if session_id:
            directive_turn = directive_turn or (subagent + approval_turn(ctx.raw_body, reply_at))
            added = approvals.text_added(
                session_scope_key, directive_turn, approval_turn(ctx.raw_body)
            )
        else:
            directive_turn = directive_turn or (subagent + approval_fingerprint(ctx.raw_body))
            added = False
        used = approvals.reply_used(approval_key, directive_turn)
        if added or used and not (persistent and approvals.active(approval_key)):
            tip_directive = None if used else _without_approval(tip_directive)
            directive_turn = ""
            tip_turn = ""
            _spent.append(True)
            # If Phase 1/2b authorized replay strictly from this now-spent
            # directive (not from an explicit human POSITIVE reply), refuse to
            # consume the hold without a valid claim.
            if scope_replay is not None and ctx.replay_from_directive:
                return _held_response(scope_replay)
        elif not persistent:
            tip_turn = directive_turn

    # Unconditional post-transform anti-loop dedup (also protects Phase 3
    # retries from inserting duplicate holds for identical bodies/models).
    if scope_replay is None and not subagent and not _tip_acts(tip_directive):
        post_hash = hash_request(eval_body, final_model)
        recent = store.recent_block_by_hash(post_hash, within_seconds=30.0, session_id=session_id)
        if (
            recent is not None
            and recent.status in ("pending", "expired", "discarded")
            and recent.expires_at > time.time()
            and scope_key(session_id, recent.model, recent.raw_request_headers) == approval_key
        ):
            _audit(
                cfg,
                "anti_loop_hit",
                session_id,
                decision_str="block",
                reason="anti_loop_cache_hit:recent_block_same_request_hash",
                pending_id=recent.pending_id,
                projected_tokens=recent.projected_tokens,
                tip=tip_directive,
            )
            return GuardOutcome(
                kind="block",
                response_body=_repeat_block(recent),
                http_status=402,
                pending_id=recent.pending_id,
                audit_event="anti_loop_hit",
            )

    def _evaluate_after_lost_claim() -> GuardOutcome:
        # Another request of this turn claimed its one-request directive first.
        # For replay requests, Phase 2 ran transforms/DLP on the held payload
        # rather than the fresh turn, so never forward an untransformed or
        # unscanned fresh body; return a non-forward block (held or expired)
        # asking the client to resend cleanly.
        _spent.append(True)
        if scope_replay is not None:
            if scope_replay.expires_at <= time.time():
                _audit(
                    cfg,
                    "pending_expired",
                    session_id,
                    decision_str="block",
                    reason="pending_hold_expired",
                    pending_id=scope_replay.pending_id,
                )
                return _expired_hold_response(scope_replay)
            return _held_response(scope_replay)
        stripped_ctx = replace(
            ctx,
            tip_directive=None,
            tip_turn="",
            directive_turn="",
            spent=True,
            scope_replay=None,
            late_pending=None,
            late_reply_hash="",
            replay_from_directive=False,
            deferred_cancel=False,
            expired_to_discard="",
        )
        return _admit_final(
            stripped_ctx,
            final_body,
            final_model,
            target_url=target_url,
            _spent=_spent,
        )

    # ── Estimate + decide (strictly on final post-transform body & model)
    model = final_model
    forward_body = eval_body
    body = ctx.raw_body
    try:
        projection = project_or_none(forward_body, model, session_id)
        est = _estimate_anchored(forward_body, model, projection)
        prior_count = projection.counted_tokens if projection else None
    except Exception as e:
        from . import _fail_closed_outcome

        _log.warning("spend_guard: estimator failure (blocked): %s", type(e).__name__)
        return _fail_closed_outcome(e)

    if late_pending is not None:
        from ._context_window import get_model_max_context

        window = get_model_max_context(model)
        expired_input = late_pending.projected_input_tokens
        if expired_input is None:
            expired_input = late_pending.projected_tokens
        if window and est.projected_input_tokens <= expired_input + window * 0.1:
            tip_directive = tip_directive or TIPDirective(allow_scope="once")
        else:
            earlier_hold_expired = True
            approvals.remember_reply(approval_key, late_reply_hash)
            tip_directive = None

    # ── Rolling/cumulative caps (2026-05-15 post-incident P0).
    # Records the session→agent mapping for future per-agent lookups,
    # then evaluates per-agent and per-fleet rolling caps. If any cap
    # would be exceeded by this request's projected cost, return a
    # block regardless of approval. Per-session caps continue
    # to evaluate downstream — rolling caps SUPPLEMENT them.
    #
    # Admission accounting: when the cap check passes, the request's
    # projected spend is registered as in-flight (process-local counter)
    # so concurrent requests can't all pass against the same frozen
    # usage snapshot. The ticket rides on the forward outcome and is
    # settled by the proxy once the actual cost is recorded; any
    # non-forward exit below cancels it immediately.
    admission_ticket: Optional[str] = None
    cap_failure: Optional[Exception] = None

    def _cancel_admission() -> None:
        nonlocal admission_ticket
        if admission_ticket:
            try:
                from .rolling_caps import settle_pending_spend

                settle_pending_spend(admission_ticket)
            except Exception:
                pass
            admission_ticket = None

    try:
        from .rolling_caps import (
            _preview_rolling_caps,
            check_rolling_caps_and_admit,
            record_session_agent,
        )

        cap_check = _rolling_cap_check(cfg, headers, est)
        if tip_directive is not None and tip_directive.estimate_only:
            # The spend of the session stays with the agent that it counts for.
            if cap_check is not None:
                breach = _preview_rolling_caps(session_id, **cap_check)
                if breach is not None:
                    return _refuse_rolling_cap(cfg, session_id, breach, est, tip_directive)
        elif cap_check is None:
            record_session_agent(session_id, _agent(headers))
        else:
            breach, admission_ticket = check_rolling_caps_and_admit(
                **cap_check, session_id=session_id
            )
            if breach is not None:
                return _refuse_rolling_cap(
                    cfg, session_id, breach, est, tip_directive, prior_count=prior_count
                )
    except Exception as e:
        # The rolling-caps engine itself fails closed on unmeasurable
        # usage, so reaching here means a genuine bug in the cap wiring.
        # Without a rolling cap of the user the per-session policy checks
        # below still gate the request.
        _cancel_admission()
        cap_failure = e.with_traceback(None)
    if cap_failure is not None:
        fault = _rolling_cap_fault(cfg, headers, session_id, cap_failure, est, tip_directive)
        if fault is not None:
            return fault

    # Guarantee any acquired rolling-cap ticket is cancelled if any subsequent
    # SQLite write or policy step raises (e.g. transient lock before retry).
    try:
        # Session-cumulative running cost — read from monitor.db.
        session_running = 0.0
        unmeasured: Optional[Exception] = None
        if cfg.session_block_cost_usd > 0:
            try:
                session_running = _session_spend(cfg, session_id)
            except Exception as e:
                unmeasured = e.with_traceback(None)
            if unmeasured is not None:
                _cancel_admission()
                return _refuse_unmeasured(
                    cfg, session_id, _SESSION_CAP, unmeasured, est, tip_directive
                )

        # Resolve max context for THIS model so decide() can derive the
        # block-tokens band as 80% of context. None → fallback path inside
        # decide() (uses cfg.block_tokens). Lookup is best-effort; any error
        # falls through to fallback.
        model_max_context_tokens: Optional[int] = None
        failure = ""
        try:
            from ._context_window import get_model_max_context

            model_max_context_tokens = get_model_max_context(model)
        except Exception as e:
            failure = type(e).__name__
        _log_failure("context_window lookup", failure)

        decision = decide(
            est,
            cfg,
            tip=tip_directive,
            session_running_cost_usd=session_running,
            model_max_context_tokens=model_max_context_tokens,
            context_soft_approved=scope_replay is not None,
            request_soft_approved=scope_replay is not None
            and (tip_directive is None or tip_directive.allow_scope not in ("15m", "session")),
        )

        # ── [TPK: estimate=on] short-circuit BEFORE persistent-grant redemption
        # so an estimate-only check never decrements a persistent grant's budget.
        if (
            tip_directive is not None
            and tip_directive.estimate_only
            and decision.decision != "hard_block"
        ):
            _cancel_admission()  # nothing forwards, nothing spends
            _audit(
                cfg,
                "estimate",
                session_id,
                decision_str="estimate",
                reason="tip_estimate_only",
                tip=tip_directive,
                projected_cost=est.projected_cost_usd,
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
            )
            return GuardOutcome(
                kind="estimate",
                response_body=build_estimate(est, prior_count=prior_count),
                http_status=200,
                decision=decision,
                audit_event="estimate",
            )

        grant_helps = False
        if earlier_hold_expired and (
            decision.decision in ("allow", "warn") or decision.requires_approval
        ):
            decision = PreflightDecision(
                decision="block", reason="earlier_hold_expired", requires_approval=True, risk=est
            )
        elif (
            decision.reason == "projected_exceeds_context_window_percent"
            and session_id
            and (subagent or approvals.active(approval_key))
        ):
            without_context = decide(
                est,
                cfg,
                session_running_cost_usd=session_running,
                model_max_context_tokens=model_max_context_tokens,
                context_soft_approved=True,
            )
            grant_helps = without_context.decision in ("allow", "warn")
            # A subagent cannot end the grant of the user.
            if grant_helps and approvals.redeem(approval_key, est, keep=bool(subagent)):
                decision = without_context
                _audit(
                    cfg,
                    "context_grant_bypass",
                    session_id,
                    decision_str="allow",
                    projected_tokens=est.projected_input_tokens,
                )

        # ── Allow / warn → forward
        if decision.decision in ("allow", "warn"):
            claim_turn = bool(
                tip_turn
                and tip_directive is not None
                and not (late_pending is not None and late_reply_hash == tip_turn)
            )
            has_persistent_grant = bool(
                tip_directive is not None
                and session_id
                and tip_directive.allow_scope in ("15m", "session")
            )
            # A directive on a request that needs no approval takes none.
            approval_used = (
                decision.approved
                and not has_persistent_grant
                and (claim_turn or late_pending is not None)
            )
            grant_created_in_tx = False
            if claim_turn and scope_replay is None and late_pending is None:
                if not approvals.claim_reply(approval_key, tip_turn):
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
            if late_pending is not None:
                try:
                    consumed_exp = approvals.consume_expired(
                        approval_key,
                        late_pending.pending_id,
                        late_reply_hash,
                        extra_reply_hash=tip_turn if claim_turn else "",
                        answer=_reply_to(late_pending, ctx.raw_body, reply_at),
                        tip=tip_directive if has_persistent_grant else None,
                        risk=est if has_persistent_grant else None,
                        session_scope_key=session_scope_key,
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                if not consumed_exp:
                    _cancel_admission()
                    return _held_response(late_pending)
                grant_created_in_tx = has_persistent_grant
            if scope_replay is not None:
                try:
                    claimed = approvals.consume_held(
                        approval_key,
                        tip_turn if claim_turn else "",
                        scope_replay.pending_id,
                        answer=_reply_to(scope_replay, ctx.raw_body, reply_at),
                        tip=tip_directive if has_persistent_grant else None,
                        risk=est if has_persistent_grant else None,
                        grant_turn="" if late_pending is not None else directive_turn,
                        session_scope_key=session_scope_key,
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                consumed = scope_replay if claimed else None
                grant_created_in_tx = bool(claimed and has_persistent_grant)
                if consumed is None:
                    _cancel_admission()
                    try:
                        latest_row = store.get_by_id(scope_replay.pending_id)
                    except HoldDataError:
                        latest_row = None
                    if (
                        latest_row is not None
                        and (latest_row.status == "expired" or latest_row.expires_at <= time.time())
                    ) or scope_replay.expires_at <= time.time():
                        _audit(
                            cfg,
                            "pending_expired",
                            session_id,
                            decision_str="block",
                            reason="pending_hold_expired",
                            pending_id=scope_replay.pending_id,
                            tip=tip_directive,
                        )
                        return _expired_hold_response(latest_row or scope_replay)
                    return _held_response(scope_replay)
            if has_persistent_grant and not grant_created_in_tx:
                # The approval of an expired hold has recorded the turn already.
                turn = "" if late_pending is not None else directive_turn
                approvals.create(
                    approval_key,
                    tip_directive,
                    est,
                    turn,
                    session_scope_key=session_scope_key,
                )
            if scope_replay is not None:
                _audit(
                    cfg,
                    "replay",
                    session_id,
                    decision_str="replay",
                    pending_id=scope_replay.pending_id,
                    tip=tip_directive,
                )
                return GuardOutcome(
                    kind="replay",
                    body=forward_body,
                    headers=consumed.raw_request_headers,
                    target_url=consumed.target_url,
                    decision=decision,
                    pending_id=consumed.pending_id,
                    admission_ticket=admission_ticket,
                    audit_event="replay",
                    approval_used=_HOLD_USED if has_persistent_grant else _APPROVAL_USED,
                )
            if decision.decision == "warn":
                # Advisory only: queued so the forwarded request does not wait.
                _audit(
                    cfg,
                    "warn",
                    session_id,
                    background=True,
                    decision_str="warn",
                    reason=decision.reason,
                    projected_cost=est.projected_cost_usd,
                    projected_tokens=int(est.projected_input_tokens)
                    + int(est.projected_output_tokens),
                    tip=tip_directive,
                )
            # Even with TIP-bypass we audit (allow path with tip_directive set)
            if tip_directive is not None:
                _audit(
                    cfg,
                    "tip_bypass",
                    session_id,
                    decision_str="allow",
                    reason=f"tip_bypass:{decision.reason}",
                    projected_cost=est.projected_cost_usd,
                    projected_tokens=int(est.projected_input_tokens)
                    + int(est.projected_output_tokens),
                    tip=tip_directive,
                )
            kind: OutcomeKind = "forward_modified" if forward_body is not body else "forward"
            return GuardOutcome(
                kind=kind,
                body=forward_body,
                decision=decision,
                admission_ticket=admission_ticket,
                approval_used=_APPROVAL_USED if approval_used else "",
                approved_once=claim_turn or (late_pending is not None and not has_persistent_grant),
            )

        # ── Hard-block → return immediately, no pending stored
        if decision.decision == "hard_block":
            _cancel_admission()
            return _refuse_limit(
                cfg, session_id, decision, est, tip_directive, prior_count=prior_count
            )

        # ── Block → store pending atomically, return block JSON
        _cancel_admission()  # blocked requests never reach the provider
        if not decision.requires_approval:
            return _refuse_limit(
                cfg, session_id, decision, est, tip_directive, prior_count=prior_count
            )
        if scope_replay is not None:
            # An approval outside this band's scope leaves the original hold
            # available for a one-request approval, without adding another row.
            return _held_response(scope_replay)
        if subagent or not session_id:
            _audit(
                cfg,
                "block",
                session_id,
                decision_str="block" if subagent else "block_session_identity_unavailable",
                reason=f"{decision.reason}:{'subagent' if subagent else 'session_id_unavailable'}",
                projected_cost=est.projected_cost_usd,
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
                tip=tip_directive,
            )
            return GuardOutcome(
                kind="block",
                response_body=build_block_subagent(decision, grant_helps, prior_count=prior_count)
                if subagent
                else build_block_session_identity_unavailable(decision, prior_count=prior_count),
                http_status=402,
                decision=decision,
                audit_event="block",
            )

        def _build_hold_response(pending_obj: PendingRequest) -> bytes:
            return build_block(decision, pending_obj, prior_count=prior_count)

        store_failure = ""
        try:
            from .approvals import _DEFAULT_REMEMBER_REPLY

            # The host saw the directive before final-model deduplication.
            # Neither a repeated turn nor a lost claim may give a new hold
            # the skip that belonged to the original approval.
            if _spent:
                from tokenpak.proxy.held_route import _forget_spent_skip

                _forget_spent_skip()

            _patched_remember = (
                getattr(type(approvals), "remember_reply", None) is not _DEFAULT_REMEMBER_REPLY
            )
            pending = store.store(
                session_id=session_id,
                body=forward_body,  # a control directive must never reach the provider on replay
                headers=headers,
                target_url=target_url,
                provider=_provider_from_url(target_url),
                model=model,
                projected_tokens=est.projected_input_tokens + est.projected_output_tokens,
                projected_cost_usd=est.projected_cost_usd,
                ttl_seconds=cfg.pending_ttl_seconds,
                projected_input_tokens=est.projected_input_tokens,
                block_response_builder=_build_hold_response,
                question_scope_key="" if _patched_remember else approval_key,
                question_hash_builder=(
                    None
                    if _patched_remember
                    else (lambda pending_obj: _question(pending_obj, body))
                ),
            )
            if _patched_remember:
                approvals.remember_reply(approval_key, _question(pending, body))
            response = pending.block_response or _build_hold_response(pending)
        except Exception as e:
            # The policy already decided BLOCK. A pending-store failure must
            # never downgrade that into a forward (which is what raising into
            # a permissive outer handler would do) — synthesize the block
            # without a pending row instead. Reply-to-approve is unavailable
            # for this request; the response says so.
            store_failure = type(e).__name__
        if store_failure:
            log_safely(
                _log.warning,
                "spend_guard: pending-store write failed (%s) — "
                "returning fail-closed block without a pending row",
                store_failure,
            )
            _audit(
                cfg,
                "block",
                session_id,
                decision_str="block_store_unavailable",
                reason=f"{decision.reason}:pending_store_write_failed",
                projected_cost=est.projected_cost_usd,
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
                tip=tip_directive,
            )
            return GuardOutcome(
                kind="block",
                response_body=build_block_store_unavailable(decision, prior_count=prior_count),
                http_status=402,
                decision=decision,
                audit_event="block",
            )
        assert response is not None
        _audit(
            cfg,
            "block",
            session_id,
            decision_str="block",
            reason=decision.reason,
            pending_id=pending.pending_id,
            projected_cost=est.projected_cost_usd,
            projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
            tip=tip_directive,
        )
        return GuardOutcome(
            kind="block",
            response_body=response,
            http_status=402,
            decision=decision,
            pending_id=pending.pending_id,
            audit_event="block",
        )
    except BaseException:
        _cancel_admission()
        raise


def evaluate(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
    target_url: str = "",
) -> GuardOutcome:
    """Run the full pre-send pipeline (Phase 1 + Phase 3 with no transforms).

    Returns a :class:`GuardOutcome` the proxy hook will interpret. A
    forwarded outcome whose request carried a one-request TIP directive that
    an earlier request of its user turn already used has ``tip_spent`` set.
    """
    replaced = _REPLACED.get()
    if replaced is not None:
        body, model, session_id, headers = replaced[0]
    spent: list[bool] = []
    prep = prepare_inbound(
        body,
        model,
        session_id,
        headers,
        config=config,
        _spent=spent,
    )
    if prep.outcome is not None:
        return prep.outcome
    assert prep.context is not None
    outcome = _admit_final(
        prep.context,
        prep.context.forward_body,
        model,
        target_url=target_url,
        _spent=spent,
    )
    if spent and outcome.kind in ("forward", "forward_modified", "replay"):
        outcome.tip_spent = True
    if replaced is not None and outcome.kind == "replay" and outcome.pending_id:
        replaced[1].append(outcome.pending_id)
    return outcome


def _held_turn(pending: PendingRequest) -> str:
    if pending._expired_question is not None:
        return pending._expired_question.turn
    return approval_turn(pending.raw_request_blob)


def _reply_to(pending: PendingRequest, body: bytes, reply_at: int) -> tuple[str, str]:
    """The keys of a reply, and of that reply together with the question of a hold."""
    reply = f"reply:{approval_turn(body, reply_at)}"
    return reply, f"{reply}:{_held_turn(pending)}"


def _question(pending: PendingRequest, body: bytes) -> str:
    """The key that connects a hold with the message it is for, as the client sent it."""
    return f"{pending.pending_id}:{approval_turn(body)}"


def _subagent(headers: Optional[dict[str, str]]) -> str:
    """The subagent in the user's session that Claude Code sends this request for, or ""."""
    for name, value in (headers or {}).items():
        if str(name).lower() == "x-claude-code-agent-id":
            return str(value).strip()
    return ""


def _without_approval(tip: TIPDirective) -> TIPDirective:
    """The directive for a request that it cannot approve. Its limits still count."""
    return replace(tip, allow_scope=None, bypass=False, limit_only=True)


def _estimate_alone(tip: Optional[TIPDirective]) -> Optional[TIPDirective]:
    """An estimate changes nothing, so its directive approves nothing. Its limits still count."""
    return _without_approval(tip) if tip is not None and tip.estimate_only else tip


def _estimate_only(tip: Optional[TIPDirective]) -> bool:
    return tip is not None and tip.estimate_only


def _tip_acts(tip: Optional[TIPDirective]) -> bool:
    """True for a directive that approves, caps or asks for an estimate.

    Only such a directive changes how a resent copy of a held request is
    handled. A directive that sets none of these (``reroute=skip``,
    ``reason=``, only unknown keys) is treated like no directive by the
    anti-loop check and the same-turn guard, so adding it to a byte-identical
    retry cannot turn the held request into a reply approving itself.
    """
    if tip is None:
        return False
    return bool(
        tip.allow_scope
        or tip.bypass
        or tip.estimate_only
        or (not tip.limit_only and (tip.max_cost_usd is not None or tip.max_tokens is not None))
    )


def _one_request_tip(tip: Optional[TIPDirective]) -> bool:
    """True for a directive that authorizes a single request.

    ``allow=15m`` and ``allow=session`` grant persistent approvals and keep
    their own expiry. ``allow=once``, ``bypass`` and a bare ``max=`` ceiling
    authorize one send. An estimate sends nothing.
    """
    if tip is None or tip.estimate_only or tip.allow_scope in ("15m", "session"):
        return False
    return bool(
        tip.allow_scope == "once"
        or tip.bypass
        or tip.max_cost_usd is not None
        or tip.max_tokens is not None
    )


def _repeat_block(recent: PendingRequest) -> bytes:
    """Preserve a live hold's breakdown without estimating the request again."""
    decision = _synthetic_decision(recent)
    if recent.status == "pending" and recent.block_response:
        try:
            payload = json.loads(recent.block_response)
            error = payload["error"]
            if isinstance(error, dict) and "input_breakdown" in error:
                error["reason"] = decision.reason
                error["threshold_hit"] = decision.threshold_hit
                return _json_output.dumps(payload).encode()
        except (AttributeError, ValueError, KeyError, TypeError, RecursionError):
            pass  # A missing or invalid cached explanation must never undo the block.
    return build_block(decision, recent)


def _synthetic_decision(recent: PendingRequest) -> PreflightDecision:
    """Reconstruct a minimal PreflightDecision for anti-loop block responses."""
    risk = RiskEstimate(
        model=recent.model,
        current_context_tokens=0,
        request_tokens=0,
        projected_input_tokens=recent.projected_tokens,
        projected_output_tokens=0,
        projected_cost_usd=recent.projected_cost_usd,
        cache_hit_ratio=0.0,
        rates={},
    )
    return PreflightDecision(
        decision="block",
        reason="anti_loop_cache",
        requires_approval=True,
        threshold_hit="anti_loop",
        risk=risk,
    )


def _audit(
    cfg: SpendGuardConfig,
    event_type: str,
    session_id: str,
    *,
    background: bool = False,
    **fields: Any,
) -> None:
    """Best-effort audit-log write. Never raises into the hot path.

    ``background=True`` queues the row for the audit writer thread.
    """
    failure = ""
    try:
        from .audit import write_audit, write_audit_async

        writer = write_audit_async if background else write_audit
        writer(cfg.audit_db_path, event_type=event_type, session_id=session_id, **fields)
    except ImportError:
        # audit module not yet landed
        pass
    except Exception as e:
        failure = type(e).__name__
    _log_failure("audit write", failure)
