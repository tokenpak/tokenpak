# SPDX-License-Identifier: Apache-2.0
"""Generate and install Codex hooks.json for the tokenpak companion.

Codex hooks are configured via ``$CODEX_HOME/hooks.json`` (global) or
``<repo>/.codex/hooks.json`` (project-level).  The companion installs
five hooks (5 of 6 Codex stable lifecycle events; PermissionRequest is
deferred to L5 — see L1 audit delta hooks #10):

- **SessionStart** → capsule auto-load + branded banner
- **UserPromptSubmit** → token estimation, budget gating, journal seed
- **PreToolUse** → per-tool budget gate
- **PostToolUse** → note to the model when a tool result is over the limit
- **Stop** → session closeout and accounting metadata

``hook_runner.py`` does the work of all five events. On Linux and macOS a
small shell script starts it, because Codex asks the user to approve a hook
again when the text of its command changes. Windows starts Python directly:
``bash`` is often the WSL starter there, and never ran these hooks.

Hooks must be enabled via the ``hooks`` feature flag.

The event set is held in :data:`_TOKENPAK_HOOK_EVENTS` — a declarative
module-level table keyed by Codex event name. Adding a new event means
appending an entry (and shipping a matching script); install / merge /
uninstall flow through it without further code changes.  Per
``feedback_always_dynamic.md``, no hardcoded enumeration of events lives
inside a function body.
"""

from __future__ import annotations

__all__ = (
    "TOKENPAK_HOOK_MARKER",
    "ensure_hooks_feature_enabled",
    "generate_hooks_json",
    "install_hooks",
)


import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from itertools import count
from pathlib import Path
from typing import TypedDict, cast

from tokenpak._codex_hook_cmd import (
    CANONICAL_HOOK_EVENTS,
    assess_hook_startability,
    classify_event_tokenpak_faults,
    extract_tokenpak_hook_event,
    format_windows_hook_executable,
    handler_other_platform_command,
    has_fatal_python_hook_syntax_or_options,
    has_valid_windows_powershell_syntax,
    hook_command_fault,
    is_blocking_failure_handler,
    is_explicitly_disabled_on_windows,
    is_tokenpak_bash_hook_command,
    is_tokenpak_hook_command,
    looks_posix_only_command,
    looks_windows_only_command,
    select_codex_effective_command,
    sibling_semantically_covers,
)
from tokenpak._python_spawn import python_spawn_prefix
from tokenpak.core import managed_sections as _managed_sections
from tokenpak.core._verified_json import rewrite_problem as _rewrite_problem

from . import _files

HookEntry = dict[str, object]
HookGroup = dict[str, object]


class HooksDocument(TypedDict):
    hooks: dict[str, list[HookGroup]]


_HOOKS_DIR = Path(__file__).parent
_SESSION_START_HOOK = _HOOKS_DIR / "hooks_session_start.sh"
_PRE_SEND_HOOK = _HOOKS_DIR / "hooks_pre_send.sh"
_PRE_TOOL_USE_HOOK = _HOOKS_DIR / "hooks_pre_tool_use.sh"
_POST_TOOL_USE_HOOK = _HOOKS_DIR / "hooks_post_tool_use.sh"
_STOP_HOOK = _HOOKS_DIR / "hooks_stop.sh"

# Substring used to identify tokenpak-owned hook commands across merges.
TOKENPAK_HOOK_MARKER = "tokenpak"

_HOOK_RUNNER_MODULE = "tokenpak.companion.codex.hook_runner"
# ASCII characters that a shell does not take as they are in a path.
_SHELL_SPECIAL = re.compile(r"[^\w@%+=:,./~\x80-\U0010ffff-]")


def _hook_command(event: str, script: Path, *, windows: bool = os.name == "nt") -> str:
    """The command that Codex gives to PowerShell on Windows or to ``$SHELL -lc`` on POSIX."""
    if windows:
        executable, *flags = python_spawn_prefix()
        executable = format_windows_hook_executable(executable)
        # Start the module, not its file: without the package, Python ends
        # with 1 for a module but with 2 for a file, and 2 stops the prompt.
        start = f"-m {_HOOK_RUNNER_MODULE}"
        if "-P" not in flags:
            # Python 3.10 would first look for modules in the user's project.
            start = (
                f'-c "import sys; sys.path.pop(0); from {_HOOK_RUNNER_MODULE} import main; '
                'sys.exit(main())"'
            )
        return " ".join([executable, "-X utf8", *flags, start, event])
    path = str(script)
    # Most paths worked without quotes, and a new text needs a new approval.
    return f"bash {shlex.quote(path) if _SHELL_SPECIAL.search(path) else path}"


# Declarative event table — adding an event here is the only code touch
# needed for install / merge / uninstall to pick it up.
_TOKENPAK_HOOK_EVENTS: dict[str, HookGroup] = {
    "SessionStart": {
        "hooks": [
            {
                "type": "command",
                "command": _hook_command("SessionStart", _SESSION_START_HOOK),
                "timeout": 5,
                "statusMessage": "tokenpak: loading capsule...",
            }
        ]
    },
    "UserPromptSubmit": {
        "hooks": [
            {
                "type": "command",
                "command": _hook_command("UserPromptSubmit", _PRE_SEND_HOOK),
                "timeout": 10,
                "statusMessage": "tokenpak: estimating cost...",
            }
        ]
    },
    "PreToolUse": {
        "hooks": [
            {
                "type": "command",
                "command": _hook_command("PreToolUse", _PRE_TOOL_USE_HOOK),
                "timeout": 5,
                "statusMessage": "tokenpak: checking budget...",
            }
        ]
    },
    "PostToolUse": {
        "hooks": [
            {
                "type": "command",
                "command": _hook_command("PostToolUse", _POST_TOOL_USE_HOOK),
                "timeout": 5,
            }
        ]
    },
    "Stop": {
        "hooks": [
            {
                "type": "command",
                "command": _hook_command("Stop", _STOP_HOOK),
                "timeout": 15,
                "statusMessage": "tokenpak: closing session...",
            }
        ]
    },
}


def _tokenpak_hook_events() -> dict[str, HookGroup]:
    """Return the declarative event table.

    Retained as a thin accessor so existing callers (and tests) keep a
    stable import surface even though the data now lives in
    :data:`_TOKENPAK_HOOK_EVENTS` at module top.
    """
    return _TOKENPAK_HOOK_EVENTS


def generate_hooks_json() -> HooksDocument:
    """Build the hooks.json structure matching Codex's documented schema.

    Codex expects::

        {"hooks": {"<EventName>": [{"hooks": [{command...}]}]}}
    """
    return {"hooks": {event: [group] for event, group in _TOKENPAK_HOOK_EVENTS.items()}}


def _selected_codex_home(codex_home: Path | None = None) -> Path:
    """Resolve the active Codex home at call time."""
    if codex_home is not None:
        return Path(codex_home).expanduser()
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def _codex_env(codex_home: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(_selected_codex_home(codex_home))
    return env


def _on_path(name: str) -> str | None:
    """Like ``shutil.which``, but never a program of the current folder."""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        path = os.path.join(folder.strip('"'), name)
        if os.path.isabs(path) and os.path.isfile(path):
            return path
    return None


def _native_codex(environ: Mapping[str, str] | None = None) -> str | None:
    """``codex.exe`` on Windows, also if only the ``codex.cmd`` of npm is on ``PATH``."""
    env = os.environ if environ is None else environ
    candidates = [env.get("TOKENPAK_CODEX_BINARY"), _on_path("codex.exe")]
    starter = _on_path("codex.cmd")
    folders = [str(Path(starter).parent)] if starter else []
    if env.get("APPDATA"):
        folders.append(os.path.join(env["APPDATA"], "npm"))
    candidates += [
        os.path.join(
            folder,
            "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64",
            "vendor/x86_64-pc-windows-msvc/bin/codex.exe",
        )
        for folder in folders
    ]
    return next((path for path in candidates if path and Path(path).is_file()), None)


def _resolve_codex_cli(environ: Mapping[str, str] | None = None) -> str:
    """The program for a ``codex`` command. Windows does not find ``codex.cmd`` by this name."""
    if os.name != "nt":
        return "codex"
    # The last one is a place of npm. A bare name would start a program of the current folder.
    npm = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "npm", "codex.cmd")
    return _native_codex(environ) or _on_path("codex.cmd") or npm


def _hook_fault(command: str) -> str | None:
    """Why this computer cannot start the hook *command*, or None.

    A user can change a command, for example to ``set X=1&& …`` or ``X=1 bash …``. So only
    ``bash`` and explicit file paths are judged.
    """
    return hook_command_fault(command, windows=(os.name == "nt"))


def _command(handler: Mapping[str, object]) -> str:
    """The command that Codex starts on this computer (matches Codex 0.180.0 semantics).

    On Windows, an explicit empty/whitespace-only ``commandWindows`` or
    ``command_windows`` override disables the handler and does NOT fall back to POSIX
    ``command``.
    """
    _, cmd = select_codex_effective_command(handler, is_windows=(os.name == "nt"))
    return cmd


def _is_command_handler(handler: Mapping[str, object]) -> bool:
    """Return True iff *handler* is a command handler (``type == 'command'`` or omitted).

    Non-command handlers (``prompt``, ``mcp_tool``, ``agent``, ``type: null``, etc.)
    are never treated as TokenPak-owned even if they carry an incidental ``command`` field.
    """
    if "type" not in handler:
        return True
    return handler.get("type") == "command"


def _handler_field_ownership(
    handler: Mapping[str, object],
) -> tuple[bool, bool, list[str], list[str]]:
    """Inspect *handler* command fields independently across POSIX and Windows.

    Returns ``(posix_owned, has_user_posix, owned_win_keys, user_win_keys)``.
    Non-command handlers (e.g. ``prompt``, ``mcp_tool``, ``agent``) always return
    ``(False, False, [], [])`` so incidental ``command`` fields are never treated as
    TokenPak-owned.
    """
    if not _is_command_handler(handler):
        return False, False, [], []
    posix_raw = handler.get("command")
    posix_cmd = posix_raw if isinstance(posix_raw, str) and posix_raw.strip() else ""
    posix_owned = bool(posix_cmd) and (
        is_tokenpak_hook_command(posix_cmd, windows=False)
        or is_tokenpak_hook_command(posix_cmd, windows=True)
    )
    has_user_posix = bool(posix_cmd) and not posix_owned

    owned_win_keys: list[str] = []
    user_win_keys: list[str] = []
    for key in ("commandWindows", "command_windows"):
        raw = handler.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        if is_tokenpak_hook_command(raw, windows=True):
            owned_win_keys.append(key)
        else:
            user_win_keys.append(key)
    return posix_owned, has_user_posix, owned_win_keys, user_win_keys


def _mixed_ownership_handlers(document: object) -> list[tuple[str, str, str]]:
    """Return ``[(event, command, commandWindows), ...]`` for mixed-platform handlers.

    A mixed-platform handler has one TokenPak-owned command field and one user-owned
    command field (e.g. TokenPak ``command`` + user ``commandWindows``, or user
    ``command`` + TokenPak ``commandWindows``). Because Codex 0.180.0 requires
    ``command: String`` on every ``type == "command"`` handler and discards the entire
    ``hooks.json`` on schema error, merge and uninstall leave mixed-ownership handlers
    untouched and surface a manual-cleanup notice naming both fields.
    """
    mixed: list[tuple[str, str, str]] = []
    events = document.get("hooks") if isinstance(document, dict) else None
    for event, groups in events.items() if isinstance(events, dict) else ():
        for group in groups if isinstance(groups, list) else ():
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, dict):
                    continue
                posix_owned, has_user_posix, owned_win_keys, user_win_keys = (
                    _handler_field_ownership(entry)
                )
                has_any_owned = posix_owned or bool(owned_win_keys)
                has_any_user = has_user_posix or bool(user_win_keys)
                if has_any_owned and has_any_user:
                    posix_cmd = str(entry.get("command") or "")
                    win_cmd = str(entry.get("commandWindows") or entry.get("command_windows") or "")
                    mixed.append((str(event), posix_cmd, win_cmd))
    return mixed


def _is_pure_tokenpak_handler(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    posix_owned, has_user_posix, owned_win_keys, user_win_keys = _handler_field_ownership(entry)
    return bool(posix_owned or owned_win_keys) and not (has_user_posix or user_win_keys)


def _has_pure_tokenpak_hook(document: object) -> bool:
    """Return True iff *document* has at least one purely TokenPak-owned handler."""
    return _without_own_hooks(document) != document


def _without_own_hooks(document: object) -> object:
    """*document* without our handlers. All else stays, also what Codex does not accept.

    Codex stores the trust in a hook under its position. So a group that we made empty stays if
    a hook of the user is in a later one. A group that was empty before always stays.
    """
    left = copy.deepcopy(document)
    events = left.get("hooks") if isinstance(left, dict) else None
    if not isinstance(events, dict):
        return left
    for event, groups in list(events.items()):
        if not isinstance(groups, list):
            continue
        emptied: list[int] = []
        last = -1  # The last group that is not empty.
        for index, group in enumerate(groups):
            entries = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(entries, list):
                group["hooks"] = [e for e in entries if not _is_pure_tokenpak_handler(e)]
                if len(group["hooks"]) < len(entries) and group == {"hooks": []}:
                    emptied.append(index)
            if entries is None or group["hooks"]:
                last = index
        for index in reversed(emptied):
            if index > last:
                del groups[index]
        if emptied and not groups:
            del events[event]
    return left


def _has_any_tokenpak_hook_field(document: object) -> bool:
    """Return True if *document* has any TokenPak-owned command field on any platform."""
    events = document.get("hooks") if isinstance(document, dict) else None
    for groups in events.values() if isinstance(events, dict) else ():
        for group in groups if isinstance(groups, list) else ():
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, dict):
                    continue
                posix_owned, _, owned_win_keys, _ = _handler_field_ownership(entry)
                if posix_owned or owned_win_keys:
                    return True
    return False


def _own_commands(document: object) -> Iterator[tuple[str, str]]:
    """The event and the command of each tokenpak hook, also if a part of hooks.json is wrong."""
    events = document.get("hooks") if isinstance(document, dict) else None
    for event, groups in events.items() if isinstance(events, dict) else ():
        for group in groups if isinstance(groups, list) else ():
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, dict) or not _is_command_handler(entry):
                    continue
                command = _command(entry)
                if is_tokenpak_hook_command(command, windows=(os.name == "nt")):
                    yield event, command


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        # Older versions and some editors use the code page of Windows.
        return content.decode("mbcs" if sys.platform == "win32" else "utf-8")


def _load_document(path: Path) -> dict[str, object]:
    """``hooks.json`` as Codex reads it. ``ValueError`` says why Codex refuses the file."""
    try:
        document: object = json.loads(_files.read_bytes(path).decode("utf-8"))
    except RecursionError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(document, dict) or not isinstance(document.get("hooks"), dict):
        raise ValueError("top-level 'hooks' is not a dict (schema mismatch)")
    unknown = sorted(document.keys() - {"description", "hooks"})
    if unknown:
        raise ValueError(f"Codex does not accept the key {unknown[0]!r}")
    return document


def _needs_windows_hook_refresh(
    hooks_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> bool:
    """Whether Windows cannot start a TokenPak hook of this file.

    Codex asks the user again to trust a changed hook, so a good one must stay as it is.
    Intentionally retained redundant broken slots (such as an async broken slot kept
    before a user handler to preserve its approval index when a verified synchronous
    handler already covers the event) do not trigger a refresh loop.
    """
    if os.name != "nt":
        return False
    try:
        document = _load_document(hooks_path)
    except (OSError, ValueError):
        return False
    hooks_map = document.get("hooks")
    if not isinstance(hooks_map, dict):
        return False
    return any(
        _event_actionable_fault(event, groups, is_windows=True, env=env, cwd=cwd) is not None
        for event, groups in hooks_map.items()
    )


def install_hooks(target: str = "global") -> Path:
    """Write hooks.json using the active public Codex configuration."""
    return _install_hooks(target)


def _copy_of_invalid(hooks_path: Path) -> Path:
    """Copy a file that Codex cannot read before TokenPak writes a correct one."""
    copies = (hooks_path.with_name(f"hooks.json.invalid{n or ''}") for n in count())
    copy = next(path for path in copies if not os.path.lexists(path))
    shutil.copy2(hooks_path, copy)
    return copy


def _install_hooks(
    target: str = "global", *, codex_home: Path | None = None, only_broken: bool = False
) -> Path:
    """Write hooks.json to the appropriate Codex config directory.

    Args:
        target: ``"global"`` for ``$CODEX_HOME/hooks.json``, or a repo path
                for ``<repo>/.codex/hooks.json``.
        codex_home: Internal explicit selected Codex home for a global install.
        only_broken: Replace only the tokenpak entries that this computer cannot start.

    Returns:
        Path to the written hooks.json file.

    Existing non-tokenpak hooks are preserved; tokenpak entries are
    replaced idempotently. If the file is not valid JSON, a copy of it stays.
    """
    if target == "global":
        hooks_dir = _selected_codex_home(codex_home)
    else:
        hooks_dir = Path(target) / ".codex"

    hooks_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = hooks_dir / "hooks.json"
    _files.clear(hooks_path)

    new_hooks = generate_hooks_json()

    before = None
    if hooks_path.exists():
        content = _files.read_bytes(hooks_path)
        try:
            before = _decode(content)
            loaded: object = json.loads(before.removeprefix("\ufeff"))
            if not isinstance(loaded, dict):
                raise TypeError("hooks.json root must be an object")
            mixed_handlers = _mixed_ownership_handlers(loaded)
            if mixed_handlers:
                print(
                    f"tokenpak: preserving {len(mixed_handlers)} mixed-ownership hook(s) in "
                    f"{hooks_path} untouched (`command` and `commandWindows` have mixed user/"
                    "TokenPak ownership); review and clean manually so hooks.json stays valid "
                    "for Codex.",
                    file=sys.stderr,
                )
            merged = _merge_hooks(cast(dict[str, object], loaded), new_hooks, only_broken)
        except (KeyError, RecursionError, TypeError, ValueError):
            copy = _copy_of_invalid(hooks_path)
            print(f"tokenpak: hooks.json was not valid. A copy is in {copy}", file=sys.stderr)
            merged = new_hooks
    else:
        merged = new_hooks

    text = json.dumps(merged, indent=2) + "\n"
    if before is None or text != _files.plain_text(before):
        if before is not None and merged is not new_hooks and _rewrite_problem(before):
            copy = _copy_of_invalid(hooks_path)
            print(
                "tokenpak: hooks.json has a name twice, or a number that is too large. Not all of "
                f"it can stay. A copy is in {copy}",
                file=sys.stderr,
            )
        # Codex does not accept a byte order mark in this file.
        _files.write_text(hooks_path, text, keep_mark=False)
    return hooks_path


def _canonical_event_name(event: str) -> str | None:
    if event in CANONICAL_HOOK_EVENTS:
        return event
    low = event.strip().lower()
    for canon in CANONICAL_HOOK_EVENTS:
        if canon.lower() == low:
            return canon
    return None


_MATCHER_EVENTS = frozenset({"SessionStart", "PreToolUse", "PostToolUse"})


def _is_unconditional_group(group: Mapping[str, object], canonical_event: str | None) -> bool:
    """Return True iff *group* matches every occurrence of *canonical_event* unconditionally."""
    if canonical_event is not None and canonical_event not in _MATCHER_EVENTS:
        return True
    matcher = group.get("matcher")
    return matcher is None or matcher in ("", "*")


def _event_has_verified_current_platform_coverage(
    event: str,
    groups: list[object],
    *,
    is_windows: bool,
    require_event_match: bool = True,
) -> bool:
    """Return True iff ANY synchronous, unconditional command handler in *groups* is `verified`.

    Excludes non-command handlers (``type != "command"``), asynchronous handlers
    (``async: true``), and restricted-matcher groups on matcher-capable events.
    """
    canon_ev = _canonical_event_name(event) if require_event_match else None
    canon_for_matcher = _canonical_event_name(event)
    for grp in groups:
        if not isinstance(grp, dict) or not isinstance(grp.get("hooks", []), list):
            continue
        if not _is_unconditional_group(grp, canon_for_matcher):
            continue
        for h_item in grp.get("hooks", []):
            if not isinstance(h_item, dict) or not _is_command_handler(h_item):
                continue
            if h_item.get("async") is True:
                continue
            eff_cmd = _command(h_item)
            if not eff_cmd or not is_tokenpak_hook_command(eff_cmd, windows=is_windows):
                continue
            status, _ = assess_hook_startability(
                eff_cmd,
                windows=is_windows,
                require_current_python=False,
                expected_event=canon_ev,
            )
            if status == "verified":
                return True
    return False


def _make_platform_only_sync_replacement(replacement: HookEntry, *, is_windows: bool) -> HookEntry:
    """Build a strictly synchronous replacement active ONLY on the current platform (R18-B3)."""
    base: HookEntry = {
        k: v
        for k, v in replacement.items()
        if k not in ("commandWindows", "command_windows", "async")
    }
    if is_windows:
        base["command"] = ""
        base["commandWindows"] = replacement["command"]
        return base
    base["commandWindows"] = " "
    return base


_OtherPlatformKey = tuple[tuple[str, str], bool, bool, bool, str]


def _other_cmd_key(cmd: str) -> str:
    """Normalized comparison key for opposite-platform deduplication (R31-N3).

    Emission paths keep verbatim command text (preserving Codex approval hashes, R30-N1);
    deduplication compares trimmed text so trailing-whitespace variants do not execute twice.
    """
    return cmd.strip()


def _is_other_platform_covered(
    covered_keys: set[_OtherPlatformKey] | list[tuple[tuple[int, int], _OtherPlatformKey]] | None,
    *,
    m_key: tuple[str, str] | None,
    is_uncond: bool,
    is_sync: bool,
    is_blocking: bool,
    cmd: str,
    cand_slot: tuple[int, int] | None = None,
    user_mixed_slots: set[tuple[int, int]] | None = None,
) -> bool:
    """Return True iff *covered_keys* contains a semantically covering sibling for *cmd* (R27-N1).

    When *covered_keys* carries slot coordinates alongside each key, enforces R32-B1 user-hook
    precedence so a later retained blocking handler behind a user hook never suppresses an
    earlier blocking handler on the opposite platform (guaranteeing single-pass idempotency).
    """
    cmd_key = _other_cmd_key(cmd)
    if not covered_keys or m_key is None or not cmd_key:
        return False
    for item in covered_keys:
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], tuple):
            c_slot, key_tuple = item
            if (
                is_blocking
                and cand_slot is not None
                and user_mixed_slots
                and c_slot > cand_slot
                and any(cand_slot < u < c_slot for u in user_mixed_slots)
            ):
                continue
            c_mkey, c_uncond, c_sync, c_blocking, c_cmd = key_tuple
        else:
            c_mkey, c_uncond, c_sync, c_blocking, c_cmd = item  # type: ignore[misc]
        if _other_cmd_key(c_cmd) == cmd_key and sibling_semantically_covers(
            cand_mkey=m_key,
            cand_is_uncond=is_uncond,
            cand_is_sync=is_sync,
            cand_is_blocking=is_blocking,
            other_mkey=c_mkey,
            other_is_uncond=c_uncond,
            other_is_sync=c_sync,
            other_is_blocking=c_blocking,
            require_failure_policy=True,
        ):
            return True
    return False


def _is_strictly_dominated_by_future(
    planned_future: list[tuple[tuple[int, int], _OtherPlatformKey]] | None,
    *,
    cand_slot: tuple[int, int] | None,
    m_key: tuple[str, str] | None,
    is_uncond: bool,
    is_sync: bool,
    is_blocking: bool,
    cmd: str,
    user_mixed_slots: set[tuple[int, int]] | None = None,
) -> bool:
    """Return True iff another planned slot will emit a strictly stronger covering handler (R28-B3).

    Uses a strict partial order on ``(is_blocking, is_uncond)`` so opposite-platform
    deduplication is order-independent and single-pass idempotent across ``[continue, block]``
    vs ``[block, continue]`` and restricted vs unconditional orderings without cycles.
    R32-B1: Never suppress an earlier blocking handler in favor of a later handler when a
    user/mixed hook sits strictly between them.
    """
    cmd_key = _other_cmd_key(cmd)
    if not planned_future or m_key is None or not cmd_key:
        return False
    for f_slot, (f_mkey, f_uncond, f_sync, f_blocking, f_cmd) in planned_future:
        if f_slot == cand_slot or _other_cmd_key(f_cmd) != cmd_key:
            continue
        if (
            is_blocking
            and cand_slot is not None
            and user_mixed_slots
            and f_slot > cand_slot
            and any(cand_slot < u < f_slot for u in user_mixed_slots)
        ):
            continue
        is_strictly_stronger = (f_blocking and not is_blocking) or (
            f_uncond and not is_uncond and (f_blocking or not is_blocking)
        )
        if not is_strictly_stronger:
            continue
        if sibling_semantically_covers(
            cand_mkey=m_key,
            cand_is_uncond=is_uncond,
            cand_is_sync=is_sync,
            cand_is_blocking=is_blocking,
            other_mkey=f_mkey,
            other_is_uncond=f_uncond,
            other_is_sync=f_sync,
            other_is_blocking=f_blocking,
            require_failure_policy=True,
        ):
            return True
    return False


def _is_valid_other_platform_tpk_cmd(cmd: str, *, is_windows: bool, canon_ev: str | None) -> bool:
    """Return True iff *cmd* is a valid, non-fatal TokenPak command for the opposite OS (R29-N2)."""
    if not cmd:
        return False
    if not is_windows:
        return (
            is_tokenpak_hook_command(cmd, windows=True)
            and (canon_ev is None or extract_tokenpak_hook_event(cmd, windows=True) == canon_ev)
            and has_valid_windows_powershell_syntax(cmd)
            and not looks_posix_only_command(cmd)
            and not is_tokenpak_bash_hook_command(cmd, windows=True)
            and not has_fatal_python_hook_syntax_or_options(cmd, windows=True)
        )
    return (
        is_tokenpak_hook_command(cmd, windows=False)
        and (canon_ev is None or extract_tokenpak_hook_event(cmd, windows=False) == canon_ev)
        and not looks_windows_only_command(cmd)
        and not cmd.lstrip().startswith("&")
        and not has_fatal_python_hook_syntax_or_options(cmd, windows=False)
    )


def _has_valid_covering_other_tpk_sibling(
    covered_keys: set[_OtherPlatformKey] | list[tuple[tuple[int, int], _OtherPlatformKey]] | None,
    planned_future: list[tuple[tuple[int, int], _OtherPlatformKey]] | None,
    *,
    is_windows: bool,
    canon_ev: str | None,
    cand_slot: tuple[int, int] | None,
    m_key: tuple[str, str] | None,
    is_uncond: bool,
    is_sync: bool,
) -> bool:
    """Return True iff a sibling provides valid opposite-platform TokenPak coverage (R29-N2)."""
    if m_key is None:
        return False
    candidates: list[_OtherPlatformKey] = []
    if covered_keys:
        for item in covered_keys:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], tuple):
                c_slot, key_tuple = item
                if c_slot != cand_slot:
                    candidates.append(key_tuple)
            else:
                candidates.append(item)  # type: ignore[arg-type]
    if planned_future:
        candidates.extend(key for f_slot, key in planned_future if f_slot != cand_slot)
    for c_mkey, c_uncond, c_sync, c_blocking, c_cmd in candidates:
        if not sibling_semantically_covers(
            cand_mkey=m_key,
            cand_is_uncond=is_uncond,
            cand_is_sync=is_sync,
            cand_is_blocking=False,
            other_mkey=c_mkey,
            other_is_uncond=c_uncond,
            other_is_sync=c_sync,
            other_is_blocking=c_blocking,
            require_failure_policy=False,
        ):
            continue
        if _is_valid_other_platform_tpk_cmd(c_cmd, is_windows=is_windows, canon_ev=canon_ev):
            return True
    return False


_DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT = 2500


def _normalized_active_approval_tuple(
    handler: Mapping[str, object],
    *,
    effective_cmd: str,
    canon_ev: str | None,
) -> tuple[object, ...]:
    """Return Codex 0.180.0's exact normalized approval-identity tuple for *handler*.

    Matches ``tokenpak.harnesses.codex._hash_for_handler()`` across every hashed field
    (``command``, ``async``, ``timeout``, ``statusMessage``, ``onFailure``,
    ``includeWorkspaceRoots``, and ``additionalContextLimit``) so canonical selection
    and approval-anchor tracking never overlook approval-relevant metadata (R34-B3).
    """
    raw_to = handler.get("timeout")
    timeout_sec = (
        max(1, int(raw_to)) if isinstance(raw_to, int) and not isinstance(raw_to, bool) else 600
    )
    status_msg = (
        handler.get("statusMessage") if isinstance(handler.get("statusMessage"), str) else None
    )
    on_failure = handler.get("onFailure") if isinstance(handler.get("onFailure"), str) else None
    is_async = bool(handler.get("async", False))
    include_roots = bool(handler.get("includeWorkspaceRoots", False))
    raw_lim = handler.get("additionalContextLimit")
    ctx_lim = (
        int(raw_lim)
        if canon_ev != "Stop"
        and isinstance(raw_lim, int)
        and not isinstance(raw_lim, bool)
        and int(raw_lim) != _DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT
        else None
    )
    return (
        effective_cmd,
        is_async,
        timeout_sec,
        status_msg,
        on_failure,
        include_roots,
        ctx_lim,
    )


def _replacement_in_original_slot(
    original: Mapping[str, object],
    replacement: HookEntry,
    *,
    keep_other_in_slot: bool,
    force_blocking: bool = False,
) -> HookEntry:
    """Build the updated handler dict for *original*.

    - When *keep_other_in_slot* is True (the opposite-platform command from *original*
      stays active in this same slot), preserve ALL execution and approval-relevant
      metadata from *original* (``timeout``, ``statusMessage``, ``onFailure``,
      ``includeWorkspaceRoots``, ``additionalContextLimit``, etc.) so Codex's
      ``_hash_for_handler()`` on the preserved opposite platform is unchanged (R29-B2).
    - Otherwise, start from *replacement* defaults and preserve ``onFailure: "block"``
      when *original* or a superseded equivalent candidate required blocking (R28-B1, R29-B1).
    """
    if keep_other_in_slot:
        preserved: HookEntry = {}
        placed_cmd = False
        for k, v in original.items():
            if k in ("commandWindows", "command_windows"):
                continue
            if k == "command":
                preserved["command"] = replacement["command"]
                placed_cmd = True
            else:
                preserved[k] = v
        if "type" not in preserved:
            preserved = {"type": replacement.get("type", "command"), **preserved}
        if not placed_cmd:
            preserved["command"] = replacement["command"]
        if force_blocking and not is_blocking_failure_handler(original):
            preserved["onFailure"] = "block"
        return preserved
    updated = dict(replacement)
    if force_blocking or is_blocking_failure_handler(original):
        updated["onFailure"] = "block"
    return updated


def _apply_replacement_preserving_overrides(
    original: Mapping[str, object],
    replacement: HookEntry,
    *,
    is_windows: bool,
    canon_ev: str | None = None,
    covered_other_keys: set[_OtherPlatformKey]
    | list[tuple[tuple[int, int], _OtherPlatformKey]]
    | None = None,
    future_other_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] | None = None,
    cand_slot: tuple[int, int] | None = None,
    matcher_key: tuple[str, str] | None = None,
    is_uncond: bool = False,
    force_blocking: bool = False,
    user_mixed_slots: set[tuple[int, int]] | None = None,
    orig_is_verified: bool = False,
    force_opt_out_other: bool = False,
) -> tuple[HookEntry, HookEntry | None]:
    """Apply *replacement* while preserving explicit and implicit opposite-platform coverage.

    Returns ``(in_place_entry, extra_sync_entry)``:
    - Never degrades a generated synchronous replacement into ``async: true`` (R18-B3)
      and never mutates an opposite-platform handler's approval hash when a different
      collapsed candidate raises the active platform to ``onFailure: "block"`` (R29-B1/B2).
    - For synchronous ``onFailure: "block"`` handlers (R28-B1) and any handler retaining
      an active opposite-platform command in-place (R29-B2), preserves ALL original
      execution and approval metadata (``timeout``, ``statusMessage``, ``onFailure``,
      ``includeWorkspaceRoots``, ``additionalContextLimit``) in the original slot!
    - Applies semantic ``covered_other_keys``, strictly-stronger ``future_other_keys``,
      and dedicated opposite-platform opt-out (R29-N2) consistently across full and
      broken-only merge modes.
    """
    orig_is_sync = original.get("async") is not True
    orig_is_async = original.get("async") is True
    orig_is_blocking = is_blocking_failure_handler(original)
    effective_blocking = orig_is_blocking or force_blocking
    # R34-B1: When disabling a redundant opposite-platform command on a synchronous
    # verified active handler whose command ALREADY matches `replacement["command"]`,
    # preserve its active approval-relevant metadata (`includeWorkspaceRoots`,
    # `additionalContextLimit`, `timeout`, `statusMessage`, etc.) across both Pass 1 and
    # Pass 2 so both the earlier opposite-platform slot and this verified active slot stay
    # APPROVED while remaining strictly 1-pass idempotent even when refreshing a different
    # command!
    preserve_verified_active_meta = (
        orig_is_sync
        and orig_is_verified
        and _command(original) == str(replacement.get("command") or "")
    )
    must_split_for_policy = orig_is_async or (force_blocking and not orig_is_blocking)
    active_split_rep: HookEntry = (
        {**replacement, "onFailure": "block"} if effective_blocking else dict(replacement)
    )

    def _is_covered(cmd: str) -> bool:
        return _is_other_platform_covered(
            covered_other_keys,
            m_key=matcher_key,
            is_uncond=is_uncond,
            is_sync=orig_is_sync,
            is_blocking=orig_is_blocking,
            cmd=cmd,
            cand_slot=cand_slot,
            user_mixed_slots=user_mixed_slots,
        ) or _is_strictly_dominated_by_future(
            future_other_keys,
            cand_slot=cand_slot,
            m_key=matcher_key,
            is_uncond=is_uncond,
            is_sync=orig_is_sync,
            is_blocking=orig_is_blocking,
            cmd=cmd,
            user_mixed_slots=user_mixed_slots,
        )

    emitted_is_sync = replacement.get("async") is not True
    # R30-N2 / R31-N2: When promoting an async handler to a sync replacement, check sibling
    # opposite-platform coverage against BOTH the emitted sync mode AND the original async
    # mode so healthy sync OR async opposite-platform siblings both prevent fallback leaks.
    has_other_tpk_sib = _has_valid_covering_other_tpk_sibling(
        covered_other_keys,
        future_other_keys,
        is_windows=is_windows,
        canon_ev=canon_ev,
        cand_slot=cand_slot,
        m_key=matcher_key,
        is_uncond=is_uncond,
        is_sync=emitted_is_sync,
    ) or (
        not orig_is_sync
        and _has_valid_covering_other_tpk_sibling(
            covered_other_keys,
            future_other_keys,
            is_windows=is_windows,
            canon_ev=canon_ev,
            cand_slot=cand_slot,
            m_key=matcher_key,
            is_uncond=is_uncond,
            is_sync=False,
        )
    )

    if not is_windows:
        has_non_null_win_key = False
        for win_key in ("commandWindows", "command_windows"):
            if win_key in original and original[win_key] is not None:
                has_non_null_win_key = True
        if has_non_null_win_key:
            explicit_win_cmd = _handler_other_platform_command(
                original, is_windows=False, canon_ev=canon_ev
            )
            if explicit_win_cmd:
                if _is_covered(explicit_win_cmd):
                    updated = _replacement_in_original_slot(
                        original,
                        replacement,
                        keep_other_in_slot=preserve_verified_active_meta,
                        force_blocking=effective_blocking,
                    )
                    updated.pop("command_windows", None)
                    updated["commandWindows"] = " "
                    return updated, None
                if must_split_for_policy:
                    return (
                        _preserve_for_other_platform_only(
                            original, is_windows=False, other_cmd=explicit_win_cmd
                        ),
                        _make_platform_only_sync_replacement(active_split_rep, is_windows=False),
                    )
                updated = _replacement_in_original_slot(
                    original, replacement, keep_other_in_slot=True
                )
                for win_key in ("commandWindows", "command_windows"):
                    if win_key in original:
                        updated[win_key] = original[win_key]
                return updated, None
            updated = _replacement_in_original_slot(
                original,
                replacement,
                keep_other_in_slot=preserve_verified_active_meta,
                force_blocking=effective_blocking,
            )
            if has_other_tpk_sib or force_opt_out_other:
                updated.pop("command_windows", None)
                updated["commandWindows"] = " "
            else:
                for win_key in ("commandWindows", "command_windows"):
                    if win_key in original:
                        updated[win_key] = original[win_key]
            return updated, None
        implicit_win_cmd = _handler_other_platform_command(
            original, is_windows=False, canon_ev=canon_ev
        )
        # R32-N3: Retain RAW exact equality for same-slot preservation (and always enter
        # preservation when `must_split_for_policy` applies, e.g. async original!) so
        # trailing whitespace differences never mutate the opposite-platform hash or drop
        # opposite-platform `async: true`.
        if implicit_win_cmd and (
            implicit_win_cmd != str(replacement.get("command") or "")
            or has_other_tpk_sib
            or must_split_for_policy
        ):
            if _is_covered(implicit_win_cmd):
                updated = _replacement_in_original_slot(
                    original,
                    replacement,
                    keep_other_in_slot=preserve_verified_active_meta,
                    force_blocking=effective_blocking,
                )
                updated.pop("command_windows", None)
                updated["commandWindows"] = " "
                return updated, None
            if must_split_for_policy:
                return (
                    _preserve_for_other_platform_only(
                        original, is_windows=False, other_cmd=implicit_win_cmd
                    ),
                    _make_platform_only_sync_replacement(active_split_rep, is_windows=False),
                )
            updated = _replacement_in_original_slot(original, replacement, keep_other_in_slot=True)
            updated["commandWindows"] = implicit_win_cmd
            return updated, None
        updated = _replacement_in_original_slot(
            original,
            replacement,
            keep_other_in_slot=preserve_verified_active_meta,
            force_blocking=effective_blocking,
        )
        if has_other_tpk_sib or force_opt_out_other:
            updated.pop("command_windows", None)
            updated["commandWindows"] = " "
        else:
            for win_key in ("commandWindows", "command_windows"):
                if win_key in original:
                    updated[win_key] = original[win_key]
        return updated, None

    active_win_keys = [
        k
        for k in ("commandWindows", "command_windows")
        if k in original and original[k] is not None
    ]
    if len(active_win_keys) == 1 and isinstance(original.get("command"), str):
        win_key = active_win_keys[0]
        explicit_posix_cmd = _handler_other_platform_command(
            original, is_windows=True, canon_ev=canon_ev
        )
        if explicit_posix_cmd:
            if _is_covered(explicit_posix_cmd):
                updated = _replacement_in_original_slot(
                    original,
                    replacement,
                    keep_other_in_slot=preserve_verified_active_meta,
                    force_blocking=effective_blocking,
                )
                updated["command"] = ""
                updated[win_key] = replacement["command"]
                return updated, None
            if must_split_for_policy:
                return (
                    _preserve_for_other_platform_only(
                        original, is_windows=True, other_cmd=explicit_posix_cmd
                    ),
                    _make_platform_only_sync_replacement(active_split_rep, is_windows=True),
                )
            updated = _replacement_in_original_slot(original, replacement, keep_other_in_slot=True)
            updated["command"] = original["command"]
            updated[win_key] = replacement["command"]
            return updated, None
        updated = _replacement_in_original_slot(
            original,
            replacement,
            keep_other_in_slot=preserve_verified_active_meta,
            force_blocking=effective_blocking,
        )
        updated["command"] = (
            "" if (has_other_tpk_sib or force_opt_out_other) else original["command"]
        )
        updated[win_key] = replacement["command"]
        return updated, None
    if not active_win_keys:
        implicit_posix_cmd = _handler_other_platform_command(
            original, is_windows=True, canon_ev=canon_ev
        )
        # R32-N3: Retain RAW exact equality for same-slot preservation (and always enter
        # preservation when `must_split_for_policy` applies).
        if implicit_posix_cmd and (
            implicit_posix_cmd != str(replacement.get("command") or "")
            or has_other_tpk_sib
            or must_split_for_policy
        ):
            if _is_covered(implicit_posix_cmd):
                updated = _replacement_in_original_slot(
                    original,
                    replacement,
                    keep_other_in_slot=preserve_verified_active_meta,
                    force_blocking=effective_blocking,
                )
                updated.pop("command_windows", None)
                updated["command"] = ""
                updated["commandWindows"] = replacement["command"]
                return updated, None
            if must_split_for_policy:
                return (
                    _preserve_for_other_platform_only(
                        original, is_windows=True, other_cmd=implicit_posix_cmd
                    ),
                    _make_platform_only_sync_replacement(active_split_rep, is_windows=True),
                )
            updated = _replacement_in_original_slot(original, replacement, keep_other_in_slot=True)
            updated["command"] = implicit_posix_cmd
            updated["commandWindows"] = replacement["command"]
            return updated, None
    updated = _replacement_in_original_slot(
        original,
        replacement,
        keep_other_in_slot=preserve_verified_active_meta,
        force_blocking=effective_blocking,
    )
    if has_other_tpk_sib or force_opt_out_other:
        updated.pop("command_windows", None)
        updated["command"] = ""
        updated["commandWindows"] = replacement["command"]
    return updated, None


def _group_matcher_key(group: Mapping[str, object]) -> tuple[str, str]:
    raw = group.get("matcher")
    return (type(raw).__name__, str(raw))


def _handler_has_posix_command(handler: Mapping[str, object]) -> bool:
    raw = handler.get("command")
    return isinstance(raw, str) and bool(raw.strip())


def _handler_has_explicit_active_windows_override(handler: Mapping[str, object]) -> bool:
    if is_explicitly_disabled_on_windows(handler, is_windows=True):
        return False
    for key in ("commandWindows", "command_windows"):
        raw = handler.get(key)
        if isinstance(raw, str) and raw.strip():
            return True
    return False


_looks_windows_only_command = looks_windows_only_command
_handler_other_platform_command = handler_other_platform_command


def _disabled_placeholder(handler: Mapping[str, object]) -> HookEntry:
    """Disable both POSIX and Windows execution in place to preserve a later user's index."""
    placeholder: HookEntry = {
        k: v for k, v in handler.items() if k not in ("commandWindows", "command_windows")
    }
    placeholder["command"] = ""
    placeholder["commandWindows"] = " "
    return placeholder


def _preserve_for_other_platform_only(
    handler: Mapping[str, object],
    *,
    is_windows: bool,
    other_cmd: str,
) -> HookEntry:
    """Retain *handler*'s opposite-platform coverage while disabling current-platform execution.

    Prevents duplicate execution or stale fallback exposure on the active platform (R14-B2)
    while keeping Codex-valid schema (every ``type == "command"`` handler keeps a string
    ``command`` field and never sets duplicate Windows override aliases):
    - On Windows merge (``is_windows=True``): preserves POSIX ``command`` and sets
      ``"commandWindows": " "`` (dropping any ``command_windows`` alias).
    - On POSIX merge (``is_windows=False``): sets ``"command": ""`` and stores the
      Windows command in ``"commandWindows"`` (or existing ``"command_windows"`` key).
    """
    preserved: HookEntry = {
        k: v for k, v in handler.items() if k not in ("commandWindows", "command_windows")
    }
    if is_windows:
        preserved["command"] = other_cmd
        preserved["commandWindows"] = " "
        return preserved
    win_key = "command_windows" if "command_windows" in handler else "commandWindows"
    preserved["command"] = ""
    preserved[win_key] = other_cmd
    return preserved


def _preserve_for_current_platform_only(
    handler: Mapping[str, object],
    *,
    is_windows: bool,
) -> HookEntry:
    """Retain *handler*'s unique current-platform command while disabling opposite-platform execution (R22-N1)."""
    preserved: HookEntry = {
        k: v for k, v in handler.items() if k not in ("commandWindows", "command_windows")
    }
    if not is_windows:
        win_key = "command_windows" if "command_windows" in handler else "commandWindows"
        preserved[win_key] = " "
        return preserved
    _, eff_win = select_codex_effective_command(handler, is_windows=True)
    win_key = (
        "command_windows"
        if "command_windows" in handler and handler.get("command_windows") is not None
        else "commandWindows"
    )
    preserved["command"] = ""
    preserved[win_key] = eff_win
    return preserved


def _event_fault_diagnostics(
    event: str,
    groups: object,
    *,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(repairable_fault_reason, blocking_manual_fault_reason)`` for *event*.

    Delegates directly to :func:`classify_event_tokenpak_faults` so companion ``doctor``,
    ``_needs_windows_hook_refresh()``, launchers, and harness ``doctor`` agree 100%.
    """
    repairable, blocking_manual = classify_event_tokenpak_faults(
        event,
        groups,
        is_windows=is_windows,
        env=env,
        cwd=cwd,
        require_canonical_event=False,
    )
    rep_msg = repairable[0][2] if repairable else None
    blk_msg = blocking_manual[0][2] if blocking_manual else None
    return rep_msg, blk_msg


def _event_actionable_fault(
    event: str,
    groups: object,
    *,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> str | None:
    """Return the first auto-repairable fault reason for *event*, or ``None``."""
    rep_msg, _ = _event_fault_diagnostics(event, groups, is_windows=is_windows, env=env, cwd=cwd)
    return rep_msg


def _merge_hooks(
    existing: dict[str, object], new: HooksDocument, only_broken: bool = False
) -> HooksDocument:
    """Merge tokenpak hooks into existing hooks.json without clobbering.

    Codex stores the user's trust in a hook under its position in the file.
    So everything that is not ours, and each place of a tokenpak hook, stays.
    With *only_broken*, a tokenpak hook that works stays too, and no event is added.

    Codex refuses a file with other keys than ``description`` and ``hooks``. The legacy pre-v1 shape that we previously wrote is discarded: Codex
    never ran those entries.
    """
    old = existing.get("hooks")
    mixed_events = {event for event, _, _ in _mixed_ownership_handlers(existing)}
    disabled_events: set[str] = set()
    events_with_dedicated_windows: set[str] = set()
    is_uninstall = not bool(new.get("hooks"))
    is_windows = os.name == "nt"
    merged: dict[str, list[HookGroup]] = {}
    for event, groups in old.items() if isinstance(old, dict) else ():
        if not isinstance(groups, list):
            continue
        ours = new["hooks"].get(event)
        replacement = cast("list[HookEntry]", ours[0]["hooks"])[0] if ours else None
        canon_ev = _canonical_event_name(event)
        is_mixed_event = event in mixed_events

        valid_groups: list[tuple[int, dict[str, object]]] = [
            (g_idx, grp)
            for g_idx, grp in enumerate(groups)
            if isinstance(grp, dict) and isinstance(grp.get("hooks", []), list)
        ]

        # Pass 1: Pre-scan all groups in *event* so companion merge applies the same
        # coverage and candidate-priority policy as surgical repair:
        #   priority 0: synchronous + unconditional
        #   priority 1: synchronous + restricted matcher (tracked per distinct matcher)
        #   priority 2: asynchronous (`async: true`)
        # Track per-group and per-matcher verified coverage separately from event-wide
        # unconditional coverage (so distinct restricted matchers like `^shell_command$`
        # and `^apply_patch$` do not suppress or drop each other), record standalone
        # explicit Windows opt-out so full merge never bypasses it on append, and track
        # the last non-pure handler index in each group so unrelated user handler indices
        # are NEVER shifted when a later replacement candidate is selected.
        handler_meta: dict[tuple[int, int], tuple[str, str | None, int]] = {}
        group_matcher_keys: dict[int, tuple[str, str]] = {}
        group_last_non_pure_idx: dict[int, int] = {}
        event_has_verified_uncond = False
        event_has_verified_uncond_blocking = False
        event_has_verified_any = False
        verified_sync_groups: set[int] = set()
        verified_any_groups: set[int] = set()
        verified_sync_matchers: set[tuple[str, str]] = set()
        verified_sync_blocking_matchers: set[tuple[str, str]] = set()

        for g_idx, grp in valid_groups:
            is_uncond = _is_unconditional_group(grp, canon_ev)
            m_key = _group_matcher_key(grp)
            group_matcher_keys[g_idx] = m_key
            last_non_pure = -1
            for h_idx, handler in enumerate(grp.get("hooks", [])):
                if not isinstance(handler, dict):
                    continue
                if not _is_command_handler(handler):
                    handler_meta[(g_idx, h_idx)] = ("user", None, 2)
                    last_non_pure = h_idx
                    continue
                posix_owned, has_user_posix, owned_win_keys, user_win_keys = (
                    _handler_field_ownership(handler)
                )
                has_any_owned = posix_owned or bool(owned_win_keys)
                has_any_user = has_user_posix or bool(user_win_keys)
                if not has_any_owned:
                    if not has_any_user:
                        handler_meta[(g_idx, h_idx)] = ("disabled", None, 2)
                    else:
                        handler_meta[(g_idx, h_idx)] = ("user", None, 2)
                    last_non_pure = h_idx
                    continue

                is_sync = handler.get("async") is not True
                priority = 0 if (is_sync and is_uncond) else (1 if is_sync else 2)

                if has_any_user:
                    # Mixed-platform ownership: Codex 0.180.0 requires `command: String` on
                    # every `type == "command"` handler and discards the entire hooks.json on
                    # schema error. Leave mixed-ownership handlers completely untouched across
                    # full merge, broken-only merge, and uninstall, surfacing manual review.
                    last_non_pure = h_idx
                    eff_cmd = _command(handler)
                    st: str | None = None
                    if (
                        not is_uninstall
                        and eff_cmd
                        and is_tokenpak_hook_command(eff_cmd, windows=is_windows)
                    ):
                        st, _ = assess_hook_startability(
                            eff_cmd,
                            windows=is_windows,
                            require_current_python=False,
                            expected_event=canon_ev,
                        )
                        if st == "verified":
                            verified_any_groups.add(g_idx)
                            event_has_verified_any = True
                            if is_sync:
                                verified_sync_groups.add(g_idx)
                                is_blk = is_blocking_failure_handler(handler)
                                if is_uncond:
                                    event_has_verified_uncond = True
                                    if is_blk:
                                        event_has_verified_uncond_blocking = True
                                else:
                                    verified_sync_matchers.add(m_key)
                                    if is_blk:
                                        verified_sync_blocking_matchers.add(m_key)
                    handler_meta[(g_idx, h_idx)] = ("mixed", st, priority)
                    continue

                # Explicit Windows opt-out (`commandWindows: ""` / `" "` or duplicate aliases):
                # preserve untouched across both merge modes and skip final append.
                if not is_uninstall and is_explicitly_disabled_on_windows(
                    handler, is_windows=is_windows
                ):
                    disabled_events.add(event)
                    last_non_pure = h_idx
                    handler_meta[(g_idx, h_idx)] = ("disabled", None, priority)
                    continue

                # Windows-only TokenPak handler encountered during POSIX merge (empty POSIX
                # `command` + active `commandWindows`/`command_windows`): preserve untouched
                # so POSIX merge never destroys dedicated Windows coverage!
                if (
                    not is_uninstall
                    and not is_windows
                    and not _handler_has_posix_command(handler)
                    and _handler_has_explicit_active_windows_override(handler)
                ):
                    events_with_dedicated_windows.add(event)
                    last_non_pure = h_idx
                    handler_meta[(g_idx, h_idx)] = ("other_platform", None, priority)
                    continue

                if is_uninstall:
                    handler_meta[(g_idx, h_idx)] = ("pure", None, priority)
                    continue

                command = _command(handler)
                st, _ = assess_hook_startability(
                    command,
                    windows=is_windows,
                    require_current_python=False,
                    expected_event=canon_ev,
                )
                if st == "verified":
                    verified_any_groups.add(g_idx)
                    event_has_verified_any = True
                    if is_sync:
                        verified_sync_groups.add(g_idx)
                        is_blk = is_blocking_failure_handler(handler)
                        if is_uncond:
                            event_has_verified_uncond = True
                            if is_blk:
                                event_has_verified_uncond_blocking = True
                        else:
                            verified_sync_matchers.add(m_key)
                            if is_blk:
                                verified_sync_blocking_matchers.add(m_key)
                handler_meta[(g_idx, h_idx)] = ("pure", st, priority)
            group_last_non_pure_idx[g_idx] = last_non_pure

        # Select pure TokenPak slot(s) to receive *replacement*:
        # - Priority 0 (sync+unconditional): at most ONE slot covers the whole event.
        # - Priority 1 (sync+restricted, when no priority-0 coverage/candidate exists):
        #   at most ONE slot PER DISTINCT MATCHER so distinct restricted matchers (e.g.
        #   `^shell_command$` and `^apply_patch$`) never drop or suppress each other,
        #   while same-matcher siblings still deduplicate to 1. Only synchronous verified
        #   handlers suppress synchronous repair (async handlers do not!).
        # - Priority 2 (async, only when no priority 0/1 coverage or candidates exist):
        #   at most ONE slot.
        # R29-B1: Among equal-status equivalent synchronous candidates, prefer
        # `onFailure: "block"` over `"continue"`/default so active blocking protection is
        # strictly order-independent across `[continue, block]` and `[block, continue]`.
        valid_groups_by_idx: dict[int, dict[str, object]] = dict(valid_groups)

        def _slot_is_blocking(slot: tuple[int, int]) -> bool:
            sg, sh = slot
            hooks_list = valid_groups_by_idx[sg].get("hooks")
            if isinstance(hooks_list, list) and sh < len(hooks_list):
                entry = hooks_list[sh]
                return isinstance(entry, dict) and is_blocking_failure_handler(entry)
            return False

        def _slot_canonical_rank(slot: tuple[int, int]) -> int:
            """Two-tier canonical active-declaration preference (R33-B1, R34-B3, R35-B1, R35-B3).

            - ``0``: Exact normalized Codex approval-identity match against *replacement*
              (keeps ``R34-B3``: exact canonical at ``0:0`` beats canonical + extra metadata).
            - ``1``: Synchronous verified handler whose effective active command already
              matches ``replacement["command"]`` (keeps ``R35-B1``: verified matching command
              with preservable metadata stays APPROVED over an unrelated verified alternative).
            - ``2``: Any other candidate.
            """
            if replacement is None:
                return 2
            sg, sh = slot
            hooks_list = valid_groups_by_idx[sg].get("hooks")
            if not isinstance(hooks_list, list) or sh >= len(hooks_list):
                return 2
            entry = hooks_list[sh]
            if not isinstance(entry, dict):
                return 2
            rep_cmd = str(replacement.get("command") or "")
            eff_cmd = _command(entry)
            expected_rep: HookEntry = (
                {**replacement, "onFailure": "block"}
                if is_blocking_failure_handler(entry)
                else replacement
            )
            if _normalized_active_approval_tuple(
                entry, effective_cmd=eff_cmd, canon_ev=canon_ev
            ) == _normalized_active_approval_tuple(
                expected_rep,
                effective_cmd=rep_cmd,
                canon_ev=canon_ev,
            ):
                return 0
            _, slot_st, _ = handler_meta[slot]
            if slot_st == "verified" and entry.get("async") is not True and eff_cmd == rep_cmd:
                return 1
            return 2

        def _slot_has_explicit_opp_optout(slot: tuple[int, int]) -> bool:
            sg, sh = slot
            hooks_list = valid_groups_by_idx[sg].get("hooks")
            if not isinstance(hooks_list, list) or sh >= len(hooks_list):
                return False
            entry = hooks_list[sh]
            if not isinstance(entry, dict):
                return False
            if is_windows:
                return not _handler_has_posix_command(
                    entry
                ) and _handler_has_explicit_active_windows_override(entry)
            return is_explicitly_disabled_on_windows(entry, is_windows=True)

        replace_targets: set[tuple[int, int]] = set()
        if not is_uninstall and replacement is not None:
            if is_mixed_event or only_broken:
                if not event_has_verified_uncond:
                    p0_faults = sorted(
                        (
                            (g_idx, h_idx)
                            for (g_idx, h_idx), (kind, st, priority) in handler_meta.items()
                            if kind == "pure" and st == "fault" and priority == 0
                        ),
                        key=lambda s: (
                            0 if _slot_is_blocking(s) else 1,
                            0 if _slot_has_explicit_opp_optout(s) else 1,
                            s[0],
                            s[1],
                        ),
                    )
                    if p0_faults:
                        replace_targets.add(p0_faults[0])
                    else:
                        p1_by_matcher: dict[tuple[str, str], list[tuple[int, int]]] = {}
                        for (g_idx, h_idx), (kind, st, priority) in handler_meta.items():
                            if kind != "pure" or st != "fault" or priority != 1:
                                continue
                            m_key = group_matcher_keys[g_idx]
                            if g_idx in verified_sync_groups or m_key in verified_sync_matchers:
                                continue
                            p1_by_matcher.setdefault(m_key, []).append((g_idx, h_idx))
                        if p1_by_matcher:
                            for slots in p1_by_matcher.values():
                                slots.sort(
                                    key=lambda s: (
                                        0 if _slot_is_blocking(s) else 1,
                                        0 if _slot_has_explicit_opp_optout(s) else 1,
                                        s[0],
                                        s[1],
                                    )
                                )
                                replace_targets.add(slots[0])
                        elif not event_has_verified_any:
                            p2_faults = sorted(
                                (g_idx, h_idx)
                                for (g_idx, h_idx), (kind, st, priority) in handler_meta.items()
                                if kind == "pure"
                                and st == "fault"
                                and priority == 2
                                and g_idx not in verified_any_groups
                            )
                            if p2_faults:
                                replace_targets.add(p2_faults[0])
            else:
                # R33-B1 / R34-B2 / R34-B3 / R35-B1: Two-tier canonical active-declaration
                # preference (exact normalized identity -> verified matching active command
                # with preservable metadata -> other), then earliest slot; explicit
                # opposite-platform opt-out from any collapsed same-scope sibling is
                # propagated onto the selected slot via `replace_force_opp_optout` so
                # approved slots stay APPROVED in place without exposing platform-only paths!
                p0_full = sorted(
                    (
                        0 if st == "verified" else (1 if st == "indeterminate" else 2),
                        0 if _slot_is_blocking((g_idx, h_idx)) else 1,
                        _slot_canonical_rank((g_idx, h_idx)),
                        g_idx,
                        h_idx,
                    )
                    for (g_idx, h_idx), (kind, st, priority) in handler_meta.items()
                    if kind == "pure" and priority == 0
                )
                if p0_full:
                    _, _, _, bg, bh = p0_full[0]
                    replace_targets.add((bg, bh))
                else:
                    p1_full_by_matcher: dict[
                        tuple[str, str], list[tuple[int, int, int, int, int]]
                    ] = {}
                    for (g_idx, h_idx), (kind, st, priority) in handler_meta.items():
                        if kind != "pure" or priority != 1:
                            continue
                        tie = 0 if st == "verified" else (1 if st == "indeterminate" else 2)
                        m_key = group_matcher_keys[g_idx]
                        p1_full_by_matcher.setdefault(m_key, []).append(
                            (
                                tie,
                                0 if _slot_is_blocking((g_idx, h_idx)) else 1,
                                _slot_canonical_rank((g_idx, h_idx)),
                                g_idx,
                                h_idx,
                            )
                        )
                    if p1_full_by_matcher:
                        for slots in p1_full_by_matcher.values():
                            slots.sort()
                            _, _, _, bg, bh = slots[0]
                            replace_targets.add((bg, bh))
                    else:
                        p2_full = sorted(
                            (
                                0 if st == "verified" else (1 if st == "indeterminate" else 2),
                                _slot_canonical_rank((g_idx, h_idx)),
                                g_idx,
                                h_idx,
                            )
                            for (g_idx, h_idx), (kind, st, priority) in handler_meta.items()
                            if kind == "pure" and priority == 2
                        )
                        if p2_full:
                            _, _, bg, bh = p2_full[0]
                            replace_targets.add((bg, bh))

        user_mixed_slots: set[tuple[int, int]] = {
            slot for slot, (kind, _, _) in handler_meta.items() if kind in ("user", "mixed")
        }

        def _slot_moves_behind_user(
            target_slot: tuple[int, int], donor_slot: tuple[int, int]
        ) -> bool:
            if target_slot <= donor_slot:
                return False
            return any(donor_slot < u < target_slot for u in user_mixed_slots)

        def _can_upgrade_in_place(v_slot: tuple[int, int], blk_slot: tuple[int, int]) -> bool:
            vg, vh = v_slot
            v_hooks = valid_groups_by_idx[vg].get("hooks")
            if not isinstance(v_hooks, list) or vh >= len(v_hooks):
                return False
            v_h = v_hooks[vh]
            if not isinstance(v_h, dict):
                return False
            if _handler_other_platform_command(v_h, is_windows=is_windows, canon_ev=canon_ev):
                return False
            return not _slot_moves_behind_user(v_slot, blk_slot)

        # R29-B1 / R30-B2 / R31-B3 / R36-B1: Propagate `onFailure: "block"` onto any
        # selected synchronous replacement if a collapsed equivalent-scope pure handler
        # requires blocking, AND ensure an active blocking handler NEVER moves behind a
        # user/mixed hook that an earlier blocking handler of the same scope previously
        # preceded. Among precedence-safe donors, re-apply verification + 2-tier canonical
        # ranking (`_donor_rank_key`) so an eligible approved blocker stays APPROVED!
        def _donor_rank_key(d: tuple[int, int]) -> tuple[int, int, int, int]:
            _, dst, _ = handler_meta[d]
            st_tie = 0 if dst == "verified" else (1 if dst == "indeterminate" else 2)
            return (st_tie, _slot_canonical_rank(d), d[0], d[1])

        replace_force_blocking: set[tuple[int, int]] = set()
        replace_force_blocking_donor: dict[tuple[int, int], tuple[int, int]] = {}
        if replace_targets and not is_uninstall:
            swaps: list[tuple[tuple[int, int], tuple[int, int]]] = []
            for rg, rh in sorted(replace_targets):
                _, _, r_pri = handler_meta[(rg, rh)]
                if r_pri == 2:
                    continue
                r_is_blk = _slot_is_blocking((rg, rh))
                r_mkey = group_matcher_keys[rg]
                r_uncond = r_pri == 0
                donors: list[tuple[int, int]] = []
                for (og, oh), (okind, ost, opri) in handler_meta.items():
                    if okind != "pure" or opri == 2 or (og, oh) in replace_targets:
                        continue
                    if (is_mixed_event or only_broken) and ost != "fault":
                        continue
                    if not _slot_is_blocking((og, oh)):
                        continue
                    o_mkey = group_matcher_keys[og]
                    o_uncond = opri == 0
                    if (r_uncond and o_uncond) or (not r_uncond and o_mkey == r_mkey):
                        donors.append((og, oh))
                if r_is_blk:
                    earlier_user_donors = [
                        d for d in donors if _slot_moves_behind_user((rg, rh), d)
                    ]
                    if earlier_user_donors:
                        earliest_eu = min(earlier_user_donors)
                        safe_eu = [
                            d
                            for d in earlier_user_donors
                            if not _slot_moves_behind_user(d, earliest_eu)
                        ]
                        safe_eu.sort(key=_donor_rank_key)
                        swaps.append(((rg, rh), safe_eu[0]))
                    else:
                        replace_force_blocking.add((rg, rh))
                    continue
                if donors:
                    earliest_donor = min(donors)
                    earlier_user_donors = [
                        d for d in donors if _slot_moves_behind_user((rg, rh), d)
                    ]
                    if earlier_user_donors:
                        earliest_eu = min(earlier_user_donors)
                        safe_eu = [
                            d
                            for d in earlier_user_donors
                            if not _slot_moves_behind_user(d, earliest_eu)
                        ]
                        safe_eu.sort(key=_donor_rank_key)
                        swaps.append(((rg, rh), safe_eu[0]))
                    else:
                        # R33-B3 / R36-B1: Never select a same-group donor that sits behind
                        # a user hook preceded by an earlier equal-scope blocking donor;
                        # among precedence-safe donors, rank by verification & canonical fit
                        # before same-group preference.
                        safe_donors = [
                            d for d in donors if not _slot_moves_behind_user(d, earliest_donor)
                        ]
                        safe_donors.sort(
                            key=lambda s: (
                                _donor_rank_key(s)[0],
                                _donor_rank_key(s)[1],
                                0 if s[0] == rg else 1,
                                s[0],
                                s[1],
                            )
                        )
                        donor_slot = safe_donors[0]
                        if not _can_upgrade_in_place((rg, rh), earliest_donor):
                            swaps.append(((rg, rh), donor_slot))
                        else:
                            replace_force_blocking.add((rg, rh))
                            replace_force_blocking_donor[(rg, rh)] = donor_slot
            for old_target, new_target in swaps:
                replace_targets.discard(old_target)
                replace_targets.add(new_target)
                replace_force_blocking.add(new_target)

        # R30-B3 / R31-B3 / R31-N1: Failure-policy-aware coverage in BOTH merge modes!
        # - Under broken-only / mixed-event merge:
        #   1) A verified unconditional `continue` handler NEVER suppresses repairing a
        #      broken unconditional `block` handler (R31-B3): if an existing single-platform
        #      verified `continue` slot can safely absorb `onFailure: "block"` in place
        #      without mutating any opposite-platform hash or moving behind a user hook
        #      (R17-B1, R18-N2), upgrade it in place; otherwise repair the blocking slot in
        #      place and supersede the verified `continue` slot(s) on the active platform
        #      so opposite-platform hashes & positional keys stay intact (R30-B2, R31-B3).
        #   2) Even when a verified `block` handler exists later in the event, an earlier
        #      broken `block` handler that precedes a user/mixed hook is repaired in place
        #      (superseding later verified duplicates) so active blocking NEVER moves behind
        #      a user hook it previously preceded.
        #   3) Unconditional `continue` NEVER subsumes a restricted matcher's `block`
        #      handler (R30-B3); repair or upgrade strictly 1 active blocking runner per
        #      uncovered restricted matcher (R31-N1).
        # - Under full merge: unconditional `continue` NEVER drops a restricted matcher's
        #   `block` handler (R30-B3), and an unconditional `block` handler AFTER a user
        #   hook NEVER drops a restricted `block` handler BEFORE that user hook.
        superseded_verified_continue_slots: set[tuple[int, int]] = set()
        in_place_blocking_upgrades: set[tuple[int, int]] = set()
        manual_conflict_blocking_slots: set[tuple[int, int]] = set()
        if not is_uninstall and replacement is not None:
            if is_mixed_event or only_broken:
                # R31-B3 / R17-B1 / R18-N2 / R32-N1: Unconditional broken `block` alongside
                # verified `continue` OR alongside a verified `block` positioned AFTER a user
                # hook. When the later verified `block` is a `mixed`-ownership handler (which
                # cannot be superseded), surface the conflict verbatim for manual resolution
                # instead of producing duplicate active blocking runners (R32-N1).
                p0_blk_faults = sorted(
                    (g_idx, h_idx)
                    for (g_idx, h_idx), (kind, st, priority) in handler_meta.items()
                    if kind == "pure"
                    and st == "fault"
                    and priority == 0
                    and (g_idx, h_idx) not in replace_targets
                    and _slot_is_blocking((g_idx, h_idx))
                )
                ver_p0_blks = sorted(
                    (vg, vh)
                    for (vg, vh), (vkind, vst, vpri) in handler_meta.items()
                    if vkind in ("pure", "mixed")
                    and vst == "verified"
                    and vpri == 0
                    and _slot_is_blocking((vg, vh))
                )
                if p0_blk_faults:
                    chosen_p0_blk = p0_blk_faults[0]
                    has_unsupersedable_later_mixed_p0 = (
                        bool(ver_p0_blks)
                        and all(_slot_moves_behind_user(vs, chosen_p0_blk) for vs in ver_p0_blks)
                        and any(handler_meta[vs][0] == "mixed" for vs in ver_p0_blks)
                    )
                    if has_unsupersedable_later_mixed_p0:
                        for fs in p0_blk_faults:
                            if all(_slot_moves_behind_user(vs, fs) for vs in ver_p0_blks):
                                manual_conflict_blocking_slots.add(fs)
                    else:
                        need_p0_blk_repair = (
                            event_has_verified_uncond and not event_has_verified_uncond_blocking
                        ) or (
                            bool(ver_p0_blks)
                            and all(
                                _slot_moves_behind_user(vs, chosen_p0_blk) for vs in ver_p0_blks
                            )
                        )
                        if need_p0_blk_repair:
                            ver_p0_conts = sorted(
                                (vg, vh)
                                for (vg, vh), (vkind, vst, vpri) in handler_meta.items()
                                if vkind == "pure"
                                and vst == "verified"
                                and vpri == 0
                                and not _slot_is_blocking((vg, vh))
                            )
                            upgradeable_p0 = (
                                [s for s in ver_p0_conts if _can_upgrade_in_place(s, chosen_p0_blk)]
                                if not ver_p0_blks
                                else []
                            )
                            if upgradeable_p0:
                                up_slot = upgradeable_p0[0]
                                in_place_blocking_upgrades.add(up_slot)
                                for s in ver_p0_conts:
                                    if s != up_slot:
                                        superseded_verified_continue_slots.add(s)
                            else:
                                replace_targets.add(chosen_p0_blk)
                                replace_force_blocking.add(chosen_p0_blk)
                                superseded_verified_continue_slots.update(ver_p0_conts)
                                superseded_verified_continue_slots.update(
                                    s for s in ver_p0_blks if handler_meta[s][0] == "pure"
                                )

                planned_uncond_blk_slots: list[tuple[int, int]] = (
                    [s for s in ver_p0_blks if s not in superseded_verified_continue_slots]
                    + [s for s in in_place_blocking_upgrades if handler_meta[s][2] == 0]
                    + [
                        s
                        for s in replace_targets
                        if handler_meta[s][2] == 0
                        and (_slot_is_blocking(s) or s in replace_force_blocking)
                    ]
                )
                planned_blocking_by_matcher: dict[tuple[str, str], list[tuple[int, int]]] = {}
                for (vg, vh), (vkind, vst, vpri) in handler_meta.items():
                    if (
                        vkind in ("pure", "mixed")
                        and vst == "verified"
                        and vpri == 1
                        and _slot_is_blocking((vg, vh))
                    ):
                        planned_blocking_by_matcher.setdefault(group_matcher_keys[vg], []).append(
                            (vg, vh)
                        )
                for s in in_place_blocking_upgrades:
                    if handler_meta[s][2] == 1:
                        planned_blocking_by_matcher.setdefault(group_matcher_keys[s[0]], []).append(
                            s
                        )
                for s in replace_targets:
                    if handler_meta[s][2] == 1 and (
                        _slot_is_blocking(s) or s in replace_force_blocking
                    ):
                        planned_blocking_by_matcher.setdefault(group_matcher_keys[s[0]], []).append(
                            s
                        )

                p1_blk_faults: dict[tuple[str, str], list[tuple[int, int]]] = {}
                for (g_idx, h_idx), (kind, st, priority) in handler_meta.items():
                    if kind != "pure" or st != "fault" or priority != 1:
                        continue
                    if (g_idx, h_idx) in replace_targets or not _slot_is_blocking((g_idx, h_idx)):
                        continue
                    m_key = group_matcher_keys[g_idx]
                    p1_blk_faults.setdefault(m_key, []).append((g_idx, h_idx))
                for m_key, slots in p1_blk_faults.items():
                    slots.sort()
                    chosen_p1_blk = slots[0]
                    covering_blk_slots = planned_uncond_blk_slots + planned_blocking_by_matcher.get(
                        m_key, []
                    )
                    if covering_blk_slots and any(
                        not _slot_moves_behind_user(cs, chosen_p1_blk) for cs in covering_blk_slots
                    ):
                        continue
                    if covering_blk_slots and any(
                        handler_meta[cs][0] == "mixed" for cs in covering_blk_slots
                    ):
                        for fs in slots:
                            if all(_slot_moves_behind_user(cs, fs) for cs in covering_blk_slots):
                                manual_conflict_blocking_slots.add(fs)
                        continue
                    ver_p1_conts = sorted(
                        (vg, vh)
                        for (vg, vh), (vkind, vst, vpri) in handler_meta.items()
                        if vkind == "pure"
                        and vst == "verified"
                        and vpri == 1
                        and group_matcher_keys[vg] == m_key
                        and not _slot_is_blocking((vg, vh))
                    )
                    ver_p1_blks = sorted(
                        (vg, vh)
                        for (vg, vh), (vkind, vst, vpri) in handler_meta.items()
                        if vkind in ("pure", "mixed")
                        and vst == "verified"
                        and vpri == 1
                        and group_matcher_keys[vg] == m_key
                        and _slot_is_blocking((vg, vh))
                    )
                    upgradeable_p1 = (
                        [s for s in ver_p1_conts if _can_upgrade_in_place(s, chosen_p1_blk)]
                        if not ver_p1_blks
                        else []
                    )
                    if upgradeable_p1:
                        up_slot = upgradeable_p1[0]
                        in_place_blocking_upgrades.add(up_slot)
                        for s in ver_p1_conts:
                            if s != up_slot:
                                superseded_verified_continue_slots.add(s)
                        planned_blocking_by_matcher.setdefault(m_key, []).append(up_slot)
                    else:
                        replace_targets.add(chosen_p1_blk)
                        replace_force_blocking.add(chosen_p1_blk)
                        superseded_verified_continue_slots.update(ver_p1_conts)
                        superseded_verified_continue_slots.update(
                            s for s in ver_p1_blks if handler_meta[s][0] == "pure"
                        )
                        planned_blocking_by_matcher.setdefault(m_key, []).append(chosen_p1_blk)
            else:
                planned_uncond_blk_slots = [
                    s
                    for s in replace_targets
                    if handler_meta[s][2] == 0
                    and (_slot_is_blocking(s) or s in replace_force_blocking)
                ]
                planned_blocking_by_matcher = {}
                for s in replace_targets:
                    if handler_meta[s][2] == 1 and (
                        _slot_is_blocking(s) or s in replace_force_blocking
                    ):
                        planned_blocking_by_matcher.setdefault(group_matcher_keys[s[0]], []).append(
                            s
                        )
                p1_blk_full: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
                for (g_idx, h_idx), (kind, st, priority) in handler_meta.items():
                    if kind != "pure" or priority != 1:
                        continue
                    if (g_idx, h_idx) in replace_targets or not _slot_is_blocking((g_idx, h_idx)):
                        continue
                    m_key = group_matcher_keys[g_idx]
                    tie = 0 if st == "verified" else (1 if st == "indeterminate" else 2)
                    p1_blk_full.setdefault(m_key, []).append((tie, g_idx, h_idx))
                for m_key, slots in p1_blk_full.items():
                    # If an earlier blocking slot precedes a user hook, prefer it ahead of
                    # any slot that sits behind that user hook so active blocking never moves
                    # behind a user hook!
                    earliest_slot = min((g, h) for _, g, h in slots)
                    covering_blk_slots = planned_uncond_blk_slots + planned_blocking_by_matcher.get(
                        m_key, []
                    )
                    if covering_blk_slots and any(
                        not _slot_moves_behind_user(cs, earliest_slot) for cs in covering_blk_slots
                    ):
                        continue
                    slots.sort(
                        key=lambda item: (
                            1 if _slot_moves_behind_user((item[1], item[2]), earliest_slot) else 0,
                            item[0],
                            _slot_canonical_rank((item[1], item[2])),
                            item[1],
                            item[2],
                        )
                    )
                    _, bg, bh = slots[0]
                    replace_targets.add((bg, bh))
                    replace_force_blocking.add((bg, bh))
                    planned_blocking_by_matcher.setdefault(m_key, []).append((bg, bh))

        # R34-B2 / R35-B4: When a selected replacement (including async-promoted p2 slots)
        # or in-place blocking upgrade has NO valid opposite-platform command of its own
        # (e.g. Windows `C:\...\python.exe` or POSIX `/opt/.../python3`) and collapses or
        # supersedes an equal-scope pure sibling that had an explicit opposite-platform
        # opt-out (`command: ""` on Windows or `commandWindows: " "` on POSIX), preserve
        # that opt-out on the selected slot so the active command stays APPROVED in place
        # without exposing its platform-specific interpreter on the opposite platform
        # (symmetric across all slot permutations and both merge modes!).
        replace_force_opp_optout: set[tuple[int, int]] = set()
        if (replace_targets or in_place_blocking_upgrades) and not is_uninstall:
            for rg, rh in replace_targets | in_place_blocking_upgrades:
                _, _, r_pri = handler_meta[(rg, rh)]
                r_hooks = valid_groups_by_idx[rg].get("hooks")
                if not isinstance(r_hooks, list) or rh >= len(r_hooks):
                    continue
                r_entry = r_hooks[rh]
                if not isinstance(r_entry, dict) or _handler_other_platform_command(
                    r_entry, is_windows=is_windows, canon_ev=canon_ev
                ):
                    continue
                r_mkey = group_matcher_keys[rg]
                r_uncond = r_pri == 0
                for (og, oh), (okind, ost, opri) in handler_meta.items():
                    if (
                        okind != "pure"
                        or (og, oh) in replace_targets
                        or (og, oh) in in_place_blocking_upgrades
                    ):
                        continue
                    if (r_pri == 2) != (opri == 2):
                        continue
                    if (
                        (is_mixed_event or only_broken)
                        and ost != "fault"
                        and (og, oh) not in superseded_verified_continue_slots
                    ):
                        continue
                    if not _slot_has_explicit_opp_optout((og, oh)):
                        continue
                    o_mkey = group_matcher_keys[og]
                    o_uncond = opri == 0
                    if r_pri == 2 or (r_uncond and o_uncond) or (not r_uncond and o_mkey == r_mkey):
                        replace_force_opp_optout.add((rg, rh))
                        break

        # Precompute planned retained handlers & opposite-platform coverage in strict
        # phase order so planning and Pass-2 emission agree 100% by construction (R19-N1,
        # R20-N1):
        # - Phase 1a: Always-retained fixed handlers (mixed/disabled/other_platform,
        #   working pure handlers on mixed/only_broken events, unmanaged working/blocking).
        # - Phase 2: Candidate replacements (`replace_targets`) deduplicated against
        #   Phase 1a fixed slots so each replacement preserves opposite-platform coverage
        #   in-place cleanly.
        # - Phase 1b: Trailing non-blocking faulted pure handlers on mixed events with NO
        #   opposite-platform command (R10-B2); trailing faulted pure handlers WITH
        #   opposite-platform commands flow into Pass 2 where unique opposite-platform
        #   coverage is preserved and duplicates (3+ identical candidates) are dropped
        #   (R19-N1, R20-N1).
        # Track actual current-platform coverage per (matcher_key, is_sync) (plus event-wide
        # unconditional sync) so unmanaged synchronous slots before User are NEVER disabled
        # by an async or disjoint-matcher retained handler (R19-N2, R20-N2).
        has_retained_tokenpak = False
        unmanaged_sync_uncond_covered = False
        unmanaged_covered_keys: set[tuple[tuple[str, str], bool]] = set()
        retained_unchanged_slots: set[tuple[int, int]] = set()
        superseded_fixed_other_slots: set[tuple[int, int]] = set()
        planned_deduped_fixed_other_slots: dict[tuple[int, int], HookEntry] = {}
        planned_unmanaged_deduped: dict[tuple[int, int], HookEntry] = {}
        retained_other_platform_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
        planned_replacements: dict[tuple[int, int], tuple[HookEntry, HookEntry | None]] = {}

        def _record_retained_coverage(
            g_idx: int,
            h_idx: int,
            m_key: tuple[str, str],
            handler: Mapping[str, object],
            st: str | None,
        ) -> None:
            nonlocal has_retained_tokenpak, unmanaged_sync_uncond_covered
            if not _is_command_handler(handler):
                return
            has_retained_tokenpak = True
            eff_curr = _command(handler)
            h_is_sync = handler.get("async") is not True
            g_is_uncond = _is_unconditional_group(valid_groups_by_idx[g_idx], canon_ev)
            if (
                eff_curr
                and is_tokenpak_hook_command(eff_curr, windows=is_windows)
                and st != "fault"
            ):
                unman_mkey = ("uncond", "") if g_is_uncond else m_key
                unmanaged_covered_keys.add((unman_mkey, h_is_sync))
                if h_is_sync and g_is_uncond:
                    unmanaged_sync_uncond_covered = True
            other_cmd = _handler_other_platform_command(
                handler, is_windows=is_windows, canon_ev=canon_ev
            )
            if other_cmd:
                retained_other_platform_keys.append(
                    (
                        (g_idx, h_idx),
                        (
                            m_key,
                            g_is_uncond,
                            h_is_sync,
                            is_blocking_failure_handler(handler),
                            other_cmd,
                        ),
                    )
                )
                if not is_windows:
                    events_with_dedicated_windows.add(event)

        planned_future_other_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
        rep_fallback_promised_slots: set[tuple[int, int]] = set()
        rep_fallback_slot_set: set[tuple[int, int]] = set()
        rep_fallback_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = []

        if not is_uninstall:
            # Identify candidate Phase-1a fixed slots first, then pre-scan ALL eligible
            # opposite-platform emitters (Phase 1a, Phase 2 replacements, and Pass-2 pure
            # slots) so strictly weaker dedicated opposite-platform / fixed-retained
            # duplicates (e.g. dedicated `continue` vs stale `block`, R29-N1) are cleanly
            # deduplicated in BOTH orders, merge modes, and directions!
            phase1a_candidates: list[
                tuple[int, int, tuple[str, str], bool, str, str | None, dict[str, object]]
            ] = []
            phase1a_slots: set[tuple[int, int]] = set()
            has_any_fixed_cmd = False
            for g_idx, group in valid_groups:
                m_key = group_matcher_keys[g_idx]
                g_is_uncond = _is_unconditional_group(group, canon_ev)
                for h_idx, handler in enumerate(group.get("hooks", [])):
                    if not isinstance(handler, dict):
                        continue
                    if (g_idx, h_idx) in replace_targets and replacement is not None:
                        continue
                    if (g_idx, h_idx) in in_place_blocking_upgrades:
                        continue
                    if (g_idx, h_idx) in superseded_verified_continue_slots:
                        continue
                    kind, st, _ = handler_meta[(g_idx, h_idx)]
                    is_fixed_retained = (
                        (g_idx, h_idx) in manual_conflict_blocking_slots
                        or kind in ("mixed", "disabled", "other_platform")
                        or (
                            kind == "pure"
                            and (
                                (
                                    canon_ev is None
                                    and (st != "fault" or is_blocking_failure_handler(handler))
                                )
                                or ((is_mixed_event or only_broken) and st != "fault")
                            )
                        )
                    )
                    if is_fixed_retained:
                        phase1a_slots.add((g_idx, h_idx))
                        phase1a_candidates.append(
                            (g_idx, h_idx, m_key, g_is_uncond, kind, st, handler)
                        )
                        if _is_command_handler(handler):
                            has_any_fixed_cmd = True

            has_active_retained_tpk = (
                any(
                    kind in ("pure", "mixed") and _is_command_handler(h)
                    for _, _, _, _, kind, _, h in phase1a_candidates
                )
                or bool(in_place_blocking_upgrades)
                or (replacement is not None and bool(replace_targets))
            )
            will_have_retained_tpk = has_any_fixed_cmd or has_active_retained_tpk

            # Build full opposite-platform emitter table for strict-dominance deduplication
            # (R28-B3, R29-N1, R32-B1, R36-N3) across BOTH managed and unmanaged events.
            all_other_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
            planned_replace_other_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
            for g_idx, h_idx, m_key, g_is_uncond, kind, _, handler in phase1a_candidates:
                if not _is_command_handler(handler):
                    continue
                other_cmd = _handler_other_platform_command(
                    handler, is_windows=is_windows, canon_ev=canon_ev
                )
                if other_cmd:
                    all_other_emitters.append(
                        (
                            (g_idx, h_idx),
                            (
                                m_key,
                                g_is_uncond,
                                handler.get("async") is not True,
                                is_blocking_failure_handler(handler),
                                other_cmd,
                            ),
                        )
                    )
            for ug, uh in in_place_blocking_upgrades:
                grp = valid_groups_by_idx[ug]
                hooks_list = grp.get("hooks")
                if not isinstance(hooks_list, list) or uh >= len(hooks_list):
                    continue
                handler = hooks_list[uh]
                if not isinstance(handler, dict) or not _is_command_handler(handler):
                    continue
                other_cmd = _handler_other_platform_command(
                    handler, is_windows=is_windows, canon_ev=canon_ev
                )
                if other_cmd:
                    upg_entry = (
                        (ug, uh),
                        (
                            group_matcher_keys[ug],
                            _is_unconditional_group(grp, canon_ev),
                            handler.get("async") is not True,
                            is_blocking_failure_handler(handler),
                            other_cmd,
                        ),
                    )
                    all_other_emitters.append(upg_entry)
                    planned_replace_other_emitters.append(upg_entry)
            if replacement is not None:
                for rg, rh in replace_targets:
                    grp = valid_groups_by_idx[rg]
                    hooks_list = grp.get("hooks")
                    if not isinstance(hooks_list, list) or rh >= len(hooks_list):
                        continue
                    handler = hooks_list[rh]
                    if not isinstance(handler, dict) or not _is_command_handler(handler):
                        continue
                    other_cmd = _handler_other_platform_command(
                        handler, is_windows=is_windows, canon_ev=canon_ev
                    )
                    if other_cmd:
                        rep_entry = (
                            (rg, rh),
                            (
                                group_matcher_keys[rg],
                                _is_unconditional_group(grp, canon_ev),
                                handler.get("async") is not True,
                                is_blocking_failure_handler(handler),
                                other_cmd,
                            ),
                        )
                        all_other_emitters.append(rep_entry)
                        planned_replace_other_emitters.append(rep_entry)
            if will_have_retained_tpk or canon_ev is None:
                for g_idx, group in valid_groups:
                    m_key = group_matcher_keys[g_idx]
                    g_is_uncond = _is_unconditional_group(group, canon_ev)
                    last_np = group_last_non_pure_idx.get(g_idx, -1)
                    for h_idx, handler in enumerate(group.get("hooks", [])):
                        if not isinstance(handler, dict):
                            continue
                        if (g_idx, h_idx) in replace_targets and replacement is not None:
                            continue
                        if (g_idx, h_idx) in in_place_blocking_upgrades:
                            continue
                        if (g_idx, h_idx) in phase1a_slots:
                            continue
                        kind, st, _ = handler_meta[(g_idx, h_idx)]
                        if kind != "pure":
                            continue
                        if (
                            h_idx < last_np
                            and (g_idx, h_idx) not in superseded_verified_continue_slots
                            and not ((not only_broken and st != "fault") or st == "fault")
                        ):
                            continue
                        other_cmd = _handler_other_platform_command(
                            handler, is_windows=is_windows, canon_ev=canon_ev
                        )
                        if other_cmd:
                            emitter_entry = (
                                (g_idx, h_idx),
                                (
                                    m_key,
                                    g_is_uncond,
                                    handler.get("async") is not True,
                                    is_blocking_failure_handler(handler),
                                    other_cmd,
                                ),
                            )
                            planned_future_other_keys.append(emitter_entry)
                            all_other_emitters.append(emitter_entry)

            # R39-B1: If the event ALREADY has an independent valid opposite-platform
            # TokenPak or immutable `mixed` handler (anywhere in `all_other_emitters` at
            # another slot), then a replacement target whose original handler had NO
            # opposite-platform command opts out on the opposite platform up front
            # (`replace_force_opp_optout`) instead of registering a portable fallback
            # emitter. That strictly conserves every pre-existing opposite-platform
            # matcher's exact execution count and policy (R37-B1, R38-B2, R38-N1, R39-B1).
            if canon_ev is not None and replacement is not None:
                pre_existing_other_emitters = list(all_other_emitters)
                rep_fallback_other = _handler_other_platform_command(
                    replacement, is_windows=is_windows, canon_ev=canon_ev
                )
                rep_is_sync = replacement.get("async") is not True
                for rg, rh in replace_targets:
                    if (rg, rh) in replace_force_opp_optout:
                        continue
                    grp = valid_groups_by_idx[rg]
                    hooks_list = grp.get("hooks")
                    if not isinstance(hooks_list, list) or rh >= len(hooks_list):
                        continue
                    handler = hooks_list[rh]
                    if not isinstance(handler, dict) or not _is_command_handler(handler):
                        continue
                    if _handler_other_platform_command(
                        handler, is_windows=is_windows, canon_ev=canon_ev
                    ):
                        continue
                    has_active_win_override = any(
                        k in handler and handler[k] is not None
                        for k in ("commandWindows", "command_windows")
                    )
                    if has_active_win_override:
                        continue
                    has_other_valid_tpk_in_event = any(
                        f_slot != (rg, rh)
                        and _is_valid_other_platform_tpk_cmd(
                            f_key[4], is_windows=is_windows, canon_ev=canon_ev
                        )
                        for f_slot, f_key in pre_existing_other_emitters
                    )
                    if has_other_valid_tpk_in_event:
                        replace_force_opp_optout.add((rg, rh))
                        continue
                    if not rep_fallback_other:
                        continue
                    r_mkey = group_matcher_keys[rg]
                    r_uncond = _is_unconditional_group(grp, canon_ev)
                    r_orig_sync = handler.get("async") is not True
                    has_sib = _has_valid_covering_other_tpk_sibling(
                        None,
                        all_other_emitters,
                        is_windows=is_windows,
                        canon_ev=canon_ev,
                        cand_slot=(rg, rh),
                        m_key=r_mkey,
                        is_uncond=r_uncond,
                        is_sync=rep_is_sync,
                    ) or (
                        not r_orig_sync
                        and _has_valid_covering_other_tpk_sibling(
                            None,
                            all_other_emitters,
                            is_windows=is_windows,
                            canon_ev=canon_ev,
                            cand_slot=(rg, rh),
                            m_key=r_mkey,
                            is_uncond=r_uncond,
                            is_sync=False,
                        )
                    )
                    if not has_sib:
                        r_eff_blk = (
                            is_blocking_failure_handler(handler)
                            or (rg, rh) in replace_force_blocking
                        )
                        rf_entry = (
                            (rg, rh),
                            (
                                r_mkey,
                                r_uncond,
                                rep_is_sync,
                                r_eff_blk,
                                rep_fallback_other,
                            ),
                        )
                        all_other_emitters.append(rf_entry)
                        rep_fallback_emitters.append(rf_entry)

            # Phase 1a commit: Retain fixed slots, superseding/deduplicating strictly weaker
            # or duplicate pure/dedicated opposite-platform handlers (NEVER touching `mixed`
            # or `user` handlers).
            # R33-B2 / R33-N2 / R34-N1: Enforce one total order across ALL phases:
            #   1) Strictly stronger emitter wins anywhere (without moving behind user).
            #   2) Immutable `mixed`-ownership handler ALWAYS wins against an equal-strength
            #      mutable handler (without moving behind an intervening user hook) since
            #      mixed handlers cannot be edited (`R34-N1`).
            #   3) Among mutable equal-strength emitters, strictly EARLIER slot
            #      (`f_slot < (g_idx, h_idx)`) ALWAYS wins — never superseding an earlier
            #      approved dedicated handler in favor of a later replacement (`R33-B2`),
            #      while immediately deduplicating later duplicates on Pass 1 (`R33-N2`).
            immutable_mixed_other_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = [
                (
                    (g_idx, h_idx),
                    (
                        m_key,
                        g_is_uncond,
                        handler.get("async") is not True,
                        is_blocking_failure_handler(handler),
                        oc,
                    ),
                )
                for g_idx, h_idx, m_key, g_is_uncond, kind, _, handler in phase1a_candidates
                if kind == "mixed"
                and _is_command_handler(handler)
                and (
                    oc := _handler_other_platform_command(
                        handler, is_windows=is_windows, canon_ev=canon_ev
                    )
                )
            ]
            # R37-N2 / R38-N2 / R39-N1 / R40-N1 / R40-N2: For unmanaged events
            # (`canon_ev is None`), compute `unmanaged_pass2_other_emitters` by running the
            # exact Phase 1a -> Phase 1b -> Phase 1c pipeline to a fixed point (seeded with
            # non-user-anchored Pass-2 candidates). That eliminates any planning-vs-execution
            # drift across superseded dedicated anchors (`R40-N1`), mixed-event Phase-1b
            # trailing-fault retention (`R40-N2`), and multi-group Phase-1c deduplication
            # (`R38-N2`, `R39-N1`) while running strictly once for managed events.
            unmanaged_pass2_other_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = (
                [
                    (pf_slot, pf_key)
                    for pf_slot, pf_key in planned_future_other_keys
                    if not any(ug == pf_slot[0] and uh > pf_slot[1] for ug, uh in user_mixed_slots)
                ]
                if canon_ev is None
                else []
            )
            seen_unman_pass2_sets: set[frozenset[tuple[int, int]]] = set()
            had_dedicated_win_pre = event in events_with_dedicated_windows
            max_plan_iters = (
                1 if canon_ev is not None else max(4, len(planned_future_other_keys) + 4)
            )
            for _plan_iter in range(max_plan_iters):
                if _plan_iter > 0:
                    retained_unchanged_slots.clear()
                    superseded_fixed_other_slots.clear()
                    planned_deduped_fixed_other_slots.clear()
                    planned_unmanaged_deduped.clear()
                    retained_other_platform_keys.clear()
                    unmanaged_covered_keys.clear()
                    unmanaged_sync_uncond_covered = False
                    has_retained_tokenpak = False
                    if not had_dedicated_win_pre:
                        events_with_dedicated_windows.discard(event)
                planned_later_phase_other_emitters: list[
                    tuple[tuple[int, int], _OtherPlatformKey]
                ] = list(planned_replace_other_emitters) + (
                    list(planned_future_other_keys)
                    if canon_ev is not None and has_active_retained_tpk
                    else unmanaged_pass2_other_emitters
                )
                rep_fallback_slot_set = {rf_slot for rf_slot, _ in rep_fallback_emitters}
                non_rf_other_emitters = (
                    [e for e in all_other_emitters if e[0] not in rep_fallback_slot_set]
                    if rep_fallback_emitters
                    else all_other_emitters
                )
                # R38-N3: Track active blocking faults on unmanaged events (`canon_ev is None`)
                # using canonical unconditional matcher keys so identical faulted blocking
                # handlers split across equivalent unconditional groups (omitted, '', '*')
                # deduplicate to strictly 1 active blocking diagnostic.
                retained_unman_blk_curr: set[tuple[tuple[str, str], bool, str]] = set()
                immutable_mixed_unman_blk_curr: list[
                    tuple[tuple[int, int], tuple[tuple[str, str], bool, str]]
                ] = []
                future_unman_uncond_blk_curr: list[tuple[tuple[int, int], str]] = []
                if canon_ev is None:
                    for mg, mh, mm_key, m_uncond, mkind, m_st, mhandler in phase1a_candidates:
                        if (
                            _is_command_handler(mhandler)
                            and is_blocking_failure_handler(mhandler)
                            and (m_eff := _command(mhandler))
                        ):
                            m_eff_key = _other_cmd_key(m_eff)
                            m_sync = mhandler.get("async") is not True
                            if mkind == "mixed":
                                m_umkey = ("uncond", "") if m_uncond else mm_key
                                immutable_mixed_unman_blk_curr.append(
                                    ((mg, mh), (m_umkey, m_sync, m_eff_key))
                                )
                            if (
                                m_uncond
                                and m_sync
                                and mkind in ("pure", "mixed")
                                and m_st == "fault"
                            ):
                                future_unman_uncond_blk_curr.append(((mg, mh), m_eff_key))
                for g_idx, h_idx, m_key, g_is_uncond, kind, st, handler in phase1a_candidates:
                    if (
                        kind in ("other_platform", "disabled", "pure")
                        and (g_idx, h_idx) not in manual_conflict_blocking_slots
                    ):
                        other_cmd = _handler_other_platform_command(
                            handler, is_windows=is_windows, canon_ev=canon_ev
                        )
                        h_sync = handler.get("async") is not True
                        h_blk = is_blocking_failure_handler(handler)
                        # R35-N1 / R36-N3: Apply strict-dominance, immutable-mixed, and earlier-slot
                        # opposite-platform deduplication uniformly to BOTH managed AND unmanaged
                        # events (`PermissionRequest`) so fixed unmanaged blockers and dedicated
                        # slots deduplicate identically to 1 opposite-platform execution in both
                        # group orders, both merge modes, and both directions!
                        dom_by_all = bool(other_cmd) and _is_strictly_dominated_by_future(
                            all_other_emitters,
                            cand_slot=(g_idx, h_idx),
                            m_key=m_key,
                            is_uncond=g_is_uncond,
                            is_sync=h_sync,
                            is_blocking=h_blk,
                            cmd=other_cmd,
                            user_mixed_slots=user_mixed_slots,
                        )
                        cov_without_rf = bool(other_cmd) and (
                            _is_other_platform_covered(
                                immutable_mixed_other_emitters,
                                m_key=m_key,
                                is_uncond=g_is_uncond,
                                is_sync=h_sync,
                                is_blocking=h_blk,
                                cmd=other_cmd,
                                cand_slot=(g_idx, h_idx),
                                user_mixed_slots=user_mixed_slots,
                            )
                            or _is_other_platform_covered(
                                retained_other_platform_keys,
                                m_key=m_key,
                                is_uncond=g_is_uncond,
                                is_sync=h_sync,
                                is_blocking=h_blk,
                                cmd=other_cmd,
                                cand_slot=(g_idx, h_idx),
                                user_mixed_slots=user_mixed_slots,
                            )
                            or _is_other_platform_covered(
                                {
                                    key
                                    for f_slot, key in planned_later_phase_other_emitters
                                    if f_slot < (g_idx, h_idx)
                                },
                                m_key=m_key,
                                is_uncond=g_is_uncond,
                                is_sync=h_sync,
                                is_blocking=h_blk,
                                cmd=other_cmd,
                            )
                        )
                        other_is_deduped = bool(other_cmd) and (dom_by_all or cov_without_rf)
                        if (
                            other_is_deduped
                            and dom_by_all
                            and not cov_without_rf
                            and rep_fallback_emitters
                            and not _is_strictly_dominated_by_future(
                                non_rf_other_emitters,
                                cand_slot=(g_idx, h_idx),
                                m_key=m_key,
                                is_uncond=g_is_uncond,
                                is_sync=h_sync,
                                is_blocking=h_blk,
                                cmd=other_cmd,
                                user_mixed_slots=user_mixed_slots,
                            )
                        ):
                            for rf_slot, rf_key in rep_fallback_emitters:
                                if _other_cmd_key(rf_key[4]) == _other_cmd_key(other_cmd):
                                    rep_fallback_promised_slots.add(rf_slot)
                        if canon_ev is None and kind == "pure" and st == "fault" and h_blk:
                            eff_blk_curr = _command(handler)
                            eff_blk_key = _other_cmd_key(eff_blk_curr)
                            blk_umkey = ("uncond", "") if g_is_uncond else m_key
                            active_blk_dup = bool(eff_blk_key) and (
                                (blk_umkey, h_sync, eff_blk_key) in retained_unman_blk_curr
                                or (
                                    h_sync
                                    and (("uncond", ""), True, eff_blk_key)
                                    in retained_unman_blk_curr
                                )
                                or (
                                    not g_is_uncond
                                    and h_sync
                                    and any(
                                        f_slot != (g_idx, h_idx)
                                        and f_curr == eff_blk_key
                                        and not any(
                                            (g_idx, h_idx) < u < f_slot for u in user_mixed_slots
                                        )
                                        for f_slot, f_curr in future_unman_uncond_blk_curr
                                    )
                                )
                                or any(
                                    not any((g_idx, h_idx) < u < m_slot for u in user_mixed_slots)
                                    and m_sync == h_sync
                                    and m_curr == eff_blk_key
                                    and (
                                        m_umkey == blk_umkey
                                        or (h_sync and m_umkey == ("uncond", ""))
                                    )
                                    for m_slot, (
                                        m_umkey,
                                        m_sync,
                                        m_curr,
                                    ) in immutable_mixed_unman_blk_curr
                                )
                            )
                            if active_blk_dup:
                                if not other_cmd or other_is_deduped:
                                    superseded_fixed_other_slots.add((g_idx, h_idx))
                                    continue
                                opp_only_blk = _preserve_for_other_platform_only(
                                    handler, is_windows=is_windows, other_cmd=other_cmd
                                )
                                planned_deduped_fixed_other_slots[(g_idx, h_idx)] = opp_only_blk
                                _record_retained_coverage(g_idx, h_idx, m_key, opp_only_blk, None)
                                continue
                            if eff_blk_key:
                                retained_unman_blk_curr.add((blk_umkey, h_sync, eff_blk_key))
                        if other_is_deduped:
                            if kind in ("other_platform", "disabled"):
                                superseded_fixed_other_slots.add((g_idx, h_idx))
                                continue
                            deduped_fixed = _preserve_for_current_platform_only(
                                handler, is_windows=is_windows
                            )
                            planned_deduped_fixed_other_slots[(g_idx, h_idx)] = deduped_fixed
                            _record_retained_coverage(g_idx, h_idx, m_key, deduped_fixed, st)
                            continue
                    elif (
                        canon_ev is None
                        and kind == "mixed"
                        and _is_command_handler(handler)
                        and is_blocking_failure_handler(handler)
                        and (mix_eff_curr := _command(handler))
                    ):
                        mix_umkey = ("uncond", "") if g_is_uncond else m_key
                        retained_unman_blk_curr.add(
                            (
                                mix_umkey,
                                handler.get("async") is not True,
                                _other_cmd_key(mix_eff_curr),
                            )
                        )
                    retained_unchanged_slots.add((g_idx, h_idx))
                    _record_retained_coverage(g_idx, h_idx, m_key, handler, st)

                # R36-N2: Recompute the trailing non-pure anchor per group AFTER Phase 1a
                # deduplication, excluding slots marked for removal (`superseded_fixed_other_slots`),
                # so handlers before a removed dedicated slot converge cleanly in a single pass!
                effective_last_non_pure_idx: dict[int, int] = {}
                for g_idx, group in valid_groups:
                    eff_np = -1
                    for h_idx, handler in enumerate(group.get("hooks", [])):
                        if not isinstance(handler, dict):
                            continue
                        slot = (g_idx, h_idx)
                        if slot in superseded_fixed_other_slots:
                            continue
                        if handler_meta[slot][0] != "pure":
                            eff_np = h_idx
                    effective_last_non_pure_idx[g_idx] = eff_np

                # R31-B1: Build the complete event-wide opposite-platform emitter plan
                # (non-superseded Phase 1a + ALL selected replacements + Pass-2 pure slots)
                # BEFORE emitting any replacement so group order never hides a later
                # replacement's opposite-platform coverage from an earlier replacement!
                active_planned_other_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] = [
                    entry
                    for entry in all_other_emitters
                    if entry[0] not in superseded_fixed_other_slots
                    and entry[0] not in planned_deduped_fixed_other_slots
                ]

                # Phase 2: Candidate replacements deduplicated against Phase 1a fixed slots
                # and ALL planned opposite-platform emitters (`active_planned_other_keys`).
                # Run BEFORE Phase 1b so a selected replacement preserves opposite-platform
                # coverage in-place (clean single slot for both platforms!) and suppresses
                # duplicate trailing faulted pure siblings (R19-N1, R20-N1, R28-B3, R31-B1).
                # R30-B2: When `must_split_for_policy` splits a `continue` replacement upgraded
                # to `block` by a superseded blocking donor slot, reuse that donor slot in place
                # instead of appending behind a later user hook.
                for g_idx, group in valid_groups:
                    m_key = group_matcher_keys[g_idx]
                    g_is_uncond = _is_unconditional_group(group, canon_ev)
                    for h_idx, handler in enumerate(group.get("hooks", [])):
                        if not isinstance(handler, dict):
                            continue
                        slot = (g_idx, h_idx)
                        if slot in in_place_blocking_upgrades:
                            slot_rep: HookEntry = {
                                k: v
                                for k, v in handler.items()
                                if k not in ("command", "commandWindows", "command_windows")
                            }
                            slot_rep["command"] = _command(handler)
                            phase2_cov = retained_other_platform_keys + (
                                [e for e in planned_future_other_keys if e[0] < slot]
                                if has_active_retained_tpk
                                else []
                            )
                            in_place, extra_sync = _apply_replacement_preserving_overrides(
                                handler,
                                slot_rep,
                                is_windows=is_windows,
                                canon_ev=canon_ev,
                                covered_other_keys=phase2_cov,
                                future_other_keys=active_planned_other_keys,
                                cand_slot=slot,
                                matcher_key=m_key,
                                is_uncond=g_is_uncond,
                                force_blocking=True,
                                user_mixed_slots=user_mixed_slots,
                                orig_is_verified=handler_meta[slot][1] == "verified",
                                force_opt_out_other=slot in replace_force_opp_optout,
                            )
                            planned_replacements[slot] = (in_place, extra_sync)
                            for emitted in (in_place, extra_sync):
                                if emitted is not None and _is_command_handler(emitted):
                                    _record_retained_coverage(
                                        g_idx, h_idx, m_key, emitted, "verified"
                                    )
                            continue
                        if slot not in replace_targets or replacement is None:
                            continue
                        phase2_cov = retained_other_platform_keys + (
                            [e for e in planned_future_other_keys if e[0] < slot]
                            if has_active_retained_tpk
                            else []
                        )
                        in_place, extra_sync = _apply_replacement_preserving_overrides(
                            handler,
                            replacement,
                            is_windows=is_windows,
                            canon_ev=canon_ev,
                            covered_other_keys=phase2_cov,
                            future_other_keys=active_planned_other_keys,
                            cand_slot=(g_idx, h_idx),
                            matcher_key=m_key,
                            is_uncond=g_is_uncond,
                            force_blocking=(g_idx, h_idx) in replace_force_blocking,
                            user_mixed_slots=user_mixed_slots,
                            orig_is_verified=handler_meta[slot][1] == "verified",
                            force_opt_out_other=slot in replace_force_opp_optout,
                        )
                        donor_slot = replace_force_blocking_donor.get((g_idx, h_idx))
                        if (
                            extra_sync is not None
                            and donor_slot is not None
                            and donor_slot not in planned_replacements
                            and donor_slot not in retained_unchanged_slots
                            and donor_slot not in planned_deduped_fixed_other_slots
                        ):
                            planned_replacements[(g_idx, h_idx)] = (in_place, None)
                            if _is_command_handler(in_place):
                                _record_retained_coverage(g_idx, h_idx, m_key, in_place, "verified")
                            dg, dh = donor_slot
                            donor_grp = valid_groups_by_idx[dg]
                            donor_hooks = donor_grp.get("hooks")
                            donor_handler = (
                                donor_hooks[dh]
                                if isinstance(donor_hooks, list)
                                and dh < len(donor_hooks)
                                and isinstance(donor_hooks[dh], dict)
                                else None
                            )
                            if donor_handler is not None:
                                donor_cov = retained_other_platform_keys + (
                                    [e for e in planned_future_other_keys if e[0] < donor_slot]
                                    if has_active_retained_tpk
                                    else []
                                )
                                donor_in_place, donor_extra = (
                                    _apply_replacement_preserving_overrides(
                                        donor_handler,
                                        replacement,
                                        is_windows=is_windows,
                                        canon_ev=canon_ev,
                                        covered_other_keys=donor_cov,
                                        future_other_keys=active_planned_other_keys,
                                        cand_slot=donor_slot,
                                        matcher_key=group_matcher_keys[dg],
                                        is_uncond=_is_unconditional_group(donor_grp, canon_ev),
                                        force_blocking=True,
                                        user_mixed_slots=user_mixed_slots,
                                    )
                                )
                                planned_replacements[donor_slot] = (donor_in_place, donor_extra)
                                for emitted in (donor_in_place, donor_extra):
                                    if emitted is not None and _is_command_handler(emitted):
                                        _record_retained_coverage(
                                            dg, dh, group_matcher_keys[dg], emitted, "verified"
                                        )
                            else:
                                planned_replacements[(g_idx, h_idx)] = (in_place, extra_sync)
                                if _is_command_handler(extra_sync):
                                    _record_retained_coverage(
                                        g_idx, h_idx, m_key, extra_sync, "verified"
                                    )
                        else:
                            planned_replacements[(g_idx, h_idx)] = (in_place, extra_sync)
                            for emitted in (in_place, extra_sync):
                                if emitted is not None and _is_command_handler(emitted):
                                    _record_retained_coverage(
                                        g_idx, h_idx, m_key, emitted, "verified"
                                    )
                        # R38-B2: If Phase 2 deduplicated *handler*'s original opposite-platform
                        # command solely because a portable replacement's fallback command covered
                        # it, mark that replacement slot promised so post-merge suppression never
                        # disables its opposite-platform fallback.
                        if rep_fallback_slot_set and (
                            orig_rep_other := _handler_other_platform_command(
                                handler, is_windows=is_windows, canon_ev=canon_ev
                            )
                        ):
                            emitted_pair = planned_replacements.get(
                                (g_idx, h_idx), (in_place, extra_sync)
                            )
                            kept_orig_other = any(
                                em is not None
                                and _other_cmd_key(
                                    _handler_other_platform_command(
                                        em, is_windows=is_windows, canon_ev=canon_ev
                                    )
                                )
                                == _other_cmd_key(orig_rep_other)
                                for em in emitted_pair
                            )
                            if not kept_orig_other:
                                h_rep_sync = handler.get("async") is not True
                                h_rep_blk = is_blocking_failure_handler(handler)
                                non_rf_p2 = [
                                    e
                                    for e in (phase2_cov + active_planned_other_keys)
                                    if e[0] != slot and e[0] not in rep_fallback_slot_set
                                ]
                                if not _is_other_platform_covered(
                                    non_rf_p2,
                                    m_key=m_key,
                                    is_uncond=g_is_uncond,
                                    is_sync=h_rep_sync,
                                    is_blocking=h_rep_blk,
                                    cmd=orig_rep_other,
                                    cand_slot=slot,
                                    user_mixed_slots=user_mixed_slots,
                                ) and not _is_strictly_dominated_by_future(
                                    non_rf_p2,
                                    cand_slot=slot,
                                    m_key=m_key,
                                    is_uncond=g_is_uncond,
                                    is_sync=h_rep_sync,
                                    is_blocking=h_rep_blk,
                                    cmd=orig_rep_other,
                                    user_mixed_slots=user_mixed_slots,
                                ):
                                    for rf_slot, rf_key in rep_fallback_emitters:
                                        if rf_slot != slot and _is_other_platform_covered(
                                            [(rf_slot, rf_key)],
                                            m_key=m_key,
                                            is_uncond=g_is_uncond,
                                            is_sync=h_rep_sync,
                                            is_blocking=h_rep_blk,
                                            cmd=orig_rep_other,
                                            cand_slot=slot,
                                            user_mixed_slots=user_mixed_slots,
                                        ):
                                            rep_fallback_promised_slots.add(rf_slot)

                # Phase 1b: Trailing non-blocking faulted pure handlers on mixed events with
                # NO opposite-platform command (R10-B2) stay verbatim ONLY when no later slot
                # in the same group will emit a surviving handler (including Pass-2 preserved
                # opposite-platform handlers, guaranteeing single-pass idempotency!).
                if is_mixed_event:
                    effective_last_anchor: dict[int, int] = dict(effective_last_non_pure_idx)
                    for sg, sh in retained_unchanged_slots | set(planned_deduped_fixed_other_slots):
                        if sh > effective_last_anchor.get(sg, -1):
                            effective_last_anchor[sg] = sh
                    # R32-N2: Any replacement that appends an `extra_sync` entry places that
                    # new synchronous handler AFTER every existing slot in group `sg`, so no
                    # existing slot in group `sg` is trailing on Pass 1 (strict 1-pass convergence).
                    for (sg, sh), (_, extra_sync) in planned_replacements.items():
                        if extra_sync is not None:
                            grp_hooks = valid_groups_by_idx[sg].get("hooks")
                            effective_last_anchor[sg] = (
                                len(grp_hooks) if isinstance(grp_hooks, list) else sh + 1
                            )
                        elif sh > effective_last_anchor.get(sg, -1):
                            effective_last_anchor[sg] = sh
                    sim_other_keys = list(retained_other_platform_keys)
                    for g_idx, group in valid_groups:
                        m_key = group_matcher_keys[g_idx]
                        g_is_uncond = _is_unconditional_group(group, canon_ev)
                        for h_idx, handler in enumerate(group.get("hooks", [])):
                            if not isinstance(handler, dict):
                                continue
                            slot = (g_idx, h_idx)
                            if (
                                slot in superseded_fixed_other_slots
                                or slot in planned_replacements
                                or slot in planned_deduped_fixed_other_slots
                                or slot in retained_unchanged_slots
                            ):
                                continue
                            kind, st, _ = handler_meta[slot]
                            if kind != "pure":
                                continue
                            is_sup_vc = slot in superseded_verified_continue_slots
                            can_dop = (
                                is_sup_vc or (not only_broken and st != "fault") or st == "fault"
                            )
                            if not can_dop:
                                if h_idx > effective_last_anchor.get(g_idx, -1):
                                    effective_last_anchor[g_idx] = h_idx
                                continue
                            h_is_sync = handler.get("async") is not True
                            h_is_blk = is_blocking_failure_handler(handler)
                            oc = _handler_other_platform_command(
                                handler, is_windows=is_windows, canon_ev=canon_ev
                            )
                            if (
                                has_retained_tokenpak
                                and oc
                                and not _is_other_platform_covered(
                                    sim_other_keys,
                                    m_key=m_key,
                                    is_uncond=g_is_uncond,
                                    is_sync=h_is_sync,
                                    is_blocking=h_is_blk,
                                    cmd=oc,
                                    cand_slot=slot,
                                    user_mixed_slots=user_mixed_slots,
                                )
                                and not _is_strictly_dominated_by_future(
                                    planned_future_other_keys,
                                    cand_slot=slot,
                                    m_key=m_key,
                                    is_uncond=g_is_uncond,
                                    is_sync=h_is_sync,
                                    is_blocking=h_is_blk,
                                    cmd=oc,
                                    user_mixed_slots=user_mixed_slots,
                                )
                            ):
                                sim_other_keys.append(
                                    (slot, (m_key, g_is_uncond, h_is_sync, h_is_blk, oc))
                                )
                                if h_idx > effective_last_anchor.get(g_idx, -1):
                                    effective_last_anchor[g_idx] = h_idx
                    for g_idx, group in valid_groups:
                        m_key = group_matcher_keys[g_idx]
                        last_anc = effective_last_anchor.get(g_idx, -1)
                        hooks_list = group.get("hooks", [])
                        if not isinstance(hooks_list, list):
                            continue
                        # Retain ONLY a contiguous trailing suffix of non-blocking faulted pure
                        # slots with no opposite-platform command (R10-B2); stopping at the first
                        # non-eligible slot guarantees no intervening disabled placeholder is ever
                        # created behind a kept Phase-1b slot (strict single-pass idempotency!).
                        for h_idx in range(len(hooks_list) - 1, last_anc, -1):
                            handler = hooks_list[h_idx]
                            if not isinstance(handler, dict):
                                break
                            if (g_idx, h_idx) in replace_targets and replacement is not None:
                                break
                            if (g_idx, h_idx) in in_place_blocking_upgrades:
                                break
                            if (g_idx, h_idx) in retained_unchanged_slots:
                                break
                            kind, st, _ = handler_meta[(g_idx, h_idx)]
                            if (
                                kind == "pure"
                                and st == "fault"
                                and not is_blocking_failure_handler(handler)
                                and not _handler_other_platform_command(
                                    handler, is_windows=is_windows, canon_ev=canon_ev
                                )
                            ):
                                retained_unchanged_slots.add((g_idx, h_idx))
                                _record_retained_coverage(g_idx, h_idx, m_key, handler, st)
                            else:
                                break

                # Phase 1c: On unmanaged events, non-redundant pure slots before a trailing
                # non-pure handler (`h_idx < last_np`) are preserved to protect the
                # neighboring handler's Codex approval index (R19-N2, R20-N2). Seed
                # `unmanaged_preserved_current_keys` from ALL already-retained handlers
                # (including Phase 1a blocking faults — R23-N1), then apply the exact 4-way
                # (curr_covered, other_covered) policy so unique current-platform commands
                # stay intact (R22-N1) while duplicate current-platform OR opposite-platform
                # executions deduplicate cleanly to 1 (R21-N1, R23-N1).
                unmanaged_future_other_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
                if canon_ev is None:
                    unmanaged_preserved_current_keys: set[tuple[tuple[str, str], bool, str]] = set()
                    for g_idx, group in valid_groups:
                        m_key = group_matcher_keys[g_idx]
                        g_is_uncond = _is_unconditional_group(group, canon_ev)
                        for h_idx, handler in enumerate(group.get("hooks", [])):
                            if not isinstance(handler, dict) or not _is_command_handler(handler):
                                continue
                            slot = (g_idx, h_idx)
                            if slot in superseded_fixed_other_slots:
                                continue
                            # R36-N1: Seed unmanaged current-command tracking from BOTH
                            # unchanged retained handlers AND Phase-1a deduplicated fixed
                            # handlers (`planned_deduped_fixed_other_slots`) so Merge 1
                            # immediately deduplicates identical faulty active commands!
                            if slot in retained_unchanged_slots or (
                                slot in planned_deduped_fixed_other_slots
                            ):
                                eff_h = planned_deduped_fixed_other_slots.get(slot, handler)
                                eff_ret = _command(eff_h)
                                if eff_ret:
                                    unman_mkey = ("uncond", "") if g_is_uncond else m_key
                                    unmanaged_preserved_current_keys.add(
                                        (
                                            unman_mkey,
                                            eff_h.get("async") is not True,
                                            _other_cmd_key(eff_ret),
                                        )
                                    )
                                continue
                            kind, st, _ = handler_meta[slot]
                            if kind != "pure":
                                continue
                            h_is_sync = handler.get("async") is not True
                            # R35-N2: Include ALL non-retained unmanaged `pure` handlers with
                            # opposite-platform commands (both `h_idx < last_np` before trailing
                            # disabled placeholders AND `h_idx >= last_np` Pass-2 slots) so
                            # `[restricted, unconditional]` and `[unconditional, restricted]`
                            # deduplicate identically in both merge modes and both directions!
                            if (not only_broken and st != "fault") or st == "fault":
                                oc = _handler_other_platform_command(
                                    handler, is_windows=is_windows, canon_ev=canon_ev
                                )
                                if oc:
                                    unmanaged_future_other_keys.append(
                                        (
                                            slot,
                                            (
                                                m_key,
                                                g_is_uncond,
                                                h_is_sync,
                                                is_blocking_failure_handler(handler),
                                                oc,
                                            ),
                                        )
                                    )
                    for g_idx, group in valid_groups:
                        m_key = group_matcher_keys[g_idx]
                        g_is_uncond = _is_unconditional_group(group, canon_ev)
                        last_np = effective_last_non_pure_idx.get(g_idx, -1)
                        for h_idx, handler in enumerate(group.get("hooks", [])):
                            if not isinstance(handler, dict) or h_idx >= last_np:
                                continue
                            slot = (g_idx, h_idx)
                            if (
                                slot in retained_unchanged_slots
                                or slot in planned_deduped_fixed_other_slots
                                or slot in superseded_fixed_other_slots
                            ):
                                continue
                            kind, st, _ = handler_meta[slot]
                            if kind != "pure":
                                continue
                            h_is_sync = handler.get("async") is not True
                            unman_mkey = ("uncond", "") if g_is_uncond else m_key
                            is_unmanaged_covered = (
                                h_is_sync and unmanaged_sync_uncond_covered
                            ) or ((unman_mkey, h_is_sync) in unmanaged_covered_keys)
                            if not is_unmanaged_covered:
                                eff_curr = _command(handler)
                                curr_key = (unman_mkey, h_is_sync, _other_cmd_key(eff_curr))
                                other_cmd = _handler_other_platform_command(
                                    handler, is_windows=is_windows, canon_ev=canon_ev
                                )
                                curr_covered = (
                                    bool(eff_curr) and curr_key in unmanaged_preserved_current_keys
                                )
                                h_blk = is_blocking_failure_handler(handler)
                                other_covered = bool(other_cmd) and (
                                    _is_other_platform_covered(
                                        retained_other_platform_keys,
                                        m_key=m_key,
                                        is_uncond=g_is_uncond,
                                        is_sync=h_is_sync,
                                        is_blocking=h_blk,
                                        cmd=other_cmd,
                                        cand_slot=(g_idx, h_idx),
                                        user_mixed_slots=user_mixed_slots,
                                    )
                                    or _is_strictly_dominated_by_future(
                                        unmanaged_future_other_keys,
                                        cand_slot=(g_idx, h_idx),
                                        m_key=m_key,
                                        is_uncond=g_is_uncond,
                                        is_sync=h_is_sync,
                                        is_blocking=h_blk,
                                        cmd=other_cmd,
                                        user_mixed_slots=user_mixed_slots,
                                    )
                                    or _is_other_platform_covered(
                                        {
                                            key
                                            for f_slot, key in unmanaged_future_other_keys
                                            if f_slot < (g_idx, h_idx)
                                        },
                                        m_key=m_key,
                                        is_uncond=g_is_uncond,
                                        is_sync=h_is_sync,
                                        is_blocking=h_blk,
                                        cmd=other_cmd,
                                    )
                                )
                                if curr_covered and (not other_cmd or other_covered):
                                    continue
                                if not curr_covered and other_covered:
                                    planned_unmanaged_deduped[(g_idx, h_idx)] = (
                                        _preserve_for_current_platform_only(
                                            handler, is_windows=is_windows
                                        )
                                    )
                                    has_retained_tokenpak = True
                                    if eff_curr:
                                        unmanaged_preserved_current_keys.add(curr_key)
                                elif curr_covered and not other_covered:
                                    continue
                                else:
                                    retained_unchanged_slots.add((g_idx, h_idx))
                                    _record_retained_coverage(g_idx, h_idx, m_key, handler, st)
                                    if eff_curr:
                                        unmanaged_preserved_current_keys.add(curr_key)
                if canon_ev is not None:
                    break
                # R41-N1: Only slots that will ACTUALLY survive Pass 2 (not already covered
                # by an earlier retained slot, earlier `planned_unmanaged_deduped` slot that
                # would reclaim its opposite-platform command if the later dedicated copy were
                # superseded, earlier Pass-2 survivor, immutable mixed/stronger retained slot,
                # or strict dominance in `unmanaged_future_other_keys`) may enter
                # `next_unman_pass2_emitters`.
                sim_p2_cov: list[tuple[tuple[int, int], _OtherPlatformKey]] = list(
                    retained_other_platform_keys
                )
                deduped_orig_other_keys: list[tuple[tuple[int, int], _OtherPlatformKey]] = [
                    (pf_slot, pf_key)
                    for pf_slot, pf_key in planned_future_other_keys
                    if pf_slot in planned_unmanaged_deduped
                ]
                next_unman_pass2_emitters: list[tuple[tuple[int, int], _OtherPlatformKey]] = []
                for pf_slot, pf_key in planned_future_other_keys:
                    if pf_slot in planned_unmanaged_deduped:
                        continue
                    pf_mkey, pf_uncond, pf_sync, pf_blk, pf_oc = pf_key
                    if pf_slot in retained_unchanged_slots:
                        if not any(
                            ug == pf_slot[0] and uh > pf_slot[1] for ug, uh in user_mixed_slots
                        ):
                            next_unman_pass2_emitters.append((pf_slot, pf_key))
                        continue
                    cov_for_pf: list[tuple[tuple[int, int], _OtherPlatformKey]] = [
                        (r_slot, r_key)
                        for r_slot, r_key in sim_p2_cov
                        if r_slot < pf_slot
                        or r_slot not in phase1a_slots
                        or handler_meta[r_slot][0] == "mixed"
                        or r_key[3]
                        or (r_key[1] and not pf_uncond)
                    ] + [
                        (d_slot, d_key)
                        for d_slot, d_key in deduped_orig_other_keys
                        if d_slot < pf_slot
                    ]
                    if not _is_other_platform_covered(
                        cov_for_pf,
                        m_key=pf_mkey,
                        is_uncond=pf_uncond,
                        is_sync=pf_sync,
                        is_blocking=pf_blk,
                        cmd=pf_oc,
                        cand_slot=pf_slot,
                        user_mixed_slots=user_mixed_slots,
                    ) and not _is_strictly_dominated_by_future(
                        unmanaged_future_other_keys,
                        cand_slot=pf_slot,
                        m_key=pf_mkey,
                        is_uncond=pf_uncond,
                        is_sync=pf_sync,
                        is_blocking=pf_blk,
                        cmd=pf_oc,
                        user_mixed_slots=user_mixed_slots,
                    ):
                        next_unman_pass2_emitters.append((pf_slot, pf_key))
                        sim_p2_cov.append((pf_slot, pf_key))
                curr_p2_set = frozenset(s for s, _ in unmanaged_pass2_other_emitters)
                next_p2_set = frozenset(s for s, _ in next_unman_pass2_emitters)
                if next_p2_set == curr_p2_set:
                    break
                if next_p2_set in seen_unman_pass2_sets:
                    stable_p2_set = curr_p2_set & next_p2_set
                    if stable_p2_set == curr_p2_set:
                        break
                    seen_unman_pass2_sets.add(curr_p2_set)
                    unmanaged_pass2_other_emitters = [
                        e for e in unmanaged_pass2_other_emitters if e[0] in stable_p2_set
                    ]
                    continue
                seen_unman_pass2_sets.add(curr_p2_set)
                unmanaged_pass2_other_emitters = next_unman_pass2_emitters

        # Pass 2 (R31-B2): Compute a complete per-slot outcome table for each group FIRST,
        # THEN compact only removed slots strictly after the last surviving anchor!
        # That guarantees Pass-2 opposite-platform-only emissions, surviving user/mixed
        # handlers, and surviving approved TokenPak handlers can NEVER shift positional
        # approval keys (`{event}:{g}:{h}`).
        kept_groups: list[HookGroup] = []
        kept_groups_repaired_src_slots: list[dict[int, tuple[int, int] | None]] = []
        for g_idx, group in valid_groups:
            extra_sync_entries: list[HookEntry] = []
            m_key = group_matcher_keys[g_idx]
            g_is_uncond = _is_unconditional_group(group, canon_ev)
            # Each tuple: (h_idx, orig_handler, emitted_or_none, is_superseded_fixed, is_strong_anchor, is_approved_anchor)
            slot_outcomes: list[
                tuple[int, dict[str, object], HookEntry | None, bool, bool, bool]
            ] = []
            for h_idx, handler in enumerate(group.get("hooks", [])):
                if not isinstance(handler, dict):
                    continue
                slot = (g_idx, h_idx)
                kind, st, _ = handler_meta[slot]
                if slot in superseded_fixed_other_slots:
                    slot_outcomes.append((h_idx, handler, None, True, False, False))
                    continue
                if kind in ("user", "mixed", "disabled", "other_platform"):
                    slot_outcomes.append((h_idx, handler, handler, False, True, True))
                    continue
                if is_uninstall:
                    slot_outcomes.append((h_idx, handler, None, False, False, False))
                    continue
                if slot in planned_replacements:
                    in_place, extra_sync = planned_replacements[slot]
                    if extra_sync is not None:
                        extra_sync_entries.append(extra_sync)
                    has_opp = bool(
                        _handler_other_platform_command(
                            in_place, is_windows=is_windows, canon_ev=canon_ev
                        )
                    )
                    same_act_decl = st == "verified" and _normalized_active_approval_tuple(
                        in_place, effective_cmd=_command(in_place), canon_ev=canon_ev
                    ) == _normalized_active_approval_tuple(
                        handler, effective_cmd=_command(handler), canon_ev=canon_ev
                    )
                    slot_outcomes.append(
                        (h_idx, handler, in_place, False, has_opp, has_opp or same_act_decl)
                    )
                    continue
                if slot in planned_deduped_fixed_other_slots:
                    deduped_entry = planned_deduped_fixed_other_slots[slot]
                    slot_outcomes.append((h_idx, handler, deduped_entry, False, False, True))
                    continue
                if slot in retained_unchanged_slots:
                    has_opp = bool(
                        _handler_other_platform_command(
                            handler, is_windows=is_windows, canon_ev=canon_ev
                        )
                    )
                    slot_outcomes.append((h_idx, handler, handler, False, has_opp, True))
                    continue
                if slot in planned_unmanaged_deduped:
                    slot_outcomes.append(
                        (h_idx, handler, planned_unmanaged_deduped[slot], False, True, True)
                    )
                    continue
                # Non-selected pure slot (including superseded verified continuing slots):
                # preserve independent opposite-platform coverage via
                # `_preserve_for_other_platform_only` if not semantically covered or
                # strictly dominated; otherwise mark removable for Step-2 anchoring.
                is_superseded_ver_cont = slot in superseded_verified_continue_slots
                can_drop_or_preserve = (
                    is_superseded_ver_cont or (not only_broken and st != "fault") or st == "fault"
                )
                if not can_drop_or_preserve:
                    slot_outcomes.append((h_idx, handler, handler, False, True, True))
                    continue
                h_is_sync = handler.get("async") is not True
                h_is_blocking = is_blocking_failure_handler(handler)
                other_cmd = _handler_other_platform_command(
                    handler, is_windows=is_windows, canon_ev=canon_ev
                )
                if (
                    (
                        canon_ev is None
                        or has_retained_tokenpak
                        or bool(superseded_fixed_other_slots)
                    )
                    and other_cmd
                    and not _is_other_platform_covered(
                        retained_other_platform_keys,
                        m_key=m_key,
                        is_uncond=g_is_uncond,
                        is_sync=h_is_sync,
                        is_blocking=h_is_blocking,
                        cmd=other_cmd,
                        cand_slot=slot,
                        user_mixed_slots=user_mixed_slots,
                    )
                    and not _is_strictly_dominated_by_future(
                        unmanaged_future_other_keys
                        if canon_ev is None
                        else planned_future_other_keys,
                        cand_slot=slot,
                        m_key=m_key,
                        is_uncond=g_is_uncond,
                        is_sync=h_is_sync,
                        is_blocking=h_is_blocking,
                        cmd=other_cmd,
                        user_mixed_slots=user_mixed_slots,
                    )
                ):
                    preserved_other = _preserve_for_other_platform_only(
                        handler, is_windows=is_windows, other_cmd=other_cmd
                    )
                    retained_other_platform_keys.append(
                        (slot, (m_key, g_is_uncond, h_is_sync, h_is_blocking, other_cmd))
                    )
                    if not is_windows:
                        events_with_dedicated_windows.add(event)
                    slot_outcomes.append((h_idx, handler, preserved_other, False, True, True))
                else:
                    # R38-B2: If Pass 2 dropped *slot*'s opposite-platform execution solely
                    # because a portable replacement's fallback command in
                    # `retained_other_platform_keys` covered it, mark that replacement slot
                    # promised so post-merge suppression NEVER removes its fallback coverage!
                    if rep_fallback_slot_set and other_cmd:
                        non_rf_retained = [
                            e
                            for e in retained_other_platform_keys
                            if e[0] not in rep_fallback_slot_set
                        ]
                        if not _is_other_platform_covered(
                            non_rf_retained,
                            m_key=m_key,
                            is_uncond=g_is_uncond,
                            is_sync=h_is_sync,
                            is_blocking=h_is_blocking,
                            cmd=other_cmd,
                            cand_slot=slot,
                            user_mixed_slots=user_mixed_slots,
                        ) and not _is_strictly_dominated_by_future(
                            unmanaged_future_other_keys
                            if canon_ev is None
                            else planned_future_other_keys,
                            cand_slot=slot,
                            m_key=m_key,
                            is_uncond=g_is_uncond,
                            is_sync=h_is_sync,
                            is_blocking=h_is_blocking,
                            cmd=other_cmd,
                            user_mixed_slots=user_mixed_slots,
                        ):
                            for rf_slot, rf_key in retained_other_platform_keys:
                                if rf_slot in rep_fallback_slot_set and _is_other_platform_covered(
                                    [(rf_slot, rf_key)],
                                    m_key=m_key,
                                    is_uncond=g_is_uncond,
                                    is_sync=h_is_sync,
                                    is_blocking=h_is_blocking,
                                    cmd=other_cmd,
                                    cand_slot=slot,
                                    user_mixed_slots=user_mixed_slots,
                                ):
                                    rep_fallback_promised_slots.add(rf_slot)
                    slot_outcomes.append((h_idx, handler, None, False, False, False))

            # R31-B2 / R32-B3: Never compact ANY removed slot strictly before a surviving
            # approved handler (including after stale Windows Bash handlers!) so Codex's
            # positional approval keys (`{event}:{g}:{h}`) stay permanently APPROVED.
            last_approved_anchor = max(
                (
                    idx
                    for idx, _, emitted, _, _, is_approved in slot_outcomes
                    if emitted is not None and is_approved
                ),
                default=-1,
            )
            kept: list[HookEntry] = []
            repaired_src_slots: dict[int, tuple[int, int] | None] = {}
            if is_uninstall:
                for _, _, emitted, _, _, _ in slot_outcomes:
                    if emitted is not None:
                        kept.append(emitted)
            else:
                for h_idx, orig_handler, emitted, _, _, _ in slot_outcomes:
                    if emitted is not None:
                        out_idx = len(kept)
                        kept.append(emitted)
                        if (
                            g_idx,
                            h_idx,
                        ) in planned_replacements and not _handler_other_platform_command(
                            orig_handler, is_windows=is_windows, canon_ev=canon_ev
                        ):
                            repaired_src_slots[out_idx] = (g_idx, h_idx)
                    elif h_idx < last_approved_anchor:
                        kept.append(_disabled_placeholder(orig_handler))
            for extra_h in extra_sync_entries:
                repaired_src_slots[len(kept)] = None
                kept.append(extra_h)
            kept_groups.append({**group, "hooks": kept})
            kept_groups_repaired_src_slots.append(repaired_src_slots)
        # R38-B2: Materialize suppressible repaired slots ONLY AFTER all groups finish Pass 2
        # so cross-group Pass-2 dependencies (`rep_fallback_promised_slots`) are completely
        # order-independent.
        kept_groups_repaired_no_orig_other: list[set[int]] = [
            {
                out_idx
                for out_idx, src_slot in src_map.items()
                if src_slot is None or src_slot not in rep_fallback_promised_slots
            }
            for src_map in kept_groups_repaired_src_slots
        ]
        restrict_fallback_to_repaired = only_broken or is_mixed_event
        if not is_windows and not is_uninstall:
            # R16-N3 / R35-B2 / R36-B2 / R37-B1 / R38-B1 / R38-B2: Suppress cross-matcher
            # bare POSIX fallback ONLY when an INDEPENDENT, unsuppressed valid Windows
            # TokenPak provider survives in `kept_groups`. Never let a Windows-only USER hook
            # cause POSIX merge to emit `commandWindows: " "` (which Windows treats as an
            # explicit opt-out, R38-B1 / R23-B1), and never suppress a portable replacement
            # in `rep_fallback_promised_slots` (R37-B1 / R38-B2).
            def _is_posix_only_suppressible(g_pos: int, h_i: int, h_obj: object) -> bool:
                rep_s = kept_groups_repaired_no_orig_other[g_pos]
                if restrict_fallback_to_repaired and h_i not in rep_s:
                    return False
                if not isinstance(h_obj, dict) or not _is_command_handler(h_obj):
                    return False
                if any(h_obj.get(k) is not None for k in ("commandWindows", "command_windows")):
                    return False
                rc = h_obj.get("command")
                return isinstance(rc, str) and (
                    is_tokenpak_bash_hook_command(rc, windows=True)
                    or (
                        looks_posix_only_command(rc) and is_tokenpak_hook_command(rc, windows=False)
                    )
                )

            def _is_posix_repaired_portable_suppressible(
                g_pos: int, h_i: int, h_obj: object
            ) -> bool:
                rep_s = kept_groups_repaired_no_orig_other[g_pos]
                if h_i not in rep_s:
                    return False
                if not isinstance(h_obj, dict) or not _is_command_handler(h_obj):
                    return False
                if any(h_obj.get(k) is not None for k in ("commandWindows", "command_windows")):
                    return False
                rc = h_obj.get("command")
                return isinstance(rc, str) and is_tokenpak_hook_command(rc, windows=False)

            has_indep_win_tpk = any(
                isinstance(oh, dict)
                and _is_command_handler(oh)
                and oi not in kept_groups_repaired_no_orig_other[og]
                and not _is_posix_only_suppressible(og, oi, oh)
                and (oc := _handler_other_platform_command(oh, is_windows=False, canon_ev=canon_ev))
                and _is_valid_other_platform_tpk_cmd(oc, is_windows=False, canon_ev=canon_ev)
                for og, ogrp in enumerate(kept_groups)
                for oi, oh in enumerate(
                    ogrp.get("hooks") if isinstance(ogrp.get("hooks"), list) else ()
                )
            )
            if has_indep_win_tpk:
                for g_pos, grp in enumerate(kept_groups):
                    grp_hooks = grp.get("hooks")
                    if not isinstance(grp_hooks, list):
                        continue
                    for idx, h in enumerate(grp_hooks):
                        if _is_posix_only_suppressible(
                            g_pos, idx, h
                        ) or _is_posix_repaired_portable_suppressible(g_pos, idx, h):
                            opted_out: HookEntry = {
                                k: v for k, v in h.items() if k != "command_windows"
                            }
                            opted_out["commandWindows"] = " "
                            grp_hooks[idx] = opted_out
        elif is_windows and not is_uninstall:
            # R35-B2 / R36-B2 / R37-B1 / R37-N1 / R38-B2 / R38-N1: Move bare Windows-only
            # TokenPak handlers into `commandWindows` with `command: ""` when ANY independent
            # POSIX provider survives (including POSIX-only user hooks `R37-N1`, which do NOT
            # trigger POSIX opt-out), AND move newly repaired non-promised portable slots into
            # `commandWindows` with `command: ""` when an independent valid POSIX TokenPak or
            # immutable `mixed` handler survives (`R38-N1`), while `rep_fallback_promised_slots`
            # guarantees `R37-B1` and `R38-B2` never drop to 0 POSIX blockers.
            def _is_win_only_suppressible(g_pos: int, h_i: int, h_obj: object) -> bool:
                rep_s = kept_groups_repaired_no_orig_other[g_pos]
                if restrict_fallback_to_repaired and h_i not in rep_s:
                    return False
                if not isinstance(h_obj, dict) or not _is_command_handler(h_obj):
                    return False
                if any(h_obj.get(k) is not None for k in ("commandWindows", "command_windows")):
                    return False
                rc = h_obj.get("command")
                return (
                    isinstance(rc, str)
                    and is_tokenpak_hook_command(rc, windows=True)
                    and _looks_windows_only_command(rc)
                )

            def _is_win_repaired_portable_suppressible(g_pos: int, h_i: int, h_obj: object) -> bool:
                rep_s = kept_groups_repaired_no_orig_other[g_pos]
                if h_i not in rep_s:
                    return False
                if not isinstance(h_obj, dict) or not _is_command_handler(h_obj):
                    return False
                if any(h_obj.get(k) is not None for k in ("commandWindows", "command_windows")):
                    return False
                rc = h_obj.get("command")
                return isinstance(rc, str) and is_tokenpak_hook_command(rc, windows=True)

            has_indep_posix_tpk = any(
                isinstance(oh, dict)
                and _is_command_handler(oh)
                and oi not in kept_groups_repaired_no_orig_other[og]
                and not _is_win_only_suppressible(og, oi, oh)
                and (oc := _handler_other_platform_command(oh, is_windows=True, canon_ev=canon_ev))
                and _is_valid_other_platform_tpk_cmd(oc, is_windows=True, canon_ev=canon_ev)
                for og, ogrp in enumerate(kept_groups)
                for oi, oh in enumerate(
                    ogrp.get("hooks") if isinstance(ogrp.get("hooks"), list) else ()
                )
            )
            has_indep_posix_any = has_indep_posix_tpk or any(
                isinstance(oh, dict)
                and _is_command_handler(oh)
                and oi not in kept_groups_repaired_no_orig_other[og]
                and not _is_win_only_suppressible(og, oi, oh)
                and is_explicitly_disabled_on_windows(oh, is_windows=True)
                and _handler_has_posix_command(oh)
                for og, ogrp in enumerate(kept_groups)
                for oi, oh in enumerate(
                    ogrp.get("hooks") if isinstance(ogrp.get("hooks"), list) else ()
                )
            )
            if has_indep_posix_any:
                for g_pos, grp in enumerate(kept_groups):
                    grp_hooks = grp.get("hooks")
                    if not isinstance(grp_hooks, list):
                        continue
                    for idx, h in enumerate(grp_hooks):
                        if _is_win_only_suppressible(g_pos, idx, h) or (
                            has_indep_posix_tpk
                            and _is_win_repaired_portable_suppressible(g_pos, idx, h)
                        ):
                            raw_cmd = cast(str, h["command"])
                            win_only: HookEntry = {
                                k: v for k, v in h.items() if k != "command_windows"
                            }
                            win_only["command"] = ""
                            win_only["commandWindows"] = raw_cmd
                            grp_hooks[idx] = win_only
        while kept_groups and not kept_groups[-1]["hooks"]:
            kept_groups.pop()  # An empty group before another one holds its place.
        merged[event] = kept_groups
    for event, groups in new["hooks"].items() if not only_broken else ():
        if event in mixed_events or event in disabled_events:
            continue
        if not any(True for _ in _own_commands({"hooks": {event: merged.get(event)}})):
            to_append = groups
            existing_ev_groups = merged.get(event) or []
            if not is_windows:
                if event in events_with_dedicated_windows:
                    # Dedicated Windows coverage already exists for *event*; explicitly opt
                    # the newly appended POSIX handler out on Windows so Windows never sees
                    # a stale bash fallback alongside the dedicated Windows handler (R13-N1).
                    # NOTE (R38-B1 / R23-B1): Never add `commandWindows: " "` solely for a
                    # Windows-only USER hook, because Windows treats `commandWindows: " "` on
                    # a TokenPak handler as an explicit opt-out and would skip Windows install!
                    to_append = [
                        {
                            **grp,
                            "hooks": [
                                {**h, "commandWindows": " "}
                                if isinstance(h, dict) and _is_command_handler(h)
                                else h
                                for h in grp.get("hooks", [])
                            ],
                        }
                        if isinstance(grp, dict) and isinstance(grp.get("hooks"), list)
                        else grp
                        for grp in groups
                    ]
            elif any(
                isinstance(oh, dict)
                and _is_command_handler(oh)
                and is_explicitly_disabled_on_windows(oh, is_windows=True)
                and _handler_has_posix_command(oh)
                for ogrp in existing_ev_groups
                for oh in (ogrp.get("hooks") if isinstance(ogrp.get("hooks"), list) else ())
            ):
                to_append = [
                    {
                        **grp,
                        "hooks": [
                            {
                                **{k: v for k, v in h.items() if k != "command_windows"},
                                "command": "",
                                "commandWindows": h["command"],
                            }
                            if isinstance(h, dict)
                            and _is_command_handler(h)
                            and not any(
                                h.get(k) is not None for k in ("commandWindows", "command_windows")
                            )
                            and isinstance(h.get("command"), str)
                            and is_tokenpak_hook_command(h["command"], windows=True)
                            and _looks_windows_only_command(h["command"])
                            else h
                            for h in grp.get("hooks", [])
                        ],
                    }
                    if isinstance(grp, dict) and isinstance(grp.get("hooks"), list)
                    else grp
                    for grp in groups
                ]
            merged.setdefault(event, []).extend(to_append)

    document: dict[str, object] = {"hooks": {e: g for e, g in merged.items() if g}}
    if isinstance(existing.get("description"), str):
        document = {"description": existing["description"], **document}
    return cast(HooksDocument, document)


def _works(event: str, groups: object) -> bool:
    if not isinstance(groups, list):
        return False
    return _event_has_verified_current_platform_coverage(
        event, groups, is_windows=(os.name == "nt"), require_event_match=True
    )


def ensure_hooks_feature_enabled() -> bool:
    """Enable hooks using the active public Codex configuration."""
    return _ensure_hooks_feature_enabled()


def _ensure_hooks_feature_enabled(codex_home: Path | None = None) -> bool:
    """Enable the ``hooks`` feature via ``codex features enable``.

    Uses the Codex-native command rather than hand-writing config.toml,
    so we inherit any future config-schema changes for free. Idempotent.

    Also suppresses the "Under-development features enabled" warning,
    since Codex re-prints it on every session otherwise — the user has
    explicitly opted in by installing the companion.
    """
    try:
        result = subprocess.run(
            [_resolve_codex_cli(), "features", "enable", "hooks"],
            capture_output=True,
            env=_codex_env(codex_home),
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"tokenpak: codex not available: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(
            f"tokenpak: failed to enable hooks feature: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return False

    if codex_home is None:
        _suppress_unstable_warning()
    else:
        _suppress_unstable_warning(codex_home)
    return True


_UNSTABLE_KEY = "suppress_unstable_features_warning"
_UNSTABLE_SETTING = f"{_UNSTABLE_KEY} = true"


def _has_unstable_setting(config_path: Path) -> bool:
    """Whether the config has the line of :func:`_suppress_unstable_warning`."""
    text = _files.read_text(config_path) if config_path.exists() else ""
    lines = _managed_sections.hide_toml_values(text).removeprefix("\ufeff").split("\n")
    return any(line.strip() == _UNSTABLE_SETTING for line in lines)


def _suppress_unstable_warning(codex_home: Path | None = None) -> None:
    """Add the warning suppression to the selected ``config.toml``.

    Best-effort: if the file can't be read/written we stay silent rather
    than fail the install. The warning is cosmetic.
    """
    config_path = _selected_codex_home(codex_home) / "config.toml"
    _files.clear(config_path)
    try:
        data = _files.read_bytes(config_path) if config_path.exists() else b""
    except OSError:
        return
    mark, content = _managed_sections.split_bom(data.decode("utf-8", "surrogateescape"))

    if _managed_sections.edit_top_level(content, [_UNSTABLE_KEY], lambda _, line: line)[2]:
        return

    # After the comment at the start. A later place can be inside a value of many lines.
    lines = _managed_sections.lines_of(content)
    place = next((i for i, line in enumerate(lines) if not line.startswith("#")), len(lines))
    newline = _managed_sections.newline_of(content)
    if place and not lines[place - 1].endswith("\n"):
        lines[place - 1] += newline
    lines.insert(place, _UNSTABLE_SETTING + newline)
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        text = mark + "".join(lines)
        _files.write_bytes(config_path, text.encode("utf-8", "surrogateescape"))
    except OSError:
        pass
