# SPDX-License-Identifier: Apache-2.0
"""Totals and top sessions of one time window of the request ledger, for the web dashboard.

The dashboard asks for them often. So this is one query without the price of each
request, and all its numbers are for the same window. The failures at the retry
boundary are not in the ledger, so they are counted apart and never added to it.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import closing
from statistics import median
from urllib.parse import parse_qs

from tokenpak.core._ledger_rows import ANSWERED
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._ledger_time import request_epoch, requests_since
from tokenpak.core._usage_facts import cache_read_sql, origin_sql, removed_sql
from tokenpak.proxy.monitor import _estimate_bucket_savings_usd
from tokenpak.proxy.upstream_retry import _recovery_dir
from tokenpak.telemetry._sqlite_uri import begin_read, connect_readonly, is_absent

_ALL_HOURS = 100 * 365 * 24
# The ``cost_basis`` of a request that a subscription pays. Only Codex traffic has it.
_SUBSCRIPTION = "subscription_billed_cost_unknown"
# A missing, negative or infinite price, or one that is text, is no price. It is not 0 USD.
# A price of more than 1e12 USD is damage too, so no sum of prices can be infinite.
_PRICE = "CASE WHEN estimated_cost BETWEEN 0 AND 1e12 THEN estimated_cost END"
# On Windows the first read of a new file can take milliseconds.
_SECONDS_FOR_RECORDS = 1.0
_LARGEST_RECORD = 1_048_576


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


def retry_boundary_records(hours: int | None) -> dict[str, object]:
    """How many sends failed at the retry boundary, by the records in ``recovery/upstream``.

    ``complete`` is false when a file cannot be read or the time is over. Then the count
    is the least number. It is None when the folder cannot be read.
    """
    cutoff = time.time() - hours * 3600.0 if hours else None
    end = time.monotonic() + _SECONDS_FOR_RECORDS
    count, complete = 0, True
    try:
        with os.scandir(_recovery_dir()) as entries:
            for entry in entries:
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                if cutoff is None:  # All records count, so no file must be opened.
                    count += 1
                    continue
                if time.monotonic() > end:
                    complete = False
                    break
                inside = _failed_since(entry, cutoff)
                complete = complete and inside is not None
                count += inside is True
    except FileNotFoundError:
        pass  # The first failure makes the folder.
    except OSError:
        return {"retry_boundary_records": None, "complete": False}
    return {"retry_boundary_records": count, "complete": complete}


def _failed_since(entry: os.DirEntry[str], cutoff: float) -> bool | None:
    """If the failure of this record was after *cutoff*. None: the record does not say it."""
    try:
        info = entry.stat(follow_symlinks=False)
        if info.st_mtime < cutoff - 2:
            return False  # No record is newer than its file.
        if info.st_size <= _LARGEST_RECORD:
            with open(entry.path, encoding="utf-8") as record:
                created = json.load(record)["created_at"]
            if type(created) in (int, float) and 0 < created < 2**63:
                return bool(created >= cutoff)
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        pass
    return None


def window_totals(db_path: str, hours: int | None, started: float) -> dict[str, object]:
    """What ``/v1/dashboard/summary`` says. *started* is the start of the proxy.

    ``spend_usd`` is the sum of the known prices, and ``unpriced_requests`` says how many
    requests have none. Such a sum of 0 says nothing, so it is None.
    """
    spend, requests, errors, unpriced = 0.0, 0, 0, 0
    # The part of the estimate that a subscription pays. An older ledger does not say it.
    subscription, unpriced_part, marked = 0.0, 0, True
    # Tokens and USD.
    compression, own_cache, other_cache = [0, 0.0], [0, 0.0], [0, 0.0]
    span = float(hours or 0)
    available = True
    try:
        rows = []
        if not is_absent(db_path):
            with closing(connect_readonly(db_path, timeout=2.0)) as conn:
                begin_read(conn)
                columns = {
                    str(row[1]).lower() for row in conn.execute("PRAGMA table_info(requests)")
                }
                marked = "cost_basis" in columns
                part = f"cost_basis = '{_SUBSCRIPTION}'" if marked else "0"
                # The same count as in the cache audit.
                read_sql = cache_read_sql(columns)
                where, params = requests_since(hours * 3600.0) if hours else ("1", [])
                counts = (
                    "model",
                    "COUNT(*)",
                    f"TOTAL({_PRICE})",
                    f"COUNT(*) - COUNT({_PRICE})",
                    f"TOTAL(CASE WHEN {part} THEN {_PRICE} END)",
                    f"COUNT(CASE WHEN {part} AND {_PRICE} IS NULL THEN 1 END)",
                    "SUM(status_code >= 400)",
                    sum_sql(f"CASE WHEN {ANSWERED} THEN {removed_sql(columns)} END"),
                    sum_sql(
                        f"CASE WHEN {ANSWERED} AND {origin_sql(columns)} = 'proxy'"
                        f" THEN {read_sql} END"
                    ),
                    sum_sql(f"CASE WHEN {ANSWERED} THEN {read_sql} END"),
                )
                query = ("SELECT", ", ".join(counts), "FROM requests WHERE", where)
                rows = conn.execute(" ".join((*query, "GROUP BY model")), params).fetchall()
                if not hours:
                    # A time that nobody can read comes before all others.
                    (first,) = conn.execute(
                        "SELECT MIN(timestamp) FROM requests WHERE timestamp >= '2'"
                    ).fetchone()
                    span = (time.time() - (request_epoch(first) or started)) / 3600.0
        for model, count, cost, bare, paid, paid_bare, failed, removed, own_read, read in rows:
            requests += count
            spend += cost
            unpriced += bare
            subscription += paid
            unpriced_part += paid_bare
            errors += failed or 0
            own_read = own_read or 0
            for total, tokens, parts in (
                (compression, removed or 0, (removed or 0, 0)),
                (own_cache, own_read, (0, own_read)),
                (other_cache, (read or 0) - own_read, (0, (read or 0) - own_read)),
            ):
                total[0] += tokens
                total[1] += _estimate_bucket_savings_usd(model, *parts)
        if not all(map(math.isfinite, (*compression, *own_cache, *other_cache))):
            raise ValueError("a total cannot be counted")
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        available = False
    known = spend > 0 or not unpriced
    window: dict[str, object] = {
        "available": available,
        "requests": requests,
        "spend_usd": round(spend, 4) if known else None,
        "unpriced_requests": unpriced,
        "subscription_usd": round(subscription, 4)
        if marked and (subscription > 0 or not unpriced_part)
        else None,
        "burn_usd_per_hr": round(spend / max(1.0, span), 4) if known else None,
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


def top_sessions(db_path: str, hours: int | None) -> list[dict[str, object]]:
    """The 20 sessions with the highest estimated cost in the window, or of all time.

    The cost is the sum of the known prices, and ``unpriced_requests`` says how many requests
    have none. A session without a known cost comes after all others. A count or a latency
    that no request of the session has is None.

    Without a ledger there are none, and this makes no file. A ledger that cannot be read
    raises ``sqlite3.Error``.
    """
    if is_absent(db_path):
        return []
    since, params = requests_since(hours * 3600.0) if hours else ("1", [])
    # An index is slower here, because most rows are read anyway.
    usage = (
        f"FROM requests NOT INDEXED WHERE {since}"
        f" AND session_id IS NOT NULL AND session_id != '' AND {ANSWERED}"
    )
    sums = ", ".join(
        # Text is above each number, so a damaged count is not in this range.
        sum_sql(f"CASE WHEN {name} BETWEEN 0 AND 1e12 THEN {name} END", "NULL")
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        )
    )
    with closing(connect_readonly(db_path, timeout=3.0)) as conn:
        # One damaged name hides no other session.
        conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        begin_read(conn)  # The latency is that of the same requests.
        rows = conn.execute(
            f"SELECT session_id, COUNT(*), MAX(attribution_source), {sums}, SUM({_PRICE}),"  # nosec B608
            f" COUNT(*) - COUNT({_PRICE}) {usage}"
            # NULL is the last one.
            " GROUP BY session_id ORDER BY 8 DESC, 9, 2 DESC LIMIT 20",
            params,
        ).fetchall()
        latency: dict[str, list[int]] = {str(row[0]): [] for row in rows}
        marks = ", ".join("?" * len(latency))
        for name, value in conn.execute(
            f"SELECT session_id, latency_ms {usage} AND session_id IN ({marks})"  # nosec B608
            " AND latency_ms BETWEEN 0 AND 1e12",  # Neither text nor infinity is in this range.
            (*params, *latency),
        ):
            latency[str(name)].append(int(value))
    return [
        {
            "session_id": str(name),
            "input_tokens": tokens,
            "output_tokens": output,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": written,
            "cost": round(cost, 6) if cost or not unpriced else None,
            "unpriced_requests": unpriced,
            "request_count": count,
            "latency_p50": int(median(times)) if (times := latency[str(name)]) else None,
            "platform": platform or "unknown",
        }
        for name, count, platform, tokens, output, read, written, cost, unpriced in rows
    ]
