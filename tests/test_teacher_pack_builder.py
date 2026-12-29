from __future__ import annotations

import json
from pathlib import Path

import pytest

from tokenpak.compression.teacher import build_teacher_pack


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_teacher_builder_is_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    commands = tmp_path / "commands"
    output = tmp_path / "recipes"

    _write(
        source / "Task.md",
        """---
tags: [workflow, trigger]
---
Use trigger flow. See [doc](./missing.md)
""",
    )
    _write(source / "Guide.md", "#workflow\nSome context for workflow.")
    _write(commands / "trigger.py", "")
    _write(commands / "workflow.py", "")

    first = build_teacher_pack([str(source)], [str(commands)], str(output), version="v1")
    second = build_teacher_pack([str(source)], [str(commands)], str(output), version="v1")

    assert first.source_fingerprint == second.source_fingerprint

    recipes = json.loads(first.recipes_path.read_text(encoding="utf-8"))
    intents = [r["intent"] for r in recipes["recipes"]]
    assert intents == sorted(intents)
    assert all("required_blocks" in r and "optional_blocks" in r for r in recipes["recipes"])
    assert all("token_budget" in r for r in recipes["recipes"])


def test_teacher_builder_validation_reports_missing_and_stale(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    commands = tmp_path / "commands"
    output = tmp_path / "recipes"

    _write(source / "Only.md", "No matching tags or intents.")
    _write(commands / "nonmatch.py", "")

    result = build_teacher_pack(
        [str(source)], [str(commands)], str(output), version="v2", default_budget=10
    )
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))

    assert report["summary"]["missing_source_count"] >= 1
    assert "nonmatch" in report["missing_sources"]


@pytest.mark.parametrize("edited", ["Delete changes.", "deploy changes.", "Deploy  changes."])
def test_same_size_edit_changes_the_fingerprint(tmp_path: Path, edited: str) -> None:
    note = tmp_path / "notes" / "guide.md"
    _write(note, "Deploy changes.")
    _write(tmp_path / "commands" / "deploy.py", "raise RuntimeError('never execute the command')")
    args = [str(tmp_path / "notes")], [str(tmp_path / "commands")], str(tmp_path / "out")
    first = build_teacher_pack(*args)
    _write(note, edited)
    second = build_teacher_pack(*args)
    assert second.source_fingerprint != first.source_fingerprint
    report = json.loads(second.validation_path.read_text(encoding="utf-8"))
    assert report["source_fingerprint"] == second.source_fingerprint
    _write(note, "Deploy changes.")
    assert build_teacher_pack(*args).source_fingerprint == first.source_fingerprint


# One link per note, with True where the target file does not exist.
LINKS = {
    "[a](present.md)": False,
    "[a](sub/../present.md)": False,
    "[a](Folder)": False,
    "[a](present.md#intro)": False,
    "[a](Reference%20Note.md)": False,
    "[a](Issue%20%2312.md)": False,
    '[a](<Reference Note.md> "Overview")': False,
    '[a](present.md "Bob\'s notes")': False,
    "[a](https://example.org/missing.md)": False,
    "[a](mailto:someone@example.org)": False,
    "[a](#intro)": False,
    "[[LICENSE]]": False,
    "[[present.md]]": False,
    "[[present]]": False,
    "[[Release 1.2#Changes|Details]]": False,
    "[[#Heading]]": False,
    "[a](missing.md)": True,
    "[a](missing.md#part)": True,
    '[a](missing.md "Title")': True,
    "[a](bad%00name.md)": True,
    "[a](C:/teacher-pack-missing/a.md)": True,
    "[[Missing Note]]": True,
    "[[Missing 2.0|label]]": True,
    "[[missing.md]]": True,
    '[a](Guide%20Notes.md "Reference")': True,
    "[a](Guide%20Notes.md)": True,
    "[[doubled.md]]": True,
    "[[Folder]]": True,
    "[[Folder#Setup|Details]]": True,
    "[[Both]]": False,
    "[a](file:///C:/notes/missing.md)": True,
    "[a](file:missing.md)": True,
    "![](diagram(1).png)": False,
    "[[doubled.md#Part|label]]": True,
}


def test_only_links_to_absent_local_files_are_stale(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    for name in ("present.md", "Reference Note.md", "Issue #12.md", "Release 1.2.md", "LICENSE"):
        _write(root / name, "text")
    # Near misses: neither is the file that the link names.
    for name in ("Guide%20Notes.md", "doubled.md.md"):
        _write(root / name, "text")
    _write(root / "diagram(1).png", "image")
    (root / "Folder").mkdir()
    (root / "Both").mkdir()
    _write(root / "Both.md", "text")
    (root / "sub").mkdir()
    for number, link in enumerate(LINKS):
        _write(root / f"case{number:02}.md", link)
    result = build_teacher_pack([str(root)], [str(tmp_path / "none")], str(tmp_path / "out"))
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))
    flagged = {Path(r["ref"].split(" -> ", 1)[0]).stem for r in report["stale_refs"]}
    assert {link: f"case{n:02}" in flagged for n, link in enumerate(LINKS)} == LINKS
