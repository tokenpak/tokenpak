# SPDX-License-Identifier: Apache-2.0
"""Install and uninstall bundled TokenPak companion skills for Antigravity & Gemini CLI.

Delegates to :mod:`tokenpak.companion.codex.skills_installer` so all bundled
harness-agnostic skills inherit atomic staging, interprocess locking, and
digest-verified ownership protection (never clobbering user-customized skills).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from ..codex.skills_installer import (
    bundled_skill_names,
)
from ..codex.skills_installer import (
    install_skills as _install_to,
)
from ..codex.skills_installer import (
    list_installed_skills as _list_in,
)
from ..codex.skills_installer import (
    uninstall_skills as _uninstall_from,
)
from .clients import CLIENT_ANTIGRAVITY, CLIENT_GEMINI, resolve_paths


def skills_dir_for_client(
    client: str,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the canonical global skills directory for *client*."""
    paths = resolve_paths(environ)
    if client == CLIENT_ANTIGRAVITY:
        return paths.antigravity_skills_dir
    if client == CLIENT_GEMINI:
        return paths.gemini_skills_dir
    raise ValueError(f"unsupported client: {client!r}")


def install_client_skills(
    client: str,
    *,
    target_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    """Install bundled TokenPak skills for *client*."""
    target = target_dir or skills_dir_for_client(client, environ)
    return _install_to(target_dir=target)


def list_client_skills(
    client: str,
    *,
    target_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Return managed bundled skills currently installed for *client*."""
    target = target_dir or skills_dir_for_client(client, environ)
    return _list_in(target_dir=target)


def uninstall_client_skills(
    client: str,
    *,
    target_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Remove only unmodified TokenPak skills for *client*."""
    target = target_dir or skills_dir_for_client(client, environ)
    return _uninstall_from(target_dir=target)


__all__ = [
    "bundled_skill_names",
    "install_client_skills",
    "list_client_skills",
    "skills_dir_for_client",
    "uninstall_client_skills",
]
