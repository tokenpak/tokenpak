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

from tokenpak._python_spawn import python_spawn_prefix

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
# Each version of TokenPak started a file or a module of this package.
_OWN_COMMAND = re.compile(r"tokenpak[\\/.]+companion[\\/.]+codex\b")
# ASCII characters that a shell does not take as they are in a path.
_SHELL_SPECIAL = re.compile(r"[^\w@%+=:,./~\x80-\U0010ffff-]")


def _hook_command(event: str, script: Path, *, windows: bool = os.name == "nt") -> str:
    """The command that Codex gives to ``cmd /C`` or to ``$SHELL -lc``."""
    if windows:
        executable, *flags = python_spawn_prefix()
        if re.search(r"[^\w:\\/.~-]", executable):
            executable = f'"{executable}"'  # cmd also splits at & and (.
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
    ``bash`` and a complete path are judged.
    """
    windows = os.name == "nt"
    if windows:
        words = [w.replace('"', "") for w in re.findall(r'(?:"[^"]*"|[^\s"])+', command)]
    else:
        try:
            words = shlex.split(command)
        except ValueError:
            return None
    program = words[0] if words else ""
    if windows and program.lower() in ("bash", "bash.exe"):
        return "it starts bash, and on Windows that is often the starter of WSL"
    if program == "bash" and shutil.which(program) is None:
        return "there is no program bash"
    if _is_complete(program) and shutil.which(program) is None:
        return f"there is no program {program}"
    for word in words[1:]:
        if word.endswith(".sh") and _is_complete(word) and not os.path.isfile(word):
            return f"there is no file {word}"
    return None


def _is_complete(path: str) -> bool:
    """A path that needs no current folder and has no text that the shell replaces."""
    if any(sign in path for sign in ("%" if os.name == "nt" else "$`*?")):
        return False
    return os.path.isabs(path) and (sys.platform != "win32" or bool(os.path.splitdrive(path)[0]))


def _command(handler: Mapping[str, object]) -> str:
    """The command that Codex starts on this computer."""
    command = handler.get("command")
    if os.name == "nt":
        command = handler.get("commandWindows", handler.get("command_windows")) or command
    return command if isinstance(command, str) else ""


def _own_commands(document: object) -> Iterator[tuple[str, str]]:
    """The event and the command of each tokenpak hook, also if a part of hooks.json is wrong."""
    events = document.get("hooks") if isinstance(document, dict) else None
    for event, groups in events.items() if isinstance(events, dict) else ():
        for group in groups if isinstance(groups, list) else ():
            entries = group.get("hooks") if isinstance(group, dict) else None
            for entry in entries if isinstance(entries, list) else ():
                command = _command(entry) if isinstance(entry, dict) else ""
                if _OWN_COMMAND.search(command):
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


def _needs_windows_hook_refresh(hooks_path: Path) -> bool:
    """Whether Windows cannot start a TokenPak hook of this file.

    Codex asks the user again to trust a changed hook, so a good one must stay as it is.
    """
    if os.name != "nt":
        return False
    try:
        document = _load_document(hooks_path)
    except (OSError, ValueError):
        return False
    return any(_hook_fault(command) for _, command in _own_commands(document))


def install_hooks(target: str = "global") -> Path:
    """Write hooks.json using the active public Codex configuration."""
    return _install_hooks(target)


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

    new_hooks = generate_hooks_json()

    before = None
    if hooks_path.exists():
        content = _files.read_bytes(hooks_path)
        try:
            before = _decode(content)
            loaded: object = json.loads(before.removeprefix("\ufeff"))
            if not isinstance(loaded, dict):
                raise TypeError("hooks.json root must be an object")
            merged = _merge_hooks(cast(dict[str, object], loaded), new_hooks, only_broken)
        except (KeyError, RecursionError, TypeError, ValueError):
            copies = (hooks_path.with_name(f"hooks.json.invalid{n or ''}") for n in count())
            copy = next(path for path in copies if not os.path.lexists(path))
            shutil.copy2(hooks_path, copy)
            print(f"tokenpak: hooks.json was not valid. A copy is in {copy}", file=sys.stderr)
            merged = new_hooks
    else:
        merged = new_hooks

    text = json.dumps(merged, indent=2) + "\n"
    if before is None or text != _files.plain_text(before):
        # Codex does not accept a byte order mark in this file.
        _files.write_text(hooks_path, text, keep_mark=False)
    return hooks_path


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
    merged: dict[str, list[HookGroup]] = {}
    for event, groups in old.items() if isinstance(old, dict) else ():
        if not isinstance(groups, list):
            continue
        ours = new["hooks"].get(event)
        entry = cast("list[HookEntry]", ours[0]["hooks"])[0] if ours else None
        if only_broken and _works(event, groups):
            entry = None
        kept_groups: list[HookGroup] = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                continue
            kept: list[HookEntry] = []
            for handler in group.get("hooks", []):
                if not isinstance(handler, dict):
                    continue
                command = _command(handler)
                if not _OWN_COMMAND.search(command):
                    kept.append(handler)
                elif only_broken and not _hook_fault(command):
                    kept.append(handler)
                elif entry is not None:
                    kept.append(entry)
                    entry = None
            kept_groups.append({**group, "hooks": kept})
        while kept_groups and not kept_groups[-1]["hooks"]:
            kept_groups.pop()  # An empty group before another one holds its place.
        merged[event] = kept_groups
    for event, groups in new["hooks"].items() if not only_broken else ():
        if not any(True for _ in _own_commands({"hooks": {event: merged.get(event)}})):
            merged.setdefault(event, []).extend(groups)

    document: dict[str, object] = {"hooks": {e: g for e, g in merged.items() if g}}
    if isinstance(existing.get("description"), str):
        document = {"description": existing["description"], **document}
    return cast(HooksDocument, document)


def _works(event: str, groups: object) -> bool:
    return any(not _hook_fault(line) for _, line in _own_commands({"hooks": {event: groups}}))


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


def _suppress_unstable_warning(codex_home: Path | None = None) -> None:
    """Add the warning suppression to the selected ``config.toml``.

    Best-effort: if the file can't be read/written we stay silent rather
    than fail the install. The warning is cosmetic.
    """
    config_path = _selected_codex_home(codex_home) / "config.toml"
    try:
        content = _files.read_text(config_path) if config_path.exists() else ""
    except OSError:
        return

    if "suppress_unstable_features_warning" in content:
        return

    # After the comment at the start. A later place can be inside a value of many lines.
    lines = content.split("\n")
    place = next((i for i, line in enumerate(lines) if not line.startswith("#")), len(lines))
    lines.insert(place, "suppress_unstable_features_warning = true")
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        _files.write_text(config_path, "\n".join(lines).rstrip("\n") + "\n")
    except OSError:
        pass
