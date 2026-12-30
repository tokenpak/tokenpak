# SPDX-License-Identifier: Apache-2.0
"""A request through the proxy deletes the finished spending records that are over 30 days old.

An unfinished record stays at any age. Only a confirmed cleanup deletes it.

Nothing sets the time of the history here, so this is what an installed proxy does.
"""

import sqlite3
import time
from contextlib import closing

import httpx
import pytest

DAY = 24 * 3600
TABLES = ("budget_reservations", "budget_guard_coverage")


@pytest.fixture
def path(tmp_path, monkeypatch):
    path = tmp_path / "home" / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(path))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    for name in ("GUARD", "SPEND_GUARD"):
        monkeypatch.delenv(f"TOKENPAK_{name}_RESERVATION_HISTORY_SECONDS", raising=False)
    return path


def ask(proxy):
    request = {"model": "claude-sonnet-4-6", "max_tokens": 16}
    request["messages"] = [{"role": "user", "content": "Synthetic question."}]
    headers = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": "session"}
    assert proxy.send("POST", "/v1/messages", request, headers).status == 200


def copy(db, table, key, changes):
    """Add a record like the first one, with these changes."""
    columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
    row = dict(zip(columns, db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchone()))
    row |= {columns[0]: key} | changes
    marks = ",".join("?" * len(columns))
    db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({marks})", list(row.values()))


def test_a_request_deletes_only_finished_records_after_30_days(recording_proxy, path):
    usage = {"input_tokens": 10, "output_tokens": 2}
    usage |= {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    body = {"type": "message", "role": "assistant", "model": "claude-sonnet-4-6"}
    body |= {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
    recording_proxy.answer = lambda request: httpx.Response(200, json=body | {"usage": usage})
    ask(recording_proxy)
    now = time.time()
    with closing(sqlite3.connect(path)) as db, db:
        for name, days in (("young", 29.9), ("old", 30.1)):
            then = now - days * DAY
            for status in ("settled", "released", "active"):
                # The age of an open record starts at its time limit.
                times = (now, then) if status != "active" else (then, None)
                changes = dict(zip(("expires_at", "settled_at"), times), created_at=0)
                copy(db, "budget_reservations", f"{name}-{status}", changes | {"status": status})
            for key, state, ended, hold in (
                ("recorded", "recorded", then, ""),
                ("unsent", "unsent", then, ""),
                ("no-usage", "awaiting_usage", then, f"{name}-settled"),
                ("no-end", "sending", None, ""),
                ("paid-no-end", "recorded", None, ""),
                ("open-hold", "awaiting_usage", then, f"{name}-active"),
            ):
                changes = {"state": state, "started_at": then, "ended_at": ended}
                changes["reservation_id"] = hold
                copy(db, "budget_guard_coverage", f"{name}-{key}", changes)
    ask(recording_proxy)
    with closing(sqlite3.connect(path)) as db:
        kept = [{key for (key, *_) in db.execute(f"SELECT * FROM {table}")} for table in TABLES]
    assert [{key for key in keys if "-" in key} for keys in kept] == [
        {"young-settled", "young-released", "young-active", "old-active"},
        {f"young-{key}" for key in ("recorded", "unsent", "no-usage")}
        | {f"{age}-{key}" for age in ("young", "old") for key in ("no-end", "paid-no-end")}
        | {"young-open-hold", "old-open-hold"},
    ]
