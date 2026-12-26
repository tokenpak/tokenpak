# SPDX-License-Identifier: Apache-2.0
"""Unified launcher for ``tokenpak gemini`` (Antigravity ``agy`` and Gemini CLI ``gemini``).

What it does:
    1. Resolves the target client: ``--client antigravity|agy|gemini|gemini-cli|auto``
       (or ``TOKENPAK_GEMINI_CLIENT``). Under ``auto`` (default), Antigravity
       (``agy``) takes priority over Gemini CLI (``gemini``) when both are installed.
    2. Verifies the required client binary exists BEFORE creating any files.
    3. Probes the local TokenPak proxy within a bounded wall-clock timeout.
    4. Provisions companion state idempotently:
       - MCP server registration (``~/.gemini/config/mcp_config.json`` for
         Antigravity, ``~/.gemini/settings.json`` for Gemini CLI)
       - Lifecycle hooks (``~/.gemini/config/hooks.json`` for Antigravity,
         ``~/.gemini/settings.json`` for Gemini CLI)
       - Shared rules section in ``~/.gemini/GEMINI.md``
       - Bundled TokenPak companion skills
    5. Routes Gemini CLI API traffic through ``GOOGLE_GEMINI_BASE_URL`` when the
       local proxy is healthy and the user has not already set a custom base URL.
    6. Spawns the resolved CLI binary with *args* forwarded verbatim. TokenPak
       flags (``--client``, ``--budget``, ``--install-only``) are parsed by the
       ``tokenpak gemini`` command line before the ``--`` separator only; this
       module never reads TokenPak flags out of the native arguments.

Configured URLs are shown only through :func:`._redact.redact_url`, because a
gateway URL can carry a credential. The child process still gets the value.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from tokenpak import __version__ as _TOKENPAK_VERSION
from tokenpak.status.binding import ENV as SESSION_DIR_ENV
from tokenpak.status.binding import create_launch_dir

from .. import _proxy_endpoint as _endpoint
from .. import _titles
from .._formatting_compat import safe_stderr_line
from ..config import CompanionConfig
from . import _statusline as _agy_statusline
from . import hooks as _hooks
from ._redact import redact_url
from .clients import (
    CLIENT_ANTIGRAVITY,
    CLIENT_BINARIES,
    CLIENT_GEMINI,
    CLIENT_LABELS,
    _antigravity_cli_settings_path,
    find_antigravity_app,
    find_client_binary,
    resolve_launch_client,
    resolve_paths,
    resolve_target_clients,
)
from .gemini_md import gemini_md_state, install_gemini_md
from .mcp_config import build_mcp_env, register_mcp_status
from .skills import install_client_skills

__all__ = ["main", "provision_client"]

# Mirrored from tokenpak.cli.exit_codes to preserve entrypoint-sibling independence.
_EXIT_USAGE = 2
_EXIT_MISSING_PREREQUISITE = 4
_EXIT_CORRUPT_STATE = 8

_DEFAULT_PROBE_TIMEOUT_S = 0.5

_IS_WINDOWS = os.name == "nt"

# A ``.cmd`` or ``.bat`` client (npm installs ``gemini.cmd``) runs through
# cmd.exe, which reads these characters in its command line even where
# ``subprocess`` quotes an argument: ``%`` expands variables inside quotes,
# ``"`` ends a quoted argument, and ``&``, ``|``, ``<``, ``>``, ``^`` and the
# parentheses act outside quotes. No quoting passes them through unchanged.
_CMD_SPECIAL = frozenset('"%!^&|<>()\r\n\x00')


def _cmd_shell_refusal(binary: str, forwarded: list[str]) -> str | None:
    """Why *forwarded* cannot reach a batch-file client unchanged, or ``None``."""
    if not _IS_WINDOWS or Path(binary).suffix.lower() not in (".cmd", ".bat"):
        return None
    found = sorted({ch for arg in forwarded for ch in arg if ch in _CMD_SPECIAL})
    if not found:
        return None
    shown = " ".join(ascii(ch) for ch in found)
    return (
        f"tokenpak gemini: {Path(binary).name} runs through cmd.exe, which would change "
        f"arguments holding {shown} or run part of them as commands; nothing was set up "
        "or launched. Pass such text another way (for example in a file), or run the "
        "client directly."
    )


def _local_proxy_is_healthy(
    environ: Mapping[str, str] | None = None,
    *,
    timeout_seconds: float | None = None,
) -> bool:
    """Return True if the local TokenPak proxy answers ``/health`` within a wall-clock bound."""
    timeout = (
        _endpoint.probe_timeout(_DEFAULT_PROBE_TIMEOUT_S, environ)
        if timeout_seconds is None
        else timeout_seconds
    )
    health_url = _endpoint.proxy_base_url(environ) + "/health"
    if not health_url.startswith(("http://", "https://")):
        return False

    def answered() -> bool:
        with urlopen(health_url, timeout=timeout) as response:  # nosec B310
            if response.status != 200:
                return False
            payload = json.loads(response.read(64 * 1024))
        return isinstance(payload, dict) and payload.get("status") in {
            "ok",
            "healthy",
            "degraded",
        }

    return bool(_endpoint.bounded_call(answered, timeout))


def _extract_settings_flag_values(forwarded: list[str]) -> list[str]:
    """Return values passed to ``--settings`` before ``--``."""
    values: list[str] = []
    idx = 0
    while idx < len(forwarded):
        token = forwarded[idx]
        if token == "--":
            break
        if token == "--settings" and idx + 1 < len(forwarded):
            values.append(forwarded[idx + 1])
            idx += 2
            continue
        if token.startswith("--settings="):
            values.append(token.split("=", 1)[1])
            idx += 1
            continue
        idx += 1
    return values


def _read_settings_json(raw: str) -> dict[str, Any] | None:
    """Parse an Antigravity ``--settings`` value (inline JSON object or file path)."""
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        if stripped.startswith("{"):
            parsed = json.loads(stripped)
        else:
            path = Path(stripped).expanduser()
            if not path.is_file():
                return None
            parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _antigravity_model_provider(
    forwarded: list[str],
    environ: Mapping[str, str],
) -> str:
    """Resolve effective ``modelProvider`` for an Antigravity CLI launch."""
    for raw in reversed(_extract_settings_flag_values(forwarded)):
        parsed = _read_settings_json(raw)
        if parsed is not None and "modelProvider" in parsed:
            provider = parsed.get("modelProvider")
            return provider.strip().lower() if isinstance(provider, str) else ""

    settings_path = _antigravity_cli_settings_path(environ)
    if settings_path.is_file():
        parsed = _read_settings_json(str(settings_path))
        if parsed is not None:
            provider = parsed.get("modelProvider")
            if isinstance(provider, str):
                return provider.strip().lower()
    return ""


def _antigravity_uses_gemini_api(
    forwarded: list[str],
    environ: Mapping[str, str],
) -> bool:
    """Return True when ``agy`` is configured for direct Gemini API key mode."""
    if not (environ.get("GEMINI_API_KEY") or "").strip():
        return False
    return _antigravity_model_provider(forwarded, environ) == "gemini"


def _existing_gemini_gateway(
    environ: Mapping[str, str],
    settings_path: Path,
) -> tuple[str | None, str | None]:
    """Return ``(inherited_env_url, source)`` if a Gemini gateway is already configured."""
    for env_key in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE"):
        value = (environ.get(env_key) or "").strip()
        if value:
            return value, env_key
    if not settings_path.is_file():
        return None, None
    try:
        data = json.loads(settings_path.read_bytes())
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "Gemini settings.json"
    if not isinstance(data, dict):
        return None, "Gemini settings.json"
    for key in ("apiBaseUrl", "baseUrl", "proxy"):
        if data.get(key) not in (None, ""):
            return None, "Gemini settings.json"
    settings_env = data.get("env")
    if isinstance(settings_env, dict):
        for key in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE"):
            if settings_env.get(key) not in (None, ""):
                return None, "Gemini settings.json"
    return None, None


def _print_banner(
    *,
    client: str,
    config: CompanionConfig,
    proxy_url: str,
    proxy_healthy: bool,
    inherited_base_url: str | None,
    uses_gemini_base_url: bool | None = None,
    existing_gateway_source: str | None = None,
) -> None:
    """Print a concise, legacy-encoding-safe startup banner to stderr."""
    label = CLIENT_LABELS.get(client, client)
    shown_proxy = redact_url(proxy_url)
    mode = config.profile.capitalize()
    budget = f"${config.budget_daily_usd:.2f}/day" if config.budget_daily_usd > 0 else "Unlimited"
    routes_gemini_api = (
        (client == CLIENT_GEMINI) if uses_gemini_base_url is None else uses_gemini_base_url
    )

    safe_stderr_line("")
    safe_stderr_line(f"  TokenPak {label} Companion (v{_TOKENPAK_VERSION})")
    safe_stderr_line(f"  Ready | Mode: {mode} | Budget: {budget}")
    if routes_gemini_api:
        if inherited_base_url:
            env_label = (
                existing_gateway_source
                if existing_gateway_source in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE")
                else "GOOGLE_GEMINI_BASE_URL"
            )
            safe_stderr_line(
                f"  Routed by inherited {env_label} -> {redact_url(inherited_base_url)} "
                "(not overridden by TokenPak)"
            )
        elif existing_gateway_source:
            safe_stderr_line(
                f"  Existing gateway in {existing_gateway_source} kept (not overridden by TokenPak)"
            )
        elif proxy_healthy:
            safe_stderr_line(f"  Proxy active -> {shown_proxy} (GOOGLE_GEMINI_BASE_URL)")
        else:
            safe_stderr_line(
                f"  Local proxy offline at {shown_proxy} -> continuing direct "
                "(run `tokenpak start` to enable proxy routing)"
            )
    else:
        if proxy_healthy:
            safe_stderr_line(f"  MCP + hooks active | Proxy reachable -> {shown_proxy}")
        else:
            safe_stderr_line(
                f"  MCP + hooks active | Local proxy offline at {shown_proxy} "
                "(run `tokenpak start` for telemetry/reroute tools)"
            )
    safe_stderr_line("")


def _missing_client_message(requested: str | None) -> str:
    if requested in ("antigravity", "agy"):
        return (
            "tokenpak gemini: `agy` (Antigravity CLI) was not found on PATH or in ~/.gemini/bin "
            "— install Antigravity CLI first, or pass `--client gemini` to use Gemini CLI."
        )
    if requested in ("gemini", "gemini-cli"):
        return (
            "tokenpak gemini: `gemini` (Gemini CLI) was not found on PATH "
            "— install `@google/gemini-cli` first, or pass `--client antigravity` to use Antigravity."
        )
    return (
        "tokenpak gemini: neither `agy` (Antigravity CLI) nor `gemini` (Gemini CLI) was found "
        "— install Antigravity CLI (`agy`) or `@google/gemini-cli` (`gemini`) first."
    )


def provision_client(
    client: str,
    config: CompanionConfig,
    *,
    session_dir: Path | None = None,
    proxy_url: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Provision MCP, hooks, ``GEMINI.md``, and skills for one client.

    Values TokenPak did not write (a same-name MCP entry or hook block, a
    user-edited ``GEMINI.md`` block) are kept; ``notes`` in the result names
    each one.
    """
    if client not in (CLIENT_ANTIGRAVITY, CLIENT_GEMINI):
        raise ValueError(f"unsupported client: {client!r}")
    config.journal_dir.mkdir(parents=True, exist_ok=True)
    paths = resolve_paths(environ)
    mcp_path: Path | None = None
    hooks_path: Path | None = None
    notes: list[str] = []

    if config.mcp_enabled:
        mcp_env = build_mcp_env(
            config,
            session_dir=session_dir,
            proxy_url=proxy_url,
            environ=environ,
        )
        mcp_path = (
            paths.antigravity_mcp_config if client == CLIENT_ANTIGRAVITY else paths.gemini_settings
        )
        if register_mcp_status(client, env_vars=mcp_env, environ=environ) == "user-owned":
            notes.append(
                f"kept the tokenpak-companion MCP entry in {mcp_path}: not written by TokenPak"
            )

    if config.hooks_enabled:
        if client == CLIENT_ANTIGRAVITY:
            hooks_path = paths.antigravity_hooks_config
            notes.extend(_hooks._install_antigravity(hooks_path))
        else:
            hooks_path = paths.gemini_settings
            notes.extend(_hooks._install_gemini(hooks_path))

    gemini_md_path = install_gemini_md(style=config.style, environ=environ)
    try:
        md_state, md_detail = gemini_md_state(gemini_md_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        md_state, md_detail = "owned", ""
    if md_state != "owned":
        notes.append(f"{gemini_md_path}: {md_detail}")
    skills_installed = install_client_skills(client, environ=environ)

    return {
        "client": client,
        "mcp_path": str(mcp_path) if mcp_path else None,
        "hooks_path": str(hooks_path) if hooks_path else None,
        "gemini_md_path": str(gemini_md_path),
        "skills_count": len(skills_installed),
        "notes": notes,
    }


def _client_present_for_install(client: str, environ: Mapping[str, str] | None = None) -> bool:
    if find_client_binary(client, environ) is not None:
        return True
    paths = resolve_paths(environ)
    if client == CLIENT_ANTIGRAVITY:
        return find_antigravity_app(environ) is not None
    if client == CLIENT_GEMINI:
        return paths.gemini_settings.is_file()
    return False


def _run_client_process(cmd: list[str], env: dict[str, str]) -> int:
    """Spawn *cmd* and supervise until exit without signalling the child."""
    if os.name == "nt":
        return subprocess.call(cmd, env=env)

    proc = subprocess.Popen(cmd, env=env)
    previous_sigint = None
    return_code: int | None = None
    try:
        try:
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        except (AttributeError, OSError, ValueError):
            previous_sigint = None
        while True:
            try:
                return_code = proc.wait()
                break
            except KeyboardInterrupt:
                continue
    finally:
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

    assert return_code is not None
    if return_code < 0:
        return 128 + abs(return_code)
    return return_code


def main(
    args: list[str] | None = None,
    *,
    client: str | None = None,
    install_only: bool = False,
) -> int:
    """Entry point for ``tokenpak gemini``."""
    # *args* are the client's native arguments, forwarded verbatim. TokenPak's
    # own flags were already taken out before the ``--`` separator by the
    # ``tokenpak gemini`` command line; reading them here again would let a
    # native argument such as ``--install-only`` after ``--`` stop the launch.
    forwarded = list(args if args is not None else sys.argv[1:])

    config = CompanionConfig.from_env()
    config.profile_overrides()
    proxy_url = config.proxy_url or _endpoint.proxy_base_url()

    if install_only:
        try:
            targets = resolve_target_clients(client, include_config_only=True)
        except ValueError as exc:
            safe_stderr_line(f"tokenpak gemini: {exc}")
            return _EXIT_USAGE

        present_targets = [c for c in targets if _client_present_for_install(c)]
        if not present_targets:
            safe_stderr_line(_missing_client_message(client))
            return _EXIT_MISSING_PREREQUISITE

        for target_client in present_targets:
            try:
                summary = provision_client(target_client, config, proxy_url=proxy_url)
            except (OSError, ValueError) as exc:
                safe_stderr_line(
                    f"tokenpak gemini: setup refused for {CLIENT_LABELS[target_client]}: {exc}"
                )
                return _EXIT_CORRUPT_STATE if isinstance(exc, ValueError) else 1
            label = CLIENT_LABELS[target_client]
            for note in summary["notes"]:
                safe_stderr_line(f"tokenpak: note: {note}")
            safe_stderr_line(
                f"tokenpak: {label} companion configured "
                f"(MCP: {summary['mcp_path'] or 'disabled'}, "
                f"hooks: {summary['hooks_path'] or 'disabled'}, "
                f"skills: {summary['skills_count']})"
            )
        safe_stderr_line("tokenpak: setup complete — run `tokenpak gemini doctor` to verify")
        return 0

    try:
        resolved_client, binary = resolve_launch_client(client)
    except ValueError as exc:
        safe_stderr_line(f"tokenpak gemini: {exc}")
        return _EXIT_USAGE

    if resolved_client is None or binary is None:
        safe_stderr_line(_missing_client_message(client))
        return _EXIT_MISSING_PREREQUISITE

    refusal = _cmd_shell_refusal(binary, forwarded)
    if refusal is not None:
        safe_stderr_line(refusal)
        return _EXIT_USAGE

    proxy_healthy = _local_proxy_is_healthy()
    gemini_paths = resolve_paths(os.environ)
    inherited_base_url, existing_gateway_source = _existing_gemini_gateway(
        os.environ,
        gemini_paths.gemini_settings,
    )

    config.journal_dir.mkdir(parents=True, exist_ok=True)
    session_dir = create_launch_dir(config.run_dir)

    # Never persist an ephemeral per-launch ``session-*`` path into the shared
    # global ``mcp_config.json`` or ``settings.json``: doing so breaks later
    # non-launcher Antigravity App/IDE sessions and races concurrent launches.
    try:
        summary = provision_client(
            resolved_client,
            config,
            session_dir=None,
            proxy_url=proxy_url,
        )
    except (OSError, ValueError) as exc:
        safe_stderr_line(
            f"tokenpak gemini: setup refused for {CLIENT_LABELS[resolved_client]}: {exc}"
        )
        return _EXIT_CORRUPT_STATE if isinstance(exc, ValueError) else 1

    env = os.environ.copy()
    # Gemini CLI strips inherited ``*TOKEN*`` vars from MCP subprocesses, so its
    # MCP server resolves the shared ``config.run_dir`` via the explicit
    # ``TOKENPAK_COMPANION_JOURNAL_DIR`` in ``settings.json``; point its hooks
    # at the same ``config.run_dir`` so hooks and MCP always agree. Antigravity
    # inherits the child env into both hooks and MCP (or uses its shared server
    # env for both), so a launch-scoped ``session_dir`` stays consistent.
    env[SESSION_DIR_ENV] = (
        str(session_dir) if resolved_client == CLIENT_ANTIGRAVITY else str(config.run_dir)
    )
    env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
    env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(config.journal_dir)
    env["TOKENPAK_PROXY_URL"] = proxy_url
    if config.budget_daily_usd > 0:
        env["TOKENPAK_COMPANION_BUDGET"] = str(config.budget_daily_usd)
    if config.profile != "balanced":
        env["TOKENPAK_COMPANION_PROFILE"] = config.profile
    if config.style != "standard":
        env["TOKENPAK_COMPANION_STYLE"] = config.style

    uses_gemini_base_url = (resolved_client == CLIENT_GEMINI) or (
        resolved_client == CLIENT_ANTIGRAVITY and _antigravity_uses_gemini_api(forwarded, env)
    )
    if uses_gemini_base_url and proxy_healthy and not existing_gateway_source:
        env["GOOGLE_GEMINI_BASE_URL"] = proxy_url
    if not proxy_healthy:
        env["TOKENPAK_PROXY_OFFLINE"] = "1"

    for note in summary["notes"]:
        safe_stderr_line(f"tokenpak: note: {note}")
    _print_banner(
        client=resolved_client,
        config=config,
        proxy_url=proxy_url,
        proxy_healthy=proxy_healthy,
        inherited_base_url=inherited_base_url,
        uses_gemini_base_url=uses_gemini_base_url,
        existing_gateway_source=existing_gateway_source,
    )

    launch_args = list(forwarded)
    if resolved_client == CLIENT_ANTIGRAVITY and config.enabled:
        agy_settings = _antigravity_cli_settings_path(env)
        inject_sl = _agy_statusline.should_inject_statusline(
            forwarded,
            settings_path=agy_settings,
            environ=env,
        )
        inject_title = _agy_statusline.should_inject_title(
            forwarded,
            settings_path=agy_settings,
            environ=env,
        )
        if inject_sl or inject_title:
            try:
                overlay_path = _agy_statusline.write_settings_overlay(
                    session_dir,
                    include_statusline=inject_sl,
                    include_title=inject_title,
                )
                launch_args = ["--settings", str(overlay_path), *launch_args]
            except OSError:
                pass
    elif (
        resolved_client == CLIENT_GEMINI
        and config.enabled
        and _titles.title_enabled(env)
        and _agy_statusline.is_interactive_launch(forwarded)
    ):
        _titles.write_osc_title(_titles.DEFAULT_GEMINI_TITLE)

    cmd = [binary, *launch_args]
    try:
        return _run_client_process(cmd, env)
    except OSError as exc:
        safe_stderr_line(
            f"tokenpak gemini: failed to launch `{CLIENT_BINARIES[resolved_client]}`: {exc}"
        )
        return 1
