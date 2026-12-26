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
import zlib
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional

from tokenpak import _json_output, _paths
from tokenpak.proxy.proxy_auth import _OWN_KEY_HEADERS

from . import _sqlite
from .contracts import PendingRequest
from .usage_anchor import _Question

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
        ("expired_question", "TEXT"),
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
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("VACUUM")
            (busy, *_) = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if not busy:
                conn.execute("PRAGMA user_version = 2")
        except sqlite3.Error:
            pass
        # With a full disk, or a reader that holds the old pages, the next start tries again.
    conn.commit()
    # Only the pending -> expired transition belongs to startup. Older
    # releases retained terminal bodies, even after a downgrade. Disposing
    # those records requires a separate selection and confirmation.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    _expire(conn)
    conn.commit()
    _sqlite._truncate_wal_startup(conn)


# For a hold of a writer that did not store the digest of its question. It is as much
# as the proxy unpacks by default. A request that comes uncompressed can be larger.
_MAX_EXPIRED_BODY_BYTES = 64 * 1024 * 1024


def _decompress_bounded(payload: bytes) -> bytes:
    """Decompress one gzip member within ``_MAX_EXPIRED_BODY_BYTES``."""
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    body = decoder.decompress(payload, _MAX_EXPIRED_BODY_BYTES + 1)
    if len(body) > _MAX_EXPIRED_BODY_BYTES or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid or oversized gzip payload")
    return body


def _question_digest(body: bytes) -> str | None:
    """The digest that recognizes a late reply, or None when the body has none."""
    try:
        return _Question.from_body(body).encode() if body else None
    except Exception:
        return None


def _forget(conn: sqlite3.Connection, pending_id: str) -> None:
    """Remove replay data at disposition or confirmed historical cleanup.

    Retain the two scope headers for principal fencing and grant revocation.
    Only expired questions need a digest to identify a later merged reply. A hold
    has it since it was stored, whatever its size, and only an older row needs its body.
    Older readers can decode the empty blob and still see the terminal status.
    """
    status, raw_headers, question, payload = conn.execute(
        "SELECT status, CAST(raw_request_headers AS BLOB), "
        "CASE WHEN status='expired' THEN expired_question END, "
        "CASE WHEN status='expired' AND expired_question IS NULL THEN raw_request_blob END "
        "FROM pending_requests WHERE pending_id=?",
        (pending_id,),
    ).fetchone()
    try:
        headers = json.loads(raw_headers)
    except (ValueError, RecursionError, TypeError):
        headers = {}
    scope = (
        {k: v for k, v in headers.items() if k.lower() in ("x-tokenpak-agent", "x-tokenpak-fleet")}
        if isinstance(headers, dict)
        else {}
    )
    if payload:
        try:
            question = _question_digest(_decompress_bounded(payload))
        except Exception:
            pass
    if status == "expired" and question is None:
        # A damaged, oversized, or unexpected payload must never stall the
        # expiry sweep; retire the hold so it cannot authorize a late reply.
        status = "retired"
    conn.execute(
        "UPDATE pending_requests SET status=?, raw_request_blob=X'', "
        "raw_request_headers=?, target_url='', held_route='', block_response=NULL, "
        "expired_question=? WHERE pending_id=?",
        (status, _json_output.dumps(scope), question, pending_id),
    )


def _close_hold(
    conn: sqlite3.Connection, pending_id: str, status: str, *, expired_by: float | None = None
) -> bool:
    """Settle a reply or cancellation under the caller's immediate transaction.

    Only a previous writer can leave replay bytes on an already expired
    hold. That old body still requires explicit historical cleanup.
    """
    row = conn.execute(
        "SELECT status, length(raw_request_blob) FROM pending_requests "
        "WHERE pending_id=? AND status IN ('pending','expired') "
        "AND (? IS NULL OR expires_at<=?)",
        (pending_id, expired_by, expired_by),
    ).fetchone()
    if row is None:
        return False
    if (
        conn.execute(
            "UPDATE pending_requests SET status=?, expired_question=NULL WHERE pending_id=?",
            (status, pending_id),
        ).rowcount
        != 1
    ):
        return False
    if row[0] == "pending" or row[1] == 0:
        _forget(conn, pending_id)
    return True


def _expire(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT pending_id FROM pending_requests WHERE status='pending' AND expires_at <= ?",
        (time.time(),),
    ).fetchall()
    for (pending_id,) in rows:
        # An open hold always has its body. The digest of a damaged one proves nothing.
        conn.execute(
            "UPDATE pending_requests SET status='expired', expired_question="
            "CASE WHEN length(raw_request_blob)>0 THEN expired_question END WHERE pending_id=?",
            (pending_id,),
        )
        _forget(conn, pending_id)
    return len(rows)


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
        question = _question_digest(body)  # used only after the hold has expired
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
                        status, block_response, held_route, expired_question)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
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
                    question,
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
                "UPDATE pending_requests SET block_response = ? WHERE pending_id = ? "
                "AND status='pending' AND expires_at>?",
                (response, pending_id, time.time()),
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
                decoded = _row_to_pending(row)
                return None if decoded.status not in ("pending", "expired") else decoded
            if principal_key is not None:
                if scope_key(session_id, "", row_headers) != principal_key:
                    continue
                row_model = row["model"]
                if row_model in fenced_models:
                    continue
                if row["status"] not in ("pending", "expired"):
                    fenced_models.add(row_model)
                    continue
                decoded = _row_to_pending(row)
                if decoded.status not in ("pending", "expired"):
                    fenced_models.add(row_model)
                    continue
                return decoded
            if row["status"] not in ("pending", "expired"):
                return None
            decoded = _row_to_pending(row)
            return None if decoded.status not in ("pending", "expired") else decoded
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
        with _sqlite._purge_after(self.path), self._write() as conn:
            rows = conn.execute(
                "SELECT pending_id FROM pending_requests WHERE session_id = ? "
                "AND status IN ('pending', 'expired') AND expires_at <= ? AND pending_id != ?",
                params,
            ).fetchall()
            for (pending_id,) in rows:
                _close_hold(conn, pending_id, "discarded")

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
        with _sqlite._purge_after(self.path), self._write() as conn:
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
            # Decode before committing so a reader failure rolls back the claim.
            consumed = _row_to_pending(row)
            _forget(conn, pending_id)
        return consumed

    def discard(self, pending_id: str) -> bool:
        with _sqlite._purge_after(self.path), self._write() as conn:
            return _close_hold(conn, pending_id, "discarded")

    def retire(self, pending_id: str) -> bool:
        """Drop a hold that can never be sent, so that its request can get a new one.

        A discarded hold still answers the same request for a short time.
        """
        with _sqlite._purge_after(self.path), self._write() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET status='retired' "
                "WHERE pending_id = ? AND status = 'pending'",
                (pending_id,),
            )
            if cur.rowcount:
                _forget(conn, pending_id)
            return cur.rowcount == 1

    def expire_old(self) -> int:
        """Mark all pending rows past their expires_at as expired. Returns count."""
        with self._write() as conn:
            expired = _expire(conn)
        _sqlite._purge_if_needed(self.path, changed=expired > 0)
        return expired


def _row_to_pending(row: sqlite3.Row) -> PendingRequest:
    pending = PendingRequest(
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
    if pending.status == "expired" and row["expired_question"] is not None:
        try:
            pending._expired_question = _Question.decode(row["expired_question"])
        except (ValueError, TypeError):
            # Treat a corrupt digest gracefully as absent and fail closed by
            # retiring the in-memory view so it cannot authorize a late reply.
            pending._expired_question = None
            pending.status = "retired"
    return pending
