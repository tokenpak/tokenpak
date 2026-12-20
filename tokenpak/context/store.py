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

    def active(self, now: float) -> bool:
        return self.revoked_at is None and now < self.expires_at

    def allows(self, recipient: str, now: float) -> bool:
        return self.active(now) and (recipient in self.recipients or "*" in self.recipients)


#: When nobody needs the bytes any more. An older version revokes the one grant of a row and
#: keeps the bytes. In a row with other grants, the columns have the latest end.
_END = (
    "CASE WHEN revoked_at IS NULL OR instr(recipients_json, '{\"writer\"') "
    "THEN expires_at ELSE 0 END"
)
_SIZE = "CAST(bytes_len AS INTEGER)"  # Also if the row is damaged.
_GRANT = "writer, recipients_json, kind, summary, created_at, expires_at, revoked_at"


def _load_grants(row: Sequence[Any]) -> List[_Grant]:
    """The grants in one row of ``ctx_objects``.

    The columns hold the grant that lasts longest. ``recipients_json`` is the list of its
    recipients, as in older versions, then one object for the grant of each other writer.
    An older version refuses the recipients in the objects, and its ``put`` stops at them.
    """
    try:
        entries = json.loads(row[1])
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    names = [entry for entry in entries if isinstance(entry, str)]
    found: List[Dict[str, Any]] = [dict(zip(_Grant.__annotations__, (row[0], names, *row[2:])))]
    if found[0]["expires_at"] == float("inf"):  # Older versions permitted this.
        found[0]["expires_at"] = _check.MAX_TIME
    found += [entry for entry in entries if isinstance(entry, dict)]
    return [_Grant(**entry) for entry in found if _is_grant(entry)]


def _is_grant(entry: Dict[str, Any]) -> bool:
    names = entry.get("recipients")
    return (
        entry.keys() == _Grant.__annotations__.keys()
        and all(isinstance(entry[key], str) for key in ("writer", "kind", "summary"))
        and isinstance(names, list)
        and all(isinstance(name, str) for name in names)
        and _check.finite(entry["created_at"]) is not None
        and _check.finite(entry["expires_at"]) is not None
        and (entry["revoked_at"] is None or _check.finite(entry["revoked_at"]) is not None)
    )


def _save_grants(conn: sqlite3.Connection, digest: str, grants: List[_Grant]) -> None:
    # The end of the first one tells when the bytes can go, see ``_END``.
    first, *others = sorted(
        grants, key=lambda g: (g.revoked_at is None, g.expires_at), reverse=True
    )
    conn.execute(
        "UPDATE ctx_objects SET writer=?, recipients_json=?, kind=?, summary=?, created_at=?, "
        "expires_at=?, revoked_at=? WHERE sha256=?",
        (
            first.writer,
            json.dumps([*first.recipients, *(vars(grant) for grant in others)]),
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
                """
            )
            # A store of an older version can be locked or write-protected. It works without.
            with _without_waiting(conn):
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ctx_objects_stored "
                    f"ON ctx_objects ({_END}) WHERE LENGTH(body) > 0"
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
        """Commit the audit entry of a refusal. Returns the error to raise."""
        repeated = conn.execute(
            "SELECT 1 FROM (SELECT * FROM ctx_audit ORDER BY seq DESC LIMIT ?) "
            "WHERE action=? AND actor=? AND sha256=? AND outcome=? AND ABS(at - ?) < ?",
            (_REPEATS, action, actor, digest, code, now, _REPEAT_S),
        ).fetchone()
        if repeated is None:
            self._audit(conn, action, actor, digest, code, now)
        conn.execute("COMMIT")
        return HandoffCodecError(code, detail)

    def _purge(self, conn: sqlite3.Connection, now: float) -> None:
        """Remove the bytes of a few objects that nobody can read any more.

        Each is a transaction of its own. All at once could take long and fill the disk, for
        example in the first call on an old store. A fault here must not stop the caller.
        """
        over = f"LENGTH(body) > 0 AND {_END} <= ?"
        with _without_waiting(conn):
            found = conn.execute(
                f"SELECT sha256 FROM ctx_objects WHERE {over} LIMIT ?", (now, _PURGED)
            ).fetchall()
            for (digest,) in found:
                self._remove(conn, f"sha256=? AND {over}", digest, now)
            if found:
                self._write_back(conn)

    def _remove(self, conn: sqlite3.Connection, where: str, *values: object) -> None:
        """Remove bytes. What the objects were stays known.

        ``revoked_at`` is for older versions: their ``put`` gives a new end to an expired
        object, but does not store the bytes again. With this mark it stops with an error.
        """
        conn.execute(
            "UPDATE ctx_objects SET body=x'', revoked_at=COALESCE(revoked_at, expires_at) "
            f"WHERE {where}",
            values,
        )

    def _write_back(self, conn: sqlite3.Connection) -> None:
        """Write the removal into the database file now, also if another process has it open."""
        with _without_waiting(conn):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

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
    ) -> ChunkManifestEntry:
        """Store immutable *data* and return its Tier-0 manifest entry.

        If *writer* shared the same bytes before, its valid grant gets the new recipients
        too, and the later expiry. The grants of other writers do not change.
        """
        if not isinstance(data, (bytes, bytearray)):
            raise HandoffCodecError("invalid_body", "data must be bytes")
        raw = bytes(data)
        if len(raw) > _check.count(max_object_bytes, "invalid_limit"):
            raise HandoffCodecError("object_too_large", f"{len(raw)} > {max_object_bytes}")
        ts = _check.moment(time.time() if now is None else now)
        new = _Grant(
            writer=_check.text(writer, "invalid_writer"),
            recipients=_check.recipients(recipients),
            kind=_check.text(kind, "invalid_text", blank=True),
            summary=_check.text(summary, "invalid_text", blank=True).strip()[:200],
            created_at=ts,
            expires_at=_check.expiry(ttl_s, ts),
        )
        digest = hashlib.sha256(raw).hexdigest()
        with self._connect(write_at=ts) as conn:
            row = conn.execute(
                f"SELECT {_GRANT} FROM ctx_objects WHERE sha256=?", (digest,)
            ).fetchone()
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
                if old.writer == writer and old.active(ts):
                    new.recipients = sorted({*old.recipients, *new.recipients})
                    new.expires_at = max(old.expires_at, new.expires_at)
                    new.created_at = old.created_at
            others = [grant for grant in grants if grant.writer != writer]
            ended = [grant for grant in others if not grant.active(_real(ts))]
            valid = [grant for grant in others if grant.active(_real(ts))]
            _save_grants(conn, digest, [new, *valid, *ended[:_ENDED]])
            self._audit(conn, "put", writer, digest, "ok", ts)
        return ChunkManifestEntry(
            sha256=digest,
            kind=new.kind,
            bytes_len=len(raw),
            tokens_est=max(1, len(raw) // 4),
            summary=new.summary,
        )

    def revoke(self, digest: str, *, writer: str, now: Optional[float] = None) -> None:
        """End the grant of *writer*. The grants of other writers do not change."""
        ts = _check.moment(time.time() if now is None else now)
        _check.text(writer, "invalid_writer")
        unknown = f"{digest} is not resolvable"
        if not _check.is_digest(digest):
            raise HandoffCodecError("not_resolvable", ascii(unknown[:200]))
        with self._connect(write_at=ts) as conn:
            row = conn.execute(
                f"SELECT {_GRANT} FROM ctx_objects WHERE sha256=?", (digest,)
            ).fetchone()
            if row is None:
                raise self._refusal(conn, "revoke", writer, digest, ts, "not_resolvable", unknown)
            grants = _load_grants(row)
            own = [grant for grant in grants if grant.writer == writer]
            if not own:
                detail = f"{writer!r} has no grant for this object"
                raise self._refusal(conn, "revoke", writer, digest, ts, "revoke_not_writer", detail)
            for grant in own:
                grant.revoked_at = grant.revoked_at or ts
            _save_grants(conn, digest, grants)
            if not any(grant.active(_real(ts)) for grant in grants):
                self._remove(conn, "sha256=?", digest)
            self._audit(conn, "revoke", writer, digest, "revoked", ts)
            conn.execute("COMMIT")
            self._write_back(conn)

    def manifest(
        self, digests: Iterable[str], *, recipient: str, now: Optional[float] = None
    ) -> List[ChunkManifestEntry]:
        """Return Tier-0 manifest entries for authorized, non-expired, non-revoked digests."""
        ts = _check.moment(time.time() if now is None else now)
        _check.text(recipient, "invalid_recipient")
        entries: List[ChunkManifestEntry] = []
        with self._connect() as conn:
            for digest in dict.fromkeys(filter(_check.is_digest, digests)):
                row = conn.execute(
                    f"SELECT {_GRANT}, {_SIZE} FROM ctx_objects WHERE sha256=?", (digest,)
                ).fetchone()
                for grant in _load_grants(row[:-1]) if row else []:
                    if grant.allows(recipient, ts):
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
    ) -> bytes:
        """Tier-1 selective pull: verify ACL, TTL, revocation, byte cap, and SHA-256 integrity."""
        limit = _check.count(max_bytes, "invalid_limit")
        return self._resolve("resolve", digest, recipient, now, limit=limit)

    def resolve_range(
        self,
        digest: str,
        *,
        recipient: str,
        offset: int = 0,
        length: int = _MAX_RANGE,
        now: Optional[float] = None,
    ) -> tuple[bytes, int]:
        """Return at most *length* bytes from *offset*, and the size of the whole object.

        One call returns not more than 16,384 bytes. At the end of the object it returns
        no bytes. The checks are those of :meth:`resolve_chunk`, for the whole object.
        """
        start = _check.count(offset, "invalid_range")
        size = min(_check.count(length, "invalid_range"), _MAX_RANGE)
        body = self._resolve("resolve_range", digest, recipient, now, offset=start)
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
    ) -> bytes:
        ts = _check.moment(time.time() if now is None else now)
        _check.text(recipient, "invalid_recipient")
        if not _check.is_digest(digest):
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        with self._connect(write_at=ts) as conn:
            if now is None:  # The grant can end while this call waits for the lock.
                ts = time.time()
            row = conn.execute(
                f"SELECT {_GRANT}, {_SIZE}, LENGTH(body) FROM ctx_objects WHERE sha256=?",
                (digest,),
            ).fetchone()
            about = (conn, action, recipient, digest, ts)
            if row is None or not any(g.allows(recipient, ts) for g in _load_grants(row[:-2])):
                raise self._refusal(*about, "not_resolvable")
            size, stored = row[-2:]
            if stored == 0 and size:  # Removed, and then the clock went back.
                raise self._refusal(*about, "not_resolvable")
            if limit is not None and max(size, stored) > limit:
                raise self._refusal(*about, "exceeds_max_bytes", f"{size} > {limit}")
            body = b""
            if size == stored:
                body = conn.execute(
                    "SELECT body FROM ctx_objects WHERE sha256=?", (digest,)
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
