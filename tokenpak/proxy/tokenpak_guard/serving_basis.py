# SPDX-License-Identifier: Apache-2.0
"""Immutable accounting intent for one serving proxy generation."""

from __future__ import annotations

from dataclasses import dataclass

from .policy import _coerce_bool_strict, merged_guard_config_section, resolve_guard_env

__all__ = [
    "ServingBasis",
    "capture_serving_basis",
    "check_environment",
    "check_policy",
    "explicitly_disabled",
]

_BASIS_CANONICAL_ENV = "TOKENPAK_GUARD_ACCOUNTING_BASIS"
_BASIS_LEGACY_ENV = "TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS"
_SWITCH_PAIRS: tuple[tuple[str, str], ...] = (
    ("TOKENPAK_GUARD_ENABLED", "TOKENPAK_SPEND_GUARD_ENABLED"),
    ("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED"),
)


def _basis(value):
    if type(value) is not str or value not in ("priced_usage", "provider_tokens"):
        raise ValueError("unsupported accounting basis")
    return value


def explicitly_disabled() -> bool:
    for canonical, legacy in _SWITCH_PAIRS:
        raw_val, matched_key = resolve_guard_env(canonical, legacy)
        if matched_key is not None and not _coerce_bool_strict(raw_val, name=matched_key):
            return True
    return False


@dataclass(frozen=True)
class ServingBasis:
    accounting_basis: str

    def __post_init__(self):
        _basis(self.accounting_basis)


def check_environment(intent: ServingBasis | None = None) -> None:
    """No config I/O: disabled switches cannot erase a captured token basis."""
    raw_basis, matched_basis = resolve_guard_env(_BASIS_CANONICAL_ENV, _BASIS_LEGACY_ENV)
    explicit = _basis(raw_basis) if matched_basis is not None else None
    if intent is not None and explicit is not None and explicit != intent.accounting_basis:
        raise ValueError("accounting basis changed; start a new serving generation")
    selected = intent.accounting_basis if intent is not None else explicit
    if selected == "provider_tokens" and explicitly_disabled():
        raise ValueError("provider-token accounting requires enabled guard and reservations")


def check_policy(config, intent: ServingBasis | None) -> None:
    if intent is not None and config.accounting_basis != intent.accounting_basis:
        raise ValueError("accounting basis changed; start a new serving generation")


def capture_serving_basis() -> ServingBasis:
    """Resolve once before listening, using the guard's path and precedence.

    Missing/malformed legacy files did not prevent disabled forwarding. Keep
    that behavior when no token declaration is known, without moving reads to
    requests. A parsed declaration is validated outside the decoder fallback.
    """
    from tokenpak.core import config_loader
    from tokenpak.proxy.guard_snapshot_endpoint import _raw_config

    from .policy import load_config

    raw_basis, matched_basis = resolve_guard_env(_BASIS_CANONICAL_ENV, _BASIS_LEGACY_ENV)
    explicit = _basis(raw_basis) if matched_basis is not None else None
    if explicit is not None:
        check_environment(ServingBasis(explicit))
    yaml_error = getattr(getattr(config_loader, "_yaml", None), "YAMLError", ValueError)
    try:
        raw = _raw_config()
    except (FileNotFoundError, ValueError, UnicodeError, yaml_error):
        if explicit == "provider_tokens":
            raise
        raw = {}
    sections = merged_guard_config_section(raw)
    selected = _basis(
        explicit if explicit is not None else sections.get("accounting_basis", "priced_usage")
    )
    intent = ServingBasis(selected)
    check_environment(intent)
    if selected == "provider_tokens":
        # Validate known token intent with the full policy. No error here may
        # be caught and converted to a legacy priced default.
        check_policy(load_config(raw_config=raw), intent)
    return intent
