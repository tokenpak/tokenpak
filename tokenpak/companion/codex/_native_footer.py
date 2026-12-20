# SPDX-License-Identifier: Apache-2.0
"""Decide if Codex draws the TokenPak footer itself, for one launch.

Newer versions of Codex can show a status line of an MCP server. The launchers select
TokenPak's one with a ``-c`` option, so nothing in ``config.toml`` changes. A user who
chose a status line in Codex keeps it.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from tokenpak.companion._footer import _table

from . import _mcp_env
from .mcp_config import SERVER_NAME
from .session_home import project_root

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

__all__: list[str] = []

SWITCH = "TOKENPAK_CODEX_STATUSLINE"
_FEATURE = "tui_extensions_statusline"
_PROVIDER = {"server": SERVER_NAME, "tool": "tokenpak_statusline"}
_OFF = ("0", "false", "no", "off")
_PROBE_SECONDS = 5


def problem(
    args: list[str], *, binary: str, home: Path, environ: Mapping[str, str], asked: bool
) -> str:
    """Why Codex cannot show the footer in this launch, or an empty text if it can.

    *home* is the folder with the ``config.toml`` of the user. With *asked*, the user
    named this footer for this launch, and that counts before the files.
    """
    if environ.get(SWITCH, "").strip().lower() in _OFF:
        return f"{SWITCH} switches it off"
    try:
        layers = list(_layers(args, home))
    except (OSError, ValueError, RuntimeError) as error:
        return f"a settings file of Codex cannot be read ({type(error).__name__})"
    if _selection(layers[:1] if asked else layers) not in (None, _PROVIDER):
        return "Codex shows the status line that you chose there"
    if _first(layers, "mcp_servers", SERVER_NAME, "enabled") is False:
        return "the MCP server of TokenPak is switched off in Codex"
    if _first(layers, "features", _FEATURE) is False or not _supported(args, binary, home, environ):
        return "this Codex has no status lines of MCP servers, or they are switched off"
    return ""


def options() -> list[str]:
    """Select the footer. All of it is one setting, so no half of another one stays."""
    table = ",".join(f'{key}="{value}"' for key, value in _PROVIDER.items())
    return ["-c", f"tui.status_line_provider={{{table}}}"]


# -- What the user chose --------------------------------------------------------


def _layers(args: list[str], home: Path) -> Iterator[dict[str, Any]]:
    """The settings of Codex, the strongest first: options, project, profile, user."""
    yield _overrides(args)
    folder = Path(next(_values(args, "--cd", "-C"), "") or ".").resolve()
    root = project_root(folder)
    for parent in (folder, *folder.parents):
        yield _read(parent / ".codex" / "config.toml")
        if parent == root:
            break
    for profile in _values(args, "--profile", "-p"):
        yield _read(home / f"{profile}.config.toml")
    yield _read(home / "config.toml")


def _read(path: Path) -> dict[str, Any]:
    try:
        text = path.read_bytes().decode()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    settings: dict[str, Any] = tomllib.loads(text)
    return settings


def _overrides(args: list[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, text in _mcp_env._settings(args):
        try:
            value = tomllib.loads(f"x = {text}")["x"]
        except ValueError:  # Codex takes it as text too.
            value = text
        table = found
        *parents, last = key.split(".")
        for name in parents:
            if not isinstance(table.get(name), dict):
                table[name] = {}
            table = table[name]
        table[last] = value
    return found


def _values(args: list[str], long: str, short: str) -> Iterator[str]:
    """The values of an option, in each of the ways that Codex accepts."""
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            return
        if arg in (long, short):
            yield next(rest, "")
        elif arg.startswith(f"{long}="):
            yield arg.removeprefix(f"{long}=")
        elif arg.startswith(short) and not arg.startswith("--"):
            yield arg.removeprefix(short).removeprefix("=")


def _first(layers: list[dict[str, Any]], *path: str) -> object:
    """The value in the strongest layer that has one."""
    *parents, last = path
    for layer in layers:
        table: Mapping[str, Any] = layer
        for name in parents:
            table = _table(table, name)
        if last in table:
            return table[last]
    return None


def _selection(layers: list[dict[str, Any]]) -> object:
    """What the user chose as the status line. ``None`` says that there is no choice."""
    provider = _first(layers, "tui", "status_line_provider")
    return _first(layers, "tui", "status_line") if provider is None else provider


# -- What this Codex can do -----------------------------------------------------


def _supported(args: list[str], binary: str, home: Path, environ: Mapping[str, str]) -> bool:
    """Ask Codex. An older one does not know the name, and no answer counts as a no."""
    switches = [
        f"{name}={value}"
        for name in ("--enable", "--disable")
        for value in _values(args, name, name)
    ]
    try:
        # No pipe: after the time limit, Windows would wait for each program that holds it.
        with tempfile.TemporaryFile() as output:
            answer = subprocess.run(
                [binary, *switches, "features", "list"],
                env={**environ, "CODEX_HOME": str(home)},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=_PROBE_SECONDS,
            )
            output.seek(0)
            text = output.read().decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in text.splitlines() if answer.returncode == 0 else ():
        name, *state = line.split() or [""]
        if name == _FEATURE:
            return state[-1:] == ["true"] and "removed" not in state
    return False
