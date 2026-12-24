# SPDX-License-Identifier: Apache-2.0
"""Explicit, offline disposal of replay data left by previous Guard writers.

After preview, pass only the selected ID/fingerprint pairs to dispose. Never
open a PendingStore for this operation, since setup can migrate or expire
unrelated rows. A successful disposal means the selected rows have committed;
when no reader retains an older snapshot, the WAL is truncated (and any freed
pages are vacuumed) immediately after commit. Readers can still retain older
snapshots until their last connection closes. Backup removal or physical media
erasure is outside this operation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from tokenpak.core.runtime._storage_safety import is_link

from . import pending

_ID = re.compile(r"tpg_[0-9a-f]{16}")
_TOKEN = re.compile(r"[0-9a-f]{64}")
_LIMIT = 16 * 1024 * 1024
_COLUMNS = frozenset(
    "pending_id session_id created_at expires_at request_hash provider model projected_tokens "
    "projected_cost_usd raw_request_blob raw_request_headers target_url status "
    "projected_input_tokens block_response held_route".split()
)
_UNVERIFIABLE = "Cannot verify the historical Guard store."
_CHANGED = "The selected Guard records changed or cannot be verified. Preview again."
_Identity = tuple[str, int, int]


def _identity(path: Path, *, writing: bool = False) -> _Identity:
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or not path.name
        or "\0" in str(path)
        or ".." in path.parts
        or any(is_link(p) for p in path.parents)
    ):
        raise OSError(_UNVERIFIABLE)
    for suffix in ("-wal", "-shm", "-journal", ""):
        entry = path.with_name(path.name + suffix)
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if not suffix:
                raise
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
            or is_link(entry)
            or (not writing and suffix == "-journal" and info.st_size)
        ):
            raise OSError(_UNVERIFIABLE)
    return str(path), info.st_dev, info.st_ino


def _scrub_after_commit(db: sqlite3.Connection) -> None:
    """Truncate WAL frames and vacuum freed pages when no active reader holds a snapshot.

    Runs outside the disposal transaction with ``busy_timeout=0`` so an active
    reader never blocks or turns a committed disposal into an error.
    """
    try:
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute("PRAGMA busy_timeout=0")
            row = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            busy = row[0] if row is not None else 1
            if not busy:
                freelist = db.execute("PRAGMA freelist_count").fetchone()[0]
                if freelist:
                    db.execute("VACUUM")
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")
    except sqlite3.Error:
        # An active reader or concurrent connection can retain an older snapshot.
        pass


@contextmanager
def _store(path: Path, *, write: bool) -> Iterator[tuple[sqlite3.Connection, _Identity] | None]:
    """Use a snapshot for preview and an immediate transaction for disposal."""
    try:
        try:
            identity = _identity(path)
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        options = "?mode=rw" if write else "?mode=ro"
        # Opening a quiescent WAL database read-only can create side files.
        # Only use immutable mode when there is no WAL to read.
        if not write:
            if not path.with_name(path.name + "-wal").exists():
                options += "&immutable=1"
            elif not path.with_name(path.name + "-shm").exists():
                raise OSError(_UNVERIFIABLE)
        with closing(sqlite3.connect(path.as_uri() + options, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA wal_autocheckpoint=0")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if _identity(path) != identity:
                    raise OSError(_UNVERIFIABLE)
                yield db, identity
                if _identity(path, writing=write) != identity:
                    raise OSError(_UNVERIFIABLE)
            if write:
                _scrub_after_commit(db)
    except (OSError, sqlite3.Error, UnicodeError):
        # SQLite errors can include names, paths or text from the database.
        raise OSError(_UNVERIFIABLE) from None


def _layout(db: sqlite3.Connection) -> set[str]:
    columns = list(db.execute("PRAGMA table_xinfo(pending_requests)"))
    names = {c["name"] for c in columns}
    if names and (
        names not in (_COLUMNS, _COLUMNS | {"expired_question"})
        or [c["name"] for c in columns if c["pk"]] != ["pending_id"]
        or any(c["hidden"] for c in columns)
        or db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='pending_requests' COLLATE NOCASE"
        ).fetchone()
    ):
        raise OSError(_UNVERIFIABLE)
    return names


def _unsettled(db: sqlite3.Connection) -> set[str]:
    """Reservations are session-scoped. An unscoped liability fences the store."""
    columns = {r["name"] for r in db.execute("PRAGMA table_info(budget_reservations)")}
    if not columns:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name COLLATE NOCASE IN "
            "('budget_guard_coverage','budget_reservation_generation')"
        ).fetchone():
            raise OSError(_UNVERIFIABLE)
        return set()
    if (
        not {"session_id", "status"} <= columns
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='budget_reservations' AND type='table'"
        ).fetchone()
    ):
        raise OSError(_UNVERIFIABLE)
    query = (
        "SELECT session_id FROM budget_reservations "
        "WHERE status IS NULL OR status COLLATE BINARY NOT IN ('settled','released')"
    )
    # A forward can still be in progress or awaiting recorded usage even
    # when its reservation has already changed state.
    if db.execute("PRAGMA table_info(budget_guard_coverage)").fetchone():
        query += (
            " UNION ALL SELECT session_id FROM budget_guard_coverage "
            "WHERE ended_at IS NULL OR state IS NULL OR attempts IS NULL "
            "OR NOT ((state='recorded' AND attempts=1) OR (state='unsent' AND attempts=0))"
        )
    sessions = set()
    for (session,) in db.execute(query):
        if not isinstance(session, str) or not session or session != session.strip():
            raise OSError(_UNVERIFIABLE)
        sessions.add(session)
    return sessions


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(pairs) != len({name.lower() for name in result}):
        raise ValueError("Ambiguous headers")
    return result


def _eligible(row: sqlite3.Row, protected: set[str]) -> bool:
    """Recognize a complete old writer's body and preserve ambiguous records."""
    key, session = row["pending_id"], row["session_id"]
    if (
        not isinstance(key, str)
        or not _ID.fullmatch(key)
        or not isinstance(session, str)
        or not session
        or session != session.strip()
        or session in protected
        or row["status"] not in ("consumed", "retired", "discarded", "expired")
        or ("expired_question" in row.keys() and row["expired_question"] is not None)
        or any(
            type(row[name]) not in (float, int) or not math.isfinite(row[name])
            for name in ("created_at", "expires_at")
        )
        or not 0 < row["created_at"] <= time.time()
        or (row["status"] == "expired" and row["expires_at"] > time.time())
        or not isinstance(row["model"], str)
        or not isinstance(row["raw_request_blob"], bytes)
        or not isinstance(row["raw_request_headers"], str)
    ):
        return False
    try:
        headers = json.loads(row["raw_request_headers"], object_pairs_hook=_unique)
        if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
            return False
        for name, value in headers.items():
            name.encode("utf-8")
            value.encode("utf-8")
        # One gzip member, within a bounded expansion, matching the held bytes.
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        body = decoder.decompress(row["raw_request_blob"], _LIMIT + 1)
        return (
            bool(body)
            and decoder.eof
            and not decoder.unused_data
            and len(body) <= _LIMIT
            and row["request_hash"] == pending.hash_request(body, row["model"])
        )
    except (ValueError, RecursionError, zlib.error):
        return False


def _fingerprint(identity: _Identity, row: sqlite3.Row) -> str:
    # Bind every column (including rowid), the database and the operation.
    values = [
        [name, {"bytes": hashlib.sha256(value).hexdigest()} if isinstance(value, bytes) else value]
        for name, value in zip(row.keys(), row)
    ]
    data = json.dumps(["guard-history-v1", identity, values], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _records(
    db: sqlite3.Connection, identity: _Identity, selected: dict[str, str] | None = None
) -> dict[str, str]:
    if not _layout(db):
        return {}
    protected = _unsettled(db)
    sql = (
        "SELECT rowid,* FROM pending_requests WHERE status IN "
        "('consumed','discarded','retired','expired') AND length(raw_request_blob) BETWEEN 1 AND ?"
    )
    if selected is None:
        rows = db.execute(sql, (_LIMIT,))
    else:
        rows = (
            row
            for key in selected
            for row in db.execute(sql + " AND pending_id=? COLLATE BINARY", (_LIMIT, key))
        )
    return {
        row["pending_id"]: _fingerprint(identity, row) for row in rows if _eligible(row, protected)
    }


def preview(path: Path) -> dict[str, str]:
    """List eligible pending IDs and opaque fingerprints. Never return content."""
    with _store(path, write=False) as store:
        return {} if store is None else _records(*store)


def dispose(path: Path, selected: dict[str, str], *, confirmed: bool = False) -> int:
    """Dispose only the confirmed, unchanged subset of a previous preview."""
    if confirmed is not True or type(selected) is not dict or not selected:
        raise ValueError("Select historical Guard records and explicitly confirm disposal.")
    selection = selected.copy()
    if not all(
        type(key) is str and _ID.fullmatch(key) and type(value) is str and _TOKEN.fullmatch(value)
        for key, value in selection.items()
    ):
        raise ValueError(_CHANGED)
    with _store(path, write=True) as store:
        if store is None:
            raise OSError(_UNVERIFIABLE)
        db, identity = store
        if _records(db, identity, selection) != selection:
            raise ValueError(_CHANGED)
        if "expired_question" not in _layout(db):
            # A pre-upgrade store needs the same additive field as PendingStore
            # to keep recognizing late replies. Never run the startup sweep here.
            db.execute("ALTER TABLE pending_requests ADD COLUMN expired_question TEXT")
        for key in selection:
            pending._forget(db, key)
    return len(selection)
