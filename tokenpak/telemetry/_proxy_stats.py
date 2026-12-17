"""
tokenpak.proxy.stats — Real-time metrics collector for the TokenPak proxy.

Provides a thread-safe StatsCollector class that tracks:
  - Uptime and request throughput
  - Compression ratios (tokens before/after)
  - Model routing breakdown
  - Error rates by type
  - Vault search cache hit/miss rates
  - Latest request latency

Usage:
    from tokenpak.proxy.stats import STATS

    STATS.record_request(model="anthropic/claude-3-5-sonnet",
                         tokens_in=1000, tokens_out=400,
                         compressed=True, latency_ms=120)
    STATS.record_error("AUTH_001")
    STATS.record_vault_search(hit=True)

    payload = STATS.snapshot()   # → dict matching /stats JSON schema
"""

from __future__ import annotations

__all__ = (
    "CompressionStats",
    "MAX_LOG_BYTES",
    "ROLLING_WINDOW",
    "STATS",
    "StatsCollector",
    "build_health_response",
    "build_stats_response",
    "get_compression_stats",
    "get_stats_collector",
    "reset_singleton",
    "reset_stats_collector",
    "to_text",
)


import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Optional, TypedDict


class _CompressionSnapshot(TypedDict):
    tokens_before: int
    tokens_after: int
    ratio: float
    compressed: int
    skipped: int


class _VaultSearchSnapshot(TypedDict):
    cache_hits: int
    cache_misses: int
    hit_rate: float


class StatsSnapshot(TypedDict):
    uptime_seconds: float
    requests_total: int
    requests_per_sec: float
    compression: _CompressionSnapshot
    routing: dict[str, int]
    errors: dict[str, int]
    vault_search: _VaultSearchSnapshot
    latest_request_ms: float | None
    timestamp: str


class StatsCollector:
    """Thread-safe metrics collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start_time: float = time.monotonic()

        # Request counters
        self._requests_total: int = 0
        self._compressed_total: int = 0
        self._skipped_total: int = 0

        # Token counters
        self._tokens_before: int = 0  # raw input tokens (before compression)
        self._tokens_after: int = 0  # tokens actually sent upstream

        # Routing breakdown  { "anthropic/claude-3-5-sonnet": 12, ... }
        self._routing: dict[str, int] = {}

        # Error counts  { "AUTH_001": 3, ... }
        self._errors: dict[str, int] = {}

        # Vault search cache
        self._vault_hits: int = 0
        self._vault_misses: int = 0

        # Latest request latency (ms)
        self._latest_latency_ms: Optional[float] = None

    # ------------------------------------------------------------------
    # Recording helpers
    # ------------------------------------------------------------------

    def record_request(
        self,
        model: str = "unknown",
        tokens_in: int = 0,
        tokens_out: int = 0,
        compressed: bool = False,
        tokens_saved: int = 0,
        latency_ms: float = 0.0,
    ) -> None:
        """Record a completed proxy request."""
        with self._lock:
            self._requests_total += 1
            raw_in = tokens_in + tokens_saved  # tokens_in = sent; raw = sent + saved
            self._tokens_before += raw_in
            self._tokens_after += tokens_in
            if compressed:
                self._compressed_total += 1
            else:
                self._skipped_total += 1
            # Routing breakdown — normalise key
            key = self._normalise_model(model)
            self._routing[key] = self._routing.get(key, 0) + 1
            self._latest_latency_ms = latency_ms

    def record_error(self, error_code: str) -> None:
        """Record a proxy error by code (e.g. 'AUTH_001')."""
        with self._lock:
            self._errors[error_code] = self._errors.get(error_code, 0) + 1

    def record_vault_search(self, hit: bool) -> None:
        """Record a vault search cache event."""
        with self._lock:
            if hit:
                self._vault_hits += 1
            else:
                self._vault_misses += 1

    def reset(self) -> None:
        """Reset all counters (start_time included)."""
        with self._lock:
            self._start_time = time.monotonic()
            self._requests_total = 0
            self._compressed_total = 0
            self._skipped_total = 0
            self._tokens_before = 0
            self._tokens_after = 0
            self._routing = {}
            self._errors = {}
            self._vault_hits = 0
            self._vault_misses = 0
            self._latest_latency_ms = None

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    def snapshot(self) -> StatsSnapshot:
        """Return a JSON-serialisable metrics snapshot."""
        with self._lock:
            uptime = time.monotonic() - self._start_time
            rps = self._requests_total / max(uptime, 1.0)

            before = self._tokens_before
            after = self._tokens_after
            ratio = round(after / before, 4) if before > 0 else 0.0

            total_errors = sum(self._errors.values())

            total_searches = self._vault_hits + self._vault_misses
            hit_rate = round(self._vault_hits / total_searches, 4) if total_searches > 0 else 0.0

            return {
                "uptime_seconds": round(uptime, 2),
                "requests_total": self._requests_total,
                "requests_per_sec": round(rps, 4),
                "compression": {
                    "tokens_before": before,
                    "tokens_after": after,
                    "ratio": ratio,
                    "compressed": self._compressed_total,
                    "skipped": self._skipped_total,
                },
                "routing": dict(self._routing),
                "errors": {
                    **dict(self._errors),
                    "total": total_errors,
                },
                "vault_search": {
                    "cache_hits": self._vault_hits,
                    "cache_misses": self._vault_misses,
                    "hit_rate": hit_rate,
                },
                "latest_request_ms": self._latest_latency_ms,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise_model(model: str) -> str:
        """Map raw model strings to canonical routing bucket names."""
        m = model.lower()
        if "claude" in m or "anthropic" in m:
            return "anthropic_claude"
        if "gemini" in m or "google" in m:
            return "google_gemini"
        if "gpt" in m or "openai" in m or "o1" in m or "o3" in m:
            return "openai"
        if "ollama" in m or "llama" in m or "mistral" in m:
            return "ollama"
        return model  # keep unknown as-is

    def to_dict(self) -> StatsSnapshot:
        """Return the metrics snapshot through the legacy method name."""
        return self.snapshot()

    def to_text(self) -> str:
        """Return plaintext representation suitable for shell tooling."""
        data = self.snapshot()
        compression = data["compression"]
        vault = data["vault_search"]
        lines = [
            f"uptime_seconds={data['uptime_seconds']}",
            f"requests_total={data['requests_total']}",
            f"requests_per_sec={data['requests_per_sec']}",
            f"compression_ratio={compression['ratio']}",
            f"tokens_before={compression['tokens_before']}",
            f"tokens_after={compression['tokens_after']}",
            f"compressed={compression['compressed']}",
            f"skipped={compression['skipped']}",
            f"errors_total={data['errors']['total']}",
            f"vault_hit_rate={vault['hit_rate']}",
            f"vault_hits={vault['cache_hits']}",
            f"vault_misses={vault['cache_misses']}",
            f"latest_request_ms={data['latest_request_ms']}",
            f"timestamp={data['timestamp']}",
        ]
        for provider, count in data["routing"].items():
            lines.append(f"routing_{provider}={count}")
        for code, count in data["errors"].items():
            if code != "total":
                lines.append(f"error_{code}={count}")
        return "\n".join(lines)


def to_text(self: StatsCollector) -> str:
    """Return the legacy module-level plaintext rendering helper."""
    return self.to_text()


# ---------------------------------------------------------------------------
# Module-level singleton — import and use directly
# ---------------------------------------------------------------------------
STATS = StatsCollector()

# ---- Singleton helpers ----
_SINGLETON_LOCK = threading.Lock()
_SINGLETON: Optional[StatsCollector] = None


def get_stats_collector() -> StatsCollector:
    """Return the process-global StatsCollector (same as STATS)."""
    global _SINGLETON
    if _SINGLETON is None:
        with _SINGLETON_LOCK:
            if _SINGLETON is None:
                _SINGLETON = STATS
    return _SINGLETON


def reset_stats_collector() -> None:
    """Replace the global singleton with a fresh instance (for testing)."""
    global _SINGLETON, STATS
    with _SINGLETON_LOCK:
        _SINGLETON = StatsCollector()
        # Update module-level STATS as well
        STATS = _SINGLETON


def build_health_response(
    *,
    session: Mapping[str, object],
    compilation_mode: str,
    vault_info: Mapping[str, object],
    router_info: Mapping[str, object],
    router_enabled: bool,
    capsule_available: bool,
    canon_available: bool,
    skeleton_enabled: bool,
    shadow_enabled: bool,
    budget_total_tokens: int,
    tool_registry_stats: Mapping[str, object],
    tool_registry_available: bool,
    term_resolver_enabled: bool,
    term_resolver_available: bool,
    term_resolver_top_k: int,
    term_resolver_max_bytes: int,
    query_expansion_enabled: bool,
    upstream_timeout: int,
    provider_circuits: Mapping[str, Mapping[str, object]],
    request_latencies: list[float],
) -> dict[str, object]:
    """
    Assemble the /health endpoint response dict.

    All inputs are passed explicitly so this function is pure and testable.

    Args:
        session: Session-level counters dict.
        compilation_mode: Active compilation mode string.
        vault_info: Dict with ``available``, ``blocks``, ``path`` keys.
        router_info: Dict returned by the router health helper.
        router_enabled: Whether request routing is enabled.
        capsule_available: Whether the capsule builder is initialised.
        canon_available: Whether canon resolution is active.
        skeleton_enabled: Whether skeleton mode is active.
        shadow_enabled: Whether shadow reader is active.
        budget_total_tokens: Configured token budget ceiling.
        tool_registry_stats: Stats dict from ToolSchemaRegistry (may be empty).
        tool_registry_available: Whether the tool registry is available.
        term_resolver_enabled: Whether term resolver middleware is active.
        term_resolver_available: Whether a TermResolver instance exists.
        term_resolver_top_k: Configured top-k for term resolution.
        term_resolver_max_bytes: Configured max bytes per term card.
        query_expansion_enabled: Whether BM25 query expansion is active.
        upstream_timeout: Upstream timeout in seconds.
        provider_circuits: Dict of circuit-breaker state per provider.
        request_latencies: Sorted list of recent request latency values (ms).

    Returns:
        JSON-serialisable dict suitable for ``self._send_json()``.
    """
    lats = sorted(request_latencies)
    latency_info = {
        "p50_latency_ms": lats[int(len(lats) * 0.50)] if lats else 0,
        "p99_latency_ms": lats[int(len(lats) * 0.99)] if lats else 0,
        "samples": len(lats),
    }

    return {
        "status": "ok",
        "compilation_mode": compilation_mode,
        "vault_index": vault_info,
        "router": {"enabled": router_enabled, **router_info},
        "capsule_available": capsule_available,
        "canon": {
            "enabled": canon_available,
            "session_hits": session.get("canon_hits", 0),
        },
        "skeleton": {"enabled": skeleton_enabled},
        "shadow_reader": {"enabled": shadow_enabled},
        "budget": {"enabled": True, "total_tokens": budget_total_tokens},
        "tool_schema_registry": {
            "enabled": tool_registry_available,
            **(tool_registry_stats if tool_registry_available else {}),
        },
        "term_resolver": {
            "enabled": term_resolver_enabled,
            "available": term_resolver_available,
            "top_k": term_resolver_top_k,
            "max_bytes_per_card": term_resolver_max_bytes,
        },
        "query_expansion": {"enabled": query_expansion_enabled},
        "cache_poison_removal": {"enabled": True},
        "upstream_timeout_seconds": upstream_timeout,
        "circuit_breakers": {
            p: {"open": cb["open"], "failures": cb["failures"]}
            for p, cb in provider_circuits.items()
        },
        "stats": {
            "requests": session.get("requests", 0),
            "input_tokens": session.get("input_tokens", 0),
            "sent_input_tokens": session.get("sent_input_tokens", 0),
            "saved_tokens": session.get("saved_tokens", 0),
            "errors": session.get("errors", 0),
            "cache_hits": session.get("cache_hits", 0),
            "cache_misses": session.get("cache_misses", 0),
            "cost": session.get("cost", 0),
        },
        "latency": latency_info,
    }


def build_stats_response(
    *,
    session: Mapping[str, object],
    compilation_mode: str,
    vault_info: Mapping[str, object],
    router_enabled: bool,
    capsule_available: bool,
    compression_timeouts: int,
    max_compression_time_ms: int,
    canon_available: bool,
    skeleton_enabled: bool,
    shadow_enabled: bool,
    budget_total_tokens: int,
    monitor_today: object,
    monitor_by_model: object,
    monitor_recent: object,
) -> dict[str, object]:
    """
    Assemble the /stats endpoint response dict.

    All inputs are passed explicitly so this function is pure and testable.

    Args:
        session: Full session-level counters dict.
        compilation_mode: Active compilation mode string.
        vault_info: Dict with ``available``, ``blocks``, ``last_timing_ms`` keys.
        router_enabled: Whether request routing is enabled.
        capsule_available: Whether the capsule builder is initialised.
        compression_timeouts: Count of compression timeouts this session.
        max_compression_time_ms: Configured compression timeout ceiling (ms).
        canon_available: Whether canon resolution is active.
        skeleton_enabled: Whether skeleton mode is active.
        shadow_enabled: Whether shadow reader is active.
        budget_total_tokens: Configured token budget ceiling.
        monitor_today: Today's stats from the Monitor instance.
        monitor_by_model: Per-model stats from the Monitor instance.
        monitor_recent: Recent request list from the Monitor instance.

    Returns:
        JSON-serialisable dict suitable for ``self._send_json()``.
    """
    return {
        "session": session,
        "compilation_mode": compilation_mode,
        "vault_index": vault_info,
        "router": {"enabled": router_enabled},
        "capsule_available": capsule_available,
        "compression_timeouts": compression_timeouts,
        "max_compression_time_ms": max_compression_time_ms,
        "canon": {
            "enabled": canon_available,
            "session_hits": session.get("canon_hits", 0),
            "tokens_saved": session.get("canon_tokens_saved", 0),
        },
        "skeleton": {"enabled": skeleton_enabled},
        "shadow_reader": {"enabled": shadow_enabled},
        "budget": {"enabled": True, "total_tokens": budget_total_tokens},
        "today": monitor_today,
        "by_model": monitor_by_model,
        "recent": monitor_recent,
    }


# ---------------------------------------------------------------------------
# CompressionStats — compression telemetry tracker used by tests
# ---------------------------------------------------------------------------
import collections as _collections
import json as _json
import os as _os
import pathlib as _pathlib
import sys as _sys
import threading as _threading


# Canonical compression-events sink. The proxy, the telemetry demo writer,
# and the dashboard/analytics readers all use compression_events.jsonl;
# the previous default (compression.log) was never written or read by
# anything.
def default_log_path() -> "_pathlib.Path":
    """Compression event log, resolved at call time.

    Bound to the legacy home at import, so the proxy appended events to a
    different tree than the one the CLI reads under TOKENPAK_HOME.
    """
    from tokenpak import _paths

    # A scoped profile can start empty even when the user's usual profile
    # has a log. Keep reads, demo cleanup and shutdown appends together.
    if _os.environ.get(_paths.ENV_VAR, "").strip():
        return _paths.write_home() / "compression_events.jsonl"
    found = _paths.resolve_existing("compression_events.jsonl")
    return found if found is not None else _paths.write_home() / "compression_events.jsonl"


MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MB
ROLLING_WINDOW = 1000  # last N events for rolling stats

_compression_singleton: "CompressionStats | None" = None
_compression_lock = _threading.Lock()


class CompressionStats:
    """Thread-safe compression telemetry collector."""

    def __init__(self, log_path: "str | _pathlib.Path | None" = None) -> None:
        # Default resolved here, not in the signature: a default argument is
        # evaluated once at import, which is how this got pinned to the
        # legacy home for the life of the process.
        # The default log is resolved again under the lock at each shutdown
        # append, so a home migration during the session is followed.
        self._follow_home = log_path is None
        if log_path is None:
            log_path = default_log_path()
        self.log_path = _pathlib.Path(log_path)
        self._lock = _threading.Lock()
        self._requests_total = 0
        self._requests_errors = 0
        # Bounded to the rolling window: these previously grew one entry per
        # request for the life of the process (unbounded RSS growth on a
        # long-running proxy). Totals are tracked separately above; the
        # per-request samples only feed rolling averages.
        self._ratios: _collections.deque[float] = _collections.deque(maxlen=ROLLING_WINDOW)
        self._latencies: _collections.deque[int] = _collections.deque(maxlen=ROLLING_WINDOW)

    def record_compression(
        self,
        model: str,
        tokens_in: int,
        tokens_out: int,
        ratio: float,
        latency_ms: int,
        status: str = "ok",
    ) -> dict[str, object]:
        with self._lock:
            self._requests_total += 1
            if status != "ok":
                self._requests_errors += 1
            self._ratios.append(ratio)
            self._latencies.append(latency_ms)
            event = {
                "model": model,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "ratio": ratio,
                "latency_ms": latency_ms,
                "status": status,
            }
        return event

    def flush_shutdown_record(self, record: Mapping[str, object]) -> bool:
        """Append a shutdown summary record to the events JSONL file.

        Called by the proxy's graceful-shutdown path so session totals
        survive across restarts. Before appending, rotate an active file
        at or above MAX_LOG_BYTES into a single .jsonl.1 backup. A linked
        log or backup keeps its link: the records move between the files the
        links name. If rotation fails, the record is still appended.
        The log is chosen while its lock is held. If the lock file cannot be
        created, the record is appended without it, with a warning.
        Synchronous and durable before return
        (flush + fsync). Write failures are tolerated: they are counted
        as a dropped write on stderr and ``False`` is returned instead of
        raising, so a bad telemetry path can never break shutdown.
        """
        line = _json.dumps(record, default=str)
        from tokenpak.telemetry._event_log import (
            EventLogLockError,
            active_event_log,
            event_writer,
        )

        try:
            with self._lock:
                try:
                    locked = (
                        active_event_log() if self._follow_home else event_writer(self.log_path)
                    )
                    with locked as path:
                        if path is None:  # pragma: no cover - active_event_log creates the home
                            raise OSError("no compression event log")
                        self.log_path = path
                        _append_record(path, line)
                except EventLogLockError as exc:
                    print(
                        f"[TokenPak] telemetry lock unavailable, appending without it: {exc}",
                        file=_sys.stderr,
                    )
                    if self._follow_home:
                        self.log_path = default_log_path()
                    _append_record(self.log_path, line)
            return True
        except OSError as exc:
            print(
                f"[TokenPak] telemetry write dropped (shutdown_record): {exc}",
                file=_sys.stderr,
            )
            return False

    def get_stats(self) -> dict[str, object]:
        with self._lock:
            n = len(self._ratios)
            return {
                "requests_total": self._requests_total,
                "requests_errors": self._requests_errors,
                "avg_ratio": sum(self._ratios) / n if n else 0.0,
                "avg_latency_ms": sum(self._latencies) // n if n else 0,
            }


def _append_record(path: "_pathlib.Path", line: str) -> None:
    """Rotate a full log, then append *line* durably."""
    from tokenpak.telemetry._event_log import rotate_event_log

    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if size >= MAX_LOG_BYTES:
        try:
            rotate_event_log(path)
        except OSError as exc:
            print(f"[TokenPak] telemetry rotation skipped: {exc}", file=_sys.stderr)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
        _os.fsync(fh.fileno())


def get_compression_stats() -> CompressionStats:
    global _compression_singleton
    if _compression_singleton is None:
        with _compression_lock:
            if _compression_singleton is None:
                _compression_singleton = CompressionStats()
    return _compression_singleton


def reset_singleton() -> None:
    global _compression_singleton
    with _compression_lock:
        _compression_singleton = CompressionStats()
