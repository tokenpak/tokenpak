# SPDX-License-Identifier: Apache-2.0
"""Register and unregister the TokenPak companion MCP server for Antigravity & Gemini CLI.

Both clients spawn the same stdio JSON-RPC server used by Claude Code and Codex
(``python -m tokenpak.companion.mcp.server``):

- **Antigravity** (CLI, Desktop, IDE): ``~/.gemini/config/mcp_config.json``
- **Gemini CLI**: ``~/.gemini/settings.json`` (under ``mcpServers``)

Gemini CLI sanitizes inherited environment variables whose names match
``*TOKEN*``, ``*SECRET*``, ``*PASSWORD*``, ``*KEY*``, or ``*AUTH*`` unless they
are declared explicitly in the server's ``env`` map. Because ``TOKENPAK_*``
contains ``TOKEN``, we always write explicit companion env keys into ``env``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tokenpak import _paths

from .. import _proxy_endpoint as _endpoint
from .._python_spawn import python_spawn_prefix
from ._atomic_io import read_json_object, write_json_object
from .clients import CLIENT_ANTIGRAVITY, CLIENT_GEMINI, resolve_paths

if TYPE_CHECKING:
    from tokenpak.companion.config import CompanionConfig

__all__ = [
    "MCP_MODULE",
    "SERVER_NAME",
    "build_mcp_env",
    "build_server_entry",
    "is_mcp_registered",
    "register_mcp",
    "unregister_mcp",
]

SERVER_NAME = "tokenpak-companion"
MCP_MODULE = "tokenpak.companion.mcp.server"


def build_mcp_env(
    config: "CompanionConfig",
    *,
    session_dir: Path | None = None,
    proxy_url: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build explicit ``TOKENPAK_*`` env vars for the companion MCP subprocess."""
    env: dict[str, str] = {
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(config.journal_dir),
        "TOKENPAK_PROXY_URL": proxy_url or _endpoint.proxy_base_url(environ),
    }
    if config.budget_daily_usd > 0:
        env["TOKENPAK_COMPANION_BUDGET"] = str(config.budget_daily_usd)
    if config.profile != "balanced":
        env["TOKENPAK_COMPANION_PROFILE"] = config.profile
    if config.style != "standard":
        env["TOKENPAK_COMPANION_STYLE"] = config.style
    if session_dir is not None:
        from tokenpak.status.binding import ENV as session_dir_env

        env[session_dir_env] = str(session_dir)
    # Preserve explicit TOKENPAK_HOME if the operator scoped it.
    src_env = os.environ if environ is None else environ
    tokenpak_home = (src_env.get("TOKENPAK_HOME") or "").strip()
    if tokenpak_home:
        env["TOKENPAK_HOME"] = tokenpak_home
    else:
        default_dir = _paths.companion_write_dir()
        if str(config.journal_dir) == str(default_dir):
            env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(config.journal_dir)
    return env


def build_server_entry(env_vars: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Build the stdio MCP server config object for ``tokenpak-companion``."""
    python_prefix = python_spawn_prefix()
    entry: dict[str, Any] = {
        "command": python_prefix[0],
        "args": [*python_prefix[1:], "-m", MCP_MODULE],
    }
    if env_vars:
        entry["env"] = dict(env_vars)
    return entry


def _mcp_file_for_client(client: str, environ: Mapping[str, str] | None = None) -> Path:
    paths = resolve_paths(environ)
    if client == CLIENT_ANTIGRAVITY:
        return paths.antigravity_mcp_config
    if client == CLIENT_GEMINI:
        return paths.gemini_settings
    raise ValueError(f"unsupported client: {client!r}")


def register_mcp(
    client: str,
    *,
    env_vars: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Register or update ``tokenpak-companion`` in the client's MCP config.

    Preserves all existing top-level keys and other ``mcpServers`` entries.
    Fails closed (raises ``ValueError``) if the existing config file is corrupt.
    """
    target = config_path or _mcp_file_for_client(client, environ)
    data = read_json_object(target, allow_empty=True)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"{target} field 'mcpServers' must be a JSON object")

    servers[SERVER_NAME] = build_server_entry(env_vars)
    write_json_object(target, data)
    return target


def is_mcp_registered(
    client: str,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True if ``tokenpak-companion`` is configured in the client's MCP file."""
    target = config_path or _mcp_file_for_client(client, environ)
    if not target.exists():
        return False
    try:
        data = read_json_object(target, allow_empty=True)
    except (OSError, ValueError):
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    entry = servers.get(SERVER_NAME)
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    args = entry.get("args")
    return (
        isinstance(command, str)
        and bool(command.strip())
        and isinstance(args, list)
        and MCP_MODULE in args
    )


def unregister_mcp(
    client: str,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove only ``tokenpak-companion`` from the client's MCP config.

    Returns ``(changed, detail)``. Never modifies or removes other servers or
    unrelated settings.
    """
    target = config_path or _mcp_file_for_client(client, environ)
    if not target.exists():
        return False, f"{target} absent"

    try:
        data = read_json_object(target, allow_empty=True)
    except ValueError as exc:
        return False, f"invalid JSON, leaving alone: {exc}"

    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return False, f"{SERVER_NAME} not present in {target}"

    del servers[SERVER_NAME]
    if not servers and client == CLIENT_GEMINI:
        # Leave settings.json clean when no servers remain, preserving other settings.
        del data["mcpServers"]

    write_json_object(target, data)
    return True, f"removed {SERVER_NAME} from {target}"
