# SPDX-License-Identifier: Apache-2.0
"""Give TokenPak's MCP server the settings of this launch.

Codex starts an MCP server only with the variables that its ``config.toml`` names.
``codex mcp add`` stored some of them at the first setup, and nothing changes them
later. So each launch passes the settings of today as ``-c`` options. They count for
this session, and nobody saves them.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from itertools import takewhile
from pathlib import Path
from urllib.parse import urlsplit

from tokenpak.companion import _proxy_endpoint as _endpoint
from tokenpak.status.binding import ENV as _SESSION_DIR

from .mcp_config import SERVER_NAME

_SESSION_DIR_ALIAS = "TOKENPAK_SESSION_DIR"
_SESSION_DIR_KEYS = (_SESSION_DIR, _SESSION_DIR_ALIAS)

# What the footer reads. The user sets these, or the launcher knows them.
_FOOTER = (
    "TOKENPAK_FOOTER_ITEMS",
    "TOKENPAK_FOOTER_PRESET",
    "TOKENPAK_CODEX_STATUSLINE",
    "TOKENPAK_CACHE_TTL",
    "TOKENPAK_FORECAST_ROUTING",
    "TOKENPAK_PROXY_OFFLINE",
    "TOKENPAK_CONNECTION",
)


def options(
    args: list[str],
    environ: Mapping[str, str],
    *,
    session_dir: Path,
    journal_dir: str,
    profile: str,
    budget: float | str,
) -> list[str]:
    """The ``-c`` options for this launch. What *args* set already is the user's choice.

    Use them only if Codex knows the server: it refuses to start with a server that has
    settings but no command. *journal_dir* is empty if the user chose no folder.
    """
    if "--ignore-user-config" in takewhile(lambda arg: arg != "--", args):
        return []  # Then Codex does not know the server.
    table = f"mcp_servers.{SERVER_NAME}.env"
    chosen = [key for key, _ in _settings(args)]
    found: list[str] = []
    for name, value in _values(environ, session_dir, journal_dir, profile, budget):
        key = f"{table}.{name}"
        # A whole table of the user cannot name the session folder, which is new each time.
        whole = name not in _SESSION_DIR_KEYS and any(key.startswith(f"{own}.") for own in chosen)
        if key in chosen or whole or not _is_utf8(value):
            continue
        # TOML does not know the escapes of JSON for an emoji, so the text stays as it is.
        found += ["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"]
    return found


def _is_utf8(value: str) -> bool:
    """A path on Linux can have other bytes. Codex does not start with them in an option."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _values(
    environ: Mapping[str, str],
    session_dir: Path,
    journal_dir: str,
    profile: str,
    budget: float | str,
) -> Iterator[tuple[str, str]]:
    session_abs = _absolute(str(session_dir))
    yield _SESSION_DIR, session_abs
    yield _SESSION_DIR_ALIAS, session_abs
    # These three are always there: a stored one would count again after the user removed it.
    # Without a folder, the server finds the usual ones itself, also those of old versions.
    yield "TOKENPAK_COMPANION_JOURNAL_DIR", _absolute(journal_dir) if journal_dir else ""
    yield "TOKENPAK_COMPANION_PROFILE", profile.strip() or "balanced"
    yield "TOKENPAK_COMPANION_BUDGET", _amount(budget)
    url = _endpoint.proxy_base_url(environ)
    if _has_no_secret(url):
        yield _endpoint.PROXY_URL_ENV, url
    if home := environ.get("TOKENPAK_HOME", "").strip():
        yield "TOKENPAK_HOME", _absolute(home)
    for name in _FOOTER:
        if value := environ.get(name, "").strip():
            yield name, value


def _absolute(path: str) -> str:
    """Codex can start the server in another folder than this one (``--cd``)."""
    return os.path.abspath(os.path.expanduser(path))


def _amount(budget: float | str) -> str:
    try:
        amount = float(budget)
    except ValueError:
        return "0"
    return str(amount) if amount > 0 else "0"


def _has_no_secret(url: str) -> bool:
    """Every user of the computer can read the options of a running program."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    # Only a name or a number, and a port. "me:password@host" without "//" is all path.
    host = re.fullmatch(r"([\w.-]+|\[[\w:.%]+\])(:\d*)?", parts.netloc)
    return bool(host) and parts.scheme in ("http", "https") and not set("@?#") & set(url)


def _settings(args: list[str]) -> Iterator[tuple[str, str]]:
    """The keys and values that the user passes, in each of the ways that Codex accepts."""
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            return
        if arg in ("-c", "--config"):
            value = next(rest, "")
        elif arg.startswith("--config="):
            value = arg.removeprefix("--config=")
        elif arg.startswith("-c"):
            value = arg.removeprefix("-c").removeprefix("=")
        else:
            continue
        key, _, value = value.partition("=")
        yield ".".join(part.strip(" \t\"'") for part in key.split(".")), value.strip()
