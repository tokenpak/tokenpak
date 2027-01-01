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


import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Any, Optional

from tokenpak import _json_output
from tokenpak.proxy.safe_log import log_safely

from . import _explain
from ._transition import (
    Turn,
    as_typed,
    limits_of,
    newest_item,
    newest_stop,
    next_turns,
    only_directives,
    published_turns,
    read_turn,
    stricter,
    strip_directives,
    strip_turn,
    with_limits,
)
from .approvals import (
    THREAD_HEADER,
    ContextApprovals,
    ReplyClaimLost,
    UnreadableHistory,
    _Answer,
    _in_thread,
    _on_held_route,
    scope_key,
    thread_of,
)
from .block_response import (
    ERR_BLOCKED,
    ONCE,
    continue_here,
    offers_used,
    reply_that_sends,
)
from .block_response import (
    _only_a_directive as build_only_a_directive,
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
from .directive import _strip_expected_merged_directive
from .estimator import _CREATES_BATCH
from .estimator import estimate as run_estimate
from .intent import (
    Intent,
    _last_user_text,
    approval_fingerprint,
    approval_turn,
    has_human_text,
    human_text,
    parse_intent,
)
from .pending import _QUESTION_VERSION, HoldDataError, PendingStore, hash_request
from .policy import SpendGuardConfig, decide, load_config
from .usage_anchor import project_or_none, reply_start

if TYPE_CHECKING:
    from .request_accounting import RequestAccounting
    from .rolling_caps import CapBreach
    from .usage_anchor import Projection

_log = logging.getLogger(__name__)

# The names of limits in a refusal.
_SESSION_CAP = "the session cap (session_block_cost_usd)"
_ROLLING_CAPS = "the rolling caps (rolling_caps)"


@dataclass(frozen=True)
class _ReplacedRun:
    """The request that the proxy decides while it runs a replaced ``evaluate``."""

    bodies: _EvaluatorBodies
    final_model: str
    session_id: str
    headers: dict[str, str]
    #: Asked with the context and the final body before anything is used up.
    before_admission: Optional[Callable[[InboundGuardContext, bytes], Optional[GuardOutcome]]]
    request_id: str = ""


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

# A client that repeats a request of an open hold gets one audit row in this time.
_WAITING_ROW_SECONDS = 30.0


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


def _note_replies(
    approvals: ContextApprovals,
    cfg: SpendGuardConfig,
    hold: PendingRequest,
    body: bytes,
    again: Optional[TIPDirective] = None,
    risk: Optional[RiskEstimate] = None,
    decision: Optional[PreflightDecision] = None,
) -> None:
    """Keep what the user set since the question of ``hold``, so that its answers offer
    only what works: above that limit, or after an estimate, a "yes" sends nothing.

    ``again`` is what counts only while the client sends its texts again. See ``_since``.
    ``body`` is the request that gets the answer, and ``decision`` the verdict that it names.
    """
    from .policy import decide as compare  # This is no verdict on a request.

    with contextlib.suppress(Exception):  # Only the text depends on it.
        said = with_limits(approvals.limits_of_hold(hold), again)
        if said is not None:
            size = risk or _held_risk(hold)
            above = compare(size, cfg, tip=limits_of(said), context_soft_approved=True)
            hold._set_since = (said, above if above.threshold_hit == "tip_ceiling" else None)
        hold._used |= _used_replies(
            approvals,
            scope_key(hold.session_id, hold.model, hold.raw_request_headers),
            hold.raw_request_headers,
            body,
            _held_turn(hold),
            (reply_that_sends(hold, decision)[0], reply_that_sends(hold)[0]),
        )


def _used_replies(
    approvals: ContextApprovals,
    key: str,
    headers: dict[str, str],
    body: bytes,
    question: str,
    offered: tuple[str, ...],
) -> frozenset[str]:
    """The replies that the sender of ``body`` used before, so they count no more for a hold.

    A client that sends only its newest text sends the same request for each "yes" of a
    session, and that can also be a repeated one. An answer offers another reply then.
    ``question`` is the turn that the hold is for.
    """
    texts = {"yes", ONCE, *offered} - {""}
    names: dict[str, set[str]] = {}
    for text in (texts | {continue_here(text) for text in texts}) - {"yes"}:
        turns = next_turns(body, text)
        names[text] = {*turns, *(f"reply:{_in_thread(headers, turn)}" for turn in turns)}
    plain = {
        f"reply:{name}"
        for turn in next_turns(body, "yes")
        for name in (turn, _in_thread(headers, turn))
    }
    again = {name: f"{name}:{question}" for name in plain}
    late = {f"{name}:late" for name in plain}
    rows = approvals.replies_used(key, plain.union(late, again.values(), *names.values()))
    used = {text for text, own in names.items() if own & rows}
    # A "yes" behind the same question counts again, as ``_answered_another`` decides. After
    # the approval of an expired hold it does not, see ``_record_answer``.
    if late & rows or any(name in rows and again[name] not in rows for name in plain):
        used.add("yes")
    return frozenset(used)


def _count_no_more(hold: PendingRequest, body: bytes, reply_at: int) -> None:
    """Note that the reply in ``body`` was used before, whatever the client sends with it."""
    with contextlib.suppress(Exception):  # Only the text depends on it.
        hold._used |= {human_text(_last_user_text(body, reply_at))}


def _first_answer(pending: PendingRequest) -> Optional[bytes]:
    """The stored answer of a hold, or None when it offers a reply that now sends nothing."""
    said, refusal = pending._set_since or (None, None)
    if refusal is not None or (said is not None and said.estimate_only):
        return None
    asked = pending.block_response
    return asked if asked and not offers_used(asked, pending) else None


def _held_body(pending: PendingRequest) -> bytes:
    _, refusal = pending._set_since or (None, None)
    if refusal is not None:
        return build_block(refusal, pending)
    if asked := _first_answer(pending):
        return _explain.with_explanation(asked, pending)
    body = build_block(_synthetic_decision(pending), pending)
    with contextlib.suppress(Exception):  # An earlier version can have stored no answer.
        payload, first = json.loads(body), json.loads(pending.block_response or b"")["error"]
        payload["error"] |= {name: first[name] for name in ("reason", "threshold_hit")}
        return _json_output.dumps(payload).encode()
    return body


def _held_response(pending: PendingRequest) -> GuardOutcome:
    return GuardOutcome(
        kind="block",
        response_body=_held_body(pending),
        http_status=402,
        pending_id=pending.pending_id,
        audit_event="pending_waiting",
    )


def _ask_again(pending: PendingRequest, not_approved: bool = False) -> GuardOutcome:
    """The answer to a text that says neither yes nor no to the hold."""
    return GuardOutcome(
        kind="reprompt",
        response_body=build_reprompt(pending, not_approved=not_approved),
        http_status=402,
        pending_id=pending.pending_id,
        audit_event="reprompt",
    )


def _nothing_to_send() -> GuardOutcome:
    """The answer to a request that had only directives. Providers refuse an empty text."""
    return GuardOutcome(
        kind="reprompt",
        response_body=build_only_a_directive(),
        http_status=200,
        audit_event="reprompt",
    )


def _while_off(body: bytes) -> GuardOutcome:
    """What a guard that is off does: a directive has no effect, but it does not go out.

    It refuses no request. When the removal fails, the request goes out as it came.
    """
    failure = ""
    try:
        if only_directives(body):
            return _nothing_to_send()
        clean = _strip_inbound(strip_directives(body), None, 0)[1]
        if clean != body:
            return GuardOutcome(kind="forward_modified", body=clean)
    except Exception as e:
        failure = type(e).__name__
    _log_failure("TPK directive removal", failure)
    return GuardOutcome.passthrough(body)


def _uncertain_response(hold: Optional[PendingRequest], *, unnamed: bool = False) -> GuardOutcome:
    """Refuse a reply that does not name one held request. Nothing changes."""
    error: dict[str, Any] = {
        "type": ERR_BLOCKED,
        "reason": "reply_target_uncertain",
        "message": (
            "TokenPakGuard cannot tell which request this reply is for, because the message "
            "also has an earlier question that was answered, replaced or changed. Nothing was "
            "sent, and nothing was approved or cancelled. Reply yes or no in a message of its "
            "own. If your client joins messages, start a new session and send only the request "
            "that you want."
        ),
        "requires_approval": False,
        "retryable": True,
        "recovery_status": "user_action_required",
        _explain.FIELD: _explain.without_numbers(),
    }
    if unnamed:
        error["message"] = (
            "TokenPakGuard cannot tell which agent thread of this session sent this message, and "
            "a request of a named one is held. Nothing was sent, and nothing was approved or "
            "cancelled. First answer yes or no in the thread where the request was held. Then "
            "send this message again."
        )
    if hold is not None:
        error |= {"pending_id": hold.pending_id, "expires_at": hold.expires_at}
    return GuardOutcome(
        kind="block",
        response_body=json.dumps({"error": error}, separators=(",", ":")).encode("utf-8"),
        http_status=402,
        pending_id=hold.pending_id if hold is not None else None,
        audit_event="reply_target_uncertain",
    )


def _refuse_uncertain(
    cfg: SpendGuardConfig,
    session_id: str,
    hold: Optional[PendingRequest],
    tip: Optional[TIPDirective],
    unnamed: bool,
) -> GuardOutcome:
    _audit(
        cfg,
        "reply_target_uncertain",
        session_id,
        decision_str="block",
        reason="reply_target_uncertain",
        pending_id=hold.pending_id if hold else "",
        tip=tip,
    )
    return _uncertain_response(hold, unnamed=unnamed)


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
            _explain.FIELD: _explain.facts_of_hold(pending),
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
    held: Optional[PendingRequest] = None  #: The hold with that ID.
    expired_to_discard: str = ""
    #: The hold of an expired question that stays, because a new batch answers no question.
    unanswered: Optional[PendingRequest] = None
    replay_from_directive: bool = False
    deferred_cancel: bool = False
    #: Ceilings of the other directives in the turn. They stay when an approval is used.
    limits: Optional[TIPDirective] = None
    #: What the user typed since the question of the hold. It only restricts. See ``_since``.
    since: Optional[TIPDirective] = None
    again: Optional[TIPDirective] = None
    #: The stored limits that ``since`` has. A new one stops the send, see ``consume_held``.
    limit_rows: frozenset[str] = frozenset()
    #: Position in the last message of the text behind an earlier question, or 0.
    history: int = 0
    question_key: str = ""
    seen_at: float = 0.0
    #: The request of an expired hold came again without a change.
    retry: bool = False
    #: Names the send in the audit row of its approval. See ``named``.
    request_id: str = ""
    #: The name of this request in the durable records, for the audit row of a warning.
    send_id: str = ""

    @property
    def is_empty(self) -> bool:
        """Whether the request has only directives, and none of them is for a hold."""
        return (
            self.forward_body != self.raw_body
            and self.scope_replay is None
            and self.unanswered is None
            and only_directives(self.raw_body)
        )

    def named(self, request_id: Optional[str], send_id: str = "") -> InboundGuardContext:
        """The context with the ID of its send, when that send can be an approved one.

        A request without an approval gets no audit row with that ID.
        """
        if not request_id or not (self.scope_replay or self.late_pending or self.tip_directive):
            return replace(self, send_id=send_id) if send_id else self
        return replace(self, request_id=request_id, send_id=send_id)


@dataclass(frozen=True)
class InboundGuardResult:
    """Outcome of Phase 1 / Phase 2b inbound control resolution.

    Exactly one of ``outcome`` (short-circuit / passthrough) or ``context``
    (continue through transforms + final DLP to Phase 3 ``admit_final``) is set.
    """

    outcome: Optional[GuardOutcome] = None
    context: Optional[InboundGuardContext] = None


@dataclass(frozen=True)
class _Reply:
    """What the newest user turn says to the guard, read once for every path."""

    hold: Optional[PendingRequest]
    resent: bool  # The body is the question of the hold itself.
    tip: Optional[TIPDirective]
    limits: Optional[TIPDirective]
    #: The limits and the estimate behind the question of the hold: the ones that this request
    #: has, the ones that count only while it comes again, and for an approval all that restrict it.
    said: Optional[TIPDirective]
    again: Optional[TIPDirective]
    since: Optional[TIPDirective]
    limit_rows: frozenset[str]  # The stored ones that ``since`` has.
    stripped: bytes
    reply_at: int
    intent: Intent
    typed: bool
    approves: bool
    history: int
    voided: bool  # The directive belongs to an earlier question.
    question_key: str
    #: The holds that asked the last earlier question of the turn, if there is one.
    asked_by: dict[str, bool]
    uncertain: bool
    #: An approval at a refused tool call, or while the client works, does not count.
    not_approved: bool


#: Reasons of ``PendingStore._cancel_hold`` for a hold that it did stop.
_REVOCATION_INCOMPLETE = (
    "corrupted_hold_headers",
    "corrupted_session_hold_headers",
    "corrupt_expires_at",
)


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
                        "unreadable open hold remains in this session. This message was not sent."
                    ),
                    _explain.FIELD: _explain.without_numbers(),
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
    # After an approval, the result of the send is not known here.
    unsent = ("hold_already_transferred", "hold_already_cancelled")
    sent = "no" if reason in unsent else "unknown"
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(
            {
                "error": {
                    "type": "tokenpak_guard_hold_already_settled",
                    "reason": reason,
                    "pending_id": pending_id,
                    "message": (
                        "Held request was already transferred or settled and cannot be cancelled. "
                        + (
                            "TokenPakGuard did not send it."
                            if sent == "no"
                            else "It is unknown whether the held request was sent."
                        )
                    ),
                    _explain.FIELD: _explain.without_numbers(sent=sent),
                }
            }
        ).encode("utf-8"),
        http_status=402,
        pending_id=pending_id,
        audit_event="cancel_race",
    )


def _inbound_hold(
    store: PendingStore,
    approvals: ContextApprovals,
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    seen_at: float,
) -> _Reply:
    """Find the hold in scope and what the newest user turn says to it.

    This is the one place that decides which hold a reply is for. A reply belongs
    to the last question that the guard asked in its user turn. When that is not
    the question of the hold in scope, or the user stopped something after it, or
    the store has a record that this version cannot read, the reply is uncertain
    and approves and cancels nothing.

    An approval also finds a hold of an earlier version for another model. Such
    a hold is never sent, but its approval gets an answer and is not forwarded.
    """
    subagent = _subagent(headers)
    key = scope_key(session_id, model, headers)
    hold = None if subagent else store.latest_hold(session_id, model=model, headers=headers)
    # The limits and estimates in the text of a subagent count too.
    turn = read_turn(body)
    parts = turn.parts
    plain = as_typed(body, turn)
    question_key = ""
    if session_id and (turn.keys or turn.conversation):
        # Without a text of the user, only the conversation tells a reply from another one.
        question_key = f"{_QUESTION_VERSION}{(turn.keys or [turn.before])[-1]}:{turn.before}"
        if turn.conversation:
            question_key += f":{turn.conversation}"
    asked_by: dict[str, bool] = {}
    count, readable = 0, True
    if session_id and not subagent and (len(parts) > 1 or hold is not None):
        try:
            count, asked_by = approvals.last_question(
                scope_key(session_id, "", headers), key, turn, session_id, body, headers
            )
        except UnreadableHistory:
            readable = False
    # The newest text decides, also with a file behind it.
    last = max((n for n, part in enumerate(parts) if part.text is not None), default=len(parts) - 1)
    # With only a file behind it, it is the question again and not a reply to it.
    answered = any(part.text is not None for part in parts[count:]) if count else False
    # An ordinary directive alone changes no identity, so a stop can sit at the end of a match.
    asked_to = count
    while asked_to > 1 and turn.keys[asked_to - 2] == turn.keys[count - 1]:
        asked_to -= 1
    stopped = any(part.withdraws for part in parts[asked_to:last]) if count else False
    # When one of the texts behind the last question stands in words of the client and
    # counts, each of them counts, also one between two others. That is only stricter.
    newer = parts[min(asked_to, last) :]
    strict = turn.newest and any(part.counts for part in newer)
    # The first block behind the last question, when it is in the last message.
    history = 0
    if answered and parts[count].message == parts[count - 1].message == parts[-1].message:
        history = parts[count].block
    resent = hold is not None and approvals.reply_used(key, _question(hold, body))
    reply_at = 0
    if hold is not None and not resent:
        reply_at = reply_start(plain, hold._expired_question or hold.raw_request_blob)
        if not reply_at and hold.pending_id in asked_by:
            reply_at = history
    tip, stripped, tip_at = _strip_inbound(plain, hold, reply_at)
    said = parts[last].tip if parts and turn.newest else None  # What the newest text says.
    asks = said is not None and said.estimate_only
    if asks and parts[last].framed:
        # An estimate in words of the client takes away no cancel that counts without it.
        ordinary, _, _ = _strip_inbound(body, hold, reply_at)
        asks = ordinary is None or not ordinary.cancel
    # The reader sees only the last message. With no words of the user in it, a "no" or a cancel
    # in the newest text in front of it still counts. An approval there does not.
    unseen = turn.newest and bool(parts) and parts[last].withdraws and not has_human_text(plain)
    # The first text of the newest message, the other one that ``_strip_inbound`` reads.
    front = next(
        (
            n
            for n, part in enumerate(parts)
            if part.message == parts[-1].message and part.text is not None
        ),
        len(parts) - 1,
    )
    if plain is not body and tip is not None:
        if tip.cancel or parts[last if tip_at else front].framed:
            tip = stricter(tip)  # What stands in words of the client approves nothing.
    stop = None
    if strict and not asks:
        stop = newest_stop(newer, tip)
    if stop is not None:
        tip = with_limits(stop, limits_of(tip))
    if asks:
        tip = with_limits(said, limits_of(tip))  # It wins over everything in front of it.
    elif unseen and tip is None and said is not None and said.cancel:
        tip, stripped = said, strip_turn(body, turn)
    if tip is not None and tip.estimate_only:
        # It asks for a number, so it stops and approves nothing. Its limits still count.
        tip = replace(_without_approval(tip), cancel=False)
    intent = parse_intent(stripped, tip_at)
    if intent == Intent.POSITIVE and plain is not body:
        # What stands in a text of the client only limits or stops. So a reply approves only
        # when it also does with the words of the client around that text.
        _, sent, sent_at = _strip_inbound(body, hold, reply_at)
        intent = parse_intent(sent, sent_at)
    if hold is None and not subagent and _approves(tip, intent):
        hold = store.earlier_hold(session_id, headers)

    active = hold is not None and hold.expires_at > time.time()
    if tip is not None and tip.estimate_only and intent == Intent.NEGATIVE:
        intent = Intent.AMBIGUOUS
    if active and not asks and parse_intent(stripped, 1) == Intent.NEGATIVE:
        intent = Intent.NEGATIVE
    if unseen or strict and not asks and any(part.withdraws for part in newer):
        intent = Intent.NEGATIVE
    if hold is None and not subagent and intent == Intent.NEGATIVE:
        hold = store.latest_hold(session_id, model=model, headers=_unscoped(headers))
    typed = intent == Intent.NEGATIVE or has_human_text(stripped)
    if intent == Intent.NEGATIVE and tip is not None and not tip.cancel:
        tip = limits_of(tip, estimate=True)  # A "no" with an approval approves nothing.
    if not turn.newest:
        intent = Intent.AMBIGUOUS

    # A directive in front of the reply can lower a limit, and it approves nothing.
    voided = False
    limits = None
    if count:
        own = last
        if (
            stop is None
            and not tip_at
            and not (tip is not None and tip.cancel and parts[last].withdraws)
        ):
            own = front
        if own < count and tip is not None and answered:
            # In front of the question of the open hold it is new, or it was refused.
            # When two holds have that question, it is for neither of them. A hold that
            # was open when the request arrived got no answer from it.
            voided = (
                hold is None
                or hold.pending_id not in asked_by
                or hold.expires_at > seen_at
                or "pending" in store._states(asked_by.keys() - {hold.pending_id})
            )
        elif hold is None and tip is not None and not tip.cancel and answered:
            # The answer to a question that was stopped, without the stop in it. It
            # approves nothing, so the guard asks about the whole request again.
            asked = store._states(name for name, same in asked_by.items() if same)
            voided = asked == {"discarded"} and not stopped
        if voided:
            tip = limits_of(tip, estimate=True)
    approves = turn.newest and _approves(tip, intent)
    # The text that approves, and the limit in it. That one replaces a limit in front of it that
    # TokenPak cannot read, and no other text does.
    replaces, unread = False, ""
    if approves and parts:
        at = last if parts[last].approves else front
        own_limit = limits_of(parts[at].tip)
        replaces = parts[at].approves and own_limit is not None and not own_limit.unread_max
        later = (part.tip.unread_max for part in parts[at + 1 :] if part.tip is not None)
        unread = next(filter(None, later), "")

    def in_force(limits: Optional[TIPDirective]) -> Optional[TIPDirective]:
        if limits is None or not replaces:
            return limits
        return limits_of(replace(limits, unread_max=unread), estimate=True)

    # What stands behind the last question, which can be longer than that of the hold.
    decides = bool(history) and (
        parse_intent(stripped, history) != Intent.AMBIGUOUS or _tip_acts(parts[last].tip)
    )
    if count:
        # An answer to the held question also answers the limit of that question.
        answers = hold is not None and not voided and (approves or _tip_acts(tip))
        first = count if answers else 0
        for number, part in enumerate(parts[first:], first):
            # An earlier approval of the question had its limit for itself only.
            earlier = answers and approves and part.approves and number < last
            if (number != own or plain is not body) and not earlier:
                limits = with_limits(limits, limits_of(part.tip, estimate=number == last))
        limits = in_force(limits)
        tip = with_limits(tip, limits, framed=plain is not body)
    elif subagent and turn.newest or plain is not body:
        # It has no question that tells an old text from a new one, so each limit counts.
        for number, part in enumerate(parts):
            limits = with_limits(limits, limits_of(part.tip, estimate=number == last))
        limits = in_force(limits)
        if limits is not None or plain is not body:
            tip = with_limits(tip, limits, framed=plain is not body)
    elif (limits := in_force(limits_of(said, estimate=True))) is not None:
        # The newest text always limits the request, whichever text the directive is from
        # and also when that directive is used.
        tip = with_limits(tip, limits)
    if parts:
        # The provider gets no directive of this turn, also not one that counts for nothing.
        stripped = strip_turn(body, turn)

    cancels = intent == Intent.NEGATIVE or bool(tip is not None and tip.cancel)
    uncertain = False
    if tip is not None and tip.estimate_only and not cancels:
        pass  # Sends nothing and changes nothing.
    elif not readable:
        uncertain = len(parts) > 1 or approves or cancels
    elif hold is not None and not resent and (approves or cancels or decides):
        if _asked_elsewhere(hold, asked_by, question_key):
            uncertain = True
        elif count:
            uncertain = approves and stopped
        elif approves and not reply_at:
            # The identity of a text does not depend on the API format. That of a
            # file does, so an earlier question with a file can be unknown here.
            # A file in the message of the reply, with no text between them, is its own.
            lead = len(parts) - 1
            while lead > 0 and parts[lead - 1].message == parts[-1].message:
                if parts[lead - 1].text is not None:
                    break
                lead -= 1
            asked_now = hold.question == question_key
            uncertain = any(part.media for part in parts[:lead]) and not asked_now
    elif hold is None and approves and intent == Intent.POSITIVE and not subagent:
        # It can be the reply to an open hold that is damaged, which nobody can read.
        uncertain = store._has_corrupt_open_hold(session_id, headers)
    if cancels or approves:
        uncertain = uncertain or _unnamed_reply(store, session_id, headers)
    if hold is not None and hold.created_at > seen_at and (approves or cancels):
        uncertain = True  # Another request opened it after this reply arrived.
    since = new = again = None
    limit_rows: frozenset[str] = frozenset()
    if (
        hold is not None
        and hold.created_at <= seen_at
        and turn.newest
        and not (resent or uncertain or cancels)
        and not _asked_elsewhere(hold, asked_by, question_key)
    ):
        new, again = _since(approvals, hold, body, turn, count, asked_to, reply_at)
        since = new
        if approves:
            limit_rows = approvals.limit_rows(hold)
            since = in_force(with_limits(new, approvals.limits_of_hold(hold, limit_rows)))
            if tip is not None and (tip.allow_scope or tip.bypass):
                since = limits_of(since)  # It is newer than an estimate.
            elif since is not None and since.estimate_only:
                tip, approves = with_limits(tip, since, framed=True), False
    return _Reply(
        hold=hold,
        resent=resent,
        tip=tip,
        limits=limits,
        said=new,
        again=again,
        since=since,
        limit_rows=limit_rows,
        stripped=stripped,
        reply_at=tip_at,
        intent=intent,
        typed=typed,
        approves=approves,
        history=history,
        voided=voided,
        question_key=question_key,
        asked_by=asked_by,
        uncertain=uncertain,
        not_approved=turn.newest and any(part.not_approved for part in newer),
    )


def _since(
    approvals: ContextApprovals,
    hold: PendingRequest,
    body: bytes,
    turn: Turn,
    count: int,
    asked_to: int,
    reply_at: int,
) -> tuple[Optional[TIPDirective], Optional[TIPDirective]]:
    """The limits and the estimate that this turn has behind the question of ``hold``.

    A directive alone in its text changes no identity. So the record of the question as the
    client sent it tells which of them the question itself had at its end. With an approval, a
    limit was for that one only. With other words, it is in the second value: it counts only
    while the client sends its texts again. A ``cancel`` keeps its own meaning.
    """
    resends = count > 0
    key = scope_key(hold.session_id, hold.model, hold.raw_request_headers)
    ends = published_turns(body, turn) if count > asked_to else []
    records = (f"{hold.pending_id}:{end}" for end in ends[asked_to:count])
    known = [n for n, one in enumerate(records, asked_to + 1) if approvals.reply_used(key, one)]
    count = max(known, default=asked_to)
    parts = turn.parts[count:]
    if reply_at and not count:  # Only the held body shows where the reply starts.
        end = parts[-1].message
        parts = tuple(part for part in parts if part.message == end and part.block >= reply_at)
    alone = again = None
    for part in parts:
        if part.tip is None or part.tip.cancel or part.approves:
            continue
        if not part.text:
            alone = with_limits(alone, limits_of(part.tip, estimate=True))
        elif resends:
            again = with_limits(again, limits_of(part.tip))
    return alone, again


def _unscoped(headers: dict[str, str]) -> dict[str, str]:
    """The headers without the principal, but with the thread."""
    return {k: v for k, v in headers.items() if k.lower() == THREAD_HEADER}


def _unnamed_reply(store: PendingStore, session_id: str, headers: dict[str, str]) -> bool:
    """Whether a reply names no thread while a hold of the session has one."""
    if _subagent(headers) or thread_of(headers):
        return False
    return store._held_for_a_named_thread(session_id)


def _approves(tip: Optional[TIPDirective], intent: Intent) -> bool:
    """Whether the reply approves a hold."""
    if tip is not None and (tip.cancel or tip.estimate_only):
        return False
    return intent == Intent.POSITIVE or (
        intent != Intent.NEGATIVE and bool(tip and (tip.allow_scope or tip.bypass))
    )


def _asked_elsewhere(hold: PendingRequest, asked_by: dict[str, bool], question_key: str) -> bool:
    """Whether a reply names another question or another conversation than that of ``hold``."""
    if asked_by and not asked_by.get(hold.pending_id):
        return True
    named, held = question_key.split(":")[3:], hold.question.split(":")[3:]
    if named and not hold.question and hold.raw_request_blob:
        # An earlier version stored it, so its body has the only name.
        name = read_turn(hold.raw_request_blob).conversation
        held = [name] if name else []
    return bool(named and held) and named != held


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
    _log_failure("TPK header parse", failure)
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
    # The request as the client sent it. It has the reply and the directives.
    request: bytes = field(repr=False)
    inbound_model: str
    local_reply: bool = False
    #: The hold that was in scope when the request arrived, also an expired one.
    hold_id: str = ""
    seen_at: float = 0.0
    history: int = 0
    # Session Reroute read and removed the directive of a new request. As before,
    # it then skips that check only: with a replaced evaluate it approves no spend.
    reroute_only: bool = False
    released: list[PendingRequest] = field(default_factory=list, repr=False)
    admitted: list[bytes] = field(default_factory=list, repr=False)

    @property
    def is_estimate(self) -> bool:
        """Whether the request only asks for an estimate, so nothing may be sent or saved."""
        tip = self.limits.tip_directive
        return tip is not None and tip.estimate_only

    @property
    def is_empty(self) -> bool:
        """Whether the request has only directives and no hold is open that they can be for."""
        return self.held is None and only_directives(self.request)

    def run(
        self,
        evaluate: Any,
        body: bytes,
        model: str,
        session_id: str,
        headers: dict[str, str],
        *,
        before_admission: Any = None,
        request_id: str = "",
        **kwargs: Any,
    ) -> Any:
        """Call ``evaluate`` and note what the built-in guard releases or admits in it.

        The built-in one decides this request, whatever a wrapper passes to it.
        """
        token = _REPLACED.set(
            _ReplacedRun(self, model, session_id, dict(headers), before_admission, request_id)
        )
        try:
            return evaluate(body, model, session_id, headers, **kwargs)
        finally:
            _REPLACED.reset(token)

    def is_approved_hold(self, chosen: bytes) -> bool:
        """Whether ``chosen`` is the held request and the built-in guard released it."""
        return self.approved_hold(chosen) is not None

    def approved_hold(self, chosen: bytes) -> Optional[PendingRequest]:
        """The hold with the body ``chosen`` that the built-in guard released."""
        return next((hold for hold in self.released if hold.raw_request_blob == chosen), None)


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
    first: Optional[_EvaluatorBodies] = None,
    final_body: Optional[bytes] = None,
    reroute_only: bool = False,
) -> _EvaluatorBodies:
    """Find what a replaced ``evaluate`` may send, without a change to a guard row.

    Uses the hold lookup and the directive removal of :func:`prepare_inbound`.
    After the transforms ``first`` is the result for the model of the client, and
    ``final_body`` the transformed request. As in the built-in path the hold for
    the model of the client goes first.
    """
    if first is not None and (first.hold_id or not first.limits.cfg.enabled):
        found = first
    else:
        found = _find_bodies(body, model, session_id, headers, config)
        if first is not None:
            found = replace(found, inbound_model=first.inbound_model, seen_at=first.seen_at)
            if found.hold_id and final_body is not None and found.expected is None:
                final_body = _final_without_directives(
                    body, first.stripped, found.stripped, final_body
                )
                if final_body is None:
                    raise ValueError("a transform moved the control directive")
    if final_body is None:
        return found
    fresh = found.expected is not None and found.held is None
    return replace(
        found,
        stripped=final_body,
        expected=final_body if fresh else found.expected,
        reroute_only=reroute_only,
    )


def _find_bodies(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    config: Optional[SpendGuardConfig],
) -> _EvaluatorBodies:
    seen_at = time.time()
    # Match prepare_inbound. With durable reservations the proxy supplies
    # the preflight config and the accounting store previews the rolling caps.
    cfg = config or replace(load_config(), reservations_enabled=False)
    if not cfg.enabled:
        limits = _ReplayLimits(cfg, session_id, headers, None)
        clean = _strip_inbound(strip_directives(body), None, 0)[1]
        return _EvaluatorBodies(clean, None, None, limits, body, model)
    store = PendingStore(cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    reply = _inbound_hold(store, approvals, body, model, session_id, headers, seen_at)
    hold, tip = reply.hold, reply.tip
    hold_id = hold.pending_id if hold is not None else ""
    if hold is not None and (hold.status != "pending" or hold.expires_at <= time.time()):
        hold = None
    expected = None
    stops = reply.intent == Intent.NEGATIVE or bool(tip and (tip.cancel or tip.estimate_only))
    if hold is None:
        if reply.stripped != body and not (tip and (tip.cancel or tip.estimate_only)):
            expected = reply.stripped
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
                reply.reply_at,
            )
            if added or used:
                tip = _without_approval(tip)
    elif reply.approves and not reply.resent and not reply.uncertain:
        expected = hold.raw_request_blob
    return _EvaluatorBodies(
        reply.stripped,
        hold,
        expected,
        _ReplayLimits(cfg, session_id, headers, tip),
        body,
        model,
        # It gets its answer here and starts nothing.
        local_reply=reply.uncertain or (stops and bool(hold_id)),
        hold_id=hold_id,
        seen_at=seen_at,
        history=reply.history,
    )


def prepare_inbound(
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    *,
    config: Optional[SpendGuardConfig] = None,
    _spent: Optional[list[bool]] = None,
    _seen: tuple[float, str] = (0.0, ""),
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
    seen_at, seen_hold = _seen[0] or time.time(), _seen[1]
    spent = _spent if _spent is not None else []
    cfg = config or replace(load_config(), reservations_enabled=False)

    # Disabled → forward without a decision. This is the soft-launch path.
    if not cfg.enabled:
        return InboundGuardResult(outcome=_while_off(body))

    store = PendingStore(cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    reply = _inbound_hold(store, approvals, body, model, session_id, headers, seen_at)
    return _resolve_inbound(
        cfg,
        store,
        approvals,
        reply,
        body,
        model,
        session_id,
        headers,
        spent,
        seen_at,
        seen_hold=seen_hold,
    )


def _resolve_inbound(
    cfg: SpendGuardConfig,
    store: PendingStore,
    approvals: ContextApprovals,
    reply: _Reply,
    body: bytes,
    model: str,
    session_id: str,
    headers: dict[str, str],
    spent: list[bool],
    seen_at: float,
    *,
    seen_hold: str = "",
    final_body: Optional[bytes] = None,
    later: Optional[list[Callable[[], None]]] = None,
) -> InboundGuardResult:
    """Act on ``reply``, which arrived at ``seen_at`` with ``seen_hold`` in scope.

    It never approves or cancels a hold that another request opened after that.
    """
    subagent = _subagent(headers)
    approval_key = scope_key(session_id, model, headers)
    session_scope_key = scope_key(session_id, "", headers)
    hold, tip_directive, forward_body = reply.hold, reply.tip, reply.stripped

    limit_rows = reply.limit_rows
    if hold is not None:
        if reply.said is not None:
            # Before any answer, also when this request approves: the approval can be refused.
            limit_rows |= {approvals.limit_hold(hold.pending_id, reply.said)}
        _note_replies(approvals, cfg, hold, body, reply.again)

    def refuse(pending: Optional[PendingRequest]) -> InboundGuardResult:
        unnamed = _unnamed_reply(store, session_id, headers)
        return InboundGuardResult(
            outcome=_refuse_uncertain(cfg, session_id, pending, tip_directive, unnamed)
        )

    def cancel(pending: Optional[PendingRequest], reason: str) -> InboundGuardResult:
        hold_id = pending.pending_id if pending else ""
        failed = ""
        if pending is None:
            corrupted = approvals.revoke_session(
                session_scope_key, approval_key, session_id=session_id, seen_at=seen_at
            )
        else:
            corrupted = 0
            done, why, _ = store._cancel_hold(
                hold_id,
                revoke_session_approvals=True,
                require_open_transition=True,
                reply_revoke_scope=(session_scope_key, approval_key),
                seen_at=seen_at,
            )
            failed = "" if done else why
        lost = bool(failed) and failed not in _REVOCATION_INCOMPLETE
        if not failed and store._has_corrupt_open_hold(session_id, headers):
            failed = "corrupt_open_hold_in_session"
        elif corrupted:
            failed = "corrupted_session_hold_headers"
        if failed:
            _audit(
                cfg,
                "cancel_race" if lost else "revocation_incomplete",
                session_id,
                decision_str="cancel_race" if lost else "block",
                reason=f"{reason}:{failed}" if lost else failed,
                pending_id=hold_id,
                projected_tokens=pending.projected_tokens if pending else 0,
                tip=tip_directive,
            )
            return InboundGuardResult(
                outcome=_already_settled_outcome(failed, hold_id)
                if lost
                else _cancel_incomplete_outcome(failed, pending_id=hold_id or None)
            )
        _audit(
            cfg,
            "cancel",
            session_id,
            decision_str="cancel",
            reason=reason,
            pending_id=hold_id,
            projected_tokens=pending.projected_tokens if pending else 0,
            tip=tip_directive,
        )
        return InboundGuardResult(
            outcome=GuardOutcome(
                kind="cancel",
                response_body=build_cancelled(pending),
                http_status=200,
                pending_id=pending.pending_id if pending else None,
                audit_event="cancel",
            )
        )

    if reply.uncertain:
        if (
            hold is not None
            and hold.expires_at > time.time()
            and reply.approves
            and _answered_another(approvals, approval_key, hold, body, reply.reply_at)
        ):
            # It is known: this reply approved its own question before.
            return InboundGuardResult(outcome=_held_response(hold))
        return refuse(hold)
    if reply.voided:
        spent.append(True)
    if subagent and _tip_acts(tip_directive):
        assert tip_directive is not None
        tip_directive = _without_approval(tip_directive)
        spent.append(True)

    # [TPK: cancel] — terminal cancel revokes all model grants in this
    # session/principal scope and discards any pending hold (including
    # cross-model holds). When cancel carries additional message text that
    # continues to Phase 2, defer revocation to Phase 3 so a DLP/Reroute
    # refusal still mutates zero guard state.
    deferred_cancel = False
    if tip_directive is not None and tip_directive.cancel:
        existing = hold
        if not subagent and existing is None:
            existing = store.latest_hold(session_id, headers=headers)
            if existing is None:
                existing = store.latest_hold(session_id, model=model, headers=_unscoped(headers))
            if existing and (
                existing.created_at > seen_at
                or _asked_elsewhere(existing, reply.asked_by, reply.question_key)
            ):
                return refuse(existing)
        # A hold that another request settled meanwhile was still what this stops.
        if not reply.resent and (existing or tip_directive.bare or seen_hold):
            if not subagent:
                result = cancel(existing, "tip_directive_cancel")
                if result.outcome is not None and result.outcome.kind == "cancel":
                    store.discard_expired(session_id, headers=headers)
                return result
            return InboundGuardResult(
                outcome=GuardOutcome(
                    kind="cancel",
                    response_body=build_cancelled(None),
                    http_status=200,
                    audit_event="cancel",
                )
            )
        if not subagent:
            deferred_cancel = True
        tip_directive = _without_approval(tip_directive)
        spent.append(True)

    if (
        hold is None
        and not subagent
        and reply.intent == Intent.NEGATIVE
        and store._has_corrupt_open_hold(session_id, headers)
    ):
        return cancel(None, "pending_intent_resolved:negative")

    # Read-only directive turn-dedup check in Phase 1 (commits strictly in
    # Phase 3). For persistent grants (`15m`/`session`), defer the `used &&
    # !active(final_approval_key)` check to Phase 3 where `final_model` is
    # known so a model-switching transform never drops an active grant.
    tip_turn = directive_turn = ""
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        assert tip_directive is not None
        directive_turn, added, used = _directive_usage(
            approvals, session_id, subagent, approval_key, session_scope_key, body, reply.reply_at
        )
        if added or (not persistent and used):
            tip_directive = with_limits(
                None if used else _without_approval(tip_directive), reply.limits
            )
            directive_turn = ""
            spent.append(True)
            if used and hold is not None:
                _count_no_more(hold, body, reply.reply_at)
        elif not persistent:
            tip_turn = directive_turn

    # Inbound anti-loop dedup (fast path for untransformed byte-identical retries).
    request_hash = hash_request(forward_body if final_body is None else final_body, model)
    recent = (
        None
        if subagent or final_body is not None
        else store.recent_block_by_hash(
            request_hash, within_seconds=30.0, session_id=session_id, headers=headers
        )
    )
    if (
        recent is not None
        and recent.status in ("pending", "expired", "discarded")
        and recent.expires_at > time.time()
        and scope_key(session_id, recent.model, recent.raw_request_headers) == approval_key
        and not _tip_acts(tip_directive)
    ):
        _note_replies(approvals, cfg, recent, body)
        repeated = _repeat_block(recent)
        _audit(
            cfg,
            "anti_loop_hit",
            session_id,
            decision_str="block",
            reason="anti_loop_cache_hit:recent_block_same_request_hash",
            pending_id=recent.pending_id,
            projected_tokens=recent.projected_tokens,
            tip=tip_directive,
            extra=_explain.as_answered(repeated, cause="retry"),
        )
        return InboundGuardResult(
            outcome=GuardOutcome(
                kind="block",
                response_body=repeated,
                http_status=402,
                pending_id=recent.pending_id,
                audit_event="anti_loop_hit",
            )
        )

    asks = tip_directive is not None and tip_directive.estimate_only
    context = InboundGuardContext(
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
        scope_replay=None,
        late_pending=None,
        late_reply_hash="",
        reply_at=reply.reply_at,
        existing_pending_id=hold.pending_id if hold else "",
        held=hold,
        deferred_cancel=deferred_cancel,
        limits=reply.limits,
        since=reply.since if reply.approves or asks else None,
        again=reply.again,
        limit_rows=limit_rows,
        history=reply.history,
        question_key=reply.question_key,
        seen_at=seen_at,
    )
    if hold is None:
        return InboundGuardResult(context=context)

    # A hold is in scope: approve it, cancel it, ask again or go on without it.
    def wait(same_question: bool = False) -> InboundGuardResult:
        assert hold is not None
        outcome = _held_response(hold)
        write = partial(
            _audit,
            cfg,
            "pending_waiting",
            session_id,
            decision_str="block",
            reason="pending_hold_open",
            pending_id=hold.pending_id,
            projected_tokens=hold.projected_tokens,
            tip=tip_directive,
            extra=_explain.as_answered(
                outcome.response_body, cause=_cause(body, hold, request_hash, same_question)
            ),
            once_in=_WAITING_ROW_SECONDS,
        )
        if later is None:
            write()
        else:
            later.append(write)
        return InboundGuardResult(outcome=outcome)

    expired = hold.expires_at <= time.time()
    if not reply.typed and not _tip_acts(tip_directive):
        if expired and _CREATES_BATCH.get():  # A new batch never has a typed text.
            return InboundGuardResult(context=replace(context, unanswered=hold))
        return wait(bool(reply.question_key) and hold.question == reply.question_key)
    approving = reply.approves and _approves(tip_directive, reply.intent)
    if not _tip_acts(tip_directive) and (
        reply.resent
        or hold.request_hash == request_hash
        or (reply.question_key and hold.question == reply.question_key)
        or _held_turn(hold) == approval_turn(forward_body)
    ):
        # The held request itself, resent after the anti-loop window or
        # after a transform (e.g. DLP redact) altered the held blob, or a
        # later request of the same user turn, is never a reply to the
        # hold: a held "continue" turn never approves itself (TPK-015).
        # A transform can change the held text, so the question of the client
        # decides. Only a hold of an earlier version does not have that one.
        if not expired:
            return wait(same_question=True)
        approving = False
        retry = _cause(body, hold, request_hash, same_question=True) == "retry"
        context = replace(context, retry=retry)
    # A directive is used for the whole session, a bare answer only in its thread.
    words = approval_fingerprint(forward_body)
    reply_hash = directive_turn or _in_thread(hold.raw_request_headers, words)
    # The text behind a used directive ("go") is used too.
    if approving and (
        spent
        or approvals.reply_used(approval_key, reply_hash)
        or approvals.reply_used(approval_key, directive_turn or words)  # Stored with no thread.
        or _answered_another(approvals, approval_key, hold, body, reply.reply_at)
    ):
        if not expired:
            _count_no_more(hold, body, reply.reply_at)
            return wait()
        # A used reply cannot authorize another send, but it must
        # not pin an expired hold forever either.
        approving = False
        context = replace(context, tip_directive=reply.limits)
    if approving and expired and _CREATES_BATCH.get():
        # The reply has no batch in it that could be sent in place of the held one.
        with contextlib.suppress(ReplyClaimLost):  # Another request used the reply.
            answer = _reply_to(hold, body, reply.reply_at)
            approvals.remember_reply(approval_key, reply_hash, answer)
        store.discard(hold.pending_id)
        return InboundGuardResult(outcome=_expired_hold_response(hold))
    if approving and expired:
        return InboundGuardResult(
            context=replace(context, late_pending=hold, late_reply_hash=reply_hash)
        )
    if approving:
        # All replay approvals use the same estimation and cap path
        # as fresh requests before consuming the held bytes.
        return InboundGuardResult(
            context=replace(
                context,
                scope_replay=hold,
                forward_body=hold.raw_request_blob,
                replay_from_directive=reply.intent != Intent.POSITIVE,
            )
        )
    if reply.intent == Intent.NEGATIVE:
        return cancel(hold, "pending_intent_resolved:negative")
    if expired or (tip_directive is not None and tip_directive.estimate_only):
        # A new human request supersedes an expired hold and is evaluated
        # normally. Defer the SQLite discard until Phase 3 so Phase 1 stays
        # read-only if Reroute or DLP later refuses the request.
        return InboundGuardResult(
            context=replace(context, expired_to_discard=hold.pending_id if expired else "")
        )
    outcome = _ask_again(hold, reply.not_approved)
    write = partial(
        _audit,
        cfg,
        "reprompt",
        session_id,
        decision_str="reprompt",
        reason=f"pending_intent_resolved:{reply.intent.value}",
        pending_id=hold.pending_id,
        projected_tokens=hold.projected_tokens,
        tip=tip_directive,
        extra=_explain.as_answered(outcome.response_body),
    )
    if later is None:
        write()
    else:
        later.append(write)
    return InboundGuardResult(outcome=outcome)


def _final_without_directives(
    request: bytes, handed: bytes, clean: bytes, final_body: bytes
) -> Optional[bytes]:
    """The transformed request without the directives of the client, or None.

    ``clean`` is the request of the client without them, and ``handed`` is what the
    transforms got. That one can still have one when
    only the hold of the final model shows where the reply starts. None when a
    transform copied or moved a directive, or when the request is no strict JSON.
    """
    tips = [part.tip for part in read_turn(request).parts if part.tip is not None]
    if not tips:
        return final_body
    left = [part.tip for part in read_turn(handed).parts if part.tip is not None]

    def spelled(body: bytes) -> str:
        """The request as JSON output spells it, with both of two equal keys."""
        text = body.decode("utf-8", errors="replace")
        return json.dumps(json.loads(text, object_pairs_hook=lambda own: [*chain(*own)])).lower()

    try:
        json.dumps(json.loads(final_body), allow_nan=False)
        kept, found = spelled(clean), spelled(final_body)
    except ValueError:
        return None
    for tip in tips:
        raw = json.dumps(tip.raw.strip())[1:-1].lower()
        if found.count(raw) > kept.count(raw):
            stripped = _strip_expected_merged_directive(final_body, tip) if tip in left else None
            if stripped is None or (found := spelled(stripped)).count(raw) > kept.count(raw):
                return None
            final_body = stripped
    return final_body


def resolve_cross_model_hold(
    ctx: InboundGuardContext,
    final_model: str,
    final_body: bytes,
    *,
    later: Optional[list[Callable[[], None]]] = None,
) -> InboundGuardResult:
    """Phase 2b: cross-model hold lookup BEFORE final outbound DLP.

    Runs ONLY when transforms switched the model (``final_model != ctx.inbound_model``)
    and Phase 1 found no hold on ``inbound_model``. It reads the request of the
    client again with the rule of Phase 1, and is read-only on its continuation
    path (a cancel takes effect immediately, matching Phase 1). Resolving the held
    replay payload BEFORE final outbound DLP guarantees:
      - outbound DLP scans the actual replayed bytes ONCE, and
      - a DLP 403 block never consumes a hold or creates a persistent grant.

    With ``later``, the audit row of a question goes there. The caller writes it
    when it answers with the question, and not when a limit answers instead.
    """
    if (
        not ctx.cfg.enabled
        or final_model == ctx.inbound_model
        or ctx.subagent
        or ctx.existing_pending_id
    ):
        return InboundGuardResult(context=ctx)
    store = PendingStore(ctx.cfg.audit_db_path)
    approvals = ContextApprovals(store.path)
    reply = _inbound_hold(
        store, approvals, ctx.raw_body, final_model, ctx.session_id, ctx.headers, ctx.seen_at
    )
    if reply.hold is None:
        return InboundGuardResult(context=ctx)
    found = _resolve_inbound(
        ctx.cfg,
        store,
        approvals,
        reply,
        ctx.raw_body,
        final_model,
        ctx.session_id,
        ctx.headers,
        [],
        ctx.seen_at,
        final_body=final_body,
        later=later,
    )
    if found.context is None:
        return found
    context = found.context
    if context.scope_replay is None:
        clean = _final_without_directives(
            ctx.raw_body, ctx.forward_body, reply.stripped, final_body
        )
        if clean is None:
            return InboundGuardResult(outcome=_uncertain_response(reply.hold))
        context = replace(context, forward_body=clean)
    return InboundGuardResult(
        context=replace(
            context,
            inbound_model=ctx.inbound_model,
            deferred_cancel=ctx.deferred_cancel or context.deferred_cancel,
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
    # A batch counts at least as its body does as one request.
    views = (est, getattr(est, "_whole", None) or est)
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
        "projected_cost_usd": max(float(view.projected_cost_usd) for view in views),
        "projected_input_tokens": max(int(view.projected_input_tokens) for view in views),
        "projected_output_tokens": max(int(view.projected_output_tokens) for view in views),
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
    # Keep the 1-arg call when no part of the estimate needs an explanation, so
    # callers or tests that stub ``build_rolling_cap_block(breach)`` remain compatible.
    encrypted = getattr(est, "encrypted_reasoning_tokens", 0)
    response_body = (
        build_rolling_cap_block(breach, risk=est, prior_count=prior_count)
        if est.unreadable_input_tokens or encrypted or prior_count is not None
        else build_rolling_cap_block(breach)
    )
    response_body = _explain.describe_rolling_cap(
        response_body, breach, est, measured=prior_count, cfg=cfg
    )
    _audit(
        cfg,
        "rolling_cap_block",
        session_id,
        decision_str="rolling_cap_block",
        reason=reason,
        projected_cost=est.projected_cost_usd,
        projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
        tip=tip,
        extra=_explain.as_answered(response_body),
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
    body: bytes,
    prior_count: int | None = None,
) -> GuardOutcome:
    """Audit and return the refusal of a hard stop or of a cap without approval."""
    hard = decision.decision == "hard_block"
    kind: OutcomeKind = "hard_block" if hard else "block"
    response_body = (build_hard_block if hard else build_block)(decision, prior_count=prior_count)
    _audit(
        cfg,
        kind,
        session_id,
        decision_str=kind,
        reason=decision.reason,
        projected_cost=est.projected_cost_usd,
        projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
        tip=tip,
        extra=_explain.as_answered(response_body, **({} if hard else {"cause": _cause(body)})),
    )
    return GuardOutcome(
        kind=kind,
        response_body=response_body,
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
        extra=_explain.as_answered(outcome.response_body),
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
    estimates = ctx.tip_directive is not None and ctx.tip_directive.estimate_only
    if ctx.deferred_cancel and not ctx.subagent and not estimates:
        approvals.revoke_session(
            scope_key(ctx.session_id, "", ctx.headers),
            scope_key(ctx.session_id, final_model, ctx.headers),
            session_id=ctx.session_id,
            seen_at=ctx.seen_at,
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
            return _refuse_limit(
                cfg, ctx.session_id, decision, est, tip, body=final_body, prior_count=prior_count
            )
        if estimate_only:
            return None  # Admission answers with the estimate and sends nothing.
    refusal = accounting.preview_admit(
        final_body,
        final_model,
        request_id,
        headers,
        precomputed_estimate=est,
        precomputed_decision=decision,
        prior_count=prior_count,
    )
    if refusal is None:
        return None
    risk = est or (refusal.decision.risk if refusal.decision is not None else None)
    # Without reservations the accounting does not read the config.
    config = accounting.config if accounting.store is not None else load_config()
    event = refusal.audit_event or refusal.kind
    write_audit(
        config.audit_db_path,
        event_type=event,
        session_id=accounting.session_id,
        decision_str=refusal.kind,
        reason=refusal.decision.reason if refusal.decision else "durable_cap_breach",
        projected_cost=risk.projected_cost_usd if risk else None,
        projected_tokens=(
            int(risk.projected_input_tokens) + int(risk.projected_output_tokens) if risk else None
        ),
        tip=ctx.tip_directive if ctx is not None else None,
        extra=_explain.as_answered(
            refusal.response_body, **({"cause": _cause(final_body)} if event == "block" else {})
        ),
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
    # An estimate writes nothing.
    estimates = ctx.tip_directive is not None and ctx.tip_directive.estimate_only
    approvals = ContextApprovals(store.path)
    approval_key = scope_key(session_id, final_model, headers)
    session_scope_key = scope_key(session_id, "", headers)

    tip_directive = ctx.tip_directive
    tip_turn = ctx.tip_turn
    directive_turn = ctx.directive_turn
    scope_replay = ctx.scope_replay
    late_pending = ctx.late_pending
    # A directive in front of a tool result can be for the hold of a named thread. One that
    # was used for the final model approves nothing more: the tool loop of its request goes on.
    if (
        tip_directive is not None
        and (tip_directive.allow_scope or tip_directive.bypass)
        and not estimates
        and not approvals.reply_used(approval_key, directive_turn)
        and _unnamed_reply(store, session_id, headers)
    ):
        return _refuse_uncertain(cfg, session_id, scope_replay or late_pending, tip_directive, True)
    if not estimates:
        _maybe_expire_pending(store)
    late_reply_hash = ctx.late_reply_hash
    earlier_hold_expired = False
    late_limit = None
    eval_body = final_body
    reply_at = ctx.reply_at

    if late_pending is not None and not estimates:
        if not _on_held_route(late_pending.held_route):
            return _held_response(late_pending)  # Before anything here changes the store.

    # Execute deferred Phase 1 maintenance writes now that Phase 2 (Reroute /
    # transforms / final outbound DLP) has succeeded.
    _commit_cancel(ctx, approvals, final_model)
    if ctx.expired_to_discard and not estimates:
        store.discard(ctx.expired_to_discard)
    if not subagent and not estimates:
        kept = scope_replay or late_pending or ctx.unanswered
        keep_id = kept.pending_id if kept is not None else ""
        store.discard_expired(session_id, keep_id=keep_id, headers=headers)

    # Commit directive turn-dedup tracking and enforce final_model approval_key.
    persistent = tip_directive is not None and tip_directive.allow_scope in ("15m", "session")
    if persistent or _one_request_tip(tip_directive):
        if session_id:
            directive_turn = directive_turn or (subagent + approval_turn(ctx.raw_body, reply_at))
            text_added = approvals.text_added_readonly if estimates else approvals.text_added
            added = text_added(session_scope_key, directive_turn, approval_turn(ctx.raw_body))
        else:
            directive_turn = directive_turn or (subagent + approval_fingerprint(ctx.raw_body))
            added = False
        used = approvals.reply_used(approval_key, directive_turn)
        # Under a newer grant the request has the limits of that one, as without a directive.
        own = persistent and approvals._active_from(directive_turn, approval_key, session_scope_key)
        if added or used and not own:
            tip_directive = with_limits(
                None if used else _without_approval(tip_directive), ctx.limits
            )
            directive_turn = ""
            tip_turn = ""
            _spent.append(True)
            # If Phase 1/2b authorized replay strictly from this now-spent
            # directive (not from an explicit human POSITIVE reply), refuse to
            # consume the hold without a valid claim.
            if scope_replay is not None and ctx.replay_from_directive:
                if used:
                    _count_no_more(scope_replay, ctx.raw_body, reply_at)
                return _held_response(scope_replay)
        elif not persistent:
            tip_turn = directive_turn

    # Unconditional post-transform anti-loop dedup (also protects Phase 3
    # retries from inserting duplicate holds for identical bodies/models).
    if scope_replay is None and not subagent and not _tip_acts(tip_directive):
        post_hash = hash_request(eval_body, final_model)
        recent = store.recent_block_by_hash(
            post_hash, within_seconds=30.0, session_id=session_id, headers=headers
        )
        if (
            recent is not None
            and recent.status in ("pending", "expired", "discarded")
            and recent.expires_at > time.time()
            and scope_key(session_id, recent.model, recent.raw_request_headers) == approval_key
        ):
            _note_replies(approvals, cfg, recent, ctx.raw_body)
            repeated = _repeat_block(recent)
            _audit(
                cfg,
                "anti_loop_hit",
                session_id,
                decision_str="block",
                reason="anti_loop_cache_hit:recent_block_same_request_hash",
                pending_id=recent.pending_id,
                projected_tokens=recent.projected_tokens,
                tip=tip_directive,
                extra=_explain.as_answered(repeated, cause="retry"),
            )
            return GuardOutcome(
                kind="block",
                response_body=repeated,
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
                outcome = _expired_hold_response(scope_replay)
                _audit(
                    cfg,
                    "pending_expired",
                    session_id,
                    decision_str="block",
                    reason="pending_hold_expired",
                    pending_id=scope_replay.pending_id,
                    extra=_explain.as_answered(outcome.response_body),
                )
                return outcome
            _count_no_more(scope_replay, ctx.raw_body, reply_at)
            return _held_response(scope_replay)
        stripped_ctx = replace(
            ctx,
            tip_directive=ctx.limits,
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

    def _still_held(hold: PendingRequest) -> GuardOutcome:
        # Another request changed the hold or set a limit for it after this approval was read.
        _note_replies(approvals, cfg, hold, ctx.raw_body, ctx.again, est)
        outcome = _held_response(hold)
        _audit(
            cfg,
            "pending_waiting",
            session_id,
            decision_str="block",
            reason="pending_hold_open",
            pending_id=hold.pending_id,
            projected_tokens=hold.projected_tokens,
            tip=tip_directive,
            extra=_explain.as_answered(outcome.response_body),
        )
        return outcome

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

    if late_pending is not None and not estimates:
        from ._context_window import get_model_max_context

        window = get_model_max_context(model)
        expired_input = late_pending.projected_input_tokens
        if expired_input is None:
            expired_input = late_pending.projected_tokens
        if window and est.projected_input_tokens <= expired_input + window * 0.1:
            tip_directive = tip_directive or TIPDirective(allow_scope="once")
            if tip_directive.unread_max and not _tip_acts(tip_directive):
                tip_directive = replace(tip_directive, allow_scope="once")
        else:
            earlier_hold_expired = True
            late_limit = _explain.of_late_approval(
                expired_input, window, est.projected_input_tokens
            )
            answer, _ = _reply_to(late_pending, ctx.raw_body, reply_at)
            for name in (late_reply_hash, f"{answer[0]}:late"):  # See ``_record_answer``.
                approvals.remember_reply(approval_key, name)
            tip_directive = with_limits(limits_of(tip_directive), ctx.limits)
    tip_directive = with_limits(tip_directive, ctx.since, framed=True)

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
            _forget_session_agents,
            _preview_rolling_caps,
            check_rolling_caps_and_admit,
            record_session_agent,
        )

        cap_check = _rolling_cap_check(cfg, headers, est)
        if estimates:
            # The spend of the session stays with the agent that it counts for.
            breach = _preview_rolling_caps(session_id, **cap_check) if cap_check else None
            if breach is not None:
                return _refuse_rolling_cap(
                    cfg, session_id, breach, est, tip_directive, prior_count=prior_count
                )
        elif cap_check is None:
            record_session_agent(session_id, _agent(headers))
            _forget_session_agents(cfg.rolling_caps_window_seconds)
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
        _explain.remember_measured(decision, prior_count)

        # ── [TPK: estimate=on] short-circuit BEFORE persistent-grant redemption
        # so an estimate-only check never decrements a persistent grant's budget.
        if (
            tip_directive is not None
            and tip_directive.estimate_only
            and decision.decision != "hard_block"
        ):
            _cancel_admission()  # nothing forwards, nothing spends
            holds = ctx.since is not None and ctx.since.estimate_only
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
                response_body=build_estimate(
                    est, prior_count=prior_count, held=ctx.held if holds else None
                ),
                http_status=200,
                decision=decision,
                audit_event="estimate",
            )

        if (
            scope_replay is None
            and (decision.decision in ("allow", "warn") or decision.requires_approval)
            and ctx.is_empty
        ):
            # Before a grant, a hold or an approval changes. A limit answers in front of this.
            _cancel_admission()
            _audit(
                cfg,
                "reprompt",
                session_id,
                decision_str="reprompt",
                reason="only_directives",
                tip=tip_directive,
            )
            return _nothing_to_send()

        grant_helps = above_grant = False
        if earlier_hold_expired and (
            decision.decision in ("allow", "warn") or decision.requires_approval
        ):
            decision = PreflightDecision(
                decision="block",
                reason="earlier_hold_expired",
                requires_approval=True,
                risk=est,
                _limit=late_limit,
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
                _explain.remember_measured(decision, prior_count)
                _audit(
                    cfg,
                    "context_grant_bypass",
                    session_id,
                    decision_str="allow",
                    projected_tokens=est.projected_input_tokens,
                )
            elif grant_helps:
                above_grant = approvals.active(approval_key)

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
                        limits=ctx.limit_rows,
                        tip=tip_directive if has_persistent_grant else None,
                        risk=est if has_persistent_grant else None,
                        session_scope_key=session_scope_key,
                    )
                except ReplyClaimLost:
                    _cancel_admission()
                    return _evaluate_after_lost_claim()
                if not consumed_exp:
                    _cancel_admission()
                    return _still_held(late_pending)
                grant_created_in_tx = has_persistent_grant
            if scope_replay is not None:
                try:
                    claimed = approvals.consume_held(
                        approval_key,
                        tip_turn if claim_turn else "",
                        scope_replay.pending_id,
                        answer=_reply_to(scope_replay, ctx.raw_body, reply_at),
                        limits=ctx.limit_rows,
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
                        outcome = _expired_hold_response(latest_row or scope_replay)
                        _audit(
                            cfg,
                            "pending_expired",
                            session_id,
                            decision_str="block",
                            reason="pending_hold_expired",
                            pending_id=scope_replay.pending_id,
                            tip=tip_directive,
                            extra=_explain.as_answered(outcome.response_body),
                        )
                        return outcome
                    return _still_held(scope_replay)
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
            # As long as a reservation accepts, because a client can choose this ID.
            named = 0 < len(ctx.request_id) <= 512
            send = {"request_id": ctx.request_id} if named else None
            if scope_replay is not None:
                _audit(
                    cfg,
                    "replay",
                    session_id,
                    decision_str="replay",
                    pending_id=scope_replay.pending_id,
                    tip=tip_directive,
                    extra=send,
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
                    extra=_explain.for_warning(decision, ctx.send_id),
                )
            # Even with TPK-bypass we audit (allow path with tip_directive set).
            # An invalid or refused directive approves nothing, so it is no bypass.
            if tip_directive is not None:
                bypass = decision.reason == "tip_bypass_within_ceiling"
                _audit(
                    cfg,
                    "tip_bypass" if bypass else "allow",
                    session_id,
                    decision_str="allow",
                    reason=f"tip_bypass:{decision.reason}" if bypass else decision.reason,
                    projected_cost=est.projected_cost_usd,
                    projected_tokens=int(est.projected_input_tokens)
                    + int(est.projected_output_tokens),
                    pending_id=late_pending.pending_id if late_pending is not None else "",
                    tip=tip_directive,
                    extra=send,
                )
            # A plain "yes" to an expired hold has no directive of its own to remove.
            plain = late_pending is not None and ctx.tip_directive is None
            kind: OutcomeKind = (
                "forward_modified" if forward_body is not body and not plain else "forward"
            )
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
                cfg, session_id, decision, est, tip_directive, body=body, prior_count=prior_count
            )

        # ── Block → store pending atomically, return block JSON
        _cancel_admission()  # blocked requests never reach the provider
        if not decision.requires_approval:
            return _refuse_limit(
                cfg, session_id, decision, est, tip_directive, body=body, prior_count=prior_count
            )
        if scope_replay is not None:
            # An approval outside this band's scope leaves the original hold
            # available for a one-request approval, without adding another row.
            _note_replies(approvals, cfg, scope_replay, ctx.raw_body, ctx.again, est, decision)
            held = _held_response(scope_replay)
            if decision.threshold_hit == "tip_ceiling" and reply_that_sends(scope_replay)[0]:
                # Only this approval has the limit, so another approval can release the hold.
                held.response_body = build_block(decision, scope_replay, prior_count=prior_count)
            _audit(
                cfg,
                "pending_waiting",
                session_id,
                decision_str="block",
                reason=decision.reason,
                pending_id=scope_replay.pending_id,
                projected_cost=est.projected_cost_usd,
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
                tip=tip_directive,
                extra=_explain.as_answered(held.response_body),
            )
            return held
        if ctx.unanswered is not None:
            # A late yes to the first question must not meet a hold that the user never saw.
            return _held_response(ctx.unanswered)
        cause = "retry" if ctx.retry else _cause(body)
        # A hold that nobody can answer would only stop its session.
        if subagent or not session_id or thread_of(headers) is None:
            response = (
                build_block_subagent(
                    decision, grant_helps, above_grant=above_grant, prior_count=prior_count
                )
                if subagent
                else build_block_session_identity_unavailable(decision, prior_count=prior_count)
            )
            _audit(
                cfg,
                "block",
                session_id,
                decision_str="block" if subagent else "block_session_identity_unavailable",
                reason=f"{decision.reason}:{'subagent' if subagent else 'session_id_unavailable'}",
                projected_cost=est.projected_cost_usd,
                projected_tokens=int(est.projected_input_tokens) + int(est.projected_output_tokens),
                tip=tip_directive,
                extra=_explain.as_answered(response, cause=cause),
            )
            return GuardOutcome(
                kind="block",
                response_body=response,
                http_status=402,
                decision=decision,
                audit_event="block",
            )

        # Before the transaction of the store, in which no other one can read.
        sent_before = frozenset[str]()
        with contextlib.suppress(Exception):  # Only the text depends on it.
            offered = (reply_that_sends(None, decision)[0],)
            question = approval_turn(forward_body)
            sent_before = _used_replies(approvals, approval_key, headers, body, question, offered)

        def _build_hold_response(pending_obj: PendingRequest) -> bytes:
            pending_obj._used = sent_before
            return build_block(decision, pending_obj, prior_count=prior_count)

        store_failure = ""
        open_hold: list[PendingRequest] = []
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
                question=ctx.question_key,
                open_hold=open_hold,
            )
            if open_hold:
                # Another request asked first. One reply must not have two targets.
                _note_replies(approvals, cfg, pending, body)
                return _ask_again(pending)
            if earlier_hold_expired and late_pending is not None:
                store.discard(late_pending.pending_id)  # The new hold replaces it.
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
            response = build_block_store_unavailable(
                decision,
                prior_count=prior_count,
                too_large=getattr(e, "code", "") == "hold_body_too_large",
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
                extra=_explain.as_answered(response, cause=cause),
            )
            return GuardOutcome(
                kind="block",
                response_body=response,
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
            extra=_explain.as_answered(response, cause=cause),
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
    forwarded outcome whose request carried a one-request TPK directive that
    an earlier request of its user turn already used has ``tip_spent`` set.

    In a replaced ``evaluate`` the proxy knows the request and its config, and
    this runs the same three phases on them, whatever the wrapper passes.
    """
    run = _REPLACED.get()
    bodies = run.bodies if run is not None else None
    if run is not None and bodies is not None:
        config = bodies.limits.cfg
        if not config.enabled:
            return GuardOutcome.passthrough(body)
        body, model = bodies.request, bodies.inbound_model
        session_id, headers = run.session_id, run.headers
    seen = (bodies.seen_at, bodies.hold_id) if bodies is not None else (0.0, "")
    spent: list[bool] = []
    prep = prepare_inbound(
        body, model, session_id, headers, config=config, _spent=spent, _seen=seen
    )
    if prep.context is not None and run is not None and bodies is not None:
        model = run.final_model
        prep = resolve_cross_model_hold(prep.context, model, bodies.stripped)
    if prep.outcome is not None:
        return prep.outcome
    ctx = prep.context
    assert ctx is not None
    final_body = ctx.forward_body
    if run is not None and bodies is not None:
        if ctx.scope_replay is None:
            final_body = bodies.stripped
        if run.before_admission is not None:
            refusal = run.before_admission(ctx, final_body)
            if refusal is not None:
                return refusal
        replayed = ctx.scope_replay or ctx.late_pending
        if bodies.reroute_only and replayed is None and ctx.tip_directive is not None:
            ctx = replace(
                ctx,
                tip_directive=_without_approval(ctx.tip_directive),
                tip_turn="",
                directive_turn="",
            )
    if run is not None:
        ctx = ctx.named(run.request_id)
    outcome = admit_final(ctx, final_body, model, target_url=target_url)
    if bodies is not None:
        if outcome.kind == "replay" and ctx.scope_replay is not None:
            bodies.released.append(ctx.scope_replay)  # The store has its body no more.
        elif outcome.kind in ("forward", "forward_modified"):
            bodies.admitted.append(final_body)
    return outcome


def _cause(
    body: bytes,
    hold: Optional[PendingRequest] = None,
    request_hash: str = "",
    same_question: bool = False,
) -> str:
    """Why this request was held, for the audit row only. It never raises.

    A ``retry`` has the hash or the question of ``hold``, or the tool result that its body
    ends with. The later results of a user turn have its question, but not that result.
    """
    try:
        if hold is not None and hold.request_hash == request_hash:
            return "retry"
        kind, call = newest_item(body)
        if hold is not None and same_question and kind == "question":
            return "retry"
        if hold is not None and kind == "tool_result":
            if hold.raw_request_blob:
                return "retry" if newest_item(hold.raw_request_blob) == (kind, call) else kind
            if same_question:
                return "unknown"  # The body is gone, so nothing tells which result it had.
        return kind
    except Exception:
        return "unknown"


def _held_turn(pending: PendingRequest) -> str:
    if pending._expired_question is not None:
        return pending._expired_question.turn
    return approval_turn(pending.raw_request_blob)


def _reply_to(pending: PendingRequest, body: bytes, reply_at: int) -> _Answer:
    """The keys of a reply, and of that reply together with the question of a hold."""
    turn, held = approval_turn(body, reply_at), _held_turn(pending)
    own = _in_thread(pending.raw_request_headers, turn)
    return (f"reply:{own}", f"reply:{own}:{held}"), (f"reply:{turn}", f"reply:{turn}:{held}")


def _answered_another(
    approvals: ContextApprovals, key: str, hold: PendingRequest, body: bytes, reply_at: int
) -> bool:
    """Whether this reply was for another question of its thread, or of an unknown one."""
    # An earlier version stored the answer without its thread.
    return any(approvals.answered_another(key, keys) for keys in _reply_to(hold, body, reply_at))


def _question(pending: PendingRequest, body: bytes) -> str:
    """The key that connects a hold with the message it is for, as the client sent it."""
    return f"{pending.pending_id}:{approval_turn(body)}"


#: What Codex 0.180.0 sends in ``x-openai-subagent`` for a thread in which nobody can type:
#: an agent that another agent started, and ``/review``. It sends no marker for ``/compact``.
#: Another value stays unknown, so its request is held in its own thread.
_CODEX_SUBAGENTS = frozenset({"collab_spawn", "review"})


def _subagent(headers: Optional[dict[str, str]]) -> str:
    """The subagent in the user's session that Claude Code or Codex sends this request for, or "".

    The marker only takes rights away: such a request is never held and approves nothing.
    So it also counts without a usable thread, or with the thread of the main conversation.
    """
    codex = ""
    for name, value in (headers or {}).items():
        lower = str(name).lower()
        if lower == "x-claude-code-agent-id":
            return str(value).strip()
        if lower == "x-openai-subagent":
            kinds = {kind.strip().lower() for kind in str(value).split(",")}
            codex = codex or min(kinds & _CODEX_SUBAGENTS, default="")
    return codex and (thread_of(headers or {}) or codex)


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
    if recent.status != "pending":
        # A "yes" would only open a new hold.
        return build_block(replace(decision, requires_approval=False), recent)
    _, refusal = recent._set_since or (None, None)
    if refusal is not None:
        return build_block(refusal, recent)
    if asked := _first_answer(recent):
        try:
            payload = json.loads(asked)
            error = payload["error"]
            if isinstance(error, dict) and ("input_breakdown" in error or _explain.FIELD in error):
                error["reason"] = decision.reason
                error["threshold_hit"] = decision.threshold_hit
                return _explain.with_explanation(_json_output.dumps(payload).encode(), recent)
        except (AttributeError, ValueError, KeyError, TypeError, RecursionError):
            pass  # A missing or invalid cached explanation must never undo the block.
    return build_block(decision, recent)


def _held_risk(recent: PendingRequest) -> RiskEstimate:
    """The size of a held request, as its hold has it."""
    tokens, output = recent.projected_tokens, 0
    known = recent.projected_input_tokens
    # An earlier version stored only the sum.
    if type(tokens) is int and type(known) is int and 0 <= known <= tokens:
        tokens, output = known, tokens - known
    return RiskEstimate(
        model=recent.model,
        current_context_tokens=0,
        request_tokens=0,
        projected_input_tokens=tokens,
        projected_output_tokens=output,
        projected_cost_usd=recent.projected_cost_usd,
        cache_hit_ratio=0.0,
        rates={},
    )


def _synthetic_decision(recent: PendingRequest) -> PreflightDecision:
    """Reconstruct a minimal PreflightDecision for anti-loop block responses."""
    return PreflightDecision(
        decision="block",
        reason="anti_loop_cache",
        requires_approval=True,
        threshold_hit="anti_loop",
        risk=_held_risk(recent),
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
