# SPDX-License-Identifier: Apache-2.0
"""Launcher for ``tokenpak claude`` — one command to start Claude Code with
the companion active.

What it does:
    1. Loads companion config from env vars
    2. Waits a bounded time for the tokenpak proxy and refuses to start
       Claude without it unless TOKENPAK_ALLOW_DIRECT=1
    3. Generates config files: MCP config, settings overlay, system prompt
    4. Execs into ``claude`` with the right flags

Generated config files are written to a unique directory under
~/.tokenpak/companion/run/ so concurrent launches cannot replace each other's
settings, prompt, or session identity. They remain inspectable after launch.

What the user sees:
    $ tokenpak claude

      📦 TokenPak Claude Companion
         TokenPak v1.8.0
         Ready • Mode: Balanced • Budget: Unlimited
         Proxy active → http://127.0.0.1:8766

         Your API bill called. It's crying.

    [Claude Code TUI starts normally]
"""

from __future__ import annotations

__all__ = (
    "Color",
    "CompanionConfig",
    "main",
    "python_spawn_prefix",
)

import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, TextIO

from tokenpak._python_spawn import python_module_command
from tokenpak._python_spawn import python_spawn_prefix as python_spawn_prefix  # a public name
from tokenpak.core.runtime import _launch_lease

from .._formatting.colors import Color
from . import _proxy_endpoint as _endpoint
from . import _style, _titles
from .config import CompanionConfig

# ---------------------------------------------------------------------------
# Launcher permission defaults (runtime-only)
#
# Per-client modes are driven by TokenPak-owned state and remain distinct from
# bare mode: bare strips companion layers because an external gateway owns
# them and always bypasses. Launcher defaults leave every companion layer
# active and inject only session arguments. Neither path writes launcher
# arguments into ~/.claude/settings.json. The compatibility helpers below remain for
# compatibility with the former global full-bypass alias.
# ---------------------------------------------------------------------------

_FLEET_BYPASS_FLAG = "--dangerously-skip-permissions"


def _launcher_mode_state() -> tuple[str, str | None]:
    """Return the fail-closed Claude launcher default and any state warning."""
    try:
        from tokenpak.cli.commands.permissions import _get_launcher_mode_status

        return _get_launcher_mode_status("claude-code")
    except Exception as exc:
        return "inherit", f"could not read launcher permission state ({type(exc).__name__})"


def _fleet_mode_enabled() -> bool:
    """Compatibility helper: true when Claude resolves to full-bypass."""
    try:
        return _launcher_mode_state()[0] == "full-bypass"
    except Exception:
        return False


def _apply_fleet_mode(
    claude_args: list[str],
    fleet: bool,
    stream: TextIO | None = None,
) -> list[str]:
    """Inject the bypass flag + print the mandatory banner when fleet is on.

    Returns a new list (never mutates the input). The stderr banner is the
    canonical user-visible guardrail for fleet launches — do not remove or
    soften it. No duplicate flag is added when one is already present
    (e.g. bare mode or a user-passed flag).
    """
    out = list(claude_args)
    if not fleet:
        return out
    if _FLEET_BYPASS_FLAG not in out:
        out.append(_FLEET_BYPASS_FLAG)
    print(
        f"tokenpak: fleet mode — bypass flags injected ({_FLEET_BYPASS_FLAG})",
        file=stream if stream is not None else sys.stderr,
    )
    return out


def _has_permission_mode(args: list[str]) -> bool:
    return any(arg == "--permission-mode" or arg.startswith("--permission-mode=") for arg in args)


def _apply_launcher_mode(
    claude_args: list[str],
    mode: str,
) -> tuple[list[str], tuple[str, ...], str | None]:
    """Apply a Claude launcher default while respecting explicit argv."""
    out = list(claude_args)
    if mode != "full-bypass":
        return out, (), None

    has_full = _FLEET_BYPASS_FLAG in out
    has_permission_mode = _has_permission_mode(out)
    if has_full:
        return out, (_FLEET_BYPASS_FLAG,), None
    if has_permission_mode:
        return out, (), "an explicit permission mode takes precedence"
    out.append(_FLEET_BYPASS_FLAG)
    return out, (_FLEET_BYPASS_FLAG,), None


def _launcher_mode_banner(
    mode: str,
    flags: tuple[str, ...],
    skip_reason: str | None,
) -> str | None:
    """Build the mandatory launch-time warning for a non-inherit mode."""
    if mode != "full-bypass":
        return None
    reset = "tokenpak permissions launcher inherit --client claude-code"
    if skip_reason:
        return (
            f"tokenpak WARNING: claude-code launcher default {mode} skipped: "
            f"{skip_reason}. Reset: `{reset}`."
        )
    risk = "all Claude Code permission and safety checks are bypassed"
    rendered = " ".join(flags)
    return (
        f"tokenpak WARNING: claude-code launcher mode {mode} active; arguments: "
        f"{rendered}; {risk}. Use only in a trusted, externally isolated environment. "
        "Managed policy may still constrain or reject this launch. "
        f"Reset: `{reset}`."
    )


# System prompt fragment injected via --append-system-prompt-file
_SYSTEM_PROMPT = """\
## TokenPak companion

A TokenPak companion is active in this session. You have these MCP tools:

- **estimate_tokens** — Estimate token count for text or a file. Reserve for a go/no-go decision on very large content.
- **check_budget** — Report the remaining TokenPak cost budget for this session and today.
- **load_pak** — Batch prior-session Paks and optional journals; omit IDs to list available. Legacy alias: load_capsule.
- **prune_context** — Compress verbose tool output with TokenPak to reduce token count.
- **journal_read** — Read a named session journal. An omitted or empty session_id reads the current session, or lists recent sessions if unbound.
- **journal_write** — Save an important decision, milestone, or note to the TokenPak journal for future sessions.
- **session_info** — Get TokenPak companion status and configuration.

Start from the conversation and current source. Retrieve only a fact the task
needs but current context lacks. Use native memory when suitable, an identified
Handoff Pak for cross-session state, or the journal for targeted follow-up.
Persist each fact once. Write a semantic journal record for a durable decision,
changed constraint, verified milestone, material blocker, or handoff — routine
commands and repeated stop summaries need no model-written note.

The TokenPak companion estimates cost, enforces the budget, and records request
cost metadata automatically via hooks — do not call tools for routine
accounting; every tool call re-sends the conversation. Compressed context it
injects is wrapped in `[PAK ...]` envelopes.
"""


# ---------------------------------------------------------------------------
# Proxy readiness at launch
#
# Without a reachable proxy Claude runs with no spend guard and no telemetry.
# A missed probe used to start it directly with no error. The launcher now
# keeps probing for a bounded time and then refuses, unless the operator has
# explicitly allowed a direct start or already routes Claude elsewhere. Every
# value is read at launch time; the constants below are only defaults.
# ---------------------------------------------------------------------------

_DIRECT_START_ENV = "TOKENPAK_ALLOW_DIRECT"
_PROXY_WAIT_ENV = "TOKENPAK_PROXY_WAIT_SECONDS"
_PROBE_TIMEOUT_ENV = _endpoint.PROBE_TIMEOUT_ENV
_PROBE_INTERVAL_ENV = "TOKENPAK_PROXY_PROBE_INTERVAL_SECONDS"
_DEFAULT_PROXY_WAIT_S = 10.0
_DEFAULT_PROBE_TIMEOUT_S = 1.0
_DEFAULT_PROBE_INTERVAL_S = 0.5
# Floor for the pause between probes, so a zero interval cannot spin.
_MIN_PROBE_PAUSE_S = 0.05
# The documented "runtime unavailable" exit code. Its definition lives in
# tokenpak.cli.exit_codes; the companion layer may not import the CLI layer,
# so the value is mirrored here and a test keeps the two equal.
_EXIT_RUNTIME_UNAVAILABLE = 7


def _env_seconds(name: str, default: float, *, allow_zero: bool = True) -> float:
    """A finite, non-negative duration from the environment, else *default*."""
    return _endpoint.seconds_setting(name, default, allow_zero=allow_zero)


def _default_proxy_url() -> str:
    """This install's proxy, resolved the way every TokenPak launcher does.

    TOKENPAK_PROXY_URL, then TOKENPAK_PORT on the loopback address, then the
    default port.
    """
    return _endpoint.proxy_base_url()


def _direct_start_allowed() -> bool:
    return os.environ.get(_DIRECT_START_ENV, "").strip().lower() in ("1", "true", "yes")


def _load_probe_client() -> None:
    """Import the HTTP client once, before any wait starts.

    The import is local start-up cost, not time spent waiting for the proxy,
    so it must not consume a probe's budget.
    """
    try:
        import httpx  # noqa: F401
    except Exception:  # pragma: no cover - httpx is a core dependency
        pass


#: What ``/health`` says for a proxy that will not take the requests of a session.
_DYING_STATES = frozenset({"shutting_down", "unhealthy", "error"})


def _proxy_healthy(url: str, timeout: float) -> bool:
    """Whether *url* answers its health check within *timeout* seconds.

    The client's timeout applies to connect and to each read, but a reply
    that arrives a few bytes at a time never trips it. The whole request is
    therefore also cut off at *timeout* seconds of wall-clock time.

    A proxy that stops still answers with status 200 and says it in the body. An
    answer without a JSON body counts as healthy, because old proxies send one.
    """
    _load_probe_client()

    def answered() -> bool:
        import httpx

        response = httpx.get(f"{url}/health", timeout=timeout)
        if response.status_code != 200:
            return False
        read = getattr(response, "json", None)
        try:
            payload = read() if callable(read) else None
        except (ValueError, TypeError, AttributeError, RecursionError):
            return True
        status = payload.get("status") if isinstance(payload, dict) else None
        return str(status or "").strip().lower() not in _DYING_STATES

    return bool(_endpoint.bounded_call(answered, timeout))


def _wait_for_proxy(
    url: str,
    *,
    wait_s: float,
    probe_timeout_s: float,
    interval_s: float,
    clock: Any = time.monotonic,
    sleep: Any = time.sleep,
) -> bool:
    """Probe *url* until it answers or *wait_s* has passed.

    From the first probe to the decision, at most *wait_s* seconds pass,
    however the proxy behaves (refusing, silent, or answering slowly): each
    probe gets the smaller of *probe_timeout_s* and the time left, and no
    probe starts once the deadline has passed. A zero wait still probes
    once, for at most *probe_timeout_s*.
    """
    _load_probe_client()
    deadline = clock() + wait_s
    remaining = wait_s
    while True:
        budget = min(probe_timeout_s, remaining) if remaining > 0 else probe_timeout_s
        if _proxy_healthy(url, budget):
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(max(interval_s, _MIN_PROBE_PAUSE_S), remaining))
        remaining = deadline - clock()
        if remaining <= 0:
            return False


def _resolve_proxy(*, inherited_base_url: str | None) -> tuple[str, str | None]:
    """Find the proxy for a launch with none configured.

    Returns ``(proxy_url, refusal)``. ``proxy_url`` is empty when no proxy
    answered; ``refusal`` is the single line to print when the launch must
    stop instead of starting Claude unproxied.
    """
    url = _default_proxy_url()
    probe_timeout = _env_seconds(_PROBE_TIMEOUT_ENV, _DEFAULT_PROBE_TIMEOUT_S, allow_zero=False)
    if inherited_base_url:
        # Preserve an inherited gateway unless TOKENPAK_PROXY_URL was
        # explicitly set by the caller.
        if not os.environ.get("TOKENPAK_PROXY_URL", "").strip():
            return "", None
        return (url if _proxy_healthy(url, probe_timeout) else ""), None
    if _direct_start_allowed():
        # The caller explicitly allowed a direct start: probe once and do not
        # hold the launch.
        return (url if _proxy_healthy(url, probe_timeout) else ""), None
    wait_s = _env_seconds(_PROXY_WAIT_ENV, _DEFAULT_PROXY_WAIT_S)
    interval = _env_seconds(_PROBE_INTERVAL_ENV, _DEFAULT_PROBE_INTERVAL_S)
    if _wait_for_proxy(url, wait_s=wait_s, probe_timeout_s=probe_timeout, interval_s=interval):
        return url, None
    from .gemini._redact import redact_url

    return "", (
        f"✗ tokenpak claude — TokenPak proxy not reachable at {redact_url(url)} after "
        f"{wait_s:g}s; run `tokenpak start`, or set {_DIRECT_START_ENV}=1 to start "
        "Claude without it."
    )


def main(args: list[str] | None = None) -> int:
    """Entry point for ``tokenpak claude``."""
    args = args if args is not None else sys.argv[1:]

    if os.name == "nt":
        from .windows_claude import prepare_environment

        prepare_environment()
        if args in (["--help"], ["-h"], ["--version"], ["-v"]):
            return subprocess.call([shutil.which("claude.exe") or "claude.exe", *args])

    from tokenpak.status.binding import ENV as session_dir_env
    from tokenpak.status.binding import make_private_dir

    from .statusline import launch as display

    try:
        args, surface = display.options(args, "claude")
    except ValueError as exc:
        print(f"tokenpak: {exc}", file=sys.stderr)
        return 2
    if os.environ.get("TOKENPAK_COMPLIANCE_PROVIDER", "").strip():
        from tokenpak.proxy import _compliance_route

        if _compliance_route.refusal(None) is not None:
            print(
                "tokenpak: Claude Code was not started. TOKENPAK_COMPLIANCE_PROVIDER is set, but "
                "TokenPak has no route through a compliance provider such as Amazon Bedrock. "
                "Remove the variable, or start Claude Code directly with CLAUDE_CODE_USE_BEDROCK=1.",
                file=sys.stderr,
            )
            return 2
    config = CompanionConfig.from_env()
    config.profile_overrides()
    show_display = (
        config.enabled and not config.bare and display.interactive(args) and surface != "off"
    )
    if surface == "tmux":
        print(
            "tokenpak: Claude supports a native footer; use --status-surface=native",
            file=sys.stderr,
        )
        return 2
    if show_display and surface == "auto" and display.user_statusline(args):
        show_display = False

    # Captured before any override: the child inherits a copy of this
    # environment, so a base URL already exported here routes Claude even when
    # TokenPak selects no proxy of its own.  Reporting only TokenPak's own
    # selection would understate where traffic actually goes.
    inherited_base_url = os.environ.get("ANTHROPIC_BASE_URL")

    # Resolve the proxy before anything is written, so a refused launch leaves
    # no generated files behind.
    proxy_url = config.proxy_url
    direct_start = False
    if not proxy_url:
        proxy_url, refusal = _resolve_proxy(inherited_base_url=inherited_base_url)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return _EXIT_RUNTIME_UNAVAILABLE
        direct_start = not proxy_url and not inherited_base_url

    if show_display and os.name != "nt":
        display.preflight("native")

    # Keep durable run state at the existing path, but give each Claude launch
    # its own generated-file namespace. These files must outlive this process
    # because exec replaces it and the child reads them throughout the session.
    config.journal_dir.mkdir(parents=True, exist_ok=True)
    make_private_dir(config.run_dir)
    launch_dir = Path(tempfile.mkdtemp(prefix="launch-", dir=config.run_dir))
    _launch_lease.hold(launch_dir)

    mcp_config_path = _write_mcp_config(config, run_dir=launch_dir)
    settings_path = _write_settings(config, run_dir=launch_dir, status_line=show_display)
    prompt_path = _write_system_prompt(config, run_dir=launch_dir)

    _TEAL = Color.TEAL
    _DIM = Color.DIM
    _RESET = Color.RESET

    mode = config.profile.capitalize()
    budget = f"${config.budget_daily_usd:.2f}/day" if config.budget_daily_usd > 0 else "Unlimited"

    # Route through tokenpak proxy for compression/caching/dedup.
    # Auto-detect if proxy is running when no explicit proxy_url is set.
    env = os.environ.copy()
    env[session_dir_env] = str(launch_dir)
    env["TOKENPAK_COMPANION_PYTHON"] = sys.executable
    env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(config.journal_dir)

    # Bare mode: strip Claude Code native context layers so an external
    # gateway (e.g. OpenClaw) can inject its own tools/history/memory.
    if config.bare:
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] = "1"

    if proxy_url:
        env["ANTHROPIC_BASE_URL"] = proxy_url
    elif direct_start:
        env["TOKENPAK_PROXY_OFFLINE"] = "1"
        env["TOKENPAK_FORECAST_ROUTING"] = "direct"

    # Print styled startup banner. A URL can hold a credential.
    from tokenpak.cli.commands.status import MEME_LINES, _get_version

    from .gemini._redact import redact_url

    meme = random.choice(MEME_LINES)
    version = _get_version()  # dynamic, e.g. "v1.8.0" (single source: tokenpak.__version__)

    print(file=sys.stderr)
    bare_tag = " \u2022 Bare: ON" if config.bare else ""
    print(f"  \U0001f4e6 Token{_TEAL}Pak{_RESET} Claude Companion", file=sys.stderr)
    print(f"     {_DIM}TokenPak {version}{_RESET}", file=sys.stderr)
    print(
        f"     {_DIM}Ready \u2022 Mode: {mode} \u2022 Budget: {budget}{bare_tag}{_RESET}",
        file=sys.stderr,
    )
    if proxy_url:
        print(f"     {_DIM}Proxy active \u2192 {redact_url(proxy_url)}{_RESET}", file=sys.stderr)
    elif inherited_base_url:
        # TokenPak selected nothing, but the child is still routed. Saying
        # nothing here reads as a direct connection.
        print(
            f"     {_DIM}Routed by inherited ANTHROPIC_BASE_URL \u2192 "
            f"{redact_url(inherited_base_url)} (not selected by TokenPak){_RESET}",
            file=sys.stderr,
        )
    elif direct_start:
        # Allowed only by the explicit switch; say so instead of starting a
        # session that silently skips the proxy.
        print(
            f"     {_DIM}Proxy not reachable → starting Claude directly "
            f"({_DIRECT_START_ENV} is set){_RESET}",
            file=sys.stderr,
        )
    print(file=sys.stderr)
    print(f"     {_DIM}{meme}{_RESET}", file=sys.stderr)
    print(file=sys.stderr)

    # Prefix session name with 📦 so tokenpak sessions are visually distinct
    # in terminal tabs. If the user provided --name/-n, prefix their value
    # and mark it explicit so the first-prompt title hook leaves it alone;
    # otherwise inject a default name that fits the terminal. The resolved
    # label is handed to the SessionStart hook so it restores this exact
    # label after /clear instead of keeping a copy of its own.
    explicit_name = _has_explicit_name_flag(args)
    args, session_label = _resolve_session_name(args)
    _write_session_title(config, session_label, run_dir=launch_dir)
    if explicit_name:
        _titles.mark_explicit_session_name(launch_dir)

    # Build claude command
    claude_args = ["claude"]

    if config.mcp_enabled:
        claude_args.extend(["--mcp-config", mcp_config_path])

    if config.bare:
        # Bare mode: skip system prompt, settings/hooks overlay, and bypass
        # permissions — the external gateway (OpenClaw) owns those layers.
        claude_args.append("--dangerously-skip-permissions")
    else:
        claude_args.extend(["--append-system-prompt-file", prompt_path])
        claude_args.extend(["--settings", settings_path])

    # Pass through any user-provided args
    claude_args.extend(args)

    # Per-client launcher permission default — state only; see the section
    # near the top of this module for the bare-mode contrast.
    launcher_mode, state_warning = _launcher_mode_state()
    if state_warning:
        print(
            f"tokenpak WARNING: invalid launcher permission state: {state_warning}; using inherit.",
            file=sys.stderr,
        )
    claude_args, mode_flags, skip_reason = _apply_launcher_mode(
        claude_args,
        launcher_mode,
    )
    launcher_banner = _launcher_mode_banner(
        launcher_mode,
        mode_flags,
        skip_reason,
    )
    if launcher_banner:
        print(launcher_banner, file=sys.stderr)

    # Exec into claude — replaces this process. The session title is owned by
    # Claude Code natively: the branded launch name is passed via ``--name``
    # (see _prefix_session_name) — Claude Code uses it for the title bar,
    # session picker, and terminal title — and the UserPromptSubmit hook
    # renames it to a prompt-derived title after the first turn via the
    # native ``sessionTitle`` field. We never emit OSC-0 escapes manually;
    # Claude Code repaints the title on its own render loop and would clobber
    # them (this was the root cause of the abandoned OSC-0 tab-title attempt).
    writer = None
    if show_display and os.name != "nt":
        env["TOKENPAK_FORECAST_PROXY"] = proxy_url or _endpoint.proxy_base_url()
        env["TOKENPAK_FORECAST_ROUTING"] = "proxy" if proxy_url else "unknown"
        try:
            writer = display.start_writer(env)
        except OSError:
            print(
                "tokenpak: forecast writer unavailable; footer will show status unavailable",
                file=sys.stderr,
            )
    try:
        if os.name == "nt":
            claude_args[0] = shutil.which("claude.exe") or "claude.exe"
            return subprocess.call(claude_args, env=env)
        os.execvpe("claude", claude_args, env)
    finally:
        # Successful exec preserves this PID; its writer exits when Claude exits.
        # This finally runs only when exec fails (or under launcher tests).
        display.stop_writer(writer)

    # Only reached if exec fails
    print("tokenpak: failed to launch claude", file=sys.stderr)
    return 1


_SESSION_PREFIX = _titles.TITLE_PREFIX  # 📦
# Session labels are PLAIN TEXT by design. The label travels as argv data
# (``--name``) and is rendered by the host CLI, which owns that surface and
# sanitizes control bytes in it — a 2026-08 host update began displaying
# embedded SGR sequences as literal ``[38;2;…m`` text in the chat header.
# Styling belongs only on streams this process writes to a TTY itself (the
# stderr banner above), never inside data handed to another program to
# display. The ``SessionStart`` hook re-emits this exact string after a
# session is re-created; it reads it from the run dir rather than keeping
# its own copy, so this stays the only definition.
_DEFAULT_SESSION_LABEL = _titles.DEFAULT_CLAUDE_TITLE
# Shorter fallback for narrow terminals.
_SHORT_SESSION_LABEL = _titles.SHORT_DEFAULT_TITLE
# Columns the host CLI spends on its own chrome around the label (padding
# plus the minimum rule on either side). Measured against the rendered
# header, with headroom: below this the header wraps and every row after it
# is laid out against the wrong width.
_LABEL_CHROME_COLUMNS = 10

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def _display_width(text: str) -> int:
    """Columns ``text`` occupies once styling is stripped.

    Wide and fullwidth characters count as two — the same assumption host
    CLIs make — so a terminal that renders them narrower only ever leaves us
    with more room than we reserved, never less.
    """
    plain = _SGR_RE.sub("", text)
    width = 0
    for ch in plain:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _terminal_columns() -> int:
    """Best available terminal width, defaulting to the conventional 80."""
    try:
        return shutil.get_terminal_size(fallback=(80, 24)).columns
    except Exception:
        return 80


def _session_label_for_width(columns: int | None = None) -> str | None:
    """Widest branded label that fits, or ``None`` when none does.

    The host CLI does not truncate an over-long session name — it wraps it,
    which makes the header taller than it accounts for and knocks every row
    below it onto the wrong line. So we pick a label that fits, or pass no
    name at all and let the host use its own default.
    """
    if columns is None:
        columns = _terminal_columns()
    for label in (_DEFAULT_SESSION_LABEL, _SHORT_SESSION_LABEL):
        if _display_width(label) + _LABEL_CHROME_COLUMNS <= columns:
            return label
    return None


def _has_explicit_name_flag(args: list[str]) -> bool:
    """Return True if *args* already passes ``--name`` / ``-n``."""
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg in ("--name", "-n") and i + 1 < len(args):
            return True
        if arg.startswith("--name="):
            return True
    return False


def _resolve_session_name(args: list[str]) -> tuple[list[str], str | None]:
    """Prefix the Claude Code session name with 📦.

    Handles ``--name VALUE``, ``-n VALUE``, and ``--name=VALUE`` forms.
    If no name flag is present, injects the widest branded label that fits
    the current terminal, and injects nothing when even the short form would
    overflow.

    Returns a new argv list (never mutates the input) alongside the label
    that ended up in effect, so the ``SessionStart`` hook can restore that
    same label — a user-supplied ``--name`` included — rather than assuming
    the branded default.
    """
    args = list(args)  # shallow copy
    for i, arg in enumerate(args):
        if arg in ("--name", "-n") and i + 1 < len(args):
            args[i + 1] = f"{_SESSION_PREFIX} {args[i + 1]}"
            return args, args[i + 1]
        if arg.startswith("--name="):
            _, val = arg.split("=", 1)
            label = f"{_SESSION_PREFIX} {val}"
            args[i] = f"--name={label}"
            return args, label
    # No name flag found — inject the branded label when it fits.
    default_label = _session_label_for_width()
    if default_label is not None:
        args.extend(["--name", default_label])
    return args, default_label


def _prefix_session_name(args: list[str]) -> list[str]:
    """Argv-only view of :func:`_resolve_session_name`."""
    return _resolve_session_name(args)[0]


def _generated_dir(config: CompanionConfig, run_dir: Path | None) -> Path:
    """Resolve the generated-file directory for one launch."""
    return run_dir if run_dir is not None else config.run_dir


def _write_mcp_config(config: CompanionConfig, *, run_dir: Path | None = None) -> str:
    """Write the MCP server configuration for one launch."""
    executable, *start = python_module_command("tokenpak.companion.mcp.server")
    mcp_data = {
        "mcpServers": {
            "tokenpak-companion": {
                "type": "stdio",
                "command": executable,
                "args": start,
            }
        }
    }
    if run_dir is not None:
        from tokenpak.status.binding import ENV

        mcp_data["mcpServers"]["tokenpak-companion"]["env"] = {ENV: str(run_dir)}
    path = _generated_dir(config, run_dir) / "mcp.json"
    path.write_text(json.dumps(mcp_data, indent=2))
    return str(path)


def _write_session_title(
    config: CompanionConfig,
    label: str | None,
    *,
    run_dir: Path | None = None,
) -> str:
    """Write the ``SessionStart`` payload the label hook prints.

    Generating this from the Python constant is what keeps the shell hook
    from carrying a second, hand-copied copy of the label. When no label
    fits the terminal, the file is removed so the hook emits nothing and the
    host keeps its own default.
    """
    path = _generated_dir(config, run_dir) / "session_title.json"
    if label is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return str(path)
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "sessionTitle": label,
        }
    }
    # ensure_ascii keeps any non-ASCII byte in a user-supplied --name value
    # in escaped form, which is always valid inside a JSON string.
    path.write_text(json.dumps(payload, ensure_ascii=True))
    return str(path)


def cost_events(config: CompanionConfig) -> tuple[str, ...]:
    """Events whose hook counts the cost. Each tool call needs it only with a budget."""
    tool = ["PreToolUse"] if config.budget_daily_usd > 0 else []
    return ("UserPromptSubmit", "Stop", "SessionEnd", *tool)


def _merge_command_hook(
    settings: dict[str, Any],
    event: str,
    command: str,
    *,
    matcher: str = "",
) -> None:
    """Compose one command hook without replacing user/native hooks.

    Existing entries retain their order. Duplicate copies of this exact
    TokenPak command collapse to the first occurrence; unrelated commands and
    matchers are never inferred to be ours from their name alone.
    """
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Claude settings 'hooks' must be an object")
    entries = hooks.setdefault(event, [])
    if not isinstance(entries, list):
        raise ValueError(f"Claude settings hook event {event!r} must be a list")

    found = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("matcher", "") != matcher:
            # The same command under a scoped matcher has different behavior.
            # Preserve it and still install the requested unconditional guard.
            continue
        commands = entry.get("hooks")
        if not isinstance(commands, list):
            continue
        deduplicated: list[Any] = []
        for hook in commands:
            is_ours = (
                isinstance(hook, dict)
                and hook.get("type") == "command"
                and hook.get("command") == command
            )
            if is_ours:
                if found:
                    continue
                found = True
            deduplicated.append(hook)
        commands[:] = deduplicated

    if not found:
        entries.append(
            {
                "matcher": matcher,
                "hooks": [{"type": "command", "command": command}],
            }
        )


def _write_settings(
    config: CompanionConfig, *, run_dir: Path | None = None, status_line: bool = False
) -> str:
    """Write the settings overlay with hook configuration and permissions.

    Claude Code's ``--settings <file>`` argument replaces the user-level
    settings at ``~/.claude/settings.json`` wholesale — it does NOT merge.
    So a minimal overlay file strips everything the user carefully
    configured: allowed directories, custom permissions, attribution
    defaults, effort level, etc. In particular, workspace-scoped users
    rely on ``permissions.additionalDirectories`` to reach configured
    workspace directories from their CWD. Preserve those settings for
    inherited-permission launches and so a later explicit permission mode
    does not unexpectedly change the user's configured workspace scope.

    Load the user's ``~/.claude/settings.json`` as the base and layer the
    companion's MCP permission + pre-send hook on top. Falls back to a
    minimal dict when the user has no global settings.

    Persistent top-HR session label via ``SessionStart`` hook
    ---------------------------------------------------------
    The launcher passes ``--name "<styled label>"`` at startup, painting
    ``📦 TokenPak Claude Companion`` (white ``📦 Token``, accent ``Pak``,
    muted ``Claude Companion``) over a solid fill so every glyph keeps
    contrast against the host's own header chrome. The label is only
    passed when it fits the current terminal — see
    :func:`_session_label_for_width`. But ``--name`` is per-session:
    ``/clear`` creates a *new* session (new ``session_id``) and the new
    session inherits no name — the top-HR reverts to default white/gray
    chrome with no branding.

    Claude Code's ``SessionStart`` hook fires on session-creation
    events (``startup``, ``clear``, ``resume``, ``compact``). When a
    hook emits ``hookSpecificOutput.sessionTitle``, the TUI uses that
    string for the new session's display label. We register a tiny
    bash hook (``hooks/session_start_name.sh``) so the label — including
    its styling — is reasserted after every session re-creation.

    The hook does not carry its own copy of the label. :func:`main`
    writes the resolved label to ``<run_dir>/session_title.json`` before
    exec and the hook simply prints that file, so the escape sequences
    have exactly one definition (in ``_formatting.colors``) and the two
    surfaces cannot drift. Escapes are stored as JSON ``\\u001b``
    literals — real ESC bytes are invalid in JSON strings — and decoded
    back to ESC by the consumer's parser. When the file is absent the
    hook stays silent and the host keeps its own default label.

    The terminal tab title is left to Claude Code, which repaints it on
    its own render loop; we never emit OSC-0 ourselves.

    User overrides win: only injects when the user has not configured
    a ``SessionStart`` entry in their global settings.
    """
    # Start the module, not its file: when the package is gone, Python ends with
    # 1 for a module but with 2 for a file, and 2 stops each prompt.
    hook_cmd = shlex.join(python_module_command("tokenpak.companion.hooks.pre_send"))
    compact_cmd = shlex.join(python_module_command("tokenpak.companion.hooks._compact"))

    # SessionStart hook that re-emits the session label after /clear.
    # Skipped when the bundled script is missing on this host. The payload path
    # is passed explicitly so the hook never has to re-derive the run dir.
    hooks_dir = Path(__file__).parent / "hooks"
    session_name_hook = hooks_dir / "session_start_name.sh"
    generated_dir = _generated_dir(config, run_dir)
    session_title_path = generated_dir / "session_title.json"
    session_name_cmd = (
        f"bash {shlex.quote(str(session_name_hook))} {shlex.quote(str(session_title_path))}"
        if session_name_hook.is_file()
        else None
    )

    settings: dict[str, Any] = {}
    user_settings_path = Path.home() / ".claude" / "settings.json"
    if user_settings_path.is_file():
        try:
            settings = json.loads(user_settings_path.read_text())
        except Exception:
            settings = {}
    # Ensure permissions.allow includes the companion's MCP glob
    permissions = settings.setdefault("permissions", {})
    allow = permissions.setdefault("allow", [])
    companion_glob = "mcp__tokenpak-companion__*"
    if companion_glob not in allow:
        allow.append(companion_glob)

    # Auto-add common workspace dirs to additionalDirectories when the
    # user hasn't configured them. Applies to multi-host setups whose
    # user-level ``~/.claude/settings.json`` is bare (e.g. ``{env: {...}}``
    # only) — without this, workspace-scoped sessions can't reach their
    # vault checkout or any operator-state directory, and every session
    # trips the sandbox. Only adds dirs that actually exist on this host
    # — no phantom paths. Operators who need additional candidate dirs
    # beyond ``~/vault`` can list them (absolute paths or names relative to
    # ``$HOME``) in the ``TOKENPAK_COMPANION_EXTRA_DIRS`` environment variable.
    # Entries are separated by the platform path separator (``:`` on POSIX,
    # ``;`` on Windows), matching the convention used by ``$PATH``.
    add_dirs = permissions.setdefault("additionalDirectories", [])
    candidates: list[Path] = [] if os.name == "nt" else [Path.home() / "vault"]
    extra = os.environ.get("TOKENPAK_COMPANION_EXTRA_DIRS", "")
    for entry in (s.strip() for s in extra.split(os.pathsep) if s.strip()):
        path = Path(entry)
        candidates.append(path if path.is_absolute() else Path.home() / entry)
    for candidate in candidates:
        if candidate.is_dir():
            candidate_str = str(candidate)
            if candidate_str not in add_dirs:
                add_dirs.append(candidate_str)

    # Compose the TokenPak pre-send hook with native/custom hooks. A custom
    # hook's block/deny decision remains in the event and TokenPak's budget
    # guard is present exactly once on repeated generation.
    if config.hooks_enabled:
        for event in cost_events(config):
            _merge_command_hook(settings, event, hook_cmd)

    # Install SessionStart hook — restores the branded top-HR label
    # after /clear. Only injected when the user has not configured
    # their own SessionStart hook (their override wins). Unlike the
    # UserPromptSubmit hook above, this is purely cosmetic and never
    # competes with user logic on the same matcher.
    if config.hooks_enabled and session_name_cmd is not None:
        hooks = settings.setdefault("hooks", {})
        if "SessionStart" not in hooks:
            hooks["SessionStart"] = [
                {
                    "matcher": "clear",
                    "hooks": [
                        {
                            "type": "command",
                            "command": session_name_cmd,
                        }
                    ],
                }
            ]

    if config.hooks_enabled and run_dir is not None:
        bind_hook = hooks_dir / "session_bind.sh"
        _merge_command_hook(settings, "SessionStart", shlex.join(["bash", str(bind_hook)]))
        # After the title hook, which looks whether the user has a SessionStart hook.
        _merge_command_hook(settings, "SessionStart", compact_cmd, matcher="compact")
    if status_line:
        native_script = Path(__file__).parent / "statusline" / "native.sh"
        settings["statusLine"] = {
            "type": "command",
            "command": shlex.join(["bash", str(native_script), *_shared_footer_arguments()]),
            "refreshInterval": 2,
        }

    if os.name == "nt":
        from .windows_claude import configure_native_settings

        configure_native_settings(
            settings,
            config,
            run_dir,
            status_line=status_line,
            replaced_commands={
                hook_cmd,
                compact_cmd,
                session_name_cmd,
                shlex.join(["bash", str(hooks_dir / "session_bind.sh")]),
            },
        )

    path = generated_dir / "settings.json"
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return str(path)


def _shared_footer_arguments() -> list[str]:
    """The places of ``footer.json`` and the command of the shared footer, for native.sh.

    With a ``footer.json`` in one of the places, or ``TOKENPAK_FOOTER_ITEMS`` or
    ``TOKENPAK_FOOTER_PRESET``, native.sh gives the redraw to the footer that
    Windows uses. Each home that a reader searches is named, also one that does
    not exist yet, so a file made during the session counts at the next redraw.
    """
    from tokenpak import _paths
    from tokenpak.status._footer_config import FILE_NAME

    places = [str(home / FILE_NAME) for home in _paths.read_candidates()]
    command = python_module_command("tokenpak.companion.hooks.windows_native")
    command[1:1] = ["-X", "utf8"]
    return [*places, "--", *command, "chosen-status"]


def _write_system_prompt(config: CompanionConfig, *, run_dir: Path | None = None) -> str:
    """Write the prompt fragment, adding style guidance only for lean."""
    path = _generated_dir(config, run_dir) / "companion-prompt.md"
    path.write_text(_SYSTEM_PROMPT + _style.directive(config.style), encoding="utf-8")
    return str(path)
