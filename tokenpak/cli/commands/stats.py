# SPDX-License-Identifier: Apache-2.0
"""Live statistics and the independent, bounded history of local receipts."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import sqlite3
import sys
import urllib.request
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from tokenpak._proxy_url import proxy_base_url
from tokenpak.cli._ui import console_text
from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_OK
from tokenpak.core.contracts import measured, no_data
from tokenpak.proxy._monitor_usage import count, measurement, metadata_rows

__all__ = ["run_stats"]

_WINDOW = 100
_COLUMNS = (
    "timestamp",
    "model",
    "status_code",
    "input_tokens",
    "compressed_tokens",
    "latency_ms",
    "guard_reservation_id",
)


@dataclass
class _Stats:
    source: str
    total: int | float = 0
    errors: int | float = 0
    ratio: float | None = None
    latency: float | None = None
    uptime: str = "n/a (proxy not running)"
    status_samples: int = 0
    ratio_samples: int = 0
    latency_samples: int = 0


def _local(path: Path | None) -> _Stats:
    stats = _Stats("monitor", uptime="n/a (local history)")
    if path is None:
        return stats

    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        for record in metadata_rows(conn, "requests", _COLUMNS, latest=_WINDOW):
            row = dict(record)
            stats.total += 1
            status = count(row.get("status_code"))
            if status is None or not 100 <= status <= 599:
                continue
            stats.status_samples += 1
            if status >= 400:
                stats.errors += 1
            if not 200 <= status < 300:
                continue

            latency = measurement(row.get("latency_ms"))
            if latency is not None:
                stats.latency_samples += 1
                mean = stats.latency or 0.0
                stats.latency = mean + (latency - mean) / stats.latency_samples

            # The proxy stores the original local input count and the
            # number removed. A spend-guard reservation can replace input
            # with billable usage, which isn't a compression denominator.
            original = count(row.get("input_tokens"))
            removed = count(row.get("compressed_tokens"))
            if (
                original
                and removed is not None
                and removed <= original
                and not row.get("guard_reservation_id")
            ):
                stats.ratio_samples += 1
                mean = stats.ratio or 0.0
                stats.ratio = mean + (removed / original - mean) / stats.ratio_samples
    return stats


def _counter(value: object) -> int | float | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _live() -> _Stats | None:
    from tokenpak.proxy.stats import get_compression_stats

    try:
        with urllib.request.urlopen(f"{proxy_base_url()}/health", timeout=3) as response:
            payload = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        payload = None
    health = payload if isinstance(payload, dict) else {}
    # Embedded callers can have an active in-process collector. A fresh
    # CLI process normally has no samples. Never mix in persisted history.
    collector = get_compression_stats().get_stats()
    recorded = count(collector.get("requests_total")) or 0
    if _counter(health.get("requests_total")) is None and not recorded:
        return None

    def counter(key: str) -> int | float:
        value = _counter(health.get(key))
        if value is not None:
            return value
        return count(collector.get(key)) or 0

    stats = _Stats(
        "proxy" if health else "process",
        total=counter("requests_total"),
        errors=counter("requests_errors"),
    )
    if recorded:
        stats.latency = measurement(collector.get("avg_latency_ms"))
        stats.ratio = measurement(collector.get("avg_ratio"))
    ratio = health.get("compression_ratio_avg")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
        try:
            if math.isfinite(float(ratio) * 100):
                # /health returns 0 for an empty rolling window and does
                # not expose its sample count. Only local rows prove zero.
                stats.ratio = float(ratio) if ratio else None
        except OverflowError:
            pass
    uptime = health.get("uptime_seconds")
    if isinstance(uptime, (int, float, str)) and not isinstance(uptime, bool):
        try:
            hours, remainder = divmod(int(uptime), 3600)
            minutes = remainder // 60
            stats.uptime = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
        except (ValueError, OverflowError):
            pass
    return stats


def _render(stats: _Stats, raw: bool) -> None:
    local = stats.source == "monitor"
    ratio = measured(stats.ratio) if stats.ratio is not None else no_data("no compression samples")
    latency = (
        measured(stats.latency) if stats.latency is not None else no_data("no latency samples")
    )
    errors = stats.errors if not local or stats.status_samples == stats.total else None
    if raw:
        data: dict[str, object] = {
            "source": stats.source,
            "requests_total": stats.total,
            "requests_errors": errors,
            "avg_ratio": ratio.to_json(),
            "avg_latency_ms": latency.to_json(),
            "uptime": stats.uptime,
        }
        if local:
            data.update(
                status_samples=stats.status_samples,
                ratio_samples=stats.ratio_samples,
                latency_samples=stats.latency_samples,
                observed_errors=stats.errors,
            )
        print(json.dumps(data, indent=2, allow_nan=False))
        return

    scope = {
        "proxy": "live proxy",
        "process": "current process",
        "monitor": f"last {_WINDOW} local requests",
    }[stats.source]
    print(f"TokenPak Compression Stats ({scope})")
    print(console_text("─" * 45))
    if local and not stats.total:
        print("No local receipts yet. Run tokenpak serve and send a request through the proxy.")
        return
    error_text = "1 error" if stats.errors == 1 else f"{stats.errors} errors"
    if errors is None:
        known = (
            "1 known status"
            if stats.status_samples == 1
            else f"{stats.status_samples} known statuses"
        )
        error_text += f" in {known}"
    print(f"{'Requests:':<17}{stats.total} total, {error_text}")
    savings = (
        f"{stats.ratio:.1%} of input tokens avoided" if stats.ratio is not None else ratio.render()
    )

    def coverage(samples: int) -> str:
        if not local:
            return ""
        return " (1 sample)" if samples == 1 else f" ({samples} samples)"

    print(f"{'Avg savings:':<17}{savings}{coverage(stats.ratio_samples)}")
    print(f"{'Avg latency:':<17}{latency.render(fmt='ms')}{coverage(stats.latency_samples)}")
    if not local:
        print(f"{'Uptime:':<17}{stats.uptime}")
        if stats.latency is None or stats.ratio is None:
            print("Use tokenpak stats --local to check saved receipts.")


def run_stats(args: argparse.Namespace, resolve_db: Callable[[], Path | None]) -> int:
    explicit = getattr(args, "monitor_db", None)
    raw = getattr(args, "raw", False)
    stats = None if explicit is not None or getattr(args, "local", False) else _live()
    if stats is None:
        try:
            stats = _local(Path(explicit).expanduser() if explicit is not None else resolve_db())
        except (OSError, RuntimeError, sqlite3.Error, ValueError):
            message = "Cannot read request history. Check --db, file permissions and database availability."
            if raw:
                print(json.dumps({"state": "error", "message": message}))
            else:
                print(message, file=sys.stderr)
            return EXIT_FAILURE
    _render(stats, raw)
    return EXIT_OK
