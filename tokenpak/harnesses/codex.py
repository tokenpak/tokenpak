# SPDX-License-Identifier: Apache-2.0
"""Built-in Codex CLI HarnessAdapter (Design D2b — user's own CODEX_HOME, per-launch opt-in).

Follows Design D2b:
- Uses the user's own ``CODEX_HOME`` and profile (never creates a separate Codex home).
- Normal per-launch runs write ZERO files into ``CODEX_HOME`` or any client home.
- Routes per launch via ``-c model_provider="tokenpak"`` with
  ``requires_openai_auth=true`` and ``supports_websockets=false`` (preserving
  ChatGPT OAuth subscriptions alongside API-key auth).
- Passes ``--no-daemon`` on local interactive launches and refuses remote attachment.
- Declares lifecycle hooks via ``-c hooks.<Event>=...`` while reconciling existing valid
  global TokenPak hooks per event to avoid duplicate execution; rules travel via the
  approved ``SessionStart`` hook's ``additionalContext`` (never ``developer_instructions``).
- NEVER writes ``hooks.state`` and NEVER emits permission-bypass flags.
- Refuses guard-required launches before the first request when hooks are disabled,
  proxy routing is absent, or headless hook trust does not match the exact command hash
  in Codex's ``[hooks.state]`` table.
- Preserves existing non-TokenPak hooks (such as external ``codex-hook.cmd``) in place
  and moves stale Windows ``bash`` hook repair to explicit ``tokenpak doctor --fix``
  with an atomic owner-only backup before writing.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import shlex
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from tokenpak._codex_hook_cmd import (
    CODEX_RUNTIME_HOOK_EVENTS,
    assess_hook_startability,
    can_surgically_disable_blocking_override,
    classify_event_tokenpak_faults,
    env_flag_enabled,
    extract_tokenpak_hook_event,
    format_windows_hook_executable,
    handler_other_platform_command,
    has_fatal_python_hook_syntax_or_options,
    has_valid_windows_powershell_syntax,
    is_ambiguous_tokenpak_hook_command,
    is_ambiguous_windows_bash_hook,
    is_blocking_failure_handler,
    is_mixed_ownership_handler,
    is_stale_windows_bash_hook,
    is_tokenpak_bash_hook_command,
    is_tokenpak_hook_command,
    is_user_or_mixed_hook_handler,
    looks_posix_only_command,
    looks_windows_only_command,
    require_guard_env_state,
    select_codex_effective_command,
    sibling_semantically_covers,
    validate_launch_id,
)
from tokenpak._python_spawn import python_module_command, python_spawn_prefix
from tokenpak.core.atomic_config_io import (
    SymlinkPolicy,
    SymlinkRefusedError,
    atomic_write_bytes,
    create_owner_backup,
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
    HarnessError,
    HookTrustState,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchPlanViolationError,
    LaunchRequest,
    NativeApproval,
    RoutingSurface,
    VerifyResult,
    _canonical_non_symlink_path,
    _is_symlink_or_junction,
)
from tokenpak.core.managed_sections import CODEX_GUIDANCE, hide_toml_values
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

# Canonical Codex lifecycle hooks: event_pascal -> (event_snake, timeout_sec, status_message)
_HOOK_SPECS: dict[str, tuple[str, int, str | None]] = {
    "SessionStart": ("session_start", 5, "tokenpak: loading capsule..."),
    "UserPromptSubmit": ("user_prompt_submit", 10, "tokenpak: estimating cost..."),
    "PreToolUse": ("pre_tool_use", 5, "tokenpak: checking budget..."),
    "PostToolUse": ("post_tool_use", 5, None),
    "Stop": ("stop", 15, "tokenpak: closing session..."),
}

_HOOK_EVENTS: tuple[str, ...] = tuple(_HOOK_SPECS.keys())
_HOOK_EVENTS_CANONICAL: dict[str, str] = {ev.lower(): ev for ev in _HOOK_EVENTS}
_HOOK_EVENTS_SNAKE_TO_PASCAL: dict[str, str] = {spec[0]: ev for ev, spec in _HOOK_SPECS.items()}
_HOOK_EVENTS_WITH_MATCHERS: frozenset[str] = frozenset(
    {"SessionStart", "PreToolUse", "PostToolUse"}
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
_DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT = 2500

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

_CAPABILITY_DISCLOSURE = (
    "Codex session hooks require one-time manual approval inside Codex `/hooks` TUI; "
    "per-launch CLI skills are not supported by Codex CLI flags "
    "(skills/extraRoots/set applies to app-server only)."
)

_SHELL_SPECIAL_RE = re.compile(r"[^\w@%+=:,./~\x80-\U0010ffff-]")
_TRUSTED_WORDS = frozenset({"trusted", "approved", "allowed"})
_MAX_HOOKS_JSON_DEPTH = 64


def _codex_home(env: Mapping[str, str] | None = None) -> Path:
    src = os.environ if env is None else env
    raw = (src.get("CODEX_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return user_home(src) / ".codex"


def _env_enabled(env: Mapping[str, str], key: str, *, default: bool = True) -> bool:
    """Unified boolean env flag check across companion, launchers, and harness adapter."""
    return env_flag_enabled(env, key, default=default)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: list[str]) -> str:
    return "[" + ",".join(_toml_str(v) for v in values) + "]"


def _iter_config_overrides(args: tuple[str, ...] | list[str]) -> Iterator[tuple[str, str]]:
    """Yield normalized ``(dotted_key, raw_value)`` pairs from user ``-c/--config`` flags."""
    other_value_opts = _VALUE_TAKING_OPTIONS - {"-c", "--config"}
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            return
        if arg in other_value_opts:
            next(rest, None)
            continue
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


def _extract_codex_cwd(
    args: tuple[str, ...] | list[str],
    *,
    base_cwd: Path | None,
) -> Path | None:
    """Resolve Codex's effective working directory honoring ``-C`` / ``--cd`` before ``--``."""
    selected: str | None = None
    other_value_opts = _VALUE_TAKING_OPTIONS - {"-C", "--cd"}
    arg_list = list(args)
    idx = 0
    while idx < len(arg_list):
        arg = arg_list[idx]
        if arg == "--":
            break
        if arg in other_value_opts:
            idx += 2
            continue
        if arg in ("-C", "--cd"):
            if idx + 1 < len(arg_list):
                selected = arg_list[idx + 1]
            idx += 2
            continue
        if arg.startswith("--cd="):
            selected = arg.removeprefix("--cd=")
            idx += 1
            continue
        if arg.startswith("-C") and len(arg) > 2:
            selected = arg.removeprefix("-C").removeprefix("=")
            idx += 1
            continue
        idx += 1
    if selected is None or not selected.strip():
        return base_cwd
    cand = Path(selected.strip()).expanduser()
    if cand.is_absolute():
        return cand
    if base_cwd is None:
        return None
    return base_cwd / cand


def _extract_profile_selections(args: tuple[str, ...] | list[str]) -> list[tuple[str, str]]:
    """Extract ``(source_label, profile_name)`` pairs from ``-p``/``--profile`` and ``-c profile=``."""
    profiles: list[tuple[str, str]] = []
    other_value_opts = _VALUE_TAKING_OPTIONS - {"-p", "--profile", "-c", "--config"}
    arg_list = list(args)
    idx = 0
    while idx < len(arg_list):
        arg = arg_list[idx]
        if arg == "--":
            break
        if arg in other_value_opts:
            idx += 2
            continue
        if arg in ("-p", "--profile"):
            if idx + 1 < len(arg_list):
                val = arg_list[idx + 1].strip()
                if val:
                    profiles.append(("--profile/-p", val))
            idx += 2
            continue
        if arg.startswith("--profile="):
            val = arg.removeprefix("--profile=").strip()
            if val:
                profiles.append(("--profile/-p", val))
            idx += 1
            continue
        if arg.startswith("-p") and len(arg) > 2:
            val = arg.removeprefix("-p").removeprefix("=").strip()
            if val:
                profiles.append(("--profile/-p", val))
            idx += 1
            continue
        if arg in ("-c", "--config"):
            raw = arg_list[idx + 1] if idx + 1 < len(arg_list) else ""
            idx += 2
        elif arg.startswith("--config="):
            raw = arg.removeprefix("--config=")
            idx += 1
        elif arg.startswith("-c") and len(arg) > 2:
            raw = arg.removeprefix("-c").removeprefix("=")
            idx += 1
        else:
            idx += 1
            continue
        key, sep, val = raw.partition("=")
        if not sep:
            continue
        normalized = ".".join(part.strip(" \t\"'") for part in key.split(".")).lower()
        if normalized == "profile":
            val_stripped = val.strip()
            chosen = ""
            try:
                parsed = tomllib.loads(f"v = {val_stripped}").get("v")
                if isinstance(parsed, str):
                    chosen = parsed.strip()
            except (ValueError, RecursionError):
                pass
            if not chosen:
                chosen = val_stripped.strip("\"'")
            if chosen:
                profiles.append(("-c profile=", chosen))
    return profiles


def _is_valid_profile_name(name: str) -> bool:
    try:
        validate_launch_id(name)
    except ValueError:
        return False
    return True


def _parse_toml_inline_value(raw_val: str) -> tuple[bool, Any]:
    try:
        parsed = tomllib.loads(f"v = {raw_val}")
    except (ValueError, RecursionError):
        return False, None
    return True, parsed.get("v")


def _features_table_enables_hooks(tbl: Mapping[str, Any]) -> bool:
    """Return True iff *tbl* explicitly enables hooks without disabling either flag."""
    if "codex_hooks" in tbl and tbl.get("codex_hooks") is not True:
        return False
    if "hooks" in tbl and tbl.get("hooks") is not True:
        return False
    return tbl.get("codex_hooks") is True or tbl.get("hooks") is True


def _features_table_disables_hooks(tbl: Mapping[str, Any]) -> bool:
    """Return True iff *tbl* explicitly sets ``codex_hooks`` or ``hooks`` to a non-true value."""
    if "codex_hooks" in tbl and tbl.get("codex_hooks") is not True:
        return True
    if "hooks" in tbl and tbl.get("hooks") is not True:
        return True
    return False


def _mapping_contains_hooks_or_disabled_features(obj: Any) -> str | None:
    """Recursively inspect a parsed TOML table for hook overrides or disabled hook features."""
    if not isinstance(obj, Mapping):
        return None
    for k, v in obj.items():
        lk = str(k).strip(" \t\"'").lower()
        if lk == "hooks":
            return "overrides hooks table"
        if lk == "features":
            if not isinstance(v, Mapping) or not _features_table_enables_hooks(v):
                return "overrides features without enabling codex_hooks/hooks=true"
        elif isinstance(v, Mapping):
            nested = _mapping_contains_hooks_or_disabled_features(v)
            if nested is not None:
                return nested
    return None


def _inspect_codex_profile_config(
    codex_home: Path,
    *,
    selected_profiles: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    ignore_user_config: bool = False,
) -> tuple[list[str], list[str]]:
    """Inspect ``config.toml`` and ALL selected profile configs for hook-disabling settings.

    Checks EVERY distinct selected profile across ``--profile/-p`` and ``-c profile=``
    (refusing conflicting profile selections regardless of argv order), plus legacy
    ``profile = "<p>"`` + ``[profiles.<p>.features]`` in ``config.toml`` and Codex
    0.180.0+ ``<p>.config.toml`` profile files.
    Returns ``(guard_refusals, advisory_warnings)``.
    """
    refusals: list[str] = []
    warnings: list[str] = []
    if ignore_user_config:
        if selected_profiles:
            src, prof = selected_profiles[0]
            refusals.append(
                f"Spend guard is required, but user argv selects Codex profile {prof!r} "
                f"via {src} while --ignore-user-config is active."
            )
        return refusals, warnings

    config_toml = codex_home / "config.toml"
    parsed_root: Mapping[str, Any] | None = None
    if config_toml.is_file():
        try:
            loaded = tomllib.loads(config_toml.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, Mapping):
                parsed_root = loaded
        except (OSError, ValueError, RecursionError) as exc:
            refusals.append(
                f"Spend guard is required, but {config_toml} could not be parsed ({exc})."
            )
            return refusals, warnings

    if parsed_root is not None:
        root_features = parsed_root.get("features")
        if isinstance(root_features, Mapping) and _features_table_disables_hooks(root_features):
            warnings.append(
                f"{config_toml}: [features] disables hooks/codex_hooks; "
                "TokenPak enforces per-launch hooks flags"
            )

    # Deduplicate selected profiles while preserving every distinct profile name and its source.
    distinct_selected: dict[str, str] = {}
    for src, prof in selected_profiles:
        if prof not in distinct_selected:
            distinct_selected[prof] = src

    if len(distinct_selected) > 1:
        names = ", ".join(repr(p) for p in distinct_selected)
        refusals.append(
            f"Spend guard is required, but user argv selects multiple conflicting Codex "
            f"profiles ({names}); refusing fail-closed."
        )

    targets: list[tuple[str, str]] = [(src, prof) for prof, src in distinct_selected.items()]
    if not targets:
        default_profile = ""
        if parsed_root is not None and isinstance(parsed_root.get("profile"), str):
            default_profile = parsed_root["profile"].strip()
        if default_profile:
            targets.append((f"{config_toml} default profile", default_profile))

    if not targets:
        return refusals, warnings

    legacy_profiles = parsed_root.get("profiles") if parsed_root is not None else None
    for source_label, active_profile in targets:
        if not _is_valid_profile_name(active_profile):
            refusals.append(
                f"Spend guard is required, but Codex profile name {active_profile!r} "
                f"(from {source_label}) is invalid."
            )
            continue

        profile_refusals_before = len(refusals)

        # 1. Check legacy [profiles.<active_profile>] inside config.toml.
        legacy_profile_tbl = (
            legacy_profiles.get(active_profile) if isinstance(legacy_profiles, Mapping) else None
        )
        legacy_enables = False
        if isinstance(legacy_profile_tbl, Mapping):
            if "hooks" in legacy_profile_tbl:
                msg = (
                    f"{config_toml}: [profiles.{active_profile}] overrides hooks table; "
                    "refusing guard-required launch."
                )
                refusals.append(msg)
                warnings.append(msg)
            p_features = legacy_profile_tbl.get("features")
            if isinstance(p_features, Mapping):
                if _features_table_disables_hooks(p_features):
                    msg = (
                        f"{config_toml}: [profiles.{active_profile}.features] disables "
                        "codex_hooks/hooks; refusing guard-required launch."
                    )
                    refusals.append(msg)
                    warnings.append(msg)
                elif _features_table_enables_hooks(p_features):
                    legacy_enables = True

        # 2. Check Codex 0.180.0+ profile file <CODEX_HOME>/<active_profile>.config.toml.
        profile_file = codex_home / f"{active_profile}.config.toml"
        file_enables = False
        if profile_file.is_file():
            try:
                parsed_pf = tomllib.loads(profile_file.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError) as exc:
                msg = (
                    f"Spend guard is required, but profile config {profile_file} could not be "
                    f"parsed ({exc})."
                )
                refusals.append(msg)
                warnings.append(msg)
                continue
            if isinstance(parsed_pf, Mapping):
                if "hooks" in parsed_pf:
                    msg = (
                        f"{profile_file}: profile overrides hooks table; "
                        "refusing guard-required launch."
                    )
                    refusals.append(msg)
                    warnings.append(msg)
                pf_features = parsed_pf.get("features")
                if isinstance(pf_features, Mapping):
                    if _features_table_disables_hooks(pf_features):
                        msg = (
                            f"{profile_file}: [features] disables codex_hooks/hooks; "
                            "refusing guard-required launch."
                        )
                        refusals.append(msg)
                        warnings.append(msg)
                    elif _features_table_enables_hooks(pf_features):
                        file_enables = True

        if len(refusals) == profile_refusals_before and not (legacy_enables or file_enables):
            if source_label.endswith("default profile"):
                hint = f"remove or update `profile = {active_profile!r}` in {config_toml}"
            else:
                hint = f"remove {source_label}"
            refusals.append(
                f"Spend guard is required, but Codex profile {active_profile!r} "
                f"(from {source_label}) does not explicitly enable "
                f"features.hooks/features.codex_hooks=true ({hint} or enable hooks explicitly "
                "in the profile config)."
            )

    return refusals, warnings


def _guard_bypass_argv_reasons(
    args: tuple[str, ...] | list[str],
    *,
    codex_home: Path | None = None,
    ignore_user_config: bool = False,
) -> list[str]:
    """Return refusal reasons when user argv or active profile config disables/overrides hooks.

    Shared fail-closed predicate enforced identically by both ``CodexHarnessAdapter``
    (shared launcher) and ``windows_launcher``. Scans before ``--`` (including after
    subcommands such as ``exec -c ...`` / ``exec --disable ...``).
    """
    reasons: list[str] = []
    seen: set[str] = set()

    def _add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    # 1. Check `--disable codex_hooks` / `--disable=codex_hooks` / `--disable hooks` before `--`.
    other_value_opts = _VALUE_TAKING_OPTIONS - {"--disable"}
    skip_next = False
    idx = 0
    arg_list = list(args)
    while idx < len(arg_list):
        arg = arg_list[idx]
        if arg == "--":
            break
        if skip_next:
            skip_next = False
            idx += 1
            continue
        if arg == "--disable":
            if idx + 1 < len(arg_list):
                disabled_vals = {
                    part.strip().lower() for part in arg_list[idx + 1].split(",") if part.strip()
                }
                if disabled_vals & {"codex_hooks", "hooks"}:
                    _add(
                        "Spend guard is required, but user argv disables Codex hooks "
                        f"(--disable {arg_list[idx + 1]})."
                    )
            idx += 2
            continue
        if arg.startswith("--disable="):
            raw_val = arg.removeprefix("--disable=")
            disabled_vals = {part.strip().lower() for part in raw_val.split(",") if part.strip()}
            if disabled_vals & {"codex_hooks", "hooks"}:
                _add(f"Spend guard is required, but user argv disables Codex hooks ({arg}).")
            idx += 1
            continue
        if arg in other_value_opts:
            skip_next = True
        idx += 1

    # 2. Structural key check on every `-c` / `--config` override at ANY depth before `--`:
    #    - Strip whitespace and quotes from every segment.
    #    - Any `features` segment followed by `codex_hooks` or `hooks` must equal exact `true`.
    #    - Any key ending in `features` (at root or under `profiles.<p>`) must set
    #      `codex_hooks=true` or `hooks=true` without disabling either.
    #    - Any other segment equal to `hooks` (all `hooks`, `hooks.*`, `hooks.state.*`,
    #      `profiles.<p>.hooks.*`) is unconditionally refused.
    #    - Any `profiles` / `profiles.<p>` table assignment is parsed and refused unless valid
    #      and free of hook overrides / disabled hook features.
    for key, val in _iter_config_overrides(arg_list):
        segments = [seg.strip(" \t\"'").lower() for seg in key.split(".") if seg.strip(" \t\"'")]
        if not segments:
            continue

        # Check `...features.codex_hooks` / `...features.hooks` at any depth.
        handled_feature_leaf = False
        for seg_idx, seg in enumerate(segments):
            if (
                seg == "features"
                and seg_idx + 1 < len(segments)
                and segments[seg_idx + 1] in ("codex_hooks", "hooks")
            ):
                handled_feature_leaf = True
                if val.strip() != "true":
                    _add(
                        f"Spend guard is required, but user argv sets {key} to {val!r} "
                        "instead of true."
                    )
                break
        if handled_feature_leaf:
            continue

        # Any remaining segment named `hooks` at any depth (hooks, hooks.<any>, hooks.state.*,
        # profiles.<p>.hooks.*) is refused.
        if "hooks" in segments:
            _add(f"Spend guard is required, but user argv overrides hooks config (-c {key}=...).")
            continue

        # Any key ending in `features` (e.g. `features={...}`, `profiles.tp.features={...}`).
        if segments[-1] == "features":
            ok_tbl, parsed_tbl = _parse_toml_inline_value(val)
            if not (
                ok_tbl
                and isinstance(parsed_tbl, Mapping)
                and _features_table_enables_hooks(parsed_tbl)
            ):
                _add(
                    f"Spend guard is required, but user argv overrides {key} "
                    "without enabling codex_hooks/hooks=true."
                )
            continue

        # Table-level `profiles={...}` or `profiles.<name>={...}` overrides.
        if segments[0] == "profiles" and len(segments) <= 2:
            ok_tbl, parsed_tbl = _parse_toml_inline_value(val)
            if not ok_tbl or not isinstance(parsed_tbl, Mapping):
                _add(
                    f"Spend guard is required, but user argv sets unparseable profile override "
                    f"(-c {key}=...)."
                )
                continue
            bad = _mapping_contains_hooks_or_disabled_features(parsed_tbl)
            if bad is not None:
                _add(
                    f"Spend guard is required, but user argv profile override (-c {key}=...) {bad}."
                )

    # 3. Profile selection checks (`-p`, `-pX`, `-p=X`, `--profile[=X]`, `-c profile=`, and
    #    default `profile = "..."` in config.toml + `<profile>.config.toml`).
    selected_profiles = _extract_profile_selections(arg_list)
    if codex_home is not None:
        profile_refusals, _ = _inspect_codex_profile_config(
            codex_home,
            selected_profiles=selected_profiles,
            ignore_user_config=ignore_user_config,
        )
        for refusal in profile_refusals:
            _add(refusal)
    elif selected_profiles:
        names = ", ".join(repr(p) for _, p in selected_profiles)
        _add(
            f"Spend guard is required, but user argv selects Codex profile(s) ({names}) "
            "whose hook enablement cannot be verified."
        )

    return reasons


def _canonical_hook_event(event: str) -> str | None:
    """Return the canonical PascalCase Codex hook event name, or None if unknown."""
    if not isinstance(event, str):
        return None
    low = event.strip().lower()
    return _HOOK_EVENTS_CANONICAL.get(low) or _HOOK_EVENTS_SNAKE_TO_PASCAL.get(low)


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
            # Only the name: the refusal is printed, and the address can hold a token.
            found.append(arg.partition("=")[0])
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
        executable = format_windows_hook_executable(executable)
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


def _codex_hook_override_value(event: str, *, windows: bool | None = None) -> str:
    """Build the TOML ``-c hooks.<Event>=...`` value preserving per-event timeout/statusMessage."""
    canonical = _canonical_hook_event(event)
    if canonical is None:
        raise ValueError(
            f"Unknown Codex hook event {event!r}; expected one of {', '.join(_HOOK_EVENTS)}"
        )
    _, timeout_sec, status_msg = _HOOK_SPECS[canonical]
    cmd = codex_hook_command(canonical, windows=windows)
    fields = [
        'type="command"',
        f"command={_toml_str(cmd)}",
        f"timeout={timeout_sec}",
    ]
    if status_msg is not None:
        fields.append(f"statusMessage={_toml_str(status_msg)}")
    return f"[{{hooks=[{{{','.join(fields)}}}]}}]"


def _codex_hook_declaration_hash(
    event: str,
    command: str,
    *,
    timeout_sec: int = 600,
    status_message: str | None = None,
    matcher: str | None = None,
    is_async: bool = False,
    on_failure: str | None = None,
    include_workspace_roots: bool = False,
    additional_context_limit: int | None = None,
) -> str:
    """Compute Codex 0.179.0's exact ``sha256:...`` ``NormalizedHookIdentity`` hash."""
    canonical = _canonical_hook_event(event)
    if canonical is None:
        raise ValueError(
            f"Unknown Codex hook event {event!r}; expected one of {', '.join(_HOOK_EVENTS)}"
        )
    event_snake = _HOOK_SPECS[canonical][0]
    handler: dict[str, Any] = {
        "async": bool(is_async),
        "command": command,
        "timeout": max(1, int(timeout_sec)),
        "type": "command",
    }
    if status_message is not None:
        handler["statusMessage"] = status_message
    if on_failure is not None:
        handler["onFailure"] = on_failure
    if include_workspace_roots:
        handler["includeWorkspaceRoots"] = True
    # Codex CLI 0.180.0 (`codex-rs/hooks/src/engine/discovery.rs:1039-1060`) discards
    # `additionalContextLimit` for `Stop` during declaration normalization, while retaining
    # non-default values for SessionStart, UserPromptSubmit, PreToolUse, and PostToolUse.
    if (
        canonical != "Stop"
        and additional_context_limit is not None
        and additional_context_limit != _DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT
    ):
        handler["additionalContextLimit"] = int(additional_context_limit)

    identity: dict[str, Any] = {
        "event_name": event_snake,
        "hooks": [handler],
    }
    # Preserve the exact supplied matcher string (including "" and "*") for matcher-capable
    # events — empirically verified against live Codex CLI 0.180.0 `hooks/list` where
    # omitted, "", "*", " ", and "Bash" produce distinct declaration hashes, while
    # non-matcher events (UserPromptSubmit, Stop) omit matcher from identity.
    if canonical in _HOOK_EVENTS_WITH_MATCHERS and isinstance(matcher, str):
        identity["matcher"] = matcher

    serialized = json.dumps(
        identity,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(serialized).hexdigest()


def _handler_command_field(handler: Mapping[str, Any], *, is_windows: bool) -> tuple[str, str]:
    """Return ``(field_name, command_text)`` matching Codex CLI 0.180.0 effective selection.

    When ``commandWindows`` / ``command_windows`` is explicitly present on Windows and
    empty/whitespace-only, returns ``(field, "")`` WITHOUT falling back to POSIX ``command``.
    """
    field, cmd = select_codex_effective_command(handler, is_windows=is_windows)
    return field or "command", cmd


def _is_tokenpak_hook_command(command: str, *, windows: bool | None = None) -> bool:
    """Single source of truth for TokenPak Codex hook ownership (shared with ``hooks.py``)."""
    return is_tokenpak_hook_command(command, windows=windows)


def _is_stale_windows_bash_hook(command: str, *, is_windows: bool) -> bool:
    return is_stale_windows_bash_hook(command, is_windows=is_windows)


def _is_ambiguous_windows_bash_hook(command: str, *, is_windows: bool) -> bool:
    """Return True for non-owned Windows ``bash`` commands mentioning ``tokenpak``."""
    return is_ambiguous_windows_bash_hook(command, is_windows=is_windows)


def _hash_for_handler(
    canonical_event: str,
    group: Mapping[str, Any],
    handler: Mapping[str, Any],
    *,
    is_windows: bool,
) -> tuple[str, str] | None:
    """Return ``(resolved_cmd, declaration_hash)`` for a command hook handler dict."""
    if handler.get("type") not in (None, "command"):
        return None
    _, cmd = _handler_command_field(handler, is_windows=is_windows)
    if not cmd.strip():
        return None
    raw_timeout = handler.get("timeout")
    timeout_sec = (
        raw_timeout if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) else 600
    )
    status_msg = (
        handler.get("statusMessage") if isinstance(handler.get("statusMessage"), str) else None
    )
    matcher = group.get("matcher") if isinstance(group.get("matcher"), str) else None
    is_async = bool(handler.get("async", False))
    on_failure = handler.get("onFailure") if isinstance(handler.get("onFailure"), str) else None
    include_roots = bool(handler.get("includeWorkspaceRoots", False))
    raw_limit = handler.get("additionalContextLimit")
    ctx_limit = (
        raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else None
    )
    decl_hash = _codex_hook_declaration_hash(
        canonical_event,
        cmd,
        timeout_sec=timeout_sec,
        status_message=status_msg,
        matcher=matcher,
        is_async=is_async,
        on_failure=on_failure,
        include_workspace_roots=include_roots,
        additional_context_limit=ctx_limit,
    )
    return cmd, decl_hash


_U64_MAX = (1 << 64) - 1
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_VALID_CODEX_ON_FAILURE: frozenset[str] = frozenset({"continue", "block"})
_VALID_CODEX_HANDLER_TYPES: frozenset[str] = frozenset({"command", "prompt", "agent", "mcp_tool"})
# Exact 14 hook events supported by Codex CLI 0.180.0 (`codex-rs/protocol/src/hooks.rs:11-41`),
# empirically verified against live `codex-cli 0.180.0 app-server hooks/list`.
_KNOWN_CODEX_HOOK_EVENT_KEYS: frozenset[str] = CODEX_RUNTIME_HOOK_EVENTS


def _validate_hook_state_table(state_tbl: Any, path: Path) -> str | None:
    """Validate Codex 0.180.0 ``[hooks.state]`` table entries against ``HookStateToml``.

    Matches live Codex 0.180.0 (`codex-rs/hooks/src/config_rules.rs:38-48`):
    - ``hooks.state`` must be a table of tables.
    - Every entry's ``enabled`` (if present) MUST be a ``bool`` (never ``"false"`` or ``0``).
    - Every entry's ``trusted_hash`` and ``trusted_content_hash`` (if present) MUST be ``str``.
    """
    if not isinstance(state_tbl, Mapping):
        return f"{path}: hooks.state must be a table"
    for state_key, entry in state_tbl.items():
        if not isinstance(entry, Mapping):
            return f"{path}: hooks.state.{state_key!r} must be a table"
        if "enabled" in entry and not isinstance(entry["enabled"], bool):
            return f"{path}: hooks.state.{state_key!r}.enabled must be a boolean"
        if "trusted_hash" in entry and not isinstance(entry["trusted_hash"], str):
            return f"{path}: hooks.state.{state_key!r}.trusted_hash must be a string"
        if "trusted_content_hash" in entry and not isinstance(entry["trusted_content_hash"], str):
            return f"{path}: hooks.state.{state_key!r}.trusted_content_hash must be a string"
    return None


def _is_u64(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _U64_MAX


def _is_toml_representable(value: Any, *, depth: int = 0) -> bool:
    """Return True iff *value* converts cleanly to ``toml::Value`` (no nulls, finite floats, i64 ints)."""
    if depth > _MAX_HOOKS_JSON_DEPTH or value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return _I64_MIN <= value <= _I64_MAX
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, (str, datetime.datetime, datetime.date, datetime.time)):
        return True
    if isinstance(value, list):
        return all(_is_toml_representable(item, depth=depth + 1) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(k, str) and _is_toml_representable(v, depth=depth + 1)
            for k, v in value.items()
        )
    return False


def _handler_codex_effective_command(handler: Mapping[str, Any], *, is_windows: bool) -> str:
    """Return the exact command Codex 0.180.0 selects for *handler* on this platform."""
    _, cmd = select_codex_effective_command(handler, is_windows=is_windows)
    return cmd


def _validate_codex_hooks_document_schema(
    doc: Mapping[str, Any], hooks_path: Path, *, is_toml: bool = False
) -> str | None:
    """Validate nested Codex ``hooks.json`` or ``config.toml`` ``[hooks]`` schema (Codex 0.180.0).

    Empirically verified against live ``codex-cli 0.180.0`` and ``codex-rs/protocol/src/hooks.rs``:
    - ``type == "command"`` REQUIRES string ``command`` (even when ``commandWindows`` is present).
    - Duplicate Windows command aliases (``commandWindows`` + ``command_windows``) are rejected.
    - ``mcp_tool`` requires string ``server`` and ``tool``, and when ``input`` is present it MUST
      be an object (``null`` rejected) whose values are recursively TOML-representable (no ``null``,
      finite floats, ``i64`` integers).
    - ``timeout`` and ``additionalContextLimit`` must be ``u64`` (``0 <= v <= 2**64 - 1``, not bool/float/str).
    - ``async`` and ``includeWorkspaceRoots``, when present as keys, must be ``bool`` (``null`` rejected).
    - ``onFailure``, when non-null, must be ``"continue"`` or ``"block"``.
    - ``prompt`` and ``agent`` deserialize cleanly (Codex skips unsupported prompt/agent handlers
      without discarding sibling hooks).
    - In TOML ``config.toml``, ``hooks.state`` is the approval table (dict) and unknown keys are
      ignored, while all known hook event tables must validate completely.
    """
    if not is_toml:
        desc = doc.get("description")
        if desc is not None and not isinstance(desc, str):
            return f"{hooks_path}: 'description' must be a string"
    hooks_map = doc.get("hooks")
    if not isinstance(hooks_map, dict):
        return f"{hooks_path}: top-level 'hooks' is not an object"

    for event_key, groups in hooks_map.items():
        if is_toml:
            if event_key == "state":
                state_err = _validate_hook_state_table(groups, hooks_path)
                if state_err is not None:
                    return state_err
                continue
            if event_key not in _KNOWN_CODEX_HOOK_EVENT_KEYS:
                continue
        if not isinstance(groups, list):
            return f"{hooks_path}: hooks.{event_key!r} must be a list of rule groups"
        for g_idx, group in enumerate(groups):
            if not isinstance(group, dict):
                return f"{hooks_path}: hooks.{event_key}[{g_idx}] must be an object"
            matcher = group.get("matcher")
            if matcher is not None and not isinstance(matcher, str):
                return f"{hooks_path}: hooks.{event_key}[{g_idx}].matcher must be a string"
            # Per Codex 0.180.0 (`codex-rs/protocol/src/hooks.rs:143-149`), `MatcherGroup.hooks`
            # defaults to an empty vector when omitted (still rejecting non-list when present).
            if "hooks" in group:
                entries = group["hooks"]
                if not isinstance(entries, list):
                    return f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks must be a list"
            else:
                entries = []
            for h_idx, handler in enumerate(entries):
                if not isinstance(handler, dict):
                    return (
                        f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}] must be an object"
                    )
                htype = handler.get("type")
                if not isinstance(htype, str) or htype not in _VALID_CODEX_HANDLER_TYPES:
                    return (
                        f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}] missing or "
                        f"invalid 'type' ({htype!r})"
                    )
                if htype == "command":
                    if not isinstance(handler.get("command"), str):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}] missing "
                            "required string 'command'"
                        )
                    if "commandWindows" in handler and "command_windows" in handler:
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}] sets both "
                            "'commandWindows' and 'command_windows' aliases"
                        )
                    for win_cf in ("commandWindows", "command_windows"):
                        if win_cf in handler and handler[win_cf] is not None:
                            if not isinstance(handler[win_cf], str):
                                return (
                                    f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}]."
                                    f"{win_cf} must be a string"
                                )
                elif htype == "mcp_tool":
                    for req_field in ("server", "tool"):
                        if not isinstance(handler.get(req_field), str):
                            return (
                                f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}] "
                                f"mcp_tool handler missing required string '{req_field}'"
                            )
                    if "input" in handler:
                        raw_inp = handler["input"]
                        if not isinstance(raw_inp, dict) or not _is_toml_representable(raw_inp):
                            return (
                                f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}].input "
                                "must be an object containing recursively TOML-representable values "
                                "(no nulls, finite floats, i64 integers)"
                            )
                # `prompt` and `agent` variants deserialize cleanly in Codex 0.180.0
                # (Codex ignores extra fields on those variants and skips them with a warning
                # without discarding sibling command hooks).

                if "timeout" in handler and handler["timeout"] is not None:
                    if not _is_u64(handler["timeout"]):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}].timeout "
                            "must be an unsigned 64-bit integer"
                        )
                # In Codex's Rust serde structs, `async` and `includeWorkspaceRoots` are bool
                # with #[serde(default)] (not Option<bool>), so explicit JSON `null` is rejected!
                if "async" in handler:
                    if not isinstance(handler["async"], bool):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}].async "
                            "must be a boolean (null rejected)"
                        )
                if "includeWorkspaceRoots" in handler:
                    if not isinstance(handler["includeWorkspaceRoots"], bool):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}]."
                            "includeWorkspaceRoots must be a boolean (null rejected)"
                        )
                if "statusMessage" in handler and handler["statusMessage"] is not None:
                    if not isinstance(handler["statusMessage"], str):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}]."
                            "statusMessage must be a string"
                        )
                if "onFailure" in handler and handler["onFailure"] is not None:
                    if (
                        not isinstance(handler["onFailure"], str)
                        or handler["onFailure"] not in _VALID_CODEX_ON_FAILURE
                    ):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}].onFailure "
                            f"must be 'continue' or 'block' (got {handler['onFailure']!r})"
                        )
                if (
                    "additionalContextLimit" in handler
                    and handler["additionalContextLimit"] is not None
                ):
                    if not _is_u64(handler["additionalContextLimit"]):
                        return (
                            f"{hooks_path}: hooks.{event_key}[{g_idx}].hooks[{h_idx}]."
                            "additionalContextLimit must be an unsigned 64-bit integer"
                        )
    return None


def _is_unconditional_matcher(
    group: Mapping[str, Any], *, canonical_event: str | None = None
) -> bool:
    """Return True iff *group* matches every occurrence of its event without restriction.

    Per Codex 0.180.0 (``codex-rs/hooks/src/events/common.rs:157-177``), non-matcher
    events (``UserPromptSubmit``, ``Stop``) ignore the ``matcher`` field completely and
    execute unconditionally. For matcher-capable events (``PreToolUse``, ``SessionStart``,
    ``PostToolUse``), only exact ``None``, ``""``, or ``"*"`` is unconditional (whitespace
    ``" "`` is treated as a restrictive literal matcher).
    """
    if canonical_event is not None and canonical_event not in _HOOK_EVENTS_WITH_MATCHERS:
        return True
    matcher = group.get("matcher")
    return matcher is None or matcher in ("", "*")


def _read_hooks_json_strict_for_codex(hooks_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Strictly parse and schema-validate ``hooks.json`` using Codex 0.180.0 acceptance rules.

    Empirically verified on Codex CLI 0.180.0: UTF-8 BOM, duplicate JSON keys, unknown
    top-level keys, malformed event containers, missing handler ``type`` or ``command``,
    duplicate ``commandWindows``/``command_windows`` aliases, ``async: null``, invalid
    ``onFailure`` enum values, non-string ``matcher``, and out-of-range/non-u64 ``timeout``
    cause Codex to discard ``hooks.json`` and load zero hooks. Global hook reuse MUST
    reject such files so TokenPak falls back to per-launch declarations.
    """
    if not hooks_path.is_file():
        return None, None
    try:
        raw_bytes = hooks_path.read_bytes()
    except OSError as exc:
        return None, f"{hooks_path}: could not read file ({type(exc).__name__})"
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return None, f"{hooks_path}: starts with UTF-8 BOM (Codex rejects BOM in hooks.json)"
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"{hooks_path}: invalid UTF-8 ({exc})"
    try:
        root_node = _StrictJsonSpanParser(raw_text).parse()
    except (ValueError, RecursionError) as exc:
        return None, f"{hooks_path}: strict JSON parse error ({exc})"
    if not isinstance(root_node.value, dict):
        return None, f"{hooks_path}: top-level JSON value is not an object"
    unknown_keys = sorted(set(root_node.value.keys()) - {"description", "hooks"})
    if unknown_keys:
        return None, f"{hooks_path}: Codex rejects unknown top-level key {unknown_keys[0]!r}"

    def _materialize(node: _JsonNode) -> Any:
        if isinstance(node.value, dict):
            return {k: _materialize(v) for k, v in node.value.items()}
        if isinstance(node.value, list):
            return [_materialize(item) for item in node.value]
        return node.value

    doc = _materialize(root_node)
    schema_err = _validate_codex_hooks_document_schema(doc, hooks_path)
    if schema_err is not None:
        return None, schema_err
    return doc, None


def _existing_valid_global_tokenpak_hooks(
    codex_home: Path,
    *,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, tuple[tuple[str, ...], str, str]]:
    """Scan ``CODEX_HOME/hooks.json`` and ``config.toml`` for positively verified global hooks.

    Strict eligibility rules (separate from permissive legacy/repair ownership detection):
    - Exact PascalCase enclosing event keys only (``SessionStart``, ``UserPromptSubmit``,
      ``PreToolUse``, ``PostToolUse``, ``Stop`` — never ``pre_tool_use`` or ``stop``).
    - Strict Codex 0.180.0 JSON + nested schema validation.
    - Synchronous execution required (``async: true`` / ``async = true`` rejected because
      Codex only applies blocking/control and ``additionalContext`` effects on synchronous
      hooks).
    - Unconditional matcher coverage (``None``, ``""``, or ``"*"`` only).
    - Codex's exact platform command selection (empty/whitespace ``commandWindows`` does
      NOT fall back to ``command``).
    - :func:`assess_hook_startability` returns ``"verified"`` with exact-case event
      dispatch and same-environment Python identity.
    """
    found: dict[str, tuple[tuple[str, ...], str, str]] = {}

    def _scan_hooks_map(hooks_map: Mapping[str, Any], source_path: Path) -> None:
        raw_src = str(source_path)
        resolved_src = str(source_path.resolve(strict=False))
        src_variants = (raw_src,) if raw_src == resolved_src else (resolved_src, raw_src)
        for event, groups in hooks_map.items():
            # Strict global reuse requires exact PascalCase event keys matching Codex 0.180.0.
            if event not in _HOOK_SPECS or event in found or not isinstance(groups, list):
                continue
            canonical = event
            event_snake = _HOOK_SPECS[canonical][0]
            for g_idx, group in enumerate(groups):
                if not isinstance(group, Mapping):
                    continue
                if not _is_unconditional_matcher(group, canonical_event=canonical):
                    continue
                entries = group.get("hooks")
                if not isinstance(entries, list):
                    continue
                for h_idx, handler in enumerate(entries):
                    if not isinstance(handler, Mapping):
                        continue
                    if handler.get("type") != "command":
                        continue
                    # Asynchronous hooks cannot enforce blocking/guard control effects in Codex.
                    if handler.get("async") is True:
                        continue
                    cmd = _handler_codex_effective_command(handler, is_windows=is_windows)
                    if not cmd or not _is_tokenpak_hook_command(cmd, windows=is_windows):
                        continue
                    status, _reason = assess_hook_startability(
                        cmd,
                        windows=is_windows,
                        env=env,
                        cwd=cwd,
                        require_current_python=True,
                        expected_event=canonical,
                    )
                    if status != "verified":
                        continue
                    hashed = _hash_for_handler(canonical, group, handler, is_windows=is_windows)
                    if hashed is None:
                        continue
                    resolved_cmd, decl_hash = hashed
                    keys = tuple(f"{src}:{event_snake}:{g_idx}:{h_idx}" for src in src_variants)
                    found[canonical] = (keys, decl_hash, resolved_cmd)
                    break
                if canonical in found:
                    break

    hooks_json = codex_home / "hooks.json"
    if hooks_json.is_file():
        data, err = _read_hooks_json_strict_for_codex(hooks_json)
        if not err and data is not None:
            hooks_map = data.get("hooks")
            if isinstance(hooks_map, dict):
                _scan_hooks_map(hooks_map, hooks_json)

    config_toml = codex_home / "config.toml"
    if config_toml.is_file():
        try:
            parsed = tomllib.loads(config_toml.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("hooks"), dict):
            toml_schema_err = _validate_codex_hooks_document_schema(
                {"hooks": parsed["hooks"]}, config_toml, is_toml=True
            )
            if toml_schema_err is None:
                _scan_hooks_map(parsed["hooks"], config_toml)

    return found


def _agents_md_has_tokenpak_section(codex_home: Path) -> bool:
    """Return True if ``CODEX_HOME/AGENTS.md`` already contains TokenPak guidance."""
    agents_md = codex_home / "AGENTS.md"
    if not agents_md.is_file():
        return False
    try:
        text = agents_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if "<!-- tokenpak-companion:begin" in text:
        return True
    return any(line.rstrip() == "# TokenPak Companion" for line in text.splitlines())


def _scan_global_tokenpak_hook_faults(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Read-only scan returning ``(repairable, blocking_manual)`` TokenPak hook faults."""
    is_windows = (os.name == "nt") if windows is None else windows
    data, err = read_json_tolerant(hooks_path)
    if err or data is None:
        return [], []
    hooks_map = data.get("hooks")
    if not isinstance(hooks_map, dict):
        return [], []
    repairable: list[tuple[str, str, str]] = []
    blocking_manual: list[tuple[str, str, str]] = []
    for event, groups in hooks_map.items():
        if not isinstance(event, str):
            continue
        ev_rep, ev_blk = classify_event_tokenpak_faults(
            event,
            groups,
            is_windows=is_windows,
            env=env,
            cwd=cwd,
            require_canonical_event=True,
        )
        repairable.extend(ev_rep)
        blocking_manual.extend(ev_blk)
    return repairable, blocking_manual


def find_broken_global_tokenpak_hooks(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> list[tuple[str, str, str]]:
    """Read-only scan for auto-repairable broken TokenPak hooks in *hooks_path* on any platform.

    Excludes intentionally retained non-blocking redundant slots (which surgical repair
    leaves untouched to preserve neighboring user hook indices) and non-repairable
    blocking slots (reported via :func:`find_blocking_manual_global_tokenpak_hooks`).
    """
    repairable, _ = _scan_global_tokenpak_hook_faults(hooks_path, windows=windows, env=env, cwd=cwd)
    return repairable


def find_blocking_manual_global_tokenpak_hooks(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> list[tuple[str, str, str]]:
    """Read-only scan for broken synchronous blocking TokenPak hooks needing manual cleanup."""
    _, blocking_manual = _scan_global_tokenpak_hook_faults(
        hooks_path, windows=windows, env=env, cwd=cwd
    )
    return blocking_manual


def find_stale_windows_bash_hooks(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> list[tuple[str, str]]:
    """Read-only scan for auto-repairable Windows ``bash`` TokenPak hooks in *hooks_path*."""
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows:
        return []
    return [
        (event, cmd)
        for event, cmd, _ in find_broken_global_tokenpak_hooks(
            hooks_path, windows=True, env=env, cwd=cwd
        )
        if _is_stale_windows_bash_hook(cmd, is_windows=True)
    ]


class _JsonNode:
    """Strict RFC 8259 parsed JSON value with exact source character span ``(start, end)``."""

    __slots__ = ("value", "start", "end")

    def __init__(self, value: Any, start: int, end: int) -> None:
        self.value = value
        self.start = start
        self.end = end


class _StrictJsonSpanParser:
    """Strict RFC 8259 JSON parser recording exact string spans and rejecting duplicate keys."""

    _WS = frozenset(" \t\r\n")
    _NUM_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")

    def __init__(self, text: str) -> None:
        self.text = text
        self.length = len(text)
        self.pos = 0

    def _skip_ws(self) -> None:
        text = self.text
        n = self.length
        p = self.pos
        while p < n and text[p] in self._WS:
            p += 1
        self.pos = p

    def parse(self) -> _JsonNode:
        self._skip_ws()
        node = self._parse_value(0)
        self._skip_ws()
        if self.pos != self.length:
            raise ValueError(f"unexpected trailing data at character {self.pos}")
        return node

    def _parse_value(self, depth: int) -> _JsonNode:
        if depth > _MAX_HOOKS_JSON_DEPTH:
            raise ValueError("JSON nesting exceeds safe depth limit")
        self._skip_ws()
        if self.pos >= self.length:
            raise ValueError("unexpected end of JSON input")
        ch = self.text[self.pos]
        if ch == "{":
            return self._parse_object(depth + 1)
        if ch == "[":
            return self._parse_array(depth + 1)
        if ch == '"':
            return self._parse_string()
        if ch == "t" and self.text.startswith("true", self.pos):
            start = self.pos
            self.pos += 4
            return _JsonNode(True, start, self.pos)
        if ch == "f" and self.text.startswith("false", self.pos):
            start = self.pos
            self.pos += 5
            return _JsonNode(False, start, self.pos)
        if ch == "n" and self.text.startswith("null", self.pos):
            start = self.pos
            self.pos += 4
            return _JsonNode(None, start, self.pos)
        if ch == "-" or ("0" <= ch <= "9"):
            match = self._NUM_RE.match(self.text, self.pos)
            if match is None:
                raise ValueError(f"invalid JSON number at character {self.pos}")
            start = self.pos
            self.pos = match.end()
            return _JsonNode(json.loads(match.group(0)), start, self.pos)
        raise ValueError(f"unexpected JSON token {ch!r} at character {self.pos}")

    def _parse_string(self) -> _JsonNode:
        start = self.pos
        text = self.text
        n = self.length
        p = start + 1
        while p < n:
            ch = text[p]
            if ch == '"':
                raw = text[start : p + 1]
                decoded = json.loads(raw)
                try:
                    decoded.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError("JSON string contains lone surrogate") from exc
                self.pos = p + 1
                return _JsonNode(decoded, start, self.pos)
            if ch == "\\":
                p += 2
                continue
            if ord(ch) < 0x20:
                raise ValueError(f"unescaped control character in JSON string at {p}")
            p += 1
        raise ValueError("unterminated JSON string")

    def _parse_array(self, depth: int) -> _JsonNode:
        start = self.pos
        self.pos += 1
        items: list[_JsonNode] = []
        self._skip_ws()
        if self.pos < self.length and self.text[self.pos] == "]":
            self.pos += 1
            return _JsonNode(items, start, self.pos)
        while True:
            items.append(self._parse_value(depth))
            self._skip_ws()
            if self.pos >= self.length:
                raise ValueError("unterminated JSON array")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                continue
            if ch == "]":
                self.pos += 1
                return _JsonNode(items, start, self.pos)
            raise ValueError(f"expected ',' or ']' in JSON array at character {self.pos}")

    def _parse_object(self, depth: int) -> _JsonNode:
        start = self.pos
        self.pos += 1
        obj: dict[str, _JsonNode] = {}
        self._skip_ws()
        if self.pos < self.length and self.text[self.pos] == "}":
            self.pos += 1
            return _JsonNode(obj, start, self.pos)
        while True:
            self._skip_ws()
            if self.pos >= self.length or self.text[self.pos] != '"':
                raise ValueError(f"expected JSON object key string at character {self.pos}")
            key_node = self._parse_string()
            key = str(key_node.value)
            if key in obj:
                raise ValueError(f"duplicate JSON key {key!r}")
            self._skip_ws()
            if self.pos >= self.length or self.text[self.pos] != ":":
                raise ValueError(f"expected ':' after key {key!r} at character {self.pos}")
            self.pos += 1
            obj[key] = self._parse_value(depth)
            self._skip_ws()
            if self.pos >= self.length:
                raise ValueError("unterminated JSON object")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                continue
            if ch == "}":
                self.pos += 1
                return _JsonNode(obj, start, self.pos)
            raise ValueError(f"expected ',' or '}}' in JSON object at character {self.pos}")


def _build_repaired_hooks_bytes(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[bytes | None, bytes | None, int, str | None]:
    """Compute byte-preserving surgical repairs for broken TokenPak hooks in *hooks_path*.

    Replaces ONLY exact JSON string-literal spans for positively owned TokenPak hooks
    that fail startability checks (stale Windows ``bash`` hooks, missing absolute/relative/PATH
    interpreters, dead venvs, or deleted ``.sh``/``.py`` scripts). Preserves all surrounding
    bytes, BOM, line endings, indentation, non-ASCII text, untouched user escapes, and
    non-owned or indeterminate user-customized commands. Refuses duplicate JSON keys,
    non-UTF-8 files, and unparseable documents.

    Returns ``(original_bytes, repaired_bytes, repaired_count, error_or_none)``.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not hooks_path.is_file():
        return None, None, 0, None
    try:
        raw_bytes = hooks_path.read_bytes()
    except OSError as exc:
        return None, None, 0, f"{hooks_path}: could not read file ({type(exc).__name__})"

    bom_bytes = b"\xef\xbb\xbf" if raw_bytes.startswith(b"\xef\xbb\xbf") else b""
    body_bytes = raw_bytes[len(bom_bytes) :]
    try:
        raw_text = body_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return (
            raw_bytes,
            None,
            0,
            f"{hooks_path}: non-UTF-8 file cannot be safely repaired in place ({exc})",
        )

    try:
        root_node = _StrictJsonSpanParser(raw_text).parse()
    except (ValueError, RecursionError) as exc:
        return (
            raw_bytes,
            None,
            0,
            f"{hooks_path}: refusing automatic hook repair on strict JSON error ({exc})",
        )

    if not isinstance(root_node.value, dict):
        return raw_bytes, None, 0, f"{hooks_path}: expected JSON object at top level"
    hooks_node = root_node.value.get("hooks")
    if hooks_node is None or not isinstance(hooks_node.value, dict):
        return raw_bytes, None, 0, f"{hooks_path}: top-level 'hooks' is not a JSON object"

    def _select_handler_cmd_node(handler_map: dict[str, _JsonNode]) -> _JsonNode | None:
        # Reject duplicate Windows override aliases on ALL platforms (R9-N3: matches Codex's
        # strict serde rejection regardless of OS so POSIX repair never edits invalid entries).
        if "commandWindows" in handler_map and "command_windows" in handler_map:
            return None
        if is_windows:
            for field in ("commandWindows", "command_windows"):
                if field in handler_map and handler_map[field].value is not None:
                    win_cand = handler_map[field]
                    if isinstance(win_cand.value, str) and win_cand.value.strip():
                        return win_cand
                    # Explicit empty/whitespace Windows override disables the handler on
                    # Windows — NEVER fall back to rewriting inactive POSIX `command`.
                    return None
        cand = handler_map.get("command")
        if cand is not None and isinstance(cand.value, str):
            return cand
        return None

    replacements: list[tuple[int, int, str]] = []
    repaired_handlers = 0
    for event, groups_node in hooks_node.value.items():
        canonical_event = _canonical_hook_event(event)
        if canonical_event is None or not isinstance(groups_node.value, list):
            continue
        # Event-wide coverage & prioritized candidate scan (R8-B3, R9-B4, R11-N1):
        # - Priority 0: synchronous + unconditional coverage (what strict global reuse requires).
        # - Priority 1: synchronous + restricted matcher (tracked per distinct matcher so
        #   distinct restricted matchers like `^shell_command$` and `^apply_patch$` do not
        #   suppress each other while same-matcher siblings never duplicate).
        # - Priority 2: asynchronous handler.
        has_verified_sync_uncond = False
        has_verified_any = False
        verified_sync_matchers: set[tuple[str, str]] = set()
        verified_sync_uncond_blk_slots: list[tuple[tuple[int, int], bool]] = []
        verified_sync_blk_slots_by_matcher: dict[
            tuple[str, str], list[tuple[tuple[int, int], bool]]
        ] = {}
        verified_sync_blk_nodes_by_matcher: dict[
            tuple[str, str], list[tuple[tuple[int, int], dict[str, _JsonNode], _JsonNode]]
        ] = {}
        verified_sync_nonblocking_by_matcher: dict[
            tuple[str, str], list[tuple[dict[str, _JsonNode], _JsonNode]]
        ] = {}
        user_mixed_slots: set[tuple[int, int]] = set()
        p0_candidates: list[
            tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
        ] = []
        p1_by_matcher: dict[
            tuple[str, str],
            list[
                tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
            ],
        ] = {}
        p2_candidates: list[
            tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
        ] = []
        all_fault_candidates: list[
            tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
        ] = []
        event_handlers: list[
            tuple[tuple[int, int], tuple[str, str], bool, bool, bool, dict[str, _JsonNode]]
        ] = []
        for g_idx, group_node in enumerate(groups_node.value):
            if not isinstance(group_node.value, dict):
                continue
            matcher_node = group_node.value.get("matcher")
            matcher_val = matcher_node.value if matcher_node is not None else None
            matcher_key = (type(matcher_val).__name__, str(matcher_val))
            is_uncond = _is_unconditional_matcher(
                {"matcher": matcher_val}, canonical_event=canonical_event
            )
            entries_node = group_node.value.get("hooks")
            if entries_node is None or not isinstance(entries_node.value, list):
                continue
            for h_idx, handler_node in enumerate(entries_node.value):
                if not isinstance(handler_node.value, dict):
                    continue
                h_map: dict[str, _JsonNode] = handler_node.value
                slot = (g_idx, h_idx)
                plain_own = {
                    k: v.value
                    for k, v in h_map.items()
                    if k in ("type", "command", "commandWindows", "command_windows")
                }
                if is_user_or_mixed_hook_handler(plain_own):
                    user_mixed_slots.add(slot)
                t_node = h_map.get("type")
                if t_node is not None and t_node.value != "command":
                    continue
                async_node = h_map.get("async")
                is_sync = async_node is None or async_node.value is not True
                on_fail_node = h_map.get("onFailure")
                is_blocking = is_blocking_failure_handler(
                    {
                        "async": async_node.value if async_node is not None else None,
                        "onFailure": on_fail_node.value if on_fail_node is not None else None,
                    }
                )
                event_handlers.append((slot, matcher_key, is_uncond, is_sync, is_blocking, h_map))
                c_node = _select_handler_cmd_node(h_map)
                if c_node is None:
                    continue
                c_str = str(c_node.value)
                if not _is_tokenpak_hook_command(c_str, windows=is_windows):
                    continue
                c_st, _ = assess_hook_startability(
                    c_str,
                    windows=is_windows,
                    env=env,
                    cwd=cwd,
                    require_current_python=False,
                    expected_event=canonical_event,
                )
                if c_st == "verified":
                    has_verified_any = True
                    if is_sync and is_uncond:
                        has_verified_sync_uncond = True
                        if is_blocking:
                            verified_sync_uncond_blk_slots.append(
                                (slot, is_mixed_ownership_handler(plain_own))
                            )
                    elif is_sync:
                        verified_sync_matchers.add(matcher_key)
                        if is_blocking:
                            verified_sync_blk_slots_by_matcher.setdefault(matcher_key, []).append(
                                (slot, is_mixed_ownership_handler(plain_own))
                            )
                            verified_sync_blk_nodes_by_matcher.setdefault(matcher_key, []).append(
                                (slot, h_map, c_node)
                            )
                        else:
                            verified_sync_nonblocking_by_matcher.setdefault(matcher_key, []).append(
                                (h_map, c_node)
                            )
                elif c_st == "fault":
                    cand_tuple = (slot, matcher_key, is_uncond, is_sync, h_map, c_node)
                    all_fault_candidates.append(cand_tuple)
                    if is_sync and is_uncond:
                        p0_candidates.append(cand_tuple)
                    elif is_sync:
                        p1_by_matcher.setdefault(matcher_key, []).append(cand_tuple)
                    else:
                        p2_candidates.append(cand_tuple)

        def _slot_moves_behind_user(cov_slot: tuple[int, int], fault_slot: tuple[int, int]) -> bool:
            if cov_slot <= fault_slot:
                return False
            return any(fault_slot < u < cov_slot for u in user_mixed_slots)

        def _cand_is_blocking(
            cand: tuple[
                tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode
            ],
        ) -> bool:
            _, _, _, _, hm, _ = cand
            return is_blocking_failure_handler(
                {
                    "async": hm["async"].value if "async" in hm else None,
                    "onFailure": hm["onFailure"].value if "onFailure" in hm else None,
                }
            )

        def _cand_is_mixed(
            cand: tuple[
                tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode
            ],
        ) -> bool:
            _, _, _, _, hm, _ = cand
            return is_mixed_ownership_handler(
                {
                    k: v.value
                    for k, v in hm.items()
                    if k in ("command", "commandWindows", "command_windows")
                }
            )

        def _pick_cand(
            cands: list[
                tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
            ],
        ) -> tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]:
            blk_slots = [c[0] for c in cands if _cand_is_blocking(c)]
            earliest_blk = min(blk_slots) if blk_slots else None

            def _key(
                indexed: tuple[
                    int,
                    tuple[
                        tuple[int, int],
                        tuple[str, str],
                        bool,
                        bool,
                        dict[str, _JsonNode],
                        _JsonNode,
                    ],
                ],
            ) -> tuple[int, int, int, int]:
                pos, cand = indexed
                c_slot, _, _, _, hm, _ = cand
                plain_c = {
                    k: v.value
                    for k, v in hm.items()
                    if k
                    in (
                        "type",
                        "command",
                        "commandWindows",
                        "command_windows",
                        "async",
                        "onFailure",
                    )
                }
                c_blk = is_blocking_failure_handler(plain_c)
                c_can_dis = can_surgically_disable_blocking_override(
                    plain_c, is_windows=is_windows, canon_ev=canonical_event
                )
                return (
                    0 if c_blk else 1,
                    1
                    if (
                        earliest_blk is not None
                        and c_blk
                        and _slot_moves_behind_user(c_slot, earliest_blk)
                    )
                    else 0,
                    0 if not c_can_dis else 1,
                    pos,
                )

            return min(enumerate(cands), key=_key)[1]

        selected_candidates: list[
            tuple[tuple[int, int], tuple[str, str], bool, bool, dict[str, _JsonNode], _JsonNode]
        ] = []
        if not has_verified_sync_uncond:
            p0_elig = [c for c in p0_candidates if not (_cand_is_mixed(c) and _cand_is_blocking(c))]
            p1_elig_by_matcher = {
                m_key: m_elig
                for m_key, m_nodes in p1_by_matcher.items()
                if m_key not in verified_sync_matchers
                and (
                    m_elig := [
                        c for c in m_nodes if not (_cand_is_mixed(c) and _cand_is_blocking(c))
                    ]
                )
            }
            if p0_elig:
                selected_candidates.append(_pick_cand(p0_elig))
            elif p1_elig_by_matcher:
                for m_elig in p1_elig_by_matcher.values():
                    selected_candidates.append(_pick_cand(m_elig))
            elif p2_candidates and not has_verified_any:
                selected_candidates.append(p2_candidates[0])

        # R30-B3 / R31-N4 / R32-B2 / R32-N4: Unconditional `continue`/default coverage
        # (verified or planned) NEVER subsumes a pure restricted matcher's `onFailure: "block"`
        # handler, and an unconditional blocking handler behind a user hook NEVER subsumes an
        # earlier restricted blocking handler before that user hook.
        planned_uncond_blk_slots: list[tuple[tuple[int, int], bool]] = list(
            verified_sync_uncond_blk_slots
        ) + [
            (cand[0], _cand_is_mixed(cand))
            for cand in selected_candidates
            if cand[3] and cand[2] and _cand_is_blocking(cand)
        ]
        planned_blk_slots_by_matcher: dict[tuple[str, str], list[tuple[tuple[int, int], bool]]] = {
            k: list(v) for k, v in verified_sync_blk_slots_by_matcher.items()
        }
        for cand in selected_candidates:
            if cand[3] and not cand[2] and _cand_is_blocking(cand):
                planned_blk_slots_by_matcher.setdefault(cand[1], []).append(
                    (cand[0], _cand_is_mixed(cand))
                )

        selected_h_ids = {id(h) for _, _, _, _, h, _ in selected_candidates}
        repaired_restricted_blk_matchers: set[tuple[str, str]] = set()
        for m_key, m_nodes in p1_by_matcher.items():
            blk_nodes = [
                n
                for n in m_nodes
                if id(n[4]) not in selected_h_ids and _cand_is_blocking(n) and not _cand_is_mixed(n)
            ]
            if not blk_nodes:
                continue
            earliest_slot = min(n[0] for n in blk_nodes)
            covering_blk_slots = planned_uncond_blk_slots + planned_blk_slots_by_matcher.get(
                m_key, []
            )
            if covering_blk_slots and any(
                not _slot_moves_behind_user(cs, earliest_slot) for cs, _ in covering_blk_slots
            ):
                continue
            if covering_blk_slots and any(c_mixed for _, c_mixed in covering_blk_slots):
                continue
            chosen = _pick_cand(blk_nodes)
            selected_candidates.append(chosen)
            selected_h_ids.add(id(chosen[4]))
            planned_blk_slots_by_matcher.setdefault(m_key, []).append(
                (chosen[0], _cand_is_mixed(chosen))
            )
            repaired_restricted_blk_matchers.add(m_key)

        # R31-N1 / R33-N1: When repairing a restricted `onFailure: "block"` handler under
        # `m_key` alongside existing verified continuing OR later verified pure blocking
        # handlers under the SAME `m_key`, disable the superseded handler(s) on the active
        # platform in place (preserving any opposite-platform command verbatim and keeping
        # handler indices unchanged) so the restricted matcher executes strictly 1 active
        # runner with `onFailure: "block"`.
        for m_key in repaired_restricted_blk_matchers:
            superseded_verified_nodes: list[tuple[dict[str, _JsonNode], _JsonNode]] = list(
                verified_sync_nonblocking_by_matcher.get(m_key, ())
            )
            repaired_slots_m = [
                cand[0]
                for cand in selected_candidates
                if cand[3] and not cand[2] and cand[1] == m_key and _cand_is_blocking(cand)
            ]
            for v_slot, v_hmap, v_cnode in verified_sync_blk_nodes_by_matcher.get(m_key, ()):
                if any(not _slot_moves_behind_user(rs, v_slot) for rs in repaired_slots_m):
                    superseded_verified_nodes.append((v_hmap, v_cnode))
            for v_hmap, v_cnode in superseded_verified_nodes:
                if id(v_hmap) in selected_h_ids:
                    continue
                v_plain = {
                    k: v.value
                    for k, v in v_hmap.items()
                    if k
                    in (
                        "type",
                        "command",
                        "commandWindows",
                        "command_windows",
                        "async",
                        "onFailure",
                    )
                }
                if is_mixed_ownership_handler(v_plain):
                    continue
                has_active_win_v = any(
                    k in v_hmap and v_hmap[k].value is not None
                    for k in ("commandWindows", "command_windows")
                )
                null_win_v = next(
                    (
                        v_hmap[k]
                        for k in ("commandWindows", "command_windows")
                        if k in v_hmap and v_hmap[k].value is None
                    ),
                    None,
                )
                if is_windows:
                    if has_active_win_v:
                        replacements.append((v_cnode.start, v_cnode.end, '" "'))
                    elif null_win_v is not None:
                        replacements.append((null_win_v.start, null_win_v.end, '" "'))
                    elif handler_other_platform_command(
                        v_plain, is_windows=True, canon_ev=canonical_event
                    ):
                        orig_v_lit = raw_text[v_cnode.start : v_cnode.end]
                        replacements.append(
                            (
                                v_cnode.start,
                                v_cnode.end,
                                f'{orig_v_lit}, "commandWindows": " "',
                            )
                        )
                    else:
                        replacements.append((v_cnode.start, v_cnode.end, '""'))
                else:
                    if has_active_win_v:
                        replacements.append((v_cnode.start, v_cnode.end, '""'))
                    elif handler_other_platform_command(
                        v_plain, is_windows=False, canon_ev=canonical_event
                    ):
                        orig_v_lit = raw_text[v_cnode.start : v_cnode.end]
                        if null_win_v is not None:
                            replacements.append((v_cnode.start, v_cnode.end, '""'))
                            replacements.append((null_win_v.start, null_win_v.end, orig_v_lit))
                        else:
                            replacements.append(
                                (
                                    v_cnode.start,
                                    v_cnode.end,
                                    f'"", "commandWindows": {orig_v_lit}',
                                )
                            )
                    else:
                        replacements.append((v_cnode.start, v_cnode.end, '""'))

        # R24-B3 / R26-B1 / R29-B3 / R30-B3 / R32-B2: Disable remaining surgically-disableable
        # blocking overrides ONLY when covered by a compatible `onFailure: "block"` handler
        # (NEVER a `continue` handler!) that does NOT sit behind a user/mixed hook preceded by
        # this fault.
        if event in CODEX_RUNTIME_HOOK_EVENTS:
            for slot, m_key, is_uncond, is_sync, h_map, c_node in all_fault_candidates:
                if id(h_map) in selected_h_ids:
                    continue
                if is_sync and is_uncond:
                    if not any(
                        not _slot_moves_behind_user(cs, slot) for cs, _ in planned_uncond_blk_slots
                    ):
                        continue
                elif is_sync:
                    covering_blk_slots = (
                        planned_uncond_blk_slots + planned_blk_slots_by_matcher.get(m_key, [])
                    )
                    if not any(
                        not _slot_moves_behind_user(cs, slot) for cs, _ in covering_blk_slots
                    ):
                        continue
                else:
                    continue
                plain_blk = {
                    k: v.value
                    for k, v in h_map.items()
                    if k
                    in (
                        "type",
                        "command",
                        "commandWindows",
                        "command_windows",
                        "async",
                        "onFailure",
                    )
                }
                if can_surgically_disable_blocking_override(
                    plain_blk, is_windows=is_windows, canon_ev=canonical_event
                ):
                    if not is_windows:
                        replacements.append((c_node.start, c_node.end, '""'))
                    else:
                        has_active_win_blk = any(
                            k in h_map and h_map[k].value is not None
                            for k in ("commandWindows", "command_windows")
                        )
                        if has_active_win_blk:
                            replacements.append((c_node.start, c_node.end, '" "'))
                        else:
                            null_win_blk = next(
                                (
                                    h_map[k]
                                    for k in ("commandWindows", "command_windows")
                                    if k in h_map and h_map[k].value is None
                                ),
                                None,
                            )
                            if null_win_blk is not None:
                                replacements.append((null_win_blk.start, null_win_blk.end, '" "'))
                            else:
                                orig_blk_lit = raw_text[c_node.start : c_node.end]
                                replacements.append(
                                    (
                                        c_node.start,
                                        c_node.end,
                                        f'{orig_blk_lit}, "commandWindows": " "',
                                    )
                                )
                    repaired_handlers += 1

        if not selected_candidates:
            continue
        new_cmd = codex_hook_command(canonical_event, windows=is_windows)
        new_literal = json.dumps(new_cmd, ensure_ascii=False)
        for (
            cand_slot,
            cand_mkey,
            cand_is_uncond,
            cand_is_sync,
            h_map,
            best_node,
        ) in selected_candidates:
            c_str = str(best_node.value)
            has_active_win_override = any(
                k in h_map and h_map[k].value is not None
                for k in ("commandWindows", "command_windows")
            )
            is_sole_command_field = (
                best_node is h_map.get("command") and not has_active_win_override
            )
            null_win_node = next(
                (
                    h_map[k]
                    for k in ("commandWindows", "command_windows")
                    if k in h_map and h_map[k].value is None
                ),
                None,
            )
            orig_literal = raw_text[best_node.start : best_node.end]

            # R17-B2 / R18-B2: Share companion merge's exact opposite-platform eligibility
            # helper (`handler_other_platform_command`) so surgical repair preserves quoted
            # POSIX paths (`'/opt/Token Pak/venv/bin/python' ...`), standalone `python3`,
            # standalone `py -3`, PowerShell `& '...'` / `&'...'`, `C:\...`, and `bash /opt/...`
            # identically to companion merge.
            plain_h = {
                k: v.value
                for k, v in h_map.items()
                if k
                in (
                    "type",
                    "command",
                    "commandWindows",
                    "command_windows",
                    "async",
                    "onFailure",
                )
            }
            cand_is_blocking = is_blocking_failure_handler(plain_h)
            implicit_other_cmd = (
                handler_other_platform_command(
                    plain_h, is_windows=is_windows, canon_ev=canonical_event
                )
                if is_sole_command_field
                else ""
            )
            preserve_implicit_win = (
                not is_windows and bool(implicit_other_cmd) and implicit_other_cmd != new_cmd
            )
            preserve_implicit_posix = (
                is_windows and bool(implicit_other_cmd) and implicit_other_cmd != new_cmd
            )

            def _sibling_covers(
                other_mkey: tuple[str, str],
                other_uncond: bool,
                other_is_sync: bool,
                other_is_blocking: bool,
                *,
                require_failure_policy: bool = True,
                _cmkey: tuple[str, str] = cand_mkey,
                _cuncond: bool = cand_is_uncond,
                _csync: bool = cand_is_sync,
                _cblk: bool = cand_is_blocking,
            ) -> bool:
                return sibling_semantically_covers(
                    cand_mkey=_cmkey,
                    cand_is_uncond=_cuncond,
                    cand_is_sync=_csync,
                    cand_is_blocking=_cblk,
                    other_mkey=other_mkey,
                    other_is_uncond=other_uncond,
                    other_is_sync=other_is_sync,
                    other_is_blocking=other_is_blocking,
                    require_failure_policy=require_failure_policy,
                )

            # R25-B1 / R26-B1 / R26-N1 / R27-B2: Preserve a distinct, potentially working
            # opposite-platform command on the repaired slot FIRST (`preserve_implicit_win` /
            # `preserve_implicit_posix`): cross-platform repair cannot verify whether a
            # sibling's different interpreter exists on the opposite OS, so suppress
            # preservation only when a semantically covering sibling with equal-or-stronger
            # `onFailure` policy runs the exact same opposite-platform command (matching
            # omitted matcher vs `matcher: "*"` and unconditional coverage of restricted
            # sync candidates, while never downgrading `onFailure: "block"` to `"continue"`).
            if preserve_implicit_win:
                sibling_has_win = False
                for (
                    other_slot,
                    other_mkey,
                    other_uncond,
                    other_is_sync,
                    other_is_blocking,
                    other_h,
                ) in event_handlers:
                    if (
                        other_h is h_map
                        or (
                            cand_is_sync
                            and cand_is_blocking
                            and _slot_moves_behind_user(other_slot, cand_slot)
                        )
                        or not _sibling_covers(
                            other_mkey,
                            other_uncond,
                            other_is_sync,
                            other_is_blocking,
                            require_failure_policy=True,
                        )
                    ):
                        continue
                    other_plain = {
                        k: v.value
                        for k, v in other_h.items()
                        if k in ("command", "commandWindows", "command_windows")
                    }
                    _, other_eff_win = select_codex_effective_command(other_plain, is_windows=True)
                    if other_eff_win and other_eff_win.strip() == c_str.strip():
                        sibling_has_win = True
                        break
                win_val_lit = '" "' if sibling_has_win else orig_literal
                if null_win_node is not None:
                    replacements.append((best_node.start, best_node.end, new_literal))
                    replacements.append((null_win_node.start, null_win_node.end, win_val_lit))
                else:
                    replacements.append(
                        (
                            best_node.start,
                            best_node.end,
                            f'{new_literal}, "commandWindows": {win_val_lit}',
                        )
                    )
            elif preserve_implicit_posix:
                sibling_has_posix = any(
                    other_h is not h_map
                    and not (
                        cand_is_sync
                        and cand_is_blocking
                        and _slot_moves_behind_user(other_slot, cand_slot)
                    )
                    and _sibling_covers(
                        other_mkey,
                        other_uncond,
                        other_is_sync,
                        other_is_blocking,
                        require_failure_policy=True,
                    )
                    and isinstance(other_h.get("command"), _JsonNode)
                    and isinstance(other_h["command"].value, str)
                    and other_h["command"].value.strip() == c_str.strip()
                    for (
                        other_slot,
                        other_mkey,
                        other_uncond,
                        other_is_sync,
                        other_is_blocking,
                        other_h,
                    ) in event_handlers
                )
                posix_val_lit = '""' if sibling_has_posix else orig_literal
                if null_win_node is not None:
                    if sibling_has_posix:
                        replacements.append((best_node.start, best_node.end, posix_val_lit))
                    replacements.append((null_win_node.start, null_win_node.end, new_literal))
                else:
                    replacements.append(
                        (
                            best_node.start,
                            best_node.end,
                            f'{posix_val_lit}, "commandWindows": {new_literal}',
                        )
                    )
            else:
                # R22-B1 / R23-B1 / R23-B3 / R24-B3: Slot 0 had no distinct potentially
                # working opposite-platform command. When another sibling ALREADY provides
                # positively owned, matching-event, non-fatal TokenPak coverage for the
                # opposite platform (same sync mode + semantically covering matcher),
                # explicitly opt the replacement out on that opposite platform so the
                # replacement's interpreter path does not create blocking diagnostics there.
                # Unrelated user hooks and fatal options (e.g. `-X utf8=2`, `-X tracemalloc=65536`)
                # NEVER qualify.
                has_valid_tpk_win_sibling = False
                has_valid_tpk_posix_sibling = False
                if not is_windows and is_sole_command_field:
                    for (
                        _other_slot,
                        other_mkey,
                        other_uncond,
                        other_is_sync,
                        other_is_blocking,
                        other_h,
                    ) in event_handlers:
                        if other_h is h_map or not _sibling_covers(
                            other_mkey,
                            other_uncond,
                            other_is_sync,
                            other_is_blocking,
                            require_failure_policy=False,
                        ):
                            continue
                        other_plain = {
                            k: v.value
                            for k, v in other_h.items()
                            if k
                            in ("type", "command", "commandWindows", "command_windows", "async")
                        }
                        other_win = handler_other_platform_command(
                            other_plain, is_windows=False, canon_ev=canonical_event
                        )
                        if (
                            other_win
                            and is_tokenpak_hook_command(other_win, windows=True)
                            and extract_tokenpak_hook_event(other_win, windows=True)
                            == canonical_event
                            and has_valid_windows_powershell_syntax(other_win)
                            and not looks_posix_only_command(other_win)
                            and not is_tokenpak_bash_hook_command(other_win, windows=True)
                            and not has_fatal_python_hook_syntax_or_options(other_win, windows=True)
                        ):
                            has_valid_tpk_win_sibling = True
                            break
                elif is_windows and is_sole_command_field:
                    for (
                        _other_slot,
                        other_mkey,
                        other_uncond,
                        other_is_sync,
                        other_is_blocking,
                        other_h,
                    ) in event_handlers:
                        if other_h is h_map or not _sibling_covers(
                            other_mkey,
                            other_uncond,
                            other_is_sync,
                            other_is_blocking,
                            require_failure_policy=False,
                        ):
                            continue
                        other_plain = {
                            k: v.value
                            for k, v in other_h.items()
                            if k
                            in ("type", "command", "commandWindows", "command_windows", "async")
                        }
                        other_posix = handler_other_platform_command(
                            other_plain, is_windows=True, canon_ev=canonical_event
                        )
                        if (
                            other_posix
                            and is_tokenpak_hook_command(other_posix, windows=False)
                            and extract_tokenpak_hook_event(other_posix, windows=False)
                            == canonical_event
                            and not looks_windows_only_command(other_posix)
                            and not other_posix.lstrip().startswith("&")
                            and not has_fatal_python_hook_syntax_or_options(
                                other_posix, windows=False
                            )
                        ):
                            has_valid_tpk_posix_sibling = True
                            break

                if has_valid_tpk_win_sibling:
                    if null_win_node is not None:
                        replacements.append((best_node.start, best_node.end, new_literal))
                        replacements.append((null_win_node.start, null_win_node.end, '" "'))
                    else:
                        replacements.append(
                            (
                                best_node.start,
                                best_node.end,
                                f'{new_literal}, "commandWindows": " "',
                            )
                        )
                elif has_valid_tpk_posix_sibling:
                    if null_win_node is not None:
                        replacements.append((best_node.start, best_node.end, '""'))
                        replacements.append((null_win_node.start, null_win_node.end, new_literal))
                    else:
                        replacements.append(
                            (
                                best_node.start,
                                best_node.end,
                                f'"", "commandWindows": {new_literal}',
                            )
                        )
                else:
                    replacements.append((best_node.start, best_node.end, new_literal))
            repaired_handlers += 1

    if not replacements:
        return raw_bytes, None, 0, None

    repaired_text = raw_text
    for start, end, new_literal in sorted(replacements, key=lambda r: r[0], reverse=True):
        repaired_text = repaired_text[:start] + new_literal + repaired_text[end:]

    # Sanity-check the patched document parses cleanly before returning.
    try:
        _StrictJsonSpanParser(repaired_text).parse()
    except (ValueError, RecursionError) as exc:  # pragma: no cover - defensive
        return raw_bytes, None, 0, f"{hooks_path}: post-repair validation failed ({exc})"

    repaired_bytes = bom_bytes + repaired_text.encode("utf-8")
    return raw_bytes, repaired_bytes, repaired_handlers, None


def build_repaired_hooks_json(
    hooks_path: Path,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[str | None, int, str | None]:
    """Compute surgically repaired ``hooks.json`` text without writing to disk.

    Replaces ONLY exact JSON string-literal spans for positively owned broken
    TokenPak hooks while preserving all surrounding bytes, formatting, BOM,
    line endings, non-ASCII characters, and external or ambiguous user hooks.

    Returns ``(repaired_text_or_none, repaired_count, error_or_none)``.
    """
    _, repaired_bytes, count, err = _build_repaired_hooks_bytes(
        hooks_path, windows=windows, env=env, cwd=cwd
    )
    if err is not None or count == 0 or repaired_bytes is None:
        return None, 0, err
    return repaired_bytes.decode("utf-8"), count, None


def hooks_file_has_utf8_bom(hooks_path: Path) -> bool:
    """Return True if *hooks_path* exists and starts with a UTF-8 BOM (which Codex rejects)."""
    try:
        with hooks_path.open("rb") as fh:
            return fh.read(3) == b"\xef\xbb\xbf"
    except OSError:
        return False


def _is_posix_system_root_symlink(path: Path) -> bool:
    """Return True for root-owned OS-level top-level symlinks (macOS /var, Fedora /home)."""
    if os.name == "nt" or len(path.parts) > 2:
        return False
    try:
        st = os.lstat(path)
        return getattr(st, "st_uid", -1) == 0
    except OSError:
        return False


def _assert_no_symlink_for_repair(path: Path) -> None:
    """Refuse symlinks/junctions at *path* or user-owned ancestors without failing on OS root links.

    Skips root-owned POSIX top-level OS links (such as macOS ``/var`` -> ``/private/var``
    or Fedora Atomic ``/home`` -> ``/var/home``) so dotfile-managed ``hooks.json`` or
    ``CODEX_HOME`` symlinks and Windows junctions are still refused cleanly.
    """
    expanded = path.expanduser()
    base = expanded if expanded.is_absolute() else (Path.cwd() / expanded)
    norm = _canonical_non_symlink_path(expanded)
    checked: set[Path] = set()
    for candidate_root in (base, norm):
        cur = Path(candidate_root.anchor) if candidate_root.anchor else Path(".")
        parts = candidate_root.parts[1:] if candidate_root.anchor else candidate_root.parts
        for part in parts:
            if part in ("", "."):
                continue
            cur = cur / part
            if cur in checked:
                continue
            checked.add(cur)
            if _is_posix_system_root_symlink(cur):
                continue
            if _is_symlink_or_junction(cur):
                raise SymlinkRefusedError(
                    f"Refusing automatic repair on symlink or junction in Codex config path "
                    f"{path} ({cur}). Edit the target file manually or run `tokenpak doctor` "
                    "to inspect broken hooks."
                )


def repair_stale_codex_hooks(
    codex_home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    windows: bool | None = None,
) -> tuple[int, Path, str | None]:
    """Explicitly repair broken TokenPak-owned hooks in ``CODEX_HOME/hooks.json`` on any OS.

    Intended strictly for explicit user repair commands (``tokenpak doctor --fix``)
    and never called on normal launches.

    Safety and concurrency boundaries:
    - Refuses symlinks and Windows junctions (returning actionable manual recovery
      instructions without modifying targets).
    - Acquires TokenPak's cooperative interprocess lock (``locked()``) to serialize
      concurrent TokenPak processes.
    - Performs surgical byte-preserving JSON span replacement (preserving unrelated
      bytes, formatting, BOM, newlines, non-ASCII, and external/ambiguous user hooks).
    - Always writes an exclusive owner-only (``0o600``) timestamped backup
      (``create_owner_backup``) of the pre-repair snapshot before replacement.
    - Verifies an exact byte snapshot immediately before replacement via
      ``before_replace`` so earlier external editor saves abort cleanly instead of
      being clobbered.
    - **Honest OS limitation:** Standard ``os.replace()`` is atomic for readers but
      is not a compare-and-swap against independent uncooperative editors without
      mandatory OS locks, so a tiny window remains between ``before_replace`` and
      ``os.replace()``. Repair is therefore best-effort against uncooperative
      external writers; the pre-write backup preserves the pre-repair snapshot,
      though it cannot capture an independent edit written after the backup.
    - Never writes ``hooks.state``.

    Returns ``(repaired_count, hooks_path, error_or_none)``.
    """
    target_home = codex_home if codex_home is not None else _codex_home(env)
    hooks_path = target_home / "hooks.json"
    if not hooks_path.exists() and not _is_symlink_or_junction(hooks_path):
        return 0, hooks_path, None
    try:
        _assert_no_symlink_for_repair(hooks_path)
    except (HarnessError, OSError) as exc:
        return 0, hooks_path, str(exc)

    _, preview_bytes, preview_count, preview_err = _build_repaired_hooks_bytes(
        hooks_path, windows=windows, env=env, cwd=cwd
    )
    if preview_err is not None or preview_count == 0 or preview_bytes is None:
        return 0, hooks_path, preview_err
    try:
        lock_dir = external_state_dir_for(hooks_path)
        with locked(
            hooks_path,
            state_dir=lock_dir,
            symlink_policy=SymlinkPolicy.REFUSE,
        ):
            _assert_no_symlink_for_repair(hooks_path)
            original_bytes, repaired_bytes, count, err = _build_repaired_hooks_bytes(
                hooks_path, windows=windows, env=env, cwd=cwd
            )
            if err is not None or count == 0 or repaired_bytes is None or original_bytes is None:
                return 0, hooks_path, err

            def _assert_hooks_unchanged(_target: Path | None = None) -> None:
                _assert_no_symlink_for_repair(hooks_path)
                if not hooks_path.is_file() or hooks_path.read_bytes() != original_bytes:
                    raise HarnessError(
                        f"{hooks_path} was modified concurrently during hook repair; "
                        "aborted without overwriting external edits"
                    )

            _assert_hooks_unchanged()
            create_owner_backup(
                hooks_path,
                symlink_policy=SymlinkPolicy.REFUSE,
            )
            atomic_write_bytes(
                hooks_path,
                repaired_bytes,
                symlink_policy=SymlinkPolicy.REFUSE,
                before_replace=_assert_hooks_unchanged,
            )
    except (HarnessError, OSError, ValueError, RuntimeError) as exc:
        return 0, hooks_path, f"could not repair {hooks_path}: {exc}"
    return count, hooks_path, None


# Backwards-compatible alias retained for callers importing the legacy Windows name.
repair_stale_windows_hooks = repair_stale_codex_hooks


def _read_codex_permission_changes(codex_home: Path) -> tuple[str, ...]:
    """Read-only inspection of explicit permission-tier keys in ``config.toml``."""
    config_toml = codex_home / "config.toml"
    if not config_toml.is_file():
        return ()
    try:
        parsed = tomllib.loads(config_toml.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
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
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Inspect *codex_home* read-only for <=1.37 global entries and broken/ambiguous hooks.

    Returns ``(leftovers, warnings, stale_windows_hooks)``. Preserves non-TokenPak
    external and ambiguous hooks untouched.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    leftovers: list[str] = []
    warnings: list[str] = []
    stale_windows_hooks: list[tuple[str, str]] = []
    broken_other_hooks: list[tuple[str, str, str]] = []
    blocking_manual_hooks: list[tuple[str, str, str]] = []
    ambiguous_hooks: list[tuple[str, str]] = []
    mixed_ownership_hooks: list[tuple[str, str, str]] = []
    posix_bash_wrappers: list[tuple[str, str]] = []

    config_toml = codex_home / "config.toml"
    if config_toml.is_file():
        try:
            text = config_toml.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        try:
            parsed_cfg = tomllib.loads(text.removeprefix("\ufeff"))
        except (ValueError, RecursionError):
            parsed_cfg = None
        # A name in a text of the user is no setting. If nobody can read the file, it can be one.
        names: str | set[str] = text
        if parsed_cfg is not None:
            tables = (parsed_cfg, parsed_cfg.get("mcp_servers"), parsed_cfg.get("features"))
            names = {name for table in tables if isinstance(table, dict) for name in table}
        if _MCP_SERVER_NAME in names:
            leftovers.append(f"{config_toml}: legacy global [mcp_servers.{_MCP_SERVER_NAME}]")
        if ("codex_hooks" in names or "suppress_unstable_features_warning" in names) and (
            "tokenpak" in hide_toml_values(text).lower()
        ):
            leftovers.append(f"{config_toml}: legacy global TokenPak hooks feature flag")
        if isinstance(parsed_cfg, dict) and isinstance(parsed_cfg.get("hooks"), dict):
            toml_err = _validate_codex_hooks_document_schema(
                {"hooks": parsed_cfg["hooks"]}, config_toml, is_toml=True
            )
            if toml_err is not None:
                warnings.append(toml_err)

    _, profile_warnings = _inspect_codex_profile_config(codex_home)
    warnings.extend(profile_warnings)

    hooks_json = codex_home / "hooks.json"
    if hooks_json.is_file():
        strict_doc, strict_err = _read_hooks_json_strict_for_codex(hooks_json)
        if strict_err:
            warnings.append(strict_err)
        data, err = (strict_doc, None) if strict_doc is not None else read_json_tolerant(hooks_json)
        if err and not strict_err:
            warnings.append(err)
        elif data is not None:
            hooks_map = data.get("hooks")
            has_tokenpak_hooks = False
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
                            if "type" in handler and handler.get("type") != "command":
                                continue
                            # Detect mixed-platform ownership (TokenPak + user across
                            # command / commandWindows) so doctor and doctor --fix report
                            # manual cleanup cleanly.
                            raw_posix = handler.get("command")
                            p_cmd = (
                                raw_posix
                                if isinstance(raw_posix, str) and raw_posix.strip()
                                else ""
                            )
                            p_owned = bool(p_cmd) and (
                                _is_tokenpak_hook_command(p_cmd, windows=False)
                                or _is_tokenpak_hook_command(p_cmd, windows=True)
                            )
                            p_user = bool(p_cmd) and not p_owned
                            w_owned = False
                            w_user = False
                            w_cmd = ""
                            for wk in ("commandWindows", "command_windows"):
                                raw_w = handler.get(wk)
                                if isinstance(raw_w, str) and raw_w.strip():
                                    w_cmd = raw_w
                                    if _is_tokenpak_hook_command(raw_w, windows=True):
                                        w_owned = True
                                    else:
                                        w_user = True
                            if (p_owned or w_owned) and (p_user or w_user):
                                mixed_ownership_hooks.append((event, p_cmd, w_cmd))
                            _, cmd = _handler_command_field(handler, is_windows=is_windows)
                            if not cmd:
                                continue
                            if _is_tokenpak_hook_command(cmd, windows=is_windows):
                                has_tokenpak_hooks = True
                                canonical_event = _canonical_hook_event(event)
                                if (
                                    canonical_event is not None
                                    and not is_windows
                                    and is_tokenpak_bash_hook_command(cmd, windows=False)
                                    # A launch names this interpreter, and runs the hook once.
                                    and assess_hook_startability(
                                        cmd,
                                        windows=False,
                                        env={
                                            **(os.environ if env is None else env),
                                            "TOKENPAK_COMPANION_PYTHON": sys.executable,
                                        },
                                        cwd=cwd,
                                        require_current_python=True,
                                        expected_event=canonical_event,
                                    )[0]
                                    != "verified"
                                ):
                                    posix_bash_wrappers.append((event, cmd))
                            elif is_ambiguous_tokenpak_hook_command(
                                cmd, windows=is_windows
                            ) or _is_ambiguous_windows_bash_hook(cmd, is_windows=is_windows):
                                ambiguous_hooks.append((event, cmd))
                    ev_rep, ev_blk = classify_event_tokenpak_faults(
                        event,
                        groups,
                        is_windows=is_windows,
                        env=env,
                        cwd=cwd,
                        require_canonical_event=True,
                    )
                    for ev_name, rep_cmd, rep_reason in ev_rep:
                        if _is_stale_windows_bash_hook(rep_cmd, is_windows=is_windows):
                            stale_windows_hooks.append((ev_name, rep_cmd))
                        else:
                            broken_other_hooks.append((ev_name, rep_cmd, rep_reason))
                    blocking_manual_hooks.extend(ev_blk)
            if has_tokenpak_hooks:
                leftovers.append(f"{hooks_json}: legacy global TokenPak hooks entries")
            if stale_windows_hooks:
                leftovers.append(
                    f"{hooks_json}: {len(stale_windows_hooks)} stale Windows bash TokenPak "
                    "hook(s) (run `tokenpak doctor --fix`)"
                )
            if broken_other_hooks:
                leftovers.append(
                    f"{hooks_json}: {len(broken_other_hooks)} broken global TokenPak hook(s) "
                    "(run `tokenpak doctor --fix`)"
                )
            if blocking_manual_hooks:
                warnings.append(
                    f"{hooks_json}: {len(blocking_manual_hooks)} blocking synchronous TokenPak "
                    "hook(s) (onFailure='block') cannot start and require manual cleanup "
                    "(automatic repair cannot safely modify unmanaged event handlers or "
                    "retained slots without shifting neighboring user hook indices)"
                )
            if mixed_ownership_hooks:
                warnings.append(
                    f"{hooks_json}: {len(mixed_ownership_hooks)} mixed-ownership hook(s) "
                    "(`command` and `commandWindows` mix user and TokenPak commands) preserved "
                    "untouched for manual cleanup so hooks.json stays valid for Codex"
                )
            if posix_bash_wrappers:
                warnings.append(
                    f"{hooks_json}: {len(posix_bash_wrappers)} legacy POSIX bash TokenPak "
                    "wrapper hook(s) cannot be verified against the active Python environment "
                    "and will run alongside per-launch hooks; run `tokenpak codex uninstall` "
                    "or remove legacy global hooks to avoid duplicate execution"
                )
            if ambiguous_hooks:
                warnings.append(
                    f"{hooks_json}: {len(ambiguous_hooks)} ambiguous hook(s) mentioning "
                    "TokenPak preserved untouched for manual review"
                )

    agents_md = codex_home / "AGENTS.md"
    if agents_md.is_file():
        try:
            agents_text = agents_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            agents_text = ""
        # Match only the level-1 legacy heading; never match the managed `## TokenPak Companion`.
        has_legacy_heading = any(
            line.rstrip() == "# TokenPak Companion" for line in agents_text.splitlines()
        )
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


def _required_hook_expectations(
    codex_home: Path,
    *,
    is_windows: bool,
    ignore_user_config: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, tuple[tuple[str, ...], str, str]]:
    """Return ``{event_pascal: (candidate_keys, expected_hash, expected_command)}`` for all 5 hooks."""
    existing = (
        {}
        if ignore_user_config
        else _existing_valid_global_tokenpak_hooks(
            codex_home, is_windows=is_windows, env=env, cwd=cwd
        )
    )
    session_src = (
        r"C:\<session-flags>\config.toml" if is_windows else "/<session-flags>/config.toml"
    )
    required: dict[str, tuple[tuple[str, ...], str, str]] = {}
    for event in _HOOK_EVENTS:
        if event in existing:
            required[event] = existing[event]
            continue
        event_snake, timeout_sec, status_msg = _HOOK_SPECS[event]
        cmd = codex_hook_command(event, windows=is_windows)
        decl_hash = _codex_hook_declaration_hash(
            event,
            cmd,
            timeout_sec=timeout_sec,
            status_message=status_msg,
        )
        required[event] = ((f"{session_src}:{event_snake}:0:0",), decl_hash, cmd)
    return required


def _toml_hook_state_trust(
    parsed_config: Mapping[str, Any],
    required: Mapping[str, tuple[tuple[str, ...], str, str]],
) -> HookTrustState:
    """Evaluate Codex 0.179.0's native ``[hooks.state]`` TOML table against exact hashes."""
    hooks_tbl = parsed_config.get("hooks")
    if not isinstance(hooks_tbl, Mapping):
        return HookTrustState.UNAPPROVED
    state_tbl = hooks_tbl.get("state")
    if _validate_hook_state_table(state_tbl, Path("config.toml")) is not None:
        return HookTrustState.UNAPPROVED
    assert isinstance(state_tbl, Mapping)

    for candidate_keys, expected_hash, _expected_cmd in required.values():
        matched_state: Mapping[str, Any] | None = None
        for key in candidate_keys:
            raw_state = state_tbl.get(key)
            if isinstance(raw_state, Mapping):
                matched_state = raw_state
                break
        if matched_state is None:
            return HookTrustState.UNAPPROVED
        raw_enabled = matched_state.get("enabled", True)
        if not isinstance(raw_enabled, bool) or raw_enabled is False:
            return HookTrustState.UNAPPROVED
        if "trusted_content_hash" in matched_state and not isinstance(
            matched_state["trusted_content_hash"], str
        ):
            return HookTrustState.UNAPPROVED
        trusted_hash = matched_state.get("trusted_hash")
        if not isinstance(trusted_hash, str) or trusted_hash != expected_hash:
            return HookTrustState.UNAPPROVED
    return HookTrustState.APPROVED


def _json_entry_strict_decision(node: Mapping[str, Any]) -> str | None:
    """Return ``'trusted'`` ONLY when status/flags unambiguously indicate approval."""
    if node.get("enabled") is False:
        return "untrusted"
    if node.get("trusted") is False or node.get("approved") is False:
        return "untrusted"
    status_fields = ("trustStatus", "trust_status", "status", "decision")
    saw_status = False
    for field in status_fields:
        raw = node.get(field)
        if raw is None:
            continue
        saw_status = True
        if not isinstance(raw, str) or raw.strip().lower() not in _TRUSTED_WORDS:
            return "untrusted"
    if saw_status:
        return "trusted"
    if node.get("trusted") is True or node.get("approved") is True:
        return "trusted"
    return None


def _json_entry_commands(node: Mapping[str, Any]) -> list[str]:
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


def _json_entry_hashes(node: Mapping[str, Any]) -> list[str]:
    hashes: list[str] = []
    for field in ("trusted_hash", "trustedHash", "approvedHash", "currentHash", "hash"):
        val = node.get(field)
        if isinstance(val, str) and val.strip():
            hashes.append(val.strip())
    return hashes


def _json_session_hook_trust(
    parsed: Any,
    required: Mapping[str, tuple[tuple[str, ...], str, str]],
) -> HookTrustState:
    """Strictly evaluate an optional legacy JSON ``hooks.state`` file.

    Requires exact command match and/or exact verified declaration hash for every
    single one of the 5 lifecycle hooks; unknown statuses, stale commands, and
    unverifiable hashes always fail closed as ``UNAPPROVED``.
    """
    key_to_event: dict[str, str] = {}
    for ev, (keys, _, _) in required.items():
        for k in keys:
            key_to_event[k] = ev

    approved_events: set[str] = set()
    saw_untrusted = False

    def _event_for_entry(entry: Mapping[str, Any], entry_key: str) -> str | None:
        if entry_key in key_to_event:
            return key_to_event[entry_key]
        for field in ("key", "id"):
            val = entry.get(field)
            if isinstance(val, str) and val in key_to_event:
                return key_to_event[val]
        for field in ("eventName", "event"):
            val = entry.get(field)
            if isinstance(val, str):
                canonical = _canonical_hook_event(val)
                if canonical is not None:
                    return canonical
        return None

    def _evaluate_entry(entry: Mapping[str, Any], entry_key: str) -> None:
        nonlocal saw_untrusted
        ev = _event_for_entry(entry, entry_key)
        if ev is None or ev not in required:
            return
        candidate_keys, expected_hash, expected_cmd = required[ev]
        key_val = entry.get("key") if isinstance(entry.get("key"), str) else entry_key
        is_known_key = key_val in candidate_keys or entry_key in candidate_keys
        is_session_source = entry.get("source") == "sessionFlags" or "<session-flags>" in key_val
        if not (is_known_key or is_session_source):
            return

        cmds = _json_entry_commands(entry)
        hashes = _json_entry_hashes(entry)
        decision = _json_entry_strict_decision(entry)

        cmd_matches = bool(cmds) and all(c == expected_cmd for c in cmds)
        hash_matches = bool(hashes) and all(h == expected_hash for h in hashes)

        # Must have verifiable binding: exact command match and/or exact verified hash.
        if cmds and not cmd_matches:
            return
        if hashes and not hash_matches:
            return
        if not cmds and not hashes:
            return
        if not cmds and not is_known_key:
            return

        if decision == "untrusted":
            saw_untrusted = True
        elif decision == "trusted":
            approved_events.add(ev)

    def _visit(node: Any, parent_key: str = "") -> None:
        if isinstance(node, Mapping):
            _evaluate_entry(node, parent_key)
            for k, v in node.items():
                if isinstance(v, (Mapping, list)):
                    _visit(v, k if isinstance(k, str) else "")
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (Mapping, list)):
                    _visit(item, parent_key)

    _visit(parsed)
    if saw_untrusted:
        return HookTrustState.UNAPPROVED
    if set(_HOOK_EVENTS).issubset(approved_events):
        return HookTrustState.APPROVED
    return HookTrustState.UNAPPROVED


def _read_session_hook_trust(
    codex_home: Path,
    *,
    windows: bool | None = None,
    ignore_user_config: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> HookTrustState:
    """Read-only inspection of Codex hook trust (NEVER writes ``config.toml`` or ``hooks.state``).

    Reads Codex's native ``[hooks.state]`` table in ``CODEX_HOME/config.toml``
    and verifies ``trusted_hash`` against the exact declaration hash of each active
    TokenPak hook. Falls back to strict verification of a JSON ``hooks.state`` only
    if present.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    required = _required_hook_expectations(
        codex_home,
        is_windows=is_windows,
        ignore_user_config=ignore_user_config,
        env=env,
        cwd=cwd,
    )

    config_toml = codex_home / "config.toml"
    if not ignore_user_config and config_toml.is_file():
        try:
            raw_toml = config_toml.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return HookTrustState.UNAPPROVED
        except OSError:
            return HookTrustState.UNKNOWN
        try:
            parsed_toml = tomllib.loads(raw_toml)
        except (ValueError, RecursionError):
            return HookTrustState.UNAPPROVED
        if isinstance(parsed_toml, Mapping):
            hooks_tbl = parsed_toml.get("hooks")
            # Whenever native `[hooks.state]` (or a malformed `[hooks]` table) exists in
            # `config.toml`, native trust evaluation is authoritative — NEVER fall through
            # to legacy JSON `hooks.state` approvals!
            if "hooks" in parsed_toml and (
                not isinstance(hooks_tbl, Mapping) or "state" in hooks_tbl
            ):
                return _toml_hook_state_trust(parsed_toml, required)
            if _toml_hook_state_trust(parsed_toml, required) == HookTrustState.APPROVED:
                return HookTrustState.APPROVED

    hooks_state = codex_home / "hooks.state"
    if not ignore_user_config and hooks_state.is_file():
        try:
            raw = hooks_state.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return HookTrustState.UNAPPROVED
        except OSError:
            return HookTrustState.UNKNOWN
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError):
            return HookTrustState.UNAPPROVED
        if isinstance(parsed, (dict, list)):
            return _json_session_hook_trust(parsed, required)

    return HookTrustState.UNAPPROVED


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
        if request_env is not None:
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
            env=env,
        )
        trust = _read_session_hook_trust(codex_dir, windows=self._windows, env=env)
        perm_changes = _read_codex_permission_changes(codex_dir)

        if default_on:
            mode = IntegrationMode.DEFAULT_ON
            routing = (
                "managed AGENTS.md guidance in CODEX_HOME (--default on); "
                "proxy routing remains per launch via `tokenpak codex`"
            )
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
        try:
            validate_launch_id(request.launch_id)
        except ValueError as exc:
            raise LaunchPlanViolationError(str(exc)) from exc
        env = self._effective_env(request.user_env)
        codex_dir = _codex_home(env)
        tpk_home = request.tokenpak_home or self._tokenpak_home
        run_dir = launch_run_dir(self.name, request.launch_id, tokenpak_home=tpk_home)
        is_windows = self._is_windows()

        refusals: list[str] = []
        user_args = tuple(request.user_argv)
        for flag in _find_remote_flags(user_args):
            refusals.append(
                f"Codex remote attachment flag ({flag}) is refused for local TokenPak launches."
            )

        ignore_user_config = _has_flag_before_separator(user_args, "--ignore-user-config")
        companion_enabled = _env_enabled(env, "TOKENPAK_COMPANION_ENABLED", default=True)
        hooks_enabled = (
            companion_enabled
            and _env_enabled(env, "TOKENPAK_COMPANION_HOOKS", default=True)
            and not ignore_user_config
        )
        mcp_enabled = (
            companion_enabled
            and _env_enabled(env, "TOKENPAK_COMPANION_MCP", default=True)
            and not ignore_user_config
        )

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
        user_has_route = _has_model_route_override(user_args)
        proxy_routed = proxy_url_safe and not user_has_route
        effective_cwd = _extract_codex_cwd(user_args, base_cwd=request.cwd)

        trust = _read_session_hook_trust(
            codex_dir,
            windows=is_windows,
            ignore_user_config=ignore_user_config,
            env=env,
            cwd=effective_cwd,
        )
        hooks_trusted = trust == HookTrustState.APPROVED

        env_guard_required, env_guard_err = require_guard_env_state(env)
        effective_require_guard = bool(request.require_guard) or env_guard_required
        if env_guard_err is not None:
            refusals.append(env_guard_err)

        if effective_require_guard:
            if not hooks_enabled:
                refusals.append(
                    "Spend guard is required, but Codex companion hooks are disabled "
                    "(check TOKENPAK_COMPANION_HOOKS, TOKENPAK_COMPANION_ENABLED, and "
                    "--ignore-user-config)."
                )
            refusals.extend(
                _guard_bypass_argv_reasons(
                    user_args,
                    codex_home=codex_dir,
                    ignore_user_config=ignore_user_config,
                )
            )
            if not proxy_routed:
                refusals.append(
                    "Spend guard is required, but no healthy TokenPak proxy route is active "
                    "for this launch."
                )
            if request.headless and not hooks_trusted:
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

        if proxy_routed:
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
        if mcp_enabled:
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

        # Per-launch lifecycle hooks: reconcile positively verified global TokenPak hooks per
        # event so upgraded shared-mode installs never run the same TokenPak hook twice, while
        # broken or indeterminate global hooks always fall back to per-launch declarations.
        existing_global_hooks = (
            {}
            if ignore_user_config
            else _existing_valid_global_tokenpak_hooks(
                codex_dir,
                is_windows=is_windows,
                env=env,
                cwd=effective_cwd,
            )
        )
        rules_via_hook = False
        if hooks_enabled:
            if "features.codex_hooks" not in user_keys:
                argv.extend(["-c", "features.codex_hooks=true"])
            if "features.hooks" not in user_keys:
                argv.extend(["-c", "features.hooks=true"])
            for event in _HOOK_EVENTS:
                if f"hooks.{event}" in user_keys or event in existing_global_hooks:
                    continue
                argv.extend(
                    [
                        "-c",
                        f"hooks.{event}={_codex_hook_override_value(event, windows=is_windows)}",
                    ]
                )
            rules_via_hook = ignore_user_config or not _agents_md_has_tokenpak_section(codex_dir)

        env_additions: dict[str, str] = {
            _SESSION_DIR_ENV: str(run_dir),
            "TOKENPAK_SESSION_DIR": str(run_dir),
            "TOKENPAK_CODEX_LAUNCH_MODE": "per_launch",
        }
        env_removals: tuple[str, ...] = ()
        if rules_via_hook:
            env_additions["TOKENPAK_CODEX_RULES_VIA_HOOK"] = "1"
        else:
            env_removals = ("TOKENPAK_CODEX_RULES_VIA_HOOK",)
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
            env_removals=env_removals,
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
                content=CODEX_GUIDANCE,
                touches_permission_tier=False,
            ),
        ]
        warnings: list[str] = [
            "Codex hooks remain approved natively via Codex /hooks; TokenPak never writes hooks.state.",
            _CAPABILITY_DISCLOSURE,
        ]

        hooks_path = codex_dir / "hooks.json"
        stale_hooks = find_stale_windows_bash_hooks(hooks_path, windows=self._windows, env=env)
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
            env=env,
        )
        broken_hooks = find_broken_global_tokenpak_hooks(
            codex_dir / "hooks.json",
            windows=self._windows,
            env=env,
        )
        blocking_manual_hooks = find_blocking_manual_global_tokenpak_hooks(
            codex_dir / "hooks.json",
            windows=self._windows,
            env=env,
        )
        non_bash_broken = [
            item
            for item in broken_hooks
            if not _is_stale_windows_bash_hook(item[1], is_windows=self._is_windows())
        ]
        if not report.detected:
            trust_status = "skip"
            trust_detail = "Codex CLI not installed"
            trust_remediation = ""
        elif report.hook_trust_state == HookTrustState.APPROVED:
            trust_status = "ok"
            trust_detail = "hook trust state: approved"
            trust_remediation = ""
        elif report.hook_trust_state == HookTrustState.UNKNOWN:
            trust_status = "warn"
            trust_detail = "hook trust state: unknown (could not read Codex config)"
            trust_remediation = f"Verify read permissions on {codex_dir / 'config.toml'}."
        else:
            trust_status = "ok"
            trust_detail = (
                "hook trust state: unapproved (interactive `tokenpak codex` works; "
                "approve once in Codex `/hooks` for headless guard-required runs)"
            )
            trust_remediation = ""

        checks: list[DoctorCheck] = [
            DoctorCheck(
                name="codex-binary",
                status="ok" if report.detected else "skip",
                detail="Codex CLI detected" if report.detected else "Codex CLI not installed",
            ),
            DoctorCheck(
                name="codex-hook-trust",
                status=trust_status,
                detail=trust_detail,
                remediation=trust_remediation,
            ),
            DoctorCheck(
                name="codex-capabilities",
                status="ok" if report.detected else "skip",
                detail=_CAPABILITY_DISCLOSURE if report.detected else "Codex CLI not installed",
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
        if non_bash_broken:
            checks.append(
                DoctorCheck(
                    name="codex-broken-global-hooks",
                    status="warn",
                    detail=(
                        f"{len(non_bash_broken)} broken global TokenPak hook(s) in "
                        f"{codex_dir / 'hooks.json'} (declared per launch until repaired)"
                    ),
                    remediation=(
                        "Run `tokenpak doctor --fix` to repair broken TokenPak hooks in place "
                        "while preserving external hooks."
                    ),
                )
            )
        if blocking_manual_hooks:
            checks.append(
                DoctorCheck(
                    name="codex-blocking-global-hooks",
                    status="warn",
                    detail=(
                        f"{len(blocking_manual_hooks)} blocking synchronous TokenPak hook(s) "
                        f"(onFailure='block') in {codex_dir / 'hooks.json'} cannot start: "
                        f"{blocking_manual_hooks[0][2]}"
                    ),
                    remediation=(
                        f"Edit {codex_dir / 'hooks.json'} manually to remove or fix the blocking "
                        "synchronous hook(s); automatic repair cannot safely modify retained "
                        "slots without shifting neighboring user hook indices."
                    ),
                )
            )
        if report.legacy_leftovers:
            has_repairable = bool(stale_hooks or non_bash_broken)
            leftovers_remediation = (
                "Run explicit cleanup (`tokenpak codex uninstall`) or adopt "
                "(`tokenpak integrate codex --default on`; `tokenpak doctor --fix` "
                "repairs stale Windows hooks)."
                if has_repairable
                else (
                    "Run explicit cleanup (`tokenpak codex uninstall`) or adopt "
                    "(`tokenpak integrate codex --default on`)."
                )
            )
            checks.append(
                DoctorCheck(
                    name="codex-legacy-leftovers",
                    status="warn",
                    detail="; ".join(report.legacy_leftovers),
                    remediation=leftovers_remediation,
                )
            )
        return VerifyResult(
            ok=True,
            checks=tuple(checks),
            summary=f"Codex CLI ({report.requested_mode.value}): {report.actual_routing}",
        )

    def doctor(self) -> tuple[DoctorCheck, ...]:
        return self.verify().checks


# The hook helpers serve `tokenpak doctor`, `codex` and `uninstall`; they stay out of the public API.
__all__ = ["CodexHarnessAdapter"]
