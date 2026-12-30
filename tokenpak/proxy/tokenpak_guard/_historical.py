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
from dataclasses import dataclass, field
from pathlib import Path

from tokenpak import _paths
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
    ineligible_reasons: dict[str, str] = field(default_factory=dict)  # Recognized IDs only.


class GuardStoreError(OSError):
    """The store cannot be verified. ``reason`` is constant text, never database content."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{_UNVERIFIABLE}: {reason}.")
        self.reason = reason


class SelectionChanged(ValueError):
    """Selected records are not as in the preview. ``reason`` has their IDs only."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{_CHANGED} ({reason}). Preview again.")
        self.reason = reason


#: Why a record with stored content stays, in plain words.
INELIGIBLE_REASONS = {
    "active_pending": "it still waits for an answer",
    "unrecognized_id": "its ID is not one that TokenPak writes",
    "protected_unsettled_session": "its session has a spending reservation that is not settled",
    "invalid_status": "its status is unknown, or it is marked as expired before its time",
    "malformed_record": "its fields or its stored request are damaged or incomplete",
    "oversized_blob": "its stored request is larger than any that TokenPakGuard stores (64 MiB)",
    "oversized_text": (
        "its request text is over 16 MiB with a question record that only parsing could check, "
        "or over 1 GiB"
    ),
    "hash_mismatch": "its stored request does not match its own checksum",
    "already_processed": "its question record does not match its stored request",
}

_ID = re.compile(r"tpg_[0-9a-f]{16}")
_TOKEN = re.compile(r"[0-9a-f]{64}")
# The most compressed bytes of one record that are read: what the Guard itself stores, and
# the little that gzip adds to a text that does not pack. A replay reads as much.
_LIMIT = pending._MAX_RAW_REQUEST_BYTES + 1024 * 1024
# The most text that is kept and parsed. A longer one is only hashed, in steps.
_TEXT_LIMIT = 16 * 1024 * 1024
_STEP = 1024 * 1024
_COLUMNS = frozenset(
    "pending_id session_id created_at expires_at request_hash provider model projected_tokens "
    "projected_cost_usd raw_request_blob raw_request_headers target_url status "
    "projected_input_tokens block_response held_route".split()
)
_UNVERIFIABLE = "Cannot verify the historical Guard store"
_CHANGED = "The selected Guard records changed or cannot be verified"
_FILE_CHANGED = "the database file was replaced or changed during the check"
_UNKNOWN_LAYOUT = "it has a table, a column or a trigger that this version does not know"
_NOT_GUARD = "it has no table of held requests"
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
        raise GuardStoreError("its path is a link, has a link in it, or is not a plain local path")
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
        ):
            raise GuardStoreError(
                "one of its files is a link, has a second name, or belongs to another user"
            )
        if not writing and suffix == "-journal" and info.st_size:
            raise GuardStoreError("a change to it was interrupted (its -journal file is not empty)")
    return raw_path, info.st_dev, info.st_ino


def _is_transient_lock(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _store_error(exc: Exception) -> GuardStoreError:
    """Name the kind of the error only: its text can have names, paths or stored text."""
    if isinstance(exc, GuardStoreError):
        return exc
    if isinstance(exc, FileNotFoundError):
        return GuardStoreError("the file does not exist")
    if isinstance(exc, sqlite3.Error):
        if _is_transient_lock(exc):
            return GuardStoreError("another program uses it now")
        return GuardStoreError(f"SQLite cannot read or change it ({type(exc).__name__})")
    return GuardStoreError(f"it cannot be read ({type(exc).__name__})")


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
_ACTIVE_STAGED_DIRS = _paths._ACTIVE_STAGED_DIRS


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
                raise GuardStoreError("it has a -wal file without its -shm file")
            if not wal_exists or wal_size == 0:
                uri = path.as_uri() + "?mode=ro&immutable=1"
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA trusted_schema=OFF")
                    with db:
                        db.execute("BEGIN")
                        if _identity(path) != identity:
                            raise GuardStoreError(_FILE_CHANGED)
                        yield db, identity
                        if _identity(path, writing=False) != identity:
                            raise GuardStoreError(_FILE_CHANGED)
                return
            if path.stat().st_size + wal_size > _MAX_STAGED_PREVIEW_BYTES:
                raise GuardStoreError(
                    "it has changes in its -wal file and is over 128 MiB, too large for a copy"
                )

            def _verify_copied_identity() -> None:
                if _identity(path) != identity:
                    raise GuardStoreError(_FILE_CHANGED)

            # Only stage when uncheckpointed WAL frames exist; pin & zero-wipe all staged fds on close.
            with _paths._staged_sqlite_readonly(
                path,
                wal_path,
                "-wal",
                prefix="tpk-guard-ro-",
                after_copy=_verify_copied_identity,
            ) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                with db:
                    db.execute("BEGIN")
                    yield db, identity
                    if _identity(path, writing=False) != identity:
                        raise GuardStoreError(_FILE_CHANGED)
            return

        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA wal_autocheckpoint=0")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _identity(path) != identity:
                    raise GuardStoreError(_FILE_CHANGED)
                yield db, identity
                if _identity(path, writing=True) != identity:
                    raise GuardStoreError(_FILE_CHANGED)
            result = _scrub_after_commit(db)
            if scrub_out is not None:
                scrub_out.append(result)
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        raise _store_error(exc) from None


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
            raise GuardStoreError(_UNKNOWN_LAYOUT)
        # An earlier version kept approvals here. An ended one has no effect and stays as
        # it is. One that can still be used, or has no usable end, stops the operation.
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='session_grants' COLLATE NOCASE"
            ).fetchone()
            and db.execute(
                "SELECT 1 FROM session_grants WHERE typeof(expires_at) NOT IN ('integer','real') "
                "OR expires_at > ? LIMIT 1",
                (time.time(),),
            ).fetchone()
        ):
            raise GuardStoreError(
                "an approval of an earlier version (table session_grants) has not ended or has no valid end"
            )
    return names


def _unsettled(db: sqlite3.Connection) -> set[str]:
    """Reservations are session-scoped. An unscoped liability fences the store."""
    columns = {r["name"] for r in db.execute("PRAGMA table_info(budget_reservations)")}
    if not columns:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name COLLATE NOCASE IN "
            "('budget_guard_coverage','budget_reservation_generation')"
        ).fetchone():
            raise GuardStoreError("its table of spending reservations is missing")
        return set()
    if (
        not {"session_id", "status"} <= columns
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='budget_reservations' AND type='table'"
        ).fetchone()
    ):
        raise GuardStoreError(_UNKNOWN_LAYOUT)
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
            raise GuardStoreError("a spending reservation that is not settled names no session")
        sessions.add(session)
    return sessions


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(pairs) != len({name.lower() for name in result}):
        raise ValueError("Ambiguous headers")
    return result


def _checked_text(blob: bytes, model: str) -> tuple[str, bytes | None] | None:
    """The request hash of one complete gzip member, and its text up to ``_TEXT_LIMIT``.

    None: *blob* is empty or something else. A longer text is hashed in steps and is
    not kept, so ``None`` stands for it. Raise ``OverflowError`` above the limit that the
    Guard itself has for a stored text.
    """
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    digest = hashlib.blake2b(model.encode() + b"\x00", digest_size=16)
    text, size, end = bytearray(), 0, 0
    while end < len(blob) and not decoder.eof:
        rest = blob[end : end + _STEP]
        end += len(rest)
        while True:
            part = decoder.decompress(rest, _STEP)
            rest = decoder.unconsumed_tail
            size += len(part)
            if size > pending._MAX_HASHED_BODY_BYTES:
                raise OverflowError
            digest.update(part)
            if size <= _TEXT_LIMIT:
                text += part
            else:
                text.clear()
            if decoder.eof or (not rest and len(part) < _STEP):
                break  # All of this piece is unpacked.
    if not size or not decoder.eof or decoder.unused_data or end < len(blob):
        return None
    return digest.hexdigest(), bytes(text) if size <= _TEXT_LIMIT else None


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
    if row["status"] not in ("consumed", "retired", "discarded", "expired", "transferred"):
        return "invalid_status"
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
        checked = _checked_text(row["raw_request_blob"], row["model"])
        if checked is None:
            return "malformed_record"
        request_hash, body = checked
        if row["request_hash"] != request_hash:
            return "hash_mismatch"
        # A hold has the digest of its question since it was stored. An earlier version
        # can settle it and leave both. Any other value is not of a known writer.
        # Its digest is of the parsed messages. Nothing else shows that it belongs to this
        # text, so a long text with a digest stays.
        digest = row["expired_question"] if "expired_question" in keys else None
        if digest is not None and body is None:
            return "oversized_text"
        if digest is not None and digest not in (
            pending._settled_record(pending._question_record(body, pending._asked(digest))),
            pending._question_record(body, pending._asked(digest)),
        ):
            return "already_processed"
        return None
    except OverflowError:
        return "oversized_text"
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
        "('consumed','discarded','retired','expired','transferred') "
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
            f"SELECT {', '.join(select_exprs)} FROM pending_requests "  # nosec B608 - fixed columns
            "WHERE length(raw_request_blob) > 0"
        )
        eligible: dict[str, str] = {}
        ineligible: dict[str, int] = {}
        reasons: dict[str, str] = {}
        for row in db.execute(sql, (_LIMIT,)):
            reason = _ineligible_reason(row, protected)
            if reason is None:
                eligible[row["pending_id"]] = _fingerprint(identity, row)
            else:
                ineligible[reason] = ineligible.get(reason, 0) + 1
                key = row["pending_id"]
                if isinstance(key, str) and _ID.fullmatch(key):
                    reasons[key] = reason
        return InspectionReport(eligible, ineligible, reasons)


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
        raise ValueError(f"{_CHANGED}. Preview again.")
    scrub_out: list[ScrubResult] = []
    with _store(path, write=True, scrub_out=scrub_out) as store:
        if store is None:
            raise FileNotFoundError
        db, identity = store
        found = _records(db, identity, selection)
        if found != selection:
            changed = [key for key in selection if found.get(key) != selection[key]]
            raise SelectionChanged(
                f"changed or not eligible any more since the list: {', '.join(changed)}"
            )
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
            raise FileNotFoundError
        db, identity = store
        if not _layout(db):
            raise GuardStoreError(_NOT_GUARD)
        return identity


def scrub(path: Path, *, expected_identity: _Identity | None = None) -> ScrubResult:
    """Retry physical WAL truncation and freelist compaction on a verified Guard store."""
    try:
        identity = _identity(path)
        if expected_identity is not None and identity != expected_identity:
            raise GuardStoreError(_FILE_CHANGED)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            # Validate exact TokenPakGuard schema layout and file identity BEFORE any VACUUM.
            with db:
                db.execute("BEGIN")
                if _identity(path) != identity:
                    raise GuardStoreError(_FILE_CHANGED)
                if not _layout(db):
                    raise GuardStoreError(_NOT_GUARD)
            if _identity(path, writing=True) != identity:
                raise GuardStoreError(_FILE_CHANGED)
            return _scrub_after_commit(db)
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        raise _store_error(exc) from None


_DAY = 86_400


@dataclass(frozen=True)
class Unfinished:
    """The unfinished spending records of a store that ended before a given time.

    A reservation and the coverage of its request count as one record. ``amount_usd`` is
    the sum of the reserved estimates. ``without_amount`` records have none. ``kept``
    records are as old, but a limit can still need them.
    """

    count: int
    amount_usd: float
    without_amount: int
    fingerprint: str
    kept: int = 0


@dataclass
class _Selection:
    """Exactly the rows that a deletion takes."""

    found: Unfinished
    reservations: list[str] = field(default_factory=list)
    coverage: list[str] = field(default_factory=list)
    ledger_keys: set[str] = field(default_factory=set)


def _recorded_usage(since: float) -> tuple[set[str], dict[tuple[str, str], str]]:
    """The keys of the request ledgers, and the times of usage for reservations.

    Usage from before *since* can be missing: then it keeps no record.

    A proxy that dies between the ledger and the settlement leaves an open reservation
    with recorded usage. A limit counts that usage by its own time, and token accounting
    also reads the reservation and its coverage.
    """
    first = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(since - 3 * _DAY))
    keys: set[str] = set()
    recorded: dict[tuple[str, str], str] = {}
    for candidate in _paths._monitor_db_candidates():
        try:
            path = candidate.expanduser().resolve()
            if not path.is_file():
                continue
            with _paths._open_monitor_readonly(path) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
                if (
                    not {"guard_ledger_key", "guard_reservation_id"} <= columns
                    or not db.execute("PRAGMA table_info(guard_accounting_domain)").fetchone()
                ):
                    continue  # No reservation was ever settled from it.
                for (name,) in db.execute("SELECT ledger_id FROM guard_accounting_domain"):
                    keys.add(hashlib.sha256(f"{path}:{name}".encode()).hexdigest())
                for *key, used in db.execute(
                    "SELECT guard_ledger_key, guard_reservation_id, MAX(timestamp) FROM requests "
                    "WHERE timestamp >= ? AND guard_reservation_id != '' GROUP BY 1, 2",
                    (first,),
                ):
                    name = (key[0], key[1])
                    recorded[name] = max(used, recorded.get(name, used))
        except (OSError, sqlite3.Error) as exc:
            raise GuardStoreError(
                f"the request ledger {candidate} cannot be read ({exc}), so it is unknown "
                "which records a limit still needs"
            ) from None
    return keys, recorded


def _select_unfinished(
    db: sqlite3.Connection, identity: _Identity, before: float, window: float
) -> _Selection:
    """Old open reservations with the coverage of their requests, and old open requests.

    The rest of what ``reservation._maintain_history`` keeps. The second part has only
    requests without an end whose reservation is finished or missing. A time that is no
    number is not old. The fingerprint has every row that goes.

    ``reservation._removable_from`` has the rule for the time.
    """
    from tokenpak.core._guard_schema import verify_companion_guard_tables

    from .reservation import _removable_from

    if (
        not verify_companion_guard_tables(db)
        or db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone()
    ):
        raise GuardStoreError(_UNKNOWN_LAYOUT)
    digest = hashlib.sha256(json.dumps(["guard-unfinished-v2", identity, before, window]).encode())
    selection = _Selection(Unfinished(0, 0.0, 0, digest.hexdigest()))
    columns = {row["name"] for row in db.execute("PRAGMA table_info(budget_reservations)")}
    if not columns:
        return selection
    if not {"ledger_key", "reserved_cost_usd"} <= columns:
        raise GuardStoreError("its spending records are of a version that this one cannot read")
    is_open = "COALESCE(r.status, '') NOT IN ('settled', 'released')"
    old = "typeof({0}) IN ('integer', 'real') AND {0} < ?"
    old_open = f"{is_open} AND {old.format('r.expires_at')}"
    days = round(window / _DAY)
    now = before + days * _DAY
    usage: tuple[set[str], dict[tuple[str, str], str]] | None = None

    def needed(row: sqlite3.Row, ended: float) -> bool:
        nonlocal usage
        if not row["reservation_id"]:
            return False  # It was never sent with a reservation, so no usage names it.
        usage = usage or _recorded_usage(before)
        keys, recorded = usage
        key = row["ledger_key"]
        used = recorded.get((key, row["reservation_id"]))
        # Records from before the ledger had a key belong to no ledger.
        known = key == "" or key in keys
        return _removable_from(ended, days, used=used, known_ledger=known) >= now

    requests: list[sqlite3.Row] | sqlite3.Cursor = []
    linked: dict[str, list[tuple[str, bytes]]] = {}
    ends: dict[str, float] = {}
    if db.execute("PRAGMA table_info(budget_guard_coverage)").fetchone():
        for row in db.execute(
            "SELECT c.* FROM budget_reservations r JOIN budget_guard_coverage c "  # nosec B608
            "ON c.reservation_id=r.reservation_id AND c.ledger_key=r.ledger_key "
            f"WHERE c.reservation_id != '' AND {old_open} ORDER BY c.coverage_id",
            (before,),
        ):
            name, end = row["reservation_id"], row["ended_at"]
            content = hashlib.sha256(repr(tuple(row)).encode()).digest()
            linked.setdefault(name, []).append((row["coverage_id"], content))
            if end is not None:
                end = end if type(end) in (int, float) else math.inf
                ends[name] = max(end, ends.get(name, end))
        requests = db.execute(
            "SELECT * FROM budget_guard_coverage c WHERE c.ended_at IS NULL "  # nosec B608
            f"AND {old.format('c.started_at')} AND NOT EXISTS (SELECT 1 FROM "
            "budget_reservations r WHERE r.reservation_id=c.reservation_id "
            f"AND r.ledger_key=c.ledger_key AND {is_open}) ORDER BY c.coverage_id",
            (before,),
        )
    without = kept = 0
    amounts = []
    for row in db.execute(
        f"SELECT * FROM budget_reservations r WHERE {old_open} "  # nosec B608
        "ORDER BY r.reservation_id",
        (before,),
    ):
        name = row["reservation_id"]
        if needed(row, max(row["expires_at"], ends.get(name, row["expires_at"]))):
            kept += 1
            continue
        digest.update(repr(tuple(row)).encode())
        for coverage_id, content in linked.get(name, ()):
            digest.update(content)
            selection.coverage.append(coverage_id)
        selection.reservations.append(name)
        selection.ledger_keys.add(row["ledger_key"])
        cost = row["reserved_cost_usd"]
        if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
            amounts.append(cost)
        else:
            without += 1
    for row in requests:
        if needed(row, row["started_at"]):
            kept += 1
            continue
        digest.update(repr(tuple(row)).encode())
        selection.coverage.append(row["coverage_id"])
        selection.ledger_keys.add(row["ledger_key"])
        without += 1
    selection.found = Unfinished(
        len(amounts) + without, math.fsum(amounts), without, digest.hexdigest(), kept
    )
    return selection


def find_unfinished(path: Path, before: float, window: float = 30 * _DAY) -> Unfinished:
    """Count the unfinished spending records that ended before *before*. Read-only.

    *window* is the longest time in seconds that a limit looks back.
    """
    with _store(path, write=False) as store:
        if store is None:
            return Unfinished(0, 0.0, 0, "")
        return _select_unfinished(*store, before, window).found


def delete_unfinished(
    path: Path,
    before: float,
    fingerprint: str,
    window: float = 30 * _DAY,
    *,
    confirmed: bool = False,
) -> ScrubResult:
    """Delete the confirmed records if they are still exactly those of the preview."""
    if confirmed is not True or not _TOKEN.fullmatch(fingerprint):
        raise ValueError("Preview the unfinished spending records and confirm their removal.")
    scrub_out: list[ScrubResult] = []
    with _store(path, write=True, scrub_out=scrub_out) as store:
        if store is None:
            raise FileNotFoundError
        db, identity = store
        selection = _select_unfinished(db, identity, before, window)
        if selection.found.fingerprint != fingerprint:
            raise SelectionChanged("the unfinished spending records are not as in the list")
        for statement, values in (
            # A reader that compares the generation must see that records are gone.
            (
                "UPDATE budget_reservation_generation SET generation=generation+1 "
                "WHERE ledger_key=?",
                sorted(selection.ledger_keys),
            ),
            ("DELETE FROM budget_guard_coverage WHERE coverage_id=?", selection.coverage),
            ("DELETE FROM budget_reservations WHERE reservation_id=?", selection.reservations),
        ):
            table = statement.split()[1 if statement.startswith("UPDATE") else 2]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                db.executemany(statement, [(value,) for value in values])
    return scrub_out[0] if scrub_out else ScrubResult(SCRUB_FAILED, "scrub did not run")
