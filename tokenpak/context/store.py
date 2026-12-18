# SPDX-License-Identifier: Apache-2.0
"""Two-tier lazy content-addressed reference store and resolver (`ctx://` store).

Implements a two-tier lazy context architecture:
- Immutable SHA-256 content-addressed blobs stored in WAL-mode SQLite (O(1) concurrent access).
- Per-recipient access control, TTL expiry, writer-only revocation tombstones, and uniform
  ``not_resolvable`` refusal so guessed digests leak no existence information.
- Tier 0 delivers a compact chunk manifest (~30-60 tokens) with zero eager expansion.
- Tier 1 selectively pulls only the exact requested chunk within a configurable byte ceiling
  (default 16 KiB).
- Cache-stable prompt assembly keeps volatile metadata out of the shared prefix.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .codec import HandoffCodecError, canonical_json, content_sha256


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


class ContextStore:
    """SQLite WAL-backed content-addressed artifact store with recipient ACLs and tombstones."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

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

    def put(
        self,
        data: bytes,
        *,
        writer: str,
        recipients: Sequence[str],
        kind: str = "artifact",
        summary: str = "",
        ttl_s: int = 86_400,
        max_object_bytes: int = 262_144,
        now: Optional[float] = None,
    ) -> ChunkManifestEntry:
        """Store immutable *data* and return its Tier-0 manifest entry."""
        if not isinstance(data, (bytes, bytearray)):
            raise HandoffCodecError("invalid_body", "data must be bytes")
        raw = bytes(data)
        if len(raw) > max_object_bytes:
            raise HandoffCodecError("object_too_large", f"{len(raw)} > {max_object_bytes}")
        if ttl_s <= 0:
            raise HandoffCodecError("invalid_ttl", "ttl_s must be positive")
        recips = sorted({r.strip() for r in recipients if isinstance(r, str) and r.strip()})
        if not recips:
            raise HandoffCodecError("missing_recipients", "at least one recipient is required")
        digest = hashlib.sha256(raw).hexdigest()
        ts = float(time.time() if now is None else now)
        short_summary = summary.strip()[:200]
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT writer, recipients_json, revoked_at FROM ctx_objects WHERE sha256=?",
                (digest,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO ctx_objects (sha256, writer, kind, summary, recipients_json, body, bytes_len, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        digest,
                        writer,
                        kind,
                        short_summary,
                        json.dumps(recips),
                        raw,
                        len(raw),
                        ts,
                        ts + ttl_s,
                    ),
                )
            else:
                if existing[2] is not None:
                    raise HandoffCodecError("object_revoked", f"{digest} is revoked")
                merged = sorted(set(json.loads(existing[1])) | set(recips))
                conn.execute(
                    "UPDATE ctx_objects SET recipients_json=?, expires_at=MAX(expires_at, ?) WHERE sha256=?",
                    (json.dumps(merged), ts + ttl_s, digest),
                )
            self._audit(conn, "put", writer, digest, "ok", ts)
        return ChunkManifestEntry(
            sha256=digest,
            kind=kind,
            bytes_len=len(raw),
            tokens_est=max(1, len(raw) // 4),
            summary=short_summary,
        )

    def revoke(self, digest: str, *, writer: str, now: Optional[float] = None) -> None:
        """Tombstone an object so future resolutions return ``not_resolvable``."""
        ts = float(time.time() if now is None else now)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT writer FROM ctx_objects WHERE sha256=?", (digest,)
            ).fetchone()
            if row is None:
                raise HandoffCodecError("not_resolvable", f"{digest} is not resolvable")
            if row[0] != writer:
                raise HandoffCodecError(
                    "revoke_not_writer", f"{writer!r} cannot revoke object owned by {row[0]!r}"
                )
            conn.execute("UPDATE ctx_objects SET revoked_at=? WHERE sha256=?", (ts, digest))
            self._audit(conn, "revoke", writer, digest, "revoked", ts)

    def manifest(
        self, digests: Iterable[str], *, recipient: str, now: Optional[float] = None
    ) -> List[ChunkManifestEntry]:
        """Return Tier-0 manifest entries for authorized, non-expired, non-revoked digests."""
        ts = float(time.time() if now is None else now)
        seen: set[str] = set()
        entries: List[ChunkManifestEntry] = []
        with self._connect() as conn:
            for digest in digests:
                if digest in seen:
                    continue
                seen.add(digest)
                row = conn.execute(
                    "SELECT kind, summary, recipients_json, bytes_len, expires_at, revoked_at FROM ctx_objects WHERE sha256=?",
                    (digest,),
                ).fetchone()
                if row is None or row[5] is not None or ts > float(row[4]):
                    continue
                recips = json.loads(row[2])
                if recipient not in recips and "*" not in recips:
                    continue
                entries.append(
                    ChunkManifestEntry(
                        sha256=digest,
                        kind=str(row[0]),
                        bytes_len=int(row[3]),
                        tokens_est=max(1, int(row[3]) // 4),
                        summary=str(row[1]),
                    )
                )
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
        ts = float(time.time() if now is None else now)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT recipients_json, body, bytes_len, expires_at, revoked_at FROM ctx_objects WHERE sha256=?",
                (digest,),
            ).fetchone()
            if row is None or row[4] is not None or ts > float(row[3]):
                self._audit(conn, "resolve", recipient, digest, "not_resolvable", ts)
                raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
            recips = json.loads(row[0])
            if recipient not in recips and "*" not in recips:
                self._audit(conn, "resolve", recipient, digest, "not_resolvable", ts)
                raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
            if int(row[2]) > max_bytes:
                self._audit(conn, "resolve", recipient, digest, "exceeds_max_bytes", ts)
                raise HandoffCodecError("exceeds_max_bytes", f"{row[2]} > {max_bytes}")
            body = bytes(row[1])
            if hashlib.sha256(body).hexdigest() != digest:
                self._audit(conn, "resolve", recipient, digest, "hash_mismatch", ts)
                raise HandoffCodecError(
                    "hash_mismatch", "stored bytes failed SHA-256 integrity check"
                )
            self._audit(conn, "resolve", recipient, digest, "ok", ts)
            return body

    def verify_audit_chain(self) -> bool:
        """Verify the append-only SHA-256 chain in ``ctx_audit``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT at, action, actor, sha256, outcome, prev_sha256, entry_sha256 FROM ctx_audit ORDER BY seq ASC"
            ).fetchall()
        prev = "0" * 64
        for at, action, actor, digest, outcome, row_prev, entry_hash in rows:
            if row_prev != prev:
                return False
            rec = {
                "at": at,
                "action": action,
                "actor": actor,
                "sha256": digest,
                "outcome": outcome,
                "prev_sha256": row_prev,
            }
            if content_sha256(rec) != entry_hash:
                return False
            prev = entry_hash
        return True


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
