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

from tokenpak.proxy.safe_log import log_safely

from ._transition import (
    answered_other_hold as _answered_other_hold,
)
from ._transition import (
    extract_trailing_unspent_ceilings as _extract_trailing_unspent_ceilings,
)
from ._transition import (
    extract_unspent_history_ceilings as _extract_unspent_history_ceilings,
)
from ._transition import (
    flat_offset_to_local_reply_at as _flat_offset_to_local_reply_at,
)
from ._transition import (
    has_consecutive_user_prefix as _has_consecutive_user_prefix,
)
from ._transition import (
    has_non_text_user_parts as _has_non_text_user_parts,
)
from ._transition import (
    hold_ownership_transferred as _hold_ownership_transferred,
)
from ._transition import (
    hold_prefix_flat_offset as _hold_prefix_flat_offset,
)
from ._transition import (
    latest_user_blocks as _latest_user_blocks,
)
from ._transition import (
    legacy_a893_modality_identity as _legacy_a893_modality_identity,
)
from ._transition import (
    merge_constraints as _merge_constraints,
)
from ._transition import (
    modality_turn_identity as _modality_turn_identity,
)
from ._transition import (
    non_approving_constraints as _non_approving_constraints,
)
from ._transition import (
    raw_reply_at_to_flat_offset as _raw_reply_at_to_flat_offset,
)
from ._transition import (
    resolve_superseded_flat_offset as _resolve_superseded_flat_offset,
)
from ._transition import (
    strip_split_superseded_history as _strip_split_superseded_history,
)
from ._transition import (
    strip_superseded_history as _strip_superseded_history,
)
from ._transition import (
    strip_superseded_lead as _strip_superseded_lead,
)
from ._transition import (
    strip_trailing_history as _strip_trailing_history,
)
from ._transition import (
    superseded_lead_key as _superseded_lead_key,
)
from ._transition import (
    tail_block_index as _tail_block_index,
)
from ._transition import (
    trailing_tail_directive as _trailing_tail_directive,
)
from ._transition import (
    void_approval as _void_approval,
)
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
from .intent import (
    Intent,
    approval_fingerprint,
    approval_turn,
    has_human_text,
    human_block,
    parse_intent,
)
from .pending import PendingStore, hash_request
from .policy import SpendGuardConfig, decide, load_config
from .usage_anchor import project_or_none, reply_start

if TYPE_CHECKING:
    from .request_accounting import RequestAccounting
    from .rolling_caps import CapBreach

_log = logging.getLogger(__name__)

# The names of limits in a refusal.
_SESSION_CAP = "the session cap (session_block_cost_usd)"
_ROLLING_CAPS = "the rolling caps (rolling_caps)"


@dataclass(frozen=True)
class _ReplacedRun:
    """State shared between the proxy and built-in ``evaluate`` during a wrapped call."""

    request: tuple[bytes, str, str, dict[str, str]]
    released: list[PendingRequest]
    before_replay: Optional[Callable[[InboundGuardContext, bytes], Optional[GuardOutcome]]] = None
    final_body: Optional[bytes] = None
    reroute_stripped: bool = False
    verified_stripped: Optional[tuple[tuple[int, tuple[Any, ...]], ...]] = None
    recognized_constraints: Optional[TIPDirective] = None
    recognized_cancel: bool = False
    recognized_cancel_hold_id: str = ""
    inbound_reply_hold_id: str = ""
    inbound_hold_model: str = ""
    inbound_hold_action: str = ""
    inbound_hold_expired: bool = False
    inbound_switched: bool = False
    superseded_lead_body: Optional[bytes] = None
    superseded_reply_at: int = 0
    superseded_flat_offset: int = 0
    authoritative_cfg: Optional[SpendGuardConfig] = None
    admitted: list[tuple[bytes, str, tuple[Any, ...]]] = field(default_factory=list)


def _mandatory_config_key(cfg: SpendGuardConfig) -> tuple[Any, ...]:
    """Fields of ``cfg`` governing mandatory limits enforced during admission."""
    return (
        cfg.enabled,
        cfg.default_basis,
        cfg.default_context_window_percent,
        cfg.hard_stop_context_window_percent,
        cfg.dollar_cap_enabled_by_default,
        cfg.default_dollar_cap,
        cfg.block_tokens,
        cfg.hard_block_tokens,
        cfg.block_cost_usd,
        cfg.hard_block_cost_usd,
        cfg.pending_ttl_seconds,
        cfg.session_block_cost_usd,
        cfg.session_window_seconds,
        cfg.audit_db_path,
        cfg.rolling_caps_enabled,
        cfg.reservations_enabled,
        cfg.accounting_basis,
        cfg.rolling_caps_window_seconds,
        cfg.rolling_caps_per_agent_max_cost_usd,
        cfg.rolling_caps_per_agent_max_tokens_total,
        cfg.rolling_caps_per_agent_max_cache_read_tokens,
        cfg.rolling_caps_per_fleet_max_cost_usd,
        cfg.rolling_caps_per_fleet_max_tokens_total,
        cfg.rolling_caps_per_fleet_max_cache_read_tokens,
        cfg.explicit_fleet_caps,
        cfg.explicit_limits,
    )


# While the proxy runs a replaced ``evaluate``: the body, model, session and
# headers of the request, the holds that the built-in one released for it, and
# the proxy's pre-replay gate (destination check and reroute pause).
_REPLACED: ContextVar[Optional[_ReplacedRun]] = ContextVar("tokenpak_guard_replaced", default=None)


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


def _estimate_anchored(body: bytes, model: str, session_id: str):
    projection = project_or_none(body, model, session_id)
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
    cross_merged_removed: tuple[tuple[int, TIPDirective], ...] = ()
    cross_merged_held_blob: bytes = b""
    cross_flat_offset: int = 0
    cross_flat_allow_mid_earlier: bool = False
    inbound_stripped: tuple[tuple[int, tuple[Any, ...]], ...] = ()
    recovered_superseded: bool = False
    lead_ceiling: Optional[TIPDirective] = None
    verified_reply_at: int = 0
    superseded_flat_offset: int = 0


@dataclass(frozen=True)
class InboundGuardResult:
    """Outcome of Phase 1 / Phase 2b inbound control resolution.

    Exactly one of ``outcome`` (short-circuit / passthrough) or ``context``
    (continue through transforms + final DLP to Phase 3 ``admit_final``) is set.
    """

    outcome: Optional[GuardOutcome] = None
    context: Optional[InboundGuardContext] = None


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
    recovered_superseded: bool = False,
    superseded_flat_offset: int = 0,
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
        approving = not recovered_superseded and (
            intent == Intent.POSITIVE
            or (
                tip_directive is not None
                and (tip_directive.allow_scope or tip_directive.bypass)
                and intent != Intent.NEGATIVE
            )
        )
        est_only_turn = bool(
            tip_directive is not None and tip_directive.estimate_only and not tip_directive.cancel
        )
        expired = existing_pending.expires_at <= time.time()
        if recovered_superseded and intent == Intent.POSITIVE:
            # A recovered merged reply targeting an earlier superseded question
            # must never approve an unrelated or replacement hold. Estimate-only
            # turns remain strictly read-only local estimates.
            if not expired and not est_only_turn:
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
            intent = Intent.AMBIGUOUS
        answer_pair = _reply_to(existing_pending, raw_body, reply_at)
        answered_other = _answered_other_hold(
            approvals,
            approval_key,
            session_scope_key,
            answer_pair,
            legacy_pairs_fn=partial(_legacy_reply_pairs, existing_pending, raw_body, reply_at),
        )
        if intent == Intent.NEGATIVE and (recovered_superseded or answered_other):
            # A settled negative merged reply targeting an earlier hold must
            # never cancel or discard a distinct active hold. Estimate-only
            # turns remain strictly read-only local estimates.
            if not expired and not est_only_turn:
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
            intent = Intent.AMBIGUOUS
        if not _tip_acts(tip_directive) and (
            resent
            or existing_pending.request_hash == request_hash
            or approval_turn(existing_pending.raw_request_blob) == approval_turn(forward_body)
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
            spent or approvals.reply_used(approval_key, reply_hash) or answered_other
        ):
            if not expired and not est_only_turn:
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
            # not pin an expired hold forever either; keep any non-approving
            # constraints (such as estimate=on) from the new reply.
            approving = False
            tip_directive = _non_approving_constraints(tip_directive)
        # Estimate-only requests without an explicit [TPK: cancel] take
        # precedence over implicit text intent ('no' / 'yes') and are strictly
        # read-only: never consume, discard, revoke, or mutate any hold or grant.
        if est_only_turn:
            if not expired and approving:
                scope_replay = existing_pending
                forward_body = existing_pending.raw_request_blob
            outcome = None
        # A negative reply cancels even after expiry. Use the normal cancel
        # path below so revocation, hold discard, supersession and the audit
        # record stay together atomically. An expired hold must never fall
        # through into ``elif approving:`` to replay expired bytes.
        elif expired and (approving or intent != Intent.NEGATIVE):
            outcome = None  # Expired bytes are never replayed.
            if approving:
                late_pending = existing_pending
                late_reply_hash = reply_hash
            elif defer_expired_discard:
                # Superseded by a new request. Keep Phase 1 read-only in
                # case Reroute or DLP refuses it before Phase 3.
                expired_to_discard = existing_pending.pending_id
            elif not (tip_directive is not None and tip_directive.estimate_only):
                effective_flat = superseded_flat_offset or _hold_prefix_flat_offset(
                    raw_body, existing_pending.raw_request_blob, allow_mid_earlier=True
                )
                sup_lead = (
                    _superseded_lead_key(raw_body, reply_at, flat_offset=effective_flat)
                    if session_id
                    else None
                )
                approvals.discard_and_record(
                    existing_pending.pending_id,
                    session_scope_key=session_scope_key,
                    superseded_lead=sup_lead,
                )
        elif approving:
            # All replay approvals use the same estimation and cap path
            # as fresh requests before consuming the held bytes.
            scope_replay = existing_pending
            replay_from_directive = intent != Intent.POSITIVE
            forward_body = existing_pending.raw_request_blob
            outcome = None
        elif intent == Intent.NEGATIVE:
            effective_flat = superseded_flat_offset or _hold_prefix_flat_offset(
                raw_body, existing_pending.raw_request_blob, allow_mid_earlier=True
            )
            sup_lead = (
                _superseded_lead_key(raw_body, reply_at, flat_offset=effective_flat)
                if session_id
                else None
            )
            cancel_answer = (
                _reply_to(existing_pending, raw_body, reply_at)
                if (session_id and (reply_at > 0 or _has_consecutive_user_prefix(raw_body)))
                else None
            )
            approvals.cancel_hold(
                session_scope_key,
                approval_key,
                session_id=session_id,
                pending_id=existing_pending.pending_id,
                revoke=True,
                superseded_lead=sup_lead,
                remember_turn=directive_turn,
                answer=cancel_answer,
            )
            outcome = GuardOutcome(
                kind="cancel",
                response_body=build_cancelled(existing_pending),
                http_status=200,
                pending_id=existing_pending.pending_id,
                audit_event="cancel",
            )
        else:
            # Approval was already evaluated above; never let resolve_pending
            # independently consume the hold via a recovered/superseded directive.
            outcome = resolve_pending(
                store=store,
                pending=existing_pending,
                intent=intent,
                tip=_non_approving_constraints(tip_directive),
                cfg=cfg,
                builders={
                    "cancelled": build_cancelled,
                    "reprompt": build_reprompt,
                    "pending_waiting": build_pending_waiting,
                },
            )
        if outcome is not None:
            if outcome.kind == "cancel" and intent != Intent.NEGATIVE:
                approvals.revoke_session(session_scope_key, approval_key, session_id=session_id)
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


def _removed_keys(
    removed: tuple[tuple[int, TIPDirective], ...],
) -> tuple[tuple[int, tuple[Any, ...]], ...]:
    """Canonical ``(slot_index, directive_identity)`` keys for stripped directives."""
    from .directive import _directive_identity

    return tuple((slot, _directive_identity(directive)) for slot, directive in removed)


def _superseded_history_ceilings(
    approvals: ContextApprovals,
    approval_key: str,
    session_id: str,
    headers: dict[str, str],
    id_body: bytes,
    id_raw_saved_at: int,
) -> Optional[TIPDirective]:
    """Preserve all unspent spending ceilings from superseded historical blocks."""
    return _extract_unspent_history_ceilings(
        approvals, approval_key, session_id, _subagent(headers), id_body, id_raw_saved_at
    )


def _recover_superseded_on_hold(
    approvals: ContextApprovals,
    approval_key: str,
    session_id: str,
    headers: dict[str, str],
    body: bytes,
    id_body: bytes,
    hold: PendingRequest,
    flat_offset: int,
    local_reply_at: int,
    *,
    lead_ceiling_out: Optional[list[TIPDirective]] = None,
) -> tuple[Optional[TIPDirective], bytes, int, tuple[tuple[int, TIPDirective], ...]]:
    """Strip a recovered superseded prefix and reply directive while preserving constraints."""
    hist_stripped, hist_removed = _strip_trailing_history(body, flat_offset)
    parse_body = hist_stripped if hist_stripped is not None else body
    tip, stripped, _, removed = _strip_inbound_detailed(parse_body, hold, 0)
    if local_reply_at > 0:
        extra_tip, extra_stripped, _, extra_removed = _strip_inbound_detailed(
            stripped, None, local_reply_at
        )
        if extra_stripped != stripped:
            stripped = extra_stripped
            removed = removed + extra_removed
        if tip is None and extra_tip is not None:
            if extra_tip.cancel:
                tip = extra_tip
            else:
                tip = _non_approving_constraints(extra_tip)
        elif tip is not None and extra_tip is not None:
            tip = _merge_constraints(tip, _non_approving_constraints(extra_tip))
    lead_ceiling = _extract_trailing_unspent_ceilings(
        approvals, approval_key, session_id, _subagent(headers), id_body, flat_offset
    )
    if lead_ceiling is not None:
        tip = _merge_constraints(tip, lead_ceiling)
        if lead_ceiling_out is not None:
            lead_ceiling_out.append(lead_ceiling)
    return tip, stripped, local_reply_at, hist_removed + removed


def _inbound_hold(
    store: PendingStore,
    approvals: ContextApprovals,
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    removed_out: Optional[list[tuple[int, TIPDirective]]] = None,
    identity_body: Optional[bytes] = None,
    superseded_reply_at_out: Optional[list[int]] = None,
    superseded_flat_offset_out: Optional[list[int]] = None,
    recovered_superseded_out: Optional[list[bool]] = None,
    lead_ceiling_out: Optional[list[TIPDirective]] = None,
    verified_reply_at_out: Optional[list[int]] = None,
) -> tuple[Optional[PendingRequest], bool, Optional[TIPDirective], bytes, int]:
    """The hold in scope, whether ``body`` resends its question, and :func:`_strip_inbound`.

    An approval also finds a hold of an earlier version for another model. Such
    a hold is never sent, but its approval gets an answer and is not forwarded.
    """
    id_body = identity_body if identity_body is not None else body
    subagent = _subagent(headers)
    approval_key = scope_key(session_id, model, headers)

    def _historical_flat_offset(exclude_pending_id: str = "") -> int:
        saved_flat = _resolve_superseded_flat_offset(
            approvals,
            session_id,
            headers,
            id_body,
            subagent,
            store=store,
            exclude_pending_id=exclude_pending_id,
        )
        if not session_id or subagent:
            return saved_flat
        tail_dir = _trailing_tail_directive(id_body)
        if tail_dir is None or not tail_dir.estimate_only:
            return saved_flat
        hist = store.find_historical_hold_reply(
            session_id,
            headers,
            id_body,
            exclude_pending_id=exclude_pending_id,
        )
        return max(saved_flat, hist)

    hold = None if subagent else store.latest_hold(session_id, model=model, headers=headers)
    if hold is None:
        flat_offset = _historical_flat_offset()
        if flat_offset > 0:
            local_reply_at, spans_earlier = _flat_offset_to_local_reply_at(body, flat_offset)
            hist_stripped, hist_removed = _strip_trailing_history(body, flat_offset)
            parse_body = hist_stripped if hist_stripped is not None else body
            tip, stripped, reply_at, removed = _strip_inbound_detailed(
                parse_body, None, local_reply_at
            )
            if tip is not None and not tip.cancel:
                # A recovered superseded turn (regardless of whether any
                # historical directive was stripped from the lead or interior)
                # must never retain approval or session-grant authority.
                tip = _non_approving_constraints(tip)
            lead_ceiling = _extract_trailing_unspent_ceilings(
                approvals, approval_key, session_id, subagent, id_body, flat_offset
            )
            if lead_ceiling is not None:
                tip = _merge_constraints(tip, lead_ceiling)
                if lead_ceiling_out is not None:
                    lead_ceiling_out.append(lead_ceiling)
            if superseded_flat_offset_out is not None:
                superseded_flat_offset_out.append(flat_offset)
            if local_reply_at > 0:
                if superseded_reply_at_out is not None:
                    superseded_reply_at_out.append(local_reply_at)
                if verified_reply_at_out is not None:
                    verified_reply_at_out.append(local_reply_at)
            if recovered_superseded_out is not None:
                recovered_superseded_out.append(True)
            removed = hist_removed + removed
        else:
            tip, stripped, reply_at, removed = _strip_inbound_detailed(body, None, 0)
        if not subagent and flat_offset == 0 and _approves(tip, stripped, reply_at):
            hold = store.earlier_hold(session_id, headers)
        if hold is None:
            if removed_out is not None:
                removed_out.extend(removed)
            return None, False, tip, stripped, reply_at
    elif approvals.reply_used(approval_key, _question(hold, id_body)):
        flat_offset = _historical_flat_offset(exclude_pending_id=hold.pending_id)
        if flat_offset > 0:
            local_reply_at, spans_earlier = _flat_offset_to_local_reply_at(body, flat_offset)
            tip, stripped, reply_at, removed = _recover_superseded_on_hold(
                approvals,
                approval_key,
                session_id,
                headers,
                body,
                id_body,
                hold,
                flat_offset,
                local_reply_at,
                lead_ceiling_out=lead_ceiling_out,
            )
            if superseded_flat_offset_out is not None:
                superseded_flat_offset_out.append(flat_offset)
            if local_reply_at > 0 and superseded_reply_at_out is not None:
                superseded_reply_at_out.append(local_reply_at)
            if recovered_superseded_out is not None:
                recovered_superseded_out.append(True)
        else:
            tip, stripped, reply_at, removed = _strip_inbound_detailed(body, hold, 0)
        if removed_out is not None:
            removed_out.extend(removed)
        return hold, True, tip, stripped, reply_at
    raw_reply_at = reply_start(body, hold.raw_request_blob)
    hold_expired = hold.expires_at <= time.time()
    hold_flat = (
        0
        if raw_reply_at > 0
        else _hold_prefix_flat_offset(body, hold.raw_request_blob, allow_mid_earlier=hold_expired)
    )
    active_flat = (
        _raw_reply_at_to_flat_offset(body, raw_reply_at) if raw_reply_at > 0 else hold_flat
    )
    # Most-specific-owner precedence: a longer superseded question strictly
    # beats a shorter active hold prefix (e.g. cancelled [A, detail] offset 2
    # beats replacement hold [A] offset 1), whereas equal or longer active holds
    # keep precedence (re-held [A] or longer [A, detail]).
    hist_flat = _historical_flat_offset(exclude_pending_id=hold.pending_id)
    if hist_flat > active_flat:
        flat_offset = hist_flat
        local_reply_at, spans_earlier = _flat_offset_to_local_reply_at(body, flat_offset)
        if superseded_flat_offset_out is not None:
            superseded_flat_offset_out.append(flat_offset)
        if not spans_earlier:
            tip, stripped, reply_at, removed = _recover_superseded_on_hold(
                approvals,
                approval_key,
                session_id,
                headers,
                body,
                id_body,
                hold,
                flat_offset,
                local_reply_at,
                lead_ceiling_out=lead_ceiling_out,
            )
            if local_reply_at > 0:
                if superseded_reply_at_out is not None:
                    superseded_reply_at_out.append(local_reply_at)
                if verified_reply_at_out is not None:
                    verified_reply_at_out.append(local_reply_at)
            if recovered_superseded_out is not None:
                recovered_superseded_out.append(True)
        else:
            hist_stripped, hist_removed = _strip_trailing_history(body, flat_offset)
            parse_body = hist_stripped if hist_stripped is not None else body
            tip, stripped, reply_at, removed = _strip_inbound_detailed(
                parse_body, hold, local_reply_at
            )
            # A recovered split reply targeting an earlier settled question
            # must never retain approval or grant authority against an
            # unrelated hold (parity with merged _recover_superseded_on_hold).
            if tip is not None and not tip.cancel:
                tip = _non_approving_constraints(tip)
            lead_ceiling = _extract_trailing_unspent_ceilings(
                approvals, approval_key, session_id, subagent, id_body, flat_offset
            )
            if lead_ceiling is not None:
                tip = _merge_constraints(tip, lead_ceiling)
                if lead_ceiling_out is not None:
                    lead_ceiling_out.append(lead_ceiling)
            if local_reply_at > 0:
                if superseded_reply_at_out is not None:
                    superseded_reply_at_out.append(local_reply_at)
                if verified_reply_at_out is not None:
                    verified_reply_at_out.append(local_reply_at)
            if recovered_superseded_out is not None:
                recovered_superseded_out.append(True)
            removed = hist_removed + removed
    elif raw_reply_at > 0:
        if verified_reply_at_out is not None:
            verified_reply_at_out.append(raw_reply_at)
        tip, stripped, reply_at, removed = _strip_inbound_detailed(body, hold, raw_reply_at)
    elif hold_flat > 0:
        # Consecutive trailing-user split reply/continuation directly matching
        # the active or expired hold blob (no prior supersession record required).
        local_reply_at, _ = _flat_offset_to_local_reply_at(body, hold_flat)
        if superseded_flat_offset_out is not None:
            superseded_flat_offset_out.append(hold_flat)
        if local_reply_at > 0 and verified_reply_at_out is not None:
            verified_reply_at_out.append(local_reply_at)
        hist_stripped, hist_removed = _strip_trailing_history(body, hold_flat)
        parse_body = hist_stripped if hist_stripped is not None else body
        tip, stripped, reply_at, removed = _strip_inbound_detailed(parse_body, hold, local_reply_at)
        if (
            hold_expired
            and not _approves(tip, stripped, reply_at)
            and not (tip and (tip.cancel or tip.estimate_only))
            and parse_intent(stripped, reply_at) == Intent.AMBIGUOUS
        ):
            lead_ceiling = _extract_trailing_unspent_ceilings(
                approvals, approval_key, session_id, subagent, id_body, hold_flat
            )
            if lead_ceiling is not None:
                tip = _merge_constraints(tip, lead_ceiling)
                if lead_ceiling_out is not None:
                    lead_ceiling_out.append(lead_ceiling)
        removed = hist_removed + removed
    else:
        tip, stripped, reply_at, removed = _strip_inbound_detailed(body, hold, 0)
    if removed_out is not None:
        removed_out.extend(removed)
    return hold, False, tip, stripped, reply_at


def _approves(tip: Optional[TIPDirective], stripped: bytes, reply_at: int) -> bool:
    """Whether the reply approves a hold."""
    if tip is not None and (tip.cancel or tip.estimate_only):
        return False
    intent = parse_intent(stripped, reply_at)
    return intent == Intent.POSITIVE or (
        intent != Intent.NEGATIVE and bool(tip and (tip.allow_scope or tip.bypass))
    )


def _strip_inbound_detailed(
    body: bytes, hold: Optional[PendingRequest], reply_at: int
) -> tuple[Optional[TIPDirective], bytes, int, tuple[tuple[int, TIPDirective], ...]]:
    """Remove the control directive(s) and return ``(tip, body, reply_at, removed_slots)``."""
    tip_directive = None
    forward_body = body
    removed: tuple[tuple[int, TIPDirective], ...] = ()
    failure = ""
    try:
        from . import directive as _dir_mod

        def _parse_with_removed(
            raw: bytes, start: int
        ) -> tuple[Optional[TIPDirective], bytes, tuple[tuple[int, TIPDirective], ...]]:
            if _dir_mod.parse_and_strip_tip_header is not _dir_mod.parse_and_strip_directive:
                d, stripped_b = _dir_mod.parse_and_strip_tip_header(raw, start)
                return d, stripped_b, ((start, d),) if d is not None else ()
            return _dir_mod._parse_and_strip_directive_with_removed(raw, start)

        orig_reply_at = reply_at
        orig_tail_idx = _tail_block_index(body, orig_reply_at) if orig_reply_at > 0 else None
        tip_directive, forward_body, removed = _parse_with_removed(body, reply_at)
        if orig_reply_at > 0:
            # Strip any interior control directives strictly between the
            # verified reply boundary and the original pre-strip tail so
            # neither directive-only tails nor expired reparsing can promote
            # or forward interior controls.
            interior_stripped, interior_removed = _strip_superseded_history(
                forward_body,
                orig_reply_at,
                start_idx=orig_reply_at,
                tail_idx=orig_tail_idx,
            )
            if interior_stripped is not None:
                forward_body = interior_stripped
                removed = removed + interior_removed
            if orig_tail_idx is not None and orig_tail_idx > orig_reply_at:
                fwd_blocks = _latest_user_blocks(forward_body)
                if fwd_blocks is not None and human_block(fwd_blocks, orig_tail_idx) is None:
                    # A directive-only tail stripped to empty must not expose an
                    # interior block (such as an earlier 'yes') to parse_intent.
                    reply_at = orig_tail_idx
        if (
            reply_at
            and hold is not None
            and hold.expires_at <= time.time()
            and not _tip_acts(tip_directive)
            and not (tip_directive and tip_directive.cancel)
            and parse_intent(forward_body, reply_at) == Intent.AMBIGUOUS
        ):
            first, stripped, fallback_removed = _parse_with_removed(forward_body, 0)
            if first is not None and not first.cancel:
                reply_at, tip_directive, forward_body = 0, first, stripped
                removed = removed + fallback_removed
            elif first is not None and stripped != forward_body:
                forward_body = stripped
                removed = removed + fallback_removed
        elif reply_at > 0:
            # A merged reply at reply_at supersedes any leading control
            # directive on block 0 (including plain 'yes' replies); strip
            # block 0 too while keeping the reply's own directive/intent.
            lead_dir, lead_stripped, lead_removed = _parse_with_removed(forward_body, 0)
            if lead_dir is not None and lead_stripped != forward_body:
                forward_body = lead_stripped
                removed = removed + lead_removed
    except ImportError:
        pass
    except Exception as e:
        failure = type(e).__name__
    _log_failure("TIP header parse", failure)
    return tip_directive, forward_body, reply_at, removed


def _strip_inbound(
    body: bytes, hold: Optional[PendingRequest], reply_at: int
) -> tuple[Optional[TIPDirective], bytes, int]:
    """Remove the control directive. Returns it, the body without it and the reply position."""
    tip_directive, forward_body, reply_at, _ = _strip_inbound_detailed(body, hold, reply_at)
    return tip_directive, forward_body, reply_at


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
    released: list[PendingRequest] = field(default_factory=list)
    control: Optional[bytes] = field(default=None, repr=False)
    reroute_stripped: bool = field(default=False, repr=False)
    stripped_directives: tuple[tuple[int, TIPDirective], ...] = field(default=(), repr=False)
    reply_at: int = field(default=0, repr=False)
    reply_hold_blob: bytes = field(default=b"", repr=False)
    verified_stripped: Optional[tuple[tuple[int, tuple[Any, ...]], ...]] = field(
        default=None, repr=False
    )
    carried_constraints: Optional[TIPDirective] = field(default=None, repr=False)
    lookup_model: str = field(default="", repr=False)
    inbound_reply_hold_id: str = field(default="", repr=False)
    inbound_hold_model: str = field(default="", repr=False)
    inbound_hold_action: str = field(default="", repr=False)
    inbound_hold_expired: bool = field(default=False, repr=False)
    inbound_switched: bool = field(default=False, repr=False)
    superseded_lead_body: Optional[bytes] = field(default=None, repr=False)
    superseded_reply_at: int = field(default=0, repr=False)
    superseded_flat_offset: int = field(default=0, repr=False)
    recognized_cancel: bool = field(default=False, repr=False)
    recognized_cancel_hold_id: str = field(default="", repr=False)
    verified_reply_at: int = field(default=0, repr=False)
    admitted: list[tuple[bytes, str, tuple[Any, ...]]] = field(default_factory=list)

    def after_strip(
        self,
        original: bytes,
        transformed: bytes,
        *,
        stripped: bool = True,
        reroute_stripped: Optional[bool] = None,
        pre_stripped: Optional[tuple[tuple[int, TIPDirective], ...]] = None,
    ) -> _EvaluatorBodies:
        """Keep the user's original reply private to the built-in evaluator.

        Whenever TokenPakGuard is enabled, built-in ``evaluate`` always receives
        ``original`` (pre-strip, pre-transform) so hold resolution (including
        concurrently created holds), expired-hold cancellation, session-grant
        revocation, and explicit ``cancel``/``estimate=on`` directives always
        honor what the user actually wrote, while fresh admission and new holds
        use ``final`` after verifying that every directive recognized under the
        final model has been removed.
        """
        from .directive import _directive_identity, _strip_expected_merged_directive

        tip = self.limits.tip_directive
        required = self.stripped_directives
        if pre_stripped is None:
            # Legacy callers passing only ``stripped=True/False`` without
            # explicit slot provenance: treat ``stripped=True`` as having
            # stripped the same directives already recognized here.
            pre_keys = set(_removed_keys(required)) if stripped else set()
        else:
            pre_keys = set(_removed_keys(pre_stripped))

        missing = [
            (slot, directive)
            for slot, directive in required
            if (slot, _directive_identity(directive)) not in pre_keys
        ]
        final = transformed
        all_verified = True
        if missing:
            tx_at = reply_start(final, self.reply_hold_blob) if self.reply_hold_blob else 0
            split_missing = [(s, d) for s, d in missing if s <= -10]
            normal_missing = [(s, d) for s, d in missing if s > -10]
            if split_missing:
                from ._transition import trailing_user_indices
                from .usage_anchor import _shape

                try:
                    _, _, tx_hist = _shape(final)
                    split_n = max(0, len(trailing_user_indices(tx_hist)) - 1)
                except Exception:
                    split_n = 0
                split_stripped, split_removed = (
                    _strip_split_superseded_history(final, split_n) if split_n > 0 else (None, ())
                )
                split_removed_ids = {_directive_identity(d) for _, d in split_removed}
                if split_stripped is None or not all(
                    _directive_identity(d) in split_removed_ids for _, d in split_missing
                ):
                    all_verified = False
                else:
                    final = split_stripped
            if all_verified:
                for slot, directive in normal_missing:
                    strip_at = tx_at if (self.reply_at > 0 and slot >= self.reply_at) else 0
                    stripped_next = _strip_expected_merged_directive(
                        final, directive, reply_at=strip_at
                    )
                    if stripped_next is None:
                        all_verified = False
                        break
                    final = stripped_next
        elif not stripped and not required:
            # Guard against a hook injecting a synthetic leading [TPK: ...]
            # directive onto a non-directive user turn.
            _, final, _ = _strip_inbound(transformed, None, 0)

        verified_stripped = _removed_keys(required) if all_verified else None
        expected = (
            self.expected
            if self.held is not None
            else (
                final
                if final != transformed and not (tip and (tip.cancel or tip.estimate_only))
                else None
            )
        )
        return replace(
            self,
            stripped=final,
            expected=expected,
            control=original if self.limits.cfg.enabled else None,
            reroute_stripped=stripped if reroute_stripped is None else reroute_stripped,
            verified_stripped=verified_stripped,
        )

    def merge_pre_lookup(
        self,
        pre: _EvaluatorBodies,
        *,
        body: bytes,
        transformed: bool,
    ) -> _EvaluatorBodies:
        """Retain pre-transform stripping and constraints if a hold disappeared meanwhile."""
        from .directive import _directive_identity

        if not self.limits.cfg.enabled:
            return self
        # When an inbound hold (active or expired) matched a concrete hold
        # action before a model-switching hook changed models, keep the inbound
        # hold authoritative — matching default Phase 1 — while preserving
        # final-model directive stripping, verification, and non-approving
        # constraints independently of hold ownership.
        if (
            pre.inbound_hold_model
            and pre.lookup_model != self.lookup_model
            and (
                (
                    pre.held is not None
                    and pre.inbound_hold_action in ("approve", "cancel", "estimate", "reprompt")
                )
                or (
                    pre.inbound_hold_expired
                    and pre.inbound_hold_action
                    in ("cancel", "estimate", "late_approve", "expired_merged")
                )
            )
        ):
            self_keys = set(_removed_keys(self.stripped_directives))
            pre_only = tuple(
                entry
                for entry in pre.stripped_directives
                if (entry[0], _directive_identity(entry[1])) not in self_keys
            )
            combined = self.stripped_directives + pre_only
            pre_cancel = bool(
                pre.recognized_cancel
                or (pre.limits.tip_directive and pre.limits.tip_directive.cancel)
            )
            next_carried = (
                pre.carried_constraints
                if pre_cancel
                else _merge_constraints(self.carried_constraints, pre.carried_constraints)
            )
            estimate_override = bool(
                not pre_cancel and next_carried is not None and next_carried.estimate_only
            )
            next_tip = (
                pre.limits.tip_directive
                if pre_cancel
                else _merge_constraints(pre.limits.tip_directive, next_carried)
            )
            return replace(
                self,
                held=pre.held,
                expected=None if estimate_override else pre.expected,
                limits=replace(self.limits, tip_directive=next_tip),
                local_reply=True if estimate_override else pre.local_reply,
                stripped_directives=combined,
                verified_stripped=_removed_keys(combined),
                carried_constraints=next_carried,
                inbound_reply_hold_id=pre.inbound_reply_hold_id,
                inbound_hold_model=pre.inbound_hold_model,
                inbound_hold_action="estimate" if estimate_override else pre.inbound_hold_action,
                inbound_hold_expired=pre.inbound_hold_expired,
                inbound_switched=True,
                superseded_lead_body=pre.superseded_lead_body or self.superseded_lead_body,
                superseded_reply_at=(
                    pre.superseded_reply_at
                    if pre.superseded_reply_at > 0
                    else self.superseded_reply_at
                ),
                superseded_flat_offset=(
                    pre.superseded_flat_offset
                    if pre.superseded_flat_offset > 0
                    else self.superseded_flat_offset
                ),
                recognized_cancel=pre.recognized_cancel,
                recognized_cancel_hold_id=pre.recognized_cancel_hold_id,
            )
        if (
            self.reply_at > 0
            and pre.reply_at == 0
            and pre.held is None
            and not pre.inbound_hold_expired
        ):
            # Final model matched a merged reply to its own hold and no active
            # or expired inbound hold existed; do not let an inbound block-0
            # directive override the final-model reply.
            return self
        pre_bound = bool(
            pre.inbound_reply_hold_id and (pre.held is not None or pre.inbound_hold_expired)
        )
        self_bound_id = (
            self.held.pending_id if self.held is not None else self.inbound_reply_hold_id
        )
        pre_bound_mismatch = bool(pre_bound and self_bound_id != pre.inbound_reply_hold_id)
        cancel_carried = bool(
            (pre.recognized_cancel and not self.recognized_cancel)
            or (pre_bound_mismatch and pre.recognized_cancel)
        )
        inbound_hold_carried = (
            pre.inbound_reply_hold_id
            if (
                pre.inbound_reply_hold_id
                and (
                    (pre_bound and pre.inbound_reply_hold_id != self.inbound_reply_hold_id)
                    or (self.reply_at == 0 and not self.inbound_reply_hold_id)
                )
            )
            else ""
        )
        next_carried = _merge_constraints(self.carried_constraints, pre.carried_constraints)
        constraints_changed = next_carried != self.carried_constraints
        superseded_lead = pre.superseded_lead_body or self.superseded_lead_body
        superseded_at = (
            pre.superseded_reply_at if pre.superseded_reply_at > 0 else self.superseded_reply_at
        )
        superseded_flat = (
            pre.superseded_flat_offset
            if pre.superseded_flat_offset > 0
            else self.superseded_flat_offset
        )
        superseded_carried = (
            superseded_lead != self.superseded_lead_body
            or superseded_at != self.superseded_reply_at
            or superseded_flat != self.superseded_flat_offset
        )
        self_keys = set(_removed_keys(self.stripped_directives))
        pre_only = tuple(
            entry
            for entry in pre.stripped_directives
            if (entry[0], _directive_identity(entry[1])) not in self_keys
        )
        switched = bool(
            self.inbound_switched
            or (pre.lookup_model and self.lookup_model and pre.lookup_model != self.lookup_model)
        )
        if (
            not pre_only
            and not cancel_carried
            and not inbound_hold_carried
            and not constraints_changed
            and not superseded_carried
            and not pre_bound_mismatch
            and switched == self.inbound_switched
        ):
            return self
        merged_tip = _merge_constraints(self.limits.tip_directive, pre.carried_constraints)
        limits = replace(self.limits, tip_directive=merged_tip)
        combined = self.stripped_directives + pre_only
        next_cancel = (
            pre.recognized_cancel
            if pre_bound_mismatch
            else (self.recognized_cancel or cancel_carried)
        )
        next_cancel_hold_id = (
            pre.recognized_cancel_hold_id
            if pre_bound_mismatch
            else (
                self.recognized_cancel_hold_id
                or (pre.recognized_cancel_hold_id if cancel_carried else "")
            )
        )
        next_inbound_hold_id = inbound_hold_carried or self.inbound_reply_hold_id
        next_local = (
            self.local_reply or cancel_carried or bool(merged_tip and merged_tip.estimate_only)
        )
        unrelated_hold = bool(
            next_inbound_hold_id
            and self.held is not None
            and self.held.pending_id != next_inbound_hold_id
        )
        if transformed or not pre_only:
            next_expected = None if (next_local or unrelated_hold) else self.expected
            return replace(
                self,
                expected=next_expected,
                limits=limits,
                local_reply=next_local,
                stripped_directives=combined,
                verified_stripped=_removed_keys(combined),
                carried_constraints=next_carried,
                inbound_reply_hold_id=next_inbound_hold_id,
                inbound_switched=switched,
                superseded_lead_body=superseded_lead,
                superseded_reply_at=superseded_at,
                superseded_flat_offset=superseded_flat,
                recognized_cancel=next_cancel,
                recognized_cancel_hold_id=next_cancel_hold_id,
            )
        next_stripped = pre.stripped
        expected = (
            (None if (next_local or unrelated_hold) else self.expected)
            if self.held is not None
            else (
                next_stripped
                if next_stripped != body
                and not (merged_tip and (merged_tip.cancel or merged_tip.estimate_only))
                else None
            )
        )
        return replace(
            self,
            stripped=next_stripped,
            expected=expected,
            limits=limits,
            local_reply=next_local,
            stripped_directives=combined,
            verified_stripped=_removed_keys(combined),
            carried_constraints=next_carried,
            inbound_reply_hold_id=next_inbound_hold_id,
            inbound_switched=switched,
            superseded_lead_body=superseded_lead,
            superseded_reply_at=superseded_at,
            superseded_flat_offset=superseded_flat,
            recognized_cancel=next_cancel,
            recognized_cancel_hold_id=next_cancel_hold_id,
        )

    def run(
        self,
        evaluate: Any,
        body: bytes,
        model: str,
        session_id: str,
        headers: dict[str, str],
        *,
        before_replay: Optional[Callable[[InboundGuardContext, bytes], Optional[GuardOutcome]]] = (
            None
        ),
        **kwargs: Any,
    ) -> Any:
        """Call ``evaluate`` and note the holds that the built-in guard releases in it.

        The built-in one decides this request, whatever a wrapper passes to it.
        """
        request = self.control if self.control is not None else body
        final_body = (
            self.stripped if (self.control is not None or self.limits.cfg.enabled) else None
        )
        recognized_constraints = self.carried_constraints if self.limits.cfg.enabled else None
        token = _REPLACED.set(
            _ReplacedRun(
                request=(request, model, session_id, dict(headers)),
                released=self.released,
                before_replay=before_replay,
                final_body=final_body,
                reroute_stripped=self.reroute_stripped,
                verified_stripped=self.verified_stripped,
                recognized_constraints=recognized_constraints,
                recognized_cancel=self.recognized_cancel and self.limits.cfg.enabled,
                recognized_cancel_hold_id=(
                    self.recognized_cancel_hold_id if self.limits.cfg.enabled else ""
                ),
                inbound_reply_hold_id=(
                    self.inbound_reply_hold_id if self.limits.cfg.enabled else ""
                ),
                inbound_hold_model=(self.inbound_hold_model if self.limits.cfg.enabled else ""),
                inbound_hold_action=(self.inbound_hold_action if self.limits.cfg.enabled else ""),
                inbound_hold_expired=self.inbound_hold_expired and self.limits.cfg.enabled,
                inbound_switched=self.inbound_switched and self.limits.cfg.enabled,
                superseded_lead_body=(
                    self.superseded_lead_body if self.limits.cfg.enabled else None
                ),
                superseded_reply_at=(self.superseded_reply_at if self.limits.cfg.enabled else 0),
                superseded_flat_offset=(
                    self.superseded_flat_offset if self.limits.cfg.enabled else 0
                ),
                authoritative_cfg=self.limits.cfg,
                admitted=self.admitted,
            )
        )
        try:
            return evaluate(body, model, session_id, headers, **kwargs)
        finally:
            _REPLACED.reset(token)

    def was_admitted(self, body: bytes, model: str, cfg: Optional[SpendGuardConfig] = None) -> bool:
        """Whether built-in ``evaluate`` admitted ``(body, model)`` under ``cfg``."""
        target = self.limits.cfg if cfg is None else cfg
        return (body, model, _mandatory_config_key(target)) in self.admitted

    def approved_hold(self, chosen: bytes) -> Optional[PendingRequest]:
        """Return the held request that the built-in guard released for ``chosen``."""
        for held in self.released:
            if chosen == held.raw_request_blob:
                return held
        return None

    def is_approved_hold(self, chosen: bytes) -> bool:
        """Whether ``chosen`` is a held request that the built-in guard released."""
        return self.approved_hold(chosen) is not None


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
        _, stripped, _, removed = _strip_inbound_detailed(body, None, 0)
        return _EvaluatorBodies(
            stripped, None, None, limits, stripped_directives=removed, lookup_model=model
        )
    store = PendingStore(cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    removed_list: list[tuple[int, TIPDirective]] = []
    superseded_at_list: list[int] = []
    superseded_flat_list: list[int] = []
    recovered_list: list[bool] = []
    lead_ceiling_list: list[TIPDirective] = []
    verified_at_list: list[int] = []
    hold, resent, tip, stripped, reply_at = _inbound_hold(
        store,
        approvals,
        body,
        model,
        session_id,
        headers,
        removed_out=removed_list,
        superseded_reply_at_out=superseded_at_list,
        superseded_flat_offset_out=superseded_flat_list,
        recovered_superseded_out=recovered_list,
        lead_ceiling_out=lead_ceiling_list,
        verified_reply_at_out=verified_at_list,
    )
    recovered_superseded = bool(recovered_list)
    superseded_flat_offset = superseded_flat_list[0] if superseded_flat_list else 0
    lead_ceiling = lead_ceiling_list[0] if lead_ceiling_list else None
    verified_reply_at = verified_at_list[0] if verified_at_list else reply_at
    removed = tuple(removed_list)
    raw_hold = hold
    reply_hold_blob = hold.raw_request_blob if hold is not None else b""
    matched_hold_id = hold.pending_id if hold is not None else ""
    stale_reply = recovered_superseded
    if raw_hold is not None:
        _ans = _reply_to(raw_hold, body, reply_at)
        stale_reply = stale_reply or _answered_other_hold(
            approvals,
            scope_key(session_id, model, headers),
            scope_key(session_id, "", headers) if session_id else "",
            _ans,
            legacy_pairs_fn=partial(_legacy_reply_pairs, raw_hold, body, reply_at),
        )
    expired_hold = hold is not None and (hold.status != "pending" or hold.expires_at <= time.time())
    if expired_hold:
        hold = None
    expected = None
    local_reply = False
    cross_cancel_hold: Optional[PendingRequest] = None
    est_only_tip = bool(tip and tip.estimate_only and not tip.cancel)
    if hold is None:
        if not resent and tip and tip.cancel:
            if not _subagent(headers):
                cross_cancel_hold = store.latest_hold(session_id, headers=headers)
                if cross_cancel_hold is None:
                    cross_cancel_hold = store.latest_hold(session_id, model=model, headers={})
            local_reply = bool(expired_hold or tip.bare or cross_cancel_hold is not None)
        elif est_only_tip:
            local_reply = True
        elif (
            expired_hold and not stale_reply and parse_intent(stripped, reply_at) == Intent.NEGATIVE
        ):
            local_reply = True
        elif (
            not _subagent(headers)
            and parse_intent(stripped) == Intent.NEGATIVE
            and store.latest_hold(session_id, model=model, headers={}) is not None
        ):
            local_reply = True
        if stripped != body and not (tip and (tip.cancel or tip.estimate_only)):
            expected = stripped
        if (
            not expired_hold
            and tip is not None
            and not tip.cancel
            and (tip.allow_scope in ("15m", "session") or _one_request_tip(tip))
        ):
            _turn, _, _ = _directive_usage(
                approvals,
                session_id,
                _subagent(headers),
                scope_key(session_id, model, headers),
                scope_key(session_id, "", headers),
                body,
                reply_at,
            )
            if approvals.turn_cancelled(
                scope_key(session_id, "", headers),
                scope_key(session_id, model, headers),
                _turn,
            ):
                tip = _merge_constraints(_non_approving_constraints(tip), lead_ceiling)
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
        # Match _resolve_pending_step. A settled reply for another hold cannot
        # cancel or approve this hold (neither via negative text nor via a
        # merged [TPK: cancel] carried from an earlier hold).
        local_reply = (
            bool(tip and tip.estimate_only)
            if stale_reply
            else (
                bool(tip and (tip.cancel or tip.estimate_only))
                or parse_intent(stripped, reply_at) == Intent.NEGATIVE
                or parse_intent(stripped, 1) == Intent.NEGATIVE
            )
        )
        if (
            not local_reply
            and not resent
            and not stale_reply
            and _approves(tip, stripped, reply_at)
        ):
            expected = hold.raw_request_blob
    limits = _ReplayLimits(cfg, session_id, headers, tip)
    carried_constraints: Optional[TIPDirective] = lead_ceiling
    if reply_at > 0 and tip is not None and not tip.cancel:
        reply_used = False
        if _one_request_tip(tip):
            _, _, reply_used = _directive_usage(
                approvals,
                session_id,
                _subagent(headers),
                scope_key(session_id, model, headers),
                scope_key(session_id, "", headers),
                body,
                reply_at,
            )
        if reply_used:
            carried_constraints = _void_approval(tip, keep_ceilings=False, surviving=lead_ceiling)
        else:
            carried_constraints = _merge_constraints(_non_approving_constraints(tip), lead_ceiling)
    inbound_hold_action = ""
    if hold is not None:
        if tip and tip.cancel and not stale_reply:
            inbound_hold_action = "cancel"
        elif tip and tip.estimate_only:
            inbound_hold_action = "estimate"
        elif local_reply:
            inbound_hold_action = "cancel"
        elif expected == hold.raw_request_blob:
            inbound_hold_action = "approve"
        else:
            inbound_hold_action = "reprompt"
    elif expired_hold:
        if tip and tip.cancel and not stale_reply:
            inbound_hold_action = "cancel"
        elif tip and tip.estimate_only:
            inbound_hold_action = "estimate"
        elif local_reply:
            inbound_hold_action = "cancel"
        elif not resent and not stale_reply and _approves(tip, stripped, reply_at):
            inbound_hold_action = "late_approve"
        elif verified_reply_at > 0:
            inbound_hold_action = "expired_merged"
    recognized_cancel = bool(
        (reply_at > 0 or inbound_hold_action == "cancel")
        and local_reply
        and not stale_reply
        and (bool(tip and tip.cancel) or not (tip and tip.estimate_only))
    )
    expired_inbound_bound = bool(
        expired_hold
        and inbound_hold_action in ("cancel", "estimate", "late_approve", "expired_merged")
    )
    if not matched_hold_id and cross_cancel_hold is not None:
        matched_hold_id = cross_cancel_hold.pending_id
    effective_superseded_at = (
        reply_at if reply_at > 0 else (superseded_at_list[0] if superseded_at_list else 0)
    )
    if effective_superseded_at == 0 and cross_cancel_hold is not None:
        effective_superseded_at = reply_start(body, cross_cancel_hold.raw_request_blob)
    superseded_lead_body, _ = _strip_superseded_lead(body, effective_superseded_at)
    superseded_reply_at = effective_superseded_at
    return _EvaluatorBodies(
        stripped,
        hold,
        expected,
        limits,
        local_reply=local_reply,
        stripped_directives=removed,
        reply_at=reply_at,
        reply_hold_blob=reply_hold_blob,
        verified_stripped=_removed_keys(removed),
        carried_constraints=carried_constraints,
        lookup_model=model,
        inbound_reply_hold_id=(
            hold.pending_id
            if hold is not None
            else (matched_hold_id if (reply_at > 0 or expired_inbound_bound) else "")
        ),
        inbound_hold_model=model if (hold is not None or expired_inbound_bound) else "",
        inbound_hold_action=inbound_hold_action,
        inbound_hold_expired=expired_inbound_bound,
        superseded_lead_body=superseded_lead_body,
        superseded_reply_at=superseded_reply_at,
        superseded_flat_offset=superseded_flat_offset,
        recognized_cancel=recognized_cancel,
        recognized_cancel_hold_id=matched_hold_id if recognized_cancel else "",
        verified_reply_at=verified_reply_at,
    )


def prepare_inbound(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
    _spent: Optional[list[bool]] = None,
    _identity_body: Optional[bytes] = None,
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
    identity_body = _identity_body if _identity_body is not None else body
    cfg = config or replace(load_config(), reservations_enabled=False)

    # Disabled → forward unchanged. This is the soft-launch path.
    if not cfg.enabled:
        return InboundGuardResult(outcome=GuardOutcome.passthrough(body))

    store = PendingStore(cfg.audit_db_path)
    subagent = _subagent(headers)
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, model, headers)
    session_scope_key = scope_key(session_id, "", headers)
    inbound_removed_list: list[tuple[int, TIPDirective]] = []
    superseded_flat_list: list[int] = []
    recovered_list: list[bool] = []
    lead_ceiling_list: list[TIPDirective] = []
    verified_at_list: list[int] = []
    existing_pending, resent, tip_directive, forward_body, reply_at = _inbound_hold(
        store,
        approvals,
        body,
        model,
        session_id,
        headers,
        removed_out=inbound_removed_list,
        identity_body=identity_body,
        superseded_flat_offset_out=superseded_flat_list,
        recovered_superseded_out=recovered_list,
        lead_ceiling_out=lead_ceiling_list,
        verified_reply_at_out=verified_at_list,
    )
    recovered_superseded = bool(recovered_list)
    superseded_flat_offset = superseded_flat_list[0] if superseded_flat_list else 0
    lead_ceiling = lead_ceiling_list[0] if lead_ceiling_list else None
    verified_reply_at = verified_at_list[0] if verified_at_list else reply_at
    inbound_stripped = _removed_keys(tuple(inbound_removed_list))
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
    if tip_directive is not None and tip_directive.cancel:
        existing = existing_pending
        if not subagent and existing is None:
            existing = store.latest_hold(session_id, headers=headers)
            if existing is None:
                existing = store.latest_hold(session_id, model=model, headers={})
        stale_cancel = bool(
            existing is not None
            and (
                recovered_superseded
                or _answered_other_hold(
                    approvals,
                    approval_key,
                    session_scope_key,
                    _reply_to(existing, identity_body, reply_at),
                    legacy_pairs_fn=partial(_legacy_reply_pairs, existing, identity_body, reply_at),
                )
            )
        )
        if stale_cancel and existing is not None and existing.expires_at > time.time():
            return InboundGuardResult(outcome=_held_response(existing))
        if not resent and not stale_cancel and (existing or tip_directive.bare):
            if not subagent:
                cancel_reply_at = reply_at
                if existing is not None and cancel_reply_at == 0:
                    cancel_reply_at = reply_start(identity_body, existing.raw_request_blob)
                cancel_flat_offset = superseded_flat_offset or (
                    _hold_prefix_flat_offset(
                        identity_body, existing.raw_request_blob, allow_mid_earlier=True
                    )
                    if existing is not None
                    else 0
                )
                sup_lead = (
                    _superseded_lead_key(
                        identity_body, cancel_reply_at, flat_offset=cancel_flat_offset
                    )
                    if session_id
                    else None
                )
                cancel_answer = (
                    _reply_to(existing, identity_body, cancel_reply_at)
                    if (
                        session_id
                        and existing is not None
                        and (cancel_reply_at > 0 or _has_consecutive_user_prefix(identity_body))
                    )
                    else None
                )
                approvals.cancel_hold(
                    session_scope_key,
                    approval_key,
                    session_id=session_id,
                    pending_id=existing.pending_id if existing else "",
                    discard_expired=True,
                    revoke=True,
                    superseded_lead=sup_lead,
                    answer=cancel_answer,
                )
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
        and not (
            tip_directive is not None and tip_directive.estimate_only and not tip_directive.cancel
        )
        and parse_intent(forward_body) == Intent.NEGATIVE
    ):
        existing_pending = store.latest_hold(session_id, model=model, headers={})

    # Read-only directive turn-dedup check in Phase 1 (commits strictly in
    # Phase 3). For persistent grants (`15m`/`session`), defer the `used &&
    # !active(final_approval_key)` check to Phase 3 where `final_model` is
    # known so a model-switching transform never drops an active grant.
    tip_turn = directive_turn = ""
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        directive_turn, added, used = _directive_usage(
            approvals,
            session_id,
            subagent,
            approval_key,
            session_scope_key,
            identity_body,
            reply_at,
        )
        cancelled = approvals.turn_cancelled(session_scope_key, approval_key, directive_turn)
        if added or (not persistent and used):
            if used:
                tip_directive = _void_approval(
                    tip_directive, keep_ceilings=False, surviving=lead_ceiling
                )
            else:
                tip_directive = _without_approval(tip_directive)
            directive_turn = ""
            spent.append(True)
        elif cancelled:
            tip_directive = _void_approval(
                tip_directive, keep_ceilings=True, surviving=lead_ceiling
            )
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
                response_body=build_block(_synthetic_decision(recent), recent),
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
            raw_body=identity_body,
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
            recovered_superseded=recovered_superseded,
            superseded_flat_offset=superseded_flat_offset,
        )
        if short_outcome is not None:
            return InboundGuardResult(outcome=short_outcome)

    return InboundGuardResult(
        context=InboundGuardContext(
            cfg=cfg,
            raw_body=identity_body,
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
            inbound_stripped=inbound_stripped,
            recovered_superseded=recovered_superseded,
            lead_ceiling=lead_ceiling,
            verified_reply_at=verified_reply_at,
            superseded_flat_offset=superseded_flat_offset,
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
        and not (
            ctx.tip_directive is not None
            and ctx.tip_directive.estimate_only
            and not ctx.tip_directive.cancel
        )
        and parse_intent(ctx.forward_body) == Intent.NEGATIVE
    ):
        model_pending = store.latest_hold(session_id, model=final_model, headers={})
    if model_pending is None:
        return InboundGuardResult(context=ctx)

    raw_reply_at = reply_start(ctx.raw_body, model_pending.raw_request_blob)
    resent = approvals.reply_used(approval_key, _question(model_pending, ctx.raw_body))
    model_expired = model_pending.expires_at <= time.time()
    hold_flat = (
        0
        if (raw_reply_at or resent)
        else _hold_prefix_flat_offset(
            ctx.raw_body, model_pending.raw_request_blob, allow_mid_earlier=model_expired
        )
    )
    active_flat = (
        _raw_reply_at_to_flat_offset(ctx.raw_body, raw_reply_at) if raw_reply_at > 0 else hold_flat
    )
    cross_hist_flat = max(
        ctx.superseded_flat_offset,
        _resolve_superseded_flat_offset(
            approvals,
            session_id,
            headers,
            ctx.raw_body,
            ctx.subagent,
            store=store,
            exclude_pending_id=model_pending.pending_id,
        ),
    )
    if cross_hist_flat > active_flat:
        raw_reply_at = 0
        hold_flat = 0
        cross_recovered = True
    else:
        cross_recovered = bool(ctx.recovered_superseded and raw_reply_at == 0 and hold_flat == 0)
    if cross_recovered:
        reply_at = ctx.reply_at
    elif resent:
        reply_at = 0
    else:
        reply_at = raw_reply_at
    any_no = bool(not model_expired)
    inbound_fwd = ctx.forward_body
    tip_directive = ctx.tip_directive
    cross_lead_ceiling = ctx.lead_ceiling
    if cross_recovered and tip_directive is not None and not tip_directive.cancel:
        tip_directive = _merge_constraints(
            _non_approving_constraints(tip_directive), ctx.lead_ceiling
        )
    cross_merged_directive: Optional[TIPDirective] = None
    cross_merged_removed: tuple[tuple[int, TIPDirective], ...] = ()
    cross_merged_held_blob = b""
    cross_flat_offset = 0
    cross_flat_allow_mid_earlier = False
    cross_verified_reply_at = ctx.verified_reply_at
    if raw_reply_at and not resent:
        cross_verified_reply_at = raw_reply_at
        tip_directive, inbound_fwd, reply_at, cross_removed = _strip_inbound_detailed(
            ctx.raw_body, model_pending, raw_reply_at
        )
        if cross_removed:
            cross_merged_removed = cross_removed
            cross_merged_directive = tip_directive or cross_removed[0][1]
            cross_merged_held_blob = model_pending.raw_request_blob
        else:
            inbound_fwd = ctx.forward_body
    elif hold_flat > 0 and not resent:
        local_reply_at, _ = _flat_offset_to_local_reply_at(ctx.raw_body, hold_flat)
        if local_reply_at > 0:
            cross_verified_reply_at = local_reply_at
        hist_stripped, hist_removed = _strip_trailing_history(ctx.raw_body, hold_flat)
        parse_body = hist_stripped if hist_stripped is not None else ctx.raw_body
        tip_directive, inbound_fwd, reply_at, cross_removed = _strip_inbound_detailed(
            parse_body, model_pending, local_reply_at
        )
        if (
            model_expired
            and not _approves(tip_directive, inbound_fwd, reply_at)
            and not (tip_directive and (tip_directive.cancel or tip_directive.estimate_only))
            and parse_intent(inbound_fwd, reply_at) == Intent.AMBIGUOUS
        ):
            lead_ceiling = _extract_trailing_unspent_ceilings(
                approvals, approval_key, session_id, ctx.subagent, ctx.raw_body, hold_flat
            )
            if lead_ceiling is not None:
                tip_directive = _merge_constraints(tip_directive, lead_ceiling)
                cross_lead_ceiling = _merge_constraints(cross_lead_ceiling, lead_ceiling)
        all_cross_removed = hist_removed + cross_removed
        if all_cross_removed:
            cross_merged_removed = all_cross_removed
            cross_merged_directive = tip_directive or all_cross_removed[0][1]
            cross_merged_held_blob = model_pending.raw_request_blob
            cross_flat_offset = hold_flat
            cross_flat_allow_mid_earlier = model_expired
        else:
            inbound_fwd = ctx.forward_body

    # When raw_reply_at > 0 or hold_flat > 0 (a genuine merged/split reply to
    # model_pending), Phase 2b evaluates that fresh reply segment rather than
    # Phase 1's block-0 spent flag.
    matched_cross_reply = bool((raw_reply_at or hold_flat) and not resent)
    spent_list: list[bool] = [] if matched_cross_reply else ([True] if ctx.spent else [])
    cross_directive_turn = ctx.directive_turn
    cross_tip_turn = ctx.tip_turn
    if matched_cross_reply:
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
            cancelled_cross = approvals.turn_cancelled(
                session_scope_key, approval_key, cross_directive_turn
            )
            if added_cross or (not persistent_cross and used_cross):
                tip_directive = (
                    _void_approval(tip_directive, keep_ceilings=False, surviving=cross_lead_ceiling)
                    if used_cross
                    else _without_approval(tip_directive)
                )
                cross_directive_turn = ""
                cross_tip_turn = ""
                spent_list.append(True)
            elif cancelled_cross:
                tip_directive = _void_approval(
                    tip_directive, keep_ceilings=True, surviving=cross_lead_ceiling
                )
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
        recovered_superseded=cross_recovered,
        superseded_flat_offset=hold_flat or ctx.superseded_flat_offset,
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
            cross_merged_removed=cross_merged_removed,
            cross_merged_held_blob=cross_merged_held_blob,
            cross_flat_offset=cross_flat_offset,
            cross_flat_allow_mid_earlier=cross_flat_allow_mid_earlier,
            lead_ceiling=cross_lead_ceiling,
            verified_reply_at=cross_verified_reply_at,
            superseded_flat_offset=hold_flat or ctx.superseded_flat_offset,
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
    return GuardOutcome(
        kind="block",
        response_body=build_rolling_cap_block(breach),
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
        response_body=build_hard_block(decision) if hard else build_block(decision),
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

    if (
        isinstance(ctx, InboundGuardContext)
        and ctx.cfg.enabled
        and ctx.deferred_cancel
        and not (ctx.tip_directive is not None and ctx.tip_directive.estimate_only)
    ):
        store = PendingStore(ctx.cfg.audit_db_path)
        _commit_cancel(ctx, ContextApprovals(store.path), final_model)

    est: Optional[RiskEstimate] = None
    decision: Optional[PreflightDecision] = None
    if ctx is not None and ctx.cfg.enabled:
        from ._context_window import get_model_max_context
        from .rolling_caps import _preview_rolling_caps

        cfg, tip = ctx.cfg, ctx.tip_directive
        est = _estimate_anchored(final_body, final_model, ctx.session_id)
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
            return _refuse_rolling_cap(cfg, ctx.session_id, breach, est, tip)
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
            return _refuse_limit(cfg, ctx.session_id, decision, est, tip)
        if estimate_only:
            return None  # Admission answers with the estimate and sends nothing.
    refusal = accounting.preview_admit(
        final_body,
        final_model,
        request_id,
        headers,
        precomputed_estimate=est,
        precomputed_decision=decision,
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
    _carried_constraints: Optional[TIPDirective] = None,
    _superseded_reply_at: int = 0,
    _superseded_flat_offset: int = 0,
) -> GuardOutcome:
    cfg = ctx.cfg
    if not cfg.enabled:
        return GuardOutcome.passthrough(final_body)

    session_id = ctx.session_id
    headers = ctx.headers
    subagent = ctx.subagent
    tip_directive = ctx.tip_directive
    is_est_only_turn = bool(tip_directive is not None and tip_directive.estimate_only)
    store = PendingStore(cfg.audit_db_path)
    if not is_est_only_turn:
        _maybe_expire_pending(store)
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, final_model, headers)
    session_scope_key = scope_key(session_id, "", headers)

    tip_turn = ctx.tip_turn
    directive_turn = ctx.directive_turn
    scope_replay = ctx.scope_replay
    late_pending = ctx.late_pending
    late_reply_hash = ctx.late_reply_hash
    earlier_hold_expired = False
    eval_body = final_body
    reply_at = ctx.reply_at

    _effective_flat_offset = ctx.superseded_flat_offset or _superseded_flat_offset
    if _effective_flat_offset == 0:
        _settled_hold = scope_replay or late_pending
        if _settled_hold is not None:
            _effective_flat_offset = _hold_prefix_flat_offset(
                ctx.raw_body, _settled_hold.raw_request_blob, allow_mid_earlier=True
            )
    _settled_prior = bool(
        scope_replay is not None
        or late_pending is not None
        or ctx.expired_to_discard
        or _superseded_reply_at > 0
        or _effective_flat_offset > 0
        or reply_at > 0
    )
    superseded_lead: Optional[tuple[str, int]] = (
        _superseded_lead_key(
            ctx.raw_body, _superseded_reply_at or reply_at, flat_offset=_effective_flat_offset
        )
        if (session_id and not subagent and not is_est_only_turn and _settled_prior)
        else None
    )
    superseded_committed = False

    # Execute deferred Phase 1 maintenance writes now that Phase 2 (Reroute /
    # transforms / final outbound DLP) has succeeded. Estimate-only operations
    # are strictly read-only on durable approval/hold/supersession tables.
    if not is_est_only_turn:
        _commit_cancel(ctx, approvals, final_model)
        keep_id = (
            scope_replay.pending_id
            if scope_replay is not None
            else (late_pending.pending_id if late_pending is not None else "")
        )
        if ctx.expired_to_discard:
            approvals.discard_and_record(
                ctx.expired_to_discard,
                session_id=session_id,
                discard_expired=not subagent,
                keep_id=keep_id or ctx.expired_to_discard,
                session_scope_key=session_scope_key,
                superseded_lead=superseded_lead,
            )
            superseded_committed = bool(superseded_lead)
        elif not subagent:
            store.discard_expired(session_id, keep_id=keep_id)

    # Commit directive turn-dedup tracking and enforce final_model approval_key.
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        if session_id:
            directive_turn = directive_turn or (subagent + approval_turn(ctx.raw_body, reply_at))
            added = (
                approvals.text_added_readonly(
                    session_scope_key, directive_turn, approval_turn(ctx.raw_body)
                )
                if is_est_only_turn
                else approvals.text_added(
                    session_scope_key, directive_turn, approval_turn(ctx.raw_body)
                )
            )
        else:
            directive_turn = directive_turn or (subagent + approval_fingerprint(ctx.raw_body))
            added = False
        used = approvals.reply_used(approval_key, directive_turn)
        cancelled = approvals.turn_cancelled(session_scope_key, approval_key, directive_turn)
        if added or used and not (persistent and approvals.active(approval_key)):
            if used:
                tip_directive = _void_approval(
                    tip_directive, keep_ceilings=False, surviving=ctx.lead_ceiling
                )
            else:
                tip_directive = _without_approval(tip_directive)
            if _carried_constraints is not None:
                tip_directive = _merge_constraints(tip_directive, _carried_constraints)
            directive_turn = ""
            tip_turn = ""
            _spent.append(True)
            # If Phase 1/2b authorized replay strictly from this now-spent
            # directive (not from an explicit human POSITIVE reply), refuse to
            # consume the hold without a valid claim.
            if scope_replay is not None and ctx.replay_from_directive:
                return _held_response(scope_replay)
        elif cancelled:
            tip_directive = _void_approval(
                tip_directive, keep_ceilings=True, surviving=ctx.lead_ceiling
            )
            if _carried_constraints is not None:
                tip_directive = _merge_constraints(tip_directive, _carried_constraints)
            directive_turn = ""
            tip_turn = ""
            _spent.append(True)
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
                response_body=build_block(_synthetic_decision(recent), recent),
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
            tip_directive=_carried_constraints,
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
            _carried_constraints=_carried_constraints,
        )

    # ── Estimate + decide (strictly on final post-transform body & model)
    model = final_model
    forward_body = eval_body
    body = ctx.raw_body
    try:
        est = _estimate_anchored(forward_body, model, session_id)
    except Exception as e:
        from . import _fail_closed_outcome

        _log.warning("spend_guard: estimator failure (blocked): %s", type(e).__name__)
        return _fail_closed_outcome(e)

    if late_pending is not None and not (tip_directive is not None and tip_directive.estimate_only):
        from ._context_window import get_model_max_context

        window = get_model_max_context(model)
        expired_input = late_pending.projected_input_tokens
        if expired_input is None:
            expired_input = late_pending.projected_tokens
        if window and est.projected_input_tokens <= expired_input + window * 0.1:
            tip_directive = tip_directive or TIPDirective(allow_scope="once")
        else:
            earlier_hold_expired = True
            remember_pairs: list[tuple[str, str]] = [(approval_key, late_reply_hash)]
            if ctx.inbound_model and ctx.inbound_model != model:
                remember_pairs.append(
                    (scope_key(session_id, ctx.inbound_model, headers), late_reply_hash)
                )
            approvals.discard_and_record(
                late_pending.pending_id,
                remember_keys=tuple(remember_pairs),
                session_scope_key=session_scope_key,
                superseded_lead=superseded_lead,
            )
            superseded_committed = bool(superseded_lead)
            tip_directive = _merge_constraints(
                _non_approving_constraints(tip_directive), _carried_constraints
            )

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
        if is_est_only_turn:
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
                return _refuse_rolling_cap(cfg, session_id, breach, est, tip_directive)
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
        # so an estimate-only check never decrements a persistent grant's budget
        # or writes durable hold/approval/supersession state.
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
                response_body=build_estimate(est),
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
            tx_superseded = None if superseded_committed else superseded_lead
            if claim_turn and scope_replay is None and late_pending is None:
                if not approvals.claim_reply(
                    approval_key,
                    tip_turn,
                    session_scope_key=session_scope_key,
                    superseded_lead=tx_superseded,
                ):
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                if tx_superseded is not None:
                    superseded_committed = True
                    tx_superseded = None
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
                        superseded_lead=tx_superseded,
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                if not consumed_exp:
                    _cancel_admission()
                    return _held_response(late_pending)
                grant_created_in_tx = has_persistent_grant
                if tx_superseded is not None:
                    superseded_committed = True
                    tx_superseded = None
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
                        superseded_lead=tx_superseded,
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                consumed = scope_replay if claimed else None
                grant_created_in_tx = bool(claimed and has_persistent_grant)
                if consumed is None:
                    _cancel_admission()
                    latest_row = store.get_by_id(scope_replay.pending_id)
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
                if tx_superseded is not None:
                    superseded_committed = True
                    tx_superseded = None
            if has_persistent_grant and not grant_created_in_tx:
                # The approval of an expired hold has recorded the turn already.
                turn = "" if late_pending is not None else directive_turn
                approvals.create(
                    approval_key,
                    tip_directive,
                    est,
                    turn,
                    session_scope_key=session_scope_key,
                    superseded_lead=tx_superseded,
                )
                if tx_superseded is not None:
                    superseded_committed = True
                    tx_superseded = None
            if not superseded_committed and superseded_lead is not None:
                approvals.mark_superseded_lead(
                    session_scope_key, superseded_lead[0], superseded_lead[1]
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
            return _refuse_limit(cfg, session_id, decision, est, tip_directive)

        # ── Block → store pending atomically, return block JSON
        _cancel_admission()  # blocked requests never reach the provider
        if not decision.requires_approval:
            return _refuse_limit(cfg, session_id, decision, est, tip_directive)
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
                response_body=build_block_subagent(decision, grant_helps)
                if subagent
                else build_block_session_identity_unavailable(decision),
                http_status=402,
                decision=decision,
                audit_event="block",
            )

        def _build_hold_response(pending_obj: PendingRequest) -> bytes:
            resp = build_block(decision, pending_obj)
            if earlier_hold_expired:
                payload = json.loads(resp)
                payload["error"]["message"] = (
                    "The earlier hold expired and this request grew by more than 10% of the model context window. Review this new estimate and reply yes to approve this request."
                )
                resp = json.dumps(payload).encode()
            return resp

        existing_active_out: list[PendingRequest] = []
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
            tx_superseded = None if superseded_committed else superseded_lead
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
                preserve_active_out=existing_active_out,
                superseded_scope_key=session_scope_key,
                superseded_lead=tx_superseded,
            )
            if not existing_active_out and _patched_remember:
                approvals.remember_reply(approval_key, _question(pending, body))
            response = pending.block_response or _build_hold_response(pending)
        except Exception as e:
            # The policy already decided BLOCK. A pending-store failure must
            # never downgrade that into a forward (which is what raising into
            # a permissive outer handler would do) — synthesize the block
            # without a pending row instead. Reply-to-approve is unavailable
            # for this request; the response says so.
            store_failure = type(e).__name__
        if existing_active_out:
            existing_active = existing_active_out[0]
            if existing_active.request_hash == hash_request(forward_body, model):
                return _held_response(existing_active)
            _audit(
                cfg,
                "reprompt",
                session_id,
                decision_str="reprompt",
                reason=f"existing_active_hold_preserved:{decision.reason}",
                pending_id=existing_active.pending_id,
                projected_tokens=existing_active.projected_tokens,
                tip=tip_directive,
            )
            return GuardOutcome(
                kind="reprompt",
                response_body=build_reprompt(existing_active),
                http_status=402,
                decision=decision,
                pending_id=existing_active.pending_id,
                audit_event="reprompt",
            )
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
                response_body=build_block_store_unavailable(decision),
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
        body, model, session_id, headers = replaced.request
        if replaced.authoritative_cfg is not None:
            config = replaced.authoritative_cfg
    admit_model = model
    routed_inbound_hold = False
    if (
        replaced is not None
        and replaced.inbound_hold_model
        and replaced.inbound_hold_model != model
        and replaced.inbound_reply_hold_id
        and replaced.inbound_hold_action
        in ("approve", "cancel", "estimate", "reprompt", "late_approve", "expired_merged")
    ):
        route_cfg = config or replace(load_config(), reservations_enabled=False)
        if route_cfg.enabled:
            route_store = PendingStore(route_cfg.audit_db_path)
            inbound_hold = route_store.get_by_id(replaced.inbound_reply_hold_id)
            if inbound_hold is not None and inbound_hold.status in ("pending", "expired"):
                # Active or expired inbound hold (including one that expired
                # while hooks ran) takes precedence over a model-switching
                # hook's target model, matching default Phase 1.
                model = replaced.inbound_hold_model
                routed_inbound_hold = True
    if (
        replaced is not None
        and not routed_inbound_hold
        and replaced.recognized_cancel
        and replaced.recognized_cancel_hold_id
    ):
        cancel_cfg = config or replace(load_config(), reservations_enabled=False)
        if cancel_cfg.enabled:
            cancel_store = PendingStore(cancel_cfg.audit_db_path)
            inbound_hold = cancel_store.get_by_id(replaced.recognized_cancel_hold_id)
            live_hold = (
                None
                if _subagent(headers)
                else cancel_store.latest_hold(session_id, model=model, headers=headers)
            )
            if _hold_ownership_transferred(inbound_hold, live_hold, model):
                assert inbound_hold is not None
                if not _subagent(headers):
                    cancel_reply_at = replaced.superseded_reply_at
                    if cancel_reply_at == 0:
                        cancel_reply_at = reply_start(body, inbound_hold.raw_request_blob)
                    cancel_flat_offset = (
                        replaced.superseded_flat_offset
                        or _hold_prefix_flat_offset(
                            body, inbound_hold.raw_request_blob, allow_mid_earlier=True
                        )
                    )
                    sup_lead = (
                        _superseded_lead_key(body, cancel_reply_at, flat_offset=cancel_flat_offset)
                        if (session_id and (cancel_reply_at > 0 or cancel_flat_offset > 0))
                        else None
                    )
                    cancel_turn = ""
                    if replaced.verified_stripped:
                        subagent_id = _subagent(headers)
                        cancel_turn = (
                            (subagent_id + approval_turn(body, cancel_reply_at))
                            if session_id
                            else (subagent_id + approval_fingerprint(body))
                        )
                    ContextApprovals(cancel_store.path).cancel_hold(
                        scope_key(session_id, "", headers),
                        scope_key(session_id, model, headers),
                        session_id=session_id,
                        pending_id=inbound_hold.pending_id,
                        discard_expired=True,
                        revoke=True,
                        superseded_lead=sup_lead,
                        remember_turn=cancel_turn,
                        answer=(
                            _reply_to(inbound_hold, body, cancel_reply_at)
                            if (
                                session_id
                                and (cancel_reply_at > 0 or _has_consecutive_user_prefix(body))
                            )
                            else None
                        ),
                    )
                _audit(
                    cancel_cfg,
                    "cancel",
                    session_id,
                    decision_str="cancel",
                    reason="tip_directive_cancel",
                    pending_id=inbound_hold.pending_id,
                    projected_tokens=inbound_hold.projected_tokens,
                )
                return GuardOutcome(
                    kind="cancel",
                    response_body=build_cancelled(inbound_hold),
                    http_status=200,
                    pending_id=inbound_hold.pending_id,
                    audit_event="cancel",
                )
    if (
        replaced is not None
        and replaced.inbound_switched
        and not replaced.recognized_cancel
        and replaced.recognized_constraints is not None
        and replaced.recognized_constraints.estimate_only
        and replaced.final_body is not None
    ):
        # Resolve carried estimate-only intent before terminal cancel/reprompt
        # on an unrelated hold can mutate state or block the estimate.
        est_cfg = config or replace(load_config(), reservations_enabled=False)
        if est_cfg.enabled:
            est_ctx = InboundGuardContext(
                cfg=est_cfg,
                raw_body=body,
                forward_body=replaced.final_body,
                inbound_model=admit_model,
                session_id=session_id,
                headers=dict(headers),
                subagent=_subagent(headers),
                tip_directive=replaced.recognized_constraints,
                tip_turn="",
                directive_turn="",
                spent=False,
                scope_replay=None,
                late_pending=None,
                late_reply_hash="",
                reply_at=0,
                existing_pending_id="",
                expired_to_discard="",
                replay_from_directive=False,
                deferred_cancel=False,
                resent_hold=False,
                inbound_stripped=(),
            )
            if replaced.before_replay is not None:
                refusal = replaced.before_replay(est_ctx, replaced.final_body)
                if refusal is not None:
                    return refusal
            return _admit_final(
                est_ctx,
                replaced.final_body,
                admit_model,
                target_url=target_url,
                _spent=[],
                _carried_constraints=replaced.recognized_constraints,
                _superseded_reply_at=(
                    replaced.superseded_reply_at if replaced.superseded_reply_at > 0 else 0
                ),
                _superseded_flat_offset=replaced.superseded_flat_offset,
            )
    spent: list[bool] = []
    prep_body = (
        replaced.superseded_lead_body
        if (replaced is not None and replaced.superseded_lead_body is not None)
        else body
    )
    prep = prepare_inbound(
        prep_body,
        model,
        session_id,
        headers,
        config=config,
        _spent=spent,
        _identity_body=body if prep_body is not body else None,
    )
    if prep.outcome is not None:
        if (
            prep.outcome.kind not in ("cancel", "estimate")
            and replaced is not None
            and not (
                replaced.recognized_constraints is not None
                and replaced.recognized_constraints.estimate_only
            )
            and (replaced.superseded_reply_at > 0 or replaced.superseded_flat_offset > 0)
            and session_id
            and not _subagent(headers)
        ):
            sup_cfg = config or replace(load_config(), reservations_enabled=False)
            sup_key = _superseded_lead_key(
                body, replaced.superseded_reply_at, flat_offset=replaced.superseded_flat_offset
            )
            if sup_cfg.enabled and sup_key is not None:
                ContextApprovals(PendingStore(sup_cfg.audit_db_path).path).mark_superseded_lead(
                    scope_key(session_id, "", headers),
                    sup_key[0],
                    sup_key[1],
                )
        if (
            replaced is not None
            and replaced.final_body is not None
            and prep.outcome.kind == "forward"
            and prep.outcome.body == prep_body
        ):
            return replace(prep.outcome, body=replaced.final_body)
        return prep.outcome
    assert prep.context is not None
    ctx = prep.context
    if (
        replaced is not None
        and replaced.reroute_stripped
        and ctx.scope_replay is None
        and ctx.late_pending is None
        and (not ctx.existing_pending_id or ctx.expired_to_discard == ctx.existing_pending_id)
        and ctx.tip_directive is not None
        and not ctx.tip_directive.estimate_only
        and (
            ctx.tip_directive.allow_scope
            or ctx.tip_directive.bypass
            or ctx.tip_directive.max_cost_usd is not None
            or ctx.tip_directive.max_tokens is not None
        )
    ):
        # Reroute already stripped a fresh turn's approval/skip directive before
        # hooks ran and no active hold or late approval applies (including when
        # a new turn supersedes an expired hold). Keep explicit ceilings as
        # non-approving constraints and keep deferred_cancel, without letting a
        # fresh reroute-stripped directive bypass a fresh hold.
        kept = (
            _without_approval(ctx.tip_directive)
            if (
                ctx.tip_directive.max_cost_usd is not None
                or ctx.tip_directive.max_tokens is not None
            )
            else None
        )
        ctx = replace(ctx, tip_directive=kept, tip_turn="", directive_turn="")
    final_body = ctx.forward_body
    carried_constraints: Optional[TIPDirective] = (
        replaced.recognized_constraints if replaced is not None else None
    )
    if replaced is not None and not routed_inbound_hold and replaced.recognized_cancel:
        discarded = None
        if not _subagent(ctx.headers):
            store = PendingStore(ctx.cfg.audit_db_path)
            approvals = ContextApprovals(store.path)
            if replaced.recognized_cancel_hold_id:
                discarded = store.get_by_id(replaced.recognized_cancel_hold_id)
            cancel_reply_at = replaced.superseded_reply_at
            if cancel_reply_at == 0 and discarded is not None:
                cancel_reply_at = reply_start(body, discarded.raw_request_blob)
            cancel_flat_offset = replaced.superseded_flat_offset or (
                _hold_prefix_flat_offset(body, discarded.raw_request_blob, allow_mid_earlier=True)
                if discarded is not None
                else 0
            )
            sup_lead = (
                _superseded_lead_key(body, cancel_reply_at, flat_offset=cancel_flat_offset)
                if (ctx.session_id and (cancel_reply_at > 0 or cancel_flat_offset > 0))
                else None
            )
            cancel_turn = ""
            if replaced.verified_stripped or ctx.directive_turn:
                cancel_turn = ctx.directive_turn or (
                    (ctx.subagent + approval_turn(body, cancel_reply_at))
                    if ctx.session_id
                    else (ctx.subagent + approval_fingerprint(body))
                )
            approvals.cancel_hold(
                scope_key(ctx.session_id, "", ctx.headers),
                scope_key(ctx.session_id, model, ctx.headers),
                session_id=ctx.session_id,
                pending_id=replaced.recognized_cancel_hold_id,
                discard_expired=True,
                revoke=True,
                superseded_lead=sup_lead,
                remember_turn=cancel_turn,
                answer=(
                    _reply_to(discarded, body, cancel_reply_at)
                    if (
                        ctx.session_id
                        and discarded is not None
                        and (cancel_reply_at > 0 or _has_consecutive_user_prefix(body))
                    )
                    else None
                ),
            )
        cancel_pid = (
            discarded.pending_id if discarded is not None else replaced.recognized_cancel_hold_id
        )
        _audit(
            ctx.cfg,
            "cancel",
            ctx.session_id,
            decision_str="cancel",
            reason="tip_directive_cancel",
            pending_id=cancel_pid,
            projected_tokens=discarded.projected_tokens if discarded is not None else 0,
            tip=ctx.tip_directive,
        )
        return GuardOutcome(
            kind="cancel",
            response_body=build_cancelled(discarded),
            http_status=200,
            pending_id=cancel_pid or None,
            audit_event="cancel",
        )
    if replaced is not None and ctx.scope_replay is not None:
        unrelated_hold = bool(
            replaced.inbound_reply_hold_id
            and ctx.scope_replay.pending_id != replaced.inbound_reply_hold_id
        )
        if unrelated_hold:
            if carried_constraints is not None and carried_constraints.estimate_only:
                # Never consume/replay an unrelated hold for an estimate-only reply.
                ctx = replace(
                    ctx,
                    scope_replay=None,
                    tip_directive=_merge_constraints(ctx.tip_directive, carried_constraints),
                )
            else:
                # Merged reply targeted a different inbound hold before a model switch.
                return _held_response(ctx.scope_replay)
        elif carried_constraints is not None:
            ctx = replace(
                ctx,
                tip_directive=_merge_constraints(ctx.tip_directive, carried_constraints),
            )
    if replaced is not None and ctx.late_pending is not None:
        unrelated_late = bool(
            replaced.inbound_reply_hold_id
            and ctx.late_pending.pending_id != replaced.inbound_reply_hold_id
        )
        if unrelated_late:
            if carried_constraints is not None and carried_constraints.estimate_only:
                ctx = replace(
                    ctx,
                    late_pending=None,
                    late_reply_hash="",
                    expired_to_discard="",
                    tip_directive=_merge_constraints(ctx.tip_directive, carried_constraints),
                )
            else:
                inbound_hold = PendingStore(ctx.cfg.audit_db_path).get_by_id(
                    replaced.inbound_reply_hold_id
                )
                if (
                    inbound_hold is not None
                    and inbound_hold.status == "pending"
                    and inbound_hold.expires_at > time.time()
                ):
                    return _held_response(inbound_hold)
                ctx = replace(
                    ctx,
                    late_pending=None,
                    late_reply_hash="",
                    expired_to_discard="",
                    tip_directive=carried_constraints,
                    tip_turn="",
                    directive_turn="",
                )
    if replaced is not None and replaced.final_body is not None and ctx.scope_replay is None:
        if replaced.verified_stripped is None or (
            ctx.forward_body != ctx.raw_body
            and not set(ctx.inbound_stripped).issubset(set(replaced.verified_stripped))
        ):
            from . import _fail_closed_outcome

            return _fail_closed_outcome(
                ValueError("could not safely strip control directive from transformed body")
            )
        final_body = replaced.final_body
        if carried_constraints is not None:
            merged_tip = _merge_constraints(ctx.tip_directive, carried_constraints)
            ctx = replace(ctx, tip_directive=merged_tip)
    if replaced is not None and replaced.before_replay is not None:
        refusal = replaced.before_replay(ctx, final_body)
        if refusal is not None:
            return refusal
    final_model = model if ctx.scope_replay is not None else admit_model
    outcome = _admit_final(
        ctx,
        final_body,
        final_model,
        target_url=target_url,
        _spent=spent,
        _carried_constraints=carried_constraints,
        _superseded_reply_at=(
            replaced.superseded_reply_at
            if (replaced is not None and replaced.superseded_reply_at > 0)
            else 0
        ),
        _superseded_flat_offset=(replaced.superseded_flat_offset if replaced is not None else 0),
    )
    if spent and outcome.kind in ("forward", "forward_modified", "replay"):
        outcome.tip_spent = True
    if replaced is not None and outcome.kind in ("forward", "forward_modified", "replay"):
        admitted_body = outcome.body if outcome.body is not None else final_body
        replaced.admitted.append((admitted_body, final_model, _mandatory_config_key(ctx.cfg)))
    if (
        replaced is not None
        and outcome.kind == "replay"
        and ctx.scope_replay is not None
        and outcome.pending_id == ctx.scope_replay.pending_id
    ):
        replaced.released.append(ctx.scope_replay)
    return outcome


def _reply_to(pending: PendingRequest, body: bytes, reply_at: int) -> tuple[str, str]:
    """The modality-aware keys of a reply, and of that reply with the held question."""
    del reply_at
    reply = f"reply:{_modality_turn_identity(body)}"
    return reply, f"{reply}:{_modality_turn_identity(pending.raw_request_blob)}"


def _legacy_reply_to(
    pending: PendingRequest, body: bytes, reply_at: int
) -> Optional[tuple[str, str]]:
    """Pre-upgrade text-only ``_reply_to`` key (exact ``d49e1636`` offset semantics), else ``None``."""
    if _has_non_text_user_parts(body) or _has_non_text_user_parts(pending.raw_request_blob):
        return None
    reply = f"reply:{approval_turn(body, reply_at)}"
    return reply, f"{reply}:{approval_turn(pending.raw_request_blob)}"


def _legacy_reply_pairs(
    pending: PendingRequest, body: bytes, reply_at: int
) -> tuple[tuple[str, str], ...]:
    """Pre-m2 ownership key pairs (182bd345 streaming, a893e533 modality, d49e1636 text-only)."""
    pairs: list[tuple[str, str]] = []
    # 1) 182bd345 bare streaming digest (strip 'm2:' prefix — no re-hashing).
    cur_body = _modality_turn_identity(body).removeprefix("m2:")
    cur_held = _modality_turn_identity(pending.raw_request_blob).removeprefix("m2:")
    bare_stream = f"reply:{cur_body}"
    pairs.append((bare_stream, f"{bare_stream}:{cur_held}"))
    # 2) a893e533 modality-aware digest (both text and multimodal turns).
    a893_reply = f"reply:{_legacy_a893_modality_identity(body)}"
    pairs.append(
        (a893_reply, f"{a893_reply}:{_legacy_a893_modality_identity(pending.raw_request_blob)}")
    )
    # 3) d49e1636 text-only digest (exact reply_at semantics, plus full-turn fallback when reply_at == 0).
    if not _has_non_text_user_parts(body) and not _has_non_text_user_parts(
        pending.raw_request_blob
    ):
        held_text = approval_turn(pending.raw_request_blob)
        exact_turn = approval_turn(body, reply_at)
        exact_reply = f"reply:{exact_turn}"
        pairs.append((exact_reply, f"{exact_reply}:{held_text}"))
        if reply_at == 0:
            full_turn = approval_turn(body, None)
            if full_turn != exact_turn:
                full_reply = f"reply:{full_turn}"
                pairs.append((full_reply, f"{full_reply}:{held_text}"))
    return tuple(pairs)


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
    authorize one send.
    """
    if tip is None or tip.allow_scope in ("15m", "session"):
        return False
    return bool(
        tip.allow_scope == "once"
        or tip.bypass
        or tip.max_cost_usd is not None
        or tip.max_tokens is not None
    )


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
