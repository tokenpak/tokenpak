"""doctor command — diagnose common TokenPak issues."""

from __future__ import annotations

__all__ = (
    "CANONICAL_PROXY_URL",
    "Colors",
    "DEFAULT_FLEET_CONFIG",
    "attribution_coverage",
    "build_lifecycle_summary",
    "companion_hook_integrity",
    "load_fleet_config",
    "run_doctor",
    "run_fleet_doctor",
    "run_stream_check",
    "verify_integration_target",
)


import contextlib
import http.client
import importlib.util
import json
import math
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime
from os import PathLike
from pathlib import Path
from typing import Any, Optional, TypedDict, cast

from tokenpak._paths import sqlite_uri
from tokenpak.cli.cli_doctor import _vault_index_block_count
from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core._usage_facts import removed_sql
from tokenpak.core.runtime._proxy_port import SavedPortError, checked_port, saved_port

from ._loopback_url import same_endpoint
from ._ssh_target import ssh_target


def _color_enabled() -> bool:
    """Whether to emit ANSI, per the shared contract.

    Delegates to ``_formatting.colors.supports_color``, which honours
    ``NO_COLOR``, ``TOKENPAK_NO_COLOR``, ``FORCE_COLOR`` and ``isatty()``.
    This module previously defined its own escape constants and emitted them
    unconditionally, so ``tokenpak doctor`` wrote 27 raw escape sequences into
    every redirected or piped run — including the "paste your doctor output"
    bug-report flow that SUPPORT.md asks users to follow.
    """
    try:
        from tokenpak._formatting.colors import supports_color

        return supports_color()
    except Exception:
        return False


def _print(*args: Any, **kwargs: Any) -> None:
    """Print Doctor output using the shared filename and Unicode escape spelling."""
    from tokenpak.cli.commands.home_migrate import _shown

    print(*(_shown(arg) if isinstance(arg, str) else arg for arg in args), **kwargs)


class Colors:
    """ANSI color codes + emoji markers, suppressed when color is unsupported."""

    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    RESET = "\033[0m"

    @staticmethod
    def _wrap(ansi: str, glyph: str, text: str, pad: str) -> str:
        if _color_enabled():
            return f"{ansi}{glyph}{Colors.RESET}{pad}{text}"
        return f"{glyph}{pad}{text}"

    @staticmethod
    def ok(text: str) -> str:
        return Colors._wrap(Colors.GREEN, "✅", text, "  ")

    @staticmethod
    def warn(text: str) -> str:
        return Colors._wrap(Colors.YELLOW, "⚠️", text, "   ")

    @staticmethod
    def fail(text: str) -> str:
        return Colors._wrap(Colors.RED, "❌", text, "  ")


def _proxy_port() -> int:
    """Use the migration idle check's port without changing the environment."""
    from tokenpak.cli.commands.update_apply import _port

    return _port()


def _proxy_get(path: str, port: int | None = None, timeout: int = 3) -> dict[str, Any] | None:
    """Fetch JSON from running proxy. Returns None if unreachable."""
    port = port or _proxy_port()
    try:
        resp = urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout)
        payload = json.loads(resp.read())
        if isinstance(payload, dict):
            return payload
        return None
    except Exception:
        return None


def _printable(text: str) -> str:
    """``text`` of a ledger or another program, without characters that control a terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _guard_of_proxy(
    port: int,
) -> tuple[bool | None, dict[str, Any], list[dict[str, Any]] | None, bool]:
    """What the running proxy says about its guard.

    Whether it is on (None: not said), its fixed limits, ``model_limits``, and whether the
    proxy says that it cannot read those. An older proxy does not have ``model_limits``,
    which is no such answer.
    """
    summary = _proxy_get(f"/v1/guard/summary?hours={7 * 24}", port=port) or {}
    config = summary.get("config")
    config = config if isinstance(config, dict) else {}
    enabled = config.get("enabled")
    kinds = dict.fromkeys(("warn_tokens", "block_tokens", "hard_block_tokens"), (int,))
    for name in ("warn", "block", "hard_block", "session_block"):
        kinds[f"{name}_cost_usd"] = (int, float)
    fixed = {name: config[name] for name in kinds if type(config.get(name)) in kinds[name]}
    limits = summary.get("model_limits")
    unreadable = "model_limits" in summary and limits is None
    if not isinstance(limits, list) or not all(
        isinstance(used, dict)
        and isinstance(used.get("rules"), list)
        and {"model", "text", "context_window"} <= used.keys()
        for used in limits
    ):
        limits = None
    return enabled if isinstance(enabled, bool) else None, fixed, limits, unreadable


def _proxy_problems(proxy_base: str) -> list[tuple[str, str]]:
    """Code and message of each problem in ``GET /ready``. Older proxies have none."""
    url = f"{proxy_base}/ready"
    try:
        try:
            with urllib.request.urlopen(url, timeout=8) as response:
                problems = json.loads(response.read())["problems"]
        except urllib.error.HTTPError as error:
            problems = json.loads(error.read())["problems"]
        return [(str(problem["code"]), str(problem["message"])) for problem in problems]
    except (OSError, ValueError, TypeError, KeyError, RecursionError, http.client.HTTPException):
        return []


_CANONICAL_HEALTH_FIELDS = {
    "status",
    "uptime_seconds",
    "version",
    # OS pid of the serving process — part of the envelope so the CLI can
    # verify that a healthy endpoint is the proxy it started.
    "pid",
    "requests_total",
    "requests_errors",
    "compression_ratio_avg",
    "is_degraded",
    "is_shutting_down",
    "in_flight_requests",
    "memory_guard",
    "admission",
    "agent_concurrency",
    "timestamp",
    "connection_pool",
    "circuit_breakers",
}


def _validate_canonical_health(payload: dict[str, Any]) -> tuple[bool, str]:
    """Validate the stable basic-health envelope before reporting a pass."""

    if set(payload) != _CANONICAL_HEALTH_FIELDS:
        return False, "top-level health fields do not match the canonical contract"
    status = payload.get("status")
    if not isinstance(status, str) or status not in {"ok", "degraded", "shutting_down"}:
        return False, "health status is missing or unknown"
    if not isinstance(payload.get("version"), str) or not payload["version"]:
        return False, "health version is missing or malformed"
    if not isinstance(payload.get("timestamp"), str) or not payload["timestamp"]:
        return False, "health timestamp is missing or malformed"
    for field in ("uptime_seconds", "requests_total", "requests_errors", "in_flight_requests"):
        value = payload.get(field)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or value < 0
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return False, f"health {field} is missing or malformed"
    pid_value = payload.get("pid")
    if not isinstance(pid_value, int) or isinstance(pid_value, bool) or pid_value <= 0:
        return False, "health pid is missing or malformed"
    compression = payload.get("compression_ratio_avg")
    if (
        not isinstance(compression, (int, float))
        or isinstance(compression, bool)
        or (isinstance(compression, float) and not math.isfinite(compression))
    ):
        return False, "health compression_ratio_avg is missing or malformed"
    for field in ("is_degraded", "is_shutting_down"):
        if not isinstance(payload.get(field), bool):
            return False, f"health {field} is missing or malformed"
    for field in (
        "memory_guard",
        "admission",
        "agent_concurrency",
        "connection_pool",
        "circuit_breakers",
    ):
        if not isinstance(payload.get(field), dict):
            return False, f"health {field} is missing or malformed"
    return True, ""


# Canonical proxy URL the routed Claude Code config is expected to point at.
# Mirrors install.PROXY_URL so the route check compares against the same value
# `tokenpak setup` writes. Overridable via TOKENPAK_PROXY_URL for non-default ports.
CANONICAL_PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")


def _selected_proxy_url() -> str:
    explicit = os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    if explicit:
        return explicit
    port = _proxy_port()
    return CANONICAL_PROXY_URL if port == 8766 else f"http://127.0.0.1:{port}"


_DISK_USAGE_MAX_ENTRIES = 5000
_DISK_USAGE_TIMEOUT_SECONDS = 0.25


@dataclass(frozen=True)
class _DiskUsageResult:
    total_bytes: int
    files: int
    entries: int
    truncated: bool = False
    reason: str = ""


def _measure_disk_usage(
    root: Path,
    *,
    max_entries: int = _DISK_USAGE_MAX_ENTRIES,
    timeout_s: float = _DISK_USAGE_TIMEOUT_SECONDS,
) -> _DiskUsageResult:
    """Return a bounded size estimate for TokenPak state."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    pending = [root]
    total_bytes = 0
    files = 0
    entries = 0

    def _truncated(reason: str) -> _DiskUsageResult:
        return _DiskUsageResult(
            total_bytes=total_bytes,
            files=files,
            entries=entries,
            truncated=True,
            reason=reason,
        )

    while pending:
        if entries >= max_entries:
            return _truncated(f"entry limit {max_entries}")
        if time.monotonic() >= deadline:
            return _truncated(f"timeout {timeout_s:.2f}s")

        current = pending.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entries += 1
                    if entries >= max_entries:
                        return _truncated(f"entry limit {max_entries}")
                    if time.monotonic() >= deadline:
                        return _truncated(f"timeout {timeout_s:.2f}s")
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            files += 1
                        elif entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue

    return _DiskUsageResult(total_bytes=total_bytes, files=files, entries=entries)


def _claude_settings_path() -> Path:
    """Path to Claude Code's settings.json (~/.claude/settings.json)."""
    return Path.home() / ".claude" / "settings.json"


def _api_key_setup_detail() -> str:
    """Detailed no-key setup guidance shared by default and verbose output."""
    examples = "    export ANTHROPIC_API_KEY=sk-..."
    if "setx ANTHROPIC_API_KEY" not in examples:
        examples = "\n".join(
            [
                examples.rstrip(),
                '    setx ANTHROPIC_API_KEY "sk-..."',
                "    set ANTHROPIC_API_KEY=sk-...",
            ]
        )
    return (
        "Claude Code OAuth/session auth can use the local proxy with no direct API key.\n"
        "To add a direct provider key, set one before launching TokenPak:\n"
        f"{examples}"
    )


def _route_state() -> tuple[str, str | None]:
    """Resolve Claude Code → TokenPak proxy routing state, honestly.

    Reads ``~/.claude/settings.json`` ``env.ANTHROPIC_BASE_URL`` and compares it
    to the canonical proxy URL. Returns ``(state, base_url)`` where ``state`` is:

    - ``"active"``      — base URL points at the canonical TokenPak proxy.
    - ``"other"``       — base URL is set but points elsewhere (a non-TokenPak gateway).
    - ``"not routed"``  — no settings file / no ANTHROPIC_BASE_URL key.
    - ``"unknown"``     — settings file present but unreadable or not a JSON
                          object (never fabricate).

    Never raises. A corrupt/unreadable settings file yields ``"unknown"`` rather
    than a made-up state (truth-over-polish). The file is read the way soft
    uninstall reads it, so a file one command can parse the other can too.
    """
    from . import install

    settings = _claude_settings_path()
    if not settings.exists():
        return ("not routed", None)
    try:
        data = install._load_settings_for_update(settings)
    except Exception:
        # File exists but is unreadable/corrupt — honest "unknown", not "not routed".
        return ("unknown", None)
    env = data.get("env")
    base_url = ""
    if isinstance(env, dict):
        base_url = str(env.get("ANTHROPIC_BASE_URL", "") or "").strip()
    if not base_url:
        return ("not routed", None)

    # Compare endpoints, not spellings: localhost:8766/ and 127.0.0.1:8766 are
    # the same TokenPak proxy. Soft uninstall compares the default loopback
    # proxy URLs the same way, so both commands agree on those routes.
    if same_endpoint(base_url, _selected_proxy_url()):
        return ("active", base_url)
    return ("other", base_url)


def _update_state() -> tuple[str, str | None]:
    """Resolve "is an update available?" from the CACHED L1 check only.

    Reuses the L1 update-check cache (``_update_cache._read_update_cache``) — it does
    NOT issue a fresh blocking network probe (truth-over-polish + zero added
    latency in doctor). Returns ``(state, latest)`` where ``state`` is:

    - ``"pending"``   — a newer version is staged or installed but not running
                        yet (local check, no network); ``latest`` is that version.
    - ``"available"`` — cached PyPI version is newer than the running version.
    - ``"current"``   — cached version is <= running version (up to date).
    - ``"unknown"``   — no usable cache (never checked yet, opted out, or the
                        cache is stale/empty); doctor reports ``Unknown`` rather
                        than forcing a network call.

    Never raises.
    """
    try:
        from tokenpak.core.runtime import update_pending

        _found = update_pending.detect()
        if _found.pending and _found.target:
            return ("pending", _found.target)
    except Exception:
        pass
    try:
        from tokenpak import _update_cache

        if _update_cache._update_nudge_opted_out():
            return ("unknown", None)
        _checked_at, cached_latest = _update_cache._read_update_cache()
        if not cached_latest:
            # No cached value (never run a launcher, or last check failed).
            return ("unknown", None)
        from packaging.version import Version as _PV

        from tokenpak import __version__ as current_ver

        if _PV(cached_latest) > _PV(current_ver):
            return ("available", cached_latest)
        return ("current", cached_latest)
    except Exception:
        return ("unknown", None)


def _proxy_owned() -> Optional[bool]:
    """Whether the answering proxy was started by this install.

    ``None`` when it cannot be determined. Kept separate from
    :func:`_proxy_state` so an existing caller of that function is unaffected.
    """
    try:
        from tokenpak.cli.commands import menu_status

        return menu_status.snapshot(probe=True).owned
    except Exception:
        return None


def _proxy_state() -> str:
    """Resolve proxy run-state honestly, reusing the scope#1 cached status source.

    Delegates to ``menu_status.snapshot()`` — the cached, non-blocking,
    backoff-protected probe introduced by the menu-renderer foundation — so
    doctor and the interactive menu agree on proxy state and neither fabricates.
    Returns one of ``running`` / ``stopped`` / ``starting`` / ``unknown``.
    Falls back to ``unknown`` if that module is unavailable.
    """
    try:
        from tokenpak.cli.commands import menu_status

        return menu_status.snapshot(probe=True).state
    except Exception:
        return "unknown"


# Lifecycle-summary glyphs (within the doctor 5-emoji allow-list: ✅ ⚠️ ❌).
_GLYPH = {"green": "✅", "yellow": "⚠️ ", "red": "❌"}

# stdlib box-drawing (no Rich/new deps) — matches the menu receipt-card charset.
_BOX = {
    "tl": "┌",
    "tr": "┐",
    "bl": "└",
    "br": "┘",
    "h": "─",
    "v": "│",
    "ml": "├",
    "mr": "┤",
}


def build_lifecycle_summary(
    *,
    version: str,
    setup_present: bool,
    route_state: str,
    proxy_state: str,
    proxy_owned: Optional[bool] = None,
    update_state: str,
    update_latest: str | None = None,
) -> str:
    """Build the compact lifecycle panel as a plain string (snapshot-testable).

    Pure string builder — takes already-resolved, honest values and renders a
    stdlib box-drawing panel. Each row carries a green/yellow/red glyph plus a
    single next-step hint. Unknown probes render ``Unknown`` (never fabricated).

    The five rows model the install → setup → route → proxy → update lifecycle:
      Installed · Setup · Routed · Proxy · Update
    """
    # (label, color, value, hint) — value/hint already honest.
    rows: list[tuple[str, str, str, str]] = []

    # Installed — the package is importable, so always green with the version.
    rows.append(("Installed", "green", f"v{version}", ""))

    # Setup — config.json present under the resolved home?
    if setup_present:
        rows.append(("Setup", "green", "config present", ""))
    else:
        rows.append(("Setup", "yellow", "no config", "Run: tokenpak setup"))

    # Routed — Claude Code → TokenPak proxy.
    if route_state == "active":
        rows.append(("Routed", "green", "active", ""))
    elif route_state == "other":
        rows.append(("Routed", "yellow", "other gateway", "Run: tokenpak setup"))
    elif route_state == "not routed":
        rows.append(("Routed", "yellow", "not routed", "Run: tokenpak integrate"))
    else:  # unknown
        rows.append(("Routed", "yellow", "Unknown", "Check ~/.claude/settings.json"))

    # Proxy — running / stopped / starting / unknown.
    if proxy_state == "running":
        if proxy_owned is False:
            # Something is serving the port, but not a process this install
            # started — so `tokenpak stop` and `tokenpak restart` will not act
            # on it. Reporting a green "running" hides that.
            rows.append(("Proxy", "yellow", "running (not ours)", "Not started by this install"))
        else:
            rows.append(("Proxy", "green", "running", ""))
    elif proxy_state == "starting":
        rows.append(("Proxy", "yellow", "starting", "wait for boot to finish"))
    elif proxy_state == "stopped":
        # `start`, not `restart`. Telling someone to restart a proxy that has
        # never run is the same incoherence as setup starting a daemon and
        # then instructing them to stop it.
        rows.append(("Proxy", "yellow", "stopped", "Run: tokenpak start"))
    else:  # unknown
        rows.append(("Proxy", "yellow", "Unknown", "Run: tokenpak status"))

    # Update — a pending (staged or installed) update first, then the cached L1 check.
    if update_state == "pending":
        rows.append(
            (
                "Update",
                "yellow",
                f"{update_latest} pending" if update_latest else "pending",
                "Run: tokenpak update apply",
            )
        )
    elif update_state == "available":
        rows.append(
            (
                "Update",
                "yellow",
                f"{update_latest} available" if update_latest else "available",
                "Run: tokenpak update",
            )
        )
    elif update_state == "current":
        rows.append(("Update", "green", "up to date", ""))
    else:  # unknown
        # A check that did not run is not a pass. This row was green, which
        # made a silently-swallowed ImportError (undeclared `packaging`) look
        # like a healthy result.
        rows.append(("Update", "yellow", "not checked", "Run: tokenpak update --check"))

    # --- render ---------------------------------------------------------------
    # The status glyphs (✅/⚠️/❌) and the arrow (→) occupy 2 terminal columns
    # each while ``len()`` counts them as 1. Measure *display* width so the right
    # border lines up regardless of how many wide glyphs a row carries.
    _wide = set(_GLYPH.values()) | {"✅", "⚠️", "⚠️ ", "❌", "→"}

    def _disp_width(text: str) -> int:
        w = 0
        for ch in text:
            o = ord(ch)
            if o == 0xFE0F:
                # VARIATION SELECTOR-16: zero-width on its own; it promotes the
                # preceding base symbol to emoji (already counted as 2 below).
                continue
            if (
                0x1F300 <= o <= 0x1FAFF  # emoji blocks (✅ ❌ etc.)
                or 0x2600 <= o <= 0x27BF  # misc symbols + dingbats (⚠ ✅)
                or o == 0x2192  # → rightwards arrow renders 2-wide in most terms
            ):
                w += 2
            else:
                w += 1
        return w

    title = "TokenPak lifecycle"
    body_texts: list[str] = []
    for label, color, value, hint in rows:
        glyph = _GLYPH[color]
        text = f" {glyph} {label:<10} {value}"
        if hint:
            text += f"  →  {hint}"
        body_texts.append(text)

    widest = max([_disp_width(title) + 1] + [_disp_width(t) for t in body_texts])
    inner = max(widest + 2, 40)

    def _line(text: str) -> str:
        pad = inner - _disp_width(text)
        if pad < 0:
            pad = 0
        return f"{_BOX['v']}{text}{' ' * pad}{_BOX['v']}"

    out: list[str] = []
    out.append(f"{_BOX['tl']}{_BOX['h'] * inner}{_BOX['tr']}")
    out.append(_line(f" {title}"))
    out.append(f"{_BOX['ml']}{_BOX['h'] * inner}{_BOX['mr']}")
    for text in body_texts:
        out.append(_line(text))
    out.append(f"{_BOX['bl']}{_BOX['h'] * inner}{_BOX['br']}")
    return "\n".join(out)


def verify_integration_target(key: str, proxy_url: str) -> tuple[bool, str]:
    """Lightweight post-apply check for a named integration target.

    Called from ``tokenpak integrate`` guided form after --apply succeeds.
    Returns (ok, human_message). Does NOT run the full doctor suite.
    Unknown keys return (True, "no verify available") rather than raising.
    """
    from tokenpak.cli.commands.integrate import _find as _integrate_find

    integration = _integrate_find(key)
    if integration is None:
        return (True, f"no verify available for unknown key {key!r}")
    if integration.verify_fn is None:
        return (True, "no verify available — run tokenpak status to confirm")
    try:
        return integration.verify_fn(proxy_url)
    except Exception as exc:
        return (False, f"verify raised: {exc}")


def attribution_coverage(
    db_path: str | PathLike[str],
) -> tuple[int, int, float | None]:
    """Return ``(known, total, pct)`` attribution coverage over the requests
    ledger — the share of rows whose origin is genuinely known (non-empty
    ``attribution_source``). Internal gate measure only; NOT a public number.
    Degrades to ``(0, 0, None)`` when the db / table / column is absent."""
    import sqlite3 as _sq

    try:
        conn = _sq.connect(str(db_path), timeout=2.0)
    except Exception:
        return (0, 0, None)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(requests)")]
        if "attribution_source" not in cols:
            return (0, 0, None)
        total = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] or 0
        known = (
            conn.execute(
                "SELECT COUNT(*) FROM requests "
                "WHERE attribution_source IS NOT NULL AND attribution_source != ''"
            ).fetchone()[0]
            or 0
        )
        pct = (100.0 * known / total) if total else None
        return (known, total, pct)
    except Exception:
        return (0, 0, None)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def companion_hook_integrity() -> "list[tuple[str, str, str]]":
    """Inspect installed companion hook configs for silent-failure hazards.

    Returns ``(status, message, detail)`` tuples for _record(). It reads the
    hook configs of Claude Code (``~/.claude/settings.json``) and Codex
    (``~/.codex/hooks.json``). A hook command that names a script path that no
    longer exists (e.g. a relocated or partially removed install) fails on
    every prompt. WARN listing the missing paths.
    """
    import shlex

    results: "list[tuple[str, str, str]]" = []
    hook_cmds: "list[str]" = []

    def _collect(hook_config: object) -> None:
        if not isinstance(hook_config, dict):
            return
        for groups in hook_config.values():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for h in group.get("hooks", []) or []:
                    if isinstance(h, dict):
                        cmd = str(h.get("command", "") or "")
                        if "tokenpak" in cmd.lower():
                            hook_cmds.append(cmd)

    for cfg_path in (
        _claude_settings_path(),
        Path.home() / ".codex" / "hooks.json",
    ):
        try:
            if not cfg_path.exists():
                continue
            data = json.loads(cfg_path.read_text())
        except Exception:
            continue
        if isinstance(data, dict):
            _collect(data.get("hooks", {}))

    if not hook_cmds:
        results.append(
            (
                "pass",
                "Companion hooks     not installed (no hook commands found)",
                "",
            )
        )
        return results

    missing: "list[str]" = []
    for cmd in hook_cmds:
        try:
            tokens = cmd.split() if os.name == "nt" else shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for token in tokens:
            if token.endswith((".sh", ".py")) and ("/" in token or "\\" in token):
                if not Path(token).exists():
                    missing.append(token)

    if missing:
        results.append(
            (
                "warn",
                f"Companion hooks     {len(missing)} installed hook script path(s) missing",
                "Missing: "
                + ", ".join(sorted(set(missing)))
                + " — these hooks fail on every prompt. Re-run the companion "
                "launcher (or reinstall) to repair the hook config.",
            )
        )

    else:
        results.append(
            (
                "pass",
                f"Companion hooks     {len(hook_cmds)} hook command(s) installed — scripts present",
                "",
            )
        )
    return results


def _custom_provider_counts() -> tuple[int | None, int | None, str]:
    """Return configured/registered custom-provider counts without fabricating."""
    try:
        from tokenpak.proxy.config import (
            CUSTOM_PROVIDER_CONFIGURED_COUNT,
            CUSTOM_PROVIDER_REGISTERED_COUNT,
        )

        return (
            int(CUSTOM_PROVIDER_CONFIGURED_COUNT),
            int(CUSTOM_PROVIDER_REGISTERED_COUNT),
            "",
        )
    except Exception as exc:
        return None, None, f"custom-provider registration inspection failed: {exc}"


def _migration_receipt_date(receipt: dict[str, Any]) -> str:
    date = receipt.get("migrated_at_utc")
    # Migration receipts have used this UTC format since they were introduced.
    if not isinstance(date, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", date
    ):
        return "an earlier run"
    try:
        datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return "an earlier run"
    return date


def _default_file_after(damaged: Path) -> tuple[str, list[str]]:
    """The default file with the port and the profile of a damaged one, where they can be read."""
    from tokenpak.config.check import check_settings
    from tokenpak.core.config_loader import generate_default_yaml

    default = text = generate_default_yaml()
    try:
        old = damaged.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default, []
    kept = []
    for name, value, line in (
        ("port", r"[0-9]{1,5}", r"port: 8766"),
        ("profile", r"[a-z]+", r"# profile: balanced"),
    ):
        # Also `"port": 9000` of a JSON file, and the port that setup saves below `proxy`.
        found = re.search(
            rf"""(?m)^[ \t{{]*["']?{name}["']?[ \t]*:[ \t]*["']?({value})["']?[ \t]*(?:[,}}#].*)?\r?$""",
            old,
        )
        if found:
            kept.append(f"{name} {found[1]}")
            text = re.sub(rf"(?m)^{line}\b", f"{name}: {found[1]}", text, count=1)
    if any(problem.error for problem in check_settings(yaml.safe_load(text))):
        return default, []
    return text, kept


def run_doctor(
    fix: bool = False,
    output_json: bool = False,
    verbose: bool = False,
    claude_code: bool = False,
    lifecycle: bool = False,
) -> int:
    """Run all diagnostic checks. Returns exit code (0=pass, 1=warn, 2=errors).

    Args:
        fix: Auto-fix issues where possible.
        output_json: Output results as machine-readable JSON instead of human text.
        verbose: Show extra detail for each check.
        claude_code: Run Claude Code integration checks (ENABLE_TOOL_SEARCH, mode, IDE).
        lifecycle: Render only the compact lifecycle summary panel and exit.
    """
    from tokenpak import _paths

    # Resolve through _paths so doctor reports the canonical home (~/.tpk/) when
    # present, and surfaces the legacy fallback when the user hasn't migrated.
    tokenpak_dir = _paths.home()

    # --- Lifecycle summary (default-visible; --lifecycle = only this) ---------
    # Built from honest, already-resolved probes: route state, the cached L1
    # update check (no fresh network call), the scope#1 cached proxy probe, and
    # config presence. Unknown probes render "Unknown", never a fabricated state.
    def _lifecycle_panel() -> str:
        from tokenpak import __version__ as _ver

        route_st, _ = _route_state()
        upd_st, upd_latest = _update_state()
        from tokenpak import _paths as _tp_paths_lc

        return build_lifecycle_summary(
            version=_ver,
            setup_present=_tp_paths_lc.is_configured(),
            route_state=route_st,
            proxy_state=_proxy_state(),
            proxy_owned=_proxy_owned(),
            update_state=upd_st,
            update_latest=upd_latest,
        )

    if lifecycle and not output_json:
        # --lifecycle: render the panel alone and exit (no full check suite).
        _print()
        _print(_lifecycle_panel())
        _print()
        return 0

    if not output_json:
        _print("\nTOKENPAK  |  Doctor")
        _print("──────────────────────────────\n")
        # Default doctor run leads with the lifecycle summary so the operator
        # sees the install→setup→route→proxy→update story up front.
        _print(_lifecycle_panel())
        _print()

    counts = {"pass": 0, "warn": 0, "fail": 0, "expected": 0}
    fixes: list[tuple[str, Path]] = []
    checks: list[dict[str, str]] = []

    # A virgin install used to raise ~10 warnings that were all the same fact
    # said ten ways: no config, so no proxy, so no traffic, so no monitor.db,
    # so no error rate and no savings. A first-run user cannot tell which of
    # those they are supposed to act on, and the honest answer is one action.
    #
    # When nothing has been configured yet, checks whose failure is *entailed*
    # by that are recorded as "expected" rather than "warn": still listed,
    # still in --json, but not counted against the user and not competing with
    # the one instruction that resolves them.
    # Same predicate the lifecycle panel uses, so the panel and the check list
    # cannot disagree about whether this install has been set up.
    pre_setup = not _paths.is_configured()

    from tokenpak.cli.commands.home_migrate import _shown, _shown_tree

    def _record(
        name: str,
        status: str,
        message: str,
        detail: str = "",
        entailed_by_setup: bool = False,
    ) -> None:
        """Record a check result and optionally print it.

        ``entailed_by_setup`` marks a check that cannot pass before setup has
        run. Before setup it degrades to "expected"; after setup it is a real
        warning, because then the cause is something else.
        """
        if entailed_by_setup and pre_setup and status == "warn":
            status = "expected"
        # Paths can hold filename bytes that are not UTF-8; write those as escapes
        # so neither a strict UTF-8 stdout nor a JSON reader meets a lone surrogate.
        message, detail = _shown(message), _shown(detail)
        checks.append({"check": name, "status": status, "message": message, "detail": detail})
        counts[status] += 1
        if not output_json:
            if status == "pass":
                _print(Colors.ok(message))
            elif status == "warn":
                _print(Colors.warn(message))
            elif status == "expected":
                _print(f"   ·  {message}")
            else:
                _print(Colors.fail(message))
            if verbose and detail:
                for line in detail.splitlines():
                    _print(f"         {line}")

    # === Check 0: home-directory boundary ==========================================
    # Reports the resolved TokenPak home + flags legacy paths that should
    # be migrated. Cheap, side-effect-free, runs before everything else
    # so the operator sees the boundary state up front. A recorded incomplete
    # migration comes first: it is a fact about unresolved data, whichever home
    # reads currently resolve to.
    # The boundary check and the idle check below share one scan of the legacy tree.
    written_since: list[list[str] | None] = []

    def _written_since_migration() -> list[str] | None:
        if not written_since:
            written_since.append(_paths.legacy_written_since_migration())
        return written_since[0]

    if _paths.is_migration_incomplete():
        receipt = _paths.read_migration_receipt() or {}
        when = _migration_receipt_date(receipt)
        left = _paths.migration_unresolved(receipt)
        listed = receipt.get("unresolved")
        entries = listed if isinstance(listed, list) else []
        names = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            if not isinstance(path, str) or not path:
                continue
            # Receipt JSON can contain escaped NULs or lone surrogates.
            if re.search(r"[\x00\ud800-\udfff]", path):
                continue
            names.append(path)
        example = f" (for example {', '.join(names[:3])})" if names else ""
        count = f"{left} unresolved" if left else "items unresolved"
        _record(
            "home_boundary",
            "warn",
            f"~/{_paths.CANONICAL_DIRNAME}/ boundary    migration incomplete: {count}",
            detail=(
                f"The migration on {when} left items unresolved{example}, so "
                f"{_paths.legacy_home()} may still hold the only copy of some data. Keep it. "
                "Run `tokenpak home migrate` to see what needs review, resolve each item, then "
                "run `tokenpak home migrate --apply` again."
            ),
        )
    elif _paths.is_legacy_active():
        _record(
            "home_boundary",
            "warn",
            f"~/.tpk/ boundary    legacy: {_paths.legacy_home()}",
            detail=(
                "Using legacy ~/.tokenpak/ — canonical ~/.tpk/ is "
                "absent. Run `tokenpak home migrate` to copy your "
                "state to ~/.tpk/ (non-destructive, backup-first)."
            ),
        )
    elif _paths.is_migrated_home():
        receipt = _paths.read_migration_receipt() or {}
        when = _migration_receipt_date(receipt)
        newer = _written_since_migration()
        if newer is None:
            _record(
                "home_boundary",
                "warn",
                "~/.tpk/ boundary    could not check for later legacy writes",
                detail=(
                    "The migration receipt needs a valid timestamp to check for later writes. "
                    f"{_paths.legacy_home()} may still hold newer data. Keep it. "
                    "Run `tokenpak home migrate` to review the dry-run plan."
                ),
            )
        elif newer:
            _record(
                "home_boundary",
                "warn",
                "~/.tpk/ boundary    legacy home written after migration",
                detail=(
                    f"Something wrote to {_paths.legacy_home()} after the migration on "
                    f"{when} (for example {', '.join(newer[:3])}). Run "
                    "`tokenpak home migrate` to see what is new, then "
                    "`tokenpak home migrate --apply`."
                ),
            )
        else:
            _record(
                "home_boundary",
                "pass",
                f"~/.tpk/ boundary    migrated on {when}",
                detail=(
                    f"The legacy home {_paths.legacy_home()} is kept as a backup and "
                    "can be removed after you are satisfied."
                ),
            )
    elif _paths.is_split_home():
        _record(
            "home_boundary",
            "warn",
            "~/.tpk/ boundary    split home: both homes hold state",
            detail=(
                f"Both {_paths.canonical_home()} and {_paths.legacy_home()} "
                "hold TokenPak state, so some processes read one and some the "
                "other. Run `tokenpak home migrate` to review the dry-run plan before applying it."
            ),
        )
    elif _paths.has_legacy() and _paths.has_canonical():
        _record(
            "home_boundary",
            "warn",
            "~/.tpk/ boundary    canonical + legacy both present",
            detail=(
                f"Both {_paths.canonical_home()} and "
                f"{_paths.legacy_home()} exist. "
                "Run `tokenpak home migrate` to see whether the legacy directory "
                f"holds anything ~/{_paths.CANONICAL_DIRNAME}/ lacks, and keep it until "
                "a migration has finished with nothing unresolved."
            ),
        )
    else:
        _record(
            "home_boundary",
            "pass",
            f"~/.tpk/ boundary    {tokenpak_dir}",
        )

    # Whether `tokenpak home migrate --apply` would be refused right now. Only a
    # pending or incomplete migration needs that answer. A finished one (a
    # complete receipt and no legacy writes since, as the boundary check reads
    # them) keeps the legacy home as a backup, so ordinary use is not a problem.
    # A legacy path that is not a directory leaves `home migrate` nothing to
    # migrate, so it needs no answer either.
    if (
        _paths.legacy_home().is_dir()
        and not os.environ.get(_paths.ENV_VAR, "").strip()
        and not (
            _paths.migration_receipt_complete(_paths.read_migration_receipt())
            and _written_since_migration() == []
        )
    ):
        from tokenpak.cli.commands.home_migrate import _is_dangling, _preview_idle_check

        legacy = _paths.legacy_home()
        canonical = _paths.canonical_home()
        if not _is_dangling(canonical):
            # Reads locks without opening a database, so Doctor changes no file.
            activity, idle_check_error = _preview_idle_check(legacy, canonical)
            if activity:
                _record(
                    "home_migration_idle",
                    "warn",
                    f"Home migration: TokenPak is in use: {'; '.join(activity)}",
                )
            elif idle_check_error:
                _record(
                    "home_migration_idle",
                    "warn",
                    f"Home migration idle check could not complete: {idle_check_error}",
                )

    # Name legacy-only settings unless migration already ran and the legacy
    # file has not changed since (the user may have removed a setting on purpose).
    if not _paths.is_legacy_active() and not os.environ.get(_paths.ENV_VAR, "").strip():
        import tempfile

        from tokenpak.cli.commands.home_migrate import (
            MERGE,
            _Ctx,
            _process,
            _YamlLimit,
            shadowed_settings,
        )
        from tokenpak.core.config_loader import config_read_path

        legacy = _paths.legacy_home()
        canonical = _paths.canonical_home()
        config_name = _paths.CONFIG_CANONICAL
        try:
            shadowed = shadowed_settings(legacy, canonical)
        except _YamlLimit as error:
            shadowed = []
            _record(
                "home_config",
                "warn",
                f"Settings of the two homes were not compared: {error}",
                detail=f"Compare {config_name} in {legacy} and {canonical} yourself.",
            )
        if shadowed and (
            not _paths.is_migrated_home()
            or (config_writes := _paths.legacy_written_since_migration(config_only=True)) is None
            or config_name in config_writes
        ):
            setting_names = ", ".join(shadowed[:5]) + (
                f" and {len(shadowed) - 5} more" if len(shadowed) > 5 else ""
            )
            legacy_config = legacy / config_name
            canonical_config = _paths.config_write_path()
            effective = config_read_path()
            if effective == legacy_config:
                label = "Active legacy settings"
                detail = f"Settings from {effective} are in effect: {setting_names}."
            else:
                label = "Ignored settings" if effective == canonical_config else "Legacy settings"
                detail = (
                    f"Settings are read from {effective}. Legacy-only settings: {setting_names}."
                )

            # Plan only the YAML entry. The full migration may inspect databases
            # and other unrelated state.
            advice = "Run `tokenpak home migrate` to review the dry-run plan."
            try:
                with tempfile.TemporaryDirectory(prefix="tokenpak-doctor-") as scratch:
                    ctx = _Ctx(legacy, canonical, False, Path(scratch), "")
                    _process(legacy_config, canonical_config, config_name, ctx)
            except OSError as error:
                advice = f"Could not plan the YAML merge ({error}). {advice}"
            else:
                item = next((item for item in ctx.items if item.path == config_name), None)
                if item and item.action == MERGE:
                    advice += (
                        " If the plan confirms the merge, run `tokenpak home migrate --apply`."
                    )
                elif item:
                    advice = (
                        f"Migration reports: {item.detail}. "
                        f"Review {legacy_config} and manually carry the settings you want into "
                        f"{canonical_config}."
                    )
            _record(
                "home_config",
                "warn",
                f"{label}    {len(shadowed)} only in {legacy_config}",
                detail=f"{detail} {advice}",
            )

    # === Check 0b: custom-provider registration truth ===========================
    custom_configured, custom_registered, custom_provider_error = _custom_provider_counts()
    custom_provider_summary: dict[str, int | str | None] = {
        "configured": custom_configured,
        "registered": custom_registered,
        "error": custom_provider_error or None,
    }
    if custom_provider_error:
        _record(
            "custom_providers",
            "warn",
            "Custom providers    registration state unavailable",
            detail=custom_provider_error,
        )
    elif custom_configured is None or custom_registered is None:
        _record(
            "custom_providers",
            "warn",
            "Custom providers    registration state unavailable",
            detail="Configured and registered counts could not be resolved.",
        )
    elif custom_registered < custom_configured:
        _record(
            "custom_providers",
            "warn",
            f"Custom providers    {custom_registered}/{custom_configured} registered",
            detail=(
                f"{custom_configured - custom_registered} configured provider(s) were skipped; "
                "inspect startup warnings and validate endpoint/format entries."
            ),
        )
    else:
        _record(
            "custom_providers",
            "pass",
            f"Custom providers    {custom_registered}/{custom_configured} registered",
            detail="Configured and successfully registered custom-provider counts agree.",
        )

    # === Check 1: Canonical proxy health ========================================
    proxy_port = _proxy_port()
    health = _proxy_get("/health", port=proxy_port)
    if health is not None:
        health_valid, health_reason = _validate_canonical_health(health)
        status = health.get("status", "unknown")
        requests_total = health.get("requests_total")
        requests_errors = health.get("requests_errors")
        is_degraded = health.get("is_degraded")
        if health_valid:
            _record(
                "proxy_health",
                "pass",
                f"Proxy reachable     port {proxy_port} — status={status}, "
                f"{requests_total} reqs, {requests_errors} errors",
                detail=(
                    f"status={status} requests_total={requests_total} "
                    f"requests_errors={requests_errors} is_degraded={is_degraded}"
                ),
            )
            for code, message in _proxy_problems(f"http://127.0.0.1:{proxy_port}"):
                _record("proxy_ready", "warn", f"Proxy problem       {message}", detail=code)
        else:
            _record(
                "proxy_health",
                "warn",
                f"Proxy reachable     port {proxy_port} — health payload unavailable",
                detail=health_reason,
            )

        # Attribution coverage — % of ledger rows with a genuinely known origin
        # (non-empty attribution_source). Internal gate measure; NOT a public
        # number. Informational only — does not fail/penalize the doctor exit.
        try:
            _mon_db = _paths.monitor_db("read")
        except Exception:
            _mon_db = None
        if _mon_db is not None:
            _cov_known, _cov_total, _cov_pct = attribution_coverage(_mon_db)
            if _cov_total > 0 and _cov_pct is not None:
                _record(
                    "attribution_coverage",
                    "pass",
                    f"Attribution         {_cov_pct:.0f}% known origin "
                    f"({_cov_known}/{_cov_total} reqs)",
                    detail=f"non-empty attribution_source on {_cov_known}/{_cov_total} requests rows",
                )
    else:
        # Fall back to TCP check
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            rc = sock.connect_ex(("127.0.0.1", proxy_port))
            sock.close()
            if rc == 0:
                _record(
                    "proxy_health",
                    "warn",
                    f"Proxy port open     port {proxy_port} — /health unreachable",
                )
            else:
                _record(
                    "proxy_health",
                    "warn",
                    f"Proxy not running   port {proxy_port} — start with: tokenpak start",
                    entailed_by_setup=True,
                )
        except Exception:
            _record(
                "proxy_health",
                "warn",
                f"Proxy not reachable port {proxy_port} — check failed",
            )

    # === Check 1b: Routing state (Claude Code → TokenPak proxy) ==================
    # Promoted into the DEFAULT run (previously only surfaced under --claude-code).
    # Derived from ~/.claude/settings.json env.ANTHROPIC_BASE_URL vs the canonical
    # proxy URL. Honest: a corrupt/unreadable settings file reports "unknown",
    # never a fabricated routed/not-routed verdict.
    _route_st, _route_url = _route_state()
    if _route_st == "active":
        _record(
            "routing",
            "pass",
            f"Routing             Claude Code → TokenPak proxy (active) — {_route_url}",
            detail=f"ANTHROPIC_BASE_URL={_route_url} matches canonical {_selected_proxy_url()}",
        )
    elif _route_st == "other":
        _record(
            "routing",
            "warn",
            f"Routing             Claude Code → other gateway (not TokenPak) — {_route_url}\n"
            "                    Fix: tokenpak setup",
            detail=f"ANTHROPIC_BASE_URL={_route_url} (not the canonical {_selected_proxy_url()})",
        )
    elif _route_st == "not routed":
        _record(
            "routing",
            "warn",
            "Routing             Claude Code → TokenPak proxy (not routed) — run: tokenpak integrate claude-code",
            entailed_by_setup=True,
            detail="No ANTHROPIC_BASE_URL in ~/.claude/settings.json (or file absent)",
        )
    else:  # unknown
        _record(
            "routing",
            "warn",
            "Routing             Unknown — ~/.claude/settings.json present but unreadable",
            detail="settings.json exists but could not be parsed; not fabricating a route verdict",
        )

    # === Check 2: DB path and row count =========================================
    # D5 (feed normalization): resolve via the canonical candidate chain
    # (_paths.monitor_db) instead of home()/monitor.db, so doctor reads the SAME
    # DB as status, _cli_core, and the proxy writer. home() alone bypasses the
    # chain — once ~/.tpk/ exists without a monitor.db, home() points there and
    # doctor would report "not found" while the proxy writes ~/.tokenpak/ or
    # ~/tokenpak/ (the latent split-brain). Falls back to home()/monitor.db only
    # if the resolver finds nothing (preserves the prior "not found" path).
    _resolved_db = _paths.monitor_db(mode="read")
    db_path = _resolved_db if _resolved_db is not None else (tokenpak_dir / "monitor.db")
    if db_path.exists():
        conn = None
        try:
            conn = sqlite3.connect(sqlite_uri(db_path.resolve(), "mode=ro"), uri=True)
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM requests")
            row_count = cur.fetchone()[0]
            conn.close()
            _record(
                "db_rowcount",
                "pass",
                f"Monitor DB          {db_path} — {row_count:,} rows",
                detail=f"path={db_path} rows={row_count}",
            )
        except Exception as exc:
            _record(
                "db_rowcount",
                "warn",
                f"Monitor DB          {db_path} — could not query: {exc}",
            )
        finally:
            if conn is not None:
                conn.close()
    else:
        _record(
            "db_rowcount",
            "warn",
            f"Monitor DB          not found — {db_path} (starts populating on first request)",
            entailed_by_setup=True,
        )

    # === Check 3: DB schema version =============================================
    if db_path.exists():
        conn = None
        try:
            conn = sqlite3.connect(sqlite_uri(db_path.resolve(), "mode=ro"), uri=True)
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
            )
            has_table = cur.fetchone() is not None
            if has_table:
                cur.execute(
                    "SELECT version, applied_at, description FROM schema_version "
                    "ORDER BY version DESC LIMIT 1"
                )
                row = cur.fetchone()
                if row:
                    ver, applied_at, desc = row
                    _record(
                        "db_schema_version",
                        "pass",
                        f"DB schema version   v{ver} — applied {applied_at[:10]}",
                        detail=f"version={ver} applied_at={applied_at} desc={desc}",
                    )
                else:
                    _record(
                        "db_schema_version",
                        "warn",
                        "DB schema version   schema_version table empty",
                    )
            else:
                # Monitor initializes tables directly; version metadata comes
                # from an optional migration module. Its absence cannot date
                # the database, even when requests have already been recorded.
                _record(
                    "db_schema_version",
                    "warn",
                    "DB schema version   not recorded (no schema_version table)",
                )
            conn.close()
        except Exception as exc:
            _record(
                "db_schema_version",
                "warn",
                f"DB schema version   could not check: {exc}",
            )
        finally:
            if conn is not None:
                conn.close()

    # === Check 4: Budget controller row count ===================================
    if db_path.exists():
        conn = None
        try:
            conn = sqlite3.connect(sqlite_uri(db_path.resolve(), "mode=ro"), uri=True)
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='budget_alerts'"
            )
            has_budget = cur.fetchone() is not None
            if has_budget:
                cur.execute("SELECT COUNT(*) FROM budget_alerts")
                alert_count = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM budget_alerts WHERE triggered = 1")
                triggered_count = cur.fetchone()[0]
                if triggered_count > 0:
                    _record(
                        "budget_controller",
                        "warn",
                        f"Budget controller   {alert_count} alert rows, "
                        f"{triggered_count} triggered",
                        detail=f"total_alerts={alert_count} triggered={triggered_count}",
                    )
                else:
                    _record(
                        "budget_controller",
                        "pass",
                        f"Budget controller   {alert_count} alert rows, 0 triggered",
                        detail=f"total_alerts={alert_count} triggered=0",
                    )
            else:
                _record(
                    "budget_controller",
                    "warn",
                    "Budget controller   alert history unavailable (no budget_alerts table)",
                )
            conn.close()
        except Exception as exc:
            _record(
                "budget_controller",
                "warn",
                f"Budget controller   could not check: {exc}",
            )
        finally:
            if conn is not None:
                conn.close()

    # === Check 5: Shadow reader configuration ===================================
    # Feature-specific state is not part of canonical /health. Inspect the
    # resolved proxy configuration instead of treating a missing field as a
    # measured disabled or failure state.
    try:
        from tokenpak.proxy.config import SHADOW_ENABLED

        if SHADOW_ENABLED:
            _record(
                "shadow_reader",
                "pass",
                "Shadow reader       enabled by resolved proxy configuration",
            )
        else:
            _record(
                "shadow_reader",
                "warn",
                "Shadow reader       disabled by resolved proxy configuration",
            )
    except Exception as exc:
        _record(
            "shadow_reader",
            "warn",
            "Shadow reader       configuration unavailable",
            detail=str(exc),
        )

    # === Check 6: Trace enabled =================================================
    # Report the *resolved* setting and say where it came from. Reading
    # os.environ alone was wrong twice over: proxy config used to setdefault
    # the whole profile at import, so this printed "enabled (TOKENPAK_TRACE=1)"
    # for a variable the user never set; and a config-file or profile value
    # that genuinely enabled tracing was invisible here.
    active_profile = ""
    try:
        from tokenpak.proxy import config as _pxcfg

        trace_enabled = bool(_pxcfg.TRACE_ENABLED)
        trace_origin = _pxcfg.setting_origin("TOKENPAK_TRACE")
        active_profile = _pxcfg.ACTIVE_PROFILE
    except Exception:
        raw = os.environ.get("TOKENPAK_TRACE", "0").strip()
        trace_enabled = raw.lower() not in ("0", "", "false")
        trace_origin = "env" if os.environ.get("TOKENPAK_TRACE") is not None else "default"

    _origin_note = {
        "env": "TOKENPAK_TRACE in your environment",
        "profile": f"profile default: {active_profile}" if active_profile else "profile default",
        "default": "built-in default",
        "config": "config file",
    }.get(trace_origin, trace_origin)

    if trace_enabled:
        _record(
            "trace_enabled",
            "pass",
            f"Trace mode          enabled ({_origin_note})",
        )
    else:
        _record(
            "trace_enabled",
            "pass",
            f"Trace mode          disabled ({_origin_note}) — normal",
        )

    # === Check 7: Vault index freshness =========================================
    # Vault state is not part of canonical /health. Read the durable index
    # directly so absent telemetry cannot become a false zero or disabled state.
    index_path = tokenpak_dir / "index.json"
    try:
        block_count = _vault_index_block_count(index_path)
        if block_count is None:
            _record(
                "vault_index",
                "warn",
                "Vault index         not found (run: tokenpak index <path>)",
            )
        elif block_count > 0:
            age_hours = (time.time() - os.path.getmtime(index_path)) / 3600
            status = "warn" if age_hours > 24 else "pass"
            age_note = f"stale ({age_hours:.1f}h)" if age_hours > 24 else f"{age_hours:.1f}h old"
            _record(
                "vault_index",
                status,
                f"Vault index         {index_path} — {block_count:,} blocks, {age_note}",
            )
        else:
            _record(
                "vault_index",
                "warn",
                f"Vault index         {index_path} — 0 blocks (run: tokenpak index)",
            )
    except (OSError, ValueError):
        _record(
            "vault_index",
            "fail",
            f"Vault index         {index_path} — invalid JSON",
        )

    # === Check 7b: Registered vault paths staleness ============================
    # Reads vault.yaml under the resolved TokenPak home + per-path index
    # health and warns when a registered directory's last rebuild is older
    # than expected interval × 2, when the path is missing, when metadata
    # is corrupt, or when the previous reindex failed. Manual schedules
    # don't warn solely on age. Does not fail unrelated checks.
    try:
        from tokenpak.vault import doctor_check as _vds03

        _vds03_findings, _vds03_err = _vds03.load_and_check()
        if _vds03_err is not None:
            _record(
                "vault_paths_staleness",
                "warn",
                f"Vault paths        {_vds03_err}",
                detail=_vds03_err,
            )
        elif not _vds03_findings:
            _record(
                "vault_paths_staleness",
                "pass",
                "Vault paths        no registered paths (index one with: tokenpak index <path>)",
            )
        else:
            summary = _vds03.summarize(_vds03_findings)
            for finding in _vds03_findings:
                _record(
                    f"vault_path:{finding.status}",
                    finding.severity,
                    f"Vault path         {finding.message}",
                    detail=(
                        f"path={finding.path} status={finding.status} "
                        f"schedule={finding.schedule} "
                        f"age_seconds={finding.age_seconds} "
                        f"threshold_seconds={finding.threshold_seconds} "
                        f"last_indexed={finding.last_indexed} "
                        f"last_index_status={finding.last_index_status}"
                    ),
                )
            warn_total = sum(
                summary.get(k, 0) for k in ("stale", "missing", "never", "corrupt", "failed")
            )
            if warn_total == 0:
                _record(
                    "vault_paths_summary",
                    "pass",
                    f"Vault paths        all {summary.get('ok', 0)} registered path(s) fresh",
                    detail=str(summary),
                )
            else:
                _record(
                    "vault_paths_summary",
                    "warn",
                    (
                        f"Vault paths        "
                        f"{summary.get('stale', 0)} stale / "
                        f"{summary.get('missing', 0)} missing / "
                        f"{summary.get('never', 0)} never / "
                        f"{summary.get('corrupt', 0)} corrupt / "
                        f"{summary.get('failed', 0)} failed "
                        f"(of {sum(summary.values())} registered)"
                    ),
                    detail=str(summary),
                )
    except Exception as exc:
        # Per spec: must not fail unrelated doctor checks. Bubble as a warn.
        _record(
            "vault_paths_staleness",
            "warn",
            f"Vault paths        check failed: {exc}",
            detail=str(exc),
        )

    # === Check 8: Recent error rate from last 100 requests ======================
    if db_path.exists():
        conn = None
        try:
            conn = sqlite3.connect(sqlite_uri(db_path.resolve(), "mode=ro"), uri=True)
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM (  SELECT id FROM requests ORDER BY id DESC LIMIT 100)"
            )
            total_recent = cur.fetchone()[0]
            if total_recent > 0:
                cur.execute(
                    "SELECT COUNT(*) FROM requests WHERE id IN ("
                    "  SELECT id FROM requests ORDER BY id DESC LIMIT 100"
                    ") AND (status_code >= 400 OR status_code = 0)"
                )
                error_count = cur.fetchone()[0]
                error_rate = (error_count / total_recent) * 100
                if error_count == 0:
                    _record(
                        "recent_error_rate",
                        "pass",
                        f"Recent error rate   0/{total_recent} errors (0.0%) — last 100 requests",
                        detail=f"errors={error_count} total={total_recent} rate=0.0%",
                    )
                elif error_rate < 5:
                    _record(
                        "recent_error_rate",
                        "warn",
                        f"Recent error rate   {error_count}/{total_recent} errors "
                        f"({error_rate:.1f}%) — last 100 requests",
                        detail=f"errors={error_count} total={total_recent} rate={error_rate:.1f}%",
                    )
                else:
                    _record(
                        "recent_error_rate",
                        "fail",
                        f"Recent error rate   {error_count}/{total_recent} errors "
                        f"({error_rate:.1f}%) — last 100 requests (HIGH)",
                        detail=f"errors={error_count} total={total_recent} rate={error_rate:.1f}%",
                    )
            else:
                _record(
                    "recent_error_rate",
                    "warn",
                    "Recent error rate   no requests in DB yet",
                )
            conn.close()
        except Exception as exc:
            _record(
                "recent_error_rate",
                "warn",
                f"Recent error rate   could not compute: {exc}",
            )
        finally:
            if conn is not None:
                conn.close()
    else:
        _record(
            "recent_error_rate",
            "warn",
            "Recent error rate   monitor.db not found",
            entailed_by_setup=True,
        )

    # === Check 9: Token savings summary from last 100 requests ==================
    if db_path.exists():
        conn = None
        try:
            conn = sqlite3.connect(sqlite_uri(db_path.resolve(), "mode=ro"), uri=True)
            cur = conn.cursor()
            columns = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(requests)")}
            cur.execute(
                "SELECT "
                "  COUNT(*) as total, "
                f"  {sum_sql('input_tokens', 'NULL')} as total_input, "
                f"  {sum_sql('input_tokens - removed', 'NULL')} as total_sent, "
                f"  {sum_sql('removed', 'NULL')} as tokens_saved, "
                f"  {sum_sql('estimated_cost', 'NULL')} as total_cost "
                "FROM ("
                f"  SELECT input_tokens, {removed_sql(columns)} AS removed, estimated_cost "
                "  FROM requests "
                "  WHERE compressed_tokens IS NOT NULL AND input_tokens > 0 "
                f"  AND {answered_only(conn)} "
                "  ORDER BY id DESC LIMIT 100"
                ")"
            )
            row = cur.fetchone()
            conn.close()
            if row and row[0] and row[0] > 0:
                total, total_input, total_sent, tokens_saved, total_cost = row
                if math.inf in row:
                    raise ValueError("a total is too large")
                tokens_saved = tokens_saved or 0
                total_input = total_input or 0
                pct_saved = (tokens_saved / total_input * 100) if total_input > 0 else 0
                cost_str = f"${total_cost:.4f}" if total_cost else "$0.0000"
                _record(
                    "token_savings",
                    "pass",
                    f"Token savings       {tokens_saved:,} saved ({pct_saved:.1f}%) "
                    f"— {total} reqs, cost {cost_str}",
                    detail=(
                        f"total_input={total_input:,} sent={total_sent:,} "
                        f"saved={tokens_saved:,} ({pct_saved:.1f}%) cost={cost_str}"
                    ),
                )
            else:
                _record(
                    "token_savings",
                    "warn",
                    "Token savings       no compressed request data yet",
                )
        except Exception as exc:
            _record(
                "token_savings",
                "warn",
                f"Token savings       could not compute: {exc}",
            )
        finally:
            if conn is not None:
                conn.close()
    else:
        _record(
            "token_savings",
            "warn",
            "Token savings       monitor.db not found",
            entailed_by_setup=True,
        )

    # === Check 10: Env var conflicts ============================================
    env_issues: list[str] = []

    # Each port is correct, but the variable wins over the saved port.
    port_env = os.environ.get("TOKENPAK_PORT", "").strip()
    if port_env:
        try:
            port, saved = checked_port(port_env, "TOKENPAK_PORT"), saved_port()
        except SavedPortError:
            env_issues.append(f"TOKENPAK_PORT={port_env} is not a port from 1 to 65535")
        else:
            if saved not in (None, port):
                env_issues.append(f"TOKENPAK_PORT={port_env} is used, not the saved port {saved}")

    # Check known conflict combos
    anth_key = os.environ.get("ANTHROPIC_API_KEY", "")
    anth_oauth = os.environ.get("ANTHROPIC_OAUTH_TOKEN", "")
    anth_oauth2 = os.environ.get("ANTHROPIC_OAUTH_TOKEN2", "")
    if anth_key and (anth_oauth or anth_oauth2):
        env_issues.append(
            "ANTHROPIC_API_KEY set alongside ANTHROPIC_OAUTH_TOKEN — may cause auth conflicts"
        )

    # Check for conflicting upstream overrides
    if os.environ.get("TOKENPAK_BASE_URL") and os.environ.get("ANTHROPIC_BASE_URL"):
        env_issues.append(
            "Both TOKENPAK_BASE_URL and ANTHROPIC_BASE_URL set — potential routing conflict"
        )

    from tokenpak.config.check import check_variables

    without_effect = check_variables(os.environ)
    if any(problem.error for problem in without_effect):
        _record(
            "env_wrong_value",
            "fail",
            "Variables           " + " ".join(map(str, without_effect)),
            detail="Correct or remove the variable. With a wrong value the proxy does not "
            "start, or it uses its usual value.",
        )
    elif without_effect:
        _record(
            "env_without_effect",
            "warn",
            "Variables           " + " ".join(map(str, without_effect)),
            detail="Nothing uses these variables. Remove them, or correct the name.",
        )

    # The checks of the values name a wrong number, which stops this import.
    with contextlib.suppress(ValueError):
        from tokenpak.proxy._retention_policy import _unread_settings_file
        from tokenpak.proxy.config import get_dlp_mode

        level = "pass"
        try:
            dlp_mode = get_dlp_mode()
        except ValueError as exc:
            level, dlp_mode = "fail", f"{exc} The proxy refuses each request."
        if os.environ.get("TOKENPAK_DLP_ENABLED", "1") == "0":
            level, dlp_mode = "warn", "off (TOKENPAK_DLP_ENABLED=0)"
        elif unread := _unread_settings_file():
            level = "warn"
            dlp_mode += (
                f" — the settings file cannot be read: {unread}. So this mode counts for a proxy that"
                " starts now. A running proxy keeps the mode that it read before, if there was one"
            )
        elif dlp_mode == "block-keys":
            dlp_mode += (
                " — refuses complete provider keys and private keys. Passwords, bearer tokens,"
                " personal data and a key for the sign-in of an MCP server only give a warning"
                " (TOKENPAK_DLP_MODE=block refuses them)"
            )
        _record("secret_scan", level, f"Secret scan         {dlp_mode}")

    if env_issues:
        issues_str = "; ".join(env_issues)
        _record(
            "env_conflicts",
            "warn",
            f"Env var conflicts   {len(env_issues)} issue(s) detected",
            detail="\n".join(env_issues),
        )
        if verbose and not output_json:
            for issue in env_issues:
                _print(f"         → {_shown(issue)}")
    else:
        _record(
            "env_conflicts",
            "pass",
            "Env var conflicts   none detected",
        )

    # === Legacy checks (kept for compatibility) =================================

    # Python version
    v = sys.version_info
    py_version = f"{v.major}.{v.minor}.{v.micro}"
    if v >= (3, 11):
        _record("python_version", "pass", f"Python version      {py_version} — OK")
    else:
        _record(
            "python_version",
            "fail",
            f"Python version      {py_version} — requires ≥3.11",
        )

    # Config file — resolved through the shared resolver so this check agrees
    # with what `tokenpak setup` actually wrote (YAML canonical, JSON accepted
    # for compatibility) and searches every read home. Looking only for
    # config.json here is what made doctor say "no config" right after a
    # successful setup.
    from tokenpak import _paths as _tp_paths
    from tokenpak.config.check import check_file, count
    from tokenpak.core.config_loader import read_file

    config_path = _tp_paths.config_read_path()
    if config_path is not None:
        parse_error: str | None = None
        try:
            problems = check_file(config_path)
        except Exception as exc:
            parse_error = f"{type(exc).__name__}: {exc}"
        if parse_error is None:
            wrong = any(problem.error for problem in problems)
            _record(
                "config_file",
                "fail" if wrong else "warn" if problems else "pass",
                f"Config file         {config_path} — {count(problems) or 'valid'}",
                detail="; ".join(map(str, problems)),
            )
            if not output_json:
                for problem in problems:
                    _print(f"      {_shown(str(problem))}")
        else:
            _record(
                "config_file",
                "fail",
                f"Config file         {config_path} — could not be parsed",
                detail=parse_error,
            )
            fixes.append(("reset config", config_path))
    else:
        expected = _tp_paths.config_write_path()
        _record(
            "config_file",
            "warn",
            f"Config file         {expected} — not found",
            detail="Run: tokenpak setup",
        )
        fixes.append(("create config", expected))

    # Disk usage
    try:
        if tokenpak_dir.exists():
            usage = _measure_disk_usage(tokenpak_dir)
            size_mb = usage.total_bytes / (1024 * 1024)
            if usage.truncated:
                _record(
                    "disk_usage",
                    "warn",
                    f"Disk usage          at least {size_mb:.1f} MB — bounded after "
                    f"{usage.entries} entries ({usage.reason}); run: tokenpak cleanup",
                    detail=(
                        f"bytes_partial={usage.total_bytes} files_partial={usage.files} "
                        f"entries={usage.entries} reason={usage.reason}"
                    ),
                )
            elif size_mb < 500:
                _record("disk_usage", "pass", f"Disk usage          {size_mb:.1f} MB — OK")
            else:
                _record(
                    "disk_usage",
                    "warn",
                    f"Disk usage          {size_mb:.1f} MB — consider cleanup (tokenpak cleanup)",
                )
        else:
            _record("disk_usage", "warn", f"Disk usage          {tokenpak_dir} not found")
    except Exception:
        _record("disk_usage", "warn", "Disk usage          could not measure")

    # Python deps
    required_deps = ["click", "yaml", "httpx"]
    optional_deps = ["aiohttp", "fastapi", "uvicorn"]
    missing_required: list[str] = []
    missing_optional: list[str] = []
    for pkg in required_deps:
        if importlib.util.find_spec(pkg) is None:
            missing_required.append(pkg)
    for pkg in optional_deps:
        if importlib.util.find_spec(pkg) is None:
            missing_optional.append(pkg)
    if missing_required:
        _record(
            "dependencies",
            "fail",
            f"Dependencies        missing required: {', '.join(missing_required)} "
            "(run: pip install tokenpak)",
        )
    elif missing_optional:
        _record(
            "dependencies",
            "warn",
            f"Dependencies        missing optional: {', '.join(missing_optional)} "
            "(install for full features)",
        )
    else:
        _record("dependencies", "pass", "Dependencies        all core packages present")

    # Log file
    log_path = tokenpak_dir / "debug.log"
    if log_path.exists():
        log_mb = log_path.stat().st_size / (1024 * 1024)
        _record("debug_log", "pass", f"Debug log           {log_path} — {log_mb:.2f} MB")
    else:
        _record("debug_log", "pass", "Debug log           (not present)")

    # API key env vars
    api_key_checks = [
        ("ANTHROPIC_API_KEY", "Anthropic"),
        ("OPENAI_API_KEY", "OpenAI"),
        ("GOOGLE_API_KEY", "Google"),
    ]
    found_keys = [p for env_var, p in api_key_checks if os.environ.get(env_var, "").strip()]
    if found_keys:
        _record(
            "api_keys",
            "pass",
            f"API keys            {', '.join(found_keys)} — env vars set",
        )
    else:
        _record(
            "api_keys",
            "pass",
            "API keys            none set — optional; authenticated clients may use OAuth/session auth",
            detail=_api_key_setup_detail(),
        )

    # Proxy degradation check
    try:
        deg = _proxy_get("/degradation")
        if deg is not None:
            if deg.get("is_degraded"):
                recent = deg.get("recent_events", [])
                detail = recent[0].get("detail", "") if recent else ""
                _record(
                    "proxy_degradation",
                    "warn",
                    f"Proxy degradation   running in degraded mode — "
                    f"{detail[:60] or 'see tokenpak status'}",
                )
            else:
                _record(
                    "proxy_degradation",
                    "pass",
                    "Proxy degradation   not degraded — no recent issues",
                )
    except Exception:
        pass

    # Failover config
    failover_cfg_path = config_path
    if failover_cfg_path is not None:
        try:
            failover = read_file(failover_cfg_path).get("failover")
            fo = cast(dict[str, Any], failover) if isinstance(failover, dict) else {}
            if fo.get("enabled"):
                _record(
                    "failover_config",
                    "warn",
                    "Failover config     saved but not active in this version — "
                    "a failed request goes to no other provider",
                    detail=f"failover.enabled in {failover_cfg_path}",
                )
            else:
                _record(
                    "failover_config",
                    "pass",
                    f"Failover config     {failover_cfg_path} — disabled (no failover)",
                )
        except Exception as _e:
            _record(
                "failover_config",
                "warn",
                f"Failover config     could not parse {failover_cfg_path}: {_e}",
            )
    else:
        _record("failover_config", "pass", "Failover config     not configured (optional)")

    # TokenPakGuard (proxy-side circuit breaker)
    # Ref: standards/29-spend-guard-agent-contract.md, docs/spend-guard.md
    # A running proxy can have other settings than the file and this environment. What it
    # says goes first, because it is the one that checks the requests.
    served, served_fixed, served_limits, limits_unreadable = (
        _guard_of_proxy(proxy_port) if health is not None else (None, {}, None, False)
    )
    try:
        from tokenpak.proxy.tokenpak_guard.request_accounting import _admission_config

        sg = None if served is False else _admission_config()
        if sg is None:
            _record(
                "spend_guard",
                "warn",
                "TokenPakGuard       disabled in the running proxy — "
                "runaway requests will not be blocked pre-send",
                detail="Enable it in the configuration and the environment of the proxy, "
                "then run tokenpak restart",
            )
        elif sg.enabled or served:
            if sg.enabled:
                here, sg = sg, replace(sg, **served_fixed)
                sg_audit = Path(os.path.expanduser(sg.audit_db_path))
                audit_present = (
                    "audit-db present" if sg_audit.exists() else "audit-db not yet created"
                )
                _record(
                    "spend_guard",
                    "pass",
                    (
                        f"TokenPakGuard       enabled — block=${sg.block_cost_usd:g}/"
                        f"{sg.block_tokens // 1000}K, hard=${sg.hard_block_cost_usd:g}/"
                        f"{sg.hard_block_tokens // 1000_000}M, "
                        f"session=${sg.session_block_cost_usd:g}/"
                        f"{sg.session_window_seconds // 60}min ({audit_present})"
                    ),
                    detail=(
                        f"warn={sg.warn_tokens}/${sg.warn_cost_usd}, "
                        f"block={sg.block_tokens}/${sg.block_cost_usd}, "
                        f"hard_block={sg.hard_block_tokens}/${sg.hard_block_cost_usd}, "
                        f"session_block_cost_usd=${sg.session_block_cost_usd} "
                        f"window={sg.session_window_seconds}s, "
                        f"pending_ttl={sg.pending_ttl_seconds}s, "
                        f"audit_db={sg.audit_db_path}"
                    ),
                )
            else:
                _record(
                    "spend_guard",
                    "pass",
                    "TokenPakGuard       enabled in the running proxy",
                    detail="It is disabled in the configuration or the environment of this "
                    "terminal. That counts after a restart from here.",
                )
            from tokenpak.proxy._guard_limit_rules import recent_model_limits
            from tokenpak.proxy.tokenpak_guard.policy import low_hard_stops

            for name, text in low_hard_stops(sg) if sg.enabled else ():
                _record("spend_guard_low_hard_stop", "warn", f"Guard hard stop     {name}: {text}")

            shown, source = served_limits, "running proxy"
            unknown = "the running proxy could not read its settings or its request ledger"
            if shown is None and not limits_unreadable:
                if sg.enabled:
                    shown = recent_model_limits(here, db_path, 7 * 24, most=5)
                    source, unknown = "configuration", f"could not read {db_path}"
                else:
                    unknown = "the running proxy is an older version that does not show them"
            if shown is None:
                _record(
                    "spend_guard_model_limits",
                    "warn",
                    "Guard limits        unknown — could not read the models used last",
                    detail=unknown,
                )
            for used in (shown or [])[:5]:
                _record(
                    "spend_guard_model_limits",
                    "pass",
                    _printable(f"Guard limits        {used['model']} — {used['text']}"),
                    detail=_printable(
                        f"rules={', '.join(map(str, used['rules']))} "
                        f"window={used['context_window']} "
                        f"source={source}"
                    ),
                )
        else:
            _record(
                "spend_guard",
                "warn",
                "TokenPakGuard       disabled — runaway requests will not be blocked pre-send",
                detail=f"Set spend_guard.enabled=true in {tokenpak_dir}/config.yaml or unset TOKENPAK_SPEND_GUARD_ENABLED=0",
            )
    except ImportError:
        _record(
            "spend_guard",
            "warn",
            "TokenPakGuard       module not available — upgrade to TokenPak v1.5.1+",
        )
    except Exception as _sg_e:
        _record(
            "spend_guard",
            "warn",
            f"TokenPakGuard       could not load config: {type(_sg_e).__name__}",
            detail=str(_sg_e),
        )

    # The offer of a new session in the answer to a held request. Only an absent setting
    # gets a line: it is no fault, so it is no warning. The configuration checks report a
    # file that cannot be read.
    try:
        from tokenpak.core.config_loader import config_read_path as _offer_path
        from tokenpak.core.config_loader import read_file as _offer_file
        from tokenpak.proxy.reroute import load_reroute_config

        with contextlib.suppress(FileNotFoundError):
            _offer_file(_offer_path())
        if load_reroute_config().handoff.effective == "not_set":
            _record(
                "handoff_mode",
                "pass",
                "Handoff offer       reroute.handoff_mode is not set — to offer a new session for "
                "held requests: tokenpak config set reroute.handoff_mode confirm",
            )
    except (ImportError, OSError, ValueError):
        pass

    # Required dirs
    required_dirs = [tokenpak_dir / "cache"]
    missing_dirs = [d for d in required_dirs if not d.exists()]
    if missing_dirs:
        missing_names = ", ".join(str(d.name) for d in missing_dirs)
        _record(
            "required_dirs",
            "warn",
            f"Required dirs       missing: {missing_names}",
            entailed_by_setup=True,
        )
        if fix:
            for d in missing_dirs:
                d.mkdir(parents=True, exist_ok=True)
                if not output_json:
                    _print(f"  ✓ Created {_shown(d)}")
    else:
        _record("required_dirs", "pass", "Required dirs       all present")

    # === Companion hook integrity (script paths) ================================
    # A hook command pointing at a missing script fails on every prompt.
    try:
        for _ch_status, _ch_msg, _ch_detail in companion_hook_integrity():
            _record("companion_hooks", _ch_status, _ch_msg, detail=_ch_detail)
    except Exception as _ch_e:  # pragma: no cover — must never crash doctor
        _record(
            "companion_hooks",
            "warn",
            f"Companion hooks     could not inspect hook configs: {type(_ch_e).__name__}",
            detail=str(_ch_e),
        )

    # === Permission tiers + launcher defaults ===================================
    # Persistent-tier rows can only read strict/standard/auto/custom. Launcher
    # defaults are separate per-client rows; malformed launcher state fails
    # closed to inherit and is reported as an error with reset guidance.
    try:
        from tokenpak.cli.commands.permissions import doctor_rows as _perm_rows

        _tier_rows, _tier_drift = _perm_rows()
        _drift_guidance = (
            "\n         → A client config was modified outside TokenPak. Run "
            "`tokenpak permissions set <tier>` to re-apply or "
            "`tokenpak permissions reset` to clear the managed keys."
        )
        _launcher_guidance = (
            "\n         → Launcher state is invalid and was ignored. Run "
            "`tokenpak permissions launcher inherit --client both` to restore "
            "safe inherit defaults."
        )
        for _row in _tier_rows:
            _tier_row_drift = (
                _row.startswith(("Claude Code persistent tier", "Codex persistent tier"))
                and "custom" in _row
            )
            _launcher_row_drift = "launcher default" in _row and "(" in _row
            _launcher_active = "launcher default" in _row and any(
                mode in _row for mode in ("approval-bypass", "sandbox-bypass", "full-bypass")
            )
            _guidance = ""
            if _tier_row_drift:
                _guidance = _drift_guidance
            elif _launcher_row_drift:
                _guidance = _launcher_guidance
            _record(
                "permission_tier",
                (
                    "fail"
                    if _tier_row_drift or _launcher_row_drift
                    else "warn"
                    if _launcher_active
                    else "pass"
                ),
                _row + _guidance,
            )
    except Exception as _pt_e:  # pragma: no cover — display must never crash doctor
        _record(
            "permission_tier",
            "warn",
            f"Permission tiers    could not read tier state: {type(_pt_e).__name__}",
            detail=str(_pt_e),
        )

    # === Harness adapter diagnostics (read-only, no running proxy required) =====
    harness_reports: list[dict[str, Any]] = []
    _bom_warned = False
    if fix:
        try:
            from tokenpak.harnesses.codex import (
                hooks_file_has_utf8_bom as _hooks_has_bom,
            )
            from tokenpak.harnesses.codex import (
                repair_stale_codex_hooks as _repair_codex_hooks,
            )

            _repaired_n, _hooks_p, _repair_err = _repair_codex_hooks()
            if _repair_err:
                _record(
                    "codex_hooks_repair",
                    "warn",
                    f"Codex hooks         could not repair {_hooks_p}",
                    detail=_repair_err,
                )
            elif _repaired_n > 0:
                if _hooks_has_bom(_hooks_p):
                    _bom_warned = True
                    _record(
                        "codex_hooks_repair",
                        "warn",
                        f"Codex hooks         repaired {_repaired_n} broken TokenPak hook(s) in "
                        f"{_hooks_p}, but file retains a UTF-8 BOM that Codex rejects",
                        detail=(
                            f"Preserved surrounding bytes including UTF-8 BOM in {_hooks_p}. "
                            "Re-save the file as UTF-8 without BOM so Codex loads hooks.json, "
                            "then approve once in Codex /hooks."
                        ),
                    )
                else:
                    _record(
                        "codex_hooks_repair",
                        "pass",
                        f"Codex hooks         repaired {_repaired_n} broken TokenPak hook(s) in "
                        f"{_hooks_p} (approve once in Codex /hooks)",
                    )
        except Exception as _hr_exc:  # pragma: no cover — repair must never crash doctor
            _record(
                "codex_hooks_repair",
                "warn",
                f"Codex hooks         hook repair failed ({type(_hr_exc).__name__})",
                detail=str(_hr_exc),
            )
    if not _bom_warned:
        try:
            from tokenpak.harnesses.codex import (
                _codex_home as _resolve_codex_home,
            )
            from tokenpak.harnesses.codex import (
                hooks_file_has_utf8_bom as _hooks_has_bom,
            )

            _hooks_p_check = _resolve_codex_home() / "hooks.json"
            if _hooks_has_bom(_hooks_p_check):
                _record(
                    "codex_hooks_bom",
                    "warn",
                    f"Codex hooks         {_hooks_p_check} starts with a UTF-8 BOM that Codex rejects",
                    detail=(
                        f"Codex CLI discards {_hooks_p_check} when a UTF-8 BOM is present. "
                        "Re-save the file as UTF-8 without BOM so Codex loads hooks.json."
                    ),
                )
        except Exception:  # pragma: no cover — diagnostic must never crash doctor
            pass
    _preserved_harness_entries: tuple[tuple[str, str], ...] = ()
    _preserved_by_adapter: dict[str, list[str]] = {}
    try:
        from tokenpak.core.harness import list_preserved_harness_entries as _list_preserved_entries

        _preserved_harness_entries = _list_preserved_entries()
        for _p_adp, _p_tgt in _preserved_harness_entries:
            _preserved_by_adapter.setdefault(_p_adp, []).append(_p_tgt)
        if _preserved_harness_entries:
            _p_list = ", ".join(f"{a}:{t}" for a, t in _preserved_harness_entries)
            _record(
                "harness_preserved_rollback",
                "warn",
                f"Harness rollback    incomplete: {len(_preserved_harness_entries)} preserved client file(s) need review",
                detail=(
                    f"Preserved files ({_p_list}) may still contain active TokenPak settings or "
                    "guidance. Back up each file, review and remove only confirmed TokenPak "
                    "entries, and verify routing and hooks before stopping the proxy."
                ),
            )
    except Exception as _hp_exc:
        _record(
            "harness_preserved_state",
            "fail",
            f"Harness rollback    preserved recovery state unreadable or unsafe ({type(_hp_exc).__name__})",
            detail=str(_hp_exc),
        )
    try:
        from tokenpak.harnesses import get_default_registry as _get_harness_registry

        _h_reg = _get_harness_registry()
        _h_entries = _h_reg.list_entries(discover=True)
        for _shadow_name, _shadow_dist in _h_reg.shadowed_builtins:
            _record(
                f"harness_shadow_{_shadow_name}",
                "warn",
                f"Harness {_shadow_name:12s} external package '{_shadow_dist}' attempted to shadow built-in name",
                detail=f"Ignored external harness {_shadow_name!r} from {_shadow_dist!r}.",
            )
        for _h_entry in _h_entries:
            if not _h_entry.trusted:
                _record(
                    f"harness_trust_{_h_entry.name}",
                    "warn",
                    f"Harness {_h_entry.name:12s} external adapter ({_h_entry.distribution}) awaiting trust approval",
                    detail=f"Entry point {_h_entry.entry_point_value} not loaded until approved.",
                )
                harness_reports.append(
                    {
                        "adapter_name": _h_entry.name,
                        "source": _h_entry.source.value,
                        "distribution": _h_entry.distribution,
                        "trusted": False,
                    }
                )
                continue
            try:
                _adapter = (
                    _h_entry.adapter if _h_entry.adapter is not None else _h_reg.load(_h_entry.name)
                )
                _rep = _adapter.inspect()
                _d_checks = _adapter.doctor()
            except Exception as _h_exc:
                _record(
                    f"harness_{_h_entry.name}",
                    "warn",
                    f"Harness {_h_entry.name:12s} inspection failed ({type(_h_exc).__name__})",
                    detail=str(_h_exc),
                )
                continue

            _adapter_preserved = _preserved_by_adapter.get(_rep.adapter_name, [])
            _rep_status = (
                "warn" if (_rep.legacy_leftovers or _rep.warnings or _adapter_preserved) else "pass"
            )
            _avail = ", ".join(_rep.companion_parts_available) or "none"
            _missing = ", ".join(_rep.companion_parts_missing) or "none"
            _detail_parts = [
                f"mode={_rep.requested_mode.value}",
                f"routing={_rep.actual_routing}",
                f"companion_available={_avail}",
                f"companion_missing={_missing}",
                f"hook_trust={_rep.hook_trust_state.value}",
            ]
            if _rep.permission_changes:
                _detail_parts.append("permissions=" + ", ".join(_rep.permission_changes))
            if _rep.legacy_leftovers:
                _detail_parts.append("legacy_leftovers=" + ", ".join(_rep.legacy_leftovers))
            if _adapter_preserved:
                _detail_parts.append("preserved_rollback=" + ", ".join(_adapter_preserved))
            _record(
                f"harness_{_rep.adapter_name}",
                _rep_status,
                f"Harness {_rep.adapter_name:12s} mode={_rep.requested_mode.value} "
                f"routing={_rep.actual_routing} trust={_rep.hook_trust_state.value}",
                detail="; ".join(_detail_parts),
            )
            _check_dicts: list[dict[str, str]] = []
            for _dc in _d_checks:
                _mapped = {"ok": "pass", "warn": "warn", "error": "fail", "skip": "pass"}.get(
                    _dc.status, "warn"
                )
                _dc_detail = _dc.detail
                if _dc.remediation:
                    _dc_detail = f"{_dc_detail} (fix: {_dc.remediation})"
                _record(
                    f"harness_{_rep.adapter_name}_{_dc.name}",
                    _mapped,
                    f"Harness {_rep.adapter_name:12s} {_dc.name}: {_dc.detail}",
                    detail=_dc_detail,
                )
                _check_dicts.append(
                    {
                        "name": _dc.name,
                        "status": _dc.status,
                        "detail": _dc.detail,
                        "remediation": _dc.remediation,
                    }
                )
            harness_reports.append(
                {
                    "adapter_name": _rep.adapter_name,
                    "label": _rep.label,
                    "source": _h_entry.source.value,
                    "trusted": True,
                    "detected": _rep.detected,
                    "requested_mode": _rep.requested_mode.value,
                    "actual_routing": _rep.actual_routing,
                    "companion_parts_available": list(_rep.companion_parts_available),
                    "companion_parts_missing": list(_rep.companion_parts_missing),
                    "hook_trust_state": _rep.hook_trust_state.value,
                    "permission_changes": list(_rep.permission_changes),
                    "legacy_leftovers": list(_rep.legacy_leftovers),
                    "warnings": list(_rep.warnings),
                    "preserved_targets": list(_adapter_preserved),
                    "checks": _check_dicts,
                }
            )
    except Exception as _h_outer:  # pragma: no cover — diagnostics must never crash doctor
        _record(
            "harnesses",
            "warn",
            f"Harnesses           discovery error: {type(_h_outer).__name__}",
            detail=str(_h_outer),
        )

    # === Claude Code integration checks (--claude-code) =========================
    if claude_code:
        if not output_json:
            _print()
            _print("── Claude Code checks ─────────────────")

        # ENABLE_TOOL_SEARCH check
        # Required for MCP tool-use when ANTHROPIC_BASE_URL points at a non-first-party gateway.
        # Ref: code.claude.com/docs/en/env-vars — ENABLE_TOOL_SEARCH entry
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
        tool_search_val = os.environ.get("ENABLE_TOOL_SEARCH", "").strip().lower()
        is_tool_search_on = tool_search_val == "true"

        if not base_url:
            _record(
                "enable_tool_search",
                "warn",
                "ENABLE_TOOL_SEARCH   ANTHROPIC_BASE_URL not set — check skipped "
                "(set it to your proxy URL to use the tokenpak gateway)",
                detail="ANTHROPIC_BASE_URL is unset; user may not yet be routing through a gateway",
            )
        elif "anthropic.com" in base_url:
            _record(
                "enable_tool_search",
                "pass",
                f"ENABLE_TOOL_SEARCH   first-party gateway ({base_url}) — no override required",
                detail=f"ANTHROPIC_BASE_URL={base_url}; Anthropic gateway does not require ENABLE_TOOL_SEARCH",
            )
        elif not is_tool_search_on:
            _record(
                "enable_tool_search",
                "fail",
                f"ENABLE_TOOL_SEARCH   NOT SET — MCP tool-use will silently fail on {base_url}\n"
                "                     Fix: export ENABLE_TOOL_SEARCH=true",
                detail=(
                    f"ANTHROPIC_BASE_URL={base_url} (non-Anthropic gateway) "
                    "but ENABLE_TOOL_SEARCH is not 'true'. "
                    "MCP tool-use requests will be rejected silently."
                ),
            )
        else:
            _record(
                "enable_tool_search",
                "pass",
                f"ENABLE_TOOL_SEARCH   true — MCP tool-use enabled on {base_url}",
                detail=f"ANTHROPIC_BASE_URL={base_url} ENABLE_TOOL_SEARCH=true",
            )

        # Active consumption mode detection
        # The mode matrix is the source of truth for mode→behavior mappings.

        # TTY / interactive mode
        is_tty = sys.stdin.isatty()
        _record(
            "cc_mode_tty",
            "pass",
            f"Invocation mode     {'interactive (TTY)' if is_tty else 'non-interactive (-p / piped)'}",
            detail=f"sys.stdin.isatty()={is_tty}",
        )

        # --bare heuristic: CLAUDE_PLUGIN_DATA is set by the plugin loader; absence means bare.
        plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA", "").strip()
        if not plugin_data:
            _record(
                "cc_mode_bare",
                "fail",
                "Plugin load         CLAUDE_PLUGIN_DATA not set — likely running with --bare "
                "or plugin not discovered\n"
                "                    Fix: ensure --plugin-dir points at the built plugin directory",
                detail=(
                    "CLAUDE_PLUGIN_DATA is unset. Claude Code sets this when a plugin loads. "
                    "If you launched with --bare, the tokenpak plugin is not active. "
                    "See: tokenpak claude-code build-plugin"
                ),
            )
        else:
            _record(
                "cc_mode_bare",
                "pass",
                f"Plugin load         CLAUDE_PLUGIN_DATA={plugin_data} — plugin active",
                detail=f"CLAUDE_PLUGIN_DATA={plugin_data}",
            )

        # $TERM_PROGRAM: IDE detection
        # Mode matrix — Cursor/Windsurf do not load Claude Code plugins.
        term_program = os.environ.get("TERM_PROGRAM", "").strip()
        if term_program.lower() in ("cursor", "windsurf"):
            _record(
                "cc_mode_ide",
                "fail",
                f"IDE detection       {term_program} detected — Claude Code plugins do NOT load in "
                f"{term_program}\n"
                "                    Workaround: use the tokenpak proxy directly "
                "(ANTHROPIC_BASE_URL=http://localhost:8766) or the SDK helpers",
                detail=(
                    f"TERM_PROGRAM={term_program}. Cursor and Windsurf use Claude Code's API "
                    "but do not load plugins from --plugin-dir. "
                    "Use the proxy endpoint or SDK helpers instead. "
                    "See the mode matrix."
                ),
            )
        elif term_program.lower() == "vscode":
            _record(
                "cc_mode_ide",
                "pass",
                "IDE detection       vscode — Claude Code VSCode extension loads plugins",
                detail="TERM_PROGRAM=vscode; plugin discovery is active in this IDE.",
            )
        elif term_program:
            _record(
                "cc_mode_ide",
                "pass",
                f"IDE detection       TERM_PROGRAM={term_program} — plugin load not verified "
                "(check the mode matrix)",
                detail=f"TERM_PROGRAM={term_program}; consult the mode matrix for this terminal.",
            )
        else:
            _record(
                "cc_mode_ide",
                "pass",
                "IDE detection       TERM_PROGRAM not set — running in terminal/script context",
                detail="No TERM_PROGRAM; direct terminal invocation or script.",
            )

        # $TMUX: TMUX session detection
        tmux_val = os.environ.get("TMUX", "").strip()
        if tmux_val:
            _record(
                "cc_mode_tmux",
                "pass",
                f"TMUX session        detected — ensure vault index uses shared file locks "
                f"(concurrent pane access may contend on {tokenpak_dir}/index.json)",
                detail=(
                    f"TMUX={tmux_val}. Multiple Claude Code panes in the same TMUX session may "
                    "concurrently read/write the vault index. "
                    "The tokenpak plugin uses advisory file locks to coordinate access."
                ),
            )
        else:
            _record(
                "cc_mode_tmux",
                "pass",
                "TMUX session        not detected",
                detail="TMUX env var not set; no concurrent-access advisory needed.",
            )

        # === Claude Code operational health checks ==============================
        if not output_json:
            _print()
            _print("── Claude Code operational checks ─────")
        from .doctor_claude_code import NUM_CHECKS as _CC_NUM_CHECKS
        from .doctor_claude_code import run_claude_code_checks

        cc_fail_count, cc_results = run_claude_code_checks(output_json=output_json, verbose=verbose)
        for result in cc_results:
            if result["status"] == "pass":
                if not output_json:
                    _print(Colors.ok(_shown(result["message"])))
            else:
                if not output_json:
                    _print(Colors.fail(_shown(result["message"])))
                    if result.get("remediation"):
                        _print(f"         → {_shown(result['remediation'])}")
                counts["fail"] += 1
            if verbose and result.get("detail") and not output_json:
                for line in _shown(result["detail"]).splitlines():
                    _print(f"         {line}")
            if output_json:
                checks.append(
                    {
                        "check": result["check"],
                        "status": result["status"],
                        "message": result["message"],
                        "detail": result.get("detail", ""),
                    }
                )
        if not output_json:
            _print()
            _print(f"{cc_fail_count} of {_CC_NUM_CHECKS} checks failed.")

    # === JSON output ============================================================
    if output_json:
        exit_code = 2 if counts["fail"] > 0 else (1 if counts["warn"] > 0 else 0)
        output = {
            "summary": counts,
            "custom_providers": custom_provider_summary,
            "harnesses": harness_reports,
            "preserved_harness_targets": [
                {"adapter": a, "target": t} for a, t in _preserved_harness_entries
            ],
            "checks": checks,
            "exit_code": exit_code,
        }
        _print(json.dumps(_shown_tree(output), indent=2))
        return exit_code

    # === Summary (human) ========================================================
    _print("\n──────────────────────────────")
    err_s = "s" if counts["fail"] != 1 else ""
    warn_s = "s" if counts["warn"] != 1 else ""
    _print(f"{counts['fail']} error{err_s}, {counts['warn']} warning{warn_s}.")

    # Before setup, most of what is "wrong" is just not-yet-done. Say that
    # once, with the single action that resolves it, instead of leaving the
    # user to work out which of ten warnings they caused.
    if pre_setup:
        expected_n = counts["expected"]
        if expected_n:
            plural = "s" if expected_n != 1 else ""
            _print(
                f"\nTokenPak is not set up yet — {expected_n} check{plural} above "
                f"(marked ·) are waiting on that, not faults."
            )
        else:
            _print("\nTokenPak is not set up yet.")
        _print("Run: tokenpak setup")

    # === Auto-fix ===============================================================
    if fix and fixes:
        _print("\nAuto-fix requested. Fixing issues...")
        from tokenpak.core.config_loader import (
            config_read_path,
            replace_file,
            write_default_config,
        )

        for fix_type, _ in fixes:
            try:
                if fix_type == "reset config":
                    damaged = config_read_path()
                    text, kept = _default_file_after(damaged)
                    created, copy = replace_file(text)
                    if copy is None and damaged != created and damaged.exists():
                        _print(f"  ✓ Left the invalid config as it is: {_shown(damaged)}")
                        _print("    Your settings and limits in it are not in effect now.")
                    if copy is not None:
                        _print(f"  ✓ Backed up invalid config → {_shown(copy)}")
                        _print("    Your settings and limits are only in that copy now.")
                    if kept:
                        _print(f"    Kept from it: {', '.join(kept)}.")
                else:
                    created, _new = write_default_config()
            except (OSError, ValueError) as exc:
                _print(f"  ✗ Not repaired: {_shown(str(exc))}")
            else:
                _print(f"  ✓ Created {_shown(created)}")

    # Exit code: 2=errors, 1=warnings, 0=all pass
    if counts["fail"] > 0:
        return 2
    if counts["warn"] > 0:
        return 1
    return 0


def run_stream_check(output_json: bool = False) -> int:
    """Exercise the companion truncated-stream guard. Returns exit code.

    Drives the defensive stream reader over a fake provider that closes the
    connection mid-chunk (no terminal ``message_stop``). Exits 0 when the
    guard flags the truncation with the stable ``TPK_STREAM_TRUNCATED`` code
    and writes the structured ``provider.error`` telemetry event.
    """
    from tokenpak.cli.commands.home_migrate import _shown_tree
    from tokenpak.companion import stream as _stream

    result = _stream.self_check()
    passed = bool(result.get("passed"))

    if output_json:
        _print(json.dumps(_shown_tree(result), indent=2))
        return 0 if passed else 2

    _print("\nTOKENPAK  |  Doctor — stream guard")
    _print("──────────────────────────────\n")
    if passed:
        _print(
            Colors.ok(
                f"Stream guard        truncation flagged ({result.get('code')}); "
                f"provider.error event written"
            )
        )
        _print("\n──────────────────────────────")
        _print("0 errors, 0 warnings.")
        return 0
    _print(
        Colors.fail(
            "Stream guard        FAILED to flag truncated stream — "
            f"flagged={result.get('flagged')} code={result.get('code')} "
            f"event_written={result.get('event_written')}"
        )
    )
    _print("\n──────────────────────────────")
    _print("1 error, 0 warnings.")
    return 2


try:
    import click

    @click.command("doctor")
    @click.option("--fix", is_flag=True, help="Auto-fix issues where possible")
    @click.option(
        "--fleet",
        is_flag=True,
        help="Check all agents listed in fleet.yaml under the resolved TokenPak home",
    )
    @click.option(
        "--deploy", is_flag=True, help="Push latest doctor to all agents (use with --fleet)"
    )
    @click.option("--verbose", "-v", is_flag=True, help="Show extra detail for each check")
    @click.option("--json", "output_json", is_flag=True, help="Output results as JSON")
    @click.option(
        "--claude-code",
        "claude_code",
        is_flag=True,
        help="Run Claude Code integration checks (ENABLE_TOOL_SEARCH, mode, IDE detection)",
    )
    @click.option(
        "--stream",
        "stream",
        is_flag=True,
        help="Exercise the truncated-stream guard via a fake provider that closes mid-chunk",
    )
    @click.option(
        "--lifecycle",
        "lifecycle",
        is_flag=True,
        help="Show only the compact lifecycle summary (installed/setup/routed/proxy/update)",
    )
    def doctor_cmd(
        fix: bool,
        fleet: bool,
        deploy: bool,
        verbose: bool,
        output_json: bool,
        claude_code: bool,
        stream: bool,
        lifecycle: bool,
    ) -> None:
        """Run diagnostics on your TokenPak installation.

        Checks proxy health, DB state, token savings, error rate, vault index
        freshness, and env var conflicts. Each check reports ✅/⚠️/❌ with
        an actionable fix suggestion.

        Exit codes: 0=all pass, 1=warnings only, 2=one or more errors.

        Fleet mode: run doctor on all registered agents in fleet.yaml under the resolved TokenPak home (see ``tokenpak home path``).

        Examples:

        \b
          tokenpak doctor                   # run all checks locally
          tokenpak doctor --verbose         # show extra detail per check
          tokenpak doctor --fix             # run checks and auto-fix where possible
          tokenpak doctor --json            # machine-readable JSON output
          tokenpak doctor --claude-code     # Claude Code integration checks
          tokenpak doctor --fleet           # check all agents in fleet
          tokenpak doctor --fleet --fix     # check + fix all agents
          tokenpak doctor --fleet --deploy  # push latest doctor to all agents first
        """
        if stream:
            rc = run_stream_check(output_json=output_json)
        elif fleet:
            rc = run_fleet_doctor(fix=fix, deploy=deploy)
        else:
            rc = run_doctor(
                fix=fix,
                output_json=output_json,
                verbose=verbose,
                claude_code=claude_code,
                lifecycle=lifecycle,
            )
        sys.exit(rc)

except ImportError:

    def doctor_cmd(*args, **kwargs):  # type: ignore[misc, no-untyped-def]  # fallback stub redefines the click command with an untyped signature when click is not installed
        _print("click not installed; doctor command unavailable")


# ===========================================================================
# Fleet Doctor — tokenpak doctor --fleet
# ===========================================================================

import concurrent.futures
import subprocess

import yaml


def _fleet_config_file() -> Path:
    from tokenpak import _paths

    found = _paths.resolve_existing("fleet.yaml")
    return found if found is not None else _paths.write_home() / "fleet.yaml"


DEFAULT_FLEET_CONFIG = {
    "agents": [
        {"name": "agent-2", "host": "agent-2", "user": "agent-2"},
        {"name": "agent-3", "host": "agent-3", "user": "agent-3"},
        {"name": "agent-1", "host": "agent-1", "user": "agent-1"},
    ]
}


class FleetAgent(TypedDict):
    name: str
    host: str
    user: str


class FleetConfig(TypedDict):
    agents: list[FleetAgent]


class RemoteDoctorResult(TypedDict):
    name: str
    host: str
    success: bool
    output: str
    errors: int
    warnings: int


class DeployDoctorResult(TypedDict):
    name: str
    host: str
    success: bool
    output: str


def load_fleet_config() -> FleetConfig:
    """Load fleet.yaml; create with defaults if missing."""
    if _fleet_config_file().exists():
        try:
            with open(_fleet_config_file()) as f:
                data = yaml.safe_load(f)
            if isinstance(data, dict) and isinstance(data.get("agents"), list):
                return cast(FleetConfig, data)
        except Exception:
            pass
    # Create default
    _fleet_config_file().parent.mkdir(parents=True, exist_ok=True)
    with open(_fleet_config_file(), "w") as f:
        yaml.safe_dump(DEFAULT_FLEET_CONFIG, f, default_flow_style=False)
    return cast(FleetConfig, DEFAULT_FLEET_CONFIG)


def _run_remote_doctor(
    agent: FleetAgent, fix: bool = False, timeout: int = 30
) -> RemoteDoctorResult:
    """SSH into an agent and run tokenpak doctor. Returns result dict."""
    name = agent.get("name", "?")
    host = agent.get("host", "")
    remote_cmd = "tokenpak doctor"
    if fix:
        remote_cmd += " --fix"

    try:
        target = ssh_target(host, agent.get("user"))
        result = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "--", target, remote_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = result.stdout + result.stderr
        errors = 0
        warnings = 0
        for line in output.splitlines():
            if "error" in line and "warning" in line:
                parts = line.strip().split()
                try:
                    errors = int(parts[0])
                    warnings = int(parts[2])
                except (ValueError, IndexError):
                    pass
        # Map exit codes: 0=pass, 1=warn, 2=errors
        if result.returncode == 2:
            errors = max(errors, 1)
        return {
            "name": name,
            "host": host,
            "success": result.returncode == 0,
            "output": output,
            "errors": errors,
            "warnings": warnings,
        }
    except subprocess.TimeoutExpired:
        return {
            "name": name,
            "host": host,
            "success": False,
            "output": f"[timeout after {timeout}s]",
            "errors": 1,
            "warnings": 0,
        }
    except Exception as exc:
        return {
            "name": name,
            "host": host,
            "success": False,
            "output": str(exc),
            "errors": 1,
            "warnings": 0,
        }


def _deploy_doctor(agent: FleetAgent, timeout: int = 30) -> DeployDoctorResult:
    """SCP the latest doctor.py to an agent's tokenpak installation."""
    name = agent.get("name", "?")
    host = agent.get("host", "")
    local_doctor = Path(__file__)
    remote_path = "~/.local/lib/python3/dist-packages/tokenpak/agent/cli/commands/doctor.py"

    try:
        cmd = [
            "scp",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            "--",
            str(local_doctor),
            f"{ssh_target(host, agent.get('user'))}:{remote_path}",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {
            "name": name,
            "host": host,
            "success": result.returncode == 0,
            "output": result.stdout + result.stderr,
        }
    except subprocess.TimeoutExpired:
        return {
            "name": name,
            "host": host,
            "success": False,
            "output": f"[scp timeout after {timeout}s]",
        }
    except Exception as exc:
        return {"name": name, "host": host, "success": False, "output": str(exc)}


def run_fleet_doctor(fix: bool = False, deploy: bool = False) -> int:
    """Run fleet-wide doctor checks. Returns 0 if all pass, 1 if any warn, 2 if any fail."""
    fleet_cfg = load_fleet_config()
    agents = fleet_cfg.get("agents", [])

    if not agents:
        _print(Colors.warn("Fleet config has no agents defined"))
        return 2

    _print("\nTOKENPAK  |  Fleet Doctor")
    _print(f"Checking {len(agents)} agent(s) in parallel...\n")

    if deploy:
        _print("Deploying latest doctor to all agents...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
            deploy_futures = {ex.submit(_deploy_doctor, a): a for a in agents}
            for deploy_future in concurrent.futures.as_completed(deploy_futures):
                r = deploy_future.result()
                status = (
                    Colors.ok(f"  Deployed to {r['name']} ({r['host']})")
                    if r["success"]
                    else Colors.fail(
                        f"  Deploy failed on {r['name']} ({r['host']}): {r['output'][:60]}"
                    )
                )
                _print(status)
        _print()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
        futures = {ex.submit(_run_remote_doctor, a, fix): a for a in agents}
        results: list[RemoteDoctorResult] = []
        for doctor_future in concurrent.futures.as_completed(futures):
            results.append(doctor_future.result())

    results.sort(key=lambda r: r["name"])

    total_errors = 0
    total_warnings = 0
    all_ok = True

    _print("──────────────────────────────────────────────────────")
    for r in results:
        icon = "✅" if r["errors"] == 0 else "❌"
        warn_note = f", {r['warnings']}w" if r["warnings"] else ""
        _print(f"  {icon}  {r['name']:10s}  ({r['host']})  — {r['errors']} errors{warn_note}")
        total_errors += r["errors"]
        total_warnings += r["warnings"]
        if r["errors"] > 0:
            all_ok = False
            for line in r["output"].splitlines():
                _print(f"     {line}")

    _print("──────────────────────────────────────────────────────")
    _print(
        f"Fleet: {total_errors} total error(s), {total_warnings} total warning(s) "
        f"across {len(agents)} agents"
    )
    if total_errors > 0:
        return 2
    if total_warnings > 0:
        return 1
    return 0
