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
from itertools import takewhile
from pathlib import Path
from urllib.request import urlopen

from tokenpak import _paths
from tokenpak._python_spawn import python_module_command
from tokenpak.companion import _proxy_endpoint as _endpoint
from tokenpak.companion import _titles
from tokenpak.companion.codex import _mcp_env, _native_footer
from tokenpak.companion.codex import hooks as _hooks
from tokenpak.companion.codex.mcp_config import SERVER_NAME
from tokenpak.companion.codex.session_home import canonical_codex_home
from tokenpak.companion.statusline import launch as _statusline_launch
from tokenpak.core.harness import HookTrustState
from tokenpak.harnesses.codex import (
    _HOOK_EVENTS,
    _find_remote_flags,
    _has_model_route_override,
    _iter_config_overrides,
    _read_session_hook_trust,
    codex_hook_command,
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


def _has_terminal_title_override(args: list[str]) -> bool:
    """Return True if *args* already sets ``tui.terminal_title``."""
    values: list[str] = []
    for index, arg in enumerate(args):
        if arg in {"-c", "--config"} and index + 1 < len(args):
            values.append(args[index + 1])
        elif arg.startswith(("-c=", "--config=")):
            values.append(arg.split("=", 1)[1])
    for value in values:
        key = value.partition("=")[0].strip().strip("\"'")
        if key == "tui.terminal_title":
            return True
    return False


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
        else:
            (overrides if arg.startswith(("-c=", "--config=")) else forwarded).append(arg)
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
    """Explicit helper to replace broken Windows TokenPak hooks. Not called on normal launch."""
    home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else None
    path = _hooks._selected_codex_home(home) / "hooks.json"
    if not _hooks._needs_windows_hook_refresh(path):
        return
    try:
        _hooks._install_hooks(codex_home=home, only_broken=True)
    except OSError as exc:
        print(f"tokenpak: Codex hooks do not work and cannot be repaired: {exc}", file=sys.stderr)
        return
    print(
        f"tokenpak: Windows could not start the TokenPak hooks in {path}. They are repaired now. "
        "Codex asks you once to trust them (/hooks).",
        file=sys.stderr,
    )


def _warn_stale_hooks(env: Mapping[str, str]) -> None:
    """Read-only warning when CODEX_HOME/hooks.json has stale Windows bash hooks."""
    home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else None
    path = _hooks._selected_codex_home(home) / "hooks.json"
    if not _hooks._needs_windows_hook_refresh(path):
        return
    print(
        f"tokenpak: stale Windows bash hooks detected in {path}; leaving CODEX_HOME unchanged. "
        "Run `tokenpak doctor --fix` to repair them, then approve once in Codex /hooks.",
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
    if surface == "off" or env.get("TOKENPAK_COMPANION_ENABLED", "1").strip().lower() in _OFF:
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
        home_chosen = bool(env.get("TOKENPAK_HOME", "").strip())
        home = Path(env["TOKENPAK_HOME"]) if home_chosen else _paths.home()
        env["TOKENPAK_HOME"] = str(home)
        env["PYTHONUTF8"] = "1"
        # The same resolution every TokenPak launcher uses, read from this
        # launch's environment (caller plus local profile).
        base_url = _endpoint.proxy_base_url(env)
        port = _endpoint.proxy_port(env)
        timeout = _endpoint.probe_timeout(_DEFAULT_PROBE_TIMEOUT_S, env)

        def answered() -> bool:
            with urlopen(base_url + "/health", timeout=timeout) as response:
                health = json.load(response)
            return _endpoint.health_is_live(health)

        def healthy() -> bool:
            # Bounded in wall-clock time, not only per network operation.
            return bool(_endpoint.bounded_call(answered, timeout))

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
        env[ENV] = str(directory)
        env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
        overrides, forwarded = split_overrides(args)
        remote_flags = _find_remote_flags(overrides) + _find_remote_flags(forwarded)
        if remote_flags:
            raise ValueError(
                f"Codex remote attachment flag ({remote_flags[0]}) is refused for local "
                "TokenPak launches."
            )
        codex_home = Path(env.get("CODEX_HOME") or canonical_codex_home())
        interactive = _statusline_launch.interactive(args, "codex")
        require_guard = env.get("TOKENPAK_CODEX_REQUIRE_GUARD", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if (
            not interactive
            and require_guard
            and _read_session_hook_trust(codex_home) != HookTrustState.APPROVED
        ):
            raise RuntimeError(
                "Codex session hooks are not yet approved in /hooks; refusing headless "
                "guard-required launch before the first request."
            )
        route: list[str] = []
        if "--no-daemon" not in overrides and "--no-daemon" not in forwarded:
            route.append("--no-daemon")
        if not _has_model_route_override(overrides):
            route.extend(["-c", f"model_provider={json.dumps(MODEL_PROVIDER)}"])
            provider = f"model_providers.{MODEL_PROVIDER}"
            settings = {
                f"{provider}.name": "TokenPak local proxy",
                f"{provider}.base_url": base_url + "/v1",
                f"{provider}.wire_api": "responses",
                f"{provider}.requires_openai_auth": True,
                f"{provider}.supports_websockets": False,
            }
            for key, value in settings.items():
                route.extend(["-c", f"{key}={json.dumps(value)}"])
        env["TOKENPAK_FORECAST_ROUTING"] = "proxy"
        env["TOKENPAK_CODEX_LAUNCH_MODE"] = "per_launch"
        hooks_enabled = (
            env.get("TOKENPAK_COMPANION_ENABLED", "1").strip().lower() not in _OFF
            and env.get("TOKENPAK_COMPANION_HOOKS_ENABLED", "1").strip().lower() not in _OFF
            and "--ignore-user-config" not in takewhile(lambda a: a != "--", forwarded)
        )
        if hooks_enabled:
            override_keys = {k for k, _ in _iter_config_overrides(overrides)}
            if "features.codex_hooks" not in override_keys:
                route.extend(["-c", "features.codex_hooks=true"])
            for event in _HOOK_EVENTS:
                if f"hooks.{event}" in override_keys:
                    continue
                cmd = codex_hook_command(event, windows=True)
                route.extend(
                    [
                        "-c",
                        f'hooks.{event}=[{{hooks=[{{type="command",command={json.dumps(cmd, ensure_ascii=False)}}}]}}]',
                    ]
                )
            env["TOKENPAK_CODEX_RULES_VIA_HOOK"] = "1"
        else:
            env.pop("TOKENPAK_CODEX_RULES_VIA_HOOK", None)
        registered = _has_mcp_server(binary, overrides, env)
        if interactive and _codex_draws_footer(args, surface, binary, env, registered=registered):
            route += _native_footer.options()
            env[_native_footer.SWITCH] = "1"
            # The footer shows how Codex pays: with a ChatGPT sign-in or an API key.
            if not env.get(_native_footer.CONNECTION, "").strip():
                if way := _native_footer.sign_in(binary=binary, home=codex_home, environ=env):
                    env[_native_footer.CONNECTION] = way
        if registered:
            route += _mcp_env.options(
                args,
                env if home_chosen else {**env, "TOKENPAK_HOME": ""},
                session_dir=directory,
                journal_dir=journal,
                profile=env.get("TOKENPAK_COMPANION_PROFILE", ""),
                budget=env.get("TOKENPAK_COMPANION_BUDGET", ""),
            )
        if (
            interactive
            and _titles.title_enabled(env)
            and not _has_terminal_title_override(overrides)
        ):
            route.extend(["-c", "tui.terminal_title=[]"])
            env["TOKENPAK_CODEX_TITLE_MANAGED"] = "1"
            _titles.write_osc_title(_titles.DEFAULT_CODEX_TITLE)
        _warn_stale_hooks(env)
        # No approval, sandbox, or hook-trust bypass flags are added.
        return subprocess.call([binary, *overrides, *route, *forwarded], env=env)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
