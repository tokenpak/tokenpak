"""
TokenPak Async Proxy Server — EXPERIMENTAL, NOT PRODUCTION.

⚠️  This module is quarantined. It is not selected by ``start_proxy()``, not
    reachable from ``tokenpak serve``, and must not be wired into production
    request handling. The source is kept available for future work; the
    repository must not represent it as ready.

Why it is quarantined
---------------------
It does not carry the governance gates the synchronous proxy enforces on every
request. Verified at the time of quarantine and re-verified since:

- no spend-guard evaluation on the async forwarding path;
- no DLP outbound scan on the async forwarding path;
- its own ``INTERCEPT_HOSTS`` set, narrower than the router's — Google
  ``generateContent`` traffic would not be treated as governed;
- ``should_log`` / ``is_messages`` derived locally rather than from a shared
  request classification.

Running this in production would silently bypass cost control and secret
scanning for every request it served.

Revival contract
----------------
Before this module may be wired into production selection, ALL of the following
must hold:

1. It consumes the shared governed-request classification rather than deriving
   host/endpoint eligibility locally.
2. Spend guard, DLP, circuit breaker, accounting, byte-fidelity and
   backend-delegation behaviour are each enforced on the async path.
3. Sync/async parity tests exist and pass for every gate in (2).
4. Byte-fidelity tests confirm the async path introduces no JSON
   re-serialization on byte-preserved routes.

Until then ``EXPERIMENTAL_NOT_PRODUCTION`` below stays ``True``, and the test
suite pins that.

Architecture (retained for future work)
---------------------------------------
Replaces the synchronous BaseHTTPRequestHandler with a fully async ASGI stack:
- Starlette ASGI app for all HTTP management endpoints and reverse-proxy paths
- httpx.AsyncClient with connection pooling for upstream forwarding
- ConcurrencyLimiter middleware for backpressure (503 when at capacity)
- CONNECT tunnelling via a lightweight asyncio TCP bridge
- Sub-10ms overhead target on the proxy path (excluding upstream latency)

Architecture:
  client → asyncio TCP server (CONNECT) ─┐
             ↓ HTTP                        ├→ upstream LLM provider
           uvicorn → Starlette ASGI app ──┘

All management state (session counters, trace storage, etc.) is shared with
the ProxyServer class via a ``_AsyncProxyState`` singleton so the /health,
/stats, and other endpoints remain accurate.

Env vars (all optional):
    TOKENPAK_PORT              (default 8766)
    TOKENPAK_CONCURRENCY       (default 200) — max concurrent in-flight requests
    TOKENPAK_HTTPX_POOL_SIZE   (default 100) — httpx connection pool size
    TOKENPAK_HTTPX_TIMEOUT     (default 300) — upstream timeout seconds
"""

from __future__ import annotations

#: Quarantine flag — see the module docstring's Revival contract.
#: This module is NOT production-selected. Tooling and tests assert this stays
#: True until every gate in the revival contract is enforced on the async path.
#: Flipping it is a governance change, not a code cleanup.
EXPERIMENTAL_NOT_PRODUCTION = True

__all__ = (
    "ASYNC_UPSTREAM_ACQUIRE_TIMEOUT",
    "ASYNC_UPSTREAM_CONCURRENCY",
    "ConcurrencyLimiterMiddleware",
    "HTTPX_POOL_SIZE",
    "HTTPX_TIMEOUT",
    "INTERCEPT_HOSTS",
    "MAX_CONCURRENCY",
    "PROXY_PORT",
    "UpstreamRetryPolicy",
    "UpstreamTruncatedJSONError",
    "build_terminal_recovery_payload",
    "create_async_app",
    "extract_tip_plan_id",
    "handle_circuit_breakers",
    "handle_degradation",
    "handle_export_csv",
    "handle_health",
    "handle_not_found",
    "handle_proxy",
    "handle_sessions",
    "handle_stats",
    "handle_stats_last",
    "handle_stats_session",
    "handle_trace_by_id",
    "handle_trace_last",
    "handle_traces",
    "handle_v1_proxy",
    "lifespan",
    "persist_failed_request_metadata",
    "provider_from_url",
    "response_has_truncated_json",
    "run_async_proxy",
    "start_async_proxy_in_thread",
)


import asyncio
import gzip
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

import httpx
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp

from tokenpak.core import shared_json
from tokenpak.core._dlp_mode import _INVALID_DLP_MODE
from tokenpak.core.runtime._proxy_port import selected_port

from . import _compliance_route
from .circuit_breaker import provider_from_url
from .prompt_builder import apply_stable_cache_control, is_anthropic_messages_url
from .router import GOOGLE_PATHS
from .session_forecast_injection import scrub_request_body
from .upstream_retry import (
    UpstreamRetryPolicy,
    UpstreamTruncatedJSONError,
    _failure_message,
    _refusal_before,
    build_terminal_recovery_payload,
    client_headers,
    extract_tip_plan_id,
    persist_failed_request_metadata,
    response_has_truncated_json,
)
from .url_credentials import drop_google_key, error_text, take_google_key

if TYPE_CHECKING:
    from .server import PipelineTrace, ProxyServer


class _BackgroundTask(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PROXY_PORT = selected_port(strict=False)
MAX_CONCURRENCY = int(os.environ.get("TOKENPAK_CONCURRENCY", "200"))
HTTPX_POOL_SIZE = int(os.environ.get("TOKENPAK_HTTPX_POOL_SIZE", "100"))
HTTPX_TIMEOUT = float(os.environ.get("TOKENPAK_HTTPX_TIMEOUT", "300"))
INTERCEPT_HOSTS = {"api.anthropic.com", "api.openai.com", "chatgpt.com"}
ASYNC_UPSTREAM_CONCURRENCY = int(os.environ.get("TOKENPAK_UPSTREAM_CONCURRENCY", "3"))
ASYNC_UPSTREAM_ACQUIRE_TIMEOUT = float(os.environ.get("TOKENPAK_UPSTREAM_ACQUIRE_TIMEOUT", "30"))

# ---------------------------------------------------------------------------
# Module-level shared state (set by ProxyServer before uvicorn starts)
# ---------------------------------------------------------------------------

_proxy_server_ref: ProxyServer | None = None


def _ps() -> ProxyServer:
    """Return the ProxyServer instance (set before serving)."""
    if _proxy_server_ref is None:
        raise RuntimeError("AsyncProxyApp: ProxyServer not initialised")
    return _proxy_server_ref


# ---------------------------------------------------------------------------
# Shared async httpx client (created in lifespan)
# ---------------------------------------------------------------------------

_async_client: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    if _async_client is None:
        raise RuntimeError("AsyncProxyApp: httpx client not ready")
    return _async_client


# ---------------------------------------------------------------------------
# Async upstream concurrency limiter
# ---------------------------------------------------------------------------

_async_upstream_semaphores: dict[tuple[str, str], asyncio.BoundedSemaphore] = {}
_async_upstream_inflight: dict[tuple[str, str], int] = {}
_async_upstream_sem_lock = asyncio.Lock()


async def _get_async_upstream_semaphore(
    provider: str, session_key: str | None = None
) -> asyncio.BoundedSemaphore:
    key = (provider or "_unknown", session_key or "_shared")
    async with _async_upstream_sem_lock:
        sem = _async_upstream_semaphores.get(key)
        if sem is None:
            sem = asyncio.BoundedSemaphore(ASYNC_UPSTREAM_CONCURRENCY)
            _async_upstream_semaphores[key] = sem
            _async_upstream_inflight[key] = 0
        return sem


async def _async_upstream_inflight_delta(
    provider: str, delta: int, session_key: str | None = None
) -> int:
    key = (provider or "_unknown", session_key or "_shared")
    async with _async_upstream_sem_lock:
        count = max(0, _async_upstream_inflight.get(key, 0) + delta)
        if delta < 0 and count == 0:
            _async_upstream_inflight.pop(key, None)
            _async_upstream_semaphores.pop(key, None)
        else:
            _async_upstream_inflight[key] = count
        return count


async def _close_async_response(resp: object) -> None:
    """Close a real httpx response or a response-shaped test double.

    ``httpx.Response`` exposes an async close method.  A few maintained unit
    tests deliberately use lightweight response doubles whose ``close`` method
    is synchronous, so the retry path must retain that compatibility without
    assuming every response-shaped object is awaitable.
    """
    if isinstance(resp, httpx.Response):
        await resp.aclose()
        return

    close = getattr(resp, "close", None)
    if callable(close):
        close()


# ---------------------------------------------------------------------------
# Concurrency limiter middleware — backpressure / 503 when at capacity
# ---------------------------------------------------------------------------


class ConcurrencyLimiterMiddleware(BaseHTTPMiddleware):
    """Return HTTP 503 when MAX_CONCURRENCY in-flight requests are active."""

    def __init__(self, app: ASGIApp, max_concurrency: int = MAX_CONCURRENCY) -> None:
        super().__init__(app)
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._max = max_concurrency

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Management endpoints bypass the limit so /health always responds
        if request.url.path in ("/health", "/stats", "/stats/last", "/stats/session"):
            return await call_next(request)

        if not self._semaphore.locked() or self._semaphore._value > 0:  # noqa: SLF001
            async with self._semaphore:
                return await call_next(request)
        else:
            return JSONResponse(
                {
                    "error": {
                        "type": "overloaded",
                        "message": (
                            f"TokenPak proxy is at capacity ({self._max} concurrent requests). "
                            "Please retry in a moment."
                        ),
                    }
                },
                status_code=503,
                headers={"Retry-After": "1"},
            )


# ---------------------------------------------------------------------------
# Helper: should we intercept and log this request?
# ---------------------------------------------------------------------------


def _should_intercept(url: str) -> bool:
    return any(h in url for h in INTERCEPT_HOSTS)


def _is_messages_endpoint(url: str) -> bool:
    return any(endpoint in url for endpoint in ("/messages", "/chat/completions", "/responses"))


# ---------------------------------------------------------------------------
# Helper: estimate tokens from body
# ---------------------------------------------------------------------------


def _estimate_tokens(body: bytes) -> int:
    try:
        data = json.loads(body)
        total = 0
        messages = data.get("messages")
        if not isinstance(messages, list):
            messages = data.get("input", [])
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total += len(content) // 4
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and "text" in part:
                        total += len(part["text"]) // 4
        sys_content = data.get("system", "")
        if isinstance(sys_content, str):
            total += len(sys_content) // 4
        elif isinstance(sys_content, list):
            for part in sys_content:
                if isinstance(part, dict) and "text" in part:
                    total += len(part["text"]) // 4
        return total
    except Exception:
        return len(body) // 4


def _extract_response_tokens(body: bytes) -> int:
    try:
        usage = json.loads(body).get("usage", {})
        value = (
            usage.get("output_tokens")
            or usage.get("completion_tokens")
            or usage.get("total_tokens", 0)
        )
        return value if isinstance(value, int) else 0
    except Exception:
        return 0


def _parse_sse_tokens(sse_bytes: bytes) -> dict[str, int]:
    result = {"output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    try:
        for line in sse_bytes.decode("utf-8", errors="replace").split("\n"):
            line = line.strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                continue
            try:
                event = json.loads(data_str)
            except Exception:
                continue
            if event.get("type") == "message_start":
                usage = event.get("message", {}).get("usage", {})
                result["cache_read_input_tokens"] = usage.get("cache_read_input_tokens", 0)
                result["cache_creation_input_tokens"] = usage.get("cache_creation_input_tokens", 0)
            if event.get("type") == "message_delta":
                usage = event.get("usage", {})
                if "output_tokens" in usage:
                    result["output_tokens"] = usage["output_tokens"]
            # OpenAI-style
            if "usage" in event and "completion_tokens" in event.get("usage", {}):
                result["output_tokens"] = event["usage"]["completion_tokens"]
    except Exception:
        pass
    return result


def _build_forward_headers(request: Request, target_url: str) -> dict[str, str]:
    """Build headers to forward to the upstream provider."""
    from urllib.parse import urlparse

    from tokenpak.proxy.headers import _merge_repeated_header_items
    from tokenpak.proxy.tokenpak_guard.classifier import is_internal_header

    parsed = urlparse(target_url)
    skip = {
        "host",
        "proxy-connection",
        "proxy-authorization",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "accept-encoding",
    }
    headers = {
        k: v.strip(" \t")
        for k, v in _merge_repeated_header_items(request.headers)
        if k.lower() not in skip and not is_internal_header(k)
    }
    headers["host"] = parsed.netloc
    drop_google_key(headers, target_url)
    return headers


# ---------------------------------------------------------------------------
# Pipeline runner (runs sync pipeline in thread pool to avoid blocking)
# ---------------------------------------------------------------------------


def _client_headers(upstream_headers: httpx.Headers) -> MutableHeaders:
    """The headers of the provider that also fit the decoded body."""
    return MutableHeaders(
        raw=[
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in client_headers(upstream_headers)
        ]
    )


def _run_pipeline_sync(
    ps: ProxyServer,
    body: bytes,
    model: str,
    trace: PipelineTrace | None,
    target_url: str = "",
    *,
    route: str = "",
    byte_exact: bool = False,
) -> tuple[bytes, int, int, int]:
    """
    Run the synchronous compression/injection pipeline in a thread.
    Returns (new_body, sent_tokens, raw_tokens, protected_tokens).

    Byte-exact requests (Claude Code, Anthropic subscription OAuth, transparent
    mode, or unintercepted hosts) bypass both the request hook and cache-marker
    transforms completely so outbound bytes remain untouched.
    """
    if byte_exact or ps.request_hook is None:
        tokens = _estimate_tokens(body)
        return body, tokens, tokens, 0
    try:
        from . import _sdk_transforms
        from .capsule_integration import _ACTIVE_ROUTE, _BYTE_EXACT_REQUEST

        route_tok = _ACTIVE_ROUTE.set(route)
        exact_tok = _BYTE_EXACT_REQUEST.set(False)
        try:
            result = ps.request_hook(body, model, trace)
        finally:
            _ACTIVE_ROUTE.reset(route_tok)
            _BYTE_EXACT_REQUEST.reset(exact_tok)
        if is_anthropic_messages_url(target_url):
            _sdk_policy = _sdk_transforms.configured(route)
            if _sdk_policy.cache_markers is True:
                result = (_sdk_transforms.mark_cache(result[0]), *result[1:])
            elif _sdk_policy.cache_markers is None:
                result = (apply_stable_cache_control(result[0]), *result[1:])
        return result
    except Exception as exc:
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "tokenpak async: pipeline failed (%s: %s) — passthrough", type(exc).__name__, exc
        )
        tokens = _estimate_tokens(body)
        return body, tokens, tokens, 0


# ---------------------------------------------------------------------------
# Core forwarding logic (async)
# ---------------------------------------------------------------------------


async def _forward_request(request: Request, target_url: str) -> Response:
    """
    Forward an HTTP request to target_url via httpx.AsyncClient.
    Applies compression pipeline, records telemetry, returns Response.
    """
    refused = _compliance_route.refusal(request.headers)
    if refused is not None:
        error = {"type": _compliance_route.ERROR_TYPE, "message": refused}
        return JSONResponse({"error": error}, status_code=400)
    dlp_mode: str | None = None
    if os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0":
        try:
            from tokenpak.security.dlp import resolve_dlp_mode

            dlp_mode = resolve_dlp_mode(read_config_file=True)
        except Exception as exc:
            is_invalid = type(exc).__name__ == "InvalidDLPModeError"
            return JSONResponse(
                {
                    "error": {
                        "type": "dlp_invalid_mode" if is_invalid else "dlp_scan_error",
                        "message": (
                            _INVALID_DLP_MODE
                            if is_invalid
                            else "Request blocked: DLP scanner unavailable (fail-closed)."
                        ),
                    }
                },
                status_code=403,
            )
    ps = _ps()
    t0 = time.monotonic()
    target_url, google_key = take_google_key(target_url)

    should_log = _should_intercept(target_url)
    is_messages = _is_messages_endpoint(target_url)

    # Read and decode body (matching sync proxy Content-Encoding handling)
    raw_body = await request.body()
    decoded_request_encoding = False
    raw_content_encoding = request.headers.get("content-encoding", "")
    if raw_body and raw_content_encoding:
        from .request_body import BodyTooLarge, decode_body

        try:
            raw_body, decoded_request_encoding = decode_body(raw_body, raw_content_encoding)
        except BodyTooLarge as exc:
            return JSONResponse(
                {"error": {"type": "request_too_large", "message": str(exc)}},
                status_code=413,
            )
        except ValueError:
            return JSONResponse(
                {
                    "error": {
                        "type": "unsupported_request_encoding",
                        "message": (
                            "TokenPak could not decode the compressed request body. "
                            "Reinstall TokenPak or send identity, gzip, or zstd content."
                        ),
                    }
                },
                status_code=415,
            )
    body = scrub_request_body(raw_body)
    request_id = request.headers.get("x-request-id") or str(uuid.uuid4())[:8]
    retry_policy = UpstreamRetryPolicy.from_env(
        body=body,
        headers=dict(request.headers),
        target_url=target_url,
        method=request.method,
    )
    tip_plan_id = extract_tip_plan_id(dict(request.headers), body, request_id)

    # Check request size against thresholds (monitoring)
    try:
        from tokenpak.telemetry.monitoring.request_size import get_monitor

        monitor = get_monitor()
        # Extract session ID from headers if available
        session_id = request.headers.get("X-Session-ID", None)
        size_alert = monitor.check_request_size(len(body), session_id=session_id)
        telemetry_events = getattr(ps, "telemetry_events", None)
        if size_alert and telemetry_events:
            # Log alert to telemetry
            telemetry_events.append(
                {
                    "type": "request_size_alert",
                    "timestamp": datetime.now().isoformat(),
                    "level": size_alert.level.value,
                    "size_bytes": size_alert.size_bytes,
                    "message": size_alert.message,
                    "session_id": session_id,
                }
            )
    except Exception:
        # Silently ignore monitoring errors
        pass

    model = "unknown"
    input_tokens = 0
    sent_input_tokens = 0
    protected_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    is_streaming = False

    # Pipeline trace
    trace = None
    if should_log and is_messages:
        # Import here to avoid circular imports
        try:
            from tokenpak.proxy.server import PipelineTrace

            trace = PipelineTrace(
                request_id=str(uuid.uuid4())[:8],
                timestamp=datetime.now().strftime("%H:%M:%S"),
            )
        except Exception:
            pass

    # Classify route and byte-preservation contract before running any body transform
    from .config import COMPILATION_MODE as _DEFAULT_COMP_MODE
    from .headers import _merge_repeated_header_items
    from .passthrough import _classify_route
    from .route_policy import is_byte_exact_request

    _req_headers = dict(_merge_repeated_header_items(request.headers))
    _route_class = _classify_route(request.url.path, _req_headers)
    _comp_mode = str(
        getattr(ps, "compilation_mode", None)
        or os.environ.get("TOKENPAK_COMPILATION_MODE")
        or os.environ.get("TOKENPAK_MODE")
        or _DEFAULT_COMP_MODE
    )
    _byte_exact = is_byte_exact_request(
        route=_route_class,
        headers=_req_headers,
        target_url=target_url,
        compilation_mode=_comp_mode,
        should_intercept_host=should_log,
    )

    # Route detection
    if should_log and is_messages and body:
        try:
            from tokenpak.proxy.router import ProviderRouter

            _router = ProviderRouter()
            route = _router.route(target_url, dict(request.headers), body)
            model = route.model
        except Exception:
            pass

        input_tokens = _estimate_tokens(body)

        try:
            is_streaming = json.loads(body).get("stream", False)
        except Exception:
            pass

        # Google streaming is signalled by URL, not body: path contains
        # streamGenerateContent or query param ?alt=sse.
        if not is_streaming and ("streamGenerateContent" in target_url or "alt=sse" in target_url):
            is_streaming = True

        from functools import partial as _partial

        # Run pipeline in thread pool (sync code, must not block event loop)
        (
            body,
            sent_input_tokens,
            input_tokens,
            protected_tokens,
        ) = await asyncio.get_event_loop().run_in_executor(
            None,
            _partial(
                _run_pipeline_sync,
                ps,
                body,
                model,
                trace,
                target_url,
                route=_route_class,
                byte_exact=_byte_exact,
            ),
        )

    if sent_input_tokens == 0:
        sent_input_tokens = input_tokens

    # Outbound DLP scan before forwarding (honors validated config/env mode).
    if dlp_mode is not None and body:
        try:
            from tokenpak.security.dlp import (
                DLPScanner,
                _key_refusal,
                _warn_findings,
            )

            scanner = DLPScanner(mode=dlp_mode)
            encoding = shared_json.encoding(body)
            try:
                decoded = body.decode(encoding)
                valid_utf8 = True
            except UnicodeDecodeError:
                valid_utf8 = False
                decoded = body.decode(encoding, errors="replace")
            if dlp_mode == "warn":
                findings = scanner.scan_request_text(decoded)
                if findings:
                    _warn_findings(
                        logging.getLogger(__name__),
                        findings,
                        hint=" (async proxy warn mode)",
                    )
            elif dlp_mode == "redact":
                if not valid_utf8:
                    return JSONResponse(
                        {
                            "error": {
                                "type": "dlp_block",
                                "message": (
                                    "Request blocked by outbound DLP scanner: non-UTF-8 "
                                    "request body cannot be safely redacted."
                                ),
                            }
                        },
                        status_code=403,
                    )
                redacted, remaining = scanner._redact_and_check(decoded)
                # An address in a name stays only where the request can change.
                remaining = remaining or scanner.scan_request_text(
                    redacted, _redacted=not _byte_exact
                )
                if remaining:
                    return JSONResponse(
                        {
                            "error": {
                                "type": "dlp_block",
                                "message": (
                                    "Request blocked by outbound DLP scanner: secret could not "
                                    "be safely redacted."
                                ),
                                "rule_ids": sorted({f.rule_id for f in remaining}),
                            }
                        },
                        status_code=403,
                    )
                if redacted != decoded:
                    body = redacted.encode("utf-8")
            else:
                findings = scanner.scan_request_text(decoded)
                refused, hint = scanner._refusals(decoded, findings)
                if not refused:
                    _warn_findings(logging.getLogger(__name__), findings, hint=hint)
                else:
                    _warn_findings(
                        logging.getLogger(__name__),
                        findings,
                        action="detected on async proxy; request blocked",
                    )
                    return JSONResponse(
                        {
                            "error": {
                                "type": "dlp_block",
                                "message": (
                                    _key_refusal(refused)
                                    if dlp_mode == "block-keys"
                                    else "Request blocked by outbound DLP scanner: secret "
                                    "detected under TOKENPAK_DLP_MODE=block."
                                ),
                                "rule_ids": sorted({f.rule_id for f in refused}),
                            }
                        },
                        status_code=403,
                    )
        except Exception:
            if dlp_mode != "warn":
                return JSONResponse(
                    {
                        "error": {
                            "type": "dlp_scan_error",
                            "message": (
                                f"Request blocked: outbound DLP scanner failed while "
                                f"TOKENPAK_DLP_MODE={dlp_mode} is active (fail-closed)."
                            ),
                        }
                    },
                    status_code=403,
                )

    # Build forward headers
    fwd_headers = _build_forward_headers(request, target_url)
    if decoded_request_encoding:
        for hdr_key in [k for k in fwd_headers if k.lower() in {"content-encoding", "content-md5"}]:
            del fwd_headers[hdr_key]
    if google_key and not fwd_headers.get("x-goog-api-key"):
        fwd_headers["x-goog-api-key"] = google_key
    if body is not None:
        fwd_headers["content-length"] = str(len(body))

    output_tokens = 0
    client = _client()
    stream_response_owns_slot = False
    slot_acquired = False
    sem_provider = provider_from_url(target_url)
    session_key = (
        request.headers.get("x-tokenpak-session-id")
        or request.headers.get("x-session-id")
        or request.headers.get("x-correlation-id")
    )
    if not session_key and request.client is not None:
        session_key = f"{request.client.host}:{request.client.port}"

    upstream_sem = await _get_async_upstream_semaphore(sem_provider, session_key)
    try:
        await asyncio.wait_for(
            upstream_sem.acquire(),
            timeout=ASYNC_UPSTREAM_ACQUIRE_TIMEOUT,
        )
        slot_acquired = True
        await _async_upstream_inflight_delta(sem_provider, +1, session_key)
    except asyncio.TimeoutError:
        return JSONResponse(
            {
                "error": {
                    "type": "upstream_concurrency_exhausted",
                    "message": (
                        f"Too many concurrent requests to '{sem_provider}' "
                        f"(>{ASYNC_UPSTREAM_CONCURRENCY} in flight). Retry shortly."
                    ),
                    "hint": (
                        "Raise TOKENPAK_UPSTREAM_CONCURRENCY or reduce the "
                        "number of concurrent companion sessions."
                    ),
                }
            },
            status_code=503,
            headers={"Retry-After": "5"},
        )

    # The answer to the current send, while it is not complete. It is no part of the
    # exception, because an error while closing can replace the first one.
    answer: httpx.Response | None = None
    try:
        if is_streaming:
            # ── SSE streaming path ────────────────────────────────────────
            stream_cm = None
            upstream = None

            for attempt in range(retry_policy.max_attempts):
                try:
                    stream_cm = client.stream(
                        request.method,
                        target_url,
                        content=body,
                        headers=fwd_headers,
                        timeout=HTTPX_TIMEOUT,
                    )
                    upstream = await stream_cm.__aenter__()
                    retry_decision = retry_policy.retry_for_response(
                        upstream.status_code,
                        upstream.headers,
                        attempt,
                        stream_started=False,
                    )
                    if retry_decision.should_retry:
                        try:
                            async for _ in upstream.aiter_bytes(chunk_size=4096):
                                pass
                        finally:
                            await stream_cm.__aexit__(None, None, None)
                        await asyncio.sleep(retry_decision.delay_seconds)
                        stream_cm = None
                        upstream = None
                        continue
                    if upstream.status_code in (429, 503):
                        await upstream.aread()
                    break
                except retry_policy.retryable_exceptions as stream_exc:
                    answer = upstream
                    if stream_cm is not None:
                        try:
                            await stream_cm.__aexit__(
                                type(stream_exc),
                                stream_exc,
                                stream_exc.__traceback__,
                            )
                        except Exception:
                            pass
                    retry_decision = retry_policy.retry_for_exception(
                        stream_exc,
                        attempt,
                        stream_started=False,
                        answer=answer,
                    )
                    if not retry_decision.should_retry:
                        refusal = _refusal_before(answer)
                        if refusal is None:
                            raise
                        return Response(
                            content=refusal.content,
                            status_code=refusal.status_code,
                            headers=_client_headers(refusal.headers),
                        )
                    await asyncio.sleep(retry_decision.delay_seconds)
                    stream_cm = None
                    upstream = None
                    continue

            if stream_cm is None or upstream is None:
                raise httpx.ReadError("Upstream stream did not open")

            resp_headers = _client_headers(upstream.headers)

            async def _inner_stream() -> AsyncIterator[bytes]:
                nonlocal output_tokens, cache_read_tokens, cache_creation_tokens
                _buf = bytearray()
                try:
                    async for chunk in upstream.aiter_bytes(chunk_size=4096):
                        if chunk:
                            _buf.extend(chunk)
                            yield chunk
                    if should_log and is_messages and _buf:
                        usage = _parse_sse_tokens(bytes(_buf))
                        output_tokens = usage["output_tokens"]
                        cache_read_tokens = usage["cache_read_input_tokens"]
                        cache_creation_tokens = usage["cache_creation_input_tokens"]
                    # Record telemetry after stream
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    _record_telemetry(
                        ps,
                        trace,
                        model,
                        input_tokens,
                        sent_input_tokens,
                        output_tokens,
                        protected_tokens,
                        cache_read_tokens,
                        cache_creation_tokens,
                        latency_ms,
                        upstream.status_code,
                    )
                except httpx.HTTPError as stream_exc:
                    with ps._session_lock:
                        ps.session["errors"] += 1
                    persist_failed_request_metadata(
                        request_id=request_id,
                        tip_plan_id=tip_plan_id,
                        target_url=target_url,
                        method=request.method,
                        headers=fwd_headers,
                        body=body,
                        stream_started=True,
                        recovery_status="terminally_failed",
                        error_type=type(stream_exc).__name__,
                        error_message=str(stream_exc),
                    )
                    payload = build_terminal_recovery_payload(
                        request_id=request_id,
                        tip_plan_id=tip_plan_id,
                        error_type="upstream_stream_terminal_failure",
                        message=_failure_message(
                            stream_exc, retry_policy.outcome_unknown(stream_exc, upstream)
                        ),
                        stream_started=True,
                    )
                    # Text behind a body that is compressed or damaged helps no client.
                    if "content-encoding" not in resp_headers and not isinstance(
                        stream_exc, httpx.DecodingError
                    ):
                        yield (
                            b"\n\nevent: error\ndata: "
                            + json.dumps(payload, sort_keys=True).encode()
                            + b"\n\n"
                        )
                finally:
                    try:
                        await stream_cm.__aexit__(None, None, None)
                    except httpx.HTTPError:
                        pass  # The client has the answer or the error already.
                    finally:
                        upstream_sem.release()
                        await _async_upstream_inflight_delta(
                            sem_provider,
                            -1,
                            session_key,
                        )

            response = StreamingResponse(
                _inner_stream(),
                status_code=upstream.status_code,
                headers=resp_headers,
                media_type=None if upstream.status_code >= 400 else "text/event-stream",
            )
            response.headers["X-Accel-Buffering"] = "no"
            response.headers["Cache-Control"] = "no-cache"
            response.headers["Access-Control-Allow-Origin"] = "*"
            stream_response_owns_slot = True
            return response

        else:
            # ── Non-streaming path ────────────────────────────────────────
            resp = None
            for attempt in range(retry_policy.max_attempts):
                answer = None
                try:
                    # In two steps, because the status counts also when the body breaks off.
                    async with client.stream(
                        request.method,
                        target_url,
                        content=body,
                        headers=fwd_headers,
                        timeout=HTTPX_TIMEOUT,
                    ) as answer:
                        await answer.aread()
                    resp, answer = answer, None
                    retry_decision = retry_policy.retry_for_response(
                        resp.status_code,
                        resp.headers,
                        attempt,
                        stream_started=False,
                    )
                    if retry_decision.should_retry:
                        await _close_async_response(resp)
                        await asyncio.sleep(retry_decision.delay_seconds)
                        continue
                    if response_has_truncated_json(
                        resp.status_code,
                        resp.headers,
                        resp.content,
                    ):
                        retry_decision = retry_policy.retry_for_truncated_json(
                            attempt,
                            stream_started=False,
                        )
                        if retry_decision.should_retry:
                            await _close_async_response(resp)
                            await asyncio.sleep(retry_decision.delay_seconds)
                            continue
                        raise UpstreamTruncatedJSONError(
                            "Upstream returned truncated JSON before response bytes were sent"
                        )
                    break
                except retry_policy.retryable_exceptions as nonstream_exc:
                    retry_decision = retry_policy.retry_for_exception(
                        nonstream_exc,
                        attempt,
                        stream_started=False,
                        answer=answer,
                    )
                    if not retry_decision.should_retry:
                        resp = _refusal_before(answer)
                        if resp is None:
                            raise
                        break
                    await asyncio.sleep(retry_decision.delay_seconds)
                    continue

            assert resp is not None
            resp_body = resp.content

            if should_log and is_messages:
                body_for_metrics = resp_body
                if "gzip" in resp.headers.get("content-encoding", ""):
                    try:
                        body_for_metrics = gzip.decompress(resp_body)
                    except Exception:
                        pass
                output_tokens = _extract_response_tokens(body_for_metrics)
                try:
                    usage = json.loads(body_for_metrics).get("usage", {})
                    cache_read_tokens = usage.get("cache_read_input_tokens", 0)
                    cache_creation_tokens = usage.get("cache_creation_input_tokens", 0)
                except Exception:
                    pass

            latency_ms = int((time.monotonic() - t0) * 1000)
            _record_telemetry(
                ps,
                trace,
                model,
                input_tokens,
                sent_input_tokens,
                output_tokens,
                protected_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                latency_ms,
                resp.status_code,
            )

            resp_headers = _client_headers(resp.headers)
            resp_headers["Access-Control-Allow-Origin"] = "*"
            return Response(
                content=resp_body,
                status_code=resp.status_code,
                headers=resp_headers,
            )

    except Exception as exc:
        with ps._session_lock:
            ps.session["errors"] += 1
        exc_type, exc_text = type(exc).__name__, error_text(exc)
        outcome_unknown = retry_policy.outcome_unknown(exc, answer)
        if retry_policy.is_retryable_exception(exc) or outcome_unknown:
            persist_failed_request_metadata(
                request_id=request_id,
                tip_plan_id=tip_plan_id,
                target_url=target_url,
                method=request.method,
                headers=fwd_headers,
                body=body,
                stream_started=False,
                recovery_status="terminally_failed",
                error_type=exc_type,
                error_message=exc_text,
            )
            payload = build_terminal_recovery_payload(
                request_id=request_id,
                tip_plan_id=tip_plan_id,
                error_type="upstream_terminal_failure",
                message=_failure_message(exc, outcome_unknown),
                stream_started=False,
            )
            return JSONResponse(payload, status_code=502)
        logging.getLogger(__name__).warning("proxy error: %s: %s", exc_type, exc_text)
        return JSONResponse(
            {
                "error": {
                    "type": "proxy_error",
                    "message": f"Unexpected proxy error ({exc_type}).",
                    "hint": "Run `tokenpak doctor` for diagnostics.",
                }
            },
            status_code=502,
        )
    finally:
        if slot_acquired and not stream_response_owns_slot:
            upstream_sem.release()
            await _async_upstream_inflight_delta(sem_provider, -1, session_key)


def _record_telemetry(
    ps: ProxyServer,
    trace: PipelineTrace | None,
    model: str,
    input_tokens: int,
    sent_input_tokens: int,
    output_tokens: int,
    protected_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    latency_ms: int,
    status_code: int = 200,
) -> None:
    """Record telemetry for a completed request. Thread-safe."""
    if input_tokens == 0:
        return
    try:
        from tokenpak.proxy.router import estimate_cost

        cost = estimate_cost(
            model, sent_input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
        )
        cost_without = estimate_cost(
            model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
        )
        saved = max(0, input_tokens - sent_input_tokens)
        cost_saved = max(0.0, cost_without - cost)

        with ps._session_lock:
            ps.session["requests"] += 1
            if not 200 <= status_code <= 299:
                # The provider processed and charged nothing.
                ps.session["refused_requests"] += 1
            else:
                ps.session["input_tokens"] += input_tokens
                ps.session["sent_input_tokens"] += sent_input_tokens
                ps.session["saved_tokens"] += saved
                ps.session["protected_tokens"] += protected_tokens
                ps.session["output_tokens"] += output_tokens
                ps.session["cost"] += cost
                ps.session["cost_saved"] += cost_saved
                ps.session["cache_read_tokens"] += cache_read_tokens
                ps.session["cache_creation_tokens"] += cache_creation_tokens

        if input_tokens > 0:
            ratio = round(saved / input_tokens, 4)
            with ps._compression_lock:
                ps._compression_ratios.append(ratio)
            try:
                ps.compression_stats.record_compression(
                    model=model,
                    tokens_in=input_tokens,
                    tokens_out=output_tokens,
                    ratio=ratio,
                    latency_ms=latency_ms,
                    status="ok",
                )
            except Exception:
                pass

        if trace is not None:
            trace.model = model
            trace.input_tokens = input_tokens
            trace.output_tokens = output_tokens
            trace.tokens_saved = saved
            trace.cost_saved = cost_saved
            trace.total_cost = cost
            trace.duration_ms = latency_ms
            trace.status = "complete"
            ps.trace_storage.store(trace)

        with ps._last_lock:
            ps._last_request = {
                "request_id": trace.request_id if trace else "?",
                "timestamp": datetime.now().isoformat(),
                "model": model,
                "input_tokens_raw": input_tokens,
                "input_tokens_sent": sent_input_tokens,
                "output_tokens": output_tokens,
                "tokens_saved": saved,
                "cost_saved": round(cost_saved, 6),
                "percent_saved": round(saved / input_tokens * 100, 1) if input_tokens else 0.0,
            }
    except Exception:
        pass  # telemetry must never break the proxy


# ---------------------------------------------------------------------------
# Management endpoint handlers
# ---------------------------------------------------------------------------


async def handle_health(request: Request) -> JSONResponse:
    return JSONResponse(_ps().health())


async def handle_stats(request: Request) -> JSONResponse:
    return JSONResponse(_ps().stats())


async def handle_stats_last(request: Request) -> JSONResponse:
    return JSONResponse(_ps().last_request_stats())


async def handle_stats_session(request: Request) -> JSONResponse:
    return JSONResponse(_ps().session_stats())


async def handle_traces(request: Request) -> JSONResponse:
    traces = _ps().trace_storage.get_all()
    return JSONResponse({"traces": [t.to_dict() for t in traces], "count": len(traces)})


async def handle_trace_last(request: Request) -> JSONResponse:
    trace = _ps().trace_storage.get_last()
    if trace:
        return JSONResponse(trace.to_dict())
    return JSONResponse({"error": "no_traces"})


async def handle_trace_by_id(request: Request) -> JSONResponse:
    rid = request.path_params["request_id"]
    trace = _ps().trace_storage.get_by_id(rid)
    if trace:
        return JSONResponse(trace.to_dict())
    return JSONResponse({"error": "not_found", "request_id": rid}, status_code=404)


async def handle_degradation(request: Request) -> JSONResponse:
    from tokenpak.proxy.degradation import get_degradation_tracker

    return JSONResponse(get_degradation_tracker().summary())


async def handle_circuit_breakers(request: Request) -> JSONResponse:
    from tokenpak.proxy.circuit_breaker import get_circuit_breaker_registry

    registry = get_circuit_breaker_registry()
    return JSONResponse(
        {
            "enabled": registry.enabled,
            "circuit_breakers": registry.all_statuses(),
        }
    )


async def handle_sessions(request: Request) -> JSONResponse:
    from tokenpak.dashboard.session_filter import FilterParams

    qs = request.url.query
    try:
        params = FilterParams.from_query_string(qs)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": "invalid_params", "detail": str(exc)}, status_code=400)
    ps = _ps()
    sf = ps.session_filter
    result = sf.query(params)
    result["models"] = sf.distinct_models()
    return JSONResponse(result)


async def handle_export_csv(request: Request) -> Response:
    from tokenpak.dashboard.export_api import ExportAPI

    ps = _ps()
    raw_body = await request.body()
    traces = [t.to_dict() for t in ps.trace_storage.get_all()]
    stats = ps.session_stats()
    body, status, headers = ExportAPI.handle(raw_body=raw_body, traces=traces, session_stats=stats)
    return Response(content=body, status_code=status, headers=headers)


# ---------------------------------------------------------------------------
# Generic proxy handler (full URL forwarding)
# ---------------------------------------------------------------------------


async def handle_proxy(request: Request) -> Response:
    """Handle requests where the path is a full URL (forward proxy mode)."""
    target_url = str(request.url)
    # For forward proxy, path already contains full URL
    path = request.url.path
    if path.startswith("http://") or path.startswith("https://"):
        target_url = path
        if request.url.query:
            target_url += "?" + request.url.query
    return await _forward_request(request, target_url)


async def handle_v1_proxy(request: Request) -> Response:
    """Handle /v1/* paths — reverse proxy to the appropriate provider."""
    from tokenpak.proxy.router import ProviderRouter

    router = ProviderRouter()
    path = request.url.path
    query = request.url.query
    full_path = path + ("?" + query if query else "")
    try:
        route = router.route(full_path, dict(request.headers))
        target_url = route.full_url
    except Exception:
        # Fallback: route to Anthropic
        target_url = "https://api.anthropic.com" + path
    return await _forward_request(request, target_url)


async def handle_not_found(request: Request, exc: Exception | None = None) -> JSONResponse:
    return JSONResponse({"error": "not_found", "path": request.url.path}, status_code=404)


# ---------------------------------------------------------------------------
# Lifespan — create/destroy the shared httpx.AsyncClient
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    """ASGI lifespan: spin up httpx.AsyncClient on startup, close on shutdown."""
    global _async_client
    limits = httpx.Limits(
        max_connections=HTTPX_POOL_SIZE,
        max_keepalive_connections=HTTPX_POOL_SIZE // 2,
        keepalive_expiry=30.0,
    )
    _async_client = httpx.AsyncClient(
        limits=limits,
        timeout=httpx.Timeout(HTTPX_TIMEOUT, connect=30.0),
        follow_redirects=False,
        verify=True,
    )

    # ---- Background tasks: cooldown auto-clear + OAuth auto-refresh --------
    # Controlled by config keys: auth.auto_clear_cooldowns / auth.oauth_auto_refresh
    _cooldown_clearer: _BackgroundTask | None = None
    _oauth_refresher: _BackgroundTask | None = None
    try:
        from tokenpak.core.config import get_config

        cfg = get_config()
        auth_cfg = cfg.get("auth", {}) if isinstance(cfg.get("auth"), dict) else {}
        cooldown_enabled = auth_cfg.get("auto_clear_cooldowns", True)
        oauth_enabled = auth_cfg.get("oauth_auto_refresh", True)

        if cooldown_enabled:
            from tokenpak.core.auth.cooldown_manager import BackgroundCooldownClearer

            _cooldown_clearer = BackgroundCooldownClearer(interval=60, enabled=True)
            await _cooldown_clearer.start()

        if oauth_enabled:
            from tokenpak.core.auth.oauth_manager import BackgroundOAuthRefresher

            _oauth_refresher = BackgroundOAuthRefresher(interval=300, enabled=True)
            await _oauth_refresher.start()

    except Exception as _bg_exc:
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "lifespan: could not start background tasks: %s", _bg_exc
        )

    try:
        yield
    finally:
        # Shut down background tasks cleanly
        if _cooldown_clearer:
            await _cooldown_clearer.stop()
        if _oauth_refresher:
            await _oauth_refresher.stop()
        if _async_client is not None:
            await _async_client.aclose()
        _async_client = None


# ---------------------------------------------------------------------------
# ASGI application factory
# ---------------------------------------------------------------------------


def create_async_app(proxy_server: ProxyServer) -> Starlette:
    """
    Create the Starlette ASGI app, wired to the given ProxyServer instance.

    .. deprecated:: 1.38.0
        ``tokenpak.proxy.server_async`` is quarantined and scheduled for removal
        in a future major release. Use the synchronous proxy via ``start_proxy()`` /
        ``tokenpak serve``.

    All management state is shared through the proxy_server reference.
    """
    import warnings

    warnings.warn(
        "tokenpak.proxy.server_async.create_async_app() is deprecated and "
        "quarantined (scheduled for removal in a future major release); use "
        "start_proxy() / 'tokenpak serve' instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    global _proxy_server_ref
    _proxy_server_ref = proxy_server

    routes = [
        # Management endpoints
        Route("/health", handle_health, methods=["GET"]),
        Route("/stats", handle_stats, methods=["GET"]),
        Route("/stats/last", handle_stats_last, methods=["GET"]),
        Route("/stats/session", handle_stats_session, methods=["GET"]),
        Route("/traces", handle_traces, methods=["GET"]),
        Route("/trace/last", handle_trace_last, methods=["GET"]),
        Route("/trace/{request_id}", handle_trace_by_id, methods=["GET"]),
        Route("/degradation", handle_degradation, methods=["GET"]),
        Route("/circuit-breakers", handle_circuit_breakers, methods=["GET"]),
        # Session filter
        Route("/v1/sessions", handle_sessions, methods=["GET"]),
        # Export
        Route("/v1/export/csv", handle_export_csv, methods=["POST"]),
        # Reverse proxy (all /v1/* paths, and the paths of the Gemini API)
        *(
            Route(
                prefix + "{path:path}",
                handle_v1_proxy,
                methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
            )
            for prefix in ("/v1/", *GOOGLE_PATHS)
        ),
    ]

    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        exception_handlers={404: handle_not_found},
    )

    # Add backpressure middleware
    app.add_middleware(ConcurrencyLimiterMiddleware, max_concurrency=MAX_CONCURRENCY)

    return app


# ---------------------------------------------------------------------------
# CONNECT tunnel handler (asyncio TCP level)
# ---------------------------------------------------------------------------


async def _handle_connect_tunnel(
    host: str, port: int, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
) -> None:
    """
    Handle an HTTP CONNECT tunnel request by bridging client ↔ remote TCP.
    Called from the custom TCP server when CONNECT is detected.
    """
    from .server import _FORWARD_PROVIDER_DOMAINS, _host_in_domains, _normalize_policy_host

    known_provider = _host_in_domains(_normalize_policy_host(host), _FORWARD_PROVIDER_DOMAINS)
    if known_provider and _compliance_route.refusal(None) is not None:
        client_writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return
    try:
        remote_reader, remote_writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=30
        )
    except Exception as exc:
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    # Send 200 Connection Established
    client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await client_writer.drain()

    # Bridge bidirectionally until one side closes
    async def relay(src_reader: asyncio.StreamReader, dst_writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await src_reader.read(65536)
                if not data:
                    break
                dst_writer.write(data)
                await dst_writer.drain()
        except Exception:
            pass
        finally:
            try:
                dst_writer.close()
            except Exception:
                pass

    await asyncio.gather(
        relay(client_reader, remote_writer),
        relay(remote_reader, client_writer),
        return_exceptions=True,
    )


# ---------------------------------------------------------------------------
# Custom TCP server that handles CONNECT + delegates HTTP to uvicorn
# ---------------------------------------------------------------------------


class _AsyncTCPProxy:
    """
    Lightweight asyncio TCP server that sits in front of uvicorn.

    For CONNECT requests: performs the tunnel directly (no ASGI involved).
    For all other HTTP: delegates to uvicorn's port by internal connection.
    This preserves CONNECT support while using Starlette for everything else.
    """

    def __init__(self, host: str, port: int, uvicorn_port: int) -> None:
        self.host = host
        self.port = port
        self.uvicorn_port = uvicorn_port
        self._server: asyncio.AbstractServer | None = None

    async def _handle_connection(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        try:
            # Read the first line to detect CONNECT
            first_line = await asyncio.wait_for(client_reader.readline(), timeout=30)
        except Exception:
            client_writer.close()
            return

        parts = first_line.decode("latin-1", errors="replace").strip().split()
        if len(parts) >= 2 and parts[0].upper() == "CONNECT":
            # CONNECT host:port HTTP/1.1
            target = parts[1]
            host, _, port_str = target.partition(":")
            port = int(port_str) if port_str.isdigit() else 443
            # Drain the headers (CONNECT has no body, only headers)
            while True:
                header_line = await client_reader.readline()
                if header_line in (b"\r\n", b"\n", b""):
                    break
            await _handle_connect_tunnel(host, port, client_reader, client_writer)
        else:
            # Non-CONNECT: forward to uvicorn via local TCP
            try:
                uv_reader, uv_writer = await asyncio.open_connection("127.0.0.1", self.uvicorn_port)
                uv_writer.write(first_line)
                await uv_writer.drain()

                async def relay_c_to_uv() -> None:
                    try:
                        while True:
                            data = await client_reader.read(65536)
                            if not data:
                                break
                            uv_writer.write(data)
                            await uv_writer.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            uv_writer.close()
                        except Exception:
                            pass

                async def relay_uv_to_c() -> None:
                    try:
                        while True:
                            data = await uv_reader.read(65536)
                            if not data:
                                break
                            client_writer.write(data)
                            await client_writer.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            client_writer.close()
                        except Exception:
                            pass

                await asyncio.gather(relay_c_to_uv(), relay_uv_to_c(), return_exceptions=True)
            except Exception:
                try:
                    client_writer.close()
                except Exception:
                    pass

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_connection, self.host, self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()


# ---------------------------------------------------------------------------
# Async proxy runner (called from ProxyServer.start_async())
# ---------------------------------------------------------------------------


async def run_async_proxy(
    proxy_server: ProxyServer,
    host: str = "127.0.0.1",
    port: int = PROXY_PORT,
    shutdown_event: asyncio.Event | None = None,
) -> None:
    """
    Run the async proxy: uvicorn (ASGI) on an internal port + asyncio TCP server
    on the public port (with CONNECT handling).

    Uses uvicorn on an internal port so CONNECT can be handled at TCP level
    without uvicorn's involvement.
    """
    import warnings

    warnings.warn(
        "tokenpak.proxy.server_async.run_async_proxy() is deprecated and may be "
        "removed in a future major release; use tokenpak.proxy.server.ProxyServer.",
        DeprecationWarning,
        stacklevel=2,
    )
    import uvicorn

    # uvicorn listens on an internal port; TCP proxy bridges public port → uvicorn
    uvicorn_port = port + 1000  # e.g. 9766 if public port is 8766
    # Check if internal port is available; if not, use direct mode (no CONNECT support)
    _use_tcp_proxy = True
    import socket as _socket

    try:
        _sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _sock.bind(("127.0.0.1", uvicorn_port))
        _sock.close()
    except OSError:
        # Internal port not available — run uvicorn directly on public port (no CONNECT)
        _use_tcp_proxy = False
        uvicorn_port = port

    app = create_async_app(proxy_server)

    config = uvicorn.Config(
        app,
        host="127.0.0.1" if _use_tcp_proxy else host,
        port=uvicorn_port,
        log_level="warning",
        access_log=False,
        loop="asyncio",
        http="h11",
        workers=1,  # single worker; concurrency via async
        timeout_keep_alive=75,
        timeout_graceful_shutdown=int(proxy_server.shutdown_timeout),
    )

    class _TokenPakUvicornServer(uvicorn.Server):
        """Uvicorn server whose lifecycle is governed by ``ProxyServer``."""

        def install_signal_handlers(self) -> None:
            return

    server = _TokenPakUvicornServer(config)

    tasks = [asyncio.create_task(server.serve())]

    # Start TCP proxy on public port if using dual-port mode
    tcp_proxy = None
    if _use_tcp_proxy:
        tcp_proxy = _AsyncTCPProxy(host, port, uvicorn_port)
        await tcp_proxy.start()

    print(
        f"TokenPak async proxy: public={host}:{port} "
        f"internal=127.0.0.1:{uvicorn_port} "
        f"concurrency={MAX_CONCURRENCY} pool={HTTPX_POOL_SIZE}"
    )

    # Wait for shutdown signal
    if shutdown_event:
        await shutdown_event.wait()
        server.should_exit = True
        if tcp_proxy:
            await tcp_proxy.stop()

    await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# Thread-based entry point (called from ProxyServer.start())
# ---------------------------------------------------------------------------


def start_async_proxy_in_thread(
    proxy_server: ProxyServer,
    host: str = "127.0.0.1",
    port: int = PROXY_PORT,
    shutdown_event: threading.Event | None = None,
) -> threading.Thread:
    """
    Start the async proxy in a daemon thread with its own event loop.
    Returns the thread (already started).

    ``shutdown_event`` is a threading.Event; when set, graceful shutdown begins.
    """
    _loop_ready = threading.Event()
    _loop: asyncio.AbstractEventLoop | None = None
    _async_shutdown: asyncio.Event | None = None

    def _run() -> None:
        nonlocal _loop, _async_shutdown
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _loop = loop

        _async_shutdown = asyncio.Event()

        # Signal the outer thread that the loop is ready
        _loop_ready.set()

        # Monitor threading.Event in a background coroutine
        async def _watch_shutdown() -> None:
            while shutdown_event and not shutdown_event.is_set():
                await asyncio.sleep(0.5)
            if _async_shutdown:
                _async_shutdown.set()

        async def _main() -> None:
            await asyncio.gather(
                run_async_proxy(proxy_server, host, port, _async_shutdown),
                _watch_shutdown(),
                return_exceptions=True,
            )

        loop.run_until_complete(_main())
        loop.close()

    t = threading.Thread(target=_run, daemon=True, name="tokenpak-async-proxy")
    t.start()
    _loop_ready.wait(timeout=5)  # wait for loop to initialise
    return t
