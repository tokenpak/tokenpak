"""
TokenPak Monitor — SQLite telemetry, request logging, budget tracking.

Extracted from runtime/proxy.py (Phase 1f of the proxy modularization).
Original location: class Monitor (lines 2320-3204) + SQLite helpers (lines 2248-2319).
"""

from __future__ import annotations

__all__ = (
    "BUDGET_ALERT_THRESHOLD_PCT",
    "BUDGET_DAILY_LIMIT_USD",
    "MIGRATION_AVAILABLE",
    "Monitor",
    "TYPE_CHECKING",
    "db_migrate",
    "get_current_schema_version",
    "get_dropped_row_count",
)

import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING, TypedDict

from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_sum import sum_sql, total_sql
from tokenpak.core._usage_facts import removed_sql
from tokenpak.proxy.url_credentials import stored_address

if TYPE_CHECKING:
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationRef

DbPath = str | os.PathLike[str]
SqlValue = int | float | str | bytes | None
InsertParams = tuple[SqlValue, ...]
DbWorkItem = (
    tuple[DbPath, InsertParams]
    | tuple[DbPath, InsertParams, str]
    | tuple[DbPath, InsertParams, str | None, "ReservationRef"]
)


class _DateSavings(TypedDict):
    date: str
    tokens_saved: int
    cost_saved_usd: float


# ---------------------------------------------------------------------------
# Migration system (optional — graceful fallback)
# ---------------------------------------------------------------------------
try:
    from db_migrations import get_current_schema_version
    from db_migrations import migrate as db_migrate

    MIGRATION_AVAILABLE = True
except ImportError:
    MIGRATION_AVAILABLE = False

    def db_migrate(conn: sqlite3.Connection) -> None:
        return None

    def get_current_schema_version(conn: sqlite3.Connection) -> int:
        return 0


# ---------------------------------------------------------------------------
# Budget config — resolved from env at import time (same as proxy.py)
# ---------------------------------------------------------------------------
import os as _os

BUDGET_DAILY_LIMIT_USD: float = float(_os.environ.get("TOKENPAK_BUDGET_DAILY_LIMIT_USD", "0"))
BUDGET_ALERT_THRESHOLD_PCT: float = float(_os.environ.get("TOKENPAK_BUDGET_ALERT_PCT", "80"))

# ---------------------------------------------------------------------------
# SQLite write queue — async background writes, <0.1ms enqueue cost
# ---------------------------------------------------------------------------

_log = logging.getLogger(__name__)
_DB_CONNECTION: sqlite3.Connection | None = None
_DB_CONNECTION_PATH: str | None = None
_DB_CONNECTION_FILE: tuple[int, int] | None = None  # Device and inode of the open file.
_DB_LOCK = threading.Lock()
_DB_WRITE_QUEUE: Queue[DbWorkItem | None] | None = None
_DB_QUEUE_LOCK = threading.Lock()
_DB_QUEUE_MAX_SIZE = 1000
_DB_BACKGROUND_THREAD: threading.Thread | None = None
_DB_BACKGROUND_STOP = threading.Event()
_SCHEMA_INIT_LOCK = threading.Lock()
_BUDGET_ALERT_LOCK = threading.Lock()


def _init_db_write_queue() -> None:
    """Initialize the database write queue and background thread."""
    global _DB_WRITE_QUEUE, _DB_BACKGROUND_THREAD, _DB_BACKGROUND_STOP
    with _DB_QUEUE_LOCK:
        if _DB_WRITE_QUEUE is None:
            queue: Queue[DbWorkItem | None] = Queue(maxsize=_DB_QUEUE_MAX_SIZE)
            # A stop event belongs to one writer generation. Reusing and
            # clearing a process-global Event can revive a writer whose prior
            # bounded stop timed out, leaving two threads to consume the next
            # generation's queue.
            stop_event = threading.Event()
            thread = threading.Thread(
                target=_db_writer_worker,
                args=(queue, stop_event),
                daemon=True,
                name="TokenPak-DB-Writer",
            )
            _DB_WRITE_QUEUE = queue
            _DB_BACKGROUND_STOP = stop_event
            _DB_BACKGROUND_THREAD = thread
            thread.start()


# Write durability: bounded retry on transient lock errors before a row is
# counted as dropped. Total worst-case backoff ~0.5s (0.05+0.10+0.15+0.20).
_DB_WRITE_RETRY_ATTEMPTS = 5
_DB_WRITE_RETRY_BACKOFF_S = 0.05

# Rows lost by the write path after retries were exhausted (or on a fatal
# error). Never reset at runtime — diagnostic surfaces can expose it via
# Monitor.dropped_row_count() to make silent write loss visible.
_DB_DROPPED_ROWS = 0
_DB_LAST_DROP: float | None = None
_DB_DROPPED_ROWS_LOCK = threading.Lock()

# The last error of each ledger that did not take a row, and the rows to write again.
_DB_FAULTS: dict[str, Exception] = {}
_DB_LOST_ROWS: defaultdict[str, deque[tuple]] = defaultdict(deque)
_DB_RETRY_LOCK = threading.Lock()

# Single source of truth for the requests INSERT column list. Both the async
# writer and the synchronous fallback build their statement from this tuple so
# the two paths can never drift apart.
_REQUEST_INSERT_COLUMNS = (
    "timestamp",
    "model",
    "request_type",
    "input_tokens",
    "output_tokens",
    "estimated_cost",
    "latency_ms",
    "status_code",
    "endpoint",
    "compilation_mode",
    "protected_tokens",
    "compressed_tokens",
    "injected_tokens",
    "injected_sources",
    "cache_read_tokens",
    "cache_creation_tokens",
    "would_have_saved",
    "cache_origin",
    "user_id",
    "cache_creation_ephemeral_1h_tokens",
    "cache_creation_ephemeral_5m_tokens",
    "ttl_attribution",
    "session_id",
    "agent_id",
    "cycle_id",
    "attribution_source",
    "stop_reason",
    "reasoning_tokens",
    "visible_output_tokens",
    "total_billable_tokens",
    "reasoning_effort",
    "reasoning_usage_source",
    "provider_usage_ref",
    "provider_usage_provider",
    "provider_input_tokens",
    "provider_output_tokens",
    "provider_cache_read_tokens",
    "provider_cache_creation_tokens",
    "provider_usage_source",
    "provider_usage_confidence",
    "reasoning_effort_source",
    "reasoning_effort_raw",
    "cost_basis",
    "pricing_source",
    "stream_mode",
    "event_transform_applied",
    "started_at",
    "ttfb_ms",
    "stream_duration_ms",
    "guard_reservation_id",
    "guard_ledger_key",
    "guard_usage_complete",
    "guard_price_json",
    "guard_token_usage_complete",
    "proxy_overhead_ms",
    "proxy_compressed_tokens",
    "is_subagent",
)


def _request_insert_sql() -> str:
    """Build the shared requests INSERT statement from the column tuple."""
    cols = ",".join(_REQUEST_INSERT_COLUMNS)
    placeholders = ",".join("?" for _ in _REQUEST_INSERT_COLUMNS)
    return f"INSERT INTO requests ({cols}) VALUES ({placeholders})"


def _record_dropped_row(reason: str, exc: BaseException, count: int = 1) -> None:
    """Count ``count`` lost telemetry row(s) and surface the failure on stderr.

    ``count`` defaults to 1 for the common one-row-per-failure call sites;
    a batch loss (e.g. an abandoned shutdown-drain queue) passes the real
    row count so the dropped-row counter reflects it exactly, not just
    "something was dropped this call".
    """
    global _DB_DROPPED_ROWS, _DB_LAST_DROP
    with _DB_DROPPED_ROWS_LOCK:
        _DB_DROPPED_ROWS += count
        _DB_LAST_DROP = time.monotonic()
    print(f"[TokenPak] DB write dropped ({reason}, {count} row(s)): {exc}", file=sys.stderr)


def get_dropped_row_count() -> int:
    """Total telemetry rows dropped by the write path since process start."""
    with _DB_DROPPED_ROWS_LOCK:
        return _DB_DROPPED_ROWS


def seconds_since_dropped_row() -> float | None:
    """Seconds since the write path lost a row, or ``None`` if it never did."""
    with _DB_DROPPED_ROWS_LOCK:
        return None if _DB_LAST_DROP is None else time.monotonic() - _DB_LAST_DROP


def _lose_row(reason: str, exc: Exception, row: tuple) -> None:
    """Count a row that could not be written, and keep it for :func:`recording_fault`."""
    path = os.fspath(row[0])
    with _DB_LOCK:
        _close_db_connection()  # It can hold a part of the row, or be read-only.
    if len(_DB_LOST_ROWS[path]) < _DB_QUEUE_MAX_SIZE:
        _DB_LOST_ROWS[path].append(row)
    _DB_FAULTS[path] = exc
    _record_dropped_row(reason, exc)


def recording_fault(db_path: DbPath) -> Exception | None:
    """Why the ledger does not take rows, or None.

    After a failed write this writes the lost rows again. So the fault ends when
    the ledger works, also while every request is refused because of it. It stays
    until the last lost row is written, because the recorded spend is too low before.
    """
    path = os.fspath(db_path)
    lost = _DB_LOST_ROWS.get(path)
    if lost and _DB_RETRY_LOCK.acquire(blocking=False):
        try:
            while lost:
                _save_row(*lost[0], attempts=1)
                lost.popleft()
            _DB_FAULTS.pop(path, None)
        except (OSError, sqlite3.Error) as exc:
            _DB_FAULTS[path] = exc
            with _DB_LOCK:
                _close_db_connection()
        except Exception as exc:  # The row itself is bad and never fits.
            lost.popleft()
            if not lost:
                _DB_FAULTS.pop(path, None)
            return exc
        finally:
            _DB_RETRY_LOCK.release()
    if lost:  # A new row can be lost at the moment when the others are written.
        return _DB_FAULTS.get(path) or sqlite3.OperationalError("lost rows wait to be written")
    return _DB_FAULTS.get(path)


def _is_transient_lock_error(exc: BaseException) -> bool:
    """True for SQLite errors worth retrying (lock/busy contention)."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _save_row(db_path, insert_params, admission_ticket, reservation_ref, **options) -> None:
    """Write one row, then tell the guard that its spend is recorded."""
    _write_row(db_path, insert_params, **options)
    _notify_spend_guard_commit(admission_ticket)
    _notify_durable_guard_commit(db_path, insert_params, reservation_ref)


def _write_row(
    db_path: DbPath, insert_params: InsertParams, attempts: int = _DB_WRITE_RETRY_ATTEMPTS
) -> None:
    """Write one telemetry row through the guarded shared connection.

    All writes (async worker and synchronous fallback) come through here so
    they share one code path: the persistent WAL/busy_timeout connection,
    the _DB_LOCK guard, and the single INSERT statement builder. Transient
    'database is locked/busy' errors are retried with a short linear backoff;
    the final failure (or any non-transient error) is raised so the caller
    can count the drop.
    """
    last_exc: sqlite3.OperationalError | None = None
    for attempt in range(attempts):
        conn: sqlite3.Connection | None = None
        try:
            with _DB_LOCK:
                conn = _get_db_connection(db_path)
                conn.execute(_request_insert_sql(), insert_params)
                conn.commit()
            if not _DB_LOST_ROWS.get(os.fspath(db_path)):
                _DB_FAULTS.pop(os.fspath(db_path), None)
            return
        except sqlite3.OperationalError as exc:
            if attempt == 0 and re.search("no such table: requests|has no column", str(exc)):
                with _DB_LOCK:  # The next attempt opens the file again and updates it.
                    _close_db_connection()
                last_exc = exc
                continue
            if not _is_transient_lock_error(exc):
                raise
            last_exc = _DB_FAULTS[os.fspath(db_path)] = exc
            # A commit-time (as opposed to execute-time) lock error leaves the
            # just-executed INSERT staged on this connection's still-open
            # transaction. Retrying without clearing it re-executes on top of
            # that pending statement, so a later successful commit lands both
            # -- a silent duplicate row. Roll back before the next attempt so
            # each retry starts a fresh transaction.
            if conn is not None:
                try:
                    with _DB_LOCK:
                        conn.rollback()
                except sqlite3.OperationalError:
                    pass  # best-effort; the next attempt still gets a clean statement
            if attempt < attempts - 1:
                time.sleep(_DB_WRITE_RETRY_BACKOFF_S * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("database write retries exhausted without an exception")


def _notify_spend_guard_commit(admission_ticket: str | None) -> None:
    """Transfer accounting only after a successful row commit.

    Notification failure must not retry an already committed INSERT or count
    it as a lost row. The reservation retains its existing TTL backstop.
    """
    try:
        from tokenpak.proxy.tokenpak_guard.rolling_caps import recorded_spend_committed

        recorded_spend_committed(admission_ticket)
    except Exception as exc:
        print(
            f"[TokenPak] Telemetry row committed; spend-guard notification failed: {exc}",
            file=sys.stderr,
        )


def _db_writer_worker(queue: Queue[DbWorkItem | None], stop_event: threading.Event) -> None:
    """Drain one immutable queue generation in a background thread."""
    while True:
        try:
            # The queue and stop event are captured by this generation. A
            # timed-out predecessor must never follow mutable module globals
            # into a replacement generation.
            work_item = queue.get(timeout=1.0)
        except Empty:
            if stop_event.is_set():
                return
            continue
        try:
            if work_item is None:  # Poison pill to stop
                return

            db_path, insert_params, *guard = work_item
            row = (db_path, insert_params, *guard, None, None)[:4]
            try:
                _save_row(*row)
            except Exception as e:
                _lose_row("async-writer", e, row)
        except Exception as e:
            print(f"[TokenPak] DB worker error: {e}", file=sys.stderr)
        finally:
            # Every successful get(), including a poison pill or malformed
            # item, must retire exactly one unfinished task. Otherwise flush()
            # can wait forever on work no thread still owns.
            queue.task_done()


def _notify_durable_guard_commit(db_path, insert_params, reservation_ref) -> None:
    if reservation_ref is None:
        return
    try:
        from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

        store = ReservationStore(
            reservation_ref.store_path, db_path, accounting_basis=reservation_ref.accounting_basis
        )
        if reservation_ref.accounting_basis == "provider_tokens":
            store.settle_token_after_commit(reservation_ref)
            return
        values = dict(zip(_REQUEST_INSERT_COLUMNS, insert_params))
        actual = Projection(
            values["estimated_cost"],
            values["input_tokens"],
            values["output_tokens"],
            values["cache_read_tokens"],
        )
        store.settle_after_commit(reservation_ref, actual)
    except Exception as exc:
        # A committed INSERT must never be retried because its notification
        # failed. Admission also correlates committed rows with pending holds.
        print(
            f"[TokenPak] Telemetry committed; durable guard notification failed: {exc}",
            file=sys.stderr,
        )


def _wait_for_queue_drain(q: Queue[DbWorkItem | None], deadline: float) -> bool:
    """Poll until the queue's unfinished tasks reach zero or deadline passes."""
    while True:
        if getattr(q, "unfinished_tasks", 0) == 0:
            return True
        if time.monotonic() >= deadline:
            return getattr(q, "unfinished_tasks", 0) == 0
        time.sleep(0.01)


def _stop_db_write_queue(timeout: float = 5.0) -> bool:
    """Drain the write queue and stop the background writer thread.

    Sends a poison pill, waits (bounded by ``timeout``) for queued rows to be
    committed, joins the writer thread, and resets module writer state so a
    later Monitor construction can restart it. Returns True when the queue
    fully drained within the timeout.
    """
    global _DB_WRITE_QUEUE, _DB_BACKGROUND_THREAD
    with _DB_QUEUE_LOCK:
        q = _DB_WRITE_QUEUE
        thread = _DB_BACKGROUND_THREAD
        stop_event = _DB_BACKGROUND_STOP
        if q is None:
            return True
        deadline = time.monotonic() + timeout
        poison_enqueued = False
        try:
            q.put(None, timeout=max(0.0, timeout / 2.0))  # poison pill
            poison_enqueued = True
        except Full:
            # Queue full and stayed full: the generation-owned event makes the
            # worker exit once it has drained the rows it already owns.
            pass
        stop_event.set()
        drained = _wait_for_queue_drain(q, deadline)
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        stopped = thread is None or not thread.is_alive()
        if not drained:
            # A live timed-out generation retains its private queue and keeps
            # draining; those rows are pending, not proven dropped. Only a
            # stopped generation with unfinished row items has confirmed
            # abandonment. Never count the internal poison pill as a row.
            unfinished = getattr(q, "unfinished_tasks", 0)
            abandoned = max(0, unfinished - int(poison_enqueued))
            if abandoned and stopped:
                _record_dropped_row(
                    "shutdown-drain-incomplete",
                    RuntimeError(
                        f"{abandoned} queued row(s) abandoned: drain did not "
                        f"complete within {timeout}s"
                    ),
                    count=abandoned,
                )
        _DB_WRITE_QUEUE = None
        _DB_BACKGROUND_THREAD = None
        return drained and stopped


def _get_db_connection(db_path: DbPath) -> sqlite3.Connection:
    """Get the guarded SQLite writer connection for ``db_path``.

    The write queue is process-global and each work item carries its own
    database path.  A cached connection therefore cannot be reused after the
    queue switches paths: doing so silently commits the row to the previous
    monitor database.  Production normally has one monitor path, while tests,
    embedders, and recovery tooling may legitimately interleave several.
    """
    global _DB_CONNECTION, _DB_CONNECTION_FILE, _DB_CONNECTION_PATH
    requested_path = os.path.abspath(os.path.expanduser(os.fspath(db_path)))
    if _DB_CONNECTION is not None and (
        _DB_CONNECTION_PATH != requested_path
        # The file was removed or replaced. Rows would go to a file without a name.
        or _DB_CONNECTION_FILE != _file_identity(requested_path)
    ):
        _DB_CONNECTION.close()
        _DB_CONNECTION = None
        _DB_CONNECTION_PATH = None
    if _DB_CONNECTION is None:
        _DB_CONNECTION = sqlite3.connect(
            requested_path,
            check_same_thread=False,  # Required for ThreadedHTTPServer
        )
        mode_row = _DB_CONNECTION.execute("PRAGMA journal_mode").fetchone()
        if mode_row is None or str(mode_row[0]).lower() != "wal":
            # Direct _write_row() callers may supply a database that was not
            # initialized through Monitor. Normal Monitor databases enter WAL
            # synchronously in _init_db(), keeping this mode transition out of
            # the background durability/flush boundary.
            _DB_CONNECTION.execute("PRAGMA journal_mode=WAL")
        _DB_CONNECTION.execute("PRAGMA synchronous=NORMAL")
        _DB_CONNECTION.execute("PRAGMA busy_timeout=5000")
        _DB_CONNECTION_PATH = requested_path
        _DB_CONNECTION_FILE = _file_identity(requested_path)
        _create_missing_tables(_DB_CONNECTION, requested_path)
    return _DB_CONNECTION


def _file_identity(path: str) -> tuple[int, int] | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_dev, found.st_ino


def _create_missing_tables(conn: sqlite3.Connection, path: str) -> None:
    """Create or update the request table of a file, as a start of the proxy does."""
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
        if columns.issuperset(_REQUEST_INSERT_COLUMNS):
            return
        if not columns:
            _log.warning(
                "The request ledger %s was removed or has no request table. A new table is "
                "created, and the recorded spend starts again at zero.",
                path,
            )
        Monitor._build_schema(conn)
    except BaseException:
        _close_db_connection()
        raise


def _close_db_connection() -> None:
    """Close the shared writer connection. The caller holds ``_DB_LOCK``."""
    global _DB_CONNECTION, _DB_CONNECTION_PATH
    conn, _DB_CONNECTION, _DB_CONNECTION_PATH = _DB_CONNECTION, None, None
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


# ---------------------------------------------------------------------------
# Monitor class
# ---------------------------------------------------------------------------


#: Seconds to repeat the switch to WAL. Two programs that open a new ledger need much less.
_WAL_WAIT_S = 1.0


def _use_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL. SQLite does not wait here if another program writes at that moment."""
    deadline = time.monotonic() + _WAL_WAIT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(0.02)


def _apply_schema_migration(conn: sqlite3.Connection, ddl: str) -> None:
    """Run an idempotent ALTER TABLE, tolerating only 'duplicate column name'.

    Any other OperationalError (most importantly 'database is locked') is
    re-raised: silently swallowing it would skip the migration, leave the
    schema behind, and make every subsequent INSERT fail with
    'no such column' until restart.
    """
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as exc:
        if "duplicate column name" in str(exc).lower():
            return
        raise


def _apply_missing_schema_migrations(
    conn: sqlite3.Connection,
    table: str,
    migrations: tuple[tuple[str, str], ...],
) -> None:
    """Apply only migrations whose target column is absent from *table*."""
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, ddl in migrations:
        if column in existing:
            continue
        _apply_schema_migration(conn, ddl)
        existing.add(column)


#: Each column that a later version added to ``requests``, with its statement.
_REQUEST_MIGRATIONS: tuple[tuple[str, str], ...] = (
    (
        "guard_reservation_id",
        "ALTER TABLE requests ADD COLUMN guard_reservation_id TEXT NOT NULL DEFAULT ''",
    ),
    (
        "guard_ledger_key",
        "ALTER TABLE requests ADD COLUMN guard_ledger_key TEXT NOT NULL DEFAULT ''",
    ),
    (
        "guard_usage_complete",
        "ALTER TABLE requests ADD COLUMN guard_usage_complete INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "guard_token_usage_complete",
        "ALTER TABLE requests ADD COLUMN guard_token_usage_complete INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "guard_price_json",
        "ALTER TABLE requests ADD COLUMN guard_price_json TEXT",
    ),
    (
        "injected_tokens",
        "ALTER TABLE requests ADD COLUMN injected_tokens INTEGER DEFAULT 0",
    ),
    (
        "injected_sources",
        "ALTER TABLE requests ADD COLUMN injected_sources TEXT DEFAULT ''",
    ),
    (
        "cache_read_tokens",
        "ALTER TABLE requests ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
    ),
    (
        "cache_creation_tokens",
        "ALTER TABLE requests ADD COLUMN cache_creation_tokens INTEGER DEFAULT 0",
    ),
    (
        "would_have_saved",
        "ALTER TABLE requests ADD COLUMN would_have_saved INTEGER DEFAULT 0",
    ),
    (
        "cache_origin",
        "ALTER TABLE requests ADD COLUMN cache_origin TEXT DEFAULT 'unknown'",
    ),
    (
        "cache_creation_ephemeral_1h_tokens",
        "ALTER TABLE requests ADD COLUMN cache_creation_ephemeral_1h_tokens INTEGER DEFAULT 0",
    ),
    (
        "cache_creation_ephemeral_5m_tokens",
        "ALTER TABLE requests ADD COLUMN cache_creation_ephemeral_5m_tokens INTEGER DEFAULT 0",
    ),
    (
        "ttl_attribution",
        "ALTER TABLE requests ADD COLUMN ttl_attribution TEXT DEFAULT NULL",
    ),
    ("user_id", "ALTER TABLE requests ADD COLUMN user_id TEXT DEFAULT ''"),
    (
        "reasoning_tokens",
        "ALTER TABLE requests ADD COLUMN reasoning_tokens INTEGER DEFAULT NULL",
    ),
    (
        "visible_output_tokens",
        "ALTER TABLE requests ADD COLUMN visible_output_tokens INTEGER DEFAULT NULL",
    ),
    (
        "total_billable_tokens",
        "ALTER TABLE requests ADD COLUMN total_billable_tokens INTEGER DEFAULT NULL",
    ),
    (
        "reasoning_effort",
        "ALTER TABLE requests ADD COLUMN reasoning_effort TEXT DEFAULT ''",
    ),
    (
        "reasoning_usage_source",
        "ALTER TABLE requests ADD COLUMN reasoning_usage_source TEXT DEFAULT ''",
    ),
    (
        "provider_usage_ref",
        "ALTER TABLE requests ADD COLUMN provider_usage_ref TEXT DEFAULT ''",
    ),
    (
        "provider_usage_provider",
        "ALTER TABLE requests ADD COLUMN provider_usage_provider TEXT DEFAULT ''",
    ),
    (
        "provider_input_tokens",
        "ALTER TABLE requests ADD COLUMN provider_input_tokens INTEGER DEFAULT NULL",
    ),
    (
        "provider_output_tokens",
        "ALTER TABLE requests ADD COLUMN provider_output_tokens INTEGER DEFAULT NULL",
    ),
    (
        "provider_cache_read_tokens",
        "ALTER TABLE requests ADD COLUMN provider_cache_read_tokens INTEGER DEFAULT NULL",
    ),
    (
        "provider_cache_creation_tokens",
        "ALTER TABLE requests ADD COLUMN provider_cache_creation_tokens INTEGER DEFAULT NULL",
    ),
    (
        "provider_usage_source",
        "ALTER TABLE requests ADD COLUMN provider_usage_source TEXT DEFAULT ''",
    ),
    (
        "provider_usage_confidence",
        "ALTER TABLE requests ADD COLUMN provider_usage_confidence TEXT DEFAULT ''",
    ),
    (
        "reasoning_effort_source",
        "ALTER TABLE requests ADD COLUMN reasoning_effort_source TEXT DEFAULT ''",
    ),
    (
        "reasoning_effort_raw",
        "ALTER TABLE requests ADD COLUMN reasoning_effort_raw TEXT DEFAULT ''",
    ),
    (
        "cost_basis",
        "ALTER TABLE requests ADD COLUMN cost_basis TEXT DEFAULT ''",
    ),
    (
        "pricing_source",
        "ALTER TABLE requests ADD COLUMN pricing_source TEXT DEFAULT ''",
    ),
    ("stream_mode", "ALTER TABLE requests ADD COLUMN stream_mode TEXT DEFAULT ''"),
    (
        "event_transform_applied",
        "ALTER TABLE requests ADD COLUMN event_transform_applied INTEGER DEFAULT 0",
    ),
    ("agent_id", "ALTER TABLE requests ADD COLUMN agent_id TEXT DEFAULT ''"),
    ("cycle_id", "ALTER TABLE requests ADD COLUMN cycle_id TEXT DEFAULT ''"),
    (
        "attribution_source",
        "ALTER TABLE requests ADD COLUMN attribution_source TEXT DEFAULT ''",
    ),
    ("stop_reason", "ALTER TABLE requests ADD COLUMN stop_reason TEXT DEFAULT ''"),
    (
        "started_at",
        "ALTER TABLE requests ADD COLUMN started_at TEXT DEFAULT NULL",
    ),
    (
        "ttfb_ms",
        "ALTER TABLE requests ADD COLUMN ttfb_ms INTEGER DEFAULT NULL",
    ),
    (
        "stream_duration_ms",
        "ALTER TABLE requests ADD COLUMN stream_duration_ms INTEGER DEFAULT NULL",
    ),
    (
        # Time of the proxy's own work before the request goes to the provider.
        "proxy_overhead_ms",
        "ALTER TABLE requests ADD COLUMN proxy_overhead_ms INTEGER DEFAULT NULL",
    ),
    (
        # Input tokens that compression by TokenPak removed. NULL: nobody recorded it.
        "proxy_compressed_tokens",
        "ALTER TABLE requests ADD COLUMN proxy_compressed_tokens INTEGER DEFAULT NULL",
    ),
    (
        # 1: a sub-agent sent it. 0: the main conversation. NULL: not known, as in older rows.
        "is_subagent",
        "ALTER TABLE requests ADD COLUMN is_subagent INTEGER DEFAULT NULL",
    ),
)


def _estimate_bucket_savings_usd(
    model: str | None, compressed_tokens: int, cache_read_tokens: int
) -> float:
    """Registry-rate savings estimate for one (model) aggregation bucket.

    Compression savings value tokens eliminated entirely at the model's
    registry input rate. Cache-read savings reuse the shared proxy estimator
    (registry rate x per-provider read multiplier) so every savings surface
    agrees on a single formula instead of hardcoded flat rates. Falls back to
    conservative defaults if the registry is unavailable.
    """
    total = 0.0
    if compressed_tokens and compressed_tokens > 0:
        try:
            from tokenpak.models import get_rates

            input_rate = get_rates(model or None).get("input", 3.0)
        except Exception:
            input_rate = 3.0
        total += compressed_tokens * input_rate / 1_000_000
    if cache_read_tokens and cache_read_tokens > 0:
        try:
            from tokenpak.models import detect_provider
            from tokenpak.proxy.cache import estimate_cache_savings

            provider = detect_provider(model or "")
            total += estimate_cache_savings(provider, cache_read_tokens, model or "")
        except Exception:
            # Conservative fallback: default input rate at a 90% read discount.
            total += cache_read_tokens * 3.0 / 1_000_000 * 0.90
    return total


class Monitor:
    """SQLite-backed request telemetry (requests + budget_alerts tables).

    Writes are enqueued to a background writer thread (async, sub-millisecond
    enqueue). The writer is a daemon thread, so queued rows are NOT
    automatically durable across interpreter exit: embedders that own process
    shutdown should call :meth:`stop` (poison pill + bounded drain + join) or
    :meth:`flush` (bounded drain without stopping the writer) to guarantee
    queued telemetry reaches the database on a clean exit. Rows that still
    fail after bounded write retries are counted; diagnostic surfaces can
    read the counter via :meth:`dropped_row_count`.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path
        self._schema_init_connection: sqlite3.Connection | None = None
        try:
            # SQLite remains the cross-process arbiter. Serializing schema
            # setup here avoids making same-process Monitor constructors spend
            # their busy-timeout budget contending with one another.
            with _SCHEMA_INIT_LOCK:
                self._init_db()
        except BaseException:
            # A failed schema transaction must not retain a lock or publish a
            # partially initialized database. Do not rely on implementation-
            # specific connection finalization to roll it back and close it.
            conn = self._schema_init_connection
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            raise
        finally:
            self._schema_init_connection = None
        # Start background worker on first Monitor creation
        try:
            _init_db_write_queue()
        except NameError:
            pass

    def _init_db(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        self._schema_init_connection = conn
        self._build_schema(conn)
        conn.close()
        # Reset the shared writer connection under the writer lock so a
        # concurrent write can't race the swap, and close the old handle
        # instead of leaking it.
        global _DB_CONNECTION, _DB_CONNECTION_PATH
        with _DB_LOCK:
            if _DB_CONNECTION is not None:
                try:
                    _DB_CONNECTION.close()
                except Exception:
                    pass
            _DB_CONNECTION = None  # reset so next call reopens fresh
            _DB_CONNECTION_PATH = None

    @staticmethod
    def _build_schema(conn: sqlite3.Connection) -> None:
        """Create or update the tables of the ledger behind ``conn``."""
        # Wait out short lock contention instead of failing migrations at
        # startup (a raced ALTER would otherwise surface as 'database is
        # locked' and abort schema setup).
        conn.execute("PRAGMA busy_timeout=5000")
        # Journal-mode transitions can wait on filesystem/SQLite locks. Own
        # that transition synchronously with schema initialization instead of
        # deferring it to the first background write, where it can make a
        # bounded flush time out with an otherwise healthy queue.
        _use_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        # Batch all schema work into one durable commit. Without an explicit
        # transaction SQLite autocommits every CREATE/ALTER separately; on
        # high-latency filesystems a fresh Monitor could spend >30 seconds on
        # redundant schema fsyncs and trip the release test timeout.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                model TEXT NOT NULL,
                request_type TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                estimated_cost REAL,
                latency_ms INTEGER,
                status_code INTEGER,
                endpoint TEXT,
                compilation_mode TEXT,
                protected_tokens INTEGER,
                compressed_tokens INTEGER,
                injected_tokens INTEGER DEFAULT 0,
                injected_sources TEXT DEFAULT '',
                cache_read_tokens INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0,
                would_have_saved INTEGER DEFAULT 0,
                cache_origin TEXT DEFAULT 'unknown',
                user_id TEXT DEFAULT '',
                cache_creation_ephemeral_1h_tokens INTEGER DEFAULT 0,
                cache_creation_ephemeral_5m_tokens INTEGER DEFAULT 0,
                ttl_attribution TEXT DEFAULT NULL,
                session_id TEXT DEFAULT '',
                agent_id TEXT DEFAULT '',
                cycle_id TEXT DEFAULT '',
                attribution_source TEXT DEFAULT '',
                reasoning_tokens INTEGER DEFAULT NULL,
                visible_output_tokens INTEGER DEFAULT NULL,
                total_billable_tokens INTEGER DEFAULT NULL,
                reasoning_effort TEXT DEFAULT '',
                reasoning_usage_source TEXT DEFAULT '',
                provider_usage_ref TEXT DEFAULT '',
                provider_usage_provider TEXT DEFAULT '',
                provider_input_tokens INTEGER DEFAULT NULL,
                provider_output_tokens INTEGER DEFAULT NULL,
                provider_cache_read_tokens INTEGER DEFAULT NULL,
                provider_cache_creation_tokens INTEGER DEFAULT NULL,
                provider_usage_source TEXT DEFAULT '',
                provider_usage_confidence TEXT DEFAULT '',
                reasoning_effort_source TEXT DEFAULT '',
                reasoning_effort_raw TEXT DEFAULT '',
                cost_basis TEXT DEFAULT '',
                pricing_source TEXT DEFAULT '',
                stream_mode TEXT DEFAULT '',
                event_transform_applied INTEGER DEFAULT 0,
                stop_reason TEXT DEFAULT '',
                started_at TEXT DEFAULT NULL,
                ttfb_ms INTEGER DEFAULT NULL,
                stream_duration_ms INTEGER DEFAULT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON requests(timestamp)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS guard_accounting_domain "
            "(id INTEGER PRIMARY KEY CHECK(id=1), ledger_id TEXT NOT NULL, "
            "audit_store_sha256 TEXT)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO guard_accounting_domain (id, ledger_id) VALUES (1, ?)",
            (uuid.uuid4().hex,),
        )
        # Add columns if upgrading from v3. NOTE: these migrations tolerate
        # ONLY 'duplicate column name' (idempotent re-run). Any other
        # OperationalError — most importantly 'database is locked' — must
        # propagate; swallowing it would silently skip the ALTER, leave the
        # schema behind, and make every INSERT fail with 'no such column'
        # until restart.
        _apply_missing_schema_migrations(conn, "requests", _REQUEST_MIGRATIONS)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_guard_reservation_row "
            "ON requests(guard_ledger_key, guard_reservation_id) "
            "WHERE guard_reservation_id != ''"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS budget_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                agent_id TEXT DEFAULT "",
                period TEXT DEFAULT "daily",
                budget_usd REAL,
                spent_usd REAL,
                pct_used REAL,
                triggered INTEGER DEFAULT 1
            )
        """)
        # Duplicate-alert guard: at most one budget alert per (local day,
        # period). Pre-existing duplicates from the old check-then-insert
        # race are collapsed to the earliest row so the unique index can be
        # created on legacy databases.
        try:
            conn.execute(
                "DELETE FROM budget_alerts WHERE id NOT IN "
                "(SELECT MIN(id) FROM budget_alerts GROUP BY date(timestamp), period)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_budget_alerts_day_period "
                "ON budget_alerts(date(timestamp), period)"
            )
        except sqlite3.OperationalError as exc:
            # Expression indexes need a modern SQLite; without the index the
            # INSERT ... WHERE NOT EXISTS guard still bounds duplicates.
            print(
                f"[TokenPak] budget_alerts dedupe index unavailable: {exc}",
                file=sys.stderr,
            )

        # session_id on requests + mutation_audit table
        from tokenpak.proxy.db import ensure_schema as _ccg02_ensure_schema

        # Every failure is fatal to this transaction.  Downgrading an
        # unexpected programming or schema error to a warning would commit a
        # partially initialized database and defer the failure to later writes.
        _ccg02_ensure_schema(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cache_invalidator_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER,
                session_id TEXT,
                timestamp TEXT NOT NULL,
                event_type TEXT,
                before_value TEXT,
                after_value TEXT
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cie_session ON cache_invalidator_events(session_id)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cie_ts ON cache_invalidator_events(timestamp)")
        conn.commit()

        # The build reads every stored row, so it fails on a ledger with one
        # damaged page or without space for the sort. The ledger works without
        # this index, so a failure must not undo the schema setup above.
        # No timestamp column: session reads sort by id, and a second column
        # would make SQLite sort every row of the session.
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_session ON requests(session_id)")
        except sqlite3.Error as exc:
            print(
                f"[TokenPak] session index unavailable, session reads stay slow: {exc}",
                file=sys.stderr,
            )

        # Run migrations to bring DB schema up to current version
        try:
            if MIGRATION_AVAILABLE:
                try:
                    db_migrate(conn)
                    version = get_current_schema_version(conn)
                    print(f"✅ DB schema version: {version}")
                except Exception as e:
                    print(f"⚠️  Migration error (non-fatal): {e}")
        except NameError:
            pass

    def log(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        latency_ms: int,
        status_code: int,
        endpoint: str,
        compilation_mode: str = "",
        protected_tokens: int = 0,
        compressed_tokens: int = 0,
        injected_tokens: int = 0,
        injected_sources: str = "",
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        would_have_saved: int = 0,
        cache_origin: str = "unknown",
        user_id: str = "",
        cache_creation_ephemeral_1h_tokens: int = 0,
        cache_creation_ephemeral_5m_tokens: int = 0,
        ttl_attribution: str | None = None,
        session_id: str = "",
        agent_id: str = "",
        cycle_id: str = "",
        attribution_source: str = "",
        stop_reason: str = "",
        reasoning_tokens: int | None = None,
        visible_output_tokens: int | None = None,
        total_billable_tokens: int | None = None,
        reasoning_effort: str = "",
        reasoning_usage_source: str = "",
        provider_usage_ref: str = "",
        provider_usage_provider: str = "",
        provider_input_tokens: int | None = None,
        provider_output_tokens: int | None = None,
        provider_cache_read_tokens: int | None = None,
        provider_cache_creation_tokens: int | None = None,
        provider_usage_source: str = "",
        provider_usage_confidence: str = "",
        reasoning_effort_source: str = "",
        reasoning_effort_raw: str = "",
        cost_basis: str = "",
        pricing_source: str = "",
        stream_mode: str = "",
        event_transform_applied: bool = False,
        started_at: str | None = None,
        ttfb_ms: int | None = None,
        stream_duration_ms: int | None = None,
        admission_ticket: str | None = None,
        reservation_ref: ReservationRef | None = None,
        guard_usage_complete: bool = False,
        guard_price_json: str | None = None,
        guard_token_usage_complete: bool = False,
        proxy_overhead_ms: int | None = None,
        proxy_compressed_tokens: int | None = None,
        is_subagent: int | None = None,
    ) -> None:
        if type(guard_token_usage_complete) is not bool:
            raise ValueError("guard_token_usage_complete must be a boolean")
        if guard_token_usage_complete and (
            guard_usage_complete
            or guard_price_json is not None
            or reservation_ref is None
            or reservation_ref.accounting_basis != "provider_tokens"
        ):
            raise ValueError("token-only completeness cannot establish priced usage")
        if type(guard_usage_complete) is not bool:
            raise ValueError("guard_usage_complete must be a boolean")
        if guard_price_json is not None:
            from .tokenpak_guard.request_pricing import RequestPrice

            RequestPrice.from_json(guard_price_json).require_row(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                cost=cost,
            )
        # ``session_id`` is the resolved Claude Code / TokenPak session id
        # (``_resolve_session_id``). Empty string when no session header was
        # present. NOTE: Claude Code spawned subagents reuse the parent
        # session id verbatim, so this attributes to a session but does not
        # separate subagent traffic from main. ``is_subagent`` does, for a
        # client that marks it (``_resolve_subagent_mark``).
        # P0-06 (A6): ``user_id`` is the SHA-256 hex of the proxy auth bearer
        # token populated by ``_ProxyHandler._enforce_proxy_auth``. Defaults to
        # "" for localhost / pre-A6 callers. The raw token MUST never be passed
        # in — callers always use ``proxy_auth.hash_token(...)`` first.
        # Enqueue write instead of writing directly (async, <0.1ms return)
        insert_params = (
            datetime.now().isoformat(),
            model,
            "chat",
            input_tokens,
            output_tokens,
            cost,
            latency_ms,
            status_code,
            stored_address(endpoint),
            compilation_mode,
            protected_tokens,
            compressed_tokens,
            injected_tokens,
            injected_sources,
            cache_read_tokens,
            cache_creation_tokens,
            would_have_saved,
            cache_origin,
            user_id or "",
            int(cache_creation_ephemeral_1h_tokens or 0),
            int(cache_creation_ephemeral_5m_tokens or 0),
            ttl_attribution,
            session_id or "",
            agent_id or "",
            cycle_id or "",
            attribution_source or "",
            stop_reason or "",
            reasoning_tokens,
            visible_output_tokens,
            total_billable_tokens,
            reasoning_effort or "",
            reasoning_usage_source or "",
            provider_usage_ref or "",
            provider_usage_provider or "",
            provider_input_tokens,
            provider_output_tokens,
            provider_cache_read_tokens,
            provider_cache_creation_tokens,
            provider_usage_source or "",
            provider_usage_confidence or "",
            reasoning_effort_source or "",
            reasoning_effort_raw or "",
            cost_basis or "",
            pricing_source or "",
            stream_mode or "",
            int(bool(event_transform_applied)),
            started_at,
            ttfb_ms,
            stream_duration_ms,
            reservation_ref.reservation_id if reservation_ref else "",
            reservation_ref.ledger_key if reservation_ref else "",
            int(guard_usage_complete),
            guard_price_json,
            int(guard_token_usage_complete),
            proxy_overhead_ms,
            proxy_compressed_tokens,
            is_subagent,
        )
        _queued = False
        try:
            # Serialize admission with stop/init so no row can land behind a
            # poison pill or enter a generation after its stop was requested.
            with _DB_QUEUE_LOCK:
                queue = _DB_WRITE_QUEUE
                if queue is None or _DB_BACKGROUND_STOP.is_set():
                    raise RuntimeError("database write queue is not accepting rows")
                work_item: DbWorkItem = (
                    (self.db_path, insert_params, admission_ticket, reservation_ref)
                    if reservation_ref
                    else (self.db_path, insert_params, admission_ticket)
                    if admission_ticket
                    else (self.db_path, insert_params)
                )
                queue.put_nowait(work_item)
                _queued = True
        except (NameError, Exception):
            # Queue full / uninitialized / stopped: write synchronously through
            # the SAME guarded path the async writer uses (persistent
            # WAL + busy_timeout connection, _DB_LOCK, shared INSERT builder,
            # bounded retry) instead of a fresh unguarded connection.
            row = (self.db_path, insert_params, admission_ticket, reservation_ref)
            try:
                _save_row(*row)
            except Exception as exc:
                _lose_row("sync-fallback", exc, row)
        try:
            # When queued async, cost not yet in DB — pass it as current_cost.
            # When written synchronously (fallback), cost already in DB — pass 0.
            self._check_budget_alert(current_cost=cost if (_queued and cost) else 0)
        except Exception:
            pass

    def _read_connection(self) -> sqlite3.Connection:
        """Short-lived per-call read connection.

        Readers must not share the writer's persistent connection: doing so
        would require holding the writer lock for every read and mutating
        shared state such as ``row_factory``. WAL mode lets these read
        connections coexist with the background writer.
        """
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def flush(self, timeout: float = 5.0) -> bool:
        """Block until queued telemetry writes are committed (bounded).

        Returns True when the write queue fully drained within ``timeout``
        seconds. Does not stop the background writer; safe to call any time.
        """
        with _DB_QUEUE_LOCK:
            q = _DB_WRITE_QUEUE
            thread = _DB_BACKGROUND_THREAD
        if q is None:
            return True
        drained = _wait_for_queue_drain(q, time.monotonic() + timeout)
        return drained and thread is not None and thread.is_alive()

    def stop(self, timeout: float = 5.0) -> bool:
        """Drain queued writes and stop the background writer thread.

        Sends a poison pill, waits (bounded by ``timeout``) for queued rows
        to be committed, joins the writer thread, and resets writer state so
        a later Monitor construction can restart it. Returns True on a clean
        drain. Nothing invokes this automatically — embedders that own
        process shutdown should call it to avoid losing queued rows on a
        clean exit (the writer is a daemon thread).
        """
        return _stop_db_write_queue(timeout=timeout)

    def dropped_row_count(self) -> int:
        """Telemetry rows dropped after write retries were exhausted.

        Exposed so health/diagnostic surfaces can report write-path loss
        instead of it staying invisible on stderr.
        """
        return get_dropped_row_count()

    def get_stats(self, hours: int = 24) -> dict[str, object]:
        conn = self._read_connection()
        try:
            # Rows are stamped with LOCAL time (datetime.now().isoformat()),
            # so the window cutoff must be local too: bare datetime('now') is
            # UTC and would mis-window the report by the UTC offset. The stored
            # timestamp is 'T'-separated ISO (isoformat) while datetime(...)
            # yields a space-separated string — wrap the column in datetime() so
            # both sides normalize to the same form. A raw string compare would
            # count every same-date row as in-window because 'T' > ' ' lexically
            # (get_stats(hours=1) would behave like a whole-day window).
            row = conn.execute(
                f"""
                SELECT COUNT(*), {sum_sql("input_tokens")}, {sum_sql("output_tokens")},
                       {sum_sql("estimated_cost")}, COALESCE(AVG(latency_ms),0),
                       {sum_sql("protected_tokens")}, {sum_sql("compressed_tokens")},
                       {sum_sql("injected_tokens")},
                       {sum_sql("cache_read_tokens")},
                       {sum_sql("cache_creation_tokens")}
                FROM requests WHERE datetime(timestamp) >= datetime('now', 'localtime', ?)
                  AND {answered_only(conn)}
            """,
                (f"-{hours} hours",),
            ).fetchone()
        finally:
            conn.close()
        return {
            "requests": row[0],
            "input_tokens": row[1],
            "output_tokens": row[2],
            "total_cost": round(row[3], 4),
            "avg_latency_ms": round(row[4], 0),
            "protected_tokens": row[5],
            "compressed_tokens": row[6],
            "injected_tokens": row[7],
            "cache_read_tokens": row[8],
            "cache_creation_tokens": row[9],
        }

    def get_by_model(self) -> dict[str, dict[str, object]]:
        conn = self._read_connection()
        try:
            rows = conn.execute(f"""
                SELECT model, COUNT(*), {sum_sql("input_tokens", "NULL")},
                       {sum_sql("output_tokens", "NULL")}, {sum_sql("estimated_cost", "NULL")},
                       {sum_sql("cache_read_tokens")}, {sum_sql("cache_creation_tokens")},
                       {sum_sql("compressed_tokens")}
                FROM requests WHERE {answered_only(conn)}
                GROUP BY model ORDER BY 5 DESC
            """).fetchall()
        finally:
            conn.close()
        result: dict[str, dict[str, object]] = {}
        for r in rows:
            input_tokens = r[2] or 0
            compressed_tokens = r[7] or 0
            compression_ratio = (
                round(compressed_tokens / input_tokens, 4) if input_tokens > 0 else 0.0
            )
            result[r[0]] = {
                "requests": r[1],
                "input_tokens": input_tokens,
                "output_tokens": r[3],
                "cost": round(r[4], 4),
                "cache_read_tokens": r[5] or 0,
                "cache_creation_tokens": r[6] or 0,
                "compressed_tokens": compressed_tokens,
                "compression_ratio": compression_ratio,
            }
        return result

    def _check_budget_alert(
        self,
        current_cost: float = 0.0,
        _daily_limit: float | None = None,
        _threshold_pct: float | None = None,
    ) -> None:
        try:
            daily_limit = _daily_limit if _daily_limit is not None else BUDGET_DAILY_LIMIT_USD
        except NameError:
            daily_limit = 0.0
        try:
            threshold_pct = (
                _threshold_pct if _threshold_pct is not None else BUDGET_ALERT_THRESHOLD_PCT
            )
        except NameError:
            threshold_pct = 80.0
        if daily_limit <= 0:
            return
        # A deferred SELECT-then-INSERT transaction can deadlock when two
        # readers both try to upgrade to writers. Serialize all Monitor
        # instances in this process and claim SQLite's writer slot before
        # reading; BEGIN IMMEDIATE remains the cross-process arbiter.
        with _BUDGET_ALERT_LOCK:
            conn = self._read_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Rows are stamped with LOCAL time (datetime.now().isoformat());
                # the day window must be local too. Bare date('now') is UTC and
                # would read today's spend as $0 for part of every local day.
                spent = (
                    conn.execute(
                        f"SELECT {total_sql('estimated_cost')} FROM requests "
                        "WHERE date(timestamp) = date('now', 'localtime')"
                    ).fetchone()[0]
                    or 0.0
                )
                total_spent = float(spent) + float(current_cost)
                if total_spent >= daily_limit * threshold_pct / 100:
                    import datetime as _dt

                    # Dedupe: the UNIQUE(date(timestamp), period) index plus
                    # INSERT OR IGNORE collapse concurrent triggers into one row
                    # per local day; the NOT EXISTS guard keeps behavior bounded
                    # even on SQLite builds without expression-index support.
                    conn.execute(
                        "INSERT OR IGNORE INTO budget_alerts "
                        "(timestamp, period, budget_usd, spent_usd, pct_used, triggered) "
                        "SELECT ?, ?, ?, ?, ?, ? "
                        "WHERE NOT EXISTS (SELECT 1 FROM budget_alerts "
                        "WHERE date(timestamp) = date('now', 'localtime') AND period = 'daily')",
                        (
                            _dt.datetime.now().isoformat(),
                            "daily",
                            daily_limit,
                            total_spent,
                            round(total_spent / daily_limit * 100, 2),
                            1,
                        ),
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def get_budget_alert_status(
        self, _daily_limit: float | None = None, _threshold_pct: float | None = None
    ) -> dict[str, object]:
        try:
            daily_limit = _daily_limit if _daily_limit is not None else BUDGET_DAILY_LIMIT_USD
        except NameError:
            daily_limit = 0.0
        try:
            threshold_pct = (
                _threshold_pct if _threshold_pct is not None else BUDGET_ALERT_THRESHOLD_PCT
            )
        except NameError:
            threshold_pct = 80.0
        conn = self._read_connection()
        try:
            # Local-day window to match the locally-stamped timestamps (see
            # _check_budget_alert).
            spent = (
                conn.execute(
                    f"SELECT {total_sql('estimated_cost')} FROM requests "
                    "WHERE date(timestamp) = date('now', 'localtime')"
                ).fetchone()[0]
                or 0.0
            )
            spent = float(spent)
            pct_used = round(spent / daily_limit * 100, 2) if daily_limit > 0 else 0.0
            remaining = max(0.0, daily_limit - spent)
            alert_triggered = (pct_used >= threshold_pct) if daily_limit > 0 else False
            last_row = conn.execute(
                "SELECT timestamp FROM budget_alerts ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_alert_at = last_row[0] if last_row else None
        finally:
            conn.close()
        return {
            "spent_usd": round(spent, 4),
            "budget_usd": daily_limit,
            "pct_used": pct_used,
            "remaining_usd": round(remaining, 4),
            "alert_triggered": alert_triggered,
            "last_alert_at": last_alert_at,
        }

    def get_savings_report(self, since: str | None = None) -> dict[str, object]:
        """Savings summary computed from registry pricing rates.

        Cost figures use the shared estimator path (model registry rates and
        per-provider cache-read multipliers) rather than hardcoded flat
        rates, so this report and the proxy runtime agree on one formula.
        Cache-read savings are credited ONLY for rows whose ``cache_origin``
        is ``'proxy'`` (cache markers placed by this product). Other cache reads
        are reported separately and never claimed as product savings.
        Compression counts where ``removed_sql`` says that TokenPak did it.
        """
        conn = self._read_connection()
        try:
            answered = answered_only(conn)
            where = f"WHERE {answered}"
            params: list[str] = []
            if since:
                where += " AND date(timestamp) >= ?"
                params = [since]
            _origin = "COALESCE(cache_origin, 'unknown')"
            columns = {str(row[1]).lower() for row in conn.execute("PRAGMA table_info(requests)")}
            select_sums = (
                "COUNT(*), "
                f"{sum_sql(removed_sql(columns))}, "
                + sum_sql(f"CASE WHEN {_origin} = 'proxy' THEN cache_read_tokens ELSE 0 END")
                + ", "
                + sum_sql(f"CASE WHEN {_origin} = 'client' THEN cache_read_tokens ELSE 0 END")
                + ", "
                + sum_sql(
                    f"CASE WHEN {_origin} NOT IN ('proxy', 'client') THEN cache_read_tokens ELSE 0 END"
                )
            )

            # by model — also the basis for the totals, because pricing
            # rates are per-model.
            model_rows = conn.execute(
                f"SELECT model, {select_sums} FROM requests {where} GROUP BY model",
                params,
            ).fetchall()

            savings_by_model: dict[str, dict[str, object]] = {}
            total_requests = 0
            total_tokens_saved = 0
            total_cost_saved = 0.0
            client_cache_read_tokens = 0
            client_cache_read_est_usd = 0.0
            unknown_cache_read_tokens = 0
            for model, reqs, comp, product_cr, client_cr, unknown_cr in model_rows:
                comp = comp or 0
                product_cr = product_cr or 0
                total_requests += reqs or 0
                cost_saved = _estimate_bucket_savings_usd(model, comp, product_cr)
                savings_by_model[model] = {
                    "requests": reqs,
                    "tokens_saved": int(comp + product_cr),
                    "cost_saved_usd": round(cost_saved, 4),
                }
                total_tokens_saved += int(comp + product_cr)
                total_cost_saved += cost_saved
                client_cache_read_tokens += client_cr or 0
                client_cache_read_est_usd += _estimate_bucket_savings_usd(model, 0, client_cr or 0)
                unknown_cache_read_tokens += unknown_cr or 0

            # by date (last 7 days) — same per-model rates, folded per day.
            # Local-day window: rows are stamped with local time.
            date_where = (
                f"WHERE {answered} AND date(timestamp) >= date('now', 'localtime', '-7 days')"
            )
            date_params: list[str] = []
            if since:
                date_where += " AND date(timestamp) >= ?"
                date_params = [since]
            date_rows = conn.execute(
                f"SELECT date(timestamp), model, {select_sums} FROM requests {date_where} "
                "GROUP BY date(timestamp), model ORDER BY date(timestamp)",
                date_params,
            ).fetchall()
            _by_date: dict[str, _DateSavings] = {}
            for day, model, _reqs, comp, product_cr, _client_cr, _unknown_cr in date_rows:
                comp = comp or 0
                product_cr = product_cr or 0
                bucket = _by_date.setdefault(
                    day, {"date": day, "tokens_saved": 0, "cost_saved_usd": 0.0}
                )
                bucket["tokens_saved"] += int(comp + product_cr)
                bucket["cost_saved_usd"] += _estimate_bucket_savings_usd(model, comp, product_cr)
            savings_by_date_7d = [
                {
                    "date": b["date"],
                    "tokens_saved": b["tokens_saved"],
                    "cost_saved_usd": round(b["cost_saved_usd"], 4),
                }
                for b in _by_date.values()
            ]
        finally:
            conn.close()
        return {
            "total_requests": total_requests,
            "total_tokens_saved": total_tokens_saved,
            "total_cost_saved_usd": round(total_cost_saved, 4),
            "savings_by_model": savings_by_model,
            "savings_by_date_7d": savings_by_date_7d,
            # Cache reads observed but NOT credited as product savings:
            "client_cache_read_tokens": int(client_cache_read_tokens),
            "client_cache_read_est_usd_not_counted": round(client_cache_read_est_usd, 4),
            "unknown_origin_cache_read_tokens": int(unknown_cache_read_tokens),
        }

    def recent(self, limit: int = 20) -> list[dict[str, object]]:
        conn = self._read_connection()
        # Local, per-call connection — setting row_factory here cannot leak
        # into other readers (the old shared-connection version mutated
        # row_factory for everyone).
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]
