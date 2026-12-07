"""Index paths losslessly while escaping undecodable names for display."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX undecodable byte names")
def test_slice_ids_distinguish_undecodable_names():
    first = _block(os.fsdecode(b"a\xff"))
    second = _block(os.fsdecode(b"a\xfe"))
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


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("path", ["café.db", "café\udcff\ud800.db"])
def test_index_status_escapes_paths(monkeypatch, capsys, exists, path):
    from argparse import Namespace

    from tokenpak._cli_core import cmd_index

    class Registry:
        def __init__(self, db_path):
            assert db_path == path

        def get_stats(self):
            return {"total_files": 0}

    monkeypatch.setattr(os.path, "exists", lambda value: exists)
    monkeypatch.setattr("tokenpak.core.registry.BlockRegistry", Registry)
    cmd_index(Namespace(status=True, db=path))
    output = capsys.readouterr().out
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
@pytest.mark.parametrize("folder_name", ["input", os.fsdecode(b"in\xff")])
def test_index_undecodable_names(tmp_path, workers, folder_name):
    folder = tmp_path / folder_name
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
