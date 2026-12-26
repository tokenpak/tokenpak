"""
tokenpak.proxy.circuit_breaker — Ollama routing, per-provider circuit breakers,
rate limiting, header sanitizing, and error enrichment helpers.

Also contains the OOP CircuitBreaker / CircuitBreakerRegistry classes
merged from the legacy agent proxy circuit breaker.

Extracted from runtime/proxy.py (L812-1146) during the proxy modularization.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import socket
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Optional, TypedDict

from tokenpak.core.config_loader import get as _cfg

__all__ = [
    "CircuitBreaker",
    "CircuitBreakerConfig",
    "CircuitBreakerRegistry",
    "CircuitState",
    "OLLAMA_CONNECT_TIMEOUT",
    "OLLAMA_UPSTREAM",
    "RateLimitCircuitBreaker",
    "RateLimitCircuitBreakerRegistry",
    "get_circuit_breaker_registry",
    "get_rate_limit_registry",
    "provider_from_url",
]


class _OllamaCircuitState(TypedDict):
    open: bool
    last_failure: float
    cooldown: float


class _ProviderCircuitState(TypedDict):
    failures: int
    open: bool
    last_failure: float
    threshold: int
    cooldown: float


class _RateBucket(TypedDict):
    tokens: float
    last_refill: float


# ---------------------------------------------------------------------------
# Ollama upstream routing
# ---------------------------------------------------------------------------

OLLAMA_UPSTREAM: str = _cfg(
    "upstream.ollama", "http://localhost:11434", "TOKENPAK_OLLAMA_UPSTREAM", str
)
OLLAMA_CONNECT_TIMEOUT: int = _cfg("upstream.ollama_timeout", 20, "TOKENPAK_OLLAMA_TIMEOUT", int)

# Circuit breaker for ollama upstream — avoids repeated 2-min TCP hangs
_ollama_circuit: _OllamaCircuitState = {
    "open": False,  # True = upstream known-dead, skip attempts
    "last_failure": 0.0,  # timestamp of last failure
    "cooldown": 120,  # seconds before retrying after failure
}
_ollama_circuit_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Per-provider circuit breakers (Anthropic, OpenAI, Google)
# ---------------------------------------------------------------------------

_provider_circuits: dict[str, _ProviderCircuitState] = {
    "anthropic": {
        "failures": 0,
        "open": False,
        "last_failure": 0.0,
        "threshold": 5,
        "cooldown": 60,
    },
    "openai": {
        "failures": 0,
        "open": False,
        "last_failure": 0.0,
        "threshold": 5,
        "cooldown": 60,
    },
    "google": {
        "failures": 0,
        "open": False,
        "last_failure": 0.0,
        "threshold": 5,
        "cooldown": 60,
    },
}
_provider_circuit_lock = threading.Lock()


def _provider_for_url(url: str) -> str:
    """Return the provider name for a given upstream URL, or ``""``.

    Only the URL's hostname is compared, so a path or query that names a
    provider domain does not count against that provider's circuit.
    """
    hostname = _url_hostname(url) if isinstance(url, str) else ""
    for domain, provider in (
        ("anthropic.com", "anthropic"),
        ("openai.com", "openai"),
        ("googleapis.com", "google"),
    ):
        if _host_matches_domain(hostname, domain):
            return provider
    return ""


def _circuit_check(provider: str) -> bool:
    """Return True if circuit is OPEN (requests should be rejected)."""
    if not provider:
        return False
    with _provider_circuit_lock:
        cb = _provider_circuits.get(provider)
        if not cb:
            return False
        if cb["open"]:
            if time.time() - cb["last_failure"] > cb["cooldown"]:
                cb["open"] = False
                cb["failures"] = 0
                print(f"  ✅ Circuit breaker CLOSED for {provider} (cooldown expired)")
                return False
            return True
        return False


def _circuit_record_failure(provider: str) -> None:
    if not provider:
        return
    with _provider_circuit_lock:
        cb = _provider_circuits.get(provider)
        if not cb:
            return
        cb["failures"] += 1
        cb["last_failure"] = time.time()
        if cb["failures"] >= cb["threshold"]:
            cb["open"] = True
            print(f"  ⚡ Circuit breaker OPEN for {provider} after {cb['failures']} failures")


def _circuit_record_success(provider: str) -> None:
    if not provider:
        return
    with _provider_circuit_lock:
        cb = _provider_circuits.get(provider)
        if cb:
            cb["failures"] = 0
            cb["open"] = False


# ---------------------------------------------------------------------------
# Per-IP rate limiting — token bucket, 60 req/min per IP by default
# ---------------------------------------------------------------------------

_RATE_LIMIT_RPM: int = _cfg("rate_limit_rpm", 60, "TOKENPAK_RATE_LIMIT_RPM", int)
_rate_buckets: dict[str, _RateBucket] = {}
_rate_bucket_lock = threading.Lock()

# Request body size limit — configurable, default 10 MB
_MAX_REQUEST_BYTES: int = int(os.environ.get("TOKENPAK_MAX_REQUEST_SIZE", str(10 * 1024 * 1024)))

# ---------------------------------------------------------------------------
# Headers that must NEVER be forwarded upstream (security / hop-by-hop)
# ---------------------------------------------------------------------------

_BLOCKED_FORWARD_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "proxy-connection",
        "proxy-authorization",
        "proxy-authenticate",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "content-length",
        "accept-encoding",
        "x-forwarded-for",
        "x-real-ip",
        "x-forwarded-host",  # prevent IP spoofing upstream
        "x-tokenpak-bypass",  # internal header — never forward to upstream
    }
)


def _sanitize_headers(raw_headers: Mapping[str, str]) -> dict[str, str]:
    """Build a clean forwarding header dict, stripping hop-by-hop and dangerous headers."""
    from tokenpak.proxy.tokenpak_guard.classifier import is_internal_header

    result: dict[str, str] = {}
    for key in raw_headers:
        if key.lower() in _BLOCKED_FORWARD_HEADERS or is_internal_header(key):
            continue
        result[key] = raw_headers[key]
    return result


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def _suggest_model(requested: str) -> Optional[str]:
    """Return the closest known model name for a given (possibly wrong) model string."""

    from tokenpak.models import get_registry
    from tokenpak.models._registry import _utc_today

    if not requested:
        return None
    today = _utc_today()
    _known = [info.model_id for info in get_registry().all_models() if info._is_active_on(today)]
    req_l = requested.lower()
    # Exact partial match first
    for m in _known:
        if req_l in m or m in req_l:
            return m
    # Fallback: pick by prefix (provider family)
    for prefix in ("claude", "gpt", "gemini"):
        if req_l.startswith(prefix):
            candidates = [m for m in _known if m.startswith(prefix)]
            if candidates:
                return candidates[-1]  # newest in list
    return _known[0] if _known else None


def _make_structured_error(
    error_type: str,
    message: str,
    suggestion: str,
    status: int = 400,
    **extra: object,
) -> dict[str, object]:
    """Build a flat, user-facing structured error response.

    Returns a dict of the form::

        {"error": "<type>", "message": "<message>", "suggestion": "<suggestion>", ...extra}

    This is the canonical format for user-facing errors surfaced directly by the proxy
    (not forwarded from upstream).  Upstream errors go through _enrich_upstream_error instead.
    """
    payload: dict[str, object] = {
        "error": error_type,
        "message": message,
        "suggestion": suggestion,
    }
    payload.update(extra)
    return payload


def _enrich_upstream_error(
    normalized: dict[str, object], status: int, retry_after_header: Optional[str] = None
) -> dict[str, object]:
    """Add actionable ``hint`` / ``suggestion`` and ``retry_after`` fields to a normalized error dict.

    Covers five key error paths:
      1. Invalid API key (401 / authentication_error)
      2. Model not found (404 / model_not_found / not_found_error)
      3. Rate limit exceeded (429 / rate_limit_error)
      4. Malformed request body (400 / validation_error / invalid_request_error)
      5. Provider unavailable (502 / 503 / provider_unavailable)
    """
    raw_error = normalized.get("error", {})
    err: dict[str, object] = raw_error if isinstance(raw_error, dict) else {}
    raw_error_type = err.get("type", "")
    err_type = raw_error_type if isinstance(raw_error_type, str) else ""
    raw_error_message = err.get("message", "")
    err_msg = raw_error_message.lower() if isinstance(raw_error_message, str) else ""

    # 1. Invalid API key
    if status == 401 or err_type in ("authentication_error", "auth_error", "invalid_api_key"):
        suggestion = (
            "Your API key was rejected by the upstream provider. "
            "Check that the key is valid and has not expired. "
            "Anthropic keys: https://console.anthropic.com/settings/keys | "
            "OpenAI keys: https://platform.openai.com/api-keys"
        )
        err.setdefault("hint", suggestion)
        err.setdefault("suggestion", suggestion)

    # 2. Model not found
    elif (
        status == 404
        or err_type in ("model_not_found", "not_found_error")
        or "model" in err_msg
        and "not found" in err_msg
    ):
        raw_requested_model = err.get("model")
        _req_model = raw_requested_model if isinstance(raw_requested_model, str) else ""
        if not _req_model:
            import re as _re

            message = err.get("message", "")
            _m = _re.search(
                r"model[:\s]+['\"]?([^\s'\"]+)['\"]?",
                message if isinstance(message, str) else "",
                _re.I,
            )
            _req_model = _m.group(1) if _m else ""
        _suggested = _suggest_model(_req_model) if _req_model else None
        suggestion = "The requested model was not found on the upstream provider."
        if _suggested:
            suggestion += f" Did you mean: '{_suggested}'?"
        suggestion += " Check the model ID in your request matches a supported model."
        err.setdefault("hint", suggestion)
        err.setdefault("suggestion", suggestion)

    # 3. Rate limit hit
    elif status == 429 or err_type in ("rate_limit_error", "rate_limit_exceeded"):
        _ra = retry_after_header or err.get("retry_after")
        suggestion = "Provider returned 429 — upstream rate limit exceeded."
        if isinstance(_ra, (str, int, float)) and _ra:
            try:
                err["retry_after"] = int(float(_ra))
                suggestion += f" Retry after {err['retry_after']} seconds."
            except (ValueError, TypeError):
                err["retry_after"] = _ra
        suggestion += (
            " Consider implementing exponential backoff or switching to a backup provider."
        )
        err.setdefault("hint", suggestion)
        err.setdefault("suggestion", suggestion)

    # 4. Malformed request (400 / invalid_request_error / invalid_json)
    elif status == 400 or err_type in ("invalid_request_error", "validation_error", "invalid_json"):
        raw_message = err.get("message", "")
        _msg = raw_message if isinstance(raw_message, str) else ""
        if err_type == "invalid_json":
            suggestion = "The request body must be valid JSON. Check for missing quotes, trailing commas, or unescaped characters."
        else:
            suggestion = "The request body is invalid."
            import re as _re

            _fld = None
            if "messages" in _msg.lower():
                _fld = "messages"
                suggestion += " The 'messages' field is required and must be a non-empty array."
            elif "model" in _msg.lower():
                _fld = "model"
                suggestion += " The 'model' field is required and must be a non-empty string."
            else:
                _field_m = _re.search(
                    r"(?:field|param(?:eter)?)\s+['\"]?([a-zA-Z_]\w*)['\"]?", _msg, _re.I
                )
                if _field_m:
                    _fld = _field_m.group(1)
                    suggestion += f" Check the '{_fld}' field in your request."
            if _fld:
                err.setdefault("field", _fld)
        suggestion += " See: https://docs.anthropic.com/en/api/messages"
        err.setdefault("hint", suggestion)
        err.setdefault("suggestion", suggestion)

    # 5. Provider unavailable (502 / 503)
    elif status in (502, 503) or err_type in (
        "provider_unavailable",
        "service_unavailable",
        "bad_gateway",
    ):
        suggestion = (
            "The upstream provider is temporarily unavailable. "
            "Retry after a short delay. If the issue persists, check the provider's status page "
            "or switch to an alternate provider."
        )
        err.setdefault("hint", suggestion)
        err.setdefault("suggestion", suggestion)
        if not err.get("type"):
            err["type"] = "provider_unavailable"

    normalized["error"] = err
    return normalized


# ---------------------------------------------------------------------------
# Rate limit check
# ---------------------------------------------------------------------------


def _rate_limit_check(client_ip: str) -> bool:
    """Return True if request is ALLOWED. False = throttle (429)."""
    if _RATE_LIMIT_RPM <= 0:
        return True  # disabled
    now = time.time()
    with _rate_bucket_lock:
        if client_ip not in _rate_buckets:
            _rate_buckets[client_ip] = {"tokens": float(_RATE_LIMIT_RPM), "last_refill": now}
        bucket = _rate_buckets[client_ip]
        elapsed = now - bucket["last_refill"]
        refill = elapsed * (_RATE_LIMIT_RPM / 60.0)
        bucket["tokens"] = min(float(_RATE_LIMIT_RPM), bucket["tokens"] + refill)
        bucket["last_refill"] = now
        if bucket["tokens"] >= 1.0:
            bucket["tokens"] -= 1.0
            return True
        return False


# ---------------------------------------------------------------------------
# Ollama health check background thread
# ---------------------------------------------------------------------------


def _ollama_health_loop() -> None:
    """Background thread: ping ollama upstream every 30s.
    Pre-opens circuit if unreachable so requests fail instantly."""
    from urllib.parse import urlparse

    parsed = urlparse(OLLAMA_UPSTREAM)
    host = parsed.hostname
    if host is None:
        return
    port = parsed.port or 11434
    check_interval = 30  # seconds between checks

    # Initial check on startup
    time.sleep(0.5)  # let proxy finish starting

    while True:
        try:
            probe = socket.create_connection((host, port), timeout=5)
            probe.close()
            with _ollama_circuit_lock:
                was_open = _ollama_circuit["open"]
                _ollama_circuit["open"] = False
            if was_open:
                print(f"  ✅ Ollama upstream {host}:{port} is back online")
        except (socket.timeout, OSError, ConnectionRefusedError):
            with _ollama_circuit_lock:
                was_open = _ollama_circuit["open"]
                _ollama_circuit["open"] = True
                _ollama_circuit["last_failure"] = time.time()
            if not was_open:
                print(f"  ⚠️ Ollama upstream {host}:{port} unreachable — circuit opened")

        time.sleep(check_interval)


# Start health checker thread only when Ollama is enabled (opt-in)
if os.environ.get("TOKENPAK_OLLAMA_ENABLED", "0") == "1":
    _ollama_health_thread = threading.Thread(target=_ollama_health_loop, daemon=True)
    _ollama_health_thread.start()


# ===========================================================================
# OOP Circuit Breaker (merged from the legacy agent proxy circuit breaker)
# ===========================================================================


class CircuitState(str, Enum):
    """Circuit breaker states."""

    CLOSED = "closed"  # Normal operation
    OPEN = "open"  # Fast-failing
    HALF_OPEN = "half_open"  # Probing recovery


# Connections to one host that end within this time can have one cause.
_ENDED_TOGETHER_SECONDS = 1.0


@dataclass
class CircuitBreakerConfig:
    """Configuration for all circuit breakers."""

    enabled: bool = True
    failure_threshold: int = 5  # failures in window before tripping
    recovery_timeout: float = 60.0  # seconds before OPEN → HALF_OPEN
    window_seconds: float = 60.0  # rolling failure counting window
    # Also require failures/(failures+successes) in the window to be at least
    # this ratio before tripping. Prevents false trips when upstream has a
    # minority failure rate (e.g. 15% Server disconnected) but is otherwise
    # serving fine. Set to 0.0 to disable the ratio gate (pure-threshold mode).
    min_failure_ratio: float = 0.5

    @classmethod
    def from_env(cls) -> "CircuitBreakerConfig":
        return cls(
            enabled=os.environ.get("TOKENPAK_CB_ENABLED", "1") != "0",
            failure_threshold=int(os.environ.get("TOKENPAK_CB_FAILURE_THRESHOLD", "5")),
            recovery_timeout=float(os.environ.get("TOKENPAK_CB_RECOVERY_TIMEOUT", "60")),
            window_seconds=float(os.environ.get("TOKENPAK_CB_WINDOW_SECONDS", "60")),
            min_failure_ratio=float(os.environ.get("TOKENPAK_CB_MIN_FAILURE_RATIO", "0.5")),
        )


class CircuitBreaker:
    """
    Thread-safe circuit breaker for a single provider.

    State machine::

        CLOSED  ──(threshold failures in window)──▶  OPEN
        OPEN    ──(recovery_timeout elapsed)──────▶  HALF_OPEN
        HALF_OPEN ─(success)─▶  CLOSED
        HALF_OPEN ─(failure)─▶  OPEN  (timer reset)
    """

    def __init__(
        self,
        provider: str,
        config: CircuitBreakerConfig,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.provider = provider
        self._config = config
        self._clock: Optional[Callable[[], float]] = clock
        self._lock = threading.Lock()
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_times: deque[float] = deque()
        self._success_times: deque[float] = deque()
        self._opened_at: float = 0.0
        self._probe_in_flight: bool = False
        self._probe_owner: object | None = None
        self._total_trips: int = 0
        self._total_successes: int = 0
        self._total_failures: int = 0
        # Host -> monotonic time when its connections began to end, and whether the
        # host has answered since.
        self._ended: dict[str, tuple[float, bool]] = {}

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def allow_request(self, *, probe_owner: object | None = None) -> bool:
        """Return True if the request should proceed, False to fast-fail."""
        if not self._config.enabled:
            return True
        with self._lock:
            now = self._now()
            if self._state == CircuitState.CLOSED:
                return True
            if self._state == CircuitState.OPEN:
                elapsed = now - self._opened_at
                if elapsed >= self._config.recovery_timeout:
                    self._state = CircuitState.HALF_OPEN
                    self._probe_in_flight = True
                    self._probe_owner = probe_owner
                    return True
                return False
            if self._state == CircuitState.HALF_OPEN:
                if not self._probe_in_flight:
                    self._probe_in_flight = True
                    self._probe_owner = probe_owner
                    return True
                return False
        return True

    def refuses_requests(self) -> bool:
        """Whether :meth:`allow_request` would refuse a request now. Takes no probe."""
        if not self._config.enabled:
            return False
        with self._lock:
            if self._state == CircuitState.OPEN:
                return self._now() - self._opened_at < self._config.recovery_timeout
            return self._state == CircuitState.HALF_OPEN and self._probe_in_flight

    def release_probe(self, owner: object) -> bool:
        """Release an owned probe without asserting any provider outcome.

        Identity matching prevents delayed cleanup from releasing a newer or
        concurrent request's permit. Legacy unowned probes cannot be released.
        """
        with self._lock:
            if (
                owner is None
                or owner is not self._probe_owner
                or self._state != CircuitState.HALF_OPEN
                or not self._probe_in_flight
            ):
                return False
            self._probe_in_flight = False
            self._probe_owner = None
            return True

    def record_success(self, *, host: str | None = None) -> None:
        """Record a successful response, of *host* if given. Resets circuit if in HALF_OPEN."""
        with self._lock:
            now = self._now()
            self._total_successes += 1
            self._success_times.append(now)
            self._host_answered(host)
            cutoff = now - self._config.window_seconds
            while self._success_times and self._success_times[0] < cutoff:
                self._success_times.popleft()
            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.CLOSED
                self._failure_times.clear()
                self._probe_in_flight = False
                self._probe_owner = None

    def _host_answered(self, host: str | None) -> None:
        """The next lost connection of *host* has another cause. Caller holds the lock."""
        if host in self._ended:
            self._ended[host] = (self._ended[host][0], True)

    def record_failure(self, *, host: str | None = None, ended_host: str | None = None) -> None:
        """Record a failed response, of *host* if given. May trip the circuit.

        *ended_host* is the host whose connection ended, if that is the failure.
        A loss of the network or a restart of a gateway ends all connections at
        once, so the ends in the first second count as one failure. Those after
        that count one by one until this host answers again. Other failures
        always count.
        """
        with self._lock:
            now = self._now()
            self._total_failures += 1
            self._host_answered(host)
            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._probe_in_flight = False
                self._probe_owner = None
                return
            if self._state == CircuitState.OPEN:
                return
            if ended_host is not None:
                first, answered = self._ended.get(ended_host, (-math.inf, True))
                if now < first + _ENDED_TOGETHER_SECONDS:
                    return
                if answered:
                    self._ended[ended_host] = (now, False)
            self._failure_times.append(now)
            cutoff = now - self._config.window_seconds
            while self._failure_times and self._failure_times[0] < cutoff:
                self._failure_times.popleft()
            while self._success_times and self._success_times[0] < cutoff:
                self._success_times.popleft()
            fails = len(self._failure_times)
            successes = len(self._success_times)
            total = fails + successes
            ratio = (fails / total) if total > 0 else 1.0
            if fails >= self._config.failure_threshold and ratio >= self._config.min_failure_ratio:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._total_trips += 1

    @property
    def state(self) -> CircuitState:
        with self._lock:
            return self._state

    def status(self) -> dict[str, object]:
        """Return a status dict for the /health endpoint."""
        with self._lock:
            now = self._now()
            cutoff = now - self._config.window_seconds
            while self._success_times and self._success_times[0] < cutoff:
                self._success_times.popleft()
            while self._failure_times and self._failure_times[0] < cutoff:
                self._failure_times.popleft()
            failures_in_window = len(self._failure_times)
            successes_in_window = len(self._success_times)
            total_in_window = failures_in_window + successes_in_window
            failure_ratio = failures_in_window / total_in_window if total_in_window > 0 else 0.0
            time_until_probe: Optional[float] = None
            if self._state == CircuitState.OPEN:
                remaining = self._config.recovery_timeout - (now - self._opened_at)
                time_until_probe = max(0.0, round(remaining, 1))
            return {
                "state": self._state.value,
                "failures_in_window": failures_in_window,
                "successes_in_window": successes_in_window,
                "failure_ratio": round(failure_ratio, 3),
                "failure_threshold": self._config.failure_threshold,
                "min_failure_ratio": self._config.min_failure_ratio,
                "time_until_probe_seconds": time_until_probe,
                "total_trips": self._total_trips,
                "total_successes": self._total_successes,
                "total_failures": self._total_failures,
            }

    def reset(self) -> None:
        """Manually reset the circuit to CLOSED."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_times.clear()
            self._success_times.clear()
            self._probe_in_flight = False
            self._probe_owner = None
            self._opened_at = 0.0
            self._ended.clear()


# Known provider hostnames → canonical provider names.  Each entry matches
# the URL's parsed hostname exactly or as a dot-separated suffix, so
# ``api.openai.com`` and ``chatgpt.com`` match but a path segment such as
# ``http://127.0.0.1:9/chatgpt.com/backend-api`` or a look-alike host such
# as ``chatgpt.com.example.net`` does not (TPK-001).
_PROVIDER_PATTERNS: list[tuple[str, str]] = [
    ("anthropic.com", "anthropic"),
    ("openai.com", "openai"),
    # ChatGPT Codex subscription — OAuth JWT → chatgpt.com/backend-api.
    # Maps to the same circuit-breaker + injection logic as openai so
    # `_proxy_to_inner`'s codex block triggers on chatgpt.com target URLs.
    ("chatgpt.com", "openai"),
    ("googleapis.com", "google"),
    ("azure.com", "azure"),
    ("groq.com", "groq"),
    ("together.xyz", "together"),
    ("cohere.com", "cohere"),
]
KNOWN_PROVIDERS = frozenset(provider for _domain, provider in _PROVIDER_PATTERNS)


def _url_hostname(url: str) -> str:
    """Return the lower-case hostname of *url* with any trailing dot removed.

    A hostname that UTF-8 cannot encode, such as one holding a lone
    surrogate, is returned as ``""``.
    """
    from urllib.parse import urlparse

    try:
        hostname = urlparse(url).hostname
    except (ValueError, TypeError, AttributeError):
        return ""
    if not hostname:
        return ""
    try:
        hostname.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    return hostname.rstrip(".").lower()


def _host_matches_domain(hostname: str, domain: str) -> bool:
    """Return True when *hostname* is *domain* or a subdomain of it."""
    return hostname == domain or hostname.endswith("." + domain)


def _url_host_port(url: str) -> tuple[str, int | None]:
    """Return ``(hostname, port)`` of *url*, using the scheme's default port.

    The port is ``None`` when it is invalid or the scheme has no default.
    """
    from urllib.parse import urlparse

    hostname = _url_hostname(url)
    try:
        parsed = urlparse(url)
        port = parsed.port
    except (ValueError, TypeError, AttributeError):
        return hostname, None
    if port is None:
        port = {"http": 80, "https": 443}.get(parsed.scheme.lower())
    return hostname, port


def _is_ollama_upstream(url: str) -> bool:
    """Return True when *url* names the configured Ollama upstream's host and port."""
    host, port = _url_host_port(url)
    upstream_host, upstream_port = _url_host_port(OLLAMA_UPSTREAM)
    return bool(host) and port is not None and (host, port) == (upstream_host, upstream_port)


def provider_from_url(url: str) -> str:
    """Infer the canonical provider name from a target URL's hostname.

    Only the parsed hostname and port are compared, never the path, query or
    userinfo, so a URL cannot claim a provider by naming its domain anywhere
    else. The configured Ollama upstream (``TOKENPAK_OLLAMA_UPSTREAM``,
    ``http://localhost:11434`` by default) and hosts with ``ollama`` in a
    label are ``"ollama"``. Unknown hosts return the hostname itself, or
    ``"unknown"``.
    """
    if not isinstance(url, str):
        return "unknown"
    hostname = _url_hostname(url)
    if not hostname:
        return "unknown"
    for domain, provider in _PROVIDER_PATTERNS:
        if _host_matches_domain(hostname, domain):
            return provider
    labels = hostname.split(".")
    if labels[0].startswith("generativelanguage"):
        return "google"
    if any("ollama" in label for label in labels) or _is_ollama_upstream(url):
        return "ollama"
    return hostname


class CircuitBreakerRegistry:
    """Thread-safe registry of per-provider circuit breakers."""

    def __init__(
        self,
        config: Optional[CircuitBreakerConfig] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._config = config or CircuitBreakerConfig.from_env()
        self._clock: Optional[Callable[[], float]] = clock
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def _get_or_create(self, provider: str) -> CircuitBreaker:
        with self._lock:
            if provider not in self._breakers:
                self._breakers[provider] = CircuitBreaker(provider, self._config, clock=self._clock)
            return self._breakers[provider]

    def allow_request(self, provider: str, *, probe_owner: object | None = None) -> bool:
        return self._get_or_create(provider).allow_request(probe_owner=probe_owner)

    def refused_providers(self) -> list[str]:
        """Providers whose requests get a refusal from the proxy now."""
        with self._lock:
            breakers = list(self._breakers.items())
        return [provider for provider, breaker in breakers if breaker.refuses_requests()]

    def release_probe(self, provider: str, owner: object) -> bool:
        return self._get_or_create(provider).release_probe(owner)

    def record_success(self, provider: str, *, host: str | None = None) -> None:
        self._get_or_create(provider).record_success(host=host)

    def record_failure(
        self, provider: str, *, host: str | None = None, ended_host: str | None = None
    ) -> None:
        self._get_or_create(provider).record_failure(host=host, ended_host=ended_host)

    def get_state(self, provider: str) -> CircuitState:
        return self._get_or_create(provider).state

    def reload_config(self) -> None:
        """Thread-safe config reload — re-reads env vars and propagates to all breakers."""
        new_config = CircuitBreakerConfig.from_env()
        with self._lock:
            self._config = new_config
            for breaker in self._breakers.values():
                breaker._config = new_config

    def all_statuses(self) -> dict[str, dict[str, object]]:
        with self._lock:
            providers = list(self._breakers.items())
        return {name: cb.status() for name, cb in providers}

    def reset(self, provider: str) -> None:
        self._get_or_create(provider).reset()

    def reset_all(self) -> None:
        with self._lock:
            providers = list(self._breakers.values())
        for cb in providers:
            cb.reset()

    @property
    def enabled(self) -> bool:
        return self._config.enabled


# Module-level singleton
_registry: Optional[CircuitBreakerRegistry] = None
_registry_lock = threading.Lock()


def get_circuit_breaker_registry() -> CircuitBreakerRegistry:
    """Return the global circuit breaker registry (created on first call)."""
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = CircuitBreakerRegistry()
    return _registry


def _reset_registry_for_testing(
    config: Optional[CircuitBreakerConfig] = None,
    clock: Optional[Callable[[], float]] = None,
) -> CircuitBreakerRegistry:
    """Replace the global registry with a fresh instance. ONLY for tests."""
    global _registry
    with _registry_lock:
        _registry = CircuitBreakerRegistry(config=config, clock=clock)
    return _registry


# ===========================================================================
# Rate-limit (429) circuit breaker
#
# Tracks 429 responses per-provider in a rolling window.  When the count
# exceeds the threshold the circuit opens and callers should return 503
# instead of forwarding the request.  The circuit auto-closes after the
# cooldown period.
#
# Configuration via env vars (applied at module import; override per-instance
# via constructor kwargs for tests):
#   TOKENPAK_RATE_LIMIT_WINDOW_SEC   — rolling window length in seconds (default: 60)
#   TOKENPAK_RATE_LIMIT_THRESHOLD    — 429s in window before tripping   (default: 5)
#   TOKENPAK_RATE_LIMIT_COOLDOWN_SEC — seconds to stay open before auto-close (default: 30)
#   TOKENPAK_RATE_LIMIT_STARTUP_CHECK_MAX_TOKENS — a non-streaming request for at
#       most this many output tokens is a client's startup check; one such
#       check per client session can be exempt from the circuit, within the
#       bounds below (default: 1; 0 disables; read at use time)
#   TOKENPAK_RATE_LIMIT_STARTUP_CHECK_WINDOW_SEC — each client session gets at
#       most one such exemption per window of this many seconds (default: 3600;
#       read at use time)
#   TOKENPAK_RATE_LIMIT_STARTUP_CHECK_MAX_EXEMPT — at most this many exemptions
#       per provider per window; further startup checks count as usual
#       (default: 60; 0 disables; read at use time)
# ===========================================================================

_RL_WINDOW_SEC: float = float(os.environ.get("TOKENPAK_RATE_LIMIT_WINDOW_SEC", "60"))
_RL_THRESHOLD: int = int(os.environ.get("TOKENPAK_RATE_LIMIT_THRESHOLD", "5"))
_RL_COOLDOWN_SEC: float = float(os.environ.get("TOKENPAK_RATE_LIMIT_COOLDOWN_SEC", "30"))
_STARTUP_CHECK_ENV = "TOKENPAK_RATE_LIMIT_STARTUP_CHECK_MAX_TOKENS"
_DEFAULT_STARTUP_CHECK_MAX_TOKENS = 1
_STARTUP_WINDOW_ENV = "TOKENPAK_RATE_LIMIT_STARTUP_CHECK_WINDOW_SEC"
_DEFAULT_STARTUP_WINDOW_SEC = 3600.0
_STARTUP_MAX_EXEMPT_ENV = "TOKENPAK_RATE_LIMIT_STARTUP_CHECK_MAX_EXEMPT"
_DEFAULT_STARTUP_MAX_EXEMPT = 60
# Key for the digests that stand in for client session identities. It is
# random per process and never leaves it, so a stored digest cannot be
# matched against a session value anywhere else.
_SESSION_DIGEST_KEY = secrets.token_bytes(32)


def _startup_check_max_tokens() -> int:
    raw = os.environ.get(_STARTUP_CHECK_ENV, "").strip()
    try:
        value = int(raw) if raw else _DEFAULT_STARTUP_CHECK_MAX_TOKENS
    except ValueError:
        return _DEFAULT_STARTUP_CHECK_MAX_TOKENS
    return value if value >= 0 else _DEFAULT_STARTUP_CHECK_MAX_TOKENS


def _startup_check_window_sec() -> float:
    raw = os.environ.get(_STARTUP_WINDOW_ENV, "").strip()
    try:
        value = float(raw) if raw else _DEFAULT_STARTUP_WINDOW_SEC
    except ValueError:
        return _DEFAULT_STARTUP_WINDOW_SEC
    return value if math.isfinite(value) and value > 0 else _DEFAULT_STARTUP_WINDOW_SEC


def _startup_check_max_exempt() -> int:
    raw = os.environ.get(_STARTUP_MAX_EXEMPT_ENV, "").strip()
    try:
        value = int(raw) if raw else _DEFAULT_STARTUP_MAX_EXEMPT
    except ValueError:
        return _DEFAULT_STARTUP_MAX_EXEMPT
    return value if value >= 0 else _DEFAULT_STARTUP_MAX_EXEMPT


def _session_digest(session_id: Optional[str]) -> Optional[str]:
    """Keyed digest of a client session identity; the identity itself is never kept."""
    if not session_id:
        return None
    data = session_id.encode("utf-8", "replace")
    return hmac.new(_SESSION_DIGEST_KEY, data, hashlib.sha256).hexdigest()


def is_startup_check(body: Optional[bytes]) -> bool:
    """Whether *body* is a client's startup check rather than real work.

    Claude Code opens each session with a non-streaming request for a single
    output token and reads the provider's limit headers from the reply. A 429
    on that request informs the client, which carries on with the session; it
    says nothing about whether the provider is refusing real requests, so it
    must not open the shared circuit for every other session.
    """
    limit = _startup_check_max_tokens()
    if limit <= 0 or not body:
        return False
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict) or data.get("stream") is True:
        return False
    requested = data.get("max_tokens")
    return isinstance(requested, int) and not isinstance(requested, bool) and 0 < requested <= limit


class RateLimitCircuitBreaker:
    """
    Per-provider 429 circuit breaker.

    Records 429 responses in a rolling window.  When the count reaches
    *threshold* within *window_sec* seconds the circuit opens.  While open
    ``is_open()`` returns True — callers should return HTTP 503 without
    forwarding upstream.  After *cooldown_sec* seconds the circuit closes
    automatically and normal forwarding resumes.

    Configuration (env vars at module level, overrideable per-instance):
      TOKENPAK_RATE_LIMIT_WINDOW_SEC   (default 60)
      TOKENPAK_RATE_LIMIT_THRESHOLD    (default 5)
      TOKENPAK_RATE_LIMIT_COOLDOWN_SEC (default 30)
    """

    def __init__(
        self,
        window_sec: Optional[float] = None,
        threshold: Optional[int] = None,
        cooldown_sec: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._window_sec: float = window_sec if window_sec is not None else _RL_WINDOW_SEC
        self._threshold: int = threshold if threshold is not None else _RL_THRESHOLD
        self._cooldown_sec: float = cooldown_sec if cooldown_sec is not None else _RL_COOLDOWN_SEC
        self._clock: Optional[Callable[[], float]] = clock
        self._lock = threading.Lock()
        self._429_times: deque[float] = deque()
        self._opened_at: float = 0.0
        self._is_open: bool = False
        self._startup_checks_ignored: int = 0
        # Sessions whose startup check was exempted inside the current
        # window, as keyed digest -> time, oldest first.
        self._startup_exempt: OrderedDict[str, float] = OrderedDict()

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def record_429(self, *, startup_check: bool = False, session_id: Optional[str] = None) -> None:
        """Record one 429 response.  Opens circuit when threshold is reached.

        A limit response on a client's startup check (see
        :func:`is_startup_check`) is exempt, counted separately and kept out of
        the circuit, only when all of these hold:

        - the request carried a client session identity (*session_id*);
        - that session has not used an exemption within the startup-check
          window (``TOKENPAK_RATE_LIMIT_STARTUP_CHECK_WINDOW_SEC``);
        - fewer than ``TOKENPAK_RATE_LIMIT_STARTUP_CHECK_MAX_EXEMPT``
          exemptions were granted within that window.

        Every other limit response, including a repeat from the same session,
        counts toward the circuit as before. Sessions are remembered only as
        keyed digests, at most the configured number per window.
        """
        with self._lock:
            now = self._now()
            if startup_check and self._grant_startup_exemption(session_id, now):
                self._startup_checks_ignored += 1
                return
            self._429_times.append(now)
            # Expire entries outside the rolling window
            cutoff = now - self._window_sec
            while self._429_times and self._429_times[0] < cutoff:
                self._429_times.popleft()
            if not self._is_open and len(self._429_times) >= self._threshold:
                self._is_open = True
                self._opened_at = now

    def _expire_startup_exemptions(self, now: float) -> None:
        """Forget exemptions older than the startup-check window.  Lock held."""
        cutoff = now - _startup_check_window_sec()
        exempt = self._startup_exempt
        while exempt and next(iter(exempt.values())) <= cutoff:
            exempt.popitem(last=False)

    def _grant_startup_exemption(self, session_id: Optional[str], now: float) -> bool:
        """Spend *session_id*'s one startup-check exemption, if it has one.  Lock held."""
        digest = _session_digest(session_id)
        if digest is None:
            return False
        self._expire_startup_exemptions(now)
        if digest in self._startup_exempt:
            return False
        if len(self._startup_exempt) >= _startup_check_max_exempt():
            return False
        self._startup_exempt[digest] = now
        return True

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def is_open(self) -> bool:
        """Return True if the circuit is open (caller should return 503)."""
        with self._lock:
            if not self._is_open:
                return False
            # Auto-close after cooldown
            if self._now() - self._opened_at >= self._cooldown_sec:
                self._is_open = False
                self._429_times.clear()
                self._opened_at = 0.0
                return False
            return True

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """Manually reset to closed state.  Use in tests only."""
        with self._lock:
            self._is_open = False
            self._429_times.clear()
            self._opened_at = 0.0
            self._startup_checks_ignored = 0
            self._startup_exempt.clear()

    def status(self) -> dict[str, object]:
        """Return a status dict suitable for health-check endpoints."""
        with self._lock:
            now = self._now()
            self._expire_startup_exemptions(now)
            cooldown_remaining: Optional[float] = None
            if self._is_open:
                remaining = self._cooldown_sec - (now - self._opened_at)
                cooldown_remaining = round(max(0.0, remaining), 1)
            return {
                "is_open": self._is_open,
                "window_sec": self._window_sec,
                "threshold": self._threshold,
                "cooldown_sec": self._cooldown_sec,
                "recent_429s_in_window": len(self._429_times),
                "startup_check_429s_ignored": self._startup_checks_ignored,
                "startup_check_exemptions_in_window": len(self._startup_exempt),
                "cooldown_remaining_sec": cooldown_remaining,
            }


class RateLimitCircuitBreakerRegistry:
    """Thread-safe per-provider registry of :class:`RateLimitCircuitBreaker` instances."""

    def __init__(
        self,
        window_sec: Optional[float] = None,
        threshold: Optional[int] = None,
        cooldown_sec: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._window_sec = window_sec
        self._threshold = threshold
        self._cooldown_sec = cooldown_sec
        self._clock: Optional[Callable[[], float]] = clock
        self._breakers: dict[str, RateLimitCircuitBreaker] = {}
        self._lock = threading.Lock()

    def _get_or_create(self, provider: str) -> RateLimitCircuitBreaker:
        with self._lock:
            if provider not in self._breakers:
                self._breakers[provider] = RateLimitCircuitBreaker(
                    window_sec=self._window_sec,
                    threshold=self._threshold,
                    cooldown_sec=self._cooldown_sec,
                    clock=self._clock,
                )
            return self._breakers[provider]

    def record_429(
        self, provider: str, *, startup_check: bool = False, session_id: Optional[str] = None
    ) -> None:
        """Record a 429 for *provider*.  May open the circuit.

        See :meth:`RateLimitCircuitBreaker.record_429` for the one bounded
        exemption a session's startup check can receive.
        """
        self._get_or_create(provider).record_429(startup_check=startup_check, session_id=session_id)

    def is_open(self, provider: str) -> bool:
        """Return True if the rate-limit circuit is open for *provider*."""
        return self._get_or_create(provider).is_open()

    def reset(self, provider: str) -> None:
        self._get_or_create(provider).reset()

    def reset_all(self) -> None:
        with self._lock:
            breakers = list(self._breakers.values())
        for b in breakers:
            b.reset()

    def all_statuses(self) -> dict[str, dict[str, object]]:
        with self._lock:
            items = list(self._breakers.items())
        return {name: b.status() for name, b in items}


# Module-level singleton for rate-limit circuit breakers
_rl_registry: Optional[RateLimitCircuitBreakerRegistry] = None
_rl_registry_lock = threading.Lock()


def get_rate_limit_registry() -> RateLimitCircuitBreakerRegistry:
    """Return the global rate-limit circuit breaker registry (created on first call)."""
    global _rl_registry
    with _rl_registry_lock:
        if _rl_registry is None:
            _rl_registry = RateLimitCircuitBreakerRegistry()
    return _rl_registry


def _reset_rl_registry_for_testing(
    window_sec: Optional[float] = None,
    threshold: Optional[int] = None,
    cooldown_sec: Optional[float] = None,
    clock: Optional[Callable[[], float]] = None,
) -> RateLimitCircuitBreakerRegistry:
    """Replace the global rate-limit registry with a fresh instance.  ONLY for tests."""
    global _rl_registry
    with _rl_registry_lock:
        _rl_registry = RateLimitCircuitBreakerRegistry(
            window_sec=window_sec,
            threshold=threshold,
            cooldown_sec=cooldown_sec,
            clock=clock,
        )
    return _rl_registry
