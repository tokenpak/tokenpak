"""
TokenPak Proxy Degradation Tracker

Thread-safe tracker for graceful degradation events:
  - Compression failures (request passed through uncompressed)
  - Provider failovers (primary failed, fallback used)
  - Config fallbacks (invalid config defaulted)

Accessible via:
  - GET /degradation  (proxy endpoint)
  - `tokenpak status` CLI
  - DegradationTracker singleton (module-level)
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List

# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------


class DegradationEventType:
    COMPRESSION_FAILURE = "compression_failure"  # Hook raised, original forwarded
    PROVIDER_FAILOVER = "provider_failover"  # Primary failed, fallback used
    CONFIG_FALLBACK = "config_fallback"  # Bad config, defaults applied
    STARTUP_WARNING = "startup_warning"  # Non-fatal startup issue
    VAULT_INDEX_STALE = (
        "vault_index_stale"  # index.json unreadable/corrupt; serving prior/empty state
    )


# ---------------------------------------------------------------------------
# Degradation event
# ---------------------------------------------------------------------------


@dataclass
class DegradationEvent:
    timestamp: str
    event_type: str
    detail: str
    recovered: bool = True  # True = user still got a response (graceful)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "detail": self.detail,
            "recovered": self.recovered,
        }


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------


class DegradationTracker:
    """
    Thread-safe, bounded in-memory log of degradation events.

    Usage::

        from tokenpak.proxy.degradation import get_degradation_tracker
        tracker = get_degradation_tracker()
        tracker.record("compression_failure", "CompressionError: …", recovered=True)
    """

    _MAX_EVENTS = 50
    # Events within this window count as "currently degraded"
    _DEGRADED_WINDOW_SECONDS = 600  # 10 minutes

    def __init__(self) -> None:
        self._events: deque[DegradationEvent] = deque(maxlen=self._MAX_EVENTS)
        self._lock = threading.Lock()
        # Counters (never reset, lifetime totals)
        self._compression_failures: int = 0
        self._provider_failovers: int = 0
        self._vault_index_load_failures: int = 0

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def record(
        self,
        event_type: str,
        detail: str,
        recovered: bool = True,
    ) -> None:
        """Record a degradation event."""
        ts = datetime.now(timezone.utc).isoformat()
        event = DegradationEvent(
            timestamp=ts,
            event_type=event_type,
            detail=detail,
            recovered=recovered,
        )
        with self._lock:
            self._events.append(event)
            if event_type == DegradationEventType.COMPRESSION_FAILURE:
                self._compression_failures += 1
            elif event_type == DegradationEventType.PROVIDER_FAILOVER:
                self._provider_failovers += 1
            elif event_type == DegradationEventType.VAULT_INDEX_STALE:
                self._vault_index_load_failures += 1

    def record_compression_failure(self, exc: Exception | str) -> None:
        """Shortcut: record a compression/hook failure, by its class or class name.

        The text of the error can quote the request, and the events are shown
        by an endpoint, so it is not kept.
        """
        self.record(
            DegradationEventType.COMPRESSION_FAILURE,
            exc if isinstance(exc, str) else type(exc).__name__,
            recovered=True,
        )

    def record_provider_failover(self, from_provider: str, to_provider: str, reason: str) -> None:
        """Shortcut: record a provider failover."""
        self.record(
            DegradationEventType.PROVIDER_FAILOVER,
            f"{from_provider} → {to_provider}: {reason}",
            recovered=True,
        )

    def record_config_fallback(self, detail: str) -> None:
        """Shortcut: record a config fallback."""
        self.record(DegradationEventType.CONFIG_FALLBACK, detail, recovered=True)

    def record_vault_index_load_failure(
        self, reason: str, exc: BaseException, *, cold_start: bool
    ) -> None:
        """Shortcut: record a corrupt/unreadable vault ``index.json``.

        ``cold_start=True`` — no generation has ever loaded successfully, so
        the proxy keeps running with an empty vault index (no fallback data
        exists yet) until a later reload succeeds.

        ``cold_start=False`` — a previously loaded generation already exists
        in memory and keeps being served unchanged (stale, not fresh) while
        this reload attempt is discarded.
        """
        variant = "cold_start_empty" if cold_start else "warm_reload_stale"
        self.record(
            DegradationEventType.VAULT_INDEX_STALE,
            f"variant={variant} reason={reason}: {type(exc).__name__}: {exc}",
            recovered=not cold_start,
        )

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def is_degraded(self) -> bool:
        """True if there was a runtime degradation event in the last 10 minutes.

        Startup warnings with recovered=True are excluded — they indicate the
        server started successfully despite the warning and do not represent
        ongoing degradation.
        """
        with self._lock:
            # Exclude startup warnings that were handled gracefully (recovered=True).
            # These are informational; the server is still fully functional.
            degrading_events = [
                e
                for e in self._events
                if not (e.event_type == DegradationEventType.STARTUP_WARNING and e.recovered)
            ]
            if not degrading_events:
                return False
            last = degrading_events[-1]
        try:
            ts = datetime.fromisoformat(last.timestamp)
            age = (datetime.now(timezone.utc) - ts).total_seconds()
            return age < self._DEGRADED_WINDOW_SECONDS
        except Exception:
            return False

    def get_recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Return the most recent events (newest first)."""
        with self._lock:
            events = list(self._events)
        return [e.to_dict() for e in reversed(events[-limit:])]

    def summary(self) -> Dict[str, Any]:
        """Return a summary dict for status display and the /degradation endpoint."""
        with self._lock:
            total_comp = self._compression_failures
            total_fo = self._provider_failovers
            total_vault = self._vault_index_load_failures
            recent = list(self._events)[-10:]

        is_deg = self.is_degraded()
        return {
            "is_degraded": is_deg,
            "status": "degraded" if is_deg else "healthy",
            "lifetime_compression_failures": total_comp,
            "lifetime_provider_failovers": total_fo,
            "lifetime_vault_index_load_failures": total_vault,
            "recent_events": [e.to_dict() for e in reversed(recent)],
            "message": (
                "⚠️  Proxy is running in degraded mode — some features reduced, "
                "but requests are still being served."
                if is_deg
                else "✅  Proxy is running normally."
            ),
        }


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_tracker = DegradationTracker()


def get_degradation_tracker() -> DegradationTracker:
    """Return the global degradation tracker."""
    return _tracker
