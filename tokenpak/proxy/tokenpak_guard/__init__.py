# SPDX-License-Identifier: Apache-2.0
"""TokenPakGuard — proxy-side pre-send circuit breaker.

Blocks risky requests before they reach the upstream provider, holds them in
a TTL-bounded pending store, and replays only on explicit Yes/No approval or
an explicit ``[TPK: ...]`` directive.

Public surface:

    prepare_inbound(body, model, session_id, headers, *, config=None) -> InboundGuardResult
        Phase 1 inbound control resolution before transforms/DLP.

    resolve_cross_model_hold(ctx, final_model, final_body) -> InboundGuardResult
        Phase 2b cross-model hold lookup before final outbound DLP (read-only on continuation).

    admit_final(ctx, final_body, final_model, *, target_url="") -> GuardOutcome
        Phase 3 single authoritative post-transform cost admission.

    evaluate(body, model, session_id, headers, *, config=None) -> GuardOutcome
        Direct one-shot entry point delegating to prepare_inbound + admit_final.

    GuardOutcome
        Tagged-union result. Either ``forward_body`` (bytes to send upstream
        unchanged), ``block_response`` (bytes to return to the client now), or
        ``estimate_response`` (bytes carrying a RiskEstimate JSON for
        ``[TPK: estimate=on]`` requests).

The whole subsystem is config-driven via ``tokenpak_guard.*`` (and legacy ``spend_guard.*``) keys
(see ``proxy/config.py``). With ``tokenpak_guard.enabled = false``, ``evaluate``
only removes the control directives and makes no decision.

Authority:
- Agent contract for the structured block error.
- Pricing single source of truth: ``tokenpak.models.get_rates``.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from typing import Any

from tokenpak.proxy.safe_log import log_safely

from . import _explain
from ._context_window import get_model_max_context
from .contracts import (
    GuardOutcome,
    PendingRequest,
    PreflightDecision,
    RiskEstimate,
    TIPDirective,
)
from .estimator import estimate as estimate_request
from .policy import (
    DEFAULT_BLOCK_RATIO,
    derive_block_threshold,
)
from .policy import (
    decide as decide_policy,
)

_log = logging.getLogger(__name__)
_DIRECTIVE_TAG = re.compile(rb"(?:\[|\\u005b)(?:TPK|TIP):", re.IGNORECASE)

__all__ = [
    "GuardOutcome",
    "PendingRequest",
    "PreflightDecision",
    "RiskEstimate",
    "TIPDirective",
    "estimate_request",
    "decide_policy",
    "derive_block_threshold",
    "DEFAULT_BLOCK_RATIO",
    "get_model_max_context",
    "evaluate",
    "prepare_inbound",
    "resolve_cross_model_hold",
    "admit_final",
]


# Transient state-store lock contention (e.g. host IO stalls) is retried
# in-request before failing: everything ahead of the pending-store reads is
# idempotent, so re-running the full evaluation is safe. Sleeps are short —
# the client is holding an open request while we wait.
_LOCK_RETRY_BACKOFF_SEC = (0.5, 1.5)
# Retry-After for the 503 returned when the lock outlasts the retries.
_STATE_BUSY_RETRY_AFTER_SEC = 5


_LIMIT_NOT_STORED = (
    "If this message sets a limit for a held request, TokenPak possibly did not store it. "
    "Send the limit again before you approve that request."
)


def _is_transient_lock_error(exc: BaseException) -> bool:
    """True for SQLite lock/busy contention, false for corruption or bugs."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _state_busy_outcome(exc: Exception, retries: int) -> "GuardOutcome":
    """Structured block for transient lock contention — retryable, not a
    budget decision."""
    payload = {
        "error": {
            "type": "tokenpak_spend_guard_unavailable",
            "message": (
                "TokenPakGuard state store is temporarily busy (lock contention "
                f"persisted through {retries + 1} evaluation "
                f"{'attempt' if retries == 0 else 'attempts'}). This "
                "is a local infrastructure fault, NOT a spend or budget "
                "block — no spend threshold was evaluated or exceeded. "
                "Nothing was sent. The "
                "request was blocked before provider send and is safe to "
                f"retry as-is in a few seconds. {_LIMIT_NOT_STORED}"
            ),
            "reason": "guard_state_busy",
            "failure_kind": "spend_guard_state_busy",
            "threshold_hit": f"state_busy:{type(exc).__name__}",
            "projected_input_tokens": None,
            "projected_output_tokens": None,
            "projected_cost_usd": None,
            "pending_id": None,
            "approval_prompt": None,
            "approval_prompt_available": False,
            "auto_proceed_available": False,
            "continuum_auto_proceed_available": False,
            "continuum_status": "not_active",
            "retryable": True,
            "retry_after_seconds": _STATE_BUSY_RETRY_AFTER_SEC,
            "recovery_status": "retry_safe",
            "recovery_actions": [
                "retry the same request after retry_after_seconds",
                "if this recurs, check host IO pressure and run tokenpak doctor",
            ],
            "operator_note": (
                "Recurring guard_state_busy blocks indicate sustained IO "
                "contention on the guard state store's disk, not a Spend "
                "Guard policy problem."
            ),
            _explain.FIELD: _explain.without_numbers(),
        }
    }
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        # Fail closed, but as a retryable 503 with Retry-After: lock
        # contention is a transient local fault, not a spend decision, and
        # clients treat 402 as final.
        http_status=503,
        audit_event="fail_closed_state_busy",
        retry_after_seconds=_STATE_BUSY_RETRY_AFTER_SEC,
    )


def _unmeasured_outcome(limit: str, exc: Exception) -> "GuardOutcome":
    """Refuse a request because ``limit``, which the user set, cannot be measured.

    A usage database that another program holds is a 503 that clients try again
    by themselves. Any other cause needs the user first, so it is a 402.
    """
    from .session_state import LEDGER_ADVICE

    detail = type(exc).__name__
    # The text of a database error names the fault. Another text can quote the request.
    text = f"{detail}: {exc}" if isinstance(exc, sqlite3.Error) else detail
    log_safely(_log.warning, "tokenpak.spend_guard: could not check %s: %s", limit, text)
    busy = _is_transient_lock_error(exc)
    actions = ["send the same request again"]
    if busy:
        cause = "another program keeps the usage database (monitor.db) locked"
        advice = "Send it again in a few seconds. If this stays, close the other program."
    elif isinstance(exc, sqlite3.Error):
        detail = f"{detail}: {exc}"
        cause = "the usage database (monitor.db) cannot be read or written"
        advice = f"{LEDGER_ADVICE} Then send it again."
        actions.insert(0, "make the usage database readable and writable, or move it away")
    else:
        cause = "the check failed with an internal error"
        advice = "Send it again. If this stays, the audit log and the proxy log name the error."
    error: dict[str, Any] = {
        "type": "tokenpak_spend_guard_unavailable" if busy else "tokenpak_spend_guard_blocked",
        "message": (
            f"TokenPakGuard could not check {limit}, because {cause} ({detail}). "
            "The request was not sent, and no approval was used. "
            f"{advice} An approval cannot replace this check."
        ),
        "reason": "limit_unmeasurable",
        "failure_kind": "spend_guard_limit_unmeasurable",
        "threshold_hit": f"unmeasurable:{type(exc).__name__}",
        "projected_input_tokens": None,
        "projected_output_tokens": None,
        "projected_cost_usd": None,
        "pending_id": None,
        "requires_approval": False,
        "approval_prompt": None,
        "approval_prompt_available": False,
        "auto_proceed_available": False,
        "retryable": True,
        "recovery_status": "retry_safe" if busy else "operator_action_required",
        "recovery_actions": actions,
        _explain.FIELD: _explain.without_numbers(),
    }
    if busy:
        error["retry_after_seconds"] = _STATE_BUSY_RETRY_AFTER_SEC
    return GuardOutcome(
        kind="block",
        response_body=json.dumps({"error": error}, separators=(",", ":")).encode("utf-8"),
        http_status=503 if busy else 402,
        audit_event="limit_unmeasurable",
        retry_after_seconds=_STATE_BUSY_RETRY_AFTER_SEC if busy else None,
    )


def _fail_closed_outcome(exc: Exception) -> "GuardOutcome":
    """Return a structured block when the guard cannot safely evaluate.

    Transient lock contention is the retryable 503 of
    :func:`_state_busy_outcome`; any other fault is a 402 that needs an
    operator.
    """
    from .reservation import _ExplainedRefusal

    if _is_transient_lock_error(exc):
        return _state_busy_outcome(exc, retries=0)
    explained = exc if isinstance(exc, _ExplainedRefusal) else None
    kind = "ReservationUnavailable" if explained else type(exc).__name__
    payload = {
        "error": {
            "type": "tokenpak_spend_guard_blocked",
            "message": explained.message
            if explained
            else (
                "TokenPakGuard hit an internal error and could not verify this "
                "request, so it was blocked before provider send (fail "
                "closed). This is a local guard-state fault, NOT a spend or "
                "budget block — no spend threshold was evaluated or "
                "exceeded. Nothing was sent. No allow/stop prompt is available "
                f"because no pending request could be recorded. {_LIMIT_NOT_STORED}"
            ),
            "reason": "spend_guard_state_unavailable",
            "failure_kind": "spend_guard_internal_error",
            "threshold_hit": f"internal_error:{kind}",
            "projected_input_tokens": None,
            "projected_output_tokens": None,
            "projected_cost_usd": None,
            "pending_id": None,
            "approval_prompt": None,
            "approval_prompt_available": False,
            "auto_proceed_available": False,
            "continuum_auto_proceed_available": False,
            "continuum_status": "not_active",
            "retryable": False,
            "recovery_status": "operator_action_required",
            "recovery_actions": list(explained.actions)
            if explained
            else [
                "run tokenpak doctor",
                "repair or restore the local TokenPakGuard state store",
                "restart the TokenPak proxy after repair",
            ],
            "operator_note": (
                "Disable TokenPakGuard only as an explicit operator-approved "
                "emergency; auto-proceed is unsafe while spend cannot be "
                "verified."
            ),
            _explain.FIELD: _explain.without_numbers(),
        }
    }
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        http_status=402,
        audit_event="fail_closed_internal_error",
    )


def _unchecked_outcome(exc: Exception, headers: Any, body: bytes) -> "GuardOutcome | None":
    """The refusal of a request whose guard check could not start, or None to go on.

    A request goes on only when the user set no limit that applies to it, and no
    text of its turn has a directive that limits, asks or stops something.
    """
    from .policy import load_config

    try:
        cfg = load_config()
    except Exception as config_exc:
        return _fail_closed_outcome(config_exc)
    if not cfg.enabled:
        return None
    tip = None
    stops = False
    try:
        from ._transition import limits_of, read_turn, stricter
        from .orchestrator import _agent
        from .tip_header import parse_and_strip_tip_header

        tagged = bool(_agent({str(k): str(v) for k, v in dict(headers).items()}))
        tips = [parse_and_strip_tip_header(body)[0], *(part.tip for part in read_turn(body).parts)]
        limited = [one for one in tips if limits_of(one, estimate=True)]
        stopping = [one for one in tips if stricter(one)]
        tip = (limited or stopping or tips)[0]
        own_limit, stops = bool(limited), bool(stopping)
    except Exception:
        # The fault is in the guard itself. A directive in the text can be a limit.
        tagged, own_limit = True, bool(_DIRECTIVE_TAG.search(body))
    own_limit = own_limit or cfg.has_user_limit(tagged=tagged)
    if not own_limit and not stops:
        return None
    outcome = _unmeasured_outcome("the limits that you set" if own_limit else "what to cancel", exc)
    try:
        from .audit import write_audit

        write_audit(
            cfg.audit_db_path,
            event_type="limit_unmeasurable",
            session_id="",
            decision_str="block",
            reason=f"limit_unmeasurable:guard_not_started:{type(exc).__name__}",
            tip=tip,
            extra=_explain.as_answered(outcome.response_body),
        )
    except Exception as audit_exc:
        _log.warning("tokenpak.spend_guard: no audit row: %s", type(audit_exc).__name__)
    return outcome


def _run_fail_closed(fn, *args, **kwargs) -> Any:
    """Execute a guard entry point with bounded transient-lock retries and fail-closed fallback."""
    failure: Exception | None = None
    for attempt, backoff in enumerate((*_LOCK_RETRY_BACKOFF_SEC, None)):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            failure = exc.with_traceback(None)
        # Handled here, so that a failing log handler has no error to print.
        if not _is_transient_lock_error(failure):
            log_safely(
                _log.warning,
                "tokenpak.spend_guard: internal error (fail closed): %s",
                type(failure).__name__,
            )
            return _fail_closed_outcome(failure)
        if backoff is not None:
            log_safely(
                _log.warning,
                "tokenpak.spend_guard: state store busy (attempt %d, retrying in %.1fs): %s",
                attempt + 1,
                backoff,
                failure,
            )
            time.sleep(backoff)

    assert failure is not None
    log_safely(
        _log.warning,
        "tokenpak.spend_guard: state store still busy after %d attempts (blocking retryable): %s",
        len(_LOCK_RETRY_BACKOFF_SEC) + 1,
        failure,
    )
    return _state_busy_outcome(failure, retries=len(_LOCK_RETRY_BACKOFF_SEC))


def _evaluator_bodies(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, Any],
    *,
    config: Any = None,
    **after: Any,
) -> Any:
    """Fail-closed lookup of the bodies that a replaced ``evaluate`` may send."""

    def _call():
        from .orchestrator import _evaluator_bodies as _find

        return _find(body, model, session_id, headers, config=config, **after)

    return _run_fail_closed(_call)


_USED_APPROVAL_HELP = (
    " An approval or directive in this request may be used now. For a held "
    "request, send the original request again to get a new hold, then approve "
    "it. A session or 15-minute approval can still be active; send "
    "[TPK: cancel] to end it."
)


def _evaluator_refusal(
    error_type: str, message: str, *, status: int = 402, evaluated: bool = True, **details: Any
) -> "GuardOutcome":
    """Refuse a request because of the body that a replaced ``evaluate`` would send."""
    if evaluated:
        message += _USED_APPROVAL_HELP
    error = {"type": error_type, "message": message, "retryable": False, **details}
    return GuardOutcome(
        kind="block",
        response_body=json.dumps({"error": error}).encode("utf-8"),
        http_status=status,
    )


def _while_off(body: bytes) -> GuardOutcome:
    """See ``orchestrator._while_off``. Without that module the request goes out as it came."""
    try:
        from .orchestrator import _while_off as answer
    except ImportError:
        return GuardOutcome.passthrough(body)
    return answer(body)


def prepare_inbound(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, Any] | None = None,
    *,
    config: Any = None,
):
    """Fail-closed Phase 1 entry point: inbound control resolution before transforms/DLP."""

    class _FallbackInboundResult:
        def __init__(self, outcome: GuardOutcome) -> None:
            self.outcome = outcome
            self.context = None

    if config is not None and getattr(config, "enabled", True) is False:
        return _FallbackInboundResult(_while_off(body))

    arrived = time.time()  # A retry must not reach a hold that is newer than the request.

    def _call():
        from .orchestrator import prepare_inbound as _prepare_inbound

        return _prepare_inbound(
            body,
            model,
            session_id,
            headers or {},
            config=config,
            _seen=(arrived, ""),
        )

    result = _run_fail_closed(_call)
    if isinstance(result, GuardOutcome):
        return _FallbackInboundResult(result)
    return result


def resolve_cross_model_hold(
    ctx: Any,
    final_model: str,
    final_body: bytes,
    *,
    later: Any = None,
):
    """Fail-closed Phase 2b entry point: cross-model hold lookup before final DLP.

    Read-only on its continuation path; terminal cancel/expired-negative outcomes
    discard the hold and revoke grants immediately, matching Phase 1.
    """

    class _FallbackInboundResult:
        def __init__(self, outcome: GuardOutcome) -> None:
            self.outcome = outcome
            self.context = None

    def _call():
        from .orchestrator import resolve_cross_model_hold as _resolve_cross

        return _resolve_cross(ctx, final_model, final_body, later=later)

    result = _run_fail_closed(_call)
    if isinstance(result, GuardOutcome):
        return _FallbackInboundResult(result)
    return result


def admit_final(
    ctx: Any,
    final_body: bytes,
    final_model: str,
    *,
    target_url: str = "",
) -> "GuardOutcome":
    """Fail-closed Phase 3 entry point: single authoritative post-transform cost admission."""

    def _call():
        from .orchestrator import admit_final as _admit_final

        return _admit_final(
            ctx,
            final_body,
            final_model,
            target_url=target_url,
        )

    return _run_fail_closed(_call)


def evaluate(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, Any] | None = None,
    *,
    config: Any = None,
) -> "GuardOutcome":
    """Top-level guard entry point.

    Imported lazily by ``proxy/server.py`` to keep startup cheap and avoid
    circular imports. Internal guard failures fail closed with a structured
    402, so store corruption or other evaluator faults cannot silently forward
    provider-bound traffic while TokenPakGuard is enabled. Lock contention
    that outlasts the in-request retries also fails closed, as a retryable
    503 with ``Retry-After``.
    """
    if config is not None and getattr(config, "enabled", True) is False:
        from .orchestrator import _REPLACED

        # The proxy has its own config for a request that it hands to a wrapper.
        if _REPLACED.get() is None:
            return _while_off(body)

    def _call():
        from .orchestrator import evaluate as _evaluate

        return _evaluate(body, model, session_id, headers or {}, config=config)

    return _run_fail_closed(_call)


_DEFAULT_EVALUATE = evaluate
