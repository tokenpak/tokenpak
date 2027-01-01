# SPDX-License-Identifier: Apache-2.0
"""TokenPak Control-Plane SDK Client (sync & async).

Provides first-class Python access to the local TokenPak proxy control plane:
  - ``POST /v1/messages/forecast``           (calibrated spend & time bands)
  - ``POST /v1/messages/reroute``            (continue-vs-cold-start + TPK Handoff Pak)
  - ``POST /v1/messages/session-economics``  (deterministic session runway)
  - ``POST /v1/messages/count_tokens``       (local token count)
  - ``GET  /v1/cache-audit``                 (prompt-cache hit rate & invalidation forensics)
  - ``GET  /v1/paks/handoffs``               (saved TPK-1.x Handoff Paks)
  - ``GET  /health``, ``/status``, ``/stats``, ``/savings``

Also provides:
  - Typed HTTP 402 control-plane exceptions (``SpendGuardBlockedError``,
    ``SessionRerouteError``) subclassing ``TokenPakAdapterError``.
  - ``tpk_directive(...)`` & ``prepend_tpk_directive(...)`` helpers for
    inline directives. ``tip_directive`` & ``prepend_tip_directive`` are their
    earlier names.
  - ``parse_reroute_headers(...)`` to read ``X-TokenPak-Reroute*`` headers.
"""

from __future__ import annotations

import math
import os
import re
import warnings
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence, TypedDict, Unpack

import httpx
from packaging.version import Version as _Version

from tokenpak.protocol.control_plane_contract import (
    _ERROR_TYPES as _KNOWN_CONTROL_PLANE_ERROR_TYPES,
)
from tokenpak.protocol.control_plane_contract import _HARD_STOPS
from tokenpak.sdk.base import (
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
)

DEFAULT_PROXY_URL = "http://127.0.0.1:8766"
_FIRST_WITH_TPK = _Version("1.38.0")  # The first proxy that reads ``[TPK: ...]``.


# ---------------------------------------------------------------------------
# Typed TPK Control-Plane Exceptions (HTTP 402)
# ---------------------------------------------------------------------------


class SpendGuardBlockedError(TokenPakAdapterError):
    """Raised when TokenPakGuard pauses or hard-blocks a request (HTTP 402).

    With HTTP 503 the guard could not check the request, for example because it is busy.

    ``retryable`` says whether the same request can still pass: after an answer of the
    user (``approval_prompt``), or when it is sent again later. It does not allow a
    program to send it again by itself after HTTP 402. If it is false, the same
    submission cannot simply be repeated: the message names what must change first. A
    request that is still held can be answered on its own route (model, provider and
    endpoint). ``is_hard_stop`` is then true.

    ``tokenpak_spend_guard_reservation_blocked`` is retryable without an answer: other
    requests that still run hold a part of the cap. The seconds to wait are in
    ``raw["error"]["retry_after_seconds"]``. When the recorded usage alone reaches the
    cap, the type is ``tokenpak_spend_guard_rolling_cap_blocked``, a hard stop.
    """

    def __init__(
        self,
        message: str,
        *,
        error_type: str = "tokenpak_spend_guard_blocked",
        reason: str = "",
        threshold_hit: Optional[str] = None,
        projected_input_tokens: Optional[int] = None,
        projected_output_tokens: Optional[int] = None,
        projected_cost_usd: Optional[float] = None,
        pending_id: Optional[str] = None,
        approval_prompt: Optional[str] = None,
        retryable: bool = True,
        raw: Any = None,
    ) -> None:
        super().__init__(message, status_code=402, raw=raw)
        self.error_type = error_type
        self.reason = reason
        self.threshold_hit = threshold_hit
        self.projected_input_tokens = projected_input_tokens
        self.projected_output_tokens = projected_output_tokens
        self.projected_cost_usd = projected_cost_usd
        self.pending_id = pending_id
        self.approval_prompt = approval_prompt
        self.retryable = retryable

    @property
    def is_hard_stop(self) -> bool:
        return self.error_type == "tokenpak_spend_guard_hard_blocked" or not self.retryable


class SessionRerouteError(TokenPakAdapterError):
    """Raised when Session Reroute (``enforce`` mode) recommends cold-starting (HTTP 402).

    An empty ``bypass_directive`` says that no directive skips this pause, as in a sub-agent.
    ``retryable`` is then false, and the message names what works instead. The proxy sends
    null for the directive, and ``raw`` keeps that.
    """

    def __init__(
        self,
        message: str,
        *,
        action: str = "reroute",
        cache_state: str = "unknown",
        continue_horizon_usd: float = 0.0,
        cold_start_horizon_usd: float = 0.0,
        savings_usd: float = 0.0,
        savings_pct: float = 0.0,
        break_even_turns: Optional[int] = None,
        tokens_shed: int = 0,
        topic_drift: Optional[dict[str, Any]] = None,
        reasons: Sequence[str] = (),
        handoff_pak_path: Optional[str] = None,
        seed_prompt: Optional[str] = None,
        bypass_directive: str = "[TPK: reroute=skip]",
        raw: Any = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message, status_code=402, raw=raw)
        self.error_type = "tokenpak_reroute_recommended"
        self.action = action
        self.cache_state = cache_state
        self.continue_horizon_usd = continue_horizon_usd
        self.cold_start_horizon_usd = cold_start_horizon_usd
        self.savings_usd = savings_usd
        self.savings_pct = savings_pct
        self.break_even_turns = break_even_turns
        self.tokens_shed = tokens_shed
        self.topic_drift = topic_drift or {}
        self.reasons = tuple(reasons)
        self.handoff_pak_path = handoff_pak_path
        self.seed_prompt = seed_prompt
        self.bypass_directive = bypass_directive
        self.retryable = retryable


_CONTRACT_VERSION_RE = re.compile(r"^(\d{1,9})\.(\d{1,9})$", re.ASCII)
_SUPPORTED_CONTROL_PLANE_MAJORS: dict[int, int] = {1: 1, 2: 0}
_KNOWN_CONTROL_PLANE_ACTION_IDS: frozenset[str] = frozenset(
    {
        "continue_once",
        "continue_here_once",
        "continue_15m",
        "continue_session",
        "cancel",
        "reroute",
        "estimate",
        "skip_reroute",
    }
)


def _safe_text(value: Any, *, default: str = "", max_len: int | None = None) -> str:
    """Safely render *value* as text without triggering int-to-str digit limits."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        if max_len is not None and len(value) > max_len:
            return value[:max_len] + "..."
        return value
    return f"<{type(value).__name__}>"


def _safe_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return _safe_text(value)


def _safe_float(value: Any, *, default: Optional[float] = 0.0) -> Optional[float]:
    """Parse a finite float or raise ValueError on malformed/overflowing values."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("boolean is not a numeric field")
    if isinstance(value, str) and len(value) > 64:
        raise ValueError("numeric string exceeds bound")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid float field") from exc
    if not math.isfinite(parsed):
        raise ValueError("non-finite float field")
    return parsed


def _safe_int(value: Any, *, default: Optional[int] = 0) -> Optional[int]:
    """Parse a bounded integer or raise ValueError on malformed/overflowing values."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer field")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError("non-integer float field")
        value = int(value)
    elif isinstance(value, str):
        if len(value) > 32:
            raise ValueError("integer string exceeds bound")
        try:
            value = int(value)
        except ValueError as exc:
            raise ValueError("invalid integer field") from exc
    elif not isinstance(value, int):
        raise ValueError("invalid integer field")
    if abs(value) > 10**18:
        raise ValueError("integer field out of range")
    return value


def _safe_mapping(value: Any) -> dict[str, Any]:
    """Require None or Mapping; raise ValueError on non-mapping structures."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("expected mapping field")
    return dict(value)


def _read_retryable(err: Mapping[str, Any], err_type: str) -> bool:
    """Only ``true`` promises that the request can pass. Some answers do not have the field."""
    return err["retryable"] is True if "retryable" in err else err_type not in _HARD_STOPS


def _classify_contract_version(raw: Any) -> tuple[str, str]:
    """Classify a control-plane ``contract_version`` value.

    Missing/None defaults to ``"1.0"``. Major versions outside ``{1, 2}`` or
    malformed values (including non-strings or components exceeding 9 digits)
    return ``"unsupported_major"`` (fail closed to plain message display).
    Higher minor versions on a known major return ``"unknown_minor"`` (warn,
    ignore unknown fields and unknown actions).
    """
    if raw is None:
        return ("ok", "1.0")
    if not isinstance(raw, str):
        return ("unsupported_major", _safe_text(raw))
    display = _safe_text(raw, max_len=64)
    match = _CONTRACT_VERSION_RE.fullmatch(raw)
    if match is None:
        return ("unsupported_major", display)
    try:
        major = int(match.group(1))
        minor = int(match.group(2))
    except ValueError:
        return ("unsupported_major", display)
    known_minor = _SUPPORTED_CONTROL_PLANE_MAJORS.get(major)
    if known_minor is None:
        return ("unsupported_major", display)
    if minor > known_minor:
        return ("unknown_minor", display)
    return ("ok", display)


def _filter_control_plane_actions(
    err: Mapping[str, Any],
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Partition declared ``actions`` into known actions and skipped unknown IDs.

    Never executes any action or confers spend/retry authority.
    """
    raw_actions = err.get("actions")
    if not isinstance(raw_actions, Sequence) or isinstance(raw_actions, (str, bytes)):
        return (), ()
    retained: list[dict[str, Any]] = []
    skipped: list[str] = []
    for item in raw_actions:
        if not isinstance(item, Mapping):
            continue
        action_id = item.get("id")
        if not isinstance(action_id, str) or not action_id:
            continue
        if action_id in _KNOWN_CONTROL_PLANE_ACTION_IDS:
            retained.append(dict(item))
        else:
            skipped.append(action_id)
    return tuple(retained), tuple(skipped)


def parse_control_plane_error(status_code: int, body: Any) -> Optional[TokenPakAdapterError]:
    """Translate a TokenPak HTTP 402 or 503 JSON error payload into a typed exception."""
    if status_code not in (402, 503) or not isinstance(body, Mapping):
        return None
    err = body.get("error")
    if not isinstance(err, Mapping):
        return None
    err_type = _safe_text(err.get("type"))
    if err_type not in _KNOWN_CONTROL_PLANE_ERROR_TYPES:
        return None
    msg = _safe_text(
        err.get("message"),
        default=f"TokenPak control plane returned HTTP {status_code} ({err_type})",
    )

    version_state, version_str = _classify_contract_version(err.get("contract_version"))
    if version_state == "unsupported_major":
        warnings.warn(
            f"Unsupported TokenPak control-plane major contract_version {version_str!r}; "
            "rejecting structured automation and falling back to plain error message.",
            UserWarning,
            stacklevel=2,
        )
        return TokenPakAdapterError(msg, status_code=status_code, raw=body)
    if version_state == "unknown_minor":
        warnings.warn(
            f"Unknown TokenPak control-plane minor contract_version {version_str!r}; "
            "ignoring unknown optional fields and skipping unknown actions.",
            UserWarning,
            stacklevel=2,
        )
    retained_actions, skipped_action_ids = _filter_control_plane_actions(err)

    if err_type == "tokenpak_reroute_recommended":
        raw_reasons = err.get("reasons")
        reasons = (
            tuple(_safe_text(r) for r in raw_reasons)
            if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes))
            else ()
        )
        try:
            continue_horizon_usd = _safe_float(err.get("continue_horizon_usd"), default=0.0)
            cold_start_horizon_usd = _safe_float(err.get("cold_start_horizon_usd"), default=0.0)
            savings_usd = _safe_float(err.get("savings_usd"), default=0.0)
            savings_pct = _safe_float(err.get("savings_pct"), default=0.0)
            break_even_turns = _safe_int(err.get("break_even_turns"), default=None)
            tokens_shed = _safe_int(err.get("tokens_shed"), default=0)
            topic_drift = _safe_mapping(err.get("topic_drift"))
        except ValueError:
            warnings.warn(
                "Malformed numeric or mapping field in TokenPak reroute 402 payload; "
                "falling back to plain error message.",
                UserWarning,
                stacklevel=2,
            )
            return TokenPakAdapterError(msg, status_code=status_code, raw=body)
        assert continue_horizon_usd is not None
        assert cold_start_horizon_usd is not None
        assert savings_usd is not None
        assert savings_pct is not None
        assert tokens_shed is not None
        result: TokenPakAdapterError = SessionRerouteError(
            msg,
            action=_safe_text(err.get("action"), default="reroute"),
            cache_state=_safe_text(err.get("cache_state"), default="unknown"),
            continue_horizon_usd=continue_horizon_usd,
            cold_start_horizon_usd=cold_start_horizon_usd,
            savings_usd=savings_usd,
            savings_pct=savings_pct,
            break_even_turns=break_even_turns,
            tokens_shed=tokens_shed,
            topic_drift=topic_drift,
            reasons=reasons,
            handoff_pak_path=_safe_optional_text(err.get("handoff_pak_path")),
            seed_prompt=_safe_optional_text(err.get("seed_prompt")),
            # An explicit null says that no directive works. Only an absent one gets the default.
            bypass_directive=_safe_text(err.get("bypass_directive", "[TPK: reroute=skip]")),
            retryable=_read_retryable(err, err_type),
            raw=body,
        )
        result.status_code = status_code
        result._retained_actions = retained_actions  # type: ignore[attr-defined]
        result._skipped_action_ids = skipped_action_ids  # type: ignore[attr-defined]
        return result

    try:
        projected_input_tokens = _safe_int(err.get("projected_input_tokens"), default=None)
        projected_output_tokens = _safe_int(err.get("projected_output_tokens"), default=None)
        projected_cost_usd = _safe_float(err.get("projected_cost_usd"), default=None)
    except ValueError:
        warnings.warn(
            "Malformed numeric field in TokenPak guard 402 payload; "
            "falling back to plain error message.",
            UserWarning,
            stacklevel=2,
        )
        return TokenPakAdapterError(msg, status_code=status_code, raw=body)
    result = SpendGuardBlockedError(
        msg,
        error_type=err_type,
        reason=_safe_text(err.get("reason")),
        threshold_hit=_safe_optional_text(err.get("threshold_hit")),
        projected_input_tokens=projected_input_tokens,
        projected_output_tokens=projected_output_tokens,
        projected_cost_usd=projected_cost_usd,
        pending_id=_safe_optional_text(err.get("pending_id")),
        approval_prompt=_safe_optional_text(err.get("approval_prompt")),
        retryable=_read_retryable(err, err_type),
        raw=body,
    )
    result.status_code = status_code
    result._retained_actions = retained_actions  # type: ignore[attr-defined]
    result._skipped_action_ids = skipped_action_ids  # type: ignore[attr-defined]
    return result


# ---------------------------------------------------------------------------
# Response Header Parsing & Inline Directive Builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RerouteHeaderSummary:
    """Structured view of ``X-TokenPak-Reroute*`` response headers."""

    action: str = ""
    mode: str = ""
    cache_state: str = ""
    drift_label: str = ""
    savings_usd: Optional[float] = None
    savings_pct: Optional[float] = None
    break_even_turns: Optional[int] = None
    handoff_pak_path: Optional[str] = None
    bypassed: bool = False
    request_id: Optional[str] = None

    @property
    def should_reroute(self) -> bool:
        return self.action in ("reroute", "warn_reroute") and not self.bypassed


def parse_reroute_headers(headers: Mapping[str, Any]) -> Optional[RerouteHeaderSummary]:
    """Parse ``X-TokenPak-Reroute*`` headers. ``None`` when they have no recommendation."""
    low = {str(k).lower(): str(v) for k, v in headers.items()}
    action = low.get("x-tokenpak-reroute", "").strip()
    if not action:
        return None
    savings: list[Optional[float]] = []
    for unit in ("usd", "pct"):
        try:
            savings.append(_safe_float(low.get(f"x-tokenpak-reroute-savings-{unit}"), default=None))
        except ValueError:
            savings.append(None)
    savings_usd, savings_pct = savings
    break_even: Optional[int] = None
    if "x-tokenpak-reroute-break-even-turns" in low:
        try:
            break_even = int(low["x-tokenpak-reroute-break-even-turns"])
        except ValueError:
            pass
    return RerouteHeaderSummary(
        action=action,
        mode=low.get("x-tokenpak-reroute-mode", "").strip(),
        cache_state=(
            low.get("x-tokenpak-reroute-cache-state") or low.get("x-tokenpak-reroute-cache") or ""
        ).strip(),
        drift_label=(
            low.get("x-tokenpak-reroute-drift") or low.get("x-tokenpak-reroute-topic-drift") or ""
        ).strip(),
        savings_usd=savings_usd,
        savings_pct=savings_pct,
        break_even_turns=break_even,
        handoff_pak_path=(
            low.get("x-tokenpak-reroute-handoff-path")
            or low.get("x-tokenpak-reroute-handoff-pak")
            or None
        ),
        bypassed=low.get("x-tokenpak-reroute-bypassed", "").lower() in ("1", "true", "yes"),
        request_id=low.get("x-tokenpak-request-id") or low.get("x-request-id") or None,
    )


def _cost_text(limit: float) -> str:
    """Two decimals, or more when these would change the limit: 0.004 is not 0.00."""
    try:
        cost = float(limit)
    except OverflowError:
        cost = math.inf
    if not math.isfinite(cost):  # The guard would find no request above it.
        raise TokenPakConfigError("The cost limit of a directive must be a finite number.")
    text = f"{cost:.2f}"
    return text if float(text) == cost else format(Decimal(repr(cost)), "f")


def _reason_text(reason: str) -> str:
    """A reason that ends neither its quotes, nor the directive, nor the line.

    The proxy would send the rest of it to the model. The TypeScript client has the same rule.
    """
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", reason)
    return text.replace('"', "'").replace("]", "").strip(" ")


class _DirectiveOptions(TypedDict, total=False):
    """The options of :func:`tpk_directive`."""

    allow: Optional[str]
    max_cost: Optional[float]
    max_cost_usd: Optional[float]
    max_tokens: Optional[int]
    reroute: Optional[str]
    bypass: Optional[bool]
    estimate: bool
    cancel: bool
    reason: Optional[str]


def tpk_directive(
    *,
    allow: Optional[str] = None,
    max_cost: Optional[float] = None,
    max_cost_usd: Optional[float] = None,
    max_tokens: Optional[int] = None,
    reroute: Optional[str] = None,
    bypass: Optional[bool] = None,
    estimate: bool = False,
    cancel: bool = False,
    reason: Optional[str] = None,
) -> str:
    """Build a leading directive prefix. ``tip_directive`` is the earlier name of this function.

    Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,
    but one before 1.38 would send ``[TPK: ...]`` to the model and apply none of its limits.
    :meth:`TokenPakClient.tpk_directive` asks the proxy, and writes ``[TPK: ...]`` if it can.

    Example:
        >>> tpk_directive(allow="once", max_cost=5.0, reroute="skip")
        '[TIP: allow=once max=$5.00 reroute=skip]'
    """
    parts: list[str] = []
    if allow:
        parts.append(f"allow={allow}")
    if bypass is not None:
        parts.append(f"bypass={'on' if bypass else 'off'}")
    cost_cap = max_cost if max_cost is not None else max_cost_usd
    if cost_cap is not None:
        parts.append(f"max=${_cost_text(cost_cap)}")
    elif max_tokens is not None:
        parts.append(f"max={int(max_tokens)}")
    if reroute:
        parts.append(f"reroute={reroute}")
    if estimate:
        parts.append("estimate=on")
    if cancel:
        parts.append("cancel=on")
    if reason:
        parts.append(f'reason="{_reason_text(reason)}"')
    if not parts:
        return ""
    return "[TIP: " + " ".join(parts) + "]"


_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_LIMIT = re.compile(r"[\s:](?:max|estimate)\b", re.IGNORECASE)


def prepend_tpk_directive(
    messages: Sequence[Mapping[str, Any]], directive: str
) -> list[dict[str, Any]]:
    """Return a shallow copy of ``messages`` with ``directive`` in front of the latest user turn.

    It reads messages of Anthropic, and Chat and Responses messages of OpenAI. In a turn
    without a text, for example with only an image or a tool result, a directive with a limit
    or an estimate is a text block of its own in front. A proxy takes the block out again from
    1.39 on. An earlier one leaves it empty, and Anthropic refuses that request.

    Any other directive leaves a turn without a text as it is and has no effect, because the
    proxy can leave an empty text there too: send an approval together with a text.

    Raises:
        TokenPakConfigError: No message can hold the directive, so its limits would be lost.
            Messages of Gemini have ``parts``: write the directive in front of their text.
    """
    out = [dict(m) for m in messages]
    if not directive:
        return out
    text = directive.strip()
    at = next((n for n in reversed(range(len(out))) if out[n].get("role") == "user"), len(out))
    turn: dict[str, Any] = out[at] if at < len(out) else {}
    content = turn.get("content")
    if isinstance(content, str):
        turn["content"] = f"{text} {content}"
        return out
    blocks: list[Any] = []
    if isinstance(content, list):
        turn["content"] = blocks = [dict(b) if isinstance(b, Mapping) else b for b in content]
    kinds = [b.get("type") for b in blocks if isinstance(b, dict)]
    for blk in blocks:
        if isinstance(blk, dict) and blk.get("type") in ("text", "input_text"):
            blk["text"] = f"{text} {blk.get('text') or ''}"
            return out
    if not _LIMIT.search(_QUOTED.sub("", text)):
        return out
    # Behind an answer or a tool result the proxy would leave the block empty.
    if not blocks or any(m.get("role") not in ("system", "developer") for m in out[at + 1 :]):
        raise TokenPakConfigError(
            "The directive needs a user message with a text, or one with blocks at the end."
        )
    # Chat has blocks of the type `input_audio` too.
    is_responses = turn.get("type") == "message" or any(
        str(kind).startswith("input_") and kind != "input_audio" for kind in kinds
    )
    blocks.insert(0, {"type": "input_text" if is_responses else "text", "text": text})
    return out


# The earlier names. They are the same functions.
tip_directive = tpk_directive
prepend_tip_directive = prepend_tpk_directive


def _reads_tpk(health: Mapping[str, Any]) -> Optional[bool]:
    """Whether the proxy with this ``/health`` answer reads ``[TPK: ...]``. None: unclear."""
    version = health.get("version")
    if not isinstance(version, str):
        return None
    try:
        return _Version(version) >= _FIRST_WITH_TPK
    except ValueError:
        return None


# Each version has this address. ``/v1/guard/summary`` is its name from 1.38 on.
_GUARD_STATE = "/v1/spend-guard/summary?hours=1"


def _needs_guard(directive: str) -> bool:
    """Session Reroute reads ``reroute=skip`` too, also when the guard is off."""
    return not directive.endswith(": reroute=skip]")


def _check_guard(summary: Mapping[str, Any]) -> None:
    config = summary.get("config")
    if isinstance(config, Mapping) and config.get("enabled") is False:
        raise TokenPakConfigError(
            "The guard of this proxy is off (tokenpak_guard.enabled). It would send the "
            "directive to the model and apply none of its limits."
        )


# ---------------------------------------------------------------------------
# Sync & Async TPK Control-Plane Clients
# ---------------------------------------------------------------------------


def _resolve_proxy_url(base_url: Optional[str]) -> str:
    url = base_url or os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    if not url:
        port = os.environ.get("TOKENPAK_PORT", "").strip()
        url = f"http://127.0.0.1:{port}" if port.isdigit() else DEFAULT_PROXY_URL
    return url.rstrip("/")


def _addresses(base_url: Optional[str], http_client: Any) -> tuple[str, str]:
    """The address of the proxy, and what to put in front of a path.

    The address of a client that the caller passed wins: its credentials belong there.
    """
    if http_client is None:
        return _resolve_proxy_url(base_url), ""
    own = str(http_client.base_url).rstrip("/")
    if own:
        return own, ""
    resolved = _resolve_proxy_url(base_url)
    return resolved, resolved


def _base_headers(
    *,
    auth_token: Optional[str],
    session_id: str,
    agent_id: str,
    extra: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    token = (
        auth_token
        if auth_token is not None
        else os.environ.get("TOKENPAK_PROXY_AUTH_TOKEN", "").strip()
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session_id:
        headers["X-TokenPak-Session"] = session_id
    if agent_id:
        headers["X-TokenPak-Agent"] = agent_id
    if extra:
        headers.update({str(k): str(v) for k, v in extra.items()})
    return headers


def _local_key(client: TokenPakClient | AsyncTokenPakClient) -> dict[str, str]:
    """The key that protects saved handoffs, if it is set and the headers of the user have none.

    A client that the user made can send its requests to any address, so it gets no key.
    """
    own = client._client.headers
    key = os.environ.get("TOKENPAK_PROXY_KEY", "").strip()
    if not (key.isascii() and key.isprintable()):
        return {}  # A header cannot have each character.
    if not key or "X-TPK-Key" in own or not client._owns_client:
        return {}
    return {"X-TPK-Key": key}


def _handle_http_response(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code in (401, 403):
        raise TokenPakAuthError(
            f"TokenPak proxy authentication failed (HTTP {resp.status_code}).",
            status_code=resp.status_code,
        )
    try:
        payload = resp.json()
    except Exception:
        payload = resp.text
    typed = parse_control_plane_error(resp.status_code, payload)
    if typed is not None:
        raise typed
    if resp.status_code >= 300:  # A redirect is no answer either. It is never followed.
        raise TokenPakAdapterError(
            f"TokenPak proxy returned HTTP {resp.status_code}.",
            status_code=resp.status_code,
            raw=payload,
        )
    if not isinstance(payload, dict):
        return {"data": payload}
    return payload


class TokenPakClient:
    """Synchronous client for TokenPak's local TPK control plane (``127.0.0.1:8766``)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        auth_token: Optional[str] = None,
        session_id: str = "",
        agent_id: str = "",
        timeout_s: float = 30.0,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.base_url, self._prefix = _addresses(base_url, http_client)
        self.auth_token = auth_token
        self.session_id = session_id
        self.agent_id = agent_id
        self.timeout_s = timeout_s
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=timeout_s)
        self.last_reroute: Optional[RerouteHeaderSummary] = None
        self._earlier_proxy = False  # One that does not read ``[TPK: ...]``.

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "TokenPakClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _get(
        self,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        session_id: Optional[str] = None,
        key: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None  # Without an answer, nothing of the previous one stays.
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
            extra=key,
        )
        client = self._client
        if key:  # No HTTP proxy of the environment may see it.
            client = httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout_s,
                headers=self._client.headers,
                mounts={"http://": None, "https://": None},
            )
        try:
            resp = client.get(
                self._prefix + path, params=params, headers=hdrs, follow_redirects=False
            )
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"GET {path} timed out after {self.timeout_s}s.") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise TokenPakAdapterError(f"GET {path} failed: {exc}") from exc
        finally:
            if client is not self._client:
                client.close()
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    def _post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None  # Without an answer, nothing of the previous one stays.
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = self._client.post(
                self._prefix + path, json=dict(body), headers=hdrs, follow_redirects=False
            )
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"POST {path} timed out after {self.timeout_s}s.") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise TokenPakAdapterError(f"POST {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    # ── Health & telemetry ───────────────────────────────────────────────

    def health(self) -> dict[str, Any]:
        return self._get("/health")

    def status(self) -> dict[str, Any]:
        return self._get("/status")

    def stats(self) -> dict[str, Any]:
        return self._get("/stats")

    def savings(self, *, since: Optional[str] = None) -> dict[str, Any]:
        params = {"since": since} if since else None
        return self._get("/savings", params=params)

    def _asked(self, path: str) -> dict[str, Any]:
        """The answer of the proxy, or nothing. ``last_reroute`` stays that of the user's call."""
        kept = self.last_reroute
        try:
            return self._get(path)
        except TokenPakAdapterError:
            return {}
        finally:
            self.last_reroute = kept

    def tpk_directive(self, **options: Unpack[_DirectiveOptions]) -> str:
        """Build a leading directive prefix in the form that the proxy reads.

        It takes the options of :func:`tpk_directive` and asks ``GET /health`` for the version
        of the proxy. From 1.38.0 on it writes ``[TPK: ...]``. For an earlier version, an
        unclear one or no answer it writes the earlier form, which each version reads, so that
        no limit is lost.

        The client remembers only an earlier version. Otherwise it asks each time, because an
        earlier proxy can take the place of a later one. Call it just before you send the
        message, and send that to the same proxy.

        It also asks whether the guard of the proxy is on. If the proxy does not say it, the
        directive comes without an error. ``reroute="skip"`` alone needs no guard.

        Raises:
            TokenPakConfigError: The guard is off, so the proxy would send the directive to
                the model and apply none of its limits.
        """
        text = tpk_directive(**options)
        if not text:
            return text
        if not self._earlier_proxy:
            reads_tpk = _reads_tpk(self._asked("/health"))
            self._earlier_proxy = reads_tpk is False
            text = "[TPK" + text[4:] if reads_tpk else text
        if _needs_guard(text):
            _check_guard(self._asked(_GUARD_STATE))
        return text

    # ── TPK Control-Plane Operations (zero upstream calls) ───────────────

    def count_tokens(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "messages": list(messages)}
        if system is not None:
            body["system"] = system
        return self._post("/v1/messages/count_tokens", body)

    def forecast(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        max_tokens: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Calibrated per-request cost, output token, TTFB, and duration forecast."""
        body: dict[str, Any] = {"model": model, "messages": list(messages)}
        if system is not None:
            body["system"] = system
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return self._post("/v1/messages/forecast", body, session_id=session_id)

    def reroute(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]] = (),
        *,
        system: Any = None,
        session_id: Optional[str] = None,
        cache_state: Optional[str] = None,
        drift: Optional[float] = None,
        horizon_turns: Optional[int] = None,
        history_tokens: Optional[int] = None,
        system_tokens: Optional[int] = None,
        include_handoff: bool = True,
    ) -> dict[str, Any]:
        """Evaluate continue-vs-cold-start economics and generate a TPK-1.x Handoff Pak."""
        body: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "include_handoff": include_handoff,
        }
        if system is not None:
            body["system"] = system
        if cache_state is not None:
            body["cache_state"] = cache_state
        if drift is not None:
            body["drift"] = drift
        if horizon_turns is not None:
            body["horizon_turns"] = horizon_turns
        if history_tokens is not None:
            body["history_tokens"] = history_tokens
        if system_tokens is not None:
            body["system_tokens"] = system_tokens
        return self._post("/v1/messages/reroute", body, session_id=session_id)

    def session_economics(self, *, session_id: Optional[str] = None) -> dict[str, Any]:
        """Deterministic completed-session spend, burn rate, runway, and guard state."""
        sid = session_id if session_id is not None else self.session_id
        body: dict[str, Any] = {"session_id": sid} if sid else {}
        return self._post("/v1/messages/session-economics", body, session_id=sid)

    def cache_audit(
        self,
        *,
        hours: Optional[int] = 24,
        model: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        """Read-only prompt-cache forensics: hit rates, net savings, and invalidation causes."""
        params: dict[str, Any] = {"hours": "all" if hours is None else int(hours)}
        if model:
            params["model"] = model
        if session_id:
            params["session_id"] = session_id
        return self._get("/v1/cache-audit", params=params)

    def list_handoffs(
        self,
        *,
        limit: int = 20,
        session_id: str = "",
    ) -> dict[str, Any]:
        """List saved local TPK-1.x Session Reroute Handoff Paks.

        If ``TOKENPAK_PROXY_KEY`` is set, this call sends it: the proxy asks for the same key.
        """
        params: dict[str, Any] = {"limit": int(limit)}
        if session_id:
            params["session_id"] = session_id
        return self._get("/v1/paks/handoffs", params=params, key=_local_key(self))

    handoffs = list_handoffs


class AsyncTokenPakClient:
    """Asynchronous client for TokenPak's local TPK control plane (``127.0.0.1:8766``)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        auth_token: Optional[str] = None,
        session_id: str = "",
        agent_id: str = "",
        timeout_s: float = 30.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url, self._prefix = _addresses(base_url, http_client)
        self.auth_token = auth_token
        self.session_id = session_id
        self.agent_id = agent_id
        self.timeout_s = timeout_s
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(base_url=self.base_url, timeout=timeout_s)
        self.last_reroute: Optional[RerouteHeaderSummary] = None
        self._earlier_proxy = False  # One that does not read ``[TPK: ...]``.

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "AsyncTokenPakClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    async def _get(
        self,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        session_id: Optional[str] = None,
        key: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None  # Without an answer, nothing of the previous one stays.
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
            extra=key,
        )
        client = self._client
        if key:  # No HTTP proxy of the environment may see it.
            client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_s,
                headers=self._client.headers,
                mounts={"http://": None, "https://": None},
            )
        try:
            resp = await client.get(
                self._prefix + path, params=params, headers=hdrs, follow_redirects=False
            )
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"GET {path} timed out after {self.timeout_s}s.") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise TokenPakAdapterError(f"GET {path} failed: {exc}") from exc
        finally:
            if client is not self._client:
                await client.aclose()
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    async def _post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None  # Without an answer, nothing of the previous one stays.
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = await self._client.post(
                self._prefix + path, json=dict(body), headers=hdrs, follow_redirects=False
            )
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"POST {path} timed out after {self.timeout_s}s.") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise TokenPakAdapterError(f"POST {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    async def health(self) -> dict[str, Any]:
        return await self._get("/health")

    async def status(self) -> dict[str, Any]:
        return await self._get("/status")

    async def stats(self) -> dict[str, Any]:
        return await self._get("/stats")

    async def savings(self, *, since: Optional[str] = None) -> dict[str, Any]:
        params = {"since": since} if since else None
        return await self._get("/savings", params=params)

    async def _asked(self, path: str) -> dict[str, Any]:
        kept = self.last_reroute
        try:
            return await self._get(path)
        except TokenPakAdapterError:
            return {}
        finally:
            self.last_reroute = kept

    async def tpk_directive(self, **options: Unpack[_DirectiveOptions]) -> str:
        """The same as :meth:`TokenPakClient.tpk_directive`."""
        text = tpk_directive(**options)
        if not text:
            return text
        if not self._earlier_proxy:
            reads_tpk = _reads_tpk(await self._asked("/health"))
            self._earlier_proxy = reads_tpk is False
            text = "[TPK" + text[4:] if reads_tpk else text
        if _needs_guard(text):
            _check_guard(await self._asked(_GUARD_STATE))
        return text

    async def forecast(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        max_tokens: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "messages": list(messages)}
        if system is not None:
            body["system"] = system
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return await self._post("/v1/messages/forecast", body, session_id=session_id)

    async def reroute(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]] = (),
        *,
        system: Any = None,
        session_id: Optional[str] = None,
        cache_state: Optional[str] = None,
        drift: Optional[float] = None,
        horizon_turns: Optional[int] = None,
        history_tokens: Optional[int] = None,
        system_tokens: Optional[int] = None,
        include_handoff: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "include_handoff": include_handoff,
        }
        if system is not None:
            body["system"] = system
        if cache_state is not None:
            body["cache_state"] = cache_state
        if drift is not None:
            body["drift"] = drift
        if horizon_turns is not None:
            body["horizon_turns"] = horizon_turns
        if history_tokens is not None:
            body["history_tokens"] = history_tokens
        if system_tokens is not None:
            body["system_tokens"] = system_tokens
        return await self._post("/v1/messages/reroute", body, session_id=session_id)

    async def session_economics(self, *, session_id: Optional[str] = None) -> dict[str, Any]:
        sid = session_id if session_id is not None else self.session_id
        body: dict[str, Any] = {"session_id": sid} if sid else {}
        return await self._post("/v1/messages/session-economics", body, session_id=sid)

    async def cache_audit(
        self,
        *,
        hours: Optional[int] = 24,
        model: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"hours": "all" if hours is None else int(hours)}
        if model:
            params["model"] = model
        if session_id:
            params["session_id"] = session_id
        return await self._get("/v1/cache-audit", params=params)

    async def list_handoffs(
        self,
        *,
        limit: int = 20,
        session_id: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if session_id:
            params["session_id"] = session_id
        return await self._get("/v1/paks/handoffs", params=params, key=_local_key(self))

    handoffs = list_handoffs


__all__ = [
    "AsyncTokenPakClient",
    "DEFAULT_PROXY_URL",
    "RerouteHeaderSummary",
    "SessionRerouteError",
    "SpendGuardBlockedError",
    "TokenPakClient",
    "parse_control_plane_error",
    "parse_reroute_headers",
    "prepend_tip_directive",
    "prepend_tpk_directive",
    "tip_directive",
    "tpk_directive",
]
