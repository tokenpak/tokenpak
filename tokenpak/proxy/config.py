"""
TokenPak proxy configuration — env vars, feature flags, constants, profiles, upstream routes.

Extracted from tokenpak/runtime/proxy.py (L1-607 extraction, phase 1a).
"""

__all__ = (
    "ACTIVE_PROFILE",
    "ADAPTER_REGISTRY",
    "BUDGET_ALERT_THRESHOLD_PCT",
    "BUDGET_CONTROLLER_ENABLED",
    "BUDGET_DAILY_LIMIT_USD",
    "BUDGET_TOTAL_TOKENS",
    "CACHE_REGISTRY_ENABLED",
    "CAPSULE_HOT_WINDOW",
    "CAPSULE_MIN_CHARS",
    "CHAT_FOOTER_ENABLED",
    "COMPACT_CACHE_SIZE",
    "COMPACT_MAX_CHARS",
    "COMPACT_MAX_TOKENS",
    "COMPACT_THRESHOLD_TOKENS",
    "COMPILATION_MODE",
    "COMPRESSION_DICT_ENABLED",
    "CUSTOM_PROVIDERS",
    "DASHBOARD_AUTH_ENABLED",
    "ENABLE_CAPSULE_BUILDER",
    "ENABLE_COMPACTION",
    "ERROR_NORMALIZER_ENABLED",
    "FAILURE_MEMORY_ENABLED",
    "FIDELITY_TIERS_ENABLED",
    "HTTP100_KEEPALIVE_ENABLED",
    "INJECT_BUDGET",
    "INJECT_MIN_PROMPT",
    "INJECT_MIN_SCORE",
    "INJECT_SKIP_MODELS",
    "INJECT_TOP_K",
    "LISTEN_ADDRESS",
    "MAX_COMPRESSION_TIME_MS",
    "MONITOR_DB",
    "MUTATION_AUDIT_TTL_DAYS",
    "PRECONDITION_GATES_ENABLED",
    "PREFIX_REGISTRY_ENABLED",
    "PROVIDER_DISPLAY",
    "PROXY_AUTH_KEY",
    "PROXY_PORT",
    "ProxyConfig",
    "QUERY_EXPANSION_ENABLED",
    "QUERY_REWRITER_ENABLED",
    "REQUEST_LOGGER_ENABLED",
    "RETRIEVAL_BACKEND",
    "RETRIEVAL_TIMEOUT_MS",
    "RETRIEVAL_WATCHDOG_ENABLED",
    "ROUTER_ENABLED",
    "SALIENCE_ROUTER_ENABLED",
    "SEMANTIC_CACHE_ENABLED",
    "SESSION_CAPSULES_ENABLED",
    "SHADOW_ENABLED",
    "SKELETON_ENABLED",
    "SPEND_GUARD_AUDIT_DB_PATH",
    "SPEND_GUARD_BLOCK_COST_USD",
    "SPEND_GUARD_BLOCK_TOKENS",
    "SPEND_GUARD_DEFAULT_BASIS",
    "SPEND_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT",
    "SPEND_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT",
    "SPEND_GUARD_ENABLED",
    "SPEND_GUARD_HARD_BLOCK_COST_USD",
    "SPEND_GUARD_HARD_BLOCK_TOKENS",
    "SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT",
    "SPEND_GUARD_PENDING_TTL_SECONDS",
    "SPEND_GUARD_SESSION_BLOCK_COST_USD",
    "SPEND_GUARD_SESSION_WINDOW_SECONDS",
    "SPEND_GUARD_WARN_COST_USD",
    "SPEND_GUARD_WARN_TOKENS",
    "TOKENPAK_GUARD_AUDIT_DB_PATH",
    "TOKENPAK_GUARD_BLOCK_COST_USD",
    "TOKENPAK_GUARD_BLOCK_TOKENS",
    "TOKENPAK_GUARD_DEFAULT_BASIS",
    "TOKENPAK_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT",
    "TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT",
    "TOKENPAK_GUARD_ENABLED",
    "TOKENPAK_GUARD_HARD_BLOCK_COST_USD",
    "TOKENPAK_GUARD_HARD_BLOCK_TOKENS",
    "TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT",
    "TOKENPAK_GUARD_PENDING_TTL_SECONDS",
    "TOKENPAK_GUARD_SESSION_BLOCK_COST_USD",
    "TOKENPAK_GUARD_SESSION_WINDOW_SECONDS",
    "TOKENPAK_GUARD_WARN_COST_USD",
    "TOKENPAK_GUARD_WARN_TOKENS",
    "STABILITY_SCORER_ENABLED",
    "STABLE_CACHE_CONTROL_AUTO",
    "TERM_RESOLVER_ENABLED",
    "TERM_RESOLVER_MAX_BYTES",
    "TERM_RESOLVER_TOP_K",
    "TRACE_ENABLED",
    "UPSTREAM_ROUTES",
    "UPSTREAM_TIMEOUT",
    "VALIDATION_GATE_BUDGET_CAP",
    "VALIDATION_GATE_ENABLED",
    "VALIDATION_GATE_SOFT",
    "VAULT_AUTO_REINDEX_INTERVAL",
    "VAULT_CACHE_MAX_BYTES",
    "VAULT_CACHE_PRELOAD",
    "VAULT_INDEX_PATH",
    "VAULT_INDEX_RELOAD_INTERVAL",
    "VAULT_SYNC_INTERVAL",
    "WS_MAX_CONNECTIONS",
    "WS_PORT",
    "build_custom_adapters",
    "build_default_registry",
    "detect_inactive_gateway_mirrors",
    "env_provider_upstream_overrides",
    "get_pool_manager",
    "get_provider_display_list",
    "load_custom_providers",
    "skeleton_active",
    "skeleton_available",
)

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, TypeVar, cast

import urllib3

from tokenpak import _paths
from tokenpak.core.runtime._proxy_port import selected_port
from tokenpak.core.validation_gate import _configured_validation_gate_cap
from tokenpak.proxy.adapters import build_default_registry

if TYPE_CHECKING:
    from tokenpak.cache.semantic_cache import SemanticCache

    # Supplied at runtime by this module's ``__getattr__`` so resolution — which
    # creates the home directory — happens on first use rather than at import.
    MONITOR_DB: str

_ConfigValue = TypeVar("_ConfigValue")
_loaded_cfg: Optional[Callable[..., object]]

# ---------------------------------------------------------------------------
# Config — reads ~/.tokenpak/config.yaml with env var overrides
# ---------------------------------------------------------------------------
try:
    import logging as _logging

    from tokenpak.core.config_loader import get as _config_get

    _loaded_cfg = _config_get
    _logging.getLogger("tokenpak.proxy.config").info(
        "Config: ~/.tokenpak/config.yaml (env vars override)"
    )
except ImportError:
    # Fallback: env-only mode (no config_loader available)
    _loaded_cfg = None

    import logging as _logging

    _logging.getLogger("tokenpak.proxy.config").info(
        "Config: env vars only (config_loader not available)"
    )


def _coerce(value: str, converter: Optional[Callable[[str], _ConfigValue]]) -> _ConfigValue:
    """Convert a raw string setting to its declared type."""
    if converter is bool:
        return cast(_ConfigValue, value.strip().lower() in ("1", "true", "yes", "on"))
    return converter(value) if converter else cast(_ConfigValue, value)


def _cfg(
    key: str,
    default: _ConfigValue,
    env_var: Optional[str] = None,
    converter: Optional[Callable[[str], _ConfigValue]] = None,
) -> _ConfigValue:
    """Read one typed setting through the full loader or env-only fallback.

    Precedence, highest first: the environment (the variable of the setting,
    then the profile in ``TOKENPAK_PROFILE``), the config file (the setting,
    then its ``profile``), hardcoded default. The profile contributes a
    *default*, which is why it is folded in here rather than written into
    ``os.environ`` — see ``_profile_default``.
    """
    default = _profile_default(env_var, default, converter)
    if _profile_goes_before_file(env_var):
        return default
    if _loaded_cfg is not None:
        return cast(_ConfigValue, _loaded_cfg(key, default, env_var, converter))
    if env_var:
        value = os.environ.get(env_var)
        if value is not None:
            return _coerce(value, converter)
    return default


# ---------------------------------------------------------------------------
# Named Workflow Profiles — TOKENPAK_PROFILE, or the profile that
# `tokenpak setup` saved, sets sensible flag bundles.
# Profile is a floor: explicit env vars always win, and a setting in the
# config file wins over the profile that is in the same file.
#
# The TOKENPAK_COMPACT_THRESHOLD_TOKENS entries below are retained for callers
# that explicitly invoke tokenpak.compression.pipeline.compact_request_body.
# Selecting a profile does not activate body compaction in the default HTTP
# proxy path.
# ---------------------------------------------------------------------------
_PROFILE_PRESETS: dict[str, dict[str, str]] = {
    "safe": {
        # Safe profile uses TOKENPAK_MODE=safe (Phase 2 Mode B).
        # Stable cache control fires unconditionally; no body compression.
        "TOKENPAK_MODE": "safe",
        "TOKENPAK_STABLE_CACHE_CONTROL_AUTO": "true",
        "TOKENPAK_COMPACT_THRESHOLD_TOKENS": "8000",
        "TOKENPAK_SKELETON_ENABLED": "false",
        "TOKENPAK_CAPSULE_BUILDER": "false",
        "TOKENPAK_SHADOW_ENABLED": "true",
        "TOKENPAK_BUDGET_CONTROLLER": "true",
        "TOKENPAK_TRACE": "true",
    },
    "balanced": {
        "TOKENPAK_MODE": "hybrid",
        "TOKENPAK_COMPACT_THRESHOLD_TOKENS": "1500",  # Flipped 2026-04-13
        "TOKENPAK_SKELETON_ENABLED": "true",
        "TOKENPAK_CAPSULE_BUILDER": "false",
        "TOKENPAK_SHADOW_ENABLED": "true",
        "TOKENPAK_BUDGET_CONTROLLER": "true",
        "TOKENPAK_TRACE": "true",
    },
    "aggressive": {
        "TOKENPAK_MODE": "aggressive",
        "TOKENPAK_COMPACT_THRESHOLD_TOKENS": "2000",
        "TOKENPAK_SKELETON_ENABLED": "true",
        "TOKENPAK_CAPSULE_BUILDER": "1",
        "TOKENPAK_SHADOW_ENABLED": "true",
        "TOKENPAK_BUDGET_CONTROLLER": "true",
        "TOKENPAK_TRACE": "true",
    },
    "agentic": {
        "TOKENPAK_MODE": "hybrid",
        "TOKENPAK_COMPACT_THRESHOLD_TOKENS": "3000",
        "TOKENPAK_SKELETON_ENABLED": "true",
        "TOKENPAK_CAPSULE_BUILDER": "false",
        "TOKENPAK_SHADOW_ENABLED": "true",
        "TOKENPAK_BUDGET_CONTROLLER": "true",
        "TOKENPAK_TRACE": "true",
    },
    "transparent": {
        # No shortening and no cache diagnosis.
        "TOKENPAK_MODE": "transparent",
        "TOKENPAK_COMPACT_THRESHOLD_TOKENS": "99999999",
        "TOKENPAK_SKELETON_ENABLED": "false",
        "TOKENPAK_CAPSULE_BUILDER": "false",
        "TOKENPAK_SHADOW_ENABLED": "false",
        "TOKENPAK_BUDGET_CONTROLLER": "false",
        "TOKENPAK_ROUTER_ENABLED": "false",
        "TOKENPAK_TRACE": "true",
    },
}
# `tokenpak setup` offers the safe profile under this name.
_PROFILE_PRESETS["minimal"] = dict(_PROFILE_PRESETS["safe"])

# Where the configuration file keeps each setting that a profile can supply.
_SAVED_PROFILE_SETTINGS: dict[str, tuple[str, ...]] = {
    "TOKENPAK_MODE": ("mode",),
    "TOKENPAK_STABLE_CACHE_CONTROL_AUTO": ("features.stable_cache_control_auto",),
    "TOKENPAK_COMPACT_THRESHOLD_TOKENS": ("compression.threshold_tokens",),
    "TOKENPAK_SKELETON_ENABLED": ("features.skeleton",),
    "TOKENPAK_CAPSULE_BUILDER": ("features.capsule_builder", "capsule_builder.enabled"),
    "TOKENPAK_SHADOW_ENABLED": ("features.shadow_reader",),
    "TOKENPAK_BUDGET_CONTROLLER": ("features.budget_controller",),
    "TOKENPAK_ROUTER_ENABLED": ("features.router",),
    "TOKENPAK_TRACE": ("features.trace",),
}


def _saved_value(*keys: str) -> Optional[str]:
    """The first of *keys* with a single value in the configuration file, as lower-case text."""
    if _loaded_cfg is None:
        return None
    for key in keys:
        value = _loaded_cfg(key, None, None, None)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip().lower()
    return None


#: ``TOKENPAK_PROFILE`` chose the profile, so it goes before the config file.
_profile_from_environment = False


def _profile_goes_before_file(env_var: Optional[str]) -> bool:
    """Whether the profile, and not the config file, supplies this setting."""
    return (
        _profile_from_environment
        and env_var in _PROFILE_PRESETS.get(ACTIVE_PROFILE, {})
        and env_var not in os.environ
    )


def _select_profile() -> str:
    """``TOKENPAK_PROFILE``, then the saved ``profile``, then ``balanced``.

    An unknown name gives ``custom``, which supplies no settings.
    """
    global _profile_from_environment
    source = "TOKENPAK_PROFILE"
    name = os.environ.get("TOKENPAK_PROFILE", "").strip().lower()
    _profile_from_environment = bool(name)
    if not name:
        source = "saved profile"
        name = _saved_value("profile") or "balanced"
    if name in _PROFILE_PRESETS:
        _logging.getLogger("tokenpak.proxy.config").info("Profile: %s", name)
        return name
    _logging.getLogger("tokenpak.proxy.config").warning(
        "Unknown profile in %s: %r — ignoring. Choose one of: %s",
        source,
        name[:40],
        ", ".join(_PROFILE_PRESETS),
    )
    return "custom"


ACTIVE_PROFILE: str = _select_profile()


def profile_preset() -> dict[str, str]:
    """The active profile's settings. Empty for an unknown/custom profile."""
    return dict(_PROFILE_PRESETS.get(ACTIVE_PROFILE, {}))


def _profile_default(
    env_var: Optional[str],
    default: _ConfigValue,
    converter: Optional[Callable[[str], _ConfigValue]],
) -> _ConfigValue:
    """Fold the active profile in as a default for *env_var*.

    This used to be ``os.environ.setdefault`` over the whole preset at import
    time, which meant any command that transitively imported proxy config
    gained ~8 environment variables the user never set. Doctor then reported
    ``Trace mode enabled (TOKENPAK_TRACE=1)`` for a variable TokenPak had set
    on itself, and its own env-conflict check was evaluated against the
    mutated environment — wrong in both directions.

    Folding the preset in as a *default* keeps the documented precedence
    ("profile is a floor: explicit env always wins") and leaves the process
    environment as the user left it, so it remains an honest signal of intent.
    """
    if not env_var:
        return default
    preset = _PROFILE_PRESETS.get(ACTIVE_PROFILE)
    if not preset or env_var not in preset:
        return default
    try:
        return _coerce(preset[env_var], converter)
    except (TypeError, ValueError):
        return default


def apply_profile_to_environ() -> list[str]:
    """Publish the active profile into ``os.environ``. Returns the keys set.

    Call this from the **proxy process entrypoint only**, before the server
    modules load. Several subsystems — the compilation mode in
    ``proxy/server``, the capsule builder in ``proxy/vault_bridge`` and
    ``core/config`` — read these keys straight from the environment rather
    than through ``_cfg``, so for the process the profile actually configures,
    the environment has to carry it.

    What must NOT happen is this running at *import* time, which is what it
    used to do: every CLI verb that transitively imported proxy config gained
    ~8 variables the user never set, and ``doctor`` then reported them back as
    the user's own settings and evaluated its env-conflict check against them.

    Existing values are preserved — the profile remains a floor. For the order
    of the other sources see ``_cfg``.
    """
    preset = _PROFILE_PRESETS.get(ACTIVE_PROFILE)
    if not preset:
        return []
    applied = [k for k in preset if k not in os.environ]
    for key in applied:
        os.environ[key] = env_or_profile(key, preset[key])
    _published_settings.update(applied)
    _logging.getLogger("tokenpak.proxy.config").info(
        "Profile %s applied to environment: %s", ACTIVE_PROFILE, ",".join(applied)
    )
    return applied


#: The variables that this process set for itself, see ``use_profile``.
_published_settings: set[str] = set()


def use_profile(name: str) -> None:
    """Change the profile after the import of this module.

    The ``--profile`` option of the proxy program needs this: the package
    reads its configuration before the program reads its options.
    """
    global ACTIVE_PROFILE, BUDGET_CONTROLLER_ENABLED, COMPACT_THRESHOLD_TOKENS, COMPILATION_MODE
    global ENABLE_CAPSULE_BUILDER, ROUTER_ENABLED, SHADOW_ENABLED, SKELETON_ENABLED
    global STABLE_CACHE_CONTROL_AUTO, TRACE_ENABLED

    for key in _published_settings:
        os.environ.pop(key, None)
    _published_settings.clear()
    os.environ["TOKENPAK_PROFILE"] = name
    ACTIVE_PROFILE = _select_profile()

    COMPACT_THRESHOLD_TOKENS = _cfg(
        "compression.threshold_tokens", 1500, "TOKENPAK_COMPACT_THRESHOLD_TOKENS", int
    )
    COMPILATION_MODE = _cfg("mode", "hybrid", "TOKENPAK_MODE", str).lower()
    STABLE_CACHE_CONTROL_AUTO = _cfg(
        "features.stable_cache_control_auto", False, "TOKENPAK_STABLE_CACHE_CONTROL_AUTO", bool
    )
    ENABLE_CAPSULE_BUILDER = _cfg(
        "features.capsule_builder", False, "TOKENPAK_CAPSULE_BUILDER", bool
    )
    ROUTER_ENABLED = _cfg("features.router", True, "TOKENPAK_ROUTER_ENABLED", bool)
    SKELETON_ENABLED = _cfg("features.skeleton", True, "TOKENPAK_SKELETON_ENABLED", bool)
    SHADOW_ENABLED = _cfg("features.shadow_reader", True, "TOKENPAK_SHADOW_ENABLED", bool)
    TRACE_ENABLED = _cfg("features.trace", True, "TOKENPAK_TRACE", bool)
    BUDGET_CONTROLLER_ENABLED = _cfg(
        "features.budget_controller", True, "TOKENPAK_BUDGET_CONTROLLER", bool
    )


def env_or_profile(env_var: str, default: str) -> str:
    """Resolve a raw string setting in the order of ``_cfg``.

    For the handful of call sites that read a profile key straight from
    ``os.environ`` instead of going through ``_cfg`` — ``ProxyServer``'s
    compilation mode, the capsule-builder flags. They cannot rely on the
    profile having been published into the environment, because a caller may
    construct ``ProxyServer`` directly without going through an entrypoint;
    the test launcher does exactly that. Resolving here means the profile
    applies however the server was reached.
    """
    value = os.environ.get(env_var)
    if value is None and not _profile_goes_before_file(env_var):
        value = _saved_value(*_SAVED_PROFILE_SETTINGS.get(env_var, ()))
    if value is not None:
        return value
    return _PROFILE_PRESETS.get(ACTIVE_PROFILE, {}).get(env_var, default)


def profile_settings() -> dict[str, object]:
    """The active profile and each setting that it can supply, by the name in the file."""
    found: dict[str, object] = {"profile": ACTIVE_PROFILE}
    for env_var, (key, *_) in _SAVED_PROFILE_SETTINGS.items():
        value = env_or_profile(env_var, "")
        if not value:
            continue
        if key.startswith("features."):
            found[key] = value.strip().lower() in ("1", "true", "yes", "on")
        else:
            found[key] = int(value) if value.isdecimal() else value
    return found


def setting_origin(env_var: str) -> str:
    """Where *env_var*'s effective value comes from: env, config, profile, or default.

    Lets a caller distinguish "the user turned this on" from "the profile
    turns this on" without inspecting a mutated environment.
    """
    if os.environ.get(env_var) is not None and env_var not in _published_settings:
        return "env"
    in_profile = env_var in _PROFILE_PRESETS.get(ACTIVE_PROFILE, {})
    if not (_profile_from_environment and in_profile):
        if _saved_value(*_SAVED_PROFILE_SETTINGS.get(env_var, ())) is not None:
            return "config"
    if in_profile:
        return "profile"
    return "default"


# A wrong value gives the default here; the commands that start a proxy refuse it.
PROXY_PORT = selected_port(strict=False)
LISTEN_ADDRESS = os.environ.get("TOKENPAK_BIND_ADDRESS", "127.0.0.1")
PROXY_AUTH_KEY = os.environ.get("TOKENPAK_PROXY_KEY", "")
DASHBOARD_AUTH_ENABLED = _cfg("dashboard.require_token", False, "TOKENPAK_DASHBOARD_AUTH", bool)


def _resolve_monitor_db() -> str:
    """Resolve the monitor DB for writing, creating its home if needed."""
    from tokenpak._paths import monitor_db as _monitor_db

    result = _monitor_db(mode="write")
    return str(result)


def __getattr__(name: str) -> object:
    """Resolve ``MONITOR_DB`` on first use, not at import.

    This ran at module import and, because write-mode resolution creates the
    home directory, merely importing the proxy config created ``~/.tpk`` as a
    side effect. On a machine whose configuration lived in the legacy home
    that was destructive in effect: creating an empty canonical home flipped
    config resolution to a directory containing no config, so the proxy
    silently ran on defaults instead of the user's settings.

    Importing a module must not touch the filesystem.
    """
    if name == "MONITOR_DB":
        return _resolve_monitor_db()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


BUDGET_DAILY_LIMIT_USD = float(os.environ.get("TOKENPAK_BUDGET_DAILY_LIMIT_USD", "0"))
BUDGET_ALERT_THRESHOLD_PCT = float(os.environ.get("TOKENPAK_BUDGET_ALERT_PCT", "80"))
# mutation_audit TTL — prune rows older than this many days
MUTATION_AUDIT_TTL_DAYS: int = int(os.environ.get("TOKENPAK_MUTATION_AUDIT_TTL_DAYS", "30"))
VAULT_SYNC_INTERVAL = 60
# Legacy compatibility surface. ``compression.enabled`` / ``TOKENPAK_COMPACT``
# are still loaded and exported, but the default HTTP proxy path does not read
# this value and does not invoke ``compact_request_body``. Keep the setting so
# existing configuration continues to parse without implying runtime control.
ENABLE_COMPACTION = _cfg("compression.enabled", True, "TOKENPAK_COMPACT", bool)
COMPACT_MAX_CHARS = _cfg("compression.max_chars", 120, "TOKENPAK_COMPACT_MAX_CHARS", int)
# Used only by explicit ``compact_request_body`` callers; it is not an
# activation threshold for default HTTP proxy requests.
COMPACT_THRESHOLD_TOKENS = _cfg(
    "compression.threshold_tokens",
    1500,
    "TOKENPAK_COMPACT_THRESHOLD_TOKENS",
    int,  # Flipped 2026-04-13
)
# Skip compression for very large payloads — compression savings are marginal (<3%) but
# synchronous processing adds 10-25s of silence before first SSE chunk, causing client timeouts.
# Default: skip compression above 50,000 tokens (~200KB). Set to 0 to disable this cap.
COMPACT_MAX_TOKENS = _cfg("compression.max_tokens", 50000, "TOKENPAK_COMPACT_MAX_TOKENS", int)
COMPACT_CACHE_SIZE = _cfg("compression.cache_size", 2000, "TOKENPAK_COMPACT_CACHE_SIZE", int)
COMPILATION_MODE = _cfg("mode", "hybrid", "TOKENPAK_MODE", str).lower()
# Auto-apply stable cache control in safe mode (TOKENPAK_MODE=safe)
STABLE_CACHE_CONTROL_AUTO: bool = _cfg(
    "features.stable_cache_control_auto", False, "TOKENPAK_STABLE_CACHE_CONTROL_AUTO", bool
)

# Capsule Builder
ENABLE_CAPSULE_BUILDER = _cfg("features.capsule_builder", False, "TOKENPAK_CAPSULE_BUILDER", bool)
CAPSULE_MIN_CHARS = _cfg("capsule.min_chars", 400, "TOKENPAK_CAPSULE_MIN_CHARS", int)
CAPSULE_HOT_WINDOW = _cfg("capsule.hot_window", 2, "TOKENPAK_CAPSULE_HOT_WINDOW", int)

# Core features
ROUTER_ENABLED: bool = _cfg("features.router", True, "TOKENPAK_ROUTER_ENABLED", bool)
SKELETON_ENABLED: bool = _cfg("features.skeleton", True, "TOKENPAK_SKELETON_ENABLED", bool)
SHADOW_ENABLED: bool = _cfg("features.shadow_reader", True, "TOKENPAK_SHADOW_ENABLED", bool)
BUDGET_TOTAL_TOKENS: int = _cfg("budget.total_tokens", 12000, "TOKENPAK_BUDGET_TOTAL", int)
CHAT_FOOTER_ENABLED: bool = _cfg("features.chat_footer", False, "TOKENPAK_CHAT_FOOTER", bool)
HTTP100_KEEPALIVE_ENABLED: bool = _cfg(
    "features.http100_keepalive", False, "TOKENPAK_HTTP100_KEEPALIVE", bool
)


# ---------------------------------------------------------------------------
# Skeleton capability probe
#
# SKELETON_ENABLED above is an *intent* flag only. The skeleton feature is
# functional solely when the extractor module (tokenpak.skeleton_extractor)
# can actually be imported. That module is optional and may be absent — in
# which case chunk_shaping falls back to a no-op. The capability surface
# (doctor / status / health) must therefore report from a *real probe*, not
# from the intent flag; otherwise the feature reports "active" while doing
# nothing. Report via skeleton_active(), not SKELETON_ENABLED.
# ---------------------------------------------------------------------------
def skeleton_available() -> bool:
    """Real capability probe: True iff the skeleton extractor is importable."""
    try:
        from tokenpak.skeleton_extractor import extract_skeleton  # noqa: F401

        return True
    except Exception:
        return False


def skeleton_active() -> bool:
    """True iff skeleton is enabled (intent) AND available (capability).

    The only state in which skeleton extraction actually runs, and the value
    the capability surface (doctor / status / health) must report.
    """
    return bool(SKELETON_ENABLED) and skeleton_available()


# ---------------------------------------------------------------------------
# TokenPakGuard (proxy-side pre-send circuit breaker)
# ---------------------------------------------------------------------------
# Surface knobs alongside compression/dlp/etc. so they're discoverable in this
# canonical config layer. The actual TokenPakGuardConfig dataclass in
# tokenpak/proxy/tokenpak_guard/policy.py reads YAML + env vars directly.
# Authoritative behavior: tokenpak/proxy/tokenpak_guard/policy.py:load_config()
# Default basis is context-window-utilisation %. Dollar bands stay reachable as
# opt-in profile overrides. Both canonical TOKENPAK_GUARD_* / tokenpak_guard.*
# and legacy TOKENPAK_SPEND_GUARD_* / spend_guard.* keys are accepted.
def _cfg_guard(
    key: str,
    default: _ConfigValue,
    canonical_env: str,
    legacy_env: str,
    converter: Callable[[str], _ConfigValue],
) -> _ConfigValue:
    if canonical_env in os.environ:
        return _cfg(f"tokenpak_guard.{key}", default, canonical_env, converter)
    if legacy_env in os.environ:
        return _cfg(f"spend_guard.{key}", default, legacy_env, converter)
    val = _cfg(f"tokenpak_guard.{key}", None, None, None)
    if val is not None:
        return _cfg(f"tokenpak_guard.{key}", default, None, converter)
    return _cfg(f"spend_guard.{key}", default, legacy_env, converter)


TOKENPAK_GUARD_ENABLED: bool = _cfg_guard(
    "enabled", True, "TOKENPAK_GUARD_ENABLED", "TOKENPAK_SPEND_GUARD_ENABLED", bool
)
TOKENPAK_GUARD_DEFAULT_BASIS: str = _cfg_guard(
    "default_basis",
    "context_window_percent",
    "TOKENPAK_GUARD_DEFAULT_BASIS",
    "TOKENPAK_SPEND_GUARD_DEFAULT_BASIS",
    str,
)
TOKENPAK_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT: int = _cfg_guard(
    "default_context_window_percent",
    90,
    "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT",
    "TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT",
    int,
)
TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT: int = _cfg_guard(
    "hard_stop_context_window_percent",
    100,
    "TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT",
    "TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT",
    int,
)
TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT: bool = _cfg_guard(
    "dollar_cap_enabled_by_default",
    False,
    "TOKENPAK_GUARD_DOLLAR_CAP_ENABLED",
    "TOKENPAK_SPEND_GUARD_DOLLAR_CAP_ENABLED",
    bool,
)
TOKENPAK_GUARD_WARN_TOKENS: int = _cfg_guard(
    "warn_tokens",
    100_000,
    "TOKENPAK_GUARD_WARN_TOKENS",
    "TOKENPAK_SPEND_GUARD_WARN_TOKENS",
    int,
)
TOKENPAK_GUARD_WARN_COST_USD: float = _cfg_guard(
    "warn_cost_usd",
    2.0,
    "TOKENPAK_GUARD_WARN_COST_USD",
    "TOKENPAK_SPEND_GUARD_WARN_COST_USD",
    float,
)
TOKENPAK_GUARD_BLOCK_TOKENS: int = _cfg_guard(
    "block_tokens",
    500_000,
    "TOKENPAK_GUARD_BLOCK_TOKENS",
    "TOKENPAK_SPEND_GUARD_BLOCK_TOKENS",
    int,
)
# Dollar bands default to 0.0 (disabled). The canonical defense is the
# context-window-% basis; dollar caps are opt-in profile overrides. Setting
# any of these to a positive value engages the dollar plane and emits a
# DeprecationWarning.
TOKENPAK_GUARD_BLOCK_COST_USD: float = _cfg_guard(
    "block_cost_usd",
    0.0,
    "TOKENPAK_GUARD_BLOCK_COST_USD",
    "TOKENPAK_SPEND_GUARD_BLOCK_COST_USD",
    float,
)
TOKENPAK_GUARD_HARD_BLOCK_TOKENS: int = _cfg_guard(
    "hard_block_tokens",
    1_000_000,
    "TOKENPAK_GUARD_HARD_BLOCK_TOKENS",
    "TOKENPAK_SPEND_GUARD_HARD_BLOCK_TOKENS",
    int,
)
TOKENPAK_GUARD_HARD_BLOCK_COST_USD: float = _cfg_guard(
    "hard_block_cost_usd",
    0.0,
    "TOKENPAK_GUARD_HARD_BLOCK_COST_USD",
    "TOKENPAK_SPEND_GUARD_HARD_BLOCK_COST_USD",
    float,
)
TOKENPAK_GUARD_SESSION_BLOCK_COST_USD: float = _cfg_guard(
    "session_block_cost_usd",
    0.0,
    "TOKENPAK_GUARD_SESSION_BLOCK_COST_USD",
    "TOKENPAK_SPEND_GUARD_SESSION_BLOCK_COST_USD",
    float,
)
TOKENPAK_GUARD_SESSION_WINDOW_SECONDS: int = _cfg_guard(
    "session_window_seconds",
    3600,
    "TOKENPAK_GUARD_SESSION_WINDOW_SECONDS",
    "TOKENPAK_SPEND_GUARD_SESSION_WINDOW_SECONDS",
    int,
)
TOKENPAK_GUARD_PENDING_TTL_SECONDS: int = _cfg_guard(
    "pending_ttl_seconds",
    600,
    "TOKENPAK_GUARD_PENDING_TTL",
    "TOKENPAK_SPEND_GUARD_PENDING_TTL",
    int,
)
TOKENPAK_GUARD_AUDIT_DB_PATH: str = _cfg_guard(
    "audit_db_path",
    str(_paths.write_home() / "spend_guard.db"),
    "TOKENPAK_GUARD_AUDIT_DB",
    "TOKENPAK_SPEND_GUARD_AUDIT_DB",
    str,
)

# Backwards-compatible aliases for SPEND_GUARD_* constants.
SPEND_GUARD_ENABLED: bool = TOKENPAK_GUARD_ENABLED
SPEND_GUARD_DEFAULT_BASIS: str = TOKENPAK_GUARD_DEFAULT_BASIS
SPEND_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT: int = TOKENPAK_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT
SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT: int = TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT
SPEND_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT: bool = TOKENPAK_GUARD_DOLLAR_CAP_ENABLED_BY_DEFAULT
SPEND_GUARD_WARN_TOKENS: int = TOKENPAK_GUARD_WARN_TOKENS
SPEND_GUARD_WARN_COST_USD: float = TOKENPAK_GUARD_WARN_COST_USD
SPEND_GUARD_BLOCK_TOKENS: int = TOKENPAK_GUARD_BLOCK_TOKENS
SPEND_GUARD_BLOCK_COST_USD: float = TOKENPAK_GUARD_BLOCK_COST_USD
SPEND_GUARD_HARD_BLOCK_TOKENS: int = TOKENPAK_GUARD_HARD_BLOCK_TOKENS
SPEND_GUARD_HARD_BLOCK_COST_USD: float = TOKENPAK_GUARD_HARD_BLOCK_COST_USD
SPEND_GUARD_SESSION_BLOCK_COST_USD: float = TOKENPAK_GUARD_SESSION_BLOCK_COST_USD
SPEND_GUARD_SESSION_WINDOW_SECONDS: int = TOKENPAK_GUARD_SESSION_WINDOW_SECONDS
SPEND_GUARD_PENDING_TTL_SECONDS: int = TOKENPAK_GUARD_PENDING_TTL_SECONDS
SPEND_GUARD_AUDIT_DB_PATH: str = TOKENPAK_GUARD_AUDIT_DB_PATH

# Tier 1 modules
SEMANTIC_CACHE_ENABLED: bool = _cfg(
    "features.semantic_cache", False, "TOKENPAK_SEMANTIC_CACHE", bool
)

# Semantic cache singleton — instantiated once at module level to prevent per-request
# memory leak (fix for 2026-03-14 swap exhaustion incident: ~3.9GB after 14h uptime)
_SEM_CACHE_SINGLETON: Optional["SemanticCache"] = None


def _get_sem_cache() -> Optional["SemanticCache"]:
    global _SEM_CACHE_SINGLETON
    if _SEM_CACHE_SINGLETON is None and SEMANTIC_CACHE_ENABLED:
        try:
            from tokenpak.cache.semantic_cache import SemanticCache

            _SEM_CACHE_SINGLETON = SemanticCache()
        except Exception:
            pass
    return _SEM_CACHE_SINGLETON


PREFIX_REGISTRY_ENABLED: bool = _cfg(
    "features.prefix_registry", False, "TOKENPAK_PREFIX_REGISTRY", bool
)
COMPRESSION_DICT_ENABLED: bool = _cfg(
    "features.compression_dict", False, "TOKENPAK_COMPRESSION_DICT", bool
)
TRACE_ENABLED: bool = _cfg("features.trace", True, "TOKENPAK_TRACE", bool)

# Tier 2 modules
ERROR_NORMALIZER_ENABLED: bool = _cfg(
    "features.error_normalizer", False, "TOKENPAK_ERROR_NORMALIZER", bool
)
BUDGET_CONTROLLER_ENABLED: bool = _cfg(
    "features.budget_controller",
    True,
    "TOKENPAK_BUDGET_CONTROLLER",
    bool,  # Flipped 2026-04-13
)
REQUEST_LOGGER_ENABLED: bool = _cfg(
    "features.request_logger", False, "TOKENPAK_REQUEST_LOGGER", bool
)
SALIENCE_ROUTER_ENABLED: bool = _cfg(
    "features.salience_router", False, "TOKENPAK_SALIENCE_ROUTER", bool
)
CACHE_REGISTRY_ENABLED: bool = _cfg(
    "features.cache_registry", False, "TOKENPAK_CACHE_REGISTRY", bool
)
RETRIEVAL_WATCHDOG_ENABLED: bool = _cfg(
    "features.retrieval_watchdog", False, "TOKENPAK_RETRIEVAL_WATCHDOG", bool
)
FAILURE_MEMORY_ENABLED: bool = _cfg(
    "features.failure_memory", False, "TOKENPAK_FAILURE_MEMORY", bool
)
FIDELITY_TIERS_ENABLED: bool = _cfg(
    "features.fidelity_tiers", False, "TOKENPAK_FIDELITY_TIERS", bool
)

# Phase 3 modules
SESSION_CAPSULES_ENABLED: bool = _cfg(
    "features.session_capsules", False, "TOKENPAK_SESSION_CAPSULES", bool
)
PRECONDITION_GATES_ENABLED: bool = _cfg(
    "features.precondition_gates", False, "TOKENPAK_PRECONDITION_GATES", bool
)
QUERY_REWRITER_ENABLED: bool = _cfg(
    "features.query_rewriter", False, "TOKENPAK_QUERY_REWRITER", bool
)
STABILITY_SCORER_ENABLED: bool = _cfg(
    "features.stability_scorer", False, "TOKENPAK_STABILITY_SCORER", bool
)

# WebSocket proxy
WS_PORT: int = int(os.environ.get("TOKENPAK_WS_PORT", "8767"))
WS_MAX_CONNECTIONS: int = int(os.environ.get("TOKENPAK_WS_MAX_CONNECTIONS", "50"))

# ---------------------------------------------------------------------------
# Plugin system — eager startup discovery disabled (unused in proxy path)
# ---------------------------------------------------------------------------
# The proxy forwarding pipeline does not invoke CompressorPlugin instances, so
# importing and instantiating configured plugin classes at proxy startup only
# incurs startup cost and third-party code-execution exposure with no runtime
# effect. Keep `_plugin_registry` defined for compatibility and emit a warning
# when plugin settings are present without importing any target module.
_plugin_registry = None


def _warn_unused_startup_plugins() -> None:
    env_plugins = os.environ.get("TOKENPAK_PLUGINS", "").strip()
    cfg_plugins: object = []
    if _loaded_cfg is not None:
        try:
            cfg_plugins = _loaded_cfg("plugins.enabled", [])
        except Exception:
            cfg_plugins = []
    if env_plugins or (isinstance(cfg_plugins, list) and cfg_plugins):
        _logging.getLogger("tokenpak.proxy.config").warning(
            "Compressor plugin startup loading is disabled because the proxy "
            "forwarding path does not execute plugins; configured entries in "
            "TOKENPAK_PLUGINS / plugins.enabled were not imported."
        )


_warn_unused_startup_plugins()


# --- Tier 2B Cache Registry singleton (initialized at module load if enabled) ---
_cache_registry = None
if CACHE_REGISTRY_ENABLED:
    try:
        from tokenpak.cache.registry import CacheRegistry

        _cache_registry = CacheRegistry()
        _logging.getLogger("tokenpak.proxy.config").info("Cache registry initialized")
    except Exception as _cr_init_err:
        _logging.getLogger("tokenpak.proxy.config").warning(
            "Cache registry init failed: %s", _cr_init_err
        )
        CACHE_REGISTRY_ENABLED = False

# Upstream
UPSTREAM_TIMEOUT: int = _cfg("upstream.timeout", 90, "TOKENPAK_UPSTREAM_TIMEOUT", int)
# Query expansion — enabled by default; opt out with TOKENPAK_QUERY_EXPANSION_ENABLED=0
QUERY_EXPANSION_ENABLED: bool = _cfg(
    "features.query_expansion", True, "TOKENPAK_QUERY_EXPANSION_ENABLED", bool
)

# Legacy pool manager — only used by the monolith proxy.py.
# The modular proxy uses httpx via connection_pool.py.
# Lazy-init to avoid creating TCP connections on module import.
_POOL_MANAGER: Optional[urllib3.PoolManager] = None


def get_pool_manager() -> urllib3.PoolManager:
    """Get or create the urllib3 pool manager (lazy init)."""
    global _POOL_MANAGER
    if _POOL_MANAGER is None:
        _POOL_MANAGER = urllib3.PoolManager(
            num_pools=10,
            maxsize=10,
            retries=False,
            timeout=urllib3.Timeout(connect=10.0, read=UPSTREAM_TIMEOUT),
            cert_reqs="CERT_REQUIRED",
        )
    return _POOL_MANAGER


# Validation gate
VALIDATION_GATE_ENABLED: bool = _cfg(
    "features.validation_gate", True, "TOKENPAK_VALIDATION_GATE", bool
)
VALIDATION_GATE_BUDGET_CAP: int = _configured_validation_gate_cap(
    _cfg("budget.validation_gate_cap", 120000, "TOKENPAK_VALIDATION_GATE_BUDGET_CAP")
)
VALIDATION_GATE_SOFT: bool = _cfg(
    "features.validation_gate_soft", True, "TOKENPAK_VALIDATION_GATE_SOFT", bool
)

# Vault / Retrieval
VAULT_INDEX_PATH = os.path.expanduser(
    _cfg("vault.index_path", str(Path.home() / "vault" / ".tokenpak"), "TOKENPAK_VAULT_INDEX", str)
)
#: Master switch for vault context injection. **Default OFF.**
#:
#: Injection is the mechanism that admits retrieved vault content into a request
#: before it reaches the provider. It is currently non-functional (adapter
#: resolution starves, so the body is returned unchanged), and repairing it is
#: therefore an *activation* of an unexercised path, not a bug fix.
#:
#: Two controls that protect every other request path do NOT yet cover injected
#: content: the outbound DLP secret scan and the spend guard both evaluate the
#: body *before* injection runs. Until they evaluate the body that is actually
#: sent, enabling this would ship vault content to providers unscanned and
#: untracked against cost caps.
#:
#: Turning this on is a governance decision, not a configuration preference.
VAULT_INJECTION_ENABLED: bool = _cfg(
    "features.vault_injection", False, "TOKENPAK_VAULT_INJECTION", bool
)

INJECT_BUDGET = _cfg("vault.inject_budget", 4000, "TOKENPAK_INJECT_BUDGET", int)
INJECT_TOP_K = _cfg("vault.inject_top_k", 5, "TOKENPAK_INJECT_TOP_K", int)
INJECT_MIN_SCORE = _cfg("vault.inject_min_score", 2.0, "TOKENPAK_INJECT_MIN_SCORE", float)
INJECT_SKIP_MODELS = _cfg("vault.inject_skip_models", "haiku", "TOKENPAK_INJECT_SKIP_MODELS", str)
INJECT_MIN_PROMPT = _cfg("vault.inject_min_prompt", 1000, "TOKENPAK_INJECT_MIN_PROMPT", int)
# Max time budget for the entire compression pipeline (capsule + vault + compaction).
# If exceeded, compression is skipped and original body is forwarded uncompressed.
# Default: 5000ms. Set to 0 to disable the cap.
MAX_COMPRESSION_TIME_MS = _cfg("compression.max_time_ms", 5000, "MAX_COMPRESSION_TIME_MS", int)
VAULT_INDEX_RELOAD_INTERVAL = 300
# Auto-reindex: rebuild vault index from source files when stale.
# Runs in background thread. Default: 3600s (1 hour). Set to 0 to disable.
VAULT_AUTO_REINDEX_INTERVAL: int = _cfg(
    "vault.auto_reindex_interval", 3600, "TOKENPAK_VAULT_AUTO_REINDEX", int
)
# Vault source root the auto-reindex may crawl. Empty (the default) keeps the
# auto-reindex off: it is never guessed from VAULT_INDEX_PATH. The reindex also
# needs VAULT_INJECTION_ENABLED, and VAULT_INDEX_PATH must be <root>/.tokenpak.
VAULT_SOURCE_ROOT: str = _cfg("vault.source_root", "", "TOKENPAK_VAULT_SOURCE_ROOT", str)
# Tiered vault memory — LRU content cache config
VAULT_CACHE_MAX_BYTES: int = _cfg(
    "vault.cache_max_bytes", 256 * 1024 * 1024, "TOKENPAK_VAULT_MEMORY_MAX", int
)  # default 256MB
VAULT_CACHE_PRELOAD: int = _cfg(
    "vault.cache_preload", 200, "TOKENPAK_VAULT_CACHE_PRELOAD", int
)  # top-N recently-modified blocks to preload
RETRIEVAL_BACKEND = _cfg(
    "vault.retrieval_backend", "json_blocks", "TOKENPAK_RETRIEVAL_BACKEND", str
).lower()
RETRIEVAL_TIMEOUT_MS: int = max(
    1,
    _cfg(
        "vault.retrieval_timeout_ms",
        2000,
        "TOKENPAK_RETRIEVAL_TIMEOUT_MS",
        int,
    ),
)

# Term-Card Resolver — enabled by default; opt out with TOKENPAK_TERM_RESOLVER_ENABLED=0
TERM_RESOLVER_ENABLED: bool = _cfg(
    "features.term_resolver", True, "TOKENPAK_TERM_RESOLVER_ENABLED", bool
)
TERM_RESOLVER_TOP_K: int = _cfg("term_resolver.top_k", 3, "TOKENPAK_TERM_RESOLVER_TOP_K", int)
TERM_RESOLVER_MAX_BYTES: int = _cfg(
    "term_resolver.max_bytes", 200, "TOKENPAK_TERM_RESOLVER_MAX_BYTES", int
)

_COMPACT_CACHE: dict[str, str] = {}
_COMPACT_CACHE_ORDER: list[str] = []

ADAPTER_REGISTRY = build_default_registry()


def _load_tokenpak_upstream_overrides() -> Dict[str, str]:
    """
    Auto-discover upstream routes from tokenpak-* provider mirrors.
    Reads an older config.json first, and config.yaml if that has none.
    Supports current shape at `models.providers` and legacy root `providers`.
    """
    # Compatibility read: config.json is a read-only legacy format and may
    # live in either home. Resolved rather than hardcoded so a TOKENPAK_HOME
    # install is not silently read from ~/.tokenpak.
    from tokenpak import _paths

    cfg: Dict[str, object] = {}
    cfg_path = _paths.resolve_existing("config.json")
    if cfg_path is not None:
        try:
            cfg = json.loads(cfg_path.read_text())
        except Exception:
            return {}
    if not isinstance(cfg, dict) or not (cfg.get("models") or cfg.get("providers")):
        try:
            from tokenpak.core.config_loader import load_config

            cfg = load_config() or {}
        except ImportError:
            return {}
        if not cfg:
            return {}

    providers = None
    models = cfg.get("models")
    if isinstance(models, dict):
        model_providers = models.get("providers")
        if isinstance(model_providers, dict):
            providers = model_providers

    if providers is None:
        legacy_providers = cfg.get("providers")
        if isinstance(legacy_providers, dict):
            providers = legacy_providers

    if not isinstance(providers, dict):
        return {}

    # Multi-provider gateway mirrors (openrouter, litellm, vercel-ai-gateway)
    # are NEVER auto-activated onto openai-chat/openai-responses because doing
    # so would silently redirect unrelated OpenAI traffic and credentials to a
    # third-party gateway. Use explicit custom providers or TOKENPAK_UPSTREAM_*
    # overrides instead; see detect_inactive_gateway_mirrors() for diagnostics.
    aliases = {
        "anthropic": "anthropic-messages",
        "openai": "openai-chat",
        "openai-codex": "openai-responses",
        "google": "google-generative-ai",
        "kilocode": "openai-responses",
        "bedrock": "anthropic-messages",
    }

    overrides: Dict[str, str] = {}
    for name, entry in providers.items():
        if not isinstance(name, str) or not name.startswith("tokenpak-"):
            continue
        if not isinstance(entry, dict):
            continue
        source_provider = entry.get("source_provider") or name[len("tokenpak-") :]
        if not isinstance(source_provider, str):
            continue
        source_entry = providers.get(source_provider)
        if not isinstance(source_entry, dict):
            continue
        base_url = source_entry.get("base_url") or source_entry.get("baseUrl")
        if not isinstance(base_url, str) or not base_url:
            continue

        mapped = aliases.get(source_provider)
        if mapped:
            overrides[mapped] = base_url
            # OpenAI-compatible upstreams are usually shared for Chat + Responses.
            if mapped == "openai-chat":
                overrides.setdefault("openai-responses", base_url)

    return overrides


_INACTIVE_GATEWAY_MIRRORS: frozenset[str] = frozenset(
    {
        "openrouter",
        "litellm",
        "vercel-ai-gateway",
    }
)


def detect_inactive_gateway_mirrors(
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """Return configured gateway mirror entries that are intentionally not auto-activated.

    Surfaced by diagnostics (such as ``tokenpak doctor``) so operators know why
    ``tokenpak-openrouter`` / ``tokenpak-litellm`` / ``tokenpak-vercel-ai-gateway``
    entries do not silently hijack default ``openai-chat`` routing.
    """
    if cfg is None:
        try:
            from tokenpak.core.config_loader import load_config

            cfg = load_config() or {}
        except ImportError:
            return []
    if not isinstance(cfg, dict):
        return []
    providers = None
    models = cfg.get("models")
    if isinstance(models, dict) and isinstance(models.get("providers"), dict):
        providers = models["providers"]
    elif isinstance(cfg.get("providers"), dict):
        providers = cfg["providers"]
    if not isinstance(providers, dict):
        return []

    found: List[Dict[str, str]] = []
    for name, entry in sorted(providers.items()):
        if not isinstance(name, str) or not name.startswith("tokenpak-"):
            continue
        if not isinstance(entry, dict):
            continue
        source_provider = entry.get("source_provider") or name[len("tokenpak-") :]
        if not isinstance(source_provider, str) or source_provider not in _INACTIVE_GATEWAY_MIRRORS:
            continue
        source_entry = providers.get(source_provider)
        base_url = ""
        if isinstance(source_entry, dict):
            raw_url = source_entry.get("base_url") or source_entry.get("baseUrl")
            if isinstance(raw_url, str):
                base_url = raw_url
        found.append(
            {
                "entry": name,
                "source_provider": source_provider,
                "base_url": base_url,
                "status": "inactive_by_design",
            }
        )
    return found


def _load_env_upstream_overrides() -> Dict[str, str]:
    """
    Read adapter upstream overrides from env:
      TOKENPAK_UPSTREAM_<SOURCE_FORMAT_IN_UPPERCASE_WITH_UNDERSCORES>
    """
    mapping: Dict[str, str] = {}
    for source_format in ADAPTER_REGISTRY.list_formats():
        key = "TOKENPAK_UPSTREAM_" + source_format.upper().replace("-", "_")
        value = os.environ.get(key, "").strip()
        if value:
            mapping[source_format] = value
    return mapping


def env_provider_upstream_overrides(
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Map explicit ``TOKENPAK_UPSTREAM_*`` env vars onto ``ProviderRouter`` provider keys.

    Honored on the live HTTP reverse-proxy path so explicit operator overrides
    (such as ``TOKENPAK_UPSTREAM_ANTHROPIC_MESSAGES`` or
    ``TOKENPAK_UPSTREAM_OPENAI_CHAT``) actually take effect.
    """
    source = os.environ if env is None else env
    overrides: Dict[str, str] = {}
    specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("anthropic", ("TOKENPAK_UPSTREAM_ANTHROPIC_MESSAGES", "TOKENPAK_UPSTREAM_ANTHROPIC")),
        ("openai-chat", ("TOKENPAK_UPSTREAM_OPENAI_CHAT",)),
        ("openai-responses", ("TOKENPAK_UPSTREAM_OPENAI_RESPONSES",)),
        ("openai", ("TOKENPAK_UPSTREAM_OPENAI",)),
        ("openai-codex", ("TOKENPAK_UPSTREAM_OPENAI_CODEX",)),
        ("google", ("TOKENPAK_UPSTREAM_GOOGLE_GENERATIVE_AI", "TOKENPAK_UPSTREAM_GOOGLE")),
    )
    for provider, keys in specs:
        for env_key in keys:
            raw = source.get(env_key, "").strip()
            if raw:
                overrides[provider] = raw.rstrip("/")
                break
    return overrides


def _build_upstream_routes() -> Dict[str, str]:
    routes = {
        adapter.source_format: adapter.get_default_upstream()
        for adapter in ADAPTER_REGISTRY.adapters()
    }
    routes.update(_load_tokenpak_upstream_overrides())
    routes.update(_load_env_upstream_overrides())
    return routes


UPSTREAM_ROUTES = _build_upstream_routes()


# ---------------------------------------------------------------------------
# Custom providers — user-registered endpoints from config.yaml `providers:`
# ---------------------------------------------------------------------------
from tokenpak.proxy.custom_providers import (
    build_custom_adapters,
    count_configured_providers,
    get_provider_display_list,
    load_custom_providers,
)

CUSTOM_PROVIDERS = load_custom_providers()
_custom_adapters = build_custom_adapters(CUSTOM_PROVIDERS, ADAPTER_REGISTRY)
_registered_formats = {adapter.source_format for adapter in _custom_adapters}
REGISTERED_CUSTOM_PROVIDERS = [
    provider for provider in CUSTOM_PROVIDERS if f"custom-{provider.name}" in _registered_formats
]
CUSTOM_PROVIDER_CONFIGURED_COUNT = count_configured_providers()
CUSTOM_PROVIDER_REGISTERED_COUNT = len(REGISTERED_CUSTOM_PROVIDERS)
CUSTOM_PROVIDER_ROUTES = {
    adapter.source_format: adapter.get_default_upstream() for adapter in _custom_adapters
}
CUSTOM_PROVIDER_HOSTS = {
    # The historical constant name is retained for compatibility, but keys are
    # now full normalized endpoints. ProviderRouter derives exact
    # scheme/host/effective-port identity and still accepts legacy bare-host
    # constructor input from embedders.
    provider.endpoint: f"custom-{provider.name}"
    for provider in REGISTERED_CUSTOM_PROVIDERS
}

if REGISTERED_CUSTOM_PROVIDERS:
    # Add custom provider hostnames to the router intercept list
    from tokenpak.proxy.router import INTERCEPT_HOSTS as _INTERCEPT_HOSTS

    for _cp in REGISTERED_CUSTOM_PROVIDERS:
        _INTERCEPT_HOSTS.add(_cp.hostname)

    # Use the upstream selected by each successfully registered adapter.
    UPSTREAM_ROUTES.update(CUSTOM_PROVIDER_ROUTES)

_logging.getLogger("tokenpak.proxy.config").info(
    "Custom providers: %d registered / %d configured",
    CUSTOM_PROVIDER_REGISTERED_COUNT,
    CUSTOM_PROVIDER_CONFIGURED_COUNT,
)

# Build the display string for startup banners
PROVIDER_DISPLAY = get_provider_display_list(ADAPTER_REGISTRY, REGISTERED_CUSTOM_PROVIDERS)


# ---------------------------------------------------------------------------
# ProxyConfig — convenience wrapper around module-level settings
# ---------------------------------------------------------------------------


def get_dlp_mode() -> str:
    """Return the validated DLP scanner mode (fail-closed on unknown values)."""
    from tokenpak.security.dlp import resolve_dlp_mode

    return resolve_dlp_mode(read_config_file=True)


class ProxyConfig:
    """
    Read-only configuration object for the TokenPak proxy.

    Wraps the module-level constants so callers can access them as attributes
    on a single config instance::

        cfg = ProxyConfig()
        print(cfg.port, cfg.compilation_mode)
    """

    def __init__(self) -> None:
        self.port: int = PROXY_PORT
        self.listen_address: str = LISTEN_ADDRESS
        self.compilation_mode: str = COMPILATION_MODE
        # Compatibility-only for the default HTTP proxy path; see the module
        # constant above.
        self.enable_compaction: bool = ENABLE_COMPACTION
        self.upstream_routes: Dict[str, str] = UPSTREAM_ROUTES
        self.upstream_timeout: int = UPSTREAM_TIMEOUT
        self.vault_index_path: str = VAULT_INDEX_PATH
        self.active_profile: str = ACTIVE_PROFILE
        self.trace_enabled: bool = TRACE_ENABLED
        self.router_enabled: bool = ROUTER_ENABLED
        self.enable_capsule_builder: bool = ENABLE_CAPSULE_BUILDER
        self.adapter_registry = ADAPTER_REGISTRY
        self.custom_providers = CUSTOM_PROVIDERS
        self.registered_custom_providers = REGISTERED_CUSTOM_PROVIDERS
        self.custom_provider_configured_count: int = CUSTOM_PROVIDER_CONFIGURED_COUNT
        self.custom_provider_registered_count: int = CUSTOM_PROVIDER_REGISTERED_COUNT
        self.custom_provider_routes: Dict[str, str] = CUSTOM_PROVIDER_ROUTES
        self.custom_provider_hosts: Dict[str, str] = CUSTOM_PROVIDER_HOSTS
        self.provider_display: str = PROVIDER_DISPLAY

    def __repr__(self) -> str:
        return (
            f"ProxyConfig(port={self.port}, mode={self.compilation_mode!r}, "
            f"profile={self.active_profile!r})"
        )
