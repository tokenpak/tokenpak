# SPDX-License-Identifier: Apache-2.0
"""References of a client source: saved with the cursor, limited, and without any text."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import astuple, replace
from hashlib import sha256

import pytest

from tokenpak.companion import _sqlite, _task_access, _task_capture
from tokenpak.companion._task_access import (
    Actor,
    Assignment,
    Policy,
    Resource,
    Right,
    Task,
    TaskService,
)
from tokenpak.companion._task_capture import (
    CaptureKeyError,
    CaptureSource,
    Reference,
    TaskCapture,
    remove,
    stream_id,
)
from tokenpak.companion._task_events import Draft, TaskMailbox

START = 1_800_000_000
DAY = 24 * 3600
TASK = Task("org", "workspace", "project", "repository", "work-item", "task")
ME = Actor("person", "client", "session", "builder")
SECOND = replace(ME, session="second")
OTHER = Actor("other", "client", "session-2", "reviewer")
SOURCE = CaptureSource("machine", "source", "conversation", "evidence")
KEY = b"k" * 32
FOLDER = "f" * 64  # The folder ID of all records here. See test_task_scope.py.
SECRET = "marker-of-the-original-text"
RIGHTS = frozenset({Right.READ, Right.SEND, Right.CAPTURE})


OLD = {"observed_at": START, "effective_at": START}  # At the first enrollment.
NEW = {"observed_at": START + 5, "effective_at": START + 5}  # After a second enrollment.


def digest(text):
    return sha256(text.encode()).hexdigest()


def note(native_id="m-1", start=100, end=110, **changes):
    fields = dict(revision="r1", kind="message", role="user", issuer="person")
    fields |= dict(fingerprint=digest(SECRET), observed_at=START + 5, effective_at=START + 4)
    return Reference(**(dict(native_id=native_id, start=start, end=end) | fields | changes))


def save(own, expected, references, following):
    """Commit references that all come from the folder of the project."""
    return own.commit(expected, references, following, (FOLDER,) * len(references))


class Host:
    """The trusted side: one database, one policy and one clock."""

    def __init__(self, path, task=TASK):
        self.path, self.task, self.now = path, task, START
        self.folders = frozenset({(task.project, FOLDER)})
        self.service = TaskService(self.policy(), audit=lambda _: None, clock=lambda: self.now)

    def policy(self, version=1, actors=(ME, SECOND, OTHER), rights=RIGHTS, days=90, ends=()):
        """All permissions end after *days*. *ends* has other days for a source or an actor."""

        def end(name):
            return START + dict(ends).get(name, days) * DAY

        def resource(name):
            grants = frozenset((actor, right) for actor in actors for right in rights)
            return Resource(self.task, name, "owner", end(name), grants)

        people = tuple(Assignment(actor, end(actor), rights) for actor in actors)
        items = tuple(resource(name) for name in (self.task.task_id, "source", "source-2"))
        return Policy(self.task, version, "owner", RIGHTS, RIGHTS, people, items, self.folders)

    def mailbox(self, actor=ME, version=1):
        session = lambda: actor.session  # noqa: E731
        return TaskMailbox(
            self.path, self.service, self.task, actor, version, current_session=session
        )

    def capture(self, source=SOURCE, actor=ME, version=1, key=KEY):
        return TaskCapture(self.mailbox(actor, version), source, key)


@pytest.fixture
def host(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir()
    TaskMailbox.provision(folder / "tasks.db")
    return Host(folder / "tasks.db")


@pytest.fixture
def capture(host):
    """A source that was enrolled at position 100, five seconds ago."""
    own = host.capture()
    assert own.enroll(100) == 100
    host.now += 5
    return own


def rows(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def state(path):
    return [
        rows(path, f"SELECT * FROM {name} ORDER BY 1,2")
        for name in ("task_capture_streams", "task_capture_events", "task_capture_work_items")
    ]


def file_bytes(path):
    return b"".join(p.read_bytes() for p in path.parent.iterdir())


def saved_ids(own):
    return [item.reference.native_id for item in own.read()]


# Off, and unchanged until enrollment


def test_nothing_is_written_until_enrollment_and_the_mailbox_works_after_it(host):
    draft = Draft(TASK, ME, 1, OTHER, "retry", "local message")
    host.mailbox().send(draft)
    with closing(sqlite3.connect(host.path)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        schema = db.execute("SELECT * FROM sqlite_master").fetchall()
    before = host.path.read_bytes()
    own = host.capture()
    for call in (own.cursor, own.read, lambda: save(own, 0, (), 1)):
        with pytest.raises(PermissionError, match="not enrolled"):
            call()
    assert remove(host.path)
    assert host.path.read_bytes() == before

    own.enroll(100)
    assert set(schema) < set(rows(host.path, "SELECT * FROM sqlite_master"))
    assert [m.body for m in host.mailbox(OTHER).inbox()] == ["local message"]
    assert host.mailbox().send(replace(draft, retry_id="later"))


def test_no_use_before_enrollment_writes_to_a_new_database(host, monkeypatch):
    before = host.path.read_bytes()
    own = host.capture()
    for call in (own.cursor, own.read, lambda: save(own, 0, (), 1)):
        with pytest.raises(PermissionError, match="not enrolled"):
            call()
    assert remove(host.path)
    with pytest.raises(sqlite3.OperationalError, match="identity"):
        remove(host.path, store_id="0" * 64)
    checks = expire_at_the_last_check(host, monkeypatch, START + 90 * DAY)
    with pytest.raises(PermissionError, match="denied"):
        own.enroll(0)
    assert len(checks) == 3  # It failed after the tables were made.
    assert host.path.read_bytes() == before
    assert [p.name for p in host.path.parent.iterdir()] == [host.path.name]


def test_an_unfinished_log_of_another_program_is_kept_before_enrollment(host):
    """SQLite can move saved data out of that log. The contents and journal mode stay."""
    script = """
        import os, sqlite3, sys
        from pathlib import Path
        from tests.companion import test_task_capture as t

        host = t.Host(Path(sys.argv[1]))
        draft = t.Draft(t.TASK, t.ME, 1, t.OTHER, "first", "local message")
        host.mailbox().send(draft)
        other = sqlite3.connect(host.path)  # It keeps the log when the mailbox closes.
        other.execute("SELECT * FROM sqlite_master").fetchall()
        host.mailbox().send(t.replace(draft, retry_id="second"))
        os._exit(9)
    """
    command = [sys.executable, "-c", textwrap.dedent(script), str(host.path)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert done.returncode == 9, done.stderr
    assert host.path.with_name("tasks.db-wal").stat().st_size > 0
    with pytest.raises(PermissionError, match="not enrolled"):
        host.capture().cursor()
    assert remove(host.path)
    assert rows(host.path, "PRAGMA journal_mode") == [("wal",)]
    tables = rows(host.path, "SELECT name FROM sqlite_master WHERE name LIKE 'task_capture%'")
    assert tables == []
    assert [m.body for m in host.mailbox(OTHER).inbox()] == ["local message"] * 2


def test_a_missing_database_is_not_created(tmp_path):
    own = Host(tmp_path / "none.db").capture()
    with pytest.raises(sqlite3.OperationalError):
        own.enroll(0)
    assert not list(tmp_path.iterdir())


def test_a_journal_database_is_refused_and_nothing_is_written(tmp_path):
    path = tmp_path / "journal.db"
    with closing(_sqlite.connect(path)) as db:
        db.execute("CREATE TABLE entries (id INTEGER)")
        db.commit()
    before = path.read_bytes()
    with pytest.raises(sqlite3.OperationalError, match="unavailable"):
        Host(path).capture().enroll(0)
    assert path.read_bytes() == before


def test_nothing_in_the_product_uses_the_modules():
    root = _task_capture.__file__.rsplit("companion", 1)[0]
    script = """
        import pathlib, sys
        for path in pathlib.Path(sys.argv[1]).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for name in ("_task_capture", "_task_scope"):
                if name in text and path.name not in ("_task_capture.py", "_task_scope.py"):
                    print(path)
    """
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), root], capture_output=True, text=True
    )
    assert (done.returncode, done.stdout) == (0, "")


def test_nothing_from_before_the_enrollment(capture, host):
    with pytest.raises(ValueError, match="Conflicting"):
        save(capture, 50, (note(start=50, end=60),), 60)
    early = note(effective_at=START - 1)
    with pytest.raises(ValueError, match="enrolled time"):
        save(capture, 100, (early,), 110)
    assert save(capture, 100, (), 110) == 110  # The host passes over it.
    assert not capture.read()


# Content


def test_every_field_survives_and_no_original_is_in_the_files_or_errors(capture, host):
    full = note(
        kind="reply", role="assistant", issuer="agent-7", request_id="req-1", parent_id="m-0"
    )
    save(capture, 100, (full,), 120)
    (stored,) = host.capture().read()
    assert astuple(replace(stored.reference, fingerprint=full.fingerprint)) == astuple(full)
    assert capture.matches(stored, digest(SECRET)) and not capture.matches(stored, digest("no"))
    content = file_bytes(host.path)
    assert b"agent-7" in content  # The scan can find what is stored.
    for hidden in (SECRET, digest(SECRET), "conversation", "machine", "person"):
        assert hidden.encode() not in content
    assert KEY not in content


@pytest.mark.parametrize("field", ["native_id", "revision", "issuer", "request_id", "parent_id"])
@pytest.mark.parametrize("value", ["A title with words", "C:\\work\\a.txt", "/home/a", "\ud800"])
def test_text_paths_and_titles_are_refused_without_repeating_them(field, value):
    with pytest.raises(ValueError) as error:
        note(**{field: value})
    assert value not in str(error.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "finding"},
        {"role": "owner"},
        {"kind": "withdrawal"},  # It names no target.
        {"fingerprint": SECRET},
        {"end": 2**63},
        {"start": True},
        {"start": 110},
        {"effective_at": START + 6},
    ],
)
def test_unknown_or_impossible_values_are_refused(changes):
    with pytest.raises(ValueError):
        note(**changes)


# Duplicates and conflicts


def test_the_same_batch_again_changes_nothing_also_from_two_connections(capture, host):
    batch = (note(), note("m-2", 110, 120))
    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(save, host.capture(), 100, batch, 130) for _ in range(2)]
        assert [call.result() for call in calls] == [130, 130]
    before = state(host.path)
    assert save(host.capture(), 100, batch, 130) == 130
    assert state(host.path) == before
    assert saved_ids(capture) == ["m-1", "m-2"]


CHANGES = {
    "kind": "question",
    "role": "tool",
    "issuer": "else",
    "start": 101,
    "end": 111,
    "fingerprint": digest("else"),
    "observed_at": START + 4,
    "effective_at": START + 3,
    "request_id": "req",
    "parent_id": "m-0",
}


@pytest.mark.parametrize("field", CHANGES)
def test_one_id_and_revision_cannot_change(capture, host, field):
    save(capture, 100, (note(),), 120)
    before = state(host.path)
    changed = note(**{field: CHANGES[field]})
    with pytest.raises(ValueError, match="Conflicting"):
        save(capture, 100, (changed,), 120)
    later = replace(changed, start=130, end=140)
    with pytest.raises(ValueError, match="Conflicting"):
        save(capture, 120, (later,), 140)
    assert state(host.path) == before
    correction = note("m-1", 130, 140, revision="r2", kind="amendment", parent_id="m-1")
    assert save(capture, 120, (correction,), 140) == 140


@pytest.mark.parametrize(
    "expected,batch,following",
    [
        (110, (), 130),  # A gap.
        (90, (), 130),  # A step back.
        (90, (note("m-9", 90, 95),), 100),  # A used position with another record.
    ],
)
def test_a_cursor_that_does_not_fit_is_refused(capture, host, expected, batch, following):
    save(capture, 100, (), 120)
    before = state(host.path)
    with pytest.raises(ValueError):
        save(capture, expected, batch, following)
    assert state(host.path) == before


@pytest.mark.parametrize(
    "batch", [(note(), note("m-2", 105, 115)), (note(start=99),), (note(end=121),), [note()]]
)
def test_records_outside_the_batch_are_refused(capture, batch):
    with pytest.raises(ValueError):
        save(capture, 100, batch, 120)
    assert capture.cursor() == 100


def test_a_late_reply_waits_for_its_parent(capture):
    reply = note("m-2", 110, 120, kind="reply", parent_id="m-late")
    save(capture, 100, (reply,), 120)
    assert [item.parent_known for item in capture.read()] == [False]
    save(capture, 120, (note("m-late", 120, 130),), 130)
    save(capture, 130, (note("m-3", 130, 140, kind="reply", parent_id="m-2"),), 140)
    assert [item.parent_known for item in capture.read()] == [True, False, True]
    assert [item.reference.native_id for item in capture.read(after=120, limit=1)] == ["m-late"]


def test_a_record_is_not_its_own_parent(capture):
    change = dict(kind="amendment", parent_id="m-1")
    save(capture, 100, (note(revision="r2", **change),), 110)
    save(capture, 110, (note("m-1", 110, 120, revision="r3", **change),), 120)
    assert [item.parent_known for item in capture.read()] == [False, False]
    save(capture, 120, (note("m-2", 120, 130, kind="reply", parent_id="m-1"),), 130)
    save(capture, 130, (note("m-1", 130, 140),), 140)
    assert [item.parent_known for item in capture.read()] == [True, True, True, False]


# Interruption and rotation


@pytest.mark.parametrize(
    "stop", ["INSERT INTO task_capture_events", "SET cursor=?", "INTO task_capture_work_items"]
)
def test_a_killed_process_leaves_both_or_neither(capture, host, stop):
    """The process ends before the event, between event and cursor, and before the commit."""
    script = f"""
        import os, sys
        from pathlib import Path
        from tests.companion import test_task_capture as t
        from tokenpak.companion import _sqlite

        connect = _sqlite.connect

        class Stopping:
            def __init__(self, db): object.__setattr__(self, "db", db)
            def __getattr__(self, name): return getattr(self.db, name)
            def __setattr__(self, name, value): setattr(self.db, name, value)
            def execute(self, sql, *args):
                if {stop!r} in sql:
                    print("reached", flush=True)
                    os._exit(9)
                return self.db.execute(sql, *args)

        _sqlite.connect = lambda *a, **k: Stopping(connect(*a, **k))
        host = t.Host(Path(sys.argv[1]))
        host.now += 5
        t.save(host.capture(), 100, (t.note(),), 120)
    """
    before = state(host.path)
    command = [sys.executable, "-c", textwrap.dedent(script), str(host.path)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (9, "reached\n"), done.stderr
    assert state(host.path) == before
    assert save(capture, 100, (note(),), 120) == 120
    assert saved_ids(capture) == ["m-1"]


def test_rotation_needs_a_new_generation(capture, host):
    save(capture, 100, (note(),), 120)
    with pytest.raises(ValueError, match="Conflicting"):  # The file is shorter now.
        save(capture, 0, (note("m-2", 0, 10),), 20)
    rotated = host.capture(replace(SOURCE, generation=2))
    with pytest.raises(PermissionError, match="not enrolled"):
        rotated.cursor()
    rotated.enroll(0)
    save(rotated, 0, (note("m-2", 0, 10, **NEW),), 20)
    assert (saved_ids(capture), saved_ids(rotated)) == (["m-1"], ["m-2"])
    assert (capture.cursor(), rotated.cursor()) == (120, 20)


# Scope


def test_two_agents_in_one_session_have_separate_records(capture, host):
    second = host.capture(replace(SOURCE, conversation="sub-agent"))
    second.enroll(0)
    save(second, 0, (note("m-1", 0, 9, **NEW),), 10)
    assert not capture.read() and capture.cursor() == 100
    save(capture, 100, (note(),), 120)
    assert [item.reference.start for item in second.read()] == [0]
    with pytest.raises(PermissionError, match="not enrolled"):
        host.capture(actor=OTHER).read()


def test_a_moved_or_aliased_database_keeps_its_cursor(capture, host, tmp_path):
    save(capture, 100, (note(),), 120)
    host.path.parent.rename(tmp_path / "moved")
    moved = Host(tmp_path / "moved" / "tasks.db")
    moved.now = host.now
    assert (moved.capture().enroll(500), saved_ids(moved.capture())) == (120, ["m-1"])
    alias = Host(tmp_path / "moved" / ".." / "moved" / "tasks.db")
    alias.now = host.now
    assert save(alias.capture(), 100, (note(),), 120) == 120
    assert len(moved.capture().read()) == 1


@pytest.mark.parametrize("root", ["C:\\work\\project", "/work/project", "../project", "", None])
def test_a_folder_does_not_name_a_project(root):
    with pytest.raises(ValueError, match="opaque"):
        replace(TASK, project=root)
    with pytest.raises(ValueError, match="opaque"):
        replace(SOURCE, source_id=root)


def test_the_same_source_name_in_two_projects_is_not_shared(capture, host):
    save(capture, 100, (note(),), 120)
    other = Host(host.path, replace(TASK, project="project-2"))
    with pytest.raises(PermissionError, match="not enrolled"):
        other.capture().read()


# Permission and time


@pytest.mark.parametrize("missing", [Right.CAPTURE, Right.READ])
def test_recording_needs_its_own_permission(host, missing):
    host.service.replace(host.policy(2, rights=RIGHTS - {missing}))
    with pytest.raises(PermissionError, match="denied"):
        host.capture(version=2).enroll(0)
    with pytest.raises(ValueError, match="own resource"):
        host.capture(replace(SOURCE, source_id="task"), version=2)


def test_withdrawal_and_a_lost_membership_stop_reading_and_writing(capture, host):
    save(capture, 100, (note(),), 120)
    before = state(host.path)
    host.service.replace(host.policy(2, actors=(OTHER,)))
    for call in (capture.read, capture.cursor, lambda: save(capture, 120, (), 130)):
        with pytest.raises(PermissionError, match="denied"):
            call()
    assert state(host.path) == before


@pytest.mark.parametrize("change", ["time", "clock"])
def test_the_permission_is_checked_again_before_the_commit(capture, host, monkeypatch, change):
    before = state(host.path)
    real = _task_capture._digest

    def slow(key, *parts):
        if parts[0] == "original":  # The transaction runs now.
            host.now = {"time": START + 90 * DAY, "clock": START}[change]
        return real(key, *parts)

    monkeypatch.setattr(_task_capture, "_digest", slow)
    with pytest.raises(PermissionError, match="denied|unavailable"):
        save(capture, 100, (note(),), 120)
    assert state(host.path) == before


def test_an_older_policy_or_clock_in_another_process_is_refused(capture, host):
    host.service.replace(host.policy(2))
    save(host.capture(version=2), 100, (note(),), 120)
    old_policy, old_clock = Host(host.path), Host(host.path)
    old_policy.now = host.now
    old_clock.service.replace(old_clock.policy(2))
    for own in (old_policy.capture(), old_clock.capture(version=2)):
        with pytest.raises(PermissionError, match="older than"):
            own.read()


@pytest.mark.parametrize("source_days,kept_days", [(90, 30), (10, 10)])
def test_references_end_after_30_days_or_with_the_permission(host, source_days, kept_days):
    host.service.replace(host.policy(2, ends={"source": source_days}))
    own = host.capture(version=2)
    own.enroll(100)
    save(own, 100, (note("native-1", observed_at=START, effective_at=START),), 120)
    host.now = START + kept_days * DAY - 1
    assert saved_ids(own) == ["native-1"]
    host.now += 1
    if source_days == kept_days:
        with pytest.raises(PermissionError, match="denied"):
            own.read()
        host.service.replace(host.policy(3))
        own = host.capture(version=3)
        assert own.enroll(120) == 120
    assert own.read() == ()
    assert b"native-1" not in file_bytes(host.path)
    assert save(own, 100, (note("native-1"),), 120) == 120  # Not imported twice.
    assert own.read() == ()


def renew(host, version, days):
    """A newer policy, with the source permission until *days* after the start."""
    host.service.replace(host.policy(version, ends={"source": days}))
    return host.capture(version=version)


def test_an_expired_permission_ends_the_enrollment(host):
    own = renew(host, 2, 10)
    own.enroll(100)
    save(own, 100, (note(**OLD),), 120)
    host.now = START + 11 * DAY
    gap = note("m-gap", 120, 130, observed_at=host.now, effective_at=host.now)
    host.now = START + 12 * DAY
    own = renew(host, 3, 90)
    for call in (own.read, own.cursor, lambda: save(own, 120, (gap,), 200)):
        with pytest.raises(PermissionError, match="not enrolled"):
            call()
    with pytest.raises(ValueError, match="before the saved cursor"):
        own.enroll(119)
    assert own.enroll(200) == 200
    with pytest.raises(ValueError):
        save(own, 120, (gap,), 200)
    with pytest.raises(ValueError, match="enrolled time"):
        save(own, 200, (replace(gap, start=200, end=210),), 210)
    assert own.read() == ()


def test_a_renewal_before_the_end_keeps_the_cursor(host):
    own = renew(host, 2, 10)
    own.enroll(100)
    save(own, 100, (note(**OLD),), 120)
    own = renew(host, 3, 90)
    assert own.enroll(500) == 120
    host.now = START + 10 * DAY
    assert (own.cursor(), own.read()) == (120, ())  # A stored reference is not extended.


# What a shorter end covers when ME on SOURCE sees it: the days on which references and
# enrollments end. The source ends for all its users. The membership ends only enrollments.
STREAMS = {
    "used": (SOURCE, ME),
    "generation": (replace(SOURCE, generation=2), ME),
    "session": (SOURCE, SECOND),
    "person": (SOURCE, OTHER),
    "source": (replace(SOURCE, source_id="source-2"), ME),
}
ENDS = {
    #             used     generation  session  person   source
    "source": dict(zip(STREAMS, [(5, 5), (5, 5), (5, 5), (5, 5), (30, 90)])),
    "membership": dict(zip(STREAMS, [(30, 5), (30, 5), (30, 90), (30, 90), (30, 5)])),
}


@pytest.mark.parametrize("restored", [3, 7])
@pytest.mark.parametrize("others", [(), tuple(STREAMS)[1:]], ids=["alone", "together"])
@pytest.mark.parametrize("first_use", ["enroll", "enroll new", "commit", "read", "cursor"])
@pytest.mark.parametrize("shorter", ENDS)
def test_a_shorter_end_covers_the_same_whatever_sees_it_first(
    host, shorter, first_use, others, restored
):
    project = Host(host.path, replace(TASK, project="project-2"))
    streams = {name: (host, *STREAMS[name]) for name in ("used", *others)}
    streams["project"] = (project, SOURCE, ME)
    ends = ENDS[shorter] | {"project": (30, 90)}
    for name, (side, source, actor) in streams.items():
        own = side.capture(source, actor)
        own.enroll(100)
        save(own, 100, (note(f"native-{name}", **OLD),), 120)

    host.now = START + DAY
    host.service.replace(host.policy(2, ends={"source" if shorter == "source" else ME: 5}))
    own = host.capture(version=2)
    new = host.capture(replace(SOURCE, conversation="new"), version=2)
    {
        "enroll": lambda: own.enroll(120),
        "enroll new": lambda: new.enroll(0),
        "commit": lambda: save(own, 120, (), 125),
        "read": own.read,
        "cursor": own.cursor,
    }[first_use]()
    saved = dict(rows(host.path, "SELECT native_id,expires_at FROM task_capture_events"))
    days = {name: (saved[f"native-{name}"] - START) // DAY for name in streams}
    assert days == {name: ends[name][0] for name in streams}

    host.now = project.now = START + restored * DAY
    host.service.replace(host.policy(3))
    captures = {
        name: side.capture(source, actor, version=3 if side is host else 1)
        for name, (side, source, actor) in streams.items()
    }
    cursors = {name: 120 for name in streams} | {"used": 125 if first_use == "commit" else 120}
    if restored == 3:  # Before the end: enroll adopts the longer permission, not for references.
        for name, own in captures.items():
            assert own.enroll(500) == cursors[name]
        host.now = project.now = START + 7 * DAY
    captures["project"].cursor()  # Another project clears what has ended.
    content = file_bytes(host.path)
    time = START + 6 * DAY
    gap = note("m-gap", 125, 130, observed_at=time, effective_at=time)
    for name, own in captures.items():
        reference_end, enrollment_end = ends[name]
        kept = [f"native-{name}"] if reference_end == 30 else []
        assert (f"native-{name}".encode() in content) is bool(kept)
        if restored == 7 and enrollment_end == 5:
            for call in (own.read, own.cursor, lambda: save(own, cursors[name], (gap,), 130)):
                with pytest.raises(PermissionError, match="not enrolled"):
                    call()
            assert own.enroll(130) == 130
            with pytest.raises(ValueError, match="Conflicting"):
                save(own, cursors[name], (gap,), 130)
            assert saved_ids(own) == kept
        else:
            assert save(own, cursors[name], (gap,), 130) == 130
            assert saved_ids(own) == [*kept, "m-gap"]


OLDER = {
    "same": (SOURCE, ME),
    "generation": (replace(SOURCE, generation=3), ME),
    "source": (replace(SOURCE, source_id="source-2"), ME),
    "session": (SOURCE, SECOND),
    "person": (SOURCE, OTHER),
}


@pytest.mark.parametrize("task", [TASK, replace(TASK, task_id="task-2")])
@pytest.mark.parametrize("name", OLDER)
def test_an_older_policy_or_clock_is_refused_in_the_whole_work_item(host, task, name):
    source, actor = OLDER[name]
    host.capture(source, actor).enroll(100)
    host.now += 5
    newer = Host(host.path, task)  # A new task ID continues the version of its work item.
    newer.now = host.now
    newer.service.replace(newer.policy(2))
    newer.capture(replace(SOURCE, generation=2), version=2).enroll(0)
    old_clock = Host(host.path)
    old_clock.service.replace(old_clock.policy(2))
    for own in (host.capture(source, actor), old_clock.capture(source, actor, version=2)):
        for call in (own.cursor, lambda: own.enroll(100)):
            with pytest.raises(PermissionError, match="older than"):
                call()
    first = host.capture(replace(source, conversation="not-yet-enrolled"), actor)
    with pytest.raises(PermissionError, match="older than"):
        first.enroll(100)
    assert Host(host.path, replace(TASK, project="project-2")).capture().enroll(100) == 100


def test_a_shorter_end_under_a_new_task_id_is_kept(host):
    own = host.capture()
    own.enroll(100)
    save(own, 100, (note(**OLD),), 120)
    newer = Host(host.path, replace(TASK, task_id="task-2"))
    newer.service.replace(newer.policy(2, ends={"source": 5}))
    newer.capture(version=2).enroll(100)
    host.service.replace(host.policy(3))
    assert [item.expires_at for item in host.capture(version=3).read()] == [START + 5 * DAY]


def test_only_a_complete_removal_clears_the_policy_version_and_clock(host):
    own = host.capture()
    own.enroll(100)
    newer = Host(host.path)
    newer.now = START + DAY
    renew(newer, 2, 5).cursor()
    Host(host.path, replace(TASK, project="project-2")).capture().enroll(100)
    before = rows(host.path, "SELECT * FROM task_capture_work_items ORDER BY 1")
    assert remove(host.path, own.stream)
    assert rows(host.path, "SELECT * FROM task_capture_work_items ORDER BY 1") == before
    older = Host(host.path)
    older.now = START + DAY
    for side in (older, host):  # An older policy, and also an older clock.
        with pytest.raises(PermissionError, match="older than"):
            side.capture().enroll(200)
    assert remove(host.path)
    assert rows(host.path, "SELECT * FROM task_capture_work_items") == []
    assert host.capture().enroll(200) == 200


def test_a_replaced_database_is_refused(capture, host):
    host.path.unlink()
    TaskMailbox.provision(host.path)
    Host(host.path).capture().enroll(100)
    with pytest.raises(sqlite3.OperationalError, match="identity"):
        capture.cursor()


def expire_at_the_last_check(host, monkeypatch, moment):
    """Move the clock to *moment* when the transaction makes its last check."""
    real, calls = TaskService._access_time, []

    def slow(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 3:  # Before the lock, after it, and before the commit.
            host.now = moment
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TaskService, "_access_time", slow)
    return calls


def test_the_last_check_also_applies_the_retention_limit(host, monkeypatch):
    own = host.capture()
    own.enroll(100)
    batch = tuple(note(f"native-{n:03}", 100 + n, 101 + n, **OLD) for n in range(60))
    save(own, 100, batch, 160)
    host.now = START + DAY
    now = {"observed_at": host.now, "effective_at": host.now}
    save(own, 160, (note("m-later", 160, 170, **now),), 170)
    limit = START + 30 * DAY
    host.now = limit - 1
    expire_at_the_last_check(host, monkeypatch, limit)
    assert saved_ids(own) == ["m-later"]
    assert rows(host.path, "SELECT checked_at FROM task_capture_work_items") == [(limit,)]
    assert b"native-" not in file_bytes(host.path)


def test_an_enrollment_that_ends_at_the_last_check_saves_nothing(host, monkeypatch):
    own = renew(host, 2, 10)
    own.enroll(100)
    own = renew(host, 3, 90)
    before = state(host.path)
    host.now = START + 10 * DAY - 1
    expire_at_the_last_check(host, monkeypatch, START + 10 * DAY)
    with pytest.raises(PermissionError, match="not enrolled"):
        save(own, 100, (note(**OLD),), 120)
    assert state(host.path) == before


def test_a_blocked_cleanup_is_visible_and_tried_again(host):
    own = host.capture()
    own.enroll(100)
    save(own, 100, (note("native-1", **OLD),), 120)
    with closing(sqlite3.connect(host.path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM task_capture_events").fetchall()
        host.now = START + 30 * DAY
        own.cursor()
        blocked = getattr(own, "cleaned", None)
        reader.execute("COMMIT")  # The connection stays open, so closing cleans nothing.
        assert b"native-1" in file_bytes(host.path)
        host.capture().cursor()
        assert b"native-1" not in file_bytes(host.path)
    assert blocked is False
    own.cursor()
    assert own.cleaned is True


# Removal and key


def test_removal_keeps_only_keyed_ids_and_the_cursor(capture, host):
    batch = (note("native-1", issuer="issuer-1", request_id="request-1"),)
    save(capture, 100, batch, 120)
    second = host.capture(replace(SOURCE, conversation="kept"))
    second.enroll(0)
    save(second, 0, (note("native-2", 0, 9, **NEW),), 10)
    host.service.replace(host.policy(2, actors=(OTHER,)))  # No permission is needed.
    assert remove(host.path, stream_id(KEY, TASK, ME, SOURCE))

    streams, events, work_items = state(host.path)
    (stream,) = [row for row in streams if row[0] == capture.stream]
    assert stream[4:] == (120, None, None)
    assert [row[1:] for row in work_items] == [(START + 5, "1")]
    (event,) = [row for row in events if row[0] == capture.stream]
    assert len(event[1]) == 64 and set(event[2:]) == {None}
    content = file_bytes(host.path)
    assert b"native-2" in content
    for text in ("native-1", "issuer-1", "request-1"):
        assert text.encode() not in content
        assert digest(text).encode() not in content  # Not a plain hash, which can be guessed.

    host.service.replace(host.policy(3))
    own = host.capture(version=3)
    for call in (own.read, lambda: save(own, 100, batch, 120)):
        with pytest.raises(PermissionError, match="not enrolled"):
            call()
    with pytest.raises(ValueError, match="before the saved cursor"):
        own.enroll(119)
    assert own.enroll(120) == 120
    assert save(own, 100, batch, 120) == 120
    with pytest.raises(ValueError, match="Conflicting"):
        save(own, 120, (replace(batch[0], start=120, end=130),), 130)
    assert own.read() == ()


def test_removal_overwrites_the_free_space_of_many_records(capture, host):
    batch = tuple(note(f"native-{n:03}", 100 + n, 101 + n) for n in range(256))
    save(capture, 100, batch, 400)
    assert len(capture.read()) == 50
    assert remove(host.path)
    assert b"native-" not in file_bytes(host.path)
    with pytest.raises(ValueError, match="batch"):
        save(capture, 400, batch * 2, 900)


def test_removal_reports_a_reader_that_still_holds_old_pages(capture, host):
    save(capture, 100, (note("native-1"),), 120)
    with closing(sqlite3.connect(host.path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM task_capture_events").fetchall()
        assert remove(host.path) is False
    assert remove(host.path) is True
    assert b"native-1" not in file_bytes(host.path)


def test_a_lost_key_stops_recording_but_not_removal(capture, host):
    save(capture, 100, (note("native-1"),), 120)
    before = state(host.path)
    other = host.capture(key=b"x" * 32)
    for call in (other.read, other.cursor, lambda: other.enroll(0)):
        with pytest.raises(CaptureKeyError):
            call()
    assert state(host.path) == before
    assert remove(host.path)
    assert b"native-1" not in file_bytes(host.path)
    for key in ("k" * 32, b"short"):
        with pytest.raises(ValueError, match="32-byte"):
            host.capture(key=key)


def test_a_cleanup_without_a_file_is_not_an_error(tmp_path):
    assert _task_capture._truncate(tmp_path / "gone.db") is False


def test_the_saved_ids_depend_on_the_key(tmp_path):
    saved = []
    for key in (KEY, b"x" * 32):
        path = tmp_path / f"{len(saved)}.db"
        TaskMailbox.provision(path)
        own = Host(path).capture(key=key)
        own.enroll(100)
        save(own, 100, (note(observed_at=START, effective_at=START),), 120)
        columns = "stream,event,fingerprint"
        (row,) = rows(path, f"SELECT {columns} FROM task_capture_events")
        (check,) = rows(path, "SELECT key_check FROM task_capture_streams")
        saved.append({*row, *check})
    assert len(saved[0] | saved[1]) == 8


def test_the_capture_right_is_a_right_of_its_own():
    assert _task_access.Right("capture") is Right.CAPTURE
