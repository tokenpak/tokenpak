# SPDX-License-Identifier: Apache-2.0
"""Only a live hold can supply the bytes of an earlier request."""

import gzip
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator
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
def test_reopening_an_older_store_sweeps_only_terminal_content(store, status):
    dead = hold(store)
    live = hold(store, session="other")
    reset_schema_cache_for_testing()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE pending_requests SET status=?, expires_at=0 WHERE pending_id=?",
            (status, dead.pending_id),
        )
    check_removed(store, dead.pending_id)
    assert store.consume(live.pending_id).raw_request_blob == question()
    assert not store.consume(dead.pending_id)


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
