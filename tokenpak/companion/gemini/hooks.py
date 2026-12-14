# SPDX-License-Identifier: Apache-2.0
"""Install, merge, verify, and clean lifecycle hooks for Antigravity and Gemini CLI.

Two distinct host schemas are supported:

1. **Antigravity** (``~/.gemini/config/hooks.json``):
   Top-level named hook key ``"tokenpak-companion"`` containing flat event
   arrays for ``SessionStart``, ``PreInvocation``, and ``Stop`` (timeout in
   **seconds**). Other named hooks in ``hooks.json`` are untouched.

2. **Gemini CLI** (``~/.gemini/settings.json`` under ``"hooks"``):
   Event-keyed matcher groups for ``SessionStart``, ``BeforeAgent``, and
   ``AfterAgent`` (timeout in **milliseconds**). Non-TokenPak hooks and all
   other settings keys are preserved verbatim.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .._python_spawn import python_spawn_prefix
from ._atomic_io import read_json_object, write_json_object
from .clients import CLIENT_ANTIGRAVITY, CLIENT_GEMINI, resolve_paths

__all__ = [
    "ANTIGRAVITY_EVENTS",
    "ANTIGRAVITY_HOOK_KEY",
    "GEMINI_EVENTS",
    "HOOK_RUNNER_MODULE",
    "TOKENPAK_HOOK_MARKER",
    "check_antigravity_hooks",
    "check_gemini_hooks",
    "clean_antigravity_hooks",
    "clean_gemini_hooks",
    "clean_hooks",
    "generate_antigravity_hook_spec",
    "generate_gemini_hooks_block",
    "install_antigravity_hooks",
    "install_gemini_hooks",
    "install_hooks",
]

ANTIGRAVITY_HOOK_KEY = "tokenpak-companion"
HOOK_RUNNER_MODULE = "tokenpak.companion.gemini.hook_runner"
TOKENPAK_HOOK_MARKER = HOOK_RUNNER_MODULE

#: (event_name, timeout_seconds) for Antigravity flat lifecycle events.
ANTIGRAVITY_EVENTS: tuple[tuple[str, int], ...] = (
    ("SessionStart", 10),
    ("PreInvocation", 10),
    ("Stop", 15),
)

#: (event_name, hook_name, timeout_ms) for Gemini CLI lifecycle events.
GEMINI_EVENTS: tuple[tuple[str, str, int], ...] = (
    ("SessionStart", "tokenpak-companion-session-start", 10000),
    ("BeforeAgent", "tokenpak-companion-before-agent", 10000),
    ("AfterAgent", "tokenpak-companion-after-agent", 15000),
)


def _format_hook_command(client: str, event: str) -> str:
    """Build a shell-safe command invoking our native Python hook runner."""
    executable, *flags = python_spawn_prefix()
    argv = [executable, "-X", "utf8", *flags, "-m", HOOK_RUNNER_MODULE, client, event]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def generate_antigravity_hook_spec() -> dict[str, Any]:
    """Generate the named Antigravity hook spec for ``tokenpak-companion``."""
    spec: dict[str, Any] = {"enabled": True}
    for event, timeout_s in ANTIGRAVITY_EVENTS:
        spec[event] = [
            {
                "type": "command",
                "command": _format_hook_command(CLIENT_ANTIGRAVITY, event),
                "timeout": timeout_s,
            }
        ]
    return spec


def generate_gemini_hooks_block() -> dict[str, list[dict[str, Any]]]:
    """Generate the Gemini CLI ``hooks`` dict entries for TokenPak."""
    hooks: dict[str, list[dict[str, Any]]] = {}
    for event, name, timeout_ms in GEMINI_EVENTS:
        hooks[event] = [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "name": name,
                        "type": "command",
                        "command": _format_hook_command(CLIENT_GEMINI, event),
                        "timeout": timeout_ms,
                    }
                ],
            }
        ]
    return hooks


def _is_our_gemini_hook(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    name = entry.get("name")
    return (isinstance(command, str) and TOKENPAK_HOOK_MARKER in command) or (
        isinstance(name, str) and name.startswith("tokenpak-companion-")
    )


def install_antigravity_hooks(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Install or update the ``tokenpak-companion`` hook in Antigravity's ``hooks.json``."""
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    data = read_json_object(target, allow_empty=True)
    data[ANTIGRAVITY_HOOK_KEY] = generate_antigravity_hook_spec()
    write_json_object(target, data)
    return target


def install_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Merge TokenPak hooks into Gemini CLI's ``settings.json`` preserving user hooks."""
    target = settings_path or resolve_paths(environ).gemini_settings
    data = read_json_object(target, allow_empty=True)
    existing_hooks = data.get("hooks")
    if existing_hooks is None:
        existing_hooks = {}
    elif not isinstance(existing_hooks, dict):
        raise ValueError(f"{target} field 'hooks' must be a JSON object")

    cleaned: dict[str, list[dict[str, Any]]] = {}
    for event, groups in existing_hooks.items():
        if not isinstance(groups, list):
            continue
        kept_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            non_ours = [e for e in entries if not _is_our_gemini_hook(e)]
            if non_ours:
                kept_groups.append({**group, "hooks": non_ours})
        if kept_groups:
            cleaned[event] = kept_groups

    for event, new_groups in generate_gemini_hooks_block().items():
        cleaned.setdefault(event, []).extend(new_groups)

    data["hooks"] = cleaned
    write_json_object(target, data)
    return target


def install_hooks(
    client: str,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Install lifecycle hooks for *client*."""
    if client == CLIENT_ANTIGRAVITY:
        return install_antigravity_hooks(path, environ=environ)
    if client == CLIENT_GEMINI:
        return install_gemini_hooks(path, environ=environ)
    raise ValueError(f"unsupported client: {client!r}")


def clean_antigravity_hooks(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove only the ``tokenpak-companion`` key from Antigravity's ``hooks.json``."""
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    if not target.exists():
        return False, f"{target} absent"
    try:
        data = read_json_object(target, allow_empty=True)
    except ValueError as exc:
        return False, f"invalid JSON, leaving alone: {exc}"

    if ANTIGRAVITY_HOOK_KEY not in data:
        return False, f"no {ANTIGRAVITY_HOOK_KEY} entry in {target}"

    del data[ANTIGRAVITY_HOOK_KEY]
    if not data:
        if target.is_symlink():
            write_json_object(target, {})
            return True, f"cleared {target} (symlink preserved)"
        target.unlink()
        return True, f"deleted {target} (no other hooks remained)"

    write_json_object(target, data)
    return True, f"removed {ANTIGRAVITY_HOOK_KEY} from {target}"


def clean_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Strip only TokenPak hooks from Gemini CLI's ``settings.json``."""
    target = settings_path or resolve_paths(environ).gemini_settings
    if not target.exists():
        return False, f"{target} absent"
    try:
        data = read_json_object(target, allow_empty=True)
    except ValueError as exc:
        return False, f"invalid JSON, leaving alone: {exc}"

    existing_hooks = data.get("hooks")
    if not isinstance(existing_hooks, dict):
        return False, "no hooks object to clean"

    cleaned: dict[str, list[dict[str, Any]]] = {}
    changed = False
    for event, groups in existing_hooks.items():
        if not isinstance(groups, list):
            cleaned[event] = groups
            continue
        kept_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            non_ours = [e for e in entries if not _is_our_gemini_hook(e)]
            if len(non_ours) != len(entries):
                changed = True
            if non_ours:
                kept_groups.append({**group, "hooks": non_ours})
        if kept_groups:
            cleaned[event] = kept_groups

    if not changed:
        return False, f"no TokenPak hooks in {target}"

    if cleaned:
        data["hooks"] = cleaned
    else:
        del data["hooks"]
    write_json_object(target, data)
    return True, f"removed TokenPak hooks from {target}"


def clean_hooks(
    client: str,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Remove TokenPak lifecycle hooks for *client*."""
    if client == CLIENT_ANTIGRAVITY:
        return clean_antigravity_hooks(path, environ=environ)
    if client == CLIENT_GEMINI:
        return clean_gemini_hooks(path, environ=environ)
    raise ValueError(f"unsupported client: {client!r}")


def check_antigravity_hooks(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Antigravity's ``hooks.json`` contains our required lifecycle hooks."""
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    if not target.exists():
        return False, f"{target} missing"
    try:
        data = read_json_object(target, allow_empty=False)
    except ValueError as exc:
        return False, str(exc)

    spec = data.get(ANTIGRAVITY_HOOK_KEY)
    if not isinstance(spec, dict):
        return False, f"{ANTIGRAVITY_HOOK_KEY} hook block missing"
    if spec.get("enabled") is False:
        return False, f"{ANTIGRAVITY_HOOK_KEY} hook block is disabled"

    missing: list[str] = []
    for event, _ in ANTIGRAVITY_EVENTS:
        handlers = spec.get(event)
        if not isinstance(handlers, list) or not any(
            isinstance(h, dict) and TOKENPAK_HOOK_MARKER in str(h.get("command", ""))
            for h in handlers
        ):
            missing.append(event)
    if missing:
        return False, f"missing Antigravity hook events: {', '.join(missing)}"
    return True, "SessionStart + PreInvocation + Stop wired"


def check_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Gemini CLI's ``settings.json`` contains our required lifecycle hooks."""
    target = settings_path or resolve_paths(environ).gemini_settings
    if not target.exists():
        return False, f"{target} missing"
    try:
        data = read_json_object(target, allow_empty=False)
    except ValueError as exc:
        return False, str(exc)

    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False, "hooks section missing in settings.json"

    missing: list[str] = []
    for event, _, _ in GEMINI_EVENTS:
        groups = hooks.get(event)
        found = isinstance(groups, list) and any(
            _is_our_gemini_hook(entry)
            for group in groups
            if isinstance(group, dict)
            for entry in (group.get("hooks") or [])
            if isinstance(group.get("hooks"), list)
        )
        if not found:
            missing.append(event)
    if missing:
        return False, f"missing Gemini CLI hook events: {', '.join(missing)}"
    return True, "SessionStart + BeforeAgent + AfterAgent wired"
