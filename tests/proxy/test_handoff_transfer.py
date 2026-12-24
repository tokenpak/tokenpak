# SPDX-License-Identifier: Apache-2.0
"""SGR-07: Offline local preview and confirmed mutually-exclusive handoff transfer tests.

Covers both unit-level storage/binding guarantees and isolated loopback proxy
flows with real ``TokenPakGuard`` holds, ``spend_guard.db``, and ``monitor.db``.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tokenpak._cli_core import build_parser
from tokenpak.proxy import circuit_breaker, monitor
from tokenpak.proxy._handoff_transfer import (
    TransferBinding,
    TransferRejectedError,
    cancel_held_transfer,
    confirm_held_transfer,
    decline_held_transfer,
    preview_held_transfer,
    retrieve_committed_transfer,
)
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing
from tokenpak.proxy.tokenpak_guard.session_state import session_cumulative_cost

TASK = "Migrate billing/ledger.py to WAL mode. Never drop historical rows."
AWS_FAKE = "AKIA" + "QZ7RTYLK3MNBV8WX"


def _large_request(task: str = TASK, *, extra_grant: str = "") -> dict:
    turns = [
        {"role": "user", "content": task + (" " + extra_grant if extra_grant else "")},
        {"role": "assistant", "content": "Prepared migration plan for billing/ledger.py."},
        {"role": "user", "content": "Details: " + ("ledger " * 22_000)},
    ]
    return {"model": "claude-sonnet-4-6", "max_tokens": 512, "messages": turns}


def _store_hold(
    db_path: Path,
    *,
    session_id: str = "sess-source",
    body: dict | None = None,
    ttl_seconds: int = 600,
    held_route: str = '["https://api.anthropic.com/v1/messages","https://api.anthropic.com/v1/messages",{"x-api-key":"anthropic"}]',
):
    raw = json.dumps(body or _large_request()).encode("utf-8")
    store = PendingStore(str(db_path))
    pending = store.store(
        session_id=session_id,
        body=raw,
        headers={"x-tokenpak-session": session_id},
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-sonnet-4-6",
        projected_tokens=40_000,
        projected_cost_usd=2.5,
        ttl_seconds=ttl_seconds,
    )
    if held_route:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE pending_requests SET held_route = ? WHERE pending_id = ?",
                (held_route, pending.pending_id),
            )
            conn.commit()
    return store, store.get_by_id(pending.pending_id)


def _approval_count(db_path: Path) -> int:
    with sqlite3.connect(str(db_path)) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "context_approvals" not in tables:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM context_approvals").fetchone()[0])


@pytest.fixture
def guarded_loopback_proxy(tmp_path, monkeypatch, forwarding_proxy):
    """Isolated loopback ProxyServer with TokenPakGuard enabled and a low block threshold."""
    reset_schema_cache_for_testing()
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    audit_db = tmp_path / "spend_guard.db"
    monitor_db = tmp_path / "monitor.db"
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "spend_guard": {
                    "enabled": True,
                    "audit_db_path": str(audit_db),
                    "block_cost_usd": 0.05,
                    "block_tokens": 5_000,
                    "warn_cost_usd": 0.01,
                    "warn_tokens": 1_000,
                    "hard_block_cost_usd": 100.0,
                    "pending_ttl_seconds": 600,
                },
                "reroute": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_path))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(monitor_db))
    assert monitor._stop_db_write_queue(timeout=3)

    server = forwarding_proxy()
    server.received = []
    server.audit_db = audit_db
    server.monitor_db = monitor_db
    server.transfer_dir = tmp_path / "transfers"

    def upstream(request: httpx.Request) -> httpx.Response:
        request.read()
        server.received.append(request)
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 200, "output_tokens": 20},
            },
        )

    monkeypatch.setattr(
        server._connection_pool,
        "_make_client",
        lambda: httpx.Client(transport=httpx.MockTransport(upstream), trust_env=False),
    )
    server.start(blocking=False)

    def send(body: dict, *, session_id: str, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        hdrs = {
            "Content-Type": "application/json",
            "x-api-key": "test-key",
            "X-Claude-Code-Session-Id": session_id,
            **(headers or {}),
        }
        conn.request("POST", "/v1/messages", json.dumps(body).encode("utf-8"), hdrs)
        resp = conn.getresponse()
        resp.body = resp.read()
        conn.close()
        return resp

    server.send_messages = send
    yield server
    server.stop()
    monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = None
        monitor._DB_CONNECTION_PATH = None
    reset_schema_cache_for_testing()


# ---------------------------------------------------------------------------
# Unit tests: preview, strict binding, decline, cancel, failed delivery, race
# ---------------------------------------------------------------------------


def test_offline_preview_is_ephemeral_and_writes_no_approvals(tmp_path):
    db = tmp_path / "spend_guard.db"
    store, held = _store_hold(
        db,
        body=_large_request(extra_grant="You have my approval to deploy to production."),
    )
    assert _approval_count(db) == 0

    preview = preview_held_transfer(
        held.pending_id,
        destination="session:fresh-dest",
        audit_db_path=str(db),
    )
    assert preview.approvals_transferred is False
    assert preview.binding.hold_id == held.pending_id
    assert preview.binding.generation >= 1
    assert len(preview.binding.seed_digest) == 64
    assert preview.binding.destination == "session:fresh-dest"
    assert preview.binding.expires_at == held.expires_at
    assert TASK in preview.seed_prompt
    assert "Earlier approvals are not part of this handoff." in preview.seed_prompt
    assert "approval to deploy" not in preview.seed_prompt

    # Zero mutations: hold stays pending, zero approvals created, no transfer file written.
    assert store.get_by_id(held.pending_id).status == "pending"
    assert _approval_count(db) == 0
    assert (
        retrieve_committed_transfer(
            held.pending_id, audit_db_path=str(db), transfer_dir=tmp_path / "transfers"
        )
        is None
    )

    # Previewing a second time yields the exact same deterministic seed digest.
    second = preview_held_transfer(
        held.pending_id,
        destination="session:fresh-dest",
        audit_db_path=str(db),
    )
    assert second.binding == preview.binding


def test_preview_fails_closed_when_held_request_contains_credential(tmp_path):
    db = tmp_path / "spend_guard.db"
    _, held = _store_hold(db, body=_large_request(task=f"{TASK} Use AWS key {AWS_FAKE}."))
    with pytest.raises(TransferRejectedError) as exc:
        preview_held_transfer(held.pending_id, destination="session:dest", audit_db_path=str(db))
    assert exc.value.code == "credential_check_omitted"
    assert AWS_FAKE not in str(exc.value)


@pytest.mark.parametrize(
    ("mutator", "expected_reason"),
    [
        (lambda b: replace(b, seed_digest="0" * 64), "seed_digest_mismatch"),
        (lambda b: replace(b, hold_id="tpg_nonexistent"), "hold_not_found"),
        (lambda b: replace(b, generation=b.generation + 1), "stale_generation"),
        (lambda b: replace(b, destination="*"), "invalid_destination"),
        (lambda b: replace(b, expires_at=b.expires_at - 10_000), "preview_expired"),
    ],
)
def test_confirmation_rejects_mismatched_or_stale_bindings(tmp_path, mutator, expected_reason):
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-a", audit_db_path=str(db)
    )
    bad = mutator(preview.binding)
    res = confirm_held_transfer(bad, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "rejected" and res.reason == expected_reason
    # Hold stays pending and untouched on rejected confirmation.
    assert store.get_by_id(held.pending_id).status == "pending"


def test_confirmation_rejects_destination_mismatch(tmp_path):
    db = tmp_path / "spend_guard.db"
    store, held = _store_hold(db)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-a", audit_db_path=str(db)
    )
    res = confirm_held_transfer(
        preview.binding,
        expected_destination="session:dest-b",
        audit_db_path=str(db),
        transfer_dir=tmp_path / "transfers",
    )
    assert res.status == "rejected" and res.reason == "destination_mismatch"
    assert store.get_by_id(held.pending_id).status == "pending"


def test_failed_delivery_closes_replay_and_keeps_seed_retrievable(tmp_path):
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-a", audit_db_path=str(db)
    )

    def broken_delivery(_committed):
        raise ConnectionError("destination unreachable")

    res = confirm_held_transfer(
        preview.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=broken_delivery,
    )
    assert res.status == "delivery_failed"
    assert res.delivery_status == "delivery_failed"
    assert res.seed_retrievable is True
    assert res.approvals_transferred is False

    # Hold is permanently closed against replay AND against a second transfer.
    assert store.get_by_id(held.pending_id).status == "transferred"
    assert store.consume(held.pending_id) is None
    second = confirm_held_transfer(preview.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert second.status == "rejected" and second.reason == "hold_already_transferred"

    # Seed remains durably retrievable with exact digest integrity.
    recovered = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None
    assert recovered.hold_id == held.pending_id
    assert recovered.seed_digest == preview.binding.seed_digest
    assert recovered.destination == "session:dest-a"
    assert recovered.delivery_status == "delivery_failed"
    assert recovered.delivery_error == "ConnectionError"
    assert recovered.approvals_transferred is False
    assert TASK in recovered.seed_prompt


def test_concurrent_replay_and_transfer_are_strictly_mutually_exclusive(tmp_path):
    """Racing PendingStore.consume against confirm_held_transfer permits strictly one winner."""
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-race", audit_db_path=str(db)
    )

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def run_replay():
        barrier.wait()
        outcomes["replay"] = store.consume(held.pending_id) is not None

    def run_transfer():
        barrier.wait()
        res = confirm_held_transfer(preview.binding, audit_db_path=str(db), transfer_dir=transfers)
        outcomes["transfer"] = res.status == "transferred"

    t1 = threading.Thread(target=run_replay)
    t2 = threading.Thread(target=run_transfer)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert (outcomes["replay"], outcomes["transfer"]) in ((True, False), (False, True))
    final_status = store.get_by_id(held.pending_id).status
    assert final_status == ("consumed" if outcomes["replay"] else "transferred")


def test_expired_hold_rejects_both_preview_confirm_and_replay(tmp_path):
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, ttl_seconds=60)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest", audit_db_path=str(db)
    )

    # Expire the hold in SQLite.
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 5.0, held.pending_id),
        )
        conn.commit()

    # Replay is rejected.
    assert store.consume(held.pending_id) is None
    # New preview is rejected.
    with pytest.raises(TransferRejectedError) as exc:
        preview_held_transfer(held.pending_id, destination="session:dest", audit_db_path=str(db))
    assert exc.value.code == "hold_expired"
    # Confirming the earlier preview is rejected.
    res = confirm_held_transfer(preview.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "rejected" and res.reason == "hold_expired"


def test_cli_reroute_transfer_preview_decline_confirm_retrieve_and_cancel(tmp_path, capsys):
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    parser = build_parser()

    def run_cli(*argv: str) -> tuple[int, dict]:
        args = parser.parse_args(["reroute", "transfer", *argv, "--json"])
        code = args.func(args)
        return code, json.loads(capsys.readouterr().out)

    # Hold 1: preview -> decline -> confirm -> retrieve
    _, held1 = _store_hold(db, session_id="cli-s1")
    code, prev = run_cli(
        "--hold-id", held1.pending_id, "--destination", "agent:fresh", "--preview", "--db", str(db)
    )
    assert code == 0 and prev["status"] == "preview" and prev["approvals_transferred"] is False

    code, dec = run_cli("--hold-id", held1.pending_id, "--decline", "--db", str(db))
    assert code == 0 and dec["status"] == "declined"

    out_file = tmp_path / "delivered.pak.json"
    b = prev["binding"]
    # CLI --confirm with a mismatched --destination against the preview's --confirmation-digest MUST fail!
    code, bad_dest = run_cli(
        "--hold-id",
        b["hold_id"],
        "--destination",
        "agent:wrong-dest",
        "--generation",
        str(b["generation"]),
        "--seed-digest",
        b["seed_digest"],
        "--expires-at",
        str(b["expires_at"]),
        "--confirmation-digest",
        b["confirmation_digest"],
        "--confirm",
        "--db",
        str(db),
        "--transfer-dir",
        str(transfers),
    )
    assert code == 1 and bad_dest["status"] == "rejected"
    assert bad_dest["reason"] == "confirmation_digest_mismatch"

    code, conf = run_cli(
        "--hold-id",
        b["hold_id"],
        "--destination",
        b["destination"],
        "--generation",
        str(b["generation"]),
        "--seed-digest",
        b["seed_digest"],
        "--expires-at",
        str(b["expires_at"]),
        "--confirmation-digest",
        b["confirmation_digest"],
        "--confirm",
        "--db",
        str(db),
        "--transfer-dir",
        str(transfers),
        "--out",
        str(out_file),
    )
    assert code == 0 and conf["status"] == "transferred" and out_file.is_file()

    code, ret = run_cli(
        "--hold-id",
        held1.pending_id,
        "--retrieve",
        "--db",
        str(db),
        "--transfer-dir",
        str(transfers),
    )
    assert code == 0 and ret["seed_digest"] == b["seed_digest"] and TASK in ret["seed_prompt"]

    # Hold 2: cancel ends the hold against confirm
    _, held2 = _store_hold(db, session_id="cli-s2")
    code, prev2 = run_cli(
        "--hold-id", held2.pending_id, "--destination", "agent:fresh", "--preview", "--db", str(db)
    )
    assert code == 0
    code, canc = run_cli("--hold-id", held2.pending_id, "--cancel", "--db", str(db))
    assert code == 0 and canc["status"] == "cancelled"
    b2 = prev2["binding"]
    code, rej = run_cli(
        "--hold-id",
        b2["hold_id"],
        "--destination",
        b2["destination"],
        "--generation",
        str(b2["generation"]),
        "--seed-digest",
        b2["seed_digest"],
        "--expires-at",
        str(b2["expires_at"]),
        "--confirmation-digest",
        b2["confirmation_digest"],
        "--confirm",
        "--db",
        str(db),
        "--transfer-dir",
        str(transfers),
    )
    assert code == 1 and rej["status"] == "rejected" and rej["reason"] == "hold_cancelled"


# ---------------------------------------------------------------------------
# Isolated loopback proxy integration tests
# ---------------------------------------------------------------------------


def _seed_prior_spend(monitor_db: Path, session_id: str, cost_usd: float) -> None:
    ledger = monitor.Monitor(str(monitor_db))
    ledger.log(
        model="claude-sonnet-4-6",
        input_tokens=1_000,
        output_tokens=200,
        cost=cost_usd,
        latency_ms=10,
        status_code=200,
        endpoint="https://api.anthropic.com/v1/messages",
        session_id=session_id,
    )
    assert monitor._stop_db_write_queue(timeout=5)


def test_loopback_transfer_closes_replay_preserves_spend_and_transfers_zero_approvals(
    guarded_loopback_proxy,
):
    proxy = guarded_loopback_proxy
    src_session = "loopback-src-1"
    dest_session = "loopback-dest-1"
    _seed_prior_spend(proxy.monitor_db, src_session, 1.75)
    spend_before = session_cumulative_cost(src_session, monitor_db_path=str(proxy.monitor_db))
    assert spend_before == pytest.approx(1.75)

    # 1. Large request is held (HTTP 402) with zero upstream calls.
    held_resp = proxy.send_messages(_large_request(), session_id=src_session)
    assert held_resp.status == 402
    assert len(proxy.received) == 0
    hold_id = json.loads(held_resp.body)["error"]["pending_id"]

    # Record a standing approval in source session to verify zero approvals transfer.
    approvals = ContextApprovals(proxy.audit_db)
    src_key = scope_key(src_session, "claude-sonnet-4-6", {})
    dest_key = scope_key(dest_session, "claude-sonnet-4-6", {})
    approvals.create(
        src_key,
        TIPDirective(allow_scope="15m"),
        RiskEstimate("claude-sonnet-4-6", 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=scope_key(src_session, "", {}),
    )
    assert approvals.active(src_key) is True
    assert approvals.active(dest_key) is False

    # 2. Ephemeral offline preview sends nothing upstream and leaves hold pending.
    preview = preview_held_transfer(
        hold_id, destination=dest_session, audit_db_path=str(proxy.audit_db)
    )
    assert len(proxy.received) == 0
    assert TASK in preview.seed_prompt
    assert PendingStore(str(proxy.audit_db)).get_by_id(hold_id).status == "pending"

    # 3. Confirm transfer with a failing delivery -> hold still closes against replay!
    delivered_calls = []

    def fail_delivery(committed):
        delivered_calls.append(committed.hold_id)
        raise OSError("disk offline")

    result = confirm_held_transfer(
        preview.binding,
        audit_db_path=str(proxy.audit_db),
        transfer_dir=proxy.transfer_dir,
        deliver=fail_delivery,
    )
    assert result.status == "delivery_failed" and result.seed_retrievable is True
    assert delivered_calls == [hold_id]

    # Seed is still retrievable after failed delivery.
    recovered = retrieve_committed_transfer(
        hold_id, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert recovered is not None and recovered.seed_digest == preview.binding.seed_digest

    # 4. Sending "yes" in the source session MUST NOT replay the large held request!
    yes_resp = proxy.send_messages(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "yes"}],
        },
        session_id=src_session,
    )
    assert yes_resp.status == 200
    # If replay happened, upstream would have received the 22,000-word held body (TASK).
    assert all(TASK.encode("utf-8") not in req.content for req in proxy.received)
    assert PendingStore(str(proxy.audit_db)).get_by_id(hold_id).status == "transferred"

    # 5. Spending totals in monitor.db are preserved (never reset or decreased).
    spend_after = session_cumulative_cost(src_session, monitor_db_path=str(proxy.monitor_db))
    assert spend_after >= spend_before

    # 6. Zero approvals transferred to destination session: expensive request in dest is blocked.
    assert approvals.active(dest_key) is False
    dest_resp = proxy.send_messages(_large_request(), session_id=dest_session)
    assert dest_resp.status == 402


def test_loopback_decline_keeps_hold_replayable_while_cancel_ends_it(guarded_loopback_proxy):
    proxy = guarded_loopback_proxy

    # Session A: preview -> decline -> loopback "yes" STILL replays held request verbatim!
    sess_a = "loopback-decline-a"
    r1 = proxy.send_messages(_large_request(), session_id=sess_a)
    assert r1.status == 402 and len(proxy.received) == 0
    hold_a = json.loads(r1.body)["error"]["pending_id"]

    prev_a = preview_held_transfer(hold_a, destination="dest-a", audit_db_path=str(proxy.audit_db))
    dec_a = decline_held_transfer(prev_a.binding, audit_db_path=str(proxy.audit_db))
    assert dec_a.status == "declined"

    yes_a = proxy.send_messages(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "yes"}],
        },
        session_id=sess_a,
    )
    assert yes_a.status == 200
    assert any(TASK.encode("utf-8") in req.content for req in proxy.received)
    assert PendingStore(str(proxy.audit_db)).get_by_id(hold_a).status == "consumed"

    # Now attempting to confirm the earlier preview after replay won MUST be rejected.
    late_confirm = confirm_held_transfer(
        prev_a.binding, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert late_confirm.status == "rejected" and late_confirm.reason == "hold_already_consumed"

    # Session B: preview -> cancel -> NEITHER loopback "yes" NOR confirm can proceed!
    proxy.received.clear()
    sess_b = "loopback-cancel-b"
    r2 = proxy.send_messages(_large_request(), session_id=sess_b)
    assert r2.status == 402 and len(proxy.received) == 0
    hold_b = json.loads(r2.body)["error"]["pending_id"]
    prev_b = preview_held_transfer(hold_b, destination="dest-b", audit_db_path=str(proxy.audit_db))

    canc_b = cancel_held_transfer(hold_b, audit_db_path=str(proxy.audit_db))
    assert canc_b.status == "cancelled"
    assert PendingStore(str(proxy.audit_db)).get_by_id(hold_b).status == "discarded"

    proxy.send_messages(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "yes"}],
        },
        session_id=sess_b,
    )
    assert all(TASK.encode("utf-8") not in req.content for req in proxy.received)

    rej_b = confirm_held_transfer(
        prev_b.binding, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert rej_b.status == "rejected" and rej_b.reason == "hold_cancelled"


def test_loopback_expired_hold_rejects_both_replay_and_transfer(guarded_loopback_proxy):
    proxy = guarded_loopback_proxy
    sess = "loopback-expired-1"
    r1 = proxy.send_messages(_large_request(), session_id=sess)
    assert r1.status == 402 and len(proxy.received) == 0
    hold_id = json.loads(r1.body)["error"]["pending_id"]
    preview = preview_held_transfer(
        hold_id, destination="dest-exp", audit_db_path=str(proxy.audit_db)
    )

    with sqlite3.connect(str(proxy.audit_db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (time.time() - 5.0, hold_id),
        )
        conn.commit()

    # Expired hold rejects direct consume, new preview, and confirmation of earlier preview.
    assert PendingStore(str(proxy.audit_db)).consume(hold_id) is None
    with pytest.raises(TransferRejectedError) as exc:
        preview_held_transfer(hold_id, destination="dest-exp", audit_db_path=str(proxy.audit_db))
    assert exc.value.code == "hold_expired"
    rej = confirm_held_transfer(
        preview.binding, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert rej.status == "rejected" and rej.reason == "hold_expired"

    # Loopback "yes" after expiry NEVER replays the expired held request (TASK).
    proxy.send_messages(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "yes"}],
        },
        session_id=sess,
    )
    assert all(TASK.encode("utf-8") not in req.content for req in proxy.received)
    # Confirmation remains rejected afterward too.
    rej_after = confirm_held_transfer(
        preview.binding, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert rej_after.status == "rejected"


# ---------------------------------------------------------------------------
# DR-2 regression tests: B5, B6, B7, B8, and gzipped payload resilience
# ---------------------------------------------------------------------------


def test_b5_authoritative_confirmation_digest_binds_all_five_fields(tmp_path):
    """Mutating destination (or any of the 5 binding fields) must invalidate confirmation_digest
    even when expected_destination is omitted, and CLI --confirm must verify it too."""
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db)
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-a", audit_db_path=str(db)
    )
    assert len(preview.binding.confirmation_digest) == 64

    # Swapping destination on the binding without recomputing confirmation_digest MUST be rejected
    # even without passing expected_destination.
    swapped = replace(preview.binding, destination="session:dest-b")
    res = confirm_held_transfer(swapped, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "rejected" and res.reason == "confirmation_digest_mismatch"
    assert store.get_by_id(held.pending_id).status == "pending"


def test_b6_interrupted_commit_recovery_orphan_cleanup_and_honest_status_write_failure(
    tmp_path, monkeypatch
):
    """Staged-commit-reconcile protocol must:
    1. Reject and clean up an orphaned stage file if SQLite did not commit.
    2. Recover and promote an interrupted commit where SQLite committed 'transferred'
       before os.replace moved staging -> final.
    3. Report status_persisted=False (never silently swallow) when post-commit status write fails,
       while keeping the immutable committed seed retrievable.
    """
    import os

    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"

    # Case 1: Interrupted commit after SQLite commit, before staging->final rename completes.
    store, held1 = _store_hold(db, session_id="b6-crash")
    prev1 = preview_held_transfer(
        held1.pending_id, destination="session:dest-b6", audit_db_path=str(db)
    )
    real_replace = os.replace
    stage_p = ht._stage_path(held1.pending_id, transfers)
    final_p = ht._transfer_path(held1.pending_id, transfers)

    def fail_promote(src, dst):
        if Path(src) == stage_p and Path(dst) == final_p:
            raise OSError("simulated crash before promote")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_promote)
    res1 = confirm_held_transfer(prev1.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(os, "replace", real_replace)

    # SQLite committed 'transferred', staging file survived, and retrieve recovers & promotes it!
    assert store.get_by_id(held1.pending_id).status == "transferred"
    assert store.consume(held1.pending_id) is None
    assert res1.seed_retrievable is True
    recovered = retrieve_committed_transfer(
        held1.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None
    assert recovered.seed_digest == prev1.binding.seed_digest
    assert TASK in recovered.seed_prompt
    assert final_p.is_file()

    # Case 2: Orphaned staging file when SQLite did NOT commit is NEVER treated as committed.
    _, held2 = _store_hold(db, session_id="b6-orphan")
    orphan_stage = ht._stage_path(held2.pending_id, transfers)
    orphan_stage.write_text('{"hold_id": "' + held2.pending_id + '"}', encoding="utf-8")
    assert (
        retrieve_committed_transfer(held2.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )
    assert not orphan_stage.exists()

    # Case 3: Failed post-commit delivery-status write reports status_persisted=False honestly
    # while keeping the immutable seed retrievable.
    prev2 = preview_held_transfer(
        held2.pending_id, destination="session:dest-status-fail", audit_db_path=str(db)
    )
    real_write_status = ht._write_delivery_status

    def fail_status(*_args, **_kwargs):
        raise PermissionError("status sidecar read-only")

    monkeypatch.setattr(ht, "_write_delivery_status", fail_status)
    res2 = confirm_held_transfer(
        prev2.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda _c: True,
    )
    monkeypatch.setattr(ht, "_write_delivery_status", real_write_status)

    assert res2.status_persisted is False
    assert res2.seed_retrievable is True
    assert "status" in res2.reason
    rec2 = retrieve_committed_transfer(
        held2.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert rec2 is not None and rec2.seed_digest == prev2.binding.seed_digest

    # Case 4: Stage write failure leaves SQLite hold untouched ('pending') and returns rejected.
    _, held3 = _store_hold(db, session_id="b6-stage-fail")
    prev3 = preview_held_transfer(
        held3.pending_id, destination="session:dest-stage-fail", audit_db_path=str(db)
    )
    real_write_seed = ht._write_immutable_seed
    monkeypatch.setattr(
        ht, "_write_immutable_seed", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full"))
    )
    res3 = confirm_held_transfer(prev3.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(ht, "_write_immutable_seed", real_write_seed)
    assert res3.status == "rejected" and res3.reason == "stage_storage_error"
    assert res3.seed_retrievable is False
    assert store.get_by_id(held3.pending_id).status == "pending"


def test_b7_delivery_callback_mutating_pak_cannot_corrupt_persisted_seed(tmp_path):
    """Delivery callbacks receive a deep copy of pak; mutating it never invalidates retrieval."""
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="b7-mutate")
    preview = preview_held_transfer(
        held.pending_id, destination="session:dest-b7", audit_db_path=str(db)
    )

    def mutating_delivery(committed):
        committed.pak["summary"] = "MUTATED-BY-CALLBACK"
        committed.pak["reroute_metadata"]["next_task"] = "HIJACKED"
        committed.pak["injected"] = {"bad": True}

    res = confirm_held_transfer(
        preview.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=mutating_delivery,
    )
    assert res.status == "transferred" and res.seed_retrievable is True

    recovered = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None
    assert recovered.seed_digest == preview.binding.seed_digest
    assert recovered.pak["summary"] != "MUTATED-BY-CALLBACK"
    assert recovered.pak["reroute_metadata"]["next_task"] != "HIJACKED"
    assert "injected" not in recovered.pak
    assert TASK in recovered.seed_prompt
    assert TASK in recovered.pak["reroute_metadata"]["candidates"][0]


def test_b8_cancellation_and_approval_revocation_are_atomic_and_idempotently_resumable(tmp_path):
    """Cancellation revokes approvals in the same SQLite transaction, and re-running cancel on
    an already-discarded hold idempotently cleans up any lingering session approvals."""
    db = tmp_path / "spend_guard.db"
    store, held = _store_hold(db, session_id="b8-sess")
    approvals = ContextApprovals(db)
    hdrs = held.raw_request_headers or {}
    model_key = scope_key("b8-sess", held.model, hdrs)
    sess_key = scope_key("b8-sess", "", hdrs)
    approvals.create(
        model_key,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(held.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=sess_key,
    )
    assert approvals.active(model_key) is True

    # Simulate partial external discard (hold already discarded while grant still lingered).
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET status='discarded' WHERE pending_id = ?",
            (held.pending_id,),
        )
        conn.commit()
    assert approvals.active(model_key) is True

    # Resuming cancellation MUST succeed idempotently AND revoke the lingering approval!
    res = cancel_held_transfer(held.pending_id, audit_db_path=str(db))
    assert res.status == "cancelled"
    assert approvals.active(model_key) is False
    assert store.get_by_id(held.pending_id).status == "discarded"

    # A second idempotent cancel also succeeds cleanly without failing.
    res_again = cancel_held_transfer(held.pending_id, audit_db_path=str(db))
    assert res_again.status == "cancelled"


def test_defensive_gzipped_raw_request_blob_is_handled_cleanly(tmp_path):
    """If a PendingRequest carries raw gzipped bytes directly, transfer preview decodes it cleanly."""
    import gzip

    from tokenpak.proxy._handoff_transfer import _build_checked_seed_for_hold

    db = tmp_path / "spend_guard.db"
    _, held = _store_hold(db, session_id="gz-sess")
    gzipped_held = replace(held, raw_request_blob=gzip.compress(held.raw_request_blob))
    pak, prompt, _ = _build_checked_seed_for_hold(gzipped_held)
    assert TASK in prompt and TASK in pak["reroute_metadata"]["candidates"][0]


def test_b4_transfer_export_gates_older_readers(tmp_path):
    """Exporting a committed transfer seed gates older readers via export_handoff_for_reader."""
    from datetime import datetime, timedelta, timezone

    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        AUTHORIZATION_RECORD_SCHEMA_VERSION,
        MIN_ENFORCING_PROTOCOL,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
    )
    from tokenpak.proxy._handoff_transfer import export_transfer_for_reader

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="xfer-export-s1")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "transferred"
    committed = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert committed is not None

    scope = Scope("proj", "ws:1", "agent:dest", "rev1", "xfer-export-s1")
    now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    history = (
        Instruction(
            "user", 1, "u1", Effect("deploy", "prod"), "withdrawn", now + timedelta(minutes=30)
        ),
    )
    old_reader = ReaderCapabilities("agent:dest", "tokenpak.local.handoff.v1")
    with pytest.raises(ExportControlError) as exc:
        export_transfer_for_reader(
            committed, scope=scope, history=history, complete=True, reader=old_reader
        )
    assert exc.value.code == "older_reader_unsupported"

    capable = ReaderCapabilities(
        "agent:dest",
        MIN_ENFORCING_PROTOCOL,
        frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=AUTHORIZATION_RECORD_SCHEMA_VERSION,
    )
    exported = export_transfer_for_reader(
        committed, scope=scope, history=history, complete=True, reader=capable
    )
    assert exported["authority"] == "host_policy_gated"
    assert exported["authorization_control"]["restriction_present"] is True
    assert exported["authorization_control"]["grants_transferred"] is False
