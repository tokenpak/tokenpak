# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811
"""A limit that the user set, and that cannot be measured, refuses the request.

Without such a limit a broken usage database does not stop anybody.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.proxy.spend_guard.test_framed_like_plain import blocks
from tests.proxy.spend_guard.test_reroute_limit_precedence import (  # noqa: F401
    _isolated,
    _record,
    _request,
    rig,
)
from tokenpak.proxy import monitor
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard import policy, rolling_caps, session_state

pytestmark = pytest.mark.needs_proxy

BUSY = "tokenpak_spend_guard_unavailable"
BLOCKED = "tokenpak_spend_guard_blocked"
MODES = {"off": "Go on.", "enforce": "[TPK: reroute=skip] Go on."}


@pytest.fixture(params=sorted(MODES))
def text(request, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", request.param)
    return MODES[request.param]


def _refusal(resp: Any, status: int, kind: str) -> dict[str, Any]:
    assert resp.status_code == status, resp.text[:300]
    error = resp.json()["error"]
    assert (error["type"], error["reason"]) == (kind, "limit_unmeasurable")
    assert error["retryable"] is True
    assert (resp.headers.get("Retry-After") is not None) is (status == 503)
    return error


# ── The usage database cannot be read ────────────────────────────────────


def _locked_ledger(folder: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """A ledger that another connection holds with an exclusive lock."""
    path = folder / "held.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(
        "CREATE TABLE requests (timestamp TEXT, session_id TEXT, estimated_cost REAL, model TEXT)"
    )
    conn.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(session_state, "_path", lambda: path)
    monkeypatch.setattr(session_state, "_LOCK_WAIT_SEC", 0.2, raising=False)
    return conn


def test_locked_usage_database_refuses_and_a_retry_works(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
):
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "500")
    r = rig()
    with closing(_locked_ledger(tmp_path, monkeypatch)) as holder:
        error = _refusal(r.post(_request(text)), 503, BUSY)
        assert "session_block_cost_usd" in error["message"]
        assert "locked" in error["message"] and "close the other program" in error["message"]
        assert (len(r.sent), r.audits, r.holds) == (0, ["limit_unmeasurable"], [])
        holder.execute("COMMIT")
        assert r.post(_request(text)).status_code == 200
    assert len(r.sent) == 1


def test_approval_survives_a_locked_usage_database(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "500")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    body = _request("[TPK: allow=once] Go on.")
    with closing(_locked_ledger(tmp_path, monkeypatch)) as holder:
        _refusal(r.post(body), 503, BUSY)
        holder.execute("COMMIT")
        assert r.post(body).status_code == 200


def test_the_wait_for_a_lock_is_short():
    assert 0 < session_state._LOCK_WAIT_SEC <= 2


def test_ordinary_write_does_not_stop_the_session_cap(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """In WAL mode a long write of another program does not block the check."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "500")
    r = rig()
    with closing(sqlite3.connect(tmp_path / "monitor.db", isolation_level=None)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO requests (timestamp, model) VALUES ('2000', 'x')")
        assert r.post(_request()).status_code == 200


@contextmanager
def _unreadable(path: Path) -> Iterator[None]:
    """Take the permission to read ``path`` away."""
    windows = os.name == "nt"
    user = os.environ.get("USERNAME", "")
    if windows:
        subprocess.run(["icacls", str(path), "/deny", f"{user}:(RD)"], check=True, timeout=20)
    else:
        path.chmod(0)
    try:
        try:
            path.read_bytes()
        except PermissionError:
            pass
        else:
            pytest.skip("this account reads every file")
        yield
    finally:
        if windows:
            subprocess.run(["icacls", str(path), "/remove:d", user], check=True, timeout=20)
        else:
            path.chmod(0o600)


@pytest.mark.parametrize("cap", ["session", "agent"])
def test_permission_that_is_corrected_clears_the_refusal(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    r = rig()
    with _unreadable(tmp_path / "monitor.db"):
        resp = r.post(_request(), **headers)
        assert resp.status_code == 402
        assert "correct its permissions" in resp.json()["error"]["message"]
        assert not r.sent
    assert r.post(_request(), **headers).status_code == 200


@pytest.mark.parametrize("how", ["not_a_database", "no_column", "no_table"])
@pytest.mark.parametrize("cap", ["session", "agent"])
def test_damaged_file_moved_away_clears_the_refusal(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, how: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    r = rig()
    _damage(tmp_path, monkeypatch, how)
    resp = r.post(_request(), **headers)
    message = resp.json()["error"]["message"]
    assert resp.status_code == 402
    assert "stop the proxy, move the file away and start the proxy again" in message
    assert "no longer counts" in message and "doctor" not in message
    r.close()
    (tmp_path / "monitor.db").rename(tmp_path / "moved.db")
    again = rig()
    assert again.post(_request(), **headers).status_code == 200
    assert _ledger_rows(tmp_path) == 1


def _damage(folder: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """Damage the ledger of the running proxy."""
    path = folder / "monitor.db"
    if how == "not_a_database":
        path.write_bytes(b"\0" * 8192)
        return
    with closing(sqlite3.connect(path)) as conn:
        if how == "no_column":
            conn.execute("ALTER TABLE requests RENAME COLUMN session_id TO session_old")
        else:
            conn.execute("DROP TABLE requests")
        conn.commit()


@pytest.mark.parametrize("how", ["not_a_database", "no_column", "no_table"])
def test_damaged_usage_database_refuses(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, how: str
):
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "500")
    r = rig()
    _damage(tmp_path, monkeypatch, how)
    error = _refusal(r.post(_request(text)), 402, BLOCKED)
    assert "cannot be read" in error["message"] and "move the file away" in error["message"]
    assert (len(r.sent), r.audits) == (0, ["limit_unmeasurable"])


@pytest.mark.parametrize("how", ["locked", "not_a_database", "no_column", "no_table"])
def test_without_a_cap_a_broken_usage_database_stops_nobody(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, how: str
):
    r = rig()
    if how == "locked":
        holder = _locked_ledger(tmp_path, monkeypatch)
    else:
        holder = None
        _damage(tmp_path, monkeypatch, how)
    try:
        assert r.post(_request(text)).status_code == 200
    finally:
        if holder is not None:
            holder.close()
    assert len(r.sent) == 1


_CAPS = {
    "session": ({"TOKENPAK_GUARD_SESSION_BLOCK_COST_USD": "5"}, {}),
    "agent": ({"TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "5"}, {"X_TokenPak_Agent": "b"}),
}


def _ledger_rows(folder: Path) -> int:
    assert monitor._DB_WRITE_QUEUE is not None
    monitor._DB_WRITE_QUEUE.join()
    with closing(sqlite3.connect(folder / "monitor.db")) as conn:
        return conn.execute("SELECT count(*) FROM requests").fetchone()[0]


@pytest.mark.parametrize("left", ["no_file", "empty_file"])
@pytest.mark.parametrize("cap", sorted(_CAPS))
def test_ledger_that_goes_under_a_running_proxy_starts_again(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, left: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    r = rig()
    (tmp_path / "monitor.db").unlink()
    if left == "empty_file":
        (tmp_path / "monitor.db").touch()
    for number in range(1, 4):
        assert r.post(_request(f"Part {number}."), **headers).status_code == 200
        assert _ledger_rows(tmp_path) == number
    _record(tmp_path, "sess-limits", 4.999)
    rolling_caps._USAGE_CACHE.clear()
    assert r.post(_request(), **headers).status_code == 402
    assert len(r.sent) == 3


@pytest.mark.parametrize("damaged", ["before_the_start", "while_it_runs"])
@pytest.mark.parametrize("cap", sorted(_CAPS))
def test_older_ledger_does_not_replace_a_damaged_one(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, damaged: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    current = _default_homes(tmp_path, monkeypatch)
    monitor.Monitor(tmp_path / ".tokenpak" / "monitor.db")
    monitor.Monitor(current)
    if damaged == "before_the_start":
        current.write_bytes(b"no database" * 50)
    r = rig()
    if damaged == "while_it_runs":
        assert r.post(_request("One."), **headers).status_code == 200
        assert monitor._stop_db_write_queue(timeout=5)
        current.write_bytes(b"no database" * 50)
        rolling_caps._USAGE_CACHE.clear()
    sent = len(r.sent)
    assert r.post(_request(), **headers).status_code == 402
    assert len(r.sent) == sent


def _default_homes(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The default places below ``folder``; return the current ledger."""
    for name in ("TOKENPAK_HOME", "TOKENPAK_DB", "TOKENPAK_MONITOR_DB"):
        monkeypatch.delenv(name)
    monkeypatch.setattr(Path, "home", lambda: folder)
    for name in (".tpk", ".tokenpak"):
        (folder / name).mkdir(exist_ok=True)
    monkeypatch.delattr("tokenpak.proxy.config.MONITOR_DB")  # Its place is found at the start.
    return folder / ".tpk" / "monitor.db"


@pytest.mark.parametrize("cap", sorted(_CAPS))
def test_installation_with_only_the_older_ledger_works(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    current = _default_homes(tmp_path, monkeypatch)
    old = tmp_path / ".tokenpak"
    monitor.Monitor(old / "monitor.db")
    r = rig()
    assert r.post(_request("One."), **headers).status_code == 200
    assert _ledger_rows(old) == 1
    _record(old, "sess-limits", 4.999)
    rolling_caps._USAGE_CACHE.clear()
    assert r.post(_request(), **headers).status_code == 402
    assert not current.exists()


def _old_homes(folder: Path, state: str) -> None:
    """The three states in which a file that nobody can read is in a default place."""
    old = folder / ".tokenpak" / "monitor.db"
    if state == "only_the_older_is_damaged":
        old.write_bytes(b"no database" * 50)
    elif state == "a_folder_in_the_oldest_place":
        (folder / "tokenpak" / "monitor.db").mkdir(parents=True)
    else:
        monitor.Monitor(old)
        (folder / ".tpk" / "monitor.db").write_bytes(b"no database" * 50)


_OLD_HOMES = ["only_the_older_is_damaged", "a_folder_in_the_oldest_place", "older_is_good"]


@pytest.mark.parametrize("state", _OLD_HOMES)
def test_unreadable_file_stops_nobody_without_a_cap(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    current = _default_homes(tmp_path, monkeypatch)
    _old_homes(tmp_path, state)
    r = rig()
    assert r.post(_request(), X_TokenPak_Agent="b").status_code == 200
    assert _ledger_rows(tmp_path / ".tokenpak" if state == "older_is_good" else current.parent) == 1


@pytest.mark.parametrize("state", _OLD_HOMES)
@pytest.mark.parametrize("cap", sorted(_CAPS))
def test_unreadable_file_refuses_with_a_cap_until_it_is_gone(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, state: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    current = _default_homes(tmp_path, monkeypatch)
    _old_homes(tmp_path, state)
    damaged = {
        "only_the_older_is_damaged": tmp_path / ".tokenpak" / "monitor.db",
        "a_folder_in_the_oldest_place": tmp_path / "tokenpak" / "monitor.db",
        "older_is_good": current,
    }[state]
    r = rig()
    message = _refusal(r.post(_request(), **headers), 402, BLOCKED)["message"]
    assert f"{damaged.parent.name}/monitor.db cannot be read" in message
    damaged.rename(tmp_path / "moved")
    assert r.post(_request(), **headers).status_code == 200
    assert len(r.sent) == 1


def test_folder_that_may_not_be_read_is_as_without_it(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An older folder of another account: recording works, and a cap names the remedy."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    current = _default_homes(tmp_path, monkeypatch)
    old, real, locked = tmp_path / ".tokenpak", os.stat, True

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if locked and isinstance(path, (str, os.PathLike)) and Path(path) == old / "monitor.db":
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", stat)
        # Path.stat of Python 3.10 keeps the os.stat of the import.
        mp.setattr(Path, "stat", lambda self, **kwargs: stat(self, **kwargs))
        r = rig()
        assert r.post(_request(), X_TokenPak_Agent="b").status_code == 200
        assert _ledger_rows(current.parent) == 1
        mp.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "5")
        message = _refusal(r.post(_request()), 402, BLOCKED)["message"]
        assert ".tokenpak/monitor.db cannot be read" in message
        assert "correct its permissions" in message
        locked = False
        assert r.post(_request()).status_code == 200


# ── The spend cannot be recorded ─────────────────────────────────────────

_CAPS_WITH_DURABLE = {
    **_CAPS,
    "durable": (
        {
            "TOKENPAK_GUARD_RESERVATIONS_ENABLED": "1",
            "TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD": "50",
        },
        {},
    ),
}


@contextmanager
def _unwritable(folder: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> Iterator[None]:
    """Let writes to the ledger fail, and reads go on."""
    path = folder / "monitor.db"
    if how == "read_only":
        with monitor._DB_LOCK:
            monitor._close_db_connection()
        for item in folder.glob("monitor.db*"):
            item.chmod(0o400)
        yield
        for item in folder.glob("monitor.db*"):
            item.chmod(0o600)
    elif how == "locked":
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield
    else:
        real = sqlite3.connect

        class Full(sqlite3.Connection):
            def commit(self) -> None:
                raise sqlite3.OperationalError("database or disk is full")

        def connect(target: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
            if kwargs.get("check_same_thread") is False and str(target) == str(path):
                kwargs["factory"] = Full
            return real(target, *args, **kwargs)

        with monitor._DB_LOCK:
            monitor._close_db_connection()
        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", connect)
            yield


def _written(folder: Path) -> list[Any]:
    assert monitor._DB_WRITE_QUEUE is not None
    monitor._DB_WRITE_QUEUE.join()
    with closing(sqlite3.connect(folder / "monitor.db")) as conn:
        return [row[0] for row in conn.execute("SELECT session_id FROM requests")]


@pytest.fixture
def fast_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the long waits of the writer for a lock."""
    monkeypatch.setattr(monitor, "_DB_WRITE_RETRY_BACKOFF_S", 0)
    real = monitor._get_db_connection

    def quick(path: Any) -> sqlite3.Connection:
        conn = real(path)
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    monkeypatch.setattr(monitor, "_get_db_connection", quick)


@pytest.mark.parametrize("how", ["read_only", "locked", "disk_full"])
@pytest.mark.parametrize("cap", sorted(_CAPS_WITH_DURABLE))
def test_lost_row_refuses_until_it_is_written(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_writer: None, cap: str, how: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS_WITH_DURABLE[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    r = rig()
    assert r.post(_request("First."), **headers).status_code == 200
    assert len(_written(tmp_path)) == 1
    with _unwritable(tmp_path, monkeypatch, how):
        assert r.post(_request("One."), **headers).status_code == 200
        monitor._DB_WRITE_QUEUE.join()
        status, kind = (503, BUSY) if how == "locked" else (402, BLOCKED)
        for text in ("Two.", "[TPK: allow=once] Three."):
            _refusal(r.post(_request(text), **headers), status, kind)
        assert len(r.sent) == 2
    # The refused requests lost nothing, and the lost row counts now.
    assert r.post(_request("Four."), **headers).status_code == 200
    assert _written(tmp_path) == ["sess-limits"] * 3
    assert len(r.sent) == 3


@pytest.mark.parametrize("pause", [True, False], ids=["pause", "skip"])
@pytest.mark.parametrize("cap", ["agent", "session", "session_locked"])
def test_cancel_counts_when_a_cap_cannot_be_read(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_writer: None, cap: str, pause: bool
):
    """The request gets the refusal of the cap, and its grant is gone."""
    settings, headers = _CAPS[cap.removesuffix("_locked")]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    grant = _request("[TPK: allow=session reroute=skip] Go on.")
    cancel = _request("[TPK: cancel] Stop." if pause else "[TPK: cancel reroute=skip] Stop.")
    if cap == "session_locked":
        assert r.post(grant, **headers).status_code == 200
        assert len(r.rows("context_approvals", "scope_key")) == 1
        with closing(_locked_ledger(tmp_path, monkeypatch)):
            error = _refusal(r.post(cancel, **headers), 503, BUSY)
    else:
        with _unwritable(tmp_path, monkeypatch, "disk_full"):
            assert r.post(grant, **headers).status_code == 200
            assert len(r.rows("context_approvals", "scope_key")) == 1
            monitor._DB_WRITE_QUEUE.join()
            error = _refusal(r.post(cancel, **headers), 402, BLOCKED)
    assert ("rolling_caps" if cap == "agent" else "session_block_cost_usd") in error["message"]
    assert r.rows("context_approvals", "scope_key") == []
    assert (len(r.sent), r.audits.count("limit_unmeasurable")) == (1, 1)


def test_lost_spend_counts_after_the_repair(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_writer: None
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.07")
    r = rig()
    with _unwritable(tmp_path, monkeypatch, "disk_full"):
        assert r.post(_request("One.")).status_code == 200
        monitor._DB_WRITE_QUEUE.join()
        monitor._DB_LOST_ROWS[str(tmp_path / "monitor.db")][0] = _costly(tmp_path)
        _refusal(r.post(_request("Two.")), 402, BLOCKED)
    error = r.post(_request("Three.")).json()["error"]
    assert error["reason"] == "session_cumulative_cost_exceeded"
    assert len(r.sent) == 1


@pytest.mark.parametrize("cap", ["agent", "session"])
def test_no_request_passes_while_lost_rows_are_written(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_writer: None, cap: str
):
    """Many rows, slow commits, and requests at the same time as the writes."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    r = rig()
    with _unwritable(tmp_path, monkeypatch, "disk_full"):
        assert r.post(_request("One."), **headers).status_code == 200
        monitor._DB_WRITE_QUEUE.join()
        lost = monitor._DB_LOST_ROWS[str(tmp_path / "monitor.db")]
        lost.extend([_costly(tmp_path)] * 20)
    real = monitor._write_row

    def slow(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        time.sleep(0.2)

    monkeypatch.setattr(monitor, "_write_row", slow)
    left: list[int] = []  # Lost rows at the moment of each answer.

    def post(number: int) -> int:
        time.sleep(number * 0.1)
        if number == 3:  # The ordinary writer works at this moment too.
            monitor._write_row(*_costly(tmp_path)[:2])
        status = r.post(_request(f"Part {number}."), **headers).status_code
        left.append(len(lost))
        return status

    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(post, range(8))) == {402}
    assert sum(0 < count < 21 for count in left) >= 3
    assert (len(r.sent), len(lost)) == (1, 0)
    assert len(_written(tmp_path)) == 22
    assert monitor.recording_fault(tmp_path / "monitor.db") is None


def _costly(folder: Path) -> tuple[Any, ...]:
    path, values, *rest = monitor._DB_LOST_ROWS[str(folder / "monitor.db")][0]
    at = monitor._REQUEST_INSERT_COLUMNS.index("estimated_cost")
    return (path, (*values[:at], 1.0, *values[at + 1 :]), *rest)


@pytest.mark.parametrize("how", ["read_only", "locked", "disk_full"])
def test_lost_row_stops_nobody_without_a_cap(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_writer: None, how: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    with _unwritable(tmp_path, monkeypatch, how):
        for text in ("One.", "Two.", "Three."):
            assert r.post(_request(text), X_TokenPak_Agent="b").status_code == 200
            monitor._DB_WRITE_QUEUE.join()
    assert len(r.sent) == 3


@pytest.mark.parametrize("how", ["read_only", "locked", "no_folder"])
@pytest.mark.parametrize("cap", ["", *sorted(_CAPS_WITH_DURABLE)])
def test_proxy_without_an_open_ledger_refuses_until_it_opens(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str, how: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS_WITH_DURABLE[cap] if cap else ({}, {})
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("tokenpak.proxy.server._LEDGER_RETRY_S", 0.05)
    path = tmp_path / "monitor.db"
    if how == "no_folder":
        path = tmp_path / "volume" / "monitor.db"
        monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(path))
    else:
        monitor.Monitor(path)
        _make_older(path)  # The start has to add columns.
    real = monitor.sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real(*a, **{"timeout": 0.05, **k})
    )  # Do not wait for the lock.
    monkeypatch.setattr(monitor.Monitor, "_build_schema", _impatient(monitor.Monitor._build_schema))
    fault = _unwritable(tmp_path, monkeypatch, how) if how != "no_folder" else _nothing()
    with fault:
        r = rig()
        assert r.proxy.monitor is None
        resp = r.post(_request(), **headers)
        if cap:
            _refusal(resp, 503 if how == "locked" else 402, BUSY if how == "locked" else BLOCKED)
        else:
            assert resp.status_code == 200
    path.parent.mkdir(exist_ok=True)
    end = time.monotonic() + 15
    while r.proxy.monitor is None and time.monotonic() < end:
        time.sleep(0.02)
    assert r.proxy.monitor is not None
    if cap != "durable" or how != "no_folder":
        assert r.post(_request("Two."), **headers).status_code == 200


@contextmanager
def _nothing() -> Iterator[None]:
    yield


def _impatient(real: Any) -> Any:
    def build(conn: sqlite3.Connection) -> None:
        class Quick:
            def execute(self, sql: str, *args: Any) -> Any:
                return conn.execute(
                    "PRAGMA busy_timeout=50" if "busy_timeout" in sql else sql, *args
                )

            def __getattr__(self, name: str) -> Any:
                return getattr(conn, name)

        real(Quick())

    return staticmethod(build)


@pytest.mark.parametrize("cap", sorted(_CAPS))
def test_folder_that_goes_away_refuses_until_it_is_back(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    settings, headers = _CAPS[cap]
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(volume / "monitor.db"))
    r = rig()
    with monitor._DB_LOCK:
        monitor._close_db_connection()
    volume.rename(tmp_path / "away")
    assert r.post(_request("One."), **headers).status_code == 200
    monitor._DB_WRITE_QUEUE.join()
    _refusal(r.post(_request("Two."), **headers), 402, BLOCKED)
    (tmp_path / "away").rename(volume)
    assert r.post(_request("Three."), **headers).status_code == 200
    assert _written(volume) == ["sess-limits"] * 2


def _make_older(path: Path) -> None:
    """Take the newest columns away, so the table is one of an older version."""
    with closing(sqlite3.connect(path)) as conn:
        for name in ("proxy_overhead_ms", "proxy_compressed_tokens"):
            conn.execute(f"ALTER TABLE requests DROP COLUMN {name}")


def test_older_table_put_back_is_updated(rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "5")
    r = rig()
    _make_older(tmp_path / "monitor.db")
    for number in range(1, 4):
        assert r.post(_request(f"Part {number}.")).status_code == 200
        assert len(_written(tmp_path)) == number


def test_row_that_never_fits_refuses_once(tmp_path: Path):
    path = tmp_path / "monitor.db"
    monitor.Monitor(path)
    row = (path, (2**80,) * len(monitor._REQUEST_INSERT_COLUMNS), None, None)
    monitor._lose_row("test", OverflowError("too large"), row)
    assert isinstance(monitor.recording_fault(path), OverflowError)
    assert monitor.recording_fault(path) is None


def test_working_ledger_gets_no_extra_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(monitor, "_write_row", lambda *_a, **_k: pytest.fail("wrote"))
    assert monitor.recording_fault(tmp_path / "monitor.db") is None


def test_missing_usage_database_is_a_fresh_install(tmp_path: Path):
    missing = str(tmp_path / "none.db")
    assert session_state.session_cumulative_cost("s", monitor_db_path=missing) == 0.0


def test_session_cap_still_counts(rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "5")
    r = rig()
    _record(tmp_path, "sess-limits", 4.999)
    resp = r.post(_request())
    assert (resp.status_code, len(r.sent)) == (402, 0)
    assert resp.json()["error"]["reason"] == "session_cumulative_cost_exceeded"


# ── The rolling check raises ─────────────────────────────────────────────

_AGENT_CAP = {"TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "500"}
_FLEET_CAP = {"TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_TOKENS": "900000000"}
_BUILT_IN_AGENT_CAP = {"TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "20"}


def _break_rolling(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise exc

    monkeypatch.setattr(rolling_caps, "check_rolling_caps_and_admit", broken)
    monkeypatch.setattr(rolling_caps, "_preview_rolling_caps", broken)


@pytest.mark.parametrize("exc", [RuntimeError("bug"), ImportError("bug")], ids=["bug", "import"])
@pytest.mark.parametrize(
    "caps,agent",
    [(_AGENT_CAP, "builder"), (_BUILT_IN_AGENT_CAP, "builder"), (_FLEET_CAP, "")],
    ids=["agent", "agent_as_built_in", "fleet_untagged"],
)
def test_error_in_the_rolling_check_refuses(
    rig, monkeypatch: pytest.MonkeyPatch, text: str, caps, agent: str, exc: Exception
):
    for name, value in caps.items():
        monkeypatch.setenv(name, value)
    _break_rolling(monkeypatch, exc)
    r = rig()
    resp = r.post(_request(text), **({"X_TokenPak_Agent": agent} if agent else {}))
    assert "rolling caps" in _refusal(resp, 402, BLOCKED)["message"]
    assert (len(r.sent), r.audits) == (0, ["limit_unmeasurable"])


@pytest.mark.parametrize(
    "settings,agent",
    [
        ({}, "builder"),
        (_AGENT_CAP, ""),
        ({"TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "0"}, "builder"),
        ({**_AGENT_CAP, "TOKENPAK_GUARD_ROLLING_CAPS_ENABLED": "0"}, "builder"),
    ],
    ids=["built_in_caps", "agent_cap_untagged", "cap_off", "rolling_off"],
)
def test_error_in_the_rolling_check_stops_nobody_without_a_cap(
    rig, monkeypatch: pytest.MonkeyPatch, text: str, settings, agent: str
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    _break_rolling(monkeypatch, RuntimeError("bug"))
    r = rig()
    resp = r.post(_request(text), **({"X_TokenPak_Agent": agent} if agent else {}))
    assert (resp.status_code, len(r.sent)) == (200, 1)


@pytest.mark.parametrize("prefix", ["TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"])
def test_which_limits_are_set_by_the_user(monkeypatch: pytest.MonkeyPatch, prefix: str):
    def limits(section: dict[str, Any] | None = None) -> tuple[str, ...]:
        return policy.load_config({"tokenpak_guard": section or {}}).explicit_limits

    assert limits() == ()
    assert not policy.load_config({}).has_user_limit(tagged=True)
    assert limits({"hard_stop_context_window_percent": 100, "block_tokens": None}) == (
        "hard_stop_context_window_percent",
    )
    assert limits({"rolling_caps": {"per_agent": {"max_cost_usd": 20}}}) == (
        "rolling_caps_per_agent_max_cost_usd",
    )
    monkeypatch.setenv(prefix + "CONTEXT_WINDOW_PERCENT", "90")
    monkeypatch.setenv(prefix + "HARD_BLOCK_COST_USD", "3")
    assert limits() == ("default_context_window_percent", "hard_block_cost_usd")
    cfg = policy.load_config({})
    assert cfg.has_user_limit(tagged=False)
    assert not cfg.has_user_limit(tagged=True, rolling_only=True)


# ── The guard check does not start ───────────────────────────────────────


def _break_start(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise exc

    monkeypatch.setattr(guard, "prepare_inbound", broken)


@pytest.mark.parametrize(
    "exc,status,kind",
    [
        (RuntimeError("bug"), 402, BLOCKED),
        (ImportError("bug"), 402, BLOCKED),
        (sqlite3.OperationalError("database is locked"), 503, BUSY),
        (sqlite3.OperationalError("unable to open database file"), 402, BLOCKED),
    ],
    ids=["bug", "import", "lock", "cannot_open"],
)
@pytest.mark.parametrize(
    "settings,directive,agent",
    [
        ({"TOKENPAK_GUARD_HARD_BLOCK_COST_USD": "500"}, "", ""),
        ({"TOKENPAK_GUARD_SESSION_BLOCK_COST_USD": "500"}, "", ""),
        (_AGENT_CAP, "", "builder"),
        ({}, "[TPK: max=$5] ", ""),
        ({}, "[TPK: estimate=on] ", ""),
    ],
    ids=["hard", "session", "agent", "own_max", "own_estimate"],
)
def test_guard_that_does_not_start_refuses(
    rig, monkeypatch: pytest.MonkeyPatch, caplog, settings, directive, agent, exc, status, kind
):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    _break_start(monkeypatch, exc)
    r = rig()
    headers = {"X_TokenPak_Agent": agent} if agent else {}
    _refusal(r.post(_request(directive + "Go on."), **headers), status, kind)
    assert (len(r.sent), r.audits) == (0, ["limit_unmeasurable"])
    # The refusal points to the log. Only the text of a database error is in it.
    assert f"the limits that you set: {type(exc).__name__}" in caplog.text
    assert (str(exc) in caplog.text) == isinstance(exc, sqlite3.Error)


@pytest.mark.parametrize("form", ["plain", "queued", "refused"])
@pytest.mark.parametrize(
    "texts,status",
    [
        (("[TPK: estimate] A", "B"), 402),
        (("A", "[TPK: max=1_tokens] B", "C"), 402),
        (("[TPK: cancel]",), 402),
        (("A", "[TPK: cancel]"), 402),
        (("[TPK: cancel] A", "B"), 402),
        (("A", "B"), 200),
        (("[TPK: allow=once] A", "[TPK: reroute=skip] B"), 200),
        (("no",), 200),
    ],
    ids=["estimate", "max", "cancel", "cancel_last", "cancel_text", "none", "approval", "no"],
)
def test_guard_that_does_not_start_sends_no_directive_that_counts(
    rig, monkeypatch: pytest.MonkeyPatch, form: str, texts: tuple[str, ...], status: int
):
    """Claude Code puts words of its own around what the user types while it works."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    _break_start(monkeypatch, RuntimeError("bug"))
    r = rig()
    body = _request()
    body["messages"][-1]["content"] = blocks(texts, form)
    assert r.post(body).status_code == status
    assert len(r.sent) == int(status == 200)


@pytest.mark.parametrize(
    "settings,agent",
    [
        ({}, ""),
        ({}, "builder"),
        (_AGENT_CAP, ""),
        ({"TOKENPAK_GUARD_HARD_BLOCK_COST_USD": "5", "TOKENPAK_GUARD_ENABLED": "0"}, ""),
    ],
    ids=["no_cap", "built_in_caps", "agent_cap_untagged", "guard_off"],
)
def test_guard_that_does_not_start_stops_nobody_without_a_limit(
    rig, monkeypatch: pytest.MonkeyPatch, text: str, settings, agent: str
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    _break_start(monkeypatch, RuntimeError("bug"))
    r = rig()
    resp = r.post(_request(text), **({"X_TokenPak_Agent": agent} if agent else {}))
    assert (resp.status_code, len(r.sent)) == (200, 1)


@pytest.mark.parametrize("directive,refused", [("", False), ("[tpk: max=$5] ", True)])
def test_directive_that_cannot_be_read_counts_as_a_limit(
    monkeypatch: pytest.MonkeyPatch, directive: str, refused: bool
):
    def broken(*_args: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(
        "tokenpak.proxy.tokenpak_guard.tip_header.parse_and_strip_tip_header", broken
    )
    body = json.dumps(_request(directive + "Go on.")).encode()
    outcome = guard._unchecked_outcome(RuntimeError("bug"), {}, body)
    assert (outcome is not None) is refused
