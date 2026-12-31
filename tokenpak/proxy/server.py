"""
TokenPak Proxy Server — Modular Architecture

HTTP proxy server for LLM API traffic. Routes requests through per-route
handling while keeping Claude Code request bodies byte-preserved. The built-in
default HTTP path does not invoke the legacy ``compact_request_body`` helper;
that helper runs only when an integration calls it explicitly.

This is the canonical modular proxy server. The monolith at repo root
(proxy.py) is being incrementally decomposed into this module tree.

Env vars (all optional):
    TOKENPAK_PORT          (default 8766)
    TOKENPAK_MODE          (default hybrid) — strict|hybrid|aggressive
    TOKENPAK_COMPACT       — compatibility-only; no default-HTTP consumer
    TOKENPAK_COMPACT_THRESHOLD_TOKENS — explicit compact-helper threshold
    TOKENPAK_DB            (default .tokenpak/monitor.db)
    NOTIFY_SOCKET          systemd sd_notify socket path (set by systemd, not TokenPak)

See tokenpak/proxy/route_policy.py for the per-route behavior matrix.
"""

from __future__ import annotations

__all__ = (
    "CLAUDE_CODE_HEADER_ALLOWLIST",
    "CacheMetrics",
    "CompressionStats",
    "ConnectionPool",
    "DegradationEventType",
    "ExportAPI",
    "FilterParams",
    "ForwardProxyHandler",
    "GracefulShutdown",
    "INTERCEPT_HOSTS",
    "LEGACY_HEADER_ALLOWLIST",
    "MAX_UPSTREAM_RETRIES",
    "PassthroughConfig",
    "PipelineTrace",
    "PoolConfig",
    "ProviderRouter",
    "ProxyServer",
    "RequestStats",
    "SessionFilter",
    "StageTrace",
    "TraceStorage",
    "UpstreamRetryPolicy",
    "UpstreamTruncatedJSONError",
    "auto_detect_upstream",
    "build_terminal_recovery_payload",
    "detect_platform",
    "estimate_cost",
    "extract_sse_tokens",
    "extract_tip_plan_id",
    "format_startup_report",
    "forward_headers",
    "get_circuit_breaker_registry",
    "get_degradation_tracker",
    "get_policy",
    "get_rate_limit_registry",
    "get_stats_footer_enabled",
    "get_upstream_inflight_snapshot",
    "log_request",
    "main",
    "normalize_upstream_error",
    "persist_failed_request_metadata",
    "provider_from_url",
    "render_footer_oneline",
    "response_has_truncated_json",
    "run_startup_checks",
    "start_proxy",
    "validate_auth",
)


import asyncio
import functools
import gzip
import io
import json
import logging
import os
import signal
import socket
import socketserver
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, cast
from urllib.parse import parse_qsl, urlparse

import httpx

from tokenpak import __version__ as _tokenpak_version
from tokenpak import (
    _json_output,
    _paths,  # scoped-home path resolver (honors TOKENPAK_HOME)
)
from tokenpak.cache.telemetry import CacheMetrics
from tokenpak.cache.telemetry import get_collector as _get_cache_collector
from tokenpak.core import _machine_name, shared_json
from tokenpak.core._dlp_mode import _INVALID_DLP_MODE
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core.config import debug_log, get_stats_footer_enabled
from tokenpak.core.reasoning import REASONING_EFFORTS
from tokenpak.core.route_plan import (
    RouteExecutionReceipt,
    Transform,
    classify_observed_cache_window,
    write_session_cache_snapshot,
)
from tokenpak.core.runtime import _running_proxy
from tokenpak.dashboard.export_api import ExportAPI
from tokenpak.dashboard.session_filter import (
    FilterParams,
    SessionFilter,
)
from tokenpak.platform.process import on_stop_request, read_pid_file
from tokenpak.proxy.cache_stats import _get_cache_stats_by_window
from tokenpak.proxy.monitor import Monitor as _DbMonitor
from tokenpak.sdk.registry import detect_platform
from tokenpak.telemetry.collector import RequestStats
from tokenpak.telemetry.footer import render_footer_oneline
from tokenpak.telemetry.monitoring.request_logger import log_request
from tokenpak.telemetry.monitoring.request_logger import new_request_id as _new_request_id

from . import _compliance_route, _estimate_pairs, _model_gateway, _named_routes, _sdk_transforms
from . import creds_injection as _creds_injection_mod
from ._cache_attribution import cache_markers, cache_origin, price_request, whole_prompt
from ._dashboard_access import is_from_web_page as _is_from_web_page
from ._dashboard_access import refusal as _dashboard_refusal
from ._failed_send import Send, connection_ended, origin
from .capsule_integration import RequestHook
from .circuit_breaker import (
    get_circuit_breaker_registry,
    get_rate_limit_registry,
    is_startup_check,
    provider_from_url,
)
from .connection_pool import ConnectionPool, PoolConfig
from .creds_injection import (
    _client_has_credentials as _creds_client_has_credentials,
)
from .creds_injection import enabled as _creds_router_enabled
from .creds_injection import maybe_inject as _creds_router_inject
from .degradation import DegradationEventType, get_degradation_tracker
from .error_response import normalize_upstream_error, replacement_for_error
from .execution_ledger import (
    begin_plan as _execution_ledger_begin_plan,
)
from .execution_ledger import (
    check_restart_recovered_failure as _execution_ledger_check_restart_recovered_failure,
)
from .execution_ledger import (
    complete_plan as _execution_ledger_complete_plan,
)
from .execution_ledger import (
    fail_plan as _execution_ledger_fail_plan,
)
from .execution_ledger import (
    hash_request as _execution_ledger_hash_request,
)
from .execution_ledger import (
    recover_orphaned_plans as _execution_ledger_recover_orphaned_plans,
)
from .headers import (
    CLAUDE_CODE_HEADER_ALLOWLIST,
    _merge_repeated_header_items,
    filter_anthropic_headers,
    forward_headers,
)
from .memory_guard import create_memory_guard as _create_memory_guard
from .memory_guard import memory_guard_configuration_status as _memory_guard_configuration_status
from .passthrough import (
    LEGACY_HEADER_ALLOWLIST,
    PassthroughConfig,
    _classify_route,
    validate_auth,
)
from .prompt_builder import apply_stable_cache_control, is_anthropic_messages_url
from .provider_paths import (
    TOKEN_COUNT_SOURCE_HEADER,
    TOKEN_COUNTER_HEADER,
    _fitting_headers,
    _is_batch_target,
    _is_guarded_target,
    ambiguous_provider_path_error,
    has_explicit_vendor_signal,
    has_unsafe_short_path,
    is_dlp_scanned_target,
    is_model_inference_target,
    is_models_catalog_path,
    is_token_count_target,
    match_google_short_path,
    match_short_resource_path,
    method_not_allowed_error,
    provider_path_mismatch_error,
    resolve_count_tokens_mode,
    resource_stream_mode,
    unsupported_codex_path_error,
    unsupported_path_error,
)
from .proxy_auth import (
    _is_proxy_credential,
)
from .proxy_auth import (
    check_proxy_auth as _check_proxy_auth,
)
from .proxy_auth import (
    strip_proxy_auth_for_upstream as _strip_proxy_auth_for_upstream,
)
from .readiness import LocalWork, find_problems, ready_answer
from .request_body import (
    MOST_DECLARED,
    BodyTooLarge,
    body_limit,
    decode_body,
    read_chunked,
)
from .request_body import READ_TIMEOUT_ENV as _READ_TIMEOUT_ENV
from .request_body import ClientReader as _ClientReader
from .request_body import ClientStalled as _ClientStalled
from .request_body import read_timeout as _read_timeout
from .route_policy import build_route_plan, get_policy
from .router import (
    GOOGLE_PATHS,
    INTERCEPT_HOSTS,
    ProviderRouter,
    estimate_cost,
    normalize_hostname,
    request_model,
    should_intercept,
)
from .safe_log import log_safely
from .startup import format_startup_report, run_startup_checks
from .stats import CompressionStats
from .streaming import (
    _extract_sse_stop_reason,
    _extract_sse_usage,
    decode_received,
    extract_sse_tokens,
    received_output_tokens,
    stream_has_error,
)
from .upstream_retry import (
    _CHARGE_NOTE,
    UpstreamRetryPolicy,
    UpstreamTruncatedJSONError,
    _failure_message,
    _refusal_before,
    _with_charge_note,
    build_terminal_recovery_payload,
    client_headers,
    extract_tip_plan_id,
    persist_failed_request_metadata,
    response_has_truncated_json,
)
from .url_credentials import (
    CREDENTIAL_HEADERS,
    CREDENTIAL_QUERY_KEYS,
    classify_connection_class,
    credential_vendor_mismatch,
    drop_google_key,
    error_text,
    has_duplicate_auth_headers,
    has_google_key,
    is_placeholder_credential,
    take_google_key,
    usable_key,
)

logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=1024)
def _log_omission(session: int, reason: str) -> None:
    """One line for each session: the cache does not run it again."""
    logger.warning("tokenpak.reroute: no handoff was written (%s)", reason)


_LEDGER_RETRY_S = 5
# Maximum bytes spooled before committing headers for HTTP/1.0 raw downloads whose
# upstream omits Content-Length (prevents silent EOF truncation on HTTP/1.0 clients).
_RAW_HTTP10_SPOOL_LIMIT = 16 * 1024 * 1024

if TYPE_CHECKING:
    from tokenpak.proxy.admission import AgentConcurrencyGate
    from tokenpak.proxy.custom_providers import CustomProvider

    from .tokenpak_guard.contracts import PendingRequest, RiskEstimate


def _body_requests_stream(body: bytes) -> bool:
    """Return whether *body* is a JSON object with top-level ``stream: true``.

    Isolated in a helper so no local reference to the shared parsed dict
    lingers in ``_proxy_to`` across ``shared_json.forget()`` and upstream I/O.
    """
    parsed = shared_json.read(body)
    return isinstance(parsed, dict) and parsed.get("stream") is True


def _has_upstream_credential(
    headers: Mapping[str, str],
    target_url: str,
    *,
    ignore_placeholders: bool = False,
) -> bool:
    """Return whether a client credential is already bound for upstream."""
    if any(
        str(name).lower() in CREDENTIAL_HEADERS
        and bool(str(value).strip())
        and (not ignore_placeholders or not is_placeholder_credential(value))
        for name, value in headers.items()
    ):
        return True
    try:
        return any(
            key.lower().replace("-", "_") in CREDENTIAL_QUERY_KEYS
            and bool(value)
            and (not ignore_placeholders or not is_placeholder_credential(value))
            for key, value in parse_qsl(urlparse(target_url).query, keep_blank_values=True)
        )
    except (TypeError, ValueError):
        return False


def _set_upstream_credential_header(
    headers: dict[str, str],
    name: str,
    value: str,
) -> None:
    """Set one credential header without leaving case-variant duplicates."""
    for existing in tuple(headers):
        if existing.lower() in CREDENTIAL_HEADERS:
            headers.pop(existing, None)
    headers[name] = value


def _inject_custom_provider_credential(
    headers: dict[str, str],
    target_url: str,
    provider: "CustomProvider | None",
) -> bool:
    """Resolve and inject one configured custom-provider credential.

    Secrets are resolved for this request only, never copied into a route
    result, server field, log, or telemetry record. A non-empty client
    credential always wins.
    """
    if provider is None or not provider.api_key_env:
        return False
    if _has_upstream_credential(headers, target_url):
        return False
    secret = provider.api_key
    if not secret:
        return False

    if provider.format in {"openai-chat", "openai-responses"}:
        _set_upstream_credential_header(headers, "Authorization", f"Bearer {secret}")
    elif provider.format == "anthropic-messages":
        _set_upstream_credential_header(headers, "x-api-key", secret)
    elif provider.format == "google-generative-ai":
        _set_upstream_credential_header(headers, "x-goog-api-key", secret)
    else:  # loader/build registration should make this unreachable
        return False
    return True


class _CodexCredentialsCache(TypedDict):
    mtime: float
    access_token: str
    account_id: str


class _ProviderUsageObservation(TypedDict):
    reasoning_tokens: int | None
    visible_output_tokens: int | None
    total_billable_tokens: int | None
    reasoning_effort: str
    reasoning_usage_source: str
    provider_usage_ref: str
    provider_input_tokens: int | None
    provider_input_tokens_include_cache: bool | None
    provider_output_tokens: int | None
    provider_cache_read_tokens: int | None
    provider_cache_creation_tokens: int | None
    provider_usage_source: str
    provider_usage_confidence: str
    reasoning_effort_source: str
    reasoning_effort_raw: str


class _SessionState(TypedDict):
    requests: int
    refused_requests: int
    prompt_tokens: int
    input_tokens: int
    sent_input_tokens: int
    saved_tokens: int
    protected_tokens: int
    output_tokens: int
    cost: float
    cost_saved: float
    proxy_cache_saved: float
    errors: int
    start_time: float
    cache_read_tokens: int
    cache_creation_tokens: int
    cache_read_client: int
    cache_read_proxy: int
    cache_read_provider_auto: int
    cache_read_unknown: int
    ingest_entries: int
    injected_tokens: int
    injection_hits: int
    injection_skips: int
    injection_skip_reasons: dict[str, int]
    injected_source_names: list[str]


# ---------------------------------------------------------------------------
# Upstream retry configuration.
#
# Retry behavior is factored into UpstreamRetryPolicy so the streaming and
# non-streaming paths share the same transient-error, deterministic-mode, and
# Retry-After rules.
# ---------------------------------------------------------------------------

# Deprecated compatibility alias — import compatibility only. Retry behavior
# is governed by UpstreamRetryPolicy, which reads TOKENPAK_UPSTREAM_RETRIES
# itself (the supported operator control); mutating this constant has no
# effect. It mirrors the policy's parse of TOKENPAK_UPSTREAM_RETRIES at
# import time and will be removed in a future minor release.
try:
    MAX_UPSTREAM_RETRIES: int = max(1, int(os.environ.get("TOKENPAK_UPSTREAM_RETRIES", "3")))
except ValueError:
    MAX_UPSTREAM_RETRIES = 3

# ---------------------------------------------------------------------------
# Per-(provider, session) outbound concurrency limiter.
#
# This semaphore caps parallelism *within* each session. Keying by
# (provider, session_key) prevents session A's burst from blocking session B.
# Requests without a session header share one entry per provider.
#
# The default equals the connection pool's own hard cap (64 clients), so it
# does not slow a session that runs many subagents at once: one coding session
# can have more than 20 requests in flight. Set TOKENPAK_UPSTREAM_CONCURRENCY
# to apply a lower limit to each session.
# ---------------------------------------------------------------------------
_UPSTREAM_CONCURRENCY: int = int(os.environ.get("TOKENPAK_UPSTREAM_CONCURRENCY", "64"))
_UPSTREAM_ACQUIRE_TIMEOUT: float = float(os.environ.get("TOKENPAK_UPSTREAM_ACQUIRE_TIMEOUT", "30"))

import threading as _threading

_upstream_semaphores: dict[tuple[str, str], _threading.BoundedSemaphore] = {}
_upstream_sem_lock = _threading.Lock()
_upstream_inflight: dict[tuple[str, str], int] = {}
# Last touch (fetch or counter change) per key — drives idle eviction below.
_upstream_sem_last_activity: dict[tuple[str, str], float] = {}

# How long a (provider, session) entry must sit at zero in-flight with no
# activity before its semaphore object may be evicted. Evicting at the moment
# the counter hits zero is racy: acquisition is fetch-semaphore → acquire →
# increment (not atomic), so a release-to-zero eviction between another
# thread's fetch and acquire leaves that thread gating on the orphaned
# semaphore while the next request mints a fresh one for the same key —
# allowing up to 2x the per-(provider, session) concurrency cap. Deferring
# eviction until the entry has been idle far longer than any fetch→acquire
# window (bounded by the acquire timeout) removes the race in practice while
# still bounding memory growth from short-lived session keys.
_UPSTREAM_SEM_IDLE_EVICT_SECONDS: float = max(
    float(os.environ.get("TOKENPAK_UPSTREAM_SEM_IDLE_EVICT_SECS", "600")),
    2.0 * _UPSTREAM_ACQUIRE_TIMEOUT,
)


# Session key of requests that carry no session header.
_SHARED_SESSION_KEY = "_shared"


def _upstream_session_key(headers: Any) -> str:
    """Return the key that groups a request with the rest of its session.

    An explicit proxy session header wins, then the session headers that
    clients send (Claude Code, Codex), then a correlation ID. The client's
    address is not used: each request arrives on its own TCP connection, so
    its port names the request and not the session.
    """
    from .request_pipeline import _resolve_session_id

    candidates = (
        headers.get("x-tokenpak-session-id"),
        headers.get("x-session-id"),
        _resolve_session_id(headers, ""),
        headers.get("x-correlation-id"),
    )
    return next((c.strip() for c in candidates if c and c.strip()), _SHARED_SESSION_KEY)


def _get_upstream_semaphore(
    provider: str, session_key: str | None = None
) -> _threading.BoundedSemaphore:
    """Return (lazily creating) the per-(provider, session) concurrency semaphore.

    When session_key is None, falls back to a single shared semaphore per
    provider (legacy behavior) — used for callers that haven't opted into
    session isolation.
    """
    key = (provider or "_unknown", session_key or _SHARED_SESSION_KEY)
    with _upstream_sem_lock:
        sem = _upstream_semaphores.get(key)
        if sem is None:
            sem = _threading.BoundedSemaphore(_UPSTREAM_CONCURRENCY)
            _upstream_semaphores[key] = sem
            _upstream_inflight.setdefault(key, 0)
        _upstream_sem_last_activity[key] = time.monotonic()
    return sem


def _evict_idle_upstream_entries_locked(now: float) -> None:
    """Evict zero-in-flight entries idle past the eviction window.

    Caller must hold ``_upstream_sem_lock``.
    """
    cutoff = now - _UPSTREAM_SEM_IDLE_EVICT_SECONDS
    for key in [
        k
        for k, last in _upstream_sem_last_activity.items()
        if last < cutoff and _upstream_inflight.get(k, 0) <= 0
    ]:
        _upstream_sem_last_activity.pop(key, None)
        _upstream_inflight.pop(key, None)
        _upstream_semaphores.pop(key, None)


def _upstream_inflight_delta(provider: str, delta: int, session_key: str | None = None) -> int:
    """Adjust and return the in-flight counter for (provider, session).

    The semaphore object is deliberately NOT evicted the moment its counter
    returns to zero — that raced with acquisition (see the eviction-window
    comment above) and allowed 2x the concurrency cap. Instead, zero-count
    entries are swept only after _UPSTREAM_SEM_IDLE_EVICT_SECONDS without
    activity, which still reclaims the memory that short-lived session
    keys would otherwise leak (entries are recreated lazily on the next
    request for the same key).
    """
    key = (provider or "_unknown", session_key or _SHARED_SESSION_KEY)
    now = time.monotonic()
    with _upstream_sem_lock:
        count = max(0, _upstream_inflight.get(key, 0) + delta)
        _upstream_inflight[key] = count
        _upstream_sem_last_activity[key] = now
        if delta < 0 and count == 0:
            _evict_idle_upstream_entries_locked(now)
        return count


def get_upstream_inflight_snapshot() -> dict[str, int]:
    """Return a snapshot of current in-flight counts, for /health exposure.

    Keyed as ``"<provider>::<session>"`` for JSON-friendliness. The
    legacy shared path appears under ``"<provider>::_shared"``. Zero-count
    entries (kept alive briefly for the eviction-window guarantee above)
    are omitted — the snapshot reports actual in-flight work.
    """
    with _upstream_sem_lock:
        return {f"{prov}::{sess}": n for (prov, sess), n in _upstream_inflight.items() if n > 0}


# ---------------------------------------------------------------------------
# Circuit-breaker outcome classification
# ---------------------------------------------------------------------------

# Upstream statuses that count as provider failures for the provider circuit
# breaker: the retryable gateway statuses (502/503/504) plus 500 and 529
# (provider "overloaded") — all provider-side failure signals even when the
# HTTP exchange itself completes without an exception. 429 is deliberately
# EXCLUDED: rate limiting feeds the separate rate-limit circuit breaker.
_CB_FAILURE_STATUSES = frozenset({500, 502, 503, 504, 529})

# With the names that start with ``content-``: wrong for a body of the proxy.
_HEADERS_OF_A_BODY = frozenset({"digest", "repr-digest", "etag", "last-modified"})


def _cb_status_is_provider_failure(status_code: int | None) -> bool:
    """True when a completed exchange's final status is a provider failure."""
    return status_code in _CB_FAILURE_STATUSES


def _record_upstream_limit(provider: str, body: bytes | None, headers: Any) -> None:
    """Count an upstream limit response toward *provider*'s shared breaker.

    A client's startup check passes along the session identity from the same
    headers used for request attribution, so the breaker can exempt at most
    one such check per session (see ``RateLimitCircuitBreaker.record_429``).
    The identity is handed over only for that comparison; it is not logged.
    """
    startup_check = is_startup_check(body)
    session_id = None
    if startup_check:
        from .request_pipeline import _resolve_session_id

        session_id = _resolve_session_id(headers, "") or None
    get_rate_limit_registry().record_429(
        provider, startup_check=startup_check, session_id=session_id
    )


#: What a write to a client that is gone raises. Windows raises the last one.
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def _is_client_disconnect_error(exc: BaseException) -> bool:
    """True for socket errors from OUR downstream client, not the provider.

    Upstream I/O failures surface wrapped in httpx exception types, so a raw
    ``ConnectionError`` of these kinds escaping the handler comes from writing
    to ``self.wfile`` — i.e. the CLI/client vanished
    mid-response. The provider did nothing wrong; these must not count
    against the provider circuit breaker.
    """
    return isinstance(exc, _CLIENT_GONE)


# ---------------------------------------------------------------------------
# Forward-proxy target and Host-header policy (TPK-001)
# ---------------------------------------------------------------------------

# Cloud metadata endpoints. The forward proxy never reaches them, even when
# an operator allowlists them. Addresses are compared after canonicalization,
# so integer, hex, IPv4-mapped and NAT64 spellings are refused as well.
_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_METADATA_ADDRESSES = frozenset(
    {"169.254.169.254", "169.254.170.2", "fd00:ec2::254", "100.100.100.200"}
)
# Provider domains whose subdomains may be reached through the forward proxy
# on the standard ports without being listed one by one. Reaching a host
# never attaches credentials: those follow each credential's own scope.
_FORWARD_PROVIDER_DOMAINS = ("anthropic.com", "openai.com", "chatgpt.com", "googleapis.com")
# Ports a provider host may be reached on when no list names another one.
_STANDARD_PORTS = frozenset({80, 443})
# Comma- or space-separated hosts an operator adds to the forward-proxy
# allowlist. ``host:port`` allows that port only, a bare host allows any
# port, and an entry starting with "." allows the subdomains of a domain on
# the standard ports.
_FORWARD_ALLOW_ENV = "TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS"
# Comma- or space-separated extra names accepted in the Host header of a
# request to a local endpoint, such as a DNS name that reaches this proxy.
_HOST_ALLOW_ENV = "TOKENPAK_ALLOWED_HOSTS"
# Codex OAuth credentials are only ever sent over HTTPS to these hosts and
# their subdomains.
_CODEX_CREDENTIAL_DOMAINS = ("chatgpt.com", "openai.com")


def _normalize_policy_host(value: object) -> str:
    """Return a lower-case hostname for policy checks, or ``""`` when invalid."""
    from .router import normalize_hostname

    if not isinstance(value, str):
        return ""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if ":" in text and "/" not in text and "[" not in text:
        # A bare IPv6 address; the URL parser would read its last group as a port.
        address = _ip_literal(text)
        if address is not None:
            return str(address)
    return normalize_hostname(value)


def _policy_host_port(value: object) -> tuple[str, int | None]:
    """Return ``(host, port)`` of a URL or ``host[:port]`` value.

    A URL without an explicit port takes its scheme's default port. The port
    is ``None`` when the value names none, and the host is ``""`` when the
    value is invalid or its port is out of range.
    """
    from urllib.parse import urlsplit

    host = _normalize_policy_host(value)
    if not host:
        return "", None
    text = str(value).strip()
    if _ip_literal(text.removeprefix("[").removesuffix("]")) is not None:
        return host, None  # a bare address names no port
    has_scheme = "://" in text
    try:
        parsed = urlsplit(text if has_scheme or text.startswith("//") else f"//{text}")
        port = parsed.port
    except (TypeError, ValueError):
        return "", None
    if port is None and has_scheme:
        port = {"http": 80, "https": 443}.get(parsed.scheme.lower())
    if port is not None and not 1 <= port <= 65535:
        return "", None
    return host, port


def _env_host_entries(name: str) -> tuple[dict[str, frozenset[int] | None], tuple[str, ...]]:
    """Return ``{host: ports}`` and dot-prefixed suffixes from a host-list variable.

    ``ports`` is ``None`` for a bare host, which allows any port.
    """
    exact: dict[str, frozenset[int] | None] = {}
    suffixes: list[str] = []
    raw = os.environ.get(name, "")
    for entry in raw.replace(",", " ").split():
        if entry.startswith("."):
            host = _normalize_policy_host(entry[1:])
            if host:
                suffixes.append(host)
            continue
        host, port = _policy_host_port(entry)
        if host:
            _add_ports(exact, host, None if port is None else frozenset({port}))
    return exact, tuple(suffixes)


def _add_ports(
    allowed: dict[str, frozenset[int] | None], host: str, ports: frozenset[int] | None
) -> None:
    """Merge *ports* for *host* into *allowed*; ``None`` (any port) wins."""
    if not host:
        return
    if host in allowed:
        current = allowed[host]
        allowed[host] = None if current is None or ports is None else current | ports
    else:
        allowed[host] = ports


def _host_in_domains(host: str, domains: Collection[str]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _ip_literal(host: str) -> Any:
    import ipaddress

    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _canonical_address(host: str) -> Any:
    """Return the IP address *host* denotes, or ``None`` for a host name.

    Integer, hex, octal and short IPv4 spellings (which resolvers accept) and
    IPv4-mapped, NAT64 and 6to4 IPv6 addresses yield the IPv4 address.
    """
    import ipaddress

    address = _ip_literal(host)
    if address is None:
        if host and host[0].isdigit() and all(c in "0123456789abcdefx." for c in host):
            try:
                address = ipaddress.IPv4Address(socket.inet_aton(host))
            except (OSError, ValueError):
                return None
        else:
            return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in ipaddress.IPv6Network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if address.sixtofour is not None:
            return address.sixtofour
    return address


def _is_metadata_target(host: str) -> bool:
    """Return True for a metadata host name or any link-local/metadata address."""
    if host in _METADATA_HOSTS:
        return True
    address = _canonical_address(host)
    if address is None:
        return False
    return str(address) in _METADATA_ADDRESSES or address.is_link_local


def _forward_allowlist(
    intercept_hosts: Collection[str] | None,
) -> dict[str, frozenset[int] | None]:
    """Return ``{host: ports}`` the forward proxy may reach (``None`` = any port).

    Intercepted hosts under the built-in provider domains (anthropic.com,
    openai.com, chatgpt.com, googleapis.com) use the standard ports only.
    Configured upstream routes and custom providers use the port of their
    own URL, even though configuration also adds custom provider hosts to
    ``INTERCEPT_HOSTS``. Any other intercepted host was added on purpose, by
    an embedder or by the ``intercept_hosts`` argument, so it may use any
    port. ``TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS`` adds the operator's
    entries. Metadata and link-local targets are refused by
    :func:`_forward_target_allowed` whatever this list holds.
    """
    allowed: dict[str, frozenset[int] | None] = {}
    try:
        from .config import REGISTERED_CUSTOM_PROVIDERS, UPSTREAM_ROUTES
    except Exception:  # noqa: BLE001 - config import failure only narrows the list
        REGISTERED_CUSTOM_PROVIDERS, UPSTREAM_ROUTES = [], {}
    try:
        custom_hosts = {
            _normalize_policy_host(getattr(provider, "hostname", ""))
            for provider in REGISTERED_CUSTOM_PROVIDERS
        }
    except Exception:  # noqa: BLE001 - an unreadable provider list opens nothing
        REGISTERED_CUSTOM_PROVIDERS, custom_hosts = [], set()
    sources: list[Collection[str]] = [INTERCEPT_HOSTS]
    if intercept_hosts is not None:
        sources.append(intercept_hosts)
    for source in sources:
        for entry in source:
            host = _normalize_policy_host(entry)
            if not host:
                continue
            if _host_in_domains(host, _FORWARD_PROVIDER_DOMAINS):
                _add_ports(allowed, host, _STANDARD_PORTS)
            elif host not in custom_hosts:
                _add_ports(allowed, host, None)
    try:
        for upstream in UPSTREAM_ROUTES.values():
            host, port = _policy_host_port(upstream)
            if host and port is not None:
                _add_ports(allowed, host, frozenset({port}))
        for provider in REGISTERED_CUSTOM_PROVIDERS:
            host = _normalize_policy_host(getattr(provider, "hostname", ""))
            port = getattr(provider, "effective_port", None)
            if host and isinstance(port, int) and not isinstance(port, bool):
                _add_ports(allowed, host, frozenset({port}))
    except Exception:  # noqa: BLE001 - a malformed route or provider only narrows the list
        pass
    env_exact, _ = _env_host_entries(_FORWARD_ALLOW_ENV)
    for host, ports in env_exact.items():
        _add_ports(allowed, host, ports)
    return allowed


def _forward_target_allowed(
    host: object,
    intercept_hosts: Collection[str] | None = None,
    port: object = 443,
) -> bool:
    """Return True when the forward proxy may connect to *host* on *port*.

    The host must be a configured provider or custom-provider host on its
    port, a subdomain of a known provider domain on a standard port, a host
    the proxy was built to intercept, or an entry of
    ``TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS``. IP literals (loopback, private
    and the rest) are reached only when one of those lists names them
    exactly. Cloud metadata endpoints and link-local addresses are always
    refused.
    """
    normalized = _normalize_policy_host(host)
    if not normalized or _is_metadata_target(normalized):
        return False
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return False
    allowed = _forward_allowlist(intercept_hosts)
    if normalized in allowed:
        ports = allowed[normalized]
        return ports is None or port in ports
    if _canonical_address(normalized) is not None:
        return False
    if port not in _STANDARD_PORTS:
        return False
    if _host_in_domains(normalized, _FORWARD_PROVIDER_DOMAINS):
        return True
    _, env_suffixes = _env_host_entries(_FORWARD_ALLOW_ENV)
    return _host_in_domains(normalized, env_suffixes)


def _is_codex_credential_target(url: object) -> bool:
    """Return True only for an HTTPS URL whose host is a Codex/OpenAI host."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").rstrip(".").lower()
    except (ValueError, TypeError):
        return False
    return scheme == "https" and _host_in_domains(hostname, _CODEX_CREDENTIAL_DOMAINS)


def _is_machine_name(host: str) -> bool:
    """Return True for a name of this machine. Another name can wait for the resolver."""
    names = _machine_name._names
    return bool(host) and (
        host == _normalize_policy_host(names.short())
        or host == _normalize_policy_host(names.full(wait=True, asked=host))
    )


def _local_host_header_allowed(
    value: object,
    *,
    bind_host: object = "",
    intercept_hosts: Collection[str] | None = None,
) -> bool:
    """Return True when a Host header may address a local proxy endpoint.

    Accepts IP literals, ``localhost`` and ``*.localhost``, the bind host,
    this machine's host name, the exact hosts the proxy forwards to, and
    names listed in ``TOKENPAK_ALLOWED_HOSTS``. Any other name, including a
    subdomain of a provider domain, is refused, which stops a DNS-rebinding
    page from reading local endpoints through its own name.
    """
    from .router import _host_header_parts

    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    parts = _host_header_parts(value)
    if parts is None:
        return False
    host = parts[0]
    if _ip_literal(host) is not None:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    bind_name = _normalize_policy_host(bind_host)
    if bind_name and host == bind_name:
        return True
    env_exact, env_suffixes = _env_host_entries(_HOST_ALLOW_ENV)
    if host in env_exact or _host_in_domains(host, env_suffixes):
        return True
    if not _is_metadata_target(host) and host in _forward_allowlist(intercept_hosts):
        return True
    return _is_machine_name(host)  # Last, because only this can ask the resolver.


# ---------------------------------------------------------------------------
# Codex OAuth credentials — read from ~/.codex/auth.json (cached, file-mtime-based)
# ---------------------------------------------------------------------------

_CODEX_AUTH_PATH = os.path.expanduser("~/.codex/auth.json")
_CODEX_CREDS_CACHE: _CodexCredentialsCache = {
    "mtime": 0.0,
    "access_token": "",
    "account_id": "",
}
_CODEX_CREDS_LOCK = _threading.Lock()


def _load_codex_credentials() -> tuple[str, str]:
    """Load Codex OAuth token from ~/.codex/auth.json (file-mtime cached)."""
    try:
        st = os.stat(_CODEX_AUTH_PATH)
    except OSError:
        return "", ""
    with _CODEX_CREDS_LOCK:
        if st.st_mtime != _CODEX_CREDS_CACHE["mtime"]:
            try:
                with open(_CODEX_AUTH_PATH) as f:
                    data = json.load(f)
                tokens = data.get("tokens", {}) if isinstance(data, dict) else {}
                access_token = tokens.get("access_token", "")
                account_id = tokens.get("account_id", "")
                _CODEX_CREDS_CACHE["access_token"] = (
                    access_token if isinstance(access_token, str) else ""
                )
                _CODEX_CREDS_CACHE["account_id"] = account_id if isinstance(account_id, str) else ""
                _CODEX_CREDS_CACHE["mtime"] = st.st_mtime
            except (OSError, ValueError):
                return "", ""
        return _CODEX_CREDS_CACHE["access_token"], _CODEX_CREDS_CACHE["account_id"]


# ---------------------------------------------------------------------------
# Systemd integration — read sd_notify socket path from environment
# Transferred from monolith (lines 7577/7601)
# ---------------------------------------------------------------------------
_SD_NOTIFY_SOCKET: str = os.environ.get("NOTIFY_SOCKET", "")

# ---------------------------------------------------------------------------
# Pipeline trace types
# ---------------------------------------------------------------------------


@dataclass
class StageTrace:
    """Trace for a single pipeline stage."""

    name: str
    enabled: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    tokens_delta: int = 0
    duration_ms: float = 0.0
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], asdict(self))


@dataclass
class PipelineTrace:
    """Complete trace for a single request through the pipeline."""

    request_id: str
    timestamp: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    tokens_saved: int = 0
    cost_saved: float = 0.0
    total_cost: float = 0.0
    duration_ms: float = 0.0
    stages: list[StageTrace] = field(default_factory=list)
    status: str = "pending"

    def to_dict(self) -> dict[str, object]:
        d = asdict(self)
        d["stages"] = [s.to_dict() if hasattr(s, "to_dict") else s for s in self.stages]
        return cast(dict[str, object], d)


class TraceStorage:
    """Thread-safe storage for recent pipeline traces."""

    def __init__(self, max_traces: int = 10) -> None:
        self._traces: deque[PipelineTrace] = deque(maxlen=max_traces)
        self._lock = threading.Lock()
        self._by_id: dict[str, PipelineTrace] = {}

    def store(self, trace: PipelineTrace) -> None:
        with self._lock:
            self._traces.append(trace)
            self._by_id[trace.request_id] = trace
            if len(self._by_id) > len(self._traces) * 2:
                valid_ids = {t.request_id for t in self._traces}
                self._by_id = {k: v for k, v in self._by_id.items() if k in valid_ids}

    def get_last(self) -> PipelineTrace | None:
        with self._lock:
            return self._traces[-1] if self._traces else None

    def get_by_id(self, request_id: str) -> PipelineTrace | None:
        with self._lock:
            return self._by_id.get(request_id)

    def get_all(self) -> list[PipelineTrace]:
        with self._lock:
            return list(self._traces)


# ---------------------------------------------------------------------------
# Graceful shutdown manager
# ---------------------------------------------------------------------------


class GracefulShutdown:
    """
    Coordinates graceful shutdown for the proxy.

    Lifecycle
    ---------
    1. ``begin()``          — signal that shutdown has started (new requests → 503)
    2. ``track_request()``  — context manager: increment/decrement in-flight counter
    3. ``wait_for_drain()`` — block until all in-flight requests finish or timeout
    """

    def __init__(self) -> None:
        self._shutting_down: bool = False
        self._in_flight: int = 0
        self._lock = threading.Lock()
        self._all_done = threading.Event()
        self._all_done.set()  # starts "done" (no requests in flight)

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def begin(self) -> None:
        """Mark the start of shutdown. New requests will receive 503."""
        with self._lock:
            self._shutting_down = True

    @contextmanager
    def track_request(self) -> Iterator[None]:
        """Context manager that increments/decrements the in-flight counter."""
        with self._lock:
            self._in_flight += 1
            self._all_done.clear()
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._all_done.set()

    def in_flight_count(self) -> int:
        with self._lock:
            return self._in_flight

    def wait_for_drain(self, timeout: float = 30.0) -> bool:
        """
        Block until all in-flight requests complete or *timeout* seconds elapse.

        Returns True if drained cleanly, False if timed out.
        """
        # A longer time, such as infinity, gives an OverflowError.
        return self._all_done.wait(timeout=min(max(0.0, timeout), threading.TIMEOUT_MAX))


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


def _new_session() -> _SessionState:
    return {
        "requests": 0,
        # Part of ``requests``. The token and cost counters leave them out.
        "refused_requests": 0,
        # The whole prompts by the count of the provider, with their cached parts.
        "prompt_tokens": 0,
        # Our estimate from the text of the messages, before and after compression.
        "input_tokens": 0,
        "sent_input_tokens": 0,
        "saved_tokens": 0,
        "protected_tokens": 0,
        "output_tokens": 0,
        "cost": 0.0,
        "cost_saved": 0.0,
        "proxy_cache_saved": 0.0,
        "errors": 0,
        "start_time": time.time(),
        # Anthropic prompt caching stats
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        # Per-origin cache attribution: see ORIGINS in tokenpak.core._usage_facts.
        "cache_read_client": 0,
        "cache_read_proxy": 0,
        "cache_read_provider_auto": 0,
        "cache_read_unknown": 0,
        "ingest_entries": 0,
        "injected_tokens": 0,
        "injection_hits": 0,
        "injection_skips": 0,
        "injection_skip_reasons": {},
        "injected_source_names": [],
    }


def _is_app_endpoint_path(path: str) -> bool:
    """True for proxy-owned app API namespaces that must never fall through."""
    return path.startswith("/tpk/v1/") or path.startswith("/pak/v1/")


# ---------------------------------------------------------------------------
# Threaded HTTP server
# ---------------------------------------------------------------------------

# The overload-rejection body is built exactly once; the Content-Length header
# is computed from the actual body bytes so the wire framing is always exact.
_ADMISSION_REJECT_BODY = b'{"error":"managed_admission_capacity"}'
_ADMISSION_REJECT_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: " + str(len(_ADMISSION_REJECT_BODY)).encode("ascii") + b"\r\n"
    b"Connection: close\r\n"
    b"\r\n" + _ADMISSION_REJECT_BODY
)

# Bounds for the pre-worker request-head peek. A model request's header block
# must fit within _ADMISSION_PEEK_MAX_BYTES and finish arriving within
# _ADMISSION_PEEK_DEADLINE_S of the first peek; otherwise the request is
# classified on whatever bytes arrived in time. A marker that does not arrive
# within the bounds classifies the request as unmarked — the same handling as
# any request without a marker (no admission lease, normal worker path).
_ADMISSION_FIRST_PEEK_TIMEOUT_S = 0.25
_ADMISSION_PEEK_DEADLINE_S = 1.0
_ADMISSION_PEEK_MAX_BYTES = 8192
_ADMISSION_PEEK_POLL_S = 0.005


class _ThreadedHTTPServer(HTTPServer):
    """HTTP server that dispatches each request to a daemon thread."""

    proxy_server: "ProxyServer"  # injected after construction

    # On Windows, the default option lets a second proxy take the same port, and
    # each request then reaches one of the two. It is needed only on POSIX, for a
    # quick restart. ``server_bind`` also refuses 127.0.0.1 next to 0.0.0.0.
    allow_reuse_address = os.name != "nt"

    # Connections that wait to be accepted. The default of 5 is full when one
    # session starts several agents at once; the operating system then retries
    # each further connection after 0.5 to 1 second.
    request_queue_size = 128

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # ``HTTPServer`` looks up the name of the address between bind and listen.
        # Where this computer's name does not resolve, that takes 35 seconds on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]

    def _peek_request_head(self, request: socket.socket) -> bytes:
        """Peek the request head without consuming bytes, under explicit bounds.

        For model-endpoint paths the peek continues until the end of the
        header block is visible, because a classification marker can arrive in
        a later TCP segment than the request line. Both an explicit byte bound
        and an explicit wall-time bound apply, so this never blocks
        indefinitely. On bound exhaustion the partial head is returned and the
        caller classifies the request on what actually arrived.
        """
        deadline = time.monotonic() + _ADMISSION_PEEK_DEADLINE_S
        peeked = b""
        try:
            request.settimeout(_ADMISSION_FIRST_PEEK_TIMEOUT_S)
            try:
                peeked = request.recv(_ADMISSION_PEEK_MAX_BYTES, socket.MSG_PEEK)
            except (OSError, ValueError):
                return b""
            if not peeked:
                return b""
            first_line = peeked.split(b"\r\n", 1)[0]
            parts = first_line.split(b" ", 2)
            path = parts[1].decode("latin-1", "ignore") if len(parts) > 1 else ""
            if not _named_routes.is_messages(path):
                # Only model-endpoint requests are classified from the full
                # header block; everything else needs just the request line.
                return peeked
            while (
                b"\r\n\r\n" not in peeked
                and len(peeked) < _ADMISSION_PEEK_MAX_BYTES
                and time.monotonic() < deadline
            ):
                try:
                    chunk = request.recv(_ADMISSION_PEEK_MAX_BYTES, socket.MSG_PEEK)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break  # peer closed — nothing more will arrive
                if len(chunk) <= len(peeked):
                    # No new bytes yet — wait a bounded interval before the
                    # next peek so the loop never busy-spins.
                    time.sleep(_ADMISSION_PEEK_POLL_S)
                peeked = chunk
        finally:
            try:
                request.settimeout(None)
            except (OSError, ValueError):
                pass
        return peeked

    def process_request(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: object,
    ) -> None:
        # Keep control-plane endpoints responsive while bounding model traffic.
        # Admission happens before a worker thread is created, so overload cannot
        # turn into an unbounded thread/socket population.
        accepted_socket = cast(socket.socket, request)
        accepted_address = cast(tuple[str, int], client_address)
        peeked = self._peek_request_head(accepted_socket)
        first_line = peeked.split(b"\r\n", 1)[0]
        parts = first_line.split(b" ", 2)
        path = parts[1].decode("latin-1", "ignore") if len(parts) > 1 else ""
        control = (
            path == "/health"
            or path.startswith("/health?")
            or path in {"/status", "/metrics"}
            or path.startswith("/tpk/v1/")
            or path.startswith("/pak/v1/")
        )
        managed = False
        if not control and _named_routes.is_messages(path):
            from tokenpak.proxy.tokenpak_guard.classifier import MANAGED, classify

            headers = {}
            for line in peeked.split(b"\r\n")[1:]:
                if not line:
                    break
                key, sep, value = line.partition(b":")
                if sep:
                    headers[key.decode("latin-1")] = value.decode("latin-1").strip()
            managed = classify(headers).request_class == MANAGED
        admitted = managed and self.proxy_server._admission.acquire(blocking=False)
        if managed and not admitted:
            try:
                accepted_socket.sendall(_ADMISSION_REJECT_RESPONSE)
            finally:
                self.shutdown_request(accepted_socket)
            self.proxy_server._admission_rejected += 1
            return
        try:
            t = threading.Thread(
                target=self._handle,
                args=(accepted_socket, accepted_address, managed),
            )
            t.daemon = True
            t.start()
        except Exception:
            # Worker creation failed after the admission decision: release the
            # lease (if one was acquired) and close the accepted socket so
            # neither leaks. Re-raise so the serving loop records the error.
            if admitted:
                self.proxy_server._admission.release()
            self.shutdown_request(accepted_socket)
            raise

    def _handle(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
        managed: bool = False,
    ) -> None:
        # The listener admission lease above bounds total held managed
        # connections; this per-connection gate (already inside its own
        # worker thread, so blocking it never stalls the accept loop or
        # control-plane traffic) further bounds how many run in parallel,
        # queueing the rest FIFO with a bounded wait.
        gate = self.proxy_server._agent_gate if managed else None
        gate_admitted = False
        try:
            if gate is not None:
                from tokenpak.proxy.admission import ADMITTED, build_busy_response

                outcome = gate.acquire()
                if outcome != ADMITTED:
                    request.sendall(build_busy_response(outcome))
                    return
                gate_admitted = True
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            if gate_admitted and gate is not None:
                gate.release()
            if managed:
                self.proxy_server._admission.release()


# ---------------------------------------------------------------------------
# Vault-injection receipt
# ---------------------------------------------------------------------------

#: Name of the pipeline stage that performs vault injection.
_VAULT_STAGE_NAME = "vault_injection"


def _read_injection_receipt(result: object) -> tuple[int, str, str]:
    """Extract tokens, sources, and skip reason from a pipeline result.

    The vault stage records both onto ``StageResult.details``. Nothing consumed
    them, so the monitor row and the live session both reported zero while
    injection was working correctly on every eligible request.

    ``injected_sources`` is stored as a comma-separated string because that is
    the column type the monitor already declares (``injected_sources TEXT``).

    Returns measured zeros when the stage is absent. A skipped stage also
    carries its machine-readable reason so bounded retrieval degradation is
    observable without changing the provider-bound request.

    Fail-open at the function boundary, not just at the call site: a
    malformed or adversarial ``result`` (a non-dict ``details`` — the
    "valid non-object JSON" shape, e.g. ``details`` deserialized as a list
    or scalar instead of an object — a raising attribute, wrong-shaped
    stages) yields the same measured-zero default a non-injecting request
    reports, never a raised exception. Telemetry must never break a request.
    """
    try:
        stages = getattr(result, "stages", None) or []
        for stage in stages:
            if getattr(stage, "name", "") != _VAULT_STAGE_NAME:
                continue
            if getattr(stage, "skipped", False):
                reason = getattr(stage, "skip_reason", "")
                return 0, "", reason if isinstance(reason, str) else ""
            details = getattr(stage, "details", None)
            if not isinstance(details, dict):
                return 0, "", ""
            tokens = details.get("injected_tokens", 0)
            sources = details.get("injected_sources", "")
            try:
                tokens = int(tokens)
            except (TypeError, ValueError):
                tokens = 0
            if isinstance(sources, (list, tuple)):
                sources = ",".join(str(s) for s in sources if s)
            elif not isinstance(sources, str):
                sources = str(sources) if sources else ""
            return tokens, sources, ""
        return 0, "", ""
    except Exception:
        return 0, "", ""


#: Upper bound on distinct source names retained on the session for display.
_MAX_SESSION_SOURCES = 20


def _record_injection_in_session(
    session: _SessionState,
    injected_tokens: int,
    injected_sources: str = "",
    skip_reason: str = "",
) -> None:
    """Accumulate injection totals onto ``ProxyServer.session`` — the dict that
    backs request accounting and ``GET /stats``, which is what ``tokenpak
    status`` actually reads (via the ``session`` key of the ``/stats`` payload).

    Neither ``injected_tokens`` nor ``injection_hits`` had a writer anywhere in
    the tree, so both were phantom reads that always returned their defaults.

    ``injection_hits`` counts requests that actually injected, so the rendered
    "N tokens across M requests" describes injecting requests rather than all
    traffic.

    Distinct source names are retained (bounded by ``_MAX_SESSION_SOURCES``) so
    the receipt can name what was added, not merely how much. Insertion order is
    preserved and the cap drops the oldest — an unbounded set here would grow
    with session length. Updates always rebind ``session["injected_source_names"]``
    to a freshly built list rather than mutating one in place, so a concurrent
    ``session.copy()`` (``ProxyServer.stats()`` takes a shallow copy under the
    session lock) never observes a list being appended to after it was copied.

    Caller must hold the session lock (``ProxyServer._session_lock``) — this
    function does no locking of its own, matching every other session-counter
    update at the call site. Best-effort: telemetry must never affect a request.
    """
    try:
        if skip_reason in {"retrieval_timeout", "retrieval_backlog"}:
            session["injection_skips"] = int(session.get("injection_skips", 0)) + 1
            existing_reasons = session.get("injection_skip_reasons")
            updated_reasons = dict(existing_reasons) if isinstance(existing_reasons, dict) else {}
            updated_reasons[skip_reason] = int(updated_reasons.get(skip_reason, 0)) + 1
            session["injection_skip_reasons"] = updated_reasons

        if injected_tokens <= 0:
            return
        session["injected_tokens"] = int(session.get("injected_tokens", 0)) + injected_tokens
        session["injection_hits"] = int(session.get("injection_hits", 0)) + 1

        if injected_sources:
            seen = session.get("injected_source_names")
            updated = list(seen) if isinstance(seen, list) else []
            for name in (s.strip() for s in injected_sources.split(",")):
                if name and name not in updated:
                    updated.append(name)
            session["injected_source_names"] = updated[-_MAX_SESSION_SOURCES:]
    except Exception:
        pass  # fail-open: never break a request over telemetry


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


# Sentences of local refusals that send the client into a retry of the same request.
_RETRY_ADVICE = (
    " Request will be retried automatically after a brief cooldown.",
    " Retry shortly.",
    " The request was blocked before provider send and is safe to retry as-is in a few seconds.",
)


def _note_used_approval(raw: bytes, used: str) -> bytes:
    """Add ``used``, what to do after an approval that is used up, to a local refusal.

    This replaces the advice to send the same request again.
    """
    if not used:
        return raw
    try:
        payload = json.loads(raw)
        error = payload["error"]
        for advice in _RETRY_ADVICE:
            error["message"] = error["message"].replace(advice, "")
        error["message"] += f" {used}"
        error.update(approval_used=True, retryable=False)
        error.pop("retry_after_seconds", None)
        if error.get("recovery_status") == "retry_safe":
            error.update(recovery_status="new_approval_required", recovery_actions=[used])
        return json.dumps(payload).encode()
    except (KeyError, TypeError, ValueError):
        return raw


def _send_retry_after(handler: BaseHTTPRequestHandler, outcome: object) -> None:
    """Send ``Retry-After`` for a retryable TokenPakGuard refusal (HTTP 503)."""
    seconds = getattr(outcome, "retry_after_seconds", None)
    if type(seconds) is int and seconds >= 0:
        handler.send_header("Retry-After", str(seconds))


def _filter_allowlisted_forward_headers(
    raw_headers: Mapping[str, str], allowlist: Collection[str]
) -> dict[str, str]:
    """Return allowlisted upstream headers, excluding the internal namespace."""
    from tokenpak.proxy.tokenpak_guard.classifier import is_internal_header

    return {
        name.lower(): value
        for name, value in raw_headers.items()
        if name.lower() in allowlist and not is_internal_header(name)
    }


def _is_session_name(value: object) -> bool:
    """Whether a body can name a session like this: it goes into a file name and a query."""
    return isinstance(value, str) and len(value) <= 256 and value.strip().isprintable()


# On a route that is not for model requests, the secret scan reads a text up to this size.
_DLP_MAX_OTHER_BODY = 8 * 1024 * 1024


def _is_scanned_text(body: bytes) -> bool:
    """Whether the secret scan reads this body of a request that is not for a model.

    It does not read a binary file: text of another length can break it, and
    random bytes match the short form of an e-mail address.
    """
    if len(body) > _DLP_MAX_OTHER_BODY:
        logger.warning("tokenpak.dlp: a body of %d bytes is too long to scan", len(body))
        return False
    if not shared_json.encoding(body).startswith("utf-8"):
        return True
    try:
        return "\0" not in body.decode("utf-8")
    except UnicodeDecodeError:
        return False


class _DLPResult(NamedTuple):
    mode: str
    findings: list[Any]
    redacted: bytes | None  # The new body, when redaction changed it.
    error: str  # The class of the exception that stopped the scan, or "".
    invalid_mode: bool = False  # True when configured scanner mode is unknown/malformed.
    refused: list[Any] = []  # The findings for which the mode refuses the request.
    hint: str = ""  # What ``block-keys`` adds to the warning of a request that it permits.
    no_json: bool = False  # ``redact`` found something in a body that is not JSON.

    @property
    def only_warns(self) -> bool:
        return self.mode == "warn" or (self.mode == "block-keys" and not self.refused)

    def refusal(self, other: str) -> str:
        """The message of the refusal: *other*, or the one of ``block-keys``."""
        from tokenpak.security.dlp import _key_refusal

        return _key_refusal(self.refused) if self.mode == "block-keys" else other


#: Where a finding is that is still there after the redaction.
_NOT_REDACTED = (
    "in a place that redaction does not change, such as the name of a JSON field or a signed "
    "thinking block"
)


def _dlp_scan(body: bytes, clean: set[str], *, may_redact: bool) -> _DLPResult:
    """Scan or redact ``body``. The caller logs and answers.

    The text of a scanner error can quote the request. Python adds the error
    that is being handled to the traceback of a failed write or log call, so
    nothing but the scan happens here and only the error class leaves.
    """
    mode = ""
    findings: list[Any] = []
    refused: list[Any] = []
    hint = ""
    redacted: bytes | None = None
    error = ""
    invalid_mode = False
    no_json = False
    try:
        from tokenpak.security.dlp import DLPScanner, _json_names, resolve_dlp_mode

        mode = resolve_dlp_mode(read_config_file=True)
        scanner = DLPScanner(mode)
        scanner._clean = clean
        mode = scanner.mode
        text = body.decode(shared_json.encoding(body), errors="replace")
        if mode == "redact" and may_redact:
            scanner._clean = set()  # An earlier scan in another mode had other rules.
            new_text, findings = scanner._redact_and_check(text)
            refused = findings
            no_json = bool(findings) and _json_names(text) is None
            if new_text != text and not findings:
                redacted = new_text.encode("utf-8")  # Without a byte order mark.
        else:
            findings = scanner.scan_request_text(text)
            refused, hint = scanner._refusals(text, findings)
    except Exception as exc:
        error = type(exc).__name__
        if error == "InvalidDLPModeError":
            invalid_mode = True
    return _DLPResult(mode, findings, redacted, error, invalid_mode, refused, hint, no_json)


def _settings_file_note() -> str:
    """What each refusal of the scan adds while the settings file cannot be read."""
    with suppress(Exception):  # The module of the scan can be what failed.
        from tokenpak.security.dlp import _settings_file_note as note

        return note()
    return ""


def _warn_of_unknown_reroute_mode() -> None:
    """One line in the log at start for each. The proxy goes on with the default."""
    try:
        from tokenpak.proxy.reroute import _unknown_mode_warnings

        warnings = _unknown_mode_warnings()
    except Exception:  # The mode is read again for each request.
        return
    for warning in warnings:
        logger.warning("tokenpak.reroute: %s", warning)


def _erase_expired_holds() -> None:
    """Remove the content of holds that ended while the proxy was off. Creates no database."""
    _paths._remove_abandoned_copies()
    try:
        from tokenpak.core._guard_path import _expand_guard_path
        from tokenpak.proxy.tokenpak_guard.pending import PendingStore
        from tokenpak.proxy.tokenpak_guard.policy import load_config

        # The guard opens this spelling of the path. ``~`` and a link before ``..`` change it.
        path = str(_expand_guard_path(load_config().audit_db_path))
        if os.path.isfile(path):
            PendingStore(path).expire_old()
    except Exception as exc:
        # The sweep of the first request tries again.
        log_safely(
            logger.warning,
            "tokenpak.proxy: expired holds were not erased at start (%s)",
            type(exc).__name__,
        )


class _ProxyHandler(BaseHTTPRequestHandler):
    """
    HTTP request handler for the TokenPak proxy.

    Attributes injected by ProxyServer before serving:
        server.proxy_server  — back-reference to the ProxyServer instance
    """

    #: The provider that the client named in the path of this request, if it did.
    _named_route: _named_routes.NamedRoute | None = None

    @property
    def _ps(self) -> "ProxyServer":
        """Typed accessor for the back-reference to ProxyServer."""
        return cast(_ThreadedHTTPServer, self.server).proxy_server

    def log_message(self, format: str, *args: object) -> None:  # silence access log
        pass

    # ------------------------------------------------------------------
    # Response correlation header (X-TokenPak-Request-ID)
    # ------------------------------------------------------------------

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self._client = _ClientReader(self.connection, _read_timeout())
        self.rfile = io.BufferedReader(self._client)

    def handle_one_request(self) -> None:
        # Reset the correlation id and wire protocol version at request ingress
        # so every request on a connection starts from a clean baseline.
        self._tokenpak_request_id: str | None = None
        self._answered = False
        self.protocol_version = type(self).protocol_version
        super().handle_one_request()
        # The call above ends quietly after a timeout. A client that sent nothing needs no
        # answer. With this status, the usual clients send their request again.
        if self._client.stalled and not self._answered and getattr(self, "command", None):
            self._send_policy_refusal(
                408,
                "request_timeout",
                "The rest of the request did not arrive in time. Set "
                f"{_READ_TIMEOUT_ENV} to change the limit (seconds).",
            )

    def _response_request_id(self) -> str:
        """Return the correlation id stamped on this request's response.

        The forwarding path adopts its existing per-request id (see
        ``_proxy_to_inner``); every other path lazily mints an opaque
        uuid4 hex on first use.
        """
        rid = getattr(self, "_tokenpak_request_id", None)
        if not rid:
            rid = uuid.uuid4().hex
            self._tokenpak_request_id = rid
        return rid

    def send_response(self, code: int, message: str | None = None) -> None:
        # A client can retry as soon as it reads a local refusal, so the spend
        # that this request held must be free before that.
        accounting = getattr(self, "_guard_accounting", None)
        if accounting is not None:
            accounting.release_unsent_ticket()
        self._answered = True
        super().send_response(code, message)

    def end_headers(self) -> None:
        # Stamp the correlation header on every response the proxy returns.
        # Headers are buffered until this flush, so the header always rides
        # ahead of any body bytes — including the first chunk of a streaming
        # (SSE) response. Response bodies are never touched.
        self.send_header("X-TokenPak-Request-ID", self._response_request_id())
        super().end_headers()

    # ------------------------------------------------------------------
    # Proxy-level auth gate (P0-06 / A6)
    # ------------------------------------------------------------------

    def _enforce_proxy_auth(self) -> bool:
        """Return True iff the request may proceed past the proxy auth gate.

        On deny, sends the 401/403 response itself and returns False — the
        verb handler must return immediately. On allow with the proxy token,
        sets ``self._tokenpak_user_id`` (SHA-256 hex of the supplied token)
        for downstream telemetry.
        """
        client_ip = self.client_address[0] if self.client_address else ""
        decision = _check_proxy_auth(client_ip, self.headers)
        # Always initialise the slot so downstream code can rely on it.
        if not hasattr(self, "_tokenpak_user_id"):
            self._tokenpak_user_id: str | None = None
        if not decision.allowed:
            try:
                self.send_response(decision.status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(decision.error_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(decision.error_body)
            except Exception:
                pass
            return False
        if decision.user_id_hash:
            self._tokenpak_user_id = decision.user_id_hash
        return True

    def _declare_length(self, body: bytes | None, received: bytes | None) -> None:
        """Declare the length of a body that TokenPak changed.

        The router refuses a body that does not match the length that the client declared,
        and the request would go on without its provider and model.
        """
        if body is not None and body is not received:
            del self.headers["Content-Length"]
            self.headers["Content-Length"] = str(len(body))

    def _admit_request(self) -> bool:
        """Run the proxy auth gate, the request-target policy (TPK-001), then check the
        token of the dashboard and the body size."""
        return (
            self._enforce_proxy_auth()
            and self._enforce_request_target()
            and self._allow_dashboard_data()
            and self._accept_body_framing()
            and self._take_named_route()
            and self._take_gateway_request()
        )

    def _take_named_route(self) -> bool:
        """Read ``/p/<provider>/`` and leave the path below it in ``self.path``.

        Any other request keeps its path. False after a refusal.
        """
        self._named_route = None
        if not isinstance(self.path, str) or not _named_routes.is_named(self.path):
            return True
        try:
            self._named_route = self._ps.named_routes.resolve(self.path, self.headers)
        except _named_routes._Refused as refused:
            self._send_policy_refusal(refused.status, refused.kind, str(refused))
            return False
        self.path = self._named_route.path
        return True

    def _take_gateway_request(self) -> bool:
        """Answer ``/gateway/v1/models``, or make an inference request a named route.

        The model in the body names the provider. After this the request is the same as
        one to ``/p/<provider>/``. Any other request keeps its path and its body, which
        is not read here. A named route is resolved already, and its provider may have
        a ``/gateway`` path of its own. False after an answer.
        """
        if self._named_route is not None:
            return True
        if not isinstance(self.path, str) or not _model_gateway.is_gateway(self.path):
            return True
        gateway = self._ps.model_gateway
        if not gateway.models:
            return True  # Nobody configured one, so the path is unknown.
        try:
            allowed = gateway.method_of(self.path)
            if self.command != allowed:
                spec = match_short_resource_path(_model_gateway.path_below(self.path))
                error, _ = method_not_allowed_error(self.command, self.path, spec)
                self._send_json_error(405, error, extra_headers={"Allow": allowed})
                return False
            if allowed == "GET":
                self._send_json(gateway.catalog(self.headers))
                return False
            if self._ps.shutdown.is_shutting_down:
                self._send_503_shutdown()
                return False
            received = self._read_gateway_body()
            self._named_route, body = gateway.route(self.path, self.headers, received)
        except _named_routes._Refused as refused:
            self._send_policy_refusal(refused.status, refused.kind, str(refused))
            return False
        self._declare_length(body, received)
        del self.headers["Content-MD5"]  # It was the one of the body before the change.
        self.rfile.close()
        self.rfile = io.BytesIO(body)
        self.path = self._named_route.path
        return True

    def _read_gateway_body(self) -> bytes:
        """The body without its compression, so that the model in it can be read."""
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        if len(body) < length:
            raise _named_routes._Refused(400, "invalid_request_body", "The request body is cut.")
        try:
            # Two codings together are no name of a coding, so they are refused too.
            codings = ",".join(self.headers.get_all("Content-Encoding") or ())
            body, decoded = decode_body(body, codings)
        except BodyTooLarge as exc:
            raise _named_routes._Refused(413, "request_too_large", str(exc)) from None
        except ValueError:
            raise _named_routes._Refused(
                415,
                "unsupported_request_encoding",
                "TokenPak could not decode the request body. Send identity, gzip or zstd content.",
            ) from None
        if decoded:
            del self.headers["Content-Encoding"]
        return body

    def _route_short_path(self, path: str) -> Any:
        """Route *path* to the provider that the client named, else to the detected one."""
        router, named = self._ps.router, self._named_route
        if named is None:
            return router.route(path, dict(self.headers))
        return router._route_to(named.provider, path, dict(self.headers))

    def _forward_named_route(self, method: str) -> None:
        """Forward a named route. No endpoint of the proxy itself is below a provider name."""
        if self._ps.shutdown.is_shutting_down:
            self._send_503_shutdown()
        elif method != "POST":
            self._forward_resource_path(method)
        elif self.path.partition("?")[0] == "/v1/messages/count_tokens":
            self._handle_count_tokens()
        else:
            self._forward_short_post()

    def _allow_dashboard_data(self) -> bool:
        refused = _dashboard_refusal(self.path, self.headers)
        if refused is not None:
            self._send_policy_refusal(*refused)
        return refused is None

    def _accept_body_framing(self) -> bool:
        """Make sure that ``Content-Length`` gives the size of the body.

        All readers of the body use that header, and a body in chunks has none. Such
        a body is read here, and the readers get it with its size.
        """
        headers = getattr(self, "headers", None)
        if headers is None or getattr(self, "command", None) == "CONNECT":
            return True
        # A client can send a header twice, with another value.
        lines = [(name.lower(), value.strip()) for name, value in headers.items()]
        codings = [value.lower() for name, value in lines if name == "transfer-encoding"]
        lengths = {value for name, value in lines if name == "content-length"}
        try:
            if codings:
                if lengths or codings != ["chunked"]:
                    raise ValueError("Send the body with Content-Length, or in chunks only.")
                path = getattr(self, "path", "").split("?")[0]
                timed = path == "/v1/messages/session-economics"
                if timed:
                    self._client.deadline = time.perf_counter() + self._economics_body_seconds
                body = read_chunked(self.rfile, body_limit())
                # Kept after an error: the answer below reads it, and the connection ends.
                if timed:
                    self._client.deadline = None
                del headers["Transfer-Encoding"]
                headers["Content-Length"] = str(len(body))
                self.rfile.close()
                self.rfile = io.BytesIO(body)
            elif lengths:
                if len(lengths) > 1 or not (length := lengths.pop()).isdigit():
                    raise ValueError("Content-Length is not one number.")
                if int(length) > MOST_DECLARED:
                    raise BodyTooLarge(MOST_DECLARED)
        except _ClientStalled:
            if self._client.deadline is None or time.perf_counter() < self._client.deadline:
                raise  # The general limit for clients has its own answer.
            self._send_policy_refusal(
                408, "request_timeout", "The request body did not arrive in time."
            )
            return False
        except BodyTooLarge as exc:
            self._send_policy_refusal(413, "request_too_large", str(exc))
            return False
        except ValueError as exc:
            self._send_policy_refusal(400, "invalid_request_body", str(exc))
            return False
        return True

    def _send_policy_refusal(self, status: int, error_type: str, message: str) -> None:
        body = json.dumps({"error": {"type": error_type, "message": message}}).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if getattr(self, "command", None) != "HEAD":
                self.wfile.write(body)
        except Exception:
            pass
        self.close_connection = True

    def _enforce_request_target(self) -> bool:
        """Refuse forward-proxy targets and Host names outside the policy.

        An absolute-form request (``POST http://host/...``) may only reach a
        provider host, a configured custom provider, a host the server was
        built to intercept, or a host in ``TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS``.
        Any other request addresses a local endpoint, so its ``Host`` header
        must name this proxy (see ``_local_host_header_allowed``). CONNECT
        targets are checked in :meth:`do_CONNECT`.
        """
        ps = self._ps
        intercept_hosts = getattr(ps, "_intercept_hosts", None)
        path = self.path
        if getattr(self, "command", None) == "CONNECT":
            return True
        if isinstance(path, str) and path.startswith("http"):
            try:
                parsed = urlparse(path)
                scheme = parsed.scheme.lower()
                host = parsed.hostname or ""
                port = parsed.port
                if port is None:
                    port = {"http": 80, "https": 443}.get(scheme)
            except (ValueError, TypeError):
                scheme, host, port = "", "", None
            if scheme in ("http", "https") and _forward_target_allowed(host, intercept_hosts, port):
                return True
            self._send_policy_refusal(
                403,
                "forward_target_not_allowed",
                "This proxy only forwards to configured provider hosts. Add the host to "
                f"{_FORWARD_ALLOW_ENV} to allow it.",
            )
            return False
        headers = getattr(self, "headers", None)
        if headers is None:
            host_values = []
        elif hasattr(headers, "get_all"):
            host_values = headers.get_all("Host") or []
        else:
            # Handlers built without a parsed request carry a plain mapping.
            host_values = [v for k, v in headers.items() if str(k).lower() == "host"]
        if not host_values:
            return True
        if len(host_values) == 1 and _local_host_header_allowed(
            host_values[0],
            bind_host=getattr(ps, "host", ""),
            intercept_hosts=intercept_hosts,
        ):
            return True
        self._send_policy_refusal(
            403,
            "host_not_allowed",
            "The Host header does not name this proxy. Add the name to "
            f"{_HOST_ALLOW_ENV} to allow it.",
        )
        return False

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Override the stdlib HTML error page. Every client hitting this
        # proxy is expecting an API-style JSON error, and leaking the
        # default HTML to a chat bot or SDK produces garbage output.
        try:
            short, long = self.responses.get(code, ("Unknown", "Unknown"))
        except Exception:
            short, long = "Error", ""
        body = json.dumps(
            {
                "error": {
                    "type": "proxy_error",
                    "code": code,
                    "message": message or short,
                    "detail": explain or long,
                }
            }
        ).encode("utf-8")
        try:
            self.send_response(code, message or short)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD" and code >= 200 and code not in (204, 304):
                self.wfile.write(body)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # CONNECT tunnelling (HTTPS MITM passthrough)
    # ------------------------------------------------------------------

    def do_CONNECT(self) -> None:
        if not self._admit_request():
            return
        from .router import _host_header_parts

        parts = _host_header_parts(self.path) if isinstance(self.path, str) else None
        if parts is None:
            self._send_policy_refusal(400, "invalid_connect_target", "Invalid CONNECT target.")
            return
        host, port = parts[0], parts[1] if parts[1] is not None else 443
        if not 1 <= port <= 65535:
            self._send_policy_refusal(400, "invalid_connect_target", "Invalid CONNECT port.")
            return
        if not _forward_target_allowed(host, getattr(self._ps, "_intercept_hosts", None), port):
            self._send_policy_refusal(
                403,
                "forward_target_not_allowed",
                "This proxy only tunnels to configured provider hosts. Add the host to "
                f"{_FORWARD_ALLOW_ENV} to allow it.",
            )
            return
        known_provider = _host_in_domains(_normalize_policy_host(host), _FORWARD_PROVIDER_DOMAINS)
        if known_provider and self._refuse_compliance_route():
            return
        self._run_accounted_forward(lambda: self._tunnel(host, port))

    def _tunnel(self, host: str, port: int) -> None:
        try:
            self._guard_accounting.before_send()
            remote = socket.create_connection((host, port), timeout=30)
        except Exception as e:
            self.send_error(502, f"Cannot connect to {host}:{port}: {e}")
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        client = self.connection
        client.setblocking(False)
        remote.setblocking(False)
        # Data that a side did not take yet. The client can send data with its request.
        waiting = {remote: self.rfile.peek(), client: b""}
        directions = [(client, remote), (remote, client)]
        last_activity = time.time()
        with remote:
            while directions and time.time() - last_activity < 120:
                moved = False
                for src, dst in tuple(directions):
                    try:
                        if not waiting[dst]:
                            waiting[dst] = src.recv(65536)
                            if not waiting[dst]:
                                directions.remove((src, dst))
                                dst.shutdown(socket.SHUT_WR)
                                continue
                        waiting[dst] = waiting[dst][dst.send(waiting[dst]) :]
                        moved = True
                    except BlockingIOError:
                        pass
                    except OSError:
                        return
                if moved:
                    last_activity = time.time()
                else:
                    time.sleep(0.01)

    # ------------------------------------------------------------------
    # HTTP verbs
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._admit_request():
            return
        if self._named_route is not None:
            self._forward_named_route("GET")
            return
        ps = self._ps
        path = self.path

        # App-level /tpk/v1/* endpoints — proxy-owned resources (vault, budget,
        # journal, …) exposed over REST so the companion + external tools can
        # consume them without reaching into the Python package.
        # Registered BEFORE health so shutdown doesn't steal /tpk/v1/health.
        try:
            from tokenpak.proxy.app_endpoints import try_handle_get as _tp_try_get

            if _tp_try_get(self):
                return
        except Exception as _exc:
            import sys as _sys

            print(f"[tokenpak] app endpoint dispatch error: {_exc}", file=_sys.stderr)
            if _is_app_endpoint_path(path):
                self._send_app_endpoint_dispatch_error(_exc)
                return

        # Always allow /health during shutdown (needed for health-check polling)
        if path == "/health" or path.startswith("/health?"):
            from urllib.parse import parse_qs
            from urllib.parse import urlparse as _urlparse

            parsed_path = _urlparse(path)
            health_query = parse_qs(parsed_path.query)
            deep = health_query.get("deep", ["false"])[0].lower() in ("true", "1", "yes")
            self._send_json(ps.health(deep=deep))
            return

        if path.split("?")[0] == "/ready":
            status, answer = ready_answer(ps)
            self._send_json(answer, status)
            return

        if path == "/status":
            self._send_json(ps.status())
            return

        # Reject new proxied requests while shutting down
        if ps.shutdown.is_shutting_down and path.startswith("http"):
            self._send_503_shutdown()
            return
        if path == "/metrics":
            from tokenpak.telemetry.monitoring.metrics import ProxyMetricsCollector

            collector = ProxyMetricsCollector(proxy_server=ps)
            body = collector.collect().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/metrics/dashboard":
            self._handle_metrics_dashboard()
            return
        if path.startswith("/dashboard"):
            # Serve dashboard UI files. Strip query strings before filesystem
            # lookup so `/dashboard?mode=cli` still serves the local dashboard
            # shell; the page reads the mode query parameter client-side.
            import asyncio
            from urllib.parse import parse_qs
            from urllib.parse import urlparse as _urlparse

            from tokenpak.dashboard import CCI09_DASHBOARD_MODES, serve_dashboard_file

            dashboard_request = _urlparse(path)
            mode = parse_qs(dashboard_request.query).get("mode", [None])[0]
            if mode and mode not in CCI09_DASHBOARD_MODES:
                self.send_error(404)
                return

            route_path = dashboard_request.path
            dashboard_path = route_path[10:]  # Remove '/dashboard' prefix
            if not dashboard_path:
                dashboard_path = "/"

            # Serve the file
            result = asyncio.run(serve_dashboard_file(dashboard_path))
            if result:
                content, mime_type = result
                body = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", mime_type + "; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)
            return
        if path == "/degradation":
            from .degradation import get_degradation_tracker

            self._send_json(get_degradation_tracker().summary())
            return
        if path == "/circuit-breakers":
            registry = get_circuit_breaker_registry()
            try:
                _sess_pool_info = ps._connection_pool.session_client_snapshot()
            except Exception:
                _sess_pool_info = {"count": 0, "cap": 0, "idle_secs": 0.0, "keys": []}
            self._send_json(
                {
                    "enabled": registry.enabled,
                    "circuit_breakers": registry.all_statuses(),
                    "upstream_concurrency": {
                        "limit_per_provider": _UPSTREAM_CONCURRENCY,
                        "acquire_timeout_seconds": _UPSTREAM_ACQUIRE_TIMEOUT,
                        "in_flight": get_upstream_inflight_snapshot(),
                    },
                    "session_client_pool": _sess_pool_info,
                }
            )
            return
        if path == "/inflight":
            from .inflight_endpoint import build_response as _inflight_build_response

            self._send_json(_inflight_build_response())
            return
        if path == "/stats":
            self._send_json(ps.stats())
            return
        if path == "/stats/last":
            self._send_json(ps.last_request_stats())
            return
        if path == "/stats/session":
            self._send_json(ps.session_stats())
            return
        if path == "/cache-stats":
            from tokenpak.proxy.token_cache import cache_stats as local_counts

            payload = _get_cache_collector().summary()
            payload.update(local_counts())
            # Additive: merge the DB-backed, cache_origin-attributed 24h window
            # alongside the existing in-memory session summary. The in-memory
            # collector above tracks provider cache hits only (no origin
            # attribution); window_24h is the source for the TokenPak-vs-
            # provider hit rate split and the client/proxy/unknown breakdown.
            db_path = str(ps.monitor.db_path) if ps.monitor is not None else None
            payload["window_24h"] = _get_cache_stats_by_window(hours=24, db_path=db_path)
            self._send_json(payload)
            return
        if path == "/v1/cache-audit" or path.startswith("/v1/cache-audit?"):
            from urllib.parse import parse_qs as _pqs_ca
            from urllib.parse import urlparse as _up_ca

            from tokenpak.proxy.cache_audit import run_cache_audit as _run_ca

            qs = _pqs_ca(_up_ca(path).query)
            hours_raw = qs.get("hours", ["24"])[0]
            try:
                hours_v = (
                    None
                    if str(hours_raw).lower() in ("all", "none", "0")
                    else max(1, int(hours_raw))
                )
            except (ValueError, TypeError):
                hours_v = 24
            model_q = str(qs.get("model", [""])[0] or "").strip()
            sess_q = str(qs.get("session_id", [""])[0] or "").strip()
            db_target = _handler_monitor_db_path(self)
            try:
                audit_report = _run_ca(
                    db_target,
                    hours=hours_v,
                    model=model_q,
                    session_id=sess_q,
                )
                self._send_json(audit_report)
            except Exception as exc:
                self._send_json({"error": str(exc)})
            return
        if path == "/v1/paks/handoffs" or path.startswith("/v1/paks/handoffs?"):
            from itertools import islice
            from urllib.parse import parse_qs as _pqs_hf
            from urllib.parse import urlparse as _up_hf

            from tokenpak.proxy._handoff_check import older_files, read_saved_handoffs
            from tokenpak.proxy.reroute import load_reroute_config as _rr_cfg_load

            qs = _pqs_hf(_up_hf(path).query)
            try:
                limit_v = max(1, min(100, int(qs.get("limit", ["20"])[0])))
            except (ValueError, TypeError):
                limit_v = 20
            sess_filter = str(qs.get("session_id", [""])[0] or "").strip()
            hdir = _rr_cfg_load().resolved_handoff_dir()
            items = list(islice(read_saved_handoffs(hdir, sess_filter), limit_v))
            count = sum("omitted" not in item for item in items)
            answer = {"handoffs": items, "count": count, "handoff_dir": str(hdir)}
            self._send_json({**answer, "older_files": older_files(hdir)})
            return
        if path == "/v1/reroute/scan" or path.startswith("/v1/reroute/scan?"):
            from urllib.parse import parse_qs as _pqs_rr
            from urllib.parse import urlparse as _up_rr

            from tokenpak.proxy.reroute import (
                load_reroute_config as _rr_cfg_load2,
            )
            from tokenpak.proxy.reroute import (
                scan_recent_reroute_opportunities as _rr_scan,
            )

            qs = _pqs_rr(_up_rr(path).query)
            hours_raw = qs.get("hours", ["24"])[0]
            try:
                hours_rr = (
                    0 if str(hours_raw).lower() in ("all", "none", "0") else max(1, int(hours_raw))
                )
            except (ValueError, TypeError):
                hours_rr = 24
            cfg = _rr_cfg_load2()
            db_target = _handler_monitor_db_path(self)
            try:
                scan = _rr_scan(db_target, hours=hours_rr, config=cfg)
            except Exception as exc:
                scan = {
                    "db_path": db_target,
                    "sessions_scanned": 0,
                    "reroute_candidates": 0,
                    "estimated_saveable_usd": 0.0,
                    "sessions": [],
                    "error": str(exc),
                }
            self._send_json(
                {
                    "config": {
                        "enabled": cfg.enabled,
                        "mode": cfg.mode,
                        "horizon_turns": cfg.horizon_turns,
                        "min_history_tokens": cfg.min_history_tokens,
                        "min_savings_usd": cfg.min_savings_usd,
                        "min_savings_pct": cfg.min_savings_pct,
                        "drift_threshold": cfg.drift_threshold,
                        "cache_ttl_seconds": cfg.cache_ttl_seconds,
                    },
                    "scan": scan,
                }
            )
            return
        if path.split("?")[0] == "/v1/dashboard/summary":
            self._send_json({"status": ps.status(), **self._dashboard_summary()})
            return
        if (
            path == "/v1/guard/summary"
            or path.startswith("/v1/guard/summary?")
            or path == "/v1/spend-guard/summary"
            or path.startswith("/v1/spend-guard/summary?")
        ):
            import sqlite3 as _sq_sg
            from contextlib import closing as _closing_sg

            from tokenpak.proxy._guard_limit_rules import recent_model_limits
            from tokenpak.proxy.tokenpak_guard._explain import shown_events
            from tokenpak.proxy.tokenpak_guard.policy import load_config as _sg_load_cfg
            from tokenpak.proxy.tokenpak_guard.request_accounting import _admission_config

            summary = self._dashboard_summary()
            hours_sg = cast("int | None", summary["window_hours"])
            # None: the settings or the ledger cannot be read.
            model_limits: list[dict[str, Any]] | None = None

            try:
                sg_cfg = _admission_config(getattr(ps, "_guard_serving_basis", None))
                cfg_out: dict[str, Any] = {
                    "enabled": bool(getattr(sg_cfg, "enabled", True)),
                    "default_basis": str(
                        getattr(sg_cfg, "default_basis", "context_window_percent")
                    ),
                    "soft_context_pct": int(getattr(sg_cfg, "default_context_window_percent", 90)),
                    "hard_context_pct": int(
                        getattr(sg_cfg, "hard_stop_context_window_percent", 100)
                    ),
                    "warn_tokens": int(getattr(sg_cfg, "warn_tokens", 100_000)),
                    "block_tokens": int(getattr(sg_cfg, "block_tokens", 500_000)),
                    "hard_block_tokens": int(getattr(sg_cfg, "hard_block_tokens", 1_000_000)),
                    "warn_cost_usd": float(getattr(sg_cfg, "warn_cost_usd", 2.0)),
                    "block_cost_usd": float(getattr(sg_cfg, "block_cost_usd", 0.0)),
                    "hard_block_cost_usd": float(getattr(sg_cfg, "hard_block_cost_usd", 0.0)),
                    "session_block_cost_usd": float(getattr(sg_cfg, "session_block_cost_usd", 0.0)),
                }
                audit_path = Path(os.path.expanduser(str(getattr(sg_cfg, "audit_db_path", ""))))
                model_limits = recent_model_limits(sg_cfg, _handler_monitor_db_path(self), hours_sg)
            except Exception:
                cfg_out = {"enabled": True, "default_basis": "context_window_percent"}
                try:  # Admission refuses now. The events are still those from the start.
                    audit_path = Path(os.path.expanduser(_sg_load_cfg().audit_db_path))
                except Exception:
                    audit_path = Path(_paths.write_home() / "spend_guard.db")

            # Read TokenPakGuard audit rows strictly read-only if DB exists.
            counts = {
                "blocks": 0,
                "hard_blocks": 0,
                "warns": 0,
                "approvals": 0,
                "cancels": 0,
                "total": 0,
            }
            recent_events: list[dict[str, Any]] = []
            cutoff_ts = (time.time() - hours_sg * 3600.0) if hours_sg else 0.0
            if audit_path.is_file():
                try:
                    with _closing_sg(_sq_sg.connect(str(audit_path), timeout=2.0)) as aconn:
                        aconn.execute("PRAGMA query_only = ON")
                        aconn.row_factory = _sq_sg.Row
                        tbls = {
                            str(r[0])
                            for r in aconn.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).fetchall()
                        }
                        if "spend_guard_audit" in tbls:
                            arows = aconn.execute(
                                "SELECT ts, session_id, event_type, decision, reason, "
                                "projected_tokens, projected_cost_usd, extra_json "
                                "FROM spend_guard_audit WHERE ts >= ? ORDER BY ts DESC LIMIT 200",
                                (cutoff_ts,),
                            ).fetchall()
                            for r in arows:
                                et = str(r["event_type"] or "")
                                counts["total"] += 1
                                if et == "block":
                                    counts["blocks"] += 1
                                elif et == "hard_block":
                                    counts["hard_blocks"] += 1
                                elif et == "warn":
                                    counts["warns"] += 1
                                elif et in ("approve_yes", "tip_bypass", "replay"):
                                    counts["approvals"] += 1
                                elif et in ("cancel", "cancel_no"):
                                    counts["cancels"] += 1
                            recent_events = shown_events(aconn, arows[:20])
                except Exception:
                    pass

            self._send_json(
                {
                    "config": cfg_out,
                    "window_hours": hours_sg,
                    "window": summary["window"],
                    "counts": counts,
                    "recent_events": recent_events,
                    "model_limits": model_limits,
                }
            )
            return
        if path == "/savings" or path.startswith("/savings?"):
            from datetime import date as _date

            if ps.monitor is None:
                self._send_json({"available": False, "reason": "monitor_disabled"})
                return
            from urllib.parse import parse_qs as _pqs_sv
            from urllib.parse import urlparse as _up_sv

            since_q = _pqs_sv(_up_sv(path).query).get("since", [None])[0]
            since = since_q or _date.today().isoformat()
            try:
                report = ps.monitor.get_savings_report(since=since)
                report["available"] = True
                report["since"] = since
                self._send_json(report)
            except Exception as exc:
                self._send_json({"available": False, "reason": str(exc)})
            return
        if path == "/recent" or path.startswith("/recent?"):
            from urllib.parse import parse_qs as _pqs_rc
            from urllib.parse import urlparse as _up_rc

            if ps.monitor is None:
                self._send_json({"requests": []})
                return
            try:
                limit_q = _pqs_rc(_up_rc(path).query).get("limit", ["20"])[0]
                limit = max(1, min(int(limit_q), 20))
            except (ValueError, TypeError):
                limit = 20
            try:
                self._send_json({"requests": ps.monitor.recent(limit)})
            except Exception:
                self._send_json({"requests": []})
            return
        if path == "/api/goals":
            # Get all goals with progress
            from tokenpak.cli.goals import GoalManager

            try:
                manager = GoalManager()
                goals = manager.list_goals()
                response = {}
                for goal in goals:
                    progress = manager.get_progress(goal.goal_id)
                    if progress:
                        response[goal.goal_id] = {
                            "goal": goal.to_dict(),
                            "progress": progress.to_dict(),
                        }
                self._send_json(response)
            except Exception as e:
                self._send_json({"error": str(e)})
            return
        if path == "/traces":
            traces = ps.trace_storage.get_all()
            self._send_json({"traces": [t.to_dict() for t in traces], "count": len(traces)})
            return
        if path == "/trace/last":
            trace = ps.trace_storage.get_last()
            if trace:
                self._send_json(trace.to_dict())
            else:
                self._send_json({"error": "no_traces"})
            return
        if path.startswith("/trace/"):
            rid = path.split("/trace/", 1)[1]
            trace = ps.trace_storage.get_by_id(rid)
            if trace:
                self._send_json(trace.to_dict())
            else:
                self._send_json({"error": "not_found", "request_id": rid})
            return
        if path.startswith("/v1/sessions"):
            # Session filter + pagination endpoint
            # GET /v1/sessions?model=&from=&to=&status=&limit=&offset=
            session_query = ""
            if "?" in path:
                _, session_query = path.split("?", 1)
            ps = self._ps
            try:
                params = FilterParams.from_query_string(session_query)
            except (ValueError, TypeError) as exc:
                err = json.dumps({"error": "invalid_params", "detail": str(exc)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            sf = ps.session_filter
            session_result = sf.query(params)
            models = sf.distinct_models()
            session_result["models"] = models
            self._send_json(session_result)
            return
        if is_models_catalog_path(path):
            try:
                route = ps.router.route(path, dict(self.headers))
            except ValueError as exc:
                self._send_route_error(exc)
                return
            if route.provider == "google":
                if ps.shutdown.is_shutting_down:
                    self._send_503_shutdown()
                    return
                g_spec = match_google_short_path(path)
                if g_spec is not None and "GET" not in g_spec.allowed_methods:
                    body, allow_header = method_not_allowed_error("GET", path, g_spec)
                    self._send_json_error(405, body, extra_headers={"Allow": allow_header})
                    return
            if route.auth_type == "oauth" and route.provider != "openai-codex":
                # A subscription OAuth bearer cannot list API-platform
                # models, and this request matched no subscription catalog
                # route. Report that this upstream source contributed no
                # additional models instead of forwarding the bearer to an
                # incompatible endpoint and surfacing a misleading 403.
                self._send_json({"models": []})
                return
            # Codex subscription sessions reach here with the router's
            # catalog rewrite (the ChatGPT backend model catalog) and the
            # caller's own credential. Newer Codex clients require a
            # non-empty catalog from their configured provider before the
            # interactive UI proceeds, so an empty stub would park them at
            # startup; the forwarded catalog keeps schema and model set
            # current without the proxy maintaining its own copy.
            self._proxy_to(route.full_url, "GET")
            return
        self._forward_resource_path("GET")

    def do_POST(self) -> None:
        if not self._admit_request():
            return
        if self._named_route is not None:
            self._forward_named_route("POST")
            return
        ps = self._ps

        # App-level /tpk/v1/* POST endpoints — reserved for future compress,
        # optimize, budget event, journal write, etc. See app_endpoints.py.
        try:
            from tokenpak.proxy.app_endpoints import try_handle_post as _tp_try_post

            if _tp_try_post(self):
                return
        except _ClientStalled:
            raise
        except Exception as _exc:
            import sys as _sys

            print(f"[tokenpak] app endpoint POST dispatch error: {_exc}", file=_sys.stderr)
            if _is_app_endpoint_path(self.path):
                self._send_app_endpoint_dispatch_error(_exc)
                return

        if ps.shutdown.is_shutting_down and self.path.startswith(("http", "/v1/", *GOOGLE_PATHS)):
            self._send_503_shutdown()
            return
        if self.path.startswith("http"):
            self._proxy_to(self.path, "POST")
        elif self.path == "/v1/export/csv":
            # CSV export endpoint — reads body, returns downloadable CSV
            ps = self._ps
            content_length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            traces = [t.to_dict() for t in ps.trace_storage.get_all()]
            stats = ps.session_stats()
            body, status, headers = ExportAPI.handle(
                raw_body=raw_body,
                traces=traces,
                session_stats=stats,
            )
            self.send_response(status)
            for k, v in headers.items():
                # The proxy serves local clients only; it never grants
                # cross-origin reads to every web page (TPK-001).
                if k.lower() == "access-control-allow-origin":
                    continue
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        elif self.path.split("?")[0] in ("/ingest", "/ingest/batch"):
            from tokenpak.proxy._usage_ingest import _read_usage

            status, result = _read_usage(ps, self.path.split("?")[0], self.headers, self.rfile)
            body = json.dumps(result).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.split("?")[0] == "/v1/messages/count_tokens":
            self._handle_count_tokens()
        elif self.path.split("?")[0] == "/v1/messages/session-economics":
            self._handle_session_economics()
        elif self.path.split("?")[0] == "/v1/messages/forecast":
            self._handle_cost_forecast()
        elif self.path.split("?")[0] == "/v1/messages/reroute":
            self._handle_session_reroute()
        elif self.path.startswith("/v1/messages/"):
            # Allowlisted /v1/messages/* subpaths and default passthrough for
            # future Anthropic POST additions (rejecting GET/DELETE-only shapes).
            self._forward_short_post()
        elif self.path.startswith(("/v1/", *GOOGLE_PATHS)):
            self._forward_short_post()
        elif self.path.startswith("/codex/"):
            # ChatGPT Codex subscription backend. OpenClaw's
            # tokenpak-openai-codex provider posts to /codex/responses
            # with a placeholder bearer; _proxy_to_inner injects the real
            # JWT from ~/.codex/auth.json (see lines 1142-1160) and
            # rewrites the upstream to chatgpt.com/backend-api.
            if has_unsafe_short_path(self.path):
                self._send_json_error(404, unsupported_path_error("POST", self.path))
                return
            self._proxy_to(f"https://chatgpt.com/backend-api{self.path}", "POST")
        else:
            self._send_json_error(404, unsupported_path_error("POST", self.path))

    def do_PUT(self) -> None:
        self._forward_resource_request("PUT")

    def do_PATCH(self) -> None:
        self._forward_resource_request("PATCH")

    def do_DELETE(self) -> None:
        self._forward_resource_request("DELETE")

    def do_HEAD(self) -> None:
        self._refuse_unsupported_verb("HEAD")

    def do_OPTIONS(self) -> None:
        self._refuse_unsupported_verb("OPTIONS")

    def _send_route_error(self, exc: ValueError) -> None:
        msg = str(exc)
        err_type = (
            "credential_vendor_mismatch"
            if msg.startswith("Credential vendor mismatch:")
            else "invalid_request"
        )
        self._send_policy_refusal(400, err_type, msg)

    def _send_json_error(
        self,
        status: int,
        body: bytes,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for key, value in extra_headers.items():
                    if value is not None:
                        self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            if getattr(self, "command", None) != "HEAD" and status not in (204, 304):
                self.wfile.write(body)
        except Exception as exc:
            log_safely(
                logger.debug,
                "tokenpak.proxy: failed writing JSON error response (%s)",
                type(exc).__name__,
            )
        self.close_connection = True

    def _check_shared_provider_signal(
        self, ps: Any, method: str, target_url: str, spec: Any, route: Any
    ) -> bool:
        """Verify shared /v1/files* requests carry a vendor signal or configured credential."""
        if (
            self._named_route is not None
            or not spec.shared_provider
            or has_explicit_vendor_signal(target_url, dict(self.headers), route.provider)
        ):
            return True
        try:
            has_configured = self._has_configured_upstream_credential(ps, route)
        except Exception as exc:
            log_safely(
                logger.warning,
                "tokenpak.proxy: credential resolution failed on shared %s %s (%s)",
                method,
                spec.template,
                type(exc).__name__,
            )
            self._send_policy_refusal(
                500,
                "credential_resolution_error",
                "Failed to inspect configured credentials for this resource path.",
            )
            return False
        if not has_configured:
            self._send_json_error(400, ambiguous_provider_path_error(method, target_url, spec))
            return False
        return True

    def _refuse_unsupported_verb(self, method: str) -> None:
        if not self._admit_request():
            return
        spec = None
        if not self.path.startswith("http"):
            _use_google_spec = False
            try:
                _route = self._route_short_path(self.path)
                _use_google_spec = _route.provider == "google"
            except Exception as exc:
                log_safely(
                    logger.debug,
                    "tokenpak.proxy: route lookup during %s 405 fell back to heuristic (%s)",
                    method,
                    type(exc).__name__,
                )
                _use_google_spec = (
                    self.path.startswith(("/v1beta/", "/v1alpha/", "/upload/"))
                    or bool(self.headers.get("x-goog-api-key"))
                    or has_google_key(self.path)
                )
            spec = (
                match_google_short_path(self.path) or match_short_resource_path(self.path)
                if _use_google_spec
                else match_short_resource_path(self.path) or match_google_short_path(self.path)
            )
        body, allow_header = method_not_allowed_error(method, self.path, spec)
        self._send_json_error(405, body, extra_headers={"Allow": allow_header})

    def _forward_short_post(self) -> None:
        """Validate and forward a short-path POST under /v1/* or Google prefixes."""
        ps = self._ps
        if has_unsafe_short_path(self.path):
            self._send_json_error(404, unsupported_path_error("POST", self.path))
            return
        try:
            route = self._route_short_path(self.path)
        except ValueError as exc:
            self._send_route_error(exc)
            return
        if route.provider == "google":
            g_spec = match_google_short_path(self.path)
            if g_spec is not None and "POST" not in g_spec.allowed_methods:
                body, allow_header = method_not_allowed_error("POST", self.path, g_spec)
                self._send_json_error(405, body, extra_headers={"Allow": allow_header})
                return
        else:
            spec = match_short_resource_path(self.path)
            if spec is not None:
                if "POST" not in spec.allowed_methods:
                    body, allow_header = method_not_allowed_error("POST", self.path, spec)
                    self._send_json_error(405, body, extra_headers={"Allow": allow_header})
                    return
                if not self._check_shared_provider_signal(ps, "POST", self.path, spec, route):
                    return
                if route.provider == "openai-codex" and spec.reject_codex_oauth:
                    self._send_json_error(
                        404, unsupported_codex_path_error("POST", self.path, spec)
                    )
                    return
                if (
                    spec.providers is not None
                    and not route.provider.startswith("custom-")
                    and route.provider not in spec.providers
                ):
                    self._send_json_error(
                        400,
                        provider_path_mismatch_error("POST", self.path, spec, route.provider),
                    )
                    return
        self._proxy_to(route.full_url, "POST")

    def _forward_resource_request(self, method: str) -> None:
        if self._admit_request():
            self._forward_resource_path(method)

    def _forward_resource_path(self, method: str) -> None:
        """Forward an absolute provider URL, an allowlisted short OpenAI or Anthropic
        resource path, or a safe short Google path.

        Unsupported non-POST short paths return actionable 404 JSON; unsupported
        methods on known resource paths return actionable 405 JSON with an
        ``Allow`` header.
        """
        ps = self._ps
        target_url = self.path
        if not target_url.startswith("http"):
            # A model name can have an encoded slash, which another path cannot.
            if not is_models_catalog_path(target_url) and (
                not target_url.startswith(("/v1/", *GOOGLE_PATHS))
                or has_unsafe_short_path(target_url)
            ):
                self._send_json_error(404, unsupported_path_error(method, target_url))
                return
            try:
                route = self._route_short_path(target_url)
            except ValueError as exc:
                self._send_route_error(exc)
                return
            if ps.shutdown.is_shutting_down:
                self._send_503_shutdown()
                return
            if route.provider == "google":
                g_spec = match_google_short_path(target_url)
                if g_spec is not None and method not in g_spec.allowed_methods:
                    body, allow_header = method_not_allowed_error(method, target_url, g_spec)
                    self._send_json_error(405, body, extra_headers={"Allow": allow_header})
                    return
            else:
                spec = match_short_resource_path(target_url)
                if spec is None:
                    self._send_json_error(404, unsupported_path_error(method, target_url))
                    return
                if method not in spec.allowed_methods:
                    body, allow_header = method_not_allowed_error(method, target_url, spec)
                    self._send_json_error(405, body, extra_headers={"Allow": allow_header})
                    return
                if not self._check_shared_provider_signal(ps, method, target_url, spec, route):
                    return
                if route.provider == "openai-codex" and spec.reject_codex_oauth:
                    self._send_json_error(
                        404, unsupported_codex_path_error(method, target_url, spec)
                    )
                    return
                if (
                    spec.providers is not None
                    and not route.provider.startswith("custom-")
                    and route.provider not in spec.providers
                ):
                    self._send_json_error(
                        400,
                        provider_path_mismatch_error(method, target_url, spec, route.provider),
                    )
                    return
            target_url = route.full_url
        elif ps.shutdown.is_shutting_down:
            self._send_503_shutdown()
            return
        self._proxy_to(target_url, method)

    _forward_full_url_or_google_path = _forward_resource_path

    def _send_503_shutdown(self) -> None:
        """Return 503 Service Unavailable during graceful shutdown drain."""
        body = json.dumps(
            {
                "error": {
                    "type": "service_unavailable",
                    "message": (
                        "TokenPak proxy is shutting down. "
                        "Please retry your request against a new proxy instance."
                    ),
                }
            }
        ).encode()
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "5")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(body)

    # ------------------------------------------------------------------
    # Core forwarding
    # ------------------------------------------------------------------

    def _provider_response_headers(
        self, headers: httpx.Headers, *, decoded: bool = True
    ) -> list[tuple[str, str]]:
        """Keep provider IDs separate from this proxy's correlation header."""
        sent = []
        ids = set()
        for name, value in client_headers(headers, decoded=decoded):
            if name in {
                "x-tokenpak-request-id",
                "x-tokenpak-token-count-source",
                "x-tokenpak-token-counter",
                "x-tokenpak-guard-notice",
            }:
                continue  # TokenPak stamps its own hop ID, count-source and notice headers.
            if name in {"x-request-id", "request-id"}:
                if name in ids or not value.strip():
                    continue
                ids.add(name)
            sent.append((name, value))
        if "x-request-id" not in ids:
            sent.append(("X-Request-ID", self._response_request_id()))
        return sent

    def _send_token_count_source_headers(self, upstream_headers: httpx.Headers) -> None:
        """Stamp count-source attribution without upgrading a chained local-estimate."""
        upstream_sources = [
            v.strip().lower()
            for v in upstream_headers.get_list(TOKEN_COUNT_SOURCE_HEADER, split_commas=True)
            if v.strip()
        ]
        if "local-estimate" in upstream_sources:
            self.send_header(TOKEN_COUNT_SOURCE_HEADER, "local-estimate")
            upstream_counters = [
                v.strip()
                for v in upstream_headers.get_list(TOKEN_COUNTER_HEADER, split_commas=True)
                if v.strip() and not any(ch in v for ch in ("\r", "\n", "\0"))
            ]
            if upstream_counters:
                self.send_header(TOKEN_COUNTER_HEADER, upstream_counters[0])
        else:
            self.send_header(TOKEN_COUNT_SOURCE_HEADER, "provider")

    def _send_provider_headers(self, headers: httpx.Headers, *, new_body: bool) -> None:
        for name, value in self._provider_response_headers(headers):
            if not (new_body and (name.startswith("content-") or name in _HEADERS_OF_A_BODY)):
                self.send_header(name, value)
        if new_body:
            self.send_header("Content-Type", "application/json")

    def _refuse_sign_in(self, message: str, approval_used: str = "") -> None:
        body = json.dumps({"error": {"type": "authentication_error", "message": message}}).encode()
        body = _note_used_approval(body, approval_used)
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy_to(self, target_url: str, method: str) -> None:
        if self._refuse_removed_backend() or self._refuse_compliance_route():
            return
        ps = self._ps
        if self._named_route is not None:
            try:
                ps.named_routes.check_address(self._named_route, target_url)
            except _named_routes._Refused as refused:
                self._send_policy_refusal(refused.status, refused.kind, str(refused))
                return
        with ps.shutdown.track_request(), shared_json.shared():
            try:
                self._run_accounted_forward(lambda: self._proxy_to_inner(target_url, method))
            finally:
                ps.local_work.stop(self)

    def _run_accounted_forward(self, forward) -> None:
        from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

        self._circuit_probe = None
        self._guard_accounting = None
        ps = self._ps
        ps._recheck_ledger()
        ledger, ledger_fault_fn = ps._ledger_snapshot()
        self._request_ledger_path = ledger
        try:
            self._guard_accounting = RequestAccounting(ps, self.headers, ledger_path=ledger)
        except Exception as exc:
            from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome, _unmeasured_outcome

            # A client that still sends its request can lose an answer that comes now.
            tunnel = getattr(self, "command", None) == "CONNECT"
            left = 0 if tunnel else int(self.headers.get("Content-Length", 0))
            while left and (data := self.rfile.read(min(left, 65536))):
                left -= len(data)
            fault = ledger_fault_fn()
            self._write_accounting_block(
                _unmeasured_outcome("the limits that you set", fault)
                if fault
                else _fail_closed_outcome(exc)
            )
            self._request_ledger_path = None
            return
        try:
            from tokenpak.proxy.tokenpak_guard.estimator import _CREATES_BATCH
            from tokenpak.proxy.tokenpak_guard.session_state import using_ledger

            batch = _CREATES_BATCH.set(False)
            try:
                with using_ledger(ledger, ledger_fault_fn):
                    forward()
            finally:
                _CREATES_BATCH.reset(batch)
        finally:
            self._request_ledger_path = None
            self._release_request_holds()

    def _release_request_holds(self) -> None:
        """Release the request's provider probe and close its accounting.

        Idempotent: it runs ahead of a local refusal and again when the request
        ends.
        """
        try:
            if self._circuit_probe is not None:
                registry, provider, owner = self._circuit_probe
                self._circuit_probe = None
                # Local refusal or downstream cancellation has no provider
                # health verdict. Known success/failure already clears the
                # owner; identity matching cannot release another probe.
                registry.release_probe(provider, owner)
        finally:
            if self._guard_accounting is not None:
                self._guard_accounting.finish()

    def _record_batch(
        self,
        body: bytes,
        model: str,
        target_url: str,
        provider: str,
        *,
        admitted: RiskEstimate | None,
        status: int,
        started_at: float,
    ) -> None:
        """Write the cost row of a batch that the provider took, so that the limits count it.

        The answer has no usage. The row has the input of all requests, each at the
        rates of its model, as TokenPakGuard estimates it. As at the admission, it is
        never below the plain estimate of 1.38.0. The output is not known.
        """
        from .request_pipeline import (
            _resolve_agent_id,
            _resolve_cycle_id,
            _resolve_session_id,
            _resolve_subagent_mark,
        )
        from .tokenpak_guard.estimator import estimate

        ps, accounting = self._ps, self._guard_accounting
        try:
            known = getattr(admitted, "_whole", None) is not None
            risk = admitted if admitted is not None and known else estimate(body, model)
            names = {one.model for one in risk._largest or (risk,)}
            model = (names.pop() if len(names) == 1 else "") or "unknown"
            tokens = risk.projected_input_tokens - risk.unreadable_input_tokens
            uncounted = (
                risk.unreadable_input_tokens * risk.rates["input"]
                + risk.projected_output_tokens * risk.rates["output"]
            )
            plain, rate = len(body) // 4, (risk._whole or risk).rates["input"]
            tokens = max(tokens, plain)
            cost = max(risk.projected_cost_usd - uncounted / 1_000_000, plain * rate / 1_000_000)
            observed = _cost_observation(
                provider=provider,
                model=model,
                status_code=200,
                usage=_safe_provider_usage_observation(provider, None, body),
                fallback_input_tokens=tokens,
                fallback_output_tokens=0,
                fallback_cache_read_tokens=0,
                fallback_cache_creation_tokens=0,
            )
            with ps._session_lock:
                ps.session["requests"] += 1
                ps.session["cost"] += cost
                for name in ("prompt_tokens", "input_tokens", "sent_input_tokens"):
                    ps.session[name] += tokens
            if ps.monitor is not None:
                ps.monitor.log(
                    model=model,
                    input_tokens=tokens,
                    output_tokens=0,
                    cost=cost,
                    latency_ms=int((time.time() - started_at) * 1000),
                    status_code=status,
                    endpoint=target_url,
                    compilation_mode=ps.compilation_mode,
                    ttl_attribution="none",
                    user_id=getattr(self, "_tokenpak_user_id", "") or "",
                    session_id=_resolve_session_id(self.headers, ""),
                    agent_id=_resolve_agent_id(self.headers),
                    cycle_id=_resolve_cycle_id(self.headers),
                    provider_usage_provider=provider,
                    provider_usage_source="unavailable",
                    provider_usage_confidence="unknown",
                    cost_basis=observed["cost_basis"],
                    pricing_source=observed["pricing_source"],
                    started_at=datetime.fromtimestamp(started_at, tz=timezone.utc).isoformat(),
                    admission_ticket=accounting.admission_ticket,
                    reservation_ref=accounting.ref,
                    is_subagent=_resolve_subagent_mark(self._headers_for_hold()),
                )
        except Exception:
            # The client has its answer. The holds then wait for their time limit.
            logger.warning("no cost row for a batch", exc_info=True)

    def _write_accounting_block(
        self, outcome, *, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        # A refusal with no provider send is the request's final result, so
        # settle its holds first. Once the client can read the refusal it may
        # retry at once, and must not meet the unsent reservation or half-open
        # probe of the request it was just refused. A sent request keeps its
        # hold until usage is recorded.
        if self._guard_accounting is not None and self._guard_accounting.attempts == 0:
            self._release_request_holds()
        from tokenpak.proxy.held_route import _with_handoff

        raw = _with_handoff(outcome).response_body or b"{}"
        self.send_response(outcome.http_status or 402)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-TokenPak-Guard", outcome.kind)
        self.send_header("X-TokenPak-Spend-Guard", outcome.kind)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        _send_retry_after(self, outcome)
        self.end_headers()
        self.wfile.write(raw)

    def _refuse_for_dlp(self, error: dict[str, Any]) -> None:
        """Answer 403. Not for use in an ``except`` block, see :func:`_dlp_scan`."""
        error = {**error, "message": error["message"] + _settings_file_note()}
        payload = json.dumps({"error": error}).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _refuse_unchecked(self, exc: Exception, body: bytes) -> bool:
        """Refuse a request with a limit of the user when its guard check cannot start."""
        from tokenpak.proxy.tokenpak_guard import _unchecked_outcome

        outcome = _unchecked_outcome(exc, self.headers, body)
        if outcome is None:
            return False
        self._write_accounting_block(outcome)
        return True

    def _mandatory_refusal(self, guard_ctx: Any, body: bytes, model: str) -> Any:
        """The refusal of a limit that no approval can release, or None.

        None changes nothing. A check that cannot answer refuses the request.
        """
        from tokenpak.proxy.tokenpak_guard import _run_fail_closed
        from tokenpak.proxy.tokenpak_guard.orchestrator import mandatory_refusal

        return _run_fail_closed(
            mandatory_refusal,
            guard_ctx,
            body,
            model,
            accounting=self._guard_accounting,
            headers=self.headers,
            request_id=self._tokenpak_request_id,
        )

    def _save_reroute_handoff(
        self, decision: Any, cfg: Any, headers: dict[str, str], payload: Any, body: bytes, scan: Any
    ) -> Any:
        """Build and write the handoff of a live reroute; return the decision with both.

        Call it after the last check that can refuse the request. *payload* is the request
        to hand off, and *body* is what the client sent. *scan* is the text of the
        outbound DLP scan and what that scan found, or ``False`` if it failed.
        """
        from tokenpak.proxy.reroute import OMITTED_REASON, checked_decision

        text = body.decode(shared_json.encoding(body), errors="replace")
        session = hash(decision.session_id)
        decision = checked_decision(
            decision,
            payload,
            save_to=cfg if cfg.write_handoff_pak else None,
            live_request=True,
            request_text=text,
            request_findings=scan[1] if scan[0] == text or scan[1] is False else None,
        )
        if OMITTED_REASON in decision.reasons:
            _log_omission(session, decision.reasons[-1])
        headers.update(decision.response_headers())
        return decision

    def _reroute_subagent(self) -> str:
        """The sub-agent that sends this request, as TokenPakGuard recognizes one, or ``""``."""
        from tokenpak.proxy.tokenpak_guard.orchestrator import _subagent

        return _subagent(self._headers_for_hold())

    def _write_reroute_pause(
        self, decision: Any, cfg: Any, headers: dict[str, str], *request: Any
    ) -> None:
        """Refuse the request with the enforced reroute recommendation."""
        from tokenpak.proxy.reroute import (
            HTTP_REROUTE,
            _record_subagent,
            _subagent_block_response,
            build_reroute_block_response,
        )

        # The client can retry at once, so nothing of this request stays held.
        self._release_request_holds()
        agent = self._reroute_subagent()
        if agent:
            _record_subagent(decision, agent, paused=True)
        decision = self._save_reroute_handoff(decision, cfg, headers, *request)
        raw = (_subagent_block_response if agent else build_reroute_block_response)(decision)
        self.send_response(HTTP_REROUTE)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _scan_evaluator_body(self, body: bytes, *, may_redact: bool, evaluated: bool) -> Any:
        """Scan a body that a replaced guard ``evaluate`` may send.

        Such a body replaces the one that passed the final outbound DLP scan.
        Any finding refuses it: it is never redacted, because the evaluator
        admits exact bytes. Returns the refusal, or None.
        """
        if os.environ.get("TOKENPAK_DLP_ENABLED", "1") == "0":
            return None
        import logging as _dlp_log

        from tokenpak.proxy.tokenpak_guard import _evaluator_refusal

        log = _dlp_log.getLogger(__name__)
        scan = _dlp_scan(body, set(), may_redact=False)
        if scan.error:
            if not scan.invalid_mode and scan.mode == "warn":
                log_safely(
                    log.warning,
                    "tokenpak.dlp: scan error at guard evaluation in warn mode, "
                    "the request goes out unread: %s",
                    scan.error,
                )
                return None
            if scan.invalid_mode:
                log_safely(
                    log.warning,
                    "tokenpak.dlp: invalid scanner mode at guard evaluation (fail-closed): %s",
                    scan.error,
                )
                return _evaluator_refusal(
                    "dlp_invalid_mode",
                    _INVALID_DLP_MODE + " Nothing was sent.",
                    status=403,
                    evaluated=evaluated,
                )
            log_safely(
                log.warning,
                "tokenpak.dlp: scan error at guard evaluation in %s mode (fail-closed): %s",
                scan.mode or "unknown",
                scan.error,
            )
            mode_desc = (
                f"while TOKENPAK_DLP_MODE={scan.mode} is active"
                if scan.mode
                else "before mode resolution"
            )
            return _evaluator_refusal(
                "dlp_scan_error",
                f"Request blocked: final outbound DLP scanner failed {mode_desc} "
                "(fail-closed). Nothing was sent.",
                status=403,
                evaluated=evaluated,
            )
        from tokenpak.security.dlp import _warn_findings

        if scan.only_warns or not scan.findings:
            log_safely(
                _warn_findings,
                log,
                scan.findings,
                hint=" (detected at guard evaluation)" + scan.hint,
            )
            return None
        log_safely(
            _warn_findings,
            log,
            scan.findings,
            action="detected at guard evaluation; request blocked",
        )
        return _evaluator_refusal(
            "dlp_block_byte_exact" if scan.mode == "redact" and not may_redact else "dlp_block",
            scan.refusal(
                "Request blocked by final outbound DLP scanner: the request to send after "
                "guard evaluation contains a secret. Nothing was sent. Remove the secret "
                "and send a new request."
            )
            + ("" if evaluated else " No approval was used.")
            + _settings_file_note(),
            status=403,
            evaluated=evaluated,
            rule_ids=[f.rule_id for f in scan.refused],
        )

    def _write_guard_outcome(self, outcome, body: bytes, target_url: str) -> None:
        """Write a non-forward TokenPakGuard response cleanly without falling through."""
        from tokenpak.proxy.held_route import _with_handoff

        _sg_resp = _with_handoff(outcome).response_body or b"{}"
        _sg_status, _sg_type = outcome.http_status or 402, "application/json"
        try:
            if outcome.kind in ("cancel", "estimate") or (
                outcome.kind == "reprompt" and _sg_status == 200
            ):
                from tokenpak.proxy.tokenpak_guard.provider_answer import render

                _sg_status, _sg_type, _sg_resp = render(body, target_url, _sg_resp)
            self.send_response(_sg_status)
            self.send_header("Content-Type", _sg_type)
            self.send_header("Content-Length", str(len(_sg_resp)))
            self.send_header("X-TokenPak-Guard", outcome.kind)
            self.send_header("X-TokenPak-Spend-Guard", outcome.kind)
            _send_retry_after(self, outcome)
            self.end_headers()
            self.wfile.write(_sg_resp)
        except Exception as _sg_wexc:
            import logging as _sg_log

            _sg_log.getLogger(__name__).warning(
                "tokenpak.spend_guard: failed writing %s response "
                "to client (%s) — request stays blocked",
                outcome.kind,
                type(_sg_wexc).__name__,
            )

    def _headers_for_hold(self) -> dict[str, str]:
        """The headers that a hold stores: the first value of each name, but all beta flags."""
        beta = "anthropic-beta"
        headers = {k: v for k, v in dict(self.headers).items() if k.lower() != beta}
        merged = _merge_repeated_header_items(self.headers)
        headers.update((k, v) for k, v in merged if k.lower() == beta)
        # Several threads name none, so no hold may match them. Of several markers, each counts.
        for name in ("thread-id", "x-openai-subagent"):
            values = [v for k, v in self.headers.items() if k.lower() == name]
            if len(values) > 1:
                headers[name] = ",".join(values)
        return headers

    def _apply_guard_replay_headers(self, held: PendingRequest) -> None:
        """Give ``self.headers`` the headers of the held request, with the live credentials."""
        from tokenpak.proxy.held_route import keep_held_credentials

        keep_held_credentials(self.headers, held)
        stored_headers = held.raw_request_headers
        if not stored_headers:
            return
        try:
            from tokenpak.proxy.tokenpak_guard.pending import redact_headers as _sg_redact

            _replay_hdrs = _sg_redact(stored_headers)
        except Exception:
            _replay_hdrs = {}
        for _hk, _hv in _replay_hdrs.items():
            if str(_hk).lower() == "x-tokenpak-held-cache-markers-eligible":
                continue
            try:
                # Setting a header adds a line. The held value replaces the
                # one of the approving request.
                del self.headers[_hk]
                self.headers[_hk] = _hv
            except Exception:
                pass

    def _requested_backend(self) -> str:
        headers = self.headers
        if headers is None:
            return ""
        for name, value in headers.items():
            if isinstance(name, str) and name.lower() == "x-tokenpak-backend":
                return value.strip().lower() if isinstance(value, str) else ""
        return ""

    def _refuse_compliance_route(self) -> bool:
        """Answer 400 when the request must go through a compliance provider."""
        message = _compliance_route.refusal(self.headers)
        if message is None:
            return False
        self._send_policy_refusal(400, _compliance_route.ERROR_TYPE, message)
        return True

    def _refuse_removed_backend(self) -> bool:
        """Answer 410 for ``X-TokenPak-Backend: claude-code``.

        Up to 1.36.1 this header could start a local ``claude`` program. The
        answer says why a client that still sends it gets no model.
        """
        if self._requested_backend() != "claude-code":
            return False
        self._send_policy_refusal(
            410,
            "backend_gone",
            "TokenPak 1.37.0 removed the claude-code backend. "
            "Send the request without X-TokenPak-Backend.",
        )
        return True

    def _proxy_to_inner(self, target_url: str, method: str) -> None:
        t0 = time.time()
        ps = self._ps
        # Final forwarding-boundary credential & encoding validation — runs
        # unconditionally for every HTTP entry point (including /codex/* and
        # absolute URLs) outside any broad exception handler.
        _dup_auth = has_duplicate_auth_headers(self.headers)
        if _dup_auth:
            self._send_policy_refusal(
                400,
                "duplicate_credential_header",
                f"Duplicate authentication header {_dup_auth!r} is not allowed.",
            )
            return
        # The provider that the client named in the path. The address can be the one of
        # a gateway, and the host of a gateway does not show its provider.
        _named = self._named_route
        _named_provider = _named.provider if _named is not None else ""
        _target_provider = ps.router._custom_provider_for_request(
            target_url, self.headers
        ) or ps.router._detect_provider_from_host(urlparse(target_url).netloc)
        _vendor_mismatch = credential_vendor_mismatch(
            self.headers, _target_provider, target_url=target_url
        )
        if _vendor_mismatch:
            self._send_policy_refusal(400, "credential_vendor_mismatch", _vendor_mismatch)
            return
        _raw_ce_list = (
            self.headers.get_all("Content-Encoding") or ()
            if hasattr(self.headers, "get_all")
            else (
                [self.headers.get("Content-Encoding")]
                if self.headers.get("Content-Encoding")
                else ()
            )
        )
        _ce_headers = [v.strip() for v in _raw_ce_list if v and v.strip()]
        if len(_ce_headers) > 1 or any("," in v for v in _ce_headers):
            err_body = json.dumps(
                {
                    "error": {
                        "type": "unsupported_request_encoding",
                        "message": (
                            "Multiple or chained Content-Encoding headers are not supported."
                        ),
                    }
                }
            ).encode()
            self.send_response(415)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
            return
        _google_gateway = ps.router.is_google_gateway(target_url)
        target_url, _google_key = take_google_key(target_url, gateway=_google_gateway)
        if _google_key and not self.headers.get("x-goog-api-key"):
            del self.headers["x-goog-api-key"]
            self.headers["x-goog-api-key"] = _google_key
        # Request ID: honour X-Request-ID from client, else generate UUID
        _req_id = _new_request_id(dict(self.headers))
        # The proxy correlation ID is independent of an upstream X-Request-ID.
        self._tokenpak_request_id = _req_id
        parsed = urlparse(target_url)

        # Pass the handler module's public collection explicitly, unless this
        # instance was constructed with its own override (`intercept_hosts=`)
        # — the supported seam for callers that need to intercept hosts the
        # global registry does not know about. Hostname matching itself
        # remains exact inside ``should_intercept``.
        should_log = _named is not None or should_intercept(
            target_url, ps._intercept_hosts if ps._intercept_hosts is not None else INTERCEPT_HOSTS
        )
        _is_token_count_path = method == "POST" and is_token_count_target(target_url)
        is_model_request = is_model_inference_target(method, target_url)
        # What can cost money has the spending limits and the plan that stops a second
        # send after a restart. A batch is a resource request, but it has both too. The
        # path of a gateway in front of the path that the client sent changes nothing.
        _is_guarded = any(_is_guarded_target(method, url) for url in (target_url, self.path))
        _creates_batch = any(_is_batch_target(method, url) for url in (target_url, self.path))
        # Or a new name below ``/v1/messages/``.
        _is_batch = _is_guarded and not is_model_request

        content_length = int(self.headers.get("Content-Length", 0))
        body: bytes | None = self.rfile.read(content_length) if content_length > 0 else None
        if body is not None and len(body) < content_length:
            # The client stopped. A part of a request is not for the provider.
            self._send_policy_refusal(400, "invalid_request_body", "The request body is cut.")
            return
        ps.local_work.start(self)
        # Capture raw inbound entity bytes + Content-Encoding before any
        # decoding or scrubbing so byte-exact routes can preserve exact wire
        # bytes whenever no permitted mutation occurs.
        _raw_encoded_body = body
        _raw_content_encoding = _ce_headers[0] if _ce_headers else ""
        _decoded_request_encoding = False
        if body:
            try:
                body, _decoded_request_encoding = decode_body(
                    body,
                    _raw_content_encoding,
                )
                if _decoded_request_encoding:
                    if self.headers.get("Content-Length") is not None:
                        self.headers.replace_header("Content-Length", str(len(body)))
                    for header_name in tuple(self.headers.keys()):
                        if header_name.lower() in {"content-encoding", "content-md5"}:
                            del self.headers[header_name]
            except BodyTooLarge as exc:
                self._send_policy_refusal(413, "request_too_large", str(exc))
                return
            except ValueError:
                err_body = json.dumps(
                    {
                        "error": {
                            "type": "unsupported_request_encoding",
                            "message": (
                                "TokenPak could not decode the compressed request body. "
                                "Reinstall TokenPak or send identity, gzip, or zstd content."
                            ),
                        }
                    }
                ).encode()
                self.send_response(415)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
                return
        # Route classification and authoritative immutable RoutePlan MUST be
        # decided from the request as the client sent it.
        _route = _classify_route(self.path, self.headers)
        _policy = get_policy(_route)
        _source_platform = _policy["platform_tag"]
        _host_provider = ps.router._detect_provider_from_host(urlparse(target_url).netloc)
        if _host_provider == "unknown":
            _host_provider = ""
        _detected_provider = ""
        if not _host_provider:
            _cand = ps.router._detect_provider(self.path, dict(self.headers), body)
            if _cand and _cand != "unknown":
                _detected_provider = _cand
        # The configured provider that owns this address: scheme, host and port.
        # Everything below that keeps state per provider uses this name, because
        # two providers can be on one host. It is None for a built-in provider,
        # also when an embedder gave that provider another address.
        _address_owner = ps.router._custom_provider_for_request(target_url, self.headers)
        _custom_name = (
            _address_owner if _address_owner and _address_owner.startswith("custom-") else None
        )
        # A built-in provider has its hostname as key, which never has a colon.
        _custom_state = _custom_name and _custom_name.replace("custom-", "custom:", 1)
        _plan_provider = (
            _address_owner
            or _named_provider
            or _host_provider
            or _detected_provider
            or provider_from_url(target_url)
            or "unknown"
        )
        _sdk_policy = _sdk_transforms.configured(_route)
        # Strip any local proxy bearer before previewing/resolving upstream
        # credentials, preserving repeated headers (e.g. multiple anthropic-beta
        # values) via the exact same merger used during forwarding so planning
        # and forwarding always see identical effective upstream headers.
        from tokenpak.proxy.headers import _merge_repeated_header_items

        _effective_plan_headers = {
            _hk: _hv
            for _hk, _hv in _merge_repeated_header_items(self.headers)
            if not (_hk.lower() == "authorization" and _is_proxy_credential(_hv))
        }
        if _custom_name is None:
            drop_google_key(_effective_plan_headers, target_url)  # As before the send.
        # Resolve proxy-selected credentials ONCE before building RoutePlan and
        # reuse that exact decision at forwarding time so a request can never
        # plan as unknown/api, mutate the body, and then resolve into an OAuth
        # subscription at forwarding time.
        _effective_conn_class: str | None = None
        _pre_resolved_router_cred: _creds_injection_mod._ResolvedCredential | None = None
        _pre_router_resolved = False
        _pre_resolved_codex_cred: tuple[str, str] | None = None
        _pre_codex_resolved = False
        _target_is_https_early = urlparse(target_url).scheme.lower() == "https"
        _from_web_page_early = _is_from_web_page(self.headers)
        # A name selects the provider and its own key. The credential router selects by
        # host, so it could send a stored sign-in to the API of a named provider.
        _router_may_select = _named is None or _named.subscription
        if not _custom_name and _target_is_https_early and not _from_web_page_early:
            if _router_may_select and _creds_router_inject is _creds_injection_mod.maybe_inject:
                _pre_resolved_router_cred = _creds_injection_mod._resolve_for_request(
                    target_url, _effective_plan_headers
                )
                _pre_router_resolved = True
                if _pre_resolved_router_cred is not None:
                    _effective_conn_class = _pre_resolved_router_cred.connection_class
            if (
                _effective_conn_class is None
                and (_named is None or _named.subscription)
                and _is_codex_credential_target(target_url)
                and provider_from_url(target_url) == "openai"
                and not _has_upstream_credential(
                    _effective_plan_headers, target_url, ignore_placeholders=True
                )
            ):
                _peek_model = ""
                try:
                    _peek_parsed = json.loads(body) if body else {}
                    if isinstance(_peek_parsed, dict):
                        _peek_model = str(_peek_parsed.get("model") or "")
                except Exception:
                    _peek_model = ""
                if (
                    "/v1/responses" in target_url
                    or "codex" in target_url.lower()
                    or "codex" in _peek_model.lower()
                    or str(self.headers.get("openai-beta", "")) == "responses=experimental"
                ):
                    _pre_codex_resolved = True
                    try:
                        _ctok, _cacc = _load_codex_credentials()
                        if _ctok:
                            _pre_resolved_codex_cred = (_ctok, _cacc)
                            _effective_conn_class = "subscription"
                    except Exception:
                        _pre_resolved_codex_cred = None
        _route_plan = build_route_plan(
            _sdk=_sdk_policy,
            route=_route,
            provider=_plan_provider,
            target_url=target_url,
            headers=_effective_plan_headers,
            compilation_mode=ps.compilation_mode,
            should_intercept_host=should_log,
            effective_connection_class=_effective_conn_class,
        )
        _is_byte_preserved = _route_plan.is_byte_exact
        if _is_batch:
            # A batch goes out as it is. Only a secret in it can be replaced.
            _route_plan = replace(
                _route_plan,
                allowed_transforms=_route_plan.allowed_transforms & {Transform.DLP_REDACT},
            )
        _applied_transforms: list[Transform] = []
        _skipped_transforms: list[tuple[Transform, str]] = []
        _body_mutated_by_transform = False
        _directive_stripped = False
        _body_before_scrub = body
        if body:
            # Scrub any previously-injected session-economics marker before
            # this body is treated as provider-bound, also on byte-exact routes:
            # only the marker is cut, and without one this is a no-op.
            from tokenpak.proxy.session_forecast_injection import scrub_request_body

            body = scrub_request_body(body)
            if body is not _body_before_scrub and self.headers.get("Content-Length") is not None:
                self.headers.replace_header("Content-Length", str(len(body)))
        _original_body = body
        _retry_policy = UpstreamRetryPolicy.from_env(
            body=body,
            headers=dict(self.headers),
            target_url=target_url,
            method=method,
        )
        _tip_plan_id = extract_tip_plan_id(dict(self.headers), body, _req_id)
        # The plan id can come from the client, so the exit safety net below
        # only fails a plan this request began and did not complete.
        _tip_plan_begun = False
        _tip_plan_completed = False
        _tip_plan_failure = "handler_exit_unrecorded"

        # Durable-ledger ingress check: if a previous proxy process died
        # mid-request for this exact tip_plan_id, the startup recovery pass
        # (see ProxyServer.start()) already marked that plan terminally
        # failed. Surface it here, before any upstream work, as an explicit
        # TIPError/recovery_status signal instead of letting a stale retry
        # silently re-attempt a request whose original outcome is unknown.
        if should_log and _is_guarded:
            try:
                _recovered = _execution_ledger_check_restart_recovered_failure(_tip_plan_id)
            except Exception:
                _recovered = None
            if _recovered is not None:
                _recovery_payload = build_terminal_recovery_payload(
                    request_id=_req_id,
                    tip_plan_id=_tip_plan_id,
                    error_type="proxy_restart_detected",
                    message=(
                        f"TokenPak proxy restarted while this request was in flight. {_CHARGE_NOTE}"
                    ),
                    stream_started=bool(_recovered.get("stream_started")),
                )
                _recovery_body = json.dumps(_recovery_payload).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(_recovery_body)))
                self.end_headers()
                self.wfile.write(_recovery_body)
                return

        model = "unknown"
        _logged_model = model
        input_tokens = 0
        sent_input_tokens = 0
        protected_tokens = 0
        is_streaming = False
        cache_read_tokens = 0
        cache_creation_tokens = 0
        # Per-TTL prompt-cache attribution (additive telemetry; populated only
        # when the upstream response includes ``usage.cache_creation`` breakdown).
        cache_creation_1h_tokens = 0
        cache_creation_5m_tokens = 0
        # Provider stop_reason observed on the response path (read-only parse of
        # a response copy; forwarded bytes are never modified). '' = not observed.
        stop_reason = ""
        # Usage parsing follows the router's provider identity, independently
        # of transport URL inference used by credentials and circuit breakers.
        _usage_parser_provider = "unknown"
        # Vault-injection receipt for this request. Defaults stand for every
        # path that does not inject (non-model requests, empty-body requests,
        # non-byte-preserved routes, and the fail-open path below) so the
        # recorded value is always the measured one — zero because nothing
        # was injected, never zero by omission.
        _injected_tokens = 0
        _injected_sources = ""
        _injection_skip_reason = ""

        trace: PipelineTrace | None = None
        if should_log and is_model_request:
            trace = PipelineTrace(
                request_id=str(uuid.uuid4())[:8],
                timestamp=datetime.now().strftime("%H:%M:%S"),
            )

        # Platform adapter detection (feature-flagged via TOKENPAK_PLATFORM_ADAPTERS, default ON)
        _adapters_enabled = os.environ.get("TOKENPAK_PLATFORM_ADAPTERS", "1") != "0"
        if _adapters_enabled and should_log and is_model_request:
            import logging as _logging

            _platform = detect_platform()
            _logging.debug(
                "tokenpak.proxy: detected platform=%s for request to %s",
                _platform,
                target_url[:60],
            )

        # ── TokenPakGuard Phase 1: inbound control resolution ──────────────
        # Resolves [TPK:] directive stripping and pure control short-circuits
        # (cancel, reprompt, pending_waiting, inbound anti-loop, active-hold
        # replay lookup) on the raw inbound message BEFORE transforms and DLP.
        # Cost estimation, rolling-cap admission, persistent grant creation/
        # redemption, and durable reservations execute ONCE in Phase 3 after
        # the last permitted transform and after final outbound DLP succeeds.
        # See docs/architecture/post-transform-guard-admission.md.
        _sg_admission_ticket = None  # rolling-cap in-flight spend ticket
        _sg_question: Any = None  # Question of a hold that waits for the limit check.
        _sg_question_audit: list[Any] = []
        _sg_approval_used = ""  # What to say when this request used up an approval or a hold.
        _sg_outcome_decision = None  # authoritative Phase 3 decision carried into durable admit
        _sg_ctx: Any = None
        _sg_custom_evaluate = None
        # What a replaced evaluate may send, for the request as it arrived.
        _sg_first: Any = None
        _sg_reroute_only = False
        _sg_session = ""
        _sg_durable_guard = False
        _sg_inbound_model = ""
        _sg_admit_model = ""
        _pair_before: _estimate_pairs._Before | None = None
        _is_guard_replay = False
        _sg_anchor_body = body
        _sg_client_body = body
        _client_markers: int | None = cache_markers(body)
        _markers_changed = False
        # Input tokens that compression really removed from the body.
        _removed_tokens = 0
        _reroute_pre_sg_body = body
        _reroute_response_headers: dict[str, str] = {}
        _guard_warning: dict[str, str] = {}  # The header with a warning of TokenPakGuard.
        # Enforced reroute that waits for the check of the mandatory limits.
        _reroute_enforced: Any = None
        _reroute_pause = False
        # The sub-agent that ``reroute.subagents: advise`` spares a pause.
        _reroute_spared = ""
        _ci_record: Any = None  # Cache tracking that waits for guard & reroute pauses.
        _ci_was_replay = False
        # What the handoff needs. It is built when nothing can refuse the request any more.
        _reroute_handoff: Any = None
        _dlp_scanned: tuple[str, Any] = ("", None)
        _resource_stream, _resource_is_sse = resource_stream_mode(method, target_url)
        _url_is_streaming = (
            "streamGenerateContent" in target_url
            or "alt=sse" in target_url
            or (_resource_stream and _resource_is_sse)
        )
        if _url_is_streaming or _resource_stream:
            is_streaming = True
        _stream_is_sse = not (_resource_stream and not _resource_is_sse)

        _sg_inbound_malformed = False

        def _reject_non_finite_json(token: str) -> Any:
            raise ValueError(f"non-finite JSON constant: {token}")

        def _canonical_guard_model(
            raw_body: bytes, url: str, fallback: str = "", *, strict: bool = False
        ) -> tuple[str, bool]:
            """Resolve canonical stripped model for guard/pricing/anchor/telemetry.

            Returns ``(canonical_model, malformed)``.
            - In ``strict=True`` mode (transformed bodies): empty bytes, non-UTF-8
              encodings (including UTF-16/UTF-32), unparseable JSON, non-finite
              JSON constants (``NaN``/``Infinity``), non-object JSON, non-string
              ``model``, and lone-surrogate ``model`` all set ``malformed=True``
              so Phase 3 fails closed.
            - In ``strict=False`` mode (untransformed inbound bodies): valid JSON
              objects with a non-string or lone-surrogate ``model`` set
              ``malformed=True`` so even byte-exact / untransformed routes fail
              closed rather than silently forwarding unencodable models.
            """
            _p = None
            try:
                if strict:
                    if not raw_body or json.detect_encoding(raw_body) != "utf-8":
                        return (request_model(url, "") or fallback), True
                    _strict_text = raw_body.decode("utf-8")
                    if b"NaN" in raw_body or b"Infinity" in raw_body:
                        json.loads(_strict_text, parse_constant=_reject_non_finite_json)
                    _p = shared_json.read(raw_body)
                else:
                    _p = shared_json.read(raw_body, "replace")
                if not isinstance(_p, dict):
                    return (request_model(url, "") or fallback), strict
                _raw_m = _p.get("model")
                if _raw_m is None or _raw_m == "":
                    return (request_model(url, "") or fallback), False
                if isinstance(_raw_m, str):
                    try:
                        _raw_m.encode("utf-8")
                    except UnicodeEncodeError:
                        return (request_model(url, "") or fallback), True
                    _stripped = _raw_m.strip()
                    return (request_model(url, _stripped) or fallback), False
                return (request_model(url, "") or fallback), True
            except Exception:
                return (request_model(url, "") or fallback), strict
            finally:
                _p = None

        def _replay_client_markers(held: Any, replay_body: bytes) -> int | None:
            """Establish marker provenance from the held request's original route plan.

            The proxy injects ``cache_control`` markers only on Anthropic
            ``/v1/messages`` requests whose hold-time route permitted
            ``Transform.CACHE_MARKERS``. That credential-free eligibility bit is
            persisted with the hold as ``X-TokenPak-Held-Cache-Markers-Eligible``
            (never forwarded upstream) so OAuth-only Anthropic holds and
            hybrid/transparent mode switches retain exact provenance. Legacy hold
            rows lacking the marker fall back conservatively using ``hybrid`` mode.
            """
            held_url = (getattr(held, "target_url", "") or "").strip() or target_url
            if not is_anthropic_messages_url(held_url):
                return cache_markers(replay_body)
            held_headers = dict(getattr(held, "raw_request_headers", None) or {})
            for _hk, _hv in held_headers.items():
                if str(_hk).lower() == "x-tokenpak-held-cache-markers-eligible":
                    _flag = str(_hv).strip()
                    if _flag == "0":
                        return cache_markers(replay_body)
                    if _flag == "1":
                        return None
            if not held_headers:
                return None
            held_route = _classify_route(urlparse(held_url).path or self.path, held_headers)
            held_plan = build_route_plan(
                route=held_route,
                provider=(getattr(held, "provider", "") or _plan_provider),
                target_url=held_url,
                headers=held_headers,
                compilation_mode="hybrid",
                should_intercept_host=should_log,
            )
            return (
                None if held_plan.permits(Transform.CACHE_MARKERS) else cache_markers(replay_body)
            )

        if should_log and _is_guarded and body:
            _sg_received = body  # The guard takes a directive out of ``body``.
            _sg_failure: Exception | None = None
            _sg_without: bytes | None = None
            try:
                from tokenpak.proxy import held_route
                from tokenpak.proxy import tokenpak_guard as _sg_mod
                from tokenpak.proxy.request_pipeline import _resolve_session_id
                from tokenpak.proxy.tokenpak_guard import pending as _sg_pending
                from tokenpak.proxy.tokenpak_guard.estimator import _CREATES_BATCH

                _CREATES_BATCH.set(_creates_batch)
                # Stored with a hold, so that its approval cannot send it elsewhere.
                _sg_route = held_route.describe(
                    self.path if _named is None else _named.sent,
                    target_url,
                    self.headers,
                )
                _sg_pending.HELD_ROUTE.set(_sg_route)
                # Resolve canonical inbound model cheaply from the request body.
                _sg_model, _sg_inbound_malformed = _canonical_guard_model(body, target_url)
                _sg_inbound_model = _sg_model
                _sg_admit_model = _sg_model
                # Empty-string fallback: the monitor.db row for this request
                # is written with the same resolver and an empty model
                # fallback, so the guard-side check and the recorded row
                # MUST agree on the session key for header-less traffic.
                _sg_session = _resolve_session_id(self.headers, "")
                _sg_durable_guard = self._guard_accounting.store is not None
                _sg_wrapped = getattr(_sg_mod, "evaluate", None) is not getattr(
                    _sg_mod, "_DEFAULT_EVALUATE", None
                )
                if _sg_wrapped:
                    try:
                        _sg_first = _sg_mod._evaluator_bodies(
                            body,
                            _sg_model,
                            _sg_session,
                            dict(self.headers),
                            config=(
                                self._guard_accounting.preflight_config
                                if _sg_durable_guard
                                else None
                            ),
                        )
                    except Exception as _lookup:
                        _sg_first = _sg_mod._fail_closed_outcome(_lookup)
                    if isinstance(_sg_first, _sg_mod.GuardOutcome):
                        self._write_accounting_block(_sg_first)
                        return
                    if _sg_first.is_estimate or _sg_first.is_empty:
                        # It sends nothing, so the built-in guard answers it. A replaced
                        # one sees the body after a transform can move the directive.
                        _sg_wrapped, _sg_first = False, None
                    elif not _sg_first.limits.cfg.enabled:
                        # Only a body that the checks below accept. Without a guard none refuses.
                        _, _sg_bad = _canonical_guard_model(
                            _sg_first.stripped, target_url, strict=True
                        )
                        _sg_without = None if _sg_bad else _sg_first.stripped
                if _sg_wrapped:
                    # Preserve compatibility for callers/tests that explicitly wrap or
                    # stub tokenpak_guard.evaluate / spend_guard.evaluate: invoke their
                    # patched evaluate once in Phase 3 after transforms and DLP.
                    _sg_custom_evaluate = _sg_mod.evaluate
                else:
                    _sg_hdrs = {
                        _k: _v
                        for _k, _v in self._headers_for_hold().items()
                        if str(_k).lower() != "x-tokenpak-held-cache-markers-eligible"
                    }
                    _sg_hdrs["X-TokenPak-Held-Cache-Markers-Eligible"] = (
                        "1"
                        if (
                            is_anthropic_messages_url(target_url)
                            and _route_plan.permits(Transform.CACHE_MARKERS)
                        )
                        else "0"
                    )
                    _sg_prep = _sg_mod.prepare_inbound(
                        body,
                        _sg_model,
                        _sg_session,
                        _sg_hdrs,
                        **(
                            {"config": self._guard_accounting.preflight_config}
                            if _sg_durable_guard
                            else {}
                        ),
                    )
                    if _sg_prep.outcome is not None:
                        if _sg_prep.outcome.kind not in ("forward", "forward_modified"):
                            self._write_guard_outcome(_sg_prep.outcome, body, target_url)
                            return
                        # Passthrough (TokenPakGuard disabled): Phase 3 skipped.
                        _sg_without = _sg_prep.outcome.body
                    else:
                        _sg_ctx = _sg_prep.context
                        if _sg_ctx is not None and _sg_ctx.scope_replay is not None:
                            _sg_other_route = held_route.refuse_other_route(
                                _sg_ctx.scope_replay, _sg_route, _sg_ctx.cfg.audit_db_path
                            )
                            if _sg_other_route is not None:
                                self._write_guard_outcome(_sg_other_route, body, target_url)
                                return
                            # Held request approved for replay: restore held post-transform
                            # bytes and non-credential headers; Phase 2 skips initial DLP
                            # and mutating transforms while running final outbound DLP once
                            # before Phase 3. Replay marker attribution derives from the
                            # held request's persisted marker-eligibility flag.
                            _is_guard_replay = True
                            body = _sg_ctx.forward_body
                            _sg_anchor_body = body
                            _client_markers = _replay_client_markers(_sg_ctx.scope_replay, body)
                            self._apply_guard_replay_headers(_sg_ctx.scope_replay)
                        elif _sg_ctx is not None and _sg_ctx.forward_body != body:
                            _directive_stripped = True
                            if _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP):
                                _applied_transforms.append(Transform.TPK_DIRECTIVE_STRIP)
                            body = _sg_ctx.forward_body
                            _sg_anchor_body = body
                            _sg_strip_model, _sg_strip_bad = _canonical_guard_model(
                                body, target_url, strict=True
                            )
                            if _sg_strip_bad:
                                from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                                self._write_guard_outcome(
                                    _fail_closed_outcome(
                                        ValueError(
                                            "body after control directive strip is invalid JSON or has a malformed model field"
                                        )
                                    ),
                                    body,
                                    target_url,
                                )
                                return
                            _sg_inbound_model = _sg_strip_model
                            _sg_inbound_malformed = False
                if _sg_without is not None and _sg_without != body:
                    # The guard is off. A directive has no effect, but it does not go out.
                    _directive_stripped = True
                    if _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP):
                        _applied_transforms.append(Transform.TPK_DIRECTIVE_STRIP)
                    body = _sg_anchor_body = _sg_without
            except ImportError as _sg_import_exc:
                if self._guard_accounting.config.accounting_basis == "provider_tokens":
                    from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                    self._write_accounting_block(_fail_closed_outcome(_sg_import_exc))
                    return
                if self._refuse_unchecked(_sg_import_exc, _sg_received):
                    return
            except Exception as _sg_exc:
                if self._guard_accounting.config.accounting_basis == "provider_tokens":
                    from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                    self._write_accounting_block(_fail_closed_outcome(_sg_exc))
                    return
                _sg_failure = _sg_exc.with_traceback(None)
            if _sg_failure is not None:
                if self._refuse_unchecked(_sg_failure, _sg_received):
                    return
                import logging as _sg_log

                log_safely(
                    _sg_log.getLogger(__name__).warning,
                    "tokenpak.spend_guard: unexpected proxy-hook error — "
                    "forwarding WITHOUT spend-guard evaluation: %s",
                    type(_sg_failure).__name__,
                )

        # ── TPK Session Reroute: continue-vs-cold-start advisor & circuit breaker ──
        # Evaluates whether continuing the active session (accounting for warm
        # cache reads, expired-cache TTL rewrite penalties, and topic
        # drift) beats cold-starting with a compact TPK Handoff Pak.
        # Default mode: "advise" (zero blocking; emits X-TokenPak-Reroute*
        # headers). Set reroute.mode=enforce (or TOKENPAK_REROUTE_MODE=enforce)
        # to pause before provider send with HTTP 402 + seed_prompt. The pause itself
        # waits until the body is final, because a mandatory limit goes first.
        if should_log and is_model_request and body and not _is_guard_replay:
            _rr_failure = ""
            try:
                from dataclasses import replace as _rr_replace

                from tokenpak.proxy.request_pipeline import (
                    _resolve_session_id as _rr_resolve_session,
                )
                from tokenpak.proxy.reroute import (
                    _approved_once as _rr_approved_once,
                )
                from tokenpak.proxy.reroute import (
                    _evaluate_subagent as _rr_evaluate_subagent,
                )
                from tokenpak.proxy.reroute import (
                    evaluate_reroute as _rr_evaluate,
                )
                from tokenpak.proxy.reroute import (
                    has_reroute_skip_directive as _rr_has_skip,
                )
                from tokenpak.proxy.reroute import (
                    load_reroute_config as _rr_load_cfg,
                )

                _RR_DB = getattr(self, "_request_ledger_path", None) or _handler_monitor_db_path(
                    self
                )

                _rr_cfg = _rr_load_cfg()
                _rr_agent = self._reroute_subagent() if _rr_cfg.enabled else ""
                # Text of an agent is no decision of the user, so it skips no pause.
                _rr_no_skip = bool(_rr_agent) and _rr_cfg.mode == "enforce"
                if _rr_no_skip and _rr_cfg.subagents == "advise":
                    _rr_cfg = _rr_replace(_rr_cfg, mode="advise")
                    _reroute_spared = _rr_agent
                if _rr_cfg.enabled:
                    _rr_payload = shared_json.read(body, "replace")
                    if isinstance(_rr_payload, dict) and (
                        isinstance(_rr_payload.get("messages"), list)
                        or isinstance(_rr_payload.get("input"), (list, str))
                    ):
                        _rr_pre_bypass = False
                        # A directive in an earlier question of this turn was for
                        # that question. Only the text behind it can skip the pause.
                        _rr_start = 0
                        if _sg_first is not None and _sg_first.held is None:
                            _rr_start = _sg_first.history
                        elif _sg_ctx is not None:
                            _rr_start = _sg_ctx.history
                        if _reroute_pre_sg_body and _reroute_pre_sg_body is not body:
                            try:
                                _rr_pre_json = shared_json.read(_reroute_pre_sg_body, "replace")
                                if isinstance(_rr_pre_json, dict):
                                    _rr_pre_bypass = _rr_has_skip(_rr_pre_json, start=_rr_start)
                                    if _rr_cfg.mode == "enforce" and _rr_approved_once(
                                        _rr_pre_json, start=_rr_start
                                    ):
                                        _retry_policy.approved_once = True
                            except Exception:
                                pass
                        _rr_body_has_skip = _rr_has_skip(_rr_payload, start=_rr_start)
                        if _rr_cfg.mode == "enforce" and _rr_approved_once(
                            _rr_payload, start=_rr_start
                        ):
                            _retry_policy.approved_once = True
                        if _rr_has_skip(_rr_payload):
                            # TokenPakGuard was disabled or did not strip the leading
                            # [TPK: reroute=skip] directive; strip it before upstream send.
                            try:
                                from tokenpak.proxy.tokenpak_guard._transition import (
                                    strip_directives as _rr_strip_tips,
                                )

                                # A merged reply lookup can start after the first
                                # block. Still strip a leading control on a forward.
                                if _sg_first is not None and _sg_first.stripped != body:
                                    _rr_stripped = _sg_first.stripped
                                    _sg_reroute_only = True
                                else:
                                    _rr_stripped = _rr_strip_tips(body)
                                if _rr_stripped != body:
                                    _directive_stripped = True
                                    if _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP):
                                        if Transform.TPK_DIRECTIVE_STRIP not in _applied_transforms:
                                            _applied_transforms.append(
                                                Transform.TPK_DIRECTIVE_STRIP
                                            )
                                    body = _rr_stripped
                            except Exception:
                                pass

                        _rr_session = _rr_resolve_session(self.headers, "")
                        _rr_transparent = ps.compilation_mode == "transparent"
                        # A web page must not choose what a file of the user says.
                        if (
                            _rr_transparent or _is_from_web_page(self.headers)
                        ) and _rr_cfg.write_handoff_pak:
                            _rr_cfg = _rr_replace(_rr_cfg, write_handoff_pak=False)
                        _rr_body_model = _rr_payload.get("model")
                        _rr_model = request_model(
                            target_url, _rr_body_model if isinstance(_rr_body_model, str) else ""
                        )
                        if _rr_model and _rr_model != _rr_body_model:
                            _rr_payload = {**_rr_payload, "model": _rr_model}
                        _rr_decision = (_rr_evaluate_subagent if _rr_agent else _rr_evaluate)(
                            _rr_payload,
                            db_path=_RR_DB,
                            session_id=_rr_session,
                            config=_rr_cfg,
                            include_handoff=False,  # Built later, for a request that passes.
                            live_request=True,
                            reply_start=_rr_start,
                        )
                        _rr_bypassed = not _rr_no_skip and bool(
                            _rr_decision.bypassed or _rr_pre_bypass or _rr_body_has_skip
                        )
                        _reroute_response_headers = _rr_decision.response_headers()
                        _reroute_response_headers["X-TokenPak-Reroute-Mode"] = _rr_cfg.mode
                        if _rr_bypassed:
                            _reroute_response_headers["X-TokenPak-Reroute-Bypassed"] = "true"

                        if _rr_decision.action == "reroute":
                            _rr_named = (_rr_decision, _rr_cfg, _reroute_response_headers)
                            _reroute_handoff = (*_rr_named, _rr_payload, _body_before_scrub)
                            if _rr_cfg.mode == "enforce":
                                _reroute_enforced = _rr_decision
                                _reroute_pause = not _rr_bypassed
            except Exception as _rr_exc:
                _rr_failure = type(_rr_exc).__name__
            if _rr_failure:
                import logging as _rr_log

                log_safely(
                    _rr_log.getLogger(__name__).debug,
                    "tokenpak.reroute: evaluation skipped (fail-open): %s",
                    _rr_failure,
                )

        # ── DLP outbound secret scan ──────────────────────────────────────────
        # Scans the raw request body for secrets before compression/forwarding.
        # Default: TOKENPAK_DLP_ENABLED=1, TOKENPAK_DLP_MODE=block-keys: a complete key
        # of a provider or a private key block is refused, the rest gives a warning.
        # Opt-out: TOKENPAK_DLP_ENABLED=0 or explicit TOKENPAK_DLP_MODE=warn.
        # Unknown scanner modes are rejected fail-closed before transfer.
        # Other requests (embeddings, files, other hosts) get the same scan when
        # the body is text, see _is_scanned_text.
        # Safety invariants:
        # - The scan never depends on the right to redact. When the RoutePlan
        #   does not permit DLP_REDACT (every byte-exact route, and a normalized
        #   route without that grant), redact mode MUST NOT rewrite body bytes;
        #   if secrets are found, it blocks with HTTP 403 and recovery
        #   instructions.
        # - In each mode but warn, scanner exceptions fail CLOSED (HTTP 403,
        #   0 upstream dispatches); warn mode continues to fail open.
        _clean: set[str] = set()  # texts without a finding, for the final scan
        _is_unbounded_dlp_target = should_log and (
            is_model_request or _is_token_count_path or is_dlp_scanned_target(method, target_url)
        )
        if (
            os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0"
            and not _is_guard_replay
            and body
            and (_is_unbounded_dlp_target or _is_scanned_text(body))
        ):
            import logging as _dlp_log

            _may_redact = _route_plan.permits(Transform.DLP_REDACT)
            _route_kind = "byte-exact route" if _is_byte_preserved else "no-redaction route"
            _dlp = _dlp_scan(body, _clean, may_redact=_may_redact)
            if _dlp.no_json or (
                _dlp.redacted is not None
                and not _is_unbounded_dlp_target
                and _canonical_guard_model(_dlp.redacted, target_url, strict=True)[1]
            ):
                # JSONL, a form or a text file: the guard refuses such a body after a
                # change, without the reason. So refuse it here, as it cannot be redacted.
                _may_redact = False
                _route_kind = "request that is not one JSON object"
                _dlp = _dlp_scan(body, _clean, may_redact=False)
            if _reroute_handoff is not None and _dlp.mode != "redact":
                _dlp_text = body.decode(shared_json.encoding(body), errors="replace")
                _dlp_scanned = (_dlp_text, _dlp.findings)
            if _dlp.error:
                if _dlp.invalid_mode:
                    log_safely(
                        _dlp_log.getLogger(__name__).warning,
                        "tokenpak.dlp: invalid scanner mode (fail-closed): %s",
                        _dlp.error,
                    )
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_invalid_mode",
                            "message": _INVALID_DLP_MODE,
                        }
                    )
                    return
                if _dlp.mode != "warn":
                    log_safely(
                        _dlp_log.getLogger(__name__).warning,
                        "tokenpak.dlp: scan error in %s mode (fail-closed): %s",
                        _dlp.mode or "unknown",
                        _dlp.error,
                    )
                    mode_desc = (
                        f"while TOKENPAK_DLP_MODE={_dlp.mode} is active"
                        if _dlp.mode
                        else "before mode resolution"
                    )
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_scan_error",
                            "message": (
                                f"Request blocked: DLP scanner failed {mode_desc} "
                                "(fail-closed). Retry, inspect proxy logs, or switch "
                                "to TOKENPAK_DLP_MODE=warn."
                            ),
                        }
                    )
                    return
                _dlp_scanned = ("", False)
                log_safely(
                    _dlp_log.getLogger(__name__).warning,
                    "tokenpak.dlp: scan error in warn mode, the request goes out unread: %s",
                    _dlp.error,
                )
            elif _dlp.only_warns:
                from tokenpak.security.dlp import _warn_findings

                # One warning per distinct set of rules per minute.
                log_safely(
                    _warn_findings,
                    _dlp_log.getLogger(__name__),
                    _dlp.findings,
                    hint=_dlp.hint
                    or (
                        " (set TOKENPAK_DLP_MODE=redact to auto-redact"
                        " or TOKENPAK_DLP_ENABLED=0 to disable)"
                    ),
                )
            elif _dlp.mode == "redact" and _may_redact and not _dlp.findings:
                # Redacts JSON string values, so the body stays valid
                # JSON and thinking blocks keep their signatures.
                if _dlp.redacted is not None:
                    body = _dlp.redacted
                    _applied_transforms.append(Transform.DLP_REDACT)
                    _body_mutated_by_transform = True
            elif _dlp.mode == "redact":
                # In-place redaction is forbidden: on a byte-exact route
                # re-serializing would break OAuth/cache/billing
                # fidelity. Scan both raw and decoded JSON strings and
                # block with HTTP 403 and recovery steps. The same for a
                # finding that is still there after the redaction.
                if _dlp.findings:
                    from tokenpak.security.dlp import _warn_findings

                    _where = f"on a {_route_kind} where body redaction is prohibited"
                    if _may_redact:
                        _where = f"{_NOT_REDACTED}. Nothing was sent"
                    log_safely(
                        _warn_findings,
                        _dlp_log.getLogger(__name__),
                        _dlp.findings,
                        action=(
                            f"detected {_NOT_REDACTED}; request blocked"
                            if _may_redact
                            else f"detected on {_route_kind}; request blocked"
                        ),
                    )
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_block_byte_exact" if _is_byte_preserved else "dlp_block",
                            "message": (
                                f"Request blocked by DLP scanner: "
                                f"{len(_dlp.findings)} secret(s) detected {_where}. "
                                "Rewind or edit your message to "
                                "remove secrets, start a new session, or change "
                                "mode (TOKENPAK_DLP_MODE=warn)."
                            ),
                            "rule_ids": [f.rule_id for f in _dlp.findings],
                            "recovery": ["rewind", "new_session", "change_mode"],
                        }
                    )
                    return
                if not _is_byte_preserved:
                    _skipped_transforms.append((Transform.DLP_REDACT, "disallowed_by_route_plan"))
            elif _dlp.findings:
                from tokenpak.security.dlp import _warn_findings

                log_safely(
                    _warn_findings,
                    _dlp_log.getLogger(__name__),
                    _dlp.findings,
                    action="detected; request blocked",
                )
                self._refuse_for_dlp(
                    {
                        "type": "dlp_block",
                        "message": _dlp.refusal(
                            f"Request blocked by DLP scanner: "
                            f"{len(_dlp.findings)} secret(s) detected in outbound "
                            "prompt. Remove secrets before retrying."
                        ),
                        "rule_ids": [f.rule_id for f in _dlp.refused],
                    }
                )
                return
            del _dlp  # It holds the text of the findings.
        elif os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0" and not _is_guard_replay:
            # Validate DLP scanner mode fail-closed even for empty or binary bodies.
            try:
                from tokenpak.security.dlp import resolve_dlp_mode as _resolve_dlp_mode

                _resolve_dlp_mode(read_config_file=True)
            except Exception as _dlp_mode_exc:
                _is_invalid = type(_dlp_mode_exc).__name__ == "InvalidDLPModeError"
                self._refuse_for_dlp(
                    {
                        "type": "dlp_invalid_mode" if _is_invalid else "dlp_scan_error",
                        "message": (
                            _INVALID_DLP_MODE
                            if _is_invalid
                            else "Request blocked: DLP scanner unavailable (fail-closed)."
                        ),
                    }
                )
                return

        # A replayed request, one without its TPK directive or a redacted one is another body.
        self._declare_length(body, _sg_client_body)

        # Run compression pipeline hook if registered
        if should_log and _is_guarded and body:
            try:
                route = ps.router.route(target_url, dict(self.headers), body)
                model = route.model
                _logged_model = model
                _usage_parser_provider = _named_provider or route.provider or "unknown"
            except Exception:
                pass
            input_tokens = _estimate_tokens_from_body(body)

            # Observe-only optimization pipeline.
            # Pipeline composition lives in services/optimization/, which
            # owns all pipeline composition (a design invariant).
            # proxy/server.py only invokes it
            # over the byte-preserved request. Gated on
            # TOKENPAK_OPTIMIZATION_PIPELINE (default off); runs before
            # any body-mutating stage and never returns a different body
            # in observe-only mode. Trace is stashed locally for future
            # telemetry persistence.
            _optimization_trace = None
            _opt_failure = ""
            try:
                from tokenpak.services.optimization import run_observe_only as _opt_run

                _body_before_opt = body
                body, _optimization_trace = _opt_run(
                    request_id=_req_id,
                    body=body,
                    method="POST",
                    path=self.path,
                    headers=dict(self.headers),
                    target_url=target_url,
                    platform=_source_platform,
                    route=_route,
                    policy=_policy,
                )
                # Defensive: assert the pipeline did not mutate the body.
                # Observe-only mode MUST be byte-identical.
                if body is not _body_before_opt and body != _body_before_opt:
                    import logging as _opt_log

                    _opt_log.getLogger(__name__).error(
                        "optimization.pipeline: observe-only mode mutated body "
                        "(in=%d out=%d) — restoring original",
                        len(_body_before_opt or b""),
                        len(body or b""),
                    )
                    body = _body_before_opt
            except Exception as _opt_exc:
                # Fail-open: optimization scaffolding must never break a request.
                _opt_failure = type(_opt_exc).__name__
            if _opt_failure:
                import logging as _opt_log

                log_safely(
                    _opt_log.getLogger(__name__).debug,
                    "optimization.pipeline: skipped (%s)",
                    _opt_failure,
                )

            # Cache invalidator detection (log-only).
            # Skip transparent mode — transparent must remain side-effect-free.
            # Runs on original (pre-compression) body so semantic fields are intact.
            if ps.compilation_mode != "transparent" and is_model_request:
                try:
                    from tokenpak.proxy.cache_invalidator import (
                        _body_signature,
                        _diff_signatures,
                        _get_session_cache,
                        _submit_cache_invalidator_events,
                        _tracking_key,
                    )
                    from tokenpak.proxy.request_pipeline import _resolve_session_id

                    _CI_DB = getattr(
                        self, "_request_ledger_path", None
                    ) or _handler_monitor_db_path(self)

                    _ci_session_id = _resolve_session_id(self.headers, model)
                    _ci_cache = _get_session_cache()
                    _ci_sig = _body_signature(body)
                    _ci_was_replay = _is_guard_replay
                    _ci_model = model
                    # A body that is not a readable JSON object has no
                    # signature and leaves every stored one in place
                    # (cache_invalidator module docstring). Requests are
                    # tracked per (session, model, system prefix), so a
                    # subagent is not compared with its parent; events are
                    # written as digests on a background thread.
                    # Recording waits until after guard and reroute pauses
                    # so unsent pauses never record false cache changes.

                    def _ci_record(
                        replay_body: bytes | None = None, replay_model: str = ""
                    ) -> None:
                        try:
                            sig = (
                                _body_signature(replay_body) if replay_body is not None else _ci_sig
                            )
                            if sig is None:
                                return
                            key_model = (
                                replay_model
                                if replay_body is not None and replay_model
                                else _ci_model
                            )
                            key = _tracking_key(_ci_session_id, key_model, sig)
                            prev_sig = _ci_cache.get(key)
                            if prev_sig is not None:
                                events = _diff_signatures(prev_sig, sig)
                                if events:
                                    _submit_cache_invalidator_events(
                                        _CI_DB, None, _ci_session_id, events
                                    )
                            _ci_cache.put(key, sig)
                        except Exception:
                            pass  # fail-open: never break a request over telemetry
                except Exception:
                    pass  # fail-open: never break a request over telemetry

            # When a replaced evaluate runs and reroute did not already strip a
            # directive, remove any recognized leading [TPK: ...] directive
            # before mutating transforms (vault injection, tool normalization,
            # request hooks) can move it away from the start of the message.
            # If no transform mutates the body, restore the pre-transform bytes
            # so Phase 3 keeps its exact original-body and stripped-body DLP path.
            _sg_raw = None
            _sg_final = None
            if _sg_first is not None and _sg_first.limits.cfg.enabled and body:
                # A redaction changed the body, so its directives are read again.
                _sg_now = (
                    _sg_first
                    if body == _sg_received
                    else _sg_mod._evaluator_bodies(
                        body,
                        _sg_inbound_model,
                        _sg_session,
                        dict(self.headers),
                        config=_sg_first.limits.cfg,
                    )
                )
                if isinstance(_sg_now, _sg_mod.GuardOutcome):
                    self._write_accounting_block(_sg_now)
                    return
                if _sg_now.stripped != body:
                    _sg_raw, _sg_final = body, _sg_now.stripped
                    if not _is_byte_preserved:
                        body = _sg_final

            _vault_appended_system_block = False
            if _is_byte_preserved:
                # Byte-exact path (Claude Code, Anthropic OAuth, transparent
                # mode): READ-ONLY JSON parse for top-level ``stream`` boolean
                # — never mutate, vault-splice, or re-serialize the wire bytes.
                try:
                    is_streaming = _body_requests_stream(body)
                except Exception:
                    is_streaming = False
                _injection_skip_reason = "byte_exact"
                _skipped_transforms.append((Transform.VAULT_INJECT, _route_plan.policy_reason))
            elif _is_guard_replay:
                # Approved replay of an already-transformed held request:
                # READ-ONLY JSON parse for top-level ``stream`` boolean
                # — never re-mutate or vault-splice the approved wire bytes.
                try:
                    is_streaming = _body_requests_stream(body)
                except Exception:
                    is_streaming = False
                _injection_skip_reason = "guard_replay"
                _skipped_transforms.append((Transform.VAULT_INJECT, "guard_replay"))
            else:
                # READ-ONLY parse — body bytes must NOT be reconstructed from this dict
                try:
                    is_streaming = _body_requests_stream(body)
                except Exception:
                    pass

                # Vault injection for normalized routes when permitted by RoutePlan.
                if _route_plan.permits(Transform.VAULT_INJECT):
                    try:
                        from tokenpak.proxy.adapters.utils import _detect_adapter
                        from tokenpak.proxy.pipeline import PipelineResult as _PLResultJ
                        from tokenpak.proxy.pipeline import stage_vault_injection
                        from tokenpak.proxy.request import ProxyRequest as _PReqJ
                        from tokenpak.proxy.request_pipeline import _resolve_session_id as _rsiJ

                        _body_before_vault = body
                        _prj = _PReqJ(
                            method="POST",
                            url=target_url,
                            # The plan has decided about the credential that is sent. A
                            # token that is replaced must not decide again in the stage.
                            headers={
                                _hk: _hv
                                for _hk, _hv in dict(self.headers).items()
                                if _hk.lower() != "authorization"
                            },
                            body=body,
                            source_platform=_source_platform,
                            session_id=_rsiJ(self.headers, model),
                        )
                        # The detection reads the headers before the path. The key or
                        # version header of another API must not decide the format of
                        # these two calls to a configured provider.
                        _openai_api = next(
                            (
                                api
                                for api in ("/chat/completions", "/responses")
                                if _custom_name and parsed.path.rstrip("/").endswith(api)
                            ),
                            None,
                        )
                        _adapter = (
                            _detect_adapter(f"/v1{_openai_api}", {})
                            if _openai_api
                            else _detect_adapter(target_url, dict(self.headers), body)
                        )
                        # On Anthropic Messages routes handled by the downstream
                        # CACHE_MARKERS stage, vault injection adds text ONLY so it
                        # never inserts an unattributed hardcoded ephemeral marker
                        # that would spoof caller-managed caching and drop configured
                        # TTL, tool breakpoints, or CACHE_MARKERS receipt attribution.
                        _defer_markers_to_stage = (
                            is_anthropic_messages_url(target_url) and ps.request_hook is not None
                        )
                        _vault_policy = {
                            **_policy,
                            "vault_cache_markers": (
                                False
                                if _defer_markers_to_stage
                                else _route_plan.permits(Transform.CACHE_MARKERS)
                            ),
                        }
                        _prj, _vstage = stage_vault_injection(_prj, _vault_policy, adapter=_adapter)
                        body = _prj.body
                        if body != _body_before_vault:
                            _applied_transforms.append(Transform.VAULT_INJECT)
                            _body_mutated_by_transform = True
                            if is_anthropic_messages_url(target_url):
                                try:
                                    _sys_before = json.loads(_body_before_vault).get("system")
                                    _sys_after = json.loads(body).get("system")
                                    _len_before = (
                                        len(_sys_before)
                                        if isinstance(_sys_before, list)
                                        else (
                                            1 if isinstance(_sys_before, str) and _sys_before else 0
                                        )
                                    )
                                    if (
                                        isinstance(_sys_after, list)
                                        and len(_sys_after) > _len_before
                                    ) or (
                                        _sys_before in (None, "", [])
                                        and _sys_after not in (None, "", [])
                                    ):
                                        _vault_appended_system_block = True
                                except Exception:
                                    pass
                        (
                            _injected_tokens,
                            _injected_sources,
                            _injection_skip_reason,
                        ) = _read_injection_receipt(_PLResultJ(request=_prj, stages=[_vstage]))
                    except Exception:
                        pass  # fail-open: vault injection failure must never break a request
                else:
                    _injection_skip_reason = "disallowed_by_route_plan"
                    _skipped_transforms.append((Transform.VAULT_INJECT, "disallowed_by_route_plan"))

            # Google streaming is signalled by URL, not body: path contains
            # streamGenerateContent or query param ?alt=sse.
            if not is_streaming and (
                "streamGenerateContent" in target_url or "alt=sse" in target_url
            ):
                is_streaming = True

            # Tool schema normalization gated and attributed independently of CAPSULE.
            if not _is_byte_preserved and not _is_guard_replay and body:
                if _route_plan.permits(Transform.TOOL_SCHEMA_NORMALIZE):
                    try:
                        _norm_body, _schema_changed = _sdk_transforms.normalize(body, _sdk_policy)
                        if _norm_body is not None and _norm_body != body:
                            body = _norm_body
                            _applied_transforms.append(Transform.TOOL_SCHEMA_NORMALIZE)
                            _body_mutated_by_transform = True
                    except Exception:
                        pass
                else:
                    _skipped_transforms.append(
                        (Transform.TOOL_SCHEMA_NORMALIZE, "disallowed_by_route_plan")
                    )

            if ps.request_hook and not _is_byte_preserved and not _is_guard_replay:
                if _route_plan.permits(Transform.CAPSULE):
                    _hook_failure = ""
                    try:
                        from tokenpak.proxy.capsule_integration import (
                            _SKIP_TOOL_SCHEMA_NORMALIZE,
                        )

                        _body_before_hook = body
                        _skip_tok = _SKIP_TOOL_SCHEMA_NORMALIZE.set(True)
                        try:
                            _hooked = ps.request_hook(body, model, trace)
                        finally:
                            _SKIP_TOOL_SCHEMA_NORMALIZE.reset(_skip_tok)
                        _hook_applied: list[Transform] = []
                        _compressed = _hooked[0] != _body_before_hook
                        if _compressed:
                            _hook_applied.append(Transform.CAPSULE)
                        if is_anthropic_messages_url(target_url) and _route_plan.permits(
                            Transform.CACHE_MARKERS
                        ):
                            # Other providers have no ``cache_control`` field, and
                            # Google refuses a request with an unknown field.
                            # Explicit 3-way branch: True -> mark_cache, None -> legacy, False -> unchanged.
                            if _sdk_policy.cache_markers is True:
                                _marked_body = _sdk_transforms.mark_cache(
                                    _hooked[0],
                                    exclude_last_system=_vault_appended_system_block,
                                )
                            elif _sdk_policy.cache_markers is None:
                                _marked_body = apply_stable_cache_control(
                                    _hooked[0],
                                    exclude_last_system=_vault_appended_system_block,
                                )
                            else:
                                _marked_body = _hooked[0]
                            _markers_changed = _marked_body != _hooked[0]
                            if _markers_changed:
                                _hook_applied.append(Transform.CACHE_MARKERS)
                            _hooked = (_marked_body, *_hooked[1:])
                        body, sent_input_tokens, input_tokens, protected_tokens = _hooked
                        if _hook_applied:
                            _applied_transforms.extend(_hook_applied)
                            _body_mutated_by_transform = True
                        if _compressed and sent_input_tokens:
                            _removed_tokens = max(0, input_tokens - sent_input_tokens)
                    except Exception as hook_err:
                        _hook_failure = type(hook_err).__name__
                    if _hook_failure:
                        # Graceful degradation: compression failed — forward original request unchanged.
                        # The user still gets a response; we log and track the event.
                        import logging as _logging

                        log_safely(
                            _logging.getLogger(__name__).warning,
                            "tokenpak: compression failed (passthrough mode active): %s — "
                            "original request will be forwarded unchanged",
                            _hook_failure,
                        )
                        log_safely(
                            print,
                            f"  ⚠ Compression failed ({_hook_failure})\n"
                            f"    → Forwarding original request (passthrough mode). "
                            f"Run `tokenpak doctor` for diagnostics.",
                        )
                        get_degradation_tracker().record_compression_failure(_hook_failure)
                        sent_input_tokens = input_tokens
                        _markers_changed = False
                        # body is unchanged (assignment failed, original value retained)
                else:
                    _skipped_transforms.append((Transform.CAPSULE, "disallowed_by_route_plan"))

            if _sg_raw is not None and not _is_byte_preserved:
                if body == _sg_final:
                    body = _sg_raw
                else:
                    _sg_final = None
                    _directive_stripped = True
                    if _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP):
                        if Transform.TPK_DIRECTIVE_STRIP not in _applied_transforms:
                            _applied_transforms.append(Transform.TPK_DIRECTIVE_STRIP)

            # Reconcile canonical post-transform model BEFORE Phase 2b cross-model
            # hold lookup and final outbound DLP so cross-model replays are
            # substituted and DLP-scanned ONCE BEFORE Phase 3 consumes any hold
            # or creates any grant.
            _sg_guard_model = _sg_inbound_model
            _sg_model_malformed = False
            if _is_guard_replay and _sg_ctx is not None and _sg_ctx.scope_replay is not None:
                _sg_guard_model = (_sg_ctx.scope_replay.model or "").strip() or request_model(
                    target_url, ""
                )
            elif _body_mutated_by_transform or _directive_stripped:
                _sg_guard_model, _sg_model_malformed = _canonical_guard_model(
                    body, target_url, strict=True
                )
            else:
                _sg_model_malformed = _sg_inbound_malformed
            _logged_model = (
                _sg_guard_model
                or (model.strip() if isinstance(model, str) else "")
                or request_model(target_url, "")
                or "unknown"
            )
            if _body_mutated_by_transform or _directive_stripped:
                _logged_model = _sg_guard_model or request_model(target_url, "") or "unknown"

            # Fail closed on malformed inbound model values or malformed transformed
            # JSON whenever TokenPakGuard is active (including patched evaluate()).
            if _sg_model_malformed and (_sg_ctx is not None or _sg_custom_evaluate is not None):
                from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                self._write_guard_outcome(
                    _fail_closed_outcome(
                        ValueError(
                            "request body is invalid UTF-8/JSON or has a malformed model field"
                        )
                    ),
                    body,
                    target_url,
                )
                return

            # ── TokenPakGuard Phase 2b: cross-model hold lookup ────────────
            # Runs ONLY when transforms changed the model and Phase 1 had no hold
            # on the inbound model, strictly BEFORE final outbound DLP.
            if (
                _sg_ctx is not None
                and not _is_guard_replay
                and _sg_guard_model != _sg_ctx.inbound_model
            ):
                try:
                    from tokenpak.proxy.tokenpak_guard import (
                        resolve_cross_model_hold as _sg_resolve_cross,
                    )

                    _sg_cross = _sg_resolve_cross(
                        _sg_ctx,
                        _sg_guard_model,
                        body,
                        later=_sg_question_audit if _reroute_enforced is not None else None,
                    )
                    if _sg_cross.outcome is not None:
                        if _reroute_enforced is None or _sg_cross.outcome.kind == "cancel":
                            self._write_guard_outcome(_sg_cross.outcome, body, target_url)
                            return
                        # A mandatory limit goes first, and it needs the final body.
                        _sg_question = _sg_cross.outcome
                    if _sg_cross.context is not None and _sg_cross.context is not _sg_ctx:
                        _sg_ctx = _sg_cross.context
                        if _sg_ctx.scope_replay is not None:
                            _sg_other_route = held_route.refuse_other_route(
                                _sg_ctx.scope_replay, _sg_route, _sg_ctx.cfg.audit_db_path
                            )
                            if _sg_other_route is not None:
                                self._write_guard_outcome(_sg_other_route, body, target_url)
                                return
                            _is_guard_replay = True
                            body = _sg_ctx.forward_body
                            _sg_anchor_body = body
                            _client_markers = _replay_client_markers(_sg_ctx.scope_replay, body)
                            _applied_transforms.clear()
                            _skipped_transforms.clear()
                            _markers_changed = False
                            _injected_tokens = 0
                            _injected_sources = ""
                            _injection_skip_reason = "guard_replay"
                            _removed_tokens = 0
                            protected_tokens = 0
                            sent_input_tokens = 0
                            input_tokens = max(1, len(body) // 4) if body else 0
                            self._apply_guard_replay_headers(_sg_ctx.scope_replay)
                            try:
                                is_streaming = _url_is_streaming or _body_requests_stream(body)
                            except Exception:
                                is_streaming = _url_is_streaming
                        elif _sg_ctx.forward_body != body:
                            # Only the hold of the final model showed this directive.
                            body = _sg_ctx.forward_body
                            _sg_anchor_body = body
                            _directive_stripped = True
                            if (
                                _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP)
                                and Transform.TPK_DIRECTIVE_STRIP not in _applied_transforms
                            ):
                                _applied_transforms.append(Transform.TPK_DIRECTIVE_STRIP)
                except Exception as _sg_cross_exc:
                    from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                    self._write_accounting_block(_fail_closed_outcome(_sg_cross_exc))
                    return

            # ── Post-transform / replay final outbound DLP scan ────────────
            # Runs ONCE AFTER the last permitted transform (or replay body
            # substitution) and strictly BEFORE Phase 3 commits any hold
            # consumption, grant creation, or rolling-cap spend ticket.
            if (
                (_body_mutated_by_transform or _is_guard_replay)
                and os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0"
                and body
            ):
                import logging as _post_dlp_log

                _post_dlp = _dlp_scan(
                    body, _clean, may_redact=_route_plan.permits(Transform.DLP_REDACT)
                )
                if _post_dlp.error:
                    if _post_dlp.invalid_mode:
                        log_safely(
                            _post_dlp_log.getLogger(__name__).warning,
                            "tokenpak.dlp: post-transform invalid scanner mode (fail-closed): %s",
                            _post_dlp.error,
                        )
                        self._refuse_for_dlp(
                            {
                                "type": "dlp_invalid_mode",
                                "message": _INVALID_DLP_MODE,
                            }
                        )
                        return
                    if _post_dlp.mode != "warn":
                        log_safely(
                            _post_dlp_log.getLogger(__name__).warning,
                            "tokenpak.dlp: post-transform scan error in %s mode (fail-closed): %s",
                            _post_dlp.mode or "unknown",
                            _post_dlp.error,
                        )
                        mode_desc = (
                            f"while TOKENPAK_DLP_MODE={_post_dlp.mode} is active"
                            if _post_dlp.mode
                            else "before mode resolution"
                        )
                        self._refuse_for_dlp(
                            {
                                "type": "dlp_scan_error",
                                "message": (
                                    f"Request blocked: final outbound DLP scanner failed "
                                    f"{mode_desc} (fail-closed)."
                                ),
                            }
                        )
                        return
                    _dlp_scanned = ("", False)
                    log_safely(
                        _post_dlp_log.getLogger(__name__).warning,
                        "tokenpak.dlp: post-transform scan error in warn mode, "
                        "the request goes out unread: %s",
                        _post_dlp.error,
                    )
                elif _post_dlp.only_warns:
                    from tokenpak.security.dlp import _warn_findings

                    log_safely(
                        _warn_findings,
                        _post_dlp_log.getLogger(__name__),
                        _post_dlp.findings,
                        hint=" (detected after outbound transform)" + _post_dlp.hint,
                    )
                elif _post_dlp.redacted is not None and _is_guard_replay:
                    # The approval is for the exact bytes of the held request, and the
                    # plan describes the credential of the approval. A replay never changes.
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_block",
                            "message": (
                                "Request blocked by final outbound DLP scanner: the approved "
                                "request contains a secret, and an approved request is never "
                                "changed. Nothing was sent."
                            ),
                        }
                    )
                    return
                elif _post_dlp.redacted is not None:
                    body = _post_dlp.redacted
                    if Transform.DLP_REDACT not in _applied_transforms:
                        _applied_transforms.append(Transform.DLP_REDACT)
                    _sg_guard_model, _sg_post_dlp_bad = _canonical_guard_model(
                        body, target_url, strict=True
                    )
                    _logged_model = _sg_guard_model or request_model(target_url, "") or "unknown"
                    if _sg_post_dlp_bad and (
                        _sg_ctx is not None or _sg_custom_evaluate is not None
                    ):
                        from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                        self._write_guard_outcome(
                            _fail_closed_outcome(
                                ValueError(
                                    "post-DLP redacted body is invalid JSON or has a malformed model field"
                                )
                            ),
                            body,
                            target_url,
                        )
                        return
                elif _post_dlp.findings and _post_dlp.mode == "redact":
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_block_byte_exact" if _is_byte_preserved else "dlp_block",
                            "message": (
                                f"Request blocked by post-transform DLP scanner: a secret is "
                                f"{_NOT_REDACTED}. Nothing was sent."
                                if _route_plan.permits(Transform.DLP_REDACT)
                                else "Request blocked by post-transform DLP scanner "
                                "on a route where redaction is disallowed."
                            ),
                            "rule_ids": [f.rule_id for f in _post_dlp.findings],
                        }
                    )
                    return
                elif _post_dlp.findings:
                    from tokenpak.security.dlp import _warn_findings

                    log_safely(
                        _warn_findings,
                        _post_dlp_log.getLogger(__name__),
                        _post_dlp.findings,
                        action="detected after transform; request blocked",
                    )
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_block",
                            "message": _post_dlp.refusal(
                                f"Request blocked by final outbound DLP scanner: "
                                f"{len(_post_dlp.findings)} secret(s) detected after "
                                "context transform. Remove secrets before retrying."
                            ),
                            "rule_ids": [f.rule_id for f in _post_dlp.refused],
                        }
                    )
                    return
                del _post_dlp
            elif _is_guard_replay and os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0":
                # Empty replay body still validates the active DLP mode fail-closed.
                try:
                    from tokenpak.security.dlp import resolve_dlp_mode as _resolve_replay_dlp_mode

                    _resolve_replay_dlp_mode(read_config_file=True)
                except Exception as _replay_dlp_exc:
                    _is_bad = type(_replay_dlp_exc).__name__ == "InvalidDLPModeError"
                    self._refuse_for_dlp(
                        {
                            "type": "dlp_invalid_mode" if _is_bad else "dlp_scan_error",
                            "message": (
                                _INVALID_DLP_MODE
                                if _is_bad
                                else "Request blocked: final outbound DLP scanner unavailable (fail-closed)."
                            ),
                        }
                    )
                    return

            # A late replay replaces the request on which the forecast ran.
            # Check the held bytes below, never the approval message.
            # An estimate gets no pause, which saves a handoff. The same for a message
            # with only directives: it sends nothing, and the guard asks for a question.
            if _is_guard_replay or (
                _sg_ctx is not None
                and (
                    (_sg_ctx.tip_directive is not None and _sg_ctx.tip_directive.estimate_only)
                    or _sg_ctx.is_empty
                )
            ):
                _reroute_enforced = _reroute_handoff = None
                _reroute_response_headers = {}

            # A replaced evaluate may still find a hold on the final model.
            # Look it up once, without spending an approval. A reply can
            # release or cancel that hold even if its own history is costly.
            _replay_advice: dict[str, str] = {}
            _sg_wrapped_hold = False
            _sg_wrapped_local = False
            if _sg_custom_evaluate is not None:
                try:
                    _sg_config = (
                        {"config": self._guard_accounting.preflight_config}
                        if _sg_durable_guard
                        else {}
                    )
                    # The reply is read from the request of the client, and the
                    # transformed body is the one to send.
                    _sg_bodies = _sg_mod._evaluator_bodies(
                        _sg_received,
                        _sg_guard_model,
                        _sg_session,
                        dict(self.headers),
                        **_sg_config,
                        first=_sg_first,
                        final_body=_sg_final if _sg_final is not None else body,
                        reroute_only=_sg_reroute_only,
                    )
                    if not isinstance(_sg_bodies, _sg_mod.GuardOutcome):
                        _sg_wrapped_hold = _sg_bodies.held is not None
                        _sg_wrapped_local = _sg_bodies.local_reply
                except Exception as _sg_lookup_error:
                    _sg_bodies = _sg_mod._fail_closed_outcome(_sg_lookup_error)
                if isinstance(_sg_bodies, _sg_mod.GuardOutcome):
                    self._write_accounting_block(_sg_bodies)
                    return
                if _sg_bodies.is_estimate:
                    # Only the final model showed it: the same rules as above.
                    _sg_custom_evaluate = _sg_mod._DEFAULT_EVALUATE
                    _reroute_enforced = _reroute_handoff = None
                    _reroute_response_headers = {}

            # ── Enforced reroute: a mandatory limit answers first, then the pause ──
            # A paused request goes no further, so it takes no approval or spend.
            _sg_phase2c_tip = (
                _sg_bodies.limits.tip_directive
                if _sg_custom_evaluate is not None
                else (_sg_ctx.tip_directive if _sg_ctx is not None else None)
            )
            _sg_is_estimate_only = bool(_sg_phase2c_tip and _sg_phase2c_tip.estimate_only)
            _sg_pre_enforced_checked = False
            if (
                _reroute_enforced is not None
                and _sg_wrapped_hold
                and _sg_bodies.expected is None
                and not _sg_bodies.local_reply
            ):
                # Before a wrapped evaluator can answer with a pending question.
                _limit_refusal = self._mandatory_refusal(
                    _sg_bodies.limits, _sg_bodies.stripped, _sg_guard_model
                )
                if _limit_refusal is not None:
                    self._write_accounting_block(_limit_refusal)
                    return
            if _reroute_enforced is not None and not (_sg_wrapped_hold or _sg_wrapped_local):
                _limit_refusal = self._mandatory_refusal(
                    _sg_bodies.limits if _sg_custom_evaluate is not None else _sg_ctx,
                    _sg_bodies.stripped if _sg_custom_evaluate is not None else body,
                    _sg_guard_model,
                )
                if _limit_refusal is not None:
                    self._write_accounting_block(_limit_refusal)
                    return
                if not _sg_is_estimate_only:
                    _sg_pre_enforced_checked = True
                if _sg_question is not None:
                    for _write_audit in _sg_question_audit:
                        _write_audit()
                    self._write_guard_outcome(_sg_question, body, target_url)
                    return
                if _reroute_pause and not _sg_is_estimate_only:
                    self._write_reroute_pause(*_reroute_handoff, _dlp_scanned)
                    return

            _clean.clear()

            # ── TokenPakGuard Phase 3: single authoritative post-transform admission ──
            if _sg_ctx is not None or _sg_custom_evaluate is not None:
                _sg_refusal = None
                _sg_fresh_reroute_outcome: Any = None
                _sg_fresh_enforced_checked = False
                try:
                    from tokenpak.proxy.tokenpak_guard import (
                        admit_final as _sg_admit_final,
                    )

                    if _sg_custom_evaluate is not None:
                        _sg_expected = _sg_bodies.expected
                        _sg_scanned_expected = None
                        _sg_replay_refusal = None
                        if _sg_expected is not None and _sg_expected != body:
                            # Before the evaluator can use an approval.
                            if _sg_bodies.held is not None:
                                _sg_refusal = held_route.refuse_other_route(
                                    _sg_bodies.held, _sg_route, _sg_bodies.limits.cfg.audit_db_path
                                )
                            if _sg_refusal is None:
                                _sg_refusal = self._scan_evaluator_body(
                                    _sg_expected,
                                    may_redact=_route_plan.permits(Transform.DLP_REDACT),
                                    evaluated=False,
                                )
                            if _sg_refusal is None:
                                _sg_scanned_expected = _sg_expected
                        if _sg_refusal is None:
                            # Runs when the built-in evaluator is about to admit the
                            # request, never for a replacement that does not call it.
                            def _sg_before_admission(_ctx: Any, _final: bytes) -> Any:
                                nonlocal _sg_replay_refusal, _sg_scanned_expected
                                nonlocal _sg_fresh_reroute_outcome, _sg_fresh_enforced_checked

                                def _refusal() -> Any:
                                    nonlocal _sg_scanned_expected
                                    nonlocal _sg_fresh_reroute_outcome, _sg_fresh_enforced_checked
                                    _hold = _ctx.scope_replay
                                    _tip = _ctx.tip_directive
                                    if _hold is None and _tip is not None and _tip.estimate_only:
                                        return None  # Sends nothing.
                                    _model = _sg_guard_model
                                    if _hold is not None:
                                        _model, _ = _canonical_guard_model(
                                            _final,
                                            target_url,
                                            fallback=(_hold.model or "").strip() or _sg_guard_model,
                                        )
                                        _found = held_route.refuse_other_route(
                                            _hold, _sg_route, _ctx.cfg.audit_db_path
                                        )
                                        if _found is not None:
                                            return _found
                                    if _final != _sg_scanned_expected and (
                                        _hold is not None or _final != body
                                    ):
                                        _found = self._scan_evaluator_body(
                                            _final,
                                            may_redact=_route_plan.permits(Transform.DLP_REDACT),
                                            evaluated=False,
                                        )
                                        if _found is not None:
                                            return _found
                                        _sg_scanned_expected = _final
                                    # The hold expired or was cancelled after the lookup, so
                                    # this turn is a fresh request that still needs its pause.
                                    _late_pause = _hold is None and (
                                        (_sg_wrapped_hold or _sg_wrapped_local)
                                        and _reroute_enforced is not None
                                    )
                                    if _sg_durable_guard or _late_pause:
                                        _found = self._mandatory_refusal(_ctx, _final, _model)
                                        if _found is not None:
                                            return _found
                                    if _hold is not None:
                                        _replay_advice.clear()
                                        return held_route._replay_pause(
                                            _hold,
                                            _final,
                                            _tip,
                                            _replay_advice,
                                            lambda: self._mandatory_refusal(_ctx, _final, _model),
                                        )
                                    if _late_pause:
                                        if _reroute_pause:
                                            _sg_fresh_reroute_outcome = _sg_mod.GuardOutcome(
                                                kind="block", http_status=402
                                            )
                                            return _sg_fresh_reroute_outcome
                                        _sg_fresh_enforced_checked = True
                                    if not _ctx.spent:
                                        held_route._remember_skip(_sg_route, _tip)
                                    return None

                                _sg_replay_refusal = _refusal()
                                return _sg_replay_refusal

                            _sg_outcome = _sg_bodies.run(
                                _sg_custom_evaluate,
                                body,
                                _sg_guard_model,
                                _sg_session,
                                self._headers_for_hold(),
                                before_admission=_sg_before_admission,
                                request_id=self._tokenpak_request_id or "",
                                **_sg_config,
                            )
                        else:
                            _sg_outcome = _sg_refusal
                    else:
                        if _sg_ctx.scope_replay is not None:
                            _pause = held_route._replay_pause(
                                _sg_ctx.scope_replay,
                                body,
                                _sg_ctx.tip_directive,
                                _replay_advice,
                                lambda: self._mandatory_refusal(_sg_ctx, body, _sg_guard_model),
                            )
                            if _pause is not None:
                                if _replay_advice:
                                    self._write_accounting_block(
                                        _pause, extra_headers=_replay_advice
                                    )
                                else:
                                    self._write_accounting_block(_pause)
                                return
                        elif not _sg_ctx.spent:
                            held_route._remember_skip(_sg_route, _sg_ctx.tip_directive)
                        _sg_outcome = _sg_admit_final(
                            _sg_ctx.named(
                                self._tokenpak_request_id,
                                getattr(self._guard_accounting, "coverage_id", ""),
                            ),
                            body,
                            _sg_guard_model,
                            target_url=target_url,
                        )
                    _sg_admission_ticket = getattr(_sg_outcome, "admission_ticket", None)
                    # A replaced evaluate can report a decision for another body,
                    # so admission measures the body that is sent and decides again.
                    if _sg_custom_evaluate is None:
                        _sg_outcome_decision = getattr(_sg_outcome, "decision", None)
                    _sg_approval_used = getattr(_sg_outcome, "approval_used", "")
                    self._guard_accounting.admission_ticket = _sg_admission_ticket
                    if _sg_refusal is not None:
                        pass
                    elif _sg_outcome.kind in ("forward", "forward_modified", "replay"):
                        # ``admit_final`` returns the scanned body. A replaced
                        # ``evaluate`` may also choose the scanned body without
                        # its directive or, when it used the approval of a
                        # hold, the held body. The proxy sends its own copy of
                        # these bytes and refuses every other body.
                        _chosen = _sg_outcome.body
                        _sg_approved_replay = (
                            _sg_custom_evaluate is not None
                            and _sg_outcome.kind == "replay"
                            and _chosen is not None
                            and _sg_bodies.is_approved_hold(_chosen)
                        )
                        _sg_guard_active = bool(
                            _sg_custom_evaluate is not None and _sg_bodies.limits.cfg.enabled
                        )
                        _sg_passthrough_unstripped = (
                            _sg_guard_active
                            and not _sg_approved_replay
                            and _sg_bodies.stripped != body
                            and (_chosen is None or _chosen == body)
                        )
                        # Stripping a control reply can yield the exact bytes
                        # of the approved hold. It is still a replay.
                        if _sg_custom_evaluate is not None and (
                            (_chosen is not None and (_chosen != body or _sg_approved_replay))
                            or _sg_passthrough_unstripped
                        ):
                            _sg_held = None
                            _sg_next = None
                            if _sg_approved_replay:
                                _sg_held = _sg_bodies.approved_hold(_chosen)
                                if _sg_held is not None:
                                    _sg_next = _sg_held.raw_request_blob
                            elif _sg_passthrough_unstripped:
                                _sg_next = _sg_bodies.stripped
                            elif _sg_outcome.kind != "replay" and _chosen == _sg_bodies.stripped:
                                _sg_next = _sg_bodies.stripped
                            _sg_next_model, _sg_next_bad = (
                                ("", True)
                                if _sg_next is None
                                else _canonical_guard_model(
                                    _sg_next, target_url, fallback=_sg_guard_model, strict=True
                                )
                            )
                            if _sg_next is None or _sg_next_bad:
                                import logging as _sg_log

                                from tokenpak.proxy.tokenpak_guard import (
                                    _evaluator_refusal,
                                    _explain,
                                )

                                log_safely(
                                    _sg_log.getLogger(__name__).warning,
                                    "tokenpak.spend_guard: refused the body that a replaced "
                                    "evaluate returned: it is not an allowed body",
                                )
                                _sg_refusal = _evaluator_refusal(
                                    "tokenpak_guard_evaluator_body_refused",
                                    "TokenPakGuard refused this request and sent nothing: the "
                                    "installed replacement for tokenpak_guard.evaluate returned "
                                    "a request body that it may not send. It may return the body "
                                    "it was given, that body without its control directive, or "
                                    "the held request that was approved.",
                                    explanation=_explain.without_numbers(),
                                )
                            elif _sg_next != _sg_scanned_expected:
                                _sg_refusal = self._scan_evaluator_body(
                                    _sg_next,
                                    may_redact=_route_plan.permits(Transform.DLP_REDACT),
                                    evaluated=True,
                                )
                            if _sg_refusal is None:
                                body = _sg_next
                                _sg_guard_model = _sg_next_model
                                _logged_model = (
                                    _sg_guard_model or request_model(target_url, "") or "unknown"
                                )
                                if _sg_held is not None:
                                    _is_guard_replay = True
                                    _reroute_handoff = None
                                    _client_markers = _replay_client_markers(_sg_held, body)
                                    _applied_transforms.clear()
                                    _skipped_transforms.clear()
                                    _markers_changed = False
                                    _injected_tokens = 0
                                    _injected_sources = ""
                                    _injection_skip_reason = "guard_replay"
                                    _removed_tokens = 0
                                    protected_tokens = 0
                                    self._apply_guard_replay_headers(_sg_held)
                                else:
                                    _directive_stripped = True
                                    if (
                                        _route_plan.permits(Transform.TPK_DIRECTIVE_STRIP)
                                        and Transform.TPK_DIRECTIVE_STRIP not in _applied_transforms
                                    ):
                                        _applied_transforms.append(Transform.TPK_DIRECTIVE_STRIP)
                                # The choices below were made for the replaced body.
                                sent_input_tokens = _estimate_tokens_from_body(body)
                                input_tokens = sent_input_tokens + _removed_tokens
                                is_streaming = _url_is_streaming or _body_requests_stream(body)
                                _approved_once = _retry_policy.approved_once
                                _retry_policy = UpstreamRetryPolicy.from_env(
                                    body=body,
                                    headers=dict(self.headers),
                                    target_url=target_url,
                                    method=method,
                                )
                                _retry_policy.approved_once = _approved_once
                        # A custom evaluator can choose to forward the reply
                        # itself (passthrough forward/replay or a wrapper that
                        # overrides built-in admission). Always apply mandatory
                        # limits on non-admitted forwards, regardless of reroute
                        # forecast, and apply any deferred enforced reroute pause.
                        if (
                            _sg_custom_evaluate is not None
                            and not _is_guard_replay
                            and _sg_refusal is None
                        ):
                            if (
                                _sg_bodies.limits.cfg.enabled
                                and not _sg_fresh_enforced_checked
                                and not (_sg_pre_enforced_checked and body == _sg_bodies.stripped)
                                and body not in _sg_bodies.admitted
                            ):
                                from dataclasses import replace as _sg_replace

                                _reply_tip = _sg_bodies.limits.tip_directive
                                if _reply_tip is not None and _reply_tip.estimate_only:
                                    _reply_tip = _sg_replace(_reply_tip, estimate_only=False)
                                _limit = self._mandatory_refusal(
                                    _sg_replace(_sg_bodies.limits, tip_directive=_reply_tip),
                                    body,
                                    _sg_guard_model,
                                )
                                if _limit is not None:
                                    self._write_accounting_block(_limit)
                                    return
                            if (
                                _reroute_enforced is not None
                                and not _sg_fresh_enforced_checked
                                and _reroute_pause
                                and (_sg_wrapped_hold or _sg_wrapped_local or _sg_is_estimate_only)
                            ):
                                self._write_reroute_pause(*_reroute_handoff, _dlp_scanned)
                                return
                        if _is_guard_replay:
                            _reroute_response_headers = _replay_advice
                        if _sg_outcome.kind == "replay" or getattr(
                            _sg_outcome, "approved_once", False
                        ):
                            _retry_policy.approved_once = True
                        _sg_anchor_body = body
                        _sg_admit_model = _sg_guard_model
                        _pair_before = _estimate_pairs.before(self.headers, _sg_outcome_decision)
                        if _sg_outcome.kind != "replay":
                            from tokenpak.proxy.tokenpak_guard._explain import warning_headers

                            _guard_warning = warning_headers(_sg_outcome_decision)
                        model = _logged_model
                    else:
                        if (
                            _sg_custom_evaluate is not None
                            and _sg_fresh_reroute_outcome is not None
                            and _sg_outcome is _sg_fresh_reroute_outcome
                        ):
                            self._write_reroute_pause(*_reroute_handoff, _dlp_scanned)
                            return
                        if (
                            _sg_custom_evaluate is not None
                            and _sg_replay_refusal is not None
                            and _sg_outcome is _sg_replay_refusal
                        ):
                            if _replay_advice:
                                self._write_accounting_block(
                                    _sg_outcome, extra_headers=_replay_advice
                                )
                            else:
                                self._write_accounting_block(_sg_outcome)
                        else:
                            self._write_guard_outcome(_sg_outcome, body, target_url)
                        return
                except Exception as _sg_p3_exc:
                    from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                    # Written below: the traceback of a failed write shows the handled error.
                    _sg_refusal = _fail_closed_outcome(_sg_p3_exc)
                if _sg_refusal is not None:
                    self._write_accounting_block(_sg_refusal)
                    return
            else:
                _sg_admit_model = _sg_guard_model
                _sg_anchor_body = body

            if _ci_record is not None:
                _ci_record(
                    body if (_is_guard_replay and not _ci_was_replay) else None,
                    _logged_model,
                )

            if not is_model_request:
                is_streaming = _url_is_streaming  # As for each other resource request.

        if sent_input_tokens == 0:
            sent_input_tokens = input_tokens

        # ── Circuit breaker check ──────────────────────────────────────────
        # Fast-fail immediately if the target provider's circuit is OPEN.
        if should_log and is_model_request:
            _cb_provider = _custom_state or provider_from_url(target_url)
            _cb_registry = get_circuit_breaker_registry()
            # With an owner, the end of the request frees the test of a half-open
            # circuit, also when the proxy refuses the request or the client leaves.
            owner = object()
            allowed = _cb_registry.allow_request(_cb_provider, probe_owner=owner)
            if allowed:
                self._circuit_probe = (_cb_registry, _cb_provider, owner)
            else:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "tokenpak: circuit breaker OPEN for %s — fast-failing request",
                    _cb_provider,
                )
                err = json.dumps(
                    {
                        "error": {
                            "type": "circuit_breaker_open",
                            "message": (
                                f"Provider '{_cb_provider}' is currently unavailable. "
                                "The circuit breaker is open due to recent failures. "
                                "Request will be retried automatically after a brief cooldown."
                            ),
                            "provider": _cb_provider,
                            "hint": "Check GET /circuit-breakers for current state.",
                        }
                    }
                ).encode()
                err = _note_used_approval(err, _sg_approval_used)
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                if not _sg_approval_used:
                    self.send_header("Retry-After", "30")
                self.end_headers()
                self.wfile.write(err)
                return
        else:
            _cb_provider = None
            _cb_registry = None

        # ── Rate-limit circuit breaker check ──────────────────────────────
        # Fast-fail with 503 if the provider's rate-limit circuit is open
        # (too many 429s in the rolling window). Codex requests have the limits
        # of a ChatGPT plan, not those of the API keys that this circuit counts.
        if (
            should_log
            and is_model_request
            and _cb_provider
            and not _retry_policy.client_handles_rate_limits
        ):
            if get_rate_limit_registry().is_open(_cb_provider):
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "tokenpak: rate-limit circuit open for %s — returning 503",
                    _cb_provider,
                )
                err = json.dumps(
                    {
                        "error": {
                            "type": "rate_limit_circuit_open",
                            "message": (
                                f"Provider '{_cb_provider}' is rate-limiting requests. "
                                "The rate-limit circuit is open due to repeated 429 responses. "
                                "Request blocked to prevent further upstream hammering."
                            ),
                            "provider": _cb_provider,
                            "hint": "Check GET /circuit-breakers for current state.",
                        }
                    }
                ).encode()
                err = _note_used_approval(err, _sg_approval_used)
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                if not _sg_approval_used:
                    self.send_header("Retry-After", "30")
                self.end_headers()
                self.wfile.write(err)
                return

        # The steps above can compress the request or add a cache marker.
        self._declare_length(body, _sg_client_body)

        # Validate credentials for intercepted provider requests
        # Client-supplied key takes precedence over any environment-level key.
        if should_log and is_model_request:
            # --- Request schema validation (strict/warn/off) ---
            if body:
                try:
                    from tokenpak.core.validation.request_validator import (
                        get_request_validator,
                    )

                    _rv = get_request_validator()
                    if _rv.mode != "off":
                        try:
                            _route_for_validation = ps.router.route(
                                target_url, dict(self.headers), body
                            )
                            _provider = _route_for_validation.provider
                        except Exception:
                            _provider = "unknown"
                        _val_result = _rv.validate_bytes(body, target_url, _provider)
                        if not _val_result.valid and _rv.mode == "strict":
                            _err_payload = _val_result.to_error_response()
                            _err_body = json.dumps(_err_payload).encode()
                            _err_body = _note_used_approval(_err_body, _sg_approval_used)
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(_err_body)))
                            self.end_headers()
                            self.wfile.write(_err_body)
                            return
                except Exception:
                    pass  # validation errors must never break the proxy

        # Build forwarding headers (client-supplied auth forwarded unchanged).
        # For Anthropic routes, honor Claude Code / OAuth forward_all and permit
        # anthropic-* / x-claude-code-* prefixes on allowlist routes, logging any
        # dropped header names (never values).
        incoming_headers = dict(self.headers)
        client_has_auth = any(name.lower() in CREDENTIAL_HEADERS for name in incoming_headers)
        if provider_from_url(target_url) == "anthropic":
            _route = _classify_route(self.path, self.headers)
            _allowlist = (
                CLAUDE_CODE_HEADER_ALLOWLIST if _route == "claude-code" else LEGACY_HEADER_ALLOWLIST
            )
            fwd_headers = filter_anthropic_headers(
                self.headers,
                route=_route,
                client_has_auth=client_has_auth,
                allowlist=_allowlist,
            )
        else:
            fwd_headers = forward_headers(
                self.headers,
                _route,
                client_has_auth=client_has_auth,
            )
        # Space around a value is not a part of it, and the HTTP client refuses it.
        fwd_headers = {name: value.strip(" \t") for name, value in fwd_headers.items()}
        # Keep decoded JSON bytes in ``body`` for durable guard admission,
        # before_send observation, ledger hashing, and cache-marker counting,
        # while sending exact raw encoded bytes in ``_wire_body`` when no
        # permitted body edit occurred. A hold keeps the decoded JSON, so an
        # approved request leaves without the encoding.
        _wire_body = body
        _restored_raw_encoding = False
        if (
            (
                _is_byte_preserved
                or (
                    _sdk_policy.tool_ordering is False
                    and _sdk_policy.cache_markers is False
                    and not _body_mutated_by_transform
                    and not _directive_stripped
                )
            )
            and _decoded_request_encoding
            and _raw_encoded_body is not None
            and _raw_content_encoding
            and body == _original_body
            and _body_before_scrub == _original_body
        ):
            _wire_body = _raw_encoded_body
            fwd_headers["Content-Encoding"] = _raw_content_encoding.strip(" \t")
            _restored_raw_encoding = True
        if _decoded_request_encoding and not _restored_raw_encoding:
            for header_name in tuple(fwd_headers):
                if header_name.lower() in {"content-encoding", "content-md5"}:
                    fwd_headers.pop(header_name, None)
        fwd_headers["Host"] = parsed.netloc
        if _wire_body is not None:
            fwd_headers["Content-Length"] = str(len(_wire_body))

        # ── I5 header-allowlist: strip the proxy auth Bearer ──────────
        # An Authorization header can carry OUR proxy token, not an upstream
        # provider credential. It must not leak upstream, whoever sent it and
        # in whichever line. Subsequent injection paths (creds_router, codex
        # OAuth) may set their own Authorization; those are upstream
        # credentials and remain, like the client's own provider credential.
        for _name, _value in tuple(fwd_headers.items()):
            if _name.lower() == "authorization" and _is_proxy_credential(_value):
                _strip_proxy_auth_for_upstream(fwd_headers, _value)
        if any(
            _rn.lower() == "authorization" and _is_proxy_credential(_rv)
            for _rn, _rv in self.headers.items()
        ):
            for _fn in [k for k in fwd_headers if k.lower() == "authorization"]:
                fwd_headers.pop(_fn, None)

        # A custom route owns its configured credential source. Resolve only
        # the env-var value for this request and never fall through to the
        # generic credential router, which could select an unrelated provider
        # secret. Client-supplied upstream credentials remain authoritative.
        _custom_provider = None
        try:
            _credential_route = ps.router.route(target_url, dict(self.headers), body)
            _usage_parser_provider = _named_provider or _credential_route.provider or "unknown"
            _custom_provider = ps._custom_provider_credentials.get(_credential_route.provider)
        except Exception:
            _custom_provider = None
        _is_custom_route = _custom_provider is not None
        if _custom_provider is None:
            drop_google_key(fwd_headers, target_url)
        # Any web page can send a request to this port. It gets no credential of the user.
        _from_web_page = _is_from_web_page(self.headers)
        _custom_injected = not _from_web_page and _inject_custom_provider_credential(
            fwd_headers,
            target_url,
            _custom_provider,
        )

        # ── Router-based credential injection (feature-flagged) ──────
        # When TOKENPAK_CREDS_ROUTER_ENABLED=1, select a credential via
        # the creds router and inject it. On any failure this is a
        # no-op; the legacy Codex-auth path below then runs unchanged.
        # Upstream credentials leave the proxy only over HTTPS (TPK-001): a
        # plain-HTTP target never receives a router-selected credential.
        _target_is_https = parsed.scheme.lower() == "https"
        _router_injected = False
        if _router_may_select and not _is_custom_route and _target_is_https and not _from_web_page:
            try:
                _prov_kw = (
                    {"provenance_callback": self._guard_accounting.record_credential_kind}
                    if self._guard_accounting.config.accounting_basis == "provider_tokens"
                    else {}
                )
                _router_headers = {
                    name: value
                    for name, value in _merge_repeated_header_items(self.headers)
                    if not (name.lower() == "authorization" and _is_proxy_credential(value))
                }
                drop_google_key(_router_headers, target_url)  # As for the plan.
                # A replay has the headers of the held request again. Only when they
                # select in another way than the approval is there a second lookup.
                if _pre_router_resolved and (
                    not _is_guard_replay
                    or _creds_injection_mod._selection(_router_headers)
                    == _creds_injection_mod._selection(_effective_plan_headers)
                ):
                    if _pre_resolved_router_cred is not None:
                        _router_injected = _creds_injection_mod._apply_resolved(
                            fwd_headers,
                            _pre_resolved_router_cred,
                            **_prov_kw,
                        )
                else:
                    _router_injected = _creds_router_inject(
                        fwd_headers,
                        target_url,
                        _router_headers,
                        **_prov_kw,
                    )
            except Exception:
                _router_injected = False  # fail-open

        auth_err = None
        if should_log and is_model_request and not (_custom_injected or _router_injected):
            auth_err = validate_auth(
                _fitting_headers(
                    self.headers, target_url, _custom_provider, google_gateway=_google_gateway
                )
            )[1]
        if auth_err:
            # The request has no usable credential. A custom provider without a
            # configured key, such as a local model, needs none.
            _key_name = _custom_provider.api_key_env if _custom_provider is not None else None
            if (
                _key_name != ""
                or _from_web_page
                or _has_upstream_credential(fwd_headers, target_url)
            ):
                if _from_web_page:
                    auth_err += " A request from a browser gets no configured key."
                elif _key_name and not _custom_provider.has_api_key:
                    auth_err += f" The key {_key_name} of this provider is not set or not valid."
                self._refuse_sign_in(auth_err, _sg_approval_used)
                return

        # ── Codex OAuth credential injection (legacy default path) ───
        # Legacy compatibility: inject Codex OAuth only when the client did
        # not already supply credentials. Native Codex owns and forwards its
        # authenticated session; TokenPak must not replace or persist it.
        # The target must be an HTTPS URL whose parsed host is chatgpt.com,
        # openai.com or one of their subdomains (TPK-001), so a URL that only
        # names those hosts in its path never receives the Codex token.
        _upstream_provider = provider_from_url(target_url)
        _codex_target = _is_codex_credential_target(target_url)
        _client_supplied_upstream_auth = _has_upstream_credential(
            fwd_headers, target_url, ignore_placeholders=True
        )
        _codex_injected = False
        if (
            not _is_custom_route
            and (_named is None or _named.subscription)
            and not _router_injected
            and not _from_web_page
            and not _client_supplied_upstream_auth
            and _codex_target
            and _upstream_provider == "openai"
            and (
                "/v1/responses" in target_url
                or "codex" in target_url.lower()
                or "codex" in model.lower()
                or fwd_headers.get("openai-beta", "") == "responses=experimental"
            )
        ):
            try:
                if _pre_codex_resolved:
                    _codex_token, _codex_account = _pre_resolved_codex_cred or ("", "")
                elif _body_mutated_by_transform and not _is_guard_replay:
                    # Never re-resolve into an OAuth subscription after mutating the body.
                    _codex_token, _codex_account = "", ""
                else:
                    _codex_token, _codex_account = _load_codex_credentials()
                if _codex_token:
                    for _ak in [
                        k for k in fwd_headers if k.lower() in ("authorization", "x-api-key")
                    ]:
                        fwd_headers.pop(_ak, None)
                    fwd_headers["Authorization"] = f"Bearer {_codex_token}"
                    _codex_injected = True
                    if _codex_account:
                        fwd_headers["chatgpt-account-id"] = _codex_account
                    fwd_headers.setdefault("OpenAI-Beta", "responses=experimental")
                    fwd_headers.setdefault("originator", "codex_cli_rs")
            except Exception:
                pass  # fail-open: codex credential loading must not break requests

        # Derive final read-only connection classification after proxy-side
        # credential resolution (retaining only the classification enum, never
        # any credential value).
        if _codex_injected:
            _final_connection_class = "subscription"
        elif _custom_injected:
            _final_connection_class = "api"
        elif _router_injected:
            _final_connection_class = classify_connection_class(fwd_headers, target_url)
        else:
            _final_connection_class = _route_plan.credential_class

        # The router injected the credential — still set the Codex-specific
        # beta/originator headers so ChatGPT backend routes the request.
        if (
            _router_injected
            and _codex_target
            and _upstream_provider == "openai"
            and (
                "/v1/responses" in target_url
                or "codex" in target_url.lower()
                or "codex" in model.lower()
            )
        ):
            fwd_headers.setdefault("OpenAI-Beta", "responses=experimental")
            fwd_headers.setdefault("originator", "codex_cli_rs")

        # Tracks whether response headers have been committed to the client.
        # When True, the global except handler must NOT call send_response()
        # again — doing so produces garbage bytes after the HTTP response
        # already started (e.g. `HTTP/1.0 200\n...SSE...HTTP/1.0 502\n...`),
        # which the CLI's SSE reader surfaces as "Unterminated string".
        _client_headers_sent = False

        # ── Per-session upstream client key ──────────────────────────────
        # The connection pool keeps upstream connections per session, so the
        # next turn reuses one instead of making a new TLS handshake. Requests
        # that run at the same time never share a connection.
        _session_key = _upstream_session_key(self.headers)
        # A provider can end an idle connection at the moment a request is sent
        # on it. The pool drops a connection whose end has arrived or that was
        # idle for too long. What remains is a short race, and nothing proves
        # that the provider did not read the request. The client then gets a
        # 502, and no second send. A request with one send, such as one that the
        # user approved, gets a new connection, and so does one with a spend
        # reservation. A retry gets a new connection too, because the other idle
        # connections can be dead.
        _new_connection = _retry_policy.sends_once or self._guard_accounting.store is not None

        # ── Outbound concurrency gate ────────────────────────────────────
        # Bounded semaphore per (provider, session). When a session has
        # TOKENPAK_UPSTREAM_CONCURRENCY requests in flight, its next request
        # waits here for up to TOKENPAK_UPSTREAM_ACQUIRE_TIMEOUT seconds,
        # then gets a 503.
        _sem_provider = _custom_state or _upstream_provider
        if (
            should_log
            and _is_guarded
            and body
            and (self._guard_accounting.store is not None or _sg_custom_evaluate is not None)
        ):
            try:
                _admission_block = self._guard_accounting.admit(
                    body,
                    _sg_admit_model,
                    _req_id,
                    self.headers,
                    precomputed_estimate=(
                        _sg_outcome_decision.risk
                        if _sg_outcome_decision is not None
                        and getattr(_sg_outcome_decision, "risk", None) is not None
                        else None
                    ),
                    precomputed_decision=_sg_outcome_decision,
                )
            except Exception as exc:
                from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                _admission_block = _fail_closed_outcome(exc)
            if _admission_block is not None:
                _admission_block.response_body = _note_used_approval(
                    _admission_block.response_body or b"{}", _sg_approval_used
                )
                if _sg_approval_used:
                    _admission_block.retry_after_seconds = None
                self._write_accounting_block(_admission_block)
                return

        _own_seconds = ps.local_work.stop(self)  # The wait for a free slot is not our work.
        _upstream_sem = _get_upstream_semaphore(_sem_provider, _session_key)
        _sem_acquired = False
        if _upstream_sem.acquire(timeout=_UPSTREAM_ACQUIRE_TIMEOUT):
            _sem_acquired = True
            _upstream_inflight_delta(_sem_provider, +1, _session_key)
        else:
            # Saturated — fail fast rather than piling on upstream
            err_body = json.dumps(
                {
                    "error": {
                        "type": "upstream_concurrency_exhausted",
                        "message": (
                            f"Too many concurrent requests to '{_sem_provider}' "
                            f"(>{_UPSTREAM_CONCURRENCY} in flight). Retry shortly."
                        ),
                        "hint": (
                            "Raise TOKENPAK_UPSTREAM_CONCURRENCY or run fewer "
                            "requests at the same time in this session."
                        ),
                    }
                }
            ).encode()
            err_body = _note_used_approval(err_body, _sg_approval_used)
            self._release_request_holds()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_body)))
            if not _sg_approval_used:
                self.send_header("Retry-After", "5")
            self.end_headers()
            self.wfile.write(err_body)
            return

        def settle_batch(answer: httpx.Response | None) -> None:
            """End the holds of a batch once its status is known, before the client gets it.

            So the limits do not depend on the client or on the rest of the answer.
            """
            accounting = self._guard_accounting
            if not _is_batch or not body or answer is None or accounting.batch_settled:
                return
            if _retry_policy.status_outcome_unknown(answer.status_code):
                return
            accounting.batch_settled = True
            if answer.status_code >= 300:
                accounting.release_refused()
            elif _creates_batch and should_log:
                self._record_batch(
                    body,
                    _sg_admit_model,
                    target_url,
                    _usage_parser_provider,
                    admitted=getattr(_sg_outcome_decision, "risk", None),
                    status=answer.status_code,
                    started_at=t0,
                )

        _slot_at = time.perf_counter()
        _last_upstream_attempt = 0
        _send = Send()
        # What a write of a finished answer raised, because the client is gone.
        _client_left: OSError | None = None
        try:
            if _reroute_spared and _reroute_handoff is not None and not _is_guard_replay:
                from tokenpak.proxy.reroute import _record_subagent

                _record_subagent(_reroute_handoff[0], _reroute_spared, paused=False)
            if (
                _reroute_handoff is not None
                and _reroute_handoff[1].write_handoff_pak
                and not _is_guard_replay
            ):
                # Advice, or a skipped pause. Nothing refuses the request any more.
                self._save_reroute_handoff(*_reroute_handoff, _dlp_scanned)
            pool = self._ps._connection_pool
            _cb_success = False  # track whether request succeeded for circuit breaker
            _final_upstream_status: int | None = None
            resp_body = b""
            _event_transform_applied = False

            output_tokens = 0
            provider_usage_object: Mapping[str, object] | None = None
            _guard_response_complete = not is_streaming

            # Facts-only in-flight registration: started_at reuses the
            # existing t0 anchor; ttfb/stream-duration/live output-tokens
            # are filled in below as the request actually progresses. Gated
            # the same as every other telemetry side effect in this handler.
            _ttfb_ms: int | None = None
            _stream_duration_ms: int | None = None
            _inflight_tracker = None
            if should_log and _is_guarded:
                from .inflight_registry import register as _inflight_register

                _inflight_register(
                    _req_id, model=model, started_at=t0, admission_ticket=_sg_admission_ticket
                )

                # Durable write-ahead ledger entry — written BEFORE the
                # upstream call below is dispatched, so a proxy crash between
                # this line and the completion/failure calls further down
                # leaves a detectable orphaned "in_flight" row for the next
                # process's startup recovery pass (ProxyServer.start()).
                _tip_plan_begun = True
                _execution_ledger_begin_plan(
                    _tip_plan_id,
                    request_id=_req_id,
                    request_hash=_execution_ledger_hash_request(body),
                    target_url=target_url,
                    stream_started=False,
                )

            _sent_markers = (
                _client_markers
                if _client_markers is not None and body == _sg_client_body
                else cache_markers(body)
            )

            # The answer can take minutes, and the parsed body is larger than the body.
            _rr_payload = _rr_pre_json = _reroute_handoff = None
            _dlp_scanned = ("", None)
            shared_json.forget()

            if is_streaming:
                # ── Streaming (SSE) path ──────────────────────────────────
                # Use pool.stream() so the connection is kept alive after SSE ends.
                # Retry a send that the provider did not get or that it refused
                # BEFORE any bytes are written to the client — once the SSE
                # stream has started flowing to the CLI it's no longer safe to
                # retry (would cause `Unterminated string` JSON parse errors in
                # the client's SSE reader).
                sse_buffer = b""
                # Error responses and empty streams have no SSE telemetry copy.
                # Keep their ordinary request accounting reachable as well.
                sse_observation_buffer = b""
                sse_content_encoding = ""
                _stream_wrote_to_client = False
                _raw_spool_started = False
                for _ustream_attempt in range(_retry_policy.max_attempts):
                    _stream_retry = False
                    _stream_request_started = False
                    _stream_response: httpx.Response | None = None
                    _send = Send()
                    try:
                        _acct_headers = fwd_headers
                        if _restored_raw_encoding:
                            _acct_headers = {
                                k: v
                                for k, v in fwd_headers.items()
                                if k.lower() not in ("content-encoding", "content-md5")
                            }
                            if body is not None:
                                _acct_headers["Content-Length"] = str(len(body))
                        self._guard_accounting.before_send(
                            body=body, url=target_url, headers=_acct_headers
                        )
                        _stream_request_started = True
                        if _last_upstream_attempt == 0:
                            _own_seconds += time.perf_counter() - _slot_at
                        _last_upstream_attempt = _ustream_attempt + 1
                        with pool.stream(
                            method,
                            target_url,
                            content=_wire_body,
                            headers=fwd_headers,
                            session_key=_session_key,
                            new_connection=_new_connection,
                            send=_send,
                        ) as resp:
                            _stream_response = resp
                            _final_upstream_status = resp.status_code
                            _retry_decision = _retry_policy.retry_for_response(
                                resp.status_code,
                                resp.headers,
                                _ustream_attempt,
                                stream_started=_stream_wrote_to_client,
                            )
                            if not _retry_decision.should_retry:
                                settle_batch(resp)
                            if _retry_decision.should_retry:
                                # Drain body to release the pooled connection, then retry.
                                # The provider refused, also when this body breaks off.
                                _stream_retry = True
                                for _ in resp.iter_bytes(chunk_size=4096):
                                    pass
                            elif resp.status_code >= 400:
                                _err_headers = resp.headers
                                try:
                                    _raw_err = b"".join(resp.iter_bytes(chunk_size=4096))
                                except httpx.HTTPError as _body_exc:
                                    _refusal = _refusal_before(resp)
                                    if _refusal is None:
                                        raise
                                    _send.handled_error = _body_exc
                                    _raw_err, _err_headers = _refusal.content, _refusal.headers
                                _preserve_rate_limit = _retry_policy.preserve_rate_limit_response(
                                    resp.status_code
                                )
                                _new_err_body = (
                                    None
                                    if _preserve_rate_limit
                                    else replacement_for_error(
                                        resp.status_code, _raw_err, provider_from_url(target_url)
                                    )
                                )
                                if _new_err_body and _retry_policy.status_outcome_unknown(
                                    resp.status_code
                                ):
                                    _new_err_body = _with_charge_note(_new_err_body)
                                _event_transform_applied = _new_err_body is not None
                                _stream_wrote_to_client = True
                                _client_headers_sent = True
                                # Record 429s in the rate-limit circuit breaker
                                # BEFORE any response bytes reach the client —
                                # see the matching comment in the non-streaming
                                # branch above for why (TOCTOU with the client's
                                # next request racing this call).
                                if (
                                    should_log
                                    and is_model_request
                                    and resp.status_code == 429
                                    and _cb_provider
                                    and not _preserve_rate_limit
                                ):
                                    _record_upstream_limit(_cb_provider, body, self.headers)
                                self.send_response(resp.status_code)
                                self._send_provider_headers(
                                    _err_headers, new_body=_new_err_body is not None
                                )
                                _err_body = _raw_err if _new_err_body is None else _new_err_body
                                self.send_header("Content-Length", str(len(_err_body)))
                                for _name, _text in _guard_warning.items():
                                    self.send_header(_name, _text)
                                self.end_headers()
                                self.wfile.write(_err_body)
                            else:
                                _raw_content_length: str | None = None
                                _raw_chunked = False
                                _spooled_raw_body: bytearray | None = None
                                if not _stream_is_sse and resp.status_code not in (204, 304):
                                    _cl_vals = [
                                        v.strip()
                                        for v in resp.headers.get_list("content-length")
                                        if v.strip()
                                    ]
                                    # _provider_response_headers(..., decoded=False) preserves
                                    # Content-Encoding unchanged and the loop forwards exact wire
                                    # bytes via resp.iter_raw(), so a single ASCII numeric
                                    # Content-Length (without Transfer-Encoding) matches the wire
                                    # byte count for both uncompressed and compressed downloads.
                                    if (
                                        not resp.headers.get("transfer-encoding")
                                        and len(_cl_vals) == 1
                                        and _cl_vals[0].isascii()
                                        and _cl_vals[0].isdigit()
                                    ):
                                        _raw_content_length = _cl_vals[0]
                                    elif getattr(self, "request_version", "") == "HTTP/1.1":
                                        _raw_chunked = True
                                        self.protocol_version = "HTTP/1.1"
                                        self.close_connection = True
                                    elif not is_model_request:
                                        # HTTP/1.0 cannot use Transfer-Encoding: chunked, and an
                                        # EOF-delimited 200 response silently masks mid-stream
                                        # truncation of chunked upstream downloads. Spool raw
                                        # non-model downloads before committing headers so
                                        # chunked interruption yields 502 (without hidden retries)
                                        # and clean completion sends an exact Content-Length.
                                        _raw_spool_started = True
                                        _spooled_raw_body = bytearray()
                                        for _sp_chunk in resp.iter_raw():
                                            if not _sp_chunk:
                                                continue
                                            if (
                                                len(_spooled_raw_body) + len(_sp_chunk)
                                                > _RAW_HTTP10_SPOOL_LIMIT
                                            ):
                                                _stream_wrote_to_client = True
                                                _client_headers_sent = True
                                                self._send_policy_refusal(
                                                    502,
                                                    "raw_stream_requires_http11",
                                                    "Upstream raw download has no Content-Length "
                                                    "and exceeds the HTTP/1.0 spool limit. "
                                                    "Retry with HTTP/1.1 for chunked streaming.",
                                                )
                                                return
                                            _spooled_raw_body.extend(_sp_chunk)
                                        _raw_content_length = str(len(_spooled_raw_body))
                                _stream_wrote_to_client = True
                                _client_headers_sent = True
                                self.send_response(resp.status_code)
                                has_content_type = False
                                has_cache_control = False
                                for h_key, h_val in self._provider_response_headers(
                                    resp.headers, decoded=False
                                ):
                                    if h_key == "content-type":
                                        has_content_type = True
                                    if h_key == "cache-control":
                                        has_cache_control = True
                                    self.send_header(h_key, h_val)
                                # SSE-required headers: enforce only for SSE streams (never
                                # fabricate text/event-stream on raw file/JSONL downloads).
                                if _stream_is_sse:
                                    if not has_content_type:
                                        self.send_header("Content-Type", "text/event-stream")
                                    if not has_cache_control:
                                        self.send_header("Cache-Control", "no-cache")
                                else:
                                    if _raw_content_length is not None:
                                        self.send_header("Content-Length", _raw_content_length)
                                    elif _raw_chunked:
                                        self.send_header("Transfer-Encoding", "chunked")
                                        self.send_header("Connection", "close")
                                if _is_token_count_path and 200 <= resp.status_code < 300:
                                    self._send_token_count_source_headers(resp.headers)
                                # Always disable nginx buffering for streaming
                                self.send_header("X-Accel-Buffering", "no")
                                for _name, _text in {
                                    **_reroute_response_headers,
                                    **_guard_warning,
                                }.items():
                                    self.send_header(_name, _text)
                                self.end_headers()

                                sse_content_encoding = resp.headers.get("content-encoding", "")
                                _stream_first_byte_time: float | None = None
                                if _spooled_raw_body is not None:
                                    _stream_first_byte_time = time.time()
                                    _ttfb_ms = int((_stream_first_byte_time - t0) * 1000)
                                    try:
                                        if _spooled_raw_body:
                                            self.wfile.write(memoryview(_spooled_raw_body))
                                            self.wfile.flush()
                                        _guard_response_complete = True
                                    except _CLIENT_GONE:
                                        pass
                                else:
                                    if should_log and is_model_request and not sse_content_encoding:
                                        from .streaming import IncrementalUsageTracker

                                        # Incremental (mid-stream) parsing only covers
                                        # cleartext SSE — see IncrementalUsageTracker's
                                        # docstring for why a gzip-encoded stream can't
                                        # be tracked chunk-by-chunk. The persisted,
                                        # end-of-stream count below is unaffected.
                                        _inflight_tracker = IncrementalUsageTracker()
                                    for chunk in resp.iter_raw():
                                        if not chunk:
                                            continue
                                        if _stream_first_byte_time is None:
                                            _stream_first_byte_time = time.time()
                                            _ttfb_ms = int((_stream_first_byte_time - t0) * 1000)
                                            if should_log and is_model_request:
                                                from .inflight_registry import (
                                                    mark_ttfb as _inflight_ttfb,
                                                )

                                                _inflight_ttfb(_req_id)
                                        # The provider made this part, also when the
                                        # client is gone and does not read it.
                                        if should_log and is_model_request:
                                            sse_buffer += chunk
                                        try:
                                            if _raw_chunked:
                                                # Defensive guard: never emit a premature
                                                # 0-length terminator frame mid-stream.
                                                if not chunk:
                                                    continue
                                                self.wfile.write(
                                                    f"{len(chunk):x}\r\n".encode("ascii")
                                                    + chunk
                                                    + b"\r\n"
                                                )
                                            else:
                                                self.wfile.write(chunk)
                                            self.wfile.flush()
                                        except _CLIENT_GONE:
                                            break
                                        if should_log and is_model_request:
                                            if _inflight_tracker is not None:
                                                _live_output_tokens = _inflight_tracker.feed(chunk)
                                                from .inflight_registry import (
                                                    update_output_tokens as _inflight_update,
                                                )

                                                _inflight_update(_req_id, _live_output_tokens)
                                    else:
                                        _chunk_done = True
                                        if _raw_chunked:
                                            try:
                                                self.wfile.write(b"0\r\n\r\n")
                                                self.wfile.flush()
                                            except _CLIENT_GONE:
                                                _chunk_done = False
                                        _guard_response_complete = _chunk_done
                                if _stream_first_byte_time is not None:
                                    _stream_duration_ms = int(
                                        (time.time() - _stream_first_byte_time) * 1000
                                    )
                    except Exception as _stream_exc:
                        _send.answer = _stream_response
                        self._guard_accounting.send_failed(_stream_exc, _send.answer)
                        _stream_failure_traced = (
                            trace is not None
                            and _stream_request_started
                            and isinstance(_stream_exc, httpx.HTTPError)
                        )
                        if _stream_failure_traced and trace is not None:
                            if _stream_response is None:
                                _failure_phase = "before_response_headers"
                            elif _stream_response.num_bytes_downloaded:
                                # Counts raw body bytes even when iter_bytes buffers
                                # a short chunk while draining an error response.
                                _failure_phase = "after_body_chunk"
                            else:
                                _failure_phase = "before_first_body_chunk"
                            trace.stages.append(
                                StageTrace(
                                    name="upstream_stream_failure",
                                    details={
                                        "attempt": _ustream_attempt + 1,
                                        "phase": _failure_phase,
                                    },
                                )
                            )
                        # Once we've committed to writing to the client, can't retry —
                        # the CLI's SSE parser would see a truncated-then-restarted stream.
                        # The client has the refusal. Only closing the connection failed.
                        _refusal_sent = (
                            _stream_wrote_to_client
                            and isinstance(_stream_exc, httpx.CloseError)
                            and _refusal_before(_send.answer) is not None
                        )
                        if not isinstance(_stream_exc, _retry_policy.retryable_exceptions):
                            _stream_retry = False
                        elif not _stream_retry:
                            _retry_decision = _retry_policy.retry_for_exception(
                                _stream_exc,
                                _ustream_attempt,
                                stream_started=_stream_wrote_to_client or _raw_spool_started,
                                answer=_send.answer,
                            )
                            _stream_retry = _retry_decision.should_retry
                        _new_connection = True
                        if not _stream_retry and not _refusal_sent:
                            if _stream_failure_traced and trace is not None:
                                trace.model = model
                                trace.duration_ms = (time.time() - t0) * 1000
                                trace.status = "error"
                                ps.trace_storage.store(trace)
                            raise

                    if _stream_retry:
                        time.sleep(_retry_decision.delay_seconds)
                        continue
                    break

                if should_log and is_model_request and sse_buffer:
                    # Forwarding stays raw so entity bytes and Content-Encoding
                    # remain paired. Decode only this isolated telemetry copy.
                    sse_observation_buffer = sse_buffer
                    if sse_content_encoding:
                        sse_observation_buffer = decode_received(sse_buffer, sse_content_encoding)
                    sse_usage = extract_sse_tokens(sse_observation_buffer)
                    provider_usage_object = _extract_sse_usage(sse_observation_buffer)
                    _guard_response_complete = (
                        _guard_response_complete
                        and self._guard_accounting.stream_completed(sse_observation_buffer)
                    )
                    # stop_reason from message_delta (read-only on the buffered
                    # copy - forwarded stream bytes already went out unmodified).
                    stop_reason = _extract_sse_stop_reason(sse_observation_buffer)
                    output_tokens = sse_usage.get("output_tokens", 0)
                    cache_read_tokens = sse_usage.get("cache_read_input_tokens", 0)
                    cache_creation_tokens = sse_usage.get("cache_creation_input_tokens", 0)
                    # Per-TTL prompt-cache attribution (additive telemetry).
                    cache_creation_1h_tokens = sse_usage.get(
                        "cache_creation_ephemeral_1h_input_tokens", 0
                    )
                    cache_creation_5m_tokens = sse_usage.get(
                        "cache_creation_ephemeral_5m_input_tokens", 0
                    )
            else:
                # ── Non-streaming path ────────────────────────────────────
                # Retry a send that the provider did not get or that it refused.
                # After any other failure the provider can have processed the
                # request, so the client gets the error (see UpstreamRetryPolicy).
                resp = None
                for _ustream_attempt in range(_retry_policy.max_attempts):
                    _send = Send()
                    try:
                        _acct_headers = fwd_headers
                        if _restored_raw_encoding:
                            _acct_headers = {
                                k: v
                                for k, v in fwd_headers.items()
                                if k.lower() not in ("content-encoding", "content-md5")
                            }
                            if body is not None:
                                _acct_headers["Content-Length"] = str(len(body))
                        self._guard_accounting.before_send(
                            body=body, url=target_url, headers=_acct_headers
                        )
                        if _last_upstream_attempt == 0:
                            _own_seconds += time.perf_counter() - _slot_at
                        _last_upstream_attempt = _ustream_attempt + 1
                        resp = pool.request(
                            method,
                            target_url,
                            content=_wire_body,
                            headers=fwd_headers,
                            session_key=_session_key,
                            new_connection=_new_connection,
                            send=_send,
                        )
                        _retry_decision = _retry_policy.retry_for_response(
                            resp.status_code,
                            resp.headers,
                            _ustream_attempt,
                            stream_started=False,
                        )
                        if _retry_decision.should_retry:
                            try:
                                resp.close()
                            except Exception:
                                pass
                            time.sleep(_retry_decision.delay_seconds)
                            continue
                        settle_batch(resp)
                        if response_has_truncated_json(
                            resp.status_code,
                            resp.headers,
                            resp.content,
                        ):
                            _retry_decision = _retry_policy.retry_for_truncated_json(
                                _ustream_attempt,
                                stream_started=False,
                            )
                            if _retry_decision.should_retry:
                                try:
                                    resp.close()
                                except Exception:
                                    pass
                                time.sleep(_retry_decision.delay_seconds)
                                continue
                            raise UpstreamTruncatedJSONError(
                                "Upstream returned truncated JSON before response bytes were sent"
                            )
                        break
                    except _retry_policy.retryable_exceptions as _nonstream_exc:
                        self._guard_accounting.send_failed(_nonstream_exc, _send.answer)
                        _retry_decision = _retry_policy.retry_for_exception(
                            _nonstream_exc,
                            _ustream_attempt,
                            stream_started=False,
                            answer=_send.answer,
                        )
                        if not _retry_decision.should_retry:
                            settle_batch(_send.answer)
                            resp = _refusal_before(_send.answer)
                            if resp is None:
                                raise
                            break
                        _new_connection = True
                        time.sleep(_retry_decision.delay_seconds)
                        continue
                assert resp is not None
                _final_upstream_status = resp.status_code

                _preserve_rate_limit = _retry_policy.preserve_rate_limit_response(resp.status_code)

                # Record 429s in the rate-limit circuit breaker BEFORE any
                # response bytes reach the client. Recording this after the
                # write (as the cost/logging block used to) raced the client:
                # a fast client could dispatch its next request — and observe
                # the breaker still closed — before this call landed. See the
                # matching comment in the streaming branch below.
                if (
                    should_log
                    and is_model_request
                    and resp.status_code == 429
                    and _cb_provider
                    and not _preserve_rate_limit
                ):
                    _record_upstream_limit(_cb_provider, body, self.headers)

                resp_body = resp.content
                _is_upstream_error = resp.status_code >= 400
                _new_err_body = None
                if _is_upstream_error and not _preserve_rate_limit:
                    _new_err_body = replacement_for_error(
                        resp.status_code, resp_body, provider_from_url(target_url)
                    )
                    if _new_err_body and _retry_policy.status_outcome_unknown(resp.status_code):
                        _new_err_body = _with_charge_note(_new_err_body)
                if _new_err_body is not None:
                    resp_body = _new_err_body
                    _event_transform_applied = True

                _client_headers_sent = True
                self.send_response(resp.status_code)
                self._send_provider_headers(resp.headers, new_body=_new_err_body is not None)
                # Debug header: stable prefix hash for cache determinism verification.
                # Emitted for all messages requests (not just intercepted hosts)
                # so integration tests and local stubs can verify determinism.
                if is_model_request:
                    _ph = _compute_stable_prefix_hash(body)
                    if _ph:
                        self.send_header("X-Tokenpak-Cache-Prefix-Hash", _ph)
                if _is_token_count_path and 200 <= resp.status_code < 300:
                    self._send_token_count_source_headers(resp.headers)
                for _name, _text in {**_reroute_response_headers, **_guard_warning}.items():
                    self.send_header(_name, _text)
                try:
                    self.end_headers()
                except OSError as _write_exc:
                    _client_left = _write_exc

                # Optional, default-off client-return decoration: a SEPARATE
                # copy for the client write only. resp_body itself is never
                # reassigned here, so every accounting/metrics read below
                # continues to observe the original, undecorated bytes.
                client_resp_body = resp_body
                if (
                    is_model_request
                    and not is_streaming
                    and not _is_upstream_error
                    and not _is_byte_preserved
                    and _client_left is None
                ):
                    try:
                        from tokenpak.proxy.request_pipeline import (
                            _resolve_session_id as _rsi_inject,
                        )
                        from tokenpak.proxy.session_forecast_injection import (
                            maybe_decorate_response,
                        )

                        client_resp_body = maybe_decorate_response(
                            resp_body,
                            # Explicit-only resolution ("" model arg means no
                            # last-resort model-name fallback): decoration
                            # never guesses a shared pseudo-session across
                            # unrelated clients that both omit a session id.
                            session_id=_rsi_inject(self.headers, ""),
                            db_path=getattr(ps.monitor, "db_path", None)
                            if getattr(ps, "monitor", None)
                            else None,
                            model_hint=model,
                        )
                    except Exception:
                        client_resp_body = resp_body  # fail-open

                if _client_left is None:
                    try:
                        self.wfile.write(client_resp_body)
                        self.wfile.flush()
                    except OSError as _write_exc:
                        _client_left = _write_exc

                if should_log and is_model_request:
                    # An error used no tokens, also when its body has a count.
                    body_for_metrics = b"" if _is_upstream_error else resp_body
                    if "gzip" in resp.headers.get("content-encoding", ""):
                        try:
                            body_for_metrics = gzip.decompress(body_for_metrics)
                        except Exception:
                            pass
                    output_tokens = _extract_response_tokens(body_for_metrics)
                    provider_usage_object = _extract_response_usage(body_for_metrics)
                    # stop_reason from the response JSON copy (read-only -
                    # the client already received the original bytes above).
                    stop_reason = _extract_response_stop_reason(body_for_metrics)
                    try:
                        observed_cache_read, observed_cache_creation = _provider_cache_observation(
                            provider_usage_object
                        )
                        if observed_cache_read is not None:
                            cache_read_tokens = observed_cache_read
                        if observed_cache_creation is not None:
                            cache_creation_tokens = observed_cache_creation
                        # Per-TTL prompt-cache attribution (additive, read-only).
                        _cc_obj = (
                            provider_usage_object.get("cache_creation")
                            if provider_usage_object is not None
                            else None
                        )
                        if isinstance(_cc_obj, Mapping):
                            cache_creation_1h_tokens = int(
                                _cc_obj.get("ephemeral_1h_input_tokens") or 0
                            )
                            cache_creation_5m_tokens = int(
                                _cc_obj.get("ephemeral_5m_input_tokens") or 0
                            )
                    except Exception:
                        pass
                # The provider charges for a finished answer, also when the client
                # does not get it. Without its counts the charge stays unknown: no
                # row, and the spend that this request held stays until its time limit.
                if _client_left is not None and not (
                    resp.status_code == 200 and _has_token_counts(provider_usage_object)
                ):
                    raise _client_left
            latency_ms = int((time.time() - t0) * 1000)
            # "No exception escaped" is NOT "provider healthy": a retryable
            # 5xx that exhausted its retries still flows through the normal
            # send path above. Gate breaker success on the FINAL upstream
            # status so provider 5xx storms trip the breaker instead of
            # recording an unbroken success streak (and keeping /status
            # green while every request fails).
            _cb_success = not _cb_status_is_provider_failure(_final_upstream_status)
            # A gateway error leaves the charge open, as a lost connection does.
            # The spend that this request held stays until its time limit, and the
            # plan does not end as completed.
            _charge_unknown = _retry_policy.status_outcome_unknown(_final_upstream_status)
            if _charge_unknown:
                _tip_plan_failure = "upstream_outcome_unknown"

            # ── Request logging ───────────────────────────────────────────
            try:
                _resp_status = _final_upstream_status or 0
                _req_body_sz = content_length
                _resp_body_sz = len(resp_body)
                _comp_ratio = None
                if input_tokens > 0 and sent_input_tokens > 0:
                    _comp_ratio = sent_input_tokens / input_tokens
                _provider_name = ""
                if "anthropic" in target_url:
                    _provider_name = "anthropic"
                elif "openai" in target_url:
                    _provider_name = "openai"
                elif "googleapis" in target_url:
                    _provider_name = "google"
                _log_extra: dict[str, object] = {}
                _uid = getattr(self, "_tokenpak_user_id", None)
                if _uid:
                    _log_extra["user_id"] = _uid
                if _client_left is None:  # Else the line of the disconnect below.
                    log_request(
                        request_id=_req_id,
                        client_ip=self.client_address[0] if self.client_address else "",
                        method=method,
                        endpoint=parsed.path,
                        request_body_size=_req_body_sz,
                        response_status=_resp_status,
                        response_body_size=_resp_body_sz,
                        compression_ratio=_comp_ratio,
                        latency_ms=latency_ms,
                        model=model,
                        provider=_provider_name,
                        extra=_log_extra or None,
                    )
            except Exception:
                pass  # logging must never break the proxy

            if should_log and is_model_request:
                if not _charge_unknown:
                    self._guard_accounting.record_response(
                        sse_observation_buffer if is_streaming else body_for_metrics,
                        streaming=is_streaming,
                        complete=_guard_response_complete,
                        status=_resp_status,
                    )
                _provider_usage = _safe_provider_usage_observation(
                    _usage_parser_provider,
                    provider_usage_object,
                    body,
                )
                _cached_before = 0  # Cached by our own estimate. No provider said so.
                try:
                    if not output_tokens and _provider_usage["provider_output_tokens"] is None:
                        output_tokens = received_output_tokens(
                            sse_observation_buffer if is_streaming else body_for_metrics,
                            streaming=is_streaming,
                        )
                    if (
                        _resp_status == 200
                        and _provider_usage["provider_input_tokens"] is None
                        # An error in place of an answer used no input.
                        and (
                            output_tokens
                            or is_streaming
                            and not stream_has_error(sse_observation_buffer)
                        )
                    ):
                        _all_input, _cached_before = _estimate_all_input(
                            _sg_anchor_body, model, self.headers
                        )
                        _not_counted = max(0, _all_input - input_tokens)
                        input_tokens += _not_counted
                        sent_input_tokens += _not_counted
                except Exception:
                    # The client has its answer. An error here is no failure of
                    # the provider.
                    logger.debug("usage estimate unavailable", exc_info=True)
                # After the estimate, which needs the counts of the earlier requests.
                _response_completed = (
                    bool(_guard_response_complete and sse_observation_buffer)
                    if is_streaming
                    else bool(_guard_response_complete)
                )
                if 200 <= _resp_status < 300:
                    try:
                        from .request_pipeline import _resolve_session_id
                        from .tokenpak_guard.usage_anchor import record_completed, stream_finished

                        if _guard_response_complete or (
                            is_streaming and stream_finished(sse_observation_buffer)
                        ):
                            if not is_streaming or sse_observation_buffer:
                                _response_completed = True
                            _anchor_session = _resolve_session_id(self.headers, "")
                            _estimate_pairs.note_count(
                                _anchor_session,
                                _sg_admit_model,
                                provider_usage_object,
                                _usage_parser_provider,
                                target_url,
                            )
                            record_completed(
                                _sg_anchor_body,
                                _sg_admit_model,
                                _anchor_session,
                                provider_usage_object,
                                provider=_usage_parser_provider,
                                started_at=t0,
                            )
                    except Exception:
                        logger.debug("TokenPakGuard usage anchor unavailable", exc_info=True)
                    if _pair_before is not None:
                        _estimate_pairs.after(
                            _pair_before,
                            body=_sg_anchor_body,
                            sent=body,
                            model=_sg_admit_model,
                            provider=_usage_parser_provider,
                            target_url=target_url,
                            usage=provider_usage_object if _response_completed else None,
                            observed=_provider_usage,
                            started_at=t0,
                        )
                _effective_log_model = _logged_model
                _cost_observed = _cost_observation(
                    provider=_usage_parser_provider,
                    model=_effective_log_model,
                    status_code=_resp_status,
                    usage=_provider_usage,
                    fallback_input_tokens=sent_input_tokens,
                    fallback_output_tokens=output_tokens,
                    fallback_cache_read_tokens=cache_read_tokens + _cached_before,
                    fallback_cache_creation_tokens=cache_creation_tokens,
                )
                _prompt_tokens = whole_prompt(
                    _cost_observed["input_tokens"],
                    _cost_observed["cache_read_tokens"] + _cost_observed["cache_creation_tokens"],
                    by_provider=_provider_usage["provider_input_tokens"] is not None,
                )
                if _resp_status != 200:
                    # Non-200 responses generate no tokens; log cost=0 to avoid
                    # phantom cost entries.  Fix per telemetry-gap-2026-03-07.md lines 77-78.
                    cost = 0.0
                    cost_saved = _cache_saved = 0.0
                    # NOTE: 429s are recorded in the rate-limit circuit breaker
                    # earlier now — immediately once the final upstream status
                    # is known, before any response bytes reach the client (see
                    # the streaming/non-streaming branches above). Recording it
                    # here, after self.wfile.write()/flush(), raced a fast
                    # client's next request against this call.
                else:
                    _guard_price = self._guard_accounting.price_usage(
                        _cost_observed, model=_sg_admit_model or _effective_log_model
                    )
                    _price = price_request(
                        _effective_log_model,
                        prompt_tokens=_prompt_tokens,
                        output_tokens=_cost_observed["output_tokens"],
                        read=_cost_observed["cache_read_tokens"],
                        written=_cost_observed["cache_creation_tokens"],
                        written_5m=cache_creation_5m_tokens,
                        written_1h=cache_creation_1h_tokens,
                        removed=_removed_tokens,
                    )
                    cost = _price.cost if _guard_price is None else _guard_price.cost_usd
                    cost_saved = _price.removed
                    _cache_saved = _price.cache_reads
                saved = _removed_tokens
                # The provider processed and charged nothing for a refused request.
                _answered = 200 <= _resp_status <= 299

                # The monitor owns settlement after its row commits. Knowing
                # the response outcome is not durable ledger visibility;
                # retiring here would omit spend while the write is queued.

                # Tear down the facts-only in-flight registration — this
                # request is no longer "in flight" once its outcome is known.
                try:
                    from .inflight_registry import finish as _inflight_finish

                    _inflight_finish(_req_id)
                except Exception:
                    pass

                # Durable ledger: this plan reached a known outcome in this
                # process, so it is no longer a restart-recovery candidate.
                # A failed completion write leaves the plan to the exit
                # safety net below, which records it as failed.
                if not _charge_unknown:
                    _tip_plan_completed = _execution_ledger_complete_plan(_tip_plan_id) is not False

                if _client_markers is None and _sent_markers:
                    _cache_origin = "unknown"
                else:
                    _cache_origin = cache_origin(
                        from_client=_client_markers or 0,
                        sent=_sent_markers,
                        changed=_markers_changed,
                        # Anthropic caches nothing without a marker.
                        automatic=not is_anthropic_messages_url(target_url),
                        estimated=bool(_cached_before),
                    )

                with ps._session_lock:
                    ps.session["requests"] += 1
                    if not _answered:
                        ps.session["refused_requests"] += 1
                    else:
                        ps.session["prompt_tokens"] += _prompt_tokens
                        ps.session["input_tokens"] += input_tokens
                        ps.session["sent_input_tokens"] += sent_input_tokens
                        ps.session["saved_tokens"] += saved
                        ps.session["protected_tokens"] += protected_tokens
                        ps.session["output_tokens"] += output_tokens
                        ps.session["cost"] += cost
                        ps.session["cost_saved"] += cost_saved
                        _cache_read = cache_read_tokens + _cached_before
                        ps.session["cache_read_tokens"] += _cache_read
                        ps.session["cache_creation_tokens"] += cache_creation_tokens
                        if _cache_origin == "client":
                            ps.session["cache_read_client"] += _cache_read
                        elif _cache_origin == "proxy":
                            ps.session["cache_read_proxy"] += _cache_read
                            ps.session["proxy_cache_saved"] += _cache_saved
                        elif _cache_origin == "provider_auto":
                            ps.session["cache_read_provider_auto"] += _cache_read
                        else:
                            ps.session["cache_read_unknown"] += _cache_read
                    # Vault-injection receipt onto the *real* session `tokenpak
                    # status` reads (via GET /stats), not the compatibility
                    # global — see _record_injection_in_session.
                    _record_injection_in_session(
                        ps.session,
                        _injected_tokens if _answered else 0,
                        _injected_sources,
                        _injection_skip_reason,
                    )

                # Persist to monitor.db so `tokenpak status`, dashboards, and
                # cross-session reporting see this request. Async write queue
                # keeps this call <0.1ms. Fail-open.
                # Resolve the session id from request headers so monitor.db rows
                # are attributable per session (powers /stats/session). Pass an
                # empty model so the resolver returns "" (not the model-name
                # fallback) when no session header is present — never pollute
                # session attribution with model names.
                try:
                    from tokenpak.proxy.request_pipeline import (
                        _resolve_agent_id as _rai_mon,
                    )
                    from tokenpak.proxy.request_pipeline import (
                        _resolve_cycle_id as _rci_mon,
                    )
                    from tokenpak.proxy.request_pipeline import (
                        _resolve_session_id as _rsi_mon,
                    )
                    from tokenpak.proxy.request_pipeline import (
                        _resolve_subagent_mark as _rsm_mon,
                    )

                    _mon_session_id = _rsi_mon(self.headers, "")
                    _mon_agent_id = _rai_mon(self.headers)
                    _mon_cycle_id = _rci_mon(self.headers)
                    _mon_subagent = _rsm_mon(self._headers_for_hold())
                except Exception:
                    _mon_session_id = ""
                    _mon_agent_id = ""
                    _mon_cycle_id = ""
                    _mon_subagent = None
                # Honest platform-origin attribution (Path C): non-empty ONLY when
                # the origin is genuinely known (a recognized active-session file
                # or platform User-Agent). '' sentinel otherwise — never
                # fabricated, never attributed to the proxy itself. Read-only.
                try:
                    from tokenpak.services.routing_service.platform_bridge import (
                        _openclaw_extract as _oce_mon,
                    )

                    _mon_origin = _oce_mon(dict(self.headers), b"")
                    _mon_attribution_source = (
                        _mon_origin.attribution_source if _mon_origin is not None else ""
                    ) or ""
                except Exception:
                    _mon_attribution_source = ""
                # Accounting by provider tokens accepts no row without its counts.
                if ps.monitor is not None and not (
                    _charge_unknown
                    and self._guard_accounting.config.accounting_basis == "provider_tokens"
                ):
                    try:
                        ps.monitor.log(
                            model=_effective_log_model,
                            input_tokens=(
                                _cost_observed["input_tokens"]
                                if self._guard_accounting.ref
                                # Readers add the cached part to this count.
                                else input_tokens - _cached_before
                            ),
                            output_tokens=(
                                _cost_observed["output_tokens"]
                                if self._guard_accounting.ref
                                else output_tokens
                            ),
                            cost=cost,
                            latency_ms=latency_ms,
                            status_code=_resp_status,
                            endpoint=target_url,
                            compilation_mode=ps.compilation_mode,
                            protected_tokens=protected_tokens,
                            compressed_tokens=saved,
                            injected_tokens=_injected_tokens,
                            injected_sources=_injected_sources,
                            cache_read_tokens=(
                                _cost_observed["cache_read_tokens"]
                                if self._guard_accounting.ref
                                else cache_read_tokens + _cached_before
                            ),
                            cache_creation_tokens=(
                                _cost_observed["cache_creation_tokens"]
                                if self._guard_accounting.ref
                                else cache_creation_tokens
                            ),
                            cache_creation_ephemeral_1h_tokens=cache_creation_1h_tokens,
                            cache_creation_ephemeral_5m_tokens=cache_creation_5m_tokens,
                            ttl_attribution=(
                                "mixed"
                                if cache_creation_1h_tokens > 0 and cache_creation_5m_tokens > 0
                                else "1h"
                                if cache_creation_1h_tokens > 0
                                else "5m"
                                if cache_creation_5m_tokens > 0
                                else "unknown"
                                if cache_creation_tokens > 0
                                else "none"
                            ),
                            would_have_saved=saved,
                            cache_origin=_cache_origin,
                            proxy_overhead_ms=round(_own_seconds * 1000),
                            proxy_compressed_tokens=saved,
                            user_id=getattr(self, "_tokenpak_user_id", "") or "",
                            session_id=_mon_session_id,
                            agent_id=_mon_agent_id,
                            cycle_id=_mon_cycle_id,
                            attribution_source=_mon_attribution_source,
                            stop_reason=stop_reason,
                            reasoning_tokens=_provider_usage["reasoning_tokens"],
                            visible_output_tokens=_provider_usage["visible_output_tokens"],
                            total_billable_tokens=_provider_usage["total_billable_tokens"],
                            reasoning_effort=_provider_usage["reasoning_effort"],
                            reasoning_usage_source=_provider_usage["reasoning_usage_source"],
                            provider_usage_ref=_provider_usage["provider_usage_ref"],
                            provider_usage_provider=_usage_parser_provider,
                            provider_input_tokens=_provider_usage["provider_input_tokens"],
                            provider_output_tokens=_provider_usage["provider_output_tokens"],
                            provider_cache_read_tokens=_provider_usage[
                                "provider_cache_read_tokens"
                            ],
                            provider_cache_creation_tokens=_provider_usage[
                                "provider_cache_creation_tokens"
                            ],
                            provider_usage_source=_provider_usage["provider_usage_source"],
                            provider_usage_confidence=_provider_usage["provider_usage_confidence"],
                            reasoning_effort_source=_provider_usage["reasoning_effort_source"],
                            reasoning_effort_raw=_provider_usage["reasoning_effort_raw"],
                            cost_basis=_cost_observed["cost_basis"],
                            pricing_source=_cost_observed["pricing_source"],
                            stream_mode="sse" if is_streaming else "json",
                            event_transform_applied=_event_transform_applied,
                            started_at=datetime.fromtimestamp(t0, tz=timezone.utc).isoformat(),
                            ttfb_ms=_ttfb_ms,
                            stream_duration_ms=_stream_duration_ms,
                            # A row with these would end the holds.
                            admission_ticket=None if _charge_unknown else _sg_admission_ticket,
                            reservation_ref=(
                                None if _charge_unknown else self._guard_accounting.ref
                            ),
                            guard_price_json=(
                                self._guard_accounting.price.to_json()
                                if self._guard_accounting.price is not None
                                else None
                            ),
                            guard_token_usage_complete=self._guard_accounting.complete_token_usage(
                                _provider_usage,
                                response_complete=_guard_response_complete,
                            ),
                            guard_usage_complete=self._guard_accounting.complete_usage(
                                _cost_observed,
                                _provider_usage,
                                response_complete=_guard_response_complete,
                            ),
                            is_subagent=_mon_subagent,
                        )
                    except Exception:
                        pass  # DB errors must never break the request

                # Read-only per-session execution receipt & footer cache snapshot
                # (records observed 1h vs 5m cache creation window and connection
                # class without ever mutating requests/responses or storing secrets).
                try:
                    _obs_window, _obs_ttl = classify_observed_cache_window(
                        ephemeral_1h_input_tokens=cache_creation_1h_tokens,
                        ephemeral_5m_input_tokens=cache_creation_5m_tokens,
                        total_cache_creation_tokens=cache_creation_tokens,
                    )
                    _resp_ok = (
                        isinstance(_final_upstream_status, int)
                        and 200 <= _final_upstream_status < 300
                        and _response_completed
                    )
                    _exec_receipt = RouteExecutionReceipt(
                        route_plan=_route_plan,
                        outcome="forwarded" if _resp_ok else "error",
                        applied_transforms=tuple(_applied_transforms),
                        skipped_transforms=tuple(_skipped_transforms),
                        decision_reason=_route_plan.policy_reason,
                        session_id=_mon_session_id,
                        connection_class=_final_connection_class,
                        cache_window=_obs_window,
                        cache_creation_ephemeral_1h_input_tokens=int(cache_creation_1h_tokens or 0),
                        cache_creation_ephemeral_5m_input_tokens=int(cache_creation_5m_tokens or 0),
                        ttl_seconds=_obs_ttl,
                        directive_stripped=_directive_stripped,
                    )
                    ps._record_execution_receipt(_exec_receipt)
                    if (
                        _mon_session_id
                        # The status line shows the cache of the main conversation.
                        and _mon_subagent != 1
                        and _resp_ok
                        and os.environ.get("TOKENPAK_COMPANION_SESSION_DIR", "").strip()
                    ):
                        write_session_cache_snapshot(
                            session_id=_mon_session_id,
                            connection_class=_final_connection_class,
                            ephemeral_1h_input_tokens=int(cache_creation_1h_tokens or 0),
                            ephemeral_5m_input_tokens=int(cache_creation_5m_tokens or 0),
                            total_cache_creation_tokens=int(cache_creation_tokens or 0),
                            cache_read_tokens=int(cache_read_tokens or 0),
                            provider=_route_plan.provider,
                            response_ok=_resp_ok,
                        )
                except Exception:
                    pass  # read-only receipt telemetry must never break request handling

                # Record cache telemetry
                try:
                    _stable_tokens = max(0, input_tokens - (input_tokens - sent_input_tokens))
                    _miss_reason: str | None = None
                    # Prefix-aware miss attribution. Read-only on the body: the
                    # diagnosis parses for analysis only and never feeds back
                    # into the forwarded bytes, so byte-preserved semantics are
                    # untouched. Only runs when caching is in play (cheap byte
                    # guard) and skips pathologically large bodies. Fail-open.
                    _has_cc = body is not None and b'"cache_control"' in body
                    if body is not None and _has_cc and len(body) <= 4_000_000:
                        try:
                            from tokenpak.proxy.cache_poison import diagnose_cache_miss
                            from tokenpak.proxy.request_pipeline import (
                                _resolve_session_id as _rsi_miss,
                            )

                            _sess_key = _rsi_miss(self.headers, model) or "default"
                            with ps._cache_prefix_lock:
                                _prior = ps._cache_prefix_state.get(_sess_key)
                            _diag = diagnose_cache_miss(
                                body,
                                prior_prefix_fingerprint=_prior[0] if _prior else None,
                                prior_prefix_id_hashes=_prior[1] if _prior else None,
                            )
                            # Update prior-prefix state on every request (hits too)
                            # so the next miss has an accurate immediate baseline.
                            with ps._cache_prefix_lock:
                                ps._cache_prefix_state[_sess_key] = (
                                    _diag.prefix_fingerprint,
                                    _diag.prefix_id_hashes,
                                )
                                ps._cache_prefix_state.move_to_end(_sess_key)
                                while len(ps._cache_prefix_state) > 512:
                                    ps._cache_prefix_state.popitem(last=False)
                            if cache_read_tokens == 0:
                                _miss_reason = _diag.reason
                                if os.environ.get("TOKENPAK_CACHE_MISS_DEBUG"):
                                    # Opt-in, redacted: derived metadata only.
                                    print(f"  ↪ {_diag.debug_line()}")
                        except Exception:
                            _miss_reason = None
                    if _answered:
                        _get_cache_collector().record(
                            CacheMetrics(
                                request_id=trace.request_id if trace else str(uuid.uuid4()),
                                stable_prefix_tokens=sent_input_tokens,
                                stable_cached=(cache_read_tokens > 0),
                                cache_miss_reason=_miss_reason,
                                volatile_tail_tokens=max(0, input_tokens - sent_input_tokens),
                                total_input_tokens=input_tokens,
                                cache_read_tokens=cache_read_tokens,
                                cache_creation_tokens=cache_creation_tokens,
                                cache_creation_ephemeral_1h_tokens=cache_creation_1h_tokens,
                                cache_creation_ephemeral_5m_tokens=cache_creation_5m_tokens,
                                ttl_attribution=(
                                    "mixed"
                                    if cache_creation_1h_tokens > 0 and cache_creation_5m_tokens > 0
                                    else "1h"
                                    if cache_creation_1h_tokens > 0
                                    else "5m"
                                    if cache_creation_5m_tokens > 0
                                    else "unknown"
                                    if cache_creation_tokens > 0
                                    else "none"
                                ),
                                output_tokens=output_tokens,
                            )
                        )
                except Exception:
                    pass  # telemetry must never break request handling

                # ── Opt-in capture intake (PakRecall Pro capture pipeline) ───
                # Forward an opt-in-flagged model response to the loopback Pro
                # daemon for capture. Structurally safe: runs only AFTER the
                # response was already written to the client (above); guarded to
                # the non-streaming path where the full body is buffered;
                # fire-and-forget (daemon thread); OSS stores nothing. Inert
                # unless TOKENPAK_PROXY_CAPTURE_INTAKE=1 AND the request carried
                # `X-TokenPak-Capture: opt-in`. Fully fail-silent — cannot break
                # a request or touch the byte-preserved response.
                try:
                    if not is_streaming and _client_left is None and "body_for_metrics" in dir():
                        from tokenpak.proxy.capture_intake import maybe_forward_capture

                        maybe_forward_capture(self.headers, body_for_metrics, model)
                except Exception:
                    pass  # capture intake must never break request handling

                # Track per-request compression ratio for rolling average
                if input_tokens > 0:
                    ratio = round(saved / input_tokens, 4)
                    with ps._compression_lock:
                        ps._compression_ratios.append(ratio)
                    # Write compression telemetry event
                    ps.compression_stats.record_compression(
                        model=model,
                        tokens_in=input_tokens,
                        tokens_out=output_tokens,
                        ratio=ratio,
                        latency_ms=latency_ms,
                        status="ok",
                    )

                if trace:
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
                        "percent_saved": round(saved / input_tokens * 100, 1)
                        if input_tokens
                        else 0.0,
                    }

                debug_log(
                    "request",
                    model=model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    tokens_saved=saved,
                    latency_ms=int(latency_ms),
                )

                # ── Stats footer ──────────────────────────────────────────
                if get_stats_footer_enabled():
                    req_stats = RequestStats(
                        request_id=trace.request_id if trace else "?",
                        timestamp=datetime.now(),
                        input_tokens_raw=input_tokens,
                        input_tokens_sent=sent_input_tokens,
                        tokens_saved=saved,
                        percent_saved=round(saved / input_tokens * 100, 1) if input_tokens else 0.0,
                        cost_saved=round(cost_saved, 6),
                    )
                    print(render_footer_oneline(req_stats), file=sys.stderr)
            elif should_log:
                # Read-only per-session route receipt for forwarded non-model
                # requests (zero billing, zero monitor.db rows, zero session
                # token/cost increments).
                if _tip_plan_begun and not _charge_unknown:
                    _tip_plan_completed = _execution_ledger_complete_plan(_tip_plan_id) is not False
                try:
                    from tokenpak.proxy.request_pipeline import (
                        _resolve_session_id as _rsi_non_model,
                    )

                    _nm_session_id = _rsi_non_model(self.headers, "")
                    if _nm_session_id:
                        _nm_resp_ok = (
                            isinstance(_final_upstream_status, int)
                            and 200 <= _final_upstream_status < 300
                            and _guard_response_complete
                        )
                        ps._record_execution_receipt(
                            RouteExecutionReceipt(
                                route_plan=_route_plan,
                                outcome="forwarded" if _nm_resp_ok else "error",
                                applied_transforms=tuple(_applied_transforms),
                                skipped_transforms=tuple(_skipped_transforms),
                                decision_reason=_route_plan.policy_reason,
                                session_id=_nm_session_id,
                                connection_class=_final_connection_class,
                                directive_stripped=_directive_stripped,
                            )
                        )
                except Exception as exc:
                    log_safely(
                        logger.debug,
                        "tokenpak.proxy: non-model receipt recording failed (%s)",
                        type(exc).__name__,
                    )

            if _client_left is not None:
                raise _client_left  # The cost is recorded. Now record the disconnect.

            # ── Circuit breaker: record outcome ───────────────────────────
            if _cb_registry is not None and _cb_provider is not None:
                if _cb_success:
                    _cb_registry.record_success(_cb_provider, host=origin(target_url))
                else:
                    # Provider-side 5xx that exhausted retries: the exchange
                    # completed, but it is a provider failure for breaker
                    # accounting.
                    _cb_registry.record_failure(_cb_provider, host=origin(target_url))

        except Exception as exc:
            # A raw socket error here means the downstream client disappeared
            # while we were writing its response. No HTTP 502 was delivered,
            # and the transport did not fail. Record that transport outcome
            # separately, then leave the generic proxy-error path untouched for
            # genuine upstream/internal failures. The status of the provider still
            # counts.
            if _client_left is not None or _is_client_disconnect_error(exc):
                if _retry_policy.status_outcome_unknown(_final_upstream_status):
                    _tip_plan_failure = "upstream_outcome_unknown"
                if (
                    _cb_registry is not None
                    and _cb_provider is not None
                    and _cb_status_is_provider_failure(_final_upstream_status)
                ):
                    _cb_registry.record_failure(_cb_provider, host=origin(target_url))
                latency_ms = int((time.time() - t0) * 1000)
                try:
                    log_request(
                        request_id=_req_id,
                        client_ip=self.client_address[0] if self.client_address else "",
                        method=method,
                        endpoint=parsed.path,
                        request_body_size=content_length,
                        response_status=0,
                        latency_ms=latency_ms,
                        model=model,
                        extra={
                            "outcome": "client_disconnect",
                            "client_disconnected": True,
                            "disconnect_type": type(_client_left or exc).__name__,
                            **(
                                {"accounting_error": type(exc).__name__}
                                if _client_left not in (None, exc)
                                else {}
                            ),
                        },
                    )
                except Exception:
                    pass  # logging must never break the proxy
                return

            if (
                self._guard_accounting.config.accounting_basis == "provider_tokens"
                and self._guard_accounting.attempts == 0
            ):
                # A local token refusal or metadata failure before any send
                # says nothing about provider health. Retain the local block
                # without opening a provider circuit for unsent requests.
                from tokenpak.proxy.tokenpak_guard import _fail_closed_outcome

                self._write_accounting_block(_fail_closed_outcome(exc))
                return

            # ── Circuit breaker: record failure ───────────────────────────
            # Raw downstream disconnects returned above. Every exception that
            # reaches this point is still an upstream or internal failure.
            if _cb_registry is not None and _cb_provider is not None:
                _cb_registry.record_failure(
                    _cb_provider,
                    ended_host=origin(target_url) if connection_ended(exc) else None,
                )

            with ps._session_lock:
                ps.session["errors"] += 1
            latency_ms = int((time.time() - t0) * 1000)
            # Record error event in compression telemetry if this was an intercepted request
            if should_log and is_model_request and input_tokens > 0:
                ps.compression_stats.record_compression(
                    model=model,
                    tokens_in=input_tokens,
                    tokens_out=0,
                    ratio=0.0,
                    latency_ms=latency_ms,
                    status="error",
                )
            exc_type = type(exc).__name__
            exc_msg = error_text(exc)
            # Log the failed request
            try:
                _err_extra: dict[str, object] = {
                    "error": exc_type,
                    "error_message": exc_type,
                }
                _uid = getattr(self, "_tokenpak_user_id", None)
                if _uid:
                    _err_extra["user_id"] = _uid
                log_request(
                    request_id=_req_id,
                    client_ip=self.client_address[0] if self.client_address else "",
                    method=method,
                    endpoint=parsed.path,
                    request_body_size=content_length,
                    response_status=502,
                    latency_ms=latency_ms,
                    model=model,
                    extra=_err_extra,
                )
            except Exception:
                pass  # logging must never break the proxy
            _outcome_unknown = _last_upstream_attempt > 0 and _retry_policy.outcome_unknown(
                exc, _send.answer
            )
            if _outcome_unknown:
                _tip_plan_failure = "upstream_outcome_unknown"
            # Build an actionable error message depending on the exception type
            _is_retry_boundary_error = (
                _retry_policy.is_retryable_exception(exc)
                or isinstance(exc, UpstreamTruncatedJSONError)
                or _outcome_unknown
                or (_client_headers_sent and is_streaming)
            )
            _recovery_record_path = None
            if _is_retry_boundary_error:
                _recovery_record_path = persist_failed_request_metadata(
                    request_id=_req_id,
                    tip_plan_id=_tip_plan_id,
                    target_url=target_url,
                    method=method,
                    headers=fwd_headers if "fwd_headers" in locals() else dict(self.headers),
                    body=body if body is not None else _original_body,
                    stream_started=bool(_client_headers_sent),
                    recovery_status="terminally_failed",
                    error_type=exc_type,
                    error_message=exc_msg,
                )
            if _outcome_unknown:
                user_detail = _failure_message(exc, True)
            elif "timeout" in exc_type.lower() or isinstance(exc, TimeoutError):
                user_detail = (
                    "The upstream LLM provider did not respond in time. "
                    "Check your internet connection or try again in a moment."
                )
            elif "connection" in exc_type.lower() or "refused" in exc_msg.lower():
                # Determine provider for a more useful message
                _provider_hint = "the LLM provider"
                if "anthropic" in target_url:
                    _provider_hint = "api.anthropic.com"
                elif "openai" in target_url:
                    _provider_hint = "api.openai.com"
                elif "googleapis" in target_url:
                    _provider_hint = "generativelanguage.googleapis.com"
                user_detail = (
                    f"Cannot reach {_provider_hint}. "
                    "Check your API key and internet connection. "
                    "Run `tokenpak doctor` for diagnostics."
                )
            else:
                user_detail = (
                    f"Unexpected proxy error ({exc_type}). "
                    "Check `tokenpak status` for recent errors or run `tokenpak doctor`."
                )
            print(
                f"  ✖ Proxy error [{method} {urlparse(target_url).hostname}]: {exc_type} | {latency_ms}ms\n"
                f"    → {user_detail}"
                + (
                    f"\n    → Recovery record: {_recovery_record_path}"
                    if _recovery_record_path
                    else ""
                )
            )
            try:
                if _client_headers_sent:
                    # Response already started — can't send a new HTTP response.
                    # For SSE streams, emit a synthetic `event: error` (Anthropic's
                    # canonical mid-stream error signal) so the CLI's SSE reader
                    # sees a well-formed frame instead of raw HTTP bytes.
                    # A compressed stream only ends: plain text would damage it.
                    if is_streaming and _stream_is_sse and sse_content_encoding in ("", "identity"):
                        try:
                            # Prepend `\n\n` to terminate any partial SSE frame
                            # that was in flight when upstream disconnected. Without
                            # this, the partial `data: {...` line runs into our
                            # synthetic `event: error` header and the CLI's SSE
                            # parser surfaces it as "Unterminated string". Extra
                            # blank lines between frames are legal per the SSE spec
                            # and harmless when the upstream cut off cleanly.
                            _terminal_payload = build_terminal_recovery_payload(
                                request_id=_req_id,
                                tip_plan_id=_tip_plan_id,
                                error_type="upstream_stream_terminal_failure",
                                message=(
                                    "Upstream connection dropped mid-stream "
                                    f"({exc_type}). The stream was not replayed "
                                    "because client-visible output had already started."
                                    + (f" {_CHARGE_NOTE}" if _outcome_unknown else "")
                                ),
                                stream_started=True,
                            )
                            _sse_err = (
                                "\n\n"
                                "event: error\n"
                                "data: "
                                + json.dumps(
                                    {
                                        "type": "error",
                                        **_terminal_payload,
                                    }
                                )
                                + "\n\n"
                            ).encode("utf-8")
                            self.wfile.write(_sse_err)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                    # Non-streaming: headers+partial body already flushed; nothing
                    # safe to append. Just let the connection close.
                else:
                    if _is_retry_boundary_error:
                        err_payload = build_terminal_recovery_payload(
                            request_id=_req_id,
                            tip_plan_id=_tip_plan_id,
                            error_type="upstream_terminal_failure",
                            message=user_detail,
                            stream_started=False,
                        )
                        err_payload["error"]["hint"] = (
                            "Check whether the provider did the work before you send the request again."
                            if _outcome_unknown
                            else "You can send the request again later."
                        )
                    else:
                        err_payload = {
                            "error": {
                                "type": "proxy_error",
                                "message": user_detail,
                                "hint": (
                                    "Run `tokenpak doctor` for diagnostics or "
                                    "`tokenpak status` for recent errors."
                                ),
                            }
                        }
                    err = json.dumps(err_payload).encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
            except Exception:
                pass
        finally:
            _client_left = None  # Its traceback keeps this frame, and so the bodies.
            # Observation only: a dispatched request can exit outside the HTTP
            # failure path without storing an outcome. This does not prove a
            # connection was established, and cannot observe process death.
            if trace is not None and trace.status == "pending" and _last_upstream_attempt:
                try:
                    trace.stages.append(
                        StageTrace(
                            name="upstream_attempt_unrecorded",
                            details={
                                "attempt": _last_upstream_attempt,
                                "streaming": is_streaming,
                                "reason": "handler_exit_unrecorded",
                            },
                        )
                    )
                    trace.model = model
                    trace.duration_ms = (time.time() - t0) * 1000
                    trace.status = "error"
                    ps.trace_storage.store(trace)
                except Exception:
                    pass  # Observation must not interfere with cleanup or routing.
            # Durable-ledger safety net: mark this plan failed on every exit
            # path that began a plan and did not reach the success-path
            # complete_plan() call above (exceptions, client disconnects,
            # early returns). A completed plan needs no second ledger write,
            # and a request that never began a plan must not touch a row:
            # a client-supplied plan id could name another request's plan.
            if _tip_plan_begun and not _tip_plan_completed:
                try:
                    _execution_ledger_fail_plan(_tip_plan_id, reason=_tip_plan_failure)
                except Exception:
                    pass
            # Registration is facts-only and finish() is idempotent. Keep the
            # normal-path finish above for prompt disappearance, while this
            # safety net covers upstream exceptions and client disconnects.
            try:
                try:
                    from .inflight_registry import finish as _inflight_finish

                    _inflight_finish(_req_id)
                except Exception:
                    logger.warning(
                        "in-flight registry cleanup failed for request %s",
                        _req_id,
                        exc_info=True,
                    )
                    raise
            finally:
                # Release the outbound concurrency slot no matter how we exit,
                # including when registry cleanup raises above.
                if _sem_acquired:
                    try:
                        _upstream_sem.release()
                        _upstream_inflight_delta(_sem_provider, -1, _session_key)
                    except ValueError:
                        # BoundedSemaphore raises if released more times than acquired;
                        # swallow to keep the handler fail-safe.
                        pass

    def _has_configured_upstream_credential(self, ps: Any, route: Any) -> bool:
        """Return True when a configured custom-provider or creds-router credential applies.

        Raises unexpected credential-router errors rather than misclassifying
        them as "credential absent"; only ``NoRoute`` and ``AmbiguousRoute``
        indicate absence.
        """
        if _is_from_web_page(self.headers):
            return False
        custom = ps._custom_provider_credentials.get(route.provider)
        if custom is not None:
            return bool(custom.has_api_key or custom.api_key_env == "")
        if _creds_router_enabled() and urlparse(route.full_url).scheme.lower() == "https":
            from tokenpak.creds.providers import resolve_secret
            from tokenpak.creds.router import AmbiguousRoute, NoRoute, RouteContext, select

            raw_headers = dict(self.headers)
            lower_headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
            dest_host = urlparse(route.full_url).netloc or ""
            if not dest_host:
                return False
            ctx = RouteContext(
                destination_host=dest_host,
                caller_identity=lower_headers.get("x-tokenpak-caller"),
                explicit_tag=lower_headers.get("x-tokenpak-credential"),
            )
            try:
                decision = select(ctx)
            except (NoRoute, AmbiguousRoute):
                return False
            return bool(usable_key(resolve_secret(decision.credential)))
        return False

    def _has_native_count_credential(self, ps: Any, route: Any) -> bool:
        """Return True when a request can authenticate to an upstream count endpoint."""
        raw_headers = dict(self.headers)
        filtered = {
            k: v
            for k, v in raw_headers.items()
            if not (str(k).lower() == "authorization" and _is_proxy_credential(str(v)))
        }
        if _creds_client_has_credentials(filtered):
            return True
        return self._has_configured_upstream_credential(ps, route)

    def _handle_count_tokens(self) -> None:
        """Handle POST /v1/messages/count_tokens — local estimate or native forwarding.

        Mode is controlled by ``X-TokenPak-Count-Mode`` header or
        ``TOKENPAK_NATIVE_COUNT_TOKENS`` env var (default ``local``):
        - ``local``: compute locally without upstream I/O; label response with
          ``X-TokenPak-Token-Count-Source: local-estimate`` and ``X-TokenPak-Token-Counter``.
        - ``native``: always forward to upstream Anthropic (preserving query string,
          headers, errors, and vendor isolation); label 2xx responses with
          ``X-TokenPak-Token-Count-Source: provider``.
        - ``auto``: forward natively when upstream Anthropic credentials or a custom
          provider route are present; otherwise fall back to clearly labelled
          ``local-estimate``. Wrong-vendor credentials always fail closed with 400;
          unexpected credential-router failures fail closed with 500 rather than
          silently substituting a local estimate.
        """
        ps = getattr(self, "_ps", None)
        raw_path = getattr(self, "path", "")
        if ps is not None and raw_path:
            try:
                count_mode = resolve_count_tokens_mode(self.headers)
            except ValueError as exc:
                self._send_policy_refusal(400, "invalid_count_mode", str(exc))
                return
            if count_mode in ("native", "auto"):
                try:
                    route = self._route_short_path(raw_path)
                except ValueError as exc:
                    self._send_route_error(exc)
                    return
                if count_mode == "native":
                    should_forward = True
                else:
                    try:
                        should_forward = self._has_native_count_credential(ps, route)
                    except Exception as exc:
                        log_safely(
                            logger.warning,
                            "tokenpak.proxy: credential resolution failed during auto count_tokens (%s)",
                            type(exc).__name__,
                        )
                        self._send_policy_refusal(
                            500,
                            "credential_resolution_error",
                            "Failed to inspect configured credentials for native token counting.",
                        )
                        return
                if should_forward:
                    if ps.shutdown.is_shutting_down:
                        self._send_503_shutdown()
                        return
                    self._proxy_to(route.full_url, "POST")
                    return

        from tokenpak.proxy._request_text import has_request_content
        from tokenpak.proxy.forecast_endpoint import count_request_tokens
        from tokenpak.proxy.token_cache import counter_name

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(content_length) if content_length > 0 else b""
            payload = json.loads(body_bytes.decode("utf-8"))
        except (ValueError, OverflowError, RecursionError) as exc:
            err = json.dumps(
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": f"Request body is not valid JSON: {exc}",
                    }
                }
            ).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return

        if not isinstance(payload, dict) or not has_request_content(payload):
            err = json.dumps(
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Request body must include a 'messages' array or an 'input' string or array",
                    }
                }
            ).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return

        total = count_request_tokens(payload)
        resp = json.dumps({"input_tokens": total}, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header(TOKEN_COUNTER_HEADER, counter_name())
        self.send_header(TOKEN_COUNT_SOURCE_HEADER, "local-estimate")
        self.end_headers()
        self.wfile.write(resp)

    def _handle_cost_forecast(self) -> None:
        """Handle POST /v1/messages/forecast — local cost forecast, no upstream call.

        Accepts Messages, Chat Completions and Responses JSON, estimates tokens locally,
        applies the model pricing config, and returns the estimated cost, output and
        timing. No API key required; no upstream round-trip. The fields are described in
        ``forecast_endpoint``.
        """
        from tokenpak.proxy._request_text import has_request_content
        from tokenpak.proxy.forecast_endpoint import build_calibrated_request_forecast
        from tokenpak.proxy.request_pipeline import _resolve_session_id
        from tokenpak.proxy.token_cache import counter_name

        def _send_err(msg: str) -> None:
            body = json.dumps({"error": {"type": "invalid_request_error", "message": msg}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(content_length) if content_length > 0 else b""
            payload = json.loads(body_bytes.decode("utf-8"))
        except (ValueError, OverflowError, RecursionError) as exc:
            _send_err(f"Request body is not valid JSON: {exc}")
            return

        if not isinstance(payload, dict) or not has_request_content(payload):
            _send_err("Request body must include a 'messages' array or an 'input' string or array")
            return

        try:
            session_id = _resolve_session_id(self.headers, "").strip()
            result = build_calibrated_request_forecast(
                payload, _handler_monitor_db_path(self), session_id=session_id
            )
        except Exception as exc:
            _send_err(f"forecast error: {exc}")
            return

        resp_body = _json_output.dumps(result, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_body)))
        self.send_header("X-TokenPak-Token-Counter", counter_name())
        self.end_headers()
        self.wfile.write(resp_body)

    def _handle_session_reroute(self) -> None:
        """Handle POST /v1/messages/reroute — local continue-vs-cold-start evaluation.

        Accepts Messages, Chat Completions and Responses JSON (plus optional override fields:
        ``horizon_turns``, ``cache_state``, ``drift``, ``history_tokens``,
        ``system_tokens``, ``include_handoff``, ``session_id``). ``cache_warmth`` and
        ``emit_handoff_pak`` are the names that the SDKs and the MCP tool send; the names
        above win. No upstream calls or API key required.
        """
        from tokenpak.proxy._request_text import has_request_content
        from tokenpak.proxy.request_pipeline import _resolve_session_id
        from tokenpak.proxy.reroute import (
            _evaluate_subagent,
            checked_decision,
            evaluate_reroute,
            load_reroute_config,
        )
        from tokenpak.proxy.token_cache import counter_name

        MONITOR_DB = _handler_monitor_db_path(self)

        def _send_err(msg: str) -> None:
            body = json.dumps({"error": {"type": "invalid_request_error", "message": msg}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body_bytes = self.rfile.read(content_length) if content_length > 0 else b""
            request_text = body_bytes.decode("utf-8")
            payload = json.loads(request_text)
        except (ValueError, OverflowError, RecursionError) as exc:
            _send_err(f"Request body is not valid JSON: {exc}")
            return

        if not isinstance(payload, dict) or (
            not has_request_content(payload) and payload.get("history_tokens") is None
        ):
            _send_err(
                "Request body must include a 'messages' array or an 'input' string or array (or 'history_tokens')"
            )
            return

        def _given(*names: str) -> Any:
            return next((payload[n] for n in names if payload.get(n) is not None), None)

        include_handoff = _given("include_handoff", "emit_handoff_pak")
        if include_handoff is None:
            # ``null`` under the first name has always meant no handoff.
            include_handoff = "include_handoff" not in payload
        if not isinstance(include_handoff, bool):
            _send_err("include_handoff (or emit_handoff_pak) must be true or false")
            return
        session_id = _resolve_session_id(self.headers, "").strip()
        if not session_id and payload.get("session_id") is not None:
            if not _is_session_name(payload["session_id"]):
                _send_err("session_id must be a string of at most 256 printable characters")
                return
            session_id = payload["session_id"].strip()
        numbers: dict[str, Any] = {}
        for name in ("horizon_turns", "drift", "history_tokens", "system_tokens"):
            value, kind = payload.get(name), float if name == "drift" else int
            try:
                numbers[name] = None if value is None else kind(value)
            except (TypeError, ValueError, OverflowError):
                _send_err(f"{name} must be a number")  # The value can be anything.
                return

        try:
            config = load_reroute_config()
            if _is_from_web_page(self.headers):
                # A web page must not choose what a file of the user says.
                from dataclasses import replace as _replace

                config = _replace(config, write_handoff_pak=False)
            cache_override = _given("cache_state", "cache_warmth")
            if cache_override not in ("warm", "expired", "cold"):
                cache_override = None
            agent = self._reroute_subagent()
            decision = (_evaluate_subagent if agent else evaluate_reroute)(
                payload,
                db_path=MONITOR_DB,
                session_id=session_id,
                config=config,
                cache_state_override=cache_override,
                horizon_turns_override=numbers["horizon_turns"],
                drift_override=numbers["drift"],
                history_tokens_override=numbers["history_tokens"],
                system_tokens_override=numbers["system_tokens"],
                include_handoff=include_handoff and not agent,
                request_text=request_text,
            )
            if agent or not include_handoff:
                # A question of a sub-agent writes no file: the one of the session stays.
                decision = checked_decision(
                    decision,
                    payload,
                    build=include_handoff and decision.action != "continue",
                    request_text=request_text,
                )
            result = decision.to_dict()
            pak_dict = result.get("tip_handoff_pak")
            if isinstance(pak_dict, dict):
                from tokenpak.protocol._handoff_limits import requires_authorization_export

                if requires_authorization_export(pak_dict):
                    result.pop("tip_handoff_pak", None)
                    result["authorization_required"] = True
                    result["pak_omitted_reason"] = "authorization_export_gate_required"
                    result["reroute_metadata"] = pak_dict.get("reroute_metadata")
                else:
                    result["authorization_required"] = False
        except Exception as exc:
            _send_err(f"reroute evaluation error: {type(exc).__name__}")
            return

        resp_body = _json_output.dumps(result, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_body)))
        self.send_header("X-TokenPak-Token-Counter", counter_name())
        for rk, rv in decision.response_headers().items():
            self.send_header(rk, rv)
        self.end_headers()
        self.wfile.write(resp_body)

    #: Each evaluation reads the ledger. Callers that gave up and asked again would pile up.
    _economics_slots = threading.BoundedSemaphore(2)
    _economics_body_seconds = 5.0

    def _handle_session_economics(self) -> None:
        """Serve deterministic completed-session economics without upstream I/O."""
        from tokenpak._paths import monitor_db
        from tokenpak.proxy.forecast_endpoint import (
            _build_session_economics_response,
            resolve_default_session_id,
        )
        from tokenpak.proxy.request_pipeline import _resolve_session_id

        def _send_err(
            message: str,
            *,
            status: int = 400,
            error_type: str = "invalid_request_error",
            retry_after: int | None = None,
        ) -> None:
            body = json.dumps(
                {"error": {"type": error_type, "message": message}},
                separators=(",", ":"),
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
            self.end_headers()
            self.wfile.write(body)

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            _send_err("Content-Length must be an integer")
            return
        raw_body = bytearray() if content_length > 0 else bytearray(b"{}")
        deadline = time.monotonic() + self._economics_body_seconds
        before = self.connection.gettimeout()
        try:
            while len(raw_body) < content_length:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise _ClientStalled
                self.connection.settimeout(left)
                piece = self.rfile.read1(min(content_length - len(raw_body), 65536))
                if not piece:
                    break
                raw_body += piece
        except _ClientStalled:
            if time.monotonic() < deadline:
                raise  # The general limit for clients has its own answer.
            self._send_policy_refusal(
                408, "request_timeout", "The request body did not arrive in time."
            )
            return
        finally:
            self.connection.settimeout(before)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            _send_err("Request body is not valid JSON")
            return
        if not isinstance(payload, dict):
            _send_err("Request body must be a JSON object")
            return

        body_session = payload.get("session_id", "")
        if not isinstance(body_session, str):
            _send_err("session_id must be a string when provided")
            return
        model_hint = payload.get("model", "")
        if not isinstance(model_hint, str):
            _send_err("model must be a string when provided")
            return

        header_session = _resolve_session_id(self.headers, "").strip()
        body_session = body_session.strip()
        if header_session and body_session and header_session != body_session:
            _send_err("session_id conflicts with the stable session header")
            return
        session_id = header_session or body_session

        # Optional frozen evaluation time. This is a deterministic-replay
        # surface: it changes only the clock the payload is evaluated at
        # (as_of, idle, freshness), never what the ledger contains. The
        # non-self-metering regression suite depends on it to prove that
        # reads across a process restart are value-identical.
        now_field = payload.get("now")
        frozen_now: datetime | None = None
        if now_field is not None:
            if not isinstance(now_field, str):
                _send_err("now must be an ISO-8601 timestamp string when provided")
                return
            try:
                frozen_now = datetime.fromisoformat(now_field.replace("Z", "+00:00"))
            except ValueError:
                _send_err("now must be an ISO-8601 timestamp string when provided")
                return
            if frozen_now.tzinfo is None:
                _send_err("now must include a timezone")
                return

        if not self._economics_slots.acquire(blocking=False):
            _send_err(
                "Other session-economics requests are still being computed. Try again later.",
                status=503,
                error_type="session_economics_busy",
                retry_after=5,
            )
            return
        try:
            db_path = monitor_db(mode="read")
            selection_note = ""
            if not session_id:
                # Proxy-owned default: latest completed non-empty ledger session.
                session_id, selection_note = resolve_default_session_id(db_path)

            try:
                economics = _build_session_economics_response(
                    session_id,
                    db_path,
                    model_hint=model_hint,
                    now=frozen_now,
                )
                response_body = economics.to_json().encode()
            except Exception:
                logger.exception("session-economics local ledger evaluation failed")
                _send_err(
                    "Session economics could not be computed from the local ledger",
                    status=500,
                    error_type="api_error",
                )
                return
        finally:
            self._economics_slots.release()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response_body)))
        if selection_note:
            # Provenance for the proxy-owned default-session selection rides
            # a header so the JSON body stays exactly the canonical contract.
            self.send_header("X-TokenPak-Session-Selection", selection_note)
        self.end_headers()
        self.wfile.write(response_body)

    def _send_json(self, data: object, status: int = 200) -> None:
        body = _json_output.dumps(data, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_app_endpoint_dispatch_error(self, exc: Exception) -> None:
        body = json.dumps(
            {
                "error": "app_endpoint_dispatch_failed",
                "detail": type(exc).__name__,
            }
        ).encode()
        try:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _dashboard_summary(self) -> dict[str, object]:
        from tokenpak.proxy._dashboard_summary import window_hours, window_totals

        ps = self._ps
        db_path = _handler_monitor_db_path(self)
        return window_totals(db_path, window_hours(self.path), ps.session["start_time"])

    def _handle_metrics_dashboard(self) -> None:
        """GET /metrics/dashboard — dashboard JSON with top-20 sessions panel.

        Returns a JSON object with a `sessions` array of the top 20 sessions
        by request count. Each entry contains the columns documented in
        Spec Component 11.
        """
        import sqlite3 as _sqlite3
        from contextlib import closing

        ps = self._ps
        monitor = ps.monitor
        db_path = monitor.db_path if monitor is not None else str(_paths.under("monitor.db"))

        sessions: list[dict[str, object]] = []
        try:
            with closing(_sqlite3.connect(str(db_path), timeout=3.0)) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.row_factory = _sqlite3.Row
                # Top 20 sessions by request count, with aggregated token/cost columns.
                # The condition for an answered request is ANSWERED in core/_ledger_rows.py.
                rows = conn.execute(f"""
                    SELECT
                        session_id,
                        {sum_sql("input_tokens", "NULL")} AS input_tokens,
                        {sum_sql("output_tokens", "NULL")} AS output_tokens,
                        {sum_sql("cache_read_tokens", "NULL")} AS cache_read_input_tokens,
                        {sum_sql("cache_creation_tokens", "NULL")} AS cache_creation_input_tokens,
                        {sum_sql("estimated_cost", "NULL")} AS cost,
                        COUNT(*)                    AS request_count,
                        MAX(attribution_source)     AS platform
                    FROM requests NOT INDEXED
                    WHERE session_id IS NOT NULL AND session_id != ''
                      AND (status_code IS NULL OR status_code BETWEEN 200 AND 299)
                    GROUP BY session_id
                    ORDER BY request_count DESC
                    LIMIT 20
                """).fetchall()  # nosec B608 - fixed column names

                # Single batched latency scan instead of 20 separate per-session scans.
                sids = [str(r["session_id"]) for r in rows]
                lat_by_sid: dict[str, list[int]] = {sid: [] for sid in sids}
                if sids:
                    for lr in conn.execute(
                        "SELECT session_id, latency_ms FROM requests "
                        "WHERE session_id IS NOT NULL AND latency_ms IS NOT NULL "
                        "AND (status_code IS NULL OR status_code BETWEEN 200 AND 299)"
                    ).fetchall():
                        sid_k = str(lr[0])
                        if sid_k in lat_by_sid:
                            lat_by_sid[sid_k].append(int(lr[1]))

                for row in rows:
                    sid = str(row["session_id"])
                    vals = sorted(lat_by_sid.get(sid, []))
                    if vals:
                        n = len(vals)
                        mid = n // 2
                        p50 = vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) // 2
                    else:
                        p50 = 0

                    sessions.append(
                        {
                            "session_id": sid,
                            "input_tokens": row["input_tokens"] or 0,
                            "output_tokens": row["output_tokens"] or 0,
                            "cache_read_input_tokens": row["cache_read_input_tokens"] or 0,
                            "cache_creation_input_tokens": row["cache_creation_input_tokens"] or 0,
                            "cost": round(row["cost"] or 0.0, 6),
                            "request_count": row["request_count"] or 0,
                            "latency_p50": p50,
                            "platform": row["platform"] or "unknown",
                        }
                    )
        except Exception as exc:
            import logging as _logging

            _logging.getLogger(__name__).warning("metrics/dashboard sessions query failed: %s", exc)

        # Last-24h original-vs-compressed totals for the compression chart.
        # Reuses Monitor.get_stats(), the same real-data path `tokenpak status`
        # already relies on — no separate computation invented for the
        # dashboard. Fails open to {"available": False} rather than a
        # fabricated zero when the monitor is disabled or the query errors.
        compression_window: dict[str, object] = {"available": False}
        try:
            if monitor is not None:
                window_stats = monitor.get_stats(hours=24)
                compression_window = {
                    "available": True,
                    "requests": window_stats.get("requests", 0) or 0,
                    "input_tokens": window_stats.get("input_tokens", 0) or 0,
                    "compressed_tokens": window_stats.get("compressed_tokens", 0) or 0,
                }
        except Exception as exc:
            import logging as _logging

            _logging.getLogger(__name__).warning(
                "metrics/dashboard window_24h query failed: %s", exc
            )

        self._send_json({"sessions": sessions, "window_24h": compression_window})


# ---------------------------------------------------------------------------
# Token helpers (lightweight, no heavy deps)
# ---------------------------------------------------------------------------


def _compute_stable_prefix_hash(body: bytes | None) -> str:
    """
    Compute a short SHA-256 hash of the stable system prefix.

    Used to populate X-Tokenpak-Cache-Prefix-Hash response header for
    determinism verification in integration tests and debug tooling.

    Returns a 16-char hex string, or "" if unavailable.
    """
    if not body:
        return ""
    try:
        import hashlib

        data = shared_json.read(body)
        system = data.get("system")
        if not system:
            return ""
        if isinstance(system, str):
            stable_text = system.strip()
        elif isinstance(system, list):
            from .prompt_builder import classify_system_blocks

            stable_blocks, _ = classify_system_blocks(system)
            stable_text = "\n".join(
                b.get("text", "")
                for b in stable_blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            return ""
        if not stable_text:
            return ""
        return hashlib.sha256(stable_text.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _estimate_tokens_from_body(body: bytes) -> int:
    try:
        data = shared_json.read(body)
        messages = data.get("messages")
        if not isinstance(messages, list):
            messages = data.get("input")
        if not isinstance(messages, list):
            messages = data.get("contents")
        if isinstance(messages, str):
            messages = [{"content": messages}]
        if not isinstance(messages, list):
            return len(body) // 4
        total = 0
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            content = msg.get("content", "")
            if not content:
                content = msg.get("parts", [])
            if isinstance(content, str):
                total += len(content) // 4
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and "text" in part:
                        total += len(part["text"]) // 4
        return total
    except Exception:
        return len(body) // 4


def _estimate_all_input(body: bytes, model: str, headers: Mapping[str, str]) -> tuple[int, int]:
    """The input as TokenPakGuard counts it, and the part that is most likely cached.

    For an answer without an input count. :func:`_estimate_tokens_from_body` has
    the text of the messages alone. This has the system text, the tools and their
    results too. The part that the provider counted for an earlier request is cached.
    """
    from .request_pipeline import _resolve_session_id
    from .tokenpak_guard.estimator import estimate
    from .tokenpak_guard.usage_anchor import project_or_none

    known = project_or_none(body, model, _resolve_session_id(headers, ""))
    result = estimate(body, model, projection=known)
    tokens = result.projected_input_tokens - result.unreadable_input_tokens
    return tokens, (known and known.counted_tokens) or 0


def _extract_response_usage(body: bytes) -> dict[str, object] | None:
    """Read a provider usage object from a response copy.

    Supports Anthropic/OpenAI's top-level ``usage``, Gemini's
    ``usageMetadata``, and the nested object used by Responses completion
    events. The supplied bytes are observation-only and are never rewritten.
    """
    try:
        data = json.loads(body)
        if not isinstance(data, Mapping):
            return None
        candidates: list[object] = [data.get("usage"), data.get("usageMetadata")]
        response = data.get("response")
        if isinstance(response, Mapping):
            candidates.extend((response.get("usage"), response.get("usageMetadata")))
        for candidate in candidates:
            if isinstance(candidate, Mapping):
                return {str(key): value for key, value in candidate.items()}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return None


def _mapping_int(data: Mapping[str, object], *names: str) -> int | None:
    for name in names:
        value = data.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _extract_response_tokens(body: bytes) -> int:
    usage = _extract_response_usage(body)
    if usage is None:
        return 0
    value = _mapping_int(
        usage,
        "output_tokens",
        "completion_tokens",
        "candidatesTokenCount",
        "candidates_token_count",
    )
    return value if value is not None else 0


def _has_token_counts(usage: Mapping[str, object] | None) -> bool:
    """Whether a provider usage object states both the input and the output."""
    return (
        usage is not None
        and _mapping_int(
            usage, "input_tokens", "prompt_tokens", "promptTokenCount", "prompt_token_count"
        )
        is not None
        and _mapping_int(
            usage,
            "output_tokens",
            "completion_tokens",
            "candidatesTokenCount",
            "candidates_token_count",
        )
        is not None
    )


def _extract_request_reasoning_effort(body: bytes | None) -> tuple[str, str]:
    """Return normalized and raw request-observed reasoning effort.

    Known client labels retain their exact meaning. Future labels remain in
    the raw field with explicit unrecognized provenance.

    A missing or empty request body (for example a zero-length-body POST to
    a model endpoint) carries no reasoning-effort signal and is treated the
    same as an empty JSON object would be: no normalized or raw value.
    """
    if not body:
        return "", ""
    try:
        data = shared_json.read(body)
        if not isinstance(data, Mapping):
            return "", ""
        candidates: list[object] = [data.get("reasoning_effort")]
        reasoning = data.get("reasoning")
        if isinstance(reasoning, Mapping):
            candidates.append(reasoning.get("effort"))
        output_config = data.get("output_config")
        if isinstance(output_config, Mapping):
            candidates.append(output_config.get("effort"))
        for value in candidates:
            if not isinstance(value, str):
                continue
            raw = value.strip()
            if raw:
                return (raw if raw in REASONING_EFFORTS else "", raw)
        return "", ""
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "", ""


def _provider_cache_observation(
    usage: Mapping[str, object] | None,
) -> tuple[int | None, int | None]:
    if usage is None:
        return None, None

    cache_read = _mapping_int(
        usage,
        "cache_read_input_tokens",
        "cachedContentTokenCount",
        "cached_content_token_count",
    )
    if cache_read is None:
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            cache_read = _mapping_int(details, "cached_tokens")
    return cache_read, _mapping_int(usage, "cache_creation_input_tokens")


def _provider_usage_observation(
    provider: str,
    usage: Mapping[str, object] | None,
    request_body: bytes | None,
) -> _ProviderUsageObservation:
    """Normalize one provider usage observation with explicit provenance."""
    from tokenpak.services.providers._registry import (
        get_input_tokens_include_cache,
        get_usage_parser,
    )

    record = get_usage_parser(provider)(usage)
    raw_source = record.get("usage_source")
    source = (
        raw_source
        if isinstance(raw_source, str)
        and raw_source in {"provider_usage_object", "estimated", "unavailable"}
        else "unavailable"
    )
    confidence = "high" if source == "provider_usage_object" else "unknown"

    raw_provider_effort = record.get("reasoning_effort")
    provider_effort = (
        raw_provider_effort
        if isinstance(raw_provider_effort, str) and raw_provider_effort in REASONING_EFFORTS
        else None
    )
    provider_effort_raw = usage.get("reasoning_effort") if usage is not None else None
    if isinstance(provider_effort_raw, str):
        provider_effort_raw = provider_effort_raw.strip()
    else:
        provider_effort_raw = None
    request_effort, request_effort_raw = _extract_request_reasoning_effort(request_body)
    if isinstance(provider_effort, str) and provider_effort:
        effort = provider_effort
        effort_source = "provider_usage_object"
        effort_raw = (
            provider_effort_raw
            if isinstance(provider_effort_raw, str) and provider_effort_raw
            else provider_effort
        )
    elif isinstance(provider_effort_raw, str) and provider_effort_raw:
        effort = ""
        effort_source = "provider_usage_object_unrecognized"
        effort_raw = provider_effort_raw
    elif request_effort:
        effort = request_effort
        effort_source = "request_body"
        effort_raw = request_effort_raw
    elif request_effort_raw:
        effort = ""
        effort_source = "request_body_unrecognized"
        effort_raw = request_effort_raw
    else:
        effort = ""
        effort_source = ""
        effort_raw = ""

    cache_read, cache_creation = _provider_cache_observation(usage)

    def optional_int(name: str) -> int | None:
        value = record.get(name)
        return (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        )

    usage_ref = record.get("provider_usage_ref")
    input_tokens_include_cache = get_input_tokens_include_cache(provider)
    return {
        "reasoning_tokens": optional_int("reasoning_tokens"),
        "visible_output_tokens": optional_int("visible_output_tokens"),
        "total_billable_tokens": optional_int("total_billable_tokens"),
        "reasoning_effort": effort,
        "reasoning_usage_source": source,
        "provider_usage_ref": usage_ref if isinstance(usage_ref, str) else "",
        "provider_input_tokens": optional_int("input_tokens"),
        "provider_input_tokens_include_cache": (
            input_tokens_include_cache if isinstance(input_tokens_include_cache, bool) else None
        ),
        "provider_output_tokens": optional_int("total_output_tokens"),
        "provider_cache_read_tokens": cache_read,
        "provider_cache_creation_tokens": cache_creation,
        "provider_usage_source": source,
        "provider_usage_confidence": confidence,
        "reasoning_effort_source": effort_source,
        "reasoning_effort_raw": effort_raw,
    }


def _safe_provider_usage_observation(
    provider: str,
    usage: Mapping[str, object] | None,
    request_body: bytes | None,
) -> _ProviderUsageObservation:
    """Return an observation while containing third-party parser failures."""
    try:
        return _provider_usage_observation(provider, usage, request_body)
    except Exception as exc:
        logger.warning(
            "provider usage parser failed; usage marked unavailable",
            extra={"provider": provider, "error_type": type(exc).__name__},
        )
        return _provider_usage_observation("unknown", None, request_body)


class _CostObservation(TypedDict):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_basis: str
    pricing_source: str


def _cost_observation(
    *,
    provider: str,
    model: str,
    status_code: int,
    usage: _ProviderUsageObservation,
    fallback_input_tokens: int,
    fallback_output_tokens: int,
    fallback_cache_read_tokens: int,
    fallback_cache_creation_tokens: int,
) -> _CostObservation:
    """Choose priced token counts and label every inference boundary."""
    from tokenpak.services.providers._registry import get_cost_policy

    provider_input = usage["provider_input_tokens"]
    input_includes_cache = usage["provider_input_tokens_include_cache"]
    provider_output = usage["provider_output_tokens"]
    provider_cache_read = usage["provider_cache_read_tokens"]
    provider_cache_creation = usage["provider_cache_creation_tokens"]

    provider_counts_observed = usage["provider_usage_source"] == "provider_usage_object"
    use_provider_input = (
        provider_counts_observed and provider_input is not None and input_includes_cache is not None
    )
    cache_read = (
        provider_cache_read if provider_cache_read is not None else fallback_cache_read_tokens
    )
    cache_creation = (
        provider_cache_creation
        if provider_cache_creation is not None
        else fallback_cache_creation_tokens
    )
    if use_provider_input and provider_input is not None:
        priced_input = provider_input
        if input_includes_cache is False:
            priced_input += cache_read + cache_creation
    else:
        priced_input = fallback_input_tokens
    priced_output = (
        provider_output
        if provider_counts_observed and provider_output is not None
        else fallback_output_tokens
    )

    cost_policy = get_cost_policy(provider)
    if status_code != 200:
        cost_basis = "non_success_cost_unmeasured"
        pricing_source = "unknown"
    elif cost_policy == "subscription_billed_unknown":
        # Subscription entitlement does not expose a per-request billed USD
        # amount. Keep the API-equivalent estimate out of exact-spend claims.
        cost_basis = "subscription_billed_cost_unknown"
        pricing_source = "unknown"
    elif cost_policy == "route_unknown":
        cost_basis = "route_cost_unknown"
        pricing_source = "unknown"
    else:
        observed_parts = sum(
            value is not None
            for value in (
                provider_input
                if provider_counts_observed and input_includes_cache is not None
                else None,
                provider_output if provider_counts_observed else None,
                provider_cache_read,
                provider_cache_creation,
            )
        )
        cost_basis = (
            "provider_usage_rate_estimate"
            if use_provider_input and provider_output is not None
            else "mixed_usage_rate_estimate"
            if observed_parts
            else "local_usage_rate_estimate"
        )
        try:
            from tokenpak.models import get_pricing

            pricing = get_pricing(model)
            raw_source = pricing.source if pricing is not None else "unknown"
            pricing_source = (
                raw_source if raw_source in {"seed", "discovered", "inferred"} else "unknown"
            )
        except Exception as exc:
            logger.warning(
                "pricing provenance lookup failed; source marked unknown",
                extra={"model": model, "error_type": type(exc).__name__},
            )
            pricing_source = "unknown"

    return {
        "input_tokens": max(0, priced_input),
        "output_tokens": max(0, priced_output),
        "cache_read_tokens": max(0, cache_read),
        "cache_creation_tokens": max(0, cache_creation),
        "cost_basis": cost_basis,
        "pricing_source": pricing_source,
    }


def _extract_response_stop_reason(body: bytes) -> str:
    """Read ``stop_reason`` from a non-streaming response JSON copy.

    Read-only observation for telemetry (the original response bytes are
    forwarded unmodified). Returns '' when absent or unparseable - never
    fabricated. Distinguishes refusals returned as HTTP 200 (e.g.
    ``stop_reason: "refusal"``) from successful completions on receipt rows.
    """
    try:
        value = json.loads(body).get("stop_reason")
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# ProxyServer — public API
# ---------------------------------------------------------------------------


def auto_detect_upstream(request_headers: Mapping[str, str]) -> str:
    """
    Detect target upstream from request headers.

    Supports zero-config mode: when no explicit provider URL is configured,
    this function uses request headers to identify the intended LLM provider
    and route to the correct upstream.

    Header priority:
    1. Authorization: Bearer sk-ant-* → Anthropic
    2. Authorization: Bearer sk-* (non-Anthropic) → OpenAI
    3. x-goog-api-key → Google
    4. anthropic-* headers → Anthropic
    5. Default → Anthropic (most common reverse-proxy use case)

    Args:
        request_headers: Dictionary of HTTP request headers (case-insensitive lookup)

    Returns:
        Upstream provider base URL

    Examples:
        >>> auto_detect_upstream({"authorization": "Bearer sk-ant-abc123"})
        'https://api.anthropic.com'

        >>> auto_detect_upstream({"authorization": "Bearer sk-openai-xyz"})
        'https://api.openai.com'

        >>> auto_detect_upstream({"x-goog-api-key": "AIza..."})
        'https://generativelanguage.googleapis.com'
    """
    # Case-insensitive header lookup
    lower_headers = {k.lower(): v for k, v in request_headers.items()}

    # Check Authorization header
    auth = lower_headers.get("authorization", "").lower()

    # Anthropic token pattern: sk-ant-*
    if auth.startswith("bearer sk-ant-"):
        return "https://api.anthropic.com"

    # OpenAI token pattern: sk-* (but not sk-ant-*)
    if auth.startswith("bearer sk-"):
        return "https://api.openai.com"

    # Google API key
    if "x-goog-api-key" in lower_headers:
        return "https://generativelanguage.googleapis.com"

    # Anthropic-specific headers (x-api-key, anthropic-version, etc)
    if "x-api-key" in lower_headers or "anthropic-version" in lower_headers:
        return "https://api.anthropic.com"

    # Default to Anthropic (most common reverse-proxy use case)
    return "https://api.anthropic.com"


class _AsyncBackgroundTaskThread:
    """Host asyncio-native background tasks on a dedicated loop/thread.

    ``ProxyServer`` is thread-based and owns no event loop of its own, but
    ``BackgroundOAuthRefresher`` and ``BackgroundCooldownClearer`` are
    asyncio-native (``asyncio.create_task`` / ``asyncio.Event``) — the same
    two components ``server_async.py``'s ASGI lifespan starts on its own
    loop. This runs exactly one loop in exactly one thread to host them and
    defers all refresh/clear logic to those existing single-owner
    components; it is a transport for their lifecycle, not a second
    implementation of it.
    """

    def __init__(self, tasks: list[Any]) -> None:
        self._tasks = tasks
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None

    @property
    def thread_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, timeout: float = 5.0) -> None:
        """Start the loop thread and every task (idempotent; no-op if empty)."""
        if not self._tasks or self.thread_alive:
            return
        self._ready.clear()
        self._start_error = None
        thread = threading.Thread(
            target=self._run,
            name="tokenpak-oauth-refresher",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        self._ready.wait(timeout=timeout)
        if self._start_error is not None:
            err, self._start_error = self._start_error, None
            raise err

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            for task in self._tasks:
                loop.run_until_complete(task.start())
        except BaseException as exc:  # noqa: BLE001 - surfaced to start()
            self._start_error = exc
            self._ready.set()
            loop.close()
            self._loop = None
            return
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def stop(self, timeout: float = 10.0) -> None:
        """Signal every task to stop and join the loop thread (idempotent)."""
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None:
            return

        async def _stop_all() -> None:
            for task in self._tasks:
                await task.stop()

        try:
            future = asyncio.run_coroutine_threadsafe(_stop_all(), loop)
            future.result(timeout=timeout)
        except Exception as exc:
            logger.warning("[tokenpak] OAuth/cooldown background task stop error: %s", exc)
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        thread.join(timeout=timeout)
        self._thread = None
        self._loop = None


def _handler_monitor_db_path(handler: object) -> str:
    """Resolve the active monitor DB for a proxy handler or standalone direct-handler fixture."""
    ps = getattr(handler, "_ps", None)
    if ps is not None:
        return ps._active_monitor_db_path()
    monitor = getattr(handler, "monitor", None)
    if monitor is not None and getattr(monitor, "db_path", None) is not None:
        return str(monitor.db_path)
    from tokenpak.proxy import config as _proxy_cfg

    return str(_proxy_cfg.MONITOR_DB)


class ProxyServer:
    """
    TokenPak HTTP proxy server.

    Parameters
    ----------
    host : str
        Bind host (default "127.0.0.1").
    port : int
        Bind port (default from TOKENPAK_PORT env var or 8766).
    compilation_mode : str
        "strict" | "hybrid" | "aggressive"
    request_hook : callable, optional
        Called for each intercepted request before forwarding.
        Signature: (body: bytes, model: str, trace: PipelineTrace | None)
                    -> (body, sent_tokens, raw_tokens, protected_tokens)
    intercept_hosts : set of str, optional
        Override for the module-level ``INTERCEPT_HOSTS`` used to gate
        ``should_log`` in ``_proxy_to_inner``. Defaults to ``None``, which
        preserves the real global set. This is the injection seam for
        callers (tests, isolated embedding contexts) that need this
        instance to intercept hosts the global registry does not know
        about — pass the set explicitly rather than monkeypatching the
        module attribute.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int | None = None,
        compilation_mode: str | None = None,
        request_hook: RequestHook | None = None,
        shutdown_timeout: float | None = None,
        intercept_hosts: set[str] | None = None,
    ) -> None:
        from .tokenpak_guard.serving_basis import capture_serving_basis

        # Below warning, these write the address with its query and each header into the log.
        for library in map(logging.getLogger, ("httpx", "httpcore", "hpack")):
            library.setLevel(max(library.getEffectiveLevel(), logging.WARNING))
        # Capture new accounting-mode intent before a listener, pool or worker
        # can exist. File basis changes require a new serving generation.
        self._guard_serving_basis = capture_serving_basis()
        self.host = host
        self._intercept_hosts = intercept_hosts
        self.port = int(os.environ.get("TOKENPAK_PORT", "8766")) if port is None else port
        from tokenpak.proxy.config import env_or_profile as _env_or_profile

        # Resolve through the profile, not os.environ alone: a caller can
        # construct ProxyServer directly without passing an entrypoint that
        # publishes the profile, and then silently got "hybrid".
        self.compilation_mode = compilation_mode or _env_or_profile("TOKENPAK_MODE", "hybrid")
        self.shutdown_timeout: float = (
            shutdown_timeout
            if shutdown_timeout is not None
            else float(os.environ.get("TOKENPAK_SHUTDOWN_TIMEOUT", "30"))
        )
        # Graceful shutdown coordinator
        self.shutdown = GracefulShutdown()
        self.local_work = LocalWork()
        # Explicit opt-in guard. Configuration is parsed during construction,
        # but its thread starts only after the listener binds successfully.
        self._memory_guard = _create_memory_guard()
        self._memory_guard_configuration = _memory_guard_configuration_status()
        self._stop_lock = threading.Lock()
        self._signal_stop_thread: threading.Thread | None = None
        self._lifecycle_state = "created"

        # Connection pool — shared across all handler threads
        self._connection_pool = ConnectionPool(PoolConfig.from_env())

        # Auto-wire the capsule builder hook.  When TOKENPAK_CAPSULE_BUILDER=0
        # (the default) the hook is a no-op, so this is safe for all deployments.
        # If a caller supplies their own request_hook it is chained *after* the
        # capsule stage so they still see the (potentially compressed) body.
        try:
            from .capsule_integration import get_capsule_request_hook

            self.request_hook: RequestHook | None = get_capsule_request_hook(base_hook=request_hook)
        except Exception:  # pragma: no cover — import failure falls back gracefully
            self.request_hook = request_hook

        from tokenpak.proxy.config import (
            CUSTOM_PROVIDER_CONFIGURED_COUNT,
            CUSTOM_PROVIDER_HOSTS,
            CUSTOM_PROVIDER_REGISTERED_COUNT,
            CUSTOM_PROVIDER_ROUTES,
            REGISTERED_CUSTOM_PROVIDERS,
            env_provider_upstream_overrides,
        )

        _env_upstream_urls = env_provider_upstream_overrides()
        _router_urls = dict(CUSTOM_PROVIDER_ROUTES)
        _router_urls.update(_env_upstream_urls)
        self.router = ProviderRouter(
            custom_urls=_router_urls,
            custom_hosts=dict(CUSTOM_PROVIDER_HOSTS),
        )
        if _env_upstream_urls and self._intercept_hosts is None:
            _extra_hosts = {
                host for url in _env_upstream_urls.values() if (host := normalize_hostname(url))
            }
            if _extra_hosts:
                self._intercept_hosts = set(INTERCEPT_HOSTS) | _extra_hosts
        self.named_routes = _named_routes.NamedRoutes(REGISTERED_CUSTOM_PROVIDERS, self.router)
        self.model_gateway = _model_gateway.ModelGateway(
            _model_gateway.configured_models(),
            self.named_routes,
            self.router,
            REGISTERED_CUSTOM_PROVIDERS,
        )
        self.custom_provider_configured_count = CUSTOM_PROVIDER_CONFIGURED_COUNT
        self.custom_provider_registered_count = CUSTOM_PROVIDER_REGISTERED_COUNT
        self._custom_provider_credentials = {
            f"custom-{provider.name}": provider for provider in REGISTERED_CUSTOM_PROVIDERS
        }
        self.trace_storage = TraceStorage(max_traces=50)
        self.session_filter = SessionFilter()
        self.session: _SessionState = _new_session()
        self._session_lock = threading.Lock()
        self._guard_snapshot_owner_id = uuid.uuid4().hex
        self._last_request: dict[str, object] | None = None
        self._last_lock = threading.Lock()
        self._server: _ThreadedHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._admission_limit = max(1, int(os.environ.get("TOKENPAK_MANAGED_ADMISSION", "16")))
        self._admission = threading.BoundedSemaphore(self._admission_limit)
        self._admission_rejected = 0
        # Managed background-agent parallel-execution gate. The admission
        # lease above bounds how many managed connections the listener holds
        # at once; this gate bounds how many of those run in parallel
        # (default 2), queueing the rest FIFO. The queue depth is the lease
        # headroom, so total held managed connections never exceed the lease.
        from tokenpak.proxy.admission import AgentConcurrencyGate, resolve_agent_concurrency

        self._agent_gate: AgentConcurrencyGate | None
        _gate_cap, _gate_source = resolve_agent_concurrency()
        if _gate_cap is None:
            self._agent_gate = None  # explicit operator opt-out (env off)
        else:
            self._agent_gate = AgentConcurrencyGate(
                _gate_cap,
                max_queue=max(0, self._admission_limit - _gate_cap),
                degraded_probe=self._agent_gate_degraded,
                source=_gate_source,
            )
        # Rolling window of per-request compression ratios (last 100)
        self._compression_ratios: deque[float] = deque(maxlen=100)
        self._compression_lock = threading.Lock()
        # Per-session cached-prefix state for prefix-aware cache-miss
        # attribution (telemetry only). session_id -> (fingerprint, id_hashes).
        # Bounded LRU; never holds raw prompt content (hashes/fingerprints only).
        self._cache_prefix_state: OrderedDict[str, tuple[str, frozenset[str]]] = OrderedDict()
        self._cache_prefix_lock = threading.Lock()
        # Per-session read-only execution receipts (cache window + connection class;
        # never holds credential values).
        self._session_receipts: OrderedDict[str, RouteExecutionReceipt] = OrderedDict()
        self._session_receipt_lock = threading.Lock()
        self.last_execution_receipt: RouteExecutionReceipt | None = None
        # Compression telemetry — writes events to ~/.tokenpak/compression_events.jsonl
        self.compression_stats = CompressionStats()

        # SQLite request ledger — resolved via _paths.monitor_db(mode="write").
        # Powers `tokenpak status`, `savings`, dashboards. Async write queue keeps
        # per-request cost <0.1ms. Fail-open: any DB error never breaks the proxy.
        self.monitor: _DbMonitor | None = None
        self._ledger_fault: Exception | None = None  # Why ``monitor`` is None.
        self._ledger_doubt: Path | None = None  # An unreadable file that can be the current one.
        self._ledger_lock = threading.RLock()
        # An open can wait for the database. No request may wait for that, so it has its own lock.
        self._ledger_open_lock = threading.Lock()
        self._ledger_wait_ended = threading.Event()
        problem = self._open_ledger()
        if problem:
            logger.warning(
                "The request ledger cannot be opened (%s). TokenPak does not record "
                "requests until this works. It tries again every %d seconds.",
                problem,
                _LEDGER_RETRY_S,
            )

        # Native-OAuth token refresh + cooldown auto-clear. Mirrors the two
        # background tasks server_async.py's ASGI lifespan starts on its own
        # event loop (BackgroundOAuthRefresher / BackgroundCooldownClearer) —
        # same single-owner components, same config keys — so this
        # thread-based entrypoint stops silently dropping them. Config is
        # resolved now (construction), matching the memory guard above; the
        # background thread itself starts only once the listener binds
        # successfully, in start().
        self._oauth_background_tasks: list[Any] = []
        try:
            from tokenpak.core.config import get_config

            auth_cfg = get_config().get("auth", {})
            if not isinstance(auth_cfg, dict):
                auth_cfg = {}
            if auth_cfg.get("auto_clear_cooldowns", True):
                from tokenpak.core.auth.cooldown_manager import BackgroundCooldownClearer

                self._oauth_background_tasks.append(
                    BackgroundCooldownClearer(interval=60, enabled=True)
                )
            if auth_cfg.get("oauth_auto_refresh", True):
                from tokenpak.core.auth.oauth_manager import BackgroundOAuthRefresher

                self._oauth_background_tasks.append(
                    BackgroundOAuthRefresher(interval=300, enabled=True)
                )
        except Exception:
            logger.warning(
                "ProxyServer: could not configure OAuth/cooldown background tasks",
                exc_info=True,
            )
            self._oauth_background_tasks = []
        self._oauth_refresher_thread = _AsyncBackgroundTaskThread(self._oauth_background_tasks)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, blocking: bool = True) -> None:
        """Start the proxy server."""
        self._start(blocking)

    #: Shows `tokenpak cleanup` that a proxy uses this home.
    _home_sign: _running_proxy.Sign | None = None
    _home_sign_lock = threading.Lock()

    def _start(self, blocking: bool, on_listening: Callable[[], None] | None = None) -> None:
        """Start, and call *on_listening* when the port is ours, before the first request."""
        with self._home_sign_lock:
            first = self._home_sign is None  # A second start must not end the sign of the first.
            if first:
                self._home_sign = _running_proxy.hold()
        try:
            self._start_listener(blocking, on_listening)
        finally:
            if first:
                self._end_home_sign()

    def _end_home_sign(self) -> None:
        """End the sign, unless the listener is still there."""
        with self._home_sign_lock:  # A stop and the end of a start can both come here.
            if self._server is None and self._home_sign is not None:
                self._home_sign.end()
                self._home_sign = None

    def _start_listener(self, blocking: bool, on_listening: Callable[[], None] | None) -> None:
        previous_signal_handlers: dict[int, Any] = {}

        def _restore_start_signals() -> None:
            for signum, previous in previous_signal_handlers.items():
                try:
                    signal.signal(signum, previous)
                except (OSError, RuntimeError, ValueError):
                    pass

        # Serialize bind/guard/thread setup with stop(). The lock is released
        # before a blocking serve loop so a signal-owned stop thread can run.
        with self._stop_lock:
            if self._lifecycle_state != "created":
                raise RuntimeError(
                    f"proxy server is single-use and cannot start from "
                    f"{self._lifecycle_state!r} state"
                )
            self._lifecycle_state = "starting"

            try:
                if blocking and threading.current_thread() is threading.main_thread():
                    for signum in (signal.SIGTERM, signal.SIGINT):
                        previous_signal_handlers[signum] = signal.getsignal(signum)
                        signal.signal(signum, self._handle_signal)
                    on_stop_request(lambda: self._stop_in_background("stop request"))
                _all_ok, _warnings = run_startup_checks(self.port)
                if _warnings:
                    report = format_startup_report(_warnings, _all_ok)
                    print(report)
                    for warning in _warnings:
                        get_degradation_tracker().record(
                            DegradationEventType.STARTUP_WARNING,
                            warning,
                            recovered=_all_ok,
                        )
                # Durable-ledger recovery pass — runs before the listener
                # accepts any connection. Any row still "in_flight" here
                # belongs to a process other than this one (this process
                # has not yet dispatched a single upstream call), so it can
                # only mean that a prior process died mid-request. Each
                # such row is marked failed so the client's next retry with
                # the same tip_plan_id gets an explicit signal instead of a
                # bare connection reset repeated indefinitely.
                try:
                    _recovered_plans = _execution_ledger_recover_orphaned_plans()
                except Exception:
                    _recovered_plans = []
                if _recovered_plans:
                    print(
                        f"TokenPak: recovered {len(_recovered_plans)} "
                        "in-flight execution plan(s) interrupted by a "
                        "previous proxy restart."
                    )
                _erase_expired_holds()
                _estimate_pairs.forget_old()
                _warn_of_unknown_reroute_mode()
                server = _ThreadedHTTPServer((self.host, self.port), _ProxyHandler)
            except Exception:
                self._lifecycle_state = "start_failed"
                _restore_start_signals()
                raise
            server.proxy_server = self  # inject back-reference
            self._server = server
            if self.port == 0:
                self.port = server.server_address[1]

            try:
                if self._memory_guard is not None:
                    self._memory_guard.start()
                if on_listening is not None:
                    on_listening()
            except Exception:
                # An explicitly enabled guard is enforcement, not telemetry.
                # Roll back even a partially-started custom implementation and
                # never leave its listener live.
                self._lifecycle_state = "start_failed"
                _restore_start_signals()
                try:
                    if self._memory_guard is not None:
                        self._memory_guard.stop()
                except Exception as cleanup_exc:
                    self._lifecycle_state = "start_cleanup_failed"
                    print(
                        f"TokenPak: MemoryGuard startup cleanup error: {cleanup_exc}",
                        flush=True,
                    )
                try:
                    server.server_close()
                except Exception as cleanup_exc:
                    self._lifecycle_state = "start_cleanup_failed"
                    print(
                        f"TokenPak: listener startup cleanup error: {cleanup_exc}",
                        flush=True,
                    )
                else:
                    self._server = None
                raise

            # Native-OAuth refresh + cooldown auto-clear. Best-effort, unlike
            # the memory guard above: get_expiring_profiles() always returns
            # empty today (no login flow populates auth-profiles.json yet),
            # so a failure here changes no live behavior — it only closes the
            # gap for when native OAuth login ships. Never let it block or
            # roll back an already-bound listener.
            if self.monitor is None:
                self._ledger_wait_ended.clear()
                threading.Thread(
                    target=self._wait_for_ledger, name="tokenpak-ledger-retry", daemon=True
                ).start()

            try:
                self._oauth_refresher_thread.start()
            except Exception as exc:
                print(
                    f"TokenPak: OAuth/cooldown background thread start error (non-fatal): {exc}",
                    flush=True,
                )

            if not blocking:
                server_thread = threading.Thread(
                    target=server.serve_forever,
                    name="tokenpak-proxy-server",
                    daemon=True,
                )
                self._server_thread = server_thread
                try:
                    server_thread.start()
                except Exception:
                    self._server_thread = None
                    self._lifecycle_state = "start_failed"
                    _restore_start_signals()
                    try:
                        if self._memory_guard is not None:
                            self._memory_guard.stop()
                    except Exception as cleanup_exc:
                        self._lifecycle_state = "start_cleanup_failed"
                        print(
                            f"TokenPak: proxy startup cleanup error: {cleanup_exc}",
                            flush=True,
                        )
                    try:
                        server.server_close()
                    except Exception as cleanup_exc:
                        self._lifecycle_state = "start_cleanup_failed"
                        print(
                            f"TokenPak: listener startup cleanup error: {cleanup_exc}",
                            flush=True,
                        )
                    else:
                        self._server = None
                    raise
                self._lifecycle_state = "running"
                return

            self._lifecycle_state = "running"

        try:
            for startup_message in (
                f"TokenPak proxy listening on {self.host}:{self.port} [{self.compilation_mode}]",
                "  ✓ Zero-config mode enabled (auto-detecting upstream from request headers)",
                "  ✓ Custom providers: "
                f"{self.custom_provider_registered_count}/"
                f"{self.custom_provider_configured_count} registered",
            ):
                try:
                    print(startup_message)
                except Exception:
                    # A closed supervising terminal must not strand an owned
                    # listener before serve_forever has entered.
                    pass
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass  # SIGINT handled via _handle_signal → stop()
        finally:
            # Signal-install and serve-loop failures share the same owned cleanup.
            if self._server is not None:
                self.stop()
            _restore_start_signals()

    def _handle_signal(self, signum: int, frame: FrameType | None) -> None:
        """Signal handler for SIGTERM/SIGINT — triggers graceful shutdown."""
        self._stop_in_background("SIGTERM" if signum == signal.SIGTERM else "SIGINT")

    def _stop_in_background(self, reason: str) -> None:
        try:
            print(
                f"\nTokenPak: {reason} received — starting graceful shutdown "
                f"(drain timeout: {self.shutdown_timeout:.0f}s)...",
                flush=True,
            )
        except (OSError, ValueError):
            # The program that read our output has ended. The stop goes on.
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        # Run stop() in a background thread so the signal handler returns quickly
        if self._signal_stop_thread is not None and self._signal_stop_thread.is_alive():
            return

        def _signal_stop() -> None:
            try:
                self.stop()
            finally:
                self._signal_stop_thread = None

        stop_thread = threading.Thread(
            target=_signal_stop,
            name="tokenpak-proxy-signal-stop",
            daemon=True,
        )
        self._signal_stop_thread = stop_thread
        stop_thread.start()

    def _record_execution_receipt(self, receipt: RouteExecutionReceipt) -> None:
        """Store the latest read-only per-session execution receipt in memory."""
        with self._session_receipt_lock:
            self.last_execution_receipt = receipt
            if receipt.session_id:
                self._session_receipts[receipt.session_id] = receipt
                self._session_receipts.move_to_end(receipt.session_id)
                while len(self._session_receipts) > 512:
                    self._session_receipts.popitem(last=False)

    def get_session_receipt(self, session_id: str) -> RouteExecutionReceipt | None:
        """Return the latest read-only execution receipt for *session_id*, if any."""
        with self._session_receipt_lock:
            return self._session_receipts.get(session_id)

    def stop(self) -> None:
        """Serialize repeated/concurrent stop calls around the owned lifecycle."""
        with self._stop_lock:
            try:
                self._stop_locked()
            finally:
                self._end_home_sign()

    def _stop_locked(self) -> None:
        """
        Gracefully shut down the proxy server.

        Sequence:
          1. Stop accepting new requests (return 503 for any new proxied calls)
          2. Stop and join the MemoryGuard
          3. Drain in-flight requests (up to ``shutdown_timeout`` seconds)
          4. Flush telemetry buffer to disk
          5. Close the HTTP connection pool
          6. Stop, close, and join the HTTP server
        """
        guard_error: Exception | None = None
        prior_state = self._lifecycle_state
        self._lifecycle_state = "stopping"

        # Stop the OAuth/cooldown background thread first and unconditionally.
        # It is idempotent (a no-op if never started) and touches none of the
        # request-path state the branches below reason about, so it is safe
        # to retire here regardless of which shutdown branch runs next.
        self._ledger_wait_ended.set()
        try:
            self._oauth_refresher_thread.stop()
        except Exception as exc:
            print(
                f"TokenPak: OAuth/cooldown background thread stop error (non-fatal): {exc}",
                flush=True,
            )

        # A startup rollback may retain a listener solely because close failed.
        # It was never served, so retry close directly rather than calling
        # HTTPServer.shutdown(), which requires a live serve_forever loop.
        if prior_state == "start_cleanup_failed" and self._server is not None:
            if self._memory_guard is not None:
                try:
                    self._memory_guard.stop()
                except Exception as exc:
                    guard_error = exc
            try:
                self._server.server_close()
            except Exception as exc:
                if guard_error is None:
                    guard_error = exc
            else:
                self._server = None
            try:
                self._connection_pool.close()
            except Exception:
                pass
            self._lifecycle_state = "stopped" if guard_error is None else "start_cleanup_failed"
            if guard_error is not None:
                raise guard_error
            return

        # Never started (or already stopped): nothing is in flight, so just
        # stop any partially-started guard, release pool resources, and return.
        # For a RUNNING server the pool
        # must NOT be closed here — closing it before the drain below kills
        # every in-flight request's upstream connection, turning a graceful
        # SIGTERM into a mid-stream connection reset for every active
        # request. The pool is closed at step 4, after the drain completes.
        if self._server is None:
            if self._memory_guard is not None:
                try:
                    self._memory_guard.stop()
                except Exception as exc:
                    guard_error = exc
            if self._connection_pool is not None:
                try:
                    self._connection_pool.close()
                except Exception:
                    pass
            if guard_error is not None:
                self._lifecycle_state = "stop_failed"
                raise guard_error
            self._lifecycle_state = "stopped"
            return

        # ── Step 1: Stop accepting new proxy requests ─────────────────────
        self.shutdown.begin()
        print("TokenPak: shutdown step 1/6 — rejecting new requests (503)", flush=True)

        # ── Step 2: Stop MemoryGuard before request/cache teardown ───────────
        if self._memory_guard is not None:
            print("TokenPak: shutdown step 2/6 — stopping MemoryGuard...", flush=True)
            try:
                self._memory_guard.stop()
                print("TokenPak: shutdown step 2/6 — MemoryGuard stopped ✓", flush=True)
            except Exception as exc:
                guard_error = exc
                print(
                    f"TokenPak: shutdown step 2/6 — MemoryGuard stop error: {exc}",
                    flush=True,
                )

        # ── Step 3: Drain in-flight requests ──────────────────────────────
        in_flight = self.shutdown.in_flight_count()
        if in_flight > 0:
            print(
                f"TokenPak: shutdown step 3/6 — draining {in_flight} in-flight request(s) "
                f"(timeout: {self.shutdown_timeout:.0f}s)...",
                flush=True,
            )
        else:
            print("TokenPak: shutdown step 3/6 — no in-flight requests, proceeding", flush=True)

        drained = self.shutdown.wait_for_drain(timeout=self.shutdown_timeout)
        if not drained:
            remaining = self.shutdown.in_flight_count()
            print(
                f"TokenPak: shutdown drain timed out after {self.shutdown_timeout:.0f}s "
                f"({remaining} request(s) still active — forcing close)",
                flush=True,
            )
        else:
            print("TokenPak: shutdown step 3/6 — all requests drained ✓", flush=True)

        # ── Step 4: Flush telemetry buffer to disk ─────────────────────────
        print("TokenPak: shutdown step 4/6 — flushing telemetry...", flush=True)
        try:
            self._flush_telemetry()
            print("TokenPak: shutdown step 4/6 — telemetry flushed ✓", flush=True)
        except Exception as exc:
            print(
                f"TokenPak: shutdown step 4/6 — telemetry flush error (non-fatal): {exc}",
                flush=True,
            )

        # ── Step 5: Close HTTP connection pool ────────────────────────────
        print("TokenPak: shutdown step 5/6 — closing connection pool...", flush=True)
        try:
            self._connection_pool.close()
            print("TokenPak: shutdown step 5/6 — connection pool closed ✓", flush=True)
        except Exception as exc:
            print(f"TokenPak: shutdown step 5/6 — pool close error (non-fatal): {exc}", flush=True)

        # ── Step 6: Stop HTTP server and release its listener ──────────────
        print("TokenPak: shutdown step 6/6 — stopping HTTP server...", flush=True)
        srv = self._server
        server_thread = self._server_thread
        server_error: Exception | None = None
        try:
            srv.shutdown()
        except Exception as exc:
            server_error = exc
        try:
            srv.server_close()
        except Exception as exc:
            if server_error is None:
                server_error = exc
        try:
            if server_thread is not None and server_thread is not threading.current_thread():
                server_thread.join(timeout=5.0)
                if server_thread.is_alive():
                    raise RuntimeError("proxy server thread did not stop within 5 seconds")
            if server_thread is None or not server_thread.is_alive():
                self._server_thread = None
        except Exception as exc:
            if server_error is None:
                server_error = exc

        if server_error is None:
            self._server = None
            print("TokenPak: shutdown step 6/6 — HTTP server stopped ✓", flush=True)
        else:
            print(f"TokenPak: shutdown step 6/6 — server stop error: {server_error}", flush=True)
            if guard_error is None:
                guard_error = server_error

        print("TokenPak: graceful shutdown complete.", flush=True)
        if guard_error is not None:
            self._lifecycle_state = "stop_failed"
            raise guard_error
        self._lifecycle_state = "stopped"

    def _open_ledger(self, *, preserve_on_error: bool = False) -> str:
        """Open the request ledger. Return the problem, or an empty text."""
        with self._ledger_open_lock:
            try:
                from tokenpak import _paths
                from tokenpak.proxy import config as _proxy_cfg

                if "MONITOR_DB" in _proxy_cfg.__dict__:
                    # Explicit override patched directly on proxy.config (for example in tests).
                    db_path = str(_proxy_cfg.__dict__["MONITOR_DB"])
                    doubt = _paths._doubtful_monitor_db()
                else:
                    # Resolve write target and any earlier unreadable candidate atomically in ONE pass.
                    target, doubt = _paths._resolve_monitor_db_for_write()
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    db_path = str(target)
                monitor = _DbMonitor(db_path)
            except Exception as exc:
                with self._ledger_lock:
                    keep_fallback = preserve_on_error or (
                        self.monitor is not None and self._ledger_doubt is not None
                    )
                    if not keep_fallback:
                        self.monitor = None
                        self._ledger_fault = exc
                        self._ledger_doubt = None
                return str(exc) or type(exc).__name__
            with self._ledger_lock:
                self.monitor = monitor
                self._ledger_fault = None
                self._ledger_doubt = doubt
        if doubt is not None:
            logger.warning(
                "The usage database %s cannot be read. TokenPak records in %s, and requests "
                "with a session cap or rolling cap that you set are refused.",
                doubt,
                monitor.db_path,
            )
        return ""

    def _recheck_ledger(self) -> None:
        """Choose the ledger again when the unreadable file is repaired or gone."""
        from tokenpak import _paths

        with self._ledger_lock:
            doubt = self._ledger_doubt
        if doubt and not _paths._is_unreadable_monitor_db(doubt):
            self._open_ledger(preserve_on_error=True)

    def _ledger_snapshot(self) -> tuple[str | None, Callable[[], Exception | None]]:
        """Capture an immutable (ledger_path, recording_fault_fn) snapshot for ONE request.

        Binds the request's ledger path and any uncertainty/open fault at request start
        so concurrent ledger recovery on another request cannot clear ``_ledger_doubt``
        while this request still points at a fallback ledger.
        """
        with self._ledger_lock:
            db_path = getattr(self.monitor, "db_path", None)
            ledger_fault = self._ledger_fault
            ledger_doubt = self._ledger_doubt

        def _fault() -> Exception | None:
            from tokenpak.proxy.monitor import recording_fault
            from tokenpak.proxy.tokenpak_guard.session_state import doubt_error

            if db_path is None:
                return ledger_fault
            if ledger_doubt is not None:
                return doubt_error(ledger_doubt)
            return recording_fault(db_path)

        return db_path, _fault

    def _active_monitor_db_path(self) -> str:
        """Return the already-open ledger path without re-probing/staging on every request."""
        with self._ledger_lock:
            if self.monitor is not None:
                return str(self.monitor.db_path)
        from tokenpak.proxy import config as _proxy_cfg

        return str(_proxy_cfg.MONITOR_DB)

    def _recording_fault(self) -> Exception | None:
        """Why the spend of requests is not recorded or not known, or None."""
        _db_path, fault_fn = self._ledger_snapshot()
        return fault_fn()

    def _wait_for_ledger(self) -> None:
        """``tokenpak cleanup`` can hold the ledger for some time while it rewrites it."""
        while not self._ledger_wait_ended.wait(_LEDGER_RETRY_S):
            if not self._open_ledger():
                if self._ledger_wait_ended.is_set():
                    with self._ledger_lock:
                        self.monitor = None  # The proxy has stopped in the meantime.
                    return
                logger.warning("The request ledger is open. TokenPak records requests again.")
                return

    def _flush_telemetry(self) -> None:
        """
        Flush any buffered telemetry to disk before process exit.

        Writes a shutdown summary entry to the compression events JSONL file
        so stats from the current session are preserved across restarts.
        """
        # Cache invalidator events are written on a background thread;
        # let the queued ones land before the process may exit.
        try:
            from tokenpak.proxy.cache_invalidator import _flush_cache_invalidator_writes

            _flush_cache_invalidator_writes(2.0)
        except Exception:
            pass
        # Snapshot under the session lock — requests may still be mutating
        # these counters while the drain window is open.
        with self._session_lock:
            session = self.session.copy()
        shutdown_record = {
            "event": "shutdown",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "session_requests": session.get("requests", 0),
            "session_tokens_saved": session.get("saved_tokens", 0),
            "session_cost_saved": round(session.get("cost_saved", 0.0), 6),
            "session_cost_total": round(session.get("cost", 0.0), 6),
            "session_errors": session.get("errors", 0),
            "uptime_seconds": round(time.time() - session.get("start_time", time.time())),
        }
        # Drain the monitor's async write queue so queued request rows are
        # persisted before exit. The monitor DB writer is a daemon thread that
        # is killed abruptly at process exit; without this drain, up to a
        # queue's worth of already-recorded request rows are lost on a clean
        # shutdown (recorded spend < real spend, under-firing rolling caps).
        # Ordered before the compression-stats flush so a failure in that sink
        # cannot skip the monitor drain — recorded request rows are the
        # critical data.
        if self.monitor is not None:
            if not self.monitor.flush(timeout=5.0):
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "monitor write queue did not fully drain before shutdown "
                    "flush timeout; some request rows may still be pending"
                )

        # Delegate to the compression_stats recorder (writes to ~/.tokenpak/compression_events.jsonl)
        self.compression_stats.flush_shutdown_record(shutdown_record)

    def is_running(self) -> bool:
        return self._lifecycle_state == "running" and self._server is not None

    def _agent_gate_degraded(self) -> bool:
        """Cheap, no-live-call probe for the background-agent concurrency gate.

        True when the same signals ``health()`` already uses to report
        ``is_degraded`` (degradation tracker, memory guard) indicate trouble,
        or when any provider's circuit breaker is open. Any probe failure is
        treated as "not degraded" — a broken probe must never wedge admission
        by pinning the gate to serial mode forever.
        """
        try:
            if get_degradation_tracker().is_degraded():
                return True
        except Exception:
            pass
        try:
            if self._memory_guard_failed():
                return True
        except Exception:
            pass
        try:
            for status in get_circuit_breaker_registry().all_statuses().values():
                if status.get("state") == "open":
                    return True
        except Exception:
            pass
        return False

    def _memory_guard_snapshot(self) -> dict[str, object]:
        """Return lifecycle/config truth without creating or starting a guard."""
        if self._memory_guard is None:
            return {
                "enabled": False,
                "state": "disabled",
                "thread_alive": False,
                "callback_policy": "disabled",
                "configuration": dict(self._memory_guard_configuration),
                "callbacks": {
                    "compact": False,
                    "token": False,
                    "semantic": False,
                },
            }
        return self._memory_guard.stats

    def _memory_guard_failed(self) -> bool:
        """Whether the guard is on and does not run."""
        guard = self._memory_guard_snapshot()
        return bool(
            guard.get("enabled")
            and self._lifecycle_state == "running"
            and not (guard.get("state") == "running" and guard.get("thread_alive"))
        )

    def _oauth_refresher_snapshot(self) -> dict[str, object]:
        """Return lifecycle truth for the OAuth/cooldown background thread."""
        return {
            "enabled": bool(self._oauth_background_tasks),
            "task_count": len(self._oauth_background_tasks),
            "thread_alive": self._oauth_refresher_thread.thread_alive,
        }

    # ------------------------------------------------------------------
    # Status endpoints (also used by handler GET routes)
    # ------------------------------------------------------------------

    def health(self, deep: bool = False) -> dict[str, object]:
        with self._session_lock:
            uptime = round(time.time() - self.session["start_time"])
            requests_total = self.session["requests"]
            requests_errors = self.session["errors"]
        with self._compression_lock:
            ratios = list(self._compression_ratios)
        compression_ratio_avg = round(sum(ratios) / len(ratios), 4) if ratios else 0.0
        pool_metrics = self._connection_pool.metrics()
        guard_snapshot = self._memory_guard_snapshot()
        is_shutting_down = self.shutdown.is_shutting_down
        is_degraded = any(problem.code != "shutting_down" for problem in find_problems(self))
        # Circuit breaker summary
        cb_registry = get_circuit_breaker_registry()
        cb_statuses = cb_registry.all_statuses()
        cb_any_open = any(s.get("state") in ("open", "half_open") for s in cb_statuses.values())
        result: dict[str, object] = {
            "status": "shutting_down"
            if is_shutting_down
            else ("degraded" if is_degraded else "ok"),
            "uptime_seconds": uptime,
            "version": _tokenpak_version,
            # OS pid of the serving process. Lets the CLI verify that a healthy
            # endpoint is the proxy *it* started, rather than inferring
            # ownership from "something answered on the port" — the inference
            # that let `tokenpak setup` report success for a stranger's proxy.
            "pid": os.getpid(),
            "requests_total": requests_total,
            "requests_errors": requests_errors,
            "compression_ratio_avg": compression_ratio_avg,
            "is_degraded": is_degraded,
            "is_shutting_down": is_shutting_down,
            "in_flight_requests": self.shutdown.in_flight_count(),
            "memory_guard": guard_snapshot,
            "admission": {
                "limit": self._admission_limit,
                "available": self._admission._value,
                "rejected": self._admission_rejected,
            },
            "agent_concurrency": (
                self._agent_gate.snapshot() if self._agent_gate is not None else {"enabled": False}
            ),
            "timestamp": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "connection_pool": {
                "http2_enabled": self._connection_pool.http2_enabled,
                "active_providers": self._connection_pool.active_providers,
                **pool_metrics,
            },
            "circuit_breakers": {
                "enabled": cb_registry.enabled,
                "any_open": cb_any_open,
                "providers": cb_statuses,
            },
        }
        if deep:
            import shutil

            # providers: list active providers with their circuit-breaker status
            providers = [
                {"name": name, "status": info.get("state", "unknown")}
                for name, info in cb_statuses.items()
            ]

            # Deep probes are independent and additive.  Missing optional
            # dependencies or probe failures stay JSON-serialisable, never
            # become a fabricated zero, and never suppress the other probes.
            memory: dict[str, object] = {"rss_mb": None, "available": False}
            try:
                import psutil
            except ImportError:
                memory["reason"] = "optional_dependency_unavailable"
            except Exception:
                memory["reason"] = "probe_failed"
            else:
                try:
                    proc = psutil.Process()
                    memory["rss_mb"] = round(proc.memory_info().rss / (1024 * 1024), 1)
                    memory["available"] = True
                except Exception:
                    memory["reason"] = "probe_failed"

            disk_info: dict[str, object] = {"available_gb": None, "available": False}
            try:
                disk = shutil.disk_usage("/")
                disk_info["available_gb"] = round(disk.free / (1024**3), 2)
                disk_info["available"] = True
            except Exception:
                disk_info["reason"] = "probe_failed"

            result["providers"] = providers
            result["memory"] = memory
            result["disk"] = disk_info
        return result

    def status(self) -> dict[str, object]:
        """Return a concise operational status snapshot for GET /status."""
        with self._session_lock:
            start_time = self.session["start_time"]
            requests_total = self.session["requests"]
        uptime = round(time.time() - start_time)
        started_at = datetime.fromtimestamp(start_time, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        # last_request_at: ISO timestamp of most recent proxied request, or None.
        with self._last_lock:
            last_req = self._last_request
        last_request_at = last_req["timestamp"] if last_req is not None else None

        # Provider health — cached from circuit breaker state; no live probe per request.
        # Key env vars determine whether a provider is configured at all.
        _provider_keys = {
            "anthropic": "ANTHROPIC_API_KEY",
            "openai": "OPENAI_API_KEY",
            "google": "GOOGLE_API_KEY",
        }
        cb_registry = get_circuit_breaker_registry()
        cb_statuses = cb_registry.all_statuses()
        providers: dict[str, str] = {}
        active_alerts = 0
        for name, env_var in _provider_keys.items():
            has_key = bool(os.environ.get(env_var, "").strip())
            if not has_key:
                providers[name] = "no-key"
            elif name in cb_statuses:
                state = cb_statuses[name].get("state", "unknown")
                if state in ("open", "half_open"):
                    providers[name] = "unreachable"
                    active_alerts += 1
                else:
                    providers[name] = "reachable"
            else:
                providers[name] = "reachable"

        return {
            "version": _tokenpak_version,
            "uptime_seconds": uptime,
            "started_at": started_at,
            "providers": providers,
            "active_alerts": active_alerts,
            "requests_total": requests_total,
            "last_request_at": last_request_at,
        }

    def stats(self) -> dict[str, object]:
        # Copy under the session lock: handler threads mutate these counters
        # concurrently, and returning the live dict let JSON serialization
        # race with (and observe torn) mid-request updates.
        with self._session_lock:
            s = self.session.copy()
        return {
            "session": s,
            "compilation_mode": self.compilation_mode,
            "memory_guard": self._memory_guard_snapshot(),
            # The three older names. Their ``unknown`` has the automatic caching too.
            "cache_read_by_origin": {
                "client": s["cache_read_client"],
                "proxy": s["cache_read_proxy"],
                "unknown": s["cache_read_unknown"] + s["cache_read_provider_auto"],
            },
            "cache_read_by_origin_detail": {
                "proxy": s["cache_read_proxy"],
                "client": s["cache_read_client"],
                "provider_auto": s["cache_read_provider_auto"],
                "unknown": s["cache_read_unknown"],
            },
        }

    def session_stats(self) -> dict[str, object]:
        with self._session_lock:
            s = self.session.copy()
        uptime = round((time.time() - s["start_time"]) / 3600, 2)
        return {
            "session_requests": s["requests"],
            "refused_requests": s["refused_requests"],
            "prompt_tokens": s["prompt_tokens"],
            "session_total_saved": round(s["cost_saved"], 4),
            "tokens_saved": s["saved_tokens"],
            "tokens_sent": s["sent_input_tokens"],
            "tokens_raw": s["input_tokens"],
            "output_tokens": s["output_tokens"],
            "total_cost": round(s["cost"], 4),
            "uptime_hours": uptime,
            "errors": s["errors"],
            "avg_savings_pct": (
                round(s["saved_tokens"] / s["input_tokens"] * 100, 1)
                if s["input_tokens"] > 0
                else 0.0
            ),
        }

    def last_request_stats(self) -> dict[str, object]:
        with self._last_lock:
            if self._last_request is None:
                return {"error": "no_requests", "message": "No requests captured yet."}
            return dict(self._last_request)

    def reset_session(self) -> None:
        with self._session_lock:
            t = self.session["start_time"]
            self.session = _new_session()
            self.session["start_time"] = t


# ---------------------------------------------------------------------------
# Convenience entry point
# ---------------------------------------------------------------------------


def start_proxy(
    host: str = "127.0.0.1",
    port: int | None = None,
    compilation_mode: str | None = None,
    request_hook: RequestHook | None = None,
    blocking: bool = True,
    shutdown_timeout: float | None = None,
) -> ProxyServer:
    """Create and start a ProxyServer. Returns the server instance."""
    # Publish the active profile for this process. Proxy config stopped doing
    # this at import so CLI verbs would stop inheriting ~8 variables the user
    # never set; the server subsystems that read TOKENPAK_MODE and friends
    # straight from os.environ still need it, so it happens here, at the point
    # the server is actually started, whichever entrypoint got us here.
    from tokenpak.proxy.config import apply_profile_to_environ

    apply_profile_to_environ()

    server = ProxyServer(
        host=host,
        port=port,
        compilation_mode=compilation_mode,
        request_hook=request_hook,
        shutdown_timeout=shutdown_timeout,
    )
    server.start(blocking=blocking)
    return server


# Backward-compat alias
ForwardProxyHandler = _ProxyHandler


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _write_proxy_pid_file() -> Path:
    """Resolve the proxy PID path under TOKENPAK_HOME and write the current PID.

    Extracted so scoped-home isolation is unit-testable without launching the
    server. Honors TOKENPAK_HOME (falls back to ~/.tokenpak when unset), so a
    scoped-home proxy writes its own pid instead of clobbering the default home.
    """
    pid_path = _paths.write_under("proxy.pid")
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()))
    return pid_path


def _format_proxy_startup_banner(
    *,
    host: str,
    port: int,
    profile: str,
    mode: str,
    mode_description: str,
    provider_display: str,
    custom_configured: int,
    custom_registered: int,
    pid: int,
    pid_path: Path,
) -> str:
    """Build the startup banner from the same registered-provider truth."""
    return f"""
╔══════════════════════════════════════════════════════════════════╗
║  TokenPak Proxy  v{_tokenpak_version}
╠══════════════════════════════════════════════════════════════════╣
║  Listening:  http://{host}:{port}
║  Profile:    {profile}
║  Mode:       {mode} — {mode_description}
║  Providers:  {provider_display}
║  Custom:     {custom_registered}/{custom_configured} registered
║  PID:        {pid}
║  PID file:   {pid_path}
╚══════════════════════════════════════════════════════════════════╝
"""


def main() -> None:
    """
    Entry point for ``python -m tokenpak.proxy.server``.

    Parses CLI arguments, applies environment overrides, writes a PID file,
    installs a SIGHUP handler for config hot-reload, prints a startup banner,
    then blocks on the proxy server until SIGTERM/SIGINT.
    """
    import argparse
    import logging

    from tokenpak._console import keep_readable
    from tokenpak.proxy import config as _proxy_config

    keep_readable()

    parser = argparse.ArgumentParser(
        prog="python -m tokenpak.proxy.server",
        description="TokenPak forward proxy — intercepts and optimises LLM API traffic.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (env: TOKENPAK_PORT, then the saved port, default: 8766)",
    )
    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="Path to config YAML (env: TOKENPAK_CONFIG, default: the file that `tokenpak config path` prints)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["debug", "info", "warning", "error", "critical"],
        help="Python logging level (env: TOKENPAK_LOG_LEVEL, default: warning)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        choices=list(_proxy_config._PROFILE_PRESETS),
        help="Named workflow profile (env: TOKENPAK_PROFILE, then the saved profile, default: balanced)",
    )
    args = parser.parse_args()

    # Apply CLI args to environment *before* constructing ProxyServer.
    # ProxyServer reads TOKENPAK_PORT / TOKENPAK_MODE / TOKENPAK_BIND_ADDRESS
    # from os.environ at __init__ time, so setting them here ensures the right
    # values are used even after config.py's module-level evaluation has run.
    if args.port is not None:
        os.environ["TOKENPAK_PORT"] = str(args.port)
    if args.profile is not None:
        _proxy_config.use_profile(args.profile)
    _proxy_config.apply_profile_to_environ()
    if args.config is not None:
        os.environ["TOKENPAK_CONFIG"] = args.config

    from tokenpak.core.runtime._proxy_port import selected_port

    try:
        # Only here, 0 gives any free port.
        free = os.environ.get("TOKENPAK_PORT", "").strip() == "0"
        port = 0 if free else selected_port(strict=True)
    except ValueError as exc:
        parser.error(str(exc))

    _log_level = (args.log_level or os.environ.get("TOKENPAK_LOG_LEVEL", "warning")).upper()
    logging.basicConfig(level=_log_level, format="%(levelname)s %(name)s: %(message)s")

    host = os.environ.get("TOKENPAK_BIND_ADDRESS") or "127.0.0.1"  # "" would be all addresses.
    mode = _proxy_config.env_or_profile("TOKENPAK_MODE", "hybrid")
    profile = _proxy_config.ACTIVE_PROFILE

    _mode_desc = {
        "strict": "no compression",
        "safe": "no compression",
        "hybrid": "no shortening of conversation turns",
        "aggressive": "also shortens long text outside conversation turns",
        "transparent": "no shortening, no cache diagnosis",
    }

    # Path resolves under TOKENPAK_HOME (falls back to ~/.tokenpak when unset),
    # so a scoped-home proxy writes its own pid instead of clobbering the
    # default home.
    _pid_path = _paths.write_under("proxy.pid")

    from tokenpak.proxy.config import (
        CUSTOM_PROVIDER_CONFIGURED_COUNT as _custom_configured,
    )
    from tokenpak.proxy.config import (
        CUSTOM_PROVIDER_REGISTERED_COUNT as _custom_registered,
    )
    from tokenpak.proxy.config import PROVIDER_DISPLAY as _provider_display

    print(
        _format_proxy_startup_banner(
            host=host,
            port=port,
            profile=profile,
            mode=mode,
            mode_description=_mode_desc.get(mode, "?"),
            provider_display=_provider_display,
            custom_configured=_custom_configured,
            custom_registered=_custom_registered,
            pid=os.getpid(),
            pid_path=_pid_path,
        ),
        flush=True,
    )

    ps = ProxyServer(host=host, port=port)

    # Start background model discovery if enabled (TOKENPAK_MODEL_DISCOVERY=1).
    # Discovery polls provider /v1/models endpoints and persists to
    # ~/.tokenpak/data/discovered_models.json for offline visibility.
    # Pricing/inference for unseen models always works via family rules,
    # so this is purely supplementary.
    try:
        from tokenpak.models._discovery import auto_start_if_enabled

        auto_start_if_enabled()
    except Exception:
        pass  # discovery is optional; never block proxy startup

    def _handle_sighup(signum: int, frame: FrameType | None) -> None:
        """Hot-reload dynamic config from environment variables (no restart needed)."""
        print("\n[tokenpak] SIGHUP received — reloading config from env", flush=True)
        ps.compilation_mode = os.environ.get("TOKENPAK_MODE", ps.compilation_mode)
        print(f"[tokenpak] config reloaded: mode={ps.compilation_mode}", flush=True)

    # SIGHUP-based hot-reload is POSIX-only; skip on platforms that lack it
    # (e.g. Windows has no signal.SIGHUP attribute).
    try:
        signal.signal(signal.SIGHUP, _handle_sighup)
    except (OSError, ValueError, AttributeError):
        pass

    try:
        # The file names the proxy that has the port. A second proxy, which does
        # not get it, must leave the file of the first one alone.
        ps._start(blocking=True, on_listening=_write_proxy_pid_file)
    finally:
        if read_pid_file(_pid_path) == os.getpid():
            _pid_path.unlink(missing_ok=True)
            print("[tokenpak] PID file removed — clean exit.", flush=True)


#: Seconds that Python may take to end after the proxy has stopped. Of the exit handlers
#: that write queued rows, the guard audit needs at most 2 and the cache writer 4 seconds.
_EXIT_LIMIT_S = 10


def _owns_process() -> bool:
    """Whether the program that Python started is TokenPak, not a host that runs its code.

    The outermost frame shows it. ``sys.modules["__main__"]`` does not, because
    ``runpy.run_module(..., alter_sys=True)`` in a host replaces it for a time.
    """
    frame: FrameType | None = sys._getframe()
    program: dict[str, Any] = {}
    while frame is not None:
        if frame.f_globals.get("__name__") != "runpy":  # Python itself uses it for ``-m``.
            program = frame.f_globals
        frame = frame.f_back
    if program.get("__name__") != "__main__":
        return False
    spec, file = program.get("__spec__"), program.get("__file__")
    if spec is not None and spec.name.startswith("tokenpak."):
        return True
    if file:  # The console script, on Windows a zip file: ``tokenpak.exe/__main__.py``.
        script = Path(file).parent if Path(file).name == "__main__.py" else Path(file)
        return script.name.lower().removesuffix(".exe") in {"tokenpak", "tokenpak-main"}
    from tokenpak._python_spawn import python_module_command

    # Our own start command for a Python without ``-P``.
    return any(
        python_module_command(module, version_info=(3, 10))[-1] in sys.orig_argv
        for module in ("tokenpak", "tokenpak.proxy", "tokenpak.proxy.server")
    )


def _limit_exit_time() -> None:
    """End this process soon, also when the exit of Python hangs. This never raises.

    Call it only in a process of TokenPak (``_owns_process``) that has nothing else to do.
    At its exit, Python freezes the daemon threads. If one of them holds a lock that the
    exit needs, it never ends. After the limit, ``faulthandler`` writes the stack of each
    thread to stderr and ends the process with code 1. It needs no lock of Python, but it
    is off for the last steps of the exit. There, ``SIGALRM`` ends the process (POSIX only).
    """
    with suppress(Exception):
        import faulthandler

        try:
            faulthandler.dump_traceback_later(_EXIT_LIMIT_S, exit=True)
        except Exception:
            # No stderr, or one without a file descriptor. ``faulthandler`` keeps this file open.
            faulthandler.dump_traceback_later(
                _EXIT_LIMIT_S, exit=True, file=open(os.devnull, "w", encoding="utf-8")
            )
    with suppress(Exception):
        if (
            hasattr(signal, "alarm")
            and signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
            and signal.getitimer(signal.ITIMER_REAL)[0] == 0
        ):
            signal.alarm(_EXIT_LIMIT_S + 5)


if __name__ == "__main__":
    main()
    if _owns_process():
        _limit_exit_time()
