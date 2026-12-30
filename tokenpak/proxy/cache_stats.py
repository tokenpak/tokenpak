"""TokenPak Proxy — DB-backed cache statistics aggregation.

Transferred from monolith (packages/core/tokenpak/runtime/proxy.py) as part of
the monolith consolidation.

Provides:
- _get_cache_stats_by_window(hours, db_path) — per-provider cache stats from SQLite
- _build_cache_stats_payload(session, db_path, token_cache_hits, token_cache_misses) —
  comprehensive cache stats payload for /cache/stats endpoint

The A3 wire-up task supplies the runtime db_path and session dict; these
functions accept them as parameters to keep unit tests side-effect-free.
"""

from __future__ import annotations

__all__: list[str] = []

from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._usage_facts import ORIGINS, origin_sql
from tokenpak.telemetry._sqlite_uri import connect_readonly


def _without_auto(detail: Dict[str, int]) -> Dict[str, int]:
    """The three names that older readers know. Automatic caching is no work of the proxy."""
    return {
        "client": detail["client"],
        "proxy": detail["proxy"],
        "unknown": detail["unknown"] + detail["provider_auto"],
    }


def _get_cache_stats_by_window(hours: int = 24, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Query DB for cache stats within a time window.

    Returns per-provider stats and overall totals for the given time window.

    Args:
        hours: Look-back window in hours (default 24).
        db_path: SQLite DB file path. If None the function returns a graceful
                 error dict (matches monolith fail-open behaviour).

    Returns:
        Dict with keys: total_requests, cache_hits, hit_rate,
        tokenpak_cache_hits, tokenpak_hit_rate, cache_read_tokens,
        cache_creation_tokens, cache_read_by_origin (client, proxy, unknown),
        cache_read_by_origin_detail (also provider_auto), per_provider (dict).
        Each of the two splits adds up to cache_read_tokens.
        On error, includes an "error" key.

        ``hit_rate`` is the *provider* cache hit rate: the fraction of
        requests where the upstream model served any cache read,
        regardless of who placed the cache marker. ``tokenpak_hit_rate``
        is the narrower, product-attributed figure: the fraction of
        requests where the cache read is credited to a cache marker this
        product placed (``cache_origin == 'proxy'``). The two are
        deliberately kept separate per the dashboard attribution-truth
        rule — a client-placed or unknown-origin cache read is real cache
        behavior but is not TokenPak's doing.
    """
    try:
        if not db_path:
            raise ValueError("db_path not configured")

        cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()

        with closing(connect_readonly(db_path)) as conn:
            # A row of an old database, without an origin, counts as 'unknown'.
            columns = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(requests)")}
            by_origin = ", ".join(
                sum_sql(f"CASE WHEN origin = '{origin}' THEN cache_read_tokens ELSE 0 END")
                for origin in ORIGINS
            )
            # Every cache read is observed. Only a marker of the proxy makes it a hit
            # of TokenPak.
            total, hits, own_hits, read, created, *reads = conn.execute(
                f"""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(cache_read_tokens > 0), 0),
                    COALESCE(SUM(origin = 'proxy' AND cache_read_tokens > 0), 0),
                    {sum_sql("cache_read_tokens")},
                    {sum_sql("cache_creation_tokens")},
                    {by_origin}
                FROM (
                    SELECT cache_read_tokens, cache_creation_tokens,
                           {origin_sql(columns)} AS origin
                    FROM requests
                    WHERE timestamp >= ? AND {answered_only(conn)}
                )
                """,
                (cutoff,),
            ).fetchone()

        detail = dict(zip(ORIGINS, reads))
        return {
            "total_requests": total,
            "cache_hits": hits,
            "hit_rate": round(hits / total if total else 0.0, 4),
            "tokenpak_cache_hits": own_hits,
            "tokenpak_hit_rate": round(own_hits / total if total else 0.0, 4),
            "cache_read_tokens": read,
            "cache_creation_tokens": created,
            "cache_read_by_origin": _without_auto(detail),
            "cache_read_by_origin_detail": detail,
            "per_provider": {},
        }
    except Exception as e:
        # Fail gracefully — return empty stats if DB query fails
        return {
            "total_requests": 0,
            "cache_hits": 0,
            "hit_rate": 0.0,
            "tokenpak_cache_hits": 0,
            "tokenpak_hit_rate": 0.0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_by_origin": _without_auto(dict.fromkeys(ORIGINS, 0)),
            "cache_read_by_origin_detail": dict.fromkeys(ORIGINS, 0),
            "per_provider": {},
            "error": str(e),
        }


def _build_cache_stats_payload(
    session: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    token_cache_hits: int = 0,
    token_cache_misses: int = 0,
) -> Dict[str, Any]:
    """Build comprehensive cache stats including per-provider breakdowns.

    Transferred from monolith (lines 3723–3788).
    In the modular tree this function is called from the /cache/stats handler
    with explicit parameters rather than reading module-level globals (A3 wires
    these up for the runtime path; tests can pass any session dict).

    Returns:
        - Session-level stats (since proxy start)
        - Per-provider session stats
        - DB-backed time-windowed stats (1h, 24h, 7d)
    """
    s = session or {}

    hits = int(s.get("cache_hits", 0) or 0)
    misses = int(s.get("cache_misses", 0) or 0)
    total = hits + misses
    hit_rate = (hits / total) if total > 0 else 0.0
    miss_reasons = dict(s.get("cache_miss_reasons", {}))

    # Session per-provider stats
    session_by_provider: Dict[str, Any] = {}
    cache_by_provider = s.get("cache_by_provider", {})
    for provider_name, pstats in cache_by_provider.items():
        provider_hits = pstats.get("hits", 0)
        provider_total = provider_hits + pstats.get("misses", 0)
        session_by_provider[provider_name] = {
            "cache_hits": provider_hits,
            "cache_misses": pstats.get("misses", 0),
            "hit_rate": round((provider_hits / provider_total) if provider_total > 0 else 0.0, 4),
            "cache_read_tokens": pstats.get("read_tokens", 0),
            "cache_creation_tokens": pstats.get("creation_tokens", 0),
            "estimated_savings_usd": round(pstats.get("savings_usd", 0.0), 6),
        }

    # Time-windowed stats from DB
    stats_1h = _get_cache_stats_by_window(hours=1, db_path=db_path)
    stats_24h = _get_cache_stats_by_window(hours=24, db_path=db_path)
    stats_7d = _get_cache_stats_by_window(hours=168, db_path=db_path)

    return {
        # Session stats (backward compatible)
        "hit_rate": round(hit_rate, 4),
        "cache_read_tokens": int(s.get("cache_read_tokens", 0) or 0),
        "cache_creation_tokens": int(s.get("cache_creation_tokens", 0) or 0),
        "cache_hits": hits,
        "cache_misses": misses,
        "total_cache_decisions": total,
        "miss_reasons": miss_reasons,
        "token_cache_hits": token_cache_hits,
        "token_cache_misses": token_cache_misses,
        # Per-provider session stats
        "session_by_provider": session_by_provider,
        # Time-windowed stats
        "last_1h": stats_1h,
        "last_24h": stats_24h,
        "last_7d": stats_7d,
        # Active providers (for quick reference)
        "active_providers": list(cache_by_provider.keys()) if cache_by_provider else [],
        # Timestamp
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
