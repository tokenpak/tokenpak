# SPDX-License-Identifier: Apache-2.0
"""Append-only audit log for spend guard decisions.

One row per decision point. Lives in the same SQLite DB as the pending
store (``~/.tokenpak/spend_guard.db``) so a single ``sqlite3`` query can
slice the full history.

The writer is best-effort: any IO error is swallowed (logged at DEBUG).
Rows go through the shared TokenPakGuard writer (see ``_sqlite``), whose
schema setup runs once per connection rather than on every row. Advisory
rows (``warn``) go to a background queue through :func:`write_audit_async`,
so a forwarded request does not wait for them.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from tokenpak import _json_output

from . import _sqlite

_log = logging.getLogger(__name__)

# Single source of truth for event_type values (used by analytics queries).
EVENT_TYPES = frozenset(
    {
        "block",  # initial block stored as pending
        "hard_block",  # immutable hard ceiling
        "rolling_cap_block",  # rolling cap, per agent or fleet-wide
        "limit_unmeasurable",  # a limit of the user could not be measured
        "reservation_block",  # durable cap, found before the admission
        "warn",  # advisory warn band
        "allow",  # allow path with audit-worthy context (e.g. TPK bypass)
        "tip_bypass",  # TPK-authorized allow
        "approve_yes",  # POSITIVE intent → replay
        "cancel_no",  # NEGATIVE intent
        "cancel",  # [TPK: cancel] explicit
        "replay",  # request re-emitted to provider
        "reprompt",  # AMBIGUOUS intent
        "estimate",  # [TPK: estimate=on]
        "expire",  # TTL expired
        "anti_loop_hit",  # cached block returned without re-estimation
        "pending_waiting",  # subsequent request while pending exists
        "replay_race",  # race on double-consume
        "reroute_pause",  # Session Reroute paused a request of a sub-agent
        "reroute_advice",  # reroute.subagents=advise let such a request go
        "guard_bypassed_proxy_unhealthy",  # Codex launcher: local proxy health probe failed
    }
)


def _db_path(audit_db_path: str) -> Path:
    p = Path(os.path.expanduser(audit_db_path))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS spend_guard_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            session_id TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL,
            decision TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            projected_tokens INTEGER NOT NULL DEFAULT 0,
            projected_cost_usd REAL NOT NULL DEFAULT 0.0,
            pending_id TEXT NOT NULL DEFAULT '',
            request_hash TEXT NOT NULL DEFAULT '',
            tip_directive_json TEXT NOT NULL DEFAULT '',
            extra_json TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_session_ts ON spend_guard_audit(session_id, ts)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_event_ts ON spend_guard_audit(event_type, ts)"
    )


# The values that a function of a directive takes. Free text is not one of them.
_PLAIN_VALUE = re.compile(
    r"once|15m|session|on|off|true|false|yes|no|skip|[01]|\$?[0-9]{1,12}(\.[0-9]{1,6})?[km]?_?(tokens?)?",
    re.IGNORECASE,
)


def _tip_record(tip: Any) -> dict[str, Any]:
    """The fields of a directive to store, without text that nothing has checked.

    A directive is removed from the request before the secret scan reads the
    final body. So its text is written again from the functions that TokenPak
    knows, of unknown fields only the number is kept, and secrets in the free
    ``reason`` are redacted.
    """
    from tokenpak.security.dlp import DLPScanner

    from .directive import _KV_RE, DIRECTIVE_REGISTRY

    fields = {**asdict(tip), "unread_max": None}  # ``unknown_keys`` and ``raw`` tell of it.
    names = [f"{name}=parse_error" for name in DIRECTIVE_REGISTRY]
    others = {name for name in tip.unknown_keys if isinstance(name, str)} - set(names)
    fields["unknown_keys"] = [name for name in tip.unknown_keys if name not in others]
    fields["unknown_fields"] = len(others) or None
    if tip.raw:
        head, _, inside = tip.raw.partition(":")
        known, unknown = [], 0
        for item in _KV_RE.finditer(inside.rsplit("]", 1)[0]):
            name = item.group("key")
            value = item.group("qval") or item.group("sval") or item.group("bval")
            if name.lower() in DIRECTIVE_REGISTRY:
                plain = value is not None and _PLAIN_VALUE.fullmatch(value)
                known.append(f"{name}={value}" if plain else name)
            else:
                unknown += 1
        fields["raw"] = f"{head}: {' '.join(known)}]"
        fields["unknown_fields"] = unknown or None
    if tip.reason:
        fields["reason"] = DLPScanner(mode="redact").redact(tip.reason)
    # A limit of 0 is a limit.
    return {k: v for k, v in fields.items() if v is not False and v not in (None, "", [])}


def write_audit(
    audit_db_path: str,
    *,
    event_type: str,
    session_id: str,
    decision_str: str = "",
    reason: Optional[str] = None,
    pending_id: Optional[str] = None,
    projected_cost: Optional[float] = None,
    projected_tokens: Optional[int] = None,
    request_hash: Optional[str] = None,
    tip: Any = None,  # TIPDirective | None
    extra: Optional[dict[str, Any]] = None,
    ts: Optional[float] = None,
    once_in: float = 0.0,
) -> None:
    """Insert one audit row. Best-effort — never raises into caller.

    Strict JSON normalization applies to the TPK and extra payloads only.
    Projected SQL values retain their existing conversions and insert refusal;
    a failed insert is logged and does not write a substitute accounting row.
    ``ts`` defaults to now; a queued row passes the time it was queued.
    With ``once_in`` a row is left out when the session has had one with the same
    event, hold and ``extra`` in that number of seconds.
    """
    try:
        path = _db_path(audit_db_path)
        with _sqlite.writer(path, (_ensure_schema,)) as conn:
            tip_json = ""
            if tip is not None:
                try:
                    tip_json = _json_output.dumps(_tip_record(tip))
                except Exception:
                    tip_json = ""
            extra_json = ""
            if extra:
                try:
                    extra_json = _json_output.dumps(extra, default=str)
                except Exception:
                    extra_json = ""
            now = time.time() if ts is None else ts
            if (
                once_in
                and conn.execute(
                    "SELECT 1 FROM spend_guard_audit WHERE session_id = ? AND ts > ? "
                    "AND event_type = ? AND pending_id = ? AND extra_json = ? LIMIT 1",
                    (session_id or "", now - once_in, event_type, pending_id or "", extra_json),
                ).fetchone()
            ):
                return
            conn.execute(
                """INSERT INTO spend_guard_audit
                       (ts, session_id, event_type, decision, reason,
                        projected_tokens, projected_cost_usd,
                        pending_id, request_hash, tip_directive_json, extra_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    now,
                    session_id or "",
                    event_type,
                    decision_str or "",
                    reason or "",
                    int(projected_tokens or 0),
                    float(projected_cost or 0.0),
                    pending_id or "",
                    request_hash or "",
                    tip_json,
                    extra_json,
                ),
            )
    except Exception as e:
        _log.debug("spend_guard.audit: write failed: %s: %s", type(e).__name__, e)


# ---------------------------------------------------------------------------
# Background writer for advisory rows
# ---------------------------------------------------------------------------

_QUEUE_MAX = 4096
_QUEUE: "queue.Queue[tuple[str, dict[str, Any]]]" = queue.Queue(maxsize=_QUEUE_MAX)
_WORKER_LOCK = threading.Lock()
_WORKER: Optional[threading.Thread] = None


def _drain() -> None:
    while True:
        path, fields = _QUEUE.get()
        try:
            write_audit(path, **fields)
        except Exception:  # write_audit already swallows; belt and braces
            pass
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_drain, name="tokenpak-spend-guard-audit", daemon=True)
        _WORKER.start()


def write_audit_async(audit_db_path: str, **fields: Any) -> None:
    """Queue one advisory audit row for the background writer.

    Takes the same keyword arguments as :func:`write_audit`. The row keeps
    the time it was queued. When the queue is full the row is written
    synchronously rather than dropped.
    """
    fields.setdefault("ts", time.time())
    try:
        _ensure_worker()
        _QUEUE.put_nowait((audit_db_path, fields))
    except (queue.Full, RuntimeError):
        write_audit(audit_db_path, **fields)


def flush_audit_queue(timeout: float = 5.0) -> bool:
    """Wait until every queued row is written. Returns False on timeout."""
    deadline = time.monotonic() + timeout
    with _QUEUE.all_tasks_done:
        while _QUEUE.unfinished_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _QUEUE.all_tasks_done.wait(remaining)
    return True


atexit.register(flush_audit_queue, 2.0)


def query_recent(
    audit_db_path: str,
    *,
    session_id: Optional[str] = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Read the most recent audit rows. Used by tests and `tokenpak doctor`.

    Rows still in the background queue are written first.
    """
    flush_audit_queue()
    path = _db_path(audit_db_path)
    schemas = (_ensure_schema,)
    if session_id:
        rows = _sqlite.query(
            path,
            "SELECT * FROM spend_guard_audit WHERE session_id = ? ORDER BY ts DESC LIMIT ?",
            (session_id, limit),
            schemas,
        )
    else:
        rows = _sqlite.query(
            path, "SELECT * FROM spend_guard_audit ORDER BY ts DESC LIMIT ?", (limit,), schemas
        )
    return [dict(r) for r in rows]


__all__ = [
    "EVENT_TYPES",
    "query_recent",
    "write_audit",
]
