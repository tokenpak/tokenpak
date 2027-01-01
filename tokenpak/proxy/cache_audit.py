# SPDX-License-Identifier: Apache-2.0
"""Prompt-cache forensics and savings debugger (proxy-layer implementation).

Reads ``monitor.db`` strictly read-only to report:
  - Prompt-cache hit rate, cache read/write token totals, and net USD savings
    attributed to provider prompt caching.
  - Per-model cache hit rate, median cache-read share, and median TTFB/duration.
  - Top cache-invalidation root causes (``mcp_server_added``, ``tools_changed``,
    ``cache_control_position_changed``, ``system_changed``) and estimated lost
    savings when invalidation tables are populated.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tokenpak.core._ledger_rows import is_answered
from tokenpak.core._usage_facts import ORIGINS
from tokenpak.models._cache_pricing import RateTable, known_lifetimes
from tokenpak.proxy._monitor_usage import (
    LIFETIME_COLUMNS,
    USAGE_COLUMNS,
    InputMix,
    count,
    measurement,
    metadata_rows,
    recorded_usage,
)
from tokenpak.telemetry._sqlite_uri import is_absent, readonly_uri


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _ts_in_window(raw: Any, cutoff_local: datetime, cutoff_utc: datetime) -> bool:
    """Return True if raw timestamp is on or after the window cutoff.

    ``Monitor`` stamps ``requests.timestamp`` with naive local ISO strings
    (``YYYY-MM-DDTHH:MM:SS...``), whereas SQLite ``datetime('now')`` and
    ``Z``/offset ISO strings are UTC.
    """
    if not isinstance(raw, str):
        return False
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt >= cutoff_utc
        return dt >= (cutoff_local if "T" in s else cutoff_utc)
    except (ValueError, OverflowError):
        return False


_REQUEST_COLUMNS = (
    "timestamp",
    "status_code",
    "model",
    "ttfb_ms",
    "stream_duration_ms",
    "cache_origin",
    *USAGE_COLUMNS,
    *LIFETIME_COLUMNS,
)
_EVENT_COLUMNS = ("timestamp", "event_type", "estimated_lost_savings_usd")


def run_cache_audit(
    db_path: Path | str | None,
    *,
    hours: int | None = 24,
    model: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Compute read-only prompt-cache forensics from ``monitor.db``."""
    if hours is not None and (type(hours) is not int or hours < 0):
        raise ValueError("hours must be a non-negative integer or None")
    path = Path(db_path) if db_path is not None else None
    empty: dict[str, Any] = {
        "db_path": str(path) if path is not None else None,
        "window_hours": hours,
        "filters": {"model": model or None, "session_id": session_id or None},
        "summary": {
            "requests": 0,
            "skipped_requests": 0,
            "cache_hit_requests": 0,
            "cache_hit_rate": 0.0,
            "cache_read_share": None,
            "share_samples": 0,
            "input_mix": InputMix().breakdown(),
            "cache_read_tokens": 0,
            "cache_read_by_origin_detail": dict.fromkeys(ORIGINS, 0),
            "cache_creation_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_saved_usd": 0.0,
            "cache_write_overhead_usd": 0.0,
            "net_cache_savings_usd": 0.0,
        },
        "models": [],
        "invalidations": [],
        "recommendations": [],
    }
    if path is None or is_absent(path):
        empty["recommendations"].append(
            "No monitor.db found yet. Start the proxy with `tokenpak serve` and send requests first."
        )
        return empty

    cutoff_local: datetime | None = None
    cutoff_utc: datetime | None = None
    cutoff_sql: str | None = None
    # Zero means all history. A window older than the calendar does too.
    now = datetime.now(timezone.utc)
    if hours and hours < (now.toordinal() - 2) * 24:
        since = now - timedelta(hours=hours)
        try:
            local = since.astimezone()
        except (OSError, ValueError, OverflowError):
            # Windows localtime may reject dates before the Unix epoch.
            local = since.astimezone(now.astimezone().tzinfo)
        # Match SQLite's one-second timestamps without formatting every row.
        cutoff_local = local.replace(tzinfo=None, microsecond=0)
        cutoff_utc = since.replace(tzinfo=None, microsecond=0)
        cutoff_sql = (since - timedelta(days=1)).date().isoformat()

    conn = sqlite3.connect(readonly_uri(path), uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "requests" not in tables:
            raise ValueError("Expected a TokenPak requests table")
        columns = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(requests)")}
        if cutoff_sql is not None and "timestamp" not in columns:
            raise ValueError("The requests have no times, so nothing is known about a window")
        raw_rows = metadata_rows(
            conn,
            "requests",
            _REQUEST_COLUMNS,
            model=model or None,
            session_id=session_id or None,
            cutoff=cutoff_sql,
        )

        per_model: dict[str, dict[str, Any]] = {}
        tot_reqs = 0
        tot_hits = 0
        reads = dict.fromkeys(ORIGINS, 0)
        tot_cc = 0
        tot_inp = 0
        mix = InputMix()
        skipped = 0
        tot_saved = 0.0
        tot_write_overhead = 0.0
        prices = RateTable()

        for record in raw_rows:
            row = dict(record)
            if not is_answered(row.get("status_code")):
                continue
            if cutoff_local is not None and cutoff_utc is not None:
                if not _ts_in_window(row["timestamp"], cutoff_local, cutoff_utc):
                    continue
            usage = recorded_usage(row)
            cr_i = usage.cache_read_tokens
            if cr_i is None:
                skipped += 1
                continue
            inp_i = usage.uncached_input
            cc_i = usage.cache_creation_tokens or 0
            ttfb_v = measurement(row.get("ttfb_ms"))
            dur_v = measurement(row.get("stream_duration_ms"))
            m_name = str(row.get("model") or "unknown").strip() or "unknown"
            is_hit = cr_i > 0

            if m_name not in per_model:
                per_model[m_name] = {
                    "model": m_name,
                    "requests": 0,
                    "cache_hit_requests": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "saved_usd": 0.0,
                    "write_overhead_usd": 0.0,
                    # Tokens written without a known lifetime, for 5 minutes, for 1 hour.
                    "written": [0, 0, 0],
                    # What it costs more than a read to write each prefix again, if all of it
                    # had that lifetime: of requests without a cache read, and with one.
                    "again_usd": ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]),
                    "mix": InputMix(),
                    "shares": [],
                    "ttfbs": [],
                    "durs": [],
                }
            bucket = per_model[m_name]
            bucket["requests"] += 1
            bucket["cache_read_tokens"] += cr_i
            bucket["cache_creation_tokens"] += cc_i
            # Each request has its own prices: they depend on the size of the prompt,
            # the event timestamp, and how long the provider keeps the tokens that it wrote.
            raw_ts = row.get("timestamp")
            as_of_ts = str(raw_ts) if isinstance(raw_ts, str) and raw_ts.strip() else None
            rates = prices.rates(m_name, (inp_i or 0) + cr_i + cc_i, as_of=as_of_ts)
            short, long = known_lifetimes(
                cc_i, *(count(row.get(name)) or 0 for name in LIFETIME_COLUMNS)
            )
            write_usd = rates.write_cost(cc_i, short, long) / 1_000_000.0
            bucket["saved_usd"] += cr_i * max(0.0, rates.input - rates.read) / 1_000_000.0
            bucket["write_overhead_usd"] += max(0.0, write_usd - cc_i * rates.input / 1_000_000.0)
            prefix = (cr_i or cc_i) / 1_000_000.0
            for number, written in enumerate((cc_i - short - long, short, long)):
                price = (rates.write, rates.write_5m, rates.write_1h)[number]
                bucket["written"][number] += written
                bucket["again_usd"][is_hit][number] += prefix * max(0.0, price - rates.read)
            bucket["mix"].add(usage)
            mix.add(usage)
            if is_hit:
                bucket["cache_hit_requests"] += 1
            denom = usage.complete_input
            if denom and is_hit:
                bucket["shares"].append(cr_i / denom)
            if ttfb_v:
                bucket["ttfbs"].append(ttfb_v)
            if dur_v:
                bucket["durs"].append(dur_v)

            tot_reqs += 1
            if is_hit:
                tot_hits += 1
            origin = row.get("cache_origin")
            reads[origin if origin in ORIGINS else "unknown"] += cr_i
            tot_cc += cc_i
            tot_inp += inp_i or 0

        models_out: list[dict[str, Any]] = []
        for m_name, b in sorted(per_model.items(), key=lambda kv: -kv[1]["requests"]):
            saved_usd, write_overhead_usd = b["saved_usd"], b["write_overhead_usd"]
            net_usd = saved_usd - write_overhead_usd
            tot_saved += saved_usd
            tot_write_overhead += write_overhead_usd

            shares_s = sorted(b["shares"])
            ttfbs_s = sorted(b["ttfbs"])
            durs_s = sorted(b["durs"])
            models_out.append(
                {
                    "model": m_name,
                    "requests": b["requests"],
                    "cache_hit_requests": b["cache_hit_requests"],
                    "cache_hit_rate": round(b["cache_hit_requests"] / max(1, b["requests"]), 4),
                    "cache_read_share": b["mix"].share,
                    "share_samples": b["mix"].samples,
                    "median_cache_read_share": round(_quantile(shares_s, 0.5), 4)
                    if shares_s
                    else 0.0,
                    "cache_read_tokens": b["cache_read_tokens"],
                    "cache_creation_tokens": b["cache_creation_tokens"],
                    "net_cache_savings_usd": round(net_usd, 4),
                    "ttfb_p50_ms": int(round(_quantile(ttfbs_s, 0.5))) if ttfbs_s else None,
                    "stream_duration_p50_ms": int(round(_quantile(durs_s, 0.5)))
                    if durs_s
                    else None,
                }
            )

        # Estimate the loss of an invalidation that records none: the mean cost to write
        # the prefix of a request again, at the prices of that request. The new tokens
        # get the same mix of lifetimes as the tokens that the model wrote.
        est_per_bust_usd = 0.0
        for b in per_model.values():
            written = sum(b["written"])
            mixed = [part / written for part in b["written"]] if written else [1.0, 0.0, 0.0]
            again_usd = b["again_usd"][tot_hits > 0]
            est_per_bust_usd += sum(part * usd for part, usd in zip(mixed, again_usd))
        est_per_bust_usd /= tot_hits or max(1, tot_reqs)

        # Invalidation root-cause forensics
        inv_counts: dict[str, dict[str, Any]] = {}
        for tbl in ("cache_invalidations", "cache_invalidator_events"):
            if tbl not in tables:
                continue
            for inv_row in metadata_rows(
                conn,
                tbl,
                _EVENT_COLUMNS,
                model=model or None,
                session_id=session_id or None,
                cutoff=cutoff_sql,
            ):
                ik = set(inv_row.keys())
                if "event_type" not in ik:
                    continue
                if cutoff_local is not None and cutoff_utc is not None and "timestamp" in ik:
                    if not _ts_in_window(inv_row["timestamp"], cutoff_local, cutoff_utc):
                        continue
                key = str(inv_row["event_type"] or "unknown")
                lost_val = (
                    measurement(inv_row["estimated_lost_savings_usd"]) or 0.0
                    if "estimated_lost_savings_usd" in ik
                    else 0.0
                )
                rec = inv_counts.setdefault(
                    key,
                    {
                        "event_type": key,
                        "count": 0,
                        "estimated_lost_savings_usd": 0.0,
                        "lost_savings_source": "recorded",
                    },
                )
                rec["count"] += 1
                amount = rec["estimated_lost_savings_usd"] + lost_val
                if math.isfinite(amount):
                    rec["estimated_lost_savings_usd"] = round(amount, 4)

        for rec in inv_counts.values():
            if rec["estimated_lost_savings_usd"] <= 0.0 and est_per_bust_usd > 0.0:
                rec["estimated_lost_savings_usd"] = round(rec["count"] * est_per_bust_usd, 4)
                rec["lost_savings_source"] = "estimated"

        invalidations = sorted(inv_counts.values(), key=lambda x: -x["count"])
        hit_rate = round(tot_hits / max(1, tot_reqs), 4)
        net_total = round(tot_saved - tot_write_overhead, 4)

        recs: list[str] = []
        if skipped:
            recs.append(f"Skipped {skipped} requests without a valid cache-read count.")
        if mix.samples < tot_reqs:
            recs.append(
                f"Input reuse covers {mix.samples} of {tot_reqs} requests with complete, nonzero input totals."
            )
        if model and not invalidations:
            recs.append(
                "Events without a matching model are excluded. Omit --model to inspect session events."
            )
        if tot_reqs == 0:
            if not skipped:
                recs.append("No matching completed requests in the selected window.")
        else:
            if hit_rate < 0.60:
                recs.append(
                    f"Prompt-cache hit rate is {hit_rate * 100:.1f}%. Check for dynamic timestamps/UUIDs in system prompts or frequent tool/MCP changes."
                )
            if tot_write_overhead > tot_saved and tot_cc > 0:
                recs.append(
                    "The write overhead of the cache is now above the read discount — prefixes are churning before reuse."
                )
            inv_types = {i["event_type"] for i in invalidations}
            if "tools_changed" in inv_types or "mcp_server_added" in inv_types:
                recs.append(
                    "Tool/MCP schema churn detected: freeze tool definitions across turns to avoid busting cached prefixes."
                )
            if "cache_control_position_changed" in inv_types:
                recs.append(
                    "Moved cache_control breakpoints detected: keep cache breakpoints pinned at stable prefix boundaries."
                )
            if not recs:
                recs.append(
                    f"Healthy prompt caching ({hit_rate * 100:.1f}% hit rate, est. ${net_total:.2f} net value of cache reads at list rates)."
                )

        return {
            "db_path": str(path),
            "window_hours": hours,
            "filters": {"model": model or None, "session_id": session_id or None},
            "summary": {
                "requests": tot_reqs,
                # These have no valid cache-read count. No other number has them in it.
                "skipped_requests": skipped,
                "cache_hit_requests": tot_hits,
                "cache_hit_rate": hit_rate,
                "cache_read_share": mix.share,
                "share_samples": mix.samples,
                "input_mix": mix.breakdown(),
                "cache_read_tokens": sum(reads.values()),
                "cache_read_by_origin_detail": reads,
                "cache_creation_tokens": tot_cc,
                "uncached_input_tokens": tot_inp,
                "cache_saved_usd": round(tot_saved, 4),
                "cache_write_overhead_usd": round(tot_write_overhead, 4),
                "net_cache_savings_usd": net_total,
            },
            "models": models_out,
            "invalidations": invalidations,
            "recommendations": recs,
        }
    finally:
        conn.close()


__all__ = ["run_cache_audit"]
