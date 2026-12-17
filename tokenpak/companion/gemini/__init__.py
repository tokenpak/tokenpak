# SPDX-License-Identifier: Apache-2.0
"""Antigravity (`agy`) and Gemini CLI (`gemini`) integration for the TokenPak companion.

Adapts the shared companion infrastructure (stdio MCP server, budget tracker,
journal, Paks, skills, and local proxy routing) for both Google Antigravity and
Google Gemini CLI under the unified ``tokenpak gemini`` launcher.
"""

from __future__ import annotations

__all__ = ["launch"]


def launch(
    args: "list[str] | None" = None,
    *,
    client: "str | None" = None,
) -> int:
    """Launch Antigravity or Gemini CLI with the TokenPak companion active.

    Entry point for ``tokenpak gemini [args]``.
    """
    from .launcher import main as _main

    return _main(args, client=client)
