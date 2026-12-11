# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cache-audit`` — Prompt-cache forensics and savings debugger.

Reads ``monitor.db`` strictly read-only via :func:`tokenpak.proxy.cache_audit.run_cache_audit`
to report prompt-cache hit rate, net USD savings, per-model breakdown, and
top cache-invalidation root causes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _default_monitor_db() -> Path:
    from tokenpak import _paths

    return Path(_paths.monitor_db())


def run_cache_audit(
    db_path: Path | str,
    *,
    hours: int | None = 24,
    model: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Compute read-only prompt-cache forensics from ``monitor.db``."""
    from tokenpak.proxy.cache_audit import run_cache_audit as _run_cache_audit

    return _run_cache_audit(db_path, hours=hours, model=model, session_id=session_id)


def cmd_cache_audit(args: Any) -> None:
    """CLI handler for ``tokenpak cache-audit``."""
    db_path = Path(args.db) if getattr(args, "db", None) else _default_monitor_db()
    hours = None if getattr(args, "all_time", False) else int(getattr(args, "hours", 24))
    report = run_cache_audit(
        db_path,
        hours=hours,
        model=getattr(args, "model", "") or "",
        session_id=getattr(args, "session", "") or "",
    )
    if getattr(args, "json_out", False):
        print(json.dumps(report, indent=2))
        return

    s = report["summary"]
    win = "all time" if hours is None else f"last {hours}h"
    print(f"TokenPak Prompt-Cache Audit ({win})")
    print("-" * 64)
    print(
        f"  Requests:             {s['requests']:,} ({s['cache_hit_requests']:,} cache hits · {s['cache_hit_rate'] * 100:.1f}%)"
    )
    print(f"  Cache read tokens:    {s['cache_read_tokens']:,}")
    print(f"  Cache create tokens:  {s['cache_creation_tokens']:,}")
    print(
        f"  Est. cache savings:   ${s['cache_saved_usd']:.2f} gross  (-${s['cache_write_overhead_usd']:.2f} write overhead = ${s['net_cache_savings_usd']:.2f} net)"
    )

    if report["models"]:
        print("\nBy model:")
        for m in report["models"][:10]:
            ttfb_s = f"{m['ttfb_p50_ms']}ms" if m["ttfb_p50_ms"] is not None else "n/a"
            print(
                f"  {m['model']:<28} reqs={m['requests']:<6} hit={m['cache_hit_rate'] * 100:5.1f}%  "
                f"share={m['median_cache_read_share'] * 100:5.1f}%  net=${m['net_cache_savings_usd']:>7.2f}  ttfb_p50={ttfb_s}"
            )

    if report["invalidations"]:
        print("\nTop cache-invalidation causes:")
        for inv in report["invalidations"][:8]:
            lost_s = (
                f" (est. -${inv['estimated_lost_savings_usd']:.2f})"
                if inv["estimated_lost_savings_usd"] > 0
                else ""
            )
            print(f"  {inv['event_type']:<34} {inv['count']:>5} events{lost_s}")

    if report["recommendations"]:
        print("\nFindings:")
        for rec in report["recommendations"]:
            print(f"  - {rec}")


def build_cache_audit_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "cache-audit",
        help="Prompt-cache forensics: hit rate, net cache savings, and invalidation root causes",
    )
    p.add_argument("--hours", type=int, default=24, help="Lookback window in hours (default: 24)")
    p.add_argument(
        "--all", dest="all_time", action="store_true", help="Inspect full monitor.db history"
    )
    p.add_argument("--model", default="", help="Filter by exact model ID")
    p.add_argument("--session", default="", help="Filter by session ID")
    p.add_argument("--db", default=None, help="Explicit monitor.db path")
    p.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output")
    p.set_defaults(func=cmd_cache_audit)
    return p


__all__ = [
    "build_cache_audit_parser",
    "cmd_cache_audit",
    "run_cache_audit",
]
