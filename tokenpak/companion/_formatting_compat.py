# SPDX-License-Identifier: Apache-2.0
"""Legacy-encoding-safe stderr output helper for companion launchers."""

from __future__ import annotations

import sys


def safe_stderr_line(text: str) -> None:
    """Write *text* to stderr without raising ``UnicodeEncodeError`` on cp1252 consoles."""
    stream = sys.stderr
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
        rendered = text
    except (LookupError, UnicodeEncodeError):
        rendered = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    print(rendered, file=stream)
