# SPDX-License-Identifier: Apache-2.0
"""Vault files with the line ends of Windows, and text that is not ASCII."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import json
from pathlib import Path

import pytest

from tokenpak.compression.core import index_directory
from tokenpak.proxy.vault_bridge import VaultIndex
from tokenpak.vault._atomic import _atomic_write
from tokenpak.vault.retrieval import vault_index
from tokenpak.vault.retrieval.base import RetrievalQuery
from tokenpak.vault.retrieval.bm25 import BM25Retriever
from tokenpak.vault.semantic import loader
from tokenpak.vault.sqlite_backend import SQLiteRetrievalBackend


def index_with(folder: Path, text: str, stored: bytes, name: str = "a.md") -> VaultIndex:
    """An index with the hash of *text*, and a block file with *stored*."""
    (folder / "blocks").mkdir(parents=True, exist_ok=True)
    (folder / "blocks" / f"{name}.txt").write_bytes(stored)
    entry = {"source_path": name, "content_hash": hashlib.sha256(text.encode()).hexdigest()}
    (folder / "index.json").write_text(json.dumps({"blocks": {name: entry}}), encoding="utf-8")
    index = VaultIndex(str(folder))
    index.maybe_reload()
    return index


def stale(index: VaultIndex) -> int:
    return index.cache_stats["vault_index_stale_content_hashes"]


def read(index: VaultIndex, query: str) -> str:
    ((block, _),) = index.search(query, min_score=0.0)
    return str(block["content"])


def windows(text: str) -> bytes:
    """What older versions stored on Windows."""
    return text.replace("\n", "\r\n").encode()


@pytest.mark.parametrize(
    "text",
    [
        "word one\nline two\n",
        "word Grüße 東京\n\n\nend",
        "word\r\nwas there before\n",
        "word\rold\n",
        "word " + "x" * (64 * 1024 - 6) + "\nafter the first 64 KiB\n" * 5_000,
        "no line end word",
    ],
    ids=["short", "not-ascii", "crlf", "cr", "long", "one-line"],
)
def test_a_file_of_an_older_version_is_not_stale(tmp_path, text):
    for number, stored in enumerate((windows(text), text.encode())):
        index = index_with(tmp_path / str(number), text, stored)
        assert stale(index) == 0
        assert read(index, "word") == stored.decode()


def test_a_changed_file_is_stale(tmp_path):
    text = "word one\nline two\n"
    for number, stored in enumerate(
        (
            windows(text + "more\n"),
            windows("Word one\nline two\n"),
            b"word one\nline two",
            b"word one line two\r\n",
            b"word one\r\n\r\nline two\r\n",
        )
    ):
        index = index_with(tmp_path / str(number), text, stored)
        assert stale(index) == 1, stored
        assert read(index, "word").lower().startswith("word one")


def test_a_later_change_of_only_the_line_ends_is_seen(tmp_path):
    """One index generation never mixes two versions of a file."""
    text = "word one\nline two\n"
    index = index_with(tmp_path, text, windows(text))
    index._content_cache.clear()
    (tmp_path / "blocks" / "a.md.txt").write_bytes(text.encode())
    assert "content changed after indexing" in read(index, "word")


def test_new_files_have_the_text_as_it_is(tmp_path):
    for text in ("a\nb\n", "a\r\nb\r\n", "a\rb", "Grüße\n"):
        _atomic_write(tmp_path / "x.txt", text)
        assert (tmp_path / "x.txt").read_bytes() == text.encode()
    _atomic_write(tmp_path / "x.txt", b"a\nb\r\n")
    assert (tmp_path / "x.txt").read_bytes() == b"a\nb\r\n"


def test_index_of_a_folder(tmp_path, capsys):
    (tmp_path / "lf.md").write_bytes("zebra Grüße\nline\n".encode())
    (tmp_path / "crlf.md").write_bytes(b"yak\r\nline\r\n")
    index_directory(str(tmp_path))
    blocks = tmp_path / ".tokenpak" / "blocks"
    assert (blocks / "lf.md.txt").read_bytes() == "zebra Grüße\nline\n".encode()
    index = VaultIndex(str(tmp_path / ".tokenpak"))
    index.maybe_reload()
    assert stale(index) == 0
    assert "stale" not in capsys.readouterr().out


@pytest.fixture
def code_page(monkeypatch):
    """The default encoding of Windows, on each system."""
    original, opened = Path.read_text, builtins.open

    def read_text(self, encoding=None, *args, **options):
        return original(self, encoding or "cp1252", *args, **options)

    def open_(file, mode="r", *args, encoding=None, **options):
        return opened(file, mode, *args, encoding=encoding or "cp1252", **options)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(loader, "open", open_, raising=False)


# The second byte of "Í" in UTF-8 (C3 8D) is no character of this code page.
WORD = "wordÍ東京"


def test_the_other_readers_use_utf_8(tmp_path, code_page):
    text = f"zebra {WORD}\n"
    index_with(tmp_path, text, text.encode(), name="größeÍ.md")
    index = json.loads((tmp_path / "index.json").read_bytes())
    (tmp_path / "index.json").write_bytes(json.dumps(index, ensure_ascii=False).encode())

    retriever = BM25Retriever(str(tmp_path))
    query = RetrievalQuery(text="zebra", min_score=0.0)
    (found,) = asyncio.run(retriever.search(query))
    assert (found.content, found.doc_id) == (text, "größeÍ.md")

    backend = SQLiteRetrievalBackend(str(tmp_path))
    backend.maybe_reload()
    ((block, _),) = backend.search("zebra", min_score=0.0)
    assert (block["content"], block["block_id"]) == (text, "größeÍ.md")


def test_a_semantic_map_in_utf_8(tmp_path, code_page):
    path = tmp_path / "map.yaml"
    path.write_bytes(f'key: "{WORD}"\n'.encode())
    assert loader._load_yaml(str(path)) == {"key": WORD}


def test_an_index_that_is_not_utf_8(tmp_path, capsys):
    (tmp_path / "blocks").mkdir()
    (tmp_path / "index.json").write_bytes(b'{"blocks": {"\xff": {}}}')
    assert asyncio.run(BM25Retriever(str(tmp_path)).search(RetrievalQuery(text="x"))) == []
    for kind in (VaultIndex, vault_index.VaultIndex, SQLiteRetrievalBackend):
        index = kind(str(tmp_path))
        index.maybe_reload()
        assert not index.available
    assert "index read error" in capsys.readouterr().out
