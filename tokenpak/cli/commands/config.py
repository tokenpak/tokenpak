"""config command — show and set TOKENPAK_* environment variables and persistent config."""

from __future__ import annotations

import math
import os
import sys
from contextlib import suppress
from typing import Any, Optional, cast

TOKENPAK_VARS = [
    ("TOKENPAK_PORT", "Proxy listen port"),
    ("TOKENPAK_MODE", "Compilation mode (strict|hybrid|aggressive)"),
    ("TOKENPAK_COMPACT", "Compatibility flag (no default HTTP effect)"),
    ("TOKENPAK_COMPACT_THRESHOLD_TOKENS", "Explicit compact helper threshold (tokens)"),
    ("TOKENPAK_COMPACT_MAX_CHARS", "Explicit compact helper max text chars"),
    ("TOKENPAK_COMPACT_CACHE_SIZE", "Explicit compact helper cache size"),
    ("TOKENPAK_DB", "Monitor DB path"),
    ("TOKENPAK_VAULT_INDEX", "Vault index path"),
    ("TOKENPAK_INJECT_BUDGET", "Max vault inject tokens"),
    ("TOKENPAK_INJECT_TOP_K", "Max vault blocks to inject"),
    ("TOKENPAK_PROXY_URL", "Proxy URL override"),
    ("TOKENPAK_STATS_FOOTER", "Stats footer after each request (0|1)"),
]


def _key_in_file(key: str) -> str:
    """Where to write this guard setting: the place that is in effect.

    The file can have more than one spelling, and it can have both sections. A
    second block ``rolling_caps`` would take the place of the first one, so a new
    setting goes to the section that the file has.
    """
    from tokenpak.config.check import nested
    from tokenpak.core.config_loader import GUARD_SECTIONS, _deep_get, config_read_path, read_file

    section, _, name = key.partition(".")
    if section not in GUARD_SECTIONS:
        return key
    flat = name.replace(".", "_")
    try:
        data = read_file(config_read_path())
    except (OSError, ValueError):
        return key
    found = {alias: data.get(alias) for alias in reversed(GUARD_SECTIONS)}
    present = {alias: part for alias, part in found.items() if part and isinstance(part, dict)}
    blocks = [alias for alias, part in present.items() if "rolling_caps" in part]
    for spelling in (nested(flat), flat):
        for alias in present:
            if _deep_get(data, f"{alias}.{spelling}") is None:
                continue
            # The switch and the window count only in the last block.
            if spelling == flat or alias == blocks[0] or ".per_" in spelling:
                return f"{alias}.{spelling}"
    if name.startswith("rolling_caps.") and blocks:
        return f"{blocks[0]}.{name}"
    return key if section in present or not present else f"{next(iter(present))}.{name}"


def _value(key: str, raw: str, default: object) -> object:
    """*raw* with the type of *default*."""
    from tokenpak.core.config_loader import _parse

    if isinstance(default, bool):
        if raw.lower() in ("1", "true", "on", "yes"):
            return True
        if raw.lower() in ("0", "false", "off", "no"):
            return False
        raise ValueError(f"{key} must be true or false.")
    if isinstance(default, str) or default is None:
        return raw
    if isinstance(default, (int, float)):
        # Not YAML: there 010 is 8, 1:30 is 90 and 1e6 is a text.
        try:
            number = float(raw)
        except ValueError:
            number = math.nan
        with suppress(ValueError):
            if abs(number) < 2**63:
                return int(raw)
        if isinstance(default, float) and math.isfinite(number):
            return number
        kind = "a number" if isinstance(default, float) else "a whole number"
        raise ValueError(f"{key} must be {kind}.")
    try:
        value = _parse(raw)
    except ValueError:
        value = None
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list: [a, b].")
    return value


def run(verbose: bool = False) -> None:
    """Print TOKENPAK_* environment configuration."""
    from tokenpak.core.config import get_config
    from tokenpak.core.config_loader import config_read_path

    SEP = "────────────────────────"
    print(f"TOKENPAK  |  Configuration\n{SEP}\n")

    cfg = get_config()

    for var, label in TOKENPAK_VARS:
        val = os.environ.get(var, "○ not set")
        print(f"  {label:<40}  {var}={val}")

    print(f"\n{SEP}")
    print(f"  Persistent config ({config_read_path()}):")
    if cfg:
        for k, v in cfg.items():
            print(f"    {k} = {v}")
    else:
        print("    (empty)")


def _in_effect(key: str) -> object:
    """The value of this setting for a program from this shell, or ``None``."""
    from dataclasses import asdict

    from tokenpak.core.config_loader import GUARD_SECTIONS, get_all
    from tokenpak.proxy.spend_guard.policy import load_config as guard_config

    section, _, name = key.partition(".")
    if section in GUARD_SECTIONS:
        return cast(object, asdict(guard_config())[name.replace(".", "_")])
    if key in ("features.sdk_tool_ordering", "sdk.tool_ordering"):
        from tokenpak.proxy._sdk_transforms import configured as _sdk_configured

        eff = _sdk_configured("tokenpak").tool_ordering
        return "legacy" if eff is None else eff
    if key in ("features.sdk_cache_markers", "sdk.cache_markers"):
        from tokenpak.proxy._sdk_transforms import configured as _sdk_configured

        eff = _sdk_configured("tokenpak").cache_markers
        return "legacy" if eff is None else eff
    return get_all().get(key)


def run_set(key: str, value: str) -> int:
    """Write one setting to the configuration file. Returns the exit code."""
    from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_OK, EXIT_USAGE
    from tokenpak.config.check import (
        LIVE_SWITCHES,
        UNUSED,
        check_settings,
        known_settings,
        similar,
    )
    from tokenpak.core.config import _config_json_path, _read
    from tokenpak.core.config_loader import (
        GUARD_SECTIONS,
        ConfigDict,
        save_setting,
        with_guard_settings,
    )

    def check(data: ConfigDict) -> None:
        # The guard uses the settings of both files.
        both = with_guard_settings(data, _read(_config_json_path()))
        for problem in (*check_settings(data), *check_settings(both)):
            # The other problems of the file do not stop this change.
            section = key.partition(".")[0]
            mine = problem.name == key or (
                problem.name in GUARD_SECTIONS and section in GUARD_SECTIONS
            )
            if problem.error and mine:
                raise ValueError(str(problem))

    try:
        known = known_settings()
    except ValueError as exc:  # A variable.
        print(f"✖ Not changed. {exc}.", file=sys.stderr)
        return EXIT_FAILURE
    if key == "listen_address":
        print("✖ Set the variable TOKENPAK_BIND_ADDRESS for the address.", file=sys.stderr)
        return EXIT_USAGE
    if key not in known:
        print(f"✖ No setting has the name '{key}'.{similar(key, known)}", file=sys.stderr)
        print("  All settings: tokenpak config show", file=sys.stderr)
        return EXIT_USAGE
    key = _key_in_file(key)
    try:
        parsed = _value(key, value, known[key])
        path = save_setting(key, parsed, check)
    except (OSError, TypeError, ValueError) as exc:
        print(f"✖ Not changed. {exc}", file=sys.stderr)
        return EXIT_FAILURE

    print(f"✔ {key} = {parsed}  (saved to {path})")
    with suppress(OverflowError, ValueError):  # Another wrong value in the file.
        used = _in_effect(key)
        if used not in (None, parsed):
            print(f"⚠ In effect is {key} = {used}.", file=sys.stderr)
            print("  A variable of this shell or another limit changes it.", file=sys.stderr)
        if key.startswith(GUARD_SECTIONS):
            from tokenpak.proxy.tokenpak_guard.policy import load_config, low_hard_stops

            for name, text in low_hard_stops(load_config()):
                if key.rpartition(".")[2] in name:  # The hard stop or its hold.
                    print(f"⚠ {name}: {text}", file=sys.stderr)
    if key == "metrics.enabled" and parsed:
        print("  Anonymous metrics: token counts, model, compression ratio, latency only.")
        print("  No prompt/response content is ever collected.")
    if key in UNUSED:
        hint = f" ({UNUSED[key]})" if UNUSED[key] else ""
        print(f"⚠ This version does not use {key}{hint}.", file=sys.stderr)
    elif key not in LIVE_SWITCHES:
        print("  Restart the proxy to use it: tokenpak restart")
    return EXIT_OK


try:
    import click

    @click.group("config")
    def config_cmd() -> None:
        """Show or set TOKENPAK_* configuration."""
        pass

    @config_cmd.command("show")
    @click.option("--verbose", "-v", is_flag=True)
    def config_show_cmd(verbose: bool) -> None:
        """Show TOKENPAK_* environment configuration."""
        run(verbose=verbose)

    @config_cmd.command("set")
    @click.argument("key")
    @click.argument("value")
    def config_set_cmd(key: str, value: str) -> None:
        """Set a persistent config value. Example: tokenpak config set stats_footer true"""
        sys.exit(run_set(key, value))

    @config_cmd.command("validate")
    @click.argument("config_file", required=False, default=None)
    def config_validate_cmd(config_file: Optional[str]) -> None:
        """Check the configuration file in effect, or CONFIG_FILE."""
        from pathlib import Path

        from tokenpak.cli.commands.validate_config import report
        from tokenpak.core.config_loader import config_read_path

        sys.exit(report(Path(config_file) if config_file else config_read_path()))

    # Keep bare `tokenpak config` (no subcommand) as an alias for show
    @config_cmd.result_callback()
    def _default(*args: Any, **kwargs: Any) -> None:
        pass

except ImportError:
    pass
