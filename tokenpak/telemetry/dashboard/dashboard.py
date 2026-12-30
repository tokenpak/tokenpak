"""TokenPak Telemetry Dashboard — Phase 5C.

Provides three views over the telemetry API:
- FinOps:       Cost, savings, compression, per-model/provider breakdown
- Engineering:  Token composition, request volume, agent usage, latency
- Audit:        Trace timeline, segment breakdown, hash chain, usage reconciliation

Auto-refreshes via HTMX every 30 seconds. Static assets (Chart.js, HTMX)
are bundled and served locally.

Usage::

    from tokenpak.telemetry.dashboard.dashboard import create_dashboard_router

    router = create_dashboard_router(storage, rollups)
    app.include_router(router)
"""

from __future__ import annotations

__all__ = (
    "RollupEngine",
    "TelemetryDB",
    "create_dashboard_router",
)


import asyncio
import hmac
import json
import logging
import math
import os
import sqlite3
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, TypedDict
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from tokenpak import _json_output
from tokenpak.core._csv_cells import _csv_row
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._local_http_guard import _file_name_part
from tokenpak.security.retention_policy import (
    _EXPORT_ID_FIELDS,
    _redact_export_row,
    _redact_export_text,
    _redact_export_value,
)
from tokenpak.telemetry._sqlite_uri import connect_readonly
from tokenpak.telemetry.rollups import RollupEngine
from tokenpak.telemetry.storage import TelemetryDB

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2)

_HERE = Path(__file__).parent
_TEMPLATES_DIR = _HERE / "templates"
_STATIC_DIR = _HERE / "static"

templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


class Notification(TypedDict):
    """Dashboard notification retained in the in-memory queue."""

    id: str
    type: str
    title: str
    message: str
    ts: int
    read: bool


class ExportMetadata(TypedDict):
    """Metadata included with dashboard exports."""

    generated_at: str
    filters: dict[str, object]
    pricing_version: str
    record_count: int
    data_source_note: str


class ExportTokenCounts(TypedDict):
    raw_input: object
    compressed_input: object
    output: object


class ExportCost(TypedDict):
    baseline: Optional[float]
    actual: Optional[float]
    savings: Optional[float]
    savings_pct: Optional[float]


class ExportTrace(TypedDict):
    trace_id: object
    timestamp: object
    provider: object
    model: object
    tokens: ExportTokenCounts
    cost: ExportCost
    latency_ms: object
    status: object
    data_source: str


# ── Glossary: load term_cards.json for tooltip/glossary page ──────────────
try:
    import json as _json_mod

    _TERM_CARDS_PATH = _HERE.parent.parent / "term_cards.json"
    _raw_glossary: object = (
        _json_mod.loads(_TERM_CARDS_PATH.read_text()) if _TERM_CARDS_PATH.exists() else {}
    )
    _GLOSSARY_DATA_GLOBAL: dict[str, object] = (
        {str(key): value for key, value in _raw_glossary.items()}
        if isinstance(_raw_glossary, dict)
        else {}
    )
except Exception:
    _GLOSSARY_DATA_GLOBAL = {}
templates.env.globals["glossary_data"] = _GLOSSARY_DATA_GLOBAL


class _HiddenName(str):
    """What a page shows for a name with a secret. A filter with this text finds nothing."""


templates.env.tests["redacted"] = lambda name: isinstance(name, _HiddenName)

# In the address of a page, a filter with a secret is ``model_ref=<this>`` instead of
# ``model=<name>``, so ``model`` always has the stored name itself. The key is new in each
# process, so nobody can test a guess. After a restart, the filter finds nothing.
_REF = "_ref"
_STAND_IN = "tokenpak-hidden-name-"
_STAND_IN_KEY = os.urandom(32)

# --- Notification System ---
_NOTIFICATIONS: deque[Notification] = deque(maxlen=100)
_NOTIF_MAX = 100


def _add_notification(notif_type: str, title: str, message: str) -> Notification:
    """Add a notification to the queue."""
    n: Notification = {
        "id": str(uuid.uuid4()),
        "type": notif_type,
        "title": title,
        "message": message,
        "ts": int(time.time()),
        "read": False,
    }
    _NOTIFICATIONS.appendleft(n)
    return n


def _detect_cost_spike(storage: object) -> list[Notification]:
    """Check if today's cost is >2x the average of the past 7 days."""
    try:
        db_path = storage._db_path if hasattr(storage, "_db_path") else str(storage)
        conn = connect_readonly(db_path)
        conn.row_factory = sqlite3.Row

        today = datetime.now().date().isoformat()
        week_ago = (datetime.now() - timedelta(days=7)).date().isoformat()

        # Get today's total cost
        cursor = conn.execute(
            f"SELECT {sum_sql('estimated_cost')} as total FROM requests WHERE date(timestamp) = ?",
            (today,),
        )
        row = cursor.fetchone()
        today_cost = row["total"] if row else None
        if today_cost is None:
            today_cost = 0.0

        # Get last week's avg (excluding today)
        cursor = conn.execute(
            "SELECT AVG(daily_cost) as avg_cost FROM "
            f"(SELECT date(timestamp) as day, {sum_sql('estimated_cost', 'NULL')} as daily_cost "
            "FROM requests WHERE date(timestamp) BETWEEN ? AND ? AND date(timestamp) != ? "
            "GROUP BY day)",
            (week_ago, today, today),
        )
        row = cursor.fetchone()
        last_week_avg = row["avg_cost"] if row else None
        if last_week_avg is None:
            last_week_avg = 0.0

        conn.close()

        if last_week_avg > 0 and today_cost > 2 * last_week_avg:
            n = _add_notification(
                "alert",
                "Cost Spike Detected",
                f"Today's cost (${today_cost:.2f}) is > 2x the average",
            )
            return [n]
        return []
    except Exception as e:
        logger.warning(f"Cost spike detection failed: {e}")
        return []


def _check_cache_miss_rate(storage: object) -> list[Notification]:
    """Check if cache miss rate is >80% in recent requests."""
    try:
        db_path = storage._db_path if hasattr(storage, "_db_path") else str(storage)
        conn = connect_readonly(db_path)

        # Check the last 1000 requests for cache miss rate
        cursor = conn.execute(
            "SELECT COUNT(*) as total, "
            "SUM(CASE WHEN compilation_mode = 'miss' THEN 1 ELSE 0 END) as misses "
            "FROM (SELECT * FROM requests ORDER BY timestamp DESC LIMIT 1000)"
        )
        row = cursor.fetchone()
        total = row[0] if row else 0
        misses = row[1] if row else 0

        conn.close()

        if total > 0:
            miss_rate = misses / total
            if miss_rate > 0.8:
                n = _add_notification(
                    "warning", "High Cache Miss Rate", f"Cache miss rate is {miss_rate:.1%}"
                )
                return [n]
        return []
    except Exception as e:
        logger.warning(f"Cache miss detection failed: {e}")
        return []


def _check_recent_errors(storage: object) -> list[Notification]:
    """Check if there are any errors (status_code >= 400) in recent requests."""
    try:
        db_path = storage._db_path if hasattr(storage, "_db_path") else str(storage)
        conn = connect_readonly(db_path)

        # Check the last 10000 requests for errors
        cursor = conn.execute(
            "SELECT COUNT(*) as error_count FROM "
            "(SELECT * FROM requests ORDER BY timestamp DESC LIMIT 10000) "
            "WHERE status_code >= 400"
        )
        row = cursor.fetchone()
        error_count = row[0] if row else 0

        conn.close()

        if error_count > 0:
            n = _add_notification("alert", "Recent Errors", f"{error_count} request(s) failed")
            return [n]
        return []
    except Exception as e:
        logger.warning(f"Error detection failed: {e}")
        return []


def _hide_name(name: str) -> str:
    shown = _redact_export_text(name)
    return name if shown == name else _HiddenName(shown)


def _stand_in(name: str) -> str:
    found = hmac.new(_STAND_IN_KEY, name.encode("utf-8", "surrogatepass"), "sha256")
    return _STAND_IN + found.hexdigest()[:32]


#: The filters of a page, with the column of those that select rows.
_FILTERS = {
    "provider": "provider",
    "model": "model",
    "agent": "agent_id",
    "status": "",
    "compression": "",
}
#: A filter with a stand-in that means no stored name.
_UNKNOWN = _HiddenName("hidden name")


def _stored_filters(storage: TelemetryDB, query: Mapping[str, str]) -> dict[str, str]:
    """The stored name of each filter, "" for no filter. A name itself wins over a stand-in.

    This reads all names for a stand-in, so ask only once for each request.
    """
    filters = {}
    for key, column in _FILTERS.items():
        filters[key] = query.get(key, "")
        wanted = query.get(key + _REF, "")
        if filters[key] or not wanted:
            continue
        filters[key] = _UNKNOWN
        if column and wanted.startswith(_STAND_IN):
            names = storage._conn.execute(f"SELECT DISTINCT {column} FROM tp_events").fetchall()
            found = (str(name) for (name,) in names if name and _stand_in(str(name)) == wanted)
            filters[key] = next(found, _UNKNOWN)
    return filters


def _clean_address(request: Request) -> Optional[RedirectResponse]:
    """Send the browser to an address without a secret and with each parameter once.

    The scripts of a page read, change and keep the address. They must see the value that
    the server uses, which is the last one, and never a secret.
    """
    given = dict(request.query_params)
    query = {}
    for key, value in given.items():
        clean = _redact_export_text(value)
        if key.endswith(_REF):
            if given.get(key[: -len(_REF)]):
                continue  # The page now has a name itself for this filter.
            value = clean
        elif clean != value:
            key, value = key + _REF, _stand_in(value)
        query[_redact_export_text(key)] = value
    if list(query.items()) == request.query_params.multi_items():
        return None
    return RedirectResponse(f"?{urlencode(query)}", status_code=303)


def _find_traces(
    storage: TelemetryDB, limit: int, query: Mapping[str, str], for_export: bool = False
) -> tuple[list[dict[str, object]], dict[str, str]]:
    """The traces for the filters of an address, and the stored names of these filters."""
    filters = _stored_filters(storage, query)
    names = [filters[key] for key in ("provider", "model", "agent")]
    if any(name is _UNKNOWN for name in names):
        return [], filters
    return _safe_list_traces(storage, limit, *names, for_export), filters


def _safe_list_traces(
    storage: TelemetryDB,
    limit: int,
    provider: Optional[str],
    model: Optional[str],
    agent: Optional[str],
    for_export: bool = False,
) -> list[dict[str, object]]:
    """List traces, returning empty list on error. An empty filter is no filter."""
    try:
        return storage.list_traces(
            limit=limit,
            offset=0,
            provider=provider or None,
            model=model or None,
            agent_id=agent or None,
            since_ts=None,
            **({"for_export": True} if for_export else {}),
        )
    except TypeError:
        # Older storage API without all params
        try:
            return storage.list_traces(limit=limit, offset=0)
        except Exception:
            return []
    except Exception as e:
        logger.warning(f"list_traces failed: {e}")
        return []


def _redact_names(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """The rows for a page, without a secret in a name. Equal names stay separate rows.

    ``hidden_names`` has the fields that were changed, for the scripts of the page.
    """
    shown = []
    for row in rows:
        clean = _redact_export_row(row)
        hidden = [key for key, name in clean.items() if isinstance(name, str) and name != row[key]]
        clean.update({key: _HiddenName(clean[key]) for key in hidden}, hidden_names=hidden)
        shown.append(clean)
    return shown


def _utc_time(seconds: object) -> str:
    """The text for a stored time, or an empty one when it is no time."""
    try:
        return datetime.fromtimestamp(float(str(seconds)), timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (ValueError, OverflowError, OSError):
        return ""


def _segment_view(segment: dict[str, Any]) -> dict[str, Any]:
    """A stored segment with the names that the page and the drawer read."""
    return {
        **segment,
        "tokens_qmd": segment.get("tokens_after_qmd"),
        "tokens_tp": segment.get("tokens_after_tp"),
        "content_hash": segment.get("final_hash"),
    }


def _build_glossary_context() -> dict[str, object]:
    """Return context dict for the glossary page template."""
    CATEGORIES = {
        "cost": {
            "label": "Cost",
            "icon": "💰",
            "keys": ["baseline_cost", "actual_cost", "savings", "savings_pct", "cost_per_request"],
        },
        "tokens": {
            "label": "Tokens",
            "icon": "🔢",
            "keys": [
                "raw_tokens",
                "final_tokens",
                "cache_tokens",
                "compression_ratio",
                "request_count",
            ],
        },
        "performance": {
            "label": "Performance",
            "icon": "⚡",
            "keys": ["latency_avg", "latency_p95", "latency_p99", "error_rate", "retry_rate"],
        },
        "status": {"label": "Status", "icon": "🔍", "keys": ["reconciled", "estimated"]},
    }
    TERM_LABELS = {
        "baseline_cost": "Baseline Cost",
        "actual_cost": "Actual Cost",
        "savings": "Savings",
        "savings_pct": "Savings %",
        "compression_ratio": "Compression Ratio",
        "error_rate": "Error Rate",
        "retry_rate": "Retry Rate",
        "latency_avg": "Latency (Avg)",
        "latency_p95": "Latency (p95)",
        "latency_p99": "Latency (p99)",
        "raw_tokens": "Raw Tokens",
        "final_tokens": "Final Tokens",
        "reconciled": "Reconciled",
        "estimated": "Estimated",
        "cache_tokens": "Cache Tokens",
        "request_count": "Request Count",
        "cost_per_request": "Cost / Request",
    }
    UNIT_RULES = {
        "baseline_cost": {"example": "$0.0042", "pattern": "$X.XX or $X.XXXX for small values"},
        "actual_cost": {"example": "$0.0042", "pattern": "$X.XX or $X.XXXX for small values"},
        "savings": {"example": "$1.23", "pattern": "$X.XX"},
        "savings_pct": {"example": "23.4%", "pattern": "X.X% (one decimal, no space)"},
        "cost_per_request": {"example": "$0.00042", "pattern": "$X.XXXXX (up to 5 decimal places)"},
        "compression_ratio": {
            "example": "1.4×",
            "pattern": "X.X× (multiplication sign, raw÷final)",
        },
        "error_rate": {"example": "2.3%", "pattern": "X.X%"},
        "retry_rate": {"example": "1.1%", "pattern": "X.X%"},
        "latency_avg": {"example": "142 ms", "pattern": "X ms (integer, space before unit)"},
        "latency_p95": {"example": "287 ms", "pattern": "X ms (integer, space before unit)"},
        "latency_p99": {"example": "512 ms", "pattern": "X ms (integer, space before unit)"},
        "raw_tokens": {"example": "1,234,567", "pattern": "X,XXX with locale commas"},
        "final_tokens": {"example": "876,543", "pattern": "X,XXX with locale commas"},
        "cache_tokens": {"example": "234,567", "pattern": "X,XXX with locale commas"},
        "request_count": {"example": "10,482", "pattern": "X,XXX with locale commas"},
    }
    ALL_UNIT_RULES = {
        "currency": {"example": "$0.0042", "pattern": "$X.XX or $X.XXXX for values < $0.01"},
        "latency": {"example": "142 ms", "pattern": "X ms (integer, space before unit)"},
        "percentage": {"example": "23.4%", "pattern": "X.X% (one decimal, no space before %)"},
        "token_count": {"example": "1,234,567", "pattern": "X,XXX with locale commas"},
        "ratio": {"example": "1.4×", "pattern": "X.X× (multiplication sign)"},
    }
    return {
        "glossary": _GLOSSARY_DATA_GLOBAL,
        "categories": CATEGORIES,
        "term_labels": TERM_LABELS,
        "unit_rules": UNIT_RULES,
        "all_unit_rules": ALL_UNIT_RULES,
    }


def _compare_offset(days: int, compare_range: str) -> int:
    if compare_range == "last_month":
        return 30
    if compare_range == "same_period_last_month":
        return 30
    return days


def create_dashboard_router(
    storage: TelemetryDB,
    rollups: RollupEngine,
) -> APIRouter:
    """Create the dashboard router.

    Parameters
    ----------
    storage:
        TelemetryDB instance for raw trace queries.
    rollups:
        RollupEngine instance for aggregated summaries and timeseries.

    Returns
    -------
    APIRouter
        FastAPI router — mount at /dashboard.
    """
    router = APIRouter(prefix="/dashboard")

    # Static files are mounted by the app (not router) — see create_app()

    # -----------------------------------------------------------------------
    # Helper: fetch dimension lists for filter dropdowns
    # -----------------------------------------------------------------------
    def _get_filter_options() -> tuple[list[str], list[str], list[str]]:
        """Return available providers, models, agents for filter dropdowns."""
        try:
            cur = storage._conn.cursor()
            cur.execute(
                "SELECT DISTINCT provider FROM tp_events WHERE provider != '' ORDER BY provider"
            )
            providers = [_hide_name(str(r[0])) for r in cur.fetchall()]
            cur.execute("SELECT DISTINCT model FROM tp_events WHERE model != '' ORDER BY model")
            models = [_hide_name(str(r[0])) for r in cur.fetchall()]
            cur.execute(
                "SELECT DISTINCT agent_id FROM tp_events WHERE agent_id != '' ORDER BY agent_id"
            )
            agents = [_hide_name(str(r[0])) for r in cur.fetchall()]
            return providers, models, agents
        except Exception:
            return [], [], []

    def _filter_ctx(
        days: int, query: Mapping[str, str], stored: Mapping[str, str]
    ) -> dict[str, object]:
        """Build shared filter context dict for all views."""
        providers, models, agents = _get_filter_options()
        # As in the address, see _clean_address.
        refs = {key: query[key + _REF] for key in _FILTERS if stored[key] and not query.get(key)}
        filters = {key: query.get(key, "") for key in _FILTERS}
        for key in ("status", "compression"):
            filters[key] = filters[key] or "all"
        names = {
            key: _HiddenName(_redact_export_text(stored[key])) if key in refs else value
            for key, value in filters.items()
        }
        return {
            "days": days,
            **{f"filter_{key}": value for key, value in filters.items()},
            "filter_names": names,
            "filter_refs": refs,
            "filter_state": {"filters": {"days": str(days), **filters}, "hidden": list(refs)},
            "providers": providers,
            "models": models,
            "agents": agents,
        }

    # Exposing the static dir path for app-level mounting:
    setattr(router, "state", {"static_dir": str(_STATIC_DIR)})

    # -----------------------------------------------------------------------
    # Root redirect
    # -----------------------------------------------------------------------

    @router.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        """Serve the telemetry dashboard HTML page."""
        return RedirectResponse(url="/dashboard/finops")

    # -----------------------------------------------------------------------
    # FinOps View
    # -----------------------------------------------------------------------

    @router.get("/finops", response_class=HTMLResponse)
    async def finops(
        request: Request,
        days: int = Query(7, ge=1, le=365),
        partial: int = Query(0),
        provider: Optional[str] = Query(None),
        model: Optional[str] = Query(None),
        agent: Optional[str] = Query(None),
        compare: bool = Query(False),
        compare_range: Optional[str] = Query("previous"),
        status: Optional[str] = Query(None),
        compression: Optional[str] = Query(None),
    ) -> Response:
        """FinOps dashboard — cost, savings, compression."""
        if clean := _clean_address(request):
            return clean
        loop = asyncio.get_event_loop()
        query = request.query_params
        stored = await loop.run_in_executor(_executor, _stored_filters, storage, query)

        summary = await loop.run_in_executor(_executor, rollups.get_summary, days)
        cost_ts = await loop.run_in_executor(
            _executor, rollups.get_timeseries, "cost", "day", days, None, None, None
        )
        req_ts = await loop.run_in_executor(
            _executor, rollups.get_timeseries, "requests", "day", days, None, None, None
        )
        savings_ts = await loop.run_in_executor(
            _executor, rollups.get_timeseries, "savings", "day", days, None, None, None
        )

        # Savings summary + milestones
        try:
            from tokenpak.telemetry.milestones import (
                get_pending_milestones,
                get_savings_history,
                get_savings_summary,
            )

            savings_summary = await loop.run_in_executor(_executor, get_savings_summary, None)
            savings_history = await loop.run_in_executor(
                _executor, lambda: get_savings_history(days=days)
            )
            pending_milestones = await loop.run_in_executor(_executor, get_pending_milestones, None)
        except Exception:
            from types import SimpleNamespace

            savings_summary = SimpleNamespace(  # type: ignore[assignment]  # SimpleNamespace stands in for the real savings-summary type when the milestones lookup fails; matches its attribute set by construction, not by static type
                lifetime_savings=0,
                savings_30d=0,
                savings_7d=0,
                trend_pct=0,
                efficiency_score=0,
                compression_pct=0,
                total_requests=0,
            )
            savings_history = []
            pending_milestones = []

        totals = summary.get("totals", {})
        ctx = {
            "request": request,
            "view": "finops",
            "summary": totals,  # Alias for templates that expect summary.total_*
            "totals": totals,
            "by_provider": _redact_names(summary.get("by_provider", [])),
            "by_model": _redact_names(summary.get("by_model", [])),
            "by_agent": _redact_names(summary.get("by_agent", [])),
            "cost_timeseries": cost_ts,
            "requests_timeseries": req_ts,
            "savings_timeseries": savings_ts,
            "cost_components": rollups.get_cost_components(days),
            "cache_stats": rollups.get_cache_stats(days),
            "savings_summary": savings_summary,
            "savings_history": [
                {"date": p.date, "daily": p.daily_savings, "cumulative": p.cumulative_savings}
                for p in savings_history
            ],
            "pending_milestones": [
                {"id": m.id, "label": m.label, "milestone_type": m.milestone_type}
                for m in pending_milestones
            ],
            **_filter_ctx(days, query, stored),
        }

        tmpl = "finops_partial.html" if partial else "finops.html"
        return templates.TemplateResponse(request, tmpl, ctx)

    # -----------------------------------------------------------------------
    # Engineering View
    # -----------------------------------------------------------------------

    @router.get("/engineering", response_class=HTMLResponse)
    async def engineering(
        request: Request,
        days: int = Query(7, ge=1, le=365),
        partial: int = Query(0),
        provider: Optional[str] = Query(None),
        model: Optional[str] = Query(None),
        agent: Optional[str] = Query(None),
        status: Optional[str] = Query(None),
        compression: Optional[str] = Query(None),
    ) -> Response:
        """Engineering dashboard — tokens, requests, agents."""
        if clean := _clean_address(request):
            return clean
        loop = asyncio.get_event_loop()

        summary = await loop.run_in_executor(_executor, rollups.get_summary, days)
        token_ts = await loop.run_in_executor(
            _executor, rollups.get_timeseries, "tokens", "day", days, None, None, None
        )
        req_ts = await loop.run_in_executor(
            _executor, rollups.get_timeseries, "requests", "day", days, None, None, None
        )

        totals = summary.get("totals", {})
        # Top token offenders (largest requests) for engineering drilldown
        query = request.query_params
        top_traces_raw, stored = await loop.run_in_executor(
            _executor, _find_traces, storage, 50, query
        )
        top_traces = sorted(
            top_traces_raw,
            key=lambda t: _as_float(t.get("input_billed") or t.get("total_tokens_billed") or 0),
            reverse=True,
        )[:20]

        ctx = {
            "request": request,
            "view": "engineering",
            "summary": totals,  # Alias for templates that expect summary.total_tokens
            "totals": totals,
            "by_provider": _redact_names(summary.get("by_provider", [])),
            "by_model": _redact_names(summary.get("by_model", [])),
            "by_agent": _redact_names(summary.get("by_agent", [])),
            "token_timeseries": token_ts,
            "request_timeseries": req_ts,
            "latency_timeseries": [],  # Placeholder - latency tracking not yet implemented
            "error_timeseries": [],  # Placeholder - error tracking not yet implemented
            "token_composition": [],  # Placeholder - composition breakdown not yet implemented
            "top_traces": _redact_names(top_traces),
            **_filter_ctx(days, query, stored),
        }

        tmpl = "engineering_partial.html" if partial else "engineering.html"
        return templates.TemplateResponse(request, tmpl, ctx)

    # -----------------------------------------------------------------------
    # Integration View
    # -----------------------------------------------------------------------

    @router.get("/integration", response_class=HTMLResponse)
    async def integration(request: Request) -> Response:
        """Integration settings page."""
        ctx = {
            "request": request,
            "view": "integration",
            "days": 7,
            "filter_provider": "",
            "filter_model": "",
            "filter_agent": "",
            "filter_status": "all",
            "filter_compression": "all",
        }
        return templates.TemplateResponse(request, "integration.html", ctx)

    # -----------------------------------------------------------------------
    # Audit View
    # -----------------------------------------------------------------------

    @router.get("/export/csv")
    async def export_csv(
        request: Request,
        days: int = Query(default=7, ge=1, le=365),
        provider: Optional[str] = Query(default=""),
        model: Optional[str] = Query(default=""),
        agent: Optional[str] = Query(default=""),
        status: Optional[str] = Query(default="all"),
        limit: int = Query(default=10000, ge=1, le=10000),
    ) -> Response:
        """Export traces as CSV."""
        import asyncio
        import datetime

        from fastapi.responses import Response

        loop = asyncio.get_event_loop()
        traces, stored = await loop.run_in_executor(
            _executor, _find_traces, storage, limit, request.query_params, True
        )

        filters = {
            "days": days,
            "provider": stored["provider"],
            "model": stored["model"],
            "agent": stored["agent"],
            "status": status,
        }
        csv_content = _build_csv_export(traces, filters)

        filename = f"tokenpak-export-{datetime.date.today().isoformat()}.csv"
        return Response(
            content=csv_content,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/export/json")
    async def export_json(
        request: Request,
        days: int = Query(default=7, ge=1, le=365),
        provider: Optional[str] = Query(default=""),
        model: Optional[str] = Query(default=""),
        agent: Optional[str] = Query(default=""),
        status: Optional[str] = Query(default="all"),
        limit: int = Query(default=10000, ge=1, le=10000),
    ) -> Response:
        """Export traces as JSON."""
        import asyncio
        import datetime

        from fastapi.responses import Response

        loop = asyncio.get_event_loop()
        traces, stored = await loop.run_in_executor(
            _executor, _find_traces, storage, limit, request.query_params, True
        )

        filters = {
            "days": days,
            "provider": stored["provider"],
            "model": stored["model"],
            "agent": stored["agent"],
            "status": status,
        }
        json_content = _build_json_export(traces, filters)

        filename = f"tokenpak-export-{datetime.date.today().isoformat()}.json"
        return Response(
            content=json_content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/export/trace/{trace_id}")
    async def export_trace(trace_id: str) -> Response:
        """Export single trace as JSON."""
        import asyncio

        from fastapi.responses import Response

        loop = asyncio.get_event_loop()
        traces = await loop.run_in_executor(
            _executor, lambda: storage.list_traces(limit=1, trace_id=trace_id, for_export=True)
        )

        if not traces:
            return Response(
                content='{"error": "Trace not found"}',
                status_code=404,
                media_type="application/json",
            )

        trace_data = _format_trace_for_export(traces[0])
        json_content = _json_output.dumps(
            {
                "export_metadata": _export_metadata({"trace_id": trace_id}, 1),
                "trace": trace_data,
            },
            indent=2,
        )

        filename = f"tokenpak-trace-{_file_name_part(trace_id)}.json"
        return Response(
            content=json_content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/audit", response_class=HTMLResponse)
    async def audit(
        request: Request,
        days: int = Query(7, ge=1, le=365),
        partial: int = Query(0),
        provider: Optional[str] = Query(None),
        model: Optional[str] = Query(None),
        agent: Optional[str] = Query(None),
        status: Optional[str] = Query(None),
        compression: Optional[str] = Query(None),
    ) -> Response:
        """Audit dashboard — trace timeline, filters, drilldown."""
        if clean := _clean_address(request):
            return clean
        loop = asyncio.get_event_loop()

        summary = await loop.run_in_executor(_executor, rollups.get_summary, days)
        query = request.query_params
        traces, stored = await loop.run_in_executor(_executor, _find_traces, storage, 100, query)

        # Pagination defaults (100 traces per page)
        page = 1
        per_page = 100
        total_traces = len(traces)
        total_pages = max(1, (total_traces + per_page - 1) // per_page)

        ctx = {
            "request": request,
            "view": "audit",
            "totals": summary.get("totals", {}),
            "traces": _redact_names(traces),
            "trace_count": total_traces,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            **_filter_ctx(days, query, stored),
        }

        tmpl = "audit_partial.html" if partial else "audit.html"
        return templates.TemplateResponse(request, tmpl, ctx)

    @router.get("/audit/trace/{trace_id}", response_class=HTMLResponse)
    async def audit_trace_detail(
        request: Request,
        trace_id: str,
        days: int = Query(7),
        format: str = Query("html"),
    ) -> Response:
        """Full trace detail with segments and hash chain.

        HTML for the panel below the timeline, or ``format=json`` for the drawer.
        """
        loop = asyncio.get_event_loop()

        def load() -> dict[str, Any]:
            def clean(record: Any) -> Any:
                return _redact_export_value(record, keep=_EXPORT_ID_FIELDS)

            stored = storage.get_trace(trace_id)
            segments = [clean(segment) for segment in stored.pop("segments", None) or []]
            return {**{key: clean(record) for key, record in stored.items()}, "segments": segments}

        trace_data = await loop.run_in_executor(_executor, load)
        event = trace_data.get("event") or {}
        usage = trace_data.get("usage") or {}
        cost = trace_data.get("cost") or {}
        segments = [_segment_view(segment) for segment in trace_data.get("segments") or []]
        if event:
            event = {**event, "ts_iso": _utc_time(event.get("ts"))}

        if format == "json":
            return Response(
                _json_output.dumps(
                    {"event": event, "usage": usage, "cost": cost, "segments": segments}
                ),
                status_code=200 if event else 404,
                media_type="application/json",
            )

        ctx = {
            "request": request,
            "trace": {"trace_id": trace_id, **event},
            "event": event,
            "usage": usage,
            "cost": cost,
            "segments": sorted(segments, key=lambda s: s.get("order", 0)),
            "days": days,
        }

        return templates.TemplateResponse(request, "trace_detail.html", ctx)

    @router.get("/executive-summary")
    async def executive_summary_api(
        days: int = Query(default=7, ge=1, le=365),
        provider: Optional[str] = Query(default=""),
        model: Optional[str] = Query(default=""),
        format: str = Query(default="paragraph"),
    ) -> dict[str, object]:
        """Generate executive summary in paragraph or bullet format."""
        import asyncio
        import functools

        loop = asyncio.get_event_loop()
        summary = await loop.run_in_executor(
            _executor,
            functools.partial(
                _generate_executive_summary,
                rollups,
                days,
                provider or None,
                model or None,
                format,
            ),
        )
        return {"summary": summary, "format": format, "days": days}

    # -----------------------------------------------------------------------
    # Settings View
    # -----------------------------------------------------------------------

    @router.get("/settings", response_class=HTMLResponse)
    @router.get("/settings/{section}", response_class=HTMLResponse)
    async def settings_view(request: Request, section: str = "personal") -> Response:
        """Settings page with 8 sections."""
        valid_sections = [
            "personal",
            "dashboard",
            "data",
            "pricing",
            "alerts",
            "access",
            "integrations",
            "system",
        ]
        if section not in valid_sections:
            section = "personal"
        ctx = {
            "request": request,
            "view": "settings",
            "section": section,
            "sections": valid_sections,
        }
        return templates.TemplateResponse(request, "settings.html", ctx)

    @router.post("/settings/save", response_class=HTMLResponse)
    async def settings_save(request: Request) -> HTMLResponse:
        """Server-side settings save (stub; most prefs use localStorage)."""
        try:
            await request.json()
        except Exception:
            pass
        return HTMLResponse(content='{"status":"ok"}', media_type="application/json")

    # --- Notification endpoints ---
    @router.get("/notifications")
    async def get_notifications(limit: int = Query(20)) -> dict[str, object]:
        """Get recent notifications."""
        notifs = list(_NOTIFICATIONS)[:limit]
        unread = sum(1 for n in _NOTIFICATIONS if not n["read"])
        return {"notifications": notifs, "unread": unread}

    @router.post("/notifications/{notification_id}/read")
    async def mark_notification_read(
        notification_id: str,
    ) -> dict[str, bool] | tuple[dict[str, bool], int]:
        """Mark a notification as read."""
        for n in _NOTIFICATIONS:
            if n["id"] == notification_id:
                n["read"] = True
                return {"ok": True}
        return {"ok": False}, 404

    @router.post("/notifications/read-all")
    async def mark_all_read() -> dict[str, object]:
        """Mark all notifications as read."""
        count = 0
        for n in _NOTIFICATIONS:
            if not n["read"]:
                n["read"] = True
                count += 1
        return {"ok": True, "marked": count}

    @router.get("/glossary", response_class=HTMLResponse)
    async def glossary_view(request: Request) -> Response:
        """Terminology glossary page — standardized terms and definitions."""
        ctx = _build_glossary_context()
        ctx["request"] = request
        ctx["view"] = "glossary"
        return templates.TemplateResponse(request, "glossary.html", ctx)

    return router


# ─────────────────────────────────────────────────────────────────────────────
# Executive Summary generator
# ─────────────────────────────────────────────────────────────────────────────


def _generate_executive_summary(
    rollups: Any,
    days: int,
    provider: str | None = None,
    model: str | None = None,
    format: str = "paragraph",
) -> str:
    """Generate executive summary in paragraph or bullet format."""
    import datetime

    # Fetch current period stats
    try:
        cur_stats = rollups.get_summary_stats(days=days)
    except Exception:
        cur_stats = {}

    total_cost = float(cur_stats.get("total_cost_usd", 0) or 0)
    total_savings = float(cur_stats.get("total_savings_usd", 0) or 0)
    savings_pct = float(cur_stats.get("savings_pct", 0) or 0)
    requests = int(cur_stats.get("request_count", 0) or 0)

    # Previous period comparison
    prev_stats = {}
    try:
        prev_stats = rollups.get_summary_stats(days=days)  # Would need offset parameter
    except Exception:
        pass
    prev_cost = float(prev_stats.get("total_cost_usd", 0) or 0)

    cost_delta_pct: float = 0
    if prev_cost > 0:
        cost_delta_pct = round((total_cost - prev_cost) / prev_cost * 100, 1)

    # Top driver (provider or model)
    top_driver = "Unknown"
    top_driver_pct = 0
    try:
        by_prov = rollups.get_cost_by_provider(days=days) or []
        if by_prov:
            top = max(by_prov, key=lambda x: float(x.get("cost_usd", 0) or 0))
            top_driver = top.get("provider", "Unknown")
            top_cost = float(top.get("cost_usd", 0) or 0)
            top_driver_pct = round(top_cost / total_cost * 100) if total_cost > 0 else 0
    except Exception:
        pass

    # Date range
    end = datetime.date.today()
    start = end - datetime.timedelta(days=days - 1)
    date_range = f"{start.strftime('%b %d')}-{end.strftime('%d, %Y')}"

    # Risk factors
    risks = []
    error_rate = float(cur_stats.get("error_rate", 0) or 0)
    if error_rate > 0.05:
        risks.append(f"Error rate elevated at {error_rate * 100:.1f}%")

    # Trend label
    if cost_delta_pct > 5:
        trend = f"increased {abs(cost_delta_pct)}%"
    elif cost_delta_pct < -5:
        trend = f"decreased {abs(cost_delta_pct)}%"
    else:
        trend = "remained stable"

    # Generate summary
    if format == "bullets":
        lines = [
            f"📊 **Executive Summary** ({date_range})",
            "",
            f"• **Total Spend:** ${total_cost:,.2f}",
            f"• **Savings:** ${total_savings:,.2f} ({savings_pct:.0f}% of baseline)",
        ]

        if cost_delta_pct != 0:
            direction = "↓ improving" if cost_delta_pct < 0 else "↑ increasing"
            lines.append(f"• **vs Last Period:** {cost_delta_pct:+.0f}% ({direction})")

        if top_driver != "Unknown":
            lines.append(f"• **Top Driver:** {top_driver} ({top_driver_pct}% of spend)")

        if savings_pct > 0:
            compression_ratio = 1 / (1 - savings_pct / 100) if savings_pct < 100 else 1
            lines.append(f"• **Efficiency:** Compression ratio {compression_ratio:.1f}:1")

        if risks:
            lines.append(f"• **Risks:** {'; '.join(risks)}")
        else:
            lines.append("• **Status:** No anomalies detected")

        return "\n".join(lines)

    else:  # paragraph
        para = f"For {date_range}, total AI spend was ${total_cost:,.2f}"

        if total_savings > 0:
            para += f" with compression saving ${total_savings:,.2f} ({savings_pct:.0f}%)"

        para += ". "

        if cost_delta_pct != 0:
            para += f"Costs {trend} versus the prior period"
            if abs(cost_delta_pct) > 10:
                para += f", primarily due to {'reduced usage' if cost_delta_pct < 0 else 'increased usage'}"
            para += ". "

        if top_driver != "Unknown":
            para += f"{top_driver} accounts for {top_driver_pct}% of total spend. "

        if risks:
            para += f"Attention needed: {'; '.join(risks)}. "
        else:
            para += "No significant anomalies detected. "

        para += f"Total requests: {requests:,}."

        return para


# ─────────────────────────────────────────────────────────────────────────────
# Export System helpers
# ─────────────────────────────────────────────────────────────────────────────


def _export_metadata(filters: Mapping[str, object], record_count: int) -> ExportMetadata:
    """Generate export metadata header."""
    import datetime

    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat() + "Z",
        "filters": {k: v for k, v in _redact_export_row(filters).items() if v},
        "pricing_version": "2026.02",
        "record_count": record_count,
        "data_source_note": "Cost estimates based on token counts × model pricing. Not verified against billing.",
    }


def _as_float(value: object) -> float:
    """Coerce a telemetry scalar to float without accepting arbitrary objects."""
    if isinstance(value, (str, bytes, int, float)):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def _number(value: object) -> Optional[float]:
    """The stored number, or None when there is none."""
    if isinstance(value, (str, bytes, int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    return None


#: What the clients call the two counts of a request.
_SENT_INPUT = ("input_tokens", "prompt_tokens", "input")
_SENT_OUTPUT = ("output_tokens", "completion_tokens", "output")


def _sent_usage(row: Mapping[str, object]) -> Mapping[str, object]:
    """What the client sent as the usage. A row has it only if one of its numbers is 0."""
    raw = row.get("usage_raw")
    try:
        sent = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        sent = None
    return sent if isinstance(sent, dict) else {}


def _latency(row: Mapping[str, object]) -> object:
    """The stored duration. A 0 counts only if the client sent it, else it is None."""
    raw = row.get("sent_durations")
    sent = json.loads(raw) if isinstance(raw, str) else []
    return row.get("duration_ms") or (0.0 if any(_number(value) == 0 for value in sent) else None)


def _token_counts(row: Mapping[str, object], sent: Mapping[str, object]) -> tuple[object, object]:
    """Input and output. A stored 0 counts only if the client sent it, else it is None."""
    counts = row.get("input_billed"), row.get("output_billed")
    first, second = (
        count or (0 if any(_number(sent.get(name)) == 0 for name in names) else None)
        for count, names in zip(counts, (_SENT_INPUT, _SENT_OUTPUT))
    )
    return first, second


def _format_trace_for_export(row: Mapping[str, object]) -> ExportTrace:
    """Convert a row of ``list_traces(for_export=True)``, without a secret in its names.

    The tables have a 0 for a number that nobody stored. The export has None for it.
    """
    row = _redact_export_row(row)

    # The same numbers as "Raw Tok", "Out Tok", "Actual $" and "Savings $" on the audit page.
    sent = _sent_usage(row)
    raw_input, output = _token_counts(row, sent)
    actual = _number(row.get("actual_cost"))
    sent_cost = sent.get("cost")
    if isinstance(sent_cost, dict):
        sent_cost = sent_cost.get("total")
    # A recalculation of the costs does not change the total that the page shows.
    if (
        not actual
        and _number(sent_cost) != 0
        and (row.get("cost_source") == "unknown" or _number(row.get("recalculated_cost")))
    ):
        actual = None
    savings = _number(row.get("savings_total"))
    baseline = _number(row.get("baseline_cost")) or None
    if baseline is None and not savings:
        savings = None  # Without a baseline, nobody calculated it.
    percent = savings / baseline * 100 if savings is not None and baseline else None

    def rounded(value: Optional[float], digits: int = 4) -> Optional[float]:
        return None if value is None else round(value, digits)

    return {
        "trace_id": row.get("trace_id", ""),
        "timestamp": row.get("ts_iso") or "",
        "provider": row.get("provider", ""),
        "model": row.get("model", ""),
        "tokens": {
            "raw_input": raw_input,
            "compressed_input": row.get("actual_input_tokens") or None,
            "output": output,
        },
        "cost": {
            "baseline": rounded(baseline),
            "actual": rounded(actual),
            "savings": rounded(savings),
            "savings_pct": rounded(percent, 1),
        },
        "latency_ms": _latency(row),
        "status": row.get("status", "unknown"),
        "data_source": "estimated",
    }


def _build_csv_export(traces: Sequence[Mapping[str, object]], filters: Mapping[str, object]) -> str:
    """Generate CSV content as string."""
    import csv
    import datetime
    import io

    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)

    # Metadata comment rows
    writer.writerow(["# TokenPak Export"])
    writer.writerow(
        ["# Generated:", datetime.datetime.now(datetime.timezone.utc).isoformat() + "Z"]
    )
    writer.writerow(
        ["# Filters:", str({k: v for k, v in _redact_export_row(filters).items() if v})]
    )
    writer.writerow(["# Pricing:", "2026.02"])
    writer.writerow([])

    # Header row
    writer.writerow(
        [
            "trace_id",
            "timestamp",
            "provider",
            "model",
            "raw_input_tokens",
            "compressed_input_tokens",
            "output_tokens",
            "baseline_cost",
            "actual_cost",
            "savings",
            "savings_pct",
            "latency_ms",
            "status",
            "data_source",
        ]
    )

    # Data rows
    for t in traces:
        ex = _format_trace_for_export(t)
        writer.writerow(
            _csv_row(
                [
                    ex["trace_id"],
                    ex["timestamp"],
                    ex["provider"],
                    ex["model"],
                    ex["tokens"]["raw_input"],
                    ex["tokens"]["compressed_input"],
                    ex["tokens"]["output"],
                    ex["cost"]["baseline"],
                    ex["cost"]["actual"],
                    ex["cost"]["savings"],
                    ex["cost"]["savings_pct"],
                    ex["latency_ms"],
                    ex["status"],
                    ex["data_source"],
                ]
            )
        )

    return output.getvalue()


def _build_json_export(
    traces: Sequence[Mapping[str, object]], filters: Mapping[str, object]
) -> str:
    """Generate JSON export with metadata."""
    data = [_format_trace_for_export(t) for t in traces]
    return _json_output.dumps(
        {
            "export_metadata": _export_metadata(filters, len(data)),
            "data": data,
        },
        indent=2,
    )
