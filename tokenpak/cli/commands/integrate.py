# SPDX-License-Identifier: Apache-2.0
"""`tokenpak integrate` — point LLM clients at the tokenpak proxy.

Free-tier GTM helper. Shows users the exact env var or config snippet to
paste so their existing tool (Claude Code, Cursor, Cline, Continue.dev,
Aider, raw OpenAI/Anthropic SDK, LiteLLM, Codex CLI) routes through
tokenpak.

Default is PRINT mode (read-only). `--apply` is reserved for future
auto-config writing with backups — unset today so we never touch a user's
config file without explicit opt-in and per-client write logic.

Design goals:
    - Zero runtime dependency on the proxy (works before it's started).
    - Detection is best-effort and never fails the command.
    - Adding a new client = one Integration entry.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import sys
import time
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from tokenpak._formatting.shell_detect import render_env_var as _env

DEFAULT_PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", "http://localhost:8766")


# ---------------------------------------------------------------------------
# Detectors — each returns a short human-readable location or None.
# ---------------------------------------------------------------------------


def _detect_binary(name: str) -> Optional[str]:
    path = shutil.which(name)
    return path if path else None


def _detect_module(name: str) -> Optional[str]:
    try:
        m = importlib.import_module(name)
        ver = getattr(m, "__version__", "")
        loc = getattr(m, "__file__", None) or "<installed>"
        return f"{loc} (v{ver})" if ver else loc
    except Exception:
        return None


def _detect_vscode_extension(prefix: str) -> Optional[str]:
    """Look in standard VS Code extensions dirs for an extension matching prefix."""
    candidates = [
        Path.home() / ".vscode" / "extensions",
        Path.home() / ".vscode-server" / "extensions",
        Path.home() / ".cursor" / "extensions",
    ]
    for root in candidates:
        if not root.exists():
            continue
        for child in root.iterdir():
            if child.is_dir() and child.name.startswith(prefix):
                return str(child)
    return None


def _detect_cursor_app() -> Optional[str]:
    # macOS, Linux (deb/rpm install), Windows (%LOCALAPPDATA%)
    for p in (
        "/Applications/Cursor.app",
        "/usr/bin/cursor",
        "/usr/local/bin/cursor",
        str(Path.home() / ".local" / "bin" / "cursor"),
    ):
        if Path(p).exists():
            return p
    return _detect_binary("cursor")


def _detect_claude_cli() -> Optional[str]:
    return _detect_binary("claude") or _detect_binary("claude-code")


def _detect_codex_cli() -> Optional[str]:
    loc = _detect_binary("codex")
    if loc:
        return loc
    if (Path.home() / ".codex").exists():
        return str(Path.home() / ".codex")
    return None


def _detect_aider() -> Optional[str]:
    return _detect_binary("aider")


# The lookups of the ``tokenpak gemini`` companion
# (``tokenpak/companion/gemini/clients.py``), repeated here because
# ``tokenpak.cli`` may not import ``tokenpak.companion``. Both copies are run
# with the same inputs in
# ``tests/companion/test_gemini_companion_ownership.py::TestIntegrateFindsWhatTheCompanionFinds``.

#: What TokenPak's own setup leaves in a client config folder after uninstall:
#: the companion's state folder and the skills installer's lock, named
#: ``.skills`` + ``codex.skills_installer._LOCK_SUFFIX``. The lock name is put
#: together here because this module may not import the installer;
#: ``test_leftover_names_match_what_tokenpak_writes`` pins it to the
#: installer's own value.
_SKILLS_INSTALL_LOCK = ".skills." + "tokenpak-install.lock"
_TOKENPAK_LEFTOVERS = frozenset({".tpk-companion", _SKILLS_INSTALL_LOCK})


def _client_home() -> Path:
    names = ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME", "USERPROFILE")
    for name in names:
        override = (os.environ.get(name) or "").strip()
        if override:
            return Path(override).expanduser()
    return Path.home()


def _gemini_dirs() -> tuple[Path, Path]:
    """``(Gemini CLI folder, Antigravity config folder)``, as the companion reads them."""
    explicit = (os.environ.get("TOKENPAK_GEMINI_CONFIG_DIR") or "").strip()
    if explicit:
        gemini_dir = Path(explicit).expanduser()
    else:
        cli_home = (os.environ.get("GEMINI_CLI_HOME") or "").strip()
        if cli_home:
            base = Path(cli_home).expanduser()
            gemini_dir = base if base.name == ".gemini" else base / ".gemini"
        else:
            gemini_dir = _client_home() / ".gemini"
    explicit_agy = (os.environ.get("TOKENPAK_ANTIGRAVITY_CONFIG_DIR") or "").strip()
    agy_dir = Path(explicit_agy).expanduser() if explicit_agy else gemini_dir / "config"
    return gemini_dir, agy_dir


def _config_dir_in_use(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    try:
        saw_leftover = False
        for entry in directory.iterdir():
            if entry.name in _TOKENPAK_LEFTOVERS:
                saw_leftover = True
                continue
            if entry.name == "skills" and entry.is_dir() and not any(entry.iterdir()):
                continue
            return True
    except OSError:
        return True
    return not saw_leftover


def _which_on_path(name: str) -> Optional[str]:
    found = shutil.which(name, path=os.environ.get("PATH"))
    return found if found else None


def _antigravity_binary() -> Optional[str]:
    explicit = (os.environ.get("TOKENPAK_ANTIGRAVITY_BINARY") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return str(candidate) if candidate.is_file() else None
    exe_names = ("agy.exe", "agy") if os.name == "nt" else ("agy",)
    for exe_name in exe_names:
        found = _which_on_path(exe_name)
        if found:
            return found
    home = _client_home()
    for directory in (
        home / ".gemini" / "bin",
        home / ".antigravity" / "bin",
        home / ".local" / "bin",
    ):
        for exe_name in exe_names:
            candidate = directory / exe_name
            if candidate.is_file():
                return str(candidate)
    return None


def _antigravity_app() -> Optional[str]:
    candidates: list[Path] = []
    if os.name == "nt":
        local_appdata = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_appdata:
            candidates.append(Path(local_appdata) / "Programs" / "antigravity" / "Antigravity.exe")
            candidates.append(
                Path(local_appdata) / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe"
            )
    else:
        candidates.append(Path("/Applications/Antigravity.app"))
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    agy_dir = _gemini_dirs()[1]
    return str(agy_dir) if _config_dir_in_use(agy_dir) else None


def _gemini_cli_binary() -> Optional[str]:
    explicit = (os.environ.get("TOKENPAK_GEMINI_BINARY") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return str(candidate) if candidate.is_file() else None
    names = ("gemini.cmd", "gemini.exe", "gemini") if os.name == "nt" else ("gemini",)
    for name in names:
        found = _which_on_path(name)
        if found:
            return found
    if os.name == "nt":
        appdata = (os.environ.get("APPDATA") or "").strip()
        if appdata:
            for name in ("gemini.cmd", "gemini.exe"):
                candidate = Path(appdata) / "npm" / name
                if candidate.is_file():
                    return str(candidate)
    else:
        home = _client_home()
        for candidate in (
            home / ".local" / "bin" / "gemini",
            home / ".npm-global" / "bin" / "gemini",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def _detect_antigravity_cli() -> Optional[str]:
    return _antigravity_binary() or _antigravity_app()


def _detect_gemini_cli() -> Optional[str]:
    found = _gemini_cli_binary()
    if found:
        return found
    settings = _gemini_dirs()[0] / "settings.json"
    return str(settings) if settings.is_file() else None


# ---------------------------------------------------------------------------
# Integration record
# ---------------------------------------------------------------------------


@dataclass
class Integration:
    key: str  # CLI arg: "cursor", "cline", etc.
    label: str  # Human-readable: "Cursor"
    kind: str  # "client" (binary/app) | "sdk" (python lib)
    detector: Callable[[], Optional[str]]
    instructions: Callable[[str], str]  # proxy_url -> multi-line instructions
    applier: Optional[Callable[[str], "ApplyResult"]] = None  # None = print-only
    backup_locator: Optional[Callable[[], Optional[Path]]] = None  # for --revert
    preview_fn: Optional[Callable[[str], str]] = None  # human diff preview
    verify_fn: Optional[Callable[[str], "tuple[bool, str]"]] = None  # post-apply check
    notes: list[str] = field(default_factory=list)


@dataclass
class ApplyResult:
    """Outcome of an --apply run for a single client."""

    ok: bool
    summary: str  # one-line human summary
    changes: list[str] = field(default_factory=list)
    backup_path: Optional[str] = None  # where the old config was preserved
    error: Optional[str] = None  # populated when ok=False
    rollback_cmd: Optional[str] = None  # if ok=True but user wants to revert
    permission_warning: str = ""  # only relevant when retaining the current mode
    tier_result: Optional[Any] = None  # bound tier outcome when applied in one atomic write


def _instr_claude_code(proxy_url: str) -> str:
    return (
        f"No API key required — Claude Code reads your OAuth credentials\n"
        f"from ~/.claude/.credentials.json, and the proxy forwards them\n"
        f"byte-preserved so your subscription billing is untouched.\n\n"
        f"Set before launching Claude Code (or persist in your shell rc):\n"
        f"    {_env('ANTHROPIC_BASE_URL', proxy_url)}\n\n"
        f"Verify:\n"
        f"    tokenpak status   # monitor.db should show rows after your next Claude Code turn"
    )


def _instr_cursor(proxy_url: str) -> str:
    return (
        f'Cursor settings (Cmd+, / Ctrl+, → search "Base URL"):\n'
        f"    OpenAI Base URL:      {proxy_url}/v1\n"
        f"    Anthropic Base URL:   {proxy_url}\n\n"
        f"Or edit settings.json directly:\n"
        f'    "cursor.general.openaiApiKey":  "<your key>",\n'
        f'    "cursor.general.openaiBaseUrl": "{proxy_url}/v1"\n\n'
        f"Cursor re-reads settings on save — no restart needed."
    )


def _instr_cline(proxy_url: str) -> str:
    return (
        f"Cline uses VS Code settings. In the Cline panel (gear icon):\n"
        f'  1. Provider: "Anthropic" (or "OpenAI Compatible")\n'
        f"  2. Base URL: {proxy_url}\n"
        f"  3. API Key: your existing Anthropic/OpenAI key\n\n"
        f"Or in settings.json:\n"
        f'    "cline.apiProvider": "anthropic",\n'
        f'    "cline.apiBaseUrl": "{proxy_url}"\n\n'
        f"Saving reloads Cline automatically."
    )


def _instr_continue(proxy_url: str) -> str:
    return (
        f"Continue.dev config — edit ~/.continue/config.yaml:\n\n"
        f"{_continue_yaml_models(proxy_url)}\n\n"
        f"{_CONTINUE_YAML_HELP}\n\n"
        f"Continue reads config.json, which it calls deprecated, only if config.yaml\n"
        f"does not exist. In that case, `tokenpak integrate continue --apply` edits it."
    )


_CONTINUE_YAML_HELP = (
    "If the file already has a `models:` list, add only the three entries to it.\n"
    "Each entry also needs your own provider key as `apiKey`. After you save the\n"
    "file, pick a tokenpak-* model in Continue."
)


def _continue_yaml_models(proxy_url: str) -> str:
    """The models as Continue's config.yaml names them.

    Continue adds ``messages`` or ``chat/completions`` to ``apiBase``, so both
    providers need the ``/v1`` (config-yaml 1.42.0, openai-adapters 1.37.0).
    """
    from tokenpak._repair_routes import _MODELS

    lines = ["models:"]
    for title, (provider, model) in _MODELS.items():
        lines += [
            f"  - name: {title}",
            f"    provider: {provider}",
            f"    model: {model}",
            f"    apiBase: {proxy_url.rstrip('/')}/v1",
        ]
    return "\n".join(lines)


def _continue_refusal(proxy_url: str) -> str:
    """Why a route in config.json is of no use, and what to do. Empty if it is of use."""
    from tokenpak._offline_repair import CONTINUE_IGNORED, continue_ignores_json

    if not continue_ignores_json():
        return ""
    return (
        f"{CONTINUE_IGNORED}. Nothing was changed.\n"
        "TokenPak does not edit config.yaml, because your comments could be lost. "
        "Add this to it yourself:\n\n"
        f"{_continue_yaml_models(_url_or_placeholder(proxy_url))}\n\n{_CONTINUE_YAML_HELP}"
    )


_CONTINUE_DEPRECATED = (
    "Continue calls config.json deprecated. If ~/.continue/config.yaml is created later, "
    "Continue reads only that file, and these models have no effect."
)


def _instr_aider(proxy_url: str) -> str:
    return (
        f"Point Aider at tokenpak via env vars:\n\n"
        f"  # Anthropic models\n"
        f"  {_env('ANTHROPIC_API_BASE', proxy_url)}\n"
        f"  aider --model anthropic/claude-sonnet-4-6\n\n"
        f"  # OpenAI models\n"
        f"  {_env('OPENAI_API_BASE', proxy_url + '/v1')}\n"
        f"  aider --model gpt-4o"
    )


def _instr_openai_sdk(proxy_url: str) -> str:
    return (
        f"Python OpenAI SDK — override the base_url:\n\n"
        f"    from openai import OpenAI\n"
        f'    client = OpenAI(base_url="{proxy_url}/v1", api_key="<your key>")\n\n'
        f"Or env var (picked up automatically):\n"
        f"    {_env('OPENAI_BASE_URL', proxy_url + '/v1')}"
    )


def _instr_anthropic_sdk(proxy_url: str) -> str:
    return (
        f"Python Anthropic SDK — override base_url:\n\n"
        f"    from anthropic import Anthropic\n"
        f'    client = Anthropic(base_url="{proxy_url}", api_key="<your key>")\n\n'
        f"Or env var:\n"
        f"    {_env('ANTHROPIC_BASE_URL', proxy_url)}"
    )


def _instr_litellm(proxy_url: str) -> str:
    return (
        f"LiteLLM config — edit your litellm config.yaml:\n\n"
        f"  model_list:\n"
        f"    - model_name: tokenpak-sonnet\n"
        f"      litellm_params:\n"
        f"        model: anthropic/claude-sonnet-4-6\n"
        f"        api_base: {proxy_url}\n\n"
        f'Or per-call: litellm.completion(model=..., api_base="{proxy_url}")'
    )


def _instr_codex(proxy_url: str) -> str:
    return (
        f"Recommended: start Codex with the launcher. It sets up the connection for this\n"
        f"start and says whether requests go through TokenPak:\n\n"
        f"    tokenpak codex\n\n"
        f"Manual way, for a plain `codex`: add this line to ~/.codex/config.toml (or to\n"
        f"config.toml in CODEX_HOME), above the first line that starts with [ :\n\n"
        f'    openai_base_url = "{proxy_url.rstrip("/")}/v1"\n\n'
        f"  - The proxy must run (`tokenpak start`). Without it, Codex gets no answer.\n"
        f"  - The first answer can take some seconds longer: Codex tries WebSocket first.\n"
        f"  - The line has no effect if your config selects another model_provider.\n"
        f"  - Tested with Codex CLI 0.180.0 and an API key. With a ChatGPT login, only the\n"
        f"    route was tested, with a made-up login and without OpenAI.\n\n"
        f"This text named OPENAI_BASE_URL before. Codex CLI 0.119.0 and later ignore this\n"
        f"variable (https://github.com/openai/codex/pull/16720). If you set only\n"
        f"OPENAI_BASE_URL and use such a version, your requests went directly to the\n"
        f"provider, without TokenPak and its limits. Use one of the two ways above, and\n"
        f"remove the variable if no other program needs it.\n\n"
        f"TokenPak does not edit your Codex config or print credentials for this target."
    )


# The CLI may not import ``tokenpak.companion`` (see ``.importlinter``), so
# these two helpers repeat ``tokenpak.companion.gemini._redact``;
# ``tests/companion/test_gemini_companion_ownership.py`` runs every redaction
# case through both copies.
_REDACTED = "<redacted>"
_UNPARSEABLE_URL = "<redacted URL>"
_PROXY_URL_PLACEHOLDER = "<your TokenPak proxy URL>"


def _redact_url(url: object) -> str:
    """Return *url* with user info, path, query and fragment redacted."""
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return _UNPARSEABLE_URL
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return _UNPARSEABLE_URL
    host = parts.hostname
    if not parts.scheme or not host:
        return _UNPARSEABLE_URL
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    if parts.username is not None or parts.password is not None:
        netloc = f"{_REDACTED}@{netloc}"
    path = parts.path if parts.path in ("", "/") else f"/{_REDACTED}"
    query = f"?{_REDACTED}" if parts.query else ""
    fragment = f"#{_REDACTED}" if parts.fragment else ""
    shown = f"{parts.scheme}://{netloc}{path}{query}{fragment}"
    return "".join(
        ch if " " < ch < "\x7f" else ch.encode("unicode_escape").decode() for ch in shown
    )


def _shown(url: object) -> str:
    """How a line of output shows a stored URL, which can hold a credential."""
    if url in (None, "", "(unset)"):
        return "(unset)"
    if isinstance(url, str) and url.endswith("/v1"):  # TokenPak adds this path itself.
        return _redact_url(url.removesuffix("/v1")) + "/v1"
    return _redact_url(url)


def _url_or_placeholder(url: object) -> str:
    """Return *url* when it has nothing to redact, else a placeholder."""
    if isinstance(url, str) and _redact_url(url) == url.strip():
        return url.strip()
    return _PROXY_URL_PLACEHOLDER


def _instr_antigravity(proxy_url: str) -> str:
    return (
        f"Launch Antigravity CLI (`agy`) with the TokenPak companion:\n\n"
        f"    tokenpak gemini --client antigravity\n\n"
        f"Or provision MCP, lifecycle hooks, GEMINI.md, and skills for Antigravity\n"
        f"(CLI, Desktop, and IDE) without launching:\n\n"
        f"    tokenpak gemini --client antigravity --install-only\n"
        f"    tokenpak gemini doctor --client antigravity\n\n"
        f"Companion MCP tools connect to the local TokenPak proxy at {_redact_url(proxy_url)}."
    )


def _instr_gemini_cli(proxy_url: str) -> str:
    # A configured URL can carry a gateway credential; never print it in a
    # copyable setup line (the launcher still passes the real value).
    return (
        f"Launch Gemini CLI (`gemini`) with TokenPak companion + proxy routing:\n\n"
        f"    tokenpak gemini --client gemini\n\n"
        f"Or point Gemini CLI directly at the TokenPak proxy with:\n\n"
        f"    {_env('GOOGLE_GEMINI_BASE_URL', _url_or_placeholder(proxy_url))}\n"
        f'    gemini -p "your prompt"\n\n'
        f"Provision MCP, lifecycle hooks, GEMINI.md, and skills without launching:\n"
        f"    tokenpak gemini --client gemini --install-only"
    )


# ---------------------------------------------------------------------------
# Appliers — per-client logic to actually modify config. Each takes the
# proxy_url and returns an ApplyResult. Clients without an applier will
# fall through to a print-only response when --apply is used.
# ---------------------------------------------------------------------------


def _apply_claude_code(proxy_url: str, *, tier: Optional[str] = None) -> ApplyResult:
    """Write ANTHROPIC_BASE_URL + TOKENPAK_PROFILE (and optional tier) atomically.

    Saves a timestamped backup of existing settings before writing so users
    can restore it with `tokenpak integrate claude-code --revert`.
    When ``tier`` is a persistent tier, routing and permissions are bound to the
    same snapshot and committed in one compare-and-swap atomic replacement.

    An existing settings.json that cannot be parsed is a failure, reported
    before anything is written: neither the file nor an earlier ``.bak`` is
    touched.
    """
    try:
        from tokenpak.cli.commands.install import (
            _INSTALLED_BASE_URL_KEY,
            _INSTALLED_MODE_KEY,
            MODE_PROFILE_MAP,
            ClaudeSettingsError,
            _advance_route_record,
            _atomic_write_settings,
            _backup_digest,
            _backup_settings,
            _check_claude_gateway,
            _claude_settings_lock,
            _latest_settings_backup,
            _load_settings_snapshot,
            _record_integrated_mode,
            _retire_stale_mode,
            _route_mode_note,
            _routing_backup_stamp,
            _settings_path,
            _valid_mode_stamp,
            _verified_backup_digest,
            auto_detect_mode,
        )
        from tokenpak.cli.commands.permissions import (
            CLAUDE_TIER_TO_MODE,
            PERSISTENT_TIERS,
            TierApplyResult,
        )
    except Exception as exc:  # pragma: no cover — import failure
        return ApplyResult(
            ok=False,
            summary="Claude Code install helpers unavailable",
            error=str(exc),
        )

    settings_p = _settings_path()
    bak: Optional[Path] = None
    try:
        with _claude_settings_lock(settings_p):
            try:
                settings, expected_bytes = _load_settings_snapshot(settings_p)
            except ClaudeSettingsError as exc:
                return ApplyResult(
                    ok=False,
                    summary="Could not parse existing Claude Code settings.json — left unchanged.",
                    error=str(exc),
                )

            try:
                _check_claude_gateway(settings, proxy_url)
            except ValueError as exc:
                return ApplyResult(ok=False, summary=str(exc))

            if tier in PERSISTENT_TIERS:
                if "permissions" in settings and not isinstance(settings["permissions"], dict):
                    return ApplyResult(
                        ok=False,
                        summary="settings.json 'permissions' is not an object — refusing to touch.",
                        error="permissions_not_dict",
                    )
                perms_obj = settings.get("permissions")
                if isinstance(perms_obj, dict) and "defaultMode" in perms_obj:
                    existing_mode = perms_obj["defaultMode"]
                    if not isinstance(existing_mode, str) or not existing_mode.strip():
                        return ApplyResult(
                            ok=False,
                            summary="settings.json 'permissions.defaultMode' is not a valid string — refusing to touch.",
                            error="invalid_default_mode",
                        )

            env = settings.setdefault("env", {})
            prev_base = env.get("ANTHROPIC_BASE_URL")
            prev_profile = env.get("TOKENPAK_PROFILE")
            previous_marker = env.get(_INSTALLED_BASE_URL_KEY)
            prev_mode_key = env.get(_INSTALLED_MODE_KEY)

            mode = auto_detect_mode()
            profile = MODE_PROFILE_MAP.get(mode, "balanced")

            _retire_stale_mode(settings)
            mode_retired = env.get(_INSTALLED_MODE_KEY) != prev_mode_key

            route_changed = (
                prev_base != proxy_url or prev_profile != profile or previous_marker != proxy_url
            )
            tier_changed = (
                tier in PERSISTENT_TIERS
                and (settings.get("permissions") or {}).get("defaultMode")
                != CLAUDE_TIER_TO_MODE[tier]
            )
            had_record = _routing_backup_stamp(settings) is not None
            needs_advance = not had_record or route_changed or tier_changed

            tier_result: Optional[TierApplyResult] = None
            bak = None
            if not needs_advance and not mode_retired:
                pinned_stamp = _routing_backup_stamp(settings)
                if pinned_stamp == "0":
                    existing_bak = None
                elif pinned_stamp is not None:
                    candidate_bak = settings_p.with_name(f"{settings_p.name}.bak.{pinned_stamp}")
                    existing_bak = candidate_bak if candidate_bak.is_file() else None
                else:
                    existing_bak = _latest_settings_backup(settings_p)
                if tier in PERSISTENT_TIERS:
                    tier_result = TierApplyResult(
                        ok=True,
                        summary=f"Claude Code already at tier {tier} — no changes.",
                        changes=[],
                        backup_path=None,
                        rollback_cmd=None,
                    )
                return ApplyResult(
                    ok=True,
                    summary="Claude Code already configured — no changes.",
                    backup_path=str(existing_bak) if existing_bak else None,
                    permission_warning=_route_mode_note(settings),
                    tier_result=tier_result,
                )

            env["ANTHROPIC_BASE_URL"] = proxy_url
            env[_INSTALLED_BASE_URL_KEY] = proxy_url
            env["TOKENPAK_PROFILE"] = profile

            record_missing = expected_bytes is None
            bak_digest: Optional[str] = None
            if needs_advance:
                # An empty snapshot keeps uninstall and revert within this routing cycle.
                bak = _backup_settings(
                    settings_p, record_missing=record_missing, expected_bytes=expected_bytes
                )
                if (bak is None and not record_missing) or (
                    bak is not None
                    and (not _valid_mode_stamp(bak.suffix[1:]) or bak.suffix == ".0")
                ):
                    return ApplyResult(
                        ok=False, summary="Missing or invalid settings backup. No changes made."
                    )
                bak_digest = _verified_backup_digest(bak, expected_bytes)
                _advance_route_record(
                    settings,
                    bak,
                    integrating=True,
                    settings_path=settings_p,
                    backup_digest=bak_digest,
                )
            elif mode_retired:
                # Preserve the pre-retirement 5-field mode record (and its backup
                # digests) in the active interval without advancing the route pointer.
                bak = _backup_settings(settings_p, expected_bytes=expected_bytes)
                bak_digest = _verified_backup_digest(bak, expected_bytes)

            if tier in PERSISTENT_TIERS:
                perms = settings.setdefault("permissions", {})
                prev_mode = perms.get("defaultMode")
                new_mode = CLAUDE_TIER_TO_MODE[tier]
                tier_changes: list[str] = []
                stamp = bak.suffix[1:] if bak else "0"
                if prev_mode != new_mode:
                    _record_integrated_mode(
                        settings,
                        new_mode,
                        stamp,
                        backup_digest=bak_digest if bak_digest is not None else _backup_digest(bak),
                        settings_path=settings_p,
                    )
                    perms["defaultMode"] = new_mode
                    tier_changes.append(
                        f"permissions.defaultMode: {prev_mode or '(unset)'} → {new_mode} (tier: {tier})"
                    )
                tier_result = TierApplyResult(
                    ok=True,
                    summary=(
                        f"Claude Code persistent tier set to {tier}."
                        if tier_changes
                        else f"Claude Code already at tier {tier} — no changes."
                    ),
                    changes=tier_changes,
                    backup_path=None,
                    rollback_cmd=None,
                )

            try:
                _atomic_write_settings(settings, settings_p, expected_bytes=expected_bytes)
            except BaseException:
                if record_missing and bak is not None:
                    bak.unlink(missing_ok=True)
                    bak = None
                raise

        changes: list[str] = []
        if prev_base != proxy_url:
            changes.append(f"env.ANTHROPIC_BASE_URL: {_shown(prev_base)} → {_shown(proxy_url)}")
        if prev_profile != profile:
            changes.append(
                f"env.TOKENPAK_PROFILE: {prev_profile or '(unset)'} → {profile} "
                f"(detected mode: {mode})"
            )
        if not changes:
            return ApplyResult(
                ok=True,
                summary="Claude Code already configured — no changes.",
                backup_path=str(bak) if bak else None,
                permission_warning=_route_mode_note(settings),
                tier_result=tier_result,
            )

        rollback = f"cp {bak} {settings_p}" if bak else f"edit {settings_p} manually"
        return ApplyResult(
            ok=True,
            summary=f"Updated {settings_p} ({len(changes)} change{'s' if len(changes) != 1 else ''}).",
            changes=changes,
            backup_path=str(bak) if bak else None,
            rollback_cmd=rollback,
            permission_warning=_route_mode_note(settings),
            tier_result=tier_result,
        )
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary="Claude Code apply failed.",
            error=str(exc),
            backup_path=str(bak) if bak else None,
        )


def _cursor_settings_path() -> Optional[Path]:
    """Delegate to the single canonical local Cursor settings resolver."""
    from tokenpak._repair_inventory import cursor_settings_path

    return cursor_settings_path()


_CURSOR_MANAGED_KEYS: tuple[str, ...] = (
    "cursor.general.openaiBaseUrl",
    "cursor.general.anthropicBaseUrl",
)


def _latest_file_backup(path: Path) -> Optional[Path]:
    """Return the newest timestamped ``<name>.bak.<ns>`` backup, or legacy ``<name>.bak``."""
    if not path.parent.exists():
        return None
    legacy = path.with_name(f"{path.name}.bak")
    prefix = f"{legacy.name}."
    backups = (
        candidate
        for candidate in path.parent.glob(f"{prefix}*")
        if candidate.name[len(prefix) :].isascii()
        and candidate.name[len(prefix) :].isdigit()
        and candidate.is_file()
    )
    return max(
        backups,
        key=lambda candidate: int(candidate.name[len(prefix) :]),
        default=legacy if legacy.is_file() else None,
    )


def _create_timestamped_backup(path: Path) -> Optional[Path]:
    """Create an exclusive owner-only ``<name>.bak.<ns>`` snapshot of *path*."""
    if not path.is_file():
        return None
    latest = _latest_file_backup(path)
    timestamp = time.time_ns()
    if latest is not None:
        prefix = f"{path.name}.bak."
        if latest.name.startswith(prefix):
            suffix = latest.name[len(prefix) :]
            if suffix.isascii() and suffix.isdigit():
                timestamp = max(timestamp, int(suffix) + 1)
    while True:
        # The offline verifier recognizes a timestamp of at most 20 digits.
        if not 0 <= timestamp < 10**20:
            raise ValueError("unusable backup timestamp")
        bak = path.with_name(f"{path.name}.bak.{timestamp}")
        try:
            fd = os.open(bak, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            timestamp += 1
        else:
            break
    try:
        with os.fdopen(fd, "wb") as backup, path.open("rb") as source:
            shutil.copyfileobj(source, backup)
    except BaseException:
        bak.unlink(missing_ok=True)
        raise
    return bak


def _target_from_backup(bak: Path) -> Path:
    """Derive the original target file path from ``<file>.bak.<ns>`` or ``<file>.bak``."""
    name = bak.name
    marker = ".bak."
    idx = name.rfind(marker)
    if idx > 0:
        suffix = name[idx + len(marker) :]
        if suffix.isascii() and suffix.isdigit():
            return bak.with_name(name[:idx])
    if name.endswith(".bak") and len(name) > 4:
        return bak.with_name(name[:-4])
    return bak.with_name(bak.stem)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 *text* atomically to *path* via temp file + ``os.replace``.

    Writes encoded bytes directly so CRLF vs LF line endings are preserved
    identically on both POSIX and Windows without newline translation.
    """
    from tokenpak.cli.commands.install import _atomic_replacement

    encoded = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _atomic_replacement(path) as tmp:
        tmp.write_bytes(encoded)


def _load_json_dict(path: Path) -> dict[str, Any]:
    """Parse *path* as a JSON object; raise ``ValueError`` otherwise."""
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object at the top level, found {type(data).__name__}")
    return data


def _validate_client_proxy_url(proxy_url: str) -> None:
    """Require an HTTP(S) proxy URL without credentials, query or fragment."""
    from tokenpak.cli.commands.setup import _is_http_url

    if (
        not isinstance(proxy_url, str)
        or not _is_http_url(proxy_url)
        or any(char in proxy_url for char in "@?# \t\r\n")
    ):
        raise ValueError("Choose an HTTP(S) proxy URL without credentials, query or fragment.")


def _check_env_gateways(
    proxy_url: str,
    *,
    anthropic_vars: tuple[str, ...] = (),
    openai_vars: tuple[str, ...] = (),
) -> None:
    """Refuse routing when process environment already selects another gateway."""
    from tokenpak.cli.commands._loopback_url import same_endpoint
    from tokenpak.cli.commands.setup import _is_http_url

    def usable(url: str) -> bool:
        return _is_http_url(url) and not any(char in url for char in "@?#")

    openai_target = proxy_url.rstrip("/") + "/v1"
    for var, target in [
        *((name, proxy_url) for name in anthropic_vars),
        *((name, openai_target) for name in openai_vars),
    ]:
        inherited = os.environ.get(var)
        if inherited and (not usable(inherited) or not same_endpoint(inherited, target)):
            raise ValueError(
                f"{var} in the current environment selects an existing gateway. "
                "Keep that gateway or switch to TokenPak? Nothing was changed. "
                "To switch, first review the gateway and its credentials, then remove "
                "the existing address yourself and rerun this command."
            )


def _check_cursor_gateway(
    settings_path: Path,
    original: bytes | None,
    receipt: bytes | None,
    proxy_url: str,
) -> None:
    """Require a deliberate routing choice before replacing a Cursor gateway."""
    from tokenpak._offline_repair import _prior_install
    from tokenpak._repair_routes import _cursor

    _validate_client_proxy_url(proxy_url)
    _check_env_gateways(
        proxy_url,
        anthropic_vars=("ANTHROPIC_BASE_URL",),
        openai_vars=("OPENAI_BASE_URL",),
    )
    previous = _prior_install("cursor", original, receipt, target=settings_path)
    if previous is None and original:
        data = _cursor(original)
        for key in _CURSOR_MANAGED_KEYS:
            if data.get(key) not in (None, ""):
                raise ValueError(
                    f"{key} in Cursor settings selects an existing gateway. "
                    "Keep that gateway or switch to TokenPak? Nothing was changed. "
                    "To switch, first review the gateway and its credentials, then remove "
                    "the existing address yourself and rerun this command."
                )


def _check_aider_gateway(
    original: bytes | None,
    receipt: bytes | None,
    proxy_url: str,
) -> None:
    """Require a deliberate routing choice before replacing an Aider gateway."""
    from tokenpak._offline_repair import _prior_install
    from tokenpak._repair_routes import _aider, env_selects, installed

    _validate_client_proxy_url(proxy_url)
    _check_env_gateways(
        proxy_url,
        anthropic_vars=("ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"),
        openai_vars=("OPENAI_API_BASE", "OPENAI_BASE_URL"),
    )
    previous = _prior_install("aider", original, receipt)
    if previous is None and original:
        lines, keys = _aider(original)
        for name in ("ANTHROPIC_API_BASE", "OPENAI_API_BASE"):
            if env_selects(original, name):
                raise ValueError(
                    f"{name} in set-env of the Aider settings selects an existing gateway. "
                    "Keep that gateway or switch to TokenPak? Nothing was changed. "
                    "To switch, first review the gateway and its credentials, then remove "
                    "the existing address yourself and rerun this command."
                )
        installed("aider", original, proxy_url)  # Refuses a set-env that it cannot extend.
        for key in ("openai-api-base", "anthropic-api-base"):
            if key in keys:
                val = lines[keys[key]].split(":", 1)[1].strip()
                if val:
                    raise ValueError(
                        f"{key} in Aider settings selects an existing gateway. "
                        "Keep that gateway or switch to TokenPak? Nothing was changed. "
                        "To switch, first review the gateway and its credentials, then remove "
                        "the existing address yourself and rerun this command."
                    )


def _check_continue_gateway(
    original: bytes | None,
    receipt: bytes | None,
    proxy_url: str,
) -> None:
    """Require a deliberate routing choice before replacing a Continue gateway."""
    from tokenpak._offline_repair import _prior_install
    from tokenpak._repair_routes import _MODELS, _continue

    _validate_client_proxy_url(proxy_url)
    _check_env_gateways(
        proxy_url,
        anthropic_vars=("ANTHROPIC_BASE_URL",),
        openai_vars=("OPENAI_BASE_URL",),
    )
    previous = _prior_install("continue", original, receipt)
    if previous is None and original:
        data, titles = _continue(original)
        if data.get("apiBase") not in (None, ""):
            raise ValueError(
                "apiBase in Continue.dev settings selects an existing gateway. "
                "Keep that gateway or switch to TokenPak? Nothing was changed. "
                "To switch, first review the gateway and its credentials, then remove "
                "the existing address yourself and rerun this command."
            )
        for title in _MODELS:
            if title in titles:
                raise ValueError(
                    f"models.{title} in Continue.dev settings selects an existing gateway. "
                    "Keep that gateway or switch to TokenPak? Nothing was changed. "
                    "To switch, first review the gateway and its credentials, then remove "
                    "the existing address yourself and rerun this command."
                )


def _apply_cursor(proxy_url: str) -> ApplyResult:
    """Write cursor.general.openaiBaseUrl + anthropic equivalents into Cursor settings.json.

    Cursor stores user settings in a VS Code-style settings.json. Keys vary
    across Cursor versions — we only touch the documented widely-supported
    ones (`cursor.general.*`). We never touch the user's API key; the user
    must set that themselves through Cursor's UI.
    """
    try:
        settings_path = _cursor_settings_path()
    except (OSError, ValueError) as exc:
        return ApplyResult(
            ok=False,
            summary="Cursor settings location is indirect, ambiguous, or inaccessible — left unchanged.",
            error=str(exc),
        )
    if settings_path is None:
        return ApplyResult(
            ok=False,
            summary="Cursor install not detected (no User/settings.json path found).",
            error="cursor_not_found",
        )

    bak: Optional[Path] = None
    try:
        from tokenpak._offline_repair import _bounded, _rollback_hint, _route_input, _write_route

        original, receipt = _route_input("cursor", target=settings_path)
        if original is not None:
            try:
                config = json.loads(original)
                if not isinstance(config, dict):
                    raise ValueError(
                        f"expected a JSON object at the top level, found {type(config).__name__}"
                    )
            except Exception as exc:
                return ApplyResult(
                    ok=False,
                    summary="Could not parse existing Cursor settings.json — left unchanged.",
                    error=str(exc),
                )
        else:
            config = {}

        try:
            _check_cursor_gateway(settings_path, original, receipt, proxy_url)
        except ValueError as exc:
            return ApplyResult(ok=False, summary=str(exc))

        # Keys Cursor respects at time of writing. Harmless if the user's
        # Cursor version ignores one — they'll still be in the file.
        new_keys = {
            "cursor.general.openaiBaseUrl": proxy_url.rstrip("/") + "/v1",
            "cursor.general.anthropicBaseUrl": proxy_url,
        }
        changes: list[str] = []
        for k, v in new_keys.items():
            prev = config.get(k)
            if prev != v:
                config[k] = v
                changes.append(f"{k}: {_shown(prev)} → {_shown(v)}")

        if not changes:
            existing_bak = _latest_file_backup(settings_path)
            return ApplyResult(
                ok=True,
                summary="Cursor already configured — no changes.",
                backup_path=str(existing_bak) if existing_bak else None,
            )

        result = _bounded((json.dumps(config, indent=2) + "\n").encode())
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        bak = _create_timestamped_backup(settings_path)
        _write_route("cursor", settings_path, bak, proxy_url, result, original, receipt)

        rollback = _rollback_hint("cursor", proxy_url)
        return ApplyResult(
            ok=True,
            summary=f"Updated {settings_path} ({len(changes)} key{'s' if len(changes) != 1 else ''}). "
            f"Your API key must still be set in Cursor's UI.",
            changes=changes,
            backup_path=str(bak) if bak else None,
            rollback_cmd=rollback,
        )
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary="Cursor apply failed.",
            error=str(exc),
            backup_path=str(bak) if bak else None,
        )


def _apply_cline(proxy_url: str) -> ApplyResult:
    """Cline stores API config in VS Code globalState (LevelDB).

    We can't reliably read/write that from a CLI without opening a lock on
    the user's live VS Code instance. This applier reports that clearly
    rather than silently pretending to succeed.
    """
    return ApplyResult(
        ok=False,
        summary="Cline stores API config in VS Code globalState (not a JSON file).",
        error="cline_globalstate_not_writable_externally",
        rollback_cmd=(
            "Set manually: open the Cline panel in VS Code (gear icon) →"
            f" Provider: Anthropic → Base URL: {_url_or_placeholder(proxy_url)} → API Key: your own"
        ),
    )


def _apply_aider(proxy_url: str) -> ApplyResult:
    """Write the Aider routes to ~/.aider.conf.yml.

    ``openai-api-base`` is the setting for OpenAI models. Aider has none for
    Anthropic, but it hands the variables in ``set-env`` to its provider
    library, which reads ``ANTHROPIC_API_BASE``. We only set the addresses:
    the user keeps their own API keys in the file or in the environment.
    """
    conf = Path.home() / ".aider.conf.yml"
    bak: Optional[Path] = None
    changes: list[str] = []
    try:
        from tokenpak._offline_repair import (
            _bounded,
            _rollback_hint,
            _route_input,
            _write_route,
            replace_older_aider,
        )
        from tokenpak._repair_routes import installed

        try:
            older = replace_older_aider(
                proxy_url, lambda raw: _check_aider_gateway(raw, None, proxy_url)
            )
            if older is not None:
                changes.append("removed the older routes with anthropic-api-base (see the note)")
            original, receipt = _route_input("aider")
            if not older:
                _check_aider_gateway(original, receipt, proxy_url)
            elif original != older:
                raise ValueError("The Aider settings changed. Run this command again.")
        except ValueError as exc:
            return ApplyResult(ok=False, summary=str(exc), changes=changes)

        result = _bounded(installed("aider", original or b"", proxy_url))
        if result == original:
            existing_bak = _latest_file_backup(conf)
            return ApplyResult(
                ok=True,
                summary="Aider already configured — no changes.",
                backup_path=str(existing_bak) if existing_bak else None,
            )
        changes += [
            f"set openai-api-base: {_shown(proxy_url.rstrip('/') + '/v1')}",
            f"set ANTHROPIC_API_BASE={_shown(proxy_url)} in set-env",
        ]
        bak = _create_timestamped_backup(conf)
        _write_route("aider", conf, bak, proxy_url, result, original, receipt)

        return ApplyResult(
            ok=True,
            summary=f"Updated {conf} ({len(changes)} change{'s' if len(changes) != 1 else ''}). "
            "Your API key must still be set (env var or --api-key). "
            "An .aider.conf.yml of a project with its own set-env or openai-api-base "
            "replaces these addresses there."
            + (
                " Note: Aider has no setting anthropic-api-base and did not start with it."
                if older is not None
                else ""
            )
            + (
                f" The file with the older routes is in the backup {bak}. "
                "Undo gives you these routes back."
                if older
                else ""
            ),
            changes=changes,
            backup_path=str(bak) if bak else None,
            rollback_cmd=_rollback_hint("aider", proxy_url),
        )
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary="Aider apply failed.",
            changes=changes,
            error=str(exc),
            backup_path=str(bak) if bak else None,
        )


def _apply_continue(proxy_url: str) -> ApplyResult:
    """Add tokenpak-* model entries to ~/.continue/config.json.

    Continue.dev reads config.json only if there is no config.yaml beside it.
    If there is one, print what to add to it: a rewrite could lose the user's
    comments and anchors.
    """
    continue_dir = Path.home() / ".continue"
    config_json = continue_dir / "config.json"

    refusal = _continue_refusal(proxy_url)
    if refusal:
        return ApplyResult(ok=False, summary=refusal)

    bak: Optional[Path] = None
    try:
        from tokenpak._offline_repair import _bounded, _rollback_hint, _route_input, _write_route

        original, receipt = _route_input("continue")
        if original is not None:
            try:
                config = json.loads(original)
                if not isinstance(config, dict):
                    raise ValueError("expected a JSON object at the top level")
            except Exception as exc:
                return ApplyResult(
                    ok=False,
                    summary="Could not parse existing config.json — left unchanged.",
                    error=str(exc),
                )
        else:
            config = {}

        try:
            _check_continue_gateway(original, receipt, proxy_url)
        except ValueError as exc:
            return ApplyResult(ok=False, summary=str(exc))

        models = config.setdefault("models", [])
        if not isinstance(models, list):
            return ApplyResult(
                ok=False,
                summary="config.json 'models' field is not a list — refusing to touch.",
                error="models_not_list",
            )

        # Continue adds only ``messages`` or ``chat/completions`` to the address.
        base = proxy_url.rstrip("/") + "/v1"
        tp_entries = [
            {
                "title": "tokenpak-sonnet",
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "apiBase": base,
            },
            {
                "title": "tokenpak-opus",
                "provider": "anthropic",
                "model": "claude-opus-4-7",
                "apiBase": base,
            },
            {
                "title": "tokenpak-gpt4o",
                "provider": "openai",
                "model": "gpt-4o",
                "apiBase": base,
            },
        ]

        changes: list[str] = []
        existing_titles = {m.get("title") for m in models if isinstance(m, dict)}
        for entry in tp_entries:
            title = entry["title"]
            # If a previous tokenpak-* entry exists, replace in place
            replaced = False
            for i, m in enumerate(models):
                if isinstance(m, dict) and m.get("title") == title:
                    if m == entry:
                        break  # already identical
                    models[i] = entry
                    changes.append(f"updated model: {title}")
                    replaced = True
                    break
            if title not in existing_titles and not replaced:
                models.append(entry)
                changes.append(f"added model: {title}")

        if not changes:
            existing_bak = _latest_file_backup(config_json)
            return ApplyResult(
                ok=True,
                summary=f"Continue.dev already configured — no changes. {_CONTINUE_DEPRECATED}",
                backup_path=str(existing_bak) if existing_bak else None,
            )

        result = _bounded((json.dumps(config, indent=2) + "\n").encode())
        continue_dir.mkdir(parents=True, exist_ok=True)
        bak = _create_timestamped_backup(config_json)
        _write_route("continue", config_json, bak, proxy_url, result, original, receipt)

        rollback = _rollback_hint("continue", proxy_url)
        return ApplyResult(
            ok=True,
            summary=(
                f"Updated {config_json} ({len(changes)} change{'s' if len(changes) != 1 else ''}). "
                + _CONTINUE_DEPRECATED
            ),
            changes=changes,
            backup_path=str(bak) if bak else None,
            rollback_cmd=rollback,
        )
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary="Continue.dev apply failed.",
            error=str(exc),
            backup_path=str(bak) if bak else None,
        )


# ---------------------------------------------------------------------------
# Backup locators — return existing latest backup path for --revert, or None.
# All appliers create timestamped ``<file>.bak.<ns>`` backups and fall back to
# legacy ``<file>.bak`` files created by older versions.
# ---------------------------------------------------------------------------


def _bak_claude_code() -> Optional[Path]:
    try:
        from tokenpak.cli.commands.install import _latest_settings_backup

        return _latest_settings_backup()
    except Exception:
        return None


def _bak_cursor() -> Optional[Path]:
    try:
        p = _cursor_settings_path()
    except (OSError, ValueError):
        return None
    if p is None:
        return None
    return _latest_file_backup(p)


def _bak_aider() -> Optional[Path]:
    return _latest_file_backup(Path.home() / ".aider.conf.yml")


def _bak_continue() -> Optional[Path]:
    return _latest_file_backup(Path.home() / ".continue" / "config.json")


# ---------------------------------------------------------------------------
# Preview functions — human-readable diff of intended change (for guided form)
# ---------------------------------------------------------------------------


def _preview_claude_code(proxy_url: str) -> str:
    try:
        from tokenpak.cli.commands.install import (
            ClaudeSettingsError,
            _check_claude_gateway,
            _load_settings_for_update,
            _settings_path,
        )

        try:
            settings = _load_settings_for_update()
        except ClaudeSettingsError as exc:
            # Apply will refuse this file; do not preview a change we won't make.
            return (
                f"  File:  {exc.path}\n  Cannot apply — the file could not be parsed: {exc.reason}"
            )
        try:
            _check_claude_gateway(settings, proxy_url)
        except ValueError as exc:
            return f"  Cannot apply — {exc}"
        current = settings.get("env", {}).get("ANTHROPIC_BASE_URL", "(unset)")
        return f"  File:  {_settings_path()}\n  env.ANTHROPIC_BASE_URL: {_shown(current)!r} → {_shown(proxy_url)!r}"
    except Exception:
        return f"  Will set env.ANTHROPIC_BASE_URL={_shown(proxy_url)} in Claude Code settings.json"


def _preview_cursor(proxy_url: str) -> str:
    try:
        p = _cursor_settings_path()
    except ValueError as exc:
        return f"  Cannot apply — {exc}"
    except Exception:
        return "  Cannot apply — Cursor settings location could not be verified"
    if p is None:
        return "  Cursor settings not found — will create a new settings.json"
    try:
        import json as _json

        from tokenpak._offline_repair import _route_input

        original, receipt = _route_input("cursor", target=p)
        _check_cursor_gateway(p, original, receipt, proxy_url)
        config = _json.loads(original) if original is not None else {}
        current = config.get("cursor.general.anthropicBaseUrl", "(unset)")
        return f"  File:  {p}\n  cursor.general.anthropicBaseUrl: {_shown(current)!r} → {_shown(proxy_url)!r}"
    except ValueError as exc:
        return f"  Cannot apply — {exc}"
    except Exception:
        return f"  Will update cursor.general.anthropicBaseUrl in {p}"


def _preview_aider(proxy_url: str) -> str:
    conf = Path.home() / ".aider.conf.yml"
    replaced = None
    try:
        from tokenpak._offline_repair import _route_input, plan_replacement

        replaced = plan_replacement(
            proxy_url, lambda raw: _check_aider_gateway(raw, None, proxy_url)
        )
        if replaced is None:
            original, receipt = _route_input("aider")
            _check_aider_gateway(original, receipt, proxy_url)
    except ValueError as exc:
        return f"  Cannot apply — {exc}"
    except Exception:
        pass
    lines = [f"  File:  {conf}" if conf.exists() else f"  Will create {conf}"]
    if replaced is not None:
        lines.append("  Will remove the older routes. Aider does not start with anthropic-api-base")
        if replaced[1] is not None:
            lines.append("  A backup is made first. Undo gives you the older routes back")
    lines.append(f"  Will set openai-api-base: {_shown(proxy_url.rstrip('/') + '/v1')}")
    lines.append(f"  Will set ANTHROPIC_API_BASE={_shown(proxy_url)} in set-env")
    return "\n".join(lines)


def _preview_continue(proxy_url: str) -> str:
    config_json = Path.home() / ".continue" / "config.json"
    refusal = _continue_refusal(proxy_url)
    if refusal:
        return "  Cannot apply — " + refusal.split("\n", 1)[0]
    try:
        from tokenpak._offline_repair import _route_input

        original, receipt = _route_input("continue")
        _check_continue_gateway(original, receipt, proxy_url)
    except ValueError as exc:
        return f"  Cannot apply — {exc}"
    except Exception:
        pass
    if not config_json.exists():
        return (
            f"  Will create {config_json} with tokenpak-* model entries\n  {_CONTINUE_DEPRECATED}"
        )
    return (
        f"  File:  {config_json}\n"
        f"  Will add/update tokenpak-sonnet, tokenpak-opus, tokenpak-gpt4o entries\n"
        f"  {_CONTINUE_DEPRECATED}"
    )


# ---------------------------------------------------------------------------
# Verify functions — post-apply quick check (returns (ok, message))
# ---------------------------------------------------------------------------


def _verify_claude_code(proxy_url: str) -> tuple[bool, str]:
    try:
        from tokenpak.cli.commands.install import _read_settings

        settings = _read_settings()
        got = settings.get("env", {}).get("ANTHROPIC_BASE_URL", "")
        if got == proxy_url:
            return (True, f"ANTHROPIC_BASE_URL={_shown(got)} — proxy route active")
        return (False, f"ANTHROPIC_BASE_URL={_shown(got)!r} (expected {_shown(proxy_url)!r})")
    except Exception as exc:
        return (False, f"verify read failed: {exc}")


def _verify_cursor(proxy_url: str) -> tuple[bool, str]:
    try:
        p = _cursor_settings_path()
        if p is None or not p.exists():
            return (False, "Cursor settings.json not found after apply")
        import json as _json

        config = _json.loads(p.read_text(encoding="utf-8"))
        got = config.get("cursor.general.anthropicBaseUrl", "")
        if got == proxy_url:
            return (True, f"cursor.general.anthropicBaseUrl={_shown(got)} — proxy route active")
        return (
            False,
            f"cursor.general.anthropicBaseUrl={_shown(got)!r} (expected {_shown(proxy_url)!r})",
        )
    except Exception as exc:
        return (False, f"verify read failed: {exc}")


def _verify_aider(proxy_url: str) -> tuple[bool, str]:
    conf = Path.home() / ".aider.conf.yml"
    if not conf.exists():
        return (False, ".aider.conf.yml not found after apply")
    try:
        import yaml

        settings = yaml.safe_load(conf.read_bytes()) or {}
        if "anthropic-api-base" in settings:
            return (
                False,
                "Aider does not start with anthropic-api-base in .aider.conf.yml; "
                "run `tokenpak integrate aider --apply`",
            )
        variables = settings.get("set-env") or []
        found = dict(
            item.split("=", 1) for item in variables if isinstance(item, str) and "=" in item
        )
        for name, got, expected in (
            ("openai-api-base", settings.get("openai-api-base"), proxy_url.rstrip("/") + "/v1"),
            ("ANTHROPIC_API_BASE in set-env", found.get("ANTHROPIC_API_BASE"), proxy_url),
        ):
            if got != expected:
                shown = _shown(got) if isinstance(got, str) else "(unset)"
                return (False, f"{name}={shown!r} (expected {_shown(expected)!r})")
        return (True, f"OpenAI and Anthropic addresses={_shown(proxy_url)} — proxy route active")
    except Exception as exc:
        return (False, f"verify read failed: {exc}")


def _verify_continue(proxy_url: str) -> tuple[bool, str]:
    config_json = Path.home() / ".continue" / "config.json"
    if not config_json.exists():
        return (False, "Continue config.json not found after apply")
    try:
        from tokenpak._offline_repair import CONTINUE_IGNORED, continue_ignores_json

        if continue_ignores_json():
            return (False, CONTINUE_IGNORED)
        import json as _json

        config = _json.loads(config_json.read_text(encoding="utf-8"))
        tp_models = [
            m
            for m in config.get("models", [])
            if isinstance(m, dict) and str(m.get("title", "")).startswith("tokenpak-")
        ]
        if any(
            m.get("provider") == "anthropic"
            and not str(m.get("apiBase")).rstrip("/").endswith("/v1")
            for m in tp_models
        ):
            return (
                False,
                "The Anthropic tokenpak-* models in config.json do not work: their apiBase needs "
                "/v1 at the end. Run `tokenpak integrate continue --apply`, or add it yourself",
            )
        if tp_models:
            return (True, f"{len(tp_models)} tokenpak-* model entries present — proxy route active")
        return (False, "No tokenpak-* model entries found in config.json")
    except Exception as exc:
        return (False, f"verify read failed: {exc}")


# ---------------------------------------------------------------------------
# Revert — restore most recent backup atomically (write-temp + rename)
# ---------------------------------------------------------------------------


def _surgical_revert_cursor(target: Path, bak: Path) -> ApplyResult:
    """Restore only TokenPak-managed Cursor keys while preserving intervening edits."""
    try:
        current = _load_json_dict(target)
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary=f"Could not parse current {target} for safe revert — left unchanged.",
            error=str(exc),
            backup_path=str(bak),
            rollback_cmd=f"cp {bak} {target}",
        )
    original = _load_json_dict(bak)
    changes: list[str] = []
    for key in _CURSOR_MANAGED_KEYS:
        if key in original:
            if current.get(key) != original[key]:
                current[key] = original[key]
                changes.append(f"restored {key} from {bak.name}")
        elif key in current:
            current.pop(key, None)
            changes.append(f"removed {key}")
    _atomic_write_text(target, json.dumps(current, indent=2) + "\n")
    return ApplyResult(
        ok=True,
        summary=f"Reverted TokenPak settings in {target} from {bak.name} (other edits preserved).",
        changes=changes or [f"verified TokenPak keys in {target} match {bak.name}"],
        backup_path=str(bak),
    )


def _surgical_revert_claude_code(
    target: Path,
    bak: Optional[Path],
    *,
    _locked_snapshot: Optional[tuple[dict[str, Any], Optional[bytes]]] = None,
    _validated_backup_out: Optional[list[tuple[bytes, dict[str, Any]]]] = None,
) -> Optional[ApplyResult]:
    """Use this apply's snapshot, even if a later or older backup is present."""
    import hashlib
    from contextlib import nullcontext

    from tokenpak.cli.commands.install import (
        _INSTALLED_BASE_URL_KEY,
        _INSTALLED_MODE_KEY,
        _INSTALLED_OPENAI_BASE_URL_KEY,
        _INSTALLED_OPENAI_ROUTE_KEY,
        _UNKNOWN_MODE_NOTE,
        MODE_PROFILE_MAP,
        ClaudeSettingsError,
        _all_recorded_digests,
        _atomic_write_settings,
        _backup_settings,
        _claude_settings_lock,
        _format_retired_route_marker,
        _legacy_unverified_mode_record,
        _load_settings_snapshot,
        _malformed_provenance_marker,
        _mode_evidence,
        _ModeRecoveryError,
        _openai_recorded_digests,
        _openai_route_evidence,
        _owns_openai_base_url,
        _routing_backup_stamp,
        _undo_integrated_mode,
        _verified_backup_digest,
        _verify_retained_backup_digest,
    )
    from tokenpak.cli.commands.uninstall import _is_default_claude_endpoint, _owns_base_url

    lock_ctx = nullcontext() if _locked_snapshot is not None else _claude_settings_lock(target)
    with lock_ctx:
        if _locked_snapshot is not None:
            current, expected_bytes = _locked_snapshot
        else:
            current, expected_bytes = _load_settings_snapshot(target)
        if expected_bytes is None:
            return ApplyResult(
                ok=True, summary="Kept the user's removed Claude Code settings file."
            )
        bad_marker = _malformed_provenance_marker(current)
        if bad_marker is not None:
            raise _ModeRecoveryError(
                f"Malformed or contradictory {bad_marker} provenance marker in {target.name}; "
                "refusing automatic revert."
            )
        stamp = _routing_backup_stamp(current)
        has_legacy = _legacy_unverified_mode_record(current) is not None
        if stamp is not None:
            if stamp == "0":
                # First apply created the file. Preserve any later user keys.
                bak = None
            else:
                bak = target.with_name(f"{target.name}.bak.{stamp}")
                if not bak.is_file() or bak.is_symlink():
                    suffix = f" {_UNKNOWN_MODE_NOTE}" if has_legacy else ""
                    raise ValueError(f"Restore the missing backup {bak.name} and retry.{suffix}")
        elif bak is None:
            return None

        backup_bytes: Optional[bytes] = None
        if bak is not None:
            if bak.is_symlink() or not bak.is_file():
                raise ValueError(f"Backup {bak.name} is not a regular file.")
            backup_bytes = bak.read_bytes()
            try:
                original = json.loads(backup_bytes)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
                raise ValueError(f"Backup {bak.name} is not valid JSON: {exc}") from exc
            if not isinstance(original, dict):
                raise ValueError(
                    f"expected a JSON object at the top level, found {type(original).__name__}"
                )
            bad_orig = _malformed_provenance_marker(original)
            if bad_orig is not None:
                raise _ModeRecoveryError(
                    f"Malformed or contradictory {bad_orig} provenance marker in {bak.name}; "
                    "refusing automatic revert."
                )
        else:
            original = {}
        source = bak.name if bak else "the initial empty settings"
        if (
            bak
            and bak.suffix == ".bak"
            and not {"env", "permissions"}.intersection(current.keys() | original.keys())
        ):
            if current:
                # Nothing here is from TokenPak, so every setting is the user's.
                return ApplyResult(
                    ok=True,
                    summary="Kept settings without a TokenPak routing record.",
                    backup_path=str(bak),
                )
            if _validated_backup_out is not None and backup_bytes is not None:
                _validated_backup_out.append((backup_bytes, original))
            return None

        orig_env = original.get("env") if isinstance(original.get("env"), dict) else {}
        route_keys = {"ANTHROPIC_BASE_URL", _INSTALLED_BASE_URL_KEY, "TOKENPAK_PROFILE"}
        # Retain legacy recovery ONLY for pre-route-stamp routing-only reinstalls
        # (never modern `route:<ts>` intermediate backups, so an exhausted undo
        # chain stays idempotent and never reinstalls an earlier proxy).
        if (
            not current
            and set(original) == {"env"}
            and set(orig_env) == route_keys
            and _owns_base_url(orig_env)
        ):
            if _validated_backup_out is not None and backup_bytes is not None:
                _validated_backup_out.append((backup_bytes, original))
            return None
        if stamp is not None:
            _verify_retained_backup_digest(current, target, stamp, backup_bytes)
        before_current = deepcopy(current)
        before_ev = _mode_evidence(current)
        before_digests = _all_recorded_digests(before_current)

        def _verify_backup_digest_on_disk(d_stamp: str, recorded_hash: str, label: str) -> None:
            if d_stamp == "0":
                return
            d_bak = target.with_name(f"{target.name}.bak.{d_stamp}")
            if d_bak.is_symlink() or not d_bak.is_file():
                raise _ModeRecoveryError(
                    f"Backup {d_bak.name} is unavailable; cannot verify {label}."
                )
            # Always re-read fresh bytes from disk (never trusting stale
            # cached backup_bytes) so post-read mutations fail closed before commit.
            fresh_bytes = d_bak.read_bytes()
            if d_stamp == stamp and backup_bytes is not None and fresh_bytes != backup_bytes:
                raise _ModeRecoveryError(
                    f"Settings backup {d_bak.name} changed during revert; "
                    "restore the original backup and retry revert."
                )
            if hashlib.sha256(fresh_bytes).hexdigest() != recorded_hash:
                raise _ModeRecoveryError(
                    f"Settings backup {d_bak.name} does not match recorded {label} digest; "
                    "restore the original backup and retry revert."
                )

        def _validate_post_revert_receipts(candidate_doc: dict[str, Any]) -> None:
            """Validate combined post-revert receipts and verify every surviving OpenAI digest."""
            bad_after = _malformed_provenance_marker(candidate_doc)
            if bad_after is not None:
                raise _ModeRecoveryError(
                    f"Post-revert {bad_after} provenance marker is malformed or contradictory; "
                    "refusing automatic revert."
                )
            # Revalidate the active revert backup fresh from disk before
            # creating any pre-retirement backup or committing live settings.json.
            if bak is not None and backup_bytes is not None:
                if bak.is_symlink() or not bak.is_file() or bak.read_bytes() != backup_bytes:
                    raise _ModeRecoveryError(
                        f"Settings backup {bak.name} changed during revert; "
                        "restore the original backup and retry revert."
                    )
            for d_stamp, recorded_hash in _openai_recorded_digests(candidate_doc).items():
                _verify_backup_digest_on_disk(d_stamp, recorded_hash, "OpenAI provenance")

        def _ensure_surviving_openai_provenance(target_env: dict[str, Any]) -> None:
            """Preserve, upgrade, verify, or backfill."""
            if _INSTALLED_OPENAI_ROUTE_KEY in target_env:
                # Upgrade stamp-only pre-R14 OpenAI receipts
                # (`route:<o_stamp>`) using ONLY previously recorded verified digest
                # evidence. If none exists for a nonzero stamp, refuse automatic revert
                # fail-closed instead of leaving an unverified receipt behind.
                o_ev = _openai_route_evidence({"env": target_env})
                if o_ev is not None and o_ev[0] != "0":
                    o_stamp = o_ev[0]
                    if o_stamp not in o_ev[1]:
                        verified_hash = before_digests.get(o_stamp)

                        def _merge_digest(candidate: Optional[str]) -> None:
                            nonlocal verified_hash
                            if candidate is None:
                                return
                            if verified_hash is not None and verified_hash != candidate:
                                raise _ModeRecoveryError(
                                    f"Contradictory digest evidence for "
                                    f"{target.name}.bak.{o_stamp}; refusing automatic revert."
                                )
                            verified_hash = candidate

                        _merge_digest(_all_recorded_digests(original).get(o_stamp))
                        _merge_digest(_openai_recorded_digests(original).get(o_stamp))
                        from .uninstall import _list_all_backups

                        try:
                            stamped_files, _legacy = _list_all_backups(target)
                        except OSError:
                            stamped_files = []
                        o_ts = int(o_stamp)
                        for ts, cand in stamped_files:
                            if ts <= o_ts or cand.is_symlink() or not cand.is_file():
                                continue
                            try:
                                cand_doc, cand_raw = _load_settings_snapshot(cand)
                            except (ClaudeSettingsError, OSError, RecursionError):
                                continue
                            if cand_raw is None:
                                continue
                            _merge_digest(_all_recorded_digests(cand_doc).get(o_stamp))
                            _merge_digest(_openai_recorded_digests(cand_doc).get(o_stamp))
                        if verified_hash is None:
                            raise _ModeRecoveryError(
                                f"Cannot verify surviving OpenAI provenance: "
                                f"{_INSTALLED_OPENAI_ROUTE_KEY}=route:{o_stamp} has no "
                                "recorded backup digest; refusing automatic revert."
                            )
                        _verify_backup_digest_on_disk(o_stamp, verified_hash, "OpenAI provenance")
                        target_env[_INSTALLED_OPENAI_ROUTE_KEY] = f"route:{o_stamp}:{verified_hash}"
                    else:
                        # Verify EVERY surviving nonzero OpenAI digest (both latest
                        # and first in five-field OpenAI route markers) before commit.
                        for d_stamp, recorded_hash in o_ev[1].items():
                            _verify_backup_digest_on_disk(
                                d_stamp, recorded_hash, "OpenAI provenance"
                            )
                return

            if not (
                _owns_openai_base_url(target_env) or _INSTALLED_OPENAI_BASE_URL_KEY in target_env
            ):
                return

            if stamp is None:
                return
            if stamp == "0":
                target_env[_INSTALLED_OPENAI_ROUTE_KEY] = "route:0"
                return

            # Never bless a Claude-only backup that captured a temporary
            # non-empty unrouted OpenAI gateway alongside an active OpenAI receipt. Trace
            # back to the earlier origin so uninstall catches the intermediate snapshot.
            cur_doc = original
            cur_stamp = stamp
            cur_bytes = backup_bytes
            seen_stamps = {stamp}
            while True:
                c_env = cur_doc.get("env") if isinstance(cur_doc.get("env"), dict) else {}
                raw_openai_url = c_env.get("OPENAI_BASE_URL")
                has_nonempty_unowned_openai = (
                    not _owns_openai_base_url(c_env)
                    and isinstance(raw_openai_url, str)
                    and bool(raw_openai_url.strip())
                )
                captured_temp_openai = has_nonempty_unowned_openai and (
                    _INSTALLED_OPENAI_BASE_URL_KEY in c_env
                    or _routing_backup_stamp(cur_doc) is not None
                    or _owns_base_url(c_env)
                )
                if not captured_temp_openai:
                    if cur_stamp == "0":
                        target_env[_INSTALLED_OPENAI_ROUTE_KEY] = "route:0"
                    elif cur_bytes is not None:
                        target_env[_INSTALLED_OPENAI_ROUTE_KEY] = (
                            f"route:{cur_stamp}:{hashlib.sha256(cur_bytes).hexdigest()}"
                        )
                    else:
                        target_env[_INSTALLED_OPENAI_ROUTE_KEY] = f"route:{cur_stamp}"
                    return
                prev_s = _routing_backup_stamp(cur_doc)
                if prev_s is None or prev_s in seen_stamps:
                    raise _ModeRecoveryError(
                        "Cannot verify surviving OpenAI provenance: Claude backup captured "
                        "an unrouted OPENAI_BASE_URL without a verifiable earlier origin."
                    )
                if prev_s == "0":
                    target_env[_INSTALLED_OPENAI_ROUTE_KEY] = "route:0"
                    return
                if int(prev_s) >= int(cur_stamp):
                    raise _ModeRecoveryError(
                        "Cannot verify surviving OpenAI provenance: non-monotonic backup "
                        f"chain at {target.name}.bak.{cur_stamp}."
                    )
                seen_stamps.add(prev_s)
                prev_bak = target.with_name(f"{target.name}.bak.{prev_s}")
                if prev_bak.is_symlink() or not prev_bak.is_file():
                    raise _ModeRecoveryError(
                        f"Restore the missing backup {prev_bak.name} and retry."
                    )
                prev_doc, prev_raw = _load_settings_snapshot(prev_bak)
                if prev_raw is None:
                    raise _ModeRecoveryError(
                        f"Restore the missing backup {prev_bak.name} and retry."
                    )
                bad_prev = _malformed_provenance_marker(prev_doc)
                if bad_prev is not None:
                    raise _ModeRecoveryError(
                        f"Malformed or contradictory {bad_prev} provenance marker in "
                        f"{prev_bak.name}; refusing automatic revert."
                    )
                prev_actual = hashlib.sha256(prev_raw).hexdigest()
                for dmap in (_all_recorded_digests(cur_doc), _openai_recorded_digests(cur_doc)):
                    expected_prev = dmap.get(prev_s)
                    if expected_prev is not None and prev_actual != expected_prev:
                        raise _ModeRecoveryError(
                            f"Settings backup {prev_bak.name} was modified after "
                            "installation; restore the original backup and retry revert."
                        )
                cur_doc = prev_doc
                cur_stamp = prev_s
                cur_bytes = prev_raw

        orig_mode_marker = (
            current["env"].get(_INSTALLED_MODE_KEY)
            if isinstance(current.get("env"), dict)
            else None
        )
        preserved_marker = (
            _format_retired_route_marker(before_ev)
            if before_ev is not None
            else (
                orig_mode_marker
                if isinstance(orig_mode_marker, str)
                else (f"route:{stamp}" if stamp is not None else None)
            )
        )
        changes: list[str] = []
        mode_note = _undo_integrated_mode(
            current, original, backup_bytes=backup_bytes, settings_path=target
        )
        if mode_note:
            changes.append(mode_note)
        cur_env = current.get("env")
        if not isinstance(cur_env, dict) or _INSTALLED_BASE_URL_KEY not in cur_env:
            if (
                preserved_marker is not None
                and isinstance(cur_env, dict)
                and _mode_evidence(current) is None
                and _owns_base_url(cur_env)
            ):
                # Revert did not remove the surviving managed Claude route (e.g.
                # default-proxy `setup` without TOKENPAK_INSTALLED_BASE_URL); keep
                # its current routing provenance without clobbering any restored
                # active 5-field permission ownership record.
                cur_env[_INSTALLED_MODE_KEY] = preserved_marker
            if isinstance(cur_env, dict):
                _ensure_surviving_openai_provenance(cur_env)
            # Validate combined post-revert receipts and every
            # surviving nonzero digest BEFORE creating any pre-retirement backup
            # or committing live settings.json.
            _validate_post_revert_receipts(current)
            if current != before_current:
                pre_bak: Optional[Path] = None
                try:
                    if before_ev is not None and _mode_evidence(current) is None:
                        pre_bak = _backup_settings(target, expected_bytes=expected_bytes)
                        # Verify pre_bak INSIDE cleanup try so immediate
                        # corruption unlinks pre_bak instead of stranding a corrupt file.
                        _verified_backup_digest(pre_bak, expected_bytes)

                    def _final_validate() -> None:
                        _validate_post_revert_receipts(current)
                        if pre_bak is not None:
                            _verified_backup_digest(pre_bak, expected_bytes)

                    # Revalidate active backup bytes, surviving OpenAI
                    # digests, and pre_bak inside the final before_replace callback.
                    _atomic_write_settings(
                        current,
                        target,
                        expected_bytes=expected_bytes,
                        trailing_newline=True,
                        before_replace=_final_validate,
                    )
                except BaseException:
                    if pre_bak is not None:
                        pre_bak.unlink(missing_ok=True)
                    raise
            return ApplyResult(
                ok=True,
                summary="Kept settings without a TokenPak routing record.",
                changes=changes,
                backup_path=str(bak) if bak else None,
            )
        owned = _owns_base_url(cur_env)
        remaining_endpoint = (
            orig_env.get("ANTHROPIC_BASE_URL") if owned else cur_env.get("ANTHROPIC_BASE_URL")
        )
        endpoint_source = orig_env if owned else cur_env
        keep_record = (
            _is_default_claude_endpoint(remaining_endpoint)
            and _INSTALLED_BASE_URL_KEY in endpoint_source
            and not _owns_base_url(endpoint_source)
        )
        for key in ("ANTHROPIC_BASE_URL", _INSTALLED_BASE_URL_KEY, "TOKENPAK_PROFILE"):
            if key == "ANTHROPIC_BASE_URL" and not owned:
                continue
            if key == _INSTALLED_BASE_URL_KEY and keep_record:
                cur_env[key] = endpoint_source[key]
                continue
            if key == "TOKENPAK_PROFILE" and cur_env.get(key) not in MODE_PROFILE_MAP.values():
                continue
            if key in orig_env:
                if cur_env.get(key) != orig_env[key]:
                    cur_env[key] = orig_env[key]
                    changes.append(f"restored env.{key} from {source}")
            elif key in cur_env:
                cur_env.pop(key, None)
                changes.append(f"removed env.{key}")
        # Keep Claude's undo position independent of surviving OpenAI routing.
        # Only preserve Claude provenance when Claude routing itself remains
        # active without a marker; upgrade/backfill surviving OpenAI provenance
        # via TOKENPAK_INSTALLED_OPENAI_ROUTE without hijacking Claude's marker.
        if (
            preserved_marker is not None
            and _INSTALLED_MODE_KEY not in cur_env
            and _owns_base_url(cur_env)
        ):
            cur_env[_INSTALLED_MODE_KEY] = preserved_marker
        _ensure_surviving_openai_provenance(cur_env)
        if not cur_env and "env" not in original:
            current.pop("env", None)

        # Validate combined post-revert receipts before
        # staging AND revalidate fresh from disk inside the final before_replace callback.
        _validate_post_revert_receipts(current)

        _atomic_write_settings(
            current,
            target,
            expected_bytes=expected_bytes,
            trailing_newline=True,
            before_replace=lambda: _validate_post_revert_receipts(current),
        )
    return ApplyResult(
        ok=True,
        summary=f"Reverted TokenPak settings in {target} from {source} (other edits preserved).",
        changes=changes or [f"verified TokenPak keys in {target} match {source}"],
        backup_path=str(bak) if bak else None,
    )


def _revert_integration(integration: Integration) -> ApplyResult:
    """Revert TokenPak changes using verified evidence without clobbering user edits."""
    if integration.backup_locator is None:
        return ApplyResult(
            ok=False,
            summary=f"--revert not supported for {integration.label} (no backup convention).",
            error="no_backup_locator",
        )
    if integration.key in ("continue", "aider", "cursor"):
        from tokenpak._offline_repair import (
            _custom_record,
            _revert_owned,
            _verified,
        )
        from tokenpak._offline_repair import (
            _json as _repair_json,
        )
        from tokenpak._offline_repair import (
            _original_backup as _repair_original_backup,
        )
        from tokenpak._offline_repair import (
            _paths as _repair_paths,
        )
        from tokenpak._offline_repair import (
            _plain as _repair_plain,
        )
        from tokenpak._offline_repair import (
            _read as _repair_read,
        )

        cursor_target: Optional[Path] = None
        cursor_receipt_bak: Optional[Path] = None
        if integration.key == "cursor":
            try:
                cursor_target = _cursor_settings_path()
            except (OSError, ValueError):
                return ApplyResult(
                    ok=False,
                    summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                    error="manual_review",
                )
            if cursor_target is None:
                return ApplyResult(
                    ok=True,
                    summary="Nothing to revert — Cursor settings directory not found.",
                )
            # Validate paths and receipt evidence BEFORE any legacy backup discovery.
            try:
                _, cursor_receipt = _repair_paths("cursor", target=cursor_target)
                target_exists = _repair_plain(cursor_target)
                receipt_exists = _repair_plain(cursor_receipt)
            except (OSError, ValueError):
                return ApplyResult(
                    ok=False,
                    summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                    error="manual_review",
                )
            if receipt_exists:
                try:
                    rec_bytes = _repair_read(cursor_receipt)
                    rec_obj = json.loads(rec_bytes)
                    if (
                        isinstance(rec_obj, dict)
                        and _repair_json(rec_obj) == rec_bytes
                        and rec_obj.get("state") in ("installed", "partial", "repairing", "custom")
                    ):
                        cursor_receipt_bak, _ = _repair_original_backup(cursor_target, rec_obj)
                except (OSError, ValueError, RecursionError):
                    cursor_receipt_bak = None
            if not target_exists:
                if receipt_exists:
                    try:
                        rec_bytes = _repair_read(cursor_receipt)
                        rec = json.loads(rec_bytes)
                        if not isinstance(rec, dict) or _repair_json(rec) != rec_bytes:
                            raise ValueError("unverified receipt")
                        state = rec.get("state")
                        if state == "installed":
                            _verified("cursor", rec, target=cursor_target)
                        elif state == "custom":
                            if _custom_record("cursor", rec_bytes) is None:
                                raise ValueError("unverified custom receipt")
                        elif state == "restored":
                            current_hash = rec.get("current")
                            if (
                                set(rec) != {"client", "state", "current"}
                                or rec.get("client") != "cursor"
                                or not isinstance(current_hash, str)
                                or not re.fullmatch(r"[a-f0-9]{64}", current_hash)
                            ):
                                raise ValueError("unverified restored receipt")
                        else:
                            raise ValueError("unverified receipt state")
                    except (OSError, ValueError, RecursionError):
                        return ApplyResult(
                            ok=False,
                            summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                            error="manual_review",
                        )
                    return ApplyResult(
                        ok=True,
                        summary="Kept the user's removed Cursor settings file.",
                        backup_path=str(cursor_receipt_bak) if cursor_receipt_bak else None,
                    )
                existing_bak = _latest_file_backup(cursor_target)
                if existing_bak is not None:
                    return ApplyResult(
                        ok=False,
                        summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                        error="manual_review",
                        backup_path=str(existing_bak),
                    )
                return ApplyResult(
                    ok=True,
                    summary="Nothing to revert — no backup found for Cursor.",
                )

        try:
            restored = _revert_owned(integration.key, target=cursor_target)
        except (OSError, ValueError, RecursionError):
            # Refused path validation or unreadable state: fail closed immediately
            # without calling legacy backup discovery.
            return ApplyResult(
                ok=False,
                summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                error="manual_review",
                backup_path=str(cursor_receipt_bak) if cursor_receipt_bak else None,
            )
        if restored is True:
            return ApplyResult(
                ok=True,
                summary=f"Reverted owned {integration.label} settings.",
                backup_path=str(cursor_receipt_bak) if cursor_receipt_bak else None,
            )
        if restored is False:
            # Invalid/partial receipt or unreceipted managed route keys remain:
            # fail closed immediately without legacy backup discovery.
            return ApplyResult(
                ok=False,
                summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                error="manual_review",
                backup_path=str(cursor_receipt_bak) if cursor_receipt_bak else None,
            )
        # restored is None: no receipt and no managed route keys in the target.
        # Only now check for an orphan legacy backup.
        existing_bak = (
            _latest_file_backup(cursor_target)
            if integration.key == "cursor" and cursor_target is not None
            else integration.backup_locator()
        )
        if existing_bak is not None:
            return ApplyResult(
                ok=False,
                summary="Partial revert. Inspect the client with tokenpak-repair before continuing.",
                error="manual_review",
                backup_path=str(existing_bak),
            )
        return ApplyResult(
            ok=True,
            summary=f"Nothing to revert — no backup found for {integration.label}.",
        )
    bak = integration.backup_locator()
    if bak is None:
        if integration.key == "claude-code":
            from tokenpak.cli.commands.install import _settings_path

            target = _settings_path()
            try:
                if target.is_file():
                    result = _surgical_revert_claude_code(target, None)
                    if result is not None:
                        return result
            except (OSError, ValueError) as exc:
                return ApplyResult(ok=False, summary="Claude Code revert failed.", error=str(exc))
        return ApplyResult(
            ok=True,
            summary=f"Nothing to revert — no backup found for {integration.label}.",
        )
    from tokenpak.cli.commands.install import (
        _atomic_replacement,
        _claude_settings_lock,
        _legacy_unverified_mode_record,
        _load_settings_snapshot,
        _mode_record,
        _SettingsChangedError,
    )

    target = _target_from_backup(bak)
    try:
        if integration.key == "claude-code":
            with _claude_settings_lock(target):
                if not target.exists():
                    return ApplyResult(
                        ok=True, summary="Kept the user's removed Claude Code settings file."
                    )
                current, expected_bytes = _load_settings_snapshot(target)
                if expected_bytes is None:
                    return ApplyResult(
                        ok=True, summary="Kept the user's removed Claude Code settings file."
                    )
                validated_backup: list[tuple[bytes, dict[str, Any]]] = []
                surgical = _surgical_revert_claude_code(
                    target,
                    bak,
                    _locked_snapshot=(current, expected_bytes),
                    _validated_backup_out=validated_backup,
                )
                if surgical is not None:
                    return surgical

                # Carry the exact validated backup bytes from surgical
                # classification (never re-reading bak from disk as a new baseline).
                if not validated_backup:
                    return ApplyResult(
                        ok=False,
                        summary=(
                            "Partial revert. Review Claude Code permissions and settings "
                            "manually before restoring the backup."
                        ),
                        error="manual_review",
                        backup_path=str(bak),
                    )
                bak_bytes, bak_obj = validated_backup[0]
                has_mode_or_perms = (
                    "permissions" in current
                    or _mode_record(current) is not None
                    or _legacy_unverified_mode_record(current) is not None
                    or not isinstance(bak_obj, dict)
                    or "permissions" in bak_obj
                    or _mode_record(bak_obj) is not None
                    or _legacy_unverified_mode_record(bak_obj) is not None
                )
                if has_mode_or_perms:
                    return ApplyResult(
                        ok=False,
                        summary=(
                            "Partial revert. Review Claude Code permissions and settings "
                            "manually before restoring the backup."
                        ),
                        error="manual_review",
                        backup_path=str(bak),
                    )

                def _check_unchanged() -> None:
                    live = target.read_bytes() if target.exists() else None
                    if live != expected_bytes:
                        raise _SettingsChangedError(
                            "Claude Code settings.json changed during revert; no changes were written."
                        )
                    if bak.is_symlink() or not bak.is_file() or bak.read_bytes() != bak_bytes:
                        raise _SettingsChangedError(
                            "Claude Code backup changed during revert; no changes were written."
                        )

                with _atomic_replacement(target, before_replace=_check_unchanged) as tmp:
                    with tmp.open("wb") as staged:
                        staged.write(bak_bytes)
                        staged.flush()
                        os.fsync(staged.fileno())
        else:
            with _atomic_replacement(target) as tmp:
                shutil.copy2(bak, tmp)
        return ApplyResult(
            ok=True,
            summary=f"Reverted {target} from {bak.name}.",
            changes=[f"restored {target} from {bak}"],
            backup_path=str(bak),
        )
    except Exception as exc:
        return ApplyResult(
            ok=False,
            summary=f"Revert failed for {integration.label}.",
            error=str(exc),
            backup_path=str(bak),
        )


# ---------------------------------------------------------------------------
# Guided interactive form (TTY + no --apply + no --no-tui)
# ---------------------------------------------------------------------------

# Keys whose applier is None or whose config is not directly writable.
_PRINT_ONLY_KEYS: frozenset[str] = frozenset(
    {"cline", "codex", "antigravity", "gemini", "openai-sdk", "anthropic-sdk", "litellm"}
)


def _tty_confirm(prompt: str, default: bool = True) -> bool:
    """Readline-style [Y/n] prompt. Returns the default on a bare Enter.

    EOF is **not** consent. ``readline()`` returns ``""`` at end-of-stream and
    ``"\\n"`` for a bare Enter; stripping first collapsed the two, so an
    exhausted stdin (CI runner with a pty, ``tmux send-keys``, an agent
    harness) read as "user accepted the default" and silently wrote to a
    user-owned config file. Inspect the raw value before stripping.
    """
    hint = "[Y/n]" if default else "[y/N]"
    sys.stdout.write(f"\n  {prompt} {hint}: ")
    sys.stdout.flush()
    try:
        raw = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        return False
    if raw == "":  # EOF — no answer was given, so nothing is confirmed.
        return False
    line = raw.strip().lower()
    if not line:  # Bare Enter — accept the default shown in the hint.
        return default
    return line in ("y", "yes")


def _older_routes(integration: Integration, proxy_url: str) -> list[str]:
    """The lines without a record that this installation would replace.

    Only Aider has such a replacement. For Continue, entries without a record are refused.
    """
    if integration.key != "aider":
        return []
    from tokenpak._offline_repair import plan_replacement

    try:
        plan = plan_replacement(proxy_url, lambda raw: _check_aider_gateway(raw, None, proxy_url))
    except (OSError, ValueError):
        return []  # The installation refuses too.
    if plan is None or plan[1] is None:
        return []
    return [r.text for r in sorted(plan[1].routes, key=lambda r: r.place) if r.written]


def _run_guided_form(integration: Integration, proxy_url: str) -> int:
    """Interactive guided integration form (TTY path, no --apply, no --no-tui)."""
    print()
    print(f"  TOKENPAK integrate — {integration.label}  (guided)")
    print("  " + "─" * 42)

    try:
        loc = integration.detector()
    except Exception:
        loc = None
    if loc:
        print(f"  Detected   {loc}")
    else:
        print("  Detected   (not installed on this host — instructions still apply)")

    is_print_only = integration.key in _PRINT_ONLY_KEYS or integration.applier is None

    if is_print_only:
        print()
        print(f"  ⚠  {integration.label} needs a manual step (auto-apply not available).")
        print()
        for ln in integration.instructions(_url_or_placeholder(proxy_url)).splitlines():
            print("  " + ln)
        print()
        print("  Tip: run  tokenpak status  after following the steps above.")
        return 0

    # Preview intended change
    if integration.preview_fn:
        print()
        print("  Intended change:")
        for ln in integration.preview_fn(proxy_url).splitlines():
            print(ln)

    older = _older_routes(integration, proxy_url)
    if older:
        print()
        print("  These lines would be replaced. TokenPak cannot prove that it wrote them:")
        for ln in older:
            print(f"    {ln}")
        confirmed = _tty_confirm(f"Replace them for {integration.label}?", default=False)
    else:
        confirmed = _tty_confirm(f"Apply configuration for {integration.label}?")
    if not confirmed:
        print("  Cancelled — no changes made.")
        return 0
    if _older_routes(integration, proxy_url) != older:
        print("  The settings changed after the question. Nothing was changed. Run this again.")
        return 1

    # Apply
    try:
        result = integration.applier(proxy_url)  # type: ignore[misc]  # applier is Optional[Callable] on the dataclass; the is_print_only guard above proves it is set here but mypy can't see that narrowing
    except Exception as exc:  # pragma: no cover
        result = ApplyResult(ok=False, summary="applier raised unexpectedly", error=str(exc))

    print(_render_apply(integration, result))
    if not result.ok:
        return 1

    # Post-apply verify
    if integration.verify_fn:
        ok, msg = integration.verify_fn(proxy_url)
        badge = "✅" if ok else "✖"
        print(f"  Verify     {badge} {msg}")
    else:
        print("  Verify     run  tokenpak status  to confirm proxy traffic is flowing")

    if result.backup_path and integration.key not in ("aider", "continue"):
        print()
        print(f"  To revert:  tokenpak integrate {integration.key} --revert")

    print()
    return 0


# ---------------------------------------------------------------------------
# Permission tiers (claude-code / codex only)
#
# Persistent trust level (strict/standard/auto → client config) vs per-client
# launcher defaults. ``fleet`` remains a legacy full-bypass-for-both alias. See
# tokenpak/cli/commands/permissions.py for the canonical mapping + write
# discipline. Tier handling only engages when the invoking argparse
# namespace carries a ``tier`` attribute — the real CLI parser always sets
# it; legacy programmatic callers without the attribute keep the exact
# pre-tier behavior.
# ---------------------------------------------------------------------------

_TIER_CLIENTS: frozenset[str] = frozenset({"claude-code", "codex"})
_KEEP_TIER = ""


def _prompt_tier() -> Optional[str]:
    """Interactive tier picker (TTY path). Returns None on cancel."""
    from tokenpak.cli.commands.permissions import (
        ALL_TIERS,
        TIER_DESCRIPTIONS,
    )

    print()
    print("  Permission tier:")
    for i, t in enumerate(ALL_TIERS, 1):
        print(f"    {i}. {t:<8} — {TIER_DESCRIPTIONS[t]}")
    sys.stdout.write(f"  Choose [1-{len(ALL_TIERS)}] (Enter keeps your current permissions): ")
    sys.stdout.flush()
    try:
        line = sys.stdin.readline().strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None
    if not line:
        return _KEEP_TIER
    if line in ALL_TIERS:
        return line
    if line.isdigit() and 1 <= int(line) <= len(ALL_TIERS):
        return ALL_TIERS[int(line) - 1]
    print(f"  Unrecognized choice {line!r} — cancelled, no tier applied.")
    return None


def _resolve_apply_tier(args: argparse.Namespace, client_key: str) -> Optional[str]:
    """Resolve the tier for an --apply run. Returns None when aborted.

    Flag wins, otherwise prompt on a TTY. No choice keeps existing permissions.
    The tier ``auto`` and the legacy ``fleet`` alias always
    require explicit confirmation (TTY prompt or --yes) and print a warning
    first.
    """
    tier = getattr(args, "tier", None)
    interactive = (
        _is_interactive()
        and not _is_no_tui()
        and not os.environ.get("TOKENPAK_NONINTERACTIVE")
        and not os.environ.get("CI")
        and os.environ.get("TERM", "") != "dumb"
    )
    if tier is None:
        if interactive:
            tier = _prompt_tier()
            if tier is None:
                return None
        else:
            return _KEEP_TIER
    if tier == "fleet":
        from tokenpak.cli.commands.permissions import (
            _FLEET_WARNING,
            CLIENTS,
            _launcher_warning_lines,
            _print_launcher_warnings,
        )

        print(f"tokenpak WARNING: {_FLEET_WARNING}", file=sys.stderr)
        _print_launcher_warnings(_launcher_warning_lines("full-bypass", list(CLIENTS)))
        if getattr(args, "yes", False):
            return "fleet"
        if interactive:
            if _tty_confirm(
                "Set full-bypass for both TokenPak launchers?",
                default=False,
            ):
                return "fleet"
            print("  Cancelled — fleet mode unchanged.")
            return None
        print("integrate: --tier fleet requires --yes in non-interactive mode (explicit opt-in).")
        return None
    if tier == "auto":
        from tokenpak.cli.commands.permissions import _confirm_auto_tier

        if not _confirm_auto_tier(
            [client_key],
            command="integrate",
            assume_yes=bool(getattr(args, "yes", False)),
            interactive=interactive,
        ):
            return None
    return tier


def _render_tier_result(client_key: str, title: str, result: Any) -> str:
    """Compact display block for a tier apply outcome."""
    lines: list[str] = [""]
    lines.append(f"  Permission tier — {client_key}  ({title})")
    lines.append("  " + "─" * 40)
    badge = "✅ Applied" if result.ok else "✖ Failed"
    lines.append(f"  {badge}: {result.summary}")
    for c in result.changes:
        lines.append(f"    • {c}")
    if result.backup_path:
        lines.append(f"  Backup    {result.backup_path}")
    if result.rollback_cmd:
        lines.append(f"  Rollback  {result.rollback_cmd}")
    if result.error:
        lines.append(f"  Error     {result.error}")
    return "\n".join(lines)


def _apply_tier_and_render(client_key: str, tier: str, backup_path: Optional[str] = None) -> int:
    """Apply a tier, or the legacy full-bypass launcher alias, and print outcome."""
    from tokenpak.cli.commands import permissions as _perms

    def apply(selected: str) -> Any:
        if client_key == "claude-code":
            # Pin the exact pre-route snapshot. A new settings file had no predecessor.
            stamp = Path(backup_path).suffix[1:] if backup_path else "0"
            return _perms._apply_claude_tier(selected, backup=False, integration_stamp=stamp)
        return _perms.apply_tier(client_key, selected, backup=True)

    if tier == "fleet":
        # This explicit launcher choice does not select a persistent client tier.
        print("\n  Persistent tier unchanged — fleet never persists.")
        _perms.set_fleet_mode(True, f"tokenpak integrate {client_key} --apply --tier fleet")
        print("  ✅ Legacy fleet mode: enabled (full-bypass for both launchers).")
        print(
            "     Every affected launch prints a warning. Configure clients "
            "individually with `tokenpak permissions launcher <mode>`."
        )
        return 0

    result = apply(tier)
    print(_render_tier_result(client_key, f"tier: {tier}", result))
    return 0 if result.ok else 1


# Dynamic registry — add a new client by appending one Integration here.
INTEGRATIONS: list[Integration] = [
    Integration(
        key="claude-code",
        label="Claude Code",
        kind="client",
        detector=_detect_claude_cli,
        instructions=_instr_claude_code,
        applier=_apply_claude_code,
        backup_locator=_bak_claude_code,
        preview_fn=_preview_claude_code,
        verify_fn=_verify_claude_code,
    ),
    Integration(
        key="cursor",
        label="Cursor",
        kind="client",
        detector=_detect_cursor_app,
        instructions=_instr_cursor,
        applier=_apply_cursor,
        backup_locator=_bak_cursor,
        preview_fn=_preview_cursor,
        verify_fn=_verify_cursor,
    ),
    Integration(
        key="cline",
        label="Cline (VS Code extension)",
        kind="client",
        detector=lambda: _detect_vscode_extension("saoudrizwan.claude-dev"),
        instructions=_instr_cline,
        applier=_apply_cline,
    ),
    Integration(
        key="continue",
        label="Continue.dev",
        kind="client",
        detector=lambda: _detect_vscode_extension("continue.continue"),
        instructions=_instr_continue,
        applier=_apply_continue,
        backup_locator=_bak_continue,
        preview_fn=_preview_continue,
        verify_fn=_verify_continue,
    ),
    Integration(
        key="aider",
        label="Aider",
        kind="client",
        detector=_detect_aider,
        instructions=_instr_aider,
        applier=_apply_aider,
        backup_locator=_bak_aider,
        preview_fn=_preview_aider,
        verify_fn=_verify_aider,
    ),
    Integration(
        key="codex",
        label="Codex CLI",
        kind="client",
        detector=_detect_codex_cli,
        instructions=_instr_codex,
    ),
    Integration(
        key="antigravity",
        label="Antigravity (agy / Desktop / IDE)",
        kind="client",
        detector=_detect_antigravity_cli,
        instructions=_instr_antigravity,
    ),
    Integration(
        key="gemini",
        label="Gemini CLI",
        kind="client",
        detector=_detect_gemini_cli,
        instructions=_instr_gemini_cli,
    ),
    Integration(
        key="openai-sdk",
        label="OpenAI Python SDK",
        kind="sdk",
        detector=lambda: _detect_module("openai"),
        instructions=_instr_openai_sdk,
    ),
    Integration(
        key="anthropic-sdk",
        label="Anthropic Python SDK",
        kind="sdk",
        detector=lambda: _detect_module("anthropic"),
        instructions=_instr_anthropic_sdk,
    ),
    Integration(
        key="litellm",
        label="LiteLLM",
        kind="sdk",
        detector=lambda: _detect_module("litellm"),
        instructions=_instr_litellm,
    ),
]


def _find(key: str) -> Optional[Integration]:
    for i in INTEGRATIONS:
        if i.key == key:
            return i
    return None


def _render_listing(proxy_url: str) -> str:
    """List every supported client with detection status."""
    lines: list[str] = [""]
    lines.append("  TOKENPAK integrate")
    lines.append("  " + "─" * 40)
    lines.append(f"  Proxy URL  {_shown(proxy_url)}")
    lines.append("")

    clients = [i for i in INTEGRATIONS if i.kind == "client"]
    sdks = [i for i in INTEGRATIONS if i.kind == "sdk"]

    def _row(integration: Integration) -> str:
        try:
            loc = integration.detector()
        except Exception:
            loc = None
        badge = "✓" if loc else "✗"
        suffix = f"  ({loc})" if loc else "  (not detected)"
        return f"    {badge} {integration.key:14s} {integration.label}{suffix}"

    lines.append("  Clients:")
    for i in clients:
        lines.append(_row(i))
    lines.append("")
    lines.append("  SDKs:")
    for i in sdks:
        lines.append(_row(i))

    # Dynamically append any registered harness adapters not already listed above.
    known_keys = {i.key for i in INTEGRATIONS}
    extra_harnesses = _extra_harness_entries(known_keys)
    if extra_harnesses:
        lines.append("")
        lines.append("  Harnesses:")
        for entry in extra_harnesses:
            if not entry.trusted:
                lines.append(
                    f"    ? {entry.name:14s} {entry.distribution}  (untrusted external adapter)"
                )
                continue
            try:
                adapter = (
                    entry.adapter
                    if entry.adapter is not None
                    else _harness_registry().load(entry.name)
                )
                det = adapter.detect()
                badge = "✓" if det.detected else "✗"
                suffix = f"  ({det.location or det.detail})" if det.detected else "  (not detected)"
                lines.append(f"    {badge} {entry.name:14s} {entry.distribution}{suffix}")
            except Exception as exc:
                lines.append(f"    ! {entry.name:14s} {entry.distribution}  (error: {exc})")

    lines.append("")
    lines.append("  Next step:")
    lines.append("    tokenpak integrate <client>                    # show setup instructions")
    lines.append(
        "    tokenpak integrate <client> --default status   # inspect per-launch vs default mode"
    )
    lines.append(
        "    tokenpak integrate --all                       # show instructions for every supported client"
    )
    lines.append("")
    return "\n".join(lines)


def _render_one(integration: Integration, proxy_url: str) -> str:
    lines: list[str] = [""]
    lines.append(f"  TOKENPAK integrate — {integration.label}")
    lines.append("  " + "─" * 40)
    try:
        loc = integration.detector()
    except Exception:
        loc = None
    if loc:
        lines.append(f"  Detected   {loc}")
    else:
        lines.append("  Detected   (not installed on this host — instructions below still apply)")
    lines.append("")
    for ln in integration.instructions(_url_or_placeholder(proxy_url)).splitlines():
        lines.append("  " + ln)
    lines.append("")
    lines.append("  After setup, verify with:  tokenpak status")
    lines.append("")
    return "\n".join(lines)


def _render_apply(
    integration: Integration, result: ApplyResult, *, tier: Optional[str] = None
) -> str:
    """Format an ApplyResult for human display."""
    lines: list[str] = [""]
    lines.append(f"  TOKENPAK integrate — {integration.label}  (--apply)")
    lines.append("  " + "─" * 40)
    badge = "✅ Applied" if result.ok else "✖ Failed"
    lines.append(f"  {badge}: {result.summary}")
    if result.permission_warning and (not tier or tier == "fleet"):
        lines.append(f"  {result.permission_warning}")
    if result.changes:
        lines.append("")
        lines.append("  Changes:")
        for c in result.changes:
            lines.append(f"    • {c}")
    if result.backup_path:
        lines.append("")
        lines.append(f"  Backup    {result.backup_path}")
    if result.rollback_cmd:
        lines.append(f"  Rollback  {result.rollback_cmd}")
    if result.error:
        lines.append("")
        lines.append(f"  Error     {result.error}")
    lines.append("")
    return "\n".join(lines)


def _harness_registry():
    from tokenpak.harnesses import get_default_registry

    return get_default_registry()


def _extra_harness_entries(known_keys: set[str]):
    try:
        entries = _harness_registry().list_entries(discover=True)
    except Exception:
        return ()
    return tuple(e for e in entries if e.name not in known_keys)


def _format_inspect_report(report: Any) -> str:
    lines: list[str] = [""]
    lines.append(f"  TOKENPAK integrate — {report.label}  (--default status)")
    lines.append("  " + "─" * 40)
    lines.append(f"  Detected          {'yes' if report.detected else 'no'}")
    lines.append(f"  Requested mode    {report.requested_mode.value}")
    lines.append(f"  Actual routing    {report.actual_routing}")
    avail = (
        ", ".join(report.companion_parts_available) if report.companion_parts_available else "none"
    )
    missing = (
        ", ".join(report.companion_parts_missing) if report.companion_parts_missing else "none"
    )
    lines.append(f"  Companion parts   available: {avail} | missing: {missing}")
    lines.append(f"  Hook trust        {report.hook_trust_state.value}")
    perms = ", ".join(report.permission_changes) if report.permission_changes else "none"
    lines.append(f"  Permission edits  {perms}")
    leftovers = ", ".join(report.legacy_leftovers) if report.legacy_leftovers else "none"
    lines.append(f"  Legacy leftovers  {leftovers}")
    for warn in report.warnings:
        lines.append(f"  Warning           {warn}")
    lines.append("")
    return "\n".join(lines)


def _inspect_report_to_dict(report: Any) -> dict[str, Any]:
    return {
        "adapter_name": report.adapter_name,
        "label": report.label,
        "detected": report.detected,
        "requested_mode": report.requested_mode.value,
        "actual_routing": report.actual_routing,
        "companion_parts_available": list(report.companion_parts_available),
        "companion_parts_missing": list(report.companion_parts_missing),
        "hook_trust_state": report.hook_trust_state.value,
        "permission_changes": list(report.permission_changes),
        "legacy_leftovers": list(report.legacy_leftovers),
        "warnings": list(report.warnings),
        "proxy_required": report.proxy_required,
    }


def _emit_json_or_text(payload: dict[str, Any], text: str, *, as_json: bool) -> None:
    if as_json:
        import json

        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(text)


def _run_default_off(client: str, *, as_json: bool) -> int:
    """Report every unresolved target, even after its adapter has been removed."""
    from tokenpak.core.harness import revert_adapter_state

    try:
        result = revert_adapter_state(client)
        complete = all(
            o.status in {"restored_exact", "section_removed", "deleted", "already_absent"}
            for o in result.outcomes
        )
        payload = {
            "ok": complete,
            "adapter_name": result.adapter_name,
            "mode": "off",
            "outcomes": [
                {"target": str(o.target), "status": o.status, "detail": o.detail}
                for o in result.outcomes
            ],
            "warnings": list(result.warnings),
        }
        lines = [
            f"  Disabled --default on for {client}."
            if complete
            else f"  Rollback incomplete for {client}."
        ]
        if not result.outcomes:
            lines.append("    • No recorded --default on edits to revert.")
        lines.extend(f"    • {o.target}: {o.status} ({o.detail})" for o in result.outcomes)
        reported = {f"{o.target}: {o.detail}" for o in result.outcomes}
        lines.extend(f"    ! {w}" for w in result.warnings if w not in reported)
        _emit_json_or_text(payload, "\n".join(lines), as_json=as_json)
        return 0 if complete else 1
    except Exception as exc:
        _emit_json_or_text(
            {"ok": False, "adapter_name": client, "mode": "off", "error": str(exc)},
            f"integrate: {exc}",
            as_json=as_json,
        )
        return 2


def _run_default_mode(
    *,
    client: Optional[str],
    default_mode: str,
    proxy_url: str,
    allow_shared_writes: bool,
    as_json: bool,
) -> int:
    """Execute ``tokenpak integrate <client> --default on|off|status``."""
    from tokenpak.core.harness import (
        EditPlan,
        EditPlanRequest,
        EditPlanViolationError,
        HarnessError,
        InspectReport,
        IntegrationMode,
        _manifest_path_for,
        apply_edit_plan,
        list_preserved_harness_entries,
        validate_harness_name,
    )

    mode = default_mode.strip().lower()
    if not client:
        msg = (
            f"integrate: --default {mode} requires a specific client "
            f"(e.g. `tokenpak integrate codex --default {mode}`)."
        )
        _emit_json_or_text({"ok": False, "error": msg}, msg, as_json=as_json)
        return 2

    # Adapter-independent --default off runs strictly from recorded manifests
    # BEFORE touching HarnessRegistry or trust.json so recovery still succeeds
    # even after trust revocation, unreadable trust.json, entry-point drift,
    # api_version mismatch, import errors, or package removal.
    if mode == "off":
        manifest_exists = False
        has_preserved_entries = False
        valid_name = True
        try:
            validate_harness_name(client)
        except ValueError:
            valid_name = False
        if valid_name:
            try:
                mpath = _manifest_path_for(client)
                manifest_exists = mpath.exists() or mpath.is_symlink()
                if not manifest_exists:
                    has_preserved_entries = any(
                        p_adp == client for p_adp, _ in list_preserved_harness_entries()
                    )
            except Exception as exc:
                _emit_json_or_text(
                    {"ok": False, "adapter_name": client, "mode": "off", "error": str(exc)},
                    f"integrate: {exc}",
                    as_json=as_json,
                )
                return 2
        if manifest_exists or has_preserved_entries:
            return _run_default_off(client, as_json=as_json)

    try:
        registry = _harness_registry()
        entries = {entry.name: entry for entry in registry.list_entries(discover=True)}
    except Exception as exc:
        _emit_json_or_text(
            {"ok": False, "adapter_name": client, "mode": mode, "error": str(exc)},
            f"integrate: {exc}",
            as_json=as_json,
        )
        return 2

    if mode == "off" and client in entries:
        return _run_default_off(client, as_json=as_json)

    if client in entries:
        # Always go through registry.load() so trust revocation is enforced
        # even if an adapter object was previously cached in-process.
        try:
            adapter = registry.load(client)
        except Exception as exc:
            _emit_json_or_text(
                {"ok": False, "error": str(exc)}, f"integrate: {exc}", as_json=as_json
            )
            return 2

        if mode == "status":
            try:
                report = adapter.inspect()
                if not isinstance(report, InspectReport):
                    raise HarnessError(
                        f"Adapter {client!r} returned {type(report).__name__} instead of InspectReport"
                    )
                preserved_for_client = [
                    target for adp, target in list_preserved_harness_entries() if adp == client
                ]
                inspect_dict = _inspect_report_to_dict(report)
                rendered_text = _format_inspect_report(report)
                if preserved_for_client:
                    inspect_dict["preserved_targets"] = preserved_for_client
                    preserved_warn = (
                        f"Earlier rollback incomplete for {client}; preserved file(s) "
                        f"require manual review: {', '.join(preserved_for_client)}"
                    )
                    inspect_dict["warnings"] = [*inspect_dict["warnings"], preserved_warn]
                    rendered_text = (
                        rendered_text.rstrip("\n") + f"\n  Warning           {preserved_warn}\n"
                    )
                payload = {
                    "ok": True,
                    "mode": "status",
                    "inspect": inspect_dict,
                }
                if as_json:
                    json.dumps(payload, allow_nan=False)
                _emit_json_or_text(payload, rendered_text, as_json=as_json)
                return 0
            except Exception as exc:
                _emit_json_or_text(
                    {"ok": False, "adapter_name": client, "mode": "status", "error": str(exc)},
                    f"integrate: {exc}",
                    as_json=as_json,
                )
                return 2

        if mode == "on":
            req = EditPlanRequest(
                proxy_url=proxy_url,
                mode=IntegrationMode.DEFAULT_ON,
                allow_shared_writes=allow_shared_writes,
            )
            try:
                plan = adapter.plan(req)
                if not isinstance(plan, EditPlan):
                    raise EditPlanViolationError(
                        f"Adapter {client!r} returned {type(plan).__name__} instead of EditPlan"
                    )
                if plan.adapter_name != client:
                    raise EditPlanViolationError(
                        f"EditPlan adapter_name {plan.adapter_name!r} does not match "
                        f"requested client {client!r}"
                    )
                res = apply_edit_plan(plan, allow_shared_writes=allow_shared_writes)
                payload = {
                    "ok": True,
                    "adapter_name": res.adapter_name,
                    "mode": "on",
                    "outcomes": [
                        {
                            "target": str(o.target),
                            "kind": o.kind.value,
                            "status": o.status,
                            "detail": o.detail,
                            "backup_path": str(o.backup_path) if o.backup_path else None,
                        }
                        for o in res.outcomes
                    ],
                    "warnings": list(res.warnings),
                    "manifest_path": str(res.manifest_path) if res.manifest_path else None,
                }
                if res.unresolved_targets:
                    payload["unresolved_targets"] = [str(path) for path in res.unresolved_targets]
                    lines = [
                        f"  Processed --default on for {client}. An earlier rollback remains incomplete."
                    ]
                else:
                    lines = [f"  Enabled --default on for {client}: {plan.summary}"]
                for o in res.outcomes:
                    lines.append(f"    • {o.target}: {o.status} ({o.detail})")
                for w in res.warnings:
                    lines.append(f"    ! {w}")
                if as_json:
                    json.dumps(payload, allow_nan=False)
                _emit_json_or_text(payload, "\n".join(lines), as_json=as_json)
                return 0
            except Exception as exc:
                _emit_json_or_text(
                    {"ok": False, "adapter_name": client, "mode": "on", "error": str(exc)},
                    f"integrate: {exc}",
                    as_json=as_json,
                )
                return 2

    # Fallback for built-in INTEGRATIONS keys not yet migrated to HarnessAdapter.
    integration = _find(client)
    if integration is not None:
        try:
            loc = integration.detector()
        except Exception:
            loc = None
        if mode == "status":
            actual_routing = "unknown"
            legacy_leftovers: list[str] = []
            warnings: list[str] = []
            if integration.verify_fn is not None:
                try:
                    verify_ok, verify_msg = integration.verify_fn(proxy_url)
                    if verify_ok:
                        actual_routing = "legacy_global"
                        legacy_leftovers.append(str(verify_msg))
                    elif integration.key == "continue":
                        warnings.append(f"The route is not active: {verify_msg}")
                except Exception as exc:
                    warnings.append(f"Legacy route verification failed: {exc}")
            warnings.append(
                f"Full HarnessAdapter inspection is not yet registered for '{integration.key}'; "
                "permission changes and hook trust state could not be inspected."
            )
            payload = {
                "ok": True,
                "mode": "status",
                "inspect": {
                    "adapter_name": integration.key,
                    "label": integration.label,
                    "detected": bool(loc),
                    "inspection_supported": False,
                    "requested_mode": "unknown",
                    "actual_routing": actual_routing,
                    "companion_parts_available": [],
                    "companion_parts_missing": [],
                    "hook_trust_state": "unknown",
                    "permission_changes": [],
                    "legacy_leftovers": legacy_leftovers,
                    "warnings": warnings,
                    "proxy_required": False,
                },
            }
            lines = [
                "",
                f"  TOKENPAK integrate — {integration.label}  (--default status)",
                "  " + "─" * 40,
                f"  Detected          {'yes (' + loc + ')' if loc else 'no'}",
                "  Requested mode    unknown (HarnessAdapter not registered yet)",
                f"  Actual routing    {actual_routing}",
            ]
            if legacy_leftovers:
                lines.append(f"  Legacy leftovers  {', '.join(legacy_leftovers)}")
            for w in warnings:
                lines.append(f"  ! {w}")
            lines.append("")
            _emit_json_or_text(payload, "\n".join(lines), as_json=as_json)
            return 0
        msg = (
            f"integrate: --default {mode} is not yet available for '{client}' "
            "(no HarnessAdapter registered for global default edits)."
        )
        _emit_json_or_text({"ok": False, "error": msg}, msg, as_json=as_json)
        return 2

    known = sorted({i.key for i in INTEGRATIONS} | set(entries.keys()))
    msg = f"integrate: unknown client '{client}'. Known clients: {', '.join(known)}"
    _emit_json_or_text({"ok": False, "error": msg}, msg, as_json=as_json)
    return 2


def run_integrate(args: argparse.Namespace) -> int:
    """CLI handler for `tokenpak integrate`."""
    from tokenpak.core.harness import HarnessFlagConflictError, validate_default_flag_combination

    proxy_url = getattr(args, "proxy_url", None) or DEFAULT_PROXY_URL
    apply_mode = bool(getattr(args, "apply", False))
    revert_mode = bool(getattr(args, "revert", False))
    default_mode = getattr(args, "default", None)
    allow_shared_writes = bool(getattr(args, "allow_shared_writes", False))
    as_json = bool(getattr(args, "json", False))
    tier_flag = getattr(args, "tier", None)
    client = getattr(args, "client", None)
    show_all = getattr(args, "all", False)
    no_tui = _is_no_tui()

    # Enforce strict flag exclusivity for --default on|off|status.
    try:
        validate_default_flag_combination(
            default=default_mode,
            apply=apply_mode,
            revert=revert_mode,
            tier=tier_flag,
            all_clients=show_all,
        )
    except HarnessFlagConflictError as exc:
        _emit_json_or_text({"ok": False, "error": str(exc)}, f"integrate: {exc}", as_json=as_json)
        return 2

    if allow_shared_writes and (default_mode is None or str(default_mode).strip().lower() != "on"):
        msg = "integrate: --allow-shared-writes can only be used with --default on."
        _emit_json_or_text({"ok": False, "error": msg}, msg, as_json=as_json)
        return 2

    if default_mode is not None:
        return _run_default_mode(
            client=client,
            default_mode=str(default_mode),
            proxy_url=proxy_url,
            allow_shared_writes=allow_shared_writes,
            as_json=as_json,
        )

    # --revert requires a specific client.
    if revert_mode:
        if not client:
            print(
                "integrate: --revert requires a specific client (e.g. `tokenpak integrate claude-code --revert`)."
            )
            print()
            print(_render_listing(proxy_url))
            return 2
        integration = _find(client)
        if integration is None:
            known = ", ".join(i.key for i in INTEGRATIONS)
            print(f"integrate: unknown client '{client}'. Known clients: {known}")
            return 2
        result = _revert_integration(integration)
        if integration.key in ("aider", "continue", "cursor"):
            # The receipt check already verified the restoration. The apply
            # verifier checks for an active proxy, which is the opposite goal.
            print(f"  TOKENPAK integrate — {integration.label}  (--revert)")
            print(f"  {result.summary}")
            return 0 if result.ok else 1
        print(_render_apply(integration, result))
        if result.ok and integration.verify_fn:
            ok, msg = integration.verify_fn(proxy_url)
            badge = "✅" if ok else "✖"
            print(f"  Verify     {badge} {msg}")
        print()
        return 0 if result.ok else 1

    # --apply without a specific client is a no-op (ambiguous) — treat as list.
    if apply_mode and not client and not show_all:
        print(
            "integrate: --apply requires a specific client (e.g. `tokenpak integrate claude-code --apply`)."
        )
        print()
        print(_render_listing(proxy_url))
        return 2

    if show_all:
        for integration in INTEGRATIONS:
            print(_render_one(integration, proxy_url))
        return 0

    if not client:
        print(_render_listing(proxy_url))
        return 0

    integration = _find(client)
    if integration is None:
        # Check dynamically discovered HarnessAdapter entries before failing.
        registry = _harness_registry()
        entries = {entry.name: entry for entry in registry.list_entries(discover=True)}
        if client in entries:
            if apply_mode or tier_flag is not None:
                msg = (
                    f"integrate: '{client}' is managed via the HarnessAdapter interface; "
                    f"use `tokenpak integrate {client} --default on|off|status` "
                    "instead of --apply/--tier."
                )
                _emit_json_or_text({"ok": False, "error": msg}, msg, as_json=as_json)
                return 2
            return _run_default_mode(
                client=client,
                default_mode="status",
                proxy_url=proxy_url,
                allow_shared_writes=False,
                as_json=as_json,
            )
        known = sorted({i.key for i in INTEGRATIONS} | set(entries.keys()))
        print(
            f"integrate: unknown client '{client}'. Known clients: {', '.join(known)}",
        )
        return 2

    if apply_mode:
        # Permission-tier handling (claude-code / codex only; engaged only
        # when the namespace carries a `tier` attribute — see the tier
        # section above for the back-compat contract).
        tier_engaged = integration.key in _TIER_CLIENTS and hasattr(args, "tier")
        tier: Optional[str] = None
        if tier_engaged:
            tier = _resolve_apply_tier(args, integration.key)
            if tier is None:
                return 1

        if integration.applier is None:
            if tier:
                # No base-config applier (codex): apply the tier, then print
                # the manual base-URL instructions.
                rc = _apply_tier_and_render(integration.key, tier)
                print(_render_one(integration, proxy_url))
                return rc
            # Graceful fallback — print instructions + a note that auto-apply
            # isn't available for this client yet.
            print(_render_one(integration, proxy_url))
            kind_note = (
                "SDKs don't have a config file to write — use the snippet above."
                if integration.kind == "sdk"
                else "Auto-apply not supported for this client yet — paste the "
                "instructions above manually."
            )
            if integration.key == "codex":
                kind_note = "Kept current permissions. Follow the manual routing steps above."
            print(f"  (--apply: {kind_note})")
            print()
            return 0
        try:
            if integration.key == "claude-code" and tier and tier != "fleet":
                result = _apply_claude_code(proxy_url, tier=tier)
            else:
                result = integration.applier(proxy_url)
        except Exception as exc:  # pragma: no cover — applier should never raise
            result = ApplyResult(
                ok=False,
                summary="applier raised unexpectedly",
                error=str(exc),
            )
        print(_render_apply(integration, result, tier=tier))
        if not result.ok:
            return 1
        if tier:
            if integration.key == "claude-code" and result.tier_result is not None:
                print(_render_tier_result(integration.key, f"tier: {tier}", result.tier_result))
                return 0 if result.tier_result.ok else 1
            return _apply_tier_and_render(integration.key, tier, result.backup_path)
        return 0

    # Default path — no flags.
    # TTY + not --no-tui → guided interactive form.
    # Non-TTY OR --no-tui → print-only (existing behavior).
    if _is_interactive() and not no_tui:
        return _run_guided_form(integration, proxy_url)

    print(_render_one(integration, proxy_url))
    return 0


def _is_no_tui() -> bool:
    """Return True when --no-tui was stripped from argv."""
    try:
        from tokenpak._interactive import _no_tui

        return _no_tui()
    except Exception:
        return False


def _is_interactive() -> bool:
    """Return True when an interactive prompt is permitted.

    A TTY on both streams is necessary but not sufficient: prompting is also
    forbidden when ``TOKENPAK_NONINTERACTIVE`` is set, under CI, and when
    ``TERM`` is ``dumb``. Delegates to the canonical bare-invocation gate so
    the two can never drift apart, falling back to a plain TTY check only if
    that import is unavailable.
    """
    try:
        from tokenpak._interactive import _interactive_menu_allowed

        return _interactive_menu_allowed()
    except Exception:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
