# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home`` CLI subcommand (Beta 1).

Tester-friendly user-config surface that honors the canonical
``~/.tpk/`` boundary while preserving zero-touch fallback to the legacy
``~/.tokenpak/`` directory until ``tokenpak home migrate`` runs.

Subcommands:
    path                 Print the resolved TokenPak home + which rule
                         decided it (env/canonical/legacy).
    init                 Create the home directory + a starter
                         config.yaml (no overwrites unless --force).
    validate             Parse the config file and report any obvious
                         problems (not readable, not a valid port).
    explain              Show the main settings, their current value and
                         where it came from.
    migrate              Merge ``~/.tokenpak/`` into ``~/.tpk/``: dry run by
                         default, ``--apply`` to write, backup-first, never
                         modifies or removes the legacy home.

The Pro daemon coordination layout lives under
``<home>/pro/`` and is intentionally not touched by these commands.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def build_home_parser(sub: Any) -> None:
    """Register the ``tokenpak home`` subcommand."""
    p = sub.add_parser(
        "home",
        help="Manage tokenpak's on-disk configuration",
        description=(
            "Inspect, validate, and migrate the TokenPak home directory. "
            "All paths resolve through tokenpak._paths so subcommands "
            "honor TOKENPAK_HOME and the canonical ~/.tpk/ boundary."
        ),
    )
    csub = p.add_subparsers(dest="home_action", required=False)

    p_path = csub.add_parser("path", help="Print resolved TokenPak home")
    p_path.add_argument("--json", dest="as_json", action="store_true")
    p_path.set_defaults(func=cmd_home_path)

    p_init = csub.add_parser("init", help="Create home + starter config")
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config.yaml; the old file stays as config.yaml.bak",
    )
    p_init.set_defaults(func=cmd_home_init)

    p_validate = csub.add_parser("validate", help="Parse + lint config file")
    p_validate.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
    )
    p_validate.set_defaults(func=cmd_home_validate)

    p_explain = csub.add_parser("explain", help="List every config key + value + source")
    p_explain.add_argument("--json", dest="as_json", action="store_true")
    p_explain.set_defaults(func=cmd_home_explain)

    p_migrate = csub.add_parser(
        "migrate",
        help="Merge the legacy ~/.tokenpak/ home into ~/.tpk/ (dry run by default)",
        description=(
            "Merge TokenPak state from the legacy ~/.tokenpak/ home into the "
            "canonical ~/.tpk/ home. Prints a plan by default; --apply writes it. "
            "Databases are merged row by row, files that differ keep the canonical "
            "copy with the legacy one saved beside it as <name>.legacy, and every "
            "changed target is backed up first. The legacy home is never modified "
            "or removed. Refuses while the proxy or a companion session is in use."
        ),
    )
    from tokenpak.cli.commands import home_migrate as _home_migrate

    _home_migrate.add_arguments(p_migrate)
    p_migrate.set_defaults(func=cmd_home_migrate)

    p.set_defaults(func=lambda a: p.print_help())


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _display_text(text: str) -> str:
    """Escape lone surrogates only at the human-readable output boundary."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def cmd_home_path(args: Any) -> int:
    from tokenpak import _paths

    canonical = _paths.canonical_home()
    legacy = _paths.legacy_home()
    home = _paths.home()
    if home == canonical:
        rule = "canonical" if canonical.exists() else "default"
    elif home == legacy:
        rule = "legacy"
    else:
        rule = "env"

    payload = {
        "home": str(home),
        "rule": rule,
        "canonical_path": str(canonical),
        "canonical_present": _paths.has_canonical(),
        "legacy_path": str(legacy),
        "legacy_present": _paths.has_legacy(),
        "needs_migration": _paths.needs_migration(),
        "env_var": _paths.ENV_VAR,
    }
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(_display_text(f"TokenPak home : {home}"))
    print(_display_text(f"Resolved by   : {rule}"))
    print(_display_text(f"Canonical     : {canonical}  (present: {_paths.has_canonical()})"))
    print(_display_text(f"Legacy        : {legacy}  (present: {_paths.has_legacy()})"))
    if _paths.needs_migration():
        print()
        print("⚠️  Legacy ~/.tokenpak/ is in use.")
        print("   Run `tokenpak home migrate` to move to the canonical ~/.tpk/.")
    return 0


def _is_dangling_link(path: Path) -> bool:
    try:
        # readlink recognizes both symbolic links and Windows junctions.
        path.readlink()
    except OSError:
        return False
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        # An inaccessible target is not evidence of a missing target.
        return False
    return False


def cmd_home_init(args: Any) -> int:
    from tokenpak import _paths

    try:
        _paths.ensure_home()
    except FileExistsError as exc:
        canonical = _paths.canonical_home()
        if exc.filename != str(canonical) or not _is_dangling_link(canonical):
            raise
        print(f"Cannot initialize TokenPak home at {canonical}: dangling link.", file=sys.stderr)
        return 1
    from tokenpak.core.config_loader import write_default_config

    cfg_path, created = write_default_config(force=getattr(args, "force", False))
    if not created:
        print(f"ℹ️  Config already exists at {cfg_path} (use --force to overwrite)")
        return 0
    print(f"✅ Wrote starter config → {cfg_path}")
    print()
    print("Next steps:")
    print("  • tokenpak home explain  — see the main settings")
    print("  • tokenpak doctor          — verify the install")
    return 0


def cmd_home_validate(args: Any) -> int:
    from tokenpak.config.check import check_file
    from tokenpak.core.config_loader import config_read_path

    cfg_path = config_read_path()
    issues: list[str] = []
    warnings: list[str] = []
    if not cfg_path.exists():
        issues.append(f"missing config: {cfg_path}")
    else:
        try:
            for problem in check_file(cfg_path):
                (issues if problem.error else warnings).append(str(problem))
        except OSError as exc:
            issues.append(str(exc))
        except ValueError as exc:
            issues.append(f"cannot parse config: {exc}")

    payload = {
        "config_path": str(cfg_path),
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
    }
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if not issues else 1
    for warning in warnings:
        print(f"⚠ {warning}", file=sys.stderr)
    if not issues:
        print(f"✅ {cfg_path} OK")
        return 0
    print(f"✗ {cfg_path}", file=sys.stderr)
    for i in issues:
        print(f"   - {i}", file=sys.stderr)
    return 1


def cmd_home_explain(args: Any) -> int:
    """Show where the main settings come from: environment, file or default."""
    import os

    from tokenpak import _paths
    from tokenpak.core.config_loader import _deep_get, config_read_path, read_file
    from tokenpak.core.runtime._proxy_port import selected_port

    cfg_path = config_read_path()
    try:
        file_cfg = read_file(cfg_path)
    except (OSError, ValueError):
        file_cfg = {}

    def setting(name: str, env: str, default: str) -> tuple[Any, str]:
        if os.environ.get(env, "").strip():
            return os.environ[env], env
        value = _deep_get(file_cfg, name)
        return (default, "default") if value is None else (value, cfg_path.name)

    proxy_port = setting("proxy.port", "TOKENPAK_PORT", "")
    port_source = setting("port", "TOKENPAK_PORT", "")[1]
    keys: dict[str, tuple[Any, str]] = {
        "home": (str(_paths.home()), "tokenpak._paths.home()"),
        "port": (
            selected_port(strict=False),
            proxy_port[1] if port_source == "default" else port_source,
        ),
        "profile": setting("profile", "TOKENPAK_PROFILE", "balanced"),
        "vault.index_path": setting(
            "vault.index_path", "TOKENPAK_VAULT_INDEX", str(Path.home() / "vault" / ".tokenpak")
        ),
    }

    if getattr(args, "as_json", False):
        print(
            json.dumps(
                {k: {"value": v, "source": s} for k, (v, s) in keys.items()},
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    print(_display_text(f"Config file : {cfg_path}"))
    print("─" * 60)
    for k, (v, s) in keys.items():
        print(_display_text(f"  {k:18s} = {v!r:30s}   ({s})"))
    print("\nAll settings: tokenpak config show")
    return 0


def cmd_home_migrate(args: Any) -> int:
    """Merge ``~/.tokenpak/`` into ``~/.tpk/`` (see :mod:`home_migrate`)."""
    from tokenpak.cli.commands import home_migrate

    return home_migrate.run(args)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


__all__ = [
    "build_home_parser",
    "cmd_home_path",
    "cmd_home_init",
    "cmd_home_validate",
    "cmd_home_explain",
    "cmd_home_migrate",
]
