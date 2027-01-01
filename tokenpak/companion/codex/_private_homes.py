# SPDX-License-Identifier: Apache-2.0
"""Whether this computer can have a private Codex home (``workspace`` and ``isolated``).

Native Windows cannot. A normal user may not make the link to the one sign-in
there, Python cannot check who owns or may open a folder, and nothing proves that
no Codex uses a home before a clean-up deletes it. So these modes are refused
before TokenPak sets up a Codex home. Only the default mode works there.
"""

from __future__ import annotations

import os

__all__: list[str] = []

ENV_SESSION_MODE = "TOKENPAK_CODEX_SESSION_MODE"
_PRIVATE_MODES = ("workspace", "isolated")
_WINDOWS = os.name == "nt"


def refusal(mode: str | None = None) -> str | None:
    """Why the private home of *mode*, or of the environment, cannot be, or None.

    An unknown mode is not judged here: ``session_home.resolve_mode`` refuses it.
    """
    mode = os.environ.get(ENV_SESSION_MODE) if mode is None else mode
    if not _WINDOWS or mode not in _PRIVATE_MODES:
        return None
    return (
        f"{ENV_SESSION_MODE}={mode} does not work on Windows. Remove {ENV_SESSION_MODE} to use "
        "the default mode, which can run several Codex sessions at once."
    )


def require(mode: str) -> None:
    """Refuse a private home on Windows before any part of it exists."""
    if reason := refusal(mode):
        raise RuntimeError(reason)
