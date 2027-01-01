# SPDX-License-Identifier: Apache-2.0
"""Builders for the structured JSON responses the guard returns to clients.

Block / hard-block / cancel / re-prompt / estimate / replay-confirmation —
all keyed by ``error.type`` so agents can switch on it deterministically.
HTTP status is always **402 Payment Required** for blocks, with the JSON
body carrying the recoverable-pause contract.
"""

from __future__ import annotations

__all__ = (
    "ERR_BLOCKED",
    "ERR_CANCELLED",
    "ERR_HARD_BLOCKED",
    "ERR_PENDING_WAITING",
    "ERR_REPROMPT",
    "ERR_ROLLING_CAP_BLOCKED",
    "HTTP_BLOCK",
    "HTTP_CANCELLED",
    "HTTP_ESTIMATE",
    "HTTP_HARD_BLOCK",
    "HTTP_PENDING_WAITING",
    "HTTP_REPROMPT",
    "INFO_ESTIMATE",
    "PendingRequest",
    "PreflightDecision",
    "RiskEstimate",
    "block",
    "block_store_unavailable",
    "build_rolling_cap_block",
    "cancelled",
    "estimate_only",
    "hard_block",
    "pending_waiting",
    "reprompt",
)


from dataclasses import asdict
from typing import TYPE_CHECKING

from tokenpak import _json_output

from . import _explain
from .contracts import PendingRequest, PreflightDecision, RiskEstimate, TIPDirective
from .session_state import LEDGER_ADVICE

if TYPE_CHECKING:
    from .rolling_caps import CapBreach

# Stable error.type strings — agents key on these. Single source of truth.
ERR_BLOCKED = "tokenpak_spend_guard_blocked"
ERR_HARD_BLOCKED = "tokenpak_spend_guard_hard_blocked"
ERR_PENDING_WAITING = "tokenpak_spend_guard_pending"
ERR_CANCELLED = "tokenpak_spend_guard_cancelled"
ERR_REPROMPT = "tokenpak_spend_guard_reprompt"
ERR_ROLLING_CAP_BLOCKED = "tokenpak_spend_guard_rolling_cap_blocked"
INFO_ESTIMATE = "tokenpak_spend_guard_estimate"

# HTTP status — 402 Payment Required best-fits "request requires
# authorization to proceed". 429 (Too Many Requests) was considered but
# implies retry-with-backoff; 402 implies "user action needed", which is
# the correct contract.
HTTP_BLOCK = 402
HTTP_HARD_BLOCK = 402
HTTP_PENDING_WAITING = 402
HTTP_CANCELLED = 200  # cancellation is a successful resolution
HTTP_REPROMPT = 402
HTTP_ESTIMATE = 200


# Hard-block reasons whose policy check explicitly excludes ``unreadable_input_tokens``.
_HARD_LIMIT_WITHOUT_ALLOWANCE_REASONS = frozenset(
    {
        "projected_exceeds_context_window_hard_stop",
        "projected_tokens_exceed_hard_block",
        "projected_cost_exceeds_hard_block",
    }
)


def _describe_input(
    response: dict,
    risk: RiskEstimate | None,
    prior_count: int | None,
    decision: PreflightDecision | None = None,
) -> None:
    """Explain an existing projection without looking at request data or counting again."""
    if not isinstance(response, dict) or risk is None:
        return
    total = risk.projected_input_tokens
    allowance = risk.unreadable_input_tokens
    encrypted = getattr(risk, "encrypted_reasoning_tokens", 0)
    if type(encrypted) is not int or encrypted < 0:
        encrypted = 0
    if (
        type(total) is not int
        or type(allowance) is not int
        or not 0 <= allowance <= total
        or (not allowance and not encrypted and prior_count is None)
    ):
        return

    base = total - allowance
    # A matching provider count can already contribute to the base estimate.
    # It is a historical reference, never another term in the sum.
    response["input_breakdown"] = {
        "estimated_input_without_allowance": base,
        "allowance_tokens": allowance,
        "prior_provider_input_tokens": prior_count,
    }
    if encrypted:
        response["input_breakdown"]["encrypted_reasoning_tokens"] = encrypted
    msg = response.get("message")
    if not isinstance(msg, str):
        return
    # Each part starts a new line, because the message can end with the line of a reply.
    if prior_count is not None:
        msg += (
            f"\nThe provider counted {prior_count:,} input tokens for the matching earlier request."
        )
    if encrypted:
        msg += _describe_encrypted(encrypted, response, decision)
    if not allowance:
        response["message"] = msg
        return

    base_unit = "token" if base == 1 else "tokens"
    allowance_unit = "token" if allowance == 1 else "tokens"
    allowance_verb = "is" if allowance == 1 else "are"
    msg += (
        f"\nEstimated input is {base:,} {base_unit} before the allowance."
        f" {allowance:,} {allowance_unit} {allowance_verb} an allowance for files, images,"
        " thought signatures or other input of uncertain size."
        " A file ID or URL alone gives no verified token count."
    )
    resp_type = response.get("type")
    reason = response.get("reason")
    if (
        resp_type == ERR_HARD_BLOCKED
        and isinstance(reason, str)
        and reason in _HARD_LIMIT_WITHOUT_ALLOWANCE_REASONS
    ):
        msg += " The projection reaches the hard limit even without the allowance."
    elif resp_type == ERR_ROLLING_CAP_BLOCKED or reason == "session_cumulative_cost_exceeded":
        msg += " The cap includes the allowance."
    elif resp_type != ERR_HARD_BLOCKED:
        msg += (
            " TokenPak cannot verify that the full input fits within the limit."
            " For a document, try a shorter text extract."
        )
    response["message"] = msg


def _describe_encrypted(encrypted: int, response: dict, decision: PreflightDecision | None) -> str:
    """What the estimate of encrypted reasoning did to this answer."""
    text = (
        f"\nThe estimate has {encrypted:,} tokens for encrypted reasoning, taken from its length."
        " The real number is most often lower."
    )
    reason = response.get("reason")
    if response.get("type") == ERR_HARD_BLOCKED:
        if reason == "projected_cost_exceeds_hard_block":
            return text + " This dollar limit counts them."
        return text + " The request reaches the hard limit even without them."
    if decision is not None and decision.held_by_encrypted_reasoning:
        return text + " Without them, the request stays below the limit that holds it."
    if response.get("type") == ERR_ROLLING_CAP_BLOCKED or reason == (
        "session_cumulative_cost_exceeded"
    ):
        return text + " The cap counts them."
    return text


ONCE = "[TPK: allow=once]"


def _set_since(
    hold: PendingRequest | None,
) -> tuple[TIPDirective | None, PreflightDecision | None]:
    """What the user set since the question of a hold, and the refusal that this causes."""
    return getattr(hold, "_set_since", None) or (None, None)


def _used(hold: PendingRequest | None) -> frozenset[str]:
    """The replies that the user sent before. Each one counts once."""
    return getattr(hold, "_used", None) or frozenset()


def new_reply(hold: PendingRequest | None, reply: str, always: bool = False) -> str:
    """The directive ``reply``, with a part of the hold ID as its reason when it was used before."""
    if hold is None or not (always or reply in _used(hold)):
        return reply
    return reply.replace("]", f" reason={hold.pending_id[-8:]}]", 1)


def offers_used(answer: bytes, hold: PendingRequest) -> bool:
    """Whether the first answer of a hold offers a reply that the user sent before."""
    offers = (f"eply {name}" for text in _used(hold) for name in (text, f"'{text}'"))
    return any(offer.encode() in answer for offer in offers)


def yes_sends(hold: PendingRequest | None) -> bool:
    """Whether a "yes" releases a hold. After an estimate, with a limit since the question
    that stops the request, or when the user sent the same one before, it does not."""
    said, refusal = _set_since(hold)
    asked = said is not None and said.estimate_only
    return refusal is None and not asked and "yes" not in _used(hold)


def _no_yes(hold: PendingRequest | None) -> str:
    """Why a "yes" does not release a hold."""
    said, _ = _set_since(hold)
    if said is not None and said.estimate_only:
        return "After an estimate, a 'yes' does not send the held request."
    return "You already used 'yes' in this session. It can count only once."


def reply_that_sends(
    hold: PendingRequest | None, decision: PreflightDecision | None = None
) -> tuple[str, str]:
    """The reply that releases a hold, or "" when none does. Each text and action offers this one.

    The second value names the other limit that the request needs, or is "" without a limit of
    the user. ``decision`` is the verdict of an answer that the hold does not have yet.
    """
    _, refusal = _set_since(hold)
    other, enough = _explain.enough(decision or refusal, hold) or ("", "")
    if refusal is not None and refusal.reason != "tip_limit_unreadable":
        return "", other or _explain.HIGHER  # The lowest limit counts, so no approval lifts it.
    if other:  # A "yes" has no limit, so it is not named.
        return new_reply(hold, f"[TPK: allow=once {enough}]"), other
    return "yes" if yes_sends(hold) else new_reply(hold, ONCE), ""


def continue_here(reply: str) -> str:
    """The approval ``reply`` that also stays in a session that Session Reroute wants to end."""
    directive = reply if reply.startswith("[") else ONCE
    return directive.replace("]", " reroute=skip] continue", 1)


def reply_to_continue_here(hold: PendingRequest) -> str:
    """``reply_that_sends`` for the pause of Session Reroute."""
    reply, _ = reply_that_sends(hold)
    return new_reply(hold, continue_here(reply)) if reply else ""


def _own_limit_replies(reply: str, other: str) -> str:
    """What works above a ``max`` of the user."""
    first = f"Reply '{reply}' to send it once with {other}.\n" if reply else ""
    smaller = ", or send a smaller request" if other == _explain.HIGHER else ""
    return f"{first}Reply 'no' to cancel it.\nAfter that, send it again with {other}{smaller}."


def block(
    decision: PreflightDecision,
    pending: PendingRequest | None = None,
    *,
    prior_count: int | None = None,
) -> bytes:
    """Describe a block, offering approval only when it can release the request."""
    risk = decision.risk
    # A repeated request is not estimated again, so the numbers of its hold count.
    repeats = decision.reason == "anti_loop_cache" and pending is not None
    said, refusal = _set_since(pending)
    reply, other = reply_that_sends(pending, None if repeats else decision)
    once = new_reply(pending, ONCE)
    first = "Reply 'yes' to send it once." if yes_sends(pending) else _no_yes(pending)
    message = (
        "TokenPakGuard blocked this request before provider send.\n"
        f"{first}\n"
        "Reply 'no' to cancel it.\n"
        f"Reply '{once}' to send it once.\n"
        "While the hold is open, words after the directive are not sent."
        if decision.requires_approval
        else "TokenPakGuard blocked this request before provider send. "
        "The configured limit cannot be overridden by approval. "
        "Reduce the request or wait for usage to fall below the limit."
    )
    state = _explain.APPROVAL if decision.requires_approval else _explain.HARD_STOP
    stored = pending if repeats or refusal is decision else None
    closed = repeats and not decision.requires_approval
    if closed:
        state = _explain.BLOCKED
        message = (
            "TokenPakGuard blocked this request before provider send, because the same request "
            "was held and closed a moment ago.\n"
            "Send the request again in 30 seconds to get a new question.\n"
            f"Or put '{new_reply(pending, ONCE, always=True)}' in front of it to send it once."
        )
    if (
        decision.reason == "earlier_hold_expired"
        and decision.requires_approval
        and pending is not None
    ):
        # Without a known context window, there is no limit for the growth.
        limit = getattr(decision, "_limit", None)
        grew = limit is None or limit.value is not None
        message = (
            "The earlier hold expired"
            + (
                " and this request grew by more than 10% of the model context window"
                if grew
                else ""
            )
            + ". Review this new estimate"
            + (
                " and reply yes to approve this request."
                if yes_sends(pending)
                else f".\n{first}\nReply '{once}' to send it once."
            )
        )
    if decision.requires_approval and other:
        message = (
            "TokenPakGuard blocked this request before provider send.\n"
            f"{_own_limit_replies(reply, other)}\n"
            "While the hold is open, words after the directive are not sent."
        )
        if said is not None and not reply:
            caps = [f"max=${said.max_cost_usd:g}"] if said.max_cost_usd is not None else []
            if said.max_tokens is not None:
                caps.append(f"max={said.max_tokens}_tokens")
            message = (
                "TokenPakGuard did not send the held request, because it is not within the limit "
                f"that you set: {' '.join(caps)}.\n{_own_limit_replies(reply, other)}"
            )
    if decision.reason == "tip_dollar_limit_unavailable":
        message += (
            "\nThe directive has a limit in dollars, and this setup counts only tokens"
            " (accounting_basis: provider_tokens). Use max=Nk_tokens for a limit."
        )
    payload = {
        "error": {
            "type": ERR_BLOCKED,
            "message": message,
            "reason": decision.reason,
            "threshold_hit": decision.threshold_hit,
            "projected_input_tokens": risk.projected_input_tokens if risk else None,
            "projected_output_tokens": risk.projected_output_tokens if risk else None,
            "projected_cost_usd": risk.projected_cost_usd if risk else None,
            "cache_hit_ratio": risk.cache_hit_ratio if risk else None,
            "model": risk.model if risk else None,
            "pending_id": pending.pending_id if pending else None,
            "expires_at": pending.expires_at if pending else None,
            "requires_approval": decision.requires_approval and bool(reply),
            "approval_prompt": "Proceed? Yes / No"
            if decision.requires_approval and yes_sends(pending)
            else None,
            "retryable": decision.requires_approval or closed,
            "recovery_status": "user_action_required"
            if decision.requires_approval or closed
            else "operator_action_required",
        }
    }
    _describe_input(payload["error"], risk, prior_count, decision)
    _explain.describe(payload["error"], decision, state, measured=prior_count, hold=stored)
    return _json_output.dumps(payload).encode()


#: The limits that can stop a subagent, in the words of the guide.
_LIMITS = {
    "projected_exceeds_context_window_percent": "the limit of {}% of the context window",
    "projected_tokens_exceeded": "the limit of {} tokens",
    "projected_cost_exceeded": "the limit of ${} for each request",
}


def block_subagent(
    decision: PreflightDecision,
    grant_helps: bool,
    *,
    above_grant: bool = False,
    prior_count: int | None = None,
) -> bytes:
    """Describe a block of a subagent, in which nobody can answer.

    The main conversation gets the text as the result of the subagent. ``grant_helps``
    says that a grant for the context limit lets the subagent send the same request, and
    ``above_grant`` that there is one with a ``max`` that is too low for it.
    """
    risk = decision.risk
    message = (
        "TokenPakGuard blocked this request of a subagent before provider send. "
        "An answer in the subagent cannot approve it. "
    )
    if limit := _LIMITS.get(decision.reason):
        value = (decision.threshold_hit or "").partition(" ")[0].partition(">=")[2]
        message += f"It is above {limit.format(value)}. "
    if decision.reason == "projected_exceeds_tip_ceiling":
        message += (
            "It is above the 'max' limit of the directive in its prompt. Set a higher limit there,"
            " or give the subagent a smaller task."
        )
    elif decision.reason == "tip_dollar_limit_unavailable":
        message += (
            "The directive in its prompt has a limit in dollars, and this setup counts only"
            " tokens (accounting_basis: provider_tokens). Use max=Nk_tokens."
        )
    elif grant_helps:
        if above_grant:
            message += (
                "The main conversation has an approval, but the request is also above the 'max'"
                " limit of that approval. "
            )
        message += (
            "Raise the limit in the TokenPakGuard settings, give the subagent a smaller task, or"
            " write '[TPK: allow=15m]' in front of a message in the main conversation. Then let"
            " the subagent try again. The directive counts for subagents on the model of that"
            " conversation"
            + (", and it replaces the approval with the 'max' limit." if above_grant else ".")
        )
    else:
        message += (
            "Raise the limit in the TokenPakGuard settings, or give the subagent a smaller task."
        )
    payload = {
        "error": {
            "type": ERR_BLOCKED,
            "message": message,
            "reason": decision.reason,
            "threshold_hit": decision.threshold_hit,
            "projected_input_tokens": risk.projected_input_tokens if risk else None,
            "projected_output_tokens": risk.projected_output_tokens if risk else None,
            "projected_cost_usd": risk.projected_cost_usd if risk else None,
            "cache_hit_ratio": risk.cache_hit_ratio if risk else None,
            "model": risk.model if risk else None,
            "pending_id": None,
            "expires_at": None,
            "requires_approval": False,
            "approval_prompt": None,
            "retryable": False,
            "recovery_status": "operator_action_required",
        }
    }
    _describe_input(payload["error"], risk, prior_count, decision)
    _explain.describe(payload["error"], decision, _explain.BLOCKED, measured=prior_count)
    return _json_output.dumps(payload).encode()


def hard_block(decision: PreflightDecision, *, prior_count: int | None = None) -> bytes:
    """Hard-block — cannot be released by the user."""
    risk = decision.risk
    payload = {
        "error": {
            "type": ERR_HARD_BLOCKED,
            "message": (
                "TokenPakGuard hard-blocked this request. The projected "
                "cost or token count exceeds the immutable hard-block ceiling.\n"
                f"{_explain.hard_stop_help(decision)}"
            ),
            "reason": decision.reason,
            "threshold_hit": decision.threshold_hit,
            "projected_input_tokens": risk.projected_input_tokens if risk else None,
            "projected_output_tokens": risk.projected_output_tokens if risk else None,
            "projected_cost_usd": risk.projected_cost_usd if risk else None,
            "model": risk.model if risk else None,
            "retryable": False,
            "requires_approval": False,
            "recovery_status": "terminally_blocked",
        }
    }
    _describe_input(payload["error"], risk, prior_count, decision)
    _explain.describe(payload["error"], decision, _explain.HARD_STOP, measured=prior_count)
    return _json_output.dumps(payload).encode()


def block_store_unavailable(
    decision: PreflightDecision, *, prior_count: int | None = None, too_large: bool = False
) -> bytes:
    """Block response for when the policy decided BLOCK but the pending
    store could not persist the held request (guard state DB unwritable).

    The request is still blocked — a store failure must never downgrade a
    block into a forward — but reply-to-approve is unavailable because no
    pending row exists to replay. With ``too_large`` the store works, but it
    does not take a request of this size.
    """
    risk = decision.risk
    why = (
        "but could not persist it for later approval (the guard "
        "state store is unavailable). Reply-to-approve is not "
        "possible for this request. Repair the guard state store, then "
        "send the request again. '[TPK: allow=once]' needs the store too."
    )
    if too_large:
        found = _explain.enough(decision)
        why = (
            "and it is too large to keep for a later approval. A 'yes' cannot approve it. "
            "Make the request smaller, or "
            + (
                f"send it again with {found[0]}."
                if found
                else "put '[TPK: allow=once]' in front of it to send it once."
            )
        )
    payload = {
        "error": {
            "type": ERR_BLOCKED,
            "message": f"TokenPakGuard blocked this request before provider send, {why}",
            "reason": decision.reason,
            "threshold_hit": decision.threshold_hit,
            "projected_input_tokens": risk.projected_input_tokens if risk else None,
            "projected_output_tokens": risk.projected_output_tokens if risk else None,
            "projected_cost_usd": risk.projected_cost_usd if risk else None,
            "cache_hit_ratio": risk.cache_hit_ratio if risk else None,
            "model": risk.model if risk else None,
            "pending_id": None,
            "approval_prompt": None,
            "retryable": False,
            "recovery_status": "operator_action_required",
        }
    }
    _describe_input(payload["error"], risk, prior_count, decision)
    _explain.describe(payload["error"], decision, _explain.BLOCKED, measured=prior_count)
    return _json_output.dumps(payload).encode()


def block_session_identity_unavailable(
    decision: PreflightDecision, *, prior_count: int | None = None
) -> bytes:
    """Fail closed when an approvable block has no stable session key.

    Without a client session identifier, persisting a pending request would
    create a process-wide approval bucket.  The original request remains
    blocked and no pending row is written.
    """
    risk = decision.risk
    found = _explain.enough(decision)
    payload = {
        "error": {
            "type": ERR_BLOCKED,
            "message": (
                "TokenPakGuard blocked this request before provider send, "
                "but the client did not provide a stable session identity. "
                "Reply-to-approve cannot be scoped safely, so this request "
                "was not stored. Retry the original request with a session "
                + (
                    f"identifier, or send it with {found[0]}."
                    if found
                    else "identifier, or prepend '[TPK: allow=once]' to that request."
                )
            ),
            "reason": decision.reason,
            "threshold_hit": decision.threshold_hit,
            "projected_input_tokens": risk.projected_input_tokens if risk else None,
            "projected_output_tokens": risk.projected_output_tokens if risk else None,
            "projected_cost_usd": risk.projected_cost_usd if risk else None,
            "cache_hit_ratio": risk.cache_hit_ratio if risk else None,
            "model": risk.model if risk else None,
            "pending_id": None,
            "approval_prompt": None,
            "approval_prompt_available": False,
            "retryable": False,
            "recovery_status": "client_action_required",
        }
    }
    _describe_input(payload["error"], risk, prior_count, decision)
    _explain.describe(payload["error"], decision, _explain.BLOCKED, measured=prior_count)
    return _json_output.dumps(payload).encode()


def pending_waiting(pending: PendingRequest) -> bytes:
    """Subsequent request from a session that already has a pending block."""
    payload = {
        "error": {
            "type": ERR_PENDING_WAITING,
            "message": (
                "A previous request from this session is held by TokenPakGuard "
                "and waits for approval. Reply 'yes' to proceed, 'no' to "
                "cancel, or '[TPK: cancel]' to discard."
            ),
            "pending_id": pending.pending_id,
            "expires_at": pending.expires_at,
            "projected_cost_usd": pending.projected_cost_usd,
            "projected_tokens": pending.projected_tokens,
            "retryable": True,
            "recovery_status": "user_action_required",
        }
    }
    _explain.describe(payload["error"], None, _explain.APPROVAL, hold=pending)
    return _json_output.dumps(payload).encode()


def cancelled(pending: PendingRequest | None) -> bytes:
    """User said no — cancellation acknowledgment. ``None`` when nothing was held."""
    payload = {
        "spend_guard": {
            "type": ERR_CANCELLED,
            "message": (
                "TokenPakGuard cancelled the held request. Nothing was sent. "
                "Your next message is evaluated as usual."
                if pending
                else "TokenPakGuard holds no request here. Nothing was sent. "
                "Your next message is evaluated as usual."
            ),
            "pending_id": pending.pending_id if pending else None,
            "projected_cost_avoided_usd": pending.projected_cost_usd if pending else 0.0,
        }
    }
    return _json_output.dumps(payload).encode()


def reprompt(pending: PendingRequest, *, not_approved: bool = False) -> bytes:
    """Ambiguous reply — re-prompt user."""
    unread = "Could not parse approval intent.\n"
    if not_approved:
        unread = (
            "An approval at a refused tool call, or while the agent works, does not count. "
            "Send it as a message of its own.\n"
        )
    _, refusal = _set_since(pending)
    reply, other = reply_that_sends(pending)
    if other:
        replies = _own_limit_replies(reply, other)
    else:
        first = "Reply 'yes' to send the held request once."
        if not yes_sends(pending):
            first = f"{_no_yes(pending)}\nReply '{reply}' to send it once."
        replies = (
            f"{first}\nReply 'no' to cancel it.\n"
            "If you changed the question, cancel first and send it again."
        )
    payload = {
        "error": {
            "type": ERR_REPROMPT,
            "message": f"{unread}{replies}",
            "pending_id": pending.pending_id,
            "approval_prompt": "Proceed? Yes / No" if yes_sends(pending) else None,
            "retryable": True,
            "recovery_status": "user_action_required",
        }
    }
    _explain.describe(payload["error"], refusal, _explain.APPROVAL, hold=pending)
    return _json_output.dumps(payload).encode()


def _only_a_directive() -> bytes:
    """The user wrote only a directive, and no hold waits for it. It is no refusal."""
    message = (
        "Your message has only a TPK directive, and no request is held here. "
        "Nothing was sent for this message, and it approves nothing.\n"
        "Write your question. If it needs a directive, put the directive in front of it in the "
        "same message."
    )
    return _json_output.dumps({"spend_guard": {"type": ERR_REPROMPT, "message": message}}).encode()


def estimate_only(
    risk: RiskEstimate, *, prior_count: int | None = None, held: PendingRequest | None = None
) -> bytes:
    """[TPK: estimate=on] — return the risk estimate without forwarding.

    The estimate also stops a later "yes" to the open hold ``held``.
    """
    after = ""
    if held is not None:
        reply, other = reply_that_sends(held)
        after = f"\n{_no_yes(held)}\nReply '{reply}' to send it once."
        if other:
            after = (
                "\nThe held request will not be sent with the limit that you set.\n"
                f"{_own_limit_replies(reply, other)}"
            )
    payload = {
        "spend_guard": {
            "type": INFO_ESTIMATE,
            "message": (
                f"TokenPakGuard estimate: {risk.projected_input_tokens:,} input tokens, "
                f"${risk.projected_cost_usd:.4f} projected cost. Nothing was sent.{after}"
            ),
            "estimate": {k: v for k, v in asdict(risk).items() if not k.startswith("_")},
        }
    }
    _describe_input(payload["spend_guard"], risk, prior_count)
    _explain.describe_estimate(payload["spend_guard"], risk, prior_count)
    return _json_output.dumps(payload).encode()


def build_rolling_cap_block(
    breach: CapBreach, *, risk: RiskEstimate | None = None, prior_count: int | None = None
) -> bytes:
    """Build the JSON response body for a rolling-cap block.

    `breach` is a :class:`rolling_caps.CapBreach` dataclass instance.
    Returns the structured 402 body bytes; the caller wraps the HTTP
    status and headers.

    Attribution clarity: for **per_fleet** breaches, ``agent_id`` is the
    *triggering caller* (the request that tripped the cap), and ``used`` is the
    **fleet-wide aggregate** across all tagged callers in the window — NOT the
    triggering caller's own spend. The legacy ``(agent=X, used=$)`` wording was
    routinely misread as "caller X spent $" and cost diagnostic time. The
    message + body below are dimension-aware so an operator reads it correctly
    once: ``triggered_by`` always names the caller; ``fleet_used``/``fleet_cap``
    carry the aggregate for fleet-wide breaches. Legacy fields (``agent_id``,
    ``used``, ``cap``, ``projected_add``) are retained unchanged for backward
    compatibility.
    """
    is_fleet = str(breach.cap_dimension).startswith("per_fleet")
    is_unmeasurable = str(breach.cap_dimension) == "rolling_cap_unmeasurable"
    scope = "fleet" if is_fleet else "agent"
    if is_unmeasurable:
        attribution = (
            "rolling usage could not be measured: the usage database exists "
            "but is unreadable (locked, corrupt, or permission-denied). "
            "Blocking before provider send because caps cannot be verified."
        )
    elif is_fleet:
        attribution = (
            f"triggered_by={breach.agent_id} (this caller tripped the cap; it is "
            f"NOT necessarily the biggest spender). fleet_used={breach.used:.4g}, "
            f"fleet_cap={breach.cap:.4g}, would_add={breach.projected_add:.4g}, "
            f"window={breach.window_seconds}s. fleet_used is the SUM of all tagged "
            f"agents in the window, not {breach.agent_id} alone."
        )
    else:
        attribution = (
            f"agent={breach.agent_id} used={breach.used:.4g} of its own cap="
            f"{breach.cap:.4g} (this IS {breach.agent_id}'s rolling usage), "
            f"would_add={breach.projected_add:.4g}, window={breach.window_seconds}s."
        )
    if is_unmeasurable:
        message = (
            "TokenPakGuard blocked this request: rolling_cap_unmeasurable. "
            f"{attribution} "
            f"{LEDGER_ADVICE} "
            "Approval cannot override this block."
        )
    else:
        message = (
            f"TokenPakGuard rolling cap exceeded: {breach.cap_dimension} [{scope}]. "
            f"{attribution} "
            "Approval cannot override this cap. Wait for usage to age out "
            "of the rolling window or reduce the request."
        )
    payload = {
        "error": {
            "type": ERR_ROLLING_CAP_BLOCKED,
            "message": message,
            # --- attribution-clear fields ---
            "scope": scope,  # "fleet" | "agent"
            "triggered_by": breach.agent_id,  # the caller that tripped the cap
            "fleet_used": breach.used if is_fleet else None,
            "fleet_cap": breach.cap if is_fleet else None,
            "window_seconds": breach.window_seconds,
            # --- backward-compatible legacy fields (DO NOT remove) ---
            "cap_dimension": breach.cap_dimension,
            "agent_id": breach.agent_id,
            "used": breach.used,
            "cap": breach.cap,
            "projected_add": breach.projected_add,
            "retry_after_seconds": breach.retry_after_seconds,
            "bypass_directive": None,
            "requires_approval": False,
            "retryable": False,
        }
    }
    # Optional per-agent breakdown — included only when the breach carries it
    # (top-N by spend in the window). Full population is a separate slice.
    contributing = getattr(breach, "contributing_agents", None)
    if contributing:
        payload["error"]["contributing_agents"] = contributing
    _describe_input(payload["error"], risk, prior_count)
    return _json_output.dumps(payload, separators=(",", ":")).encode("utf-8")
