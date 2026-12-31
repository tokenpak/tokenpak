# SPDX-License-Identifier: Apache-2.0
"""CommonMark-aware, SHA-256-guarded managed Markdown section helpers.

A managed block is delimited by whole-line HTML comment markers outside fenced
code blocks and HTML comments::

    <!-- <marker_name>:begin sha256=<64-hex digest of body> -->
    ...
    <!-- <marker_name>:end -->

A block is considered TokenPak-owned only when the SHA-256 digest of its body
lines matches the begin marker exactly. User-edited blocks, unmatched markers,
fenced examples, and surrounding text/BOM/line-endings are preserved untouched.
"""

from __future__ import annotations

import hashlib
import re
import textwrap
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path

DEFAULT_MARKER_NAME = "tokenpak-companion"
_MARKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_OPEN_AT_END_DETAIL = (
    "ends inside an unclosed code fence or HTML comment, so a TokenPak block added "
    "there would not be read as rules (not added)"
)


def _markers_for(marker_name: str) -> tuple[str, str, str]:
    if not _MARKER_NAME_RE.fullmatch(marker_name):
        raise ValueError(f"Invalid managed section marker name: {marker_name!r}")
    return (
        f"<!-- {marker_name}:begin sha256=",
        " -->",
        f"<!-- {marker_name}:end -->",
    )


def body_digest(body_lines: Sequence[str]) -> str:
    """SHA-256 of *body_lines*, independent of the host file's line endings."""
    return hashlib.sha256("\n".join(body_lines).encode("utf-8", "surrogatepass")).hexdigest()


def split_bom(text: str) -> tuple[str, str]:
    """Split a leading UTF-8 BOM off *text* so it is preserved but never parsed as a line."""
    if text.startswith("\ufeff"):
        return "\ufeff", text[1:]
    return "", text


def newline_of(text: str) -> str:
    """Detect CRLF vs LF from the first newline in *text* (defaulting to LF)."""
    first = text.find("\n")
    if first > 0 and text[first - 1] == "\r":
        return "\r\n"
    return "\n"


def lines_of(text: str) -> list[str]:
    """The lines of *text* with their line ends, also a last line without one.

    Only a line feed ends a line, as in TOML. ``str.splitlines`` also cuts a value in two.
    """
    return re.findall(r"[^\n]*\n|[^\n]+", text)


# A part of a TOML text in which a line break does not end the line, and what opens or closes one.
_TOML_PART = re.compile(
    r'"""[^"\\]*(?:(?:\\.|"{1,2}(?!"))[^"\\]*)*"{3,5}'
    r"|'''[^']*(?:'{1,2}(?!')[^']*)*'{3,5}"
    r'|"[^"\\\n]*(?:\\[^\n][^"\\\n]*)*"'
    r"|'[^'\n]*'|#[^\n]*|[][{}\n]",
    re.DOTALL,
)


def toml_lines_of(text: str) -> list[str]:
    """The lines of a readable TOML text. A value of many lines is one line, with its key.

    What looks like a setting, a table or a marker in the middle of a value is text of the user.
    So each part of TokenPak that changes or finds only some lines of a ``config.toml`` must
    use this function or one of the next two.
    """
    lines: list[str] = []
    start = depth = 0
    for part in _TOML_PART.finditer(text):
        if part[0] in ("[", "{"):
            depth += 1
        elif part[0] in ("]", "}"):
            depth -= 1
        elif part[0] == "\n" and depth <= 0:
            lines.append(text[start : part.end()])
            start, depth = part.end(), 0
    return [*lines, text[start:]] if start < len(text) else lines


def edit_top_level(
    text: str, keys: Iterable[str], change: Callable[[str, str], str]
) -> tuple[str, str, set[str]]:
    """The settings of a TOML text before its first table, all text after them, and the keys found.

    *change* gets each of *keys* that is there, with its whole line, and returns the new line.
    """
    names = "|".join(rf"{key}|\"{key}\"|'{key}'" for key in map(re.escape, keys))
    setting = re.compile(rf"\s*({names})\s*=")
    lines = toml_lines_of(text)
    found: set[str] = set()
    end = next((i for i, line in enumerate(lines) if re.match(r"\s*\[", line)), len(lines))
    for index, line in enumerate(lines[:end]):
        if match := setting.match(line):
            found.add(match[1].strip("\"'"))
            lines[index] = change(match[1].strip("\"'"), line)
    return "".join(lines[:end]), "".join(lines[end:]), found


def end_of_setting(line: str) -> str:
    """What is behind the value in a line of :func:`toml_lines_of`: blanks, comment, line end."""
    end, depth = len(line), 0
    for part in _TOML_PART.finditer(line):
        depth += (part[0] in ("[", "{")) - (part[0] in ("]", "}"))
        if depth == 0 and part[0][0] in "#\n":
            end = part.start()
            break
    return line[len(line[:end].rstrip()) :]


def without_setting(_key: str, line: str) -> str:
    """For :func:`edit_top_level`: remove the setting, but not the comment of the user behind it."""
    rest = end_of_setting(line).lstrip(" \t")
    return rest if rest.startswith("#") else ""


def hide_toml_values(text: str) -> str:
    """A TOML text with a dot for each character in the later lines of a value of many lines.

    A pattern for a line finds only real lines in it, at the same place as in *text*. If nobody
    can read the text, nobody knows where its values end, and it stays as it is.
    """
    try:
        tomllib.loads(text.removeprefix("\ufeff"))
    except (ValueError, RecursionError):
        return text
    hidden = []
    for line in toml_lines_of(text):
        first = line.find("\n") + 1 or len(line)
        hidden.append(line[:first] + re.sub(r"[^\r\n]", ".", line[first:]))
    return "".join(hidden)


def cut_parts(text: str, parts: Sequence[tuple[int, int]]) -> str:
    """*text* without *parts*, which TokenPak wrote. Each is a start and an end, in order.

    All other characters stay. The text before and after a part never comes on the same line:
    if the part had the line break between them, it stays.
    """
    rest, end, line_break = "", len(text), ""
    for start, stop in [*reversed(parts), (0, 0)]:
        kept = text[stop:end]
        if kept and rest and not kept.endswith("\n") and not first_break(rest):
            kept += line_break or newline_of(text)
        rest, end = kept + rest, start
        line_break = first_break(text[start:stop]) or ("" if kept else line_break)
    return rest


def first_break(text: str) -> str:
    """The line break at the start of *text*, if there is one."""
    return next((mark for mark in ("\r\n", "\n") if text.startswith(mark)), "")


# The text that ``tokenpak integrate codex --default on`` puts between the markers.
CODEX_GUIDANCE = (
    "## TokenPak Companion\n"
    "Use TokenPak companion MCP tools (`journal_read`, `journal_write`, `load_capsule`, "
    "`load_pak`, `vault_search`, `resolve_ctx`) when durable project context is needed.\n"
)


#: Between two sentences, two paragraphs or two items of a list.
_SENTENCE_BREAK = re.compile(r"[.!?:]\W*\s|\n[ \t]*(?:\n|[-*#])")


def guidance_left(text: str, *sections: str) -> str:
    """What is still in *text* of the *sections* that TokenPak writes, or an empty text.

    Somebody can have moved a sentence out of the section, and the client still follows it.
    Eight equal words in a row count, or five that are a whole sentence or have our name:
    fewer can be there by chance.
    """

    there = " ".join(["", *re.findall(r"\w+", text), ""])

    def is_there(words: list[re.Match[str]]) -> bool:
        return " ".join(["", *(word[0] for word in words), ""]) in there

    for section in sections:
        words = list(re.finditer(r"\w+", section))
        begins = [
            index
            for index, word in enumerate(words)
            if not index or _SENTENCE_BREAK.search(section, words[index - 1].end(), word.start())
        ]
        sizes = {start: end - start for start, end in zip(begins, [*begins[1:], len(words)])}
        for start in range(len(words) - 4):
            end = start + 5
            named = any(word[0].casefold() == "tokenpak" for word in words[start:end])
            if not named:
                size = sizes.get(start, 8)
                end = start + (size if 5 <= size < 8 else 8)
            if end <= len(words) and is_there(words[start:end]):
                while end < len(words) and is_there(words[start : end + 1]):
                    end += 1
                return textwrap.shorten(
                    section[words[start].start() : words[end - 1].end()], 100, placeholder=" ..."
                )
    return ""


def outside_sections(
    text: str, marked: Iterable[str], others: Iterable[str] = (), headings: Iterable[str] = ()
) -> str:
    """*text* without our sections that still stand in it, also if the user changed them.

    A section is between its marks. If a mark is not there, the section starts at the other one
    or at its heading, the first line of one of our texts. It ends after its last line, or
    before a heading that is not ours. *headings* are more headings of ours. The texts in
    *marked* always have marks, so if *text* has no single mark, their heading starts nothing.
    """
    lines = split_bom(text)[1].splitlines(keepends=True)
    scan = scan_managed_sections(lines)
    begin, _, end = _markers_for(DEFAULT_MARKER_NAME)
    texts = [*(marked if scan.stray_markers else ()), *others]
    sections = [[line.strip() for line in ours.strip().split("\n")] for ours in texts]
    first, last = ({section[index] for section in sections} for index in (0, -1))
    known = {*headings, *(line for section in sections for line in section if line[:1] == "#")}
    outside: list[str] = []
    inside = ended = False
    for index, raw in enumerate(lines):
        line = raw.strip()
        if any(block.start <= index <= block.end for block in scan.blocks) or line == end:
            inside = False
            continue
        if line.startswith(begin):
            inside = True
        elif re.match(r" {0,3}#{1,6}\s", raw):
            inside = line in first or (inside and line in known)
        elif ended and line:
            inside = False
        ended = line in last or (ended and not line)
        if not inside:
            outside.append(raw)
    return "".join(outside)


def sentence_note(path: Path, text: str, *sections: str) -> str:
    """A second line for the report of an uninstall if :func:`guidance_left` finds something."""
    left = guidance_left(text, *sections)
    return (
        f'\nleft in {path}, because the marks of TokenPak are not around it: "{left}". '
        "Delete it if you do not need it"
        if left
        else ""
    )


def is_blank(text: str) -> bool:
    """Return ``True`` when *text* contains only optional BOM and whitespace."""
    return not text.lstrip("\ufeff").strip()


def _strip_eol(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


def _fence_open(line: str) -> tuple[str, int] | None:
    """Return ``(char, length)`` when *line* opens a CommonMark code fence."""
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3 or stripped[:1] not in ("`", "~"):
        return None
    char = stripped[0]
    length = len(stripped) - len(stripped.lstrip(char))
    if length < 3:
        return None
    if char == "`" and "`" in stripped[length:]:
        return None
    return char, length


def _fence_closes(line: str, fence: tuple[str, int]) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    char, length = fence
    run = len(stripped) - len(stripped.lstrip(char))
    return run >= length and not stripped[run:].strip()


def _render_block(section: str, newline: str, marker_name: str) -> list[str]:
    begin_prefix, begin_suffix, end_marker = _markers_for(marker_name)
    body = section.rstrip("\n").split("\n")
    lines = [f"{begin_prefix}{body_digest(body)}{begin_suffix}", *body, end_marker]
    return [line + newline for line in lines]


@dataclass(frozen=True)
class ManagedBlock:
    """One located managed block within a line sequence."""

    start: int
    end: int
    owned: bool


@dataclass(frozen=True)
class SectionScan:
    """Scan result for managed blocks in a Markdown document."""

    blocks: tuple[ManagedBlock, ...]
    stray_markers: int
    open_at_end: bool


def scan_managed_sections(
    lines: Sequence[str],
    *,
    marker_name: str = DEFAULT_MARKER_NAME,
) -> SectionScan:
    """Locate managed marker pairs outside fenced code and HTML comment blocks."""
    begin_prefix, begin_suffix, end_marker = _markers_for(marker_name)
    blocks: list[ManagedBlock] = []
    stray = 0
    fence: tuple[str, int] | None = None
    in_comment = False
    open_begin: int | None = None
    open_digest = ""

    for index, raw in enumerate(lines):
        line = _strip_eol(raw)
        if fence is not None:
            if _fence_closes(line, fence):
                fence = None
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if line.startswith(begin_prefix) and line.endswith(begin_suffix):
            if open_begin is not None:
                stray += 1
            open_begin = index
            open_digest = line[len(begin_prefix) : len(line) - len(begin_suffix)]
            continue
        if line == end_marker:
            if open_begin is None:
                stray += 1
                continue
            body = [_strip_eol(x) for x in lines[open_begin + 1 : index]]
            blocks.append(ManagedBlock(open_begin, index, open_digest == body_digest(body)))
            open_begin = None
            continue
        if open_begin is not None:
            continue
        opened = _fence_open(line)
        if opened is not None:
            fence = opened
            continue
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) <= 3 and stripped.startswith("<!--"):
            in_comment = "-->" not in stripped[4:]

    if open_begin is not None:
        stray += 1
    open_at_end = open_begin is None and (fence is not None or in_comment)
    return SectionScan(tuple(blocks), stray, open_at_end)


def managed_section_state(
    text: str,
    *,
    marker_name: str = DEFAULT_MARKER_NAME,
) -> tuple[str, str]:
    """Classify *text* as ``owned``, ``user-edited``, ``ambiguous``, or ``absent``."""
    scan = scan_managed_sections(
        split_bom(text)[1].splitlines(keepends=True),
        marker_name=marker_name,
    )
    owned = [b for b in scan.blocks if b.owned]
    edited = [b for b in scan.blocks if not b.owned]
    if owned and not edited and not scan.stray_markers:
        return "owned", f"{len(owned)} TokenPak block(s)"
    if edited:
        return "user-edited", "TokenPak block edited by the user (left unmanaged)"
    if scan.stray_markers:
        return "ambiguous", "unmatched TokenPak block marker (left unmanaged)"
    if scan.open_at_end:
        return "ambiguous", _OPEN_AT_END_DETAIL
    return "absent", "no TokenPak block"


def merge_managed_section(
    existing: str,
    section: str,
    *,
    marker_name: str = DEFAULT_MARKER_NAME,
) -> str:
    """Return *existing* with TokenPak's owned block(s) set to *section*.

    Appends one managed block when absent. Returns *existing* unchanged when a
    user-edited block, unmatched marker, or unclosed trailing fence/comment is
    present.
    """
    bom, body = split_bom(existing)
    lines = body.splitlines(keepends=True)
    scan = scan_managed_sections(lines, marker_name=marker_name)
    newline = newline_of(body)
    block = _render_block(section, newline, marker_name)

    if any(not b.owned for b in scan.blocks) or scan.stray_markers:
        return existing
    if not scan.blocks:
        if scan.open_at_end:
            return existing
        if not body:
            return bom + "".join(block)
        prefix = body if body.endswith(("\n", "\r")) else body + newline
        return bom + prefix + newline + "".join(block)

    out: list[str] = []
    cursor = 0
    for found in scan.blocks:
        out.extend(lines[cursor : found.start])
        rendered = list(block)
        if not lines[found.end].endswith(("\n", "\r")):
            rendered[-1] = _strip_eol(rendered[-1])
        out.extend(rendered)
        cursor = found.end + 1
    out.extend(lines[cursor:])
    return bom + "".join(out)


def remove_managed_sections(
    existing: str,
    *,
    marker_name: str = DEFAULT_MARKER_NAME,
) -> tuple[str, int]:
    """Remove only TokenPak-owned blocks from *existing* and return ``(text, removed_count)``."""
    bom, body = split_bom(existing)
    lines = body.splitlines(keepends=True)
    owned = [b for b in scan_managed_sections(lines, marker_name=marker_name).blocks if b.owned]
    if not owned:
        return existing, 0
    starts = [0, *accumulate(map(len, lines))]
    parts = [(starts[found.start], starts[found.end + 1]) for found in owned]
    last = len(lines) - 1
    for found in reversed(owned):
        if found.end == last:
            last = found.start - 1
    if 0 <= last < len(lines) - 1 and not _strip_eol(lines[last]):
        # The blank line that the merge put before a block at the end.
        parts = sorted([*parts, (starts[last], starts[last + 1])])
    return bom + cut_parts(body, parts), len(owned)


# Internal Markdown section plumbing; excluded from the frozen public API snapshot.
__all__: list[str] = []
