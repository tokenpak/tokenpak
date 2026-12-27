# SPDX-License-Identifier: Apache-2.0
"""An old prompt can be removed only after the spending of its session is settled.

The prompts are those that TokenPak 1.38.0 kept (see the fixture). New requests go
through a real loopback proxy, and ``tokenpak cleanup`` offers and removes the records.
"""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tokenpak.cli.commands import cleanup
from tokenpak.proxy import monitor
from tokenpak.proxy.tokenpak_guard import _historical
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

HISTORY = Path(__file__).resolve().parents[2] / "fixtures/guard_history_v1380.sql"
LONGEST = 12  # Seconds that the steps of one test share. The limit of a test is 30.
UNSETTLED = {"incomplete", "multiple_attempts", "lost_notification", "unfinished"}
ALL = {"settled", "other"} | UNSETTLED


@pytest.fixture
def history(tmp_path, monkeypatch):
    """The path of a home's Guard database, with the records of 1.38.0."""
    home = tmp_path / "home"
    home.mkdir()
    path = home / "spend_guard.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(HISTORY.read_text(encoding="utf-8"))
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(path))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    yield path
    reset_schema_cache_for_testing()


def rows(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def ids(path):
    return dict(rows(path, "SELECT session_id, pending_id FROM pending_requests"))


def with_prompt(path):
    sql = "SELECT session_id FROM pending_requests WHERE length(raw_request_blob) > 0"
    return {session for (session,) in rows(path, sql)}


def spending(path):
    return [
        rows(path, f"SELECT * FROM {table} ORDER BY rowid")
        for table in ("budget_reservations", "budget_guard_coverage")
    ]


def last_request(path):
    """The reservation and coverage of the newest request, and whether it ended."""
    (row,) = rows(
        path,
        "SELECT r.status, c.state, c.attempts, c.ended_at IS NOT NULL FROM budget_reservations r "
        "JOIN budget_guard_coverage c USING (reservation_id, ledger_key) "
        "ORDER BY r.rowid DESC LIMIT 1",
    )
    return row


def run_cleanup(capsys, **options):
    capsys.readouterr()
    code = cleanup.run_cleanup(yes=True, older_than=None, output_json=True, **options)
    out = capsys.readouterr().out
    return code, json.loads(out)["targets"] if out else []


def offered(path, capsys):
    code, targets = run_cleanup(capsys, apply=False)
    assert code == 0
    found = {t["record_id"] for t in targets if t["kind"] == "guard_history" and "record_id" in t}
    return {session for session, key in ids(path).items() if key in found}


def check_disposal(path, capsys, sessions):
    """After a restart, cleanup offers *sessions*, removes only them and keeps the spending."""
    reset_schema_cache_for_testing()
    keys, before, prompts = ids(path), spending(path), with_prompt(path)
    assert prompts == ALL
    assert offered(path, capsys) == sessions
    for session in prompts - sessions:
        assert run_cleanup(capsys, apply=True, guard_records=[keys[session]])[0] == 2
    assert with_prompt(path) == prompts
    selected = [keys[session] for session in sorted(sessions)]
    assert run_cleanup(capsys, apply=True, guard_records=selected)[0] == 0
    reset_schema_cache_for_testing()
    assert with_prompt(path) == prompts - sessions
    assert spending(path) == before
    assert not any(PendingStore(str(path)).consume(key) for key in keys.values())


def test_records_of_the_previous_version_wait_for_their_settlement(history, capsys):
    check_disposal(history, capsys, {"settled", "other"})


@pytest.mark.parametrize(
    "case",
    ["finish_first", "commit_first", "incomplete", "multiple_attempts", "lost_notification"],
)
def test_a_new_request_protects_the_old_prompt_until_it_is_settled(
    history, recording_proxy, monkeypatch, capsys, tmp_path, case
):
    proxy = recording_proxy
    monkeypatch.setenv("TOKENPAK_HOME", str(history.parent))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    stale = _historical.preview(history)
    reached, go_on = threading.Event(), threading.Event()
    deadline = time.monotonic() + LONGEST

    def left():
        return max(0.0, deadline - time.monotonic())

    def answer(request):
        if case == "multiple_attempts" and len(proxy.received) == 1:
            raise httpx.ConnectError("refused", request=request)
        usage = {"input_tokens": 10, "output_tokens": 2}
        usage |= {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        body = {"type": "message", "role": "assistant", "model": "claude-sonnet-4-6"}
        body |= {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
        return httpx.Response(200, json=body if case == "incomplete" else body | {"usage": usage})

    def pause(before, original):
        def paused(*args):
            if before(*args):
                reached.set()
                assert go_on.wait(left())
            return original(*args)

        return paused

    if case == "finish_first":  # The ledger row comes after the end of the request.
        monkeypatch.setattr(monitor, "_write_row", pause(lambda *_: True, monitor._write_row))
    elif case == "commit_first":  # The ledger row comes before the end of the request.
        sent = pause(
            lambda self: self.attempts and proxy.monitor.flush(timeout=left()),
            RequestAccounting.finish,
        )
        monkeypatch.setattr(RequestAccounting, "finish", sent)
    elif case == "lost_notification":
        monkeypatch.setattr(monitor, "_notify_durable_guard_commit", lambda *_: None)

    proxy.answer = answer
    request = {"model": "claude-sonnet-4-6", "max_tokens": 16}
    request["messages"] = [{"role": "user", "content": "Synthetic question."}]
    headers = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": "settled"}
    client = ThreadPoolExecutor(max_workers=1)  # The answer can end only after the pause.
    try:
        response = client.submit(proxy.send, "POST", "/v1/messages", request, headers)
        if case in ("finish_first", "commit_first"):
            open_state = {
                "finish_first": ("active", "awaiting_usage", 1, 1),
                "commit_first": ("settled", "recorded", 1, 0),
            }[case]
            assert reached.wait(left())
            while last_request(history) != open_state and left():
                time.sleep(0.02)
            assert last_request(history) == open_state
            assert with_prompt(history) == ALL
            assert offered(history, capsys) == {"other"}
            with pytest.raises(ValueError, match="Preview"):
                _historical.dispose(history, stale, confirmed=True)
            assert with_prompt(history) == ALL
        go_on.set()
        assert response.result(timeout=left()).status == 200
    finally:
        go_on.set()
        client.shutdown()
        proxy.stop()
        assert monitor._stop_db_write_queue(timeout=3)

    settled = case in ("finish_first", "commit_first")
    assert last_request(history) == {
        "incomplete": ("settled", "awaiting_usage", 1, 1),
        "multiple_attempts": ("settled", "awaiting_usage", 2, 1),
        "lost_notification": ("active", "awaiting_usage", 1, 1),
    }.get(case, ("settled", "recorded", 1, 1))
    if case == "lost_notification":  # The ledger has the row, and only the Guard does not know.
        ledger = "SELECT guard_reservation_id, guard_ledger_key, input_tokens, output_tokens "
        newest = "SELECT reservation_id, ledger_key FROM budget_reservations ORDER BY rowid DESC"
        (reservation,) = rows(history, newest + " LIMIT 1")
        assert rows(tmp_path / "monitor.db", ledger + "FROM requests") == [(*reservation, 10, 2)]
    assert with_prompt(history) == ALL
    if not settled:
        with pytest.raises(ValueError, match="Preview"):
            _historical.dispose(history, stale, confirmed=True)
        assert with_prompt(history) == ALL
    check_disposal(history, capsys, {"settled", "other"} if settled else {"other"})
