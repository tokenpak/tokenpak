"""TokenPak switches that work without a restart of the proxy, stored in ``config.yaml``.

This module handles a small set of runtime-mutable toggles (stats_footer, debug,
metrics.enabled). These can be changed without restarting the proxy. It also reads
capsule_builder.enabled, which a running proxy reads only once.

Precedence order (highest wins):
  1. Environment variable (TOKENPAK_STATS_FOOTER, TOKENPAK_DEBUG, etc.)
  2. The configuration file (config.yaml), which ``config_loader`` finds
  3. A config.json of an older version, for a switch that config.yaml does not have
  4. Defaults (False for all toggles)

Each read looks at the file again, so a running proxy sees a change. All other
settings are in ``config_loader``, which reads the file once for each process.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _config_json_path() -> Path:
    """Resolve the active config.json path (fresh, at call time).

    <resolved-home>/config.json when present → <legacy-home>/config.json when
    present (drift-respect — reads and writes stay with the existing file) →
    <resolved-home>/config.json for new files. Never moves files across homes.
    """
    try:
        from tokenpak import _paths
    except Exception:
        return _paths.write_home() / "config.json"
    resolved = _paths.home() / "config.json"
    if resolved.exists():
        return resolved
    legacy = _paths.legacy_home() / "config.json"
    if legacy != resolved and legacy.exists():
        return legacy
    return resolved


def __getattr__(name: str) -> Any:
    # Back-compat (PEP 562): CONFIG_PATH stays importable but resolves freshly
    # per access through the canonical home resolver.
    if name == "CONFIG_PATH":
        return _config_json_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Keys that map to env var overrides (env takes priority)
_ENV_OVERRIDES: dict[str, str] = {
    "stats_footer": "TOKENPAK_STATS_FOOTER",
    "metrics.enabled": "TOKENPAK_METRICS_ENABLED",
    "debug": "TOKENPAK_DEBUG",
    "capsule_builder.enabled": "TOKENPAK_CAPSULE_BUILDER",
}


#: The parsed file of each path, with the state of the file at that time.
_parsed: dict[Path, tuple[tuple[int, int], dict[str, Any]]] = {}


def _read(path: Path) -> dict[str, Any]:
    """The settings in *path*; none if the file is missing or damaged."""
    from tokenpak.core import config_loader

    try:
        info = path.stat()
        state = (info.st_mtime_ns, info.st_size)
        known = _parsed.get(path)
        if known is None or known[0] != state:
            known = _parsed[path] = (state, config_loader.read_file(path))
        return known[1]
    except Exception:
        return {}


def _load() -> dict[str, Any]:
    """The settings of config.yaml, and those that only an older config.json has."""
    from tokenpak.core.config_loader import _deep_get, config_read_path

    data = _read(config_read_path())
    older = _read(_config_json_path())
    # The older file has `a.b` as one name.
    return {**{k: v for k, v in older.items() if _deep_get(data, k) is None}, **data}


def _switch(name: str) -> bool:
    """A switch of the configuration file: ``a.b`` as one name, or ``b`` in ``a``."""
    from tokenpak.core.config_loader import _bool_env, _deep_get

    data = _load()
    value = data[name] if name in data else _deep_get(data, name, False)
    return _bool_env(value) if isinstance(value, str) else bool(value)


def get_config() -> dict[str, Any]:
    """Return a merged view: env > config.yaml > an older config.json > defaults."""
    base = _load()
    # Env vars win
    for key, env_var in _ENV_OVERRIDES.items():
        env_val = os.environ.get(env_var)
        if env_val is not None:
            base[key] = env_val not in ("0", "false", "False", "no")
    return base


def set_config(key: str, value: Any) -> None:
    """Persist a config key to config.yaml (env vars still override at read time)."""
    from tokenpak.core.config_loader import save_setting

    save_setting(key, value)


def get_metrics_enabled() -> bool:
    """Return True if anonymous metrics reporting is opt-in enabled.

    Resolution order:
      1. TOKENPAK_METRICS_ENABLED env var (1/true → on)
      2. "metrics.enabled" in the configuration file
      3. Default: False (opt-in — disabled by default)
    """
    env_val = os.environ.get("TOKENPAK_METRICS_ENABLED")
    if env_val is not None:
        return env_val not in ("0", "false", "False", "no")
    return _switch("metrics.enabled")


def get_stats_footer_enabled() -> bool:
    """Return True if the stats footer should be printed after each request.

    Resolution order:
      1. TOKENPAK_STATS_FOOTER env var (1/true → on, 0/false → off)
      2. "stats_footer" in the configuration file
      3. Default: False (opt-in)
    """
    env_val = os.environ.get("TOKENPAK_STATS_FOOTER")
    if env_val is not None:
        return env_val not in ("0", "false", "False", "no")
    return _switch("stats_footer")


# ─────────────────────────────────────────────────────────────────────────────
# Capsule Builder
# ─────────────────────────────────────────────────────────────────────────────


def get_capsule_builder_enabled() -> bool:
    """Return True if capsule builder is enabled.

    Resolution order:
      1. TOKENPAK_CAPSULE_BUILDER env var (1/true → on, 0/false → off)
      2. "capsule_builder.enabled" in the configuration file
      3. Default: False (opt-in)
    """
    env_val = os.environ.get("TOKENPAK_CAPSULE_BUILDER")
    if env_val is not None:
        return env_val not in ("0", "false", "False", "no")
    data = _load()
    capsule_cfg = data.get("capsule_builder", {})
    if isinstance(capsule_cfg, dict):
        return bool(capsule_cfg.get("enabled", False))
    return bool(capsule_cfg)


def set_capsule_builder_enabled(enabled: bool) -> None:
    """Enable or disable capsule builder in config file."""
    set_config("capsule_builder.enabled", enabled)


def load_config() -> dict[str, Any]:
    """Return the full config dict (for direct access by other modules)."""
    return _load()


# ─────────────────────────────────────────────────────────────────────────────
# Debug Mode
# ─────────────────────────────────────────────────────────────────────────────


def get_debug_enabled() -> bool:
    """Return True if debug mode is enabled.

    Resolution order:
      1. TOKENPAK_DEBUG env var (1/true → on, 0/false → off)
      2. "debug" in the configuration file
      3. Default: False
    """
    env_val = os.environ.get("TOKENPAK_DEBUG")
    if env_val is not None:
        return env_val not in ("0", "false", "False", "no")
    return _switch("debug")


def set_debug_enabled(enabled: bool) -> None:
    """Enable or disable debug mode in config file."""
    set_config("debug", enabled)


def debug_log(message: str, **context: Any) -> None:
    """Log a debug message if debug mode is enabled.

    Context kwargs are appended as key=value pairs.
    Output goes to stderr to avoid interfering with proxy responses.
    """
    if not get_debug_enabled():
        return

    import sys
    import time

    ts = time.strftime("%H:%M:%S")
    ctx_str = " ".join(f"{k}={v}" for k, v in context.items()) if context else ""
    line = f"[DEBUG {ts}] {message}"
    if ctx_str:
        line += f" | {ctx_str}"
    # One line: a client chooses the name of the model.
    print("".join(c if c.isprintable() else " " for c in line), file=sys.stderr)
