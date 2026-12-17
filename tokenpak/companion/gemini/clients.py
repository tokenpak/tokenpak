# SPDX-License-Identifier: Apache-2.0
"""Client discovery, config paths, and backend resolution for ``tokenpak gemini``.

Supports both Google Antigravity CLI (``agy``) and Google Gemini CLI
(``gemini``). When ``--client auto`` (default) is used and both binaries are
installed, Antigravity (``agy``) takes priority and Gemini CLI (``gemini``) is
the fallback.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..codex.skills_installer import _LOCK_SUFFIX as _SKILLS_LOCK_SUFFIX
from ._atomic_io import STATE_DIR_NAME

__all__ = [
    "AUTO_PRIORITY",
    "CLIENT_ALL",
    "CLIENT_ANTIGRAVITY",
    "CLIENT_AUTO",
    "CLIENT_BINARIES",
    "CLIENT_ENV_VAR",
    "CLIENT_GEMINI",
    "CLIENT_LABELS",
    "ClientPaths",
    "detect_available_clients",
    "find_antigravity_app",
    "find_antigravity_binary",
    "find_client_binary",
    "find_gemini_cli_binary",
    "normalize_client_choice",
    "resolve_launch_client",
    "resolve_paths",
    "resolve_target_clients",
]

CLIENT_ANTIGRAVITY = "antigravity"
CLIENT_GEMINI = "gemini"
CLIENT_AUTO = "auto"
CLIENT_ALL = "all"

#: Canonical priority order when auto-selecting a client to launch.
AUTO_PRIORITY: tuple[str, ...] = (CLIENT_ANTIGRAVITY, CLIENT_GEMINI)

_CLIENT_ALIASES: dict[str, str] = {
    "antigravity": CLIENT_ANTIGRAVITY,
    "agy": CLIENT_ANTIGRAVITY,
    "gemini": CLIENT_GEMINI,
    "gemini-cli": CLIENT_GEMINI,
    "auto": CLIENT_AUTO,
    "all": CLIENT_ALL,
    "both": CLIENT_ALL,
}

CLIENT_LABELS: dict[str, str] = {
    CLIENT_ANTIGRAVITY: "Antigravity",
    CLIENT_GEMINI: "Gemini CLI",
}

CLIENT_BINARIES: dict[str, str] = {
    CLIENT_ANTIGRAVITY: "agy",
    CLIENT_GEMINI: "gemini",
}

CLIENT_ENV_VAR = "TOKENPAK_GEMINI_CLIENT"
ANTIGRAVITY_BINARY_ENV = "TOKENPAK_ANTIGRAVITY_BINARY"
GEMINI_BINARY_ENV = "TOKENPAK_GEMINI_BINARY"
ANTIGRAVITY_CONFIG_DIR_ENV = "TOKENPAK_ANTIGRAVITY_CONFIG_DIR"
GEMINI_CONFIG_DIR_ENV = "TOKENPAK_GEMINI_CONFIG_DIR"


@dataclass(frozen=True)
class ClientPaths:
    """Filesystem layout for Antigravity and Gemini CLI configuration."""

    gemini_dir: Path
    antigravity_config_dir: Path
    antigravity_mcp_config: Path
    antigravity_hooks_config: Path
    antigravity_skills_dir: Path
    gemini_settings: Path
    gemini_skills_dir: Path
    gemini_md: Path


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _home_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The home folder the native clients use.

    Gemini CLI (Node's ``os.homedir()``) and ``Path.home()`` read
    ``USERPROFILE`` on Windows and ``HOME`` elsewhere, so TokenPak writes
    config where the client and ``tokenpak integrate`` read it.
    """
    env = _env(environ)
    names = ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME", "USERPROFILE")
    for name in names:
        override = (env.get(name) or "").strip()
        if override:
            return Path(override).expanduser()
    return Path.home()


def normalize_client_choice(raw: str | None, *, allow_all: bool = False) -> str:
    """Normalize a client selector flag or env var value.

    Accepts ``auto``, ``antigravity`` / ``agy``, ``gemini`` / ``gemini-cli``,
    and (when *allow_all* is true) ``all`` / ``both``. Raises ``ValueError``
    for any unknown value.
    """
    if raw is None:
        return CLIENT_AUTO
    cleaned = raw.strip().lower()
    if not cleaned:
        return CLIENT_AUTO
    mapped = _CLIENT_ALIASES.get(cleaned)
    if mapped is None or (mapped == CLIENT_ALL and not allow_all):
        valid = "auto, antigravity (agy), gemini (gemini-cli)"
        if allow_all:
            valid += ", all"
        raise ValueError(f"unknown Gemini client {raw!r}; expected one of: {valid}")
    return mapped


def resolve_paths(environ: Mapping[str, str] | None = None) -> ClientPaths:
    """Resolve config paths for both Antigravity and Gemini CLI at call time."""
    env = _env(environ)
    home = _home_dir(env)

    explicit_gemini_dir = (env.get(GEMINI_CONFIG_DIR_ENV) or "").strip()
    if explicit_gemini_dir:
        gemini_dir = Path(explicit_gemini_dir).expanduser()
    else:
        gemini_cli_home = (env.get("GEMINI_CLI_HOME") or "").strip()
        if gemini_cli_home:
            base = Path(gemini_cli_home).expanduser()
            gemini_dir = base if base.name == ".gemini" else base / ".gemini"
        else:
            gemini_dir = home / ".gemini"

    explicit_agy_dir = (env.get(ANTIGRAVITY_CONFIG_DIR_ENV) or "").strip()
    if explicit_agy_dir:
        agy_dir = Path(explicit_agy_dir).expanduser()
    else:
        agy_dir = gemini_dir / "config"

    return ClientPaths(
        gemini_dir=gemini_dir,
        antigravity_config_dir=agy_dir,
        antigravity_mcp_config=agy_dir / "mcp_config.json",
        antigravity_hooks_config=agy_dir / "hooks.json",
        antigravity_skills_dir=agy_dir / "skills",
        gemini_settings=gemini_dir / "settings.json",
        gemini_skills_dir=gemini_dir / "skills",
        gemini_md=gemini_dir / "GEMINI.md",
    )


def _antigravity_cli_settings_path(environ: Mapping[str, str] | None = None) -> Path:
    """Path to Antigravity CLI's ``settings.json`` (``~/.gemini/antigravity-cli/settings.json``)."""
    return resolve_paths(environ).gemini_dir / "antigravity-cli" / "settings.json"


def _which_with_env(name: str, env: Mapping[str, str]) -> str | None:
    path_val = env.get("PATH")
    found = shutil.which(name, path=path_val)
    return found if found else None


def find_antigravity_binary(environ: Mapping[str, str] | None = None) -> str | None:
    """Locate the Antigravity CLI binary (``agy`` / ``agy.exe``)."""
    env = _env(environ)
    explicit = (env.get(ANTIGRAVITY_BINARY_ENV) or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return str(candidate) if candidate.is_file() else None

    names = ("agy.exe", "agy") if os.name == "nt" else ("agy",)
    for name in names:
        found = _which_with_env(name, env)
        if found:
            return found

    home = _home_dir(env)
    exe_names = ("agy.exe", "agy") if os.name == "nt" else ("agy",)
    search_dirs = (
        home / ".gemini" / "bin",
        home / ".antigravity" / "bin",
        home / ".local" / "bin",
    )
    for directory in search_dirs:
        for exe_name in exe_names:
            candidate = directory / exe_name
            if candidate.is_file():
                return str(candidate)
    return None


#: What TokenPak's own setup leaves in a client config folder after uninstall:
#: the state folder that holds its locks and the skills installer's lock,
#: which it names ``.<skills folder name><suffix>``.
_TOKENPAK_LEFTOVERS = frozenset({STATE_DIR_NAME, f".skills{_SKILLS_LOCK_SUFFIX}"})


def config_dir_in_use(directory: Path) -> bool:
    """Whether *directory* is a client's config folder, not TokenPak's leftovers.

    A folder TokenPak has not touched counts whatever it holds, also when it
    is empty. A folder that holds TokenPak's leftovers and nothing else
    except an empty ``skills`` folder does not: it is what uninstall leaves,
    and counting it would set an uninstalled client up again. A folder that
    cannot be listed counts, as it did before.
    """
    if not directory.is_dir():
        return False
    try:
        entries = list(directory.iterdir())
        saw_leftover = False
        for entry in entries:
            if entry.name in _TOKENPAK_LEFTOVERS:
                saw_leftover = True
                continue
            if entry.name == "skills" and entry.is_dir() and not any(entry.iterdir()):
                continue
            return True
    except OSError:
        return True
    return not saw_leftover


def find_antigravity_app(environ: Mapping[str, str] | None = None) -> str | None:
    """Locate an Antigravity desktop/IDE installation or global config directory."""
    env = _env(environ)
    candidates: list[Path] = []
    if os.name == "nt":
        local_appdata = (env.get("LOCALAPPDATA") or "").strip()
        if local_appdata:
            candidates.append(Path(local_appdata) / "Programs" / "antigravity" / "Antigravity.exe")
            candidates.append(
                Path(local_appdata) / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe"
            )
    else:
        candidates.append(Path("/Applications/Antigravity.app"))
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    paths = resolve_paths(env)
    if config_dir_in_use(paths.antigravity_config_dir):
        return str(paths.antigravity_config_dir)
    return None


def find_gemini_cli_binary(environ: Mapping[str, str] | None = None) -> str | None:
    """Locate the Google Gemini CLI binary (``gemini``)."""
    env = _env(environ)
    explicit = (env.get(GEMINI_BINARY_ENV) or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return str(candidate) if candidate.is_file() else None

    names = ("gemini.cmd", "gemini.exe", "gemini") if os.name == "nt" else ("gemini",)
    for name in names:
        found = _which_with_env(name, env)
        if found:
            return found

    if os.name == "nt":
        appdata = (env.get("APPDATA") or "").strip()
        if appdata:
            for name in ("gemini.cmd", "gemini.exe"):
                candidate = Path(appdata) / "npm" / name
                if candidate.is_file():
                    return str(candidate)
    else:
        home = _home_dir(env)
        for candidate in (
            home / ".local" / "bin" / "gemini",
            home / ".npm-global" / "bin" / "gemini",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def find_client_binary(client: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Locate the CLI executable for a canonical client name."""
    if client == CLIENT_ANTIGRAVITY:
        return find_antigravity_binary(environ)
    if client == CLIENT_GEMINI:
        return find_gemini_cli_binary(environ)
    raise ValueError(f"unsupported client: {client!r}")


def detect_available_clients(
    environ: Mapping[str, str] | None = None,
    *,
    include_config_only: bool = False,
) -> list[str]:
    """Return installed clients in canonical auto-priority order.

    When *include_config_only* is true, a client whose config surface already
    exists on disk (such as Antigravity Desktop/IDE without ``agy`` on PATH or
    an existing ``~/.gemini/settings.json``) is also included.
    """
    env = _env(environ)
    paths = resolve_paths(env)
    found: list[str] = []
    if find_antigravity_binary(env) or (
        include_config_only and find_antigravity_app(env) is not None
    ):
        found.append(CLIENT_ANTIGRAVITY)
    if find_gemini_cli_binary(env) or (include_config_only and paths.gemini_settings.is_file()):
        found.append(CLIENT_GEMINI)
    return found


def resolve_launch_client(
    requested: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve which client and binary ``tokenpak gemini`` should launch.

    Returns ``(client, binary_path)``. When *requested* is ``auto`` (or unset),
    Antigravity (``agy``) is checked first and Gemini CLI (``gemini``) second.
    """
    env = _env(environ)
    choice = normalize_client_choice(
        requested if requested is not None else env.get(CLIENT_ENV_VAR),
        allow_all=False,
    )
    if choice == CLIENT_AUTO:
        for candidate in AUTO_PRIORITY:
            binary = find_client_binary(candidate, env)
            if binary:
                return candidate, binary
        return None, None

    return choice, find_client_binary(choice, env)


def resolve_target_clients(
    requested: str | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    include_config_only: bool = False,
) -> list[str]:
    """Resolve target client(s) for ``--install-only``, ``doctor``, and ``uninstall``."""
    env = _env(environ)
    choice = normalize_client_choice(
        requested if requested is not None else env.get(CLIENT_ENV_VAR),
        allow_all=True,
    )
    if choice == CLIENT_ALL:
        return list(AUTO_PRIORITY)
    if choice == CLIENT_AUTO:
        return detect_available_clients(env, include_config_only=include_config_only)
    return [choice]
