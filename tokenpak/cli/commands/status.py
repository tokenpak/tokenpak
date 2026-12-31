"""status command — runtime health, routing, and measured savings.

Default output leads with runtime state: is the proxy running, is a client
actually routed through it, and is it operating on context. Savings follow,
and only as measured figures — an unmeasured plane reports "unavailable"
rather than a zero that reads like a result.

Modes:
    tokenpak status             → runtime-first (default)
    tokenpak status --full      → current technical output (backward compatible)
    tokenpak status --minimal   → one-liner for scripts
    tokenpak status --tpk-cache → compact TPK cache attribution surface
    tokenpak status --json      → machine-readable JSON
    tokenpak status --no-meme   → suppress tagline
"""

from __future__ import annotations

__all__ = (
    "DB_DEFAULT",
    "HAS_CLICK",
    "MEME_LINES",
    "PROXY_DEFAULT",
    "SEP",
    "SEP_INNER",
    "TAGLINES",
    "TYPE_CHECKING",
    "get_rates",
    "run",
    "run_full",
    "upgrade_cta_line",
)

import contextvars
import json
import math
import os
import random
import sqlite3
import sys
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, cast
from urllib.error import HTTPError

from tokenpak import _json_output, _paths
from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._ledger_time import requests_since

if TYPE_CHECKING:
    from tokenpak.core.contracts.session_economics import SessionEconomics
    from tokenpak.telemetry.pricing_rates import _ModelCost

try:
    import click

    HAS_CLICK = True
except ImportError:
    HAS_CLICK = False

# Import pricing from the dynamic model registry
try:
    from tokenpak.models import get_rates
except ImportError:

    def get_rates(model: Optional[str] = None) -> dict[str, float]:
        return {"input": 3.0, "cached": 0.30, "output": 15.0}


_lic: ModuleType | None
try:
    from tokenpak import licensing as _lic
    from tokenpak.cli.commands.upgrade import upgrade_cta_line
except ImportError:
    _lic = None

    def upgrade_cta_line() -> str:
        return ""


def _estimate_session_savings(
    session: dict[str, Any],
) -> dict[str, Any] | None:
    """Return typed pricing output when the optional telemetry helper is present."""
    try:
        from tokenpak.telemetry.pricing_rates import estimate_savings
    except ImportError:
        return None
    return cast(dict[str, Any], estimate_savings(session))


# ---------------------------------------------------------------------------
# Meme lines — 28 curated entries, random pick per invocation
# ---------------------------------------------------------------------------

TAGLINES = [
    "Every request measured. Every number sourced.",
    "Local proxy. Your keys, your machine, your logs.",
    "No code changes. No cloud. No credentials stored.",
    "Receipts, not estimates.",
    "Measure first. Optimize second.",
    "What you did not send is the saving.",
    "Compression is reported only where it was applied.",
    "Routing decisions are logged and replayable.",
    "Unmeasured is shown as unmeasured, never as zero.",
    "Your traffic is yours. TokenPak just accounts for it.",
]

# The previous list was written in clickbait register — "Your API provider
# hates this one trick.", "Prompt obesity is a real condition." — and printed
# directly beneath the spend figures, which is the one place on the surface
# that has to read as a receipt. Two of the lines also asserted numbers
# ("90% filler") that no measurement supports.
#
# `--no-meme` and this alias stay for compatibility with the flag users and
# the companion launcher already depend on.
MEME_LINES = TAGLINES

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SEP = "────────────────────────────────────────"


def _free_tier_upgrade_hint() -> Optional[str]:
    """Return an upgrade hint, or ``None`` when no enrollment destination exists.

    Public Pro enrollment is unavailable, so this footer is suppressed by
    default. It printed on *every* status run and pointed at a URL that returns
    404, making the most-displayed call-to-action in the product a dead link.
    ``upgrade_cta_line()`` returns non-empty only when an operator has set
    ``TOKENPAK_UPGRADE_URL`` for a private cohort.
    """
    if _lic is None:
        return None
    cta = upgrade_cta_line()
    if not cta:
        return None
    try:
        summary = _lic.summary_for_cli()
    except Exception:
        return None
    if summary.get("tier") != getattr(_lic, "TIER_FREE", "free"):
        return None
    return cta


def _print_free_tier_upgrade_hint() -> None:
    hint = _free_tier_upgrade_hint()
    if hint:
        print()
        print(hint)


SEP_INNER = "─────────────────────────────────"
PROXY_DEFAULT = "http://127.0.0.1:8766"
_SELECTED_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar(
    "status_session", default=""
)
# Canonical fresh-install fallback. Only used when the
# resolver finds no existing store; the legacy ``~/tokenpak/monitor.db`` literal
# was removed so this never seeds a divergent pre-dot store.
DB_DEFAULT = os.environ.get(
    "TOKENPAK_DB",
    str(_paths.write_home() / "monitor.db"),
)


# ---------------------------------------------------------------------------
# Network / DB helpers
# ---------------------------------------------------------------------------


def _proxy_port(proxy_base: str) -> int:
    """Port from a proxy base URL, falling back to the configured default."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(proxy_base)
        if parsed.port:
            return int(parsed.port)
    except (ValueError, TypeError):
        pass
    from tokenpak.core.runtime._proxy_port import selected_port

    return selected_port(strict=False)


def _fetch(url: str, timeout: int = 5) -> Optional[Dict[str, Any]]:
    """Fetch JSON from a URL. Returns None on failure."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            payload = json.loads(r.read())
            if isinstance(payload, dict):
                return payload
            return None
    except Exception:
        return None


def _session_economics_enabled() -> bool:
    """Whether default human surfaces render the session-economics display.

    ``status.session_economics.enabled`` defaults to true; ``false``
    suppresses only the default human status/dashboard display. Explicit
    reads (``status --json`` and the companion tool) stay available so the
    toggle never hides data from a caller who asked for it.
    """
    try:
        from tokenpak.core import config_loader

        return bool(
            config_loader.get(
                "status.session_economics.enabled",
                True,
                env_var="TOKENPAK_STATUS_SESSION_ECONOMICS",
                cast=bool,
            )
        )
    except Exception:
        return True


def _fetch_session_economics(proxy_base: str) -> tuple[Optional["SessionEconomics"], str]:
    """Fetch and validate the session-economics contract from the local proxy.

    Thin adapter: session selection happens inside the proxy (explicit id →
    active marker → latest completed ledger session), and the payload is
    validated with ``SessionEconomics.from_dict()`` before any projection.
    Returns ``(economics, reason)`` — ``None`` economics with a reason when
    the surface is honestly unavailable (proxy down, invalid payload).
    """
    url = f"{proxy_base}/v1/messages/session-economics"
    from tokenpak.status.binding import ENV, current_session, valid_session

    selected = _SELECTED_SESSION.get()
    if not selected:
        selected = (
            current_session() if os.environ.get(ENV) else os.environ.get("CODEX_THREAD_ID", "")
        )
    if os.environ.get(ENV) and not selected:
        return None, "waiting for this launch's session"
    if selected and not valid_session(selected):
        return None, "invalid session identity"
    req = urllib.request.Request(
        url,
        data=json.dumps({"session_id": selected}).encode() if selected else b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            payload = json.loads(r.read())
    except HTTPError as exc:
        from tokenpak.status.snapshot import is_busy

        with exc:
            busy = is_busy(exc)
        return None, "proxy is busy, try again later" if busy else "proxy not reachable"
    except Exception:
        return None, "proxy not reachable"
    if not isinstance(payload, dict):
        return None, "proxy returned a non-object payload"
    try:
        from tokenpak.core.contracts.session_economics import SessionEconomics

        result = SessionEconomics.from_dict(payload)
        if selected and result.session.id != selected:
            return None, "session mismatch"
        return result, ""
    except Exception as exc:
        return None, f"payload failed contract validation: {exc}"


def _print_forecast_line(proxy: str, session_id: str = "") -> None:
    import shutil

    from tokenpak.status.display import render
    from tokenpak.status.snapshot import StatusSnapshot

    economics, reason = _fetch_session_economics(proxy)
    selected = (economics.session.id if economics else session_id) or ""
    snapshot = StatusSnapshot(selected, time.time(), economics=economics, reason=reason)
    print(render(snapshot, shutil.get_terminal_size((80, 24)).columns))


def _print_session_economics_line(proxy_base: str) -> None:
    """Default one-line surface (gated by the config toggle)."""
    if not _session_economics_enabled():
        return
    economics, reason = _fetch_session_economics(proxy_base)
    print()
    if economics is None:
        print(f"  📟 session economics: unavailable ({reason})")
        return
    from tokenpak.core.contracts.session_economics_renderer import render_line

    print(f"  📟 {render_line(economics)}")


def _print_session_economics_block(proxy_base: str) -> None:
    """Full block surface (gated by the config toggle)."""
    if not _session_economics_enabled():
        return
    economics, reason = _fetch_session_economics(proxy_base)
    print()
    if economics is None:
        print("📟  Session economics")
        print(f"    unavailable ({reason})")
        return
    from tokenpak.core.contracts.session_economics_renderer import render_block

    block_lines = render_block(economics).splitlines()
    print(f"📟  {block_lines[0]}")
    for line in block_lines[1:]:
        print(f"  {line}")


def _session_economics_json(proxy_base: str) -> Dict[str, Any]:
    """Machine-readable form: the canonical contract dict, or honest absence.

    Always produced — the config toggle suppresses only default human
    display, never an explicit ``--json`` read.
    """
    economics, reason = _fetch_session_economics(proxy_base)
    if economics is None:
        return {"unavailable": True, "reason": reason}
    return economics.to_dict()


def _get_db_path() -> str:
    """Resolve the monitor DB path via the canonical resolver.

    D5 (feed normalization): delegate to ``tokenpak._paths.monitor_db()`` so
    ``status``, ``_cli_core``, ``doctor``, and the proxy writer all resolve the
    SAME DB through one candidate chain
    (``$TOKENPAK_DB`` -> ``~/.tpk`` -> ``~/.tokenpak`` -> ``~/tokenpak``).
    The previous hand-rolled list omitted ``~/.tpk`` (the canonical TPK home),
    so the dashboard could read a different DB than the proxy writes once
    ``~/.tpk/monitor.db`` exists — the latent split-brain this fixes.
    Falls back to the legacy default only if no valid DB is found.
    """
    try:
        from tokenpak import _paths

        resolved = _paths.monitor_db(mode="read")
        if resolved is not None:
            return str(resolved)
    except Exception:
        pass
    return DB_DEFAULT


def _refused_requests(
    conn: sqlite3.Connection, where: str = "", params: Sequence[object] = ()
) -> int:
    """How many requests a report of usage leaves out, for the same ``WHERE`` clause."""
    query = f"SELECT COUNT(*) FROM requests {where or 'WHERE 1'} AND NOT {answered_only(conn)}"
    return int(conn.execute(query, params).fetchone()[0])


def _connect_db(db_path: Optional[str] = None) -> Optional[sqlite3.Connection]:
    """Open monitor.db. Returns None if not found."""
    path = db_path or _get_db_path()
    if not Path(path).exists():
        return None
    from tokenpak.telemetry._sqlite_uri import connect_readonly

    conn = connect_readonly(path)
    conn.row_factory = sqlite3.Row
    return conn


def _recent_times(db_path: Optional[str]) -> list[tuple[str, str]]:
    """The averages of the last hour: the proxy's own time, and the whole request."""
    labels = {"proxy_overhead_ms": "Proxy overhead", "latency_ms": "Request time"}
    result = []
    for column, label in labels.items():
        text = "n/a"
        try:
            conn = _connect_db(db_path)
            if conn is not None:
                with closing(conn):
                    recent, params = requests_since(3600)
                    valid = f"typeof({column}) IN ('integer', 'real') AND {column} >= 0"
                    (average,) = conn.execute(
                        f"SELECT AVG({column}) FROM requests "
                        f"WHERE {valid} AND {recent} AND {answered_only(conn)}",
                        params,
                    ).fetchone()
                if average is not None:
                    text = f"{average:.0f}ms (last hour)"
        except sqlite3.Error:
            pass  # A ledger of an older version has no time of the proxy.
        result.append((label, text))
    return result


# ---------------------------------------------------------------------------
# Version helper
# ---------------------------------------------------------------------------


def _get_version() -> str:
    """Get tokenpak version string."""
    try:
        import tokenpak

        ver = getattr(tokenpak, "__version__", None)
        if isinstance(ver, str) and ver:
            return "v" + ver
    except Exception:
        pass
    try:
        import importlib.metadata

        return "v" + importlib.metadata.version("tokenpak")
    except Exception:
        pass
    return "v1.0.x"


# ---------------------------------------------------------------------------
# Fleet savings calculation (inline — no shared savings helper available yet)
# ---------------------------------------------------------------------------


def _calculate_fleet_savings(
    db_path: Optional[str] = None,
    period: Optional[str] = "24h",
) -> Dict[str, Any]:
    """What each model cost in the ledger, and what TokenPak saved.

    Each request has its own price, from the counts of the provider, as in
    ``tokenpak cache-audit``. TokenPak gets credit only for compression and for the
    cache reads of markers that it placed.

    Args:
        db_path: Path to monitor.db (auto-detected if None)
        period: '1h', '24h', '7d', '30d', or None for all-time

    Returns:
        Dict with keys: models (list), totals (dict), period (str)
    """
    from tokenpak.telemetry.pricing_rates import _ledger_costs

    conn = _connect_db(db_path)
    if conn is None:
        return {"error": "db_not_found", "db_path": db_path or _get_db_path()}

    # Build time filter
    period_hours = {"1h": 1, "24h": 24, "7d": 7 * 24, "30d": 30 * 24}
    where_clause = ""
    params: list[str] = []
    hours = None
    if period and period in period_hours:
        hours = period_hours[period]
    elif period and period.endswith("h_custom"):
        # Custom hour filter from --days/--hours flags
        hours = int(period.replace("h_custom", ""))
    if hours is not None:
        condition, params = requests_since(hours * 3600)
        where_clause = f"WHERE {condition}"

    with closing(conn):
        try:
            (costs,) = _ledger_costs(conn, [hours])
        except Exception as e:
            return {"error": str(e)}

        # Also get total row count
        try:
            total_rows = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
            refused = _refused_requests(conn, where_clause, params)
        except Exception:
            total_rows = refused = 0

    if not costs:
        return {
            "error": "no_data",
            "refused_requests": refused,
            "period": period,
            "db_path": db_path or _get_db_path(),
        }

    models: List[Dict[str, Any]] = []
    total_without = 0.0
    total_with = 0.0
    total_cache_savings = 0.0
    total_compression_savings = 0.0
    total_requests = 0

    total_claude_code_savings = 0.0

    for model_name, row in sorted(costs.items(), key=lambda item: -item[1].prompt_tokens):
        # Without TokenPak: the removed tokens at the price of the input, and the
        # reads of its own cache markers too. Other cache reads happen anyway.
        with_cost = row.cost
        cache_saving = row.own_saved
        compression_saving = row.removed_cost
        without_cost = with_cost + cache_saving + compression_saving
        saved = without_cost - with_cost
        pct = (saved / without_cost * 100) if without_cost > 0 else 0.0

        # Savings of the cache of the client (observability — not tokenpak's doing)
        claude_code_cache_saving = row.saved - row.own_saved

        # Cache hit rate: the part of the prompts that came from a cache
        cache_hit_rate = (row.reads / row.prompt_tokens * 100) if row.prompt_tokens > 0 else 0.0

        models.append(
            {
                "model": str(model_name or "unknown"),
                "requests": row.requests,
                "without_cost": round(without_cost, 2),
                "with_cost": round(with_cost, 2),
                "saved": round(saved, 2),
                "savings_pct": round(pct, 1),
                "cache_hit_rate": round(cache_hit_rate, 1),
                "cache_savings": round(cache_saving, 2),
                "compression_savings": round(compression_saving, 2),
                "claude_code_cache_savings": round(claude_code_cache_saving, 2),
                # The whole prompts, with the cached part.
                "input_tokens": row.prompt_tokens,
                "output_tokens": row.output_tokens,
                "cache_read_tokens": row.reads,
                "proxy_managed_cache_read": row.own_reads,
                "client_managed_cache_read": row.reads - row.own_reads,
                # Two parts of the count above.
                "provider_auto_cache_read": row.provider_reads,
                "unknown_cache_read": (
                    row.reads - row.own_reads - row.client_reads - row.provider_reads
                ),
                "compressed_tokens": row.removed_tokens,
            }
        )

        total_without += without_cost
        total_with += with_cost
        total_cache_savings += cache_saving
        total_compression_savings += compression_saving
        total_claude_code_savings += claude_code_cache_saving
        total_requests += row.requests

    total_saved = total_without - total_with
    total_pct = (total_saved / total_without * 100) if total_without > 0 else 0.0

    # Smart routing savings = total_saved - cache - compression (remainder)
    routing_savings = max(0.0, total_saved - total_cache_savings - total_compression_savings)

    return {
        "period": period,
        "refused_requests": refused,
        "models": models,
        "totals": {
            "requests": total_requests,
            "without_cost": round(total_without, 2),
            "with_cost": round(total_with, 2),
            "saved": round(total_saved, 2),
            "savings_pct": round(total_pct, 1),
            "cache_savings": round(total_cache_savings, 2),
            "compression_savings": round(total_compression_savings, 2),
            "routing_savings": round(routing_savings, 2),
            "claude_code_cache_savings": round(total_claude_code_savings, 2),
        },
        "db_rows": total_rows,
    }


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _fmt_cost(amount: float) -> str:
    """Format dollar amount for display."""
    if amount >= 1000:
        return f"${amount:,.0f}"
    if amount >= 100:
        return f"${amount:,.1f}"
    if amount >= 1:
        return f"${amount:,.2f}"
    return f"${amount:.2f}"


def _fmt_pct(pct: float) -> str:
    """Format percentage with alignment-friendly padding."""
    s = f"{pct:.1f}%"
    return s


def _fmt_uptime(seconds: float) -> str:
    """Format uptime seconds to human string."""
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    minutes = int((seconds % 3600) // 60)
    if days > 0:
        return f"{days}d {hours}h {minutes:02d}m"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m"


#: How many source names to name individually before summarising the rest.
_MAX_SHOWN_SOURCES = 5


def _format_injected_sources(sources: object) -> list[str]:
    """Render the names of what vault injection added, as indented lines.

    A token count discloses that something was added; only the names let a
    reader check *what*. The listing is bounded, and when it truncates it says
    so — a silently shortened list reads as a complete one.

    Returns an empty list when there is nothing to name, so the caller prints
    nothing rather than an empty heading.
    """
    if isinstance(sources, str):
        names = [s.strip() for s in sources.split(",")]
    elif isinstance(sources, (list, tuple)):
        names = [str(s).strip() for s in sources]
    else:
        return []

    names = [n for n in names if n]
    if not names:
        return []

    shown = names[:_MAX_SHOWN_SOURCES]
    lines = [f"       from                 {shown[0]}"]
    lines.extend(f"                            {n}" for n in shown[1:])
    remaining = len(names) - len(shown)
    if remaining > 0:
        lines.append(f"                            (+{remaining} more)")
    return lines


def _fmt_num(n: int) -> str:
    """Compact number: 1234 -> 1.2K, 1234567 -> 1.2M, etc."""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}K"
    if n >= 1_000:
        return f"{n:,}"
    return str(n)


def _shorten_model(name: str) -> str:
    """Shorten model name for table display."""
    # Remove common prefixes for compact display
    return name


# ---------------------------------------------------------------------------
# --since=Nd parser helper
# ---------------------------------------------------------------------------


def _parse_since(since: str) -> int:
    """Parse '--since' value like '7d', '14d', '1d' → integer days."""
    s = since.strip().lower()
    if s.endswith("d"):
        try:
            return max(1, int(s[:-1]))
        except ValueError:
            pass
    try:
        return max(1, int(s))
    except ValueError:
        return 7


# ---------------------------------------------------------------------------
# TPK cache attribution helpers
# ---------------------------------------------------------------------------


def _tip_window_label(days: int = 0, hours: int = 0) -> str:
    """Human-readable window label for status output."""
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    return f"last {' '.join(parts)}" if parts else "all time"


def _window_seconds(days: int = 0, hours: int = 0) -> Optional[int]:
    """Return the requested window in seconds, or None for all time."""
    total_hours = days * 24 + hours
    if total_hours <= 0:
        return None
    return total_hours * 3600


def _empty_tip_attribution(reason: str, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Return an unavailable TPK attribution payload."""
    return {
        "available": False,
        "reason": reason,
        "source": "unavailable",
        "db_path": db_path or _get_db_path(),
        "window": "all time",
        "requests": 0,
        "unknown_cache_tokens": 0,
        "lines": {
            "platform_cache": {"tokens": None, "usd": None, "status": "unavailable"},
            "tokenpak_compression": {"tokens": None, "usd": None, "status": "unavailable"},
            "tokenpak_managed_cache": {"tokens": None, "usd": None, "status": "unavailable"},
            "companion_enrichment": {"tokens": None, "usd": None, "status": "unavailable"},
        },
    }


def _unavailable_line() -> Dict[str, Any]:
    """A line for which no measurement exists.

    Values are ``None``, never ``0`` — a plane we could not read must not be
    indistinguishable from a plane that saved nothing.
    """
    return {"tokens": None, "usd": None, "status": "unavailable"}


def _companion_line(days: int = 0, hours: int = 0) -> Dict[str, Any]:
    """Companion enrichment line, unavailable when no journal exists."""
    observed = _query_companion_enrichment(days=days, hours=hours)
    if observed is None:
        return _unavailable_line()
    return _line(*observed)


def _line(tokens: int, usd: float) -> Dict[str, Any]:
    """Build a display line with honest observed/not-observed state."""
    tokens_i = max(0, int(tokens or 0))
    usd_f = max(0.0, float(usd or 0.0))
    return {
        "tokens": tokens_i,
        "usd": round(usd_f, 6),
        "status": "observed" if tokens_i > 0 or usd_f > 0 else "not_observed",
    }


def _query_rollup_daily_tip_attribution(
    conn: sqlite3.Connection,
    days: int = 0,
    hours: int = 0,
) -> Optional[Dict[str, Any]]:
    """Use an FTA-06-style rollup_daily table when it exposes TPK lanes.

    The table shape is intentionally detected at runtime because FTA rollup
    migrations may add fields over time. If the expected attribution columns are
    absent, callers fall back to raw monitor.db + companion journal aggregation.
    """
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='rollup_daily'"
    ).fetchone()
    if not table:
        return None

    cols = {r[1] for r in conn.execute("PRAGMA table_info(rollup_daily)").fetchall()}
    lane_cols = {
        "platform_cache": ("platform_cache_tokens", "platform_cache_savings_usd"),
        "tokenpak_compression": ("tokenpak_compression_tokens", "tokenpak_compression_savings_usd"),
        "tokenpak_managed_cache": (
            "tokenpak_managed_cache_tokens",
            "tokenpak_managed_cache_savings_usd",
        ),
        "companion_enrichment": ("companion_enrichment_tokens", "companion_enrichment_savings_usd"),
    }
    if not any(t in cols or u in cols for t, u in lane_cols.values()):
        return None

    date_col = "date" if "date" in cols else "day" if "day" in cols else None
    where = ""
    params: list[str] = []
    if date_col and _window_seconds(days, hours) is not None:
        total_hours = max(1, (days * 24) + hours)
        # Rollup days are local calendar days, like the rows they summarize.
        # SQLite returns NULL for a start before its calendar: select all days.
        where = f"WHERE {date_col} >= COALESCE(date('now', ?, 'localtime'), '')"
        params = [f"-{total_hours} hours"]

    select_parts = [f"{sum_sql('requests')}" if "requests" in cols else "0"]
    for tokens_col, usd_col in lane_cols.values():
        select_parts.append(sum_sql(tokens_col) if tokens_col in cols else "0")
        select_parts.append(sum_sql(usd_col, "0.0") if usd_col in cols else "0.0")

    row = conn.execute(
        f"SELECT {', '.join(select_parts)} FROM rollup_daily {where}",
        params,
    ).fetchone()
    if row is None:
        return None

    values = list(row)
    requests = int(values.pop(0) or 0)
    lines: Dict[str, Any] = {}
    for lane in lane_cols:
        tokens = int(values.pop(0) or 0)
        usd = float(values.pop(0) or 0.0)
        lines[lane] = _line(tokens, usd)

    return {
        "available": True,
        "source": "rollup_daily",
        "window": _tip_window_label(days, hours),
        "requests": requests,
        "unknown_cache_tokens": 0,
        "lines": lines,
    }


def _query_companion_enrichment(days: int = 0, hours: int = 0) -> Optional[tuple[int, float]]:
    """Aggregate companion-side prompt savings from the local journal.

    Returns ``None`` when no journal exists in any home — that is *no data*,
    not a measured zero, and the caller must render it as unavailable rather
    than as "$0.00 saved". The path is resolved rather than hardcoded: this
    read was pinned to ``~/.tokenpak/companion/journal.db``, so an install
    using ``TOKENPAK_HOME`` or the canonical home reported zero prompt-side
    savings no matter how much the companion had actually saved.
    """
    from tokenpak._paths import companion_file

    journal_path = companion_file("journal.db")
    if journal_path is None:
        return None

    seconds = _window_seconds(days, hours)
    where = "WHERE entry_type = 'companion_savings'"
    params: list[Any] = []
    if seconds is not None:
        where += " AND timestamp >= ?"
        params.append(time.time() - seconds)

    tokens = 0
    usd = 0.0
    from tokenpak.telemetry._sqlite_uri import connect_readonly

    conn = connect_readonly(journal_path)
    try:
        for (metadata_json,) in conn.execute(
            f"SELECT metadata_json FROM entries {where}",
            params,
        ).fetchall():
            try:
                meta = json.loads(metadata_json or "{}")
                tokens += max(0, int(meta.get("tokens_avoided", 0) or 0))
                usd += max(0.0, float(meta.get("cost_avoided_usd", 0.0) or 0.0))
            except Exception:
                continue
    except sqlite3.Error:
        # The journal exists but could not be read — unreadable is not zero.
        return None
    finally:
        conn.close()
    return tokens, usd


def _query_tip_cache_attribution(
    db_path: Optional[str] = None,
    days: int = 0,
    hours: int = 0,
) -> Dict[str, Any]:
    """Aggregate four distinct TPK/status savings lanes.

    Lanes:
    - platform_cache: observed provider/client cache, not TokenPak credit
    - tokenpak_compression: TokenPak-compressed tokens avoided
    - tokenpak_managed_cache: cache reads where TokenPak placed cache markers
    - companion_enrichment: prompt-side companion savings before the wire
    """
    conn = _connect_db(db_path)
    if conn is None:
        result = _empty_tip_attribution("monitor_db_not_found", db_path)
        result["window"] = _tip_window_label(days, hours)
        comp_line = _companion_line(days=days, hours=hours)
        result["lines"]["companion_enrichment"] = comp_line
        if comp_line["tokens"] or comp_line["usd"]:
            result["available"] = True
            result["source"] = "companion_journal"
        return result

    try:
        rollup = _query_rollup_daily_tip_attribution(conn, days=days, hours=hours)
        if rollup is not None:
            comp_line = _companion_line(days=days, hours=hours)
            # The companion journal is local-entrypoint state; prefer explicit
            # journal rows when present so rollup gaps don't hide prompt-side value.
            if comp_line["tokens"] or comp_line["usd"]:
                rollup["lines"]["companion_enrichment"] = comp_line
            conn.close()
            return rollup

        if "requests" not in {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }:
            conn.close()
            return _empty_tip_attribution("requests_table_missing", db_path)

        from tokenpak.telemetry.pricing_rates import _ledger_costs

        (costs,) = _ledger_costs(conn, [max(0, days * 24 + hours) or None])
    except Exception as exc:
        conn.close()
        result = _empty_tip_attribution(str(exc), db_path)
        result["window"] = _tip_window_label(days, hours)
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass

    def total(name: str) -> Any:
        return sum(getattr(model, name) for model in costs.values())

    companion_line = _companion_line(days=days, hours=hours)
    platform_reads = total("client_reads") + total("provider_reads")

    return {
        "available": True,
        "source": "monitor_db+companion_journal",
        "window": _tip_window_label(days, hours),
        "requests": total("requests"),
        "unknown_cache_tokens": total("reads") - total("own_reads") - platform_reads,
        "lines": {
            "platform_cache": _line(
                platform_reads, total("client_saved") + total("provider_saved")
            ),
            "tokenpak_compression": _line(total("removed_tokens"), total("removed_cost")),
            "tokenpak_managed_cache": _line(total("own_reads"), total("own_saved")),
            "companion_enrichment": companion_line,
        },
    }


def _fmt_tip_line(label: str, line: Dict[str, Any], note: str) -> str:
    """Format one TPK attribution line."""
    status = line.get("status", "unavailable")
    if status == "unavailable":
        value = "unavailable"
        tokens = "not observed"
    elif status == "not_observed":
        value = "not observed"
        tokens = "0 tokens"
    else:
        value = _fmt_cost(float(line.get("usd") or 0.0))
        tokens = f"{_fmt_num(int(line.get('tokens') or 0))} tokens"
    return f"     {label:<24} {value:>12}   {tokens:<16} {note}"


def _print_tip_cache_attribution(
    attribution: Dict[str, Any],
    compact: bool = False,
) -> None:
    """Render the four-lane TPK cache attribution panel."""
    title = "TPK cache attribution" if compact else "TPK cache / savings attribution"
    if compact:
        print(f"\n  TOKENPAK {_get_version()}  |  {title}")
        print(SEP)
    print()
    print(f"  🔎 {title} ({attribution.get('window', 'all time')})")

    lines = attribution.get("lines", {})
    print(
        _fmt_tip_line(
            "Platform cache",
            lines.get("platform_cache", {}),
            "provider/client cache; observed, not TokenPak credit",
        )
    )
    print(
        _fmt_tip_line(
            "TokenPak compression",
            lines.get("tokenpak_compression", {}),
            "compressed tokens avoided before provider",
        )
    )
    print(
        _fmt_tip_line(
            "TokenPak managed-cache",
            lines.get("tokenpak_managed_cache", {}),
            "cache hits from TokenPak-owned markers",
        )
    )
    print(
        _fmt_tip_line(
            "Companion enrichment",
            lines.get("companion_enrichment", {}),
            "prompt-side capsule/vault context avoided",
        )
    )

    unknown = int(attribution.get("unknown_cache_tokens", 0) or 0)
    if unknown > 0:
        print(
            f"     Unattributed cache       {'not claimed':>12}   "
            f"{_fmt_num(unknown)} tokens     cache_origin=unknown"
        )
    source = attribution.get("source", "unavailable")
    requests = int(attribution.get("requests", 0) or 0)
    reason = attribution.get("reason")
    print(f"     Source                  {source:>12}   {requests:,} requests")
    if reason and source == "unavailable":
        print(f"     Status                  {'unavailable':>12}   {reason}")


# ---------------------------------------------------------------------------
# Savings-first default output (v3 layout)
# ---------------------------------------------------------------------------


def _all_refused(refused: int) -> str:
    return f"The provider refused all {refused:,} requests, so there is no usage to show."


def _print_runtime_and_routing(
    proxy_base: str,
    *,
    uptime_s: float,
    errors: int,
    requests: int,
) -> None:
    """Print the runtime and routing frame that every status view leads with.

    Status leads with whether TokenPak is working, not with what it saved.
    A savings-first layout answered a question the reader has not asked yet:
    before "how much did this save me" comes "is it running, is my client
    actually routed through it, and is it operating on my context". A dollar
    figure at the top of a report about a proxy that is not running — or is
    running with nothing routed to it — reads as a claim about a system that
    is not doing anything.

    The lifecycle observation is the same one setup, start, stop, restart and
    doctor use, so these commands cannot disagree about what is running.
    """
    from tokenpak.core.runtime import lifecycle as _lifecycle

    port = _proxy_port(proxy_base)
    snap = _lifecycle.snapshot(port)

    def row(label: str, value: object, note: str = "") -> None:
        line = f"     {label:<16}{str(value):>12}"
        print(f"{line}   {note}" if note else line)

    print()
    print("  🚦 Runtime")
    _pending_row = None
    try:
        from tokenpak.core.runtime import update_pending as _up

        _live = (snap.health_payload or {}).get("version") if snap.health_ok else None
        _found = _up.detect(probe=False, running=_live) if _live else _up.detect(probe=False)
        if _found.pending:
            _pending_row = _found
    except Exception:
        _pending_row = None
    if snap.running:
        pid_note = f"PID {snap.pid}" if snap.pid else "PID unknown"
        row("Proxy", "running", f"port {port}, {pid_note}")
        if snap.owned is False:
            row("Ownership", "mismatch", "/health reports a different PID")
    elif snap.health_ok:
        row("Proxy", "foreign", f"answering on {port}, not started by this install")
    elif snap.foreign_listener:
        row("Proxy", "port taken", f"{port} is in use by another process")
    elif snap.pid_alive:
        row("Proxy", "unresponsive", f"PID {snap.pid} is alive but not answering")
    else:
        row("Proxy", "not running", f"nothing listening on {port}")
    # "found" meant "a file is at that path", which reported a config with a
    # YAML syntax error as healthy — the one state where the user most needs
    # to be told something is wrong.
    _cfg_error = None
    try:
        from tokenpak.core.config_loader import config_load_error, load_config

        load_config()
        _cfg_error = config_load_error()
    except Exception:
        _cfg_error = None

    if _cfg_error is not None:
        row("Config", "unreadable", f"{_cfg_error[0]} — not valid YAML")
    else:
        row(
            "Config",
            "found" if snap.configured else "not found",
            snap.config_path or "run `tokenpak setup`",
        )
        if snap.configured:
            try:
                from tokenpak.proxy import _sdk_transforms as _sdk_tr

                _sdk_notice = _sdk_tr.legacy_profile_notice()
                if _sdk_notice:
                    row("SDK fidelity", "legacy", _sdk_notice)
            except Exception:
                pass
    if uptime_s > 0:
        row("Uptime", _fmt_uptime(uptime_s))
    if errors > 0:
        row("Errors", errors, "run `tokenpak doctor`")
    if _pending_row is not None:
        row("Update", "pending", f"{_pending_row.summary()}; `tokenpak update apply`")

    print()
    print("  🔀 Routing")
    if snap.routed:
        row("Client routed", "yes", f"base URL → http://127.0.0.1:{port}")
        if os.environ.get("OPENAI_BASE_URL"):
            print("       Codex CLI 0.119.0 and later ignore OPENAI_BASE_URL.")
            print("       Start Codex with `tokenpak codex`.")
    else:
        row("Client routed", "no", "nothing is sending traffic here")
        print("       Run `tokenpak integrate` for client-specific instructions.")
    if requests == 0:
        row("Requests seen", 0, "no traffic observed yet")


def run(
    proxy_base: str = PROXY_DEFAULT,
    raw: bool = False,
    minimal: bool = False,
    full: bool = False,
    by_source: bool = False,
    by_provider: bool = False,
    tip_cache: bool = False,
    as_json: bool = False,
    no_meme: bool = False,
    db_path: Optional[str] = None,
    days: int = 0,
    hours: int = 0,
    fleet: bool = False,
    since: Optional[str] = None,
) -> None:
    """Print savings-first status to stdout.

    Flags:
      --full         Expanded default view with all sections
      --by-source    Breakdown by request source (Claude Code, Codex, API, etc.)
      --by-provider  Breakdown by provider (Anthropic, OpenAI, etc.)
      --tpk-cache    Compact TPK cache attribution surface
      --minimal      One-line summary
      --json         Machine-readable JSON dump
      --days N       Filter to last N days
      --hours N      Filter to last N hours (combinable with --days)
      --fleet        Fleet rollup view (reads rollup_daily table)
      --since Nd     With --fleet: window in days (e.g. '7d')
    """
    if fleet:
        from tokenpak.cli._impl import run_fleet

        since_days = _parse_since(since) if since else (days if days > 0 else 7)
        return run_fleet(since_days=since_days, as_json=as_json, db_path=db_path)
    if as_json:
        return _run_json(proxy_base=proxy_base, db_path=db_path, days=days, hours=hours)
    if minimal:
        return _run_minimal(proxy_base=proxy_base, db_path=db_path, no_meme=no_meme)
    if by_source:
        return _run_by_source(proxy_base=proxy_base, db_path=db_path)
    if by_provider:
        return _run_by_provider(proxy_base=proxy_base, db_path=db_path)
    if tip_cache:
        attribution = _query_tip_cache_attribution(db_path=db_path, days=days, hours=hours)
        return _print_tip_cache_attribution(attribution, compact=True)

    # --- Fetch live proxy data (primary source for current session) ---
    health = _fetch(f"{proxy_base}/health")
    stats = _fetch(f"{proxy_base}/stats")
    cache = _fetch(f"{proxy_base}/cache-stats")
    proxy_up = health is not None
    session = stats.get("session", {}) if stats else {}

    # --- Fetch DB data (historical, with optional time filter) ---
    total_hours = days * 24 + hours
    if total_hours > 0:
        db_period = f"{total_hours}h_custom"
    else:
        db_period = None  # all time
    savings_all = _calculate_fleet_savings(db_path=db_path, period=db_period)

    version = _get_version()

    # --- Derive metrics from live proxy when available ---
    if proxy_up and session:
        refused = session.get("refused_requests", 0)
        total_reqs = session.get("requests", 0) - refused
        input_tok = session.get("input_tokens", 0)
        sent_tok = session.get("sent_input_tokens", 0)
        output_tok = session.get("output_tokens", 0)
        cache_read_tok = session.get("cache_read_tokens", 0)
        saved_tok = session.get("saved_tokens", 0)
        cost = session.get("cost", 0.0)
        errors = session.get("errors", 0)
        injected_tok = session.get("injected_tokens", 0)
        injection_hits = session.get("injection_hits", 0)
        injected_sources = session.get("injected_source_names", []) or []
        start_time = session.get("start_time", time.time())
        uptime_s = time.time() - start_time
        if session.get("prompt_tokens"):
            # With the cached part, and by the count of the provider if it sent one.
            sent_tok = handled_tok = session["prompt_tokens"]
        else:
            handled_tok = sent_tok + cache_read_tok
        source_label = "this session"
    else:
        # Fall back to DB
        if savings_all.get("error"):
            # No traffic has been recorded. Report runtime and routing anyway —
            # that is precisely the state where a reader most needs to know
            # whether the proxy is up and whether anything is pointed at it.
            # The old output printed a bare error and told the user to run
            # `tokenpak serve`, which is the foreground server, not the setup
            # path, and said nothing about why there was no data.
            print(f"\n  TOKENPAK {version}")
            print(SEP)
            refused = savings_all.get("refused_requests", 0)
            _print_runtime_and_routing(proxy_base, uptime_s=0.0, errors=0, requests=refused)
            _print_session_economics_line(proxy_base)
            print()
            if savings_all.get("error") == "db_not_found":
                print("  📊 Measured savings")
                print("     No measurements yet — no request database exists.")
                print("     Savings are reported after traffic flows, never estimated.")
                print()
                print("     Next: `tokenpak setup` if you have not configured TokenPak,")
                print("           then point a client at it and run this again.")
            elif refused:
                print("  📊 Measured savings")
                print(f"     {_all_refused(refused)}")
            else:
                print("  📊 Measured savings")
                print(f"     unavailable — {savings_all['error']}")
            print()
            _print_free_tier_upgrade_hint()
            return
        t = savings_all["totals"]
        refused = savings_all.get("refused_requests", 0)
        total_reqs = t["requests"]
        input_tok = sum(m["input_tokens"] for m in savings_all["models"])
        sent_tok = input_tok  # can't distinguish from DB without route
        saved_tok = sum(m["compressed_tokens"] for m in savings_all["models"])
        output_tok = sum(m["output_tokens"] for m in savings_all["models"])
        cache_read_tok = sum(m["cache_read_tokens"] for m in savings_all["models"])
        handled_tok = input_tok  # the cached part is in it
        cost = t["with_cost"]
        errors = 0
        injected_tok = 0
        injection_hits = 0
        injected_sources = []
        uptime_s = 0
        if total_hours > 0:
            parts = []
            if days > 0:
                parts.append(f"{days}d")
            if hours > 0:
                parts.append(f"{hours}h")
            source_label = f"last {' '.join(parts)}"
        else:
            source_label = "all time"

    # --- Split cache reads by origin ---
    # Prefer the live counters when the proxy is up. An older proxy has three origins.
    origin = None
    if stats:
        origin = stats.get("cache_read_by_origin_detail") or stats.get("cache_read_by_origin")
    if not isinstance(origin, dict):
        rows = savings_all.get("models", [])
        origin = {
            "proxy": sum(m["proxy_managed_cache_read"] for m in rows),
            "provider_auto": sum(m.get("provider_auto_cache_read", 0) for m in rows),
            "unknown": sum(m.get("unknown_cache_read", 0) for m in rows),
        }
        origin["client"] = max(0, cache_read_tok - sum(origin.values()))
    cache_proxy_tok, cache_client_tok, cache_provider_tok, cache_unknown_tok = (
        int(origin.get(name, 0) or 0) for name in ("proxy", "client", "provider_auto", "unknown")
    )

    # --- Compute wire-side (proxy) attribution ---
    # Tokenpak only claims credit for:
    #   - tokens it compressed away (saved_tok)
    #   - cache reads it actually caused (proxy-owned markers)
    tp_compression_usd = 0.0
    proxy_cache_usd = 0.0
    if not (proxy_up and session):
        # The ledger has a price for each request.
        tp_compression_usd = savings_all["totals"]["compression_savings"]
        proxy_cache_usd = savings_all["totals"]["cache_savings"]
    elif "proxy_cache_saved" in session:
        tp_compression_usd = session["cost_saved"]
        proxy_cache_usd = session["proxy_cache_saved"]
    elif total_reqs > 0:  # An older proxy.
        avg_input_rate = (cost / (handled_tok / 1_000_000)) if handled_tok > 0 else 3.0
        avg_input_rate = min(avg_input_rate, 20.0)
        tp_compression_usd = (saved_tok / 1_000_000) * avg_input_rate
        proxy_cache_usd = (cache_proxy_tok / 1_000_000) * avg_input_rate * 0.9

    # TokenPak compression %: tokens avoided out of what would have been sent
    raw_input = sent_tok + saved_tok
    tp_compression_pct = (saved_tok / raw_input * 100) if raw_input > 0 else 0.0

    # Cache %: cache_read out of total input handled by provider (observability)
    provider_cache_pct = (cache_read_tok / handled_tok * 100) if handled_tok > 0 else 0.0

    # --- Companion (prompt-side) savings ---
    # Tokens avoided before the wire via prune_context / load_pak / etc.
    # Lives in the companion's journal.db — separate plane from the proxy.
    companion_tokens_avoided = 0
    companion_usd = 0.0
    try:
        from tokenpak._paths import companion_file

        _companion_db = companion_file("journal.db")
        if _companion_db is not None and session.get("start_time"):
            _since = float(session["start_time"])
            from tokenpak.telemetry._sqlite_uri import connect_readonly

            _c = connect_readonly(_companion_db)
            try:
                _rows = _c.execute(
                    "SELECT metadata_json FROM entries "
                    "WHERE entry_type = 'companion_savings' AND timestamp >= ?",
                    (_since,),
                ).fetchall()
            finally:
                _c.close()
            for (_meta,) in _rows:
                try:
                    _m = json.loads(_meta or "{}")
                    companion_tokens_avoided += int(_m.get("tokens_avoided", 0) or 0)
                    companion_usd += float(_m.get("cost_avoided_usd", 0.0) or 0.0)
                except Exception:
                    continue
    except Exception:
        pass

    # --- TokenPak cache attribution ---
    # tokenpak actively manages cache behavior via:
    # - apply_stable_cache_control: places cache_control breakpoints at system
    #   prompt, tools, conversation midpoint, second-to-last assistant
    # - classify_system_blocks: separates stable vs volatile content, placing
    #   breakpoints before volatile blocks so stable prefix stays cached
    # Pull tokenpak-specific cache stats from the live proxy's /cache-stats
    tp_cache_hit_rate: float | None = None
    tp_cache_hits = 0
    tp_cache_misses = 0
    if cache:
        tp_cache_hits = cache.get("cache_hits", 0)
        tp_cache_misses = cache.get("cache_misses", 0)
        tp_total = tp_cache_hits + tp_cache_misses
        tp_cache_hit_rate = (tp_cache_hits / tp_total * 100) if tp_total > 0 else None

    # =====================================================================
    # RENDER
    # =====================================================================

    print(f"\n  TOKENPAK {version}")
    print(SEP)

    _print_runtime_and_routing(
        proxy_base, uptime_s=uptime_s, errors=errors, requests=total_reqs + refused
    )
    _print_session_economics_line(proxy_base)

    # --- 3. VALUE CREATED (measured) ---
    # Split honestly: prompt-side (companion, pre-wire) vs wire-side (proxy).
    # Wire-side credits only proxy-caused savings — cache hits placed by the
    # upstream client (byte-preserved passthrough) are shown under Cache as
    # observability, not here.
    wire_side_usd = tp_compression_usd + proxy_cache_usd
    tp_total_usd = companion_usd + wire_side_usd
    print()
    print(f"  💰 Measured savings ({source_label})")
    if total_reqs == 0 and companion_tokens_avoided == 0:
        # No requests were observed, so nothing was measured. Printing $0.00
        # here would be indistinguishable from "measured, and it saved you
        # nothing" — a claim about a system that has not run yet.
        if not refused:
            print("     No measurements yet — no requests have been observed.")
            print("     Figures appear here once traffic flows through the proxy.")
            _print_free_tier_upgrade_hint()
            if not no_meme:
                print(f"\n  {random.choice(MEME_LINES)}\n")
            return
        # The history below can still have usage, for example after a restart.
        print(f"     {_all_refused(refused)}")
    else:
        print(f"     Total saved                {_fmt_cost(tp_total_usd):>10}")
        print(
            f"       Prompt-side (companion)  {_fmt_cost(companion_usd):>10}   {_fmt_num(companion_tokens_avoided)} tokens avoided pre-send"
        )
        print(
            f"       Wire-side (proxy)        {_fmt_cost(wire_side_usd):>10}   compression + proxy-managed cache"
        )
        if saved_tok > 0:
            print(
                f"         Compression          {_fmt_cost(tp_compression_usd):>10}   {tp_compression_pct:4.1f}% token reduction"
            )
        if cache_proxy_tok > 0:
            print(
                f"         Proxy cache          {_fmt_cost(proxy_cache_usd):>10}   {_fmt_num(cache_proxy_tok)} tokens"
            )
        if injected_tok > 0:
            print(
                f"     Vault injected         {_fmt_num(injected_tok):>10}   across {injection_hits} requests"
            )
            # Name the sources. A token count alone says something was added but not
            # what — and "you can check what was added" is the claim this line has to
            # carry. The names are what make the injection auditable rather than
            # merely disclosed.
            for line in _format_injected_sources(injected_sources):
                print(line)

    tip_attribution = _query_tip_cache_attribution(db_path=db_path, days=days, hours=hours)
    _print_tip_cache_attribution(tip_attribution, compact=False)

    # --- 2. TRAFFIC ---
    print()
    print("  📡 Traffic")
    print(f"     Requests             {total_reqs:>10,}")
    if refused:
        print(f"     Refused by provider  {refused:>10,}   not counted as usage")
    print(f"     Input tokens         {_fmt_num(sent_tok):>10}   sent to provider")
    print(f"     Output tokens        {_fmt_num(output_tok):>10}")
    print(f"     Cost                 {_fmt_cost(cost):>10}")

    # --- 3. CACHE (observed) ---
    # Cache reads happen regardless of tokenpak — they're shown here as
    # observability. Attribution (who placed the cache_control markers) is
    # displayed below so you can see which hits tokenpak actually caused.
    print()
    print("  🔄 Cache activity (observed)")
    print(
        f"     Token cache rate     {provider_cache_pct:>9.0f}%   {_fmt_num(cache_read_tok)} of {_fmt_num(handled_tok)} input tokens"
    )
    if tp_cache_hit_rate is None:
        print("     Request hit rate           n/a   no cache observations")
    else:
        print(
            f"     Request hit rate     {tp_cache_hit_rate:>9.0f}%   "
            f"{tp_cache_hits:,} of {tp_cache_hits + tp_cache_misses:,} requests"
        )
    if cache_read_tok > 0 or any(origin.values()):
        print(
            f"     Origin               "
            f"  client: {_fmt_num(cache_client_tok)}"
            f"  proxy: {_fmt_num(cache_proxy_tok)}"
            f"  provider: {_fmt_num(cache_provider_tok)}"
            f"  unknown: {_fmt_num(cache_unknown_tok)}"
        )
    if cache:
        miss_reasons = cache.get("miss_reasons", {})
        if miss_reasons:
            top_reason = max(miss_reasons, key=miss_reasons.get)
            top_count = miss_reasons[top_reason]
            print(f"     Top miss reason      {top_count:>10}   {top_reason.replace('_', ' ')}")

    # --- 4. MODELS ---
    if not savings_all.get("error") and savings_all.get("models"):
        model_rows = savings_all["models"]
        show_limit = len(model_rows) if full else 6
        print()
        print("  🤖 Models (all time)")
        print(f"     {'Model':<26} {'Reqs':>6}  {'Input':>8}  {'Cache%':>6}  {'Compressed':>10}")
        print(f"     {'─' * 26} {'─' * 6}  {'─' * 8}  {'─' * 6}  {'─' * 10}")
        for m in model_rows[:show_limit]:
            name = m["model"]
            reqs = m["requests"]
            inp = m["input_tokens"]
            cr = m["cache_read_tokens"]
            comp = m.get("compressed_tokens", 0)
            c_pct = (cr / inp * 100) if inp > 0 else 0.0
            print(
                f"     {name:<26} {reqs:>6}  {_fmt_num(inp):>8}"
                f"  {c_pct:>5.0f}%  {_fmt_num(comp):>10}"
            )
        if not full and len(model_rows) > 6:
            print(f"     ... +{len(model_rows) - 6} more (use --full to see all)")

    # --- 4b. FULL: by-source and by-provider summaries inline ---
    if full:
        _print_breakdown_inline("📱 Sources", "Source", _SOURCE_CASE, db_path)
        _print_breakdown_inline("🏢 Providers", "Provider", _PROVIDER_CASE, db_path)

    # --- PERFORMANCE ---
    print()
    print("  ⚡ Performance")
    for label, value in _recent_times(db_path):
        print(f"     {label:<20} {value:>10}")

    # Runtime state was reported at the top; this line only qualifies the data
    # source, so a reader knows whether they are looking at a live session or
    # at history.
    if not proxy_up:
        print()
        print("  ℹ️  Proxy unreachable — figures above come from the local database.")

    _print_free_tier_upgrade_hint()

    # === MEME LINE ===
    if not no_meme:
        meme = random.choice(MEME_LINES)
        print()
        print(f"  📦 {meme}")

    print()


# ---------------------------------------------------------------------------
# Shared DB queries for breakdowns
# ---------------------------------------------------------------------------

_SOURCE_CASE = """
    CASE
        WHEN session_id LIKE 'gpt-%' OR endpoint LIKE '%openai%' THEN 'Codex / OpenAI'
        WHEN endpoint LIKE '%api.anthropic.com%?beta=true' THEN 'Claude Code'
        WHEN endpoint LIKE '%api.anthropic.com%' AND endpoint NOT LIKE '%?beta=true' THEN 'API Direct'
        WHEN endpoint LIKE '%127.0.0.1%' OR endpoint LIKE '%localhost%' THEN 'Local / Ollama'
        ELSE 'Other'
    END
"""

_PROVIDER_CASE = """
    CASE
        WHEN endpoint LIKE '%api.anthropic.com%' THEN 'Anthropic'
        WHEN endpoint LIKE '%openai%' OR endpoint LIKE '%api.openai.com%' THEN 'OpenAI'
        WHEN endpoint LIKE '%googleapis.com%' THEN 'Google'
        WHEN endpoint LIKE '%127.0.0.1%' OR endpoint LIKE '%localhost%' THEN 'Local'
        ELSE 'Other'
    END
"""


def _query_breakdown(db_path: Optional[str], group: str) -> list[tuple[str, _ModelCost]]:
    """The costs of each group, from the one with the most requests. *group* is SQL."""
    from tokenpak.telemetry.pricing_rates import _ledger_costs

    conn = _connect_db(db_path)
    if conn is None:
        return []
    with closing(conn):
        (costs,) = _ledger_costs(conn, [None], group)
    return sorted(costs.items(), key=lambda item: -item[1].requests)


def _cache_percent(row: _ModelCost) -> float:
    """The part of the prompts that came from a cache."""
    return row.reads / row.prompt_tokens * 100 if row.prompt_tokens > 0 else 0.0


def _print_breakdown_table(title: str, emoji: str, rows: list[tuple[str, _ModelCost]]) -> None:
    """Print a formatted breakdown table."""
    version = _get_version()
    print(f"\n  TOKENPAK {version}  |  {title}")
    print(SEP)
    print()
    print(f"  {emoji} {title}")
    print(
        f"     {'Source':<20} {'Reqs':>7}  {'Input':>8}  {'Cache%':>6}  {'Compressed':>10}  {'Cost':>10}"
    )
    print(f"     {'─' * 20} {'─' * 7}  {'─' * 8}  {'─' * 6}  {'─' * 10}  {'─' * 10}")

    total_reqs = 0
    total_cost = 0.0
    for label, row in rows:
        total_reqs += row.requests
        total_cost += row.cost
        print(
            f"     {label:<20} {row.requests:>7,}  {_fmt_num(row.prompt_tokens):>8}"
            f"  {_cache_percent(row):>5.0f}%  {_fmt_num(row.removed_tokens):>10}"
            f"  {_fmt_cost(row.cost):>10}"
        )

    print(f"     {'─' * 20} {'─' * 7}  {'─' * 8}  {'─' * 6}  {'─' * 10}  {'─' * 10}")
    print(
        f"     {'Total':<20} {total_reqs:>7,}  {'':>8}  {'':>6}  {'':>10}  {_fmt_cost(total_cost):>10}"
    )

    # Show models per source
    print()
    for label, row in rows:
        more = f" +{len(row.models) - 4}" if len(row.models) > 4 else ""
        print(f"     {label:<20} {', '.join(sorted(row.models)[:4])}{more}")
    print()


def _run_breakdown(title: str, emoji: str, group: str, db_path: Optional[str]) -> None:
    try:
        rows = _query_breakdown(db_path, group)
    except Exception as exc:
        print(f"The ledger cannot be read: {exc}")
        return
    if rows:
        _print_breakdown_table(title, emoji, rows)
        return
    refused = _calculate_fleet_savings(db_path, None).get("refused_requests", 0)
    nothing = "No data available. Run requests through the proxy first."
    print(_all_refused(refused) if refused else nothing)


def _run_by_source(
    proxy_base: str = PROXY_DEFAULT,
    db_path: Optional[str] = None,
) -> None:
    """Print breakdown by request source."""
    _run_breakdown("By Source", "📱", _SOURCE_CASE, db_path)


def _run_by_provider(
    proxy_base: str = PROXY_DEFAULT,
    db_path: Optional[str] = None,
) -> None:
    """Print breakdown by provider."""
    _run_breakdown("By Provider", "🏢", _PROVIDER_CASE, db_path)


def _print_breakdown_inline(title: str, name: str, group: str, db_path: Optional[str]) -> None:
    """Print a compact table for --full mode."""
    try:
        rows = _query_breakdown(db_path, group)
    except Exception as exc:
        print(f"\n  {title}: the ledger cannot be read: {exc}")
        return
    if not rows:
        return
    print()
    print(f"  {title} (all time)")
    print(f"     {name:<20} {'Reqs':>7}  {'Cost':>10}  {'Cache%':>6}")
    print(f"     {'─' * 20} {'─' * 7}  {'─' * 10}  {'─' * 6}")
    for label, row in rows:
        print(
            f"     {label:<20} {row.requests:>7,}  {_fmt_cost(row.cost):>10}"
            f"  {_cache_percent(row):>5.0f}%"
        )


# ---------------------------------------------------------------------------
# Minimal output (one-liner for scripts/dashboards)
# ---------------------------------------------------------------------------


def _run_minimal(
    proxy_base: str = PROXY_DEFAULT,
    db_path: Optional[str] = None,
    no_meme: bool = False,
) -> None:
    """Print one-line savings summary. Prefers live proxy data."""
    stats = _fetch(f"{proxy_base}/stats")
    session = stats.get("session", {}) if stats else {}

    if session:
        refused = session.get("refused_requests", 0)
        reqs = session.get("requests", 0) - refused
        saved_tok = session.get("saved_tokens", 0)
        sent = session.get("prompt_tokens") or session.get("sent_input_tokens", 0)
        raw = sent + saved_tok
        pct = (saved_tok / raw * 100) if raw > 0 else 0.0
        # Pull tokenpak cache hit rate from /cache-stats
        cache_data = _fetch(f"{proxy_base}/cache-stats")
        tp_hits = cache_data.get("cache_hits", 0) if cache_data else 0
        tp_misses = cache_data.get("cache_misses", 0) if cache_data else 0
        tp_total = tp_hits + tp_misses
        tp_cache_pct = (tp_hits / tp_total * 100) if tp_total > 0 else 0.0
        line = f"📦 TokenPak: {_fmt_num(saved_tok)} tokens saved ({pct:.0f}%) | {reqs:,} reqs{f', {refused:,} refused' if refused else ''} | {tp_cache_pct:.0f}% cache hit"
    else:
        # Fall back to DB
        savings = _calculate_fleet_savings(db_path=db_path, period="24h")
        if savings.get("error"):
            refused = savings.get("refused_requests", 0)
            nothing = f"no usage, {refused:,} refused" if refused else "no recent data"
            if savings["error"] not in ("no_data", "db_not_found"):
                nothing = f"ledger unreadable: {savings['error']}"
            print(f"📦 TokenPak: proxy unreachable, {nothing}")
            return
        t = savings["totals"]
        line = f"📦 TokenPak: {_fmt_cost(t['saved'])} saved | {t['requests']:,} reqs"

    if not no_meme:
        meme = random.choice(MEME_LINES)
        line += f" — {meme}"

    print(line)


# ---------------------------------------------------------------------------
# JSON output (machine-readable full dump)
# ---------------------------------------------------------------------------


def _run_json(
    proxy_base: str = PROXY_DEFAULT,
    db_path: Optional[str] = None,
    days: int = 0,
    hours: int = 0,
) -> None:
    """Dump all status data as JSON."""
    health = _fetch(f"{proxy_base}/health")
    stats = _fetch(f"{proxy_base}/stats")
    cache = _fetch(f"{proxy_base}/cache-stats")

    savings_24h = _calculate_fleet_savings(db_path=db_path, period="24h")
    savings_1h = _calculate_fleet_savings(db_path=db_path, period="1h")
    savings_all = _calculate_fleet_savings(db_path=db_path, period=None)
    tip_cache = _query_tip_cache_attribution(db_path=db_path, days=days, hours=hours)

    output = {
        "version": _get_version(),
        "proxy": {
            "reachable": health is not None,
            "health": health,
            "stats": stats,
            "cache": cache,
        },
        "savings": {
            "last_24h": savings_24h if not savings_24h.get("error") else None,
            "last_1h": savings_1h if not savings_1h.get("error") else None,
            "all_time": savings_all if not savings_all.get("error") else None,
        },
        "tip_cache": tip_cache,
        "session_economics": _session_economics_json(proxy_base),
        "meme_lines": MEME_LINES,
    }
    print(_json_output.dumps(output, indent=2, default=str))


# ---------------------------------------------------------------------------
# Full/legacy output (backward compat — original run() renamed)
# ---------------------------------------------------------------------------


def _is_health_measurement(value: object) -> bool:
    """Accept nonnegative integers and finite nonnegative floats."""
    if isinstance(value, int):
        return not isinstance(value, bool) and value >= 0
    return isinstance(value, float) and math.isfinite(value) and value >= 0


def _has_full_status_concurrency(snapshot: dict) -> bool:
    """Accept enabled snapshots with positive integer caps and optional counters."""
    if snapshot.get("enabled") is not True:
        return False
    for field in ("effective_cap", "max_parallel_subagents"):
        value = snapshot.get(field)
        if type(value) is not int or value < 1:
            return False
    for field in ("in_flight", "queued", "rejected_queue_full", "rejected_wait_timeout"):
        value = snapshot.get(field, 0)
        if type(value) is not int or value < 0:
            return False
    return isinstance(snapshot.get("degraded_serial", False), bool)


def run_full(
    proxy_base: str = PROXY_DEFAULT,
    raw: bool = False,
    minimal: bool = False,
) -> None:
    """Print legacy proxy status to stdout (original output, backward compat)."""
    SEP_LEGACY = "────────────────────────────────────"

    # --- Fetch health ---
    health = _fetch(f"{proxy_base}/health")
    if health is None:
        print(f"⛔️  TokenPak proxy unreachable at {proxy_base}")
        print("    What happened:  The proxy is not running or crashed.")
        print(f"    Why:            Connection refused on port {proxy_base.split(':')[-1]}.")
        print("    What to do:     Run `tokenpak serve` to start it, or")
        print("                    `tokenpak doctor` to diagnose the issue.")
        sys.exit(1)

    if raw:
        # Fetch everything and dump
        session = _fetch(f"{proxy_base}/stats/session")
        deg = _fetch(f"{proxy_base}/degradation")
        print(
            _json_output.dumps({"health": health, "session": session, "degradation": deg}, indent=2)
        )
        return

    # --- Fetch session stats ---
    session_payload = _fetch(f"{proxy_base}/stats/session")
    session = session_payload if isinstance(session_payload, dict) else None
    deg = _fetch(f"{proxy_base}/degradation") or {}

    # Core fields
    is_degraded_value = health.get("is_degraded")
    is_degraded = is_degraded_value if isinstance(is_degraded_value, bool) else None
    health_status = health.get("status")
    status_known = isinstance(health_status, str) and health_status in {
        "ok",
        "degraded",
        "shutting_down",
    }
    uptime_value = health.get("uptime_seconds")
    if _is_health_measurement(uptime_value):
        uptime_s = int(uptime_value)
        uptime_h = uptime_s // 3600
        uptime_m = (uptime_s % 3600) // 60
        uptime_str = f"{uptime_h}h {uptime_m}m" if uptime_h else f"{uptime_m}m"
    else:
        uptime_str = "unknown"

    def _metric(name: str) -> int | float | None:
        value = session.get(name) if session is not None else None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def _count(value: int | float | None) -> str:
        return f"{int(value):,}" if value is not None else "unknown"

    def _money(value: int | float | None) -> str:
        return f"${float(value):.4f}" if value is not None else "unknown"

    requests = _metric("session_requests")
    if requests is not None:
        requests -= _metric("refused_requests") or 0
    tokens_saved = _metric("tokens_saved")
    tokens_raw = _metric("tokens_raw")
    total_cost = _metric("total_cost")
    cost_saved = _metric("session_total_saved")
    avg_savings = _metric("avg_savings_pct")
    errors = _metric("errors")
    compression_avg = health.get("compression_ratio_avg")

    if minimal:
        if is_degraded is True:
            mark = "⚠️ DEGRADED"
        elif status_known:
            mark = "● Active"
        else:
            mark = "? Health unknown"
        pct = (
            f"{avg_savings:.1f}% saved"
            if avg_savings is not None and tokens_raw is not None and tokens_raw > 0
            else "n/a"
        )
        print(f"{mark} | {_count(requests)} req | {pct}")
        return

    print("\nTOKENPAK  |  Status (Full)")
    print(SEP_LEGACY)

    proxy_label = "✅  Proxy running" if status_known else "⚠️  Proxy health"
    proxy_state = str(health_status) if status_known else "unknown"
    print(f"{proxy_label:<28}port {proxy_base.split(':')[-1]} — {proxy_state}")
    print(f"{'✅  Uptime':<28}{uptime_str}")
    if errors == 0 and status_known:
        print(f"{'✅  Health':<28}OK (0 errors)")
    elif errors is not None:
        print(f"{'⚠️  Health':<28}{_count(errors)} errors")
    else:
        print(f"{'⚠️  Health':<28}error count unknown")

    agent_concurrency = health.get("agent_concurrency")
    if isinstance(agent_concurrency, dict) and _has_full_status_concurrency(agent_concurrency):
        cap = agent_concurrency.get("effective_cap")
        configured = agent_concurrency.get("max_parallel_subagents")
        cap_label = (
            f"{cap}" if cap == configured else f"{cap} (serial — degraded, configured {configured})"
        )
        in_flight = agent_concurrency.get("in_flight", 0)
        queued = agent_concurrency.get("queued", 0)
        busy = agent_concurrency.get("rejected_queue_full", 0) + agent_concurrency.get(
            "rejected_wait_timeout", 0
        )
        try:
            busy_text = str(busy)
        except ValueError:
            # The total can exceed Python's decimal digit limit even if both inputs fit.
            pass
        else:
            icon = "⚠️ " if agent_concurrency.get("degraded_serial") else "✅ "
            print(
                f"{icon + ' Agent concurrency':<28}cap {cap_label} — {in_flight} in flight, "
                f"{queued} queued, {busy_text} busy/refused"
            )
    print()

    # Calculate and display savings summary
    pricing_inputs = (tokens_raw, tokens_saved, _metric("cache_read_tokens"))
    savings_data = (
        _estimate_session_savings(session)
        if session is not None and all(value is not None for value in pricing_inputs)
        else None
    )
    if savings_data is not None:
        print("💰  Session Savings")
        print(f"    Requests:      {_count(requests)}")
        print(f"    Input tokens:  {_count(tokens_raw)}")
        compression = f"{avg_savings:.1f}%" if avg_savings is not None else "unknown"
        print(f"    Tokens saved:  {_count(tokens_saved)} ({compression} compression)")
        cache_read = _metric("cache_read_tokens")
        hit_rate = savings_data.get("cache_hit_rate")
        hit_rate_text = (
            f"{float(hit_rate):.0f}%"
            if isinstance(hit_rate, (int, float)) and not isinstance(hit_rate, bool)
            else "unknown"
        )
        print(f"    Cache reads:   {_count(cache_read)} ({hit_rate_text} hit rate)")
        total_saved = savings_data.get("total_cost_saved")
        total_saved_text = (
            f"${float(total_saved):.2f}"
            if isinstance(total_saved, (int, float)) and not isinstance(total_saved, bool)
            else "unknown"
        )
        print(f"    Est. saved:    {total_saved_text}")
        print()
    else:
        # Fallback without pricing module
        print(f"{'Session Requests:':<28}{_count(requests)}")
        print(f"{'Errors:':<28}{_count(errors)}")
        print(f"{'Tokens (raw):':<28}{_count(tokens_raw)}")
        print(f"{'Tokens (saved):':<28}{_count(tokens_saved)}")
        ratio_suffix = (
            f"  (ratio {compression_avg:.3f})"
            if _is_health_measurement(compression_avg) and compression_avg <= sys.float_info.max
            else ""
        )
        avg_text = f"{avg_savings:.1f}%" if avg_savings is not None else "unknown"
        print(f"{'Avg Compression:':<28}{avg_text}{ratio_suffix}")
        print(f"{'Cost (this session):':<28}{_money(total_cost)}")
        print(f"{'Cost Saved:':<28}{_money(cost_saved)}")
        print()

    # --- Degradation block ---
    if is_degraded is True or deg.get("recent_events"):
        from tokenpak.cli.commands.doctor import _proxy_problems

        print()
        print(SEP_LEGACY)
        # /degradation knows failed functions only, not a refused provider or a lost ledger row.
        for code, message in _proxy_problems(proxy_base) if is_degraded is True else []:
            if code != "function_failed":
                print(f"{'Problem:':<28}{message}")
        if deg.get("status") != "healthy" or deg.get("recent_events"):
            print(f"{'Degradation:':<28}{deg.get('message', '')}")

        comp_fail = deg.get("lifetime_compression_failures", 0)
        fo = deg.get("lifetime_provider_failovers", 0)
        if comp_fail or fo:
            print(f"{'Compression failures:':<28}{comp_fail}")
            print(f"{'Provider failovers:':<28}{fo}")

        recent = deg.get("recent_events", [])
        if recent:
            print()
            print("Recent degradation events:")
            for ev in recent[:5]:
                ts = ev.get("timestamp", "")[:19].replace("T", " ")
                etype = ev.get("event_type", "?")
                detail = ev.get("detail", "")
                recovered = "✅" if ev.get("recovered") else "❌"
                print(f"  {recovered} [{ts}] {etype}: {detail[:70]}")

    _print_session_economics_block(proxy_base)

    print(SEP_LEGACY)
    if is_degraded is True:
        print("ℹ️  Running degraded. Run `tokenpak doctor` for details.")
    else:
        print("ℹ️  Run `tokenpak status` for savings overview.")
    print()


# ---------------------------------------------------------------------------
# Click CLI integration
# ---------------------------------------------------------------------------

if HAS_CLICK:
    import click

    class _StatusCommand(click.Command):
        """Reads the earlier ``--tip-cache`` too. A hidden option would be in the error texts."""

        def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
            words = ["--tpk-cache" if word == "--tip-cache" else word for word in args]
            return super().parse_args(ctx, words)

    @click.command("status", cls=_StatusCommand)
    @click.option(
        "--proxy",
        default=PROXY_DEFAULT,
        envvar="TOKENPAK_PROXY_URL",
        help="Proxy base URL",
    )
    @click.option("--session", "session_id", default="", help="Exact native session ID")
    @click.option("--line", "one_line", is_flag=True, help="Compact session forecast (read-only)")
    @click.option("--full", is_flag=True, help="Show full technical output (legacy format)")
    @click.option("--raw", is_flag=True, help="Dump raw JSON (with --full)")
    @click.option("--minimal", is_flag=True, help="One-line savings summary")
    @click.option(
        "--tpk-cache", "tip_cache", is_flag=True, help="Show compact TPK cache attribution only"
    )
    @click.option("--json", "as_json", is_flag=True, help="Full JSON data dump")
    @click.option("--no-meme", is_flag=True, help="Suppress tagline")
    @click.option("--db", "db_path", default=None, help="Monitor DB path override")
    @click.option(
        "--days", default=0, type=int, help="Filter to last N days (combinable with --hours)"
    )
    @click.option(
        "--hours", default=0, type=int, help="Filter to last N hours (combinable with --days)"
    )
    @click.option(
        "--fleet", "fleet_view", is_flag=True, help="Fleet rollup view — reads rollup_daily"
    )
    @click.option(
        "--since", default=None, help="With --fleet: window in days, e.g. '7d' (default: 7d)"
    )
    def status_cmd(
        proxy: str,
        session_id: str,
        one_line: bool,
        full: bool,
        raw: bool,
        minimal: bool,
        tip_cache: bool,
        as_json: bool,
        no_meme: bool,
        db_path: Optional[str],
        days: int,
        hours: int,
        fleet_view: bool,
        since: Optional[str],
    ) -> None:
        """Show savings report (default) or full technical status.

        Default output leads with dollar savings — the number that matters.
        Use --full for the legacy technical output.
        Use --days and --hours to filter to a specific time window.
        Use --fleet to show the fleet rollup table (reads rollup_daily).

        Examples:

        \\b
          tokenpak status                     # savings-first (all time)
          tokenpak status --days 1            # last 24 hours
          tokenpak status --hours 6           # last 6 hours
          tokenpak status --days 1 --hours 6  # last 30 hours
          tokenpak status --full              # legacy technical output
          tokenpak status --minimal           # one-liner for scripts
          tokenpak status --tpk-cache         # compact TPK attribution
          tokenpak status --json              # machine-readable
          tokenpak status --fleet             # fleet rollup (last 7d)
          tokenpak status --fleet --since 7d  # fleet rollup (last 7d)
          tokenpak status --fleet --json      # fleet rollup as JSON
        """
        token = _SELECTED_SESSION.set(session_id)
        try:
            if one_line:
                if fleet_view or as_json or full or raw or minimal or tip_cache:
                    raise click.UsageError("--line cannot be combined with other output modes")
                _print_forecast_line(proxy, session_id)
                return
            run(
                proxy_base=proxy,
                raw=raw,
                minimal=minimal,
                full=full,
                tip_cache=tip_cache,
                as_json=as_json,
                no_meme=no_meme,
                db_path=db_path,
                days=days,
                hours=hours,
                fleet=fleet_view,
                since=since,
            )
        finally:
            _SELECTED_SESSION.reset(token)
