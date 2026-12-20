# SPDX-License-Identifier: Apache-2.0
"""Internal readers for interpreting monitor metadata and provider totals."""

from __future__ import annotations

import math
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from tokenpak.core._ledger_rows import ANSWERED, is_answered
from tokenpak.services.providers._registry import get_input_tokens_include_cache

USAGE_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "provider_input_tokens",
    "provider_output_tokens",
    "provider_cache_read_tokens",
    "provider_cache_creation_tokens",
    "provider_usage_source",
    "provider_usage_provider",
)

#: How long the provider keeps the tokens written to its cache. Parts of
#: ``cache_creation_tokens``, for a provider that tells.
LIFETIME_COLUMNS = (
    "cache_creation_ephemeral_5m_tokens",
    "cache_creation_ephemeral_1h_tokens",
)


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
                "compressed_tokens",
                "guard_reservation_id",
                "estimated_cost",
                "cost_basis",
                "proxy_overhead_ms",
                "proxy_compressed_tokens",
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


def count(value: object) -> int | None:
    """Accept non-negative SQLite integer counts, including zero."""
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    return None


def measurement(value: object) -> float | None:
    """A finite, non-negative SQLite measurement, or no observation."""
    if isinstance(value, (float, int)) and not isinstance(value, bool) and value >= 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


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


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    input_source: str
    output_source: str
    uncached_input: int | None

    @property
    def complete_input(self) -> int | None:
        if (
            self.uncached_input is None
            or self.cache_read_tokens is None
            or self.cache_creation_tokens is None
        ):
            return None
        return self.uncached_input + self.cache_read_tokens + self.cache_creation_tokens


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


def recorded_usage(row: Mapping[str, object]) -> Usage:
    """Follow the provider registry's cache semantics for observed usage only."""
    observed = row.get("provider_usage_source") == "provider_usage_object"
    provider = row.get("provider_usage_provider")
    inclusive = (
        get_input_tokens_include_cache(provider) if observed and isinstance(provider, str) else None
    )

    def tokens(name: str) -> int | None:
        value = row.get("provider_" + name) if observed else None
        return count(value if value is not None else row.get(name))

    read = tokens("cache_read_tokens")
    write = tokens("cache_creation_tokens")
    output = tokens("output_tokens")
    out_source = (
        "provider" if observed and row.get("provider_output_tokens") is not None else "monitor"
    )

    source = "monitor"
    total = count(row.get("input_tokens"))
    if inclusive is not None and row.get("provider_input_tokens") is not None:
        source = "provider"
        total = count(row.get("provider_input_tokens"))
        if total is not None:
            if inclusive:
                if (read or 0) + (write or 0) > total:
                    total = None  # internally inconsistent provider observation
            elif read is not None and write is not None:
                total += read + write
            else:
                total = None
    # Monitor writers stored the full input in input_tokens, so subtract the
    # cache counts once. A provider total includes the cache counts. The
    # recorded input can be a message-text estimate, smaller than the
    # provider's cache counts for the system prompt and tools; a row whose
    # cache counts exceed its total keeps the separate-count fallback, in
    # which its input counts as uncached.
    uncached = None
    if total is not None and read is not None and write is not None:
        uncached = total - read - write if read + write <= total else total
    elif not row.get("provider_usage_source") and not provider:
        uncached = total
    return Usage(total, output, read, write, source, out_source, uncached)
