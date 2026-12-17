"""Read prompt files and pipelines consistently across terminal code pages."""

from __future__ import annotations

import sys
from pathlib import Path


def read_prompt(path: str | Path | None = None) -> str:
    if path:
        return Path(path).read_bytes().decode("utf-8-sig")
    if not sys.stdin.isatty() and hasattr(sys.stdin, "buffer"):
        return sys.stdin.buffer.read().decode("utf-8-sig")
    text = sys.stdin.read()
    text.encode("utf-8")  # validate text streams before hashing or emitting JSON
    return text
