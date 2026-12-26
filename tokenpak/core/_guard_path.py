# SPDX-License-Identifier: Apache-2.0
"""Shared TokenPakGuard database path resolution matching runtime precedence."""

from __future__ import annotations

__all__: list[str] = []

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from tokenpak import _paths


def _read_config_guard_db(
    config: Optional[Mapping[str, Any]],
    *,
    read_config_file: bool,
    strict: bool = False,
) -> Optional[str]:
    """Read configured ``audit_db_path`` using runtime Guard normalization and precedence."""
    data: Optional[Mapping[str, Any]] = config
    if data is None and read_config_file:
        try:
            from tokenpak.core.config_loader import read_current

            data = read_current()
        except Exception:
            if strict:
                raise
            data = None
    if not isinstance(data, Mapping):
        return None
    from tokenpak.core.config_loader import guard_settings

    merged = guard_settings(data)
    raw = merged.get("audit_db_path")
    if raw:
        return str(raw)
    return None


def _expand_guard_path(raw: str) -> Path:
    """Normalize *raw* lexically to match runtime ``_sqlite._key(os.path.expanduser(raw))``."""
    expanded = os.path.expanduser(raw)
    if expanded.startswith("\\\\"):
        return Path(expanded)
    return Path(os.path.abspath(expanded))


def resolve_configured_guard_db_path(
    *,
    active_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = True,
    strict: bool = False,
) -> tuple[Path, str]:
    """Resolve the active TokenPakGuard DB path and its source (``env``, ``config``, or ``default``).

    Matches runtime ``policy.load_config()`` precedence (``TOKENPAK_GUARD_AUDIT_DB`` >
    ``TOKENPAK_SPEND_GUARD_AUDIT_DB`` > nested YAML/JSON ``audit_db_path`` > home default)
    and preserves literal whitespace and relative-path handling identically to runtime.
    """
    source_env = os.environ if env is None else env
    override = source_env.get("TOKENPAK_GUARD_AUDIT_DB") or source_env.get(
        "TOKENPAK_SPEND_GUARD_AUDIT_DB"
    )
    if override:
        return _expand_guard_path(override), "env"
    configured = _read_config_guard_db(config, read_config_file=read_config_file, strict=strict)
    if configured:
        return _expand_guard_path(configured), "config"
    home_dir = active_home if active_home is not None else _paths.write_home()
    return _expand_guard_path(str(home_dir / "spend_guard.db")), "default"
