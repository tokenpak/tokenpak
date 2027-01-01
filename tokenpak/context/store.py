# SPDX-License-Identifier: Apache-2.0
"""Two-tier lazy content-addressed reference store and resolver (`ctx://` store).

Implements a two-tier lazy context architecture:
- Immutable SHA-256 content-addressed blobs stored in WAL-mode SQLite (O(1) concurrent access).
- Per-recipient access control, TTL expiry, writer-only revocation, and uniform
  ``not_resolvable`` refusal so guessed digests leak no existence information.
- Each writer of the same bytes has a grant of its own: recipients, expiry and revocation.
  The bytes are removed when no grant is valid any more.
- Tier 0 delivers a compact chunk manifest (~30-60 tokens) with zero eager expansion.
- Tier 1 selectively pulls only the exact requested chunk within a configurable byte ceiling
  (default 16 KiB), or a range of a larger one.
- Cache-stable prompt assembly keeps volatile metadata out of the shared prefix.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, suppress
from contextlib import contextmanager as _contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

from . import _store_validation as _check
from .codec import HandoffCodecError, canonical_json, content_sha256

_MAX_RANGE = 16_384
#: A refusal that repeats one of the newest entries is not written again.
_REPEATS, _REPEAT_S = 256, 3600.0
#: So many grants that ended are kept for ``revoke``.
_ENDED = 16
#: So many objects lose their bytes in one call.
_PURGED = 32


@dataclass(frozen=True)
class ChunkManifestEntry:
    """Compact Tier-0 metadata entry describing a stored artifact without its body bytes."""

    sha256: str
    kind: str
    bytes_len: int
    tokens_est: int
    summary: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sha256": self.sha256,
            "kind": self.kind,
            "bytes": self.bytes_len,
            "tokens_est": self.tokens_est,
            "summary": self.summary,
        }


@dataclass
class _Grant:
    """What one writer of an object permits."""

    writer: str
    recipients: List[str]
    kind: str
    summary: str
    created_at: float
    expires_at: float
    revoked_at: Optional[float] = None
    grant_id: str = ""
    parent_grant_id: str = ""
    claim_only: bool = False
    scope_binding: str = ""

    def active(self, now: float) -> bool:
        return self.revoked_at is None and now < self.expires_at

    def allows(self, recipient: str, now: float) -> bool:
        return (
            not self.claim_only
            and self.active(now)
            and (recipient in self.recipients or "*" in self.recipients)
        )


def _grant_active(grant: _Grant, all_grants: Sequence[_Grant], now: float) -> bool:
    """True when *grant* is active — and for a claimed child grant, its parent is too."""
    if not grant.active(now):
        return False
    if not grant.parent_grant_id:
        return True
    return any(
        parent.grant_id == grant.parent_grant_id
        and not parent.parent_grant_id
        and parent.writer == grant.writer
        and parent.active(now)
        for parent in all_grants
    )


def _grant_allows(
    grant: _Grant,
    all_grants: Sequence[_Grant],
    recipient: str,
    now: float,
    *,
    require_claim: bool = False,
) -> bool:
    if grant.claim_only:
        return False
    if require_claim and not grant.parent_grant_id:
        return False
    return _grant_active(grant, all_grants, now) and (
        recipient in grant.recipients or "*" in grant.recipients
    )


_CORE_GRANT_KEYS = frozenset(
    {"writer", "recipients", "kind", "summary", "created_at", "expires_at", "revoked_at"}
)
_OPTIONAL_GRANT_KEYS = frozenset({"grant_id", "parent_grant_id", "claim_only", "scope_binding"})
_PRIMARY_META_KEY = "__primary_meta__"


#: When nobody needs the bytes any more. An older version revokes the one grant of a row and
#: keeps the bytes. In a row with other grants, the columns have the latest end.
_END = (
    "CASE WHEN revoked_at IS NULL OR instr(recipients_json, '{\"writer\"') "
    "THEN expires_at ELSE 0 END"
)
#: The same for a grant in ``ctx_scoped_grants``.
_SCOPED_END = "CASE WHEN revoked_at IS NULL THEN expires_at ELSE 0 END"
#: Whether a row still has a summary, also one of another writer in ``recipients_json``.
_SUMMARIES = (
    "(summary <> '' OR instr(replace(recipients_json, '\"summary\": \"\"', ''), '\"summary\": \"'))"
)
_SIZE = "CAST(bytes_len AS INTEGER)"  # Also if the row is damaged.
_GRANT = "writer, recipients_json, kind, summary, created_at, expires_at, revoked_at"


def _load_grants(row: Sequence[Any]) -> List[_Grant]:
    """The grants in one row of ``ctx_objects``.

    The columns hold the grant that lasts longest. ``recipients_json`` is the list of its
    recipients, as in older versions, optional primary grant metadata when scoped, then one
    object for the grant of each other writer/manifest.
    An older version refuses the recipients in the objects, and its ``put`` stops at them.
    """
    try:
        entries = json.loads(row[1])
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    names = [entry for entry in entries if isinstance(entry, str)]
    primary_grant_id = ""
    primary_parent_grant_id = ""
    primary_claim_only = False
    primary_scope_binding = ""
    other_entries: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if set(entry.keys()) == {_PRIMARY_META_KEY} and isinstance(entry[_PRIMARY_META_KEY], dict):
            meta = entry[_PRIMARY_META_KEY]
            gid = meta.get("grant_id", "")
            pgid = meta.get("parent_grant_id", "")
            co = meta.get("claim_only", False)
            sb = meta.get("scope_binding", "")
            if (
                isinstance(gid, str)
                and isinstance(pgid, str)
                and isinstance(co, bool)
                and isinstance(sb, str)
            ):
                primary_grant_id = gid
                primary_parent_grant_id = pgid
                primary_claim_only = co
                primary_scope_binding = sb
            continue
        other_entries.append(entry)
    primary = {
        "writer": row[0],
        "recipients": names,
        "kind": row[2],
        "summary": row[3],
        "created_at": row[4],
        "expires_at": _check.MAX_TIME if row[5] == float("inf") else row[5],
        "revoked_at": row[6],
        "grant_id": primary_grant_id,
        "parent_grant_id": primary_parent_grant_id,
        "claim_only": primary_claim_only,
        "scope_binding": primary_scope_binding,
    }
    found: List[Dict[str, Any]] = [primary, *other_entries]
    loaded: List[_Grant] = []
    for entry in found:
        if not _is_grant(entry):
            continue
        loaded.append(
            _Grant(
                writer=entry["writer"],
                recipients=entry["recipients"],
                kind=entry["kind"],
                summary=entry["summary"],
                created_at=entry["created_at"],
                expires_at=entry["expires_at"],
                revoked_at=entry["revoked_at"],
                grant_id=entry.get("grant_id", ""),
                parent_grant_id=entry.get("parent_grant_id", ""),
                claim_only=bool(entry.get("claim_only", False)),
                scope_binding=entry.get("scope_binding", ""),
            )
        )
    return loaded


def _is_grant(entry: Dict[str, Any]) -> bool:
    keys = set(entry.keys())
    if not _CORE_GRANT_KEYS.issubset(keys) or not keys.issubset(
        _CORE_GRANT_KEYS | _OPTIONAL_GRANT_KEYS
    ):
        return False
    names = entry.get("recipients")
    return (
        all(isinstance(entry[key], str) for key in ("writer", "kind", "summary"))
        and isinstance(entry.get("grant_id", ""), str)
        and isinstance(entry.get("parent_grant_id", ""), str)
        and isinstance(entry.get("claim_only", False), bool)
        and isinstance(entry.get("scope_binding", ""), str)
        and isinstance(names, list)
        and all(isinstance(name, str) for name in names)
        and _check.finite(entry["created_at"]) is not None
        and _check.finite(entry["expires_at"]) is not None
        and (entry["revoked_at"] is None or _check.finite(entry["revoked_at"]) is not None)
    )


def _serialize_other_grant(grant: _Grant) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "writer": grant.writer,
        "recipients": grant.recipients,
        "kind": grant.kind,
        "summary": grant.summary,
        "created_at": grant.created_at,
        "expires_at": grant.expires_at,
        "revoked_at": grant.revoked_at,
    }
    if grant.grant_id:
        out["grant_id"] = grant.grant_id
    if grant.parent_grant_id:
        out["parent_grant_id"] = grant.parent_grant_id
    if grant.claim_only:
        out["claim_only"] = True
    if grant.scope_binding:
        out["scope_binding"] = grant.scope_binding
    return out


def _without_summaries(recipients_json: Any) -> str:
    """``recipients_json`` of an object that nobody can read, without the text of its grants."""

    def clean(entry: Dict[str, Any]) -> Dict[str, Any]:
        return {**entry, "summary": ""} if entry.get("summary") else entry

    try:
        return json.dumps(json.loads(recipients_json, object_hook=clean))
    except (TypeError, ValueError, RecursionError):
        return "[]"  # A damaged list names no reader, but it can have words of a summary.


def _save_grants(conn: sqlite3.Connection, digest: str, grants: List[_Grant], now: float) -> None:
    for grant in grants:
        if not _grant_active(grant, grants, now):
            grant.summary = ""
    # The end of the first one tells when the bytes can go, see ``_END``.
    first, *others = sorted(
        grants, key=lambda g: (g.revoked_at is None, g.expires_at), reverse=True
    )
    payload: List[Any] = [*first.recipients]
    if first.grant_id or first.parent_grant_id or first.claim_only or first.scope_binding:
        meta: Dict[str, Any] = {
            "grant_id": first.grant_id,
            "parent_grant_id": first.parent_grant_id,
        }
        if first.claim_only:
            meta["claim_only"] = True
        if first.scope_binding:
            meta["scope_binding"] = first.scope_binding
        payload.append({_PRIMARY_META_KEY: meta})
    payload.extend(_serialize_other_grant(grant) for grant in others)
    conn.execute(
        "UPDATE ctx_objects SET writer=?, recipients_json=?, kind=?, summary=?, created_at=?, "
        "expires_at=?, revoked_at=? WHERE sha256=?",
        (
            first.writer,
            json.dumps(payload),
            first.kind,
            first.summary,
            first.created_at,
            first.expires_at,
            first.revoked_at,
            digest,
        ),
    )


@_contextmanager
def _without_waiting(conn: sqlite3.Connection) -> Iterator[None]:
    """For work that a later call can do too: stop it if the store is locked or the disk is full."""
    (timeout,) = conn.execute("PRAGMA busy_timeout").fetchone()
    conn.execute("PRAGMA busy_timeout=0")
    try:
        with suppress(sqlite3.OperationalError):
            yield
    finally:
        conn.execute(f"PRAGMA busy_timeout={timeout}")


def _real(now: float) -> float:
    """*now*, but not after the clock. A question about a later time must remove nothing."""
    return min(now, time.time())


def _audit_hashes(conn: sqlite3.Connection) -> Optional[List[str]]:
    """The hash of each entry in ``ctx_audit``, or None if the chain is broken."""
    hashes: List[str] = []
    prev = "0" * 64
    for at, action, actor, digest, outcome, row_prev, entry_hash in conn.execute(
        "SELECT at, action, actor, sha256, outcome, prev_sha256, entry_sha256 "
        "FROM ctx_audit ORDER BY seq ASC"
    ):
        rec = {
            "at": at,
            "action": action,
            "actor": actor,
            "sha256": digest,
            "outcome": outcome,
            "prev_sha256": row_prev,
        }
        try:
            if row_prev != prev or content_sha256(rec) != entry_hash:
                return None
        except HandoffCodecError:
            return None
        hashes.append(entry_hash)
        prev = entry_hash
    return hashes


class ContextStore:
    """SQLite WAL-backed content-addressed artifact store with a grant for each writer.

    Each call opens the database, uses one transaction and closes it again. If the
    database is locked or damaged, a call raises ``HandoffCodecError`` with the code
    ``store_unavailable``.

    A withdrawal or an end removes the bytes and the summary of an object from the file and
    its log. If another process reads the store at that moment, they go when the last reader
    has ended and any process calls the store again or closes it as the last one.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HandoffCodecError("store_unavailable", str(exc)) from exc
        self._init_schema()

    def close(self) -> None:
        """Do nothing: no connection stays open between two calls."""

    @_contextmanager
    def _connect(self, *, write_at: Optional[float] = None) -> Iterator[sqlite3.Connection]:
        """A connection, closed at the end.

        With *write_at*, the time of the caller, it has the write lock before the first read.
        """
        try:
            with closing(
                sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            ) as conn:
                # Only a new file changes its mode. SQLite does not wait for a lock here, so
                # another process can be first. The connection works in both modes.
                with suppress(sqlite3.OperationalError):
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA secure_delete=ON")  # Removed bytes become zeros.
                if self._log_has_pages():
                    self._write_back(conn)
                if write_at is not None:
                    self._purge(conn, _real(write_at))
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
        except sqlite3.Error as exc:
            raise HandoffCodecError("store_unavailable", str(exc)) from exc

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ctx_objects (
                    sha256 TEXT PRIMARY KEY,
                    writer TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    recipients_json TEXT NOT NULL,
                    body BLOB NOT NULL,
                    bytes_len INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL
                );
                CREATE TABLE IF NOT EXISTS ctx_audit (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    at REAL NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    prev_sha256 TEXT NOT NULL,
                    entry_sha256 TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ctx_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    writer TEXT NOT NULL,
                    scope_binding TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL
                );
                CREATE TABLE IF NOT EXISTS ctx_scoped_grants (
                    grant_id TEXT NOT NULL,
                    parent_grant_id TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    writer TEXT NOT NULL,
                    recipients_json TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL,
                    claim_only INTEGER NOT NULL DEFAULT 1,
                    scope_binding TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (grant_id, parent_grant_id, digest)
                );
                CREATE TABLE IF NOT EXISTS ctx_scoped_blobs (
                    sha256 TEXT PRIMARY KEY,
                    body BLOB NOT NULL,
                    bytes_len INTEGER NOT NULL
                );
                """
            )
            # A store of an older version can be locked or write-protected. It works without.
            with _without_waiting(conn):
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_objects_stored "
                    f"ON ctx_objects ({_END}) WHERE LENGTH(body) > 0"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_objects_summaries "
                    f"ON ctx_objects ({_END}) WHERE {_SUMMARIES}"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_scoped_grants_summaries "
                    f"ON ctx_scoped_grants ({_SCOPED_END}) WHERE summary <> ''"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_scoped_grants_by_digest "
                    "ON ctx_scoped_grants (digest)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_scoped_grants_by_parent "
                    "ON ctx_scoped_grants (parent_grant_id)"
                )

    def _audit(
        self,
        conn: sqlite3.Connection,
        action: str,
        actor: str,
        digest: str,
        outcome: str,
        now: float,
    ) -> None:
        row = conn.execute(
            "SELECT entry_sha256 FROM ctx_audit ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev = row[0] if row else "0" * 64
        rec = {
            "at": round(now, 6),
            "action": action,
            "actor": actor,
            "sha256": digest,
            "outcome": outcome,
            "prev_sha256": prev,
        }
        entry_hash = content_sha256(rec)
        conn.execute(
            "INSERT INTO ctx_audit (at, action, actor, sha256, outcome, prev_sha256, entry_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rec["at"], action, actor, digest, outcome, prev, entry_hash),
        )

    def _refusal(
        self,
        conn: sqlite3.Connection,
        action: str,
        actor: str,
        digest: str,
        now: float,
        code: str,
        detail: str = "artifact unavailable or unauthorized",
    ) -> HandoffCodecError:
        """Roll back any uncommitted mutations, then commit the refusal audit entry."""
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        # The caller typed these names, and one of them can be a key.
        actor, digest = _check.audit_name(actor), _check.audit_name(digest)[:64]
        conn.execute("BEGIN IMMEDIATE")
        repeated = conn.execute(
            "SELECT 1 FROM (SELECT * FROM ctx_audit ORDER BY seq DESC LIMIT ?) "
            "WHERE action=? AND actor=? AND sha256=? AND outcome=? AND ABS(at - ?) < ?",
            (_REPEATS, action, actor, digest, code, now, _REPEAT_S),
        ).fetchone()
        if repeated is None:
            self._audit(conn, action, actor, digest, code, now)
        conn.execute("COMMIT")
        return HandoffCodecError(code, detail)

    def _has_active_scoped_grant(self, conn: sqlite3.Connection, digest: str, now: float) -> bool:
        """True when *digest* has any active (non-revoked, unexpired) scoped grant."""
        rows = conn.execute(
            "SELECT g.grant_id, g.parent_grant_id, g.writer, g.expires_at, g.revoked_at, "
            "m.revoked_at "
            "FROM ctx_scoped_grants g "
            "LEFT JOIN ctx_manifests m "
            "  ON m.manifest_id = CASE WHEN g.parent_grant_id = '' THEN g.grant_id ELSE g.parent_grant_id END "
            "WHERE g.digest = ?",
            (digest,),
        ).fetchall()
        active_parents: set[tuple[str, str]] = set()
        for gid, pgid, writer, exp, rev, m_rev in rows:
            if not pgid and rev is None and m_rev is None and now < exp:
                active_parents.add((gid, writer))
        if active_parents:
            return True
        return False

    def _scoped_grant_allows(
        self,
        conn: sqlite3.Connection,
        digest: str,
        recipient: str,
        now: float,
        *,
        require_claim: bool = False,
    ) -> Optional[tuple[str, str]]:
        """Return ``(kind, summary)`` if an active non-claim-only scoped grant permits *recipient*."""
        rows = conn.execute(
            "SELECT g.grant_id, g.parent_grant_id, g.writer, g.recipients_json, g.kind, "
            "g.summary, g.expires_at, g.revoked_at, g.claim_only, m.revoked_at "
            "FROM ctx_scoped_grants g "
            "LEFT JOIN ctx_manifests m "
            "  ON m.manifest_id = CASE WHEN g.parent_grant_id = '' THEN g.grant_id ELSE g.parent_grant_id END "
            "WHERE g.digest = ?",
            (digest,),
        ).fetchall()
        active_parents: set[tuple[str, str]] = set()
        for gid, pgid, writer, _rec_j, _k, _s, exp, rev, _co, m_rev in rows:
            if not pgid and rev is None and m_rev is None and now < exp:
                active_parents.add((gid, writer))
        for gid, pgid, writer, rec_json, kind, summary, exp, rev, claim_only, m_rev in rows:
            if claim_only or rev is not None or m_rev is not None or now >= exp:
                continue
            if require_claim and not pgid:
                continue
            if pgid and (pgid, writer) not in active_parents:
                continue
            try:
                recs = json.loads(rec_json)
            except (TypeError, ValueError):
                continue
            if isinstance(recs, list) and (recipient in recs or "*" in recs):
                return kind, summary
        return None

    def _ensure_blob_row_for_scoped_put(
        self,
        conn: sqlite3.Connection,
        digest: str,
        raw: bytes,
        expires_at: float,
    ) -> None:
        """Persist immutable *raw* bytes in ``ctx_scoped_blobs`` isolated from legacy ``ctx_objects``.

        Keeping scoped blobs in their own table ensures older TokenPak versions
        reading or purging ``ctx_objects`` can neither read scoped-only artifacts
        nor erase shared bytes while scoped grants or claims remain active, and
        avoids reserving any sentinel writer name in ``ctx_objects``.
        """
        _ = expires_at
        conn.execute(
            "INSERT OR REPLACE INTO ctx_scoped_blobs (sha256, body, bytes_len) VALUES (?, ?, ?)",
            (digest, raw, len(raw)),
        )

    def _purge(self, conn: sqlite3.Connection, now: float) -> None:
        """Remove the bytes and the summary of a few objects that nobody can read any more.

        Each is a transaction of its own. All at once could take long and fill the disk, for
        example in the first call on an old store. A fault here must not stop the caller.
        """
        with _without_waiting(conn):
            # An older version left the summary, and an object without bytes can have one too.
            found = {
                digest
                for text in ("LENGTH(body) > 0", _SUMMARIES)
                for (digest,) in conn.execute(
                    f"SELECT sha256 FROM ctx_objects WHERE {text} AND {_END} <= ? LIMIT ?",
                    (now, _PURGED),
                ).fetchall()
            }
            purged_any = False
            for digest in found:
                self._remove(conn, f"sha256=? AND {_END} <= ?", digest, now)
                purged_any = True
            ended = conn.execute(
                "SELECT rowid FROM ctx_scoped_grants "
                f"WHERE summary <> '' AND {_SCOPED_END} <= ? LIMIT ?",
                (now, _PURGED),
            ).fetchall()
            for row in ended:
                conn.execute("UPDATE ctx_scoped_grants SET summary='' WHERE rowid=?", row)
                purged_any = True
            scoped_found = conn.execute(
                "SELECT b.sha256 FROM ctx_scoped_blobs b "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM ctx_scoped_grants g "
                "  LEFT JOIN ctx_manifests m "
                "    ON m.manifest_id = CASE WHEN g.parent_grant_id = '' THEN g.grant_id ELSE g.parent_grant_id END "
                "  WHERE g.digest = b.sha256 "
                "    AND g.parent_grant_id = '' "
                "    AND g.revoked_at IS NULL "
                "    AND m.revoked_at IS NULL "
                "    AND g.expires_at > ?"
                ") LIMIT ?",
                (now, _PURGED),
            ).fetchall()
            for (digest,) in scoped_found:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not self._has_active_scoped_grant(conn, digest, now):
                        conn.execute("DELETE FROM ctx_scoped_blobs WHERE sha256=?", (digest,))
                        purged_any = True
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            if purged_any:
                self._write_back(conn)

    def _remove(self, conn: sqlite3.Connection, where: str, *values: object) -> None:
        """Remove the bytes and each summary. What the objects were stays known.

        ``revoked_at`` is for older versions: their ``put`` gives a new end to an expired
        object, but does not store the bytes again. With this mark it stops with an error.
        """
        conn.create_function("without_summaries", 1, _without_summaries)
        conn.execute(
            "UPDATE ctx_objects SET body=x'', summary='', "
            "recipients_json=without_summaries(recipients_json), "
            f"revoked_at=COALESCE(revoked_at, expires_at) WHERE {where}",
            values,
        )

    def _write_back(self, conn: sqlite3.Connection) -> None:
        """Write the removal into the database file now, also if another process has it open.

        A reader in a transaction still needs the old pages, and this does not wait for it.
        The log then keeps its size, so the next call of any process tries again.
        """
        with _without_waiting(conn):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _log_has_pages(self) -> bool:
        """Whether the log is not empty at the start of a call.

        Each call empties it at its end, unless another connection is open. So this is rare,
        and it can be a removal that a reader or the end of a process stopped.
        """
        try:
            return os.path.getsize(os.path.realpath(self.db_path) + "-wal") > 0
        except OSError:
            return False

    def _has_manifest(self, manifest_id: str) -> bool:
        """Whether a publication with this ID was ever finished in this store."""
        with self._connect() as conn:
            return self._grant_id_exists(conn, manifest_id)

    def _grant_id_exists(self, conn: sqlite3.Connection, scoped_id: str) -> bool:
        """True if *scoped_id* was ever used as a manifest/parent grant (active, expired, or revoked)."""
        if conn.execute("SELECT 1 FROM ctx_manifests WHERE manifest_id=?", (scoped_id,)).fetchone():
            return True
        if conn.execute(
            "SELECT 1 FROM ctx_scoped_grants WHERE grant_id=? AND parent_grant_id='' LIMIT 1",
            (scoped_id,),
        ).fetchone():
            return True
        return False

    def _insert_scoped_one_in_tx(
        self,
        conn: sqlite3.Connection,
        raw: bytes,
        *,
        new: _Grant,
        ts: float,
    ) -> ChunkManifestEntry:
        digest = hashlib.sha256(raw).hexdigest()
        existing = conn.execute(
            "SELECT 1 FROM ctx_scoped_grants WHERE grant_id=? AND parent_grant_id='' AND digest=?",
            (new.grant_id, digest),
        ).fetchone()
        if existing is not None:
            raise self._refusal(
                conn,
                "put",
                new.writer,
                digest,
                ts,
                "grant_conflict",
                f"grant_id {new.grant_id!r} already exists (immutable manifest identity)",
            )
        self._ensure_blob_row_for_scoped_put(conn, digest, raw, new.expires_at)
        conn.execute(
            "INSERT INTO ctx_scoped_grants "
            "(grant_id, parent_grant_id, digest, writer, recipients_json, kind, summary, "
            "created_at, expires_at, revoked_at, claim_only, scope_binding) "
            "VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                new.grant_id,
                digest,
                new.writer,
                json.dumps(new.recipients),
                new.kind,
                new.summary,
                new.created_at,
                new.expires_at,
                1 if new.claim_only else 0,
                new.scope_binding,
            ),
        )
        self._audit(conn, "put", new.writer, digest, "ok", ts)
        return ChunkManifestEntry(
            sha256=digest,
            kind=new.kind,
            bytes_len=len(raw),
            tokens_est=max(1, len(raw) // 4),
            summary=new.summary,
        )

    def _insert_one_in_tx(
        self,
        conn: sqlite3.Connection,
        raw: bytes,
        *,
        new: _Grant,
        ts: float,
    ) -> ChunkManifestEntry:
        if new.grant_id:
            return self._insert_scoped_one_in_tx(conn, raw, new=new, ts=ts)
        digest = hashlib.sha256(raw).hexdigest()
        row = conn.execute(f"SELECT {_GRANT} FROM ctx_objects WHERE sha256=?", (digest,)).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO ctx_objects (sha256, body, bytes_len, {_GRANT}) "
                "VALUES (?, ?, ?, '', '[]', '', '', 0, 0, NULL)",
                (digest, raw, len(raw)),
            )
        else:  # Also brings back bytes that were removed or damaged.
            conn.execute(
                "UPDATE ctx_objects SET body=?, bytes_len=? "
                "WHERE sha256=? AND (body IS NOT ? OR bytes_len IS NOT ?)",
                (raw, len(raw), digest, raw, len(raw)),
            )
        grants = _load_grants(row) if row else []
        for old in grants:
            if (
                old.writer == new.writer
                and not old.grant_id
                and not old.parent_grant_id
                and old.active(ts)
            ):
                new.recipients = sorted({*old.recipients, *new.recipients})
                new.expires_at = max(old.expires_at, new.expires_at)
                new.created_at = old.created_at
        others = [
            grant
            for grant in grants
            if not (grant.writer == new.writer and not grant.grant_id and not grant.parent_grant_id)
        ]
        other_ended = [g for g in others if not _grant_active(g, others, _real(ts))]
        valid = [grant for grant in others if _grant_active(grant, others, _real(ts))]
        _save_grants(conn, digest, [new, *valid, *other_ended[:_ENDED]], _real(ts))
        self._audit(conn, "put", new.writer, digest, "ok", ts)
        return ChunkManifestEntry(
            sha256=digest,
            kind=new.kind,
            bytes_len=len(raw),
            tokens_est=max(1, len(raw) // 4),
            summary=new.summary,
        )

    def put_batch_atomic(
        self,
        items: Sequence[tuple[bytes, str, str]],
        *,
        writer: str,
        recipients: Sequence[str],
        ttl_s: float = 86_400,
        max_object_bytes: int = 262_144,
        now: Optional[float] = None,
        expires_at: Optional[float] = None,
        grant_id: str,
        claim_only: bool = True,
        scope_binding: str = "",
    ) -> List[ChunkManifestEntry]:
        """Atomically register an immutable manifest identity and store its artifacts.

        Supports zero-artifact manifests so manifest ownership and revocation
        tombstones remain authoritative even when no blobs are attached.
        Refuses with ``grant_conflict`` if *grant_id* was ever used previously
        (including revoked or expired manifests). Re-checks live wall time
        inside the transaction so a lock wait never commits an already-expired
        publication.
        """
        scoped_id = _check.text(grant_id, "invalid_grant_id").strip()
        validated_writer = _check.text(writer, "invalid_writer")
        validated_recipients = _check.recipients(recipients)
        max_bytes = _check.count(max_object_bytes, "invalid_limit")
        ts = _check.moment(time.time() if now is None else now)
        manifest_expiry = (
            _check.moment(expires_at) if expires_at is not None else _check.expiry(ttl_s, ts)
        )
        prepared: List[tuple[bytes, _Grant]] = []
        summaries: List[str] = []
        seen_digests: set[str] = set()
        for data, kind, summary in items:
            if not isinstance(data, (bytes, bytearray)):
                raise HandoffCodecError("invalid_body", "data must be bytes")
            raw = bytes(data)
            if len(raw) > max_bytes:
                raise HandoffCodecError("object_too_large", f"{len(raw)} > {max_object_bytes}")
            digest = hashlib.sha256(raw).hexdigest()
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            grant = _Grant(
                writer=validated_writer,
                recipients=list(validated_recipients),
                kind=_check.text(kind, "invalid_text", blank=True),
                summary=_check.text(summary, "invalid_text", blank=True).strip()[:200],
                created_at=ts,
                expires_at=manifest_expiry,
                grant_id=scoped_id,
                claim_only=bool(claim_only),
                scope_binding=str(scope_binding or ""),
            )
            prepared.append((raw, grant))
            summaries += (summary, grant.summary)
        _check.no_credential(
            [scoped_id, validated_writer, validated_recipients, scope_binding],
            *(part for raw, grant in prepared for part in (raw, grant.kind)),
            # Complete and shortened: each of them can have a key that the other one hides.
            *summaries,
        )

        entries: List[ChunkManifestEntry] = []
        with self._connect(write_at=ts) as conn:
            live_ts = time.time() if now is None else ts
            if manifest_expiry <= live_ts:
                raise self._refusal(
                    conn,
                    "put",
                    validated_writer,
                    scoped_id,
                    live_ts,
                    "expired_handoff",
                    f"manifest {scoped_id!r} expired before publication could commit",
                )
            if self._grant_id_exists(conn, scoped_id):
                raise self._refusal(
                    conn,
                    "put",
                    validated_writer,
                    scoped_id,
                    live_ts,
                    "grant_conflict",
                    f"grant_id {scoped_id!r} already exists (immutable manifest identity)",
                )
            conn.execute(
                "INSERT INTO ctx_manifests "
                "(manifest_id, writer, scope_binding, created_at, expires_at, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, NULL)",
                (scoped_id, validated_writer, str(scope_binding or ""), live_ts, manifest_expiry),
            )
            for raw, grant in prepared:
                grant.created_at = live_ts
                entries.append(self._insert_scoped_one_in_tx(conn, raw, new=grant, ts=live_ts))
            if not prepared:
                self._audit(conn, "put", validated_writer, scoped_id[:64], "ok", live_ts)
        return entries

    def put(
        self,
        data: bytes,
        *,
        writer: str,
        recipients: Sequence[str],
        kind: str = "artifact",
        summary: str = "",
        ttl_s: float = 86_400,
        max_object_bytes: int = 262_144,
        now: Optional[float] = None,
        grant_id: str = "",
        claim_only: bool = False,
        scope_binding: str = "",
    ) -> ChunkManifestEntry:
        """Store immutable *data* and return its Tier-0 manifest entry.

        When *grant_id* is omitted (legacy mode), a writer's active unscoped
        grant gains the new recipients and later expiry without affecting other
        writers or manifest-scoped grants. When *grant_id* is supplied, the
        grant is strictly isolated in ``ctx_manifests`` / ``ctx_scoped_grants``
        so duplicate artifact digests across distinct manifests never merge
        recipients, TTL, or revocation state, and revoked/foreign ``grant_id``
        values can never be reused.
        """
        if not isinstance(data, (bytes, bytearray)):
            raise HandoffCodecError("invalid_body", "data must be bytes")
        raw = bytes(data)
        if len(raw) > _check.count(max_object_bytes, "invalid_limit"):
            raise HandoffCodecError("object_too_large", f"{len(raw)} > {max_object_bytes}")
        ts = _check.moment(time.time() if now is None else now)
        scoped_id = _check.text(grant_id, "invalid_grant_id", blank=True).strip()
        if grant_id and not scoped_id:
            raise HandoffCodecError("invalid_grant_id", "grant_id cannot be whitespace")
        new = _Grant(
            writer=_check.text(writer, "invalid_writer"),
            recipients=_check.recipients(recipients),
            kind=_check.text(kind, "invalid_text", blank=True),
            summary=_check.text(summary, "invalid_text", blank=True).strip()[:200],
            created_at=ts,
            expires_at=_check.expiry(ttl_s, ts),
            grant_id=scoped_id,
            claim_only=bool(claim_only),
            scope_binding=str(scope_binding or ""),
        )
        _check.no_credential(
            # The complete summary can have a key that the shortened one hides, and the reverse.
            *(raw, new.kind, summary, new.summary),
            [new.writer, new.recipients, scoped_id, new.scope_binding],
        )
        with self._connect(write_at=ts) as conn:
            live_ts = time.time() if now is None else ts
            if scoped_id:
                digest = hashlib.sha256(raw).hexdigest()
                if new.expires_at <= live_ts:
                    raise self._refusal(
                        conn,
                        "put",
                        new.writer,
                        digest,
                        live_ts,
                        "expired_handoff",
                        f"grant {scoped_id!r} expired before commit",
                    )
                if self._grant_id_exists(conn, scoped_id):
                    raise self._refusal(
                        conn,
                        "put",
                        new.writer,
                        digest,
                        live_ts,
                        "grant_conflict",
                        f"grant_id {scoped_id!r} already exists (immutable manifest identity)",
                    )
                conn.execute(
                    "INSERT INTO ctx_manifests "
                    "(manifest_id, writer, scope_binding, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL)",
                    (
                        scoped_id,
                        new.writer,
                        new.scope_binding,
                        live_ts,
                        new.expires_at,
                    ),
                )
                new.created_at = live_ts
                return self._insert_scoped_one_in_tx(conn, raw, new=new, ts=live_ts)
            return self._insert_one_in_tx(conn, raw, new=new, ts=live_ts)

    def _validate_scoped_parent_for_claim(
        self,
        conn: sqlite3.Connection,
        digest: str,
        *,
        pid: str,
        rec: str,
        claimer: str,
        ts: float,
        expected_writer: Optional[str],
        max_expires_at: Optional[float],
        scope_binding: Optional[str],
    ) -> tuple[int, str, str, str, float, str]:
        """Validate parent scoped grant and blob existence, returning claim parameters."""
        about = (conn, "claim", claimer, digest, ts)
        m_row = conn.execute(
            "SELECT revoked_at FROM ctx_manifests WHERE manifest_id=?", (pid,)
        ).fetchone()
        if m_row is not None and m_row[0] is not None:
            raise self._refusal(*about, "not_resolvable")
        blob_row = conn.execute(
            "SELECT bytes_len, LENGTH(body) FROM ctx_scoped_blobs WHERE sha256=?",
            (digest,),
        ).fetchone()
        if blob_row is None:
            raise self._refusal(*about, "not_resolvable")
        size, stored = blob_row
        if stored == 0 and size:
            raise self._refusal(*about, "not_resolvable")
        p_row = conn.execute(
            "SELECT writer, recipients_json, kind, summary, expires_at, revoked_at, scope_binding "
            "FROM ctx_scoped_grants "
            "WHERE grant_id=? AND parent_grant_id='' AND digest=?",
            (pid, digest),
        ).fetchone()
        if p_row is None:
            raise self._refusal(*about, "not_resolvable")
        p_writer, p_rec_json, p_kind, p_summary, p_exp, p_rev, p_scope = p_row
        if p_rev is not None or ts >= p_exp:
            raise self._refusal(*about, "not_resolvable")
        try:
            p_recs = json.loads(p_rec_json)
        except (TypeError, ValueError):
            raise self._refusal(*about, "not_resolvable")
        if not isinstance(p_recs, list) or rec not in p_recs:
            raise self._refusal(*about, "not_resolvable")
        if expected_writer is not None and p_writer != expected_writer:
            raise self._refusal(*about, "not_resolvable")
        if scope_binding is not None and p_scope != scope_binding:
            raise self._refusal(*about, "not_resolvable")
        effective_expiry = min(p_exp, max_expires_at) if max_expires_at is not None else p_exp
        if effective_expiry <= ts:
            raise self._refusal(*about, "not_resolvable")
        return int(size), p_writer, p_kind, p_summary, effective_expiry, p_scope

    def _claim_one_in_tx(
        self,
        conn: sqlite3.Connection,
        digest: str,
        *,
        pid: str,
        rec: str,
        claimer: str,
        ts: float,
        expected_writer: Optional[str] = None,
        max_expires_at: Optional[float] = None,
        scope_binding: Optional[str] = None,
    ) -> ChunkManifestEntry:
        size, p_writer, p_kind, p_summary, effective_expiry, p_scope = (
            self._validate_scoped_parent_for_claim(
                conn,
                digest,
                pid=pid,
                rec=rec,
                claimer=claimer,
                ts=ts,
                expected_writer=expected_writer,
                max_expires_at=max_expires_at,
                scope_binding=scope_binding,
            )
        )
        claim_id = f"claim:{pid}:{claimer}"
        conn.execute(
            "INSERT OR REPLACE INTO ctx_scoped_grants "
            "(grant_id, parent_grant_id, digest, writer, recipients_json, kind, summary, "
            "created_at, expires_at, revoked_at, claim_only, scope_binding) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)",
            (
                claim_id,
                pid,
                digest,
                p_writer,
                json.dumps([claimer]),
                p_kind,
                p_summary,
                ts,
                effective_expiry,
                p_scope,
            ),
        )
        self._audit(conn, "claim", claimer, digest, "ok", ts)
        return ChunkManifestEntry(
            sha256=digest,
            kind=p_kind,
            bytes_len=size,
            tokens_est=max(1, size // 4),
            summary=p_summary,
        )

    def claim_grants_atomic(
        self,
        digests: Sequence[str],
        *,
        parent_grant_id: str,
        recipient: str,
        claim_recipient: str,
        expected_writer: Optional[str] = None,
        max_expires_at: Optional[float] = None,
        scope_binding: Optional[str] = None,
        now: Optional[float] = None,
    ) -> List[ChunkManifestEntry]:
        """Atomically validate and claim all *digests* in one SQLite transaction.

        If any artifact is missing, revoked, expired, or bound to a different
        issuer/scope, the entire transaction rolls back leaving zero partial claims.
        """
        ts = _check.moment(time.time() if now is None else now)
        validated_max_exp = _check.moment(max_expires_at) if max_expires_at is not None else None
        pid = _check.text(parent_grant_id, "invalid_grant_id").strip()
        rec = _check.text(recipient, "invalid_recipient").strip()
        claimer = _check.text(claim_recipient, "invalid_recipient").strip()
        if rec == "*" or claimer == "*":
            raise HandoffCodecError("invalid_recipient", "wildcard recipient is forbidden on claim")
        digest_list = list(dict.fromkeys(digests))
        if any(not _check.is_digest(d) for d in digest_list):
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")

        with self._connect(write_at=ts) as conn:
            if now is None:
                ts = time.time()
            if validated_max_exp is not None and validated_max_exp <= ts:
                raise self._refusal(conn, "claim", claimer, pid, ts, "not_resolvable")
            # Always validate ctx_manifests existence, revocation, expiry, writer, and scope
            # even for zero-artifact manifests so missing/revoked/mismatched handoffs fail closed.
            m_row = conn.execute(
                "SELECT writer, scope_binding, expires_at, revoked_at "
                "FROM ctx_manifests WHERE manifest_id=?",
                (pid,),
            ).fetchone()
            if m_row is None:
                raise self._refusal(conn, "claim", claimer, pid, ts, "not_resolvable")
            m_writer, m_scope, m_exp, m_rev = m_row
            if (
                m_rev is not None
                or ts >= m_exp
                or (expected_writer is not None and m_writer != expected_writer)
                or (scope_binding is not None and m_scope != scope_binding)
            ):
                raise self._refusal(conn, "claim", claimer, pid, ts, "not_resolvable")
            if not digest_list:
                return []
            validated_rows: List[tuple[str, int, str, str, str, float, str]] = []
            for digest in digest_list:
                size, p_writer, p_kind, p_summary, effective_expiry, p_scope = (
                    self._validate_scoped_parent_for_claim(
                        conn,
                        digest,
                        pid=pid,
                        rec=rec,
                        claimer=claimer,
                        ts=ts,
                        expected_writer=expected_writer,
                        max_expires_at=validated_max_exp,
                        scope_binding=scope_binding,
                    )
                )
                validated_rows.append(
                    (digest, size, p_writer, p_kind, p_summary, effective_expiry, p_scope)
                )

            entries: List[ChunkManifestEntry] = []
            claim_id = f"claim:{pid}:{claimer}"
            for (
                digest,
                size,
                p_writer,
                p_kind,
                p_summary,
                effective_expiry,
                p_scope,
            ) in validated_rows:
                conn.execute(
                    "INSERT OR REPLACE INTO ctx_scoped_grants "
                    "(grant_id, parent_grant_id, digest, writer, recipients_json, kind, summary, "
                    "created_at, expires_at, revoked_at, claim_only, scope_binding) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)",
                    (
                        claim_id,
                        pid,
                        digest,
                        p_writer,
                        json.dumps([claimer]),
                        p_kind,
                        p_summary,
                        ts,
                        effective_expiry,
                        p_scope,
                    ),
                )
                self._audit(conn, "claim", claimer, digest, "ok", ts)
                entries.append(
                    ChunkManifestEntry(
                        sha256=digest,
                        kind=p_kind,
                        bytes_len=size,
                        tokens_est=max(1, size // 4),
                        summary=p_summary,
                    )
                )
            return entries

    def claim_grant(
        self,
        digest: str,
        *,
        parent_grant_id: str,
        recipient: str,
        claim_recipient: str,
        expected_writer: Optional[str] = None,
        max_expires_at: Optional[float] = None,
        scope_binding: Optional[str] = None,
        now: Optional[float] = None,
    ) -> ChunkManifestEntry:
        """Bind *claim_recipient* to an active manifest grant *parent_grant_id*.

        The derived claim grant inherits ``min(parent.expires_at, max_expires_at)``
        and is automatically invalidated whenever *parent_grant_id* is revoked or
        expires.
        """
        ts = _check.moment(time.time() if now is None else now)
        validated_max_exp = _check.moment(max_expires_at) if max_expires_at is not None else None
        pid = _check.text(parent_grant_id, "invalid_grant_id").strip()
        rec = _check.text(recipient, "invalid_recipient").strip()
        claimer = _check.text(claim_recipient, "invalid_recipient").strip()
        if rec == "*" or claimer == "*":
            raise HandoffCodecError("invalid_recipient", "wildcard recipient is forbidden on claim")
        if not _check.is_digest(digest):
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        with self._connect(write_at=ts) as conn:
            if now is None:
                ts = time.time()
            return self._claim_one_in_tx(
                conn,
                digest,
                pid=pid,
                rec=rec,
                claimer=claimer,
                ts=ts,
                expected_writer=expected_writer,
                max_expires_at=validated_max_exp,
                scope_binding=scope_binding,
            )

    def has_active_grant(
        self,
        digest: str,
        *,
        grant_id: str,
        recipient: str,
        expected_writer: Optional[str] = None,
        scope_binding: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Return True iff *digest* has an active parent grant *grant_id* allowing *recipient*."""
        ts = _check.moment(time.time() if now is None else now)
        gid = _check.text(grant_id, "invalid_grant_id").strip()
        rec = _check.text(recipient, "invalid_recipient").strip()
        if rec == "*" or not _check.is_digest(digest):
            return False
        with self._connect() as conn:
            if now is None:
                ts = time.time()
            m_row = conn.execute(
                "SELECT revoked_at FROM ctx_manifests WHERE manifest_id=?", (gid,)
            ).fetchone()
            if m_row is not None and m_row[0] is not None:
                return False
            blob_row = conn.execute(
                "SELECT bytes_len, LENGTH(body) FROM ctx_scoped_blobs WHERE sha256=?",
                (digest,),
            ).fetchone()
            if blob_row is None:
                return False
            size, stored = blob_row
            if stored == 0 and size:
                return False
            p_row = conn.execute(
                "SELECT writer, recipients_json, expires_at, revoked_at, scope_binding "
                "FROM ctx_scoped_grants "
                "WHERE grant_id=? AND parent_grant_id='' AND digest=?",
                (gid, digest),
            ).fetchone()
            if p_row is None:
                return False
            p_writer, p_rec_json, p_exp, p_rev, p_scope = p_row
            if p_rev is not None or ts >= p_exp:
                return False
            try:
                p_recs = json.loads(p_rec_json)
            except (TypeError, ValueError):
                return False
            return (
                isinstance(p_recs, list)
                and rec in p_recs
                and (expected_writer is None or p_writer == expected_writer)
                and (scope_binding is None or p_scope == scope_binding)
            )

    def revoke_grant(
        self,
        grant_id: str,
        *,
        writer: str,
        digests: Optional[Iterable[str]] = None,
        now: Optional[float] = None,
    ) -> int:
        """Revoke *writer*'s manifest grant *grant_id* and every post-claim child derived from it.

        Uses indexed lookups on ``ctx_manifests`` and ``ctx_scoped_grants``
        (no full-table ``ctx_objects`` scan). Enforces authoritative writer
        ownership before mutating any state, leaves unrelated manifests sharing
        identical bytes untouched, and supports artifact-free manifests.
        """
        ts = _check.moment(time.time() if now is None else now)
        gid = _check.text(grant_id, "invalid_grant_id").strip()
        _check.text(writer, "invalid_writer")
        revoked_rows = 0
        with self._connect(write_at=ts) as conn:
            if now is None:
                ts = time.time()
            m_row = conn.execute(
                "SELECT writer, revoked_at FROM ctx_manifests WHERE manifest_id=?",
                (gid,),
            ).fetchone()
            if m_row is not None and m_row[0] != writer:
                detail = "this writer does not own the grant"
                raise self._refusal(
                    conn,
                    "revoke_grant",
                    writer,
                    gid,
                    ts,
                    "revoke_not_writer",
                    detail,
                )

            if digests is not None:
                target_digests = [d for d in dict.fromkeys(digests) if _check.is_digest(d)]
                if target_digests:
                    placeholders = ",".join("?" for _ in target_digests)
                    parent_rows = conn.execute(
                        f"SELECT digest, writer FROM ctx_scoped_grants "
                        f"WHERE grant_id=? AND parent_grant_id='' AND digest IN ({placeholders})",
                        (gid, *target_digests),
                    ).fetchall()
                else:
                    parent_rows = []
            else:
                parent_rows = conn.execute(
                    "SELECT digest, writer FROM ctx_scoped_grants "
                    "WHERE grant_id=? AND parent_grant_id=''",
                    (gid,),
                ).fetchall()

            own_digests = [d for d, w in parent_rows if w == writer]
            other_digests = [d for d, w in parent_rows if w != writer]
            if not own_digests and other_digests:
                detail = "this writer does not own the grant"
                raise self._refusal(
                    conn,
                    "revoke_grant",
                    writer,
                    other_digests[0],
                    ts,
                    "revoke_not_writer",
                    detail,
                )
            if (digests is None and m_row is None) or (m_row is None and not own_digests):
                detail = "this writer has no such grant"
                raise self._refusal(
                    conn,
                    "revoke_grant",
                    writer,
                    gid,
                    ts,
                    "revoke_not_writer",
                    detail,
                )

            if digests is None and m_row is not None:
                conn.execute(
                    "UPDATE ctx_manifests SET revoked_at = COALESCE(revoked_at, ?) "
                    "WHERE manifest_id=?",
                    (ts, gid),
                )
                if not own_digests:
                    self._audit(conn, "revoke_grant", writer, gid[:64], f"revoked:{gid}", ts)

            for digest in own_digests:
                conn.execute(
                    "UPDATE ctx_scoped_grants "
                    "SET revoked_at = COALESCE(revoked_at, ?), summary = '' "
                    "WHERE digest=? AND writer=? AND ("
                    "(grant_id=? AND parent_grant_id='') OR parent_grant_id=?"
                    ")",
                    (ts, digest, writer, gid, gid),
                )
                if not self._has_active_scoped_grant(conn, digest, _real(ts)):
                    conn.execute("DELETE FROM ctx_scoped_blobs WHERE sha256=?", (digest,))
                self._audit(conn, "revoke_grant", writer, digest, f"revoked:{gid}", ts)
                revoked_rows += 1

            conn.execute("COMMIT")
            if revoked_rows:
                self._write_back(conn)
        return revoked_rows

    def revoke(self, digest: str, *, writer: str, now: Optional[float] = None) -> None:
        """End the grant of *writer*. The grants of other writers do not change."""
        self._withdraw(digest, writer, now)

    def _withdraw(self, digest: str, writer: str, now: Optional[float] = None) -> tuple[bool, str]:
        """End the grant of *writer*: whether it was still valid, and where the text is now.

        ``kept``: another writer or a signed handoff shares the same text. ``log``: another
        process reads the store, so the text goes with a later call. Else ``removed``.
        """
        ts = _check.moment(time.time() if now is None else now)
        _check.text(writer, "invalid_writer")
        unknown = "no object has this ID"
        if not _check.is_digest(digest):
            raise HandoffCodecError("not_resolvable", unknown)
        with self._connect(write_at=ts) as conn:
            if now is None:  # The lock can take a while.
                ts = time.time()
            row = conn.execute(
                f"SELECT {_GRANT} FROM ctx_objects WHERE sha256=?", (digest,)
            ).fetchone()
            if row is None:
                raise self._refusal(conn, "revoke", writer, digest, ts, "not_resolvable", unknown)
            grants = _load_grants(row)
            own = [grant for grant in grants if grant.writer == writer]
            if not own:
                detail = "this writer has no grant for the object"
                raise self._refusal(conn, "revoke", writer, digest, ts, "revoke_not_writer", detail)
            valid = any(_grant_active(grant, grants, _real(ts)) for grant in own)
            changed = any(grant.revoked_at is None for grant in own)
            for grant in grants:
                if grant.writer == writer:
                    grant.revoked_at = grant.revoked_at or ts
            _save_grants(conn, digest, grants, _real(ts))
            shared = any(_grant_active(grant, grants, _real(ts)) for grant in grants)
            if not shared:
                self._remove(conn, "sha256=?", digest)
            if changed:
                self._audit(conn, "revoke", writer, digest, "revoked", ts)
            conn.execute("COMMIT")
            self._write_back(conn)
            shared = shared or bool(
                conn.execute("SELECT 1 FROM ctx_scoped_blobs WHERE sha256=?", (digest,)).fetchone()
            )
        return valid, "kept" if shared else "log" if self._log_has_pages() else "removed"

    def manifest(
        self, digests: Iterable[str], *, recipient: str, now: Optional[float] = None
    ) -> List[ChunkManifestEntry]:
        """Return Tier-0 manifest entries for authorized, non-expired, non-revoked digests."""
        ts = _check.moment(time.time() if now is None else now)
        _check.text(recipient, "invalid_recipient")
        entries: List[ChunkManifestEntry] = []
        with self._connect() as conn:
            for digest in dict.fromkeys(filter(_check.is_digest, digests)):
                scoped_match = self._scoped_grant_allows(conn, digest, recipient, ts)
                if scoped_match is not None:
                    blob_row = conn.execute(
                        "SELECT bytes_len FROM ctx_scoped_blobs WHERE sha256=?", (digest,)
                    ).fetchone()
                    if blob_row is not None:
                        entries.append(
                            ChunkManifestEntry(
                                sha256=digest,
                                kind=scoped_match[0],
                                bytes_len=int(blob_row[0]),
                                tokens_est=max(1, int(blob_row[0]) // 4),
                                summary=scoped_match[1],
                            )
                        )
                        continue
                row = conn.execute(
                    f"SELECT {_GRANT}, {_SIZE} FROM ctx_objects WHERE sha256=?", (digest,)
                ).fetchone()
                if row is None:
                    continue
                grants = _load_grants(row[:-1])
                for grant in grants:
                    if _grant_allows(grant, grants, recipient, ts):
                        entries.append(
                            ChunkManifestEntry(
                                sha256=digest,
                                kind=grant.kind,
                                bytes_len=int(row[-1]),
                                tokens_est=max(1, int(row[-1]) // 4),
                                summary=grant.summary,
                            )
                        )
                        break
        return entries

    def resolve_chunk(
        self,
        digest: str,
        *,
        recipient: str,
        max_bytes: int = 16_384,
        now: Optional[float] = None,
        require_claim: bool = False,
    ) -> bytes:
        """Tier-1 selective pull: verify ACL, TTL, revocation, byte cap, and SHA-256 integrity."""
        limit = _check.count(max_bytes, "invalid_limit")
        return self._resolve(
            "resolve", digest, recipient, now, limit=limit, require_claim=require_claim
        )

    def resolve_range(
        self,
        digest: str,
        *,
        recipient: str,
        offset: int = 0,
        length: int = _MAX_RANGE,
        now: Optional[float] = None,
        require_claim: bool = False,
    ) -> tuple[bytes, int]:
        """Return at most *length* bytes from *offset*, and the size of the whole object.

        One call returns not more than 16,384 bytes. At the end of the object it returns
        no bytes. The checks are those of :meth:`resolve_chunk`, for the whole object.
        """
        start = _check.count(offset, "invalid_range")
        size = min(_check.count(length, "invalid_range"), _MAX_RANGE)
        body = self._resolve(
            "resolve_range", digest, recipient, now, offset=start, require_claim=require_claim
        )
        return body[start : start + size], len(body)

    def _resolve(
        self,
        action: str,
        digest: str,
        recipient: str,
        now: Optional[float],
        *,
        limit: Optional[int] = None,
        offset: int = 0,
        require_claim: bool = False,
    ) -> bytes:
        ts = _check.moment(time.time() if now is None else now)
        _check.text(recipient, "invalid_recipient")
        if not _check.is_digest(digest):
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        with self._connect(write_at=ts) as conn:
            if now is None:  # The grant can end while this call waits for the lock.
                ts = time.time()
            about = (conn, action, recipient, digest, ts)
            scoped_allowed = (
                self._scoped_grant_allows(conn, digest, recipient, ts, require_claim=require_claim)
                is not None
            )
            blob_source = "ctx_scoped_blobs" if scoped_allowed else "ctx_objects"
            if scoped_allowed:
                size_row = conn.execute(
                    "SELECT bytes_len, LENGTH(body) FROM ctx_scoped_blobs WHERE sha256=?",
                    (digest,),
                ).fetchone()
                if size_row is None:
                    raise self._refusal(*about, "not_resolvable")
                size, stored = size_row
            else:
                if require_claim:
                    raise self._refusal(*about, "not_resolvable")
                row = conn.execute(
                    f"SELECT {_GRANT}, {_SIZE}, LENGTH(body) FROM ctx_objects WHERE sha256=?",
                    (digest,),
                ).fetchone()
                if row is None:
                    raise self._refusal(*about, "not_resolvable")
                grants = _load_grants(row[:-2])
                if not any(_grant_allows(g, grants, recipient, ts) for g in grants):
                    raise self._refusal(*about, "not_resolvable")
                size, stored = row[-2:]
            if stored == 0 and size:  # Removed, and then the clock went back.
                raise self._refusal(*about, "not_resolvable")
            if limit is not None and max(size, stored) > limit:
                raise self._refusal(*about, "exceeds_max_bytes", f"{size} > {limit}")
            body = b""
            if size == stored:
                body = conn.execute(
                    f"SELECT body FROM {blob_source} WHERE sha256=?", (digest,)
                ).fetchone()[0]
            if not isinstance(body, bytes) or hashlib.sha256(body).hexdigest() != digest:
                detail = "stored bytes failed SHA-256 integrity check"
                raise self._refusal(*about, "hash_mismatch", detail)
            if offset > size:
                raise self._refusal(*about, "invalid_range", f"{offset} > {size}")
            self._audit(conn, action, recipient, digest, "ok", ts)
        return body

    def verify_audit_chain(self) -> bool:
        """Verify the append-only SHA-256 chain in ``ctx_audit``."""
        with self._connect() as conn:
            return _audit_hashes(conn) is not None


def build_cache_stable_prompt(
    shared_prefix: str,
    dynamic_blocks: Sequence[Mapping[str, str]],
) -> Dict[str, Any]:
    """Assemble a prompt with a byte-stable cacheable prefix ahead of per-call blocks.

    Returns both the rendered text and exact prefix/total byte counts so callers can track
    cacheable share without leaking volatile IDs or timestamps into the shared prefix.
    """
    prefix_clean = shared_prefix.rstrip("\n") + "\n" if shared_prefix else ""
    parts: List[str] = [prefix_clean] if prefix_clean else []
    for idx, blk in enumerate(dynamic_blocks, 1):
        label = str(blk.get("label") or f"item_{idx}")
        body = str(blk.get("content") or "")
        parts.append(f"<<<BEGIN {label}>>>\n{body}\n<<<END {label}>>>\n")
    full_prompt = "".join(parts)
    prefix_bytes = len(prefix_clean.encode("utf-8"))
    total_bytes = len(full_prompt.encode("utf-8"))
    return {
        "prompt": full_prompt,
        "prefix_bytes": prefix_bytes,
        "total_bytes": total_bytes,
        "cacheable_share": round(prefix_bytes / total_bytes, 6) if total_bytes else 0.0,
        "prefix_sha256": hashlib.sha256(prefix_clean.encode("utf-8")).hexdigest(),
        "prompt_sha256": hashlib.sha256(full_prompt.encode("utf-8")).hexdigest(),
        "parts_meta": canonical_json(
            [
                {
                    "label": str(b.get("label", "")),
                    "bytes": len(str(b.get("content", "")).encode("utf-8")),
                }
                for b in dynamic_blocks
            ]
        ).decode("utf-8"),
    }
