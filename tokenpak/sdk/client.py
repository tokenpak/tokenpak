# SPDX-License-Identifier: Apache-2.0
"""TokenPak TIP Control-Plane SDK Client (sync & async).

Provides first-class Python access to the local TokenPak proxy control plane:
  - ``POST /v1/messages/forecast``           (calibrated spend & time bands)
  - ``POST /v1/messages/reroute``            (continue-vs-cold-start + TIP Handoff Pak)
  - ``POST /v1/messages/session-economics``  (deterministic session runway)
  - ``POST /v1/messages/count_tokens``       (local token count)
  - ``GET  /v1/cache-audit``                 (prompt-cache hit rate & invalidation forensics)
  - ``GET  /v1/paks/handoffs``               (saved TIP-1.x Handoff Paks)
  - ``GET  /health``, ``/status``, ``/stats``, ``/savings``

Also provides:
  - Typed HTTP 402 control-plane exceptions (``SpendGuardBlockedError``,
    ``SessionRerouteError``) subclassing ``TokenPakAdapterError``.
  - ``tip_directive(...)`` & ``prepend_tip_directive(...)`` helpers for
    canonical ``[TIP: ...]`` inline directives.
  - ``parse_reroute_headers(...)`` to read ``X-TokenPak-Reroute*`` headers.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

import httpx

from tokenpak.sdk.base import (
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
    _check_timeout,
    _invalid_json_path,
)
from tokenpak.tip.control_plane_contract import (
    _GUARD_ERRORS,
    _GUARD_STOPS,
    ERR_SESSION_REROUTE_RECOMMENDED,
    MAX_REROUTE_TURNS,
    SessionReroutePayload,
    SpendGuardBlockPayload,
    _count,
    _finite_amount,
)

DEFAULT_PROXY_URL = "http://127.0.0.1:8766"


# ---------------------------------------------------------------------------
# Typed TIP Control-Plane Exceptions (HTTP 402)
# ---------------------------------------------------------------------------


class SpendGuardBlockedError(TokenPakAdapterError):
    """Raised when TIP Spend Guard pauses or hard-blocks a request (HTTP 402)."""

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
        self.retryable = error_type not in _GUARD_STOPS and retryable is True

    @property
    def is_hard_stop(self) -> bool:
        return self.error_type in _GUARD_STOPS or not self.retryable


class SessionRerouteError(TokenPakAdapterError):
    """Raised when TIP Session Reroute (``enforce`` mode) recommends cold-starting (HTTP 402)."""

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
        bypass_directive: str = "[TIP: reroute=skip]",
        raw: Any = None,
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
        self.retryable = True


def parse_control_plane_error(status_code: int, body: Any) -> Optional[TokenPakAdapterError]:
    """Translate a TokenPak HTTP 402 JSON error payload into a typed exception."""
    if status_code != 402 or not isinstance(body, Mapping):
        return None
    # Provider SDKs can unwrap the proxy envelope before raising.
    err = body.get("error", body)
    if not isinstance(err, Mapping):
        return None
    err_type = str(err.get("type") or "")
    msg = str(err.get("message") or f"TokenPak control plane returned HTTP 402 ({err_type})")

    if err_type == ERR_SESSION_REROUTE_RECOMMENDED:
        reroute = SessionReroutePayload.from_dict(err)
        return SessionRerouteError(**{**vars(reroute), "message": msg}, raw=body)
    if err_type in _GUARD_ERRORS:
        guard = SpendGuardBlockPayload.from_dict(err)
        return SpendGuardBlockedError(**{**vars(guard), "message": msg}, raw=body)

    return None


# ---------------------------------------------------------------------------
# Response Header Parsing & Inline [TIP: ...] Directive Builder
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
    """Parse ``X-TokenPak-Reroute*`` headers from an HTTP response mapping."""
    low = {str(k).lower(): str(v) for k, v in headers.items()}
    action = low.get("x-tokenpak-reroute", "").strip()
    if not action:
        return None
    savings_usd = _finite_amount(low.get("x-tokenpak-reroute-savings-usd"))
    savings_pct = _finite_amount(low.get("x-tokenpak-reroute-savings-pct"))
    break_even = _count(low.get("x-tokenpak-reroute-break-even-turns"))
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


def tip_directive(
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
    """Build a canonical ``[TIP: ...]`` leading directive prefix.

    Example:
        >>> tip_directive(allow="once", max_cost=5.0, reroute="skip")
        '[TIP: allow=once max=$5.00 reroute=skip]'
    """
    if allow is not None and allow not in ("once", "15m", "session"):
        raise TokenPakConfigError("allow must be once, 15m or session.")
    if reroute is not None and reroute not in ("skip", "on"):
        raise TokenPakConfigError("reroute must be skip or on.")
    for name, value in (("estimate", estimate), ("cancel", cancel), ("bypass", bypass)):
        if not isinstance(value, bool) and not (name == "bypass" and value is None):
            raise TokenPakConfigError(f"{name} must be a boolean.")
    if reason is not None:
        if not isinstance(reason, str):
            raise TokenPakConfigError("reason must be a string.")
        try:
            reason.encode("utf-8")
        except UnicodeError as exc:
            raise TokenPakConfigError("reason must be valid UTF-8 text.") from exc
    parts: list[str] = []
    if allow:
        parts.append(f"allow={allow}")
    if bypass is not None:
        parts.append(f"bypass={'on' if bypass else 'off'}")
    cost_cap = max_cost if max_cost is not None else max_cost_usd
    if cost_cap is not None:
        amount = _finite_amount(cost_cap)
        if not isinstance(cost_cap, (int, float)) or amount is None or amount < 0:
            field = "max_cost" if max_cost is not None else "max_cost_usd"
            raise TokenPakConfigError(f"{field} must be a finite, non-negative number.")
        # Keep the established cents format when it round-trips. Small budgets
        # must never silently become zero or round up to a larger allowance.
        formatted = f"{amount:.2f}"
        if float(formatted) != amount:
            formatted = repr(amount)
        parts.append(f"max=${formatted}")
    if max_tokens is not None:
        _require_count(max_tokens, "max_tokens")
        parts.append(f"max={max_tokens}")
    if reroute:
        parts.append(f"reroute={reroute}")
    if estimate:
        parts.append("estimate=on")
    if cancel:
        parts.append("cancel=on")
    if reason:
        safe_reason = reason.replace('"', "'").replace("]", "").strip()
        parts.append(f'reason="{safe_reason}"')
    if not parts:
        return ""
    return "[TIP: " + " ".join(parts) + "]"


def prepend_tip_directive(
    messages: Sequence[Mapping[str, Any]], directive: str
) -> list[dict[str, Any]]:
    """Return a shallow copy of ``messages`` with ``directive`` prepended to the latest user turn."""
    out = [dict(m) for m in messages]
    if not directive or not out:
        return out
    prefix = directive.strip() + " "
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") != "user":
            continue
        content = out[i].get("content")
        if isinstance(content, str):
            out[i]["content"] = prefix + content
            return out
        if isinstance(content, list):
            blocks = [dict(b) if isinstance(b, Mapping) else b for b in content]
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") in ("text", "input_text"):
                    blk["text"] = prefix + str(blk.get("text") or "")
                    out[i]["content"] = blocks
                    return out
        break
    return out


# ---------------------------------------------------------------------------
# Sync & Async TIP Control-Plane Clients
# ---------------------------------------------------------------------------


def _resolve_proxy_url(base_url: Optional[str]) -> str:
    url = base_url or os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    if not url:
        port = os.environ.get("TOKENPAK_PORT", "").strip()
        url = f"http://127.0.0.1:{port}" if port.isdigit() else DEFAULT_PROXY_URL
    return url.rstrip("/")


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
    if resp.status_code == 402:
        typed = parse_control_plane_error(402, payload)
        if typed is not None:
            raise typed
    if resp.status_code >= 400:
        raise TokenPakAdapterError(
            f"TokenPak proxy returned HTTP {resp.status_code}.",
            status_code=resp.status_code,
            raw=payload,
        )
    if not isinstance(payload, dict):
        return {"data": payload}
    return payload


def _require_count(value: int, field: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value < 2**53:
        raise TokenPakConfigError(f"{field} must be a safe integer >= {minimum}.")
    return value


def _message_body(
    model: str,
    messages: Sequence[Mapping[str, Any]],
    system: Any,
    tools: Sequence[Mapping[str, Any]] | None,
    **options: Any,
) -> dict[str, Any]:
    """Keep the count, forecast and reroute inputs identical across transports."""
    for field in ("max_tokens", "history_tokens", "system_tokens", "horizon_turns"):
        if options.get(field) is not None:
            _require_count(options[field], field, minimum=1 if field == "horizon_turns" else 0)
    if options.get("horizon_turns") is not None and options["horizon_turns"] > MAX_REROUTE_TURNS:
        raise TokenPakConfigError(f"horizon_turns must be <= {MAX_REROUTE_TURNS}.")
    if "include_handoff" in options and not isinstance(options["include_handoff"], bool):
        raise TokenPakConfigError("include_handoff must be a boolean.")
    if options.get("cache_state") not in (None, "warm", "expired", "cold"):
        raise TokenPakConfigError("cache_state must be warm, expired or cold.")
    drift = options.get("drift")
    if drift is not None and (
        isinstance(drift, bool) or not isinstance(drift, (int, float)) or not 0 <= drift <= 1
    ):
        raise TokenPakConfigError("drift must be a number between 0 and 1.")
    body: dict[str, Any] = {"model": model, "messages": list(messages)}
    if system is not None:
        body["system"] = system
    if tools is not None:
        body["tools"] = list(tools)
    body.update((key, value) for key, value in options.items() if value is not None)
    return body


class TokenPakClient:
    """Synchronous client for TokenPak's local TIP control plane (``127.0.0.1:8766``)."""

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
        _check_timeout(timeout_s)
        injected_url = str(http_client.base_url) if http_client is not None else ""
        self.base_url = _resolve_proxy_url(base_url or injected_url)
        self.auth_token = auth_token
        self.session_id = session_id
        self.agent_id = agent_id
        self.timeout_s = timeout_s
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=timeout_s)
        self.last_reroute: Optional[RerouteHeaderSummary] = None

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
    ) -> dict[str, Any]:
        self.last_reroute = None
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = self._client.get(self.base_url + path, params=params, headers=hdrs)
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"GET {path} timed out after {self.timeout_s}s.") from exc
        except httpx.HTTPError as exc:
            raise TokenPakAdapterError(f"GET {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    def _post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = self._client.post(self.base_url + path, json=dict(body), headers=hdrs)
        except (TypeError, ValueError, RecursionError) as exc:
            field = _invalid_json_path(body)
            raise TokenPakConfigError(f"{field} must be JSON serializable UTF-8 data.") from exc
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"POST {path} timed out after {self.timeout_s}s.") from exc
        except httpx.HTTPError as exc:
            raise TokenPakAdapterError(f"POST {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    # ── Health & telemetry ───────────────────────────────────────────────

    def health(self, *, deep: bool = False) -> dict[str, Any]:
        return self._get("/health", params={"deep": "true"} if deep else None)

    def status(self) -> dict[str, Any]:
        return self._get("/status")

    def stats(self) -> dict[str, Any]:
        return self._get("/stats")

    def savings(self, *, since: Optional[str] = None) -> dict[str, Any]:
        params = {"since": since} if since else None
        return self._get("/savings", params=params)

    # ── TIP Control-Plane Operations (zero upstream calls) ───────────────

    def count_tokens(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Count messages, system text and tool schemas locally before sending."""
        body = _message_body(model, messages, system, tools)
        return self._post("/v1/messages/count_tokens", body, session_id=session_id)

    def forecast(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        max_tokens: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Calibrated per-request cost, output token, TTFB, and duration forecast."""
        body = _message_body(model, messages, system, tools, max_tokens=max_tokens)
        return self._post("/v1/messages/forecast", body, session_id=session_id)

    def reroute(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]] = (),
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        session_id: Optional[str] = None,
        cache_state: Optional[str] = None,
        drift: Optional[float] = None,
        horizon_turns: Optional[int] = None,
        history_tokens: Optional[int] = None,
        system_tokens: Optional[int] = None,
        max_tokens: Optional[int] = None,
        include_handoff: bool = True,
    ) -> dict[str, Any]:
        """Evaluate continue-vs-cold-start economics and generate a TIP-1.x Handoff Pak."""
        body = _message_body(
            model,
            messages,
            system,
            tools,
            max_tokens=max_tokens,
            include_handoff=include_handoff,
            cache_state=cache_state,
            drift=drift,
            horizon_turns=horizon_turns,
            history_tokens=history_tokens,
            system_tokens=system_tokens,
        )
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
        params: dict[str, Any] = {
            "hours": "all" if hours is None else _require_count(hours, "hours", 1)
        }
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
        """List saved local TIP-1.x Session Reroute Handoff Paks."""
        params: dict[str, Any] = {"limit": _require_count(limit, "limit", 1)}
        if session_id:
            params["session_id"] = session_id
        return self._get("/v1/paks/handoffs", params=params)

    handoffs = list_handoffs


class AsyncTokenPakClient:
    """Asynchronous client for TokenPak's local TIP control plane (``127.0.0.1:8766``)."""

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
        _check_timeout(timeout_s)
        injected_url = str(http_client.base_url) if http_client is not None else ""
        self.base_url = _resolve_proxy_url(base_url or injected_url)
        self.auth_token = auth_token
        self.session_id = session_id
        self.agent_id = agent_id
        self.timeout_s = timeout_s
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(base_url=self.base_url, timeout=timeout_s)
        self.last_reroute: Optional[RerouteHeaderSummary] = None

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
    ) -> dict[str, Any]:
        self.last_reroute = None
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = await self._client.get(self.base_url + path, params=params, headers=hdrs)
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"GET {path} timed out after {self.timeout_s}s.") from exc
        except httpx.HTTPError as exc:
            raise TokenPakAdapterError(f"GET {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    async def _post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        self.last_reroute = None
        hdrs = _base_headers(
            auth_token=self.auth_token,
            session_id=session_id if session_id is not None else self.session_id,
            agent_id=self.agent_id,
        )
        try:
            resp = await self._client.post(self.base_url + path, json=dict(body), headers=hdrs)
        except (TypeError, ValueError, RecursionError) as exc:
            field = _invalid_json_path(body)
            raise TokenPakConfigError(f"{field} must be JSON serializable UTF-8 data.") from exc
        except httpx.TimeoutException as exc:
            raise TokenPakTimeoutError(f"POST {path} timed out after {self.timeout_s}s.") from exc
        except httpx.HTTPError as exc:
            raise TokenPakAdapterError(f"POST {path} failed: {exc}") from exc
        self.last_reroute = parse_reroute_headers(resp.headers)
        return _handle_http_response(resp)

    async def health(self, *, deep: bool = False) -> dict[str, Any]:
        return await self._get("/health", params={"deep": "true"} if deep else None)

    async def status(self) -> dict[str, Any]:
        return await self._get("/status")

    async def stats(self) -> dict[str, Any]:
        return await self._get("/stats")

    async def savings(self, *, since: Optional[str] = None) -> dict[str, Any]:
        params = {"since": since} if since else None
        return await self._get("/savings", params=params)

    async def count_tokens(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Count messages, system text and tool schemas locally before sending."""
        body = _message_body(model, messages, system, tools)
        return await self._post("/v1/messages/count_tokens", body, session_id=session_id)

    async def forecast(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        max_tokens: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        body = _message_body(model, messages, system, tools, max_tokens=max_tokens)
        return await self._post("/v1/messages/forecast", body, session_id=session_id)

    async def reroute(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]] = (),
        *,
        system: Any = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        session_id: Optional[str] = None,
        cache_state: Optional[str] = None,
        drift: Optional[float] = None,
        horizon_turns: Optional[int] = None,
        history_tokens: Optional[int] = None,
        system_tokens: Optional[int] = None,
        max_tokens: Optional[int] = None,
        include_handoff: bool = True,
    ) -> dict[str, Any]:
        body = _message_body(
            model,
            messages,
            system,
            tools,
            max_tokens=max_tokens,
            include_handoff=include_handoff,
            cache_state=cache_state,
            drift=drift,
            horizon_turns=horizon_turns,
            history_tokens=history_tokens,
            system_tokens=system_tokens,
        )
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
        params: dict[str, Any] = {
            "hours": "all" if hours is None else _require_count(hours, "hours", 1)
        }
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
        params: dict[str, Any] = {"limit": _require_count(limit, "limit", 1)}
        if session_id:
            params["session_id"] = session_id
        return await self._get("/v1/paks/handoffs", params=params)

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
    "tip_directive",
]
