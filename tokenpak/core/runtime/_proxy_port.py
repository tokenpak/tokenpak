# SPDX-License-Identifier: Apache-2.0
"""One read-only lookup of the local proxy port.

``tokenpak start`` passes the port it selects to the proxy it launches, so
that selection decides where the proxy listens. Every command that probes
the proxy afterwards (status, doctor, update detection, the update and home
migration idle checks, the live cost session) must arrive at the same port,
including when ``TOKENPAK_HOME`` names a directory without a configuration
of its own and the configuration loader falls back to ``~/.tpk`` or the
legacy home.

Precedence: ``--port``, then ``TOKENPAK_PORT``, then the saved port in the
configuration that ``tokenpak start`` loads, then 8766.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

DEFAULT_PORT = 8766


class SavedPortError(ValueError):
    """The saved configuration cannot supply the port that start would use."""


def checked_port(value: object, source: str) -> int:
    """Return *value* as a TCP port, or raise ``SavedPortError`` naming *source*."""
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        try:
            port = int(value)
        except ValueError:
            pass
        else:
            if 1 <= port <= 65535:
                return port
    raise SavedPortError(f"{source} must be an integer port between 1 and 65535.")


def _saved_settings() -> Mapping[str, object] | None:
    """The settings ``load_config()`` would read now, without writing anything.

    ``load_config()`` first moves a legacy ``config.json`` into a missing
    ``config.yaml`` and then reads the first non-empty ``config.yaml`` in
    ``TOKENPAK_CONFIG``, ``TOKENPAK_HOME``, ``~/.tpk`` and the legacy home.
    This reads the same file with the loader's own parser, never migrates,
    and never touches the loader's cache.
    """
    from tokenpak import _paths
    from tokenpak.core import config_loader

    target = config_loader.config_write_path()
    if not target.exists():
        legacy = _paths.resolve_existing("config.json") or (target.parent / "config.json")
        if legacy.exists():
            try:
                data = json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # The migration keeps an unreadable file in place and the
                # loader reads config.yaml as usual.
                pass
            else:
                return config_loader._as_config_dict(data)
    path = config_loader.config_read_path()
    if not path.exists():
        return None
    return config_loader._load_yaml(str(path))


def saved_port(*, strict: bool = False) -> int | None:
    """The port saved in the configuration that ``tokenpak start`` loads.

    Returns ``None`` when no configuration or no port is saved. A top-level
    ``port`` wins over the ``proxy.port`` that setup writes, as in the
    configuration loader. With ``strict`` an unreadable configuration or an
    invalid saved port raises ``SavedPortError``, so a launch fails instead
    of choosing another port. Readers pass ``strict=False`` and fall back to
    the default, which leaves the diagnosis to ``tokenpak doctor``.
    """
    try:
        settings = _saved_settings()
    except Exception as exc:
        if strict:
            raise SavedPortError(
                f"The saved TokenPak configuration cannot be read: {exc}"
            ) from None
        return None
    if settings is None:
        return None
    raw = settings.get("port")
    if raw is None:
        proxy = settings.get("proxy")
        raw = proxy.get("port") if isinstance(proxy, dict) else None
    if raw is None:
        return None
    try:
        return checked_port(raw, "Configured proxy port")
    except SavedPortError:
        if strict:
            raise
        return None


def selected_port(flag: object = None, *, strict: bool) -> int:
    """The proxy port for this command: flag, environment, saved port, default.

    With ``strict`` (start, restart, serve and stop) an invalid flag,
    ``TOKENPAK_PORT`` or saved port raises ``SavedPortError``. Readers keep
    their existing tolerance: a ``TOKENPAK_PORT`` that is no port reads as 8766.
    """
    if flag is not None:
        return checked_port(flag, "--port")
    raw = os.environ.get("TOKENPAK_PORT", "").strip()
    if raw:
        try:
            return checked_port(raw, "TOKENPAK_PORT")
        except SavedPortError:
            if strict:
                raise
            return DEFAULT_PORT
    port = saved_port(strict=strict)
    return DEFAULT_PORT if port is None else port
