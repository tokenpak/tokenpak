# SPDX-License-Identifier: Apache-2.0
"""Read-only inventory tests use only disposable, synthetic client homes."""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak import _repair_inventory as scan

MARKER = "private-test-marker"
RECORD = {
    "request_id": MARKER,
    "body_bytes": 13,
    "body_sha256": "9" * 64,
    "error_message": MARKER,
}
requires_snapshot = pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "deserialize"), reason="SQLite deserialize is unavailable"
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ("user-" + MARKER)
    root.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: root))
    monkeypatch.setenv("APPDATA", str(root / "AppData"))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    for name in scan._OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    return root


def _state(root):
    return {
        path.relative_to(root): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def _report(root):
    before = _state(root)
    report = scan.inventory()
    assert _state(root) == before
    serialized = json.dumps(report)
    assert MARKER not in serialized and "9" * 64 not in serialized
    assert str(root.name) not in serialized
    return report


def _guard(path, *, wal=False):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE pending_requests(status TEXT,expires_at REAL,raw_request_blob BLOB)"
        )
        db.executemany(
            "INSERT INTO pending_requests VALUES (?,?,?)",
            [
                (status, expires, gzip.compress(MARKER.encode()))
                for status, expires in [
                    ("consumed", 1),
                    ("retired", 1),
                    ("discarded", 1),
                    ("expired", 1),
                    ("transferred", 1),
                    ("pending", 1),
                    ("pending", 9999999999),
                ]
            ]
            + [("retired", 1, b"")],
        )
        db.execute("CREATE TABLE budget_reservations(status TEXT)")
        db.executemany(
            "INSERT INTO budget_reservations VALUES (?)",
            [(s,) for s in ("settled", "released", "expired", "active")],
        )
        for name in ("context_approvals", "expired_approval_uses"):
            db.execute(f"CREATE TABLE {name}(scope_key TEXT)")
            db.execute(f"INSERT INTO {name} VALUES (?)", (MARKER,))
        db.commit()


def test_empty_home_and_overrides_are_observed_without_creating_state(home, monkeypatch):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(home / MARKER))
    monkeypatch.setenv("TOKENPAK_HOME", "   ")
    report = _report(home)
    assert report["manual_checks"] == []
    assert report["storage"] == []
    assert "store_overrides_not_checked" in report["inventory_limits"]
    assert not list(home.iterdir())


def test_client_settings_are_presence_only_and_locations_are_distinct(home, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", " ~/selected ")
    for client in scan._CLIENTS.values():
        path = home / client
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(MARKER)
    for folder in (home / ".tpk", home / ".tokenpak", home / "selected"):
        (folder / "backups").mkdir(parents=True)
        (folder / "monitor.db").write_text(MARKER)
    monkeypatch.setattr(scan, "_read", lambda *args: pytest.fail("unexpected file read"))
    report = _report(home)
    assert report["manual_checks"] == list(scan._CLIENTS)
    assert [row["location"] for row in report["storage"]] == ["canonical", "legacy", "selected"]
    assert all(row["presence_only"] == ["backups", "monitor"] for row in report["storage"])
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tpk"))
    assert len(_report(home)["storage"]) == 2


@requires_snapshot
@pytest.mark.parametrize("wal", [False, True])
def test_counts_compressed_bodies_without_decompression_or_connecting_to_source(
    home, monkeypatch, wal
):
    folder = home / ".tpk"
    folder.mkdir()
    _guard(folder / "spend_guard.db", wal=wal)
    with closing(sqlite3.connect(folder / "execution_ledger.db")) as db:
        db.execute("CREATE TABLE execution_plans(status TEXT, request_id TEXT)")
        db.executemany(
            "INSERT INTO execution_plans VALUES (?,?)",
            [(s, MARKER) for s in ("completed", "in_flight", "failed")],
        )
        db.commit()
    connect = sqlite3.connect

    def memory_only(path, *args, **kwargs):
        assert path == ":memory:"
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", memory_only)
    monkeypatch.setattr(gzip, "decompress", lambda *a: pytest.fail("must not open the body"))
    (row,) = _report(home)["storage"]
    assert row["status"] == "observed"
    assert row["counts"] == {
        "holds": 8,
        "live_holds": 1,
        "hold_bodies": 7,
        "terminal_bodies": 6,
        "unknown_holds": 0,
        "approvals": 1,
        "approval_uses": 1,
        "reservations": 4,
        "unsettled_reservations": 2,
        "execution_plans": 3,
        "in_flight": 1,
        "failed_plans": 1,
    }


def test_recovery_records_are_counted_without_disclosing_contents(home, capsys):
    folder = home / ".tokenpak/recovery/upstream"
    folder.mkdir(parents=True)
    records = [
        dict(RECORD, body_preview_utf8=MARKER, body_utf8=MARKER),
        dict(RECORD, body_preview_utf8=MARKER),
        dict(RECORD),
        dict(RECORD, body_sha256="", body_bytes=0, body_preview_utf8=""),
    ]
    for i, record in enumerate(records):
        key = f"{MARKER}-{i}"
        (folder / f"{key}.json").write_text(json.dumps(dict(record, request_id=key)))
    (row,) = _report(home)["storage"]
    assert row["status"] == "observed"
    assert row["counts"] == {
        "recovery_records": 4,
        "recovery_previews": 2,
        "recovery_full_bodies": 1,
        "skipped_records": 0,
    }
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_never_reads_or_creates_side_files(home, monkeypatch, suffix):
    folder = home / ".tpk"
    folder.mkdir()
    _guard(folder / "spend_guard.db")
    (folder / ("spend_guard.db" + suffix)).write_text(MARKER)
    monkeypatch.setattr(scan, "_read", lambda *a: pytest.fail("snapshot was unsafe"))
    (row,) = _report(home)["storage"]
    assert row["status"] == "partial"
    assert row["counts"] == {"guard_side_files": 1}


def test_live_wal_writer_is_undisturbed(home, monkeypatch):
    folder = home / ".tpk"
    folder.mkdir()
    with closing(sqlite3.connect(folder / "spend_guard.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE context_approvals(scope_key TEXT)")
        db.execute("INSERT INTO context_approvals VALUES (?)", (MARKER,))
        # A live writer can lock the shared-memory file against ordinary reads
        # on Windows. Check only file metadata while the transaction is open.
        monkeypatch.setattr(scan, "_read", lambda *a: pytest.fail("live file opened"))

        def metadata():
            return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir()}

        before = metadata()
        (row,) = scan.inventory()["storage"]
        assert metadata() == before
        assert row["status"] == "partial" and row["counts"]["guard_side_files"] >= 1
        assert db.in_transaction
        db.rollback()
        assert db.execute("SELECT count(*) FROM context_approvals").fetchone() == (0,)


@pytest.mark.parametrize(
    "bad", ["corrupt", "view", "unsupported", "oversized", "changed", "hardlink"]
)
def test_ambiguous_guard_data_is_not_reported_as_an_empty_store(home, monkeypatch, bad):
    folder = home / ".tpk"
    folder.mkdir()
    path = folder / "spend_guard.db"
    if bad == "corrupt":
        path.write_text(MARKER)
    elif bad in ("view", "unsupported"):
        with closing(sqlite3.connect(path)) as db:
            if bad == "view":
                db.execute("CREATE VIEW context_approvals AS SELECT 1")
            else:
                db.execute("CREATE TABLE pending_requests (other TEXT)")
    else:
        _guard(path)
        if bad == "oversized":
            monkeypatch.setattr(scan, "_MAX_DATABASE", 100)
        elif bad == "changed":
            monkeypatch.setattr(scan, "_same", lambda *a: False)
        else:
            os.link(path, home / MARKER)
    (row,) = _report(home)["storage"]
    assert row["status"] == "partial" and not row["counts"]


def test_recovery_skips_ambiguous_unknown_and_hardlinked_files_and_bounds_search(home, monkeypatch):
    folder = home / ".tpk/recovery/upstream"
    folder.mkdir(parents=True)
    for i, body in enumerate(
        ["{}", "[]", "{", '{"x":1,"x":2}', json.dumps(RECORD), "x" * (scan._MAX_RECORD + 1)]
    ):
        (folder / f"case-{i}.json").write_text(body)
    (folder / "manual.txt").write_text(MARKER)
    linked = folder / f"{MARKER}.json"
    linked.write_text(json.dumps(RECORD))
    os.link(linked, home / "copy")
    (row,) = _report(home)["storage"]
    assert row["status"] == "partial"
    assert row["counts"]["skipped_records"] == 7
    assert row["counts"]["recovery_records"] == 0
    monkeypatch.setattr(scan, "_MAX_ENTRIES", 1)
    (row,) = _report(home)["storage"]
    assert "recovery_limit" in row["uncertainties"]


def test_indirect_parent_is_not_followed(home, monkeypatch):
    folder = home / ".tpk/recovery/upstream"
    folder.mkdir(parents=True)
    (folder / f"{MARKER}.json").write_text(json.dumps(RECORD))
    lstat = Path.lstat

    def changed(path):
        if path == folder.parent:
            return os.stat_result((0o120755, 1, 2, 1, 1, 1, 0, 0, 0, 0))
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", changed)
    monkeypatch.setattr(os, "scandir", lambda *a: pytest.fail("indirect directory followed"))
    (row,) = scan.inventory()["storage"]
    assert row["status"] == "partial" and not row["counts"]
