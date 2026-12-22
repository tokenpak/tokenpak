"""Claude Code registry adapter for TokenPak.

Importing this package does **not** auto-register the adapter.  Call
:func:`register` explicitly, or install the adapter via the entry-points
mechanism so that :func:`tokenpak.core.extensions.discover` picks it up.

Example::

    from tokenpak.core.registry.claude_code import register
    register()
"""

import warnings

from tokenpak.core.registry.claude_code.adapter import ClaudeCodeAdapter
from tokenpak.core.registry.claude_code.config import ClaudeCodeConfig

__all__ = ["ClaudeCodeAdapter", "ClaudeCodeConfig", "register"]


def register() -> None:
    """Register a default :class:`ClaudeCodeAdapter` instance with the extensions registry.

    Deprecated: use :mod:`tokenpak.harnesses` instead. Retained for backward
    compatibility and may be removed in a future major release.
    """
    warnings.warn(
        "tokenpak.core.registry.claude_code.register() is deprecated and may be "
        "removed in a future major release; use tokenpak.harnesses instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    from tokenpak import extensions  # noqa: PLC0415 — lazy to avoid circular import

    extensions.register("claude-code", ClaudeCodeAdapter())
