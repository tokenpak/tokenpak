# SPDX-License-Identifier: Apache-2.0
"""Shared opt-out and TTY checks for CLI prompts."""

import os
import sys

# main() sets this before stripping --no-tui from argv.
_NO_TUI_FLAG = False


def _set_no_tui() -> None:
    global _NO_TUI_FLAG
    _NO_TUI_FLAG = True


def _no_tui() -> bool:
    return _NO_TUI_FLAG


def _interactive_menu_allowed() -> bool:
    """Whether bare ``tokenpak`` may launch the interactive menu (spec F1/F2).

    The menu runs ONLY when both streams are a TTY, ``--no-tui`` is absent,
    ``TOKENPAK_NONINTERACTIVE`` is unset, CI is not detected, and ``TERM`` is
    not ``dumb``. Every other case falls through to deterministic, exit-0
    non-interactive output.
    """
    if _no_tui():
        return False
    if os.environ.get("TOKENPAK_NONINTERACTIVE"):
        return False
    if os.environ.get("CI"):
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    return _has_terminal()


def _has_terminal() -> bool:
    """Whether input and output are a terminal. A stream that was closed is none."""
    try:
        return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))
    except ValueError:  # The stream was closed after the start.
        return False
