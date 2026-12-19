#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Native terminal window-title formatter for Antigravity CLI (``agy``).

Invoked by Antigravity CLI via its per-session ``--settings`` overlay::

    python -X utf8 -P -m tokenpak.companion.gemini._title

Antigravity pipes session JSON state to stdin and applies stdout as the
terminal window title:

- Empty/new session: ``📦 TokenPak Gemini``
- Once the session has a title (Antigravity's auto-generated
  ``conversation_title``, a user ``/rename``, or a first-prompt derived title
  recorded by the companion hook): ``📦 <Session Title>``
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tokenpak._python_spawn import python_module_command
from tokenpak.status.binding import valid_session

from .. import _titles
from .. import config as _companion_config

__all__: list[str] = []

MAX_STDIN_BYTES = 1024 * 1024
TITLE_MODULE = "tokenpak.companion.gemini._title"


def title_command() -> str:
    """Build a cross-platform shell command for Antigravity's ``title`` setting."""
    executable, *start = python_module_command(TITLE_MODULE)
    argv = [executable, "-X", "utf8", *start]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def user_has_title(settings_path: Path | None) -> bool:
    """Return True if the user's ``settings.json`` defines an active custom title."""
    if settings_path is None or not settings_path.is_file():
        return False
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    raw_title = data.get("title")
    if isinstance(raw_title, bool):
        # User explicitly toggled built-in title off; respect their preference.
        return not raw_title
    if not isinstance(raw_title, dict):
        return False
    if raw_title.get("enabled") is False:
        return True
    cmd = raw_title.get("command")
    return isinstance(cmd, str) and bool(cmd.strip())


def format_title(
    payload: Mapping[str, Any],
    *,
    journal_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Render ``📦 <Session Title>`` or ``📦 TokenPak Gemini`` from ``agy`` JSON."""
    for key in ("conversation_title", "session_title", "title", "summary"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return _titles.format_prefixed_title(raw, fallback=_titles.DEFAULT_GEMINI_TITLE)

    sid = payload.get("conversation_id") or payload.get("session_id")
    if valid_session(sid):
        jdir = journal_dir
        if jdir is None:
            env = os.environ if environ is None else environ
            raw_jdir = (env.get("TOKENPAK_COMPANION_JOURNAL_DIR") or "").strip()
            jdir = Path(raw_jdir) if raw_jdir else _companion_config.journal_write_dir()
        saved = _titles.read_saved_title(jdir, str(sid))
        if saved:
            return _titles.format_prefixed_title(saved, fallback=_titles.DEFAULT_GEMINI_TITLE)

    return _titles.DEFAULT_GEMINI_TITLE


def main() -> int:
    """Read Antigravity title JSON on stdin and emit a single terminal title line."""
    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            raise ValueError("title payload exceeds 1 MiB")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("title payload must be a JSON object")
        print(format_title(payload))
        return 0
    except Exception as exc:
        print(f"tokenpak: antigravity title failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
