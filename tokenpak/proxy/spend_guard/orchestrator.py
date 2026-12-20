# SPDX-License-Identifier: Apache-2.0
"""Glue layer that turns guard primitives into a single ``GuardOutcome``.

The proxy hook (``proxy/server.py``) calls :func:`evaluate` with the raw
inbound bytes and gets back a tagged outcome. All multi-step interaction
(estimate → policy → pending → intent → replay → audit) lives here so the
proxy hot path stays small.

This module is built up in stages. The initial revision wires
estimate + policy + pending only. Subsequent revisions add intent parsing,
TIP-header handling, and audit logging.
"""

from __future__ import annotations

__all__ = (
    "GuardOutcome",
    "PendingRequest",
    "PendingStore",
    "SpendGuardConfig",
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
    "run_estimate",
)


import json
import logging
import threading
import time
from dataclasses import replace
from typing import Any, Optional

from .approvals import ContextApprovals, ReplyClaimLost, scope_key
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
from .contracts import GuardOutcome, OutcomeKind, PendingRequest, PreflightDecision, TIPDirective
from .estimator import estimate as run_estimate
from .intent import Intent, approval_fingerprint, approval_turn, has_human_text, parse_intent
from .pending import PendingStore, hash_request
from .policy import SpendGuardConfig, decide, load_config
from .usage_anchor import project_or_none, reply_start

_log = logging.getLogger(__name__)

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


def _held_response(pending: PendingRequest) -> GuardOutcome:
    return GuardOutcome(
        kind="block",
        response_body=pending.block_response or build_block(_synthetic_decision(pending), pending),
        http_status=402,
        pending_id=pending.pending_id,
        audit_event="pending_waiting",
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
    try:
        expired = store.expire_old()
        if expired:
            _log.info("spend_guard: expired %d stale pending request(s)", expired)
    except Exception as e:
        _log.debug("spend_guard: pending expiry sweep failed: %s", e)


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


def evaluate(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
    target_url: str = "",
) -> GuardOutcome:
    """Run the full pre-send pipeline.

    Returns a :class:`GuardOutcome` the proxy hook will interpret. A
    forwarded outcome whose request carried a one-request TIP directive that
    an earlier request of its user turn already used has ``tip_spent`` set.
    """
    spent: list[bool] = []
    outcome = _evaluate(
        body,
        model,
        session_id,
        headers,
        config=config,
        target_url=target_url,
        _spent=spent,
    )
    if spent and outcome.kind in ("forward", "forward_modified", "replay"):
        outcome.tip_spent = True
    return outcome


def _evaluate(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig],
    target_url: str,
    _spent: list[bool],
    _tip_claimed: bool = False,
) -> GuardOutcome:
    """Run the full pre-send pipeline (see :func:`evaluate`).

    Returns a :class:`GuardOutcome` the proxy hook will interpret.
    Failure posture: unmeasurable rolling usage and pending-store write
    failures fail CLOSED (block); anything that still raises out of here
    is converted to a fail-closed 402 by the public ``evaluate`` wrapper
    in ``__init__.py``. Estimator failures also block before provider send.
    """
    # Without *config* no reservation store checks this request. The file can
    # have changed since the proxy read it, so the fleet caps are checked here.
    cfg = config or replace(load_config(), reservations_enabled=False)

    # Disabled → forward unchanged. This is the soft-launch path.
    if not cfg.enabled:
        return GuardOutcome.passthrough(body)

    # Reconcile stale pending rows (first call in the process + periodic), and
    # find the held request that this one can be the reply to.
    store = PendingStore(cfg.audit_db_path)
    _maybe_expire_pending(store)
    # A subagent has the session id of the main conversation, but its messages answer
    # no question there. Its own requests are never held, because nobody can answer in it.
    subagent = _subagent(headers)
    existing_pending = (
        None if subagent else store.latest_hold(session_id, model=model, headers=headers)
    )
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, model, headers)
    reply_at = reply_start(body, existing_pending.raw_request_blob) if existing_pending else 0
    # The hold can be for this whole message. Then the end of it is no answer. It can look
    # like one, because a directive without text is no part of the comparison.
    resent = existing_pending is not None and approvals.reply_used(
        approval_key, _question(existing_pending, body)
    )
    if resent:
        reply_at = 0
    # A reply of "no" releases nothing. So it counts at the end of any message while a
    # request is held, also behind a question that replaced the held one.
    any_no = existing_pending and existing_pending.expires_at > time.time()

    # TIP header parse + strip. Imported lazily so the earlier stages can
    # run before this lands. Until tip_header.py exists, treat as no-op.
    tip_directive = None
    forward_body = body
    try:
        from .tip_header import parse_and_strip_tip_header

        tip_directive, forward_body = parse_and_strip_tip_header(body, reply_at)
        if (
            reply_at
            and existing_pending.expires_at <= time.time()
            and not _tip_acts(tip_directive)
            and not (tip_directive and tip_directive.cancel)
            and parse_intent(forward_body, reply_at) == Intent.AMBIGUOUS
        ):
            # New text behind a question whose hold has expired is no answer. The
            # directive in front of the question counts again, for example its limit.
            first, stripped = parse_and_strip_tip_header(forward_body)
            if first is not None and not first.cancel:
                reply_at, tip_directive, forward_body = 0, first, stripped
    except ImportError:
        pass
    except Exception as e:
        _log.debug("spend_guard: TIP header parse failed: %s", e)
    if subagent and _tip_acts(tip_directive):
        # A model wrote this message. Only the user can approve.
        tip_directive = _without_approval(tip_directive)
        _spent.append(True)
    if _tip_claimed:
        # Re-evaluation after another request of this turn claimed its
        # one-request directive: the body is forwarded stripped as usual,
        # and no directive (including a second stacked one) applies.
        tip_directive = None
        _spent.append(True)

    # TIP cancel — discard any pending and acknowledge.
    if tip_directive is not None and tip_directive.cancel:
        existing = existing_pending
        if not subagent:
            approvals.revoke(approval_key)
            if existing is None:
                # Legacy holds lack caller scope. They can be cancelled within
                # their session/model, but must never grant a scoped approval.
                existing = store.latest_hold(session_id, model=model, headers={})
            store.discard_expired(session_id, keep_id=existing.pending_id if existing else "")
        if not resent and (existing or tip_directive.bare):
            if existing:
                store.discard(existing.pending_id)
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
            return GuardOutcome(
                kind="cancel",
                response_body=build_cancelled(existing),
                http_status=200,
                pending_id=existing.pending_id if existing else None,
                audit_event="cancel",
            )
        # Nothing to cancel, and the user typed more than the directive: evaluate that.
        # When it is sent again, its own text is what the hold is for.
        tip_directive = _without_approval(tip_directive)
        _spent.append(True)

    # Pending check + intent parse.
    if not subagent:
        if existing_pending is None and parse_intent(forward_body) == Intent.NEGATIVE:
            existing_pending = store.latest_hold(session_id, model=model, headers={})
        store.discard_expired(
            session_id, keep_id=existing_pending.pending_id if existing_pending else ""
        )

    def _evaluate_after_lost_claim() -> GuardOutcome:
        # Another request of this turn claimed its one-request directive
        # first. Evaluate this one again from the start with no directive.
        return _evaluate(
            body,
            model,
            session_id,
            headers,
            config=cfg,
            target_url=target_url,
            _spent=_spent,
            _tip_claimed=True,
        )

    late_pending = None
    scope_replay = None
    late_reply_hash = ""
    earlier_hold_expired = False
    # ── A directive approves once for its user turn.
    #    OpenAI Chat (``role: "tool"``) and Responses (``function_call_output``)
    #    tool loops resend the same user turn with tool results appended, so
    #    the directive is parsed again on every loop request, and when a client
    #    merges another message behind it. The directive counts for the text that
    #    it came with, so a text added later needs its own approval, also when
    #    the directive was refused before. Once a one-request directive has
    #    authorized a send, later requests of its turn are evaluated without it.
    #    ``allow=15m`` and ``allow=session`` save one grant and count for the
    #    rest of their own turn while that grant is active.
    tip_turn = directive_turn = ""
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        if session_id:
            directive_turn = subagent + approval_turn(body, reply_at)
            # The user can change the model between two requests of one message.
            any_model = scope_key(session_id, "", headers)
            added = approvals.text_added(any_model, directive_turn, approval_turn(body))
        else:
            # A script without a session can send the same text each day. Only the
            # content of the message tells which run it is.
            directive_turn, added = subagent + approval_fingerprint(body), False
        used = approvals.reply_used(approval_key, directive_turn)
        if added or used and not (persistent and approvals.active(approval_key)):
            tip_directive = None if used else _without_approval(tip_directive)
            directive_turn = ""
            _spent.append(True)
        elif not persistent:
            tip_turn = directive_turn
    # ── Anti-loop runs before any pending reply is matched: a byte-identical
    #    retry of a blocked request (for example a blocked "continue" turn)
    #    is the held request again, not a reply approving it. Return the
    #    cached block without re-running the estimator. A TIP that approves,
    #    caps or asks for an estimate skips it; a TIP that does none of
    #    these (``reroute=skip``, ``reason=``, an unknown key) does not.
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
        return GuardOutcome(
            kind="block",
            response_body=build_block(_synthetic_decision(recent), recent),
            http_status=402,
            pending_id=recent.pending_id,
            audit_event="anti_loop_hit",
        )

    if existing_pending is not None:
        try:
            from .replay import resolve_pending

            intent = parse_intent(forward_body, reply_at)
            if any_no and parse_intent(forward_body, 1) == Intent.NEGATIVE:
                intent = Intent.NEGATIVE
            if not has_human_text(forward_body) and not _tip_acts(tip_directive):
                return _held_response(existing_pending)
            reply_hash = directive_turn or approval_fingerprint(forward_body)
            approving = intent == Intent.POSITIVE or (
                tip_directive is not None
                and (tip_directive.allow_scope or tip_directive.bypass)
                and intent != Intent.NEGATIVE
            )
            expired = existing_pending.expires_at <= time.time()
            if not _tip_acts(tip_directive) and (
                existing_pending.request_hash == h
                or approval_turn(existing_pending.raw_request_blob) == approval_turn(forward_body)
            ):
                # The held request itself, resent after the anti-loop window or
                # in another shape, or a later request of the same user
                # turn (a tool loop appending results), is not a reply to the
                # hold: a held "continue" turn never approves itself. An
                # expired copy is evaluated as a new request. Only a TIP
                # directive that acts (see ``_tip_acts``) added to the turn
                # approves it.
                if not expired:
                    return _held_response(existing_pending)
                approving = False
            # The text behind a used directive ("go") is used too.
            if approving and (_spent or approvals.reply_used(approval_key, reply_hash)):
                if not expired:
                    return _held_response(existing_pending)
                # A used reply cannot authorize another send, but it must
                # not pin an expired hold forever either.
                approving = False
                tip_directive = None
            if expired and approving:
                late_pending = existing_pending
                late_reply_hash = reply_hash
            elif expired:
                store.discard(existing_pending.pending_id)
                if intent == Intent.NEGATIVE:
                    approvals.revoke(approval_key)
                    return GuardOutcome(
                        kind="cancel",
                        response_body=build_cancelled(existing_pending),
                        http_status=200,
                        pending_id=existing_pending.pending_id,
                        audit_event="cancel",
                    )
                # A new human request supersedes an expired hold and is
                # evaluated normally; it does not inherit any approval.
            if not expired and approving:
                # All replay approvals use the same estimation and cap path
                # as fresh requests before consuming the held bytes.
                scope_replay = existing_pending
                forward_body = existing_pending.raw_request_blob
                outcome = None
            elif expired:
                outcome = None  # Expired bytes are never replayed.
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
                if outcome.kind == "cancel":
                    approvals.revoke(approval_key)
                _audit(
                    cfg,
                    outcome.audit_event or "pending",
                    session_id,
                    decision_str=outcome.kind,
                    reason=f"pending_intent_resolved:{intent.value}",
                    pending_id=existing_pending.pending_id,
                    projected_tokens=existing_pending.projected_tokens,
                    tip=tip_directive,
                )
                return outcome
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
            return GuardOutcome(
                kind="block",
                response_body=build_pending_waiting(existing_pending),
                http_status=402,
                pending_id=existing_pending.pending_id,
                audit_event="pending_waiting",
            )

    # ── Estimate + decide
    try:
        est = _estimate_anchored(forward_body, model, session_id)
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
        from .block_response import build_rolling_cap_block
        from .rolling_caps import (
            RollingCapsConfig,
            check_rolling_caps_and_admit,
            record_session_agent,
        )

        # Agent attribution — case-insensitive header lookup.
        agent_id = ""
        for hk, hv in (headers or {}).items():
            if str(hk).lower() == "x-tokenpak-agent":
                agent_id = str(hv).strip().lower()
                break
        if agent_id and session_id:
            record_session_agent(session_id, agent_id)
        # A request without the header has no agent to charge, so only the
        # fleet caps can restrain it, and only those that the operator set.
        # With durable reservations the store checks such a request itself.
        fleet_caps = {
            name: cfg.fleet_cap(name, tagged=bool(agent_id))
            for name in ("max_cost_usd", "max_tokens_total", "max_cache_read_tokens")
        }
        if cfg.rolling_caps_enabled and (
            agent_id
            or (not cfg.reservations_enabled and any(cap > 0 for cap in fleet_caps.values()))
        ):
            rc_cfg = RollingCapsConfig(
                enabled=cfg.rolling_caps_enabled,
                window_seconds=cfg.rolling_caps_window_seconds,
                per_agent_max_cost_usd=cfg.rolling_caps_per_agent_max_cost_usd,
                per_agent_max_tokens_total=cfg.rolling_caps_per_agent_max_tokens_total,
                per_agent_max_cache_read_tokens=cfg.rolling_caps_per_agent_max_cache_read_tokens,
                per_fleet_max_cost_usd=fleet_caps["max_cost_usd"],
                per_fleet_max_tokens_total=int(fleet_caps["max_tokens_total"]),
                per_fleet_max_cache_read_tokens=int(fleet_caps["max_cache_read_tokens"]),
            )
            # Estimator doesn't directly project cache_read; use ratio
            # from est.cache_hit_ratio applied to projected_input_tokens
            # as a conservative estimate.
            projected_cache_read = int(
                est.projected_input_tokens * float(getattr(est, "cache_hit_ratio", 0.0) or 0.0)
            )
            breach, admission_ticket = check_rolling_caps_and_admit(
                agent_id=agent_id,
                projected_cost_usd=float(est.projected_cost_usd),
                projected_input_tokens=int(est.projected_input_tokens),
                projected_output_tokens=int(est.projected_output_tokens),
                projected_cache_read_tokens=projected_cache_read,
                config=rc_cfg,
            )
            if breach is not None:
                _audit(
                    cfg,
                    "rolling_cap_block",
                    session_id,
                    decision_str="rolling_cap_block",
                    reason=f"rolling_cap_breach:{breach.cap_dimension}",
                    projected_cost=est.projected_cost_usd,
                    projected_tokens=int(est.projected_input_tokens)
                    + int(est.projected_output_tokens),
                    tip=tip_directive,
                )
                return GuardOutcome(
                    kind="block",
                    response_body=build_rolling_cap_block(breach),
                    http_status=402,
                    decision=PreflightDecision(
                        decision="block",
                        reason=f"rolling_cap_breach:{breach.cap_dimension}",
                        requires_approval=False,
                        risk=est,
                    ),
                    audit_event="rolling_cap_block",
                )
    except ImportError:
        # rolling_caps module not yet installed — skip silently
        pass
    except Exception as e:
        # The rolling-caps engine itself fails closed on unmeasurable
        # usage, so reaching here means a genuine bug in the cap wiring.
        # Surface it loudly; the request proceeds to the per-session
        # policy checks below (which still gate it).
        _log.warning(
            "spend_guard: rolling-cap check failed unexpectedly "
            "(%s: %s) — continuing with per-session checks only",
            type(e).__name__,
            e,
        )

    # Session-cumulative running cost — read from monitor.db.
    session_running = 0.0
    if cfg.session_block_cost_usd > 0:
        try:
            from .session_state import session_cumulative_cost

            session_running = session_cumulative_cost(
                session_id, window_seconds=cfg.session_window_seconds
            )
        except Exception as e:
            _log.debug("spend_guard: session_state lookup failed: %s", e)
            session_running = 0.0

    # Resolve max context for THIS model so decide() can derive the
    # block-tokens band as 80% of context. None → fallback path inside
    # decide() (uses cfg.block_tokens). Lookup is best-effort; any error
    # falls through to fallback.
    model_max_context_tokens: Optional[int] = None
    try:
        from ._context_window import get_model_max_context

        model_max_context_tokens = get_model_max_context(model)
    except Exception as e:
        _log.debug("spend_guard: context_window lookup failed: %s", e)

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
    grant_helps = False
    if earlier_hold_expired and (
        decision.decision in ("allow", "warn") or decision.requires_approval
    ):
        decision = PreflightDecision(
            decision="block", reason="earlier_hold_expired", requires_approval=True, risk=est
        )
    elif decision.reason == "projected_exceeds_context_window_percent" and session_id:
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

    # ── [TIP: estimate=on] short-circuit (only when allowed by policy)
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

    # ── Allow / warn → forward
    if decision.decision in ("allow", "warn"):
        # A one-request directive is recorded as used for its user turn in
        # the same transaction as the write that acts on it: alone for a
        # plain forward, with the hold for a replay. (An expired hold's
        # approval records the same turn in ``consume_expired``.) A failed
        # write then leaves neither the claim nor the consumed hold, so a
        # retry after a transient lock can still use the approval. A
        # concurrent request of the same turn that claimed it first wins;
        # this one is evaluated again with no directive applied.
        claim_turn = bool(
            tip_turn
            and tip_directive is not None
            and not (late_pending is not None and late_reply_hash == tip_turn)
        )
        if claim_turn and scope_replay is None:
            if not approvals.claim_reply(approval_key, tip_turn):
                _cancel_admission()
                return _evaluate_after_lost_claim()
        if late_pending is not None and not approvals.consume_expired(
            approval_key, late_pending.pending_id, late_reply_hash
        ):
            _cancel_admission()
            return _held_response(late_pending)
        if scope_replay is not None:
            if claim_turn:
                try:
                    claimed = approvals.consume_held(
                        approval_key, tip_turn, scope_replay.pending_id
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                consumed = store.get_by_id(scope_replay.pending_id) if claimed else None
            else:
                consumed = store.consume(scope_replay.pending_id)
            if consumed is None:
                _cancel_admission()
                return _held_response(scope_replay)
        if tip_directive is not None and session_id:
            # The approval of an expired hold has recorded the turn already.
            turn = "" if late_pending is not None else directive_turn
            approvals.create(approval_key, tip_directive, est, turn)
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
                body=consumed.raw_request_blob,
                headers=consumed.raw_request_headers,
                target_url=consumed.target_url,
                pending_id=consumed.pending_id,
                admission_ticket=admission_ticket,
                audit_event="replay",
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
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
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
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
                tip=tip_directive,
            )
        kind: OutcomeKind = "forward_modified" if forward_body is not body else "forward"
        return GuardOutcome(
            kind=kind, body=forward_body, decision=decision, admission_ticket=admission_ticket
        )

    # ── Hard-block → return immediately, no pending stored
    if decision.decision == "hard_block":
        _cancel_admission()
        _audit(
            cfg,
            "hard_block",
            session_id,
            decision_str="hard_block",
            reason=decision.reason,
            projected_cost=est.projected_cost_usd,
            projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
            tip=tip_directive,
        )
        return GuardOutcome(
            kind="hard_block",
            response_body=build_hard_block(decision),
            http_status=402,
            decision=decision,
            audit_event="hard_block",
        )

    # ── Block → store pending, return block JSON
    _cancel_admission()  # blocked requests never reach the provider
    if not decision.requires_approval:
        _audit(
            cfg,
            "block",
            session_id,
            decision_str="block",
            reason=decision.reason,
            projected_cost=est.projected_cost_usd,
            projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
            tip=tip_directive,
        )
        return GuardOutcome(
            kind="block",
            response_body=build_block(decision),
            http_status=402,
            decision=decision,
            audit_event="block",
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
            response_body=build_block_subagent(decision, grant_helps)
            if subagent
            else build_block_session_identity_unavailable(decision),
            http_status=402,
            decision=decision,
            audit_event="block",
        )
    try:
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
        )
        approvals.remember_reply(approval_key, _question(pending, body))
    except Exception as e:
        # The policy already decided BLOCK. A pending-store failure must
        # never downgrade that into a forward (which is what raising into
        # a permissive outer handler would do) — synthesize the block
        # without a pending row instead. Reply-to-approve is unavailable
        # for this request; the response says so.
        _log.warning(
            "spend_guard: pending-store write failed (%s: %s) — "
            "returning fail-closed block without a pending row",
            type(e).__name__,
            e,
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
    response = build_block(decision, pending)
    if earlier_hold_expired:
        payload = json.loads(response)
        payload["error"]["message"] = (
            "The earlier hold expired and this request grew by more than 10% of the model context window. Review this new estimate and reply yes to approve this request."
        )
        response = json.dumps(payload).encode()
    store.remember_block_response(pending.pending_id, response)
    return GuardOutcome(
        kind="block",
        response_body=response,
        http_status=402,
        decision=decision,
        pending_id=pending.pending_id,
        audit_event="block",
    )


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
    from .contracts import PreflightDecision, RiskEstimate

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
    try:
        from .audit import write_audit, write_audit_async

        writer = write_audit_async if background else write_audit
        writer(cfg.audit_db_path, event_type=event_type, session_id=session_id, **fields)
    except ImportError:
        # audit module not yet landed
        pass
    except Exception as e:
        _log.debug("spend_guard: audit write failed: %s", e)
