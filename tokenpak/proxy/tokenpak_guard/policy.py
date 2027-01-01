# SPDX-License-Identifier: Apache-2.0
"""Threshold-based policy engine for spend guard.

Turns a :class:`RiskEstimate` into a :class:`PreflightDecision` by comparing
the projected request against the configured policy bands:

    allow < warn < block < hard_block (hard_stop)

- ``allow`` — quietly forward; not surfaced.
- ``warn`` — forward but emit a warn audit row (advisory; no client UX yet).
- ``block`` — caller can release with Yes/[TPK].
- ``hard_block`` — cannot be released; even ``[TPK: bypass=on]`` /
  ``[TPK: allow=once]`` does NOT cross it.

**Canonical default basis (2026-05-11 rev 2):**
context-window utilisation percent against the selected model's max
context window — applied universally to every agent profile.

    default_basis                       = context_window_percent
    default_context_window_percent      = 90    # soft block
    hard_stop_context_window_percent    = 100   # absolute ceiling (no bypass)

The 90% line is the soft-block threshold (operator may release with Yes/
``[TPK: allow=once]``). The 100% line is the absolute hard stop — by
definition the request cannot fit in the model's window, and no override
crosses it.

Dollar-denominated bands (``block_cost_usd``, ``session_block_cost_usd``,
``hard_block_cost_usd``) remain available but are **opt-in only**: they
default to ``0.0`` (disabled) and only engage when an operator explicitly
sets them via ``~/.tokenpak/config.yaml`` or ``TOKENPAK_SPEND_GUARD_*``
env vars (or sets ``dollar_cap_enabled_by_default: true`` on the profile).

Per-request token bands (``warn_tokens``, ``block_tokens``,
``hard_block_tokens``) remain as advisory guardrails against
single-runaway-prompt cases where the model's max context is unknown.
For GPT-5 and later models with a known window, ``block_tokens`` and
``hard_block_tokens`` also count beside the window, but only as far as the
user set them.
"""

from __future__ import annotations

import logging
import warnings
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from tokenpak import _paths

from . import _explain
from .contracts import (
    PreflightDecision,
    RiskEstimate,
    TIPDirective,
    _cost,
    _micros,
    _readable_micros,
)

# The helpers that merge the old and new setting names stay out of the public API.
__all__ = [
    "DEFAULT_BASIS_CONTEXT_WINDOW_PERCENT",
    "DEFAULT_BASIS_DOLLAR",
    "DEFAULT_BLOCK_RATIO",
    "PreflightDecision",
    "RiskEstimate",
    "SpendGuardConfig",
    "TIPDirective",
    "TokenPakGuardConfig",
    "decide",
    "derive_block_threshold",
    "load_config",
    "validate_accounting_basis",
]

# Default fraction of a model's max context above which a request is held
# under the LEGACY token-band fallback (used when ``default_basis`` is set
# to ``"context_window_tokens"`` for backward compat; or when explicitly
# called via :func:`derive_block_threshold`).
# Centralized so callers (decide(), tests) reference one value.
DEFAULT_BLOCK_RATIO: float = 0.80

# Canonical default basis name. Kept as a string (not Enum) to avoid forcing
# downstream consumers to import the enum just to inspect the value.
DEFAULT_BASIS_CONTEXT_WINDOW_PERCENT: str = "context_window_percent"
DEFAULT_BASIS_DOLLAR: str = "dollar"  # opt-in alternate basis

# Legacy dollar-band field names — when set explicitly, a DeprecationWarning
# fires and the dollar plane engages even if ``dollar_cap_enabled_by_default``
# is false. These names are matched against both YAML keys and env-var
# overrides during :func:`load_config`.
_LEGACY_DOLLAR_FIELDS: tuple[str, ...] = (
    "block_cost_usd",
    "hard_block_cost_usd",
    "session_block_cost_usd",
    "default_dollar_cap",
)

# ---------------------------------------------------------------------------
# Known-key allowlist for the ``spend_guard:`` / ``tip_spend_guard:`` config
# section — used to reject unrecognized keys at load time (see
# :func:`_reject_unknown_keys`). This is deliberately the set of keys the
# loader below actually reads and acts on today, NOT an aspirational vocabulary
# for features that don't exist yet (e.g. non-context-window budget bases).
# An operator setting a not-yet-implemented or misspelled key must get a loud
# error, never silent no-op enforcement.
# ---------------------------------------------------------------------------
_KNOWN_SPEND_GUARD_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "reservations_enabled",
        "accounting_basis",
        "reservation_ttl_seconds",
        "reservation_history_seconds",
        "reservation_max_records",
        "default_basis",
        "default_context_window_percent",
        "hard_stop_context_window_percent",
        "dollar_cap_enabled_by_default",
        "default_dollar_cap",
        "warn_tokens",
        "warn_cost_usd",
        "block_tokens",
        "block_cost_usd",
        "hard_block_tokens",
        "hard_block_cost_usd",
        "session_block_cost_usd",
        "session_window_seconds",
        "pending_ttl_seconds",
        "audit_db_path",
        "audit_min_cost_usd",
        "rolling_caps_enabled",
        "rolling_caps_window_seconds",
        "rolling_caps_per_agent_max_cost_usd",
        "rolling_caps_per_agent_max_tokens_total",
        "rolling_caps_per_agent_max_cache_read_tokens",
        "rolling_caps_per_fleet_max_cost_usd",
        "rolling_caps_per_fleet_max_tokens_total",
        "rolling_caps_per_fleet_max_cache_read_tokens",
        "rolling_caps",  # nested-block alternative to the flat fields above
    }
)

# The settings that can refuse or hold a request.
_LIMIT_FIELDS: tuple[str, ...] = (
    "default_context_window_percent",
    "hard_stop_context_window_percent",
    "block_tokens",
    "hard_block_tokens",
    "block_cost_usd",
    "hard_block_cost_usd",
    "session_block_cost_usd",
    "rolling_caps_per_agent_max_cost_usd",
    "rolling_caps_per_agent_max_tokens_total",
    "rolling_caps_per_agent_max_cache_read_tokens",
    "rolling_caps_per_fleet_max_cost_usd",
    "rolling_caps_per_fleet_max_tokens_total",
    "rolling_caps_per_fleet_max_cache_read_tokens",
)

# The fixed limits in tokens. ``user_<name>`` of the config says if the user set one.
_FIXED_LIMITS: tuple[str, ...] = ("block_tokens", "hard_block_tokens")

# Nested ``rolling_caps:`` sub-block keys.
_ROLLING_CAPS_KNOWN_KEYS: frozenset[str] = frozenset(
    {"enabled", "window_seconds", "per_agent", "per_fleet"}
)
_ROLLING_CAPS_SCOPE_KNOWN_KEYS: frozenset[str] = frozenset(
    {"max_cost_usd", "max_tokens_total", "max_cache_read_tokens"}
)


# Keys that earlier TokenPak releases wrote themselves. The key is still
# refused; the hint tells the operator where it came from and how to clear it.
_STALE_KEY_HINTS: dict[str, str] = {
    "daily_budget_usd": (
        ". This key was written by `tokenpak setup --budget-daily` in earlier "
        "releases and was never enforced: the local proxy has no daily budget "
        "cap. Remove the key, or run `tokenpak setup --yes` again."
    ),
}


def _reject_unknown_keys(section: object, alias: str) -> None:
    """Fail loudly on any unrecognized key under a spend-guard config section.

    ``section`` is the raw dict an operator wrote under ``spend_guard:`` or
    ``tip_spend_guard:`` (``alias`` records which, purely for the error
    message). Unknown keys are NOT warned about and forwarded — they are
    rejected with a ``ValueError`` naming the exact offending key and the
    currently-valid keys.

    This is deliberately fail-fast rather than warn-and-continue: this
    section configures spend/budget enforcement, and a silently-ignored key
    here means a silently-disabled safety control (for example, an operator
    setting a not-yet-implemented budget basis such as
    ``non_context_bases.audio_seconds_per_session.enabled`` and reasonably
    but wrongly believing it is being enforced). A loud startup-time error
    is safer than a warning an operator could miss.
    """
    if not isinstance(section, dict):
        raise ValueError(f"{alias} must hold settings (`name: value`).")
    for key in section:
        if key not in _KNOWN_SPEND_GUARD_KEYS:
            raise ValueError(
                f"Unknown {alias}.{key!s} config key. TokenPak's spend guard "
                "does not silently ignore config it does not recognize — "
                f"{key!r} is either a typo or a feature that is not "
                "implemented in this version (for example, non-context-"
                "window budget bases are not implemented yet). "
                f"Valid {alias} keys: {', '.join(sorted(_KNOWN_SPEND_GUARD_KEYS))}"
                + _STALE_KEY_HINTS.get(key, "")
            )
    rolling_caps = section.get("rolling_caps")
    if isinstance(rolling_caps, dict):
        for key, value in rolling_caps.items():
            if key not in _ROLLING_CAPS_KNOWN_KEYS:
                raise ValueError(
                    f"Unknown {alias}.rolling_caps.{key!s} config key. "
                    f"Valid keys: {', '.join(sorted(_ROLLING_CAPS_KNOWN_KEYS))}"
                )
            if key in ("per_agent", "per_fleet") and isinstance(value, dict):
                for scope_key in value:
                    if scope_key not in _ROLLING_CAPS_SCOPE_KNOWN_KEYS:
                        raise ValueError(
                            f"Unknown {alias}.rolling_caps.{key}.{scope_key!s} "
                            "config key. Valid keys: "
                            f"{', '.join(sorted(_ROLLING_CAPS_SCOPE_KNOWN_KEYS))}"
                        )


def derive_block_threshold(
    model_max_context_tokens: Optional[int],
    ratio: float = DEFAULT_BLOCK_RATIO,
    fallback_tokens: Optional[int] = None,
) -> Optional[int]:
    """Derive the soft-block token threshold from a model's max context.

    Pure function. No I/O. No global state. Trivially testable.

    Returns ``floor(model_max_context_tokens * ratio)`` when the context is
    known and positive. Returns ``fallback_tokens`` when the context is
    unknown (``None`` or non-positive) — the caller is then responsible for
    deciding what to do with the fallback (the spend guard's caller layers
    a final ``hard_block_tokens`` cap on whichever value is returned).

    The result is also bounded to never exceed ``model_max_context_tokens``
    (a ``ratio > 1`` is clamped to the model's max).

    Args:
        model_max_context_tokens: Max input+output context the selected
            model accepts, in tokens. ``None`` or non-positive → fallback.
        ratio: Fraction of context above which to block.
            Default :data:`DEFAULT_BLOCK_RATIO` (0.80). Must be in (0, 1]
            for the dynamic path; values outside that range fall through
            to ``fallback_tokens``.
        fallback_tokens: Returned when the dynamic path can't apply. May
            itself be ``None`` — caller handles.

    Returns:
        Integer token threshold, or ``fallback_tokens`` (which may be
        ``None``).

    Examples::

        derive_block_threshold(1_000_000)   # → 800_000
        derive_block_threshold(  200_000)   # → 160_000
        derive_block_threshold(  500_000)   # → 400_000
        derive_block_threshold(None, fallback_tokens=500_000)   # → 500_000
        derive_block_threshold(0,    fallback_tokens=500_000)   # → 500_000
    """
    if not isinstance(ratio, (int, float)) or ratio <= 0 or ratio > 1:
        return fallback_tokens
    if model_max_context_tokens is None:
        return fallback_tokens
    if not isinstance(model_max_context_tokens, int) or model_max_context_tokens <= 0:
        return fallback_tokens
    derived = int(model_max_context_tokens * ratio)
    # Never exceed the model's context (defensive against ratio rounding).
    if derived > model_max_context_tokens:
        derived = model_max_context_tokens
    return derived


# Advisory warn band: the fixed fallback, and the share of a known context
# window used when the fallback was not configured explicitly.
_DEFAULT_WARN_TOKENS = 100_000
# Three quarters, kept as integers so a huge window never meets float math.
_WARN_CONTEXT_RATIO = (3, 4)


@dataclass
class TokenPakGuardConfig:
    """Resolved threshold + behavior config for TokenPakGuard.

    Loaded from ``config.yaml`` ``tokenpak_guard:`` block by
    :func:`load_config` (legacy ``spend_guard:`` and ``tip_spend_guard:``
    sections are accepted as transparent fallbacks). Env-var overrides
    (``TOKENPAK_GUARD_*``, with ``TOKENPAK_SPEND_GUARD_*`` fallback) take
    precedence.

    **Defaults (2026-05-11 rev 2):**

    - ``default_basis = "context_window_percent"`` — block is denominated
      in context-window utilisation %, not dollars.
    - ``default_context_window_percent = 90`` — soft block at 90% of the
      selected model's max context window. Operator may release with Yes/
      ``[TPK: allow=once]``.
    - ``hard_stop_context_window_percent = 100`` — absolute hard stop;
      no override crosses it.
    - ``dollar_cap_enabled_by_default = False`` — dollar bands disabled
      unless explicitly configured. Legacy fields (``block_cost_usd``,
      ``session_block_cost_usd``, ``hard_block_cost_usd``,
      ``default_dollar_cap``) ENGAGE the dollar plane and emit a
      ``DeprecationWarning`` when set explicitly.
    - Per-request token bands (``warn_tokens``, ``block_tokens``,
      ``hard_block_tokens``) remain as advisory guardrails for the
      single-runaway-prompt case when the model's max context window is
      unknown.
    """

    enabled: bool = True

    # ── Context-window-percent basis (canonical default) ──
    # Identifies which dimension the policy denominates default blocks in.
    # ``"context_window_percent"`` (default) → use the new % basis.
    # ``"dollar"`` → use the legacy dollar-band basis (opt-in only).
    default_basis: str = DEFAULT_BASIS_CONTEXT_WINDOW_PERCENT
    # Soft-block threshold as a whole-percent integer (e.g. ``90`` = 90%).
    # Block fires when projected_input_tokens / model_max_context_window
    # ≥ this percentage. Bypassable by Yes/``[TPK: allow=once]``.
    default_context_window_percent: int = 90
    # Absolute hard-stop ceiling as a whole-percent integer. Hard-stop
    # fires when projected_input_tokens / model_max_context_window ≥ this
    # percentage. NOT bypassable — neither Yes/no nor any ``[TPK: ...]``
    # directive crosses it. Must be ≥ default_context_window_percent and
    # ≤ 100 (enforced in :func:`load_config`).
    hard_stop_context_window_percent: int = 100
    # Whether the dollar plane is engaged by default for this profile.
    # When ``False`` (default), the ``*_cost_usd`` fields below are read
    # but only enforced if any of them is set to a positive value (e.g.
    # via env-var override). When ``True``, the dollar plane is fully
    # engaged using whatever ``*_cost_usd`` values are configured.
    dollar_cap_enabled_by_default: bool = False
    # Advisory: a single declared dollar ceiling for the profile. When
    # set (and the dollar plane is engaged), the largest engaged
    # ``block_cost_usd`` derives from this value when not otherwise
    # configured. Default ``None`` — no advisory cap.
    default_dollar_cap: Optional[float] = None

    # ── Per-request token bands (advisory guardrails) ──
    # Used as fallback when the selected model's max context window is
    # unknown to the registry (see ``_context_window.get_model_max_context``).
    # When the model's context window IS known, these bands are NOT the
    # canonical defense — the context-window-% basis is.
    # ``warn_tokens`` is also the fallback for the advisory warn band. When
    # it is left at this default and the model's context window is known,
    # :func:`decide` warns at ``_WARN_CONTEXT_RATIO`` of that window instead,
    # so an ordinary large-context session does not trigger a warn audit on
    # every request. An explicit value from config or env is used as given.
    warn_tokens: int = _DEFAULT_WARN_TOKENS
    warn_cost_usd: float = 2.0
    block_tokens: int = 500_000
    hard_block_tokens: int = 1_000_000

    # ── Dollar bands (opt-in, disabled by default) ──
    # Each defaults to ``0.0`` (disabled). Setting any of these to a
    # positive value engages the dollar plane for that band; setting one
    # also emits a DeprecationWarning at config-load time (deprecation
    # notice for the legacy dollar plane).
    block_cost_usd: float = 0.0
    hard_block_cost_usd: float = 0.0
    # Session-cumulative defense (legacy; v1.5.1). Catches the
    # death-by-1000-cuts pattern: when running spend on a session in the
    # last ``session_window_seconds`` plus this projected request would
    # exceed ``session_block_cost_usd``, the request is blocked. Default
    # ``0.0`` (disabled) under the v1.5.2 policy — the per-request
    # context-window-% guard at 90% catches the same failure mode for
    # large-context spike patterns. Set explicitly to re-enable.
    session_block_cost_usd: float = 0.0
    session_window_seconds: int = 3600

    # True when ``warn_tokens`` came from config or an env override, so
    # :func:`decide` uses it as given even when it equals the default.
    warn_tokens_explicit: bool = field(default=False, repr=False)

    # ── Operational knobs ──
    pending_ttl_seconds: int = 600
    audit_db_path: str = field(default_factory=lambda: str(_paths.write_home() / "spend_guard.db"))
    # Below this projected-cost floor we don't even audit (avoid noise).
    audit_min_cost_usd: float = 0.10

    # ── Rolling/cumulative caps (2026-05-15 post-incident P0) ──
    # Supplements the per-session cap. Catches the 2026-05-15 pattern
    # where 64 sub-cap sessions cumulated to $566 in 8 hours. Default
    # values per packet p0-rolling-spend-guard-caps-2026-05-15.md.
    rolling_caps_enabled: bool = True
    # The durable path is activated only after request and settlement wiring
    # have been validated. An explicit opt-in supports deployment preparation.
    reservations_enabled: bool = False
    accounting_basis: str = "priced_usage"
    reservation_ttl_seconds: int = 600
    reservation_history_seconds: int = 30 * 24 * 3600
    reservation_max_records: int = 100_000
    rolling_caps_window_seconds: int = 3600
    rolling_caps_per_agent_max_cost_usd: float = 20.0
    rolling_caps_per_agent_max_tokens_total: int = 5_000_000
    # cache_read caps DISABLED by default: cache_read
    # is ~90% cheaper than input/output and inflates without reflecting
    # real risk. cache_read remains recorded for observability + still
    # configurable via spend_guard.rolling_caps.* if an operator opts in.
    rolling_caps_per_agent_max_cache_read_tokens: int = 0
    rolling_caps_per_fleet_max_cost_usd: float = 60.0
    rolling_caps_per_fleet_max_tokens_total: int = 15_000_000
    rolling_caps_per_fleet_max_cache_read_tokens: int = 0
    # The per-fleet fields above that config or an env override set. Requests
    # without an agent header are held to these only: the built-in values must
    # not start to block traffic that the operator never limited.
    explicit_fleet_caps: tuple[str, ...] = field(default=(), repr=False)
    # The limits that config or an env override set, also to the built-in value.
    explicit_limits: tuple[str, ...] = field(default=(), repr=False)
    # ``block_tokens`` and ``hard_block_tokens`` as config or an env override set them,
    # also to the built-in value; None is not set. No other value changes them.
    user_block_tokens: Optional[int] = field(default=None, repr=False)
    user_hard_block_tokens: Optional[int] = field(default=None, repr=False)
    # One of the two is set to something that is not a number, and to no number elsewhere.
    # Then the built-in ones also count beside a window, as if there was no window.
    fixed_limit_unreadable: bool = field(default=False, repr=False)
    # The numbers that the loader took from config or an env override, for a text only.
    # None: code made this object, so nobody knows who chose a built-in value.
    _set_names: Optional[tuple[str, ...]] = field(default=None, repr=False, compare=False)

    def fleet_cap(self, name: str, *, tagged: bool) -> float:
        """Return per-fleet cap ``name`` as it applies to a request; 0 is off.

        ``tagged`` tells whether the request names its agent.
        """
        attr = f"rolling_caps_per_fleet_{name}"
        if not tagged and attr not in self.explicit_fleet_caps:
            return 0
        return getattr(self, attr)

    def has_user_limit(self, *, tagged: bool, rolling_only: bool = False) -> bool:
        """Whether the user set a limit that applies to a request.

        The built-in values are not limits of the user. A cap of 0 is off, but a
        context percentage of 0 is not. ``tagged`` tells whether the request
        names its agent.
        """
        built_in = type(self)()
        for name in _LIMIT_FIELDS:
            value = getattr(self, name)
            rolling = name.startswith("rolling_caps_")
            if (
                (rolling_only and not rolling)
                or (rolling and not self.rolling_caps_enabled)
                or (name.startswith("rolling_caps_per_agent_") and not tagged)
                or (value <= 0 and not name.endswith("_percent"))
            ):
                continue
            if name in self.explicit_limits or value != getattr(built_in, name):
                return True
        return False


# Backwards-compatible alias for TokenPakGuardConfig.
SpendGuardConfig = TokenPakGuardConfig


# ---------------------------------------------------------------------------
# Config loader — single source of truth for thresholds
# ---------------------------------------------------------------------------


_log = logging.getLogger(__name__)
_REPORTED_CAPS: set[tuple[str, str]] = set()


_TRUE_BOOL_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_BOOL_STRINGS = frozenset({"0", "false", "no", "off"})


def _coerce_bool(v: object) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).strip().lower() in _TRUE_BOOL_STRINGS


def _coerce_bool_strict(v: object, *, name: str = "boolean setting") -> bool:
    """Coerce explicit boolean spellings only; fail closed on typos like ``'treu'``."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        norm = v.strip().lower()
        if norm in _TRUE_BOOL_STRINGS:
            return True
        if norm in _FALSE_BOOL_STRINGS:
            return False
    raise ValueError(
        f"Invalid boolean value for {name}: {v!r} (expected true/false, yes/no, on/off, or 1/0)"
    )


def resolve_guard_env(
    canonical_name: str,
    legacy_name: str,
    env: Optional[dict[str, str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve canonical ``TOKENPAK_GUARD_*`` over legacy ``TOKENPAK_SPEND_GUARD_*``.

    Returns ``(value, matched_env_name)`` or ``(None, None)`` when unset.
    """
    import os

    source = os.environ if env is None else env
    if canonical_name in source:
        return source[canonical_name], canonical_name
    if legacy_name in source:
        return source[legacy_name], legacy_name
    return None, None


def merged_guard_config_section(raw_config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Merge normalized ``spend_guard`` < ``tip_spend_guard`` < ``tokenpak_guard`` dicts."""
    if not isinstance(raw_config, dict):
        return {}
    from tokenpak.core.config_loader import guard_settings

    return dict(guard_settings(raw_config))


def load_config(raw_config: Optional[dict[str, Any]] = None) -> TokenPakGuardConfig:
    """Resolve the live TokenPakGuardConfig.

    ``raw_config`` is the parsed ``config.yaml`` (or any dict-like with a
    ``tokenpak_guard:`` section; legacy ``spend_guard:`` and
    ``tip_spend_guard:`` sections are accepted as transparent fallbacks). When
    omitted, config is read fresh from ``tokenpak.core.config_loader``. Env
    vars (``TOKENPAK_GUARD_*``, with legacy ``TOKENPAK_SPEND_GUARD_*``
    fallback) override file config.

    **Backward compatibility:** explicit configuration of any
    legacy dollar-denominated field (``block_cost_usd``, ``hard_block_cost_usd``,
    ``session_block_cost_usd``, ``default_dollar_cap``) — whether via YAML or
    ``TOKENPAK_SPEND_GUARD_*`` env vars — engages the dollar plane for that
    band and emits a ``DeprecationWarning``. The canonical defense is the
    context-window-% basis; dollar bands are kept reachable as an opt-in
    profile override only.

    **Validation:** percent values are sanity-checked at load time:

    - ``default_context_window_percent`` must be in ``[0, 100]``.
    - ``hard_stop_context_window_percent`` must be in ``[0, 100]``.
    - ``default_context_window_percent <= hard_stop_context_window_percent``.

    Violations raise :class:`ValueError` with the offending key name.

    **Unknown keys are rejected, not ignored:** any key under ``spend_guard:``
    or ``tip_spend_guard:`` (including nested ``rolling_caps:`` sub-keys)
    that isn't one of the fields this loader actually implements raises
    :class:`ValueError` naming the offending key and the valid keys, instead
    of being silently dropped. This applies equally to a typo and to a
    documented-but-not-yet-implemented setting (e.g. a non-context-window
    budget basis) — an unenforced budget key must never look like it is
    quietly taking effect. See :func:`_reject_unknown_keys`.
    """
    import os

    from tokenpak.core.config_loader import is_empty, limit_number, report_ignored, strictest

    cfg = TokenPakGuardConfig()

    # File defaults — accept ``tokenpak_guard:`` (canonical) plus legacy
    # ``tip_spend_guard:`` and ``spend_guard:`` keys. Canonical wins on
    # conflict; legacy sections remain transparent fallbacks.
    if raw_config is not None:
        sg_legacy = (raw_config or {}).get("spend_guard") or {}
        sg_tip_alias = (raw_config or {}).get("tip_spend_guard") or {}
        sg_canonical = (raw_config or {}).get("tokenpak_guard") or {}
    else:
        try:
            from tokenpak.core.config_loader import load_config as _load_yaml

            _raw = _load_yaml() or {}
        except Exception:
            _raw = {}
        sg_legacy = _raw.get("spend_guard") or {}
        sg_tip_alias = _raw.get("tip_spend_guard") or {}
        sg_canonical = _raw.get("tokenpak_guard") or {}

    # Reject unknown keys before reading anything — see module docstring
    # above :func:`_reject_unknown_keys` for why this is fail-fast, not
    # warn-and-continue.
    _reject_unknown_keys(sg_legacy, "spend_guard")
    _reject_unknown_keys(sg_tip_alias, "tip_spend_guard")
    _reject_unknown_keys(sg_canonical, "tokenpak_guard")

    sg = merged_guard_config_section(
        {
            "spend_guard": sg_legacy,
            "tip_spend_guard": sg_tip_alias,
            "tokenpak_guard": sg_canonical,
        }
    )  # canonical wins across both flat and nested spellings

    # Track which legacy dollar fields the operator explicitly set so we can
    # emit a single DeprecationWarning aggregating them at the end.
    legacy_dollar_set_via: dict[str, str] = {}
    unreadable: set[str] = set()
    given: set[str] = set()

    def apply(name: str, value: Any, source: str, caster: Callable[[Any], Any]) -> None:
        """Use a configured number, or say in the log that the one before it stays."""
        number = limit_number(name, value)
        if number is None:
            if name not in given and name.startswith(("rolling_caps_", "reservation_")):
                # With no valid number to keep, a negative or endless one stays, because the
                # durable store refuses each request with it.
                try:
                    number = caster(value)
                except (TypeError, ValueError):
                    pass
                if number is not None and 0 <= number < float("inf"):
                    number = None
            if name in _FIXED_LIMITS:
                effect = "Another value of this limit counts, or else the built-in token limits."
            elif name.startswith("rolling_caps_per_"):
                # The built-in cap holds only the requests that name an agent.
                effect = "Requests without an agent header have no such cap."
            else:
                effect = "Another value counts, or else the built-in one."
            if number is not None:
                effect = "With durable reservations, the guard refuses each request."
            if report_ignored(name, value, effect, _REPORTED_CAPS) and name in _FIXED_LIMITS:
                unreadable.add(name)
            if name in given and name.endswith("window_seconds") and not is_empty(value):
                # The window that counts without this variable, but no short one.
                number = strictest(name, [getattr(cfg, name)])
            if number is None:
                return
        else:
            given.add(name)
        setattr(cfg, name, number)
        if name in _FIXED_LIMITS:
            setattr(cfg, f"user_{name}", number)
        if name in _LEGACY_DOLLAR_FIELDS:
            legacy_dollar_set_via[name] = source
        if name.startswith("rolling_caps_per_fleet_"):
            cfg.explicit_fleet_caps = tuple(sorted({*cfg.explicit_fleet_caps, name}))

    if "enabled" in sg:
        cfg.enabled = _coerce_bool_strict(sg["enabled"], name="tokenpak_guard.enabled")
    if "reservations_enabled" in sg:
        cfg.reservations_enabled = _coerce_bool_strict(
            sg["reservations_enabled"], name="tokenpak_guard.reservations_enabled"
        )
    if "accounting_basis" in sg:
        cfg.accounting_basis = sg["accounting_basis"]
    if "reservation_ttl_seconds" in sg:
        value = sg["reservation_ttl_seconds"]
        if type(value) is not int or value <= 0:
            raise ValueError("reservation_ttl_seconds must be a positive integer")
        cfg.reservation_ttl_seconds = value
    for name in ("reservation_history_seconds", "reservation_max_records"):
        if name in sg:
            value = sg[name]
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
            setattr(cfg, name, value)

    # New canonical fields
    if "default_basis" in sg:
        cfg.default_basis = str(sg["default_basis"]).strip()
    if "default_context_window_percent" in sg:
        try:
            cfg.default_context_window_percent = int(sg["default_context_window_percent"])
        except (TypeError, ValueError):
            raise ValueError(
                "spend_guard.default_context_window_percent must be an integer "
                f"in [0, 100]; got {sg['default_context_window_percent']!r}"
            )
    if "hard_stop_context_window_percent" in sg:
        try:
            cfg.hard_stop_context_window_percent = int(sg["hard_stop_context_window_percent"])
        except (TypeError, ValueError):
            raise ValueError(
                "spend_guard.hard_stop_context_window_percent must be an "
                f"integer in [0, 100]; got {sg['hard_stop_context_window_percent']!r}"
            )
    if "dollar_cap_enabled_by_default" in sg:
        cfg.dollar_cap_enabled_by_default = _coerce_bool_strict(
            sg["dollar_cap_enabled_by_default"],
            name="tokenpak_guard.dollar_cap_enabled_by_default",
        )
    if "default_dollar_cap" in sg:
        legacy_dollar_set_via["default_dollar_cap"] = "config"
        v = sg["default_dollar_cap"]
        if v is None:
            cfg.default_dollar_cap = None
        else:
            try:
                cfg.default_dollar_cap = float(v)
            except (TypeError, ValueError):
                pass

    # Per-request token bands + operational knobs + rolling-cap integer fields
    for k in (
        "warn_tokens",
        "block_tokens",
        "hard_block_tokens",
        "pending_ttl_seconds",
        "session_window_seconds",
        "rolling_caps_window_seconds",
        "rolling_caps_per_agent_max_tokens_total",
        "rolling_caps_per_agent_max_cache_read_tokens",
        "rolling_caps_per_fleet_max_tokens_total",
        "rolling_caps_per_fleet_max_cache_read_tokens",
    ):
        if k in sg:
            if k == "warn_tokens":
                # Set, even to a value that does not parse: an unparsable
                # value keeps the fixed default, as before context scaling.
                cfg.warn_tokens_explicit = True
            apply(k, sg[k], "config", int)

    # Rolling caps — bool + float fields
    if "rolling_caps_enabled" in sg:
        cfg.rolling_caps_enabled = _coerce_bool_strict(
            sg["rolling_caps_enabled"], name="tokenpak_guard.rolling_caps_enabled"
        )
    for k in (
        "rolling_caps_per_agent_max_cost_usd",
        "rolling_caps_per_fleet_max_cost_usd",
        # Legacy dollar bands + warn-cost band
        "warn_cost_usd",
        "block_cost_usd",
        "hard_block_cost_usd",
        "session_block_cost_usd",
        "audit_min_cost_usd",
    ):
        if k in sg:
            apply(k, sg[k], "config", float)
    if "audit_db_path" in sg and sg["audit_db_path"]:
        cfg.audit_db_path = str(sg["audit_db_path"])

    # Env overrides (highest priority; canonical TOKENPAK_GUARD_* wins over
    # legacy TOKENPAK_SPEND_GUARD_* on conflict). Malformed boolean values
    # raise ValueError instead of silently disabling the guard.
    env = os.environ
    _enabled_val, _enabled_key = resolve_guard_env(
        "TOKENPAK_GUARD_ENABLED", "TOKENPAK_SPEND_GUARD_ENABLED", env
    )
    if _enabled_key is not None:
        cfg.enabled = _coerce_bool_strict(_enabled_val, name=_enabled_key)
    _basis_val, _basis_key = resolve_guard_env(
        "TOKENPAK_GUARD_DEFAULT_BASIS", "TOKENPAK_SPEND_GUARD_DEFAULT_BASIS", env
    )
    if _basis_key is not None and _basis_val is not None:
        cfg.default_basis = _basis_val.strip()
    if "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT" in env:
        try:
            cfg.default_context_window_percent = int(env["TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT"])
        except (TypeError, ValueError):
            raise ValueError(
                "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT must be an integer in [0, 100]; "
                f"got {env['TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT']!r}"
            )
    elif "TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT" in env:
        try:
            cfg.default_context_window_percent = int(
                env["TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT"]
            )
        except (TypeError, ValueError):
            raise ValueError(
                "TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT must be an integer in [0, 100]; "
                f"got {env['TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT']!r}"
            )
    if "TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT" in env:
        try:
            cfg.hard_stop_context_window_percent = int(
                env["TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT"]
            )
        except (TypeError, ValueError):
            raise ValueError(
                "TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT must be an integer in [0, 100]; "
                f"got {env['TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT']!r}"
            )
    elif "TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT" in env:
        try:
            cfg.hard_stop_context_window_percent = int(
                env["TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT"]
            )
        except (TypeError, ValueError):
            raise ValueError(
                "TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT must be an integer in [0, 100]; "
                f"got {env['TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT']!r}"
            )
    _dollar_val, _dollar_key = resolve_guard_env(
        "TOKENPAK_GUARD_DOLLAR_CAP_ENABLED", "TOKENPAK_SPEND_GUARD_DOLLAR_CAP_ENABLED", env
    )
    if _dollar_key is not None:
        cfg.dollar_cap_enabled_by_default = _coerce_bool_strict(_dollar_val, name=_dollar_key)
    _res_val, _res_key = resolve_guard_env(
        "TOKENPAK_GUARD_RESERVATIONS_ENABLED",
        "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED",
        env,
    )
    if _res_key is not None:
        cfg.reservations_enabled = _coerce_bool_strict(_res_val, name=_res_key)
    _rc_en_val, _rc_en_key = resolve_guard_env(
        "TOKENPAK_GUARD_ROLLING_CAPS_ENABLED",
        "TOKENPAK_SPEND_GUARD_ROLLING_CAPS_ENABLED",
        env,
    )
    if _rc_en_key is not None:
        cfg.rolling_caps_enabled = _coerce_bool_strict(_rc_en_val, name=_rc_en_key)
    if env.get("TOKENPAK_SPEND_GUARD_AUDIT_DB"):
        cfg.audit_db_path = env["TOKENPAK_SPEND_GUARD_AUDIT_DB"]
    if env.get("TOKENPAK_GUARD_AUDIT_DB"):
        cfg.audit_db_path = env["TOKENPAK_GUARD_AUDIT_DB"]

    legacy_env_overrides: tuple[tuple[str, str, Callable[[Any], Any]], ...] = (
        ("TOKENPAK_SPEND_GUARD_RESERVATION_TTL", "reservation_ttl_seconds", int),
        ("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "warn_tokens", int),
        ("TOKENPAK_SPEND_GUARD_BLOCK_TOKENS", "block_tokens", int),
        ("TOKENPAK_SPEND_GUARD_HARD_BLOCK_TOKENS", "hard_block_tokens", int),
        ("TOKENPAK_SPEND_GUARD_WARN_COST_USD", "warn_cost_usd", float),
        ("TOKENPAK_SPEND_GUARD_BLOCK_COST_USD", "block_cost_usd", float),
        ("TOKENPAK_SPEND_GUARD_HARD_BLOCK_COST_USD", "hard_block_cost_usd", float),
        ("TOKENPAK_SPEND_GUARD_PENDING_TTL", "pending_ttl_seconds", int),
        ("TOKENPAK_SPEND_GUARD_SESSION_BLOCK_COST_USD", "session_block_cost_usd", float),
        ("TOKENPAK_SPEND_GUARD_SESSION_WINDOW_SECONDS", "session_window_seconds", int),
        # Rolling caps env overrides (legacy)
        ("TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS", "rolling_caps_window_seconds", int),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_AGENT_COST_USD",
            "rolling_caps_per_agent_max_cost_usd",
            float,
        ),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_AGENT_TOKENS",
            "rolling_caps_per_agent_max_tokens_total",
            int,
        ),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_AGENT_CACHE_READ",
            "rolling_caps_per_agent_max_cache_read_tokens",
            int,
        ),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_COST_USD",
            "rolling_caps_per_fleet_max_cost_usd",
            float,
        ),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_TOKENS",
            "rolling_caps_per_fleet_max_tokens_total",
            int,
        ),
        (
            "TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_CACHE_READ",
            "rolling_caps_per_fleet_max_cache_read_tokens",
            int,
        ),
    )
    canonical_env_overrides: tuple[tuple[str, str, Callable[[Any], Any]], ...] = (
        ("TOKENPAK_GUARD_RESERVATION_TTL", "reservation_ttl_seconds", int),
        ("TOKENPAK_GUARD_WARN_TOKENS", "warn_tokens", int),
        ("TOKENPAK_GUARD_BLOCK_TOKENS", "block_tokens", int),
        ("TOKENPAK_GUARD_HARD_BLOCK_TOKENS", "hard_block_tokens", int),
        ("TOKENPAK_GUARD_WARN_COST_USD", "warn_cost_usd", float),
        ("TOKENPAK_GUARD_BLOCK_COST_USD", "block_cost_usd", float),
        ("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "hard_block_cost_usd", float),
        ("TOKENPAK_GUARD_PENDING_TTL", "pending_ttl_seconds", int),
        ("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "session_block_cost_usd", float),
        ("TOKENPAK_GUARD_SESSION_WINDOW_SECONDS", "session_window_seconds", int),
        # Rolling caps env overrides (canonical)
        ("TOKENPAK_GUARD_ROLLING_WINDOW_SECONDS", "rolling_caps_window_seconds", int),
        (
            "TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD",
            "rolling_caps_per_agent_max_cost_usd",
            float,
        ),
        (
            "TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS",
            "rolling_caps_per_agent_max_tokens_total",
            int,
        ),
        (
            "TOKENPAK_GUARD_ROLLING_PER_AGENT_CACHE_READ",
            "rolling_caps_per_agent_max_cache_read_tokens",
            int,
        ),
        (
            "TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD",
            "rolling_caps_per_fleet_max_cost_usd",
            float,
        ),
        (
            "TOKENPAK_GUARD_ROLLING_PER_FLEET_TOKENS",
            "rolling_caps_per_fleet_max_tokens_total",
            int,
        ),
        (
            "TOKENPAK_GUARD_ROLLING_PER_FLEET_CACHE_READ",
            "rolling_caps_per_fleet_max_cache_read_tokens",
            int,
        ),
    )
    for env_key, attr, env_caster in (*legacy_env_overrides, *canonical_env_overrides):
        if env_key in env:
            if attr == "warn_tokens":
                cfg.warn_tokens_explicit = True  # see the config file case above
            # A legacy dollar field from the environment also engages the dollar plane.
            apply(attr, env[env_key], env_key, env_caster)

    if "TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS" in env:
        cfg.accounting_basis = env["TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS"]
    if "TOKENPAK_GUARD_ACCOUNTING_BASIS" in env:
        cfg.accounting_basis = env["TOKENPAK_GUARD_ACCOUNTING_BASIS"]

    cfg.fixed_limit_unreadable = any(getattr(cfg, f"user_{name}") is None for name in unreadable)

    configured = {name for name, value in sg.items() if value is not None}
    configured |= {attr for key, attr, _ in legacy_env_overrides if key in env}
    configured |= {attr for key, attr, _ in canonical_env_overrides if key in env}
    for key, attr in (
        ("CONTEXT_WINDOW_PERCENT", "default_context_window_percent"),
        ("HARD_STOP_CONTEXT_WINDOW_PERCENT", "hard_stop_context_window_percent"),
    ):
        if f"TOKENPAK_GUARD_{key}" in env or f"TOKENPAK_SPEND_GUARD_{key}" in env:
            configured.add(attr)
    cfg.explicit_limits = tuple(name for name in _LIMIT_FIELDS if name in configured)
    percents = {name for name in cfg.explicit_limits if name.endswith("_percent")}
    cfg._set_names = tuple(sorted(given | percents))

    # Validation: percent values
    for pct_field in ("default_context_window_percent", "hard_stop_context_window_percent"):
        v = getattr(cfg, pct_field)
        if not isinstance(v, int) or v < 0 or v > 100:
            raise ValueError(f"spend_guard.{pct_field} must be an integer in [0, 100]; got {v!r}")
    if cfg.default_context_window_percent > cfg.hard_stop_context_window_percent:
        raise ValueError(
            "spend_guard.default_context_window_percent "
            f"({cfg.default_context_window_percent}) must be <= "
            "spend_guard.hard_stop_context_window_percent "
            f"({cfg.hard_stop_context_window_percent})"
        )

    # Backward-compat: any explicit legacy-dollar-field setting engages the
    # dollar plane for that profile and emits a DeprecationWarning. The
    # values still work — the dollar plane remains reachable as
    # an opt-in profile override.
    if legacy_dollar_set_via:
        cfg.dollar_cap_enabled_by_default = True
        fields_str = ", ".join(
            f"{name} (via {src})" for name, src in sorted(legacy_dollar_set_via.items())
        )
        warnings.warn(
            "TokenPakGuard: legacy dollar-denominated configuration is "
            "deprecated. The canonical default basis is context-window % "
            "(default 90% block / 100% hard stop). The "
            f"following dollar field(s) remain reachable as opt-in: {fields_str}. "
            "Migrate to default_context_window_percent / "
            "hard_stop_context_window_percent where possible.",
            DeprecationWarning,
            stacklevel=2,
        )

    # A hold above the built-in hard stop raises it, and a hard stop of 0 becomes the hold.
    # A hard stop that the user wrote is never raised, in tokens or dollars: the hold can
    # come from another place than the user expects, and the stricter one counts.
    if not cfg.user_hard_block_tokens:
        cfg.hard_block_tokens = max(cfg.hard_block_tokens, cfg.block_tokens)
    validate_accounting_basis(cfg)
    return cfg


def low_hard_stops(cfg: SpendGuardConfig) -> list[tuple[str, str]]:
    """The name of each hard stop that is below its hold, and what that does."""
    return [
        (
            hard,
            f"{getattr(cfg, hard):,} is below {hold} ({getattr(cfg, hold):,}) and counts as "
            "written: requests between the two are refused, not held.",
        )
        for hard, hold in (
            ("hard_block_tokens", "block_tokens"),
            ("hard_block_cost_usd", "block_cost_usd"),
        )
        if 0 < getattr(cfg, hard) < getattr(cfg, hold)
    ]


def validate_accounting_basis(cfg: SpendGuardConfig) -> None:
    """A token-only domain cannot silently drop an engaged monetary cap."""
    import math

    if cfg.accounting_basis not in ("priced_usage", "provider_tokens"):
        raise ValueError("unsupported spend guard accounting basis")
    if cfg.accounting_basis != "provider_tokens":
        return
    if not (cfg.enabled and cfg.reservations_enabled and cfg.rolling_caps_enabled):
        raise ValueError("provider-token accounting requires enabled durable rolling caps")
    monetary = (
        cfg.rolling_caps_per_agent_max_cost_usd,
        cfg.rolling_caps_per_fleet_max_cost_usd,
        cfg.block_cost_usd,
        cfg.hard_block_cost_usd,
        cfg.session_block_cost_usd,
    )
    if (
        cfg.dollar_cap_enabled_by_default
        or cfg.default_dollar_cap is not None
        or any(
            type(value) not in (int, float) or not math.isfinite(value) or value != 0
            for value in monetary
        )
    ):
        raise ValueError("provider-token accounting cannot enforce monetary caps")
    if (
        type(cfg.rolling_caps_per_fleet_max_tokens_total) is not int
        or cfg.rolling_caps_per_fleet_max_tokens_total <= 0
    ):
        raise ValueError("provider-token accounting requires an overall total-token cap")


# ---------------------------------------------------------------------------
# Decision engine
# ---------------------------------------------------------------------------


def _effective_warn_tokens(cfg: SpendGuardConfig, model_max_context_tokens: Optional[int]) -> int:
    """Token threshold of the advisory warn band for this request.

    An explicitly configured ``warn_tokens`` (or any value other than the
    default) is used as given. Otherwise a known, positive integer context
    window scales the band to ``_WARN_CONTEXT_RATIO`` of that window; an
    unknown or malformed window keeps the fixed default.
    """
    configured = cfg.warn_tokens
    if cfg.warn_tokens_explicit is True or configured != _DEFAULT_WARN_TOKENS:
        return configured
    if type(model_max_context_tokens) is not int or model_max_context_tokens <= 0:
        return configured
    numerator, denominator = _WARN_CONTEXT_RATIO
    return model_max_context_tokens * numerator // denominator


def _warn_limit(
    cfg: SpendGuardConfig, window: Optional[int], cost: int | float, tokens: int, batch: bool
) -> Optional[_explain.Limit]:
    """The warning level that a request reached. The one in dollars comes first."""
    if cfg.warn_cost_usd > 0 and cost >= _micros(cfg.warn_cost_usd):
        return _explain.of_setting(cfg, "warn_cost_usd", cost)
    level = _effective_warn_tokens(cfg, window)
    numerator, denominator = _WARN_CONTEXT_RATIO
    return _explain.of_setting(
        cfg,
        "warn_tokens",
        tokens,
        value=level,
        window=window,
        percent=None if level == cfg.warn_tokens else 100 * numerator // denominator,
        batch=batch,
    )


def _user_fixed_limits(
    cfg: SpendGuardConfig, model: str, window: Optional[int]
) -> tuple[Optional[int], Optional[int]]:
    """The hold and the hard stop of the user that count beside a known window.

    Each is None when it does not count. They are limits of input plus output. A
    hard stop of 0 is off. When one is set but unreadable, the built-in value stands
    for each that the user did not set.
    """
    from ._context_window import keeps_fixed_limits

    hold, hard = cfg.user_block_tokens, cfg.user_hard_block_tokens
    if cfg.fixed_limit_unreadable:
        hold = cfg.block_tokens if hold is None else hold
        hard = cfg.hard_block_tokens if hard is None else hard
    if hard is not None and hard <= 0:
        hard = None
    if (hold is None and hard is None) or not window or window <= 0:
        return None, None
    return (hold, hard) if keeps_fixed_limits(model) else (None, None)


def decide(
    estimate: RiskEstimate,
    cfg: Optional[SpendGuardConfig] = None,
    tip: Optional[TIPDirective] = None,
    *,
    session_running_cost_usd: float = 0.0,
    model_max_context_tokens: Optional[int] = None,
    context_soft_approved: bool = False,
    request_soft_approved: bool = False,
    _one: Optional[RiskEstimate] = None,
) -> PreflightDecision:
    """Compare the estimate to thresholds and return a verdict.

    An allowance for a file or image whose size the request does not show
    counts in every check that approval can release and in every cumulative
    dollar cap. It does not count in the hard stops of 1 and 2: a guess may ask
    for approval, but it may not refuse a request with no way to send it. A
    request that reaches a hard stop only with its allowance asks instead.

    The estimate of encrypted reasoning is most often too high. It counts in all
    checks of this function but one kind: a hard stop by tokens leaves it out.

    Order of checks (most specific first):

    1. **Context-window-% hard stop** (canonical) — projected
       input tokens ≥ ``hard_stop_context_window_percent`` × max-context.
       NOT bypassable. Fires regardless of any ``[TPK: ...]`` directive.
    2. Legacy hard-block bands (dollar + token-fallback) — when the dollar
       plane is engaged or the model's context window is unknown. Also
       immutable. For GPT-5 and later models with a known window, the
       token limits that the user set count here and in 5 too.
    3. Session-cumulative cap, then any TPK-declared ceiling. Approval
       never lifts the session cap.
    4. **Context-window-% soft block** (canonical) — projected
       input tokens ≥ ``default_context_window_percent`` × max-context.
       Bypassable by Yes/``[TPK: allow=once]``.
    5. Legacy block band — dollar (when engaged) + token-fallback (when
       context unknown). A one-request approval lifts these soft bands;
       persistent context grants do not.
    6. ``warn`` — advisory only.
    7. ``allow`` — default.

    The canonical default basis is context-window utilisation %. Dollar
    bands stay reachable as an opt-in profile override.

    A batch has one cost, and each request in it has a context window of its own.
    So the checks of 1, 4, 5 and 6 that compare tokens read its largest requests.
    The body as one request has a verdict too. The strictest verdict counts.
    """
    if cfg is None:
        cfg = load_config()
    largest = getattr(estimate, "_largest", ())
    if largest and _one is None:
        from ._context_window import get_model_max_context

        views = [(estimate, get_model_max_context(one.model), one) for one in largest]
        if estimate._whole is not None:
            views.append((estimate._whole, model_max_context_tokens, estimate._whole))
        verdicts = [
            decide(
                risk,
                cfg,
                tip,
                session_running_cost_usd=session_running_cost_usd,
                model_max_context_tokens=window,
                context_soft_approved=context_soft_approved,
                request_soft_approved=request_soft_approved,
                _one=one,
            )
            for risk, window, one in views
        ]
        order = ("allow", "warn", "block", "hard_block")
        strictest = max(
            verdicts, key=lambda v: (order.index(v.decision), not v.requires_approval, v.approved)
        )
        # A refusal shows the numbers that it compared. All else counts the whole cost.
        sent = strictest.decision in ("allow", "warn")
        return replace(strictest, risk=estimate) if sent else strictest
    one = _one or estimate

    cost = _micros(estimate.projected_cost_usd)
    total_tokens = estimate.projected_input_tokens + estimate.projected_output_tokens
    tokens = one.projected_input_tokens + one.projected_output_tokens
    # Context-window-% denominator is the projected INPUT (the request
    # context the model receives), not input+output. Output tokens are
    # produced by the model and don't push past the context window.
    input_tokens = one.projected_input_tokens
    allowance = one.unreadable_input_tokens
    encrypted = getattr(one, "encrypted_reasoning_tokens", 0)
    # What a hard stop by tokens compares leaves out both.
    uncertain = allowance + encrypted
    cost_without = cost
    if encrypted:
        cost_without -= _micros(
            _cost((estimate.encrypted_reasoning_tokens, estimate.rates.get("input", 0.0)))
        )
    user_hold, user_hard = _user_fixed_limits(cfg, one.model, model_max_context_tokens)

    # Resolve the effective LEGACY block-tokens band (advisory fallback for
    # the case where the model's max context window is unknown).
    derived_block_tokens = derive_block_threshold(
        model_max_context_tokens,
        ratio=DEFAULT_BLOCK_RATIO,
        fallback_tokens=cfg.block_tokens,
    )
    if derived_block_tokens is None:
        effective_block_tokens = cfg.hard_block_tokens
        threshold_source = "block_tokens_unresolved"
    elif model_max_context_tokens is not None and model_max_context_tokens > 0:
        effective_block_tokens = min(derived_block_tokens, cfg.hard_block_tokens)
        threshold_source = "block_tokens_dynamic"
    else:
        effective_block_tokens = min(derived_block_tokens, cfg.hard_block_tokens)
        threshold_source = "block_tokens_fallback"

    # Resolve context-window-% thresholds in absolute tokens, when the
    # model's max context window is known. When unknown, both percent
    # checks degrade to the legacy token-band fallback below.
    pct_block_tokens: Optional[int] = None
    pct_hard_stop_tokens: Optional[int] = None
    if model_max_context_tokens is not None and model_max_context_tokens > 0:
        pct_block_tokens = int(
            model_max_context_tokens * cfg.default_context_window_percent / 100.0
        )
        pct_hard_stop_tokens = int(
            model_max_context_tokens * cfg.hard_stop_context_window_percent / 100.0
        )

    # How the texts name what a hard stop by tokens compares.
    hard_part: dict[str, Any] = {
        "batch": one is not estimate,
        "left_out": "uncertain_input" if uncertain else "",
    }

    # 1. Context-window-% hard stop — canonical absolute ceiling.
    #    No TPK/Yes/bypass crosses it. Fires before any TPK processing.
    if pct_hard_stop_tokens is not None and input_tokens - uncertain >= pct_hard_stop_tokens:
        return PreflightDecision(
            decision="hard_block",
            reason="projected_exceeds_context_window_hard_stop",
            requires_approval=False,
            threshold_hit=(
                f"hard_stop_context_window_percent>={cfg.hard_stop_context_window_percent}"
                f" max_context={model_max_context_tokens}"
                f" projected_input={input_tokens}"
            ),
            risk=estimate,
            _limit=_explain.of_setting(
                cfg,
                "hard_stop_context_window_percent",
                input_tokens - uncertain,
                value=pct_hard_stop_tokens,
                window=model_max_context_tokens,
                **hard_part,
            ),
        )

    # 2. Legacy hard-block bands. Dollar plane only engages when the
    #    operator explicitly configured it (>= 0.0 is the disabled state).
    if cfg.hard_block_cost_usd > 0 and _readable_micros(estimate) >= _micros(
        cfg.hard_block_cost_usd
    ):
        return PreflightDecision(
            decision="hard_block",
            reason="projected_cost_exceeds_hard_block",
            requires_approval=False,
            threshold_hit=f"hard_block_cost_usd>={cfg.hard_block_cost_usd}",
            risk=estimate,
            _limit=_explain.of_setting(
                cfg,
                "hard_block_cost_usd",
                _readable_micros(estimate),
                left_out="allowance" if estimate.unreadable_input_tokens else "",
            ),
        )
    # Token-band hard-block fires only when the model context is unknown
    # (otherwise the context-window-% hard stop above is the ceiling). The
    # token-band ceiling is intentionally a FALLBACK — it protects the
    # single-runaway-prompt case the % basis can't see. For frontier
    # models with known contexts, the % basis is the canonical defense
    # and the token-band ceiling would otherwise pin the user to a
    # sub-context cap. A limit that the user set for a GPT-5 or later model
    # is that cap on purpose.
    hard_tokens = cfg.hard_block_tokens if pct_hard_stop_tokens is None else user_hard
    if hard_tokens is not None and hard_tokens > 0 and tokens - uncertain >= hard_tokens:
        return PreflightDecision(
            decision="hard_block",
            reason="projected_tokens_exceed_hard_block",
            requires_approval=False,
            threshold_hit=f"hard_block_tokens>={hard_tokens}",
            risk=estimate,
            _limit=_explain.of_setting(
                cfg, "hard_block_tokens", tokens - uncertain, value=hard_tokens, **hard_part
            ),
        )

    # 5a. Session-cumulative dollar defense (legacy; opt-in by default).
    if cfg.session_block_cost_usd > 0:
        session_total_after = _micros(session_running_cost_usd) + cost
        if session_total_after >= _micros(cfg.session_block_cost_usd):
            return PreflightDecision(
                decision="block",
                reason="session_cumulative_cost_exceeded",
                requires_approval=False,
                threshold_hit=(
                    f"session_block_cost_usd>={cfg.session_block_cost_usd}"
                    f" running={session_running_cost_usd:.2f}"
                ),
                risk=estimate,
                _limit=_explain.of_setting(
                    cfg,
                    "session_block_cost_usd",
                    session_total_after,
                    used=_micros(session_running_cost_usd),
                ),
            )

    # Persistent grants retain their context-percent scope. One-request
    # approvals also release the legacy soft bands, after all hard caps.
    context_scope = tip is not None and bool(
        tip.bypass or tip.allow_scope or tip.max_cost_usd is not None or tip.max_tokens is not None
    )
    if context_scope:
        # A token-only domain has no price to compare with a dollar limit.
        priced = cfg.accounting_basis != "provider_tokens"
        cost_ok = tip.max_cost_usd is None or (priced and cost <= _micros(tip.max_cost_usd))
        tokens_ok = tip.max_tokens is None or total_tokens <= tip.max_tokens
        if not cost_ok or not tokens_ok:
            return PreflightDecision(
                decision="block",
                reason="projected_exceeds_tip_ceiling"
                if cost_ok or priced
                else "tip_dollar_limit_unavailable",
                requires_approval=True,
                threshold_hit="tip_ceiling",
                risk=estimate,
                held_by_encrypted_reasoning=bool(encrypted)
                and (tip.max_tokens is None or total_tokens - encrypted <= tip.max_tokens)
                and (
                    tip.max_cost_usd is None
                    or (priced and cost_without <= _micros(tip.max_cost_usd))
                ),
                _limit=_explain.of_directive(
                    tip, total_tokens, cost, tokens_ok=tokens_ok, priced=priced
                ),
            )
        context_scope = tip.bypass or not tip.limit_only

    # An approval with a limit that nobody can read must not send without a limit. Another
    # limit comes first, because above that one a readable limit does not help.
    if tip and tip.unread_max and (context_scope or context_soft_approved):
        return PreflightDecision(
            decision="block",
            reason="tip_limit_unreadable",
            requires_approval=True,
            threshold_hit="tip_ceiling",
            risk=estimate,
            _limit=_explain.Limit(
                "directive", "cost_usd", "directive", None, unreadable=tip.unread_max
            ),
        )

    request_soft_approved = request_soft_approved or (
        tip is not None
        and context_scope
        and tip.allow_scope not in ("15m", "session")
        and not (
            tip.bypass and (tip.limit_only or (tip.max_cost_usd is None and tip.max_tokens is None))
        )
    )

    # 4. Context-window-% soft block (canonical). An operator can set it above
    #    the hard stop; then an allowance asks at the hard stop.
    pct_setting = "default_context_window_percent"
    if pct_block_tokens is not None and pct_hard_stop_tokens is not None and uncertain:
        if pct_hard_stop_tokens < pct_block_tokens:
            pct_setting = "hard_stop_context_window_percent"
        pct_block_tokens = min(pct_block_tokens, pct_hard_stop_tokens)
    over = pct_block_tokens is not None and input_tokens >= pct_block_tokens
    approved = over
    if over and not (context_scope or context_soft_approved or request_soft_approved):
        return PreflightDecision(
            decision="block",
            reason="projected_exceeds_context_window_percent",
            requires_approval=True,
            threshold_hit=(
                f"default_context_window_percent>={cfg.default_context_window_percent}"
                f" max_context={model_max_context_tokens}"
                f" projected_input={input_tokens}"
            ),
            risk=estimate,
            held_by_encrypted_reasoning=input_tokens - encrypted < (pct_block_tokens or 0),
            _limit=_explain.of_setting(
                cfg,
                pct_setting,
                input_tokens,
                value=pct_block_tokens,
                window=model_max_context_tokens,
                batch=one is not estimate,
            ),
        )

    # 5a'. The hard dollar stop, reached only with the allowance.
    over = cfg.hard_block_cost_usd > 0 and cost >= _micros(cfg.hard_block_cost_usd)
    approved = approved or over
    if over and not request_soft_approved:
        return PreflightDecision(
            decision="block",
            reason="projected_cost_exceeded",
            requires_approval=True,
            threshold_hit=f"hard_block_cost_usd>={cfg.hard_block_cost_usd}",
            risk=estimate,
            held_by_encrypted_reasoning=cost_without < _micros(cfg.hard_block_cost_usd),
            _limit=_explain.of_setting(cfg, "hard_block_cost_usd", cost),
        )

    # 5b. Legacy dollar block band (opt-in).
    over = cfg.block_cost_usd > 0 and cost >= _micros(cfg.block_cost_usd)
    approved = approved or over
    if over and not request_soft_approved:
        return PreflightDecision(
            decision="block",
            reason="projected_cost_exceeded",
            requires_approval=True,
            threshold_hit=f"block_cost_usd>={cfg.block_cost_usd}",
            risk=estimate,
            held_by_encrypted_reasoning=cost_without < _micros(cfg.block_cost_usd),
            _limit=_explain.of_setting(cfg, "block_cost_usd", cost),
        )

    # 5c. Legacy token-band block — advisory fallback. Engaged only when
    #     the context-window-% basis didn't have a known max-context to
    #     denominate against (otherwise pct_block_tokens above handles it),
    #     or with a limit that the user set for a GPT-5 or later model. An
    #     uncertain part that reaches the user's hard stop asks here too.
    hold_tokens: Optional[int] = effective_block_tokens
    hold_setting = (
        "block_tokens" if effective_block_tokens == derived_block_tokens else "hard_block_tokens"
    )
    if pct_block_tokens is not None:
        hold_tokens = min((n for n in (user_hold, user_hard) if n is not None), default=None)
        threshold_source = "block_tokens" if hold_tokens == user_hold else "hard_block_tokens"
        hold_setting = threshold_source
    over = hold_tokens is not None and tokens >= hold_tokens
    approved = approved or over
    if over and not request_soft_approved:
        return PreflightDecision(
            decision="block",
            reason="projected_tokens_exceeded",
            requires_approval=True,
            threshold_hit=(
                f"{threshold_source}>={hold_tokens}"
                + (f" max_context={model_max_context_tokens}" if model_max_context_tokens else "")
            ),
            risk=estimate,
            held_by_encrypted_reasoning=tokens - encrypted < (hold_tokens or 0),
            _limit=_explain.of_setting(
                cfg, hold_setting, tokens, value=hold_tokens, batch=one is not estimate
            ),
        )

    if context_scope:
        return PreflightDecision(
            decision="allow",
            reason="tip_bypass_within_ceiling",
            requires_approval=False,
            threshold_hit="tip_directive",
            risk=estimate,
            approved=approved,
        )

    # 6. Warn band — advisory only.
    if (
        cfg.warn_cost_usd > 0 and cost >= _micros(cfg.warn_cost_usd)
    ) or tokens >= _effective_warn_tokens(cfg, model_max_context_tokens):
        return PreflightDecision(
            decision="warn",
            reason="projected_in_warn_band",
            requires_approval=False,
            threshold_hit="warn_band",
            risk=estimate,
            approved=approved,
            _limit=_warn_limit(cfg, model_max_context_tokens, cost, tokens, one is not estimate),
        )

    # 7. Allow
    return PreflightDecision(
        decision="allow",
        reason="under_thresholds",
        requires_approval=False,
        threshold_hit=None,
        risk=estimate,
        approved=approved,
    )
