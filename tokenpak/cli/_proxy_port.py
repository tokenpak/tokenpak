# SPDX-License-Identifier: Apache-2.0
"""Apply the saved proxy port to environment-based CLI readers for one command.

The lookup itself lives in :mod:`tokenpak.core.runtime._proxy_port`, so that
start, restart, serve, stop and every reader resolve the same port.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from tokenpak.core.runtime._proxy_port import (
    DEFAULT_PORT,
    SavedPortError,
    checked_port,
    saved_port,
    selected_port,
)

__all__ = [
    "DEFAULT_PORT",
    "SavedPortError",
    "checked_port",
    "saved_port",
    "saved_proxy_port",
    "selected_port",
]

# Commands whose modules read TOKENPAK_PORT directly. The bare overview, the
# menu, status, cost, doctor and the update checks call the shared lookup
# themselves, so the bare command does not export the port into the commands
# that the menu starts (doctor would report it as a user setting).
_READERS = frozenset(
    {
        "status",
        "stats",
        "dashboard",
        "watch",
        "version",
        "integrate",
        "claude",
        "codex",
        "diagnose",
        "report",
        "check-alerts",
    }
)


def _saved_port() -> int | None:
    """Readers' form of :func:`saved_port`: never raises."""
    return saved_port(strict=False)


@contextmanager
def saved_proxy_port(argv: Sequence[str]) -> Iterator[None]:
    """Expose the saved default to environment-based readers for one invocation."""
    command = next((token for token in argv if token != "--no-tui"), "")
    previous = os.environ.get("TOKENPAK_PORT")
    if (
        command not in _READERS
        or any(flag in argv for flag in ("--help", "-h"))
        or (
            command == "stats"
            and any(a in ("--db", "--local") or a.startswith("--db=") for a in argv)
        )
        or (previous and previous.strip())
        or os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    ):
        yield
        return
    port = _saved_port()
    if port is None:
        yield
        return
    os.environ["TOKENPAK_PORT"] = str(port)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TOKENPAK_PORT", None)
        else:
            os.environ["TOKENPAK_PORT"] = previous
