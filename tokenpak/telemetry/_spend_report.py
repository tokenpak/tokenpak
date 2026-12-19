# SPDX-License-Identifier: Apache-2.0
"""One read-only period view for CLI cost, budget, history and exports."""

from __future__ import annotations

import math
import os
import sqlite3
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from tokenpak import _paths
from tokenpak.core.paths import get_db_path
from tokenpak.telemetry._budget_settings import decimal_total

COLUMNS = ("request_id", "timestamp", "model", "cost_usd", "tokens_input", "tokens_output", "agent")


def _amount(value: object) -> float:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    raise ValueError("Spend is outside the supported numeric range.")


@dataclass(frozen=True)
class PeriodSpend:
    source: str = "none"
    rows: int = 0
    priced: int = 0
    failed: int = 0
    spent_usd: float | None = None

    @property
    def unpriced(self) -> int:
        return self.rows - self.priced - self.failed

    def coverage(self) -> dict[str, object]:
        return {
            "source": self.source,
            "available": self.spent_usd is not None,
            "complete": self.spent_usd is not None and self.unpriced == 0,
            "records": self.rows,
            "priced": self.priced,
            "unpriced": self.unpriced,
            "failed": self.failed,
        }


@dataclass
class SpendView:
    """Only valid inside the read transaction opened by spend_view."""

    summary: PeriodSpend
    _connection: sqlite3.Connection | None = None
    _query: str = ""
    _bounds: tuple[str | float, ...] = ()

    def _rows(self, select: str, suffix: str, *params: int) -> Iterator[sqlite3.Row]:
        if self._connection is None:
            return
        # All identifiers and projections are fixed below. Bind dates and limits.
        yield from self._connection.execute(
            f"SELECT {select} FROM ({self._query}) {suffix}", (*self._bounds, *params)
        )

    def entries(self, limit: int = -1) -> Iterator[dict[str, Any]]:
        for row in self._rows(
            ", ".join(COLUMNS),
            "WHERE cost_usd IS NOT NULL ORDER BY timestamp DESC, sequence DESC LIMIT ?",
            limit,
        ):
            yield dict(row)

    def by_model(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "model, COUNT(*) AS requests, SUM(tokens_input) AS tokens_input, "
            "SUM(tokens_output) AS tokens_output, TOTAL(cost_usd) AS cost_usd",
            "WHERE cost_usd IS NOT NULL GROUP BY model ORDER BY cost_usd DESC, model",
        )
        return [dict(row) for row in rows]

    def exact_total(self) -> Decimal | None:
        """The decimal sum of the priced records, for threshold decisions.

        Reports show ``summary.spent_usd``, SQLite's float sum of the same
        records in the same snapshot.
        """
        if not self.summary.priced:
            return None
        return decimal_total(row[0] for row in self._rows("cost_usd", "WHERE cost_usd IS NOT NULL"))

    def by_day(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "substr(timestamp,1,10) AS day, COUNT(*) AS requests, TOTAL(cost_usd) AS cost_usd",
            "WHERE cost_usd IS NOT NULL GROUP BY day ORDER BY day",
        )
        return [dict(row) for row in rows]

    def by_day_and_label(self) -> list[dict[str, Any]]:
        """Records, priced records, failed records and cost per day, model and agent."""
        rows = self._rows(
            "substr(timestamp,1,10) AS day, model, agent, COUNT(*) AS requests, "
            "COUNT(cost_usd) AS priced, SUM(failed) AS failed, TOTAL(cost_usd) AS cost_usd",
            "GROUP BY day, model, agent ORDER BY day",
        )
        return [dict(row) for row in rows]

    def first_day(self) -> str | None:
        """The day of the oldest record in this store, also when it is before the period."""
        if self._connection is None:
            return None
        largest, _, stop = self._bounds
        (first,) = self._connection.execute(
            f"SELECT MIN(date(substr(timestamp,1,10))) FROM ({self._query})", (largest, "", stop)
        ).fetchone()
        return first


def period_bounds(period: str | int, today: date) -> tuple[str, str]:
    if period == "monthly":
        start = today.replace(day=1)
    elif period == "daily":
        start = today
    elif period == "weekly":
        start = today - timedelta(days=6)
    elif type(period) is int and 1 <= period <= today.toordinal():
        start = today - timedelta(days=period - 1)
    else:
        raise ValueError("Invalid spend period.")
    return start.isoformat(), (today + timedelta(days=1)).isoformat()


def _query(conn: sqlite3.Connection, source: str) -> str:
    monitor = source == "monitor"
    table = "requests" if monitor else "tp_spend"
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if "timestamp" not in columns:
        raise ValueError(f"Expected a timestamp in {table}.")

    def column(name: str, fallback: str = "NULL") -> str:
        return name if name in columns else fallback

    def text_column(name: str, default: str = "''") -> str:
        if name not in columns:
            return default
        return f"CASE WHEN typeof({name}) = 'text' AND trim({name}) <> '' THEN {name} ELSE {default} END"

    def tokens(name: str) -> str:
        if name not in columns:
            return "NULL"
        return f"CASE WHEN typeof({name}) = 'integer' AND {name} >= 0 THEN {name} END"

    amount = column("estimated_cost" if monitor else "cost_usd")
    # A monitor estimate is never negative. A ledger written by 1.35.0 can hold
    # a negative correction, which its readers added; keep any finite amount.
    bounded = f"{amount} BETWEEN 0 AND ?"
    if not monitor:
        bounded = f"({bounded} OR ({amount} < 0 AND {amount} > -9e999))"
    usable = [f"typeof({amount}) IN ('integer','real')", bounded]
    failed = "0"
    if monitor and "status_code" in columns:
        usable.append("typeof(status_code) = 'integer' AND status_code BETWEEN 200 AND 299")
        failed = (
            "CASE WHEN typeof(status_code) = 'integer' AND status_code BETWEEN 300 AND 599 "
            "THEN 1 ELSE 0 END"
        )
    if monitor and "cost_basis" in columns:
        usable.append(
            "(cost_basis IS NULL OR cost_basis IN ('', 'provider_usage_rate_estimate', "
            "'mixed_usage_rate_estimate', 'local_usage_rate_estimate'))"
        )
    # Older ledgers can contain repeated IDs. Match the writer's newest-row
    # migration without changing the file, even when a correction changed dates.
    latest = ""
    if not monitor and "request_id" in columns:
        if not any(
            r[1] == "idx_spend_request_id" and r[2]
            for r in conn.execute("PRAGMA index_list(tp_spend)")
        ):
            latest = " AND rowid IN (SELECT MAX(rowid) FROM tp_spend GROUP BY request_id)"
    ident = column("request_id", column("id", "''"))
    return f"""
        SELECT {column("id", "rowid")} AS sequence, CAST({ident} AS TEXT) AS request_id, timestamp,
               {text_column("model", "'unknown'")} AS model,
               CASE WHEN {" AND ".join(usable)} THEN CAST({amount} AS REAL) END AS cost_usd,
               {tokens("input_tokens" if monitor else "tokens_input")} AS tokens_input,
               {tokens("output_tokens" if monitor else "tokens_output")} AS tokens_output,
               {text_column("agent_id" if monitor else "agent")} AS agent,
               {failed} AS failed
        FROM {table}
        WHERE timestamp >= ? AND timestamp < ? AND date(substr(timestamp, 1, 10)) IS NOT NULL {latest}
    """


def report_monitor_path() -> Path:
    """Resolve at each call, including an override for a file yet to be created."""
    # The proxy writer appends to the first valid candidate, even when an
    # override names a missing file. A scoped home lists no other profile.
    active = _paths.monitor_db(mode="read")
    if active is not None:
        return active
    candidates = _paths._monitor_db_candidates()
    if any(
        os.environ.get(name, "").strip()
        for name in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_HOME")
    ):
        # A different profile's existing monitor must not override the selection.
        return candidates[0]
    # Surface an unreadable store instead of silently reporting a fresh profile.
    return next((path for path in candidates if path.is_file()), candidates[0])


@contextmanager
def spend_view(
    period: str | int,
    *,
    today: date | None = None,
    monitor: Path | None = None,
    ledger: bool = True,
) -> Iterator[SpendView]:
    """Choose one store per window, keeping totals and detail on one snapshot.

    Any in-period monitor activity takes precedence, including unpriced
    requests. Fall back to the spend ledger only when the monitor has no
    records in the window. Never add the two overlapping histories.
    ``ledger=False`` reads the monitor only.
    """
    # Older SQLite versions can round the decimal literal for DBL_MAX to infinity.
    # Bind the exact binary value so invalid amounts cannot poison the sum.
    bounds = (sys.float_info.max, *period_bounds(period, today or date.today()))
    primary = monitor if monitor is not None else report_monitor_path()
    empty = SpendView(PeriodSpend())
    with ExitStack() as stack:
        stores = [("monitor", primary)]
        if ledger:
            stores.append(("budget", get_db_path("budget.db")))
        for source, path in stores:
            if path is None or not path.is_file():
                continue
            conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
            stack.callback(conn.close)
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            if (
                source == "monitor"
                and not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'requests'"
                ).fetchone()
            ):
                # An empty file or a database without requests holds no monitor
                # records, so the ledger can still answer. A damaged file still raises here.
                continue
            sql = _query(conn, source)
            rows, priced, failed, amount = conn.execute(
                "SELECT COUNT(*), COUNT(cost_usd), COALESCE(SUM(failed),0), TOTAL(cost_usd) "
                f"FROM ({sql})",
                bounds,
            ).fetchone()
            if rows:
                summary = PeriodSpend(
                    source, rows, priced, failed, _amount(amount) if priced else None
                )
                yield SpendView(summary, conn, sql, bounds)
                return
            if source == "monitor":
                empty = SpendView(PeriodSpend("monitor", spent_usd=0.0))
        yield empty
