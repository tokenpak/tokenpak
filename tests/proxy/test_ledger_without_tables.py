# SPDX-License-Identifier: Apache-2.0
"""The writer makes a ledger of each file without a request table."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.proxy import monitor


@pytest.fixture
def ledger(tmp_path: Path):
    assert monitor._stop_db_write_queue(timeout=5)
    item = monitor.Monitor(tmp_path / "monitor.db")
    yield item
    assert item.stop(timeout=5)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = monitor._DB_CONNECTION_PATH = None


def _log(item: monitor.Monitor) -> None:
    item.log("gpt-4o", 1, 1, 0.5, 1, 200, "/v1/chat/completions", session_id="s")
    assert item.flush(timeout=5)


def _rows(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT count(*) FROM requests").fetchone()[0]


@pytest.mark.parametrize("left", ["no_file", "empty_file", "other_table"])
def test_first_row_after_the_ledger_was_replaced(ledger, caplog, left: str):
    path = Path(ledger.db_path)
    path.unlink()
    if left == "empty_file":
        path.touch()
    elif left == "other_table":
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE other (id INTEGER)")
    dropped = ledger.dropped_row_count()
    with caplog.at_level(logging.WARNING):
        _log(ledger)
        _log(ledger)
    assert (_rows(path), ledger.dropped_row_count()) == (2, dropped)
    assert caplog.text.count("starts again at zero") == 1


def test_table_that_goes_while_the_writer_has_the_file_open(ledger):
    _log(ledger)
    with closing(sqlite3.connect(ledger.db_path)) as conn:
        conn.execute("DROP TABLE requests")
        conn.commit()
    _log(ledger)
    assert _rows(Path(ledger.db_path)) == 1


@pytest.mark.skipif(os.name == "nt", reason="Windows does not remove an open file")
def test_file_that_goes_while_the_writer_has_it_open(ledger):
    _log(ledger)
    os.unlink(ledger.db_path)
    _log(ledger)
    assert _rows(Path(ledger.db_path)) == 1


def test_file_that_is_not_the_open_one_is_opened_again(ledger, monkeypatch):
    _log(ledger)
    first = monitor._DB_CONNECTION
    monkeypatch.setattr(monitor, "_DB_CONNECTION_FILE", (0, 0), raising=False)
    _log(ledger)
    assert monitor._DB_CONNECTION is not first
    assert _rows(Path(ledger.db_path)) == 2


def test_an_ordinary_start_gives_no_warning(ledger, caplog):
    with caplog.at_level(logging.WARNING):
        _log(ledger)
    assert "starts again at zero" not in caplog.text
