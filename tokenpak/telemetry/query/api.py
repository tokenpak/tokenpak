"""tokenpak.telemetry.query.api

Phase 5B: Query API
===================
Provides HTTP endpoints for retrieving and analyzing ingested usage entries
stored as JSONL files in the vault index.

Storage location:
  <active home>/entries/YYYY-MM-DD.jsonl

Endpoints:
  GET  /query/entries          — entries for a date range
  GET  /query/stats            — summary metrics for a date
  GET  /query/rollups          — time-series rollup buckets
  GET  /query/top-users        — most active agents
  GET  /query/cache-trends     — cache hit rate over time
  GET  /query/compression-ratio — avg compression per agent
  GET  /query/usage-summary    — daily summary across all agents
  POST /query/export           — export entries as CSV
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import stat
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Coroutine, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from tokenpak.core._csv_cells import _csv_row
from tokenpak.core._local_http_guard import _file_name_part, _LocalHttpGuard
from tokenpak.security.retention_policy import (
    _EXPORT_ID_FIELDS,
    _redact_export_row,
    _redact_export_value,
)
from tokenpak.telemetry._slash_redirect import _NoSecretInSlashRedirect
from tokenpak.vault import _entries

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

# Preserve explicit path injection while following runtime profile changes.
_DEFAULT_DIRECTORY = _entries.directory()
VAULT_ENTRIES_DIR = _DEFAULT_DIRECTORY


def _directory() -> Path:
    if VAULT_ENTRIES_DIR is not _DEFAULT_DIRECTORY:
        return VAULT_ENTRIES_DIR
    return _entries.directory()


def _date_range(start_date: str, end_date: str) -> Iterator[str]:
    """Check both dates now, then yield each date lazily so a limited query can finish early."""
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {exc}") from exc
    if start > end:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    return (
        (start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _unreadable() -> HTTPException:
    return HTTPException(status_code=500, detail="Cannot read usage entries")


def _out_of_range() -> HTTPException:
    return HTTPException(status_code=500, detail="Usage totals are out of range")


def _finite(*values: Any) -> None:
    """Report a total that a float cannot hold instead of rendering it as null."""
    if any(isinstance(value, float) and not math.isfinite(value) for value in values):
        raise _out_of_range()


def _total(values: Iterable[Any]) -> Any:
    try:
        return sum(values)
    except OverflowError:  # a float and an int that no float can hold
        raise _out_of_range() from None


def _mean(values: list[Any]) -> float:
    try:
        mean = float(sum(values) / len(values)) if values else 0.0
    except OverflowError:
        raise _out_of_range() from None
    _finite(mean)
    return mean


def _ratio(part: Any, whole: Any) -> float:
    try:
        return float(part / whole) if whole else 0.0
    except OverflowError:
        raise _out_of_range() from None


def _records(stream: BinaryIO) -> Iterator[bytes]:
    """Split on \\r\\n, \\r and \\n as text mode does, keeping each record's bytes.

    Latin-1 maps every byte to one character, so splitting cannot fail; each
    record is decoded as UTF-8 on its own, and an interrupted write hides only itself.
    """
    for line in io.TextIOWrapper(stream, encoding="latin-1", newline=None):
        yield line.encode("latin-1")


def _read(folder: Path, dates: Iterable[str], limit: Optional[int] = None) -> list[dict[str, Any]]:
    """Load entries from one entries directory for each date in turn."""
    try:
        if not stat.S_ISDIR(os.stat(folder).st_mode):
            # Ingest cannot write here either, so this is not an empty history.
            raise _unreadable()
    except FileNotFoundError:
        pass  # Nothing has been recorded in this profile yet.
    except OSError as exc:
        raise _unreadable() from exc
    entries: list[dict[str, Any]] = []
    for date_str in dates:
        path = folder / f"{date_str}.jsonl"
        try:
            with path.open("rb") as stream:
                for line in _records(stream):
                    if not line.strip():
                        continue
                    try:
                        # An interrupted UTF-8 write must not hide later receipts.
                        entry = json.loads(line.decode("utf-8"))
                        if not isinstance(entry, dict):
                            raise ValueError
                    except (ValueError, RecursionError, OverflowError):
                        logger.warning("Skipping malformed usage entry for %s", date_str)
                        continue
                    if _entries.too_deep(entry):
                        # Ingest refuses these now; one written earlier must not
                        # stop the other records of the day from rendering.
                        logger.warning(
                            "Skipping usage entry nested deeper than %d levels for %s",
                            _entries.MAX_DEPTH,
                            date_str,
                        )
                        continue
                    entries.append(entry)
                    if limit and len(entries) >= limit:
                        return entries
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _unreadable() from exc
    return entries


# ---------------------------------------------------------------------------
# EntryStore
# ---------------------------------------------------------------------------


class EntryStore:
    """Load and aggregate entries from JSONL date-partitioned files."""

    def __init__(self, entries_dir: Optional[Path] = None) -> None:
        self._entries_dir = entries_dir

    @property
    def entries_dir(self) -> Path:
        return self._entries_dir if self._entries_dir is not None else _directory()

    @entries_dir.setter
    def entries_dir(self, folder: Path) -> None:
        self._entries_dir = folder

    def read_entries(
        self,
        start_date: str,
        end_date: str,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Load entries from JSONL files in the given date range."""
        return _read(self.entries_dir, _date_range(start_date, end_date), limit)

    def compute_stats(self, date: str) -> dict[str, Any]:
        """Aggregate metrics for a single date."""
        entries = self.read_entries(date, date)
        if not entries:
            return {
                "date": date,
                "request_count": 0,
                "token_count": 0,
                "cache_hit_pct": 0.0,
                "compression_pct": 0.0,
                "total_cost": 0.0,
            }
        total_tokens = sum(e.get("tokens", 0) for e in entries)
        total_cost = _total(e.get("cost", 0.0) for e in entries)

        # Cache hit tokens come from extra.cache_tokens if present
        cache_tokens = sum((e.get("extra") or {}).get("cache_tokens", 0) for e in entries)
        cache_hit_pct = _ratio(cache_tokens, total_tokens) * 100

        # Compression ratio: raw_tokens / final_tokens - 1 (pct reduction)
        compression_pct_values = [
            (e.get("extra") or {}).get("compression_pct", 0.0) for e in entries
        ]
        compression_pct = _mean(compression_pct_values)
        _finite(total_cost, cache_hit_pct)

        return {
            "date": date,
            "request_count": len(entries),
            "token_count": total_tokens,
            "cache_hit_pct": round(cache_hit_pct, 2),
            "compression_pct": round(compression_pct, 2),
            "total_cost": round(total_cost, 6),
        }

    def compute_rollups(
        self,
        start_date: str,
        end_date: str,
        window_minutes: int = 5,
    ) -> list[dict[str, Any]]:
        """Time-series rollups with configurable window."""
        if window_minutes < 1:
            raise HTTPException(status_code=400, detail="window_minutes must be >= 1")
        entries = self.read_entries(start_date, end_date)
        buckets: dict[str, dict[str, Any]] = {}
        window_sec = window_minutes * 60

        for entry in entries:
            ts_str = entry.get("timestamp", "")
            try:
                ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                continue
            if ts_dt.tzinfo is None:
                # A naive timestamp is local time, read as before. Some platforms
                # cannot convert every year; read those as UTC, not fail the query.
                try:
                    ts_dt = datetime.fromtimestamp(ts_dt.timestamp(), timezone.utc)
                except (OverflowError, OSError, ValueError):
                    ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            # Exact UTC arithmetic: platform timestamp calls reject some years.
            since = ts_dt - _EPOCH
            seconds = since.days * 86400 + since.seconds
            try:
                start = _EPOCH + timedelta(seconds=seconds // window_sec * window_sec)
            except OverflowError:
                logger.warning("Skipping usage entry whose bucket is outside the calendar")
                continue
            bucket_ts = start.isoformat()
            if bucket_ts not in buckets:
                buckets[bucket_ts] = {
                    "timestamp": bucket_ts,
                    "total_tokens": 0,
                    "cache_tokens": 0,
                    "request_count": 0,
                }
            b = buckets[bucket_ts]
            b["total_tokens"] += entry.get("tokens", 0)
            b["cache_tokens"] += (entry.get("extra") or {}).get("cache_tokens", 0)
            b["request_count"] += 1

        return sorted(buckets.values(), key=lambda x: x["timestamp"])

    def top_users(
        self,
        date: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Return top agents by request count for a date."""
        entries = self.read_entries(date, date)
        agent_stats: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"request_count": 0, "total_tokens": 0}
        )
        for entry in entries:
            agent_id = entry.get("agent") or "unknown"
            agent_stats[agent_id]["request_count"] += 1
            agent_stats[agent_id]["total_tokens"] += entry.get("tokens", 0)
        result = [{"agent_id": agent, **stats} for agent, stats in agent_stats.items()]
        result.sort(key=lambda x: x["request_count"], reverse=True)
        return result[:limit]

    def cache_trends(
        self,
        start_date: str,
        end_date: str,
    ) -> list[dict[str, Any]]:
        """Cache hit rate over time (one point per day)."""
        trends = []
        folder = self.entries_dir  # One profile for the whole range.
        for date_str in _date_range(start_date, end_date):
            entries = _read(folder, (date_str,))
            if not entries:
                continue
            total_tokens = sum(e.get("tokens", 0) for e in entries)
            cache_tokens = sum((e.get("extra") or {}).get("cache_tokens", 0) for e in entries)
            hit_rate = _ratio(cache_tokens, total_tokens)
            miss_rate = 1.0 - hit_rate
            _finite(hit_rate, miss_rate)
            trends.append(
                {
                    "timestamp": date_str,
                    "hit_rate": round(hit_rate, 4),
                    "miss_rate": round(miss_rate, 4),
                }
            )
        return trends

    def compression_ratios(self, date: str) -> list[dict[str, Any]]:
        """Average compression ratio per agent for a date."""
        entries = self.read_entries(date, date)
        agent_data: dict[str, list[float]] = defaultdict(list)
        for entry in entries:
            agent_id = entry.get("agent") or "unknown"
            ratio = (entry.get("extra") or {}).get("compression_ratio", None)
            if ratio is not None:
                try:
                    agent_data[agent_id].append(float(ratio))
                except OverflowError:
                    raise _out_of_range() from None
        result = []
        for agent_id, ratios in agent_data.items():
            average = _mean(ratios)
            result.append(
                {
                    "agent_id": agent_id,
                    "avg_compression_ratio": round(average, 4),
                    "sample_count": len(ratios),
                }
            )
        result.sort(key=lambda x: x["agent_id"])  # type: ignore[arg-type, return-value]  # result's dict values are inferred as str | int; the sort key callback isn't statically provable as returning a comparable type
        return result

    def usage_summary(self, date: str) -> dict[str, Any]:
        """Daily usage summary across all agents."""
        entries = self.read_entries(date, date)
        if not entries:
            return {
                "date": date,
                "total_requests": 0,
                "total_tokens": 0,
                "cache_tokens": 0,
                "avg_compression": 0.0,
                "unique_agents": 0,
            }
        total_tokens = sum(e.get("tokens", 0) for e in entries)
        cache_tokens = sum((e.get("extra") or {}).get("cache_tokens", 0) for e in entries)
        compression_vals = [(e.get("extra") or {}).get("compression_ratio", None) for e in entries]
        valid_compression = [v for v in compression_vals if v is not None]
        avg_compression = _mean(valid_compression)
        unique_agents = len({e.get("agent") for e in entries if e.get("agent")})
        return {
            "date": date,
            "total_requests": len(entries),
            "total_tokens": total_tokens,
            "cache_tokens": cache_tokens,
            "avg_compression": round(avg_compression, 4),
            "unique_agents": unique_agents,
        }


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ExportRequest(BaseModel):
    start_date: str
    end_date: str


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class _QueryRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route_handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route_handler(request)
            except RequestValidationError as exc:
                try:
                    try:
                        return await request_validation_exception_handler(request, exc)
                    except ValueError:
                        # Retry with the standard fields when JSON cannot echo the input.
                        detail = [
                            {key: error[key] for key in ("loc", "msg", "type")}
                            for error in exc.errors()
                        ]
                        return JSONResponse(status_code=422, content={"detail": detail})
                except (KeyError, TypeError, ValueError, RecursionError):
                    return JSONResponse(
                        status_code=422,
                        content={
                            "detail": [{"loc": [], "type": "value_error", "msg": "Invalid request"}]
                        },
                    )

        return handle


_store = EntryStore()
router = APIRouter(tags=["query"], route_class=_QueryRoute)


@router.get("/query/entries")
def query_entries(
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    limit: Optional[int] = Query(None, ge=1, le=10000, description="Max entries to return"),
) -> dict[str, Any]:
    """Return all entries for a date range, without a secret in their texts."""
    ids = _EXPORT_ID_FIELDS | {"id"}
    entries = [
        _redact_export_value(entry, keep=ids)
        for entry in _store.read_entries(start_date, end_date, limit=limit)
    ]
    return {"status": "ok", "count": len(entries), "entries": entries}


@router.get("/query/stats")
def query_stats(
    date: str = Query(..., description="Date YYYY-MM-DD"),
) -> dict[str, Any]:
    """Summarize metrics for a date."""
    stats = _store.compute_stats(date)
    return {"status": "ok", "stats": stats}


@router.get("/query/rollups")
def query_rollups(
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    window_minutes: int = Query(5, ge=1, description="Rollup window in minutes"),
) -> dict[str, Any]:
    """Return time-series rollup buckets."""
    rollups = _store.compute_rollups(start_date, end_date, window_minutes=window_minutes)
    return {
        "status": "ok",
        "window_minutes": window_minutes,
        "count": len(rollups),
        "rollups": rollups,
    }


@router.get("/query/top-users")
def query_top_users(
    date: str = Query(..., description="Date YYYY-MM-DD"),
    limit: int = Query(10, ge=1, le=100, description="Max users to return"),
) -> dict[str, Any]:
    """Return top agents by request count."""
    users = [_redact_export_row(row) for row in _store.top_users(date, limit=limit)]
    return {"status": "ok", "date": date, "users": users}


@router.get("/query/cache-trends")
def query_cache_trends(
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
) -> dict[str, Any]:
    """Return cache hit rate over time."""
    trends = _store.cache_trends(start_date, end_date)
    return {"status": "ok", "trends": trends}


@router.get("/query/compression-ratio")
def query_compression_ratio(
    date: str = Query(..., description="Date YYYY-MM-DD"),
) -> dict[str, Any]:
    """Return average compression ratio per agent."""
    ratios = [_redact_export_row(row) for row in _store.compression_ratios(date)]
    return {"status": "ok", "date": date, "compression": ratios}


@router.get("/query/usage-summary")
def query_usage_summary(
    date: str = Query(..., description="Date YYYY-MM-DD"),
) -> dict[str, Any]:
    """Daily usage summary across all agents."""
    summary = _store.usage_summary(date)
    return {"status": "ok", "summary": summary}


@router.post("/query/export")
def query_export(body: ExportRequest) -> StreamingResponse:
    """Export entries as CSV download."""
    entries = _store.read_entries(body.start_date, body.end_date)
    if not entries:
        raise HTTPException(status_code=404, detail="No entries found for date range")
    output = io.StringIO()
    fieldnames = ["id", "timestamp", "agent", "model", "provider", "tokens", "cost", "session_id"]
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for entry in entries:
        row = _redact_export_row({k: entry.get(k, "") for k in fieldnames})
        writer.writerow(dict(zip(row, _csv_row(row.values()))))
    output.seek(0)
    filename = _file_name_part(f"tokenpak-export-{body.start_date}-to-{body.end_date}") + ".csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_query_app(prefix: str = "") -> Any:
    """Create a standalone FastAPI app with query routes."""
    from fastapi import FastAPI

    app = FastAPI(
        title="TokenPak Query API",
        version="5.0.0",
        description="Phase 5B: Agent usage data query and analysis",
    )
    # Behind the guard: the one that is added last is the first to see a request.
    app.add_middleware(_NoSecretInSlashRedirect)
    app.add_middleware(_LocalHttpGuard)
    app.include_router(router, prefix=prefix)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "tokenpak-query"}

    return app
