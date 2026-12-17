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
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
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


def _content_parts(value: object) -> Iterator[tuple[str, bool]]:
    """Yield text and cache markers. Never price binary media as base64 text."""
    pending = [(value, False)]
    while pending:
        block, marked = pending.pop()
        if isinstance(block, str):
            if block:
                yield block, marked
        elif isinstance(block, list):
            pending.extend((item, marked) for item in reversed(block))
        elif isinstance(block, dict):
            marked = marked or bool(block.get("cache_control"))
            kind = block.get("type")
            if kind in ("tool_use", "server_tool_use"):
                name = block.get("name")
                if isinstance(name, str) and name:
                    yield name, marked
                arguments = block.get("input")
                if isinstance(arguments, (dict, list)):
                    yield json.dumps(arguments, ensure_ascii=False, separators=(",", ":")), marked
                elif isinstance(arguments, str) and arguments:
                    yield arguments, marked
            elif kind in ("image", "audio", "video", "redacted_thinking"):
                continue
            elif kind == "document":
                source = block.get("source")
                if isinstance(source, dict) and source.get("type") == "text":
                    data = source.get("data")
                    if isinstance(data, str) and data:
                        yield data, marked
            else:
                text = block.get("text")
                if isinstance(text, str) and text:
                    yield text, marked
                elif "content" in block:
                    pending.append((block["content"], marked))


def _request_parts(body: dict[str, Any]) -> Iterator[tuple[str, bool]]:
    yield from _content_parts(body.get("system"))
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict):
                yield from _content_parts(message.get("content"))

    tools = body.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            marked = bool(tool.get("cache_control"))
            for field in ("name", "description"):
                value = tool.get(field)
                if isinstance(value, str) and value:
                    yield value, marked
            schema = tool.get("input_schema")
            if isinstance(schema, dict):
                yield json.dumps(schema, ensure_ascii=False, separators=(",", ":")), marked


def _marked_tokens(body: dict[str, Any]) -> int:
    from tokenpak.proxy.token_cache import count_tokens

    return sum(count_tokens(text) for text, marked in _request_parts(body) if marked)


def count_request_tokens(body: dict[str, Any]) -> int:
    """Estimate Messages text, including tool arguments, results and schemas.

    Provider-specific message framing, media and opaque signatures are excluded.
    The count and forecast endpoints share this traversal.
    """
    from tokenpak.proxy.token_cache import count_tokens

    return sum(count_tokens(text) for text, _ in _request_parts(body))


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


def _connect_ro(path: str, *, timeout: float = 2.0) -> sqlite3.Connection:
    """Share the live ledger's SQLite mode without creating or writing to it."""
    # Match the calibration readers. A second open mode on Unix can leave
    # another descriptor parked until the active WAL writer shuts down.
    location = Path(path).absolute()
    conn = sqlite3.connect(location.as_uri() + "?mode=rw", uri=True, timeout=timeout)
    try:
        conn.execute("PRAGMA query_only = ON")
    except Exception:
        conn.close()
        raise
    return conn


def _open_history_ro(db_path: Union[str, object]) -> tuple[sqlite3.Connection, set[str]] | None:
    """Open monitor.db read-only and return (conn, available_columns) or None."""
    try:
        path = Path(str(db_path)).absolute()
        if not path.is_file():
            return None
        conn = _connect_ro(str(path))
        try:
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


def _row_ok(row: sqlite3.Row, has_status: bool) -> bool:
    if not has_status:
        return True
    sc = row["status_code"]
    return isinstance(sc, int) and 200 <= sc <= 299


def _fetch_recent_rows(
    conn: sqlite3.Connection,
    cols: set[str],
    *,
    session_id: str = "",
    model: str = "",
    limit: int = 200,
) -> list[sqlite3.Row]:
    """Fetch recent completed rows using purely static SQL statements."""
    has_status = "status_code" in cols
    if session_id and "session_id" in cols:
        rows = conn.execute(
            "SELECT * FROM requests WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [r for r in rows if _row_ok(r, has_status)]
    if model and "model" in cols:
        rows = conn.execute(
            "SELECT * FROM requests WHERE model = ? ORDER BY id DESC LIMIT ?",
            (model, limit),
        ).fetchall()
        return [r for r in rows if _row_ok(r, has_status)]
    return []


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
    conn.row_factory = sqlite3.Row
    try:
        if "cache_read_tokens" not in cols:
            return 0.0
        if session_id and "session_id" in cols:
            srows = _fetch_recent_rows(conn, cols, session_id=session_id, limit=20)
            if len(srows) >= 3:
                hits = sum(1 for r in srows if (r["cache_read_tokens"] or 0) > 0)
                return round(hits / len(srows), 4)

        if "model" not in cols:
            return 0.0
        if "timestamp" in cols:
            has_status = "status_code" in cols
            wrows = conn.execute(
                """SELECT * FROM requests
                   WHERE model = ?
                     AND REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= datetime('now', ?)
                   ORDER BY id DESC LIMIT 200""",
                (model, f"-{window_hours} hours"),
            ).fetchall()
            wrows = [r for r in wrows if _row_ok(r, has_status)]
            if wrows:
                hits = sum(1 for r in wrows if (r["cache_read_tokens"] or 0) > 0)
                return float(round(hits / len(wrows), 4))

        mrows = _fetch_recent_rows(conn, cols, model=model, limit=200)
        if mrows:
            hits = sum(1 for r in mrows if (r["cache_read_tokens"] or 0) > 0)
            return float(round(hits / len(mrows), 4))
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
    conn.row_factory = sqlite3.Row
    try:
        if "cache_read_tokens" not in cols or "input_tokens" not in cols:
            return 1.0
        has_cc = "cache_creation_tokens" in cols

        def _extract_shares(rows: list[sqlite3.Row]) -> list[float]:
            out: list[float] = []
            for r in rows:
                cr = int(r["cache_read_tokens"] or 0)
                if cr <= 0:
                    continue
                inp = int(r["input_tokens"] or 0)
                cc = int(r["cache_creation_tokens"] or 0) if has_cc else 0
                denom = inp + cr + cc
                if denom > 0:
                    out.append(min(1.0, max(0.0, float(cr) / denom)))
            return sorted(out)

        sess_shares = (
            _extract_shares(_fetch_recent_rows(conn, cols, session_id=session_id, limit=25))
            if session_id
            else []
        )
        model_shares = (
            _extract_shares(_fetch_recent_rows(conn, cols, model=model, limit=200)) if model else []
        )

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
    conn.row_factory = sqlite3.Row
    try:
        if "output_tokens" not in cols:
            return default_p50, default_p90, 0, "default"

        sess_rows = (
            _fetch_recent_rows(conn, cols, session_id=session_id, limit=25) if session_id else []
        )
        model_rows = _fetch_recent_rows(conn, cols, model=model, limit=200) if model else []
        sess_vals = sorted(
            float(r["output_tokens"])
            for r in sess_rows
            if r["output_tokens"] is not None and float(r["output_tokens"]) > 0
        )
        model_vals = sorted(
            float(r["output_tokens"])
            for r in model_rows
            if r["output_tokens"] is not None and float(r["output_tokens"]) > 0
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
    conn.row_factory = sqlite3.Row
    try:
        has_ttfb = "ttfb_ms" in cols
        has_dur = "stream_duration_ms" in cols
        has_lat = "latency_ms" in cols
        has_out = "output_tokens" in cols

        sess_rows = (
            _fetch_recent_rows(conn, cols, session_id=session_id, limit=25) if session_id else []
        )
        model_rows = _fetch_recent_rows(conn, cols, model=model, limit=200) if model else []

        def _extract_col(rows: list[sqlite3.Row], name: str, present: bool) -> list[float]:
            if not present:
                return []
            return sorted(
                float(r[name]) for r in rows if r[name] is not None and float(r[name]) > 0
            )

        s_ttfb = _extract_col(sess_rows, "ttfb_ms", has_ttfb)
        m_ttfb = _extract_col(model_rows, "ttfb_ms", has_ttfb)
        s_dur = _extract_col(sess_rows, "stream_duration_ms", has_dur)
        m_dur = _extract_col(model_rows, "stream_duration_ms", has_dur)
        s_lat = _extract_col(sess_rows, "latency_ms", has_lat)
        m_lat = _extract_col(model_rows, "latency_ms", has_lat)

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

        ms_per_tok_samples = sorted(
            float(r["stream_duration_ms"]) / float(r["output_tokens"])
            for r in (sess_rows + model_rows)
            if has_dur
            and has_out
            and r["stream_duration_ms"] is not None
            and r["output_tokens"] is not None
            and float(r["stream_duration_ms"]) > 0
            and float(r["output_tokens"]) >= 10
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


def build_calibrated_request_forecast(
    body: dict[str, Any],
    db_path: Union[str, object],
    session_id: str = "",
) -> dict[str, object]:
    """Build a full calibrated per-request forecast with p50/p90 token, cost, and duration bands.

    Includes all AC2 fields plus ``output_tokens_p50/p90``, ``cost_p50_usd/p90_usd``,
    ``ttfb_p90_ms``, ``stream_duration_ms``, ``duration_estimate_ms/p90_ms``, and
    ``calibration`` provenance.
    """
    from tokenpak.proxy.router import estimate_cost

    model = body.get("model")
    if not isinstance(model, str):
        model = ""

    input_tokens = count_request_tokens(body)

    max_tokens = body.get("max_tokens")
    output_p50, output_p90, output_samples, output_source = estimate_output_tokens(
        model, max_tokens, db_path, session_id=session_id
    )

    cache_creates_estimate = _marked_tokens(body)
    cache_hit_likelihood = estimate_cache_hit_likelihood(model, db_path, session_id=session_id)
    cache_read_share = estimate_cache_read_share(model, db_path, session_id=session_id)
    cached_tokens = min(
        input_tokens,
        int(round(input_tokens * cache_hit_likelihood * cache_read_share)),
    )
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
        "estimated_cost_usd": round(estimated_cost_usd, 6),
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "ttfb_estimate_ms": ttfb_estimate_ms,
        "cache_hit_likelihood": cache_hit_likelihood,
        "model": model,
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
        "breakdown": {
            "input_tokens": input_tokens,
            "output_estimate": output_p50,
            "cache_hits_estimate": cached_tokens,
            "cache_creates_estimate": effective_cache_creates,
        },
    }


def build_forecast_response(
    body: dict[str, Any],
    db_path: Union[str, object],
    session_id: str = "",
) -> dict[str, object]:
    """Build the AC2-compliant forecast response dict from a /v1/messages body.

    Preserves the exact 7-key AC2 contract while using empirically calibrated
    output token, cache-read share, and TTFB estimators under the hood.
    """
    from tokenpak.proxy.router import estimate_cost

    model = body.get("model")
    if not isinstance(model, str):
        model = ""

    input_tokens = count_request_tokens(body)
    max_tokens = body.get("max_tokens")
    output_estimate, _out_p90, _out_n, _out_src = estimate_output_tokens(
        model, max_tokens, db_path, session_id=session_id
    )

    cache_creates_estimate = _marked_tokens(body)
    cache_hit_likelihood = estimate_cache_hit_likelihood(model, db_path, session_id=session_id)
    cache_read_share = estimate_cache_read_share(model, db_path, session_id=session_id)
    cached_tokens = min(
        input_tokens,
        int(round(input_tokens * cache_hit_likelihood * cache_read_share)),
    )
    effective_cache_creates = min(cache_creates_estimate, max(0, input_tokens - cached_tokens))
    ttfb_estimate_ms = estimate_ttfb_ms(model, input_tokens, db_path)

    estimated_cost_usd = estimate_cost(
        model,
        input_tokens,
        output_estimate,
        cache_read_tokens=cached_tokens,
        cache_creation_tokens=effective_cache_creates,
    )

    return {
        "estimated_cost_usd": round(estimated_cost_usd, 6),
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "ttfb_estimate_ms": ttfb_estimate_ms,
        "cache_hit_likelihood": cache_hit_likelihood,
        "model": model,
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
    path = Path(str(db_path)).absolute()
    try:
        if not path.is_file():
            return "", "monitor ledger is unavailable"
        conn = _connect_ro(str(path), timeout=5.0)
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
    except (OSError, sqlite3.Error) as exc:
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
