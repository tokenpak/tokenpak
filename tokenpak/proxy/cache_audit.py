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

    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "requests" not in tables:
            return empty

        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        where_parts: list[str] = []
        params: list[Any] = []
        if "status_code" in cols:
            where_parts.append("status_code BETWEEN 200 AND 299")
        if hours is not None and hours > 0 and "timestamp" in cols:
            where_parts.append("REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= datetime('now', ?)")
            params.append(f"-{int(hours)} hours")
        if model and "model" in cols:
            where_parts.append("model = ?")
            params.append(model)
        if session_id and "session_id" in cols:
            where_parts.append("session_id = ?")
            params.append(session_id)
        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        m_col = "COALESCE(model, 'unknown')" if "model" in cols else "'unknown'"
        inp_col = "COALESCE(input_tokens, 0)" if "input_tokens" in cols else "0"
        cr_col = "COALESCE(cache_read_tokens, 0)" if "cache_read_tokens" in cols else "0"
        cc_col = "COALESCE(cache_creation_tokens, 0)" if "cache_creation_tokens" in cols else "0"
        ttfb_col = "ttfb_ms" if "ttfb_ms" in cols else "NULL"
        dur_col = "stream_duration_ms" if "stream_duration_ms" in cols else "NULL"

        query_sql = (
            "SELECT "
            + ", ".join((m_col, inp_col, cr_col, cc_col, ttfb_col, dur_col))
            + " FROM requests "
            + where_sql
        )  # nosec B608 - column expressions and WHERE clauses are hardcoded constants; all values are bound via ?
        rows = conn.execute(query_sql, params).fetchall()

        per_model: dict[str, dict[str, Any]] = {}
        tot_reqs = 0
        tot_hits = 0
        tot_cr = 0
        tot_cc = 0
        tot_inp = 0
        tot_saved = 0.0
        tot_write_overhead = 0.0

        for m_raw, inp_v, cr_v, cc_v, ttfb_v, dur_v in rows:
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

        # Invalidation root-cause forensics
        inv_counts: dict[str, dict[str, Any]] = {}
        for tbl in ("cache_invalidations", "cache_invalidator_events"):
            if tbl not in tables:
                continue
            tcols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if "event_type" not in tcols:
                continue
            t_where: list[str] = []
            t_params: list[Any] = []
            if hours is not None and hours > 0 and "timestamp" in tcols:
                t_where.append("REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= datetime('now', ?)")
                t_params.append(f"-{int(hours)} hours")
            if session_id and "session_id" in tcols:
                t_where.append("session_id = ?")
                t_params.append(session_id)
            t_where_sql = ("WHERE " + " AND ".join(t_where)) if t_where else ""
            loss_col = (
                "COALESCE(SUM(estimated_lost_savings_usd), 0.0)"
                if "estimated_lost_savings_usd" in tcols
                else "0.0"
            )
            inv_sql = (
                "SELECT event_type, COUNT(*), "
                + loss_col
                + " FROM "
                + tbl
                + " "
                + t_where_sql
                + " GROUP BY event_type ORDER BY COUNT(*) DESC"
            )  # nosec B608 - tbl is from a hardcoded tuple and clauses are constant; all values are bound via ?
            for etype, cnt, lost in conn.execute(inv_sql, t_params).fetchall():
                key = str(etype or "unknown")
                rec = inv_counts.setdefault(
                    key, {"event_type": key, "count": 0, "estimated_lost_savings_usd": 0.0}
                )
                rec["count"] += int(cnt or 0)
                rec["estimated_lost_savings_usd"] = round(
                    rec["estimated_lost_savings_usd"] + float(lost or 0.0), 4
                )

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
