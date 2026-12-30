"""TokenPak Agent Budget Tracker — local cost tracking and budget enforcement.

Implements:
- SQLite-backed spend ledger (actual API cost, not just savings)
- Daily / monthly rollup queries
- Budget limit configuration (YAML)
- Alert threshold checks
- `tokenpak cost` / `tokenpak budget` CLI backend
"""

from __future__ import annotations

__all__ = (
    "BudgetConfig",
    "BudgetStatus",
    "BudgetTracker",
    "SpendRecord",
    "get_budget_tracker",
    "load_budget_config",
    "save_budget_config",
)


import math
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional, TypedDict, cast

from tokenpak.core._ledger_sum import sum_sql, total_sql
from tokenpak.telemetry._budget_settings import (
    decimal_total,
    read_settings,
    settings_path,
    share_reached,
    update_settings,
    validate_settings,
)
from tokenpak.telemetry._spend_report import COLUMNS, period_bounds

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class BudgetConfig:
    """User-configured budget limits."""

    daily_limit_usd: Optional[float] = None
    monthly_limit_usd: Optional[float] = None
    alert_at_percent: float = 80.0  # Alert when this % of budget is consumed
    hard_stop: bool = False  # Preference for clients that enforce budget limits

    def to_dict(self) -> dict[str, float | bool | None]:
        return {
            "daily_limit_usd": self.daily_limit_usd,
            "monthly_limit_usd": self.monthly_limit_usd,
            "alert_at_percent": self.alert_at_percent,
            "hard_stop": self.hard_stop,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BudgetConfig":
        d = validate_settings(d)
        return cls(
            daily_limit_usd=d.get("daily_limit_usd"),
            monthly_limit_usd=d.get("monthly_limit_usd"),
            alert_at_percent=float(d.get("alert_at_percent", 80.0)),
            hard_stop=bool(d.get("hard_stop", False)),
        )


@dataclass
class SpendRecord:
    """One logged spend event."""

    request_id: str
    timestamp: datetime
    model: str
    cost_usd: float
    tokens_input: int = 0
    tokens_output: int = 0
    agent: str = ""


@dataclass
class BudgetStatus:
    """Current budget consumption snapshot."""

    period: str  # "daily" | "monthly"
    limit_usd: float
    spent_usd: float
    remaining_usd: float
    percent_used: float
    alert_triggered: bool
    as_of: datetime

    def to_dict(self) -> dict[str, str | float | bool]:
        return {
            "period": self.period,
            "limit_usd": self.limit_usd,
            "spent_usd": round(self.spent_usd, 4),
            "remaining_usd": round(self.remaining_usd, 4),
            "percent_used": round(self.percent_used, 1),
            "alert_triggered": self.alert_triggered,
            "as_of": self.as_of.isoformat(),
        }


class SpendRow(TypedDict):
    request_id: str
    timestamp: str
    model: str
    cost_usd: float
    tokens_input: int
    tokens_output: int
    agent: str


class ModelSpendSummary(TypedDict):
    model: str
    requests: int
    tokens_input: int
    tokens_output: int
    cost_usd: float


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_DDL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS tp_spend (
    request_id   TEXT NOT NULL,
    timestamp    TEXT NOT NULL,
    model        TEXT NOT NULL DEFAULT '',
    cost_usd     REAL NOT NULL DEFAULT 0,
    tokens_input  INTEGER NOT NULL DEFAULT 0,
    tokens_output INTEGER NOT NULL DEFAULT 0,
    agent        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_spend_ts ON tp_spend(timestamp);
"""

# Uniqueness key: without it, duplicate rows for the same request silently
# inflate spend totals and move budget enforcement. Applied as an additive
# migration; pre-existing duplicate rows are deduped (newest row wins) in
# the same transaction before the unique index is created.
_UNIQUE_INDEX_DDL = "CREATE UNIQUE INDEX IF NOT EXISTS idx_spend_request_id ON tp_spend(request_id)"


class _WindowSpend(TypedDict):
    timestamp: str
    model: str
    cost_usd: float
    agent: str


def _window_rows(
    conn: sqlite3.Connection, start: date, end: date, *, legacy: bool = False
) -> Iterator[_WindowSpend]:
    """Stream only the forecast fields for [start, end) in stored local dates."""
    query = (
        "SELECT timestamp, model, cost_usd, agent FROM tp_spend "
        "WHERE timestamp >= ? AND timestamp < ?"
    )
    if legacy:
        # Match the writer's newest-row migration without modifying old stores.
        query += " AND rowid IN (SELECT MAX(rowid) FROM tp_spend GROUP BY request_id)"
    for timestamp, model, cost, agent in conn.execute(query, (start.isoformat(), end.isoformat())):
        yield {
            "timestamp": timestamp,
            "model": _label(model),
            "cost_usd": float(cost),
            "agent": _label(agent),
        }


def _label(value: object) -> str:
    """Return a legacy BLOB or numeric label as text. A missing label is empty."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def read_spend_window(start: date, end: date) -> Iterator[_WindowSpend]:
    """Read a forecast without initializing a tracker, creating a home or migrating rows."""
    from tokenpak.core.paths import get_db_path
    from tokenpak.telemetry._sqlite_uri import readonly_uri

    path = get_db_path("budget.db")
    if not path.exists():
        return
    with closing(sqlite3.connect(readonly_uri(path), uri=True, timeout=1)) as conn:
        indexes = conn.execute("PRAGMA index_list(tp_spend)")
        legacy = not any(row[1] == "idx_spend_request_id" and row[2] for row in indexes)
        yield from _window_rows(conn, start, end, legacy=legacy)


# ---------------------------------------------------------------------------
# BudgetTracker
# ---------------------------------------------------------------------------


class BudgetTracker:
    """Track actual API spend against configured budget limits.

    Usage::

        tracker = BudgetTracker(db_path="~/.tokenpak/budget.db")
        tracker.record_spend(0.012, request_id="req-001", model="claude-sonnet")
        status = tracker.get_status("daily")
        print(status.to_dict())
    """

    def __init__(
        self,
        config: Optional[BudgetConfig] = None,
        db_path: str = ":memory:",
    ):
        self.config = config or BudgetConfig()
        self._db_path = str(Path(db_path).expanduser()) if db_path != ":memory:" else db_path
        self._local = threading.local()
        self._lock = threading.Lock()
        self._init_db()

    # -----------------------------------------------------------------------
    # DB helpers
    # -----------------------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(self._db_path, check_same_thread=False)
            self._local.conn.row_factory = sqlite3.Row
        return cast(sqlite3.Connection, self._local.conn)

    def _init_db(self) -> None:
        conn = self._conn()
        conn.executescript(_DDL)
        conn.commit()
        self._ensure_unique_request_id(conn)

    @staticmethod
    def _ensure_unique_request_id(conn: sqlite3.Connection) -> None:
        """Create the UNIQUE(request_id) index, deduping legacy rows first.

        Databases written before the uniqueness key existed may contain
        duplicate request_ids; the unique index cannot be created over them.
        Dedupe (keep the newest row per request_id, i.e. max rowid) and
        create the index inside one transaction so a crash mid-migration
        leaves the database unchanged.
        """
        try:
            conn.execute(_UNIQUE_INDEX_DDL)
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            conn.execute(
                """
                DELETE FROM tp_spend
                WHERE rowid NOT IN (
                    SELECT MAX(rowid) FROM tp_spend GROUP BY request_id
                )
                """
            )
            conn.execute(_UNIQUE_INDEX_DDL)
            conn.commit()

    # -----------------------------------------------------------------------
    # Write
    # -----------------------------------------------------------------------

    def record_spend(
        self,
        cost_usd: float,
        *,
        request_id: str = "",
        model: str = "",
        tokens_input: int = 0,
        tokens_output: int = 0,
        agent: str = "",
        timestamp: Optional[datetime] = None,
    ) -> SpendRecord:
        """Record spend for a completed request.

        ``request_id`` is required and must be non-empty: fabricated
        (timestamp-derived) ids collide for same-timestamp requests, and a
        collision under the upsert would silently overwrite another
        request's spend. Re-recording the same ``request_id`` replaces the
        previous row (idempotent upsert) instead of duplicating spend.
        """
        if not request_id:
            raise ValueError(
                "record_spend requires a non-empty request_id; refusing to "
                "fabricate one (fabricated ids collide and corrupt budget totals)"
            )
        try:
            amount = float(cost_usd)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Expected a finite, nonnegative USD amount.") from exc
        if isinstance(cost_usd, bool) or not math.isfinite(amount) or amount < 0:
            raise ValueError("Expected a finite, nonnegative USD amount.")
        cost_usd = amount
        ts = timestamp or datetime.now()
        rid = request_id
        record = SpendRecord(
            request_id=rid,
            timestamp=ts,
            model=model,
            cost_usd=cost_usd,
            tokens_input=tokens_input,
            tokens_output=tokens_output,
            agent=agent,
        )
        with self._lock:
            conn = self._conn()
            conn.execute(
                """
                INSERT OR REPLACE INTO tp_spend
                    (request_id, timestamp, model, cost_usd, tokens_input, tokens_output, agent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (rid, ts.isoformat(), model, cost_usd, tokens_input, tokens_output, agent),
            )
            conn.commit()
        return record

    # -----------------------------------------------------------------------
    # Read
    # -----------------------------------------------------------------------

    @staticmethod
    def _period_filter(period: str | None) -> tuple[str, tuple[str, ...]]:
        if period is None or period not in {"daily", "weekly", "monthly"}:
            return "", ()
        return "timestamp >= ? AND timestamp < ?", period_bounds(period, date.today())

    def total_spent(self, period: str = "daily") -> float:
        """Sum today, the last seven calendar days, month to date, or all time."""
        query = f"SELECT {total_sql('cost_usd')} FROM tp_spend"
        condition, params = self._period_filter(period)
        if condition:
            query += " WHERE " + condition
        return float(self._conn().execute(query, params).fetchone()[0])

    def _spent(self, period: str) -> tuple[float, Decimal | None]:
        """Return ``total_spent`` and the decimal sum of the same rows.

        One statement reads both, so they count the same records. Each amount
        is read as SUM reads it. The decimal sum is ``None`` when one is not
        finite.
        """
        condition, params = self._period_filter(period)
        where = " WHERE " + condition if condition else ""
        total = 0.0
        amounts: list[object] = []
        for row in self._conn().execute(
            f"SELECT 1, {total_sql('cost_usd')} FROM tp_spend{where} "
            f"UNION ALL SELECT 0, CAST(cost_usd AS REAL) FROM tp_spend{where}",
            params * 2,
        ):
            if row[0]:
                total = float(row[1])
            elif row[1] is not None:
                amounts.append(row[1])
        return total, decimal_total(amounts)

    def get_status(self, period: str = "daily") -> Optional[BudgetStatus]:
        """Return BudgetStatus for the period, or None if no limit is configured."""
        field = "daily_limit_usd" if period == "daily" else "monthly_limit_usd"
        if getattr(self.config, field) is None:
            return None
        # Refuse what budget_config.yaml refuses, naming the field, instead of
        # reporting NaN or raising OverflowError for an integer such as 10**400.
        checked = validate_settings(
            {field: getattr(self.config, field), "alert_at_percent": self.config.alert_at_percent}
        )
        limit = checked[field]
        spent, exact = self._spent(period)
        if not math.isfinite(spent):
            raise ValueError("Spend is outside the supported numeric range.")
        remaining = max(0.0, limit - spent)
        pct = spent / limit * 100
        # Decide on the decimal sum: SQLite's float sum of $0.70 + $0.10 is
        # below $0.80, while the amounts recorded are not.
        amount = spent if exact is None else exact
        alert = share_reached(amount, limit, checked["alert_at_percent"])
        return BudgetStatus(
            period=period,
            limit_usd=limit,
            spent_usd=spent,
            remaining_usd=remaining,
            percent_used=pct,
            alert_triggered=alert,
            as_of=datetime.now(),
        )

    def is_budget_exceeded(self) -> bool:
        """Return True if any configured limit is exceeded."""
        for period, limit in [
            ("daily", self.config.daily_limit_usd),
            ("monthly", self.config.monthly_limit_usd),
        ]:
            if limit is not None and self.total_spent(period) >= limit:
                return True
        return False

    def iter_spend_window(self, start: date, end: date) -> Iterator[_WindowSpend]:
        """Stream the forecast inputs for [start, end) without a row limit."""
        return _window_rows(self._conn(), start, end)

    def list_spend(
        self,
        limit: int = 50,
        period: Optional[str] = None,
        model: Optional[str] = None,
        agent: Optional[str] = None,
    ) -> list[SpendRow]:
        """List spend records with optional filters."""
        condition, dates = self._period_filter(period)
        conditions = [condition] if condition else []
        params: list[Any] = list(dates)

        if model:
            conditions.append("model = ?")
            params.append(model)
        if agent:
            conditions.append("agent = ?")
            params.append(agent)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(f"SELECT * FROM tp_spend {where} ORDER BY timestamp DESC LIMIT ?", params)
            .fetchall()
        )
        return [
            {
                "request_id": str(row["request_id"]),
                "timestamp": str(row["timestamp"]),
                "model": str(row["model"]),
                "cost_usd": float(row["cost_usd"]),
                "tokens_input": int(row["tokens_input"]),
                "tokens_output": int(row["tokens_output"]),
                "agent": str(row["agent"]),
            }
            for row in rows
        ]

    def by_model_summary(self, period: Optional[str] = None) -> list[ModelSpendSummary]:
        """Return spend grouped by model."""
        condition, params = self._period_filter(period)
        where = "WHERE " + condition if condition else ""
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT model,
                   COUNT(*) AS requests,
                   {sum_sql("tokens_input", "NULL")} AS tokens_input,
                   {sum_sql("tokens_output", "NULL")} AS tokens_output,
                   {sum_sql("cost_usd", "NULL")} AS cost_usd
            FROM tp_spend {where}
            GROUP BY model
            ORDER BY cost_usd DESC
            """,
                params,
            )
            .fetchall()
        )
        return [
            {
                "model": str(row["model"]),
                "requests": int(row["requests"]),
                "tokens_input": int(row["tokens_input"]),
                "tokens_output": int(row["tokens_output"]),
                "cost_usd": float(row["cost_usd"]),
            }
            for row in rows
        ]

    def export_csv(self, period: Optional[str] = None) -> str:
        """Return CSV string of spend records."""
        import csv
        import io

        from tokenpak.core._csv_cells import _csv_row
        from tokenpak.security.retention_policy import _redact_export_row

        condition, params = self._period_filter(period)
        where = "WHERE " + condition if condition else ""
        rows = self._conn().execute(
            f"SELECT {', '.join(COLUMNS)} FROM tp_spend {where} ORDER BY timestamp DESC, rowid DESC",
            params,
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(COLUMNS)
        writer.writerows(_csv_row(_redact_export_row(dict(row)).values()) for row in rows)
        return buf.getvalue()

    def prune(self, days: int = 90) -> int:
        """Delete spend records older than N days."""
        conn = self._conn()
        cur = conn.execute(
            "DELETE FROM tp_spend WHERE timestamp < datetime('now', ?)", (f"-{days} days",)
        )
        conn.commit()
        return cur.rowcount

    def close(self) -> None:
        if hasattr(self._local, "conn") and self._local.conn:
            self._local.conn.close()
            self._local.conn = None


# ---------------------------------------------------------------------------
# Config persistence
# ---------------------------------------------------------------------------


def load_budget_config() -> BudgetConfig:
    """Read validated limits without creating a configuration or spend ledger."""
    return BudgetConfig.from_dict(read_settings(settings_path()))


def save_budget_config(cfg: BudgetConfig) -> None:
    """Save known settings and preserve fields supplied by other tools."""
    update_settings(settings_path, cfg.to_dict())


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_tracker: Optional[BudgetTracker] = None


def get_budget_tracker() -> BudgetTracker:
    """Return process-level singleton budget tracker.

    The store used to be ``~/.tokenpak/budget.db``, created unconditionally —
    so ``tokenpak cost`` on a fresh install materialised a database in the
    *legacy* home before the user had configured anything, pinning the install
    to a home TokenPak no longer writes to. ``get_db_path`` applies the
    canonical-write / compatibility-read split.
    """
    global _tracker
    if _tracker is None:
        from tokenpak import _paths
        from tokenpak.core.paths import get_db_path

        cfg = load_budget_config()
        db = get_db_path("budget.db")
        _paths.ensure_home()
        db.parent.mkdir(parents=True, exist_ok=True)
        _tracker = BudgetTracker(config=cfg, db_path=str(db))
        # Spend history is the user's own. The enclosing home is 0700, so this
        # is defence in depth rather than an exposure, but a database of what
        # someone spent should not be created at the ambient umask.
        try:
            if db.exists():
                _paths.secure_file(db)
        except Exception:
            pass
    return _tracker
