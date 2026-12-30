# SPDX-License-Identifier: Apache-2.0
"""Totals of one time window of the request ledger, for the web dashboard.

The dashboard asks for them often. So this is one query without the price of each
request, and all its numbers are for the same window.
"""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs

from tokenpak.core._ledger_rows import ANSWERED
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._ledger_time import request_epoch, requests_since
from tokenpak.core._usage_facts import origin_sql, removed_sql
from tokenpak.proxy.monitor import _estimate_bucket_savings_usd
from tokenpak.telemetry._sqlite_uri import connect_readonly

_ALL_HOURS = 100 * 365 * 24


def window_hours(target: str) -> int | None:
    """``hours`` of the address *target*: 24 without a valid number, None for all."""
    given = parse_qs(target.partition("?")[2]).get("hours", ["24"])[0]
    if given.lower() in ("all", "none", "0"):
        return None
    try:
        hours = max(1, int(given))
    except ValueError:
        return 24
    return hours if hours < _ALL_HOURS else None


def window_totals(db_path: str, hours: int | None, started: float) -> dict[str, object]:
    """What ``/v1/dashboard/summary`` says. *started* is the start of the proxy."""
    spend, requests, errors = 0.0, 0, 0
    # Tokens and USD.
    compression, own_cache, other_cache = [0, 0.0], [0, 0.0], [0, 0.0]
    span = float(hours or 0)
    available = True
    try:
        rows = []
        if Path(db_path).is_file():
            with closing(connect_readonly(db_path, timeout=2.0)) as conn:
                columns = {
                    str(row[1]).lower() for row in conn.execute("PRAGMA table_info(requests)")
                }
                where, params = requests_since(hours * 3600.0) if hours else ("1", [])
                counts = (
                    "model",
                    "COUNT(*)",
                    "TOTAL(estimated_cost)",
                    "SUM(status_code >= 400)",
                    sum_sql(f"CASE WHEN {ANSWERED} THEN {removed_sql(columns)} END"),
                    sum_sql(
                        f"CASE WHEN {ANSWERED} AND {origin_sql(columns)} = 'proxy'"
                        " THEN cache_read_tokens END"
                    ),
                    sum_sql(f"CASE WHEN {ANSWERED} THEN cache_read_tokens END"),
                )
                query = ("SELECT", ", ".join(counts), "FROM requests WHERE", where)
                rows = conn.execute(" ".join((*query, "GROUP BY model")), params).fetchall()
                if not hours:
                    # A time that nobody can read comes before all others.
                    (first,) = conn.execute(
                        "SELECT MIN(timestamp) FROM requests WHERE timestamp >= '2'"
                    ).fetchone()
                    span = (time.time() - (request_epoch(first) or started)) / 3600.0
        for model, count, cost, failed, removed, own_read, read in rows:
            requests += count
            spend += cost
            errors += failed or 0
            own_read = own_read or 0
            for total, tokens, parts in (
                (compression, removed or 0, (removed or 0, 0)),
                (own_cache, own_read, (0, own_read)),
                (other_cache, (read or 0) - own_read, (0, (read or 0) - own_read)),
            ):
                total[0] += tokens
                total[1] += _estimate_bucket_savings_usd(model, *parts)
        if not all(map(math.isfinite, (spend, *compression, *own_cache, *other_cache))):
            raise ValueError("a total cannot be counted")
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        available = False
    window: dict[str, object] = {
        "available": available,
        "requests": requests,
        "spend_usd": round(spend, 4),
        "burn_usd_per_hr": round(spend / max(1.0, span), 4),
        "errors": errors,
    }
    if not available:
        window = {name: None for name in window} | {"available": False}
        return {"window_hours": hours, "window": window, "savings": None}
    savings = {
        name: {"tokens": int(total[0]), "usd": round(total[1], 4)}
        for name, total in (
            ("compression", compression),
            ("proxy_cache", own_cache),
            ("other_cache", other_cache),
        )
    }
    return {"window_hours": hours, "window": window, "savings": savings}
