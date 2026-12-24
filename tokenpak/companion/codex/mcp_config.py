# SPDX-License-Identifier: Apache-2.0
"""Register / unregister the tokenpak companion MCP server with Codex.

Uses ``codex mcp add`` / ``codex mcp remove`` so the config lives in
Codex's own config store (``$CODEX_HOME/config.toml``) and is visible to
``codex mcp list``.

The MCP server binary is the same stdio JSON-RPC server used by Claude Code
(``python3 -m tokenpak.companion.mcp.server``).  Only the discovery
mechanism differs.
"""

from __future__ import annotations

__all__ = (
    "SERVER_NAME",
    "TYPE_CHECKING",
    "get_env_vars",
    "is_registered",
    "python_spawn_prefix",
    "register",
    "unregister",
)

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from tokenpak import _paths
from tokenpak._python_spawn import python_module_command
from tokenpak._python_spawn import python_spawn_prefix as python_spawn_prefix  # a public name

if TYPE_CHECKING:
    from tokenpak.companion.config import CompanionConfig

SERVER_NAME = "tokenpak-companion"
_MCP_NOT_CHECKED = (
    "Warning: Codex MCP registration not checked. "
    "Verify the tokenpak-companion entry when Codex is available."
)
_MCP_REMOVE_FAILED = (
    "Warning: Codex MCP removal failed. Verify and remove the tokenpak-companion entry manually."
)

# Explicit internal outcome tokens distinguishing all four verification/removal states.
MCP_STATUS_REMOVED = "removed"
MCP_STATUS_ABSENT = "absent"
MCP_STATUS_FAILED = "failed"
MCP_STATUS_UNAVAILABLE = "unavailable"

_QUERY_ERROR_HINTS = (
    "permission denied",
    "failed to read",
    "failed to parse",
    "parse error",
    "invalid",
    "usage:",
    "unrecognized",
    "unexpected argument",
    "panic",
)


def _codex_env(codex_home: Path | None = None) -> dict[str, str]:
    """Return an environment scoped to the selected Codex home."""
    env = os.environ.copy()
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    return env


def _config_has_mcp_entry(codex_home: Path | None = None) -> bool | None:
    """Best-effort check of config.toml; return None when unreadable/ambiguous."""
    if codex_home is None:
        configured = (os.environ.get("CODEX_HOME") or "").strip()
        codex_home = Path(configured).expanduser() if configured else Path.home() / ".codex"
    cfg_path = codex_home / "config.toml"
    if not cfg_path.exists():
        return False
    try:
        try:
            import tomllib  # py311+
        except ModuleNotFoundError:  # pragma: no cover
            import tomli as tomllib  # type: ignore[no-redef]

        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    servers = data.get("mcp_servers")
    if servers is None:
        return False
    if not isinstance(servers, dict):
        return None
    return SERVER_NAME in servers


def _query_registration(codex_home: Path | None = None) -> str:
    """Return ``'registered'``, ``'absent'``, or ``'unavailable'``.

    ``FileNotFoundError`` (missing ``codex`` binary) and ambiguous/failing
    queries are treated as ``'unavailable'`` rather than confirmed absence.
    """
    try:
        result = subprocess.run(
            ["codex", "mcp", "get", SERVER_NAME],
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    if result.returncode == 0:
        return "registered"
    stderr_lower = (result.stderr or "").lower()
    if result.returncode != 1 or any(hint in stderr_lower for hint in _QUERY_ERROR_HINTS):
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    if _config_has_mcp_entry(codex_home) is not False:
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    return MCP_STATUS_ABSENT


def is_registered() -> bool:
    """Check registration using the active public Codex configuration."""
    return _is_registered() is True


def _is_registered(codex_home: Path | None = None) -> bool | None:
    """Return True if registered, False if confirmed absent, None if unavailable."""
    state = _query_registration(codex_home)
    if state == "registered":
        return True
    if state == MCP_STATUS_ABSENT:
        return False
    return None


def register(
    env_vars: Optional[dict[str, str]] = None,
) -> bool:
    """Register using the active public Codex configuration."""
    return _register(env_vars)


def _register(
    env_vars: Optional[dict[str, str]] = None,
    *,
    codex_home: Path | None = None,
) -> bool:
    """Register the companion MCP server via ``codex mcp add``.

    Returns True if registration succeeded (or was already registered).
    """
    registered = _is_registered(codex_home)
    if registered is None:
        return False
    if registered:
        return True

    cmd = [
        "codex",
        "mcp",
        "add",
        SERVER_NAME,
        "--",
        *python_module_command("tokenpak.companion.mcp.server"),
    ]

    # Pass companion env vars to the MCP server process.
    # Codex documents `--env KEY=VALUE` (space-separated); insert before "--".
    if env_vars:
        insert_at = cmd.index("--")
        for k, v in env_vars.items():
            cmd[insert_at:insert_at] = ["--env", f"{k}={v}"]
            insert_at += 2

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            # Codex diagnostics and launch exceptions can include --env values.
            print("tokenpak: failed to register Codex MCP server", file=sys.stderr)
            return False
        return True
    except (OSError, subprocess.TimeoutExpired):
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return False


def unregister() -> bool:
    """Remove registration using the active public Codex configuration."""
    return _unregister()


def _unregister_status(codex_home: Path | None = None) -> str:
    """Remove MCP registration and return one of the four explicit outcome statuses."""
    state = _query_registration(codex_home)
    if state == MCP_STATUS_UNAVAILABLE:
        return MCP_STATUS_UNAVAILABLE
    if state == MCP_STATUS_ABSENT:
        return MCP_STATUS_ABSENT

    try:
        result = subprocess.run(
            ["codex", "mcp", "remove", SERVER_NAME],
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    if result.returncode == 0:
        return MCP_STATUS_REMOVED
    print(_MCP_REMOVE_FAILED, file=sys.stderr)
    return MCP_STATUS_FAILED


def _unregister(codex_home: Path | None = None) -> bool:
    """Remove the companion MCP server registration.

    Returns True only on confirmed absence or confirmed removal.
    """
    return _unregister_status(codex_home) in (MCP_STATUS_REMOVED, MCP_STATUS_ABSENT)


def get_env_vars(config: "CompanionConfig") -> dict[str, str]:
    """Build env vars to forward to the MCP server subprocess."""

    env: dict[str, str] = {}
    if config.budget_daily_usd > 0:
        env["TOKENPAK_COMPANION_BUDGET"] = str(config.budget_daily_usd)
    if config.profile != "balanced":
        env["TOKENPAK_COMPANION_PROFILE"] = config.profile
    if str(config.journal_dir) != str(_paths.companion_write_dir()):
        env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(config.journal_dir)
    return env
