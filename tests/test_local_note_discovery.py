# SPDX-License-Identifier: Apache-2.0
"""Exercise the local and Obsidian connectors on an actual directory tree."""

import ntpath
import os
import posixpath
import re
from datetime import datetime
from pathlib import Path

import pytest

from tokenpak.sources import local
from tokenpak.sources.base import ConnectorConfig
from tokenpak.sources.local import LocalConnector
from tokenpak.sources.obsidian import ObsidianConnector

# Windows refuses os.symlink without Developer Mode or the symlink privilege.
ERROR_PRIVILEGE_NOT_HELD = 1314


def write(root, *paths):
    for rel in paths:
        target = root / rel
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text("Résumé 💡", encoding="utf-8")


def connector(root, **settings):
    return LocalConnector(ConnectorConfig("local", str(root), **settings))


def link(target, path, *, directory=False):
    """Create a symbolic link. Skip only where Windows does not let this account make one."""
    try:
        os.symlink(target, path, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == ERROR_PRIVILEGE_NOT_HELD:
            pytest.skip(
                "os.symlink needs Developer Mode or SeCreateSymbolicLinkPrivilege on Windows; "
                "CI on Linux runs this test"
            )
        raise


def listing(source):
    return [(file.path, file.source_id) for file in source.list_files()]


def test_default_glob_visits_root_and_descendants_in_repeatable_order(tmp_path):
    write(tmp_path, "b.txt", "a.md", "b/東京.md", "a/b/c.md", "a/test.txt")
    source = connector(tmp_path)
    files = list(source.list_files())
    assert [file.path for file in files] == ["a.md", "b.txt", "a/test.txt", "a/b/c.md", "b/東京.md"]
    assert files == list(source.list_files())
    for file in files:
        assert Path(file.source_id) == tmp_path / file.path
        assert source.get_content(file) == "Résumé 💡".encode()


NOTES = (
    "root.md",
    "notes/today.md",
    "notes/year/july.md",
    "other.txt",
    "private.md",
    "notes/year/private.md",
    "notes/skip/july.md",
)


@pytest.mark.parametrize(
    ("include", "expected"),
    [
        ("notes/**/*.md", {"notes/today.md", "notes/year/july.md"}),
        ("**/*.md", {"root.md", "notes/today.md", "notes/year/july.md"}),
        ("*.md", {"root.md", "notes/today.md", "notes/year/july.md"}),
        ("**/year/**/*.md", {"notes/year/july.md"}),
        ("**/*", {"root.md", "notes/today.md", "notes/year/july.md", "other.txt"}),
    ],
)
def test_patterns_handle_zero_directory_segments_and_exclusions(tmp_path, include, expected):
    write(tmp_path, *NOTES)
    source = connector(
        tmp_path, include_patterns=[include], exclude_patterns=["**/private.md", "notes/skip/*"]
    )
    assert {file.path for file in source.list_files()} == expected


@pytest.mark.skipif(os.name != "nt", reason="only Windows paths use a backslash as a separator")
def test_windows_filters_accept_either_separator(tmp_path):
    write(tmp_path, *NOTES)
    source = connector(
        tmp_path,
        include_patterns=[r"notes\**\*.md"],
        exclude_patterns=[r"**\private.md", r"notes\skip\*"],
    )
    assert {file.path for file in source.list_files()} == {"notes/today.md", "notes/year/july.md"}


@pytest.mark.skipif(os.name == "nt", reason="Windows does not allow a backslash in a file name")
def test_posix_filters_keep_a_backslash_literal(tmp_path):
    write(tmp_path, "notes/Budget\\private.md", "notes/Budget/private.md", "notes/keep.md")
    pattern = r"notes/Budget\private.md"
    excluded = connector(tmp_path, exclude_patterns=[pattern])
    assert {file.path for file in excluded.list_files()} == {
        "notes/Budget/private.md",
        "notes/keep.md",
    }
    included = connector(tmp_path, include_patterns=[pattern])
    assert [file.path for file in included.list_files()] == ["notes/Budget\\private.md"]


@pytest.mark.parametrize(
    ("windows", "path", "pattern", "expected"),
    [
        # POSIX: a backslash is part of the file name, as on main.
        (False, "notes/Budget\\private.md", r"notes/Budget\private.md", True),
        (False, "notes/Budget/private.md", r"notes/Budget\private.md", False),
        (False, "notes/Budget\\private.md", r"**/Budget\private.md", True),
        (False, "notes/Budget/private.md", r"**/Budget\private.md", False),
        (False, "notes/today.md", r"notes\**\*.md", False),
        (False, "notes/today.md", r"notes\*", False),
        (False, "Notes/Today.md", "notes/*.md", False),
        # Windows: either separator and any case, as fnmatch's normcase gave main.
        (True, "notes/today.md", r"notes\**\*.md", True),
        (True, "notes/year/july.md", r"notes\**\*.md", True),
        (True, "notes/skip/july.md", r"notes\skip\*", True),
        (True, "root.md", r"**\*.md", True),
        (True, "Notes/Today.md", "notes/*.md", True),
    ],
)
def test_backslash_separates_only_where_the_platform_does(
    monkeypatch, windows, path, pattern, expected
):
    monkeypatch.setattr(local, "_BACKSLASH_SEPARATES", windows)
    monkeypatch.setattr(os.path, "normcase", ntpath.normcase if windows else posixpath.normcase)
    assert local._matches(path, pattern) is expected


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        # A final ** needs at least one component below what precedes it.
        ("build", "**/build/**", False),
        ("scripts/build", "**/build/**", False),
        ("build/out.md", "**/build/**", True),
        ("scripts/build/out.md", "**/build/**", True),
        ("scripts/build/a/b.md", "**/build/**", True),
        (".trash", "**/.trash/**", False),
        ("notes/.trash", "**/.trash/**", False),
        (".trash/old.md", "**/.trash/**", True),
        ("a", "**/**", True),
        # A leading or inner ** may match no directory.
        ("root.md", "**/*.md", True),
        ("notes/b.md", "notes/**/b.md", True),
        ("notes/x/y/b.md", "notes/**/b.md", True),
        ("build/out.md", "**/build/*", True),
        # Patterns without **/ keep main's fnmatch result.
        ("notes", "notes/**", False),
        ("notes/a/b.md", "notes/**", True),
        ("notes/a/b.md", "notes/*", True),
    ],
)
def test_double_star_segments(path, pattern, expected):
    assert local._matches(path, pattern) is expected


@pytest.mark.parametrize("name", ["build", ".trash"])
def test_final_double_star_matches_inside_a_directory_not_a_file_of_that_name(tmp_path, name):
    pattern = f"**/{name}/**"
    files, dirs = tmp_path / "files", tmp_path / "dirs"
    write(files, name, f"scripts/{name}", "keep.md")
    write(dirs, f"{name}/out.md", f"scripts/{name}/out.md", "keep.md")

    def paths(root, **settings):
        return {file.path for file in connector(root, **settings).list_files()}

    # Regular files named like the directory stay out of the pattern, at the root
    # and nested, as on main.
    assert paths(files, exclude_patterns=[pattern]) == {name, f"scripts/{name}", "keep.md"}
    assert paths(files, include_patterns=[pattern]) == set()
    # Files inside a directory of that name match, at the root and nested.
    assert paths(dirs, exclude_patterns=[pattern]) == {"keep.md"}
    assert paths(dirs, include_patterns=[pattern]) == {f"{name}/out.md", f"scripts/{name}/out.md"}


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
    original = os.stat

    def stat(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        # Only a stat that follows links sees the old time, as for a linked file
        # whose target is older than the link itself.
        if (
            kwargs.get("follow_symlinks", True)
            and isinstance(path, (str, os.PathLike))
            and Path(path).name == "before.md"
        ):
            return os.stat_result((*info[:8], -1, info.st_ctime))
        return info

    monkeypatch.setattr(os, "stat", stat)
    assert list(connector(tmp_path).list_files("1970-01-01T00:00:00Z")) == []


@pytest.mark.parametrize("make", [LocalConnector, ObsidianConnector])
def test_links_to_regular_files_are_listed_under_the_link_path(tmp_path, make):
    vault, outside = tmp_path / "vault", tmp_path / "outside"
    write(vault, "notes/real.md")
    outside.mkdir()
    target = outside / "target.md"
    target.write_bytes(b"linked note body")
    os.utime(target, (1704067200, 1704067200))
    link(target, vault / "linked.md")  # absolute target outside the root
    link(Path("notes", "real.md"), vault / "alias.md")  # relative target inside the root
    source = make(ConnectorConfig(make.name, str(vault)))
    root = vault.resolve()

    files = {file.path: file for file in source.list_files()}
    assert list(files) == ["alias.md", "linked.md", "notes/real.md"]
    linked = files["linked.md"]
    # The key and the source ID name the link, as on main; size, time and
    # content come from the target.
    assert linked.source_id == str(root / "linked.md")
    assert linked.size_bytes == len(b"linked note body")
    assert linked.modified_at == datetime.fromtimestamp(1704067200).isoformat()
    assert source.get_content(linked) == b"linked note body"
    assert files["alias.md"].source_id == str(root / "alias.md")
    assert source.get_content(files["alias.md"]) == "Résumé 💡".encode()
    # The cutoff reads the target's time, not the time of the link itself.
    assert [file.path for file in source.list_files("2024-01-01T00:00:01Z")] == [
        "alias.md",
        "notes/real.md",
    ]


@pytest.mark.parametrize("make", [LocalConnector, ObsidianConnector])
def test_dangling_and_looping_file_links_are_skipped(tmp_path, make):
    write(tmp_path, "note.md")
    link(tmp_path / "missing.md", tmp_path / "dangling.md")
    link(tmp_path / "self.md", tmp_path / "self.md")
    link(tmp_path / "a.md", tmp_path / "b.md")
    link(tmp_path / "b.md", tmp_path / "a.md")
    source = make(ConnectorConfig(make.name, str(tmp_path)))
    assert [file.path for file in source.list_files()] == ["note.md"]


@pytest.mark.timeout(30)
@pytest.mark.parametrize("make", [LocalConnector, ObsidianConnector])
def test_directory_links_are_not_traversed(tmp_path, make):
    vault, outside = tmp_path / "vault", tmp_path / "outside"
    write(vault, "note.md", "sub/inner.md")
    write(outside, "other.md")
    link(outside, vault / "linked", directory=True)
    link(vault, vault / "sub" / "loop", directory=True)
    link(tmp_path / "gone", vault / "gone", directory=True)
    source = make(ConnectorConfig(make.name, str(vault)))
    assert [file.path for file in source.list_files()] == ["note.md", "sub/inner.md"]


@pytest.mark.skipif(os.name != "nt", reason="drive letters and backslashes are Windows paths")
def test_windows_spellings_of_the_root_give_the_same_keys(tmp_path):
    write(tmp_path, "root.md", "notes/day/today.md")
    native = str(tmp_path.resolve())
    expected = listing(connector(native))
    assert [path for path, _ in expected] == ["root.md", "notes/day/today.md"]
    spellings = {
        native.replace("\\", "/"),
        native.replace("/", "\\"),
        native[0].lower() + native[1:],
        native[0].upper() + native[1:],
        native + "\\",
        native.replace("\\", "/", 1),
    }
    for spelling in spellings:
        assert listing(connector(spelling)) == expected, spelling


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_root_reached_through_a_directory_link_gives_the_same_keys(tmp_path, kind):
    real = tmp_path / "vault"
    write(real, "root.md", "notes/today.md")
    alias = tmp_path / "alias"
    if kind == "junction":
        if os.name != "nt":
            pytest.skip("directory junctions exist only on Windows")
        import _winapi

        _winapi.CreateJunction(str(real), str(alias))
    else:
        link(real, alias, directory=True)
    assert listing(connector(alias)) == listing(connector(real))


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


def obsidian():
    return ObsidianConnector(ConnectorConfig("obsidian", "."))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A literal [[ (here in inline code) does not swallow a later link or embed.
        ("Type `[[` to open the picker. ![[picker.png|300]]", ["picker.png"]),
        ("Type `[[` then pick [[Target]].", ["Target"]),
        ("`[[` [[A]] ![[b.png|9]] `[[`", ["A", "b.png"]),
        ("[[a|b [[c]]", ["c"]),
        ("[[Draft [[Final|v2]] ![[x.png]]", ["Final", "x.png"]),
        # Two links on one line and an embed after a plain link.
        ("[[A]] and [[B|b]]", ["A", "B"]),
        ("See [[A]] then ![[b.png|9]]", ["A", "b.png"]),
        ("[[A|x]][[B]]![[c.pdf#page=2]]", ["A", "B", "c.pdf#page=2"]),
        # A target or alias does not continue on the next line, as in Obsidian.
        ("[[Plan|our quarterly\nplan]]", []),
        ("[[Plan|our quarterly\r\nplan]]", []),
        ("[[Two\nlines]] [[Next]]", ["Next"]),
    ],
)
def test_obsidian_links_stop_at_a_new_link_opener(text, expected):
    assert obsidian().extract_links(text) == expected


def main_extract_links(content):
    """origin/main's extractor: the reference for links in ordinary notes."""
    wiki_links = re.findall(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", content)
    embeds = re.findall(r"!\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", content)
    return wiki_links + embeds


LINKS = [
    "[[Project Plan]]",
    "[[Project Plan|the plan]]",
    "[[Project Plan#Goals]]",
    "[[Project Plan#^block-1|that block]]",
    "[[folder/Sub Note]]",
    "[[東京 メモ|Tokyo]]",
    "[[2026-10-02]]",
    "[[Note\\|in a table]]",
    "![[diagram.png]]",
    "![[diagram.png|300]]",
    "![[report.pdf#page=3]]",
    "![[Meeting Notes#Actions]]",
]
PROSE = [
    "Plain text with [brackets] and (parens).",
    "A [markdown link](https://example.com/a?b=1).",
    "- [ ] open task",
    "`inline code` and **bold**",
    "> quoted line",
    "",
]


def ordinary_notes():
    for i, first in enumerate(LINKS):
        for j, second in enumerate(LINKS):
            lines = [
                "---",
                "tags: [notes]",
                "---",
                f"# Heading {i}",
                f"{PROSE[i % len(PROSE)]} {first} and {second}.",
                f"- item {second} {PROSE[j % len(PROSE)]}",
                f"| {first} | {second} |",
            ]
            yield ("\r\n" if (i + j) % 2 else "\n").join(lines)


def test_obsidian_keeps_every_link_main_found_in_ordinary_notes():
    source = obsidian()
    notes = list(ordinary_notes())
    assert len(notes) == len(LINKS) ** 2
    for note in notes:
        found = source.extract_links(note)
        assert set(main_extract_links(note)) <= set(found), note
        # main listed embeds a second time; each occurrence now appears once, in order.
        assert found == re.findall(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", note), note
