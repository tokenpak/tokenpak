# SPDX-License-Identifier: Apache-2.0
"""TokenPak changes only its own lines in the AGENTS.md of Codex."""

from __future__ import annotations

import json
import os
import random
from pathlib import Path

import pytest

from tokenpak.companion.codex import _files, agents_md, doctor
from tokenpak.companion.codex.uninstall import clean_agents_md

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "codex_agents_md_texts.json"
SHIPPED = json.loads(_FIXTURE.read_text(encoding="utf-8"))["texts"]
HEADING = "# TokenPak Companion"
NOW = agents_md.generate_agents_md("standard")


@pytest.fixture(autouse=True)
def _standard_style(monkeypatch):
    monkeypatch.delenv("TOKENPAK_COMPANION_STYLE", raising=False)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "AGENTS.md"


def install(path, style=None):
    with pytest.MonkeyPatch.context() as patch:
        if style:
            patch.setenv("TOKENPAK_COMPANION_STYLE", style)
        assert agents_md._install_agents_md(codex_home=path.parent) == path
    return path.read_bytes()


def test_every_text_of_every_version_is_known():
    """If this fails after a change of the text: add it to `_SHIPPED` and to the fixture."""
    for style in ("standard", "lean"):
        assert agents_md.generate_agents_md(style) in SHIPPED
    assert len(set(SHIPPED)) == len(SHIPPED) == len(agents_md._SHIPPED)
    for text in SHIPPED:
        lines = text.split("\n")
        assert agents_md._blocks(lines) == [(0, len(lines) - 1)]


@pytest.mark.parametrize("old", range(len(SHIPPED)))
@pytest.mark.parametrize("end", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_an_old_text_is_replaced_and_removed(path, old, end):
    before, after = "# Mine\n\n- a \u6771\n", "my line, right below\n\n\n## And more\nlast"
    was = (before + "\n" + SHIPPED[old] + after).replace("\n", end).encode()
    path.write_bytes(was)
    assert install(path) == (before + "\n" + NOW + after).replace("\n", end).encode()
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == (before + "\n" + after).replace("\n", end).encode()


WINDOWS_CODE_PAGES = [874, 932, 936, 949, 950, *range(1250, 1259)]


@pytest.mark.parametrize("page", WINDOWS_CODE_PAGES)
def test_a_dash_in_the_code_page_of_windows(path, page):
    """Python wrote files in that code page, so old versions did not write UTF-8 there."""
    old = [text for text in SHIPPED if "\u2014" in text]
    assert old
    for text in old:
        try:
            written = text.replace("\n", "\r\n").encode(f"cp{page}")
        except UnicodeEncodeError:
            assert page in (932, 949)  # Without a dash, the old versions wrote nothing.
            continue
        path.write_bytes(b"caf\xe9\r\n\r\n" + written + b"\xe9")
        assert install(path) == b"caf\xe9\r\n\r\n" + NOW.replace("\n", "\r\n").encode() + b"\xe9"
        path.write_bytes(b"caf\xe9\r\n\r\n" + written)
        assert clean_agents_md(path)[0] is True
        assert path.read_bytes() == b"caf\xe9\r\n"


USER_TEXTS = {
    "one line": "Keep the tree green.\n",
    "no line end": "Keep the tree green.",
    "many blank lines": "\n\nKeep it.\n\n\n",
    "spaces at the end": "Keep it.  \n   ",
    "windows": "# A\r\n\r\nB \u6771\r\n",
    "windows, no line end": "# A\r\nB",
    "mixed": "# A\r\nB\nC\r\n",
    "a lone return at the end": "# A\nB\r",
    "windows, a lone return at the end": "# A\r\nB\r",
    "only returns": "# A\rB\r",
    "mark": "\ufeff# A\nB\n",
    "mark, windows": "\ufeff# A\r\nB",
    "another heading": "# TokenPak Companion notes\n\nMine.\n",
    "deeper heading": "## TokenPak Companion\n\nMine.\n",
    "in a sentence": "See # TokenPak Companion in the guide.\n",
    "code": "```\n# not a heading\n```\n",
    "our heading as code": "Like this:\n\n    # TokenPak Companion\n",
    "a blank line with spaces at the end": "Keep it.\n  \n",
}


@pytest.mark.parametrize("name", USER_TEXTS)
@pytest.mark.parametrize("style", ["standard", "lean"])
def test_install_and_uninstall_give_the_file_back(path, name, style):
    text = USER_TEXTS[name].encode()
    path.write_bytes(text)
    installed = install(path, style)
    assert installed.startswith(text)
    assert install(path, style) == installed
    windows = b"\r\n" in text if b"\n" in text else os.linesep == "\r\n"
    assert (f"{HEADING}\r\n".encode() in installed) == windows
    plain = installed.decode("utf-8-sig").replace("\r\n", "\n")
    assert "\n\n" + agents_md.generate_agents_md(style).rstrip("\n") in plain
    assert clean_agents_md(path) == (True, f"removed tokenpak section from {path}")
    assert path.read_bytes() == text
    assert clean_agents_md(path) == (False, "no TokenPak section to remove")


def test_a_line_of_spaces_before_the_section_stays(path):
    path.write_bytes(b"a\n  \n" + NOW.encode())
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == b"a\n  \n"


def test_bytes_that_are_not_text_stay(path):
    path.write_bytes(b"a\xff\xfe\x80\n")
    assert install(path) == b"a\xff\xfe\x80\n\n" + NOW.encode()
    clean_agents_md(path)
    assert path.read_bytes() == b"a\xff\xfe\x80\n"


@pytest.mark.parametrize("text", ["# Mine\r\n", "\u6771"])
@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "mark, utf-16-be"])
def test_utf_16_stays_as_it_is(path, monkeypatch, text, encoding):
    """UTF-8 after it would make the file useless. `>` in old PowerShell writes UTF-16."""
    mark = "\ufeff" if "mark" in encoding else ""
    was = (mark + text).encode(encoding.removeprefix("mark, "))
    if b"\0" not in was and was[:2] not in (b"\xff\xfe", b"\xfe\xff"):
        pytest.skip("nobody can see that these two bytes are UTF-16")
    path.write_bytes(was)
    assert install(path) == was
    assert clean_agents_md(path)[0] is False
    assert path.read_bytes() == was
    monkeypatch.setenv("CODEX_HOME", str(path.parent))
    assert doctor.check_agents_md() == (
        False,
        "TokenPak section missing from AGENTS.md: it is not a UTF-8 text",
    )


def test_a_section_that_an_old_version_added_to_utf_16(path, monkeypatch):
    """It is still kept up to date, so nobody says that it is missing."""
    start = "# Mine\r\n".encode("utf-16") + b"\n\n"
    path.write_bytes(start + SHIPPED[0].encode())
    assert install(path) == start + NOW.encode()
    assert agents_md._problem(path) == ""
    monkeypatch.setenv("CODEX_HOME", str(path.parent))
    assert doctor.check_agents_md()[0] is True


def test_a_lone_return_after_a_windows_section_stays(path):
    path.write_bytes((NOW.replace("\n", "\r\n") + "x\r").encode())
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == b"x\r"


def test_a_heading_with_spaces_is_a_section(path):
    path.write_bytes(f"{HEADING}  \nMine.\n".encode())
    assert install(path) == f"{HEADING}  \nMine.\n".encode()


def test_a_section_in_a_file_with_old_line_ends(path):
    """Classic Mac files have only returns. There is never a second section."""
    was = ("# Mine\n\n" + NOW).replace("\n", "\r").encode()
    path.write_bytes(was)
    assert install(path) == was


@pytest.mark.parametrize(
    "after", ["right below\n", "\n- mine\n", "\n## Mine\n\ntext\n", "x", "x\r"]
)
def test_text_after_the_section_stays(path, after):
    path.write_bytes((NOW + after).encode())
    assert install(path) == (NOW + after).encode()
    lean = agents_md.generate_agents_md("lean")
    assert install(path, "lean") == (lean + after).encode()
    assert install(path) == (NOW + after).encode()
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == after.encode()


def test_an_output_style_of_the_user_after_ours_stays(path):
    lean = agents_md.generate_agents_md("lean")
    mine = "\n## Output style\n\nMine.\n"
    path.write_bytes((SHIPPED[-1] + mine).encode())
    assert install(path, "lean") == (lean + mine).encode()
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == mine.encode()


def test_a_heading_of_the_user_ends_the_search_for_the_style(path):
    """Text about the style in a later part does not stop the updates."""
    mine = f"\n## Notes\n\nx\n\n# B\n\n{agents_md._STYLE_START}\n"
    path.write_bytes((SHIPPED[0] + mine).encode())
    assert install(path) == (NOW + mine).encode()


def test_the_start_of_the_style_is_in_each_text_with_a_style():
    for text in SHIPPED:
        assert (agents_md._STYLE_START in text) is (agents_md._STYLE_HEADING in text)


def changed_sections():
    lean = agents_md.generate_agents_md("lean")
    middle = NOW.index("- Prefer targeted")
    yield "a rule in the middle", NOW[:middle] + "- My rule.\n" + NOW[middle:]
    yield "one word", NOW.replace("Do NOT call", "Never call")
    yield "a rule less", NOW[:middle] + NOW[NOW.index("- If a prompt is blocked") :]
    yield "only the heading", HEADING + "\n"
    yield "own text", HEADING + "\n\nMine.\n"
    yield "the last line goes on", NOW.rstrip("\n") + " Mine.\n"
    yield "the style", lean.replace("Maximize information", "Maximize fun")
    style = lean.index("\n## Output style")
    yield "a rule before the style", lean[:style] + "- My rule.\n" + lean[style:]
    yield "a part before the style", lean[:style] + "\n## Mine\n\nx\n" + lean[style:]


@pytest.mark.parametrize("name,section", list(changed_sections()))
@pytest.mark.parametrize(
    "around", [("", ""), ("# A\n\n", "\n# B\n\ntext\n")], ids=["alone", "more"]
)
def test_a_section_that_the_user_changed_stays(path, monkeypatch, name, section, around):
    text = section.join(around).encode()
    path.write_bytes(text)
    for style in ("standard", "lean"):
        assert install(path, style) == text
    done, detail = clean_agents_md(path)
    assert not done and "kept the TokenPak section" in detail
    assert path.read_bytes() == text
    monkeypatch.setenv("CODEX_HOME", str(path.parent))
    good, detail = doctor.check_agents_md()
    assert good and "its section has changes" in detail


def test_a_changed_section_and_one_of_ours(path):
    """The changed one stays, and the other one is still kept up to date."""
    path.write_bytes(f"{HEADING}\nMine.\n\n{SHIPPED[0]}".encode())
    assert install(path) == f"{HEADING}\nMine.\n\n{NOW}".encode()
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == f"{HEADING}\nMine.\n".encode()


def test_two_sections_of_ours_become_one(path):
    path.write_bytes(f"a\n\n{SHIPPED[0]}\n# B\n\n{SHIPPED[1]}\nc\n".encode())
    assert install(path) == f"a\n\n{NOW}\n# B\n\nc\n".encode()
    path.write_bytes(f"a\n\n{SHIPPED[0]}\n# B\n\n{SHIPPED[1]}\nc\n".encode())
    assert clean_agents_md(path)[0] is True
    assert path.read_bytes() == b"a\n\n# B\n\nc\n"


@pytest.mark.parametrize("text", [None, b"", b"\n \r\n", b"\xef\xbb\xbf"])
def test_a_file_with_nothing_else_is_removed(path, text):
    if text is not None:
        path.write_bytes(text)
    end = {None: os.linesep, b"": os.linesep, b"\n \r\n": "\r\n"}.get(text, os.linesep)
    mark = b"\xef\xbb\xbf" if text == b"\xef\xbb\xbf" else b""
    assert install(path) == mark + NOW.replace("\n", end).encode()
    assert clean_agents_md(path) == (True, f"deleted {path} (only tokenpak section inside)")
    assert not path.exists()
    assert clean_agents_md(path) == (False, "AGENTS.md absent")


def test_our_text_without_its_last_line_end(path):
    path.write_bytes(SHIPPED[0].rstrip().encode())
    assert install(path) == NOW.rstrip().encode()
    assert clean_agents_md(path)[0] is True and not path.exists()


def test_a_heading_that_is_not_ours_is_no_section(path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(path.parent))
    path.write_bytes(f"{HEADING} notes\n".encode())
    assert doctor.check_agents_md() == (False, "TokenPak section missing from AGENTS.md")
    install(path)
    good, detail = doctor.check_agents_md()
    assert good and "changed" not in detail


@pytest.mark.parametrize("text", [b"", b"# A\r\n", b"\xef\xbb\xbfA", f"{HEADING}\nmine".encode()])
def test_a_second_install_writes_nothing(path, monkeypatch, text):
    path.write_bytes(text)
    installed = install(path)
    stamp = (path.stat().st_mtime_ns, path.stat().st_ino)

    def never(*_args, **_options):
        raise AssertionError("written")

    monkeypatch.setattr(_files, "write_bytes", never)
    monkeypatch.setattr(_files, "write_text", never)
    assert install(path) == installed
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == stamp


def test_a_linked_file_stays_a_link(path, tmp_path):
    real = tmp_path / "dotfiles.md"
    real.write_bytes(SHIPPED[0].encode())
    try:
        path.symlink_to(real)
    except OSError:
        pytest.skip("this user cannot make links")
    assert install(path) == NOW.encode()
    assert clean_agents_md(path)[0] is True
    assert path.is_symlink() and real.read_bytes() == b""


def test_no_other_file_appears(path):
    path.write_bytes(b"# A\n")
    install(path)
    install(path, "lean")
    clean_agents_md(path)
    assert [item.name for item in path.parent.iterdir()] == ["AGENTS.md"]


def test_a_failed_write_keeps_the_file(path, monkeypatch):
    path.write_bytes(b"# A\n")

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_files.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        install(path)
    assert path.read_bytes() == b"# A\n"


def test_random_files_lose_nothing(path):
    """All lines of the user stay, in their order, whatever is around the section."""
    pick = random.Random(5)
    pieces = ["- mine\n", "\n", "# Head\n", "## Sub\n", "text \u6771\r\n", "\r\n", "  \n", "x\n"]
    for _ in range(400):
        parts = [
            "".join(pick.choices(pieces, k=pick.randint(0, 6))) for _ in range(pick.randint(1, 3))
        ]
        parts[-1] += pick.choice(["", "end"])
        path.write_bytes(pick.choice(SHIPPED).join(parts).encode())
        install(path)
        assert _lines(path.read_bytes().decode(), without=NOW) == _lines("".join(parts))
        clean_agents_md(path)
        left = path.read_bytes().decode() if path.exists() else ""
        assert _lines(left) == _lines("".join(parts))


def _lines(text, without=None):
    """The lines that say something, with the spaces at their ends."""
    text = text.replace("\r\n", "\n")
    if without:
        assert text.count(without.rstrip("\n")) == 1
        text = text.replace(without.rstrip("\n"), "")
    return [line for line in text.split("\n") if line.strip()]
