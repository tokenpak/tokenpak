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

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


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


def _model_rates(model: str) -> tuple[float, float, float]:
    """Return (input_per_mtok, cache_read_per_mtok, cache_write_per_mtok)."""
    from tokenpak.models import get_pricing

    pricing = get_pricing(model) if model else None
    inp = float(pricing.input_per_mtok) if pricing is not None else 3.0
    cr = (
        float(pricing.cache_read_per_mtok)
        if pricing is not None and pricing.cache_read_per_mtok is not None
        else inp * 0.1
    )
    cw = (
        float(pricing.cache_write_per_mtok)
        if pricing is not None and pricing.cache_write_per_mtok is not None
        else inp * 1.25
    )
    return inp, cr, cw


def _norm_ts(raw: Any) -> str:
    """Normalize an ISO-8601 / SQLite timestamp to ``YYYY-MM-DD HH:MM:SS``."""
    return str(raw or "").replace("T", " ")[:19]


def _ts_in_window(raw: Any, cutoff_local: str, cutoff_utc: str) -> bool:
    """Return True if raw timestamp is on or after the window cutoff.

    ``Monitor`` stamps ``requests.timestamp`` with naive local ISO strings
    (``YYYY-MM-DDTHH:MM:SS...``), whereas SQLite ``datetime('now')`` and
    ``Z``/offset ISO strings are UTC.
    """
    s = str(raw or "").strip()
    if not s:
        return True
    norm = s.replace("T", " ")[:19]
    is_local_iso = "T" in s and not (s.endswith("Z") or "+" in s[10:])
    return norm >= (cutoff_local if is_local_iso else cutoff_utc)


_INVALIDATION_QUERIES: tuple[tuple[str, str], ...] = (
    ("cache_invalidations", "SELECT * FROM cache_invalidations"),
    ("cache_invalidator_events", "SELECT * FROM cache_invalidator_events"),
)


def run_cache_audit(
    db_path: Path | str,
    *,
    hours: int | None = 24,
    model: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Compute read-only prompt-cache forensics from ``monitor.db``."""
    path = Path(db_path)
    empty: dict[str, Any] = {
        "db_path": str(path),
        "window_hours": hours,
        "filters": {"model": model or None, "session_id": session_id or None},
        "summary": {
            "requests": 0,
            "cache_hit_requests": 0,
            "cache_hit_rate": 0.0,
            "cache_read_tokens": 0,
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
    if not path.is_file():
        empty["recommendations"].append(
            "No monitor.db found yet. Start the proxy with `tokenpak serve` and send requests first."
        )
        return empty

    cutoff_local: str | None = None
    cutoff_utc: str | None = None
    cutoff_sql: str | None = None
    if hours is not None and hours > 0:
        delta = timedelta(hours=int(hours))
        cutoff_local = (datetime.now() - delta).strftime("%Y-%m-%d %H:%M:%S")
        cutoff_utc = (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%d %H:%M:%S")
        cutoff_sql = min(cutoff_local, cutoff_utc)

    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "requests" not in tables:
            return empty

        req_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if cutoff_sql is not None and "timestamp" in req_cols:
            raw_rows = conn.execute(
                "SELECT * FROM requests WHERE REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= ?",
                (cutoff_sql,),
            ).fetchall()
        else:
            raw_rows = conn.execute("SELECT * FROM requests").fetchall()

        per_model: dict[str, dict[str, Any]] = {}
        tot_reqs = 0
        tot_hits = 0
        tot_cr = 0
        tot_cc = 0
        tot_inp = 0
        tot_saved = 0.0
        tot_write_overhead = 0.0

        for row in raw_rows:
            keys = set(row.keys())
            if "status_code" in keys:
                sc = row["status_code"]
                if sc is None or not (200 <= int(sc) <= 299):
                    continue
            if cutoff_local is not None and cutoff_utc is not None and "timestamp" in keys:
                if not _ts_in_window(row["timestamp"], cutoff_local, cutoff_utc):
                    continue
            if model and "model" in keys and str(row["model"] or "") != model:
                continue
            if session_id and "session_id" in keys and str(row["session_id"] or "") != session_id:
                continue

            m_raw = row["model"] if "model" in keys else "unknown"
            inp_v = row["input_tokens"] if "input_tokens" in keys else 0
            cr_v = row["cache_read_tokens"] if "cache_read_tokens" in keys else 0
            cc_v = row["cache_creation_tokens"] if "cache_creation_tokens" in keys else 0
            ttfb_v = row["ttfb_ms"] if "ttfb_ms" in keys else None
            dur_v = row["stream_duration_ms"] if "stream_duration_ms" in keys else None

            m_name = str(m_raw or "unknown").strip() or "unknown"
            inp_i = max(0, int(inp_v or 0))
            cr_i = max(0, int(cr_v or 0))
            cc_i = max(0, int(cc_v or 0))
            is_hit = cr_i > 0

            bucket = per_model.setdefault(
                m_name,
                {
                    "model": m_name,
                    "requests": 0,
                    "cache_hit_requests": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "uncached_input_tokens": 0,
                    "shares": [],
                    "ttfbs": [],
                    "durs": [],
                },
            )
            bucket["requests"] += 1
            bucket["cache_read_tokens"] += cr_i
            bucket["cache_creation_tokens"] += cc_i
            bucket["uncached_input_tokens"] += inp_i
            if is_hit:
                bucket["cache_hit_requests"] += 1
                denom = inp_i + cr_i + cc_i
                if denom > 0:
                    bucket["shares"].append(cr_i / denom)
            if ttfb_v is not None and float(ttfb_v) > 0:
                bucket["ttfbs"].append(float(ttfb_v))
            if dur_v is not None and float(dur_v) > 0:
                bucket["durs"].append(float(dur_v))

            tot_reqs += 1
            if is_hit:
                tot_hits += 1
            tot_cr += cr_i
            tot_cc += cc_i
            tot_inp += inp_i

        models_out: list[dict[str, Any]] = []
        for m_name, b in sorted(per_model.items(), key=lambda kv: -kv[1]["requests"]):
            inp_rate, cr_rate, cw_rate = _model_rates(m_name)
            saved_usd = (b["cache_read_tokens"] * max(0.0, inp_rate - cr_rate)) / 1_000_000.0
            write_overhead_usd = (
                b["cache_creation_tokens"] * max(0.0, cw_rate - inp_rate)
            ) / 1_000_000.0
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

        # Estimate per-invalidation rewrite penalty from observed cached prefix
        # when invalidation rows do not record an explicit USD loss figure.
        avg_prefix_tokens = (
            (tot_cr / max(1, tot_hits))
            if tot_hits > 0
            else (tot_cc / max(1, tot_reqs) if tot_reqs > 0 else 0.0)
        )
        dominant_model = models_out[0]["model"] if models_out else ""
        _dom_inp, _dom_cr, _dom_cw = _model_rates(dominant_model)
        est_per_bust_usd = (
            avg_prefix_tokens * max(0.0, _dom_cw - _dom_cr) / 1_000_000.0
            if avg_prefix_tokens > 0
            else 0.0
        )

        # Invalidation root-cause forensics (static queries, zero SQL interpolation)
        inv_counts: dict[str, dict[str, Any]] = {}
        for tbl, static_sql in _INVALIDATION_QUERIES:
            if tbl not in tables:
                continue
            for inv_row in conn.execute(static_sql).fetchall():
                ik = set(inv_row.keys())
                if "event_type" not in ik:
                    continue
                if cutoff_local is not None and cutoff_utc is not None and "timestamp" in ik:
                    if not _ts_in_window(inv_row["timestamp"], cutoff_local, cutoff_utc):
                        continue
                if (
                    session_id
                    and "session_id" in ik
                    and str(inv_row["session_id"] or "") != session_id
                ):
                    continue
                key = str(inv_row["event_type"] or "unknown")
                lost_val = (
                    float(inv_row["estimated_lost_savings_usd"] or 0.0)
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
                rec["estimated_lost_savings_usd"] = round(
                    rec["estimated_lost_savings_usd"] + lost_val, 4
                )

        for rec in inv_counts.values():
            if rec["estimated_lost_savings_usd"] <= 0.0 and est_per_bust_usd > 0.0:
                rec["estimated_lost_savings_usd"] = round(rec["count"] * est_per_bust_usd, 4)
                rec["lost_savings_source"] = "estimated"

        invalidations = sorted(inv_counts.values(), key=lambda x: -x["count"])
        hit_rate = round(tot_hits / max(1, tot_reqs), 4)
        net_total = round(tot_saved - tot_write_overhead, 4)

        recs: list[str] = []
        if tot_reqs == 0:
            recs.append("No matching completed requests in the selected window.")
        else:
            if hit_rate < 0.60:
                recs.append(
                    f"Prompt-cache hit rate is {hit_rate * 100:.1f}%. Check for dynamic timestamps/UUIDs in system prompts or frequent tool/MCP changes."
                )
            if tot_write_overhead > tot_saved and tot_cc > 0:
                recs.append(
                    "Cache creation overhead currently exceeds cache read savings — prefixes are churning before reuse."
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
                    f"Healthy prompt caching ({hit_rate * 100:.1f}% hit rate, est. ${net_total:.2f} net provider cache savings)."
                )

        return {
            "db_path": str(path),
            "window_hours": hours,
            "filters": {"model": model or None, "session_id": session_id or None},
            "summary": {
                "requests": tot_reqs,
                "cache_hit_requests": tot_hits,
                "cache_hit_rate": hit_rate,
                "cache_read_tokens": tot_cr,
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
