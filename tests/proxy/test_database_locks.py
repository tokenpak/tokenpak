# SPDX-License-Identifier: Apache-2.0
"""Nothing in the proxy makes SQLite lose its locks on a database that is in use.

On POSIX, closing a plain descriptor of a database drops all locks of the process. The next
other program that closes the database then deletes its ``-wal`` file, and the rows that the
proxy writes after that are in a deleted file. Windows ties a lock to its handle, so the
same tests hold there without a special case.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from tests.proxy._proxy_subprocess import ProxyProc
from tokenpak import _paths
from tokenpak.companion.mcp.tools import _read_estimate_file
from tokenpak.core.runtime import _cleanup_plan
from tokenpak.proxy.tokenpak_guard import _historical, reservation
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.security import retention_policy

posix = pytest.mark.skipif(os.name == "nt", reason="locks belong to the handle on Windows")

_OUTSIDE = (
    "import sqlite3, sys\n"
    "c = sqlite3.connect(sys.argv[1])\n"
    "print(c.execute(sys.argv[2]).fetchone()[0])\n"
    "c.close()\n"
)


def outside(path: Path, sql: str) -> str:
    """Another program opens the database, reads it and closes it."""
    command = [sys.executable, "-c", _OUTSIDE, str(path), sql]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
    return done.stdout.strip()


def ledger(path: Path) -> sqlite3.Connection:
    """The connection of a proxy: it stays open, and its last rows are only in the -wal."""
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE IF NOT EXISTS requests(timestamp TEXT)")
    db.execute("INSERT INTO requests VALUES ('first')")
    return db


def still_locked(path: Path, db: sqlite3.Connection) -> None:
    """The rows that *db* writes after another program looked are in the real files."""
    count = "SELECT count(*) FROM requests"
    before = int(outside(path, count))
    db.execute("INSERT INTO requests VALUES ('later')")
    assert int(outside(path, count)) == before + 1
    assert Path(f"{path}-wal").exists()


READS = {
    "probe": _paths._probe_monitor_candidate,
    "probe for a policy": lambda path: _paths._probe_monitor_candidate(path, immutable=True),
    "header": _paths._is_rollback_mode_header,
    "estimate": lambda path: _read_estimate_file(str(path)),
}


@pytest.mark.parametrize("empty_wal", [False, True], ids=["rows in the wal", "empty wal"])
@pytest.mark.parametrize("read", READS.values(), ids=READS)
def test_a_look_at_the_ledger_keeps_its_locks(tmp_path, read, empty_wal):
    path = tmp_path / "monitor.db"
    with closing(ledger(path)) as db:
        if empty_wal:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        read(path)
        still_locked(path, db)


@posix
def test_no_estimate_when_the_open_files_are_unknown(tmp_path, monkeypatch):
    path, listdir = tmp_path / "monitor.db", os.listdir

    def no_listing(folder="."):
        if folder in ("/proc/self/fd", "/dev/fd"):
            raise FileNotFoundError(2, "No such file or directory", folder)
        return listdir(folder)

    with closing(ledger(path)) as db:
        monkeypatch.setattr(os, "listdir", no_listing)
        answer = _read_estimate_file(str(path))
        monkeypatch.undo()
        assert answer == {"error": "file_read_failed", "detail": "OSError"}
        still_locked(path, db)


@posix
def test_an_unknown_descriptor_is_not_passed_over(monkeypatch):
    def fail(number):
        def fstat(_fd):
            raise OSError(number, os.strerror(number))

        return fstat

    answers = []
    for number in (errno.EBADF, errno.EIO):  # The first was closed after the listing.
        with monkeypatch.context() as patch:
            patch.setattr(os, "fstat", fail(number))
            try:
                answers.append(_paths._open_here())
            except OSError as error:
                answers.append(error.errno)
    assert answers == [set(), errno.EIO]


def interrupted_checkpoint(path: Path, fill, size: int) -> None:
    """The files after a crash in a checkpoint: page 1 is new, and later pages are missing."""
    source = path.with_name("source.db")
    with closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        fill(db)
        shutil.copyfile(f"{source}-wal", f"{path}-wal")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(source, path)
    assert path.stat().st_size > size
    os.truncate(path, size)


def _many_rows(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE requests(timestamp TEXT)")
    db.executemany("INSERT INTO requests VALUES (?)", [("x" * 3000,)] * 40)


@pytest.mark.parametrize("size", [4096, 8192, 10000])
def test_a_checkpoint_that_did_not_end(tmp_path, size):
    path = tmp_path / "monitor.db"
    interrupted_checkpoint(path, _many_rows, size)
    before = {name: (tmp_path / name).read_bytes() for name in ("monitor.db", "monitor.db-wal")}
    assert _paths._probe_monitor_candidate(path, immutable=True) == "valid"
    assert _cleanup_plan._has_requests(path)
    with _paths._open_monitor_readonly(path, immutable=True) as look:
        assert look.execute("SELECT count(*) FROM requests").fetchone() == (40,)
    after = {entry.name: entry.read_bytes() for entry in tmp_path.glob("monitor.db*")}
    assert after == before


def test_a_guard_preview_after_a_checkpoint_that_did_not_end(tmp_path):
    def fill(db):
        script = sqlite3.connect(whole)
        with closing(script):
            for (sql,) in script.execute("SELECT sql FROM sqlite_master WHERE sql NOT NULL"):
                if "sqlite_" not in sql:
                    db.execute(sql)

    whole, path = tmp_path / "whole.db", tmp_path / "spend_guard.db"
    assert PendingStore(str(whole)).get_by_session("s") is None
    interrupted_checkpoint(path, fill, 4096)
    Path(f"{path}-shm").touch()
    _historical.verify_store(path)
    assert _historical.inspect(path) == _historical.inspect(whole)


def test_a_checkpoint_that_did_not_end_with_the_file_open_here(tmp_path):
    path = tmp_path / "monitor.db"
    interrupted_checkpoint(path, _many_rows, 4096)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO requests VALUES ('here')")
        assert path.stat().st_size == 4096
        assert _paths._probe_monitor_candidate(path, immutable=True) == "valid"
        still_locked(path, db)


def test_missing_pages_that_are_not_in_the_wal_stay_unreadable(tmp_path):
    path, source = tmp_path / "monitor.db", tmp_path / "source.db"
    with closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        _many_rows(db)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("UPDATE requests SET timestamp='y' WHERE rowid=1")
        shutil.copyfile(source, path)
        shutil.copyfile(f"{source}-wal", f"{path}-wal")
    os.truncate(path, 8192)
    assert _paths._probe_monitor_candidate(path, immutable=True) == "unreadable"


@posix
def test_the_last_writer_closes_during_a_look(tmp_path):
    """The look holds both files from the start, so SQLite does not make new ones."""
    path = tmp_path / "monitor.db"
    sides = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm")]
    db = ledger(path)
    before = [side.stat().st_ino for side in sides]
    with _paths._open_monitor_readonly(path) as look:
        db.close()
        assert [side.stat().st_ino for side in sides] == before
        assert look.execute("SELECT count(*) FROM requests").fetchone() == (1,)


@pytest.mark.parametrize("empty_wal", [False, True], ids=["rows in the wal", "empty wal"])
def test_a_preview_never_opens_the_ledger_as_an_ordinary_reader(tmp_path, monkeypatch, empty_wal):
    """An ordinary reader can make or change the side files. A preview promises no change."""
    path, opened, connect = tmp_path / "monitor.db", [], sqlite3.connect

    def record(database, *args, **kwargs):
        opened.append(str(database))
        return connect(database, *args, **kwargs)

    with closing(ledger(path)) as db:
        if empty_wal:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        files = sorted(entry.name for entry in tmp_path.iterdir())
        monkeypatch.setattr(sqlite3, "connect", record)
        monkeypatch.setattr(_paths, "_monitor_db_candidates", lambda: [path])
        assert retention_policy._resolve_monitor_db_path(tmp_path, {}) == path
        assert _cleanup_plan._has_requests(path)
        monkeypatch.undo()
        assert sorted(entry.name for entry in tmp_path.iterdir()) == files
    assert opened
    assert all("immutable=1" in uri for uri in opened if path.as_uri() in uri), opened


def test_the_choice_of_the_ledger_keeps_its_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    for name in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "monitor.db"
    with closing(ledger(path)) as db:
        assert _paths._resolve_monitor_db_for_write() == (path, None)
        assert _paths._doubtful_monitor_db() is None
        assert _paths.monitor_db("read") == path
        still_locked(path, db)


@pytest.mark.parametrize("read", [_historical.inspect, _historical.verify_store])
def test_a_look_at_the_guard_database_keeps_its_locks(tmp_path, read):
    path = tmp_path / "spend_guard.db"
    store = PendingStore(str(path))
    assert store.get_by_session("s") is None
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA user_version=1")
        assert Path(f"{path}-wal").stat().st_size
        read(path)
        assert outside(path, "PRAGMA user_version") == "1"
        db.execute("PRAGMA user_version=2")
        assert outside(path, "PRAGMA user_version") == "2"


def test_a_ledger_in_use_is_read_in_place_without_a_copy(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows reads a copy")
    path = tmp_path / "monitor.db"

    def no_copy(*_args, **_kwargs):
        raise AssertionError("a copy was made")

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", no_copy)
    with closing(ledger(path)) as db:
        files = sorted(entry.name for entry in tmp_path.iterdir())
        assert _paths._probe_monitor_candidate(path) == "valid"
        assert sorted(entry.name for entry in tmp_path.iterdir()) == files
        db.execute("DROP TABLE requests")
        assert _paths._probe_monitor_candidate(path) == "empty"  # The -wal says so.


def test_a_read_only_folder_with_rows_in_the_wal_can_be_read(tmp_path):
    source, folder = tmp_path / "monitor.db", tmp_path / "folder"
    folder.mkdir()
    path = folder / "monitor.db"
    with closing(ledger(source)):
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")
            os.chmod(f"{path}{suffix}", stat.S_IRUSR)
    folder.chmod(0o500)
    try:
        before = {entry.name: entry.read_bytes() for entry in folder.iterdir()}
        for immutable in (False, True):
            assert _paths._probe_monitor_candidate(path, immutable=immutable) == "valid"
        assert {entry.name: entry.read_bytes() for entry in folder.iterdir()} == before
    finally:
        folder.chmod(0o700)
        for entry in folder.iterdir():
            entry.chmod(0o600)


@posix
def test_the_header_question_waits_for_nobody_and_makes_no_file(tmp_path):
    wal, persist = tmp_path / "wal.db", tmp_path / "persist.db"
    ledger(wal).close()
    with closing(sqlite3.connect(persist, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=PERSIST")
        db.execute("CREATE TABLE requests(timestamp TEXT)")
        files = sorted(entry.name for entry in tmp_path.iterdir())
        assert not _paths._is_rollback_mode_header(wal)
        assert _paths._is_rollback_mode_header(persist)
        db.execute("BEGIN EXCLUSIVE")
        assert _paths._is_rollback_mode_header(persist)
        db.execute("COMMIT")
    assert sorted(entry.name for entry in tmp_path.iterdir()) == files


@posix
def test_a_new_database_has_its_name_only_after_its_descriptor_is_closed(tmp_path, monkeypatch):
    path = tmp_path / "spend_guard.db"
    seen = []
    close = os.close
    monkeypatch.setattr(os, "close", lambda fd: (seen.append(path.exists()), close(fd)))
    reservation._private_connection(path, write=True, create=True).close()
    monkeypatch.undo()
    assert seen == [False]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_nlink == 1
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]


@posix
def test_a_new_database_on_a_file_system_without_hard_links(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", refuse)
    path = tmp_path / ("n" * 255)  # The name before it is not longer.
    _paths._create_private_file(path)
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]
    with pytest.raises(FileExistsError):
        _paths._create_private_file(path)


def test_many_threads_create_one_database(tmp_path):
    path, made = tmp_path / "new.db", []

    def create():
        try:
            _paths._create_private_file(path)
        except FileExistsError:
            made.append(False)
        else:
            made.append(True)

    threads = [threading.Thread(target=create) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(made) == [False] * 11 + [True]
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]


@pytest.mark.needs_proxy
@pytest.mark.timeout(180)
def test_a_held_request_and_another_program_cost_no_rows(stub_upstream, tmp_path):
    """The real proxy: a hold, another program reads both databases, and work goes on."""
    config = tmp_path / "config.json"
    limits = {"enabled": True, "block_cost_usd": 0.03, "block_tokens": 20000}
    limits.update(warn_cost_usd=0.01, warn_tokens=10000, hard_block_cost_usd=100.0)
    # As after `tokenpak setup`: the answer to a hold then has a forecast from the ledger.
    settings = {"spend_guard": limits, "reroute": {"handoff_mode": "confirm"}}
    config.write_text(json.dumps(settings), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    proxy = ProxyProc(
        f"http://127.0.0.1:{stub_upstream.server_port}",
        extra_env={
            "TOKENPAK_SPEND_GUARD_ENABLED": "1",
            "TOKENPAK_CONFIG": str(config),
            "TOKENPAK_HOME": str(home),
            "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
        },
    )
    guard = home / "spend_guard.db"
    session = {"X-Claude-Code-Session-Id": "held"}
    status = "SELECT group_concat(status) FROM pending_requests"
    rows = "SELECT count(*) FROM requests"
    try:
        proxy.wait_ready()
        assert proxy.post_message("Fix one.")[0] == 200
        assert proxy.wait_row_count(1) == 1
        big = [
            {"role": "user", "content": "Fix the login page."},
            {"role": "assistant", "content": "Done. " + "ledger " * 22000},
            {"role": "user", "content": "Rewrite the invoice."},
        ]
        code, _, body = proxy.post_messages(big, extra_headers=session)
        assert code == 402, body[:500]
        assert outside(proxy.db_path, rows) == "1"
        assert outside(guard, status) == "pending"
        for number in range(3):
            assert proxy.post_message(f"Fix {number}.")[0] == 200
        assert proxy.wait_row_count(4) == 4
        assert proxy.post_message("yes", extra_headers=session)[0] == 200
        assert b"Rewrite the invoice." in stub_upstream.last_request_body
        assert outside(guard, status) == "consumed"
        assert proxy.wait_row_count(5) == 5
        proxy.sigkill()  # The rows are on the disk, not only in the process.
        assert outside(proxy.db_path, rows) == "5"
    finally:
        proxy.cleanup()
