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

import copy
import os
import shlex
import subprocess
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from tokenpak._python_spawn import python_module_command

from ._atomic_io import (
    OwnershipRecord,
    locked,
    read_json_object,
    remove_or_empty,
    resolve_write_target,
    write_json_object,
)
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
    executable, *start = python_module_command(HOOK_RUNNER_MODULE)
    argv = [executable, "-X", "utf8", *start, client, event]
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


_AGY_RECORD_KEY = f"hooks/{ANTIGRAVITY_HOOK_KEY}"
_GEMINI_CONTAINER = "hooks"


def _gemini_record_key(event: str) -> str:
    return f"hooks/{event}"


def install_antigravity_hooks(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Install or update the ``tokenpak-companion`` hook in Antigravity's ``hooks.json``.

    A ``tokenpak-companion`` block that TokenPak did not write (the user's
    own, or TokenPak's block after a user edit) is left exactly as it is.
    """
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    _install_antigravity(target)
    return target


def _install_antigravity(target: Path) -> list[str]:
    """Install the Antigravity hook block; return notes about blocks left alone."""
    with locked(target) as real:
        existed = real.exists()
        data = read_json_object(real, allow_empty=True)
        record = OwnershipRecord(real)
        record.trust_created(existed, data)
        spec = generate_antigravity_hook_spec()
        if ANTIGRAVITY_HOOK_KEY in data:
            current = data[ANTIGRAVITY_HOOK_KEY]
            if not record.owns(_AGY_RECORD_KEY, current):
                return [
                    f"{ANTIGRAVITY_HOOK_KEY} in {target} was not written by TokenPak; left in place"
                ]
            if current == spec:
                return []
        if not existed:
            record.created.add("file")
        data[ANTIGRAVITY_HOOK_KEY] = spec
        record.remember(_AGY_RECORD_KEY, spec)
        record.wrote(data)
        record.save()
        write_json_object(real, data)
    return []


def install_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Merge TokenPak hooks into Gemini CLI's ``settings.json`` preserving user hooks.

    Only hook entries TokenPak wrote are updated in place; every other event
    value, matcher group and hook entry (including empty ones and shapes this
    module does not recognize) is kept as it is.
    """
    target = settings_path or resolve_paths(environ).gemini_settings
    _install_gemini(target)
    return target


def _drop_double_entries(groups: list[Any], own: Callable[[Any], bool]) -> bool:
    """Keep TokenPak's entry of one event only once. Returns whether one went away.

    An entry in a group for everything replaces all others. Without one, each
    matcher keeps its first entry, because the user chose these matchers.
    """

    def matcher(group: dict[str, Any]) -> Any:
        return group.get("matcher") or "*"

    with_own = [
        group
        for group in groups
        if isinstance(group, dict)
        and isinstance(group.get("hooks"), list)
        and any(map(own, group["hooks"]))
    ]
    seen: list[Any] = []
    emptied: list[int] = []
    changed = False
    for group in sorted(with_own, key=lambda group: matcher(group) != "*"):
        keep = "*" not in seen and matcher(group) not in seen
        seen.append(matcher(group))
        entries = []
        for entry in group["hooks"]:
            if not own(entry) or keep:
                entries.append(entry)
                keep = keep and not own(entry)
        if len(entries) < len(group["hooks"]):
            changed = True
            group["hooks"] = entries
            if group == {"matcher": "*", "hooks": []}:  # As TokenPak added it.
                emptied.append(id(group))
    groups[:] = [group for group in groups if id(group) not in emptied]
    return changed


def _install_gemini(target: Path) -> list[str]:
    """Install Gemini CLI hooks; return notes about events left alone."""
    notes: list[str] = []
    with locked(target) as real:
        existed = real.exists()
        data = read_json_object(real, allow_empty=True)
        record = OwnershipRecord(real)
        record.trust_created(existed, data)
        hooks_obj = data.get(_GEMINI_CONTAINER)
        if _GEMINI_CONTAINER not in data:
            hooks_obj = {}
            data[_GEMINI_CONTAINER] = hooks_obj
            record.created.add(_GEMINI_CONTAINER)
        elif not isinstance(hooks_obj, dict):
            raise ValueError(f"{target} field 'hooks' must be a JSON object")
        if not existed:
            record.created.add("file")

        changed = False
        for event, new_groups in generate_gemini_hooks_block().items():
            new_entry = new_groups[0]["hooks"][0]
            key = _gemini_record_key(event)
            groups = hooks_obj.get(event)
            if event not in hooks_obj:
                hooks_obj[event] = [copy.deepcopy(new_groups[0])]
                record.created.add(key)
                record.remember(key, new_entry)
                changed = True
                continue
            if not isinstance(groups, list):
                notes.append(f"hooks.{event} in {target} is not a list; left in place")
                continue
            changed = _drop_double_entries(groups, partial(record.owns, key)) or changed
            found = False
            for group in groups:
                entries = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(entries, list):
                    continue
                for index, entry in enumerate(entries):
                    if record.owns(key, entry):
                        found = True
                        if entry != new_entry:
                            entries[index] = copy.deepcopy(new_entry)
                            changed = True
            if not found:
                groups.append(copy.deepcopy(new_groups[0]))
                changed = True
            record.remember(key, new_entry)

        if changed:
            record.wrote(data)
            record.save()
            write_json_object(real, data)
    return notes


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
    """Remove only TokenPak's own ``tokenpak-companion`` block from ``hooks.json``."""
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    if not target.exists():
        return False, f"{target} absent"
    with locked(target) as real:
        if not real.exists():
            return False, f"{target} absent"
        try:
            data = read_json_object(real, allow_empty=True, reject_duplicates=True)
        except ValueError as exc:
            return False, f"invalid JSON, leaving alone: {exc}"

        if ANTIGRAVITY_HOOK_KEY not in data:
            return False, f"no {ANTIGRAVITY_HOOK_KEY} entry in {target}"
        record = OwnershipRecord(real)
        record.trust_created(True, data)
        if not record.owns(_AGY_RECORD_KEY, data[ANTIGRAVITY_HOOK_KEY]):
            return (
                False,
                f"{ANTIGRAVITY_HOOK_KEY} in {target} was not written by TokenPak; left in place",
            )

        del data[ANTIGRAVITY_HOOK_KEY]
        if not data and "file" in record.created:
            detail = remove_or_empty(real, target) + " (no other hooks remained)"
            record.created.discard("file")
            record.wrote({} if target.is_symlink() else None)
        else:
            write_json_object(real, data)
            record.wrote(data)
            detail = f"removed {ANTIGRAVITY_HOOK_KEY} from {target}"
        record.forget(_AGY_RECORD_KEY)
        record.save()
    return True, detail


def clean_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Strip only TokenPak's own hooks from Gemini CLI's ``settings.json``.

    A matcher group is removed only when it held a TokenPak hook and is left
    as the empty ``{"matcher": "*", "hooks": []}`` group TokenPak adds; an
    event list or the ``hooks`` object is removed only when TokenPak created
    it and this removal left it empty. Everything else stays as it is.
    """
    target = settings_path or resolve_paths(environ).gemini_settings
    if not target.exists():
        return False, f"{target} absent"
    with locked(target) as real:
        if not real.exists():
            return False, f"{target} absent"
        try:
            data = read_json_object(real, allow_empty=True, reject_duplicates=True)
        except ValueError as exc:
            return False, f"invalid JSON, leaving alone: {exc}"

        hooks_obj = data.get(_GEMINI_CONTAINER)
        if not isinstance(hooks_obj, dict):
            return False, "no hooks object to clean"

        record = OwnershipRecord(real)
        record.trust_created(True, data)
        changed = False
        for event, _name, _timeout in GEMINI_EVENTS:
            key = _gemini_record_key(event)
            groups = hooks_obj.get(event)
            if not isinstance(groups, list):
                continue
            kept_groups: list[Any] = []
            for group in groups:
                entries = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(entries, list):
                    kept_groups.append(group)
                    continue
                remaining = [e for e in entries if not record.owns(key, e)]
                if len(remaining) == len(entries):
                    kept_groups.append(group)
                    continue
                changed = True
                group["hooks"] = remaining
                if not remaining and group == {"matcher": "*", "hooks": []}:
                    continue
                kept_groups.append(group)
            groups[:] = kept_groups
            if not groups and key in record.created:
                del hooks_obj[event]
                record.created.discard(key)

        if not changed:
            return False, f"no TokenPak hooks in {target}"

        if not hooks_obj and _GEMINI_CONTAINER in record.created:
            del data[_GEMINI_CONTAINER]
            record.created.discard(_GEMINI_CONTAINER)
        if not data and "file" in record.created:
            remove_or_empty(real, target)
            record.created.discard("file")
            record.wrote({} if target.is_symlink() else None)
        else:
            write_json_object(real, data)
            record.wrote(data)
        for event, _name, _timeout in GEMINI_EVENTS:
            record.forget(_gemini_record_key(event))
        record.save()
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


def antigravity_hooks_state(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(state, detail)`` for Antigravity's TokenPak hook block.

    ``state`` is ``"owned"`` (TokenPak's own enabled block with every event
    wired), ``"user-owned"`` (a ``tokenpak-companion`` block TokenPak did not
    write, or edited by the user), ``"absent"`` or ``"invalid"``.
    """
    target = hooks_path or resolve_paths(environ).antigravity_hooks_config
    if not target.exists():
        return "absent", f"{target} missing"
    try:
        real = resolve_write_target(target)
        data = read_json_object(real, allow_empty=True)
    except (OSError, ValueError) as exc:
        return "invalid", str(exc)

    if ANTIGRAVITY_HOOK_KEY not in data:
        return "absent", f"{ANTIGRAVITY_HOOK_KEY} hook block missing"
    spec = data[ANTIGRAVITY_HOOK_KEY]
    if not OwnershipRecord(real).owns(_AGY_RECORD_KEY, spec):
        return (
            "user-owned",
            f"{ANTIGRAVITY_HOOK_KEY} hook block in {target} was not written by TokenPak",
        )
    if not isinstance(spec, dict):
        return "invalid", f"{ANTIGRAVITY_HOOK_KEY} hook block is not an object"
    if spec.get("enabled") is False:
        return "invalid", f"{ANTIGRAVITY_HOOK_KEY} hook block is disabled"
    missing: list[str] = []
    for event, _ in ANTIGRAVITY_EVENTS:
        handlers = spec.get(event)
        if not isinstance(handlers, list) or not any(
            isinstance(h, dict) and TOKENPAK_HOOK_MARKER in str(h.get("command", ""))
            for h in handlers
        ):
            missing.append(event)
    if missing:
        return "invalid", f"missing Antigravity hook events: {', '.join(missing)}"
    return "owned", "SessionStart + PreInvocation + Stop wired"


def check_antigravity_hooks(
    hooks_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Antigravity's ``hooks.json`` holds TokenPak's own lifecycle hooks."""
    state, detail = antigravity_hooks_state(hooks_path, environ=environ)
    return state == "owned", detail


def gemini_hooks_state(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(state, detail)`` for TokenPak's Gemini CLI hooks.

    ``state`` is ``"owned"`` when a hook TokenPak wrote is present for every
    event, ``"user-owned"`` when none is but a hook named like TokenPak's is,
    ``"absent"`` or ``"invalid"``.
    """
    target = settings_path or resolve_paths(environ).gemini_settings
    if not target.exists():
        return "absent", f"{target} missing"
    try:
        real = resolve_write_target(target)
        data = read_json_object(real, allow_empty=True)
    except (OSError, ValueError) as exc:
        return "invalid", str(exc)

    hooks_obj = data.get(_GEMINI_CONTAINER)
    if not isinstance(hooks_obj, dict):
        return "absent", "hooks section missing in settings.json"

    record = OwnershipRecord(real)
    missing: list[str] = []
    lookalike = False
    for event, name, _ in GEMINI_EVENTS:
        groups = hooks_obj.get(event)
        found = False
        if isinstance(groups, list):
            for group in groups:
                entries = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if record.owns(_gemini_record_key(event), entry):
                        found = True
                    elif isinstance(entry, dict) and entry.get("name") == name:
                        lookalike = True
        if not found:
            missing.append(event)
    if not missing:
        return "owned", "SessionStart + BeforeAgent + AfterAgent wired"
    detail = f"missing Gemini CLI hook events: {', '.join(missing)}"
    if lookalike and len(missing) == len(GEMINI_EVENTS):
        return "user-owned", detail + " (hooks named like TokenPak's were not written by TokenPak)"
    return "absent", detail


def check_gemini_hooks(
    settings_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Gemini CLI's ``settings.json`` holds TokenPak's own lifecycle hooks."""
    state, detail = gemini_hooks_state(settings_path, environ=environ)
    return state == "owned", detail
