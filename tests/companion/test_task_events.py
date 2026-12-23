# SPDX-License-Identifier: Apache-2.0
"""The local inbox and device cursors are independent projections of accepted events."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from tokenpak.companion._task_access import (
    Actor,
    Assignment,
    Policy,
    Resource,
    Right,
    Task,
    TaskService,
)
from tokenpak.companion._task_events import Draft, TaskMailbox

TASK = Task("org", "workspace", "project", "repository", "work-item", "task")
A = Actor("first", "one", "session-1", "reviewer")
B = Actor("second", "two", "session-2", "builder")
C = Actor("other", "one", "session-3", "observer")
RIGHTS = frozenset({Right.SEND, Right.READ})
FIRST = Draft(TASK, A, 1, B, "retry-1", "local marker", kind="finding", revision="abc123")
REPLY = Draft(
    TASK,
    B,
    1,
    A,
    "reply-1",
    "proposed fix",
    kind="update",
    parent_id=FIRST.event_id,
    thread_id=FIRST.event_id,
)


def policy(task=TASK, version=1, actors=(A, B, C), rights=RIGHTS):
    grants = frozenset((actor, right) for actor in actors for right in rights)
    return Policy(
        task,
        version,
        "owner",
        RIGHTS,
        RIGHTS,
        tuple(Assignment(actor, 200, rights) for actor in actors),
        (Resource(task, task.task_id, "owner", 300, grants),),
    )


def authority(task=TASK):
    return TaskService(policy(task), audit=lambda _: None, clock=lambda: 100)


def mailbox(path, actor=A, *, service=None, task=TASK, version=1):
    return TaskMailbox(
        path,
        service or authority(task),
        task,
        actor,
        version,
        current_session=lambda: actor.session,
    )


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "messages.db"


def ids(messages):
    return tuple(m.event_id for m in messages)


def test_concurrent_first_use_retries_and_order(path):
    # Independent connections force SQLite itself to serialize the writes.
    ready = Barrier(8, timeout=12)

    def send(draft):
        box = mailbox(path)
        ready.wait()
        return box.send(draft)

    others = [replace(FIRST, retry_id=f"next-{i}") for i in range(4)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        sent = list(pool.map(send, [FIRST] * 4 + others))
    assert sent[:4] == [FIRST.event_id] * 4
    inbox = mailbox(path, B).inbox()
    assert len(inbox) == 5 and set(ids(inbox)) == set(sent)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        rows = db.execute("SELECT seq,event_id FROM task_events ORDER BY seq").fetchall()
    assert rows == list(enumerate(ids(inbox), 1))


@pytest.mark.parametrize(
    "changes",
    [
        {"body": "different"},
        {"revision": None},
        {"recipient": C},
        {"kind": "question"},
        {"parent_id": "0" * 64, "thread_id": "1" * 64},
    ],
)
def test_conflicting_retry_rolls_back(path, changes):
    sender = mailbox(path)
    sender.send(FIRST)
    with pytest.raises(ValueError, match="Conflicting retry"):
        sender.send(replace(FIRST, **changes))
    assert mailbox(path, B).inbox()[0].body == FIRST.body
    assert not mailbox(path, C).inbox()
    assert sender.send(FIRST) == FIRST.event_id


def test_retry_id_is_scoped_to_sender(path):
    first = mailbox(path).send(FIRST)
    other = mailbox(path, C).send(replace(FIRST, sender=C))
    assert first != other
    assert ids(mailbox(path, B).inbox()) == (first, other)


@pytest.mark.parametrize("field", tuple(TASK.__dataclass_fields__))
def test_scope_partitions_events_and_cursors_even_for_same_names(path, field):
    other = replace(TASK, **{field: "other"})
    first = mailbox(path).send(FIRST)
    mailbox(path, B).confirm_sync("device", (first,))
    second = mailbox(path, task=other).send(replace(FIRST, task=other))
    assert first != second
    box = mailbox(path, B, task=other)
    assert ids(box.sync("device")) == (second,)
    assert not box.thread(first)
    with pytest.raises(PermissionError):
        box.ack(first)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT seq FROM task_events").fetchall() == [(1,), (1,)]


def test_out_of_order_replies_appear_after_parent_even_past_an_advanced_cursor(path):
    sender = mailbox(path)
    reader = mailbox(path, B)
    follow = replace(FIRST, retry_id="follow", parent_id=REPLY.event_id, thread_id=FIRST.event_id)
    sender.send(follow)
    reader.send(REPLY)
    assert not reader.inbox() and not sender.thread(FIRST.event_id)
    with pytest.raises(PermissionError):
        sender.ack(REPLY.event_id)
    unrelated = replace(FIRST, retry_id="unrelated")
    reader.confirm_sync("desktop", (sender.send(unrelated),))
    sender.send(FIRST)
    assert ids(reader.sync("desktop")) == (FIRST.event_id, follow.event_id)
    assert ids(sender.sync("desktop")) == (REPLY.event_id,)
    thread = reader.thread(FIRST.event_id)
    assert ids(thread) == (FIRST.event_id, REPLY.event_id, follow.event_id)
    assert [x.parent_id for x in thread] == [None, FIRST.event_id, REPLY.event_id]
    assert [x.answered for x in thread] == [True, True, False]
    assert all(x.thread_id == FIRST.event_id for x in thread)
    assert ids(sender.thread(FIRST.event_id, limit=1, after=FIRST.event_id)) == (REPLY.event_id,)
    assert reader.send(REPLY) == REPLY.event_id


@pytest.mark.parametrize("first", [True, False])
def test_foreign_links_do_not_join_or_disclose_a_private_thread(path, first):
    sender, reader, other = mailbox(path), mailbox(path, B), mailbox(path, C)
    if first:
        sender.send(FIRST)
    other.send(replace(REPLY, sender=C))
    reader.send(replace(REPLY, recipient=C))
    reader.send(replace(REPLY, retry_id="bad", thread_id="0" * 64))
    if not first:
        sender.send(FIRST)
    assert not sender.inbox() and not other.inbox()
    assert not other.thread(FIRST.event_id)
    (original,) = reader.thread(FIRST.event_id)
    assert not original.answered
    with pytest.raises(PermissionError):
        other.ack(FIRST.event_id)


def test_read_state_is_independent_of_sync_and_later_ack(path):
    sender, reader = mailbox(path), mailbox(path, B)
    one, two, three = [sender.send(replace(FIRST, retry_id=f"m-{i}")) for i in range(3)]
    reader.ack(two)
    reader.ack(two)
    assert ids(reader.inbox(unread_only=True)) == (one, three)
    assert ids(reader.inbox(limit=1, after=one)) == (two,)
    assert ids(reader.sync("phone", limit=2)) == (one, two)
    with pytest.raises(ValueError, match="incomplete"):
        reader.confirm_sync("phone", (two,))
    reader.confirm_sync("phone", (one, two))
    restarted = mailbox(path, B)
    restarted.confirm_sync("phone", (one, two))
    assert ids(restarted.sync("phone")) == (three,)
    assert ids(restarted.sync("laptop")) == (one, two, three)
    assert ids(restarted.inbox(unread_only=True)) == (one, three)
    assert [x.acknowledged for x in restarted.inbox()] == [False, True, False]
    # Expired or unavailable event references give the same authorized snapshot.
    assert ids(restarted.inbox(after="0" * 64)) == (one, two, three)
    with pytest.raises(PermissionError):
        sender.ack(one)


def _crash_after_receipt(path):
    box = mailbox(path, B)
    assert ids(box.sync("laptop")) == (FIRST.event_id,)
    box.ack(FIRST.event_id)
    os._exit(17)


def test_abrupt_exit_restart_compaction_and_recovery(path):
    mailbox(path).send(FIRST)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy,sys,pathlib; runpy.run_path(sys.argv[1])['_crash_after_receipt'](pathlib.Path(sys.argv[2]))",
            str(Path(__file__).resolve()),
            str(path),
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        timeout=20,
    )
    assert child.returncode == 17, child.stderr
    with closing(sqlite3.connect(path)) as db:
        db.execute("VACUUM")
    reader = mailbox(path, B)
    assert not reader.inbox(unread_only=True)
    (item,) = reader.inbox()
    assert item.kind == "finding" and item.acknowledged and not item.answered
    assert reader.sync("laptop") == reader.inbox()
    reader.send(REPLY)
    assert reader.inbox()[0].answered and reader.inbox()[0].kind == "finding"
    assert FIRST.body not in repr(item)


def test_storage_failure_does_not_acknowledge_or_consume_retry(path):
    box = mailbox(path)
    with pytest.raises(sqlite3.OperationalError):
        mailbox(path / "missing" / "tasks.db").send(FIRST)
    assert not path.exists()
    assert not box.inbox()
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER fail_link BEFORE UPDATE OF linked_at ON task_events
                      BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        with pytest.raises(sqlite3.Error):
            box.send(FIRST)
        assert db.execute("SELECT count(*) FROM task_events").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_link")
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            box.send(FIRST)
        db.rollback()
    assert box.send(FIRST) == FIRST.event_id
    assert ids(mailbox(path, B).inbox()) == (FIRST.event_id,)


def test_expiry_reassignment_and_offline_retries_recheck_rights(path):
    clock = [100]
    audit = []
    service = TaskService(policy(), audit=audit.append, clock=lambda: clock[0])
    sender = mailbox(path, service=service)
    reader = mailbox(path, B, service=service)
    sender.send(FIRST)
    service.replace(policy(version=2, actors=(A, C)))
    for action in (
        lambda: sender.send(FIRST),
        reader.inbox,
        lambda: reader.sync("phone"),
        lambda: reader.thread(FIRST.event_id),
        lambda: reader.ack(FIRST.event_id),
        lambda: reader.confirm_sync("phone", (FIRST.event_id,)),
    ):
        with pytest.raises(PermissionError):
            action()
    fresh = mailbox(path, service=service, version=2)
    with pytest.raises(PermissionError):
        fresh.send(FIRST)
    with pytest.raises(PermissionError):
        fresh.send(replace(FIRST, version=2))
    service.replace(policy(version=3))
    assert (
        mailbox(path, service=service, version=3).send(replace(FIRST, version=3)) == FIRST.event_id
    )
    with pytest.raises(PermissionError):
        reader.inbox()
    new = mailbox(path, B, service=service, version=3)
    assert ids(new.inbox()) == (FIRST.event_id,)
    clock[0] = 200
    with pytest.raises(PermissionError):
        new.inbox()
    assert FIRST.body not in repr(audit)
    assert {a.allowed for a in audit} == {True, False}


def test_rollback_after_expiry_blocks_mailbox_work_before_opening_store(path):
    clock, audit = [100], []
    service = TaskService(policy(), audit=audit.append, clock=lambda: clock[0])
    sender = mailbox(path, A, service=service)
    reader = mailbox(path, B, service=service)
    clock[0] = 200
    with pytest.raises(PermissionError):
        reader.inbox()
    audit.clear()
    clock[0] = 150
    for action in (
        lambda: sender.send(FIRST),
        reader.inbox,
        lambda: reader.ack(FIRST.event_id),
        lambda: reader.sync("desktop"),
        lambda: reader.confirm_sync("desktop", (FIRST.event_id,)),
    ):
        with pytest.raises(PermissionError):
            action()
    assert not path.exists()
    assert [event.action for event in audit] == ["send", "read", "read", "read", "read"]
    assert all(event.time is None and not event.allowed for event in audit)
    assert FIRST.body not in repr(audit)


def test_wrong_identity_session_and_send_denial_open_no_store(path):
    marker = [A.session]
    service = authority()
    box = TaskMailbox(path, service, TASK, A, 1, current_session=lambda: marker[0])
    for invalid in (
        replace(FIRST, sender=C),
        replace(FIRST, task=replace(TASK, project="other")),
        replace(FIRST, version=10**400),
        None,
    ):
        with pytest.raises(PermissionError):
            box.send(invalid)
    marker.clear()
    marker.append("other")
    with pytest.raises(PermissionError):
        box.send(FIRST)
    service.replace(policy(version=2, rights=frozenset({Right.READ})))
    with pytest.raises(PermissionError):
        mailbox(path, service=service, version=2).send(replace(FIRST, version=2))
    assert not path.exists()


def test_new_assignee_cannot_inherit_direct_items_or_messages_from_a_replaced_session(path):
    service = authority()
    mailbox(path, service=service).send(FIRST)
    replacement = replace(B, session="new-session")
    service.replace(policy(version=2, actors=(A, replacement)))
    assigned = mailbox(path, replacement, version=2, service=service)
    assert not assigned.inbox()
    assert not assigned.sync("laptop")
    assert not assigned.thread(FIRST.event_id)
    with pytest.raises(PermissionError):
        assigned.ack(FIRST.event_id)


def test_no_delivery_if_task_or_recipient_is_no_longer_readable(path):
    active = policy()
    root = active.resources[0]
    restricted = replace(root, grants=root.grants - {(B, Right.READ)})
    service = TaskService(
        replace(active, resources=(restricted,)), audit=lambda _: None, clock=lambda: 100
    )
    with pytest.raises(PermissionError):
        mailbox(path, A, service=service).send(FIRST)
    with pytest.raises(PermissionError):
        mailbox(path, B, service=service).send(REPLY)
    assert not path.exists()


def test_private_store_and_symlink_preservation(path, tmp_path):
    mailbox(path).send(FIRST)
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    alias = tmp_path / "alias.db"
    try:
        alias.symlink_to(path)
    except OSError:
        pytest.skip("Symlinks are unavailable in this test environment")
    mailbox(alias, B).ack(FIRST.event_id)
    assert alias.is_symlink() and mailbox(path, B).inbox()[0].acknowledged


def test_invalid_local_path_and_denied_create_do_not_make_a_store(path, monkeypatch):
    with pytest.raises(ValueError):
        mailbox(Path("relative.db"))

    def refuse(*_args):
        raise PermissionError("read only")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", refuse)
        with pytest.raises(sqlite3.OperationalError):
            mailbox(path).send(FIRST)
    assert not path.exists()


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        object(),
        True,
        0,
        -1,
        2.5,
        float("nan"),
        float("inf"),
        10**400,
        "unknown value",
        "\ud800",
        "",
    ],
)
def test_invalid_values_fail_before_storage(path, bad):
    box = mailbox(path)
    for key in ("body", "retry_id", "kind", "revision", "thread_id", "parent_id"):
        if bad is None and key in ("revision", "thread_id", "parent_id"):
            continue
        if key == "body" and bad == "unknown value":
            continue
        with pytest.raises(ValueError):
            replace(FIRST, **{key: bad})
    with pytest.raises(ValueError):
        box.sync(bad)
    with pytest.raises(ValueError):
        box.ack(bad)
    with pytest.raises(ValueError):
        box.inbox(limit=bad)
    assert not path.exists()


def test_bounds_and_ambiguous_links(path):
    box = mailbox(path)
    for changes in (
        {"body": "x" * 8193},
        {"body": " \n "},
        {"body": "nul\0"},
        {"recipient": A},
        {"kind": "resolved"},
        {"kind": "hold"},
        {"parent_id": FIRST.event_id},
        {"parent_id": FIRST.event_id, "thread_id": FIRST.event_id},
    ):
        with pytest.raises(ValueError):
            replace(FIRST, **changes)
    with pytest.raises(ValueError):
        box.inbox(limit=51)
    with pytest.raises(ValueError):
        box.inbox(unread_only=1)
    for batch in ((), [FIRST.event_id], (FIRST.event_id,) * 51):
        with pytest.raises(ValueError):
            box.confirm_sync("desktop", batch)
    assert not path.exists()
