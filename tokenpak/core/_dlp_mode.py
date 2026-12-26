# SPDX-License-Identifier: Apache-2.0
"""Core fail-closed DLP scanner mode constants and validation."""

from __future__ import annotations

__all__: list[str] = []

VALID_DLP_MODES: frozenset[str] = frozenset({"block", "redact", "warn"})
DEFAULT_DLP_MODE: str = "block"


class InvalidDLPModeError(ValueError):
    """Raised when an unknown or malformed DLP scanner mode is configured."""


def normalize_dlp_mode(raw: object, *, source: str = "TOKENPAK_DLP_MODE") -> str:
    """Validate and normalize a DLP scanner mode fail-closed.

    Valid modes (``block``, ``redact``, ``warn``) are stripped and lowercased.
    Any unknown, empty, or non-string value raises :class:`InvalidDLPModeError`
    and never falls back to ``warn``.
    """
    if not isinstance(raw, str):
        raise InvalidDLPModeError(
            f"Invalid DLP mode in {source}: expected one of block, redact, warn."
        )
    normalized = raw.strip().lower()
    if normalized not in VALID_DLP_MODES:
        shown = repr(normalized[:32])
        raise InvalidDLPModeError(
            f"Unknown DLP mode {shown} in {source}. Valid modes: block, redact, warn."
        )
    return normalized
