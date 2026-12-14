# SPDX-License-Identifier: Apache-2.0
"""Generate, install, and clean the TokenPak section in ``GEMINI.md``.

Both Google Antigravity and Google Gemini CLI load global rules from
``~/.gemini/GEMINI.md`` and merge them with project-level ``GEMINI.md`` files.
Only the ``# TokenPak Companion`` section is owned by TokenPak; all surrounding
user rules (including HTML comments and other top-level headings) are preserved.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .. import _style
from ._atomic_io import atomic_write_text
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


def generate_gemini_md(style: str | None = None) -> str:
    """Return the managed TokenPak section for ``GEMINI.md``."""
    return _GEMINI_MD_CONTENT + _style.directive(style)


def merge_gemini_md(existing: str, tokenpak_section: str) -> str:
    """Replace the ``# TokenPak Companion`` section while preserving user rules."""
    if SECTION_MARKER not in existing:
        separator = "\n\n" if existing.rstrip() else ""
        return existing.rstrip() + separator + tokenpak_section.rstrip() + "\n"

    lines = existing.splitlines()
    before: list[str] = []
    after: list[str] = []
    in_section = False
    past_section = False

    for line in lines:
        if line.strip() == SECTION_MARKER:
            in_section = True
            continue
        if in_section and not past_section:
            if line.startswith("# ") and line.strip() != SECTION_MARKER:
                past_section = True
                in_section = False
                after.append(line)
            continue
        if past_section:
            after.append(line)
        else:
            before.append(line)

    before_text = "\n".join(before).rstrip()
    after_text = "\n".join(after).rstrip()
    parts = [before_text, tokenpak_section.rstrip()]
    if after_text:
        parts.append(after_text)
    return "\n\n".join(p for p in parts if p) + "\n"


def install_gemini_md(
    path: Path | None = None,
    *,
    style: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Install or update the TokenPak section in ``GEMINI.md`` atomically."""
    target = path or resolve_paths(environ).gemini_md
    section = generate_gemini_md(style=style).rstrip() + "\n"
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    merged = merge_gemini_md(existing, section)
    atomic_write_text(target, merged)
    return target


def clean_gemini_md(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove only the ``# TokenPak Companion`` section from ``GEMINI.md``."""
    target = path or resolve_paths(environ).gemini_md
    if not target.exists():
        return False, f"{target} absent"

    existing = target.read_text(encoding="utf-8")
    if SECTION_MARKER not in existing:
        return False, "no TokenPak section to remove"

    lines = existing.splitlines()
    kept: list[str] = []
    in_section = False
    for line in lines:
        if line.strip() == SECTION_MARKER:
            in_section = True
            continue
        if in_section:
            if line.startswith("# ") and line.strip() != SECTION_MARKER:
                in_section = False
                kept.append(line)
            continue
        kept.append(line)

    remaining = "\n".join(kept).strip()
    if not remaining:
        if target.is_symlink():
            atomic_write_text(target, "")
            return True, f"cleared {target} (symlink preserved)"
        target.unlink()
        return True, f"deleted {target} (only TokenPak section inside)"

    atomic_write_text(target, remaining + "\n")
    return True, f"removed TokenPak section from {target}"
