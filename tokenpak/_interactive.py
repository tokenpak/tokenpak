# SPDX-License-Identifier: Apache-2.0
"""Shared opt-out and TTY checks for CLI prompts."""

import os
import sys

# main() sets this after stripping --no-tui from argv.
_NO_TUI_FLAG = False


def _no_tui() -> bool:
    return _NO_TUI_FLAG


def _interactive_menu_allowed() -> bool:
    """Allow prompting on two TTY streams when no opt-out is active."""
    if _no_tui():
        return False
    if os.environ.get("TOKENPAK_NONINTERACTIVE"):
        return False
    if os.environ.get("CI"):
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    return bool(sys.stdin.isatty() and sys.stdout.isatty())
