# SPDX-License-Identifier: Apache-2.0
"""Tests for tokenpak._paths — home resolution and the under() contract.

Covers P-PATHS-01a (resolver + fail-loud subdir enum) and P-PATHS-01b
(``dispatch`` subdir extension).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak import _paths


@pytest.fixture
def monitor_path(tmp_path, monkeypatch):
    scoped = tmp_path / "scoped # % café"
    scoped.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(scoped))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    return scoped / "monitor.db"


def _wal_files(db):
    return [db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")]


def _file_contents(paths):
    return [path.read_bytes() if path.exists() else None for path in paths]


def _seed_monitor_writer(writer):
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, payload BLOB)")
    writer.execute("INSERT INTO requests (id) VALUES (1)")
    writer.commit()
    assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    writer.execute("INSERT INTO requests (id) VALUES (2)")
    writer.commit()


@pytest.mark.parametrize("shm_present", [True, False], ids=["with-shm", "without-shm"])
@pytest.mark.parametrize("resolve", ["read", "write", "diagnostics"])
def test_monitor_resolver_preserves_offline_wal(tmp_path, monitor_path, shm_present, resolve):
    # The writer only ever opens the donor. Its private copy becomes a fixture
    # with committed WAL frames and no process holding any of its SQLite locks.
    donor = tmp_path / "donor.db"
    with closing(sqlite3.connect(donor)) as writer:
        _seed_monitor_writer(writer)
        db_bytes, wal_bytes, shm_bytes = _file_contents(_wal_files(donor))
    assert wal_bytes and shm_bytes
    main_only = tmp_path / "main-only.db"
    main_only.write_bytes(db_bytes)
    with closing(sqlite3.connect(main_only)) as conn:
        assert conn.execute("SELECT id FROM requests").fetchall() == [(1,)]

    source_files = _wal_files(monitor_path)
    for path, contents in zip(
        source_files, (db_bytes, wal_bytes, shm_bytes if shm_present else None)
    ):
        if contents is not None:
            path.write_bytes(contents)
    before = _file_contents(source_files)
    if resolve == "diagnostics":
        entries = _paths.monitor_db_candidates()
        assert entries == [
            {"path": str(monitor_path), "exists": True, "valid": True, "rows": 2, "selected": True}
        ]
    else:
        assert _paths.monitor_db(mode=resolve) == monitor_path
    assert _file_contents(source_files) == before


def test_monitor_resolver_reads_live_wal_and_writer_continues(monitor_path):
    with closing(sqlite3.connect(monitor_path)) as writer:
        _seed_monitor_writer(writer)
        wal = _wal_files(monitor_path)[1]
        committed_size = wal.stat().st_size
        writer.execute("PRAGMA cache_size=1")
        writer.execute("INSERT INTO requests VALUES (3, zeroblob(65536))")
        assert wal.stat().st_size > committed_size
        assert _paths.monitor_db(mode="read") == monitor_path
        assert _paths.monitor_db_candidates()[0]["rows"] == 2
        writer.commit()
        assert _paths.monitor_db_candidates()[0]["rows"] == 3
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        writer.execute("INSERT INTO requests (id) VALUES (4)")
        writer.commit()
        assert _paths.monitor_db_candidates()[0]["rows"] == 4


def test_monitor_resolver_finds_schema_committed_only_in_wal(tmp_path, monitor_path):
    donor = tmp_path / "schema-donor.db"
    with closing(sqlite3.connect(donor)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY)")
        writer.execute("INSERT INTO requests VALUES (1)")
        writer.commit()
        db_bytes, wal_bytes, _ = _file_contents(_wal_files(donor))
    main, wal, shm = _wal_files(monitor_path)
    main.write_bytes(db_bytes)
    wal.write_bytes(wal_bytes)
    assert _paths.monitor_db() == monitor_path
    assert _paths.monitor_db_candidates()[0]["rows"] == 1
    assert _file_contents((main, wal, shm)) == [db_bytes, wal_bytes, None]


def test_monitor_wal_staging_retries_after_checkpoint(tmp_path, monitor_path, monkeypatch):
    donor = tmp_path / "checkpoint-donor.db"
    with closing(sqlite3.connect(donor)) as writer:
        _seed_monitor_writer(writer)
        db_bytes, wal_bytes, _ = _file_contents(_wal_files(donor))
    main, wal, _ = _wal_files(monitor_path)
    main.write_bytes(db_bytes)
    wal.write_bytes(wal_bytes)
    copyfile = _paths.shutil.copyfile
    post_checkpoint = None

    def checkpoint_after_main_copy(source, target):
        nonlocal post_checkpoint
        result = copyfile(source, target)
        if source == main and post_checkpoint is None:
            with closing(sqlite3.connect(main)) as conn:
                assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            post_checkpoint = _file_contents(_wal_files(monitor_path))
        return result

    monkeypatch.setattr(_paths.shutil, "copyfile", checkpoint_after_main_copy)
    snapshot = tmp_path / "snapshot.db"
    _paths._stage_monitor_files(main, snapshot)
    assert post_checkpoint is not None and post_checkpoint[1:] == [None, None]
    assert _file_contents(_wal_files(snapshot)) == post_checkpoint
    with closing(sqlite3.connect(snapshot)) as conn:
        assert conn.execute("SELECT id FROM requests ORDER BY id").fetchall() == [(1,), (2,)]
    assert _file_contents(_wal_files(monitor_path)) == post_checkpoint


def test_monitor_resolver_recovers_hot_rollback_journal_privately(monitor_path):
    # Force SQLite to spill an uncommitted change into the database, then
    # exit without closing the connection so the rollback journal is hot.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import os, sqlite3, sys; "
            "db = sqlite3.connect(sys.argv[1]); "
            "db.execute('CREATE TABLE requests (value BLOB)'); "
            "db.execute('INSERT INTO requests VALUES (zeroblob(16384))'); db.commit(); "
            "db.execute('PRAGMA cache_size=1'); "
            "db.execute('UPDATE requests SET value=randomblob(16384)'); "
            "db.execute('INSERT INTO requests VALUES (zeroblob(16384))'); "
            "os._exit(0)",
            str(monitor_path),
        ],
        check=True,
    )
    journal = monitor_path.with_name(monitor_path.name + "-journal")
    assert journal.read_bytes()[:8] == bytes.fromhex("d9 d5 05 f9 20 a1 63 d7")
    files = _wal_files(monitor_path) + [journal]
    before = _file_contents(files)
    assert _paths.monitor_db() == monitor_path
    assert _paths.monitor_db_candidates()[0]["rows"] == 1
    assert _file_contents(files) == before


@pytest.mark.parametrize("invalid_kind", ["missing", "short", "non-sqlite", "wrong-schema"])
def test_monitor_resolver_skips_invalid_override(monitor_path, monkeypatch, invalid_kind):
    override = monitor_path.with_name("override.db")
    monkeypatch.setenv("TOKENPAK_DB", str(override))
    if invalid_kind == "short":
        override.write_bytes(b"short")
    elif invalid_kind == "non-sqlite":
        override.write_bytes(b"x" * 120)
    elif invalid_kind == "wrong-schema":
        with closing(sqlite3.connect(override)) as conn:
            conn.execute("CREATE TABLE other (id INTEGER)")
    with closing(sqlite3.connect(monitor_path)) as conn:
        conn.execute("CREATE TABLE requests (id INTEGER)")
        conn.execute("INSERT INTO requests VALUES (1)")
        conn.commit()

    files = _wal_files(override) + _wal_files(monitor_path)
    before = _file_contents(files)
    assert _paths.monitor_db() == monitor_path
    assert _paths.monitor_db("write") == monitor_path
    rejected, selected = _paths.monitor_db_candidates()
    assert rejected == {
        "path": str(override),
        "exists": invalid_kind != "missing",
        "valid": False,
        "rows": 0,
        "selected": False,
    }
    assert selected == {
        "path": str(monitor_path),
        "exists": True,
        "valid": True,
        "rows": 1,
        "selected": True,
    }
    assert _file_contents(files) == before


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Isolate HOME and clear the TOKENPAK_HOME override for each test."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv(_paths.ENV_VAR, raising=False)
    return tmp_path


# ---------------------------------------------------------------------------
# Home resolution order
# ---------------------------------------------------------------------------


def test_resolved_home_env_override(fake_home, monkeypatch):
    override = fake_home / "sandbox-home"
    monkeypatch.setenv(_paths.ENV_VAR, str(override))
    assert _paths.resolved_home() == override
    assert _paths.home() == override  # alias parity


def test_resolved_home_canonical_when_present(fake_home):
    (fake_home / _paths.CANONICAL_DIRNAME).mkdir()
    assert _paths.resolved_home() == fake_home / _paths.CANONICAL_DIRNAME


def test_resolved_home_legacy_only_when_canonical_absent(fake_home):
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()
    # canonical absent + legacy present -> legacy
    assert _paths.resolved_home() == fake_home / _paths.LEGACY_DIRNAME
    assert _paths.is_legacy() is True


def test_resolved_home_prefers_canonical_over_legacy(fake_home):
    (fake_home / _paths.CANONICAL_DIRNAME).mkdir()
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()
    assert _paths.resolved_home() == fake_home / _paths.CANONICAL_DIRNAME
    assert _paths.is_legacy() is False


def test_resolved_home_canonical_when_neither_and_does_not_create(fake_home):
    canonical = fake_home / _paths.CANONICAL_DIRNAME
    assert _paths.resolved_home() == canonical
    assert not canonical.exists()  # read-only resolution


# ---------------------------------------------------------------------------
# ensure_home() — mode 0700, idempotent
# ---------------------------------------------------------------------------


def test_ensure_home_creates_with_mode_0700(fake_home):
    h = _paths.ensure_home()
    assert h.exists()
    assert (os.stat(h).st_mode & 0o777) == 0o700


def test_ensure_home_idempotent(fake_home):
    first = _paths.ensure_home()
    second = _paths.ensure_home()
    assert first == second
    assert second.exists()


# ---------------------------------------------------------------------------
# under() — allowed subdirs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subdir", ["templates", "companion", "pro"])
def test_under_allows_std33_subdirs(fake_home, subdir):
    assert _paths.under(subdir) == _paths.resolved_home() / subdir


def test_under_allows_adopted_subdir_paks(fake_home):
    # paks/ is in active use (pak.py) though not yet in the canonical layout.
    assert _paths.under("paks") == _paths.resolved_home() / "paks"


def test_under_allows_multi_segment_under_subdir(fake_home):
    assert _paths.under("companion", "journal.db") == (
        _paths.resolved_home() / "companion" / "journal.db"
    )
    assert _paths.under("pro", "state", "multipak") == (
        _paths.resolved_home() / "pro" / "state" / "multipak"
    )


@pytest.mark.parametrize(
    "fname",
    ["config.json", "config.yaml", "license.json", "pricing.json", "alert_state.json"],
)
def test_under_allows_top_level_files(fake_home, fname):
    # The resolver contract sanctions under("file") for top-level files.
    assert _paths.under(fname) == _paths.resolved_home() / fname


# ---------------------------------------------------------------------------
# under() — fail-loud on unknown subdirs
# ---------------------------------------------------------------------------


def test_under_rejects_unknown_subdir(fake_home):
    with pytest.raises(ValueError, match="unknown TokenPak home subdir"):
        _paths.under("nonexistent")


def test_under_rejects_typod_subdir(fake_home):
    with pytest.raises(ValueError):
        _paths.under("compaion")  # typo of "companion"


def test_under_rejects_empty(fake_home):
    with pytest.raises(ValueError):
        _paths.under()


def test_under_does_not_create_directory(fake_home):
    p = _paths.under("companion")
    assert not p.exists()  # pure-path helper


# ---------------------------------------------------------------------------
# dispatch/ subdir (canonical layout amendment, approved 2026-05-20)
# ---------------------------------------------------------------------------


def test_under_allows_dispatch(fake_home):
    """dispatch/ is a canonical layout subdir."""
    assert _paths.under("dispatch") == _paths.resolved_home() / "dispatch"


def test_under_allows_dispatch_multi_segment(fake_home):
    assert _paths.under("dispatch", "runs.db") == (_paths.resolved_home() / "dispatch" / "runs.db")


# ---------------------------------------------------------------------------
# Legacy-tree resolution stability.
#
# The suite previously exercised ensure_home() only against a clean install, so
# nothing covered the case that matters most: a machine that already has state
# in ~/.tokenpak. Creating the canonical directory there used to flip home()
# onto an empty directory, and every read followed it — including the license,
# which meant activating Pro on an upgraded install read back as Free.
# ---------------------------------------------------------------------------


@pytest.fixture
def legacy_install(fake_home):
    """A home that already holds state in the legacy location."""
    legacy = fake_home / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    (legacy / "config.yaml").write_text("mode: hybrid\n")
    (legacy / "license.json").write_text("{}\n")
    return legacy


def test_ensure_home_does_not_move_a_legacy_install(legacy_install):
    """ensure_home() must not relocate an install that already has state."""
    before = _paths.home()
    _paths.ensure_home()
    assert _paths.home() == before == legacy_install


def test_ensure_home_hardens_the_home_that_is_actually_used(legacy_install):
    """The 0700 guarantee has to land on the directory holding the secrets."""
    legacy_install.chmod(0o775)
    _paths.ensure_home()
    assert (legacy_install.stat().st_mode & 0o777) == 0o700


def test_reads_and_writes_agree_on_a_legacy_install(legacy_install):
    """A split resolver is what produced the proxy.pid and license defects."""
    assert _paths.home() == _paths.write_home() == legacy_install
    _paths.ensure_home()
    assert _paths.home() == _paths.write_home() == legacy_install


def test_empty_canonical_does_not_outrank_populated_legacy(legacy_install):
    """Existence is not evidence: an empty ~/.tpk means nothing lives there."""
    (legacy_install.parent / _paths.CANONICAL_DIRNAME).mkdir()
    assert _paths.home() == legacy_install
    assert _paths.under("license.json") == legacy_install / "license.json"


def test_populated_canonical_wins_over_legacy(legacy_install):
    """Once state exists canonically — after migration — canonical leads."""
    canonical = legacy_install.parent / _paths.CANONICAL_DIRNAME
    canonical.mkdir()
    (canonical / "config.yaml").write_text("mode: hybrid\n")
    assert _paths.home() == canonical
    assert _paths.write_home() == canonical


def test_fresh_install_still_starts_canonical(fake_home):
    """The original defect: a first-run marker must not pin a new install."""
    _paths.ensure_home()
    (_paths.write_home() / ".seen_intro").write_text("x")
    assert _paths.home() == fake_home / _paths.CANONICAL_DIRNAME
    assert _paths.write_home() == fake_home / _paths.CANONICAL_DIRNAME


def test_empty_legacy_only_still_follows_presence_order(fake_home):
    """The presence order is unchanged where neither home holds state."""
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()
    assert _paths.home() == fake_home / _paths.LEGACY_DIRNAME
    # ...but nothing new is started there.
    assert _paths.write_home() == fake_home / _paths.CANONICAL_DIRNAME


# ---------------------------------------------------------------------------
# The read/write split must not let a leftover directory capture an install.
#
# Keying resolution on content fixed one bug and opened another: if *any* file
# counts as state, then anything that writes into a stale ~/.tokenpak converts
# a canonical install to a legacy one, permanently. These pin both halves —
# what counts as state, and that writes never go through the read resolver.
# ---------------------------------------------------------------------------


def test_stray_file_does_not_make_a_home(fake_home):
    """A Finder visit or an editor lockfile is not an installation."""
    canonical = fake_home / _paths.CANONICAL_DIRNAME
    canonical.mkdir()
    (canonical / ".DS_Store").write_bytes(b"\x00")
    legacy = fake_home / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    (legacy / "license.json").write_text("{}")

    assert _paths.home() == legacy
    assert _paths.write_home() == legacy


def test_stray_file_does_not_capture_a_canonical_install(fake_home):
    """The same rule in the other direction — junk in legacy takes nothing."""
    canonical = fake_home / _paths.CANONICAL_DIRNAME
    canonical.mkdir()
    (canonical / "config.yaml").write_text("mode: hybrid\n")
    legacy = fake_home / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    (legacy / "some-unrelated-file").write_text("x")

    assert _paths.home() == canonical
    assert _paths.write_home() == canonical


def test_empty_legacy_never_captures_new_writes(fake_home):
    """A leftover empty ~/.tokenpak must not decide where new state goes."""
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()

    assert _paths.write_home() == fake_home / _paths.CANONICAL_DIRNAME
    assert _paths.write_under("license.json") == (
        fake_home / _paths.CANONICAL_DIRNAME / "license.json"
    )


def test_write_under_never_returns_legacy_for_a_new_install(fake_home):
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()
    for name in ("license.json", "config.yaml", "proxy.pid"):
        assert _paths.write_under(name).parent == fake_home / _paths.CANONICAL_DIRNAME


def test_write_under_follows_an_existing_legacy_install(fake_home):
    legacy = fake_home / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    (legacy / "config.yaml").write_text("mode: hybrid\n")
    assert _paths.write_under("license.json") == legacy / "license.json"


def test_write_under_honours_the_override(fake_home, monkeypatch):
    override = fake_home / "sandbox"
    monkeypatch.setenv(_paths.ENV_VAR, str(override))
    assert _paths.write_under("license.json") == override / "license.json"


def test_write_under_is_fail_loud_like_under(fake_home):
    with pytest.raises(ValueError):
        _paths.write_under("compaion")


# ---------------------------------------------------------------------------
# The migration advisory has to agree with resolution, or the users this
# rescues are never told they are on legacy paths.
# ---------------------------------------------------------------------------


def test_migration_advisory_fires_for_a_rescued_legacy_install(fake_home):
    legacy = fake_home / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    (legacy / "config.yaml").write_text("mode: hybrid\n")
    (fake_home / _paths.CANONICAL_DIRNAME).mkdir()  # empty — the rescued shape

    assert _paths.home() == legacy
    assert _paths.is_legacy_active() is True
    assert _paths.needs_migration() is True


def test_migration_advisory_silent_on_a_canonical_install(fake_home):
    canonical = fake_home / _paths.CANONICAL_DIRNAME
    canonical.mkdir()
    (canonical / "config.yaml").write_text("mode: hybrid\n")

    assert _paths.is_legacy_active() is False
    assert _paths.needs_migration() is False


def test_empty_legacy_that_reads_resolve_to_is_still_worth_migrating(fake_home):
    """The one shape where reads and writes disagree — say so.

    A leftover empty ``~/.tokenpak`` is where reads land (presence order) while
    writes correctly start canonical. Nothing is lost, but the two resolvers
    disagree until it is moved or removed, so the advisory fires.
    """
    (fake_home / _paths.LEGACY_DIRNAME).mkdir()

    assert _paths.home() == fake_home / _paths.LEGACY_DIRNAME
    assert _paths.write_home() == fake_home / _paths.CANONICAL_DIRNAME
    assert _paths.needs_migration() is True
    assert _paths.is_legacy_active() is True
