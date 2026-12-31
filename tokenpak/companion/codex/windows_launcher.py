# SPDX-License-Identifier: Apache-2.0
"""Launch an already-provisioned native Windows Codex companion session.

Uses the user's existing Codex home and permissions. Does not provision or
pretend to support the POSIX-only isolated-home lease/retention implementation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.request import urlopen

from tokenpak import _paths
from tokenpak._codex_hook_cmd import require_guard_env_state
from tokenpak._python_spawn import python_module_command
from tokenpak.companion import _proxy_endpoint as _endpoint
from tokenpak.companion import _titles
from tokenpak.companion.codex import _mcp_env, _native_footer, _private_homes
from tokenpak.companion.codex import hooks as _hooks
from tokenpak.companion.codex.launcher import _existing_codex_gateway, _uninstall_is_running
from tokenpak.companion.codex.mcp_config import SERVER_NAME
from tokenpak.companion.codex.session_home import PID_SENTINEL_NAME, canonical_codex_home
from tokenpak.companion.statusline import launch as _statusline_launch
from tokenpak.core.harness import HookTrustState
from tokenpak.core.runtime import _launch_lease
from tokenpak.harnesses._common import has_no_url_secret
from tokenpak.harnesses.codex import (
    _HOOK_EVENTS,
    _agents_md_has_tokenpak_section,
    _codex_hook_override_value,
    _env_enabled,
    _existing_valid_global_tokenpak_hooks,
    _extract_codex_cwd,
    _find_remote_flags,
    _guard_bypass_argv_reasons,
    _has_flag_before_separator,
    _iter_config_overrides,
    _read_session_hook_trust,
    find_blocking_manual_global_tokenpak_hooks,
    find_broken_global_tokenpak_hooks,
    repair_stale_codex_hooks,
)
from tokenpak.status.binding import ENV, create_launch_dir

__all__: list[str] = []

# Name of the model provider this launcher defines for each session through
# ``-c`` overrides; it routes Codex to the local TokenPak proxy.
MODEL_PROVIDER = "tokenpak_local"
# Seconds one proxy health probe may take, unless
# TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS sets another value at launch.
_DEFAULT_PROBE_TIMEOUT_S = 3.0
_OFF = ("0", "false", "no", "off")
_MCP_SERVER_MODULE = "tokenpak.companion.mcp.server"


def _has_terminal_title_override(args: list[str]) -> bool:
    """Return True if *args* already sets ``tui.terminal_title``."""
    return any(key == "tui.terminal_title" for key, _ in _iter_config_overrides(args))


def split_overrides(args: list[str]) -> tuple[list[str], list[str]]:
    overrides, forwarded = [], []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            forwarded.extend(args[index:])
            break
        if arg in {"-c", "--config"}:
            if index + 1 >= len(args):
                raise ValueError(f"{arg} requires a value")
            overrides.extend([arg, args[index + 1]])
            index += 2
        elif arg.startswith(("-c=", "--config=")) or (arg.startswith("-c") and len(arg) > 2):
            overrides.append(arg)
            index += 1
        else:
            forwarded.append(arg)
            index += 1
    return overrides, forwarded


def codex_binary(environ: Mapping[str, str] | None = None) -> str:
    binary = _hooks._native_codex(environ)
    if binary:
        return binary
    raise FileNotFoundError(
        "Native codex.exe not found; set TOKENPAK_CODEX_BINARY to its absolute path"
    )


def launch_environment() -> dict[str, str]:
    """Return the child environment, including the local path profile."""
    env = os.environ.copy()
    # The installed local profile is data, not executable code, and contains
    # only the explicitly configured path/profile variables.
    environment_file = _paths.home() / "windows-env.json"
    if environment_file.is_file():
        values = json.loads(environment_file.read_text(encoding="utf-8"))
        allowed = {"PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "TIKTOKEN_CACHE_DIR", "TEMP", "TMP"}
        for key, value in values.items():
            if isinstance(value, str) and (key.startswith("TOKENPAK_") or key in allowed):
                env[key] = value
    return env


def _repair_hooks(env: Mapping[str, str]) -> None:
    """Explicit helper to replace broken Windows TokenPak hooks. Not called on normal launch.

    Delegates to :func:`repair_stale_codex_hooks` for surgical byte-preserving repair,
    symlink refusal, pre-write backup, and concurrent-edit snapshot checks. Leaves
    relative paths with unknown launch cwd untouched (``cwd=None``).
    """
    home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else None
    repaired_n, path, err = repair_stale_codex_hooks(home, env=env, cwd=None, windows=True)
    if err:
        print(f"tokenpak: Codex hooks do not work and cannot be repaired: {err}", file=sys.stderr)
        return
    if repaired_n > 0:
        print(
            f"tokenpak: Windows could not start {repaired_n} TokenPak hook(s) in {path}. "
            "They are repaired now. Codex asks you once to trust them (/hooks).",
            file=sys.stderr,
        )


def _warn_stale_hooks(env: Mapping[str, str]) -> None:
    """Read-only warning when CODEX_HOME/hooks.json has actionable or blocking TokenPak faults."""
    home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else None
    path = _hooks._selected_codex_home(home) / "hooks.json"
    if _hooks._needs_windows_hook_refresh(
        path, env=env, cwd=None
    ) or find_broken_global_tokenpak_hooks(path, windows=True, env=env, cwd=None):
        print(
            f"tokenpak: broken global TokenPak hooks detected in {path}; leaving CODEX_HOME unchanged. "
            "Run `tokenpak doctor --fix` to repair them, then approve once in Codex /hooks.",
            file=sys.stderr,
        )
    blocking_manual = find_blocking_manual_global_tokenpak_hooks(
        path, windows=True, env=env, cwd=None
    )
    if blocking_manual:
        print(
            f"tokenpak: {len(blocking_manual)} blocking synchronous TokenPak hook(s) "
            f"(onFailure='block') in {path} cannot start and require manual cleanup "
            "(edit hooks.json manually; automatic repair cannot safely modify unmanaged "
            "event handlers or retained slots without shifting neighboring user hook indices).",
            file=sys.stderr,
        )


def _has_mcp_server(binary: str, overrides: list[str], env: Mapping[str, str]) -> bool:
    """Whether Codex knows TokenPak's MCP server. If it gives no answer, it probably does."""
    command = [binary, *overrides, "mcp", "get", SERVER_NAME]
    try:
        # No pipe: after the time limit, Windows would wait for each program that holds it.
        found = subprocess.run(
            command,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return found.returncode != 1


def _codex_draws_footer(
    args: list[str], surface: str, binary: str, env: Mapping[str, str], *, registered: bool
) -> bool:
    """Whether this Codex can show the footer itself. Windows has no other one for it."""
    if surface == "off" or not _env_enabled(env, "TOKENPAK_COMPANION_ENABLED", default=True):
        return False
    asked = surface == "native"
    if surface == "tmux":
        problem = "a tmux panel needs Linux or macOS"
    elif not registered:
        problem = "the MCP server of TokenPak is not registered in Codex"
    else:
        home = Path(env.get("CODEX_HOME") or canonical_codex_home())
        problem = _native_footer.problem(args, binary=binary, home=home, environ=env, asked=asked)
    if problem and (asked or surface == "tmux"):
        print(f"tokenpak: no footer in Codex: {problem}", file=sys.stderr)
    return not problem


def _run_codex(command: list[str], *, env: dict[str, str], folder: Path) -> int:
    """Like ``subprocess.call``, and the note in *folder* also names the started Codex."""
    with subprocess.Popen(command, env=env) as codex:
        try:
            _launch_lease.add_client(folder, codex.pid)
            return codex.wait()
        except BaseException:
            codex.kill()
            raise


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        # Resolve the profile before discovery so a profile-only
        # TOKENPAK_CODEX_BINARY can locate a custom installation.
        env = launch_environment()
        args, surface = _statusline_launch.options(args, "codex", env)
        binary = codex_binary(env)
        if args in (["--version"], ["-V"], ["--help"], ["-h"]):
            return subprocess.call([binary, *args])
        # The local profile can also name a mode. This launcher has only the user's own home.
        if refusal := _private_homes.refusal(env.get(_private_homes.ENV_SESSION_MODE, "")):
            print(f"tokenpak: Codex was not started. {refusal}", file=sys.stderr)
            return 2
        home_chosen = bool(env.get("TOKENPAK_HOME", "").strip())
        home = Path(env["TOKENPAK_HOME"]) if home_chosen else _paths.home()
        env["TOKENPAK_HOME"] = str(home)
        env["PYTHONUTF8"] = "1"
        # The same resolution every TokenPak launcher uses, read from this
        # launch's environment (caller plus local profile).
        base_url = _endpoint.proxy_base_url(env)
        port = _endpoint.proxy_port(env)
        if not has_no_url_secret(base_url):
            raise ValueError(
                "Proxy URL must be a plain http(s)://host[:port][/path] URL without "
                "embedded credentials, query parameters, or fragments."
            )
        timeout = _endpoint.probe_timeout(_DEFAULT_PROBE_TIMEOUT_S, env)

        def answered() -> bool:
            with urlopen(base_url + "/health", timeout=timeout) as response:
                health = json.load(response)
            return _endpoint.health_is_live(health)

        def healthy() -> bool:
            # Bounded in wall-clock time, not only per network operation.
            return bool(_endpoint.bounded_call(answered, timeout))

        overrides, forwarded = split_overrides(args)
        codex_home = Path(env.get("CODEX_HOME") or canonical_codex_home())
        existing_gateway = _existing_codex_gateway(
            args,
            env=env,
            config_path=codex_home / "config.toml",
            proxy_base_url=base_url,
        )
        if existing_gateway is None:
            if not healthy():
                executable, *start = python_module_command("tokenpak")
                started = subprocess.call(
                    [executable, "-X", "utf8", *start, "start", "--port", str(port)],
                    env=env,
                    cwd=home,
                )
                if started or not healthy():
                    raise RuntimeError("TokenPak proxy did not become healthy")
        journal = env.get("TOKENPAK_COMPANION_JOURNAL_DIR", "").strip()
        directory = create_launch_dir((Path(journal) if journal else home / "companion") / "run")
        # An uninstall finds this launch by the note. The hooks are read only after both lines.
        _launch_lease.hold(directory, codex_home=codex_home)
        if _uninstall_is_running(codex_home / PID_SENTINEL_NAME):
            return 1
        env[ENV] = str(directory)
        env["TOKENPAK_SESSION_DIR"] = str(directory)
        env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
        remote_flags = _find_remote_flags(args)
        if remote_flags:
            raise ValueError(
                f"Codex remote attachment flag ({remote_flags[0]}) is refused for local "
                "TokenPak launches."
            )
        interactive = _statusline_launch.interactive(args, "codex")
        ignore_user_config = _has_flag_before_separator(args, "--ignore-user-config")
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
        effective_cwd = _extract_codex_cwd(args, base_cwd=Path.cwd())
        proxy_routed = existing_gateway is None
        require_guard, guard_env_err = require_guard_env_state(env)
        if guard_env_err is not None:
            raise RuntimeError(guard_env_err)
        if require_guard:
            if not hooks_enabled:
                raise RuntimeError(
                    "Spend guard is required, but Codex companion hooks are disabled "
                    "(check TOKENPAK_COMPANION_HOOKS, TOKENPAK_COMPANION_ENABLED, and "
                    "--ignore-user-config)."
                )
            guard_argv_reasons = _guard_bypass_argv_reasons(
                args,
                codex_home=codex_home,
                ignore_user_config=ignore_user_config,
            )
            if guard_argv_reasons:
                raise RuntimeError("; ".join(guard_argv_reasons))
            if not proxy_routed:
                raise RuntimeError(
                    "Spend guard is required, but no healthy TokenPak proxy route is active "
                    "for this launch."
                )
            if (
                not interactive
                and _read_session_hook_trust(
                    codex_home,
                    windows=True,
                    ignore_user_config=ignore_user_config,
                    env=env,
                    cwd=effective_cwd,
                )
                != HookTrustState.APPROVED
            ):
                raise RuntimeError(
                    "Codex session hooks are not yet approved in /hooks; refusing headless "
                    "guard-required launch before the first request."
                )
        route: list[str] = []
        if not _has_flag_before_separator(args, "--no-daemon"):
            route.append("--no-daemon")
        if proxy_routed:
            route.extend(["-c", f"model_provider={json.dumps(MODEL_PROVIDER, ensure_ascii=False)}"])
            provider = f"model_providers.{MODEL_PROVIDER}"
            settings = {
                f"{provider}.name": "TokenPak local proxy",
                f"{provider}.base_url": base_url + "/v1",
                f"{provider}.wire_api": "responses",
                f"{provider}.requires_openai_auth": True,
                f"{provider}.supports_websockets": False,
            }
            for key, value in settings.items():
                route.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
        else:
            print(
                f"tokenpak: existing Codex gateway in {existing_gateway} was kept; "
                "TokenPak did not override the model route.",
                file=sys.stderr,
            )
        env["TOKENPAK_FORECAST_ROUTING"] = "proxy" if proxy_routed else "unknown"
        env["TOKENPAK_CODEX_LAUNCH_MODE"] = "per_launch"
        override_keys = {k for k, _ in _iter_config_overrides(args)}
        existing_global_hooks = (
            {}
            if ignore_user_config
            else _existing_valid_global_tokenpak_hooks(
                codex_home,
                is_windows=True,
                env=env,
                cwd=effective_cwd,
            )
        )
        if hooks_enabled:
            if "features.codex_hooks" not in override_keys:
                route.extend(["-c", "features.codex_hooks=true"])
            if "features.hooks" not in override_keys:
                route.extend(["-c", "features.hooks=true"])
            for event in _HOOK_EVENTS:
                if f"hooks.{event}" in override_keys or event in existing_global_hooks:
                    continue
                route.extend(
                    [
                        "-c",
                        f"hooks.{event}={_codex_hook_override_value(event, windows=True)}",
                    ]
                )
            if ignore_user_config or not _agents_md_has_tokenpak_section(codex_home):
                env["TOKENPAK_CODEX_RULES_VIA_HOOK"] = "1"
            else:
                env.pop("TOKENPAK_CODEX_RULES_VIA_HOOK", None)
        else:
            env.pop("TOKENPAK_CODEX_RULES_VIA_HOOK", None)
        registered = _has_mcp_server(binary, overrides, env)
        if interactive and _codex_draws_footer(args, surface, binary, env, registered=registered):
            route += _native_footer.options()
            env[_native_footer.SWITCH] = "1"
            # The footer shows how Codex pays: with a ChatGPT sign-in or an API key.
            if existing_gateway is None and not env.get(_native_footer.CONNECTION, "").strip():
                if way := _native_footer.sign_in(binary=binary, home=codex_home, environ=env):
                    env[_native_footer.CONNECTION] = way
        if mcp_enabled:
            if not registered:
                mcp_prefix = f"mcp_servers.{SERVER_NAME}"
                mcp_cmd = python_module_command(_MCP_SERVER_MODULE)
                if f"{mcp_prefix}.command" not in override_keys:
                    route.extend(
                        [
                            "-c",
                            f"{mcp_prefix}.command={json.dumps(mcp_cmd[0], ensure_ascii=False)}",
                        ]
                    )
                if f"{mcp_prefix}.args" not in override_keys:
                    route.extend(
                        [
                            "-c",
                            f"{mcp_prefix}.args={json.dumps(mcp_cmd[1:], ensure_ascii=False)}",
                        ]
                    )
            route += _mcp_env.options(
                args,
                env if home_chosen else {**env, "TOKENPAK_HOME": ""},
                session_dir=directory,
                journal_dir=journal,
                profile=env.get("TOKENPAK_COMPANION_PROFILE", ""),
                budget=env.get("TOKENPAK_COMPANION_BUDGET", ""),
            )
        if interactive and _titles.title_enabled(env) and not _has_terminal_title_override(args):
            route.extend(["-c", "tui.terminal_title=[]"])
            env["TOKENPAK_CODEX_TITLE_MANAGED"] = "1"
            _titles.write_osc_title(_titles.DEFAULT_CODEX_TITLE)
        _warn_stale_hooks(env)
        # No approval, sandbox, or hook-trust bypass flags are added.
        command = [binary, *overrides, *route, *forwarded]
        return _run_codex(command, env=env, folder=directory)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
