"""config command — show and set TOKENPAK_* environment variables and persistent config."""

from __future__ import annotations

import difflib
import os
import sys
from collections.abc import Iterator
from typing import Any, Optional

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
    "capsule_builder.enabled",
    "session_forecast_injection.enabled",
)


def known_settings() -> dict[str, object]:
    """Each setting that TokenPak reads, with its default value."""
    import yaml

    from tokenpak.core.config_loader import generate_default_yaml, get_all

    def leaves(data: dict[str, Any], at: str = "") -> Iterator[tuple[str, object]]:
        for key, value in data.items():
            if isinstance(value, dict):
                yield from leaves(value, f"{at}{key}.")
            else:
                yield f"{at}{key}", value

    known: dict[str, object] = dict.fromkeys(_SWITCHES, False)
    known.update(get_all())
    known.update(leaves(yaml.safe_load(generate_default_yaml())))
    known.update({"profile": "balanced", "reroute.mode": "advise", "reroute.enabled": True})
    return known


def _value(key: str, raw: str, default: object) -> object:
    """*raw* with the type of *default*."""
    import yaml

    if isinstance(default, bool):
        if raw.lower() in ("1", "true", "on", "yes"):
            return True
        if raw.lower() in ("0", "false", "off", "no"):
            return False
        raise ValueError(f"{key} must be true or false.")
    if isinstance(default, str) or default is None:
        return raw
    try:
        value: object = yaml.safe_load(raw)
    except yaml.YAMLError:
        value = None
    if isinstance(default, float) and type(value) is int:
        return value
    if type(value) is not type(default):
        kind = {int: "a whole number", float: "a number", list: "a list: [a, b]"}
        raise ValueError(f"{key} must be {kind.get(type(default), type(default).__name__)}.")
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


def run_set(key: str, value: str) -> int:
    """Write one setting to the configuration file. Returns the exit code."""
    from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_OK, EXIT_USAGE
    from tokenpak.core.config_loader import save_setting
    from tokenpak.core.runtime._proxy_port import checked_port
    from tokenpak.proxy.config import _PROFILE_PRESETS
    from tokenpak.proxy.spend_guard.policy import load_config as guard_config

    known = known_settings()
    guard = key.split(".")[0] in ("spend_guard", "tip_spend_guard")
    if key not in known and not (guard and "." in key):
        close = difflib.get_close_matches(key, known, 3)
        hint = f" Similar: {', '.join(close)}." if close else ""
        print(f"✖ No setting has the name '{key}'.{hint}", file=sys.stderr)
        print("  All settings: tokenpak config show", file=sys.stderr)
        return EXIT_USAGE
    try:
        if key not in known:
            import yaml

            parsed = yaml.safe_load(value)
        else:
            parsed = _value(key, value, known[key])
        if key == "port":
            checked_port(parsed, key)
        if key == "profile" and parsed not in _PROFILE_PRESETS:
            raise ValueError(f"profile must be one of: {', '.join(_PROFILE_PRESETS)}.")
        # The guard refuses all requests when its settings are wrong.
        path = save_setting(key, parsed, check=guard_config)
    except (OSError, TypeError, ValueError) as exc:
        print(f"✖ Not changed. {exc}", file=sys.stderr)
        return EXIT_FAILURE

    print(f"✔ {key} = {parsed}  (saved to {path})")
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
