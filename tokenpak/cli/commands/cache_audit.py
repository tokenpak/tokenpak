# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cache-audit`` — Prompt-cache forensics and savings debugger.

Reads ``monitor.db`` strictly read-only via :func:`tokenpak.proxy.cache_audit.run_cache_audit`
to report prompt-cache hit rate, net USD savings, per-model breakdown, and
top cache-invalidation root causes.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any


def _default_monitor_db() -> Path | None:
    from tokenpak import _paths
    from tokenpak.proxy._monitor_usage import history_db

    # A damaged default ledger is a read error, not an empty history.
    return history_db(_paths.monitor_db())


def run_cache_audit(
    db_path: Path | str | None,
    *,
    hours: int | None = 24,
    model: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Compute read-only prompt-cache forensics from ``monitor.db``."""
    from tokenpak.proxy.cache_audit import run_cache_audit as _run_cache_audit

    return _run_cache_audit(db_path, hours=hours, model=model, session_id=session_id)


def cmd_cache_audit(args: Any) -> int | None:
    """CLI handler for ``tokenpak cache-audit``."""
    try:
        selected = getattr(args, "db", None)
        db_path = Path(selected).expanduser() if selected is not None else _default_monitor_db()
        if db_path is not None and not db_path.is_file():
            # The library reports a missing file as no history yet. A path
            # from --db, or a damaged default ledger, is a read error instead.
            raise FileNotFoundError("request history not found")
        hours = None if getattr(args, "all_time", False) else getattr(args, "hours", 24)
        report = run_cache_audit(
            db_path,
            hours=hours,
            model=getattr(args, "model", "") or "",
            session_id=getattr(args, "session", "") or "",
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        message = f"Cannot audit request history: {exc}"
        if getattr(args, "json_out", False):
            print(json.dumps({"state": "error", "message": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    if getattr(args, "json_out", False):
        print(json.dumps(report, indent=2))
        return None

    from tokenpak.cli._ui import (
        console_text,
        fmt_usd,
        next_steps,
        render_table,
        section_header,
        style,
    )

    s = report["summary"]
    win = "all time" if not hours else f"last {hours}h"
    hit_pct = s["cache_hit_rate"] * 100.0
    hit_role = "bold_ok" if hit_pct >= 75.0 else ("bold_warn" if hit_pct >= 40.0 else "bold_danger")

    for line in section_header("TokenPak Prompt-Cache Audit", f"({win})"):
        print(line)
    # Invalidations are recorded before a request completes, so show them even
    # when no request in the window succeeded.
    if not s["requests"] and not report["invalidations"]:
        for rec in report["recommendations"]:
            print(console_text(f"  {rec}"))
        if db_path is None:
            print(
                "  Try tokenpak demo for an offline example, or tokenpak status to check routing."
            )
        return None
    print(
        f"  Requests:             {s['requests']:,} "
        f"({s['cache_hit_requests']:,} cache hits · {style(f'{hit_pct:.1f}%', hit_role)})"
    )
    print(f"  Cache read tokens:    {s['cache_read_tokens']:,}")
    if s["cache_read_share"] is not None:
        print(
            f"  Input reused:         {s['cache_read_share']:.1%} across {s['share_samples']:,} requests"
        )
    print(f"  Cache create tokens:  {s['cache_creation_tokens']:,}")
    print(
        f"  Est. cache savings:   {fmt_usd(s['cache_saved_usd'])} gross  "
        f"(-{fmt_usd(s['cache_write_overhead_usd'])} write overhead = "
        f"{style(fmt_usd(s['net_cache_savings_usd']), 'bold_ok' if s['net_cache_savings_usd'] >= 0 else 'bold_warn')} net)"
    )

    if report["models"]:
        print("\nBy model:")
        model_rows: list[list[str]] = []
        for m in report["models"][:10]:
            m_hit = m["cache_hit_rate"] * 100.0
            m_role = "ok" if m_hit >= 75.0 else ("warn" if m_hit >= 40.0 else "danger")
            ttfb_s = f"{m['ttfb_p50_ms']:,}ms" if m["ttfb_p50_ms"] is not None else "n/a"
            model_rows.append(
                [
                    console_text(str(m["model"])[:28]),
                    f"{m['requests']:,}",
                    style(f"{m_hit:.1f}%", m_role),
                    f"{m['cache_read_share']:.1%}"
                    if m.get("cache_read_share") is not None
                    else "n/a",
                    fmt_usd(m["net_cache_savings_usd"]),
                    ttfb_s,
                ]
            )
        for line in render_table(
            ["Model", "Reqs", "Hit %", "Reused", "Net Saved", "TTFB p50"],
            model_rows,
            alignments=["l", "r", "r", "r", "r", "r"],
        ):
            print(line)

    if report["invalidations"]:
        print("\nTop cache-invalidation causes:")
        inv_rows: list[list[str]] = []
        for inv in report["invalidations"][:8]:
            lost_v = float(inv.get("estimated_lost_savings_usd") or 0.0)
            src = inv.get("lost_savings_source", "recorded")
            lost_s = (
                style(
                    f"-{fmt_usd(lost_v)}" + (" (est.)" if src == "estimated" else ""),
                    "warn",
                )
                if lost_v > 0
                else "—"
            )
            inv_rows.append(
                [console_text(str(inv["event_type"])), f"{int(inv['count']):,}", lost_s]
            )
        for line in render_table(
            ["Cause", "Events", "Est. Rewrite Impact"],
            inv_rows,
            alignments=["l", "r", "r"],
        ):
            print(line)

    if report["recommendations"]:
        print("\nFindings:")
        for rec in report["recommendations"]:
            print(console_text(f"  - {rec}"))

    for line in next_steps(
        [
            ("tokenpak last --limit 5 --line", "inspect recent requests side by side"),
            (
                "tokenpak reroute status",
                "find sessions where cold-starting beats cached continuation",
            ),
            ("tokenpak status --watch", "live split-pane Spend Guard & cache HUD"),
            ("tokenpak dashboard", "open visual TIP Control Plane in your browser"),
        ]
    ):
        print(line)
    return None


def build_cache_audit_parser(subparsers: Any) -> argparse.ArgumentParser:
    from tokenpak.cli._ui import utf8_argument

    p: argparse.ArgumentParser = subparsers.add_parser(
        "cache-audit",
        help="Prompt-cache forensics: hit rate, net cache savings, and invalidation root causes",
    )
    p.add_argument("--hours", type=int, default=24, help="Lookback window in hours (default: 24)")
    p.add_argument(
        "--all", dest="all_time", action="store_true", help="Inspect full monitor.db history"
    )
    p.add_argument("--model", default="", type=utf8_argument, help="Filter by exact model ID")
    p.add_argument("--session", default="", type=utf8_argument, help="Filter by session ID")
    p.add_argument("--db", default=None, help="Explicit monitor.db path")
    p.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output")
    p.set_defaults(func=cmd_cache_audit)
    return p


__all__ = [
    "build_cache_audit_parser",
    "cmd_cache_audit",
    "run_cache_audit",
]
