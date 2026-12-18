# SPDX-License-Identifier: Apache-2.0
"""Spend Guard store contention (TPK-008) and one-shot approvals (TPK-015).

TPK-008: every request opened fresh connections to ``spend_guard.db``, ran
schema DDL, and committed with ``synchronous=FULL``. Concurrent requests
queued on one another's locks until they reached ``database is locked``.

TPK-015: a byte-identical retry of a blocked "continue" turn was read as a
positive reply to its own hold and approved itself, and a one-request
``[TIP: allow=once]`` directive kept authorizing every later request of an
OpenAI Chat or Responses tool loop, because the loop resends the same user
turn.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time

import pytest

from tokenpak.proxy import spend_guard
from tokenpak.proxy.spend_guard import _sqlite, audit, orchestrator, usage_anchor
from tokenpak.proxy.spend_guard.approvals import ContextApprovals
from tokenpak.proxy.spend_guard.pending import PendingStore
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig

MODEL = "claude-opus-4-7"
HEADERS = {"X-TokenPak-Agent": "fixture"}
BIG = "x" * 3680  # over the soft block of the 1000-token test window
_DDL = re.compile(r"^\s*(CREATE|ALTER|DROP)\b|PRAGMA\s+journal_mode", re.IGNORECASE)


def wire(value) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    usage_anchor.reset_for_testing()
    _sqlite.reset_for_testing()
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda model: 1000
    )
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", 0.0)
    config = SpendGuardConfig()
    config.enabled = True
    config.audit_db_path = str(tmp_path / "spend_guard.db")
    config.rolling_caps_enabled = False
    yield config
    audit.flush_audit_queue()
    usage_anchor.reset_for_testing()
    _sqlite.reset_for_testing()


def run(value, cfg, *, headers=HEADERS, session="session", model=MODEL):
    return orchestrator.evaluate(wire(value), model, session, headers, config=cfg)


def expire(cfg) -> None:
    with sqlite3.connect(cfg.audit_db_path) as db:
        db.execute("UPDATE pending_requests SET expires_at=0, status='expired'")
    db.close()


def age_holds(cfg, seconds: float) -> None:
    """Move every hold's creation back, past the 30 s anti-loop window."""
    with sqlite3.connect(cfg.audit_db_path) as db:
        db.execute("UPDATE pending_requests SET created_at = created_at - ?", (seconds,))
    db.close()


# ---------------------------------------------------------------------------
# TPK-008: concurrency, per-request DDL and lock warnings
# ---------------------------------------------------------------------------


def _trace_all_connections(monkeypatch) -> list[str]:
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return statements


def test_eight_concurrent_requests_run_no_ddl_and_never_lock(tmp_path, monkeypatch, caplog):
    statements = _trace_all_connections(monkeypatch)
    _sqlite.reset_for_testing()
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", 0.0)
    cfg = SpendGuardConfig()
    cfg.enabled = True
    cfg.audit_db_path = str(tmp_path / "spend_guard.db")
    body = wire({"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]})

    # Warm-up: the first request creates the schema.
    assert spend_guard.evaluate(body, MODEL, "warm", {}, config=cfg).kind == "forward"
    assert any(_DDL.search(s) for s in statements)
    statements.clear()

    threads_n, per_thread = 8, 25
    latencies: list[float] = []
    kinds: list[str] = []
    barrier = threading.Barrier(threads_n)
    lock = threading.Lock()

    def worker(i: int) -> None:
        barrier.wait()
        for j in range(per_thread):
            start = time.perf_counter()
            outcome = spend_guard.evaluate(body, MODEL, f"session-{i}", {}, config=cfg)
            elapsed = time.perf_counter() - start
            with lock:
                latencies.append(elapsed)
                kinds.append(outcome.kind)

    with caplog.at_level(logging.DEBUG):
        workers = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(8)]
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in workers)

    assert kinds == ["forward"] * (threads_n * per_thread)
    ddl = [s for s in statements if _DDL.search(s)]
    assert ddl == []
    # No pending holds exist, so the expiry sweep never takes the writer.
    assert not [s for s in statements if s.lstrip().upper().startswith("UPDATE PENDING")]
    assert "database is locked" not in caplog.text
    assert "fail_closed_state_busy" not in caplog.text
    latencies.sort()
    p99 = latencies[int(len(latencies) * 0.99) - 1]
    # The 10 ms target is measured by the probe in the pull request; CI
    # runners are slower and shared, so the test keeps a loose bound that
    # still fails on the old per-request DDL + FULL-sync path under load.
    assert p99 < 0.25, f"p99 {p99 * 1000:.1f} ms"


def test_shared_writer_reopens_after_the_database_file_is_replaced(cfg):
    store = PendingStore(cfg.audit_db_path)
    assert store.get_by_session("s") is None
    import os

    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(cfg.audit_db_path + suffix)
        except FileNotFoundError:
            pass
    # The writer and this thread's reader see the new inode and rebuild the
    # schema instead of writing into the deleted file.
    assert (
        run(
            {"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": BIG}]}, cfg
        ).kind
        == "block"
    )
    with sqlite3.connect(cfg.audit_db_path) as db:
        assert db.execute("SELECT count(*) FROM pending_requests").fetchone()[0] == 1
    db.close()


def test_writer_lock_timeout_is_a_transient_lock_error(cfg, monkeypatch):
    handle = _sqlite._handle(_sqlite._key(cfg.audit_db_path))
    monkeypatch.setattr(_sqlite, "_WRITER_WAIT_SEC", 0.05)
    assert handle.lock.acquire()
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked") as info:
            with _sqlite.writer(cfg.audit_db_path):
                pass
        assert _sqlite._is_transient(info.value)
    finally:
        handle.lock.release()


def test_writer_rolls_back_a_failed_block_and_commits_on_return(cfg):
    def schema(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS t (v INTEGER)")

    with pytest.raises(RuntimeError):
        with _sqlite.writer(cfg.audit_db_path, (schema,)) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")

    def insert_and_return():
        with _sqlite.writer(cfg.audit_db_path, (schema,)) as conn:
            conn.execute("INSERT INTO t VALUES (2)")
            return True

    assert insert_and_return() is True
    rows = _sqlite.query(cfg.audit_db_path, "SELECT v FROM t", (), (schema,))
    assert [r["v"] for r in rows] == [2]


def test_lock_exhaustion_is_a_503_with_retry_after(cfg, monkeypatch):
    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(orchestrator, "evaluate", locked)
    monkeypatch.setattr(spend_guard.time, "sleep", lambda _s: None)
    outcome = spend_guard.evaluate(b"{}", MODEL, "s", {}, config=cfg)
    assert outcome.kind == "block"
    assert outcome.body is None
    assert outcome.http_status == 503
    assert outcome.retry_after_seconds == 5
    assert json.loads(outcome.response_body)["error"]["retry_after_seconds"] == 5


def test_warn_audit_is_written_after_the_decision(cfg, monkeypatch):
    cfg.warn_tokens = 1
    cfg.warn_tokens_explicit = True
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda model: None
    )
    cfg.audit_min_cost_usd = 0.0
    out = run(
        {"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}, cfg
    )
    assert out.kind == "forward"
    rows = audit.query_recent(cfg.audit_db_path, limit=10)
    assert any(r["event_type"] == "warn" for r in rows)


def test_full_audit_queue_falls_back_to_a_synchronous_write(cfg, monkeypatch):
    import queue

    full = queue.Queue(maxsize=1)
    full.put_nowait(None)
    monkeypatch.setattr(audit, "_QUEUE", full)
    monkeypatch.setattr(audit, "_ensure_worker", lambda: None)
    audit.write_audit_async(
        cfg.audit_db_path, event_type="warn", session_id="s", decision_str="warn", reason="r"
    )
    full.get_nowait()
    full.task_done()
    rows = audit.query_recent(cfg.audit_db_path, limit=10)
    assert [r["event_type"] for r in rows] == ["warn"]


# ---------------------------------------------------------------------------
# TPK-015: a held "continue" never approves itself
# ---------------------------------------------------------------------------


def _continue_turn() -> dict:
    return {
        "model": MODEL,
        "max_tokens": 1,
        "messages": [
            {"role": "user", "content": BIG},
            {"role": "assistant", "content": "partial answer"},
            {"role": "user", "content": "continue"},
        ],
    }


def test_identical_retry_of_a_blocked_continue_stays_blocked(cfg):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block" and held.http_status == 402

    # Inside the 30 s anti-loop window.
    retry = run(_continue_turn(), cfg)
    assert retry.kind == "block" and retry.http_status == 402
    assert retry.pending_id == held.pending_id

    # After the anti-loop window, while the hold is live.
    age_holds(cfg, 60)
    retry = run(_continue_turn(), cfg)
    assert retry.kind == "block" and retry.http_status == 402
    assert PendingStore(cfg.audit_db_path).get_by_id(held.pending_id).status == "pending"

    # After the hold expires the copy is a new request: blocked again.
    expire(cfg)
    retry = run(_continue_turn(), cfg)
    assert retry.kind == "block" and retry.http_status == 402
    assert retry.pending_id != held.pending_id


def test_a_separate_yes_still_approves_the_held_continue(cfg):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    approval = _continue_turn()
    approval["messages"] += [
        {"role": "assistant", "content": "approval required"},
        {"role": "user", "content": "yes"},
    ]
    replay = run(approval, cfg)
    assert replay.kind == "replay"
    assert replay.body == wire(_continue_turn())


def test_tip_added_to_the_held_turn_approves_it(cfg):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    with_tip = _continue_turn()
    with_tip["messages"][-1]["content"] = "[TIP: allow=once] continue"
    assert run(with_tip, cfg).kind == "replay"


# ---------------------------------------------------------------------------
# TPK-015: [TIP: allow=once] authorizes one request of its user turn
# ---------------------------------------------------------------------------


def _chat_loop(turns: int, tip: str = "[TIP: allow=once] ") -> dict:
    messages = [{"role": "user", "content": f"{tip}{BIG}"}]
    for i in range(turns - 1):
        messages += [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "ok"},
        ]
    return {"model": MODEL, "max_tokens": 1, "messages": messages}


def _responses_loop(turns: int, tip: str = "[TIP: allow=once] ") -> dict:
    items: list = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": f"{tip}{BIG}"}],
        }
    ]
    for i in range(turns - 1):
        items += [
            {"type": "function_call", "call_id": f"c{i}", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": f"c{i}", "output": "ok"},
        ]
    return {"model": MODEL, "input": items}


def _anthropic_loop(turns: int, tip: str = "[TIP: allow=once] ") -> dict:
    messages: list = [{"role": "user", "content": f"{tip}{BIG}"}]
    for i in range(turns - 1):
        messages += [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{i}", "name": "read", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}],
            },
        ]
    return {"model": MODEL, "max_tokens": 1, "messages": messages}


@pytest.mark.parametrize("loop", [_chat_loop, _responses_loop, _anthropic_loop])
@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] "])
def test_one_request_tip_allows_turn_one_and_blocks_turn_two(cfg, loop, tip):
    first = run(loop(1, tip), cfg)
    assert first.kind in ("forward", "forward_modified")

    second = run(loop(2, tip), cfg)
    assert second.kind == "block" and second.http_status == 402

    third = run(loop(3, tip), cfg)
    assert third.kind in ("block",) and third.http_status == 402


@pytest.mark.parametrize("loop", [_chat_loop, _responses_loop])
def test_a_new_user_turn_with_its_own_tip_is_allowed(cfg, loop):
    assert run(loop(1), cfg).kind in ("forward", "forward_modified")
    assert run(loop(2), cfg).kind == "block"
    fresh = loop(2)
    if "messages" in fresh:
        fresh["messages"].append({"role": "user", "content": "[TIP: allow=once] go on"})
    else:
        fresh["input"].append(
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "[TIP: allow=once] go on"}],
            }
        )
    out = run(fresh, cfg)
    assert out.kind in ("forward", "forward_modified", "replay")


def test_persistent_tip_grants_are_not_consumed(cfg):
    assert run(_chat_loop(1, "[TIP: allow=15m] "), cfg).kind in ("forward", "forward_modified")
    assert run(_chat_loop(2, "[TIP: allow=15m] "), cfg).kind in ("forward", "forward_modified")


def test_tip_once_is_consumed_per_scope(cfg):
    assert run(_chat_loop(1), cfg).kind in ("forward", "forward_modified")
    # Another session's identical turn has its own approval.
    other = run(_chat_loop(1), cfg, session="other-session")
    assert other.kind in ("forward", "forward_modified")


def test_tip_once_lost_race_is_evaluated_without_the_directive(cfg, monkeypatch):
    assert run(_chat_loop(1), cfg).kind in ("forward", "forward_modified")
    # Simulate a concurrent request that read the turn as unused, then lost
    # the claim to the request above.
    monkeypatch.setattr(ContextApprovals, "reply_used", lambda self, key, h: False)
    out = run(_chat_loop(1), cfg)
    assert out.kind == "block" and out.http_status == 402


def test_tip_once_lost_race_ignores_a_second_stacked_directive(cfg, monkeypatch):
    stacked = "[TIP: allow=once] [TIP: allow=once] "
    assert run(_chat_loop(1, stacked), cfg).kind in ("forward", "forward_modified")
    monkeypatch.setattr(ContextApprovals, "reply_used", lambda self, key, h: False)
    # The re-evaluation after a lost claim must not read the second prefix
    # as a fresh directive for a different turn fingerprint.
    out = run(_chat_loop(1, stacked), cfg)
    assert out.kind == "block" and out.http_status == 402


def _small_chat_loop(turns: int, tip: str) -> dict:
    body = _chat_loop(turns, tip)
    body["messages"][0]["content"] = f"{tip}hi"
    return body


@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] ", "[TIP: max=$5] "])
def test_forwarded_request_marks_a_spent_one_request_tip(cfg, tip):
    first = run(_small_chat_loop(1, tip), cfg)
    assert first.kind in ("forward", "forward_modified") and first.tip_spent is False
    for turns in (2, 3):
        later = run(_small_chat_loop(turns, tip), cfg)
        assert later.kind in ("forward", "forward_modified") and later.tip_spent is True


@pytest.mark.parametrize("tip", ["", "[TIP: allow=15m] ", "[TIP: allow=session] "])
def test_requests_without_a_one_request_tip_are_never_marked_spent(cfg, tip):
    for turns in (1, 2):
        assert run(_small_chat_loop(turns, tip), cfg).tip_spent is False


def test_lost_race_forward_is_marked_spent(cfg, monkeypatch):
    assert run(_small_chat_loop(1, "[TIP: allow=once] "), cfg).tip_spent is False
    monkeypatch.setattr(ContextApprovals, "reply_used", lambda self, key, h: False)
    out = run(_small_chat_loop(1, "[TIP: allow=once] "), cfg)
    assert out.kind in ("forward", "forward_modified") and out.tip_spent is True


def test_tip_once_on_a_small_request_is_still_single_use(cfg):
    small = {
        "model": MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "[TIP: allow=once] hi"}],
    }
    assert run(small, cfg).kind in ("forward", "forward_modified")
    assert run(small, cfg).kind in ("forward", "forward_modified")  # under every cap anyway


# ---------------------------------------------------------------------------
# TPK-015: a directive that does nothing cannot make a retry approve itself
# ---------------------------------------------------------------------------

_NO_OP_TIPS = ["[TIP: reroute=skip] ", "[TIP: reason=x] ", "[TIP: frobnicate=1] "]


def _continue_with(prefix: str) -> dict:
    body = _continue_turn()
    body["messages"][-1]["content"] = f"{prefix}continue"
    return body


@pytest.mark.parametrize("tip", _NO_OP_TIPS)
def test_no_op_tip_on_a_retry_of_a_blocked_continue_stays_blocked(cfg, tip):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block" and held.http_status == 402

    # Inside the anti-loop window.
    retry = run(_continue_with(tip), cfg)
    assert retry.kind == "block" and retry.http_status == 402
    assert retry.pending_id == held.pending_id
    # After it, while the hold is live (the same-turn guard).
    age_holds(cfg, 60)
    retry = run(_continue_with(tip), cfg)
    assert retry.kind == "block" and retry.http_status == 402
    assert PendingStore(cfg.audit_db_path).get_by_id(held.pending_id).status == "pending"


@pytest.mark.parametrize("tip", _NO_OP_TIPS)
def test_no_op_tip_on_a_blocked_continue_is_held_like_no_tip(cfg, tip):
    held = run(_continue_with(tip), cfg)
    assert held.kind == "block" and held.http_status == 402
    for prefix in ("", tip):
        retry = run(_continue_with(prefix), cfg)
        assert retry.kind == "block" and retry.http_status == 402
        assert retry.pending_id == held.pending_id


@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] "])
def test_acting_tip_on_the_held_turn_still_approves_it(cfg, tip):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    age_holds(cfg, 60)
    assert run(_continue_with(tip), cfg).kind == "replay"


@pytest.mark.parametrize("tip", _NO_OP_TIPS)
def test_separate_yes_with_a_no_op_tip_still_approves(cfg, tip):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    approval = _continue_turn()
    approval["messages"] += [
        {"role": "assistant", "content": "approval required"},
        {"role": "user", "content": f"{tip}yes"},
    ]
    assert run(approval, cfg).kind == "replay"


# ---------------------------------------------------------------------------
# TPK-015: a transient lock never burns a one-request approval
# ---------------------------------------------------------------------------


def _fail_once_on(monkeypatch, statement_prefix: str) -> list[str]:
    """Make the first matching write raise ``database is locked``."""
    from contextlib import contextmanager

    real_writer = _sqlite.writer
    fired: list[str] = []

    class _Conn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if not fired and sql.lstrip().startswith(statement_prefix):
                fired.append(sql)
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def flaky_writer(path, schemas=()):
        with real_writer(path, schemas) as conn:
            yield _Conn(conn)

    monkeypatch.setattr(_sqlite, "writer", flaky_writer)
    monkeypatch.setattr(spend_guard.time, "sleep", lambda _s: None)
    return fired


def _tip_reply(tip: str = "[TIP: allow=once] ") -> dict:
    body = _continue_turn()
    body["messages"] += [
        {"role": "assistant", "content": "approval required"},
        {"role": "user", "content": f"{tip}yes"},
    ]
    return body


@pytest.mark.parametrize("tip", ["[TIP: allow=once] ", "[TIP: bypass=on] "])
def test_lock_while_consuming_the_hold_keeps_the_tip_approval(cfg, monkeypatch, tip):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    fired = _fail_once_on(monkeypatch, "UPDATE pending_requests SET status='consumed'")
    # The fail-closed wrapper retries the transient lock; the retry must
    # still find both the hold and the unused approval.
    out = spend_guard.evaluate(wire(_tip_reply(tip)), MODEL, "session", HEADERS, config=cfg)
    assert fired, "the fault was not injected"
    assert out.kind == "replay"
    assert out.body == wire(_continue_turn())
    assert PendingStore(cfg.audit_db_path).get_by_id(held.pending_id).status == "consumed"
    # Used once: the same reply cannot replay anything again.
    assert run(_tip_reply(tip), cfg).kind != "replay"


def test_lock_while_claiming_a_plain_forward_keeps_the_tip_approval(cfg, monkeypatch):
    fired = _fail_once_on(monkeypatch, "INSERT OR IGNORE INTO expired_approval_uses")
    out = spend_guard.evaluate(wire(_chat_loop(1)), MODEL, "session", HEADERS, config=cfg)
    assert fired
    assert out.kind in ("forward", "forward_modified")
    assert run(_chat_loop(2), cfg).kind == "block"


def test_reply_used_by_another_request_rolls_back_the_hold(cfg, monkeypatch):
    held = run(_continue_turn(), cfg)
    assert held.kind == "block"
    reply = _tip_reply()
    approvals = ContextApprovals(cfg.audit_db_path)
    from tokenpak.proxy.spend_guard.approvals import scope_key
    from tokenpak.proxy.spend_guard.intent import approval_fingerprint
    from tokenpak.proxy.spend_guard.tip_header import parse_and_strip_tip_header

    _tip, stripped = parse_and_strip_tip_header(wire(reply))
    turn = approval_fingerprint(stripped)
    key = scope_key("session", MODEL, HEADERS)
    # Another request claimed this turn between this one's first check and
    # its write: the first check reads the turn as unused.
    real_reply_used = ContextApprovals.reply_used
    calls: list[str] = []

    def stale_first_read(self, k, h):
        calls.append(h)
        return False if len(calls) == 1 else real_reply_used(self, k, h)

    monkeypatch.setattr(ContextApprovals, "reply_used", stale_first_read)
    assert approvals.claim_reply(key, turn)
    out = run(reply, cfg)
    assert out.kind == "block" and out.http_status == 402
    # The hold was not consumed by the losing request.
    assert PendingStore(cfg.audit_db_path).get_by_id(held.pending_id).status == "pending"
