# SPDX-License-Identifier: Apache-2.0
"""Reverse ``tokenpak gemini`` companion provisioning for Antigravity and Gemini CLI.

Removes only TokenPak-owned entries (MCP server, lifecycle hooks, the
``# TokenPak Companion`` section of ``GEMINI.md``, and unmodified bundled
skills). Preserves all user-owned configuration, other MCP servers/hooks, and
session data (``journal.db``, ``budget.db``, ``capsules/``). Idempotent.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

from ._atomic_io import read_json_object
from .clients import (
    AUTO_PRIORITY,
    CLIENT_ANTIGRAVITY,
    CLIENT_LABELS,
    resolve_paths,
    resolve_target_clients,
)
from .gemini_md import clean_gemini_md
from .hooks import check_antigravity_hooks, check_gemini_hooks, clean_hooks
from .mcp_config import is_mcp_registered, unregister_mcp
from .skills import list_client_skills, uninstall_client_skills

__all__ = ["main", "run"]


def _names_tokenpak(file: Path) -> bool:
    """Whether the text of *file* names TokenPak, also if nothing else can read it."""
    try:
        data = file.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return b"tokenpak" in data.replace(b"\0", b"").lower()  # A UTF-16 text has zero bytes.


def is_installed(environ: Mapping[str, str] | None = None) -> bool:
    """Whether a file or skill of a client can have something of TokenPak in it.

    Nothing is changed and no lock file is made. Raise ``OSError`` if a file
    cannot be read.
    """
    paths = resolve_paths(environ)
    files = (
        paths.antigravity_mcp_config,
        paths.antigravity_hooks_config,
        paths.gemini_settings,
        paths.gemini_md,
    )
    return any(map(_names_tokenpak, files)) or any(
        list_client_skills(client, environ=environ) for client in AUTO_PRIORITY
    )


def _cannot_be_cleaned(client: str, environ: Mapping[str, str] | None) -> list[str]:
    """Why the configuration files of *client* still name TokenPak, if they are no JSON.

    The clients accept comments in their JSON files, TokenPak does not.
    """
    paths = resolve_paths(environ)
    files = (
        (paths.antigravity_mcp_config, paths.antigravity_hooks_config)
        if client == CLIENT_ANTIGRAVITY
        else (paths.gemini_settings,)
    )
    problems = []
    for file in files:
        try:
            if _names_tokenpak(file):
                read_json_object(file)
        except (OSError, ValueError) as exc:
            problems.append(f"{file} still names TokenPak. Remove this by hand: {exc}")
    return problems


def _peer_still_configured(
    removed_clients: list[str],
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Return peer clients outside *removed_clients* that still have TokenPak active."""
    active_peers: list[str] = []
    for peer in AUTO_PRIORITY:
        if peer in removed_clients:
            continue
        hook_ok = (
            check_antigravity_hooks(environ=environ)[0]
            if peer == "antigravity"
            else check_gemini_hooks(environ=environ)[0]
        )
        if is_mcp_registered(peer, environ=environ) or hook_ok:
            active_peers.append(peer)
    return active_peers


def run(
    *,
    client: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Remove TokenPak companion state for Antigravity and/or Gemini CLI."""
    try:
        targets = resolve_target_clients(client, environ=environ, include_config_only=True)
    except ValueError as exc:
        print(f"tokenpak gemini uninstall: {exc}", file=sys.stderr)
        return 2

    if not targets:
        # Clean both surfaces idempotently even if binaries were uninstalled first.
        targets = list(AUTO_PRIORITY)

    paths = resolve_paths(environ)
    errors: list[str] = []

    print("tokenpak gemini uninstall:")
    print(f"  clients: {', '.join(CLIENT_LABELS[c] for c in targets)}")
    print(f"  GEMINI.md: {paths.gemini_md}")
    print()

    for target_client in targets:
        label = CLIENT_LABELS[target_client]
        for step_label, fn in (
            (
                f"{label} MCP",
                lambda c=target_client: unregister_mcp(c, environ=environ),
            ),
            (
                f"{label} hooks",
                lambda c=target_client: clean_hooks(c, environ=environ),
            ),
        ):
            try:
                changed, detail = fn()
                tag = "ok" if changed else "--"
                print(f"  [{tag}] {step_label}: {detail}")
            except Exception as exc:
                errors.append(f"{step_label}: {exc}")
                print(f"  [!!] {step_label}: {exc}")

        for problem in _cannot_be_cleaned(target_client, environ):
            errors.append(problem)
            print(f"  [!!] {problem}")

        try:
            removed = uninstall_client_skills(target_client, environ=environ)
            detail = f"removed {len(removed)}" if removed else "nothing to remove"
            tag = "ok" if removed else "--"
            print(f"  [{tag}] {label} skills: {detail}")
        except Exception as exc:
            errors.append(f"{label} skills: {exc}")
            print(f"  [!!] {label} skills: {exc}")

    active_peers = _peer_still_configured(targets, environ=environ)
    if active_peers:
        peer_names = ", ".join(CLIENT_LABELS[p] for p in active_peers)
        print(f"  [--] GEMINI.md: retained (still used by {peer_names})")
    else:
        try:
            changed, detail = clean_gemini_md(environ=environ)
            tag = "ok" if changed else "--"
            print(f"  [{tag}] GEMINI.md: {detail}")
        except Exception as exc:
            errors.append(f"GEMINI.md: {exc}")
            print(f"  [!!] GEMINI.md: {exc}")

    print()
    print("journal.db + budget.db retained (user data)")
    if errors:
        print(f"{len(errors)} error(s) during uninstall", file=sys.stderr)
        return 1
    return 0


_USAGE = "usage: tokenpak gemini uninstall [--client auto|antigravity|agy|gemini|gemini-cli|all]"


def _parse_args(argv: list[str]) -> tuple[str | None, int | None]:
    """Read ``--client``; return ``(client, None)`` or ``(None, exit code)``.

    ``-h``/``--help`` prints the usage and stops with 0. Any other argument
    stops with 2 before anything is read or changed.
    """
    client: str | None = None
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("-h", "--help"):
            print(_USAGE)
            return None, 0
        if tok == "--client":
            if idx + 1 >= len(argv):
                print(_USAGE, file=sys.stderr)
                print("tokenpak gemini uninstall: --client requires a client name", file=sys.stderr)
                return None, 2
            client = client or argv[idx + 1]
            idx += 2
            continue
        if tok.startswith("--client="):
            client = client or tok.split("=", 1)[1]
            idx += 1
            continue
        print(_USAGE, file=sys.stderr)
        print(f"tokenpak gemini uninstall: unrecognized argument {tok!r}", file=sys.stderr)
        return None, 2
    return client, None


def main(argv: list[str] | None = None, *, client: str | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    selected, stop = _parse_args(args)
    if stop is not None:
        return stop
    return run(client=selected or client)


if __name__ == "__main__":
    raise SystemExit(main())
