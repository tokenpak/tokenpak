# SPDX-License-Identifier: Apache-2.0
"""Launcher for ``tokenpak codex`` — thin bootstrap for Codex with companion.

Selects and safely provisions a Codex home, installs the companion into that
home, then supervises the Codex child so the validated ``codex.pid`` lifecycle
sentinel can always be removed after a normal exit. ``--install-only`` performs
the same selected-home setup without spawning Codex.

Concurrent sessions against one Codex home are a supported, normal operation.
Codex stores its local state in write-ahead-logging SQLite databases, which
coordinate many readers and a serialized writer across processes; the launcher
never opens those databases itself.  Contention is therefore SQLite's to
resolve, and the launcher does not gate startup on it.

Companion features work without the launcher if the user manually
configures MCP, hooks, and AGENTS.md — the launcher is convenience.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Callable as _Callable
from typing import Iterator as _Iterator
from typing import Protocol as _Protocol
from typing import cast as _cast

from tokenpak import _paths
from tokenpak._codex_hook_cmd import (
    env_flag_enabled,
    require_guard_env_state,
    validate_launch_id,
)
from tokenpak.core.runtime import _launch_lease

from .. import _proxy_endpoint as _endpoint
from .. import _titles
from ..config import CompanionConfig
from . import _mcp_env, _native_footer, _private_homes
from .accounting import (
    build_receipt,
    empty_usage,
    merge_usage,
    usage_from_json_line,
    utc_now,
    write_receipt,
)

if _TYPE_CHECKING:
    from .session_home import SessionPaths

_log = logging.getLogger(__name__)


class _RetentionResult(_Protocol):
    removed: tuple[Path, ...]
    errors: tuple[str, ...]


class _SessionLease(_Protocol):
    def release(self) -> bool: ...


class _CleanupIsolatedHomes(_Protocol):
    def __call__(
        self,
        tokenpak_home: Path | None = None,
        *,
        preserve_home: Path | None = None,
        remove_all_orphans: bool = False,
        dry_run: bool = False,
        orphan_cleanup_reason: str = "explicit-orphan-cleanup",
        proc_root: Path = Path("/proc"),
    ) -> _RetentionResult: ...


class _SessionHomeModule(_Protocol):
    MODE_ISOLATED: str
    _generated_tokenpak_root: _Callable[[Path], Path | None]
    cleanup_isolated_homes: _CleanupIsolatedHomes


_TEAL = "\033[38;2;0;180;170m"
_DIM = "\033[2m"
_RESET = "\033[0m"
_CLEAR_LINE = "\033[2K"
_TOKENPAK_MODEL_PROVIDER = "tokenpak"
# Seconds the launch health probe may take, unless
# TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS sets another value at launch.
_DEFAULT_PROBE_TIMEOUT_S = 0.5
# Seconds a launch waits for an uninstall that works in the same Codex home.
_UNINSTALL_WAIT_S = 10.0

_BYPASS_FLAG = "--dangerously-bypass-approvals-and-sandbox"
_BYPASS_ENV_VAR = "TOKENPAK_CODEX_BYPASS_APPROVALS_AND_SANDBOX"
# Keep permission-bypass opt-in strictly on its documented set (1/true/yes).
_TRUTHY = frozenset({"1", "true", "yes"})
_STORAGE_PRESSURE_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
_RETENTION_ERROR_DISPLAY_LIMIT = 3
_APPROVAL_ARGS = ("--ask-for-approval", "never")
_SANDBOX_ARGS = ("--sandbox", "danger-full-access")


def _bypass_env_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True if the bypass env var is set to a truthy value (case-insensitive)."""
    src = env if env is not None else os.environ
    raw = src.get(_BYPASS_ENV_VAR, "")
    return raw.strip().lower() in _TRUTHY


def _launcher_mode_state() -> tuple[str, str | None]:
    """Return the fail-closed Codex launcher default and any state warning."""
    try:
        from tokenpak.cli.commands.permissions import _get_launcher_mode_status

        return _get_launcher_mode_status("codex")
    except Exception as exc:
        return "inherit", f"could not read launcher permission state ({type(exc).__name__})"


def _fleet_state_enabled() -> bool:
    """Compatibility helper: true when Codex resolves to full-bypass.

    The former global full-bypass boolean is now a compatibility alias for the
    per-client full-bypass launcher default. It remains launcher-scoped and
    never persists into ~/.codex/config.toml.
    """
    try:
        return _launcher_mode_state()[0] == "full-bypass"
    except Exception:
        return False


def _maybe_inject_bypass_flag(
    args: list[str], env: dict[str, str] | None = None, fleet: bool = False
) -> list[str]:
    """Return a new arg list with the Codex bypass flag injected when opted in.

    Two opt-in surfaces, both launcher-scoped:

    - ``fleet=True`` — TokenPak launcher fleet mode (canonical path; the
      caller reads it from TokenPak-owned state via
      :func:`_fleet_state_enabled`).
    - the env var ``TOKENPAK_CODEX_BYPASS_APPROVALS_AND_SANDBOX``
      (accepts ``1`` / ``true`` / ``yes``) — the Codex-side back-compat
      alias of fleet mode, kept for automation scripts that predate the
      permission-tier system. Same effect, same banner.

    The flag is a no-op if the user already passed it on the command line
    (no duplication). Never mutates the input list.
    """
    if not (fleet or _bypass_env_enabled(env)):
        return list(args)
    if _BYPASS_FLAG in args:
        return list(args)
    return [_BYPASS_FLAG, *args]


def _fleet_banner(env: dict[str, str] | None = None, fleet: bool = False) -> str | None:
    """Mandatory stderr banner text for fleet-mode launches (None when off).

    Canonical user-visible guardrail — do not remove or soften it.
    """
    if fleet or _bypass_env_enabled(env):
        return f"tokenpak: fleet mode — bypass flags injected ({_BYPASS_FLAG})"
    return None


def _has_option(args: list[str], long_name: str, short_name: str) -> bool:
    """Return true when argv contains either spelling of an option before ``--``."""
    for arg in args:
        if arg == "--":
            break
        if (
            arg in {long_name, short_name}
            or arg.startswith(f"{long_name}=")
            or arg.startswith(f"{short_name}=")
            or (len(short_name) == 2 and arg.startswith(short_name) and len(arg) > 2)
        ):
            return True
    return False


def _parse_codex_cli_overrides(args: list[str]) -> tuple[list[str], list[str], bool]:
    """Extract ``-c/--config`` and ``-p/--profile`` args before ``--``.

    Handles separate values (``-p work``, ``-c key=val``), ``=`` values
    (``--profile=work``, ``-c=key=val``), and clap-style attached short options
    (``-pwork``, ``-cmodel_provider=corp``). Returns ``(configs, profiles, ambiguous)``.
    """
    configs: list[str] = []
    profiles: list[str] = []
    ambiguous = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        if arg in {"-p", "--profile"}:
            if index + 1 >= len(args):
                ambiguous = True
                break
            val = args[index + 1].strip()
            if not val or val.startswith("-"):
                ambiguous = True
            else:
                profiles.append(val)
            index += 2
            continue
        if arg.startswith(("-p=", "--profile=")):
            val = arg.split("=", 1)[1].strip()
            if not val:
                ambiguous = True
            else:
                profiles.append(val)
            index += 1
            continue
        if arg.startswith("-p") and len(arg) > 2:
            val = arg[2:].strip()
            if not val:
                ambiguous = True
            else:
                profiles.append(val)
            index += 1
            continue
        if arg in {"-c", "--config"}:
            if index + 1 >= len(args):
                ambiguous = True
                break
            configs.append(args[index + 1])
            index += 2
            continue
        if arg.startswith(("-c=", "--config=")):
            configs.append(arg.split("=", 1)[1])
            index += 1
            continue
        if arg.startswith("-c") and len(arg) > 2:
            configs.append(arg[2:])
            index += 1
            continue
        index += 1
    return configs, profiles, ambiguous


def _has_terminal_title_override(args: list[str]) -> bool:
    """Return True when argv explicitly sets ``tui.terminal_title``."""
    values, _, _ = _parse_codex_cli_overrides(args)
    for value in values:
        key = value.partition("=")[0].strip().strip("\"'")
        if key == "tui.terminal_title":
            return True
    return False


_MODEL_ROUTE_OVERRIDE_HEADS = frozenset(
    {"profile", "profiles", "model_provider", "model_providers", "openai_base_url"}
)


def _has_model_route_override(args: list[str]) -> bool:
    """Return true when argv explicitly owns or overrides the Codex model route/profile."""
    from tokenpak.harnesses.codex import _has_model_route_override as _adapter_has_route

    if _adapter_has_route(args):
        return True
    values, _, _ = _parse_codex_cli_overrides(args)
    for value in values:
        key = value.partition("=")[0].strip().strip("\"'")
        head = key.split(".", 1)[0].strip().strip("\"'")
        if head in _MODEL_ROUTE_OVERRIDE_HEADS:
            return True
    return False


def _extract_cli_profile(args: list[str]) -> tuple[str | None, bool]:
    """Return ``(profile_name, ambiguous)`` from CLI ``-p/--profile`` or ``-c profile=...``.

    Recognizes attached short flags (``-pwork``, ``-cprofile=work``) before ``--``
    and fails closed (``ambiguous=True``) on conflicting or malformed profile
    selectors across ``-p/--profile`` and ``-c/--config``.
    """
    configs, explicit_profiles, ambiguous = _parse_codex_cli_overrides(args)
    if ambiguous:
        return None, True
    config_profiles: list[str] = []
    for raw_cfg in configs:
        key, sep, val = raw_cfg.partition("=")
        if sep and key.strip().strip("\"'") == "profile":
            cleaned = val.strip()
            if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                cleaned = cleaned[1:-1]
            cleaned = cleaned.strip()
            if not cleaned:
                return None, True
            config_profiles.append(cleaned)
    unique_explicit = set(explicit_profiles)
    unique_config = set(config_profiles)
    if len(unique_explicit) > 1 or len(unique_config) > 1:
        return None, True
    if unique_explicit and unique_config and unique_explicit != unique_config:
        return None, True
    if explicit_profiles:
        return explicit_profiles[0], False
    if config_profiles:
        return config_profiles[0], False
    return None, False


def _tokenpak_openai_base_url() -> str:
    """OpenAI-compatible base URL of this install's proxy, read at launch time."""
    return _endpoint.proxy_base_url() + "/v1"


def _local_proxy_is_healthy(
    timeout_seconds: float | None = None,
    *,
    proxy_base_url: str | None = None,
) -> bool:
    """Check the local TokenPak health endpoint without requiring credentials.

    The probe is bounded in wall-clock time, not only per network operation.
    """
    from urllib.request import urlopen

    timeout = (
        _endpoint.probe_timeout(_DEFAULT_PROBE_TIMEOUT_S)
        if timeout_seconds is None
        else timeout_seconds
    )
    base = proxy_base_url.rstrip("/") if proxy_base_url else _endpoint.proxy_base_url()
    health_url = base + "/health"

    def answered() -> bool:
        with urlopen(health_url, timeout=timeout) as response:  # noqa: S310
            if response.status != 200:
                return False
            payload = json.loads(response.read(64 * 1024))
        return isinstance(payload, dict) and payload.get("status") in {"ok", "healthy", "degraded"}

    return bool(_endpoint.bounded_call(answered, timeout))


def _audit_guard_bypassed_proxy_unhealthy(session_id: str | None) -> None:
    """Record the silent spend-guard bypass caused by an unhealthy local proxy.

    When ``_local_proxy_is_healthy`` fails, Codex launches straight against
    its own configured upstream for the rest of the session: zero spend-guard
    evaluation, zero ``monitor.db`` row. Best-effort — never raises into the
    launcher's hot path.
    """
    try:
        from tokenpak.proxy.tokenpak_guard.audit import write_audit

        audit_db_path = (
            os.environ.get("TOKENPAK_GUARD_AUDIT_DB")
            or os.environ.get("TOKENPAK_SPEND_GUARD_AUDIT_DB")
            or str(_paths.write_home() / "spend_guard.db")
        )
        write_audit(
            audit_db_path,
            event_type="guard_bypassed_proxy_unhealthy",
            session_id=session_id or "",
            extra={"reason": "local_proxy_health_check_failed"},
        )
    except ImportError:
        # audit module not importable in this environment
        pass
    except Exception as exc:  # pragma: no cover - defensive, best-effort only
        _log.debug("tokenpak: spend-guard bypass audit write failed: %s", exc)


def _same_codex_endpoint(left: object, right: str) -> bool:
    """Compare two HTTP(S) URLs by scheme, host, port and path without DNS."""
    from urllib.parse import urlsplit

    if not isinstance(left, str) or not left.strip():
        return False
    if left == right:
        return True
    try:
        a, b = urlsplit(left.strip()), urlsplit(right.strip())
        pa, pb = a.port, b.port
    except ValueError:
        return False
    if not a.scheme or not a.hostname or not b.scheme or not b.hostname:
        return False
    defaults = {"http": 80, "https": 443}
    aliases = {"localhost": "127.0.0.1"}
    ka = (
        a.scheme.lower(),
        a.username,
        a.password,
        aliases.get(a.hostname.lower(), a.hostname.lower()),
        pa if pa is not None else defaults.get(a.scheme.lower()),
        a.path.rstrip("/"),
        a.query,
        a.fragment,
    )
    kb = (
        b.scheme.lower(),
        b.username,
        b.password,
        aliases.get(b.hostname.lower(), b.hostname.lower()),
        pb if pb is not None else defaults.get(b.scheme.lower()),
        b.path.rstrip("/"),
        b.query,
        b.fragment,
    )
    return ka == kb


def _existing_codex_gateway(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    config_path: Path | None = None,
    proxy_base_url: str | None = None,
) -> str | None:
    """Return where an unowned Codex gateway is configured, or None.

    Checks CLI overrides (including ``-p/--profile``), process env
    ``OPENAI_BASE_URL``, and effective ``config.toml`` profile/provider
    configuration (including a ``<profile>.config.toml`` file) without changing
    any files or making network/DNS requests.
    Fails closed whenever effective configuration cannot be established
    confidently. Never returns the raw gateway address or credentials.
    """
    if _has_model_route_override(args):
        return "command-line arguments"
    cli_profile, ambiguous_profile = _extract_cli_profile(args)
    if ambiguous_profile:
        return "command-line arguments"
    src_env = os.environ if env is None else env
    target = (
        proxy_base_url.rstrip("/") if proxy_base_url else _endpoint.proxy_base_url(src_env)
    ) + "/v1"
    inherited = (src_env.get("OPENAI_BASE_URL") or "").strip()
    if inherited and not _same_codex_endpoint(inherited, target):
        return "the current environment"

    cfg_path = config_path
    if cfg_path is None:
        codex_home = (src_env.get("CODEX_HOME") or "").strip()
        cfg_path = (
            Path(codex_home).expanduser() / "config.toml"
            if codex_home
            else Path.home() / ".codex" / "config.toml"
        )
    try:
        import tomllib  # py311+
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]

    cfg: dict[str, object] = {}
    has_config = cfg_path.exists()
    if has_config:
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return "Codex config.toml"

    # Resolve effective profile (CLI -p/--profile overrides top-level profile).
    effective_profile: str | None = cli_profile
    if effective_profile is None and "profile" in cfg:
        raw_profile = cfg.get("profile")
        if raw_profile is not None:
            if not isinstance(raw_profile, str):
                return "Codex config.toml"
            effective_profile = raw_profile.strip() or None

    # Codex reads a profile from its own file, from [profiles.<name>], or from both.
    containers: list[dict[str, object]] = [cfg]
    if effective_profile is not None:
        profiles = cfg.get("profiles")
        table = profiles.get(effective_profile) if isinstance(profiles, dict) else None
        if isinstance(table, dict):
            containers.insert(0, _cast(dict[str, object], table))
        elif table is not None:
            return "Codex config.toml"
        if Path(effective_profile).name == effective_profile:
            profile_path = cfg_path.with_name(f"{effective_profile}.config.toml")
            try:
                if profile_path.exists():
                    containers.insert(0, tomllib.loads(profile_path.read_text(encoding="utf-8")))
            except (OSError, UnicodeError, ValueError):
                return "Codex config.toml"
        if len(containers) == 1:
            # The selected profile cannot be verified.
            return "Codex config.toml" if has_config else "command-line arguments"

    for container in containers:
        openai_base = container.get("openai_base_url")
        if openai_base not in (None, "") and not _same_codex_endpoint(openai_base, target):
            return "Codex config.toml"

    effective_provider = next(
        (c["model_provider"] for c in containers if "model_provider" in c), None
    )
    if effective_provider is not None:
        if not isinstance(effective_provider, str) or (
            effective_provider.strip()
            and effective_provider.strip() not in ("openai", "tokenpak", "tokenpak_local")
        ):
            return "Codex config.toml"

    active = (
        effective_provider.strip()
        if isinstance(effective_provider, str) and effective_provider.strip()
        else "openai"
    )
    for container in containers:
        if "model_providers" not in container:
            continue
        providers = container.get("model_providers")
        if not isinstance(providers, dict):
            return "Codex config.toml"
        if active in providers:
            entry = providers[active]
            if not isinstance(entry, dict):
                return "Codex config.toml"
            base_url = entry.get("base_url")
            if base_url not in (None, "") and not _same_codex_endpoint(base_url, target):
                return "Codex config.toml"
    return None


def _with_tokenpak_proxy_route(
    args: list[str],
    *,
    session_id: str | None = None,
    env: dict[str, str] | None = None,
    config_path: Path | None = None,
    proxy_base_url: str | None = None,
) -> tuple[list[str], bool]:
    """Route native Codex through a healthy local proxy unless user-overridden."""
    from tokenpak.harnesses._common import has_no_url_secret

    resolved_base_url = proxy_base_url.rstrip("/") if proxy_base_url else _endpoint.proxy_base_url()
    if (
        _existing_codex_gateway(
            args,
            env=env,
            config_path=config_path,
            proxy_base_url=resolved_base_url,
        )
        is not None
    ):
        return list(args), False
    base_url = resolved_base_url + "/v1"
    if not has_no_url_secret(base_url):
        _log.warning(
            "tokenpak: refusing to embed proxy URL with credentials, query, or fragment in argv"
        )
        return list(args), False
    if not _local_proxy_is_healthy(proxy_base_url=resolved_base_url):
        _audit_guard_bypassed_proxy_unhealthy(session_id)
        return list(args), False
    provider = _TOKENPAK_MODEL_PROVIDER
    return [
        "-c",
        f"model_provider={json.dumps(provider, ensure_ascii=False)}",
        "-c",
        f'model_providers.{provider}.name="TokenPak local proxy"',
        "-c",
        f"model_providers.{provider}.base_url={json.dumps(base_url, ensure_ascii=False)}",
        "-c",
        f'model_providers.{provider}.wire_api="responses"',
        "-c",
        f"model_providers.{provider}.requires_openai_auth=true",
        "-c",
        f"model_providers.{provider}.supports_websockets=false",
        *args,
    ], True


def _config_permission_overrides(args: list[str]) -> tuple[bool, bool]:
    """Return approval/sandbox axes explicitly set through ``-c/--config``."""
    values, _, _ = _parse_codex_cli_overrides(args)
    approval = False
    sandbox = False
    for value in values:
        key = value.partition("=")[0].strip().strip("\"'")
        leaf = key.rsplit(".", 1)[-1]
        if leaf == "approval_policy" or key.startswith("approval_policy."):
            approval = True
        elif leaf == "sandbox_mode":
            sandbox = True
        elif leaf == "default_permissions":
            approval = True
            sandbox = True
    return approval, sandbox


def _apply_launcher_mode(
    args: list[str],
    mode: str,
    env: dict[str, str] | None = None,
) -> tuple[list[str], tuple[str, ...], str | None, str]:
    """Apply a stored launcher default without overriding explicit argv.

    Returns ``(argv, resolved_flags, skip_reason, effective_mode)``. The
    legacy environment variable remains an explicit full-bypass override.
    """
    out = list(args)
    effective_mode = "full-bypass" if _bypass_env_enabled(env) else mode
    if effective_mode not in {
        "inherit",
        "approval-bypass",
        "sandbox-bypass",
        "full-bypass",
    }:
        effective_mode = "inherit"
    if effective_mode == "inherit":
        return out, (), None, effective_mode

    explicit_combined = (
        _BYPASS_FLAG if _BYPASS_FLAG in out else "--yolo" if "--yolo" in out else None
    )
    has_combined = explicit_combined is not None
    config_approval, config_sandbox = _config_permission_overrides(out)
    has_approval = _has_option(out, "--ask-for-approval", "-a") or config_approval
    has_sandbox = _has_option(out, "--sandbox", "-s") or config_sandbox

    if effective_mode == "full-bypass":
        if explicit_combined is not None:
            return out, (explicit_combined,), None, effective_mode
        if has_approval or has_sandbox:
            return (
                out,
                (),
                "explicit approval or sandbox arguments take precedence",
                effective_mode,
            )
        return [_BYPASS_FLAG, *out], (_BYPASS_FLAG,), None, effective_mode

    if has_combined:
        return (
            out,
            (),
            "an explicit full-bypass argument takes precedence",
            effective_mode,
        )
    if effective_mode == "approval-bypass":
        if has_approval:
            return out, (), "an explicit approval argument takes precedence", effective_mode
        return [*_APPROVAL_ARGS, *out], _APPROVAL_ARGS, None, effective_mode
    if has_sandbox:
        return out, (), "an explicit sandbox argument takes precedence", effective_mode
    return [*_SANDBOX_ARGS, *out], _SANDBOX_ARGS, None, effective_mode


def _launcher_mode_banner(
    mode: str,
    flags: tuple[str, ...],
    skip_reason: str | None,
) -> str | None:
    """Build the mandatory launch-time warning for a non-inherit mode."""
    if mode == "inherit":
        return None
    reset = "tokenpak permissions launcher inherit --client codex"
    if skip_reason:
        return (
            f"tokenpak WARNING: codex launcher default {mode} skipped: {skip_reason}. "
            f"Reset: `{reset}`."
        )
    risk = {
        "approval-bypass": (
            "approval prompts are disabled; the configured sandbox still applies "
            "(danger-full-access would make this effectively full bypass)"
        ),
        "sandbox-bypass": (
            "the sandbox is disabled; approval policy still applies "
            "(approval_policy=never would make this effectively full bypass)"
        ),
        "full-bypass": "approval prompts and the local sandbox are disabled",
    }[mode]
    rendered = " ".join(flags)
    return (
        f"tokenpak WARNING: codex launcher mode {mode} active; arguments: {rendered}; "
        f"{risk}. Use only in a trusted, externally isolated environment. "
        "Managed policy may still constrain or reject this launch. "
        f"Reset: `{reset}`."
    )


_hang_ups: list[int] | None = None  # The signals that came, while a launch notes them.


@contextlib.contextmanager
def _survive_hang_up() -> _Iterator[None]:
    """Note SIGHUP and go on, so that the launcher can remove its files.

    A terminal that closes sends SIGHUP to the whole group, often twice. The
    default action would end the launcher at once. A handler, unlike SIG_IGN,
    does not pass to Codex: ``exec`` gives it the default action again. An
    inner use joins the outer one. ``nohup`` starts with SIG_IGN; that stays.
    """
    global _hang_ups
    sighup = getattr(signal, "SIGHUP", None)
    previous = None
    came: list[int] = []

    def note(signum: int, _frame: object) -> None:
        came.append(signum)

    with contextlib.suppress(OSError, ValueError):
        if sighup is not None and signal.getsignal(sighup) == signal.SIG_DFL:
            previous = signal.signal(sighup, note)
            _hang_ups = came
    try:
        yield
    finally:
        if previous is not None:
            _hang_ups = None
            # After a hang-up, the second signal must not end the launcher either.
            if not came:
                with contextlib.suppress(OSError, ValueError):
                    signal.signal(sighup, previous)


@_survive_hang_up()
def _run_codex_process(
    codex_args: list[str],
    env: dict[str, str],
    *,
    on_start: _Callable[[int], None] | None = None,
) -> tuple[int, dict[str, int | None]]:
    """Supervise Codex, optionally teeing JSONL and extracting usage.

    The launcher never terminates the child.  Terminal-generated interrupts and
    hang-ups reach both foreground processes naturally; the parent keeps
    waiting until Codex exits so lifecycle cleanup cannot race a live child.
    Only a hang-up that came before Codex could get it is sent on.
    """
    usage = empty_usage()
    if _hang_ups:
        return 128 + _hang_ups[0], usage  # The terminal is gone: do not start Codex.
    json_mode = "--json" in codex_args
    proc = subprocess.Popen(
        codex_args,
        env=env,
        stdout=subprocess.PIPE if json_mode else None,
        stderr=None,
        text=True,
        bufsize=1,
    )
    if _hang_ups:
        with contextlib.suppress(OSError):
            proc.send_signal(_hang_ups[0])
    # The terminal delivers Ctrl-C to the whole foreground process group.
    # Codex may consume SIGINT as an operation cancel and continue running;
    # the supervisory parent therefore ignores SIGINT after the child has
    # inherited the caller's original disposition, then trusts the child's
    # eventual exit status.  This also prevents a PIPE-drain interruption
    # from deadlocking JSON mode.
    previous_sigint = None
    return_code: int | None = None
    start_error: BaseException | None = None
    try:
        try:
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        except (AttributeError, OSError, ValueError):
            previous_sigint = None

        if on_start is not None:
            try:
                on_start(proc.pid)
            except BaseException as exc:
                # A very fast command can exit before /proc identity transfer.
                # In that case the parent-owned lease remains valid until this
                # function returns, and the real child result wins.
                poll = getattr(proc, "poll", lambda: None)
                if poll() is None:
                    start_error = exc
                    print(
                        "tokenpak: PID sentinel transfer failed "
                        f"({exc}); continuing supervised launch",
                        file=sys.stderr,
                    )

        if json_mode:
            assert proc.stdout is not None
            forward_output = True
            while True:
                try:
                    line = proc.stdout.readline()
                except KeyboardInterrupt:
                    continue
                except BaseException:
                    # Closing our read end does not terminate the child.  It
                    # merely gives a still-writing child normal pipe-closure
                    # semantics; the finally block below still waits/reaps.
                    with contextlib.suppress(Exception):
                        proc.stdout.close()
                    break
                if not line:
                    break
                if forward_output:
                    try:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    except (BrokenPipeError, OSError, UnicodeError, KeyboardInterrupt):
                        # Continue draining so a downstream `head` cannot
                        # strand Codex behind a full PIPE while the lifecycle
                        # lease is released.
                        forward_output = False
                try:
                    usage = merge_usage(usage, usage_from_json_line(line))
                except (ValueError, TypeError, json.JSONDecodeError):
                    pass

        while True:
            try:
                return_code = proc.wait()
                break
            except KeyboardInterrupt:
                continue
    finally:
        # Every path after a successful Popen reaps the child before the
        # caller's `with lease` can remove codex.pid.
        if return_code is None:
            while True:
                try:
                    return_code = proc.wait()
                    break
                except KeyboardInterrupt:
                    continue
        if previous_sigint is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, previous_sigint)
    if start_error is not None:
        raise start_error
    assert return_code is not None
    if return_code < 0:
        return 128 + abs(return_code), usage
    return return_code, usage


def _print_session_paths(paths: "SessionPaths") -> None:
    """Print the complete selected-home routing map at startup."""
    print("tokenpak: Codex session paths", file=sys.stderr)
    for label, value in paths.report_rows():
        print(f"  {label}: {value}", file=sys.stderr)


def _is_storage_pressure(exc: BaseException) -> bool:
    """Recognize nested ENOSPC/EDQUOT without retrying unrelated failures."""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in _STORAGE_PRESSURE_ERRNOS:
            return True
        for linked in (current.__cause__, current.__context__):
            if isinstance(linked, BaseException):
                pending.append(linked)
    return False


def _run_isolated_retention(
    session_home: _SessionHomeModule,
    paths: "SessionPaths",
    *,
    phase: str,
    preserve_home: Path | None,
    remove_all_orphans: bool = False,
) -> _RetentionResult | None:
    """Run the receipt-governed engine without masking launch results."""
    tokenpak_home = session_home._generated_tokenpak_root(paths.home)
    try:
        cleanup = session_home.cleanup_isolated_homes(
            tokenpak_home,
            preserve_home=preserve_home,
            remove_all_orphans=remove_all_orphans,
            orphan_cleanup_reason="storage-pressure" if remove_all_orphans else phase,
        )
    except Exception as exc:
        print(
            f"tokenpak: isolated-home retention {phase} preserved all homes ({exc})",
            file=sys.stderr,
        )
        return None
    if cleanup.removed:
        print(
            f"tokenpak: isolated-home retention {phase} removed {len(cleanup.removed)} orphan(s)",
            file=sys.stderr,
        )
    if cleanup.errors:
        # One line per preserved home turns an ordinary launch into a wall of
        # text once a few homes are uncertain. Report the count, show a bounded
        # sample, and say how many were withheld — every home is still
        # preserved either way; only the output is capped.
        errors = tuple(str(error) for error in cleanup.errors)
        displayed = errors[:_RETENTION_ERROR_DISPLAY_LIMIT]
        remaining = len(errors) - len(displayed)
        suffix = f"; ... {remaining} more" if remaining else ""
        print(
            f"tokenpak: isolated-home retention {phase} preserved "
            f"{len(errors)} uncertain home(s): " + "; ".join(displayed) + suffix,
            file=sys.stderr,
        )
    return cleanup


@contextlib.contextmanager
def _lease_with_post_retention(
    lease: _SessionLease,
    session_home: _SessionHomeModule,
    paths: "SessionPaths",
) -> _Iterator[_SessionLease]:
    """Release the exact lease before the final isolated-home sweep."""
    try:
        yield lease
    finally:
        try:
            lease.release()
        except Exception as exc:
            # A failed exact-owner unlink leaves the sentinel/artifact in
            # place, which retention treats as protected.  Do not replace an
            # already-known child result with a cleanup-only exception.
            print(
                f"tokenpak: PID sentinel cleanup preserved for inspection ({exc})",
                file=sys.stderr,
            )
        if paths.mode == session_home.MODE_ISOLATED:
            _run_isolated_retention(
                session_home,
                paths,
                phase="post-session",
                preserve_home=None,
            )


def _vanilla_receipt_env() -> dict[str, str]:
    """Return a child environment with TokenPak companion state stripped."""
    return {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}


def _receipt_only_setup_metadata() -> dict[str, object]:
    return {
        "mode": "receipt_only",
        "setup_completed": False,
        "receipt_wrapper_active": True,
        "tokenpak_mechanism_active": False,
        "profile": None,
        "budget_daily_usd": None,
        "rates_snapshot_refreshed": False,
        "mcp_registered": False,
        "hooks_enabled": False,
        "hooks_installed": False,
        "agents_md_installed": False,
        "skills_installed_count": 0,
    }


def _write_accounting_receipt(
    *,
    receipt_out: str,
    run_id: str,
    codex_args: list[str],
    setup: dict[str, object],
    started_at: str,
    start_monotonic: float,
    exit_code: int,
    status: str,
    usage: dict[str, int | None] | None = None,
    missing_evidence: list[str] | None = None,
) -> None:
    ended_at = utc_now()
    duration_ms = max(0, round((time.monotonic() - start_monotonic) * 1000))
    receipt = build_receipt(
        run_id=run_id,
        codex_args=codex_args,
        cwd=os.getcwd(),
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=duration_ms,
        exit_code=exit_code,
        status=status,
        setup=setup,
        usage=usage,
        missing_evidence=missing_evidence,
    )
    write_receipt(receipt_out, receipt)
    print(f"tokenpak: accounting receipt written ({receipt_out})", file=sys.stderr)


def _codex_draws_footer(args: list[str], surface: str) -> bool:
    """Whether this Codex can show the footer itself. Nothing on the disk changes."""
    from . import session_home

    try:
        paths = session_home.select_paths(workspace_dir=Path.cwd())
    except (session_home.InvalidSessionMode, ValueError):
        return False  # The launch stops at the same problem, with a message.
    # A new home gets a copy of the user's settings later.
    home = paths.home if paths.config.exists() else paths.source_home
    asked = surface == "native"
    problem = _native_footer.problem(
        args, binary="codex", home=home, environ=os.environ, asked=asked
    )
    if problem and asked:
        print(f"tokenpak: no footer in Codex: {problem}", file=sys.stderr)
    return not problem


def _strip_hook_overrides(argv: tuple[str, ...]) -> list[str]:
    """Remove ``-c features.codex_hooks=...``, ``-c features.hooks=...``, and ``-c hooks.*=...`` pairs."""
    out: list[str] = []
    idx = 0
    while idx < len(argv):
        if argv[idx] == "-c" and idx + 1 < len(argv):
            val = argv[idx + 1]
            if val.startswith(("features.codex_hooks=", "features.hooks=", "hooks.")):
                idx += 2
                continue
        out.append(argv[idx])
        idx += 1
    return out


_ASCII_LAUNCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_NON_ASCII_LAUNCH_CH_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_launch_id(candidate: str | None, fallback: str) -> str:
    def _valid(value: str) -> bool:
        try:
            validate_launch_id(value)
        except ValueError:
            return False
        return True

    raw = (candidate or "").strip()
    if raw and _valid(raw):
        return raw
    if raw:
        folded = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
        cleaned = _NON_ASCII_LAUNCH_CH_RE.sub("-", folded).strip("._-")[:128]
        if cleaned and _valid(cleaned):
            return cleaned
    fb = (fallback or "").strip()[:128]
    if fb and _valid(fb):
        return fb
    return "codex-launch"


def _leave_missing_default_home_to_codex(env: dict[str, str]) -> None:
    """Codex creates its default home itself, but refuses a named home that does not exist."""
    if not os.environ.get("CODEX_HOME", "").strip() and not os.path.isdir(env["CODEX_HOME"]):
        del env["CODEX_HOME"]


def _uninstall_is_running(sentinel: Path) -> bool:
    """Whether the uninstall in ``codex.pid`` still runs after a short wait. Then say so.

    Call this when the launch has its note, and look only after it at the hooks of an
    older install. The uninstall takes ``codex.pid`` and then looks for notes, so one of
    the two always sees the other. The record of a process that has ended does not count.
    """
    if not os.path.exists(sentinel):
        return False
    from .session_home import read_pid_sentinel, sentinel_is_live

    deadline = time.monotonic() + _UNINSTALL_WAIT_S
    seen = None
    while (record := read_pid_sentinel(sentinel)) is not None and record != seen:
        if record.session_id != _launch_lease.UNINSTALL:
            break
        seen = record
        # Windows does not delete a file that somebody reads, so only ask if it is there.
        while os.path.exists(sentinel) and sentinel_is_live(record):
            if time.monotonic() >= deadline:
                print(
                    "tokenpak: Codex was not started, because an uninstall of TokenPak "
                    f"(PID {record.pid}) works in {sentinel.parent}. "
                    "Start Codex again when it is done.",
                    file=sys.stderr,
                )
                return True
            time.sleep(0.1)
    return False


def _launch_shared_per_launch(
    args: list[str],
    paths: "SessionPaths",
    *,
    install_only: bool,
    receipt_only: bool,
    receipt_out: str | None,
    run_id: str | None,
    native: bool,
    show_display: bool,
    surface: str,
) -> int:
    """Run D2b per-launch Codex against the user's own CODEX_HOME with zero writes there."""
    from tokenpak.core.harness import LaunchPlanRefusedError, LaunchRequest, validate_launch_plan
    from tokenpak.harnesses.codex import (
        CodexHarnessAdapter,
        _has_flag_before_separator,
        find_blocking_manual_global_tokenpak_hooks,
        find_broken_global_tokenpak_hooks,
        find_stale_windows_bash_hooks,
    )
    from tokenpak.status.binding import ENV as session_dir_env
    from tokenpak.status.binding import create_launch_dir

    from ..statusline import launch as display

    if receipt_only:
        assert receipt_out is not None and run_id is not None
        receipt_setup = _receipt_only_setup_metadata()
        receipt_setup.update({"session_mode": paths.mode, "codex_home": str(paths.home)})
        intended_proxy_base = _endpoint.proxy_base_url()
        env = paths.environment(_vanilla_receipt_env())
        _leave_missing_default_home_to_codex(env)
        env["TOKENPAK_CODEX_RECEIPT_OUT"] = receipt_out
        env["TOKENPAK_CODEX_RUN_ID"] = run_id
        routed_args, proxy_routed = _with_tokenpak_proxy_route(
            args,
            session_id=run_id,
            env=env,
            config_path=paths.config,
            proxy_base_url=intended_proxy_base,
        )
        receipt_setup["traffic_routing"] = (
            "tokenpak_local_proxy" if proxy_routed else "client_default"
        )
        codex_args = ["codex", *routed_args]
        # Nothing here is for Codex. The uninstall finds this launch by the note in it.
        launch_dir: Path | None = None
        with contextlib.suppress(OSError):
            launch_dir = create_launch_dir(_paths.companion_run_dir())
            _launch_lease.hold(launch_dir, codex_home=paths.home)
        if _uninstall_is_running(paths.pid_sentinel):
            return 1
        started_at = utc_now()
        start_monotonic = time.monotonic()
        try:
            exit_code, usage = _run_codex_process(
                codex_args, env, on_start=lambda pid: _launch_lease.add_client(launch_dir, pid)
            )
            status = (
                "completed" if exit_code == 0 else "interrupted" if exit_code == 130 else "failed"
            )
        except (OSError, RuntimeError) as exc:
            exit_code = 1
            usage = empty_usage()
            status = "launch_failed"
            print(f"tokenpak: failed to launch codex: {exc}", file=sys.stderr)
        finally:
            if launch_dir is not None:
                shutil.rmtree(launch_dir, ignore_errors=True)
        try:
            _write_accounting_receipt(
                receipt_out=receipt_out,
                run_id=run_id,
                codex_args=routed_args,
                setup=receipt_setup,
                started_at=started_at,
                start_monotonic=start_monotonic,
                exit_code=exit_code,
                status=status,
                usage=usage,
            )
        except OSError as exc:
            print(f"tokenpak: failed to write accounting receipt: {exc}", file=sys.stderr)
            return 1
        return exit_code

    config = CompanionConfig.from_env()
    config.profile_overrides()
    config.journal_dir.mkdir(parents=True, exist_ok=True)

    from .rates_snapshot import refresh as refresh_rates

    rates_path = refresh_rates()
    print(f"tokenpak: rates snapshot refreshed ({rates_path})", file=sys.stderr)

    from .mcp_config import get_env_vars

    env_vars = get_env_vars(config)

    stale_hooks = find_stale_windows_bash_hooks(paths.hooks)
    broken_hooks = find_broken_global_tokenpak_hooks(paths.hooks)
    blocking_manual = find_blocking_manual_global_tokenpak_hooks(paths.hooks)
    if stale_hooks:
        print(
            f"tokenpak: {len(stale_hooks)} stale Windows bash hook(s) found in {paths.hooks}; "
            "leaving CODEX_HOME untouched. Run `tokenpak doctor --fix` to repair them.",
            file=sys.stderr,
        )
    elif broken_hooks:
        print(
            f"tokenpak: {len(broken_hooks)} broken global TokenPak hook(s) found in {paths.hooks}; "
            "declaring hooks per launch and leaving CODEX_HOME untouched. "
            "Run `tokenpak doctor --fix` to repair them.",
            file=sys.stderr,
        )
    if blocking_manual:
        print(
            f"tokenpak: {len(blocking_manual)} blocking synchronous TokenPak hook(s) "
            f"(onFailure='block') in {paths.hooks} cannot start and require manual cleanup "
            "(edit hooks.json manually; automatic repair cannot safely modify retained "
            "slots without shifting neighboring user hook indices).",
            file=sys.stderr,
        )

    setup: dict[str, object] = {
        "setup_completed": True,
        "launch_mode": "per_launch",
        "profile": config.profile,
        "budget_daily_usd": config.budget_daily_usd,
        "session_mode": paths.mode,
        "codex_home": str(paths.home),
        "config_path": str(paths.config),
        "mcp_config_path": str(paths.mcp_config),
        "hooks_path": str(paths.hooks),
        "agents_md_path": str(paths.agents),
        "skills_root": str(paths.skills_root),
        "pid_sentinel_path": str(paths.pid_sentinel),
        "rates_snapshot_refreshed": True,
        "mcp_registered": True,
        "hooks_enabled": bool(config.hooks_enabled),
        "hooks_installed": False,
        "agents_md_installed": False,
        "skills_installed_count": 0,
        "skills_configured_count": 0,
    }
    budget_phrase = (
        f"budget ${config.budget_daily_usd:.2f}/day"
        if config.budget_daily_usd > 0
        else "no budget cap"
    )
    print(
        f"tokenpak: companion ready for codex per-launch ({config.profile}, {budget_phrase})",
        file=sys.stderr,
    )

    if install_only:
        if receipt_out and run_id:
            try:
                _write_accounting_receipt(
                    receipt_out=receipt_out,
                    run_id=run_id,
                    codex_args=[],
                    setup=setup,
                    started_at=utc_now(),
                    start_monotonic=time.monotonic(),
                    exit_code=0,
                    status="setup_only",
                    missing_evidence=["codex_process_not_launched_install_only"],
                )
            except OSError as exc:
                print(
                    f"tokenpak: failed to write accounting receipt: {exc}",
                    file=sys.stderr,
                )
                return 1
        print(
            "tokenpak: Codex uses per-launch opt-in — CODEX_HOME was not modified. "
            "Run `tokenpak codex` to launch or `tokenpak integrate codex --default on` "
            "to opt in globally.",
            file=sys.stderr,
        )
        return 0

    env = paths.environment(os.environ.copy())
    env.update(env_vars)
    env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
    session_dir = create_launch_dir(config.run_dir)
    # This launch leaves CODEX_HOME alone, so the uninstall finds it by this note.
    _launch_lease.hold(session_dir, codex_home=paths.home)
    if _uninstall_is_running(paths.pid_sentinel):
        return 1
    env[session_dir_env] = str(session_dir)
    env["TOKENPAK_SESSION_DIR"] = str(session_dir)
    if receipt_out and run_id:
        env["TOKENPAK_CODEX_RECEIPT_OUT"] = receipt_out
        env["TOKENPAK_CODEX_RUN_ID"] = run_id

    mode, state_warning = _launcher_mode_state()
    if state_warning:
        print(
            f"tokenpak WARNING: invalid launcher permission state: {state_warning}; using inherit.",
            file=sys.stderr,
        )
    forwarded, mode_flags, skip_reason, effective_mode = _apply_launcher_mode(args, mode, env)

    intended_proxy_base = _endpoint.proxy_base_url(env)
    # A gateway of the user (argv, environment or config.toml) is never replaced.
    existing_gateway = _existing_codex_gateway(
        forwarded,
        env=env,
        config_path=paths.config,
        proxy_base_url=intended_proxy_base,
    )
    proxy_url_for_plan = ""
    if existing_gateway is None:
        if _local_proxy_is_healthy(proxy_base_url=intended_proxy_base):
            proxy_url_for_plan = intended_proxy_base
        else:
            _audit_guard_bypassed_proxy_unhealthy(run_id or session_dir.name)

    tpk_home = _paths.write_home()
    launch_id = _safe_launch_id(run_id, session_dir.name)
    is_headless = not display.interactive(forwarded, "codex")
    require_guard, _guard_env_err = require_guard_env_state(env)
    ignore_user_config = _has_flag_before_separator(forwarded, "--ignore-user-config")
    plan_env = dict(env)
    if not getattr(config, "hooks_enabled", True):
        plan_env["TOKENPAK_COMPANION_HOOKS"] = "0"
    if not getattr(config, "mcp_enabled", True):
        plan_env["TOKENPAK_COMPANION_MCP"] = "0"
    if not getattr(config, "enabled", True):
        plan_env["TOKENPAK_COMPANION_ENABLED"] = "0"
    mcp_enabled = (
        env_flag_enabled(plan_env, "TOKENPAK_COMPANION_ENABLED", default=True)
        and env_flag_enabled(plan_env, "TOKENPAK_COMPANION_MCP", default=True)
        and not ignore_user_config
    )
    adapter = CodexHarnessAdapter(env=plan_env, tokenpak_home=tpk_home)
    plan_req = LaunchRequest(
        proxy_url=proxy_url_for_plan,
        launch_id=launch_id,
        cwd=Path.cwd(),
        user_argv=tuple(forwarded),
        user_env=plan_env,
        headless=is_headless,
        require_guard=require_guard,
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(plan_req)
    try:
        validate_launch_plan(plan, request=plan_req, tokenpak_home=tpk_home)
    except LaunchPlanRefusedError as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 2

    from tokenpak.harnesses.codex import _iter_config_overrides

    proxy_routed = any(
        key == "model_provider" for key, _ in _iter_config_overrides(plan.argv_additions)
    )
    setup["traffic_routing"] = "tokenpak_local_proxy" if proxy_routed else "client_default"
    env["TOKENPAK_FORECAST_PROXY"] = intended_proxy_base + "/v1"
    env["TOKENPAK_FORECAST_ROUTING"] = "proxy" if proxy_routed else "unknown"

    plan_argv = (
        list(plan.argv_additions)
        if config.hooks_enabled
        else _strip_hook_overrides(plan.argv_additions)
    )
    # Rebind the adapter's session-dir env override to this launch's TokenPak-home session_dir.
    env.update(plan.env_additions)
    for removed_key in plan.env_removals:
        env.pop(removed_key, None)
    if not config.hooks_enabled:
        env.pop("TOKENPAK_CODEX_RULES_VIA_HOOK", None)
    env[session_dir_env] = str(session_dir)
    env["TOKENPAK_SESSION_DIR"] = str(session_dir)
    _leave_missing_default_home_to_codex(env)

    if native:
        env[_native_footer.SWITCH] = "1"
        forwarded = [*_native_footer.options(), *forwarded]
        connection = _native_footer.CONNECTION
        if not env.get(connection, "").strip() and existing_gateway is None:
            if way := _native_footer.sign_in(binary="codex", home=paths.home, environ=env):
                env[connection] = way

    mcp_opts = (
        _mcp_env.options(
            forwarded,
            env,
            session_dir=session_dir,
            journal_dir=env.get(_paths.COMPANION_DIR_ENV, "").strip(),
            profile=config.profile,
            budget=config.budget_daily_usd,
        )
        if mcp_enabled
        else []
    )
    mcp_opt_keys = {key for key, _ in _iter_config_overrides(mcp_opts)}
    # Only drop plan MCP env overrides that _mcp_env.options actually supplies; keep session binding intact.
    filtered_plan_argv: list[str] = []
    idx = 0
    while idx < len(plan_argv):
        if plan_argv[idx] == "-c" and idx + 1 < len(plan_argv):
            val = plan_argv[idx + 1]
            key = val.partition("=")[0].strip()
            if key in mcp_opt_keys:
                idx += 2
                continue
            if key in (
                f"mcp_servers.tokenpak-companion.env.{session_dir_env}",
                "mcp_servers.tokenpak-companion.env.TOKENPAK_SESSION_DIR",
            ):
                filtered_plan_argv.extend(
                    ["-c", f"{key}={json.dumps(str(session_dir), ensure_ascii=False)}"]
                )
                idx += 2
                continue
        filtered_plan_argv.append(plan_argv[idx])
        idx += 1

    forwarded = [*filtered_plan_argv, *mcp_opts, *forwarded]

    if proxy_routed:
        print(
            "tokenpak: Codex traffic routed through the healthy local TokenPak proxy",
            file=sys.stderr,
        )
    else:
        _log.warning(
            "tokenpak: local proxy unavailable or explicitly overridden; "
            "Codex is using its configured upstream with no guard coverage for this session"
        )
    banner = _launcher_mode_banner(effective_mode, mode_flags, skip_reason)
    if banner:
        print(banner, file=sys.stderr)
    if (
        display.interactive(forwarded, "codex")
        and config.enabled
        and _titles.title_enabled(env)
        and not _has_terminal_title_override(forwarded)
    ):
        forwarded = ["-c", "tui.terminal_title=[]", *forwarded]
        env["TOKENPAK_CODEX_TITLE_MANAGED"] = "1"
        _titles.write_osc_title(_titles.DEFAULT_CODEX_TITLE)

    codex_args = ["codex", *forwarded]
    started_at = utc_now()
    start_monotonic = time.monotonic()
    writer = None
    panel = None
    try:
        if (native or show_display) and config.enabled:
            try:
                writer = display.start_writer(env)
                panel = None if native else display.start_panel(env)
            except OSError:
                pass
            if panel is None and not native:
                print(
                    "tokenpak: forecast panel unavailable; use tokenpak status --line --session ID",
                    file=sys.stderr,
                )
        exit_code, usage = _run_codex_process(
            codex_args, env, on_start=lambda pid: _launch_lease.add_client(session_dir, pid)
        )
        status = "completed" if exit_code == 0 else "interrupted" if exit_code == 130 else "failed"
    except (OSError, RuntimeError) as exc:
        exit_code = 1
        usage = empty_usage()
        status = "launch_failed"
        print(f"tokenpak: failed to launch codex: {exc}", file=sys.stderr)
    finally:
        display.stop_panel(panel, env)
        display.stop_writer(writer)

    if receipt_out and run_id:
        try:
            _write_accounting_receipt(
                receipt_out=receipt_out,
                run_id=run_id,
                codex_args=forwarded,
                setup=setup,
                started_at=started_at,
                start_monotonic=start_monotonic,
                exit_code=exit_code,
                status=status,
                usage=usage,
            )
        except OSError as exc:
            print(f"tokenpak: failed to write accounting receipt: {exc}", file=sys.stderr)
            return 1
    return exit_code


def main(
    args: list[str] | None = None,
    *,
    receipt_out: str | None = None,
    run_id: str | None = None,
) -> int:
    """Entry point for ``tokenpak codex``."""
    args = list(args if args is not None else sys.argv[1:])

    # Before the footer, the receipt and the TokenPak folder: nothing changes.
    if refusal := _private_homes.refusal():
        print(f"tokenpak: Codex was not started. {refusal}", file=sys.stderr)
        return 2

    from tokenpak.status.binding import ENV as session_dir_env
    from tokenpak.status.binding import create_launch_dir

    from ..statusline import launch as display

    try:
        args, surface = display.options(args, "codex")
    except ValueError as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 2
    show_display = (
        display.interactive(args, "codex")
        and surface != "off"
        and CompanionConfig.from_env().enabled
    )
    native = show_display and surface != "tmux" and _codex_draws_footer(args, surface)
    if native or surface == "native":
        show_display = False
    if show_display and surface in {"on", "tmux"} and not os.environ.get("TMUX"):
        if surface == "on" and shutil.which("tmux") is None:
            print(
                "tokenpak: install tmux to show the forecast footer; continuing without it",
                file=sys.stderr,
            )
            show_display = False
        else:
            from ..statusline.terminal import launch as launch_terminal

            return launch_terminal(
                args, CompanionConfig.from_env().run_dir, receipt_out=receipt_out, run_id=run_id
            )
    if show_display and not os.environ.get("TMUX"):
        print(
            "tokenpak: forecast panel: use --status-surface=tmux, or tokenpak status --line --session ID",
            file=sys.stderr,
        )
        show_display = False

    # The words behind "--" are Codex's: one of them can be a prompt.
    end = args.index("--") if "--" in args else len(args)
    install_only = "--install-only" in args[:end]
    receipt_only = "--receipt-only" in args[:end]
    own = {"--install-only", "--receipt-only"}
    args = [a for a in args[:end] if a not in own] + args[end:]

    if receipt_only and not (receipt_out and run_id):
        print(
            "tokenpak: --receipt-only requires --receipt-out and --run-id",
            file=sys.stderr,
        )
        return 2
    if receipt_only and install_only:
        print(
            "tokenpak: --receipt-only cannot be combined with --install-only",
            file=sys.stderr,
        )
        return 2

    # Resolve and expose every path before any selected-home write.  Unknown
    # modes fail closed; a typo must never fall back to shared state.
    from . import session_home

    session_home_api = _cast(_SessionHomeModule, session_home)

    try:
        paths = session_home.select_paths(workspace_dir=Path.cwd())
    except (session_home.InvalidSessionMode, ValueError) as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 2
    _print_session_paths(paths)

    # Only the full shared launch can prove the guard, so no other launch may ignore it.
    guard_required, guard_error = require_guard_env_state(os.environ)
    if guard_required and (receipt_only or paths.mode != session_home.MODE_SHARED):
        launch = "--receipt-only" if receipt_only else f"the {paths.mode} session mode"
        print(
            "tokenpak: Codex was not started. "
            + (
                guard_error
                or f"TOKENPAK_CODEX_REQUIRE_GUARD is set, but {launch} cannot enforce the spend "
                "guard. Use the shared session mode without --receipt-only, or unset the variable."
            ),
            file=sys.stderr,
        )
        return 2

    # This sweep is deliberately before preflight, lease acquisition, and
    # selected-home creation.  It therefore remains reachable after switching
    # to shared/workspace mode and can recover receipt-proven quarantines even
    # when the selected launch later blocks or runs out of storage.
    _run_isolated_retention(
        session_home_api,
        paths,
        phase="pre-launch",
        preserve_home=paths.home,
    )

    if paths.mode == session_home.MODE_SHARED:
        return _launch_shared_per_launch(
            args,
            paths,
            install_only=install_only,
            receipt_only=receipt_only,
            receipt_out=receipt_out,
            run_id=run_id,
            native=native,
            show_display=show_display,
            surface=surface,
        )

    try:
        try:
            lease = session_home.SessionLease.acquire(paths)
        except (OSError, RuntimeError) as exc:
            if not _is_storage_pressure(exc):
                raise
            _run_isolated_retention(
                session_home_api,
                paths,
                phase="storage-pressure",
                preserve_home=paths.home,
                remove_all_orphans=True,
            )
            lease = session_home.SessionLease.acquire(paths)
    except (OSError, RuntimeError) as exc:
        print(f"tokenpak: selected-home setup refused: {exc}", file=sys.stderr)
        if receipt_out and run_id:
            failure_setup = {
                "setup_completed": False,
                "session_mode": paths.mode,
                "codex_home": str(paths.home),
            }
            try:
                _write_accounting_receipt(
                    receipt_out=receipt_out,
                    run_id=run_id,
                    codex_args=args,
                    setup=failure_setup,
                    started_at=utc_now(),
                    start_monotonic=time.monotonic(),
                    exit_code=1,
                    status="blocked",
                    missing_evidence=["selected_home_setup_failed"],
                )
            except (OSError, RuntimeError) as receipt_exc:
                print(
                    f"tokenpak: failed to write accounting receipt: {receipt_exc}",
                    file=sys.stderr,
                )
                return 1
        return 1

    with _survive_hang_up(), _lease_with_post_retention(lease, session_home_api, paths):
        try:
            try:
                lease.assert_home_binding()
                provisioned = session_home.provision(paths, home_fd=lease.home_fd)
                lease.assert_home_binding()
            except (OSError, RuntimeError) as exc:
                if not _is_storage_pressure(exc):
                    raise
                _run_isolated_retention(
                    session_home_api,
                    paths,
                    phase="storage-pressure",
                    preserve_home=paths.home,
                    remove_all_orphans=True,
                )
                lease.assert_home_binding()
                provisioned = session_home.provision(paths, home_fd=lease.home_fd)
                lease.assert_home_binding()
        except (OSError, RuntimeError) as exc:
            print(f"tokenpak: selected-home provisioning refused: {exc}", file=sys.stderr)
            failure_exit = 1
            if receipt_out and run_id:
                provisioning_failure_setup = {
                    "setup_completed": False,
                    "session_mode": paths.mode,
                    "codex_home": str(paths.home),
                }
                try:
                    _write_accounting_receipt(
                        receipt_out=receipt_out,
                        run_id=run_id,
                        codex_args=args,
                        setup=provisioning_failure_setup,
                        started_at=utc_now(),
                        start_monotonic=time.monotonic(),
                        exit_code=failure_exit,
                        status="blocked",
                        missing_evidence=["selected_home_provisioning_failed"],
                    )
                except (OSError, RuntimeError) as receipt_exc:
                    print(
                        f"tokenpak: failed to write accounting receipt: {receipt_exc}",
                        file=sys.stderr,
                    )
                    return 1
            return failure_exit

        if provisioned.seeded:
            print(
                f"tokenpak: safe config seeded ({', '.join(provisioned.seeded)})",
                file=sys.stderr,
            )
        if provisioned.linked_credentials:
            print(
                "tokenpak: credential link installed "
                f"({', '.join(provisioned.linked_credentials)})",
                file=sys.stderr,
            )

        if paths.mode == session_home.MODE_ISOLATED:
            _run_isolated_retention(
                session_home_api,
                paths,
                phase="post-provision",
                preserve_home=paths.home,
            )

        if receipt_only:
            assert receipt_out is not None and run_id is not None
            receipt_setup = _receipt_only_setup_metadata()
            receipt_setup.update({"session_mode": paths.mode, "codex_home": str(paths.home)})
            intended_proxy_base = _endpoint.proxy_base_url()
            env = paths.environment(_vanilla_receipt_env())
            env["TOKENPAK_CODEX_RECEIPT_OUT"] = receipt_out
            env["TOKENPAK_CODEX_RUN_ID"] = run_id
            routed_args, proxy_routed = _with_tokenpak_proxy_route(
                args,
                session_id=run_id,
                env=env,
                config_path=paths.config,
                proxy_base_url=intended_proxy_base,
            )
            receipt_setup["traffic_routing"] = (
                "tokenpak_local_proxy" if proxy_routed else "client_default"
            )
            codex_args = ["codex", *routed_args]
            started_at = utc_now()
            start_monotonic = time.monotonic()
            try:
                lease.assert_home_binding()
                lease.begin_transfer()
                exit_code, usage = _run_codex_process(codex_args, env, on_start=lease.transfer_to)
                status = (
                    "completed"
                    if exit_code == 0
                    else "interrupted"
                    if exit_code == 130
                    else "failed"
                )
            except (OSError, RuntimeError) as exc:
                exit_code = 1
                usage = empty_usage()
                status = "launch_failed"
                print(f"tokenpak: failed to launch codex: {exc}", file=sys.stderr)
            try:
                _write_accounting_receipt(
                    receipt_out=receipt_out,
                    run_id=run_id,
                    codex_args=routed_args,
                    setup=receipt_setup,
                    started_at=started_at,
                    start_monotonic=start_monotonic,
                    exit_code=exit_code,
                    status=status,
                    usage=usage,
                )
            except OSError as exc:
                print(
                    f"tokenpak: failed to write accounting receipt: {exc}",
                    file=sys.stderr,
                )
                return 1
            return exit_code

        config = CompanionConfig.from_env()
        config.profile_overrides()
        config.journal_dir.mkdir(parents=True, exist_ok=True)

        from .rates_snapshot import refresh as refresh_rates

        rates_path = refresh_rates()
        print(f"tokenpak: rates snapshot refreshed ({rates_path})", file=sys.stderr)

        from .mcp_config import _register, get_env_vars

        env_vars = get_env_vars(config)
        lease.assert_home_binding()
        mcp_registered = _register(env_vars=env_vars, codex_home=paths.home)
        lease.assert_home_binding()
        print(
            "tokenpak: MCP server registered"
            if mcp_registered
            else "tokenpak: MCP registration failed (continuing)",
            file=sys.stderr,
        )

        hooks_installed = False
        if config.hooks_enabled:
            from .hooks import _ensure_hooks_feature_enabled, _install_hooks

            lease.assert_home_binding()
            if _ensure_hooks_feature_enabled(codex_home=paths.home):
                hooks_path = _install_hooks(target="global", codex_home=paths.home)
                lease.assert_home_binding()
                hooks_installed = True
                print(f"tokenpak: hooks installed ({hooks_path})", file=sys.stderr)
            else:
                print(
                    "tokenpak: hooks feature could not be enabled",
                    file=sys.stderr,
                )

        from . import agents_md

        lease.assert_home_binding()
        agents_path = agents_md._install_agents_md(target="global", codex_home=paths.home)
        agents_problem = agents_md._problem(agents_path)
        lease.assert_home_binding()
        print(
            f"tokenpak: AGENTS.md has no TokenPak section: {agents_problem} ({agents_path})"
            if agents_problem
            else f"tokenpak: AGENTS.md installed ({agents_path})",
            file=sys.stderr,
        )

        # Only the shared per-launch path leaves ~/.agents/skills alone. This selected
        # home references the skills there, and its doctor requires them.
        from .skills_installer import _configure_skills, install_skills

        installed = install_skills(target_dir=paths.skills_root)
        lease.assert_home_binding()
        configured = _configure_skills(paths.config, skills_root=paths.skills_root)
        lease.assert_home_binding()
        if installed:
            print(
                f"tokenpak: {len(installed)} skills installed and "
                f"{len(configured)} configured ({paths.skills_root})",
                file=sys.stderr,
            )

        setup: dict[str, object] = {
            "setup_completed": True,
            "profile": config.profile,
            "budget_daily_usd": config.budget_daily_usd,
            "session_mode": paths.mode,
            "codex_home": str(paths.home),
            "config_path": str(paths.config),
            "mcp_config_path": str(paths.mcp_config),
            "hooks_path": str(paths.hooks),
            "agents_md_path": str(paths.agents),
            "skills_root": str(paths.skills_root),
            "pid_sentinel_path": str(paths.pid_sentinel),
            "rates_snapshot_refreshed": True,
            "mcp_registered": bool(mcp_registered),
            "hooks_enabled": bool(config.hooks_enabled),
            "hooks_installed": hooks_installed,
            "agents_md_installed": not agents_problem,
            "skills_installed_count": len(installed),
            "skills_configured_count": len(configured),
        }
        budget_phrase = (
            f"budget ${config.budget_daily_usd:.2f}/day"
            if config.budget_daily_usd > 0
            else "no budget cap"
        )
        print(
            f"tokenpak: companion ready for codex ({config.profile}, {budget_phrase})",
            file=sys.stderr,
        )

        if install_only:
            if receipt_out and run_id:
                try:
                    _write_accounting_receipt(
                        receipt_out=receipt_out,
                        run_id=run_id,
                        codex_args=[],
                        setup=setup,
                        started_at=utc_now(),
                        start_monotonic=time.monotonic(),
                        exit_code=0,
                        status="setup_only",
                        missing_evidence=["codex_process_not_launched_install_only"],
                    )
                except OSError as exc:
                    print(
                        f"tokenpak: failed to write accounting receipt: {exc}",
                        file=sys.stderr,
                    )
                    return 1
            print(
                "tokenpak: setup complete — run `tokenpak codex doctor` to verify",
                file=sys.stderr,
            )
            return 0

        env = paths.environment(os.environ.copy())
        env.update(env_vars)
        env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
        session_dir = create_launch_dir(config.run_dir)
        env[session_dir_env] = str(session_dir)
        if receipt_out and run_id:
            env["TOKENPAK_CODEX_RECEIPT_OUT"] = receipt_out
            env["TOKENPAK_CODEX_RUN_ID"] = run_id

        mode, state_warning = _launcher_mode_state()
        if state_warning:
            print(
                "tokenpak WARNING: invalid launcher permission state: "
                f"{state_warning}; using inherit.",
                file=sys.stderr,
            )
        forwarded, mode_flags, skip_reason, effective_mode = _apply_launcher_mode(
            args,
            mode,
            env,
        )
        intended_proxy_base = _endpoint.proxy_base_url(env)
        forwarded, proxy_routed = _with_tokenpak_proxy_route(
            forwarded,
            session_id=run_id or session_dir.name,
            env=env,
            config_path=paths.config,
            proxy_base_url=intended_proxy_base,
        )
        setup["traffic_routing"] = "tokenpak_local_proxy" if proxy_routed else "client_default"
        env["TOKENPAK_FORECAST_PROXY"] = intended_proxy_base + "/v1"
        env["TOKENPAK_FORECAST_ROUTING"] = "proxy" if proxy_routed else "unknown"
        if native and not mcp_registered:
            print(
                "tokenpak: no footer in Codex: the MCP server of TokenPak is not registered there",
                file=sys.stderr,
            )
            native, show_display = False, surface != "native" and bool(os.environ.get("TMUX"))
        if native:
            env[_native_footer.SWITCH] = "1"
            forwarded = [*_native_footer.options(), *forwarded]
            # The footer shows how Codex pays. A route of the user can pay otherwise.
            connection = _native_footer.CONNECTION
            if (
                not env.get(connection, "").strip()
                and _existing_codex_gateway(
                    args,
                    env=env,
                    config_path=paths.config,
                    proxy_base_url=intended_proxy_base,
                )
                is None
            ):
                if way := _native_footer.sign_in(binary="codex", home=paths.home, environ=env):
                    env[connection] = way
        if mcp_registered:
            # These settings must count, whatever the first setup stored for the server.
            forwarded = [
                *_mcp_env.options(
                    args,
                    env,
                    session_dir=session_dir,
                    journal_dir=env.get(_paths.COMPANION_DIR_ENV, "").strip(),
                    profile=config.profile,
                    budget=config.budget_daily_usd,
                ),
                *forwarded,
            ]
        if proxy_routed:
            print(
                "tokenpak: Codex traffic routed through the healthy local TokenPak proxy",
                file=sys.stderr,
            )
        else:
            _log.warning(
                "tokenpak: local proxy unavailable or explicitly overridden; "
                "Codex is using its configured upstream with no spend-guard coverage "
                "for this session"
            )
        banner = _launcher_mode_banner(effective_mode, mode_flags, skip_reason)
        if banner:
            print(banner, file=sys.stderr)
        if (
            display.interactive(forwarded, "codex")
            and config.enabled
            and _titles.title_enabled(env)
            and not _has_terminal_title_override(forwarded)
        ):
            forwarded = ["-c", "tui.terminal_title=[]", *forwarded]
            env["TOKENPAK_CODEX_TITLE_MANAGED"] = "1"
            _titles.write_osc_title(_titles.DEFAULT_CODEX_TITLE)
        codex_args = ["codex", *forwarded]
        started_at = utc_now()
        start_monotonic = time.monotonic()
        writer = None
        panel = None
        try:
            if (native or show_display) and config.enabled:
                try:
                    writer = display.start_writer(env)
                    panel = None if native else display.start_panel(env)
                except OSError:
                    pass
                if panel is None and not native:
                    print(
                        "tokenpak: forecast panel unavailable; use tokenpak status --line --session ID",
                        file=sys.stderr,
                    )
            lease.assert_home_binding()
            lease.begin_transfer()
            exit_code, usage = _run_codex_process(codex_args, env, on_start=lease.transfer_to)
            status = (
                "completed" if exit_code == 0 else "interrupted" if exit_code == 130 else "failed"
            )
        except (OSError, RuntimeError) as exc:
            exit_code = 1
            usage = empty_usage()
            status = "launch_failed"
            print(f"tokenpak: failed to launch codex: {exc}", file=sys.stderr)
        finally:
            display.stop_panel(panel, env)
            display.stop_writer(writer)

        if receipt_out and run_id:
            try:
                _write_accounting_receipt(
                    receipt_out=receipt_out,
                    run_id=run_id,
                    codex_args=forwarded,
                    setup=setup,
                    started_at=started_at,
                    start_monotonic=start_monotonic,
                    exit_code=exit_code,
                    status=status,
                    usage=usage,
                )
            except OSError as exc:
                print(
                    f"tokenpak: failed to write accounting receipt: {exc}",
                    file=sys.stderr,
                )
                return 1
        return exit_code


# The names that a release has. Imports of helpers stay out of the public API.
__all__ = [
    "CompanionConfig",
    "build_receipt",
    "empty_usage",
    "main",
    "merge_usage",
    "usage_from_json_line",
    "utc_now",
    "write_receipt",
]
