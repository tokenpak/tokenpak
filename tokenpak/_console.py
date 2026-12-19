# SPDX-License-Identifier: Apache-2.0
"""Readable text on a standard output that cannot hold every character.

On Windows, a pipe, a file or ``NUL`` gets the code page of the system, for
example cp1252. It has no box-drawing characters, check marks or arrows, and
Python ends the program when it has to print one.
"""

from __future__ import annotations

import codecs
import io
import sys
import unicodedata
from contextlib import contextmanager, suppress
from typing import Any, Iterator

_READABLE = "tokenpak_console"


def unicode_safe(stream: Any = None) -> bool:
    """Return True when *stream* can encode UTF-8 box-drawing characters."""
    out = stream if stream is not None else sys.stdout
    enc = (getattr(out, "encoding", None) or "").lower().replace("_", "-")
    return "utf" in enc


_PLAIN_GLYPHS = str.maketrans(
    {
        "─": "-",
        "│": "|",
        "┌": "+",
        "┐": "+",
        "└": "+",
        "┘": "+",
        "├": "+",
        "┤": "+",
        "═": "=",
        "║": "|",
        "╔": "+",
        "╗": "+",
        "╚": "+",
        "╝": "+",
        "╠": "+",
        "╣": "+",
        "█": "#",
        "░": ".",
        "≥": ">=",
        "≤": "<=",
        "≈": "~",
        "←": "<-",
        "↑": "^",
        "↓": "v",
        "○": "o",
        "●": "*",
        "▲": "^",
        "▼": "v",
        "▶": ">",
        "→": "->",
        "↔": "<->",
        "⇒": "=>",
        "−": "-",
        "⚡": "*",
        "ℹ": "i",
        "✖": "x",
        "💰": "$",
        "✓": "OK",
        "✔": "OK",
        "✗": "x",
        "⚠": "!",
        "✅": "OK",
        "❌": "x",
        "⛔": "x",
        "⬜": "-",
        "🔁": "-",
        "✂": "-",
        "\ufe0f": "",
        "•": "*",
        "·": "-",
        "—": "-",
        "…": "...",
    }
)


def _plain_text_error(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeEncodeError):
        raise error
    text, start, end = error.object, error.start, error.end
    plain = text[start:end].translate(_PLAIN_GLYPHS)
    # A symbol in front of a word is a decoration of ours. Another one can be
    # part of a name, such as a path, and stays recognizable.
    if (
        len(plain) == 1
        and unicodedata.category(plain) == "So"
        and text[start - 1 : start].strip() == ""
        and text[end : end + 1].isspace()
    ):
        plain = "*"
    return plain.encode("ascii", "backslashreplace").decode("ascii"), end


codecs.register_error(_READABLE, _plain_text_error)


def console_text(text: str) -> str:
    """Keep readable Unicode intact, substituting glyphs only when needed."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, _READABLE).decode(encoding)


def keep_readable() -> None:
    """Print a plain glyph where standard output cannot hold a character.

    Only a stream with Python's own setting changes: ``strict``, or
    ``surrogateescape`` on Windows.
    """
    out = sys.stdout
    if not isinstance(out, io.TextIOWrapper) or unicode_safe(out):
        return
    if out.errors in ("strict", "surrogateescape"):
        out.reconfigure(errors=_READABLE)


@contextmanager
def console_output(*, machine: bool) -> Iterator[None]:
    """Keep human-readable CLI output usable on legacy pipes and consoles.

    Only for the lifetime of the command. Never re-encode structured data,
    redirected buffers or raw bytes.
    """
    out = sys.stdout
    if not isinstance(out, io.TextIOWrapper):
        yield
        return
    before = out.errors or "strict"
    if not machine:
        keep_readable()
    elif before == _READABLE:
        out.reconfigure(errors="strict")
    try:
        yield
    finally:
        if not out.closed and out.errors != before:
            # This also writes what is left. The reader can be gone, and Python
            # reports this itself at the end of the program.
            with suppress(OSError):
                out.reconfigure(errors=before)
