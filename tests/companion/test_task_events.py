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
    v3_sender = mailbox(path, service=service, version=3)
    # Cross-version reuse of a committed retry ID must conflict rather than returning a v1 event.
    with pytest.raises(ValueError, match="Conflicting retry"):
        v3_sender.send(replace(FIRST, version=3))
    v3_draft = replace(FIRST, retry_id="retry-v3", version=3)
    assert v3_sender.send(v3_draft) == v3_draft.event_id
    assert v3_sender.send(v3_draft) == v3_draft.event_id
    with pytest.raises(PermissionError):
        reader.inbox()
    new = mailbox(path, B, service=service, version=3)
    assert ids(new.inbox()) == (FIRST.event_id, v3_draft.event_id)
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


def test_cross_version_retry_conflict_rejected_while_same_version_stays_idempotent(path):
    """Same-version retries stay idempotent; cross-version reuse of a committed retry ID conflicts."""
    service = authority()
    v1_sender = mailbox(path, A, service=service, version=1)
    assert v1_sender.send(FIRST) == FIRST.event_id
    # Same version, identical draft -> idempotent.
    assert v1_sender.send(FIRST) == FIRST.event_id

    service.replace(policy(version=2))
    v2_sender = mailbox(path, A, service=service, version=2)
    with pytest.raises(ValueError, match="Conflicting retry"):
        v2_sender.send(replace(FIRST, version=2))
    # Original v1 row remains intact; v2 evidence_target cannot match the v1 event.
    v2_reader = mailbox(path, B, service=service, version=2)
    with pytest.raises(PermissionError):
        v2_reader.evidence_target(FIRST.event_id)


def test_established_mailbox_disappearance_and_swap_fail_without_recreating_db(path):
    """Once provisioned or established, a missing or replaced DB errors instead of becoming empty."""
    from tokenpak.companion._task_events import MailboxUnavailableError

    # 1. Explicit provisioning returns a stable store_id; re-provisioning fails.
    store_id = TaskMailbox.provision(path)
    assert len(store_id) == 64
    with pytest.raises(FileExistsError):
        TaskMailbox.provision(path)

    service = authority()
    sender = TaskMailbox(
        path, service, TASK, A, 1, current_session=lambda: A.session, store_id=store_id
    )
    reader = TaskMailbox(
        path, service, TASK, B, 1, current_session=lambda: B.session, store_id=store_id
    )
    assert sender.store_id == store_id == reader.store_id
    sender.send(FIRST)
    assert ids(reader.inbox()) == (FIRST.event_id,)

    # 2. Delete the established DB: reads, hints, syncs, and sends MUST raise and NOT recreate the file.
    for suffix in ("", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        if target.exists():
            target.unlink()
    assert not path.exists()
    for op in (
        reader.inbox,
        lambda: reader.sync("laptop"),
        reader.unread_hint,
        lambda: sender.send(replace(FIRST, retry_id="after-loss")),
    ):
        with pytest.raises(MailboxUnavailableError):
            op()
    assert not path.exists()

    # 3. Reopening with persisted store_id or create_if_missing=False across restart also fails closed.
    restarted = TaskMailbox(
        path, service, TASK, B, 1, current_session=lambda: B.session, store_id=store_id
    )
    with pytest.raises(MailboxUnavailableError):
        restarted.inbox()
    assert not path.exists()

    no_create = TaskMailbox(
        path, service, TASK, B, 1, current_session=lambda: B.session, create_if_missing=False
    )
    with pytest.raises(MailboxUnavailableError):
        no_create.inbox()
    assert not path.exists()

    # 4. Replacing the missing DB with a brand-new empty DB fails store-identity verification!
    replacement_id = TaskMailbox.provision(path)
    assert replacement_id != store_id
    with pytest.raises(MailboxUnavailableError):
        restarted.inbox()
    with pytest.raises(MailboxUnavailableError):
        reader.sync("laptop")


def test_confirm_sync_validates_full_contiguous_page_on_idempotent_retry(path):
    """Idempotent confirm_sync must reject bogus prefixes even when the final event ID matches."""
    sender, reader = mailbox(path), mailbox(path, B)
    one, two, three = [sender.send(replace(FIRST, retry_id=f"c-{i}")) for i in range(3)]
    reader.confirm_sync("phone", (one, two))
    # Exact contiguous page retry succeeds.
    reader.confirm_sync("phone", (one, two))
    # Forged / non-contiguous prefixes ending at `two` MUST be rejected.
    for bogus in (("0" * 64, two), (two, two), (three, two), (one, three, two)):
        with pytest.raises(ValueError, match="incomplete"):
            reader.confirm_sync("phone", bogus)
    assert ids(reader.sync("phone")) == (three,)


def test_unread_hint_does_not_advance_suppression_state_on_transaction_failure(path, monkeypatch):
    """A failed transaction inside unread_hint must not suppress the next successful hint."""
    from tokenpak.companion import _task_events

    sender, reader = mailbox(path), mailbox(path, B)
    event = sender.send(FIRST)
    real_tx = _task_events._transaction

    from contextlib import contextmanager

    @contextmanager
    def fail_on_commit(db_path, **kwargs):
        with real_tx(db_path, **kwargs) as db:
            yield db
            raise sqlite3.OperationalError("simulated hint read failure")

    with monkeypatch.context() as patch:
        patch.setattr(_task_events, "_transaction", fail_on_commit)
        with pytest.raises(sqlite3.OperationalError, match="simulated hint read failure"):
            reader.unread_hint()

    # Subsequent healthy unread_hint MUST still emit the event (not suppressed!).
    assert reader.unread_hint() == {"event_ids": [event], "unread_at_least": 1}
    assert reader.unread_hint() is None


def test_provision_concurrent_and_init_failure_never_unlinks_established_mailbox(
    tmp_path, monkeypatch
):
    """Concurrent provision() calls serialize atomically, and failed provisioning never deletes path."""
    from tokenpak.companion import _task_events

    # 1. 8 concurrent provision() calls: exactly 1 succeeds, 7 raise FileExistsError, DB intact.
    conc_path = tmp_path / "concurrent.db"
    ready = Barrier(8, timeout=12)

    def try_provision(_i):
        ready.wait()
        try:
            return ("ok", TaskMailbox.provision(conc_path))
        except FileExistsError:
            return ("exists", None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(try_provision, range(8)))
    winners = [sid for status, sid in outcomes if status == "ok"]
    assert len(winners) == 1 and len(winners[0]) == 64
    assert sum(1 for status, _ in outcomes if status == "exists") == 7
    assert not list(tmp_path.glob("*.provision.tmp*"))
    service = authority()
    box = TaskMailbox(
        conc_path, service, TASK, A, 1, current_session=lambda: A.session, store_id=winners[0]
    )
    assert box.send(FIRST) == FIRST.event_id

    # 2. If another connection initializes `path` while provision() fails during init, `path` survives!
    race_path = tmp_path / "adopted.db"
    other_sender = mailbox(race_path, A, service=service)
    real_connect = _task_events._sqlite.connect
    failed_once = [False]

    def race_connect(db_path, *args, **kwargs):
        if ".provision.tmp" in str(db_path) and not failed_once[0]:
            failed_once[0] = True
            # Concurrent connection creates and writes to `race_path` while provision() is staging.
            other_sender.send(FIRST)
            raise sqlite3.OperationalError("simulated staging failure")
        return real_connect(db_path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_task_events._sqlite, "connect", race_connect)
        with pytest.raises(sqlite3.OperationalError, match="simulated staging failure"):
            TaskMailbox.provision(race_path)

    assert failed_once[0] is True
    assert race_path.is_file()
    assert ids(mailbox(race_path, B, service=service).inbox()) == (FIRST.event_id,)
    assert not list(tmp_path.glob("*.provision.tmp*"))


def test_swapped_non_sqlite_garbage_file_raises_mailbox_unavailable_error(path):
    """Replacing an established mailbox with non-SQLite bytes raises MailboxUnavailableError."""
    from tokenpak.companion._task_events import MailboxUnavailableError

    store_id = TaskMailbox.provision(path)
    service = authority()
    reader = TaskMailbox(
        path, service, TASK, B, 1, current_session=lambda: B.session, store_id=store_id
    )
    sender = TaskMailbox(
        path, service, TASK, A, 1, current_session=lambda: A.session, store_id=store_id
    )
    sender.send(FIRST)

    for suffix in ("", "-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.exists():
            side.unlink()
    path.write_bytes(b"corrupted non-sqlite garbage bytes!")

    for op in (
        reader.inbox,
        lambda: reader.sync("laptop"),
        reader.unread_hint,
        lambda: sender.send(replace(FIRST, retry_id="after-corrupt")),
    ):
        with pytest.raises(MailboxUnavailableError):
            op()


def test_sqlite_error_classification_primary_codes_and_post_metadata_corruption(path):
    """Primary SQLite codes drive lock vs corruption classification, including after metadata verification."""
    from tokenpak.companion import _task_events
    from tokenpak.companion._task_events import MailboxUnavailableError, _transaction

    # 1. Extended busy/locked primary codes (5, 6) are busy/locked; definitive non-lock codes are not
    #    even if the error string contains the word "locked".
    for code in (5, 6, 261, 262, 517):
        err = sqlite3.OperationalError("generic sqlite status")
        err.sqlite_errorcode = code
        assert _task_events._is_busy_or_locked(err) is True

    non_lock_with_text = sqlite3.OperationalError("custom message mentioning locked table")
    non_lock_with_text.sqlite_errorcode = 1  # SQLITE_ERROR (non-lock!)
    assert _task_events._is_busy_or_locked(non_lock_with_text) is False

    corrupt_with_text = sqlite3.DatabaseError("locked page corrupted")
    corrupt_with_text.sqlite_errorcode = 779  # SQLITE_CORRUPT_INDEX (primary 11)
    assert _task_events._is_busy_or_locked(corrupt_with_text) is False

    # 2. Corruption discovered AFTER successful metadata verification (inside yield db) maps to
    #    MailboxUnavailableError for both SQLITE_CORRUPT (11 / 779) and SQLITE_NOTADB (26).
    store_id = TaskMailbox.provision(path)
    for code, msg in (
        (11, "database disk image is malformed"),
        (779, "database disk image is malformed"),
        (26, "file is not a database"),
    ):
        with pytest.raises(MailboxUnavailableError):
            with _transaction(path, create=False, expected_store_id=store_id):
                err = sqlite3.DatabaseError(msg)
                err.sqlite_errorcode = code
                raise err

    # 3. Caller IntegrityError (primary 19) and unrelated OperationalError remain unchanged!
    with pytest.raises(sqlite3.IntegrityError):
        with _transaction(path, create=False, expected_store_id=store_id):
            err = sqlite3.IntegrityError("UNIQUE constraint failed")
            err.sqlite_errorcode = 2067  # SQLITE_CONSTRAINT_UNIQUE
            raise err

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error") as op_err:
        with _transaction(path, create=False, expected_store_id=store_id):
            err = sqlite3.OperationalError("disk I/O error")
            err.sqlite_errorcode = 10  # SQLITE_IOERR
            raise err
    assert not isinstance(op_err.value, MailboxUnavailableError)


def test_provision_link_collision_preserves_existing_destination_bytes(tmp_path, monkeypatch):
    """Deterministically hit the os.link FileExistsError branch and prove destination bytes stay intact."""
    target = tmp_path / "already-there.db"
    sentinel = b"pre-existing-mailbox-bytes-must-survive"
    target.write_bytes(sentinel)

    real_lexists = os.path.lexists
    bypassed = [False]

    def fake_lexists(p):
        if Path(p) == target and not bypassed[0]:
            bypassed[0] = True
            return False
        return real_lexists(p)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "lexists", fake_lexists)
        with pytest.raises(FileExistsError):
            TaskMailbox.provision(target)

    assert bypassed[0] is True
    assert target.read_bytes() == sentinel
    assert not list(tmp_path.glob("*.provision.tmp*"))
