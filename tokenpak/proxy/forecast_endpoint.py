"""
Local request-forecast and session-economics endpoint builders.

Estimates cost, token counts, and cache hit likelihood for one request body
identical to /v1/messages WITHOUT forwarding to the upstream API.  This is a
request forecast, not the versioned remaining-session economics contract; both
surfaces intentionally coexist without relabeling or nesting one inside the
other. ``POST /v1/messages/session-economics`` reads only completed local
ledger rows and never forwards a provider request.

AC2-compliant response shape:
  {
    "estimated_cost_usd": float,
    "input_tokens": int,
    "cached_tokens": int,
    "ttfb_estimate_ms": int,
    "cache_hit_likelihood": float,
    "model": str,
  }

The response also includes a ``breakdown`` dict for backward compatibility
with existing callers that use the pre-AC2 nested structure.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any, Union

if _TYPE_CHECKING:
    from tokenpak.core.contracts.session_economics import RateProvenance, SessionEconomics
    from tokenpak.proxy.spend_guard.policy import SpendGuardConfig
    from tokenpak.proxy.spend_guard.session_state import _SessionLedgerRead

# ---------------------------------------------------------------------------
# Rolling latency buffer (shared with server.py via import)
# ---------------------------------------------------------------------------

_forecast_latencies: deque[float] = deque(maxlen=100)
_forecast_latency_lock = threading.Lock()


def count_request_tokens(body: dict[str, Any]) -> int:
    """Count input tokens for a /v1/messages-shaped request body.

    Handles both string content and list-of-content-block shapes.
    Uses tokenpak.proxy.token_cache.count_tokens (tiktoken-backed, LRU-cached).
    """
    from tokenpak.proxy.token_cache import count_tokens

    total = 0

    system = body.get("system", "")
    if isinstance(system, str):
        total += count_tokens(system)
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict):
                text = block.get("text", "")
                if isinstance(text, str):
                    total += count_tokens(text)
            elif isinstance(block, str):
                total += count_tokens(block)

    for msg in body.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            total += count_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    text = block.get("text") or block.get("content") or ""
                    total += count_tokens(str(text))
                elif isinstance(block, str):
                    total += count_tokens(block)

    for tool in body.get("tools", []):
        if not isinstance(tool, dict):
            continue
        total += count_tokens(tool.get("name", ""))
        total += count_tokens(tool.get("description", ""))
        schema = tool.get("input_schema", {})
        if isinstance(schema, dict):
            total += count_tokens(json.dumps(schema, separators=(",", ":")))

    return total


def _quantile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated empirical quantile on a non-empty sorted list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _open_history_ro(db_path: Union[str, object]) -> tuple[sqlite3.Connection, set[str]] | None:
    """Open monitor.db read-only and return (conn, available_columns) or None."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=2)
        try:
            conn.execute("PRAGMA query_only = ON")
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
            if not cols:
                conn.close()
                return None
            return conn, cols
        except Exception:
            conn.close()
            return None
    except Exception:
        return None


def _shrink(
    sess_val: float | None, sess_n: int, model_val: float | None, prior_strength: float
) -> float | None:
    """Empirical-Bayes blend of session median with model median."""
    if sess_val is not None and sess_n > 0 and model_val is not None:
        w = sess_n / (sess_n + prior_strength)
        return w * sess_val + (1.0 - w) * model_val
    if sess_val is not None and sess_n > 0:
        return sess_val
    return model_val


def estimate_cache_hit_likelihood(
    model: str,
    db_path: Union[str, object],
    session_id: str = "",
    window_hours: int = 24,
) -> float:
    """Estimate cache hit likelihood from monitor.db history.

    Tries session-scoped history first (last 20 requests for the session),
    then falls back to model-scoped history over the past ``window_hours``
    (and recent 200 model requests if ISO-8601 timestamp formatting misses
    SQLite's space-delimited datetime filter).
    Returns 0.0 if there is no history or the DB is unavailable.
    """
    opened = _open_history_ro(db_path)
    if opened is None:
        return 0.0
    conn, cols = opened
    try:
        if "cache_read_tokens" not in cols:
            return 0.0
        status_filter = "AND status_code BETWEEN 200 AND 299" if "status_code" in cols else ""
        if session_id and "session_id" in cols:
            cur = conn.execute(
                f"SELECT cache_read_tokens FROM requests "
                f"WHERE session_id = ? {status_filter} ORDER BY id DESC LIMIT 20",
                (session_id,),
            )
            rows = cur.fetchall()
            if len(rows) >= 3:
                hits = sum(1 for r in rows if (r[0] or 0) > 0)
                return round(hits / len(rows), 4)

        if "model" not in cols:
            return 0.0
        if "timestamp" in cols:
            row = conn.execute(
                f"""SELECT
                       COUNT(*) AS total,
                       SUM(CASE WHEN cache_read_tokens > 0 THEN 1 ELSE 0 END) AS hits
                   FROM requests
                   WHERE model = ? {status_filter}
                     AND REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= datetime('now', ?)""",
                (model, f"-{window_hours} hours"),
            ).fetchone()
            if row and row[0] and row[0] > 0:
                hits = row[1] or 0
                return float(round(hits / row[0], 4))

        rows = conn.execute(
            f"SELECT cache_read_tokens FROM requests "
            f"WHERE model = ? {status_filter} ORDER BY id DESC LIMIT 200",
            (model,),
        ).fetchall()
        if rows:
            hits = sum(1 for r in rows if (r[0] or 0) > 0)
            return float(round(hits / len(rows), 4))
    except Exception:
        pass
    finally:
        conn.close()
    return 0.0


def estimate_cache_read_share(
    model: str,
    db_path: Union[str, object],
    session_id: str = "",
) -> float:
    """Estimate median fraction of total prompt tokens served from cache on a cache hit.

    Returns 1.0 when ``input_tokens`` is not tracked in the DB schema (backward
    compatible with minimal test fixtures).
    """
    opened = _open_history_ro(db_path)
    if opened is None:
        return 1.0
    conn, cols = opened
    try:
        if "cache_read_tokens" not in cols or "input_tokens" not in cols:
            return 1.0
        has_cc = "cache_creation_tokens" in cols
        cc_expr = "COALESCE(cache_creation_tokens, 0)" if has_cc else "0"
        status_filter = "AND status_code BETWEEN 200 AND 299" if "status_code" in cols else ""

        def _shares(where: str, params: tuple[Any, ...], limit: int) -> list[float]:
            q = (
                f"SELECT COALESCE(input_tokens, 0), COALESCE(cache_read_tokens, 0), {cc_expr} "
                f"FROM requests WHERE {where} {status_filter} AND cache_read_tokens > 0 "
                f"ORDER BY id DESC LIMIT ?"
            )
            out: list[float] = []
            for inp, cr, cc in conn.execute(q, (*params, limit)).fetchall():
                denom = int(inp or 0) + int(cr or 0) + int(cc or 0)
                if denom > 0:
                    out.append(min(1.0, max(0.0, float(cr) / denom)))
            return sorted(out)

        sess_shares = (
            _shares("session_id = ?", (session_id,), 20)
            if session_id and "session_id" in cols
            else []
        )
        model_shares = _shares("model = ?", (model,), 200) if model and "model" in cols else []

        s_med = _quantile(sess_shares, 0.5) if len(sess_shares) >= 2 else None
        m_med = _quantile(model_shares, 0.5) if model_shares else None
        blended = _shrink(s_med, len(sess_shares), m_med, prior_strength=4.0)
        return round(blended, 4) if blended is not None else 1.0
    except Exception:
        return 1.0
    finally:
        conn.close()


def estimate_output_tokens(
    model: str,
    max_tokens: Any,
    db_path: Union[str, object],
    session_id: str = "",
) -> tuple[int, int, int, str]:
    """Estimate (p50, p90, sample_count, source) output tokens from prior history.

    Blends session history with model history via empirical-Bayes shrinkage and
    honors ``max_tokens`` as an upper bound when supplied.
    """
    cap = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else None
    default_p50 = cap if (cap is not None and cap < 500) else 500
    default_p90 = cap if (cap is not None and cap < 1500) else 1500

    opened = _open_history_ro(db_path)
    if opened is None:
        return default_p50, default_p90, 0, "default"
    conn, cols = opened
    try:
        if "output_tokens" not in cols:
            return default_p50, default_p90, 0, "default"
        status_filter = "AND status_code BETWEEN 200 AND 299" if "status_code" in cols else ""

        sess_vals: list[float] = []
        if session_id and "session_id" in cols:
            sess_vals = sorted(
                float(r[0])
                for r in conn.execute(
                    f"SELECT output_tokens FROM requests WHERE session_id = ? {status_filter} "
                    f"AND output_tokens IS NOT NULL AND output_tokens > 0 ORDER BY id DESC LIMIT 25",
                    (session_id,),
                ).fetchall()
            )
        model_vals: list[float] = []
        if model and "model" in cols:
            model_vals = sorted(
                float(r[0])
                for r in conn.execute(
                    f"SELECT output_tokens FROM requests WHERE model = ? {status_filter} "
                    f"AND output_tokens IS NOT NULL AND output_tokens > 0 ORDER BY id DESC LIMIT 200",
                    (model,),
                ).fetchall()
            )

        if not sess_vals and not model_vals:
            return default_p50, default_p90, 0, "default"

        s50 = _quantile(sess_vals, 0.5) if len(sess_vals) >= 2 else None
        s90 = _quantile(sess_vals, 0.9) if len(sess_vals) >= 3 else None
        m50 = _quantile(model_vals, 0.5) if model_vals else None
        m90 = _quantile(model_vals, 0.9) if model_vals else None

        p50 = _shrink(s50, len(sess_vals), m50, prior_strength=5.0)
        p90 = _shrink(s90, len(sess_vals), m90, prior_strength=8.0)
        if p50 is None:
            p50 = float(default_p50)
        if p90 is None:
            p90 = max(p50 * 2.0, float(default_p90))

        out_p50 = max(1, int(round(p50)))
        out_p90 = max(out_p50, int(round(p90)))
        if cap is not None:
            out_p50 = min(out_p50, cap)
            out_p90 = min(out_p90, cap)

        if s50 is not None and m50 is not None:
            source = "session+model"
        elif s50 is not None:
            source = "session"
        else:
            source = "model"
        return out_p50, out_p90, len(sess_vals) + len(model_vals), source
    except Exception:
        return default_p50, default_p90, 0, "default"
    finally:
        conn.close()


def estimate_request_timing(
    model: str,
    input_tokens: int,
    output_p50: int,
    output_p90: int,
    db_path: Union[str, object],
    session_id: str = "",
) -> dict[str, Any]:
    """Estimate TTFB, streaming duration, and total duration (p50 & p90) in ms.

    Uses actual ``ttfb_ms`` and ``stream_duration_ms`` percentiles from recent
    completed requests (preferring session + model shrinkage) instead of raw
    ``AVG(latency_ms)``, avoiding multi-minute streaming outlier distortion.
    """
    fallback_ttfb = max(100, 150 + int(input_tokens * 0.02))
    fallback_stream_50 = max(100, int(output_p50 * 14))
    fallback_stream_90 = max(fallback_stream_50, int(output_p90 * 18))

    with _forecast_latency_lock:
        lats = list(_forecast_latencies)
    if lats:
        sorted_lats = sorted(float(v) for v in lats)
        buf_p50 = max(50, int(round(_quantile(sorted_lats, 0.5))))
        buf_p90 = max(buf_p50, int(round(_quantile(sorted_lats, 0.9))))
        return {
            "ttfb_p50_ms": buf_p50,
            "ttfb_p90_ms": buf_p90,
            "stream_duration_p50_ms": fallback_stream_50,
            "stream_duration_p90_ms": fallback_stream_90,
            "total_duration_p50_ms": buf_p50 + fallback_stream_50,
            "total_duration_p90_ms": buf_p90 + fallback_stream_90,
            "samples": len(lats),
            "source": "process_buffer",
        }

    opened = _open_history_ro(db_path)
    if opened is None:
        return {
            "ttfb_p50_ms": fallback_ttfb,
            "ttfb_p90_ms": int(fallback_ttfb * 1.6),
            "stream_duration_p50_ms": fallback_stream_50,
            "stream_duration_p90_ms": fallback_stream_90,
            "total_duration_p50_ms": fallback_ttfb + fallback_stream_50,
            "total_duration_p90_ms": int(fallback_ttfb * 1.6) + fallback_stream_90,
            "samples": 0,
            "source": "formula",
        }

    conn, cols = opened
    try:
        status_filter = "AND status_code BETWEEN 200 AND 299" if "status_code" in cols else ""
        has_ttfb = "ttfb_ms" in cols
        has_dur = "stream_duration_ms" in cols
        has_lat = "latency_ms" in cols
        has_out = "output_tokens" in cols

        def _fetch_timing(where: str, params: tuple[Any, ...], limit: int) -> list[tuple[Any, ...]]:
            ttfb_col = "ttfb_ms" if has_ttfb else "NULL"
            dur_col = "stream_duration_ms" if has_dur else "NULL"
            lat_col = "latency_ms" if has_lat else "NULL"
            out_col = "output_tokens" if has_out else "NULL"
            q = (
                f"SELECT {ttfb_col}, {dur_col}, {lat_col}, {out_col} FROM requests "
                f"WHERE {where} {status_filter} ORDER BY id DESC LIMIT ?"
            )
            return conn.execute(q, (*params, limit)).fetchall()

        sess_rows = (
            _fetch_timing("session_id = ?", (session_id,), 25)
            if session_id and "session_id" in cols
            else []
        )
        model_rows = _fetch_timing("model = ?", (model,), 200) if model and "model" in cols else []

        def _extract(rows: list[tuple[Any, ...]], idx: int) -> list[float]:
            return sorted(float(r[idx]) for r in rows if r[idx] is not None and float(r[idx]) > 0)

        s_ttfb = _extract(sess_rows, 0)
        m_ttfb = _extract(model_rows, 0)
        s_dur = _extract(sess_rows, 1)
        m_dur = _extract(model_rows, 1)
        s_lat = _extract(sess_rows, 2)
        m_lat = _extract(model_rows, 2)

        # Prefer genuine ttfb_ms quantiles; fall back to latency_ms median only when ttfb_ms is absent.
        if s_ttfb or m_ttfb:
            ttfb_50_f = _shrink(
                _quantile(s_ttfb, 0.5) if len(s_ttfb) >= 2 else None,
                len(s_ttfb),
                _quantile(m_ttfb, 0.5) if m_ttfb else None,
                prior_strength=5.0,
            )
            ttfb_90_f = _shrink(
                _quantile(s_ttfb, 0.9) if len(s_ttfb) >= 3 else None,
                len(s_ttfb),
                _quantile(m_ttfb, 0.9) if m_ttfb else None,
                prior_strength=8.0,
            )
            timing_samples = len(s_ttfb) + len(m_ttfb)
            source = (
                "session+model"
                if (len(s_ttfb) >= 2 and m_ttfb)
                else ("session" if len(s_ttfb) >= 2 else "model")
            )
        elif s_lat or m_lat:
            ttfb_50_f = _shrink(
                _quantile(s_lat, 0.5) if len(s_lat) >= 2 else None,
                len(s_lat),
                _quantile(m_lat, 0.5) if m_lat else None,
                prior_strength=5.0,
            )
            ttfb_90_f = _shrink(
                _quantile(s_lat, 0.9) if len(s_lat) >= 3 else None,
                len(s_lat),
                _quantile(m_lat, 0.9) if m_lat else None,
                prior_strength=8.0,
            )
            timing_samples = len(s_lat) + len(m_lat)
            source = "latency_fallback"
        else:
            return {
                "ttfb_p50_ms": fallback_ttfb,
                "ttfb_p90_ms": int(fallback_ttfb * 1.6),
                "stream_duration_p50_ms": fallback_stream_50,
                "stream_duration_p90_ms": fallback_stream_90,
                "total_duration_p50_ms": fallback_ttfb + fallback_stream_50,
                "total_duration_p90_ms": int(fallback_ttfb * 1.6) + fallback_stream_90,
                "samples": 0,
                "source": "formula",
            }

        ttfb_50 = max(50, int(round(ttfb_50_f or fallback_ttfb)))
        ttfb_90 = max(ttfb_50, int(round(ttfb_90_f or (ttfb_50 * 1.5))))

        # Streaming duration: blend observed stream_duration_ms with per-token ms/tok rate when available
        ms_per_tok_samples = sorted(
            float(r[1]) / float(r[3])
            for r in (sess_rows + model_rows)
            if r[1] is not None and r[3] is not None and float(r[1]) > 0 and float(r[3]) >= 10
        )
        if s_dur or m_dur:
            dur_50_obs = _shrink(
                _quantile(s_dur, 0.5) if len(s_dur) >= 2 else None,
                len(s_dur),
                _quantile(m_dur, 0.5) if m_dur else None,
                prior_strength=5.0,
            )
            dur_90_obs = _shrink(
                _quantile(s_dur, 0.9) if len(s_dur) >= 3 else None,
                len(s_dur),
                _quantile(m_dur, 0.9) if m_dur else None,
                prior_strength=8.0,
            )
            if ms_per_tok_samples:
                rate_50 = _quantile(ms_per_tok_samples, 0.5)
                rate_90 = _quantile(ms_per_tok_samples, 0.85)
                dur_50 = max(
                    50,
                    int(
                        round(
                            0.5 * (dur_50_obs or fallback_stream_50) + 0.5 * (output_p50 * rate_50)
                        )
                    ),
                )
                dur_90 = max(
                    dur_50,
                    int(
                        round(
                            0.5 * (dur_90_obs or fallback_stream_90) + 0.5 * (output_p90 * rate_90)
                        )
                    ),
                )
            else:
                dur_50 = max(50, int(round(dur_50_obs or fallback_stream_50)))
                dur_90 = max(dur_50, int(round(dur_90_obs or fallback_stream_90)))
        else:
            dur_50 = fallback_stream_50
            dur_90 = fallback_stream_90

        total_50 = ttfb_50 + dur_50
        total_90 = max(total_50, ttfb_90 + dur_90)
        return {
            "ttfb_p50_ms": ttfb_50,
            "ttfb_p90_ms": ttfb_90,
            "stream_duration_p50_ms": dur_50,
            "stream_duration_p90_ms": dur_90,
            "total_duration_p50_ms": total_50,
            "total_duration_p90_ms": total_90,
            "samples": timing_samples,
            "source": source,
        }
    except Exception:
        return {
            "ttfb_p50_ms": fallback_ttfb,
            "ttfb_p90_ms": int(fallback_ttfb * 1.6),
            "stream_duration_p50_ms": fallback_stream_50,
            "stream_duration_p90_ms": fallback_stream_90,
            "total_duration_p50_ms": fallback_ttfb + fallback_stream_50,
            "total_duration_p90_ms": int(fallback_ttfb * 1.6) + fallback_stream_90,
            "samples": 0,
            "source": "formula",
        }
    finally:
        conn.close()


def estimate_ttfb_ms(
    model: str,
    input_tokens: int,
    db_path: Union[str, object],
    session_id: str = "",
) -> int:
    """Estimate TTFB in milliseconds from rolling latency buffer or DB history.

    Priority: rolling in-process buffer → DB ttfb_ms median → DB latency_ms
    median → formula fallback (150ms base + 0.02ms per input token).
    """
    timing = estimate_request_timing(model, input_tokens, 500, 1500, db_path, session_id=session_id)
    return int(timing["ttfb_p50_ms"])


def build_forecast_response(
    body: dict[str, Any],
    db_path: Union[str, object],
    session_id: str = "",
) -> dict[str, object]:
    """Build the AC2-compliant calibrated forecast response from a /v1/messages body.

    Args:
        body:       Parsed JSON body (same shape as /v1/messages).
        db_path:    Path to monitor.db for cache/output/latency history lookups.
        session_id: Optional session header for per-session empirical shrinkage.

    Returns dict with AC2 fields:
        estimated_cost_usd, input_tokens, cached_tokens,
        ttfb_estimate_ms, cache_hit_likelihood, model.
    Plus calibrated p50/p90 output tokens, cost range, request duration range,
    and backward-compat ``breakdown`` key.
    """
    from tokenpak.proxy.router import estimate_cost

    model = body.get("model")
    if not isinstance(model, str):
        model = ""

    input_tokens = count_request_tokens(body)

    # Empirical output token estimate (p50 & p90), bounded by max_tokens
    max_tokens = body.get("max_tokens")
    output_p50, output_p90, output_samples, output_source = estimate_output_tokens(
        model, max_tokens, db_path, session_id=session_id
    )
    output_estimate = output_p50

    # Cache creates estimate from explicit cache_control hints
    cache_creates_estimate = 0
    system = body.get("system", "")
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("cache_control"):
                text = block.get("text", "")
                if isinstance(text, str):
                    from tokenpak.proxy.token_cache import count_tokens

                    cache_creates_estimate += count_tokens(text)
    for msg in body.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("cache_control"):
                    block_text = block.get("text", "")
                    if isinstance(block_text, str):
                        from tokenpak.proxy.token_cache import count_tokens

                        cache_creates_estimate += count_tokens(block_text)

    cache_hit_likelihood = estimate_cache_hit_likelihood(model, db_path, session_id=session_id)
    cache_read_share = estimate_cache_read_share(model, db_path, session_id=session_id)
    cached_tokens = min(
        input_tokens,
        int(round(input_tokens * cache_hit_likelihood * cache_read_share)),
    )
    # Never double-count cache creations on top of expected cache reads
    effective_cache_creates = min(cache_creates_estimate, max(0, input_tokens - cached_tokens))

    timing = estimate_request_timing(
        model,
        input_tokens,
        output_p50,
        output_p90,
        db_path,
        session_id=session_id,
    )
    ttfb_estimate_ms = int(timing["ttfb_p50_ms"])

    estimated_cost_usd = estimate_cost(
        model,
        input_tokens,
        output_p50,
        cache_read_tokens=cached_tokens,
        cache_creation_tokens=effective_cache_creates,
    )
    # p90 cost: p90 output + conservative cache miss fallback when hit rate < 1.0
    p90_cached = int(cached_tokens * 0.5) if cache_hit_likelihood < 0.95 else cached_tokens
    cost_p90_usd = max(
        estimated_cost_usd,
        estimate_cost(
            model,
            input_tokens,
            output_p90,
            cache_read_tokens=p90_cached,
            cache_creation_tokens=min(cache_creates_estimate, max(0, input_tokens - p90_cached)),
        ),
    )

    return {
        # AC2-required flat fields
        "estimated_cost_usd": round(estimated_cost_usd, 6),
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "ttfb_estimate_ms": ttfb_estimate_ms,
        "cache_hit_likelihood": cache_hit_likelihood,
        "model": model,
        # Calibrated per-request spend & timing bands
        "output_tokens_p50": output_p50,
        "output_tokens_p90": output_p90,
        "cost_p50_usd": round(estimated_cost_usd, 6),
        "cost_p90_usd": round(cost_p90_usd, 6),
        "ttfb_p90_ms": int(timing["ttfb_p90_ms"]),
        "stream_duration_ms": int(timing["stream_duration_p50_ms"]),
        "duration_estimate_ms": int(timing["total_duration_p50_ms"]),
        "duration_p90_ms": int(timing["total_duration_p90_ms"]),
        "calibration": {
            "output_source": output_source,
            "output_samples": output_samples,
            "timing_source": timing["source"],
            "timing_samples": int(timing["samples"]),
            "cache_read_share": cache_read_share,
        },
        # Backward-compat breakdown (pre-AC2 callers)
        "breakdown": {
            "input_tokens": input_tokens,
            "output_estimate": output_estimate,
            "cache_hits_estimate": cached_tokens,
            "cache_creates_estimate": effective_cache_creates,
        },
    }


def resolve_default_session_id(db_path: Union[str, object, None]) -> tuple[str, str]:
    """Resolve the proxy-owned default session for the economics endpoint.

    Selection order is fixed by the surface contract: an explicit id and the
    caller's active-session marker are resolved by the caller; when neither
    exists, the proxy — and only the proxy — falls back to the most recent
    session that has at least one completed, non-empty ledger row. Surfaces
    must never issue rival SQLite queries for this.

    Returns ``(session_id, reason)``. An empty ``session_id`` means there is
    no defaultable session; ``reason`` then says why, and the caller passes
    the empty identity through so the payload reports an explicit
    no-data/unavailable state instead of inventing one.
    """
    if db_path is None:
        return "", "monitor ledger is not configured"
    path = str(db_path)
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'requests'"
            ).fetchone()
            if table is None:
                return "", "monitor ledger has no requests table"
            row = conn.execute(
                "SELECT session_id FROM requests "
                "WHERE session_id IS NOT NULL AND TRIM(session_id) != '' "
                "AND status_code BETWEEN 200 AND 599 "
                "ORDER BY timestamp DESC, id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return "", f"monitor ledger read failed: {type(exc).__name__}"
    if row is None or not str(row[0]).strip():
        return "", "no completed session rows exist yet"
    return str(row[0]).strip(), "latest completed ledger session"


def _build_session_economics_response(
    session_id: str,
    db_path: Union[str, object],
    *,
    model_hint: str = "",
    now: datetime | None = None,
    spend_guard_config: SpendGuardConfig | None = None,
    rate_provenance: RateProvenance | None = None,
    rolling_usage: object = None,
    ledger_read: _SessionLedgerRead | None = None,
) -> SessionEconomics:
    """Build the versioned deterministic session-economics value object.

    ``None`` for ``rolling_usage`` means live canonical resolution.  Tests
    may pass a mapping to replay a frozen rolling-cap snapshot without any
    clock, process, or provider dependency.
    """
    from tokenpak.proxy.session_forecast import _build_session_economics

    monitor_db_path = None if db_path is None else str(db_path)
    options = {}
    if ledger_read is not None:
        from tokenpak.proxy.spend_guard.session_state import _SessionLedgerRead, _SessionLedgerRow

        if (
            not isinstance(ledger_read, _SessionLedgerRead)
            or type(ledger_read.rows) is not tuple
            or any(not isinstance(row, _SessionLedgerRow) for row in ledger_read.rows)
        ):
            raise ValueError("a canonical frozen session ledger is required")
        stable_id = session_id.strip() if isinstance(session_id, str) else ""
        if any(row.session_id != stable_id for row in ledger_read.rows):
            raise ValueError("frozen ledger belongs to another session")
        # Internal producers can bind a bounded read to their own observation
        # fences. HTTP routes never accept a caller-supplied ledger snapshot.
        options["ledger_read"] = ledger_read
    if rolling_usage is None:
        return _build_session_economics(
            session_id,
            monitor_db_path=monitor_db_path,
            model_hint=model_hint,
            now=now,
            spend_guard_config=spend_guard_config,
            rate_provenance=rate_provenance,
            **options,
        )
    return _build_session_economics(
        session_id,
        monitor_db_path=monitor_db_path,
        model_hint=model_hint,
        now=now,
        spend_guard_config=spend_guard_config,
        rate_provenance=rate_provenance,
        rolling_usage=rolling_usage,
        **options,
    )
