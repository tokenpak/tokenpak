# SPDX-License-Identifier: Apache-2.0
"""A transfer settles its hold, so the held prompt goes; a failed one keeps the hold usable."""

import gzip
import json
import sqlite3
from contextlib import closing

import pytest

from tokenpak.proxy import server
from tokenpak.proxy._handoff_transfer import (
    cancel_held_transfer,
    confirm_held_transfer,
    preview_held_transfer,
    retrieve_committed_transfer,
)
from tokenpak.proxy.tokenpak_guard import _historical, _sqlite, orchestrator
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
from tokenpak.proxy.tokenpak_guard.pending import (
    HoldDataError,
    PendingStore,
    reset_schema_cache_for_testing,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

MARKER = "synthetic-private-content"
MODEL = "claude-opus-5-5"
HEADERS = {"X-TokenPak-Agent": "one", "X-TokenPak-Fleet": "team"}
BODY = json.dumps(
    {
        "model": MODEL,
        "max_tokens": 12,
        "messages": [{"role": "user", "content": f"Fix the parser. {MARKER}"}],
    }
).encode()


@pytest.fixture
def store(tmp_path):
    yield PendingStore(str(tmp_path / "guard.db"))
    reset_schema_cache_for_testing()


def hold(store, *, ttl=60, session="s"):
    return store.store(
        body=BODY,
        headers={**HEADERS, "x-client-note": MARKER},
        session_id=session,
        target_url=f"https://example.test/{MARKER}",
        provider="anthropic",
        model=MODEL,
        projected_tokens=30_000,
        projected_cost_usd=1.5,
        ttl_seconds=ttl,
        block_response_builder=lambda _: MARKER.encode(),
    )


def sql(store, statement, params=()):
    with closing(sqlite3.connect(store.path)) as db, db:
        return db.execute(statement, params).fetchall()


def stored_blob(store, pending_id):
    ((blob,),) = sql(
        store, "SELECT raw_request_blob FROM pending_requests WHERE pending_id=?", (pending_id,)
    )
    return blob


def pages(store):
    return b"".join(p.read_bytes() for p in store.path.parent.glob("guard.db*"))


def transfer(store, entry, **kwargs):
    found = preview_held_transfer(
        entry.pending_id, destination="agent:dest", audit_db_path=str(store.path)
    )
    return confirm_held_transfer(
        found.binding,
        audit_db_path=str(store.path),
        transfer_dir=store.path.parent / "transfers",
        **kwargs,
    )


def retrieve(store, entry):
    return retrieve_committed_transfer(
        entry.pending_id,
        audit_db_path=str(store.path),
        transfer_dir=store.path.parent / "transfers",
    )


def check_gone(store, pending_id, compressed, status):
    ((state, blob, headers, url, route, answer),) = sql(
        store,
        "SELECT status, raw_request_blob, raw_request_headers, target_url, held_route, "
        "block_response FROM pending_requests WHERE pending_id=?",
        (pending_id,),
    )
    assert (state, blob, json.loads(headers), url, route, answer) == (
        status,
        b"",
        HEADERS,
        "",
        "",
        None,
    )
    assert MARKER.encode() not in pages(store)
    assert compressed not in pages(store)


def config(store):
    return SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)


def say(store, text):
    body = json.dumps(
        {"model": MODEL, "max_tokens": 12, "messages": [{"role": "user", "content": text}]}
    ).encode()
    return orchestrator.evaluate(body, MODEL, "s", HEADERS, config=config(store))


def test_successful_transfer_removes_the_prompt_and_keeps_the_seed(store):
    entry = hold(store)
    compressed = stored_blob(store, entry.pending_id)
    assert transfer(store, entry).status == "transferred"
    check_gone(store, entry.pending_id, compressed, "transferred")
    for _ in range(2):  # Now, and after a restart.
        assert MARKER in retrieve(store, entry).seed_prompt
        assert store.consume(entry.pending_id) is None
        assert not store.discard(entry.pending_id)
        assert not ContextApprovals(store.path).consume_held("key", "yes", entry.pending_id)
        assert cancel_held_transfer(entry.pending_id, audit_db_path=str(store.path)).reason == (
            "hold_already_transferred"
        )
        assert store.get_by_id(entry.pending_id).raw_request_blob == b""
        check_gone(store, entry.pending_id, compressed, "transferred")
        reset_schema_cache_for_testing()


def test_transfer_during_an_open_read_is_erased_by_the_next_sweep(store):
    entry = hold(store)
    compressed = stored_blob(store, entry.pending_id)
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM pending_requests").fetchall()
        assert transfer(store, entry).status == "transferred"
        assert stored_blob(store, entry.pending_id) == b""
    store.expire_old()
    check_gone(store, entry.pending_id, compressed, "transferred")


def test_the_next_sweep_erases_what_another_process_left(store):
    entry = hold(store)
    compressed = stored_blob(store, entry.pending_id)
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM pending_requests").fetchall()
        assert transfer(store, entry).status == "transferred"
        # The other process is gone, and with it the note that a purge is due.
        for handle in _sqlite._HANDLES.values():
            handle.scrub_pending = False
    store.expire_old()
    check_gone(store, entry.pending_id, compressed, "transferred")


def test_a_hold_with_the_body_of_another_request_authorizes_nothing(store):
    entry, other = hold(store), hold(store)
    blob = gzip.compress(b'{"messages":[{"role":"user","content":"something else"}]}')
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
            (blob, entry.pending_id),
        )
    with pytest.raises(HoldDataError, match="hash"):
        store.get_by_id(entry.pending_id)
    assert store.consume(entry.pending_id) is None
    assert not ContextApprovals(store.path).consume_held("key", "yes", entry.pending_id)
    assert stored_blob(store, entry.pending_id) == blob
    assert store.get_by_id(other.pending_id).status == "pending"


@pytest.mark.parametrize("failure", ["generation", "hash", "route", "expiry", "record"])
def test_failed_transfer_keeps_the_hold_usable(store, failure):
    entry = hold(store)
    if failure == "record":
        # The status change comes first, so it has to roll back.
        ContextApprovals(store.path)
        sql(
            store,
            "CREATE TRIGGER stop BEFORE INSERT ON expired_approval_uses "
            "BEGIN SELECT RAISE(ABORT, 'interrupted'); END",
        )
        result = transfer(store, entry)
        assert (result.status, result.reason) == ("rejected", "commit_storage_error")
        sql(store, "DROP TRIGGER stop")
    else:
        found, generation = store._get_with_generation(entry.pending_id)
        ok, _reason, _at = store._commit_transfer(
            pending_id=entry.pending_id,
            expected_generation=generation + (failure == "generation"),
            expected_request_hash="other" if failure == "hash" else found.request_hash,
            expected_expires_at=found.expires_at,
            expected_held_route="other" if failure == "route" else found.held_route,
            stage_nonce="0" * 32,
            now=found.expires_at + 1 if failure == "expiry" else None,
        )
        assert not ok
    reset_schema_cache_for_testing()
    assert store.latest_hold("s", model=MODEL, headers=HEADERS).raw_request_blob == BODY
    assert store.consume(entry.pending_id).raw_request_blob == BODY


@pytest.mark.parametrize("kind", [sqlite3.OperationalError, KeyboardInterrupt])
def test_interruption_after_the_commit_keeps_the_seed_only(store, monkeypatch, kind):
    entry = hold(store)
    compressed = stored_blob(store, entry.pending_id)
    commit = PendingStore._commit_transfer

    def interrupted(self, **kwargs):
        assert commit(self, **kwargs)[0]
        raise kind("interrupted")

    monkeypatch.setattr(PendingStore, "_commit_transfer", interrupted)
    if kind is KeyboardInterrupt:  # The process stops before it can publish the seed.
        with pytest.raises(kind):
            transfer(store, entry)
    else:
        assert transfer(store, entry).status == "transferred"
    monkeypatch.undo()
    reset_schema_cache_for_testing()
    assert MARKER in retrieve(store, entry).seed_prompt
    check_gone(store, entry.pending_id, compressed, "transferred")


@pytest.mark.parametrize("end", ["cancel", "withdraw", "no", "expire", "restart"])
def test_other_endings_remove_the_prompt_and_refuse_a_transfer(store, monkeypatch, end):
    entry = hold(store, ttl=-1 if end in ("expire", "restart") else 60)
    compressed = stored_blob(store, entry.pending_id)
    if end == "cancel":
        result = cancel_held_transfer(entry.pending_id, audit_db_path=str(store.path))
        assert result.status == "cancelled"
    elif end in ("withdraw", "no"):
        assert say(store, "no" if end == "no" else "[TPK: cancel]").kind == "cancel"
    elif end == "expire":
        assert store.expire_old() == 1
    else:
        reset_schema_cache_for_testing()
        monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(store.path))
        server._erase_expired_holds()  # what the start of the proxy calls
        assert store.get_by_id(entry.pending_id).status == "expired"
    status = "expired" if end in ("expire", "restart") else "discarded"
    check_gone(store, entry.pending_id, compressed, status)
    reset_schema_cache_for_testing()
    with pytest.raises(ValueError, match="hold_expired" if status == "expired" else "cancelled"):
        transfer(store, entry)
    check_gone(store, entry.pending_id, compressed, status)


@pytest.mark.parametrize("text", ["no", "[TPK: cancel]"])
def test_an_expired_hold_without_its_prompt_is_not_a_damaged_one(store, text):
    older = hold(store, ttl=-1)
    assert store.expire_old() == 1
    newer = hold(store)
    assert not store._has_corrupt_open_hold("s")
    assert say(store, text).kind == "cancel"
    assert store.get_by_id(newer.pending_id).status == "discarded"
    assert store.get_by_id(older.pending_id).raw_request_blob == b""


@pytest.mark.parametrize(
    "damage",
    [
        "raw_request_blob=X''",
        "expired_question='damaged'",
        "raw_request_blob=X'', expired_question=NULL",
    ],
)
def test_a_damaged_open_hold_still_counts_as_damaged(store, damage):
    entry = hold(store, ttl=-1 if "question" in damage else 60)
    store.expire_old()
    sql(store, f"UPDATE pending_requests SET {damage}")
    assert store._has_corrupt_open_hold("s")
    assert store.latest_hold("s", model=MODEL, headers=HEADERS) is None
    assert store.consume(entry.pending_id) is None
    assert not ContextApprovals(store.path).consume_expired("key", entry.pending_id, "yes")


@pytest.mark.parametrize("damaged", ["{bad " + MARKER, '{"X-TokenPak-Agent": 5}', ""])
def test_a_cancelled_hold_with_an_unknown_principal_does_not_become_unscoped(store, damaged):
    entry = hold(store)
    sql(store, "UPDATE pending_requests SET raw_request_headers=?", (damaged,))
    for _ in range(2):
        result = cancel_held_transfer(entry.pending_id, audit_db_path=str(store.path))
        assert (result.status, result.reason) == (
            "cancelled_revocation_incomplete",
            "corrupted_hold_headers",
        )
        assert stored_blob(store, entry.pending_id) == b""
        assert MARKER.encode() not in pages(store)
    sql(store, "UPDATE pending_requests SET raw_request_headers=?", (json.dumps(HEADERS),))
    result = cancel_held_transfer(entry.pending_id, audit_db_path=str(store.path))
    assert result.status == "cancelled"


def test_startup_does_not_expire_a_hold_that_a_transfer_recorded(store):
    entry = hold(store)
    ContextApprovals(store.path)
    sql(
        store,
        "INSERT INTO expired_approval_uses VALUES (?, '{}', 1)",
        (f"transfer:{entry.pending_id}",),
    )
    sql(store, "UPDATE pending_requests SET expires_at=1")
    reset_schema_cache_for_testing()
    found = store.get_by_id(entry.pending_id)
    assert found.status == "pending" and found.raw_request_blob == BODY


def test_history_disposal_accepts_a_transferred_hold(store):
    """A build with the transfer but without the disposal left the prompt behind."""
    entry = hold(store)
    ((_, *old),) = sql(
        store,
        "SELECT pending_id, raw_request_blob, raw_request_headers, target_url, held_route, "
        "block_response FROM pending_requests",
    )
    assert transfer(store, entry).status == "transferred"
    assert _historical.inspect(store.path) == _historical.InspectionReport({}, {})
    sql(
        store,
        "UPDATE pending_requests SET raw_request_blob=?, raw_request_headers=?, target_url=?, "
        "held_route=?, block_response=?",
        old,
    )
    assert gzip.decompress(stored_blob(store, entry.pending_id)) == BODY
    reset_schema_cache_for_testing()
    report = _historical.inspect(store.path)
    assert set(report.eligible) == {entry.pending_id} and not report.ineligible_counts
    done = _historical.dispose_with_status(store.path, report.eligible, confirmed=True)
    assert (done.disposed, done.scrub_status) == (1, "scrubbed")
    check_gone(store, entry.pending_id, old[0], "transferred")
    # The disposal writes the file again. The generation of the hold must survive that.
    assert MARKER in retrieve(store, entry).seed_prompt


def test_known_limit_an_older_copy_of_the_database_opens_a_transferred_hold_again(store):
    """The database cannot know what happened after the copy; the guide says so.

    If this test fails because the hold stays closed, the guide and the card SGR-09 change too.
    """
    entry = hold(store)
    older = store.path.with_name("older-copy.db")
    with closing(sqlite3.connect(store.path)) as db, closing(sqlite3.connect(older)) as copy:
        db.backup(copy)
    transfer(store, entry)
    assert store.latest_hold("s", model=MODEL, headers=HEADERS) is None

    with closing(sqlite3.connect(older)) as copy, closing(sqlite3.connect(store.path)) as db:
        copy.backup(db)

    again = store.latest_hold("s", model=MODEL, headers=HEADERS)
    assert again is not None and again.pending_id == entry.pending_id
    assert again.expires_at == entry.expires_at
