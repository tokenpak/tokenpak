# SPDX-License-Identifier: Apache-2.0
"""Pending request store — TTL-bounded SQLite-backed holding cell.

When the policy engine returns ``decision=block``, the original request body
+ headers + target URL are stored here keyed by ``session_id``. The caller
gets a structured block response. The held request is replayed verbatim
(byte-preserving) when the user approves via Yes intent, ``[TPK: allow=once]``,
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
import io
import json
import math
import os
import re
import secrets
import sqlite3
import time
import zlib
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Optional

from tokenpak import _json_output, _paths
from tokenpak.proxy.proxy_auth import _OWN_KEY_HEADERS

from . import _sqlite
from .contracts import PendingRequest
from .usage_anchor import _Question

_MAX_RAW_REQUEST_BYTES = 64 * 1024 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_NONCE_HEX_RE = re.compile(r"^[0-9a-f]{16,64}$")


class HoldDataError(ValueError):
    """Structured fail-closed error for corrupted or oversized persisted hold data."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _is_finite_ts(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _decompress_bounded(blob: bytes, limit: Optional[int] = None) -> bytes:
    """Decompress one persisted gzip member with a hard size bound."""
    if limit is None:
        limit = _MAX_RAW_REQUEST_BYTES
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise HoldDataError("empty_hold_body", "Held request blob is empty or not bytes")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decoder.decompress(blob, limit + 1)
    except zlib.error as exc:
        raise HoldDataError(
            "corrupted_hold_body", f"Held request gzip blob is corrupted: {type(exc).__name__}"
        ) from None
    if len(out) > limit:
        raise HoldDataError(
            "hold_body_too_large", f"Held request body exceeds {limit // (1024 * 1024)} MiB limit"
        )
    if not decoder.eof or decoder.unused_data:
        raise HoldDataError("corrupted_hold_body", "Held request is not one complete gzip member")
    if not out:
        raise HoldDataError("empty_hold_body", "Decompressed held request body is empty")
    return out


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

#: ``v1:<key>:<before>`` of the user turn that the guard asked about, whatever its
#: model. ``key`` is the last one of ``_transition.Turn.keys`` and ``before`` is
#: ``Turn.before``. A request that names a conversation has ``:<Turn.conversation>``
#: behind it. A change of its meaning needs a new version.
_QUESTION_VERSION = "v1:"
_ASKED_RE = re.compile(rf"({_QUESTION_VERSION}[0-9a-f]{{64}}(:[0-9a-f]{{64}}){{1,2}})?")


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


# The columns that a later version added to ``pending_requests``.
_ADDED_COLUMNS = {
    "projected_input_tokens": "INTEGER",
    "block_response": "BLOB",
    "held_route": "TEXT NOT NULL DEFAULT ''",
    "expired_question": "TEXT",
}


def _missing_columns(conn: sqlite3.Connection) -> list[str]:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pending_requests)")}
    return [name for name in _ADDED_COLUMNS if name not in columns]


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
    if _missing_columns(conn):
        # Another process can add them at the same moment. So look again with the write lock.
        own = not conn.in_transaction
        if own:
            conn.execute("BEGIN IMMEDIATE")
        for name in _missing_columns(conn):
            conn.execute(f"ALTER TABLE pending_requests ADD COLUMN {name} {_ADDED_COLUMNS[name]}")
        if own:
            conn.commit()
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
    # An estimate or a preview can open the store first, so this expires no hold. The
    # start of the proxy and the sweep do. Older releases retained terminal bodies,
    # even after a downgrade. Disposing those needs a selection and a confirmation.
    _sqlite._truncate_wal_startup(conn)


# For a hold of a writer that did not store the digest of its question. It is as much
# as the proxy unpacks by default. A request that comes uncompressed can be larger.
_MAX_EXPIRED_BODY_BYTES = 64 * 1024 * 1024
# No client sends so much. It ends the check of a damaged body that never ends.
_MAX_HASHED_BODY_BYTES = 1024 * 1024 * 1024

# A transfer records its commit under this scope. Such a hold belongs to the
# transfer, so no other transition can settle it.
_NO_TRANSFER_RECORD = (
    "NOT EXISTS (SELECT 1 FROM expired_approval_uses e "
    "WHERE e.scope_key = 'transfer:' || pending_requests.pending_id)"
)


def _transfer_recorded(conn: sqlite3.Connection, pending_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? LIMIT 1",
            (f"transfer:{pending_id}",),
        ).fetchone()
        is not None
    )


def _question_record(body: bytes, asked: str = "") -> str | None:
    """The one record of the question of a hold, or None when the body has none.

    It is ``[asked, turn, field, count, digest]`` in ``expired_question``, and has no
    text of the prompt. ``asked`` identifies the user turn for each later reply, see
    :data:`_QUESTION_VERSION`. The rest is a ``_Question``, which finds a late reply
    after the body is gone. A settled hold keeps ``[asked]`` only.
    """
    try:
        return _Question.from_body(body).encode(asked) if body else None
    except Exception:
        return None


def _asked(record: str | None, status: str = "") -> str:
    """The identity in a question record, or "" for a hold of an earlier version.

    Raises ValueError for a damaged record and for one of an unknown writer, so that
    a reply is refused. A hold with an open ``status`` has the whole record.
    """
    if record is None:
        return ""
    try:
        asked, *rest = json.loads(record)
        if rest or status in ("pending", "expired"):
            _Question.decode(record)
        if _ASKED_RE.fullmatch(asked):
            return asked
    except (TypeError, ValueError, RecursionError):
        pass
    raise ValueError("Invalid question record")


def _settled_record(record: str | None) -> str | None:
    """What a settled hold keeps of its question. An unknown record stays as it is."""
    try:
        asked = _asked(record)
    except ValueError:
        return record
    return json.dumps([asked]) if asked else None


def _is_request_of_hash(payload: bytes, model: str, request_hash: str) -> bool:
    """Whether a stored body is the request of its hash, without unpacking it at once."""
    digest = hashlib.blake2b(model.encode() + b"\x00", digest_size=16)
    size = 0
    with gzip.open(io.BytesIO(payload)) as body:
        while part := body.read(1024 * 1024):
            size += len(part)
            if size > _MAX_HASHED_BODY_BYTES:
                return False
            digest.update(part)
    return digest.hexdigest() == request_hash


def _forget(conn: sqlite3.Connection, pending_id: str) -> None:
    """Remove replay data at disposition or confirmed historical cleanup.

    Retain the two scope headers for principal fencing and grant revocation, and the
    thread, which alone can answer an expired hold.
    The question record stays: whole on an expired hold, to find a late reply, and
    else only the identity of the question. A hold has it since it was stored,
    whatever its size, and only an older row needs its body.
    Older readers can decode the empty blob and still see the terminal status.
    Headers that cannot name their principal become an empty string, which is
    never valid: ``{}`` would turn an unknown principal into the unscoped one.
    An expired hold of a named route keeps the mark of that route, for its late reply.
    """
    from .approvals import THREAD_HEADER, _named_scope, _parse_strict_headers

    status, raw_headers, question, payload, request_hash, model, held_route = conn.execute(
        "SELECT status, CAST(raw_request_headers AS BLOB), expired_question, "
        "CASE WHEN status='expired' THEN raw_request_blob END, request_hash, model, held_route "
        "FROM pending_requests WHERE pending_id=?",
        (pending_id,),
    ).fetchone()
    try:
        headers = _parse_strict_headers(bytes(raw_headers).decode("utf-8"))
    except (TypeError, UnicodeDecodeError):
        headers = None
    scope = (
        ""
        if headers is None
        else _json_output.dumps(
            {
                k: v
                for k, v in headers.items()
                if k.lower() in ("x-tokenpak-agent", "x-tokenpak-fleet", THREAD_HEADER)
            }
        )
    )
    if payload:
        try:
            if not _is_request_of_hash(payload, model, request_hash):
                question = None
            elif question is None:
                question = _question_record(_decompress_bounded(payload, _MAX_EXPIRED_BODY_BYTES))
        except Exception:
            question = None
    mark = _named_scope(held_route) if status == "expired" else ""
    if status == "expired" and (question is None or mark is None):
        # A damaged or unexpected payload, or one that is not the request of its hash,
        # must never stall the expiry sweep; retire the hold so it cannot authorize a
        # late reply.
        status = "retired"
    if status != "expired":
        question = _settled_record(question)
    route = json.dumps([mark]) if mark and status == "expired" else ""
    conn.execute(
        "UPDATE pending_requests SET status=?, raw_request_blob=X'', "
        "raw_request_headers=?, target_url='', held_route=?, block_response=NULL, "
        "expired_question=? WHERE pending_id=?",
        (status, scope, route, question, pending_id),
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
            "UPDATE pending_requests SET status=? WHERE pending_id=?",
            (status, pending_id),
        ).rowcount
        != 1
    ):
        return False
    if row[0] == "pending" or row[1] == 0:
        _forget(conn, pending_id)
    return True


def _expire(conn: sqlite3.Connection) -> int:
    sql = "SELECT pending_id FROM pending_requests WHERE status='pending' AND expires_at <= ?"
    # The first startup of a store comes before the approval tables.
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='expired_approval_uses'"
    ).fetchone():
        sql += f" AND {_NO_TRANSFER_RECORD}"
    rows = conn.execute(sql, (time.time(),)).fetchall()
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
        question: str = "",
        open_hold: Optional[list[PendingRequest]] = None,
    ) -> PendingRequest:
        """Insert a new pending request and return it.

        When ``block_response_builder`` / ``question_hash_builder`` are passed,
        the pending row (with ``block_response``) and its anti-self-approval
        record in ``expired_approval_uses`` commit in ONE ``BEGIN IMMEDIATE``
        transaction so transient lock retries cannot leave partial state or
        duplicate holds.

        ``question`` identifies the user turn, see :data:`_QUESTION_VERSION`. With
        ``open_hold`` a hold that another request opened in this scope meanwhile goes
        into that list and is returned, and nothing is stored.
        """
        if not session_id:
            raise ValueError("pending requests require a non-empty session id")
        if len(body) > _MAX_RAW_REQUEST_BYTES:
            raise HoldDataError("hold_body_too_large", "Held request body exceeds the size limit")
        pending_id = "tpg_" + secrets.token_hex(8)
        now = time.time()
        expires_at = now + ttl_seconds
        request_hash = hash_request(body, model)
        blob = gzip.compress(body, compresslevel=3)
        record = _question_record(body, question)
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
            question=question,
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
            if open_hold is not None and (found := self._open_hold(conn, pending)) is not None:
                open_hold.append(found)
                return found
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
                    record,
                ),
            )
            if q_hash is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (question_scope_key, q_hash, now),
                )

        return pending

    @staticmethod
    def _open_hold(conn: sqlite3.Connection, new: PendingRequest) -> Optional[PendingRequest]:
        """The newest hold in the scope of ``new``, when it still waits for its reply.

        A damaged one can get no reply, so it does not count.
        """
        from .approvals import _parse_strict_headers, same_thread, scope_key

        key = scope_key(new.session_id, new.model, new.raw_request_headers)
        for row in conn.execute(
            "SELECT * FROM pending_requests WHERE session_id = ? AND model = ? "
            "ORDER BY created_at DESC, rowid DESC",
            (new.session_id, new.model),
        ):
            headers = _parse_strict_headers(row["raw_request_headers"])
            if headers is None:
                return None
            if not same_thread(headers, new.raw_request_headers):
                continue
            if scope_key(new.session_id, new.model, headers) == key:  # type: ignore[arg-type]
                if row["status"] != "pending":
                    return None
                try:
                    found = _row_to_pending(row)
                except HoldDataError:
                    return None
                return found if found.expires_at > time.time() else None
        return None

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
        - With ``headers`` only holds of the same thread count. This is where
          a reply finds its hold, so no other agent of the session can answer it.
        """
        if not session_id:
            return None
        from .approvals import _parse_strict_headers, same_thread, scope_key

        key = scope_key(session_id, model, headers or {}) if model is not None else None
        principal_key = (
            scope_key(session_id, "", headers) if model is None and headers is not None else None
        )
        # Read the small columns first. The held body belongs to one row only, and
        # that row is read again when another request settled it in between.
        while True:
            rows = self._query(
                "SELECT rowid, created_at, model, status, raw_request_headers "
                "FROM pending_requests WHERE session_id = ?",
                (session_id,),
            )
            rows.sort(key=lambda row: (row["created_at"], row["rowid"]), reverse=True)
            fenced_models: set[str] = set()
            found = None
            for row in rows:
                row_headers = _parse_strict_headers(row["raw_request_headers"])
                if row_headers is None:
                    # A newer row in this session has unreadable headers: fence the scope
                    # (stop scanning) so an older hold can never be mistakenly replayed.
                    return None
                if headers is not None and not same_thread(row_headers, headers):
                    continue
                is_open = row["status"] in ("pending", "expired")
                if key is not None:
                    if scope_key(session_id, row["model"], row_headers) != key:  # type: ignore[arg-type]
                        continue
                elif principal_key is not None:
                    if scope_key(session_id, "", row_headers) != principal_key:  # type: ignore[arg-type]
                        continue
                    if row["model"] in fenced_models:
                        continue
                    if not is_open:
                        fenced_models.add(row["model"])
                        continue
                # A settled row fences older holds in this exact scope.
                found = row if is_open else None
                break
            if found is None:
                return None
            full = self._query("SELECT * FROM pending_requests WHERE rowid = ?", (found["rowid"],))
            if full and full[0]["status"] in ("pending", "expired"):
                try:
                    decoded = _row_to_pending(full[0])
                except HoldDataError:
                    # Scope is established: a corrupt newer hold fences older holds!
                    return None
                return decoded if decoded.status in ("pending", "expired") else None

    def earlier_hold(self, session_id: str, headers: dict[str, str]) -> Optional[PendingRequest]:
        """The latest open hold of an earlier version for this principal, whatever its model."""
        from .approvals import _parse_strict_headers, same_thread, scope_key

        key = scope_key(session_id, "", headers)
        rows = self._query(
            "SELECT * FROM pending_requests WHERE session_id = ? AND status = 'pending' "
            "AND held_route = '' AND expires_at > ? ORDER BY created_at DESC, rowid DESC",
            (session_id, time.time()),
        )
        for row in rows:
            row_headers = _parse_strict_headers(row["raw_request_headers"])
            if row_headers is None:
                return None
            if not same_thread(row_headers, headers):
                continue
            if scope_key(session_id, "", row_headers) == key:  # type: ignore[arg-type]
                try:
                    return _row_to_pending(row)
                except HoldDataError:
                    return None
        return None

    def _held_for_a_named_thread(self, session_id: str) -> bool:
        """Whether an open hold of this session names its thread."""
        from .approvals import _parse_strict_headers, thread_of

        return any(
            thread_of(_parse_strict_headers(row[0]) or {})
            for row in self._query(
                "SELECT raw_request_headers FROM pending_requests "
                "WHERE session_id = ? AND status IN ('pending', 'expired')",
                (session_id,),
            )
        )

    def _has_corrupt_open_hold(
        self, session_id: str, headers: Optional[dict[str, str]] = None
    ) -> bool:
        """Whether *session_id* has any open ('pending'/'expired') hold that cannot be decoded.

        With the ``headers`` of a request, one that names another thread does not count.
        """
        if not session_id:
            return False
        from .approvals import _parse_strict_headers, same_thread

        rows = self._query(
            "SELECT * FROM pending_requests "
            "WHERE session_id = ? AND status IN ('pending', 'expired') "
            "ORDER BY created_at DESC, rowid DESC",
            (session_id,),
        )
        for row in rows:
            held = _parse_strict_headers(row["raw_request_headers"])
            if headers is not None and held is not None:
                if not same_thread(held, headers):
                    continue
            try:
                decoded = _row_to_pending(row)
            except HoldDataError:
                return True
            if decoded.status not in ("pending", "expired"):
                return True  # Its question digest is damaged.
        return False

    def discard_expired(
        self, session_id: str, *, keep_id: str = "", headers: Optional[dict[str, str]] = None
    ) -> None:
        """Supersede expired holds without touching another session, active hold, or committed transfer.

        Most requests have nothing to discard. A read on the session index
        decides that without taking the write lock; it reads the database,
        so it also sees holds that another process stored. With the ``headers`` of
        a request, the holds of another thread, and a batch of another agent,
        still wait for a late reply.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema
        from .approvals import _parse_strict_headers, same_thread, scope_key

        def owned(model: str, stored: dict[str, str], headers: dict[str, str]) -> bool:
            # A batch is held without a model.
            same_agent = scope_key("", "", stored) == scope_key("", "", headers)
            return same_thread(stored, headers) and (same_agent or bool(model))

        def superseded(rows: list[Any]) -> list[str]:
            held = [(row[0], _parse_strict_headers(row[1]), row[2]) for row in rows]
            return [
                name
                for name, stored, model in held
                if headers is None or stored is None or owned(model, stored, headers)
            ]

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        params = (session_id, time.time(), keep_id)
        expired = (
            "SELECT pending_id, raw_request_headers, model FROM pending_requests "  # nosec B608 - constant
            "WHERE session_id = ? AND status IN ('pending', 'expired') "
            f"AND expires_at <= ? AND pending_id != ? AND {_NO_TRANSFER_RECORD}"
        )
        if not superseded(self._query(expired, params)):
            return
        with _sqlite._purge_after(self.path), self._write() as conn:
            for pending_id in superseded(conn.execute(expired, params).fetchall()):
                _close_hold(conn, pending_id, "discarded")

    # -- lookup ------------------------------------------------------------
    def get_by_session(self, session_id: str) -> Optional[PendingRequest]:
        """Most recent valid pending request for the given session, or None."""
        if not session_id:
            return None
        rows = self._query(
            """SELECT * FROM pending_requests
               WHERE session_id = ? AND status = 'pending' AND expires_at > ?
               ORDER BY created_at DESC, rowid DESC""",
            (session_id, time.time()),
        )
        for row in rows:
            try:
                return _row_to_pending(row)
            except HoldDataError:
                continue
        return None

    def get_by_id(self, pending_id: str) -> Optional[PendingRequest]:
        row = self._query_one(
            "SELECT * FROM pending_requests WHERE pending_id = ?",
            (pending_id,),
        )
        return _row_to_pending(row) if row else None

    def _states(self, pending_ids: Iterable[str]) -> set[str]:
        """The states of these holds. A live one is ``pending``, and one past its time is not."""
        found = set()
        for pending_id in pending_ids:
            row = self._query_one(
                "SELECT CASE WHEN status = 'pending' AND expires_at <= ? THEN 'expired' "
                "ELSE status END FROM pending_requests WHERE pending_id = ?",
                (time.time(), pending_id),
            )
            if row is not None:
                found.add(str(row[0]))
        return found

    def _get_with_generation(self, pending_id: str) -> Optional[tuple[PendingRequest, int]]:
        """Read-only lookup returning ``(PendingRequest, generation)`` bound to SQLite ``rowid``.

        Lifecycle stability: ``pending_requests`` uses a freshly generated random
        ``pending_id`` primary key per hold, rows are never deleted or reused in
        place, so ``VACUUM`` (the one-time migration and the confirmed disposal of
        historical records) keeps their numbers. Combined with ``request_hash``, ``expires_at``,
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
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[PendingRequest]:
        """Anti-loop: was this request blocked recently in this session?

        Returns the most-recent matching row regardless of status (so we can
        return the same block response without re-running the estimator). With
        ``headers`` only a block of the same thread counts.
        """
        if not session_id:
            return None
        from .approvals import _parse_strict_headers, same_thread

        rows = self._query(
            """SELECT * FROM pending_requests
               WHERE request_hash = ? AND session_id = ? AND created_at > ?
               ORDER BY created_at DESC""",
            (request_hash, session_id, time.time() - within_seconds),
        )
        for row in rows:
            held = _parse_strict_headers(row["raw_request_headers"])
            if headers is not None and held is not None:
                if not same_thread(held, headers):
                    continue
            try:
                return _row_to_pending(row)
            except HoldDataError:
                return None
        return None

    # -- consume / discard -------------------------------------------------
    def consume(self, pending_id: str) -> Optional[PendingRequest]:
        """Return the pending request and mark it consumed if still live.

        Atomic: only succeeds once and strictly while ``expires_at > now`` and
        no transfer commit record exists for ``pending_id``.
        The UPDATE is conditioned on ``status='pending' AND expires_at > ?``
        and gated on rowcount, so of N concurrent callers at most one wins
        the transition and an expired hold is never replayed. Nor is a hold
        that an earlier version stored.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        with _sqlite._purge_after(self.path), self._write() as conn:
            if _transfer_recorded(conn, pending_id):
                return None
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None or row["status"] != "pending" or not row["held_route"]:
                return None
            if not _is_finite_ts(row["expires_at"]) or float(row["expires_at"]) <= time.time():
                return None
            # Decode before the claim: afterwards the row has no request to return.
            try:
                parsed = _row_to_pending(row)
            except HoldDataError:
                return None
            now = time.time()
            if float(row["expires_at"]) <= now:
                return None
            cur = conn.execute(
                "UPDATE pending_requests SET status='consumed' "
                "WHERE pending_id = ? AND status = 'pending' "
                "AND typeof(expires_at) IN ('integer', 'real') AND expires_at > ? "
                "AND held_route != ''",
                (pending_id, now),
            )
            if cur.rowcount != 1:
                return None
            _forget(conn, pending_id)
        return replace(parsed, status="consumed")

    def discard(self, pending_id: str) -> bool:
        from .approvals import _ensure_schema as _ensure_approvals_schema

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        with _sqlite._purge_after(self.path), self._write() as conn:
            if _transfer_recorded(conn, pending_id):
                return False
            return _close_hold(conn, pending_id, "discarded")

    def retire(self, pending_id: str) -> bool:
        """Drop a hold that can never be sent, so that its request can get a new one.

        A discarded hold still answers the same request for a short time.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        with _sqlite._purge_after(self.path), self._write() as conn:
            if _transfer_recorded(conn, pending_id):
                return False
            cur = conn.execute(
                "UPDATE pending_requests SET status='retired' "
                "WHERE pending_id = ? AND status = 'pending'",
                (pending_id,),
            )
            if cur.rowcount:
                _forget(conn, pending_id)
            return cur.rowcount == 1

    def _commit_transfer(
        self,
        *,
        pending_id: str,
        expected_generation: int,
        expected_request_hash: str,
        expected_expires_at: float,
        expected_held_route: str,
        stage_nonce: str = "",
        seed_digest: str = "",
        confirmation_digest: str = "",
        destination: str = "",
        store_fingerprint: str = "",
        now: Optional[float] = None,
        now_fn: Optional[Any] = None,
    ) -> tuple[bool, str, float]:
        """Atomically transition a live hold from ``pending`` to ``transferred``.

        Performs strictly SQLite work inside one ``BEGIN IMMEDIATE`` transaction
        (zero filesystem I/O inside the DB lock), evaluates expiry against a fresh
        clock reading inside the write transaction immediately before the conditional
        UPDATE, and atomically records the winning attempt's staging nonce and
        digests in ``expired_approval_uses`` (zero DDL changes). The staged seed
        replaces the held request, so the same transaction forgets the request.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))

        with _sqlite._purge_after(self.path), self._write() as conn:
            tx_now = (
                float(now_fn())
                if now_fn is not None
                else (float(now) if now is not None else time.time())
            )
            row = conn.execute(
                "SELECT rowid AS _tpk_generation, status, expires_at, request_hash, "
                "held_route FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None:
                return False, "hold_not_found", tx_now
            status = str(row["status"])
            if status == "consumed":
                return False, "hold_already_consumed", tx_now
            if status == "transferred":
                return False, "hold_already_transferred", tx_now
            if status == "discarded":
                return False, "hold_cancelled", tx_now
            if status == "retired":
                return False, "hold_retired", tx_now
            if not _is_finite_ts(row["expires_at"]):
                return False, "corrupt_expires_at", tx_now
            if status == "expired" or float(row["expires_at"]) <= tx_now:
                return False, "hold_expired", tx_now
            if status != "pending":
                return False, "hold_unavailable", tx_now
            existing_commit = conn.execute(
                "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? LIMIT 1",
                (f"transfer:{pending_id}",),
            ).fetchone()
            if existing_commit is not None:
                return False, "commit_record_conflict", tx_now
            if (
                int(row["_tpk_generation"]) != expected_generation
                or str(row["request_hash"]) != expected_request_hash
                or float(row["expires_at"]) != expected_expires_at
                or str(row["held_route"]) != expected_held_route
            ):
                return False, "stale_generation", tx_now
            cur = conn.execute(
                "UPDATE pending_requests SET status='transferred' "
                "WHERE pending_id = ? AND rowid = ? AND status = 'pending' "
                "AND expires_at > ?",
                (pending_id, expected_generation, tx_now),
            )
            if cur.rowcount != 1:
                return False, "hold_unavailable", tx_now
            if stage_nonce:
                meta_payload: dict[str, Any] = {
                    "v": 1,
                    "nonce": stage_nonce,
                    "seed_digest": seed_digest,
                    "confirmation_digest": confirmation_digest,
                    "destination": destination,
                    "generation": expected_generation,
                    "expires_at": expected_expires_at,
                    "committed_at": tx_now,
                }
                if store_fingerprint:
                    meta_payload["store_fingerprint"] = store_fingerprint
                commit_meta = json.dumps(
                    meta_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    allow_nan=False,
                )
                conn.execute(
                    "INSERT OR REPLACE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (f"transfer:{pending_id}", commit_meta, tx_now),
                )
            _forget(conn, pending_id)
        return True, "transferred", tx_now

    def _ended_without_transfer(self, pending_id: str) -> bool:
        """Whether this hold can no longer be transferred.

        The write lock waits for a transfer that is about to commit. Elapsed time alone is
        no end, and a stored end is final.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        with self._write() as conn:
            row = conn.execute(
                "SELECT 1 FROM pending_requests WHERE pending_id = ? "
                "AND status IN ('consumed', 'discarded', 'retired', 'expired')",
                (pending_id,),
            ).fetchone()
            return row is not None and not _transfer_recorded(conn, pending_id)

    def _get_transfer_commit_record(
        self, pending_id: str
    ) -> tuple[Literal["absent", "valid", "invalid"], Optional[dict[str, Any]]]:
        """Read and strictly validate the winning transfer commit metadata in SQLite.

        Distinguishes an absent legacy record (``("absent", None)``) from a
        present but malformed/corrupted commit record (``("invalid", None)``).
        """
        if not pending_id:
            return "absent", None
        from .approvals import _ensure_schema as _ensure_approvals_schema

        row = _sqlite.query_one(
            self.path,
            "SELECT reply_hash, used_at FROM expired_approval_uses "
            "WHERE scope_key = ? ORDER BY used_at DESC LIMIT 1",
            (f"transfer:{pending_id}",),
            (_ensure_schema, _ensure_approvals_schema),
        )
        if row is None:
            return "absent", None
        try:
            raw = row[0] if not isinstance(row, sqlite3.Row) else row["reply_hash"]
            row_used_at = row[1] if not isinstance(row, sqlite3.Row) else row["used_at"]
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or data.get("v") != 1
                or not isinstance(data.get("nonce"), str)
                or not _NONCE_HEX_RE.fullmatch(data["nonce"])
                or not isinstance(data.get("seed_digest"), str)
                or not _SHA256_HEX_RE.fullmatch(data["seed_digest"])
                or not isinstance(data.get("confirmation_digest"), str)
                or not _SHA256_HEX_RE.fullmatch(data["confirmation_digest"])
                or not isinstance(data.get("destination"), str)
                or not data["destination"]
                or type(data.get("generation")) is not int
                or data["generation"] < 1
                or not _is_finite_ts(data.get("expires_at"))
                or not _is_finite_ts(data.get("committed_at"))
                or not _is_finite_ts(row_used_at)
                or float(data["committed_at"]) >= float(data["expires_at"])
                or float(data["committed_at"]) != float(row_used_at)
                or (
                    "store_fingerprint" in data
                    and (
                        not isinstance(data["store_fingerprint"], str)
                        or not data["store_fingerprint"]
                    )
                )
            ):
                return "invalid", None
            return "valid", data
        except Exception:
            return "invalid", None

    def _cancel_hold(
        self,
        pending_id: str,
        *,
        expected_generation: Optional[int] = None,
        revoke_session_approvals: bool = False,
        require_open_transition: bool = False,
        reply_revoke_scope: Optional[tuple[str, str]] = None,
        seen_at: Optional[float] = None,
    ) -> tuple[bool, str, int]:
        """Atomically end a hold and revoke session approvals in one SQLite transaction.

        - Always derives the primary principal strictly from the held row's own
          ``raw_request_headers`` (never blindly trusting a reply's headers). When
          ``reply_revoke_scope=(reply_sess_key, reply_model_key)`` is also supplied
          (e.g. an agent-scoped reply resolving an unscoped fallback hold), revokes
          both scopes inside the same transaction.
        - When ``require_open_transition=True`` (used by TokenPakGuard terminal cancel
          paths), strictly requires transitioning ``pending``/``expired`` ->
          ``discarded`` (``rowcount == 1``) so a competing transfer or replay that
          already closed the hold NEVER falsely reports cancellation or writes
          ``revoked:v1``.
        - Rejects empty, whitespace, malformed, non-dict, or non-string-principal
          ``raw_request_headers`` without treating them as ``{}``. When target or
          sibling session hold headers are corrupted, still discards the hold,
          omits the ``revoked:v1`` marker, and returns ``(False, reason, gen)``.
        - A grant made after ``seen_at``, when the cancel arrived, stays.
        """
        from .approvals import _ensure_schema as _ensure_approvals_schema
        from .approvals import _parse_strict_headers, _revoke_session_in_tx, scope_key

        _sqlite.ensure_schema(self.path, (_ensure_approvals_schema,))
        cancel_marker_scope = f"cancel:{pending_id}"

        with _sqlite._purge_after(self.path), self._write() as conn:
            row = conn.execute(
                "SELECT rowid AS _tpk_generation, status, session_id, model, "
                "raw_request_headers, expires_at FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None:
                return False, "hold_not_found", 0
            gen = int(row["_tpk_generation"])
            status = str(row["status"])
            corrupt_expires = not _is_finite_ts(row["expires_at"])
            if status == "consumed":
                return False, "hold_already_consumed", gen
            if status == "transferred":
                return False, "hold_already_transferred", gen
            if status == "retired":
                return False, "hold_retired", gen
            if _transfer_recorded(conn, pending_id):
                return False, "hold_already_transferred", gen
            if expected_generation is not None and gen != expected_generation:
                return False, "stale_generation", gen
            if status not in ("pending", "expired", "discarded"):
                return False, "hold_unavailable", gen

            already_revoked = (
                conn.execute(
                    "SELECT 1 FROM expired_approval_uses "
                    "WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
                    (cancel_marker_scope,),
                ).fetchone()
                is not None
            )
            if status == "discarded":
                if require_open_transition:
                    return False, "hold_already_cancelled", gen
                if already_revoked:
                    # Completed cancellation retry: never revoke approvals granted later.
                    return True, "hold_already_cancelled", gen

            # Stop the hold immediately inside this transaction even if revocation metadata
            # is damaged, so neither replay nor transfer can proceed.
            if status in ("pending", "expired"):
                if not _close_hold(conn, pending_id, "discarded"):
                    return False, "hold_unavailable", gen

            session_id = str(row["session_id"] or "")
            if revoke_session_approvals:
                if session_id:
                    hdrs = _parse_strict_headers(row["raw_request_headers"])
                    if hdrs is None:
                        # Hold is discarded, but principal cannot be trusted -> omit revoked:v1
                        # marker so retry after header repair can complete approval revocation.
                        return False, "corrupted_hold_headers", gen
                    model = str(row["model"] or "")
                    sess_key = scope_key(session_id, "", hdrs)  # type: ignore[arg-type]
                    model_key = scope_key(session_id, model, hdrs)  # type: ignore[arg-type]
                    corrupted_other = _revoke_session_in_tx(
                        conn,
                        sess_key,
                        model_key,
                        session_id=session_id,
                        seen_at=seen_at,
                    )
                    if reply_revoke_scope is not None:
                        reply_sess_key, reply_model_key = reply_revoke_scope
                        if reply_sess_key != sess_key or reply_model_key != model_key:
                            corrupted_other += _revoke_session_in_tx(
                                conn,
                                reply_sess_key,
                                reply_model_key,
                                session_id=session_id,
                                seen_at=seen_at,
                            )
                    if corrupted_other > 0:
                        return False, "corrupted_session_hold_headers", gen
                    if corrupt_expires:
                        # Hold is discarded and session approvals revoked, but corrupt expires_at
                        # prevents marking cancellation cleanly complete (omit revoked:v1).
                        return False, "corrupt_expires_at", gen
                    conn.execute(
                        "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                        (cancel_marker_scope, "revoked:v1", time.time()),
                    )
                else:
                    if corrupt_expires:
                        return False, "corrupt_expires_at", gen
                    conn.execute(
                        "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                        (cancel_marker_scope, "revoked:v1", time.time()),
                    )
            elif corrupt_expires:
                return False, "corrupt_expires_at", gen

            return True, "hold_cancelled", gen

    def expire_old(self) -> int:
        """Mark all pending rows past their expires_at as expired. Returns count."""
        with self._write() as conn:
            expired = _expire(conn)
        # A transfer or cancel in another process may have left its purge unfinished.
        _sqlite._purge_if_needed(
            self.path, changed=expired > 0 or _sqlite._wal_has_frames(self.path)
        )
        return expired


#: What a hold of an earlier version has in the columns that came later.
_LATER_COLUMNS = {
    "projected_input_tokens": None,
    "block_response": None,
    "held_route": "",
    "expired_question": None,
}


def peek_hold(path: Path | str, pending_id: str) -> Optional[tuple[PendingRequest, int]]:
    """As ``PendingStore._get_with_generation``, but the store stays exactly as it is."""
    sql = "SELECT rowid AS _tpk_generation, * FROM pending_requests WHERE pending_id = ?"
    for row in _sqlite.query_unchanged(path, sql, (pending_id,)):
        return _row_to_pending({**_LATER_COLUMNS, **row}), int(row["_tpk_generation"])
    return None


def _row_to_pending(row: sqlite3.Row | dict[str, Any]) -> PendingRequest:
    from .approvals import _parse_strict_headers

    headers = _parse_strict_headers(row["raw_request_headers"])
    if headers is None:
        raise HoldDataError("corrupted_hold_headers", "Persisted raw_request_headers is invalid")
    if not _is_finite_ts(row["expires_at"]):
        raise HoldDataError("corrupt_expires_at", "Persisted expires_at is not a finite timestamp")
    blob = row["raw_request_blob"]
    # ``_forget`` leaves an empty blob on a settled hold, and on an expired one
    # together with its question digest. Any other empty blob is damage.
    forgotten = blob == b"" and (
        row["status"] not in ("pending", "expired")
        or (row["status"] == "expired" and row["expired_question"] is not None)
    )
    body = b"" if forgotten else _decompress_bounded(blob)
    # An open hold without a route is of an earlier version, and nothing can approve
    # it. After its time it can still approve a late reply, before and after the sweep.
    past_due = row["status"] == "expired" or row["expires_at"] <= time.time()
    can_approve = not forgotten and (row["held_route"] or past_due)
    if can_approve and row["request_hash"] != hash_request(body, row["model"]):
        raise HoldDataError("hash_mismatch", "Persisted request does not match its hash")
    try:
        question = _asked(row["expired_question"], row["status"])
    except ValueError:
        question = ""  # ContextApprovals.last_question refuses each reply then.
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
        raw_request_blob=body,
        raw_request_headers=headers,  # type: ignore[arg-type]
        target_url=row["target_url"],
        status=row["status"],
        projected_input_tokens=row["projected_input_tokens"],
        block_response=row["block_response"],
        held_route=row["held_route"],
        question=question,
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


# `peek_hold` is a helper of the guard and stays out of the public API.
__all__ = [
    "HELD_ROUTE",
    "HoldDataError",
    "PendingRequest",
    "PendingStore",
    "hash_request",
    "redact_headers",
    "reset_schema_cache_for_testing",
]
