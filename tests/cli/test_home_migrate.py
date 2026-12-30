# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home migrate``: merge a split home, never touch the legacy tree."""

from __future__ import annotations

import argparse
import contextlib
import csv
import errno
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from codecs import BOM_UTF8
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _paths
from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_FAILURE
from tokenpak.core.config_loader import generate_default_yaml

JOURNAL = """
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, started_at REAL NOT NULL);
CREATE TABLE entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
    entry_type TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', content_hash TEXT);
"""


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    legacy = tmp_path / ".tokenpak"
    canonical = tmp_path / ".tpk"
    legacy.mkdir()
    return legacy, canonical


def tree_hash(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            out[str(p.relative_to(root)) + "/"] = ""
    return out


def run(apply=False, as_json=False):
    return cmd_home_migrate(argparse.Namespace(apply=apply, as_json=as_json))


def make_db(path: Path, ddl: str, rows: list[tuple[str, tuple]] = ()):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(ddl)
    for sql, params in rows:
        conn.execute(sql, params)
    conn.commit()
    conn.close()


def count(path: Path, table: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


E = "INSERT INTO entries (session_id, entry_type, content, content_hash) VALUES (?,?,?,?)"


@pytest.mark.parametrize("flags", [("--apply", "--dry-run"), ("--dry-run", "--apply")])
@pytest.mark.parametrize("existing_receipt", [False, True])
def test_cli_rejects_conflicting_modes(homes, monkeypatch, capsys, flags, existing_receipt):
    from tokenpak.cli import main

    legacy, canonical = homes
    canonical.mkdir()
    (legacy / "config.yaml").write_text("a: 1\nb: 2\n")
    (legacy / "requests.jsonl").write_text('{"i":1}\n')
    (canonical / "config.yaml").write_text("a: 1\n")
    if existing_receipt:
        _old_receipt(legacy, canonical, {"COPY": 1})
    before = tree_hash(legacy.parent)

    monkeypatch.setattr(sys, "argv", ["tokenpak", "home", "migrate", *flags])
    with pytest.raises(SystemExit) as error:
        main()

    assert tree_hash(legacy.parent) == before
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert f"argument {flags[1]}: not allowed with argument {flags[0]}" in message


@pytest.mark.parametrize(
    ("flags", "applied"), [((), False), (("--dry-run",), False), (("--apply",), True)]
)
def test_cli_migration_modes(homes, monkeypatch, capsys, flags, applied):
    from tokenpak.cli import main

    legacy, canonical = homes
    source = legacy / "config.yaml"
    source.write_bytes(b"a: 1\n")
    before = tree_hash(legacy.parent)

    monkeypatch.setattr(sys, "argv", ["tokenpak", "home", "migrate", "--json", *flags])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is applied
    if applied:
        assert source.read_bytes() == (canonical / source.name).read_bytes() == b"a: 1\n"
        assert (canonical / "home-migrated.json").is_file()
    else:
        assert tree_hash(legacy.parent) == before


def test_dry_run_changes_nothing(homes, capsys):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    make_db(legacy / "companion" / "journal.db", JOURNAL, [(E, ("s", "t", "x", "h1"))])
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 2\n")
    before = (tree_hash(legacy), tree_hash(canonical))
    assert run() == 0
    assert (tree_hash(legacy), tree_hash(canonical)) == before
    out = capsys.readouterr().out
    assert "dry run" in out and "--apply" in out
    assert "CONFLICT" in out and "COPY" in out


def _assert_private_mode(path, expected):
    mode = stat.S_IMODE(path.stat().st_mode)
    if os.name == "nt":
        # Windows chmod only controls the read-only attribute.
        assert mode & stat.S_IWRITE == expected & stat.S_IWRITE
    else:
        assert mode == expected


def test_copy_into_empty_canonical_private_dirs(homes):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    make_db(legacy / "companion" / "journal.db", JOURNAL, [(E, ("s", "t", "x", "h1"))])
    assert run(apply=True) == 0
    assert (canonical / "config.yaml").read_text() == "a: 1\n"
    assert count(canonical / "companion" / "journal.db", "entries") == 1
    _assert_private_mode(canonical / "companion", 0o700)


def test_the_footer_settings_move_but_do_not_make_a_home(homes):
    """The file alone must not hide a home that still has its data in the old place."""
    legacy, canonical = homes
    canonical.mkdir()
    (canonical / "footer.json").write_text('{"preset": "minimal"}')
    (legacy / "config.yaml").write_text("mode: hybrid\n")
    assert _paths.home() == legacy
    (canonical / "footer.json").unlink()
    (legacy / "footer.json").write_text('{"preset": "all"}')
    assert run(apply=True) == 0
    assert (canonical / "footer.json").read_text() == '{"preset": "all"}'


def test_journal_merge_dedupes_by_content_hash_not_id(homes):
    legacy, canonical = homes
    make_db(
        legacy / "companion" / "journal.db",
        JOURNAL,
        [(E, ("s", "t", "same", "h1")), (E, ("s", "t", "only-legacy", "h2"))],
    )
    make_db(
        canonical / "companion" / "journal.db",
        JOURNAL,
        [(E, ("s", "t", "same", "h1")), (E, ("s", "t", "only-canon", "h3"))],
    )
    assert run(apply=True) == 0
    db = canonical / "companion" / "journal.db"
    assert count(db, "entries") == 3  # h1 once, h2 added, h3 kept; ids collided
    conn = sqlite3.connect(db)
    hashes = sorted(r[0] for r in conn.execute("SELECT content_hash FROM entries"))
    conn.close()
    assert hashes == ["h1", "h2", "h3"]
    # backup of the modified target exists
    backups = list((canonical / "backups").glob("home-migrate-*/companion/journal.db"))
    assert len(backups) == 1 and count(backups[0], "entries") == 2


def test_ledger_merge_by_primary_key(homes):
    legacy, canonical = homes
    ddl = "CREATE TABLE ledger (k TEXT PRIMARY KEY, v INTEGER);"
    ins = "INSERT INTO ledger VALUES (?,?)"
    make_db(legacy / "execution_ledger.db", ddl, [(ins, ("a", 1)), (ins, ("b", 2))])
    make_db(canonical / "execution_ledger.db", ddl, [(ins, ("a", 99)), (ins, ("c", 3))])
    assert run(apply=True) == 0
    conn = sqlite3.connect(canonical / "execution_ledger.db")
    rows = dict(conn.execute("SELECT k, v FROM ledger").fetchall())
    conn.close()
    assert rows == {"a": 99, "b": 2, "c": 3}  # canonical wins on a key clash


def test_schema_mismatch_is_conflict_and_not_copied(homes, capsys):
    legacy, canonical = homes
    make_db(
        legacy / "monitor.db",
        "CREATE TABLE t (a TEXT PRIMARY KEY);",
        [("INSERT INTO t VALUES ('x')", ())],
    )
    make_db(canonical / "monitor.db", "CREATE TABLE t (a TEXT PRIMARY KEY, b TEXT);")
    assert run(apply=True) == EXIT_FAILURE
    assert count(canonical / "monitor.db", "t") == 0
    assert "CONFLICT" in capsys.readouterr().out


def test_json_conflict_keeps_canonical_and_writes_legacy_copy(homes):
    legacy, canonical = homes
    (legacy / "fleet.yaml").write_text("who: legacy\n")
    (legacy / "pinned_blocks.json").write_text('{"a": 1}')
    canonical.mkdir()
    (canonical / "fleet.yaml").write_text("who: canonical\n")
    (canonical / "pinned_blocks.json").write_text('{\n "a": 1\n}')  # same content, other format
    assert run(apply=True) == EXIT_FAILURE  # fleet.yaml is left for the user to review
    assert (canonical / "fleet.yaml").read_text() == "who: canonical\n"
    assert (canonical / "fleet.yaml.legacy").read_text() == "who: legacy\n"
    assert not (canonical / "pinned_blocks.json.legacy").exists()


@pytest.mark.parametrize("container", ["array", "object"])
@pytest.mark.parametrize("deep_home", ["legacy", "canonical"])
@pytest.mark.parametrize("apply", [False, True])
def test_json_comparison_preserves_deep_documents(homes, capsys, container, deep_home, apply):
    legacy, canonical = homes
    canonical.mkdir()
    opening, closing = (b"[", b"]") if container == "array" else (b'{"a":', b"}")
    deep = opening * 100_000 + b"0" + closing * 100_000
    source = legacy / "pinned_blocks.json"
    target = canonical / source.name
    source.write_bytes(deep if deep_home == "legacy" else b"{}")
    target.write_bytes(deep if deep_home == "canonical" else b"{}")
    before = tree_hash(legacy), tree_hash(canonical)
    modes = source.stat().st_mode, target.stat().st_mode

    assert run(apply=apply, as_json=True) == (EXIT_FAILURE if apply else 0)

    report = json.loads(capsys.readouterr().out)
    assert [(item["path"], item["action"]) for item in report["items"]] == [
        (source.name, "CONFLICT")
    ]
    assert tree_hash(legacy) == before[0]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == before[1][target.name]
    assert (source.stat().st_mode, target.stat().st_mode) == modes
    if apply:
        assert target.with_name(target.name + ".legacy").read_bytes() == source.read_bytes()
        assert json.loads((canonical / "home-migrated.json").read_text())["status"] != "complete"
    else:
        assert tree_hash(canonical) == before[1]


def test_license_rules_and_mode(homes):
    legacy, canonical = homes
    (legacy / "license.json").write_text('{"k": "legacy"}')
    os.chmod(legacy / "license.json", 0o644)
    assert run(apply=True) == 0
    _assert_private_mode(canonical / "license.json", 0o600)
    # canonical wins when both exist and differ
    (legacy / "license.json").write_text('{"k": "newer-legacy"}')
    assert run(apply=True) == 0
    assert json.loads((canonical / "license.json").read_text()) == {"k": "legacy"}
    assert not (canonical / "license.json.legacy").exists()


def test_non_state_entries_untouched_and_listed(homes, capsys):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    (legacy / "codex-sessions").mkdir()
    (legacy / "codex-sessions" / "big.bin").write_bytes(b"x" * 10)
    (legacy / "license-server.env").write_text("SECRET=1")
    assert run(apply=True) == 0
    out = capsys.readouterr().out
    assert "codex-sessions" in out and "license-server.env" in out
    assert "not TokenPak state" in out
    assert not (canonical / "codex-sessions").exists()
    assert not (canonical / "license-server.env").exists()


def test_refuses_when_busy_and_changes_nothing(homes, monkeypatch, capsys):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    monkeypatch.setattr(
        home_migrate, "busy_reasons", lambda *a, **k: ["a companion session is active"]
    )
    assert run(apply=True) == EXIT_BUSY
    assert not canonical.exists()
    assert "Nothing was changed" in capsys.readouterr().err


def test_locked_target_db_is_busy(homes, monkeypatch):
    legacy, canonical = homes
    ddl = "CREATE TABLE t (a TEXT PRIMARY KEY);"
    make_db(legacy / "monitor.db", ddl, [("INSERT INTO t VALUES ('x')", ())])
    make_db(canonical / "monitor.db", ddl)
    monkeypatch.undo() if False else None
    # Use the real gate for locks only: no proxy, no open-file scan.
    from tokenpak.cli.commands import update_apply

    monkeypatch.setattr(update_apply, "idle_gate", lambda **k: (None, {}))
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    holder = sqlite3.connect(canonical / "monitor.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert run(apply=True) == EXIT_BUSY
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert count(canonical / "monitor.db", "t") == 0


_real_busy_reasons = home_migrate.busy_reasons


@pytest.mark.parametrize("probe", ["idle", "active", "denied", "active-and-denied"])
def test_dry_run_and_doctor_report_migration_idle_check(homes, monkeypatch, capsys, probe):
    from tokenpak.cli.commands import update_apply
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    database = canonical / "monitor.db"
    make_db(database, "CREATE TABLE requests (id INTEGER)")
    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    monkeypatch.setattr(
        update_apply, "busy_reason", lambda: "recent request" if "active" in probe else None
    )
    check_no_writer = home_migrate._check_no_writer

    def check(path):
        if path == database and "denied" in probe:
            raise PermissionError("write lock probe denied")
        check_no_writer(path)

    # The dry run and Doctor read locks without opening a database.
    monkeypatch.setattr(home_migrate, "_check_no_writer", check)
    monkeypatch.setattr(home_migrate, "_check_unlocked", None)
    before = tree_hash(legacy.parent)
    assert run(as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "planned" and report["items"]
    assert report["busy"] == (["the proxy is in use (recent request)"] if "active" in probe else [])
    assert report.get("idle_check_error") == (
        f"{database}: write lock probe denied" if probe == "denied" else None
    )
    assert run() == 0
    output = capsys.readouterr().out
    assert ("idle check could not complete" in output) == (probe == "denied")
    assert ("the proxy is in use" in output) == ("active" in probe)
    if probe == "denied":
        assert f"{database}: write lock probe denied" in output

    row = _doctor_row(capsys, "home_migration_idle")
    run_doctor()
    output = capsys.readouterr().out
    if probe == "idle":
        assert row is None
    else:
        assert row["status"] == "warn"
        expected = (
            f"idle check could not complete: {database}: write lock probe denied"
            if probe == "denied"
            else "TokenPak is in use: the proxy is in use (recent request)"
        )
        assert expected in row["message"]
        assert expected in output
    assert tree_hash(legacy.parent) == before


def test_idempotent_rerun_and_legacy_byte_identical(homes, capsys):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    (legacy / "requests.jsonl").write_text('{"i":1}\n{"i":2}\n')
    make_db(
        legacy / "companion" / "journal.db",
        JOURNAL,
        [(E, ("s", "t", "x", "h1")), (E, ("s", "t", "n", None))],
    )
    canonical.mkdir()
    (canonical / "requests.jsonl").write_text('{"i":2}\n{"i":3}\n')
    make_db(canonical / "companion" / "journal.db", JOURNAL, [(E, ("s", "t", "y", "h9"))])
    before = tree_hash(legacy)
    assert run(apply=True) == 0
    assert tree_hash(legacy) == before
    assert (canonical / "requests.jsonl").read_text().splitlines() == [
        '{"i":2}',
        '{"i":3}',
        '{"i":1}',
    ]
    snapshot = tree_hash(canonical / "companion"), (canonical / "requests.jsonl").read_text()
    capsys.readouterr()
    assert run(apply=True, as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert all(i["action"] in ("SKIP-identical",) for i in report["items"]), report["items"]
    assert all(i["rows"] == 0 for i in report["items"])
    assert (
        tree_hash(canonical / "companion"),
        (canonical / "requests.jsonl").read_text(),
    ) == snapshot
    assert tree_hash(legacy) == before


@pytest.mark.parametrize(
    ("original", "separator", "newline"),
    [
        pytest.param(b'{"i":1}\n{"i":3}\n', b"", b"\n", id="lf"),
        pytest.param(b'{"i":1}\n{"i":3}', b"\n", b"\n", id="lf-unterminated"),
        pytest.param(b'{"i":1}\r\n{"i":3}\r\n', b"", b"\r\n", id="crlf"),
        pytest.param(b'{"i":1}\r\n{"i":3}', b"\r\n", b"\r\n", id="crlf-unterminated"),
        pytest.param(b'{"i":1}\r{"i":3}\r', b"", b"\r", id="cr"),
        pytest.param(b'{"i":1}\r{"i":3}', b"\r", b"\r", id="cr-unterminated"),
        pytest.param(b'{"i":1}\r\n{"i":3}\n', b"", b"\r\n", id="mixed-crlf-first"),
        pytest.param(b'{"i":1}\n{"i":3}\r\n', b"", b"\n", id="mixed-lf-first"),
        pytest.param(b'{"i":1}', b"\n", b"\n", id="no-separator"),
        pytest.param(b"", b"", b"\n", id="empty"),
    ],
)
def test_jsonl_merge_preserves_line_endings(homes, original, separator, newline):
    legacy, canonical = homes
    canonical.mkdir()
    target = canonical / "requests.jsonl"
    source = legacy / target.name
    target.write_bytes(original)
    legacy_bytes = original + separator + b'{"i":2}\n{"i":4}\n'
    source.write_bytes(legacy_bytes)

    assert run() == 0
    assert target.read_bytes() == original
    assert not (canonical / "backups").exists()

    assert run(apply=True) == 0
    backups = list(canonical.glob("backups/home-migrate-*/requests.jsonl"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original
    expected = original + separator + newline.join((b'{"i":2}', b'{"i":4}', b""))
    assert target.read_bytes() == expected
    assert run(apply=True) == 0
    assert target.read_bytes() == expected
    assert list(canonical.glob("backups/home-migrate-*/requests.jsonl")) == backups
    assert backups[0].read_bytes() == original
    assert source.read_bytes() == legacy_bytes


@pytest.mark.parametrize(
    ("original", "legacy_text", "appended"),
    [
        pytest.param(
            '{"s":"a\u2028z"}\n',
            '{"s":"a\u2028z"}\n{"s":"a\u2028y"}\n',
            '{"s":"a\u2028y"}\n',
            id="unicode-line-separator",
        ),
        pytest.param(
            '{"s":"a\u0085z"}\n',
            '{"s":"a\u0085z"}\n{"s":"a\u0085y"}\n',
            '{"s":"a\u0085y"}\n',
            id="unicode-next-line",
        ),
        pytest.param('\ufeff{"i":1}\n', '{"i":1}\n{"i":2}\n', '{"i":2}\n', id="canonical-bom"),
        pytest.param(
            '{"i":1}\n', '\ufeff{"i":1}\n{"i":2}\n', '{"i":2}\n', id="legacy-bom-duplicate"
        ),
        pytest.param(
            '{"i":1}\n', '\ufeff{"s":"\ufeff"}\n', '{"s":"\ufeff"}\n', id="legacy-bom-new"
        ),
        pytest.param(
            '{"i":1} \t\r\n', '{"i":1}\n{"i":2}\n', '{"i":2}\r\n', id="canonical-trailing-space"
        ),
        pytest.param(
            '{"i":1}\n', '{"i":1} \t\n{"i":2} \t\n', '{"i":2} \t\n', id="legacy-trailing-space"
        ),
        pytest.param('{"i":1}\n', '\ufeff{"i":1}\t\n', "", id="duplicate-only"),
        pytest.param(
            '{"i":1}\n',
            ' {"i":1}\n{"i": 1}\n{"i": 1}\n',
            ' {"i":1}\n{"i": 1}\n{"i": 1}\n',
            id="other-whitespace-and-legacy-multiplicity",
        ),
    ],
)
def test_jsonl_merge_preserves_physical_records(homes, original, legacy_text, appended):
    legacy, canonical = homes
    canonical.mkdir()
    target = canonical / "requests.jsonl"
    source = legacy / target.name
    original_bytes = original.encode("utf-8")
    legacy_bytes = legacy_text.encode("utf-8")
    target.write_bytes(original_bytes)
    source.write_bytes(legacy_bytes)

    assert run() == 0
    assert target.read_bytes() == original_bytes
    assert not (canonical / "backups").exists()

    expected_text = original + appended
    expected = expected_text.encode("utf-8")
    for _ in range(2):
        assert run(apply=True) == 0
        actual = target.read_bytes()
        assert actual.startswith(original_bytes)
        assert source.read_bytes() == legacy_bytes
        backups = list(canonical.glob("backups/home-migrate-*/requests.jsonl"))
        assert [backup.read_bytes() for backup in backups] == ([original_bytes] if appended else [])
        records = [json.loads(line) for line in actual.decode("utf-8-sig").split("\n") if line]
        assert records == [
            json.loads(line) for line in expected_text.removeprefix("\ufeff").split("\n") if line
        ]
        assert actual == expected


@pytest.mark.parametrize(
    ("original", "separator"),
    [
        pytest.param(b"", b"", id="empty"),
        pytest.param(BOM_UTF8, b"", id="bom-only"),
        pytest.param(b'{"i":0}', b"\n", id="unterminated"),
        pytest.param(BOM_UTF8 + b'{"i":0}', b"\n", id="bom-and-unterminated"),
    ],
)
@pytest.mark.parametrize(
    "legacy_prefix", [pytest.param(b"", id="plain-legacy"), pytest.param(BOM_UTF8, id="bom-legacy")]
)
def test_jsonl_merge_preserves_bom_prefix(homes, original, separator, legacy_prefix):
    legacy, canonical = homes
    canonical.mkdir()
    target = canonical / "requests.jsonl"
    source = legacy / target.name
    record = b'{"i":1}\n'
    target.write_bytes(original)
    source.write_bytes(legacy_prefix + record)

    assert run() == 0
    assert target.read_bytes() == original
    assert not (canonical / "backups").exists()

    for _ in range(2):
        assert run(apply=True) == 0
        actual = target.read_bytes()
        backups = list(canonical.glob("backups/home-migrate-*/requests.jsonl"))
        assert [backup.read_bytes() for backup in backups] == [original]
        assert source.read_bytes() == legacy_prefix + record
        *lines, terminator = actual.decode("utf-8-sig").split("\n")
        assert terminator == ""
        expected_rows = [{"i": 0}, {"i": 1}] if separator else [{"i": 1}]
        assert [json.loads(line) for line in lines] == expected_rows
        assert actual == original + separator + record


def test_jsonl_merge_preserves_opaque_lines(homes):
    legacy, canonical = homes
    canonical.mkdir()
    target = canonical / "requests.jsonl"
    target.write_bytes(b'{"i":1}\n\n')
    (legacy / target.name).write_bytes(b'{"i":1}\n \n\t\ninvalid\xff\n')

    assert run(apply=True) == 0
    assert target.read_bytes() == b'{"i":1}\n\n \n\t\ninvalid\xef\xbf\xbd\n'
    assert run(apply=True) == 0
    assert target.read_bytes() == b'{"i":1}\n\n \n\t\ninvalid\xef\xbf\xbd\n'


def test_wal_db_with_uncheckpointed_rows_is_merged(homes):
    legacy, canonical = homes
    path = legacy / "companion" / "journal.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(JOURNAL)
    conn.execute(E, ("s", "t", "in-wal", "hw"))
    conn.commit()
    try:
        wal = Path(str(path) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        before = tree_hash(legacy)
        assert run(apply=True) == 0
        assert tree_hash(legacy) == before
    finally:
        conn.close()
    assert count(canonical / "companion" / "journal.db", "entries") == 1


def test_refuses_with_tokenpak_home_set(homes, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_HOME", "/nonexistent-elsewhere")
    assert run(apply=True) == EXIT_FAILURE
    assert "TOKENPAK_HOME" in capsys.readouterr().err


def test_no_legacy_home_is_nothing_to_migrate(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert run(apply=True) == 0
    assert "Nothing to migrate" in capsys.readouterr().out


def test_runtime_and_logs_are_skipped(homes):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    (legacy / "watchdog.log").write_text("noise")
    (legacy / "proxy.pid").write_text("123")
    (legacy / "pro").mkdir()
    (legacy / "pro" / "daemon.sock-info").write_text("{}")
    (legacy / "pro" / "plan.json").write_text("{}")
    assert run(apply=True) == 0
    assert not (canonical / "watchdog.log").exists()
    assert not (canonical / "proxy.pid").exists()
    assert not (canonical / "pro" / "daemon.sock-info").exists()
    assert (canonical / "pro" / "plan.json").exists()


def test_product_state_registry_covers_ledgers():
    from tokenpak import _paths

    names = _paths.product_state_names()
    for n in (
        "execution_ledger.db",
        "routing_ledger.db",
        "monitor.db",
        "cost.db",
        "companion",
        "pro",
    ):
        assert n in names
    assert "codex-sessions" not in names


def test_doctor_reports_split_home(homes):
    from tokenpak import _paths

    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    assert not _paths.is_split_home()
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 2\n")
    assert _paths.is_split_home()


def _items(capsys):
    run(apply=False, as_json=True)
    return {i["path"]: i for i in json.loads(capsys.readouterr().out)["items"]}


def test_symlink_is_recreated_not_followed(homes, tmp_path, capsys):
    legacy, canonical = homes
    live = tmp_path / "elsewhere" / "live-monitor.db"
    make_db(
        live,
        "CREATE TABLE requests (a TEXT PRIMARY KEY);",
        [("INSERT INTO requests VALUES ('x')", ())],
    )
    _make_symlink(legacy / "monitor.db", live)
    before = (tree_hash(live.parent), _readlink(legacy / "monitor.db"))
    items = _items(capsys)
    assert items["monitor.db"]["action"] == "LINK"
    assert not canonical.exists()  # dry run
    assert run(apply=True) == 0
    link = canonical / "monitor.db"
    assert link.is_symlink() and _readlink(link) == str(live)
    assert (
        tree_hash(live.parent),
        _readlink(legacy / "monitor.db"),
    ) == before  # nothing read through
    capsys.readouterr()
    items = _items(capsys)
    assert items["monitor.db"]["action"] == "SKIP-identical"


def test_symlink_conflict_with_different_entry(homes, tmp_path, capsys):
    legacy, canonical = homes
    _make_symlink(legacy / "monitor.db", tmp_path / "a.db")
    canonical.mkdir()
    _make_symlink(canonical / "monitor.db", tmp_path / "b.db")
    _make_symlink(legacy / "telemetry.db", tmp_path / "a.db")
    (canonical / "telemetry.db").write_bytes(b"plain file")
    items = _items(capsys)
    assert items["monitor.db"]["action"] == "CONFLICT"
    assert items["telemetry.db"]["action"] == "CONFLICT"
    assert run(apply=True) == EXIT_FAILURE
    assert _readlink(canonical / "monitor.db") == str(tmp_path / "b.db")
    assert (canonical / "telemetry.db").read_bytes() == b"plain file"


def test_relative_symlink_inside_home_stays_relative(homes, capsys):
    legacy, canonical = homes
    cap = legacy / "companion" / "capsules"
    cap.mkdir(parents=True)
    (cap / "abc.md").write_text("capsule")
    _make_symlink(cap / "active.md", "abc.md")
    assert run(apply=True) == 0
    link = canonical / "companion" / "capsules" / "active.md"
    assert _readlink(link) == "abc.md"
    assert link.resolve() == (canonical / "companion" / "capsules" / "abc.md").resolve()
    assert "stays inside the home" in capsys.readouterr().out
    items = _items(capsys)
    assert items["companion/capsules/active.md"]["action"] == "SKIP-identical"


def test_relative_symlink_escaping_home_becomes_absolute(homes, tmp_path):
    legacy, canonical = homes
    (tmp_path / "outside.db").write_bytes(b"x")
    _make_symlink(legacy / "monitor.db", "../outside.db")
    assert run(apply=True) == 0
    assert _readlink(canonical / "monitor.db") == str(tmp_path / "outside.db")


FTS = """
CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT);
CREATE VIRTUAL TABLE docs_fts USING fts5(body);
"""


def _fts_db(path: Path, bodies: list[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(FTS)
    for b in bodies:
        conn.execute("INSERT INTO docs (body) VALUES (?)", (b,))
        conn.execute("INSERT INTO docs_fts (body) VALUES (?)", (b,))
    conn.commit()
    conn.close()


def test_virtual_table_db_copies_then_rerun_is_identical(homes, capsys):
    legacy, canonical = homes
    _fts_db(legacy / "companion" / "recall.db", ["alpha", "beta"])
    assert run(apply=True) == 0
    capsys.readouterr()
    items = _items(capsys)
    assert items["companion/recall.db"]["action"] == "SKIP-identical"
    assert run(apply=True) == 0
    assert not (canonical / "companion" / "recall.db.legacy").exists()


def test_virtual_table_db_diverged_keeps_canonical_and_writes_legacy(homes, capsys):
    legacy, canonical = homes
    _fts_db(legacy / "companion" / "recall.db", ["alpha", "beta"])
    _fts_db(canonical / "companion" / "recall.db", ["alpha", "gamma"])
    before = tree_hash(legacy)
    items = _items(capsys)
    assert items["companion/recall.db"]["action"] == "CONFLICT"
    assert not (canonical / "companion" / "recall.db.legacy").exists()  # dry run
    assert run(apply=True) == EXIT_FAILURE
    assert tree_hash(legacy) == before
    assert count(canonical / "companion" / "recall.db", "docs") == 2
    side = canonical / "companion" / "recall.db.legacy"
    conn = sqlite3.connect(side)
    assert sorted(r[0] for r in conn.execute("SELECT body FROM docs")) == ["alpha", "beta"]
    conn.close()
    capsys.readouterr()
    assert run(apply=True) == EXIT_FAILURE  # still unresolved; legacy copy not rewritten


def _boundary(capsys):
    from tokenpak.cli.commands.doctor import run_doctor

    run_doctor(output_json=True)
    out = capsys.readouterr().out
    data = json.loads(out[out.index("{") :])
    checks = data["checks"]
    rows = checks.values() if isinstance(checks, dict) else checks
    return next(
        c
        for c in rows
        if c.get("name") == "home_boundary" or "boundary" in str(c.get("message", ""))
    )


def _split_fixture(legacy, canonical):
    """Both homes hold state and nothing conflicts, so an apply finishes cleanly."""
    (legacy / "config.yaml").write_text("a: 1\n")
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 1\n")


def test_receipt_written_only_on_successful_apply(homes, monkeypatch):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run() == 0  # dry run
    assert not _paths.migration_receipt_path().exists()
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: ["busy"])
    assert run(apply=True) == EXIT_BUSY
    assert not _paths.migration_receipt_path().exists()
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    assert run(apply=True) == 0
    receipt = _paths.read_migration_receipt()
    assert receipt and receipt["source"] == str(legacy) and receipt["summary"]
    assert receipt["status"] == "complete" and receipt["unresolved"] == []
    _assert_private_mode(_paths.migration_receipt_path(), 0o600)
    assert _paths.is_migrated_home() and _paths.is_split_home()


def test_doctor_split_then_migrated_info_then_newer_legacy_warning(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    row = _boundary(capsys)
    assert row["status"] == "warn" and "split home" in row["message"]
    assert run(apply=True) == 0
    capsys.readouterr()
    row = _boundary(capsys)
    assert row["status"] == "pass" and "migrated on" in row["message"]
    future = os.path.getmtime(canonical / "home-migrated.json") + 100
    os.utime(legacy / "config.yaml", (future, future))
    row = _boundary(capsys)
    assert row["status"] == "warn" and "after migration" in row["message"]
    assert "tokenpak home migrate" in row.get("detail", "")


@pytest.mark.parametrize(("later_ns", "expected"), [(0, "pass"), (4_000_000, "warn")])
def test_doctor_compares_new_receipt_to_same_and_later_filesystem_ticks(
    homes, capsys, monkeypatch, later_ns, expected
):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    tick = 1_700_000_000_990_000_100
    # The clock used for filesystem mtimes can lag time.time_ns() on Linux.
    monkeypatch.setattr(home_migrate.time, "time_ns", lambda: tick + 17_600_000)
    monkeypatch.setattr(
        home_migrate, "fstat", lambda fd: SimpleNamespace(st_mtime_ns=tick), raising=False
    )
    assert run(apply=True) == 0

    config = legacy / "config.yaml"
    config.write_text("a: 1\nb: 2\n", encoding="utf-8")
    mtime_ns = tick + later_ns
    os.utime(config, ns=(mtime_ns, mtime_ns))
    assert config.stat().st_mtime_ns == mtime_ns
    row = _boundary_row(capsys)
    assert row["status"] == expected, row
    assert (_doctor_row(capsys, "home_config") is not None) == (expected == "warn")
    receipt = _paths.read_migration_receipt(preserve_decimal_text=True)
    assert receipt["migrated_at_utc"] == "2023-11-14T22:13:21Z"
    assert Decimal(receipt["epoch"]) == Decimal("1700000000.990000100")


def _config_fixture(legacy, canonical, legacy_text, canonical_text):
    (legacy / "config.yaml").write_text(legacy_text)
    canonical.mkdir()
    (canonical / "config.yaml").write_text(canonical_text)


def test_config_merge_adds_legacy_only_sections_and_keeps_comments(homes, capsys):
    import yaml

    legacy, canonical = homes
    _config_fixture(
        legacy,
        canonical,
        "port: 1\nspend_guard:\n  enabled: true\n  warn_tokens: 5\nproxy:\n  mode: hybrid\n",
        "# mine\nport: 2\n",
    )
    item = _items(capsys)["config.yaml"]
    assert item["action"] == "MERGE" and "2 settings added: spend_guard, proxy" in item["detail"]
    assert "canonical kept for port" in item["detail"]
    assert run(apply=True) == EXIT_FAILURE  # the differing port is still for the user to settle
    text = (canonical / "config.yaml").read_text()
    assert text.startswith("# mine\nport: 2\n")
    data = yaml.safe_load(text)
    assert data["port"] == 2 and data["spend_guard"]["warn_tokens"] == 5
    assert data["proxy"] == {"mode": "hybrid"}
    assert (canonical / "config.yaml.legacy").read_text() == (legacy / "config.yaml").read_text()
    backups = list((canonical / "backups").rglob("config.yaml"))
    assert [b.read_text() for b in backups] == ["# mine\nport: 2\n"]
    capsys.readouterr()
    assert _items(capsys)["config.yaml"]["action"] == "CONFLICT"  # only the differing value left


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("terminated", [True, False], ids=["terminated", "unterminated"])
@pytest.mark.parametrize("nested", [False, True], ids=["append", "rewrite"])
def test_config_merge_preserves_line_endings(homes, newline, terminated, nested):
    """Regression: merging legacy YAML must not translate canonical line endings."""
    import yaml

    legacy, canonical = homes
    canonical.mkdir()
    lines = [b"# caf\xc3\xa9", b"base: 1"]
    old = b"base: 1\nadded: |\n  first\n  second\n"
    expected = {"base": 1, "added": "first\nsecond\n"}
    if nested:
        lines = [b"# caf\xc3\xa9", b"section:", b"  base: 1"]
        old = b"section:\n  base: 1\n  added: |\n    first\n    second\n"
        expected = {"section": expected}
    original = newline.join(lines) + (newline if terminated else b"")
    dest = canonical / "config.yaml"
    dest.write_bytes(original)
    (legacy / "config.yaml").write_bytes(old)
    before = tree_hash(legacy), tree_hash(canonical)
    assert run() == 0
    assert (tree_hash(legacy), tree_hash(canonical)) == before
    assert run(apply=True) == 0
    backups = list((canonical / "backups").rglob("config.yaml"))
    assert [p.read_bytes() for p in backups] == [original]
    assert (legacy / "config.yaml").read_bytes() == old
    merged = dest.read_bytes()
    assert yaml.safe_load(merged) == expected
    remainder = merged.replace(newline, b"")
    assert b"\n" not in remainder and b"\r" not in remainder
    assert merged.endswith(newline)
    if not nested:
        assert merged.startswith(original + (b"" if terminated else newline))
    assert run(apply=True) == 0
    assert dest.read_bytes() == merged
    assert [p.read_bytes() for p in backups] == [original]


@pytest.mark.parametrize(
    ("original", "appended", "existing"),
    [
        pytest.param(b"base: 1", b"\nadded: 2\n", {"base": 1}, id="no-line-break"),
        pytest.param(b"", b"added: 2\n", {}, id="empty"),
        pytest.param(b"# first\r\nbase: 1\n", b"added: 2\r\n", {"base": 1}, id="first-not-last"),
        pytest.param(
            b"# first\n# second\r\n# third\r\n# fourth\r\nbase: 1\n",
            b"added: 2\n",
            {"base": 1},
            id="first-not-majority",
        ),
        pytest.param(b"# first\nbase: 1\r", b"added: 2\n", {"base": 1}, id="mixed-ending-in-cr"),
        pytest.param(b"# first\rbase: 1\r", b"added: 2\r", {"base": 1}, id="all-cr"),
        pytest.param(
            b"# first\r\n# second\nbase: 1",
            b"\r\nadded: 2\r\n",
            {"base": 1},
            id="unterminated-mixed",
        ),
    ],
)
def test_config_merge_append_preserves_original_bytes(
    homes, monkeypatch, capsys, original, appended, existing
):
    """Keep mixed endings intact and use the first ending, or LF, for new lines."""
    from tokenpak.core import config_loader

    legacy, canonical = homes
    canonical.mkdir()
    dest = canonical / "config.yaml"
    dest.write_bytes(original)
    (legacy / "config.yaml").write_bytes(b"added: 2\n")
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)

    # Give default text writes Windows newline translation on every host.
    # Binary opens and all reads still go through the real filesystem.
    real_open = Path.open

    def open_with_windows_newlines(
        path, mode="r", buffering=-1, encoding=None, errors=None, newline=None
    ):
        if path.is_relative_to(canonical) and "b" not in mode and "w" in mode and newline is None:
            newline = "\r\n"
        return real_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", open_with_windows_newlines)

    before = tree_hash(legacy), tree_hash(canonical)
    assert run(as_json=True) == 0
    [plan] = json.loads(capsys.readouterr().out)["items"]
    assert plan == {
        "path": "config.yaml",
        "action": "MERGE",
        "detail": "1 setting added: added",
        "rows": 1,
    }
    assert (tree_hash(legacy), tree_hash(canonical)) == before

    row = _doctor_row(capsys, "home_config")
    assert row and row["status"] == "warn"
    assert "added." in row["detail"]
    assert "If the plan confirms the merge, run `tokenpak home migrate --apply`." in row["detail"]
    assert (tree_hash(legacy), tree_hash(canonical)) == before

    assert run(apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["items"] == [plan]
    assert dest.read_bytes() == original + appended
    assert config_loader.config_read_path() == dest
    # Doctor can populate the process cache. Read as a fresh runtime would.
    monkeypatch.setattr(config_loader, "_config", None)
    assert config_loader.load_config() == {**existing, "added": 2}
    backups = list((canonical / "backups").rglob("config.yaml"))
    assert [p.read_bytes() for p in backups] == [original]
    assert tree_hash(legacy) == before[0]


def test_config_merge_nested_keeps_canonical_values(homes, capsys):
    import yaml

    legacy, canonical = homes
    _config_fixture(
        legacy,
        canonical,
        "pro:\n  multipak:\n    enabled: false\n  daemon:\n    port: 9\n",
        "pro:\n  multipak:\n    enabled: true\n",
    )
    assert run(apply=True) == EXIT_FAILURE
    data = yaml.safe_load((canonical / "config.yaml").read_text())
    assert data == {"pro": {"multipak": {"enabled": True}, "daemon": {"port": 9}}}
    capsys.readouterr()
    assert _items(capsys)["config.yaml"]["action"] == "CONFLICT"


def test_config_merge_rerun_is_identical_when_values_agree(homes, capsys):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, "a: 1\nb: 2\n", "a: 1\n")
    assert run(apply=True) == 0
    capsys.readouterr()
    assert _items(capsys)["config.yaml"]["action"] == "SKIP-identical"
    assert not (canonical / "config.yaml.legacy").exists()


def test_config_unparseable_falls_back_to_legacy_copy(homes):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, "a: [1\n", "a: 2\n")
    assert run(apply=True) == EXIT_FAILURE
    assert (canonical / "config.yaml").read_text() == "a: 2\n"
    assert (canonical / "config.yaml.legacy").read_text() == "a: [1\n"


def _doctor_row(capsys, name):
    from tokenpak.cli.commands.doctor import run_doctor

    run_doctor(output_json=True)
    out = capsys.readouterr().out
    checks = json.loads(out[out.index("{") :])["checks"]
    rows = checks.values() if isinstance(checks, dict) else checks
    return next((c for c in rows if c.get("check") == name), None)


def test_doctor_names_ignored_settings_until_migrated(homes, capsys):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, "a: 1\nspend_guard:\n  enabled: true\n", "a: 1\n")
    row = _doctor_row(capsys, "home_config")
    assert row and row["status"] == "warn" and "spend_guard" in row["detail"]
    assert run(apply=True) == 0
    capsys.readouterr()
    assert _doctor_row(capsys, "home_config") is None


def test_doctor_quiet_after_migration_when_setting_removed_on_purpose(homes, capsys):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, "a: 1\nb: 2\n", "a: 1\n")
    assert run(apply=True) == 0
    (canonical / "config.yaml").write_text("a: 1\n")
    capsys.readouterr()
    assert _doctor_row(capsys, "home_config") is None


# --------------------------------------------------------------------------
# Outcome: an apply with unresolved items is not a finished migration
# --------------------------------------------------------------------------

LEDGER = "CREATE TABLE ledger (k TEXT PRIMARY KEY, v INTEGER);"
LEDGER_WIDE = "CREATE TABLE ledger (k TEXT PRIMARY KEY, v INTEGER, note TEXT);"
LEDGER_ROW = "INSERT INTO ledger (k, v) VALUES (?, ?)"


def ledger_keys(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in conn.execute("SELECT k FROM ledger"))
    finally:
        conn.close()


def _schema_conflict(legacy, canonical):
    """Same database name in both homes with different schemas: nothing can be merged."""
    (legacy / "config.yaml").write_text("a: 1\n")
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 1\n")
    make_db(
        legacy / "execution_ledger.db", LEDGER, [(LEDGER_ROW, ("a", 1)), (LEDGER_ROW, ("b", 2))]
    )
    make_db(canonical / "execution_ledger.db", LEDGER_WIDE, [(LEDGER_ROW, ("c", 3))])


def _file_conflict(legacy, canonical):
    (legacy / "fleet.yaml").write_text("who: legacy\n")
    (canonical / "fleet.yaml").write_text("who: canonical\n")


def _boundary_row(capsys):
    capsys.readouterr()
    return _doctor_row(capsys, "home_boundary")


def test_schema_conflict_apply_is_not_done_and_keeps_the_only_copy(homes, capsys):
    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    before = tree_hash(legacy)
    assert run(apply=True) == EXIT_FAILURE
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert tree_hash(legacy) == before
    assert ledger_keys(legacy / "execution_ledger.db") == ["a", "b"]  # the only copy of a and b
    assert ledger_keys(canonical / "execution_ledger.db") == ["c"]  # nothing merged in
    assert not (canonical / "execution_ledger.db.legacy").exists()
    assert "✅" not in text and "Done." not in text
    assert "you can remove the legacy home" not in text
    assert "not finished: 1 item still needs review" in captured.err
    assert "Keep it" in captured.err and "tokenpak home migrate --apply" in captured.err
    assert "Nothing was copied for these" in captured.err
    assert "schema differs in table ledger" in captured.err
    assert "saved beside it" not in text and "legacy copy beside it" not in text


def test_conflict_guidance_separates_nothing_copied_from_saved_beside(homes, capsys):
    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    _file_conflict(legacy, canonical)
    assert run(apply=True) == EXIT_FAILURE
    err = capsys.readouterr().err
    assert "2 items still need review" in err
    assert "Nothing was copied for these" in err
    assert "the legacy one is saved beside it" in err
    assert "fleet.yaml  as fleet.yaml.legacy" in err
    assert "execution_ledger.db  as" not in err
    assert (canonical / "fleet.yaml.legacy").read_text() == "who: legacy\n"
    assert not (canonical / "execution_ledger.db.legacy").exists()


def test_json_apply_reports_the_incomplete_outcome(homes, capsys):
    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    _file_conflict(legacy, canonical)
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert {"applied", "legacy", "canonical", "items", "summary", "busy"} <= set(report)
    assert report["applied"] is True and report["outcome"] == "incomplete"
    assert report["receipt"] == "written" and report["summary"]["CONFLICT"] == 2
    assert set(report["items"][0]) == {"path", "action", "detail", "rows"}
    by_path = {u["path"]: u for u in report["unresolved"]}
    assert set(by_path) == {"execution_ledger.db", "fleet.yaml"}
    assert by_path["execution_ledger.db"]["legacy_copy"] is None
    assert "nothing copied" in by_path["execution_ledger.db"]["detail"]
    assert by_path["fleet.yaml"]["legacy_copy"] == "fleet.yaml.legacy"


def test_clean_apply_is_complete_and_repeatable(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    (legacy / "requests.jsonl").write_text('{"i":1}\n')
    assert run(apply=True) == 0
    captured = capsys.readouterr()
    assert "✅ Done." in captured.out and captured.err == ""
    for _ in range(2):
        assert run(apply=True, as_json=True) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["applied"] is True and report["outcome"] == "complete"
        assert report["unresolved"] == [] and report["receipt"] == "written"
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "complete" and receipt["unresolved"] == []
    assert _paths.is_migrated_home() and not _paths.is_migration_incomplete()


def test_dry_run_explains_conflicts_without_writing(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    _file_conflict(legacy, canonical)
    before = (tree_hash(legacy), tree_hash(canonical))
    assert run() == 0
    out = capsys.readouterr().out
    assert (tree_hash(legacy), tree_hash(canonical)) == before
    assert not _paths.migration_receipt_path().exists()
    assert "Needs review (2)" in out
    assert "Nothing would be copied for these" in out
    assert "--apply saves the legacy one beside it" in out
    assert "fleet.yaml  as fleet.yaml.legacy" in out
    assert "execution_ledger.db  as" not in out
    assert "records the migration as incomplete" in out
    assert "✅" not in out and "Done." not in out
    assert run(as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is False and report["outcome"] == "planned"
    assert report["receipt"] is None and len(report["unresolved"]) == 2


def test_config_merge_that_kept_differing_values_is_unresolved(homes, capsys):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, "port: 1\nspend_guard:\n  enabled: true\n", "port: 2\n")
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["summary"] == {"MERGE": 1}  # no CONFLICT in the counts, still unresolved
    assert report["outcome"] == "incomplete"
    assert [u["path"] for u in report["unresolved"]] == ["config.yaml"]
    assert report["unresolved"][0]["legacy_copy"] == "config.yaml.legacy"
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete: 1 unresolved" in row["message"]


def test_incomplete_apply_records_receipt_and_doctor_warns(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    assert run(apply=True) == EXIT_FAILURE
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "incomplete" and receipt["summary"]["CONFLICT"] == 1
    assert [u["path"] for u in receipt["unresolved"]] == ["execution_ledger.db"]
    assert receipt["unresolved"][0]["legacy_copy"] is None
    _assert_private_mode(_paths.migration_receipt_path(), 0o600)
    assert _paths.is_split_home() and _paths.is_migration_incomplete()
    assert not _paths.is_migrated_home()
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete" in row["message"]
    assert "execution_ledger.db" in row["detail"] and "Keep it" in row["detail"]
    assert "migrated on" not in row["message"]


def _old_receipt(legacy, canonical, summary):
    """A receipt as earlier releases wrote it: no status and no unresolved list."""
    body = {
        "migrated_at_utc": "2026-10-01T00:00:00Z",
        "epoch": time.time() + 3600,
        "source": str(legacy),
        "target": str(canonical),
        "summary": summary,
        "tokenpak_version": "1.31.0",
    }
    (canonical / "home-migrated.json").write_text(json.dumps(body))


def test_doctor_warns_for_old_receipt_whose_summary_has_conflicts(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"COPY": 1, "CONFLICT": 2})
    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "migration incomplete: 2 unresolved" in row["message"]


def test_doctor_still_passes_for_old_receipt_without_conflicts(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"COPY": 1, "SKIP-identical": 3})
    row = _boundary_row(capsys)
    assert row["status"] == "pass" and "migrated on 2026-10-01T00:00:00Z" in row["message"]


def test_stale_success_receipt_cannot_hide_a_later_incomplete_apply(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0
    assert _boundary_row(capsys)["status"] == "pass"
    # Later a legacy database appears whose schema cannot be merged.
    make_db(legacy / "execution_ledger.db", LEDGER, [(LEDGER_ROW, ("a", 1))])
    make_db(canonical / "execution_ledger.db", LEDGER_WIDE, [(LEDGER_ROW, ("c", 3))])
    assert run(apply=True) == EXIT_FAILURE
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete" in row["message"]


def test_apply_that_stops_midway_leaves_no_success_receipt(homes, monkeypatch, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0
    assert _paths.migration_receipt_path().exists()

    def boom(*args, **kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(home_migrate, "build", boom)
    assert run(apply=True) == EXIT_FAILURE
    assert not _paths.migration_receipt_path().exists()
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "split home" in row["message"]


def _make_symlink(path, target, *, target_is_directory=False):
    try:
        path.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("requires Windows symbolic link creation privilege (WinError 1314)")
        raise


def _readlink(path):
    target = os.readlink(path)
    # Windows reports absolute NTFS link targets using the extended path prefix.
    return target.removeprefix("\\\\?\\") if os.name == "nt" else target


def _filesystem_failure_receipt(capsys, obstacle, path):
    from tokenpak import _paths

    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "incomplete"
    assert report["receipt"] == "written"
    [entry] = report["unresolved"]
    if obstacle == "dangling link":
        assert entry["detail"].endswith(f"destination is a dangling link: {path}")
    else:
        # OS errors can format the filename with repr(), escaping Windows backslashes.
        filename = repr(str(path))[1:-1] if os.name == "nt" else str(path)
        assert obstacle in entry["detail"] and filename in entry["detail"]
    assert entry["legacy_copy"] is None
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "incomplete"
    assert receipt["unresolved"] == report["unresolved"]
    assert _paths.legacy_written_since_migration() == []
    assert _paths.migration_unresolved(receipt) == 1
    assert not _paths.migration_receipt_complete(receipt)
    assert _paths.is_migration_incomplete()
    assert not _paths.is_migrated_home()
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete" in row["message"]
    return report


def test_dangling_destination_error_renders_path_as_text(tmp_path, monkeypatch):
    path = tmp_path / "owner's backup"
    monkeypatch.setattr(os.path, "lexists", lambda candidate: candidate == path)
    with pytest.raises(FileNotFoundError) as error:
        home_migrate._write_stat(path)
    assert str(error.value).endswith(f"destination is a dangling link: {path}")


def test_apply_keeps_receipt_with_sqlite_lock_and_denied_child_stat(homes, monkeypatch, capsys):
    from tokenpak import _paths
    from tokenpak.cli.commands import update_apply

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"COPY": 1})
    locked = canonical / "monitor.db"
    denied = canonical / "companion" / "denied.db"
    make_db(locked, "CREATE TABLE requests (id INTEGER)")
    make_db(denied, "CREATE TABLE records (id INTEGER)")
    before = tree_hash(legacy.parent)
    denied_mode = denied.stat().st_mode
    receipt = _paths.migration_receipt_path()
    previous_receipt = receipt.read_bytes()
    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    monkeypatch.setattr(update_apply, "sample", lambda: {"up": False})
    original_stat = Path.stat

    def check_stat(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("child stat denied")
        return original_stat(path, *args, **kwargs)

    connection = sqlite3.connect(locked)
    try:
        connection.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", check_stat)
            assert run(apply=True, as_json=True) == EXIT_BUSY
        assert "monitor.db is locked by another connection" in capsys.readouterr().err
        assert receipt.read_bytes() == previous_receipt
    finally:
        connection.close()
    assert tree_hash(legacy.parent) == before
    assert denied.stat().st_mode == denied_mode


@pytest.mark.parametrize("link_part", ["backups", "archive", "file"])
def test_dangling_backup_link_retains_partial_apply_and_records_failure(
    homes, tmp_path, monkeypatch, capsys, link_part
):
    legacy, canonical = homes
    canonical.mkdir()
    fixed = time.strptime("20260102T030405Z", "%Y%m%dT%H%M%SZ")
    monkeypatch.setattr(home_migrate.time, "gmtime", lambda *_: fixed)
    archive = canonical / "backups" / "home-migrate-20260102T030405Z"
    active = canonical / "requests.jsonl"
    (legacy / "config.yaml").write_bytes(b"settings: keep\n")
    (legacy / active.name).write_bytes(b'{"id":"old"}\n')
    active.write_bytes(b'{"id":"new"}\n')
    before = tree_hash(legacy)
    _old_receipt(legacy, canonical, {"COPY": 1})
    link = {"backups": archive.parent, "archive": archive, "file": archive / active.name}[link_part]
    link.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "missing"
    _make_symlink(link, target, target_is_directory=link_part != "file")
    assert Path(_readlink(link)) == target and not target.exists()

    assert run(apply=True, as_json=True) == EXIT_FAILURE
    assert Path(_readlink(link)) == target and not target.exists()
    assert tree_hash(legacy) == before
    assert active.read_bytes() == b'{"id":"new"}\n'
    assert (canonical / "config.yaml").read_bytes() == b"settings: keep\n"
    report = _filesystem_failure_receipt(capsys, "dangling link", link)
    assert report["summary"] == {"COPY": 1, "CONFLICT": 1}


@pytest.mark.parametrize("apply", [False, True], ids=["plan", "apply"])
@pytest.mark.parametrize("real", [True, False], ids=["link", "emulated"])
@pytest.mark.parametrize("kind", ["file", "config", "virtual_db"])
def test_working_side_copy_link_is_kept(homes, tmp_path, monkeypatch, capsys, kind, real, apply):
    """The link is the entry of the user. Its target only says what it leads to."""
    legacy, canonical = homes
    canonical.mkdir()
    if kind == "virtual_db":
        rel = "companion/recall.db"
        _fts_db(legacy / rel, ["legacy"])
        _fts_db(canonical / rel, ["canonical"])
    else:
        rel = "fleet.yaml" if kind == "file" else "config.yaml"
        (legacy / rel).write_bytes(b"value: legacy\nextra: present\n")
        (canonical / rel).write_bytes(b"value: canonical\n")
    (legacy / "requests.jsonl").write_bytes(b'{"id":1}\n')
    side = canonical / (rel + ".legacy")
    target = tmp_path / "mine"
    target.write_bytes(b"mine")
    if real:
        _make_symlink(side, target)
    else:  # Windows can refuse to create a link; a file that claims to be one is kept too.
        side.write_bytes(b"mine")
        is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda p: p == side or is_symlink(p))
    before_legacy = tree_hash(legacy)
    before_active = (canonical / rel).read_bytes()

    assert run(apply=apply, as_json=True) == (EXIT_FAILURE if apply else 0)
    [conflict] = json.loads(capsys.readouterr().out)["unresolved"]
    assert conflict["path"] == rel and conflict["legacy_copy"] is None
    assert f"{side.name} is a link, kept as it is; nothing copied" in conflict["detail"]
    if real:
        assert Path(_readlink(side)) == target
    assert side.read_bytes() == target.read_bytes() == b"mine"
    assert tree_hash(legacy) == before_legacy
    assert (canonical / rel).read_bytes() == before_active
    assert (canonical / "requests.jsonl").exists() == apply  # The rest still migrates.


def _crashed_db(path: Path, journal: str) -> None:
    """200 committed rows; an open transaction has already changed most of the file."""
    source = path.with_name("source.db")
    with contextlib.closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("CREATE TABLE requests(id INTEGER PRIMARY KEY, body TEXT)")
        rows = [(f"{n:03}" + "x" * 900,) for n in range(200)]
        db.executemany("INSERT INTO requests(body) VALUES (?)", rows)
        if journal == "hot":
            db.execute("PRAGMA cache_size=1")
            db.execute("BEGIN")
            db.execute("UPDATE requests SET body = replace(body, 'x', 'y')")
            shutil.copyfile(f"{source}-journal", f"{path}-journal")
        shutil.copyfile(source, path)
        if journal == "hot":
            db.execute("ROLLBACK")
    source.unlink()
    if journal != "hot":
        finished = {"empty": b"", "zeroed": bytes(4096), "cold": bytes(28) + b"x" * 4096}
        Path(f"{path}-journal").write_bytes(finished[journal])


@pytest.mark.parametrize("both", [False, True], ids=["copy", "merge"])
@pytest.mark.parametrize("journal", ["hot", "empty", "zeroed", "cold"])
def test_only_committed_rows_of_a_crashed_database_arrive(homes, capsys, journal, both):
    legacy, canonical = homes
    _crashed_db(legacy / "monitor.db", journal)
    assert (b"y" * 900 in (legacy / "monitor.db").read_bytes()) == (journal == "hot")
    if both:
        canonical.mkdir()
        ddl = "CREATE TABLE requests(id INTEGER PRIMARY KEY, body TEXT)"
        make_db(canonical / "monitor.db", ddl)
    before = tree_hash(legacy)
    assert run(as_json=True) == 0
    assert run(apply=True, as_json=True) == 0
    with contextlib.closing(sqlite3.connect(canonical / "monitor.db")) as db:
        bodies = [body for (body,) in db.execute("SELECT body FROM requests ORDER BY id")]
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert bodies == [f"{n:03}" + "x" * 900 for n in range(200)]
    assert tree_hash(legacy) == before


def test_database_with_an_unreadable_journal_is_not_published(homes, capsys):
    legacy, canonical = homes
    _crashed_db(legacy / "monitor.db", "hot")
    (legacy / "monitor.db-journal").unlink()
    (legacy / "monitor.db-journal").mkdir()
    (legacy / "requests.jsonl").write_bytes(b'{"id":1}\n')
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    [conflict] = json.loads(capsys.readouterr().out)["unresolved"]
    assert conflict["path"] == "monitor.db" and "cannot read its -journal" in conflict["detail"]
    assert not (canonical / "monitor.db").exists()
    assert (canonical / "requests.jsonl").exists()


@pytest.mark.parametrize("kind", ["file", "config", "virtual_db"])
def test_dangling_side_copy_link_records_failure_without_writing_through(
    homes, tmp_path, capsys, kind
):
    from tokenpak import _paths

    legacy, canonical = homes
    canonical.mkdir()
    if kind == "virtual_db":
        rel = "companion/recall.db"
        _fts_db(legacy / rel, ["legacy"])
        _fts_db(canonical / rel, ["canonical"])
    else:
        rel = "fleet.yaml" if kind == "file" else "config.yaml"
        (legacy / rel).write_bytes(b"value: legacy\nextra: present\n")
        (canonical / rel).write_bytes(b"value: canonical\n")
    before_legacy = tree_hash(legacy)
    before_active = (canonical / rel).read_bytes()
    side = canonical / (rel + ".legacy")
    target = tmp_path / "missing-side"
    _make_symlink(side, target)
    assert Path(_readlink(side)) == target and not target.exists()

    assert run(apply=True, as_json=True) == EXIT_FAILURE
    assert Path(_readlink(side)) == target and not target.exists()
    assert tree_hash(legacy) == before_legacy
    assert (canonical / rel).read_bytes() == before_active
    _filesystem_failure_receipt(capsys, "dangling link", side)
    assert _paths.read_migration_receipt(preserve_decimal_text=True)["status"] == "incomplete"


@pytest.mark.parametrize("use_backup", [False, True], ids=["idle-probe", "backup"])
def test_permission_denied_link_reports_access_error_and_incomplete_receipt(
    real_linux_idle_check, tmp_path, monkeypatch, capsys, use_backup
):
    from tokenpak.core.runtime import lifecycle

    def unexpected_health_probe(*args, **kwargs):
        pytest.fail("Filesystem permission checks must not probe a live proxy")

    monkeypatch.setattr(lifecycle, "probe_health", unexpected_health_probe)
    legacy, canonical = real_linux_idle_check
    canonical.mkdir()
    (legacy / "requests.jsonl").write_bytes(b'{"id":"old"}\n')
    (legacy / "config.yaml").write_bytes(b"settings: keep\n")
    active = canonical / "requests.jsonl"
    restricted = tmp_path / "restricted"
    restricted.mkdir()
    target = restricted / ("archive" if use_backup else "requests.jsonl")
    if use_backup:
        target.mkdir()
        active.write_bytes(b'{"id":"new"}\n')
        link = canonical / "backups"
    else:
        target.write_bytes(b'{"id":"new"}\n')
        link = active
    _make_symlink(link, target, target_is_directory=use_backup)
    assert Path(_readlink(link)) == target and target.exists()
    before = tree_hash(legacy)
    restricted.chmod(0)
    try:
        with pytest.raises(PermissionError) as denied:
            link.stat()
        assert denied.value.errno == errno.EACCES
        assert run(apply=True, as_json=True) == EXIT_FAILURE
        assert Path(_readlink(link)) == target
        with pytest.raises(PermissionError) as still_denied:
            link.stat()
        assert still_denied.value.errno == errno.EACCES
    finally:
        restricted.chmod(0o700)
    assert tree_hash(legacy) == before
    assert active.read_bytes() == b'{"id":"new"}\n'
    if use_backup:
        assert list(target.iterdir()) == []
        assert (canonical / "config.yaml").read_bytes() == b"settings: keep\n"
    else:
        assert not (canonical / "config.yaml").exists()
    report = _filesystem_failure_receipt(capsys, "Permission denied", link)
    assert report["unresolved"][0]["path"] == (active.name if use_backup else ".")


def test_working_backup_and_active_links_write_through(homes, tmp_path, capsys):
    legacy, canonical = homes
    canonical.mkdir()
    backup_target = tmp_path / "archive"
    backup_target.mkdir()
    backups = canonical / "backups"
    _make_symlink(backups, backup_target, target_is_directory=True)
    active_target = tmp_path / "active"
    active_target.write_bytes(b'{"id":"new"}\n')
    active = canonical / "requests.jsonl"
    _make_symlink(active, active_target)
    (legacy / active.name).write_bytes(b'{"id":"old"}\n')
    before = tree_hash(legacy)

    assert run(apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "complete"
    assert Path(_readlink(backups)) == backup_target and Path(_readlink(active)) == active_target
    [saved] = backup_target.glob("home-migrate-*/requests.jsonl")
    assert saved.read_bytes() == b'{"id":"new"}\n'
    assert active_target.read_bytes() == b'{"id":"new"}\n{"id":"old"}\n'
    assert tree_hash(legacy) == before


def test_dangling_backup_reports_when_incomplete_receipt_cannot_be_written(
    homes, tmp_path, capsys, monkeypatch
):
    from tokenpak import _paths

    legacy, canonical = homes
    canonical.mkdir()
    (legacy / "requests.jsonl").write_bytes(b'{"id":"old"}\n')
    active = canonical / "requests.jsonl"
    active.write_bytes(b'{"id":"new"}\n')
    link = canonical / "backups"
    target = tmp_path / "missing"
    _make_symlink(link, target, target_is_directory=True)
    _old_receipt(legacy, canonical, {"COPY": 1})
    replace = os.replace

    def fail_receipt_replace(source, dest):
        if dest == _paths.migration_receipt_path():
            raise PermissionError(errno.EACCES, "receipt replacement denied", str(dest))
        return replace(source, dest)

    monkeypatch.setattr(os, "replace", fail_receipt_replace)

    assert run(apply=True, as_json=True) == EXIT_FAILURE
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["outcome"] == "incomplete" and report["receipt"] == "failed"
    assert "dangling link" in report["unresolved"][0]["detail"]
    assert "could not write the migration receipt" in output.err
    assert _paths.read_migration_receipt() is None
    assert Path(_readlink(link)) == target and not target.exists()
    assert active.read_bytes() == b'{"id":"new"}\n'
    assert (legacy / active.name).read_bytes() == b'{"id":"old"}\n'


@pytest.fixture
def real_linux_idle_check(homes, monkeypatch):
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("requires non-root Linux filesystem permissions")
    from tokenpak.cli.commands import update_apply

    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    monkeypatch.setattr(update_apply, "sample", lambda port=None: {"up": False})
    return homes


@pytest.mark.parametrize(
    "activity", ["proxy", "open-file", "early-lock", "later-lock", "nested-lock"]
)
def test_apply_keeps_complete_receipt_when_activity_coexists_with_denied_stat(
    real_linux_idle_check, tmp_path, monkeypatch, capsys, activity
):
    from tokenpak import _paths
    from tokenpak.cli.commands import update_apply

    legacy, canonical = real_linux_idle_check
    canonical.mkdir()
    (legacy / "config.yaml").write_text("setting: legacy\n")
    denied = tmp_path / "restricted"
    denied.mkdir()
    target = denied / "requests.jsonl"
    target.write_text('{"id":"mine"}\n')
    if activity == "nested-lock":
        link = canonical / "companion" / "nested" / "a-denied.db"
        link.parent.mkdir(parents=True)
    else:
        link = canonical / target.name
    _make_symlink(link, target)
    _old_receipt(legacy, canonical, {"COPY": 1})
    receipt_path = _paths.migration_receipt_path()
    previous_receipt = receipt_path.read_bytes()
    child = connection = None
    try:
        if activity == "proxy":
            monkeypatch.setattr(
                update_apply,
                "sample",
                lambda: {"up": True, "health": {"in_flight_requests": 1}},
            )
            reason = "1 request in flight"
        elif activity == "open-file":
            db = canonical / "companion" / "recall.db"
            make_db(db, "CREATE TABLE example (id INTEGER)")
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import sys; f = open(sys.argv[1], 'rb'); print('open', flush=True); "
                    "sys.stdin.read()",
                    str(db),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert child.stdout.readline().strip() == "open"
            assert str(db) in home_migrate._open_by_others([legacy, canonical])
            reason = f"has {db} open"
        else:
            rel = {
                "early-lock": "budget.db",
                "later-lock": "telemetry.db",
                "nested-lock": "companion/nested/z-held.db",
            }[activity]
            db = canonical / rel
            assert Path(rel).parts[0] in _paths.product_state_names()
            make_db(db, "CREATE TABLE example (id INTEGER)")
            connection = sqlite3.connect(db)
            connection.execute("BEGIN IMMEDIATE")
            with (
                sqlite3.connect(db, timeout=0) as rival,
                pytest.raises(sqlite3.OperationalError, match="database is locked"),
            ):
                rival.execute("BEGIN IMMEDIATE")
            reason = f"{rel} is locked by another connection"
        before = tree_hash(legacy), tree_hash(canonical)
        denied.chmod(0)
        with pytest.raises(PermissionError) as denied_stat:
            link.stat()
        assert denied_stat.value.errno == errno.EACCES
        code = run(apply=True, as_json=True)
        output = capsys.readouterr()
        denied.chmod(0o700)
        assert (tree_hash(legacy), tree_hash(canonical)) == before
        assert receipt_path.read_bytes() == previous_receipt
        assert Path(_readlink(link)) == target
        assert code == EXIT_BUSY
        assert reason in output.err
        assert "TokenPak is in use" in output.err and not output.out
    finally:
        denied.chmod(0o700)
        if connection is not None:
            connection.close()
        if child is not None:
            child.communicate(timeout=5)


@pytest.mark.parametrize(
    "obstacle", ["state-directory", "nested-directory", "header", "invalid-db", "read-only-wal"]
)
def test_apply_records_idle_check_failures_without_migrating(
    real_linux_idle_check, capsys, obstacle
):
    legacy, canonical = real_linux_idle_check
    (legacy / "config.yaml").write_text("setting: legacy\n")
    state = canonical / "companion"
    nested = state / "nested"
    db = nested / "recall.db"
    make_db(db, "CREATE TABLE example (id INTEGER)")
    if obstacle == "invalid-db":
        db.write_bytes(b"SQLite format 3\0" + bytes(4096))
    elif obstacle == "read-only-wal":
        writer = sqlite3.connect(db)
        try:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        finally:
            writer.close()
    _old_receipt(legacy, canonical, {"COPY": 1})
    before_legacy = tree_hash(legacy)
    before_db = db.read_bytes()
    blocked = {
        "state-directory": state,
        "nested-directory": nested,
        "read-only-wal": nested,
    }.get(obstacle, db)
    previous_mode = stat.S_IMODE(blocked.stat().st_mode)
    try:
        if obstacle == "invalid-db":
            with (
                sqlite3.connect(db) as conn,
                pytest.raises(sqlite3.DatabaseError, match="file is not a database"),
            ):
                conn.execute("BEGIN IMMEDIATE")
            detail = "file is not a database"
        elif obstacle == "read-only-wal":
            blocked.chmod(0o500)
            with (
                sqlite3.connect(db) as conn,
                pytest.raises(sqlite3.OperationalError, match="readonly database"),
            ):
                conn.execute("BEGIN IMMEDIATE")
            detail = "readonly database"
        else:
            blocked.chmod(0o100 if blocked.is_dir() else 0)
            with pytest.raises(PermissionError) as exc:
                if obstacle == "header":
                    db.read_bytes()
                else:
                    list(blocked.iterdir())
            assert exc.value.errno == errno.EACCES
            detail = "Permission denied"
        code = run(apply=True, as_json=True)
    finally:
        blocked.chmod(previous_mode)
    assert code == EXIT_FAILURE
    assert tree_hash(legacy) == before_legacy and db.read_bytes() == before_db
    assert not (canonical / "config.yaml").exists()
    _filesystem_failure_receipt(capsys, detail, db if obstacle == "read-only-wal" else blocked)


def test_idle_probe_skips_missing_dangling_and_readable_non_databases(
    real_linux_idle_check, tmp_path
):
    legacy, canonical = real_linux_idle_check
    (legacy / "config.yaml").write_text("setting: legacy\n")
    nested = canonical / "companion" / "nested"
    nested.mkdir(parents=True)
    _make_symlink(nested / "dangling.db", tmp_path / "missing")
    (nested / "empty.db").touch()
    (nested / "prefix.db").write_bytes(b"SQLite format 3")
    (nested / "plain.db").write_bytes(b"plain text\n")
    assert run(apply=True) == 0
    assert (canonical / "config.yaml").read_text() == "setting: legacy\n"
    assert Path(_readlink(nested / "dangling.db")) == tmp_path / "missing"


@pytest.mark.parametrize("kind", ["jsonl", "sqlite", "side"])
@pytest.mark.parametrize("linked", [False, True], ids=["directory", "directory-link"])
def test_archive_leaf_directory_preserves_existing_archive_and_both_homes(
    homes, tmp_path, monkeypatch, capsys, kind, linked
):
    legacy, canonical = homes
    canonical.mkdir()
    fixed = time.strptime("20260102T030405Z", "%Y%m%dT%H%M%SZ")
    monkeypatch.setattr(home_migrate.time, "gmtime", lambda *_: fixed)
    if kind == "sqlite":
        rel = "telemetry.db"
        ddl = "CREATE TABLE example (id INTEGER PRIMARY KEY)"
        insert = "INSERT INTO example VALUES (?)"
        make_db(legacy / rel, ddl, [(insert, (1,))])
        make_db(canonical / rel, ddl, [(insert, (2,))])
    elif kind == "side":
        rel = "fleet.yaml.legacy"
        (legacy / "fleet.yaml").write_text("mine: legacy\n")
        (canonical / "fleet.yaml").write_text("mine: canonical\n")
        (canonical / rel).write_text("mine: earlier side copy\n")
    else:
        rel = "requests.jsonl"
        (legacy / rel).write_bytes(b'{"id":"old"}\n')
        (canonical / rel).write_bytes(b'{"id":"new"}\n')
    archive = canonical / "backups" / "home-migrate-20260102T030405Z"
    archive.mkdir(parents=True)
    leaf = archive / rel
    directory = tmp_path / "occupied" if linked else leaf
    directory.mkdir(mode=0o700)
    (directory / rel).write_bytes(b"earlier archive bytes\n")
    if linked:
        _make_symlink(leaf, directory, target_is_directory=True)
    before = tree_hash(legacy), (canonical / rel).read_bytes(), tree_hash(directory)
    mode = stat.S_IMODE(directory.stat().st_mode)
    try:
        code = run(apply=True, as_json=True)
        after_mode = stat.S_IMODE(directory.stat().st_mode)
    finally:
        directory.chmod(mode)
    assert code == EXIT_FAILURE
    assert after_mode == mode
    assert (tree_hash(legacy), (canonical / rel).read_bytes(), tree_hash(directory)) == before
    assert leaf.is_dir()
    if linked:
        assert Path(_readlink(leaf)) == directory
    _filesystem_failure_receipt(capsys, "backup destination must be a regular file", leaf)


def test_archive_file_link_keeps_its_target(homes, tmp_path, monkeypatch):
    legacy, canonical = homes
    canonical.mkdir()
    fixed = time.strptime("20260102T030405Z", "%Y%m%dT%H%M%SZ")
    monkeypatch.setattr(home_migrate.time, "gmtime", lambda *_: fixed)
    active = canonical / "requests.jsonl"
    active.write_bytes(b'{"id":"new"}\n')
    (legacy / active.name).write_bytes(b'{"id":"old"}\n')
    leaf = canonical / "backups" / "home-migrate-20260102T030405Z" / active.name
    leaf.parent.mkdir(parents=True)
    target = tmp_path / "archive"
    target.write_bytes(b'{"id":"earlier"}\n')
    _make_symlink(leaf, target)
    assert run(apply=True) == 0
    assert Path(_readlink(leaf)) == target
    assert target.read_bytes() == b'{"id":"earlier"}\n'
    [saved] = set(canonical.glob(f"backups/home-migrate-*/{active.name}")) - {leaf}
    assert saved.read_bytes() == b'{"id":"new"}\n'
    assert active.read_bytes() == b'{"id":"new"}\n{"id":"old"}\n'


@pytest.mark.parametrize("kind", ["jsonl", "sqlite", "side"])
def test_applies_in_one_second_keep_every_archive(homes, monkeypatch, capsys, kind):
    legacy, canonical = homes
    canonical.mkdir()
    fixed = time.strptime("20260102T030405Z", "%Y%m%dT%H%M%SZ")
    monkeypatch.setattr(home_migrate.time, "gmtime", lambda *_: fixed)
    insert = "INSERT INTO example VALUES (?)"
    if kind == "sqlite":
        rel, ddl = "telemetry.db", "CREATE TABLE example (id INTEGER PRIMARY KEY)"
        make_db(legacy / rel, ddl, [(insert, (1,))])
        make_db(canonical / rel, ddl, [(insert, (2,))])
    elif kind == "side":
        rel = "fleet.yaml.legacy"
        (legacy / "fleet.yaml").write_text("mine: first\n")
        (canonical / "fleet.yaml").write_text("mine: canonical\n")
        (canonical / rel).write_text("mine: earlier side copy\n")
    else:
        rel = "requests.jsonl"
        (legacy / rel).write_text('{"id":1}\n')
        (canonical / rel).write_text('{"id":2}\n')
    code = EXIT_FAILURE if kind == "side" else 0
    assert run(apply=True) == code
    [first] = canonical.glob(f"backups/home-migrate-*/{rel}")
    saved = first.read_bytes()
    if kind == "sqlite":
        with contextlib.closing(sqlite3.connect(legacy / rel)) as conn, conn:
            conn.execute(insert, (3,))
    elif kind == "side":
        (legacy / "fleet.yaml").write_text("mine: second\n")
    else:
        (legacy / rel).write_text('{"id":3}\n')
    before = (
        count(canonical / rel, "example") if kind == "sqlite" else (canonical / rel).read_bytes()
    )
    capsys.readouterr()
    assert run(apply=True) == code
    assert first.read_bytes() == saved
    [second] = set(canonical.glob(f"backups/home-migrate-*/{rel}")) - {first}
    assert (count(second, "example") if kind == "sqlite" else second.read_bytes()) == before
    assert f"Backups of every changed target: {second.parent}\n" in capsys.readouterr().out


def test_one_run_reports_all_its_archives(homes, monkeypatch, capsys):
    """The first target finds its place free, the second one does not."""
    legacy, canonical = homes
    canonical.mkdir()
    fixed = time.strptime("20260102T030405Z", "%Y%m%dT%H%M%SZ")
    monkeypatch.setattr(home_migrate.time, "gmtime", lambda *_: fixed)
    for name in ("history.jsonl", "requests.jsonl"):
        (legacy / name).write_text('{"id":1}\n')
        (canonical / name).write_text('{"id":2}\n')
    earlier = canonical / "backups" / "home-migrate-20260102T030405Z" / "requests.jsonl"
    earlier.parent.mkdir(parents=True)
    earlier.write_text("earlier")
    assert run(apply=True) == 0
    assert earlier.read_text() == "earlier"
    assert len(list(canonical.glob("backups/*/*.jsonl"))) == 3
    assert f"Backups of every changed target: {canonical / 'backups'}\n" in capsys.readouterr().out


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
@pytest.mark.parametrize("linked", [False, True], ids=["fifo", "link"])
@pytest.mark.parametrize("apply", [False, True], ids=["plan", "apply"])
@pytest.mark.parametrize(
    ("home", "rel"),
    [
        (".tpk", "requests.jsonl"),
        (".tpk", "license.json"),
        (".tpk", "config.yaml"),
        (".tpk", "telemetry.db"),
        (".tpk", "companion/z.txt"),
        (".tpk", "fleet.yaml.legacy"),
        (".tpk", "config.yaml.legacy"),
        (".tpk", "recall.db.legacy"),
        (".tokenpak", "requests.jsonl"),
        (".tokenpak", "telemetry.db"),
    ],
)
def test_special_file_is_reported_and_never_opened(homes, tmp_path, home, rel, apply, linked):
    legacy, canonical = homes
    canonical.mkdir()
    name = rel.removesuffix(".legacy")
    if name == "recall.db":
        rel, name = f"companion/{rel}", f"companion/{name}"
        _fts_db(legacy / name, ["legacy"])
        _fts_db(canonical / name, ["canonical"])
    for root in (legacy, canonical):
        (root / rel).parent.mkdir(exist_ok=True)
    (legacy / "alert_state.json").write_text("{}")
    if name != rel and "recall" not in name:
        (legacy / name).write_bytes(b"mine: legacy\nextra: true\n")
        (canonical / name).write_bytes(b"mine: canonical\n")
    elif home == ".tpk" and name == rel:
        if name.endswith(".db"):
            make_db(legacy / name, "CREATE TABLE sample (body TEXT)")
        else:
            (legacy / name).write_bytes(b"legacy\n")
    elif home == ".tokenpak":
        (canonical / name).write_bytes(b"canonical\n")
    special = tmp_path / "fifo" if linked else tmp_path / home / rel
    os.mkfifo(special)
    if linked:
        if home == ".tokenpak":
            pytest.skip("a link in the legacy home is recreated and not followed")
        (tmp_path / home / rel).symlink_to(special)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    code = (
        "import argparse, sys; from tokenpak.cli.commands import home_migrate as m; "
        "m.busy_reasons = lambda *a, **k: []; "
        f"sys.exit(m.run(argparse.Namespace(apply={apply}, as_json=True)))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env={**env, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == (EXIT_FAILURE if apply else 0), proc.stderr
    report = json.loads(proc.stdout)
    [conflict] = report["unresolved"]
    assert conflict["path"] == name and "is a FIFO, socket or device" in conflict["detail"]
    assert stat.S_ISFIFO((tmp_path / home / rel).stat().st_mode)
    assert (canonical / "alert_state.json").exists() == apply  # The rest still moves.


@pytest.mark.parametrize("obstacle", ["side", "backup", "source-directory"])
def test_recursive_apply_failure_names_child_and_retains_prior_copy(
    real_linux_idle_check, tmp_path, capsys, obstacle
):
    from tokenpak import _paths

    legacy, canonical = real_linux_idle_check
    source = legacy / "companion"
    dest = canonical / "companion"
    source.mkdir()
    dest.mkdir(parents=True)
    (source / "a.txt").write_text("copied earlier\n")
    name = "b"
    if obstacle == "source-directory":
        failing = source / name
        failing.mkdir()
        failing.chmod(0o100)
        with pytest.raises(PermissionError) as denied:
            list(failing.iterdir())
        assert denied.value.errno == errno.EACCES
    else:
        name = "b.txt" if obstacle == "side" else "b.jsonl"
        (source / name).write_text("legacy b\n")
        (dest / name).write_text("canonical b\n")
        failing = dest / (name + ".legacy") if obstacle == "side" else canonical / "backups"
        _make_symlink(failing, tmp_path / "missing", target_is_directory=obstacle != "side")
    try:
        assert run(apply=True) == EXIT_FAILURE
    finally:
        if obstacle == "source-directory":
            failing.chmod(0o700)
    output = capsys.readouterr()
    rel = f"companion/{name}"
    assert "companion/a.txt" in output.out
    assert rel in output.err and str(failing) in output.err
    assert (dest / "a.txt").read_text() == (source / "a.txt").read_text()
    if obstacle != "source-directory":
        assert (dest / name).read_text() == "canonical b\n"
        assert (source / name).read_text() == "legacy b\n"
        assert Path(_readlink(failing)) == tmp_path / "missing"
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "incomplete"
    assert receipt["summary"] == {"COPY": 1, "CONFLICT": 1}
    assert [entry["path"] for entry in receipt["unresolved"]] == [rel]


def test_busy_refusal_leaves_an_earlier_receipt_alone(homes, monkeypatch):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0
    before = _paths.migration_receipt_path().read_bytes()
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: ["busy"])
    assert run(apply=True) == EXIT_BUSY
    assert _paths.migration_receipt_path().read_bytes() == before


def test_apply_refuses_when_the_earlier_receipt_cannot_be_cleared(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    (legacy / "fleet.yaml").write_text("who: legacy\n")
    (canonical / "home-migrated.json").mkdir()  # cannot be unlinked as a file
    assert run(apply=True) == EXIT_FAILURE
    err = capsys.readouterr().err
    assert "could not clear the earlier migration receipt" in err
    assert "Nothing was changed" in err
    assert not (canonical / "fleet.yaml").exists()


@pytest.mark.parametrize("occupant", ["empty", "populated", "directory", "link"])
def test_apply_preserves_old_receipt_staging_occupant(homes, tmp_path, occupant):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    receipt = _paths.migration_receipt_path()
    staging = canonical / f".{receipt.name}.tmp"
    target = tmp_path / "missing-receipt"
    if occupant == "link":
        _make_symlink(staging, target)
    elif occupant == "directory":
        staging.mkdir()
    else:
        staging.write_bytes(b"interrupted receipt" if occupant == "populated" else b"")

    assert run(apply=True) == 0
    assert _paths.migration_receipt_complete(_paths.read_migration_receipt())
    if occupant == "link":
        assert Path(_readlink(staging)) == target
        assert not target.exists()
    elif occupant == "directory":
        assert staging.is_dir() and not list(staging.iterdir())
    else:
        assert staging.read_bytes() == (b"interrupted receipt" if occupant == "populated" else b"")


@pytest.mark.skipif(sys.platform != "win32", reason="requires a native Windows NTFS ACL")
def test_apply_receipt_creation_denied_by_windows_acl(tmp_path):
    home = tmp_path / "home"
    legacy, canonical = home / ".tokenpak", home / ".tpk"
    legacy.mkdir(parents=True)
    canonical.mkdir()
    for root in (legacy, canonical):
        (root / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    occupied = canonical / ".home-migrated.json.other.tmp"
    occupied.write_bytes(b"another attempt")
    _, sid = next(
        csv.reader([subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)])
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(USERPROFILE=str(home), TOKENPAK_PORT="1", PYTHONIOENCODING="utf-8")
    subprocess.run(["icacls", str(canonical), "/deny", f"*{sid}:(WD)"], check=True, timeout=10)
    try:
        with pytest.raises(PermissionError):
            (canonical / "acl-probe").touch()
        start = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "tokenpak", "home", "migrate", "--apply"],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        print(f"Exit {result.returncode} in {time.monotonic() - start:.3f}s")
        print(result.stdout, result.stderr, sep="\n")
        assert result.returncode == EXIT_FAILURE
        assert "Permission denied" in result.stderr
        assert occupied.read_bytes() == b"another attempt"
    finally:
        subprocess.run(["icacls", str(canonical), "/remove:d", f"*{sid}"], check=True, timeout=10)


@pytest.mark.parametrize("include_link", [False, True], ids=["file-and-directory", "with-link"])
def test_receipt_staging_collision_failure_and_retry(homes, monkeypatch, include_link):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    receipt = _paths.migration_receipt_path()
    replace = os.replace
    occupied = canonical / f".{receipt.name}.occupied.tmp"
    failed = canonical / f".{receipt.name}.failed.tmp"
    retry = canonical / f".{receipt.name}.retry.tmp"
    directory = canonical / f".{receipt.name}.directory.tmp"
    link = canonical / f".{receipt.name}.link.tmp"
    target = canonical / "absent"
    directory.mkdir()
    if include_link:
        _make_symlink(link, target)

    occupied.write_bytes(b"another attempt")
    link_names = ("link",) if include_link else ()
    candidates = iter(("occupied", "directory", *link_names, "failed", "occupied", "retry"))
    monkeypatch.setattr(uuid, "uuid4", lambda: SimpleNamespace(hex=next(candidates)))

    def interrupt_replace(source, dest):
        if dest == receipt:
            assert source == failed
            raise KeyboardInterrupt
        return replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_replace)
        with pytest.raises(KeyboardInterrupt):
            run(apply=True)
    assert not failed.exists()
    assert _paths.read_migration_receipt() is None
    assert run(apply=True) == 0
    assert _paths.migration_receipt_complete(_paths.read_migration_receipt())
    assert not retry.exists()
    assert occupied.read_bytes() == b"another attempt"
    assert directory.is_dir() and not list(directory.iterdir())
    if include_link:
        assert Path(_readlink(link)) == target
    assert not target.exists()


@pytest.mark.timeout(5)
def test_apply_bounds_receipt_staging_collisions(homes, monkeypatch, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    occupied = canonical / f".{_paths.migration_receipt_path().name}.occupied.tmp"
    occupied.write_bytes(b"another attempt")
    monkeypatch.setattr(uuid, "uuid4", lambda: SimpleNamespace(hex="occupied"))
    assert run(apply=True) == EXIT_FAILURE
    assert "File exists" in capsys.readouterr().err
    assert occupied.read_bytes() == b"another attempt"
    assert _paths.read_migration_receipt() is None


@pytest.mark.skipif(os.name == "nt", reason="Windows reports a directory collision as EACCES")
def test_apply_does_not_retry_posix_permission_error(homes, monkeypatch, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    occupied = canonical / f".{_paths.migration_receipt_path().name}.occupied.tmp"
    occupied.mkdir()
    candidates = iter(("occupied", "retry"))
    monkeypatch.setattr(uuid, "uuid4", lambda: SimpleNamespace(hex=next(candidates)))
    open_file = os.open

    def deny(filename, flags, *args, **kwargs):
        if filename == occupied:
            raise PermissionError(errno.EACCES, "Permission denied", filename)
        return open_file(filename, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)
    assert run(apply=True) == EXIT_FAILURE
    assert f"{occupied}: Permission denied" in capsys.readouterr().err
    assert next(candidates) == "retry"
    assert occupied.is_dir()


@pytest.mark.parametrize(
    "error_shape",
    ["message", "path", "errno", "errno_and_path", "errno_and_pathlike", "bytes", "empty_strerror"],
)
def test_receipt_write_diagnostic(homes, monkeypatch, capsys, error_shape):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    receipt = _paths.migration_receipt_path()
    replace = os.replace
    attempted = []
    original = OSError(errno.EIO, "", receipt)
    write_receipt = home_migrate._write_receipt
    detail = (
        os.strerror(errno.EIO)
        if error_shape == "empty_strerror"
        else "injected receipt I/O failure"
    )

    def fail_replace(source, dest):
        if dest != receipt:
            return replace(source, dest)
        attempted.append(source)
        if error_shape == "message":
            raise OSError(detail)
        if error_shape == "path":
            raise OSError(None, detail, source)
        if error_shape == "errno":
            raise OSError(errno.EIO, detail)
        if error_shape == "errno_and_path":
            raise OSError(errno.EIO, detail, str(source))
        if error_shape == "bytes":
            raise OSError(errno.EIO, detail, os.fsencode(source))
        if error_shape == "empty_strerror":
            original.filename = source
            raise original
        raise OSError(errno.EIO, detail, source)

    def check_error(*args, **kwargs):
        try:
            return write_receipt(*args, **kwargs)
        except OSError as error:
            if error_shape == "empty_strerror":
                assert error.errno == errno.EIO
                assert error.__cause__ is original
            raise

    monkeypatch.setattr(home_migrate, "_write_receipt", check_error)
    monkeypatch.setattr(os, "replace", fail_replace)
    assert run(apply=True) == EXIT_FAILURE
    (staging,) = attempted
    err = capsys.readouterr().err
    assert err.count(str(staging)) == 1
    assert f"{staging}: {detail}" in err
    assert "Errno None" not in err
    assert "Path(" not in err
    assert os.sep * 2 not in err
    assert _paths.read_migration_receipt() is None


def test_receipt_write_failure_is_reported_not_claimed_as_done(homes, monkeypatch, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0  # an earlier success receipt exists
    (legacy / "requests.jsonl").write_text('{"i":1}\n')

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(home_migrate, "_write_receipt", full)
    capsys.readouterr()
    assert run(apply=True) == EXIT_FAILURE
    captured = capsys.readouterr()
    assert "receipt could not be written (disk full)" in captured.err
    assert "✅" not in captured.out + captured.err and "Done." not in captured.out
    assert (canonical / "requests.jsonl").read_text() == '{"i":1}\n'  # the merge itself ran
    assert _paths.read_migration_receipt() is None  # and the earlier receipt does not stand in
    assert "split home" in _boundary_row(capsys)["message"]

    (legacy / "requests.jsonl").write_text('{"i":1}\n{"i":2}\n')
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["outcome"] == "unrecorded" and report["receipt"] == "failed"
    assert report["unresolved"] == [] and "disk full" in captured.err


def test_conflict_with_failed_receipt_write_still_says_not_finished(homes, monkeypatch, capsys):
    legacy, canonical = homes
    _schema_conflict(legacy, canonical)

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(home_migrate, "_write_receipt", full)
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["outcome"] == "incomplete" and report["receipt"] == "failed"
    assert run(apply=True) == EXIT_FAILURE
    err = capsys.readouterr().err
    assert "not finished" in err and "disk full" in err


def test_retry_after_resolving_the_conflict_finishes_and_stays_finished(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _schema_conflict(legacy, canonical)
    assert run(apply=True) == EXIT_FAILURE
    assert _boundary_row(capsys)["status"] == "warn"
    # The user rebuilds the canonical table with the legacy schema, keeping its rows.
    conn = sqlite3.connect(canonical / "execution_ledger.db")
    conn.executescript(
        "CREATE TABLE ledger_new (k TEXT PRIMARY KEY, v INTEGER);"
        "INSERT INTO ledger_new (k, v) SELECT k, v FROM ledger;"
        "DROP TABLE ledger;"
        "ALTER TABLE ledger_new RENAME TO ledger;"
    )
    conn.close()
    assert run(apply=True) == 0
    assert ledger_keys(canonical / "execution_ledger.db") == ["a", "b", "c"]
    assert ledger_keys(legacy / "execution_ledger.db") == ["a", "b"]
    assert _paths.read_migration_receipt()["status"] == "complete"
    row = _boundary_row(capsys)
    assert row["status"] == "pass" and "migrated on" in row["message"]
    assert run(apply=True, as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "complete"
    assert {i["action"] for i in report["items"]} == {"SKIP-identical"}


def test_receipt_completeness_rules():
    from tokenpak import _paths

    complete = _paths.migration_receipt_complete
    assert not complete(None)
    assert complete({"summary": {"COPY": 2}})  # written before status existed
    assert not complete({"summary": {"CONFLICT": 1}})
    assert not complete({"unresolved": [{"path": "x"}]})
    assert complete({"status": "complete", "unresolved": [], "summary": {}})
    assert not complete({"status": "incomplete", "summary": {}})
    assert not complete({"status": "something-else", "summary": {}})
    assert not complete({"status": "complete", "summary": {"CONFLICT": 1}})
    assert _paths.migration_unresolved({"unresolved": [{}, {}], "summary": {"CONFLICT": 1}}) == 2
    assert _paths.migration_unresolved(None) == 0
    assert _paths._RECEIPT_CONFLICT == home_migrate.CONFLICT


# --------------------------------------------------------------------------
# Migration-only state: cost.db is carried by migrate but is not a resolver
# state file, so these homes are not a "split home" and have no config.yaml.
# --------------------------------------------------------------------------


def _cost_conflict(legacy, canonical):
    make_db(
        legacy / "cost.db",
        "CREATE TABLE t (a TEXT PRIMARY KEY);",
        [("INSERT INTO t VALUES ('legacy-only')", ())],
    )
    make_db(canonical / "cost.db", "CREATE TABLE t (a TEXT PRIMARY KEY, b TEXT);")


def _assert_keeps_legacy(row):
    detail = row["detail"].lower()
    assert row["status"] == "warn"
    assert "keep" in detail and "tokenpak home migrate" in detail
    assert "remove" not in detail  # no deletion advice for an unfinished migration


def test_cost_db_only_conflict_is_incomplete_and_doctor_keeps_legacy(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _cost_conflict(legacy, canonical)
    assert not _paths.is_split_home()  # nothing here decides which home reads resolve to
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "incomplete" and report["receipt"] == "written"
    assert count(canonical / "cost.db", "t") == 0  # nothing was merged
    assert count(legacy / "cost.db", "t") == 1  # the only copy of that row
    assert not (canonical / "cost.db.legacy").exists()
    assert _paths.read_migration_receipt()["status"] == "incomplete"
    assert _paths.is_migration_incomplete() and not _paths.is_split_home()
    row = _boundary_row(capsys)
    assert "migration incomplete" in row["message"] and "cost.db" in row["detail"]
    _assert_keeps_legacy(row)


def test_old_incomplete_receipt_is_honoured_without_resolver_state(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _cost_conflict(legacy, canonical)
    _old_receipt(legacy, canonical, {"COPY": 1, "CONFLICT": 1})
    assert not _paths.is_split_home() and _paths.is_migration_incomplete()
    row = _boundary_row(capsys)
    assert "migration incomplete: 1 unresolved" in row["message"]
    _assert_keeps_legacy(row)


def test_old_incomplete_receipt_with_state_only_in_one_home(homes, capsys):
    legacy, canonical = homes
    make_db(legacy / "cost.db", "CREATE TABLE t (a TEXT PRIMARY KEY);")
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 1\n")  # canonical alone holds resolver state
    _old_receipt(legacy, canonical, {"CONFLICT": 1})
    row = _boundary_row(capsys)
    assert "migration incomplete" in row["message"]
    _assert_keeps_legacy(row)


def test_cost_db_conflict_with_failed_receipt_write_still_keeps_legacy(homes, monkeypatch, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    _cost_conflict(legacy, canonical)
    _old_receipt(legacy, canonical, {"COPY": 1})  # an earlier success the new run must not leave

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(home_migrate, "_write_receipt", full)
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "incomplete" and report["receipt"] == "failed"
    assert not _paths.migration_receipt_path().exists()  # no receipt of any kind remains
    assert count(legacy / "cost.db", "t") == 1 and count(canonical / "cost.db", "t") == 0
    assert not _paths.is_migration_incomplete()  # nothing recorded, so doctor cannot rely on it
    _assert_keeps_legacy(_boundary_row(capsys))


def test_both_homes_present_fallback_keeps_legacy(homes, capsys):
    legacy, canonical = homes
    _cost_conflict(legacy, canonical)  # never migrated, no receipt
    _assert_keeps_legacy(_boundary_row(capsys))


def test_incomplete_receipt_is_ignored_for_explicit_home_or_missing_legacy(homes, monkeypatch):
    import shutil

    from tokenpak import _paths

    legacy, canonical = homes
    _cost_conflict(legacy, canonical)
    assert run(apply=True) == EXIT_FAILURE
    assert _paths.is_migration_incomplete()
    monkeypatch.setenv("TOKENPAK_HOME", str(canonical.parent / "scoped"))
    assert not _paths.is_migration_incomplete()  # a scoped home is a closed world
    monkeypatch.delenv("TOKENPAK_HOME")
    assert _paths.is_migration_incomplete()
    shutil.rmtree(legacy)  # the user's own decision; nothing is left to protect
    assert not _paths.is_migration_incomplete()


def test_incomplete_receipt_outranks_legacy_active_guidance(homes, capsys):
    from tokenpak import _paths

    legacy, canonical = homes
    # An unreadable legacy database and no canonical state: reads resolve to the legacy home.
    (legacy / "monitor.db").write_bytes(b"SQLite format 3\x00" + b"not a valid SQLite database")
    before = tree_hash(legacy)
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "incomplete" and report["receipt"] == "written"
    assert [u["path"] for u in report["unresolved"]] == ["monitor.db"]
    assert "unreadable" in report["unresolved"][0]["detail"]
    assert tree_hash(legacy) == before  # the only copy is untouched
    assert _paths.is_legacy_active() and _paths.is_migration_incomplete()
    row = _boundary_row(capsys)
    assert "migration incomplete" in row["message"] and "monitor.db" in row["detail"]
    assert "absent" not in row["detail"]  # not the "canonical home is absent" advisory
    _assert_keeps_legacy(row)


# --------------------------------------------------------------------------
# config.yaml merge invariants, for every input:
#   * a config file the migration writes still parses, and holds every setting
#     the canonical file held plus every legacy-only setting at its own path;
#   * a write through a shared YAML anchor or alias never changes another key;
#   * a destination link (symbolic, hard or broken) is never replaced;
#   * a first and a second apply report the same outcome, and doctor never says
#     migrated while a legacy setting is not in the canonical file.
# --------------------------------------------------------------------------

_ABSENT = object()
_PLAIN_LEGACY = "base: 1\nlegacy_only: preserved\n"


def _settings(data, prefix=()):
    """``(path, value)`` for every setting in a parsed config; a mapping is a path."""
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if isinstance(value, dict) and value:
            yield from _settings(value, prefix + (key,))
        else:
            yield prefix + (key,), value


def _setting(data, path):
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return _ABSENT
        data = data[key]
    return data


def _yaml_or_none(text):
    import yaml

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _apply_config_twice(capsys, legacy, canonical):
    """Apply twice, checking the config.yaml invariants after each apply.

    Returns the two exit codes, the two outcomes and the two config.yaml items.
    Values are compared by ``repr`` so ``1``, ``1.0`` and ``True`` stay distinct.
    """
    import yaml

    config = canonical / "config.yaml"
    legacy_text = (legacy / "config.yaml").read_text()
    old = yaml.safe_load(legacy_text) or {}
    before_text = config.read_text() if config.is_file() else None
    before = _yaml_or_none(before_text) if before_text is not None else None
    codes, outcomes, items = [], [], []
    for _ in range(2):
        codes.append(run(apply=True, as_json=True))
        report = json.loads(capsys.readouterr().out)
        outcomes.append(report["outcome"])
        items.append(next(i for i in report["items"] if i["path"] == "config.yaml"))
        text = config.read_text() if config.is_file() else None
        if text != before_text:
            after = yaml.safe_load(text)  # what was written parses
            assert isinstance(after, dict)
            for path, value in _settings(before):  # every canonical setting is kept
                assert repr(_setting(after, path)) == repr(value), path
            for path, value in _settings(old):  # every added setting has its own value
                if _setting(before, path) is _ABSENT:
                    assert repr(_setting(after, path)) == repr(value), path
            for path, value in _settings(after):  # and nothing arrives at another path
                assert repr(value) in (repr(_setting(before, path)), repr(_setting(old, path)))
        final = _yaml_or_none(text) if text is not None else None
        unmigrated = [p for p, v in _settings(old) if repr(_setting(final, p)) != repr(v)]
        if report["outcome"] == "complete":
            assert unmigrated == [] and report["unresolved"] == []
        else:
            entry = {u["path"]: u for u in report["unresolved"]}["config.yaml"]
            if entry["legacy_copy"]:
                assert (canonical / entry["legacy_copy"]).read_text() == legacy_text
        row = _doctor_row(capsys, "home_boundary")
        if unmigrated:
            assert row["status"] == "warn" and "migrated on" not in row["message"]
        else:
            assert row["status"] == "pass" and "migrated on" in row["message"]
    assert codes[0] == codes[1] and outcomes[0] == outcomes[1]  # the outcome is stable
    return codes, outcomes, items


@pytest.mark.parametrize(
    "canonical_text, legacy_text, outcome",
    [
        pytest.param("---\nbase: 1\n...\n", _PLAIN_LEGACY, "complete", id="document-end-marker"),
        pytest.param("--- {base: 1}\n", _PLAIN_LEGACY, "complete", id="document-start-marker"),
        pytest.param('{"base": 1}\n', _PLAIN_LEGACY, "complete", id="flow-mapping"),
        pytest.param(
            "msg: |\n  hi", "msg: hi\nlegacy_only: preserved\n", "complete", id="no-final-newline"
        ),
        pytest.param("~\n", "legacy_only: preserved\n", "complete", id="null-document"),
        pytest.param("---\n...\n", "legacy_only: preserved\n", "complete", id="empty-document"),
        pytest.param("[]\n", "legacy_only: preserved\n", "incomplete", id="not-a-mapping"),
    ],
)
def test_config_merge_never_corrupts_valid_yaml(
    homes, capsys, canonical_text, legacy_text, outcome
):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert outcomes == [outcome, outcome]
    if outcome == "incomplete":
        assert codes == [EXIT_FAILURE, EXIT_FAILURE]
        assert (canonical / "config.yaml").read_text() == canonical_text
        assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    else:
        assert codes == [0, 0] and items[0]["action"] == "MERGE"
        assert not (canonical / "config.yaml.legacy").exists()


@pytest.mark.parametrize(
    "canonical_text, outcome, kept",
    [
        pytest.param("---\nbase: 1\n", "complete", "---\nbase: 1\n", id="document-start-block"),
        pytest.param("base: 1\n---\nother: 2\n", "incomplete", None, id="more-than-one-document"),
        pytest.param("base: 1", "complete", "base: 1\n", id="no-final-newline-plain"),
        pytest.param("", "complete", "", id="empty-file"),
        pytest.param("# mine\n", "complete", "# mine\n", id="comment-only"),
    ],
)
def test_config_merge_forms_that_take_an_append_or_are_kept(
    homes, capsys, canonical_text, outcome, kept
):
    legacy, canonical = homes
    legacy_text = _PLAIN_LEGACY
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    _, outcomes, _ = _apply_config_twice(capsys, legacy, canonical)
    assert outcomes == [outcome, outcome]
    text = (canonical / "config.yaml").read_text()
    if kept is None:  # not one document: kept as it is, legacy copy beside it
        assert text == canonical_text
        assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    else:  # appended, so the file's own lines (and comments) are kept
        assert text.startswith(kept) and text.endswith("legacy_only: preserved\n")


@pytest.mark.parametrize(
    "canonical_text, legacy_text",
    [
        pytest.param(
            "a: &shared\n  x: 1\nb: *shared\n",
            "a:\n  x: 1\n  y: 2\nb:\n  x: 1\n  y: 3\n",
            id="alias-to-mapping",
        ),
        pytest.param(
            "tags: &t [a]\nmore: *t\nsub:\n  k: 1\n",
            "tags: [a]\nmore: [a]\nsub:\n  k: 1\n  n: 2\n",
            id="alias-to-sequence",
        ),
        pytest.param(
            "base: &b\n  x: 1\nlist:\n- *b\n",
            "base:\n  x: 1\n  y: 2\nlist:\n- x: 1\n",
            id="alias-inside-sequence",
        ),
        pytest.param(
            "base: &b\n  sub:\n    x: 1\nchild:\n  <<: *b\n",
            "base:\n  sub:\n    x: 1\nchild:\n  sub:\n    x: 1\n    y: 2\n",
            id="merge-key",
        ),
        pytest.param(
            "outer: &o\n  inner: &i\n    x: 1\ncopy: *o\nother: *i\n",
            "outer:\n  inner:\n    x: 1\n    y: 2\ncopy:\n  inner:\n    x: 1\nother:\n  x: 1\n",
            id="nested-aliases",
        ),
    ],
)
def test_config_merge_never_writes_through_shared_yaml_nodes(
    homes, capsys, canonical_text, legacy_text
):
    legacy, canonical = homes
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [EXIT_FAILURE, EXIT_FAILURE] and outcomes == ["incomplete", "incomplete"]
    assert (canonical / "config.yaml").read_text() == canonical_text
    assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    assert items[0]["action"] == "CONFLICT" and "not added" in items[0]["detail"]
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete" in row["message"]


def test_config_with_anchors_still_takes_whole_missing_sections(homes, capsys):
    legacy, canonical = homes
    canonical_text = "# mine\na: &shared\n  x: 1\nb: *shared\n"
    _config_fixture(
        legacy, canonical, "a:\n  x: 1\nb:\n  x: 1\nextra:\n  enabled: true\n", canonical_text
    )
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [0, 0] and outcomes == ["complete", "complete"]
    assert items[0]["action"] == "MERGE" and "1 setting added: extra" in items[0]["detail"]
    assert (canonical / "config.yaml").read_text().startswith(canonical_text)


@pytest.mark.parametrize(
    "canonical_text, legacy_text, missing, complete",
    [
        pytest.param(
            "node: &a {self: *a, value: 1}\n",
            "node: &a {self: *a, value: 1}\nextra: 2\n",
            ["extra"],
            True,
            id="self-reference",
        ),
        pytest.param(
            "&a\nself: *a\nvalue: 1\n",
            "&a\nself: *a\nvalue: 1\nextra: 2\n",
            ["extra"],
            True,
            id="root-self-reference",
        ),
        pytest.param(
            "a: &a {x: 1}\nb: *a\n",
            "a: &a {x: 1, y: 2}\nb: *a\n",
            ["a.y", "b.y"],
            False,
            id="shared-reference",
        ),
        pytest.param(
            "node: &a {self: *a, value: 1}\n",
            "node: &a {self: *a, value: 1, extra: 2}\n",
            ["node.extra"],
            False,
            id="self-reference-with-nested-setting",
        ),
    ],
)
def test_config_merge_yaml_alias_graphs(
    homes, capsys, canonical_text, legacy_text, missing, complete
):
    """Regression: cycles terminate and shared aliases retain each setting path."""
    import yaml

    legacy, canonical = homes
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    try:
        ignored = home_migrate.shadowed_settings(legacy, canonical)
    except RecursionError:
        pytest.fail("YAML alias traversal raised RecursionError", pytrace=False)
    assert ignored == missing
    before = tree_hash(legacy), tree_hash(canonical)
    item = _items(capsys)["config.yaml"]
    assert (tree_hash(legacy), tree_hash(canonical)) == before
    assert item["action"] == ("MERGE" if complete else "CONFLICT")
    for _ in range(2):
        assert run(apply=True, as_json=True) == (0 if complete else EXIT_FAILURE)
        report = json.loads(capsys.readouterr().out)
        assert report["outcome"] == ("complete" if complete else "incomplete")
        text = (canonical / "config.yaml").read_text()
        if complete:
            assert text.startswith(canonical_text)
            data = yaml.safe_load(text)
            assert data["extra"] == 2
            node = data.get("node", data)
            assert node["self"] is node
            assert home_migrate.shadowed_settings(legacy, canonical) == []
        else:
            assert text == canonical_text
            assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    assert tree_hash(legacy) == before[0]


@pytest.mark.parametrize(
    "canonical_key, legacy_key", [("true", "1"), ("1", "true"), ("false", "0"), ("0", "false")]
)
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
def test_config_merge_boolean_integer_keys_stay_distinct(
    homes, capsys, canonical_key, legacy_key, nested
):
    """Regression: equal Python keys of different YAML types are not migrated."""
    import yaml

    legacy, canonical = homes
    prefix = "section:\n  " if nested else ""
    canonical_text = f"{prefix}{canonical_key}: same\n"
    legacy_text = f"{prefix}{legacy_key}: same\n"
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    key = next(iter(yaml.safe_load(f"{legacy_key}: same")))
    name = ("section." if nested else "") + str(key)
    assert home_migrate.shadowed_settings(legacy, canonical) == [name]
    for _ in range(2):
        assert run(apply=True, as_json=True) == EXIT_FAILURE
        report = json.loads(capsys.readouterr().out)
        assert report["outcome"] == "incomplete"
        assert report["unresolved"][0]["path"] == "config.yaml"
        assert (canonical / "config.yaml").read_text() == canonical_text
        assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    assert (legacy / "config.yaml").read_text() == legacy_text


@pytest.mark.parametrize("keys", ["true: first\n1: second\n", "false: first\n0: second\n"])
@pytest.mark.parametrize("collision_in", ["legacy", "canonical"])
def test_config_merge_preserves_keys_colliding_within_one_document(
    homes, capsys, keys, collision_in
):
    """Regression: parsing must not silently discard a differently typed key."""
    legacy, canonical = homes
    legacy_text, canonical_text = (
        (keys, "extra: 2\n") if collision_in == "legacy" else ("extra: 2\n", keys)
    )
    _config_fixture(legacy, canonical, legacy_text, canonical_text)
    assert run(apply=True, as_json=True) == EXIT_FAILURE
    assert json.loads(capsys.readouterr().out)["outcome"] == "incomplete"
    assert (canonical / "config.yaml").read_text() == canonical_text
    assert (canonical / "config.yaml.legacy").read_text() == legacy_text
    assert (legacy / "config.yaml").read_text() == legacy_text


def test_config_setting_counts_only_when_its_own_value_arrives(homes, capsys):
    legacy, canonical = homes
    _config_fixture(
        legacy, canonical, "retries: true\nratio: 1.0\nextra: 2\n", "retries: 1\nratio: 1\n"
    )
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [EXIT_FAILURE, EXIT_FAILURE] and outcomes == ["incomplete", "incomplete"]
    assert (
        items[0]["action"] == "MERGE" and "canonical kept for retries, ratio" in items[0]["detail"]
    )
    assert (canonical / "config.yaml.legacy").read_text() == (legacy / "config.yaml").read_text()


def _managed_config(tmp_path, text):
    managed = tmp_path / "managed"
    managed.mkdir(exist_ok=True)
    (managed / "dest.yaml").write_text(text)
    return managed / "dest.yaml"


@pytest.mark.parametrize("through_directory_link", [False, True], ids=["file-link", "dir-link"])
def test_config_symlink_is_kept_as_that_link(homes, tmp_path, capsys, through_directory_link):
    legacy, canonical = homes
    target = _managed_config(tmp_path, "base: 1\n")
    (legacy / "config.yaml").write_text("base: 1\nmissing: added\n")
    canonical.mkdir()
    link = str(Path("../managed/dest.yaml"))
    if through_directory_link:  # the link reaches the managed file through a linked directory
        _make_symlink(tmp_path / "linked-dir", target.parent, target_is_directory=True)
        link = str(tmp_path / "linked-dir" / "dest.yaml")
    _make_symlink(canonical / "config.yaml", link)
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [EXIT_FAILURE, EXIT_FAILURE] and outcomes == ["incomplete", "incomplete"]
    assert _readlink(canonical / "config.yaml") == link  # still the same link
    assert target.read_text() == "base: 1\n"  # and nothing written through it
    assert (canonical / "config.yaml.legacy").read_text() == "base: 1\nmissing: added\n"
    assert "canonical is a link" in items[0]["detail"]


def test_config_symlink_to_a_directory_is_kept(homes, tmp_path, capsys):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("base: 1\n")
    canonical.mkdir()
    (tmp_path / "a-directory").mkdir()
    _make_symlink(canonical / "config.yaml", tmp_path / "a-directory", target_is_directory=True)
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [EXIT_FAILURE, EXIT_FAILURE] and outcomes == ["incomplete", "incomplete"]
    assert _readlink(canonical / "config.yaml") == str(tmp_path / "a-directory")
    assert items[0]["action"] == "CONFLICT"


def test_config_hard_link_is_not_detached(homes, tmp_path, capsys):
    legacy, canonical = homes
    target = _managed_config(tmp_path, "base: 1\n")
    (legacy / "config.yaml").write_text("base: 1\nmissing: added\n")
    canonical.mkdir()
    os.link(target, canonical / "config.yaml")
    codes, outcomes, items = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [EXIT_FAILURE, EXIT_FAILURE] and outcomes == ["incomplete", "incomplete"]
    assert os.path.samefile(target, canonical / "config.yaml")
    assert target.read_text() == "base: 1\n"
    assert "canonical is a link" in items[0]["detail"]


def test_canonical_home_link_stays_a_link_and_takes_the_merge(homes, tmp_path, capsys):
    import yaml

    legacy, canonical = homes
    real = tmp_path / "real-home"
    real.mkdir()
    _make_symlink(canonical, real, target_is_directory=True)
    (legacy / "config.yaml").write_text("base: 1\nmissing: added\n")
    (real / "config.yaml").write_text("base: 1\n")
    codes, outcomes, _ = _apply_config_twice(capsys, legacy, canonical)
    assert codes == [0, 0] and outcomes == ["complete", "complete"]
    assert _readlink(canonical) == str(real)
    assert yaml.safe_load((real / "config.yaml").read_text()) == {"base": 1, "missing": "added"}


@pytest.mark.parametrize("name", ["config.yaml", "fleet.yaml", "monitor.db"])
def test_broken_destination_link_is_never_replaced(homes, tmp_path, capsys, name):
    legacy, canonical = homes
    if name.endswith(".db"):
        make_db(legacy / name, LEDGER, [(LEDGER_ROW, ("a", 1))])
    else:
        (legacy / name).write_text("base: 1\nmissing: added\n")
    canonical.mkdir()
    gone = str(tmp_path / "gone" / name)
    _make_symlink(canonical / name, gone)
    for _ in range(2):
        assert run(apply=True, as_json=True) == EXIT_FAILURE
        report = json.loads(capsys.readouterr().out)
        assert report["outcome"] == "incomplete"
        entry = {u["path"]: u for u in report["unresolved"]}[name]
        assert "broken symbolic link" in entry["detail"]
        assert _readlink(canonical / name) == gone and not os.path.lexists(gone)
    side = canonical / f"{name}.legacy"
    if name.endswith(".db"):
        assert not side.exists()  # nothing copied; the legacy home keeps the only copy
    else:
        assert side.read_text() == (legacy / name).read_text()
    row = _boundary_row(capsys)
    assert row["status"] == "warn" and "migration incomplete" in row["message"]


def test_doctor_boundary_text_follows_the_canonical_dirname(tmp_path, monkeypatch, capsys):
    from tokenpak import _paths

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    monkeypatch.setattr(_paths, "CANONICAL_DIRNAME", ".tpk-next")
    legacy = tmp_path / _paths.LEGACY_DIRNAME
    canonical = tmp_path / ".tpk-next"
    legacy.mkdir()
    canonical.mkdir()
    _file_conflict(legacy, canonical)
    assert run(apply=True) == EXIT_FAILURE
    row = _boundary_row(capsys)
    assert row["message"].startswith("~/.tpk-next/ boundary")
    assert "migration incomplete" in row["message"]


def test_config_merge_follows_the_canonical_config_name(homes, monkeypatch, capsys):
    import yaml

    from tokenpak import _paths

    legacy, canonical = homes
    monkeypatch.setattr(_paths, "CONFIG_CANONICAL", "fleet.yaml")
    (legacy / "fleet.yaml").write_text("who: me\nextra: 1\n")
    canonical.mkdir()
    (canonical / "fleet.yaml").write_text("who: me\n")
    row = _doctor_row(capsys, "home_config")
    assert row and "extra" in row["detail"] and "fleet.yaml" in row["message"]
    assert run(apply=True) == 0
    assert yaml.safe_load((canonical / "fleet.yaml").read_text()) == {"who": "me", "extra": 1}
    assert not (canonical / "fleet.yaml.legacy").exists()


# --------------------------------------------------------------------------
# Dry run and Doctor: activity is read from locks and changes no file
# --------------------------------------------------------------------------

# Statements a second process runs and then holds; writers hold a write lock.
_HOLDS = {
    "none": None,
    "reader": "BEGIN; SELECT count(*) FROM t",
    "immediate": "BEGIN IMMEDIATE",
    "exclusive": "BEGIN EXCLUSIVE",
    "exclusive-mode": "PRAGMA locking_mode=EXCLUSIVE; BEGIN; INSERT INTO t VALUES ('x'); COMMIT",
}
_WRITERS = {"immediate", "exclusive", "exclusive-mode"}

_HOLDER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
for statement in sys.argv[2].split("; "):
    conn.execute(statement).fetchall()
print("held", flush=True)
sys.stdin.read()
"""

# A WAL writer that dies without closing: its -wal keeps committed frames and
# its -shm stays, so a connection that closes last would checkpoint and delete them.
_DEAD_WAL_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute("CREATE TABLE t (a TEXT)")
for i in range(50):
    conn.execute("INSERT INTO t VALUES (?)", (str(i) * 50,))
os._exit(0)
"""


@contextlib.contextmanager
def _held(db: Path, holds: str | None):
    """Another process holds *holds* on *db* until the block ends."""
    if holds is None:
        yield
        return
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, os.fsencode(db), holds],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        yield
    finally:
        child.communicate(timeout=10)
        assert child.returncode == 0


def _dead_wal_writer(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-c", _DEAD_WAL_WRITER, os.fsencode(db)], check=True)
    assert Path(f"{db}-wal").stat().st_size > 0 and Path(f"{db}-shm").exists()


def _closed_wal_db(db: Path) -> None:
    """A WAL database whose last connection closed: no -wal and no -shm on disk."""
    db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("CREATE TABLE t (a TEXT)")
        conn.commit()
    assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()


def _sqlite_files(*databases: Path) -> dict[str, tuple[int, str] | None]:
    """Presence, size and digest of each database and its -wal, -shm and -journal."""
    files = {}
    for db in databases:
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(f"{db}{suffix}")
            if path.exists():
                data = path.read_bytes()
                files[str(path)] = (len(data), hashlib.sha256(data).hexdigest())
            else:
                files[str(path)] = None
    return files


@pytest.mark.parametrize("holds", list(_HOLDS))
@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_dry_run_and_doctor_read_real_write_locks_and_change_no_database(
    real_linux_idle_check, monkeypatch, capsys, journal, holds
):
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    # Only the lock reading is under test: another process has these files open.
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    held = canonical / "companion" / "journal.db"
    if journal == "wal":
        _dead_wal_writer(held)
    else:
        make_db(held, "CREATE TABLE t (a TEXT)")
    quiet = canonical / "usage.db"
    _closed_wal_db(quiet)
    busy = holds in _WRITERS
    message = "companion/journal.db is locked by another connection"
    with _held(held, _HOLDS[holds]):
        before = _sqlite_files(held, quiet)
        assert run(as_json=True) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["outcome"] == "planned"
        assert report["busy"] == ([message] if busy else [])
        assert "idle_check_error" not in report, report.get("idle_check_error")
        assert _sqlite_files(held, quiet) == before
        assert run() == 0
        assert (message in capsys.readouterr().out) == busy
        assert _sqlite_files(held, quiet) == before
        row = _doctor_row(capsys, "home_migration_idle")
        assert _sqlite_files(held, quiet) == before
        run_doctor()
        output = capsys.readouterr().out
        assert _sqlite_files(held, quiet) == before
        if busy:
            assert row["status"] == "warn"
            assert row["message"] == f"Home migration: TokenPak is in use: {message}"
            assert message in output
            # The probe released only its own test lock: the writer still holds its lock.
            with pytest.raises(home_migrate._Busy):
                home_migrate._check_unlocked(held)
        else:
            assert row is None and "home_migration_idle" not in output
            assert "TokenPak is in use" not in output


@pytest.mark.parametrize(
    ("state", "probed"),
    [
        ("pending", True),
        ("incomplete", True),
        ("complete", False),
        ("legacy-written-after", True),
        ("unreadable-epoch", True),
        ("overridden", False),
        ("blank-override", True),
        ("dangling", False),
        ("legacy-file", False),
    ],
)
def test_doctor_checks_migration_activity_only_while_a_migration_is_due(
    homes, tmp_path, monkeypatch, capsys, state, probed
):
    from tokenpak import _paths
    from tokenpak.cli.commands import update_apply
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = homes
    if state == "dangling":
        (legacy / "config.yaml").write_text("a: 1\n")
        _make_symlink(canonical, tmp_path / "missing", target_is_directory=True)
    elif state == "legacy-file":
        # `home migrate` has nothing to migrate when ~/.tokenpak is not a directory.
        legacy.rmdir()
        legacy.write_text("not a home\n")
        canonical.mkdir()
        (canonical / "config.yaml").write_text("a: 1\n")
        assert run(as_json=True) == 0
        assert json.loads(capsys.readouterr().out)["message"] == "nothing to migrate"
    elif state == "incomplete":
        _schema_conflict(legacy, canonical)
        assert run(apply=True) == EXIT_FAILURE
        assert _paths.is_migration_incomplete()
    else:
        _split_fixture(legacy, canonical)
        if state in ("complete", "legacy-written-after", "unreadable-epoch"):
            assert run(apply=True) == 0
            assert _paths.is_migrated_home()
    if state == "legacy-written-after":
        future = os.path.getmtime(canonical / "home-migrated.json") + 100
        os.utime(legacy / "config.yaml", (future, future))
        assert _paths.legacy_written_since_migration() == ["config.yaml"]
    elif state == "unreadable-epoch":
        receipt = _paths.read_migration_receipt()
        receipt["epoch"] = "soon"
        _paths.migration_receipt_path().write_text(json.dumps(receipt))
        assert _paths.migration_receipt_complete(_paths.read_migration_receipt())
        assert _paths.legacy_written_since_migration() is None
    elif state == "overridden":
        custom = tmp_path / "custom"
        custom.mkdir()
        monkeypatch.setenv("TOKENPAK_HOME", str(custom))
    elif state == "blank-override":
        # A blank TOKENPAK_HOME is unset, as every home lookup reads it.
        monkeypatch.setenv("TOKENPAK_HOME", "  ")
        assert _paths.is_split_home()
    capsys.readouterr()
    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    results = {}
    for active in (False, True):
        reason = "recent request" if active else None
        monkeypatch.setattr(update_apply, "busy_reason", lambda reason=reason: reason)
        code = run_doctor(output_json=True)
        out = capsys.readouterr().out
        data = json.loads(out[out.index("{") :])
        rows = [c for c in data["checks"] if c["check"] == "home_migration_idle"]
        results[active] = code, data["exit_code"], data["summary"], rows
    assert results[False][3] == []
    if probed:
        [row] = results[True][3]
        assert row["status"] == "warn"
        assert row["message"] == (
            "Home migration: TokenPak is in use: the proxy is in use (recent request)"
        )
    else:
        # Ordinary use of a finished migration, a custom home, a dangling
        # canonical link or a legacy path that is not a directory changes no
        # Doctor row, count or exit code.
        assert results[True] == results[False]


def test_unexpected_idle_probe_error_is_reported_with_both_homes(homes, monkeypatch, capsys):
    # A probe failure of any kind leaves the dry run its plan and reports the
    # check as unverifiable, with the homes it was checking.
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    (legacy / "settings.yaml").write_text("b: 2\n")

    def broken(*args, **kwargs):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(home_migrate, "busy_reasons", broken)
    problem = f"{legacy} -> {canonical}: probe failed"
    before = tree_hash(legacy), tree_hash(canonical)
    assert run(as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "planned" and report["busy"] == []
    assert report["idle_check_error"] == problem
    assert run() == 0
    assert f"Note: the idle check could not complete: {problem}" in capsys.readouterr().out
    row = _doctor_row(capsys, "home_migration_idle")
    assert row["status"] == "warn"
    assert row["message"] == f"Home migration idle check could not complete: {problem}"
    run_doctor()
    assert f"Home migration idle check could not complete: {problem}" in capsys.readouterr().out
    assert (tree_hash(legacy), tree_hash(canonical)) == before


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _assert_no_surrogates(value):
    if isinstance(value, str):
        assert not _LONE_SURROGATE.search(value), ascii(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            _assert_no_surrogates(key)
            _assert_no_surrogates(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_surrogates(item)


def _undecodable(parent: Path, name: bytes) -> Path:
    """*parent* / *name*, where *name* holds bytes that are not UTF-8."""
    return Path(os.fsdecode(os.path.join(os.fsencode(parent), name)))


@pytest.fixture
def byte_names():
    # Other platforms do not keep filename bytes that are not UTF-8.
    if sys.platform != "linux":
        pytest.skip("requires Linux filenames that are not UTF-8")


def test_undecodable_denied_entry_reads_escaped_in_every_output(
    real_linux_idle_check, byte_names, capsys
):
    from tokenpak import _paths
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = real_linux_idle_check
    (legacy / "config.yaml").write_text("a: 1\n")
    companion = canonical / "companion"
    companion.mkdir(parents=True)
    denied = _undecodable(companion, b"\xff-denied")
    denied.mkdir()
    shown = f"{companion}/\\xff-denied"
    problem = f"{shown}: [Errno 13] Permission denied"
    denied.chmod(0)
    try:
        # pytest's capture encodes strictly as UTF-8, as a UTF-8 terminal may.
        assert run() == 0
        output = capsys.readouterr().out
        assert "idle check could not complete" in output and problem in output
        assert run(as_json=True) == 0
        report = json.loads(capsys.readouterr().out)
        _assert_no_surrogates(report)
        assert report["outcome"] == "planned" and report["busy"] == []
        assert report["idle_check_error"].startswith(problem)

        run_doctor()
        output = capsys.readouterr().out
        assert f"Home migration idle check could not complete: {problem}" in output
        row = _doctor_row(capsys, "home_migration_idle")
        _assert_no_surrogates(row)
        assert row["status"] == "warn" and problem in row["message"]

        assert run(apply=True) == EXIT_FAILURE
        output = capsys.readouterr().out
        assert shown in output and not _LONE_SURROGATE.search(output)
        receipt = _paths.read_migration_receipt()
        assert receipt["status"] == "incomplete"
        assert [entry["path"] for entry in receipt["unresolved"]] == ["."]
        assert os.fsdecode(b"\xff-denied") in receipt["unresolved"][0]["detail"]
        # The migration is incomplete, so Doctor checks again and shows the name escaped.
        run_doctor()
        output = capsys.readouterr().out
        assert "migration incomplete" in output and not _LONE_SURROGATE.search(output)
        assert f"Home migration idle check could not complete: {problem}" in output
        row = _doctor_row(capsys, "home_migration_idle")
        _assert_no_surrogates(row)
        assert row["status"] == "warn" and problem in row["message"]
    finally:
        denied.chmod(0o700)
    assert os.listdir(os.fsencode(companion)) == [b"\xff-denied"]
    assert not (canonical / "config.yaml").exists()


def test_plan_shows_undecodable_names_escaped_and_unicode_names_unchanged(
    homes, byte_names, capsys
):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text("a: 1\n")
    companion = legacy / "companion"
    companion.mkdir()
    _undecodable(companion, b"notes-\xfd.jsonl").write_text('{"id":1}\n')
    (companion / "café-日本.jsonl").write_text('{"id":2}\n')
    _undecodable(legacy, b"note-\xfe.txt").write_text("x\n")
    (legacy / "résumé-日本.txt").write_text("y\n")
    names = {
        "companion/notes-\\xfd.jsonl",
        "companion/café-日本.jsonl",
        "note-\\xfe.txt",
        "résumé-日本.txt",
    }
    before = tree_hash(legacy)
    assert run() == 0
    output = capsys.readouterr().out
    assert all(name in output for name in names) and not _LONE_SURROGATE.search(output)
    assert run(as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    _assert_no_surrogates(report)
    assert names <= {item["path"] for item in report["items"]}
    assert not canonical.exists()

    assert run(apply=True) == 0
    output = capsys.readouterr().out
    assert all(name in output for name in names) and not _LONE_SURROGATE.search(output)
    # The files copied keep their real names; the legacy home is untouched.
    assert sorted(os.listdir(os.fsencode(canonical / "companion"))) == sorted(
        [b"notes-\xfd.jsonl", "café-日本.jsonl".encode()]
    )
    assert _undecodable(canonical / "companion", b"notes-\xfd.jsonl").read_text() == '{"id":1}\n'
    assert not _undecodable(canonical, b"note-\xfe.txt").exists()
    assert tree_hash(legacy) == before


@pytest.mark.parametrize("held_name", [b"held.db", b"held-\xfe.db"], ids=["ascii", "undecodable"])
def test_busy_apply_with_a_denied_undecodable_entry_keeps_the_earlier_receipt(
    real_linux_idle_check, byte_names, capsys, held_name
):
    from tokenpak import _paths

    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0
    capsys.readouterr()
    receipt = _paths.migration_receipt_path()
    previous = receipt.read_bytes()
    assert json.loads(previous)["status"] == "complete"
    companion = canonical / "companion"
    held = _undecodable(companion, held_name)
    make_db(held, "CREATE TABLE t (a TEXT)")
    denied = _undecodable(companion, b"\xff-denied")
    denied.mkdir()
    (legacy / "config.yaml").write_text("a: 2\n")
    before = tree_hash(legacy), tree_hash(canonical)
    with _held(held, "BEGIN IMMEDIATE"):
        denied.chmod(0)
        try:
            code = run(apply=True)
            output = capsys.readouterr()
        finally:
            denied.chmod(0o700)
    assert code == EXIT_BUSY
    assert receipt.read_bytes() == previous
    assert (tree_hash(legacy), tree_hash(canonical)) == before
    shown = "companion/" + held_name.decode("ascii", "backslashreplace")
    assert f"{shown} is locked by another connection" in output.err
    assert "TokenPak is in use. Nothing was changed." in output.err and not output.out
    assert not _LONE_SURROGATE.search(output.err)


def test_cli_text_output_survives_undecodable_names_on_a_strict_utf8_stream(tmp_path, byte_names):
    if os.geteuid() == 0:
        pytest.skip("requires non-root filesystem permissions")
    home = tmp_path / "home"
    legacy, canonical = home / ".tokenpak", home / ".tpk"
    legacy.mkdir(parents=True)
    (legacy / "config.yaml").write_text("a: 1\n")
    _undecodable(legacy, b"note-\xfe.txt").write_text("x\n")
    (canonical / "companion").mkdir(parents=True)
    denied = _undecodable(canonical / "companion", b"\xff-denied")
    denied.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        PYTHONIOENCODING="utf-8:strict",
        PYTHONUTF8="0",
        TOKENPAK_PORT="1",  # nothing listens here
    )
    denied.chmod(0)
    try:
        results = {
            command: subprocess.run(
                [sys.executable, "-m", "tokenpak", *command.split()],
                capture_output=True,
                env=env,
                cwd=tmp_path,
                timeout=120,
            )
            for command in ("home migrate", "doctor")
        }
    finally:
        denied.chmod(0o700)
    for command, result in results.items():
        assert b"Traceback" not in result.stderr, (command, result.stderr.decode(errors="replace"))
        assert result.returncode == 0, (command, result.stderr.decode(errors="replace"))
        output = result.stdout.decode("utf-8")
        assert f"{canonical}/companion/\\xff-denied: [Errno 13] Permission denied" in output
    assert "note-\\xfe.txt" in results["home migrate"].stdout.decode("utf-8")


def test_preview_without_a_lock_reader_says_so_and_apply_still_checks(homes, monkeypatch, capsys):
    from tokenpak.cli.commands import update_apply
    from tokenpak.cli.commands.doctor import run_doctor

    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    database = canonical / "monitor.db"
    make_db(database, "CREATE TABLE requests (id INTEGER)")
    monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    monkeypatch.setattr(update_apply, "busy_reason", lambda: None)
    monkeypatch.setattr(update_apply, "sample", lambda: {"up": False})
    problem = (
        f"{database}: this platform cannot check for a SQLite write lock without opening "
        "the database"
    )
    before = tree_hash(canonical)
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "fcntl", None)
        patch.setitem(sys.modules, "msvcrt", None)
        assert run(as_json=True) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["idle_check_error"] == problem and report["busy"] == []
        run_doctor()
        assert f"Home migration idle check could not complete: {problem}" in capsys.readouterr().out
        assert tree_hash(canonical) == before
        # --apply opens the database to take the write lock, so it still checks.
        assert run(apply=True) == 0
    assert "idle check" not in capsys.readouterr().err


@pytest.mark.parametrize("holds", ["none", "reader", "immediate", "exclusive"])
@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_windows_lock_reader_asks_only_for_bytes_readers_do_not_hold(
    tmp_path, monkeypatch, journal, holds
):
    if sys.platform != "linux":
        pytest.skip("emulates Windows byte locks with POSIX record locks")
    import fcntl
    import types

    events = []

    def locking(fd, mode, length):
        # Stands in for msvcrt.locking, which works from the file position.
        start = os.lseek(fd, 0, os.SEEK_CUR)
        if mode == fake.LK_UNLCK:
            fcntl.lockf(fd, fcntl.LOCK_UN, length, start)
            events.append(("unlocked", start, length))
            return
        assert mode == fake.LK_NBLCK
        try:
            fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, length, start)
        except OSError:
            events.append(("refused", start, length))
            raise OSError(errno.EACCES, "Permission denied") from None
        events.append(("locked", start, length))

    fake = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking)
    db = tmp_path / "state.db"
    if journal == "wal":
        _closed_wal_db(db)
    else:
        make_db(db, "CREATE TABLE t (a TEXT)")
    busy = holds in _WRITERS
    with _held(db, _HOLDS[holds]):
        before = _sqlite_files(db)
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "fcntl", None)
            patch.setitem(sys.modules, "msvcrt", fake)
            with pytest.raises(home_migrate._Busy) if busy else contextlib.nullcontext():
                home_migrate._check_no_writer(db)
        assert _sqlite_files(db) == before
    # PENDING and RESERVED of the database, then the WAL writer byte of its -shm.
    ranges = [(start, length) for _, start, length in events]
    expected = [(0x40000000, 2)] + ([(120, 1)] if journal == "wal" and holds != "none" else [])
    assert sorted(set(ranges)) == sorted(expected)
    assert any(event == "refused" for event, _, _ in events) == busy
    # Every lock taken is released at once.
    for index, (event, start, length) in enumerate(events):
        if event == "locked":
            assert events[index + 1] == ("unlocked", start, length)


# Holds a POSIX write lock on bytes of a file (argv: path, start, length) until stdin closes.
_BYTE_LOCK_HOLDER = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)
fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, int(sys.argv[3]), int(sys.argv[2]))
print("held", flush=True)
sys.stdin.read()
"""

# Prints whether another process holds a lock on bytes of a file (argv: path, start, length).
_BYTE_LOCK_READER = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)
try:
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, int(sys.argv[3]), int(sys.argv[2]))
except OSError:
    print("held")
else:
    print("free")
"""


@contextlib.contextmanager
def _byte_lock_held(path: Path, start: int, length: int):
    """Another process holds a POSIX write lock on bytes of *path* until the block ends."""
    child = subprocess.Popen(
        [sys.executable, "-c", _BYTE_LOCK_HOLDER, os.fsencode(path), str(start), str(length)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.readline() == b"held\n"
        yield
    finally:
        child.stdin.close()
        child.wait(timeout=60)


def _byte_lock_state(path: Path, start: int, length: int) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _BYTE_LOCK_READER, os.fsencode(path), str(start), str(length)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize("sidecar", ["directory", "fifo", "locked-fifo", "dangling", "denied"])
def test_preview_lock_reader_handles_unusual_shm_files(
    real_linux_idle_check, tmp_path, monkeypatch, capsys, sidecar
):
    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    db = canonical / "usage.db"
    _closed_wal_db(db)
    shm = Path(f"{db}-shm")
    if sidecar == "directory":
        shm.mkdir()
    elif sidecar in ("fifo", "locked-fifo"):
        os.mkfifo(shm)
    elif sidecar == "dangling":
        _make_symlink(shm, tmp_path / "missing")
    else:
        shm.write_bytes(bytes(32768))
        shm.chmod(0)
    try:
        # SQLite cannot use a -shm that is not a regular file, so a lock on its
        # WAL writer byte is not a SQLite writer.
        held = sidecar == "locked-fifo"
        with _byte_lock_held(shm, 120, 1) if held else contextlib.nullcontext():
            assert run(as_json=True) == 0
            report = json.loads(capsys.readouterr().out)
    finally:
        if sidecar == "denied":
            shm.chmod(0o600)
    assert report["busy"] == []
    if sidecar == "denied":
        assert report["idle_check_error"] == f"{db}: [Errno 13] Permission denied: '{shm}'"
    else:
        assert "idle_check_error" not in report, report.get("idle_check_error")


@pytest.mark.parametrize("held_here", ["database", "shm"])
def test_lock_reader_keeps_locks_this_process_holds_on_its_own_files(tmp_path, held_here):
    # Reading a lock opens and closes a descriptor, and closing any descriptor
    # of a file drops every POSIX lock this process holds on it. The reader
    # refuses a database or -shm that this process has open, whoever calls it.
    if sys.platform != "linux":
        pytest.skip("lists this process's descriptors through /proc/self/fd")
    import fcntl

    db = tmp_path / "state.db"
    make_db(db, "CREATE TABLE t (a TEXT)")
    shm = Path(f"{db}-shm")
    if held_here == "database":
        # BEGIN IMMEDIATE holds SQLite's RESERVED byte.
        target, start = db, 0x40000001
        holder = sqlite3.connect(db, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        release = holder.close
    else:
        # This process holds the WAL writer byte of a -shm without the database open.
        target, start = shm, 120
        shm.write_bytes(bytes(32768))
        fd = os.open(shm, os.O_RDWR)
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, start)

        def release():
            os.close(fd)

    def files():
        # Reading a file here would drop the locks this test holds, so compare stat only.
        found = {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = os.stat(f"{db}{suffix}")
            except FileNotFoundError:
                found[suffix] = None
            else:
                found[suffix] = (info.st_size, info.st_mtime_ns)
        return found

    try:
        assert _byte_lock_state(target, start, 1) == "held"
        before = files()
        with pytest.raises(OSError) as caught:
            home_migrate._check_no_writer(db)
        assert str(caught.value) == (
            f"{target} is already open in this process, and reading it would release "
            "this process's SQLite locks on it"
        )
        assert files() == before
        assert _byte_lock_state(target, start, 1) == "held"
    finally:
        release()
    assert _byte_lock_state(target, start, 1) == "free"


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_preview_lock_reader_follows_a_linked_database(
    real_linux_idle_check, tmp_path, monkeypatch, journal
):
    legacy, canonical = real_linux_idle_check
    canonical.mkdir()
    target = tmp_path / "elsewhere" / "usage.db"
    if journal == "wal":
        _closed_wal_db(target)
    else:
        make_db(target, "CREATE TABLE t (a TEXT)")
    link = canonical / "usage.db"
    _make_symlink(link, target)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    with _held(target, "BEGIN IMMEDIATE"):
        before = _sqlite_files(target, link)
        assert home_migrate.busy_reasons(legacy, canonical, wait=False, read_only=True) == [
            "usage.db is locked by another connection"
        ]
        assert _sqlite_files(target, link) == before
    assert home_migrate.busy_reasons(legacy, canonical, wait=False, read_only=True) == []


# Reads the files in another process: opening them here would drop this process's locks.
_DIGESTS = """
import hashlib, json, os, sys
files = {}
for db in sys.argv[1:]:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = db + suffix
        if os.path.exists(path):
            with open(path, "rb") as handle:
                data = handle.read()
            files[path] = [len(data), hashlib.sha256(data).hexdigest()]
        else:
            files[path] = None
print(json.dumps(files))
"""

# Whether the locks of a connection in the test process still hold: a rollback
# journal reader's SHARED lock refuses an exclusive lock, and a WAL connection's
# SHARED lock keeps another connection that closes from deleting -wal and -shm.
_LOCKS_HOLD = """
import os, sqlite3, sys
db, journal = sys.argv[1], sys.argv[2]
conn = sqlite3.connect(db, timeout=0, isolation_level=None)
if journal == "delete":
    try:
        conn.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as error:
        print(error)
    else:
        conn.execute("ROLLBACK")
        print("exclusive lock taken")
else:
    conn.execute("SELECT count(*) FROM t").fetchone()
    conn.close()
    kept = os.path.exists(db + "-wal") and os.path.exists(db + "-shm")
    print("kept" if kept else "deleted")
"""


def _elsewhere(script: str, *args: object) -> str:
    argv = [sys.executable, "-c", script, *(os.fsencode(a) for a in args)]
    return subprocess.run(argv, capture_output=True, check=True, text=True).stdout.strip()


@pytest.mark.timeout(180)
@pytest.mark.parametrize("holds", [None, "BEGIN IMMEDIATE"])
def test_cli_probe_reads_locks_with_no_home_file_open_in_its_process(
    real_linux_idle_check, tmp_path, holds
):
    # One-shot commands run the probe before Doctor or the dry run open a home
    # database, so the probe reads the locks and reports no unverifiable file.
    import tokenpak

    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    journal = canonical / "companion" / "journal.db"
    _dead_wal_writer(journal)
    quiet = canonical / "usage.db"
    _closed_wal_db(quiet)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    root = str(Path(tokenpak.__file__).resolve().parents[1])
    env.update(HOME=str(tmp_path), TOKENPAK_PORT="1", PYTHONIOENCODING="utf-8")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [root, env.get("PYTHONPATH")]))
    busy = [
        f"a running process has {os.path.realpath(journal)} open (a companion session is active)",
        "companion/journal.db is locked by another connection",
    ]

    def cli(*argv):
        done = subprocess.run(
            [sys.executable, "-m", "tokenpak", *argv],
            capture_output=True,
            cwd=tmp_path,
            env=env,
            text=True,
            timeout=150,
        )
        assert "already open in this process" not in done.stdout + done.stderr
        return done

    with _held(journal, holds):
        before = _elsewhere(_DIGESTS, journal, quiet)
        plan = cli("home", "migrate", "--json")
        assert plan.returncode == 0, plan.stderr
        report = json.loads(plan.stdout)
        assert report["busy"] == (busy if holds else [])
        assert "idle_check_error" not in report, report.get("idle_check_error")
        assert _elsewhere(_DIGESTS, journal, quiet) == before
        doctor = cli("doctor", "--json")
        checks = json.loads(doctor.stdout[doctor.stdout.index("{") :])["checks"]
        rows = checks.values() if isinstance(checks, dict) else checks
        row = next((c for c in rows if c.get("check") == "home_migration_idle"), None)
        if holds:
            assert row["status"] == "warn", row
            assert row["message"] == f"Home migration: TokenPak is in use: {'; '.join(busy)}"
        else:
            assert row is None, row
        assert _elsewhere(_DIGESTS, journal, quiet) == before


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_preview_lock_reader_keeps_the_locks_this_process_holds(
    real_linux_idle_check, monkeypatch, capsys, journal
):
    # Closing any descriptor of a file drops every POSIX lock this process holds
    # on it. A connection this process already has open, such as one an earlier
    # operation left open in `tokenpak exec`, keeps its locks: the probe reports
    # that database as unverifiable instead of opening it.
    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    db = canonical / "companion" / "journal.db"
    if journal == "wal":
        _closed_wal_db(db)
    else:
        make_db(db, "CREATE TABLE t (a TEXT)")
    probe = home_migrate._preview_idle_check
    checked = []

    def watched(*args):
        before = _elsewhere(_DIGESTS, db)
        result = probe(*args)
        checked.append((_elsewhere(_DIGESTS, db) == before, _elsewhere(_LOCKS_HOLD, db, journal)))
        return result

    monkeypatch.setattr(home_migrate, "_preview_idle_check", watched)
    held = sqlite3.connect(db, isolation_level=None)
    try:
        if journal == "delete":
            held.execute("BEGIN")
        held.execute("SELECT count(*) FROM t").fetchone()
        assert run(as_json=True) == 0
        report = json.loads(capsys.readouterr().out)
        row = _doctor_row(capsys, "home_migration_idle")
        assert run() == 0
        output = capsys.readouterr().out
        assert held.execute("SELECT count(*) FROM t").fetchone() == (0,)
    finally:
        held.close()
    expected = "database is locked" if journal == "delete" else "kept"
    assert checked == [(True, expected)] * 3
    problem = (
        f"{db}: {db} is already open in this process, and reading it would release "
        "this process's SQLite locks on it"
    )
    assert report["busy"] == []
    assert report["idle_check_error"] == problem
    assert row["status"] == "warn"
    assert row["message"] == f"Home migration idle check could not complete: {problem}"
    assert problem in output


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("listing", ["/proc/self/fd", "/dev/fd", None])
def test_preview_lock_reader_lists_this_process_files_or_reports_it_cannot(
    real_linux_idle_check, monkeypatch, listing, held
):
    legacy, canonical = real_linux_idle_check
    _split_fixture(legacy, canonical)
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    db = canonical / "usage.db"
    make_db(db, "CREATE TABLE t (a TEXT)")
    listdir = os.listdir
    listed = []

    def only(path="."):
        if path in ("/proc/self/fd", "/dev/fd"):
            if path != listing:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
            listed.append(path)
        return listdir(path)

    monkeypatch.setattr(os, "listdir", only)
    fd = os.open(db, os.O_RDONLY) if held else None
    try:
        result = home_migrate._preview_idle_check(legacy, canonical)
    finally:
        if fd is not None:
            os.close(fd)
    if listing is None:
        problem = "cannot list the files this process has open (no /proc/self/fd or /dev/fd)"
        assert result == ([], f"{db}: {problem}")
    elif held:
        problem = (
            f"{db} is already open in this process, and reading it would release "
            "this process's SQLite locks on it"
        )
        assert result == ([], f"{db}: {problem}")
        assert set(listed) == {listing}
    else:
        assert result == ([], None)
        assert set(listed) == {listing}


@pytest.mark.parametrize("content", ["old-schema", "no-requests-table", "bad-side-tables"])
def test_doctor_closes_monitor_db_when_its_queries_fail(homes, capsys, content):
    # A connection left for the garbage collector keeps a descriptor of
    # monitor.db in this process, so a later probe here could not read its lock.
    import gc

    from tokenpak.cli.commands.doctor import run_doctor

    if not hasattr(os, "fork"):
        pytest.skip("lists this process's descriptors through /proc/self/fd or /dev/fd")
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    db = canonical / "monitor.db"
    if content == "old-schema":
        make_db(db, "CREATE TABLE requests (id INTEGER)")
    elif content == "bad-side-tables":
        # The schema and budget checks find their tables but cannot read them.
        make_db(
            db,
            "CREATE TABLE requests (id INTEGER); CREATE TABLE schema_version (x);"
            " CREATE TABLE budget_alerts (x);",
        )
    else:
        make_db(db, "CREATE TABLE other (id INTEGER)")
    enabled = gc.isenabled()
    gc.disable()
    try:
        run_doctor()
        output = capsys.readouterr().out
        held = home_migrate._open_here()
    finally:
        if enabled:
            gc.enable()
    assert "could not" in output
    if content == "bad-side-tables":
        assert "DB schema version   could not check:" in output
        assert "Budget controller   could not check:" in output
    info = db.stat()
    assert (info.st_dev, info.st_ino) not in held


@pytest.mark.parametrize(
    "text, shown",
    [
        ("plain/\u00e9/\U0001f600", "plain/\u00e9/\U0001f600"),
        ("a\udc80b", "a\\x80b"),
        ("a\udcffb", "a\\xffb"),
        ("a\udc7fb", "a\\udc7fb"),
        ("a\ud800b", "a\\ud800b"),
        ("a\udfffb", "a\\udfffb"),
    ],
)
def test_shown_escapes_every_lone_surrogate_and_keeps_valid_unicode(text, shown):
    # Undecodable POSIX filename bytes arrive as U+DC80..U+DCFF; a Windows name
    # can hold any unpaired UTF-16 surrogate, which Python keeps as it is.
    assert home_migrate._shown(text) == shown
    tree = home_migrate._shown_tree({text: [text, 1, None, True, 2.5]})
    assert tree == {shown: [shown, 1, None, True, 2.5]}
    json.dumps(tree, ensure_ascii=False).encode("utf-8")
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    home_migrate._emit(text, file=stream)
    stream.flush()
    assert stream.buffer.getvalue().decode("utf-8") == shown + os.linesep


def _strict_doctor(home: Path, cwd: Path, *args: str, **env_extra: str):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TOKENPAK_") and key != "ANTHROPIC_BASE_URL"
    }
    env.update(
        HOME=str(home),
        PYTHONIOENCODING="utf-8:strict",
        PYTHONUTF8="0",
        TOKENPAK_PORT="1",  # nothing listens here
    )
    env.update(env_extra)
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", "doctor", *args],
        capture_output=True,
        env=env,
        cwd=cwd,
        timeout=120,
    )
    assert b"Traceback" not in result.stderr, (args, result.stderr.decode(errors="replace"))
    output = result.stdout.decode("utf-8")
    _assert_no_surrogates(output)
    return output


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_doctor_escapes_every_claude_code_result_field(homes, monkeypatch, capsys, as_json):
    # The Claude Code checks build their message, remediation and detail from
    # settings and paths; Doctor escapes each field it prints, whichever one
    # carries an undecodable name.
    from tokenpak.cli.commands import doctor, doctor_claude_code

    def checks(output_json=False, verbose=False):
        return 1, [
            {"check": "cc_pass", "status": "pass", "message": "passed \udcfd", "detail": ""},
            {
                "check": "cc_\udcff",
                "status": "fail",
                "message": "message \udcff",
                "remediation": "remediation \udcfe",
                "detail": "detail \udc80\nsecond \ud800",
            },
        ]

    monkeypatch.setattr(doctor_claude_code, "run_claude_code_checks", checks)
    doctor.run_doctor(output_json=as_json, verbose=True, claude_code=True)
    output = capsys.readouterr().out
    _assert_no_surrogates(output)
    if as_json:
        report = json.loads(output)
        _assert_no_surrogates(report)
        (row,) = [check for check in report["checks"] if check["check"] == "cc_\\xff"]
        assert row["status"] == "fail"
        assert row["message"] == "message \\xff"
        assert row["detail"] == "detail \\x80\nsecond \\ud800"
        (row,) = [check for check in report["checks"] if check["check"] == "cc_pass"]
        assert row["message"] == "passed \\xfd"
    else:
        assert "passed \\xfd" in output
        assert "message \\xff" in output
        assert "→ remediation \\xfe" in output
        assert "detail \\x80" in output
        assert "second \\ud800" in output


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
def test_doctor_writes_every_line_on_a_strict_utf8_stream(tmp_path, byte_names):
    # Doctor prints paths and setting values outside its check rows too: the
    # --fix receipts, the --verbose env issues and the Claude Code results.
    home = _undecodable(tmp_path, b"home-\xff")
    canonical = home / ".tpk"
    canonical.mkdir(parents=True)
    shown = home_migrate._shown(str(canonical))
    assert "\\xff" in shown

    output = _strict_doctor(home, tmp_path, "--fix")
    assert f"Created {shown}/cache" in output
    assert (canonical / "cache").is_dir()

    config = canonical / "config.yaml"
    config.write_text("a: [\n")
    output = _strict_doctor(home, tmp_path, "--fix")
    assert f"Backed up invalid config → {shown}/config.yaml.bak" in output
    assert f"Created {shown}/config.yaml" in output
    assert (canonical / "config.yaml.bak").read_text() == "a: [\n"
    assert config.read_text(encoding="utf-8") == generate_default_yaml()

    output = _strict_doctor(home, tmp_path, "--verbose", TOKENPAK_PORT="1\udcff")
    assert "→ TOKENPAK_PORT=1\\xff is not a port from 1 to 65535" in output

    url = "http://127.0.0.1:1/\udcff"
    output = _strict_doctor(home, tmp_path, "--claude-code", "--verbose", ANTHROPIC_BASE_URL=url)
    assert "Claude Code" in output
    output = _strict_doctor(home, tmp_path, "--claude-code", "--json", ANTHROPIC_BASE_URL=url)
    report = json.loads(output)
    _assert_no_surrogates(report)
    assert any("\\xff" in json.dumps(check, ensure_ascii=False) for check in report["checks"])


@pytest.mark.parametrize(
    "value, port, shown",
    [
        (None, 8766, None),
        ("", 8766, None),
        ("8767", 8767, None),
        (" 8766 ", 8766, None),
        ("abc", 8766, "abc"),
        ("1.5", 8766, "1.5"),
        ("-1", 8766, "-1"),
        ("1\udcff", 8766, "1\\xff"),
        ("1" + "0" * 400, 8766, "1" + "0" * 400),
    ],
    ids=["unset", "empty", "set", "spaces", "text", "fraction", "negative", "undecodable", "huge"],
)
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_doctor_reads_every_proxy_port_setting(
    homes, monkeypatch, capsys, value, port, shown, as_json
):
    # A TOKENPAK_PORT that is not a port stops neither Doctor nor its proxy
    # probe: the probe uses 8766, as the migration idle check does, and the env
    # check reports the setting. A correct port is no conflict.
    from tokenpak.cli.commands import doctor

    if value is None:
        monkeypatch.delenv("TOKENPAK_PORT", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_PORT", value)
    asked: list[str] = []

    def refuse(url, *args, **kwargs):
        asked.append(url)
        raise OSError("no proxy in this test")

    monkeypatch.setattr(doctor.urllib.request, "urlopen", refuse)
    code = doctor.run_doctor(verbose=True, output_json=as_json)
    assert code in (0, 1, 2)
    output = capsys.readouterr().out
    _assert_no_surrogates(output)
    # Both proxy probes use the port: the health check and the degradation
    # check, whose error handler would hide a crash in reading the setting.
    assert f"http://127.0.0.1:{port}/health" in asked
    assert f"http://127.0.0.1:{port}/degradation" in asked
    if as_json:
        checks = {check["check"]: check for check in json.loads(output)["checks"]}
        assert f"port {port}" in checks["proxy_health"]["message"]
        env_row = checks.get("env_conflicts")
        env_text = env_row["detail"] if env_row else ""
    else:
        assert f"port {port}" in output
        env_text = output
    if shown is None:
        assert "TOKENPAK_PORT=" not in env_text
    else:
        assert f"TOKENPAK_PORT={shown} is not a port" in env_text


@pytest.mark.parametrize("apply", [False, True], ids=["plan", "apply"])
@pytest.mark.parametrize(
    "rel",
    [
        ".tpk/requests.jsonl",
        ".tpk/fleet.yaml.legacy",
        ".tpk/config.yaml.legacy",
        ".tpk/recall.db.legacy",
        ".tokenpak/requests.jsonl",
    ],
)
def test_special_file_is_reported_on_every_platform(homes, monkeypatch, capsys, rel, apply):
    """As above, with a file that only claims to be a FIFO, so nothing can block."""
    legacy, canonical = homes
    special = legacy.parent / rel
    name = special.name.removesuffix(".legacy")
    if name.endswith(".db"):
        name = f"companion/{name}"
        special = canonical / f"{name}.legacy"
        _fts_db(legacy / name, ["legacy"])
        _fts_db(canonical / name, ["canonical"])
    else:
        canonical.mkdir()
        (legacy / name).write_bytes(b"mine: legacy\nextra: true\n")
        (canonical / name).write_bytes(b"mine: canonical\n")
    if not special.exists():
        special.write_bytes(b"special")
    before = tree_hash(legacy), tree_hash(canonical)
    real = Path.stat

    def fifo(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        if path != special:
            return result
        return os.stat_result((stat.S_IFIFO | 0o600, *result[1:]))

    monkeypatch.setattr(Path, "stat", fifo)
    assert run(apply=apply, as_json=True) == (EXIT_FAILURE if apply else 0)
    [conflict] = json.loads(capsys.readouterr().out)["unresolved"]
    assert conflict["path"] == name and "is a FIFO, socket or device" in conflict["detail"]
    monkeypatch.undo()
    (canonical / "home-migrated.json").unlink(missing_ok=True)
    # A database is backed up before the merge is tried.
    shutil.rmtree(canonical / "backups", ignore_errors=True)
    assert (tree_hash(legacy), tree_hash(canonical)) == before
