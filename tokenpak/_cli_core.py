# SPDX-License-Identifier: Apache-2.0
"""TokenPak CLI — canonical implementation.

This is the single source of truth for all CLI commands.  The ``cli/``
package re-exports everything from this module for backward compatibility.
Entry points (pyproject.toml) resolve through ``cli/__init__.py`` -> here.
"""

from __future__ import annotations

import argparse
import atexit
import difflib
import hashlib
import json
import os
import socket
import sys
import time
from collections.abc import Iterator, Mapping, Sized
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Literal,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
    TypedDict,
    TypeVar,
    cast,
)

from tokenpak import _interactive, _paths
from tokenpak._formatting import OutputFormatter, OutputMode, resolve_mode
from tokenpak._formatting import symbols as FS
from tokenpak._interactive import _interactive_menu_allowed, _no_tui
from tokenpak._proxy_url import proxy_base_url as _proxy_base_url
from tokenpak._update_cache import (
    LATEST_REQUIRES,
    _cached_version_fits,
    _read_update_cache,
    _read_update_cache_state,
    _update_cache_lock,
    _update_nudge_opted_out,
)
from tokenpak.core._ledger_sum import sum_sql
from tokenpak.core.contracts._plugin_protocol import (
    API_VERSION,
    PRO_COMMANDS,
    PluginCommand,
    plugin_commands,
    supports,
)

CommandArgs = argparse.Namespace
CommandHandler = Callable[[CommandArgs], object]
JsonObject = dict[str, object]

if TYPE_CHECKING:
    Subparsers = argparse._SubParsersAction[argparse.ArgumentParser]
    from tokenpak.cli.goals import GoalManager
    from tokenpak.compression.recipes import CompressionRecipeEngine
    from tokenpak.core.runtime._installation import PackageCommand
    from tokenpak.orchestration.triggers.store import TriggerStore
    from tokenpak.routing.rules import RouteRule, RouteStore
    from tokenpak.telemetry.budget import BudgetTracker
    from tokenpak.telemetry.replay import ReplayStore
else:
    Subparsers = argparse._SubParsersAction


class PreviewBlock(TypedDict):
    type: str
    tokens: int


class PreviewResult(TypedDict):
    input_tokens: int
    output_tokens: int
    saved_tokens: int
    compression_ratio: float
    retained_blocks: list[PreviewBlock]
    removed_blocks: list[PreviewBlock]
    flags: list[str]
    mode: str
    duration_ms: float


class _AttributedSavings(TypedDict, total=False):
    savings_amount: float
    # Successful requests, and those among them with an estimated price.
    observations: int
    priced_observations: int


class MonitorSavingsData(_AttributedSavings):
    actual_cost: float
    cache_read: int
    cache_hit_rate: float
    compressed_tokens: int
    raw_input_tokens: int
    total_input: int
    total_output: int


class ProxyCounters(TypedDict, total=False):
    start_time: float
    requests: int
    errors: int
    input_tokens: int
    sent_input_tokens: int
    saved_tokens: int
    protected_tokens: int
    cache_read_tokens: int
    cache_hits: int
    cache_misses: int
    compressed_tokens: int
    cost: float
    cost_saved: float


class CircuitStatus(TypedDict, total=False):
    state: str


class CircuitBreakersPayload(TypedDict, total=False):
    enabled: bool
    any_open: bool
    providers: dict[str, CircuitStatus]


class HealthPayload(TypedDict, total=False):
    admission: JsonObject
    agent_concurrency: JsonObject
    circuit_breakers: CircuitBreakersPayload
    compression_ratio_avg: float | None
    connection_pool: JsonObject
    in_flight_requests: int
    is_degraded: bool
    is_shutting_down: bool
    memory_guard: JsonObject
    requests_errors: int
    requests_total: int
    status: str
    timestamp: str
    uptime_seconds: float
    version: str


class StatsPayload(TypedDict, total=False):
    session: ProxyCounters
    today: ProxyCounters
    compilation_mode: str


class CachePayload(TypedDict, total=False):
    cache_hits: int
    cache_misses: int
    cache_read_tokens: int
    miss_reasons: dict[str, int]


class ProxyVersionPayload(TypedDict, total=False):
    error: str
    version: str
    uptime: int
    pythonVersion: str
    configHash: str


def _json_object(value: object) -> JsonObject:
    """Validate a dynamic JSON value as an object with string keys."""
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return cast(JsonObject, value)
    return {}


def _as_float(value: object, default: float = 0.0) -> float:
    """Convert a dynamic scalar to float without accepting containers."""
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            return float(value)
        except ValueError:
            pass
    return default


def _as_int(value: object, default: int = 0) -> int:
    """Convert a dynamic scalar to int without accepting containers."""
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            return int(value)
        except ValueError:
            pass
    return default


# The earlier name of ``protocol``. It works, but no list of the commands shows it.
_EARLIER_NAMES = {"tip"}


class _ShownCommands(dict[str, argparse.ArgumentParser]):
    """The commands by name. argparse prints them by iteration, which leaves some out."""

    def __iter__(self) -> Iterator[str]:
        return (name for name in self.keys() if name not in _EARLIER_NAMES)


def _hide_earlier_names(parser: argparse.ArgumentParser) -> None:
    """Leave the earlier names out of the lists that argparse prints after a wrong option.

    ``build_parser`` does not do it: the release checks read only a plain parser.
    """
    for action in getattr(parser, "_actions", ()):
        if isinstance(action, argparse._SubParsersAction):
            action.choices = action._name_parser_map = _ShownCommands(action.choices)


def _current_words(words: list[str]) -> list[str]:
    """``status --tip-cache``, also shortened, with the name of today, ``--tpk-cache``.

    The parser does not have the earlier option: argparse shows also a hidden one in the
    error after ``status --t``.
    """
    at = 0
    while at < len(words) and words[at].startswith("-"):
        at += 2 if words[at] in ("--db", "--d") else 1  # Only `--db` has a value.
    if words[at : at + 1] != ["status"]:
        return words
    return words[:at] + [
        "--tpk-cache" if len(word) > 3 and "--tip-cache".startswith(word) else word
        for word in words[at:]
    ]


def _emit_bare_json(parser: argparse.ArgumentParser | None = None) -> None:
    """Emit deterministic, schema-versioned bare-invocation JSON (spec F3).

    Cheap and stable: cached/unknown status only (no slow probe), a sorted
    command catalog, and stable field names. Never blocks; never fabricates a
    savings figure (unknown -> null).
    """
    import json as _json

    try:
        from tokenpak.cli.commands import menu_status

        status = menu_status.json_snapshot()
    except Exception:
        status = {
            "schema_version": 1,
            "proxy": "unknown",
            "cost_today": None,
            "saved_today": None,
        }
    _ver: str | None
    try:
        from tokenpak import __version__ as package_version

        _ver = package_version
    except Exception:
        _ver = None
    try:
        commands = sorted(_core_command_names(parser) - _EARLIER_NAMES)
    except Exception:
        commands = []
    payload = {
        "schema_version": 1,
        "tokenpak_version": _ver,
        "status": status,
        "commands": commands,
    }
    print(_json.dumps(payload, indent=2, sort_keys=True))


# ── Monitor DB Access ────────────────────────────────────────────────────────


def _get_monitor_db_path() -> Optional[Path]:
    """Return the canonical proxy monitor.db path.

    D5 (feed normalization): delegate to ``tokenpak._paths.monitor_db()`` so
    this legacy-core reader, the CLI ``status`` reader, ``doctor``, and the
    proxy writer all resolve the SAME DB through one candidate chain
    (``$TOKENPAK_DB`` -> ``~/.tpk`` -> ``~/.tokenpak`` -> ``~/tokenpak``).
    The previous hand-rolled list omitted ``~/.tpk`` (the canonical TPK home),
    which is the latent split-brain this removes. Returns None when no valid
    monitor DB exists.
    """
    try:
        from tokenpak import _paths

        return _paths.monitor_db(mode="read")
    except Exception:
        return None


def _monitor_db_cost(period: str = "daily") -> Optional[float]:
    """Read the same period and eligible costs as the CLI."""
    import sqlite3

    from tokenpak.telemetry._spend_report import spend_view

    try:
        with spend_view(period) as view:
            return view.summary.spent_usd if view.summary.source == "monitor" else None
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        return None


def _monitor_db_savings(days: int = 30) -> MonitorSavingsData | None:
    """Return savings from monitor.db for the same local dates as the telemetry reports."""
    import sqlite3
    from contextlib import closing

    from .telemetry._sqlite_uri import readonly_uri
    from .telemetry.query_dsl import _date_window, _savings_totals

    db = _get_monitor_db_path()
    if db is None:
        return None

    window = _date_window(days)
    try:
        with closing(sqlite3.connect(readonly_uri(db), uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            if conn.execute(
                "SELECT 1 FROM pragma_table_info('requests') WHERE lower(name) = 'cache_origin'"
            ).fetchone():
                totals = _savings_totals(conn, window)
                return MonitorSavingsData(
                    actual_cost=totals.actual_cost,
                    cache_read=totals.cache_read,
                    cache_hit_rate=totals.cache_hit_rate,
                    compressed_tokens=totals.compressed,
                    raw_input_tokens=totals.total_input + totals.compressed,
                    total_input=totals.total_input,
                    total_output=totals.total_output,
                    savings_amount=totals.savings_amount,
                    observations=totals.observations,
                    priced_observations=totals.priced,
                )
            # A legacy monitor has no attribution metadata. Preserve its
            # historical average-rate estimate, including stores without a model.
            cur = conn.cursor()
            cur.execute(
                f"""SELECT
                    {sum_sql("estimated_cost")}      AS actual_cost,
                    {sum_sql("input_tokens")}         AS total_input,
                    {sum_sql("output_tokens")}        AS total_output,
                    {sum_sql("cache_read_tokens")}    AS cache_read,
                    COALESCE(AVG(CASE WHEN typeof(cache_read_tokens) = 'integer'
                        AND cache_read_tokens >= 0 THEN cache_read_tokens > 0 END), 0) AS cache_hit_rate,
                    {sum_sql("compressed_tokens")}    AS compressed
                FROM requests WHERE timestamp >= ? AND timestamp < ?
                AND status_code BETWEEN 200 AND 299""",
                window,
            )
            row = cast(JsonObject, dict(cur.fetchone()))

        actual = _as_float(row["actual_cost"])
        cache_read = _as_int(row["cache_read"])
        total_input = _as_int(row["total_input"])
        compressed = _as_int(row["compressed"])

        # Rough baseline: what it would cost without cache/compression
        raw_input = total_input + compressed
        return MonitorSavingsData(
            actual_cost=actual,
            cache_read=cache_read,
            cache_hit_rate=_as_float(row["cache_hit_rate"]),
            compressed_tokens=compressed,
            raw_input_tokens=raw_input,
            total_input=total_input,
            total_output=_as_int(row["total_output"]),
        )
    except Exception:
        return None


# ── Live Proxy Access ─────────────────────────────────────────────────────────


def _proxy_get(path: str, port: Optional[int] = None) -> JsonObject | None:
    """Fetch JSON from running proxy. Returns None if unreachable."""
    import urllib.request as _urlreq

    base = f"http://127.0.0.1:{port}" if port else _proxy_base_url()
    try:
        with _urlreq.urlopen(f"{base}{path}", timeout=2) as resp:
            payload = json.loads(resp.read())
        return cast(JsonObject, payload) if isinstance(payload, dict) else None
    except Exception:
        return None


# ── Progressive Disclosure ────────────────────────────────────────────────────


#: Name of the first-run marker. Resolved lazily (see ``_first_run_flag``)
#: rather than bound at import time: a module-level
#: ``_paths.write_home() / ".seen_intro"`` meant that *any* verb — even
#: ``tokenpak version`` — created the legacy home before anything else ran,
#: which pinned path resolution to the legacy directory for the life of the
#: install and created it at the process umask (0775) instead of 0700.
def _paths_mod() -> Any:
    """The canonical path resolver, imported lazily.

    Imported on use so a caller that sets ``TOKENPAK_HOME`` programmatically
    is not racing a module-level binding.
    """
    from tokenpak import _paths

    return _paths


_FIRST_RUN_FLAG_NAME = ".seen_intro"

# Commands shown in quick --help (beginner view)
_QUICK_COMMANDS = ["setup", "start", "demo", "cost", "status"]

# All commands grouped for `tokenpak help`
_COMMAND_GROUPS = {
    "Getting Started": [
        ("setup", "Guided first-run setup"),
        ("start", "Start the proxy"),
        ("stop", "Stop the proxy"),
        ("restart", "Restart the proxy"),
        ("demo", "See compression in action"),
        ("cost", "View API spend"),
        ("status", "Check proxy health"),
        ("logs", "Show recent logs"),
    ],
    "Indexing": [
        ("index", "Index a directory"),
        ("search", "Search indexed content"),
    ],
    "Configuration": [
        ("route", "Manage routing rules"),
        ("recipe", "Manage compression recipes"),
        ("template", "Manage prompt templates"),
        ("budget", "Set budget limits"),
        ("alerts", "Manage alert channels"),
        ("goals", "Track savings goals"),
        ("config", "View and edit config"),
        ("explain", "Explain workflow profiles"),
        ("permissions", "Persistent tiers + per-client launcher permission defaults"),
    ],
    "Versioning": [
        ("version", "Show current version"),
        ("update", "Update tokenpak"),
        ("uninstall", "Un-route (--soft) or purge state + remove package (--hard)"),
    ],
    "Operations": [
        ("benchmark", "Run benchmarks"),
        ("calibrate", "Calibrate workers"),
        ("doctor", "Run diagnostics"),
        ("cleanup", "Free disk space: old launch folders, databases (shows first)"),
        ("diagnose", "Full health check"),
        ("dashboard", "Live dashboard"),
        ("reroute", "Continue-vs-cold-start session rerouting & Handoff Paks"),
        ("cache-audit", "Prompt-cache forensics & invalidation root causes"),
        ("timeline", "View savings trend"),
        ("attribution", "Savings by source"),
        ("recommendations", "Ranked, telemetry-backed actions"),
        ("models", "Per-model breakdown"),
        ("forecast", "Cost projections"),
        ("debug", "Toggle debug logging"),
        ("learn", "View learned patterns"),
        ("vault-health", "Vault index health"),
        ("fleet", "Fleet status"),
        ("aggregate", "Aggregate ledger"),
        ("requests", "Live request explorer"),
        ("dispatch", "Workflow control (v0.1-alpha preview): run, decide, deliver"),
    ],
    "Companion": [
        ("claude", "Launch with Claude Code"),
        ("codex", "Launch with Codex"),
        ("gemini", "Launch with Antigravity / Gemini CLI"),
        ("statusline", "Customize companion footer widgets and presets"),
        ("creds", "Discover credentials + doctor"),
        ("pak", "Inspect/export/import/plan Paks (PakRecall)"),
        ("test", "Interactive A/B test"),
        ("prove", "A/B value proof"),
    ],
    "Advanced": [
        ("trigger", "Manage event triggers"),
        ("macro", "Manage macros"),
        ("fingerprint", "Fingerprint management"),
        ("agent", "Agent coordination"),
        ("lock", "File lock management"),
        ("run", "Schedule macro runs"),
        ("replay", "Replay captured sessions"),
        ("audit", "Not implemented"),
        ("compliance", "Compliance reports (Pro)"),
        ("validate", "Check a TokenPak block document (JSON)"),
        ("config-check", "Validate config"),
        ("diff", "Show context changes"),
        ("stats", "Live proxy statistics or the latest 100 local requests"),
        ("serve", "Start proxy server"),
        ("retrieval", "Test search retrieval"),
    ],
}

# All known command names (for typo detection)
_ALL_COMMANDS = [cmd for group in _COMMAND_GROUPS.values() for cmd, _ in group]

# Argparse/stub commands advertised in help/registry but not grouped above.
# Kept in sync with the inline typo-detection set in main(); the union of the
# two is the authoritative built-in verb catalog (see _core_command_names).
_EXTRA_KNOWN_COMMANDS = {
    "help",
    "start",
    "stop",
    "restart",
    "logs",
    "version",
    "update",
    "config",
    "setup",
    "compare",
    "leaderboard",
    "report",
    "check-alerts",
    "alerts",
    "watch",
    "integrate",
    "openclaw",
    "savings",
    "recommendations",
    "usage",
    "preview",
    "aggregate",
    "requests",
    "validate-config",
    "vault",
    "vault-health",
    "compress",
    "optimize",
    "last",
    "prune",
    "retrieval",
    "menu",
    "license",
    "plan",
    "activate",
    "deactivate",
    "init",
    "monitor",
    "protocol",
    "tip",
    "reroute",
    "context",
    "cache-audit",
    "features",
    "home",
}


def _core_command_names(parser: argparse.ArgumentParser | None = None) -> set[str]:
    """Return the authoritative set of all built-in CLI verb names.

    Derived from the **live parser**, unioned with the hand-maintained lists.

    It used to be the hand-maintained lists alone, and `main()` uses this set
    to decide whether a verb is real before argparse ever sees it. Two verbs
    the parser accepts — ``upgrade`` and ``telemetry`` — were missing from
    those lists, so typing them produced "❌ Unknown command: 'upgrade'  Did
    you mean: tokenpak update?" while the command sat registered and
    dispatchable a few frames away. For ``upgrade`` that silently voided the
    compatibility shim it exists to provide, and misdirected the user to an
    unrelated verb.

    Plugin discovery also excludes every name in this set, so widening it to
    the real parser strictly improves the guarantee that a plugin cannot
    shadow a built-in. The one exception is ``PRO_COMMANDS`` for TokenPak Pro.
    """
    names = set(_ALL_COMMANDS) | set(_EXTRA_KNOWN_COMMANDS)
    try:
        names |= registered_command_names(parser)
    except Exception:
        # Never let verb dispatch depend on parser construction succeeding.
        pass
    return names


def registered_command_names(
    parser: argparse.ArgumentParser | None = None,
) -> set[str]:
    """Enumerate every verb the built CLI parser will actually accept.

    This is the authoritative *invokable* command set, read live from the
    argparse sub-parsers rather than any hand-maintained list. The help
    catalog (and the count it advertises) is validated against this so it can
    never drift back into advertising commands the parser won't dispatch — see
    ``tests/test_help_parser_parity.py``.
    """
    import argparse

    if parser is None:
        parser = build_parser()
    names: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            names.update(action.choices.keys())
    return names


# ── Plugin commands (tokenpak.commands entry-point group) ─────────────────────
#
# Installed packages can add commands (see tokenpak/plugin_api.py). A plugin's
# callable has its own license check. The core CLI only starts it. Packages are
# read when an unknown command or the full help needs them, and only once.

_plugin_commands_cache: dict[str, EntryPoint] | None = None


def _discover_plugin_commands(force: bool = False) -> dict[str, EntryPoint]:
    """The commands of installed plugins, which replace no command that works here."""
    global _plugin_commands_cache
    if _plugin_commands_cache is None or force:
        _plugin_commands_cache = plugin_commands(_core_command_names())
    return _plugin_commands_cache


def _dispatch_plugin_command(verb: str, argv: list[str]) -> int:
    """Invoke a discovered plugin verb's callable with the remaining argv.

    ``argv`` is everything after the verb itself. The loaded callable is the
    plugin's own gated wrapper: an unentitled invocation returns the plugin's
    upgrade stub exit code, while an entitled one runs the real command. The
    core CLI does not inspect or alter that gating — it only routes.

    Returns the plugin callable's int exit code (defaulting to 0 when the
    callable returns ``None``), or a non-zero code if the plugin fails to load.
    """
    plugins = _discover_plugin_commands()
    ep = plugins.get(verb)
    if ep is None:
        return 1
    try:
        func = cast(PluginCommand, ep.load())
    except Exception as exc:  # pragma: no cover - defensive
        print(
            f"❌ Failed to load plugin command '{verb}': {exc}",
            file=sys.stderr,
        )
        return 3
    needed = getattr(func, "plugin_api_version", 1)
    if type(needed) is not int or needed < 1:
        print(
            f"❌ The plugin command '{verb}' has a wrong plugin_api_version: {needed!r}. "
            "It must be a whole number from 1. Tell its author.",
            file=sys.stderr,
        )
        return 3
    if not supports(needed):
        print(
            f"❌ The plugin command '{verb}' needs version {needed!r} of the plugin interface. "
            f"This TokenPak has version {API_VERSION}. Run `tokenpak update`.",
            file=sys.stderr,
        )
        return 3
    from tokenpak._console import console_output

    # The plugin reads its options itself. These words ask for structured data.
    structured = any(
        word.startswith("--json") or word.rpartition("=")[2] in _MACHINE_OUTPUT_FORMATS
        for word in argv
    )
    with console_output(machine=structured):
        rc = func(argv)
    return rc if isinstance(rc, int) else 0


def _suggest_command(unknown: str) -> Optional[str]:
    """Return the closest known command name, or None if no good match."""
    matches = difflib.get_close_matches(unknown, _ALL_COMMANDS, n=1, cutoff=0.6)
    return matches[0] if matches else None


def _mark_intro_seen() -> None:
    """Write the first-run flag so the welcome message shows only once.

    Writes to the canonical home only. This is frequently the first state
    TokenPak ever creates, so it is also the call that establishes the home
    directory's permissions — hence ``ensure_home()`` rather than a bare
    ``mkdir``.
    """
    try:
        from tokenpak import _paths

        _paths.ensure_home()
        marker = _paths.write_home() / _FIRST_RUN_FLAG_NAME
        marker.touch()
        # The directory is 0700, but the marker inherits the process umask —
        # every file TokenPak creates gets an explicit mode so the guarantee
        # does not depend on how the user's umask happens to be set.
        _paths.secure_file(marker)
    except Exception:
        pass


def _is_first_run() -> bool:
    """True when no home (canonical or legacy) carries the intro marker.

    Reads across both homes so upgrading users are not shown the first-run
    welcome again.
    """
    try:
        from tokenpak import _paths

        return _paths.resolve_existing(_FIRST_RUN_FLAG_NAME) is None
    except Exception:
        return False


def _print_quick_help() -> None:
    """Print the beginner-friendly --help output."""
    print(
        "Usage: tokenpak <command> [options]\n"
        "\n"
        "TokenPak — TPK Control Plane for Coding Agents\n"
        "  Spend Guard • Automatic Session Reroute • Prompt-Cache Forensics • Portable Paks\n"
        "\n"
        "Quick Start:\n"
        "  setup        Guided first-run setup\n"
        "  start        Start the local proxy (localhost:8766)\n"
        "  stop         Stop the running proxy\n"
        "  restart      Restart the proxy\n"
        "  status       Check proxy health, Spend Guard & savings\n"
        "  last         Inspect recent local request receipts, even offline\n"
        "  reroute      Continue-vs-cold-start session forecasting & Handoff Paks\n"
        "  cache-audit  Prompt-cache hit rate & invalidation forensics\n"
        "  cost         View API spend & token telemetry\n"
        "  savings      View verified savings ledger\n"
        "  logs         Show recent proxy logs\n"
        "\n"
        "Tools:\n"
        "  dashboard    Real-time telemetry & Spend Guard dashboard\n"
        "  doctor       Run diagnostics & auto-fix issues\n"
        "  config       Config management (sync, validate, migrate)\n"
        "  context      Handoff codec, lazy ctx:// store, calibrated router & verification\n"
        "  index        Index a directory into your local context vault\n"
        "  compress     Optional cache-safe text/JSON/code compaction\n"
        "  vault        Vault index health diagnostic and repair\n"
        "  version      Show current version\n"
        "\n"
        "Run `tokenpak help --all` for all commands.\n"
        "Run `tokenpak <command> --help` for command details."
    )


def _fetch_proxy_uptime(timeout: float = 0.5) -> str:
    try:
        import urllib.request as _urlreq

        proxy_base = _proxy_base_url()
        with _urlreq.urlopen(f"{proxy_base}/health", timeout=timeout) as _r:
            _hdata = json.loads(_r.read())
        uptime_s = _hdata.get("uptime_seconds")
        if uptime_s is not None:
            h, rem = divmod(int(uptime_s), 3600)
            m = rem // 60
            return f"{h}h {m:02d}m" if h else f"{m}m"
        return "unknown"
    except Exception:
        return "unknown"


def _print_full_help() -> None:
    """Print the power-user grouped help output (tier-aware)."""
    try:
        from tokenpak.cli.commands.help import print_full_help

        print_full_help()
    except Exception:
        # Fallback to static help
        print("TokenPak — TPK Control Plane for Coding Agents\n")
        print("All Commands:\n")
        for group_name, commands in _COMMAND_GROUPS.items():
            print(f"  {group_name}:")
            for cmd, desc in commands:
                print(f"    {cmd:<14} {desc}")
            print()
        _plugin_cmds = _discover_plugin_commands()
        if _plugin_cmds:
            print("  Pro / plugins:")
            for name in sorted(_plugin_cmds):
                print(f"    {name:<14} Provided by an installed plugin")
            print()
        print("Run `tokenpak <command> --help` for command details.")


def cmd_help(args: CommandArgs) -> None:
    """Show tier-aware help. Pass a command name for details, or --minimal for compact list."""
    try:
        from tokenpak.cli.commands.help import run as help_run

        # Build help_args list from parsed arguments
        help_args = []
        if args.more:
            help_args.append("--more")
        elif args.all:
            help_args.append("--all")
        elif args.minimal:
            help_args.append("--minimal")

        if getattr(args, "cmd_name", None):
            help_args.append(args.cmd_name)

        # If no args, call with empty list (shows default help)
        help_run(help_args)
    except Exception:
        _print_full_help()


# ── TOKENPAK_HOME sandbox guard ───────────────────────────────────────────────
#
# TOKENPAK_HOME exists to sandbox writes (CI, multi-tenant hosts). A symlink
# planted inside the override that points at the live config defeats a purely
# textual check, because open(path, "w") follows links.
#
# This started as a closure inside cmd_setup guarding one path. Review found the
# same write reachable through two other unguarded targets and a second command,
# so it is module-level: a guard that protects one of a command's write targets
# protects nothing.


def _home_override_escape(*candidates: Path) -> Optional[str]:
    """Return a refusal message if any candidate resolves outside TOKENPAK_HOME.

    ``None`` when the override is unset, or when every candidate stays inside it.
    Every path a command may WRITE must be passed — including directories, whose
    creation and logs land outside the sandbox just as a config file would.
    """
    raw = os.environ.get("TOKENPAK_HOME", "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            # resolve() follows symlinks, which is the point.
            candidate.resolve().relative_to(root)
        except (ValueError, OSError, RuntimeError):
            # RuntimeError: Path.resolve() raises it on a symlink loop up to
            # Python 3.12. Omitting it turned a refusal into an uncaught
            # traceback.
            return (
                f"✗ Refusing to write outside TOKENPAK_HOME: {candidate}\n"
                f"  resolves outside {root}.\n"
                "  TOKENPAK_HOME exists to sandbox; a symlinked target defeats that."
            )
        # Python 3.13 resolve() returns a symlink loop unresolved instead of
        # raising, and the unresolved path sits inside root — so containment
        # passes and the later write raises ELOOP uncaught. Probe the loop
        # directly: stat() is version-independent (kernel ELOOP). A missing
        # path is a legitimate not-yet-created write target.
        try:
            os.stat(candidate)
        except FileNotFoundError:
            pass
        except OSError:
            return (
                f"✗ Refusing to write through an unresolvable symlink: {candidate}\n"
                "  the target cannot be opened (symlink loop or unreadable link chain)."
            )
    return None


# ── Alias commands ────────────────────────────────────────────────────────────


def _preserved_profile_sections(existing: Path | None) -> tuple[JsonObject, JsonObject]:
    """Return ``(features, sdk)`` blocks to write for init/setup.

    A brand-new profile (``existing is None``) or a discovered fallback path that
    is outside the writable target (``not may_write(existing)`` — e.g. a legacy
    read-only or symlinked config outside the active sandbox), or a file that cannot
    be read, receives freshly
    initialized v2 defaults with both SDK transforms disabled.

    Reconfiguring an existing writable profile deep-preserves BOTH its full
    ``features`` mapping (including non-SDK features) and any ``sdk`` alias
    mapping so explicit opt-outs, version markers, and omissions are never lost.
    """
    from copy import deepcopy

    from tokenpak.core.config_loader import may_write, read_file
    from tokenpak.proxy._sdk_transforms import SDK_POLICY_VERSION

    loaded: JsonObject | None = None
    if existing is not None and may_write(existing):
        try:
            loaded = read_file(existing)
        except (OSError, ValueError):
            pass  # The caller replaces a damaged file and keeps the old one as a copy.
    if loaded is None:
        return (
            {
                "sdk_policy_version": SDK_POLICY_VERSION,
                "sdk_tool_ordering": False,
                "sdk_cache_markers": False,
            },
            {},
        )
    features = loaded.get("features")
    sdk = loaded.get("sdk")
    preserved_features: JsonObject = deepcopy(features) if isinstance(features, dict) else {}
    preserved_sdk: JsonObject = deepcopy(sdk) if isinstance(sdk, dict) else {}
    return preserved_features, preserved_sdk


def _handoff_preference(existing: Path | None) -> JsonObject:
    """The ``reroute`` settings to keep of the *existing* file."""
    from tokenpak.core.config_loader import read_file

    if existing is None:
        return {}
    try:
        section = read_file(existing).get("reroute")
    except (OSError, ValueError):
        section = None
    value = section.get("handoff_mode") if isinstance(section, dict) else None
    return {} if value is None else {"handoff_mode": value}


def _sdk_profile_features(existing: Path | None) -> JsonObject:
    """Compatibility wrapper returning the preserved ``features`` section."""
    return _preserved_profile_sections(existing)[0]


def cmd_init(args: CommandArgs) -> int:
    """Guided first-run setup wizard: API key, port, vault path."""
    import os as _os
    from pathlib import Path as _Path

    import click

    from tokenpak import _paths as _p
    from tokenpak.cli.exit_codes import EXIT_OK, EXIT_USAGE
    from tokenpak.core.config_loader import replace_file

    config_dir = _p.write_home()
    # Canonical writes go to config.yaml. This wrote config.json, which the
    # rest of the product treats as a *read-compatibility* format — so a user
    # who ran `init` produced state that `setup` would not have produced and
    # that nothing else writes.
    config_file = _p.config_write_path()
    existing_config = _p.config_read_path()
    env_file = config_dir / ".env"

    # `init` had no sandbox guard at all — a second writer of config_write_path()
    # plus .env. Driven through a pty it overwrote the real config while printing
    # a success banner naming the sandbox, so the false claim rode on top of the
    # data loss. Guarded before any prompt, so the refusal costs no keystrokes.
    _escape = _home_override_escape(config_dir, config_file, env_file)
    if _escape:
        from tokenpak.cli.exit_codes import EXIT_FAILURE as _EXIT_FAILURE

        print(_escape)
        return _EXIT_FAILURE

    # `init` is interactive by nature. Every prompt below aborts on a closed
    # stdin, and click raises Abort — which surfaced as a raw traceback and a
    # bare exit 1. Fail once, at the top, with the same contract `setup` uses:
    # EOF is not an answer.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        click.echo("`tokenpak init` is interactive and stdin is not a terminal.")
        click.echo("For a scripted run, use setup, which takes its answers as flags:")
        click.echo("  tokenpak setup --profile balanced --yes")
        return EXIT_USAGE

    # Non-destructive: warn if already configured
    if existing_config is not None:
        overwrite = click.confirm(
            f"Config already exists at {existing_config}. Overwrite?", default=False
        )
        if not overwrite:
            click.echo("Init cancelled. Run `tokenpak start` to start the proxy.")
            return EXIT_OK

    click.echo("\n✨ TokenPak Init — Guided Setup\n")

    # ── API key ──────────────────────────────────────────────────────────────
    click.echo("Step 1/3: API Key")
    click.echo("  Choose how to provide your Anthropic API key:")
    click.echo("  [1] Environment variable (already set, e.g. ANTHROPIC_API_KEY)")
    # Print the resolved path, not a hardcoded ~/.tokenpak/ that is wrong on
    # every install using TOKENPAK_HOME or the canonical home.
    click.echo(f"  [2] Enter key now (saved to {env_file})")

    key_choice = click.prompt("Choice", type=click.Choice(["1", "2"]), default="1")

    api_key: str = ""
    api_key_source: str = "env"

    if key_choice == "1":
        # Probe common env var names
        for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY"):
            val = _os.environ.get(var, "")
            if val.strip():
                api_key = val.strip()
                api_key_source = f"env:{var}"
                click.echo(f"  \u2705 Found {var} in environment")
                break
        if not api_key:
            # Let user name the env var explicitly
            var_name = click.prompt(
                "  Environment variable name",
                default="ANTHROPIC_API_KEY",
            )
            api_key = _os.environ.get(var_name, "").strip()
            api_key_source = f"env:{var_name}"
            if not api_key:
                click.echo(
                    f"  \u26a0\ufe0f  {var_name} is not set. Set it before starting the proxy."
                )
    else:
        # Enter key directly
        api_key = click.prompt("  Paste your Anthropic API key", hide_input=True).strip()
        if not api_key:
            click.echo("  \u274c API key cannot be empty.")
            return EXIT_USAGE
        # Write to .env file
        config_dir.mkdir(parents=True, exist_ok=True)
        env_file.write_text(f"ANTHROPIC_API_KEY={api_key}\n")
        env_file.chmod(0o600)
        api_key_source = f"file:{env_file}"
        click.echo(f"  \u2705 API key saved to {env_file} (mode 600)")

    # Basic non-empty validation
    if not api_key:
        click.echo("  \u26a0\ufe0f  No API key available. You can still continue and set it later.")

    # ── Port ─────────────────────────────────────────────────────────────────
    click.echo("\nStep 2/3: Proxy Port")
    port = click.prompt("  Port", type=int, default=8766)

    # ── Vault path ────────────────────────────────────────────────────────────
    click.echo("\nStep 3/3: Vault Path (optional)")
    click.echo("  The vault is a directory TokenPak uses for context injection.")
    vault_input = click.prompt(
        "  Vault path (leave blank to skip)",
        default="",
        show_default=False,
    ).strip()
    vault_path = str(_Path(vault_input).expanduser()) if vault_input else ""

    # ── Write the canonical config ───────────────────────────────────────────
    config: JsonObject = {
        "version": "1.0",
        "port": port,
        "api_key_source": api_key_source,
    }
    if vault_path:
        config["vault_path"] = vault_path
    if handoff := _handoff_preference(existing_config):
        config["reroute"] = handoff
    sdk_features, sdk_section = _preserved_profile_sections(existing_config)
    if sdk_features:
        config["features"] = sdk_features
    if sdk_section:
        config["sdk"] = sdk_section

    import yaml as _yaml

    _p.ensure_home()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file, _ = replace_file(_yaml.safe_dump(config, allow_unicode=True, sort_keys=False))

    # ── Done ─────────────────────────────────────────────────────────────────
    click.echo("\n" + "\u2500" * 50)
    click.echo("\u2705 TokenPak is configured and ready to go!\n")
    click.echo(f"   Config:     {config_file}")
    click.echo(f"   Port:       {port}")
    if vault_path:
        click.echo(f"   Vault:      {vault_path}")
    click.echo()
    click.echo("Next step:")
    click.echo("   tokenpak start\n")
    return EXIT_OK


def cmd_setup(args: CommandArgs) -> int:
    """Interactive wizard for first-time TokenPak configuration.

    Scriptable via ``--profile`` / ``--port`` / ``--yes``, because a wizard
    that can only be driven by a human keyboard cannot be tested in CI or a
    container — and because EOF must never stand in for an answer.
    """
    import os
    import subprocess

    import yaml

    from tokenpak import _paths as _tp_paths
    from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_FAILURE
    from tokenpak.core.config_loader import edit_path, replace_file
    from tokenpak.core.runtime._proxy_port import saved_port

    from .core.profiles import get_profile

    cli_profile = getattr(args, "profile", None)
    cli_port = getattr(args, "port", None)
    assume_yes = bool(getattr(args, "yes", False))

    valid_profiles = ("minimal", "balanced", "aggressive")
    if cli_profile is not None and cli_profile not in valid_profiles:
        print(f"Error: unknown profile '{cli_profile}'. Choose one of: {', '.join(valid_profiles)}")
        return 2

    # Writes go to the canonical home; an existing config is honoured wherever
    # it currently lives so reconfiguring does not silently fork state.
    config_dir = _tp_paths.write_home()
    config_file = _tp_paths.config_write_path()
    existing_config = _tp_paths.config_read_path()
    # ...but never outside an explicit TOKENPAK_HOME. That override exists to
    # sandbox (the standard names CI and multi-tenant hosts), and
    # `read_candidates()` deliberately also lists the real homes so a caller can
    # *find* older state — its docstring is explicit that doing so never implies
    # a valid write target. Honouring a config discovered there turns a sandboxed
    # run into a write against the operator's live config: `TOKENPAK_HOME=/tmp/x
    # tokenpak setup --yes` wrote nothing to /tmp/x and overwrote the real
    # ~/.tokenpak/config.yaml, with no backup.
    if os.environ.get("TOKENPAK_HOME", "").strip():
        if existing_config is not None and _home_override_escape(existing_config):
            existing_config = None
    # EVERY write target must resolve inside the override, not just the config
    # file. Guarding config_file alone still destroyed the real config through
    # config_dir: `startup_log = config_dir / "proxy-startup.log"` is opened "w",
    # so a planted symlink took the startup banner straight into the live config
    # (51 → 1041 bytes, no backup). A guard that covers one of a command's write
    # targets protects nothing.
    _escape = _home_override_escape(config_dir, config_file)
    if _escape:
        print(_escape)
        return EXIT_FAILURE
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()

    # Check for existing config
    if existing_config is not None:
        config_file = edit_path()
        print(f"Configuration already exists at {existing_config}")
        if assume_yes:
            print("Reconfiguring (--yes).")
        elif not is_tty:
            print("Non-interactive mode: skipping reconfigure. Pass --yes to overwrite.")
            return 0
        else:
            try:
                response = input("Reconfigure? (yes/no) [no]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nSetup cancelled.")
                return 1
            if response not in ("yes", "y"):
                print("Setup cancelled.")
                return 0

    # Detect API keys from environment
    print("\n🔍 Scanning for API keys...\n")
    api_keys = {}

    if os.environ.get("ANTHROPIC_API_KEY"):
        print("✅ Found Anthropic API key")
        api_keys["anthropic"] = os.environ["ANTHROPIC_API_KEY"]

    if os.environ.get("OPENAI_API_KEY"):
        print("✅ Found OpenAI API key")
        api_keys["openai"] = os.environ["OPENAI_API_KEY"]

    if os.environ.get("GOOGLE_API_KEY"):
        print("✅ Found Google API key")
        api_keys["google"] = os.environ["GOOGLE_API_KEY"]

    provider: str | None = None
    if api_keys:
        # Auto-detect a primary provider only for the optional direct-key path.
        available_providers = list(api_keys.keys())
        default_provider = available_providers[0]
        print(f"\nDetected optional provider keys: {', '.join(available_providers)}")
        provider = (
            input(f"Which direct-key provider should be the default? [{default_provider}]: ")
            .strip()
            .lower()
            if is_tty
            else default_provider
        )
        if not provider:
            provider = default_provider
        if provider not in api_keys:
            print(f"Error: no API key was detected for {provider}.")
            return 2
    else:
        print("ℹ️  No provider API keys detected — continuing without them.")
        print("   Authenticated clients can use their existing OAuth/session credentials.")
        print("   TokenPak will preserve the client's selected or default model.")

    # Port precedence: --port, then TOKENPAK_PORT, then the prompt/default.
    # TOKENPAK_PORT must be honoured here because the port-conflict message
    # below tells users to re-run with it — an instruction that has to work.
    env_port = os.environ.get("TOKENPAK_PORT", "").strip()
    if cli_port is not None:
        selection, source = cli_port, "--port"
    elif env_port:
        selection, source = env_port, "TOKENPAK_PORT"
    else:
        # A second setup keeps the port: clients already use it.
        default_port = saved_port() or 8766
        port_input = input(f"Port number [{default_port}]: ").strip() if is_tty else ""
        selection, source = port_input or default_port, "port"
    try:
        port = _checked_port(selection, source)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    # Ask for profile
    print("\nChoose a TPK Control-Plane profile:")
    # No savings percentages here. TokenPak cannot know what a given
    # workload will save before measuring it, and a number printed at the
    # moment of choice is read as a promise. Savings are reported only
    # after measurement, with the input and configuration identified.
    print("  [1] minimal    — passthrough proxy + Spend Guard + Session Reroute (advise)")
    print("  [2] balanced   — TPK Control Plane + prompt-cache forensics + routing (recommended)")
    print("  [3] aggressive — balanced + shorter long text outside conversation turns")
    print()
    print("  Savings depend on your traffic. Measure yours with `tokenpak savings`")
    print("  or `tokenpak cache-audit` once requests flow through the proxy.")

    profile_map = {"1": "minimal", "2": "balanced", "3": "aggressive"}
    if cli_profile is not None:
        profile_name = cli_profile
        print(f"\nProfile: {profile_name} (from --profile)")
    elif is_tty:
        profile_input = input("\nProfile [2]: ").strip()
        profile_name = profile_map.get(profile_input, "balanced")
    else:
        # EOF is not consent. Previously `tokenpak setup </dev/null` silently
        # selected "balanced", wrote a config and spawned a background daemon
        # without a single answered prompt. Non-interactive runs must state
        # their intent explicitly.
        print()
        print("Cannot prompt for a profile: stdin is not a terminal.")
        print("Re-run with the choice stated explicitly, for example:")
        print("  tokenpak setup --profile balanced --yes")
        print()
        print("Profiles: minimal | balanced | aggressive")
        return 2

    # Build base config
    proxy_config: JsonObject = {"port": port, "host": "localhost"}
    if provider is not None:
        proxy_config["provider"] = provider
    config: JsonObject = {
        "proxy": proxy_config,
        # Provider keys are optional and remain client-owned.  Keep the legacy
        # field present for older validators without persisting environment
        # credentials into TokenPak configuration.
        "api_keys": {},
        "profile": profile_name,
    }
    sdk_features, sdk_section = _preserved_profile_sections(existing_config)
    if sdk_features:
        config["features"] = sdk_features
    if sdk_section:
        config["sdk"] = sdk_section
    profile = get_profile(profile_name)

    reroute_mode = getattr(args, "reroute_mode", None)
    reroute = _handoff_preference(existing_config)
    if reroute_mode in ("off", "advise", "enforce"):
        reroute = {"mode": reroute_mode, **reroute}
    if reroute:
        config["reroute"] = reroute
    # The local proxy has no daily budget cap. Spend Guard refuses unknown
    # keys and fails closed, so writing ``daily_budget_usd`` made every
    # proxied request return 402. Record nothing and say so instead.
    budget_daily = getattr(args, "budget_daily", None)
    budget_daily_requested = budget_daily is not None

    # Check the result with the loader the proxy uses before saving, so
    # setup never writes a configuration that Spend Guard would refuse.
    try:
        from tokenpak.proxy.spend_guard.policy import load_config as _spend_guard_load_config

        _spend_guard_load_config(config)
    except ValueError as exc:
        print(f"Error: Spend Guard would refuse this configuration: {exc}")
        print("No configuration was written.")
        return 2

    # Create config directory (0700) and write config (0600). The config can
    # carry provider settings, so it must not be group/world readable.
    _tp_paths.ensure_home()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file, old_copy = replace_file(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    )

    print(f"\n✅ Configuration saved to {config_file}")
    if old_copy is not None:
        print(f"   The old file is now {old_copy}")
    print(f"   Profile: {profile_name} — {profile['description']}")
    if reroute_mode in ("off", "advise", "enforce"):
        print(f"   Session Reroute: {reroute_mode}")
    if budget_daily_requested:
        print("   --budget-daily was not applied: the local proxy has no daily budget cap.")
        print("   Spend Guard still blocks single requests that are too large; per-agent")
        print("   rolling caps apply to requests tagged with an X-Tokenpak-Agent header.")

    # Starting a background daemon is opt-in. Setup used to spawn one
    # unasked and then tell the user, in its own next-steps, to stop it
    # before taking a first measured receipt — creating a state it
    # immediately instructed them to undo. Configuring and running are two
    # decisions; setup owns the first one.
    if not bool(getattr(args, "start", False)):
        print("\nConfigured. No proxy was started.")
        print("\nNext steps:")
        print(f"  1. Start the local proxy:      tokenpak start   (port {port})")
        print("  2. Connect your client:        tokenpak integrate")
        print("  3. Live Spend Guard & HUD:     tokenpak status --watch")
        print("  4. Prompt-cache forensics:     tokenpak cache-audit")
        print("\n  To configure and start in one step: tokenpak setup --start")
        return 0

    # Start the proxy
    print("\n🚀 Starting proxy...\n")

    # `sys` is already imported at module top (line 15); the redundant local
    # `import sys` here was causing F823 because Python scoping made `sys`
    # a local in cmd_setup() and earlier `sys.stdin.isatty()` calls at the
    # top of the function would have raised UnboundLocalError.

    # Launch via the module entrypoint, which is how the proxy actually runs.
    #
    # This previously searched for a `proxy.py` file and ran it as a script. The
    # first candidate it found — `tokenpak/runtime/proxy.py` — is a four-line
    # compatibility re-export with no `__main__` block, so the child imported it
    # and exited 0 without ever serving. Setup's auto-start had therefore been
    # inert, and the old "probe the port, print ✅ either way" logic is exactly
    # what kept that invisible.
    launch_cmd = python_module_command("tokenpak.proxy")

    from tokenpak.core.runtime import lifecycle as _lifecycle
    from tokenpak.platform.process import start_background

    # Precheck: a listener already on our port means we cannot verify that any
    # health response is ours. Report the conflict instead of spawning a child
    # that will die on bind and then claiming the stranger's /health as success.
    if _lifecycle.port_in_use(port):
        existing = _lifecycle.snapshot(port)
        looks_like_tokenpak = bool(existing.health_payload.get("version")) and bool(
            existing.health_payload.get("status")
        )
        print(f"⚠️  Port {port} is already in use.")
        if existing.running and existing.health_payload.get("is_shutting_down"):
            print("   The proxy there is stopping: it finishes its running requests first.")
            print(f"   Config saved to {config_file}. Run `tokenpak start` when it has ended.")
            return EXIT_BUSY
        if existing.running:
            print("   A TokenPak proxy that this install started is already running there.")
            print(f"   Config saved to {config_file}. Nothing further to do —")
            print("   run `tokenpak status` to check it, or `tokenpak restart` to reload.")
            return 0
        if looks_like_tokenpak:
            ver = existing.health_payload.get("version")
            print(f"   A TokenPak proxy (v{ver}) is already serving that port, but it was")
            print("   not started by this install, so TokenPak will not manage or stop it.")
            print("   If that proxy is yours, you are already set up — run `tokenpak status`.")
            print("   Otherwise pick another port:")
        else:
            print("   The listener there did not identify itself as a TokenPak proxy.")
            print("   TokenPak did NOT start a proxy, and your client is NOT routed.")
            print("   Free the port, or pick another:")
        print(f"     TOKENPAK_PORT=<port> tokenpak setup --profile {profile_name} --yes")
        return 1

    env = os.environ.copy()
    env["TOKENPAK_PORT"] = str(port)
    env["TOKENPAK_PROFILE"] = profile_name
    # Capture the child's stderr so a startup failure can be reported instead of
    # discarded. DEVNULL here meant a crashing proxy left the user with nothing.
    startup_log = config_dir / "proxy-startup.log"
    try:
        log_handle: Any = open(startup_log, "w")
    except OSError:
        log_handle = subprocess.DEVNULL
    proc = start_background(launch_cmd, env=env, stdout=log_handle, stderr=subprocess.STDOUT)

    # Verify the child before recording it. The PID file is written only for a
    # process we have confirmed is alive and serving, so a stale PID cannot be
    # mistaken later for a running proxy.
    snap = _lifecycle.await_start(proc, port)
    if not snap.running:
        print("❌ Proxy did not start.")
        for reason in snap.reasons:
            print(f"   • {reason}")
        tail = ""
        try:
            tail = "".join(startup_log.read_text().splitlines(keepends=True)[-8:]).rstrip()
        except OSError:
            pass
        if tail:
            print("\n   Last output from the proxy:")
            for line in tail.splitlines():
                print(f"     {line}")
            print(f"\n   Full log: {startup_log}")
        print(f"\n   Config was saved to {config_file}.")
        print("   Diagnose with: tokenpak doctor")
        print("   Retry with:    tokenpak start   (or TOKENPAK_PORT=<port> tokenpak start)")
        _lifecycle.clear_stale_pid()
        return 1

    server_pid = snap.health_payload.get("pid")
    runtime_pid = server_pid if isinstance(server_pid, int) and server_pid > 0 else proc.pid
    _lifecycle.write_pid(runtime_pid)
    stats_data = _proxy_get("/stats", port=port) or {}
    mode = stats_data.get("compilation_mode")
    mode_suffix = f" (mode: {mode})" if isinstance(mode, str) and mode else ""
    print(f"✅ Proxy running on http://localhost:{port}{mode_suffix}  (PID {runtime_pid})")
    if snap.owned is None:
        print("   Note: this proxy build does not report its PID on /health, so")
        print("         ownership could not be cross-checked.")

    # Next steps. Routing state is reported honestly rather than assumed: setup
    # does not route the client, so telling the user they are done would be a
    # false claim, and doctor would immediately contradict it.
    print("\nNext steps:")
    if snap.routed:
        print(f"  1. Your client is already routed to http://localhost:{port}.")
    else:
        print(f"  1. Point your LLM client at http://localhost:{port}")
        print("     Run `tokenpak integrate` for per-client instructions.")
    print("  2. Run: tokenpak status    (check health and routing)")
    print("  3. Run: tokenpak savings   (measured savings, once traffic flows)")
    print()
    print("💡 Quick commands:")
    print("  tokenpak stop       — stop the proxy")
    print("  tokenpak status     — check proxy health")
    print("  tokenpak doctor     — diagnose setup problems")
    print()
    return 0


def cmd_start(args: CommandArgs) -> int:
    """Start the proxy on the selected local port."""
    return _start_proxy(args, restart=False)


def _start_proxy(args: CommandArgs, *, restart: bool) -> int:
    """Validate the next launch before interrupting an existing proxy."""

    from tokenpak.cli.exit_codes import (
        EXIT_BUSY,
        EXIT_CORRUPT_STATE,
        EXIT_NOT_CONFIGURED,
        EXIT_OK,
        EXIT_RUNTIME_UNAVAILABLE,
    )

    # Validate config on boot (P1-T5)
    from tokenpak.core.config_loader import config_load_error, load_config
    from tokenpak.core.runtime import lifecycle as _lifecycle
    from tokenpak.platform.process import start_background

    _config = load_config()

    # A config that exists but cannot be parsed is not a missing config.
    # Validating the empty dict the loader falls back to produced a confident
    # and wrong diagnosis — "Required field 'api_keys' is missing" — for a
    # file whose real problem was a YAML syntax error on line 2.
    _bad = config_load_error()
    if _bad is not None:
        _path, _why = _bad
        import sys as _sys

        print(f"\n✗ Config file could not be parsed: {_path}", file=_sys.stderr)
        for _line in str(_why).splitlines():
            print(f"    {_line}", file=_sys.stderr)
        print("\nThe file exists but is not valid YAML. Nothing was started.", file=_sys.stderr)
        print("  • Fix the syntax above, or", file=_sys.stderr)
        print("  • Move it aside and run 'tokenpak setup' to write a fresh one", file=_sys.stderr)
        return EXIT_CORRUPT_STATE

    try:
        port = _resolve_serve_port(getattr(args, "port", None))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    try:
        from tokenpak.core.config_validator import ConfigValidator

        validator_factory = cast(Callable[[], ConfigValidator], ConfigValidator)
        _validator = validator_factory()
        _errors = _validator.validate(_config)
        if _errors:
            import sys as _sys

            print(f"\n✗ Config validation failed ({len(_errors)} error(s)):", file=_sys.stderr)
            for _err in _errors:
                print(f"  {_err}", file=_sys.stderr)
            print("\nFix config and retry:", file=_sys.stderr)
            print("  • Run 'tokenpak setup' to regenerate the local config", file=_sys.stderr)
            print("  • Or check it: tokenpak config validate", file=_sys.stderr)
            return EXIT_NOT_CONFIGURED
        # The proxy refuses every request if the guard cannot read its settings.
        # An unknown setting counts also when the guard is off.
        from tokenpak.proxy.guard_snapshot_endpoint import _effective_config
        from tokenpak.proxy.spend_guard.policy import load_config as guard_config

        if guard_config().enabled:
            try:
                _effective_config()
            except FileNotFoundError:
                pass  # TOKENPAK_CONFIG names a file that does not exist.
        _print_config_problems()
    except Exception as _e:
        print(f"Could not validate proxy configuration: {_e}", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    if restart:
        stopped = cmd_stop(args)
        if stopped:
            return stopped

    # One observation of lifecycle state, shared with setup, stop, restart,
    # status and doctor. These commands previously each decided for themselves
    # what "running" meant, and they did not agree: start probed the port,
    # stop read a PID file in a different home than setup wrote it to, so
    # `tokenpak stop` after `tokenpak setup` reported no proxy was running.
    snap = _lifecycle.snapshot(port)

    if snap.running and snap.health_payload.get("is_shutting_down"):
        print(f"The proxy on port {port} is stopping: it finishes its running requests first.")
        print("   Run `tokenpak start` again when it has ended, or end it now:")
        print("   tokenpak stop --force")
        return EXIT_BUSY

    if snap.running:
        stats = _proxy_get("/stats", port=port) or {}
        mode = stats.get("compilation_mode")
        reqs = snap.health_payload.get("requests_total", "unknown")
        mode_text = f", mode={mode}" if isinstance(mode, str) and mode else ""
        print(f"Proxy already running (port {port}{mode_text}, {reqs} requests).")
        return EXIT_OK

    if snap.health_ok and not snap.pid_alive:
        # Something is serving that port, but it is not a child we recorded.
        print(f"A proxy is already answering on port {port}, but this install did not start it.")
        print("   TokenPak will not manage a process it does not own.")
        print("   Run `tokenpak status` to inspect it, or choose another port:")
        print("     tokenpak start --port <port>")
        return EXIT_RUNTIME_UNAVAILABLE

    if snap.pid_alive and not snap.health_ok:
        print(
            f"Proxy process exists (PID {snap.pid}) but is not answering. Try `tokenpak restart`."
        )
        return EXIT_RUNTIME_UNAVAILABLE

    if snap.foreign_listener:
        print(f"Port {port} is in use by something that is not a TokenPak proxy.")
        print("   Free the port, or choose another:")
        print("     TOKENPAK_PORT=<port> tokenpak start")
        return EXIT_RUNTIME_UNAVAILABLE

    # A PID on file that is not alive is stale — clear it rather than leaving
    # a record that later reads as a running proxy.
    _lifecycle.clear_stale_pid()

    env = os.environ.copy()
    env["TOKENPAK_PORT"] = str(port)

    if os.environ.get("TOKENPAK_USE_MONOLITH") == "1":
        candidates = [
            Path(__file__).resolve().parent / "runtime" / "proxy.py",
            Path(__file__).resolve().parent.parent / "proxy.py",
            Path.home() / "tokenpak" / "proxy.py",
        ]
        proxy_path = next((c for c in candidates if c.exists()), None)
        if not proxy_path:
            print("Error: proxy.py not found. Falling back to legacy server.")
            serve_args = argparse.Namespace(port=port, telemetry=False, ingest=False, workers=1)
            cmd_serve(serve_args)
            return EXIT_OK
        proc = start_background(
            [sys.executable, str(proxy_path)], env=env, cwd=str(proxy_path.parent)
        )
    else:
        proc = start_background(python_module_command("tokenpak.proxy.server"), env=env)

    # Verify the child before recording it: a PID file written ahead of the
    # check is a claim we have not earned, and it is what let a dead child be
    # reported later as a running proxy.
    started = _lifecycle.await_start(proc, port)
    if not started.running:
        print(f"❌ Proxy did not start on port {port}.")
        for reason in started.reasons:
            print(f"   • {reason}")
        print("   Diagnose with: tokenpak doctor")
        _lifecycle.clear_stale_pid()
        return EXIT_RUNTIME_UNAVAILABLE

    server_pid = started.health_payload.get("pid")
    runtime_pid = server_pid if isinstance(server_pid, int) and server_pid > 0 else proc.pid
    _lifecycle.write_pid(runtime_pid)
    stats = _proxy_get("/stats", port=port) or {}
    mode = stats.get("compilation_mode")
    mode_suffix = f" (mode: {mode})" if isinstance(mode, str) and mode else ""
    print(f"\n✅ Proxy running on http://localhost:{port}{mode_suffix}  (PID {runtime_pid})\n")
    print("Next steps:")
    if started.routed:
        print("  1. Your client is routed to TokenPak.")
    else:
        print(f"  1. Set your LLM client's base URL to http://localhost:{port}")
    print("  2. Run: tokenpak status    (check health)")
    print("  3. Run: tokenpak savings   (see measured savings once traffic flows)")
    from tokenpak import _paths as _p

    if not _p.is_configured():
        print()
        print("💡 No config found yet. Run: tokenpak setup")
    return EXIT_OK


def cmd_stop(args: CommandArgs) -> int:
    """Stop the proxy this install started, and wait until it has ended."""
    from tokenpak.cli.exit_codes import EXIT_NOT_CONFIGURED, EXIT_RUNTIME_UNAVAILABLE
    from tokenpak.core.runtime import lifecycle as _lifecycle

    pid, source = _lifecycle.read_pid()

    if pid is None:
        print("No proxy PID on record — this install has not started a proxy.")
        from tokenpak.core.runtime._proxy_port import selected_port

        flag = getattr(args, "port", None)
        explicit = flag is not None or bool(os.environ.get("TOKENPAK_PORT", "").strip())
        try:
            # --port and TOKENPAK_PORT are checked as start checks them. A
            # saved configuration that start refuses reads as the default
            # here, as before: without a PID, stop only reports on the port.
            port = selected_port(flag, strict=explicit)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return EXIT_NOT_CONFIGURED
        # Distinguish "nothing running" from "running, but not ours". Saying
        # "is the proxy running?" while something answers on the port is the
        # kind of answer that sends people in circles.
        if _lifecycle.port_in_use(port):
            print(f"   Something is listening on port {port}, but TokenPak did not start it,")
            print("   so it will not be stopped. Run `tokenpak status` to inspect it.")
        else:
            print("   Tip: run `tokenpak status` to check.")
        return 0

    def waiting(seconds: float) -> None:
        limit = f" (at most {seconds:.0f} seconds)" if seconds < float("inf") else ""
        print(f"The proxy finishes its running requests{limit}...")

    try:
        outcome = _lifecycle.stop_proxy(
            pid, Path(source), force=bool(getattr(args, "force", False)), waiting=waiting
        )
    except OSError as e:
        print(f"Error stopping proxy (PID {pid}): {e}", file=sys.stderr)
        return EXIT_RUNTIME_UNAVAILABLE
    except KeyboardInterrupt:
        print(f"\nNo longer waiting. The proxy (PID {pid}) still ends after its running requests.")
        return 130

    if outcome == "still_running":
        print(f"The proxy (PID {pid}) has not ended yet. To end it now: tokenpak stop --force")
        return 1
    _lifecycle.clear_stale_pid(pid)
    if outcome == "not_running":
        print(f"Proxy was not running (stale PID {pid} from {source} removed).")
    elif outcome == "not_ours":
        print(f"PID {pid} from {source} is now another program, not the proxy.")
        print("   It was not stopped, and the record was removed.")
    else:
        print(f"Proxy stopped (PID {pid}).")
    return 0


def cmd_restart(args: CommandArgs) -> int:
    """Return the launch result to callers, including failed restarts."""
    return _start_proxy(args, restart=True)


def cmd_logs(args: CommandArgs) -> None:
    """Show recent proxy logs."""
    from tokenpak import _paths as _p

    # Resolved across homes, and including the startup log setup captures —
    # a proxy that dies during boot writes there and nowhere else, which is
    # exactly the case a user runs `tokenpak logs` to understand.
    log_candidates = [
        c
        for c in (
            _p.resolve_existing("proxy.log"),
            _p.resolve_existing("proxy-startup.log"),
        )
        if c is not None
    ] + [Path("/tmp/tokenpak-proxy.log")]
    lines = getattr(args, "lines", 50)
    for log_path in log_candidates:
        if log_path.exists():
            try:
                all_lines = log_path.read_text(errors="replace").splitlines()
                for line in all_lines[-lines:]:
                    print(line)
                return
            except Exception as e:
                print(f"Could not read {log_path}: {e}")
                return
    print("No proxy log file found.")
    print("The proxy writes logs to ~/.tokenpak/proxy.log when running.")


# ── End Progressive Disclosure ────────────────────────────────────────────────

from ._python_spawn import python_code_command, python_module_command
from .compression.processors import get_processor
from .compression.wire import pack
from .core.registry import LEGACY_CWD_DB_PATH, Block, BlockRegistry
from .orchestration.calibration import calibrate_workers, get_recommended_workers
from .telemetry.budget_allocator import BudgetBlock, quadratic_allocate
from .telemetry.miss_detector import DEFAULT_GAPS_PATH, should_expand_retrieval
from .telemetry.tokens import cache_info, count_tokens, truncate_to_tokens
from .vault.config import _registered_vault_paths
from .vault.walker import _IndexFilter, _not_for_index, _remove_rows, walk_directory

# Batch size for SQLite transactions
BATCH_SIZE = 100


def _process_file(
    args: tuple[str, str] | tuple[str, str, bool],
) -> tuple[str, str, Block] | None:
    """
    Process a single file into a block (CPU-bound, parallelizable).

    Args: (path, file_type) or (path, file_type, no_treesitter)
    Returns: (path, content, Block) or None if skipped
    """
    if len(args) == 3:
        path, file_type, no_treesitter = args
    else:
        path, file_type = args
        no_treesitter = False
    try:
        content = Path(path).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None

    if not content.strip():
        return None

    processor = get_processor(file_type, no_treesitter=no_treesitter)
    if not processor:
        return None

    process_text = cast(Callable[[str, str], str], processor.process)
    compressed = process_text(content, path)

    block = Block(
        path=path,
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        version=1,
        file_type=file_type,
        raw_tokens=count_tokens(content),
        compressed_tokens=count_tokens(compressed),
        compressed_content=compressed,
        quality_score=1.0,
        importance=5.0,
    )
    return path, content, block


def _cmd_reindex(args: CommandArgs) -> None:
    """``tokenpak index --reindex-all`` and ``--reindex-path <path>``.

    Reads registered directories from ``~/.tokenpak/vault.yaml`` and runs the
    existing block-registry indexer against each one. Updates per-path index
    health metadata in the same vault.yaml so the doctor staleness check
    can read it.

    OSS — no license check. Schedule fields (`schedule`,
    `expected_interval_seconds`) are written by the paid surface but
    are merely passive metadata here; the OSS path always reindexes on
    demand.
    """
    from tokenpak.vault import config as vault_config

    cfg_path = vault_config.default_config_path()
    cfg = vault_config.load(cfg_path)

    targets: list[vault_config.VaultPathEntry] = []
    if getattr(args, "reindex_all", False):
        targets = list(cfg.paths)
        if not targets:
            print(
                f"No registered vault paths in {_display_text(str(cfg_path))}.\n"
                "Add one via `tokenpak vault add <path>` (paid) "
                "or edit vault.yaml directly.",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        requested_value = getattr(args, "reindex_path", None)
        requested = requested_value if isinstance(requested_value, str) else ""
        entry = cfg.find(requested)
        if entry is None:
            print(
                f"Path not registered in {_display_text(str(cfg_path))}: {_display_text(requested)}\n"
                "Register it before reindexing (`tokenpak vault add <path>` "
                "in paid, or edit vault.yaml directly).",
                file=sys.stderr,
            )
            sys.exit(2)
        targets = [entry]

    # Resolve the index registry DB path.  Honor TOKENPAK_VAULT_INDEX_PATH
    # (proxy-compatible vault directory); fall back to the parser's --db.
    index_root = vault_config.default_index_path()
    db_override = os.environ.get("TOKENPAK_VAULT_INDEX_PATH")
    if db_override:
        index_root = Path(db_override).expanduser()
        index_root.mkdir(parents=True, exist_ok=True)
        registry_db = index_root / "registry.db"
    elif getattr(args, "db", None) and args.db != ".tokenpak/registry.db":
        registry_db = Path(args.db).expanduser()
        registry_db.parent.mkdir(parents=True, exist_ok=True)
    else:
        index_root.mkdir(parents=True, exist_ok=True)
        registry_db = index_root / "registry.db"

    overall_start = time.perf_counter()
    any_failed = False

    for entry in targets:
        target_path = entry.path
        if not Path(target_path).exists():
            print(f"  ⚠ skipping (not found): {_display_text(target_path)}")
            vault_config.update_index_health(cfg, target_path, status="failed", duration_ms=0)
            any_failed = True
            continue

        print(f"Reindexing: {_display_text(target_path)}")
        # Reuse the existing _do_index path. Build a fresh argparse-like Namespace
        # so we don't mutate the caller's args.
        sub_args = argparse.Namespace(
            **{**vars(args), "directory": target_path, "db": str(registry_db)}
        )
        t0 = time.perf_counter()
        try:
            _do_index(sub_args)
            duration_ms = int((time.perf_counter() - t0) * 1000)
            files_indexed = _registry_file_count(str(registry_db))
            vault_config.update_index_health(
                cfg,
                target_path,
                status="ok",
                duration_ms=duration_ms,
                files_indexed=files_indexed,
            )
        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            vault_config.update_index_health(
                cfg,
                target_path,
                status="failed",
                duration_ms=duration_ms,
            )
            print(f"  ✖ failed: {_display_text(str(exc))}", file=sys.stderr)
            any_failed = True

    # Persist the updated health metadata.
    vault_config.save(cfg, cfg_path)

    elapsed = time.perf_counter() - overall_start
    print(
        f"\nReindex summary: {len(targets)} path(s) in {elapsed:.2f}s (index root: {_display_text(str(registry_db))})"
    )
    if any_failed:
        sys.exit(1)


def _registry_file_count(db_path: str) -> int:
    """Return the total file count from the registry DB, or 0 on error."""
    try:
        with BlockRegistry(_explicit_registry_path(db_path), read_only=True) as registry:
            return int(registry.get_stats().get("total_files", 0))
    except Exception:
        return 0


def _explicit_registry_path(db_path: str | None) -> str | None:
    """Return the file an explicit ``--db`` names, relative to the working directory.

    ``BlockRegistry`` reads the literal ``.tokenpak/registry.db`` as "use the
    default". The CLI default is ``None``, so that spelling only arrives here
    when a user typed it, and it names the project index in this directory.
    Other relative paths already open relative to the working directory.
    """
    if db_path == LEGACY_CWD_DB_PATH:
        return os.path.abspath(db_path)
    return db_path


@contextmanager
def _index_reader(db_path: str | None) -> Iterator[BlockRegistry | None]:
    """Inspect the same index as the writer without creating or upgrading it."""
    try:
        reader = BlockRegistry(_explicit_registry_path(db_path), read_only=True)
    except FileNotFoundError as exc:
        print(
            f"No index found at {_display_text(str(exc.filename))}. "
            "Run `tokenpak index <directory>` first."
        )
        yield None
        return
    except (OSError, ValueError) as exc:
        print(f"Cannot open index: {_display_text(str(exc))}", file=sys.stderr)
        raise SystemExit(1) from exc
    try:
        yield reader
    finally:
        reader.close()


_IndexResult = TypeVar("_IndexResult")


def _read_index(reader: BlockRegistry, read: Callable[[], _IndexResult]) -> _IndexResult:
    """Run one registry read and report a damaged, busy or unreachable index.

    Only the registry call is guarded, so errors from other inputs, such as the
    miss history, keep their own messages instead of blaming ``--db``. A row of
    the wrong type or shape surfaces as TypeError, LookupError or AttributeError.
    """
    import sqlite3

    try:
        return read()
    except (sqlite3.Error, OSError, ValueError, TypeError, LookupError, AttributeError) as exc:
        print(
            f"Cannot read index at {_display_text(str(reader.db_path))}: "
            f"{_display_text(str(exc))}. Check --db and try again.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def cmd_index(args: CommandArgs) -> None:
    """Index a directory with parallel processing and batch transactions."""
    # --reindex-all / --reindex-path: OSS reindex flags driven by ~/.tokenpak/vault.yaml.
    if getattr(args, "reindex_all", False) or getattr(args, "reindex_path", None):
        _cmd_reindex(args)
        return

    # --status mode: show stats from BlockRegistry
    if getattr(args, "status", False):
        with _index_reader(getattr(args, "db", None)) as reader:
            if reader is None:
                return
            db_path = reader.db_path
            stats = _read_index(reader, reader.get_stats)
        total = stats.get("total_files", 0)
        sep = "-" * 40
        print("Vault Index Status")
        print(sep)
        print(f"  Database:            {_display_text(str(db_path))}")
        print(f"  Total indexed files: {total}")
        if total == 0:
            print("  No files indexed yet. Run `tokenpak index <path>`.")
        else:
            by_type = stats.get("by_type", {})
            if by_type:
                print()
                print("  By type:")
                for ftype, info in sorted(by_type.items()):
                    if isinstance(info, dict):
                        print(f"    {ftype:<10} {info.get('files', 0):>6} files")
                    else:
                        print(f"    {ftype:<10} {info:>6} files")
            raw = stats.get("total_raw_tokens", 0)
            compressed = stats.get("total_compressed_tokens", 0)
            ratio = stats.get("compression_ratio", 0)
            print()
            print(f"  Tokens raw:          {raw:,}")
            print(f"  Tokens compressed:   {compressed:,}")
            if ratio:
                print(f"  Compression ratio:   {ratio:.2f}x")
        return

    if not args.directory:
        print("error: directory is required when --status is not set", file=sys.stderr)
        print("Usage: tokenpak index <directory> [--recursive] [--status]", file=sys.stderr)
        sys.exit(1)

    # --watch mode: initial index then watch for changes
    if getattr(args, "watch", False):
        from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

        # Run initial full index first
        _do_index(args)
        # Then start watcher
        config = WatcherConfig(
            watch_paths=[args.directory],
            debounce_ms=getattr(args, "debounce", 500),
            db_path=_explicit_registry_path(args.db),
        )
        watcher = VaultWatcher(config)
        watcher.start(blocking=True)
        return
    if not args.directory:
        print("error: directory is required when --status is not set")
        return
    _do_index(args)


def _do_index(args: CommandArgs) -> None:
    """Core index logic (used by cmd_index and watch mode)."""
    with BlockRegistry(_explicit_registry_path(args.db)) as registry:
        _index_files(args, registry)


def _index_files(args: CommandArgs, registry: BlockRegistry) -> None:
    files = list(walk_directory(args.directory))
    must_go = _not_for_index(
        [_IndexFilter(args.directory, skip_dirs=None)],
        [_IndexFilter(path) for path in _registered_vault_paths()],
    )
    removed = _remove_rows(registry, must_go)

    start_time = time.perf_counter()
    processed = 0
    skipped = 0
    unchanged = 0

    workers = getattr(args, "workers", 1) or 1

    if getattr(args, "recalibrate", False):
        calibration = calibrate_workers(
            args.directory,
            max_workers=getattr(args, "max_workers", 8),
            rounds=getattr(args, "calibration_rounds", 2),
        )
        if "error" in calibration:
            print(f"Calibration skipped: {calibration['error']}")
        else:
            print(
                f"Calibration complete: best_workers={calibration['best_workers']} on {calibration['sample_files']} files"
            )

    if getattr(args, "auto_workers", False):
        workers = get_recommended_workers(
            default_workers=max(1, workers), max_workers=getattr(args, "max_workers", 8)
        )
        print(f"Auto workers selected: {workers}")

    no_treesitter = getattr(args, "no_treesitter", False)

    if workers > 1:
        # Parallel processing path
        print(f"Indexing with {workers} workers...")

        # Phase 1: Parallel file processing (CPU-bound)
        file_args = [(path, file_type, no_treesitter) for path, file_type, _ in files]
        results: list[tuple[str, str, Block]] = []

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(_process_file, fa): fa for fa in file_args}
            for future in as_completed(futures):
                file_result = future.result()
                if file_result:
                    results.append(file_result)
                else:
                    skipped += 1

        # Phase 2: Serial DB writes (I/O-bound, needs locking)
        with registry.batch_transaction() as conn:
            batch_count = 0
            for path, content, block in results:
                if not registry.has_changed(path, content):
                    unchanged += 1
                    continue

                registry.add_block_batch(block, conn)
                processed += 1
                batch_count += 1

                if batch_count >= BATCH_SIZE:
                    conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                    batch_count = 0
    else:
        # Single-threaded path (original behavior)
        with registry.batch_transaction() as conn:
            batch_count = 0

            for path, file_type, _ in files:
                try:
                    content = Path(path).read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    skipped += 1
                    continue

                if not content.strip():
                    skipped += 1
                    continue

                if not registry.has_changed(path, content):
                    unchanged += 1
                    continue

                processor = get_processor(file_type, no_treesitter=no_treesitter)
                if not processor:
                    skipped += 1
                    continue

                process_text = cast(Callable[[str, str], str], processor.process)
                compressed = process_text(content, path)

                block = Block(
                    path=path,
                    content_hash=hashlib.sha256(content.encode()).hexdigest(),
                    version=1,
                    file_type=file_type,
                    raw_tokens=count_tokens(content),
                    compressed_tokens=count_tokens(compressed),
                    compressed_content=compressed,
                    quality_score=1.0,
                    importance=5.0,
                )
                registry.add_block_batch(block, conn)
                processed += 1
                batch_count += 1

                if batch_count >= BATCH_SIZE:
                    conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                    batch_count = 0

    elapsed = time.perf_counter() - start_time
    stats = registry.get_stats()

    print(
        f"Indexed: {processed} files in {elapsed:.2f}s ({processed / max(elapsed, 0.001):.1f} files/sec)"
    )
    print(f"Skipped: {skipped} | Unchanged: {unchanged}")
    if removed:
        print(f"Removed from the index: {removed} (deleted, ignored or with secrets)")
    typed_cache_info = cast(Callable[[], object], cache_info)
    print(f"Token cache: {typed_cache_info()}")
    print(json.dumps(stats, indent=2))


def cmd_search(args: CommandArgs) -> None:
    """Search indexed content."""
    if args.budget < 1 or args.top_k < 1:
        print("Both --budget and --top-k must be positive.", file=sys.stderr)
        raise SystemExit(2)
    with _index_reader(getattr(args, "db", None)) as reader:
        if reader is None:
            return

        # Retrieval expansion: if query overlaps with a prior miss, double top_k
        top_k = args.top_k
        gaps_path = getattr(args, "gaps", DEFAULT_GAPS_PATH)
        if should_expand_retrieval(args.query, gaps_path=gaps_path):
            top_k = top_k * 2
            print(f"[miss-detector] expanded due to prior miss: top_k={top_k}", flush=True)

        matches = _read_index(reader, lambda: reader.search(args.query, top_k=top_k))
    if not matches:
        print("No matches found.")
        return

    budget_blocks = []
    type_weights = {"text": 0.8, "code": 0.7, "data": 0.6, "pdf": 0.7}

    for m in matches:
        budget_blocks.append(
            BudgetBlock(
                ref=f"{m.path}#v{m.version}",
                relevance_score=0.8,
                recency_score=0.6,
                quality_score=m.quality_score,
                type_weight=type_weights.get(m.file_type, 0.5),
            )
        )

    alloc = quadratic_allocate(budget_blocks, args.budget)

    wire_blocks = []
    remaining = args.budget
    for m in matches:
        ref = f"{m.path}#v{m.version}"
        max_tokens = max(0, min(remaining, alloc.get(ref, 0)))
        # A match on the file name alone has no content and costs no tokens, so keep
        # its reference even when the budget is spent.
        if max_tokens <= 0 and m.compressed_content:
            continue
        content, token_count = truncate_to_tokens(m.compressed_content, max_tokens)
        remaining -= token_count
        wire_blocks.append(
            {
                "ref": ref,
                "type": m.file_type,
                "quality": m.quality_score,
                "tokens": token_count,
                "content": content,
            }
        )

    if getattr(args, "inject_refs", False):
        from .compression.compiler import compile_with_refs

        output = compile_with_refs(wire_blocks, args.query, args.budget)
    else:
        output = pack(wire_blocks, args.budget, {"query": args.query})
    print(_display_text(output))


def cmd_stats(args: CommandArgs) -> int:
    """Show live proxy statistics or the latest local receipts."""
    from tokenpak.cli.commands.stats import run_stats

    return run_stats(args, _get_monitor_db_path)


def cmd_models(args: CommandArgs) -> int:
    """Show per-model usage and efficiency on the same basis as local receipts."""
    from tokenpak.cli.commands.models import run_models

    return run_models(args, _get_monitor_db_path())


def _apply_safe_mode_defaults() -> None:
    """Apply the legacy ``--safe`` compatibility settings atomically."""
    import os as _os

    # TOKENPAK_COMPACT is a no-op compatibility value; the threshold remains
    # available to explicit legacy helper callers. Neither controls body
    # compaction in the default HTTP proxy path.
    _os.environ["TOKENPAK_COMPACT"] = "0"
    _os.environ["TOKENPAK_COMPACT_THRESHOLD_TOKENS"] = "4500"
    _os.environ["TOKENPAK_BUDGET_CONTROLLER"] = "0"  # disable budget controller
    # TOKENPAK_VALIDATION_GATE: already True in both old and new defaults, no change


def _maybe_show_compression_notice(safe: bool) -> None:
    """Compatibility no-op: the default HTTP path does not compact bodies."""
    _ = safe


def _checked_port(value: object, source: str) -> int:
    """Reject invalid selections before writing a config or probing a port."""
    from tokenpak.core.runtime._proxy_port import checked_port

    return checked_port(value, source)


def _resolve_serve_port(flag_port: int | None) -> int:
    """Use the same listener for start, restart, serve, stop and every reader.

    Raises ``ValueError`` for an invalid ``--port``, ``TOKENPAK_PORT`` or
    saved port, and for a saved configuration that cannot be read.
    """
    from tokenpak.core.runtime._proxy_port import selected_port

    return selected_port(flag_port, strict=True)


def _print_config_problems() -> None:
    """Name each setting and variable that the proxy will not use as it is."""
    from tokenpak.config.check import check_file, check_variables
    from tokenpak.core.config_loader import config_read_path

    path = config_read_path()
    for title, check in (
        (str(path), lambda: check_file(path)),
        ("Variables", lambda: check_variables(os.environ, names=False)),
    ):
        try:
            problems = check()
        except Exception:  # The start itself names a file that it cannot use.
            continue
        if problems:
            print(_display_text(f"⚠ {title}:"), file=sys.stderr)
        for problem in problems:
            print(_display_text(f"  ⚠ {problem}"), file=sys.stderr)


def cmd_serve(args: CommandArgs) -> int | None:
    """Start monitoring proxy or telemetry server (if available)."""
    # Resolve the port before anything else touches it: --port flag >
    # TOKENPAK_PORT env > config `port` > 8766. `p_serve`'s --port default is
    # None (not a literal 8766) specifically so this resolution can tell "no
    # flag was passed" from "the flag was 8766" — see _resolve_serve_port.
    try:
        args.port = _resolve_serve_port(getattr(args, "port", None))
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    # Apply one-invocation proxy settings before importing any proxy module.
    # Proxy profile presets are evaluated at import time, while the stats
    # footer reads its environment override per request.  Leaving either flag
    # unset preserves the existing environment/config/default resolution.
    profile = getattr(args, "profile", None)
    if profile is not None:
        os.environ["TOKENPAK_PROFILE"] = profile
    if getattr(args, "stats_footer", False):
        os.environ["TOKENPAK_STATS_FOOTER"] = "1"

    # --safe: apply legacy compatibility settings before proxy imports.
    if getattr(args, "safe", False):
        _apply_safe_mode_defaults()

    # Retained as an internal compatibility seam; it intentionally emits nothing.
    _maybe_show_compression_notice(safe=getattr(args, "safe", False))

    if getattr(args, "telemetry", False):
        import uvicorn

        from .telemetry.server import create_app

        str(_paths_mod().write_home() / "data" / "session.jsonl")
        app = create_app()
        # Phase 5A: register ingest router
        try:
            from tokenpak.vault.ingest.api import router as ingest_router

            app.include_router(ingest_router)
        except Exception as _ingest_err:
            print(f"[warn] Ingest router not loaded: {_ingest_err}")
        workers = getattr(args, "workers", 1)
        print(f"Starting TokenPak telemetry server on port {args.port} (workers={workers})")
        uvicorn.run(app, host="127.0.0.1", port=args.port, workers=workers)
        return None
    if getattr(args, "ingest", False):
        import uvicorn

        from tokenpak.vault.ingest.api import create_ingest_app

        app = create_ingest_app()
        port = args.port
        print(f"TokenPak Ingest API — http://127.0.0.1:{port}")
        print("  POST /ingest")
        print("  POST /ingest/batch")
        print("  GET  /health")
        uvicorn.run(app, host="127.0.0.1", port=port)
        return None
    # Multi-worker mode: route to ingest API via uvicorn (proxy doesn't support workers)
    workers = getattr(args, "workers", 1) or 1
    if workers > 1:
        # The workers are new Python programs in the current folder, which can be any project.
        os.environ["PYTHONSAFEPATH"] = "1"
        import uvicorn

        from tokenpak.vault.ingest.api import create_ingest_app

        port = args.port
        print(f"TokenPak Ingest API — http://127.0.0.1:{port}")
        print(f"  Workers: {workers}")
        print("  POST /ingest")
        print("  POST /ingest/batch")
        print("  GET  /health")
        uvicorn.run(
            "tokenpak.vault.ingest.api:create_ingest_app",
            host="127.0.0.1",
            port=port,
            workers=workers,
            factory=True,
        )
        return None
    # Default (single-worker): start the TokenPak proxy server
    shutdown_timeout = getattr(args, "shutdown_timeout", None)
    try:
        from tokenpak.proxy.server import _limit_exit_time, _owns_process, start_proxy

        start_proxy(
            host=os.environ.get("TOKENPAK_BIND_ADDRESS") or "127.0.0.1",
            port=args.port,
            blocking=True,
            shutdown_timeout=shutdown_timeout,
        )
        if _owns_process():
            atexit.register(_limit_exit_time)  # It runs first of the exit handlers.
    except Exception as e:
        print(f"Serve mode unavailable: {e}")
        print("Run the existing proxy directly if needed.")
    return None


def cmd_benchmark(args: CommandArgs) -> None:
    """Run compression benchmark (default) or latency benchmark (--latency)."""
    file_arg = getattr(args, "file", None)
    use_samples = getattr(args, "samples", False)
    as_json = getattr(args, "json", False)
    latency_mode = getattr(args, "latency", False)

    if latency_mode:
        # Legacy latency benchmark — requires a directory
        directory = getattr(args, "directory", None) or "."
        from .orchestration.benchmark import run_benchmark

        run_benchmark(directory, args.iterations, compare=args.compare)
    else:
        # Compression benchmark (new default)
        from .orchestration.benchmark import run_compression_benchmark

        run_compression_benchmark(file=file_arg, use_samples=use_samples, as_json=as_json)


def cmd_calibrate(args: CommandArgs) -> None:
    """Run static worker calibration and save host profile."""
    result = calibrate_workers(args.directory, max_workers=args.max_workers, rounds=args.rounds)
    print(json.dumps(result, indent=2))


class Colors:
    """ANSI color codes."""

    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    RESET = "\033[0m"

    @staticmethod
    def ok(text: str) -> str:
        return f"{Colors.GREEN}✅{Colors.RESET}  {text}"

    @staticmethod
    def warn(text: str) -> str:
        return f"{Colors.YELLOW}⚠️{Colors.RESET}   {text}"

    @staticmethod
    def fail(text: str) -> str:
        return f"{Colors.RED}❌{Colors.RESET}  {text}"


def _report_error(section: str, message: str, as_json: bool, code: int | None = None) -> int:
    from tokenpak.cli.exit_codes import EXIT_FAILURE

    if as_json:
        print(json.dumps({"section": section, "error": message}))
    else:
        print(message, file=sys.stderr)
    return code if code is not None else EXIT_FAILURE


def _report_text(text: str) -> None:
    """Keep local reports legible on legacy Windows terminals."""
    try:
        print(text)
    except UnicodeEncodeError:
        text = text.translate(
            str.maketrans({"─": "-", "↑": "+", "↓": "-", "→": "=", "⚠": "!", "️": ""})
        )
        codec = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(codec, errors="backslashreplace").decode(codec))


def cmd_requests(args: CommandArgs) -> int | None:
    """Live request explorer: tail or show a request by id."""
    try:
        return _request_report(args)
    except OSError:
        return _report_error(
            "requests", "Cannot read the local request ledger.", getattr(args, "as_json", False)
        )


def _format_saved_cost(value: float | int, places: int) -> str:
    # The float format would round or overflow on a very large integer.
    if isinstance(value, int):
        return f"${value}." + "0" * places
    return f"${value:.{places}f}"


def _request_report(args: CommandArgs) -> int | None:
    import json as _json
    import time as _time

    from tokenpak.cli.exit_codes import EXIT_NO_DATA, EXIT_USAGE
    from tokenpak.cli.request_explorer import (
        REQUESTS_PATH,
        age_label,
        cache_pct,
        get_request_by_id,
        load_requests,
        request_metadata,
        status_label,
        to_view,
    )

    action = getattr(args, "requests_cmd", None) or getattr(args, "action", None)
    request_id = str(getattr(args, "request_id", None) or "")

    if action and action not in ("tail", "show"):
        # Allow `tokenpak requests <id>`
        request_id = action
        action = "show"

    if action is None:
        action = "show" if request_id else "tail"

    as_json = getattr(args, "as_json", False)
    limit = getattr(args, "limit", 10)
    if limit < 1:
        return _report_error("requests", "Use a positive request limit.", as_json, EXIT_USAGE)
    if action == "show" and not request_id:
        return _report_error(
            "requests", "Provide a request id (e.g. tokenpak requests <id>).", as_json, EXIT_USAGE
        )

    if as_json:
        if action == "show":
            found = get_request_by_id(request_id)
            if found is None:
                return _report_error(
                    "requests", "Request not found in the local ledger.", True, EXIT_NO_DATA
                )
            selected = [found]
        else:
            selected = load_requests(limit=limit)
        print(
            _json.dumps(
                {
                    "section": "requests",
                    "source": "requests.jsonl",
                    "available": REQUESTS_PATH.exists(),
                    "count": len(selected),
                    "rows": [request_metadata(row) for row in selected],
                },
                allow_nan=False,
            )
        )
        return None

    if action == "tail":
        follow = not getattr(args, "once", False)

        if not REQUESTS_PATH.exists():
            _report_text("No requests.jsonl ledger found. Try 'tokenpak last' for a proxy receipt.")
            return None

        def _print_rows(rows: Sequence[dict[str, Any]], with_header: bool = False) -> None:
            header = (
                "ID         Model              Input    Output   Cache%  Saved $  Status     Age"
            )
            if with_header:
                print(header)
                _report_text("─" * len(header))
            for row in rows:
                view = to_view(row)
                cache = f"{cache_pct(view):>5.0f}%"
                saved = _format_saved_cost(view.saved_cost, 2 if view.saved_cost >= 0.01 else 4)
                _report_text(
                    f"{view.request_id[:8]:<10} {view.model:<17} {view.input_tokens:>6}  {view.output_tokens:>6}  {cache:>6}  {saved:>7}  {status_label(view):<8} {age_label(view.timestamp):>4}"
                )

        rows = load_requests(limit=limit)
        _print_rows(rows, with_header=True)

        if not follow:
            return None

        # Follow new entries
        with REQUESTS_PATH.open("r", encoding="utf-8-sig", errors="replace") as f:
            f.seek(0, 2)
            try:
                partial = ""
                while True:
                    line = f.readline()
                    if not line:
                        _time.sleep(0.5)
                        continue
                    if not line.endswith("\n"):
                        partial += line
                        continue
                    line = (partial + line).strip()
                    partial = ""
                    if not line:
                        continue
                    try:
                        row = _json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(row, dict):
                        _print_rows([row], with_header=False)
            except KeyboardInterrupt:
                return None

    # default: show single request
    row = get_request_by_id(request_id)
    if not row:
        _report_text(f"Request '{request_id}' not found.")
        return None

    view = to_view(row)
    _report_text(f"Request ID: {view.request_id}")
    _report_text("─" * 45)
    _report_text(f"Model:     {view.model}")
    print(f"Status:    {status_label(view)}")
    print(f"Age:       {age_label(view.timestamp)}")
    if view.session_id:
        _report_text(f"Session:   {view.session_id}")

    print("\nTokens:")
    print(f"  Input:   {view.input_tokens:,}")
    print(f"  Output:  {view.output_tokens:,}")
    if view.cache_read:
        print(f"  Cache:   {view.cache_read:,} (read)")
    print(f"  Saved:   {_format_saved_cost(view.saved_cost, 4)}")
    return None


def cmd_aggregate(args: CommandArgs) -> None:
    """Aggregate request ledger across machines."""
    import json as _json

    from tokenpak.cli.aggregate import (
        aggregate_records,
        default_machine_name,
        load_requests,
        parse_since,
        render_table,
    )

    since_raw = getattr(args, "since", None)
    since_dt = parse_since(since_raw)
    machine = default_machine_name()
    rows, totals = aggregate_records(load_requests(since=since_dt), machine)

    if getattr(args, "as_json", False):
        payload = {
            "machine": machine,
            "since": since_raw,
            "summary": totals,
            "rows": [r.__dict__ for r in rows],
        }
        print(_json.dumps(payload, indent=2))
        return

    print(render_table(rows, totals))


def cmd_attribution(args: CommandArgs) -> None:
    """View savings breakdown by agent/skill/model."""
    import json as _json

    from tokenpak.telemetry.attribution import AttributionTracker, format_attribution

    tracker = AttributionTracker()
    tracker.load()
    days = getattr(args, "days", 7)

    if getattr(args, "as_json", False):
        import time

        since = time.time() - (days * 86400)
        data = {
            "by_source": tracker.rollup_by_source(since=since),
            "by_model": tracker.rollup_by_model(since=since),
            "leakage_pct": tracker.leakage_pct(since=since),
        }
        print(_json.dumps(data, indent=2))
        return

    print(format_attribution(tracker, days=days))


def cmd_timeline(args: CommandArgs) -> None:
    """View savings trend over 7/30 days."""
    import json as _json

    from tokenpak.telemetry.timeline import format_timeline, get_timeline

    days = getattr(args, "days", 7)
    entries = get_timeline(days=days)

    if getattr(args, "as_json", False):
        print(_json.dumps(entries, indent=2))
        return

    show_chart = getattr(args, "chart", False)
    print(format_timeline(entries, show_chart=show_chart))


def cmd_explain(args: CommandArgs) -> None:
    """Explain what a named workflow profile sets."""
    # Single source of truth for profile presets is the proxy config layer.
    # Imported lazily to avoid an import cycle at module load time.
    from tokenpak.proxy.config import _PROFILE_PRESETS, ACTIVE_PROFILE

    profile = getattr(args, "profile", None)

    if profile and profile not in _PROFILE_PRESETS:
        print(f"❌ Unknown profile: '{profile}'")
        print(f"   Valid profiles: {', '.join(_PROFILE_PRESETS)}")
        return

    profiles_to_show = [profile] if profile else list(_PROFILE_PRESETS)

    for name in profiles_to_show:
        flags = _PROFILE_PRESETS[name]
        print(f"\n🎛️  Profile: {name}")
        print("─" * 40)
        for key, value in flags.items():
            print(f"  {key:<40} = {value}")

    if not profile:
        print(f"\nActive profile: {ACTIVE_PROFILE}")
        print("\nTip: Set with `tokenpak setup` or TOKENPAK_PROFILE=<name>")


def _display_text(text: str) -> str:
    """Adapt human-readable output to the current terminal."""
    from tokenpak.cli._ui import console_text

    return console_text(text)


def cmd_preview(args: CommandArgs) -> int | None:
    """Preview compression of input text without sending it (token counts are estimates)."""
    import sys
    from pathlib import Path

    from tokenpak.cli.exit_codes import EXIT_FAILURE

    def _bail(*lines: str) -> int:
        """Refuse the input, honouring the --json contract.

        --json is a machine-readable contract: it emits JSON on *every* path,
        including failures, so a caller parsing stdout never hits prose. The
        input guards below originally printed prose and returned before the
        --json branch, which broke that for `preview --json <path>`.
        """
        if getattr(args, "json", False):
            # Build the contract object rather than hand-rolling a dict. The
            # invariant is that a non-MEASURED state carries **null** numerics,
            # never 0 — `PreviewResult.validate()` raises on zeros, and
            # test_cli_preview_json_nulls_are_not_zeros asserts it. Hand-rolling
            # produced a second, incompatible shape under the same
            # `state: "error"` label, so a consumer branching on
            # `saved_tokens is None` read a refusal as "measured, saved nothing".
            from tokenpak.services.preview import PreviewResult, PreviewState

            _err = PreviewResult(
                state=PreviewState.ERROR,
                reason=" ".join(line.strip() for line in lines),
            )
            _err.validate()
            print(json.dumps(_err.to_json(), indent=2))
        else:
            for line in lines:
                print(_display_text(line))
        return EXIT_FAILURE

    from tokenpak.cli._prompt_input import read_prompt

    # Get input text
    if args.file:
        src = Path(args.file)
        if not src.is_file():
            return _bail(
                f"✗ No such file: {args.file}",
                '  Check the path, or pass text directly: tokenpak preview "<text>"',
            )
        try:
            text = read_prompt(src)
        except (OSError, UnicodeError) as exc:
            return _bail(f"✗ Could not read {args.file}: {exc}")
        # A .json/.jsonl file that does not parse would otherwise be compressed
        # as raw prose and reported as a confident, meaningless number. Refuse
        # instead: a silent wrong answer is worse than an error.
        suffix = src.suffix.lower()
        if suffix in (".json", ".jsonl"):
            import json as _json

            try:
                if suffix == ".json":
                    _json.loads(text)
                else:
                    for lineno, line in enumerate(text.split("\n"), 1):
                        if line.strip():
                            _json.loads(line)
            except (ValueError, RecursionError) as exc:
                return _bail(
                    f"✗ {args.file} is not valid {suffix.lstrip('.').upper()}: {exc}",
                    f"  Fix the file, or pipe it as plain text: cat {args.file} | tokenpak preview",
                )
    elif args.input:
        text = args.input
        # The positional argument is literal TEXT. Passing a filename — the most
        # natural first move, since the menu advertises a dry-run preview —
        # would otherwise compress the *path string* and report ~0% savings with
        # no hint anything was wrong. Catch that specific mistake.
        stripped = text.strip()
        if len(stripped) < 4096 and "\n" not in stripped:
            try:
                looks_like_file = Path(stripped).is_file()
            except OSError:
                looks_like_file = False
            if looks_like_file:
                return _bail(
                    "✗ That is a file path, but this argument takes literal text.",
                    f"  Did you mean:  tokenpak preview --file {stripped}",
                )
    else:
        # Read from stdin
        try:
            text = read_prompt()
        except (OSError, UnicodeError) as exc:
            return _bail(f"Could not read stdin: {exc}")

    # Measured, not simulated. Every number below comes from running the real
    # compression pipeline and is contract-checked before display; see
    # tokenpak/services/preview.py for the invariants.
    from tokenpak.services.preview import PreviewState, run_preview

    input_source = args.file if args.file else ("argv" if args.input else "stdin")
    result = run_preview(text, input_source=input_source)

    # --json is a machine-readable contract: it emits JSON on every path,
    # including failures. A caller parsing stdout must never hit prose.
    # One code per state, from the documented table. These all exited 1, so a
    # caller could not tell "you gave me nothing to measure" from "the
    # compressor failed" — and the --json body already said `no_data` while
    # the exit code said generic-failure.
    from tokenpak.cli.exit_codes import (
        EXIT_NO_DATA,
        EXIT_RUNTIME_UNAVAILABLE,
    )

    _state_exit = {
        PreviewState.NO_DATA: EXIT_NO_DATA,
        PreviewState.UNAVAILABLE: EXIT_RUNTIME_UNAVAILABLE,
        PreviewState.ERROR: EXIT_FAILURE,
    }

    if args.json:
        print(json.dumps(result.to_json(), indent=2))
        if result.state is not PreviewState.MEASURED:
            sys.exit(_state_exit[result.state])
        return None

    if result.state is not PreviewState.MEASURED:
        # No fabricated fallback: say what happened and exit non-zero.
        label = {
            PreviewState.NO_DATA: "Nothing to preview",
            PreviewState.UNAVAILABLE: "Preview unavailable",
            PreviewState.ERROR: "Preview failed",
        }[result.state]
        print(_display_text(f"{label}: {result.reason}"))
        if result.state is PreviewState.NO_DATA:
            print("Usage: tokenpak preview <text> [--file FILE] [--json|--raw|--verbose]")
        sys.exit(_state_exit[result.state])

    inp = result.input_tokens or 0
    out = result.output_tokens or 0
    saved = result.saved_tokens or 0
    ratio = result.compression_ratio or 0.0
    prov = result.provenance

    if args.raw:
        print(f"Input:     {inp:,} tokens")
        print(f"Output:    {out:,} tokens")
        print(f"Saved:     {saved:,} tokens ({ratio * 100:.1f}%)")
        verdict = "yes" if result.applied else "no (the input would not become smaller)"
        print(f"Applied:   {verdict}")
        print()
        print("Blocks:")
        for block in result.blocks:
            state = f"retained, now {block.final_chars}" if block.retained else "removed"
            print(f"  - {block.block_id} [{block.segment_type}]: {block.raw_chars} chars ({state})")
    else:
        # Pretty format (default)
        mode = resolve_mode(args)
        fmt = OutputFormatter("Preview", mode=mode)
        print(fmt.header())
        print()

        print(f"  Input:          {inp:,} tokens")
        print(_display_text(f"  → Compressed:   {out:,} tokens"))
        print(f"  Savings:        {saved:,} tokens ({ratio * 100:.1f}% reduction)")
        chars = sum(block.raw_chars for block in result.blocks)
        if chars - 4 * inp > max(100, chars // 20):  # Less comes from rounding.
            print(f"  Not counted:    other parts and rounding (~{chars - 4 * inp:,} characters)")
        if not result.applied:
            print(_display_text("  Applied:        no — the original is retained unchanged."))
            if prov and prov.input_kind == "single_turn":
                # Do not let a 0% single-turn preview read as "TokenPak does
                # not work". State honestly where the savings actually come from.
                print()
                print("  This input is a single turn. TokenPak's savings come from")
                print("  redundancy repeated across conversation turns, so there is")
                print("  little for it to remove here. To measure your own savings,")
                print("  preview a conversation export (a JSON array of messages,")
                print(_display_text("  a provider request body, or JSONL — one message per line)."))
        print()

        retained = [b for b in result.blocks if b.retained]
        removed = [b for b in result.blocks if not b.retained]
        if retained:
            print(f"  Retained blocks ({len(retained)}):")
            for block in retained:
                now = f" → {block.final_chars:,}" if block.final_chars != block.raw_chars else ""
                print(
                    _display_text(
                        f"    • {block.segment_type:<20} {block.raw_chars:>6,} chars{now}"
                    )
                )
            print()
        if removed:
            print(f"  Removed blocks ({len(removed)}):")
            for block in removed:
                print(_display_text(f"    • {block.segment_type:<20} {block.raw_chars:>6,} chars"))
            print()
        if not result.blocks:
            print("  Blocks:         pipeline identified no separable segments")
            print()

        print(f"  Mode: {prov.mode if prov else 'unknown'} | Duration: {result.duration_ms:.1f}ms")

        if args.verbose and prov:
            print()
            print("  Measurement provenance:")
            print(
                _display_text(
                    f"    Input          {prov.input_source} ({prov.input_bytes:,} bytes)"
                )
            )
            print(f"    Input SHA-256  {prov.input_sha256}")
            print(f"    Tokenizer      {prov.tokenizer}")
            print(f"    Stages run     {', '.join(prov.stages_run) or '(none)'}")
            print(f"    TokenPak       v{prov.tokenpak_version}")

    return None


def cmd_dashboard(args: CommandArgs) -> int | None:
    """Real-time TokenPak health dashboard or public web dashboard URL."""
    import webbrowser

    from .telemetry.token_manager import _token_file, load_or_create_token, regenerate_token

    if getattr(args, "dashboard_action", None) in {"connect", "disconnect"}:
        from .cli.commands.dashboard_tunnel import cmd_dashboard_tunnel

        return cmd_dashboard_tunnel(args)

    new = getattr(args, "new_token", False)
    show, public = getattr(args, "show_token", False), getattr(args, "public", False)
    if new or show or public:
        try:
            token = regenerate_token() if new else load_or_create_token()
        except (OSError, ValueError) as e:
            print(f"Error: {_token_file()}: {e}", file=sys.stderr)
            return 1

    # --new-token: regenerate token
    if new:
        print(f"Token regenerated: {token}")
        print("Old token is now invalid.")
        return None

    # --show-token: display current token
    if show:
        print(f"Dashboard token: {token}")
        print(f"File: {_token_file()}")
        return None

    # --public: the address for other computers, and the token. The token is never a part
    # of an address, because browsers and log files keep addresses.
    if public:
        from tokenpak.core.runtime._proxy_port import selected_port

        port = selected_port(strict=False)
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "localhost"
        print("\n✅ TokenPak Dashboard (Advanced Public Mode)")
        print("─────────────────────────────────")
        print(f"URL:   http://{ip}:{port}/dashboard")
        print(f"Token: {token}")
        print("\n⚠️  Give the token only to trusted users, and never as a part of an address.")
        print("Default remote access: tokenpak dashboard connect <host>")
        print("Regenerate token: tokenpak dashboard --new-token\n")
        webbrowser.open(f"http://127.0.0.1:{port}/dashboard")
        return None

    # Default: TUI dashboard

    from .cli.commands.dashboard import run_dashboard

    run_dashboard(
        fleet=getattr(args, "fleet", False),
        json_export=getattr(args, "json_export", False),
        layout=getattr(args, "layout", "home"),
    )
    return None


def cmd_doctor(args: CommandArgs) -> None:
    """Run comprehensive diagnostics on TokenPak installation."""
    if getattr(args, "conformance", False):
        # Fast path — TPK self-conformance only. Mirrors `tokenpak tip
        # conformance` so existing operators who learned the v1.3.7
        # ``doctor --conformance`` flag get the same surface back.
        from .cli.commands.tip import cmd_tip_conformance

        a = argparse.Namespace(json=bool(getattr(args, "json_output", False)))
        sys.exit(cmd_tip_conformance(a))
    if getattr(args, "fleet", False):
        from .cli.commands.doctor import run_fleet_doctor

        rc = run_fleet_doctor(
            fix=getattr(args, "fix", False), deploy=getattr(args, "deploy", False)
        )
        sys.exit(rc)
    from .cli.commands.doctor import run_doctor

    rc = run_doctor(
        fix=getattr(args, "fix", False),
        output_json=getattr(args, "json_output", False) is True,
        verbose=getattr(args, "verbose", False),
        claude_code=getattr(args, "claude_code", False),
        lifecycle=getattr(args, "lifecycle", False),
    )
    # rc: 0=all pass/warnings only, 2=errors  (1 mapped to 0 for CLI compat)
    # Translate: 0/1→no exit, 2→exit(1) to preserve legacy callers expecting exit(1) on fail
    if rc == 2:
        sys.exit(1)


def cmd_diagnose(args: CommandArgs) -> None:
    """Run health check, vault index integrity, cache stats, and proxy status."""
    from .cli.cli_diagnose import cmd_diagnose as _run_diagnose

    _run_diagnose(args)


#: What each companion wrapper launches, and the binary it needs on PATH.
_COMPANION_CLIENTS = {
    "claude": ("Claude Code", "claude"),
    "codex": ("Codex", "codex"),
    "gemini": ("Antigravity / Gemini CLI", "agy | gemini"),
}

#: TokenPak-owned flags per wrapper. Everything else is passed through
#: verbatim to the client, which is why `--help` had to be intercepted.
_COMPANION_WRAPPER_FLAGS = {
    "claude": [("--budget USD", "Daily companion spend ceiling")],
    "codex": [
        ("--budget USD", "Daily companion spend ceiling"),
        ("--install-only", "Provision companion state and exit without launching"),
        ("--receipt-out PATH", "Write an accounting receipt to PATH"),
        ("--run-id ID", "Correlation id recorded on the receipt"),
        ("--receipt-only", "Emit the receipt without launching"),
    ],
    "gemini": [
        (
            "--client NAME",
            "Target client: auto (default: agy then gemini), antigravity/agy, gemini/gemini-cli",
        ),
        ("--budget USD", "Daily companion spend ceiling"),
        ("--install-only", "Provision companion state and exit without launching"),
    ],
}


def _wants_wrapper_help(tail: list[str]) -> bool:
    """Whether *tail* is asking for the wrapper's own help.

    Only when help is the first token: `tokenpak codex --help` is a question
    about TokenPak, while `tokenpak codex exec foo --help` is a question the
    client should answer. Anything after `--` is the client's business.
    """
    return bool(tail) and tail[0] in ("-h", "--help")


def _print_companion_wrapper_help(name: str) -> None:
    """Print TokenPak's own help for a companion wrapper. Creates nothing."""
    label, binary = _COMPANION_CLIENTS[name]
    print(f"tokenpak {name} — launch {label} with the TokenPak companion active")
    print()
    print(f"Usage: tokenpak {name} [tokenpak flags] [{binary} arguments ...]")
    print()
    print(f"Arguments TokenPak does not recognise are passed to `{binary}` verbatim.")
    print()
    print("TokenPak flags:")
    for flag, desc in _COMPANION_WRAPPER_FLAGS[name]:
        print(f"  {flag:<22} {desc}")
    if name == "gemini":
        print(
            "  -h, --help             Show this message (client help: `agy --help` / `gemini --help`)"
        )
    else:
        print(
            f"  -h, --help             Show this message ({binary}'s own help: `{binary} --help`)"
        )
    if name == "codex":
        print()
        print("Subcommands:")
        print("  doctor                 Diagnose the Codex companion installation")
        print("  uninstall              Remove companion state Codex provisioning created")
    elif name == "gemini":
        print()
        print("Subcommands:")
        print("  doctor                 Diagnose Antigravity / Gemini CLI companion installation")
        print(
            "  uninstall              Remove companion state Gemini/Antigravity provisioning created"
        )
        print()
        print("Arguments after `--` always go to the client, including `doctor` and `uninstall`.")
    print()
    if name == "gemini":
        from .companion.gemini.clients import find_antigravity_binary, find_gemini_cli_binary

        agy_bin = find_antigravity_binary()
        gemini_bin = find_gemini_cli_binary()
        if not agy_bin and not gemini_bin:
            print(
                "Note: neither `agy` (Antigravity CLI) nor `gemini` (Gemini CLI) was found — "
                "install Antigravity CLI or `@google/gemini-cli` before launching."
            )
    elif _which(binary) is None:
        print(f"Note: `{binary}` was not found on PATH — install {label} before launching.")


def _which(binary: str) -> Optional[str]:
    import shutil

    return shutil.which(binary)


def _require_companion_client(name: str) -> None:
    """Exit with a documented code if the client binary is absent.

    Runs *before* provisioning.

    Provisioning ran first and reported success for a client that was never
    installed, leaving config, hooks and skill files behind for a binary the
    user does not have.
    """
    from tokenpak.cli.exit_codes import EXIT_MISSING_PREREQUISITE

    label, binary = _COMPANION_CLIENTS[name]
    if _which(binary) is None:
        print(
            f"tokenpak {name}: `{binary}` is not on PATH — install {label} first.",
            file=sys.stderr,
        )
        sys.exit(EXIT_MISSING_PREREQUISITE)


def cmd_claude(args: CommandArgs) -> None:
    """Launch Claude Code with tokenpak companion active.

    ``--budget`` is TokenPak's only flag here. It is read only before the
    first ``--`` and must be a finite number of 0 or more; everything else
    reaches Claude Code unchanged.
    """
    import os

    budget = getattr(args, "budget", None)
    forwarded = list(args.args)
    if not getattr(args, "wrapper_flags_read", False):
        # Reached through the argparse parser (a global flag came before
        # ``claude``). Apply the direct route's budget rule, and read a
        # ``--budget`` that argparse left among the arguments before ``--``.
        if budget is not None:
            budget = _parse_companion_budget(str(budget), "claude")
        rest = _claude_namespace_from_tail(forwarded)
        if rest.budget is not None:
            budget = rest.budget
        forwarded = rest.args
    _require_companion_client("claude")
    if budget is not None:
        os.environ["TOKENPAK_COMPANION_BUDGET"] = str(budget)
    from .companion import launch

    if forwarded[:1] == ["--"]:
        forwarded = forwarded[1:]
    # Exec replaces this process on success; a returned status is a refusal
    # (for example, no reachable proxy) and must reach the shell.
    sys.exit(launch(args=forwarded))


def _claude_namespace_from_tail(tail: list[str]) -> argparse.Namespace:
    """Read TokenPak's ``--budget`` from the ``claude`` arguments.

    Only tokens before the first ``--`` are read. The separator and every
    token after it stay in ``args`` unchanged; ``cmd_claude`` drops a leading
    separator before launching, as it always has.
    """
    budget: float | None = None
    passthrough: list[str] = []
    index = 0
    while index < len(tail):
        token = tail[index]
        if token == "--":
            passthrough.extend(tail[index:])
            break
        if token == "--budget":
            if index + 1 >= len(tail):
                print("tokenpak claude: --budget requires USD", file=sys.stderr)
                sys.exit(2)
            budget = _parse_companion_budget(tail[index + 1], "claude")
            index += 2
            continue
        if token.startswith("--budget="):
            budget = _parse_companion_budget(token.split("=", 1)[1], "claude")
            index += 1
            continue
        passthrough.append(token)
        index += 1
    return argparse.Namespace(
        command="claude",
        func=cmd_claude,
        budget=budget,
        args=passthrough,
        wrapper_flags_read=True,
        db=".tokenpak/registry.db",
    )


class _NotGlobalOptions(Exception):
    """Raised by :class:`_GlobalOptionsParser` instead of printing an error."""


class _GlobalOptionsParser(argparse.ArgumentParser):
    """The top-level options alone, read exactly as ``build_parser`` reads them.

    It raises instead of exiting, so a caller can ask whether some words are
    nothing but global options without printing anything.
    """

    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        raise _NotGlobalOptions(message)


def _wrapper_after_global_flags(argv: list[str]) -> tuple[str, int, str | None, bool] | None:
    """``(command, index, db, help)`` when only global options precede a wrapper.

    Covers ``tokenpak --db X claude ...``, ``tokenpak --db=X gemini ...`` and a
    help request such as ``tokenpak -h codex``. The words before the command
    are read with the same options and the same rules as ``build_parser``
    (including a ``--db`` value such as ``-1`` or ``-``), except that an
    abbreviated option is not accepted here and goes to argparse. ``None``
    when anything else comes first.
    """
    reader = _GlobalOptionsParser(prog="tokenpak", add_help=False, allow_abbrev=False)
    reader.add_argument("--help", "-h", action="store_true", default=False)
    reader.add_argument("--db", default=None)
    for idx in range(2, len(argv)):
        if argv[idx] not in ("claude", "gemini", "codex"):
            continue
        prefix = argv[1:idx]
        if "--" in prefix:
            return None
        try:
            options = reader.parse_args(prefix)
        except _NotGlobalOptions:
            # The word may be the value of ``--db``; a later one may be the command.
            continue
        if options.help or (options.db is not None and argv[idx] != "codex"):
            return argv[idx], idx, options.db, bool(options.help)
        return None
    return None


def cmd_codex(args: CommandArgs) -> None:
    """Launch Codex with tokenpak companion active.

    Also routes the ``doctor`` and ``uninstall`` subcommands when they
    appear as the first positional argument.
    """
    import os
    import sys

    forwarded, trailing_receipt_out, trailing_run_id = _extract_codex_accounting_flags(
        list(args.args)
    )
    forwarded, trailing_receipt_only = _extract_codex_receipt_only_flag(forwarded)
    receipt_out = getattr(args, "receipt_out", None) or trailing_receipt_out
    run_id = getattr(args, "run_id", None) or trailing_run_id
    receipt_only = bool(getattr(args, "receipt_only", False) or trailing_receipt_only)
    if bool(receipt_out) != bool(run_id):
        print(
            "tokenpak codex: --receipt-out and --run-id must be provided together",
            file=sys.stderr,
        )
        sys.exit(2)
    if receipt_only and getattr(args, "budget", None) is not None:
        print(
            "tokenpak codex: --receipt-only cannot be combined with --budget",
            file=sys.stderr,
        )
        sys.exit(2)
    if not receipt_only and getattr(args, "budget", None) is not None:
        os.environ["TOKENPAK_COMPANION_BUDGET"] = str(args.budget)
    if receipt_only and not (receipt_out and run_id):
        print(
            "tokenpak codex: --receipt-only requires --receipt-out and --run-id",
            file=sys.stderr,
        )
        sys.exit(2)
    if receipt_only and getattr(args, "install_only", False):
        print(
            "tokenpak codex: --receipt-only cannot be combined with --install-only",
            file=sys.stderr,
        )
        sys.exit(2)
    if forwarded and forwarded[0] == "doctor":
        from .companion.codex.doctor import main as doctor_main

        sys.exit(doctor_main(forwarded[1:]))
    if forwarded and forwarded[0] == "uninstall":
        from .companion.codex.uninstall import main as uninstall_main

        sys.exit(uninstall_main(forwarded[1:]))
    # Preflight *after* doctor/uninstall — diagnosing or removing state for an
    # absent client is legitimate — but before any provisioning. Launching
    # used to provision 21 files and then fail with an opaque 120 for a binary
    # the user does not have installed.
    _require_companion_client("codex")
    if getattr(args, "install_only", False):
        forwarded = ["--install-only", *forwarded]
    if receipt_only:
        forwarded = ["--receipt-only", *forwarded]
    from .companion.codex import launch

    sys.exit(launch(args=forwarded, receipt_out=receipt_out, run_id=run_id))


def _extract_codex_accounting_flags(
    forwarded: list[str],
) -> tuple[list[str], str | None, str | None]:
    """Consume TokenPak accounting flags even when placed after Codex args.

    ``--`` ends them, as for Codex: a word behind it can be a prompt.
    """
    receipt_out: str | None = None
    run_id: str | None = None
    stripped: list[str] = []
    index = 0
    while index < len(forwarded):
        token = forwarded[index]
        if token == "--":
            stripped.extend(forwarded[index:])
            break
        if token == "--receipt-out":
            if index + 1 >= len(forwarded):
                print(
                    "tokenpak codex: --receipt-out requires a path",
                    file=sys.stderr,
                )
                sys.exit(2)
            receipt_out = forwarded[index + 1]
            index += 2
            continue
        if token.startswith("--receipt-out="):
            receipt_out = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--run-id":
            if index + 1 >= len(forwarded):
                print("tokenpak codex: --run-id requires an id", file=sys.stderr)
                sys.exit(2)
            run_id = forwarded[index + 1]
            index += 2
            continue
        if token.startswith("--run-id="):
            run_id = token.split("=", 1)[1]
            index += 1
            continue
        stripped.append(token)
        index += 1
    return stripped, receipt_out, run_id


def _extract_codex_receipt_only_flag(forwarded: list[str]) -> tuple[list[str], bool]:
    """Consume TokenPak's Vanilla receipt-only flag wherever it appears before ``--``."""
    end = forwarded.index("--") if "--" in forwarded else len(forwarded)
    stripped = [token for token in forwarded[:end] if token != "--receipt-only"]
    return stripped + forwarded[end:], len(stripped) < end


def _codex_namespace_from_tail(tail: list[str]) -> argparse.Namespace:
    """Parse TokenPak-owned ``codex`` flags while preserving Codex-native flags."""
    budget = None
    install_only = False
    passthrough: list[str] = []
    stripped, receipt_out, run_id = _extract_codex_accounting_flags(tail)
    stripped, receipt_only = _extract_codex_receipt_only_flag(stripped)

    index = 0
    while index < len(stripped):
        token = stripped[index]
        if token == "--":
            passthrough.extend(stripped[index:])
            break
        if token == "--budget":
            if index + 1 >= len(stripped):
                print("tokenpak codex: --budget requires USD", file=sys.stderr)
                sys.exit(2)
            try:
                budget = float(stripped[index + 1])
            except ValueError:
                print("tokenpak codex: --budget must be numeric", file=sys.stderr)
                sys.exit(2)
            index += 2
            continue
        if token.startswith("--budget="):
            try:
                budget = float(token.split("=", 1)[1])
            except ValueError:
                print("tokenpak codex: --budget must be numeric", file=sys.stderr)
                sys.exit(2)
            index += 1
            continue
        if token == "--install-only":
            install_only = True
            index += 1
            continue
        passthrough.append(token)
        index += 1

    return argparse.Namespace(
        command="codex",
        func=cmd_codex,
        budget=budget,
        install_only=install_only,
        receipt_only=receipt_only,
        receipt_out=receipt_out,
        run_id=run_id,
        args=passthrough,
        db=".tokenpak/registry.db",
    )


def _parse_companion_budget(raw: str, command_name: str) -> float:
    """Parse a finite non-negative USD budget flag or exit with usage error 2."""
    import math

    try:
        value = float(raw)
    except ValueError:
        print(f"tokenpak {command_name}: --budget must be numeric", file=sys.stderr)
        sys.exit(2)
    if not math.isfinite(value) or value < 0:
        print(
            f"tokenpak {command_name}: --budget must be a finite non-negative number",
            file=sys.stderr,
        )
        sys.exit(2)
    return value


def cmd_gemini(args: CommandArgs) -> None:
    """Launch Antigravity (`agy`) or Gemini CLI (`gemini`) with TokenPak companion active.

    Also routes the ``doctor`` and ``uninstall`` subcommands when they appear
    as the first argument before ``--``. ``args.args`` holds the arguments
    before the separator and ``args.native_args`` everything after it; words
    after ``--`` always go to the client verbatim and are never read as a
    TokenPak subcommand or flag.
    """
    import os

    client = getattr(args, "client", None)
    budget = getattr(args, "budget", None)
    native_args = getattr(args, "native_args", None)
    if native_args is None:
        # Reached through the argparse parser (a global flag came before
        # ``gemini``). Apply the direct route's budget rule and ``--``
        # boundary, and read the TokenPak flags that argparse left among the
        # arguments before ``--``, as the direct route does.
        if budget is not None:
            budget = _parse_companion_budget(str(budget), "gemini")
        rest = _gemini_namespace_from_tail(list(args.args))
        if rest.budget is not None:
            budget = rest.budget
        if rest.client is not None:
            client = rest.client
        if rest.install_only:
            args.install_only = True
        before, native = list(rest.args), list(rest.native_args)
    else:
        before, native = list(args.args), list(native_args)
    if before and before[0] in ("doctor", "uninstall"):
        # These verbs launch nothing, so a launch flag given with them is a
        # mistake to report, not a setting to drop or to leave in the
        # environment.
        given = [
            flag
            for flag, value in (
                ("--budget", budget),
                ("--install-only", getattr(args, "install_only", False)),
            )
            if value not in (None, False)
        ]
        if given:
            print(
                f"tokenpak gemini {before[0]}: {' and '.join(given)} only applies "
                "when launching a client",
                file=sys.stderr,
            )
            sys.exit(2)
    if budget is not None:
        os.environ["TOKENPAK_COMPANION_BUDGET"] = str(budget)

    # ``doctor`` and ``uninstall`` take no client arguments: anything after a
    # separator reaches them too, and they refuse it instead of ignoring it.
    sub_args = [*before[1:], *(["--", *native] if native else [])]
    if before and before[0] == "doctor":
        from .companion.gemini.doctor import main as doctor_main

        sys.exit(doctor_main(sub_args, client=client))
    if before and before[0] == "uninstall":
        from .companion.gemini.uninstall import main as uninstall_main

        sys.exit(uninstall_main(sub_args, client=client))

    install_only = bool(getattr(args, "install_only", False))
    if install_only and (before or native):
        # ``--install-only`` starts no client, so client arguments would be
        # dropped without a word; report them instead.
        print(
            "tokenpak gemini: --install-only sets the client up and starts nothing; "
            "it takes no client arguments",
            file=sys.stderr,
        )
        sys.exit(2)
    from .companion.gemini.launcher import main as gemini_launch

    sys.exit(gemini_launch(args=[*before, *native], client=client, install_only=install_only))


def _gemini_namespace_from_tail(tail: list[str]) -> argparse.Namespace:
    """Parse TokenPak-owned ``gemini`` flags while preserving client-native flags.

    TokenPak flags are read only before the first ``--``. Everything after it
    is kept apart in ``native_args`` so that no later step can read a native
    argument as a TokenPak subcommand or flag.
    """
    budget: float | None = None
    client: str | None = None
    install_only = False
    passthrough: list[str] = []
    native: list[str] = []

    index = 0
    while index < len(tail):
        token = tail[index]
        if token == "--":
            native = list(tail[index + 1 :])
            break
        if token == "--budget":
            if index + 1 >= len(tail):
                print("tokenpak gemini: --budget requires USD", file=sys.stderr)
                sys.exit(2)
            budget = _parse_companion_budget(tail[index + 1], "gemini")
            index += 2
            continue
        if token.startswith("--budget="):
            budget = _parse_companion_budget(token.split("=", 1)[1], "gemini")
            index += 1
            continue
        if token == "--client":
            if index + 1 >= len(tail):
                print("tokenpak gemini: --client requires a client name", file=sys.stderr)
                sys.exit(2)
            client = tail[index + 1]
            index += 2
            continue
        if token.startswith("--client="):
            client = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--install-only":
            install_only = True
            index += 1
            continue
        passthrough.append(token)
        index += 1

    return argparse.Namespace(
        command="gemini",
        func=cmd_gemini,
        budget=budget,
        client=client,
        install_only=install_only,
        args=passthrough,
        native_args=native,
        db=".tokenpak/registry.db",
    )


def cmd_test(args: CommandArgs) -> None:
    """Interactive A/B test — auto-detects platforms, providers, models."""
    from .cli.commands.test import run

    run(args)


def cmd_prove(args: CommandArgs) -> None:
    """Run an A/B value proof comparing direct API vs tokenpak."""
    action = getattr(args, "prove_action", None)

    if action == "run":
        from .prove._comparison import problems
        from .prove.adapter import CannotRun
        from .prove.runner import run_proof
        from .prove.scenario import resolve_scenario

        scenario_name = getattr(args, "scenario", "default")
        try:
            scenario = resolve_scenario(scenario_name)
        except (OSError, ValueError) as exc:  # No such scenario, or one without turns.
            print(f"tokenpak prove: {exc}", file=sys.stderr)
            sys.exit(1)
        # Apply CLI overrides
        if getattr(args, "model", None):
            scenario.model = args.model
            from .prove.scenario import _detect_provider

            scenario.provider = _detect_provider(args.model)
        if getattr(args, "provider", None):
            scenario.provider = args.provider
        no_live = getattr(args, "no_live", False)
        try:
            results, _ = run_proof(scenario, live=not no_live)
        except CannotRun as exc:
            print(f"tokenpak prove: {exc}", file=sys.stderr)
            sys.exit(1)
        except OSError as exc:
            print(f"tokenpak prove: the result is not saved: {exc}", file=sys.stderr)
            sys.exit(1)
        if any(problems(results)):
            sys.exit(1)

    elif action == "list":
        from .prove.scenario import list_scenarios

        scenarios = list_scenarios()
        if not scenarios:
            print("No scenarios found.")
            print("Create one at: ~/.tokenpak/prove/scenarios/<name>.md")
            return
        print("\n  Available scenarios:\n")
        for s in scenarios:
            turns = s.get("turns", "?")
            print(f"    {s['id']:24s}  {s.get('name', ''):30s}  {turns} turns  ({s['source']})")
        print()

    elif action == "show":
        import json

        proof_id = getattr(args, "proof_id", "")
        results_dir = _paths.write_home() / "prove" / "results"
        path = results_dir / f"{proof_id}.json"
        if not path.exists():
            matches = list(results_dir.glob(f"{proof_id}*.json")) if results_dir.exists() else []
            if matches:
                path = matches[0]
            else:
                print(f"Proof '{proof_id}' not found in {results_dir}", file=sys.stderr)
                sys.exit(1)
        data = json.loads(path.read_text())
        print(json.dumps(data, indent=2))

    elif action == "create":
        _prove_create_scenario(args)

    elif action == "providers":
        from .prove.adapter import list_providers

        providers = list_providers()
        print("\n  Registered providers:\n")
        for p in providers:
            raw_models = p.get("models")
            provider_models = (
                [model for model in raw_models if isinstance(model, str)]
                if isinstance(raw_models, list)
                else []
            )
            models = ", ".join(provider_models[:5])
            if len(provider_models) > 5:
                models += f", ... (+{len(provider_models) - 5})"
            name = str(p.get("name", "unknown"))
            provider_format = str(p.get("format", "unknown"))
            source = str(p.get("source", "unknown"))
            print(f"    {name:12s}  format={provider_format:10s}  ({source})")
            print(f"    {'':12s}  models: {models}")
        print("\n  Add custom providers: ~/.tokenpak/prove/providers.yaml")
        print()

    else:
        print("Usage: tokenpak prove {run|list|show|create|providers}")
        print("  run [scenario]   Run a value proof (default: 'default')")
        print("  list             List available scenarios")
        print("  show <proof_id>  Show a past proof result")
        print("  create           Create a new scenario")
        print("  providers        List registered providers + models")


def _prove_create_scenario(args: CommandArgs) -> None:
    """Create a new scenario .md file from CLI args or interactively."""

    name = getattr(args, "name", None)
    if not name:
        print("Usage: tokenpak prove create --name <scenario-name>")
        return

    scenarios_dir = _paths.write_home() / "prove" / "scenarios"
    scenarios_dir.mkdir(parents=True, exist_ok=True)
    path = scenarios_dir / f"{name}.md"

    if path.exists():
        print(f"Scenario '{name}' already exists at {path}")
        return

    # Get prompts from args or generate template
    prompts = getattr(args, "prompts", [])
    model = getattr(args, "model", None) or "claude-sonnet-4-6"

    lines = [
        "---",
        f"name: {name}",
        f"model: {model}",
        "system: You are a helpful software engineer. Be concise and precise.",
        "max_tokens: 8192",
        "---",
        "",
    ]

    if prompts:
        for i, prompt in enumerate(prompts, 1):
            lines.append(f"## Turn {i}")
            lines.append("")
            lines.append(prompt)
            lines.append("")
    else:
        lines.append("## Turn 1: Exploration")
        lines.append("")
        lines.append("Describe your first prompt here.")
        lines.append("")
        lines.append("## Turn 2: Implementation")
        lines.append("")
        lines.append("Describe your second prompt here.")
        lines.append("")
        lines.append("## Turn 3: Verification")
        lines.append("")
        lines.append("Describe your third prompt here.")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Created scenario: {path}")
    print("Edit the file to customize your test prompts, then run:")
    print(f"  tokenpak prove run {name}")


def _build_claude_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "claude",
        help="Launch Claude Code with companion active",
        description=(
            "Launch Claude Code with tokenpak companion active.\n\n"
            "All arguments are forwarded verbatim to the claude binary.\n\n"
            "Examples:\n"
            "  tokenpak claude\n"
            "  tokenpak claude --budget 5.00\n"
            '  tokenpak claude --print "Fix the bug"\n'
            '  tokenpak claude --model claude-sonnet-4-6 --print "Review this PR"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="USD",
        help="Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var",
    )
    p.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded verbatim to claude",
    )
    p.set_defaults(func=cmd_claude)


def _build_codex_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "codex",
        help="Launch Codex with companion active",
        description=(
            "Launch OpenAI Codex CLI with tokenpak companion active.\n\n"
            "The MCP server and the hooks belong to this one launch:\n"
            "in shared mode, TokenPak changes no file in CODEX_HOME. The isolated and\n"
            "workspace modes also write their own home. All other arguments go to Codex.\n\n"
            "Examples:\n"
            "  tokenpak codex\n"
            "  tokenpak codex --install-only    # set up without launching Codex\n"
            "  tokenpak codex doctor            # verify installation\n"
            "  tokenpak codex uninstall         # clean selected home; preserve shared skills in use\n"
            "  tokenpak codex --budget 5.00\n"
            '  tokenpak codex "Fix the login bug"\n'
            "  tokenpak codex --model o3 -s workspace-write"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="USD",
        help="Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var",
    )
    p.add_argument(
        "--install-only",
        action="store_true",
        help="Run setup and exit without launching codex; in shared mode this changes no file of Codex",
    )
    p.add_argument(
        "--receipt-only",
        action="store_true",
        help=(
            "Launch vanilla Codex and write a no-body receipt without installing "
            "or activating companion setup"
        ),
    )
    p.add_argument(
        "--receipt-out",
        default=None,
        metavar="PATH",
        help="Write a no-body accounting receipt for this Codex process",
    )
    p.add_argument(
        "--run-id",
        default=None,
        metavar="ID",
        help="Stable run identifier to include in the accounting receipt",
    )
    p.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded verbatim to codex (or `doctor` / `uninstall`)",
    )
    p.set_defaults(func=cmd_codex)


def _build_gemini_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "gemini",
        allow_abbrev=False,
        help="Launch Antigravity or Gemini CLI with companion active",
        description=(
            "Launch Google Antigravity CLI (`agy`) or Google Gemini CLI (`gemini`)\n"
            "with the TokenPak companion active.\n\n"
            "Auto-detects installed clients (preferring Antigravity `agy` over\n"
            "Gemini CLI `gemini` when both are installed), registers the companion\n"
            "MCP server, installs lifecycle hooks, updates GEMINI.md, installs\n"
            "companion skills, routes Gemini CLI traffic through the local proxy\n"
            "when healthy, and forwards all other arguments verbatim. Arguments\n"
            "after `--` always go to the client, never to TokenPak.\n\n"
            "Examples:\n"
            "  tokenpak gemini                              # auto-detect (agy -> gemini)\n"
            "  tokenpak gemini --client antigravity         # launch Antigravity CLI\n"
            "  tokenpak gemini --client gemini              # launch Gemini CLI\n"
            "  tokenpak gemini --install-only               # provision without launching\n"
            "  tokenpak gemini doctor                       # verify installation\n"
            "  tokenpak gemini uninstall                    # remove TokenPak config\n"
            '  tokenpak gemini --budget 5.00 -p "Review PR"\n'
            "  tokenpak gemini -- doctor                    # pass `doctor` to the client"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--client",
        default=None,
        metavar="CLIENT",
        help=(
            "Target client: auto (default: antigravity then gemini), "
            "antigravity|agy, gemini|gemini-cli, or all (for --install-only/doctor/uninstall)"
        ),
    )
    p.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="USD",
        help="Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var",
    )
    p.add_argument(
        "--install-only",
        action="store_true",
        help="Provision MCP, hooks, GEMINI.md, and skills without launching a client",
    )
    p.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help=(
            "Arguments forwarded verbatim to `agy` or `gemini` (or `doctor` / `uninstall` "
            "as the first argument before `--`)"
        ),
    )
    p.set_defaults(func=cmd_gemini)


def cmd_creds(args: CommandArgs) -> None:
    """Discover and inspect credentials across platforms."""
    import sys

    from .creds.cli import main as creds_main

    sys.exit(creds_main(list(args.args)))


def _build_creds_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "creds",
        help="Discover credentials across platforms + doctor",
        description=(
            "Inspect, manage, and dry-run-route credentials tokenpak can see from\n"
            "all registered providers (Codex CLI, Claude CLI, env vars,\n"
            "~/.tokenpak/credentials.toml, and external client profiles).\n\n"
            "Proxy fast-path integration still deferred — `creds route` is a\n"
            "dry-run (what would I pick) with no side effects.\n\n"
            "Examples:\n"
            "  tokenpak creds list                                  # show all\n"
            "  tokenpak creds doctor                                # hazards\n"
            "  tokenpak creds add                                   # BYOK (interactive)\n"
            "  tokenpak creds add --id openai-work --platform openai \\\n"
            "       --kind api_key --key sk-...\n"
            "  tokenpak creds remove openai-work\n"
            "  tokenpak creds test openai-work                      # cheap live probe\n"
            "  tokenpak creds route api.anthropic.com               # what'd I pick?\n"
            "  tokenpak creds route api.openai.com --caller openclaw:main:* \\\n"
            "       --tag codex-personal"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="Subcommand + args (list | doctor)",
    )
    p.set_defaults(func=cmd_creds)


def _build_prove_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "prove",
        help="A/B value proof: direct API vs tokenpak",
        description=(
            "Run the same multi-turn prompt scenario through direct API and through\n"
            "tokenpak, then compare metrics side-by-side.\n\n"
            "Scenarios are .md files with YAML frontmatter and ## Turn headings.\n"
            "Create your own at: ~/.tokenpak/prove/scenarios/<name>.md\n\n"
            "Examples:\n"
            "  tokenpak prove run                       # run default scenario\n"
            "  tokenpak prove run my-scenario            # run custom scenario\n"
            "  tokenpak prove run default --model gpt-4o # override model\n"
            "  tokenpak prove list                       # list all scenarios\n"
            "  tokenpak prove show prf_a1b2c3d4          # show past result\n"
            "  tokenpak prove create --name my-test      # create new scenario"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    prove_sub = p.add_subparsers(dest="prove_action")

    # prove run
    p_run = prove_sub.add_parser("run", help="Run a value proof")
    p_run.add_argument(
        "scenario", nargs="?", default="default", help="Scenario name (default: 'default')"
    )
    p_run.add_argument("--model", "-m", help="Override model from scenario")
    p_run.add_argument("--provider", help="Override provider (anthropic|openai)")
    p_run.add_argument("--no-live", action="store_true", help="Skip launching live display windows")
    p_run.set_defaults(func=cmd_prove)

    # prove list
    p_list = prove_sub.add_parser("list", help="List available scenarios")
    p_list.set_defaults(func=cmd_prove)

    # prove show
    p_show = prove_sub.add_parser("show", help="Show a past proof result")
    p_show.add_argument("proof_id", help="Proof ID (e.g. prf_a1b2c3d4)")
    p_show.set_defaults(func=cmd_prove)

    # prove create
    p_create = prove_sub.add_parser("create", help="Create a new scenario")
    p_create.add_argument("--name", required=True, help="Scenario name")
    p_create.add_argument("--model", help="Model to use (default: claude-sonnet-4-6)")
    p_create.add_argument("prompts", nargs="*", help="Turn prompts (one per positional arg)")
    p_create.set_defaults(func=cmd_prove)

    # prove providers
    p_providers = prove_sub.add_parser("providers", help="List registered providers + models")
    p_providers.set_defaults(func=cmd_prove)

    p.set_defaults(func=cmd_prove)


def _build_test_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "test",
        help="Interactive A/B test with auto-detection",
        description=(
            "Launch an interactive test that auto-detects your available\n"
            "platforms, providers, and models, then runs a 5-turn A/B\n"
            "comparison (with vs without tokenpak) with live display.\n\n"
            "Run: tokenpak test"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.set_defaults(func=cmd_test)


def _build_stub_parsers(sub: Subparsers) -> None:
    """Register stub parsers for commands advertised in help/registry but not yet implemented.

    These prevent 'invalid choice' argparse errors and give users a clear message
    instead of a traceback.
    """
    _STUBS = {
        "audit": "Not implemented. Use `tokenpak last` for records of recent requests.",
        "compliance": "Compliance reports are a function of TokenPak Pro.",
        "watch": "Not implemented. Use `tokenpak dashboard` for savings you can look at.",
    }

    def _make_stub(name: str, desc: str) -> CommandHandler:
        def handler(args: CommandArgs) -> None:
            print(f"tokenpak {name}: {desc}")
            if name in _discover_plugin_commands():
                print(f"Write it directly after `tokenpak`: tokenpak {name}", file=sys.stderr)
                sys.exit(2)
            if name in PRO_COMMANDS:
                print(
                    "This installation does not have it, "
                    "or TOKENPAK_ENABLE_PLUGINS=0 switches it off."
                )

        return handler

    for name, desc in _STUBS.items():
        p = sub.add_parser(name, help=desc)
        p.set_defaults(func=_make_stub(name, desc))

    # ── License commands (Free OSS tier, Pro-ready surface) ──────────────────
    p_license = sub.add_parser(
        "license",
        help="Show license and edition info",
    )
    p_license.add_argument(
        "--json", dest="as_json", action="store_true", help="Machine-readable JSON output"
    )
    p_license.set_defaults(
        func=lambda args: __import__(
            "tokenpak.cli.commands.license_cmd", fromlist=["run_license"]
        ).run_license(args)
    )

    p_plan = sub.add_parser(
        "plan",
        help="List available plans and your current tier",
    )
    p_plan.add_argument(
        "--json", dest="as_json", action="store_true", help="Machine-readable JSON output"
    )
    p_plan.set_defaults(
        func=lambda args: __import__(
            "tokenpak.cli.commands.license_cmd", fromlist=["run_plan"]
        ).run_plan(args)
    )

    p_activate = sub.add_parser(
        "activate",
        help="Store a Pro license key",
    )
    p_activate.add_argument("key", nargs="?", default="", help="Your license key")
    p_activate.add_argument("--email", default="", help="Optional email for the license")
    p_activate.set_defaults(
        func=lambda args: __import__(
            "tokenpak.cli.commands.license_cmd", fromlist=["run_activate"]
        ).run_activate(args)
    )

    p_deactivate = sub.add_parser(
        "deactivate",
        help="Remove stored license and revert to Free (OSS)",
    )
    p_deactivate.set_defaults(
        func=lambda args: __import__(
            "tokenpak.cli.commands.license_cmd", fromlist=["run_deactivate"]
        ).run_deactivate(args)
    )

    # ── `integrate` — real implementation (Free GTM feature) ─────────────────
    p_integrate = sub.add_parser(
        "integrate",
        help="Show setup instructions for LLM clients (Claude Code, Cursor, Cline, Continue, Aider, SDKs)",
        description=(
            "Show one-step setup instructions for pointing your LLM client at tokenpak.\n\n"
            "Examples:\n"
            "  tokenpak integrate                # list detected clients + SDKs\n"
            "  tokenpak integrate cursor         # show Cursor setup\n"
            "  tokenpak integrate claude-code    # show Claude Code setup\n"
            "  tokenpak integrate --all          # dump instructions for every client"
        ),
    )
    p_integrate.add_argument(
        "client",
        nargs="?",
        default=None,
        help="Client key: claude-code | cursor | cline | continue | aider | codex | antigravity | gemini | openai-sdk | anthropic-sdk | litellm",
    )
    p_integrate.add_argument(
        "--all",
        action="store_true",
        help="Show instructions for every supported client",
    )
    p_integrate.add_argument(
        "--proxy-url",
        default=None,
        help="Override the configured proxy URL in client instructions",
    )
    p_integrate.add_argument(
        "--apply",
        action="store_true",
        help="Auto-write config files for the given client (headless / scripted path)",
    )
    p_integrate.add_argument(
        "--revert",
        action="store_true",
        help="Restore the most recent backup for the given client (undoes --apply)",
    )
    p_integrate.add_argument(
        "--tier",
        choices=["strict", "standard", "auto", "fleet"],
        default=None,
        help="Permission tier to apply with --apply (claude-code / codex only; "
        "default: keep current permissions). 'fleet' is the legacy full-bypass alias for "
        "both TokenPak launchers and never persists into client config.",
    )
    p_integrate.add_argument(
        "--yes",
        action="store_true",
        help="Confirm `--tier auto`, or the legacy `--tier fleet`, without a question",
    )
    p_integrate.add_argument(
        "--default",
        choices=["on", "off", "status"],
        default=None,
        help="Manage global client default routing via registered HarnessAdapter plugins "
        "(on | off | status; built-in legacy clients support status fallback until "
        "per-client adapters register); cannot be combined with --apply, --revert, "
        "--tier, or --all",
    )
    p_integrate.add_argument(
        "--allow-shared-writes",
        action="store_true",
        default=False,
        help="Explicitly consent to writing shared cross-client files "
        "(such as ~/.agents/skills or ~/.gemini/GEMINI.md) with --default on",
    )
    p_integrate.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output for --default status|on|off",
    )

    def _integrate_dispatch(args: CommandArgs) -> object:
        from tokenpak.cli.commands.integrate import run_integrate

        if not args.proxy_url and not os.environ.get("TOKENPAK_PROXY_URL", "").strip():
            from tokenpak.core.runtime._proxy_port import SavedPortError, selected_port

            try:
                # The integration default's spelling, on the port start selects.
                # Restoring settings or inspecting status needs no running proxy.
                strict = not getattr(args, "revert", False) and getattr(
                    args, "default", None
                ) not in (
                    "off",
                    "status",
                )
                args.proxy_url = f"http://localhost:{selected_port(strict=strict)}"
            except SavedPortError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        return run_integrate(args)

    p_integrate.set_defaults(func=_integrate_dispatch)

    # ── `permissions` — persistent tiers + launcher defaults ─────────────────
    p_permissions = sub.add_parser(
        "permissions",
        help="Manage persistent tiers and per-client launcher permission defaults",
        description=(
            "Manage the TokenPak permission tier system.\n\n"
            "Persistent tiers (strict/standard/auto) are written into the client's\n"
            "own config (Claude Code settings.json / Codex config.toml). Launcher\n"
            "defaults are TokenPak-scoped only: `tokenpak claude` / `tokenpak codex`\n"
            "inject session arguments and print a warning — client configs are never\n"
            "modified by launcher defaults.\n\n"
            "Examples:\n"
            "  tokenpak permissions show                      # tiers + launcher defaults\n"
            "  tokenpak permissions set auto --yes            # both clients\n"
            "  tokenpak permissions set strict --client codex # one client\n"
            "  tokenpak permissions launcher approval-bypass --client codex\n"
            "  tokenpak permissions launcher sandbox-bypass --client codex\n"
            "  tokenpak permissions launcher full-bypass --client both\n"
            "  tokenpak permissions launcher inherit --client both\n"
            "  tokenpak permissions set fleet                 # legacy full-bypass alias"
        ),
    )
    perm_sub = p_permissions.add_subparsers(dest="permissions_cmd")
    pp_show = perm_sub.add_parser(
        "show", help="Show per-client persistent tiers and launcher defaults"
    )
    pp_show.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output one schema-versioned JSON object",
    )
    pp_show.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress normal output; safety warnings still go to stderr",
    )
    pp_set = perm_sub.add_parser(
        "set", help="Set a persistent tier or the full-bypass compatibility alias"
    )
    pp_set.add_argument(
        "tier",
        choices=["strict", "standard", "auto", "fleet"],
        help=("Tier to apply ('fleet' is a legacy full-bypass alias and requires --client both)"),
    )
    pp_set.add_argument(
        "--client",
        choices=["claude-code", "codex", "both"],
        default="both",
        help="Which client to configure",
    )
    pp_set.add_argument(
        "--yes",
        action="store_true",
        help="Confirm `permissions set auto`, or the legacy alias `fleet`, without a question",
    )
    pp_reset = perm_sub.add_parser(
        "reset",
        help="Remove managed tier keys and reset every launcher default to inherit",
    )
    pp_reset.add_argument(
        "--client",
        choices=["claude-code", "codex", "both"],
        default="both",
        help="Which client to reset",
    )

    pp_launcher = perm_sub.add_parser(
        "launcher",
        help="Set a TokenPak-launcher-only permission default",
        description=(
            "Set session-only permission defaults for `tokenpak claude` and\n"
            "`tokenpak codex`. These settings never modify client config files.\n"
            "Every bypass mode requires confirmation and prints a warning on each\n"
            "affected launch. Managed administrator policy can still constrain or\n"
            "reject the client launch.\n\n"
            "Modes:\n"
            "  inherit          inject nothing; use client and managed policy\n"
            "  approval-bypass disable prompts; keep sandbox limits (Codex only)\n"
            "  sandbox-bypass  disable sandbox; keep approvals (Codex only)\n"
            "  full-bypass     disable local prompts and sandbox/permission checks\n\n"
            "Use `launcher <mode> --client <client>` to configure. Choose `inherit`\n"
            "to disable a launcher override. Use `permissions show` to inspect."
        ),
    )
    pp_launcher.add_argument(
        "launcher_mode",
        choices=["inherit", "approval-bypass", "sandbox-bypass", "full-bypass"],
        help=(
            "inherit | approval-bypass | sandbox-bypass | full-bypass "
            "(partial bypass modes are Codex-only)"
        ),
    )
    pp_launcher.add_argument(
        "--client",
        choices=["claude-code", "codex", "both"],
        required=True,
        help="Client scope; explicit selection is required for safety",
    )
    pp_launcher.add_argument(
        "--yes",
        action="store_true",
        help="Confirm a bypass mode non-interactively; warnings still print",
    )
    pp_launcher.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output one schema-versioned result object",
    )
    pp_launcher.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress success output; safety warnings still go to stderr",
    )

    def _permissions_dispatch(args: CommandArgs) -> object:
        from tokenpak.cli.commands.permissions import run_permissions

        return run_permissions(args)

    p_permissions.set_defaults(func=_permissions_dispatch)

    # ── OpenClaw adapter sync subcommand ─────────────────────────
    p_openclaw = sub.add_parser(
        "openclaw",
        help="Manage OpenClaw integration (refresh model list, detect, setup)",
    )
    oc_sub = p_openclaw.add_subparsers(dest="openclaw_cmd")

    p_oc_refresh = oc_sub.add_parser(
        "refresh-models",
        help="Re-sync OpenClaw providers.models from the live tokenpak registry "
        "(picks up new models like opus-4-7 without editing config)",
    )
    p_oc_refresh.add_argument(
        "--proxy-url",
        default=None,
        help="Proxy URL to query (default: $TOKENPAK_PROXY_URL or http://localhost:8766)",
    )
    p_oc_refresh.add_argument(
        "--config-path",
        default=None,
        help="Target a specific openclaw.json (default: refresh every install "
        "discovered on this host — main, governor, etc.)",
    )

    p_oc_detect = oc_sub.add_parser(
        "detect",
        help="Check whether OpenClaw is installed on this host",
    )

    def _openclaw_dispatch(args: CommandArgs) -> object:
        from pathlib import Path as _Path

        sub_cmd = getattr(args, "openclaw_cmd", None)
        if sub_cmd == "detect":
            from tokenpak.sdk.openclaw import discover_openclaw_configs

            configs = discover_openclaw_configs()
            if configs:
                print(
                    f"✅ OpenClaw detected ({len(configs)} install{'s' if len(configs) != 1 else ''})"
                )
                for p in configs:
                    print(f"  · {p}")
                return 0
            print("✗ OpenClaw not installed on this host")
            return 1
        if sub_cmd == "refresh-models":
            from tokenpak.sdk.openclaw import setup_openclaw

            proxy_url = getattr(args, "proxy_url", None) or _proxy_base_url()
            cp = getattr(args, "config_path", None)
            config_path = _Path(cp).expanduser() if isinstance(cp, str) and cp else None
            result = setup_openclaw(proxy_url=proxy_url, config_path=config_path)
            if "error" in result:
                print(f"✖ {result['error']}")
                return 1
            raw_configs = result.get("configs", [])
            configs = raw_configs if isinstance(raw_configs, list) else []
            print("")
            print("  OpenClaw model refresh")
            print("  " + "─" * 40)
            print(f"  Proxy         {proxy_url}")
            print(f"  Installs      {len(configs)}")
            print("")
            for cfg in configs:
                if not isinstance(cfg, dict):
                    continue
                print(f"  {cfg.get('path', '?')}")
                if cfg.get("error"):
                    print(f"    ✖ {cfg['error']}")
                    continue
                src = cfg.get("models_source", "?")
                added = cfg.get("providers_added", [])
                updated = cfg.get("providers_updated", [])
                removed = cfg.get("providers_removed", [])
                print(f"    Models source {src}")
                if added:
                    print(f"    Providers +   {', '.join(added)}")
                if updated:
                    print(f"    Providers ~   {', '.join(updated)}")
                if removed:
                    print(f"    Providers -   {', '.join(removed)}")
                    print(
                        "                  This backend is gone. Choose another model in OpenClaw."
                    )
                if not (added or updated or removed):
                    print("    No changes — already in sync.")
            print("")
            return 0
        # Default: print help for the OpenClaw subcommand
        p_openclaw.print_help()
        return 0

    p_openclaw.set_defaults(func=_openclaw_dispatch)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tokenpak",
        description="TokenPak — LLM Proxy with Prompt Packing",
        add_help=False,  # we handle --help ourselves for progressive disclosure
    )
    parser.add_argument(
        "--help", "-h", action="store_true", default=False, help="Show quick-start help"
    )
    parser.add_argument("--db", default=None, help="Registry SQLite path")

    sub = parser.add_subparsers(dest="command", required=False)

    # ── Progressive disclosure: help + aliases ────────────────────────────────
    p_menu = sub.add_parser("menu", help="Interactive command browser (arrow-key navigation)")
    p_menu.set_defaults(
        func=lambda args: __import__("tokenpak.cli.commands.menu", fromlist=["run_menu"]).run_menu()
    )

    p_help = sub.add_parser("help", help="Show all commands grouped by category")
    p_help.add_argument("cmd_name", nargs="?", default=None, help="Command name for detailed help")
    p_help.add_argument(
        "--more", action="store_true", help="Show essential + intermediate commands"
    )
    p_help.add_argument("--all", action="store_true", help="Show all commands")
    p_help.add_argument("--minimal", action="store_true", help="Show compact one-line command list")
    p_help.set_defaults(func=cmd_help)

    p_init = sub.add_parser("init", help="Guided first-run setup (API key, port, vault path)")
    p_init.set_defaults(func=cmd_init)

    p_setup = sub.add_parser(
        "setup",
        help="Interactive first-time configuration wizard",
        description=(
            "Guided first-run configuration. Prompts interactively when stdin is a "
            "terminal. For CI, containers, or any scripted run, state the choices "
            "explicitly: `tokenpak setup --profile balanced --yes`. Setup will not "
            "assume an answer from a closed stdin."
        ),
    )
    p_setup.add_argument(
        "--profile",
        choices=["minimal", "balanced", "aggressive"],
        default=None,
        help="TPK Control-Plane profile to use, instead of prompting",
    )
    p_setup.add_argument(
        "--port",
        type=int,
        default=None,
        help="Proxy port to configure (default 8766)",
    )
    p_setup.add_argument(
        "--reroute-mode",
        dest="reroute_mode",
        choices=["off", "advise", "enforce"],
        default=None,
        help="Session Reroute mode to write into config.yaml (off, advise, enforce)",
    )
    p_setup.add_argument(
        "--budget-daily",
        dest="budget_daily",
        type=float,
        default=None,
        help=(
            "Accepted for compatibility and not applied: the local proxy has no daily budget cap"
        ),
    )
    p_setup.add_argument(
        "--yes",
        action="store_true",
        help="Overwrite an existing config without confirming",
    )
    p_setup.add_argument(
        "--start",
        action="store_true",
        help="Also start the proxy after writing config (default: config only)",
    )
    p_setup.set_defaults(func=cmd_setup)

    p_start = sub.add_parser(
        "start",
        help="Start the local TPK proxy (localhost:8766)",
        description=(
            "Start the TokenPak local TPK Control-Plane proxy on localhost:PORT.\n"
            "Provides pre-send Spend Guard, automatic Session Reroute, prompt-cache\n"
            "forensics, calibrated forecasting, and optional context compaction.\n\n"
            "Example:\n"
            "  tokenpak start --port 8766\n\n"
            "(See also `tokenpak serve` for foreground execution.)"
        ),
    )
    # default=None, not 8766: cmd_start must be able to tell "user passed a
    # port" from "user passed nothing". With a concrete default, honouring the
    # flag would silently override TOKENPAK_PORT on every unflagged run.
    p_start.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override TOKENPAK_PORT, the saved proxy port or the default 8766",
    )
    p_start.add_argument(
        "--workers", type=int, default=2, help="Number of worker processes (default: 2)"
    )
    p_start.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="Logging level (default: info)",
    )
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser(
        "stop",
        help="Stop the running proxy",
        description=(
            "Stop the proxy that `tokenpak start` or `tokenpak setup` started. It finishes its "
            "running requests first (TOKENPAK_SHUTDOWN_TIMEOUT, default 30 seconds), and the "
            "command waits for it. Exit code 1: the proxy has not ended yet."
        ),
    )
    p_stop.add_argument(
        "--force",
        action="store_true",
        help="End the proxy at once: cut its running requests and lose its last ledger rows",
    )
    p_stop.set_defaults(func=cmd_stop)

    p_restart = sub.add_parser("restart", help="Restart the proxy")
    p_restart.set_defaults(func=cmd_restart)

    p_logs = sub.add_parser("logs", help="Show recent proxy logs")
    p_logs.add_argument(
        "--lines", "-n", type=int, default=50, help="Number of log lines to show (default: 50)"
    )
    p_logs.set_defaults(func=cmd_logs)
    # ── End aliases ───────────────────────────────────────────────────────────

    _build_route_parser(sub)
    _build_validate_parser(sub)
    _build_vault_health_parser(sub)
    _build_config_check_parser(sub)
    _build_validate_config_parser(sub)

    p_index = sub.add_parser("index", help="Index a directory")
    p_index.add_argument("directory", nargs="?", default=None, help="Directory to index")
    p_index.add_argument("--status", action="store_true", help="Show indexed file count by type")
    p_index.add_argument("--budget", type=int, default=8000)
    p_index.add_argument(
        "--workers", "-w", type=int, default=4, help="Parallel workers (default: 4)"
    )
    p_index.add_argument(
        "--auto-workers",
        action="store_true",
        help="Use hybrid calibration (static baseline + dynamic adjustment)",
    )
    p_index.add_argument(
        "--recalibrate", action="store_true", help="Run static calibration before indexing"
    )
    p_index.add_argument(
        "--calibration-rounds",
        type=int,
        default=2,
        help="Calibration rounds per candidate worker count",
    )
    p_index.add_argument(
        "--max-workers", type=int, default=8, help="Upper worker cap for auto/recalibration"
    )
    p_index.add_argument(
        "--watch", action="store_true", help="Watch directory and auto-reindex on file changes"
    )
    p_index.add_argument(
        "--debounce",
        type=int,
        default=500,
        help="Debounce delay in ms for watch mode (default: 500)",
    )
    p_index.add_argument(
        "--no-treesitter",
        action="store_true",
        help="Force regex-based code processing (skip tree-sitter)",
    )
    p_index.add_argument(
        "--reindex-all",
        action="store_true",
        dest="reindex_all",
        help="Reindex every directory registered in ~/.tokenpak/vault.yaml",
    )
    p_index.add_argument(
        "--reindex-path",
        dest="reindex_path",
        default=None,
        metavar="PATH",
        help="Reindex a single directory registered in ~/.tokenpak/vault.yaml",
    )
    p_index.set_defaults(func=cmd_index)

    p_search = sub.add_parser("search", help="Search indexed content")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--budget", type=int, default=8000)
    p_search.add_argument("--top-k", type=int, default=10)
    p_search.add_argument(
        "--gaps",
        default=DEFAULT_GAPS_PATH,
        help="Path to gaps.json for miss-based retrieval expansion",
    )
    p_search.add_argument(
        "--inject-refs",
        action="store_true",
        help="Enable compile-time reference injection (GitHub, URLs)",
    )
    p_search.set_defaults(func=cmd_search)

    p_stats = sub.add_parser(
        "stats",
        help="Show live proxy statistics or recent local receipts",
        description="Show live proxy statistics. If the proxy is offline, read up to 100 local receipts.",
    )
    p_stats.add_argument(
        "--local", action="store_true", help="Read saved receipts without contacting the proxy"
    )
    p_stats.add_argument(
        "--db",
        dest="monitor_db",
        metavar="PATH",
        help="Read a specific monitor database (implies --local)",
    )
    p_stats.add_argument("--raw", "--json", action="store_true", help="Output as JSON")
    p_stats.set_defaults(func=cmd_stats)

    p_models = sub.add_parser("models", help="Show per-model usage and efficiency breakdown")
    p_models.add_argument(
        "model",
        nargs="?",
        default=None,
        help="Show details for a specific model (partial match, e.g. 'sonnet', 'gpt-4')",
    )
    p_models.add_argument(
        "--raw", action="store_true", help="Output a JSON list, empty if no models match"
    )
    p_models.set_defaults(func=cmd_models)

    p_serve = sub.add_parser("serve", help="Start monitoring proxy or telemetry server")
    # default=None, not 8766: cmd_serve must be able to tell "user passed a
    # port" from "user passed nothing". With a concrete default, honouring
    # the flag would silently override TOKENPAK_PORT and the config file's
    # `port` key on every unflagged run (see _resolve_serve_port).
    p_serve.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override TOKENPAK_PORT, the saved proxy port or the default 8766",
    )
    p_serve.add_argument("--telemetry", action="store_true", help="Start telemetry ingest server")
    p_serve.add_argument("--ingest", action="store_true", help="Start Phase 5A ingest API server")
    p_serve.add_argument("--workers", type=int, default=1, help="Number of uvicorn workers")
    p_serve.add_argument(
        "--profile",
        choices=["safe", "balanced", "aggressive", "agentic", "transparent", "minimal"],
        default=None,
        help=(
            "Workflow profile for this proxy process "
            "(default: TOKENPAK_PROFILE, the saved profile or balanced)"
        ),
    )
    p_serve.add_argument(
        "--stats-footer",
        action="store_true",
        default=False,
        help=(
            "Print a per-request token-savings receipt (estimated dollars) "
            "in the proxy terminal (default: off)"
        ),
    )
    p_serve.add_argument(
        "--shutdown-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "Seconds to wait for in-flight requests to complete before forcing shutdown "
            "(default: 30, or TOKENPAK_SHUTDOWN_TIMEOUT env var)"
        ),
    )
    p_serve.add_argument(
        "--safe",
        action="store_true",
        default=False,
        help=(
            "Apply legacy safety compatibility settings for this process; "
            "does not toggle default HTTP body compaction."
        ),
    )
    p_serve.set_defaults(func=cmd_serve)

    p_monitor = sub.add_parser("monitor", help="Start the live monitor dashboard")
    p_monitor.add_argument("--port", type=int, default=8767, help="Dashboard port (default: 8767)")
    p_monitor.set_defaults(func=cmd_monitor)

    p_bench = sub.add_parser(
        "benchmark", help="Benchmark compression performance on sample or real data"
    )
    p_bench.add_argument(
        "directory",
        nargs="?",
        default=None,
        help="Directory to benchmark (used with --latency mode)",
    )
    p_bench.add_argument("--file", default=None, metavar="PATH", help="Benchmark a specific file")
    p_bench.add_argument(
        "--samples",
        action="store_true",
        help="Use built-in sample data (default when no file/directory given)",
    )
    p_bench.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output results as JSON"
    )
    p_bench.add_argument(
        "--latency",
        action="store_true",
        help="Run latency/indexing benchmark instead of compression benchmark",
    )
    p_bench.add_argument(
        "--iterations", type=int, default=3, help="Iterations for latency benchmark (default: 3)"
    )
    p_bench.add_argument(
        "--compare", action="store_true", help="Compare baseline vs optimized (latency mode only)"
    )
    p_bench.set_defaults(func=cmd_benchmark)

    p_cal = sub.add_parser("calibrate", help="Calibrate best worker count for this host")
    p_cal.add_argument("directory", help="Directory to sample for calibration")
    p_cal.add_argument("--max-workers", type=int, default=8)
    p_cal.add_argument("--rounds", type=int, default=2)
    p_cal.set_defaults(func=cmd_calibrate)

    p_doctor = sub.add_parser("doctor", help="Run system diagnostics")
    p_doctor.add_argument("--fix", action="store_true", help="Auto-fix issues where possible")
    p_doctor.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output results as machine-readable JSON",
    )
    p_doctor.add_argument(
        "--fleet", action="store_true", help="Check all agents in ~/.tokenpak/fleet.yaml"
    )
    p_doctor.add_argument(
        "--deploy", action="store_true", help="Push latest doctor to all agents (use with --fleet)"
    )
    p_doctor.add_argument(
        "--verbose", "-v", action="store_true", help="Show extra detail for each check"
    )
    p_doctor.add_argument(
        "--claude-code",
        dest="claude_code",
        action="store_true",
        help="Run Claude Code integration checks (ENABLE_TOOL_SEARCH, mode, IDE detection)",
    )
    p_doctor.add_argument(
        "--conformance",
        dest="conformance",
        action="store_true",
        help="Run TokenPak Protocol self-conformance checks (alias for `tokenpak protocol conformance`)",
    )
    p_doctor.add_argument(
        "--lifecycle",
        dest="lifecycle",
        action="store_true",
        help="Show only the compact lifecycle summary (installed/setup/routed/proxy/update)",
    )
    p_doctor.set_defaults(func=cmd_doctor)

    p_diagnose = sub.add_parser("diagnose", help="Health check — config, vault, cache, proxy, disk")
    p_diagnose.add_argument(
        "--json", dest="json_output", action="store_true", default=False, help="Output as JSON"
    )
    p_diagnose.add_argument("--verbose", action="store_true", default=False, help="Verbose output")
    p_diagnose.set_defaults(func=cmd_diagnose)

    p_dashboard = sub.add_parser(
        "dashboard", help="Real-time health dashboard (TUI) or public web URL"
    )
    p_dashboard.add_argument("--fleet", action="store_true", help="Show fleet-wide summary (TUI)")
    p_dashboard.add_argument(
        "--json",
        dest="json_export",
        action="store_true",
        help="Export dashboard as JSON (non-interactive)",
    )
    p_dashboard.add_argument(
        "--layout",
        choices=("home", "dispatch", "spend", "debug", "fleet"),
        default="home",
        help="Select read-only cockpit layout for terminal or JSON output",
    )
    p_dashboard.add_argument(
        "--public",
        action="store_true",
        help="Advanced: show the URL for other computers, and the token",
    )
    p_dashboard.add_argument(
        "--show-token",
        dest="show_token",
        action="store_true",
        help="Display current dashboard token",
    )
    p_dashboard.add_argument(
        "--new-token", dest="new_token", action="store_true", help="Regenerate dashboard token"
    )
    p_dashboard_sub = p_dashboard.add_subparsers(dest="dashboard_action", metavar="<action>")
    p_dashboard_connect = p_dashboard_sub.add_parser(
        "connect",
        help="Open a remote dashboard through an SSH local tunnel",
        description="Open a remote dashboard through an SSH local tunnel.",
    )
    p_dashboard_connect.add_argument("host", help="SSH host or user@host to connect to")
    p_dashboard_connect.add_argument(
        "--remote-port",
        type=int,
        default=8766,
        help="Remote dashboard port",
    )
    p_dashboard_connect.add_argument(
        "--local-port",
        default="auto",
        help="Local listener port, or 'auto' to start at 8766 and choose the next free port",
    )
    p_dashboard_connect.add_argument(
        "--ssh-user",
        default=None,
        help="SSH username when HOST does not include user@",
    )
    p_dashboard_connect.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        default=True,
        help="Open the dashboard URL in the default browser",
    )
    p_dashboard_connect.add_argument(
        "--no-open",
        dest="open_browser",
        action="store_false",
        help="Print the dashboard URL without opening a browser",
    )
    p_dashboard_connect.add_argument(
        "--health-timeout",
        type=float,
        default=20.0,
        help="Seconds to wait for /health to report OK",
    )
    p_dashboard_connect.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output connection result as JSON",
    )
    p_dashboard_disconnect = p_dashboard_sub.add_parser(
        "disconnect",
        help="Close a dashboard SSH local tunnel",
        description="Close a dashboard SSH local tunnel.",
    )
    p_dashboard_disconnect.add_argument("host", help="SSH host or user@host to disconnect")
    p_dashboard_disconnect.add_argument(
        "--ssh-user",
        default=None,
        help="SSH username when HOST does not include user@",
    )
    p_dashboard_disconnect.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output disconnect result as JSON",
    )

    p_dashboard.set_defaults(func=cmd_dashboard)

    p_preview = sub.add_parser(
        "preview", help="Preview compression dry-run (estimated token savings, nothing is sent)"
    )
    p_preview.add_argument(
        "input", nargs="?", default=None, help="Input text to preview (or reads from stdin)"
    )
    p_preview.add_argument("--file", type=str, help="Read input from file instead of command line")
    p_preview.add_argument(
        "--raw", action="store_true", help="Show raw compression output (no formatting)"
    )
    p_preview.add_argument("--verbose", action="store_true", help="Show detailed block breakdown")
    p_preview.add_argument("--json", action="store_true", help="Output as JSON (machine-readable)")
    p_preview.set_defaults(func=cmd_preview)

    p_agg = sub.add_parser("aggregate", help="Aggregate request ledger across machines")
    p_agg.add_argument("--since", default="7d", help="Time window, e.g. 7d, 24h, 30m, or ISO date")
    p_agg.add_argument("--json", dest="as_json", action="store_true", help="JSON output")
    p_agg.set_defaults(func=cmd_aggregate)

    p_req = sub.add_parser("requests", help="Live request explorer")
    p_req.add_argument("action", nargs="?", default="tail", help="tail | show | <request_id>")
    p_req.add_argument("request_id", nargs="?", help="Request id (for show)")
    p_req.add_argument("--limit", "-n", type=int, default=10, help="Number of rows to show")
    p_req.add_argument("--once", action="store_true", help="Print once and exit")
    p_req.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print one snapshot of request metadata from requests.jsonl and exit",
    )
    p_req.set_defaults(func=cmd_requests)

    p_attr = sub.add_parser("attribution", help="View savings by agent/skill/model")
    p_attr.add_argument("--days", type=int, default=7, help="Number of days (default 7)")
    p_attr.add_argument("--agent", type=str, help="Filter by agent name")
    p_attr.add_argument("--model", type=str, help="Filter by model")
    p_attr.add_argument("--json", dest="as_json", action="store_true", help="JSON output")
    p_attr.set_defaults(func=cmd_attribution)

    p_explain = sub.add_parser("explain", help="Explain what a workflow profile sets")
    p_explain.add_argument(
        "--profile",
        type=str,
        default=None,
        help="Profile name (minimal|safe|balanced|aggressive|agentic|transparent); omit to show all",
    )
    p_explain.set_defaults(func=cmd_explain)

    p_timeline = sub.add_parser("timeline", help="View savings trend over 7/30 days")
    p_timeline.add_argument("--days", type=int, default=7, help="Number of days (default 7)")
    p_timeline.add_argument("--chart", action="store_true", help="Show ASCII sparkline chart")
    p_timeline.add_argument("--json", dest="as_json", action="store_true", help="JSON output")
    p_timeline.set_defaults(func=cmd_timeline)

    _build_trigger_parser(sub)
    _build_cost_parser(sub)
    _build_budget_parser(sub)
    _build_forecast_parser(sub)
    _build_goals_parser(sub)
    _build_lock_parser(sub)
    _build_agent_parser(sub)
    _build_replay_parser(sub)
    _build_status_parser(sub)
    _build_upgrade_parser(sub)
    _build_usage_parser(sub)
    _build_savings_parser(sub)
    _build_recommendations_parser(sub)
    _build_compare_parser(sub)
    _build_leaderboard_parser(sub)
    _build_report_parser(sub)
    _build_alerts_parser(sub)
    _build_alerts_cmd_parser(sub)
    _build_debug_parser(sub)
    _build_demo_parser(sub)
    _build_diff_parser(sub)
    _build_run_parser(sub)
    _build_macro_parser(sub)
    _build_fingerprint_parser(sub)
    _build_learn_parser(sub)
    _build_user_template_parser(sub)
    _build_version_parser(sub)
    _build_update_parser(sub)
    _build_uninstall_parser(sub)
    _build_cleanup_parser(sub)
    _build_config_mgmt_parser(sub)
    _build_fleet_parser(sub)
    _build_compress_parser(sub)
    _build_optimize_parser(sub)
    _build_last_parser(sub)
    _build_prune_parser(sub)
    _build_retrieval_parser(sub)
    _build_claude_parser(sub)
    _build_codex_parser(sub)
    _build_gemini_parser(sub)
    _build_creds_parser(sub)
    _build_pak_parser(sub)
    _build_cache_audit_parser(sub)
    _build_reroute_parser(sub)
    from tokenpak.cli.commands.context import build_context_parser

    build_context_parser(sub)
    _build_protocol_parser(sub)
    _build_features_parser(sub)
    _build_dispatch_parser(sub)
    _build_home_parser(sub)
    _build_prove_parser(sub)
    _build_test_parser(sub)
    _build_telemetry_parser(sub)
    _build_statusline_parser(sub)

    # --- Stub parsers for commands advertised in help/registry but not yet wired ---
    _build_stub_parsers(sub)

    return parser


def _get_active_providers(health: HealthPayload) -> list[str]:
    """Extract active provider names from health endpoint circuit breakers."""
    cbs = health.get("circuit_breakers", {})
    providers = cbs.get("providers", {})
    if not providers:
        return []
    # All providers with circuit breakers are "active" in the proxy config
    return sorted([provider for provider in providers if provider])


def _get_cache_hit_rate(cache: CachePayload) -> float | None:
    """Calculate cache hit rate, preserving no-observation as unavailable."""
    if not cache:
        return None
    hits = cache.get("cache_hits")
    misses = cache.get("cache_misses")
    if (
        not isinstance(hits, (int, float))
        or isinstance(hits, bool)
        or not isinstance(misses, (int, float))
        or isinstance(misses, bool)
    ):
        return None
    total = hits + misses
    return (hits / total * 100) if total > 0 else None


def _cmd_status_legacy(args: CommandArgs) -> None:
    """Show system status — legacy technical output (now accessible via --full)."""
    import math

    mode = resolve_mode(args)
    fmt = OutputFormatter("Status", mode=mode, minimal=getattr(args, "minimal", False))

    # Fetch live proxy data
    health = cast(HealthPayload | None, _proxy_get("/health"))
    stats = cast(StatsPayload | None, _proxy_get("/stats"))
    cache = cast(CachePayload | None, _proxy_get("/cache-stats"))
    cbs = _json_object(health.get("circuit_breakers")) if health else {}
    providers = {}
    for name, record in _json_object(cbs.get("providers")).items():
        state = _json_object(record).get("state")
        if (
            name
            and not any("\ud800" <= char <= "\udfff" for char in name)
            and isinstance(state, str)
            and state in {"closed", "open", "half_open"}
        ):
            providers[name] = state
    active_providers = sorted(providers)

    if mode == OutputMode.RAW:
        # The health decoder accepts non-finite constants. Render them as
        # unavailable throughout the decoded object, including unknown fields.
        pending: list[dict[Any, object] | list[object]] = (
            [_json_object(health)] if health is not None else []
        )
        while pending:
            container = pending.pop()
            keys = range(len(container)) if isinstance(container, list) else container
            for key in keys:
                value = container[key]
                if isinstance(value, (dict, list)):
                    pending.append(value)
                elif isinstance(value, float) and not math.isfinite(value):
                    container[key] = None
        print(
            fmt.raw(
                {
                    "section": "status",
                    "proxy": health,
                    "stats": stats.get("session") if stats else None,
                    "cache": cache,
                    "active_providers": active_providers,
                    "cache_hit_rate": _get_cache_hit_rate(cache) if cache else None,
                }
            )
        )
        return

    print(fmt.header())
    print()

    if health:
        session_value = stats.get("session") if stats else None
        s = session_value if isinstance(session_value, dict) else None

        def _number(container: Mapping[str, object] | None, key: str) -> int | float | None:
            value = container.get(key) if container is not None else None
            return (
                value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
            )

        def _count(value: int | float | None) -> str:
            return f"{int(value):,}" if value is not None else "unknown"

        def _cost(value: int | float | None) -> str:
            return f"${float(value):.4f}" if value is not None else "unknown"

        uptime_value = health.get("uptime_seconds")
        uptime_str = "unknown"
        if isinstance(uptime_value, (int, float)) and not isinstance(uptime_value, bool):
            try:
                uptime_s = float(uptime_value)
            except OverflowError:
                pass
            else:
                if math.isfinite(uptime_s):
                    h, rem = divmod(max(0, int(uptime_s)), 3600)
                    m = rem // 60
                    uptime_str = f"{h}h {m:02d}m" if h else f"{m}m"

        def health_count(key: str) -> int | float | str:
            value = _number(health, key)
            if value is None or (isinstance(value, float) and not math.isfinite(value)):
                return "unknown"
            return value

        # Proxy status line
        print(
            fmt.signal(
                FS.ENABLED,
                f"Proxy: running ({_proxy_base_url()})",
                tone="info",
            )
        )
        print(f"  Uptime:          {uptime_str}")
        print(f"  Requests:        {health_count('requests_total')}")
        print(f"  Errors:          {health_count('requests_errors')}")
        print(f"  Compilation:     {(stats or {}).get('compilation_mode', 'unknown')}")
        print()

        # Active Providers (NEW)
        if active_providers:
            providers_str = ", ".join(active_providers)
            print(
                fmt.signal(
                    FS.ENABLED,
                    f"Providers: {len(active_providers)} active ({providers_str})",
                    tone="info",
                )
            )
        else:
            print(fmt.signal(FS.DISABLED, "Providers: none configured", tone="warn"))
        print()

        # Token savings
        inp = _number(s, "input_tokens")
        sent = _number(s, "sent_input_tokens")
        saved = _number(s, "saved_tokens")
        protected = _number(s, "protected_tokens")
        pct = saved / inp * 100 if inp is not None and inp > 0 and saved is not None else None
        pct_text = f"{pct:.1f}%" if pct is not None else "unknown"
        print(f"  Tokens in:       {_count(inp)}")
        print(f"  Tokens sent:     {_count(sent)}")
        print(f"  Tokens saved:    {_count(saved)} ({pct_text})")
        print(f"  Protected:       {_count(protected)}")
        print()

        # Cost
        cost = _number(s, "cost")
        cost_saved = _number(s, "cost_saved")
        print(f"  Cost:            {_cost(cost)}")
        if cost_saved is not None:
            print(f"  Cost saved:      {_cost(cost_saved)}")
        print()

        # Compact savings status bar — prefer today's stats over session stats.
        today_value = stats.get("today") if stats else None
        _today = today_value if isinstance(today_value, dict) else None
        _today_input = _number(_today, "input_tokens")
        _today_compressed = _number(_today, "compressed_tokens")
        _today_cache_read = _number(_today, "cache_read_tokens")
        _today_total_saved_tok = (
            _today_compressed + _today_cache_read
            if _today_compressed is not None and _today_cache_read is not None
            else None
        )

        # Compression % from today's data
        _avg_compression = (
            _today_compressed / _today_input * 100
            if _today_input is not None and _today_input > 0 and _today_compressed is not None
            else None
        )

        # Token count formatter: K/M/raw
        def _fmt_tokens(n: float) -> str:
            if n >= 1_000_000:
                return f"{n / 1_000_000:.1f}M"
            if n >= 1_000:
                return f"{n // 1_000}K"
            return str(n)

        # Cost saved from DB (injected by get_savings_report, read below)
        _db_cost_saved: float | None = None
        try:
            from .telemetry.query_dsl import get_savings_report as _gsr

            _db_report = _gsr(days=1)
            _db_cost_saved = float(_db_report.savings_amount) if _db_report else None
        except Exception:
            pass

        _savings_parts = []
        if _avg_compression is not None and _avg_compression > 0:
            _savings_parts.append(f"{_avg_compression:.1f}% avg compression")
        if _today_total_saved_tok is not None and _today_total_saved_tok > 0:
            _savings_parts.append(f"{_fmt_tokens(_today_total_saved_tok)} tokens saved today")
        if _db_cost_saved is not None and _db_cost_saved > 0:
            _savings_parts.append(f"~${_db_cost_saved:.2f} saved today")

        if _savings_parts:
            print(f"  💰 Savings: {' | '.join(_savings_parts)}")
        elif stats is None and _db_cost_saved is None:
            print("  💰 Savings: unavailable (stats endpoint not available)")
        else:
            print("  💰 Savings: no data yet (run some requests first)")
        print()

        # Today's savings (from telemetry DB)
        try:
            from .telemetry.query_dsl import get_savings_report

            _daily = get_savings_report(days=1)
            if _daily.savings_amount > 0 or _daily.total_cost > 0:
                _daily_hit = (
                    f"{_daily.cache_hit_rate * 100:.0f}% cache hit"
                    if _daily.cache_hit_rate > 0
                    else ""
                )
                _daily_suffix = f" ({_daily_hit})" if _daily_hit else ""
                print(f"  📅 Today's savings: ${_daily.savings_amount:.2f}{_daily_suffix}")
            else:
                print("  📅 Today's savings: $0.00")
            print()
        except Exception:
            pass

        # Cache (with NEW cache hit rate display)
        if cache:
            hits = _number(cache, "cache_hits")
            misses = _number(cache, "cache_misses")
            hit_rate = _get_cache_hit_rate(cache)
            read_tokens = _number(cache, "cache_read_tokens")
            if hits is None or misses is None:
                print("  Cache hit rate:  unavailable")
            elif hit_rate is None:
                print("  Cache hit rate:  no cache observations yet")
            else:
                print(
                    f"  Cache hit rate:  {hit_rate:.0f}% "
                    f"({_count(hits)} hits / {_count(misses)} misses)"
                )
            print(f"  Cache reads:     {_count(read_tokens)} tokens")
            miss_reasons = cache.get("miss_reasons", {})
            if miss_reasons and any(v > 0 for v in miss_reasons.values()):
                reasons = [f"{k}={v}" for k, v in miss_reasons.items() if v > 0]
                print(f"  Miss reasons:    {', '.join(reasons)}")
            print()

        # Budget tracking (local DB)
        try:
            from tokenpak.telemetry.budget import BudgetTracker

            tracker = BudgetTracker()
            budget_rows = []
            for period in ("daily", "monthly"):
                status = tracker.get_status(period)
                if status:
                    budget_rows.append(
                        (
                            f"{period.capitalize()} budget",
                            f"${status.spent_usd:.4f} / ${status.limit_usd:.2f} ({status.percent_used:.1f}%)",
                        )
                    )
            if budget_rows:
                print(fmt.kv(budget_rows))
        except Exception:
            pass

        # Circuit breakers
        if providers:
            cb_parts = [
                f"{provider} {'🔴' if state == 'open' else '✅'}"
                for provider, state in providers.items()
            ]
            print(f"  Circuits:        {' | '.join(cb_parts)}")
    else:
        print(fmt.signal(FS.DISABLED, "Proxy: not reachable", tone="warn"))
        print("  Run `tokenpak serve` or check if proxy.py is running.")
        print()


def cmd_status(args: CommandArgs) -> None:
    """Show savings-first status (default) with optional drill-down views."""
    is_full = getattr(args, "full", False)
    is_json = getattr(args, "as_json", False)
    is_minimal = getattr(args, "minimal", False)
    no_meme = getattr(args, "no_meme", False)
    by_source = getattr(args, "by_source", False)
    by_provider = getattr(args, "by_provider", False)
    tip_cache = getattr(args, "tip_cache", False)

    from tokenpak.cli.commands import status as status_surface

    session_id = getattr(args, "session_id", "")
    one_line = getattr(args, "one_line", False)
    watch = getattr(args, "watch", False)
    proxy_url = _proxy_base_url()
    if watch:
        from tokenpak.cli._ui import run_status_watch

        run_status_watch(
            proxy_url,
            session_id=session_id,
            interval=float(getattr(args, "interval", 2.0) or 2.0),
            once=bool(getattr(args, "once", False)),
        )
        return
    if one_line:
        if any(
            (
                is_full,
                is_json,
                is_minimal,
                tip_cache,
                by_source,
                by_provider,
                getattr(args, "fleet", False),
                getattr(args, "raw", False),
            )
        ):
            print("tokenpak: --line cannot be combined with other output modes", file=sys.stderr)
            raise SystemExit(2)
        token = status_surface._SELECTED_SESSION.set(session_id)
        try:
            status_surface._print_forecast_line(proxy_url, session_id)
        finally:
            status_surface._SELECTED_SESSION.reset(token)
        return

    # --raw dispatches to legacy (raw JSON mode)
    if getattr(args, "raw", False):
        _cmd_status_legacy(args)
        return

    # Delegate to savings-first status.py
    token = status_surface._SELECTED_SESSION.set(session_id)
    try:
        from tokenpak.cli.commands.status import run as savings_status_run

        savings_status_run(
            proxy_base=proxy_url,
            minimal=is_minimal,
            full=is_full,
            by_source=by_source,
            by_provider=by_provider,
            tip_cache=tip_cache,
            as_json=is_json,
            no_meme=no_meme,
            days=getattr(args, "days", 0),
            hours=getattr(args, "hours", 0),
            fleet=getattr(args, "fleet", False),
            since=getattr(args, "since", None),
        )
    except Exception as e:
        print(f"⚠️  Savings-first status failed ({e}), falling back to legacy output...")
        _cmd_status_legacy(args)

    finally:
        status_surface._SELECTED_SESSION.reset(token)


def cmd_usage(args: CommandArgs) -> int | None:
    """Show model token usage summary."""
    import sqlite3
    from datetime import date
    from math import isfinite

    from .cli.exit_codes import EXIT_USAGE
    from .telemetry.query_dsl import TelemetryUnavailable, get_model_usage

    mode = resolve_mode(args)
    fmt = OutputFormatter("Usage", mode=mode, minimal=getattr(args, "minimal", False))
    days = getattr(args, "days", 30)
    as_json = getattr(args, "as_json", False)
    # The window may reach back to the first calendar date and no further.
    longest = date.today().toordinal()
    if not 1 <= days <= longest:
        message = f"Use a number of days from 1 to {longest}."
        return _report_error("usage", message, as_json, EXIT_USAGE)
    too_large = "Recorded usage totals are too large to report."
    try:
        db = _paths.monitor_db(mode="read")
        if db is None and any(item["exists"] for item in _paths.monitor_db_candidates()):
            return _report_error("usage", "Cannot read the local usage history.", as_json)
        rows = get_model_usage(db, days=days, strict=True) if db is not None else []
        total_in = sum(r.total_input_tokens for r in rows)
        total_out = sum(r.total_output_tokens for r in rows)
        # A non-finite row value also makes its total non-finite.
        figures = [total_in, total_out, total_in + total_out, *(r.avg_latency_ms for r in rows)]
        if not all(not isinstance(value, float) or isfinite(value) for value in figures):
            return _report_error("usage", too_large, as_json)
        if as_json:
            payload = {
                "section": "usage",
                "source": "monitor.db",
                "available": db is not None,
                "days": days,
                "request_count": sum(r.request_count for r in rows),
                "total_input_tokens": total_in,
                "total_output_tokens": total_out,
                "rows": [r.__dict__ for r in rows],
            }
            print(json.dumps(payload, allow_nan=False))
            return None
    except sqlite3.OperationalError as exc:
        # SQLite refuses an integer SUM beyond 64 bits instead of wrapping it.
        overflow = "integer overflow" in str(exc)
        message = too_large if overflow else "Cannot read the local usage history."
        return _report_error("usage", message, as_json)
    except (sqlite3.Error, ValueError, TypeError, OverflowError, OSError, TelemetryUnavailable):
        return _report_error("usage", "Cannot read the local usage history.", as_json)

    if mode == OutputMode.RAW:
        print(fmt.raw({"section": "usage", "days": days, "rows": [r.__dict__ for r in rows]}))
        return None

    total_requests = sum(r.request_count for r in rows)
    total_tokens = sum(r.total_input_tokens + r.total_output_tokens for r in rows)

    if fmt.minimal:
        print(fmt.minimal_line([f"{total_requests} req", f"{total_tokens:,} tok", f"{days}d"]))
        return None

    print(fmt.header())
    print()
    print(
        fmt.kv(
            [
                ("Requests", f"{total_requests:,}"),
                ("Tokens", f"{total_tokens:,}"),
                ("Window", f"{days}d"),
            ]
        )
    )

    if mode == OutputMode.VERBOSE:
        print()
        for r in rows[:10]:
            _report_text(
                f"{FS.ENABLED} {r.model} ({r.provider})  req={r.request_count} in={r.total_input_tokens} out={r.total_output_tokens}"
            )
    return None


def _savings_verification_payload() -> dict[str, object]:
    """Return an honest independent-count check for ``savings --verify``."""
    from .telemetry.tokens_verify import TokenizerUnavailableError, verify_packaged_corpus

    scope_note = (
        "Stored request logs contain counts, not source text. This checks the "
        "TokenPak UTF-8 byte estimator against cl100k_base on a packaged "
        "fixture corpus; it does not recount logged requests."
    )
    try:
        result = verify_packaged_corpus()
    except TokenizerUnavailableError as exc:
        return {
            "available": False,
            "scope": "packaged-fixture-corpus",
            "scope_note": scope_note,
            "reported_method": "utf8-bytes-div-4",
            "independent_method": "tiktoken:cl100k_base",
            "message": str(exc),
        }

    return {
        "available": True,
        "scope": "packaged-fixture-corpus",
        "scope_note": scope_note,
        "reported_method": "utf8-bytes-div-4",
        "independent_method": "tiktoken:cl100k_base",
        "reported_count": result.reported_count,
        "independent_count": result.independent_count,
        "absolute_divergence": result.absolute_divergence,
        "relative_divergence": result.relative_divergence,
    }


def _print_savings_verification(verification: dict[str, object] | None) -> None:
    if verification is None:
        return

    print()
    print("Independent token-count verification")
    print(f"  Scope: {verification['scope_note']}")
    if verification["available"] is not True:
        print(f"  Unavailable: {verification['message']}")
        return

    reported_count = _as_int(verification["reported_count"])
    independent_count = _as_int(verification["independent_count"])
    absolute_divergence = _as_int(verification["absolute_divergence"])
    relative_divergence = _as_float(verification["relative_divergence"])
    print(f"  Reported ({verification['reported_method']}): {reported_count:,}")
    print(f"  Independent ({verification['independent_method']}): {independent_count:,}")
    print(
        f"  Divergence: {absolute_divergence:,} tokens "
        f"({relative_divergence * 100:.1f}% of reported)"
    )


def cmd_savings(args: CommandArgs) -> None:
    """Show compression savings summary."""
    import sqlite3
    from math import isfinite

    from ._json_output import dumps

    mode = resolve_mode(args)
    fmt = OutputFormatter("Savings", mode=mode, minimal=getattr(args, "minimal", False))
    days = getattr(args, "days", 30)
    as_json = getattr(args, "as_json", False)
    verification = _savings_verification_payload() if getattr(args, "verify", False) else None

    # Try monitor.db first (proxy's live data source)
    try:
        monitor_data = _monitor_db_savings(days=days)
        fields = (
            "actual_cost",
            "cache_hit_rate",
            "compressed_tokens",
            "cache_read",
            "total_input",
            "total_output",
        )
        if not isinstance(monitor_data, dict) or not all(
            isinstance(monitor_data.get(field), (int, float))
            and not isinstance(monitor_data.get(field), bool)
            for field in fields
        ):
            monitor_data = None

        # The request count, not the cost, tells an empty history apart.
        observed = monitor_data.get("observations") if monitor_data else None
        priced = monitor_data.get("priced_observations") if monitor_data else None
        recorded = type(observed) is int and observed > 0
        if monitor_data and (
            monitor_data["actual_cost"] > 0 or (recorded and monitor_data["actual_cost"] == 0)
        ):
            cost = monitor_data["actual_cost"]
            actual: float | None = cost
            savings_amount: float | None
            estimated_without: float | None
            savings_pct: float | None
            cache_hit_rate = monitor_data["cache_hit_rate"]
            compressed = monitor_data["compressed_tokens"]
            cache_read = monitor_data["cache_read"]

            if "savings_amount" in monitor_data:
                savings_amount = monitor_data["savings_amount"]
            else:
                total_input = monitor_data["total_input"] + monitor_data["total_output"]
                avg_rate = cost / total_input if total_input > 0 else 0
                savings_amount = (cache_read + compressed) * avg_rate
            estimated_without = cost + savings_amount
            savings_pct = (savings_amount / estimated_without * 100) if estimated_without > 0 else 0
            if type(priced) is int and priced == 0:
                # No request has an estimated price (subscription billing or an
                # unknown route cost), so the dollar figures are unknown, not zero.
                actual = savings_amount = estimated_without = savings_pct = None
        else:
            monitor_data = None
    except (OSError, sqlite3.Error, ValueError, TypeError, ArithmeticError):
        # An unavailable monitor result keeps the existing telemetry fallback.
        monitor_data = None

    if monitor_data is not None:
        if mode == OutputMode.RAW or as_json:
            payload: dict[str, object] = {
                "section": "savings",
                "days": days,
                "actual_cost": actual,
                "savings_amount": savings_amount,
                "savings_pct": savings_pct,
                "cache_hit_rate": cache_hit_rate,
                "estimated_without_compression": estimated_without,
            }
            if verification is not None:
                payload["verification"] = verification
            print(dumps(payload))
            return

        # No request had an estimated price, or their total cannot be counted.
        unknown = estimated_without is None or not isfinite(estimated_without)
        if fmt.minimal:
            cells = ["n/a", "n/a"] if unknown else [f"{savings_pct:.1f}%", f"${savings_amount:.2f}"]
            print(fmt.minimal_line([*cells, f"{days}d"]))
            _print_savings_verification(verification)
            return

        print(fmt.header())
        print()
        print(
            fmt.kv(
                [
                    ("Actual Cost (est.)", "n/a" if unknown else f"${actual:.2f}"),
                    ("Est. Baseline", "n/a" if unknown else f"${estimated_without:.2f}"),
                    (
                        "Est. Savings",
                        "n/a" if unknown else f"${savings_amount:.2f} ({savings_pct:.1f}%)",
                    ),
                    ("Cache Hit Rate", f"{cache_hit_rate * 100:.1f}%"),
                    ("Compressed Tokens", f"{compressed:,}"),
                ]
            )
        )
        _print_savings_verification(verification)
        return

    # Fallback to telemetry.db
    from .telemetry.query_dsl import get_savings_report

    report = get_savings_report(days=days)

    if mode == OutputMode.RAW or as_json:
        payload = {"section": "savings", "days": days, **report.__dict__}
        if verification is not None:
            payload["verification"] = verification
        print(fmt.raw(payload))
        return

    if not report.available and (ledger := _paths.monitor_db("read")):
        print(
            f"Cannot read the request ledger, or another program locks it: {ledger}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Check for empty database: no successful request, whatever the cost
    if not report.observations:
        print("No savings data yet. Run your first request through the proxy to start tracking.")
        _print_savings_verification(verification)
        return

    if fmt.minimal:
        print(
            fmt.minimal_line(
                [f"{report.savings_pct:.1f}%", f"${report.savings_amount:.2f}", f"{days}d"]
            )
        )
        _print_savings_verification(verification)
        return

    print(fmt.header())
    print()
    print(
        fmt.kv(
            [
                ("Savings", f"${report.savings_amount:.2f}"),
                ("Savings %", f"{report.savings_pct:.1f}%"),
                ("Actual Cost", f"${report.total_cost:.2f}"),
                ("Baseline", f"${report.estimated_without_compression:.2f}"),
                ("Cache Hit", f"{report.cache_hit_rate * 100:.1f}%"),
            ]
        )
    )

    # Attribution v2 breakdown (additive; only shown when TOKENPAK_ATTRIBUTION_V2 is set)
    try:
        from .services.optimization.attribution_stage import is_attribution_v2_enabled

        if is_attribution_v2_enabled():
            from .core.paths import get_db_path as _get_db_path
            from .telemetry.savings import format_savings_by_source
            from .telemetry.storage import TelemetryDB

            _db_path = _get_db_path("telemetry.db")
            if _db_path.exists():
                _db = TelemetryDB(_db_path)
                _rows = _db.query_savings_by_source(days=days)
                if _rows:
                    from .telemetry.savings import SourceSummary

                    by_source = {
                        r["source"]: SourceSummary(
                            source=r["source"],
                            saved_tokens=r["saved_tokens"],
                            estimated_cost_saved=r["estimated_cost_saved"],
                            cost_available=bool(r["cost_available"]),
                            request_count=r["request_count"],
                            credited_to_tokenpak=bool(r["credited_to_tokenpak"]),
                        )
                        for r in _rows
                    }
                    print()
                    print(format_savings_by_source(by_source, days=days))
    except Exception:
        pass

    _print_savings_verification(verification)


def cmd_compare(args: CommandArgs) -> None:
    """Show before/after cost comparison for last N requests."""

    from .telemetry.pricing_rates import calculate_request_cost_baseline
    from .telemetry.query_dsl import get_recent_events

    limit = getattr(args, "last", 1)
    recent = get_recent_events(limit=limit)

    if not recent:
        print("No recent requests found.")
        return

    # This used to invent its own inputs: cache_read was assumed to be 30% of
    # input ("adjust per actual data"), the request duration defaulted to a
    # hardcoded 5.1s, and the baseline was priced at flat Opus rates for every
    # model. It then printed the difference as "💰 Saved: $X (Y% cheaper)".
    # Every number on the line was constructed, and none was labelled as such.
    #
    # What the store actually records per request: model, billed input, billed
    # output, and the actual cost. There is no per-request cache-read split, so
    # that comparison is not available and is reported as unavailable rather
    # than assumed.
    print("Per-request cost — measured against list-price baseline")
    print("─" * 56)
    print()

    for idx, evt in enumerate(recent[:limit], 1):
        model = str(evt.get("model") or "unknown")
        input_tokens = _as_int(evt.get("input_tokens"))
        output_tokens = _as_int(evt.get("output_tokens"))
        actual_cost = evt.get("cost")

        print(f"Request #{idx}: {model}")
        print(f"  Tokens            {input_tokens:,} in / {output_tokens:,} out  (billed)")

        if input_tokens <= 0 and output_tokens <= 0:
            print("  Cost              unavailable — no billed token counts recorded")
            print()
            continue

        baseline = calculate_request_cost_baseline(
            model, input_tokens, output_tokens, prompt_tokens=input_tokens
        )
        print(
            f"  List-price basis  ${baseline:.4f}  (computed from billed tokens × published rates)"
        )

        if isinstance(actual_cost, (int, float)) and actual_cost >= 0:
            print(f"  Charged           ${float(actual_cost):.4f}  (measured)")
            delta = baseline - float(actual_cost)
            if delta > 0 and baseline > 0:
                print(
                    f"  Difference        ${delta:.4f}  ({delta / baseline * 100:.1f}% below basis)"
                )
            elif delta < 0:
                # Never render a negative saving as a saving.
                print(f"  Difference        ${abs(delta):.4f} above basis")
            else:
                print("  Difference        none")
        else:
            print("  Charged           unavailable — no cost recorded for this request")
            print("  Difference        unavailable")

        print("  Cache split       unavailable — not recorded per request")
        print()


def cmd_leaderboard(args: CommandArgs) -> None:
    """Show per-model efficiency ranking."""
    from .telemetry.query_dsl import get_model_usage, get_savings_report

    days = getattr(args, "days", 1)
    usage = get_model_usage(days=days)
    savings = get_savings_report(days=days)

    if not usage:
        print("No model usage data available.")
        print("Run requests through the proxy to gather metrics.")
        return

    # Every column here used to be a constant.
    #
    #   cost         = Opus list price applied to every model, whatever it was
    #   saved        = cost * 0.35   ("assume 30% cache + 5% compression")
    #   cache_pct    = 96 / 94 / 98, selected by substring-matching the model name
    #   compress_pct = 5.1 / 8.2 / 3.2, likewise
    #
    # so "🏆 Most Efficient" ranked models by which literal the name matched —
    # anything that was not opus or sonnet won at 98%, always — and the table
    # presented all of it as per-model measurement.
    #
    # Per-model compression and savings ARE recorded, in tp_costs; this now
    # reads them. Per-model cache-hit rate is not recorded anywhere, so that
    # column is gone rather than invented.
    from .telemetry.pricing_rates import calculate_request_cost_baseline
    from .telemetry.query_dsl import get_model_compression_breakdown

    measured = {b.model: b for b in get_model_compression_breakdown(days=days)}

    model_stats: list[dict[str, object]] = []
    for u in usage:
        model = u.model or "unknown"
        cost = calculate_request_cost_baseline(model, u.total_input_tokens, u.total_output_tokens)
        obs = measured.get(model)
        model_stats.append(
            {
                "model": model,
                "requests": u.request_count,
                "cost": cost,
                # None means "not measured", and prints as such. It is never 0.
                "saved": (obs.savings_amount if obs is not None else None),
                "tokens_saved": (obs.tokens_saved if obs is not None else None),
            }
        )

    model_stats.sort(key=lambda x: cast(float, x["cost"]), reverse=True)

    print(f"TokenPak model usage — last {days} day(s)")
    _report_text("─" * 62)
    print("Cost is billed tokens priced at published rates. Savings are")
    print("measured from recorded baselines; blank means not measured.")
    print()

    print(f"{'Model':<26} {'Requests':>9} {'Cost':>11} {'Saved':>11}")
    print("-" * 62)
    for stat in model_stats:
        saved = stat["saved"]
        saved_col = f"${saved:>10.4f}" if isinstance(saved, (int, float)) else f"{'—':>11}"
        _report_text(
            f"{cast(str, stat['model']):<26} {cast(int, stat['requests']):>9} "
            f"${cast(float, stat['cost']):>10.4f} {saved_col}"
        )

    # Aggregate savings come from the report that carries the measured-data
    # contract, so "we could not read the store", "nothing measured yet" and
    # "measured zero" stay distinguishable.
    print()
    if not savings.available:
        print("Total savings:  unavailable — telemetry store could not be read")
    elif savings.observations == 0:
        print("Total savings:  not yet measured — no compression observations recorded")
    else:
        print(
            f"Total savings:  ${savings.savings_amount:.4f} "
            f"({savings.savings_pct:.1f}%) over {savings.observations:,} observation(s)"
        )


def cmd_report(args: CommandArgs) -> None:
    """Generate and display daily savings report."""
    from .cli.daily_report import generate_report

    format_type: Literal["terminal", "markdown", "json"] = "terminal"
    if getattr(args, "markdown", False):
        format_type = "markdown"
    elif getattr(args, "json", False):
        format_type = "json"

    report = generate_report(format=format_type)

    if format_type == "json":
        import json as _json

        print(_json.dumps(report, indent=2))
    else:
        print(report)


def cmd_check_alerts(args: CommandArgs) -> None:
    """Evaluate alert rules and return exit code 1 if any fired."""
    from .alerts import check_alerts
    from .alerts.channels import _wait
    from .proxy._retention_policy import _redact_export_value

    deliveries: list = []
    fired = check_alerts(_deliveries=deliveries)

    if not fired:
        print("✅ All alert rules clear")
        sys.exit(0)

    # Print fired alerts
    for rule, value in fired:
        msg = rule.message
        if value is not None and "{value" in msg:
            msg = msg.format(value=value)
        print(f"⚠️ {_redact_export_value(msg)}")

    print(f"\n{len(fired)} alert(s) fired.", flush=True)
    for failed in _wait(deliveries):
        print(f"Alert not sent by {failed}", file=sys.stderr)
    sys.exit(1)


def _build_status_parser(sub: Subparsers) -> None:
    p_status = sub.add_parser("status", help="Show savings report (default) or full system status")
    p_status.add_argument(
        "--line", dest="one_line", action="store_true", help="Compact session forecast"
    )
    p_status.add_argument(
        "--session", dest="session_id", default="", help="Exact native session ID"
    )
    p_status.add_argument("--limit", type=int, default=20, help="Max retry events to show")
    p_status.add_argument("--full", action="store_true", help="Expanded view with all details")
    p_status.add_argument(
        "--by-source",
        dest="by_source",
        action="store_true",
        help="Breakdown by request source (Claude Code, Codex, API, etc.)",
    )
    p_status.add_argument(
        "--by-provider",
        dest="by_provider",
        action="store_true",
        help="Breakdown by provider (Anthropic, OpenAI, Google, etc.)",
    )
    p_status.add_argument(
        "--tpk-cache",
        dest="tip_cache",
        action="store_true",
        help="Show compact TPK cache attribution only",
    )
    p_status.add_argument(
        "--watch",
        action="store_true",
        help="Live split-pane TPK Control-Plane HUD (refreshes every 2s)",
    )
    p_status.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Refresh interval in seconds for --watch (default: 2.0)",
    )
    p_status.add_argument("--once", action="store_true", help=argparse.SUPPRESS)
    p_status.add_argument("--minimal", action="store_true", help="One-line savings summary")
    p_status.add_argument("--json", dest="as_json", action="store_true", help="Full JSON data dump")
    p_status.add_argument("--no-meme", dest="no_meme", action="store_true", help=argparse.SUPPRESS)
    p_status.add_argument(
        "--days", type=int, default=0, help="Filter to last N days (combinable with --hours)"
    )
    p_status.add_argument(
        "--hours", type=int, default=0, help="Filter to last N hours (combinable with --days)"
    )
    p_status.add_argument(
        "--fleet", action="store_true", help="Fleet rollup view — reads rollup_daily"
    )
    p_status.add_argument(
        "--since", default=None, help="With --fleet: window in days, e.g. '7d' (default: 7d)"
    )
    p_status.set_defaults(func=cmd_status)


def _build_usage_parser(sub: Subparsers) -> None:
    p_usage = sub.add_parser("usage", help="Show model usage summary")
    p_usage.add_argument(
        "--days", type=int, default=30, help="Local calendar days including today (default 30)"
    )
    p_usage.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output usage totals and per-model rows as JSON",
    )
    p_usage.set_defaults(func=cmd_usage)


def _build_savings_parser(sub: Subparsers) -> None:
    p_savings = sub.add_parser("savings", help="Show savings summary")
    p_savings.add_argument("--days", type=int, default=30, help="Rolling window in days")
    p_savings.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    p_savings.add_argument(
        "--verify",
        action="store_true",
        help="Cross-check token counting on the packaged fixture corpus",
    )
    p_savings.set_defaults(func=cmd_savings)


def _build_recommendations_parser(sub: Subparsers) -> None:
    """Build `tokenpak recommendations` parser via the modular CLI command."""
    from tokenpak.cli.commands.recommendations import build_parser

    build_parser(sub)


def _build_upgrade_parser(sub: Subparsers) -> None:
    """Build `tokenpak upgrade` parser via the modular CLI command."""
    from tokenpak.cli.commands.upgrade import build_parser

    build_parser(sub)


def _build_compare_parser(sub: Subparsers) -> None:
    """Build compare command parser."""
    p_compare = sub.add_parser("compare", help="Show before/after cost on last request")
    p_compare.add_argument("--last", type=int, default=1, help="Show last N requests (default: 1)")
    p_compare.set_defaults(func=cmd_compare)


def _build_leaderboard_parser(sub: Subparsers) -> None:
    """Build leaderboard command parser."""
    p_leaderboard = sub.add_parser("leaderboard", help="Show per-model efficiency ranking")
    p_leaderboard.add_argument(
        "--days", type=int, default=1, help="Rolling window in days (default: today)"
    )
    p_leaderboard.set_defaults(func=cmd_leaderboard)


def _build_report_parser(sub: Subparsers) -> None:
    """Build report command parser."""
    p_report = sub.add_parser("report", help="Generate daily savings report")
    p_report.add_argument(
        "--markdown", action="store_true", help="Output markdown format (for messaging)"
    )
    p_report.add_argument("--json", action="store_true", help="Output JSON format")
    p_report.set_defaults(func=cmd_report)


def _build_alerts_parser(sub: Subparsers) -> None:
    """Build check-alerts command parser."""
    p_alerts = sub.add_parser("check-alerts", help="Evaluate alert rules and check health")
    p_alerts.set_defaults(func=cmd_check_alerts)


def _cmd_alerts_dispatch(args: CommandArgs) -> None:
    """Dispatch to alerts sub-command."""
    if not hasattr(args, "alerts_cmd") or args.alerts_cmd is None:
        print("Usage: tokenpak alerts <subcommand>")
        print("  test    Send a test alert to a delivery channel")
        import sys

        sys.exit(0)
    args.func(args)


def _cmd_alerts_test(args: CommandArgs) -> None:
    from tokenpak.cli.commands.alerts import cmd_alerts_test

    cmd_alerts_test(args)


def _build_alerts_cmd_parser(sub: Subparsers) -> None:
    """Build alerts command with test subcommand."""
    p = sub.add_parser("alerts", help="Test and manage alert delivery channels")
    asub = p.add_subparsers(dest="alerts_cmd")
    p.set_defaults(func=_cmd_alerts_dispatch)

    p_test = asub.add_parser("test", help="Send a test alert to a delivery channel")
    p_test.add_argument(
        "--channel",
        required=True,
        choices=["webhook", "slack"],
        help="Channel type to test",
    )
    p_test.add_argument("--url", default=None, help="Webhook URL (for --channel webhook)")
    p_test.add_argument(
        "--webhook", default=None, help="Slack incoming-webhook URL (for --channel slack)"
    )
    p_test.set_defaults(func=_cmd_alerts_test)


def _build_debug_parser(sub: Subparsers) -> None:
    """Build debug mode subcommand parser."""
    p_debug = sub.add_parser("debug", help="Toggle verbose debug logging or manage captured traces")
    dsub = p_debug.add_subparsers(dest="debug_cmd", required=False)

    dsub.add_parser("on", help="Enable debug mode").set_defaults(func=cmd_debug_on)
    dsub.add_parser("off", help="Disable debug mode").set_defaults(func=cmd_debug_off)
    dsub.add_parser("status", help="Show debug mode state").set_defaults(func=cmd_debug_status)

    p_list = dsub.add_parser("list", help="List captured debug traces")
    p_list.add_argument("--json", action="store_true", dest="json_out", help="Output as JSON")
    p_list.set_defaults(func=cmd_debug_list)

    p_export = dsub.add_parser("export", help="Decrypt and print a captured trace")
    p_export.add_argument("trace_id", help="Trace ID to export")
    p_export.add_argument("--json", action="store_true", dest="json_out", help="Output as JSON")
    p_export.set_defaults(func=cmd_debug_export)

    p_receipt = dsub.add_parser(
        "receipt", help="Render the Receipt v1 proof object for a recorded request"
    )
    p_receipt.add_argument(
        "request_id",
        nargs="?",
        help="Request ID to render a receipt for (omit to print the support-bundle pointer)",
    )
    p_receipt.add_argument(
        "--raw",
        action="store_true",
        help="Show the receipt without redaction (default: redaction-safe)",
    )
    p_receipt.set_defaults(func=cmd_debug_receipt)

    p_debug.set_defaults(func=lambda a: p_debug.print_help())


def _save_debug(enabled: bool) -> int:
    from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_OK
    from tokenpak.core.config import get_debug_enabled, set_debug_enabled

    try:
        set_debug_enabled(enabled)
    except (OSError, ValueError) as exc:
        print(_display_text(f"✗ {exc}"), file=sys.stderr)
        return EXIT_FAILURE
    if get_debug_enabled() is not enabled:
        print("The setting is saved, but TOKENPAK_DEBUG is set and goes first.")
    return EXIT_OK


def cmd_debug_on(args: CommandArgs) -> int:
    """Enable debug mode."""
    code = _save_debug(True)
    if not code:
        print("✅ Debug mode enabled")
        print("   The proxy prints one line for each request. `tokenpak start` keeps no")
        print("   output: run the proxy with `tokenpak serve` to see the lines.")
        print("   Disable with: tokenpak debug off")
    return code


def cmd_debug_off(args: CommandArgs) -> int:
    """Disable debug mode."""
    code = _save_debug(False)
    if not code:
        print("✅ Debug mode disabled")
    return code


def cmd_debug_status(args: CommandArgs) -> None:
    """Show debug mode state."""
    import os

    from tokenpak.core.config import get_debug_enabled
    from tokenpak.core.config_loader import edit_path

    enabled = get_debug_enabled()
    env_override = os.environ.get("TOKENPAK_DEBUG")

    status = "🟢 ON" if enabled else "⚪ OFF"
    print(f"Debug mode: {status}")

    if env_override is not None:
        print(f"  Source: TOKENPAK_DEBUG env var = {env_override}")
    else:
        print(f"  Source: {edit_path()}")


def cmd_debug_list(args: CommandArgs) -> None:
    """List captured debug traces."""
    import json as _json

    from .debug.capture import list_captures

    captures = list_captures()
    json_out = getattr(args, "json_out", False)

    if json_out:
        print(_json.dumps(captures, indent=2))
        return

    if not captures:
        print("No debug captures found.")
        print("  Set TOKENPAK_DEBUG_CAPTURE=encrypted or TOKENPAK_DEBUG_CAPTURE=hash_only")
        return

    print(f"{'TRACE ID':<40} {'MODE':<12} {'SIZE':>10}  TIMESTAMP")
    print("-" * 80)
    for c in captures:
        ts = c.get("timestamp", "")[:19] if c.get("timestamp") else ""
        print(f"{c['trace_id']:<40} {c['mode']:<12} {c['size_bytes']:>10}  {ts}")
    print(f"\n{len(captures)} capture(s)")


def cmd_debug_export(args: CommandArgs) -> None:
    """Decrypt and print a captured trace."""
    import json as _json

    from .debug.capture import export_capture

    json_out = getattr(args, "json_out", False)
    try:
        record = export_capture(args.trace_id)
    except FileNotFoundError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"❌ Decryption failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if json_out:
        print(_json.dumps(record, indent=2))
        return

    print(f"Trace ID:   {record.get('trace_id', args.trace_id)}")
    print(f"Timestamp:  {record.get('timestamp', '')}")
    print(f"Mode:       {record.get('mode', '')}")
    for k, v in record.items():
        if k in ("trace_id", "timestamp", "mode"):
            continue
        if isinstance(v, dict):
            print(f"\n[{k}]")
            print(_json.dumps(v, indent=2))
        else:
            print(f"{k}: {v}")


def cmd_debug_receipt(args: CommandArgs) -> None:
    """Render the Receipt v1 proof object for a recorded request.

    Thin shim over the already-tested render path
    (`tokenpak.cli.commands.debug._render_request_receipt`). Prints the
    redaction-safe receipt JSON for a recorded request, or a support-bundle
    pointer when the id is missing / no record exists. ``--raw`` shows the
    receipt without redaction.
    """
    from tokenpak.cli.commands.debug import _render_request_receipt

    request_id = getattr(args, "request_id", None)
    redact = not getattr(args, "raw", False)
    print(_render_request_receipt(request_id, redact=redact))


def _build_learn_parser(sub: Subparsers) -> None:
    """Build `tokenpak learn` subcommand parser."""
    p_learn = sub.add_parser("learn", help="Show or reset learned patterns from telemetry")
    lsub = p_learn.add_subparsers(dest="learn_cmd", required=False)
    lsub.add_parser("status", help="Show learned patterns summary").set_defaults(
        func=cmd_learn_status
    )
    lsub.add_parser("reset", help="Clear all learned data").set_defaults(func=cmd_learn_reset)
    p_learn.set_defaults(func=lambda a: p_learn.print_help())


def cmd_learn_status(args: CommandArgs) -> None:
    """Show learned patterns from routing, compression, and context data."""
    from tokenpak.orchestration.learning import cmd_learn_status as _learn_status
    from tokenpak.orchestration.learning import learn

    learn()
    _learn_status()


def cmd_learn_reset(args: CommandArgs) -> None:
    """Clear all learned data."""
    from tokenpak.orchestration.learning import reset

    reset()
    print("✓ Learning store cleared.")


def _build_user_template_parser(sub: Subparsers) -> None:
    """Build `tokenpak template` subcommand parser for local user templates."""
    from .cli.user_templates import (
        cmd_template_add,
        cmd_template_list,
        cmd_template_remove,
        cmd_template_show,
        cmd_template_use,
    )

    p_tmpl = sub.add_parser("template", help="Manage local user prompt templates")
    tsub = p_tmpl.add_subparsers(dest="template_cmd", required=False)

    # list
    tsub.add_parser("list", help="List all saved templates").set_defaults(func=cmd_template_list)

    # add
    p_add = tsub.add_parser("add", help="Add or update a template")
    p_add.add_argument("name", help="Template name")
    p_add.add_argument(
        "--content", default=None, help="Template content (use {{var}} for variables)"
    )
    p_add.set_defaults(func=cmd_template_add)

    # show
    p_show = tsub.add_parser("show", help="Display a template")
    p_show.add_argument("name", help="Template name")
    p_show.set_defaults(func=cmd_template_show)

    # remove
    p_rm = tsub.add_parser("remove", help="Delete a template")
    p_rm.add_argument("name", help="Template name")
    p_rm.set_defaults(func=cmd_template_remove)

    # use
    p_use = tsub.add_parser("use", help="Expand a template with variables")
    p_use.add_argument("name", help="Template name")
    p_use.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Variable substitution (repeatable)",
    )
    p_use.set_defaults(func=cmd_template_use, raw=True)
    p_tmpl.set_defaults(
        func=_bare_help(
            "template",
            "Manage local user prompt templates",
            ["list", "add", "show", "remove", "use"],
        )
    )


# ── Version Control Commands ──────────────────────────────────────────────────

# The proxy ships from the same wheel as the CLI, so the "expected" proxy version
# always equals the installed package version. Derive it from ``tokenpak.__version__``
# (instead of a hardcoded literal) so ``tokenpak version`` stays honest across releases.
# Guard the import: when this module is imported *during* ``tokenpak`` package
# initialization, ``__version__`` may not be bound yet, so fall back to the installed
# package metadata to avoid a circular-import failure.
try:
    from tokenpak import __version__ as PROXY_VERSION
except ImportError:  # pragma: no cover - circular import during package init
    try:
        from importlib.metadata import version as _pkg_version

        PROXY_VERSION = _pkg_version("tokenpak")
    except Exception:
        PROXY_VERSION = "unknown"
_LOCK_FILE = Path.home() / "vault" / "System" / "tokenpak.lock.json"
_TOKENPAK_CFG = _paths.write_home() / "config.json"


def _compute_config_hash(cfg: JsonObject) -> str:
    import hashlib as _hl

    normalized = {k: v for k, v in sorted(cfg.items()) if k != "meta"}
    raw = json.dumps(normalized, sort_keys=True).encode()
    return "sha256:" + _hl.sha256(raw).hexdigest()[:12]


def _local_proxy_url() -> str:
    """The local proxy that ``tokenpak start`` selects, whatever TOKENPAK_PROXY_URL says."""
    from tokenpak.core.runtime._proxy_port import selected_port

    return f"http://127.0.0.1:{selected_port(strict=False)}"


def _get_proxy_version() -> ProxyVersionPayload:
    """Query the proxy ``/health`` endpoint (which carries ``version``). Returns dict or raises."""
    import urllib.request as _ur

    try:
        # `update` restarts the local proxy; TOKENPAK_PROXY_URL may name another one.
        with _ur.urlopen(f"{_local_proxy_url()}/health", timeout=3) as resp:
            return cast(ProxyVersionPayload, _json_object(json.loads(resp.read())))
    except Exception as e:
        return {"error": str(e)}


def _load_lock() -> JsonObject:
    if _LOCK_FILE.exists():
        try:
            return _json_object(json.loads(_LOCK_FILE.read_text()))
        except Exception:
            return {}
    return {}


def _save_lock(lock: JsonObject) -> None:
    _LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    _LOCK_FILE.write_text(json.dumps(lock, indent=2) + "\n")


def _maybe_write_env_stub(*, force: bool) -> None:
    """Write a placeholders-only .env.example under the resolved TokenPak home.

    Scaffold-only: never writes a real .env and never writes credential values.
    """
    from tokenpak import _paths
    from tokenpak.cli.commands.config_env import write_env_stub

    created, target = write_env_stub(_paths.home(), force=force)
    if created:
        print(_display_text(f"Created env template: {target} (placeholders only)"))
    else:
        print(_display_text(f"Env template already exists: {target} (use --force to overwrite)"))


def cmd_config(args: CommandArgs) -> None:
    """Config management: show, init, path."""
    from tokenpak.cli.exit_codes import EXIT_CORRUPT_STATE, EXIT_NOT_CONFIGURED
    from tokenpak.core.config_loader import (
        config_load_error,
        config_read_path,
        get_all,
        write_default_config,
    )

    subcmd = getattr(args, "config_cmd", "show")
    config_path = config_read_path()

    if subcmd == "show":
        from dataclasses import asdict

        try:
            from tokenpak.proxy._sdk_transforms import configured as _sdk_configured
            from tokenpak.proxy.config import profile_settings
            from tokenpak.proxy.spend_guard.policy import _KNOWN_SPEND_GUARD_KEYS
            from tokenpak.proxy.spend_guard.policy import load_config as guard_config

            cfg = {**get_all(), **profile_settings()}
            _sdk_eff = _sdk_configured("tokenpak")
            cfg["features.sdk_tool_ordering"] = (
                "legacy" if _sdk_eff.tool_ordering is None else _sdk_eff.tool_ordering
            )
            cfg["features.sdk_cache_markers"] = (
                "legacy" if _sdk_eff.cache_markers is None else _sdk_eff.cache_markers
            )
        except ValueError as exc:
            print(_display_text(f"✗ {exc}"), file=sys.stderr)
            raise SystemExit(EXIT_NOT_CONFIGURED) from None
        damage = config_load_error()
        if damage is not None:
            print(_display_text(f"✗ {damage[0]} cannot be read: {damage[1]}"), file=sys.stderr)
            raise SystemExit(EXIT_CORRUPT_STATE)
        try:
            guard = asdict(guard_config())
        except (TypeError, ValueError) as exc:
            print(_display_text(f"✗ spend_guard: {exc}"), file=sys.stderr)
        else:
            cfg.update(
                {
                    f"spend_guard.{name}": guard[name]
                    for name in _KNOWN_SPEND_GUARD_KEYS
                    if name in guard
                }
            )
        if args.json:
            print(json.dumps(cfg, indent=2))
        else:
            print(_display_text(f"Config: {config_path}"))
            print(_display_text(f"Exists: {'yes' if config_path.exists() else 'no'}"))
            print()
            # Group by section
            sections: dict[str, list[tuple[str, object]]] = {}
            for k, v in sorted(cfg.items()):
                parts = k.split(".", 1)
                section = parts[0] if len(parts) > 1 else "core"
                if section not in sections:
                    sections[section] = []
                display_key = parts[1] if len(parts) > 1 else k
                sections[section].append((display_key, v))

            for section, items in sorted(sections.items()):
                print(_display_text(f"  [{section}]"))
                for key, val in items:
                    print(_display_text(f"    {key:<30} = {val}"))
                print()

    elif subcmd == "init":
        config_path, created = write_default_config(force=getattr(args, "force", False))
        if created:
            print(_display_text(f"Created: {config_path}"))
        else:
            print(_display_text(f"Config already exists: {config_path}"))
            print("Use --force to overwrite. The old file stays as a copy.")
        if getattr(args, "with_env_stub", False):
            _maybe_write_env_stub(force=getattr(args, "force", False))

    elif subcmd == "path":
        print(_display_text(str(config_path)))


def cmd_config_set(args: CommandArgs) -> int:
    """Write one setting to the configuration file."""
    from tokenpak.cli.commands.config import run_set

    return run_set(args.key, args.value)


def cmd_version(args: CommandArgs) -> None:
    """Show current versions of proxy, config, and CLI."""
    from tokenpak import __version__ as cli_ver

    # CLI version
    print(_display_text(f"TokenPak CLI     : {cli_ver}"))
    print(_display_text(f"Proxy (expected) : {PROXY_VERSION}"))

    # Proxy version (live)
    proxy_info = _get_proxy_version()
    if "error" in proxy_info:
        print(_display_text(f"Proxy (running)  : ✗ not reachable ({proxy_info['error']})"))
    else:
        uptime = proxy_info.get("uptime", 0)
        h, m = divmod(uptime // 60, 60)
        print(
            _display_text(
                f"Proxy (running)  : {proxy_info.get('version', '?')}  uptime={h}h{m:02d}m  python={proxy_info.get('pythonVersion', '?')}"
            )
        )
        print(_display_text(f"Proxy config hash: {proxy_info.get('configHash', '?')}"))

    from tokenpak.core.config_loader import config_read_path

    config_path = config_read_path()
    found = "" if config_path.exists() else "  (not found: the default values apply)"
    print(_display_text(f"Config file      : {config_path}{found}"))

    # config.json meta
    try:
        cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text()))
        meta = _json_object(cfg.get("meta"))
        print(_display_text(f"Config version   : {meta.get('configVersion', 'unknown')}"))
        print(_display_text(f"Config hash      : {meta.get('configHash', 'unknown')}"))
        print(_display_text(f"Last updated     : {meta.get('lastUpdated', 'unknown')}"))
    except FileNotFoundError:
        pass  # Only older versions wrote this file.
    except Exception as e:
        print(_display_text(f"Config           : ✗ could not read ({e})"))

    # Lock file drift check
    lock = _load_lock()
    if lock:
        print(_display_text(f"\nLock file        : {_LOCK_FILE}"))
        print(_display_text(f"  Locked version : {lock.get('proxyVersion', '?')}"))
        print(_display_text(f"  Locked hash    : {lock.get('configHash', '?')}"))
        print(
            _display_text(
                f"  Locked by      : {lock.get('lockedBy', '?')} at {lock.get('lockedAt', '?')}"
            )
        )
        # Drift check
        try:
            cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text()))
            current_hash = _compute_config_hash(cfg)
            if lock.get("configHash") and lock["configHash"] != current_hash:
                print(_display_text("\n  ⚠️  Config drift detected!"))
                print(_display_text(f"  Lock hash    : {lock['configHash']}"))
                print(_display_text(f"  Current hash : {current_hash}"))
                print("  Run `tokenpak config sync` to reconcile.")
            else:
                print(_display_text("  ✓ Config matches lock file"))
        except Exception:
            pass
    else:
        print(_display_text(f"\n  Lock file not found at {_LOCK_FILE}"))


def _tokenpak_is_user_install() -> bool:
    """True when the running tokenpak package lives in the per-user site (``~/.local``)."""
    try:
        import site

        import tokenpak as _tp

        base = (site.getuserbase() or "").replace(os.sep, "/")
        loc = (os.path.dirname(os.path.abspath(_tp.__file__)) or "").replace(os.sep, "/")
        return bool(base) and loc.startswith(base)
    except Exception:
        return False


# ── Update check (cached PyPI version; consumed by `doctor` + update nudge) ────

_UPDATE_NUDGE_TTL_SECONDS = 24 * 60 * 60
_UPDATE_NUDGE_TIMEOUT_SECONDS = 1.5
_KEEP_SKIPPED_VERSION = object()
_KEEP_AUTOMATIC_CHECKS = object()
_UPDATE_NUDGE_EXCLUDED_COMMANDS = frozenset(
    {
        "update",
        "upgrade",
        "menu",
        "requests",
        "start",
        "stop",
        "restart",
        "serve",
        "monitor",
        "dashboard",
        "claude",
        "codex",
    }
)
_MACHINE_OUTPUT_ATTRS = (
    "as_json",
    "export_csv",
    "json",
    "json_export",
    "json_out",
    "json_output",
    "output_json",
    "markdown",
    "minimal",
    "one_line",
    "print_url",
    "quiet",
    "raw",
)
_EXACT_OUTPUT_ATTRS = frozenset(_MACHINE_OUTPUT_ATTRS) - {
    "markdown",
    "minimal",
    "one_line",
    "quiet",
}
_MACHINE_OUTPUT_FORMATS = frozenset({"csv", "json", "jsonl", "markdown", "raw"})


def _machine_output_requested(args: CommandArgs) -> bool:
    """Recognize argparse destinations used for machine-readable output."""
    if any(bool(getattr(args, attr, False)) for attr in _MACHINE_OUTPUT_ATTRS):
        return True
    return str(getattr(args, "format", "")).lower() in _MACHINE_OUTPUT_FORMATS


def _exact_output_requested(args: CommandArgs) -> bool:
    """Whether another program reads the output: each character counts, or it is an error.

    A short or a Markdown output is for people, who can read a plain form.
    """
    if any(bool(getattr(args, attr, False)) for attr in _EXACT_OUTPUT_ATTRS):
        return True
    return str(getattr(args, "format", "")).lower() in _MACHINE_OUTPUT_FORMATS - {"markdown"}


def _is_offline_command(args: CommandArgs) -> bool:
    """A held-request transfer promises to send nothing, and its preview to write nothing."""
    return args.command == "reroute" and getattr(args, "reroute_action", None) == "transfer"


def _update_nudge_suppressed(args: CommandArgs) -> bool:
    """Suppress automatic checks for machine, launcher, offline, and long-running flows."""
    if _machine_output_requested(args) or _is_offline_command(args):
        return True
    if getattr(args, "watch", False):
        return True
    return getattr(args, "trigger_cmd", None) in {"watch", "daemon"}


def _python_for_cached_version(latest: Optional[str], previous: JsonObject) -> Optional[str]:
    """The ``Requires-Python`` to store with *latest*. None if nobody knows it."""
    from tokenpak.core._update_check import LatestVersion

    if latest is None:
        return None
    if isinstance(latest, LatestVersion):
        return latest.requires
    if previous.get("latest") == latest:
        known = previous.get(LATEST_REQUIRES)
        return known if isinstance(known, str) else None
    # The caller has it for this Python. Nothing is known about another one.
    return "==" + ".".join(str(part) for part in sys.version_info[:3])


def _write_update_cache_unlocked(
    path: Path,
    latest: Optional[str],
    *,
    checked_at: Optional[float] = None,
    skipped_version: object = _KEEP_SKIPPED_VERSION,
    skipped_at: Optional[float] = None,
    automatic_checks: object = _KEEP_AUTOMATIC_CHECKS,
) -> None:
    """Persist cache state while the caller holds ``_update_cache_lock``."""
    previous = _read_update_cache_state(path)
    payload: JsonObject = {
        "checked_at": float(time.time() if checked_at is None else checked_at),
        "latest": latest,
    }
    requires = _python_for_cached_version(latest, previous)
    if requires is not None:
        payload[LATEST_REQUIRES] = requires
    if automatic_checks is _KEEP_AUTOMATIC_CHECKS:
        automatic_checks = previous.get("automatic_checks")
    if isinstance(automatic_checks, bool):
        payload["automatic_checks"] = automatic_checks
    if skipped_version is _KEEP_SKIPPED_VERSION:
        skipped_version = previous.get("skipped_version")
    if skipped_version:
        payload["skipped_version"] = str(skipped_version)
        payload["skipped_at"] = (
            float(skipped_at)
            if skipped_at is not None
            else previous.get("skipped_at", payload["checked_at"])
        )

    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _write_update_cache(
    latest: Optional[str],
    *,
    checked_at: Optional[float] = None,
    skipped_version: object = _KEEP_SKIPPED_VERSION,
    skipped_at: Optional[float] = None,
    automatic_checks: object = _KEEP_AUTOMATIC_CHECKS,
) -> None:
    """Atomically persist update state without breaking the invoking command."""
    try:
        with _update_cache_lock() as path:
            _write_update_cache_unlocked(
                path,
                latest,
                checked_at=checked_at,
                skipped_version=skipped_version,
                skipped_at=skipped_at,
                automatic_checks=automatic_checks,
            )
    except Exception:
        return


def _automatic_update_checks_enabled() -> Optional[bool]:
    """Return saved consent: ``True``/``False``, or ``None`` when undecided."""
    value = _read_update_cache_state().get("automatic_checks")
    return value if isinstance(value, bool) else None


def _set_automatic_update_checks(enabled: bool) -> bool:
    """Persist automatic-check consent without issuing or fabricating a check."""
    try:
        with _update_cache_lock() as path:
            state = _read_update_cache_state(path)
            latest_value = state.get("latest")
            _write_update_cache_unlocked(
                path,
                latest_value if isinstance(latest_value, str) else None,
                checked_at=_as_float(state.get("checked_at")),
                automatic_checks=bool(enabled),
            )
        return True
    except Exception:
        return False


def _mark_update_skipped(latest: str) -> None:
    """Suppress the nudge for exactly ``latest`` while allowing newer nudges."""
    now = time.time()
    _write_update_cache(
        latest,
        checked_at=now,
        skipped_version=latest,
        skipped_at=now,
    )


def _fetch_latest_pypi_version(timeout: float = 5.0) -> str:
    """Delegate to the privacy-bounded core PyPI metadata primitive."""
    from tokenpak.core._update_check import fetch_latest_pypi_version

    return fetch_latest_pypi_version(timeout=timeout)


def _newer_release_notice(latest: Optional[str], current: str) -> str:
    """One line about a newer release that this Python cannot install, or nothing."""
    from packaging.version import Version

    from tokenpak.core._update_check import LatestVersion

    if isinstance(latest, LatestVersion) and latest.newer:
        if Version(latest.newer) > Version(current):
            return latest.notice
    return ""


def _latest_for_update_nudge(
    now: Optional[float] = None,
) -> Tuple[Optional[str], JsonObject]:
    """Return cached/fresh PyPI state with one automatic attempt per 24 hours."""
    now = time.time() if now is None else now
    try:
        with _update_cache_lock() as path:
            state = _read_update_cache_state(path)
            # Revalidate durable consent while holding the same cross-process
            # lock used by --disable-checks.  A caller that observed stale
            # consent before acquiring this lock must not issue a request after
            # another process has completed the disable operation.
            if state.get("automatic_checks") is not True:
                return None, state
            checked_at = _as_float(state.get("checked_at"))
            latest_value = state.get("latest")
            latest = latest_value if isinstance(latest_value, str) else None
            age = now - checked_at
            # An entry of an older TokenPak does not name its Python: it offers nothing,
            # but its request counts, because the user allowed one in 24 hours.
            fits = bool(latest and _cached_version_fits(state))
            if checked_at > 0 and 0 <= age < _UPDATE_NUDGE_TTL_SECONDS:
                return latest if fits else None, state

            # Record before the request: failures and crashes are cached too.
            _write_update_cache_unlocked(path, None, checked_at=now)
            try:
                latest = _fetch_latest_pypi_version(timeout=_UPDATE_NUDGE_TIMEOUT_SECONDS)
            except Exception:
                return None, _read_update_cache_state(path)

            _write_update_cache_unlocked(path, latest, checked_at=now)
            return latest, _read_update_cache_state(path)
    except Exception:
        return None, _read_update_cache_state()


def _update_nudge_allowed(command: str, machine_output: bool = False) -> bool:
    """Return whether this invocation may perform an interactive update prompt."""
    if machine_output or command in _UPDATE_NUDGE_EXCLUDED_COMMANDS:
        return False
    if _update_nudge_opted_out() or _no_tui():
        return False
    if os.environ.get("TOKENPAK_NONINTERACTIVE") or os.environ.get("CI"):
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _prompt_for_update_check_consent() -> bool:
    """Request and persist first-run consent before any automatic PyPI check."""
    print("\nTokenPak can check PyPI once per day for new releases.")
    print("    The check sends no TokenPak project, prompt, completion, usage, credential,")
    print("    file, tool-inventory, vault, or proxy-log data.")
    print("    PyPI still sees ordinary HTTPS/TLS transport metadata such as your IP,")
    print("    TLS handshake metadata, and HTTP headers.")
    try:
        choice = input("    Enable daily update checks? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False

    enabled = choice in {"y", "yes"}
    if not _set_automatic_update_checks(enabled):
        print("    Could not save the update-check preference; no check was made.")
        return False
    if enabled:
        print("    Update checks enabled. Disable anytime with `tokenpak update --disable-checks`.")
        return True

    print("    Update checks disabled. Enable anytime with `tokenpak update --enable-checks`.")
    return False


def _maybe_prompt_for_update(command: str, machine_output: bool = False) -> None:
    """Offer consent and then Update/Skip after a successful interactive command."""
    try:
        if not _update_nudge_allowed(command, machine_output):
            return
        consent = _automatic_update_checks_enabled()
        if consent is None:
            if not _prompt_for_update_check_consent():
                return
        elif not consent:
            return

        latest, state = _latest_for_update_nudge()
        if not latest:
            return

        from packaging.version import InvalidVersion, Version

        from tokenpak import __version__ as current

        # Only the answer of PyPI has this, not the cache, so it shows once per check.
        if notice := _newer_release_notice(latest, current):
            print(f"\n{notice}")

        try:
            if Version(latest) <= Version(current):
                return
        except InvalidVersion:
            return
        if state.get("skipped_version") == latest:
            return

        print(f"\n⚠️  TokenPak {latest} is available (you have {current}).")
        print("    Options: [U]pdate now  [S]kip this version")
        try:
            choice = input("    Choose [u/S]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if choice in {"u", "update", "y", "yes"}:
            cmd_update(
                argparse.Namespace(
                    check=False,
                    force=False,
                    core_only=False,
                    dry_run=False,
                )
            )
        elif choice in {"", "s", "skip", "n", "no"}:
            _mark_update_skipped(latest)
            print(f"    Skipped {latest}; you'll be notified when a newer version is available.")
        else:
            print("    No update applied. Run `tokenpak update` whenever you're ready.")
    except Exception:
        return


def _pip_upgrade_tokenpak(upgrade: "PackageCommand", verbose: bool = True) -> Tuple[bool, str, str]:
    """Upgrade the running ``tokenpak`` package, tolerant of PEP 668.

    Installs into whichever interpreter is currently executing (``sys.executable``).
    On an externally-managed interpreter (e.g. a distro system Python — PEP 668) a
    plain ``pip install`` is refused; we retry into the per-user site with
    ``--break-system-packages``, which writes only to the user site (``~/.local``)
    and never touches system/distro-managed packages. An installation that uv or
    pipx made is upgraded with this program, never with pip.

    Returns ``(ok, method, detail)`` where ``method`` is ``pip`` / ``pip-bsp`` /
    ``pipx`` / ``uv tool`` / ``uv pip`` and ``detail`` carries trimmed stderr on
    failure.
    """
    import shutil as _shutil
    import subprocess as _sp

    method = upgrade.manager
    if method != "pip":
        program, *arguments = upgrade.command
        found = _shutil.which(program)
        if not found:
            return False, method, f"{program} executable not found on PATH"
        result = _sp.run(
            [found, *arguments],
            capture_output=True,
            text=True,
            # The current folder can have settings for uv.
            cwd=sys.prefix,
            env={**os.environ, **upgrade.variables},
        )
        if result.returncode == 0:
            return True, method, ""
        return False, method, (result.stderr or result.stdout or "")[:400]

    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    # Match where the package currently lives so we upgrade it in place.
    scope = [] if in_venv else (["--user"] if _tokenpak_is_user_install() else [])

    def _run(extra: Sequence[str]) -> _sp.CompletedProcess[str]:
        return _sp.run(
            [*python_module_command("pip"), "install", "--upgrade", *extra, "tokenpak"],
            capture_output=True,
            text=True,
        )

    result = _run(scope)
    if result.returncode == 0:
        return True, "pip", ""

    blob = ((result.stderr or "") + (result.stdout or "")).lower()
    if "externally-managed-environment" in blob or "externally managed" in blob:
        if verbose:
            print(
                "  ⚠ Externally-managed environment (PEP 668); retrying into the "
                "user site with --break-system-packages (writes only to ~/.local)…"
            )
        retry_scope = scope if in_venv or "--user" in scope else ["--user"]
        result = _run(retry_scope + ["--break-system-packages"])
        if result.returncode == 0:
            return True, "pip-bsp", ""

    return False, "pip", (result.stderr or result.stdout or "")[:400]


def _installed_version() -> Optional[str]:
    """Return the version that a new process of this Python finds, or None."""
    import subprocess as _sp

    from packaging.version import InvalidVersion, Version

    # The start or the end of Python can also write to stdout, so the version has a mark.
    mark = "tokenpak-installed-version="
    code = f"from importlib.metadata import version; print('\\n{mark}' + version('tokenpak'))"
    try:
        done = _sp.run(
            python_code_command(code), capture_output=True, text=True, errors="replace", timeout=60
        )
        found = [line for line in done.stdout.splitlines() if line.startswith(mark)]
        return str(Version(found[-1][len(mark) :])) if found and done.returncode == 0 else None
    except (OSError, _sp.SubprocessError, InvalidVersion):
        return None


def cmd_update(args: CommandArgs) -> int | None:
    """Update TokenPak proxy and CLI to latest."""
    import subprocess as _sp

    check_only = getattr(args, "check", False)
    enable_checks = getattr(args, "enable_checks", False)
    disable_checks = getattr(args, "disable_checks", False)
    check_status = getattr(args, "check_status", False)
    force = getattr(args, "force", False)
    core_only = getattr(args, "core_only", False)
    dry_run = getattr(args, "dry_run", False)

    if getattr(args, "update_action", None) == "apply":
        from tokenpak.cli.commands import update_apply as _update_apply

        return _update_apply.run(args)

    if check_status:
        consent = _automatic_update_checks_enabled()
        label = "enabled" if consent is True else "disabled"
        if consent is None:
            label += " (no consent decision saved)"
        print(f"Automatic update checks: {label}")
        checked_at, latest = _read_update_cache()
        if checked_at > 0:
            import datetime as _dt

            checked = _dt.datetime.fromtimestamp(checked_at, tz=_dt.timezone.utc).isoformat(
                timespec="seconds"
            )
            print(f"Last automatic attempt: {checked}")
        if latest:
            print(f"Latest cached version: {latest}")
        return 0

    if enable_checks or disable_checks:
        enabled = bool(enable_checks)
        if not _set_automatic_update_checks(enabled):
            print("✗ Could not save the update-check preference.", file=sys.stderr)
            return 1
        if enabled:
            print("✓ Automatic update checks enabled (at most once every 24 hours).")
            print("  The next eligible interactive command may check PyPI.")
        else:
            print("✓ Automatic update checks disabled. No automatic PyPI requests will be made.")
        return 0

    # An update that is already staged or installed is applied, not downloaded
    # again. Local detection only: no network, so it also holds when automatic
    # update checks are off.
    if not force:
        from tokenpak.core.runtime import update_pending as _up

        _found = _up.detect()
        if _found.pending:
            print(f"Update pending: {_found.summary()}")
            print("  Load it when nothing is in use: tokenpak update apply")
            return None

    if dry_run:
        print("🔍 Dry run — showing what would change (no changes applied)\n")

    # Check latest version from PyPI
    from tokenpak.core._update_check import NoReleaseForThisPython

    print("Checking for updates...")
    try:
        latest = _fetch_latest_pypi_version(timeout=5)
    except NoReleaseForThisPython as e:
        print(f"  ✗ {e}")
        print("    PyPI has no TokenPak release for this Python, so there is nothing to install.")
        return None if check_only or dry_run else 1
    except Exception as e:
        print(f"  ✗ Could not reach PyPI: {e}")
        latest = None

    from packaging.version import Version as _PV

    from tokenpak import __version__ as current_ver

    print(f"  Current : {current_ver}")
    if latest:
        print(f"  Latest  : {latest}")
        if notice := _newer_release_notice(latest, current_ver):
            print(f"  {notice}")
        if _PV(current_ver) == _PV(latest):
            print("  ✓ Already up to date!")
            if not force:
                return None
        elif _PV(current_ver) > _PV(latest):
            print(f"  → Local version is newer than PyPI ({current_ver} > {latest})")
            if not force:
                return None
        else:
            print(f"  → Upgrade available: {current_ver} → {latest}")

    if check_only:
        return None

    from tokenpak.core.runtime import _installation

    upgrade = _installation.update_command(latest)
    if upgrade.problem:
        print(f"\n✗ {'Would not update' if dry_run else 'Not updated'}: {upgrade.problem}")
        if upgrade.advice:
            print(f"  {upgrade.advice}")
        return None if dry_run else 1

    if dry_run:
        print(f"\nWould run: {upgrade.text}")
        if upgrade.manager == "pip":
            print(
                "  (retries into the user site with --break-system-packages on "
                "externally-managed / PEP 668 environments)"
            )
        print("Would restart proxy if running.")
        return None

    # Check if proxy is running first
    proxy_info = _get_proxy_version()
    proxy_running = "error" not in proxy_info

    print("\nUpdating TokenPak...")
    ok, method, detail = _pip_upgrade_tokenpak(upgrade)
    installed = current_ver
    unchanged = missed = False
    if ok:
        # A package manager also ends without an error when it changes nothing.
        found = _installed_version()
        if found is None:
            print(
                f"  ✗ {method} ended without an error, but TokenPak cannot read which "
                "version is installed now."
            )
            return 1
        installed = found
        unchanged = _PV(installed) == _PV(current_ver)
        missed = bool(
            latest and _PV(installed) < _PV(latest) and _PV(installed) <= _PV(current_ver)
        )
        if missed:
            print(
                f"  ✗ Not updated: {method} ended without an error, but TokenPak {installed} "
                f"is installed, not {latest}."
            )
            print(f"    To see why, run: {upgrade.text}")
        elif unchanged:
            print(f"  No change: TokenPak {installed} is still installed.")
        elif method == "pip-bsp":
            print(f"  ✓ tokenpak updated (user site, --break-system-packages) to {installed}")
        elif method != "pip":
            print(f"  ✓ tokenpak updated with {method} to {installed}")
        else:
            print(f"  ✓ tokenpak updated to {installed}")
        # With --force, the restart is also wanted without a new version.
        if (missed or unchanged) and not (unchanged and force):
            return 1 if missed else None
    elif method not in ("pip", "pip-bsp"):
        print(f"  ✗ {method} upgrade failed: {detail or 'unknown error'}")
        print(f"    {upgrade.first}Retry with: {upgrade.text}")
        return 1
    else:
        print(f"  ✗ pip install failed:\n{detail}")
        print(
            "\n  Manual upgrade options:\n"
            "    • inside a virtualenv:  pip install --upgrade tokenpak\n"
            f"    • user site (PEP 668):  {sys.executable} -m pip install "
            "--user --upgrade --break-system-packages tokenpak\n"
            "    • pipx install:         pipx upgrade tokenpak"
        )
        return 1

    _write_update_cache(latest or installed, skipped_version=None)

    # Restart proxy if it was running
    restarted = False
    if proxy_running and not core_only:
        print("\nRestarting proxy...")
        try:
            _sp.Popen(
                [*python_module_command("tokenpak"), "restart"],
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
            )
            restarted = True
            print("  ✓ Proxy restart initiated")
        except Exception as e:
            print(f"  ⚠ Could not restart proxy: {e}")

    # Update lock file
    try:
        cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text()))
        import datetime as _dt

        meta = _json_object(cfg.get("meta"))
        lock: JsonObject = {
            "proxyVersion": installed,
            "configVersion": meta.get("configVersion", "unknown"),
            "configHash": _compute_config_hash(cfg),
            "lockedAt": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lockedBy": "tokenpak-update",
        }
        _save_lock(lock)
        print(f"  ✓ Lock file updated at {_LOCK_FILE}")
    except Exception as e:
        print(f"  ⚠ Could not update lock file: {e}")

    if unchanged:
        proxy = "The proxy is restarting." if restarted else "The proxy was not restarted."
        print(f"\nTokenPak {installed} is still installed. {proxy}")
        return 1 if missed else None
    print("\n✓ Update complete.")
    return None


def cmd_uninstall(args: CommandArgs) -> int:
    """Un-route (``--soft``) or purge + offer package removal (``--hard``)."""
    from .cli.commands.uninstall import Companion, run_uninstall
    from .companion.gemini import uninstall as gemini

    return run_uninstall(
        soft=getattr(args, "soft", False),
        hard=getattr(args, "hard", False),
        dry_run=getattr(args, "dry_run", False),
        yes=getattr(args, "yes", False),
        keep_data=getattr(args, "keep_data", False),
        output_json=getattr(args, "json", False),
        teardowns=[
            Companion(
                "Gemini", gemini.is_installed, lambda: gemini.run(client="all"), gemini.copies
            )
        ],
    )


def cmd_cleanup(args: CommandArgs) -> int:
    """Show what can go from the TokenPak home, or remove it (``--apply``)."""
    from .cli.commands.cleanup import run_cleanup

    return run_cleanup(
        apply=getattr(args, "apply", False),
        yes=getattr(args, "yes", False),
        older_than=getattr(args, "older_than", None),
        output_json=getattr(args, "json", False),
        recovery_records=getattr(args, "recovery_record", None),
        guard_records=getattr(args, "guard_record", None),
        guard_store=getattr(args, "guard_store", None),
        scrub_guard=getattr(args, "scrub_guard", False),
        show_policy=getattr(args, "policy", False),
        unfinished_spending=getattr(args, "unfinished_spending", False),
    )


def cmd_config_sync(args: CommandArgs) -> None:
    """Pull latest config from canonical source (git/vault)."""
    import subprocess as _sp

    source = getattr(args, "source", "git")
    dry_run = getattr(args, "dry_run", False)

    print(f"Syncing config from source: {source}")

    if source == "git":
        vault_dir = Path.home() / "vault"
        if not vault_dir.exists():
            print(f"  ✗ Vault not found at {vault_dir}")
            return
        # Pull latest vault
        result = _sp.run(
            ["bash", str(vault_dir / "scripts" / "vault-sync.sh")],
            capture_output=True,
            text=True,
            cwd=str(vault_dir),
        )
        if result.returncode == 0:
            print("  ✓ Vault synced")
        else:
            print(f"  ⚠ Vault sync output: {result.stdout[-200:]}")

        # Compare lock file with current config
        lock = _load_lock()
        try:
            cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text()))
            current_hash = _compute_config_hash(cfg)
            lock_hash = lock.get("configHash", "")
            if lock_hash and lock_hash != current_hash:
                print("\n  Config drift detected:")
                print(f"    Lock hash    : {lock_hash}")
                print(f"    Current hash : {current_hash}")
                if dry_run:
                    print("  (dry-run: no changes applied)")
                else:
                    print("  Config is in sync after vault pull.")
            else:
                print("  ✓ Config matches lock — no drift")
        except Exception as e:
            print(f"  ⚠ Could not compare hashes: {e}")

    elif source == "url":
        url = getattr(args, "url", None)
        if not url:
            print("  ✗ --url required for source=url")
            return
        try:
            import urllib.request as _ur

            with _ur.urlopen(url, timeout=10) as resp:
                remote_cfg = _json_object(json.loads(resp.read()))
            print(f"  ✓ Fetched config from {url}")
            if dry_run:
                print("  (dry-run: not applying)")
            else:
                # Merge: remote wins on conflicts, local additions preserved
                cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text()))
                merged = {**remote_cfg, **cfg}  # local wins (conservative)
                merged["meta"] = remote_cfg.get("meta", {})
                _TOKENPAK_CFG.write_text(json.dumps(merged, indent=2))
                print("  ✓ Config merged (local additions preserved)")
        except Exception as e:
            print(f"  ✗ Failed to fetch config: {e}")
    else:
        print(f"  ✗ Unknown source: {source}. Use --source=git or --source=url")


def cmd_config_validate(args: CommandArgs) -> int | None:
    """Check the configuration file in effect, or the one that --config names."""
    from tokenpak.cli.commands.validate_config import report
    from tokenpak.cli.exit_codes import EXIT_FAILURE
    from tokenpak.core.config_loader import config_read_path

    config_file = getattr(args, "config_file", None)
    result = report(Path(config_file).expanduser() if config_file else config_read_path())
    if config_file or result:
        return result

    # `config sync` keeps a hash and versions in the `meta` part of config.json.
    required_meta_fields = ["configVersion", "tokenpakVersion", "lastUpdated", "configHash"]
    try:
        cfg = _json_object(json.loads(_TOKENPAK_CFG.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return None
    if "meta" not in cfg:
        return None

    errors: list[str] = []
    warnings: list[str] = []

    # Check meta fields
    meta = _json_object(cfg.get("meta"))
    for field in required_meta_fields:
        if field not in meta:
            warnings.append(f"meta.{field} missing")

    # Check configHash integrity
    if "configHash" in meta:
        computed = _compute_config_hash(cfg)
        stored = meta["configHash"]
        if stored != computed:
            warnings.append(f"configHash mismatch: stored={stored}, computed={computed}")
        else:
            print(_display_text(f"  ✓ configHash valid ({stored})"))

    # Check lock file consistency
    lock = _load_lock()
    if lock:
        if lock.get("configHash") and lock["configHash"] != _compute_config_hash(cfg):
            warnings.append("Config hash doesn't match lock file")
        else:
            print("  ✓ Lock file consistent")

    if errors:
        print("\n❌ Errors:")
        for e in errors:
            print(_display_text(f"   {e}"))
    if warnings:
        print("\n⚠️  Warnings:")
        for w in warnings:
            print(_display_text(f"   {w}"))
    if not errors and not warnings:
        print("✓ Config valid — all checks passed")

    # Errors are failures and must be visible to callers. Warnings are not.
    if errors:
        return EXIT_FAILURE
    return None


def cmd_config_pull(args: CommandArgs) -> None:
    """Pull config from git or URL (alias for sync with explicit source)."""
    cmd_config_sync(args)


def cmd_config_migrate(args: CommandArgs) -> int:
    """Move the settings of an older config.json to config.yaml.

    A setting that config.yaml already has stays. The old file stays under
    another name.
    """
    from tokenpak.cli.exit_codes import EXIT_CORRUPT_STATE, EXIT_OK
    from tokenpak.core.config_loader import (
        GUARD_SECTIONS,
        ConfigDict,
        config_read_path,
        edit_path,
        guard_settings,
        kept_name,
        may_write,
        read_file,
        save_settings,
    )

    _pm = _paths_mod()
    explicit = getattr(args, "config_json", None)
    json_path = Path(explicit) if explicit else _pm.resolve_existing("config.json")
    json_path = json_path or _pm.write_home() / "config.json"
    target = edit_path()

    print("TokenPak Config Migration")
    print(_display_text(f"  Source : {json_path}"))
    print(_display_text(f"  Target : {target}"))
    print()

    if not json_path.exists():
        print(_display_text(f"✗ Legacy config not found: {json_path}"))
        print("  Nothing to migrate.")
        return EXIT_OK
    active = config_read_path()
    try:
        old = read_file(json_path)
        present = read_file(active) if active.exists() and active != json_path else {}
    except (OSError, ValueError) as exc:
        print(_display_text(f"✗ Could not read the configuration: {exc}"))
        return EXIT_CORRUPT_STATE

    for name in GUARD_SECTIONS:
        if not isinstance(old.get(name) or {}, dict):
            print(_display_text(f"✗ {json_path}: {name} holds no settings. Correct or remove it."))
            return EXIT_CORRUPT_STATE

    # Two settings had another place in config.json.
    if isinstance(old.get("plugins"), list):
        old = {**old, "plugins": {"enabled": old["plugins"]}}

    def joined(new: object, known: object) -> object:
        if not isinstance(new, dict) or not isinstance(known, dict):
            return new
        return {**known, **{name: joined(new[name], known.get(name)) for name in new}}

    old = dict(old)
    for name in [name for name in old if "." in name]:
        # One name, `a.b`, in config.json. The later value wins there.
        value: object = old.pop(name)
        head, *inner_names = name.split(".")
        for part in reversed(inner_names):
            value = {part: value}
        old[head] = joined(value, old.get(head))
    if "request_validation" in old:
        mode = old.pop("request_validation")
        section = old.get("validation", {})
        if isinstance(section, dict):
            old["validation"] = {"mode": mode, **section}

    def missing(
        new: Mapping[str, object], known: Mapping[str, object], at: tuple[str, ...] = ()
    ) -> Iterator[tuple[tuple[str, ...], object]]:
        for key, value in new.items():
            inner = known.get(key)
            if inner is None:
                yield (*at, key), value
            elif isinstance(inner, dict) and isinstance(value, dict):
                yield from missing(value, inner, (*at, key))

    limits: ConfigDict = {}
    if present:
        # One limit has more than one spelling: what is in effect now must stay.
        limits, known_limits = guard_settings(old, present), guard_settings(present)
        limits = {k: v for k, v in limits.items() if v is not None and known_limits.get(k) != v}
        old = {name: old[name] for name in old if name not in GUARD_SECTIONS}
    changes = [
        *missing(old, present),
        *missing({GUARD_SECTIONS[0]: limits}, {GUARD_SECTIONS[0]: {}}),
    ]
    if changes:
        print("Settings to add to config.yaml:")
        # Names only: a value can be a secret.
        for parts, _ in changes:
            print(_display_text(f"  {'.'.join(parts)}"))
    else:
        print("✓ config.yaml already has all settings of config.json.")
    print()
    if getattr(args, "dry_run", False):
        print("(dry-run) — no changes written")
        return EXIT_OK

    backup = kept_name(json_path, "migrated")
    try:
        if changes or active == json_path:
            save_settings(changes)
            print(_display_text(f"✓ {target.name} updated"))
    except (OSError, ValueError) as exc:
        print(_display_text(f"✗ Could not write the configuration: {exc}"))
        return EXIT_CORRUPT_STATE
    if json_path.exists() and may_write(json_path):
        try:
            os.replace(json_path, backup)
        except OSError:
            pass  # The message below tells it.
    if json_path.exists():
        print(
            _display_text(f"⚠ {json_path} stays. Another program uses it, or you cannot move it.")
        )
    else:
        print(_display_text(f"✓ {json_path.name} → {backup.name} (backup kept)"))
    print()
    print("✓ Migration complete. Run 'tokenpak config show' to verify.")
    return EXIT_OK


# ── Parser builders for new commands ─────────────────────────────────────────


def _build_version_parser(sub: Subparsers) -> None:
    p = sub.add_parser("version", help="Show current versions (proxy, config, cli)")
    p.set_defaults(func=cmd_version)


def _build_update_parser(sub: Subparsers) -> None:
    p = sub.add_parser("update", help="Update TokenPak to latest from git/pypi")
    check_group = p.add_mutually_exclusive_group()
    check_group.add_argument(
        "--check", action="store_true", help="Check for updates once without installing"
    )
    check_group.add_argument(
        "--enable-checks",
        action="store_true",
        dest="enable_checks",
        help="Enable automatic daily update checks (no request now)",
    )
    check_group.add_argument(
        "--disable-checks",
        action="store_true",
        dest="disable_checks",
        help="Disable automatic update checks (no request)",
    )
    check_group.add_argument(
        "--check-status",
        action="store_true",
        dest="check_status",
        help="Show saved automatic-check state without a request",
    )
    p.add_argument("--force", action="store_true", help="Force update even if already up to date")
    p.add_argument(
        "--core-only",
        action="store_true",
        dest="core_only",
        help="Update core only, skip config merge",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show what would change without applying",
    )
    from tokenpak.cli.commands import update_apply as _update_apply

    _update_apply.add_parser(p)
    p.set_defaults(func=cmd_update)


def _build_uninstall_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "uninstall",
        help="Un-route (--soft) or purge state + remove package (--hard)",
    )
    p.add_argument(
        "--soft",
        action="store_true",
        help="Un-route only (reversible via `tokenpak setup`); keep config/state/package",
    )
    p.add_argument(
        "--hard",
        action="store_true",
        help="Soft + purge state (keeps journal/budget/capsules) + offer package removal",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show the exact operations that would run, change nothing",
    )
    p.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation (required for --hard in non-interactive use). "
        "Never removes an Aider or Continue route without a record",
    )
    p.add_argument(
        "--keep-data",
        action="store_true",
        dest="keep_data",
        help="Under --hard, also retain all ~/.tpk user data (config + dbs)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable receipt",
    )
    p.set_defaults(func=cmd_uninstall)


def _build_cleanup_parser(sub: Subparsers) -> None:
    p = sub.add_parser(
        "cleanup",
        help="Free disk space: old launch folders, expired handoffs, databases",
        description=(
            "Shows what can go from the TokenPak home. Nothing changes without --apply. "
            "What a running program uses, or what TokenPak cannot check, stays."
        ),
    )
    p.add_argument("--apply", action="store_true", help="Do it, after a question")
    p.add_argument("--yes", action="store_true", help="Answer the question of --apply with yes")
    p.add_argument(
        "--older-than",
        dest="older_than",
        metavar="DAYS",
        help=(
            "Also delete requests from the ledger that are older, for example 90d, with the "
            "notes about them. What a budget or a spend limit still counts stays"
        ),
    )
    p.add_argument("--json", action="store_true", help="Emit a machine-readable receipt")
    p.add_argument(
        "--recovery-record",
        action="append",
        metavar="NAME.json",
        help="Limit cleanup to this listed failed request record. Repeat to select more.",
    )
    p.add_argument(
        "--guard-record",
        action="append",
        metavar="PENDING_ID[@STORE_PATH]",
        help=(
            "Limit cleanup to this listed legacy TokenPakGuard held request record "
            "(optionally qualified with @STORE_PATH or --guard-store). Repeat to select more."
        ),
    )
    p.add_argument(
        "--guard-store",
        dest="guard_store",
        metavar="PATH",
        help=(
            "Limit Guard inventory, --guard-record, --scrub-guard, or --unfinished-spending to "
            "this specific TokenPakGuard database path."
        ),
    )
    p.add_argument(
        "--unfinished-spending",
        dest="unfinished_spending",
        action="store_true",
        help=(
            "Limit cleanup to the spending records of TokenPakGuard that never got a result and "
            "are older than 30 days. TokenPak deletes them only here, with --apply and a yes"
        ),
    )
    p.add_argument(
        "--scrub-guard",
        dest="scrub_guard",
        action="store_true",
        help=(
            "Retry physical WAL truncation and freelist compaction on TokenPakGuard store(s) "
            "after open readers close."
        ),
    )
    p.add_argument(
        "--policy",
        action="store_true",
        help=(
            "Show the validated retention and redaction policy, storage locations "
            "(including legacy homes), removal options, and external copy disclosures."
        ),
    )
    p.set_defaults(func=cmd_cleanup)


def _build_config_mgmt_parser(sub: Subparsers) -> None:
    p = sub.add_parser("config", help="Config management (sync, pull, validate)")
    csub = p.add_subparsers(dest="config_cmd", required=False)

    # sync
    p_sync = csub.add_parser("sync", help="Sync config from canonical source")
    p_sync.add_argument(
        "--source", choices=["git", "url"], default="git", help="Config source: git (vault) or url"
    )
    p_sync.add_argument("--url", help="URL for source=url")
    p_sync.add_argument("--dry-run", action="store_true", dest="dry_run")
    p_sync.set_defaults(func=cmd_config_sync)

    # pull
    p_pull = csub.add_parser("pull", help="Pull config from git or URL")
    p_pull.add_argument("--source", choices=["git", "url"], default="git")
    p_pull.add_argument("--url", help="URL for source=url")
    p_pull.add_argument("--dry-run", action="store_true", dest="dry_run")
    p_pull.add_argument(
        "--merge", choices=["replace", "merge", "diff"], default="merge", help="Merge strategy"
    )
    p_pull.set_defaults(func=cmd_config_pull)

    # validate
    p_val = csub.add_parser(
        "validate", help="Check the configuration file: wrong values and unknown names"
    )
    p_val.add_argument(
        "--config",
        dest="config_file",
        metavar="FILE",
        help="Check this file and not the one in effect (YAML or JSON)",
    )
    p_val.set_defaults(func=cmd_config_validate)

    # show — merged config (file + env overrides)
    p_show = csub.add_parser("show", help="Show merged config (file + env overrides)")
    p_show.add_argument("--json", action="store_true", help="Output as JSON")
    p_show.set_defaults(func=cmd_config)

    # init — create default config.yaml
    p_init = csub.add_parser("init", help="Create default config.yaml")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config")
    p_init.add_argument(
        "--with-env-stub",
        action="store_true",
        dest="with_env_stub",
        help="Also drop a placeholders-only .env.example under the TokenPak home",
    )
    p_init.set_defaults(func=cmd_config)

    # set — one setting
    p_set = csub.add_parser("set", help="Write one setting to the configuration file")
    p_set.add_argument("key", help="Name of the setting, as `tokenpak config show` prints it")
    p_set.add_argument("value", help="New value")
    p_set.set_defaults(func=cmd_config_set)

    # doctor — read-only config-subsystem diagnostics
    p_doctor = csub.add_parser(
        "doctor",
        help="Read-only config diagnostics (home, precedence, env vars, .env hygiene)",
    )
    p_doctor.add_argument("--json", action="store_true", help="Output as JSON")
    p_doctor.add_argument("--quiet", action="store_true", help="Print only the worst finding")
    p_doctor.add_argument("--verbose", "-v", action="store_true", help="Include per-check detail")
    p_doctor.set_defaults(func=_config_doctor_dispatch)

    # env — loaded env vars + provenance (masked by default)
    p_env = csub.add_parser(
        "env",
        help="Show loaded env vars + provenance (secret values masked by default)",
    )
    p_env.add_argument("--json", action="store_true", help="Output as JSON")
    p_env.add_argument(
        "--no-mask",
        action="store_false",
        dest="mask",
        help="Show low-class values unmasked (secret-class values are still masked)",
    )
    p_env.set_defaults(func=_config_env_dispatch, mask=True)

    # path — print config file path
    p_path = csub.add_parser("path", help="Print config file path")
    p_path.set_defaults(func=cmd_config)

    # migrate — merge config.json into config.yaml
    p_migrate = csub.add_parser(
        "migrate",
        help="Migrate legacy config.json settings into config.yaml",
    )
    p_migrate.add_argument(
        "--config-json",
        dest="config_json",
        metavar="FILE",
        default=None,
        help=(
            "Path to legacy config.json (default: resolved across the canonical and legacy homes)"
        ),
    )
    p_migrate.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Print what would change without writing",
    )
    p_migrate.set_defaults(func=cmd_config_migrate)

    # optimize — deterministic, process-local MemoryGuard planning + state
    p_optimize = csub.add_parser(
        "optimize",
        help="Plan, apply, inspect, or roll back process-local memory optimization",
    )
    from tokenpak.services.memory_optimization import MODES as memory_modes
    from tokenpak.services.memory_optimization import PROFILES as memory_profiles

    action = p_optimize.add_mutually_exclusive_group()
    action.add_argument(
        "--plan",
        action="store_const",
        const="plan",
        dest="optimize_action",
        help="Show the deterministic plan without writing (default)",
    )
    action.add_argument(
        "--apply",
        action="store_const",
        const="apply",
        dest="optimize_action",
        help="Atomically apply the recomputed process-local plan",
    )
    action.add_argument(
        "--status",
        action="store_const",
        const="status",
        dest="optimize_action",
        help="Read managed artifacts and drift state without writing",
    )
    action.add_argument(
        "--rollback",
        action="store_const",
        const="rollback",
        dest="optimize_action",
        help="Restore the exact recorded preimage",
    )
    p_optimize.add_argument(
        "--profile",
        choices=sorted(memory_profiles),
        default="balanced",
        help="Memory budget policy",
    )
    p_optimize.add_argument(
        "--mode",
        choices=sorted(memory_modes),
        default="auto",
        help="Runtime behavior",
    )
    p_optimize.add_argument(
        "--expect-hash",
        metavar="SHA256",
        help="With --apply, refuse unless the recomputed plan has this SHA-256",
    )
    p_optimize.add_argument(
        "--force",
        action="store_true",
        help="With --rollback, restore the preimage despite external drift",
    )
    p_optimize.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_optimize.set_defaults(func=_config_optimize_dispatch)
    p.set_defaults(
        func=_bare_help(
            "config",
            "Manage configuration files",
            [
                "sync",
                "pull",
                "validate",
                "show",
                "init",
                "doctor",
                "env",
                "path",
                "migrate",
                "optimize",
            ],
            exit_nonzero=True,
        )
    )


def _config_doctor_dispatch(args: CommandArgs) -> None:
    from tokenpak.cli.commands.config_env import cmd_config_doctor

    cmd_config_doctor(args)


def _config_env_dispatch(args: CommandArgs) -> None:
    from tokenpak.cli.commands.config_env import cmd_config_env

    cmd_config_env(args)


def _config_optimize_dispatch(args: CommandArgs) -> int:
    from tokenpak.cli.commands._config_optimize import cmd_config_optimize

    return cmd_config_optimize(args)


# ── End Version Control Commands ──────────────────────────────────────────────


def _bare_help(
    name: str,
    description: str,
    subs: Sequence[str],
    exit_nonzero: bool = False,
) -> CommandHandler:
    def _help(args: CommandArgs) -> int | None:
        print(f"tokenpak {name}: {description}")
        print(f"Subcommands: {', '.join(subs)}")
        print(f"\nRun 'tokenpak {name} <subcommand> --help' for details.")
        if exit_nonzero:
            sys.exit(1)
        return None

    return _help


def main() -> None:
    from tokenpak._console import console_output

    # Also for the menu, the help texts and the errors before a command runs.
    with console_output(machine=False):
        try:
            _main()
        except ValueError as exc:
            from tokenpak.core.config_loader import ConfigFileError

            if not isinstance(exc, ConfigFileError):
                raise
            print(_display_text(f"✖ {exc}"), file=sys.stderr)
            sys.exit(1)


def _main() -> None:
    # Strip --no-tui from argv before any other parsing so per-subcommand
    # parsers don't need to know about it. Words after ``--`` are arguments,
    # not options: they are left as they are.
    _cut = sys.argv.index("--") if "--" in sys.argv else len(sys.argv)
    if "--no-tui" in sys.argv[:_cut]:
        _interactive._set_no_tui()
        sys.argv = [a for a in sys.argv[:_cut] if a != "--no-tui"] + sys.argv[_cut:]

    # ── Intercept --version / -V ──────────────────────────────────────────────
    if len(sys.argv) >= 2 and sys.argv[1] in ("--version", "-V"):
        from tokenpak import __version__ as _ver

        print(f"tokenpak {_ver}")
        sys.exit(0)

    # ── Intercept bare `tokenpak --json`: deterministic machine-readable output ─
    # Cheap, schema-versioned status + command catalog; no slow probe (spec F3).
    if len(sys.argv) == 2 and sys.argv[1] == "--json":
        _emit_bare_json(build_parser())
        sys.exit(0)

    # ── Intercept bare invocation: launch interactive menu on TTY ──────────────
    # The menu runs only when fully interactive (TTY both ends, no --no-tui, not
    # CI, TOKENPAK_NONINTERACTIVE unset, TERM != dumb; spec F1/F2). Every other
    # case prints deterministic non-interactive output and exits 0.
    if len(sys.argv) == 1:
        if _interactive_menu_allowed():
            try:
                from tokenpak.cli.commands.menu import run_menu

                run_menu()
            except Exception:
                print(f"Uptime: {_fetch_proxy_uptime()}")
                _print_quick_help()
        else:
            print(f"Uptime: {_fetch_proxy_uptime()}")
            _print_quick_help()
        sys.exit(0)

    # ── Intercept bare --help / -h for progressive disclosure ─────────────────
    if len(sys.argv) == 2 and sys.argv[1] in ("--help", "-h"):
        _print_quick_help()
        sys.exit(0)

    # ── Intercept unknown commands for typo suggestions ───────────────────────
    parser = build_parser()
    _hide_earlier_names(parser)
    raw_cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    # Authoritative built-in verb set (grouped + argparse/stub commands).
    known_cmds = _core_command_names(parser)
    # ── Plugin verbs (tokenpak.commands entry-point group) ────────────────────
    # A verb that is not a built-in but is registered by an installed plugin is
    # routed straight to the plugin's own (already gated) callable. Built-ins win
    # on collision, except the ones that do nothing without TokenPak Pro. Everything
    # after the verb is forwarded verbatim so the plugin owns its own flags
    # (including its own --help). Entitlement gating is the plugin's job.
    if raw_cmd in PRO_COMMANDS or (
        raw_cmd and not raw_cmd.startswith("-") and raw_cmd not in known_cmds
    ):
        _plugin_cmds = _discover_plugin_commands()
        if raw_cmd in _plugin_cmds:
            _verb_idx = sys.argv.index(raw_cmd)
            _rc = _dispatch_plugin_command(raw_cmd, sys.argv[_verb_idx + 1 :])
            sys.exit(_rc)

    if raw_cmd and not raw_cmd.startswith("-") and raw_cmd not in known_cmds:
        suggestion = _suggest_command(raw_cmd)
        import sys as _sys_err

        print(f"❌ Unknown command: '{raw_cmd}'", file=_sys_err.stderr)

        if suggestion:
            print(f"   Did you mean: tokenpak {suggestion}?", file=_sys_err.stderr)
        else:
            # Check for a semantically confusing command
            _COMMAND_HINTS = {
                "proxy": "→ Use `tokenpak serve` to start the proxy on localhost:8766.",
                "kill": "→ Use `tokenpak stop` to stop the running proxy.",
            }
            hint = _COMMAND_HINTS.get(raw_cmd)
            if hint:
                print(hint, file=_sys_err.stderr)
            else:
                print("\n📖 Available commands (by category):", file=_sys_err.stderr)
                for group, cmds in list(_COMMAND_GROUPS.items())[:3]:  # Show first 3 groups
                    print(f"\n   {group}:", file=_sys_err.stderr)
                    for cmd, desc in cmds[:3]:  # Show first 3 in each
                        print(f"     • {cmd:<15} {desc}", file=_sys_err.stderr)
                print("\n   (Use `tokenpak help` to see all commands)", file=_sys_err.stderr)
        sys.exit(1)

    # For companion launchers, manually split argv so *all* arguments after
    # tokenpak's own flags pass through verbatim to the underlying binary.
    # parse_args()/parse_known_args() would mishandle flags like
    # permission-bypass flags or split --model <value> pairs.
    if raw_cmd == "claude":
        # raw_cmd is sys.argv[1]; slice by position, not by searching for the word.
        claude_tail = sys.argv[2:]
        # `tokenpak claude --help` asks about *this* wrapper. Verbatim
        # passthrough sent it to the client instead, so the user got the
        # client's help — or, when the client was absent, provisioning ran
        # for a binary that is not installed. Answer it here, before any
        # launch path can touch the filesystem.
        if _wants_wrapper_help(claude_tail):
            _print_companion_wrapper_help("claude")
            sys.exit(0)
        args = _claude_namespace_from_tail(claude_tail)
    elif raw_cmd == "codex":
        codex_idx = sys.argv.index("codex")
        codex_tail = sys.argv[codex_idx + 1 :]
        if _wants_wrapper_help(codex_tail):
            _print_companion_wrapper_help("codex")
            sys.exit(0)
        args = _codex_namespace_from_tail(codex_tail)
    elif raw_cmd == "gemini":
        # raw_cmd is sys.argv[1]; slice by position, not by searching for the word.
        gemini_tail = sys.argv[2:]
        if _wants_wrapper_help(gemini_tail):
            _print_companion_wrapper_help("gemini")
            sys.exit(0)
        args = _gemini_namespace_from_tail(gemini_tail)
    elif (_routed := _wrapper_after_global_flags(sys.argv)) is not None:
        # Only global options come before ``claude``, ``gemini`` or ``codex``.
        # A help request among them asks about the wrapper and launches
        # nothing. Otherwise read the rest exactly as the direct route does,
        # so argparse never abbreviates TokenPak flags or refuses the
        # client's own flags.
        _wrapper, _wrapper_idx, _db, _help_first = _routed
        _wrapper_tail = sys.argv[_wrapper_idx + 1 :]
        if _help_first or _wants_wrapper_help(_wrapper_tail):
            _print_companion_wrapper_help(_wrapper)
            sys.exit(0)
        if _wrapper == "claude":
            args = _claude_namespace_from_tail(_wrapper_tail)
        else:
            args = _gemini_namespace_from_tail(_wrapper_tail)
        args.db = _db
    else:
        sys.argv = [sys.argv[0], *_current_words(sys.argv[1:])]
        args = parser.parse_args()
        if getattr(args, "help", False):
            # ``-h``/``--help`` before a command asks about that command; it
            # never runs it.
            if args.command in _COMPANION_CLIENTS:
                _print_companion_wrapper_help(args.command)
            elif args.command:
                cmd_help(
                    argparse.Namespace(more=False, all=False, minimal=False, cmd_name=args.command)
                )
            else:
                _print_quick_help()
            sys.exit(0)

    # No subcommand given → show smart default (savings summary)
    if not args.command:
        # Show compact savings summary instead of help
        try:
            from .telemetry.query_dsl import get_savings_report

            # Get uptime from proxy (if running)
            try:
                import urllib.request as _urlreq

                _proxy_base = _proxy_base_url()
                with _urlreq.urlopen(f"{_proxy_base}/health", timeout=3) as _r:
                    _hdata = json.loads(_r.read())
                _uptime_s = _hdata.get("uptime_seconds")
                if _uptime_s is not None:
                    _h, _rem = divmod(int(_uptime_s), 3600)
                    _m = _rem // 60
                    uptime_str = f"{_h}h {_m:02d}m" if _h else f"{_m}m"
                else:
                    uptime_str = "unknown"
            except Exception:
                uptime_str = "unknown"
            report = get_savings_report(days=1)

            # Compact summary. Bare `tokenpak` is the most-run entrypoint in
            # the product, so it is the last place that should print a number
            # nobody measured. It previously printed a hardcoded "5.6%
            # compression" regardless of the data, and attributed 95% of all
            # savings to whichever model happened to sort first.
            print(f"TokenPak — {uptime_str} uptime")

            if not report.available:
                print("💰 Savings unavailable — no readable measurement store.")
            elif report.observations == 0:
                print("💰 No measurements yet today — savings appear once traffic flows.")
            else:
                print(
                    f"💰 ${report.savings_amount:.2f} saved today "
                    f"({report.savings_pct:.0f}% reduction)"
                )

            # Get request count from recent events
            from .telemetry.query_dsl import get_recent_events

            recent = get_recent_events(limit=1000)
            req_count = len(recent) if recent else 0

            traffic = f"📊 {req_count:,} requests"
            if report.available and report.observations > 0:
                traffic += f" | {report.cache_hit_rate * 100:.0f}% cache hit"
                traffic += f" | {report.savings_pct:.1f}% reduction"
            print(traffic)

            # Top model by observed request count. Reporting which model was
            # used most is a measurement; splitting the savings total across
            # models by a fixed fraction was not.
            from .telemetry.query_dsl import get_model_usage

            usage = get_model_usage(days=1)
            if usage:
                top = usage[0]
                print(f"🔥 Most used: {top.model} across {top.request_count} requests")

            print()
            print("Run `tokenpak savings` for full breakdown.")
            sys.exit(0)
        except Exception:
            # Fallback if proxy is not running or DB unavailable
            _print_quick_help()
            sys.exit(0)

    # ── First-run welcome ──────────────────────────────────────────────────────
    machine_output = _machine_output_requested(args)
    suppress_update_nudge = _update_nudge_suppressed(args)
    quiet_start = machine_output or args.command == "help" or _is_offline_command(args)
    if not quiet_start and _is_first_run():
        print(
            "Welcome to TokenPak! It looks like this is your first time.\n"
            "   First measured receipt: "
            "https://github.com/tokenpak/tokenpak/blob/main/docs/first-receipt.md\n"
            "   Offline fixture (no provider request): `tokenpak demo`\n"
            "   Run `tokenpak help` to see all available commands.\n"
        )
        _mark_intro_seen()

    # ── Smart defaults ─────────────────────────────────────────────────────────
    # `tokenpak cost` with no period flags → default to today
    if args.command == "cost":
        if not getattr(args, "week", False) and not getattr(args, "month", False):
            pass  # cmd_cost already defaults to "daily" when neither flag set

    # Honor explicit non-zero return codes from handlers. Beta-1
    # regression: handlers like cmd_pak_create and cmd_pak_import returned
    # 1 on error but the dispatcher dropped the value, so callers in
    # `set -e` scripts saw exit 0 even after a printed error. Handlers
    # that return None or 0 keep the prior fall-through behavior.
    from tokenpak._console import console_output

    try:
        with console_output(machine=_exact_output_requested(args)):
            _rc = args.func(args)
    except SystemExit as exc:
        if exc.code is None or exc.code == 0:
            _maybe_prompt_for_update(args.command, machine_output=suppress_update_nudge)
        raise
    if isinstance(_rc, int) and _rc != 0:
        sys.exit(_rc)
    _maybe_prompt_for_update(args.command, machine_output=suppress_update_nudge)


# ── Route commands ────────────────────────────────────────────────────────────


def _get_route_store(args: CommandArgs | None = None) -> "RouteStore":
    from .routing.rules import DEFAULT_ROUTES_PATH, RouteStore

    path = getattr(args, "routes", None) or DEFAULT_ROUTES_PATH
    return RouteStore(path=path)


def cmd_route_list(args: CommandArgs) -> None:
    """List all routing rules."""
    store = _get_route_store(args)
    rules = store.list()
    if not rules:
        print("No routing rules defined.")
        print(
            "Add one with: tokenpak route add --model 'gpt-4*' --target anthropic/claude-3-haiku-20240307"
        )
        return
    print(f"{'ID':<10} {'PRI':>4} {'EN':<4} {'PATTERN':<45} TARGET")
    print("-" * 90)
    for r in rules:
        pat_parts = []
        if r.pattern.model:
            pat_parts.append(f"model={r.pattern.model}")
        if r.pattern.prefix:
            pat_parts.append(f"prefix={r.pattern.prefix!r}")
        if r.pattern.min_tokens is not None:
            pat_parts.append(f"min_tokens={r.pattern.min_tokens}")
        if r.pattern.max_tokens is not None:
            pat_parts.append(f"max_tokens={r.pattern.max_tokens}")
        pat_str = ", ".join(pat_parts) or "(any)"
        enabled = "yes" if r.enabled else "no"
        desc = f"  # {r.description}" if r.description else ""
        print(f"{r.id:<10} {r.priority:>4} {enabled:<4} {pat_str:<45} {r.target}{desc}")


def cmd_route_add(args: CommandArgs) -> None:
    """Add a routing rule."""
    from .routing.rules import parse_pattern_args

    store = _get_route_store(args)
    try:
        pattern = parse_pattern_args(
            model=getattr(args, "model", None),
            prefix=getattr(args, "prefix", None),
            min_tokens=getattr(args, "min_tokens", None),
            max_tokens=getattr(args, "max_tokens", None),
        )
    except ValueError as e:
        print(f"❌ {e}")
        raise SystemExit(1)

    rule = store.add(
        pattern=pattern,
        target=args.target,
        priority=getattr(args, "priority", 100),
        description=getattr(args, "description", "") or "",
    )
    print(f"✅ Rule added: id={rule.id}  priority={rule.priority}  target={rule.target}")
    _print_rule_pattern(rule)


def _print_rule_pattern(rule: "RouteRule") -> None:
    pat = rule.pattern
    if pat.model:
        print(f"   Pattern: model glob = {pat.model!r}")
    if pat.prefix:
        print(f"   Pattern: prefix = {pat.prefix!r}")
    if pat.min_tokens is not None:
        print(f"   Pattern: min_tokens = {pat.min_tokens}")
    if pat.max_tokens is not None:
        print(f"   Pattern: max_tokens = {pat.max_tokens}")


def cmd_route_remove(args: CommandArgs) -> None:
    """Remove a routing rule by id."""
    store = _get_route_store(args)
    removed = store.remove(args.id)
    if removed:
        print(f"✅ Rule {args.id} removed.")
    else:
        print(f"⚠️  No rule found with id={args.id}")
        raise SystemExit(1)


def cmd_route_test(args: CommandArgs) -> None:
    """Show which rule would match a given prompt."""
    from .routing.rules import RouteEngine, _count_tokens_approx

    store = _get_route_store(args)
    engine = RouteEngine(store=store)

    prompt = args.prompt or ""
    model = getattr(args, "model", "") or ""
    token_count = getattr(args, "tokens", None)

    if token_count is None and prompt:
        token_count = _count_tokens_approx(prompt)

    print(
        f"Testing: model={model!r}  prompt={prompt[:60]!r}{'...' if len(prompt) > 60 else ''}  tokens≈{token_count}"
    )
    print()

    match = engine.match(model=model, prompt=prompt, token_count=token_count)
    if match:
        print(f"✅ Matched rule: id={match.id}  priority={match.priority}")
        print(f"   Target: {match.target}")
        _print_rule_pattern(match)
        if match.description:
            print(f"   Note: {match.description}")
    else:
        print("❌ No rule matched — request would use original model.")

    # Show all rules and their match status
    rules = store.list()
    if rules and getattr(args, "verbose", False):
        print()
        print("All rules evaluated:")
        for r in rules:
            from .routing.rules import RouteEngine as _RE

            did_match = _RE._matches(r.pattern, model=model, prompt=prompt, token_count=token_count)
            tag = "✓" if (did_match and r.enabled) else ("skip" if not r.enabled else "✗")
            print(f"  [{tag}] {r.id}  {r.target}")


def cmd_route_enable(args: CommandArgs) -> None:
    """Enable a routing rule."""
    store = _get_route_store(args)
    ok = store.set_enabled(args.id, True)
    print(f"✅ Rule {args.id} enabled." if ok else f"⚠️  Rule {args.id} not found.")


def cmd_route_disable(args: CommandArgs) -> None:
    """Disable a routing rule."""
    store = _get_route_store(args)
    ok = store.set_enabled(args.id, False)
    print(f"✅ Rule {args.id} disabled." if ok else f"⚠️  Rule {args.id} not found.")


def _build_route_parser(sub: Subparsers) -> None:
    p_route = sub.add_parser("route", help="Manage manual model routing rules")
    rsub = p_route.add_subparsers(dest="route_cmd", required=False)

    # Common --routes flag
    _routes_flag = dict(
        flag="--routes",
        kwargs=dict(default=None, help="Path to routes.yaml (default: ~/.tokenpak/routes.yaml)"),
    )

    # route list
    p_list = rsub.add_parser("list", help="Show all routing rules")
    p_list.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_list.set_defaults(func=cmd_route_list)

    # route add
    p_add = rsub.add_parser("add", help="Add a routing rule")
    p_add.add_argument(
        "--model", default=None, help="Model glob pattern (e.g. 'gpt-4*', 'openai/*')"
    )
    p_add.add_argument("--prefix", default=None, help="Prompt prefix match (case-insensitive)")
    p_add.add_argument(
        "--min-tokens",
        dest="min_tokens",
        type=int,
        default=None,
        help="Minimum token count (inclusive)",
    )
    p_add.add_argument(
        "--max-tokens",
        dest="max_tokens",
        type=int,
        default=None,
        help="Maximum token count (inclusive)",
    )
    p_add.add_argument(
        "--target",
        required=True,
        help="Target model/provider (e.g. 'anthropic/claude-3-haiku-20240307')",
    )
    p_add.add_argument(
        "--priority",
        type=int,
        default=100,
        help="Rule priority (lower = higher priority, default 100)",
    )
    p_add.add_argument("--description", default="", help="Optional description")
    p_add.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_add.set_defaults(func=cmd_route_add)

    # route remove
    p_rm = rsub.add_parser("remove", help="Remove a routing rule by id")
    p_rm.add_argument("id", help="Rule ID to remove")
    p_rm.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_rm.set_defaults(func=cmd_route_remove)

    # route test
    p_test = rsub.add_parser("test", help="Show which rule matches a prompt")
    p_test.add_argument("prompt", nargs="?", default="", help="Prompt text to test")
    p_test.add_argument("--model", default="", help="Model name to test against")
    p_test.add_argument(
        "--tokens", type=int, default=None, help="Token count override (default: auto-estimated)"
    )
    p_test.add_argument(
        "--verbose", "-v", action="store_true", help="Show all rules and their match status"
    )
    p_test.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_test.set_defaults(func=cmd_route_test)

    # route enable / disable
    p_en = rsub.add_parser("enable", help="Enable a routing rule")
    p_en.add_argument("id", help="Rule ID")
    p_en.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_en.set_defaults(func=cmd_route_enable)

    p_dis = rsub.add_parser("disable", help="Disable a routing rule")
    p_dis.add_argument("id", help="Rule ID")
    p_dis.add_argument("--routes", default=None, help="Path to routes.yaml")
    p_dis.set_defaults(func=cmd_route_disable)
    p_route.set_defaults(
        func=_bare_help(
            "route",
            "Manage manual model routing rules",
            ["list", "add", "remove", "test", "enable", "disable"],
            exit_nonzero=True,
        )
    )


# ── Trigger commands ──────────────────────────────────────────────────────────


def _trigger_store() -> "TriggerStore":
    from tokenpak.orchestration.triggers.store import TriggerStore

    return TriggerStore()


def cmd_trigger_list(args: CommandArgs) -> None:
    import json as _json

    store = _trigger_store()
    triggers = store.list()
    if getattr(args, "json", False):
        print(
            _json.dumps(
                [
                    dict(
                        id=t.id,
                        event=t.event,
                        action=t.action,
                        enabled=t.enabled,
                        created_at=t.created_at,
                    )
                    for t in triggers
                ],
                indent=2,
            )
        )
        return
    if not triggers:
        print("No triggers registered.")
        return
    print(f"{'ID':<10} {'ENABLED':<8} {'EVENT':<35} ACTION")
    print("-" * 75)
    for t in triggers:
        enabled = "yes" if t.enabled else "no"
        print(f"{t.id:<10} {enabled:<8} {t.event:<35} {t.action}")


def cmd_trigger_add(args: CommandArgs) -> None:
    import json as _json

    store = _trigger_store()
    t = store.add(event=args.event, action=args.action)
    if getattr(args, "json", False):
        print(
            _json.dumps(
                dict(
                    id=t.id,
                    event=t.event,
                    action=t.action,
                    enabled=t.enabled,
                    created_at=t.created_at,
                ),
                indent=2,
            )
        )
        return
    print(f"Trigger added: id={t.id}  event={t.event}  action={t.action}")


def cmd_trigger_remove(args: CommandArgs) -> None:
    import json as _json

    store = _trigger_store()
    removed = store.remove(args.id)
    if getattr(args, "json", False):
        print(_json.dumps({"removed": removed, "id": args.id}, indent=2))
        return
    if removed:
        print(f"Trigger {args.id} removed.")
    else:
        print(f"No trigger with id={args.id}")


def cmd_trigger_test(args: CommandArgs) -> None:
    """Dry-run: show which registered triggers would fire for a given event."""
    import json as _json

    from tokenpak.orchestration.triggers.matcher import match_event

    store = _trigger_store()
    event = args.event
    matched = [t for t in store.list() if t.enabled and match_event(t.event, event)]
    if getattr(args, "json", False):
        print(
            _json.dumps(
                [dict(id=t.id, event=t.event, action=t.action, would_fire=True) for t in matched],
                indent=2,
            )
        )
        return
    print(f"Testing event: {event}")
    if not matched:
        print("  No triggers would fire.")
    for t in matched:
        print(f"  ✓ {t.id}  {t.event}  →  {t.action}")


def cmd_trigger_log(args: CommandArgs) -> None:
    import json as _json

    store = _trigger_store()
    logs = store.list_logs(limit=args.limit)
    if getattr(args, "json", False):
        print(
            _json.dumps(
                [
                    dict(
                        trigger_id=lg.trigger_id,
                        event=lg.event,
                        action=lg.action,
                        fired_at=lg.fired_at,
                        exit_code=lg.exit_code,
                        output=lg.output,
                    )
                    for lg in logs
                ],
                indent=2,
            )
        )
        return
    if not logs:
        print("No trigger log entries.")
        return
    for lg in logs:
        status = "✓" if lg.exit_code == 0 else "✗"
        print(f"{status} [{lg.fired_at[:19]}] {lg.trigger_id}  {lg.event}  →  {lg.action}")
        if lg.output:
            print(f"   {lg.output[:120]}")


def cmd_trigger_daemon(args: CommandArgs) -> None:
    from tokenpak.orchestration.triggers.daemon import TriggerDaemon

    store = _trigger_store()
    daemon = TriggerDaemon(store=store)
    daemon.run()


def cmd_trigger_fire(args: CommandArgs) -> None:
    """Fire an event string immediately — executes all matching enabled triggers."""
    from tokenpak.orchestration.commands import run_trigger_action
    from tokenpak.orchestration.triggers.matcher import match_event

    store = _trigger_store()
    event = args.event
    matched = [t for t in store.list() if t.enabled and match_event(t.event, event)]
    if not matched:
        print(f"No triggers matched event: {event}")
        return
    print(f"Firing event: {event} ({len(matched)} trigger(s))")
    for t in matched:
        print(f"  -> {t.id}  {t.action}")
        # Governed execution: shell=False by default; only ``shell:``-prefixed
        # actions reach the host shell, so config payloads are not shell-interpreted.
        result = run_trigger_action(t.action, timeout=30)
        store.log_fire(t, result.returncode, result.output)
        if result.timed_out:
            print("     [timeout]")
        elif result.output:
            print(f"     {result.output[:200]}")


_GIT_POST_COMMIT = """#!/bin/sh
# Installed by: tokenpak trigger hook install
tokenpak trigger fire git:commit
"""

_GIT_POST_PUSH = """#!/bin/sh
# Installed by: tokenpak trigger hook install
tokenpak trigger fire git:push
"""


def cmd_trigger_hook(args: CommandArgs) -> None:
    """Install or uninstall git hooks that emit trigger events."""
    import stat as _stat
    from pathlib import Path as _Path

    subcmd = args.hook_cmd
    git_dir = _Path(".git")
    if not git_dir.exists():
        print("Not in a git repository (no .git directory found).")
        return

    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(exist_ok=True)

    hooks = {
        "post-commit": _GIT_POST_COMMIT,
        "post-push": _GIT_POST_PUSH,
    }

    if subcmd == "install":
        for name, body in hooks.items():
            hook_path = hooks_dir / name
            existing = hook_path.read_text() if hook_path.exists() else ""
            if "tokenpak trigger fire" in existing:
                print(f"  {name}: already installed (skip)")
            elif existing.strip():
                hook_path.write_text(existing.rstrip() + "\n\n" + body.strip() + "\n")
                print(f"  {name}: appended to existing hook")
            else:
                hook_path.write_text(body)
                hook_path.chmod(
                    hook_path.stat().st_mode | _stat.S_IEXEC | _stat.S_IXGRP | _stat.S_IXOTH
                )
                print(f"  {name}: installed")
        print("Git hooks installed. Events: git:commit, git:push")

    elif subcmd == "uninstall":
        for name in hooks:
            hook_path = hooks_dir / name
            if not hook_path.exists():
                continue
            body = hook_path.read_text()
            lines = body.splitlines(keepends=True)
            filtered = [
                l
                for l in lines
                if "tokenpak trigger fire" not in l and "Installed by: tokenpak" not in l
            ]
            new_body = "".join(filtered).strip()
            if new_body:
                hook_path.write_text(new_body + "\n")
            else:
                hook_path.unlink()
            print(f"  {name}: uninstalled")
        print("Git hooks removed.")


def _build_trigger_parser(sub: Subparsers) -> None:
    p_trig = sub.add_parser("trigger", help="Manage event triggers")
    tsub = p_trig.add_subparsers(dest="trigger_cmd", required=False)

    p_list = tsub.add_parser("list", help="List all triggers")
    p_list.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output raw JSON"
    )
    p_list.set_defaults(func=cmd_trigger_list)

    p_add = tsub.add_parser("add", help="Register a new trigger")
    p_add.add_argument(
        "--event",
        required=True,
        help="Event pattern (e.g. file:changed:*.py, git:commit, cost:daily>5)",
    )
    p_add.add_argument(
        "--action", required=True, help="Action: tokenpak sub-command or shell script path"
    )
    p_add.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output raw JSON"
    )
    p_add.set_defaults(func=cmd_trigger_add)

    p_rm = tsub.add_parser("remove", help="Remove a trigger by id")
    p_rm.add_argument("id", help="Trigger ID")
    p_rm.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output raw JSON"
    )
    p_rm.set_defaults(func=cmd_trigger_remove)

    p_test = tsub.add_parser("test", help="Dry-run: show which triggers match an event")
    p_test.add_argument("--event", required=True, help="Event string to test")
    p_test.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output raw JSON"
    )
    p_test.set_defaults(func=cmd_trigger_test)

    p_log = tsub.add_parser("log", help="Show recent trigger fire log")
    p_log.add_argument("--limit", type=int, default=20)
    p_log.add_argument(
        "--json", dest="json", action="store_true", default=False, help="Output raw JSON"
    )
    p_log.set_defaults(func=cmd_trigger_log)

    tsub.add_parser("daemon", help="Start background trigger daemon").set_defaults(
        func=cmd_trigger_daemon
    )

    p_fire = tsub.add_parser("fire", help="Fire an event string and execute matching triggers")
    p_fire.add_argument(
        "event", help="Event string to fire (e.g. git:push, agent:finished:agent-1)"
    )
    p_fire.set_defaults(func=cmd_trigger_fire)

    p_hook = tsub.add_parser("hook", help="Install/uninstall git hooks for trigger events")
    hsub = p_hook.add_subparsers(dest="hook_cmd", required=True)
    hsub.add_parser("install", help="Install post-commit and post-push git hooks").set_defaults(
        func=cmd_trigger_hook
    )
    hsub.add_parser("uninstall", help="Remove tokenpak git hooks").set_defaults(
        func=cmd_trigger_hook
    )

    p_watch = tsub.add_parser("watch", help="Start file watcher for file:changed events")
    p_watch.add_argument("paths", nargs="*", help="Paths to watch (default: .)")
    p_watch.set_defaults(func=cmd_trigger_watch)
    p_trig.set_defaults(
        func=_bare_help(
            "trigger",
            "Manage event triggers",
            ["list", "add", "remove", "test", "log", "daemon", "fire", "hook", "watch"],
            exit_nonzero=True,
        )
    )


def cmd_trigger_watch(args: CommandArgs) -> None:
    """Start file watcher for file:changed events."""
    import signal

    from tokenpak.orchestration.macros.hooks import (
        is_file_watcher_running,
        start_file_watcher,
        stop_file_watcher,
    )

    paths = args.paths if args.paths else ["."]

    if not start_file_watcher(paths):
        if is_file_watcher_running():
            print("File watcher already running.")
        else:
            print("Error: Could not start file watcher. Is 'watchdog' installed?")
            print("  pip install watchdog")
        return

    print(f"File watcher started. Watching: {', '.join(paths)}")
    print("Press Ctrl+C to stop.")

    def handle_sigint(sig: int, frame: object) -> None:
        stop_file_watcher()
        print("\nFile watcher stopped.")
        exit(0)

    signal.signal(signal.SIGINT, handle_sigint)

    import time

    while True:
        time.sleep(1)


# ── Cost / Budget commands ────────────────────────────────────────────────────


def _budget_tracker() -> "BudgetTracker":
    from tokenpak.telemetry._budget_settings import BudgetSettingsError
    from tokenpak.telemetry.budget import get_budget_tracker

    try:
        return get_budget_tracker()
    except (BudgetSettingsError, OSError) as exc:
        print(f"Cannot load the budget. {exc}", file=sys.stderr)
        raise SystemExit(8) from exc


def cmd_cost(args: CommandArgs) -> None:
    """Show one period of local spending with optional live session context."""
    from tokenpak.cli._spend import cost

    local_only = getattr(args, "local", False) or args.by_model or args.export_csv
    stats = None if local_only else _proxy_get("/stats")
    cost(args, stats)


def cmd_budget_set(args: CommandArgs) -> None:
    from tokenpak.cli.commands.budget import run_budget_cmd

    run_budget_cmd(argparse.Namespace(**{**vars(args), "budget_cmd": "set"}))


def cmd_budget_status(args: CommandArgs) -> None:
    from tokenpak.cli._spend import budget_status

    budget_status(args)


def cmd_budget_history(args: CommandArgs) -> None:
    from tokenpak.cli._spend import budget_history

    budget_history(args)


# ── Forecast (Burn Rate & Cost Projections) ──────────────────────────────────


def cmd_forecast(args: CommandArgs) -> int | None:
    """Report recorded spend and compare two consecutive periods."""
    import sqlite3
    from dataclasses import asdict
    from math import isfinite

    from .cli.exit_codes import EXIT_USAGE
    from .cli.forecast import _UnreportableSpend, format_burn_rate_display, get_burn_rate

    as_json = getattr(args, "as_json", False)
    window_days = {"7d": 7, "30d": 30, "90d": 90}.get(getattr(args, "period", "7d"), 7)
    threshold = getattr(args, "alert", None)
    if threshold is not None and (not isfinite(threshold) or threshold < 0):
        return _report_error(
            "forecast", "Use a finite, non-negative USD threshold.", as_json, EXIT_USAGE
        )
    try:
        analysis = get_burn_rate(window_days=window_days)
        if as_json:
            available = analysis.data_points > 0
            alert = (
                analysis.monthly_projection > threshold
                if available and threshold is not None
                else None
            )
            payload = {
                "section": "forecast",
                "available": available,
                **asdict(analysis),
                "alert_threshold_usd": threshold,
                "alert_exceeded": alert,
            }
            if not available:
                for key in (
                    "daily_avg",
                    "weekly_avg",
                    "monthly_projection",
                    "week_over_week_trend",
                ):
                    payload[key] = None
            output = json.dumps(payload, default=str, allow_nan=False)
        else:
            # Render inside the guard so an unexpected legacy value is reported.
            output = format_burn_rate_display(analysis, threshold=threshold)
    except _UnreportableSpend as exc:
        return _report_error("forecast", str(exc), as_json)
    except (sqlite3.Error, OSError, ValueError, OverflowError, TypeError):
        return _report_error("forecast", "Cannot read the local spend history.", as_json)
    if as_json:
        print(output)
    else:
        _report_text(output)
    return None


# ── Goals (Savings Targets & Progress Tracking) ────────────────────────────────


def _get_goal_manager() -> "GoalManager":
    from .cli.goals import GoalManager

    return GoalManager()


def cmd_goals_list(args: CommandArgs) -> None:
    """List all savings goals with progress."""
    manager = _get_goal_manager()
    goals_list = manager.list_goals()

    if not goals_list:
        print("No goals defined. Create one with: tokenpak goals add")
        return

    print(f"\n{'GOAL NAME':<30} {'TYPE':<12} {'PROGRESS':<30} {'STATUS':<12}")
    print("-" * 90)

    for goal in goals_list:
        progress = manager.get_progress(goal.goal_id)
        if not progress:
            continue

        # Create progress bar
        bar_width = 20
        filled = int(bar_width * min(progress.progress_percent, 100) / 100)
        bar = "█" * filled + "░" * (bar_width - filled)

        # Status indicator
        if progress.progress_percent >= 100:
            status = "✅ DONE"
        elif progress.pace_status == "behind":
            status = "⚠️  BEHIND"
        elif progress.pace_status == "ahead":
            status = "🚀 AHEAD"
        else:
            status = "▶️  ON TRACK"

        print(
            f"{goal.name:<30} {goal.goal_type:<12} "
            f"[{bar}] {progress.progress_percent:>5.1f}%  {status:<12}"
        )

        # Show additional details
        if goal.goal_type == "savings":
            print(f"  └─ ${progress.current_value:.2f} / ${progress.target_value:.2f}")
        else:
            print(f"  └─ {progress.current_value:.1f} / {progress.target_value:.1f}")


def cmd_goals_detail(args: CommandArgs) -> None:
    """Show detailed info for a specific goal."""
    manager = _get_goal_manager()
    goal = manager.get_goal(args.goal_id)

    if not goal:
        print(f"Goal '{args.goal_id}' not found.")
        return

    progress = manager.get_progress(goal.goal_id)
    if not progress:
        print(f"No progress data for goal '{args.goal_id}'.")
        return

    print(f"\n📊 Goal: {goal.name}")
    print(f"{'─' * 60}")
    print(f"ID:              {goal.goal_id}")
    print(f"Type:            {goal.goal_type}")
    print(f"Description:     {goal.description or '(none)'}")
    print(f"Start Date:      {goal.start_date}")
    print(f"End Date:        {goal.end_date}")
    print(f"Days Elapsed:    {goal.days_elapsed()} / {goal.total_days()}")
    print(f"Days Remaining:  {goal.days_remaining()}")
    print()

    # Progress bar
    bar_width = 30
    filled = int(bar_width * min(progress.progress_percent, 100) / 100)
    bar = "█" * filled + "░" * (bar_width - filled)
    print(f"Progress:        [{bar}] {progress.progress_percent:.1f}%")

    if goal.goal_type == "savings":
        print(f"Current:         ${progress.current_value:.2f}")
        print(f"Target:          ${progress.target_value:.2f}")
        print(f"Remaining:       ${max(0, progress.target_value - progress.current_value):.2f}")
    else:
        print(f"Current:         {progress.current_value:.1f}")
        print(f"Target:          {progress.target_value:.1f}")

    print()
    print(f"Pace Status:     {progress.pace_status.upper()}")
    expected = goal.expected_progress_percent()
    print(f"Expected:        {expected:.1f}% (based on time)")
    print(f"Actual:          {progress.progress_percent:.1f}%")

    # Milestone status
    print()
    print("Milestones:")
    milestones = [25, 50, 75, 100]
    for m in milestones:
        fired = getattr(progress, f"milestone_{m}_fired", False)
        status = "✅" if fired else "⭕"
        print(f"  {status} {m}%")


def cmd_goals_add(args: CommandArgs) -> None:
    """Add a new savings goal."""
    manager = _get_goal_manager()

    goal = manager.add_goal(
        name=args.name,
        goal_type=args.type,
        target_value=args.target,
        start_date=args.start,
        end_date=args.end,
        description=args.description or "",
        metric_name=args.metric or "",
        rolling_window=args.rolling_window,
    )

    print(f"✅ Goal created: {goal.goal_id}")
    print(f"   Name: {goal.name}")
    print(f"   Type: {goal.goal_type}")
    print(f"   Target: {goal.target_value}")
    print(f"   Period: {goal.start_date} → {goal.end_date}")


def cmd_goals_edit(args: CommandArgs) -> None:
    """Edit an existing goal."""
    manager = _get_goal_manager()

    # Build update dict from provided args
    updates = {}
    if args.name:
        updates["name"] = args.name
    if args.target is not None:
        updates["target_value"] = args.target
    if args.description:
        updates["description"] = args.description
    if args.end:
        updates["end_date"] = args.end

    if not updates:
        print("No updates provided. Use --name, --target, --description, or --end.")
        return

    goal = manager.edit_goal(args.goal_id, **updates)
    if not goal:
        print(f"Goal '{args.goal_id}' not found.")
        return

    print(f"✅ Goal updated: {goal.goal_id}")
    for key, val in updates.items():
        print(f"   {key}: {val}")


def cmd_goals_delete(args: CommandArgs) -> None:
    """Delete a goal."""
    manager = _get_goal_manager()

    if not manager.delete_goal(args.goal_id):
        print(f"Goal '{args.goal_id}' not found.")
        return

    print(f"✅ Goal deleted: {args.goal_id}")


def cmd_goals_update(args: CommandArgs) -> None:
    """Update goal progress."""
    manager = _get_goal_manager()

    progress = manager.update_progress(args.goal_id, args.value)
    if not progress:
        print(f"Goal '{args.goal_id}' not found.")
        return

    goal = manager.get_goal(args.goal_id)
    if goal is None:
        print(f"Goal '{args.goal_id}' not found.")
        return
    print(f"✅ Progress updated for {goal.name}")
    print(f"   Current: {progress.current_value}")
    print(f"   Target: {progress.target_value}")
    print(f"   Progress: {progress.progress_percent:.1f}%")
    print(f"   Pace: {progress.pace_status.upper()}")

    # Check milestones
    milestones = manager.check_milestones(args.goal_id)
    for m in milestones:
        print(f"   {m['message']}")


def cmd_goals_export(args: CommandArgs) -> None:
    """Export goals to JSON, without a secret in a name, a description or another text."""
    import json
    from pathlib import Path

    from tokenpak._console import console_text
    from tokenpak.proxy._retention_policy import _redact_export_value

    manager = _get_goal_manager()
    goals_list = manager.list_goals()

    export = _redact_export_value(
        {
            "goals": [g.to_dict() for g in goals_list],
            "progress": {gid: p.to_dict() for gid, p in manager.progress.items()},
            "summary": manager.get_summary_stats(),
        }
    )

    if args.output:
        path = Path(args.output)
        with open(path, "w") as f:
            json.dump(export, f, indent=2)
        print(console_text(f"✅ Exported to {path}"))
    else:
        print(json.dumps(export, indent=2))


def cmd_goals_history(args: CommandArgs) -> None:
    """Show goal history and milestones."""
    manager = _get_goal_manager()
    goals_list = manager.list_goals()

    if not goals_list:
        print("No goals defined.")
        return

    print(f"\n{'GOAL':<30} {'MILESTONE':<12} {'ACHIEVED':<20}")
    print("-" * 65)

    for goal in goals_list:
        progress = manager.get_progress(goal.goal_id)
        if not progress:
            continue

        milestones = []
        if progress.milestone_25_fired:
            milestones.append("25%")
        if progress.milestone_50_fired:
            milestones.append("50%")
        if progress.milestone_75_fired:
            milestones.append("75%")
        if progress.milestone_100_fired:
            milestones.append("100%")

        if milestones:
            for i, m in enumerate(milestones):
                prefix = goal.name if i == 0 else ""
                print(f"{prefix:<30} {m:<12}")


def cmd_goals_compare(args: CommandArgs) -> None:
    """Compare goal progress."""
    manager = _get_goal_manager()
    goals_list = manager.list_goals()

    if len(goals_list) < 2:
        print("Need at least 2 goals to compare.")
        return

    print(f"\n{'GOAL':<30} {'PROGRESS':<12} {'PACE':<12} {'DAYS LEFT':<12}")
    print("-" * 70)

    for goal in goals_list:
        progress = manager.get_progress(goal.goal_id)
        if not progress:
            continue

        print(
            f"{goal.name:<30} {progress.progress_percent:>10.1f}%  "
            f"{progress.pace_status:<12} {goal.days_remaining():>10}"
        )


def _build_goals_parser(sub: Subparsers) -> None:
    """Add goals subparser."""
    p_goals = sub.add_parser("goals", help="Manage savings goals and track progress")
    gsub = p_goals.add_subparsers(dest="goals_cmd", required=False)

    # List goals (default)
    p_list = gsub.add_parser("list", help="List all goals")
    p_list.set_defaults(func=cmd_goals_list)

    # Detail
    p_detail = gsub.add_parser("detail", help="Show details for a specific goal")
    p_detail.add_argument("goal_id", help="Goal ID")
    p_detail.set_defaults(func=cmd_goals_detail)

    # Add goal
    p_add = gsub.add_parser("add", help="Create a new goal")
    p_add.add_argument("--name", required=True, help="Goal name")
    p_add.add_argument(
        "--type",
        required=True,
        choices=["savings", "compression", "cache", "metric"],
        help="Goal type",
    )
    p_add.add_argument("--target", required=True, type=float, help="Target value")
    p_add.add_argument("--start", help="Start date (YYYY-MM-DD, default: today)")
    p_add.add_argument("--end", help="End date (YYYY-MM-DD, default: 30 days from start)")
    p_add.add_argument("--description", help="Goal description")
    p_add.add_argument("--metric", help="Custom metric name (for metric type)")
    p_add.add_argument("--rolling-window", action="store_true", help="Enable weekly pace tracking")
    p_add.set_defaults(func=cmd_goals_add)

    # Edit goal
    p_edit = gsub.add_parser("edit", help="Edit an existing goal")
    p_edit.add_argument("goal_id", help="Goal ID to edit")
    p_edit.add_argument("--name", help="New goal name")
    p_edit.add_argument("--target", type=float, help="New target value")
    p_edit.add_argument("--description", help="New description")
    p_edit.add_argument("--end", help="New end date (YYYY-MM-DD)")
    p_edit.set_defaults(func=cmd_goals_edit)

    # Delete goal
    p_delete = gsub.add_parser("delete", help="Delete a goal")
    p_delete.add_argument("goal_id", help="Goal ID to delete")
    p_delete.set_defaults(func=cmd_goals_delete)

    # Update progress
    p_update = gsub.add_parser("update", help="Update goal progress")
    p_update.add_argument("goal_id", help="Goal ID")
    p_update.add_argument("value", type=float, help="New current value")
    p_update.set_defaults(func=cmd_goals_update)

    # Export
    p_export = gsub.add_parser("export", help="Export goals to JSON")
    p_export.add_argument("--output", "-o", help="Output file (default: stdout)")
    p_export.set_defaults(func=cmd_goals_export, json_output=True)

    # History
    p_history = gsub.add_parser("history", help="Show milestone history")
    p_history.set_defaults(func=cmd_goals_history)

    # Compare
    p_compare = gsub.add_parser("compare", help="Compare goal progress")
    p_compare.set_defaults(func=cmd_goals_compare)

    # Default to list if no subcommand
    p_goals.set_defaults(func=cmd_goals_list)


def _build_cost_parser(sub: Subparsers) -> None:
    p_cost = sub.add_parser("cost", help="Show API cost summary")
    periods = p_cost.add_mutually_exclusive_group()
    periods.add_argument("--week", action="store_true", help="Show the last seven calendar days")
    periods.add_argument("--month", action="store_true", help="Show this month through today")
    p_cost.add_argument("--local", action="store_true", help="Skip the live proxy session lookup")
    p_cost.add_argument("--by-model", action="store_true", help="Break down by model")
    cost_output_group = p_cost.add_mutually_exclusive_group()
    cost_output_group.add_argument("--export-csv", action="store_true", help="Export as CSV")
    cost_output_group.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    p_cost.set_defaults(func=cmd_cost)

    # Subcommands for cost
    cost_sub = p_cost.add_subparsers(dest="cost_subcmd")
    p_show_budget = cost_sub.add_parser("show-budget", help="Show budget status and alerts")
    p_show_budget.add_argument("--config", help="Inspect legacy cost_budget limits in a JSON file")
    p_show_budget.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit one JSON report",
    )
    p_show_budget.set_defaults(func=cmd_cost_show_budget)


def _budget_percentage(raw: str) -> float:
    value = float(raw.strip().removesuffix("%"))
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("expected a percentage from 0 to 100")
    return value


def _budget_limit(raw: str) -> float:
    import math

    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a positive, finite USD amount")
    return value


def _history_limit(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= sys.maxsize:
        raise argparse.ArgumentTypeError("expected a positive number of rows")
    return value


def _build_budget_parser(sub: Subparsers) -> None:
    from tokenpak.cli.commands.budget import run_budget_cmd

    p_budget = sub.add_parser("budget", help="Manage budget limits")
    bsub = p_budget.add_subparsers(dest="budget_cmd", required=False)

    p_set = bsub.add_parser("set", help="Configure budget limits")
    p_set.add_argument(
        "--daily", type=_budget_limit, metavar="USD", help="Daily spend limit in USD"
    )
    p_set.add_argument(
        "--monthly", type=_budget_limit, metavar="USD", help="Monthly spend limit in USD"
    )
    p_set.add_argument(
        "--alert-at", type=_budget_percentage, metavar="PCT", help="Alert threshold %% (default 80)"
    )
    p_set.add_argument(
        "--hard-stop",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Store the limit preference for enforcing clients. This does not enable proxy blocking.",
    )
    p_set.set_defaults(func=cmd_budget_set)

    p_clear = bsub.add_parser("clear", help="Remove a limit without deleting spend history")
    p_clear.add_argument("target", choices=("daily", "monthly", "all"))
    p_clear.set_defaults(func=run_budget_cmd)

    p_alert = bsub.add_parser("alert", help="Read or change the alert percentage")
    p_alert.add_argument(
        "--at", type=_budget_percentage, metavar="PCT", help="Alert threshold from 0 to 100"
    )
    p_alert.set_defaults(func=run_budget_cmd)

    for name in ("status", "show"):
        p_status = bsub.add_parser(name, help="Show current budget status")
        p_status.add_argument(
            "--json", dest="as_json", action="store_true", help="Emit one JSON report"
        )
        p_status.set_defaults(func=cmd_budget_status)

    p_hist = bsub.add_parser("history", help="Show recent spend records")
    p_hist.add_argument("--limit", type=_history_limit, default=20)
    p_hist.add_argument("--month", action="store_true", help="Show this month")
    p_hist.add_argument("--json", dest="as_json", action="store_true", help="Emit a JSON report")
    p_hist.set_defaults(func=cmd_budget_history)

    p_intelligence = bsub.add_parser(
        "intelligence", help="Show budget burn rate, depletion ETA, and suggestions"
    )
    p_intelligence.add_argument("--raw", action="store_true", help="Output JSON")
    p_intelligence.set_defaults(func=run_budget_cmd)

    p_budget.set_defaults(func=lambda a: p_budget.print_help())


def _build_forecast_parser(sub: Subparsers) -> None:
    p_forecast = sub.add_parser("forecast", help="Cost burn rate & projections")
    p_forecast.add_argument(
        "--period", choices=["7d", "30d", "90d"], default="7d", help="Analysis window (default: 7d)"
    )
    p_forecast.add_argument(
        "--alert",
        type=float,
        metavar="USD",
        help="Alert if monthly projection exceeds this USD amount",
    )
    p_forecast.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output spend, trend and alert status as JSON",
    )
    p_forecast.set_defaults(func=cmd_forecast)


# ── top-level lock subcommand ─────────────────────────────────────────────────


def cmd_lock_claim(args: CommandArgs) -> None:
    import time as _time

    from tokenpak.orchestration.locks import FileLockManager, LockConflictError

    mgr = FileLockManager(agent_id=args.agent or None, timeout_s=args.timeout)
    try:
        record = mgr.claim(args.path, timeout_s=args.timeout)
        print(f"✅ Lock claimed: {record['path']}")
        print(f"   Agent:      {record['agent']}")
        exp = record["expires"]
        print(f"   Expires in: {exp - _time.time():.0f}s  (at epoch {exp:.0f})")
    except LockConflictError as e:
        print(f"❌ {e}")
        raise SystemExit(1)


def cmd_lock_release(args: CommandArgs) -> None:
    from tokenpak.orchestration.locks import FileLockManager

    mgr = FileLockManager(agent_id=args.agent or None)
    released = mgr.release(args.path)
    if released:
        print(f"✅ Released: {args.path}")
    else:
        print(f"⚠️  No lock held by this agent on: {args.path}")


def cmd_lock_query(args: CommandArgs) -> None:
    import time as _time

    from tokenpak.orchestration.locks import FileLockManager

    mgr = FileLockManager(agent_id=args.agent or None)
    record = mgr.query(args.path)
    if record is None:
        print(f"🔓 Unlocked: {args.path}")
    else:
        remaining = max(0, record.get("expires", 0) - _time.time())
        print(f"🔒 Locked:   {record['path']}")
        print(f"   Agent:      {record['agent']}")
        print(f"   PID:        {record.get('pid', '?')}")
        print(f"   Expires in: {remaining:.0f}s")


def cmd_lock_list(args: CommandArgs) -> None:
    import time as _time

    from tokenpak.orchestration.locks import FileLockManager

    mgr = FileLockManager(agent_id=args.agent or None)
    mgr.prune_expired()
    locks = mgr.locks()
    if not locks:
        print("No active locks.")
        return
    now = _time.time()
    print(f"{'Path':<50} {'Agent':<15} {'Expires In':>12}")
    print("-" * 80)
    for lock in locks:
        remaining = max(0, lock.get("expires", 0) - now)
        path = lock.get("path", "?")
        if len(path) > 49:
            path = "…" + path[-48:]
        print(f"{path:<50} {lock.get('agent', '?'):<15} {remaining:>10.0f}s")


def cmd_lock_renew(args: CommandArgs) -> None:
    import time as _time

    from tokenpak.orchestration.locks import FileLockManager, LockConflictError, LockExpiredError

    mgr = FileLockManager(agent_id=args.agent or None, timeout_s=args.timeout)
    try:
        record = mgr.renew(args.path, timeout_s=args.timeout)
        exp = record["expires"]
        print(f"🔄 Renewed: {record['path']}")
        print(f"   Agent:      {record['agent']}")
        print(f"   Expires in: {exp - _time.time():.0f}s")
    except LockExpiredError as e:
        print(f"⚠️  {e}")
        raise SystemExit(1)
    except LockConflictError as e:
        print(f"❌ {e}")
        raise SystemExit(1)


def _build_pak_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak pak`` subcommand (PakRecall Phase 1).

    Implementation lives in :mod:`tokenpak.cli.commands.pak` to keep the
    handler module isolated and grow naturally as Phase 2+ adds
    ``recall|hydrate|promote|prune`` actions alongside ``plan``. Lazy import
    keeps ``tokenpak --help`` fast.
    """
    from tokenpak.cli.commands.pak import build_pak_parser

    build_pak_parser(sub)


def _build_cache_audit_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak cache-audit`` prompt-cache forensics command."""
    from tokenpak.cli.commands.cache_audit import build_cache_audit_parser

    build_cache_audit_parser(sub)


def _build_reroute_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak reroute`` session continue-vs-cold-start command."""
    from tokenpak.cli.commands.reroute import build_reroute_parser

    build_reroute_parser(sub)


def _build_protocol_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak protocol`` subcommand (with deprecated ``tip`` alias).

    Implementation lives in :mod:`tokenpak.cli.commands.protocol`.
    """
    from tokenpak.cli.commands.protocol import build_protocol_parser

    build_protocol_parser(sub)


def _build_statusline_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak statusline`` footer customizer subcommand."""
    from tokenpak.cli.commands.statusline import build_statusline_parser

    build_statusline_parser(sub)


def _build_features_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak features`` subcommand (Beta 1, Packet G)."""
    from tokenpak.cli.commands.features import build_features_parser

    build_features_parser(sub)


def _build_dispatch_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak dispatch`` command group (Dispatch v0.1-alpha).

    TokenPak Dispatch is the OSS workflow-control layer:
    Decision Inbox + ``run|status|inspect|decisions|approve|reject|pause|resume|
    cancel|discard-late|delivery|receipt`` verbs over the Run Ledger.
    Implementation lives in :mod:`tokenpak.cli.commands.dispatch_cmd`; lazy
    import keeps ``tokenpak --help`` fast.
    """
    # Dispatch runtime is excluded from the released wheel (preview / main-only).
    # Register the command group only when the orchestration package is present
    # in this build; in the slim released package it is cleanly absent.
    import importlib.util

    if importlib.util.find_spec("tokenpak.orchestration.dispatch") is None:
        return
    from tokenpak.cli.commands.dispatch_cmd import build_dispatch_parser

    build_dispatch_parser(sub)


def _build_home_parser(sub: Subparsers) -> None:
    """Register the ``tokenpak home`` subcommand (Beta 1).

    Subcommands: ``path | init | validate | explain | migrate``.
    Implementation lives in :mod:`tokenpak.cli.commands.home_cmd`. The
    verb is ``home`` rather than ``config`` because the existing
    ``config`` parser owns proxy config.yaml lifecycle commands; this
    family owns the TokenPak home directory.
    """
    from tokenpak.cli.commands.home_cmd import build_home_parser

    build_home_parser(sub)


def _build_lock_parser(sub: Subparsers) -> None:
    p_lock = sub.add_parser("lock", help="File lock management for multi-agent coordination")
    lsub = p_lock.add_subparsers(dest="lock_cmd", required=False)

    # claim
    p_claim = lsub.add_parser("claim", help="Claim a lock on a file or directory")
    p_claim.add_argument("path", help="File or directory path to lock")
    p_claim.add_argument(
        "--timeout",
        type=int,
        default=1800,
        metavar="SECONDS",
        help="Lock TTL in seconds (default 1800 = 30 min)",
    )
    p_claim.add_argument("--agent", default=None, help="Agent id override")
    p_claim.set_defaults(func=cmd_lock_claim)

    # release
    p_release = lsub.add_parser("release", help="Release a held lock")
    p_release.add_argument("path", help="File or directory path to release")
    p_release.add_argument("--agent", default=None, help="Agent id override")
    p_release.set_defaults(func=cmd_lock_release)

    # query
    p_query = lsub.add_parser("query", help="Query who holds a lock on a path")
    p_query.add_argument("path", help="File or directory path to query")
    p_query.add_argument("--agent", default=None, help="Agent id override (for manager context)")
    p_query.set_defaults(func=cmd_lock_query)

    # list
    p_list = lsub.add_parser("list", help="List all active locks")
    p_list.add_argument("--agent", default=None, help="Filter by agent id (display context only)")
    p_list.set_defaults(func=cmd_lock_list)

    # renew (heartbeat)
    p_renew = lsub.add_parser("renew", help="Renew (heartbeat) a held lock to extend its TTL")
    p_renew.add_argument("path", help="File or directory path to renew")
    p_renew.add_argument(
        "--timeout",
        type=int,
        default=1800,
        metavar="SECONDS",
        help="New TTL in seconds (default 1800 = 30 min)",
    )
    p_renew.add_argument("--agent", default=None, help="Agent id override")
    p_renew.set_defaults(func=cmd_lock_renew)
    p_lock.set_defaults(func=lambda a: p_lock.print_help())


# ── agent lock/unlock/locks commands ─────────────────────────────────────────


def cmd_agent_lock(args: CommandArgs) -> None:
    from tokenpak.orchestration.locks import FileLockManager, LockConflictError

    mgr = FileLockManager(agent_id=args.agent or None)
    try:
        record = mgr.claim(args.path, timeout_s=args.timeout)
        print(f"✅ Lock acquired: {record['path']}")
        print(f"   Agent:   {record['agent']}")
        print(
            f"   Expires: {record['expires']:.0f} (in {record['expires'] - __import__('time').time():.0f}s)"
        )
    except LockConflictError as e:
        print(f"❌ {e}")
        raise SystemExit(1)


def cmd_agent_unlock(args: CommandArgs) -> None:
    from tokenpak.orchestration.locks import FileLockManager

    mgr = FileLockManager(agent_id=args.agent or None)
    released = mgr.release(args.path)
    if released:
        print(f"✅ Lock released: {args.path}")
    else:
        print(f"⚠️  No lock held by this agent on: {args.path}")


def cmd_agent_locks(args: CommandArgs) -> None:
    import time

    from tokenpak.orchestration.locks import FileLockManager

    mgr = FileLockManager(agent_id=args.agent or None)
    mgr.prune_expired()
    locks = mgr.locks()
    if not locks:
        print("No active locks.")
        return
    print(f"{'Path':<50} {'Agent':<15} {'Expires In':>12}")
    print("-" * 80)
    now = time.time()
    for lock in locks:
        remaining = max(0, lock.get("expires", 0) - now)
        path = lock.get("path", "?")
        if len(path) > 49:
            path = "…" + path[-48:]
        print(f"{path:<50} {lock.get('agent', '?'):<15} {remaining:>10.0f}s")


_AgentReadResult = TypeVar("_AgentReadResult")


def _read_agent_registry(read: Callable[..., _AgentReadResult]) -> _AgentReadResult:
    """Read the agent registry strictly, so a damaged file is not shown as empty."""
    try:
        return read(strict=True)
    except ValueError as exc:
        print(
            f"Error: {_display_text(str(exc))}. No agents were read and the file was left "
            "unchanged; repair or move it, then try again.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def cmd_agent_list(args: CommandArgs) -> None:
    """List registered agents."""
    import json as json_mod

    from tokenpak.orchestration.registry import AgentRegistry

    registry = AgentRegistry()
    if args.all:
        agents = _read_agent_registry(registry.list_all)
    else:
        agents = _read_agent_registry(registry.list_active)

    if args.json:
        print(json_mod.dumps([a.to_dict() for a in agents], indent=2))
        return

    if not agents:
        print("No registered agents.")
        return

    print(f"{'ID':<10} {'Name':<12} {'Hostname':<15} {'Status':<10} {'Heartbeat':<12}")
    print("-" * 65)
    for a in agents:
        age = a.heartbeat_age_seconds()
        if age < 60:
            hb = f"{age:.0f}s ago"
        elif age < 3600:
            hb = f"{age / 60:.0f}m ago"
        else:
            hb = f"{age / 3600:.1f}h ago"
        stale = " (stale)" if a.is_stale() else ""
        print(f"{a.agent_id:<10} {a.name:<12} {a.hostname:<15} {a.status:<10} {hb}{stale}")


def cmd_agent_register(args: CommandArgs) -> None:
    """Register this agent."""
    import json as json_mod

    from tokenpak.orchestration.registry import AgentRegistry

    hostname = args.hostname or socket.gethostname()
    capabilities = {
        "gpu": args.gpu,
        "memory_gb": args.memory,
        "specialties": args.specialties,
        "provider_access": args.providers,
        "max_concurrent": 1,
    }

    registry = AgentRegistry()
    agent_id = registry.register(args.name, hostname, capabilities)

    if args.json:
        agent = registry.get(agent_id)
        if agent is None:
            raise RuntimeError(f"registered agent {agent_id} could not be reloaded")
        print(json_mod.dumps(agent.to_dict(), indent=2))
    else:
        print(f"✅ Registered: {args.name} @ {hostname} (id: {agent_id})")


def cmd_agent_deregister(args: CommandArgs) -> None:
    """Remove agent from registry."""
    from tokenpak.orchestration.registry import AgentRegistry

    registry = AgentRegistry()
    if registry.deregister(args.agent_id):
        print(f"✅ Deregistered: {args.agent_id}")
    else:
        print(f"⚠️  Agent not found: {args.agent_id}")


def cmd_agent_heartbeat(args: CommandArgs) -> None:
    """Send heartbeat for agent."""
    from tokenpak.orchestration.registry import AgentRegistry

    registry = AgentRegistry()
    if registry.heartbeat(args.agent_id, status=args.status, current_task=args.task):
        print(f"✅ Heartbeat: {args.agent_id}")
    else:
        print(f"⚠️  Agent not found: {args.agent_id}")


def cmd_agent_match(args: CommandArgs) -> None:
    """Find agents matching requirements."""
    import json as json_mod

    from tokenpak.orchestration.capabilities import CapabilityMatcher, TaskRequirements

    requirements = TaskRequirements(
        requires_gpu=True if args.gpu else None,
        min_memory_gb=args.memory,
        required_specialties=args.specialty or [],
        required_providers=args.provider or [],
    )

    from tokenpak.orchestration.registry import get_registry

    registry = get_registry()
    _read_agent_registry(registry.list_all)
    matcher = CapabilityMatcher(registry=registry)
    matches = matcher.match(requirements)

    if args.json:
        print(json_mod.dumps([m.to_dict() for m in matches], indent=2))
        return

    if not matches:
        print("No matching agents found.")
        return

    print(f"{'Score':<8} {'ID':<10} {'Name':<12} {'Reasons'}")
    print("-" * 60)
    for m in matches:
        reasons = ", ".join(m.reasons[:3]) if m.reasons else "-"
        print(f"{m.score:<8.1f} {m.agent.agent_id:<10} {m.agent.name:<12} {reasons}")


def cmd_agent_prune(args: CommandArgs) -> None:
    """Remove stale agents."""
    from tokenpak.orchestration.registry import AgentRegistry

    registry = AgentRegistry()
    count = registry.prune_stale()
    if count:
        print(f"✅ Pruned {count} stale agent(s)")
    else:
        print("No stale agents to prune.")


def cmd_agent_handoff(args: CommandArgs) -> None:
    """Dispatch to handoff command handler."""
    from .cli.commands.handoff import handoff_cmd

    handoff_cmd(args)


def _build_agent_parser(sub: Subparsers) -> None:
    p_agent = sub.add_parser("agent", help="Agent coordination (locks, registry, capabilities)")
    asub = p_agent.add_subparsers(dest="agent_cmd", required=False)

    # --- Lock commands ---
    p_lock = asub.add_parser("lock", help="Claim a file lock")
    p_lock.add_argument("path", help="File path to lock")
    p_lock.add_argument(
        "--timeout",
        type=int,
        default=600,
        metavar="SECONDS",
        help="Lock TTL in seconds (default 600)",
    )
    p_lock.add_argument("--agent", default=None, help="Agent id override")
    p_lock.set_defaults(func=cmd_agent_lock)

    p_unlock = asub.add_parser("unlock", help="Release a file lock")
    p_unlock.add_argument("path", help="File path to unlock")
    p_unlock.add_argument("--agent", default=None, help="Agent id override")
    p_unlock.set_defaults(func=cmd_agent_unlock)

    p_locks = asub.add_parser("locks", help="List all active locks")
    p_locks.add_argument("--agent", default=None, help="Filter by agent id")
    p_locks.set_defaults(func=cmd_agent_locks)

    # --- Registry commands ---
    p_list = asub.add_parser("list", help="List registered agents")
    p_list.add_argument("--all", action="store_true", help="Include stale agents")
    p_list.add_argument("--json", action="store_true", help="JSON output")
    p_list.set_defaults(func=cmd_agent_list)

    p_register = asub.add_parser("register", help="Register this agent")
    p_register.add_argument("name", help="Agent name (e.g., agent-1, agent-2)")
    p_register.add_argument("--hostname", default=None, help="Hostname (default: auto-detect)")
    p_register.add_argument("--gpu", action="store_true", help="Has GPU")
    p_register.add_argument("--memory", type=float, default=4.0, help="Memory in GB")
    p_register.add_argument(
        "--specialties", nargs="*", default=[], help="Specialties (e.g., code research)"
    )
    p_register.add_argument("--providers", nargs="*", default=["anthropic"], help="Provider access")
    p_register.add_argument("--json", action="store_true", help="JSON output")
    p_register.set_defaults(func=cmd_agent_register)

    p_deregister = asub.add_parser("deregister", help="Remove an agent from registry")
    p_deregister.add_argument("agent_id", help="Agent ID to remove")
    p_deregister.set_defaults(func=cmd_agent_deregister)

    p_heartbeat = asub.add_parser("heartbeat", help="Send heartbeat for an agent")
    p_heartbeat.add_argument("agent_id", help="Agent ID")
    p_heartbeat.add_argument(
        "--status", choices=["active", "busy", "draining"], help="Update status"
    )
    p_heartbeat.add_argument("--task", default=None, help="Current task name")
    p_heartbeat.set_defaults(func=cmd_agent_heartbeat)

    p_match = asub.add_parser("match", help="Find agents matching requirements")
    p_match.add_argument("--gpu", action="store_true", help="Require GPU")
    p_match.add_argument("--memory", type=float, default=None, help="Minimum memory GB")
    p_match.add_argument("--specialty", nargs="*", default=[], help="Required specialties")
    p_match.add_argument("--provider", nargs="*", default=[], help="Required providers")
    p_match.add_argument("--json", action="store_true", help="JSON output")
    p_match.set_defaults(func=cmd_agent_match)

    p_prune = asub.add_parser("prune", help="Remove stale agents")
    p_prune.set_defaults(func=cmd_agent_prune)

    # handoff subcommand
    p_handoff = asub.add_parser("handoff", help="Context handoff between agents")
    hsub = p_handoff.add_subparsers(dest="handoff_cmd", required=True)

    hc = hsub.add_parser("create", help="Create a context handoff")
    hc.add_argument("--from", dest="handoff_from", required=True, help="Sending agent")
    hc.add_argument("--to", dest="handoff_to", required=True, help="Receiving agent")
    hc.add_argument(
        "--ref",
        action="append",
        metavar="TYPE:PATH[:DESC]",
        help="Context ref (repeatable). A URL as the path takes no DESC",
    )
    hc.add_argument("--done", metavar="TEXT", help="What was done")
    hc.add_argument("--next", dest="whats_next", metavar="TEXT", help="What comes next")
    hc.add_argument("--file", action="append", metavar="PATH", help="Relevant file (repeatable)")
    hc.add_argument(
        "--ttl", type=float, default=24.0, metavar="HOURS", help="TTL in hours (default 24)"
    )
    hc.set_defaults(func=cmd_agent_handoff)

    hr = hsub.add_parser("receive", help="Receive and validate a handoff")
    hr.add_argument("handoff_id", help="Handoff ID")
    hr.set_defaults(func=cmd_agent_handoff)

    ha = hsub.add_parser("apply", help="Apply a handoff (load context)")
    ha.add_argument("handoff_id", help="Handoff ID")
    ha.set_defaults(func=cmd_agent_handoff)

    hl = hsub.add_parser("list", help="List handoffs")
    hl.add_argument("--to", dest="handoff_to", metavar="AGENT", help="Filter by recipient")
    hl.add_argument("--from", dest="handoff_from", metavar="AGENT", help="Filter by sender")
    hl.add_argument("--status", metavar="STATUS", help="Filter by status")
    hl.set_defaults(func=cmd_agent_handoff)

    hs = hsub.add_parser("show", help="Show handoff details")
    hs.add_argument("handoff_id", help="Handoff ID")
    hs.set_defaults(func=cmd_agent_handoff)

    he = hsub.add_parser("expire", help="Expire stale handoffs")
    he.set_defaults(func=cmd_agent_handoff)
    p_agent.set_defaults(
        func=_bare_help(
            "agent",
            "Agent coordination (locks, registry, capabilities)",
            [
                "lock",
                "unlock",
                "locks",
                "list",
                "register",
                "deregister",
                "heartbeat",
                "match",
                "prune",
                "handoff",
            ],
        )
    )


# ── Replay commands ───────────────────────────────────────────────────────────


def _replay_store_path() -> str:
    """Return the default replay store path (honouring XDG convention)."""
    return str(_paths.write_home() / "replay.db")


def _get_replay_store() -> "ReplayStore":
    from tokenpak.telemetry.replay import get_replay_store

    return get_replay_store(_replay_store_path())


def cmd_replay_list(args: CommandArgs) -> None:
    """List recent replay entries."""
    store = _get_replay_store()
    entries = store.list(limit=args.limit, provider=args.provider or None)
    if not entries:
        print("No replay entries found.  Run tokenpak via the proxy to capture sessions.")
        return
    print(f"{'':2} {'ID':<10} {'TIMESTAMP':<20} {'PROVIDER/MODEL':<30} {'TOKENS':>12} {'SAVED':>7}")
    print("-" * 88)
    for e in entries:
        has_content = "📦" if e.messages is not None else "  "
        ts = e.timestamp.strftime("%Y-%m-%d %H:%M:%S")
        pm = f"{e.provider}/{e.model}"
        if len(pm) > 29:
            pm = pm[:26] + "..."
        tokens_str = f"{e.input_tokens_raw}→{e.input_tokens_sent}"
        print(
            f"{has_content} {e.replay_id:<10} {ts:<20} {pm:<30} {tokens_str:>12} {e.savings_pct:>6.1f}%"
        )
    print(
        f"\n{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}  (📦 = content captured, eligible for replay)"
    )


def cmd_replay_show(args: CommandArgs) -> None:
    """Show details of a single replay entry."""
    store = _get_replay_store()
    e = store.get(args.id)
    if e is None:
        print(f"No entry found with id: {args.id}")
        raise SystemExit(1)
    ts = e.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
    savings_tok = e.tokens_saved
    print(f"Replay Entry: {e.replay_id}")
    print(f"  Timestamp : {ts}")
    print(f"  Provider  : {e.provider}")
    print(f"  Model     : {e.model}")
    print(f"  Tokens raw: {e.input_tokens_raw:,}")
    print(f"  Tokens sent:{e.input_tokens_sent:,}")
    print(f"  Saved     : {savings_tok:,} ({e.savings_pct}%)")
    print(f"  Cost      : ${e.cost_usd:.6f}")
    if e.metadata:
        print(f"  Metadata  : {json.dumps(e.metadata)}")
    if e.messages is not None:
        print(f"\n  Messages  : {len(e.messages)} message(s) captured")
        if getattr(args, "show_messages", False):
            print(json.dumps(e.messages, indent=2))
    else:
        print("\n  Messages  : not captured (content capture was disabled)")
    if e.response is not None and getattr(args, "show_messages", False):
        print(f"\n  Response:\n{json.dumps(e.response, indent=2)}")


def _compress_messages(messages: Sequence[JsonObject], aggressive: bool = False) -> tuple[str, int]:
    """Compress message content and return (compressed_text, token_count)."""
    from .compression.processors.text import TextProcessor
    from .telemetry.tokens import count_tokens

    proc = TextProcessor(aggressive=aggressive)
    parts: list[JsonObject] = []
    for msg in messages:
        role_value = msg.get("role", "unknown")
        role = role_value if isinstance(role_value, str) else str(role_value)
        content = msg.get("content", "")
        if isinstance(content, list):
            # multi-part content (vision etc.)
            text_parts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "text"
            ]
            content = "\n".join(text_parts)
        if not isinstance(content, str):
            content = str(content)
        compressed = proc.process(content) if content else ""
        parts.append({"role": role, "content": compressed})

    combined = json.dumps(parts)
    return combined, count_tokens(combined)


def cmd_replay_run(args: CommandArgs) -> None:
    """Re-run a captured session with different settings (zero API cost)."""
    from .telemetry.tokens import count_tokens

    store = _get_replay_store()
    e = store.get(args.id)
    if e is None:
        print(f"No entry found with id: {args.id}")
        raise SystemExit(1)

    if e.messages is None:
        print(f"Entry {args.id} has no captured messages — cannot replay.")
        print("Enable content capture (proxy content-capture=true) to record messages.")
        raise SystemExit(1)

    model_label = args.model or e.model
    aggressive = getattr(args, "aggressive", False)
    no_compress = getattr(args, "no_compress", False)
    show_diff = getattr(args, "diff", False)

    replay_messages: list[JsonObject] = []
    for message in e.messages:
        if isinstance(message, dict):
            replay_messages.append(_json_object(message))
        else:
            replay_messages.append({"role": "unknown", "content": str(message)})

    raw_combined = json.dumps(replay_messages)
    raw_tokens = count_tokens(raw_combined)

    print(f"Replaying [{e.replay_id}] — original: {e.provider}/{e.model}")
    print(f"  Re-running as: {model_label}")
    print()

    if no_compress:
        result_tokens = raw_tokens
        mode_label = "no compression"
        compressed_messages = replay_messages
    else:
        _compressed, result_tokens = _compress_messages(replay_messages, aggressive=aggressive)
        try:
            parsed_messages = json.loads(_compressed)
            compressed_messages = (
                [_json_object(message) for message in parsed_messages if isinstance(message, dict)]
                if isinstance(parsed_messages, list)
                else replay_messages
            )
        except Exception:
            compressed_messages = replay_messages
        mode_label = "aggressive compression" if aggressive else "standard compression"

    saved = raw_tokens - result_tokens
    pct = round(saved / max(raw_tokens, 1) * 100, 1)
    orig_saved_pct = e.savings_pct

    print(f"  Mode          : {mode_label}")
    print(f"  Raw tokens    : {raw_tokens:,}")
    print(f"  Result tokens : {result_tokens:,}")
    print(f"  Saved         : {saved:,} ({pct}%)")
    print()
    print(
        f"  Original run  : {e.input_tokens_raw:,} → {e.input_tokens_sent:,} (-{orig_saved_pct}%)"
    )

    delta = e.input_tokens_sent - result_tokens
    if delta > 0:
        print(f"  Improvement   : -{delta:,} tokens vs original run ✓")
    elif delta < 0:
        print(f"  Delta vs orig : +{abs(delta):,} tokens (original was more compressed)")
    else:
        print("  Delta vs orig : no change")

    if show_diff and not no_compress:
        print()
        print("─── Diff (first message) ───")
        orig_first = replay_messages[0].get("content", "") if replay_messages else ""
        comp_first = compressed_messages[0].get("content", "") if compressed_messages else ""
        if isinstance(orig_first, list):
            orig_first = " ".join(c.get("text", "") for c in orig_first if isinstance(c, dict))
        if isinstance(comp_first, list):
            comp_first = " ".join(c.get("text", "") for c in comp_first if isinstance(c, dict))
        if not isinstance(orig_first, str):
            orig_first = str(orig_first)
        if not isinstance(comp_first, str):
            comp_first = str(comp_first)
        orig_lines = orig_first.splitlines()
        comp_lines = comp_first.splitlines()
        import difflib

        diff = list(
            difflib.unified_diff(
                orig_lines, comp_lines, fromfile="original", tofile="compressed", lineterm=""
            )
        )
        if diff:
            for line in diff[:60]:
                print(line)
            if len(diff) > 60:
                print(f"... ({len(diff) - 60} more diff lines)")
        else:
            print("(no textual diff — content identical)")


def cmd_replay_clear(args: CommandArgs) -> None:
    """Clear all entries from the replay store."""
    store = _get_replay_store()
    n = store.clear()
    print(f"Cleared {n} replay entr{'y' if n == 1 else 'ies'} from store.")


def _build_replay_parser(sub: Subparsers) -> None:
    p_replay = sub.add_parser("replay", help="List, inspect, and re-run captured sessions")
    rsub = p_replay.add_subparsers(dest="replay_cmd")

    # list
    p_list = rsub.add_parser("list", help="List recent captured sessions")
    p_list.add_argument("--limit", type=int, default=20, help="Max entries to show (default 20)")
    p_list.add_argument("--provider", default=None, help="Filter by provider")
    p_list.set_defaults(func=cmd_replay_list)

    # show
    p_show = rsub.add_parser("show", help="Show full details of a captured session")
    p_show.add_argument("id", help="Replay entry ID")
    p_show.add_argument(
        "--messages",
        dest="show_messages",
        action="store_true",
        help="Print captured message content",
    )
    p_show.set_defaults(func=cmd_replay_show)

    # run (default when an id is passed directly to 'replay')
    p_run = rsub.add_parser("run", help="Re-run a session with different settings (zero API cost)")
    p_run.add_argument("id", help="Replay entry ID")
    p_run.add_argument("--model", default=None, help="Label as a different model")
    p_run.add_argument(
        "--no-compress",
        dest="no_compress",
        action="store_true",
        help="Simulate sending uncompressed",
    )
    p_run.add_argument(
        "--aggressive", action="store_true", help="Apply aggressive compression mode"
    )
    p_run.add_argument(
        "--diff", action="store_true", help="Show unified diff of original vs compressed messages"
    )
    p_run.set_defaults(func=cmd_replay_run)

    # clear
    p_clear = rsub.add_parser("clear", help="Remove all entries from the replay store")
    p_clear.set_defaults(func=cmd_replay_clear)

    def _replay_dispatch(args: CommandArgs) -> None:
        # Default action when no subcommand given: show list
        args.limit = 20
        args.provider = None
        cmd_replay_list(args)

    p_replay.set_defaults(func=_replay_dispatch)


# ── Demo command ──────────────────────────────────────────────────────────────


def _build_demo_parser(sub: Subparsers) -> None:
    # ── Recipe SDK ─────────────────────────────────────────────────────────────
    p_recipe = sub.add_parser(
        "recipe", help="Custom recipe development tooling (create/test/validate/benchmark)"
    )
    rsub2 = p_recipe.add_subparsers(dest="recipe_cmd", required=False)

    # recipe list
    p_rlist = rsub2.add_parser("list", help="List baked-in OSS compression recipes")
    p_rlist.add_argument(
        "--category",
        default=None,
        help="Filter by category (common_patterns, config, general, python)",
    )
    p_rlist.set_defaults(func=cmd_recipe_list)

    # recipe create
    p_rcreate = rsub2.add_parser("create", help="Scaffold a new custom recipe YAML file")
    p_rcreate.add_argument("name", help="Recipe name (e.g. my-legal-cleanup)")
    p_rcreate.add_argument(
        "--output-dir",
        default=".",
        metavar="DIR",
        help="Directory to write the recipe file (default: current dir)",
    )
    p_rcreate.add_argument(
        "--category",
        default="general",
        help="Recipe category: python, markdown, legal, medical, etc.",
    )
    p_rcreate.add_argument("--description", default="", help="Short description")
    p_rcreate.add_argument(
        "--match-mode",
        default="extension",
        help="Pattern match mode: any|extension|filename|content|path_pattern",
    )
    p_rcreate.add_argument(
        "--ext", default="txt", help="File extension hint (for extension match mode)"
    )
    p_rcreate.add_argument(
        "--domain-example",
        default=None,
        metavar="DOMAIN",
        help="Use a domain-specific template: legal | medical",
    )
    p_rcreate.set_defaults(func=cmd_recipe_create)

    # recipe validate
    p_rvalidate = rsub2.add_parser("validate", help="Validate a recipe YAML against the schema")
    p_rvalidate.add_argument("file", help="Path to recipe YAML file")
    p_rvalidate.set_defaults(func=cmd_recipe_validate)

    # recipe test
    p_rtest = rsub2.add_parser("test", help="Test a recipe against sample input")
    p_rtest.add_argument("file", help="Path to recipe YAML file")
    p_rtest.add_argument("--input-text", default=None, help="Raw text to test against")
    p_rtest.add_argument(
        "--input-file", default=None, metavar="FILE", help="Path to a file to use as test input"
    )
    p_rtest.add_argument(
        "--filename-hint",
        default="",
        metavar="FILENAME",
        help="Filename to check pattern matching against (e.g. script.py)",
    )
    p_rtest.set_defaults(func=cmd_recipe_test)

    # recipe benchmark
    p_rbench = rsub2.add_parser(
        "benchmark", help="Benchmark compression ratio and speed for a recipe"
    )
    p_rbench.add_argument("file", help="Path to recipe YAML file")
    p_rbench.add_argument(
        "--samples-file",
        default=None,
        metavar="FILE",
        help="JSON file with list of sample strings (default: auto-generated)",
    )
    p_rbench.add_argument(
        "--runs", type=int, default=5, help="Repetitions per sample for timing (default: 5)"
    )
    p_rbench.set_defaults(func=cmd_recipe_benchmark)
    p_recipe.set_defaults(
        func=_bare_help(
            "recipe",
            "Custom recipe development tooling",
            ["list", "create", "validate", "test", "benchmark"],
        )
    )

    # ── Demo ───────────────────────────────────────────────────────────────────
    p_demo = sub.add_parser("demo", help="Show OSS compression recipes and apply to sample input")
    p_demo.add_argument(
        "--list",
        action="store_true",
        help="List the 10 baked-in recipes, plus any custom recipes you have added",
    )
    p_demo.add_argument(
        "--category",
        default=None,
        help="Filter by category (common_patterns, config, general, python)",
    )
    p_demo.add_argument("--recipe", default=None, help="Show details for a specific recipe by name")
    p_demo.add_argument("--file", default=None, help="Show which recipes match a given file path")
    p_demo.add_argument(
        "--seed",
        action="store_true",
        help="Populate dashboard with 500 realistic demo events (24h window)",
    )
    p_demo.add_argument(
        "--seed-count",
        type=int,
        default=500,
        metavar="N",
        help="Number of demo events to generate (default: 500)",
    )
    p_demo.add_argument(
        "--seed-hours", type=int, default=24, metavar="H", help="Time window in hours (default: 24)"
    )
    p_demo.add_argument(
        "--clear", action="store_true", help="Remove all demo data from telemetry storage"
    )
    p_demo.set_defaults(func=cmd_demo)


def _run_compression_demo() -> None:
    """Show offline compression on a realistic DevOps agent conversation fixture."""
    from tokenpak.compression.pipeline import CompressionPipeline

    # Fixture: DevOps agent diagnosing a startup failure.
    # Savings drivers: dedup (config file read twice), alias (long hostnames / paths 3+ times).
    # Content is original, written for this demo — no third-party rights.
    _CONFIG_YAML = (
        "# /etc/myapp/config.yaml\n"
        "database:\n"
        "  host: postgres-primary.internal.company.com\n"
        "  port: 5432\n"
        "  name: myapp_production\n"
        "  pool_size: 20\n"
        "  connection_timeout: 30\n"
        "cache:\n"
        "  host: redis-cluster.internal.company.com\n"
        "  port: 6379\n"
        "  ttl: 3600\n"
        "  max_connections: 50\n"
        "logging:\n"
        "  level: INFO\n"
        "  file: /var/log/myapp/application.log\n"
        "  max_size: 100MB\n"
        "  rotate: daily\n"
        "app:\n"
        "  port: 8080\n"
        "  workers: 4\n"
        "  timeout: 60\n"
        "  environment: production"
    )

    _LOG_LINES = (
        "2026-04-17 06:01:02 INFO  myapp v2.4.1 starting up\n"
        "2026-04-17 06:01:02 INFO  Loading /etc/myapp/config.yaml\n"
        "2026-04-17 06:01:02 INFO  Config loaded: database.host=postgres-primary.internal.company.com\n"
        "2026-04-17 06:01:02 INFO  Config loaded: cache.host=redis-cluster.internal.company.com\n"
        "2026-04-17 06:01:03 INFO  Connecting to postgres-primary.internal.company.com:5432\n"
        "2026-04-17 06:01:03 ERROR Connection refused: postgres-primary.internal.company.com:5432\n"
        "2026-04-17 06:01:03 ERROR DB init failed — pool_size=20 pool could not be established\n"
        "2026-04-17 06:01:03 FATAL Startup aborted: see /var/log/myapp/application.log for details"
    )

    MESSAGES = [
        {
            "role": "system",
            "content": (
                "You are a DevOps support agent for myapp. Diagnose and resolve startup failures.\n"
                "When a service fails, always:\n"
                "1. Read /etc/myapp/config.yaml for configuration\n"
                "2. Check /var/log/myapp/application.log for errors\n"
                "3. Verify connectivity to postgres-primary.internal.company.com\n"
                "4. Verify connectivity to redis-cluster.internal.company.com\n"
                "Never restart without identifying root cause first."
            ),
        },
        {"role": "user", "content": "myapp failed to start this morning. Please diagnose."},
        {
            "role": "assistant",
            "content": (
                "I'll diagnose the startup failure. Reading /etc/myapp/config.yaml first.\n"
                '<tool_call>read_file("/etc/myapp/config.yaml")</tool_call>'
            ),
        },
        {"role": "tool", "content": _CONFIG_YAML},
        {
            "role": "assistant",
            "content": (
                "Config shows database.host=postgres-primary.internal.company.com and "
                "cache.host=redis-cluster.internal.company.com. Now checking "
                "/var/log/myapp/application.log.\n"
                '<tool_call>read_file("/var/log/myapp/application.log", tail=50)</tool_call>'
            ),
        },
        {"role": "tool", "content": _LOG_LINES},
        {
            "role": "assistant",
            "content": (
                "Root cause: /var/log/myapp/application.log shows connection refused to "
                "postgres-primary.internal.company.com:5432. The config at "
                "/etc/myapp/config.yaml looks correct. Check that the host is reachable "
                "and port 5432 is open."
            ),
        },
        {
            "role": "user",
            "content": "The host is reachable. Could the config be wrong? Please re-read /etc/myapp/config.yaml.",
        },
        {
            "role": "assistant",
            "content": (
                "Re-reading /etc/myapp/config.yaml to verify.\n"
                '<tool_call>read_file("/etc/myapp/config.yaml")</tool_call>'
            ),
        },
        {"role": "tool", "content": _CONFIG_YAML},  # second read → dedup
        {
            "role": "assistant",
            "content": (
                "/etc/myapp/config.yaml is unchanged. The connection_timeout is 30s and pool_size "
                "is 20. If postgres-primary.internal.company.com is reachable, verify that port "
                "5432 is not blocked and the myapp_production database exists. Also confirm "
                "redis-cluster.internal.company.com is accessible — startup requires both."
            ),
        },
    ]

    pipeline = CompressionPipeline(enable_instruction_table=False)
    result = pipeline.run(MESSAGES)

    saved = result.tokens_saved
    raw = result.tokens_raw
    after = result.tokens_after
    pct = result.savings_pct

    # Cost at Claude claude-sonnet-4-6 input list price ($3.00 / 1M tokens)
    cost_per_token = 3.00 / 1_000_000
    cost_saved = saved * cost_per_token

    # Deterministic Session Reroute fixture (80k stale history after 5m TTL expiry)
    from tokenpak.proxy.reroute import evaluate_reroute, load_reroute_config

    rr_cfg = load_reroute_config()
    rr_dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        db_path=None,
        session_id="demo-fixture",
        config=rr_cfg,
        cache_state_override="expired",
        history_tokens_override=80_000,
        system_tokens_override=4_000,
        current_turn_tokens_override=600,
        drift_override=0.82,
        horizon_turns_override=6,
        include_handoff=False,
    )
    rr_be = f"turn {rr_dec.break_even_turns}" if rr_dec.break_even_turns else "horizon"
    rr_verdict = f"{rr_dec.action.upper()} (break-even: {rr_be})"
    rr_costs = (
        f"${rr_dec.continue_cost_usd:.2f} vs ${rr_dec.cold_start_cost_usd:.2f} "
        f"(save ${rr_dec.savings_usd:.2f} / {rr_dec.savings_pct:.0f}%)"
    )

    W = 64

    def emit(line: str = "") -> None:
        print(_display_text(line))

    def _row(label: str, value: str) -> None:
        # W chars total: │(1) + 2 spaces + label + pad + value + 2 spaces + │(1) = W
        pad = W - 6 - len(label) - len(value)
        pad = max(pad, 1)
        emit(f"│  {label}{' ' * pad}{value}  │")

    emit()
    emit("┌" + "─" * (W - 2) + "┐")
    _row("TokenPak — TPK Control Plane (Offline Fixture Demo)", "")
    emit("├" + "─" * (W - 2) + "┤")
    _row("Data source", "built-in sample fixture")
    _row("Receipt status", "not a savings receipt")
    emit("├" + "─" * (W - 2) + "┤")
    _row("Session Reroute", "80k stale history, 5m cache expired")
    _row("  Verdict", rr_verdict)
    _row("  6-turn cost", rr_costs)
    _row(
        "  Handoff Pak", f"~{rr_dec.effective_handoff_tokens:,} tok (sheds {rr_dec.tokens_shed:,})"
    )
    emit("├" + "─" * (W - 2) + "┤")
    _row("TokenPakGuard", "HTTP 402 pre-send pause + [TPK: allow=once]")
    _row("Cache Audit", "tracks hit rate & tools/system busts")
    emit("├" + "─" * (W - 2) + "┤")
    _row("Optional compaction", f"{raw:,} -> {after:,} tokens")
    _row("Fixture delta", f"{saved:,} tokens  ({pct:.1f}%)")
    _row("Fixture cost delta", f"${cost_saved:.5f} per fixture")
    emit("└" + "─" * (W - 2) + "┘")
    emit()
    # These used to open with `tokenpak serve` described as "zero-config",
    # which contradicted both setup's own instructions and doctor's
    # "no config → Run: tokenpak setup". The real first step is setup.
    emit("  Measure this on your own traffic:")
    emit("    tokenpak setup          → configure proxy, Spend Guard & Reroute")
    emit("    tokenpak start          → start the local proxy (localhost:8766)")
    emit("    tokenpak integrate      → connect Claude Code, Codex, or SDK")
    emit("    tokenpak last           → inspect your first request receipt")
    emit("    tokenpak cache-audit    → audit prompt-cache hit rate & busts")
    emit("    tokenpak reroute status → scan sessions for cold-start savings")
    emit("    tokenpak savings        → your measured numbers, once traffic flows")
    emit("    tokenpak status --watch → live split-pane Spend Guard & cache HUD")
    emit()


def _print_oss_recipe_catalog(
    engine: "CompressionRecipeEngine", category: str | None = None
) -> None:
    """Print the baked-in OSS recipe catalog, optionally filtered by category."""
    summary = engine.summary()
    print("TokenPak — Baked-in Compression Recipes")
    print("=" * 50)
    print(f"Total recipes: {summary['total']}")
    print()

    categories = [category] if category else engine.categories()

    for cat in categories:
        recipes = engine.by_category(cat)
        if not recipes:
            print(f"  [no recipes in category '{cat}']")
            continue
        print(f"  ── {cat} ({len(recipes)}) ──")
        for r in recipes:
            hint = f"~{int(r.compression_hint * 100)}%" if r.compression_hint > 0 else "   "
            print(f"    {r.name:<45}  {hint}  {r.description[:60]}")
        print()

    print(
        "Use `tokenpak demo --recipe <name>` for details, "
        "or `tokenpak demo --file <path>` to see applicable recipes."
    )


def cmd_demo(args: CommandArgs) -> None:
    """Show OSS compression recipes and demonstrate recipe selection."""
    from tokenpak.compression.recipes import _removed_recipe_message, get_oss_engine

    engine = get_oss_engine()

    # ── Demo data seeding
    if args.seed:
        from tokenpak.telemetry.demo import seed_demo_data

        result = seed_demo_data(count=args.seed_count, hours=args.seed_hours)
        print(f"✅ Seeded {result['events']} demo events")
        if result["events"] < args.seed_count:
            print("   Stopped at the size limit. Run `tokenpak demo --clear` to start again.")
        print(f"   Cache hit rate: {result['cache_hit_rate'] * 100:.1f}%")
        if result["total_events"] is not None:
            print(f"   Total events now: {result['total_events']}")
        print(f"   Total cache-read: {result['cache_read_total']:,}")
        print()
        print("Dashboard should now show demo data with realistic patterns.")
        return

    if args.clear:
        """Clear all demo data from telemetry storage."""
        from tokenpak.telemetry.demo import clear_demo_data

        result = clear_demo_data()
        print(f"✅ Cleared {result['deleted_events']} demo events")
        if result["remaining_events"] is None:
            print("   The compression log is at its size limit and was not counted")
        else:
            print(f"   Remaining events: {result['remaining_events']}")
        if result["old_demo_events"]:
            print(
                f"   {result['old_demo_events']} demo events of an older version stay in the "
                "compression log and are left out"
            )
        if result["remaining_events"] == 0:
            print("   Dashboard is now empty (ready for real traffic)")
        return

    # ── Default: offline compression demo on sample prompt
    if (
        not getattr(args, "list", False)
        and not getattr(args, "category", None)
        and not getattr(args, "recipe", None)
        and not getattr(args, "file", None)
    ):
        _run_compression_demo()
        return

    # ── Single recipe detail
    if args.recipe:
        recipe = engine.get_recipe(args.recipe)
        if recipe is None:
            print(_removed_recipe_message(args.recipe) or f"Recipe '{args.recipe}' not found.")
            print(f"Available: {', '.join(engine.list_recipes()[:5])} ...")
            return
        print(f"┌─ Recipe: {recipe.name}")
        print(f"│  Category   : {recipe.category}")
        print(f"│  Description: {recipe.description}")
        print(f"│  Match mode : {recipe.match_mode}")
        print(f"│  Compression: ~{int(recipe.compression_hint * 100)}% reduction expected")
        print("│  Operations :")
        for op in recipe.operations:
            op_type = op.get("type", "?")
            params = {k: v for k, v in op.items() if k != "type"}
            param_str = ", ".join(f"{k}={v!r}" for k, v in list(params.items())[:3])
            print(f"│    [{op_type}]  {param_str}")
        print("└──")
        return

    # ── File matching
    if args.file:
        print(f"Recipes applicable to: {args.file}")
        matches = engine.recipes_for_file(args.file)
        if not matches:
            print("  (none)")
        for r in matches:
            print(f"  {r.name:<45} [{r.category}]  ~{int(r.compression_hint * 100)}% savings")
        return

    # ── List all (optionally filtered by category)
    _print_oss_recipe_catalog(engine, category=args.category)


# ── Recipe SDK CLI commands ────────────────────────────────────────────────────


def cmd_recipe_list(args: CommandArgs) -> None:
    """List baked-in OSS compression recipes."""
    from tokenpak.compression.recipes import get_oss_engine

    engine = get_oss_engine()
    _print_oss_recipe_catalog(engine, category=args.category)


def cmd_recipe_create(args: CommandArgs) -> None:
    """Scaffold a new custom recipe file."""
    from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError

    sdk = RecipeSDK()
    try:
        out = sdk.create(
            args.name,
            output_dir=args.output_dir,
            category=args.category or "general",
            description=args.description or "",
            match_mode=args.match_mode or "extension",
            ext="txt" if args.ext is None else args.ext,
            domain_example=args.domain_example,
        )
    except RecipeValidationError as exc:
        print(f"❌ Recipe not created: {exc}")
        raise SystemExit(1)
    print(f"✅ Recipe scaffolded: {out}")
    print(f"   Next: tokenpak recipe validate {out}")
    print(f"         tokenpak recipe test {out}")


def cmd_recipe_validate(args: CommandArgs) -> None:
    """Validate a recipe YAML file against the schema."""
    from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError

    sdk = RecipeSDK()
    try:
        warnings = sdk.validate(args.file)
    except RecipeValidationError as exc:
        print(f"❌ Validation FAILED: {exc}")
        raise SystemExit(1)
    if warnings:
        print(f"⚠️  Validation passed with {len(warnings)} warning(s):")
        for w in warnings:
            print(f"   • {w}")
    else:
        print(f"✅ Recipe '{args.file}' is valid — no issues found.")


def cmd_recipe_test(args: CommandArgs) -> None:
    """Test a recipe against sample input and show compression result."""
    from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError

    sdk = RecipeSDK()
    try:
        result = sdk.test(
            args.file,
            input_text=args.input_text,
            input_file=args.input_file,
            filename_hint=args.filename_hint or "",
        )
    except RecipeValidationError as exc:
        print(f"❌ Recipe validation error: {exc}")
        raise SystemExit(1)

    print(f"Recipe test: {args.file}")
    print("─" * 50)
    if result["warnings"]:
        for w in result["warnings"]:
            print(f"  ⚠️  {w}")
    print(
        f"  Pattern match  : {'✅ yes' if result['pattern_match'] else '❌ no (check pattern settings)'}"
    )
    print(f"  Filename hint  : {result['filename_hint']}")
    print(f"  Ops applied    : {', '.join(result['ops_applied']) or '(none)'}")
    print(f"  Input chars    : {result['input_chars']}")
    print(f"  Output chars   : {result['output_chars']}")
    ratio_pct = round(result["compression_ratio"] * 100, 1)
    print(f"  Compression    : {ratio_pct}% removed")
    if result.get("compression_hint") is not None:
        hint_pct = round(result["compression_hint"] * 100, 1)
        print(f"  Hint vs actual : {hint_pct}% expected → {ratio_pct}% actual")
    print()
    print("Output preview:")
    print("─" * 50)
    print(result["output_preview"])


def cmd_recipe_benchmark(args: CommandArgs) -> None:
    """Benchmark a recipe's compression ratio and throughput."""
    from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError

    sdk = RecipeSDK()

    samples = None
    if args.samples_file:
        import json as _json

        try:
            raw = Path(args.samples_file).read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            print(f"❌ Cannot read samples file: {exc}")
            raise SystemExit(1)
        try:
            loaded = _json.loads(raw)
            # The SDK refuses an empty list and entries that are not strings.
            samples = loaded if isinstance(loaded, list) else [raw]
        except (ValueError, RecursionError) as exc:
            if args.samples_file.lower().endswith(".json"):
                print(f"❌ Invalid JSON in samples file: {exc}")
                raise SystemExit(1)
            samples = [raw]

    try:
        result = sdk.benchmark(args.file, samples=samples, runs=args.runs)
    except RecipeValidationError as exc:
        print(f"❌ Recipe validation error: {exc}")
        raise SystemExit(1)

    print(f"Benchmark: {result['recipe']}  [{result['category']}]")
    print("─" * 50)
    print(f"  Samples tested        : {result['samples_tested']}")
    print(f"  Runs per sample       : {result['runs_per_sample']}")
    print(f"  Total chars processed : {result['total_chars_processed']:,}")
    print()
    c = result["compression"]
    print(
        f"  Compression (mean)    : {round(c['mean'] * 100, 1)}%  "
        f"[min {round(c['min'] * 100, 1)}% – max {round(c['max'] * 100, 1)}%]"
    )
    if result["hint_vs_actual"]["hint"] is not None:
        hint_pct = round(result["hint_vs_actual"]["hint"] * 100, 1)
        actual_pct = round(result["hint_vs_actual"]["actual_mean"] * 100, 1)
        delta = actual_pct - hint_pct
        sign = "+" if delta >= 0 else ""
        print(f"  Hint vs actual        : {hint_pct}% → {actual_pct}%  ({sign}{delta:.1f}% delta)")
    t = result["timing_ms"]
    print(
        f"  Timing ms (mean)      : {t['mean']:.3f} ms  [min {t['min']:.3f} – max {t['max']:.3f}]"
    )


# ── run: Macro scheduler CLI ──────────────────────────────────────────────────


def cmd_run_cron(args: CommandArgs) -> None:
    """Schedule a macro to run on a cron expression."""
    from tokenpak.orchestration.macros.scheduler import schedule_cron

    scheduled = schedule_cron(
        name=args.name,
        cron_expr=args.cron,
        description=getattr(args, "description", ""),
    )
    print(f"✅ Scheduled '{args.name}' [id: {scheduled.id}]")
    print(f"   Cron:    {scheduled.schedule}")
    print(f"   Command: {scheduled.command}")


def cmd_run_at(args: CommandArgs) -> None:
    """Schedule a macro to run once at a given time."""
    from tokenpak.orchestration.macros.scheduler import schedule_at

    scheduled = schedule_at(
        name=args.name,
        run_at=args.at,
        description=getattr(args, "description", ""),
    )
    print(f"✅ Scheduled '{args.name}' [id: {scheduled.id}]")
    print(f"   At:      {scheduled.schedule}")
    print(f"   Command: {scheduled.command}")


def cmd_run_list_scheduled(args: CommandArgs) -> None:
    """List all scheduled macro runs."""
    from tokenpak.orchestration.macros.scheduler import list_scheduled

    schedules = list_scheduled()
    if not schedules:
        print("No scheduled macros.")
        return
    print(f"{'ID':<10} {'NAME':<25} {'TYPE':<6} {'SCHEDULE':<25} {'COMMAND'}")
    print("-" * 90)
    for s in schedules:
        print(f"{s.id:<10} {s.name:<25} {s.schedule_type:<6} {s.schedule:<25} {s.command}")


def cmd_run_cancel(args: CommandArgs) -> None:
    """Cancel a scheduled macro run."""
    from tokenpak.orchestration.macros.scheduler import cancel_schedule

    ok = cancel_schedule(args.id)
    if ok:
        print(f"✅ Cancelled scheduled run: {args.id}")
    else:
        print(f"❌ No scheduled run found with id: {args.id}")


# ── diff: Context diff visualization ─────────────────────────────────────────


def cmd_diff(args: CommandArgs) -> int:
    """Show context diff: removed, compressed, retained blocks."""
    from tokenpak.cli.commands.diff import run_diff_cmd

    # Propagate the exit code: "unavailable" must not exit 0, or scripts read
    # the absence of a diff as a successful empty diff.
    return run_diff_cmd(args)


def _build_diff_parser(sub: Subparsers) -> None:
    p_diff = sub.add_parser(
        "diff", help="Show context changes (removed/compressed/retained blocks)"
    )
    p_diff.add_argument("--verbose", "-v", action="store_true", help="Show token counts per block")
    p_diff.add_argument("--json", action="store_true", help="Output as JSON")
    p_diff.add_argument(
        "--since", default=None, metavar="TIMESTAMP", help="Diff from specific time"
    )
    p_diff.set_defaults(func=cmd_diff)


# ── run: Macro scheduler CLI ──────────────────────────────────────────────────


def _build_run_parser(sub: Subparsers) -> None:
    p_run = sub.add_parser("run", help="Schedule and manage macro runs")
    rsub = p_run.add_subparsers(dest="run_cmd", required=False)

    # run <name> --cron "<expr>"
    p_cron = rsub.add_parser("cron", help="Schedule a macro on a cron expression")
    p_cron.add_argument("name", help="Macro name")
    p_cron.add_argument(
        "--cron", required=True, metavar="EXPR", help='Cron expression e.g. "0 9 * * 1-5"'
    )
    p_cron.add_argument("--description", default="", help="Optional description")
    p_cron.set_defaults(func=cmd_run_cron)

    # run <name> --at "<time>"
    p_at = rsub.add_parser("at", help="Schedule a one-shot macro run at a specific time")
    p_at.add_argument("name", help="Macro name")
    p_at.add_argument(
        "--at",
        required=True,
        metavar="TIME",
        help='Time string e.g. "2026-03-06 09:00" or "now + 1 hour"',
    )
    p_at.add_argument("--description", default="", help="Optional description")
    p_at.set_defaults(func=cmd_run_at)

    # run list --scheduled
    p_list = rsub.add_parser("list", help="List all scheduled macro runs")
    p_list.set_defaults(func=cmd_run_list_scheduled)

    # run cancel <id>
    p_cancel = rsub.add_parser("cancel", help="Cancel a scheduled macro run")
    p_cancel.add_argument("id", help="Schedule ID to cancel")
    p_cancel.set_defaults(func=cmd_run_cancel)
    p_run.set_defaults(func=lambda a: p_run.print_help())


# ── macro: Premade macro CLI ──────────────────────────────────────────────────


def cmd_macro_install(args: CommandArgs) -> None:
    """Install a premade macro."""
    from tokenpak.orchestration.macros.premade_macros import install_macro

    try:
        path = install_macro(args.name)
        print(f"✅ Installed macro '{args.name}' → {path}")
    except ValueError as e:
        print(f"❌ {e}")


def cmd_macro_run(args: CommandArgs) -> None:
    """Run a user-defined YAML macro or a premade macro."""
    import json as _json

    from tokenpak.orchestration.macros.engine import MacroEngine
    from tokenpak.orchestration.macros.premade_macros import (
        PREMADE_MACROS,
        format_macro_output,
        run_macro,
    )

    name = args.name
    dry_run = getattr(args, "dry_run", False)
    continue_on_error = getattr(args, "continue_on_error", False)
    raw_vars = getattr(args, "var", []) or []

    # Parse --var KEY=VALUE overrides
    runtime_vars: dict[str, str] = {}
    for kv in raw_vars:
        if "=" in kv:
            k, v = kv.split("=", 1)
            runtime_vars[k.strip()] = v.strip()
        else:
            print(f"⚠️  Ignoring malformed --var (expected KEY=VALUE): {kv}")

    # Try user-defined YAML macro first
    engine = MacroEngine()
    if engine.exists(name):
        result = engine.run(
            name,
            variables=runtime_vars or None,
            dry_run=dry_run,
            continue_on_error=continue_on_error,
        )
        if getattr(args, "json", False):
            print(_json.dumps(result.to_dict(), indent=2))
        else:
            print(result.format())
        return

    # Fall back to premade macros
    if name in PREMADE_MACROS:
        if dry_run:
            print(
                f"[DRY RUN] Would run premade macro '{name}' ({len(PREMADE_MACROS[name]['steps'])} steps)"
            )
            for step in PREMADE_MACROS[name]["steps"]:
                print(f"  🔍 {step['label']}: {step['cmd']}")
            return
        result_dict = run_macro(name)
        if getattr(args, "json", False):
            print(_json.dumps(result_dict, indent=2))
        else:
            print(format_macro_output(result_dict))
        return

    # Nothing found
    engine_macros = [m.name for m in engine.list()]
    premade = list(PREMADE_MACROS.keys())
    all_names = sorted(set(engine_macros + premade))
    print(f"❌ Unknown macro: '{name}'.")
    if all_names:
        print(f"   Available: {', '.join(all_names)}")


def cmd_macro_list(args: CommandArgs) -> None:
    """List all available macros (premade + user-defined YAML)."""
    from tokenpak.orchestration.macros.engine import MacroEngine
    from tokenpak.orchestration.macros.premade_macros import list_macros

    print(f"{'NAME':<25} {'TYPE':<10} DESCRIPTION")
    print("-" * 75)

    # Premade macros
    for premade_macro in list_macros():
        print(f"{premade_macro['name']:<25} {'premade':<10} {premade_macro['description']}")

    # User-defined YAML macros
    engine = MacroEngine()
    user_macros = engine.list()
    for user_macro in user_macros:
        print(f"{user_macro.name:<25} {'yaml':<10} {user_macro.description}")

    if not user_macros:
        print("  (no user macros — use `tokenpak macro create` to add one)")


def cmd_macro_create(args: CommandArgs) -> None:
    """Create a user-defined YAML macro."""
    from pathlib import Path as _Path

    from tokenpak.orchestration.macros.engine import MacroEngine

    engine = MacroEngine()

    # If --file provided, load YAML from file
    if getattr(args, "file", None):
        yaml_text = _Path(args.file).read_text()
        try:
            path = engine.create_from_yaml(yaml_text, overwrite=getattr(args, "overwrite", False))
            print(f"✅ Created macro from file → {path}")
        except Exception as e:
            print(f"❌ {e}")
        return

    # Build from CLI args
    name = getattr(args, "name", None)
    if not name:
        print("❌ --name is required (or use --file to load from YAML)")
        return

    # Parse --step "label:cmd" pairs
    raw_steps = getattr(args, "step", []) or []
    steps = []
    for i, s in enumerate(raw_steps, 1):
        if ":" in s:
            label, cmd = s.split(":", 1)
            steps.append({"name": f"step{i}", "label": label.strip(), "cmd": cmd.strip()})
        else:
            steps.append({"name": f"step{i}", "label": f"Step {i}", "cmd": s.strip()})

    if not steps:
        print("❌ At least one --step is required (e.g., --step 'Check status:tokenpak status')")
        return

    # Parse --var KEY=VALUE defaults
    raw_vars = getattr(args, "var", []) or []
    variables: dict[str, str] = {}
    for kv in raw_vars:
        if "=" in kv:
            k, v = kv.split("=", 1)
            variables[k.strip()] = v.strip()

    try:
        path = engine.create(
            name=name,
            steps=steps,
            description=getattr(args, "description", "") or "",
            variables=variables or None,
            continue_on_error=getattr(args, "continue_on_error", False),
            overwrite=getattr(args, "overwrite", False),
        )
        print(f"✅ Created macro '{name}' → {path}")
        print(f"   Run it with: tokenpak macro run {name}")
    except Exception as e:
        print(f"❌ {e}")


def cmd_macro_show(args: CommandArgs) -> None:
    """Show a macro definition."""
    import json as _json

    from tokenpak.orchestration.macros.engine import MacroEngine
    from tokenpak.orchestration.macros.premade_macros import PREMADE_MACROS

    name = args.name
    engine = MacroEngine()

    if engine.exists(name):
        macro = engine.show(name)
        if getattr(args, "json", False):
            print(_json.dumps(macro.to_dict(), indent=2))
        else:
            print(f"Name:         {macro.name}")
            print(f"Description:  {macro.description or '(none)'}")
            print(
                f"Fail mode:    {'continue-on-error' if macro.continue_on_error else 'fail-fast'}"
            )
            if macro.variables:
                print("Variables:")
                for k, v in macro.variables.items():
                    print(f"  {k} = {v}")
            print(f"Steps ({len(macro.steps)}):")
            for i, step in enumerate(macro.steps, 1):
                print(f"  {i}. [{step.name}] {step.label}")
                print(f"       $ {step.cmd}")
        return

    if name in PREMADE_MACROS:
        macro_data = PREMADE_MACROS[name]
        if getattr(args, "json", False):
            print(_json.dumps({"name": name, **macro_data}, indent=2))
        else:
            print(f"Name:        {name}  (premade)")
            print(f"Description: {macro_data['description']}")
            print(f"Steps ({len(macro_data['steps'])}):")
            for i, step in enumerate(macro_data["steps"], 1):
                print(f"  {i}. [{step['name']}] {step['label']}")
                print(f"       $ {step['cmd']}")
        return

    print(f"❌ Macro '{name}' not found.")


def cmd_macro_delete(args: CommandArgs) -> None:
    """Delete a user-defined YAML macro."""
    from tokenpak.orchestration.macros.engine import MacroEngine

    name = args.name
    engine = MacroEngine()

    if not engine.exists(name):
        print(f"❌ Macro '{name}' not found.")
        return

    if not getattr(args, "yes", False):
        confirm = input(f"Delete macro '{name}'? [y/N] ").strip().lower()
        if confirm != "y":
            print("Aborted.")
            return

    if engine.delete(name):
        print(f"✅ Deleted macro '{name}'.")
    else:
        print(f"❌ Failed to delete macro '{name}'.")


def cmd_macro_hooks(args: CommandArgs) -> None:
    """List, install, or check hook scripts."""
    from tokenpak.orchestration.macros.script_hooks import install_hook, list_hooks

    if args.hook_action == "list":
        hooks = list_hooks()
        print(f"{'HOOK':<20} {'EXISTS':<8} {'EXEC':<8} PATH")
        print("-" * 80)
        for name, info in hooks.items():
            exists = "✅" if info["exists"] else "—"
            executable = "✅" if info["executable"] else "—"
            print(f"{name:<20} {exists:<8} {executable:<8} {info['path']}")
    elif args.hook_action == "install":
        try:
            path = install_hook(args.hook_name)
            print(f"✅ Installed hook stub: {path}")
            print("   Edit this file to customize the hook behavior.")
        except ValueError as e:
            print(f"❌ {e}")


def _build_macro_parser(sub: Subparsers) -> None:
    p_macro = sub.add_parser(
        "macro", help="Premade macros, user-defined YAML macros, and script hooks"
    )
    msub = p_macro.add_subparsers(dest="macro_cmd", required=False)

    # macro list
    msub.add_parser("list", help="List all macros (premade + user-defined)").set_defaults(
        func=cmd_macro_list
    )

    # macro create
    p_create = msub.add_parser("create", help="Create a user-defined YAML macro")
    p_create.add_argument("--name", help="Macro name (e.g., my-deploy)")
    p_create.add_argument("--description", default="", help="Short description")
    p_create.add_argument(
        "--step",
        action="append",
        metavar="LABEL:CMD",
        help="Add a step (repeatable). Format: 'Label:command'",
    )
    p_create.add_argument(
        "--var",
        action="append",
        metavar="KEY=VALUE",
        help="Default variable (repeatable). Format: KEY=VALUE",
    )
    p_create.add_argument(
        "--continue-on-error",
        action="store_true",
        default=False,
        help="Keep running if a step fails (default: fail-fast)",
    )
    p_create.add_argument("--file", help="Load macro definition from a YAML file")
    p_create.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Overwrite an existing macro with the same name",
    )
    p_create.set_defaults(func=cmd_macro_create)

    # macro run <name>
    p_run = msub.add_parser("run", help="Run a macro (YAML or premade)")
    p_run.add_argument("name", help="Macro name")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print commands without executing them",
    )
    p_run.add_argument(
        "--continue-on-error",
        action="store_true",
        default=False,
        help="Keep running if a step fails",
    )
    p_run.add_argument(
        "--var", action="append", metavar="KEY=VALUE", help="Runtime variable override (repeatable)"
    )
    p_run.add_argument("--json", action="store_true", help="Output raw JSON")
    p_run.set_defaults(func=cmd_macro_run)

    # macro show <name>
    p_show = msub.add_parser("show", help="Show a macro definition")
    p_show.add_argument("name", help="Macro name")
    p_show.add_argument("--json", action="store_true", help="Output raw JSON")
    p_show.set_defaults(func=cmd_macro_show)

    # macro delete <name>
    p_delete = msub.add_parser("delete", help="Delete a user-defined YAML macro")
    p_delete.add_argument("name", help="Macro name")
    p_delete.add_argument(
        "--yes", "-y", action="store_true", default=False, help="Skip confirmation prompt"
    )
    p_delete.set_defaults(func=cmd_macro_delete)

    # macro install <name>  (premade shortcut)
    p_install = msub.add_parser("install", help="Install a premade macro as a local file")
    p_install.add_argument("name", help="Macro name (morning-standup, pre-deploy, weekly-report)")
    p_install.set_defaults(func=cmd_macro_install)

    # macro hooks list / install <name>
    p_hooks = msub.add_parser("hooks", help="Manage proxy lifecycle script hooks")
    hsub = p_hooks.add_subparsers(dest="hook_action", required=True)
    hsub.add_parser("list", help="List all hook scripts and their status").set_defaults(
        func=cmd_macro_hooks
    )
    p_hook_install = hsub.add_parser("install", help="Install a hook stub script")
    p_hook_install.add_argument(
        "hook_name", help="Hook name (on_request, on_response, on_error, on_budget_alert)"
    )
    p_hook_install.set_defaults(func=cmd_macro_hooks)
    p_macro.set_defaults(
        func=_bare_help(
            "macro",
            "Premade macros, user-defined YAML macros, and script hooks",
            ["list", "create", "run", "show", "delete", "install", "hooks"],
        )
    )


# ── Fingerprint commands ──────────────────────────────────────────────────────


def _build_fingerprint_parser(sub: Subparsers) -> None:
    p_fp = sub.add_parser("fingerprint", help="Fingerprint sync and cache management")
    fpsub = p_fp.add_subparsers(dest="fingerprint_cmd", required=False)

    # fingerprint sync
    p_sync = fpsub.add_parser("sync", help="Generate and sync a fingerprint, receive directives")
    p_sync.add_argument("text", nargs="?", help="Prompt text (or omit to read from stdin)")
    p_sync.add_argument("--file", "-f", dest="input_file", help="Read prompt from file")
    p_sync.add_argument("--messages", dest="messages_file", help="OpenAI messages JSON file")
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Show what would be sent without transmitting",
    )
    p_sync.add_argument("--privacy", choices=["minimal", "standard", "full"], default="standard")
    p_sync.add_argument("--ttl", type=int, default=3600, help="Cache TTL in seconds (default 3600)")
    p_sync.add_argument("--skip-cache", action="store_true", default=False)
    p_sync.add_argument("--json", dest="output_json", action="store_true", default=False)
    p_sync.set_defaults(func=cmd_fingerprint_sync)

    # fingerprint cache
    p_cache = fpsub.add_parser("cache", help="Show local directive cache status")
    p_cache.add_argument("--json", dest="output_json", action="store_true", default=False)
    p_cache.set_defaults(func=cmd_fingerprint_cache)

    # fingerprint clear-cache
    p_clear = fpsub.add_parser("clear-cache", help="Clear cached directives")
    p_clear.add_argument(
        "--id", dest="fp_id", default=None, help="Clear only this fingerprint ID (default: all)"
    )
    p_clear.add_argument(
        "--yes", "-y", action="store_true", default=False, help="Skip confirmation prompt"
    )
    p_clear.set_defaults(func=cmd_fingerprint_clear_cache)
    p_fp.set_defaults(func=lambda a: p_fp.print_help())


def cmd_fingerprint_sync(args: CommandArgs) -> None:
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from tokenpak.compression.fingerprinting.generator import FingerprintGenerator
    from tokenpak.compression.fingerprinting.privacy import PrivacyLevel, apply_privacy
    from tokenpak.compression.fingerprinting.sync import FingerprintSync

    gen = FingerprintGenerator()

    if getattr(args, "messages_file", None):
        with open(args.messages_file) as f:
            messages = _json.load(f)
        fingerprint = gen.generate_from_messages(messages)
    elif getattr(args, "input_file", None):
        content = _Path(args.input_file).read_text()
        fingerprint = gen.generate(content)
    elif getattr(args, "text", None):
        fingerprint = gen.generate(args.text)
    elif not _sys.stdin.isatty():
        content = _sys.stdin.read()
        fingerprint = gen.generate(content)
    else:
        print("Error: provide TEXT, --file, --messages, or pipe stdin.", file=_sys.stderr)
        _sys.exit(1)

    privacy_level = PrivacyLevel(args.privacy)
    client = FingerprintSync(ttl=args.ttl, privacy_level=privacy_level)

    if args.dry_run:
        payload = apply_privacy(fingerprint.to_dict(), privacy_level)
        if args.output_json:
            print(
                _json.dumps(
                    {
                        "dry_run": True,
                        "fingerprint_id": fingerprint.fingerprint_id,
                        "payload_preview": payload,
                    },
                    indent=2,
                )
            )
        else:
            print("── Dry Run ─────────────────────────────────")
            print(f"  Fingerprint ID : {fingerprint.fingerprint_id}")
            print(f"  Total tokens   : {fingerprint.total_tokens:,}")
            print(f"  Segments       : {fingerprint.segment_count}")
            print(f"  Privacy level  : {args.privacy}")
            print()
            print("  Payload that would be sent:")
            print(_json.dumps(payload, indent=4))
        return

    try:
        result = client.sync(fingerprint, dry_run=False, skip_cache=args.skip_cache)
    except PermissionError as e:
        print(f"✗ {e}", file=_sys.stderr)
        _sys.exit(1)

    if args.output_json:
        print(
            _json.dumps(
                {
                    "success": result.success,
                    "source": result.source,
                    "fingerprint_id": fingerprint.fingerprint_id,
                    "directives": [d.to_dict() for d in result.directives],
                    "cached_at": result.cached_at,
                    "expires_at": result.expires_at,
                    "error": result.error,
                },
                indent=2,
            )
        )
        return

    status_icon = "✓" if result.success else "⚠"
    source_label = {
        "server": "intelligence server",
        "cache": "local cache",
        "oss_fallback": "OSS fallback",
    }.get(result.source, result.source)

    print(f"{status_icon} Fingerprint synced  [{source_label}]")
    print(f"  ID         : {fingerprint.fingerprint_id}")
    print(f"  Tokens     : {fingerprint.total_tokens:,}")
    print(f"  Directives : {len(result.directives)}")

    if result.error:
        print(f"  Warning    : {result.error}", file=_sys.stderr)

    if result.directives:
        print()
        print("  Directives received:")
        for d in result.directives:
            print(f"    [{d.priority}] {d.action}  — {d.description or d.directive_id}")


def cmd_fingerprint_cache(args: CommandArgs) -> None:
    import json as _json

    from tokenpak.compression.fingerprinting.sync import FingerprintSync

    client = FingerprintSync()
    status = client.cache_status()

    if getattr(args, "output_json", False):
        print(_json.dumps(status, indent=2))
        return

    print("── Fingerprint Cache ────────────────────────")
    print(f"  Cache dir  : {status['cache_dir']}")
    print(f"  TTL        : {status['ttl_seconds']}s")
    print(f"  Entries    : {status['entries']}")
    print(f"  Valid      : {status.get('valid', 0)}")
    print(f"  Expired    : {status.get('expired', 0)}")


def cmd_fingerprint_clear_cache(args: CommandArgs) -> None:
    import sys as _sys

    from tokenpak.compression.fingerprinting.sync import FingerprintSync

    client = FingerprintSync()

    fp_id = getattr(args, "fp_id", None)
    yes = getattr(args, "yes", False)
    scope = f"fingerprint {fp_id}" if fp_id else "ALL cached directives"

    if not yes:
        confirm = input(f"Clear {scope}? [y/N] ").strip().lower()
        if confirm not in ("y", "yes"):
            print("Aborted.")
            _sys.exit(0)

    deleted = client.clear_cache(fingerprint_id=fp_id)
    print(f"✓ Cleared {deleted} cache file(s).")


# ── Validate command ──────────────────────────────────────────────────────────


def cmd_validate(args: CommandArgs) -> None:
    """Check a TokenPak block document (JSON, protocol v1.0)."""
    import json as _json
    import sys as _sys

    from tokenpak.cli.exit_codes import EXIT_FAILURE
    from tokenpak.core.validator import TokenPakValidator

    profile = getattr(args, "profile", None)
    validator = TokenPakValidator(profile=profile)
    try:
        result = validator.validate_file(args.file, verbose=getattr(args, "verbose", False))
    except RuntimeError as exc:  # the schema in the package is missing or damaged
        print(_display_text(f"{exc}. Reinstall tokenpak."), file=_sys.stderr)
        _sys.exit(EXIT_FAILURE)

    if getattr(args, "json_output", False):
        print(_json.dumps(result.to_dict(), indent=2))
        _sys.exit(0 if result.valid else 1)

    # Human-readable output
    print("\nTokenPak Validator v1.0")
    print(_display_text(f"File : {args.file}"))
    if profile:
        print(f"Profile : {profile}")
    print("─" * 50)

    if not result.issues:
        print("  ✓ No issues found.")
    else:
        for issue in result.issues:
            print(_display_text(str(issue)))

    print("─" * 50)
    print(_display_text(f"{result.summary()}\n"))

    if not result.valid:
        _sys.exit(1)


def _build_validate_parser(sub: Subparsers) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "validate",
        help="Check a TokenPak block document (JSON, protocol v1.0)",
        description=(
            "Check a TokenPak block document: a JSON file with header, metadata and blocks. "
            "The TOKENPAK/1.0 text form, Pak files, signed handoffs and configuration files "
            "are other formats, and this command does not check them. Exit codes: 0 valid "
            "(warnings are allowed), 1 not valid or not readable, 2 wrong usage."
        ),
    )
    p.add_argument("file", help="Path to the block document (.json)")
    p.add_argument(
        "--profile",
        choices=("strict", "receiver", "compat"),
        help=(
            "Check against the full v1.0 schema for one role: strict (a pack you write), "
            "receiver (a 1.x pack you read) or compat (receiver, for a pack with a root "
            "_comment). Without it, the basic checks run"
        ),
    )
    p.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show quality hints in addition to errors/warnings",
    )
    p.add_argument(
        "--json", dest="json_output", action="store_true", help="Output validation result as JSON"
    )
    p.set_defaults(func=cmd_validate)
    return p


def _build_config_check_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Register 'tokenpak config-check' command."""
    p = sub.add_parser("config-check", help="Check a configuration file")
    p.add_argument("file", help="Path to the file (YAML or JSON)")
    p.set_defaults(func=cmd_config_check)
    return p


def _build_validate_config_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Register 'tokenpak validate-config' command."""
    p = sub.add_parser(
        "validate-config",
        help="Check a configuration file: wrong values and unknown names",
    )
    p.add_argument("file", help="Path to the file (YAML or JSON)")
    p.set_defaults(func=cmd_validate_config_cli)
    return p


# ── Vault Health Management ───────────────────────────────────────────────────


def cmd_vault_health(args: CommandArgs) -> None:
    """Manage vault index health."""
    from .vault.vault_health import VaultHealth

    subcmd = getattr(args, "vault_health_cmd", None)

    if subcmd == "repair":
        try:
            health = VaultHealth()

            # Check if index exists
            if not health.index_path.exists():
                print(f"❌ Index not found: {health.index_path}")
                sys.exit(2)

            print("\nTOKENPAK  |  Vault Health")
            print("──────────────────────────────\n")

            # Get initial status
            status = health.get_status()
            print(f"Index: {health.index_path}")
            print(f"Status: {status}\n")

            is_stale = health.check_index_staleness()
            if not is_stale and not health._holds_unwanted_files():
                print("✅ Index is current (no rebuild needed)")
                print("Exit code: 0\n")
                sys.exit(0)

            # Rebuild needed
            if is_stale:
                block_count = len(list(health.blocks_dir.iterdir()))
                print(f"Index is stale: {block_count} blocks found, index mismatch detected\n")
            else:
                print("The index holds files that it may not hold, for example .env files\n")
            print("Rebuilding index from blocks...")

            metrics = health.rebuild_index()

            print(f"✅ Rebuilt in {metrics['rebuild_time_seconds']:.2f} seconds")
            print(f"Entries: {metrics['index_entries']:,}")
            print(f"  Added: {metrics['entries_added']}")
            print(f"  Removed: {metrics['entries_removed']}")
            print(f"Index size: {metrics['index_size_bytes']:,} bytes")
            print("\nExit code: 1 (rebuilt)\n")
            sys.exit(1)

        except FileNotFoundError as e:
            print(f"❌ Error: {e}")
            sys.exit(2)
        except Exception as e:
            print(f"❌ Error during rebuild: {e}")
            sys.exit(2)

    else:
        print("Unknown vault subcommand. Use 'repair'.")
        sys.exit(1)


# ── Fleet Management ──────────────────────────────────────────────────────


def cmd_validate_config_cli(args: CommandArgs) -> None:
    """CLI wrapper for tokenpak validate-config."""
    from tokenpak.cli.commands.validate_config import report

    sys.exit(report(Path(args.file).expanduser()))


def cmd_config_check(args: CommandArgs) -> None:
    """The earlier name of ``validate-config``."""
    cmd_validate_config_cli(args)


def cmd_fleet(args: CommandArgs) -> None:
    """Query and manage a fleet of TokenPak proxy instances."""
    from .cli.fleet import (
        interactive_add_machine,
        load_fleet_config,
        query_fleet,
        query_fleet_agent_rows,
        render_fleet_agent_table,
        render_fleet_json,
        render_fleet_table,
        save_fleet_config,
    )

    subcmd = getattr(args, "fleet_cmd", None)

    if subcmd == "init":
        # Interactive setup
        machines = load_fleet_config()
        print("╔═══════════════════════════════════════════════╗")
        print("║  TokenPak Fleet Configuration                 ║")
        print("╚═══════════════════════════════════════════════╝")

        if machines:
            print(f"\nCurrent fleet ({len(machines)} machine(s)):")
            for m in machines:
                print(f"  • {m.name} @ {m.host}:{m.port}")
            print()

        new_machine = interactive_add_machine(machines)
        if new_machine:
            machines.append(new_machine)
            save_fleet_config(machines)
            print("\n✅ Saved fleet config to ~/.tokenpak/fleet.yaml")

    else:
        # Default: show status table
        machines = load_fleet_config()

        if not machines:
            print("❌ No machines configured in fleet.")
            print("   Run: tokenpak fleet init")
            sys.exit(1)

        # Query all machines
        stats = query_fleet(machines)
        agent_rows, errors = query_fleet_agent_rows(machines)

        # Render output
        if getattr(args, "json", False):
            print(render_fleet_json(stats))
        elif getattr(args, "compact", False):
            print(render_fleet_table(stats, compact=True))
        else:
            if agent_rows:
                print(render_fleet_agent_table(agent_rows))
                if errors:
                    print("\n⚠️  Offline machines:")
                    for err in errors:
                        print(f"  - {err}")
            else:
                print(render_fleet_table(stats, compact=False))


def _build_vault_health_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the vault/vault-health command parser (vault-health is an alias for vault)."""
    p_vault = sub.add_parser(
        "vault",
        aliases=["vault-health"],
        help="Vault index health diagnostic and repair",
        description=(
            "Check the health of your vault index and repair stale or corrupted entries.\n"
            "The vault index stores compressed context blocks and metadata about requests.\n\n"
            "Subcommands:\n"
            "  repair     Check and rebuild stale vault index entries\n\n"
            "Example:\n"
            "  tokenpak vault repair    # Auto-fix corrupted entries\n"
            "  tokenpak vault-health repair  # Same via alias"
        ),
    )
    vaultsub = p_vault.add_subparsers(dest="vault_health_cmd", required=False)
    p_repair = vaultsub.add_parser("repair", help="Check and rebuild stale vault index")
    p_repair.set_defaults(func=cmd_vault_health)
    p_vault.set_defaults(func=cmd_vault_health)
    return p_vault


def _build_fleet_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the fleet command parser."""
    p_fleet = sub.add_parser("fleet", help="Manage and query multi-machine proxy fleet")

    p_fleet.add_argument("--json", action="store_true", help="Output as JSON")
    p_fleet.add_argument("--compact", action="store_true", help="Compact one-line output")

    fsub = p_fleet.add_subparsers(dest="fleet_cmd", required=False)

    # fleet init
    p_init = fsub.add_parser("init", help="Interactively configure fleet")
    p_init.set_defaults(func=cmd_fleet)

    p_fleet.set_defaults(func=cmd_fleet)
    return p_fleet


def _build_compress_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the compress command parser."""
    p_compress = sub.add_parser(
        "compress",
        help="Make JSON smaller without loss, or shorten text with --lossy",
        description=(
            "Make JSON smaller without loss. Text, code and all other content stay as they are.\n"
            "Shows estimated token savings. Use --raw to pipe just the UTF-8 result.\n"
            "--lossy shortens other content: it removes lines and says how many. Of exact copies\n"
            "in a plain array of messages, only the last one stays. Other JSON, and text that\n"
            "starts like JSON (with [ or {), never loses anything.\n\n"
            "The default HTTP proxy does not invoke this body-compaction path.\n"
            "Use this command explicitly to compress arbitrary content.\n\n"
            "Example:\n"
            "  tokenpak compress < myfile.json\n"
            '  echo \'{"data": "...large JSON..."}\' | tokenpak compress --verbose'
        ),
    )
    p_compress.add_argument("--file", "-f", help="Input file path (reads from stdin if omitted)")
    p_compress.add_argument(
        "--verbose", "-v", action="store_true", help="Preview compressed content"
    )
    p_compress.add_argument(
        "--lossy", action="store_true", help="Shorten content that is not JSON. Lines get lost"
    )
    p_compress.add_argument(
        "--target-tokens",
        type=int,
        metavar="N",
        help="With --lossy: also cut the result at about N tokens",
    )
    output = p_compress.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Output as machine-readable JSON")
    output.add_argument(
        "--raw", action="store_true", help="Write only compressed UTF-8 content to stdout"
    )

    def _compress_dispatch(args: CommandArgs) -> object:
        from tokenpak.cli.commands.compress_cmd import run_compress

        return run_compress(args)

    p_compress.set_defaults(func=_compress_dispatch)
    return p_compress


def _build_optimize_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the optimize command parser."""
    p_optimize = sub.add_parser(
        "optimize",
        help="Suggest edits to a prompt or review the current session",
        description=(
            "Read a UTF-8 prompt from a file or pipe and suggest edits without changing it.\n"
            "In an interactive terminal, omit the file to see the measured tokens and cost.\n\n"
            "Example:\n"
            "  tokenpak optimize < myprompt.txt\n"
            "  tokenpak optimize --file myfile.txt"
        ),
    )
    p_optimize.add_argument("--file", "-f", help="Input file path (reads from stdin if omitted)")
    p_optimize.add_argument(
        "--strategy",
        choices=["conservative", "balanced", "aggressive"],
        default="balanced",
        help="Conservative checks whitespace, balanced adds wording and 3+ repeats, aggressive checks 2+ repeats",
    )
    p_optimize.add_argument(
        "--show-diff", action="store_true", help="Show estimated before/after token counts"
    )
    p_optimize.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Machine-readable JSON output",
    )

    def _optimize_dispatch(args: CommandArgs) -> object:
        # File-mode or stdin-mode → prompt analyzer.
        # No file and no stdin → delegate to the session-level analyzer
        # in tokenpak.cli.commands.optimize.
        import sys

        from tokenpak.cli.commands.optimize_prompt import run_optimize_prompt

        if getattr(args, "file", None) or not sys.stdin.isatty():
            return run_optimize_prompt(args)
        try:
            from tokenpak.cli.commands.optimize import run_optimize as _session

            _session(
                verbose=getattr(args, "verbose", False),
                as_json=getattr(args, "as_json", False),
                apply=False,
            )
            return 0
        except Exception as exc:  # pragma: no cover — fallback path
            print(f"optimize: session analyzer unavailable ({exc})", file=sys.stderr)
            print(
                "Tip: pass --file <path> to analyze a prompt file instead.",
                file=sys.stderr,
            )
            return 1

    p_optimize.set_defaults(func=_optimize_dispatch)
    return p_optimize


def _build_last_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the last command parser."""
    from tokenpak.cli._ui import utf8_argument

    def limit(value: str) -> int:
        n = int(value)
        if not 1 <= n <= 100:
            raise argparse.ArgumentTypeError("expected 1 to 100 requests")
        return n

    def dispatch(args: CommandArgs) -> int:
        from tokenpak.cli.commands.last import run_last

        return run_last(args)

    p_last = sub.add_parser(
        "last",
        help="Inspect recent local request receipts",
        description=(
            "Read request metadata from monitor.db, newest first. Works offline. "
            "Provider cache reuse and explicit compression are reported separately."
        ),
    )
    p_last.add_argument(
        "--limit", type=limit, default=1, help="Show 1 to 100 requests (default: 1)"
    )
    p_last.add_argument("--db", dest="monitor_db", help="Read a specific monitor.db file")
    p_last.add_argument("--session", type=utf8_argument, help="Filter by exact session ID")
    p_last.add_argument("--model", type=utf8_argument, help="Filter by exact model ID")
    output = p_last.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Output as JSON")
    output.add_argument(
        "--line", "--oneline", dest="one_line", action="store_true", help="One line per request"
    )
    p_last.add_argument(
        "--verbose", "-v", action="store_true", help="Include session ID, provider and cost basis"
    )
    p_last.set_defaults(func=dispatch)
    return p_last


def _build_prune_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the prune command parser."""
    p_prune = sub.add_parser(
        "prune",
        help="Prune old audit log entries",
        description=(
            "Remove low-priority blocks from the compression store.\n"
            "Blocks below the quality threshold are listed and optionally deleted.\n\n"
            "Example:\n"
            "  tokenpak prune                     # interactive review\n"
            "  tokenpak prune --dry-run           # preview without changes\n"
            "  tokenpak prune --auto              # prune without confirmation\n"
            "  tokenpak prune --threshold 0.3     # custom quality threshold"
        ),
    )
    p_prune.add_argument("--auto", action="store_true", help="Auto-prune without confirmation")
    p_prune.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Show what would be pruned (no changes made)",
    )
    p_prune.add_argument(
        "--threshold",
        type=float,
        default=0.4,
        help="Quality score below which blocks are pruned (default: 0.4)",
    )
    p_prune.add_argument("--json", dest="as_json", action="store_true", help="Output raw JSON")

    def _cmd_prune(args: CommandArgs) -> None:
        from tokenpak.cli.commands.prune import run_prune

        run_prune(
            auto=args.auto,
            dry_run=args.dry_run,
            threshold=args.threshold,
            as_json=args.as_json,
        )

    p_prune.set_defaults(func=_cmd_prune)
    return p_prune


# --- Merged from cli.py (2026-03-25) ---


def cmd_monitor(args: CommandArgs) -> None:
    """Start the live monitor dashboard."""
    from tokenpak.telemetry.monitoring.server import run

    port = getattr(args, "port", 8767)
    run(port=port)


def cmd_cost_show_budget(args: CommandArgs) -> int:
    """Show active limits or inspect an explicit legacy cost_budget file."""
    import json
    import math

    if not getattr(args, "config", None):
        cmd_budget_status(args)
        return 0
    machine = getattr(args, "as_json", False)

    try:
        from tokenpak.telemetry.costs.budget_tracker import BudgetTracker
    except ImportError:
        print("Budget tracking module not available.")
        return 1

    config_path = getattr(args, "config", None)
    from tokenpak.telemetry.costs.budget_tracker import BudgetConfigInput

    config = BudgetConfigInput()
    if config_path:
        try:
            with open(config_path, encoding="utf-8-sig") as f:
                config_data = json.load(f)
                raw_config = (
                    config_data.get("cost_budget") if isinstance(config_data, dict) else None
                )
                if isinstance(raw_config, dict):
                    daily_limit = raw_config.get("daily_limit")
                    weekly_limit = raw_config.get("weekly_limit")
                    enabled = raw_config.get("enabled")
                    if isinstance(daily_limit, (int, float)) and not isinstance(daily_limit, bool):
                        config["daily_limit"] = float(daily_limit)
                    if isinstance(weekly_limit, (int, float)) and not isinstance(
                        weekly_limit, bool
                    ):
                        config["weekly_limit"] = float(weekly_limit)
                    if isinstance(enabled, bool):
                        config["enabled"] = enabled
                    for limit in (config.get("daily_limit"), config.get("weekly_limit")):
                        if limit is not None and (not math.isfinite(limit) or limit < 0):
                            raise ValueError("invalid legacy limit")
        except (OSError, ValueError, OverflowError, RecursionError):
            message = "Cannot load cost_budget. Check the JSON file and its limits."
            if machine:
                print(json.dumps({"available": False, "error": message}))
            else:
                print(message, file=sys.stderr)
            return 1

    tracker = BudgetTracker(config)
    summary = tracker.get_budget_summary()
    if machine:
        print(json.dumps({"source": "cost_budget", **summary}, allow_nan=False))
        return 0

    print("\n📊 TokenPak Budget Status\n" + "=" * 40)
    if not summary.get("enabled"):
        print("Budget tracking: DISABLED")
        print("  Set 'cost_budget.daily_limit' in tokenpak.json to enable.")
    else:
        if summary.get("daily_limit"):
            print(f"Daily limit:  ${summary['daily_limit']:.2f}")
        if summary.get("weekly_limit"):
            print(f"Weekly limit: ${summary['weekly_limit']:.2f}")
        print(f"Alert cooldown: {summary.get('alert_cooldown_minutes', 5):.0f} minutes")
        alerts = summary.get("last_alerts", {})
        if alerts:
            print("\nRecent Alerts:")
            for k, v in alerts.items():
                print(f"  • {k}: {v}")
        else:
            print("\nNo alerts triggered yet.")
    print("=" * 40 + "\n")
    return 0


# ── Retrieval CLI ─────────────────────────────────────────────────────────────


def _bm25_doc_count(bm25: object) -> int:
    """Get BM25 doc count without async."""
    try:
        blocks = getattr(bm25, "_blocks", [])
        return len(blocks) if isinstance(blocks, Sized) else 0
    except Exception:
        return 0


def _vec_doc_count(vec: object) -> int:
    """Get vector index doc count."""
    try:
        idx = getattr(vec, "_index", None)
        if idx is None:
            return 0
        count = getattr(idx, "ntotal", None)
        if isinstance(count, int):
            return count
        ids = getattr(idx, "_ids", [])
        return len(ids) if isinstance(ids, Sized) else 0
    except Exception:
        return 0


def cmd_retrieval_status(args: CommandArgs) -> None:
    """Show retrieval configuration and index stats."""
    from .vault.retrieval.base import HybridSearchConfig
    from .vault.retrieval.bm25 import BM25Retriever
    from .vault.retrieval.vector_local import LocalVectorRetriever

    cfg = HybridSearchConfig.from_env()
    json_out = getattr(args, "json", False)

    bm25 = BM25Retriever(vault_index_path=cfg.vault_index_path)
    vec = LocalVectorRetriever(
        model_name=cfg.vector_model,
        index_path=cfg.vector_index_path,
    )

    bm25_ok = bm25.is_available()
    bm25_count = _bm25_doc_count(bm25)
    vec_ok = vec.is_available()
    vec_count = _vec_doc_count(vec)
    status: JsonObject = {
        "config": {
            "bm25_weight": cfg.bm25_weight,
            "vector_weight": cfg.vector_weight,
            "vector_model": cfg.vector_model,
            "rrf_k": cfg.rrf_k,
            "top_k": cfg.top_k,
            "vault_index_path": cfg.vault_index_path,
            "vector_index_path": cfg.vector_index_path,
        },
        "bm25": {
            "available": bm25_ok,
            "doc_count": bm25_count,
        },
        "vector": {
            "available": vec_ok,
            "doc_count": vec_count,
        },
    }

    if json_out:
        import json as _json

        print(_json.dumps(status, indent=2))
        return

    # Human output
    print("🔍 TokenPak Retrieval Status")
    print()
    print("  Configuration:")
    print(f"    BM25 weight:      {cfg.bm25_weight}")
    print(f"    Vector weight:    {cfg.vector_weight}")
    print(f"    Vector model:     {cfg.vector_model}")
    print(f"    RRF k:            {cfg.rrf_k}")
    print(f"    Top-K:            {cfg.top_k}")
    if cfg.vault_index_path:
        print(f"    Vault index:      {cfg.vault_index_path}")
    if cfg.vector_index_path:
        print(f"    Vector index:     {cfg.vector_index_path}")
    print()
    print("  Retrievers:")
    print(f"    BM25:    {'✅ available' if bm25_ok else '❌ unavailable'}  ({bm25_count} docs)")
    print(
        f"    Vector:  {'✅ available' if vec_ok else '⚠️  unavailable (sentence-transformers not installed or no index)'}  ({vec_count} docs)"
    )
    print()
    if bm25_ok:
        mode = "hybrid" if vec_ok else "bm25-only"
    elif vec_ok:
        mode = "vector-only"
    else:
        mode = "⛔ no retrievers available"
    print(f"  Active mode: {mode}")


def cmd_retrieval_test(args: CommandArgs) -> None:
    """Test a query through all enabled retrievers."""
    import asyncio

    from .vault.retrieval.base import FusedResult, HybridSearchConfig
    from .vault.retrieval.hybrid import HybridRetriever

    cfg = HybridSearchConfig.from_env()
    query_text = args.query
    top_k = getattr(args, "top_k", cfg.top_k)
    json_out = getattr(args, "json", False)

    retriever = HybridRetriever(cfg)

    async def _run() -> list[FusedResult]:
        return await retriever.search(query_text, top_k=top_k)

    import time

    t0 = time.perf_counter()
    results = asyncio.run(_run())
    elapsed_ms = (time.perf_counter() - t0) * 1000

    if json_out:
        import json as _json

        out = {
            "query": query_text,
            "elapsed_ms": round(elapsed_ms, 2),
            "results": [
                {
                    "doc_id": r.doc_id,
                    "fused_score": r.fused_score,
                    "sources": list(r.source_results.keys()),
                    "content_preview": r.content[:200] if r.content else "",
                }
                for r in results
            ],
        }
        print(_json.dumps(out, indent=2))
        return

    print(f"🔍 Query: {query_text!r}")
    print(f"⏱  Elapsed: {elapsed_ms:.1f}ms  |  Results: {len(results)}")
    print()
    if not results:
        print("  (no results)")
        return
    for i, r in enumerate(results, 1):
        sources = ", ".join(r.source_results.keys()) if r.source_results else "bm25"
        preview = (r.content[:120] + "…") if len(r.content) > 120 else r.content
        print(f"  {i}. [{r.fused_score:.4f}] {r.doc_id}  ({sources})")
        if preview:
            print(f"     {preview}")
        print()


def _build_retrieval_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the retrieval command parser."""
    p_ret = sub.add_parser("retrieval", help="Inspect and test the hybrid retrieval system")
    p_ret.add_argument("--json", action="store_true", help="Output as JSON")
    rsub = p_ret.add_subparsers(dest="retrieval_cmd", required=False)

    # retrieval status
    p_status = rsub.add_parser("status", help="Show retrieval config and index stats")
    p_status.add_argument("--json", action="store_true", help="Output as JSON")
    p_status.set_defaults(func=cmd_retrieval_status)

    # retrieval test
    p_test = rsub.add_parser("test", help="Run a test query through all enabled retrievers")
    p_test.add_argument("query", help="Query string to test")
    p_test.add_argument(
        "--top-k", type=int, default=5, dest="top_k", help="Number of results (default: 5)"
    )
    p_test.add_argument("--json", action="store_true", help="Output as JSON")
    p_test.set_defaults(func=cmd_retrieval_test)

    p_ret.set_defaults(func=lambda a: p_ret.print_help())
    return p_ret


# ---------------------------------------------------------------------------
# Telemetry export command
# ---------------------------------------------------------------------------


def _build_telemetry_parser(sub: Subparsers) -> argparse.ArgumentParser:
    """Build the telemetry command parser with export subcommand."""
    p = sub.add_parser("telemetry", help="Telemetry data tools")
    tsub = p.add_subparsers(dest="telemetry_cmd", required=True)

    p_export = tsub.add_parser("export", help="Export telemetry event data to JSON or CSV")
    p_export.add_argument(
        "--format",
        dest="format",
        choices=["json", "csv"],
        default="json",
        help="Output format (default: json)",
    )
    p_export.add_argument(
        "--since",
        dest="since",
        default=None,
        metavar="YYYY-MM-DD",
        help="Only include events on or after this date",
    )
    p_export.add_argument(
        "--until",
        dest="until",
        default=None,
        metavar="YYYY-MM-DD",
        help="Only include events on or before this date",
    )
    p_export.add_argument(
        "--provider",
        dest="provider",
        default=None,
        help="Filter to a specific provider name",
    )
    p_export.set_defaults(func=_cmd_telemetry_export)

    p.set_defaults(func=lambda a: p.print_help())
    return p


def _cmd_telemetry_export(args: CommandArgs) -> None:
    from tokenpak.cli.commands.telemetry import cmd_telemetry_export

    cmd_telemetry_export(args)


if __name__ == "__main__":
    main()
