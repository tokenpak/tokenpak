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
from tokenpak._python_spawn import python_module_command

from .. import _proxy_endpoint as _endpoint
from ._atomic_io import (
    OwnershipRecord,
    locked,
    read_json_object,
    remove_or_empty,
    resolve_write_target,
    write_json_object,
)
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
    executable, *start = python_module_command(MCP_MODULE)
    entry: dict[str, Any] = {"command": executable, "args": start}
    if env_vars:
        entry["env"] = dict(env_vars)
    return entry


def _require_encodable(entry: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` naming the field of *entry* that UTF-8 cannot encode."""
    fields: list[tuple[str, Any]] = [("command", entry.get("command"))]
    fields += [(f"args[{i}]", a) for i, a in enumerate(entry.get("args") or [])]
    for key, value in (entry.get("env") or {}).items():
        fields += [("env name", key), (f"env {key!r}", value)]
    for field, value in fields:
        try:
            str(value).encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(
                f"{SERVER_NAME} MCP {field} cannot be encoded as UTF-8; config left unchanged"
            ) from None


def _mcp_file_for_client(client: str, environ: Mapping[str, str] | None = None) -> Path:
    paths = resolve_paths(environ)
    if client == CLIENT_ANTIGRAVITY:
        return paths.antigravity_mcp_config
    if client == CLIENT_GEMINI:
        return paths.gemini_settings
    raise ValueError(f"unsupported client: {client!r}")


_RECORD_KEY = f"mcpServers/{SERVER_NAME}"
_CONTAINER = "mcpServers"


def register_mcp(
    client: str,
    *,
    env_vars: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Register or update ``tokenpak-companion`` in the client's MCP config.

    Preserves all existing top-level keys and other ``mcpServers`` entries.
    A ``tokenpak-companion`` entry that TokenPak did not write (the user's own,
    or TokenPak's entry after a user edit) is left exactly as it is. Fails
    closed (raises ``ValueError``) if the existing config file is corrupt.
    """
    target = config_path or _mcp_file_for_client(client, environ)
    register_mcp_status(client, env_vars=env_vars, config_path=target, environ=environ)
    return target


def register_mcp_status(
    client: str,
    *,
    env_vars: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Like :func:`register_mcp`; return ``"written"``, ``"unchanged"`` or ``"user-owned"``."""
    target = config_path or _mcp_file_for_client(client, environ)
    with locked(target) as real:
        existed = real.exists()
        data = read_json_object(real, allow_empty=True)
        record = OwnershipRecord(real)
        record.trust_created(existed, data)
        servers = data.get(_CONTAINER)
        if _CONTAINER not in data:
            servers = {}
            data[_CONTAINER] = servers
            record.created.add(_CONTAINER)
        elif not isinstance(servers, dict):
            raise ValueError(f"{target} field 'mcpServers' must be a JSON object")
        if not existed:
            record.created.add("file")

        entry = build_server_entry(env_vars)
        _require_encodable(entry)
        if SERVER_NAME in servers:
            current = servers[SERVER_NAME]
            if not record.owns(_RECORD_KEY, current):
                return "user-owned"
            if current == entry:
                return "unchanged"
        servers[SERVER_NAME] = entry
        # Record first: a crash between the two writes leaves an entry whose
        # digest is still on record, so it stays TokenPak's. A write that then
        # fails leaves the file unlike ``written``, so ``created`` stops counting.
        record.remember(_RECORD_KEY, entry)
        record.wrote(data)
        record.save()
        write_json_object(real, data)
    return "written"


def mcp_registration_state(
    client: str,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(state, detail)`` for the ``tokenpak-companion`` entry.

    ``state`` is ``"owned"`` (TokenPak's own working entry), ``"user-owned"``
    (an entry TokenPak did not write, or edited by the user), ``"absent"`` or
    ``"invalid"`` (unreadable file, or a TokenPak entry that cannot start the
    server). Install, uninstall, doctor and uninstall's peer check all use
    this one ownership rule.
    """
    target = config_path or _mcp_file_for_client(client, environ)
    if not target.exists():
        return "absent", f"{target} absent"
    try:
        real = resolve_write_target(target)
        data = read_json_object(real, allow_empty=True)
    except (OSError, ValueError) as exc:
        return "invalid", str(exc)
    servers = data.get(_CONTAINER)
    if _CONTAINER in data and not isinstance(servers, dict):
        return "invalid", f"{target} field 'mcpServers' must be a JSON object"
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return "absent", f"{SERVER_NAME} not present in {target}"
    entry = servers[SERVER_NAME]
    if not OwnershipRecord(real).owns(_RECORD_KEY, entry):
        return "user-owned", f"{SERVER_NAME} in {target} was not written by TokenPak (kept as is)"
    command = entry.get("command") if isinstance(entry, dict) else None
    args = entry.get("args") if isinstance(entry, dict) else None
    if not (
        isinstance(command, str)
        and command.strip()
        and isinstance(args, list)
        and any(MCP_MODULE in str(arg) for arg in args)
    ):
        return "invalid", f"{SERVER_NAME} in {target} does not start {MCP_MODULE}"
    return "owned", f"{SERVER_NAME} registered in {target}"


def is_mcp_registered(
    client: str,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True if TokenPak's own ``tokenpak-companion`` entry is configured."""
    try:
        state, _ = mcp_registration_state(client, config_path=config_path, environ=environ)
    except (OSError, ValueError):
        return False
    return state == "owned"


def unregister_mcp(
    client: str,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove only TokenPak's own ``tokenpak-companion`` from the client's MCP config.

    Returns ``(changed, detail)``. Never modifies or removes other servers,
    unrelated settings, or a same-name entry that TokenPak did not write.
    """
    target = config_path or _mcp_file_for_client(client, environ)
    if not target.exists():
        return False, f"{target} absent"

    with locked(target) as real:
        if not real.exists():
            return False, f"{target} absent"
        try:
            data = read_json_object(real, allow_empty=True, reject_duplicates=True)
        except ValueError as exc:
            return False, f"invalid JSON, leaving alone: {exc}"

        record = OwnershipRecord(real)
        record.trust_created(True, data)
        servers = data.get(_CONTAINER)
        if not isinstance(servers, dict) or SERVER_NAME not in servers:
            return False, f"{SERVER_NAME} not present in {target}"
        if not record.owns(_RECORD_KEY, servers[SERVER_NAME]):
            return False, f"{SERVER_NAME} in {target} was not written by TokenPak; left in place"

        del servers[SERVER_NAME]
        if not servers and _CONTAINER in record.created:
            # Only a container TokenPak created, now empty because of this removal.
            del data[_CONTAINER]
            record.created.discard(_CONTAINER)
        if not data and "file" in record.created:
            detail = remove_or_empty(real, target)
            record.created.discard("file")
            record.wrote({} if target.is_symlink() else None)
        else:
            write_json_object(real, data)
            record.wrote(data)
            detail = f"removed {SERVER_NAME} from {target}"
        record.forget(_RECORD_KEY)
        record.save()
    return True, detail
