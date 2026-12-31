# SPDX-License-Identifier: Apache-2.0
"""An uninstall names a sentence of our guidance that somebody moved out of our section."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tokenpak.companion.codex import agents_md
from tokenpak.companion.codex import uninstall as codex
from tokenpak.companion.gemini import gemini_md
from tokenpak.companion.gemini import uninstall as gemini
from tokenpak.core.managed_sections import CODEX_GUIDANCE, guidance_left, merge_managed_section

MINE = "# My rules\n\nKeep tests short.\n"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("HOME", "USERPROFILE", "CODEX_HOME", "GEMINI_CLI_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.setenv("PATH", "")
    return tmp_path


@pytest.mark.parametrize(
    ("text", "left"),
    [
        (MINE, ""),
        ("TokenPak Companion", ""),
        ("Use TokenPak", ""),
        ("Use the companion MCP tools of TokenPak when you need them.", ""),
        ("Use TokenPak companion MCP tools", "Use TokenPak companion MCP tools"),
        ("- *Use* TokenPak\n  companion `MCP`\ttools!", "Use TokenPak companion MCP tools"),
        ("x vault_search, resolve_ctx) when durable project context is needed. y", "vault_search"),
        ("when durable project context is needed", ""),
    ],
)
def test_what_is_a_sentence_of_ours(text: str, left: str) -> None:
    found = guidance_left(text, CODEX_GUIDANCE)
    assert found.startswith(left) and bool(found) == bool(left)
    assert not guidance_left(text, "", "four words are here")
    assert len(guidance_left(CODEX_GUIDANCE * 2, CODEX_GUIDANCE)) <= 100


@pytest.mark.parametrize("section", [agents_md.generate_agents_md("lean"), CODEX_GUIDANCE])
def test_each_whole_sentence_of_ours_is_found(section: str) -> None:
    sentences = re.split(r"(?<=\.)\s+|\n\s*\n|\n(?=[-#])", section.strip())
    long = [text for text in sentences if len(re.findall(r"\w+", text)) >= 5]
    assert long
    for text in long:
        assert guidance_left(f"# Mine\n\nHello. {text} Bye.", section), text
        assert not guidance_left(" ".join(re.findall(r"\w+", text)[:4]), section), text


CODEX_TEXTS = {
    "this version": agents_md.generate_agents_md("lean").partition("\n")[2],
    "one line": "- Prefer targeted file reads over whole-file reads.\n",
    "the first version": agents_md._EARLIER_GUIDANCE,
    "default on": CODEX_GUIDANCE.partition("\n")[2],
}


@pytest.mark.parametrize("text", CODEX_TEXTS.values(), ids=CODEX_TEXTS)
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside the section"])
def test_the_codex_step_names_it(home: Path, text: str, beside: bool) -> None:
    path = home / "AGENTS.md"
    path.write_text(MINE + text, encoding="utf-8")
    before = path.read_bytes()
    if beside:
        agents_md.install_agents_md()
    changed, detail = codex._clean_guidance(path)
    assert changed is beside
    assert path.read_bytes() == before
    assert f"\nleft in {path}, because the marks of TokenPak are not around it: " in detail
    path.write_text(MINE, encoding="utf-8")
    assert "left in" not in codex._clean_guidance(path)[1]


LINE = "- Prefer targeted file reads over whole-file reads.\n"
# Where the user can put a line of a section, and the section stays. Each has the changed section.
PLACES = {
    "before": "{line}\n{section}",
    "under a heading": "{section}\n## Mine\n\n{line}",
    "behind it": "{section}\n{line}",
    "nowhere": "{section}\n# Mine\n",
}
# What the user can do with a section that has marks.
STANDS = {
    "changed": lambda section: section.replace("TokenPak companion", "The companion", 1),
    "without the first mark": lambda section: section.partition("\n")[2],
    "without the last mark": lambda section: section.rstrip("\n").rpartition("\n")[0] + "\n",
}
OLD_SECTION = f"""\
{agents_md._HEADING}

{agents_md._EARLIER_GUIDANCE}

## Context hygiene
{LINE}
## Verification
- Something that the user changed.
"""


def _named(said: str, path: Path) -> bool:
    return f"left in {path}, because the marks of TokenPak are not around it: " in said


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("style", ["standard", "lean"])
def test_a_line_that_moved_out_of_the_codex_section_is_named(
    home: Path, style: str, place: str
) -> None:
    path = home / "AGENTS.md"
    section = agents_md.generate_agents_md(style).replace(LINE, "")
    path.write_text(PLACES[place].format(line=LINE, section=section), encoding="utf-8")
    before = path.read_bytes()
    changed, detail = codex._clean_guidance(path)
    assert not changed and path.read_bytes() == before
    assert f"kept the TokenPak section of {path}" in detail
    assert _named(detail, path) == (place != "nowhere")
    assert ("whole-file reads" in detail) == (place != "nowhere")


@pytest.mark.parametrize("moved", ["", f"\n# Mine\n{LINE}"])
def test_the_headings_of_an_old_codex_section_are_not_of_the_user(home: Path, moved: str) -> None:
    path = home / "AGENTS.md"
    path.write_text(OLD_SECTION + moved, encoding="utf-8")
    assert _named(codex._clean_guidance(path)[1], path) == bool(moved)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("how", STANDS)
def test_a_sentence_that_moved_out_of_the_marked_section_is_named(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
    place: str,
) -> None:
    path = home / "AGENTS.md"
    section = STANDS[how](merge_managed_section("", CODEX_GUIDANCE))
    line = CODEX_GUIDANCE.split("\n")[1]
    path.write_text(PLACES[place].format(line=line, section=section), encoding="utf-8")
    before = path.read_bytes()
    assert codex.run() == 1
    said = capsys.readouterr().out
    assert path.read_bytes() == before
    assert f"[!!] AGENTS.md: the marked TokenPak section is still in {path}" in said
    assert _named(said, path) == (f"  [--] left in {path}" in said) == (place != "nowhere")


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("how", STANDS)
def test_a_line_that_moved_out_of_the_gemini_block_is_named(
    home: Path, capsys: pytest.CaptureFixture[str], how: str, place: str
) -> None:
    path = gemini_md.resolve_paths().gemini_md
    gemini_md.install_gemini_md()
    section = path.read_text(encoding="utf-8")
    assert LINE in section
    section = STANDS[how](section.replace(LINE, ""))
    path.write_text(PLACES[place].format(line=LINE, section=section), encoding="utf-8")
    before = path.read_bytes()
    for run in ("first", "second"):
        gemini.run(client="all")
        said = capsys.readouterr().out
        assert path.read_bytes() == before
        assert "TokenPak block" in said, "the report names the block that stays"
        assert _named(said, path) == (place != "nowhere"), run


@pytest.mark.parametrize("keep", ["all", "one line"])
def test_the_gemini_step_names_it_and_keeps_the_record(
    home: Path, capsys: pytest.CaptureFixture[str], keep: str
) -> None:
    path = gemini_md.resolve_paths().gemini_md
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(MINE.rstrip("\n"), encoding="utf-8")  # The record says so.
    gemini_md.install_gemini_md()
    record = gemini_md.OwnershipRecord(path).path
    assert record.exists()
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines(keepends=True)
        if "tokenpak-companion:" not in line and gemini_md.SECTION_MARKER not in line
    ]
    if keep == "one line":
        lines = [line for line in lines if line in MINE or "whole-file reads" in line]
    path.write_text("".join(lines), encoding="utf-8")
    before = path.read_bytes()
    for run in ("first", "second"):
        assert gemini.is_installed(), run
        assert gemini.run(client="all") == 0
        said = capsys.readouterr().out
        assert path.read_bytes() == before
        assert f"[--] left in {path}, because the marks" in said, run
        assert record.exists(), "it is not true that all is gone"
    path.write_text(MINE, encoding="utf-8")
    assert gemini.run(client="all") == 0
    assert "left in" not in capsys.readouterr().out
    assert not record.exists() and not gemini.is_installed()
