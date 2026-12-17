# SPDX-License-Identifier: Apache-2.0
"""The CLI and SDK should see the same registry, including on a fresh install."""

import sqlite3
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak import _cli_core, _paths
from tokenpak.core import registry
from tokenpak.core.registry import LEGACY_CWD_DB_PATH, Block, BlockRegistry


def block(path, content="violet checkerboard"):
    return Block(path, "hash", 1, "text", 10, 5, content)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "profile #4 100% café"
    monkeypatch.setenv("TOKENPAK_HOME", str(directory))
    return directory


def inspect_index(action, db=LEGACY_CWD_DB_PATH):
    if action == "status":
        _cli_core.cmd_index(Namespace(db=db, status=True))
    else:
        _cli_core.cmd_search(Namespace(db=db, query="checkerboard", top_k=5, budget=200))


def test_index_status_and_search_share_the_writer_across_directories(
    profile, tmp_path, monkeypatch, capsys
):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "intro.md").write_text("Use a violet checkerboard.", encoding="utf-8")
    before = registry._REGISTRIES.copy()
    _cli_core.cmd_index(Namespace(directory=str(notes), db=LEGACY_CWD_DB_PATH, workers=1))
    assert "Indexed: 1" in capsys.readouterr().out
    monkeypatch.chdir(notes)
    inspect_index("status")
    status = capsys.readouterr().out
    assert str(profile / "registry.db") in status
    assert "Total indexed files: 1" in status
    inspect_index("search")
    assert "violet checkerboard" in capsys.readouterr().out
    assert registry._REGISTRIES == before
    assert not (notes / ".tokenpak").exists()


@pytest.mark.parametrize("action", ["search", "status"])
def test_empty_profile_does_not_use_or_create_another_index(profile, action, capsys):
    legacy = Path(LEGACY_CWD_DB_PATH)
    with BlockRegistry(str(legacy.absolute())) as other:
        other.add_block(block("other.md"))
    inspect_index(action)
    output = capsys.readouterr().out
    assert str(profile / "registry.db") in output
    assert "tokenpak index <directory>" in output
    assert not profile.exists()
    with BlockRegistry() as current:
        assert current.get_stats()["total_files"] == 0
        assert current.db_path == str(profile / "registry.db")


def test_unscoped_legacy_fallback_remains_readable(profile, monkeypatch, caplog, capsys):
    monkeypatch.delenv("TOKENPAK_HOME")
    monkeypatch.setattr(_paths, "home", lambda: profile)
    with BlockRegistry(str(Path(LEGACY_CWD_DB_PATH).absolute())) as other:
        other.add_block(block("legacy.md"))
    inspect_index("search")
    assert "legacy.md" in capsys.readouterr().out
    assert "legacy CWD-relative" in caplog.text
    assert not profile.exists()


@pytest.mark.parametrize("action", ["search", "status"])
def test_missing_explicit_db_creates_nothing(profile, action, capsys):
    path = str(profile / "missing" / "index.db")
    inspect_index(action, path)
    assert path in capsys.readouterr().out
    assert not profile.exists()


@pytest.mark.parametrize("action", ["search", "status"])
@pytest.mark.parametrize("state", ["corrupt", "locked", "other"])
def test_unreadable_index_is_not_repaired_by_observation(profile, action, state, capsys):
    db = Path("elsewhere.db")
    if state == "corrupt":
        db.write_bytes(b"unrelated data")
    before = registry._REGISTRIES.copy()
    with closing(sqlite3.connect(db)) as conn:
        if state != "corrupt":
            conn.execute("CREATE TABLE other (id INTEGER)")
            if state == "locked":
                conn.execute("BEGIN EXCLUSIVE")
        data = db.read_bytes()
        with pytest.raises(SystemExit) as error:
            inspect_index(action, str(db))
        assert error.value.code == 1
        message = capsys.readouterr().err
        assert str(db) in message and "--db" in message
        if state == "locked":
            assert "locked" in message
    assert db.read_bytes() == data
    assert registry._REGISTRIES == before
    assert not profile.exists()


def test_read_only_access_sees_committed_wal_and_cannot_write(profile):
    db = str(profile / "explicit #1 %25.db")
    with BlockRegistry(db) as writer:
        writer.add_block(block("first"))
        with BlockRegistry(db, read_only=True) as reader:
            assert reader.get_stats()["total_files"] == 1
            writer.add_block(block("second"))
            assert [b.path for b in reader.search("violet")] == ["first", "second"]
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.clear()
    assert _cli_core._registry_file_count(db) == 2
    assert not (profile / "registry.db").exists()


def test_readers_skip_migration_and_writer_can_upgrade_old_index(profile, capsys):
    db = Path("old.db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("""CREATE TABLE blocks AS SELECT
            'notes.md' AS path, 'hash' AS content_hash, 1 AS version,
            'text' AS file_type, 10 AS raw_tokens, 5 AS compressed_tokens,
            'checkerboard' AS compressed_content""")
    original = db.read_bytes()
    inspect_index("status", str(db))
    assert "Total indexed files: 1" in capsys.readouterr().out
    inspect_index("search", str(db))
    assert "notes.md" in capsys.readouterr().out
    assert db.read_bytes() == original
    with BlockRegistry(str(db)) as writer:
        assert writer.get_block("notes.md").slice_id
        assert "idx_slice" in {
            r[1] for r in writer._get_connection().execute("PRAGMA index_list(blocks)")
        }


def test_only_top_hits_become_blocks_and_ties_keep_insertion_order(profile, monkeypatch):
    with BlockRegistry() as store:
        with store.batch_transaction() as conn:
            for i in range(200):
                store.add_block_batch(block(f"other-{i}", "blue"), conn)
            for path in ("z/violet", "a/violet", "b/violet"):
                store.add_block_batch(block(path, "blue"), conn)
            store.add_block_batch(block("violet.md", "blue red"), conn)
            store.add_block_batch(block("other.md", "red violet"), conn)
        decoded = []
        decode = store._block_from_row

        def record(row):
            decoded.append(row["path"])
            return decode(row)

        monkeypatch.setattr(store, "_block_from_row", record)
        hits = store.search("RED blue ViOlEt red", top_k=4)
        assert [hit.path for hit in hits] == ["violet.md", "other.md", "z/violet", "a/violet"]
        assert len(decoded) == 4
        assert store.search("blue", top_k=0) == []
        assert store.search("blue", top_k=-1) == []
        assert store.search("   ") == []
        assert len(decoded) == 4
        assert store._get_connection().row_factory is None


def test_failed_search_releases_cursor_and_leaves_connection_usable(profile):
    with BlockRegistry() as store:
        store.add_block(block(b"opaque"))
        with pytest.raises(TypeError):
            store.search("missing")
        assert store._get_connection().row_factory is None
        store.clear()
        assert store.get_stats()["total_files"] == 0


@pytest.mark.parametrize("budget, top_k", [(0, 1), (-1, 5), (10, 0), (10, -5)])
def test_nonpositive_limits_are_usage_errors(profile, capsys, budget, top_k):
    with pytest.raises(SystemExit) as error:
        _cli_core.cmd_search(Namespace(query="blue", top_k=top_k, budget=budget))
    assert error.value.code == 2
    assert "--budget" in capsys.readouterr().err
    assert not profile.exists()


def test_wire_content_stays_in_budget_when_more_hits_than_tokens(profile, capsys):
    with BlockRegistry() as store:
        with store.batch_transaction() as conn:
            for i in range(50):
                store.add_block_batch(block(f"{i}.md"), conn)
    _cli_core.cmd_search(Namespace(query="violet", top_k=50, budget=34))
    output = capsys.readouterr().out
    assert "BUDGET: {max:34, used:34}" in output
    assert "BLOCKS: 34" in output


def test_preserve_undecodable_names_through_wire_format(profile, capsys):
    with BlockRegistry() as store:
        store.add_block(block("a\udcff.md"))
        store.add_block(block("a\udcfe.md"))
    inspect_index("search")
    output = capsys.readouterr().out
    output.encode("utf-8", "strict")
    assert r"a\udcff.md" in output
    assert r"a\udcfe.md" in output
    assert (
        len({line.split("[SLICE: ")[1] for line in output.splitlines() if "[SLICE:" in line}) == 2
    )


def test_reader_keeps_the_requested_location_after_chdir(profile, monkeypatch):
    with BlockRegistry("relative.db") as writer:
        writer.add_block(block("first"))
    with BlockRegistry("relative.db", read_only=True) as reader:
        profile.mkdir()
        monkeypatch.chdir(profile)
        assert reader.search("violet")[0].path == "first"
        assert not Path("relative.db").exists()
