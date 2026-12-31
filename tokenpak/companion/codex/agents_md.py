# SPDX-License-Identifier: Apache-2.0
"""Generate and install AGENTS.md for durable TokenPak behavior in Codex.

AGENTS.md is Codex's mechanism for persistent behavioral guidance.  It's
loaded before each session and merged from global ($CODEX_HOME/AGENTS.md) to
project (<repo>/AGENTS.md) scope.

The companion installs a global AGENTS.md with rules for:
- When to load capsules
- How to use the journal
- Budget-aware behavior
- Context bloat avoidance
"""

from __future__ import annotations

import hashlib as _hashlib
import os
from pathlib import Path

from tokenpak.core.managed_sections import CODEX_GUIDANCE, outside_sections, sentence_note

from .. import _style
from . import _files

_HEADING = "# TokenPak Companion"
_STYLE_HEADING = "## Output style"
_STYLE_START = "Write dense technical markdown.  Maximize information per token."

# Up to 1.36.1, Windows wrote the dash of the text in its code page: Western and others,
# simplified Chinese, traditional Chinese. The other code pages have no such dash.
_OLD_DASHES = ("\udc97", "\udca1\udcaa", "\udca1X")

# Each text that a version of TokenPak wrote: the number of its lines and their SHA-256.
# Only these lines can be replaced or removed, because everything else is the user's.
# When the text or the output style changes, add the new text and keep the old ones.
_SHIPPED = (
    (74, "6d822aff9653affc09b9a40b74072377748f7d2ba9168bc6fcc65d8d003bbf71"),
    (74, "949e6f15748d6e47184bf772c3f0ef0cc1a6a70b395e49a715a06d743ef437d9"),
    (55, "2072fa462753ad9684be9a9d033536fa23cc44fd14f3f984260f7bfc27f261f5"),
    (55, "c94ec5d96312572f3457ee5396bad98234b85927d1ce1c0d53f14e233a9a55ce"),
    (45, "caed0fa79840a76aee6216a9a2ffa3c177dd92b9111704015791f4b452e8f2a2"),
    (42, "ae3d610e7f8dbea0fc98c80a3eb2e97bceae76ae06f5812b11ba0abb0d18a278"),
    (42, "794177fc337889287577c45c8d00b8f8dbae9242ae6df73e9fd9a40e331b821d"),
    (26, "5388263c85854a02624934f4825c9d26e9a4c2ec6a4a16711a00b185fd8ce67a"),
    (23, "bfd4eb839f9eebe2724e4e27b2db2343817b994e60de90cb50208ba8f29d602e"),
    (23, "e35effd4f332fdc7b5e717b9f0f76f3240bd90a182835d9df79d20eb99c19ee8"),
)

# A sentence and the headings of the older texts that are not in the text of this version.
_EARLIER_GUIDANCE = "You have access to TokenPak companion tools via MCP."
_EARLIER_HEADINGS = (
    "## Available MCP tools",
    "## When to use tools",
    "## When NOT to load capsules",
    "## Budget awareness",
    "## Context hygiene",
    "## Verification",
)

_AGENTS_CONTENT = """\
# TokenPak Companion

TokenPak companion tools are available via MCP. Cost accounting is automatic
and out-of-band: a pre-send hook estimates every prompt and blocks over-budget
requests, and a stop hook records closeout accounting. Every MCP tool call
costs a full model round-trip that re-sends the conversation so far — never
spend one on routine accounting.

- Do NOT call `estimate_tokens`, `check_budget`, or `session_info` as
  bookkeeping during a task; the hooks already track cost. Reserve
  `estimate_tokens` for a genuine go/no-go decision on including very large
  content.
- `journal_write`: one concise semantic record when a durable decision,
  changed constraint, verified milestone, material blocker, or handoff needs
  to survive this session. Include the outcome, reason, source, and next step.
  Routine reads, edits, tests, and repeated stop summaries need no entry.
- Start from the conversation and current source. Retrieve only a fact the
  task needs but current context lacks. Use native memory when suitable, an
  identified Handoff Pak via `load_pak` (`load_capsule`) for cross-session
  state, or `journal_read` for targeted follow-up. Persist each fact once.
- `prune_context`: only for verbose output you must keep but do not need in
  full.
- Prefer targeted file reads over whole-file reads.
- If a prompt is blocked for budget, do not work around the block.
- Verify before claiming completion: run the tests or build and confirm the
  change actually works.
"""


def generate_agents_md(style: str | None = None) -> str:
    """Return the AGENTS.md content for TokenPak companion.

    ``style`` selects the response-style block appended to the section; it
    defaults to the ``TOKENPAK_COMPANION_STYLE`` environment value, then to
    ``standard`` (no block) when unset.  The block lands inside the managed
    section, below a ``##`` heading, so it is replaced and removed with the
    rest of the section rather than surviving as an orphan.
    """
    return _AGENTS_CONTENT + _style.directive(style)


def _selected_codex_home(codex_home: Path | None = None) -> Path:
    """Resolve the active Codex home at call time."""
    if codex_home is not None:
        return Path(codex_home).expanduser()
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def install_agents_md(target: str = "global") -> Path:
    """Write AGENTS.md using the active public Codex configuration."""
    return _install_agents_md(target)


def _install_agents_md(target: str = "global", *, codex_home: Path | None = None) -> Path:
    """Write AGENTS.md to the appropriate Codex config directory.

    Args:
        target: "global" for $CODEX_HOME/AGENTS.md, or a repo path for
                <repo>/AGENTS.md.
        codex_home: Internal explicit selected Codex home for a global install.

    Returns:
        Path to the written AGENTS.md file.

    Everything that TokenPak did not write stays as it is, byte for byte: see
    :func:`_merge_agents`. A file that needs no change is not written.
    """
    if target == "global":
        agents_path = _selected_codex_home(codex_home) / "AGENTS.md"
    else:
        agents_path = Path(target) / "AGENTS.md"

    agents_path.parent.mkdir(parents=True, exist_ok=True)
    _files.clear(agents_path)

    new_content = generate_agents_md().rstrip() + "\n"

    if agents_path.exists():
        existing = _read(agents_path)
        merged = _merge_agents(existing, new_content)
        if merged != existing:
            _write(agents_path, merged)
    else:
        _files.write_text(agents_path, new_content)
    return agents_path


def _problem(path: Path) -> str:
    """Why TokenPak's section is not in this file, or an empty text."""
    content = _read(path) if path.exists() else ""
    ours = _has_section(_split(content)[1])
    return "" if ours or _is_text(content) else "it is not a UTF-8 text"


def _is_text(content: str) -> bool:
    """False for UTF-16. Its two marks are no UTF-8, and most of its text has zero bytes."""
    return "\0" not in content and not content.startswith(("\udcff\udcfe", "\udcfe\udcff"))


def _read(path: Path) -> str:
    """The text with its line ends. Bytes that are not UTF-8 stay as they are in `_write`."""
    return _files.read_bytes(path).decode("utf-8", "surrogateescape")


def _write(path: Path, text: str) -> None:
    _files.write_bytes(path, text.encode("utf-8", "surrogateescape"))


def _merge_agents(existing: str, tokenpak_section: str) -> str:
    """*existing* with the section of this version, in the line ends of the file.

    It replaces only lines that a version of TokenPak wrote. If the user changed the
    section, it stays, and the file gets no second one.
    """
    section = tokenpak_section.rstrip("\n").split("\n")
    mark, lines = _split(existing)
    blocks = _blocks(lines)
    if blocks:
        for start, count in blocks[:0:-1]:
            _cut(lines, start, count)
        start, count = blocks[0]
        first, last = (_line_end(lines[index]) for index in (start, start + count - 1))
        lines[start : start + count] = [line + first for line in section[:-1]] + [
            section[-1] + last
        ]
        return mark + "\n".join(lines)
    if _has_section(lines) or not _is_text(existing):
        return existing  # The user changed it, or nobody could read our text in this file.

    end = "\r\n" if "\r\n" in existing else "\n" if "\n" in existing else os.linesep
    text = end.join(section)
    if not "".join(lines).strip():
        return mark + text + end
    # The last line keeps its state: with a line end or without one.
    return existing + (end + text + end if existing.endswith("\n") else end * 2 + text)


def _sentence_note(path: Path, text: str) -> str:
    """What a report says about a text of TokenPak that is outside our sections in *text*."""
    ours = [generate_agents_md(style) for style in (_style.STANDARD, _style.LEAN)]
    # A user can have a heading like one of the older texts too.
    headings = _EARLIER_HEADINGS if _EARLIER_GUIDANCE in text else ()
    outside = outside_sections(text, [CODEX_GUIDANCE], ours, headings)
    return sentence_note(path, outside, CODEX_GUIDANCE, _EARLIER_GUIDANCE, *ours)


def _without_section(existing: str) -> str:
    """*existing* without the lines that TokenPak wrote."""
    mark, lines = _split(existing)
    for start, count in reversed(_blocks(lines)):
        _cut(lines, start, count)
    return mark + "\n".join(lines)


def _split(text: str) -> tuple[str, list[str]]:
    """The byte order mark, and the lines. A line of a Windows file ends with ``\\r``."""
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    return mark, text.removeprefix(mark).split("\n")


def _line_end(line: str) -> str:
    return "\r" if line.endswith("\r") else ""


def _has_section(lines: list[str]) -> bool:
    # A file can have old line ends: only ``\r``. Four spaces before a line make it code.
    parts = (part for line in lines for part in line.split("\r"))
    return any(part.strip() == _HEADING and not part.startswith("    ") for part in parts)


def _blocks(lines: list[str]) -> list[tuple[int, int]]:
    """Where TokenPak's own texts are: the first line of each, and how many it has."""
    found = ((start, _shipped_lines(lines, start)) for start in range(len(lines)))
    return [(start, count) for start, count in found if count]


def _shipped_lines(lines: list[str], start: int) -> int:
    if lines[start].rstrip() != _HEADING:
        return 0
    for count, digest in _SHIPPED:  # The longest first: some texts begin like others.
        part = [line.rstrip() for line in lines[start : start + count]]
        joined = "\n".join(part)
        for dash in _OLD_DASHES:
            joined = joined.replace(dash, "\u2014")
        text = joined.encode("utf-8", "surrogateescape")
        if _hashlib.sha256(text).hexdigest() != digest:
            continue
        if _STYLE_HEADING not in part and _style_follows(lines[start + count :]):
            return 0  # The user changed the part at the output style. This is only the rest.
        return count
    return 0


def _style_follows(lines: list[str]) -> bool:
    """Whether TokenPak's output style comes after its rules, maybe with changes."""
    rest = [line.rstrip() for line in lines if line.strip()]
    end = next((index for index, line in enumerate(rest) if line.startswith("# ")), len(rest))
    return rest[:1] == [_STYLE_HEADING] or _STYLE_START in rest[:end]


def _cut(lines: list[str], start: int, count: int) -> None:
    """Remove a block, and the blank line that separated it from the text before."""
    at_end, end = start + count == len(lines), _line_end(lines[start])
    del lines[start : start + count]
    blank_after = start >= len(lines) or not lines[start].strip()
    if start and blank_after and lines[start - 1] in ("", "\r"):
        del lines[start - 1]
    if at_end and lines:
        lines[-1] = lines[-1].removesuffix(end)  # Our line end, and not a ``\r`` of the user.
