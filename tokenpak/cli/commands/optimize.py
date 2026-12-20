"""optimize command — /tokenpak optimize.

Analyzes the current session for cost + token efficiency, suggests better
routing, identifies redundant context, and optionally auto-applies
recommendations.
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
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokenpak._proxy_url import proxy_base_url as _proxy_base_url
from tokenpak.core._ledger_rows import answered_only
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

from tokenpak.models import get_cheaper_alternative as _get_cheaper_alternative
from tokenpak.models import get_model_costs as _get_model_costs

# Compression mode thresholds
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


def _fmt_cost(c: float) -> str:
    if c < 0.01:
        return f"${c:.4f}"
    return f"${c:.2f}"


def _model_cost_per_request(model: str, avg_input: float, avg_output: float) -> float:
    """Estimate average cost per request given token averages."""
    p = _get_model_costs(model)
    return (avg_input * p["input"] + avg_output * p["output"]) / 1_000_000


# ---------------------------------------------------------------------------
# Analysis functions
# ---------------------------------------------------------------------------


def _analyze_compression(session: Dict[str, Any]) -> Dict[str, Any]:
    """Derive compression metrics from session stats."""
    tokens_raw = session.get("tokens_raw", 0)
    tokens_saved = session.get("tokens_saved", 0)
    avg_savings = session.get("avg_savings_pct", 0.0)

    current_pct = round(avg_savings, 1)

    # Determine current mode bucket
    current_mode = "unknown"
    for mode, (lo, hi) in COMPRESSION_MODES.items():
        if lo <= current_pct < hi:
            current_mode = mode
            break
    if current_pct >= 65:
        current_mode = "aggressive"

    # Suggest upgrade if room exists
    if current_pct < 45:
        optimal_pct = current_pct + 14
        optimal_mode = "aggressive"
        compression_savings = optimal_pct - current_pct
    else:
        optimal_pct = current_pct
        optimal_mode = current_mode
        compression_savings = 0

    return {
        "current_pct": current_pct,
        "current_mode": current_mode,
        "optimal_pct": round(optimal_pct, 1),
        "optimal_mode": optimal_mode,
        "tokens_raw": tokens_raw,
        "tokens_saved": tokens_saved,
        "additional_savings_pct": round(compression_savings, 1),
    }


def _analyze_model(session: Dict[str, Any]) -> Dict[str, Any]:
    """Compare current model cost to cheaper alternatives."""
    conn = _db_connect()
    current_model: str | None = None
    avg_input = 0.0
    avg_output = 0.0
    cost_per_req = 0.0
    total_cost = session.get("total_cost", 0.0)
    answered = session.get("session_requests", 1) - session.get("refused_requests", 0)
    requests = answered or 1

    if conn:
        today = date.today().isoformat()
        row = conn.execute(
            f"""
            SELECT model,
                   AVG(input_tokens)  AS avg_in,
                   AVG(output_tokens) AS avg_out,
                   AVG(estimated_cost) AS avg_cost
            FROM requests
            WHERE date(timestamp) = ? AND {answered_only(conn)}
            GROUP BY model
            ORDER BY COUNT(*) DESC
            LIMIT 1
            """,
            [today],
        ).fetchone()
        conn.close()
        if row:
            current_model = row["model"] or None
            avg_input = float(row["avg_in"] or 0)
            avg_output = float(row["avg_out"] or 0)
            cost_per_req = float(row["avg_cost"] or 0)

    if current_model is None:
        # The canonical health contract does not identify a model.  Cost can
        # still be reported from the measured session total, but model-specific
        # recommendations must remain unavailable until attribution data exists.
        cost_per_req = total_cost / requests if requests else 0.0

    # Find best cheaper alternative from the dynamic model registry
    best_alt = None
    best_savings_pct = 0
    best_alt_cost = 0.0

    alt_result = _get_cheaper_alternative(current_model) if current_model else None
    if alt_result:
        alt_name, savings_frac = alt_result
        savings_pct = int(savings_frac * 100)
        alt_cost = (
            _model_cost_per_request(alt_name, avg_input, avg_output)
            if avg_input > 0
            else cost_per_req * (1 - savings_frac)
        )
        if avg_input == 0 or alt_cost < cost_per_req:
            best_alt = (alt_name, savings_pct, "dynamic tier step-down")
            best_alt_cost = alt_cost
            best_savings_pct = savings_pct

    return {
        "current_model": current_model,
        "cost_per_request": round(cost_per_req, 4),
        "avg_input_tokens": round(avg_input),
        "avg_output_tokens": round(avg_output),
        "best_alternative": best_alt[0] if best_alt else None,
        "alt_cost_per_request": round(best_alt_cost, 4),
        "alt_savings_pct": best_savings_pct,
        "alt_reason": best_alt[2] if best_alt else None,
    }


def _analyze_redundancy() -> Dict[str, Any]:
    """Detect redundant/duplicate blocks in the DB."""
    conn = _db_connect()
    if not conn:
        return {
            "duplicate_memory_blocks": 0,
            "expired_telemetry_caches": 0,
            "total_redundant_blocks": 0,
            "redundant_tokens": 0,
        }

    # Duplicate memory blocks: same (model, input_tokens, output_tokens) in same day
    answered = answered_only(conn)
    dup_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt FROM (
            SELECT model, input_tokens, output_tokens, COUNT(*) AS n
            FROM requests
            WHERE date(timestamp) = date('now', 'localtime') AND {answered}
            GROUP BY model, input_tokens, output_tokens
            HAVING n > 1
        )
        """
    ).fetchone()
    duplicates = int(dup_row["cnt"] or 0)

    # Expired/stale telemetry: requests older than 7 days still in DB
    stale_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM requests
        WHERE date(timestamp) < date('now', 'localtime', '-7 days')
        """
    ).fetchone()
    stale = int(stale_row["cnt"] or 0)
    stale_cache_buckets = min(stale // 50, 5)  # group into cache-bucket estimate

    # Estimate tokens in duplicates
    tok_row = conn.execute(
        f"""
        SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS tok
        FROM requests
        WHERE date(timestamp) = date('now', 'localtime') AND {answered}
          AND (model, input_tokens, output_tokens) IN (
              SELECT model, input_tokens, output_tokens
              FROM requests
              WHERE date(timestamp) = date('now', 'localtime') AND {answered}
              GROUP BY model, input_tokens, output_tokens
              HAVING COUNT(*) > 1
          )
        """
    ).fetchone()
    redundant_tokens = int(tok_row["tok"] or 0)
    conn.close()

    total = duplicates + stale_cache_buckets
    return {
        "duplicate_memory_blocks": duplicates,
        "expired_telemetry_caches": stale_cache_buckets,
        "total_redundant_blocks": total,
        "redundant_tokens": redundant_tokens,
    }


def _build_recommendations(
    compression: Dict[str, Any],
    model: Dict[str, Any],
    redundancy: Dict[str, Any],
) -> List[Dict[str, Any]]:
    recs = []
    n = 1

    # 1. Compression upgrade
    if compression["additional_savings_pct"] > 0:
        recs.append(
            {
                "n": n,
                "label": f"Switch to {compression['optimal_mode']} compression",
                "detail": (
                    f"+{compression['additional_savings_pct']:.0f}% token savings "
                    f"(current: {compression['current_pct']:.0f}% → target: {compression['optimal_pct']:.0f}%)"
                ),
                "apply_cmd": f"tokenpak config set mode {compression['optimal_mode']}",
            }
        )
        n += 1

    # 2. Model switch
    if model.get("best_alternative"):
        alt_cost = model["alt_cost_per_request"]
        curr_cost = model["cost_per_request"]
        savings = curr_cost - alt_cost
        recs.append(
            {
                "n": n,
                "label": f"Use {model['best_alternative']} for simple queries",
                "detail": (
                    f"-${savings:.3f}/req ({model['alt_savings_pct']}% cheaper) "
                    f"— {model['alt_reason']}"
                ),
                "apply_cmd": None,  # routing change, manual
            }
        )
        n += 1

    # 3. Prune redundant blocks
    if redundancy["total_redundant_blocks"] > 0:
        recs.append(
            {
                "n": n,
                "label": f"Prune {redundancy['total_redundant_blocks']} redundant block(s)",
                "detail": (
                    f"Free ~{redundancy['redundant_tokens']:,} tokens "
                    f"({redundancy['duplicate_memory_blocks']} duplicate memory block(s), "
                    f"{redundancy['expired_telemetry_caches']} expired telemetry cache(s))"
                ),
                "apply_cmd": "tokenpak maintenance prune",
            }
        )
        n += 1

    if not recs:
        recs.append(
            {
                "n": 1,
                "label": "No significant optimizations found",
                "detail": "Session is already well-optimized.",
                "apply_cmd": None,
            }
        )

    return recs


# ---------------------------------------------------------------------------
# Output renderers
# ---------------------------------------------------------------------------


def _render_text(
    compression: Dict[str, Any],
    model: Dict[str, Any],
    redundancy: Dict[str, Any],
    recs: List[Dict[str, Any]],
    verbose: bool = False,
) -> None:
    print("\nTOKENPAK  |  Optimization Analysis")
    print(SEP)
    print()

    # Compression block
    curr_pct = compression["current_pct"]
    opt_pct = compression["optimal_pct"]
    extra = compression["additional_savings_pct"]
    print(f"  {'Current Compression:':<28}{curr_pct:.0f}%")
    if extra > 0:
        print(
            f"  {'Optimal Compression:':<28}~{opt_pct:.0f}% (switch to {compression['optimal_mode']})"
        )
    else:
        print(f"  {'Optimal Compression:':<28}{opt_pct:.0f}% (already optimal)")
    print()

    # Model cost block
    curr_cost = model["cost_per_request"]
    current_model = model.get("current_model") or "unavailable"
    print(f"  {'Model Cost:':<28}{_fmt_cost(curr_cost)}/request  [{current_model}]")
    if model.get("best_alternative"):
        alt_cost = model["alt_cost_per_request"]
        savings_pct = model["alt_savings_pct"]
        print(
            f"  {'Cheaper Alternative:':<28}{model['best_alternative']} ({_fmt_cost(alt_cost)}/request)"
        )
        print(f"  {'Estimated Savings:':<28}▼ {savings_pct}%")
    else:
        reason = (
            "model attribution unavailable"
            if not model.get("current_model")
            else "model already optimal"
        )
        print(f"  {'Cheaper Alternative:':<28}None ({reason})")
    print()

    # Redundancy block
    dup = redundancy["duplicate_memory_blocks"]
    stale = redundancy["expired_telemetry_caches"]
    total_r = redundancy["total_redundant_blocks"]
    if total_r > 0:
        print("  Redundant Context:")
        if dup:
            print(f"    • {dup} duplicate memory block{'s' if dup != 1 else ''}")
        if stale:
            print(f"    • {stale} expired telemetry cache{'s' if stale != 1 else ''}")
        if redundancy["redundant_tokens"]:
            print(f"    • ~{redundancy['redundant_tokens']:,} redundant tokens")
    else:
        print("  Redundant Context:          None detected")
    print()

    # Recommendations
    print("  Recommendations:")
    for r in recs:
        if r["label"] == "No significant optimizations found":
            print(f"  ✓ {r['detail']}")
        else:
            print(f"  {r['n']}. {r['label']}")
            print(f"     {r['detail']}")
            if r.get("apply_cmd"):
                print(f"     → {r['apply_cmd']}")
    print()

    # Verbose: per-block analysis
    if verbose:
        print("  Per-Block Analysis (verbose):")
        print(SEP)
        print(f"  Avg Input Tokens:           {model['avg_input_tokens']:,}")
        print(f"  Avg Output Tokens:          {model['avg_output_tokens']:,}")
        print(f"  Tokens Raw (session):       {compression['tokens_raw']:,}")
        print(f"  Tokens Saved (session):     {compression['tokens_saved']:,}")
        print(f"  Compression Mode:           {compression['current_mode']}")
        print()


def _render_json(
    compression: Dict[str, Any],
    model: Dict[str, Any],
    redundancy: Dict[str, Any],
    recs: List[Dict[str, Any]],
) -> None:
    output = {
        "compression": compression,
        "model": model,
        "redundancy": redundancy,
        "recommendations": recs,
    }
    print(json.dumps(output, indent=2))


def _apply_recommendations(recs: List[Dict[str, Any]]) -> None:
    """Auto-apply any recommendations that have an apply_cmd."""
    import subprocess

    applied = 0
    for r in recs:
        if r.get("apply_cmd"):
            print(f"  → Applying: {r['apply_cmd']}")
            try:
                result = subprocess.run(
                    r["apply_cmd"].split(),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode == 0:
                    print(f"    ✓ Applied: {r['label']}")
                    applied += 1
                else:
                    print(f"    ✖ Failed: {result.stderr.strip() or 'non-zero exit'}")
            except Exception as e:
                print(f"    ✖ Error: {e}")
    if applied == 0:
        print("  No auto-applicable recommendations (manual action needed).")
    print()


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def run_optimize(verbose: bool = False, as_json: bool = False, apply: bool = False) -> None:
    """Run the full optimization analysis."""
    # Fetch session stats
    session = _proxy_get("/stats/session") or {}

    # Run analysis
    compression = _analyze_compression(session)
    model = _analyze_model(session)
    redundancy = _analyze_redundancy()
    recs = _build_recommendations(compression, model, redundancy)

    # Render
    if as_json:
        _render_json(compression, model, redundancy, recs)
    else:
        _render_text(compression, model, redundancy, recs, verbose=verbose)
        if apply:
            print("  Auto-Applying Recommendations:")
            _apply_recommendations(recs)


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

try:
    import click

    @click.command("optimize")
    @click.option("--verbose", "-v", is_flag=True, help="Per-block analysis")
    @click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
    @click.option("--apply", is_flag=True, help="Auto-apply recommendations")
    def optimize_cmd(verbose: bool, as_json: bool, apply: bool) -> None:
        """Analyze session for cost + token efficiency."""
        run_optimize(verbose=verbose, as_json=as_json, apply=apply)

except ImportError:
    pass
