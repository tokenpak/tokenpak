# SPDX-License-Identifier: Apache-2.0
"""Pending request store — TTL-bounded SQLite-backed holding cell.

When the policy engine returns ``decision=block``, the original request body
+ headers + target URL are stored here keyed by ``session_id``. The caller
gets a structured block response. The held request is replayed verbatim
(byte-preserving) when the user approves via Yes intent, ``[TIP: allow=once]``,
or expires after ``pending_ttl_seconds``.

DB layout follows the ``monitor.db`` / ``budget.db`` convention:
- One file at ``~/.tokenpak/spend_guard.db`` (configurable).
- Lazy CREATE TABLE IF NOT EXISTS, run once per writer connection.
- One lock-serialized writer per path and read-only per-thread readers
  (see ``_sqlite``). WAL, ``synchronous=NORMAL`` and a busy timeout keep
  concurrent requests (exactly the runaway-event case) from queuing behind
  one another's fsyncs and schema DDL.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional

from tokenpak import _json_output, _paths
from tokenpak.proxy.proxy_auth import _OWN_KEY_HEADERS

from . import _sqlite
from .contracts import PendingRequest

# Credential-bearing request headers are NEVER persisted to spend_guard.db.
# The held request is replayed with the live approving request's own auth
# (the proxy re-applies it — see proxy/server.py replay-merge), so dropping
# these from storage is safe and keeps raw credentials off disk, matching
# the proxy's "zero disk writes" passthrough contract for credentials.
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "openai-api-key",
        "anthropic-api-key",
        "x-goog-api-key",
        "cookie",
        "set-cookie",
        *_OWN_KEY_HEADERS,
    }
)


# Where the request of this context goes. The proxy sets it, and a hold stores
# it. The default is for a direct caller: an empty column means that an earlier
# version stored the hold.
HELD_ROUTE: ContextVar[str] = ContextVar("tokenpak_guard_held_route", default='["", "", {}]')


def redact_headers(headers: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``headers`` with credential-bearing headers removed.

    Case-insensitive on the header name. Used at store time (so creds never
    reach disk) and defensively at replay time.
    """
    if not headers:
        return {}
    return {k: v for k, v in headers.items() if str(k).lower() not in _SENSITIVE_HEADERS}


# Parent directories this process has created or tightened. A request then
# pays one ``stat`` instead of ``mkdir`` + ``chmod``; a directory removed
# while the proxy runs is created again.
_READY_PARENTS: set[str] = set()


def _db_path(audit_db_path: str) -> Path:
    """Expand and ensure parent dir exists (owner-only)."""
    p = Path(os.path.expanduser(audit_db_path))
    parent = os.fspath(p.parent)
    if parent in _READY_PARENTS and os.path.isdir(parent):
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    _READY_PARENTS.add(parent)
    return p


def reset_schema_cache_for_testing() -> None:
    """Test-only: close the shared connections so schema setup runs again."""
    _READY_PARENTS.clear()
    _sqlite.reset_for_testing()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Idempotent schema setup. Adds missing columns as the schema evolves."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_requests (
            pending_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            request_hash TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            projected_tokens INTEGER NOT NULL DEFAULT 0,
            projected_cost_usd REAL NOT NULL DEFAULT 0.0,
            raw_request_blob BLOB NOT NULL,
            raw_request_headers TEXT NOT NULL DEFAULT '{}',
            target_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_session ON pending_requests(session_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_hash ON pending_requests(request_hash, status)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pending_requests)")}
    for name, kind in (
        ("projected_input_tokens", "INTEGER"),
        ("block_response", "BLOB"),
        ("held_route", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE pending_requests ADD COLUMN {name} {kind}")
    # One-time migration: redact credential headers from any rows written by
    # an older build that persisted raw headers (raw credential-on-disk
    # exposure). Gated by PRAGMA user_version so it runs exactly once per db
    # (version 2: the keys of TokenPak itself, such as X-TokenPak-Auth);
    # no rows are deleted, so held requests stay replayable.
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        _redact_existing_rows(conn)
        conn.commit()
        # Pages that a changed or deleted row does not need any more keep their old
        # bytes. So write the file again, and empty the WAL, which the shared writer
        # would leave as it is until a later automatic checkpoint.
        try:
            conn.execute("VACUUM")
            (busy, *_) = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if not busy:
                conn.execute("PRAGMA user_version = 2")
        except sqlite3.Error:
            pass
        # With a full disk, or a reader that holds the old pages, the next start tries again.
    conn.commit()


def _redact_existing_rows(conn: sqlite3.Connection) -> None:
    """Rewrite ``raw_request_headers`` in place, dropping credential headers.

    No rows are deleted — held requests stay replayable (replay uses the live
    approving request's auth, not the persisted copy). Headers that cannot be
    read can hold a credential too, so nothing of them stays.
    """
    rows = conn.execute(
        "SELECT rowid, CAST(raw_request_headers AS BLOB) FROM pending_requests"
    ).fetchall()
    for number, stored in rows:
        try:
            headers = json.loads(stored or b"{}")
        except (ValueError, RecursionError):
            headers = None
        kept = redact_headers(headers) if isinstance(headers, dict) else {}
        if kept != headers:
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers = ? WHERE rowid = ?",
                (_json_output.dumps(kept, default=str), number),
            )


def hash_request(body: bytes, model: str) -> str:
    """Stable hash for anti-loop dedup."""
    h = hashlib.blake2b(digest_size=16)
    h.update(model.encode())
    h.update(b"\x00")
    h.update(body)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class PendingStore:
    """SQLite-backed pending-request store.

    Instances are cheap — they hold only a path. Writes go through the
    shared lock-serialized writer and reads through this thread's read-only
    connection (see ``_sqlite``), so the proxy's request threads never share
    an unsynchronized connection.
    """

    def __init__(self, audit_db_path: Optional[str] = None):
        self.path = _db_path(audit_db_path or str(_paths.write_home() / "spend_guard.db"))

    def _write(self):
        return _sqlite.writer(self.path, (_ensure_schema,))

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return _sqlite.query(self.path, sql, params, (_ensure_schema,))

    def _query_one(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        return _sqlite.query_one(self.path, sql, params, (_ensure_schema,))

    # -- store -------------------------------------------------------------
    def store(
        self,
        *,
        session_id: str,
        body: bytes,
        headers: dict[str, Any],
        target_url: str,
        provider: str,
        model: str,
        projected_tokens: int,
        projected_cost_usd: float,
        ttl_seconds: int = 600,
        projected_input_tokens: Optional[int] = None,
        block_response_builder: Optional[Any] = None,
        question_scope_key: str = "",
        question_hash_builder: Optional[Any] = None,
    ) -> PendingRequest:
        """Insert a new pending request and return it.

        When ``block_response_builder`` / ``question_hash_builder`` are passed,
        the pending row (with ``block_response``) and its anti-self-approval
        record in ``expired_approval_uses`` commit in ONE ``BEGIN IMMEDIATE``
        transaction so transient lock retries cannot leave partial state or
        duplicate holds.
        """
        if not session_id:
            raise ValueError("pending requests require a non-empty session id")
        pending_id = "tpg_" + secrets.token_hex(8)
        now = time.time()
        expires_at = now + ttl_seconds
        request_hash = hash_request(body, model)
        blob = gzip.compress(body, compresslevel=3)
        # Credential headers never touch disk — replay re-applies live auth.
        safe_headers = redact_headers(headers)
        headers_json = _json_output.dumps(safe_headers, default=str)

        pending = PendingRequest(
            pending_id=pending_id,
            session_id=session_id,
            created_at=now,
            expires_at=expires_at,
            request_hash=request_hash,
            provider=provider,
            model=model,
            projected_tokens=projected_tokens,
            projected_cost_usd=projected_cost_usd,
            raw_request_blob=body,  # uncompressed for caller convenience
            raw_request_headers=safe_headers,
            target_url=target_url,
            status="pending",
            projected_input_tokens=projected_input_tokens,
            held_route=HELD_ROUTE.get(),
        )
        block_resp: Optional[bytes] = (
            block_response_builder(pending) if block_response_builder is not None else None
        )
        if block_resp is not None:
            pending.block_response = block_resp
        q_hash: Optional[str] = (
            question_hash_builder(pending)
            if question_scope_key and question_hash_builder is not None
            else None
        )
        if q_hash is not None:
            from .approvals import _ensure_schema as _ensure_approvals_schema

            _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))

        with self._write() as conn:
            # NB: expired rows are filtered out at SELECT time
            # (``expires_at > now`` predicate). Explicit cleanup is via
            # :meth:`expire_old` — keep store() free of side effects so
            # diagnostics on row counts stay deterministic.
            conn.execute(
                """INSERT INTO pending_requests
                       (pending_id, session_id, created_at, expires_at,
                        request_hash, provider, model, projected_tokens,
                        projected_cost_usd, raw_request_blob,
                        raw_request_headers, target_url, projected_input_tokens,
                        status, block_response, held_route)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    pending_id,
                    session_id,
                    now,
                    expires_at,
                    request_hash,
                    provider,
                    model,
                    projected_tokens,
                    projected_cost_usd,
                    blob,
                    headers_json,
                    target_url,
                    projected_input_tokens,
                    block_resp,
                    pending.held_route,
                ),
            )
            if q_hash is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (question_scope_key, q_hash, now),
                )

        return pending

    def remember_block_response(self, pending_id: str, response: bytes) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE pending_requests SET block_response = ? WHERE pending_id = ?",
                (response, pending_id),
            )

    def latest_hold(
        self,
        session_id: str,
        *,
        model: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[PendingRequest]:
        """Latest hold in the requested scope, including expiry but not settlement.

        - When ``model`` is supplied, matches exact ``scope_key(session, model, headers)``
          scope and lets any newer settled row in that scope fence older holds.
        - When ``model`` is ``None`` and ``headers`` is supplied, matches exact
          principal ``scope_key(session, "", headers)`` across any model; a newer
          settled row fences only older holds of that same model, never hiding
          another model's active hold or another principal's hold.
        """
        if not session_id:
            return None
        from .approvals import scope_key

        key = scope_key(session_id, model, headers or {}) if model is not None else None
        principal_key = (
            scope_key(session_id, "", headers) if model is None and headers is not None else None
        )
        rows = self._query(
            "SELECT * FROM pending_requests WHERE session_id = ? "
            "ORDER BY created_at DESC, rowid DESC",
            (session_id,),
        )
        fenced_models: set[str] = set()
        for row in rows:
            row_headers = json.loads(row["raw_request_headers"])
            if key is not None:
                if scope_key(session_id, row["model"], row_headers) != key:
                    continue
                # A settled row fences older holds in this exact scope.
                if row["status"] not in ("pending", "expired"):
                    return None
                return _row_to_pending(row)
            if principal_key is not None:
                if scope_key(session_id, "", row_headers) != principal_key:
                    continue
                row_model = row["model"]
                if row_model in fenced_models:
                    continue
                if row["status"] not in ("pending", "expired"):
                    fenced_models.add(row_model)
                    continue
                return _row_to_pending(row)
            if row["status"] not in ("pending", "expired"):
                return None
            return _row_to_pending(row)
        return None

    def earlier_hold(self, session_id: str, headers: dict[str, str]) -> Optional[PendingRequest]:
        """The latest open hold of an earlier version for this principal, whatever its model."""
        from .approvals import scope_key

        key = scope_key(session_id, "", headers)
        rows = self._query(
            "SELECT * FROM pending_requests WHERE session_id = ? AND status = 'pending' "
            "AND held_route = '' AND expires_at > ? ORDER BY created_at DESC, rowid DESC",
            (session_id, time.time()),
        )
        for row in rows:
            if scope_key(session_id, "", json.loads(row["raw_request_headers"])) == key:
                return _row_to_pending(row)
        return None

    def discard_expired(self, session_id: str, *, keep_id: str = "") -> None:
        """Supersede expired holds without touching another session or active hold.

        Most requests have nothing to discard. A read on the session index
        decides that without taking the write lock; it reads the database,
        so it also sees holds that another process stored.
        """
        params = (session_id, time.time(), keep_id)
        if not self._query(
            "SELECT 1 FROM pending_requests WHERE session_id = ? "
            "AND status IN ('pending', 'expired') AND expires_at <= ? AND pending_id != ? "
            "LIMIT 1",
            params,
        ):
            return
        with self._write() as conn:
            conn.execute(
                "UPDATE pending_requests SET status='discarded' WHERE session_id = ? "
                "AND status IN ('pending', 'expired') AND expires_at <= ? AND pending_id != ?",
                (session_id, time.time(), keep_id),
            )

    # -- lookup ------------------------------------------------------------
    def get_by_session(self, session_id: str) -> Optional[PendingRequest]:
        """Most recent pending request for the given session, or None."""
        if not session_id:
            return None
        row = self._query_one(
            """SELECT * FROM pending_requests
               WHERE session_id = ? AND status = 'pending' AND expires_at > ?
               ORDER BY created_at DESC LIMIT 1""",
            (session_id, time.time()),
        )
        return _row_to_pending(row) if row else None

    def get_by_id(self, pending_id: str) -> Optional[PendingRequest]:
        row = self._query_one(
            "SELECT * FROM pending_requests WHERE pending_id = ?",
            (pending_id,),
        )
        return _row_to_pending(row) if row else None

    def _get_with_generation(self, pending_id: str) -> Optional[tuple[PendingRequest, int]]:
        """Read-only lookup returning ``(PendingRequest, generation)`` bound to SQLite ``rowid``.

        Lifecycle stability: ``pending_requests`` uses a freshly generated random
        ``pending_id`` primary key per hold, rows are never deleted or reused in
        place, and the one-time ``VACUUM`` migration runs only when
        ``PRAGMA user_version < 2``. Combined with ``request_hash``, ``expires_at``,
        and ``held_route`` inside the confirmation binding, ``rowid`` is a stable
        generation identifier for the full lifetime of a hold.
        """
        if not pending_id:
            return None
        row = self._query_one(
            "SELECT rowid AS _tpk_generation, * FROM pending_requests WHERE pending_id = ?",
            (pending_id,),
        )
        if row is None:
            return None
        return _row_to_pending(row), int(row["_tpk_generation"])

    def recent_block_by_hash(
        self,
        request_hash: str,
        within_seconds: float = 30.0,
        *,
        session_id: str,
    ) -> Optional[PendingRequest]:
        """Anti-loop: was this request blocked recently in this session?

        Returns the most-recent matching row regardless of status (so we can
        return the same block response without re-running the estimator).
        """
        if not session_id:
            return None
        row = self._query_one(
            """SELECT * FROM pending_requests
               WHERE request_hash = ? AND session_id = ? AND created_at > ?
               ORDER BY created_at DESC LIMIT 1""",
            (request_hash, session_id, time.time() - within_seconds),
        )
        return _row_to_pending(row) if row else None

    # -- consume / discard -------------------------------------------------
    def consume(self, pending_id: str) -> Optional[PendingRequest]:
        """Return the pending request and mark it consumed if still live.

        Atomic: only succeeds once and strictly while ``expires_at > now``.
        The UPDATE is conditioned on ``status='pending' AND expires_at > ?``
        and gated on rowcount, so of N concurrent callers at most one wins
        the transition and an expired hold is never replayed. Nor is a hold
        that an earlier version stored.
        """
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET status='consumed' "
                "WHERE pending_id = ? AND status = 'pending' AND expires_at > ? "
                "AND held_route != ''",
                (pending_id, time.time()),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
        return _row_to_pending(row) if row else None

    def discard(self, pending_id: str) -> bool:
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET status='discarded' "
                "WHERE pending_id = ? AND status IN ('pending', 'expired')",
                (pending_id,),
            )
            return cur.rowcount > 0

    def retire(self, pending_id: str) -> bool:
        """Drop a hold that can never be sent, so that its request can get a new one.

        A discarded hold still answers the same request for a short time.
        """
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET status='retired' "
                "WHERE pending_id = ? AND status = 'pending'",
                (pending_id,),
            )
            return cur.rowcount == 1

    def _commit_transfer(
        self,
        *,
        pending_id: str,
        expected_generation: int,
        expected_request_hash: str,
        expected_expires_at: float,
        expected_held_route: str,
        now: float,
    ) -> tuple[bool, str]:
        """Atomically transition a live hold from ``pending`` to ``transferred``.

        Performs strictly SQLite work inside one ``BEGIN IMMEDIATE`` transaction
        (zero filesystem I/O inside the DB lock) so transfer and replay
        (:meth:`consume` / ``ContextApprovals.consume_held``) are mutually
        exclusive while filesystem staging/promotion stays crash-recoverable.
        """
        with self._write() as conn:
            row = conn.execute(
                "SELECT rowid AS _tpk_generation, status, expires_at, request_hash, "
                "held_route FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None:
                return False, "hold_not_found"
            status = str(row["status"])
            if status == "consumed":
                return False, "hold_already_consumed"
            if status == "transferred":
                return False, "hold_already_transferred"
            if status == "discarded":
                return False, "hold_cancelled"
            if status == "retired":
                return False, "hold_retired"
            if status == "expired" or float(row["expires_at"]) <= now:
                return False, "hold_expired"
            if status != "pending":
                return False, "hold_unavailable"
            if (
                int(row["_tpk_generation"]) != expected_generation
                or str(row["request_hash"]) != expected_request_hash
                or float(row["expires_at"]) != expected_expires_at
                or str(row["held_route"]) != expected_held_route
            ):
                return False, "stale_generation"
            cur = conn.execute(
                "UPDATE pending_requests SET status='transferred' "
                "WHERE pending_id = ? AND rowid = ? AND status = 'pending' "
                "AND expires_at > ?",
                (pending_id, expected_generation, now),
            )
            if cur.rowcount != 1:
                return False, "hold_unavailable"
        return True, "transferred"

    def _cancel_hold(
        self,
        pending_id: str,
        *,
        expected_generation: Optional[int] = None,
        revoke_session_approvals: bool = False,
    ) -> tuple[bool, str, int]:
        """Atomically end a hold and revoke session approvals in one SQLite transaction.

        Idempotent on already-discarded holds so re-running cancellation after an
        external discard or interrupted cleanup reliably finishes revoking any
        lingering session approvals. Never touches ``consumed`` or ``transferred`` holds.
        """
        if revoke_session_approvals:
            from .approvals import _ensure_schema as _ensure_approvals_schema
            from .approvals import scope_key

            _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))

        with self._write() as conn:
            row = conn.execute(
                "SELECT rowid AS _tpk_generation, status, session_id, model, "
                "raw_request_headers FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None:
                return False, "hold_not_found", 0
            gen = int(row["_tpk_generation"])
            status = str(row["status"])
            if status == "consumed":
                return False, "hold_already_consumed", gen
            if status == "transferred":
                return False, "hold_already_transferred", gen
            if status == "retired":
                return False, "hold_retired", gen
            if expected_generation is not None and gen != expected_generation:
                return False, "stale_generation", gen
            if status in ("pending", "expired"):
                cur = conn.execute(
                    "UPDATE pending_requests SET status='discarded' "
                    "WHERE pending_id = ? AND status IN ('pending', 'expired')",
                    (pending_id,),
                )
                if cur.rowcount != 1:
                    return False, "hold_unavailable", gen
            elif status != "discarded":
                return False, "hold_unavailable", gen

            if revoke_session_approvals and row["session_id"]:
                session_id = str(row["session_id"])
                model = str(row["model"] or "")
                try:
                    hdrs = json.loads(row["raw_request_headers"] or "{}")
                except Exception:
                    hdrs = {}
                if not isinstance(hdrs, dict):
                    hdrs = {}
                sess_key = scope_key(session_id, "", hdrs)
                model_key = scope_key(session_id, model, hdrs)
                keys_to_delete: set[str] = {model_key}
                grant_rows = conn.execute(
                    "SELECT reply_hash FROM expired_approval_uses "
                    "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
                    (sess_key,),
                ).fetchall()
                for grow in grant_rows:
                    rhash = grow[0] if not isinstance(grow, sqlite3.Row) else grow["reply_hash"]
                    if isinstance(rhash, str) and rhash.startswith("grant:"):
                        keys_to_delete.add(rhash[len("grant:") :])
                conn.execute(
                    "DELETE FROM expired_approval_uses "
                    "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
                    (sess_key,),
                )
                pending_rows = conn.execute(
                    "SELECT DISTINCT model, raw_request_headers FROM pending_requests "
                    "WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
                for prow in pending_rows:
                    pmodel = prow[0] if not isinstance(prow, sqlite3.Row) else prow["model"]
                    raw_hdrs = (
                        prow[1]
                        if not isinstance(prow, sqlite3.Row)
                        else prow["raw_request_headers"]
                    )
                    try:
                        parsed_hdrs = json.loads(raw_hdrs) if isinstance(raw_hdrs, str) else {}
                    except Exception:
                        parsed_hdrs = {}
                    if not isinstance(parsed_hdrs, dict):
                        parsed_hdrs = {}
                    if scope_key(session_id, "", parsed_hdrs) == sess_key:
                        keys_to_delete.add(scope_key(session_id, str(pmodel or ""), parsed_hdrs))
                for gkey in keys_to_delete:
                    conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (gkey,))

            reason = "hold_cancelled" if status in ("pending", "expired") else "hold_cancelled"
            return True, reason, gen

    def expire_old(self) -> int:
        """Mark all pending rows past their expires_at as expired. Returns count."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET status='expired' "
                "WHERE status='pending' AND expires_at < ?",
                (time.time(),),
            )
            return cur.rowcount


def _row_to_pending(row: sqlite3.Row) -> PendingRequest:
    return PendingRequest(
        pending_id=row["pending_id"],
        session_id=row["session_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        request_hash=row["request_hash"],
        provider=row["provider"],
        model=row["model"],
        projected_tokens=row["projected_tokens"],
        projected_cost_usd=row["projected_cost_usd"],
        raw_request_blob=gzip.decompress(row["raw_request_blob"]),
        raw_request_headers=json.loads(row["raw_request_headers"] or "{}"),
        target_url=row["target_url"],
        status=row["status"],
        projected_input_tokens=row["projected_input_tokens"],
        block_response=row["block_response"],
        held_route=row["held_route"],
    )
