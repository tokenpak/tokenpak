# SPDX-License-Identifier: Apache-2.0
"""Generate, install, and clean the TokenPak block in ``GEMINI.md``.

Both Google Antigravity and Google Gemini CLI load global rules from
``~/.gemini/GEMINI.md`` and merge them with project-level ``GEMINI.md`` files.

TokenPak owns only a bounded block that it can prove it wrote::

    <!-- tokenpak-companion:begin sha256=<digest of the block body> -->
    # TokenPak Companion
    ...
    <!-- tokenpak-companion:end -->

Each marker is a whole line at the start of the line, outside fenced code and
HTML comment blocks, and the begin marker records the SHA-256 of the lines
between the markers. A block whose body no longer matches its digest was
edited by the user and is left alone, as are unmatched markers, fenced
examples and any ``# TokenPak Companion`` heading without markers. Everything
outside TokenPak's own blocks, including the file's line endings, is kept
byte for byte.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .. import _style
from ._atomic_io import OwnershipRecord, atomic_write_text, locked
from .clients import resolve_paths

__all__ = [
    "SECTION_MARKER",
    "clean_gemini_md",
    "generate_gemini_md",
    "install_gemini_md",
    "merge_gemini_md",
]

SECTION_MARKER = "# TokenPak Companion"

_GEMINI_MD_CONTENT = """\
# TokenPak Companion

TokenPak companion tools are available via MCP (`tokenpak-companion`). Cost
accounting and budget enforcement run automatically via lifecycle hooks. Every
MCP tool call adds a full model round-trip that re-sends the conversation so
far — never spend one on routine bookkeeping.

- Do NOT call `estimate_tokens`, `check_budget`, or `session_info` as routine
  bookkeeping during a task; hooks track spend out-of-band. Reserve
  `estimate_tokens` for a genuine go/no-go decision on very large content.
- `journal_write`: write one concise semantic record only when a durable
  decision, changed constraint, verified milestone, material blocker, or
  handoff needs to survive this session.
- Start from the conversation and current source. Retrieve only a fact the
  task needs but current context lacks — use native memory when suitable, an
  identified Handoff Pak via `load_pak` for cross-session state, or
  `journal_read` for targeted follow-up. Persist each fact once.
- `prune_context`: use only for verbose output you must retain without keeping
  it in full.
- Prefer targeted file reads over whole-file reads.
- If a prompt is blocked by the TokenPak budget guard, surface the block and do
  not work around it.
- Verify before claiming completion: run the relevant tests or build checks.
"""


BEGIN_PREFIX = "<!-- tokenpak-companion:begin sha256="
BEGIN_SUFFIX = " -->"
END_MARKER = "<!-- tokenpak-companion:end -->"


def generate_gemini_md(style: str | None = None) -> str:
    """Return the managed TokenPak section for ``GEMINI.md``."""
    return _GEMINI_MD_CONTENT + _style.directive(style)


def _body_digest(body_lines: list[str]) -> str:
    """SHA-256 of the block body, independent of the file's line endings."""
    return hashlib.sha256("\n".join(body_lines).encode("utf-8", "surrogatepass")).hexdigest()


def _render_block(section: str, newline: str) -> list[str]:
    """Return the managed block for *section* as lines ending in *newline*."""
    body = section.rstrip("\n").split("\n")
    lines = [f"{BEGIN_PREFIX}{_body_digest(body)}{BEGIN_SUFFIX}", *body, END_MARKER]
    return [line + newline for line in lines]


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


@dataclass(frozen=True)
class _Block:
    start: int  # index of the begin marker line
    end: int  # index of the end marker line
    owned: bool  # body matches the digest in the begin marker


@dataclass(frozen=True)
class _Scan:
    blocks: tuple[_Block, ...]
    stray_markers: int  # begin markers without an end, or end markers without a begin
    open_at_end: bool  # the text ends inside a code fence or an HTML comment


def _scan(lines: list[str]) -> _Scan:
    """Find TokenPak marker pairs outside fenced code and HTML comment blocks."""
    blocks: list[_Block] = []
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
        if line.startswith(BEGIN_PREFIX) and line.endswith(BEGIN_SUFFIX):
            if open_begin is not None:
                stray += 1
            open_begin = index
            open_digest = line[len(BEGIN_PREFIX) : len(line) - len(BEGIN_SUFFIX)]
            continue
        if line == END_MARKER:
            if open_begin is None:
                stray += 1
                continue
            body = [_strip_eol(x) for x in lines[open_begin + 1 : index]]
            blocks.append(_Block(open_begin, index, open_digest == _body_digest(body)))
            open_begin = None
            continue
        if open_begin is not None:
            continue  # body lines of a candidate block are not Markdown structure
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
    return _Scan(tuple(blocks), stray, open_at_end)


def _newline_of(text: str) -> str:
    first = text.find("\n")
    if first > 0 and text[first - 1] == "\r":
        return "\r\n"
    return "\n"


def _is_blank(text: str) -> bool:
    return not text.lstrip("\ufeff").strip()


def _split_bom(text: str) -> tuple[str, str]:
    """Split a leading UTF-8 BOM off *text*, so it is kept but never part of a line."""
    if text.startswith("\ufeff"):
        return "\ufeff", text[1:]
    return "", text


_OPEN_AT_END = (
    "ends inside an unclosed code fence or HTML comment, so a TokenPak block added "
    "there would not be read as rules (not added)"
)


def gemini_md_state(text: str) -> tuple[str, str]:
    """Classify *text*: ``owned``, ``user-edited``, ``ambiguous`` or ``absent``."""
    scan = _scan(_split_bom(text)[1].splitlines(keepends=True))
    owned = [b for b in scan.blocks if b.owned]
    edited = [b for b in scan.blocks if not b.owned]
    if owned and not edited and not scan.stray_markers:
        return "owned", f"{len(owned)} TokenPak block(s)"
    if edited:
        return "user-edited", "TokenPak block edited by the user (left unmanaged)"
    if scan.stray_markers:
        return "ambiguous", "unmatched TokenPak block marker (left unmanaged)"
    if scan.open_at_end:
        return "ambiguous", _OPEN_AT_END
    return "absent", "no TokenPak block"


def merge_gemini_md(existing: str, tokenpak_section: str) -> str:
    """Return *existing* with TokenPak's own block(s) set to *tokenpak_section*.

    Appends one managed block when the text has no TokenPak marker at all.
    Returns *existing* unchanged when it holds a user-edited block or an
    unmatched marker, so user text is never rewritten.
    """
    bom, existing = _split_bom(existing)
    return bom + _merge(existing, tokenpak_section)


def _merge(existing: str, tokenpak_section: str) -> str:
    lines = existing.splitlines(keepends=True)
    scan = _scan(lines)
    newline = _newline_of(existing)
    block = _render_block(tokenpak_section, newline)
    if any(not b.owned for b in scan.blocks) or scan.stray_markers:
        return existing
    if not scan.blocks:
        if scan.open_at_end:
            # Appended text would be code or comment, never rules, and the
            # next scan would not find it either, so each launch would add one.
            return existing
        if not existing:
            return "".join(block)
        prefix = existing if existing.endswith(("\n", "\r")) else existing + newline
        return prefix + newline + "".join(block)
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
    return "".join(out)


def remove_gemini_md_blocks(existing: str) -> tuple[str, int]:
    """Return *existing* without TokenPak's own blocks, and how many were removed.

    A removed block that ends the file also takes the one blank separator line
    that :func:`merge_gemini_md` put before it.
    """
    bom, existing = _split_bom(existing)
    remaining, removed = _remove(existing)
    return bom + remaining, removed


def _remove(existing: str) -> tuple[str, int]:
    lines = existing.splitlines(keepends=True)
    owned = [b for b in _scan(lines).blocks if b.owned]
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
    return "".join(out), len(owned)


def _read_text(target: Path) -> str:
    """Read *target* as UTF-8 without newline translation (keeps CRLF)."""
    try:
        return target.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{target} is not valid UTF-8; left unchanged: {exc}") from exc


def install_gemini_md(
    path: Path | None = None,
    *,
    style: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Install or update the TokenPak block in ``GEMINI.md`` atomically.

    Leaves the file unchanged when it holds a user-edited TokenPak block or an
    unmatched marker (see :func:`gemini_md_state`).
    """
    target = path or resolve_paths(environ).gemini_md
    section = generate_gemini_md(style=style).rstrip() + "\n"
    with locked(target) as real:
        exists = real.exists()
        existing = _read_text(real) if exists else ""
        record = OwnershipRecord(real)
        record.trust_created(exists, existing)
        merged = merge_gemini_md(existing, section)
        if merged == existing and exists:
            return target
        if gemini_md_state(existing)[0] == "absent":
            # Appending: note what uninstall must undo to give the text back.
            body = _split_bom(existing)[1]
            if not exists:
                record.created.add("file")
            elif body and not body.endswith(("\n", "\r")):
                record.created.add("eol")
        record.wrote(merged)
        record.save()
        atomic_write_text(real, merged)
    return target


def clean_gemini_md(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove only TokenPak's own blocks from ``GEMINI.md``."""
    target = path or resolve_paths(environ).gemini_md
    if not target.exists():
        return False, f"{target} absent"

    with locked(target) as real:
        if not real.exists():
            return False, f"{target} absent"
        existing = _read_text(real)
        record = OwnershipRecord(real)
        record.trust_created(True, existing)
        remaining, removed = remove_gemini_md_blocks(existing)
        if not removed:
            state, detail = gemini_md_state(existing)
            return False, detail if state != "absent" else "no TokenPak block to remove"
        if "eol" in record.created and remaining.endswith(("\n", "\r")):
            # The file is as TokenPak left it, so the block ends it and the
            # line before it had no line ending until TokenPak added one.
            remaining = remaining[:-2] if remaining.endswith("\r\n") else remaining[:-1]
        created_file = "file" in record.created
        record.created.clear()
        record.wrote(None)
        if created_file and _is_blank(remaining):
            if target.is_symlink():
                atomic_write_text(real, "")
                detail = f"cleared {target} (symlink preserved)"
            else:
                real.unlink()
                detail = f"deleted {target} (TokenPak created it; only its block was inside)"
        else:
            atomic_write_text(real, remaining)
            detail = f"removed TokenPak block from {target}"
        record.save()
    return True, detail
