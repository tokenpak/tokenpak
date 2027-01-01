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

import json
import ntpath
import os
import re
import shutil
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
    "config.toml",
)

_SERVER_RE = re.escape(SERVER_NAME)
_EXACT_SERVER = (
    rf"(?:'{_SERVER_RE}'|\"{_SERVER_RE}\"|`{_SERVER_RE}`|"
    rf"(?<![\w.-]){_SERVER_RE}(?![\w.-]))"
)
_ABSENT_PATTERNS = (
    re.compile(
        rf"(?i:\bno\s+mcp\s+server\s+named\s+){_EXACT_SERVER}(?i:(?:\s+found)?)(?=$|[\s.,;!?)])"
    ),
    re.compile(
        rf"(?i:\bmcp\s+server\s+){_EXACT_SERVER}"
        r"(?i:\s+(?:not\s+found|does\s+not\s+exist|is\s+not\s+(?:registered|configured)))(?=$|[\s.,;!?)])"
    ),
    re.compile(rf"(?i:\bno\s+such\s+mcp\s+server\s*:?\s*){_EXACT_SERVER}(?=$|[\s.,;!?)])"),
)


def _is_windows() -> bool:
    """Platform seam so tests can verify Windows resolution without mutating os.name."""
    return os.name == "nt"


def _windows_pathext() -> list[str]:
    """Return normalized lowercase PATHEXT extensions (always starting with '.')."""
    pathext = [
        (ext if ext.startswith(".") else f".{ext}").lower()
        for raw in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        if (ext := raw.strip())
    ]
    return pathext or [".com", ".exe", ".bat", ".cmd"]


def _is_safe_absolute_windows_path(cleaned: str) -> bool:
    """Accept only drive-qualified (or POSIX-absolute in simulated tests) paths.

    Rejects relative entries (``node_modules\\.bin``), drive-relative paths
    (``C:foo``), and drive-relative rooted paths (``\\tools\\codex.CMD``).
    """
    if not cleaned:
        return False
    if cleaned.startswith("\\") and not cleaned.startswith("\\\\"):
        return False
    drive, tail = ntpath.splitdrive(cleaned)
    if os.name == "nt":
        return bool(drive) and tail.startswith(("\\", "/"))
    if drive:
        return tail.startswith(("\\", "/"))
    return cleaned.startswith("/") and not cleaned.startswith("//")


def _search_windows_path_excluding_cwd(name: str) -> str | None:
    """Search safe absolute PATH entries for *name* using PATHEXT only, excluding CWD."""
    cwd = os.path.normcase(os.path.realpath(str(Path.cwd())))
    pathext = _windows_pathext()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not _is_safe_absolute_windows_path(cleaned):
            continue
        try:
            resolved_dir = os.path.normcase(os.path.realpath(cleaned))
        except OSError:
            continue
        if resolved_dir == cwd:
            continue
        try:
            entries = os.listdir(cleaned)
        except OSError:
            continue
        # Match Windows case-insensitive filename semantics without stat-ing
        # unrelated files (e.g. thousands of entries in System32), and sort
        # matches deterministically if a case-sensitive filesystem holds both.
        wanted = {f"{name}{ext}".lower() for ext in pathext}
        names_by_lower: dict[str, list[str]] = {}
        for filename in entries:
            lowered = filename.lower()
            if lowered in wanted:
                names_by_lower.setdefault(lowered, []).append(filename)
        directory = Path(cleaned)
        for ext in pathext:
            for matched in sorted(names_by_lower.get(f"{name}{ext}".lower(), ())):
                candidate = directory / matched
                try:
                    if candidate.is_file():
                        return str(candidate)
                except OSError:
                    continue
    return None


def _codex_executable() -> str | None:
    """Resolve the Codex CLI executable via PATH, ignoring CWD and relative PATH entries."""
    resolved = shutil.which("codex")
    if _is_windows():
        if resolved is None:
            return None
        try:
            cwd = os.path.normcase(os.path.realpath(str(Path.cwd())))
            pathext = set(_windows_pathext())
            if (
                not _is_safe_absolute_windows_path(resolved)
                or Path(resolved).suffix.lower() not in pathext
            ):
                return _search_windows_path_excluding_cwd("codex")
            resolved_parent = os.path.normcase(os.path.realpath(str(Path(resolved).parent)))
            unsafe_dirs = set()
            for entry in os.environ.get("PATH", "").split(os.pathsep):
                cleaned = entry.strip().strip('"')
                if cleaned and not _is_safe_absolute_windows_path(cleaned):
                    try:
                        unsafe_dirs.add(os.path.normcase(os.path.realpath(cleaned)))
                    except OSError:
                        pass
            if resolved_parent == cwd or resolved_parent in unsafe_dirs:
                return _search_windows_path_excluding_cwd("codex")
        except OSError:
            return None
        return resolved
    return resolved or "codex"


def _is_recognized_absence_diagnostic(stdout: str | None, stderr: str | None) -> bool:
    """Return True only when ``codex mcp get`` unambiguously reports *SERVER_NAME* absent."""
    raw_diag = f"{stderr or ''}\n{stdout or ''}"
    if any(hint in raw_diag.lower() for hint in _QUERY_ERROR_HINTS):
        return False
    return any(pattern.search(raw_diag) for pattern in _ABSENT_PATTERNS)


def _query_list_json(executable: str, codex_home: Path | None = None) -> str | None:
    """Fallback structured enumeration via ``codex mcp list --json``."""
    try:
        result = subprocess.run(
            [executable, "mcp", "list", "--json"],
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        parsed = json.loads(result.stdout or "")
    except ValueError:
        return None
    names: set[str] = set()
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str):
                names.add(item)
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                names.add(item["name"])
            else:
                return None
    elif isinstance(parsed, dict):
        if isinstance(parsed.get("mcp_servers"), dict):
            names.update(str(k) for k in parsed["mcp_servers"])
        elif isinstance(parsed.get("servers"), list):
            for item in parsed["servers"]:
                if isinstance(item, str):
                    names.add(item)
                elif isinstance(item, dict) and isinstance(item.get("name"), str):
                    names.add(item["name"])
                else:
                    return None
        else:
            return None
    else:
        return None
    if SERVER_NAME in names:
        return "registered"
    if _config_has_mcp_entry(codex_home) is False:
        return MCP_STATUS_ABSENT
    return None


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

        data = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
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

    Requires either a positively recognized absence diagnostic from
    ``codex mcp get`` or a valid structured enumeration from
    ``codex mcp list --json`` (both cross-checked against ``config.toml``)
    before reporting ``'absent'``. Missing binaries, timeouts, and unrecognized
    exit-1 diagnostics report ``'unavailable'``.
    """
    exe = _codex_executable()
    if exe is None:
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    try:
        result = subprocess.run(
            [exe, "mcp", "get", SERVER_NAME],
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
    if result.returncode == 1:
        if (
            _is_recognized_absence_diagnostic(result.stdout, result.stderr)
            and _config_has_mcp_entry(codex_home) is False
        ):
            return MCP_STATUS_ABSENT
    listed = _query_list_json(exe, codex_home)
    if listed is not None:
        return listed
    print(_MCP_NOT_CHECKED, file=sys.stderr)
    return MCP_STATUS_UNAVAILABLE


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

    exe = _codex_executable()
    if exe is None:
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return False
    cmd = [
        exe,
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

    exe = _codex_executable()
    if exe is None:
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    try:
        result = subprocess.run(
            [exe, "mcp", "remove", SERVER_NAME],
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        print(_MCP_NOT_CHECKED, file=sys.stderr)
        return MCP_STATUS_UNAVAILABLE
    if result.returncode == 0:
        post_state = _config_has_mcp_entry(codex_home)
        if post_state is True:
            print(_MCP_REMOVE_FAILED, file=sys.stderr)
            return MCP_STATUS_FAILED
        if post_state is None:
            print(_MCP_NOT_CHECKED, file=sys.stderr)
            return MCP_STATUS_UNAVAILABLE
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
