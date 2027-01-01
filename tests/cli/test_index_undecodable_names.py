"""Index paths losslessly while escaping undecodable names for display."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.compression.compiler import compile_with_refs
from tokenpak.compression.wire import make_slice_id, pack
from tokenpak.core.registry import Block, BlockRegistry


def _block(path):
    return Block(
        path=path,
        content_hash=hashlib.sha256(b"content").hexdigest(),
        version=1,
        file_type="text",
        raw_tokens=1,
        compressed_tokens=1,
        compressed_content="content",
    )


def test_slice_id_preserves_valid_unicode():
    block = _block("notes/café.txt")
    digest = hashlib.sha256(f"{block.path}:{block.content_hash}".encode()).hexdigest()[:8]
    assert block.slice_id == f"s_{digest}"


def test_slice_ids_distinguish_undecodable_names():
    first = _block("a\udcff")
    second = _block("a\udcfe")
    assert first.slice_id != second.slice_id


@pytest.mark.parametrize("path", ["café.txt", "a\udcff", "a\udcfe", "a\ud800", r"a\udcff"])
def test_registry_preserves_paths_after_reopening(tmp_path, path):
    db = str(tmp_path / "registry.db")
    block = _block(path)
    with BlockRegistry(db) as registry:
        assert registry.has_changed(path, "content")
        registry.add_block(block)
    with BlockRegistry(db) as registry:
        assert not registry.has_changed(path, "content")
        assert registry.has_changed(path, "changed")
        stored = registry.get_block(path)
        assert stored is not None
        assert stored.path == path
        assert stored.slice_id == block.slice_id
        assert [item.path for item in registry.list_blocks()] == [path]
        assert [item.path for item in registry.list_blocks("text")] == [path]
        assert [item.path for item in registry.search("content")] == [path]
        assert [item.path for item in registry.search(path)] == [path]
        with registry.batch_transaction() as conn:
            registry.add_block_batch(_block(path), conn)
            kind = conn.execute("SELECT typeof(path) FROM blocks").fetchone()[0]
        expected_kind = "blob" if any(0xD800 <= ord(c) <= 0xDFFF for c in path) else "text"
        assert kind == expected_kind
    with BlockRegistry(db) as registry:
        stored = registry.get_block(path)
        assert stored.path == path
        assert stored.version == 2
        assert registry.get_stats()["total_files"] == 1


def test_registry_keeps_undecodable_and_literal_escape_paths_distinct(tmp_path):
    paths = ["a\udcff", "a\udcfe", r"a\udcff", "a�", "café.txt"]
    db = str(tmp_path / "registry.db")
    with BlockRegistry(db) as registry:
        with registry.batch_transaction() as conn:
            for path in paths:
                registry.add_block_batch(_block(path), conn)
    with BlockRegistry(db) as registry:
        blocks = registry.list_blocks()
        assert {block.path for block in blocks} == set(paths)
        assert len({block.slice_id for block in blocks}) == len(paths)
        for path in paths:
            assert registry.get_block(path).path == path
            assert not registry.has_changed(path, "content")


def _seed_registry(tmp_path, *paths):
    db = str(tmp_path / "registry.db")
    with BlockRegistry(db):
        pass
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            """INSERT INTO blocks
               (path, content_hash, file_type, raw_tokens, compressed_tokens,
                compressed_content, processed_at, slice_id)
               VALUES (?, ?, 'text', 1, 1, 'content', 0, ?)""",
            [
                (path, hashlib.sha256(b"content").hexdigest(), f"s_seed_{index}")
                for index, path in enumerate(paths)
            ],
        )
    return db


@pytest.mark.parametrize(
    "operation",
    ["get", "list", "filtered_list", "search_hit", "search_miss", "search_error", "hash"],
)
def test_registry_preserves_legacy_blob_paths(tmp_path, operation):
    paths = [b"a\xff", b"abc"]
    db = _seed_registry(tmp_path, *paths)
    with BlockRegistry(db) as registry:
        if operation == "get":
            assert [registry.get_block(path).path for path in paths] == paths
        elif operation == "list":
            assert [block.path for block in registry.list_blocks()] == sorted(paths)
        elif operation == "filtered_list":
            assert [block.path for block in registry.list_blocks("text")] == sorted(paths)
        elif operation == "search_hit":
            assert [block.path for block in registry.search("content")] == paths
        elif operation == "search_miss":
            assert registry.search(" ") == []
        elif operation == "search_error":
            with pytest.raises(TypeError):
                registry.search("missing")
        else:
            for path in paths:
                assert not registry.has_changed(path, "content")
                assert registry.has_changed(path, "other")


@pytest.mark.parametrize("method", ["add_block", "add_block_batch"])
def test_registry_upserts_bytes_path(tmp_path, method):
    path = b"a\xff"
    db = str(tmp_path / "registry.db")
    with BlockRegistry(db) as registry:
        for version in (1, 2):
            if method == "add_block":
                stored = registry.add_block(_block(path))
            else:
                with registry.batch_transaction() as conn:
                    stored = registry.add_block_batch(_block(path), conn)
            assert stored.version == version
    with BlockRegistry(db) as registry:
        stored = registry.get_block(path)
        assert stored.path == path
        assert stored.version == 2
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT path, typeof(path) FROM blocks").fetchall() == [(path, "blob")]


@pytest.mark.parametrize(
    "stored_path, expected_path, storage_type",
    [
        ("abc", "abc", "text"),
        (b"abc", b"abc", "blob"),
        (b"a\xff", b"a\xff", "blob"),
        (b"a\xed\xb3\xbf", "a\udcff", "blob"),
        (b"a\xed\xa0\x80", "a\ud800", "blob"),
    ],
    ids=["text", "strict_utf8_blob", "opaque_blob", "low_surrogate_blob", "high_surrogate_blob"],
)
def test_registry_reads_sqlite_path_types(tmp_path, stored_path, expected_path, storage_type):
    db = _seed_registry(tmp_path, stored_path)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT path, typeof(path) FROM blocks").fetchone() == (
            stored_path,
            storage_type,
        )
    with BlockRegistry(db) as registry:
        assert registry.get_block(stored_path).path == expected_path
        assert registry.get_block(expected_path).path == expected_path
        assert [block.path for block in registry.list_blocks()] == [expected_path]
        assert [block.path for block in registry.list_blocks("text")] == [expected_path]
        assert [block.path for block in registry.search("content")] == [expected_path]
        if isinstance(expected_path, str):
            assert registry.search("missing") == []


@pytest.mark.parametrize(
    "path, expected_path",
    [(0, "0"), (-1, "-1"), (1.5, "1.5"), (False, "0"), (float("inf"), "Inf")],
)
def test_registry_leaves_non_string_path_binding_to_sqlite(tmp_path, path, expected_path):
    db = str(tmp_path / "registry.db")
    with BlockRegistry(db) as registry:
        registry.add_block(_block(path))
        assert registry.get_block(path).path == expected_path


@pytest.mark.parametrize("path", [None, float("nan")], ids=["null", "nan"])
def test_registry_null_path_lookup_keeps_sqlite_behavior(tmp_path, path):
    db = _seed_registry(tmp_path, path)
    with BlockRegistry(db) as registry:
        assert registry.get_block(path) is None
        assert registry.has_changed(path, "content")
        assert registry.list_blocks()[0].path is None


@pytest.mark.parametrize(
    "path", [[], {}, object(), 10**400], ids=["list", "mapping", "object", "integer"]
)
def test_registry_lets_sqlite_reject_unbindable_paths(tmp_path, path):
    db = str(tmp_path / "registry.db")
    with closing(sqlite3.connect(db)) as conn, pytest.raises((sqlite3.Error, OverflowError)) as exc:
        conn.execute("SELECT ?", (path,))
    with BlockRegistry(db) as registry:
        with pytest.raises(type(exc.value)):
            registry.has_changed(path, "content")


@pytest.mark.parametrize(
    "content, other, encoded",
    [
        ("café", "other", b"caf\xc3\xa9"),
        ("\ud800", "\udcff", b"\xed\xa0\x80"),
        ("\udcff", "\ud800", b"\xed\xb3\xbf"),
    ],
    ids=["valid", "high_surrogate", "low_surrogate"],
)
def test_registry_hashes_content_for_change_detection(tmp_path, content, other, encoded):
    db = str(tmp_path / "registry.db")
    block = _block("valid.txt")
    block.content_hash = hashlib.sha256(encoded).hexdigest()
    with BlockRegistry(db) as registry:
        assert registry.has_changed(block.path, content)
        registry.add_block(block)
    with BlockRegistry(db) as registry:
        assert not registry.has_changed(block.path, content)
        assert registry.has_changed(block.path, other)


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("path", ["café.db", "café\udcff\ud800.db"])
def test_index_status_escapes_paths(monkeypatch, capsys, exists, path):
    from argparse import Namespace

    from tokenpak._cli_core import cmd_index

    original_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if str(self) == path:
            if not exists:
                raise FileNotFoundError(2, "Missing index", path)
            return original_stat(Path(__file__))
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(BlockRegistry, "get_stats", lambda self: {"total_files": 0})
    cmd_index(Namespace(status=True, db=path))
    output = capsys.readouterr().out
    assert ("Vault Index Status" in output) is exists
    output.encode("utf-8", "strict")
    assert path.encode("utf-8", "backslashreplace").decode("utf-8") in output


@pytest.mark.parametrize("case", ["empty", "unregistered", "missing", "indexed", "failed"])
@pytest.mark.parametrize("name", ["café", "café\udcff\ud800"])
def test_reindex_escapes_paths(tmp_path, monkeypatch, capsys, case, name):
    from argparse import Namespace

    from tokenpak import _cli_core
    from tokenpak.vault import config

    path = str(tmp_path / name)
    cfg = config.VaultConfig(paths=[] if case == "empty" else [config.VaultPathEntry(path=path)])
    monkeypatch.setattr(cfg, "find", lambda _: None)
    monkeypatch.setattr(config, "default_config_path", lambda: Path(path + ".yaml"))
    monkeypatch.setattr(config, "load", lambda _: cfg)
    monkeypatch.setattr(config, "save", lambda *_: None)
    monkeypatch.setattr(config, "update_index_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(config, "default_index_path", lambda: tmp_path)
    monkeypatch.setattr(Path, "exists", lambda _: case != "missing")
    monkeypatch.setattr(_cli_core, "_registry_file_count", lambda _: 1)

    def index(args):
        assert args.directory == path
        if case == "failed":
            raise OSError("Cannot read " + path)

    monkeypatch.setattr(_cli_core, "_do_index", index)
    args = Namespace(
        reindex_all=case != "unregistered",
        reindex_path=path + "-other" if case == "unregistered" else None,
        db=path + ".db",
    )
    if case == "indexed":
        _cli_core.cmd_index(args)
    else:
        with pytest.raises(SystemExit) as exc:
            _cli_core.cmd_index(args)
        assert exc.value.code == (2 if case == "unregistered" else 1)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    output.encode("utf-8", "strict")
    assert name.encode("utf-8", "backslashreplace").decode("utf-8") in output


@pytest.mark.slow
@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX undecodable byte names")
@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("folder_name", [b"input", b"in\xff"])
def test_index_undecodable_names(tmp_path, workers, folder_name):
    folder = tmp_path / os.fsdecode(folder_name)
    filenames = [os.fsdecode(b"text\xff.txt"), os.fsdecode(b"text\xfe.txt"), "café.txt"]
    try:
        folder.mkdir()
        for name in filenames:
            (folder / name).write_text("A note about indexing files.\n", encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        pytest.skip(f"Filesystem refuses undecodable byte names: {exc!r}")
    assert set(os.listdir(folder)) == set(filenames)
    home = tmp_path / "home"
    home.mkdir()
    db = folder / "registry.db"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(HOME=str(home), TOKENPAK_PORT="1", PYTHONIOENCODING="utf-8:strict")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenpak",
            "--db",
            str(db),
            "index",
            str(folder),
            "--workers",
            str(workers),
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Traceback" not in output
    assert "UnicodeEncodeError" not in output
    with BlockRegistry(str(db)) as registry:
        blocks = registry.list_blocks()
    assert {block.path for block in blocks} == {str(folder / name) for name in filenames}
    assert len({block.slice_id for block in blocks}) == len(filenames)
    status = subprocess.run(
        [sys.executable, "-m", "tokenpak", "--db", str(db), "index", "--status"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert status.returncode == 0, status.stdout + status.stderr
    assert "Traceback" not in status.stdout + status.stderr
    assert "UnicodeEncodeError" not in status.stdout + status.stderr
    assert str(db).encode("utf-8", "backslashreplace").decode("utf-8") in status.stdout


@pytest.mark.timeout(180)  # Several processes on a busy computer
@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX undecodable byte names")
@pytest.mark.parametrize("options", [[], ["--inject-refs"]], ids=["default", "inject_refs"])
def test_search_shows_undecodable_names(tmp_path, options):
    folder = tmp_path / "input"
    folder.mkdir()
    try:
        (folder / os.fsdecode(b"note\xff.txt")).write_text("searchneedle", encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        pytest.skip(f"Filesystem refuses undecodable byte names: {exc!r}")
    (folder / "café.txt").write_text("searchneedle", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env |= {
        "HOME": str(tmp_path),
        "TOKENPAK_HOME": str(tmp_path / "home"),
        "PYTHONIOENCODING": "utf-8:strict",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    for command in (["index", str(folder)], ["search", "searchneedle", *options]):
        result = subprocess.run(
            [sys.executable, "-m", "tokenpak", *command],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
    shown = result.stdout.decode("utf-8")
    assert f"[REF: {folder}/note\\udcff.txt#v1]" in shown
    assert f"[REF: {folder}/café.txt#v1]" in shown


@pytest.mark.parametrize(
    "ref, shown",
    [
        ("notes/a\udcff.txt#v1", r"notes/a\udcff.txt#v1"),
        ("notes/a\ud800é.txt#v1", r"notes/a\ud800é.txt#v1"),
        # Each valid name stays as it is, also with a backslash.
        ("notes/café 日本語 🙂.txt#v1", "notes/café 日本語 🙂.txt#v1"),
        (r"C:\notes\udcff.txt#v1", r"C:\notes\udcff.txt#v1"),
    ],
)
@pytest.mark.parametrize("compile_blocks", [False, True], ids=["pack", "compile_with_refs"])
def test_packed_names_can_be_sent(ref, shown, compile_blocks):
    block = {"ref": ref, "type": "text", "tokens": 3, "content": "café 🙂"}
    if compile_blocks:
        output = compile_with_refs([block], "notes", 8000, _inject_refs=False)
    else:
        output = pack([block], 8000)
    assert f"[REF: {shown}] " in output
    assert output.encode("utf-8").decode("utf-8") == output
    assert f"[SLICE: {make_slice_id('café 🙂', ref)}]\ncafé 🙂\n" in output


def test_packed_sources_and_metadata_can_be_sent():
    """The name of a file can also be its source, and a search word can be half of a pair."""
    source = {"source_type": "filesystem", "source_id": "a\udcff.txt", "source_version": "1"}
    block = {"ref": "a", "content": "text", "provenance": source}
    output = pack([block], 8000, {"query": "b\udcfe"})
    assert r"[SOURCE: filesystem:a\udcff.txt] [VERSION: 1]" in output
    assert r"META: query=b\udcfe" in output
    assert output.encode("utf-8")


@pytest.mark.slow
@pytest.mark.parametrize("path_kind", ["unicode", "posix_bytes", "lone_surrogate"])
def test_watcher_blocking_display_strict_utf8(tmp_path, path_kind):
    if path_kind == "posix_bytes":
        if os.name != "posix":
            pytest.skip("Requires POSIX undecodable byte names")
        name = os.fsdecode(b"in\xff")
        expected = r"in\udcff"
    elif path_kind == "lone_surrogate":
        name = "a\ud800"
        expected = r"a\ud800"
    else:
        name = expected = "café"
    folder = tmp_path / name
    if path_kind != "lone_surrogate":
        try:
            folder.mkdir()
        except (OSError, UnicodeError) as exc:
            if path_kind != "posix_bytes":
                raise
            pytest.skip(f"Filesystem refuses undecodable byte names: {exc!r}")
    script = f"""
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from tokenpak.vault.watcher import VaultWatcher, WatcherConfig
path = {str(folder)!a}
config = WatcherConfig(watch_paths=[path], use_gitignore=False, use_tokenpakignore=False)
# POSIX cannot resolve a high surrogate through filesystem calls.
normalization = (patch.object(Path, "resolve", lambda self, *, strict=False: self)
                 if {path_kind!r} == "lone_surrogate" else nullcontext())
with normalization:
    watcher = VaultWatcher(config)
    watcher._running = False
    watcher._run_blocking()
assert watcher.config.watch_paths == [path]
"""
    result = _run_watch_display(tmp_path, script)
    assert f"{expected}\n" in result.stdout


def _run_watch_display(tmp_path, script):
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8:strict")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Traceback" not in output
    assert "UnicodeEncodeError" not in output
    assert "Watching 1 path(s) — press Ctrl+C to stop" in result.stdout
    assert "  → " in result.stdout
    return result


@pytest.mark.slow
@pytest.mark.parametrize("entrypoint", ["blocking_start", "index_watch"])
@pytest.mark.parametrize("path_kind", ["unicode", "posix_bytes"])
def test_watch_callers_display_strict_utf8(tmp_path, entrypoint, path_kind):
    if path_kind == "posix_bytes":
        if os.name != "posix":
            pytest.skip("Requires POSIX undecodable byte names")
        name = os.fsdecode(b"in\xff")
        expected = r"in\udcff"
    else:
        name = expected = "café"
    folder = tmp_path / name
    try:
        folder.mkdir()
    except (OSError, UnicodeError) as exc:
        if path_kind != "posix_bytes":
            raise
        pytest.skip(f"Filesystem refuses undecodable byte names: {exc!r}")
    (folder / "note.txt").write_text("A note about indexing files.\n", encoding="utf-8")
    script = f"""
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch
from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

path = {str(folder)!a}
observer = Mock()
events = ModuleType("watchdog.events")
events.FileSystemEvent = object
events.FileSystemEventHandler = object
observers = ModuleType("watchdog.observers")
observers.Observer = lambda: observer
observer_api = ModuleType("watchdog.observers.api")
observer_api.BaseObserver = object

def stopped_thread(*, target, **kwargs):
    target.__self__._running = False
    return Mock()

with patch.dict(sys.modules, {{
    "watchdog": ModuleType("watchdog"),
    "watchdog.events": events,
    "watchdog.observers": observers,
    "watchdog.observers.api": observer_api,
}}), patch("tokenpak.vault.watcher.threading.Thread", stopped_thread):
    if {entrypoint!r} == "blocking_start":
        watcher = VaultWatcher(WatcherConfig(watch_paths=[path]))
        try:
            watcher.start(blocking=True)
            assert watcher.config.watch_paths == [path]
        finally:
            watcher.stop()
    else:
        from tokenpak._cli_core import main
        sys.argv = ["tokenpak", "--db", {str(tmp_path / "registry.db")!a},
                    "index", path, "--watch", "--workers", "1"]
        main()
observer.schedule.assert_called_once()
assert observer.schedule.call_args.args[1] == str(Path(path).resolve())
assert observer.schedule.call_args.kwargs == {{"recursive": True}}
"""
    result = _run_watch_display(tmp_path, script)
    assert f"{expected}\n" in result.stdout
    if entrypoint == "index_watch":
        with BlockRegistry(str(tmp_path / "registry.db")) as registry:
            assert [block.path for block in registry.list_blocks()] == [str(folder / "note.txt")]
