# SPDX-License-Identifier: Apache-2.0
"""Private helpers shared by built-in ``tokenpak.harnesses`` adapters."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from tokenpak import _paths
from tokenpak._codex_hook_cmd import validate_launch_id
from tokenpak.core.harness import list_applied_harness_adapters

__all__: list[str] = []

_HOST_PORT_RE = re.compile(r"([\w.-]+|\[[\w:.%]+\])(:\d*)?")


def user_home(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the active user home directory, respecting test/override env vars."""
    src = os.environ if env is None else env
    names = ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME", "USERPROFILE")
    for key in names:
        raw = (src.get(key) or "").strip()
        if raw:
            return Path(raw).expanduser()
    return Path.home()


def tokenpak_home_for(explicit: Path | None = None) -> Path:
    """Return the active TokenPak write home directory."""
    return explicit if explicit is not None else _paths.write_home()


def launch_run_dir(
    adapter_name: str,
    launch_id: str,
    *,
    tokenpak_home: Path | None = None,
) -> Path:
    """Deterministic per-launch runtime directory strictly inside TokenPak home."""
    validate_launch_id(launch_id)
    base = tokenpak_home_for(tokenpak_home).resolve(strict=False)
    parent = (base / "companion" / "run" / "harnesses" / adapter_name).resolve(strict=False)
    candidate = (parent / launch_id).resolve(strict=False)
    if candidate.parent != parent:
        raise ValueError(f"Invalid launch_id {launch_id!r}: escapes TokenPak run directory")
    return candidate


def which_binary(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
    extra_candidates: tuple[Path, ...] = (),
) -> str | None:
    """Locate a client binary on PATH or explicit candidate paths (read-only)."""
    src = os.environ if env is None else env
    path_env = src.get("PATH")
    if path_env:
        found = shutil.which(name, path=path_env)
        if found:
            return found
    for candidate in extra_candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def is_default_on(adapter_name: str, *, tokenpak_home: Path | None = None) -> bool:
    """Return True if *adapter_name* has an active ``--default on`` manifest."""
    return adapter_name in list_applied_harness_adapters(tokenpak_home=tokenpak_home)


def read_json_tolerant(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object read-only without mutating malformed user files.

    Returns ``(parsed_dict, error_message)``.
    """
    if not path.is_file():
        return None, None
    try:
        raw_bytes = path.read_bytes()
        try:
            raw = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            if sys.platform == "win32":
                raw = raw_bytes.decode("mbcs")
            else:
                raise
        obj = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{path}: unreadable or malformed JSON ({type(exc).__name__})"
    if not isinstance(obj, dict):
        return None, f"{path}: expected JSON object at top level"
    return obj, None


def has_no_url_secret(url: str) -> bool:
    """Return True iff *url* is a plain HTTP(S) URL with no credentials or query."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host_ok = bool(_HOST_PORT_RE.fullmatch(parts.netloc))
    return host_ok and parts.scheme in ("http", "https") and not ({"@", "?", "#"} & set(url))
