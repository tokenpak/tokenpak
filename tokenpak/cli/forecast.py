"""TokenPak Cost Forecasting — burn rate analysis and projections.

Provides:
- Daily/weekly/monthly burn rate calculations
- Cost projections based on historical spend
- Week-over-week trend detection
- Per-model and per-activity cost breakdowns
- Budget threshold alerts
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from math import isfinite
from typing import Any, Optional

from tokenpak.telemetry._spend_report import SpendView as _SpendView
from tokenpak.telemetry._spend_report import spend_view as _spend_view
from tokenpak.telemetry.budget import BudgetTracker
from tokenpak.telemetry.budget import read_spend_window as _read_spend_window


class _UnreportableSpend(ValueError):
    """The ledger holds spend that a report cannot show as finite USD amounts."""


@dataclass
class BurnRateAnalysis:
    """Burn rate analysis for a time window."""

    window_days: int
    total_cost: float
    daily_avg: float
    weekly_avg: float
    monthly_projection: float

    # Trend (None if no previous period to compare)
    week_over_week_trend: Optional[float] = None  # % change (-50 to +50, etc.)

    # Breakdown
    by_model: dict[str, float] = field(default_factory=dict)  # model -> cost
    by_activity: dict[str, float] = field(default_factory=dict)  # activity -> cost

    # Data freshness
    data_points: int = 0  # how many records contributed
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    source: Optional[str] = "budget.db"  # None without a monitor.db and spend
    observed_days: Optional[int] = None  # days since the first request, at most the window
    unpriced: int = 0  # requests without a usable cost, not part of the totals
    unpriced_before: int = 0  # the same in the period that the trend compares with

    def __post_init__(self) -> None:
        # Retain the historical runtime tolerance for callers that explicitly
        # pass None while giving ordinary construction independent mappings.
        raw_by_model: object = self.by_model
        raw_by_activity: object = self.by_activity
        if raw_by_model is None:
            self.by_model = {}
        if raw_by_activity is None:
            self.by_activity = {}


def get_burn_rate(
    tracker: BudgetTracker | None = None,
    window_days: int = 7,
) -> BurnRateAnalysis:
    """Compare two consecutive calendar windows in one consistent read.

    The CLI reads the requests that the proxy recorded, or the older spend
    ledger when there are none. It never initializes a writer. SDK callers can
    continue to use an existing tracker, including in memory.
    """
    if window_days < 1:
        raise ValueError("window_days must be positive")
    today = date.today()
    stop = today + timedelta(days=1)
    start = stop - timedelta(days=window_days)
    previous = start - timedelta(days=window_days)
    if tracker is None:
        with _spend_view(2 * window_days, today=today, ledger=False) as view:
            if view.summary.rows:
                return _from_requests(view, previous, start, today, window_days)
            read = "monitor.db" if view.summary.source == "monitor" else None
    source = tracker.iter_spend_window if tracker is not None else _read_spend_window
    boundary = start.isoformat()
    total = prior = Decimal(0)
    models: dict[str, Decimal] = {}
    activities: dict[str, Decimal] = {}
    count = 0
    if tracker is not None:
        read = "budget.db"
    for row in source(previous, stop):
        read = "budget.db"
        if not isfinite(row["cost_usd"]):
            raise _UnreportableSpend(
                "Recorded spend includes an amount that is not a finite number."
            )
        cost = Decimal(str(row["cost_usd"]))
        if row["timestamp"] < boundary:
            prior += cost
            continue
        total += cost
        count += 1
        model = row["model"] or "unknown"
        activity = row["agent"] or "other"
        models[model] = models.get(model, 0) + cost
        activities[activity] = activities.get(activity, 0) + cost

    return _analysis(
        total,
        prior,
        models,
        activities,
        window_days=window_days,
        data_points=count,
        start_date=start,
        end_date=today,
        source=read,
    )


def _from_requests(
    view: _SpendView, previous: date, start: date, today: date, window_days: int
) -> BurnRateAnalysis:
    """The same comparison on the requests that the proxy recorded."""
    boundary = start.isoformat()
    total = prior = Decimal(0)
    models: dict[str, Decimal] = {}
    activities: dict[str, Decimal] = {}
    priced = unpriced = priced_before = unpriced_before = 0
    for row in view.by_day_and_label():
        # The sum of floats can be off in the last digits, and an alert compares it.
        cost = Decimal(str(round(row["cost_usd"], 10)))
        without = row["requests"] - row["priced"] - row["failed"]
        if row["day"] < boundary:
            prior += cost
            priced_before += row["priced"]
            unpriced_before += without
            continue
        unpriced += without
        if not row["priced"]:
            continue
        priced += row["priced"]
        total += cost
        model, activity = row["model"], row["agent"] or "other"
        models[model] = models.get(model, 0) + cost
        activities[activity] = activities.get(activity, 0) + cost
    # A history that starts inside the window says nothing about the days before.
    first = view.first_day() or boundary
    since = max(start, date.fromisoformat(first)) if first > boundary else start
    # Two periods can be compared when both are complete: the first day can be a part
    # of a day, and at most one request in ten has no price.
    comparable = (
        first < previous.isoformat()
        and unpriced * 9 <= priced
        and unpriced_before * 9 <= priced_before
    )
    return _analysis(
        total,
        prior if comparable else Decimal(0),
        models,
        activities,
        window_days=window_days,
        observed_days=(today - since).days + 1,
        data_points=priced,
        start_date=start,
        end_date=today,
        source="monitor.db",
        unpriced=unpriced,
        unpriced_before=unpriced_before,
    )


def _analysis(
    total: Decimal,
    prior: Decimal,
    models: dict[str, Decimal],
    activities: dict[str, Decimal],
    *,
    window_days: int,
    observed_days: Optional[int] = None,
    **fields: Any,
) -> BurnRateAnalysis:
    """Averages and projection over the days that the history covers, or the window."""
    days = observed_days or window_days
    trend = float((total - prior) * 100 / prior) if window_days >= 7 and prior else None
    analysis = BurnRateAnalysis(
        window_days=window_days,
        total_cost=float(total),
        daily_avg=float(total / days),
        weekly_avg=float(total * 7 / days),
        monthly_projection=float(total * 30 / days),
        week_over_week_trend=trend,
        by_model={key: float(value) for key, value in models.items()},
        by_activity={key: float(value) for key, value in activities.items()},
        observed_days=observed_days,
        **fields,
    )
    figures = [
        analysis.total_cost,
        analysis.daily_avg,
        analysis.weekly_avg,
        analysis.monthly_projection,
        *analysis.by_model.values(),
        *analysis.by_activity.values(),
    ]
    if trend is not None:
        figures.append(trend)
    if not all(isfinite(value) for value in figures):
        # Each amount was finite, but a total or projection exceeds a float.
        raise _UnreportableSpend("Recorded spend is too large to report.")
    return analysis


def _calculate_wow_trend(tracker: BudgetTracker, current_window: int = 7) -> Optional[float]:
    """Return percentage change compared with the preceding window of equal length."""
    if current_window < 7:
        return None
    return get_burn_rate(tracker, current_window).week_over_week_trend


def format_burn_rate_display(analysis: BurnRateAnalysis, threshold: Optional[float] = None) -> str:
    """Format burn rate analysis as a nice CLI display.

    Args:
        analysis: BurnRateAnalysis result
        threshold: Optional budget threshold in USD (for alerts)

    Returns:
        Formatted string for console output
    """
    from tokenpak.cli._spend import display_field

    lines = []

    if analysis.data_points == 0:
        lines.append("Burn Rate Analysis")
        lines.append("─" * 40)
        lines.append(f"No spend data available in the last {analysis.window_days} days.")
        if analysis.unpriced:
            lines.append(f"Requests without a usable cost estimate: {analysis.unpriced:,}")
        return "\n".join(lines)

    # Header
    lines.append("Burn Rate Analysis (last {} days)".format(analysis.window_days))
    lines.append("─" * 40)

    # Spend metrics
    lines.append(
        f"Recorded spend:     ${analysis.total_cost:>7.2f} ({analysis.data_points:,} records)"
    )
    lines.append(f"Daily average:      ${analysis.daily_avg:>7.2f}/day")
    lines.append(f"Weekly average:     ${analysis.weekly_avg:>7.2f}/week")
    lines.append(f"Monthly projection: ${analysis.monthly_projection:>7.2f}")
    observed = analysis.observed_days
    if observed is not None and observed < analysis.window_days:
        days = "1 day" if observed == 1 else f"{observed} days"
        lines.append(f"Based on {days} of history.")
    if analysis.unpriced:
        lines.append(f"Incomplete. Requests without a usable cost estimate: {analysis.unpriced:,}")

    # Alert if over threshold
    if threshold is not None and analysis.monthly_projection > threshold:
        over = f"${analysis.monthly_projection - threshold:.2f}"
        # A real overage below half a cent must not read as zero.
        lines.append(f"⚠️  Over budget: +{'<$0.01' if over == '$0.00' else over}")

    # Trend
    if analysis.week_over_week_trend is not None:
        trend = analysis.week_over_week_trend
        arrow = "→" if trend == 0 else ("↑" if trend > 0 else "↓")
        lines.append(
            f"Growth trend:    {arrow}{abs(trend):>6.1f}% vs prior {analysis.window_days} days"
        )
        if analysis.unpriced_before:
            lines.append(
                f"  The prior days have {analysis.unpriced_before:,} without a cost estimate."
            )

    # Model breakdown (top 3)
    if analysis.by_model:
        lines.append("")
        lines.append("Top cost drivers (by model):")
        sorted_models = sorted(analysis.by_model.items(), key=lambda x: x[1], reverse=True)
        total = sum(analysis.by_model.values())
        for model, cost in sorted_models[:3]:
            pct = (cost / total * 100) if total > 0 else 0
            lines.append(f"  {display_field(model):<35} ${cost:>7.2f} ({pct:>5.1f}%)")

    # Activity breakdown
    if set(analysis.by_activity) - {"other"}:
        lines.append("")
        lines.append("Cost breakdown by activity:")
        total = sum(analysis.by_activity.values())
        ranked = sorted(analysis.by_activity.items(), key=lambda x: x[1], reverse=True)
        for activity, cost in ranked[:10]:
            pct = (cost / total * 100) if total > 0 else 0
            lines.append(f"  {display_field(activity):<35} ${cost:>7.2f} ({pct:>5.1f}%)")
        if len(ranked) > 10:
            lines.append(f"  ... and {len(ranked) - 10} more (--json shows all)")

    return "\n".join(lines)
