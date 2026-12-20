# SPDX-License-Identifier: Apache-2.0
"""No index holds a file with secrets, an ignored file, or a file outside its folder.

Each test about the rules runs with every builder of an index, because each of
them reads the files on its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tokenpak import _cli_core
from tokenpak.compression.core import index_directory as index_vault
from tokenpak.core.registry import Block, BlockRegistry
from tokenpak.proxy import vault_bridge
from tokenpak.vault import walker
from tokenpak.vault._atomic import _read_published_text
from tokenpak.vault.blocks import BlockRecord, BlockStore, SliceStore
from tokenpak.vault.indexer import VaultIndexer
from tokenpak.vault.retrieval.base import RetrievalQuery
from tokenpak.vault.retrieval.bm25 import BM25Retriever
from tokenpak.vault.retrieval.vault_index import VaultIndex
from tokenpak.vault.sqlite_backend import SQLiteRetrievalBackend
from tokenpak.vault.vault_health import VaultHealth
from tokenpak.vault.walker import (
    _IndexFilter,
    _never_indexed,
    _unused_block_files,
    walk_directory,
)
from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

SECRET = "violet-checkerboard-value"


def write(folder: Path, *names: str, text: str = SECRET) -> None:
    for name in names:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"The value is {text}.\n", encoding="utf-8")


def texts_below(folder: Path) -> bytes:
    """All bytes that an index keeps, with the files of SQLite."""
    return b"".join(path.read_bytes() for path in folder.rglob("*") if path.is_file())


# Each builder indexes a folder and returns the paths of the index, relative to the folder.


def by_walk(folder: Path, store: Path) -> set[str]:
    return {path for path, _type, _size in walk_directory(str(folder))}


def by_command(folder: Path, store: Path) -> set[str]:
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(store / "r.db"), workers=1))
    return rows(store)


def by_command_with_workers(folder: Path, store: Path) -> set[str]:
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(store / "r.db"), workers=2))
    return rows(store)


def by_watcher(folder: Path, store: Path) -> set[str]:
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(store / "r.db")))
    watcher._reindex([str(path) for path in folder.rglob("*") if path.is_file()])
    return rows(store)


def by_indexer(folder: Path, store: Path) -> set[str]:
    indexer = VaultIndexer(block_store=BlockStore(str(store / "blocks.json")))
    indexer.index_directory(str(folder))
    return {block.path for block in indexer.blocks.all()}


def by_repair(folder: Path, store: Path) -> set[str]:
    health = VaultHealth(vault_dir=folder)
    assert health.repair().success
    return vault_paths(health)


def by_vault_index(folder: Path, store: Path) -> set[str]:
    index_vault(folder)
    return vault_paths(VaultHealth(vault_dir=folder))


def rows(store: Path) -> set[str]:
    with BlockRegistry(str(store / "r.db")) as registry:
        return {block.path for block in registry.list_blocks()}


def vault_paths(health: VaultHealth) -> set[str]:
    import json

    blocks = json.loads(_read_published_text(health.index_path))["blocks"]
    return {str(health.vault_dir / block["source_path"]) for block in blocks.values()}


BUILDERS = [
    by_walk,
    by_command,
    by_command_with_workers,
    by_watcher,
    by_indexer,
    by_repair,
    by_vault_index,
]


@pytest.fixture(params=BUILDERS, ids=lambda builder: builder.__name__)
def build(request, tmp_path, monkeypatch):
    """Index tmp_path/notes. Returns the names in the index, and checks the stored text."""
    folder, store = tmp_path.resolve() / "notes", tmp_path / "store"
    folder.mkdir()
    store.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))

    def run() -> set[str]:
        found = request.param(folder, store)
        own_index = [path for path in folder.iterdir() if path.name == ".tokenpak"]
        for stored in [store, *own_index]:
            assert SECRET.encode() not in texts_below(stored)
        names = {Path(path).relative_to(folder).as_posix() for path in found}
        return {name for name in names if not name.endswith("ignore")}

    run.folder = folder
    return run


SECRET_NAMES = [
    ".env",
    ".env.local",
    ".env.json",
    "foo.env",
    "FOO.ENV",
    "prod.env.yaml",
    "server.pem",
    "server.key",
    "a.p12",
    "a.pfx",
    "id_rsa",
    "id_rsa.txt",
    "id_ed25519_work.json",
    "db.secret.yaml",
    "app.secrets.json",
    "secrets.yaml",
    "secret.json",
    "credentials.json",
    "Credentials.yml",
    "google_credentials.json",
    "client_secret_123.json",
    "service-account.json",
    "my-service-account.json",
    "serviceAccountKey.json",
    "prod-secret.yaml",
    "my-secrets.yaml",
    "app_secrets.json",
    "appsecrets.json",
    "secrets-prod.yaml",
    "credentials-prod.json",
    "credential.json",
    "aws_credentials.yaml",
    "rootkey.csv",
    "root_accessKeys.csv",
    "kubeconfig.yaml",
    "appcredentials.json",
    "secret.txt",
    "secrets.txt",
    "credentials.txt",
    "my_credentials.txt",
    "new_user_credentials.csv",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "photo.png",
    "photo.JPG",
    ".env-prod.yaml",
    ".envrc.json",
    "clientSecret.json",
    "serviceAccount.yaml",
    "accessKeys.csv",
    "my-secrets.txt",
    "secret_key.txt",
    "server.key.txt",
    "server.pem.txt",
]
ORDINARY_NAMES = [
    "note.md",
    "env.md",
    "environment.json",
    "secrets.md",
    "secrets.py",
    "credentials.py",
    "secrets.rst",
    "secrets.css",
    "credentials.sql",
    "secrets.h",
    "secretariat.json",
    "nosecret.json",
    "nosecret.txt",
    "test.env.ts",
    "keyboard.json",
    "secretary.txt",
    "my_credentials.md",
    "the-secret-garden.txt",
    "clientSecret.ts",
    "secretSanta.md",
    "translationKeys.json",
    "key.txt",
]


def test_files_with_secrets_are_in_no_index(build):
    write(build.folder, *SECRET_NAMES, *(f"sub/{name}" for name in SECRET_NAMES))
    write(build.folder, *ORDINARY_NAMES, "sub/note.md", text="ordinary")
    assert build() == {*ORDINARY_NAMES, "sub/note.md"}


@pytest.mark.parametrize("start", ["", "\ufeff"], ids=["plain", "byte order mark"])
def test_ignore_files_count_in_every_index(build, start):
    write(build.folder, "a.json", "private/b.md", "sub/c.md", "sub/d.txt", "sub/e.md", "t.md")
    write(build.folder, "keep.md", "sub/keep.md", "sub/again.json", text="ordinary")
    (build.folder / ".gitignore").write_text(
        f"{start}*.json\r\n# comment\r\n/private/\r\n", encoding="utf-8"
    )
    (build.folder / "sub" / ".gitignore").write_text(
        f"{start}!again.json\n*.txt\n/c.md\ne.*\n", encoding="utf-8"
    )
    (build.folder / ".tokenpakignore").write_text(f"{start}t.md\n", encoding="utf-8")
    assert build() == {"keep.md", "sub/keep.md", "sub/again.json"}


def link(path: Path, target: Path) -> None:
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        pytest.skip(f"No right to make a link: {exc}")


def test_a_link_gives_no_file_that_the_index_may_not_hold(build):
    outside = build.folder.parent / "outside"
    write(outside, "other.md", "folder/deep.md")
    write(build.folder, ".env", "private/b.md")
    write(build.folder, "note.md", text="ordinary")
    (build.folder / ".gitignore").write_text("private/\n", encoding="utf-8")
    link(build.folder / "other.md", outside / "other.md")
    link(build.folder / "folder", outside / "folder")
    link(build.folder / "env.md", build.folder / ".env")
    link(build.folder / "private.md", build.folder / "private" / "b.md")
    link(build.folder / "gone.md", build.folder / "nothing.md")
    link(build.folder / "same.md", build.folder / "note.md")
    assert build() == {"note.md", "same.md"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_a_junction_gives_no_file_from_outside(build):
    import _winapi

    outside = build.folder.parent / "outside"
    write(outside, "other.md")
    write(build.folder, "note.md", text="ordinary")
    _winapi.CreateJunction(str(outside), str(build.folder / "folder"))
    assert build() == {"note.md"}


def test_a_link_to_a_file_in_a_hidden_folder_gives_nothing(tmp_path):
    # This shell can have no right to make links, so the test replaces the two questions.
    write(tmp_path, ".aws/settings.txt", "build/a.txt", "plain/b.txt", "to_aws.txt", "to_b.txt")
    write(tmp_path, "to_build.txt", "to_link.txt")
    targets = {
        "to_aws.txt": ".aws/settings.txt",
        "to_build.txt": "build/a.txt",
        "to_b.txt": "plain/b.txt",
        "to_link.txt": "to_link.txt",  # A loop
    }
    links = {str(tmp_path / name): str(tmp_path / to) for name, to in targets.items()}
    for skip_dirs in (walker.SKIP_DIRS, None):
        rules = _IndexFilter(tmp_path, skip_dirs=skip_dirs)
        with (
            patch.object(os.path, "islink", lambda path: str(path) in links),
            patch.object(os.path, "realpath", lambda path, **_: links.get(str(path), str(path))),
        ):
            allowed = [name for name in targets if rules.path(str(tmp_path / name))]
        assert allowed == ["to_b.txt"]


def test_a_folder_that_is_a_link_itself_can_be_indexed(tmp_path):
    write(tmp_path / "real", "a.md", "sub/b.md")
    link(tmp_path / "notes", tmp_path / "real")
    found = by_walk(tmp_path / "notes", tmp_path)
    assert found == {str(tmp_path / "notes" / "a.md"), str(tmp_path / "notes" / "sub" / "b.md")}


# Lines of an ignore file, paths that they name, and paths that they do not name.
# The same as in `git check-ignore`.
IGNORE_LINES = [
    ("*.md", "a.md sub/a.md", "a.mdx md"),
    ("/a.md", "a.md", "sub/a.md"),
    ("sub/a.md", "sub/a.md", "x/sub/a.md a.md"),
    ("sub/*", "sub/a sub/x/b", "a"),
    ("sub/", "sub/a x/sub/b", "sub"),
    ("**/sub/a", "sub/a x/y/sub/a", "sub/b"),
    ("sub/**", "sub/a sub/x/b", "x/sub/a"),
    ("a/**/b", "a/b a/x/b a/x/y/b", "b a/xb"),
    ("a**", "ab x/abc", "ba"),
    ("f**o/b", "fo/b fxo/b", "f/x/o/b"),
    ("?.md", "a.md", "ab.md"),
    ("[ab].md", "a.md", "c.md"),
    ("[!ab].md", "c.md", "a.md"),
    ("[^ab].md", "c.md", "a.md"),
    ("[]a].md", "].md a.md", "b.md"),
    ("[a-c\\]].md", "b.md ].md", "d.md"),
    ("[&&a].md", "&.md a.md", "b.md"),
    ("[Dd]ebug/", "Debug/a debug/a", "ebug/a"),
    ("\\#a.md", "#a.md", "a.md"),
    ("\\!a.md", "!a.md", "a.md"),
    ("#a.md", "", "#a.md a.md"),
    ("a.md   ", "a.md", "b.md"),
    ("a\\  ", "a\u0020", "a"),
    ("a\\\\  ", "a\\", "a"),
    ("[a.md", "", "[a.md a.md"),
    ("a.md\\", "", "a.md"),
    ("", "", "a.md"),
    ("/", "", "a.md"),
    ("*\n!a.md", "b.md sub/a.md", "a.md"),
    ("!a.md\n*.md", "a.md", "a"),
    ("sub/\n!sub/a.md", "sub/a.md", "a.md"),
]


@pytest.mark.parametrize("lines, ignored, others", IGNORE_LINES)
def test_ignore_lines_mean_the_same_as_for_git(tmp_path, lines, ignored, others):
    (tmp_path / ".gitignore").write_text(lines, encoding="utf-8")
    rules = _IndexFilter(tmp_path)
    for path in [ignored] if ignored.endswith(" ") else ignored.split():
        assert rules.below_ignored(tuple(path.split("/"))), path
    for path in others.split():
        assert not rules.below_ignored(tuple(path.split("/"))), path


def test_capital_letters_count_as_for_the_system(tmp_path):
    (tmp_path / ".gitignore").write_text("Draft.md", encoding="utf-8")
    ignored = _IndexFilter(tmp_path).below_ignored(("draft.md",))
    assert ignored == (sys.platform in ("win32", "darwin"))


@pytest.mark.parametrize("line", ["**/" * 30 + "a*" * 30 + "b", "a" + " " * 200_000 + "b"])
def test_a_long_ignore_line_takes_no_long_time(tmp_path, line):
    (tmp_path / ".gitignore").write_text(line, encoding="utf-8")
    start = time.perf_counter()
    assert not _IndexFilter(tmp_path).below_ignored(("a" * 60 + "c",))
    assert time.perf_counter() - start < 10  # It takes 0.2 s, and minutes with a slow search.


def test_an_ignore_file_that_cannot_be_read_gives_a_warning(tmp_path, caplog):
    write(tmp_path, "a.md")
    (tmp_path / ".gitignore").write_text("a.md", encoding="utf-8")
    real_open = open

    def refuse(path, *args, **kwargs):
        if str(path).endswith(".gitignore"):
            raise PermissionError("in use")
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", refuse):
        assert len(walk_directory(str(tmp_path))) == 1
    assert ".gitignore has no effect" in caplog.text
    caplog.clear()
    (tmp_path / ".gitignore").unlink()
    walk_directory(str(tmp_path))
    assert caplog.text == ""


# Old indexes


def old_vault_index(folder: Path, **more: str) -> VaultHealth:
    """An index of an older version: fresh, and with the files that it took in."""
    import json

    health = VaultHealth(vault_dir=folder)
    health.blocks_dir.mkdir(parents=True)
    sources = {"env": ".env", "env#0ld4a5h": ".env", "sub..env": "sub/.env", **more}
    blocks = {
        block_id: {"block_id": block_id, "source_path": source, "source_type": "filesystem"}
        for block_id, source in sources.items()
    }
    blocks["chat.env"] = {"source_path": "chat/.env", "source_type": "claude_transcript"}
    for block_id in [*blocks, "deleted..env", "note.unknown.md"]:
        text = "ordinary" if block_id in ("chat.env", "note.unknown.md") else SECRET
        (health.blocks_dir / f"{block_id}.txt").write_text(text, encoding="utf-8")
    health.index_path.write_text(json.dumps({"blocks": blocks}), encoding="utf-8")
    assert health.check().is_ok()
    return health


def block_files(health: VaultHealth) -> set[str]:
    return {path.name for path in health.blocks_dir.iterdir()}


@pytest.mark.parametrize("entry", ["repair", "command"])
def test_repair_takes_secrets_out_of_a_fresh_index(tmp_path, monkeypatch, capsys, entry):
    home = tmp_path / "home"
    folder = home / "vault"
    write(folder, ".env", "sub/.env", "private.md", "gone/x.env")
    write(folder, "note.md", text="ordinary")
    (folder / ".gitignore").write_text("private.md\n", encoding="utf-8")
    health = old_vault_index(folder, **{"private.md": "private.md"})

    if entry == "repair":
        assert health.repair().entries_removed == 4
    else:
        monkeypatch.setattr(Path, "home", lambda: home)
        with pytest.raises(SystemExit) as end:
            _cli_core.cmd_vault_health(Namespace(vault_health_cmd="repair"))
        assert end.value.code == 1
        output = capsys.readouterr().out
        assert "may not hold" in output and "Removed: 4" in output

    assert block_files(health) == {"note.md.txt", "chat.env.txt", "note.unknown.md.txt"}
    assert SECRET.encode() not in texts_below(health.tokenpak_dir)
    # The index is clean now, so the next repair changes nothing.
    before = health.index_path.stat().st_mtime_ns
    assert "index fresh" in health.repair().log_entry
    assert health.index_path.stat().st_mtime_ns == before


def test_repair_is_done_when_two_files_have_one_block_id(tmp_path):
    """The old entry names `.env.yaml`, the new one `env.yaml`, and both have the same text."""
    write(tmp_path, "env.yaml", text="ordinary")
    health = VaultHealth(vault_dir=tmp_path)
    health.repair()
    index = json.loads(health.index_path.read_text(encoding="utf-8"))
    index["blocks"]["env.yaml"]["source_path"] = ".env.yaml"
    health.index_path.write_text(json.dumps(index), encoding="utf-8")
    health.repair()
    assert vault_paths(health) == {str(health.vault_dir / "env.yaml")}
    assert "index fresh" in health.repair().log_entry


def test_repair_finds_the_text_of_a_secret_file_that_is_gone(tmp_path):
    write(tmp_path, "note.md", text="ordinary")
    health = VaultHealth(vault_dir=tmp_path)
    health.repair()
    write(health.blocks_dir, "env.txt", "config..env.txt")
    health.repair()
    assert block_files(health) == {"note.md.txt"}


@pytest.mark.parametrize("builder", [by_repair, by_vault_index])
def test_the_text_of_a_deleted_file_goes_with_its_entry(tmp_path, builder):
    write(tmp_path, "a.md")
    write(tmp_path, "b.md", text="ordinary")
    builder(tmp_path, tmp_path)
    (tmp_path / "a.md").unlink()
    health = VaultHealth(vault_dir=tmp_path, stale_seconds=-1)
    assert builder(tmp_path, tmp_path) == vault_paths(health)
    health.repair()
    assert block_files(health) == {"b.md.txt"}
    assert vault_paths(health) == {str(health.vault_dir / "b.md")}


def test_repair_removes_the_words_of_the_search_cache(tmp_path):
    write(tmp_path, "note.md", text="ordinary")
    health = old_vault_index(tmp_path)
    cache = health.tokenpak_dir / ".bm25_cache.json"
    cache.write_text(SECRET, encoding="utf-8")
    assert health.repair().success
    assert not cache.exists()


def test_repair_removes_a_text_that_is_only_for_reading(tmp_path):
    write(tmp_path, "note.md", text="ordinary")
    health = old_vault_index(tmp_path)
    text = health.blocks_dir / "env.txt"
    text.write_text(SECRET, encoding="utf-8")
    text.chmod(0o444)
    health.repair()
    assert SECRET.encode() not in texts_below(health.tokenpak_dir)


def test_repair_says_which_text_stays(tmp_path, caplog):
    write(tmp_path, "note.md", text="ordinary")
    health = old_vault_index(tmp_path)
    with patch.object(Path, "unlink", side_effect=PermissionError("in use")):
        health.repair()
    assert "env.txt is not in the index, but stays" in caplog.text.replace(".env", "env")


def test_repair_leaves_the_files_of_the_user_behind_a_link(tmp_path):
    """The folder of the texts can be a link to a folder with other files."""
    blocks = tmp_path / "blocks"
    write(blocks, "prod.env.txt", "a.md.txt")
    assert [path.name for path in _unused_block_files(blocks, [], [])] == ["prod.env.txt"]
    real = str(blocks), str(tmp_path / "mine")
    with patch.object(os.path, "realpath", lambda path, **_: str(path).replace(*real)):
        assert _unused_block_files(blocks, [], []) == []
        assert [path.name for path in _unused_block_files(blocks, ["a.md"], [])] == ["a.md.txt"]


def test_repair_works_with_a_name_that_is_no_valid_text(tmp_path):
    write(tmp_path, "note.md", text="ordinary")
    health = old_vault_index(tmp_path)
    strange = str(tmp_path / "a\udc80.md")
    real_glob = Path.rglob
    try:
        Path(strange).write_text("ordinary", encoding="utf-8")
    except (OSError, UnicodeError):  # Not every file system takes such a name.
        pytest.skip("The file system refuses the name")
    del real_glob
    assert health.repair().success
    assert SECRET.encode() not in texts_below(health.tokenpak_dir)


def test_repair_and_index_agree_on_the_folders(tmp_path):
    # `vault repair` goes into folders that a walk skips. A second run must not write again.
    write(tmp_path, "target/a.md", "note.md", text="ordinary")
    health = VaultHealth(vault_dir=tmp_path)
    assert health.repair().entries_added == 2
    assert vault_paths(health) == {str(health.vault_dir / p) for p in ("note.md", "target/a.md")}
    before = health.index_path.stat().st_mtime_ns
    assert "index fresh" in health.repair().log_entry
    assert health.index_path.stat().st_mtime_ns == before
    write(tmp_path, "new.md", text="ordinary")
    assert VaultHealth(vault_dir=tmp_path, stale_seconds=-1).repair().entries_added == 1


def test_a_new_spelling_of_a_name_keeps_its_text(tmp_path):
    # On Windows and macOS both spellings are one file, also in the folder of the blocks.
    write(tmp_path, "Note.md", text="ordinary")
    health = VaultHealth(vault_dir=tmp_path, stale_seconds=-1)
    health.repair()
    os.rename(tmp_path / "Note.md", tmp_path / "note.md")
    write(tmp_path, "note.md", text="new")
    health.repair()
    assert b"new" in (health.blocks_dir / "note.md.txt").read_bytes()
    # A file system can also keep the first spelling.
    write(tmp_path / "blocks", "Note.md.txt")
    assert _unused_block_files(tmp_path / "blocks", ["Note.md"], ["note.md"]) == []


@pytest.mark.parametrize("blocks", ['{"a": "text"}', "[]", "null", '{"a": {"source_path": 5}}'])
def test_repair_accepts_a_strange_index(tmp_path, blocks):
    write(tmp_path, "note.md", text="ordinary")
    health = VaultHealth(vault_dir=tmp_path)
    health.tokenpak_dir.mkdir()
    health.index_path.write_text(f'{{"blocks": {blocks}}}', encoding="utf-8")
    if blocks != "null":
        assert health.repair().success


def old_registry(store: Path, *paths: Path) -> Path:
    with BlockRegistry(str(store)) as registry:
        for path in paths:
            registry.add_block(Block(str(path), "old", 1, "data", 5, 5, SECRET * 400))
    return store


def test_index_takes_unwanted_rows_out_of_the_registry(tmp_path, capsys):
    folder, other = tmp_path / "notes", tmp_path / "other"
    write(folder, ".env", "local.json")
    write(folder, "note.md", text="ordinary")
    (folder / ".gitignore").write_text("local.json\n", encoding="utf-8")
    db = old_registry(
        tmp_path / "r.db",
        folder / ".env",
        folder / "local.json",
        folder / "deleted.md",
        folder / "sub" / "deleted.md",
        other / "prod.env",
    )
    with BlockRegistry(str(db)) as registry:
        registry.add_block(Block(str(other / "kept.md"), "old", 1, "text", 5, 5, "ordinary"))
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(db), workers=1))
    assert "Removed from the index: 5" in capsys.readouterr().out
    assert rows_of(db) == {str(folder / "note.md"), str(other / "kept.md")}
    assert SECRET.encode() not in b"".join(path.read_bytes() for path in tmp_path.glob("r.db*"))
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(db), workers=1))
    assert "Removed" not in capsys.readouterr().out


def stored(db: Path) -> bytes:
    return b"".join(path.read_bytes() for path in db.parent.glob(db.name + "*"))


def leave_text_behind(db: Path) -> None:
    """Delete a row as an older version did. SQLite leaves its text in the file."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA secure_delete=OFF").fetchall()
        conn.execute("CREATE TABLE gone (value TEXT)")
        conn.execute("INSERT INTO gone VALUES (?)", (SECRET * 400,))
        conn.commit()
        conn.execute("DROP TABLE gone")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def plain_registry(db: Path, *paths: Path) -> None:
    """A registry of an older version."""
    old_registry(db, *paths)
    leave_text_behind(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version = 0")


@pytest.mark.parametrize(
    "names", [[".env"], ["deleted.md"], ["local.json"], [".env", "deleted.md"]]
)
def test_no_text_of_a_removed_file_stays_in_the_registry(tmp_path, names):
    folder, db = tmp_path / "notes", tmp_path / "r.db"
    write(folder, "local.json")
    write(folder, "note.md", text="ordinary")
    (folder / ".gitignore").write_text("local.json\n", encoding="utf-8")
    plain_registry(db, *(folder / name for name in names))
    assert SECRET.encode() in stored(db)
    # Another program can have the index open. SQLite keeps its second file until then.
    with closing(sqlite3.connect(db)) as other:
        other.execute("SELECT count(*) FROM blocks").fetchall()
        _cli_core.cmd_index(Namespace(directory=str(folder), db=str(db), workers=1))
        assert SECRET.encode() not in stored(db)


def test_text_that_changes_or_goes_later_does_not_stay(tmp_path):
    folder, db = tmp_path / "notes", tmp_path / "r.db"
    parts = "\n\n".join(f"# Part {number}\n\n{SECRET} {number}." for number in range(200))
    write(folder, "a.md", "b.md", text=parts)
    args = Namespace(directory=str(folder), db=str(db), workers=1)
    _cli_core.cmd_index(args)
    assert SECRET.encode() in stored(db)
    write(folder, "a.md", text="ordinary")
    (folder / "b.md").unlink()
    _cli_core.cmd_index(args)
    assert SECRET.encode() not in stored(db)


@pytest.mark.parametrize("failure", [sqlite3.OperationalError("disk is full"), KeyboardInterrupt()])
def test_a_clean_up_that_fails_runs_again(tmp_path, caplog, failure):
    folder, db = tmp_path / "notes", tmp_path / "r.db"
    write(folder, ".env")
    plain_registry(db, folder / ".env")

    class Failing:
        """A connection that stops at the clean-up."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, command, *args):
            if command == "VACUUM":
                raise failure
            return self._conn.execute(command, *args)

    with BlockRegistry(str(db)) as registry:
        transaction = registry.batch_transaction

        @contextmanager
        def batch_transaction():
            with transaction() as conn:
                yield Failing(conn)

        with patch.object(registry, "batch_transaction", batch_transaction):
            if isinstance(failure, sqlite3.Error):
                assert walker._remove_rows(registry, _never_indexed) == 1
                assert "can still hold text" in caplog.text
            else:
                with pytest.raises(KeyboardInterrupt):
                    walker._remove_rows(registry, _never_indexed)
    assert rows_of(db) == set()
    with BlockRegistry(str(db)) as registry:
        assert walker._remove_rows(registry, _never_indexed) == 0
    assert SECRET.encode() not in stored(db)


def test_the_registry_is_written_anew_only_when_it_is_necessary(tmp_path):
    db = old_registry(tmp_path / "r.db", *(tmp_path / name for name in ("a.md", "b.md", "c.env")))

    def written_anew(must_go, clean: bool) -> bool:
        commands: list[str] = []
        with BlockRegistry(str(db)) as registry:
            with registry.batch_transaction() as conn:
                conn.set_trace_callback(commands.append)
            walker._remove_rows(registry, must_go, clean)
        return "VACUUM" in commands

    assert written_anew(lambda path: False, True)  # Once, for the rows of an older version
    assert not written_anew(lambda path: False, True)
    assert not written_anew(lambda path: path.endswith("a.md"), False)  # The watcher
    assert written_anew(lambda path: path.endswith(".env"), False)
    assert not written_anew(lambda path: path.endswith("b.md"), False)
    assert written_anew(lambda path: False, True)


def test_index_looks_only_below_its_folder(tmp_path, monkeypatch):
    """The rows of another folder of `vault.yaml` are the work of its own run."""
    folder, other = tmp_path / "notes", tmp_path / "other"
    write(folder, "a.md", text="ordinary")
    write(other, "b.md", text="ordinary")
    config = tmp_path / "vault.yaml"
    config.write_text(f"version: 1\npaths:\n  - path: '{other}'\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_VAULT_CONFIG", str(config))
    db = old_registry(tmp_path / "r.db", other / "deleted.md", other / "b.md")
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(db), workers=1))
    assert {Path(path).name for path in rows_of(db)} == {"a.md", "b.md", "deleted.md"}


def test_index_keeps_a_folder_that_was_indexed_by_its_own_name(tmp_path, monkeypatch):
    """`tokenpak index proj` must not take out what `tokenpak index proj/.notes` put in."""
    folder, db = tmp_path / "proj", tmp_path / "r.db"
    write(folder, "a.md", ".notes/b.md", "build/c.md", "private/d.md", "other/e.md", text="x")
    (folder / ".gitignore").write_text("private/\nother/\n", encoding="utf-8")
    config = tmp_path / "vault.yaml"
    config.write_text(f"version: 1\npaths:\n  - path: '{folder / 'private'}'\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_VAULT_CONFIG", str(config))
    for name in (".notes", "build", "private", "other", "."):
        _cli_core.cmd_index(Namespace(directory=str(folder / name), db=str(db), workers=1))
    names = {Path(path).name for path in rows_of(db)}
    # An ignored folder stays when `vault.yaml` names it.
    assert names == {"a.md", "b.md", "c.md", "d.md"}
    config.write_text("paths: 5\n", encoding="utf-8")
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(db), workers=1))
    assert {Path(path).name for path in rows_of(db)} == {"a.md", "b.md", "c.md"}


def test_watcher_keeps_an_ignored_folder_of_the_vault_file(tmp_path, monkeypatch):
    folder, db = tmp_path.resolve() / "proj", tmp_path / "r.db"
    write(folder, "a.md", "private/b.md", "other/c.md", text="ordinary")
    (folder / ".gitignore").write_text("private/\nother/\n", encoding="utf-8")
    config = tmp_path / "vault.yaml"
    config.write_text(f"version: 1\npaths:\n  - path: '{folder / 'private'}'\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_VAULT_CONFIG", str(config))
    old_registry(db, folder / "private" / "b.md", folder / "other" / "c.md")
    VaultWatcher(WatcherConfig([str(folder)], db_path=str(db)))._reindex([str(folder / "a.md")])
    assert {Path(path).name for path in rows_of(db)} == {"a.md", "b.md"}


DAMAGED = ['path: "C:\\Users\\me"', "\tpaths: []", "paths: [", "version: .inf", "a: " + "[" * 5000]


@pytest.mark.parametrize("text", [*DAMAGED, "- a", "version: 9", "\x00"])
def test_index_works_with_a_damaged_vault_file(tmp_path, monkeypatch, text):
    """The file only says which other folders are in the index."""
    folder, config = tmp_path.resolve() / "notes", tmp_path / "vault.yaml"
    write(folder, "a.md", text="ordinary")
    config.write_text(text, encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_VAULT_CONFIG", str(config))
    _cli_core.cmd_index(Namespace(directory=str(folder), db=str(tmp_path / "1.db"), workers=1))
    watched = VaultWatcher(WatcherConfig([str(folder)], db_path=str(tmp_path / "2.db")))
    watched._reindex([str(folder / "a.md")])
    for name in ("1.db", "2.db"):
        assert [Path(path).name for path in rows_of(tmp_path / name)] == ["a.md"]


def test_index_tries_again_when_the_file_did_not_get_shorter(tmp_path, caplog):
    """Windows does not shorten a file that another program has open."""
    folder, db = tmp_path / "notes", old_registry(tmp_path / "r.db", tmp_path / "notes/b.md")
    write(folder, "a.md", text="ordinary")
    run = Namespace(directory=str(folder), db=str(db), workers=1)

    def mark() -> int:
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    with patch("tokenpak.vault.walker.os.path.getsize", lambda path: 1 << 40):
        _cli_core.cmd_index(run)
    assert mark() == 0 and "another program has it open" in caplog.text
    with closing(sqlite3.connect(db)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM blocks").fetchone()
        _cli_core.cmd_index(run)
    assert mark() == 0
    _cli_core.cmd_index(run)
    assert mark() == 1


def rows_of(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as conn:
        return {path for (path,) in conn.execute("SELECT path FROM blocks")}


def test_a_folder_that_is_not_there_loses_no_rows(tmp_path):
    missing = tmp_path / "unplugged"
    db = old_registry(tmp_path / "r.db", missing / "note.md")
    _cli_core.cmd_index(Namespace(directory=str(missing), db=str(db), workers=1))
    assert rows_of(db) == {str(missing / "note.md")}


def test_indexer_removes_every_version_of_an_unwanted_file(tmp_path):
    folder, store = tmp_path / "notes", tmp_path / "blocks.json"
    write(folder, ".env", "note.md")
    blocks = BlockStore(str(store))
    for path in (folder / ".env", folder / "deleted.md", tmp_path / "other.md"):
        for content_hash in ("0ld00000", "new00000"):
            name = f"{path}#{content_hash}"
            blocks.save(BlockRecord(name, str(path), content_hash, "data", 5, 5, "old"))
    VaultIndexer(block_store=BlockStore(str(store))).index_directory(str(folder))
    left = [Path(block.path).name for block in BlockStore(str(store)).all()]
    assert sorted(left) == ["note.md", "other.md", "other.md"]


LONG = "\n\n".join(f"## Part {part}\n\n" + "A sentence of it. " * 60 for part in range(3))


def test_indexer_removes_the_parts_of_a_file_and_writes_once(tmp_path):
    folder = tmp_path / "notes"
    names = [f"old{number}.md" for number in range(5)]
    write(folder, "note.md", *names, text=LONG)
    blocks, slices = BlockStore(str(tmp_path / "b.json")), SliceStore(str(tmp_path / "s.json"))
    indexer = VaultIndexer(block_store=blocks, slice_store=slices)
    indexer.index_directory(str(folder))
    assert {Path(part.parent_path).name for part in slices.all()} > {"note.md", "old0.md"}
    for name in names:
        (folder / name).unlink()
    with (
        patch.object(blocks, "flush", wraps=blocks.flush) as write_blocks,
        patch.object(slices, "flush", wraps=slices.flush) as write_slices,
    ):
        blocks._delete_all([])
        assert slices._delete_by_parents([]) == 0
        assert write_blocks.call_count == write_slices.call_count == 0
        must_go = [block.block_id for block in blocks.all() if "old" in block.path]
        blocks._delete_all(must_go)
        assert slices._delete_by_parents(must_go) >= 5
        assert write_blocks.call_count == write_slices.call_count == 1
    for store in (SliceStore(str(tmp_path / "s.json")), slices):
        assert {Path(part.parent_path).name for part in store.all()} == {"note.md"}


def test_index_directory_of_the_indexer_removes_parts(tmp_path):
    folder = tmp_path / "notes"
    write(folder, "note.md", "old.md", text=LONG)
    indexer = VaultIndexer(block_store=BlockStore(), slice_store=SliceStore())
    indexer.index_directory(str(folder))
    assert len({part.parent_path for part in indexer.slices.all()}) == 2
    (folder / "old.md").unlink()
    indexer.index_directory(str(folder))
    assert {Path(part.parent_path).name for part in indexer.slices.all()} == {"note.md"}


def test_indexer_keeps_a_folder_that_was_indexed_by_its_own_name(tmp_path):
    write(tmp_path, "a.md", ".notes/b.md", text="ordinary")
    indexer = VaultIndexer(block_store=BlockStore())
    indexer.index_directory(str(tmp_path / ".notes"))
    indexer.index_directory(str(tmp_path))
    assert {Path(block.path).name for block in indexer.blocks.all()} == {"a.md", "b.md"}


def test_indexer_writes_its_file_once_for_many_old_files(tmp_path):
    (tmp_path / "notes").mkdir()
    blocks = BlockStore(str(tmp_path / "b.json"))
    for number in range(9):
        path = str(tmp_path / "notes" / f"gone{number}.md")
        blocks.save(BlockRecord(path, path, "0ld", "text", 5, 5, "old"))
    with patch.object(blocks, "flush", wraps=blocks.flush) as written:
        VaultIndexer(block_store=blocks).index_directory(str(tmp_path / "notes"))
    assert written.call_count == 1 and BlockStore(str(tmp_path / "b.json")).all() == []


# The readers of an index. An older version can have made it.


def search_in_vault_index(folder: Path, words: str) -> list[str]:
    index = VaultIndex(str(folder))
    index.maybe_reload()
    return [block["source_path"] for block, _score in index.search(words, 50, 0.0)]


def search_in_sqlite(folder: Path, words: str) -> list[str]:
    backend = SQLiteRetrievalBackend(str(folder))
    backend.maybe_reload()
    return [block["source_path"] for block, _score in backend.search(words, 50, 0.0)]


def search_in_the_proxy(folder: Path, words: str) -> list[str]:
    index = vault_bridge.VaultIndex(str(folder))
    index.maybe_reload()
    return [block["source_path"] for block, _score in index.search(words, 50, 0.0)]


def search_with_the_retriever(folder: Path, words: str) -> list[str]:
    found = asyncio.run(BM25Retriever(str(folder)).search(RetrievalQuery(text=words, top_k=50)))
    return [result.metadata["source_path"] for result in found]


def search_in_the_block_database(folder: Path, words: str) -> list[str]:
    """The reader that ``TOKENPAK_USE_SQLITE_BLOCKS`` selects."""
    entries = json.loads((folder / "index.json").read_text(encoding="utf-8"))["blocks"]
    with closing(sqlite3.connect(folder / "blocks.db")) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS blocks(id PRIMARY KEY, content)")
        for block_id, entry in entries.items():
            if entry["source_type"] == "filesystem":
                text = (folder / "blocks" / f"{block_id}.txt").read_text(encoding="utf-8")
                row = (f"{entry['source_path']}#1a2b3c4d", text)
                connection.execute("INSERT OR REPLACE INTO blocks VALUES (?, ?)", row)
    with patch.dict(os.environ, TOKENPAK_USE_SQLITE_BLOCKS="1"):
        return [path.split("#")[0] for path in search_in_vault_index(folder, words)]


READERS = [
    search_in_the_block_database,
    search_in_vault_index,
    search_in_sqlite,
    search_in_the_proxy,
    search_with_the_retriever,
]


@pytest.mark.parametrize("search", READERS)
def test_a_reader_leaves_out_the_secrets_of_an_old_index(tmp_path, search):
    health = old_vault_index(tmp_path, **{"prod.env": "prod.env", "note.md": "note.md"})
    with patch("tokenpak.vault.walker._never_indexed", lambda path: False):
        before = search(health.tokenpak_dir, SECRET.replace("-", " "))  # An older version
    assert {".env", "prod.env", "note.md"} <= set(before)
    if search is search_in_sqlite:
        leave_text_behind(health.tokenpak_dir / "retrieval.db")
    after = search(health.tokenpak_dir, SECRET.replace("-", " "))
    assert after == ["note.md"]
    for name in ("retrieval.db", ".bm25_cache.json"):
        path = health.tokenpak_dir / name
        assert not path.exists() or b"prod.env" not in path.read_bytes()
        assert not path.exists() or (SECRET * 2).encode() not in path.read_bytes()


def test_the_repair_deletes_the_search_files(tmp_path, caplog):
    """Also when the search that made them is no longer in use."""
    health = old_vault_index(tmp_path, **{"prod.env": "prod.env", "note.md": "note.md"})
    folder = health.tokenpak_dir
    files = ("retrieval.db", "retrieval.db-wal", "retrieval.db-shm", ".bm25_cache.json")
    write(folder, *files)
    health.repair()
    assert not [name for name in files if (folder / name).exists()]
    assert not [path for path in folder.rglob("*") if path.is_file() and SECRET in path.read_text()]
    write(folder, *files)
    with patch.object(Path, "unlink", side_effect=PermissionError("in use")):
        assert VaultHealth(vault_dir=tmp_path, stale_seconds=-1).repair().success
    assert "An old search cache stays" in caplog.text


@pytest.mark.filterwarnings(
    "error::ResourceWarning", "error::pytest.PytestUnraisableExceptionWarning"
)
def test_a_running_search_goes_on_after_a_repair(tmp_path, capsys):
    """The proxy looks for a new index only every few minutes, and leaves no file open."""
    write(tmp_path, "note.md")
    health = VaultHealth(vault_dir=tmp_path, stale_seconds=-1)
    health.repair()
    running = SQLiteRetrievalBackend(str(health.tokenpak_dir))
    running.maybe_reload()
    words = SECRET.replace("-", " ")
    for _ in range(2):
        assert len(running.search(words, 5, 0.0)) == 1
        health.repair()
        assert not running.db_path.exists()
    assert len(running.search(words, 5, 0.0)) == 1
    running.db_path.write_bytes(b"")  # As after a search of an older version
    assert len(running.search(words, 5, 0.0)) == 1
    assert "error" not in capsys.readouterr().out


def test_searches_at_the_same_time_after_a_repair_all_find_the_text(tmp_path):
    write(tmp_path, *(f"note{number}.md" for number in range(40)))
    health = VaultHealth(vault_dir=tmp_path, stale_seconds=-1)
    health.repair()
    running = SQLiteRetrievalBackend(str(health.tokenpak_dir))
    running.maybe_reload()
    words = SECRET.replace("-", " ")
    with ThreadPoolExecutor(8) as pool:
        for _ in range(4):
            health.repair()
            found = list(pool.map(lambda _: len(running.search(words, 5, 0.0)), range(8)))
            assert found == [5] * 8
    with patch.object(running, "_reload", side_effect=sqlite3.OperationalError("locked")):
        health.repair()
        assert running.db_path.exists() or running.search(words, 5, 0.0) == []


def test_the_search_database_keeps_no_text_of_a_dropped_file(tmp_path):
    words = f"# Part\n\n{SECRET}\n"
    write(tmp_path, "a.md", "b.md", text=words)
    health = VaultHealth(vault_dir=tmp_path, stale_seconds=-1)
    health.repair()
    assert len(search_in_sqlite(health.tokenpak_dir, SECRET.replace("-", " "))) == 2
    write(tmp_path, "a.md", text="ordinary")
    (tmp_path / "b.md").unlink()
    health.repair()
    os.utime(health.index_path, (time.time() + 9, time.time() + 9))
    search_in_sqlite(health.tokenpak_dir, "ordinary")
    assert SECRET.encode() not in stored(health.tokenpak_dir / "retrieval.db")


def test_the_block_database_with_odd_ids(tmp_path):
    secret = [".env", "a#b.env", "c#/.env", "work/C#/secrets.json", "#1/id_rsa", "a/b.env#x"]
    plain = ["#", "#x", "c#/note.md", "code.py", "notes#1.md"]
    secret, plain = ([*names, *(f"{name}#1a2b3c4d" for name in names)] for names in (secret, plain))
    (tmp_path / "index.json").write_text('{"blocks": {}}', encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "blocks.db")) as connection, connection:
        connection.execute("CREATE TABLE blocks(id PRIMARY KEY, content)")
        rows = [(name, "zebra") for name in (*secret, *plain)]
        connection.executemany("INSERT INTO blocks VALUES (?, ?)", rows)
    with patch.dict(os.environ, TOKENPAK_USE_SQLITE_BLOCKS="1"):
        assert sorted(search_in_vault_index(tmp_path, "zebra")) == sorted(plain)


def test_a_wrong_entry_does_not_stop_the_retriever(tmp_path):
    health = old_vault_index(tmp_path, **{"note.md": "note.md"})
    index = json.loads(health.index_path.read_text(encoding="utf-8"))
    index["blocks"] = {"a": None, "b": "text", "c": [1], **index["blocks"]}
    (health.blocks_dir / "a.txt").write_text(SECRET, encoding="utf-8")
    health.index_path.write_text(json.dumps(index), encoding="utf-8")
    words = SECRET.replace("-", " ")
    assert search_with_the_retriever(health.tokenpak_dir, words) == ["note.md"]


def test_the_proxy_never_reads_the_secrets_of_an_old_index(tmp_path, monkeypatch, capsys):
    health = old_vault_index(tmp_path, **{"prod.env": "prod.env", "note.md": "note.md"})
    read = []
    scan = vault_bridge.VaultIndex._scan_content_file

    def scanned(path, *args):
        read.append(Path(path).name)
        return scan(path, *args)

    monkeypatch.setattr(vault_bridge.VaultIndex, "_scan_content_file", staticmethod(scanned))
    index = vault_bridge.VaultIndex(str(health.tokenpak_dir))
    index.maybe_reload()
    assert sorted(read) == ["chat.env.txt", "note.md.txt"]
    assert sorted(index.blocks) == ["chat.env", "note.md"]
    out = capsys.readouterr().out
    assert "left out 4 block(s) of files that can hold secrets" in out
    assert ".env" not in out and SECRET not in out
    # The index is the same after the repair, and there is nothing to say any more.
    health.repair()
    os.utime(health.index_path, (time.time() + 9, time.time() + 9))
    index = vault_bridge.VaultIndex(str(health.tokenpak_dir))
    index.maybe_reload()
    assert "left out" not in capsys.readouterr().out


def test_an_entry_of_a_conversation_is_no_file_with_secrets():
    assert walker._secret_entry("prod.env", {})
    assert walker._secret_entry("a", {"source_path": "sub/.env", "source_type": "filesystem"})
    assert not walker._secret_entry("prod.env", {"source_path": "note.md"})
    transcript = {"source_path": "chat/.env", "source_type": "claude_transcript"}
    assert not walker._secret_entry("a", transcript)


@pytest.mark.parametrize("content", [None, "API_KEY=1"])
def test_indexer_refuses_one_secret_file(tmp_path, content):
    write(tmp_path, ".env")
    indexer = VaultIndexer(block_store=BlockStore())
    assert indexer.index_file(str(tmp_path / ".env"), content) is None
    assert indexer.blocks.all() == []


# The watcher


def test_watcher_removes_secrets_and_deleted_files(tmp_path):
    folder = tmp_path.resolve() / "notes"
    write(folder, ".env", "sub/prod.env", "kept.md")
    write(folder, "changed.md", text="ordinary")
    old = [".env", "sub/prod.env", "kept.md", "sub/deleted.md", "moved/a.md", "moved/b/c.md"]
    db = old_registry(tmp_path / "r.db", *(folder / name for name in old))
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(db)))
    # The first time that it opens the index, it checks the whole index.
    watcher._reindex([str(folder / "changed.md")])
    assert rows_of(db) == {str(folder / "kept.md"), str(folder / "changed.md")}
    # After that only the paths of the events, with the files below a folder.
    old_registry(db, folder / "moved" / "a.md", folder / "moved2" / "a.md", folder / ".env")
    watcher._reindex([str(folder / "moved"), str(folder / ".env")])
    assert rows_of(db) == {
        str(folder / "kept.md"),
        str(folder / "changed.md"),
        str(folder / "moved2" / "a.md"),
    }


def test_watcher_follows_a_changed_ignore_file(tmp_path):
    folder = tmp_path.resolve() / "notes"
    write(folder, "a.md", "b.md")
    db = tmp_path / "r.db"
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(db)))
    watcher._reindex([str(folder / "a.md"), str(folder / "b.md")])
    (folder / ".gitignore").write_text("a.md\n", encoding="utf-8")
    watcher._reindex([str(folder / ".gitignore")])
    assert rows_of(db) == {str(folder / "b.md")}
    assert watcher._should_ignore(str(folder / "a.md"))


def test_watcher_does_not_wake_itself(tmp_path):
    """The events of its own reading and of the files of SQLite are no changes."""
    events, observers = ModuleType("watchdog.events"), ModuleType("watchdog.observers")
    events.FileSystemEventHandler = object
    observer = Mock()
    observers.Observer = lambda: observer
    modules = {
        "watchdog": ModuleType("watchdog"),
        "watchdog.events": events,
        "watchdog.observers": observers,
    }
    watcher = VaultWatcher(WatcherConfig([str(tmp_path)], db_path=str(tmp_path / "r.db")))
    with patch.dict(sys.modules, modules), patch("tokenpak.vault.watcher.threading.Thread"):
        watcher.start()
    send = observer.schedule.call_args.args[0].on_any_event
    for kind in ("opened", "closed_no_write"):
        for name in (".gitignore", "a.md"):
            path = str(tmp_path / name)
            send(SimpleNamespace(is_directory=False, event_type=kind, src_path=path, dest_path=""))
    send(
        SimpleNamespace(is_directory=False, event_type="modified", src_path=str(tmp_path / ".env"))
    )
    assert watcher._pending == {}
    moved = {"src_path": str(tmp_path / "a.tmp"), "dest_path": str(tmp_path / "a.md")}
    send(SimpleNamespace(is_directory=False, event_type="moved", **moved))
    assert list(watcher._pending) == [str(tmp_path / "a.md")]
    watcher.stop()

    for name in ("r.db-wal", "r.db-shm", "r.db-journal"):
        watcher._reindex([str(tmp_path / name)])
    assert not (tmp_path / "r.db").exists()


def started_watcher(folder: Path, db: Path, **config):
    """A watcher whose events come from the test. Returns it and the receiver of the events."""
    events, observers = ModuleType("watchdog.events"), ModuleType("watchdog.observers")
    events.FileSystemEventHandler = object
    observer = Mock()
    observers.Observer = lambda: observer
    modules = {
        "watchdog": ModuleType("watchdog"),
        "watchdog.events": events,
        "watchdog.observers": observers,
    }
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(db), **config))
    with patch.dict(sys.modules, modules), patch("tokenpak.vault.watcher.threading.Thread"):
        watcher.start()
    return watcher, observer.schedule.call_args.args[0].on_any_event


def handle(watcher: VaultWatcher) -> None:
    changed = list(watcher._pending)
    watcher._pending.clear()
    watcher._reindex(changed)


def test_watcher_takes_one_event_for_a_folder_that_is_gone(tmp_path):
    # Linux and macOS send only this event when a folder moves out of the watched one.
    folder = tmp_path.resolve() / "notes"
    write(folder, "sub/a.md", "sub/x/b.md", "kept.md", text="ordinary")
    watcher, send = started_watcher(folder, tmp_path / "r.db")
    watcher._reindex([str(path) for path in folder.rglob("*.md")])
    os.rename(folder / "sub", tmp_path / "away")
    send(SimpleNamespace(is_directory=True, event_type="modified", src_path=str(folder)))
    assert watcher._pending == {}
    path = str(folder / "sub")
    send(SimpleNamespace(is_directory=True, event_type="deleted", src_path=path, dest_path=""))
    handle(watcher)
    assert rows_of(tmp_path / "r.db") == {str(folder / "kept.md")}
    with closing(sqlite3.connect(tmp_path / "r.db")) as conn:
        # To write the file anew can take long. The next `tokenpak index` does it.
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
    watcher.stop()


def test_watcher_takes_no_file_from_outside_its_folders(tmp_path):
    folder = tmp_path.resolve() / "notes"
    write(folder, "note.md", text="ordinary")
    write(tmp_path.resolve(), "outside.md")
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(tmp_path / "r.db")))
    watcher._reindex([str(folder / "note.md"), str(tmp_path.resolve() / "outside.md")])
    assert rows_of(tmp_path / "r.db") == {str(folder / "note.md")}


def test_watcher_uses_the_name_of_a_watched_link(tmp_path):
    """The events have the real path, but the index has the name that the user gave."""
    real, name = tmp_path.resolve() / "real", tmp_path / "current"
    write(real, "a.md", "b.md", "c.md", text="ordinary")
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(real), str(name))
    else:
        link(name, real)
    db = tmp_path / "r.db"
    _cli_core.cmd_index(Namespace(directory=str(name), db=str(db), workers=1))
    watcher = VaultWatcher(WatcherConfig([str(name)], db_path=str(db)))
    (real / "a.md").unlink()
    os.rename(real / "b.md", real / "b.env")
    write(real, "c.md", "d.md", text="new")
    watcher._reindex([str(real / f) for f in ("a.md", "b.md", "b.env", "c.md", "d.md")])
    assert rows_of(db) == {str(name / "c.md"), str(name / "d.md")}


def test_watcher_keeps_what_one_of_its_folders_allows(tmp_path):
    folder = tmp_path.resolve() / "proj"
    write(folder, "a.md", ".notes/b.md", "private/c.md", text="ordinary")
    (folder / ".gitignore").write_text("private/\n", encoding="utf-8")
    db, config = tmp_path / "r.db", [str(folder), str(folder / "private")]
    _cli_core.cmd_index(Namespace(directory=str(folder / ".notes"), db=str(db), workers=1))
    watcher = VaultWatcher(WatcherConfig(config, db_path=str(db)))
    assert not watcher._should_ignore(str(folder / "private" / "c.md"))
    watcher._reindex([str(folder / "a.md"), str(folder / "private" / "c.md")])
    assert {Path(path).name for path in rows_of(db)} == {"a.md", "b.md", "c.md"}


@pytest.mark.parametrize("use", [True, False])
def test_watcher_can_leave_out_an_ignore_file(tmp_path, use):
    folder = tmp_path.resolve() / "notes"
    write(folder, "a.md", "b.md", text="ordinary")
    (folder / ".tokenpakignore").write_text("a.md\n", encoding="utf-8")
    config = WatcherConfig([str(folder)], db_path=str(tmp_path / "r.db"), use_tokenpakignore=use)
    VaultWatcher(config)._reindex([str(folder / "a.md"), str(folder / "b.md")])
    assert len(rows_of(tmp_path / "r.db")) == (1 if use else 2)


@pytest.mark.skipif(sys.platform != "win32", reason="Short names of Windows")
def test_watcher_expands_a_short_name(tmp_path):
    import ctypes

    folder = tmp_path.resolve() / "notes"
    write(folder, "credentials.ini", "a long name.md")
    short = {}
    for name in ("credentials.ini", "a long name.md"):
        buffer = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetShortPathNameW(str(folder / name), buffer, 1024)
        short[name] = str(folder / Path(buffer.value).name)
    if "~" not in Path(short["credentials.ini"]).name:
        pytest.skip("This disk makes no short names")
    watcher = VaultWatcher(WatcherConfig([str(folder)], db_path=str(tmp_path / "r.db")))
    watcher._reindex(list(short.values()))
    assert rows_of(tmp_path / "r.db") == {str(folder / "a long name.md")}


CODE_AND_GUIDES = (
    "py js ts jsx tsx go rs rb java c cpp cc h hpp cs kt kts php proto scala svelte swift "
    "tf vue css sql md rst adoc html htm"
)


def test_names_are_the_same_on_each_system():
    # Most of these types are in no index today, but that must not be the only reason.
    assert [name for name in SECRET_NAMES if not _never_indexed(name)] == []
    ordinary = [*ORDINARY_NAMES, *(f"secrets.{kind}" for kind in CODE_AND_GUIDES.split())]
    assert [name for name in ordinary if _never_indexed(name)] == []
    assert _never_indexed("C:\\notes\\.env") and _never_indexed("/notes/.env")
    assert not _never_indexed("/notes/.env/readme.md")
