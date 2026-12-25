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

import atexit
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from tokenpak.core.runtime._storage_safety import is_link

from . import pending

SCRUB_CLEAN = "scrubbed"
SCRUB_DEFERRED_BUSY = "deferred_busy"
SCRUB_FAILED = "failed"
_SCRUB_PENDING_DETAIL = "committed; physical scrub pending, close readers and rerun"


@dataclass(frozen=True)
class ScrubResult:
    """Outcome of physical WAL truncation and freelist compaction."""

    status: str  # scrubbed | deferred_busy | failed
    detail: str = ""


@dataclass(frozen=True)
class DisposalResult:
    """Logical disposal count separated from physical scrub outcome."""

    disposed: int
    scrub_status: str  # scrubbed | deferred_busy | failed
    scrub_detail: str = ""


@dataclass(frozen=True)
class InspectionReport:
    """Metadata-only summary of eligible and ineligible historical Guard rows."""

    eligible: dict[str, str]
    ineligible_counts: dict[str, int]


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
    raw_path = str(path)
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or not path.name
        or "\0" in raw_path
        or raw_path.startswith("\\\\")
        or ".." in path.parts
        or is_link(path)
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
    return raw_path, info.st_dev, info.st_ino


def _is_transient_lock(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _scrub_after_commit(db: sqlite3.Connection) -> ScrubResult:
    """Truncate WAL frames and rewrite pages via VACUUM when no active reader holds a snapshot.

    Runs outside the disposal transaction with ``busy_timeout=0`` so an active
    reader never blocks or turns a committed disposal into an error. Sets
    ``PRAGMA temp_store=MEMORY`` before ``VACUUM`` so unselected legacy bodies
    are not written to OS temporary files, and always rewrites pages (even when
    ``freelist_count == 0``) so intra-page cell gaps cannot retain disposed bytes.
    """
    try:
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute("PRAGMA busy_timeout=0")
            row = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row is not None and (row[0] or row[2] < row[1]):
                return ScrubResult(SCRUB_DEFERRED_BUSY, _SCRUB_PENDING_DETAIL)
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("VACUUM")
            row2 = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row2 is not None and (row2[0] or row2[2] < row2[1]):
                return ScrubResult(SCRUB_DEFERRED_BUSY, _SCRUB_PENDING_DETAIL)
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")
        return ScrubResult(SCRUB_CLEAN, "")
    except sqlite3.Error as exc:
        if _is_transient_lock(exc):
            return ScrubResult(SCRUB_DEFERRED_BUSY, _SCRUB_PENDING_DETAIL)
        return ScrubResult(
            SCRUB_FAILED,
            f"committed; physical scrub failed ({type(exc).__name__}), rerun maintenance",
        )


_MAX_STAGED_PREVIEW_BYTES = 128 * 1024 * 1024
_STAGED_DIRS_LOCK = threading.Lock()
_ACTIVE_STAGED_DIRS: set[Path] = set()


def _wipe_and_remove_dir(tmp_dir: Path) -> None:
    """Overwrite staged Guard preview copies with zeroes and delete *tmp_dir*."""
    with _STAGED_DIRS_LOCK:
        _ACTIVE_STAGED_DIRS.discard(tmp_dir)
    try:
        if tmp_dir.is_dir():
            for entry in list(tmp_dir.iterdir()):
                if entry.is_file() and not entry.is_symlink():
                    try:
                        size = entry.stat().st_size
                        if size > 0:
                            zeros = b"\x00" * min(size, 65_536)
                            with open(entry, "r+b") as handle:
                                remaining = size
                                while remaining > 0:
                                    chunk = (
                                        zeros if remaining >= len(zeros) else b"\x00" * remaining
                                    )
                                    handle.write(chunk)
                                    remaining -= len(chunk)
                                handle.flush()
                    except OSError:
                        pass
                    try:
                        entry.unlink()
                    except OSError:
                        pass
    except OSError:
        pass
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _cleanup_all_staged_dirs() -> None:
    with _STAGED_DIRS_LOCK:
        pending_dirs = list(_ACTIVE_STAGED_DIRS)
    for tmp_dir in pending_dirs:
        _wipe_and_remove_dir(tmp_dir)


atexit.register(_cleanup_all_staged_dirs)


@contextmanager
def _private_staged_dir() -> Iterator[Path]:
    """Create a 0o700 temporary directory with atexit + try/finally zero-wipe cleanup."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="tpk-guard-ro-"))
    try:
        os.chmod(tmp_dir, 0o700)
    except OSError:
        pass
    with _STAGED_DIRS_LOCK:
        _ACTIVE_STAGED_DIRS.add(tmp_dir)
    try:
        yield tmp_dir
    finally:
        _wipe_and_remove_dir(tmp_dir)


@contextmanager
def _store(
    path: Path, *, write: bool, scrub_out: list[ScrubResult] | None = None
) -> Iterator[tuple[sqlite3.Connection, _Identity] | None]:
    """Use an immutable or staged read-only snapshot for preview and an immediate tx for disposal."""
    try:
        try:
            identity = _identity(path)
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        if not write:
            wal_path = path.with_name(path.name + "-wal")
            wal_exists = wal_path.exists()
            wal_size = wal_path.stat().st_size if wal_exists else 0
            if wal_exists and not path.with_name(path.name + "-shm").exists():
                raise OSError(_UNVERIFIABLE)
            if not wal_exists or wal_size == 0:
                uri = path.as_uri() + "?mode=ro&immutable=1"
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA trusted_schema=OFF")
                    with db:
                        db.execute("BEGIN")
                        if _identity(path) != identity:
                            raise OSError(_UNVERIFIABLE)
                        yield db, identity
                        if _identity(path, writing=False) != identity:
                            raise OSError(_UNVERIFIABLE)
                return
            if path.stat().st_size + wal_size > _MAX_STAGED_PREVIEW_BYTES:
                raise OSError(_UNVERIFIABLE)
            # Only stage when uncheckpointed WAL frames exist; keep 0o700 private and zero-wipe on close.
            with _private_staged_dir() as tmp_dir:
                staged = tmp_dir / "preview.db"
                staged_wal = tmp_dir / "preview.db-wal"
                shutil.copyfile(path, staged)
                shutil.copyfile(wal_path, staged_wal)
                for part in (staged, staged_wal):
                    try:
                        os.chmod(part, 0o600)
                    except OSError:
                        pass
                if _identity(path) != identity:
                    raise OSError(_UNVERIFIABLE)
                with closing(sqlite3.connect(str(staged), timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA trusted_schema=OFF")
                    with db:
                        db.execute("BEGIN")
                        yield db, identity
                        if _identity(path, writing=False) != identity:
                            raise OSError(_UNVERIFIABLE)
            return

        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA wal_autocheckpoint=0")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _identity(path) != identity:
                    raise OSError(_UNVERIFIABLE)
                yield db, identity
                if _identity(path, writing=True) != identity:
                    raise OSError(_UNVERIFIABLE)
            result = _scrub_after_commit(db)
            if scrub_out is not None:
                scrub_out.append(result)
    except (OSError, sqlite3.Error, UnicodeError):
        # SQLite errors can include names, paths or text from the database.
        raise OSError(_UNVERIFIABLE) from None


def _layout(db: sqlite3.Connection) -> set[str]:
    from tokenpak.core._guard_schema import verify_companion_guard_tables

    columns = list(db.execute("PRAGMA table_xinfo(pending_requests)"))
    names = {c["name"] for c in columns}
    if names:
        if (
            not verify_companion_guard_tables(db)
            or names not in (_COLUMNS, _COLUMNS | {"expired_question"})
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


def _ineligible_reason(row: sqlite3.Row, protected: set[str]) -> str | None:
    """Return None if *row* is eligible for historical disposal, else a sanitized reason."""
    key, session = row["pending_id"], row["session_id"]
    if row["status"] == "pending":
        return "active_pending"
    if not isinstance(key, str) or not _ID.fullmatch(key):
        return "unrecognized_id"
    if not isinstance(session, str) or not session or session != session.strip():
        return "malformed_record"
    if session in protected:
        return "protected_unsettled_session"
    if row["status"] not in ("consumed", "retired", "discarded", "expired"):
        return "invalid_status"
    if "expired_question" in row.keys() and row["expired_question"] is not None:
        return "already_processed"
    if any(
        type(row[name]) not in (float, int) or not math.isfinite(row[name])
        for name in ("created_at", "expires_at")
    ):
        return "malformed_record"
    if not 0 < row["created_at"] <= time.time():
        return "malformed_record"
    if row["status"] == "expired" and row["expires_at"] > time.time():
        return "invalid_status"
    if not isinstance(row["model"], str) or not isinstance(row["raw_request_headers"], str):
        return "malformed_record"
    keys = row.keys()
    if "_blob_type" in keys and "_blob_len" in keys:
        if row["_blob_type"] != "blob":
            return "malformed_record"
        blob_len = row["_blob_len"]
        if not isinstance(blob_len, int) or blob_len > _LIMIT:
            return "oversized_blob"
    if not isinstance(row["raw_request_blob"], bytes):
        return "malformed_record"
    if len(row["raw_request_blob"]) > _LIMIT:
        return "oversized_blob"
    try:
        headers = json.loads(row["raw_request_headers"], object_pairs_hook=_unique)
        if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
            return "malformed_record"
        for name, value in headers.items():
            name.encode("utf-8")
            value.encode("utf-8")
        # One gzip member, within a bounded expansion, matching the held bytes.
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        body = decoder.decompress(row["raw_request_blob"], _LIMIT + 1)
        if len(body) > _LIMIT:
            return "oversized_blob"
        if not (bool(body) and decoder.eof and not decoder.unused_data):
            return "malformed_record"
        if row["request_hash"] != pending.hash_request(body, row["model"]):
            return "hash_mismatch"
        return None
    except (ValueError, RecursionError, zlib.error):
        return "malformed_record"


def _eligible(row: sqlite3.Row, protected: set[str]) -> bool:
    """Recognize a complete old writer's body and preserve ambiguous records."""
    return _ineligible_reason(row, protected) is None


def _fingerprint(identity: _Identity, row: sqlite3.Row) -> str:
    # Bind every column (including rowid), the database and the operation.
    values = [
        [name, {"bytes": hashlib.sha256(value).hexdigest()} if isinstance(value, bytes) else value]
        for name, value in zip(row.keys(), row)
        if not name.startswith("_")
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
        "('consumed','discarded','retired','expired') "
        "AND typeof(raw_request_blob)='blob' AND length(raw_request_blob) BETWEEN 1 AND ?"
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


def inspect(path: Path) -> InspectionReport:
    """List eligible IDs/fingerprints and counts of ineligible rows holding content.

    Never returns stored prompt content and never materializes oversized blobs
    above ``_LIMIT`` into Python memory.
    """
    with _store(path, write=False) as store:
        if store is None:
            return InspectionReport({}, {})
        db, identity = store
        if not _layout(db):
            return InspectionReport({}, {})
        protected = _unsettled(db)
        ordered_cols = [c["name"] for c in db.execute("PRAGMA table_xinfo(pending_requests)")]
        select_exprs = ["rowid"]
        for col in ordered_cols:
            if col == "raw_request_blob":
                select_exprs.append(
                    "CASE WHEN typeof(raw_request_blob)='blob' AND length(raw_request_blob) <= ? "
                    "THEN raw_request_blob ELSE NULL END AS raw_request_blob"
                )
            else:
                select_exprs.append(col)
        select_exprs.extend(
            [
                "typeof(raw_request_blob) AS _blob_type",
                "length(raw_request_blob) AS _blob_len",
            ]
        )
        sql = (
            f"SELECT {', '.join(select_exprs)} FROM pending_requests "
            "WHERE length(raw_request_blob) > 0"
        )
        eligible: dict[str, str] = {}
        ineligible: dict[str, int] = {}
        for row in db.execute(sql, (_LIMIT,)):
            reason = _ineligible_reason(row, protected)
            if reason is None:
                eligible[row["pending_id"]] = _fingerprint(identity, row)
            else:
                ineligible[reason] = ineligible.get(reason, 0) + 1
        return InspectionReport(eligible, ineligible)


def preview(path: Path) -> dict[str, str]:
    """List eligible pending IDs and opaque fingerprints. Never return content."""
    return inspect(path).eligible


def dispose_with_status(
    path: Path, selected: dict[str, str], *, confirmed: bool = False
) -> DisposalResult:
    """Dispose the confirmed, unchanged subset and report separate physical scrub status."""
    if confirmed is not True or type(selected) is not dict or not selected:
        raise ValueError("Select historical Guard records and explicitly confirm disposal.")
    selection = selected.copy()
    if not all(
        type(key) is str and _ID.fullmatch(key) and type(value) is str and _TOKEN.fullmatch(value)
        for key, value in selection.items()
    ):
        raise ValueError(_CHANGED)
    scrub_out: list[ScrubResult] = []
    with _store(path, write=True, scrub_out=scrub_out) as store:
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
    scrub_result = scrub_out[0] if scrub_out else ScrubResult(SCRUB_FAILED, "scrub did not run")
    return DisposalResult(
        disposed=len(selection),
        scrub_status=scrub_result.status,
        scrub_detail=scrub_result.detail,
    )


def dispose(path: Path, selected: dict[str, str], *, confirmed: bool = False) -> int:
    """Dispose only the confirmed, unchanged subset of a previous preview."""
    return dispose_with_status(path, selected, confirmed=confirmed).disposed


def verify_store(path: Path) -> _Identity:
    """Verify file identity and Guard ``pending_requests`` layout read-only."""
    with _store(path, write=False) as store:
        if store is None:
            raise OSError(_UNVERIFIABLE)
        db, identity = store
        if not _layout(db):
            raise OSError(_UNVERIFIABLE)
        return identity


def scrub(path: Path, *, expected_identity: _Identity | None = None) -> ScrubResult:
    """Retry physical WAL truncation and freelist compaction on a verified Guard store."""
    try:
        identity = _identity(path)
        if expected_identity is not None and identity != expected_identity:
            raise OSError(_UNVERIFIABLE)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            # Validate exact TokenPakGuard schema layout and file identity BEFORE any VACUUM.
            with db:
                db.execute("BEGIN")
                if _identity(path) != identity or not _layout(db):
                    raise OSError(_UNVERIFIABLE)
            if _identity(path, writing=True) != identity:
                raise OSError(_UNVERIFIABLE)
            return _scrub_after_commit(db)
    except (OSError, sqlite3.Error, UnicodeError):
        raise OSError(_UNVERIFIABLE) from None
