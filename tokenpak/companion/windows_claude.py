# SPDX-License-Identifier: Apache-2.0
"""Native Windows support for the existing Claude companion launcher."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

from tokenpak import _paths
from tokenpak._python_spawn import python_module_command
from tokenpak.companion import _proxy_endpoint as _endpoint
from tokenpak.companion.config import CompanionConfig

__all__: list[str] = []

_PROMPT_MODULE = "tokenpak.companion.hooks.pre_send"
_NATIVE_MODULE = "tokenpak.companion.hooks.windows_native"
# Seconds one proxy health probe may take, unless
# TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS sets another value at launch.
_DEFAULT_PROBE_TIMEOUT_S = 3.0


def prepare_environment() -> None:
    """Load the local path profile, preserving caller-selected companion options."""
    profile = _paths.home() / "windows-env.json"
    if profile.is_file():
        values = json.loads(profile.read_text(encoding="utf-8"))
        allowed = {"PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "TIKTOKEN_CACHE_DIR", "TEMP", "TMP"}
        for key, value in values.items():
            if isinstance(value, str) and (key.startswith("TOKENPAK_") or key in allowed):
                os.environ.setdefault(key, value)
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("ENABLE_TOOL_SEARCH", "true")
    # Pin the address every TokenPak launcher resolves (a configured URL
    # wins, normalized), so the hooks, MCP server and status line started
    # under this session use the same proxy. A kept gateway gets no pin, which
    # the launcher would take for a proxy that the caller selected.
    if not os.environ.get(_endpoint.PROXY_URL_ENV, "").strip() and os.environ.get(
        "ANTHROPIC_BASE_URL"
    ):
        return
    os.environ[_endpoint.PROXY_URL_ENV] = _endpoint.proxy_base_url()


def native_hook(action: str) -> dict:
    # Claude's exec-form args avoid Git Bash/PowerShell quoting and WSL bash.exe.
    module = _PROMPT_MODULE if action == "prompt" else _NATIVE_MODULE
    executable, *start = python_module_command(module)
    args = ["-X", "utf8", *start]
    if action != "prompt":
        args.append(action)
    return {"type": "command", "command": executable, "args": args, "timeout": 10}


def _owned_native_hook(hook: dict) -> bool:
    """True for an exec-form hook this module generated on an earlier merge."""
    args = hook.get("args")
    if hook.get("type") != "command" or not isinstance(args, list):
        return False
    starts = [
        python_module_command(module, version_info=version)[-2:]
        for module in (_PROMPT_MODULE, _NATIVE_MODULE)
        for version in ((3, 10), (3, 11))
    ]
    return any(args[index : index + 2] in starts for index in range(len(args) - 1))


def status_command() -> str:
    # statusLine lacks exec-form args. Encode a constant PowerShell invocation
    # so an enclosing Git Bash cannot reinterpret Windows paths or punctuation.
    command = python_module_command(_NATIVE_MODULE)
    command[1:1] = ["-X", "utf8"]
    quoted = " ".join("'" + part.replace("'", "''") + "'" for part in [*command, "status"])
    script = (
        "$OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
        f"$input | & {quoted}; exit $LASTEXITCODE"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return "powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand " + encoded


_DEFAULT_STATUS_REFRESH_SECONDS = 5


def _status_refresh_interval() -> int:
    raw = (os.environ.get("TOKENPAK_STATUS_REFRESH_SECONDS") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            parsed = int(raw)
            if 1 <= parsed <= 300:
                return parsed
    return _DEFAULT_STATUS_REFRESH_SECONDS


def configure_native_settings(
    settings: dict,
    config: CompanionConfig,
    run_dir: Path | None,
    *,
    status_line: bool,
    replaced_commands: set,
) -> None:
    hooks = settings.setdefault("hooks", {})
    # Drop the POSIX shell hooks this overlay replaces and any native hooks a
    # previous merge generated, so repeated merges produce identical settings.
    # User-defined hooks, including custom clear-title hooks, are preserved.
    for entries in hooks.values():
        for entry in entries:
            entry["hooks"] = [
                h
                for h in entry.get("hooks", [])
                if not (
                    h.get("type") == "command"
                    and h.get("command") in replaced_commands
                    and "args" not in h
                )
                and not _owned_native_hook(h)
            ]
    if config.hooks_enabled:
        from tokenpak.companion.launcher import cost_events

        for event in cost_events(config):
            hooks.setdefault(event, []).append({"hooks": [native_hook("prompt")]})
        if run_dir is not None:
            hooks.setdefault("SessionStart", []).append({"hooks": [native_hook("bind")]})
            hooks["SessionStart"].append({"matcher": "compact", "hooks": [native_hook("compact")]})
        # Title restoration remains cosmetic; preserve any pre-existing custom title.
        if not any(
            e.get("hooks") for e in hooks.get("SessionStart", []) if e.get("matcher") == "clear"
        ):
            hooks.setdefault("SessionStart", []).append(
                {"matcher": "clear", "hooks": [native_hook("title")]}
            )
    settings["hooks"] = {
        event: [e for e in entries if e.get("hooks")] for event, entries in hooks.items()
    }
    if status_line:
        settings["statusLine"] = {
            "type": "command",
            "command": status_command(),
            "refreshInterval": _status_refresh_interval(),
        }


def main() -> int:
    prepare_environment()
    args = sys.argv[1:]
    if args not in (["--help"], ["-h"], ["--version"], ["-v"]):
        url = _endpoint.proxy_base_url()
        timeout = _endpoint.probe_timeout(_DEFAULT_PROBE_TIMEOUT_S)
        try:
            port = _endpoint.proxy_port()
        except ValueError as exc:
            print(f"tokenpak: {exc}", file=sys.stderr)
            return 1

        def answered() -> bool:
            with urlopen(url + "/health", timeout=timeout) as response:
                data = json.load(response)
            return _endpoint.health_is_live(data)

        def healthy() -> bool:
            # Bounded in wall-clock time, not only per network operation.
            return bool(_endpoint.bounded_call(answered, timeout))

        if not healthy():
            executable, *start = python_module_command("tokenpak")
            result = subprocess.call(
                [executable, "-X", "utf8", *start, "start", "--port", str(port)],
                cwd=_paths.home(),
            )
            if result or not healthy():
                print("tokenpak: local proxy did not become healthy", file=sys.stderr)
                return 1
    from tokenpak.companion.launcher import main as launch

    return launch(args)


if __name__ == "__main__":
    raise SystemExit(main())
