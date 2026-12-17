# SPDX-License-Identifier: Apache-2.0
"""Exercise the local and Obsidian connectors on an actual directory tree."""

import os
from pathlib import Path

import pytest

from tokenpak.sources.base import ConnectorConfig
from tokenpak.sources.local import LocalConnector
from tokenpak.sources.obsidian import ObsidianConnector


def write(root, *paths):
    for rel in paths:
        target = root / rel
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text("Résumé 💡", encoding="utf-8")


def connector(root, **settings):
    return LocalConnector(ConnectorConfig("local", str(root), **settings))


def test_default_glob_visits_root_and_descendants_in_repeatable_order(tmp_path):
    write(tmp_path, "b.txt", "a.md", "b/東京.md", "a/b/c.md", "a/test.txt")
    source = connector(tmp_path)
    files = list(source.list_files())
    assert [file.path for file in files] == ["a.md", "b.txt", "a/test.txt", "a/b/c.md", "b/東京.md"]
    assert files == list(source.list_files())
    for file in files:
        assert Path(file.source_id) == tmp_path / file.path
        assert source.get_content(file) == "Résumé 💡".encode()


@pytest.mark.parametrize(
    ("include", "expected"),
    [
        (r"notes\**\*.md", {"notes/today.md", "notes/year/july.md"}),
        ("**/*.md", {"root.md", "notes/today.md", "notes/year/july.md"}),
        ("*.md", {"root.md", "notes/today.md", "notes/year/july.md"}),
        ("**/year/**/*.md", {"notes/year/july.md"}),
        ("**/*", {"root.md", "notes/today.md", "notes/year/july.md", "other.txt"}),
    ],
)
def test_patterns_handle_zero_directory_segments_and_exclusions(tmp_path, include, expected):
    write(
        tmp_path,
        "root.md",
        "notes/today.md",
        "notes/year/july.md",
        "other.txt",
        "private.md",
        "notes/year/private.md",
        "notes/skip/july.md",
    )
    source = connector(
        tmp_path, include_patterns=[include], exclude_patterns=["**/private.md", r"notes\skip\*"]
    )
    assert {file.path for file in source.list_files()} == expected


def test_delta_sync_handles_utc_and_explicit_offsets(tmp_path):
    write(tmp_path, "old.md", "now.md")
    os.utime(tmp_path / "old.md", (1704067199, 1704067199))
    os.utime(tmp_path / "now.md", (1704067200, 1704067200))
    source = connector(tmp_path)
    for stamp in ("2024-01-01T00:00:00Z", "2023-12-31T16:00:00-08:00"):
        assert [file.path for file in source.list_files(stamp)] == ["now.md"]
    with pytest.raises(ValueError):
        list(source.list_files("bad timestamp"))


def test_epoch_is_a_real_cutoff(tmp_path, monkeypatch):
    write(tmp_path, "before.md")
    original = Path.lstat

    def lstat(path):
        info = original(path)
        if path.name == "before.md":
            return os.stat_result((*info[:8], -1, info.st_ctime))
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    assert list(connector(tmp_path).list_files("1970-01-01T00:00:00Z")) == []


def test_obsidian_note_types_and_embeds(tmp_path):
    write(
        tmp_path,
        "today.md",
        "notes/2026-10-02.md",
        "image.png",
        ".obsidian/data.md",
        ".trash/archive/deleted.md",
        "private.md",
    )
    cfg = ConnectorConfig("obsidian", str(tmp_path), exclude_patterns=["private.md"])
    source = ObsidianConnector(cfg)
    before = list(cfg.exclude_patterns)
    ObsidianConnector(cfg)
    assert cfg.exclude_patterns == before
    assert [(file.path, file.file_type) for file in source.list_files()] == [
        ("today.md", "note"),
        ("notes/2026-10-02.md", "daily-note"),
    ]
    text = "See [[First|link]] ![[map.png|200]] [[First]] ![[end]]"
    assert source.extract_links(text) == ["First", "map.png", "First", "end"]
