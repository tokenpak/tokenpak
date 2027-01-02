# SPDX-License-Identifier: Apache-2.0
"""Where a held request was going, and whether an approval goes to the same place.

An approval sends the stored body of the held request. Its price was
calculated for one destination, so the same body must not go to another one:
some providers name the model in the URL, not in the body.
"""

from __future__ import annotations

import json
import os.path
import re
import time
from collections.abc import Callable, Mapping, MutableMapping
from contextlib import suppress
from dataclasses import replace
from importlib import import_module
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlsplit

from tokenpak.proxy.circuit_breaker import provider_from_url
from tokenpak.proxy.tokenpak_guard import _explain
from tokenpak.proxy.tokenpak_guard.block_response import reply_to_continue_here
from tokenpak.proxy.tokenpak_guard.contracts import GuardOutcome, PendingRequest
from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective as _TIPDirective
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, peek_hold
from tokenpak.proxy.url_credentials import (
    CREDENTIAL_HEADERS,
    credential_kinds,
    without_credentials,
)

if TYPE_CHECKING:
    from tokenpak.proxy._handoff_transfer import TransferPreview
    from tokenpak.proxy.reroute import RerouteConfig, RerouteDecision

_Result = TypeVar("_Result")

#: Above this size only the command for a preview is shown. The forecast and the check of a
#: handoff read the whole request, and one step of them cannot be stopped halfway.
_MAX_AUTOMATIC_PREVIEW_BYTES = 2 * 1024 * 1024
#: The time for both. After it the answer has only the command for a preview, too.
_RECOMMENDATION_SECONDS = 0.25
#: The choice of the task reads the typed text many times and does not look at the time, so
#: more characters than this get no recommendation. Tool results and client text do not count.
_MAX_TYPED_CHARS = 100_000
#: What the first one loads. That happens once in a process, so it takes no time from it.
_RECOMMENDATION_MODULES = (
    "tokenpak.models",
    "tokenpak.proxy._handoff_seed",
    "tokenpak.proxy.forecast_endpoint",
    "tokenpak.security",
    "tokenpak.protocol.pak",
)


def describe(sent_url: str, target_url: str, headers: Mapping[str, str]) -> str:
    """What to store with a hold: the address, and the name and kind of each credential.

    The address is the one that the client sent and the one that the router made
    of it, without credentials. Only the provider knows whether another spelling
    is the same place.
    """
    addresses = [without_credentials(url) for url in (sent_url, target_url)]
    return json.dumps([*addresses, credential_kinds(headers, target_url)])


def keep_held_credentials(headers: MutableMapping[str, str], held: PendingRequest) -> None:
    """Remove each credential header of an approval that the held request did not have."""
    names = json.loads(held.held_route)[2]
    for name in CREDENTIAL_HEADERS.difference(names):
        if name in headers:
            del headers[name]


def _remember_skip(route: str, tip: _TIPDirective | None) -> None:
    """Bind the original explicit reroute choice to this one held request.

    Only the host sets HELD_ROUTE. Older readers use just the address and
    credential fields. The optional last element never goes on the wire.
    """
    if tip is not None and tip.reroute_skip and not tip.limit_only:
        from tokenpak.proxy.tokenpak_guard.pending import HELD_ROUTE

        HELD_ROUTE.set(json.dumps([*json.loads(route), "reroute=skip"]))


def _forget_spent_skip() -> None:
    """Drop just the provisional skip when the final model finds a used approval."""
    from tokenpak.proxy.tokenpak_guard.pending import HELD_ROUTE

    route = json.loads(HELD_ROUTE.get() or "[]")
    if route[3:] == ["reroute=skip"]:
        HELD_ROUTE.set(json.dumps(route[:3]))


def _forecast(held: PendingRequest, payload: Any, cfg: RerouteConfig) -> RerouteDecision | None:
    """Compare the held request with a fresh session. Writes and sends nothing."""
    from tokenpak.proxy.reroute import evaluate_reroute

    if not isinstance(payload, dict) or not (
        isinstance(payload.get("messages"), list) or isinstance(payload.get("input"), (list, str))
    ):
        return None
    # Importing MONITOR_DB resolves a path on disk. Only the forecast
    # needs it; if the path cannot be resolved, fall back to a
    # history-free forecast (db_path=None) so enforce still gives the
    # normal pause with its way out and advise stays optional.
    db_path: str | None = None
    with suppress(Exception):
        from tokenpak.proxy.config import MONITOR_DB

        db_path = MONITOR_DB

    return evaluate_reroute(
        {**payload, "model": held.model},
        db_path=db_path,
        session_id=held.session_id,
        config=cfg,
        include_handoff=False,
        live_request=True,
    )


def _replay_pause(
    held: PendingRequest,
    body: bytes,
    tip: _TIPDirective | None,
    advice: dict[str, str],
    mandatory: Callable[[], GuardOutcome | None],
) -> GuardOutcome | None:
    """Recheck the current reroute policy on held bytes, before consuming the hold."""
    from tokenpak.core import shared_json
    from tokenpak.proxy.reroute import (
        build_reroute_block_response,
        checked_decision,
        load_reroute_config,
    )

    if tip is not None and tip.estimate_only:
        return None
    cfg = load_reroute_config()
    if not cfg.enabled or cfg.mode not in ("advise", "enforce"):
        return None

    # Check the actual held body before the evaluator consumes any approval.
    # A new forecast for a cheaper final model can remove the recommendation
    # without removing the mandatory limit.
    if cfg.mode == "enforce":
        refusal = mandatory()
        if refusal is not None:
            return refusal
    if json.loads(held.held_route or "[]")[3:] == ["reroute=skip"] or (
        tip is not None and tip.reroute_skip and tip.allow_scope == "once"
    ):
        return None

    # Above a limit of the user no approval sends the held request.
    reply = reply_to_continue_here(held)
    directive = reply.removesuffix(" continue") or None
    choices = "Reply 'no' to cancel."
    if reply:
        choices = f"Reply '{reply}' to continue here once, or 'no' to cancel."

    def forecast():
        return _forecast(held, shared_json.read(body, "replace"), cfg)

    if cfg.mode == "advise":
        # Advice is optional. Attach it only if the evaluator actually selects
        # this hold. An unavailable advisory forecast cannot block a send.
        with suppress(Exception):
            decision = forecast()
            if decision is not None:
                advice.update({**decision.response_headers(), "X-TokenPak-Reroute-Mode": "advise"})
        return None

    try:
        decision = forecast()
    except Exception:
        advice.update({"X-TokenPak-Reroute-Mode": "enforce"})
        error = {
            "type": "tokenpak_reroute_unavailable",
            "reason": "reroute_forecast_unavailable",
            "message": (
                "Session Reroute could not forecast the held request in enforce mode. "
                "TokenPakGuard still holds the original request. Nothing was sent. "
                f"{choices}"
            ),
            "pending_id": held.pending_id,
            "bypass_directive": directive,
            "retryable": True,
        }
        return GuardOutcome(
            kind="block",
            response_body=json.dumps({"error": error}).encode(),
            http_status=402,
            pending_id=held.pending_id,
        )
    if decision is None or decision.action != "reroute":
        return None
    # The forecast skipped handoff creation. Check the held conversation
    # before returning any of its file names in the pause.
    decision = checked_decision(
        decision, shared_json.read(body, "replace"), build=False, live_request=True
    )
    advice.update({**decision.response_headers(), "X-TokenPak-Reroute-Mode": "enforce"})
    # A held request needs both choices. The ordinary reroute message suggests
    # either directive alone, which cannot resolve both gates here.
    response = json.loads(build_reroute_block_response(decision))
    response["error"].update(
        pending_id=held.pending_id,
        message=(
            "Session Reroute recommends a fresh session. TokenPakGuard still holds "
            f"the original request. Nothing was sent. {choices}"
        ),
        bypass_directive=directive,
    )
    return GuardOutcome(
        kind="block",
        response_body=json.dumps(response).encode(),
        http_status=402,
        pending_id=held.pending_id,
    )


def _with_handoff(outcome: GuardOutcome) -> GuardOutcome:
    """*outcome* with the choices for its open hold: send once, cancel, or a new session.

    Only a handoff preference that somebody wrote adds them. Sends nothing, changes no hold
    and repeats no text of the request. After any failure the answer stays as it was.
    """
    if outcome.kind not in ("block", "reprompt") or not outcome.pending_id:
        return outcome
    try:
        from tokenpak.proxy.reroute import load_reroute_config

        cfg = load_reroute_config()
        if cfg.handoff.effective not in ("advise", "confirm"):
            return outcome
        payload = json.loads(outcome.response_body or b"{}")
        if not _add_choices(payload["error"], outcome.pending_id, cfg):
            return outcome
        return replace(outcome, response_body=json.dumps(payload).encode())
    except Exception:
        return outcome


def _transfer_places(cfg: RerouteConfig) -> tuple[str, str]:
    """The database of the holds and the folder of the handoffs of this proxy, both absolute.

    A command names them, because another terminal can have another folder, home or variable.
    """
    from tokenpak.core._guard_path import _expand_guard_path
    from tokenpak.proxy._handoff_transfer import _transfer_folder
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    folder = os.path.abspath(_transfer_folder(cfg))
    return str(_expand_guard_path(load_config().audit_db_path)), folder


def _in_time(work: Callable[[], _Result]) -> tuple[_Result | None, bool]:
    """The result of *work*, or ``None`` and ``True`` if it stopped at its time limit."""
    from tokenpak.proxy.reroute import _TIME_LIMIT, _OutOfTime, _TimeLimit
    from tokenpak.proxy.token_cache import encoder_without_network

    for name in _RECOMMENDATION_MODULES:
        import_module(name)
    encoder = encoder_without_network()
    limit = _TimeLimit(_RECOMMENDATION_SECONDS, encoder)
    before = _TIME_LIMIT.set(limit)
    try:
        return work(), False
    except Exception as exc:
        # The preview can replace the signal of the limit with an error of its own.
        if not (limit.reached or isinstance(exc, _OutOfTime)):
            raise
        return None, True
    finally:
        _TIME_LIMIT.reset(before)


def _typed_chars(body: Any) -> int:
    """How much text of the user the choice of the task has to read."""
    from tokenpak.proxy._handoff_seed import _blocks, _text_of, _without_client_text
    from tokenpak.proxy._request_text import request_messages

    if not isinstance(body, dict):
        return 0
    return sum(
        len(_without_client_text(_text_of(block, "text", "input_text")))
        for message in request_messages(body)
        if isinstance(message, dict) and message.get("role") == "user"
        for block in _blocks(message.get("content"))
    )


def _add_choices(error: dict[str, Any], hold_id: str, cfg: RerouteConfig) -> bool:
    from tokenpak.proxy._handoff_transfer import preview_held_transfer, transfer_command
    from tokenpak.proxy.reroute import _check_time, _OutOfTime, request_messages
    from tokenpak.proxy.tokenpak_guard._gemini import handoff_view
    from tokenpak.proxy.tokenpak_guard.orchestrator import _unnamed_reply

    # Only the question of a hold has one of these. A pause of Session Reroute, or a reply that
    # is for no hold, does not. Above a limit of the user the hold is still open.
    asks = error.get("requires_approval") or error.get("approval_prompt")
    state = (error.get(_explain.FIELD) or {}).get("state")
    if not asks and state not in (_explain.APPROVAL, _explain.HARD_STOP):
        return False
    store, folder = _transfer_places(cfg)
    found = peek_hold(store, hold_id)  # Without a database this fails, and the answer stays.
    if found is None or found[0].status != "pending" or found[0].expires_at <= time.time():
        return False
    held = found[0]
    # The guard refuses each reply to it while a hold of a named thread is open.
    if _unnamed_reply(PendingStore(store), held.session_id, held.raw_request_headers):
        return False

    target = ("--hold-id", hold_id), ("--destination", "new-session")
    places = ("--db", store), ("--transfer-dir", folder)
    look = transfer_command(*target, *places)
    handoff: dict[str, Any] = {**cfg.handoff.to_dict(), "recommended": False}
    fresh = {"id": "reroute", "label": "Continue in a new session", "preview_command": look}
    # Each command has a line of its own, so that a person can copy it.
    text = f"\nTo continue in a new session instead, look at the handoff in a terminal:\n{look}"

    skipped = json.loads(held.held_route or "[]")[3:] == ["reroute=skip"]
    small = len(held.raw_request_blob) <= _MAX_AUTOMATIC_PREVIEW_BYTES
    if cfg.handoff.effective == "confirm" and small and not skipped:

        def recommend() -> tuple[RerouteDecision, TransferPreview, int] | None:
            body = handoff_view(json.loads(held.raw_request_blob))
            if _typed_chars(body) > _MAX_TYPED_CHARS:
                raise _OutOfTime
            decision = _forecast(held, body, cfg)
            if decision is None or decision.action != "reroute":
                return None
            _check_time()
            preview = preview_held_transfer(hold_id, destination="new-session", audit_db_path=store)
            count = len(request_messages(body))
            _check_time()  # The last step can take longer than the time that was left.
            return decision, preview, count

        found_in_time, late = _in_time(recommend)
        if late:
            text += "\n(No recommendation: the forecast for this request takes too long.)"
        if found_in_time is not None:
            decision, preview, count = found_in_time
            size = len(preview.seed_prompt)
            handoff |= {
                "recommended": True,
                "has_task": preview.has_task,
                "messages": count,
                "characters": size,
                "savings_usd": round(decision.savings_usd, 6),
            }
            listed = len(preview.pak["reroute_metadata"]["candidates"])
            content = "has no task"
            if preview.has_task:
                content = f"lists {listed} request{'s' * (listed != 1)} to choose from"
            text = (
                "\nSession Reroute recommends a new session (estimated saving"
                f" ${decision.savings_usd:.2f} over {decision.horizon_turns} turns). The handoff"
                f" {content}, {size:,} characters from"
                f" {count:,} messages. Look at it in a terminal:\n{look}"
            )
            if preview.has_task:
                digest = ("--confirmation-digest", preview.binding.confirmation_digest)
                fresh["command"] = transfer_command(*target, digest, *places) + " --confirm"
                text += f"\nStart fresh, which closes this hold:\n{fresh['command']}"
    if cfg.handoff.configured == "auto" or not cfg.handoff.valid:
        text += f"\n(Handoff preference: {cfg.handoff.reason}.)"
    if text.endswith((look, fresh.get("command", look))):
        # Codex writes ", url: ..." right behind the text. Behind a command, it breaks a copy.
        text += "\nNothing is sent before you choose."

    if not any(word in error["message"] for word in ("'no'", "yes or no")):
        text = "\nReply 'no' to cancel." + text
    # The guard decided what sends the hold, and its text offers that reply. This is the same one.
    offered = re.search(r"^Reply '(.+?)' to send ", error["message"], re.MULTILINE)
    reply = offered[1] if offered else "yes" if asks else ""
    send = {"id": "continue_once", "label": "Send this request once", "reply": reply}
    cancel = {"id": "cancel", "label": "Cancel this request", "reply": "no"}
    error["actions"] = [send, cancel, fresh] if reply else [cancel, fresh]
    error["handoff"] = handoff
    error["message"] += text
    return True


def _place(destination: str) -> str:
    """The provider and host. A path can name a project or a private endpoint."""
    host = urlsplit(destination).hostname or "an unknown host"
    provider = provider_from_url(destination)
    return host if provider in (host, "unknown") else f"{provider} ({host})"


def refuse_other_route(held: PendingRequest, route: str, audit_db_path: str) -> GuardOutcome | None:
    """Refuse a replay that would not go where the held request was going.

    A hold of an earlier version has no route and is never sent. It is dropped,
    so that the original request can get a new hold.
    """
    stored, current = json.loads(held.held_route or "[]"), json.loads(route)
    if stored and stored[:2] == current[:2] and stored[2].items() <= current[2].items():
        return None
    waits = "The held request still waits and no approval was used."
    if not stored:
        reason = "The request was held by an earlier version of TokenPak."
        waits = "It could not be dropped now, and no approval was used."
        remedy = "Approve it again to drop it. After that, send the original request again."
        with suppress(Exception):
            PendingStore(audit_db_path).retire(held.pending_id)
            waits = "It was dropped and no approval was used."
            remedy = "Send the original request again to get a new hold and approve that one."
    elif stored[:2] != current[:2]:
        there, here = _place(stored[1]), _place(current[1])
        reason = (
            f"The held request goes to another endpoint of {there} than this approval."
            if there == here
            else f"The held request goes to {there}, but this approval goes to {here}."
        )
        remedy = (
            "Approve it with the same model, provider and endpoint as the held request, "
            "or send [TPK: cancel] to drop it."
        )
    else:
        reason = "This approval does not have the same credentials as the held request."
        remedy = (
            "Approve it with the same credential headers and the same kind of credential, "
            "or send [TPK: cancel] to drop it."
        )
    error = {
        "type": "tokenpak_guard_replay_route_mismatch",
        "message": f"TokenPakGuard sent nothing. {reason} {waits} {remedy}",
        "pending_id": held.pending_id,
        "retryable": False,
        _explain.FIELD: _explain.facts_of_hold(held),
    }
    return GuardOutcome(
        kind="block",
        response_body=json.dumps({"error": error}).encode("utf-8"),
        http_status=402,
        pending_id=held.pending_id,
    )


# The names that a release has. Other helpers of the guard stay out of the public API.
__all__ = [
    "CREDENTIAL_HEADERS",
    "GuardOutcome",
    "PendingRequest",
    "PendingStore",
    "credential_kinds",
    "describe",
    "keep_held_credentials",
    "provider_from_url",
    "refuse_other_route",
    "without_credentials",
]
