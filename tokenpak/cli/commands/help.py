"""
tokenpak help — Programmatic help system.

Commands:
    /tokenpak help                  Essential commands only
    /tokenpak help --more           Essential + intermediate commands
    /tokenpak help --all            All commands (complete reference)
    /tokenpak help <command>        Detailed per-command help
    /tokenpak help --minimal        One-line command list
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional, cast

# ─────────────────────────────────────────────
# Command tiers (complexity-based, not license-based)
# ─────────────────────────────────────────────

_ESSENTIAL_COMMANDS = {
    "setup": "Guided first-run configuration",
    "start": "Start the local proxy",
    "stop": "Stop the proxy",
    "status": "Health, Spend Guard, and savings summary",
    "last": "Inspect recent request receipts offline",
    "reroute": "Continue-vs-cold-start forecasting & TIP Handoff Paks",
    "cache-audit": "Prompt-cache hit rate & invalidation forensics",
    "cost": "API spend and token usage",
    "savings": "Verified savings ledger",
    "doctor": "Run diagnostics and health checks",
    "dashboard": "Open web telemetry dashboard",
}

_INTERMEDIATE_COMMANDS = {
    "logs": "View proxy logs",
    "stats": "Compression, latency and proxy statistics",
    "config": "View/edit configuration",
    "integrate": "Client-specific setup guides",
    "index": "Index files for context retrieval",
    "search": "Search indexed content",
    "demo": "See compression on sample data",
    "restart": "Restart the proxy",
    "version": "Show current versions",
}

# ─────────────────────────────────────────────
# Registry loader
# ─────────────────────────────────────────────

_REGISTRY_PATH = Path(__file__).parent.parent.parent / "core" / "registry" / "commands.json"


def _load_registry() -> list[dict[str, Any]]:
    """Load command registry from JSON. Returns empty list on failure."""
    try:
        with open(_REGISTRY_PATH) as f:
            data = json.load(f)
        return cast(list[dict[str, Any]], data.get("commands", []))
    except Exception:
        return []


def discoverable_commands() -> list[dict[str, Any]]:
    """Registry entries that default discovery may advertise.

    Filtered by the beta allowlist and by each entry's own ``hidden`` flag.
    The registry documents commands that have never been exercised
    end-to-end; advertising them invites a tester to run something whose
    output nobody has checked.

    ``tokenpak help --all`` deliberately does not use this — see
    :func:`print_full_help`, which shows everything and labels what is off
    the supported surface.
    """
    from tokenpak.core.registry import beta_surface

    return [
        cmd
        for cmd in _load_registry()
        if cmd.get("hidden") is not True and beta_surface.is_supported(cmd.get("command", ""))
    ]


# ─────────────────────────────────────────────
# Help output functions
# ─────────────────────────────────────────────


def _group_commands(
    commands: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Group command list by category, preserving order."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for cmd in commands:
        cat = cmd.get("category", "Other")
        groups.setdefault(cat, []).append(cmd)
    return groups


def print_essential_help() -> None:
    """Print essential commands only (default view for new users)."""
    n = len(discoverable_commands())
    print("TokenPak — TIP Control Plane for Coding Agents\n")
    print("Essential Commands:\n")
    for cmd, desc in _ESSENTIAL_COMMANDS.items():
        print(f"  {cmd:<14} {desc}")
    print()
    print("Run `tokenpak help --more` for intermediate commands.")
    print(f"Run `tokenpak help --all` for all {n} supported commands.")
    print("  (--all also lists commands outside the supported surface.)")
    print("Run `tokenpak help <command>` for details on any command.")


def print_intermediate_help() -> None:
    """Print essential + intermediate commands."""
    n = len(discoverable_commands())
    print("TokenPak — TIP Control Plane for Coding Agents\n")

    print("Essential Commands:\n")
    for cmd, desc in _ESSENTIAL_COMMANDS.items():
        print(f"  {cmd:<14} {desc}")
    print()

    print("Monitoring:\n")
    monitoring_cmds = {k: v for k, v in _INTERMEDIATE_COMMANDS.items() if k in ["logs", "stats"]}
    for cmd, desc in monitoring_cmds.items():
        print(f"  {cmd:<14} {desc}")
    print()

    print("Configuration:\n")
    config_cmds = {
        k: v
        for k, v in _INTERMEDIATE_COMMANDS.items()
        if k in ["config", "integrate", "restart", "version"]
    }
    for cmd, desc in config_cmds.items():
        print(f"  {cmd:<14} {desc}")
    print()

    print("Content:\n")
    content_cmds = {
        k: v for k, v in _INTERMEDIATE_COMMANDS.items() if k in ["index", "search", "demo"]
    }
    for cmd, desc in content_cmds.items():
        print(f"  {cmd:<14} {desc}")
    print()

    print(f"Run `tokenpak help --all` for all {n} supported commands.")
    print("  (--all also lists commands outside the supported surface.)")
    print("Run `tokenpak help <command>` for details on any command.")


def _discover_plugin_command_names(known: set[str]) -> list[str]:
    """Return verbs registered under the ``tokenpak.commands`` entry-point group.

    Excludes any name already known to the core CLI (built-ins win) and honors
    the ``TOKENPAK_ENABLE_PLUGINS=0`` opt-out. Never raises — a broken plugin
    environment must not break help rendering.
    """
    import os

    val = os.environ.get("TOKENPAK_ENABLE_PLUGINS")
    if val is not None and val.strip().lower() in ("0", "false", "no", "off"):
        return []
    try:
        from importlib.metadata import entry_points

        eps = entry_points()
        if hasattr(eps, "select"):
            command_eps = eps.select(group="tokenpak.commands")
        else:  # pragma: no cover - legacy importlib.metadata
            command_eps = cast(Any, eps).get("tokenpak.commands", [])
        names = {ep.name for ep in command_eps if ep.name not in known}
        return sorted(names)
    except Exception:
        return []


def print_full_help(tier: Optional[str] = None) -> None:
    """Print the supported surface, then the rest — labelled, not hidden.

    ``--all`` means all. Excluded commands still appear here so nobody has to
    guess whether a verb exists; what they carry is an explicit note that they
    are outside the supported surface, so a reader can tell the difference
    between "this is ready" and "this is reachable".
    """
    from tokenpak.core.registry import beta_surface

    commands = _load_registry()
    supported = [c for c in commands if beta_surface.is_supported(c.get("command", ""))]
    other = [c for c in commands if not beta_surface.is_supported(c.get("command", ""))]
    groups = _group_commands(supported)

    print("TokenPak — TIP Control Plane for Coding Agents\n")
    print("Supported Commands:\n")

    for group_name, cmds in groups.items():
        print(f"  {group_name}:")
        for cmd in cmds:
            name = cmd["command"]
            desc = cmd.get("description", "")
            aliases = cmd.get("aliases", [])
            alias_str = f"  (alias: {', '.join(aliases)})" if aliases else ""
            print(f"    {name:<16} {desc}{alias_str}")
        print()

    if other:
        print("  Outside the supported surface (reachable, not verified for this release):")
        for cmd in sorted(other, key=lambda c: c.get("command", "")):
            name = cmd["command"]
            reason = beta_surface.exclusion_reason(name) or ""
            print(f"    {name:<16} {reason}")
        print()

    known = cast(set[str], {c.get("command") for c in commands})
    plugin_names = _discover_plugin_command_names(known)
    if plugin_names:
        print("  Pro / plugins:")
        for name in plugin_names:
            print(f"    {name:<16} Provided by an installed plugin")
        print()

    print("Run `tokenpak help <command>` for details.")


def print_minimal_help(tier: Optional[str] = None) -> None:
    """Print one-line compact command list."""
    names = [c["command"] for c in discoverable_commands()]

    print("TokenPak  —  available commands:")
    print("  " + "  ".join(names))


def print_command_help(command_name: str) -> None:
    """Print detailed help for a specific command."""
    commands = _load_registry()

    # Search by name or alias
    target = None
    for cmd in commands:
        if cmd["command"] == command_name or command_name in cmd.get("aliases", []):
            target = cmd
            break

    if target is None:
        print(f"Unknown command: {command_name!r}")
        print("Run `tokenpak help` to see all available commands.")
        sys.exit(1)

    from tokenpak.core.registry import beta_surface

    print(f"tokenpak {target['command']}")
    print("─" * 40)
    print(f"  Purpose  : {target.get('description', '')}")
    _reason = beta_surface.exclusion_reason(target["command"])
    if _reason:
        print(f"  Status   : outside the supported surface — {_reason}")
    print(f"  Usage    : {target.get('usage', '')}")
    print()

    detail = target.get("detail", "")
    if detail:
        print(f"  {detail}")
        print()

    aliases = target.get("aliases", [])
    if aliases:
        print(f"  Aliases  : {', '.join(aliases)}")

    related = target.get("related", [])
    if related:
        print(f"  Related  : {', '.join(related)}")


# ─────────────────────────────────────────────
# Main runner
# ─────────────────────────────────────────────


def run(args: Optional[list[str]] = None) -> None:
    """Entry point: parse args and dispatch to appropriate help function.

    Flags:
      --more     Show essential + intermediate commands
      --all      Show all commands (complete reference)
      --minimal  One-line compact command list
    """
    if args is None:
        args = sys.argv[2:]  # skip 'tokenpak' and 'help'

    if not args:
        # Default: show essential commands only
        print_essential_help()
        return

    if args[0] == "--more":
        print_intermediate_help()
        return

    if args[0] == "--all":
        print_full_help()
        return

    if args[0] == "--minimal":
        print_minimal_help()
        return

    if args[0].startswith("-"):
        print(f"Unknown option: {args[0]!r}")
        sys.exit(1)

    # Assume it's a command name (e.g., 'tokenpak help start')
    print_command_help(args[0])


# ─────────────────────────────────────────────
# Click integration (optional)
# ─────────────────────────────────────────────

try:
    import click

    @click.command("help")
    @click.argument("command", required=False, default=None)
    @click.option("--minimal", is_flag=True, help="Show compact one-line command list")
    def help_cmd(command: Optional[str], minimal: bool) -> None:
        """Show help. Use `help <command>` for details."""
        if minimal:
            print_minimal_help()
        elif command:
            print_command_help(command)
        else:
            print_full_help()

except ImportError:
    pass
