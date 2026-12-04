"""TokenPak Agent Demo Command — visualize the compression pipeline + seed demo data."""

from __future__ import annotations

import json
import os
import random
import stat
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from . import _proxy_stats
from .proxy_collector import TelemetryCollector as ProxyCollector

_DEMO_MARKER = "is_demo"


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

    Writes `count` compression events spread across `hours` time window to
    the compression events log with:
    - Time distribution favoring business hours (9-17)
    - Multiple models (haiku, sonnet, gpt-4, gpt-3.5, opus)
    - ~70% cache hit rate
    - Realistic token counts and latencies
    - A top-level demo marker

    Uses the real telemetry storage backend (CompressionStats JSONL format).

    Args:
        count: Number of demo events to generate (default 500)
        hours: Time window in hours (default 24)

    Returns:
        Dict with:
        - events: number of events written
        - cache_hit_rate: calculated hit rate (float 0-1)
        - total_events: nonblank records retained in the active log and backup
        - demo_events: demo records retained in the active log and backup
        - cache_read_total: total cache-read tokens across demo set
    """
    from datetime import timezone

    models = ["claude-haiku-3-5", "claude-sonnet-4", "gpt-4", "gpt-3.5-turbo", "claude-opus-4"]

    cache_hits = 0
    total_cache_read = 0

    now = datetime.now(tz=timezone.utc)
    start_time = now - timedelta(hours=hours)

    total_events = demo_events = 0
    with _proxy_stats._locked_demo_log(create=count > 0) as log_path, ExitStack() as append:
        targets = _proxy_stats._log_targets(log_path) if log_path is not None else {}
        stream = None
        for _ in range(count):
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
                _DEMO_MARKER: True,
                "cache_read": cache_read,
                "input_tokens_sent": input_tokens_sent,
            }

            line = json.dumps(event_dict).encode("utf-8") + b"\n"
            if stream is None:
                backup = log_path.with_suffix(".jsonl.1")
                active_target, backup_target = targets[log_path], targets[backup]
                stream = append.enter_context(
                    _proxy_stats._open_log_append(
                        active_target,
                        backup_target,
                        linked=active_target != log_path or backup_target != backup,
                    )
                )
            stream.write(line)

        append.close()
        for path in targets.values():
            try:
                with path.open("rb") as fh:
                    for line in fh:
                        total_events += bool(line.strip())
                        demo_events += _is_demo_record(line)
            except FileNotFoundError:
                continue

    cache_hit_rate = cache_hits / count if count > 0 else 0
    return {
        "events": count,
        "cache_hit_rate": cache_hit_rate,
        "total_events": total_events,
        "demo_events": demo_events,
        "cache_read_total": total_cache_read,
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON object keys")
    return obj


def _reject_constant(constant: str) -> None:
    raise ValueError(f"Invalid JSON constant: {constant}")


def _is_demo_record(line: bytes) -> bool:
    try:
        record = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return False
    return isinstance(record, dict) and record.get(_DEMO_MARKER) is True


def _clear_demo_log(path: Path) -> tuple[int, int]:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return 0, 0
    kept = []
    deleted = remaining = 0
    with stream:
        original = os.fstat(stream.fileno())
        for line in stream:
            if _is_demo_record(line):
                deleted += 1
            else:
                kept.append(line)
                remaining += bool(line.strip())

    if deleted:
        # Stage the replacement beside the original so a write failure leaves
        # the original intact. Keep opaque records and line endings verbatim.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            replacement = Path(staged.name)
            try:
                staged.writelines(kept)
                staged.close()
                replacement.chmod(stat.S_IMODE(original.st_mode))
                current = path.stat()
                if (
                    not os.path.samestat(current, original)
                    or current.st_size != original.st_size
                    or current.st_mtime_ns != original.st_mtime_ns
                ):
                    raise OSError(f"Compression log changed during demo cleanup: {path}")
                replacement.replace(path)
            finally:
                replacement.unlink(missing_ok=True)
    return deleted, remaining


def clear_demo_data() -> dict[str, Any]:
    """Remove explicitly marked demo events from the active log and its backup."""
    deleted = remaining = 0
    with _proxy_stats._locked_demo_log(create=False) as log_path:
        if log_path is not None:
            for path in _proxy_stats._log_targets(log_path).values():
                file_deleted, file_remaining = _clear_demo_log(path)
                deleted += file_deleted
                remaining += file_remaining
    return {"deleted_events": deleted, "remaining_events": remaining}
