"""config command — show and set TOKENPAK_* environment variables and persistent config."""

from __future__ import annotations

import difflib
import math
import os
import sys
from collections.abc import Iterator
from contextlib import suppress
from typing import Any, Optional, cast

from tokenpak import _paths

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

#: Settings that a running proxy reads again for each use.
_SWITCHES = (
    "stats_footer",
    "debug",
    "metrics.enabled",
    "session_forecast_injection.enabled",
)


def _guard_settings() -> Iterator[tuple[str, object]]:
    """Each setting of the Spend Guard, with its default value."""
    from dataclasses import asdict

    from tokenpak.proxy.spend_guard.policy import _KNOWN_SPEND_GUARD_KEYS, SpendGuardConfig

    defaults = asdict(SpendGuardConfig())
    defaults["default_dollar_cap"] = 0.0  # None: no limit.
    for section in ("spend_guard", "tip_spend_guard"):
        for name in _KNOWN_SPEND_GUARD_KEYS & defaults.keys():
            yield f"{section}.{name}", defaults[name]
            if name.startswith("rolling_caps_"):
                yield f"{section}.{_nested(name)}", defaults[name]


def _nested(name: str) -> str:
    """The other spelling of a flat rolling limit, ``rolling_caps.per_agent.…``."""
    name = name.replace("rolling_caps_", "rolling_caps.", 1)
    return name.replace(".per_agent_", ".per_agent.").replace(".per_fleet_", ".per_fleet.")


def _key_in_file(key: str) -> str:
    """Where to write this guard setting: the place that is in effect.

    The file can have more than one spelling, and it can have both sections. A
    second block ``rolling_caps`` would take the place of the first one, so a new
    setting goes to the section that the file has.
    """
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
    for spelling in (_nested(flat), flat):
        for alias in present:
            if _deep_get(data, f"{alias}.{spelling}") is None:
                continue
            # The switch and the window count only in the last block.
            if spelling == flat or alias == blocks[0] or ".per_" in spelling:
                return f"{alias}.{spelling}"
    if name.startswith("rolling_caps.") and blocks:
        return f"{blocks[0]}.{name}"
    return key if section in present or not present else f"{next(iter(present))}.{name}"


def known_settings() -> dict[str, object]:
    """Each setting that TokenPak reads, with its default value."""
    import yaml

    from tokenpak.core.config_loader import default_settings, generate_default_yaml

    def leaves(data: dict[str, Any], at: str = "") -> Iterator[tuple[str, object]]:
        for key, value in data.items():
            if isinstance(value, dict):
                yield from leaves(value, f"{at}{key}.")
            else:
                yield f"{at}{key}", value

    known: dict[str, object] = dict.fromkeys(_SWITCHES, False)
    known.update(default_settings())
    known.update(leaves(yaml.safe_load(generate_default_yaml())))
    known.update({"profile": "balanced", "reroute.mode": "advise", "reroute.enabled": True})
    known["capsule_builder.enabled"] = False
    known.update(_guard_settings())
    del known["listen_address"]  # Only the variable TOKENPAK_BIND_ADDRESS.
    return known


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
    return get_all().get(key)


def run_set(key: str, value: str) -> int:
    """Write one setting to the configuration file. Returns the exit code."""
    from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_OK, EXIT_USAGE
    from tokenpak.core.config import _config_json_path, _read
    from tokenpak.core.config_loader import (
        ConfigDict,
        save_setting,
        with_guard_settings,
        without_file,
    )
    from tokenpak.core.runtime._proxy_port import checked_port

    def check(data: ConfigDict) -> None:
        # The guard refuses all requests when its settings do not fit together.
        guard_config(with_guard_settings(data, _read(_config_json_path())))

    try:
        with without_file():
            from tokenpak.proxy.config import _PROFILE_PRESETS
            from tokenpak.proxy.spend_guard.policy import load_config as guard_config

            known = known_settings()
    except ValueError as exc:  # A variable.
        print(f"✖ Not changed. {exc}", file=sys.stderr)
        return EXIT_FAILURE
    if key == "listen_address":
        print("✖ Set the variable TOKENPAK_BIND_ADDRESS for the address.", file=sys.stderr)
        return EXIT_USAGE
    if key not in known:
        close = difflib.get_close_matches(key, known, 3)
        hint = f" Similar: {', '.join(close)}." if close else ""
        print(f"✖ No setting has the name '{key}'.{hint}", file=sys.stderr)
        print("  All settings: tokenpak config show", file=sys.stderr)
        return EXIT_USAGE
    key = _key_in_file(key)
    try:
        parsed = _value(key, value, known[key])
        if key == "port":
            checked_port(parsed, key)
        if "spend_guard." in key and isinstance(parsed, (int, float)) and parsed < 0:
            raise ValueError(f"{key} must be 0 or more.")
        if key == "profile" and parsed not in _PROFILE_PRESETS:
            raise ValueError(f"profile must be one of: {', '.join(_PROFILE_PRESETS)}.")
        path = save_setting(key, parsed, check)
    except (OSError, TypeError, ValueError) as exc:
        print(f"✖ Not changed. {exc}", file=sys.stderr)
        return EXIT_FAILURE

    print(f"✔ {key} = {parsed}  (saved to {path})")
    with suppress(ValueError):  # Another wrong value in the file.
        used = _in_effect(key)
        if used not in (None, parsed):
            print(f"⚠ In effect is {key} = {used}.", file=sys.stderr)
            print("  A variable of this shell or another limit changes it.", file=sys.stderr)
    if key == "metrics.enabled" and parsed:
        print("  Anonymous metrics: token counts, model, compression ratio, latency only.")
        print("  No prompt/response content is ever collected.")
    if key not in _SWITCHES:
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
        """Validate a TokenPak config file against the schema."""
        import sys

        from tokenpak.cli.cli_validate_config import format_errors, validate_config_file

        if config_file is None:
            config_file = str(_paths.write_home() / "config.yaml")

        is_valid, errors = validate_config_file(config_file)

        if is_valid:
            print(f"✓ Config is valid: {config_file}")
            sys.exit(0)
        else:
            print(format_errors(errors, config_file))
            sys.exit(1)

    # Keep bare `tokenpak config` (no subcommand) as an alias for show
    @config_cmd.result_callback()
    def _default(*args: Any, **kwargs: Any) -> None:
        pass

except ImportError:
    pass
