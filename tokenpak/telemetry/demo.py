"""TokenPak Agent Demo Command — visualize the compression pipeline + seed demo data."""

from __future__ import annotations

import json
import pathlib as _pathlib
import random
from datetime import datetime, timedelta
from typing import Any, Optional

from .proxy_collector import TelemetryCollector as ProxyCollector


def run_demo(request_id: Optional[str] = None) -> str:
    """Render a demo pipeline breakdown using synthetic data.

    Returns a formatted string suitable for terminal output.
    Used by `tokenpak demo` CLI command.
    """
    req, sess = ProxyCollector.create_demo_stats()

    lines = [
        "",
        "╔══════════════════════════════════════════════╗",
        "║          TokenPak Compression Pipeline        ║",
        "╠══════════════════════════════════════════════╣",
        f"║  Stage 1 — Ingest      {req.input_tokens_raw:>6,} tokens          ║",
        "║  Stage 2 — Segment     split into blocks      ║",
        "║  Stage 3 — Deduplicate remove repeating segs  ║",
        "║  Stage 4 — Compress    apply recipe rules     ║",
        f"║  Stage 5 — Emit        {req.input_tokens_sent:>6,} tokens          ║",
        "╠══════════════════════════════════════════════╣",
        f"║  Saved:  {req.tokens_saved:>4,} tokens  ({req.percent_saved:.1f}%)  ${req.cost_saved:.3f}   ║",
        "╠══════════════════════════════════════════════╣",
        f"║  Session: {sess.session_requests} reqs | -{sess.session_total_saved:,} tokens | ${sess.session_total_cost_saved:.2f} ║",
        "╚══════════════════════════════════════════════╝",
        "",
    ]
    return "\n".join(lines)


def print_demo(request_id: Optional[str] = None) -> None:
    """Print the demo pipeline to stdout."""
    print(run_demo(request_id=request_id))


def seed_demo_data(count: int = 500, hours: int = 24) -> dict[str, Any]:
    """Generate realistic demo telemetry events for dashboard population.

    Appends up to `count` events spread across `hours` time window to
    demo_events.jsonl in the TokenPak home, never to the compression log, with:
    - Time distribution favoring business hours (9-17)
    - Multiple models (haiku, sonnet, gpt-4, gpt-3.5, opus)
    - ~70% cache hit rate
    - Realistic token counts and latencies
    - Demo marker in payload

    Uses the record format of the compression log. Writing stops when the file
    reaches MAX_LOG_BYTES.

    Args:
        count: Number of demo events to generate (default 500)
        hours: Time window in hours (default 24)

    Returns:
        Dict with:
        - events: number of events written
        - cache_hit_rate: calculated hit rate (float 0-1)
        - total_events: real events in the compression log plus all demo events,
          None if the log was not counted
        - cache_read_total: total cache-read tokens across demo set
    """
    from datetime import timezone

    from tokenpak.telemetry._proxy_stats import (
        MAX_LOG_BYTES,
        _default_demo_path,
    )

    models = ["claude-haiku-3-5", "claude-sonnet-4", "gpt-4", "gpt-3.5-turbo", "claude-opus-4"]

    events = 0
    cache_hits = 0
    total_cache_read = 0

    now = datetime.now(tz=timezone.utc)
    start_time = now - timedelta(hours=hours)

    demo_path = _default_demo_path()
    demo_path.parent.mkdir(parents=True, exist_ok=True)

    for i in range(count):
        # The same limit as the compression log. There is no backup to rotate into.
        if demo_path.exists() and demo_path.stat().st_size >= MAX_LOG_BYTES:
            break

        # Spread requests across the time window, favoring business hours (9-17)
        # Total seconds in the window
        total_seconds = hours * 3600

        # Pick a random timestamp within the window
        random_seconds = random.randint(0, int(total_seconds))
        base_ts_dt = start_time + timedelta(seconds=random_seconds)

        # If this hour is off-hours and we're in the 70% business hour bucket,
        # or it's business hours and we're in the 30% off-hours bucket,
        # adjust the hour
        current_hour = base_ts_dt.hour
        is_business_hour = 9 <= current_hour <= 17
        prefer_business = random.random() < 0.7

        if prefer_business and not is_business_hour:
            # Move to a business hour while preserving the day
            target_hour = random.randint(9, 17)
            ts_dt = base_ts_dt.replace(hour=target_hour)
        elif not prefer_business and is_business_hour:
            # Move to an off-hour while preserving the day
            target_hour = random.choice(list(range(0, 9)) + list(range(18, 24)))
            ts_dt = base_ts_dt.replace(hour=target_hour)
        else:
            ts_dt = base_ts_dt

        # Select model
        model = random.choice(models)

        # Token counts with realistic ranges
        input_tokens_raw = random.randint(500, 4000)
        is_cache_hit = random.random() < 0.70

        if is_cache_hit:
            cache_hits += 1
            cache_read = random.randint(100, input_tokens_raw // 2)
            total_cache_read += cache_read
            compression_ratio = random.uniform(0.65, 0.85)
        else:
            cache_read = 0
            compression_ratio = random.uniform(0.80, 0.95)

        input_tokens_sent = int(input_tokens_raw * compression_ratio)
        output_tokens = random.randint(100, 2000)
        latency_ms = random.randint(500, 5000)

        event_dict = {
            "ts": ts_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": model,
            "input_tokens": input_tokens_raw,
            "output_tokens": output_tokens,
            "ratio": round(compression_ratio, 4),
            "latency_ms": int(latency_ms),
            "status": "ok",
            "is_demo": True,  # Mark as demo data
            "cache_read": cache_read,
            "input_tokens_sent": input_tokens_sent,
        }

        with demo_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event_dict) + "\n")
        events += 1

    cache_hit_rate = cache_hits / events if events > 0 else 0

    # Demo records of an older version in the compression log are not shown, so not counted.
    log_counts = _count_log()
    total_events = None if log_counts is None else log_counts[1] + sum(_count_events(demo_path))

    return {
        "events": events,
        "cache_hit_rate": cache_hit_rate,
        "total_events": total_events,
        "cache_read_total": total_cache_read,
    }


def clear_demo_data() -> dict[str, Any]:
    """Remove the demo data by deleting its own file.

    The compression log holds real records and a running proxy can append to it
    at any time, so it is only read here, never rewritten. Demo records that an
    older version wrote into it stay there; :class:`ModelAnalyzer` leaves them out.

    Returns:
        Dict with counts:
        - deleted_events: number of demo events deleted
        - remaining_events: number of non-demo events in the compression log
        - old_demo_events: demo events of an older version that stay in the
          compression log
        The last two are None if the log was not counted.
    """
    from tokenpak import _paths
    from tokenpak.telemetry._proxy_stats import _default_demo_path

    demo_path = _default_demo_path()
    deleted = sum(_count_events(demo_path))
    # A home migration can leave a copy in the old home. It would show up again.
    for home in _paths.read_candidates():
        (home / demo_path.name).unlink(missing_ok=True)

    old_demo, remaining = _count_log() or (None, None)
    return {
        "deleted_events": deleted,
        "remaining_events": remaining,
        "old_demo_events": old_demo,
    }


def _count_log() -> Optional[tuple[int, int]]:
    """Count old demo records and all other lines of the compression log.

    Returns None for a log at its size limit. A stopping proxy rotates such a log,
    and on Windows it cannot do so, and drops its record, while we read it.
    """
    from tokenpak.telemetry._proxy_stats import MAX_LOG_BYTES, default_log_path

    log_path = default_log_path()
    if log_path.exists() and log_path.stat().st_size >= MAX_LOG_BYTES:
        return None
    return _count_events(log_path)


def _count_events(path: _pathlib.Path) -> tuple[int, int]:
    """Count the demo records and all other lines of an events file."""
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        return 0, 0
    demo = other = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict) and event.get("is_demo") is True:
            demo += 1
        else:
            other += 1
    return demo, other
