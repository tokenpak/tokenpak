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
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tokenpak.proxy.tokenpak_guard import _historical, orchestrator, pending, reservation
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, ReplyClaimLost
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing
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
def test_reopening_expires_pending_holds_only_and_preserves_history(store, status):
    dead = hold(store)
    live = hold(store, session="other")
    reset_schema_cache_for_testing()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET status=?, expires_at=0 WHERE pending_id=?",
            (status, dead.pending_id),
        )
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


@pytest.mark.parametrize("count", [None, False, -1, 0.25, {}, [], float("nan"), float("inf")])
def test_invalid_expired_digest_cannot_authorize_a_reply(store, count):
    entry = hold(store, ttl=-1)
    assert store.expire_old() == 1
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET expired_question=?",
            (json.dumps(["a" * 64, "messages", count, "b" * 64]),),
        )
    with pytest.raises(ValueError, match="Invalid expired question"):
        store.latest_hold("s", model=MODEL, headers=HEADERS)
    assert store.consume(entry.pending_id) is None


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


@pytest.mark.parametrize("status", ["consumed", "discarded", "retired", "expired"])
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
        db.execute("ALTER TABLE pending_requests DROP COLUMN expired_question")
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
        limited.setattr(_historical, "_LIMIT", len(question()) - 1)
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
