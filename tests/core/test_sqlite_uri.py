"""Each reader opens the database that the path names, in each form of a Windows path."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from tokenpak import _paths
from tokenpak.telemetry._sqlite_uri import is_absent

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=["plain", "extended", "unc", "extended-unc"])
def folder(request, tmp_path):
    base = tmp_path / "data #1 100% é"
    base.mkdir()
    text = str(base)
    if request.param == "plain":
        return base
    if os.name != "nt":
        pytest.skip("Windows path forms")
    share = f"localhost\\{text[0]}${text[2:]}"
    spelled = {
        "extended": "\\\\?\\" + text,
        "unc": "\\\\" + share,
        "extended-unc": "\\\\?\\UNC\\" + share,
    }[request.param]
    if not os.path.exists(spelled):
        pytest.skip("the administrative share is not reachable")
    return Path(spelled)


def _seed(path, sql):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(sql)


def test_the_monitor_database_is_valid(folder, monkeypatch):
    path = folder / "monitor.db"
    _seed(path, "CREATE TABLE requests (timestamp, model); INSERT INTO requests VALUES (1, 'm')")
    monkeypatch.setenv("TOKENPAK_DB", str(path))
    assert _paths.monitor_db(mode="read") == path
    entry = _paths.monitor_db_candidates()[0]
    assert (entry["valid"], entry["rows"], entry["selected"]) == (True, 1, True)


def test_the_cleanup_reads_and_locks_the_database(folder):
    from tokenpak.core.runtime import _cleanup_plan as plan

    path = folder / "monitor.db"
    _seed(path, "CREATE TABLE requests (timestamp)")
    with closing(plan._open_to_read(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)
    with plan._maintenance_lock(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)


def test_the_companion_reads_the_spend(folder):
    from tokenpak.companion import _sqlite

    _seed(
        folder / "budget.db",
        "CREATE TABLE companion_costs (session_id, timestamp, model, estimated_cost, date, kind);"
        "INSERT INTO companion_costs VALUES ('s', 1, 'm', 2.5, '2026-01-02', 'actual')",
    )
    assert _sqlite.daily_spend_with_pending(folder / "budget.db", folder, "2026-01-02") == 2.5


def test_only_a_missing_file_is_absent(folder, monkeypatch):
    file = folder / "file"
    file.write_text("")
    assert not is_absent(folder) and not is_absent(file) and not is_absent(str(file))
    assert is_absent(folder / "missing") and is_absent(file / "in a file")
    monkeypatch.setattr(os, "stat", Mock(side_effect=PermissionError(13, "no")))
    assert not is_absent(folder / "missing")


def test_only_the_shared_function_writes_a_database_address():
    # ``Path.as_uri()`` makes addresses that SQLite reads as another file, or not at all.
    found = [
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / "tokenpak").rglob("*.py"))
        if "tokenpak_guard" not in path.parts
        and re.search(r"(?<!Path)\.as_uri\(\)", path.read_text(encoding="utf-8"))
    ]
    assert found == []
