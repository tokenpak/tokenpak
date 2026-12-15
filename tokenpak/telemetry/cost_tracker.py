"""TokenPak Cost Tracker — per-request cost logging with SQLite persistence.

Implements:
- Per-request cost recording (model, tokens, cost_usd, timestamp)
- Period summaries: day, week, month, all
- Per-model breakdowns
- Singleton accessor for proxy integration
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from tokenpak import _paths
from tokenpak.core._limits import check_count, check_text


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Return estimated cost in USD for the given model and token counts.

    Delegates to the dynamic model registry — no hardcoded model list.
    """
    from tokenpak.models import get_model_costs

    check_count(prompt_tokens, "prompt_tokens")
    check_count(completion_tokens, "completion_tokens")
    costs = get_model_costs(model)
    return (prompt_tokens * costs["input"] + completion_tokens * costs["output"]) / 1_000_000


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_DDL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS cost_requests (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp        TEXT    NOT NULL,
    model            TEXT    NOT NULL DEFAULT '',
    prompt_tokens    INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd         REAL    NOT NULL DEFAULT 0,
    session_id       TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cost_ts ON cost_requests(timestamp);
CREATE INDEX IF NOT EXISTS idx_cost_model ON cost_requests(model);
"""


# ---------------------------------------------------------------------------
# CostTracker
# ---------------------------------------------------------------------------


class CostTracker:
    """Track per-request LLM cost with SQLite persistence.

    Usage::

        tracker = CostTracker("~/.tokenpak/cost.db")
        cost = tracker.record_request("claude-sonnet-4-5", 1000, 250)
        summary = tracker.get_summary("day")
    """

    def __init__(self, db_path: str | Path | None = ":memory:"):
        if db_path is None:
            from tokenpak.core.paths import get_db_path

            resolved_path = get_db_path("cost.db")
            self._db_path = str(resolved_path)
        elif str(db_path) == ":memory:":
            self._db_path = ":memory:"
        else:
            self._db_path = str(Path(db_path).expanduser())
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        # Different SQLite :memory: connections see different databases. Share
        # one connection and serialize transactions, including reads and close.
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._init_db()

    # -----------------------------------------------------------------------
    # Internal
    # -----------------------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        if self._connection is None:
            self._init_db()
        assert self._connection is not None
        return self._connection

    def _init_db(self) -> None:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(_DDL)
        except sqlite3.Error:
            conn.close()
            raise
        self._connection = conn

    @staticmethod
    def _period_clause(period: str) -> tuple[str, list[str]]:
        """Return (WHERE clause fragment, params) for the given period."""
        today = date.today()
        if period == "day":
            return "date(timestamp) = ?", [today.isoformat()]
        if period == "week":
            since = (today - timedelta(days=6)).isoformat()
            return "date(timestamp) BETWEEN ? AND ?", [since, today.isoformat()]
        if period == "month":
            return "date(timestamp) BETWEEN ? AND ?", [
                today.replace(day=1).isoformat(),
                today.isoformat(),
            ]
        if period == "all":
            return "1=1", []
        raise ValueError("period must be day, week, month or all")

    # -----------------------------------------------------------------------
    # Write
    # -----------------------------------------------------------------------

    def record_request(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        http_status: int = 200,
        session_id: str = "",
        timestamp: Optional[str] = None,
    ) -> float:
        """Record a completed request and return the estimated cost_usd.

        Non-200 responses are recorded at zero estimated cost. This is a
        local estimate, independent of the provider's billing records.
        """
        from datetime import datetime as _dt

        check_text(model, "model")
        check_text(session_id, "session_id")
        if http_status != 200:
            check_count(prompt_tokens, "prompt_tokens")
            check_count(completion_tokens, "completion_tokens")
            cost = 0.0
        else:
            cost = estimate_cost(model, prompt_tokens, completion_tokens)
        ts = timestamp or _dt.now().isoformat(timespec="seconds")
        if timestamp is not None:
            check_text(timestamp, "timestamp")
            try:
                _dt.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("timestamp must be an ISO 8601 date or datetime") from exc

        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO cost_requests
                    (timestamp, model, prompt_tokens, completion_tokens, cost_usd, session_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, model, prompt_tokens, completion_tokens, cost, session_id),
            )
        return cost

    # -----------------------------------------------------------------------
    # Read
    # -----------------------------------------------------------------------

    def get_summary(self, period: str = "day") -> dict[str, Any]:
        """Return summary dict for the given period.

        Returns:
            {
                "period": str,
                "total_requests": int,
                "total_tokens": int,
                "total_cost_usd": float,
                "prompt_tokens": int,
                "completion_tokens": int,
            }
        """
        where, params = self._period_clause(period)
        with self._lock:
            row = (
                self._conn()
                .execute(
                    f"""
                SELECT
                    COUNT(*)                         AS total_requests,
                    COALESCE(SUM(prompt_tokens), 0)  AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cost_usd), 0)       AS total_cost_usd
                FROM cost_requests
                WHERE {where}
                """,
                    params,
                )
                .fetchone()
            )
        return {
            "period": period,
            "total_requests": row["total_requests"],
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "total_tokens": row["prompt_tokens"] + row["completion_tokens"],
            "total_cost_usd": round(float(row["total_cost_usd"]), 6),
        }

    def get_by_model(self, period: str = "day") -> list[dict[str, Any]]:
        """Return per-model breakdown for the given period.

        Returns list of dicts, each with:
            model, requests, prompt_tokens, completion_tokens, total_tokens, cost_usd
        """
        where, params = self._period_clause(period)
        with self._lock:
            rows = (
                self._conn()
                .execute(
                    f"""
                SELECT
                    model,
                    COUNT(*)                              AS requests,
                    COALESCE(SUM(prompt_tokens), 0)       AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0)   AS completion_tokens,
                    COALESCE(SUM(cost_usd), 0)            AS cost_usd
                FROM cost_requests
                WHERE {where}
                GROUP BY model
                ORDER BY cost_usd DESC, model
                """,
                    params,
                )
                .fetchall()
            )
        return [
            {
                "model": r["model"],
                "requests": r["requests"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["prompt_tokens"] + r["completion_tokens"],
                "cost_usd": round(float(r["cost_usd"]), 6),
            }
            for r in rows
        ]

    def close(self) -> None:
        """Release the database. Reuse opens a fresh connection on demand."""
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_tracker: Optional[CostTracker] = None
_tracker_lock = threading.Lock()
_named_trackers: weakref.WeakValueDictionary[str, CostTracker] = weakref.WeakValueDictionary()


def get_cost_tracker(db_path: str | Path | None = None) -> CostTracker:
    """Share the default tracker, keeping explicitly selected databases separate."""
    global _tracker
    with _tracker_lock:
        if db_path is None:
            if _tracker is None:
                _tracker = CostTracker(_paths.write_home() / "cost.db")
            return _tracker
        key = (
            ":memory:" if str(db_path) == ":memory:" else str(Path(db_path).expanduser().resolve())
        )
        tracker = _named_trackers.get(key)
        if tracker is None:
            tracker = CostTracker(key)
            _named_trackers[key] = tracker
        return tracker


__all__ = ["CostTracker", "estimate_cost", "get_cost_tracker"]
