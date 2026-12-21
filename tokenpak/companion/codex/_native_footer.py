# SPDX-License-Identifier: Apache-2.0
"""Decide if Codex draws the TokenPak footer itself, for one launch.

Newer versions of Codex can show a status line of an MCP server. The launchers select
TokenPak's one with a ``-c`` option, so nothing in ``config.toml`` changes. A user who
chose a status line in Codex keeps it.
"""

from __future__ import annotations

import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from tokenpak.companion._footer import _table
from tokenpak.status._footer_engine import API, SUBSCRIPTION

from . import _mcp_env
from .mcp_config import SERVER_NAME
from .session_home import project_root

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

__all__: list[str] = []

SWITCH = "TOKENPAK_CODEX_STATUSLINE"
#: ``subscription`` or ``api``. The footer reads it, and a user can set it.
CONNECTION = "TOKENPAK_CONNECTION"
_FEATURE = "tui_extensions_statusline"
_PROVIDER = {"server": SERVER_NAME, "tool": "tokenpak_statusline"}
_TABLES = ("tui", "features", "mcp_servers")
_OFF = ("0", "false", "no", "off")
_PROBE_SECONDS = 5
# A project can come from anybody. Its file must not hold the start.
_MAX_BYTES = 1_000_000
_MAX_DOTS = 1_000  # In one line. Python needs very long for a key with many parts.


def problem(
    args: list[str], *, binary: str, home: Path, environ: Mapping[str, str], asked: bool
) -> str:
    """Why Codex cannot show the footer in this launch, or an empty text if it can.

    *home* is the folder with the ``config.toml`` of the user. With *asked*, the user
    named this footer for this launch, and that counts before the files.
    """
    try:
        layers = list(_layers(args, home))
    except (OSError, ValueError, RuntimeError) as error:
        return f"the settings of Codex cannot be read ({type(error).__name__})"
    launch, files = layers[:1], [] if asked else layers[1:]
    server = ("mcp_servers", SERVER_NAME)
    for switch in (
        _first(launch, *server, "env", SWITCH),
        environ.get(SWITCH),
        _first(files, *server, "env", SWITCH),
    ):
        if word := str(switch or "").strip().lower():
            if word in _OFF:
                return f"{SWITCH} switches it off"
            break
    if _selection(launch + files) not in (None, _PROVIDER):
        return "Codex shows the status line that you chose there"
    tool = _PROVIDER["tool"]
    allowed = _first(layers, *server, "enabled_tools")
    blocked = _first(layers, *server, "disabled_tools")
    if (
        _first(layers, *server, "enabled") is False
        or (isinstance(allowed, list) and tool not in allowed)
        or (isinstance(blocked, list) and tool in blocked)
    ):
        return "the MCP server of TokenPak or its footer is switched off in Codex"
    if _first(layers, "features", _FEATURE) is False or not _supported(args, binary, home, environ):
        return "this Codex has no status lines of MCP servers, or they are switched off"
    return ""


def sign_in(*, binary: str, home: Path, environ: Mapping[str, str]) -> str:
    """``subscription`` for a ChatGPT sign-in, ``api`` for an API key, else an empty text.

    Codex says it on its error output. An older Codex shows a part of the key there.
    That output goes to a temporary file, which is deleted when this function ends, and
    only the kind of sign-in is kept.
    """
    env = {name: value for name, value in environ.items() if name != "CODEX_HOME"}
    if home.is_dir():
        env["CODEX_HOME"] = str(home)
    try:
        with tempfile.TemporaryFile() as output:
            answer = subprocess.run(
                [binary, "login", "status"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=output,
                timeout=_PROBE_SECONDS,
            )
            output.seek(0)
            lines = output.read(8192).decode("utf-8", "replace").splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in lines if answer.returncode == 0 else ():
        if line.startswith("Logged in using ChatGPT"):
            return SUBSCRIPTION
        # Newer: "API key configured - ***". Older: "Logged in using an API key - sk-…".
        if line.startswith(("API key configured", "Logged in using an API key")):
            return API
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
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        raise ValueError(path)
    text = path.read_bytes().decode("utf-8-sig")
    if any(line.count(".") > _MAX_DOTS for line in text.splitlines()):
        raise ValueError(path)
    settings: dict[str, Any] = tomllib.loads(text)
    return settings


def _overrides(args: list[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, text in _mcp_env._settings(args):
        *parents, last = key.split(".")
        try:
            value = tomllib.loads(f"x = {text}")["x"]
        except ValueError:
            # Codex knows newer forms of a table than Python. All else is text there too.
            if text.startswith(("{", "[")) and key.split(".")[0] in _TABLES:
                raise
            value = text
        table = found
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
    env = {name: value for name, value in environ.items() if name != "CODEX_HOME"}
    if home.is_dir():  # Codex refuses a folder that does not exist, as before the first start.
        env["CODEX_HOME"] = str(home)
    try:
        # No pipe: after the time limit, Windows would wait for each program that holds it.
        with tempfile.TemporaryFile() as output:
            answer = subprocess.run(
                [binary, *switches, "features", "list"],
                env=env,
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
