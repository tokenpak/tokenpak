# SPDX-License-Identifier: Apache-2.0
"""Single-owner task messages. The trusted host owns the store and all bindings.

An acknowledged finding is still recoverable. There is no verdict or deployment
operation here. The local service checks grants even when replaying a retry.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TypeVar

from . import _sqlite
from ._task_access import Actor, Right, Task, TaskService, TaskSession, _ids, _positive

__all__: list[str] = []

_T = TypeVar("_T")
_EVENT_ID = re.compile("[a-f0-9]{64}")
_PAGE = 50


class MailboxUnavailableError(sqlite3.OperationalError):
    """An established task mailbox store is missing, uninitialized, or mismatched."""


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_store_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        store_id TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS task_events (
        scope TEXT NOT NULL, seq INTEGER NOT NULL,
        event_id TEXT NOT NULL, thread_id TEXT NOT NULL, parent_id TEXT,
        sender TEXT NOT NULL, recipient TEXT NOT NULL, retry TEXT NOT NULL,
        version TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, revision TEXT,
        linked_at INTEGER, depth INTEGER, acknowledged INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(scope,seq), UNIQUE(scope,event_id), UNIQUE(scope,sender,retry)
    )""",
    "CREATE INDEX IF NOT EXISTS task_children ON task_events(scope,parent_id)",
    "CREATE INDEX IF NOT EXISTS task_threads ON task_events(scope,thread_id,linked_at,depth,seq)",
    "CREATE INDEX IF NOT EXISTS task_inbox ON task_events(scope,recipient,linked_at,depth,seq)",
    """CREATE INDEX IF NOT EXISTS task_unread ON task_events(scope,recipient,linked_at,depth,seq)
       WHERE acknowledged=0""",
    """CREATE INDEX IF NOT EXISTS task_hints
       ON task_events(scope,recipient,(kind='finding'),linked_at,depth,seq,event_id)
       WHERE acknowledged=0 AND linked_at IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS task_sync (
        scope TEXT NOT NULL, recipient TEXT NOT NULL, device TEXT NOT NULL,
        last_event TEXT NOT NULL, PRIMARY KEY(scope,recipient,device)
    )""",
)


def _key(identity: Task | Actor) -> str:
    return json.dumps(astuple(identity), separators=(",", ":"))


def _event_id(value: str) -> None:
    if type(value) is not str or not _EVENT_ID.fullmatch(value):
        raise ValueError("Invalid event ID")


def _limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= _PAGE:
        raise ValueError("Invalid page size")


@dataclass(frozen=True)
class Draft:
    """Private until accepted. Keep the same task, assignment and retry ID offline."""

    task: Task
    sender: Actor
    version: int
    recipient: Actor
    retry_id: str
    body: str = field(repr=False)
    kind: str = "message"
    revision: str | None = None
    parent_id: str | None = None
    thread_id: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.task) is not Task
            or type(self.sender) is not Actor
            or type(self.recipient) is not Actor
        ):
            raise ValueError("Missing task or identity")
        if self.sender == self.recipient:
            raise ValueError("A direct message needs another recipient")
        _positive(self.version)
        _ids(self.retry_id)
        if self.revision is not None:
            _ids(self.revision)
        if type(self.kind) is not str or self.kind not in (
            "message",
            "question",
            "finding",
            "update",
        ):
            raise ValueError("Invalid message kind")
        if (
            type(self.body) is not str
            or not 0 < len(self.body) <= 8192
            or not self.body.strip()
            or "\0" in self.body
        ):
            raise ValueError("Invalid message body")
        try:
            self.body.encode("utf8")
        except UnicodeEncodeError:
            raise ValueError("Invalid message encoding") from None
        if self.parent_id is not None or self.thread_id is not None:
            _event_id(self.parent_id)
            _event_id(self.thread_id)
            if self.event_id in (self.parent_id, self.thread_id):
                raise ValueError("Self-referential reply")

    @property
    def event_id(self) -> str:
        # Offline clients can link an unsent parent. An ID confers no rights.
        key = json.dumps([_key(self.task), _key(self.sender), self.retry_id], separators=(",", ":"))
        return sha256(key.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Message:
    event_id: str
    thread_id: str
    parent_id: str | None
    sender: Actor
    recipient: Actor
    kind: str
    body: str = field(repr=False)
    revision: str | None
    acknowledged: bool
    answered: bool


def _sqlite_primary_code(error: sqlite3.DatabaseError) -> int | None:
    code = getattr(error, "sqlite_errorcode", None)
    return (code & 0xFF) if type(code) is int else None


def _is_busy_or_locked(error: sqlite3.DatabaseError) -> bool:
    primary = _sqlite_primary_code(error)
    if primary is not None:
        return primary in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _is_corruption_or_notadb(error: sqlite3.DatabaseError) -> bool:
    primary = _sqlite_primary_code(error)
    if primary is not None:
        return primary in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    text = str(error).lower()
    return "database disk image is malformed" in text or "file is not a database" in text


@contextmanager
def _transaction(
    path: Path,
    *,
    create: bool = True,
    expected_store_id: str | None = None,
    observed_store_id: list[str] | None = None,
    wal: bool = True,
) -> Iterator[sqlite3.Connection]:
    # Serialize duplicate detection, per-task sequence allocation and linking,
    # including simultaneous first use from separate SQLite connections.
    # The host supplies a private directory. Also restrict the new file on
    # systems where a permissive umask would otherwise allow other users.
    if expected_store_id is not None:
        create = False
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        except OSError as error:
            raise sqlite3.OperationalError("Unable to create the message log") from error
        else:
            os.close(fd)
        resolved = path.resolve(strict=True)
        conn = _sqlite.connect(resolved, wait_ms=1000)
    else:
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            raise MailboxUnavailableError("Established mailbox store unavailable") from error
        if not resolved.is_file():
            raise MailboxUnavailableError("Established mailbox store unavailable")
        try:
            uri = f"{resolved.as_uri()}?mode=rw"
            conn = _sqlite.connect(uri, wait_ms=1000, uri=True, wal=wal)
        except sqlite3.DatabaseError as error:
            if _is_busy_or_locked(error):
                raise
            raise MailboxUnavailableError("Established mailbox store unavailable") from error

    # Keep the wait short under the policy lock. A busy writer gets a visible
    # error and can retry the same ID. Use one WAL path for aliases.
    with closing(conn) as db:
        db.row_factory = sqlite3.Row
        verified = False
        try:
            db.execute("PRAGMA synchronous=FULL")
            with _sqlite._write_transaction(db):
                if create:
                    for statement in _SCHEMA:
                        db.execute(statement)
                    db.execute(
                        "INSERT OR IGNORE INTO task_store_meta(singleton,store_id) VALUES (1,?)",
                        (secrets.token_hex(32),),
                    )
                meta = db.execute(
                    "SELECT store_id FROM task_store_meta WHERE singleton=1"
                ).fetchone()
                if meta is None or type(meta[0]) is not str or not _EVENT_ID.fullmatch(meta[0]):
                    raise MailboxUnavailableError("Established mailbox store unavailable")
                if expected_store_id is not None and meta[0] != expected_store_id:
                    raise MailboxUnavailableError("Mailbox store identity mismatch")
                if observed_store_id is not None:
                    observed_store_id.append(meta[0])
                verified = True
                yield db
        except sqlite3.DatabaseError as error:
            if not create and not isinstance(error, MailboxUnavailableError):
                if _is_corruption_or_notadb(error):
                    raise MailboxUnavailableError(
                        "Established mailbox store unavailable"
                    ) from error
                if not verified and not _is_busy_or_locked(error):
                    raise MailboxUnavailableError(
                        "Established mailbox store unavailable"
                    ) from error
            raise


def _append(db: sqlite3.Connection, draft: Draft) -> str:
    scope, sender, recipient = _key(draft.task), _key(draft.sender), _key(draft.recipient)
    event = draft.event_id
    thread = draft.thread_id or event
    version = str(draft.version)
    content = (recipient, draft.kind, draft.body, draft.revision, draft.parent_id, thread, version)
    existing = db.execute(
        """SELECT recipient,kind,body,revision,parent_id,thread_id,version
           FROM task_events WHERE scope=? AND sender=? AND retry=?""",
        (scope, sender, draft.retry_id),
    ).fetchone()
    if existing is not None:
        if tuple(existing) != content:
            raise ValueError("Conflicting retry ID")
        return event

    sequence = db.execute(
        "SELECT coalesce(max(seq),0)+1 FROM task_events WHERE scope=?", (scope,)
    ).fetchone()[0]
    db.execute(
        """INSERT INTO task_events
           (scope,seq,event_id,sender,retry,recipient,kind,body,revision,parent_id,thread_id,version)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (scope, sequence, event, sender, draft.retry_id, *content),
    )
    # Unknown, inaccessible and mismatched parents all leave the reply private.
    # Once a chain reaches its root, make it visible together at the current
    # sequence. A device already past an early reply then sees that reply too.
    db.execute(
        """WITH RECURSIVE connected(event_id,sender,recipient,depth) AS (
           SELECT e.event_id,e.sender,e.recipient,0 FROM task_events e
           WHERE e.scope=:scope AND e.event_id=:event AND (e.parent_id IS NULL OR EXISTS (
                SELECT 1 FROM task_events p WHERE p.scope=e.scope AND p.event_id=e.parent_id
                  AND p.thread_id=e.thread_id AND p.sender=e.recipient AND p.recipient=e.sender
                  AND p.linked_at IS NOT NULL
           ))
           UNION ALL
           SELECT c.event_id,c.sender,c.recipient,p.depth+1 FROM connected p
              JOIN task_events c ON c.parent_id=p.event_id AND c.scope=:scope
              WHERE c.thread_id=:thread AND c.sender=p.recipient AND c.recipient=p.sender
                AND c.linked_at IS NULL
        )
        UPDATE task_events SET linked_at=:sequence, depth=(
            SELECT depth FROM connected WHERE connected.event_id=task_events.event_id
        )
          WHERE scope=:scope AND event_id IN (SELECT event_id FROM connected)""",
        dict(scope=scope, event=event, thread=thread, sequence=sequence),
    )
    return event


class TaskMailbox:
    """A private handler for one verified task binding and an explicit local database."""

    @classmethod
    def provision(cls, path: Path) -> str:
        """Explicitly provision a brand-new private mailbox database and return its store ID."""
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("Expected an absolute path in the host's private directory")
        if os.path.lexists(path):
            raise FileExistsError("Mailbox database already exists")
        # Stage and initialize in a private sibling file, then publish via
        # non-overwriting atomic link so a failed or racing provision can never
        # expose a blank file or unlink a concurrently created mailbox at `path`.
        staged = path.parent / f".{path.name}.{secrets.token_hex(16)}.provision.tmp"
        try:
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except OSError as error:
            raise sqlite3.OperationalError("Unable to create the message log") from error
        try:
            os.close(fd)
            store_id = secrets.token_hex(32)
            with closing(_sqlite.connect(staged.resolve(strict=True), wait_ms=1000)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                with _sqlite._write_transaction(db):
                    for statement in _SCHEMA:
                        db.execute(statement)
                    db.execute(
                        "INSERT INTO task_store_meta(singleton,store_id) VALUES (1,?)",
                        (store_id,),
                    )
            try:
                os.link(staged, path)
            except FileExistsError:
                raise FileExistsError("Mailbox database already exists") from None
            except OSError as error:
                raise sqlite3.OperationalError("Unable to publish the message log") from error
            return store_id
        finally:
            for suffix in ("", "-journal", "-wal", "-shm"):
                side = staged.with_name(staged.name + suffix)
                try:
                    side.unlink(missing_ok=True)
                except OSError:
                    pass

    def __init__(
        self,
        path: Path,
        service: TaskService,
        task: Task,
        actor: Actor,
        version: int,
        *,
        current_session: Callable[[], str],
        store_id: str | None = None,
        create_if_missing: bool | None = None,
    ) -> None:
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("Expected an absolute path in the host's private directory")
        if store_id is not None:
            _event_id(store_id)
        if create_if_missing is not None and type(create_if_missing) is not bool:
            raise ValueError("Invalid mailbox provisioning flag")
        if store_id is not None and create_if_missing is True:
            raise ValueError("Cannot provision when reopening an established store ID")
        self._session: TaskSession = service.bind(
            task, actor, version, current_session=current_session
        )
        self._path = path
        self._task, self._actor, self._version = task, actor, version
        self._scope, self._recipient = _key(task), _key(actor)
        self._store_id: str | None = store_id
        self._create_if_missing: bool = (
            (store_id is None) if create_if_missing is None else create_if_missing
        )
        self._last_hint: tuple[tuple[str, ...], int] = ((), 0)

    @property
    def store_id(self) -> str | None:
        """Stable store identity once provisioned or observed."""
        return self._store_id

    def _run(
        self, operation: Callable[[sqlite3.Connection], _T], recipient: Actor | None = None
    ) -> _T:
        def checked() -> _T:
            observed: list[str] = []
            allow_create = self._create_if_missing and self._store_id is None
            with _transaction(
                self._path,
                create=allow_create,
                expected_store_id=self._store_id,
                observed_store_id=observed,
            ) as db:
                result = operation(db)
            if self._store_id is None and observed:
                self._store_id = observed[0]
            return result

        right = Right.READ if recipient is None else Right.SEND
        return self._session.run(right, self._task.task_id, checked, recipient=recipient)

    @property
    def session(self) -> TaskSession:
        """The same live binding serves discovery and local messages."""
        return self._session

    def reply_target(self, parent_id: str) -> tuple[Actor, str]:
        """Use only a linked message addressed to this exact caller as a parent."""
        _event_id(parent_id)

        def lookup(db: sqlite3.Connection) -> tuple[Actor, str]:
            row = db.execute(
                """SELECT sender,thread_id FROM task_events
                   WHERE scope=? AND recipient=? AND event_id=? AND linked_at IS NOT NULL""",
                (self._scope, self._recipient, parent_id),
            ).fetchone()
            if row is None:
                raise PermissionError("Message unavailable")
            return Actor(*json.loads(row[0])), row[1]

        return self._run(lookup)

    def evidence_target(self, event_id: str) -> Draft:
        """Recover the accepted draft only for its current, linked recipient."""
        _event_id(event_id)

        def lookup(db: sqlite3.Connection) -> Draft:
            row = db.execute(
                """SELECT sender,retry,body,kind,revision,parent_id,thread_id
                   FROM task_events WHERE scope=? AND recipient=? AND event_id=? AND version=?
                   AND linked_at IS NOT NULL AND revision IS NOT NULL""",
                (self._scope, self._recipient, event_id, str(self._version)),
            ).fetchone()
            if row is None:
                raise PermissionError("Message unavailable")
            draft = Draft(
                self._task,
                Actor(*json.loads(row["sender"])),
                self._version,
                self._actor,
                row["retry"],
                row["body"],
                row["kind"],
                row["revision"],
                row["parent_id"],
                row["thread_id"] if row["parent_id"] is not None else None,
            )
            if draft.event_id != event_id or (draft.thread_id or event_id) != row["thread_id"]:
                raise PermissionError("Message unavailable")
            return draft

        return self._run(lookup)

    def send(self, draft: Draft) -> str:
        """Queue an original or reply. The receipt proves durable acceptance only."""
        if type(draft) is not Draft or (draft.task, draft.sender, draft.version) != (
            self._task,
            self._actor,
            self._version,
        ):
            raise PermissionError("Draft does not match the current assignment")
        if draft.parent_id is not None:
            self._session.run(Right.READ, self._task.task_id, lambda: None)
        return self._run(lambda db: _append(db, draft), draft.recipient)

    def _page(
        self,
        db: sqlite3.Connection,
        *,
        limit: int,
        after: str | None,
        thread: str | None = None,
        unread_only: bool = False,
        exact: str | None = None,
    ) -> tuple[Message, ...]:
        # Expose only exact event IDs. Raw sequence gaps would reveal unrelated activity.
        params = dict(
            scope=self._scope,
            actor=self._recipient,
            thread=thread,
            limit=limit,
            linked=0,
            depth=0,
            seq=0,
            after=after,
            exact=exact,
        )
        audience = (
            "recipient=:actor"
            if thread is None
            else "thread_id=:thread AND (recipient=:actor OR sender=:actor)"
        )
        if after is not None:
            position = db.execute(
                f"""SELECT linked_at,depth,seq FROM task_events
                    WHERE scope=:scope AND event_id=:after AND {audience} AND linked_at IS NOT NULL""",
                params,
            ).fetchone()
            if position is not None:
                params.update(linked=position[0], depth=position[1], seq=position[2])
            # An expired or unavailable cursor starts a fresh authorized page.
        read_filter = "AND acknowledged=0" if unread_only else ""
        exact_filter = "AND event_id=:exact" if exact is not None else ""
        rows = db.execute(
            f"""SELECT event_id,thread_id,parent_id,sender,recipient,kind,body,revision,acknowledged,
                    EXISTS(SELECT 1 FROM task_events c WHERE c.scope=e.scope
                           AND c.parent_id=e.event_id AND c.linked_at IS NOT NULL) AS answered
                FROM task_events e
                WHERE scope=:scope AND {audience} AND (linked_at,depth,seq) > (:linked,:depth,:seq)
                      {read_filter} {exact_filter}
                ORDER BY linked_at,depth,seq LIMIT :limit""",
            params,
        )
        return tuple(
            Message(
                row["event_id"],
                row["thread_id"],
                row["parent_id"],
                Actor(*json.loads(row["sender"])),
                Actor(*json.loads(row["recipient"])),
                row["kind"],
                row["body"],
                row["revision"],
                bool(row["acknowledged"]),
                bool(row["answered"]),
            )
            for row in rows
        )

    def unread_hint(self, *, repeat: bool = False) -> dict | None:
        """Probe only current unread IDs. The ninth row signals a larger backlog."""

        def check(db: sqlite3.Connection) -> tuple[tuple[str, ...], int]:
            events = tuple(
                row[0]
                for row in db.execute(
                    """SELECT event_id FROM task_events INDEXED BY task_hints
                       WHERE scope=? AND recipient=? AND acknowledged=0 AND linked_at IS NOT NULL
                       ORDER BY (kind='finding') DESC,linked_at DESC,depth DESC,seq DESC
                       LIMIT 9""",
                    (self._scope, self._recipient),
                )
            )
            for event in events:
                _event_id(event)
            return events[:8], len(events)

        snapshot = self._run(check)
        previous, self._last_hint = self._last_hint, snapshot
        if not snapshot[1] or (not repeat and snapshot == previous):
            return None
        return {"event_ids": list(snapshot[0]), "unread_at_least": snapshot[1]}

    def pull(self, event_id: str) -> Message:
        """An ID from a hint grants no rights. Recheck the incoming audience."""
        _event_id(event_id)
        rows = self._run(lambda db: self._page(db, limit=1, after=None, exact=event_id))
        if not rows:
            raise PermissionError("Message unavailable")
        return rows[0]

    def inbox(
        self, *, limit: int = 20, after: str | None = None, unread_only: bool = False
    ) -> tuple[Message, ...]:
        """Bounded recovery view. Acknowledged and answered findings remain available."""
        _limit(limit)
        if after is not None:
            _event_id(after)
        if type(unread_only) is not bool:
            raise ValueError("Invalid unread filter")
        return self._run(
            lambda db: self._page(db, limit=limit, after=after, unread_only=unread_only)
        )

    def thread(
        self, thread_id: str, *, limit: int = 20, after: str | None = None
    ) -> tuple[Message, ...]:
        _event_id(thread_id)
        _limit(limit)
        if after is not None:
            _event_id(after)
        return self._run(lambda db: self._page(db, limit=limit, after=after, thread=thread_id))

    def ack(self, event_id: str) -> None:
        """An explicit receipt changes only this recipient's one message."""
        _event_id(event_id)

        def mark(db):
            changed = db.execute(
                """UPDATE task_events SET acknowledged=1
                   WHERE scope=? AND recipient=? AND event_id=? AND linked_at IS NOT NULL""",
                (self._scope, self._recipient, event_id),
            )
            if not changed.rowcount:
                raise PermissionError("Message unavailable")

        self._run(mark)

    def _position(self, db: sqlite3.Connection, device: str) -> str | None:
        saved = db.execute(
            "SELECT last_event FROM task_sync WHERE scope=? AND recipient=? AND device=?",
            (self._scope, self._recipient, device),
        ).fetchone()
        return saved[0] if saved else None

    def sync(self, device: str, *, limit: int = 20) -> tuple[Message, ...]:
        """Replays the same page until the device confirms it durably saved the IDs."""
        _ids(device)
        _limit(limit)
        return self._run(lambda db: self._page(db, limit=limit, after=self._position(db, device)))

    def confirm_sync(self, device: str, ids: tuple[str, ...]) -> None:
        _ids(device)
        if type(ids) is not tuple:
            raise ValueError("Expected a fixed page of event IDs")
        _limit(len(ids))
        for event in ids:
            _event_id(event)

        def advance(db):
            position = self._position(db, device)
            if position == ids[-1]:
                pos_row = db.execute(
                    """SELECT linked_at,depth,seq FROM task_events
                       WHERE scope=? AND recipient=? AND event_id=? AND linked_at IS NOT NULL""",
                    (self._scope, self._recipient, position),
                ).fetchone()
                if pos_row is None:
                    raise ValueError("Page changed or incomplete, synchronize again")
                recent = tuple(
                    row[0]
                    for row in db.execute(
                        """SELECT event_id FROM task_events
                           WHERE scope=? AND recipient=? AND linked_at IS NOT NULL
                             AND (linked_at,depth,seq) <= (?,?,?)
                           ORDER BY linked_at DESC,depth DESC,seq DESC
                           LIMIT ?""",
                        (
                            self._scope,
                            self._recipient,
                            pos_row[0],
                            pos_row[1],
                            pos_row[2],
                            len(ids),
                        ),
                    )
                )[::-1]
                if recent != ids:
                    raise ValueError("Page changed or incomplete, synchronize again")
                return  # The commit succeeded and the full contiguous page matches.
            batch = self._page(db, limit=len(ids), after=position)
            if tuple(message.event_id for message in batch) != ids:
                raise ValueError("Page changed or incomplete, synchronize again")
            db.execute(
                """INSERT INTO task_sync(scope,recipient,device,last_event) VALUES(?,?,?,?)
                   ON CONFLICT(scope,recipient,device) DO UPDATE SET last_event=excluded.last_event""",
                (self._scope, self._recipient, device, ids[-1]),
            )

        self._run(advance)
