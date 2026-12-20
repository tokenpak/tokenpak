# SPDX-License-Identifier: Apache-2.0
"""SQLite-backed session journal store.

Journals capture what happened in a session in a way that survives compaction
and session boundaries.  They're the raw material for capsule building.

Schema
------
sessions: one row per ``tokenpak claude`` invocation
entries:  timestamped notes within a session (auto or manual)
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, cast

from tokenpak.telemetry import _sqlite_uri

from .. import _sqlite as _db


@dataclass
class JournalEntry:
    """Single journal entry within a session."""

    timestamp: float
    entry_type: str  # "auto", "user", "milestone", "cost", "capsule"
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    # Keep the per-entry read status outside the dataclass fields.
    _unavailable = cast("dict[str, str] | None", None)


@dataclass
class SessionRecord:
    """Summary of a journaled session."""

    session_id: str
    started_at: float
    ended_at: Optional[float] = None
    project_dir: str = ""
    model: str = ""
    total_requests: int = 0
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    entry_count: int = 0
    capsule_path: Optional[str] = None


_READER_WAIT_MS = 500


class JournalStore:
    """Persistent session journal backed by SQLite.

    With *read_only* it makes no journal and no table. Only the waiting lines of the
    prompt hook go in first, because they are a part of the journal. While another
    program writes, they can wait until the next time.
    """

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self._db_path = db_path
        self._read_only = read_only
        self._write_lock = threading.RLock()
        self._write_conn: sqlite3.Connection | None = None
        if not read_only:
            self._init_db()
        elif db_path.name == "journal.db":
            _db.flush_pre_send_events(db_path.parent, wait_ms=_READER_WAIT_MS)

    def _init_db(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            # Canonical schema lives in companion._sqlite — shared with the
            # pre-send hook so there is exactly one DDL for these tables.
            with _db._write_transaction(conn):
                _db.ensure_journal_schema(conn)
            # Upgrade path: a store populated before the marker existed must
            # backfill it here, or the pre-send hook would treat it as empty
            # until the next entry lands.
            has_rows = bool(conn.execute("SELECT EXISTS(SELECT 1 FROM entries)").fetchone()[0])
        finally:
            conn.close()
        if has_rows:
            self._touch_nonempty_marker()
        # The prompt hook persists one atomic write-ahead intent instead of
        # blocking on two SQLite commits.  A canonical journal reader is a
        # safe materialisation boundary if the detached worker has not already
        # drained those intents.  Custom test/store filenames remain isolated.
        # This flush is unconditional on open — it must run for empty stores
        # too, and it stays out of _touch_nonempty_marker so add_entry does
        # not flush per write.
        if self._db_path.name == "journal.db":
            _db.flush_pre_send_events(self._db_path.parent)

    def _touch_nonempty_marker(self) -> None:
        """Advisory zero-byte marker the pre-send hook reads in pure bash.

        Failure to write it only suppresses the recall hint.
        """
        marker = Path(f"{self._db_path}.nonempty")
        if not marker.exists():
            try:
                marker.touch()
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        """Open the journal DB via the shared companion connection factory
        (busy_timeout is applied before the WAL switch there, so concurrent
        first-openers wait for the conversion instead of failing)."""
        if self._read_only:
            uri = _sqlite_uri.readonly_uri(self._db_path)
            return sqlite3.connect(uri, uri=True, check_same_thread=False)
        return _db.connect(self._db_path, check_same_thread=False)

    def _writer(self) -> sqlite3.Connection:
        if self._write_conn is None:
            self._write_conn = self._connect()
        return self._write_conn

    @staticmethod
    def _rollback_cached_writer(conn: sqlite3.Connection) -> None:
        """Clear a failed write's pending transaction on the cached writer.

        This connection is cached for the store's lifetime. A failed commit
        leaves its statement(s) staged on that still-open transaction; without
        a rollback they would silently resurface and merge into a later,
        unrelated write's commit.
        """
        try:
            conn.rollback()
        except sqlite3.OperationalError:
            pass  # best-effort; the next write still gets a clean statement

    def start_session(
        self,
        session_id: str,
        project_dir: str = "",
        model: str = "",
    ) -> None:
        """Record a new session start.

        Re-entry safe: a duplicate start event (resume, retried hook) must
        not wipe accumulated totals, so this is INSERT-or-keep rather than
        INSERT OR REPLACE. Only the descriptive fields refresh, and only
        when the caller actually provided them.
        """
        with self._write_lock:
            conn = self._writer()
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO sessions
                       (session_id, started_at, project_dir, model)
                       VALUES (?, ?, ?, ?)""",
                    (session_id, time.time(), project_dir, model),
                )
                conn.execute(
                    """UPDATE sessions
                       SET project_dir = COALESCE(NULLIF(?, ''), project_dir),
                           model = COALESCE(NULLIF(?, ''), model)
                       WHERE session_id = ?""",
                    (project_dir, model, session_id),
                )
                conn.commit()
            except Exception:
                self._rollback_cached_writer(conn)
                raise

    def end_session(self, session_id: str) -> None:
        """Record session end and update totals."""
        with self._write_lock:
            conn = self._writer()
            try:
                conn.execute(
                    "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
                    (time.time(), session_id),
                )
                conn.commit()
            except Exception:
                self._rollback_cached_writer(conn)
                raise

    def add_entry(
        self,
        session_id: str,
        entry_type: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Append a journal entry to a session.

        Idempotent per event: rows carry a content hash under a UNIQUE
        index, so a duplicate delivery of the same (type, content,
        metadata) event within a session collapses to one row.
        """
        import json

        metadata_json = json.dumps(metadata or {}, default=str)
        with self._write_lock:
            conn = self._writer()
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO entries
                       (session_id, timestamp, entry_type, content, metadata_json, content_hash)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        session_id,
                        time.time(),
                        entry_type,
                        content,
                        metadata_json,
                        _db.entry_content_hash(entry_type, content, metadata_json),
                    ),
                )
                conn.commit()
            except Exception:
                self._rollback_cached_writer(conn)
                raise
        # First-entry marker: lets the pure-bash pre-send hook distinguish an
        # initialized-empty store from one holding recallable content without
        # parsing SQLite.
        self._touch_nonempty_marker()

    def get_session(self, session_id: str) -> Optional[SessionRecord]:
        """Retrieve a session record."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        entry_count = conn.execute(
            "SELECT COUNT(*) FROM entries WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
        conn.close()
        if not row:
            return None
        return SessionRecord(
            session_id=row["session_id"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            project_dir=row["project_dir"],
            model=row["model"],
            total_requests=row["total_requests"],
            total_cost_usd=row["total_cost_usd"],
            total_input_tokens=row["total_input_tokens"],
            total_output_tokens=row["total_output_tokens"],
            entry_count=entry_count,
            capsule_path=row["capsule_path"],
        )

    def get_entries(
        self,
        session_id: str,
        entry_type: Optional[str] = None,
        limit: int = 100,
    ) -> list[JournalEntry]:
        """Retrieve journal entries for a session."""
        import json

        conn = self._connect()
        conn.row_factory = sqlite3.Row
        # Fetch the three text fields as bytes so SQLite cannot abort the
        # entire result when a writer stored malformed TEXT in one row.
        query = """
            SELECT timestamp, CAST(entry_type AS BLOB) AS entry_type,
                   CAST(content AS BLOB) AS content, CAST(metadata_json AS BLOB) AS metadata_json,
                   typeof(entry_type) AS entry_type_kind, typeof(content) AS content_kind,
                   typeof(metadata_json) AS metadata_kind
            FROM entries WHERE session_id = ?
        """
        params: tuple[str, int] | tuple[str, str, int] = (session_id, limit)
        if entry_type:
            query += " AND entry_type = ?"
            params = (session_id, entry_type, limit)
        try:
            encoding = conn.execute("PRAGMA encoding").fetchone()[0]
            rows = conn.execute(query + " ORDER BY timestamp DESC LIMIT ?", params).fetchall()
        finally:
            conn.close()

        entries = []
        for row in rows:
            unavailable = {}
            text = {}
            for name in ("entry_type", "content"):
                if row[f"{name}_kind"] == "text":
                    try:
                        text[name] = row[name].decode(encoding)
                        continue
                    except UnicodeDecodeError:
                        pass
                text[name] = ""
                unavailable[name] = "invalid_text"
            metadata = {}
            try:
                raw = row["metadata_json"]
                if row["metadata_kind"] == "text":
                    raw = raw.decode(encoding)
                metadata = json.loads(raw)
            except RecursionError:
                unavailable["metadata"] = "too_deep"
            except ValueError:
                unavailable["metadata"] = "not_json"
            entry = JournalEntry(
                timestamp=row["timestamp"],
                entry_type=text["entry_type"],
                content=text["content"],
                metadata=metadata,
            )
            if unavailable:
                entry._unavailable = unavailable
            entries.append(entry)
        return entries

    def record_savings(
        self,
        session_id: str,
        tool: str,
        tokens_avoided: int,
        cost_avoided_usd: float,
        model_hint: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        """Persist a companion-layer savings event (prompt-side, pre-wire).

        Savings here are tokens that never reached the provider because a
        companion tool (prune_context, load_capsule, …) replaced or compressed
        content before it was sent. Keep this platform-agnostic: `tool` is a
        free-form identifier, not an enum.
        """
        meta = {
            "tool": tool,
            "tokens_avoided": int(max(0, tokens_avoided)),
            "cost_avoided_usd": float(max(0.0, cost_avoided_usd)),
        }
        if model_hint:
            meta["model_hint"] = model_hint
        if extra:
            meta.update(extra)
        self.add_entry(
            session_id=session_id,
            entry_type="companion_savings",
            content=f"{tool}: -{meta['tokens_avoided']:,} tokens (~${meta['cost_avoided_usd']:.4f})",
            metadata=meta,
        )

    def session_savings(self, session_id: str) -> dict[str, Any]:
        """Aggregate companion savings for a session.

        Returns: {tokens_avoided, cost_avoided_usd, by_tool: {tool: {...}}}
        Reads from entries table; no caching — caller decides frequency.
        """
        import json

        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT metadata_json FROM entries "
                "WHERE session_id = ? AND entry_type = 'companion_savings'",
                (session_id,),
            ).fetchall()
        finally:
            conn.close()
        total_tokens = 0
        total_cost = 0.0
        by_tool: dict[str, dict[str, Any]] = {}
        for (meta_json,) in rows:
            try:
                m = json.loads(meta_json or "{}")
            except Exception:
                continue
            tool = m.get("tool", "unknown")
            tok = int(m.get("tokens_avoided", 0) or 0)
            cost = float(m.get("cost_avoided_usd", 0.0) or 0.0)
            total_tokens += tok
            total_cost += cost
            bucket = by_tool.setdefault(
                tool, {"tokens_avoided": 0, "cost_avoided_usd": 0.0, "events": 0}
            )
            bucket["tokens_avoided"] += tok
            bucket["cost_avoided_usd"] += cost
            bucket["events"] += 1
        return {
            "tokens_avoided": total_tokens,
            "cost_avoided_usd": round(total_cost, 6),
            "by_tool": by_tool,
        }

    def recent_sessions(self, limit: int = 10) -> list[SessionRecord]:
        """List recent sessions, newest first."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT sessions.*, (SELECT COUNT(*) FROM entries "
            "WHERE entries.session_id = sessions.session_id) AS entry_count "
            "FROM sessions ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        return [
            SessionRecord(
                session_id=r["session_id"],
                started_at=r["started_at"],
                ended_at=r["ended_at"],
                project_dir=r["project_dir"],
                model=r["model"],
                total_requests=r["total_requests"],
                total_cost_usd=r["total_cost_usd"],
                total_input_tokens=r["total_input_tokens"],
                total_output_tokens=r["total_output_tokens"],
                entry_count=r["entry_count"],
                capsule_path=r["capsule_path"],
            )
            for r in rows
        ]
