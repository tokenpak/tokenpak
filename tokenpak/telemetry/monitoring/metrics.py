"""
tokenpak/monitoring/metrics.py

Prometheus metrics collection for the TokenPak proxy server (port 8766).

Exposes a ``ProxyMetricsCollector`` that renders all required metrics in
Prometheus text exposition format.  Designed to be called from the
``GET /metrics`` handler in the proxy server's HTTP handler.

Metrics exported:
    tokenpak_requests_total        (counter, labels: provider, model)
    tokenpak_tokens_saved_total    (counter, labels: provider)
    tokenpak_cache_entries         (gauge)
    tokenpak_cache_memory_bytes    (gauge)
    tokenpak_cache_hit_ratio       (gauge)
    tokenpak_proxy_latency_ms      (histogram, labels: provider)
    tokenpak_up                    (gauge — 1=healthy, 0=down)

Data sources:
    1. Request ledger (``monitor.db``) — requests, removed tokens and latency by model
    2. Proxy session — the totals of this process, when the ledger cannot be read
    3. CacheRegistry — live cache stats

Usage::

    from tokenpak.telemetry.monitoring.metrics import ProxyMetricsCollector

    collector = ProxyMetricsCollector(proxy_server=ps)
    text = collector.collect()
    # Return as Content-Type: text/plain; version=0.0.4; charset=utf-8
"""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokenpak.core._ledger_rows import ANSWERED as _ANSWERED
from tokenpak.core._usage_facts import removed_sql as _removed_sql
from tokenpak.core.paths import get_db_path as _get_db_path
from tokenpak.models import detect_provider as _detect_provider
from tokenpak.security.retention_policy import _redact_export_text
from tokenpak.telemetry._sqlite_uri import readonly_uri as _readonly_uri

logger = logging.getLogger(__name__)

# Latency histogram bucket boundaries in milliseconds
_LATENCY_BUCKETS_MS = [50, 100, 250, 500, 1000, 2500, 5000, 10000]

# A client chooses the model name. So the first models of the ledger keep their name as
# a label and all later ones share one: a label value must not come and go.
_MAX_MODELS = 100
_MAX_NAME = 128


# ---------------------------------------------------------------------------
# Prometheus text format helpers
# ---------------------------------------------------------------------------


def _escape_label_value(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _label_str(**labels: str) -> str:
    parts = [f'{k}="{_escape_label_value(str(v))}"' for k, v in labels.items() if v]
    return "{" + ",".join(parts) + "}" if parts else ""


def _fmt(v: float) -> str:
    if v == float("inf"):
        return "+Inf"
    if v != v:
        return "NaN"
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return f"{v:.6g}"


def _add_latency(total: Dict[str, Any], part: Dict[str, Any]) -> None:
    total["count"] += part["count"]
    total["sum_ms"] += part["sum_ms"]
    for le, count in part["buckets"].items():
        total["buckets"][le] = total["buckets"].get(le, 0) + count


# ---------------------------------------------------------------------------
# ProxyMetricsCollector
# ---------------------------------------------------------------------------


class ProxyMetricsCollector:
    """
    Collects and renders TokenPak proxy metrics in Prometheus text format.

    Parameters
    ----------
    proxy_server : ProxyServer, optional
        Live proxy server instance. Its monitor names the request ledger.
    db_path : str or Path, optional
        Path to the request ledger. Without it and without a proxy server,
        the usual ``monitor.db`` of this home.
    """

    def __init__(
        self,
        proxy_server: Optional[Any] = None,
        db_path: Optional[Any] = None,
    ) -> None:
        self._ps = proxy_server
        self._db_path = Path(db_path) if db_path else None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def collect(self) -> str:
        """Collect all metrics and return Prometheus text format string."""
        lines: List[str] = []
        try:
            db_rows = self._query_ledger()

            # Always-available live data
            session = self._get_session()
            cache = self._get_cache_metrics()
            latency = self._get_latency_data(db_rows)
            is_up = self._get_up_status()

            # Emit all metric families
            self._emit_requests_total(lines, db_rows, session)
            self._emit_tokens_saved_total(lines, db_rows, session)
            self._emit_cache_entries(lines, cache)
            self._emit_cache_memory_bytes(lines, cache)
            self._emit_cache_hit_ratio(lines, cache, session)
            self._emit_latency_histogram(lines, latency)
            self._emit_up(lines, is_up)

        except Exception as exc:
            logger.error("ProxyMetricsCollector.collect() failed: %s", exc)
            lines.append(f"# ERROR collecting metrics: {exc}")

        lines.append("")  # Prometheus expects a trailing newline
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Data collection helpers
    # ------------------------------------------------------------------

    def _ledger_path(self) -> Optional[Path]:
        if self._db_path is not None:
            return self._db_path
        if self._ps is None:
            return _get_db_path("monitor.db")
        path = getattr(getattr(self._ps, "monitor", None), "db_path", None)
        return Path(path) if isinstance(path, (str, os.PathLike)) else None

    def _query_ledger(self) -> List[Dict[str, Any]]:
        """Return the counts of each model, or an empty list without a ledger.

        Keys: provider, model, requests, tokens_saved (what compression by
        TokenPak removed; a cache read is none), and ``latency`` as
        :meth:`_get_latency_data` returns it.
        """
        path = self._ledger_path()
        try:
            if path is None or not path.exists():
                return []
            valid = "typeof(latency_ms) IN ('integer', 'real') AND latency_ms >= 0"
            buckets = ", ".join(
                f"COUNT(CASE WHEN {valid} AND latency_ms <= {le} THEN 1 END)"
                for le in _LATENCY_BUCKETS_MS
            )
            with closing(sqlite3.connect(_readonly_uri(path), uri=True, timeout=2.0)) as conn:
                columns = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(requests)")}
                rows = conn.execute(f"""
                    SELECT COALESCE(NULLIF(model, ''), 'unknown') AS name,
                           COUNT(*),
                           TOTAL(CASE WHEN {_ANSWERED} THEN {_removed_sql(columns)} END),
                           TOTAL(CASE WHEN {valid} THEN latency_ms END),
                           COUNT(CASE WHEN {valid} THEN 1 END),
                           {buckets}
                    FROM requests
                    GROUP BY name
                    ORDER BY MIN(rowid)
                """).fetchall()
        except (OSError, sqlite3.Error) as exc:
            logger.debug("Request ledger skipped: %s", exc)
            return []

        result: Dict[tuple[str, str], Dict[str, Any]] = {}
        for index, (name, requests, saved, total_ms, timed, *counts) in enumerate(rows):
            provider = _detect_provider(str(name))
            # Hidden before the cut: a part of a secret would not be found.
            model = _redact_export_text(str(name))[:_MAX_NAME] if index < _MAX_MODELS else "other"
            latency = {
                "count": timed,
                "sum_ms": total_ms,
                "buckets": dict(zip([*_LATENCY_BUCKETS_MS, float("inf")], [*counts, timed])),
            }
            row = result.get((provider, model))
            if row is None:
                result[provider, model] = {
                    "provider": provider,
                    "model": model,
                    "requests": requests,
                    "tokens_saved": int(saved),
                    "latency": latency,
                }
            else:
                row["requests"] += requests
                row["tokens_saved"] += int(saved)
                _add_latency(row["latency"], latency)
        return list(result.values())

    def _get_session(self) -> Dict[str, Any]:
        """Return proxy session dict (or empty defaults)."""
        defaults: Dict[str, Any] = {
            "requests": 0,
            "saved_tokens": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "errors": 0,
            "cost": 0.0,
            "cost_saved": 0.0,
        }
        if self._ps is None:
            return defaults
        try:
            s = self._ps.session
            return {**defaults, **s}
        except Exception:
            return defaults

    def _get_cache_metrics(self) -> Dict[str, Any]:
        """Return cache entries, memory bytes, and hit-ratio from CacheRegistry."""
        defaults = {"entries": 0, "memory_bytes": 0, "hit_ratio": 0.0}
        try:
            import sys as _sys

            from tokenpak.cache.registry import CacheRegistry

            summary = CacheRegistry.summary()
            total_entries = sum(int(v.get("size", 0)) for v in summary.values())
            # Estimate memory for each registered cache
            total_bytes = 0
            for name in CacheRegistry.names():
                cache = CacheRegistry.get(name)
                if cache is not None and hasattr(cache, "_store"):
                    store = getattr(cache, "_store", {})
                    # sys.getsizeof gives a rough per-object estimate
                    total_bytes += sum(
                        _sys.getsizeof(k) + _sys.getsizeof(v) for k, v in store.items()
                    )
                    total_bytes += _sys.getsizeof(store)
            defaults["entries"] = total_entries
            defaults["memory_bytes"] = total_bytes
        except Exception as exc:
            logger.debug("Cache metrics unavailable: %s", exc)
        return defaults

    def _get_latency_data(self, rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """
        Return the latency histogram of each provider from the ledger rows.

        Returns dict: {provider: {count, sum_ms, buckets: {le_ms: cumulative_count}}}.
        Without a ledger there is none: the proxy keeps only its last latencies in
        memory, and a histogram that forgets requests gives wrong rates.
        """
        result: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            total = result.setdefault(row["provider"], {"count": 0, "sum_ms": 0.0, "buckets": {}})
            _add_latency(total, row["latency"])
        return result

    def _get_up_status(self) -> int:
        """Return 1 if the proxy is running and not shutting down, else 0."""
        try:
            if self._ps is None:
                return 1  # Assume up if we got a request
            shutdown = getattr(self._ps, "shutdown", None)
            if shutdown and getattr(shutdown, "is_shutting_down", False):
                return 0
            return 1
        except Exception:
            return 1

    # ------------------------------------------------------------------
    # Metric emitters
    # ------------------------------------------------------------------

    def _emit_requests_total(
        self,
        lines: List[str],
        db_rows: List[Dict[str, Any]],
        session: Dict[str, Any],
    ) -> None:
        lines += [
            "# HELP tokenpak_requests_total Total LLM requests proxied by TokenPak",
            "# TYPE tokenpak_requests_total counter",
        ]
        if db_rows:
            for row in db_rows:
                labels = _label_str(provider=row["provider"], model=row["model"])
                lines.append(f"tokenpak_requests_total{labels} {int(row['requests'])}")
        else:
            # Aggregate fallback — no provider/model breakdown available
            labels = _label_str(provider="unknown", model="unknown")
            lines.append(f"tokenpak_requests_total{labels} {int(session['requests'])}")
        lines.append("")

    def _emit_tokens_saved_total(
        self,
        lines: List[str],
        db_rows: List[Dict[str, Any]],
        session: Dict[str, Any],
    ) -> None:
        lines += [
            "# HELP tokenpak_tokens_saved_total Total tokens saved by TokenPak compression",
            "# TYPE tokenpak_tokens_saved_total counter",
        ]
        if db_rows:
            # Aggregate per provider (db_rows is per provider+model)
            by_provider: Dict[str, int] = {}
            for row in db_rows:
                p = row["provider"]
                by_provider[p] = by_provider.get(p, 0) + int(row["tokens_saved"])
            for provider, saved in by_provider.items():
                labels = _label_str(provider=provider)
                lines.append(f"tokenpak_tokens_saved_total{labels} {saved}")
        else:
            labels = _label_str(provider="unknown")
            lines.append(f"tokenpak_tokens_saved_total{labels} {int(session['saved_tokens'])}")
        lines.append("")

    def _emit_cache_entries(self, lines: List[str], cache: Dict[str, Any]) -> None:
        lines += [
            "# HELP tokenpak_cache_entries Active entries across all TokenPak caches",
            "# TYPE tokenpak_cache_entries gauge",
            f"tokenpak_cache_entries {int(cache['entries'])}",
            "",
        ]

    def _emit_cache_memory_bytes(self, lines: List[str], cache: Dict[str, Any]) -> None:
        lines += [
            "# HELP tokenpak_cache_memory_bytes Estimated bytes used by TokenPak caches",
            "# TYPE tokenpak_cache_memory_bytes gauge",
            f"tokenpak_cache_memory_bytes {int(cache['memory_bytes'])}",
            "",
        ]

    def _emit_cache_hit_ratio(
        self,
        lines: List[str],
        cache: Dict[str, Any],
        session: Dict[str, Any],
    ) -> None:
        lines += [
            "# HELP tokenpak_cache_hit_ratio Cache hit ratio (cache_read_tokens / total_input_tokens)",
            "# TYPE tokenpak_cache_hit_ratio gauge",
        ]
        try:
            cache_read = int(session.get("cache_read_tokens", 0))
            cached = cache_read + int(session.get("cache_creation_tokens", 0))
            # The second one is of a proxy that does not count the whole prompts.
            total_input = int(session.get("prompt_tokens") or session.get("input_tokens", 0))
            # The input can be an estimate without the system prompt and the tools.
            # One that is smaller than its cached part does not include this part.
            if 0 < total_input < cached:
                total_input += cached
            ratio = round(cache_read / total_input, 4) if total_input > 0 else 0.0
        except Exception:
            ratio = 0.0
        lines += [f"tokenpak_cache_hit_ratio {_fmt(ratio)}", ""]

    def _emit_latency_histogram(self, lines: List[str], latency: Dict[str, Dict[str, Any]]) -> None:
        lines += [
            "# HELP tokenpak_proxy_latency_ms Proxy request latency in milliseconds",
            "# TYPE tokenpak_proxy_latency_ms histogram",
        ]
        for provider, data in latency.items():
            for le, count in data["buckets"].items():
                le_str = "+Inf" if le == float("inf") else str(int(le))
                raw_labels = f'provider="{_escape_label_value(provider)}",le="{le_str}"'
                lines.append(f"tokenpak_proxy_latency_ms_bucket{{{raw_labels}}} {count}")
            labels = _label_str(provider=provider)
            lines.append(f"tokenpak_proxy_latency_ms_sum{labels} {_fmt(data['sum_ms'])}")
            lines.append(f"tokenpak_proxy_latency_ms_count{labels} {data['count']}")
        lines.append("")

    def _emit_up(self, lines: List[str], is_up: int) -> None:
        lines += [
            "# HELP tokenpak_up 1 if the TokenPak proxy is up and healthy, 0 otherwise",
            "# TYPE tokenpak_up gauge",
            f"tokenpak_up {is_up}",
            "",
        ]
