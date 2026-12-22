"""Unit tests for the durable write-ahead execution-plan ledger.

Covers the atomicity/status-transition semantics in isolation (independent
of the chaos-level restart scenario in ``tests/chaos/test_proxy_restart_midstream.py``).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest

from tests.proxy.test_route_plan import _start_mock_upstream, _start_proxy
from tokenpak.proxy import execution_ledger as el


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path, monkeypatch):
    db_path = tmp_path / "execution_ledger.db"
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "1")
    el._SCHEMA_READY.clear()
    yield db_path
    el._SCHEMA_READY.clear()


def test_begin_plan_creates_in_flight_row():
    el.begin_plan(
        "plan-1",
        request_id="req-1",
        request_hash="abc123",
        target_url="https://api.anthropic.com/v1/messages",
        stream_started=False,
    )
    row = el.lookup_plan("plan-1")
    assert row is not None
    assert row["status"] == "in_flight"
    assert row["request_id"] == "req-1"
    assert row["request_hash"] == "abc123"
    assert row["stream_started"] == 0


def test_complete_plan_transitions_from_in_flight():
    el.begin_plan("plan-2", request_id="req-2")
    el.complete_plan("plan-2")
    row = el.lookup_plan("plan-2")
    assert row["status"] == "completed"


def test_fail_plan_transitions_from_in_flight():
    el.begin_plan("plan-3", request_id="req-3")
    el.fail_plan("plan-3", reason="upstream_5xx_exhausted")
    row = el.lookup_plan("plan-3")
    assert row["status"] == "failed"
    assert row["failure_reason"] == "upstream_5xx_exhausted"


def test_fail_plan_is_a_noop_once_already_completed():
    """The WHERE status='in_flight' guard: fail_plan must not clobber a
    success recorded earlier by complete_plan — this is what makes the
    defensive catch-all fail_plan() call in server.py's finally-block safe.
    """
    el.begin_plan("plan-4", request_id="req-4")
    el.complete_plan("plan-4")
    el.fail_plan("plan-4", reason="handler_exit_unrecorded")
    row = el.lookup_plan("plan-4")
    assert row["status"] == "completed"
    assert row["failure_reason"] == ""


def test_complete_plan_is_a_noop_once_already_failed():
    el.begin_plan("plan-5", request_id="req-5")
    el.fail_plan("plan-5", reason="non_retryable_http_400")
    el.complete_plan("plan-5")
    row = el.lookup_plan("plan-5")
    assert row["status"] == "failed"


def test_begin_plan_on_unknown_plan_id_is_a_fresh_row_after_reuse():
    """Reusing a tip_plan_id (e.g. an actual client retry within the same
    process) resets status back to in_flight rather than erroring on the
    PRIMARY KEY collision.
    """
    el.begin_plan("plan-6", request_id="req-6a")
    el.complete_plan("plan-6")
    el.begin_plan("plan-6", request_id="req-6b")
    row = el.lookup_plan("plan-6")
    assert row["status"] == "in_flight"
    assert row["request_id"] == "req-6b"


def test_recover_orphaned_plans_only_touches_in_flight_rows():
    el.begin_plan("plan-orphan", request_id="req-o")
    el.begin_plan("plan-done", request_id="req-d")
    el.complete_plan("plan-done")

    recovered = el.recover_orphaned_plans()
    ids = {r["tip_plan_id"] for r in recovered}
    assert ids == {"plan-orphan"}

    assert el.lookup_plan("plan-orphan")["status"] == "failed"
    assert el.lookup_plan("plan-orphan")["failure_reason"] == el.RESTART_FAILURE_REASON
    assert el.lookup_plan("plan-done")["status"] == "completed"


def test_check_restart_recovered_failure_is_single_delivery():
    el.begin_plan("plan-signal", request_id="req-s")
    el.recover_orphaned_plans()

    first = el.check_restart_recovered_failure("plan-signal")
    assert first is not None
    assert first["tip_plan_id"] == "plan-signal"

    second = el.check_restart_recovered_failure("plan-signal")
    assert second is None


def test_check_restart_recovered_failure_ignores_ordinary_failures():
    """Only failures produced by the restart-recovery pass should trip the
    ingress short-circuit — an ordinary in-process upstream failure (e.g. a
    non-retryable 400) is already handled by upstream_retry.py's existing
    same-process path and must not be double-signaled here.
    """
    el.begin_plan("plan-ordinary-fail", request_id="req-of")
    el.fail_plan("plan-ordinary-fail", reason="non_retryable_http_400")
    assert el.check_restart_recovered_failure("plan-ordinary-fail") is None


def test_hash_request_is_stable_sha256():
    import hashlib

    body = b'{"model": "claude-sonnet-4-5"}'
    assert el.hash_request(body) == hashlib.sha256(body).hexdigest()
    assert el.hash_request(None) == hashlib.sha256(b"").hexdigest()


def test_concurrent_begin_complete_does_not_corrupt_status():
    """Threaded smoke test — many concurrent plans, each begun and completed
    on its own thread. Every row should land 'completed', none 'in_flight'.
    """

    def worker(i: int) -> None:
        plan_id = f"plan-concurrent-{i}"
        el.begin_plan(plan_id, request_id=f"req-{i}")
        el.complete_plan(plan_id)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    for i in range(16):
        row = el.lookup_plan(f"plan-concurrent-{i}")
        assert row is not None
        assert row["status"] == "completed"


def test_disabled_flag_short_circuits_all_writes(monkeypatch):
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "0")
    el.begin_plan("plan-disabled", request_id="req-disabled")
    assert el.lookup_plan("plan-disabled") is None
    assert el.recover_orphaned_plans() == []


# ---------------------------------------------------------------------------
# The ledger file is deleted while the process runs
# ---------------------------------------------------------------------------


def _rows(db_path) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(
            "SELECT tip_plan_id, status FROM execution_plans ORDER BY tip_plan_id"
        ).fetchall()


def _delete(db_path) -> None:
    for suffix in ("", "-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)


def _empty(db_path) -> None:
    _delete(db_path)
    db_path.touch()


def _delete_folder_and_file(db_path) -> None:
    _delete(db_path)
    db_path.parent.rmdir()


def _delete_and_leave_the_wal(db_path) -> None:
    wal = db_path.with_name(db_path.name + "-wal")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE execution_plans SET request_id='in the wal'")
        conn.commit()
        kept = wal.read_bytes()
    assert kept
    _delete(db_path)
    wal.write_bytes(kept)


@pytest.mark.parametrize(
    "remove", [_delete, _empty, _delete_folder_and_file, _delete_and_leave_the_wal]
)
def test_later_plans_are_recorded_after_the_file_is_deleted(tmp_path, monkeypatch, caplog, remove):
    db_path = tmp_path / "home" / "execution_ledger.db"
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(db_path))
    el.begin_plan("before", request_id="r1")
    remove(db_path)

    with caplog.at_level(logging.WARNING, logger=el.__name__):
        for plan in ("a", "b", "c"):
            el.begin_plan(plan, request_id=f"r-{plan}")
    assert el.complete_plan("a") is True
    el.fail_plan("b", reason="upstream")

    # One row for each later plan, and none for the plan of the deleted file.
    assert _rows(db_path) == [("a", "completed"), ("b", "failed"), ("c", "in_flight")]
    assert ["a new ledger starts" in r.getMessage() for r in caplog.records] == [True]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    # A restart still finds the plan that was in flight, once.
    el._SCHEMA_READY.clear()
    assert [p["tip_plan_id"] for p in el.recover_orphaned_plans()] == ["c"]
    assert el.check_restart_recovered_failure("c") is not None
    assert el.check_restart_recovered_failure("c") is None


@pytest.mark.parametrize(
    "call",
    [
        lambda: el.complete_plan("before"),
        lambda: el.fail_plan("before", reason="x"),
        lambda: el.recover_orphaned_plans(),
        lambda: el.check_restart_recovered_failure("before"),
        lambda: el.lookup_plan("before"),
    ],
)
def test_no_call_invents_a_row_for_a_plan_of_the_deleted_file(_isolated_ledger, caplog, call):
    el.begin_plan("before", request_id="r1")
    _delete(_isolated_ledger)
    with caplog.at_level(logging.WARNING, logger=el.__name__):
        call()
    assert _rows(_isolated_ledger) == []
    assert "fail-open" not in caplog.text


def test_requests_that_meet_the_deleted_file_together_each_keep_one_row(_isolated_ledger):
    el.begin_plan("before", request_id="r1")
    _delete(_isolated_ledger)
    gate = threading.Barrier(16)

    def worker(i: int) -> None:
        gate.wait(10)
        el.begin_plan(f"plan-{i:02d}", request_id=f"req-{i}")
        el.complete_plan(f"plan-{i:02d}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert _rows(_isolated_ledger) == [(f"plan-{i:02d}", "completed") for i in range(16)]


def test_a_ledger_that_exists_keeps_its_rows(_isolated_ledger, caplog):
    with caplog.at_level(logging.WARNING, logger=el.__name__):
        for i in range(5):
            el.begin_plan(f"plan-{i}")
    assert [plan for plan, _ in _rows(_isolated_ledger)] == [f"plan-{i}" for i in range(5)]
    assert not caplog.records


def test_a_file_that_is_not_a_database_is_left_alone(_isolated_ledger):
    el.begin_plan("before")
    _delete(_isolated_ledger)
    damaged = b"not a database " * 100
    _isolated_ledger.write_bytes(damaged)
    el.begin_plan("after")
    assert el.complete_plan("after") is False
    assert _isolated_ledger.read_bytes() == damaged


def test_the_proxy_records_a_request_after_the_file_is_deleted(
    _isolated_ledger, tmp_path, monkeypatch
):
    answer = {
        "id": "chatcmpl-1",
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    upstream, port, captured = _start_mock_upstream(lambda *_: (200, json.dumps(answer).encode()))
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    proxy, base_url = _start_proxy(tmp_path, monkeypatch, port)

    def send() -> list[tuple[str, str]]:
        reply = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={"Authorization": "Bearer " + "-".join(("sk", "test", "ledger"))},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=10.0,
        )
        assert reply.status_code == 200
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            rows = _rows(_isolated_ledger)
            if rows and all(status == "completed" for _, status in rows):
                break
            time.sleep(0.02)
        return rows

    try:
        [(first, status)] = send()
        assert status == "completed"
        # The handler closes its connection before the file can be deleted on Windows.
        deadline = time.monotonic() + 5
        while True:
            try:
                _delete(_isolated_ledger)
                break
            except PermissionError:
                assert time.monotonic() < deadline
                time.sleep(0.02)
        [(second, status)] = send()
        assert status == "completed" and second != first
        assert len(captured) == 2
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
