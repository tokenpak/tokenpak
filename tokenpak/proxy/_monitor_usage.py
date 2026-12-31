# SPDX-License-Identifier: Apache-2.0
"""Internal readers for interpreting monitor metadata and provider totals."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import tokenpak.services.providers._registry  # noqa: F401  # registers each usage parser
from tokenpak.core._ledger_rows import ANSWERED, is_answered
from tokenpak.core._usage_facts import (
    LIFETIME_COLUMNS,
    REMOVED_COLUMNS,
    USAGE_COLUMNS,
    Usage,
    count,
    measurement,
    recorded_usage,
    removed_tokens,
)

__all__ = [
    "LIFETIME_COLUMNS",
    "REMOVED_COLUMNS",
    "USAGE_COLUMNS",
    "InputMix",
    "Usage",
    "answered",
    "count",
    "estimated_cost",
    "history_db",
    "history_select",
    "measurement",
    "metadata_rows",
    "recorded_usage",
    "removed_tokens",
]


def history_db(selected: Path | None) -> Path | None:
    """Keep a damaged default ledger apart from a fresh installation.

    ``selected`` is the shared resolver's answer, which skips every database
    it cannot use. When it found none, return the first default candidate
    that exists anyway (corrupt, unreadable, empty or without a ``requests``
    table), so a local report fails with a read error instead of reporting
    no history. ``None`` means that no candidate exists.
    """
    if selected is not None:
        return selected
    from tokenpak import _paths

    for candidate in _paths._monitor_db_candidates():
        try:
            os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            pass  # present, but not even its metadata can be read
        return candidate
    return None


def history_select(available: set[str], *, reroute: bool = False) -> str:
    """Build a projection from fixed metadata names, never arbitrary schema text."""
    allowed = (
        (
            "timestamp",
            "session_id",
            "model",
            "input_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "ttl_attribution",
            "is_subagent",
        )
        if reroute
        else ("status_code", "ttfb_ms", "latency_ms", "stream_duration_ms", *USAGE_COLUMNS)
    )
    fields = ", ".join(name for name in allowed if name in available)
    return " ".join(("SELECT", fields or "1", "FROM requests"))


def answered(available: set[str]) -> str:
    """The condition that leaves refused requests out, where the ledger can tell."""
    return f" AND {ANSWERED}" if "status_code" in available else ""


def metadata_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[str, ...],
    *,
    model: str | None = None,
    session_id: str | None = None,
    cutoff: str | None = None,
    before: str | None = None,
    latest: int | None = None,
) -> sqlite3.Cursor | tuple[()]:
    """Project fixed metadata columns, never request content, even on old schemas."""
    event_columns = ("timestamp", "model", "session_id", "event_type", "estimated_lost_savings_usd")
    source, allowed = {
        "requests": (
            "FROM requests",
            (
                "id",
                "timestamp",
                "model",
                "session_id",
                "status_code",
                "latency_ms",
                "ttfb_ms",
                "stream_duration_ms",
                "guard_reservation_id",
                "estimated_cost",
                "cost_basis",
                "proxy_overhead_ms",
                *REMOVED_COLUMNS,
                *USAGE_COLUMNS,
                *LIFETIME_COLUMNS,
            ),
        ),
        "cache_invalidations": ("FROM cache_invalidations", event_columns),
        "cache_invalidator_events": ("FROM cache_invalidator_events", event_columns),
    }[table]
    # SQLite matches column names without regard to case; so must this check.
    available = {
        str(r[1]).lower() for r in conn.execute("SELECT * FROM pragma_table_info(?)", (table,))
    }
    if table == "requests" and not {"model", "timestamp"}.intersection(available):
        raise ValueError("Expected a TokenPak requests table")
    # Alias each column, so rows use the lower-case names whatever the schema declares.
    selected = ", ".join(f"{c} AS {c}" for c in allowed if c in columns and c in available)
    if not selected:
        return ()
    filters = []
    params: list[str | int] = []
    for key, value in (("model", model), ("session_id", session_id)):
        if value is not None:
            if key not in available:
                return ()  # a filter must never silently widen to all sessions/models
            filters.append(key + " = ?")
            params.append(value)
    for bound, operator in ((cutoff, ">="), (before, "<")):
        if bound is not None:
            if "timestamp" not in available:
                return ()
            filters.append("timestamp " + operator + " ?")
            params.append(bound)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    sql = " ".join(("SELECT", selected, source)) + where
    if latest is not None:
        if type(latest) is not int or not 1 <= latest <= 100:
            raise ValueError("expected 1 to 100 requests")
        # The monitor's INTEGER PRIMARY KEY aliases rowid. Respect insertion
        # order even across clock changes or simultaneous completions.
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(latest)
    return conn.execute(sql, params)


def estimated_cost(row: Mapping[str, object]) -> float | None:
    """Exclude subscription, failed and unknown-basis placeholders."""
    if not is_answered(row.get("status_code")):
        return None
    if row.get("cost_basis") not in (
        None,
        "",
        "provider_usage_rate_estimate",
        "mixed_usage_rate_estimate",
        "local_usage_rate_estimate",
    ):
        return None
    return measurement(row.get("estimated_cost"))


@dataclass(slots=True)
class InputMix:
    """Use the same complete records for the numerator and denominator."""

    reads: int = 0
    writes: int = 0
    total: int = 0
    samples: int = 0

    def add(self, usage: Usage) -> None:
        total = usage.complete_input
        if total:
            self.reads += usage.cache_read_tokens or 0
            self.writes += usage.cache_creation_tokens or 0
            self.total += total
            self.samples += 1

    @property
    def share(self) -> float | None:
        return round(self.reads / self.total, 4) if self.total else None

    def breakdown(self) -> dict[str, int]:
        return {
            "cache_read_tokens": self.reads,
            "cache_creation_tokens": self.writes,
            "uncached_input_tokens": self.total - self.reads - self.writes,
        }
