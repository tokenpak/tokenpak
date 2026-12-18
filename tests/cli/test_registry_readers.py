# SPDX-License-Identifier: Apache-2.0
"""The CLI and SDK should see the same registry, including on a fresh install."""

import os
import sqlite3
import sys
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


def inspect_index(action, db=None):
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
    _cli_core.cmd_index(Namespace(directory=str(notes), db=None, workers=1))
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


@pytest.mark.parametrize(
    "path, uri",
    [
        (
            "C:\\Users\\a b\\#1 100%&=?.db",
            "file:C:\\Users\\a%20b\\%231%20100%25%26%3D%3F.db?mode=ro",
        ),
        ("\\\\host\\share\\dir\\reg.db", "file:\\\\host\\share\\dir\\reg.db?mode=ro"),
        ("\\\\localhost\\C$\\reg.db", "file:\\\\localhost\\C%24\\reg.db?mode=ro"),
        ("\\\\?\\C:\\dir\\reg.db", "file:\\\\%3F\\C:\\dir\\reg.db?mode=ro"),
        ("\\\\?\\UNC\\host\\share\\reg.db", "file:\\\\%3F\\UNC\\host\\share\\reg.db?mode=ro"),
        ("\\\\.\\C:\\dir\\reg.db", "file:\\\\.\\C:\\dir\\reg.db?mode=ro"),
        ("/srv/a b/#1 100%?.db", "file:///srv/a%20b/%231%20100%25%3F.db?mode=ro"),
        ("//host/share/reg.db", "file:////host/share/reg.db?mode=ro"),
        ("/srv/café.db", "file:///srv/caf%C3%A9.db?mode=ro"),
    ],
)
def test_read_only_uri_keeps_every_path_form(path, uri):
    # SQLite reads "//" after "file:" as an authority, "?" as the query, "#" as
    # the end of the path and "%" as an escape; the builder avoids each one.
    assert registry._read_only_uri(path) == uri


@pytest.mark.parametrize(
    "name",
    ["a b.db", "#1.db", "100%.db", "%41.db", "café &=.db"]
    + (["what?.db", "back\\slash.db"] if os.name == "posix" else []),
)
def test_reader_opens_reserved_names_read_only(profile, name):
    db = profile / name
    with BlockRegistry(str(db)) as writer:
        writer.add_block(block("first"))
    assert _cli_core._registry_file_count(str(db)) == 1
    with BlockRegistry(str(db), read_only=True) as reader:
        assert [b.path for b in reader.search("violet")] == ["first"]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.clear()
    # SQLite may leave -wal and -shm beside the file; nothing else appears.
    assert all(p.name.startswith(name) for p in profile.iterdir())


def _windows_forms(directory: Path) -> dict[str, Path]:
    text = str(directory)
    forms = {"extended": Path("\\\\?\\" + text)}
    drive = directory.drive
    if len(drive) == 2 and drive[1] == ":":
        share = f"\\\\localhost\\{drive[0]}$" + text[2:]
        if os.path.isdir(share):
            forms["unc"] = Path(share)
            forms["extended unc"] = Path(f"\\\\?\\UNC\\localhost\\{drive[0]}$" + text[2:])
    return forms


@pytest.mark.skipif(sys.platform != "win32", reason="UNC and extended-length paths are Windows")
@pytest.mark.parametrize("form", ["extended", "unc", "extended unc"])
def test_cli_reads_index_through_windows_share_and_long_paths(
    profile, tmp_path, monkeypatch, form, capsys
):
    data = tmp_path / "share #1 100%"
    data.mkdir()
    with BlockRegistry(str(data / "registry.db")) as writer:
        writer.add_block(block("notes.md"))
    forms = _windows_forms(data)
    if form not in forms:
        pytest.skip("the administrative share \\\\localhost\\<drive>$ is not reachable")
    db = forms[form] / "registry.db"
    assert _cli_core._registry_file_count(str(db)) == 1
    inspect_index("status", str(db))
    status = capsys.readouterr()
    assert "Total indexed files: 1" in status.out and not status.err
    inspect_index("search", str(db))
    assert "notes.md" in capsys.readouterr().out

    monkeypatch.setenv("TOKENPAK_HOME", str(forms[form]))
    inspect_index("status")
    status = capsys.readouterr()
    assert str(db) in status.out
    assert "Total indexed files: 1" in status.out and not status.err
    inspect_index("search")
    assert "notes.md" in capsys.readouterr().out
    assert all(p.name.startswith("registry.db") for p in data.iterdir())


@pytest.mark.parametrize(
    "failure",
    [OSError(5, "miss history unreadable"), TypeError("bug outside the registry")],
)
def test_miss_history_errors_are_not_reported_as_index_errors(
    profile, monkeypatch, capsys, failure
):
    with BlockRegistry() as store:
        store.add_block(block("notes.md"))
    before = registry._REGISTRIES.copy()

    def broken(*args, **kwargs):
        raise failure

    monkeypatch.setattr(_cli_core, "should_expand_retrieval", broken)
    with pytest.raises(type(failure)) as error:
        inspect_index("search")
    assert error.value is failure
    assert "Cannot read index" not in capsys.readouterr().err
    assert registry._REGISTRIES == before


def test_undecodable_miss_history_keeps_its_own_error(profile, tmp_path, capsys):
    with BlockRegistry() as store:
        store.add_block(block("notes.md"))
    gaps = tmp_path / "gaps.json"
    # Neither UTF-8 nor the Windows ANSI code page can decode these bytes.
    gaps.write_bytes(b'[{"query": "\x81\xff"}]')
    with pytest.raises(UnicodeDecodeError):
        _cli_core.cmd_search(
            Namespace(db=None, query="checkerboard", top_k=5, budget=200, gaps=gaps)
        )
    assert "Cannot read index" not in capsys.readouterr().err


@pytest.mark.parametrize("action", ["search", "status"])
def test_registry_read_failures_still_name_the_index(profile, monkeypatch, action, capsys):
    with BlockRegistry() as store:
        store.add_block(block("notes.md"))

    def broken(self, *args, **kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(BlockRegistry, "search" if action == "search" else "get_stats", broken)
    with pytest.raises(SystemExit) as error:
        inspect_index(action)
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "Cannot read index at" in message and "malformed" in message
    assert str(profile / "registry.db") in message


def run_cli(*argv):
    args = _cli_core.build_parser().parse_args(list(argv))
    args.func(args)


def test_parser_leaves_the_registry_default_to_the_registry():
    parser = _cli_core.build_parser()
    assert parser.parse_args(["search", "x"]).db is None
    assert parser.parse_args(["--db", LEGACY_CWD_DB_PATH, "search", "x"]).db == LEGACY_CWD_DB_PATH


def test_explicit_legacy_db_uses_the_project_index_in_a_profile(profile, tmp_path, capsys):
    # origin/main: an explicit --db .tokenpak/registry.db reads and writes the
    # project index even when TOKENPAK_HOME names an empty profile.
    with BlockRegistry(str(Path(LEGACY_CWD_DB_PATH).absolute())) as project:
        project.add_block(block("project.md"))
    capsys.readouterr()
    run_cli("--db", LEGACY_CWD_DB_PATH, "search", "checkerboard")
    assert "project.md" in capsys.readouterr().out
    run_cli("--db", LEGACY_CWD_DB_PATH, "index", "--status")
    assert "Total indexed files: 1" in capsys.readouterr().out
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "intro.md").write_text("Use a violet checkerboard.", encoding="utf-8")
    run_cli("--db", LEGACY_CWD_DB_PATH, "index", str(notes), "--workers", "1")
    capsys.readouterr()
    with BlockRegistry(str(Path(LEGACY_CWD_DB_PATH).absolute())) as project:
        assert project.get_stats()["total_files"] == 2
    assert not profile.exists()


def test_default_db_stays_in_the_profile(profile, capsys):
    with BlockRegistry(str(Path(LEGACY_CWD_DB_PATH).absolute())) as project:
        project.add_block(block("project.md"))
    run_cli("search", "checkerboard")
    output = capsys.readouterr().out
    assert str(profile / "registry.db") in output and "project.md" not in output
    assert not profile.exists()


@pytest.mark.parametrize("name", ["launch.py", "front.md"])
def test_file_name_match_without_content_keeps_its_reference(profile, capsys, name):
    # origin/main returns the reference of a file-name match with zero content tokens.
    with BlockRegistry() as store:
        store.add_block(Block(name, "hash", 1, "code", 3, 0, ""))
    query = name.split(".")[0]
    _cli_core.cmd_search(Namespace(db=None, query=query, top_k=5, budget=200))
    output = capsys.readouterr().out
    assert f"{name}#v1" in output
    assert "[TOKENS: 0]" in output
    assert "BLOCKS: 1" in output


@pytest.mark.parametrize(
    "name, text",
    [("launch.py", "print(42)\n"), ("front.md", "---\ntitle: Launch notes\n---\n")],
)
def test_indexed_file_without_content_is_found_by_name(profile, tmp_path, capsys, name, text):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / name).write_text(text, encoding="utf-8")
    run_cli("index", str(notes), "--workers", "1")
    capsys.readouterr()
    run_cli("search", name.split(".")[0])
    output = capsys.readouterr().out
    assert name in output and "BLOCKS: 1" in output


@pytest.mark.parametrize("db", [None, LEGACY_CWD_DB_PATH])
def test_watch_mode_updates_the_index_of_the_first_pass(profile, tmp_path, monkeypatch, db):
    # origin/main: later edits under --watch land in the same index as the first pass.
    from tokenpak.vault import watcher

    seen = {}

    class Recorder:
        def __init__(self, config):
            seen["db_path"] = config.db_path

        def start(self, blocking=True):
            seen["started"] = blocking

    monkeypatch.setattr(watcher, "VaultWatcher", Recorder)
    monkeypatch.setattr(_cli_core, "_do_index", lambda args: seen.setdefault("first", args.db))
    _cli_core.cmd_index(Namespace(db=db, watch=True, directory=str(tmp_path)))
    expected = None if db is None else os.path.abspath(LEGACY_CWD_DB_PATH)
    assert seen == {"first": db, "db_path": expected, "started": True}


def test_file_name_matches_survive_a_spent_budget(profile, capsys):
    # origin/main lists every file-name match; they cost no tokens.
    with BlockRegistry() as store:
        store.add_block(Block("launch.py", "hash", 1, "code", 3, 0, ""))
        store.add_block(Block("tools/launch.py", "hash", 1, "code", 3, 0, ""))
        store.add_block(block("launch-notes.md", "launch the violet checkerboard"))
    _cli_core.cmd_search(Namespace(db=None, query="launch", top_k=5, budget=1))
    output = capsys.readouterr().out
    assert "launch.py#v1" in output and "tools/launch.py#v1" in output
    assert "BUDGET: {max:1, used:1}" in output and "BLOCKS: 3" in output


def test_reindex_counts_the_index_it_wrote(profile):
    # The reindex writer resolves the legacy spelling to the project index, so the
    # health count must read the same file (origin/main counted 1 here).
    with BlockRegistry(str(Path(LEGACY_CWD_DB_PATH).absolute())) as project:
        project.add_block(block("project.md"))
    assert _cli_core._registry_file_count(LEGACY_CWD_DB_PATH) == 1
    assert not profile.exists()


def test_watch_batches_of_index_files_do_not_reopen_the_index(profile, tmp_path, monkeypatch):
    # The project index can sit inside the watched directory. Opening it touches
    # its -wal and -shm files; a batch of only those must not open it again, or
    # the watcher retriggers itself.
    from tokenpak.core import registry as registry_module
    from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

    index = tmp_path / ".tokenpak"
    index.mkdir()
    for name in ("registry.db", "registry.db-wal", "registry.db-shm"):
        (index / name).write_bytes(b"")
    opened = []
    monkeypatch.setattr(
        registry_module, "BlockRegistry", lambda *args, **kwargs: opened.append(args)
    )
    watcher = VaultWatcher(
        WatcherConfig(watch_paths=[str(tmp_path)], db_path=str(index / "registry.db"))
    )
    watcher._reindex([str(index / name) for name in ("registry.db-wal", "registry.db-shm")])
    assert opened == []


def test_watch_batch_with_a_note_updates_the_chosen_index(profile, tmp_path):
    from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

    db = tmp_path / "project.db"
    note = tmp_path / "intro.md"
    note.write_text("Use a violet checkerboard.", encoding="utf-8")
    watcher = VaultWatcher(WatcherConfig(watch_paths=[str(tmp_path)], db_path=str(db)))
    watcher._reindex([str(db) + "-wal", str(note)])
    with BlockRegistry(str(db)) as store:
        assert store.get_stats()["total_files"] == 1
    assert not profile.exists()
