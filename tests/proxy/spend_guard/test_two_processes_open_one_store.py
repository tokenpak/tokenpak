# SPDX-License-Identifier: Apache-2.0
"""Two processes open the same store at the same moment, in a forced order.

Each test stops one connection in the middle of its first call. There, another connection
does what a second process can do.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.core import _sqlite_wal
from tokenpak.proxy import monitor
from tokenpak.proxy.tokenpak_guard import _sqlite, pending

#: The usage ledger and the guard store. A request needs both.
STORES = {
    "usage": monitor.Monitor,
    "guard": lambda path: pending.PendingStore(path).get_by_session("s"),
}
COLUMNS = "SELECT name FROM pragma_table_info('pending_requests')"


@pytest.fixture
def other(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """The other process. It never waits for a lock."""
    _sqlite.reset_for_testing()
    with closing(sqlite3.connect(tmp_path / "store.db", timeout=0, isolation_level=None)) as conn:
        yield conn
    _sqlite.reset_for_testing()


def pause(monkeypatch: pytest.MonkeyPatch, run: Callable[[Callable[[], object], str], object]):
    """From now on, *run* gets each statement of a new connection, and can do more."""
    connect = sqlite3.connect

    class Paused(sqlite3.Connection):
        def execute(self, sql, *values):
            return run(lambda: super(Paused, self).execute(sql, *values), sql)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"factory": Paused, **k}))


@pytest.mark.parametrize("before", [0, 2], ids=["new", "older"])
@pytest.mark.parametrize("added", [4, 3], ids=["same-release", "older-release"])
def test_both_processes_add_the_missing_columns(tmp_path, monkeypatch, other, before, added):
    """The second one of them refused a request: "duplicate column name"."""
    names = ["projected_input_tokens", "block_response", "held_route", "expired_question"]

    def add(first: int, last: int) -> None:
        for name in names[first:last]:
            other.execute(f"ALTER TABLE pending_requests ADD COLUMN {name}")

    if before:
        pending._ensure_schema(other)
        for name in names[before:]:
            other.execute(f"ALTER TABLE pending_requests DROP COLUMN {name}")
    waits = [True]

    def run(statement, sql):
        # The first statement after the question which columns are there.
        if waits and sql.startswith(("ALTER TABLE", "BEGIN IMMEDIATE")):
            waits.clear()
            add(before, added)
        return statement()

    pause(monkeypatch, run)
    assert pending.PendingStore(tmp_path / "store.db").get_by_session("s") is None
    assert not waits
    found = [name for (name,) in other.execute(COLUMNS)]
    assert found[-4:] == names and len(found) == len(set(found)) == 17
    other.execute("BEGIN IMMEDIATE")  # Nobody holds the lock any more.


def test_a_caller_in_a_transaction_gets_the_columns(tmp_path):
    with closing(sqlite3.connect(tmp_path / "store.db", isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        pending._ensure_schema(conn)
        assert len(conn.execute(COLUMNS).fetchall()) == 17


def test_a_complete_store_opens_while_another_process_writes(tmp_path, monkeypatch, other):
    store = pending.PendingStore(tmp_path / "store.db")
    assert store.get_by_session("s") is None
    _sqlite.reset_for_testing()
    monkeypatch.setattr(_sqlite, "BUSY_TIMEOUT_MS", 0)
    other.execute("BEGIN IMMEDIATE")
    assert store.get_by_session("s") is None


@pytest.mark.parametrize("opens", STORES.values(), ids=STORES)
def test_a_new_store_waits_for_the_other_process(tmp_path, monkeypatch, other, opens):
    """SQLite fails at once here. The proxy then refused requests: one, or all with a limit for 5 s."""
    other.execute("BEGIN IMMEDIATE")
    refused = []

    def run(statement, sql):
        try:
            return statement()
        except sqlite3.OperationalError:
            if sql == "PRAGMA journal_mode=WAL" and not refused:
                refused.append(sql)
                other.execute("COMMIT")
            raise

    pause(monkeypatch, run)
    opens(tmp_path / "store.db")
    assert refused and other.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.parametrize("opens", STORES.values(), ids=STORES)
def test_a_store_that_stays_locked_is_refused(tmp_path, monkeypatch, other, opens):
    monkeypatch.setattr(_sqlite_wal, "_WAL_WAIT_S", 0.05)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        opens(tmp_path / "store.db")
