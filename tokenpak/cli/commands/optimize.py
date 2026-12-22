"""optimize command — /tokenpak optimize, without a prompt to analyze.

Shows what the proxy and the request ledger recorded: the tokens that compression
removed, and the tokens and the cost of a request of the most used model. It also
calculates the cost of the same tokens with the next cheaper model. A number that
nobody recorded is "not available", in JSON ``null``, and an estimate has that name.
"""

from __future__ import annotations

__all__ = (
    "COMPRESSION_MODES",
    "PROXY_BASE",
    "SEP",
    "readonly_uri",
    "run_optimize",
)

import json
import os
import sqlite3
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Optional

from tokenpak._proxy_url import proxy_base_url as _proxy_base_url
from tokenpak.core import _usage_facts
from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_time import requests_since
from tokenpak.models import get_cheaper_alternative as _get_cheaper_alternative
from tokenpak.models import get_registry as _get_registry
from tokenpak.models._cache_pricing import RateTable as _RateTable
from tokenpak.telemetry._sqlite_uri import readonly_uri

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Retained for import compatibility. Requests resolve the current install at call time.
PROXY_BASE = os.environ.get("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")


# Resolve the monitor DB via the canonical resolver so this command reads the
# same store as every other reader. Kept as a
# call-time resolver so tests can patch ``optimize._monitor_db``.
def _default_monitor_db() -> str:
    env = os.environ.get("TOKENPAK_DB", "").strip()
    if env:
        return env
    try:
        from tokenpak import _paths

        resolved = _paths.monitor_db(mode="read")
        if resolved is not None:
            return str(resolved)
        return str(_paths.canonical_home() / "monitor.db")
    except Exception:
        return str(_paths.write_home() / "monitor.db")


def _monitor_db() -> str:
    """Resolve the request store at call time.

    Was a module-level constant, so the path was fixed at import — before any
    caller could set TOKENPAK_HOME or TOKENPAK_DB. The test that covered the
    env override only passed because it reloaded the module first, which made
    an import-time binding look dynamic.
    """
    return _default_monitor_db()


SEP = "────────────────────────────────────────"

# Retained for import compatibility. Nothing here reads it: the share of the removed
# tokens does not tell which mode is on.
COMPRESSION_MODES = {
    "none": (0, 10),
    "light": (10, 25),
    "balanced": (25, 45),
    "aggressive": (45, 65),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _proxy_get(path: str, timeout: int = 5) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"{_proxy_base_url()}{path}", timeout=timeout) as r:
            data = json.loads(r.read())
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _db_connect() -> Optional[sqlite3.Connection]:
    db = Path(_monitor_db())
    if not db.exists():
        return None
    conn = sqlite3.connect(readonly_uri(db), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Measured values
# ---------------------------------------------------------------------------


def _analyze_compression(session: Dict[str, Any]) -> Dict[str, Any]:
    """What compression removed since the proxy started."""
    raw = _usage_facts.count(session.get("tokens_raw"))
    saved = _usage_facts.count(session.get("tokens_saved"))
    share = None if not raw or saved is None else round(saved / raw * 100, 1)
    return {"current_pct": share, "tokens_raw": raw, "tokens_saved": saved}


def _analyze_model(session: Dict[str, Any]) -> Dict[str, Any]:
    """The requests of the most used model, and the same tokens with a cheaper one."""
    found: Dict[str, Any] = {
        "current_model": None,
        "requests": None,
        "count_sources": None,
        "cost_per_request": None,
        "avg_input_tokens": None,
        "avg_cache_read_tokens": None,
        "avg_cache_creation_tokens": None,
        "avg_output_tokens": None,
        "best_alternative": None,
        "alt_cost_per_request": None,
        "alt_savings_pct": None,
        "alt_reason": None,
    }
    conn = _db_connect()
    if conn is not None:
        with closing(conn):
            _add_ledger(conn, found)
    if found["current_model"] is None:
        # The proxy has a total for all models, but no name of a model.
        cost, requests, refused = (
            _usage_facts.measurement(session.get(key))
            for key in ("total_cost", "session_requests", "refused_requests")
        )
        answered = (requests or 0) - (refused or 0)
        if cost is not None and answered > 0:
            found["cost_per_request"] = round(cost / answered, 4)
    return found


def _add_ledger(conn: sqlite3.Connection, found: Dict[str, Any]) -> None:
    """Add the answered requests of the last 24 hours."""
    recent, params = requests_since(24 * 3600)
    where = f"{answered_only(conn)} AND {recent}"
    top = conn.execute(
        f"SELECT model FROM requests WHERE {where} AND model <> ''"
        " GROUP BY model ORDER BY COUNT(*) DESC LIMIT 1",
        params,
    ).fetchone()
    if top is None:
        return
    model = str(top[0])
    cheaper = (_get_cheaper_alternative(model) or ("",))[0]
    models = [name for name in (model, cheaper) if name and _has_price(name)]
    prices, costs = _RateTable(), dict.fromkeys(models, 0.0)
    totals, known = [0] * 4, [0] * 4
    sources = {"provider": 0, "estimate": 0, "unknown": 0}

    have = {str(row[1]) for row in conn.execute("PRAGMA table_info(requests)")}
    names = (*_usage_facts.USAGE_COLUMNS, *_usage_facts.LIFETIME_COLUMNS, "timestamp")
    columns = ", ".join(name if name in have else f"NULL AS {name}" for name in names)
    for row in conn.execute(
        f"SELECT {columns} FROM requests WHERE {where} AND model = ?", [*params, top[0]]
    ):
        usage = _usage_facts.recorded_usage(dict(row))
        if usage.uncached_input is None or usage.output_tokens is None:
            sources["unknown"] += 1
            continue
        counted = {usage.input_source, usage.output_source} == {"provider"}
        sources["provider" if counted else "estimate"] += 1
        tokens = (
            usage.uncached_input,
            usage.cache_read_tokens,
            usage.cache_creation_tokens,
            usage.output_tokens,
        )
        for index, count in enumerate(tokens):
            totals[index] += count or 0
            known[index] += count is not None
        new, read, written, output = (count or 0 for count in tokens)
        short, long = (_usage_facts.count(row[key]) or 0 for key in _usage_facts.LIFETIME_COLUMNS)
        raw_ts = row["timestamp"]
        as_of_ts = str(raw_ts) if isinstance(raw_ts, str) and raw_ts.strip() else None
        for name in models:
            rates = prices.rates(name, new + read + written, as_of=as_of_ts)
            cost = rates.cost(new, read, written, output, written_5m=short, written_1h=long)
            costs[name] += cost / 1_000_000
    averages = (round(total / rows) if rows else None for total, rows in zip(totals, known))
    found.update(
        zip(
            (
                "avg_input_tokens",
                "avg_cache_read_tokens",
                "avg_cache_creation_tokens",
                "avg_output_tokens",
            ),
            averages,
        ),
        current_model=model,
        requests=sum(sources.values()),
        count_sources=sources,
    )
    requests = known[0]  # Those with counts.
    if not requests:
        return
    if model not in costs:
        return
    found["cost_per_request"] = round(costs[model] / requests, 4)
    if costs.get(cheaper, costs[model]) < costs[model]:
        found.update(
            best_alternative=cheaper,
            alt_cost_per_request=round(costs[cheaper] / requests, 4),
            alt_savings_pct=round((1 - costs[cheaper] / costs[model]) * 100),
            alt_reason="the same tokens at the list price of this model",
        )


def _has_price(model: str) -> bool:
    """Not only a guess from the name of the model."""
    info = _get_registry().resolve(model)
    prices = (info.input_per_mtok, info.output_per_mtok)
    return info.source != "inferred" and None not in map(_usage_facts.measurement, prices)


# ---------------------------------------------------------------------------
# Output renderers
# ---------------------------------------------------------------------------


def _line(label: str, value: str) -> None:
    print(f"  {label + ':':<28}{value}")


def _token_line(label: str, tokens: Optional[int]) -> None:
    _line(label, "not available" if tokens is None else f"{tokens:,} tokens")


def _render_text(compression: Dict[str, Any], model: Dict[str, Any], verbose: bool = False) -> None:
    unknown = "not available"
    print("\nTOKENPAK  |  Session Review")
    print(SEP)
    print()
    print("  Since the proxy started")
    if compression["current_pct"] is None:
        _line("Removed by compression", f"{unknown} (no proxy, or no request yet)")
    else:
        _line(
            "Removed by compression",
            f"{compression['tokens_saved']:,} of {compression['tokens_raw']:,} input tokens"
            f" ({compression['current_pct']:.1f}%, estimated from the text)",
        )
    print()

    name, cost = model["current_model"], model["cost_per_request"]
    if name is None:
        print("  Last 24 hours")
        _line("Most used model", f"{unknown} (no answered request in the ledger)")
        if cost is not None:
            _line("Cost per request", f"${cost:.4f} (all models since the proxy started)")
        print()
        return
    print(f"  Last 24 hours, {name} (the most used model)")
    _line("Answered requests", f"{model['requests']:,}")
    words = {"provider": "from the provider", "estimate": "estimated", "unknown": "unknown"}
    counts = [f"{n:,} {words[kind]}" for kind, n in model["count_sources"].items() if n]
    _line("Their token counts", ", ".join(counts))
    if cost is None:
        missing = "price for this model" if model["avg_output_tokens"] is not None else "counts"
        _line("Average cost", f"{unknown} (no {missing})")
    else:
        _line("Average cost", f"${cost:.4f} per request")
    if verbose:
        _token_line("Average new input", model["avg_input_tokens"])
        _token_line("Average cache read", model["avg_cache_read_tokens"])
        _token_line("Average cache write", model["avg_cache_creation_tokens"])
        _token_line("Average output", model["avg_output_tokens"])
    other = model["best_alternative"]
    if other is None:
        _line("Cheaper model", unknown if cost is None else "none found for these tokens")
    else:
        _line(
            "The same tokens with",
            f"{other}: ${model['alt_cost_per_request']:.4f} per request"
            f" ({model['alt_savings_pct']}% less)",
        )
        print("    Calculated from list prices. Nobody measured the quality of its answers,")
        print("    and it can need more tokens for the same work.")
    print()


def _render_json(compression: Dict[str, Any], model: Dict[str, Any]) -> None:
    output: Dict[str, Any] = {
        "compression": compression,
        "model": model,
        # Not measured. The names stay for programs that read them.
        "redundancy": None,
        "recommendations": [],
    }
    print(json.dumps(output, indent=2))


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def run_optimize(verbose: bool = False, as_json: bool = False, apply: bool = False) -> None:
    """Show the measured values. *apply* changes nothing: there is nothing to apply."""
    session = _proxy_get("/stats/session") or {}
    compression = _analyze_compression(session)
    model = _analyze_model(session)
    if as_json:
        _render_json(compression, model)
    else:
        _render_text(compression, model, verbose=verbose)


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

try:
    import click

    @click.command("optimize")
    @click.option("--verbose", "-v", is_flag=True, help="Average tokens of a request")
    @click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
    def optimize_cmd(verbose: bool, as_json: bool) -> None:
        """Show the measured tokens and cost of the session."""
        run_optimize(verbose=verbose, as_json=as_json)

except ImportError:
    pass
