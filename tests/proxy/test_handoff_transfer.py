# SPDX-License-Identifier: Apache-2.0
"""SGR-07: Offline local preview and confirmed mutually-exclusive handoff transfer tests.

Covers both unit-level storage/binding guarantees and isolated loopback proxy
flows with real ``TokenPakGuard`` holds, ``spend_guard.db``, and ``monitor.db``.
"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tokenpak._cli_core import build_parser
from tokenpak.cli.commands.reroute import _load_cli_export_gate_args
from tokenpak.protocol import _handoff_limits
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
        {"role": "user", "content": "Review billing history."},
        {
            "role": "assistant",
            "content": "Prepared migration plan for billing/ledger.py.\n" + ("ledger " * 22_000),
        },
        {
            "role": "user",
            "content": "Switch gears: " + task + (" " + extra_grant if extra_grant else ""),
        },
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
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                "UPDATE pending_requests SET held_route = ? WHERE pending_id = ?",
                (held_route, pending.pending_id),
            )
            conn.commit()
    return store, store.get_by_id(pending.pending_id)


def reader_files(folder: Path, session_id: str, destination: str) -> list[str]:
    """The options that let a reader take a Pak whose request the user has not chosen yet."""
    reader = {
        "reader_id": destination,
        "protocol_version": _handoff_limits.MIN_ENFORCING_PROTOCOL,
        "capabilities": [_handoff_limits.AUTHORIZATION_RECORD_CAPABILITY],
        "enforces_restrictions": True,
        "max_authorization_schema": _handoff_limits.AUTHORIZATION_RECORD_SCHEMA_VERSION,
    }
    scope = {"project": "proj", "workspace": "ws:1", "recipient": destination, "revision": "rev1"}
    row = {
        "role": "user",
        "turn": 1,
        "authority": "u1",
        "effect": {"action": "deploy", "target": "prod"},
        "state": "withdrawn",
        "expires": "2027-01-01T00:00:00Z",
        "conditions": [],
        "supersedes": None,
    }
    record = {"scope": {**scope, "source_session": session_id}, "complete": True, "history": [row]}
    files = folder / "reader.json", folder / "record.json"
    for file, data in zip(files, (reader, record)):
        file.write_text(json.dumps(data), encoding="utf-8")
    return ["--reader-capabilities", str(files[0]), "--authorization-record", str(files[1])]


def reader_rights(folder: Path, preview) -> dict:
    """The same for a delivery of ``confirm_held_transfer``."""
    options = reader_files(folder, preview.session_id, preview.binding.destination)
    target, scope, history, complete = _load_cli_export_gate_args(options[1], options[3])
    return {
        "target_reader": target,
        "authorization_scope": scope,
        "authorization_history": history,
        "authorization_complete": complete,
    }


def _hold_row(db_path: Path, pending_id: str) -> dict:
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute(
                "SELECT * FROM pending_requests WHERE pending_id = ?", (pending_id,)
            ).fetchone()
        )


def _restore_hold_row(db_path: Path, row: dict) -> None:
    """Contradict a commit record with the complete live hold.

    The commit removes the held request, so a changed status alone would leave a
    damaged row, which is refused before the transfer fence.
    """
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            f"UPDATE pending_requests SET {', '.join(f'{name} = :{name}' for name in row)} "
            "WHERE pending_id = :pending_id",
            row,
        )
        conn.commit()


def _approval_count(db_path: Path) -> int:
    with closing(sqlite3.connect(str(db_path))) as conn:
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
        **reader_rights(tmp_path, preview),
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
        *reader_files(tmp_path, "cli-s1", b["destination"]),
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
        *reader_files(tmp_path, "cli-s1", b["destination"]),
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
        **reader_rights(proxy.audit_db.parent, preview),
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


def test_rolling_limit_keeps_counting_across_a_transfer(guarded_loopback_proxy, monkeypatch):
    """The spend of the held session still counts in the fleet limit for the new session."""
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "2.0")
    proxy = guarded_loopback_proxy
    small = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "hello"}],
    }

    held = proxy.send_messages(_large_request(), session_id="rolling-src")
    assert held.status == 402
    hold_id = json.loads(held.body)["error"]["pending_id"]
    preview = preview_held_transfer(
        hold_id, destination="rolling-dest", audit_db_path=str(proxy.audit_db)
    )
    result = confirm_held_transfer(
        preview.binding, audit_db_path=str(proxy.audit_db), transfer_dir=proxy.transfer_dir
    )
    assert result.status == "transferred"

    # Below the limit the new session can send: the refusal below is caused by the old spend.
    assert proxy.send_messages(small, session_id="rolling-dest").status == 200
    sent = len(proxy.received)

    _seed_prior_spend(proxy.monitor_db, "rolling-src", 2.5)
    refused = proxy.send_messages(small, session_id="rolling-dest")
    assert refused.status == 402
    assert "rolling_cap" in json.loads(refused.body)["error"]["type"]
    assert len(proxy.received) == sent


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
    stage_prefix = f"staging_{ht._hold_file_key(held1.pending_id)}_"
    final_p = ht._transfer_path(
        held1.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )

    def fail_promote(src, dst):
        if Path(src).name.startswith(stage_prefix) and Path(dst) == final_p:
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

    # Case 2: Orphaned staging file is NEVER treated as committed; while hold is 'pending' it
    # is preserved (avoiding in-flight clobber), and once terminal ('discarded') DB-owned stages
    # are cleaned up while unowned legacy stages (no store_fingerprint) are preserved.
    _, held2_orphan = _store_hold(db, session_id="b6-orphan-term")
    orphan_stage = ht._stage_path(held2_orphan.pending_id, nonce="a" * 32, transfer_dir=transfers)
    legacy_unowned = ht._stage_path(held2_orphan.pending_id, nonce="b" * 32, transfer_dir=transfers)
    orphan_stage.parent.mkdir(parents=True, exist_ok=True)
    orphan_stage.write_text(
        json.dumps(
            {
                "hold_id": held2_orphan.pending_id,
                "stage_nonce": "a" * 32,
                "store_fingerprint": ht._store_fingerprint(db),
            }
        ),
        encoding="utf-8",
    )
    legacy_unowned.write_text(
        json.dumps(
            {
                "hold_id": held2_orphan.pending_id,
                "hold_request_hash": held2_orphan.request_hash,
            }
        ),
        encoding="utf-8",
    )
    assert (
        retrieve_committed_transfer(
            held2_orphan.pending_id, audit_db_path=str(db), transfer_dir=transfers
        )
        is None
    )
    assert orphan_stage.exists()  # still pending -> do not clobber active staging
    assert (
        cancel_held_transfer(held2_orphan.pending_id, audit_db_path=str(db)).status == "cancelled"
    )
    assert (
        retrieve_committed_transfer(
            held2_orphan.pending_id, audit_db_path=str(db), transfer_dir=transfers
        )
        is None
    )
    assert not orphan_stage.exists()  # terminal non-transferred & DB-owned -> cleaned up
    assert legacy_unowned.exists()  # legacy stage without store_fingerprint -> preserved!

    # Case 3: Failed post-commit delivery-status write reports status_persisted=False honestly
    # while keeping the immutable seed retrievable.
    _, held2 = _store_hold(db, session_id="b6-orphan")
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
        **reader_rights(tmp_path, prev2),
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
        **reader_rights(tmp_path, preview),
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
    assert recovered.pak["reroute_metadata"]["candidates"] == ["Switch gears: " + TASK]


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
    assert TASK in prompt
    assert pak["reroute_metadata"]["candidates"] == ["Switch gears: " + TASK]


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


# ---------------------------------------------------------------------------
# DR-2 Round 2 regression tests: R2-B1..R2-B6 & BD-5..BD-7
# ---------------------------------------------------------------------------


def _withdrawn_request() -> dict:
    return {
        "model": "claude-sonnet-4-6",
        "max_tokens": 512,
        "messages": [
            {
                "role": "user",
                "content": "Migrate billing/ledger.py. You may deploy to production.",
            },
            {"role": "assistant", "content": "Prepared deployment plan."},
            {"role": "user", "content": "I withdraw permission to deploy to production."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Details: " + ("ledger " * 2_000)},
        ],
    }


def _run_unmodified_98f76fcc_v1_verify(
    tmp_path: Path,
    wire: str,
    manifest: dict,
    *,
    workspace: str,
    revision: str,
    session: str,
    records: dict,
) -> tuple[int, str, str]:
    """Extract the FULL unmodified 98f76fcc repo tree via git archive and execute its
    v1 handoff_evidence.verify_handoff() inside a clean isolated `python -I` subprocess."""
    import subprocess
    import sys
    import tarfile

    repo_root = Path(__file__).resolve().parents[2]
    check = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", "98f76fcc^{commit}"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        pytest.skip("git commit 98f76fcc is unavailable in this shallow checkout")

    tree_dir = tmp_path / "tree_98f76fcc"
    if not tree_dir.exists():
        tree_dir.mkdir(parents=True)
        tar_path = tmp_path / "tree_98f76fcc.tar"
        arch = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "archive",
                "--format=tar",
                "-o",
                str(tar_path),
                "98f76fcc",
                "tokenpak",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert arch.returncode == 0, f"git archive failed: {arch.stderr}"
        # Python 3.10-compatible safe tar extraction (no Python 3.12-only filter="data").
        root_resolved = tree_dir.resolve()
        with tarfile.open(tar_path, mode="r:") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    continue
                rel = Path(member.name)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Unsafe tar member path: {member.name!r}")
                target = (tree_dir / rel).resolve()
                if not target.is_relative_to(root_resolved):
                    raise ValueError(f"Tar member escapes extraction root: {member.name!r}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_f = tf.extractfile(member)
                    assert src_f is not None
                    with src_f:
                        target.write_bytes(src_f.read())
        tar_path.unlink(missing_ok=True)

    payload_file = tmp_path / f"v1_input_{time.time_ns()}.json"
    payload_file.write_text(
        json.dumps(
            {
                "wire": wire,
                "manifest": manifest,
                "workspace": workspace,
                "revision": revision,
                "session": session,
                "records": records,
            }
        ),
        encoding="utf-8",
    )
    runner = (
        "import json, pathlib, sys; "
        "tree = pathlib.Path(sys.argv[1]).resolve(); "
        "sys.path.insert(0, str(tree)); "
        "import tokenpak; "
        "assert pathlib.Path(tokenpak.__file__).resolve().is_relative_to(tree), tokenpak.__file__; "
        "from tokenpak.protocol.handoff_evidence import verify_handoff; "
        "d = json.loads(open(sys.argv[2], encoding='utf-8').read()); "
        "res = verify_handoff("
        "d['wire'], d['manifest'], workspace=d['workspace'], revision=d['revision'], "
        "session=d['session'], records=d['records']); "
        "print(json.dumps(res))"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", runner, str(tree_dir), str(payload_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return completed.returncode, completed.stdout, completed.stderr


def test_r2_b1_concurrent_confirms_preserve_winning_seed_with_unique_staging_nonces(
    tmp_path, monkeypatch
):
    """Two concurrent confirms must stage under distinct nonces so the loser NEVER deletes
    the winner's staged artifact even if promotion is delayed."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, session_id="r2-race-confirm")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    both_staged = threading.Barrier(2)
    winner_commit_done = threading.Event()
    loser_finished = threading.Event()
    real_commit = PendingStore._commit_transfer

    def synchronized_commit(self, *args, **kwargs):
        both_staged.wait(timeout=5)
        result = real_commit(self, *args, **kwargs)
        ok = result[0]
        if ok:
            winner_commit_done.set()
            # Delay winner promotion until loser has processed its rejection & cleanup!
            loser_finished.wait(timeout=5)
        else:
            winner_commit_done.wait(timeout=5)
        return result

    monkeypatch.setattr(PendingStore, "_commit_transfer", synchronized_commit)

    results: list = []

    def worker():
        res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
        if res.status == "rejected":
            loser_finished.set()
        results.append(res)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    winners = [r for r in results if r.status == "transferred"]
    losers = [r for r in results if r.status == "rejected"]
    assert len(winners) == 1 and len(losers) == 1
    assert losers[0].reason == "hold_already_transferred"
    assert winners[0].seed_retrievable is True
    assert store.get_by_id(held.pending_id).status == "transferred"

    # Winning seed is intact and retrievable; no leftover staging files remain.
    recovered = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None
    assert recovered.seed_digest == prev.binding.seed_digest
    assert list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json")) == []


def test_r2_b1_retrieve_during_inflight_staging_never_deletes_active_stage(tmp_path, monkeypatch):
    """Calling retrieve_committed_transfer while SQLite still reports 'pending' (between Phase 1
    staging and Phase 2 commit) must return None and MUST NOT delete the active staging file."""
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r2-inflight")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_commit = PendingStore._commit_transfer

    def commit_with_mid_retrieve(self, *args, **kwargs):
        # Simulate another thread/process calling retrieve while hold is still 'pending'.
        mid = retrieve_committed_transfer(
            held.pending_id, audit_db_path=str(db), transfer_dir=transfers
        )
        assert mid is None
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_with_mid_retrieve)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "transferred" and res.seed_retrievable is True
    recovered = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None and recovered.seed_digest == prev.binding.seed_digest


def test_r2_b1_commit_raising_after_taking_effect_preserves_retrievable_seed(tmp_path, monkeypatch):
    """If _commit_transfer raises AFTER SQLite COMMIT actually took effect, the staged seed
    must NOT be unlinked and retrieve_committed_transfer must recover and promote it."""
    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, session_id="r2-post-commit-err")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_commit = PendingStore._commit_transfer

    def commit_then_raise(self, *args, **kwargs):
        real_commit(self, *args, **kwargs)
        raise sqlite3.OperationalError("simulated post-commit transport drop")

    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_then_raise)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert store.get_by_id(held.pending_id).status == "transferred"
    assert res.seed_retrievable is True
    recovered = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert recovered is not None
    assert recovered.seed_digest == prev.binding.seed_digest
    assert TASK in recovered.seed_prompt


def test_r2_b2_expiry_evaluated_with_fresh_clock_inside_write_transaction(tmp_path):
    """If a hold expires between Phase 1 staging and SQLite lock acquisition, Phase 2 must
    evaluate a fresh clock reading inside the write transaction and reject with hold_expired."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, session_id="r2-tx-expiry", ttl_seconds=60)
    prev = preview_held_transfer(
        held.pending_id,
        destination="agent:dest",
        audit_db_path=str(db),
        now=held.created_at + 1.0,
    )

    # First clock read (pre-check before staging) is before expiry; second read (inside SQLite
    # write transaction) is PAST expiry!
    readings = iter([held.expires_at - 1.0, held.expires_at + 5.0, held.expires_at + 6.0])

    res = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        clock=lambda: next(readings),
    )
    assert res.status == "rejected" and res.reason == "hold_expired"
    assert store.get_by_id(held.pending_id).status == "pending"
    assert list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json")) == []


def test_r2_b3_delivery_and_cli_out_enforce_export_gate_against_unmodified_v1_reader(
    tmp_path, capsys
):
    """Authorization-controlled ('instructions_changed') transfer paks MUST route through
    export_transfer_for_reader() before deliver and CLI --out, and unmodified 98f76fcc v1
    readers must fail closed against the CLI --out file."""
    from datetime import datetime, timedelta, timezone

    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        AUTHORIZATION_RECORD_SCHEMA_VERSION,
        MIN_ENFORCING_PROTOCOL,
        Effect,
        Instruction,
        ReaderCapabilities,
        Scope,
    )

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, session_id="r2-authz-cli", body=_withdrawn_request())
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-v2", audit_db_path=str(db)
    )
    assert prev.pak["reroute_metadata"]["objective_reason"] == "instructions_changed"

    # 1. Direct confirm_held_transfer with deliver but NO reader/authz MUST fail closed before commit.
    delivered_paks: list[dict] = []
    rej_no_gate = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered_paks.append(c.pak),
    )
    assert rej_no_gate.status == "rejected"
    assert rej_no_gate.reason in (
        "invalid_scope",
        "incomplete_authorization_history",
        "older_reader_unsupported",
    )
    assert delivered_paks == []
    assert store.get_by_id(held.pending_id).status == "pending"

    # 2. Direct confirm_held_transfer with older v1 reader MUST fail closed before commit.
    now_dt = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    scope = Scope("proj", "ws:1", "agent:dest-v2", "rev1", "r2-authz-cli")
    history = (
        Instruction(
            "user", 1, "u1", Effect("deploy", "prod"), "withdrawn", now_dt + timedelta(minutes=30)
        ),
    )
    old_reader = ReaderCapabilities("agent:dest-v2", "tokenpak.local.handoff.v1")
    rej_old = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered_paks.append(c.pak),
        target_reader=old_reader,
        authorization_scope=scope,
        authorization_history=history,
        authorization_complete=True,
    )
    assert rej_old.status == "rejected" and rej_old.reason == "older_reader_unsupported"
    assert delivered_paks == []
    assert store.get_by_id(held.pending_id).status == "pending"

    # 3. CLI --confirm --out without reader/authz fails closed and writes no file.
    parser = build_parser()
    b = prev.binding
    out_file = tmp_path / "cli_out_authz.pak.json"
    base_confirm_args = [
        "reroute",
        "transfer",
        "--hold-id",
        b.hold_id,
        "--destination",
        b.destination,
        "--generation",
        str(b.generation),
        "--seed-digest",
        b.seed_digest,
        "--expires-at",
        str(b.expires_at),
        "--confirmation-digest",
        b.confirmation_digest,
        "--confirm",
        "--db",
        str(db),
        "--transfer-dir",
        str(transfers),
        "--out",
        str(out_file),
        "--json",
    ]
    args = parser.parse_args(base_confirm_args)
    rc = args.func(args)
    out_json = json.loads(capsys.readouterr().out)
    assert rc == 1 and out_json["status"] == "rejected"
    assert not out_file.exists()
    assert store.get_by_id(held.pending_id).status == "pending"

    # 4. CLI --confirm --out WITH capable v2 reader + complete host authorization record succeeds
    # and writes an export-gated pak that unmodified 98f76fcc v1 readers REJECT fail-closed!
    reader_file = tmp_path / "reader_v2.json"
    reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": MIN_ENFORCING_PROTOCOL,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": AUTHORIZATION_RECORD_SCHEMA_VERSION,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz_record.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r2-authz-cli",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "deploy", "target": "prod"},
                        "state": "withdrawn",
                        "expires": (now_dt + timedelta(minutes=30))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    args_ok = parser.parse_args(
        [
            *base_confirm_args,
            "--reader-capabilities",
            str(reader_file),
            "--authorization-record",
            str(authz_file),
        ]
    )
    rc_ok = args_ok.func(args_ok)
    ok_json = json.loads(capsys.readouterr().out)
    assert rc_ok == 0 and ok_json["status"] == "transferred" and out_file.is_file()

    written_payload = json.loads(out_file.read_text(encoding="utf-8"))
    written_pak = written_payload["pak"]
    assert written_pak["authority"] == "host_policy_gated"
    assert written_pak["authorization_control"]["restriction_present"] is True
    assert written_pak["authorization_control"]["grants_transferred"] is False

    # Verify unmodified FULL-TREE 98f76fcc v1 handoff_evidence.verify_handoff in an isolated
    # `python -I` subprocess with valid evidence and a current/future expiry:
    # (a) an ungated control Pak is ACCEPTED cleanly, while
    # (b) the real CLI --out gated Pak is REJECTED specifically for unsupported authority!
    from tokenpak.core._verified_json import digest as verified_digest

    fact_line = "FACT-1 billing ledger WAL migration ready"
    fact_records = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r2-authz-cli",
        "facts": {"FACT-1": fact_line},
    }
    live_expires = (
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    )

    control_pak = dict(written_pak)
    control_pak["authority"] = "llm_generated"
    control_pak.pop("authorization_control", None)
    control_wire = json.dumps(control_pak)
    control_manifest = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r2-authz-cli",
        "sha256": verified_digest(control_wire),
        "expires": live_expires,
        "required": {"FACT-1": verified_digest(fact_line)},
    }
    ctrl_rc, ctrl_out, ctrl_err = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        control_wire,
        control_manifest,
        workspace="ws:1",
        revision="rev1",
        session="r2-authz-cli",
        records=fact_records,
    )
    assert ctrl_rc == 0, f"Expected 98f76fcc v1 control acceptance, got stderr: {ctrl_err}"
    assert json.loads(ctrl_out)["status"] == "verified"

    gated_wire = json.dumps(written_pak)
    gated_manifest = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r2-authz-cli",
        "sha256": verified_digest(gated_wire),
        "expires": live_expires,
        "required": {"FACT-1": verified_digest(fact_line)},
    }
    gated_rc, _gated_out, gated_err = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        gated_wire,
        gated_manifest,
        workspace="ws:1",
        revision="rev1",
        session="r2-authz-cli",
        records=fact_records,
    )
    assert gated_rc != 0
    assert "host_policy_gated" in gated_err or "PakAuthority" in gated_err

    # 5. CLI --retrieve --out on the same committed instructions_changed hold also enforces gate!
    ret_ungated = tmp_path / "ret_ungated.pak.json"
    args_ret_bad = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--out",
            str(ret_ungated),
            "--json",
        ]
    )
    rc_ret_bad = args_ret_bad.func(args_ret_bad)
    ret_bad_json = json.loads(capsys.readouterr().out)
    assert rc_ret_bad == 1 and ret_bad_json["status"] == "rejected"
    assert not ret_ungated.exists()


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.pop("committed_at"),
        lambda d: d.__setitem__("committed_at", "not-a-timestamp"),
        lambda d: d.__setitem__("committed_at", True),
        lambda d: d.__setitem__("delivery_status", "unknown_bogus_state"),
        lambda d: d.__setitem__("confirmation_digest", ""),
    ],
    ids=[
        "missing-committed-at",
        "bad-committed-at-str",
        "bool-committed-at",
        "unknown-delivery-status",
        "empty-confirmation-digest",
    ],
)
def test_r2_b5_malformed_persisted_seed_record_is_rejected_without_raising(tmp_path, mutator):
    """_load_verified_seed_file and retrieve_committed_transfer must consistently reject missing
    or malformed timestamps, unknown delivery statuses, and empty confirmation digests."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r2-malformed")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "transferred" and res.seed_retrievable is True

    final_p = ht._transfer_path(
        held.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    raw = json.loads(final_p.read_text(encoding="utf-8"))
    mutator(raw)
    final_p.write_text(json.dumps(raw), encoding="utf-8")

    # Must return None cleanly (never raise ValueError/KeyError or default unknown state).
    assert (
        retrieve_committed_transfer(held.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )


def test_r2_b5_unknown_sidecar_delivery_status_is_rejected(tmp_path):
    """A tampered sidecar status file with an unrecognized delivery status must fail closed."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r2-bad-sidecar")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert res.status == "transferred"

    status_p = ht._status_path(
        held.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    sidecar = json.loads(status_p.read_text(encoding="utf-8"))
    sidecar["delivery_status"] = "invented_status"
    status_p.write_text(json.dumps(sidecar), encoding="utf-8")

    assert (
        retrieve_committed_transfer(held.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )


def test_r2_b6_and_bd7_cancel_fails_closed_on_corrupted_headers_and_preserves_subsequent_approvals(
    tmp_path,
):
    """Cancel must:
    1. Fail closed (roll back, hold stays pending) if raw_request_headers JSON is corrupted.
    2. Match ContextApprovals.revoke_session() on identical multi-model fixtures (parity).
    3. Persist a revocation-completion marker atomically so retrying cancel on an already-
       completed cancellation does NOT revoke subsequent approvals granted later, while
       retrying cancel on a legacy/external discard without the marker still cleans up.
    """
    # 1. Corrupted raw_request_headers -> fail closed & rollback.
    db_bad = tmp_path / "bad_headers.db"
    store_bad, held_bad = _store_hold(db_bad, session_id="r2-corrupt-hdrs")
    approvals_bad = ContextApprovals(db_bad)
    k_bad = scope_key("r2-corrupt-hdrs", held_bad.model, {})
    approvals_bad.create(
        k_bad,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(held_bad.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=scope_key("r2-corrupt-hdrs", "", {}),
    )
    with sqlite3.connect(str(db_bad)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = '{corrupted' WHERE pending_id = ?",
            (held_bad.pending_id,),
        )
        conn.commit()

    res_bad = cancel_held_transfer(held_bad.pending_id, audit_db_path=str(db_bad))
    assert res_bad.status == "cancelled_revocation_incomplete"
    assert res_bad.reason == "corrupted_hold_headers"
    with sqlite3.connect(str(db_bad)) as conn:
        raw_status = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?",
            (held_bad.pending_id,),
        ).fetchone()[0]
    assert raw_status == "discarded"
    assert approvals_bad.active(k_bad) is True
    # Repair headers and retry cancel -> completes revocation cleanly!
    with sqlite3.connect(str(db_bad)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = '{}' WHERE pending_id = ?",
            (held_bad.pending_id,),
        )
        conn.commit()
    res_repaired = cancel_held_transfer(held_bad.pending_id, audit_db_path=str(db_bad))
    assert res_repaired.status == "cancelled" and res_repaired.reason == "hold_cancelled"
    assert approvals_bad.active(k_bad) is False

    # 2. Parity test: _cancel_hold vs ContextApprovals.revoke_session on identical multi-model DBs.
    def seed_parity_db(path: Path):
        store, h1 = _store_hold(path, session_id="parity-sess")
        # Add a second model hold row (simulating model transform / legacy pre-upgrade grant)
        h2 = store.store(
            session_id="parity-sess",
            body=json.dumps(_large_request()).encode("utf-8"),
            headers={"x-tokenpak-session": "parity-sess"},
            target_url="https://api.anthropic.com/v1/messages",
            provider="anthropic",
            model="claude-opus-4-6",
            projected_tokens=40_000,
            projected_cost_usd=2.5,
        )
        appr = ContextApprovals(path)
        hdrs = h1.raw_request_headers or {}
        sess_k = scope_key("parity-sess", "", hdrs)
        k_m1 = scope_key("parity-sess", h1.model, hdrs)
        k_m2_legacy = scope_key("parity-sess", h2.model, hdrs)
        k_m3_indexed = scope_key("parity-sess", "gpt-5", hdrs)
        k_other_sess = scope_key("other-sess", h1.model, {})
        # Grant 1: indexed on model 1
        appr.create(
            k_m1,
            TIPDirective(allow_scope="15m"),
            RiskEstimate(h1.model, 100, 100, 200, 100, 0.01, 0.0),
            session_scope_key=sess_k,
        )
        # Grant 2: legacy unindexed on model 2 (found via pending_requests)
        appr.create(
            k_m2_legacy,
            TIPDirective(allow_scope="15m"),
            RiskEstimate(h2.model, 100, 100, 200, 100, 0.01, 0.0),
            session_scope_key="",
        )
        # Grant 3: indexed on model 3 with no pending_requests row
        appr.create(
            k_m3_indexed,
            TIPDirective(allow_scope="15m"),
            RiskEstimate("gpt-5", 100, 100, 200, 100, 0.01, 0.0),
            session_scope_key=sess_k,
        )
        # Grant 4: unrelated session must stay active
        appr.create(
            k_other_sess,
            TIPDirective(allow_scope="15m"),
            RiskEstimate(h1.model, 100, 100, 200, 100, 0.01, 0.0),
            session_scope_key=scope_key("other-sess", "", {}),
        )
        return h1, appr, sess_k, k_m1, k_m2_legacy, k_m3_indexed, k_other_sess

    db_p1 = tmp_path / "parity_revoke_session.db"
    db_p2 = tmp_path / "parity_cancel_hold.db"
    h1_a, appr_a, sess_k, k_m1, k_m2, k_m3, k_other = seed_parity_db(db_p1)
    h1_b, appr_b, *_ = seed_parity_db(db_p2)

    appr_a.revoke_session(sess_k, k_m1, session_id="parity-sess")
    res_p = cancel_held_transfer(h1_b.pending_id, audit_db_path=str(db_p2))
    assert res_p.status == "cancelled"

    for k in (k_m1, k_m2, k_m3, k_other):
        assert appr_a.active(k) == appr_b.active(k)
    assert appr_b.active(k_m1) is False
    assert appr_b.active(k_m2) is False
    assert appr_b.active(k_m3) is False
    assert appr_b.active(k_other) is True

    # 3. Subsequent approval granted AFTER completed cancellation must survive a cancel retry!
    appr_b.create(
        k_m1,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h1_b.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=sess_k,
    )
    assert appr_b.active(k_m1) is True

    retry_res = cancel_held_transfer(h1_b.pending_id, audit_db_path=str(db_p2))
    assert retry_res.status == "cancelled"
    assert retry_res.reason == "hold_already_cancelled"
    assert appr_b.active(k_m1) is True


def test_r2_b1_concurrent_retrieves_racing_on_stage_promotion_both_succeed(tmp_path, monkeypatch):
    """Two concurrent retrieve_committed_transfer() calls racing on promoting an interrupted
    staged commit must BOTH succeed (re-checking final_path after a stage miss)."""
    import os

    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r2-concurrent-retrieve")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_replace = os.replace
    stage_prefix = f"staging_{ht._hold_file_key(held.pending_id)}_"
    final_p = ht._transfer_path(
        held.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )

    # Simulate crash before promotion so only the winning stage file exists on disk.
    def fail_initial_promote(src, dst):
        if Path(src).name.startswith(stage_prefix) and Path(dst) == final_p:
            raise OSError("interrupted before promote")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_initial_promote)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(os, "replace", real_replace)
    assert res.seed_retrievable is True and not final_p.exists()

    barrier = threading.Barrier(2)
    recovered_list: list = []

    def run_retrieve():
        barrier.wait(timeout=5)
        recovered_list.append(
            retrieve_committed_transfer(
                held.pending_id, audit_db_path=str(db), transfer_dir=transfers
            )
        )

    t1 = threading.Thread(target=run_retrieve)
    t2 = threading.Thread(target=run_retrieve)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(recovered_list) == 2
    assert all(
        item is not None and item.seed_digest == prev.binding.seed_digest for item in recovered_list
    )
    assert final_p.is_file()


# ---------------------------------------------------------------------------
# DR-2 Round 3 regression tests: R1, R2(a)/(b), R3, S1-S6, R3-B1..B6, R3-M3
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to open a file being renamed")
def test_a_seed_that_cannot_be_opened_for_a_moment_is_found(tmp_path, monkeypatch):
    """Another reader renames the seed at the same time. That is no missing transfer."""
    from tokenpak.proxy import _handoff_transfer as ht

    db, transfers = tmp_path / "spend_guard.db", tmp_path / "transfers"
    _, held = _store_hold(db, session_id="busy-seed")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))
    confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    real, refused = ht.saved_bytes, []

    def busy_twice(path):
        if len(refused) < 2:
            return refused.append(path)
        return real(path)

    monkeypatch.setattr(ht, "saved_bytes", busy_twice)
    found = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db), transfer_dir=transfers
    )
    assert found is not None and found.seed_digest == prev.binding.seed_digest


def test_r3_b1_retrieve_against_other_empty_db_never_deletes_active_staging_file(
    tmp_path, monkeypatch
):
    """Retrieving against an unrelated empty DB sharing the same transfer_dir MUST NOT delete
    database A's in-flight staging file (Codex R3-B1)."""
    db_a = tmp_path / "db_a.db"
    db_b = tmp_path / "db_b.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db_a, session_id="r3-cross-db")
    # Initialize empty db_b
    PendingStore(str(db_b)).get_by_id("tpg_nonexistent")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db_a))

    real_commit = PendingStore._commit_transfer

    def commit_after_other_db_retrieve(self, *args, **kwargs):
        assert (
            retrieve_committed_transfer(
                held.pending_id, audit_db_path=str(db_b), transfer_dir=transfers
            )
            is None
        )
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_after_other_db_retrieve)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db_a), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "transferred" and res.seed_retrievable is True
    rec = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db_a), transfer_dir=transfers
    )
    assert rec is not None and rec.seed_digest == prev.binding.seed_digest


def test_r3_b2_export_gate_binds_destination_source_session_and_gates_cli_json(tmp_path, capsys):
    """export_transfer_for_reader MUST bind recipient == destination AND source_session ==
    committed.session_id, CLI --retrieve --json MUST gate the Pak (never leaking ungated Pak
    alongside --out), and naive expires timestamps MUST fail closed as ExportControlError."""
    from datetime import datetime, timedelta, timezone

    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        AUTHORIZATION_RECORD_SCHEMA_VERSION,
        MIN_ENFORCING_PROTOCOL,
        Effect,
        Instruction,
        ReaderCapabilities,
        Scope,
    )

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    store, held = _store_hold(db, session_id="r3-authz-sess", body=_withdrawn_request())
    prev = preview_held_transfer(held.pending_id, destination="agent:dest-a", audit_db_path=str(db))
    now_dt = datetime.now(timezone.utc)
    hist = (
        Instruction(
            "user", 1, "u1", Effect("deploy", "prod"), "withdrawn", now_dt + timedelta(minutes=30)
        ),
    )

    # 1. Confirmed destination A with authorized reader/scope B MUST be rejected!
    reader_b = ReaderCapabilities(
        "agent:dest-b",
        MIN_ENFORCING_PROTOCOL,
        frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=AUTHORIZATION_RECORD_SCHEMA_VERSION,
    )
    scope_b = Scope("proj", "ws:1", "agent:dest-b", "rev1", "r3-authz-sess")
    delivered: list = []
    res_dest = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c),
        target_reader=reader_b,
        authorization_scope=scope_b,
        authorization_history=hist,
        authorization_complete=True,
    )
    assert res_dest.status == "rejected" and res_dest.reason == "destination_recipient_mismatch"
    assert delivered == [] and store.get_by_id(held.pending_id).status == "pending"

    # 2. Confirmed destination A with unrelated source_session MUST be rejected!
    reader_a = ReaderCapabilities(
        "agent:dest-a",
        MIN_ENFORCING_PROTOCOL,
        frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=AUTHORIZATION_RECORD_SCHEMA_VERSION,
    )
    scope_wrong_sess = Scope("proj", "ws:1", "agent:dest-a", "rev1", "other-unrelated-session")
    res_sess = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c),
        target_reader=reader_a,
        authorization_scope=scope_wrong_sess,
        authorization_history=hist,
        authorization_complete=True,
    )
    assert res_sess.status == "rejected" and res_sess.reason == "source_session_mismatch"
    assert delivered == [] and store.get_by_id(held.pending_id).status == "pending"

    # 3. Naive (timezone-less) expires in CLI --authorization-record fails closed as ExportControlError.
    parser = build_parser()
    reader_file = tmp_path / "reader_a.json"
    reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-a",
                "protocol_version": MIN_ENFORCING_PROTOCOL,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": AUTHORIZATION_RECORD_SCHEMA_VERSION,
            }
        ),
        encoding="utf-8",
    )
    naive_authz_file = tmp_path / "authz_naive.json"
    naive_authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-a",
                    "revision": "rev1",
                    "source_session": "r3-authz-sess",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "deploy", "target": "prod"},
                        "state": "withdrawn",
                        "expires": "2026-12-25T12:00:00",  # naive, no timezone!
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    b = prev.binding
    args_naive = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            b.hold_id,
            "--destination",
            b.destination,
            "--generation",
            str(b.generation),
            "--seed-digest",
            b.seed_digest,
            "--expires-at",
            str(b.expires_at),
            "--confirmation-digest",
            b.confirmation_digest,
            "--confirm",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--out",
            str(tmp_path / "naive_out.pak.json"),
            "--reader-capabilities",
            str(reader_file),
            "--authorization-record",
            str(naive_authz_file),
            "--json",
        ]
    )
    rc_naive = args_naive.func(args_naive)
    naive_out = json.loads(capsys.readouterr().out)
    assert rc_naive == 1 and naive_out["status"] == "rejected"
    assert naive_out["reason"] == "invalid_authorization_history"

    # 4. Commit locally, then test CLI --retrieve --json (without & with gate):
    res_local = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    assert res_local.status == "transferred"

    # --retrieve --json WITHOUT reader/authz MUST fail closed (no ungated pak in JSON!).
    args_ret_json_ungated = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--json",
        ]
    )
    rc_ug = args_ret_json_ungated.func(args_ret_json_ungated)
    ug_payload = json.loads(capsys.readouterr().out)
    assert rc_ug == 1 and ug_payload["status"] == "rejected" and "pak" not in ug_payload

    # --retrieve --json --out WITH capable reader + authz emits identical gated pak in BOTH!
    valid_authz_file = tmp_path / "authz_ok.json"
    valid_authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-a",
                    "revision": "rev1",
                    "source_session": "r3-authz-sess",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "deploy", "target": "prod"},
                        "state": "withdrawn",
                        "expires": (now_dt + timedelta(minutes=30))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ret_out_file = tmp_path / "ret_gated.pak.json"
    args_ret_ok = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--out",
            str(ret_out_file),
            "--reader-capabilities",
            str(reader_file),
            "--authorization-record",
            str(valid_authz_file),
            "--json",
        ]
    )
    rc_ok = args_ret_ok.func(args_ret_ok)
    json_payload = json.loads(capsys.readouterr().out)
    file_payload = json.loads(ret_out_file.read_text(encoding="utf-8"))
    assert rc_ok == 0
    assert json_payload["pak"]["authority"] == "host_policy_gated"
    assert file_payload["pak"]["authority"] == "host_policy_gated"
    assert json_payload["pak"] == file_payload["pak"]


def test_r3_b3_and_r1_empty_headers_multi_hold_markers_and_cross_path_guard_cancel(tmp_path):
    """Covers Codex R3-B3, Claude R1, Claude R2(a), and Codex R3-M3:
    1. Empty '' headers on an agent-scoped hold MUST NOT be treated as '{}': hold is discarded,
       revocation reports cancelled_revocation_incomplete, no revoked:v1 marker is written,
       and repairing headers lets retry finish revoking the agent grant.
    2. Multi-hold completion markers: cancel hold A -> cancel hold B -> grant new approval ->
       retry cancel B leaves new approval active (composite PK verification).
    3. Guard cancellation via revoke_session(..., cancelled_pending_id=...) writes the marker
       so a subsequent transfer cancellation retry does NOT wipe approvals granted afterward.
    """
    # 1. Agent-scoped hold with empty '' raw_request_headers.
    db1 = tmp_path / "empty_hdrs.db"
    store1 = PendingStore(str(db1))
    agent_hdrs = {"x-tokenpak-agent": "agent-alpha", "x-tokenpak-fleet": "fleet-1"}
    h_agent = store1.store(
        session_id="r3-agent-sess",
        body=json.dumps(_large_request()).encode("utf-8"),
        headers=agent_hdrs,
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-sonnet-4-6",
        projected_tokens=40_000,
        projected_cost_usd=2.5,
    )
    appr1 = ContextApprovals(db1)
    agent_model_k = scope_key("r3-agent-sess", h_agent.model, agent_hdrs)
    agent_sess_k = scope_key("r3-agent-sess", "", agent_hdrs)
    appr1.create(
        agent_model_k,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_agent.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=agent_sess_k,
    )
    # Corrupt headers to empty string ''!
    with sqlite3.connect(str(db1)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = '' WHERE pending_id = ?",
            (h_agent.pending_id,),
        )
        conn.commit()

    res_empty = cancel_held_transfer(h_agent.pending_id, audit_db_path=str(db1))
    assert res_empty.status == "cancelled_revocation_incomplete"
    assert res_empty.reason == "corrupted_hold_headers"
    # Hold IS discarded (replay & transfer stopped!), agent grant untouched, NO revoked:v1 marker!
    with sqlite3.connect(str(db1)) as conn:
        st = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_agent.pending_id,)
        ).fetchone()[0]
        marker = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
            (f"cancel:{h_agent.pending_id}",),
        ).fetchone()
    assert st == "discarded" and marker is None
    assert appr1.active(agent_model_k) is True

    # Repair headers and retry -> completes revocation & records marker!
    with sqlite3.connect(str(db1)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = ? WHERE pending_id = ?",
            (json.dumps(agent_hdrs), h_agent.pending_id),
        )
        conn.commit()
    res_fixed = cancel_held_transfer(h_agent.pending_id, audit_db_path=str(db1))
    assert res_fixed.status == "cancelled" and res_fixed.reason == "hold_cancelled"
    assert appr1.active(agent_model_k) is False

    # 2. Claude R2(a): cancel hold A -> cancel hold B -> grant new approval -> retry cancel B.
    db2 = tmp_path / "multi_hold.db"
    _, h_a = _store_hold(db2, session_id="r3-multi")
    _, h_b = _store_hold(db2, session_id="r3-multi")
    appr2 = ContextApprovals(db2)
    k_m = scope_key("r3-multi", h_a.model, h_a.raw_request_headers)
    k_s = scope_key("r3-multi", "", h_a.raw_request_headers)
    appr2.create(
        k_m,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_a.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_s,
    )
    assert cancel_held_transfer(h_a.pending_id, audit_db_path=str(db2)).status == "cancelled"
    assert cancel_held_transfer(h_b.pending_id, audit_db_path=str(db2)).status == "cancelled"
    assert appr2.active(k_m) is False

    # Grant new approval AFTER both cancellations, then retry cancel B!
    appr2.create(
        k_m,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_b.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_s,
    )
    assert appr2.active(k_m) is True
    retry_b = cancel_held_transfer(h_b.pending_id, audit_db_path=str(db2))
    assert retry_b.status == "cancelled" and retry_b.reason == "hold_already_cancelled"
    assert appr2.active(k_m) is True

    # 3. Codex R3-M3: guard cancellation via revoke_session(cancelled_pending_id=...) prevents
    # a later transfer cancel retry from wiping approvals granted after the guard cancel.
    db3 = tmp_path / "cross_path.db"
    store3, h_g = _store_hold(db3, session_id="r3-guard-cancel")
    appr3 = ContextApprovals(db3)
    k_gm = scope_key("r3-guard-cancel", h_g.model, h_g.raw_request_headers)
    k_gs = scope_key("r3-guard-cancel", "", h_g.raw_request_headers)
    appr3.create(
        k_gm,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_g.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_gs,
    )
    store3.discard(h_g.pending_id)
    appr3.revoke_session(
        k_gs, k_gm, session_id="r3-guard-cancel", cancelled_pending_id=h_g.pending_id
    )
    assert appr3.active(k_gm) is False
    # New approval granted later in the session:
    appr3.create(
        k_gm,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_g.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_gs,
    )
    later_retry = cancel_held_transfer(h_g.pending_id, audit_db_path=str(db3))
    assert later_retry.status == "cancelled" and later_retry.reason == "hold_already_cancelled"
    assert appr3.active(k_gm) is True


def test_r3_b4_and_s4_strict_commit_record_pak_summary_and_zero_byte_sidecar(tmp_path):
    """Covers Codex R3-B4 & Claude S4/R2(a):
    1. Deleting the SQLite `transfer:` row makes retrieval reject (stage_nonce requires commit record).
    2. Malformed JSON in SQLite `transfer:` row rejects cleanly (never falls back to legacy).
    3. Tampering persisted pak['summary'] so it differs from seed_prompt rejects cleanly.
    4. Existing zero-byte delivery status sidecar rejects cleanly (distinct from missing sidecar).
    """
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"

    # Case 1 & 2: deleted vs malformed transfer: commit record.
    _, h1 = _store_hold(db, session_id="r3-b4-1")
    prev1 = preview_held_transfer(h1.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert (
        confirm_held_transfer(prev1.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )

    # Tamper commit record to malformed JSON -> rejected!
    with sqlite3.connect(str(db)) as conn:
        orig_row = conn.execute(
            "SELECT reply_hash, used_at FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{h1.pending_id}",),
        ).fetchone()
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = '{bad-json' WHERE scope_key = ?",
            (f"transfer:{h1.pending_id}",),
        )
        conn.commit()
    assert (
        retrieve_committed_transfer(h1.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )

    # Delete transfer: row completely -> rejected (stage_nonce requires commit binding)!
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "DELETE FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{h1.pending_id}",),
        )
        conn.commit()
    assert (
        retrieve_committed_transfer(h1.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )

    # Restore valid commit row -> retrieval succeeds again!
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "INSERT INTO expired_approval_uses VALUES (?, ?, ?)",
            (f"transfer:{h1.pending_id}", orig_row[0], orig_row[1]),
        )
        conn.commit()
    assert (
        retrieve_committed_transfer(h1.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is not None
    )

    # Case 3: Zero-byte existing sidecar file -> rejected as corrupt!
    status_p = ht._status_path(
        h1.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    status_p.write_bytes(b"")
    assert (
        retrieve_committed_transfer(h1.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )

    # Case 4: Persisted pak['summary'] tampered while seed_prompt unchanged -> rejected!
    _, h2 = _store_hold(db, session_id="r3-b4-2")
    prev2 = preview_held_transfer(h2.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert (
        confirm_held_transfer(prev2.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )
    final_p2 = ht._transfer_path(
        h2.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    raw2 = json.loads(final_p2.read_text(encoding="utf-8"))
    raw2["pak"]["summary"] = "TAMPERED SUMMARY DIFFERENT FROM SEED_PROMPT"
    final_p2.write_text(json.dumps(raw2), encoding="utf-8")
    assert (
        retrieve_committed_transfer(h2.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )


def test_r3_b5_bounded_decompression_and_corrupt_gzip_rejected_at_sqlite_boundary(
    tmp_path, monkeypatch
):
    """Enforces 32 MiB cap and corrupt-gzip handling directly at PendingStore._row_to_pending()."""
    from tokenpak.proxy.tokenpak_guard import pending as pending_mod

    db = tmp_path / "spend_guard.db"
    _, h_big = _store_hold(db, session_id="r3-b5-big")

    # 1. Oversized stored body rejected before preview using reduced limit.
    monkeypatch.setattr(pending_mod, "_MAX_RAW_REQUEST_BYTES", 1024)
    with pytest.raises(TransferRejectedError) as exc_big:
        preview_held_transfer(h_big.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert exc_big.value.code == "hold_body_too_large"
    monkeypatch.undo()

    # 2. Corrupted gzip bytes in raw_request_blob -> structured TransferRejectedError (not BadGzipFile).
    _, h_bad = _store_hold(db, session_id="r3-b5-bad")
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
            (b"not-valid-gzip-bytes", h_bad.pending_id),
        )
        conn.commit()
    with pytest.raises(TransferRejectedError) as exc_bad:
        preview_held_transfer(h_bad.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert exc_bad.value.code == "corrupted_hold_body"


def test_r3_b6_and_s2_s3_s6_reconciles_concurrent_promotion_and_handles_post_commit_errors(
    tmp_path, monkeypatch
):
    """Covers Codex R3-B6 and Claude S2, S3, S6:
    1. Concurrent retrieve promoting stage->final before confirmation finishes Phase 3 still
       returns seed_retrievable=True and the actual verified final_path (never staging path!).
    2. Post-commit DB read failure never propagates an unhandled exception after SQLite commit.
    3. Commit raising + get_by_id failing preserves staging file and returns commit_outcome_unknown.
    4. _stage_path requires keyword-only nonce and transfer_dir.
    """
    from tokenpak.proxy import _handoff_transfer as ht

    # S6: keyword-only _stage_path
    with pytest.raises(TypeError):
        ht._stage_path("tpg_1", "bad-positional")  # type: ignore[misc]

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"

    # 1. Concurrent retrieve promotes stage->final right after SQLite commit, before confirm promotes!
    _, h1 = _store_hold(db, session_id="r3-b6-promote-race")
    prev1 = preview_held_transfer(h1.pending_id, destination="agent:dest", audit_db_path=str(db))
    real_commit = PendingStore._commit_transfer

    def commit_then_concurrent_retrieve(self, *args, **kwargs):
        out = real_commit(self, *args, **kwargs)
        # Another process calls retrieve immediately after COMMIT, promoting stage -> final!
        rec = retrieve_committed_transfer(
            h1.pending_id, audit_db_path=str(db), transfer_dir=transfers
        )
        assert rec is not None
        return out

    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_then_concurrent_retrieve)
    # Also simulate post-commit _get_transfer_commit_record raising (S2)!
    real_get_rec = PendingStore._get_transfer_commit_record
    calls = {"n": 0}

    def fail_on_second_read(self, pending_id):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise sqlite3.OperationalError("simulated post-commit read failure")
        return real_get_rec(self, pending_id)

    monkeypatch.setattr(PendingStore, "_get_transfer_commit_record", fail_on_second_read)
    res1 = confirm_held_transfer(prev1.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    monkeypatch.setattr(PendingStore, "_get_transfer_commit_record", real_get_rec)

    expected_final = ht._transfer_path(
        h1.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    assert res1.status == "transferred"
    assert res1.seed_retrievable is True
    assert res1.transfer_path == str(expected_final)
    assert expected_final.is_file()

    # 2. Commit raises AND post-commit DB re-read raises -> preserves staging & commit_outcome_unknown!
    _, h2 = _store_hold(db, session_id="r3-b6-unknown")
    prev2 = preview_held_transfer(h2.pending_id, destination="agent:dest", audit_db_path=str(db))

    def fail_commit(self, *args, **kwargs):
        raise sqlite3.OperationalError("db disconnect mid-commit")

    real_get_gen = PendingStore._get_with_generation
    gen_calls = {"n": 0}

    def fail_reread_gen(self, pid):
        gen_calls["n"] += 1
        if gen_calls["n"] >= 2:
            raise sqlite3.OperationalError("db still unreachable")
        return real_get_gen(self, pid)

    monkeypatch.setattr(PendingStore, "_commit_transfer", fail_commit)
    monkeypatch.setattr(PendingStore, "_get_with_generation", fail_reread_gen)
    res2 = confirm_held_transfer(prev2.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    monkeypatch.setattr(PendingStore, "_get_with_generation", real_get_gen)

    assert res2.status == "rejected" and res2.reason == "commit_outcome_unknown"
    # Stage file must NOT be deleted when outcome is unknown!
    assert len(list(transfers.glob(f"staging_{ht._hold_file_key(h2.pending_id)}_*.json"))) == 1


def test_r3_r1_sibling_corrupted_headers_and_s5_corrupted_final_preserves_stage(
    tmp_path, monkeypatch
):
    """Covers Claude R1 (related: corrupted sibling hold headers) and Claude S5 (corrupted
    final_path alongside failed promotion must NOT delete the valid stage file)."""
    import os

    from tokenpak.proxy import _handoff_transfer as ht

    # 1. Sibling hold in same session with corrupted headers: target hold discarded, identifiable
    # grant revoked, reports cancelled_revocation_incomplete, and omits revoked:v1 marker!
    db1 = tmp_path / "sibling_bad.db"
    store1, h_good = _store_hold(db1, session_id="r3-sib")
    h_bad_sib = store1.store(
        session_id="r3-sib",
        body=json.dumps(_large_request()).encode("utf-8"),
        headers={"x-tokenpak-session": "r3-sib"},
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-opus-4-6",
        projected_tokens=40_000,
        projected_cost_usd=2.5,
    )
    appr1 = ContextApprovals(db1)
    hdrs = h_good.raw_request_headers
    k_good = scope_key("r3-sib", h_good.model, hdrs)
    k_sess = scope_key("r3-sib", "", hdrs)
    appr1.create(
        k_good,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_good.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_sess,
    )
    with sqlite3.connect(str(db1)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = '' WHERE pending_id = ?",
            (h_bad_sib.pending_id,),
        )
        conn.commit()
    res_sib = cancel_held_transfer(h_good.pending_id, audit_db_path=str(db1))
    assert res_sib.status == "cancelled_revocation_incomplete"
    assert res_sib.reason == "corrupted_session_hold_headers"
    assert appr1.active(k_good) is False  # identifiable grant WAS revoked!
    with sqlite3.connect(str(db1)) as conn:
        marker = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
            (f"cancel:{h_good.pending_id}",),
        ).fetchone()
    assert marker is None

    # 2. Claude S5: corrupted final_path + failed promotion preserves the valid legacy stage file!
    db2 = tmp_path / "s5.db"
    transfers = tmp_path / "transfers"
    _, h_s5 = _store_hold(db2, session_id="r3-s5")
    prev = preview_held_transfer(h_s5.pending_id, destination="agent:dest", audit_db_path=str(db2))
    assert (
        confirm_held_transfer(prev.binding, audit_db_path=str(db2), transfer_dir=transfers).status
        == "transferred"
    )
    final_p = ht._transfer_path(
        h_s5.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db2)
    )
    valid_bytes = final_p.read_bytes()
    final_p.unlink()
    # Turn into an older nonce-less transfer with a corrupted final file and valid legacy stage:
    legacy_final_p = ht._transfer_path(h_s5.pending_id, transfers)
    legacy_stage = ht._stage_path(h_s5.pending_id, nonce=None, transfer_dir=transfers)
    legacy_data = json.loads(valid_bytes.decode("utf-8"))
    legacy_data.pop("stage_nonce", None)
    legacy_data.pop("store_fingerprint", None)
    legacy_stage.write_text(json.dumps(legacy_data), encoding="utf-8")
    legacy_final_p.write_text("{corrupted-final", encoding="utf-8")
    with sqlite3.connect(str(db2)) as conn:
        conn.execute(
            "DELETE FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{h_s5.pending_id}",),
        )
        conn.commit()

    real_replace = os.replace
    monkeypatch.setattr(
        os,
        "replace",
        lambda s, d: (
            (_ for _ in ()).throw(OSError("promote blocked"))
            if Path(d) == legacy_final_p
            else real_replace(s, d)
        ),
    )
    rec = retrieve_committed_transfer(
        h_s5.pending_id, audit_db_path=str(db2), transfer_dir=transfers
    )
    monkeypatch.setattr(os, "replace", real_replace)
    assert rec is not None and rec.seed_digest == prev.binding.seed_digest
    assert legacy_stage.exists()  # NOT deleted because final_path did NOT verify!


# ---------------------------------------------------------------------------
# DR-2 Round 4 regression tests: R4-B1..R4-B4, Claude B2, R4-M2..R4-M4
# ---------------------------------------------------------------------------


def test_r4_b1_atomic_guard_cancel_tpk_cancel_unscoped_fallback_and_transfer_race(tmp_path):
    """Orchestrator-level tests for Codex R4-B1 & Claude N2:
    (a) [TPK: cancel] -> new grant -> transfer cancel retry preserves the new grant.
    (b) Agent-scoped negative reply resolving an unscoped fallback hold revokes original hold's grant.
    (c) Competing transfer winning before guard cancel does NOT write revoked:v1 or report cancelled.
    """
    from tokenpak.proxy.tokenpak_guard.orchestrator import prepare_inbound as evaluate_inbound
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig as SpendGuardConfig

    # (a) [TPK: cancel] through evaluate_inbound writes revoked:v1 so retry keeps later grant!
    db_a = tmp_path / "r4_b1_a.db"
    _, h_a = _store_hold(db_a, session_id="r4-tpk-cancel")
    appr_a = ContextApprovals(db_a)
    hdrs_a = h_a.raw_request_headers
    k_am = scope_key("r4-tpk-cancel", h_a.model, hdrs_a)
    k_as = scope_key("r4-tpk-cancel", "", hdrs_a)
    appr_a.create(
        k_am,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_a.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_as,
    )
    cfg_a = SpendGuardConfig(
        enabled=True, audit_db_path=str(db_a), block_tokens=5_000, block_cost_usd=0.05
    )
    cancel_body = json.dumps(
        {"model": h_a.model, "messages": [{"role": "user", "content": "[TPK: cancel]"}]}
    ).encode("utf-8")
    res_a = evaluate_inbound(
        cancel_body,
        h_a.model,
        "r4-tpk-cancel",
        dict(hdrs_a),
        config=cfg_a,
    )
    assert res_a.outcome is not None and res_a.outcome.kind == "cancel"
    assert appr_a.active(k_am) is False
    # Grant a NEW approval later -> transfer cancel retry MUST preserve it!
    appr_a.create(
        k_am,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_a.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_as,
    )
    retry_a = cancel_held_transfer(h_a.pending_id, audit_db_path=str(db_a))
    assert retry_a.status == "cancelled" and retry_a.reason == "hold_already_cancelled"
    assert appr_a.active(k_am) is True

    # (b) Agent-scoped negative reply resolving unscoped fallback hold revokes original hold's grant!
    db_b = tmp_path / "r4_b1_b.db"
    store_b = PendingStore(str(db_b))
    h_unscoped = store_b.store(
        session_id="r4-fallback",
        body=json.dumps(_large_request()).encode("utf-8"),
        headers={},
        target_url="https://api.anthropic.com/v1/messages",
        provider="anthropic",
        model="claude-sonnet-4-6",
        projected_tokens=40_000,
        projected_cost_usd=2.5,
    )
    appr_b = ContextApprovals(db_b)
    k_orig_m = scope_key("r4-fallback", h_unscoped.model, {})
    k_orig_s = scope_key("r4-fallback", "", {})
    appr_b.create(
        k_orig_m,
        TIPDirective(allow_scope="15m"),
        RiskEstimate(h_unscoped.model, 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=k_orig_s,
    )
    cfg_b = SpendGuardConfig(
        enabled=True, audit_db_path=str(db_b), block_tokens=5_000, block_cost_usd=0.05
    )
    no_body = json.dumps(
        {"model": h_unscoped.model, "messages": [{"role": "user", "content": "no"}]}
    ).encode("utf-8")
    res_b = evaluate_inbound(
        no_body,
        h_unscoped.model,
        "r4-fallback",
        {"x-tokenpak-agent": "agent-sub"},
        config=cfg_b,
    )
    assert res_b.outcome is not None and res_b.outcome.kind == "cancel"
    assert appr_b.active(k_orig_m) is False

    # (c) Competing transfer winning before guard cancel MUST NOT write revoked:v1 or report cancelled!
    db_c = tmp_path / "r4_b1_c.db"
    transfers_c = tmp_path / "transfers_c"
    store_c, h_c = _store_hold(db_c, session_id="r4-race-guard")
    prev_c = preview_held_transfer(
        h_c.pending_id, destination="agent:dest", audit_db_path=str(db_c)
    )

    # Hook latest_hold so transfer commits RIGHT AFTER guard reads the pending hold!
    real_latest = PendingStore.latest_hold
    raced = {"done": False}

    def latest_then_transfer(self, *args, **kwargs):
        got = real_latest(self, *args, **kwargs)
        if got is not None and got.pending_id == h_c.pending_id and not raced["done"]:
            raced["done"] = True
            tr = confirm_held_transfer(
                prev_c.binding, audit_db_path=str(db_c), transfer_dir=transfers_c
            )
            assert tr.status == "transferred"
        return got

    cfg_c = SpendGuardConfig(
        enabled=True, audit_db_path=str(db_c), block_tokens=5_000, block_cost_usd=0.05
    )
    no_body_c = json.dumps(
        {"model": h_c.model, "messages": [{"role": "user", "content": "no"}]}
    ).encode("utf-8")
    orig_latest = PendingStore.latest_hold
    PendingStore.latest_hold = latest_then_transfer  # type: ignore[method-assign]
    try:
        res_c = evaluate_inbound(
            no_body_c,
            h_c.model,
            "r4-race-guard",
            dict(h_c.raw_request_headers),
            config=cfg_c,
        )
    finally:
        PendingStore.latest_hold = orig_latest  # type: ignore[method-assign]

    # The "no" is answered locally. As a new request it would go to the provider.
    assert res_c.outcome is not None and res_c.outcome.kind == "block"
    assert res_c.outcome.http_status == 402
    assert json.loads(res_c.outcome.response_body)["error"]["reason"] == "hold_already_transferred"
    with sqlite3.connect(str(db_c)) as conn:
        marker = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
            (f"cancel:{h_c.pending_id}",),
        ).fetchone()
    assert marker is None
    # (d) Competing transfer winning before [TPK: cancel] ALSO MUST NOT write revoked:v1 or cancel!
    db_d = tmp_path / "r4_b1_d.db"
    transfers_d = tmp_path / "transfers_d"
    _, h_d = _store_hold(db_d, session_id="r4-race-tpk-cancel")
    prev_d = preview_held_transfer(
        h_d.pending_id, destination="agent:dest", audit_db_path=str(db_d)
    )
    raced_d = {"done": False}

    def latest_then_transfer_d(self, *args, **kwargs):
        got = real_latest(self, *args, **kwargs)
        if got is not None and got.pending_id == h_d.pending_id and not raced_d["done"]:
            raced_d["done"] = True
            tr = confirm_held_transfer(
                prev_d.binding, audit_db_path=str(db_d), transfer_dir=transfers_d
            )
            assert tr.status == "transferred"
        return got

    cfg_d = SpendGuardConfig(
        enabled=True, audit_db_path=str(db_d), block_tokens=5_000, block_cost_usd=0.05
    )
    tpk_cancel_body = json.dumps(
        {"model": h_d.model, "messages": [{"role": "user", "content": "[TPK: cancel]"}]}
    ).encode("utf-8")
    PendingStore.latest_hold = latest_then_transfer_d  # type: ignore[method-assign]
    try:
        res_d = evaluate_inbound(
            tpk_cancel_body,
            h_d.model,
            "r4-race-tpk-cancel",
            dict(h_d.raw_request_headers),
            config=cfg_d,
        )
    finally:
        PendingStore.latest_hold = orig_latest  # type: ignore[method-assign]

    assert res_d.outcome is not None and res_d.outcome.kind == "block"
    assert res_d.outcome.http_status == 402
    with sqlite3.connect(str(db_d)) as conn:
        marker_d = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
            (f"cancel:{h_d.pending_id}",),
        ).fetchone()
    assert marker_d is None
    assert (
        retrieve_committed_transfer(
            h_d.pending_id, audit_db_path=str(db_d), transfer_dir=transfers_d
        )
        is not None
    )


@pytest.mark.parametrize("bad_mode", ["absent", "invalid"])
def test_r4_b2_ambiguous_commit_reread_preserves_staging_and_reports_unknown(
    tmp_path, monkeypatch, bad_mode
):
    """After a SQLite commit followed by an exception, an absent or invalid commit record
    MUST preserve staging and return commit_outcome_unknown (never delete staging!)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id=f"r4-b2-{bad_mode}")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_commit = PendingStore._commit_transfer

    def commit_corrupt_and_raise(self, *args, **kwargs):
        real_commit(self, *args, **kwargs)
        with sqlite3.connect(str(db)) as conn:
            if bad_mode == "absent":
                conn.execute(
                    "DELETE FROM expired_approval_uses WHERE scope_key = ?",
                    (f"transfer:{held.pending_id}",),
                )
            else:
                conn.execute(
                    "UPDATE expired_approval_uses SET reply_hash = '{corrupt' WHERE scope_key = ?",
                    (f"transfer:{held.pending_id}",),
                )
            conn.commit()
        raise sqlite3.OperationalError("simulated post-commit drop")

    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_corrupt_and_raise)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "rejected" and res.reason == "commit_outcome_unknown"
    stages = list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))
    assert len(stages) == 1


def test_r4_b3_cloned_stores_sharing_transfer_dir_stay_isolated_and_strict_fingerprint(tmp_path):
    """Two cloned SQLite stores sharing one transfer_dir must namespace final artifacts and
    sidecars so neither overwrites the other, and missing store_fingerprint in seed file is rejected."""
    import shutil

    from tokenpak.proxy import _handoff_transfer as ht

    db_a = tmp_path / "store_a.db"
    db_b = tmp_path / "store_b.db"
    transfers = tmp_path / "shared_transfers"
    _, held = _store_hold(db_a, session_id="r4-clone")
    # Backup SQLite online so WAL writes are copied cleanly into store_b.db.
    reset_schema_cache_for_testing()
    with sqlite3.connect(str(db_a)) as src_conn, sqlite3.connect(str(db_b)) as dst_conn:
        src_conn.backup(dst_conn)

    prev_a = preview_held_transfer(
        held.pending_id, destination="agent:dest-a", audit_db_path=str(db_a)
    )
    prev_b = preview_held_transfer(
        held.pending_id, destination="agent:dest-b", audit_db_path=str(db_b)
    )
    res_a = confirm_held_transfer(prev_a.binding, audit_db_path=str(db_a), transfer_dir=transfers)
    res_b = confirm_held_transfer(prev_b.binding, audit_db_path=str(db_b), transfer_dir=transfers)
    assert res_a.status == "transferred" and res_b.status == "transferred"

    rec_a = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db_a), transfer_dir=transfers
    )
    rec_b = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db_b), transfer_dir=transfers
    )
    assert rec_a is not None and rec_a.destination == "agent:dest-a"
    assert rec_b is not None and rec_b.destination == "agent:dest-b"

    # Claude N4: removing store_fingerprint from seed file when commit record has one MUST reject!
    final_a = ht._transfer_path(
        held.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db_a)
    )
    raw = json.loads(final_a.read_text(encoding="utf-8"))
    raw.pop("store_fingerprint", None)
    final_a.write_text(json.dumps(raw), encoding="utf-8")
    assert (
        retrieve_committed_transfer(
            held.pending_id, audit_db_path=str(db_a), transfer_dir=transfers
        )
        is None
    )


def test_r4_b4_cli_preview_json_never_emits_ungated_instructions_changed_pak(tmp_path, capsys):
    """CLI --preview --json MUST NOT emit an ungated instructions_changed Pak readable by v1."""
    db = tmp_path / "spend_guard.db"
    _, held = _store_hold(db, session_id="r4-prev-gate", body=_withdrawn_request())
    parser = build_parser()
    args = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--json",
        ]
    )
    rc = args.func(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["status"] == "preview"
    assert payload["authorization_required"] is True
    assert "pak" not in payload
    assert "Instructions changed." in payload["seed_prompt"]


def test_r4_claude_b2_store_enforces_32mib_cap_and_corrupted_row_does_not_break_guard(
    tmp_path, monkeypatch
):
    """Claude B2: PendingStore.store() enforces _MAX_RAW_REQUEST_BYTES, and a single corrupted
    row in pending_requests never crashes lookup/listing for other holds or bypasses Spend Guard."""
    from tokenpak.proxy.tokenpak_guard import pending as pending_mod
    from tokenpak.proxy.tokenpak_guard.orchestrator import prepare_inbound as evaluate_inbound
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig as SpendGuardConfig

    db = tmp_path / "b2_guard.db"
    store = PendingStore(str(db))

    # 1. Write-side cap matches read-side cap.
    monkeypatch.setattr(pending_mod, "_MAX_RAW_REQUEST_BYTES", 512)
    with pytest.raises(pending_mod.HoldDataError) as exc_cap:
        store.store(
            session_id="b2-cap",
            body=b"x" * 1024,
            headers={},
            target_url="https://api.anthropic.com/v1/messages",
            provider="anthropic",
            model="claude-sonnet-4-6",
            projected_tokens=100,
            projected_cost_usd=0.01,
        )
    assert exc_cap.value.code == "hold_body_too_large"
    monkeypatch.undo()

    # 2. A newer corrupted row in the same session fences older holds in that session, while
    # unrelated sessions remain discoverable and new expensive requests STILL block (HTTP 402)!
    _, valid_other_sess = _store_hold(db, session_id="b2-other-clean")
    _, valid_hold = _store_hold(db, session_id="b2-mixed")
    _, corrupt_hold = _store_hold(db, session_id="b2-mixed")
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers = '{bad', raw_request_blob = ? "
            "WHERE pending_id = ?",
            (b"not-gzip", corrupt_hold.pending_id),
        )
        conn.commit()

    # Older hold in b2-mixed is fenced by the newer corrupt row (returns None, never wrong replay),
    # while unrelated session b2-other-clean remains cleanly discoverable!
    assert (
        store.latest_hold(
            "b2-mixed", model=valid_hold.model, headers=valid_hold.raw_request_headers
        )
        is None
    )
    found_other = store.latest_hold(
        "b2-other-clean",
        model=valid_other_sess.model,
        headers=valid_other_sess.raw_request_headers,
    )
    assert found_other is not None and found_other.pending_id == valid_other_sess.pending_id

    # Guard evaluation on a new expensive request STILL blocks it (never lets it pass unguarded)!
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate as guard_evaluate

    cfg = SpendGuardConfig(
        enabled=True, audit_db_path=str(db), block_tokens=5_000, block_cost_usd=0.05
    )
    outcome = guard_evaluate(
        json.dumps(_large_request()).encode("utf-8"),
        "claude-opus-4-6",
        "b2-mixed",
        {"x-tokenpak-session": "b2-mixed"},
        target_url="https://api.anthropic.com/v1/messages",
        config=cfg,
    )
    assert outcome.kind == "block" and outcome.http_status == 402


def test_r4_m2_and_m3_commit_expiry_generation_and_sidecar_retrievability(tmp_path, monkeypatch):
    """Covers Codex R4-M2 (commit-record expires_at + current SQLite generation check) and
    Codex R4-M3 (confirm_held_transfer checks BOTH seed AND sidecar before seed_retrievable=True)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"

    # R4-M2(a): mismatched commit-record expires_at -> retrieve returns None.
    _, h1 = _store_hold(db, session_id="r4-m2-exp")
    prev1 = preview_held_transfer(h1.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert (
        confirm_held_transfer(prev1.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )
    with sqlite3.connect(str(db)) as conn:
        raw_meta = json.loads(
            conn.execute(
                "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
                (f"transfer:{h1.pending_id}",),
            ).fetchone()[0]
        )
        raw_meta["expires_at"] = float(raw_meta["expires_at"]) + 123.0
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
            (json.dumps(raw_meta), f"transfer:{h1.pending_id}"),
        )
        conn.commit()
    assert (
        retrieve_committed_transfer(h1.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )

    # R4-M2(b): changed SQLite rowid (generation) -> retrieve returns None.
    _, h2 = _store_hold(db, session_id="r4-m2-gen")
    prev2 = preview_held_transfer(h2.pending_id, destination="agent:dest", audit_db_path=str(db))
    assert (
        confirm_held_transfer(prev2.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET rowid = rowid + 1000 WHERE pending_id = ?",
            (h2.pending_id,),
        )
        conn.commit()
    assert (
        retrieve_committed_transfer(h2.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )

    # R4-M3: pre-existing corrupt sidecar + failed status write -> seed_retrievable=False!
    _, h3 = _store_hold(db, session_id="r4-m3-sidecar")
    prev3 = preview_held_transfer(h3.pending_id, destination="agent:dest", audit_db_path=str(db))
    status_p3 = ht._status_path(
        h3.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db)
    )
    status_p3.parent.mkdir(parents=True, exist_ok=True)
    status_p3.write_bytes(b"")  # invalid zero-byte sidecar already on disk!
    real_write_status = ht._write_delivery_status
    monkeypatch.setattr(
        ht,
        "_write_delivery_status",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("status write blocked")),
    )
    res3 = confirm_held_transfer(prev3.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(ht, "_write_delivery_status", real_write_status)
    assert res3.status_persisted is False
    assert res3.seed_retrievable is False
    assert (
        retrieve_committed_transfer(h3.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )


def test_r4_n1_commit_exception_with_different_winning_nonce_cleans_own_stage_and_returns_unavailable(
    tmp_path, monkeypatch
):
    """Claude N1: when commit raises and re-read finds a valid commit record naming a DIFFERENT
    winning nonce, delete ONLY this attempt's stage file and return hold_unavailable."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r4-n1-diff-nonce")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_commit = PendingStore._commit_transfer

    def other_winner_then_raise(self, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["stage_nonce"] = "f" * 32  # another attempt's winning nonce
        real_commit(self, *args, **kwargs)
        raise sqlite3.OperationalError("simulated timeout after another winner committed")

    monkeypatch.setattr(PendingStore, "_commit_transfer", other_winner_then_raise)
    res = confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers)
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "rejected" and res.reason == "hold_unavailable"
    assert list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json")) == []


# ---------------------------------------------------------------------------
# DR-2 Round 5 regression tests: R5-B1..R5-B5, R5-M1, R5-M2, Claude R5-B1/B2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corrupt_kind", ["corrupt_body", "corrupt_headers", "settled_corrupt_headers"]
)
def test_r5_b1_newer_corrupt_hold_fences_older_hold_and_tpk_cancel_fails_closed(
    tmp_path, corrupt_kind
):
    """Claude R5-B2 & Codex R5-B1:
    1. A newer hold with a corrupted gzip body, corrupted headers, or settled+corrupted headers
       MUST fence an older open hold in the same scope so 'yes' NEVER replays the older request.
    2. A single corrupt open hold + [TPK: cancel] MUST NOT falsely report clean 200 cancel while
       the corrupt row stays 'pending'."""
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate as guard_evaluate
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig

    db = tmp_path / f"fence_{corrupt_kind}.db"
    _, older = _store_hold(db, session_id="r5-fence", body=_large_request(task="OLDER TASK"))
    _, newer = _store_hold(db, session_id="r5-fence", body=_large_request(task="NEWER TASK"))
    with sqlite3.connect(str(db)) as conn:
        if corrupt_kind == "corrupt_body":
            conn.execute(
                "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
                (b"broken-gzip", newer.pending_id),
            )
        elif corrupt_kind == "corrupt_headers":
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers = '{bad' WHERE pending_id = ?",
                (newer.pending_id,),
            )
        else:
            conn.execute(
                "UPDATE pending_requests SET status = 'consumed', raw_request_headers = '{bad' "
                "WHERE pending_id = ?",
                (newer.pending_id,),
            )
        conn.commit()

    cfg = TokenPakGuardConfig(
        enabled=True, audit_db_path=str(db), block_tokens=5_000, block_cost_usd=0.05
    )
    yes_body = json.dumps(
        {"model": older.model, "messages": [{"role": "user", "content": "yes"}]}
    ).encode("utf-8")
    out = guard_evaluate(
        yes_body,
        older.model,
        "r5-fence",
        dict(older.raw_request_headers),
        target_url="https://api.anthropic.com/v1/messages",
        config=cfg,
    )
    # MUST NOT replay the older hold!
    assert out.kind != "replay"
    assert out.pending_id != older.pending_id

    # Single corrupt open hold + [TPK: cancel] must NOT falsely return clean 200 cancel!
    db_c = tmp_path / f"corrupt_cancel_{corrupt_kind}.db"
    _, h_c = _store_hold(db_c, session_id="r5-corrupt-cancel")
    with sqlite3.connect(str(db_c)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
            (b"broken-gzip", h_c.pending_id),
        )
        conn.commit()
    cfg_c = TokenPakGuardConfig(
        enabled=True, audit_db_path=str(db_c), block_tokens=5_000, block_cost_usd=0.05
    )
    cancel_body = json.dumps(
        {"model": h_c.model, "messages": [{"role": "user", "content": "[TPK: cancel]"}]}
    ).encode("utf-8")
    out_c = guard_evaluate(
        cancel_body,
        h_c.model,
        "r5-corrupt-cancel",
        dict(h_c.raw_request_headers),
        target_url="https://api.anthropic.com/v1/messages",
        config=cfg_c,
    )
    assert out_c.kind != "cancel" and out_c.http_status == 402


def test_r5_b2_and_m2_post_commit_clone_cannot_steal_stage_and_pre_namespacing_compat(
    tmp_path, monkeypatch
):
    """Codex R5-B2 & R5-M2:
    1. Store A commits with promotion interrupted -> clone A to B AFTER commit -> B retrieves
       first -> B is rejected (None) and CANNOT steal/promote A's stage -> A retrieves cleanly!
    2. A pre-namespacing valid nonce-bearing commit record (no store_fingerprint key) stored at
       legacy un-namespaced transfer_<key>.json remains cleanly retrievable."""
    import os

    from tokenpak.proxy import _handoff_transfer as ht

    db_a = tmp_path / "store_a.db"
    db_b = tmp_path / "store_b.db"
    transfers = tmp_path / "shared_transfers"
    _, held = _store_hold(db_a, session_id="r5-post-clone")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db_a))

    real_replace = os.replace
    final_a = ht._transfer_path(
        held.pending_id, transfers, store_fingerprint=ht._store_fingerprint(db_a)
    )
    monkeypatch.setattr(
        os,
        "replace",
        lambda s, d: (
            (_ for _ in ()).throw(OSError("crash before promote"))
            if Path(d) == final_a
            else real_replace(s, d)
        ),
    )
    res_a = confirm_held_transfer(prev.binding, audit_db_path=str(db_a), transfer_dir=transfers)
    monkeypatch.setattr(os, "replace", real_replace)
    assert res_a.seed_retrievable is True and not final_a.exists()

    # Clone A -> B AFTER commit, BEFORE promotion!
    reset_schema_cache_for_testing()
    with sqlite3.connect(str(db_a)) as src, sqlite3.connect(str(db_b)) as dst:
        src.backup(dst)

    # B tries to retrieve first -> MUST be rejected (commit belongs to store A)!
    assert (
        retrieve_committed_transfer(
            held.pending_id, audit_db_path=str(db_b), transfer_dir=transfers
        )
        is None
    )
    # A's winning stage was NOT stolen -> A retrieves and promotes cleanly!
    rec_a = retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(db_a), transfer_dir=transfers
    )
    assert rec_a is not None and rec_a.seed_digest == prev.binding.seed_digest
    assert final_a.is_file()

    # R5-M2: Pre-namespacing valid nonce-bearing transfer (no store_fingerprint key) at legacy path.
    db_leg = tmp_path / "legacy_upgrade.db"
    transfers_leg = tmp_path / "transfers_leg"
    _, h_leg = _store_hold(db_leg, session_id="r5-legacy-compat")
    prev_leg = preview_held_transfer(
        h_leg.pending_id, destination="agent:dest", audit_db_path=str(db_leg)
    )
    assert (
        confirm_held_transfer(
            prev_leg.binding, audit_db_path=str(db_leg), transfer_dir=transfers_leg
        ).status
        == "transferred"
    )
    fp_leg = ht._store_fingerprint(db_leg)
    ns_final = ht._transfer_path(h_leg.pending_id, transfers_leg, store_fingerprint=fp_leg)
    ns_status = ht._status_path(h_leg.pending_id, transfers_leg, store_fingerprint=fp_leg)
    leg_final = ht._transfer_path(h_leg.pending_id, transfers_leg)
    leg_status = ht._status_path(h_leg.pending_id, transfers_leg)
    # Rewrite into exact pre-namespacing 7603c840 layout (nonce-bearing, no store_fingerprint).
    seed_obj = json.loads(ns_final.read_text(encoding="utf-8"))
    seed_obj.pop("store_fingerprint", None)
    leg_final.write_text(json.dumps(seed_obj), encoding="utf-8")
    leg_status.write_text(ns_status.read_text(encoding="utf-8"), encoding="utf-8")
    ns_final.unlink()
    ns_status.unlink()
    with sqlite3.connect(str(db_leg)) as conn:
        meta = json.loads(
            conn.execute(
                "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
                (f"transfer:{h_leg.pending_id}",),
            ).fetchone()[0]
        )
        meta.pop("store_fingerprint", None)
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
            (json.dumps(meta), f"transfer:{h_leg.pending_id}"),
        )
        conn.commit()
    rec_leg = retrieve_committed_transfer(
        h_leg.pending_id, audit_db_path=str(db_leg), transfer_dir=transfers_leg
    )
    assert rec_leg is not None and rec_leg.seed_digest == prev_leg.binding.seed_digest


@pytest.mark.parametrize(
    "tamper_field", ["expires_at", "generation", "store_fingerprint", "missing_row"]
)
def test_r5_b3_commit_exception_validates_full_recovered_binding_before_delivery(
    tmp_path, monkeypatch, tamper_field
):
    """Codex R5-B3 & Claude m7: after a commit exception, if ANY recovered binding field
    (expires_at, generation, store_fingerprint) mismatches or row is missing, preserve staging,
    NEVER invoke deliver, and return commit_outcome_unknown (seed_retrievable=False)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id=f"r5-b3-{tamper_field}")
    prev = preview_held_transfer(held.pending_id, destination="agent:dest", audit_db_path=str(db))

    real_commit = PendingStore._commit_transfer

    def commit_tamper_and_raise(self, *args, **kwargs):
        real_commit(self, *args, **kwargs)
        with sqlite3.connect(str(db)) as conn:
            if tamper_field == "missing_row":
                conn.execute(
                    "DELETE FROM pending_requests WHERE pending_id = ?", (held.pending_id,)
                )
            else:
                meta = json.loads(
                    conn.execute(
                        "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
                        (f"transfer:{held.pending_id}",),
                    ).fetchone()[0]
                )
                if tamper_field == "expires_at":
                    meta["expires_at"] = float(meta["expires_at"]) + 99.0
                elif tamper_field == "generation":
                    meta["generation"] = int(meta["generation"]) + 10
                elif tamper_field == "store_fingerprint":
                    meta["store_fingerprint"] = "deadbeefdeadbeef"
                conn.execute(
                    "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
                    (json.dumps(meta), f"transfer:{held.pending_id}"),
                )
            conn.commit()
        raise sqlite3.OperationalError("simulated post-commit drop")

    delivered: list = []
    monkeypatch.setattr(PendingStore, "_commit_transfer", commit_tamper_and_raise)
    res = confirm_held_transfer(
        prev.binding,
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c),
        **reader_rights(tmp_path, prev),
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert delivered == []
    assert res.status == "rejected" and res.reason == "commit_outcome_unknown"
    assert res.seed_retrievable is False
    assert len(list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))) == 1


def test_r5_b5_and_b1_explicit_preview_gate_on_ordinary_pak_and_v1_rejects_render_truncated(
    tmp_path, capsys
):
    """Codex R5-B5, Claude m2, and Claude R5-B1:
    1. CLI --preview --json enforces export_transfer_for_reader() whenever --reader-capabilities
       or --authorization-record is explicitly supplied, EVEN on an ordinary single_request Pak!
    2. A real render-truncated Pak (1,084-char selected objective) requires export gating and is
       rejected by the unmodified full-tree 98f76fcc v1 reader."""
    from datetime import datetime, timedelta, timezone

    from tokenpak.core._verified_json import digest as verified_digest
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        AUTHORIZATION_RECORD_SCHEMA_VERSION,
        MIN_ENFORCING_PROTOCOL,
    )

    db = tmp_path / "spend_guard.db"
    transfers = tmp_path / "transfers"
    parser = build_parser()
    now_dt = datetime.now(timezone.utc)

    # 1. Ordinary single_request hold + explicitly supplied host withdrawal record!
    ordinary_req = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 512,
        "messages": [{"role": "user", "content": "Deploy billing/ledger.py to staging."}],
    }
    _, h_ord = _store_hold(db, session_id="r5-ord-prev", body=ordinary_req)

    old_reader_file = tmp_path / "old_reader.json"
    old_reader_file.write_text(
        json.dumps({"reader_id": "agent:dest-v2", "protocol_version": "tokenpak.local.handoff.v1"}),
        encoding="utf-8",
    )
    v2_reader_file = tmp_path / "v2_reader.json"
    v2_reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": MIN_ENFORCING_PROTOCOL,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": AUTHORIZATION_RECORD_SCHEMA_VERSION,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz_withdraw.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r5-ord-prev",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "deploy", "target": "staging"},
                        "state": "withdrawn",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # (a) Explicit authz record with older v1 reader MUST fail closed even on ordinary Pak!
    args_old = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            h_ord.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--reader-capabilities",
            str(old_reader_file),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    rc_old = args_old.func(args_old)
    out_old = json.loads(capsys.readouterr().out)
    assert rc_old == 1 and out_old["status"] == "rejected"
    assert out_old["reason"] == "older_reader_unsupported"

    # (b) Explicit authz record WITHOUT --reader-capabilities MUST fail closed!
    args_inc = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            h_ord.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    rc_inc = args_inc.func(args_inc)
    out_inc = json.loads(capsys.readouterr().out)
    assert rc_inc == 1 and out_inc["status"] == "rejected"

    # (c) Explicit authz record WITH capable v2 reader succeeds with gated host_policy_gated Pak!
    args_ok = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            h_ord.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--reader-capabilities",
            str(v2_reader_file),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    rc_ok = args_ok.func(args_ok)
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0 and out_ok["authorization_required"] is True
    assert out_ok["pak"]["authority"] == "host_policy_gated"
    assert out_ok["pak"]["authorization_control"]["restriction_present"] is True

    # 2. Claude R5-B1: real 1,084-char render-truncated selected objective requires export gate
    # AND unmodified full-tree 98f76fcc v1 reader rejects its exported Pak!
    long_1084 = ("Migrate billing/ledger.py carefully across shards " * 30)[:1_084].strip()
    trunc_req = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 512,
        "messages": [{"role": "user", "content": long_1084}],
    }
    _, h_trunc = _store_hold(db, session_id="r5-trunc-v1", body=trunc_req)
    # Preview JSON without gate omits pak!
    args_tp = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            h_trunc.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--json",
        ]
    )
    rc_tp = args_tp.func(args_tp)
    out_tp = json.loads(capsys.readouterr().out)
    assert rc_tp == 0 and out_tp["authorization_required"] is True and "pak" not in out_tp

    # Confirm + --out with capable v2 reader produces gated Pak rejected by 98f76fcc v1 reader!
    authz_trunc = tmp_path / "authz_trunc.json"
    authz_trunc.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r5-trunc-v1",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    b_t = out_tp["binding"]
    out_trunc_file = tmp_path / "trunc_gated.pak.json"
    args_tc = parser.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            b_t["hold_id"],
            "--destination",
            b_t["destination"],
            "--generation",
            str(b_t["generation"]),
            "--seed-digest",
            b_t["seed_digest"],
            "--expires-at",
            str(b_t["expires_at"]),
            "--confirmation-digest",
            b_t["confirmation_digest"],
            "--confirm",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--out",
            str(out_trunc_file),
            "--reader-capabilities",
            str(v2_reader_file),
            "--authorization-record",
            str(authz_trunc),
            "--json",
        ]
    )
    assert args_tc.func(args_tc) == 0
    capsys.readouterr()
    trunc_pak = json.loads(out_trunc_file.read_text(encoding="utf-8"))["pak"]
    assert trunc_pak["authority"] == "host_policy_gated"
    fact_line = "FACT-1 billing ledger ready"
    wire_trunc = json.dumps(trunc_pak)
    manifest_trunc = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r5-trunc-v1",
        "sha256": verified_digest(wire_trunc),
        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "required": {"FACT-1": verified_digest(fact_line)},
    }
    rc_v1, _, err_v1 = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        wire_trunc,
        manifest_trunc,
        workspace="ws:1",
        revision="rev1",
        session="r5-trunc-v1",
        records={
            "workspace": "ws:1",
            "revision": "rev1",
            "session": "r5-trunc-v1",
            "facts": {"FACT-1": fact_line},
        },
    )
    assert rc_v1 != 0 and ("host_policy_gated" in err_v1 or "PakAuthority" in err_v1)


# ---------------------------------------------------------------------------
# DR-2 Round 6 regression tests: R6-B1..R6-B4 and R6-M1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corrupt_kind", ["corrupt_body", "corrupt_headers"])
@pytest.mark.parametrize("cancel_mode", ["tip_cancel", "negative_reply"])
def test_r6_b1_older_corrupt_hold_with_newer_readable_hold_fails_closed_on_cancel(
    tmp_path, corrupt_kind, cancel_mode
):
    """Codex R6-B1: when an older corrupt open hold coexists with a newer readable open hold
    in the same session, neither bare [TPK: cancel] nor negative reply may return HTTP 200
    or emit a clean 'cancel' audit event while the corrupt hold remains pending."""
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db = tmp_path / f"r6_b1_{corrupt_kind}_{cancel_mode}.db"
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db),
        block_cost_usd=0.01,
        hard_block_cost_usd=100.0,
        reservations_enabled=False,
    )
    session_id = f"r6-b1-{corrupt_kind}-{cancel_mode}"
    hdrs = {"x-tokenpak-session": session_id}
    _, h_old = _store_hold(
        db, session_id=session_id, body=_large_request("Older request to corrupt")
    )
    time.sleep(0.02)
    _, h_new = _store_hold(db, session_id=session_id, body=_large_request("Newer readable request"))

    with sqlite3.connect(str(db)) as conn:
        if corrupt_kind == "corrupt_body":
            conn.execute(
                "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
                (b"\x1f\x8b\x08corrupt-gzip", h_old.pending_id),
            )
        else:
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers = '{bad-json' WHERE pending_id = ?",
                (h_old.pending_id,),
            )
        conn.commit()

    reply_text = "[TPK: cancel]" if cancel_mode == "tip_cancel" else "no"
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": reply_text}],
        }
    ).encode("utf-8")
    out = evaluate(body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)

    assert out.kind == "block"
    assert out.http_status == 402
    assert out.audit_event == "cancel_incomplete"
    payload = json.loads(out.response_body.decode("utf-8"))
    assert payload["error"]["type"] == "tokenpak_guard_cancel_incomplete"

    # The newer readable hold was discarded, while the corrupt hold remains pending,
    # and NO clean 'cancel' audit row was emitted!
    with sqlite3.connect(str(db)) as conn:
        old_status = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_old.pending_id,)
        ).fetchone()[0]
        new_status = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_new.pending_id,)
        ).fetchone()[0]
        audit_events = [
            row[0]
            for row in conn.execute(
                "SELECT event_type FROM spend_guard_audit WHERE session_id = ?", (session_id,)
            ).fetchall()
        ]
    assert old_status == "pending"
    assert new_status == "discarded"
    assert "revocation_incomplete" in audit_events
    assert "cancel" not in audit_events


def test_r6_b2_four_followup_and_selection_omissions_gated_across_cli_bridge_and_v1(
    tmp_path, capsys
):
    """Codex R6-B2: a 4-follow-up hold (follow_ups_omitted=1) MUST set request_truncated=True,
    omit the raw Pak in CLI --preview --json (authorization_required=True), require gating in
    ContextBridge, and be rejected by unmodified 98f76fcc v1 verify_handoff()."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.context.bridge import ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.core._verified_json import digest as verified_digest
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        ExportControlError,
    )
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE
    from tokenpak.protocol.signer import load_or_create_local_signer
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "r6_b2.db"
    transfers = tmp_path / "transfers"
    body_4fu = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 2048,
        "messages": [
            {"role": "user", "content": "Migrate billing/ledger.py carefully."},
            {"role": "assistant", "content": "Starting migration."},
            {"role": "user", "content": "Also check shard 1."},
            {"role": "user", "content": "Also check shard 2."},
            {"role": "user", "content": "Also check shard 3."},
            {"role": "user", "content": "Also check shard 4."},
        ],
    }
    _, h_4fu = _store_hold(db, session_id="r6-b2-4fu", body=body_4fu)

    prev = preview_held_transfer(
        h_4fu.pending_id, destination="agent:dest-v2", audit_db_path=str(db)
    )
    assert prev.pak["reroute_metadata"]["follow_ups_omitted"] == 1
    assert prev.pak["reroute_metadata"]["request_truncated"] is True
    assert ht._requires_authorization_export(prev.pak) is True

    # CLI --preview --json MUST omit the raw Pak and mark authorization_required=True.
    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))
    args_prev = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            h_4fu.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--json",
        ]
    )
    assert args_prev.func(args_prev) == 0
    out_prev = json.loads(capsys.readouterr().out)
    assert out_prev["authorization_required"] is True
    assert "pak" not in out_prev
    assert out_prev["pak_omitted_reason"] == "authorization_export_gate_required"

    # ContextBridge MUST refuse ungated export of the 4-follow-up Pak without authorization_history.
    now_dt = datetime.now(timezone.utc)
    bridge = ContextBridge(ContextStore(tmp_path / "ctx.db"))
    signer = load_or_create_local_signer("agent:claude", tmp_path / "keys")
    with pytest.raises(ExportControlError):
        bridge.publish_handoff(
            signer=signer,
            recipient="agent:dest-v2",
            scope_project="proj",
            workspace="ws:1",
            source_session="r6-b2-4fu",
            revision="rev1",
            continuation_pak=prev.pak,
            now=now_dt,
        )

    # Exported with valid v2 reader + authorization record -> unmodified 98f76fcc v1 REJECTS it!
    v2_reader_file = tmp_path / "v2_reader.json"
    v2_reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz_4fu.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r6-b2-4fu",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out_file = tmp_path / "gated_4fu.pak.json"
    b = out_prev["binding"]
    args_conf = root.parse_args(
        [
            "reroute",
            "transfer",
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
            "--reader-capabilities",
            str(v2_reader_file),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    assert args_conf.func(args_conf) == 0
    capsys.readouterr()
    gated_pak = json.loads(out_file.read_text(encoding="utf-8"))["pak"]
    assert gated_pak["authority"] == "host_policy_gated"

    fact_line = "FACT-1 billing ledger ready"
    wire_gated = json.dumps(gated_pak)
    manifest_gated = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r6-b2-4fu",
        "sha256": verified_digest(wire_gated),
        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "required": {"FACT-1": verified_digest(fact_line)},
    }
    rc_v1, _, err_v1 = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        wire_gated,
        manifest_gated,
        workspace="ws:1",
        revision="rev1",
        session="r6-b2-4fu",
        records={
            "workspace": "ws:1",
            "revision": "rev1",
            "session": "r6-b2-4fu",
            "facts": {"FACT-1": fact_line},
        },
    )
    assert rc_v1 != 0 and ("host_policy_gated" in err_v1 or "PakAuthority" in err_v1)

    # Also verify selection-stage constraints_omitted (>12 constraints) requires export gating.
    constraints_text = " ".join(f"Never edit table_{i}." for i in range(15))
    body_15c = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 2048,
        "messages": [{"role": "user", "content": f"Refactor billing. {constraints_text}"}],
    }
    _, h_15c = _store_hold(db, session_id="r6-b2-15c", body=body_15c)
    prev_15c = preview_held_transfer(
        h_15c.pending_id, destination="agent:dest-v2", audit_db_path=str(db)
    )
    assert prev_15c.pak["reroute_metadata"]["constraints_omitted"] >= 1
    assert ht._requires_authorization_export(prev_15c.pak) is True


@pytest.mark.parametrize(
    "tamper_kind", ["committed_after_expiry", "committed_at_ne_used_at", "changed_request_hash"]
)
def test_r6_b3_commit_exception_rejects_bad_committed_at_or_live_request_hash(
    tmp_path, monkeypatch, tamper_kind
):
    """Codex R6-B3: after a commit exception, recovered committed_at > expires_at,
    committed_at != used_at, or changed live SQLite request_hash MUST preserve staging,
    skip deliver(), and return commit_outcome_unknown (seed_retrievable=False)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / f"r6_b3_{tamper_kind}.db"
    transfers = tmp_path / f"transfers_{tamper_kind}"
    _, held = _store_hold(db, session_id=f"r6-b3-{tamper_kind}")
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b3", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer

    def _commit_then_tamper_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT reply_hash, used_at FROM expired_approval_uses WHERE scope_key = ?",
                (f"transfer:{held.pending_id}",),
            ).fetchone()
            meta = json.loads(row[0])
            used_at = row[1]
            if tamper_kind == "committed_after_expiry":
                bad_ts = float(meta["expires_at"]) + 60.0
                meta["committed_at"] = bad_ts
                conn.execute(
                    "UPDATE expired_approval_uses SET reply_hash = ?, used_at = ? WHERE scope_key = ?",
                    (json.dumps(meta, sort_keys=True), bad_ts, f"transfer:{held.pending_id}"),
                )
            elif tamper_kind == "committed_at_ne_used_at":
                conn.execute(
                    "UPDATE expired_approval_uses SET used_at = ? WHERE scope_key = ?",
                    (float(used_at) + 5.0, f"transfer:{held.pending_id}"),
                )
            elif tamper_kind == "changed_request_hash":
                conn.execute(
                    "UPDATE pending_requests SET request_hash = ? WHERE pending_id = ?",
                    ("f" * 64, held.pending_id),
                )
            conn.commit()
        raise sqlite3.OperationalError("simulated post-commit drop")

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_then_tamper_and_raise)
    delivered: list[str] = []
    res = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b3",
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c.hold_id) or True,
        **reader_rights(tmp_path, prev),
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "rejected"
    assert res.reason == "commit_outcome_unknown"
    assert res.seed_retrievable is False
    assert delivered == []
    # Staging artifact MUST remain preserved on disk.
    assert len(list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))) == 1


def test_r6_b4_legacy_recovery_is_strictly_readonly_and_enforces_fingerprint_symmetry(
    tmp_path,
):
    """Codex R6-B4:
    1. Genuine pre-fingerprint staged transfer (commit_fp=None AND artifact store_fingerprint=None)
       is retrieved strictly read-only (stage file untouched in place, no promotion, no sidecar).
    2. Cloned DB with stripped store_fingerprint (commit_fp=None) is REFUSED against a
       fingerprinted staged artifact (store_fingerprint=fp_A), while Store A still retrieves cleanly."""
    # Case 1: genuine pre-fingerprint staged transfer -> read-only retrieval!
    import shutil

    from tokenpak.proxy import _handoff_transfer as ht

    db_leg = tmp_path / "r6_b4_legacy.db"
    transfers_leg = tmp_path / "transfers_leg"
    _, h_leg = _store_hold(db_leg, session_id="r6-b4-leg")
    prev_leg = preview_held_transfer(
        h_leg.pending_id, destination="agent:dest-leg", audit_db_path=str(db_leg)
    )
    assert (
        confirm_held_transfer(
            prev_leg.binding, audit_db_path=str(db_leg), transfer_dir=transfers_leg
        ).status
        == "transferred"
    )
    fp_leg = ht._store_fingerprint(db_leg)
    ns_final = ht._transfer_path(h_leg.pending_id, transfers_leg, store_fingerprint=fp_leg)
    ns_status = ht._status_path(h_leg.pending_id, transfers_leg, store_fingerprint=fp_leg)
    seed_obj = json.loads(ns_final.read_text(encoding="utf-8"))
    nonce = seed_obj["stage_nonce"]
    seed_obj.pop("store_fingerprint", None)
    ns_final.unlink()
    ns_status.unlink(missing_ok=True)
    # Place as an unpromoted pre-fingerprint staged artifact + pre-fingerprint commit record.
    leg_stage = ht._stage_path(h_leg.pending_id, nonce=nonce, transfer_dir=transfers_leg)
    leg_stage.write_text(json.dumps(seed_obj), encoding="utf-8")
    with sqlite3.connect(str(db_leg)) as conn:
        raw_meta = conn.execute(
            "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{h_leg.pending_id}",),
        ).fetchone()[0]
        meta = json.loads(raw_meta)
        meta.pop("store_fingerprint", None)
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
            (json.dumps(meta, sort_keys=True), f"transfer:{h_leg.pending_id}"),
        )
        conn.commit()

    before_files = sorted(p.name for p in transfers_leg.iterdir())
    rec_leg = retrieve_committed_transfer(
        h_leg.pending_id, audit_db_path=str(db_leg), transfer_dir=transfers_leg
    )
    after_files = sorted(p.name for p in transfers_leg.iterdir())
    assert rec_leg is not None and rec_leg.seed_digest == prev_leg.binding.seed_digest
    assert leg_stage.exists()
    assert not ht._transfer_path(h_leg.pending_id, transfers_leg).exists()
    assert not ht._transfer_path(h_leg.pending_id, transfers_leg, store_fingerprint=fp_leg).exists()
    assert after_files == before_files  # Strictly read-only: zero filesystem mutations!

    # Case 2: Cloned DB B with stripped store_fingerprint vs Store A's fingerprinted stage.
    db_a = tmp_path / "r6_b4_a.db"
    db_b = tmp_path / "r6_b4_b.db"
    transfers_ab = tmp_path / "transfers_ab"
    _, h_a = _store_hold(db_a, session_id="r6-b4-clone")
    prev_a = preview_held_transfer(
        h_a.pending_id, destination="agent:dest-a", audit_db_path=str(db_a)
    )
    assert (
        confirm_held_transfer(
            prev_a.binding, audit_db_path=str(db_a), transfer_dir=transfers_ab
        ).status
        == "transferred"
    )
    fp_a = ht._store_fingerprint(db_a)
    final_a = ht._transfer_path(h_a.pending_id, transfers_ab, store_fingerprint=fp_a)
    status_a = ht._status_path(h_a.pending_id, transfers_ab, store_fingerprint=fp_a)
    raw_a = json.loads(final_a.read_text(encoding="utf-8"))
    nonce_a = raw_a["stage_nonce"]
    # Move back to fingerprinted stage (simulating pre-promotion state)
    stage_a = ht._stage_path(h_a.pending_id, nonce=nonce_a, transfer_dir=transfers_ab)
    stage_a.write_text(final_a.read_text(encoding="utf-8"), encoding="utf-8")
    final_a.unlink()
    status_a.unlink(missing_ok=True)

    # Checkpoint WAL and clone DB A -> DB B, then strip store_fingerprint from DB B's commit record!
    with sqlite3.connect(str(db_a)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copy2(db_a, db_b)
    with sqlite3.connect(str(db_b)) as conn:
        raw_meta = conn.execute(
            "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{h_a.pending_id}",),
        ).fetchone()[0]
        meta = json.loads(raw_meta)
        meta.pop("store_fingerprint", None)
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
            (json.dumps(meta, sort_keys=True), f"transfer:{h_a.pending_id}"),
        )
        conn.commit()

    # DB B MUST be rejected and MUST leave Store A's stage untouched!
    assert (
        retrieve_committed_transfer(
            h_a.pending_id, audit_db_path=str(db_b), transfer_dir=transfers_ab
        )
        is None
    )
    assert stage_a.exists()
    assert not ht._transfer_path(h_a.pending_id, transfers_ab).exists()

    # Store A still retrieves and promotes its own fingerprinted stage cleanly!
    rec_a = retrieve_committed_transfer(
        h_a.pending_id, audit_db_path=str(db_a), transfer_dir=transfers_ab
    )
    assert rec_a is not None and rec_a.seed_digest == prev_a.binding.seed_digest


@pytest.mark.parametrize(
    "empty_flag",
    [
        ["--reader-capabilities", ""],
        ["--authorization-record", ""],
        ["--reader-capabilities", "", "--authorization-record", ""],
    ],
)
def test_r6_m1_cli_empty_export_gate_flags_fail_closed(tmp_path, capsys, empty_flag):
    """Codex R6-M1: explicitly passing --reader-capabilities '' or --authorization-record ''
    MUST enter the export gate and fail closed (non-zero exit), never emitting an ungated Pak."""
    import argparse

    from tokenpak.cli.commands.reroute import build_reroute_parser

    db = tmp_path / "r6_m1.db"
    transfers = tmp_path / "transfers"
    _, held = _store_hold(db, session_id="r6-m1-sess")
    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # 1. --preview --json with empty explicit gate flag on an ordinary single_request Pak
    args_prev = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--destination",
            "agent:dest-m1",
            "--preview",
            "--db",
            str(db),
            *empty_flag,
            "--json",
        ]
    )
    rc_prev = args_prev.func(args_prev)
    out_prev = json.loads(capsys.readouterr().out)
    assert rc_prev != 0
    assert out_prev["status"] == "rejected"
    assert "pak" not in out_prev

    # 2. --retrieve --json with empty explicit gate flag on a committed ordinary Pak
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-m1", audit_db_path=str(db)
    )
    assert (
        confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )
    args_ret = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            *empty_flag,
            "--json",
        ]
    )
    rc_ret = args_ret.func(args_ret)
    out_ret = json.loads(capsys.readouterr().out)
    assert rc_ret != 0
    assert out_ret["status"] == "rejected"
    assert "pak" not in out_ret


# ---------------------------------------------------------------------------
# DR-2 Round 7 regression tests: R7-B1, R7-B2, R7-B3
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blob_kind", ["zero_bytes", "empty_gzip"])
@pytest.mark.parametrize("cancel_mode", ["tip_cancel", "negative_reply"])
def test_r7_b1_empty_gzip_blob_older_hold_fails_closed_on_cancel(tmp_path, blob_kind, cancel_mode):
    """Codex R7-B1(a): zero-byte or empty-gzip raw_request_blob MUST be treated as corrupt
    and fail closed (HTTP 402 cancel_incomplete) on both [TPK: cancel] and negative reply."""
    import gzip

    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    empty_blob = b"" if blob_kind == "zero_bytes" else gzip.compress(b"")
    db = tmp_path / f"r7_b1_empty_{blob_kind}_{cancel_mode}.db"
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db),
        block_cost_usd=0.01,
        hard_block_cost_usd=100.0,
        reservations_enabled=False,
    )
    session_id = f"r7-b1-empty-{blob_kind}-{cancel_mode}"
    hdrs = {"x-tokenpak-session": session_id}
    _, h_old = _store_hold(db, session_id=session_id, body=_large_request("Older hold to zero out"))
    time.sleep(0.02)
    _, h_new = _store_hold(db, session_id=session_id, body=_large_request("Newer readable hold"))
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
            (empty_blob, h_old.pending_id),
        )
        conn.commit()

    reply_text = "[TPK: cancel]" if cancel_mode == "tip_cancel" else "no"
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": reply_text}],
        }
    ).encode("utf-8")
    out = evaluate(body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)

    assert out.kind == "block"
    assert out.http_status == 402
    assert out.audit_event == "cancel_incomplete"
    with sqlite3.connect(str(db)) as conn:
        audit_events = [
            row[0]
            for row in conn.execute(
                "SELECT event_type FROM spend_guard_audit WHERE session_id = ?", (session_id,)
            ).fetchall()
        ]
    assert "revocation_incomplete" in audit_events
    assert "cancel" not in audit_events


@pytest.mark.parametrize("hold_state", ["live", "expired"])
@pytest.mark.parametrize("corrupt_kind", ["zero_bytes", "corrupt_headers"])
def test_r7_b1_single_corrupt_hold_negative_reply_revokes_and_fails_closed(
    tmp_path, hold_state, corrupt_kind
):
    """Codex R7-B1(b): with a single corrupt open hold (live or expired) and no readable holds,
    replying 'no' (Intent.NEGATIVE) MUST revoke active session approvals, audit
    revocation_incomplete, and return HTTP 402 (never forward HTTP 200)."""
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db = tmp_path / f"r7_b1_single_{hold_state}_{corrupt_kind}.db"
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db),
        block_cost_usd=0.01,
        hard_block_cost_usd=100.0,
        reservations_enabled=False,
    )
    session_id = f"r7-b1-single-{hold_state}-{corrupt_kind}"
    hdrs = {"x-tokenpak-session": session_id}

    # Grant an active session approval first.
    appr = ContextApprovals(str(db))
    appr.create(
        scope_key(session_id, "claude-sonnet-4-6", hdrs),
        TIPDirective(allow_scope="15m"),
        RiskEstimate("claude-sonnet-4-6", 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=scope_key(session_id, "", hdrs),
    )
    assert _approval_count(db) == 1

    _, held = _store_hold(
        db,
        session_id=session_id,
        ttl_seconds=600 if hold_state == "live" else 1,
    )
    with sqlite3.connect(str(db)) as conn:
        if hold_state == "expired":
            conn.execute(
                "UPDATE pending_requests SET expires_at = ?, status = 'expired' "
                "WHERE pending_id = ?",
                (time.time() - 60.0, held.pending_id),
            )
        if corrupt_kind == "zero_bytes":
            # An expired hold that kept its question digest is settled, not damaged.
            conn.execute(
                "UPDATE pending_requests SET raw_request_blob = ?, expired_question = NULL "
                "WHERE pending_id = ?",
                (b"", held.pending_id),
            )
        else:
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers = '{bad' WHERE pending_id = ?",
                (held.pending_id,),
            )
        conn.commit()

    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "no"}],
        }
    ).encode("utf-8")
    out = evaluate(body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)

    assert out.kind == "block"
    assert out.http_status == 402
    assert out.audit_event == "cancel_incomplete"
    assert _approval_count(db) == 0
    with sqlite3.connect(str(db)) as conn:
        audit_events = [
            row[0]
            for row in conn.execute(
                "SELECT event_type FROM spend_guard_audit WHERE session_id = ?", (session_id,)
            ).fetchall()
        ]
    assert "revocation_incomplete" in audit_events
    assert "cancel" not in audit_events


def test_r7_b2_needs_selection_shortened_candidate_gated_everywhere_and_v1_rejected(
    tmp_path, capsys
):
    """Codex R7-B2(1): two unrelated tasks with >1,200-char 2nd candidate MUST require
    authorization export across transfer --preview/--confirm/--retrieve, ContextBridge,
    and be rejected by unmodified 98f76fcc v1 verify_handoff()."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.context.bridge import ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.core._verified_json import digest as verified_digest
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        ExportControlError,
        requires_authorization_export,
    )
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE
    from tokenpak.protocol.signer import load_or_create_local_signer

    db = tmp_path / "r7_b2_ns.db"
    transfers = tmp_path / "transfers"
    two_task_body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 2048,
        "messages": [
            {"role": "user", "content": "Migrate billing/ledger.py to WAL mode."},
            {"role": "assistant", "content": "Prepared migration plan."},
            {
                "role": "user",
                "content": "Rewrite the warehouse ingestion pipeline " + ("segment " * 250),
            },
        ],
    }
    _, held = _store_hold(db, session_id="r7-b2-ns", body=two_task_body)
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-v2", audit_db_path=str(db)
    )
    meta = prev.pak["reroute_metadata"]
    assert meta["objective_status"] == "needs_selection"
    assert meta["candidates_shortened"] is True
    assert meta["request_truncated"] is True
    assert requires_authorization_export(prev.pak) is True

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # 1. --preview --json omits raw Pak!
    args_prev = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--destination",
            "agent:dest-v2",
            "--preview",
            "--db",
            str(db),
            "--json",
        ]
    )
    assert args_prev.func(args_prev) == 0
    out_prev = json.loads(capsys.readouterr().out)
    assert out_prev["authorization_required"] is True
    assert "pak" not in out_prev

    # 2. ContextBridge refuses ungated publish!
    now_dt = datetime.now(timezone.utc)
    bridge = ContextBridge(ContextStore(tmp_path / "ctx.db"))
    signer = load_or_create_local_signer("agent:claude", tmp_path / "keys")
    with pytest.raises(ExportControlError):
        bridge.publish_handoff(
            signer=signer,
            recipient="agent:dest-v2",
            scope_project="proj",
            workspace="ws:1",
            source_session="r7-b2-ns",
            revision="rev1",
            continuation_pak=prev.pak,
            now=now_dt,
        )

    # 3. --confirm --out without gate MUST be rejected!
    b = out_prev["binding"]
    out_ungated = tmp_path / "ungated.pak.json"
    args_ungated = root.parse_args(
        [
            "reroute",
            "transfer",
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
            str(out_ungated),
            "--json",
        ]
    )
    assert args_ungated.func(args_ungated) == 1
    capsys.readouterr()
    assert not out_ungated.exists()

    # 4. --confirm --out WITH capable v2 reader succeeds, emits host_policy_gated,
    #    and unmodified 98f76fcc v1 REJECTS it!
    v2_reader_file = tmp_path / "v2_reader.json"
    v2_reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz_ns.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r7-b2-ns",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out_gated = tmp_path / "gated_ns.pak.json"
    args_gated = root.parse_args(
        [
            "reroute",
            "transfer",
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
            str(out_gated),
            "--reader-capabilities",
            str(v2_reader_file),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    assert args_gated.func(args_gated) == 0
    capsys.readouterr()
    gated_pak = json.loads(out_gated.read_text(encoding="utf-8"))["pak"]
    assert gated_pak["authority"] == "host_policy_gated"

    # 5. --retrieve --json without gate MUST fail closed!
    args_ret_no = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            b["hold_id"],
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--json",
        ]
    )
    assert args_ret_no.func(args_ret_no) == 1
    out_ret_no = json.loads(capsys.readouterr().out)
    assert out_ret_no["status"] == "rejected" and "pak" not in out_ret_no

    # 6. Unmodified 98f76fcc v1 verify_handoff() REJECTS the gated Pak!
    fact_line = "FACT-1 billing ledger ready"
    wire_gated = json.dumps(gated_pak)
    manifest_gated = {
        "workspace": "ws:1",
        "revision": "rev1",
        "session": "r7-b2-ns",
        "sha256": verified_digest(wire_gated),
        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "required": {"FACT-1": verified_digest(fact_line)},
    }
    rc_v1, _, err_v1 = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        wire_gated,
        manifest_gated,
        workspace="ws:1",
        revision="rev1",
        session="r7-b2-ns",
        records={
            "workspace": "ws:1",
            "revision": "rev1",
            "session": "r7-b2-ns",
            "facts": {"FACT-1": fact_line},
        },
    )
    assert rc_v1 != 0 and ("host_policy_gated" in err_v1 or "PakAuthority" in err_v1)


def test_r7_b2_legacy_7603c840_transfer_missing_request_truncated_is_gated(tmp_path, capsys):
    """Codex R7-B2(2): a genuine 7603c840-format legacy transfer missing request_truncated
    (even with a clean or shortened follow-up) MUST require authorization export on retrieve."""
    import argparse

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "r7_b2_legacy.db"
    transfers = tmp_path / "transfers"
    body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 512,
        "messages": [
            {"role": "user", "content": "Publish the billing example."},
            {"role": "assistant", "content": "Ready."},
            {"role": "user", "content": "Also check shard 1."},
        ],
    }
    _, held = _store_hold(db, session_id="r7-b2-leg", body=body)
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-leg", audit_db_path=str(db)
    )
    assert (
        confirm_held_transfer(prev.binding, audit_db_path=str(db), transfer_dir=transfers).status
        == "transferred"
    )
    fp = ht._store_fingerprint(db)
    ns_final = ht._transfer_path(held.pending_id, transfers, store_fingerprint=fp)
    ns_status = ht._status_path(held.pending_id, transfers, store_fingerprint=fp)
    record = json.loads(ns_final.read_text(encoding="utf-8"))
    # Rewrite into exact 7603c840 layout: strip store_fingerprint AND remove request_truncated
    # (without '[shortened]' in next_task so missing request_truncated ALONE must trigger gating!).
    record.pop("store_fingerprint", None)
    record["pak"]["reroute_metadata"].pop("request_truncated", None)
    new_digest = ht.compute_seed_digest(
        record["pak"],
        record["seed_prompt"],
        request_hash=held.request_hash,
        model=held.model,
    )
    new_conf = ht.compute_confirmation_digest(
        hold_id=held.pending_id,
        generation=record["generation"],
        seed_digest=new_digest,
        destination=record["destination"],
        expires_at=float(record["hold_expires_at"]),
    )
    record["seed_digest"] = new_digest
    record["confirmation_digest"] = new_conf
    ns_final.unlink()
    ns_status.unlink(missing_ok=True)
    ht._transfer_path(held.pending_id, transfers).write_text(json.dumps(record), encoding="utf-8")
    with sqlite3.connect(str(db)) as conn:
        raw_meta = conn.execute(
            "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{held.pending_id}",),
        ).fetchone()[0]
        meta = json.loads(raw_meta)
        meta.pop("store_fingerprint", None)
        meta["seed_digest"] = new_digest
        meta["confirmation_digest"] = new_conf
        conn.execute(
            "UPDATE expired_approval_uses SET reply_hash = ? WHERE scope_key = ?",
            (json.dumps(meta, sort_keys=True), f"transfer:{held.pending_id}"),
        )
        conn.commit()

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))
    args_ret = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--retrieve",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--json",
        ]
    )
    rc = args_ret.func(args_ret)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "rejected"
    assert "pak" not in out


def test_r7_b2_reroute_pack_and_check_pack_gate_omitted_and_needs_selection_paks(tmp_path, capsys):
    """Codex R7-B2(3): reroute pack --json/--out and reroute check --pack --json MUST gate
    omitted/truncated and needs_selection Paks using the shared requires_authorization_export()."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.protocol._handoff_limits import AUTHORIZATION_RECORD_CAPABILITY
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE

    req_4fu = tmp_path / "req_4fu.json"
    req_4fu.write_text(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [
                    {"role": "user", "content": "Migrate billing/ledger.py carefully."},
                    {"role": "assistant", "content": "Working on it."},
                    {"role": "user", "content": "Also check shard 1."},
                    {"role": "user", "content": "Also check shard 2."},
                    {"role": "user", "content": "Also check shard 3."},
                    {"role": "user", "content": "Also check shard 4."},
                ],
            }
        ),
        encoding="utf-8",
    )

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # 1. reroute pack --json --out without gate flags omits raw Pak in BOTH stdout AND --out!
    pack_out = tmp_path / "pack_4fu.json"
    args_pack = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_4fu),
            "--session",
            "r7-b2-pack",
            "--out",
            str(pack_out),
            "--json",
        ]
    )
    assert args_pack.func(args_pack) == 0
    out_pack = json.loads(capsys.readouterr().out)
    assert out_pack["authorization_required"] is True
    assert "pak" not in out_pack
    assert "tip_handoff_pak" not in out_pack.get("decision", {})
    assert out_pack["seed_prompt"]
    file_data = json.loads(pack_out.read_text(encoding="utf-8"))
    assert "pak" not in file_data and file_data["authorization_required"] is True

    # 2. reroute check --pack --json without gate flags omits tip_handoff_pak!
    args_chk = root.parse_args(
        [
            "reroute",
            "check",
            "--request-json",
            str(req_4fu),
            "--session",
            "r7-b2-pack",
            "--history-tokens",
            "85000",
            "--cache",
            "expired",
            "--pack",
            "--json",
        ]
    )
    assert args_chk.func(args_chk) == 0
    out_chk = json.loads(capsys.readouterr().out)
    assert out_chk["authorization_required"] is True
    assert "tip_handoff_pak" not in out_chk

    # 3. reroute pack --json WITH valid v2 reader + authorization record emits host_policy_gated!
    now_dt = datetime.now(timezone.utc)
    v2_reader_file = tmp_path / "v2_reader.json"
    v2_reader_file.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz_pack.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "r7-b2-pack",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pack_gated_out = tmp_path / "pack_4fu_gated.json"
    args_pack_ok = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_4fu),
            "--session",
            "r7-b2-pack",
            "--out",
            str(pack_gated_out),
            "--reader-capabilities",
            str(v2_reader_file),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    assert args_pack_ok.func(args_pack_ok) == 0
    out_pack_ok = json.loads(capsys.readouterr().out)
    assert out_pack_ok["authorization_required"] is True
    assert out_pack_ok["pak"]["authority"] == "host_policy_gated"
    assert json.loads(pack_gated_out.read_text(encoding="utf-8"))["pak"]["authority"] == (
        "host_policy_gated"
    )

    # 4. reroute pack --json with empty --reader-capabilities "" fails closed (exit 1)!
    args_pack_bad = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_4fu),
            "--session",
            "r7-b2-pack",
            "--reader-capabilities",
            "",
            "--json",
        ]
    )
    assert args_pack_bad.func(args_pack_bad) == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["status"] == "rejected" and "pak" not in out_bad


@pytest.mark.parametrize("bad_status", ["pending", "discarded", "bogus"])
def test_r7_b3_commit_exception_contradictory_status_preserves_staging(
    tmp_path, monkeypatch, bad_status
):
    """Codex R7-B3(a): if a commit exception sees a contradictory live status (pending,
    discarded, or unknown) alongside a valid winning commit record, staging MUST be preserved
    and result MUST be commit_outcome_unknown (seed_retrievable=False)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / f"r7_b3_status_{bad_status}.db"
    transfers = tmp_path / f"transfers_{bad_status}"
    _, held = _store_hold(db, session_id=f"r7-b3-{bad_status}")
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b3", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer

    def _commit_then_flip_status_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET status = ? WHERE pending_id = ?",
                (bad_status, held.pending_id),
            )
            conn.commit()
        raise sqlite3.OperationalError("simulated post-commit contradiction")

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_then_flip_status_and_raise)
    delivered: list[str] = []
    res = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b3",
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c.hold_id) or True,
        **reader_rights(tmp_path, prev),
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)

    assert res.status == "rejected"
    assert res.reason == "commit_outcome_unknown"
    assert res.seed_retrievable is False
    assert delivered == []
    assert len(list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))) == 1


@pytest.mark.parametrize(
    "bad_expires", ["not-a-float", None, float("nan")], ids=["str", "none", "nan"]
)
def test_r7_b3_commit_exception_malformed_live_expires_at_fails_closed(
    tmp_path, monkeypatch, bad_expires
):
    """Codex R7-B3(b): malformed live expires_at ('not-a-float', None, NaN) after a commit
    exception MUST NOT raise ValueError/TypeError; it MUST preserve staging and return
    commit_outcome_unknown."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / f"r7_b3_exp_{type(bad_expires).__name__}.db"
    transfers = tmp_path / f"transfers_exp_{type(bad_expires).__name__}"
    _, held = _store_hold(db, session_id="r7-b3-exp")
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b3", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer
    real_get_gen = PendingStore._get_with_generation
    post_commit = [False]

    def _commit_then_corrupt_expires_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        post_commit[0] = True
        if isinstance(bad_expires, str):
            with sqlite3.connect(str(db)) as conn:
                conn.execute(
                    "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
                    (bad_expires, held.pending_id),
                )
                conn.commit()
        raise sqlite3.OperationalError("simulated post-commit drop")

    def _get_gen_with_bad_expires(self, pending_id: str):
        found = real_get_gen(self, pending_id)
        if not post_commit[0] or found is None or isinstance(bad_expires, str):
            return found
        row, gen = found
        from dataclasses import replace

        return replace(row, expires_at=bad_expires), gen

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_then_corrupt_expires_and_raise)
    monkeypatch.setattr(PendingStore, "_get_with_generation", _get_gen_with_bad_expires)
    delivered: list[str] = []
    res = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b3",
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c.hold_id) or True,
        **reader_rights(tmp_path, prev),
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    monkeypatch.setattr(PendingStore, "_get_with_generation", real_get_gen)

    assert res.status == "rejected"
    assert res.reason == "commit_outcome_unknown"
    assert res.seed_retrievable is False
    assert delivered == []
    assert len(list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))) == 1


# ---------------------------------------------------------------------------
# DR-2 Round 8 regression tests: R8-B1..R8-B4
# ---------------------------------------------------------------------------


def test_r8_b1_cli_and_autosave_never_persist_ungated_portable_pak_for_four_followup(
    tmp_path, monkeypatch, capsys
):
    """Codex R8-B1(b): neither CLI evaluation (even when explicit export is rejected) nor
    automatic background persistence may write an ungated portable Pak to disk when
    requires_authorization_export() is True."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.proxy.reroute import RerouteConfig, evaluate_reroute

    home = tmp_path / "home"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    handoff_dir = home / "paks" / "handoffs" / "checked"

    body_4fu = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": "Migrate billing/ledger.py carefully."},
            {"role": "assistant", "content": "Working on it."},
            {"role": "user", "content": "Also check shard 1."},
            {"role": "user", "content": "Also check shard 2."},
            {"role": "user", "content": "Also check shard 3."},
            {"role": "user", "content": "Also check shard 4."},
        ],
    }
    req_file = tmp_path / "req_4fu.json"
    req_file.write_text(json.dumps(body_4fu), encoding="utf-8")

    old_reader = tmp_path / "old_reader.json"
    old_reader.write_text(
        json.dumps({"reader_id": "agent:dest-v1", "protocol_version": "tokenpak.local.handoff.v1"}),
        encoding="utf-8",
    )
    now_dt = datetime.now(timezone.utc)
    authz_file = tmp_path / "authz.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v1",
                    "revision": "rev1",
                    "source_session": "r8-b1-cli",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # 1. Rejected explicit CLI export MUST leave ZERO files in handoff_dir!
    args_rej = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            "r8-b1-cli",
            "--reader-capabilities",
            str(old_reader),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    assert args_rej.func(args_rej) == 1
    out_rej = json.loads(capsys.readouterr().out)
    assert out_rej["status"] == "rejected"
    assert not handoff_dir.exists() or list(handoff_dir.iterdir()) == []

    # 2. CLI check --pack --json MUST also leave ZERO files in handoff_dir!
    args_chk = root.parse_args(
        [
            "reroute",
            "check",
            "--request-json",
            str(req_file),
            "--session",
            "r8-b1-cli",
            "--history-tokens",
            "85000",
            "--cache",
            "expired",
            "--pack",
            "--json",
        ]
    )
    assert args_chk.func(args_chk) == 0
    out_chk = json.loads(capsys.readouterr().out)
    assert out_chk["authorization_required"] is True
    assert "tip_handoff_pak" not in out_chk
    assert out_chk["handoff_pak_path"] is None
    assert not handoff_dir.exists() or list(handoff_dir.iterdir()) == []

    # 3. Direct evaluate_reroute with write_handoff_pak=True MUST NOT write a portable Pak
    #    (writes only a non-portable omitted record rejected by unmodified 98f76fcc v1!).
    direct_dir = tmp_path / "direct_handoffs"
    dec = evaluate_reroute(
        body_4fu,
        session_id="r8-b1-direct",
        config=RerouteConfig(write_handoff_pak=True, handoff_dir=str(direct_dir)),
        cache_state_override="expired",
        history_tokens_override=85_000,
        include_handoff=True,
    )
    assert dec.action == "reroute"
    assert dec.handoff_pak_path is not None
    saved_direct = json.loads(Path(dec.handoff_pak_path).read_text(encoding="utf-8"))
    assert saved_direct["authorization_required"] is True
    assert saved_direct["pak_omitted_reason"] == "authorization_export_gate_required"
    assert "pak_type" not in saved_direct["pak"] and "authority" not in saved_direct["pak"]
    from tokenpak.core._verified_json import digest as verified_digest

    fact_line = "FACT-1 billing ledger ready"
    wire_saved = json.dumps(saved_direct["pak"])
    rc_v1, _, _ = _run_unmodified_98f76fcc_v1_verify(
        tmp_path,
        wire_saved,
        {
            "workspace": "ws:1",
            "revision": "rev1",
            "session": "r8-b1-direct",
            "sha256": verified_digest(wire_saved),
            "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "required": {"FACT-1": verified_digest(fact_line)},
        },
        workspace="ws:1",
        revision="rev1",
        session="r8-b1-direct",
        records={
            "workspace": "ws:1",
            "revision": "rev1",
            "session": "r8-b1-direct",
            "facts": {"FACT-1": fact_line},
        },
    )
    assert rc_v1 != 0


@pytest.mark.parametrize("terminal_status", ["discarded", "expired", "consumed", "retired"])
def test_r8_b2_retrieve_preserves_contradictory_stage_on_terminal_statuses(
    tmp_path, monkeypatch, terminal_status
):
    """Codex R8-B2(a): when row.status is a terminal non-transferred status BUT a transfer
    commit record exists in SQLite, retrieve_committed_transfer() MUST return None and
    PRESERVE the winning stage file (never delete it!)."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / f"r8_b2_{terminal_status}.db"
    transfers = tmp_path / f"transfers_{terminal_status}"
    _, held = _store_hold(db, session_id=f"r8-b2-{terminal_status}")
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b2", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer

    def _commit_flip_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET status = ? WHERE pending_id = ?",
                (terminal_status, held.pending_id),
            )
            conn.commit()
        raise sqlite3.OperationalError("simulated post-commit contradiction")

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_flip_and_raise)
    res = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b2",
        audit_db_path=str(db),
        transfer_dir=transfers,
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    assert res.status == "rejected" and res.reason == "commit_outcome_unknown"
    stages_before = list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))
    assert len(stages_before) == 1

    # One step further: retrieve_committed_transfer() MUST fail closed AND preserve the stage!
    assert (
        retrieve_committed_transfer(held.pending_id, audit_db_path=str(db), transfer_dir=transfers)
        is None
    )
    assert stages_before[0].exists()


def test_r8_b2_repeated_confirm_blocked_atomically_when_commit_record_exists(tmp_path, monkeypatch):
    """Codex R8-B2(b): if pending_requests.status is contradictory ('pending') while an
    existing transfer commit record already exists in expired_approval_uses, a second
    confirm_held_transfer() MUST be rejected atomically without overwriting the original
    commit record, deleting the original stage, or invoking deliver()."""
    from tokenpak.proxy import _handoff_transfer as ht

    db = tmp_path / "r8_b2_repeat.db"
    transfers = tmp_path / "transfers_repeat"
    _, held = _store_hold(db, session_id="r8-b2-repeat")
    live_row = _hold_row(db, held.pending_id)
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b2", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer

    def _commit_flip_pending_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        _restore_hold_row(db, live_row)
        raise sqlite3.OperationalError("simulated post-commit contradiction")

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_flip_pending_and_raise)
    first = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b2",
        audit_db_path=str(db),
        transfer_dir=transfers,
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    assert first.status == "rejected" and first.reason == "commit_outcome_unknown"

    orig_stages = list(transfers.glob(f"staging_{ht._hold_file_key(held.pending_id)}_*.json"))
    assert len(orig_stages) == 1
    with sqlite3.connect(str(db)) as conn:
        orig_commit_row = conn.execute(
            "SELECT reply_hash, used_at FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{held.pending_id}",),
        ).fetchone()
    assert orig_commit_row is not None

    # Second confirm MUST reject atomically, keep original commit + stage intact, skip deliver!
    delivered: list[str] = []
    second = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b2",
        audit_db_path=str(db),
        transfer_dir=transfers,
        deliver=lambda c: delivered.append(c.hold_id) or True,
        **reader_rights(tmp_path, prev),
    )
    assert second.status == "rejected"
    assert second.reason == "commit_record_conflict"
    assert second.seed_retrievable is False
    assert delivered == []
    assert orig_stages[0].exists()
    with sqlite3.connect(str(db)) as conn:
        after_commit_row = conn.execute(
            "SELECT reply_hash, used_at FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{held.pending_id}",),
        ).fetchone()
    assert after_commit_row == orig_commit_row


def test_r8_b3_corrupt_expires_at_revokes_approvals_and_rejects_cli_confirm_decline(
    tmp_path, capsys
):
    """Codex R8-B3: persisted expires_at='not-a-float' MUST be treated as a corrupt hold:
    - [TPK: cancel] and 'no' both revoke active session approvals, audit revocation_incomplete,
      and return HTTP 402 tokenpak_guard_cancel_incomplete;
    - CLI --confirm --json and --decline --json return structured JSON rejections (no traceback)."""
    import argparse

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db = tmp_path / "r8_b3_exp.db"
    transfers = tmp_path / "transfers_exp"
    session_id = "r8-b3-exp-sess"
    hdrs = {"x-tokenpak-session": session_id}
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db),
        block_cost_usd=0.01,
        hard_block_cost_usd=100.0,
        reservations_enabled=False,
    )
    _, held = _store_hold(db, session_id=session_id)
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b3", audit_db_path=str(db)
    )

    # Corrupt persisted expires_at to 'not-a-float'
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = 'not-a-float' WHERE pending_id = ?",
            (held.pending_id,),
        )
        conn.commit()

    # 1. [TPK: cancel] MUST revoke active session approvals & return HTTP 402 cancel_incomplete!
    appr = ContextApprovals(str(db))
    for reply_text in ("[TPK: cancel]", "no"):
        appr.create(
            scope_key(session_id, "claude-sonnet-4-6", hdrs),
            TIPDirective(allow_scope="15m"),
            RiskEstimate("claude-sonnet-4-6", 100, 100, 200, 100, 0.01, 0.0),
            session_scope_key=scope_key(session_id, "", hdrs),
        )
        assert _approval_count(db) == 1
        body = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": reply_text}],
            }
        ).encode("utf-8")
        out = evaluate(body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)
        assert out.kind == "block"
        assert out.http_status == 402
        assert out.audit_event == "cancel_incomplete"
        assert _approval_count(db) == 0

    with sqlite3.connect(str(db)) as conn:
        events = [
            r[0]
            for r in conn.execute(
                "SELECT event_type FROM spend_guard_audit WHERE session_id = ?", (session_id,)
            ).fetchall()
        ]
    assert events.count("revocation_incomplete") >= 2
    assert "cancel" not in events

    # 2. CLI --decline --json and --confirm --json return structured JSON rejections cleanly!
    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    args_dec = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--decline",
            "--db",
            str(db),
            "--json",
        ]
    )
    assert args_dec.func(args_dec) == 1
    out_dec = json.loads(capsys.readouterr().out)
    assert out_dec["status"] == "rejected"
    assert out_dec["reason"] in ("corrupt_expires_at", "corrupted_hold_data")

    b = prev.binding
    args_conf = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            b.hold_id,
            "--destination",
            b.destination,
            "--generation",
            str(b.generation),
            "--seed-digest",
            b.seed_digest,
            "--expires-at",
            str(b.expires_at),
            "--confirmation-digest",
            b.confirmation_digest,
            "--confirm",
            "--db",
            str(db),
            "--transfer-dir",
            str(transfers),
            "--json",
        ]
    )
    assert args_conf.func(args_conf) == 1
    out_conf = json.loads(capsys.readouterr().out)
    assert out_conf["status"] == "rejected"
    assert out_conf["reason"] in ("corrupt_expires_at", "corrupted_hold_data")


def test_r8_b4_cli_check_pack_without_session_rejects_mismatched_authz_record(tmp_path, capsys):
    """Codex R8-B4: explicit gated exports MUST require a non-empty source_session_id
    matching the authorization record; reroute check --pack --json without --session MUST
    reject an authorization record naming a different source_session."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
    )
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE
    from tokenpak.proxy._handoff_transfer import CommittedTransfer, export_transfer_for_reader

    req_file = tmp_path / "req_4fu.json"
    req_file.write_text(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [
                    {"role": "user", "content": "Migrate billing/ledger.py carefully."},
                    {"role": "assistant", "content": "Working."},
                    {"role": "user", "content": "Also check shard 1."},
                    {"role": "user", "content": "Also check shard 2."},
                    {"role": "user", "content": "Also check shard 3."},
                    {"role": "user", "content": "Also check shard 4."},
                ],
            }
        ),
        encoding="utf-8",
    )
    now_dt = datetime.now(timezone.utc)
    v2_reader = tmp_path / "v2_reader.json"
    v2_reader.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )
    authz_file = tmp_path / "authz.json"
    authz_file.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws:1",
                    "recipient": "agent:dest-v2",
                    "revision": "rev1",
                    "source_session": "named-other-session",
                },
                "complete": True,
                "history": [
                    {
                        "role": "user",
                        "turn": 1,
                        "authority": "u1",
                        "effect": {"action": "migrate", "target": "billing"},
                        "state": "historical",
                        "expires": (now_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        "conditions": [],
                        "supersedes": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))
    args_chk = root.parse_args(
        [
            "reroute",
            "check",
            "--request-json",
            str(req_file),
            "--history-tokens",
            "85000",
            "--cache",
            "expired",
            "--pack",
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_file),
            "--json",
        ]
    )
    rc = args_chk.func(args_chk)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "rejected"
    assert out["reason"] == "source_session_required"
    assert "tip_handoff_pak" not in out

    # Also verify export_transfer_for_reader rejects empty committed.session_id!
    empty_sess_transfer = CommittedTransfer(
        hold_id="tpg_empty",
        session_id="",
        generation=1,
        destination="agent:dest-v2",
        seed_digest="0" * 64,
        confirmation_digest="1" * 64,
        pak={"pak_type": "handoff", "authority": "llm_generated"},
        seed_prompt="Seed",
        committed_at=100.0,
        delivery_status="committed_local",
    )
    with pytest.raises(ExportControlError) as exc_info:
        export_transfer_for_reader(
            empty_sess_transfer,
            scope=Scope("proj", "ws:1", "agent:dest-v2", "rev1", "named-other-session"),
            history=(
                Instruction(
                    role="user",
                    turn=1,
                    authority="u1",
                    effect=Effect("migrate", "billing"),
                    state="historical",
                    expires=now_dt + timedelta(hours=1),
                ),
            ),
            complete=True,
            reader=ReaderCapabilities(
                reader_id="agent:dest-v2",
                protocol_version=HANDOFF_V2_PROFILE,
                capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
                enforces_restrictions=True,
                max_authorization_schema=1,
            ),
        )
    assert exc_info.value.code == "source_session_required"


# ---------------------------------------------------------------------------
# DR-2 Round 9 regression tests: R9-B1, R9-B2, R9-B3, R9-M1
# ---------------------------------------------------------------------------


def test_r9_b1_autosaved_local_seed_cannot_bypass_export_gate_or_context_bridge(tmp_path):
    """Codex R9-B1: an autosaved R8-B1 local seed record MUST NOT bypass
    requires_authorization_export() or ContextBridge (either directly or after reloading
    through _handoff_check._load / read_saved_handoffs)."""
    from datetime import datetime, timedelta, timezone

    from tokenpak.context.bridge import ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        requires_authorization_export,
    )
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE
    from tokenpak.protocol.signer import load_or_create_local_signer
    from tokenpak.proxy._handoff_check import _load, read_saved_handoffs
    from tokenpak.proxy.reroute import RerouteConfig, evaluate_reroute

    handoff_dir = tmp_path / "handoffs"
    body_4fu = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": "Migrate billing/ledger.py carefully."},
            {"role": "assistant", "content": "Working on it."},
            {"role": "user", "content": "Also check shard 1."},
            {"role": "user", "content": "Also check shard 2."},
            {"role": "user", "content": "Also check shard 3."},
            {"role": "user", "content": "Also check shard 4."},
        ],
    }
    dec = evaluate_reroute(
        body_4fu,
        session_id="r9-b1-local",
        config=RerouteConfig(write_handoff_pak=True, handoff_dir=str(handoff_dir)),
        cache_state_override="expired",
        history_tokens_override=85_000,
        include_handoff=True,
    )
    assert dec.handoff_pak_path is not None
    saved_path = Path(dec.handoff_pak_path)

    # 1. Reload via saved-handoff loader: authorization_required & local_seed_only MUST survive!
    reloaded_items = list(read_saved_handoffs(saved_path.parent, session_id="r9-b1-local"))
    assert len(reloaded_items) == 1
    reloaded = reloaded_items[0]
    assert reloaded.get("authorization_required") is True
    assert reloaded.get("local_seed_only") is True
    assert reloaded["pak"].get("authorization_required") is True
    assert reloaded["pak"].get("local_seed_only") is True
    assert requires_authorization_export(reloaded["pak"]) is True

    # 2. Pre-R9 on-disk record (authorization_required only at top-level, not inside pak)
    #    reloaded via _load() MUST also preserve authorization_required & fail export gate!
    raw_disk = json.loads(saved_path.read_text(encoding="utf-8"))
    raw_disk["pak"].pop("authorization_required", None)
    raw_disk["pak"].pop("local_seed_only", None)
    legacy_path = tmp_path / "legacy_r8.pak.json"
    legacy_path.write_text(json.dumps(raw_disk), encoding="utf-8")
    reloaded_legacy = _load(legacy_path)
    assert reloaded_legacy.get("authorization_required") is True
    assert requires_authorization_export(reloaded_legacy["pak"]) is True
    # Even the raw inner pak dict lacking pak_type (with reroute_metadata) MUST return True!
    assert requires_authorization_export(raw_disk["pak"]) is True

    # 3. ContextBridge MUST reject publishing the reloaded local seed BOTH without AND with
    #    authorization_history + target_reader (cannot launder a non-portable local seed!).
    now_dt = datetime.now(timezone.utc)
    bridge = ContextBridge(ContextStore(tmp_path / "ctx.db"))
    signer = load_or_create_local_signer("agent:claude", tmp_path / "keys")
    v2_reader = ReaderCapabilities(
        reader_id="agent:dest-v2",
        protocol_version=HANDOFF_V2_PROFILE,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=1,
    )
    history = (
        Instruction(
            role="user",
            turn=1,
            authority="u1",
            effect=Effect("migrate", "billing"),
            state="historical",
            expires=now_dt + timedelta(hours=1),
        ),
    )
    for candidate_pak in (reloaded["pak"], reloaded_legacy["pak"], raw_disk["pak"]):
        with pytest.raises(ExportControlError):
            bridge.publish_handoff(
                signer=signer,
                recipient="agent:dest-v2",
                scope_project="proj",
                workspace="ws:1",
                source_session="r9-b1-local",
                revision="rev1",
                continuation_pak=candidate_pak,
                now=now_dt,
            )
        with pytest.raises(ExportControlError):
            bridge.publish_handoff(
                signer=signer,
                recipient="agent:dest-v2",
                scope_project="proj",
                workspace="ws:1",
                source_session="r9-b1-local",
                revision="rev1",
                continuation_pak=candidate_pak,
                now=now_dt,
                authorization_history=history,
                authorization_complete=True,
                target_reader=v2_reader,
            )


def test_r9_b2_replay_consumption_atomically_blocked_when_transfer_commit_exists(
    tmp_path, monkeypatch
):
    """Codex R9-B2: when a contradictory pending/expired row already has a transfer:<id>
    commit record in expired_approval_uses, PendingStore.consume(), consume_held(),
    consume_expired(), and end-to-end guard 'yes' MUST all reject replay atomically."""
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    db = tmp_path / "r9_b2.db"
    transfers = tmp_path / "transfers_b2"
    session_id = "r9-b2-sess"
    hdrs = {"x-tokenpak-session": session_id}
    cfg = SpendGuardConfig(
        enabled=True,
        audit_db_path=str(db),
        block_cost_usd=0.01,
        hard_block_cost_usd=100.0,
        reservations_enabled=False,
    )
    store, held = _store_hold(db, session_id=session_id)
    live_row = _hold_row(db, held.pending_id)
    prev = preview_held_transfer(
        held.pending_id, destination="agent:dest-b2", audit_db_path=str(db)
    )

    real_commit = PendingStore._commit_transfer

    def _commit_flip_pending_and_raise(self, **kwargs):
        ok, reason, ts = real_commit(self, **kwargs)
        assert ok is True
        _restore_hold_row(db, live_row)
        raise sqlite3.OperationalError("simulated post-commit contradiction")

    monkeypatch.setattr(PendingStore, "_commit_transfer", _commit_flip_pending_and_raise)
    first = confirm_held_transfer(
        prev.binding,
        expected_destination="agent:dest-b2",
        audit_db_path=str(db),
        transfer_dir=transfers,
    )
    monkeypatch.setattr(PendingStore, "_commit_transfer", real_commit)
    assert first.status == "rejected" and first.reason == "commit_outcome_unknown"

    # (a) PendingStore.consume() MUST refuse atomically!
    assert store.consume(held.pending_id) is None
    assert store.get_by_id(held.pending_id).status == "pending"

    # (b) ContextApprovals.consume_held() MUST refuse atomically!
    appr = ContextApprovals(str(db))
    k = scope_key(session_id, "claude-sonnet-4-6", hdrs)
    assert appr.consume_held(k, "reply-hash-1", held.pending_id) is False
    assert store.get_by_id(held.pending_id).status == "pending"

    # (c) End-to-end guard 'yes' MUST block (HTTP 402), NEVER forward held bytes or mark consumed!
    yes_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "yes"}],
        }
    ).encode("utf-8")
    out = evaluate(yes_body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)
    assert out.kind == "block"
    assert out.http_status == 402
    assert store.get_by_id(held.pending_id).status == "pending"

    # (d) Contradictory expired hold with transfer commit record: consume_expired() MUST refuse!
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET status = 'expired', expires_at = ? WHERE pending_id = ?",
            (time.time() - 30.0, held.pending_id),
        )
        conn.commit()
    assert appr.consume_expired(k, held.pending_id, "expired-reply-hash") is False
    assert store.get_by_id(held.pending_id).status == "expired"


def test_r9_b3_cli_reroute_pack_requires_exact_nonempty_session_for_gated_exports(tmp_path, capsys):
    """Codex R9-B3: explicit gated reroute pack MUST NOT default to 'cli' when --session is
    omitted/empty and MUST enforce exact (unstripped) equality across --session, Pak metadata,
    and authorization scope."""
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.protocol._handoff_limits import AUTHORIZATION_RECORD_CAPABILITY
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE

    req_file = tmp_path / "req_4fu.json"
    req_file.write_text(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [
                    {"role": "user", "content": "Migrate billing/ledger.py carefully."},
                    {"role": "assistant", "content": "Working."},
                    {"role": "user", "content": "Also check shard 1."},
                    {"role": "user", "content": "Also check shard 2."},
                    {"role": "user", "content": "Also check shard 3."},
                    {"role": "user", "content": "Also check shard 4."},
                ],
            }
        ),
        encoding="utf-8",
    )
    now_dt = datetime.now(timezone.utc)
    v2_reader = tmp_path / "v2_reader.json"
    v2_reader.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )

    def _write_authz(name: str, src_session: str) -> Path:
        p = tmp_path / f"authz_{name}.json"
        p.write_text(
            json.dumps(
                {
                    "scope": {
                        "project": "proj",
                        "workspace": "ws:1",
                        "recipient": "agent:dest-v2",
                        "revision": "rev1",
                        "source_session": src_session,
                    },
                    "complete": True,
                    "history": [
                        {
                            "role": "user",
                            "turn": 1,
                            "authority": "u1",
                            "effect": {"action": "migrate", "target": "billing"},
                            "state": "historical",
                            "expires": (now_dt + timedelta(hours=1))
                            .isoformat()
                            .replace("+00:00", "Z"),
                            "conditions": [],
                            "supersedes": None,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return p

    authz_cli = _write_authz("cli", "cli")
    authz_bound = _write_authz("bound", "bound")

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # 1. Omitted --session MUST be rejected even if authz record names "cli"!
    args_omit = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_cli),
            "--json",
        ]
    )
    assert args_omit.func(args_omit) == 1
    out_omit = json.loads(capsys.readouterr().out)
    assert out_omit["status"] == "rejected" and out_omit["reason"] == "source_session_required"

    # 2. Empty --session "" MUST be rejected!
    args_empty = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            "",
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_cli),
            "--json",
        ]
    )
    assert args_empty.func(args_empty) == 1
    out_empty = json.loads(capsys.readouterr().out)
    assert out_empty["status"] == "rejected" and out_empty["reason"] == "source_session_required"

    # 3. Whitespace-padded --session " bound " MUST be rejected on BOTH pack and check!
    args_pad = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            " bound ",
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_bound),
            "--json",
        ]
    )
    assert args_pad.func(args_pad) == 1
    out_pad = json.loads(capsys.readouterr().out)
    assert out_pad["status"] == "rejected" and out_pad["reason"] == "source_session_required"

    args_chk_pad = root.parse_args(
        [
            "reroute",
            "check",
            "--request-json",
            str(req_file),
            "--session",
            " bound ",
            "--history-tokens",
            "85000",
            "--cache",
            "expired",
            "--pack",
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_bound),
            "--json",
        ]
    )
    assert args_chk_pad.func(args_chk_pad) == 1
    out_chk_pad = json.loads(capsys.readouterr().out)
    assert out_chk_pad["status"] == "rejected"

    # 4. Exact matching --session bound MUST succeed with exact source_session_id == "bound"!
    args_ok = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            "bound",
            "--reader-capabilities",
            str(v2_reader),
            "--authorization-record",
            str(authz_bound),
            "--json",
        ]
    )
    assert args_ok.func(args_ok) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["pak"]["authority"] == "host_policy_gated"
    assert out_ok["pak"]["reroute_metadata"]["source_session_id"] == "bound"


def test_r9_m1_cli_cancel_with_corrupt_expires_at_revokes_approvals_and_exits_nonzero(
    tmp_path, capsys
):
    """Codex R9-M1: _cancel_hold() validates expires_at so CLI --cancel --json on a hold
    with expires_at='not-a-float' still revokes session approvals, omits revoked:v1, and
    returns exit 1 with structured JSON rejection."""
    import argparse

    from tokenpak.cli.commands.reroute import build_reroute_parser

    db = tmp_path / "r9_m1.db"
    session_id = "r9-m1-sess"
    hdrs = {"x-tokenpak-session": session_id}
    _, held = _store_hold(db, session_id=session_id)

    appr = ContextApprovals(str(db))
    appr.create(
        scope_key(session_id, "claude-sonnet-4-6", hdrs),
        TIPDirective(allow_scope="15m"),
        RiskEstimate("claude-sonnet-4-6", 100, 100, 200, 100, 0.01, 0.0),
        session_scope_key=scope_key(session_id, "", hdrs),
    )
    assert _approval_count(db) == 1

    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = 'not-a-float' WHERE pending_id = ?",
            (held.pending_id,),
        )
        conn.commit()

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))
    args_cancel = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--cancel",
            "--db",
            str(db),
            "--json",
        ]
    )
    rc = args_cancel.func(args_cancel)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "cancelled_revocation_incomplete"
    assert out["reason"] == "corrupt_expires_at"
    assert _approval_count(db) == 0
    with sqlite3.connect(str(db)) as conn:
        status = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (held.pending_id,)
        ).fetchone()[0]
        marker = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = 'revoked:v1'",
            (f"cancel:{held.pending_id}",),
        ).fetchone()
    assert status == "discarded"
    assert marker is None


# ---------------------------------------------------------------------------
# DR-2 Round 10 regressions (R10-B1 .. R10-B3, R10-M1)
# ---------------------------------------------------------------------------


def test_r10_b1_strict_source_session_type_and_unconditional_equality(tmp_path, capsys):
    """Codex R10-B1:
    (a) CLI authorization/reader loader MUST reject non-string JSON fields (123, True,
        None, ['s']) instead of coercing them with str().
    (b) export_transfer_for_reader() MUST unconditionally require pak.reroute_metadata
        with an exact non-empty string source_session_id matching both committed.session_id
        and scope.source_session (never skipping when metadata or key is absent).
    """
    import argparse
    from datetime import datetime, timedelta, timezone

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        HANDOFF_V2_PROFILE,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
    )
    from tokenpak.proxy._handoff_transfer import CommittedTransfer, export_transfer_for_reader

    now_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    req_file = tmp_path / "req_r10_b1.json"
    req_file.write_text(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "Review deploy.yaml"}],
            }
        ),
        encoding="utf-8",
    )
    v2_reader = tmp_path / "v2_reader_r10_b1.json"
    v2_reader.write_text(
        json.dumps(
            {
                "reader_id": "agent:dest-v2",
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )

    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))

    # (a) Non-string JSON source_session values MUST NOT be coerced with str().
    for idx, (bad_val, cli_sess) in enumerate(
        [(123, "123"), (True, "True"), (None, "None"), (["bound"], "['bound']")]
    ):
        authz_bad = tmp_path / f"authz_bad_{idx}.json"
        authz_bad.write_text(
            json.dumps(
                {
                    "scope": {
                        "project": "proj",
                        "workspace": "ws",
                        "recipient": "agent:dest-v2",
                        "revision": "rev1",
                        "source_session": bad_val,
                    },
                    "complete": True,
                    "history": [
                        {
                            "role": "user",
                            "turn": 1,
                            "authority": "direct_user",
                            "effect": {"action": "deploy", "target": "prod"},
                            "state": "withdrawn",
                            "expires": now_iso,
                            "conditions": [],
                            "supersedes": None,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        args = root.parse_args(
            [
                "reroute",
                "pack",
                "--request-json",
                str(req_file),
                "--session",
                cli_sess,
                "--reader-capabilities",
                str(v2_reader),
                "--authorization-record",
                str(authz_bad),
                "--json",
            ]
        )
        assert args.func(args) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "rejected"
        assert out["reason"] == "invalid_authorization_history"

    # Non-string reader_id must also fail closed rather than coercing to "123".
    bad_reader = tmp_path / "bad_reader_r10_b1.json"
    bad_reader.write_text(
        json.dumps(
            {
                "reader_id": 123,
                "protocol_version": HANDOFF_V2_PROFILE,
                "capabilities": [AUTHORIZATION_RECORD_CAPABILITY],
                "enforces_restrictions": True,
                "max_authorization_schema": 1,
            }
        ),
        encoding="utf-8",
    )
    authz_ok = tmp_path / "authz_ok_r10_b1.json"
    authz_ok.write_text(
        json.dumps(
            {
                "scope": {
                    "project": "proj",
                    "workspace": "ws",
                    "recipient": "123",
                    "revision": "rev1",
                    "source_session": "bound",
                },
                "complete": True,
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    args_bad_reader = root.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            "bound",
            "--reader-capabilities",
            str(bad_reader),
            "--authorization-record",
            str(authz_ok),
            "--json",
        ]
    )
    assert args_bad_reader.func(args_bad_reader) == 1
    out_br = json.loads(capsys.readouterr().out)
    assert out_br["status"] == "rejected"
    assert out_br["reason"] == "invalid_reader_capabilities"

    # (b) export_transfer_for_reader MUST unconditionally reject missing reroute_metadata,
    # missing source_session_id, or non-string source_session_id.
    scope = Scope(
        project="proj",
        workspace="ws",
        recipient="agent:dest-v2",
        revision="rev1",
        source_session="sess-exact",
    )
    reader = ReaderCapabilities(
        reader_id="agent:dest-v2",
        protocol_version=HANDOFF_V2_PROFILE,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=1,
    )

    def _make_committed(pak_dict: dict) -> CommittedTransfer:
        return CommittedTransfer(
            hold_id="tpg_r10_b1",
            session_id="sess-exact",
            generation=1,
            destination="agent:dest-v2",
            seed_digest="0" * 64,
            confirmation_digest="1" * 64,
            pak=pak_dict,
            seed_prompt="Seed",
            committed_at=1_700_000_000.0,
            delivery_status="committed_local",
        )

    for bad_pak, expected_code in (
        ({"pak_type": "handoff", "authority": "llm_generated"}, "source_session_required"),
        (
            {"pak_type": "handoff", "authority": "llm_generated", "reroute_metadata": {}},
            "source_session_required",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "reroute_metadata": {"source_session_id": 123},
            },
            "source_session_required",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "reroute_metadata": {"source_session_id": " sess-exact "},
            },
            "source_session_required",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "reroute_metadata": {"source_session_id": "other-session"},
            },
            "source_session_mismatch",
        ),
    ):
        with pytest.raises(ExportControlError) as exc_info:
            export_transfer_for_reader(
                _make_committed(bad_pak),
                scope=scope,
                history=(),
                complete=True,
                reader=reader,
            )
        assert exc_info.value.code == expected_code

    # Matching metadata succeeds cleanly.
    valid_hist = (
        Instruction(
            role="user",
            turn=1,
            authority="direct_user",
            effect=Effect("deploy", "prod"),
            state="withdrawn",
            expires=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    )
    exported = export_transfer_for_reader(
        _make_committed(
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "reroute_metadata": {"source_session_id": "sess-exact"},
            }
        ),
        scope=scope,
        history=valid_hist,
        complete=True,
        reader=reader,
    )
    assert exported["authority"] == "host_policy_gated"


def test_r10_b2_persist_non_portable_seed_uses_validated_immutable_snapshot(tmp_path, monkeypatch):
    """Codex R10-B2:
    Non-portable local seeds written by persist_handoff_pak() MUST be constructed
    exclusively from the validated immutable snapshot (mutating the caller's pak_dict
    during directory creation cannot alter the written file), the exact written bytes
    must match the scanned text, and validation failure must still omit/refuse cleanly.
    """
    from tokenpak.proxy import _handoff_check, reroute
    from tokenpak.security import DLPScanner

    aws_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    scans: list[str] = []
    real_scan = DLPScanner.scan

    def _rec_scan(self, text):
        scans.append(text)
        res = real_scan(self, text)
        # Simulate another thread mutating caller's pak_dict immediately after scan #1!
        if len(scans) == 1:
            pak["reroute_metadata"]["next_task"] = aws_secret
            pak["pak_id"] = "mutated-after-check"
        return res

    monkeypatch.setattr(DLPScanner, "scan", _rec_scan)

    pak = {
        "pak_type": "handoff",
        "authority": "llm_generated",
        "pak_id": "pak-r10-b2",
        "source": {"created_at": "2026-12-25T00:00:00Z"},
        "summary": "Write deploy.yaml",
        "reroute_metadata": {
            "source_session_id": "r10-b2-sess",
            "next_task": "Write deploy.yaml",
            "objective_status": "selected",
            "follow_ups_omitted": 1,
            "request_truncated": True,
        },
    }
    cfg = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    written_path = Path(reroute.persist_handoff_pak(pak, "Clean seed prompt", cfg, "r10-b2-sess"))
    written_text = written_path.read_text(encoding="utf-8")
    written_obj = json.loads(written_text)

    assert pak["reroute_metadata"]["next_task"] == aws_secret
    assert aws_secret not in written_text
    assert "mutated-after-check" not in written_text
    assert written_obj["authorization_required"] is True
    assert written_obj["local_seed_only"] is True
    assert written_obj["pak"]["pak_id"] == "pak-r10-b2"
    assert written_obj["pak"]["reroute_metadata"]["next_task"] == "Write deploy.yaml"
    assert written_text in scans
    # R11-M1: disk bytes must match scanned UTF-8 bytes verbatim (no CRLF translation on Windows).
    written_bytes = written_path.read_bytes()
    assert b"\r\n" not in written_bytes
    assert written_bytes == written_text.encode("utf-8")
    assert any(s.encode("utf-8") == written_bytes for s in scans)

    # Validation failure on a gated Pak MUST refuse with HandoffOmitted and leave an omission record.
    monkeypatch.setattr(DLPScanner, "scan", real_scan)
    dirty_pak = {
        "pak_type": "handoff",
        "authority": "llm_generated",
        "pak_id": "pak-r10-b2-dirty",
        "source": {"created_at": "2026-12-25T00:00:00Z"},
        "summary": aws_secret,
        "reroute_metadata": {
            "source_session_id": "r10-b2-dirty",
            "next_task": "Write deploy.yaml",
            "objective_status": "selected",
            "follow_ups_omitted": 1,
            "request_truncated": True,
        },
    }
    with pytest.raises(_handoff_check.HandoffOmitted):
        reroute.persist_handoff_pak(dirty_pak, "Clean seed prompt", cfg, "r10-b2-dirty")
    omitted_path = cfg.resolved_handoff_dir() / _handoff_check.handoff_name("r10-b2-dirty")
    assert omitted_path.exists()
    omitted_obj = json.loads(omitted_path.read_text(encoding="utf-8"))
    assert isinstance(omitted_obj["pak"].get("omitted"), str) and omitted_obj["pak"]["omitted"]
    assert aws_secret not in omitted_path.read_text(encoding="utf-8")


def test_r10_b3_cancel_hold_rejects_when_transfer_commit_record_exists(tmp_path, capsys):
    """Codex R10-B3:
    _cancel_hold() MUST check expired_approval_uses for an existing transfer:<pending_id>
    commit record inside BEGIN IMMEDIATE before updating status or writing revoked:v1.
    Both [TPK: cancel] and CLI --cancel --json must refuse cancellation on a contradictory
    pending + existing transfer commit fixture.
    """
    import argparse

    from tokenpak.cli.commands.reroute import build_reroute_parser
    from tokenpak.proxy.tokenpak_guard.orchestrator import prepare_inbound
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig as SpendGuardConfig

    db = tmp_path / "r10_b3.db"
    tdir = tmp_path / "transfers"
    session_id = "r10-b3-sess"
    hdrs = {"x-tokenpak-session": session_id}
    store, held = _store_hold(db, session_id=session_id)

    live_row = _hold_row(db, held.pending_id)
    preview = preview_held_transfer(
        held.pending_id,
        destination="agent:dest",
        audit_db_path=str(db),
    )
    res = confirm_held_transfer(
        preview.binding,
        audit_db_path=str(db),
        transfer_dir=tdir,
        deliver=lambda _c: None,
        **reader_rights(tmp_path, preview),
    )
    assert res.status == "transferred"

    # Reintroduce contradictory status='pending' while transfer:<id> commit record remains.
    _restore_hold_row(db, live_row)

    # 1. Guard [TPK: cancel] MUST refuse cancellation without writing revoked:v1 or discarding.
    cfg = SpendGuardConfig(enabled=True, audit_db_path=str(db))
    cancel_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "[TPK: cancel]"}],
        }
    ).encode("utf-8")
    inbound = prepare_inbound(
        cancel_body,
        "claude-sonnet-4-6",
        session_id,
        hdrs,
        config=cfg,
    )
    assert inbound.outcome is not None
    assert inbound.outcome.kind == "block"
    assert inbound.outcome.http_status == 402
    assert inbound.outcome.audit_event == "cancel_race"
    err = json.loads(inbound.outcome.response_body)["error"]
    assert err["type"] == "tokenpak_guard_hold_already_settled"
    assert err["reason"] == "hold_already_transferred"

    # 2. CLI --cancel --json MUST also refuse cancellation.
    root = argparse.ArgumentParser()
    build_reroute_parser(root.add_subparsers(dest="cmd"))
    args_cancel = root.parse_args(
        [
            "reroute",
            "transfer",
            "--hold-id",
            held.pending_id,
            "--cancel",
            "--db",
            str(db),
            "--json",
        ]
    )
    rc = args_cancel.func(args_cancel)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "rejected"
    assert out["reason"] == "hold_already_transferred"

    # Hold status remains untouched, no revoked:v1 written, transfer commit record intact.
    with sqlite3.connect(str(db)) as conn:
        status = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (held.pending_id,)
        ).fetchone()[0]
        cancel_marker = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ?",
            (f"cancel:{held.pending_id}",),
        ).fetchone()
        transfer_rec = conn.execute(
            "SELECT 1 FROM expired_approval_uses WHERE scope_key = ?",
            (f"transfer:{held.pending_id}",),
        ).fetchone()
    assert status == "pending"
    assert cancel_marker is None
    assert transfer_rec is not None


def test_r10_m1_consumption_paths_reject_negative_and_nonfinite_expires_at(tmp_path):
    """Codex R10-M1:
    PendingStore.consume(), ContextApprovals.consume_held(), and
    ContextApprovals.consume_expired() MUST validate _is_finite_ts(expires_at) and
    row integrity inside BEGIN IMMEDIATE BEFORE executing UPDATE/COMMIT, rejecting
    negative (-1.0) and non-finite (inf) expires_at without modifying the row.
    """
    db = tmp_path / "r10_m1.db"
    store = PendingStore(str(db))
    appr = ContextApprovals(str(db))

    cases = [
        ("neg", -1.0, "pending"),
        ("inf", float("inf"), "pending"),
        ("neg_exp", -1.0, "expired"),
    ]
    for label, bad_exp, initial_status in cases:
        _, held = _store_hold(db, session_id=f"r10-m1-{label}")
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = ?, status = ? WHERE pending_id = ?",
                (bad_exp, initial_status, held.pending_id),
            )
            conn.commit()

        key = scope_key(f"r10-m1-{label}", "claude-sonnet-4-6", {})
        assert store.consume(held.pending_id) is None
        assert appr.consume_held(key, f"reply-held-{label}", held.pending_id) is False
        assert appr.consume_expired(key, held.pending_id, f"reply-exp-{label}") is False

        with sqlite3.connect(str(db)) as conn:
            row_status = conn.execute(
                "SELECT status FROM pending_requests WHERE pending_id = ?", (held.pending_id,)
            ).fetchone()[0]
        assert row_status == initial_status

    # Corrupted gzip blob on an otherwise valid live/expired hold must also NOT mutate status.
    _, corrupt_live = _store_hold(db, session_id="r10-m1-corrupt-live")
    _, corrupt_exp = _store_hold(db, session_id="r10-m1-corrupt-exp")
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ? WHERE pending_id = ?",
            (b"not-valid-gzip", corrupt_live.pending_id),
        )
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ?, expires_at = ? WHERE pending_id = ?",
            (b"not-valid-gzip", time.time() - 60.0, corrupt_exp.pending_id),
        )
        conn.commit()

    assert store.consume(corrupt_live.pending_id) is None
    assert appr.consume_held("k-live", "r-live", corrupt_live.pending_id) is False
    assert appr.consume_expired("k-exp", corrupt_exp.pending_id, "r-exp") is False
    with sqlite3.connect(str(db)) as conn:
        live_st = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?",
            (corrupt_live.pending_id,),
        ).fetchone()[0]
        exp_st = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?",
            (corrupt_exp.pending_id,),
        ).fetchone()[0]
    assert live_st == "pending"
    assert exp_st == "pending"


# ---------------------------------------------------------------------------
# DR-2 Round 11 regressions (R11-B1 .. R11-B3, R11-M1)
# ---------------------------------------------------------------------------


def test_r11_b1_consumption_refreshes_now_after_row_validation(tmp_path, monkeypatch):
    """Codex R11-B1:
    PendingStore.consume(), ContextApprovals.consume_held(), and
    ContextApprovals.consume_expired() MUST refresh time.time() immediately BEFORE
    the conditional UPDATE AFTER _row_to_pending() completes so a hold expiring
    during validation is never consumed.
    """
    from tokenpak.proxy.tokenpak_guard import approvals as appr_mod
    from tokenpak.proxy.tokenpak_guard import pending as pend_mod

    db = tmp_path / "r11_b1.db"
    store = PendingStore(str(db))
    appr = ContextApprovals(str(db))

    base_t = 1_700_000_000.0
    _, h_consume = _store_hold(db, session_id="r11-b1-consume")
    _, h_held = _store_hold(db, session_id="r11-b1-held")
    _, h_exp = _store_hold(db, session_id="r11-b1-exp")
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id IN (?, ?)",
            (base_t + 10.0, h_consume.pending_id, h_held.pending_id),
        )
        conn.execute(
            "UPDATE pending_requests SET expires_at = ? WHERE pending_id = ?",
            (base_t - 5.0, h_exp.pending_id),
        )
        conn.commit()

    clock = [base_t]
    real_row_to_pending = pend_mod._row_to_pending

    def _advancing_row_to_pending(row):
        parsed = real_row_to_pending(row)
        # Advance wall clock past expires_at mid-validation!
        clock[0] = base_t + 20.0
        return parsed

    monkeypatch.setattr(pend_mod, "_row_to_pending", _advancing_row_to_pending)
    monkeypatch.setattr(pend_mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(appr_mod.time, "time", lambda: clock[0])

    # 1. PendingStore.consume() must see refreshed clock (base_t + 20 > base_t + 10) and refuse.
    clock[0] = base_t
    assert store.consume(h_consume.pending_id) is None

    # 2. ContextApprovals.consume_held() must see refreshed clock and refuse.
    clock[0] = base_t
    assert appr.consume_held("k-r11-b1", "reply-r11-b1", h_held.pending_id) is False

    with sqlite3.connect(str(db)) as conn:
        st_consume = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_consume.pending_id,)
        ).fetchone()[0]
        st_held = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_held.pending_id,)
        ).fetchone()[0]
    assert st_consume == "pending"
    assert st_held == "pending"

    # 3. ContextApprovals.consume_expired() must record the refreshed post-validation timestamp.
    clock[0] = base_t
    assert appr.consume_expired("k-r11-b1-exp", h_exp.pending_id, "reply-r11-b1-exp") is True
    with sqlite3.connect(str(db)) as conn:
        used_at = conn.execute(
            "SELECT used_at FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
            ("k-r11-b1-exp", "reply-r11-b1-exp"),
        ).fetchone()[0]
    assert used_at == base_t + 20.0


def test_r11_b2_discard_expired_and_admission_preserve_transfer_commit_rows(tmp_path):
    """Codex R11-B2:
    discard_expired() (and retire()/expire_old()/fresh admission) MUST atomically
    exclude rows that have an existing transfer:<pending_id> commit record in
    expired_approval_uses.
    """
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig as SpendGuardConfig

    db = tmp_path / "r11_b2.db"
    tdir = tmp_path / "transfers"
    session_id = "r11-b2-sess"
    hdrs = {"x-tokenpak-session": session_id}

    store, h_committed = _store_hold(db, session_id=session_id)
    _, h_ordinary_expired = _store_hold(db, session_id=session_id)

    preview = preview_held_transfer(
        h_committed.pending_id,
        destination="agent:dest",
        audit_db_path=str(db),
    )
    res = confirm_held_transfer(
        preview.binding,
        audit_db_path=str(db),
        transfer_dir=tdir,
        deliver=lambda _c: None,
        **reader_rights(tmp_path, preview),
    )
    assert res.status == "transferred"

    # Reintroduce contradictory expired pending row while transfer:<id> commit record remains,
    # and expire the ordinary hold in the same session.
    past = time.time() - 120.0
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET status = 'pending', expires_at = ? WHERE pending_id = ?",
            (past, h_committed.pending_id),
        )
        conn.execute(
            "UPDATE pending_requests SET status = 'pending', expires_at = ? WHERE pending_id = ?",
            (past, h_ordinary_expired.pending_id),
        )
        conn.commit()

    # 1. Direct bulk discard_expired() discards ordinary expired hold but preserves committed row.
    store.discard_expired(session_id)
    with sqlite3.connect(str(db)) as conn:
        st_committed = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_committed.pending_id,)
        ).fetchone()[0]
        st_ordinary = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?",
            (h_ordinary_expired.pending_id,),
        ).fetchone()[0]
    assert st_committed == "pending"
    assert st_ordinary == "discarded"

    # 2. retire() and expire_old() must also never overwrite a transfer-committed row.
    assert store.retire(h_committed.pending_id) is False
    assert store.expire_old() == 0
    with sqlite3.connect(str(db)) as conn:
        assert (
            conn.execute(
                "SELECT status FROM pending_requests WHERE pending_id = ?",
                (h_committed.pending_id,),
            ).fetchone()[0]
            == "pending"
        )

    # 3. Production admission path on a fresh small request (hits orchestrator.py:1556-1565)
    # must NOT bulk-discard the transfer-committed row.
    cfg = SpendGuardConfig(enabled=True, audit_db_path=str(db))
    fresh_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Hello, quick question."}],
        }
    ).encode("utf-8")
    outcome = evaluate(fresh_body, "claude-sonnet-4-6", session_id, hdrs, config=cfg)
    assert outcome.kind == "forward"
    with sqlite3.connect(str(db)) as conn:
        st_after_admit = conn.execute(
            "SELECT status FROM pending_requests WHERE pending_id = ?", (h_committed.pending_id,)
        ).fetchone()[0]
    assert st_after_admit == "pending"


def test_r11_b3_context_bridge_rejects_mismatched_source_session_before_signing_or_commit(
    tmp_path, monkeypatch
):
    """Codex R11-B3:
    ContextBridge.publish_handoff() and export_handoff_for_reader() MUST enforce exact
    non-empty string equality between pak.reroute_metadata.source_session_id and
    source_session / scope.source_session BEFORE manifest signing or artifact/grant commit.
    """
    from datetime import datetime, timedelta, timezone

    from tokenpak.context import bridge as bridge_mod
    from tokenpak.context.bridge import ArtifactPayload, ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        HANDOFF_V2_PROFILE,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
        export_handoff_for_reader,
    )
    from tokenpak.protocol.signer import generate_local_signer

    store = ContextStore(tmp_path / "ctx_r11_b3.db")
    bridge = ContextBridge(store)
    signer = generate_local_signer("agent:source", tmp_path / "keys")

    sign_calls = 0
    real_sign_v2 = bridge_mod.sign_handoff_v2

    def _counting_sign_v2(manifest, sgn):
        nonlocal sign_calls
        sign_calls += 1
        return real_sign_v2(manifest, sgn)

    monkeypatch.setattr(bridge_mod, "sign_handoff_v2", _counting_sign_v2)

    now_dt = datetime.now(timezone.utc)
    hist = (
        Instruction(
            role="user",
            turn=1,
            authority="direct_user",
            effect=Effect("deploy", "prod"),
            state="withdrawn",
            expires=now_dt + timedelta(hours=1),
        ),
    )
    reader = ReaderCapabilities(
        reader_id="agent:dest-v2",
        protocol_version=HANDOFF_V2_PROFILE,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=1,
    )
    artifact = ArtifactPayload(data=b"artifact-bytes", kind="text", summary="test artifact")

    bad_cases = [
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "summary": "Review deploy.yaml",
                "reroute_metadata": {
                    "source_session_id": "other-session",
                    "objective_status": "selected",
                    "next_task": "Review deploy.yaml",
                    "request_truncated": False,
                    "follow_ups_omitted": 0,
                    "constraints_omitted": 0,
                    "attachments_omitted": 0,
                    "candidates_omitted": 0,
                    "objective_shortened": False,
                    "constraints_shortened": False,
                    "candidates_shortened": False,
                    "instructions_changed": False,
                    "uncertain_effects": [],
                },
            },
            "source_session_mismatch",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "summary": "Review deploy.yaml",
                "reroute_metadata": {
                    "objective_status": "selected",
                    "next_task": "Review deploy.yaml",
                },
            },
            "source_session_required",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "summary": "Review deploy.yaml",
                "reroute_metadata": {"source_session_id": " sess-a "},
            },
            "source_session_required",
        ),
        (
            {
                "pak_type": "handoff",
                "authority": "llm_generated",
                "summary": "Review deploy.yaml",
                "reroute_metadata": "not-a-dict",
            },
            "source_session_required",
        ),
    ]

    for bad_pak, expected_code in bad_cases:
        # 1. Direct export_handoff_for_reader rejects mismatched/missing source_session_id.
        with pytest.raises(ExportControlError) as exc_direct:
            export_handoff_for_reader(
                bad_pak,
                scope=Scope("proj", "ws:1", "agent:dest-v2", "rev1", "sess-a"),
                history=hist,
                complete=True,
                reader=reader,
            )
        assert exc_direct.value.code == expected_code

        # 2. Gated ContextBridge.publish_handoff rejects BEFORE signing or committing.
        with pytest.raises(ExportControlError) as exc_gated:
            bridge.publish_handoff(
                signer=signer,
                recipient="agent:dest-v2",
                scope_project="proj",
                workspace="ws:1",
                source_session="sess-a",
                revision="rev1",
                continuation_pak=bad_pak,
                artifacts=[artifact],
                now=now_dt,
                authorization_history=hist,
                authorization_complete=True,
                target_reader=reader,
            )
        assert exc_gated.value.code == expected_code

        # 3. Ungated ContextBridge.publish_handoff also rejects BEFORE signing or committing.
        with pytest.raises(ExportControlError) as exc_ungated:
            bridge.publish_handoff(
                signer=signer,
                recipient="agent:dest-v2",
                scope_project="proj",
                workspace="ws:1",
                source_session="sess-a",
                revision="rev1",
                continuation_pak=bad_pak,
                artifacts=[artifact],
                now=now_dt,
            )
        assert exc_ungated.value.code == expected_code

    # Zero signatures produced and zero artifacts/grants/manifests committed!
    assert sign_calls == 0
    with sqlite3.connect(str(tmp_path / "ctx_r11_b3.db")) as conn:
        for tbl in ("ctx_objects", "ctx_manifests", "ctx_scoped_grants", "ctx_scoped_blobs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0

    # Matching source_session_id publishes and signs cleanly.
    ok_pak = {
        "pak_type": "handoff",
        "authority": "llm_generated",
        "summary": "Review deploy.yaml",
        "reroute_metadata": {
            "source_session_id": "sess-a",
            "objective_status": "selected",
            "next_task": "Review deploy.yaml",
            "request_truncated": False,
            "follow_ups_omitted": 0,
            "constraints_omitted": 0,
            "attachments_omitted": 0,
            "candidates_omitted": 0,
            "objective_shortened": False,
            "constraints_shortened": False,
            "candidates_shortened": False,
            "instructions_changed": False,
            "uncertain_effects": [],
        },
    }
    env = bridge.publish_handoff(
        signer=signer,
        recipient="agent:dest-v2",
        scope_project="proj",
        workspace="ws:1",
        source_session="sess-a",
        revision="rev1",
        continuation_pak=ok_pak,
        artifacts=[artifact],
        now=now_dt,
        authorization_history=hist,
        authorization_complete=True,
        target_reader=reader,
    )
    assert env.manifest_sha256
    assert sign_calls == 1


# ---------------------------------------------------------------------------
# DR-2 Round 12 regressions (R12-B1, R12-B2)
# ---------------------------------------------------------------------------


def test_r12_b1_platform_tokenpak_reroute_without_metadata_fails_closed(tmp_path, monkeypatch):
    """Codex R12-B1:
    A reroute Pak identified via source.platform == 'tokenpak_reroute' WITHOUT
    'reroute_metadata' MUST fail closed in BOTH export_handoff_for_reader() and
    ContextBridge.publish_handoff() BEFORE signing or committing any artifacts/grants.
    """
    from datetime import datetime, timedelta, timezone

    from tokenpak.context import bridge as bridge_mod
    from tokenpak.context.bridge import ArtifactPayload, ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        HANDOFF_V2_PROFILE,
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
        export_handoff_for_reader,
    )
    from tokenpak.protocol.signer import generate_local_signer

    store = ContextStore(tmp_path / "ctx_r12_b1.db")
    bridge = ContextBridge(store)
    signer = generate_local_signer("agent:source", tmp_path / "keys")

    sign_calls = 0
    real_sign_v2 = bridge_mod.sign_handoff_v2

    def _counting_sign_v2(manifest, sgn):
        nonlocal sign_calls
        sign_calls += 1
        return real_sign_v2(manifest, sgn)

    monkeypatch.setattr(bridge_mod, "sign_handoff_v2", _counting_sign_v2)

    now_dt = datetime.now(timezone.utc)
    hist = (
        Instruction(
            role="user",
            turn=1,
            authority="direct_user",
            effect=Effect("deploy", "prod"),
            state="withdrawn",
            expires=now_dt + timedelta(hours=1),
        ),
    )
    reader = ReaderCapabilities(
        reader_id="agent:dest-v2",
        protocol_version=HANDOFF_V2_PROFILE,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=1,
    )
    artifact = ArtifactPayload(data=b"artifact-bytes", kind="text", summary="test artifact")

    platform_only_pak = {
        "pak_type": "handoff",
        "authority": "llm_generated",
        "summary": "Review deploy.yaml",
        "source": {"platform": "tokenpak_reroute", "created_at": now_dt.isoformat()},
    }

    # 1. export_handoff_for_reader MUST reject source.platform == 'tokenpak_reroute' missing metadata.
    with pytest.raises(ExportControlError) as exc_exp:
        export_handoff_for_reader(
            platform_only_pak,
            scope=Scope("proj", "ws:1", "agent:dest-v2", "rev1", "sess-r12"),
            history=hist,
            complete=True,
            reader=reader,
        )
    assert exc_exp.value.code == "source_session_required"

    # 2. ContextBridge.publish_handoff (gated) MUST reject before signing or commit.
    with pytest.raises(ExportControlError) as exc_br_gated:
        bridge.publish_handoff(
            signer=signer,
            recipient="agent:dest-v2",
            scope_project="proj",
            workspace="ws:1",
            source_session="sess-r12",
            revision="rev1",
            continuation_pak=platform_only_pak,
            artifacts=[artifact],
            now=now_dt,
            authorization_history=hist,
            authorization_complete=True,
            target_reader=reader,
        )
    assert exc_br_gated.value.code == "source_session_required"

    # 3. ContextBridge.publish_handoff (ungated) MUST also reject before signing or commit.
    with pytest.raises(ExportControlError) as exc_br_ungated:
        bridge.publish_handoff(
            signer=signer,
            recipient="agent:dest-v2",
            scope_project="proj",
            workspace="ws:1",
            source_session="sess-r12",
            revision="rev1",
            continuation_pak=platform_only_pak,
            artifacts=[artifact],
            now=now_dt,
        )
    assert exc_br_ungated.value.code == "source_session_required"

    assert sign_calls == 0
    with sqlite3.connect(str(tmp_path / "ctx_r12_b1.db")) as conn:
        for tbl in ("ctx_objects", "ctx_manifests", "ctx_scoped_grants", "ctx_scoped_blobs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0


def test_r12_b2_deepcopy_snapshot_isolates_caller_mutation_during_publish_and_export(tmp_path):
    """Codex R12-B2:
    export_handoff_for_reader() and ContextBridge._prepare_handoff() MUST capture a
    deep-copied detached snapshot BEFORE validation so mutating nested caller_pak
    fields during artifact iteration or post-export cannot alter the validated
    session ID reaching manifest construction, signing, or exported output.
    """
    from datetime import datetime, timedelta, timezone

    from tokenpak.context.bridge import ArtifactPayload, ContextBridge
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol._handoff_limits import (
        AUTHORIZATION_RECORD_CAPABILITY,
        HANDOFF_V2_PROFILE,
        Effect,
        Instruction,
        ReaderCapabilities,
        Scope,
        export_handoff_for_reader,
    )
    from tokenpak.protocol.signer import generate_local_signer

    store = ContextStore(tmp_path / "ctx_r12_b2.db")
    bridge = ContextBridge(store)
    signer = generate_local_signer("agent:source", tmp_path / "keys")
    now_dt = datetime.now(timezone.utc)
    hist = (
        Instruction(
            role="user",
            turn=1,
            authority="direct_user",
            effect=Effect("deploy", "prod"),
            state="withdrawn",
            expires=now_dt + timedelta(hours=1),
        ),
    )
    reader = ReaderCapabilities(
        reader_id="agent:dest-v2",
        protocol_version=HANDOFF_V2_PROFILE,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=1,
    )

    def _fresh_pak() -> dict:
        return {
            "pak_type": "handoff",
            "authority": "llm_generated",
            "summary": "Review deploy.yaml",
            "source": {"platform": "tokenpak_reroute", "created_at": now_dt.isoformat()},
            "reroute_metadata": {
                "source_session_id": "sess-valid",
                "objective_status": "selected",
                "next_task": "Review deploy.yaml",
                "request_truncated": False,
                "follow_ups_omitted": 0,
                "constraints_omitted": 0,
                "attachments_omitted": 0,
                "candidates_omitted": 0,
                "objective_shortened": False,
                "constraints_shortened": False,
                "candidates_shortened": False,
                "instructions_changed": False,
                "uncertain_effects": [],
            },
        }

    # 1. export_handoff_for_reader returns a deeply detached copy (mutating caller_pak
    # afterwards MUST NOT mutate exported['reroute_metadata']).
    caller_export = _fresh_pak()
    exported = export_handoff_for_reader(
        caller_export,
        scope=Scope("proj", "ws:1", "agent:dest-v2", "rev1", "sess-valid"),
        history=hist,
        complete=True,
        reader=reader,
    )
    caller_export["reroute_metadata"]["source_session_id"] = "sess-mutated-after-export"
    assert exported["reroute_metadata"]["source_session_id"] == "sess-valid"

    # 2. Mutating caller_pak during artifact iteration in BOTH ungated and gated
    # ContextBridge.publish_handoff() MUST NOT alter the signed manifest's continuation_pak!
    for gated in (False, True):
        caller_pak = _fresh_pak()

        def _mutating_artifacts():
            caller_pak["reroute_metadata"]["source_session_id"] = "sess-tampered"
            caller_pak["reroute_metadata"]["next_task"] = "Tampered task"
            yield ArtifactPayload(data=b"payload", kind="text", summary="art")

        kwargs: dict = {}
        if gated:
            kwargs = {
                "authorization_history": hist,
                "authorization_complete": True,
                "target_reader": reader,
            }
        env = bridge.publish_handoff(
            signer=signer,
            recipient="agent:dest-v2",
            scope_project="proj",
            workspace="ws:1",
            source_session="sess-valid",
            revision="rev1",
            continuation_pak=caller_pak,
            artifacts=_mutating_artifacts(),
            now=now_dt,
            **kwargs,
        )
        assert caller_pak["reroute_metadata"]["source_session_id"] == "sess-tampered"
        assert "sess-tampered" not in env.wire
        assert "Tampered task" not in env.wire
        signed_meta = json.loads(env.wire)["continuation_pak"]["reroute_metadata"]
        assert signed_meta["source_session_id"] == "sess-valid"
        assert signed_meta["next_task"] == "Review deploy.yaml"


@pytest.mark.parametrize("settled", ["transferred", "consumed"])
def test_a_no_that_loses_the_race_is_never_sent_as_a_new_request(tmp_path, monkeypatch, settled):
    """The whole guard, with limits that would let the short reply through."""
    from tokenpak.proxy.tokenpak_guard.orchestrator import evaluate
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig as SpendGuardConfig

    db = tmp_path / "race.db"
    _, hold = _store_hold(db, session_id="late-no")
    preview = preview_held_transfer(
        hold.pending_id, destination="agent:dest", audit_db_path=str(db)
    )
    real_latest = PendingStore.latest_hold
    raced = []

    def latest_then_settle(self, *args, **kwargs):
        got = real_latest(self, *args, **kwargs)
        if got is not None and not raced:
            raced.append(True)
            if settled == "transferred":
                result = confirm_held_transfer(
                    preview.binding, audit_db_path=str(db), transfer_dir=tmp_path / "transfers"
                )
                assert result.status == "transferred"
            else:
                with sqlite3.connect(str(db)) as conn:
                    conn.execute("UPDATE pending_requests SET status='consumed'")
        return got

    monkeypatch.setattr(PendingStore, "latest_hold", latest_then_settle)
    reply = json.dumps({"model": hold.model, "messages": [{"role": "user", "content": "no"}]})
    outcome = evaluate(
        reply.encode("utf-8"),
        hold.model,
        "late-no",
        dict(hold.raw_request_headers),
        config=SpendGuardConfig(enabled=True, audit_db_path=str(db)),
    )
    assert raced
    assert (outcome.kind, outcome.http_status) == ("block", 402)
    error = json.loads(outcome.response_body)["error"]
    assert error["type"] == "tokenpak_guard_hold_already_settled"


@pytest.mark.parametrize("when", ["preview", "confirm"])
def test_a_hold_without_a_route_transfers_only_the_request_of_its_hash(tmp_path, when):
    """A hold of 1.37.1 has no route, so reading it does not compare its hash."""
    db = tmp_path / "old.db"
    _, hold = _store_hold(db, held_route="")
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE pending_requests SET held_route = ''")
    other = _large_request()
    other["messages"][-1]["content"] = "Another request"
    preview = None
    if when == "confirm":
        preview = preview_held_transfer(
            hold.pending_id, destination="agent:dest", audit_db_path=str(db)
        )
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_blob = ?",
            (gzip.compress(json.dumps(other).encode("utf-8")),),
        )
    if preview is None:
        with pytest.raises(TransferRejectedError) as refused:
            preview_held_transfer(hold.pending_id, destination="agent:dest", audit_db_path=str(db))
        assert refused.value.code == "hash_mismatch"
        return
    result = confirm_held_transfer(
        preview.binding, audit_db_path=str(db), transfer_dir=tmp_path / "transfers"
    )
    assert (result.status, result.reason) == ("rejected", "hash_mismatch")
    assert _hold_row(db, hold.pending_id)["status"] == "pending"
