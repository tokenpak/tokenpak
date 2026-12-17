"""TokenPak Agent Demo Command — visualize the compression pipeline + seed demo data."""

from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from tokenpak.telemetry._event_log import (
    active_event_log,
    decode_event,
    record_file,
    stage_beside,
)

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


def _sample(now: datetime, hours: int) -> dict[str, Any]:
    """Choose a timestamp in the requested UTC window, favoring business hours."""
    ts = now - timedelta(seconds=random.randrange(hours * 3600))
    if not 9 <= ts.hour <= 17 and random.random() < 0.7:
        candidate = ts.replace(hour=random.randint(9, 17))
        if now - timedelta(hours=hours) < candidate <= now:
            ts = candidate
    tokens = random.randint(500, 4000)
    cached = random.randint(100, tokens // 2) if random.random() < 0.70 else 0
    ratio = random.uniform(0.65, 0.85) if cached else random.uniform(0.80, 0.95)
    return {
        "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": random.choice(
            ("claude-haiku-4-5", "claude-sonnet-4-5", "gpt-4o", "gpt-4o-mini", "claude-opus-4-5")
        ),
        "input_tokens": tokens,
        "output_tokens": random.randint(100, 2000),
        "ratio": round(ratio, 4),
        "latency_ms": random.randint(500, 5000),
        "status": "ok",
        "is_demo": True,
        "cache_read": cached,
        "cache_read_tokens": cached,
        "cache_hits": int(cached > 0),
        "input_tokens_sent": int(tokens * ratio),
    }


def _revision(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _update_events(count: int, hours: int, *, clear: bool) -> dict[str, Any]:
    from tokenpak.telemetry._proxy_stats import MAX_LOG_BYTES

    # Resolve the log only while holding the lock, so a concurrent home
    # migration or shutdown append cannot move it between choice and write.
    with active_event_log(create=not clear) as path:
        if path is None:
            return {"deleted_events": 0, "remaining_events": 0}
        # A linked log is written through, never replaced by a regular file.
        target = record_file(path)
        if target is None:
            if clear:
                return {"deleted_events": 0, "remaining_events": 0}
            target = path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        original = _revision(target)
        kept = deleted = hits = reads = 0
        needs_separator = False
        now = datetime.now(timezone.utc)
        # Stage bytes beside the file itself, so the replace is atomic. An
        # unreadable record or a failed publish must never truncate the
        # user's telemetry.
        temporary, staged = stage_beside(target)
        try:
            with temporary as output:
                if original is not None:
                    with target.open("rb") as source:
                        for line in source:
                            if clear:
                                record = decode_event(line)
                                if record is not None and record.get("is_demo") is True:
                                    deleted += 1
                                    continue
                            output.write(line)
                            kept += int(bool(line.strip()))
                            needs_separator = not line.endswith(b"\n")
                if clear and not deleted:
                    return {"deleted_events": 0, "remaining_events": kept}
                if count and needs_separator:
                    output.write(b"\n")
                for _ in range(count):
                    event = _sample(now, hours)
                    hits += event["cache_hits"]
                    reads += event["cache_read_tokens"]
                    output.write(json.dumps(event).encode("utf-8") + b"\n")
                    if output.tell() >= MAX_LOG_BYTES:
                        raise ValueError(
                            "The demo would fill the active event log. Try fewer events or clear existing samples."
                        )
                output.flush()
                os.fsync(output.fileno())
            if _revision(target) != original:
                raise OSError("The event log changed during the update. Retry the command.")
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)

    if clear:
        return {"deleted_events": deleted, "remaining_events": kept}
    return {
        "events": count,
        "cache_hit_rate": hits / count,
        "total_events": kept + count,
        "cache_read_total": reads,
    }


def seed_demo_data(count: int = 500, hours: int = 24) -> dict[str, Any]:
    """Append marked sample events within the past ``hours`` to the active log."""
    if count <= 0 or hours <= 0:
        raise ValueError("Use a positive event count and time window.")
    try:
        datetime.now(timezone.utc) - timedelta(hours=hours)
    except OverflowError as exc:
        raise ValueError("The requested time window is too large.") from exc
    return _update_events(count, hours, clear=False)


def clear_demo_data() -> dict[str, Any]:
    """Remove only records explicitly marked with the JSON boolean is_demo=true."""
    return _update_events(0, 0, clear=True)


def demo_report() -> dict[str, Any]:
    """Summarize just the saved samples. No billing or measured usage claims."""
    from tokenpak.telemetry.model_analytics import ModelAnalyzer

    models = ModelAnalyzer().load_from_file(limit=None, demo_only=True)
    rows = [
        {
            "model": name,
            "requests": row.requests,
            "cache_hit_requests": row.cache_hit_requests or 0,
            "cache_read_tokens": row.cache_read_tokens,
        }
        for name, row in sorted(models.items())
    ]
    requests = sum(row.requests for row in models.values())
    hits = sum(row.cache_hit_requests or 0 for row in models.values())
    return {
        "events": requests,
        "cache_hit_rate": hits / requests if requests else 0.0,
        "cache_read_total": sum(row.cache_read_tokens for row in models.values()),
        "models": rows,
    }
