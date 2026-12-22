#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Native status-line renderer and overlay helper for Antigravity CLI (``agy``).

Invoked by Antigravity CLI via its per-session ``--settings`` overlay::

    python -X utf8 -P -m tokenpak.companion.gemini._statusline

Antigravity pipes session JSON state to stdin and displays stdout below the
prompt panel (with ``stack_with_default: true`` so Antigravity's built-in
model/quota status stays visible). The user's ``footer.json`` can select other
fields. Uses host-reported metrics and small local files only: zero network or
database I/O on redraw.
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

from .. import _footer, _titles
from . import _title as _agy_title

__all__: list[str] = []

MAX_STDIN_BYTES = 1024 * 1024
STATUSLINE_MODULE = "tokenpak.companion.gemini._statusline"
STATUSLINE_ENV_VAR = "TOKENPAK_COMPANION_STATUSLINE"

_NON_INTERACTIVE_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "acp",
        "agent",
        "agents",
        "changelog",
        "conversations",
        "help",
        "install",
        "login",
        "logout",
        "mcp",
        "mic-serve",
        "models",
        "plugin",
        "plugins",
        "remote-control",
        "server",
        "update",
        "usage",
    }
)

_NON_INTERACTIVE_FLAGS: frozenset[str] = frozenset(
    {
        "-p",
        "--print",
        "--prompt",
        "--output-format",
        "--input-format",
        "--hub",
        "-h",
        "--help",
        "-v",
        "--version",
    }
)

_NON_INTERACTIVE_PREFIXES: tuple[str, ...] = (
    "--print=",
    "--prompt=",
    "--output-format=",
    "--input-format=",
)

_FALSY = frozenset({"0", "false", "no", "off"})


def statusline_command() -> str:
    """Build a cross-platform shell command for Antigravity's ``statusLine``."""
    executable, *start = python_module_command(STATUSLINE_MODULE)
    argv = [executable, "-X", "utf8", *start]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def has_settings_flag(args: list[str]) -> bool:
    """Return True if *args* already passes ``--settings`` before ``--``."""
    for token in args:
        if token == "--":
            break
        if token == "--settings" or token.startswith("--settings="):
            return True
    return False


def is_interactive_launch(
    args: list[str],
    *,
    is_tty: bool | None = None,
) -> bool:
    """Return True when *args* look like an interactive Antigravity CLI TUI session."""
    if is_tty is None:
        is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
    if not is_tty:
        return False
    for idx, token in enumerate(args):
        if token == "--":
            break
        if idx == 0 and token in _NON_INTERACTIVE_SUBCOMMANDS:
            return False
        if token in _NON_INTERACTIVE_FLAGS or token.startswith(_NON_INTERACTIVE_PREFIXES):
            return False
    return True


def user_has_statusline(settings_path: Path | None) -> bool:
    """Return True if the user's ``settings.json`` defines an active custom statusLine."""
    if settings_path is None or not settings_path.is_file():
        return False
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    sl = data.get("statusLine")
    if not isinstance(sl, dict):
        return False
    if sl.get("enabled") is False:
        return False
    cmd = sl.get("command")
    return isinstance(cmd, str) and bool(cmd.strip())


def should_inject_statusline(
    args: list[str],
    *,
    settings_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
) -> bool:
    """Whether ``tokenpak gemini`` should pass a per-session statusLine overlay to ``agy``."""
    env = os.environ if environ is None else environ
    if (env.get("TOKENPAK_COMPANION_ENABLED", "1") or "").strip().lower() in _FALSY:
        return False
    if (env.get(STATUSLINE_ENV_VAR, "1") or "").strip().lower() in _FALSY:
        return False
    if (env.get("TOKENPAK_STATUS_SURFACE", "on") or "").strip().lower() == "off":
        return False
    if has_settings_flag(args):
        return False
    if not is_interactive_launch(args, is_tty=is_tty):
        return False
    if user_has_statusline(settings_path):
        return False
    return True


def should_inject_title(
    args: list[str],
    *,
    settings_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
) -> bool:
    """Whether ``tokenpak gemini`` should pass a per-session ``title`` overlay to ``agy``."""
    env = os.environ if environ is None else environ
    if not _titles.title_enabled(env):
        return False
    if has_settings_flag(args):
        return False
    if not is_interactive_launch(args, is_tty=is_tty):
        return False
    if _agy_title.user_has_title(settings_path):
        return False
    return True


def write_settings_overlay(
    session_dir: Path,
    *,
    include_statusline: bool = True,
    include_title: bool = True,
) -> Path:
    """Write a session-only Antigravity ``--settings`` overlay JSON file."""
    session_dir.mkdir(parents=True, exist_ok=True)
    overlay: dict[str, Any] = {}
    if include_statusline:
        overlay["statusLine"] = {
            "type": "command",
            "command": statusline_command(),
            "stack_with_default": True,
        }
    if include_title:
        overlay["title"] = {
            "type": "command",
            "command": _agy_title.title_command(),
            "enabled": True,
        }
    path = session_dir / "agy-settings.json"
    path.write_text(json.dumps(overlay, indent=2) + "\n", encoding="utf-8")
    return path


def _resolve_status_client(payload: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    """Route Gemini CLI payloads to ``gemini-cli`` rules and Antigravity payloads to ``antigravity``."""
    hint = (environ.get("TOKENPAK_CLIENT") or "").strip().lower()
    if hint in ("gemini", "gemini-cli"):
        return "gemini-cli"
    if isinstance(payload.get("auth_type"), str) and payload["auth_type"].strip():
        return "gemini-cli"
    return "antigravity"


def format_status(
    payload: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    session_dir: Path | None = None,
    now_epoch: float | None = None,
    max_columns: int | None = None,
) -> str:
    """Render the consistent TokenPak status bar from Antigravity or Gemini CLI JSON."""
    env = os.environ if environ is None else environ
    return _footer.format_footer(
        payload,
        client=_resolve_status_client(payload, env),
        environ=env,
        session_dir=session_dir,
        now_epoch=now_epoch,
        max_columns=max_columns,
    )


def main() -> int:
    """Read Antigravity status JSON on stdin and emit a single status line."""
    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            raise ValueError("status payload exceeds 1 MiB")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("status payload must be a JSON object")
        line = format_status(payload)
        if line:
            print(line)
        return 0
    except Exception as exc:
        print(f"tokenpak: antigravity statusline failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
