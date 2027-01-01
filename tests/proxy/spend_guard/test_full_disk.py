# SPDX-License-Identifier: Apache-2.0
"""A full disk while the guard asks, sends or cancels a held request.

The errors are those of SQLite itself. ``pages`` allows the database of the guard no more
pages, on each system. ``disk`` is the file layer of SQLite on Windows: each write of each
database gets the error of a full disk, also the write of a commit.
"""

from __future__ import annotations

import ctypes
import json
import random
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.proxy.test_handoff_mode import run_command
from tokenpak.proxy.tokenpak_guard import _sqlite, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import reset_schema_cache_for_testing

pytestmark = pytest.mark.needs_proxy


class _Pages:
    """The database of the guard cannot get another page, and has none that is free."""

    def __init__(self, database: Path, monkeypatch: Any) -> None:
        self.database, self.full = database, False
        real = _sqlite._open_writer

        def opened(key: str) -> sqlite3.Connection:
            conn = real(key)
            if self.full and Path(key) == self.database:
                conn.execute("PRAGMA max_page_count = 1")  # SQLite uses its present size.
            return conn

        monkeypatch.setattr(_sqlite, "_open_writer", opened)

    def fill(self) -> None:
        with closing(sqlite3.connect(self.database, isolation_level=None)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS filler (text)")
            conn.execute("PRAGMA max_page_count = 1")
            with pytest.raises(sqlite3.OperationalError, match="disk is full"):
                while True:
                    conn.execute("INSERT INTO filler VALUES (?)", ("x" * 3000,))
        self.full = True
        _sqlite.reset_for_testing()

    def free(self) -> None:
        self.full = False
        _sqlite.reset_for_testing()

    close = free


class _Disk:
    """The function that SQLite calls for each write on Windows, with a disk that can be full."""

    def __init__(self) -> None:
        library = ctypes.CDLL("sqlite3")
        call = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)
        find = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)
        write = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            use_last_error=True,
        )

        class Vfs(ctypes.Structure):
            _fields_ = [
                ("numbers", ctypes.c_int * 3),
                ("pointers", ctypes.c_void_p * 16),
                ("set", call),
                ("get", find),
            ]

        library.sqlite3_vfs_find.restype = ctypes.POINTER(Vfs)
        self.vfs = library.sqlite3_vfs_find(None)
        real = write(self.vfs.contents.get(self.vfs, b"WriteFile"))
        self.left: int | None = None  # Writes until the disk is full. None is an empty disk.
        self.refused = self.done = 0

        def limited(*args: Any) -> int:
            if self.left is not None and self.left <= 0:
                self.refused += 1
                ctypes.set_last_error(112)  # ERROR_DISK_FULL
                return 0
            if self.left is not None:
                self.left -= 1
            self.done += 1
            return real(*args)

        self.limited = write(limited)
        self._use(ctypes.cast(self.limited, ctypes.c_void_p))

    def _use(self, function: Any) -> None:
        assert self.vfs.contents.set(self.vfs, b"WriteFile", function) == 0

    def fill(self, after: int = 0) -> None:
        self.left = after

    def free(self) -> None:
        self.left = None

    def close(self) -> None:
        self._use(None)


#: Text that needs its space also after a compression: about 2,900 tokens.
TEXT = " ".join(f"{random.Random(n).getrandbits(32):08x}" for n in range(1_300))
ALLOW, CANCEL = "[TPK: allow=once] go", "[TPK: cancel]"


def error(response: Any) -> dict[str, Any]:
    assert response.status == 402, response.body
    return json.loads(response.body)["error"]


class _Guard:
    """A client of the real proxy, and what is in the database of the guard."""

    def __init__(self, server: Any, database: Path, disk: Any, reserves: bool = False) -> None:
        self.server, self.database, self.disk = server, database, disk
        self.reserves = reserves

    def ask(self, session: str, answer: str = "") -> Any:
        """The request of this session, alone or with the answer of the user to its hold."""
        messages = [
            {"role": "user", "content": "Fix the login page."},
            {"role": "assistant", "content": TEXT},
            {"role": "user", "content": self.task(session)},
        ]
        if answer:
            messages.append({"role": "assistant", "content": "The request is held."})
            messages.append({"role": "user", "content": answer})
        return self.post(session, messages)

    def post(self, session: str, messages: list[dict[str, str]]) -> Any:
        body = {"model": "claude-sonnet-4-5", "max_tokens": 32, "messages": messages}
        headers = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": session}
        return self.server.send("POST", "/v1/messages", body, headers)

    def hold(self, session: str) -> str:
        found = error(self.ask(session))
        assert found["pending_id"] and self.status(session) == ["pending"]
        return found["pending_id"]

    @staticmethod
    def task(session: str) -> str:
        return f"Rewrite the invoice of {session}."

    def sends(self, session: str) -> int:
        """How often the held request reached the provider."""
        wanted = self.task(session).encode()
        return sum(wanted in request.content for request in self.server.received)

    def expire(self) -> None:
        self.rows("UPDATE pending_requests SET expires_at = ?", time.time() - 1)

    def rows(self, statement: str, *values: Any) -> list[tuple]:
        with closing(sqlite3.connect(self.database)) as conn, conn:
            return conn.execute(statement, values).fetchall()

    def status(self, session: str) -> list[str]:
        statement = "SELECT status FROM pending_requests WHERE session_id = ? ORDER BY created_at"
        return [status for (status,) in self.rows(statement, session)]


@pytest.fixture(params=["0", "1"], ids=["plain", "reservations"])
def make(request, tmp_path, monkeypatch, recording_proxy):
    """``make("pages")`` or ``make("disk")``: a guard whose database can meet a full disk."""

    def create(kind: str) -> _Guard:
        if kind == "disk" and sys.platform != "win32":
            pytest.skip("this way to replace the write of SQLite is for Windows")
        database = tmp_path / "guard.db"
        monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", request.param)
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(database))
        monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
        monkeypatch.setenv("TOKENPAK_REROUTE_HANDOFF_DIR", str(tmp_path / "handoffs"))
        monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", 0.0)
        usage_anchor.reset_for_testing()
        reset_schema_cache_for_testing()
        request.addfinalizer(usage_anchor.reset_for_testing)
        usage = {"input_tokens": 9, "output_tokens": 1}
        recording_proxy.answer = lambda _: httpx.Response(200, json={"usage": usage})
        disk = _Disk() if kind == "disk" else _Pages(database, monkeypatch)
        request.addfinalizer(disk.close)
        guard = _Guard(recording_proxy, database, disk, request.param == "1")
        assert guard.post("first", [{"role": "user", "content": "hi"}]).status == 200
        return guard

    return create


KINDS = pytest.mark.parametrize("kind", ["pages", "disk"])


@KINDS
def test_a_request_that_cannot_be_held_is_not_sent(make, kind):
    guard = make(kind)
    guard.disk.fill()
    for _ in range(2):
        found = error(guard.ask("one"))
        assert found["pending_id"] is None and not found.get("approval_prompt")
        assert "blocked" in found["message"] and "before provider send" in found["message"]
    guard.disk.free()
    assert (guard.sends("one"), guard.status("one")) == (0, [])
    guard.hold("one")
    assert guard.ask("one", "yes").status == 200
    assert (guard.sends("one"), guard.status("one")) == (1, ["consumed"])


@KINDS
@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize("words", ["yes", ALLOW, "no", CANCEL])
def test_an_answer_on_a_full_disk_changes_nothing(make, kind, words, late):
    """The answer is refused, and the same answer counts when there is space again."""
    guard = make(kind)
    guard.hold("one")
    if late:
        guard.expire()
    guard.disk.fill()
    for _ in range(2):
        found = error(guard.ask("one", words))
        assert found["reason"] == "spend_guard_state_unavailable"
        assert guard.sends("one") == 0
    guard.disk.free()
    assert guard.status("one") == ["pending"]
    sent = words in ("yes", ALLOW)
    assert guard.ask("one", words).status == 200
    assert (guard.sends("one"), guard.status("one")) == (
        sent,
        ["consumed" if sent else "discarded"],
    )
    guard.ask("one", words)
    assert guard.sends("one") == sent


#: From one write to the next of these tests. With 1, the disk is full before each write.
STEP = 3


def _each_write(guard: _Guard) -> Iterator[str]:
    """A session for each write that can be the first on a full disk, until one has them all."""
    for number in range(0, 1000, STEP):
        yield f"session-{number}"
        if not guard.disk.refused:
            assert number > 5 * STEP
            return
        guard.disk.refused = 0
    raise AssertionError("the answer has no end")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("words", ["", "yes", ALLOW, "no", CANCEL, "late yes"])
def test_a_disk_that_becomes_full_during_an_answer(make, words):
    """Whatever write is the first without space: all of the answer counts, or nothing of it."""
    guard = make("disk")
    ends = Counter()
    sends = words not in ("", "no", CANCEL)
    for session in _each_write(guard):
        if words:
            guard.hold(session)
        if words.startswith("late"):
            guard.expire()
        reply = words.removeprefix("late ")
        guard.disk.fill(after=int(session.partition("-")[2]))
        response = guard.ask(session, reply)
        guard.disk.free()
        status = guard.status(session)
        ends[response.status, *status] += 1
        if not words:  # The question itself. A hold that is not stored is not offered.
            assert bool(error(response)["pending_id"]) == (status == ["pending"])
            assert guard.sends(session) == 0
            guard.ask(session, "yes")
            assert guard.sends(session) == (status == ["pending"])
            continue
        done = ["consumed" if sends else "discarded"]
        sent = sends and response.status == 200
        if guard.reserves and sends and status == done and not sent:
            # The answer counts, and then its reservation has no space. Nothing is sent.
            assert response.status == 502 or error(response)["approval_used"]
            later = 0
        else:
            assert (response.status, status) in [(402, ["pending"]), (200, done)]
            later = sends
        assert guard.sends(session) == sent
        for _ in range(2):  # The client tries again, and there is space.
            guard.ask(session, reply)
            assert (guard.sends(session), guard.status(session)[:1]) == (later, done)
    if not words:
        assert ends[402,] and ends[402, "pending"], ends
        return
    assert ends[402, "pending"] and ends[200, "consumed" if sends else "discarded"], ends


@pytest.mark.timeout(300)
def test_a_disk_that_becomes_full_during_a_transfer(make, capsys):
    guard = make("disk")
    ends = Counter()
    for session in _each_write(guard):
        there = f"tokenpak reroute transfer --hold-id {guard.hold(session)}"
        shown = run_command(f"{there} --destination new-{session}", capsys).out
        (confirm,) = [line for line in shown.splitlines() if line.endswith("--confirm")]
        guard.disk.fill(after=int(session.partition("-")[2]))
        done = run_command(confirm.strip(), capsys)
        guard.disk.free()
        (status,) = guard.status(session)
        ends[status] += 1
        assert (done.code, status) in [(1, "pending"), (0, "transferred")]
        found = run_command(f"{there} --retrieve", capsys)
        assert (guard.task(session) in found.out) == (status == "transferred")
        guard.ask(session, "yes")
        assert guard.sends(session) == (status == "pending")
    assert len(ends) == 2, ends
