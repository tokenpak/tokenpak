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
from collections.abc import Sequence
from dataclasses import dataclass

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
    out: list[str] = []
    cursor = 0
    for found in owned:
        out.extend(lines[cursor : found.start])
        cursor = found.end + 1
        if cursor >= len(lines) and out and not _strip_eol(out[-1]):
            out.pop()
    out.extend(lines[cursor:])
    return bom + "".join(out), len(owned)


__all__ = [
    "DEFAULT_MARKER_NAME",
    "ManagedBlock",
    "SectionScan",
    "body_digest",
    "is_blank",
    "managed_section_state",
    "merge_managed_section",
    "newline_of",
    "remove_managed_sections",
    "scan_managed_sections",
    "split_bom",
]
