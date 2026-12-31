# SPDX-License-Identifier: Apache-2.0
"""Why a request got a warning, a pause or a stop, and whether something was sent.

The policy names the limit that it compared (:class:`Limit`). :func:`explanation` puts it with
the numbers of the estimate into one record for programs, and :func:`text` says the same in
plain words. What is not known is None in the record and "unknown" in the text, never 0.

Nothing here decides, counts or reads a request again, and a failure here changes no decision.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

from tokenpak import _json_output

from .contracts import _usd

__all__: list[str] = []

#: The field of an answer and of an audit row that has the record.
FIELD = "explanation"
_SEND_ID = "send_id"  # In the audit row of a warning.

WARNING = "warning"
APPROVAL = "approval_required"
HARD_STOP = "hard_stop"  # No approval releases the request, or none with the limit of a directive.
BLOCKED = "blocked"  # Nobody can answer here, or a check was not possible.
ESTIMATE = "estimate"

USER, BUILT_IN, DIRECTIVE, UNKNOWN = "user_setting", "built_in", "directive", "unknown"

#: The warning, for the client of the forwarded request.
HEADER = "X-TokenPak-Guard-Notice"

_LARGEST_SHOWN = 10**15
_ROLLING = "rolling_caps_"


@dataclass(frozen=True)
class Limit:
    """The limit that applied. ``compared`` is the number that reached it."""

    kind: str  # context_window_percent, tokens, cost, session_cost, directive, late_approval, …
    counts: str  # input_tokens, input_and_output_tokens, cache_read_tokens or cost_usd
    source: str  # user_setting, built_in, directive or unknown
    value: int | float | None
    compared: int | float | None = None
    setting: str | None = None
    scope: str = "request"  # or largest_request_of_batch, session, agent, all_agents
    leaves_out: str | None = None  # What a hard stop does not count: a part of uncertain size.
    already_used: int | float | None = None
    percent: int | float | None = None
    window_tokens: int | None = None
    window_seconds: int | None = None
    reserved_input_tokens: int | None = None  # Only of a durable reservation.
    reserved_output_tokens: int | None = None
    unreadable: str | None = None  # What the user wrote, when TokenPak cannot read it.

    def record(self) -> dict[str, Any]:
        """The fields for a program, with ``unreadable`` only when there is such a text."""
        found = asdict(self)
        return found if self.unreadable else {k: v for k, v in found.items() if k != "unreadable"}


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------


def _count(value: Any) -> int | None:
    """A number of tokens, or None. A bool, a fraction and a negative number are no count."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 0 else None


def _amount(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if value >= 0 else None


def _shown(count: int | None) -> str:
    if count is None:
        return "unknown"
    return f"{count:,}" if count < _LARGEST_SHOWN else f"more than {_LARGEST_SHOWN - 1:,}"


def _dollars(value: int | float | None) -> str:
    """An amount with all its decimals, at least two. The guard counts whole micro-dollars."""
    if value is None:
        return "unknown"
    if value >= _LARGEST_SHOWN:
        return f"more than ${_LARGEST_SHOWN - 1:,}"
    whole, _, rest = f"{Decimal(repr(value)):,.6f}".partition(".")
    return f"${whole}.{rest.rstrip('0').ljust(2, '0')}"


def _number(value: Any) -> str:
    """A percentage as the user wrote it."""
    return f"{value:g}" if isinstance(value, float) else str(value)


# ---------------------------------------------------------------------------
# The limit
# ---------------------------------------------------------------------------


def _source(cfg: Any, name: str) -> str:
    """Whether the user set this limit, also to the built-in value."""
    # A new object of settings would look for the home folder on the disk.
    if getattr(cfg, name) != cfg.__dataclass_fields__[name].default:
        return USER
    if cfg._set_names is not None:  # What the loader took from the file and the environment.
        return USER if name in cfg._set_names else BUILT_IN
    known = getattr(cfg, f"user_{name}", None) is not None or name in cfg.explicit_limits
    return USER if known else UNKNOWN


def of_setting(
    cfg: Any,
    name: str,
    compared: int | float,
    *,
    value: int | float | None = None,
    window: int | None = None,
    percent: int | float | None = None,
    batch: bool = False,
    left_out: str = "",
    used: int | float | None = None,
) -> Limit | None:
    """The limit of one setting. None if these settings do not show it.

    For a limit in dollars, *compared* and *used* are in micro-dollars.
    """
    try:
        # A hold above the built-in hard stop raises it, so the hold is what the user set.
        if (
            name == "hard_block_tokens"
            and _source(cfg, "block_tokens") == USER
            and cfg.hard_block_tokens == cfg.block_tokens
            and not cfg.user_hard_block_tokens
            and name not in cfg.explicit_limits
        ):
            name = "block_tokens"
        cost = name.endswith("_cost_usd")
        if name.endswith("_percent"):
            kind, counts, percent = "context_window_percent", "input_tokens", getattr(cfg, name)
        elif name == "session_block_cost_usd":
            kind, counts = "session_cost", "cost_usd"
        else:
            kind = "cost" if cost else "tokens"
            counts = "cost_usd" if cost else "input_and_output_tokens"
        scope = "largest_request_of_batch" if batch and not cost else "request"
        return Limit(
            kind=kind,
            counts=counts,
            source=_source(cfg, name),
            value=getattr(cfg, name) if value is None else value,
            compared=_usd(compared) if cost else compared,
            setting=name,
            scope="session" if kind == "session_cost" else scope,
            leaves_out=left_out or None,
            already_used=None if used is None else _usd(used),
            percent=percent,
            window_tokens=window if percent is not None else None,
        )
    except Exception:
        return None


def of_directive(
    tip: Any, tokens: int, cost: int | float, *, tokens_ok: bool, priced: bool
) -> Limit | None:
    """The ``max`` that the request exceeds, or that cannot be checked. *cost* in micro-dollars."""
    value: int | float | None = tip.max_tokens
    compared: int | float | None = tokens
    counts = "input_and_output_tokens"
    try:
        if tokens_ok:
            value, compared, counts = tip.max_cost_usd, _usd(cost) if priced else None, "cost_usd"
    except OverflowError:
        return None
    return Limit("directive", counts, DIRECTIVE, value, compared, setting="max")


def of_late_approval(earlier: int, window: int | None, now: int) -> Limit:
    """How large a request can be for an approval that comes after the end of its hold."""
    value = int(earlier + window * 0.1) if window else None
    return Limit("late_approval", "input_tokens", BUILT_IN, value, now, window_tokens=window)


def of_rolling_cap(
    breach: Any, cfg: Any = None, reserved: tuple[int, int] | None = None
) -> Limit | None:
    """The limit for the use in the last hours, of one agent or of all.

    *reserved* is what a durable reservation takes for the input and for the output.
    """
    dimension = str(getattr(breach, "cap_dimension", ""))
    scope, _, what = dimension.removeprefix("per_").partition("_")
    if scope not in ("agent", "fleet") or not what:
        return None
    name = f"per_{scope}_max_{what}"
    try:
        named = _ROLLING + name in cfg.explicit_fleet_caps
        source = USER if named else _source(cfg, _ROLLING + name)
    except AttributeError:
        source = UNKNOWN
    cost = what == "cost_usd"
    number = _amount if cost else _count
    used, added = number(breach.used), number(breach.projected_add)
    total = None if used is None or added is None else used + added
    return Limit(
        kind="rolling_cap",
        counts=what if cost or what.startswith("cache") else "input_and_output_tokens",
        source=source,
        value=number(breach.cap),
        compared=round(total, 6) if isinstance(total, float) else total,
        setting=f"rolling_caps.per_{scope}.max_{what}",
        scope="agent" if scope == "agent" else "all_agents",
        already_used=used,
        window_seconds=breach.window_seconds,
        reserved_input_tokens=_count(reserved[0]) if reserved else None,
        reserved_output_tokens=_count(reserved[1]) if reserved else None,
    )


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

_STATES = (WARNING, APPROVAL, HARD_STOP, BLOCKED, ESTIMATE)
_KINDS = (
    "context_window_percent",
    "tokens",
    "cost",
    "session_cost",
    "directive",
    "late_approval",
    "rolling_cap",
)
_COUNTED = ("input_tokens", "input_and_output_tokens", "cache_read_tokens", "cost_usd")
_SCOPES = ("request", "largest_request_of_batch", "session", "agent", "all_agents")
_COUNTS = (
    "last_measured_input_tokens",
    "estimated_input_tokens",
    "uncertain_input_tokens",
    "output_allowance_tokens",
    "projected_total_tokens",
)
_SENT = {
    "yes": "The request was sent.",
    "no": "Nothing was sent.",
    UNKNOWN: "It is unknown whether the request was sent.",
}


def _state(state: str, limit: Mapping[str, Any] | None) -> str:
    """The limit of a directive asks for nothing: with this limit, the request is not sent."""
    return HARD_STOP if state == APPROVAL and limit and limit["kind"] == "directive" else state


def explanation(
    risk: Any,
    state: str,
    *,
    limit: Limit | None = None,
    measured: int | None = None,
    sent: str = "no",
) -> dict[str, Any]:
    """The record for a program."""
    tokens = _count(getattr(risk, "projected_input_tokens", None))
    output = _count(getattr(risk, "projected_output_tokens", None))
    parts = [
        _count(getattr(risk, name, 0) if risk is not None else None)
        for name in ("unreadable_input_tokens", "encrypted_reasoning_tokens")
    ]
    uncertain = None if None in parts else sum(part or 0 for part in parts)
    if tokens is None or uncertain is None or uncertain > tokens:
        uncertain = None
    record = None
    if limit is not None:
        record = limit.record()
        for name in ("value", "compared", "already_used", "percent"):
            record[name] = _amount(record[name])
    return {
        "state": _state(state, record),
        "sent": sent,
        "last_measured_input_tokens": _count(measured),
        "estimated_input_tokens": tokens,
        "uncertain_input_tokens": uncertain,
        "output_allowance_tokens": output,
        "projected_total_tokens": None if tokens is None or output is None else tokens + output,
        "limit": record,
    }


def _one_of(value: Any, names: Iterable[str]) -> str | None:
    return value if isinstance(value, str) and value in names else None


def _checked_limit(found: Any) -> dict[str, Any] | None:
    """The limit of a stored record, or None when it does not say what the limit counts."""
    if not isinstance(found, dict):
        return None
    kind = _one_of(found.get("kind"), _KINDS)
    counts = _one_of(found.get("counts"), _COUNTED)
    if kind is None or counts is None:
        return None
    number = _amount if counts == "cost_usd" else _count
    setting, percent = found.get("setting"), _amount(found.get("percent"))
    compared, used = number(found.get("compared")), number(found.get("already_used"))
    if compared is not None and used is not None and used > compared:
        compared = used = None
    said = found.get("unreadable")
    return Limit(
        kind=kind,
        counts=counts,
        source=_one_of(found.get("source"), (USER, BUILT_IN, DIRECTIVE)) or UNKNOWN,
        value=number(found.get("value")),
        compared=compared,
        setting=setting
        if isinstance(setting, str) and re.fullmatch(r"[a-z_.]{1,80}", setting)
        else None,
        scope=_one_of(found.get("scope"), _SCOPES) or "request",
        leaves_out=_one_of(found.get("leaves_out"), ("uncertain_input", "allowance")),
        already_used=used,
        percent=percent if percent is not None and percent <= 100 else None,
        window_tokens=_count(found.get("window_tokens")),
        window_seconds=_count(found.get("window_seconds")),
        reserved_input_tokens=_count(found.get("reserved_input_tokens")),
        reserved_output_tokens=_count(found.get("reserved_output_tokens")),
        unreadable=said if isinstance(said, str) and re.fullmatch(r"[ -~]{1,40}", said) else None,
    ).record()


def _checked(found: Any) -> dict[str, Any] | None:
    """A stored record with None for each number that cannot be, or None if it is no record."""
    if not isinstance(found, dict) or not set(found) >= {"limit", "projected_total_tokens"}:
        return None
    state = _one_of(found.get("state"), _STATES)
    if state is None:
        return None
    numbers = {name: _count(found.get(name)) for name in _COUNTS}
    tokens, output = numbers["estimated_input_tokens"], numbers["output_allowance_tokens"]
    if tokens is not None and output is not None:
        if numbers["projected_total_tokens"] != tokens + output:
            numbers["projected_total_tokens"] = None
    uncertain = numbers["uncertain_input_tokens"]
    if uncertain is not None and (tokens is None or uncertain > tokens):
        numbers["uncertain_input_tokens"] = None
    return {
        "state": state,
        "sent": _one_of(found.get("sent"), _SENT) or UNKNOWN,
        **numbers,
        "limit": _checked_limit(found["limit"]),
    }


def _of_hold(pending: Any, state: str) -> dict[str, Any]:
    """The record that is stored with a hold, else what its row and its breakdown have."""
    record = explanation(None, state)
    try:
        stored = json.loads(pending.block_response)["error"]
        found = _checked(stored.get(FIELD))
        if found is not None:
            return {**found, "state": _state(state, found["limit"]), "sent": "no"}
        # An earlier version stored this hold.
        parts = stored["input_breakdown"]
        record["last_measured_input_tokens"] = _count(parts["prior_provider_input_tokens"])
        # A version that did not count encrypted reasoning says nothing about it.
        allowance = _count(parts["allowance_tokens"])
        encrypted = _count(parts["encrypted_reasoning_tokens"])
        if allowance is not None and encrypted is not None:
            record["uncertain_input_tokens"] = allowance + encrypted
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        pass  # The answer is gone, or it has no breakdown.
    total = _count(getattr(pending, "projected_tokens", None))
    tokens = _count(getattr(pending, "projected_input_tokens", None))
    record["projected_total_tokens"] = total
    if total is not None and tokens is not None and tokens <= total:
        record["estimated_input_tokens"] = tokens
        record["output_allowance_tokens"] = total - tokens
    uncertain = record["uncertain_input_tokens"]
    if uncertain is not None and uncertain > (record["estimated_input_tokens"] or 0):
        record["uncertain_input_tokens"] = None
    return record


HIGHER = "a higher limit"


def enough(decision: Any, hold: Any = None) -> tuple[str, str] | None:
    """What releases a request that the limit of a directive stops, else None: the kind of
    limit in words, and a ``max`` with a tenth more than the estimate."""
    try:
        record = (
            _of_hold(hold, APPROVAL)
            if decision is None
            else explanation(decision.risk, APPROVAL, limit=decision._limit)
        )
        limit = record["limit"]
        if limit["kind"] != "directive":
            return None
        cost = limit["compared"] if limit["counts"] == "cost_usd" else None
        if cost is not None:
            return HIGHER, f"max=${math.ceil(cost * 110) / 100:.2f}"
        other = HIGHER if limit["counts"] != "cost_usd" else "a limit in tokens"
        return other, f"max={math.ceil(record['projected_total_tokens'] * 1.1 / 1000)}k_tokens"
    except Exception:
        return None


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------


def _limit_name(limit: Mapping[str, Any]) -> str:
    """The limit as the subject of a sentence."""
    kind, value, setting = limit["kind"], limit["value"], limit["setting"]
    whose = {USER: "Your", BUILT_IN: "The built-in"}.get(limit["source"], "The")
    money = limit["counts"] == "cost_usd"
    size = _dollars(value) if money else f"{_shown(_count(value))}-token"
    level = "warning level" if str(setting).startswith("warn_") else "limit"
    named = f" ({setting})" if setting else ""
    if limit["percent"] is not None:
        what = "input tokens" if limit["counts"] == "input_tokens" else "tokens"
        return (
            f"{whose} {level} of {_number(limit['percent'])}% of the context window"
            f" ({_shown(_count(value))} {what})"
        )
    if kind == "directive":
        return f"The {size} limit of your directive"
    if kind == "rolling_cap":
        who = "one agent" if limit["scope"] == "agent" else "all agents"
        cached = " of cached input" if limit["counts"] == "cache_read_tokens" else ""
        seconds = _shown(_count(limit["window_seconds"]))
        return f"{whose} {size} limit{cached} for {who} in {seconds} seconds{named}"
    if kind == "session_cost":
        return f"{whose} {size} limit for one session{named}"
    return f"{whose} {size} {level}{' for one request' if money else ''}{named}"


_NOT_WITH_IT = " The request will not be sent with this limit."


def _limit_text(record: Mapping[str, Any]) -> str:
    """What the limit did, with the number that reached it where the sum does not show it."""
    limit, state = record["limit"], record["state"]
    if state == ESTIMATE:
        return ""
    if limit is None:
        return {
            WARNING: "The warning level that was reached is unknown.",
            APPROVAL: "This request requires approval. The limit that applied is unknown.",
        }.get(state, "The limit that applied is unknown.")
    value, compared, used = limit["value"], limit["compared"], limit["already_used"]
    if limit["kind"] == "late_approval":
        if value is None:
            return (
                "TokenPak does not know the context window of this model, so the late approval"
                " does not count."
            )
        return f"The late approval counts for up to {_shown(_count(value))} input tokens."
    name = _limit_name(limit)
    money = limit["counts"] == "cost_usd"
    if limit["kind"] == "directive" and money and compared is None:
        checked = f"{name} cannot be checked here."
        if said := limit.get("unreadable"):
            checked = f"TokenPak cannot read the limit '{said}' of your directive."
        return checked + (_NOT_WITH_IT if state == HARD_STOP else "")
    said = {
        WARNING: f"{name} is reached.",
        APPROVAL: f"{name} requires approval.",
        HARD_STOP: f"{name} stops this request.",
    }.get(state, f"{name} stopped this request.")
    if limit["kind"] == "directive" and state == HARD_STOP:
        said += _NOT_WITH_IT
    show = _dollars if money else lambda number: _shown(_count(number))
    what = "input" if limit["counts"] == "input_tokens" else "input and output"
    if compared is None:
        return said
    if limit["kind"] in ("rolling_cap", "session_cost"):
        return said + _added_text(record, show)
    if money:
        without = (
            " without the allowance for input of uncertain size" if limit["leaves_out"] else ""
        )
        said += f"\nThe estimated cost is {show(compared)}{without}."
    elif limit["scope"] == "largest_request_of_batch":
        without = " without their uncertain part" if limit["leaves_out"] else ""
        said += (
            f"\nThe largest request of this batch has {show(compared)} estimated {what}"
            f" tokens{without}."
        )
    elif limit["leaves_out"]:
        said += f"\nWithout the uncertain part, this limit counts {show(compared)} {what} tokens."
    return said


def _added_text(record: Mapping[str, Any], show: Callable[[Any], str]) -> str:
    """The sum of a limit that counts more than one request. Each total has one name."""
    limit, total = record["limit"], record["projected_total_tokens"]
    if limit["already_used"] is None:
        return ""
    added = limit["compared"] - limit["already_used"]
    before = f"\n{show(limit['already_used'])} already counted"
    after = f"= {show(limit['compared'])} tokens for this limit."
    reserved, output = limit["reserved_input_tokens"], limit["reserved_output_tokens"]
    full_window = reserved is not None and record["estimated_input_tokens"] not in (None, reserved)
    because = (
        "because accounting_basis is provider_tokens. This is the full context window of the model."
    )
    if limit["counts"] == "cache_read_tokens":
        if reserved is None:
            return f"{before} + {show(added)} cached input of this request {after}"
        if not full_window:
            because = "because nobody knows before the send how much of the input is cached."
        return (
            f"{before} + {show(added)} reserved {after}"
            f"\nTokenPak reserves up to {show(added)} tokens for cached input, {because}"
        )
    why = ""
    if full_window:
        why = f"\nTokenPak reserves {_shown(reserved)} tokens for the input, {because}"
    if output not in (None, record["output_allowance_tokens"]):
        why += f"\nTokenPak reserves {_shown(output)} tokens for the output."
    held = "for this request" if reserved is None else "reserved for this request"
    if limit["counts"] == "cost_usd":
        return f"{before} + {show(round(added, 6))} {held} = {show(limit['compared'])}.{why}"
    if added == total:
        return f"{before} + {show(added)} projected total {after}"
    if reserved is None and total is not None:
        more = "more" if added > total else "less"
        why = f"\nThis limit counts {more} for the request than its projected total."
    return f"{before} + {show(added)} {held} {after}{why}"


def _sum_text(record: Mapping[str, Any]) -> str:
    tokens, output = record["estimated_input_tokens"], record["output_allowance_tokens"]
    total = record["projected_total_tokens"]
    if tokens is None and output is None:
        if total is None:
            return "The estimated input and output are unknown."
        return f"{_shown(total)} projected total tokens."
    return (
        f"{_shown(tokens)} estimated input + {_shown(output)} estimated output"
        f" = {_shown(total)} projected total tokens."
    )


def text(record: Mapping[str, Any]) -> str:
    """The same facts in short lines."""
    measured, uncertain = record["last_measured_input_tokens"], record["uncertain_input_tokens"]
    unit = {None: "", 0: "", 1: " token"}
    said = [
        _sum_text(record),
        _limit_text(record),
        ""
        if record["state"] == ESTIMATE  # Its own text says it.
        else _SENT[record["sent"]],
        f"Last measured input: {_shown(measured)}{unit.get(measured, ' tokens')}."
        " Uncertain part of the input:"
        f" {_shown(uncertain) if uncertain != 0 else 'none'}{unit.get(uncertain, ' tokens')}.",
    ]
    return "\n".join(line for line in said if line)


def hard_stop_help(decision: Any) -> str:
    """What works after a hard stop. No approval does."""
    limit = getattr(decision, "_limit", None)
    batch = bool(getattr(getattr(decision, "risk", None), "_largest", ()))
    ways = ["make the request smaller"]
    if not batch:
        ways.append("start a new session")
    # Above its context window, the model itself refuses the request.
    if limit is None or limit.percent is None or limit.percent < 100:
        ways.append(_RAISE)
    return _help(ways)


_RAISE = "raise this limit in the TokenPakGuard settings"


def _help(ways: list[str]) -> str:
    said = " or ".join([", ".join(ways[:-1]), ways[-1]] if len(ways) > 1 else ways)
    return f"An approval cannot release it. To go on, {said}."


def reservation_help(
    breach: Any, for_input: int | float, *, limited: bool | None, smaller: bool
) -> str:
    """What works after a durable reservation that did not fit. Each way is enough alone.

    *for_input* is the part of the reservation without the output. *limited* says whether the
    request has an output limit, or None if another one changes nothing. *smaller* says
    whether a smaller request has a smaller reservation.
    """
    for_output, room = breach.projected_add - for_input, breach.cap - breach.used
    ways = []
    if breach.projected_add <= breach.cap:
        ways.append("wait until other requests end or older use leaves the time window")
    if limited is not None and for_output > 0 and for_input < room:
        ways.append(
            "set a lower output limit in the request"
            if limited
            else "set an output limit in the request (if its API has one)"
        )
    if smaller and for_output < room:
        ways.append("make the request smaller")
    return _help([*ways, _RAISE])


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------


def _add(answer: dict[str, Any], record: dict[str, Any]) -> None:
    """The record as a new field, and its text behind the first line of the message."""
    answer[FIELD] = record
    message = answer.get("message")
    if isinstance(message, str):
        first, *rest = message.split("\n", 1)
        answer["message"] = "\n".join([first, text(record), *rest])


def describe(
    answer: Any,
    decision: Any,
    state: str,
    *,
    measured: int | None = None,
    hold: Any = None,
) -> None:
    """Explain the answer to a decision. With *hold* its stored numbers count."""
    try:
        limit = getattr(decision, "_limit", None)
        risk = getattr(decision, "risk", None)
        record = explanation(risk, state, limit=limit, measured=measured)
        if hold is not None:
            newer = {} if limit is None else {name: record[name] for name in ("state", "limit")}
            record = {**_of_hold(hold, state), **newer}
        _add(answer, record)
    except Exception:
        pass  # The answer stays as it was. It is a refusal in any case.


def describe_estimate(answer: Any, risk: Any, measured: int | None) -> None:
    """Explain the answer to a question for the estimate."""
    try:
        _add(answer, explanation(risk, ESTIMATE, measured=measured))
    except Exception:
        pass


def describe_rolling_cap(
    raw: bytes,
    breach: Any,
    risk: Any,
    *,
    measured: int | None = None,
    cfg: Any = None,
    reserved: tuple[int, int] | None = None,
) -> bytes:
    """*raw*, the answer for a rolling cap, with the record and the text."""
    try:
        payload = json.loads(raw)
        limit = of_rolling_cap(breach, cfg, reserved)
        state = HARD_STOP if limit is not None else BLOCKED
        record = explanation(risk, state, limit=limit, measured=measured)
        _add(payload["error"], record)
        return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    except Exception:
        return raw


def with_explanation(raw: bytes, pending: Any) -> bytes:
    """*raw*, the stored answer of a hold. One of an earlier version gets the record now."""
    try:
        answer = json.loads(raw)
        error = answer["error"]
        if _checked(error.get(FIELD)) is not None:
            return raw
        record = _of_hold(pending, APPROVAL)
        if FIELD in error:
            error[FIELD] = record  # The text of the hold stays.
        else:
            _add(error, record)
        return _json_output.dumps(answer).encode()
    except Exception:
        return raw


def without_numbers(state: str = BLOCKED, sent: str = "no") -> dict[str, Any]:
    """The record of an answer that has no estimate, such as a check that failed."""
    return explanation(None, state, sent=sent)


def facts_of_hold(pending: Any) -> dict[str, Any]:
    """The record for an answer about a held request that this message cannot send."""
    try:
        return _of_hold(pending, BLOCKED)
    except Exception:
        return without_numbers()


def remember_measured(decision: Any, measured: int | None) -> None:
    """Keep the last measured input for an answer that is written later."""
    try:
        decision._measured = measured
    except AttributeError:
        pass


def of_decision(decision: Any, sent: str) -> dict[str, Any] | None:
    """The record of a verdict for the audit row, or None if it says nothing."""
    try:
        state = {
            "warn": WARNING,
            "hard_block": HARD_STOP,
            "block": APPROVAL if decision.requires_approval else HARD_STOP,
        }[decision.decision]
        measured = getattr(decision, "_measured", None)
        limit = getattr(decision, "_limit", None)
        return explanation(decision.risk, state, limit=limit, measured=measured, sent=sent)
    except Exception:
        return None  # Another kind of verdict, such as one of a replaced evaluator.


def as_answered(raw: Any, **fields: Any) -> dict[str, Any]:
    """The extra fields of the audit row of a refusal: the row says the same as its answer."""
    try:
        record = json.loads(raw)["error"][FIELD]
    except Exception:
        return fields
    return {**fields, FIELD: record}


def for_warning(decision: Any, send_id: str) -> dict[str, Any]:
    """The extra fields of the audit row of a warning. The row comes before the send.

    *send_id* is the name that TokenPak itself gave to this one request in its durable
    records, or empty without them. The ID of the client is no evidence: it can come twice.
    """
    fields = {_SEND_ID: send_id} if send_id else {}
    record = of_decision(decision, UNKNOWN)
    return {**fields, FIELD: record} if record is not None else fields


def warning_headers(decision: Any) -> dict[str, str]:
    """The header with a warning, for the answer of the provider to the request."""
    if getattr(decision, "decision", None) != "warn":
        return {}
    record = of_decision(decision, "yes")
    if record is None:
        return {}
    try:
        value = json.dumps(record, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return {}  # Python writes no number of more than 4,300 digits.
    return {HEADER: value}


# ---------------------------------------------------------------------------
# The audit rows, for a display
# ---------------------------------------------------------------------------


def _answered(raw: Any) -> bool:
    """Whether the record of a request has a complete answer of the provider."""
    try:
        return json.loads(raw)["response_complete"] is True
    except (KeyError, TypeError, ValueError, RecursionError):
        return False


def _sent_states(conn: sqlite3.Connection, names: Iterable[str]) -> dict[str, str]:
    """What the durable record of each request says about its send. Reads only."""
    wanted = sorted({name for name in names if name})
    if not wanted:
        return {}
    try:
        rows = conn.execute(
            "SELECT coverage_id, state, workload_json "  # nosec B608 - only placeholders
            "FROM budget_guard_coverage "
            f"WHERE coverage_id IN ({','.join('?' * len(wanted))})",
            wanted,
        ).fetchall()
    except sqlite3.Error:
        return {}  # No durable reservations.
    found = {}
    for name, state, answer in rows:
        # A request without its usage or a complete answer can have failed on its way.
        if state == "recorded" or _answered(answer):
            found[name] = "yes"
        elif state == "unsent":
            found[name] = "no"
    return found


#: What a reader of a row cannot do. The answer to the client says it in its own words.
_ROW_END = {
    BLOCKED: "\nA reply cannot approve this request.",
    HARD_STOP: "\nNo approval releases this request.",
}


def shown_events(
    conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Audit rows with the record and its text. The ``extra_json`` of a row is not shown.

    A damaged row, or one of another version, keeps its other fields and drops no other row.
    """
    events: list[dict[str, Any]] = []
    names: list[str] = []
    for row in rows:
        event, name = dict(row), None
        try:
            extra = json.loads(event.pop("extra_json", "") or "{}")
            event[FIELD], name = _checked(extra.get(FIELD)), extra.get(_SEND_ID)
        except Exception:
            event[FIELD] = None
        event["text"] = None
        # The form of ``ReservationStore.begin_request``.
        own = re.fullmatch(r"tpc_[0-9a-f]{32}", name) if isinstance(name, str) else None
        names.append(own.group() if own else "")
        events.append(event)
    waiting = [
        (event[FIELD], name)
        for event, name in zip(events, names, strict=True)
        if event[FIELD] is not None and event[FIELD]["sent"] == UNKNOWN
    ]
    states = _sent_states(conn, [name for _record, name in waiting])
    for record, name in waiting:
        record["sent"] = states.get(name, UNKNOWN)
    for event in events:
        try:
            if (record := event[FIELD]) is not None:
                said = text(record)
                # A stop by the limit of a directive has its end already.
                end = "" if _NOT_WITH_IT in said else _ROW_END.get(record["state"], "")
                event["text"] = said + end
        except Exception:
            event[FIELD] = None
    return events
