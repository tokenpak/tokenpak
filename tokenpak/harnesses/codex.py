# SPDX-License-Identifier: Apache-2.0
"""Built-in Codex CLI HarnessAdapter (Design D2b — user's own CODEX_HOME, per-launch opt-in).

Follows Design D2b and empirical P0 qualification results:
- Uses the user's own ``CODEX_HOME`` and profile (never creates a separate Codex home).
- Normal per-launch runs write ZERO files into ``CODEX_HOME`` or any client home.
- Routes per launch via ``-c model_provider="tokenpak"`` with
  ``requires_openai_auth=true`` and ``supports_websockets=false`` (preserving
  ChatGPT OAuth subscriptions alongside API-key auth).
- Passes ``--no-daemon`` on local interactive launches and refuses remote attachment.
- Declares all 5 lifecycle hooks via ``-c hooks.<Event>=...``; rules travel via the
  approved ``SessionStart`` hook's ``additionalContext`` (never ``developer_instructions``).
- NEVER writes ``hooks.state`` and NEVER emits permission-bypass flags.
- Refuses headless guard-required launches before the first request if hook trust is missing.
- Preserves existing non-TokenPak hooks (such as external ``codex-hook.cmd``) in place
  and moves stale Windows ``bash`` hook repair to explicit ``tokenpak doctor --fix``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from tokenpak._python_spawn import python_module_command, python_spawn_prefix
from tokenpak.core.atomic_config_io import (
    SymlinkPolicy,
    atomic_write_text,
    external_state_dir_for,
    locked,
)
from tokenpak.core.harness import (
    HARNESS_API_VERSION,
    ClientProfile,
    ContextBridgeSupport,
    DetectionResult,
    DoctorCheck,
    EditOp,
    EditOpKind,
    EditPlan,
    EditPlanRequest,
    HookTrustState,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchRequest,
    NativeApproval,
    RoutingSurface,
    VerifyResult,
)
from tokenpak.harnesses._common import (
    has_no_url_secret,
    is_default_on,
    launch_run_dir,
    read_json_tolerant,
    user_home,
    which_binary,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[import-not-found]

_HOOK_EVENTS: tuple[str, ...] = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
)

_HOOK_EVENTS_CANONICAL: dict[str, str] = {ev.lower(): ev for ev in _HOOK_EVENTS}

_HOOK_EVENT_CAMEL: frozenset[str] = frozenset(
    {"sessionStart", "userPromptSubmit", "preToolUse", "postToolUse", "stop"}
)

_HOOK_EVENT_CAMEL_MAP: dict[str, str] = {ev.lower(): ev for ev in _HOOK_EVENT_CAMEL}
_HOOK_EVENT_TOKEN_RE = re.compile(
    r"(?:^|[:/\\\s=\"'])(sessionStart|userPromptSubmit|preToolUse|postToolUse|stop)(?:[:/\\\s\"']|$)",
    re.I,
)
_COMMAND_FIELDS: tuple[str, ...] = (
    "command",
    "commandWindows",
    "command_windows",
    "cmd",
    "argv",
)

_HOOK_RUNNER_MODULE = "tokenpak.companion.codex.hook_runner"
_MCP_SERVER_NAME = "tokenpak-companion"
_MCP_SERVER_MODULE = "tokenpak.companion.mcp.server"
_MODEL_PROVIDER_NAME = "tokenpak"
_SESSION_DIR_ENV = "TOKENPAK_COMPANION_SESSION_DIR"

_VALUE_TAKING_OPTIONS: frozenset[str] = frozenset(
    {
        "-c",
        "--config",
        "-p",
        "--profile",
        "-m",
        "--model",
        "-C",
        "--cd",
        "-a",
        "--ask-for-approval",
        "-s",
        "--sandbox",
        "-i",
        "--image",
        "--add-dir",
        "--enable",
        "--disable",
        "--env",
        "--local-provider",
        "--remote",
        "--remote-auth-token-env",
    }
)

_NON_INTERACTIVE_FLAGS: frozenset[str] = frozenset({"--help", "-h", "--version", "-V"})

_NON_INTERACTIVE_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "exec",
        "e",
        "app-server",
        "mcp",
        "review",
        "sandbox",
        "login",
        "logout",
        "features",
        "help",
    }
)

_REMOTE_ATTACHMENT_FLAGS: frozenset[str] = frozenset(
    {"--remote", "--remote-agent", "--remote-control", "--remote-auth-token-env"}
)
_REMOTE_ATTACHMENT_SUBCOMMANDS: frozenset[str] = frozenset({"remote-control"})

_P0_GAP_DISCLOSURE = (
    "Disclosed P0 gaps: interactive /hooks approval (P0 2d) and post-approval "
    "SessionStart additionalContext live delivery (P0 4b) require one-time manual "
    "approval in Codex /hooks TUI (NOT TESTABLE headless); per-launch CLI skills are "
    "not supported by Codex CLI flags (skills/extraRoots/set applies to app-server only)."
)

_TOKENPAK_MANAGED_AGENTS_SNIPPET = (
    "## TokenPak Companion\n"
    "Use TokenPak companion MCP tools (`journal_read`, `journal_write`, `load_capsule`, "
    "`load_pak`, `vault_search`, `resolve_ctx`) when durable project context is needed.\n"
)

_OWN_HOOK_RE = re.compile(
    r"tokenpak[\\/.]+companion[\\/.]+codex\b"
    r"|tokenpak[-_ ]?hooks?\b"
    r"|tokenpak_codex_hook\b"
    r"|\.tokenpak[\\/]+hooks\b",
    re.I,
)
_SHELL_SPECIAL_RE = re.compile(r"[^\w@%+=:,./~\x80-\U0010ffff-]")
_WIN_UNSAFE_EXE_RE = re.compile(r"[^\w:\\/.~-]")
_UNTRUSTED_WORDS = frozenset({"untrusted", "denied", "rejected", "revoked", "blocked"})
_TRUSTED_WORDS = frozenset({"trusted", "approved", "allowed"})


def _codex_home(env: Mapping[str, str] | None = None) -> Path:
    src = os.environ if env is None else env
    raw = (src.get("CODEX_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return user_home(src) / ".codex"


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: list[str]) -> str:
    return "[" + ",".join(_toml_str(v) for v in values) + "]"


def _iter_config_overrides(args: tuple[str, ...] | list[str]) -> Iterator[tuple[str, str]]:
    """Yield normalized ``(dotted_key, raw_value)`` pairs from user ``-c/--config`` flags."""
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            return
        if arg in ("-c", "--config"):
            raw = next(rest, "")
        elif arg.startswith("--config="):
            raw = arg.removeprefix("--config=")
        elif arg.startswith("-c") and len(arg) > 2:
            raw = arg.removeprefix("-c").removeprefix("=")
        else:
            continue
        key, _, val = raw.partition("=")
        normalized = ".".join(part.strip(" \t\"'") for part in key.split("."))
        if normalized:
            yield normalized, val.strip()


def _has_model_route_override(args: tuple[str, ...] | list[str]) -> bool:
    for key, _ in _iter_config_overrides(args):
        if key in {"model_provider", "openai_base_url"} or key.startswith("model_providers."):
            return True
    return False


def _canonical_hook_event(event: str) -> str | None:
    """Return the canonical PascalCase Codex hook event name, or None if unknown."""
    if not isinstance(event, str):
        return None
    return _HOOK_EVENTS_CANONICAL.get(event.strip().lower())


def _has_flag_before_separator(args: tuple[str, ...] | list[str], flag: str) -> bool:
    """Return True iff *flag* appears as an option before ``--`` (skipping option values)."""
    skip_next = False
    for arg in args:
        if arg == "--":
            return False
        if skip_next:
            skip_next = False
            continue
        if arg == flag:
            return True
        if arg in _VALUE_TAKING_OPTIONS:
            skip_next = True
    return False


def _is_non_interactive_argv(args: tuple[str, ...] | list[str]) -> bool:
    """Return True iff *args* invokes a non-interactive flag or subcommand before ``--``."""
    skip_next = False
    for arg in args:
        if arg == "--":
            return False
        if skip_next:
            skip_next = False
            continue
        if arg in _NON_INTERACTIVE_FLAGS:
            return True
        if arg in _VALUE_TAKING_OPTIONS:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        return arg in _NON_INTERACTIVE_SUBCOMMANDS
    return False


def _find_remote_flags(args: tuple[str, ...] | list[str]) -> list[str]:
    found: list[str] = []
    skip_next = False
    positional_seen = False
    non_remote_value_opts = _VALUE_TAKING_OPTIONS - _REMOTE_ATTACHMENT_FLAGS
    for arg in args:
        if arg == "--":
            break
        if skip_next:
            skip_next = False
            continue
        if arg in _REMOTE_ATTACHMENT_FLAGS or any(
            arg.startswith(f"{flag}=") for flag in _REMOTE_ATTACHMENT_FLAGS
        ):
            found.append(arg)
            if arg in _VALUE_TAKING_OPTIONS:
                skip_next = True
            continue
        if arg in non_remote_value_opts:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        if not positional_seen:
            positional_seen = True
            if arg in _REMOTE_ATTACHMENT_SUBCOMMANDS:
                found.append(arg)
    return found


def codex_hook_command(event: str, *, windows: bool | None = None) -> str:
    """Return the deterministic native Python command for a Codex lifecycle *event*.

    Matches :mod:`tokenpak.companion.codex.hook_runner`'s positional ``<event>``
    CLI contract and keeps command text deterministic across relaunches so Codex's
    native ``/hooks`` trust hash remains stable.
    """
    canonical = _canonical_hook_event(event)
    if canonical is None:
        raise ValueError(
            f"Unknown Codex hook event {event!r}; expected one of {', '.join(_HOOK_EVENTS)}"
        )
    is_windows = (os.name == "nt") if windows is None else windows
    executable, *flags = python_spawn_prefix()
    if is_windows:
        if _WIN_UNSAFE_EXE_RE.search(executable):
            executable = f'"{executable}"'
    elif _SHELL_SPECIAL_RE.search(executable):
        executable = shlex.quote(executable)

    if "-P" in flags:
        start = f"-m {_HOOK_RUNNER_MODULE}"
    else:
        start = (
            f'-c "import sys; sys.path.pop(0); from {_HOOK_RUNNER_MODULE} import main; '
            'sys.exit(main())"'
        )
    return " ".join([executable, "-X utf8", *flags, start, canonical])


def _handler_command_field(handler: Mapping[str, Any], *, is_windows: bool) -> tuple[str, str]:
    """Return ``(field_name, command_text)`` for a hook handler dict."""
    if is_windows:
        for field in ("commandWindows", "command_windows"):
            val = handler.get(field)
            if isinstance(val, str) and val.strip():
                return field, val
    val = handler.get("command")
    return "command", val if isinstance(val, str) else ""


def _leading_program(command: str, *, is_windows: bool) -> str:
    if is_windows:
        words = [w.replace('"', "") for w in re.findall(r'(?:"[^"]*"|[^\s"])+', command)]
    else:
        try:
            words = shlex.split(command)
        except ValueError:
            words = command.split()
    return words[0] if words else ""


def _is_tokenpak_hook_command(command: str) -> bool:
    return bool(_OWN_HOOK_RE.search(command))


def _is_stale_windows_bash_hook(command: str, *, is_windows: bool) -> bool:
    if not is_windows or not command:
        return False
    if not _is_tokenpak_hook_command(command):
        return False
    program = _leading_program(command, is_windows=True).lower()
    return program in ("bash", "bash.exe")


def find_stale_windows_bash_hooks(
    hooks_path: Path,
    *,
    windows: bool | None = None,
) -> list[tuple[str, str]]:
    """Read-only scan for broken Windows ``bash`` TokenPak hooks in *hooks_path*."""
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows:
        return []
    data, err = read_json_tolerant(hooks_path)
    if err or data is None:
        return []
    hooks_map = data.get("hooks")
    if not isinstance(hooks_map, dict):
        return []
    stale: list[tuple[str, str]] = []
    for event, groups in hooks_map.items():
        if _canonical_hook_event(event) is None or not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for handler in entries:
                if not isinstance(handler, dict):
                    continue
                _, cmd = _handler_command_field(handler, is_windows=True)
                if _is_stale_windows_bash_hook(cmd, is_windows=True):
                    stale.append((event, cmd))
    return stale


def build_repaired_hooks_json(
    hooks_path: Path,
    *,
    windows: bool | None = None,
) -> tuple[str | None, int, str | None]:
    """Compute surgically repaired ``hooks.json`` content without writing to disk.

    Replaces ONLY stale Windows ``bash`` TokenPak hook commands in place at their
    exact event and array index so non-TokenPak hooks (such as external
    ``codex-hook.cmd``) and working hooks keep their positions and Codex trust.

    Returns ``(repaired_text_or_none, repaired_count, error_or_none)``.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows or not hooks_path.is_file():
        return None, 0, None
    data, err = read_json_tolerant(hooks_path)
    if err is not None:
        return None, 0, err
    if data is None:
        return None, 0, None
    hooks_map = data.get("hooks")
    if not isinstance(hooks_map, dict):
        return None, 0, f"{hooks_path}: top-level 'hooks' is not a JSON object"

    updated = copy.deepcopy(data)
    updated_hooks = updated["hooks"]
    repaired_count = 0
    for event, groups in updated_hooks.items():
        canonical_event = _canonical_hook_event(event)
        if canonical_event is None or not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for handler in entries:
                if not isinstance(handler, dict):
                    continue
                field, cmd = _handler_command_field(handler, is_windows=True)
                if _is_stale_windows_bash_hook(cmd, is_windows=True):
                    handler[field] = codex_hook_command(canonical_event, windows=True)
                    repaired_count += 1
    if repaired_count == 0:
        return None, 0, None
    return json.dumps(updated, indent=2) + "\n", repaired_count, None


def repair_stale_windows_hooks(
    codex_home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    windows: bool | None = None,
) -> tuple[int, Path, str | None]:
    """Explicitly repair stale Windows ``bash`` TokenPak hooks in ``CODEX_HOME/hooks.json``.

    Intended strictly for explicit user repair commands (``tokenpak doctor --fix``)
    and never called on normal launches. Preserves every non-TokenPak hook at its
    exact index and never writes ``hooks.state``.

    Returns ``(repaired_count, hooks_path, error_or_none)``.
    """
    target_home = codex_home if codex_home is not None else _codex_home(env)
    hooks_path = target_home / "hooks.json"
    repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=windows)
    if err is not None or count == 0 or repaired_text is None:
        return 0, hooks_path, err
    try:
        lock_dir = external_state_dir_for(hooks_path)
        with locked(
            hooks_path,
            state_dir=lock_dir,
            symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
        ):
            repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=windows)
            if err is not None or count == 0 or repaired_text is None:
                return 0, hooks_path, err
            atomic_write_text(
                hooks_path,
                repaired_text,
                symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
            )
    except (OSError, ValueError, RuntimeError) as exc:
        return 0, hooks_path, f"could not repair {hooks_path}: {exc}"
    return count, hooks_path, None


def _read_codex_permission_changes(codex_home: Path) -> tuple[str, ...]:
    """Read-only inspection of explicit permission-tier keys in ``config.toml``."""
    config_toml = codex_home / "config.toml"
    if not config_toml.is_file():
        return ()
    try:
        parsed = tomllib.loads(config_toml.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ()
    if not isinstance(parsed, dict):
        return ()
    changes: list[str] = []
    for key in ("approval_policy", "sandbox_mode"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            changes.append(f"{key}={val.strip()}")
    return tuple(changes)


def _detect_legacy_leftovers(
    codex_home: Path,
    *,
    default_on: bool = False,
    windows: bool | None = None,
) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Inspect *codex_home* read-only for <=1.37 global entries and stale Windows bash hooks.

    Returns ``(leftovers, warnings, stale_windows_hooks)``. Preserves non-TokenPak
    external hooks untouched.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    leftovers: list[str] = []
    warnings: list[str] = []
    stale_windows_hooks: list[tuple[str, str]] = []

    config_toml = codex_home / "config.toml"
    if config_toml.is_file():
        try:
            text = config_toml.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if _MCP_SERVER_NAME in text:
            leftovers.append(f"{config_toml}: legacy global [mcp_servers.{_MCP_SERVER_NAME}]")
        if ("codex_hooks" in text or "suppress_unstable_features_warning" in text) and (
            "tokenpak" in text.lower()
        ):
            leftovers.append(f"{config_toml}: legacy global TokenPak hooks feature flag")

    hooks_json = codex_home / "hooks.json"
    if hooks_json.is_file():
        data, err = read_json_tolerant(hooks_json)
        if err:
            warnings.append(err)
        elif data is not None:
            hooks_map = data.get("hooks")
            has_tokenpak_hooks = False
            has_external_hooks = False
            if isinstance(hooks_map, dict):
                for event, groups in hooks_map.items():
                    if not isinstance(event, str) or not isinstance(groups, list):
                        continue
                    for group in groups:
                        if not isinstance(group, dict):
                            continue
                        entries = group.get("hooks")
                        if not isinstance(entries, list):
                            continue
                        for handler in entries:
                            if not isinstance(handler, dict):
                                continue
                            _, cmd = _handler_command_field(handler, is_windows=is_windows)
                            if not cmd:
                                continue
                            if _is_tokenpak_hook_command(cmd):
                                has_tokenpak_hooks = True
                                if _canonical_hook_event(
                                    event
                                ) is not None and _is_stale_windows_bash_hook(
                                    cmd, is_windows=is_windows
                                ):
                                    stale_windows_hooks.append((event, cmd))
                            else:
                                has_external_hooks = True
            if has_tokenpak_hooks:
                leftovers.append(f"{hooks_json}: legacy global TokenPak hooks entries")
            if stale_windows_hooks:
                leftovers.append(
                    f"{hooks_json}: {len(stale_windows_hooks)} stale Windows bash TokenPak "
                    "hook(s) (run `tokenpak doctor --fix`)"
                )
            if has_external_hooks:
                warnings.append(
                    f"{hooks_json}: non-TokenPak external hooks detected and preserved untouched"
                )

    agents_md = codex_home / "AGENTS.md"
    if agents_md.is_file():
        try:
            agents_text = agents_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            agents_text = ""
        has_legacy_heading = "# TokenPak Companion" in agents_text
        has_managed_marker = "<!-- tokenpak-companion:begin" in agents_text
        if has_legacy_heading or (has_managed_marker and not default_on):
            leftovers.append(f"{agents_md}: legacy global TokenPak section")

    legacy_skills_dir = codex_home / "skills"
    if legacy_skills_dir.is_dir():
        try:
            legacy_tpk_skills = sorted(
                child.name
                for child in legacy_skills_dir.iterdir()
                if child.is_dir() and child.name.startswith("tokenpak-")
            )
        except OSError:
            legacy_tpk_skills = []
        if legacy_tpk_skills:
            leftovers.append(
                f"{legacy_skills_dir}: legacy TokenPak skill folder(s) ({', '.join(legacy_tpk_skills)})"
            )

    return leftovers, warnings, stale_windows_hooks


def _extract_events_from_text(text: str) -> set[str]:
    events: set[str] = set()
    for match in _HOOK_EVENT_TOKEN_RE.finditer(text):
        canonical = _HOOK_EVENT_CAMEL_MAP.get(match.group(1).lower())
        if canonical is not None:
            events.add(canonical)
    return events


def _entry_trust_decision(node: Any) -> str | None:
    if isinstance(node, bool):
        return "trusted" if node else "untrusted"
    if isinstance(node, str):
        low = node.strip().lower()
        if low in _UNTRUSTED_WORDS:
            return "untrusted"
        if low in _TRUSTED_WORDS:
            return "trusted"
        return None
    if isinstance(node, Mapping):
        trusted_bool = node.get("trusted")
        approved_bool = node.get("approved")
        status_raw = (
            node.get("trustStatus")
            or node.get("trust_status")
            or node.get("status")
            or node.get("decision")
        )
        if trusted_bool is False or approved_bool is False:
            return "untrusted"
        if isinstance(status_raw, str) and status_raw.strip().lower() in _UNTRUSTED_WORDS:
            return "untrusted"
        if trusted_bool is True or approved_bool is True:
            return "trusted"
        if isinstance(status_raw, str) and status_raw.strip().lower() in _TRUSTED_WORDS:
            return "trusted"
    return None


def _entry_command_texts(node: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    containers: list[Mapping[str, Any]] = [node]
    for nested_key in ("hook", "handler", "config"):
        nested = node.get(nested_key)
        if isinstance(nested, Mapping):
            containers.append(nested)
    for container in containers:
        for field in _COMMAND_FIELDS:
            val = container.get(field)
            if isinstance(val, str) and val.strip():
                texts.append(val)
            elif isinstance(val, list):
                joined = " ".join(part for part in val if isinstance(part, str)).strip()
                if joined:
                    texts.append(joined)
    return texts


def _entry_events(node: Any, entry_key: str) -> set[str]:
    events = _extract_events_from_text(entry_key)
    if not isinstance(node, Mapping):
        return events
    for field in ("key", "id", "path"):
        val = node.get(field)
        if isinstance(val, str):
            events.update(_extract_events_from_text(val))
    for field in ("eventName", "event"):
        val = node.get(field)
        if isinstance(val, str):
            canonical = _HOOK_EVENT_CAMEL_MAP.get(val.strip().lower())
            if canonical is not None:
                events.add(canonical)
    raw_events = node.get("events")
    if isinstance(raw_events, list):
        for item in raw_events:
            if isinstance(item, str):
                canonical = _HOOK_EVENT_CAMEL_MAP.get(item.strip().lower())
                if canonical is not None:
                    events.add(canonical)
    if not events:
        for cmd in _entry_command_texts(node):
            if _HOOK_RUNNER_MODULE in cmd:
                events.update(_extract_events_from_text(cmd))
    return events


def _entry_matches_tokenpak(node: Any, entry_key: str, events: set[str]) -> bool:
    """Return True iff this individual session-flag entry is bound to TokenPak."""
    if _HOOK_RUNNER_MODULE in entry_key:
        return True
    if isinstance(node, Mapping):
        cmds = _entry_command_texts(node)
        if cmds:
            return any(_HOOK_RUNNER_MODULE in cmd for cmd in cmds)
        local_meta = " ".join(
            str(node.get(k, ""))
            for k in ("key", "id", "path", "name", "label")
            if isinstance(node.get(k), str)
        )
        if _HOOK_RUNNER_MODULE in local_meta:
            return True
        # Command-less Codex key->status/hash entries bind via explicit <session-flags> event keys.
        return bool(events)
    return bool(events)


def _json_session_hook_trust(parsed: Any) -> HookTrustState:
    """Inspect a parsed JSON ``hooks.state`` object for approved TokenPak session-flag hooks."""
    saw_untrusted = False
    trusted_events: set[str] = set()

    def _record_entry(
        entry: Any,
        *,
        entry_key: str,
        is_session_flag: bool,
    ) -> None:
        nonlocal saw_untrusted
        if not is_session_flag:
            return
        decision = _entry_trust_decision(entry)
        if decision is None:
            return
        events = _entry_events(entry, entry_key)
        if not _entry_matches_tokenpak(entry, entry_key, events):
            return
        if decision == "untrusted":
            saw_untrusted = True
        elif decision == "trusted":
            trusted_events.update(events)

    def _visit(node: Any, parent_key: str = "", in_session_flags: bool = False) -> None:
        if isinstance(node, dict):
            identity_text = " ".join(
                str(node.get(k, ""))
                for k in ("key", "id", "source", "path")
                if isinstance(node.get(k), str)
            )
            is_session_flag = (
                in_session_flags
                or "<session-flags>" in parent_key
                or "<session-flags>" in identity_text
                or node.get("source") == "sessionFlags"
            )
            decision = _entry_trust_decision(node)
            if decision is not None:
                _record_entry(node, entry_key=parent_key, is_session_flag=is_session_flag)
            for k, v in node.items():
                if not isinstance(k, str):
                    if decision is None:
                        _visit(v, "", in_session_flags)
                    continue
                child_in_sf = in_session_flags or "<session-flags>" in k
                if isinstance(v, list):
                    _visit(v, parent_key=k, in_session_flags=child_in_sf)
                elif isinstance(v, dict):
                    if decision is None or "<session-flags>" in k:
                        _visit(v, parent_key=k, in_session_flags=child_in_sf)
                elif decision is None and isinstance(v, (bool, str)):
                    if "<session-flags>" in k or (
                        in_session_flags and k.strip().lower() in _HOOK_EVENT_CAMEL_MAP
                    ):
                        _record_entry(v, entry_key=k, is_session_flag=True)
        elif isinstance(node, list):
            for item in node:
                _visit(item, parent_key=parent_key, in_session_flags=in_session_flags)

    _visit(parsed)
    if saw_untrusted:
        return HookTrustState.UNAPPROVED
    if _HOOK_EVENT_CAMEL.issubset(trusted_events):
        return HookTrustState.APPROVED
    return HookTrustState.UNAPPROVED


def _read_session_hook_trust(codex_home: Path) -> HookTrustState:
    """Read-only inspection of Codex's own ``hooks.state`` trust file (NEVER writes it)."""
    hooks_state = codex_home / "hooks.state"
    if not hooks_state.is_file():
        return HookTrustState.UNAPPROVED
    try:
        raw = hooks_state.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return HookTrustState.UNKNOWN
    try:
        parsed = json.loads(raw)
    except ValueError:
        return HookTrustState.UNAPPROVED
    if not isinstance(parsed, (dict, list)):
        return HookTrustState.UNAPPROVED
    return _json_session_hook_trust(parsed)


class CodexHarnessAdapter:
    """Declarative D2b HarnessAdapter for Codex CLI."""

    api_version: int = HARNESS_API_VERSION
    name: str = "codex"
    label: str = "Codex CLI"
    profile: ClientProfile = ClientProfile(
        client_name="codex",
        routing_surface=RoutingSurface.PROVIDER_ROUTE,
        default_mode=IntegrationMode.PER_LAUNCH,
        supports_per_launch=True,
        supports_default_on=True,
        context_bridge_support=ContextBridgeSupport.MCP,
        proxy_required_for_inspect=False,
    )

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        tokenpak_home: Path | None = None,
        windows: bool | None = None,
    ) -> None:
        self._env = env
        self._tokenpak_home = tokenpak_home
        self._windows = windows

    def _effective_env(self, request_env: Mapping[str, str] | None = None) -> Mapping[str, str]:
        if request_env:
            return request_env
        if self._env is not None:
            return self._env
        return os.environ

    def _is_windows(self) -> bool:
        return (os.name == "nt") if self._windows is None else self._windows

    def detect(self) -> DetectionResult:
        env = self._effective_env()
        explicit = (env.get("TOKENPAK_CODEX_BINARY") or "").strip()
        if explicit and Path(explicit).is_file():
            codex_dir = _codex_home(env)
            return DetectionResult(
                detected=True,
                location=explicit,
                detail=f"CODEX_HOME={codex_dir}",
            )
        extra: list[Path] = []
        if self._is_windows():
            appdata = (env.get("APPDATA") or "").strip()
            if appdata:
                extra.append(
                    Path(appdata)
                    / "npm"
                    / "node_modules"
                    / "@openai"
                    / "codex"
                    / "node_modules"
                    / "@openai"
                    / "codex-win32-x64"
                    / "vendor"
                    / "x86_64-pc-windows-msvc"
                    / "bin"
                    / "codex.exe"
                )
        binary = which_binary("codex", env=env, extra_candidates=tuple(extra))
        codex_dir = _codex_home(env)
        if binary:
            return DetectionResult(detected=True, location=binary, detail=f"CODEX_HOME={codex_dir}")
        if codex_dir.is_dir():
            return DetectionResult(
                detected=True,
                location=str(codex_dir),
                detail="codex config directory present (binary not on PATH)",
            )
        return DetectionResult(detected=False, detail="codex binary not found on PATH")

    def inspect(self) -> InspectReport:
        env = self._effective_env()
        det = self.detect()
        codex_dir = _codex_home(env)
        default_on = is_default_on(self.name, tokenpak_home=self._tokenpak_home)
        leftovers, warnings, _stale = _detect_legacy_leftovers(
            codex_dir,
            default_on=default_on,
            windows=self._windows,
        )
        trust = _read_session_hook_trust(codex_dir)
        perm_changes = _read_codex_permission_changes(codex_dir)

        if default_on:
            mode = IntegrationMode.DEFAULT_ON
            routing = "global default via CODEX_HOME (--default on)"
        elif leftovers:
            mode = IntegrationMode.LEGACY_GLOBAL
            routing = (
                "legacy <=1.37 global entries present (warn only; plain codex unaffected "
                "unless configured)"
            )
            warnings.append(
                "Legacy global Codex companion entries found; run explicit cleanup or "
                "`tokenpak integrate codex --default on` when ready."
            )
        else:
            mode = IntegrationMode.PER_LAUNCH
            routing = "per-launch opt-in via `tokenpak codex` (`-c model_provider=tokenpak`)"

        warnings.append(_P0_GAP_DISCLOSURE)

        return InspectReport(
            adapter_name=self.name,
            label=self.label,
            detected=det.detected,
            requested_mode=mode,
            actual_routing=routing,
            companion_parts_available=("routing", "hooks", "mcp", "rules", "status_line", "title"),
            companion_parts_missing=("skills_cli_per_launch",),
            hook_trust_state=trust,
            permission_changes=perm_changes,
            legacy_leftovers=tuple(leftovers),
            warnings=tuple(warnings),
            proxy_required=False,
        )

    def launch_plan(self, request: LaunchRequest) -> LaunchPlan:
        env = self._effective_env(request.user_env)
        codex_dir = _codex_home(env)
        tpk_home = request.tokenpak_home or self._tokenpak_home
        run_dir = launch_run_dir(self.name, request.launch_id, tokenpak_home=tpk_home)

        refusals: list[str] = []
        user_args = tuple(request.user_argv)
        for flag in _find_remote_flags(user_args):
            refusals.append(
                f"Codex remote attachment flag ({flag}) is refused for local TokenPak launches."
            )

        trust = _read_session_hook_trust(codex_dir)
        hooks_trusted = trust == HookTrustState.APPROVED
        if request.headless and request.require_guard and not hooks_trusted:
            refusals.append(
                "Codex session hooks are not yet approved in /hooks; refusing headless "
                "guard-required launch before the first request."
            )

        user_keys = {key for key, _ in _iter_config_overrides(user_args)}
        argv: list[str] = []

        # Local interactive launches pass --no-daemon to isolate from any shared daemon.
        is_interactive = not request.headless and not _is_non_interactive_argv(user_args)
        if is_interactive and not _has_flag_before_separator(user_args, "--no-daemon"):
            argv.append("--no-daemon")

        # Per-launch provider routing via -c overrides (uses user's own CODEX_HOME).
        # Uses requires_openai_auth=true & supports_websockets=false (never env_key="OPENAI_API_KEY")
        # so ChatGPT OAuth subscriptions and API-key logins both work seamlessly.
        proxy_url = request.proxy_url.strip()
        proxy_url_safe = bool(proxy_url) and has_no_url_secret(proxy_url)
        if proxy_url and not proxy_url_safe:
            refusals.append(
                "Proxy URL must be a plain http(s)://host[:port][/path] URL without "
                "embedded credentials, query parameters, or fragments."
            )
        if proxy_url_safe and not _has_model_route_override(user_args):
            base_url = proxy_url.rstrip("/")
            if not base_url.endswith("/v1"):
                base_url = f"{base_url}/v1"
            p = _MODEL_PROVIDER_NAME
            argv.extend(
                [
                    "-c",
                    f"model_provider={_toml_str(p)}",
                    "-c",
                    f'model_providers.{p}.name="TokenPak local proxy"',
                    "-c",
                    f"model_providers.{p}.base_url={_toml_str(base_url)}",
                    "-c",
                    f'model_providers.{p}.wire_api="responses"',
                    "-c",
                    f"model_providers.{p}.requires_openai_auth=true",
                    "-c",
                    f"model_providers.{p}.supports_websockets=false",
                    "-c",
                    f'model_providers.{p}.http_headers={{"X-TokenPak-Session"={_toml_str(request.launch_id)}}}',
                ]
            )

        # Per-launch MCP server bound to this launch's TokenPak-home session dir.
        mcp_prefix = f"mcp_servers.{_MCP_SERVER_NAME}"
        mcp_cmd = python_module_command(_MCP_SERVER_MODULE)
        if f"{mcp_prefix}.command" not in user_keys:
            argv.extend(["-c", f"{mcp_prefix}.command={_toml_str(mcp_cmd[0])}"])
        if f"{mcp_prefix}.args" not in user_keys:
            argv.extend(["-c", f"{mcp_prefix}.args={_toml_str_list(mcp_cmd[1:])}"])
        mcp_env_pairs: list[tuple[str, str]] = [
            (_SESSION_DIR_ENV, str(run_dir)),
            ("TOKENPAK_SESSION_DIR", str(run_dir)),
        ]
        if proxy_url_safe:
            mcp_env_pairs.append(("TOKENPAK_PROXY_URL", proxy_url.rstrip("/")))
        if tpk_home is not None:
            mcp_env_pairs.append(("TOKENPAK_HOME", str(tpk_home.resolve(strict=False))))
        for env_key, env_val in mcp_env_pairs:
            full_key = f"{mcp_prefix}.env.{env_key}"
            if full_key not in user_keys:
                argv.extend(["-c", f"{full_key}={_toml_str(env_val)}"])

        # Per-launch lifecycle hooks (all 5 events; rules delivered via SessionStart additionalContext).
        if "features.codex_hooks" not in user_keys:
            argv.extend(["-c", "features.codex_hooks=true"])
        for event in _HOOK_EVENTS:
            if f"hooks.{event}" in user_keys:
                continue
            cmd = codex_hook_command(event, windows=self._windows)
            argv.extend(
                [
                    "-c",
                    f'hooks.{event}=[{{hooks=[{{type="command",command={_toml_str(cmd)}}}]}}]',
                ]
            )

        env_additions: dict[str, str] = {
            _SESSION_DIR_ENV: str(run_dir),
            "TOKENPAK_SESSION_DIR": str(run_dir),
            "TOKENPAK_CODEX_LAUNCH_MODE": "per_launch",
            "TOKENPAK_CODEX_RULES_VIA_HOOK": "1",
        }
        if proxy_url_safe:
            env_additions["TOKENPAK_PROXY_URL"] = proxy_url

        approvals = (
            NativeApproval(
                id="codex-session-hooks",
                summary="Approve TokenPak session-flag hooks once inside Codex /hooks review",
                command_hint="/hooks",
                required_for_guard=True,
                satisfied=hooks_trusted,
            ),
        )

        return LaunchPlan(
            adapter_name=self.name,
            launch_id=request.launch_id,
            argv_additions=tuple(argv),
            env_additions=env_additions,
            env_removals=(),
            ephemeral_files=(),
            native_approvals=approvals,
            refusal_reasons=tuple(refusals),
            available_companion_parts=("routing", "hooks", "mcp", "rules", "status_line", "title"),
            missing_companion_parts=("skills_cli_per_launch",),
        )

    def plan(self, request: EditPlanRequest) -> EditPlan:
        env = self._effective_env()
        codex_dir = _codex_home(env)
        agents_path = codex_dir / "AGENTS.md"
        ops: list[EditOp] = [
            EditOp(
                target=agents_path,
                kind=EditOpKind.MANAGED_SECTION,
                description="Add managed TokenPak Companion guidance section to CODEX_HOME/AGENTS.md",
                content=_TOKENPAK_MANAGED_AGENTS_SNIPPET,
                touches_permission_tier=False,
            ),
        ]
        warnings: list[str] = [
            "Codex hooks remain approved natively via Codex /hooks; TokenPak never writes hooks.state.",
            _P0_GAP_DISCLOSURE,
        ]

        hooks_path = codex_dir / "hooks.json"
        stale_hooks = find_stale_windows_bash_hooks(hooks_path, windows=self._windows)
        if stale_hooks:
            warnings.append(
                f"Detected {len(stale_hooks)} stale Windows bash TokenPak hook(s) in "
                f"{hooks_path}; existing user-owned hooks.json is preserved untouched by "
                "--default on. Run `tokenpak doctor --fix` to repair them in place while "
                "preserving external hooks."
            )

        return EditPlan(
            adapter_name=self.name,
            summary=(
                "Opt-in global TokenPak companion guidance in CODEX_HOME/AGENTS.md "
                "(reversible via --default off; preserves external hooks and existing config)"
            ),
            operations=tuple(ops),
            warnings=tuple(warnings),
        )

    def verify(self) -> VerifyResult:
        env = self._effective_env()
        codex_dir = _codex_home(env)
        report = self.inspect()
        stale_hooks = find_stale_windows_bash_hooks(
            codex_dir / "hooks.json",
            windows=self._windows,
        )
        checks: list[DoctorCheck] = [
            DoctorCheck(
                name="codex-binary",
                status="ok" if report.detected else "skip",
                detail="Codex CLI detected" if report.detected else "Codex CLI not installed",
            ),
            DoctorCheck(
                name="codex-hook-trust",
                status=(
                    "ok"
                    if report.hook_trust_state == HookTrustState.APPROVED
                    else ("warn" if report.detected else "skip")
                ),
                detail=f"hook trust state: {report.hook_trust_state.value}",
                remediation=(
                    ""
                    if report.hook_trust_state == HookTrustState.APPROVED or not report.detected
                    else "Run `tokenpak codex` interactively and approve session hooks in `/hooks`."
                ),
            ),
            DoctorCheck(
                name="codex-p0-disclosed-gaps",
                status="warn",
                detail=_P0_GAP_DISCLOSURE,
            ),
        ]
        if stale_hooks:
            checks.append(
                DoctorCheck(
                    name="codex-stale-windows-hooks",
                    status="warn",
                    detail=(
                        f"{len(stale_hooks)} stale Windows bash TokenPak hook(s) in "
                        f"{codex_dir / 'hooks.json'}"
                    ),
                    remediation=(
                        "Run `tokenpak doctor --fix` to repair stale Windows bash hooks in place "
                        "while preserving external hooks."
                    ),
                )
            )
        if report.legacy_leftovers:
            checks.append(
                DoctorCheck(
                    name="codex-legacy-leftovers",
                    status="warn",
                    detail="; ".join(report.legacy_leftovers),
                    remediation=(
                        "Run explicit cleanup (`tokenpak codex uninstall`) or adopt "
                        "(`tokenpak integrate codex --default on`; `tokenpak doctor --fix` "
                        "repairs stale Windows hooks)."
                    ),
                )
            )
        return VerifyResult(
            ok=True,
            checks=tuple(checks),
            summary=f"Codex CLI ({report.requested_mode.value}): {report.actual_routing}",
        )

    def doctor(self) -> tuple[DoctorCheck, ...]:
        return self.verify().checks


__all__ = [
    "CodexHarnessAdapter",
    "build_repaired_hooks_json",
    "codex_hook_command",
    "find_stale_windows_bash_hooks",
    "repair_stale_windows_hooks",
]
