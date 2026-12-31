# SPDX-License-Identifier: Apache-2.0
"""Session-cumulative cost lookup for the spend guard.

The single-request estimator (estimator.py) catches *runaway-prompt* spikes
(e.g. a 1.2M-token request landing at once). But the historical spike on
2026-05-07 09:28-10:56 was death-by-1000-cuts: 384 requests, none above
$1.25 individually, totalling $99.67 in 88 minutes.

To catch that pattern we need session-cumulative awareness. This module
reads the proxy's existing ``~/.tokenpak/monitor.db`` (the wire-side cost
log) and returns the running cost for the given session within a sliding
window. The policy engine adds this to the per-request projection.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from tokenpak import _paths
from tokenpak.core._ledger_time import local_cutoff
from tokenpak.core.reasoning import REASONING_EFFORTS
from tokenpak.telemetry._sqlite_uri import readonly_uri

from .contracts import _usd

_log = logging.getLogger(__name__)

# How long the session cap waits for a program that locks the ledger.
_LOCK_WAIT_SEC = 2.0


_SESSION_LEDGER_COLUMNS = (
    "id",
    "timestamp",
    "model",
    "input_tokens",
    "output_tokens",
    "estimated_cost",
    "status_code",
    "cache_read_tokens",
    "cache_creation_tokens",
    "ttl_attribution",
    "session_id",
    "agent_id",
    "reasoning_effort",
    "reasoning_effort_source",
    "reasoning_effort_raw",
    "provider_usage_ref",
    "provider_usage_provider",
    "provider_input_tokens",
    "provider_output_tokens",
    "provider_cache_read_tokens",
    "provider_cache_creation_tokens",
    "provider_usage_source",
    "provider_usage_confidence",
    "cost_basis",
    "pricing_source",
    "started_at",
    "ttfb_ms",
    "stream_duration_ms",
    "stream_mode",
    "is_subagent",
)

_OPTIONAL_SESSION_LEDGER_COLUMNS = frozenset(
    {"reasoning_effort_source", "reasoning_effort_raw", "is_subagent"}
)


@dataclass(frozen=True)
class _SessionLedgerRow:
    """One completed monitor-ledger request used by session economics.

    Values intentionally retain SQLite nullability.  The economics engine,
    rather than this storage adapter, decides whether a nullable series is
    observed, unavailable, or erroneous.
    """

    id: int
    timestamp: object
    model: object
    input_tokens: object
    output_tokens: object
    estimated_cost: object
    status_code: object
    cache_read_tokens: object
    cache_creation_tokens: object
    ttl_attribution: object
    session_id: object
    agent_id: object
    reasoning_effort: object
    reasoning_effort_source: object
    reasoning_effort_raw: object
    provider_usage_ref: object
    provider_usage_provider: object
    provider_input_tokens: object
    provider_output_tokens: object
    provider_cache_read_tokens: object
    provider_cache_creation_tokens: object
    provider_usage_source: object
    provider_usage_confidence: object
    cost_basis: object
    pricing_source: object
    started_at: object
    ttfb_ms: object
    stream_duration_ms: object
    stream_mode: object
    is_subagent: object = None


@dataclass(frozen=True)
class _SessionLedgerRead:
    """Truth-preserving outcome of a completed-session ledger read."""

    state: str
    rows: tuple[_SessionLedgerRow, ...] = ()
    reason: str = ""


def _reasoning_effort_cell(
    normalized: object,
    raw: object,
    source: object,
) -> tuple[str, bool]:
    """Return (cell label, unsupported-explicit-signal).

    Known client labels form separate forecast cells. Historical labels
    are recovered from explicit raw provenance without rewriting rows. Empty legacy
    rows are the honest ``unknown`` cell. A non-empty raw/source observation
    without a recognized normalized value is explicit but unsupported; it
    must not be pooled with requests that carried no effort signal.
    """
    normalized_text = normalized.strip() if isinstance(normalized, str) else ""
    raw_text = raw.strip() if isinstance(raw, str) else ""
    source_text = source.strip() if isinstance(source, str) else ""
    source_has_signal = source_text not in {"", "unknown", "unavailable"}
    # Recover the exact recorded label from older writers without rewriting
    # ledger rows or pooling it with a missing-effort cell.
    if (
        not normalized_text
        and raw_text in REASONING_EFFORTS
        and source_text in {"request_body_unrecognized", "provider_usage_object_unrecognized"}
    ):
        return raw_text, False
    if normalized_text in REASONING_EFFORTS:
        if (raw_text and raw_text != normalized_text) or source_text.endswith("_unrecognized"):
            return "unknown", True
        return normalized_text, False
    if normalized_text == "unknown" and not raw_text and not source_has_signal:
        # Compatibility with older synthetic/imported rows that explicitly
        # stored the established unknown-cell label.
        return "unknown", False
    if normalized_text or raw_text or source_has_signal:
        return "unknown", True
    return "unknown", False


# What the user can do about a ledger that cannot be read.
LEDGER_ADVICE = (
    "If another program uses the file, close that program. If the proxy may not read or write "
    "the file, correct its permissions. If its folder is missing or the disk is full, correct "
    "that. If the file is damaged, stop the proxy, move the file "
    "away and start the proxy again; the spend recorded in it no longer counts then. "
    "The proxy log names the file."
)

# The ledger that the proxy of the current request writes.
_LEDGER: ContextVar[Path | None] = ContextVar("tokenpak_request_ledger", default=None)
# Tells why that proxy cannot record spend, or None.
_FAULT: ContextVar[Callable[[], Exception | None] | None] = ContextVar(
    "tokenpak_recording_fault", default=None
)


@contextmanager
def using_ledger(
    path: str | Path | None, fault: Callable[[], Exception | None] | None = None
) -> Iterator[None]:
    """Measure the caps of this request in ``path``, the file its proxy writes."""
    tokens = _LEDGER.set(Path(path).expanduser() if path else None), _FAULT.set(fault)
    try:
        yield
    finally:
        _LEDGER.reset(tokens[0])
        _FAULT.reset(tokens[1])


def doubt_error(ledger: Path) -> Exception:
    """The error for a ledger that can hold the current spend and cannot be read."""
    return sqlite3.DatabaseError(f"{ledger.parent.name}/{ledger.name} cannot be read")


def require_recording() -> None:
    """Raise when spend goes unrecorded. Only a limit of the user asks for this."""
    check = _FAULT.get()
    if check is not None:
        fault = check()
    else:
        ledger = _paths._doubtful_monitor_db()
        fault = doubt_error(ledger) if ledger else None
    if fault is not None:
        raise fault.with_traceback(None)


def _path() -> Path:
    ledger = _LEDGER.get()
    if ledger is not None:
        return ledger
    target, doubt = _paths._resolve_monitor_db_for_write()
    return doubt or target


def _is_new_ledger(conn: sqlite3.Connection) -> bool:
    """True for a file without any table: the writer has not made them yet."""
    return conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None


#: The recorded costs in whole micro-dollars, each rounded as :func:`.contracts._micros`
#: does. In SQL, because the caps read up to 100,000 rows in a limited time. 5e-13
#: dollars is a half of the 12th decimal. An amount above a million dollars, which no
#: request costs, stays a float: the largest integer of SQLite is too small for some.
_MICROS_SUM = (
    "COALESCE(SUM(CASE WHEN estimated_cost BETWEEN 0 AND 1e6 "
    "THEN MAX(CAST(estimated_cost * 1e6 + 0.5000005 AS INTEGER), estimated_cost >= 5e-13) "
    "ELSE estimated_cost * 1e6 END), 0) AS tokenpak_micros"
)


def session_cumulative_cost(
    session_id: str,
    *,
    window_seconds: int = 3600,
    monitor_db_path: Optional[str] = None,
) -> float:
    """Sum of recorded ``estimated_cost`` for ``session_id`` in the window.

    Without a ledger file, or with one that has no tables yet, nothing was
    spent, so the answer is 0.0. A ledger
    that cannot be read raises ``sqlite3.Error``, for a lock after a wait of
    :data:`_LOCK_WAIT_SEC`: a cap must not be compared with a cost of zero that
    nobody measured.

    The proxy writes to ``monitor.db`` AFTER the response lands, so this
    counts only completed requests. In the spike-replay scenario the guard
    sees the running tally accumulating turn by turn and trips the block
    threshold mid-spike.
    """
    if not session_id:
        # Header-less traffic resolves to the '' session key on BOTH the
        # check side and the monitor-row write side. Session-cumulative
        # caps are skipped for it — summing every anonymous request into
        # one pseudo-session would over-block, and a model-name
        # pseudo-session (the old fallback) is worse than none.
        _log.debug(
            "spend_guard.session_state: empty session key — skipping session-cumulative check"
        )
        return 0.0
    p = Path(os.path.expanduser(monitor_db_path)) if monitor_db_path else _path()
    if not p.exists():
        return 0.0
    cutoff_iso = local_cutoff(window_seconds)
    try:
        # Read-only: a file that goes away at this moment is not made again.
        conn = sqlite3.connect(readonly_uri(p), uri=True, timeout=_LOCK_WAIT_SEC)
        try:
            # "+" keeps the search on the timestamp index: the window is short
            # and a session can be long.
            row = conn.execute(
                f"""SELECT {_MICROS_SUM}
                   FROM requests
                   WHERE +session_id = ?
                     AND timestamp >= ?""",
                (session_id, cutoff_iso),
            ).fetchone()
        except sqlite3.OperationalError:
            if _is_new_ledger(conn):
                return 0.0
            raise
        finally:
            conn.close()
        return _usd(row[0])
    except sqlite3.Error as e:
        _log.warning("spend_guard: the usage database %s cannot be read: %s", p, e)
        raise


def session_cumulative_cost_from_audit(
    session_id: str,
    *,
    window_seconds: int = 3600,
    audit_db_path: Optional[str] = None,
) -> float:
    """Alternative: sum projected cost from the spend_guard audit log.

    Used in tests where monitor.db isn't writable (the audit log captures
    every decision the guard ever made for the session, so summing rows
    where event_type IN ('allow','warn','tip_bypass','replay') gives the
    actual session spend the guard authorized).
    """
    if not session_id:
        return 0.0
    p = Path(os.path.expanduser(audit_db_path or str(_paths.write_home() / "spend_guard.db")))
    if not p.exists():
        return 0.0
    cutoff_ts = time.time() - window_seconds
    try:
        conn = sqlite3.connect(str(p), timeout=5.0)
        try:
            row = conn.execute(
                """SELECT COALESCE(SUM(projected_cost_usd), 0.0)
                   FROM spend_guard_audit
                   WHERE session_id = ?
                     AND ts >= ?
                     AND event_type IN ('allow','warn','tip_bypass','replay')""",
                (session_id, cutoff_ts),
            ).fetchone()
        finally:
            conn.close()
        return float(row[0] or 0.0)
    except Exception as e:
        _log.debug("spend_guard.session_state: audit query failed: %s", e)
        return 0.0


def _read_completed_session_rows(
    session_id: str,
    *,
    monitor_db_path: Optional[str] = None,
) -> _SessionLedgerRead:
    """Read completed request rows for one stable session identity.

    A missing database/table is a legitimate ``no_data`` state on a fresh
    install.  A present but incompatible or unreadable ledger is ``error``;
    it must never be represented as an empty, zero-cost session.  Recorded
    HTTP responses in the 2xx-5xx range are completed events.  Rows without
    a completed response code remain outside the turn ledger.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        return _SessionLedgerRead("no_data", reason="stable session identity is missing")

    p = Path(os.path.expanduser(monitor_db_path)) if monitor_db_path else _path()
    if not p.exists():
        return _SessionLedgerRead("no_data", reason="monitor ledger does not exist")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(p), timeout=5.0)
        conn.row_factory = sqlite3.Row
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'requests'"
        ).fetchone()
        if table is None:
            return _SessionLedgerRead("no_data", reason="monitor ledger has no requests table")

        available = {str(row[1]) for row in conn.execute("PRAGMA table_info(requests)").fetchall()}
        required = set(_SESSION_LEDGER_COLUMNS) - _OPTIONAL_SESSION_LEDGER_COLUMNS
        missing = sorted(required - available)
        if missing:
            return _SessionLedgerRead(
                "error",
                reason="monitor ledger schema is missing columns: " + ", ".join(missing),
            )

        columns = ", ".join(
            column if column in available else f"'' AS {column}"
            for column in _SESSION_LEDGER_COLUMNS
        )
        raw_rows = conn.execute(
            f"SELECT {columns} FROM requests "
            "WHERE session_id = ? AND status_code BETWEEN 200 AND 599 "
            "ORDER BY timestamp ASC, id ASC",
            (session_id.strip(),),
        ).fetchall()
        if not raw_rows:
            return _SessionLedgerRead("no_data", reason="session has no completed request rows")

        rows = tuple(
            _SessionLedgerRow(**{column: row[column] for column in _SESSION_LEDGER_COLUMNS})
            for row in raw_rows
        )
        return _SessionLedgerRead("observed", rows=rows)
    except sqlite3.Error as exc:
        _log.warning("spend_guard.session_state: session ledger read failed: %s", exc)
        return _SessionLedgerRead(
            "error",
            reason=f"monitor ledger read failed: {type(exc).__name__}: {exc}",
        )
    except Exception as exc:
        _log.warning("spend_guard.session_state: unexpected session ledger failure: %s", exc)
        return _SessionLedgerRead(
            "error",
            reason=f"unexpected monitor ledger failure: {type(exc).__name__}: {exc}",
        )
    finally:
        if conn is not None:
            conn.close()


__all__ = [
    "session_cumulative_cost",
    "session_cumulative_cost_from_audit",
]
