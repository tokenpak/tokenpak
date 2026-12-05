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
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Optional

from tokenpak import _paths
from tokenpak.core.reasoning import REASONING_EFFORTS

_log = logging.getLogger(__name__)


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
)

_OPTIONAL_SESSION_LEDGER_COLUMNS = frozenset({"reasoning_effort_source", "reasoning_effort_raw"})


def _ledger_file_version(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _stage_wal_snapshot(path: Path, snapshot: Path, timeout: float) -> bool:
    """Copy a stable WAL generation and leave recovery of committed frames to SQLite."""
    wal = path.with_name(path.name + "-wal")
    snapshot_wal = snapshot.with_name(snapshot.name + "-wal")
    deadline = time.monotonic() + timeout
    while True:
        with path.open("rb") as source:
            header = source.read(20)
        if header[:16] != b"SQLite format 3\x00" or header[18:20] == b"\x01\x01":
            return False

        sources = [(path, snapshot)]
        if wal.exists():
            sources.append((wal, snapshot_wal))
        else:
            snapshot_wal.unlink(missing_ok=True)
        try:
            versions = [_ledger_file_version(original) for original, _ in sources]
            for original, copy in sources:
                shutil.copyfile(original, copy)
            for original, copy in sources:
                with original.open("rb") as source, copy.open("rb") as staged:
                    chunks = iter(partial(source.read, 1024 * 1024), b"")
                    same_bytes = all(chunk == staged.read(len(chunk)) for chunk in chunks)
                    if not same_bytes or staged.read(1):
                        break
            else:
                if wal.exists() == (len(sources) == 2) and versions == [
                    _ledger_file_version(original) for original, _ in sources
                ]:
                    return True
        except FileNotFoundError:
            # The last writer can checkpoint and unlink its WAL during staging.
            pass
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("monitor ledger changed while staging its WAL")
        time.sleep(0.01)


@contextmanager
def _open_ledger_read(path: str | Path, *, timeout: float) -> Iterator[sqlite3.Connection]:
    from tokenpak.proxy import monitor

    path = Path(path).resolve()
    uri = path.as_uri()
    # Keep the proxy's own writer alive until the reader closes. SQLite can
    # share its WAL index and reuse its database descriptor in this case.
    with monitor._DB_LOCK:
        if (
            monitor._DB_CONNECTION is not None
            and monitor._DB_CONNECTION_PATH is not None
            and Path(monitor._DB_CONNECTION_PATH).resolve() == path
        ):
            with closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=timeout)) as conn:
                conn.execute("PRAGMA query_only = ON")
                yield conn
            return

    with tempfile.TemporaryDirectory(prefix="tokenpak-ledger-") as directory:
        snapshot = Path(directory) / "ledger.db"
        if os.name == "posix":
            # Closing a raw descriptor in this process can release SQLite's
            # POSIX record locks on the same inode, including a writer's.
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import sys; from pathlib import Path; "
                    "sys.path.insert(0, sys.argv[1]); "
                    "from tokenpak.proxy.spend_guard.session_state import _stage_wal_snapshot; "
                    "print(int(_stage_wal_snapshot(Path(sys.argv[2]), Path(sys.argv[3]), "
                    "float(sys.argv[4]))))",
                    str(Path(__file__).resolve().parents[3]),
                    str(path),
                    str(snapshot),
                    str(timeout),
                ],
                capture_output=True,
                text=True,
                timeout=timeout + 5,
            )
            if result.returncode or result.stdout.strip() not in {"0", "1"}:
                raise sqlite3.OperationalError("could not stage monitor ledger")
            staged = result.stdout.strip() == "1"
        else:
            try:
                staged = _stage_wal_snapshot(path, snapshot, timeout)
            except OSError as exc:
                raise sqlite3.OperationalError("could not stage monitor ledger") from exc
        read_uri = snapshot.as_uri() + "?mode=rw" if staged else uri + "?mode=ro"
        with closing(sqlite3.connect(read_uri, uri=True, timeout=timeout)) as conn:
            conn.execute("PRAGMA query_only = ON")
            yield conn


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


def _path() -> Path:
    from tokenpak._paths import home, monitor_db

    result = monitor_db(mode="read")
    if result is not None:
        return result
    return home() / "monitor.db"


def session_cumulative_cost(
    session_id: str,
    *,
    window_seconds: int = 3600,
    monitor_db_path: Optional[str] = None,
) -> float:
    """Sum of recorded ``estimated_cost`` for ``session_id`` in the window.

    Returns 0.0 on any failure (file missing, schema mismatch, empty DB) —
    the guard fails open to per-request mode in that case.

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
    cutoff_ts = time.time() - window_seconds
    # monitor.db stores timestamp as ISO string. The cutoff_ts above is
    # epoch — convert to ISO for the WHERE clause.
    import datetime as _dt

    cutoff_iso = _dt.datetime.fromtimestamp(cutoff_ts).isoformat()
    try:
        with _open_ledger_read(p, timeout=5.0) as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(estimated_cost), 0.0)
                   FROM requests
                   WHERE session_id = ?
                     AND timestamp >= ?""",
                (session_id, cutoff_iso),
            ).fetchone()
        return float(row[0] or 0.0)
    except sqlite3.OperationalError as e:
        _log.debug("spend_guard.session_state: monitor.db query failed: %s", e)
        return 0.0
    except Exception as e:
        _log.debug("spend_guard.session_state: unexpected: %s", e)
        return 0.0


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
        with _open_ledger_read(p, timeout=5.0) as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(projected_cost_usd), 0.0)
                   FROM spend_guard_audit
                   WHERE session_id = ?
                     AND ts >= ?
                     AND event_type IN ('allow','warn','tip_bypass','replay')""",
                (session_id, cutoff_ts),
            ).fetchone()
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

    try:
        with _open_ledger_read(p, timeout=5.0) as conn:
            conn.row_factory = sqlite3.Row
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'requests'"
            ).fetchone()
            if table is None:
                return _SessionLedgerRead("no_data", reason="monitor ledger has no requests table")

            available = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(requests)").fetchall()
            }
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


__all__ = [
    "session_cumulative_cost",
    "session_cumulative_cost_from_audit",
]
