# SPDX-License-Identifier: Apache-2.0
"""Only a live hold can supply the bytes of an earlier request."""

import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak import _paths
from tokenpak.proxy.tokenpak_guard import _historical, orchestrator, pending, reservation
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, ReplyClaimLost
from tokenpak.proxy.tokenpak_guard.pending import (
    PendingStore,
    hash_request,
    reset_schema_cache_for_testing,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

MARKER = "synthetic-private-content"
MODEL = "claude-opus-5-5"
HEADERS = {"X-TokenPak-Agent": "one", "X-TokenPak-Fleet": "team"}


@pytest.fixture
def store(tmp_path):
    yield PendingStore(str(tmp_path / "guard.db"))
    reset_schema_cache_for_testing()


def question(*blocks):
    content = [{"type": "text", "text": text} for text in (MARKER * 3_000, *blocks)]
    return json.dumps(
        {"model": MODEL, "max_tokens": 12, "messages": [{"role": "user", "content": content}]}
    ).encode()


def hold(store, *, ttl=60, session="s"):
    return store.store(
        body=question(),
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


def check_removed(store, pending_id):
    row = store.get_by_id(pending_id)
    assert row.raw_request_blob == b""
    assert row.block_response is None
    assert row.raw_request_headers == HEADERS
    assert row.target_url == ""
    with closing(sqlite3.connect(store.path)) as db:
        (payload,) = db.execute(
            "SELECT raw_request_blob FROM pending_requests WHERE pending_id = ?", (pending_id,)
        ).fetchone()
        # The 1.37.0 row decoder calls gzip.decompress even on settled rows.
        assert gzip.decompress(payload) == b""


def pages(store):
    return b"".join(p.read_bytes() for p in store.path.parent.glob("guard.db*"))


@pytest.mark.parametrize(
    "action", ["consume", "discard", "retire", "expire_old", "discard_expired", "live", "late"]
)
def test_close_erases_body_headers_and_wal_while_keeping_the_fence(store, action):
    expired = action in ("expire_old", "discard_expired", "late")
    entry = hold(store, ttl=-1 if expired else 60)
    with closing(sqlite3.connect(store.path)) as db:
        (compressed,) = db.execute("SELECT raw_request_blob FROM pending_requests").fetchone()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert compressed in pages(store)
    if action == "live":
        assert ContextApprovals(store.path).consume_held("key", "yes", entry.pending_id)
    elif action == "late":
        assert ContextApprovals(store.path).consume_expired("key", entry.pending_id, "yes")
    elif action == "discard_expired":
        store.discard_expired("s")
    elif action == "expire_old":
        assert store.expire_old() == 1
    else:
        result = getattr(store, action)(entry.pending_id)
        assert result
        if action == "consume":
            assert result.status == "consumed" and result.raw_request_blob == question()
            assert result.raw_request_headers["x-client-note"] == MARKER
            assert MARKER in result.target_url
    store.remember_block_response(entry.pending_id, MARKER.encode())
    check_removed(store, entry.pending_id)
    assert MARKER.encode() not in pages(store)
    assert compressed not in pages(store)
    assert store.get_by_id(entry.pending_id).request_hash == entry.request_hash
    assert not store.consume(entry.pending_id)


def test_failed_claim_keeps_live_bytes_until_one_consumer_commits(store):
    entry = hold(store)
    approvals = ContextApprovals(store.path)
    assert approvals.claim_reply("key", "used")
    with pytest.raises(ReplyClaimLost):
        approvals.consume_held("key", "used", entry.pending_id)
    assert store.get_by_session("s").raw_request_blob == question()
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(store.consume, [entry.pending_id] * 2))
    assert [p.raw_request_blob for p in winners if p] == [question()]
    reset_schema_cache_for_testing()
    check_removed(store, entry.pending_id)
    assert store.consume(entry.pending_id) is None


@pytest.mark.parametrize("status", ["consumed", "discarded", "retired", "expired", "pending"])
def test_the_start_expires_pending_holds_only_and_preserves_history(store, status):
    dead = hold(store)
    live = hold(store, session="other")
    reset_schema_cache_for_testing()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET status=?, expires_at=0 WHERE pending_id=?",
            (status, dead.pending_id),
        )
    # To open the store changes nothing: a preview or an estimate can be the first.
    assert store.get_by_id(dead.pending_id).raw_request_blob == question()
    assert store.get_by_id(dead.pending_id).status == status
    assert store.expire_old() == (status == "pending")
    if status == "pending":
        check_removed(store, dead.pending_id)
    else:
        assert store.get_by_id(dead.pending_id).raw_request_blob == question()
        assert store.get_by_id(dead.pending_id).status == status
    assert store.consume(live.pending_id).raw_request_blob == question()
    assert not store.consume(dead.pending_id)


@pytest.mark.parametrize("action", ["discard", "discard_expired", "late"])
def test_closing_a_legacy_expired_row_does_not_dispose_its_content(store, action):
    entry = hold(store, ttl=-1)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE pending_requests SET status='expired'")
    if action == "late":
        assert ContextApprovals(store.path).consume_expired("key", entry.pending_id, "yes")
    elif action == "discard_expired":
        store.discard_expired("s")
    else:
        assert store.discard(entry.pending_id)
    kept = store.get_by_id(entry.pending_id)
    assert kept.status == ("consumed" if action == "late" else "discarded")
    assert kept.raw_request_blob == question()


def test_expired_digest_recognizes_merged_replies_after_restart(store):
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    entry = hold(store, ttl=-1)
    assert store.expire_old() == 1
    reset_schema_cache_for_testing()
    reply = question("yes")
    result = orchestrator.evaluate(reply, MODEL, "s", HEADERS, config=cfg)
    assert result.kind == "forward" and result.body == reply
    assert store.get_by_id(entry.pending_id).status == "consumed"
    check_removed(store, entry.pending_id)
    assert orchestrator.evaluate(reply, MODEL, "s", HEADERS, config=cfg).kind == "block"


@pytest.mark.parametrize("digest", ["stored", "older row"])
@pytest.mark.parametrize("damage", ["hash", "body", "gzip", "large"])
def test_expiry_retires_a_hold_that_is_not_the_request_of_its_hash(store, damage, digest):
    """Expiry erases the body, so a later reader could not see the damage any more."""
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    entry = hold(store, ttl=-1)
    other = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "other"}]})
    change = {
        "hash": ("request_hash=?", "0" * 32),
        "body": ("raw_request_blob=?", gzip.compress(other.encode())),
        "gzip": ("raw_request_blob=?", b"no gzip member"),
        "large": (
            "raw_request_blob=?",
            gzip.compress(b"A" * (pending._MAX_EXPIRED_BODY_BYTES + 65536)),
        ),
    }[damage]
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE pending_requests SET {change[0]}", (change[1],))
        if digest == "older row":
            db.execute("UPDATE pending_requests SET expired_question=NULL")
    assert store.expire_old() == 1
    reset_schema_cache_for_testing()
    assert store.get_by_id(entry.pending_id).status == "retired"
    check_removed(store, entry.pending_id)
    assert orchestrator.evaluate(question("yes"), MODEL, "s", HEADERS, config=cfg).kind == "block"


@pytest.mark.parametrize("status", ["expired", "pending"])
@pytest.mark.parametrize("damaged", [False, True])
def test_a_hold_that_an_older_version_expired_needs_its_hash_for_a_late_reply(
    store, monkeypatch, damaged, status
):
    """That version kept the body of an expired hold, and stored no route and no digest."""
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", time.time())  # none is due yet
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    hold(store, ttl=-1)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET status=?, held_route='', expired_question=NULL", (status,)
        )
        if damaged:
            db.execute("UPDATE pending_requests SET request_hash=?", ("0" * 32,))
    if status == "expired":
        reset_schema_cache_for_testing()  # The start of a proxy expires a pending one.
    result = orchestrator.evaluate(question("yes"), MODEL, "s", HEADERS, config=cfg)
    assert (result.kind == "block") == damaged


def test_the_check_of_a_body_ends(monkeypatch):
    monkeypatch.setattr(pending, "_MAX_HASHED_BODY_BYTES", 10)
    for body, fits in ((b"A" * 10, True), (b"A" * 11, False)):
        stored, digest = gzip.compress(body), pending.hash_request(body, MODEL)
        assert pending._is_request_of_hash(stored, MODEL, digest) == fits


def test_a_hold_that_lost_its_body_cannot_authorize_a_late_reply(store):
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    entry = hold(store, ttl=-1)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE pending_requests SET raw_request_blob=X''")
    assert store.expire_old() == 1
    reset_schema_cache_for_testing()
    result = orchestrator.evaluate(question("yes"), MODEL, "s", HEADERS, config=cfg)
    assert result.kind == "block"
    assert store.get_by_id(entry.pending_id).status == "retired"


@pytest.mark.parametrize("count", [None, False, -1, 0.25, {}, [], float("nan"), float("inf")])
def test_invalid_expired_digest_cannot_authorize_a_reply(store, count):
    entry = hold(store, ttl=-1)
    assert store.expire_old() == 1
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET expired_question=?",
            (json.dumps(["", "a" * 64, "messages", count, "b" * 64]),),
        )
    # Corrupt expired_question degrades gracefully to retired/absent rather than raising.
    assert store.latest_hold("s", model=MODEL, headers=HEADERS) is None
    degraded = store.get_by_id(entry.pending_id)
    assert degraded is not None
    assert degraded.status == "retired"
    assert degraded._expired_question is None
    assert store.consume(entry.pending_id) is None
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    assert orchestrator.evaluate(question("yes"), MODEL, "s", HEADERS, config=cfg).kind == "block"


def test_failed_cleanup_rolls_back_the_claim_and_allows_one_later_replay(store):
    entry = hold(store)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "CREATE TRIGGER deny_scrub BEFORE UPDATE OF raw_request_blob ON pending_requests "
            "BEGIN SELECT RAISE(ABORT, 'no space'); END"
        )
    approvals = ContextApprovals(store.path)
    with pytest.raises(sqlite3.IntegrityError, match="no space"):
        approvals.consume_held("key", "approval", entry.pending_id)
    assert store.get_by_session("s").raw_request_blob == question()
    assert not approvals.reply_used("key", "approval")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TRIGGER deny_scrub")
    assert approvals.consume_held("key", "approval", entry.pending_id)
    assert not approvals.consume_held("key", "other", entry.pending_id)
    check_removed(store, entry.pending_id)


def test_expired_held_continue_is_never_its_own_reply_after_restart(store):
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    # A cache hint changes the bytes while keeping the user turn identical.
    body = json.loads(question())
    body["messages"].append({"role": "user", "content": "continue"})
    assert (
        orchestrator.evaluate(json.dumps(body).encode(), MODEL, "s", HEADERS, config=cfg).kind
        == "block"
    )
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE pending_requests SET expires_at=0")
    reset_schema_cache_for_testing()
    body["messages"][-1]["cache_control"] = {"type": "ephemeral"}
    assert (
        orchestrator.evaluate(json.dumps(body).encode(), MODEL, "s", HEADERS, config=cfg).kind
        == "block"
    )


def test_committed_removal_survives_a_reader_on_an_older_snapshot(store):
    entry = hold(store)
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM pending_requests").fetchall()
        assert store.discard(entry.pending_id)
        check_removed(store, entry.pending_id)
        assert MARKER.encode() in pages(store)
    # Another sweep retries the physical checkpoint once the reader leaves.
    assert store.expire_old() == 0
    assert MARKER.encode() not in pages(store)


def legacy(store, session="legacy", status="consumed"):
    key = hold(store, session=session, ttl=-1 if status == "expired" else 60).pending_id
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE pending_requests SET status=? WHERE pending_id=?", (status, key))
    return key


@pytest.mark.parametrize("status", ["consumed", "discarded", "retired", "expired", "transferred"])
def test_confirmed_disposal_only_removes_selected_historical_bodies(store, status):
    key = legacy(store, status=status)
    other = legacy(store, "unselected")
    live = hold(store)
    reset_schema_cache_for_testing()
    before = {p.name: p.read_bytes() for p in store.path.parent.iterdir()}
    plan = _historical.preview(store.path)
    assert set(plan) == {key, other}
    assert all(re.fullmatch("[a-f0-9]{64}", value) for value in plan.values())
    assert MARKER not in repr(plan)
    assert before == {p.name: p.read_bytes() for p in store.path.parent.iterdir()}
    with pytest.raises(ValueError, match="confirm"):
        _historical.dispose(store.path, plan)
    with pytest.raises(ValueError, match="Preview"):
        _historical.dispose(store.path, {other: plan[key]}, confirmed=True)
    assert _historical.preview(store.path) == plan
    new = legacy(store, "new")
    selected = {key: plan[key]}
    assert _historical.dispose(store.path, selected, confirmed=True) == 1
    assert _historical.preview(store.path).keys() == {other, new}
    with pytest.raises(ValueError, match="Preview"):
        _historical.dispose(store.path, selected, confirmed=True)
    check_removed(store, key)
    assert store.get_by_id(key).status == status
    assert store.get_by_id(other).raw_request_blob == question()
    assert store.get_by_id(new).raw_request_blob == question()
    assert store.consume(live.pending_id).raw_request_blob == question()


def test_old_schema_selected_only_and_late_reply_survives_restart(store):
    key = legacy(store, "s", "expired")
    stale = hold(store, session="awaiting-expiry", ttl=-1)
    reset_schema_cache_for_testing()
    with closing(sqlite3.connect(store.path)) as db, db:
        # SQLite 3.34 has no DROP COLUMN, so make the older table again.
        (made,) = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='pending_requests'"
        ).fetchone()
        older = made.replace(", expired_question TEXT", "")
        assert older != made
        names = [c[1] for c in db.execute("PRAGMA table_info(pending_requests)")]
        kept = ", ".join(name for name in names if name != "expired_question")
        db.execute("ALTER TABLE pending_requests RENAME TO newer")
        db.execute(older)
        db.execute(f"INSERT INTO pending_requests({kept}) SELECT {kept} FROM newer")
        db.execute("DROP TABLE newer")
    plan = _historical.preview(store.path)
    assert set(plan) == {key}
    assert _historical.dispose(store.path, plan, confirmed=True) == 1
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute(
            "SELECT status, length(raw_request_blob)>0 FROM pending_requests WHERE pending_id=?",
            (stale.pending_id,),
        ).fetchone() == ("pending", 1)
    cfg = SpendGuardConfig(audit_db_path=str(store.path), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1
    reply = question("yes")
    result = orchestrator.evaluate(reply, MODEL, "s", HEADERS, config=cfg)
    assert result.kind == "forward" and result.body == reply
    assert store.get_by_id(key).status == "consumed"
    assert orchestrator.evaluate(reply, MODEL, "s", HEADERS, config=cfg).kind == "block"


@pytest.mark.parametrize(
    "field, value",
    [
        ("raw_request_blob", gzip.compress(b"another message")),
        ("target_url", "changed"),
        ("raw_request_headers", "{}"),
        ("block_response", b"changed"),
        ("held_route", "changed"),
        ("projected_cost_usd", 0.02),
        ("session_id", "changed"),
        ("expires_at", 1.0),
        ("status", "retired"),
        ("status", "pending"),
    ],
)
def test_changed_selected_record_refuses_entire_batch(store, field, value):
    first = legacy(store)
    second = legacy(store, "second")
    plan = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE pending_requests SET {field}=? WHERE pending_id=?", (value, second))
    with pytest.raises(ValueError, match="Preview"):
        _historical.dispose(store.path, plan, confirmed=True)
    assert store.get_by_id(first).raw_request_blob == question()


@pytest.mark.parametrize("status", ["active", "expired", "unrecognized", "settled", "released"])
def test_intervening_unsettled_reservation_protects_session_and_is_unchanged(store, status):
    reserved = legacy(store, "reserved")
    other = legacy(store, "other")
    prior = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as db, db:
        reservation._schema(db)
        db.execute(
            "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
            " VALUES ('tpr_synthetic','reserved',1,2,?)",
            (status,),
        )
        original = db.execute("SELECT * FROM budget_reservations").fetchall()
    plan = _historical.preview(store.path)
    if status in ("settled", "released"):
        assert plan == prior
    else:
        assert plan == {other: prior[other]}
        with pytest.raises(ValueError, match="Preview"):
            _historical.dispose(store.path, prior, confirmed=True)
        assert store.get_by_id(reserved).raw_request_blob == question()
    assert _historical.dispose(store.path, plan, confirmed=True) == len(plan)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT * FROM budget_reservations").fetchall() == original


def test_second_failure_rolls_back_all_selected_records_without_printing_data(store, monkeypatch):
    legacy(store)
    legacy(store, "other")
    plan = _historical.preview(store.path)
    original = pending._forget
    calls = []

    def interrupted(conn, key):
        original(conn, key)
        calls.append(key)
        if len(calls) == 2:
            raise sqlite3.OperationalError(MARKER)

    monkeypatch.setattr(pending, "_forget", interrupted)
    with pytest.raises(OSError) as error:
        _historical.dispose(store.path, plan, confirmed=True)
    assert MARKER not in str(error.value)
    assert len(calls) == 2 and _historical.preview(store.path) == plan


def test_active_reader_retains_snapshot_until_close_and_next_open_sees_disposal(store):
    key = legacy(store)
    reset_schema_cache_for_testing()
    plan = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        sql = "SELECT raw_request_blob FROM pending_requests"
        blob = reader.execute(sql).fetchone()[0]
        assert _historical.dispose(store.path, plan, confirmed=True) == 1
        assert reader.execute(sql).fetchone()[0] == blob
        assert _historical.preview(store.path) == {}
        assert blob in pages(store)
    check_removed(store, key)
    assert blob not in pages(store)
    assert MARKER.encode() not in pages(store)


def test_concurrent_disposal_has_one_winner(store):
    legacy(store)
    plan = _historical.preview(store.path)

    def claim(_):
        try:
            return _historical.dispose(store.path, plan, confirmed=True)
        except ValueError:
            return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, range(2))) == [0, 1]


def test_copied_database_and_indirect_paths_refuse_previous_selection(store):
    assert not _historical.preview(store.path)
    assert not store.path.exists()
    legacy(store)
    reset_schema_cache_for_testing()
    plan = _historical.preview(store.path)
    other = store.path.with_name("copy.db")
    shutil.copyfile(store.path, other)
    with pytest.raises(ValueError, match="Preview"):
        _historical.dispose(other, plan, confirmed=True)
    os.replace(other, store.path)
    with pytest.raises(ValueError, match="Preview"):
        _historical.dispose(store.path, plan, confirmed=True)
    os.link(store.path, other)
    with pytest.raises(OSError):
        _historical.preview(store.path)
    with pytest.raises(OSError):
        _historical.dispose(store.path, plan, confirmed=True)


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "unknown"),
        ("status", "expired"),  # The hold's TTL is still in the future.
        ("status", b"consumed"),
        ("pending_id", MARKER),
        ("session_id", b""),
        ("session_id", ""),
        ("expires_at", float("inf")),
        ("created_at", "invalid"),
        ("raw_request_blob", b"invalid"),
        ("raw_request_blob", gzip.compress(question()) + gzip.compress(question())),
        ("raw_request_headers", "[]"),
        ("raw_request_headers", '{"duplicate":"a","Duplicate":"b"}'),
        ("raw_request_headers", '{"name":null}'),
        ("raw_request_headers", r'{"name":"\ud800"}'),
        ("raw_request_headers", r'{"\ud800":"value"}'),
        ("expired_question", "already processed"),
    ],
)
def test_uncertain_legacy_data_remains_untouched(store, field, value):
    legacy(store)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE pending_requests SET {field}=?", (value,))
    assert _historical.preview(store.path) == {}


@pytest.mark.parametrize(
    "value", [None, False, 1, 10**400, float("nan"), float("inf"), [], {}, "yes", "\ud800"]
)
def test_only_explicit_confirmation_of_a_well_formed_selection_is_accepted(store, value):
    key = legacy(store)
    plan = _historical.preview(store.path)
    with pytest.raises(ValueError):
        _historical.dispose(store.path, plan, confirmed=value)
    with pytest.raises(ValueError):
        _historical.dispose(store.path, value, confirmed=True)
    with pytest.raises(ValueError):
        _historical.dispose(store.path, {key: value}, confirmed=True)
    assert _historical.preview(store.path) == plan


def test_compressed_expansion_limit_and_unscoped_reservation_block_disposal(store, monkeypatch):
    legacy(store)
    plan = _historical.preview(store.path)
    with monkeypatch.context() as limited:
        limited.setattr(pending, "_MAX_HASHED_BODY_BYTES", len(question()) - 1)
        assert not _historical.preview(store.path)
        with pytest.raises(ValueError):
            _historical.dispose(store.path, plan, confirmed=True)
    with closing(sqlite3.connect(store.path)) as db, db:
        reservation._schema(db)
        db.execute(
            "INSERT INTO budget_reservations(reservation_id,created_at,expires_at)"
            " VALUES ('tpr_synthetic',1,2)"
        )
    with pytest.raises(OSError):
        _historical.preview(store.path)
    with pytest.raises(OSError):
        _historical.dispose(store.path, plan, confirmed=True)


def test_trigger_cannot_affect_unselected_rows(store):
    legacy(store)
    live = hold(store)
    plan = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "CREATE TRIGGER unexpected AFTER UPDATE ON pending_requests "
            "BEGIN DELETE FROM pending_requests; END"
        )
    with pytest.raises(OSError):
        _historical.dispose(store.path, plan, confirmed=True)
    assert store.get_by_id(live.pending_id).raw_request_blob == question()


@pytest.mark.parametrize(
    "state,attempts,ended,protected",
    [
        ("preflight", 0, None, True),
        ("sending", 1, None, True),
        ("awaiting_usage", 1, 2, True),
        ("unknown", 0, 2, True),
        ("recorded", 2, 2, True),
        ("recorded", 1, None, True),
        ("recorded", 1, 2, False),
        ("unsent", 0, 2, False),
    ],
)
def test_coverage_fences_in_progress_and_unresolved_forwards(
    store, state, attempts, ended, protected
):
    key = legacy(store)
    plan = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as db, db:
        reservation._schema(db)
        db.execute(
            "INSERT INTO budget_guard_coverage(coverage_id,ledger_key,owner_instance_id,"
            "session_id,started_at,state,attempts,ended_at)"
            " VALUES ('synthetic','test','owner','legacy',1,?,?,?)",
            (state, attempts, ended),
        )
    if protected:
        assert not _historical.preview(store.path)
        with pytest.raises(ValueError):
            _historical.dispose(store.path, plan, confirmed=True)
        assert store.get_by_id(key).raw_request_blob == question()
    else:
        assert _historical.dispose(store.path, plan, confirmed=True) == 1


def test_busy_writer_and_subsequent_reactivation_prevent_disposal(store):
    key = legacy(store)
    plan = _historical.preview(store.path)
    with closing(sqlite3.connect(store.path)) as writer, writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE pending_requests SET status='pending'")
        assert _historical.preview(store.path) == plan
        with pytest.raises(OSError):
            _historical.dispose(store.path, plan, confirmed=True)
    with pytest.raises(ValueError):
        _historical.dispose(store.path, plan, confirmed=True)
    assert store.consume(key).raw_request_blob == question()


def test_crash_mid_disposal_restores_the_entire_selection(store):
    legacy(store)
    legacy(store, "second")
    reset_schema_cache_for_testing()
    plan = _historical.preview(store.path)
    child = """
import json, os, sys
from pathlib import Path
from tokenpak.proxy.tokenpak_guard import _historical, pending
original = pending._forget
def interrupt(db, key):
    original(db, key)
    os._exit(77)
pending._forget = interrupt
_historical.dispose(Path(sys.argv[1]), json.loads(sys.argv[2]), confirmed=True)
"""
    process = subprocess.run(
        [sys.executable, "-c", child, str(store.path), json.dumps(plan)], timeout=30
    )
    assert process.returncode == 77
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert _historical.preview(store.path) == plan
    assert _historical.dispose(store.path, plan, confirmed=True) == 2
    assert MARKER.encode() not in pages(store)


def test_raw_bytes_scan_across_db_wal_shm_and_compressed_chunks_after_disposal(tmp_path):
    """Scanning main DB, -wal, -shm, and any journal finds zero terminal prompt markers."""
    db_path = tmp_path / "guard.db"
    store = PendingStore(str(db_path))
    try:
        sentinel_a = "SENTINEL-LIVE-LIFECYCLE-ALPHA"
        sentinel_b = "SENTINEL-HISTORICAL-BETA"
        sentinel_c = "SENTINEL-KEEP-LIVE-GAMMA"

        def big_body(tag: str) -> bytes:
            text = " ".join(f"{tag}_{i}_{i * 7919}" for i in range(450))
            return json.dumps(
                {"model": MODEL, "max_tokens": 12, "messages": [{"role": "user", "content": text}]}
            ).encode()

        live_keep = store.store(
            body=big_body(sentinel_c),
            headers={**HEADERS, "x-keep": sentinel_c},
            session_id="live-session",
            target_url=f"https://example.test/{sentinel_c}",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
            block_response_builder=lambda _: sentinel_c.encode(),
        )
        # Seed an active unsettled reservation on another session to verify survival.
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_unsettled_raw','reserved-session',1,9999999999,'active')"
            )

        # 1. Live hold disposed via discard() -> raw-byte scan across all DB + side files.
        ephemeral = store.store(
            body=big_body(sentinel_a),
            headers={**HEADERS, "x-ephemeral": sentinel_a},
            session_id="ephemeral-session",
            target_url=f"https://example.test/{sentinel_a}",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
            block_response_builder=lambda _: sentinel_a.encode(),
        )
        with closing(sqlite3.connect(db_path)) as db:
            (blob_a,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id=?",
                (ephemeral.pending_id,),
            ).fetchone()
        assert len(blob_a) > 2048  # Spans overflow pages in SQLite.
        assert store.discard(ephemeral.pending_id)

        # 2. Historical legacy terminal row + pre-existing freelist + idle connection open.
        hist = store.store(
            body=big_body(sentinel_b),
            headers={**HEADERS, "x-legacy": sentinel_b},
            session_id="legacy-session",
            target_url=f"https://example.test/{sentinel_b}",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
            block_response_builder=lambda _: sentinel_b.encode(),
        )
        with closing(sqlite3.connect(db_path)) as db:
            (blob_b,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id=?",
                (hist.pending_id,),
            ).fetchone()
            db.execute(
                "UPDATE pending_requests SET status='consumed' WHERE pending_id=?",
                (hist.pending_id,),
            )
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        reset_schema_cache_for_testing()

        # Keep an idle (non-reading) connection open while offline disposal runs.
        with closing(sqlite3.connect(db_path)) as idle_conn:
            idle_conn.execute("SELECT 1").fetchall()
            plan = _historical.preview(db_path)
            assert set(plan) == {hist.pending_id}
            assert _historical.dispose(db_path, plan, confirmed=True) == 1

            side_files = sorted(tmp_path.glob("guard.db*"))
            assert side_files
            for path in side_files:
                raw = path.read_bytes()
                assert sentinel_a.encode() not in raw, f"{sentinel_a} leaked in {path.name}"
                assert sentinel_b.encode() not in raw, f"{sentinel_b} leaked in {path.name}"
                assert blob_a not in raw, f"compressed blob_a leaked in {path.name}"
                assert blob_b not in raw, f"compressed blob_b leaked in {path.name}"
                assert blob_a[24:88] not in raw, f"blob_a chunk leaked in {path.name}"
                assert blob_b[24:88] not in raw, f"blob_b chunk leaked in {path.name}"
                if path.name.endswith("-wal"):
                    assert len(raw) == 0, "WAL was not truncated after disposal"

        # Live hold and unsettled reservation survived intact.
        reopened = PendingStore(str(db_path))
        assert reopened.get_by_session("live-session").pending_id == live_keep.pending_id
        assert sentinel_c.encode() in reopened.get_by_id(live_keep.pending_id).raw_request_blob
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute(
                "SELECT reservation_id, status FROM budget_reservations"
            ).fetchall() == [("tpr_unsettled_raw", "active")]
    finally:
        reset_schema_cache_for_testing()


def test_older_reader_cannot_revive_disposed_terminal_holds_while_live_and_reservations_survive(
    tmp_path,
):
    """An older 1.37.0-era reader sees empty terminal blobs and cannot revive deleted holds."""
    db_path = tmp_path / "guard.db"
    store = PendingStore(str(db_path))
    try:
        live = hold(store, session="s-live", ttl=600)
        consumed = hold(store, session="s-consumed", ttl=600)
        discarded = hold(store, session="s-discarded", ttl=600)
        expired = hold(store, session="s-expired", ttl=-1)
        hist = legacy(store, session="s-hist", status="consumed")

        assert store.consume(consumed.pending_id) is not None
        assert store.discard(discarded.pending_id) is True
        assert store.expire_old() == 1
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_keep','s-reserved',1,9999999999,'active')"
            )
        reset_schema_cache_for_testing()

        plan = _historical.preview(db_path)
        assert set(plan) == {hist}
        assert _historical.dispose(db_path, plan, confirmed=True) == 1

        # Simulate a 1.37.0 reader querying ONLY the legacy column set and trying to revive rows.
        legacy_cols = (
            "pending_id, session_id, created_at, expires_at, request_hash, provider, model, "
            "projected_tokens, projected_cost_usd, raw_request_blob, raw_request_headers, "
            "target_url, status, projected_input_tokens, block_response"
        )
        with closing(sqlite3.connect(db_path)) as old_db:
            old_db.row_factory = sqlite3.Row
            rows = {
                r["pending_id"]: r
                for r in old_db.execute(f"SELECT {legacy_cols} FROM pending_requests").fetchall()
            }
            for pid, expected_status in (
                (consumed.pending_id, "consumed"),
                (discarded.pending_id, "discarded"),
                (expired.pending_id, "expired"),
                (hist, "consumed"),
            ):
                row = rows[pid]
                assert row["status"] == expected_status
                # 1.37.0 calls gzip.decompress on every row; empty bytes must succeed cleanly.
                assert gzip.decompress(row["raw_request_blob"]) == b""
                assert json.loads(row["raw_request_headers"]) == HEADERS
                assert row["target_url"] == ""
                assert row["block_response"] is None
                # Older consume attempt cannot revive terminal rows.
                cur = old_db.execute(
                    "UPDATE pending_requests SET status='consumed' "
                    "WHERE pending_id=? AND status='pending'",
                    (pid,),
                )
                assert cur.rowcount == 0

            # Live hold stays intact and readable by the older reader.
            live_row = rows[live.pending_id]
            assert live_row["status"] == "pending"
            assert gzip.decompress(live_row["raw_request_blob"]) == question()

            # Unsettled reservation survives intact.
            assert [
                tuple(row)
                for row in old_db.execute(
                    "SELECT reservation_id, status FROM budget_reservations"
                ).fetchall()
            ] == [("tpr_keep", "active")]
    finally:
        reset_schema_cache_for_testing()


def test_cli_cleanup_guard_history_inventory_and_confirmed_disposal(tmp_path, monkeypatch, capsys):
    """tokenpak cleanup inventories legacy Guard holds metadata-only and requires explicit selection."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    store = PendingStore(str(db_path))
    try:
        first = legacy(store, session="legacy-1", status="consumed")
        second = legacy(store, session="legacy-2", status="discarded")
        protected = legacy(store, session="reserved-1", status="consumed")
        live = hold(store, session="live-1", ttl=600)
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_active_1','reserved-1',1,9999999999,'active')"
            )
    finally:
        reset_schema_cache_for_testing()

    # Plain dry-run and plain --apply --yes list metadata/IDs only, never prompt content, and retain all.
    for apply in (False, True):
        rc = cleanup.run_cleanup(apply=apply, yes=True, older_than=None, output_json=True)
        assert rc == 0
        out = capsys.readouterr().out
        assert MARKER not in out
        guard_items = [t for t in json.loads(out)["targets"] if t["kind"] == "guard_history"]
        assert {item["record_id"] for item in guard_items} == {first, second}
        assert all(item["state"] == "retained" for item in guard_items)
        assert protected not in {item["record_id"] for item in guard_items}

    # Explicit selection without --yes in non-interactive mode is refused.
    rc = cleanup.run_cleanup(
        apply=True, yes=False, older_than=None, output_json=True, guard_records=[first]
    )
    assert rc == 2
    assert MARKER not in capsys.readouterr().err

    # Selecting a protected or unknown ID is refused without changing anything.
    rc = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, guard_records=[protected]
    )
    assert rc == 2
    capsys.readouterr()

    # Confirmed explicit selection disposes ONLY the chosen legacy record.
    rc = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, guard_records=[first]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert MARKER not in out
    disposed = [t for t in json.loads(out)["targets"] if t["kind"] == "guard_history"]
    assert len(disposed) == 1 and disposed[0]["record_id"] == first
    assert disposed[0]["outcome"] == "done"

    check_store = PendingStore(str(db_path))
    try:
        check_removed(check_store, first)
        assert check_store.get_by_id(second).raw_request_blob == question()
        assert check_store.get_by_id(protected).raw_request_blob == question()
        assert check_store.get_by_id(live.pending_id).raw_request_blob == question()
    finally:
        reset_schema_cache_for_testing()


def without_digest(store, pending_id):
    """Make the row one of a writer that did not store the digest with the hold."""
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET expired_question=NULL WHERE pending_id=?", (pending_id,)
        )


def test_forget_catches_broad_errors_and_oversized_gzip_without_stalling_expiry(store, monkeypatch):
    """Unexpected digest errors or oversized gzip blobs retire cleanly without stalling _expire."""
    from tokenpak.proxy.tokenpak_guard import pending as pending_mod

    # 1. Unexpected exception in _Question.from_body retires and erases the row cleanly.
    first = hold(store, session="err-shape", ttl=-1)
    without_digest(store, first.pending_id)
    original_from_body = pending_mod._Question.from_body

    def broken_from_body(body):
        raise KeyError("unexpected shape")

    monkeypatch.setattr(pending_mod._Question, "from_body", staticmethod(broken_from_body))
    assert store.expire_old() == 1
    row1 = store.get_by_id(first.pending_id)
    assert row1 is not None
    assert row1.status == "retired"
    assert row1._expired_question is None
    check_removed(store, first.pending_id)
    monkeypatch.setattr(pending_mod._Question, "from_body", original_from_body)

    # 2. Oversized gzip (> 64 MiB decompressed) retires without stalling a valid sibling row.
    oversized = hold(store, session="gzip-bomb", ttl=-1)
    valid = hold(store, session="valid-expired", ttl=-1)
    big_gz = gzip.compress(b"A" * (pending_mod._MAX_EXPIRED_BODY_BYTES + 65536))
    assert len(big_gz) < 256 * 1024
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET raw_request_blob=? WHERE pending_id=?",
            (big_gz, oversized.pending_id),
        )
    without_digest(store, oversized.pending_id)
    assert store.expire_old() == 2
    row_big = store.get_by_id(oversized.pending_id)
    row_valid = store.get_by_id(valid.pending_id)
    assert row_big is not None and row_big.status == "retired"
    assert row_big._expired_question is None
    check_removed(store, oversized.pending_id)
    assert row_valid is not None and row_valid.status == "expired"
    assert row_valid._expired_question is not None
    check_removed(store, valid.pending_id)


def test_expire_old_skips_wal_checkpoint_when_there_is_nothing_to_remove(store, monkeypatch):
    """A 0-row sweep truncates a WAL with frames once, and skips an empty one.

    The frames can be those of another process that settled a hold and is gone.
    """
    from tokenpak.proxy.tokenpak_guard import _sqlite

    hold(store, session="live-future", ttl=600)
    calls = []
    real_truncate = _sqlite._truncate_wal

    def spy_truncate(conn):
        calls.append(1)
        return real_truncate(conn)

    monkeypatch.setattr(_sqlite, "_truncate_wal", spy_truncate)
    assert store.expire_old() == 0
    assert len(calls) == 1
    assert store.expire_old() == 0
    assert len(calls) == 1

    hold(store, session="expired-now", ttl=-1)
    assert store.expire_old() == 1
    assert len(calls) == 2
    assert store.expire_old() == 0
    assert len(calls) == 2


def test_startup_deferred_wal_truncate_retries_on_subsequent_empty_sweep(tmp_path):
    """M1/R2-B3: a busy WAL truncate at startup sets scrub_pending and retries on 0-row expire_old."""
    from tokenpak.proxy.tokenpak_guard import _sqlite

    db_path = tmp_path / "guard.db"
    store = PendingStore(str(db_path))
    try:
        hold(store, session="s-restart", ttl=-1)
        # Ensure the row is committed and flushed, then simulate a process restart.
        reset_schema_cache_for_testing()

        # Hold an active read snapshot across the start, so its WAL truncate defers.
        with closing(sqlite3.connect(db_path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM pending_requests").fetchall()

            restarted = PendingStore(str(db_path))
            assert restarted.expire_old() == 1  # the start of the proxy calls it
            handle = _sqlite._handle(_sqlite._key(db_path))
            assert handle.scrub_pending is True
            assert MARKER.encode() in b"".join(p.read_bytes() for p in tmp_path.glob("guard.db*"))

        # Reader left: a subsequent 0-row expire_old MUST retry and complete the WAL truncate.
        assert restarted.expire_old() == 0
        handle = _sqlite._handle(_sqlite._key(db_path))
        assert handle.scrub_pending is False
        assert MARKER.encode() not in b"".join(p.read_bytes() for p in tmp_path.glob("guard.db*"))
    finally:
        reset_schema_cache_for_testing()


def test_legacy_migration_sets_temp_store_memory_before_vacuum(tmp_path, monkeypatch):
    """R2-B3: user_version<2 migration sets PRAGMA temp_store=MEMORY before VACUUM."""
    from tokenpak.proxy.tokenpak_guard import _sqlite

    db_path = tmp_path / "migrate_guard.db"
    store = PendingStore(str(db_path))
    try:
        hold(store, session="s-mig", ttl=600)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("PRAGMA user_version = 1")
        reset_schema_cache_for_testing()

        executed: list[str] = []
        real_open = _sqlite._open_writer

        class _TracingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                executed.append(str(sql).strip())
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(_sqlite, "_open_writer", lambda key: _TracingConn(real_open(key)))
        reopened = PendingStore(str(db_path))
        assert reopened.get_by_session("s-mig") is not None
        assert "VACUUM" in executed
        assert "PRAGMA temp_store=MEMORY" in executed
        assert executed.index("PRAGMA temp_store=MEMORY") < executed.index("VACUUM")
    finally:
        reset_schema_cache_for_testing()


def test_disposal_reports_deferred_and_failed_scrub_and_retries_cleanly(
    tmp_path, monkeypatch, capsys
):
    """B1: separate logical disposal from physical scrub status and support --scrub-guard retry."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.proxy.tokenpak_guard import audit as guard_audit

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    sentinel_a = "RAW-SCRUB-SENTINEL-B1-ALPHA"
    sentinel_b = "RAW-SCRUB-SENTINEL-B1-BETA"
    live_marker = "LIVE-HOLD-SENTINEL-B1"

    def large_body(marker: str) -> bytes:
        chunks = [f"{marker}-{i:04d}-" + ("abcdefghij" * 4) for i in range(180)]
        return json.dumps(
            {"model": MODEL, "messages": [{"role": "user", "content": "\n".join(chunks)}]}
        ).encode()

    store = PendingStore(str(db_path))
    try:
        live = store.store(
            body=large_body(live_marker),
            headers=HEADERS,
            session_id="live-b1",
            target_url="https://example.test/live",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
        )
        hist_a = store.store(
            body=large_body(sentinel_a),
            headers={**HEADERS, "x-tag": sentinel_a},
            session_id="legacy-b1-a",
            target_url=f"https://example.test/{sentinel_a}",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
            block_response_builder=lambda _: sentinel_a.encode(),
        )
        hist_b = store.store(
            body=large_body(sentinel_b),
            headers={**HEADERS, "x-tag": sentinel_b},
            session_id="legacy-b1-b",
            target_url=f"https://example.test/{sentinel_b}",
            provider="anthropic",
            model=MODEL,
            projected_tokens=100,
            projected_cost_usd=0.1,
            ttl_seconds=600,
            block_response_builder=lambda _: sentinel_b.encode(),
        )
        _approvals = ContextApprovals(db_path)
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            guard_audit._ensure_schema(db)
            db.execute(
                "INSERT INTO spend_guard_audit(ts, session_id, event_type, decision)"
                " VALUES (1.0, 'audit-b1', 'decision', 'allow')"
            )
            db.execute(
                "INSERT INTO context_approvals VALUES ('ctx-key-b1', 9999999999.0, 50000, 10.0)"
            )
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_b1_keep','other-reserved',1,9999999999,'active')"
            )
            (blob_a,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id=?",
                (hist_a.pending_id,),
            ).fetchone()
            db.execute(
                "UPDATE pending_requests SET status='consumed' WHERE pending_id IN (?, ?)",
                (hist_a.pending_id, hist_b.pending_id),
            )
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()

    # Positive raw-byte match BEFORE disposal (both plaintext sentinel and compressed blob).
    before_bytes = b"".join(p.read_bytes() for p in home.glob("spend_guard.db*"))
    assert sentinel_a.encode() in before_bytes
    assert blob_a in before_bytes

    # 1. Hold an open SQLite read snapshot so physical scrub must defer.
    with closing(sqlite3.connect(db_path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM pending_requests").fetchall()

        rc = cleanup.run_cleanup(
            apply=True,
            yes=True,
            older_than=None,
            output_json=True,
            guard_records=[hist_a.pending_id],
        )
        assert rc == 1
        receipt = json.loads(capsys.readouterr().out)
        (entry,) = [t for t in receipt["targets"] if t["kind"] == "guard_history"]
        assert entry["outcome"] == "partial"
        assert entry["scrub_status"] == "deferred_busy"
        assert "committed; physical scrub pending, close readers and rerun" in entry["reason"]

        # Logical disposal already committed even though physical scrub was deferred.
        reopened = PendingStore(str(db_path))
        try:
            check_removed(reopened, hist_a.pending_id)
        finally:
            reset_schema_cache_for_testing()

        # Retrying --scrub-guard while reader is still open stays partial (exit 1).
        rc_retry_busy = cleanup.run_cleanup(
            apply=True, yes=True, older_than=None, output_json=False, scrub_guard=True
        )
        assert rc_retry_busy == 1
        text_busy = capsys.readouterr().out
        assert "partial:" in text_busy
        assert "--scrub-guard --apply --yes" in text_busy

    # 2. Reader closed: --scrub-guard completes physical scrub cleanly with 0 residual raw bytes!
    rc_scrub = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, scrub_guard=True
    )
    assert rc_scrub == 0
    scrub_receipt = json.loads(capsys.readouterr().out)
    (scrub_target,) = [t for t in scrub_receipt["targets"] if t["kind"] == "guard_scrub"]
    assert scrub_target["outcome"] == "done"
    assert scrub_target["scrub_status"] == "scrubbed"

    for path in sorted(home.glob("spend_guard.db*")):
        raw = path.read_bytes()
        assert sentinel_a.encode() not in raw, f"sentinel_a leaked in {path.name}"
        assert blob_a not in raw, f"blob_a leaked in {path.name}"
        assert blob_a[24:88] not in raw, f"blob_a slice leaked in {path.name}"
        if path.name.endswith("-wal"):
            assert len(raw) == 0

    # Verify live hold and unrelated tables survived VACUUM intact.
    reopened = PendingStore(str(db_path))
    try:
        assert live_marker.encode() in reopened.get_by_id(live.pending_id).raw_request_blob
    finally:
        reset_schema_cache_for_testing()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT reservation_id, status FROM budget_reservations").fetchall() == [
            ("tpr_b1_keep", "active")
        ]
        assert (
            db.execute(
                "SELECT count(*) FROM context_approvals WHERE scope_key='ctx-key-b1'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT count(*) FROM spend_guard_audit WHERE session_id='audit-b1'"
            ).fetchone()[0]
            == 1
        )

    # 3. Injected non-busy scrub failure surfaces scrub_status='failed' and exit code 1.
    def fail_scrub(_db):
        return _historical.ScrubResult(
            _historical.SCRUB_FAILED, "committed; physical scrub failed (DatabaseError)"
        )

    monkeypatch.setattr(_historical, "_scrub_after_commit", fail_scrub)
    rc_fail = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[hist_b.pending_id],
    )
    assert rc_fail == 1
    fail_receipt = json.loads(capsys.readouterr().out)
    (fail_entry,) = [t for t in fail_receipt["targets"] if t["kind"] == "guard_history"]
    assert fail_entry["outcome"] == "failed"
    assert fail_entry["scrub_status"] == "failed"
    assert "physical scrub failed" in fail_entry["reason"]


def test_cleanup_surfaces_unverifiable_guard_stores_and_ineligible_row_counts(
    tmp_path, monkeypatch, capsys
):
    """B2: unverifiable Guard stores and ineligible content-bearing rows are never silently hidden."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    store = PendingStore(str(db_path))
    try:
        elig = legacy(store, session="elig-s", status="consumed")
        protected = legacy(store, session="prot-s", status="consumed")
        bad_hash = legacy(store, session="hash-s", status="consumed")
        bad_id = legacy(store, session="id-s", status="consumed")
        _live = hold(store, session="live-s", ttl=600)
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_prot_b2','prot-s',1,9999999999,'active')"
            )
            db.execute(
                "UPDATE pending_requests SET request_hash='0000' WHERE pending_id=?",
                (bad_hash,),
            )
            db.execute(
                "UPDATE pending_requests SET pending_id='custom_non_tpg_id' WHERE pending_id=?",
                (bad_id,),
            )
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()

    # 1. Ineligible content-bearing rows are reported with counts & reasons (zero prompt content).
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=True) == 0
    out = capsys.readouterr().out
    assert MARKER not in out
    targets = json.loads(out)["targets"]
    eligible_ids = [t["record_id"] for t in targets if t["kind"] == "guard_history"]
    assert eligible_ids == [elig]
    (inelig,) = [t for t in targets if t["kind"] == "guard_history_ineligible"]
    assert inelig["state"] == "retained"
    assert inelig["ineligible_counts"]["protected_unsettled_session"] == 1
    assert inelig["ineligible_counts"]["hash_mismatch"] == 1
    assert inelig["ineligible_counts"]["unrecognized_id"] == 1
    assert inelig["ineligible_counts"]["active_pending"] == 1
    assert protected not in eligible_ids

    # 2. Hot rollback journal surfaces UNVERIFIABLE instead of silently skipping.
    journal = db_path.with_name("spend_guard.db-journal")
    journal.write_bytes(b"hot-journal-bytes")
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=True) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    unverif = [t for t in targets if t["kind"] == "guard_history" and t["state"] == "unverifiable"]
    assert len(unverif) == 1
    journal.unlink()

    # 3. WAL without SHM surfaces UNVERIFIABLE instead of silently skipping.
    wal = db_path.with_name("spend_guard.db-wal")
    shm = db_path.with_name("spend_guard.db-shm")
    wal.write_bytes(b"pending-wal-frame")
    shm.unlink(missing_ok=True)
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=True) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    unverif = [t for t in targets if t["kind"] == "guard_history" and t["state"] == "unverifiable"]
    assert len(unverif) == 1
    wal.unlink()

    # 4. WAL-only pending_requests table (not yet checkpointed into main DB) IS discovered.
    wal_home = tmp_path / "wal_home"
    wal_home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(wal_home))
    src_db = tmp_path / "src_wal.db"
    src_store = PendingStore(str(src_db))
    try:
        wal_key = legacy(src_store, session="wal-only", status="consumed")
    finally:
        reset_schema_cache_for_testing()
    # Keep open connection with wal_autocheckpoint=0 while copying main + wal + shm so schema stays in WAL.
    wal_db = wal_home / "spend_guard.db"
    made = tmp_path / "wal_schema_src.db"
    with closing(sqlite3.connect(made, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        with closing(sqlite3.connect(src_db)) as sdb:
            schema_sql = sdb.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='pending_requests'"
            ).fetchone()[0]
            rows = sdb.execute(
                "SELECT * FROM pending_requests WHERE pending_id=?", (wal_key,)
            ).fetchall()
            cols = [d[0] for d in sdb.execute("SELECT * FROM pending_requests LIMIT 0").description]
        conn.execute(schema_sql)
        placeholders = ",".join("?" for _ in cols)
        conn.executemany(
            f"INSERT INTO pending_requests({','.join(cols)}) VALUES ({placeholders})", rows
        )
        for suffix in ("", "-wal", "-shm"):
            src_part = made.with_name(made.name + suffix)
            if src_part.exists():
                wal_db.with_name(wal_db.name + suffix).write_bytes(src_part.read_bytes())
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=True) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    assert [t["record_id"] for t in targets if t["kind"] == "guard_history"] == [wal_key]

    # 5. UNC path passed to --guard-store is refused / unverifiable.
    rc_unc = cleanup.run_cleanup(
        apply=False,
        yes=False,
        older_than=None,
        output_json=True,
        guard_records=[wal_key],
        guard_store=r"\\example-server\share\spend_guard.db",
    )
    assert rc_unc == 2
    capsys.readouterr()


def test_cleanup_disambiguates_duplicate_guard_ids_across_active_and_legacy_stores(
    tmp_path, monkeypatch, capsys
):
    """B3: duplicate IDs across active and legacy homes require unambiguous store qualification."""
    import io
    from pathlib import Path

    from tokenpak import _interactive
    from tokenpak.cli.commands import cleanup

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy_dir = fake_home / ".tokenpak"
    canonical.mkdir(parents=True)
    legacy_dir.mkdir(parents=True)

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    active_db = canonical / "spend_guard.db"
    legacy_db = legacy_dir / "spend_guard.db"
    store = PendingStore(str(active_db))
    try:
        dup_id = legacy(store, session="split-sess", status="consumed")
        with closing(sqlite3.connect(active_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    # Simulate split-home copy containing the exact same pending_id.
    legacy_db.write_bytes(active_db.read_bytes())

    # 1. Dry-run shows BOTH stores with full paths and qualified @<path> hints.
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=False) == 0
    text_out = capsys.readouterr().out
    assert str(active_db) in text_out
    assert str(legacy_db) in text_out
    assert f"--guard-record={dup_id}@{legacy_db}" in text_out

    # 2. Unqualified --guard-record=<dup_id> is refused with an explicit ambiguity error.
    rc_ambig = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[dup_id],
    )
    assert rc_ambig == 2
    err_msg = json.loads(capsys.readouterr().err)["error"]
    assert "matches multiple stores" in err_msg
    assert str(active_db) in err_msg and str(legacy_db) in err_msg

    # 3. Missing ID alongside a valid ID is refused per-ID (no aggregate count bug).
    rc_missing = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[f"{dup_id}@{legacy_db}", "tpg_0000000000000000"],
    )
    assert rc_missing == 2
    capsys.readouterr()

    # 4. Qualified <id>@<legacy_db> disposes ONLY legacy_db, leaving active_db intact.
    rc_legacy = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[f"{dup_id}@{legacy_db}"],
    )
    assert rc_legacy == 0
    receipt_legacy = json.loads(capsys.readouterr().out)
    assert len(receipt_legacy["targets"]) == 1
    assert Path(receipt_legacy["targets"][0]["path"]) == legacy_db
    assert receipt_legacy["targets"][0]["outcome"] == "done"

    check_active = PendingStore(str(active_db))
    check_legacy = PendingStore(str(legacy_db))
    try:
        assert check_active.get_by_id(dup_id).raw_request_blob == question()
        check_removed(check_legacy, dup_id)
    finally:
        reset_schema_cache_for_testing()

    # 5. Interactive confirmation with --guard-store names the exact database path.
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    rc_active = cleanup.run_cleanup(
        apply=True,
        yes=False,
        older_than=None,
        output_json=False,
        guard_records=[dup_id],
        guard_store=str(active_db),
    )
    assert rc_active == 0
    confirm_out = capsys.readouterr().out
    assert str(active_db) in confirm_out
    check_active2 = PendingStore(str(active_db))
    try:
        check_removed(check_active2, dup_id)
    finally:
        reset_schema_cache_for_testing()


def test_downgrade_empty_expired_blob_cannot_match_approval_turn():
    """Empty blob from erased expired rows never matches a real user reply turn or directive."""
    from tokenpak.proxy.tokenpak_guard.intent import Intent, approval_turn, parse_intent

    empty_turn = approval_turn(b"")
    assert empty_turn != approval_turn(question())
    assert empty_turn != approval_turn(question("yes"))
    assert empty_turn != approval_turn(question("continue"))
    assert parse_intent(b"") == Intent.AMBIGUOUS


def test_cleanup_hints_and_retry_commands_preserve_custom_store_and_unverifiable_peer_refusal(
    tmp_path, monkeypatch, capsys
):
    """M2/R2-B2: hints & retry commands keep --guard-store; unverifiable peer blocks unqualified ID."""
    from pathlib import Path

    from tokenpak.cli.commands import cleanup

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy_dir = fake_home / ".tokenpak"
    custom_dir = tmp_path / "custom dir"
    canonical.mkdir(parents=True)
    legacy_dir.mkdir(parents=True)
    custom_dir.mkdir(parents=True)

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    default_db = canonical / "spend_guard.db"
    custom_db = custom_dir / "alt_guard.db"
    store = PendingStore(str(default_db))
    try:
        dup_id = legacy(store, session="custom-s", status="consumed")
        with closing(sqlite3.connect(default_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    custom_db.write_bytes(default_db.read_bytes())

    # 1. Dry-run with explicit --guard-store=<custom> MUST preserve --guard-store in "To do this:".
    assert (
        cleanup.run_cleanup(
            apply=False,
            yes=False,
            older_than=None,
            output_json=False,
            guard_records=[dup_id],
            guard_store=str(custom_db),
        )
        == 0
    )
    dry_store_out = capsys.readouterr().out
    assert "--guard-store=" in dry_store_out
    assert str(custom_db) in dry_store_out
    assert f"--guard-record={dup_id}" in dry_store_out

    # 2. Dry-run with ID@custom MUST preserve @custom in "To do this:".
    assert (
        cleanup.run_cleanup(
            apply=False,
            yes=False,
            older_than=None,
            output_json=False,
            guard_records=[f"{dup_id}@{custom_db}"],
        )
        == 0
    )
    dry_at_out = capsys.readouterr().out
    assert f"{dup_id}@{custom_db}" in dry_at_out

    # 3. Dry-run --scrub-guard --guard-store=<custom> MUST preserve --guard-store.
    assert (
        cleanup.run_cleanup(
            apply=False,
            yes=False,
            older_than=None,
            output_json=False,
            scrub_guard=True,
            guard_store=str(custom_db),
        )
        == 0
    )
    dry_scrub_out = capsys.readouterr().out
    assert "--scrub-guard --guard-store=" in dry_scrub_out
    assert str(custom_db) in dry_scrub_out

    # 4. Partial scrub on custom store MUST emit retry command with --guard-store=<custom>!
    with closing(sqlite3.connect(custom_db)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM pending_requests").fetchall()
        rc_partial = cleanup.run_cleanup(
            apply=True,
            yes=True,
            older_than=None,
            output_json=False,
            guard_records=[dup_id],
            guard_store=str(custom_db),
        )
        assert rc_partial == 1
        partial_out = capsys.readouterr().out
        assert "--scrub-guard --apply --yes --guard-store=" in partial_out
        assert str(custom_db) in partial_out

    # Verify default_db was completely untouched while custom_db was logically disposed.
    check_def = PendingStore(str(default_db))
    check_cust = PendingStore(str(custom_db))
    try:
        assert check_def.get_by_id(dup_id).raw_request_blob == question()
        check_removed(check_cust, dup_id)
    finally:
        reset_schema_cache_for_testing()

    # 5. Unverifiable peer store in legacy home MUST refuse unqualified --guard-record=ID!
    legacy_db = legacy_dir / "spend_guard.db"
    legacy_db.write_bytes(default_db.read_bytes())
    legacy_db.with_name("spend_guard.db-journal").write_bytes(b"hot-journal")

    # Plain dry-run qualifies hint because peer store is unverifiable.
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=False) == 0
    plain_out = capsys.readouterr().out
    assert f"--guard-record={cleanup._quote_cli(f'{dup_id}@{default_db}')}" in plain_out

    # Unqualified selection is refused with exit 2.
    rc_unverif = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[dup_id],
    )
    assert rc_unverif == 2
    err_unverif = json.loads(capsys.readouterr().err)["error"]
    assert "could not be verified" in err_unverif
    assert str(legacy_db) in err_unverif


def test_scrub_guard_rejects_unrelated_db_and_preserves_rowid_with_nonzero_exit(
    tmp_path, monkeypatch, capsys
):
    """R2-B1: --scrub-guard validates Guard schema/identity before VACUUM and exits 1 on failure."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    unrelated = tmp_path / "unrelated.db"
    with closing(sqlite3.connect(unrelated)) as db, db:
        db.execute("CREATE TABLE pending_requests (id INTEGER, note TEXT)")
        db.execute("CREATE TABLE notes (text TEXT)")
        db.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-my-rowid')")

    # 1. Direct _historical.scrub refuses unrelated DB and preserves rowid 42.
    with pytest.raises(OSError):
        _historical.scrub(unrelated)
    with closing(sqlite3.connect(unrelated)) as db:
        assert db.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]

    # 2. CLI --scrub-guard --apply --guard-store=unrelated exits 1 without rewriting DB.
    rc = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        scrub_guard=True,
        guard_store=str(unrelated),
    )
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    assert len(receipt["targets"]) == 1
    assert receipt["targets"][0]["state"] == "unverifiable"
    assert receipt["targets"][0]["outcome"] == ""
    with closing(sqlite3.connect(unrelated)) as db:
        assert db.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]

    # 3. Direct scrub with mismatched expected_identity refuses even a valid Guard DB.
    valid_db = home / "spend_guard.db"
    store = PendingStore(str(valid_db))
    try:
        hold(store, session="s-id", ttl=600)
    finally:
        reset_schema_cache_for_testing()
    with pytest.raises(OSError):
        _historical.scrub(valid_db, expected_identity=("wrong", 0, 0))


def test_historical_inspect_does_not_materialize_oversized_blob(tmp_path):
    """P2: inspect() checks blob length in SQL so blobs above its limit never materialize in Python RAM."""
    import tracemalloc

    db_path = tmp_path / "oversized_guard.db"
    store = PendingStore(str(db_path))
    try:
        key = legacy(store, session="huge-s", status="consumed")
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "UPDATE pending_requests SET raw_request_blob = zeroblob(?) WHERE pending_id = ?",
                (_historical._LIMIT + 1024 * 1024, key),
            )
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()

    tracemalloc.start()
    try:
        report = _historical.inspect(db_path)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert report.eligible == {}
    assert report.ineligible_counts == {"oversized_blob": 1}
    assert peak < 4 * 1024 * 1024, f"oversized blob materialized in Python memory ({peak} bytes)"


def test_cleanup_discovers_yaml_configured_guard_db_and_refuses_duplicate_with_default(
    tmp_path, monkeypatch, capsys
):
    """R3-B1: cleanup discovers YAML audit_db_path (including relative) and refuses duplicate IDs."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader

    home = tmp_path / "home"
    home.mkdir()
    yaml_db = tmp_path / "yaml_guard.db"
    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {yaml_db.as_posix()}\n", encoding="utf-8")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    store = PendingStore(str(yaml_db))
    try:
        yaml_id = legacy(store, session="yaml-only", status="consumed")
        with closing(sqlite3.connect(yaml_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()

    # 1. YAML-only Guard DB (no default spend_guard.db) is discovered and scrubbed by --scrub-guard.
    rc_scrub = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, scrub_guard=True
    )
    assert rc_scrub == 0
    scrub_receipt = json.loads(capsys.readouterr().out)
    assert len(scrub_receipt["targets"]) == 1
    assert scrub_receipt["targets"][0]["path"] == str(yaml_db)
    assert scrub_receipt["targets"][0]["outcome"] == "done"

    # Relative YAML audit_db_path resolves identically to runtime (relative to cwd).
    monkeypatch.chdir(tmp_path)
    cfg.write_text("spend_guard:\n  audit_db_path: yaml_guard.db\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_config", None)
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=True) == 0
    rel_targets = [
        t for t in json.loads(capsys.readouterr().out)["targets"] if t["kind"] == "guard_history"
    ]
    assert len(rel_targets) == 1 and rel_targets[0]["record_id"] == yaml_id

    # 2. Duplicate ID across YAML-configured DB and default DB refuses unqualified selection (exit 2).
    default_db = home / "spend_guard.db"
    default_db.write_bytes(yaml_db.read_bytes())
    rc_dup = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, guard_records=[yaml_id]
    )
    assert rc_dup == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert "matches multiple stores" in err
    assert str(yaml_db) in err and str(default_db) in err


def test_cleanup_preserves_explicit_store_qualification_for_env_store_and_listing_mode(
    tmp_path, monkeypatch, capsys
):
    """R3-B2 & Claude F1: explicit ID@STORE and --guard-store listing always keep store qualifiers."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    env_db = tmp_path / "env_guard.db"
    custom_db = tmp_path / "custom dir" / "copy_guard.db"
    custom_db.parent.mkdir()

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(env_db))
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    store = PendingStore(str(env_db))
    try:
        rec_id = legacy(store, session="env-s", status="consumed")
        with closing(sqlite3.connect(env_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    custom_db.write_bytes(env_db.read_bytes())

    # 1. Explicit ID@env_db matching sole env-configured store MUST keep @env_db in "To do this:".
    assert (
        cleanup.run_cleanup(
            apply=False,
            yes=False,
            older_than=None,
            output_json=False,
            guard_records=[f"{rec_id}@{env_db}"],
        )
        == 0
    )
    out_env = capsys.readouterr().out
    assert f"--guard-record={cleanup._quote_cli(f'{rec_id}@{env_db}')}" in out_env

    # 2. Listing mode with --guard-store=custom_db (no --guard-record) keeps store qualifier per row.
    assert (
        cleanup.run_cleanup(
            apply=False,
            yes=False,
            older_than=None,
            output_json=False,
            guard_store=str(custom_db),
        )
        == 0
    )
    out_list = capsys.readouterr().out
    assert f"--guard-record={cleanup._quote_cli(f'{rec_id}@{custom_db}')}" in out_list


def test_scrub_guard_exits_nonzero_when_default_store_is_busy_and_rejects_mixed_tables(
    tmp_path, monkeypatch, capsys
):
    """Claude F2 & Codex P2: BUSY default scrub exits 1; mixed-table DB refuses VACUUM."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)

    # 1. BUSY default store returns exit 1 on --scrub-guard --apply.
    default_db = home / "spend_guard.db"
    store = PendingStore(str(default_db))
    try:
        hold(store, session="busy-s", ttl=600)
    finally:
        reset_schema_cache_for_testing()

    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: "the proxy runs (PID 999)")
    rc_busy = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, scrub_guard=True
    )
    assert rc_busy == 1
    busy_receipt = json.loads(capsys.readouterr().out)
    assert busy_receipt["targets"][0]["state"] == "busy"

    # 2. Valid Guard schema PLUS an unrelated user table must be rejected before VACUUM.
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    mixed_db = tmp_path / "mixed_guard.db"
    mstore = PendingStore(str(mixed_db))
    try:
        hold(mstore, session="mixed-s", ttl=600)
    finally:
        reset_schema_cache_for_testing()
    with closing(sqlite3.connect(mixed_db)) as db, db:
        db.execute("CREATE TABLE unrelated_notes (text TEXT)")
        db.execute("INSERT INTO unrelated_notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    with pytest.raises(OSError):
        _historical.scrub(mixed_db)
    rc_mixed = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        scrub_guard=True,
        guard_store=str(mixed_db),
    )
    assert rc_mixed == 1
    mixed_receipt = json.loads(capsys.readouterr().out)
    assert mixed_receipt["targets"][0]["state"] == "unverifiable"
    with closing(sqlite3.connect(mixed_db)) as db:
        assert db.execute("SELECT rowid, text FROM unrelated_notes").fetchall() == [
            (42, "keep-my-rowid")
        ]


def test_cleanup_matches_runtime_on_conflicting_dotted_and_nested_yaml_guard_config(
    tmp_path, monkeypatch, capsys
):
    """R4-B1: cleanup uses runtime Guard config normalization for conflicting dotted/nested YAML."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.proxy.tokenpak_guard import policy as guard_policy
    from tokenpak.security.retention_policy import resolve_configured_guard_db_path

    home = tmp_path / "home"
    home.mkdir()
    main_db = tmp_path / "main.db"
    secondary_db = tmp_path / "secondary.db"
    cfg = home / "config.yaml"
    cfg.write_text(
        f"tokenpak_guard.audit_db_path: {secondary_db.as_posix()}\n"
        f"spend_guard:\n"
        f"  audit_db_path: {main_db.as_posix()}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    store = PendingStore(str(main_db))
    try:
        rec_id = legacy(store, session="conflict-s", status="consumed")
        with closing(sqlite3.connect(main_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    secondary_db.write_bytes(main_db.read_bytes())

    # Runtime and shared policy/cleanup resolver agree on main.db (ignoring dotted top-level key).
    assert Path(guard_policy.load_config().audit_db_path) == main_db
    resolved_path, source = resolve_configured_guard_db_path()
    assert resolved_path == main_db and source == "config"

    # Unqualified disposal targets active main.db and leaves secondary.db untouched.
    rc = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, guard_records=[rec_id]
    )
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert len(receipt["targets"]) == 1
    assert Path(receipt["targets"][0]["path"]) == main_db
    assert receipt["targets"][0]["outcome"] == "done"

    check_main = PendingStore(str(main_db))
    check_sec = PendingStore(str(secondary_db))
    try:
        check_removed(check_main, rec_id)
        assert check_sec.get_by_id(rec_id).raw_request_blob == question()
    finally:
        reset_schema_cache_for_testing()

    # Nested canonical tokenpak_guard wins over nested spend_guard (matching runtime).
    cfg.write_text(
        f"spend_guard:\n  audit_db_path: {main_db.as_posix()}\n"
        f"tokenpak_guard:\n  audit_db_path: {secondary_db.as_posix()}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_config", None)
    assert Path(guard_policy.load_config().audit_db_path) == secondary_db
    assert resolve_configured_guard_db_path() == (secondary_db, "config")


def test_ordinary_cleanup_apply_refuses_to_vacuum_mixed_guard_database(
    tmp_path, monkeypatch, capsys
):
    """P2-1: ordinary cleanup --apply skips VACUUM on a mixed Guard DB, preserving unrelated rowids."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    store = PendingStore(str(db_path))
    try:
        hold(store, session="mixed-apply", ttl=600)
    finally:
        reset_schema_cache_for_testing()

    # Add unrelated table with rowid 42 and > 3 MiB free space so ordinary cleanup wants to VACUUM.
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.execute("CREATE TABLE unrelated_notes (text TEXT)")
        db.execute("INSERT INTO unrelated_notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        db.execute("CREATE TABLE filler (blob BLOB)")
        db.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        db.execute("DROP TABLE filler")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    (db_target,) = [t for t in receipt["targets"] if t["kind"] == "database"]
    assert db_target["outcome"] == "failed"
    assert "unrelated tables" in db_target["reason"]
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT rowid, text FROM unrelated_notes").fetchall() == [
            (42, "keep-my-rowid")
        ]


def test_windows_cli_quoting_uses_single_quotes_for_dollar_and_quotes(monkeypatch):
    """P2-2/R5-B4: platform-independent unit check for Windows single-quote literal escaping."""
    from tokenpak.cli.commands import cleanup

    monkeypatch.setattr(cleanup.os, "name", "nt")
    dollar_path = r"C:\$archive\my dir\it's.db"
    assert cleanup._quote_cli(dollar_path) == r"'C:\$archive\my dir\it''s.db'"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell subprocess check")
def test_windows_powershell_round_trips_quoted_guard_store_literally():
    """P2-2/R5-B4: real PowerShell parses single-quoted store paths without expanding $vars."""
    from tokenpak.cli.commands import cleanup

    dollar_path = r"C:\$archive\my dir\it's.db"
    quoted = cleanup._quote_cli(dollar_path)
    env = {**os.environ, "archive": "EXPANDED_WRONG"}
    cmd = f'{sys.executable} -c "import sys; print(sys.argv[1])" --guard-store={quoted}'
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", cmd],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == f"--guard-store={dollar_path}"


def test_explicit_guard_store_permission_error_returns_structured_refusal(
    tmp_path, monkeypatch, capsys
):
    """P2-3: inaccessible --guard-store returns structured JSON/text refusal (exit 2), not traceback."""
    from tokenpak.cli.commands import cleanup

    inaccessible = tmp_path / "locked_dir" / "spend_guard.db"
    real_exists = Path.exists

    def deny_exists(self: Path) -> bool:
        if self == inaccessible:
            raise PermissionError("Access is denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", deny_exists)

    for kwargs in (
        {"apply": False, "guard_store": str(inaccessible)},
        {
            "apply": False,
            "guard_records": ["tpg_0123456789abcdef"],
            "guard_store": str(inaccessible),
        },
        {"apply": False, "scrub_guard": True, "guard_store": str(inaccessible)},
    ):
        # JSON mode produces valid JSON error object and exit 2.
        rc_json = cleanup.run_cleanup(yes=False, older_than=None, output_json=True, **kwargs)
        assert rc_json == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        parsed = json.loads(captured.err)
        assert "could not be accessed" in parsed["error"]

        # Text mode produces clean refusal and exit 2.
        rc_txt = cleanup.run_cleanup(yes=False, older_than=None, output_json=False, **kwargs)
        assert rc_txt == 2
        assert "could not be accessed" in capsys.readouterr().err


def test_cleanup_preserves_yaml_audit_db_path_whitespace_matching_runtime(
    tmp_path, monkeypatch, capsys
):
    """R5-B3: cleanup preserves leading/trailing whitespace in YAML audit_db_path like runtime."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.proxy.tokenpak_guard import policy as guard_policy
    from tokenpak.security.retention_policy import resolve_configured_guard_db_path

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    spaced_db = tmp_path / " active.db"
    stripped_db = tmp_path / "active.db"
    cfg = home / "config.yaml"
    cfg.write_text("spend_guard:\n  audit_db_path: ' active.db'\n", encoding="utf-8")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    store = PendingStore(str(spaced_db))
    try:
        rec_id = legacy(store, session="ws-s", status="consumed")
        with closing(sqlite3.connect(spaced_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    stripped_db.write_bytes(spaced_db.read_bytes())

    assert (
        Path(os.path.expanduser(guard_policy.load_config().audit_db_path)).absolute() == spaced_db
    )
    assert resolve_configured_guard_db_path() == (spaced_db, "config")

    rc = cleanup.run_cleanup(
        apply=True, yes=True, older_than=None, output_json=True, guard_records=[rec_id]
    )
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert len(receipt["targets"]) == 1
    assert Path(receipt["targets"][0]["path"]) == spaced_db
    assert receipt["targets"][0]["outcome"] == "done"

    check_spaced = PendingStore(str(spaced_db))
    check_stripped = PendingStore(str(stripped_db))
    try:
        check_removed(check_spaced, rec_id)
        assert check_stripped.get_by_id(rec_id).raw_request_blob == question()
    finally:
        reset_schema_cache_for_testing()


def test_ordinary_cleanup_and_scrub_reject_unrelated_companion_table_schema(
    tmp_path, monkeypatch, capsys
):
    """P2-2: an unrelated table reusing a Guard table name (context_approvals(memo)) blocks VACUUM."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    store = PendingStore(str(db_path))
    try:
        hold(store, session="fake-companion", ttl=600)
    finally:
        reset_schema_cache_for_testing()

    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        db.execute("CREATE TABLE context_approvals (memo TEXT)")
        db.execute("INSERT INTO context_approvals(rowid, memo) VALUES (42, 'keep-my-rowid')")
        db.execute("CREATE TABLE filler (blob BLOB)")
        db.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        db.execute("DROP TABLE filler")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # Ordinary cleanup --apply refuses to VACUUM and preserves rowid 42.
    rc_apply = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_apply == 1
    receipt = json.loads(capsys.readouterr().out)
    (db_target,) = [t for t in receipt["targets"] if t["kind"] == "database"]
    assert db_target["outcome"] == "failed"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT rowid, memo FROM context_approvals").fetchall() == [
            (42, "keep-my-rowid")
        ]

    # Explicit --scrub-guard --apply also refuses and preserves rowid 42.
    rc_scrub = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        scrub_guard=True,
        guard_store=str(db_path),
    )
    assert rc_scrub == 1
    capsys.readouterr()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT rowid, memo FROM context_approvals").fetchall() == [
            (42, "keep-my-rowid")
        ]


def test_whitespace_guard_record_at_store_and_ordinary_cleanup_env_override(
    tmp_path, monkeypatch, capsys
):
    """R6-B3: preserve literal whitespace in ID@STORE selection and ordinary Guard env override."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # Part A: --guard-record='ID@ active.db' disposes ONLY ' active.db', never 'active.db'.
    spaced_db = tmp_path / " active.db"
    stripped_db = tmp_path / "active.db"
    store = PendingStore(str(spaced_db))
    try:
        rec_id = legacy(store, session="ws-at", status="consumed")
        with closing(sqlite3.connect(spaced_db)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()
    stripped_db.write_bytes(spaced_db.read_bytes())

    rc_at = cleanup.run_cleanup(
        apply=True,
        yes=True,
        older_than=None,
        output_json=True,
        guard_records=[f"{rec_id}@ active.db"],
    )
    assert rc_at == 0
    receipt = json.loads(capsys.readouterr().out)
    assert len(receipt["targets"]) == 1
    assert Path(receipt["targets"][0]["path"]) == spaced_db
    assert receipt["targets"][0]["outcome"] == "done"

    check_spaced = PendingStore(str(spaced_db))
    check_stripped = PendingStore(str(stripped_db))
    try:
        check_removed(check_spaced, rec_id)
        assert check_stripped.get_by_id(rec_id).raw_request_blob == question()
    finally:
        reset_schema_cache_for_testing()

    # Part B: Ordinary cleanup --apply with whitespace-prefixed TOKENPAK_GUARD_AUDIT_DB never strips to wrong DB.
    spaced_guard = tmp_path / " active_guard.db"
    wrong_db = tmp_path / "active_guard.db"
    gstore = PendingStore(str(spaced_guard))
    try:
        hold(gstore, session="ws-env", ttl=600)
    finally:
        reset_schema_cache_for_testing()

    with closing(sqlite3.connect(wrong_db, isolation_level=None)) as db:
        db.execute("CREATE TABLE notes (memo TEXT)")
        db.execute("INSERT INTO notes(rowid, memo) VALUES (42, 'do-not-vacuum')")
        db.execute("CREATE TABLE filler (blob BLOB)")
        db.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        db.execute("DROP TABLE filler")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", " active_guard.db")
    rc_ord = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_ord == 0
    capsys.readouterr()
    with closing(sqlite3.connect(wrong_db)) as db:
        assert db.execute("SELECT rowid, memo FROM notes").fetchall() == [(42, "do-not-vacuum")]


def test_ordinary_cleanup_rejects_companion_table_mismatch_without_pending_requests(
    tmp_path, monkeypatch, capsys
):
    """R6-B4: Guard store with spend_guard_audit + unrelated context_approvals(memo) refuses VACUUM."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle
    from tokenpak.proxy.tokenpak_guard import audit

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    db_path = home / "spend_guard.db"
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        audit._ensure_schema(db)
        db.execute("CREATE TABLE context_approvals (memo TEXT)")
        db.execute("INSERT INTO context_approvals(rowid, memo) VALUES (42, 'keep-my-rowid')")
        db.execute("CREATE TABLE filler (blob BLOB)")
        db.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        db.execute("DROP TABLE filler")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # Confirm pending_requests is genuinely absent.
    with closing(sqlite3.connect(db_path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "spend_guard_audit" in tables
        assert "pending_requests" not in tables

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    (db_target,) = [t for t in receipt["targets"] if t["kind"] == "database"]
    assert db_target["outcome"] == "failed"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT rowid, memo FROM context_approvals").fetchall() == [
            (42, "keep-my-rowid")
        ]


def test_ordinary_monitor_and_guard_dry_run_previews_preserve_shm_bytes(
    tmp_path, monkeypatch, capsys
):
    """P2: ordinary monitor and Guard dry-run previews leave .db, -wal, and -shm 100% byte-identical."""
    import hashlib
    import shutil

    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # 1. WAL+SHM monitor.db with old rows in WAL.
    mon_src = tmp_path / "mon_src.db"
    mon_db = home / "monitor.db"
    with closing(sqlite3.connect(mon_src, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2001-01-01T00:00:00')")
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{mon_src}{suffix}", f"{mon_db}{suffix}")

    # 2. WAL+SHM spend_guard.db with eligible legacy record in WAL.
    guard_src = tmp_path / "guard_src.db"
    guard_db = home / "spend_guard.db"
    src_store = PendingStore(str(guard_src))
    try:
        rec_id = legacy(src_store, session="shm-guard", status="consumed")
    finally:
        reset_schema_cache_for_testing()
    with closing(sqlite3.connect(guard_src, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "UPDATE pending_requests SET status='discarded' WHERE pending_id=?",
            (rec_id,),
        )
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{guard_src}{suffix}", f"{guard_db}{suffix}")

    tracked = [
        Path(f"{base}{suffix}") for base in (mon_db, guard_db) for suffix in ("", "-wal", "-shm")
    ]
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}

    # Run ordinary dry-run cleanup (exercises ledger_file, look_at_old_rows, _historical.inspect).
    rc = cleanup.run_cleanup(apply=False, yes=False, older_than="30d", output_json=True)
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    kinds = {t["kind"] for t in receipt["targets"]}
    assert "ledger_rows" in kinds
    assert "guard_history" in kinds

    # Also invoke _historical.preview and _cleanup_plan.look_at_old_rows directly.
    assert rec_id in _historical.preview(guard_db)
    assert _cleanup_plan.look_at_old_rows(mon_db, "2020-01-01", None).count == 1

    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    assert after == before, "ordinary dry-run preview mutated source .db, -wal, or -shm bytes"


def test_oversized_wal_unrelated_monitor_candidate_is_never_vacuumed(tmp_path, monkeypatch, capsys):
    """R7-B2: an oversized WAL-backed unrelated SQLite DB preceding monitor.db is never vacuumed."""
    import hashlib
    import shutil

    from tokenpak import _paths
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    valid_mon = home / "monitor.db"
    with closing(sqlite3.connect(valid_mon, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")

    # Build an oversized (via threshold) WAL+SHM unrelated notes DB with rowid=42 and 3 MiB free space.
    notes_src = tmp_path / "notes_src.db"
    notes_db = tmp_path / "notes.db"
    with closing(sqlite3.connect(notes_src, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (99, 'wal-note')")
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{notes_src}{suffix}", f"{notes_db}{suffix}")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_DB", str(notes_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    monkeypatch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)

    # Operational resolution skips notes.db (no requests table) and selects valid monitor.db.
    assert _paths.monitor_db("read") == valid_mon
    assert _cleanup_plan.ledger_file() is None

    before = {
        suffix: hashlib.sha256(Path(f"{notes_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    notes_targets = [t for t in receipt["targets"] if Path(t["path"]) == notes_db]
    assert notes_targets and all(t["state"] == "unverifiable" for t in notes_targets)
    after = {
        suffix: hashlib.sha256(Path(f"{notes_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    assert after == before

    # Defense-in-depth: direct tidy_database() on notes_db also refuses compaction and preserves rowid 42.
    deleted, freed, problem = _cleanup_plan.tidy_database(notes_db)
    assert deleted == 0 and freed == 0
    assert "missing requests table" in problem
    with closing(sqlite3.connect(notes_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes ORDER BY rowid").fetchall() == [
            (42, "keep-my-rowid"),
            (99, "wal-note"),
        ]


def test_configured_guard_db_without_guard_tables_refuses_vacuum(tmp_path, monkeypatch, capsys):
    """R7-B3: YAML- or env-configured Guard DB with zero recognized Guard tables is never vacuumed."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    notes_db = tmp_path / "notes.db"
    with closing(sqlite3.connect(notes_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # 1. YAML-configured audit_db_path pointing to notes.db.
    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {notes_db.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)

    rc_yaml = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_yaml == 1
    receipt_yaml = json.loads(capsys.readouterr().out)
    (yaml_target,) = [t for t in receipt_yaml["targets"] if Path(t["path"]) == notes_db]
    assert yaml_target["outcome"] == "failed"
    assert "no Guard tables" in yaml_target["reason"]
    with closing(sqlite3.connect(notes_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]

    # 2. Env-configured TOKENPAK_GUARD_AUDIT_DB pointing to notes.db.
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(notes_db))
    rc_env = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_env == 1
    receipt_env = json.loads(capsys.readouterr().out)
    (env_target,) = [t for t in receipt_env["targets"] if Path(t["path"]) == notes_db]
    assert env_target["outcome"] == "failed"
    assert "no Guard tables" in env_target["reason"]
    with closing(sqlite3.connect(notes_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]


def test_guard_preview_avoids_temp_copies_when_quiescent_and_wipes_staged_wal_copies(
    tmp_path, monkeypatch
):
    """R8-P1 & R8-P2: quiescent/0-byte WAL creates zero temp copies; WAL preview zero-wipes pinned WAL fd."""
    import os
    import shutil

    from tokenpak import _paths
    from tokenpak.core.runtime import _cleanup_plan

    # 1. Quiescent DB (absent -wal AND 0-byte -wal) -> ZERO TemporaryDirectory calls in preview OR preflight.
    db_clean = tmp_path / "quiescent.db"
    store = PendingStore(str(db_clean))
    try:
        rec_id = legacy(store, session="quiescent-s", status="consumed")
        with closing(sqlite3.connect(db_clean)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        reset_schema_cache_for_testing()

    tempdir_calls: list[Path] = []
    real_tempdir = _paths.tempfile.TemporaryDirectory

    class SpyTemporaryDirectory(real_tempdir):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            tempdir_calls.append(Path(self.name))

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", SpyTemporaryDirectory)

    # Absent -wal: zero temp copies for both _historical.preview and _cleanup_plan preflight.
    db_clean.with_name("quiescent.db-wal").unlink(missing_ok=True)
    db_clean.with_name("quiescent.db-shm").unlink(missing_ok=True)
    assert rec_id in _historical.preview(db_clean)
    assert (
        _cleanup_plan._schema_problem_without_a_change(
            db_clean, is_ledger=False, is_configured_guard=True
        )
        == ""
    )
    assert tempdir_calls == [], "absent-WAL preview/preflight must not copy to temp disk"

    # 0-byte -wal (with -shm): STILL zero temp copies for both _historical.preview and _cleanup_plan preflight!
    db_clean.with_name("quiescent.db-wal").write_bytes(b"")
    db_clean.with_name("quiescent.db-shm").write_bytes(b"")
    assert rec_id in _historical.preview(db_clean)
    assert (
        _cleanup_plan._schema_problem_without_a_change(
            db_clean, is_ledger=False, is_configured_guard=True
        )
        == ""
    )
    assert tempdir_calls == [], "0-byte-WAL preview/preflight must not copy to temp disk"

    # 2. Active uncheckpointed WAL -> verify pinned WAL fd actually contains marker BEFORE wipe and ALL zeros AFTER!
    wal_src = tmp_path / "wal_src.db"
    wal_db = tmp_path / "active_wal.db"
    wal_store = PendingStore(str(wal_src))
    try:
        wal_id = legacy(wal_store, session="wal-priv-sentinel-r8p1", status="consumed")
    finally:
        reset_schema_cache_for_testing()
    with closing(sqlite3.connect(wal_src, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE pending_requests SET status='discarded' WHERE pending_id=?", (wal_id,))
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{wal_src}{suffix}", f"{wal_db}{suffix}")

    marker = b"wal-priv-sentinel-r8p1"
    assert marker in wal_db.with_name("active_wal.db-wal").read_bytes()

    wiped_records: list[tuple[str, int, bool, bool]] = []
    real_wipe = _paths._wipe_open_handle

    def spy_wipe(handle, *, min_size: int = 0) -> None:
        handle.seek(0)
        before_bytes = handle.read()
        had_marker = marker in before_bytes
        real_wipe(handle, min_size=min_size)
        handle.seek(0)
        after_bytes = handle.read()
        expected_len = max(min_size, os.fstat(handle.fileno()).st_size)
        all_zero = len(after_bytes) == expected_len and after_bytes == (b"\x00" * expected_len)
        wiped_records.append((str(getattr(handle, "name", "")), expected_len, had_marker, all_zero))

    monkeypatch.setattr(_paths, "_wipe_open_handle", spy_wipe)

    assert wal_id in _historical.preview(wal_db)
    assert len(tempdir_calls) == 1
    assert not tempdir_calls[0].exists(), "staged temp directory was left behind"
    assert not _historical._ACTIVE_STAGED_DIRS

    wal_wipes = [r for r in wiped_records if r[0].endswith("-wal")]
    assert wal_wipes, f"expected pinned -wal handle to be zero-wiped, saw: {wiped_records}"
    assert any(had_marker and all_zero for _name, _sz, had_marker, all_zero in wal_wipes), (
        f"staged -wal handle must contain marker before wipe and all zeros after: {wal_wipes}"
    )
    assert all(all_zero for _name, _sz, _had, all_zero in wiped_records)


@pytest.mark.parametrize("kind", ["view", "trigger"])
def test_view_or_trigger_named_requests_never_triggers_ledger_discovery_or_vacuum(
    tmp_path, monkeypatch, capsys, kind
):
    """R8-B2: a SQLite VIEW or TRIGGER named 'requests' is never mistaken for the monitor ledger."""
    from tokenpak import _paths
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    valid_mon = home / "monitor.db"
    with closing(sqlite3.connect(valid_mon, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")

    fake_db = tmp_path / f"fake_{kind}.db"
    with closing(sqlite3.connect(fake_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        if kind == "view":
            conn.execute("CREATE VIEW requests AS SELECT text AS timestamp FROM notes")
        else:
            conn.execute("CREATE TRIGGER requests AFTER INSERT ON notes BEGIN SELECT 1; END")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_DB", str(fake_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # Discovery matches operational monitor_db: skips fake_db and selects valid_mon.
    assert _paths.monitor_db("read") == valid_mon
    assert _cleanup_plan.ledger_file() == valid_mon

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 0
    capsys.readouterr()
    with closing(sqlite3.connect(fake_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]

    # Defense-in-depth: direct tidy_database() on fake_db also rejects it (not a table!).
    deleted, freed, problem = _cleanup_plan.tidy_database(fake_db)
    assert deleted == 0 and freed == 0
    assert "missing requests table" in problem
    with closing(sqlite3.connect(fake_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]


@pytest.mark.parametrize("mutation", ["changed", "deleted", "corrupted"])
def test_guard_config_changed_or_unavailable_between_plan_and_apply_refuses_vacuum(
    tmp_path, monkeypatch, capsys, mutation
):
    """R8-B3: mutating, deleting, or corrupting YAML between plan and apply never bypasses Guard verification."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    home.mkdir()
    notes_db = tmp_path / "notes.db"
    other_db = tmp_path / "other_guard.db"
    with closing(sqlite3.connect(notes_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-my-rowid')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {notes_db.as_posix()}\n", encoding="utf-8")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    real_do = cleanup._do

    def mutate_config_then_do(targets, first_day, stop):
        if mutation == "changed":
            cfg.write_text(
                f"spend_guard:\n  audit_db_path: {other_db.as_posix()}\n", encoding="utf-8"
            )
        elif mutation == "deleted":
            cfg.unlink()
        else:
            cfg.write_text("spend_guard: [unclosed\n", encoding="utf-8")
        config_loader._config = None
        return real_do(targets, first_day, stop)

    monkeypatch.setattr(cleanup, "_do", mutate_config_then_do)

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    (target,) = [t for t in receipt["targets"] if Path(t["path"]) == notes_db]
    assert target["outcome"] == "failed"
    assert ("changed since planning" in target["reason"]) or (
        "became unavailable" in target["reason"]
    )
    with closing(sqlite3.connect(notes_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]

    # Direct tidy_database() call even after YAML changed/deleted/corrupted still refuses!
    deleted, freed, problem = _cleanup_plan.tidy_database(notes_db)
    assert deleted == 0 and freed == 0
    if mutation == "corrupted":
        assert "is unavailable" in problem
    else:
        assert "no Guard tables" in problem
    with closing(sqlite3.connect(notes_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-my-rowid")]


def test_overlapping_configured_guard_and_journal_or_ledger_enforces_guard_verification(
    tmp_path, monkeypatch, capsys
):
    """R9-B1: deduplication merges all roles so Guard verification applies even when Guard overlaps journal or ledger."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    (home / "companion").mkdir(parents=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    cfg = home / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))

    # Part A: Configured Guard overlaps companion/journal.db (zero Guard tables).
    journal_db = home / "companion" / "journal.db"
    with closing(sqlite3.connect(journal_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-journal')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    cfg.write_text(f"spend_guard:\n  audit_db_path: {journal_db.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_config", None)

    planned_a = _cleanup_plan._planned_databases_for(None)
    (journal_entry,) = [e for e in planned_a if _cleanup_plan._same_path(e.path, journal_db)]
    assert journal_entry.roles == frozenset({"journal", "guard_configured"})

    rc_a = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_a == 1
    receipt_a = json.loads(capsys.readouterr().out)
    (target_a,) = [t for t in receipt_a["targets"] if Path(t["path"]) == journal_db]
    assert target_a["outcome"] == "failed"
    assert "no Guard tables" in target_a["reason"]
    with closing(sqlite3.connect(journal_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-journal")]

    # Direct tidy_database() on overlapping journal+configured Guard also refuses!
    deleted_a, freed_a, prob_a = _cleanup_plan.tidy_database(journal_db)
    assert deleted_a == 0 and freed_a == 0 and "no Guard tables" in prob_a
    with closing(sqlite3.connect(journal_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-journal")]

    # Part B: Configured Guard overlaps monitor.db ledger (has requests + notes, zero Guard tables).
    journal_db.unlink()
    ledger_db = home / "monitor.db"
    with closing(sqlite3.connect(ledger_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2001-01-01T00:00:00')")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-ledger')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    cfg.write_text(f"spend_guard:\n  audit_db_path: {ledger_db.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_config", None)

    planned_b = _cleanup_plan._planned_databases_for(ledger_db)
    (ledger_entry,) = [e for e in planned_b if _cleanup_plan._same_path(e.path, ledger_db)]
    assert ledger_entry.roles == frozenset({"ledger", "guard_configured"})

    rc_b = cleanup.run_cleanup(apply=True, yes=True, older_than="30d", output_json=True)
    assert rc_b == 1
    receipt_b = json.loads(capsys.readouterr().out)
    ledger_targets = [t for t in receipt_b["targets"] if Path(t["path"]) == ledger_db]
    assert {t["kind"] for t in ledger_targets} == {"database", "ledger_rows"}
    assert all(
        t["outcome"] == "failed" and "no Guard tables" in t["reason"] for t in ledger_targets
    )
    with closing(sqlite3.connect(ledger_db)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-ledger")]

    # Direct tidy_database() on overlapping ledger+configured Guard refuses both compaction and row deletion!
    deleted_b, freed_b, prob_b = _cleanup_plan.tidy_database(ledger_db)
    assert deleted_b == 0 and freed_b == 0 and "no Guard tables" in prob_b
    with pytest.raises(OSError, match="no Guard tables"):
        _cleanup_plan.tidy_database(ledger_db, first_day="2020-01-01")
    with closing(sqlite3.connect(ledger_db)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-ledger")]


def test_hot_rollback_journal_fails_closed_without_staging_sensitive_bytes(tmp_path, monkeypatch):
    """R9-P1: genuine spilled hot rollback journal fails closed with zero staged temp copies or source writes."""
    import hashlib
    import shutil

    from tokenpak import _paths
    from tokenpak.proxy.tokenpak_guard import session_state

    sentinel = "HOT_JOURNAL_SECRET_SENTINEL_R9P1"
    src_db = tmp_path / "src_hot.db"
    hot_dir = tmp_path / "hot_home"
    hot_dir.mkdir()
    hot_db = hot_dir / "monitor.db"
    hot_journal = hot_dir / "monitor.db-journal"

    # Create a genuine spilled hot rollback journal with SQLite hot-journal magic + sentinel bytes.
    with closing(sqlite3.connect(src_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES (?)", (sentinel,))
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE requests SET timestamp = 'UNCOMMITTED_TX_VALUE'")
        conn.execute("CREATE TABLE spill(x TEXT)")
        conn.executemany("INSERT INTO spill VALUES (?)", [("pad" * 500,) for _ in range(30)])
        src_journal = src_db.with_name(src_db.name + "-journal")
        shutil.copyfile(src_db, hot_db)
        shutil.copyfile(src_journal, hot_journal)
        conn.execute("ROLLBACK")

    raw_journal = hot_journal.read_bytes()
    assert raw_journal.startswith(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7")
    assert sentinel.encode() in raw_journal
    assert b"UNCOMMITTED_TX_VALUE" in hot_db.read_bytes()

    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (hot_db, hot_journal)}

    tempdir_calls: list[str] = []
    real_tempdir = _paths.tempfile.TemporaryDirectory

    class SpyTemporaryDirectory(real_tempdir):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            tempdir_calls.append(self.name)

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", SpyTemporaryDirectory)
    monkeypatch.setenv("TOKENPAK_HOME", str(hot_dir))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)

    # All read-only paths fail closed WITHOUT staging any temporary copy of the hot journal.
    for immutable in (True, False):
        with pytest.raises(OSError, match="hot rollback journal"):
            with _paths._open_monitor_readonly(hot_db, immutable=immutable):
                pass
    with pytest.raises(OSError, match="unsupported SQLite sidecar"):
        with _paths._staged_sqlite_readonly(hot_db, hot_journal, "-journal"):
            pass

    assert _paths._is_valid_monitor_db(hot_db) is False
    assert _paths._is_unreadable_monitor_db(hot_db) is True
    with pytest.raises(sqlite3.DatabaseError):
        session_state.require_recording()
    with pytest.raises(OSError):
        _historical.preview(hot_db)

    assert tempdir_calls == [], "hot rollback journal must never be staged to temp disk"
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (hot_db, hot_journal)}
    assert after == before, "hot rollback journal probe must leave source files byte-identical"


@pytest.mark.parametrize("via", ["yaml", "env"])
def test_dotdot_path_aliases_enforce_guard_verification_across_yaml_env_and_direct_tidy(
    tmp_path, monkeypatch, capsys, via
):
    """R10-B1: '..' path aliases (companion/../monitor.db) merge roles and block row deletion & VACUUM."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    (home / "companion").mkdir(parents=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    cfg = home / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))

    def configure_guard(alias_str: str) -> None:
        if via == "yaml":
            monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
            cfg.write_text(f"spend_guard:\n  audit_db_path: {alias_str}\n", encoding="utf-8")
        else:
            cfg.write_text("port: 8766\n", encoding="utf-8")
            monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", alias_str)
        monkeypatch.setattr(config_loader, "_config", None)

    # 1. Rows-only cleanup on low-free-space monitor.db aliased via companion/../monitor.db.
    ledger_db = home / "monitor.db"
    with closing(sqlite3.connect(ledger_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2001-01-01T00:00:00')")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-rows-only')")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    ledger_alias = (home / "companion" / ".." / "monitor.db").as_posix()
    configure_guard(ledger_alias)

    planned = _cleanup_plan._planned_databases_for(ledger_db)
    assert len(planned) == 1
    assert planned[0].roles == frozenset({"ledger", "guard_configured"})

    rc_rows = cleanup.run_cleanup(apply=True, yes=True, older_than="30d", output_json=True)
    assert rc_rows == 1
    rows_receipt = json.loads(capsys.readouterr().out)
    assert any(
        t["outcome"] == "failed" and "no Guard tables" in t["reason"]
        for t in rows_receipt["targets"]
    )
    with closing(sqlite3.connect(ledger_db)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-rows-only")]

    # 2. Ledger compaction + rows deletion on 3 MiB free-space monitor.db with '..' alias.
    with closing(sqlite3.connect(ledger_db, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    rc_ledger = cleanup.run_cleanup(apply=True, yes=True, older_than="30d", output_json=True)
    assert rc_ledger == 1
    ledger_receipt = json.loads(capsys.readouterr().out)
    assert any(
        t["outcome"] == "failed" and "no Guard tables" in t["reason"]
        for t in ledger_receipt["targets"]
    )
    with closing(sqlite3.connect(ledger_db)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-rows-only")]

    # 3. Direct tidy_database() with canonical path while Guard points at '..' alias!
    deleted, freed, prob = _cleanup_plan.tidy_database(ledger_db)
    assert deleted == 0 and freed == 0 and "no Guard tables" in prob
    with pytest.raises(OSError, match="no Guard tables"):
        _cleanup_plan.tidy_database(ledger_db, first_day="2020-01-01")
    with closing(sqlite3.connect(ledger_db)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [(42, "keep-rows-only")]

    # 4. Journal compaction on companion/journal.db aliased via companion/../companion/journal.db.
    ledger_db.unlink()
    journal_db = home / "companion" / "journal.db"
    with closing(sqlite3.connect(journal_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-journal-alias')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    journal_alias = (home / "companion" / ".." / "companion" / "journal.db").as_posix()
    configure_guard(journal_alias)
    rc_journal = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc_journal == 1
    journal_receipt = json.loads(capsys.readouterr().out)
    assert any(
        t["outcome"] == "failed" and "no Guard tables" in t["reason"]
        for t in journal_receipt["targets"]
    )
    with closing(sqlite3.connect(journal_db)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [
            (42, "keep-journal-alias")
        ]


@pytest.mark.parametrize("target_kind", ["ledger", "journal", "journal_broken_yaml"])
def test_newly_configured_guard_overlap_between_plan_and_apply_refuses_mutation(
    tmp_path, monkeypatch, capsys, target_kind
):
    """R10-B2: mutating YAML between plan and apply onto a planned ledger or journal refuses before mutation."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    (home / "companion").mkdir(parents=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    cfg = home / "config.yaml"
    cfg.write_text("port: 8766\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.setattr(config_loader, "_config", None)

    if target_kind == "ledger":
        db_path = home / "monitor.db"
        older_than = "30d"
        with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE requests(timestamp TEXT)")
            conn.execute("INSERT INTO requests VALUES ('2001-01-01T00:00:00')")
            conn.execute("CREATE TABLE notes(text TEXT)")
            conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-newly-guarded')")
            conn.execute("CREATE TABLE filler(blob BLOB)")
            conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
            conn.execute("DROP TABLE filler")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    else:
        db_path = home / "companion" / "journal.db"
        older_than = None
        with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE notes(text TEXT)")
            conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-newly-guarded')")
            conn.execute("CREATE TABLE filler(blob BLOB)")
            conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
            conn.execute("DROP TABLE filler")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    real_do = cleanup._do

    def mutate_yaml_before_apply(targets, first_day, stop):
        if target_kind == "journal_broken_yaml":
            cfg.write_text("spend_guard: [unclosed\n", encoding="utf-8")
        else:
            cfg.write_text(
                f"spend_guard:\n  audit_db_path: {db_path.as_posix()}\n", encoding="utf-8"
            )
        config_loader._config = None
        return real_do(targets, first_day, stop)

    monkeypatch.setattr(cleanup, "_do", mutate_yaml_before_apply)

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=older_than, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    affected = [t for t in receipt["targets"] if Path(t["path"]) == db_path]
    assert affected and all(t["outcome"] == "failed" for t in affected)
    if target_kind == "journal_broken_yaml":
        assert all("became unavailable" in t["reason"] for t in affected)
    else:
        assert all("no Guard tables" in t["reason"] for t in affected)
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [
            (42, "keep-newly-guarded")
        ]
        if target_kind == "ledger":
            assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
                ("2001-01-01T00:00:00",)
            ]


def test_clean_persist_rollback_journal_keeps_preferred_ledger_while_hot_journal_fails_closed(
    tmp_path, monkeypatch, capsys
):
    """R10-P1: cleanly committed PERSIST journal stays preferred with zero staging; hot/corrupt header fails closed."""
    import hashlib

    from tokenpak import _paths
    from tokenpak.cli.commands import cleanup
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy.server import ProxyServer

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy_dir = fake_home / ".tokenpak"
    canonical.mkdir(parents=True)
    legacy_dir.mkdir(parents=True)

    pref_db = canonical / "monitor.db"
    pref_journal = canonical / "monitor.db-journal"
    fallback_db = legacy_dir / "monitor.db"

    # Build healthy fallback ledger and healthy PERSIST-mode preferred ledger (non-empty zero-header journal).
    proxy_monitor.Monitor(fallback_db)
    with closing(sqlite3.connect(pref_db, isolation_level=None)) as conn:
        assert conn.execute("PRAGMA journal_mode=PERSIST").fetchone() == ("persist",)
        conn.execute("CREATE TABLE requests(timestamp TEXT, session_id TEXT, estimated_cost REAL)")
        conn.execute("INSERT INTO requests VALUES ('2026-12-25T00:00:00', 'persist-sess', 12.5)")
        conn.execute("BEGIN")
        conn.execute("UPDATE requests SET estimated_cost = 23.0")
        conn.execute("COMMIT")

    assert pref_journal.exists() and pref_journal.stat().st_size > 0
    assert pref_journal.read_bytes()[:28] == b"\x00" * 28

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)

    tempdir_calls: list[str] = []
    real_tempdir = _paths.tempfile.TemporaryDirectory

    class SpyTemporaryDirectory(real_tempdir):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            tempdir_calls.append(self.name)

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", SpyTemporaryDirectory)

    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (pref_db, pref_journal)}

    # 1. Operational read/write resolution & policy inspection select preferred ledger with ZERO staging or doubt!
    assert _paths._is_valid_monitor_db(pref_db) is True
    assert _paths._is_unreadable_monitor_db(pref_db) is False
    assert _paths.monitor_db("read") == pref_db
    assert _paths._resolve_monitor_db_for_write() == (pref_db, None)
    assert (
        cleanup.run_cleanup(
            apply=False, yes=False, older_than=None, output_json=True, show_policy=True
        )
        == 0
    )
    policy = json.loads(capsys.readouterr().out)
    ledger_store = next(s for s in policy["stores"] if s["store_id"] == "monitor_ledger")
    assert Path(ledger_store["location"]) == pref_db
    assert tempdir_calls == [], "clean PERSIST journal must not stage temp copies"
    assert {
        p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (pref_db, pref_journal)
    } == before

    # 2. Short zeroed journal (< 28 bytes) and any non-zero header byte both fail closed with zero staging!
    orig_journal = pref_journal.read_bytes()
    pref_journal.write_bytes(b"\x00" * 16)
    assert _paths._is_valid_monitor_db(pref_db) is False
    assert _paths._is_unreadable_monitor_db(pref_db) is True
    assert tempdir_calls == []

    corrupted = bytearray(orig_journal)
    corrupted[27] = 1
    pref_journal.write_bytes(corrupted)
    assert _paths._is_valid_monitor_db(pref_db) is False
    assert _paths._is_unreadable_monitor_db(pref_db) is True
    assert _paths._resolve_monitor_db_for_write() == (fallback_db, pref_db)
    assert tempdir_calls == []

    # 3. WAL-mode DB with leftover zeroed -journal (and no -wal/-shm) stays immutable and creates ZERO sidecars!
    wal_leftover_dir = tmp_path / "wal_leftover"
    wal_leftover_dir.mkdir()
    wal_db = wal_leftover_dir / "monitor.db"
    with closing(sqlite3.connect(wal_db, isolation_level=None)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2026-12-25T00:00:00')")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    wal_db.with_name("monitor.db-wal").unlink(missing_ok=True)
    wal_db.with_name("monitor.db-shm").unlink(missing_ok=True)
    wal_db.with_name("monitor.db-journal").write_bytes(b"\x00" * 512)
    assert _paths._is_rollback_mode_header(wal_db) is False
    assert _paths._is_valid_monitor_db(wal_db, immutable=False) is True
    assert not wal_db.with_name("monitor.db-wal").exists()
    assert not wal_db.with_name("monitor.db-shm").exists()
    assert tempdir_calls == []

    # 4. Restore clean cold PERSIST journal; ProxyServer._open_ledger() opens preferred ledger with zero doubt.
    pref_journal.write_bytes(orig_journal)
    ps = ProxyServer(port=0)
    try:
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == pref_db
        assert ps._ledger_doubt is None
        assert tempdir_calls == []
    finally:
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()


def test_empty_guard_store_with_older_than_apply_is_refused(tmp_path, monkeypatch, capsys):
    """Claude polish: --guard-store='' combined with --older-than/--apply is refused with exit 2."""
    from tokenpak.cli.commands import cleanup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    rc = cleanup.run_cleanup(
        apply=True, yes=True, older_than="30d", output_json=True, guard_store=""
    )
    assert rc == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert "--guard-store requires" in err


def test_lexical_symlink_dotdot_guard_config_change_and_zero_inode_safety(
    tmp_path, monkeypatch, capsys
):
    """R11-B1 & Claude P2: lexical path normalization matches _sqlite._key and ignores 0-inode VFS collisions."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core._guard_path import _expand_guard_path, resolve_configured_guard_db_path
    from tokenpak.core.runtime import _cleanup_plan, lifecycle
    from tokenpak.proxy.tokenpak_guard import _sqlite, audit

    home = tmp_path / "home"
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_b_child = dir_b / "child"
    home.mkdir()
    dir_a.mkdir()
    dir_b_child.mkdir(parents=True)

    # Create symlink/junction /a/link -> /b/child so OS resolution of /a/link/../guard.db is /b/guard.db
    # while lexical normalization (_sqlite._key) resolves /a/link/../guard.db -> /a/guard.db!
    link_path = dir_a / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(dir_b_child), str(link_path))
    else:
        link_path.symlink_to(dir_b_child, target_is_directory=True)

    guard_a = dir_a / "guard.db"
    guard_b = dir_b / "guard.db"
    for gdb in (guard_a, guard_b):
        with closing(sqlite3.connect(gdb, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            audit._ensure_schema(conn)
            conn.execute("CREATE TABLE filler(blob BLOB)")
            conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
            conn.execute("DROP TABLE filler")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    alias_str = str(link_path / ".." / "guard.db")
    # Runtime writer resolves alias lexically to guard_a, NOT guard_b; configured Guard path matches.
    assert Path(_sqlite._key(alias_str)) == guard_a
    assert _expand_guard_path(alias_str) == guard_a
    assert _cleanup_plan._same_path(guard_b, _expand_guard_path(alias_str)) is False

    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {guard_b.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    size_b_before = guard_b.stat().st_size
    real_do = cleanup._do

    def change_to_symlink_dotdot_alias(targets, first_day, stop):
        cfg.write_text(
            f"spend_guard:\n  audit_db_path: {Path(alias_str).as_posix()}\n",
            encoding="utf-8",
        )
        config_loader._config = None
        resolved_after, source_after = resolve_configured_guard_db_path(strict=True)
        assert resolved_after == guard_a and source_after == "config"
        return real_do(targets, first_day, stop)

    monkeypatch.setattr(cleanup, "_do", change_to_symlink_dotdot_alias)

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    (target_b,) = [t for t in receipt["targets"] if Path(t["path"]) == guard_b]
    assert target_b["outcome"] == "failed"
    assert "changed since planning" in target_b["reason"]
    assert guard_b.stat().st_size == size_b_before

    # Claude P2: two distinct paths reporting st_ino == 0 (WinFsp/Dokan VFS) must NOT match!
    zero_stat = os.stat_result((0o100600, 0, 0, 1, 0, 0, 100, 0, 0, 0))
    real_stat = os.stat

    def stat_zero_for_guards(path_arg, *args, **kwargs):
        if Path(path_arg) in (guard_a, guard_b):
            return zero_stat
        return real_stat(path_arg, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(_cleanup_plan.os, "stat", stat_zero_for_guards)
        assert _cleanup_plan._same_path(guard_a, guard_b) is False


def test_same_path_handles_symlink_loop_runtime_error_and_do_ignores_handoff_targets(
    tmp_path, monkeypatch, capsys
):
    """R11-B2: RuntimeError from symlink loops never crashes _same_path or aborts DB cleanup."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    # 1. Direct _same_path() survives RuntimeError from Path.resolve(strict=False) on symlink loops.
    loop_a = tmp_path / "loop_a"
    other_b = tmp_path / "other_b"
    real_resolve = Path.resolve

    def fail_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "loop_a":
            raise RuntimeError("Symlink loop from loop_a")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_loop)
    assert _cleanup_plan._same_path(loop_a, other_b) is False

    # 2. Unverifiable cyclic handoffs target must NOT be passed to DB grouping or abort cleanup.
    home = tmp_path / "home"
    home.mkdir()
    mon_db = home / "monitor.db"
    with closing(sqlite3.connect(mon_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    cyclic_handoffs = _cleanup_plan.Target(
        cleanup._HANDOFFS, loop_a, _cleanup_plan.UNVERIFIABLE, "is a link"
    )
    monkeypatch.setattr(cleanup, "_look_at_handoffs", lambda: [cyclic_handoffs])

    seen_same_path_args: list[tuple[Path, Path]] = []
    real_same_path = _cleanup_plan._same_path

    def spy_same_path(left: Path, right: Path) -> bool:
        seen_same_path_args.append((left, right))
        return real_same_path(left, right)

    monkeypatch.setattr(_cleanup_plan, "_same_path", spy_same_path)

    rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    (mon_target,) = [t for t in receipt["targets"] if t["kind"] == "database"]
    assert mon_target["outcome"] == "done"
    assert not any(loop_a in pair for pair in seen_same_path_args), (
        "non-DB handoff targets must never enter database target grouping"
    )


def test_reversed_symlink_dotdot_ledger_alias_matches_configured_guard_and_blocks_mutation(
    tmp_path, monkeypatch, capsys
):
    """R12-B1: when raw ledger path carries symlink/.. alias to Guard DB, OS identity matches & blocks mutation."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core.runtime import _cleanup_plan, lifecycle

    home = tmp_path / "home"
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    home.mkdir()
    dir_a.mkdir()
    dir_b.mkdir()

    # Create monitor.db in dir_b with old requests, notes(rowid=42), and 3 MiB free space (zero Guard tables).
    monitor_b = dir_b / "monitor.db"
    with closing(sqlite3.connect(monitor_b, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2001-01-01T00:00:00')")
        conn.execute("CREATE TABLE notes(text TEXT)")
        conn.execute("INSERT INTO notes(rowid, text) VALUES (42, 'keep-reversed-alias')")
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # Distinct file at /a/monitor.db so lexical normalization of /a/link/../monitor.db would miss /b/monitor.db!
    monitor_a = dir_a / "monitor.db"
    monitor_a.write_bytes(b"unrelated")

    # Simulate POSIX symlink /a/link -> /b/child where OS opens /a/link/../monitor.db as /b/monitor.db.
    alias_path = dir_a / "link" / ".." / "monitor.db"
    real_stat = os.stat
    real_b_stat = real_stat(monitor_b)
    # Use a guaranteed non-zero synthetic (st_dev, st_ino) pair matching monitor_b for POSIX-portable verification.
    shared_stat = os.stat_result(
        (
            real_b_stat.st_mode,
            real_b_stat.st_ino or 987654,
            real_b_stat.st_dev or 42,
            real_b_stat.st_nlink,
            real_b_stat.st_uid,
            real_b_stat.st_gid,
            real_b_stat.st_size,
            real_b_stat.st_atime,
            real_b_stat.st_mtime,
            real_b_stat.st_ctime,
        )
    )

    def posix_alias_stat(path_arg, *args, **kwargs):
        if str(path_arg) in (str(alias_path), str(monitor_b)):
            return shared_stat
        return real_stat(path_arg, *args, **kwargs)

    # 1. Verify _same_path matches raw alias_path against monitor_b despite distinct lexical /a/monitor.db!
    with monkeypatch.context() as mp:
        mp.setattr(_cleanup_plan.os, "stat", posix_alias_stat)
        assert _cleanup_plan._same_path(alias_path, monitor_b) is True
        assert _cleanup_plan._same_path(monitor_a, monitor_b) is False

    # 2. End-to-end cleanup --older-than=30d --apply + direct tidy_database() with alias ledger & Guard=monitor_b:
    #    simulate OS opening alias_path by redirecting _probe_ledger_file/Path to monitor_b's inode!
    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {monitor_b.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.setenv("TOKENPAK_DB", str(alias_path))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # Simulate POSIX symlink /a/link -> /b/child where OS opens alias_path as monitor_b;
    # verify planned role merge + tidy_database refusal under simulated POSIX stat identity.
    with monkeypatch.context() as mp:
        mp.setattr(_cleanup_plan.os, "stat", posix_alias_stat)
        mp.setattr(_cleanup_plan, "_probe_ledger_file", lambda: (alias_path, None))
        real_is_file = Path.is_file
        mp.setattr(
            Path,
            "is_file",
            lambda self: True if str(self) == str(alias_path) else real_is_file(self),
        )
        planned = _cleanup_plan._planned_databases_for(alias_path)
        assert len(planned) == 1
        assert planned[0].roles == frozenset({"ledger", "guard_configured"})

        # Run full cleanup._look -> _do -> tidy_database with real monitor_b backing alias_path.
        real_pages = _cleanup_plan._pages
        real_size = _cleanup_plan._size
        real_check = _cleanup_plan._check_without_a_change
        real_schema_ro = _cleanup_plan._schema_problem_without_a_change
        real_lock = _cleanup_plan._maintenance_lock
        real_read = _cleanup_plan._read
        real_is_link = _cleanup_plan.is_link

        def _deref(p: Path) -> Path:
            return monitor_b if str(p) == str(alias_path) else p

        mp.setattr(_cleanup_plan, "_pages", lambda p: real_pages(_deref(p)))
        mp.setattr(_cleanup_plan, "_size", lambda p: real_size(_deref(p)))
        mp.setattr(_cleanup_plan, "_check_without_a_change", lambda p: real_check(_deref(p)))
        mp.setattr(
            _cleanup_plan,
            "_schema_problem_without_a_change",
            lambda p, **kw: real_schema_ro(_deref(p), **kw),
        )
        mp.setattr(_cleanup_plan, "_maintenance_lock", lambda p: real_lock(_deref(p)))
        mp.setattr(_cleanup_plan, "_read", lambda p, q: real_read(_deref(p), q))
        mp.setattr(_cleanup_plan, "is_link", lambda p: real_is_link(_deref(p)))

        rc = cleanup.run_cleanup(apply=True, yes=True, older_than="30d", output_json=True)
        assert rc == 1
        receipt = json.loads(capsys.readouterr().out)
        assert any(
            t["outcome"] == "failed" and "no Guard tables" in t["reason"]
            for t in receipt["targets"]
        )

        # Direct tidy_database() on alias_path also refuses both compaction and row deletion!
        deleted, freed, prob = _cleanup_plan.tidy_database(alias_path)
        assert deleted == 0 and freed == 0 and "no Guard tables" in prob
        with pytest.raises(OSError, match="no Guard tables"):
            _cleanup_plan.tidy_database(alias_path, first_day="2020-01-01")

    with closing(sqlite3.connect(monitor_b)) as conn:
        assert conn.execute("SELECT timestamp FROM requests").fetchall() == [
            ("2001-01-01T00:00:00",)
        ]
        assert conn.execute("SELECT rowid, text FROM notes").fetchall() == [
            (42, "keep-reversed-alias")
        ]
    assert monitor_a.read_bytes() == b"unrelated"


@pytest.mark.parametrize("new_target_state", ["missing", "zero_inode"])
def test_guard_target_change_to_missing_or_zero_inode_alias_refuses_vacuum(
    tmp_path, monkeypatch, capsys, new_target_state
):
    """R13-B1: resolved distinct paths return False directly (never falling through to lexical match)."""
    from tokenpak.cli.commands import cleanup
    from tokenpak.core import config_loader
    from tokenpak.core._guard_path import resolve_configured_guard_db_path
    from tokenpak.core.runtime import _cleanup_plan, lifecycle
    from tokenpak.proxy.tokenpak_guard import audit

    home = tmp_path / "home"
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    home.mkdir()
    dir_a.mkdir()
    dir_b.mkdir()

    # Existing Guard/journal store at /b/journal.db with 3 MiB free space.
    journal_b = dir_b / "journal.db"
    with closing(sqlite3.connect(journal_b, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        audit._ensure_schema(conn)
        conn.execute("CREATE TABLE filler(blob BLOB)")
        conn.execute("INSERT INTO filler VALUES (zeroblob(?))", (3 * 1024 * 1024,))
        conn.execute("DROP TABLE filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    size_b_before = journal_b.stat().st_size
    assert size_b_before >= 3 * 1024 * 1024

    # Alias /a/link/../journal.db resolves via POSIX symlink /a/link -> /b/child to /b/journal.db,
    # whereas Guard lexical normalization turns /a/link/../journal.db into /a/journal.db.
    alias_path = dir_a / "link" / ".." / "journal.db"
    journal_a = dir_a / "journal.db"
    if new_target_state == "zero_inode":
        journal_a.write_bytes(b"zero-inode-placeholder")

    real_stat = os.stat
    real_resolve = Path.resolve
    zero_stat = os.stat_result((0o100600, 0, 0, 1, 0, 0, 22, 0, 0, 0))
    b_stat = real_stat(journal_b)

    def simulated_posix_stat(path_arg, *args, **kwargs):
        if str(path_arg) == str(alias_path):
            return b_stat
        if new_target_state == "zero_inode" and str(path_arg) == str(journal_a):
            return zero_stat
        return real_stat(path_arg, *args, **kwargs)

    def simulated_posix_resolve(self: Path, *args, **kwargs) -> Path:
        if str(self) == str(alias_path):
            return journal_b
        return real_resolve(self, *args, **kwargs)

    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {journal_b.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    with monkeypatch.context() as mp:
        mp.setattr(_cleanup_plan.os, "stat", simulated_posix_stat)
        mp.setattr(Path, "resolve", simulated_posix_resolve)

        # Direct _same_path check: resolved alias (/b/journal.db) != resolved lexical target (/a/journal.db)!
        assert _cleanup_plan._same_path(alias_path, journal_a) is False
        assert _cleanup_plan._same_path(alias_path, journal_b) is True

        # End-to-end _look -> _do: journal lives at alias_path (backing journal_b), Guard starts at journal_b,
        # then YAML changes between planning and apply to alias_path (lexically journal_a).
        real_companion = _cleanup_plan._paths.companion_write_dir
        mp.setattr(_cleanup_plan._paths, "companion_write_dir", lambda: alias_path.parent)
        real_is_file = Path.is_file
        mp.setattr(
            Path,
            "is_file",
            lambda self: True if str(self) == str(alias_path) else real_is_file(self),
        )
        real_pages = _cleanup_plan._pages
        real_size = _cleanup_plan._size
        real_check = _cleanup_plan._check_without_a_change
        real_schema_ro = _cleanup_plan._schema_problem_without_a_change
        real_lock = _cleanup_plan._maintenance_lock
        real_is_link = _cleanup_plan.is_link

        def _deref(p: Path) -> Path:
            return journal_b if str(p) == str(alias_path) else p

        mp.setattr(_cleanup_plan, "_pages", lambda p: real_pages(_deref(p)))
        mp.setattr(_cleanup_plan, "_size", lambda p: real_size(_deref(p)))
        mp.setattr(_cleanup_plan, "_check_without_a_change", lambda p: real_check(_deref(p)))
        mp.setattr(
            _cleanup_plan,
            "_schema_problem_without_a_change",
            lambda p, **kw: real_schema_ro(_deref(p), **kw),
        )
        mp.setattr(_cleanup_plan, "_maintenance_lock", lambda p: real_lock(_deref(p)))
        mp.setattr(_cleanup_plan, "is_link", lambda p: real_is_link(_deref(p)))

        real_do = cleanup._do

        def mutate_guard_to_alias(targets, first_day, stop):
            cfg.write_text(
                f"spend_guard:\n  audit_db_path: {alias_path.as_posix()}\n", encoding="utf-8"
            )
            config_loader._config = None
            new_guard, new_src = resolve_configured_guard_db_path(strict=True)
            assert new_guard == journal_a and new_src == "config"
            return real_do(targets, first_day, stop)

        mp.setattr(cleanup, "_do", mutate_guard_to_alias)

        rc = cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
        assert rc == 1
        receipt = json.loads(capsys.readouterr().out)
        assert any(
            t["outcome"] == "failed" and "changed since planning" in t["reason"]
            for t in receipt["targets"]
        )
        assert journal_b.stat().st_size == size_b_before
        _ = real_companion


def test_a_start_erases_expired_holds_before_any_request(store, monkeypatch, forwarding_proxy):
    dead, live = hold(store), hold(store, session="other")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET expires_at=0 WHERE pending_id=?", (dead.pending_id,)
        )
    reset_schema_cache_for_testing()
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(store.path))
    proxy = forwarding_proxy()
    proxy.start(blocking=False)
    try:
        with closing(sqlite3.connect(store.path)) as db:
            rows = dict(db.execute("SELECT pending_id, status FROM pending_requests"))
            (blob,) = db.execute(
                "SELECT raw_request_blob FROM pending_requests WHERE pending_id=?",
                (dead.pending_id,),
            ).fetchone()
    finally:
        proxy.stop()
    assert rows == {dead.pending_id: "expired", live.pending_id: "pending"}
    assert gzip.decompress(blob or gzip.compress(b"")) == b""


def test_a_start_creates_no_guard_database(tmp_path, monkeypatch, forwarding_proxy):
    path = tmp_path / "new" / "guard.db"
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(path))
    proxy = forwarding_proxy()
    proxy.start(blocking=False)
    proxy.stop()
    assert not path.exists()


def test_a_large_expired_question_still_recognizes_its_merged_reply(store):
    """Five large images make a request of 18 MB. The digest has to survive the expiry."""
    images = [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "A" * 3_600_000},
        }
        for _ in range(5)
    ]
    body = json.dumps(
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": [*images, {"type": "text", "text": "Q"}]}],
        }
    ).encode()
    assert len(body) > 16 * 1024 * 1024
    entry = hold(store, ttl=-1)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET raw_request_blob=?, request_hash=? WHERE pending_id=?",
            (gzip.compress(body, 1), hash_request(body, MODEL), entry.pending_id),
        )
    without_digest(store, entry.pending_id)
    assert store.expire_old() == 1
    row = store.get_by_id(entry.pending_id)
    assert row.status == "expired" and row._expired_question is not None
    check_removed(store, entry.pending_id)


def stored_digest(store, pending_id):
    with closing(sqlite3.connect(store.path)) as db:
        (digest,) = db.execute(
            "SELECT expired_question FROM pending_requests WHERE pending_id=?", (pending_id,)
        ).fetchone()
    return digest


@pytest.mark.parametrize("settle", ["consume", "discard", "retire"])
def test_a_live_hold_with_its_digest_is_live_until_it_is_settled(store, settle):
    entry = hold(store)
    assert stored_digest(store, entry.pending_id)
    live = store.latest_hold("s", model=MODEL, headers=HEADERS)
    assert (live.status, live._expired_question) == ("pending", None)
    assert live.raw_request_blob == question()
    assert getattr(store, settle)(entry.pending_id)
    assert stored_digest(store, entry.pending_id) is None
    check_removed(store, entry.pending_id)


@pytest.mark.parametrize("body", [b"not json", b"[]", b"{}", b'{"messages":[]}'])
def test_the_digest_of_a_hold_is_the_one_of_its_expiry(store, body):
    entries = [
        store.store(
            body=body,
            headers=HEADERS,
            session_id=session,
            target_url="",
            provider="anthropic",
            model=MODEL,
            projected_tokens=1,
            projected_cost_usd=0,
            ttl_seconds=-1,
        )
        for session in ("new", "old")
    ]
    without_digest(store, entries[1].pending_id)
    assert store.expire_old() == 2
    new, old = (store.get_by_id(entry.pending_id) for entry in entries)
    assert new.status == old.status == "expired"
    assert new._expired_question == old._expired_question is not None


def test_a_hold_is_stored_when_its_digest_fails(store, monkeypatch):
    def broken(body):
        raise KeyError("unexpected shape")

    monkeypatch.setattr(pending._Question, "from_body", staticmethod(broken))
    entry = hold(store)
    assert stored_digest(store, entry.pending_id) is None
    assert store.consume(entry.pending_id).raw_request_blob == question()


@pytest.mark.parametrize("status", ["expired", "consumed", "discarded"])
def test_cleanup_can_dispose_a_hold_that_an_older_version_settled(store, status):
    """Version 1.38.0 changes the status only. The digest of the newer writer stays."""
    entry = hold(store, ttl=-1)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE pending_requests SET status=?", (status,))
    plan = _historical.preview(store.path)
    assert set(plan) == {entry.pending_id}
    assert _historical.dispose(store.path, plan, confirmed=True) == 1
    assert bool(stored_digest(store, entry.pending_id)) == (status == "expired")
    check_removed(store, entry.pending_id)


def test_the_copy_of_a_preview_that_was_killed_is_wiped(tmp_path, monkeypatch):
    """A killed process runs no exit handler. The next proxy start or preview cleans up."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    source = tmp_path / "guard.db"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (x)")
    writer.execute("INSERT INTO t VALUES ('held-prompt-marker')")
    writer.commit()
    script = (
        "import os, sys, tempfile\n"
        "from pathlib import Path\n"
        "from tokenpak import _paths\n"
        "tempfile.tempdir = sys.argv[2]\n"
        "source = Path(sys.argv[1])\n"
        "wal = Path(sys.argv[1] + '-wal')\n"
        "with _paths._staged_sqlite_readonly(source, wal, '-wal', prefix='tpk-guard-ro-'):\n"
        "    os._exit(9)\n"
    )

    def kill_a_preview():
        command = [sys.executable, "-c", script, str(source), str(tmp_path / "temp")]
        assert subprocess.run(command, timeout=60).returncode == 9

    def copies():
        found = [p for p in (tmp_path / "temp").rglob("*") if p.is_file()]
        return [p for p in found if b"held-prompt-marker" in p.read_bytes()]

    other = tmp_path / "temp" / "tpk-ro-notes"
    running = tmp_path / "temp" / f"tpk-ro-{os.getppid()}-abc"
    for folder in (other, running):
        folder.mkdir()
        (folder / "probe.db").write_bytes(b"kept")
    try:
        from tokenpak.proxy import server

        kill_a_preview()
        assert copies()
        server._erase_expired_holds()
        assert copies() == []

        kill_a_preview()
        with _paths._staged_sqlite_readonly(source, Path(f"{source}-wal"), "-wal") as db:
            assert db.execute("SELECT count(*) FROM t").fetchone() == (1,)
        assert copies() == []

        # A closed database has no WAL, so its next preview needs no copy.
        kill_a_preview()
        writer.close()
        assert copies()
        from tokenpak.cli.commands import cleanup

        cleanup._look_at_guard_history(None, guard_store=str(source))
        assert copies() == []
    finally:
        writer.close()
    # A folder of a live process, or one that is not a copy, stays.
    assert sorted(p.name for p in (tmp_path / "temp").iterdir()) == sorted(
        [other.name, running.name]
    )


def test_the_start_finds_the_guard_database_below_the_home_folder(tmp_path, monkeypatch):
    from tokenpak.proxy import server

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", "~/g/guard.db")
    assert PendingStore("~/g/guard.db").get_by_session("s") is None
    assert (tmp_path / "g" / "guard.db").is_file()
    swept = []
    monkeypatch.setattr(PendingStore, "expire_old", lambda self: swept.append(str(self.path)))
    server._erase_expired_holds()
    assert swept == [str(tmp_path / "g" / "guard.db")]


def test_the_start_finds_the_guard_database_behind_a_link(tmp_path, monkeypatch):
    """The guard opens ``a/link/../guard.db`` as ``a/guard.db``, wherever the link goes."""
    from tokenpak.proxy import server

    (tmp_path / "a").mkdir()
    (tmp_path / "b" / "child").mkdir(parents=True)
    link = tmp_path / "a" / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "b" / "child"), str(link))
    else:
        link.symlink_to(tmp_path / "b" / "child", target_is_directory=True)
    spelled = f"{link}{os.sep}..{os.sep}guard.db"
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", spelled)
    store = PendingStore(spelled)
    assert store.get_by_session("s") is None
    assert (tmp_path / "a" / "guard.db").is_file()
    swept = []
    monkeypatch.setattr(PendingStore, "expire_old", lambda self: swept.append(str(self.path)))
    server._erase_expired_holds()
    assert swept == [str(tmp_path / "a" / "guard.db")]
