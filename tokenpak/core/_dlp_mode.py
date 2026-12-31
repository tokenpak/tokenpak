# SPDX-License-Identifier: Apache-2.0
"""Core fail-closed DLP scanner mode constants and validation."""

from __future__ import annotations

__all__: list[str] = []

#: ``block-keys`` refuses complete provider keys and private key blocks, and warns about the rest.
_DLP_MODES = ("block-keys", "block", "redact", "warn")
VALID_DLP_MODES: frozenset[str] = frozenset(_DLP_MODES)
DEFAULT_DLP_MODE: str = "block-keys"
_VALID_MODES_TEXT = f"Valid modes: {', '.join(_DLP_MODES)}."
#: The answer to a request while the mode is wrong.
_INVALID_DLP_MODE = (
    f"Request blocked: invalid DLP scanner mode configured (fail-closed). {_VALID_MODES_TEXT} "
    "An empty value is not valid: remove TOKENPAK_DLP_MODE or security.dlp_mode "
    "to use the default."
)


class InvalidDLPModeError(ValueError):
    """Raised when an unknown or malformed DLP scanner mode is configured."""


class _CredentialRefused(ValueError):
    """A text that is not stored or sent. The message names the rule, never the secret."""


def normalize_dlp_mode(raw: object, *, source: str = "TOKENPAK_DLP_MODE") -> str:
    """Validate and normalize a DLP scanner mode fail-closed.

    Valid modes (``block-keys``, ``block``, ``redact``, ``warn``) are stripped and lowercased.
    Any unknown, empty, or non-string value raises :class:`InvalidDLPModeError`
    and never falls back to ``warn``.
    """
    if not isinstance(raw, str):
        raise InvalidDLPModeError(f"Invalid DLP mode in {source}. {_VALID_MODES_TEXT}")
    normalized = raw.strip().lower()
    if not normalized:
        raise InvalidDLPModeError(
            f"The DLP mode in {source} is empty. {_VALID_MODES_TEXT} "
            f"Remove it to use the default ({DEFAULT_DLP_MODE})."
        )
    if normalized not in VALID_DLP_MODES:
        shown = repr(normalized[:32])
        raise InvalidDLPModeError(f"Unknown DLP mode {shown} in {source}. {_VALID_MODES_TEXT}")
    return normalized
