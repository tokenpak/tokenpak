# SPDX-License-Identifier: Apache-2.0
"""An explicit search finds each match in a small vault. The automatic one does not change."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.proxy.test_app_endpoint_dispatch import _fake_handler
from tokenpak.proxy import server, vault_bridge
from tokenpak.vault import pak_adapter, sqlite_backend
from tokenpak.vault._search_policy import explicit_search
from tokenpak.vault.retrieval import vault_index

BACKENDS = {
    "proxy": vault_bridge.VaultIndex,
    "vault": vault_index.VaultIndex,
    "sqlite": sqlite_backend.SQLiteRetrievalBackend,
}


def vault(folder: Path, count: int, kind: str = "proxy"):
    """*count* files with common words, and one unique word in each."""
    blocks = folder / "blocks"
    blocks.mkdir(parents=True)
    entries = {}
    for number in range(count):
        name = f"notes/file{number}.md"
        text = f"how to use the notes of this project, shared words here\nunique{number}term\n"
        path = blocks / f"{name}.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())
        entries[name] = {"source_path": name, "raw_tokens": 12}
    (folder / "index.json").write_text(json.dumps({"blocks": entries}), encoding="utf-8")
    index = BACKENDS[kind](str(folder))
    index.maybe_reload()
    assert index.available
    return index


def names(results) -> list[str]:
    return [str(block["block_id"]) for block, _ in results]


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("count", [1, 2, 3, 5, 10, 20])
def test_a_unique_word_finds_its_file(tmp_path, kind, count):
    index = vault(tmp_path, count, kind)
    last = count - 1
    for query in (f"unique{last}term", f"how is the Unique{last}Term used?"):
        assert names(explicit_search(index, query, top_k=5))[:1] == [f"notes/file{last}.md"]
    for query in ("absent", "nothing matches"):
        assert explicit_search(index, query, top_k=5) == []


@pytest.mark.parametrize("kind", BACKENDS)
def test_words_that_say_nothing_find_nothing(tmp_path, kind):
    index = vault(tmp_path, 5, kind)
    for query in ("how to use the", "of this", "it's", "", "  ", "?!"):
        assert explicit_search(index, query, top_k=5) == [], query
    assert len(explicit_search(index, "project", top_k=3)) == 3


def test_a_large_vault_keeps_its_limit(tmp_path):
    index = vault(tmp_path, 21)
    for query in ("project", "unique3term", "how to use the notes", "file3", "notes", "used."):
        assert explicit_search(index, query, top_k=5) == index.search(query, top_k=5)
    assert names(explicit_search(index, "unique3term", top_k=5)) == ["notes/file3.md"]
    for query in ("file3.md", "notes/file3", "Notes\\file3.md"):
        assert index.search(query, top_k=5) == []
        assert names(explicit_search(index, query, top_k=5)) == ["notes/file3.md"]
    assert len(explicit_search(index, "notes/", top_k=5)) == 5
    assert explicit_search(index, "notes/absent.md", top_k=5) == []


def test_the_limit_of_the_caller_counts(tmp_path):
    index = vault(tmp_path, 5)
    for limit in (0.0, 1.0, 2.0, 50.0):
        found = explicit_search(index, "unique3term", top_k=5, min_score=limit)
        assert found == index.search("unique3term", top_k=5, min_score=limit)
        paks = pak_adapter.search_as_paks("unique3term", min_score=limit, vault_index=index)
        assert len(paks) == len(found)
    assert len(pak_adapter.search_as_paks("unique3term", vault_index=index)) == 1


def test_a_path_finds_its_file(tmp_path):
    index = vault(tmp_path, 13)
    for query in ("notes/file1.md", "NOTES\\FILE1.md", "file1.md", "file1"):
        found = explicit_search(index, query, top_k=5)
        assert names(found)[0] == "notes/file1.md", query
        assert found[0][1] == 2.0
    assert len(explicit_search(index, "file1", top_k=20)) == 4  # 1, 10, 11 and 12
    assert explicit_search(index, "file1 absent", top_k=5) == []
    assert explicit_search(index, "md", top_k=5) == []


def test_the_automatic_injection_does_not_change(tmp_path):
    index = vault(tmp_path, 5)
    assert index.search("unique3term") == []
    assert index.compile_injection("unique3term") == ("", 0, [])


def test_the_route_of_the_proxy(tmp_path, monkeypatch):
    index = vault(tmp_path, 3)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: index)
    for query, expected in (("unique2term", ["notes/file2.md"]), ("absent", []), ("the", [])):
        handler = _fake_handler(f"/tpk/v1/vault/search?q={query}")
        server._ProxyHandler.do_GET(handler)
        body = json.loads(handler.wfile.getvalue())
        assert [row["block_id"] for row in body["results"]] == expected
        assert body["count"] == len(expected)


def test_an_index_that_says_no_size():
    class Index:
        def search(self, query, *, top_k, min_score):
            return [({"block_id": query}, min_score)][:top_k]

    assert explicit_search(Index(), "the word", top_k=1) == [({"block_id": "the word"}, 2.0)]


def entries(folder: Path, paths: dict[str, object], text: str = "zebra") -> None:
    """Blocks with these values as ``source_path``. Each has the same text."""
    (folder / "blocks").mkdir(parents=True, exist_ok=True)
    for name in paths:
        (folder / "blocks" / f"{name}.txt").write_bytes(text.encode())
    data = {"blocks": {name: {"source_path": path} for name, path in paths.items()}}
    (folder / "index.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("more", [0, 30])
def test_a_path_with_spaces(tmp_path, kind, more):
    paths = {f"b{n}": f"x/{n}.md" for n in range(more)}
    entries(tmp_path, {"plan": "My Notes/Plan B.md", "other": "a.md", **paths})
    index = BACKENDS[kind](str(tmp_path))
    index.maybe_reload()
    for query in ("My Notes/Plan B.md", "notes\\plan b", " Plan B.md "):
        assert names(explicit_search(index, query, top_k=5)) == ["plan"], query


@pytest.mark.parametrize("kind", BACKENDS)
def test_usual_words_find_no_path(tmp_path, kind):
    paths = ["notes/other.md", "show.md", "share/format.md", "install.md"]
    entries(tmp_path, {f"b{n}": path for n, path in enumerate(paths)})
    index = BACKENDS[kind](str(tmp_path))
    index.maybe_reload()
    for query in ("the", "how", "for", "not", "all", "for all"):
        assert explicit_search(index, query, top_k=5) == [], query


@pytest.mark.parametrize("kind", BACKENDS)
def test_paths_that_are_no_text(tmp_path, kind):
    entries(tmp_path, {"a": 5, "b": "b.md", "c": None, "d": ["x.md"], "e": "e.md"})
    index = BACKENDS[kind](str(tmp_path))
    index.maybe_reload()
    assert len(explicit_search(index, "zebra", top_k=9)) >= 3
    assert names(explicit_search(index, "b.md", top_k=1)) == ["b"]
    if kind == "proxy":
        assert explicit_search(index, "none", top_k=5) == []


def test_a_large_sqlite_index_does_not_read_all_texts(tmp_path, monkeypatch):
    index = vault(tmp_path, 21, "sqlite")

    def refuse(_self):
        raise AssertionError("this reads the text of each file")

    monkeypatch.setattr(sqlite_backend.SQLiteRetrievalBackend, "blocks", property(refuse))
    assert names(explicit_search(index, "unique3term", top_k=5)) == ["notes/file3.md"]
    assert names(explicit_search(index, "file3.md", top_k=5)) == ["notes/file3.md"]


def test_a_pak_found_by_its_path_has_the_time_of_its_file(tmp_path):
    index = vault(tmp_path, 3, "vault")
    os.utime(tmp_path / "blocks" / "notes" / "file1.md.txt", (1_600_000_000, 1_600_000_000))
    for query in ("unique1term", "file1.md"):
        (pak,) = pak_adapter.search_as_paks(query, vault_index=index)
        assert pak.source.created_at.startswith("2020-09-13"), query
