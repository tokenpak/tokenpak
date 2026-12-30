"""budget command — spending limits, alerts, and forecasts."""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any, ContextManager, Optional

from tokenpak import _json_output
from tokenpak._paths import sqlite_uri
from tokenpak.telemetry._budget_settings import (
    BudgetSettingsError,
    compare_share,
    read_settings,
    settings_path,
    share_reached,
    update_settings,
    validate_settings,
)
from tokenpak.telemetry._spend_report import PeriodSpend, SpendView, report_monitor_path, spend_view

SEP = "────────────────────────────────────────"


def _default_monitor_db() -> str:
    return str(report_monitor_path())


def _monitor_db() -> str:
    """Resolve the active profile or override for each budget query."""
    return _default_monitor_db()


def _budget_config() -> Path:
    return settings_path()


def _load_config() -> dict[str, Any]:
    return read_settings(_budget_config())


# ---------------------------------------------------------------------------
# Spend queries (from monitor DB)
# ---------------------------------------------------------------------------


def _connect() -> Optional[sqlite3.Connection]:
    db = Path(_monitor_db())
    if not db.is_file():
        return None
    conn = sqlite3.connect(sqlite_uri(db, "mode=ro"), uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    return conn


def _spend(period: str | int) -> ContextManager[SpendView]:
    monitor = _monitor_db()
    return spend_view(period, today=date.today(), monitor=Path(monitor) if monitor else None)


def _get_spent(period: str, snapshot: PeriodSpend | None = None) -> float:
    if snapshot is not None:
        return snapshot.spent_usd or 0.0
    with _spend(period) as view:
        return view.summary.spent_usd or 0.0


def _fmt_cost(c: float) -> str:
    if c < 0.01:
        return f"${c:.4f}"
    return f"${c:.2f}"


# ---------------------------------------------------------------------------
# Budget history
# ---------------------------------------------------------------------------


def _budget_history(days: int = 30) -> list[dict[str, Any]]:
    """Return daily spend for the past N days."""
    with _spend(days) as view:
        return view.by_day()


def _budget_forecast(period: str = "monthly") -> dict[str, Any]:
    """Project remaining spend based on recent daily average."""
    history = _budget_history(days=7)
    if not history:
        return {
            "period": period,
            "daily_avg_usd": 0.0,
            "basis_days": 0,
            "days_remaining": 0,
            "already_spent_usd": 0.0,
            "projected_additional_usd": 0.0,
            "projected_total_usd": 0.0,
        }
    avg = sum(r["cost_usd"] for r in history) / 7
    today = date.today()
    if period == "monthly":
        # Days remaining in month (excluding today)
        import calendar

        days_in_month = calendar.monthrange(today.year, today.month)[1]
        days_remaining = days_in_month - today.day
        already_spent = _get_spent("monthly")
    else:
        days_remaining = 0
        already_spent = _get_spent("daily")
    projected_additional = avg * days_remaining
    return {
        "period": period,
        "daily_avg_usd": round(avg, 6),
        "basis_days": 7,
        "days_remaining": days_remaining,
        "already_spent_usd": round(already_spent, 6),
        "projected_additional_usd": round(projected_additional, 6),
        "projected_total_usd": round(already_spent + projected_additional, 6),
    }


# ---------------------------------------------------------------------------
# Display functions
# ---------------------------------------------------------------------------


def print_budget_status(raw: bool = False) -> None:
    """Show current budget vs. spend."""
    cfg = _load_config()
    daily_limit = cfg.get("daily_limit_usd")
    monthly_limit = cfg.get("monthly_limit_usd")
    alert_pct = float(cfg.get("alert_at_percent", 80.0))

    totals: dict[str, float] = {}
    # Labels use the decimal sum of the records, not the float sum shown.
    measured: dict[str, object] = {}
    for period, period_limit in (("daily", daily_limit), ("monthly", monthly_limit)):
        with _spend(period) as view:
            totals[period] = _get_spent(period, view.summary)
            exact = view.exact_total() if period_limit else None
        measured[period] = totals[period] if exact is None else exact
    daily_spent, monthly_spent = totals["daily"], totals["monthly"]

    data = {
        "daily": {
            "limit_usd": daily_limit,
            "spent_usd": round(daily_spent, 6),
            "remaining_usd": round(float(daily_limit) - daily_spent, 4) if daily_limit else None,
            "percent_used": (
                round(daily_spent / float(daily_limit) * 100, 1) if daily_limit else None
            ),
            "alert_at_percent": alert_pct,
        },
        "monthly": {
            "limit_usd": monthly_limit,
            "spent_usd": round(monthly_spent, 6),
            "remaining_usd": (
                round(float(monthly_limit) - monthly_spent, 4) if monthly_limit else None
            ),
            "percent_used": (
                round(monthly_spent / float(monthly_limit) * 100, 1) if monthly_limit else None
            ),
            "alert_at_percent": alert_pct,
        },
    }

    if raw:
        print(_json_output.dumps(data, indent=2))
        return

    hard_stop = cfg.get("hard_stop", False)
    print("TOKENPAK  |  Budget Status")
    print(SEP)
    if hard_stop:
        print("  Hard-stop preference saved. Verify enforcement in your client.")
        print()
    for period_name, info in data.items():
        label = period_name.title()
        spent = info["spent_usd"]
        limit = info["limit_usd"]

        if limit is None:
            print(f"  {label} Limit:        not set  (spent: {_fmt_cost(spent)})")  # type: ignore[arg-type]  # spent comes from an untyped info dict (Any | float | None); _fmt_cost expects float
        else:
            limit_f = float(limit)
            pct = info["percent_used"]
            remaining = info["remaining_usd"]
            bar_filled = int(min(100, pct) / 5) if pct is not None else 0
            bar = "█" * bar_filled + "░" * (20 - bar_filled)
            warn_pct = float(cfg.get("warn_at_percent", 95.0))
            # Compare the unrounded decimal spend: the 0.1 percent display
            # rounding must not raise a label early or a float ratio miss one.
            amount = measured[period_name]
            alert = (
                "🔴 OVER BUDGET"
                if share_reached(amount, limit_f, 100)
                else (
                    "🟠 ALERT"
                    if share_reached(amount, limit_f, warn_pct)
                    else ("⚠ WARNING" if share_reached(amount, limit_f, alert_pct) else "")
                )
            )
            print(f"  {label}:")
            print(f"    Limit:        {_fmt_cost(limit_f)}")
            print(f"    Spent:        {_fmt_cost(spent)}")  # type: ignore[arg-type]  # spent comes from an untyped info dict (Any | float | None); _fmt_cost expects float
            print(f"    Remaining:    {_fmt_cost(remaining)}")  # type: ignore[arg-type]  # remaining comes from an untyped info dict (Any | float | None); _fmt_cost expects float
            print(f"    Progress:     [{bar}] {pct:.1f}% {alert}")
        print()


def _get_recent_budget_alerts(limit: int = 20) -> list[dict[str, Any]]:
    """Fetch recent budget alerts from budget_alerts table."""
    conn = _connect()
    if not conn:
        return []
    with closing(conn):
        rows = conn.execute(
            """
        SELECT id, timestamp, alert_level, budget_usd, spent_usd, pct_used, message
        FROM budget_alerts
        ORDER BY id DESC
        LIMIT ?
        """,
            (limit,),
        ).fetchall()
    return [
        {
            "id": r[0],
            "timestamp": r[1],
            "level": r[2],
            "budget_usd": float(r[3]),
            "spent_usd": float(r[4]),
            "pct_used": float(r[5]),
            "message": r[6],
        }
        for r in rows
    ]


def print_budget_alerts(limit: int = 10, raw: bool = False) -> None:
    """Show recent budget threshold alerts."""
    alerts = _get_recent_budget_alerts(limit=limit)

    if raw:
        print(_json_output.dumps(alerts, indent=2))
        return

    print("TOKENPAK  |  Recent Budget Alerts")
    print(SEP)
    if not alerts:
        print("  No budget alerts recorded.")
        print()
        return

    print(f"  {'Level':<10}{'Triggered':>20}{'% Used':>10}{'Budget/Spent':>25}{'Message':>30}")
    print(f"  {'-' * 10}{'-' * 20}{'-' * 10}{'-' * 25}{'-' * 30}")
    for a in alerts:
        level_emoji = {
            "warning": "⚠ ",
            "critical": "🔴",
            "overage": "🔴🔴",
        }.get(a["level"], "  ")
        ts = a["timestamp"].split("T")[1][:5] if "T" in a["timestamp"] else a["timestamp"]
        budget_str = f"${a['budget_usd']:.2f} / ${a['spent_usd']:.2f}"
        msg = (a["message"] or "")[:28]
        print(
            f"  {level_emoji} {a['level']:<8}{ts:>20}{a['pct_used']:>9.1f}%  {budget_str:>24}  {msg}"
        )
    print()


def print_budget_history(days: int = 30, raw: bool = False) -> None:
    """Show daily spend history vs budget."""
    cfg = _load_config()
    daily_limit = cfg.get("daily_limit_usd")
    history = _budget_history(days=days)

    if raw:
        print(_json_output.dumps(history, indent=2))
        return

    print(f"TOKENPAK  |  Budget History — Last {days} Days")
    print(SEP)
    if not history:
        print("  No data available.")
        print()
        return
    print(f"  {'Date':<14}{'Requests':>10}{'Spent':>12}{'vs Limit':>12}")
    print(f"  {'-' * 14}{'-' * 10}{'-' * 12}{'-' * 12}")
    for r in history:
        if daily_limit:
            pct = r["cost_usd"] / float(daily_limit) * 100
            vs = f"{pct:.0f}%"
        else:
            vs = "—"
        print(f"  {r['day']:<14}{r['requests']:>10}{_fmt_cost(r['cost_usd']):>12}{vs:>12}")
    total = sum(r["cost_usd"] for r in history)
    print(f"  {'TOTAL':<14}{'':>10}{_fmt_cost(total):>12}")
    print()


def print_budget_forecast(raw: bool = False) -> None:
    """Show projected spend for this month."""
    data = _budget_forecast("monthly")
    cfg = _load_config()
    monthly_limit = cfg.get("monthly_limit_usd")

    if raw:
        if monthly_limit:
            data["monthly_limit_usd"] = float(monthly_limit)
        print(_json_output.dumps(data, indent=2))
        return

    print("TOKENPAK  |  Spend Forecast")
    print(SEP)
    print(f"  {'Daily Avg (7d):':<28}{_fmt_cost(data['daily_avg_usd'])}")
    print(f"  {'Basis:':<28}{data['basis_days']} days")
    print(f"  {'Days Remaining (month):':<28}{data['days_remaining']}")
    print(f"  {'Already Spent:':<28}{_fmt_cost(data['already_spent_usd'])}")
    print(f"  {'Projected Additional:':<28}{_fmt_cost(data['projected_additional_usd'])}")
    print(f"  {'Projected Total:':<28}{_fmt_cost(data['projected_total_usd'])}")
    if monthly_limit:
        limit_f = float(monthly_limit)
        projected = data["projected_total_usd"]
        pct = projected / limit_f * 100 if limit_f else 0
        if compare_share(projected, limit_f, 100) == 1:
            status = "⚠ OVER BUDGET"
        elif compare_share(projected, limit_f, 80) == 1:
            status = "⚠ CLOSE"
        else:
            status = "✓ OK"
        print(f"  {'Monthly Limit:':<28}{_fmt_cost(limit_f)}")
        print(f"  {'Forecast vs Limit:':<28}{pct:.1f}% {status}")
    print()


# ---------------------------------------------------------------------------
# Argparse dispatch (wired into main.py)
# ---------------------------------------------------------------------------


def run_budget_cmd(args: object) -> None:
    """Apply an edit or show the selected budget report."""
    try:
        _dispatch_budget(args)
    except (BudgetSettingsError, OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        message = (
            str(exc)
            if isinstance(exc, BudgetSettingsError)
            else "Check the budget configuration and database."
        )
        if getattr(args, "raw", False):
            print(json.dumps({"available": False, "error": message}))
        else:
            print(f"Cannot use the budget. {message}", file=sys.stderr)
        raise SystemExit(8) from exc


def _dispatch_budget(args: object) -> None:
    raw = getattr(args, "raw", False)
    budget_cmd = getattr(args, "budget_cmd", None)
    if budget_cmd == "clear":
        target = getattr(args, "target", None)
        fields = {"daily": "daily_limit_usd", "monthly": "monthly_limit_usd"}
        remove: tuple[str, ...]
        if target in fields:
            remove = (fields[target],)
        elif target in ("all", None):
            remove = (*fields.values(), "hard_stop")
        else:
            raise BudgetSettingsError("Choose daily, monthly or all.")
        update_settings(_budget_config, {}, remove=remove)
        print(f"Cleared {target or 'all'} budget limits. Spend history is unchanged.")
        return

    if budget_cmd in {"set", "set-hard-stop", "alert"}:
        updates = {}
        if budget_cmd == "set-hard-stop":
            updates["hard_stop"] = getattr(args, "enabled", True)
        else:
            for field, attr in (
                ("daily_limit_usd", "daily"),
                ("monthly_limit_usd", "monthly"),
                ("alert_at_percent", "at" if budget_cmd == "alert" else "alert_at"),
                ("warn_at_percent", "warn_at"),
                ("hard_stop", "hard_stop"),
            ):
                value = getattr(args, attr, None)
                if value is not None:
                    updates[field] = value
        if not updates and budget_cmd == "set":
            print("Usage: tokenpak budget set --daily USD --monthly USD [--alert-at PCT]")
            return
        try:
            validate_settings(updates)
        except BudgetSettingsError as exc:
            print(f"Invalid budget option. {exc}", file=sys.stderr)
            raise SystemExit(3) from exc
        if updates:
            cfg = update_settings(_budget_config, updates)
            print("Budget config saved.")
        else:
            cfg = _load_config()
        for key, label in (("daily_limit_usd", "Daily"), ("monthly_limit_usd", "Monthly")):
            limit = cfg.get(key)
            print(f"  {label} limit: {_fmt_cost(limit) if limit is not None else 'not set'}")
        print(f"  Alert at: {cfg.get('alert_at_percent', 80):g}%")
        if "warn_at_percent" in cfg:
            print(f"  Second threshold: {cfg['warn_at_percent']:g}%")
        print(f"  Hard-stop: {'yes' if cfg.get('hard_stop') else 'no'}")
        if cfg.get("hard_stop"):
            print("  This preference requires an enforcing client. Check Spend Guard separately.")
        return

    if budget_cmd == "history":
        days = getattr(args, "days", 30) or 30
        print_budget_history(days=days, raw=raw)
        return

    if budget_cmd == "forecast":
        print_budget_forecast(raw=raw)
        return

    if budget_cmd == "alerts":
        limit = getattr(args, "limit", 10) or 10
        print_budget_alerts(limit=limit, raw=raw)
        return

    if budget_cmd == "intelligence":
        print_budget_intelligence(raw=raw)
        return

    # Default: show status
    print_budget_status(raw=raw)


# ---------------------------------------------------------------------------
# Budget Intelligence
# ---------------------------------------------------------------------------

from tokenpak.models import get_cheaper_alternative as _registry_get_cheaper


def _get_model_daily_avg(days: int = 7) -> list[dict[str, Any]]:
    """Return average daily cost by model over the full selected window."""
    with _spend(days) as view:
        return [
            {
                "model": row["model"],
                "requests": row["requests"],
                "total_cost": round(row["cost_usd"], 6),
                "daily_avg": round(row["cost_usd"] / days, 6),
            }
            for row in view.by_model()
        ]


def _calc_burn_rate() -> dict[str, Any]:
    """Calculate daily/weekly/monthly burn rate from history."""
    h7 = _budget_history(days=7)
    h30 = _budget_history(days=30)
    today_cost = next((r["cost_usd"] for r in h7 if r["day"] == date.today().isoformat()), 0.0)
    daily_avg_7d = sum(r["cost_usd"] for r in h7) / 7
    weekly_avg = daily_avg_7d * 7
    monthly_projection = daily_avg_7d * 30
    # 7-day trend: compare last 7 days vs prior 7 days
    last7 = sum(r["cost_usd"] for r in h7)
    # Compare adjacent seven-day windows, counting today as day zero.
    prior7_start = (date.today() - timedelta(days=13)).isoformat()
    prior7_end = (date.today() - timedelta(days=7)).isoformat()
    prior7 = sum(r["cost_usd"] for r in h30 if prior7_start <= r["day"] <= prior7_end)
    if prior7 > 0:
        trend_pct = (last7 - prior7) / prior7 * 100
    else:
        trend_pct = 0.0
    return {
        "today_usd": round(today_cost, 6),
        "daily_avg_7d": round(daily_avg_7d, 6),
        "weekly_avg": round(weekly_avg, 6),
        "monthly_projection": round(monthly_projection, 6),
        "trend_7d_pct": round(trend_pct, 1),
        "last7_total": round(last7, 6),
        "prior7_total": round(prior7, 6),
    }


def _calc_depletion_eta(
    monthly_limit: float | None, burn: dict[str, Any], *, spent: float | None = None
) -> dict[str, Any] | None:
    """Calculate when budget will be depleted based on burn rate."""
    if not monthly_limit or monthly_limit <= 0:
        return None
    if spent is None:
        spent = _get_spent("monthly")
    remaining = max(0.0, monthly_limit - spent)
    daily_avg = burn["daily_avg_7d"]
    if daily_avg <= 0:
        return {"days_remaining": None, "eta_date": None, "remaining_usd": round(remaining, 4)}
    days_to_depletion = max(0.0, remaining / daily_avg)
    today = date.today()
    if not math.isfinite(days_to_depletion) or days_to_depletion > (today.max - today).days:
        return {"days_remaining": None, "eta_date": None, "remaining_usd": round(remaining, 4)}
    eta_date = today + timedelta(days=days_to_depletion)
    return {
        "days_remaining": round(days_to_depletion, 1),
        "eta_date": f"{eta_date:%b} {eta_date.day}",
        "eta_iso": eta_date.isoformat(),
        "remaining_usd": round(remaining, 4),
    }


def _generate_suggestions(burn: dict[str, Any], model_breakdown: list[dict[str, Any]]) -> list[str]:
    """Generate actionable throttle suggestions based on usage patterns."""
    suggestions: list[str] = []
    daily_avg = burn["daily_avg_7d"]
    # Suggestion 1: Switch expensive models to cheaper alternatives
    for entry in model_breakdown:
        model_key = entry["model"].lower()
        # Find matching tier key
        alt_result = _registry_get_cheaper(entry["model"])
        if alt_result and entry["daily_avg"] > 0.01:
            cheaper, reduction = alt_result
            savings = entry["daily_avg"] * reduction
            suggestions.append(
                f"Switch {entry['model']} → {cheaper} on low-priority queries "
                f"(-{_fmt_cost(savings)}/day)"
            )
    # Avoid projecting savings without an applicable price comparison.
    if daily_avg > 0.05 and not suggestions:
        suggestions.append(
            "Review high-volume requests with tokenpak cache-audit before changing your workload."
        )
    # Suggestion 3: Trend-based warning
    if burn["trend_7d_pct"] > 20:
        suggestions.append(
            f"Spend is up {burn['trend_7d_pct']:.1f}% vs last week — review recent agent activity"
        )
    # Limit to top 3
    return suggestions[:3]


def print_budget_intelligence(raw: bool = False) -> None:
    """Show budget intelligence: burn rate, ETA, trend, suggestions."""
    from tokenpak.cli._spend import display_field
    from tokenpak.cli._ui import unicode_safe

    cfg = _load_config()
    monthly_limit = cfg.get("monthly_limit_usd")
    monthly_limit_f = float(monthly_limit) if monthly_limit else None
    with _spend("monthly") as view:
        snapshot = view.summary
        monthly_spent = _get_spent("monthly", snapshot)
    # Preserve the legacy zero baseline for an empty profile. If observed
    # requests lack prices, do not claim that the entire limit remains.
    uncertain = snapshot.unpriced > 0 or bool(snapshot.rows and not snapshot.priced)
    remaining = None
    if monthly_limit_f and (not uncertain or monthly_spent >= monthly_limit_f):
        remaining = max(0.0, monthly_limit_f - monthly_spent)
    burn = _calc_burn_rate()
    eta = None if uncertain else _calc_depletion_eta(monthly_limit_f, burn, spent=monthly_spent)
    model_breakdown = _get_model_daily_avg(days=7)
    suggestions = _generate_suggestions(burn, model_breakdown)

    # Trend arrow
    trend_pct = burn["trend_7d_pct"]
    if abs(trend_pct) < 1.0:
        trend_str = "→ flat"
    elif trend_pct > 0:
        trend_str = f"▲ {trend_pct:.1f}% vs last week"
    else:
        trend_str = f"▼ {abs(trend_pct):.1f}% vs last week"

    if raw:
        output = {
            **snapshot.coverage(),
            "monthly_budget_usd": monthly_limit_f,
            "spent_mtd_usd": round(monthly_spent, 4) if not uncertain or snapshot.priced else None,
            "remaining_usd": round(remaining, 4) if remaining is not None else None,
            "burn_rate": {
                "daily_avg_7d": burn["daily_avg_7d"],
                "weekly_avg": burn["weekly_avg"],
                "monthly_projection": burn["monthly_projection"],
            },
            "depletion_eta": eta,
            "trend_7d_pct": trend_pct,
            "suggestions": suggestions,
        }
        print(json.dumps(output, indent=2, allow_nan=False))
        return

    print("TOKENPAK  |  Budget Intelligence")
    print(SEP if unicode_safe() else "-" * 40)
    print()
    print(f"  Source: {snapshot.source} | {snapshot.priced} priced | {snapshot.failed} failed")
    if not snapshot.priced and snapshot.spent_usd is None:
        print("  No usable cost measurements.")
    if snapshot.unpriced:
        print(f"  Incomplete. {snapshot.unpriced} requests have no usable estimate.")
    spent_label = _fmt_cost(monthly_spent) if snapshot.spent_usd is not None else "unavailable"
    if monthly_limit_f:
        print(f"  {'Monthly Budget:':<26}{_fmt_cost(monthly_limit_f)}")
        print(f"  {'Spent (MTD):':<26}{spent_label}")
        remaining_label = (
            _fmt_cost(remaining)
            if remaining is not None and snapshot.spent_usd is not None
            else "unknown"
        )
        print(f"  {'Remaining:':<26}{remaining_label}")
    else:
        print(f"  {'Spent (MTD):':<26}{spent_label}")
        print(f"  {'Monthly Budget:':<26}not set")
    print()
    # Burn rate + ETA
    print(f"  {'Burn Rate:':<26}{_fmt_cost(burn['daily_avg_7d'])}/day")
    if eta and eta.get("days_remaining") is not None:
        print(
            f"  {'Budget Depletion ETA:':<26}{eta['days_remaining']:.1f} days ({eta['eta_date']})"
        )
    elif monthly_limit_f:
        print(f"  {'Budget Depletion ETA:':<26}N/A (insufficient spend data)")
    print()
    if not unicode_safe():
        trend_str = trend_str.replace("→", "-").replace("▲", "up").replace("▼", "down")
    print(f"  {'Trend (7d):':<26}{trend_str}")
    print()
    # Suggestions
    if suggestions:
        print("  Suggestions:")
        for i, s in enumerate(suggestions, 1):
            print(f"  {i}. {display_field(s)}")
    else:
        print("  No suggestions for this period.")
    print()
