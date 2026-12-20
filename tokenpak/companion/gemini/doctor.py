# SPDX-License-Identifier: Apache-2.0
"""Diagnostics for ``tokenpak gemini`` (Antigravity and Gemini CLI).

Run via ``tokenpak gemini doctor [--client auto|antigravity|gemini|all]``.
Exits 0 when all checks PASS or WARN; exits 1 if any check FAILs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Callable

from tokenpak._python_spawn import python_code_command, python_module_command

from .. import _proxy_endpoint as _endpoint
from ._redact import redact_url
from .clients import (
    AUTO_PRIORITY,
    CLIENT_ANTIGRAVITY,
    CLIENT_AUTO,
    CLIENT_BINARIES,
    CLIENT_ENV_VAR,
    CLIENT_GEMINI,
    CLIENT_LABELS,
    find_antigravity_app,
    find_client_binary,
    normalize_client_choice,
    resolve_paths,
    resolve_target_clients,
)
from .gemini_md import gemini_md_state
from .hooks import antigravity_hooks_state, gemini_hooks_state
from .launcher import _local_proxy_is_healthy
from .mcp_config import mcp_registration_state
from .skills import bundled_skill_names, list_client_skills, skills_dir_for_client

__all__ = ["main", "run"]

_WARN = "WARN"
CheckFn = Callable[[], tuple[bool | str, str]]


def _status_of(raw: bool | str) -> str:
    if raw == _WARN:
        return "WARN"
    return "PASS" if raw else "FAIL"


def check_client_binary(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool | str, str]:
    binary = find_client_binary(client, environ)
    if not binary:
        if client == CLIENT_ANTIGRAVITY:
            app = find_antigravity_app(environ)
            if app:
                return _WARN, f"{CLIENT_BINARIES[client]} not found (IDE/app config at {app})"
        return False, f"{CLIENT_BINARIES[client]} not found"
    try:
        result = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ver = (result.stdout.strip() or result.stderr.strip()).splitlines()
        summary = ver[0] if ver else binary
        if result.returncode == 0:
            return True, f"{binary} ({summary})"
        return True, f"{binary} (present)"
    except (OSError, subprocess.TimeoutExpired):
        return True, f"{binary} (present)"


def _from_state(state: str, detail: str) -> tuple[bool | str, str]:
    """Map an ownership state to a check result.

    TokenPak's own value passes; a same-name value TokenPak did not write is
    the user's, kept as is, and only warns; anything else fails.
    """
    if state == "owned":
        return True, detail
    if state in ("user-owned", "user-edited"):
        return _WARN, detail
    return False, detail


def check_client_mcp(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool | str, str]:
    return _from_state(*mcp_registration_state(client, environ=environ))


def check_client_hooks(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool | str, str]:
    if client == CLIENT_ANTIGRAVITY:
        return _from_state(*antigravity_hooks_state(environ=environ))
    if client == CLIENT_GEMINI:
        return _from_state(*gemini_hooks_state(environ=environ))
    return False, f"unsupported client: {client!r}"


def check_client_skills(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    target = skills_dir_for_client(client, environ)
    bundled = bundled_skill_names()
    if not target.exists():
        return False, f"{target} missing"
    installed = set(list_client_skills(client, target_dir=target, environ=environ))
    missing = [name for name in bundled if name not in installed]
    if missing:
        return False, f"missing skills at {target}: {missing}"
    return True, f"{len(bundled)} skills present at {target}"


def check_gemini_md(
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool | str, str]:
    """Check ``GEMINI.md`` with the same ownership rule install and uninstall use."""
    target = path or resolve_paths(environ).gemini_md
    if not target.exists():
        return False, f"{target} missing"
    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False, f"{target} is not valid UTF-8"
    state, detail = gemini_md_state(content)
    if state == "owned":
        return True, f"{target} ({detail})"
    if state == "absent":
        return False, f"TokenPak block missing from {target}"
    return _from_state(state, f"{target}: {detail}")


def check_proxy_health(*, environ: Mapping[str, str] | None = None) -> tuple[bool | str, str]:
    url = redact_url(_endpoint.proxy_base_url(environ))
    if _local_proxy_is_healthy(environ):
        return True, f"healthy at {url}"
    return _WARN, f"offline at {url} (run `tokenpak start` for proxy routing & telemetry)"


def check_mcp_import() -> tuple[bool, str]:
    try:
        result = subprocess.run(
            python_code_command("import tokenpak.companion.mcp.server"),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return False, "MCP server import timed out"
    if result.returncode != 0:
        return False, f"import failed: {result.stderr.strip()}"
    return True, "tokenpak.companion.mcp.server importable"


def check_mcp_ping() -> tuple[bool, str]:
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "tokenpak-gemini-doctor", "version": "0.1.0"},
        },
    }
    payload = (json.dumps(req) + "\n").encode("utf-8")
    try:
        proc = subprocess.run(
            python_module_command("tokenpak.companion.mcp.server"),
            input=payload,
            capture_output=True,
            timeout=5,
        )
        stdout = proc.stdout.decode(errors="replace")
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode(errors="replace")

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(msg, dict):
            continue
        result = msg.get("result")
        if isinstance(result, dict):
            server_info = result.get("serverInfo", {})
            name = server_info.get("name", "") if isinstance(server_info, dict) else ""
            return True, f"MCP initialize OK (server={name or 'unnamed'})"
    return False, "no JSON-RPC response from MCP server"


def _has_companion_config(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True if *client* has any TokenPak or malformed companion config surface."""
    mcp_state, _ = mcp_registration_state(client, environ=environ)
    if mcp_state != "absent":
        return True
    if client == CLIENT_ANTIGRAVITY:
        hook_state, _ = antigravity_hooks_state(environ=environ)
    elif client == CLIENT_GEMINI:
        hook_state, _ = gemini_hooks_state(environ=environ)
    else:
        hook_state = "absent"
    if hook_state != "absent":
        return True
    try:
        return bool(list_client_skills(client, environ=environ))
    except OSError:
        return False


def _select_doctor_targets(
    client: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve ``(inspected_clients, skipped_clients)`` for ``tokenpak gemini doctor``.

    Under ``--client auto``, a config-only client whose CLI binary is absent
    and whose config holds no TokenPak MCP/hooks/skills (for example, an
    unrelated ``~/.gemini/settings.json`` created by another tool) is skipped
    when another detected client is installed or configured. Explicit client
    selection (``--client gemini``, ``--client all``, etc.) is never filtered.
    """
    env = os.environ if environ is None else environ
    choice = normalize_client_choice(
        client if client is not None else env.get(CLIENT_ENV_VAR),
        allow_all=True,
    )
    targets = resolve_target_clients(client, environ=environ, include_config_only=True)
    if choice != CLIENT_AUTO:
        return targets, []
    if not targets:
        return list(AUTO_PRIORITY), []

    active = [
        c
        for c in targets
        if find_client_binary(c, environ) is not None or _has_companion_config(c, environ=environ)
    ]
    if active:
        skipped = [c for c in targets if c not in active]
        return active, skipped
    return targets, []


def run(
    *,
    client: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Run diagnostics for the selected/detected client(s) and print a report."""
    try:
        targets, skipped = _select_doctor_targets(client, environ=environ)
    except ValueError as exc:
        print(f"tokenpak gemini doctor: {exc}", file=sys.stderr)
        return 2

    paths = resolve_paths(environ)
    print("tokenpak gemini doctor:")
    print(f"  clients: {', '.join(CLIENT_LABELS[c] for c in targets)}")
    if skipped:
        skipped_labels = ", ".join(CLIENT_LABELS[c] for c in skipped)
        print(f"  skipped (not installed): {skipped_labels} (no binary; TokenPak not configured)")
    print(f"  GEMINI.md: {paths.gemini_md}")
    if CLIENT_ANTIGRAVITY in targets:
        print(f"  antigravity config: {paths.antigravity_config_dir}")
    if CLIENT_GEMINI in targets:
        print(f"  gemini settings: {paths.gemini_settings}")
    print()

    checks: list[tuple[str, CheckFn]] = []
    for target_client in targets:
        label = CLIENT_LABELS[target_client]
        checks.extend(
            [
                (
                    f"{label} binary",
                    lambda c=target_client: check_client_binary(c, environ=environ),
                ),
                (
                    f"{label} MCP",
                    lambda c=target_client: check_client_mcp(c, environ=environ),
                ),
                (
                    f"{label} hooks",
                    lambda c=target_client: check_client_hooks(c, environ=environ),
                ),
                (
                    f"{label} skills",
                    lambda c=target_client: check_client_skills(c, environ=environ),
                ),
            ]
        )

    checks.extend(
        [
            ("GEMINI.md", lambda: check_gemini_md(environ=environ)),
            ("local proxy", lambda: check_proxy_health(environ=environ)),
            ("MCP import", check_mcp_import),
            ("MCP initialize ping", check_mcp_ping),
        ]
    )

    results: list[tuple[str, str, str]] = []
    for name, fn in checks:
        try:
            raw, detail = fn()
        except Exception as exc:
            raw, detail = False, f"check raised: {exc.__class__.__name__}: {exc}"
        results.append((name, _status_of(raw), detail))

    width = max(len(name) for name, _, _ in results)
    any_fail = False
    for name, status, detail in results:
        print(f"  [{status}] {name.ljust(width)}  {detail}")
        if status == "FAIL":
            any_fail = True

    passed = sum(1 for _, s, _ in results if s == "PASS")
    warned = sum(1 for _, s, _ in results if s == "WARN")
    failed = sum(1 for _, s, _ in results if s == "FAIL")
    total = len(results)
    summary = [f"{passed}/{total} checks passed"]
    if warned:
        summary.append(f"{warned} warning{'s' if warned != 1 else ''}")
    if failed:
        summary.append(f"{failed} failed")
    print()
    print(", ".join(summary))
    return 1 if any_fail else 0


_USAGE = "usage: tokenpak gemini doctor [--client auto|antigravity|agy|gemini|gemini-cli|all]"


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
                print("tokenpak gemini doctor: --client requires a client name", file=sys.stderr)
                return None, 2
            client = client or argv[idx + 1]
            idx += 2
            continue
        if tok.startswith("--client="):
            client = client or tok.split("=", 1)[1]
            idx += 1
            continue
        print(_USAGE, file=sys.stderr)
        print(f"tokenpak gemini doctor: unrecognized argument {tok!r}", file=sys.stderr)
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
