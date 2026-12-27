# SPDX-License-Identifier: Apache-2.0
"""Present CLI spend reports without opening a writer or adding overlapping stores."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Iterator

from tokenpak.cli.exit_codes import EXIT_CORRUPT_STATE
from tokenpak.telemetry._budget_settings import BudgetSettingsError, compare_share
from tokenpak.telemetry._spend_report import COLUMNS, PeriodSpend, SpendView, spend_view
from tokenpak.telemetry.budget import load_budget_config


@contextmanager
def reporting(machine: bool) -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, ValueError, OverflowError, OSError) as exc:
        if isinstance(exc, BrokenPipeError):
            raise
        if isinstance(exc, BudgetSettingsError):
            message = f"Check budget_config.yaml. {exc}"
        else:
            message = "Cannot read spend records. Check the selected home and database."
        if machine:
            print(json.dumps({"available": False, "error": message}))
        else:
            print(message, file=sys.stderr)
        raise SystemExit(EXIT_CORRUPT_STATE) from exc


def _budgets(today: date, selected: str = "", active: SpendView | None = None) -> dict[str, Any]:
    cfg = load_budget_config()
    result: dict[str, Any] = {"daily": None, "monthly": None}
    for period, limit in (("daily", cfg.daily_limit_usd), ("monthly", cfg.monthly_limit_usd)):
        if limit is None:
            continue
        if selected == period and active is not None:
            totals, exact = active.summary, active.exact_total()
        else:
            with spend_view(period, today=today) as view:
                totals, exact = view.summary, view.exact_total()
        spent = totals.spent_usd
        remaining = percent = alert = None
        if spent is not None:
            if not totals.unpriced or spent >= limit:
                remaining = round(max(0.0, limit - spent), 6)
            ratio = spent / limit * 100
            if math.isfinite(ratio):
                percent = round(ratio, 1)
            # Decide inclusive thresholds on the decimal amounts, never on the
            # rounded or binary float ratio or float sum shown beside them.
            amount = spent if exact is None else exact
            reached = compare_share(amount, limit, cfg.alert_at_percent)
            valid = compare_share(0, limit, cfg.alert_at_percent) is not None
            if reached is None and amount < 0 and valid:
                # Ledger corrections alone can total below zero, which is below
                # any threshold that a valid limit and percentage define.
                reached = -1
            if reached is not None and reached >= 0:
                alert = True
            elif reached is not None and not totals.unpriced:
                alert = False
        result[period] = {
            **totals.coverage(),
            "period": period,
            "limit_usd": limit,
            "spent_usd": spent,
            "remaining_usd": remaining,
            "percent_used": percent,
            "alert_at_percent": cfg.alert_at_percent,
            "alert_triggered": alert,
            "hard_stop": cfg.hard_stop,
            "as_of": datetime.now().isoformat(),
        }
    return result


def _show_budgets(budget: dict[str, Any]) -> None:
    for name, entry in budget.items():
        if entry is None:
            continue
        amount = entry["spent_usd"]
        label = "unavailable" if amount is None else f"${amount:.4f}"
        percent = entry["percent_used"]
        used = f" ({percent:.1f}%)" if percent is not None else ""
        alert = " ALERT" if entry["alert_triggered"] else ""
        print(f"  {name.capitalize()} budget{alert}: {label} / ${entry['limit_usd']:.2f}{used}")
        remaining = entry["remaining_usd"]
        if remaining is not None:
            print(f"    ${remaining:.4f} remaining")
        if percent is not None:
            filled = int(min(100.0, max(0.0, percent)) * 0.3)
            print(f"    [{'#' * filled}{'-' * (30 - filled)}]")
        print(f"    Source: {entry['source']} | Alert at {entry['alert_at_percent']:g}%")
        if entry["unpriced"]:
            print(f"    Incomplete. {entry['unpriced']} records have no usable estimate.")
        if entry["hard_stop"]:
            print("    Hard-stop preference saved. Verify enforcement in your client.")


def budget_status(args: argparse.Namespace) -> None:
    machine = getattr(args, "as_json", False)
    with reporting(machine):
        budget = _budgets(date.today())
        if machine:
            print(json.dumps({"section": "budget", **budget}, allow_nan=False))
        elif any(budget.values()):
            _show_budgets(budget)
        else:
            print("No budget limits configured. Use `tokenpak budget set --daily N` to set one.")


def budget_history(args: argparse.Namespace) -> None:
    period = "monthly" if args.month else "daily"
    machine = getattr(args, "as_json", False)
    with reporting(machine), spend_view(period) as view:
        rows = list(view.entries(args.limit))
        if machine:
            print(
                json.dumps(
                    {
                        "section": "budget_history",
                        "period": period,
                        **view.summary.coverage(),
                        "records_returned": len(rows),
                        "entries": rows,
                    },
                    allow_nan=False,
                )
            )
            return
        _coverage(view.summary)
        if not rows:
            print("No priced spend records found.")
            return
        print(f"{'TIMESTAMP':<22} {'MODEL':<25} {'COST':>10} {'TOKENS_IN':>10} {'TOKENS_OUT':>10}")
        for row in rows:
            print(
                f"{display_field(row['timestamp'][:19]):<22} {display_field(row['model']):<25} ${row['cost_usd']:>9.4f} "
                f"{_tokens(row['tokens_input']):>10} {_tokens(row['tokens_output']):>10}"
            )


def _coverage(summary: PeriodSpend) -> None:
    print(f"  Source: {summary.source} | {summary.priced} priced | {summary.failed} failed")
    if summary.unpriced:
        print(f"  Incomplete. {summary.unpriced} records have no usable estimate.")


def display_field(value: str) -> str:
    """Render untrusted labels on one line, even on a legacy console."""
    if not value.isprintable():
        value = "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in value)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return value.encode(encoding, "backslashreplace").decode(encoding)


def _tokens(value: int | None) -> str:
    return f"{value:,}" if value is not None else "-"


def _export_cell(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _csv(rows: Iterator[dict[str, Any]], columns: tuple[str, ...] = COLUMNS) -> None:
    from tokenpak.proxy._retention_policy import _redact_export_row

    # Use UTF-8 on redirected legacy Windows streams without changing console settings.
    stream = io.StringIO()
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(columns)
    buffer = getattr(sys.stdout, "buffer", None)

    def flush() -> None:
        if buffer is not None and not sys.stdout.isatty():
            buffer.write(stream.getvalue().encode("utf-8"))
        else:
            sys.stdout.write(stream.getvalue())
        stream.seek(0)
        stream.truncate()

    for row in map(_redact_export_row, rows):
        writer.writerow(_export_cell(row[key]) for key in columns)
        if stream.tell() >= 65536:
            flush()
    flush()


def _session(stats: dict[str, object] | None) -> dict[str, Any] | None:
    session = stats.get("session") if stats else None
    if not isinstance(session, dict):
        return None

    def number(field: str) -> float:
        value = session.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return 0.0
        try:
            amount = float(value)
        except OverflowError:
            return 0.0
        return amount if math.isfinite(amount) and amount > 0 else 0.0

    cost = number("cost")
    saved = number("saved_tokens")
    if not cost and not saved:
        return None
    return {
        "cost_usd": cost,
        "cost_saved_usd": number("cost_saved") or None,
        "saved_tokens": int(saved) if saved.is_integer() and saved else None,
    }


def cost(args: argparse.Namespace, stats: dict[str, object] | None = None) -> None:
    period = "monthly" if args.month else ("weekly" if args.week else "daily")
    today = date.today()
    machine = getattr(args, "as_json", False)
    with reporting(machine), spend_view(period, today=today) as view:
        totals = view.summary
        base = {"section": "cost", "period": period, **totals.coverage()}
        amount = totals.spent_usd
        if args.export_csv:
            if args.by_model:
                _csv(
                    iter(view.by_model()),
                    ("model", "requests", "tokens_input", "tokens_output", "cost_usd"),
                )
            else:
                _csv(view.entries())
            if totals.unpriced:
                print(f"Omitted {totals.unpriced} unpriced records.", file=sys.stderr)
            return
        if args.by_model:
            models = view.by_model()
            if machine:
                print(
                    json.dumps(
                        {
                            **base,
                            "by_model": models,
                            "total_cost_usd": amount if totals.rows else 0.0,
                        },
                        allow_nan=False,
                    )
                )
                return
            _coverage(totals)
            if not models:
                print(f"No priced spend recorded for {period} period.")
                return
            print(f"{'MODEL':<30} {'REQUESTS':>9} {'INPUT':>9} {'OUTPUT':>9} {'COST':>10}")
            for row in models:
                print(
                    f"{display_field(row['model']):<30} {row['requests']:>9} "
                    f"{_tokens(row['tokens_input']):>9} {_tokens(row['tokens_output']):>9} "
                    f"${row['cost_usd']:>9.4f}"
                )
            print(f"\nTotal: ${amount:.4f}")
            return
        budget = _budgets(today, period, view)
        live = _session(stats)
        if machine:
            print(
                json.dumps(
                    {
                        **base,
                        "spent_usd": amount,
                        "live_session": live,
                        "budget": budget,
                    },
                    allow_nan=False,
                )
            )
            return

        label = {"daily": "Today", "weekly": "This week", "monthly": "This month"}[period]
        print(f"TokenPak Cost Summary - {label}")
        if amount is None:
            message = "no usable cost estimates" if totals.rows else "no measurements yet"
            print(f"  Spent:  {message}")
        elif not amount:
            print("  Spent:  $0.0000  (measured)")
        else:
            suffix = " (priced records only)" if totals.unpriced else ""
            print(f"  Spent:  ${amount:.4f}{suffix}")
        _coverage(totals)
        if live:
            print(f"\n  Live session (proxy): ${live['cost_usd']:.4f}")
            if live["cost_saved_usd"]:
                print(f"    Cost saved: ${live['cost_saved_usd']:.4f}")
            if live["saved_tokens"]:
                print(f"    Tokens saved: {live['saved_tokens']:,}")
        _show_budgets(budget)
