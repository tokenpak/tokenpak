# SPDX-License-Identifier: Apache-2.0
"""References to the messages of one enrolled client source, never their text.

Off: nothing in TokenPak calls this module. A trusted host must enroll a source, hold
the ``capture`` right on it and supply the key. See docs/companion-task-events.md.
"""

from __future__ import annotations

import hmac
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import astuple, dataclass, replace
from pathlib import Path
from typing import TypeVar

from tokenpak._paths import sqlite_uri

from . import _sqlite
from ._task_access import Actor, Task, _ids, _positive
from ._task_events import TaskMailbox, _event_id, _limit, _transaction

__all__: list[str] = []

_T = TypeVar("_T")
_KEPT_SECONDS = 30 * 24 * 3600
_BATCH = 256
_KINDS = ("message", "question", "reply", "amendment", "withdrawal", "tool_result")
_LINKED = ("reply", "amendment", "withdrawal")
_ROLES = ("user", "assistant", "system", "developer", "tool")
_FIELDS = (
    "native_id,revision,kind,role,issuer,start_at,end_at,fingerprint,observed_at,effective_at,"
    "request_id,parent_id"
)
# Only the keyed IDs and the cursor stay after a removal. Everything else becomes NULL.
_CLEAR = (
    "UPDATE task_capture_events SET expires_at=NULL,"
    + ",".join(f"{name}=NULL" for name in _FIELDS.split(","))
    + " WHERE expires_at IS NOT NULL AND "
)
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_capture_streams (
        stream TEXT PRIMARY KEY, source TEXT NOT NULL, member TEXT NOT NULL,
        key_check TEXT NOT NULL, cursor INTEGER NOT NULL,
        enrolled_at INTEGER, ends_at INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS task_capture_work_items (
        work_item TEXT PRIMARY KEY, checked_at REAL NOT NULL, version TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS task_capture_events (
        stream TEXT NOT NULL, event TEXT NOT NULL, native_id TEXT, revision TEXT,
        kind TEXT, role TEXT, issuer TEXT, start_at INTEGER, end_at INTEGER, fingerprint TEXT,
        observed_at INTEGER, effective_at INTEGER, request_id TEXT, parent_id TEXT,
        expires_at INTEGER, PRIMARY KEY(stream,event)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS task_capture_positions
       ON task_capture_events(stream,start_at) WHERE start_at IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS task_capture_expiry
       ON task_capture_events(expires_at) WHERE expires_at IS NOT NULL""",
)


class CaptureKeyError(PermissionError):
    """The key is not the one that this database was enrolled with."""


def _number(*values: int) -> None:
    if any(type(value) is not int or not 0 <= value < 2**63 for value in values):
        raise ValueError("Invalid position or time")


@dataclass(frozen=True)
class CaptureSource:
    """One conversation of a client. A rotated or reset record needs a new generation."""

    installation: str
    source_id: str
    conversation: str
    purpose: str
    generation: int = 1

    def __post_init__(self) -> None:
        _ids(self.installation, self.source_id, self.conversation, self.purpose)
        _positive(self.generation)


@dataclass(frozen=True)
class Reference:
    """One original record. The host supplies each field; nothing is inferred.

    ``fingerprint`` is the SHA-256 of the exact original. The database keeps only a
    keyed digest of it, because the hash of a short message can be guessed.
    """

    native_id: str
    revision: str
    kind: str
    role: str
    issuer: str
    start: int
    end: int
    fingerprint: str
    observed_at: int
    effective_at: int
    request_id: str | None = None
    parent_id: str | None = None

    def __post_init__(self) -> None:
        links = [value for value in (self.request_id, self.parent_id) if value is not None]
        _ids(self.native_id, self.revision, self.issuer, *links)
        _number(self.start, self.end, self.observed_at, self.effective_at)
        _event_id(self.fingerprint)
        _ids(self.kind, self.role)
        if self.kind not in _KINDS or self.role not in _ROLES:
            raise ValueError("Invalid evidence kind or role")
        if self.kind in _LINKED and self.parent_id is None:
            raise ValueError("Missing evidence target")
        if self.start >= self.end or self.effective_at > self.observed_at:
            raise ValueError("Invalid position or time")


@dataclass(frozen=True)
class StoredReference:
    """A saved reference, with its keyed fingerprint, for :meth:`TaskCapture.matches`."""

    reference: Reference
    expires_at: int
    parent_known: bool


def _digest(key: bytes, *parts: object) -> str:
    data = json.dumps(parts, separators=(",", ":")).encode("ascii")
    return hmac.new(key, data, "sha256").hexdigest()


def stream_id(key: bytes, task: Task, actor: Actor, source: CaptureSource) -> str:
    """The keyed ID of a stream. The host can keep it to remove the stream later."""
    if type(key) is not bytes or len(key) != 32:
        raise ValueError("Expected a 32-byte key")
    if type(task) is not Task or type(actor) is not Actor or type(source) is not CaptureSource:
        raise ValueError("Missing capture scope")
    return _digest(key, "stream", astuple(task), astuple(actor)[:-1], astuple(source))


def _enrolled(db: sqlite3.Connection) -> bool:
    sql = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_capture_streams'"
    return db.execute(sql).fetchone() is not None


def _active(row: sqlite3.Row | None, now: float) -> bool:
    return row is not None and row["ends_at"] is not None and now < row["ends_at"]


def _truncate(path: Path) -> bool:
    """Whether the write-ahead log, which can hold removed bytes, is empty now."""
    try:
        uri = sqlite_uri(path.resolve(strict=True), "mode=rw")
        with closing(_sqlite.connect(uri, wait_ms=100, uri=True)) as db:
            return db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    except (OSError, sqlite3.DatabaseError):  # The transaction before it is committed.
        return False


def remove(path: Path, stream: str | None = None, *, store_id: str | None = None) -> bool:
    """Clear one stream, or all of them. Only the trusted host calls this.

    It needs no permission and no key, so it also works after a withdrawal or the loss
    of the key. False means that a reader still holds old pages: call it again.
    """
    if stream is not None:
        _event_id(stream)
    with _transaction(path, create=False, expected_store_id=store_id, wal=False) as db:
        if not _enrolled(db):
            return True
        db.execute("PRAGMA secure_delete=ON").fetchall()
        db.execute(_CLEAR + "(? IS NULL OR stream=?)", (stream, stream))
        db.execute(
            "UPDATE task_capture_streams SET enrolled_at=NULL,ends_at=NULL "
            "WHERE ? IS NULL OR stream=?",
            (stream, stream),
        )
        if stream is None:  # The last policy version and clock are not for one stream.
            db.execute("DELETE FROM task_capture_work_items")
    return _truncate(path)


class TaskCapture:
    """The references of one source, for the actor that the mailbox is bound to.

    After each call, ``cleaned`` is what :func:`remove` returns: False means that a
    reader holds old pages, which can have expired references. Each call tries again.
    """

    cleaned: bool | None = None

    def __init__(self, mailbox: TaskMailbox, source: CaptureSource, key: bytes) -> None:
        self.stream = stream_id(key, mailbox._task, mailbox._actor, source)
        if source.source_id == mailbox._task.task_id:
            raise ValueError("A source needs its own resource")
        self._mailbox, self._source, self._key = mailbox, source, key
        self._key_check = _digest(key, "check")
        # What a policy decides is for all streams of its work item, whatever the task ID is:
        # its version, the end of a source for all users, and the end of a member's session.
        item, member = astuple(mailbox._task)[:-1], astuple(mailbox._actor)[:-1]
        self._work_item = _digest(key, "work item", item)
        self._shared = _digest(key, "source", item, source.source_id)
        self._member = _digest(key, "member", item, member)

    def _run(
        self,
        operation: Callable[..., _T],
        load: Callable[[sqlite3.Connection], _T] | None = None,
        *,
        enroll: bool = False,
        folders: tuple[str | None, ...] = (),
    ) -> _T:
        """Run *operation* between two checks, and *load* after the second one."""
        box, self.cleaned = self._mailbox, None
        path, store = box._path, box._store_id

        def checked(check: Callable[[], tuple[float, int, int]]) -> _T:
            with _transaction(path, create=False, expected_store_id=store, wal=False) as db:
                now, *ends = check()  # The wait for the lock can be long.
                if enroll:
                    for statement in _SCHEMA:
                        db.execute(statement)
                elif not _enrolled(db):
                    raise PermissionError("Source not enrolled")
                db.execute("PRAGMA secure_delete=ON").fetchall()
                other = "SELECT 1 FROM task_capture_streams WHERE key_check!=?"
                if db.execute(other, (self._key_check,)).fetchone() is not None:
                    raise CaptureKeyError("Capture key does not match")
                own = "SELECT * FROM task_capture_streams WHERE stream=?"
                row = db.execute(own, (self.stream,)).fetchone()
                used = "SELECT * FROM task_capture_work_items WHERE work_item=?"
                last = db.execute(used, (self._work_item,)).fetchone()
                if last and (now < last["checked_at"] or box._version < int(last["version"])):
                    raise PermissionError("Clock or policy is older than the last use")
                if not enroll and not _active(row, now):
                    raise PermissionError("Source not enrolled")
                result = operation(db, row, now, min(ends))
                self._limit(db, *check())
                box._store_id = db.execute("SELECT store_id FROM task_store_meta").fetchone()[0]
                return result if load is None else load(db)

        result = box.session._capture(self._source.source_id, checked, folders)
        self.cleaned = _truncate(path)
        return result

    def _limit(self, db: sqlite3.Connection, now: float, source: int, member: int) -> None:
        """Apply the last check to all that it covers, and clear what has ended.

        The source ends references and enrollments, the membership only enrollments.
        """
        for column, scope, end in (
            ("source", self._shared, source),
            ("member", self._member, member),
        ):
            change = f"UPDATE task_capture_streams SET ends_at=? WHERE {column}=? AND ends_at>?"
            db.execute(change, (end, scope, end))
        db.execute(
            "UPDATE task_capture_events SET expires_at=? WHERE expires_at>? "
            "AND stream IN (SELECT stream FROM task_capture_streams WHERE source=?)",
            (source, source, self._shared),
        )
        db.execute(
            "INSERT OR REPLACE INTO task_capture_work_items VALUES (?,?,?)",
            (self._work_item, now, str(self._mailbox._version)),
        )
        own = "SELECT * FROM task_capture_streams WHERE stream=?"
        if not _active(db.execute(own, (self.stream,)).fetchone(), now):
            raise PermissionError("Source not enrolled")
        db.execute(_CLEAR + "expires_at<=?", (now,))

    def enroll(self, start: int) -> int:
        """Start at *start*, the present end of the source. Return the cursor.

        An enrollment ends with the source or the membership, also if a new one follows.
        Before that end, this call adopts a longer permission and keeps the cursor.
        After it, or after a removal, the start cannot be before the saved cursor.
        """
        _number(start)

        def save(db: sqlite3.Connection, row: sqlite3.Row | None, now: float, until: int) -> int:
            position, since = start, int(now)
            if row is not None and _active(row, now):
                position, since = row["cursor"], row["enrolled_at"]
            elif row is not None and start < row["cursor"]:
                raise ValueError("Enrollment cannot start before the saved cursor")
            db.execute(
                "INSERT INTO task_capture_streams VALUES (?,?,?,?,?,?,?) ON CONFLICT(stream) DO "
                "UPDATE SET cursor=excluded.cursor,enrolled_at=excluded.enrolled_at,"
                "ends_at=excluded.ends_at",
                (self.stream, self._shared, self._member, self._key_check, position, since, until),
            )
            return position

        return self._run(save, enroll=True)

    def cursor(self) -> int:
        return self._run(lambda db, row, now, until: row["cursor"])

    def commit(
        self,
        expected: int,
        references: tuple[Reference, ...],
        following: int,
        folders: tuple[str | None, ...],
    ) -> int:
        """Save the references and move the cursor to *following*, both or neither.

        *folders* has the folder ID of each reference, or None if it is not known. One
        that is not of the project of the task refuses the batch, and none is saved.
        The same batch again returns the same cursor and writes no reference. An empty
        batch passes records that are not evidence.
        """
        _number(expected, following)
        if type(references) is not tuple or len(references) > _BATCH:
            raise ValueError("Invalid evidence batch")
        if type(folders) is not tuple or len(folders) != len(references):
            raise ValueError("Each reference needs its folder")
        position = expected
        for item in references:
            if type(item) is not Reference or not position <= item.start < item.end <= following:
                raise ValueError("Evidence is outside its batch")
            position = item.end
        if following <= expected:
            raise ValueError("The cursor must advance")

        def save(db: sqlite3.Connection, row: sqlite3.Row, now: float, _: int) -> int:
            repeated = row["cursor"] >= following
            if not repeated and row["cursor"] != expected:
                raise ValueError("Cursor does not match")
            for item in references:
                event = _digest(self._key, self.stream, item.native_id, item.revision)
                fields = list(astuple(item))
                fields[7] = self._sealed(item.fingerprint, self.stream)
                find = f"SELECT {_FIELDS} FROM task_capture_events WHERE stream=? AND event=?"
                saved = db.execute(find, (self.stream, event)).fetchone()
                known = saved is not None and (saved["native_id"] is None or list(saved) == fields)
                if not known if repeated else saved is not None:
                    raise ValueError("Conflicting evidence")
                if repeated:
                    continue
                if not row["enrolled_at"] <= item.effective_at <= item.observed_at <= now:
                    raise ValueError("Evidence is outside the enrolled time")
                db.execute(
                    f"INSERT INTO task_capture_events(stream,event,expires_at,{_FIELDS}) "
                    f"VALUES (?,?,?{',?' * len(fields)})",
                    (self.stream, event, int(now) + _KEPT_SECONDS, *fields),
                )
            if not repeated:
                move = "UPDATE task_capture_streams SET cursor=? WHERE stream=?"
                db.execute(move, (following, self.stream))
            return following

        return self._run(save, folders=folders)

    def _of(self, session: str | None) -> str:
        """The stream of this source in another *session* of the same person and client."""
        if session is None:
            return self.stream
        box = self._mailbox
        return stream_id(self._key, box._task, replace(box._actor, session=session), self._source)

    def read(
        self, after: int = 0, limit: int = 50, *, session: str | None = None
    ) -> tuple[StoredReference, ...]:
        """Current references in source order, from position *after*.

        An enrolled person can name an earlier *session*, but only one of their own.
        """
        _number(after)
        _limit(limit)
        stream = self._of(session)

        def load(db: sqlite3.Connection) -> tuple[StoredReference, ...]:
            rows = db.execute(
                f"SELECT {_FIELDS},expires_at,EXISTS(SELECT 1 FROM task_capture_events p "
                "WHERE p.stream=e.stream AND p.native_id=e.parent_id AND "
                # A correction of the same record is not its original.
                "(p.parent_id IS NOT p.native_id OR e.native_id!=e.parent_id)) "
                "FROM task_capture_events e "
                "WHERE stream=? AND start_at>=? ORDER BY start_at LIMIT ?",
                (stream, after, limit),
            ).fetchall()
            return tuple(StoredReference(Reference(*r[:-2]), r[-2], bool(r[-1])) for r in rows)

        return self._run(lambda *_: (), load)

    def matches(
        self, stored: StoredReference, fingerprint: str, *, session: str | None = None
    ) -> bool:
        """Whether the original that the client has now is the one that was recorded."""
        _event_id(fingerprint)
        sealed = self._sealed(fingerprint, self._of(session))
        return hmac.compare_digest(stored.reference.fingerprint, sealed)

    def _sealed(self, fingerprint: str, stream: str) -> str:
        return _digest(self._key, "original", stream, fingerprint)
