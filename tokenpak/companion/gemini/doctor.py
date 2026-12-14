# SPDX-License-Identifier: Apache-2.0
"""Diagnostics for ``tokenpak gemini`` (Antigravity and Gemini CLI).

Run via ``tokenpak gemini doctor [--client auto|antigravity|gemini|all]``.
Exits 0 when all checks PASS or WARN; exits 1 if any check FAILs.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Callable

from .. import _proxy_endpoint as _endpoint
from .clients import (
    AUTO_PRIORITY,
    CLIENT_ANTIGRAVITY,
    CLIENT_BINARIES,
    CLIENT_GEMINI,
    CLIENT_LABELS,
    find_client_binary,
    resolve_paths,
    resolve_target_clients,
)
from .gemini_md import SECTION_MARKER
from .hooks import check_antigravity_hooks, check_gemini_hooks
from .launcher import _local_proxy_is_healthy
from .mcp_config import SERVER_NAME, is_mcp_registered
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
) -> tuple[bool, str]:
    binary = find_client_binary(client, environ)
    if not binary:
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


def check_client_mcp(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    paths = resolve_paths(environ)
    target = paths.antigravity_mcp_config if client == CLIENT_ANTIGRAVITY else paths.gemini_settings
    if is_mcp_registered(client, environ=environ):
        return True, f"{SERVER_NAME} registered in {target}"
    return False, f"{SERVER_NAME} not registered in {target}"


def check_client_hooks(
    client: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    if client == CLIENT_ANTIGRAVITY:
        return check_antigravity_hooks(environ=environ)
    if client == CLIENT_GEMINI:
        return check_gemini_hooks(environ=environ)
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
) -> tuple[bool, str]:
    target = path or resolve_paths(environ).gemini_md
    if not target.exists():
        return False, f"{target} missing"
    content = target.read_text(encoding="utf-8")
    if SECTION_MARKER not in content:
        return False, f"TokenPak section missing from {target}"
    return True, f"{target} ({len(content)} bytes)"


def check_proxy_health(*, environ: Mapping[str, str] | None = None) -> tuple[bool | str, str]:
    url = _endpoint.proxy_base_url(environ)
    if _local_proxy_is_healthy(environ):
        return True, f"healthy at {url}"
    return _WARN, f"offline at {url} (run `tokenpak start` for proxy routing & telemetry)"


def check_mcp_import() -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import tokenpak.companion.mcp.server"],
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
            [sys.executable, "-m", "tokenpak.companion.mcp.server"],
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
        except json.JSONDecodeError:
            continue
        result = msg.get("result")
        if isinstance(result, dict):
            server_info = result.get("serverInfo", {})
            name = server_info.get("name", "") if isinstance(server_info, dict) else ""
            return True, f"MCP initialize OK (server={name or 'unnamed'})"
    return False, "no JSON-RPC response from MCP server"


def run(
    *,
    client: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Run diagnostics for the selected/detected client(s) and print a report."""
    try:
        targets = resolve_target_clients(client, environ=environ, include_config_only=True)
    except ValueError as exc:
        print(f"tokenpak gemini doctor: {exc}", file=sys.stderr)
        return 2

    if not targets:
        # Neither client detected yet — inspect both so the output clearly shows what is absent.
        targets = list(AUTO_PRIORITY)

    paths = resolve_paths(environ)
    print("tokenpak gemini doctor:")
    print(f"  clients: {', '.join(CLIENT_LABELS[c] for c in targets)}")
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


def _parse_client_arg(argv: list[str]) -> str | None:
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--client" and idx + 1 < len(argv):
            return argv[idx + 1]
        if tok.startswith("--client="):
            return tok.split("=", 1)[1]
        idx += 1
    return None


def main(argv: list[str] | None = None, *, client: str | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    selected = _parse_client_arg(args) or client
    return run(client=selected)


if __name__ == "__main__":
    raise SystemExit(main())
