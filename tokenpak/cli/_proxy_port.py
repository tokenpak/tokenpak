# SPDX-License-Identifier: Apache-2.0
"""Apply a saved port to existing CLI readers for the duration of a command."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

# The empty command shows uptime in the non-interactive overview.
_READERS = frozenset(
    {"", "status", "stats", "dashboard", "watch", "version", "integrate", "claude", "codex"}
)


def _saved_port() -> int | None:
    # Reading status must never migrate a legacy config or mutate the config
    # loader's cache. Limit the lookup to the selected profile when scoped.
    from tokenpak.core.config_loader import _deep_get, _load_yaml, config_read_path

    try:
        home = os.environ.get("TOKENPAK_HOME", "").strip()
        if home and not os.environ.get("TOKENPAK_CONFIG", "").strip():
            path = Path(home).expanduser() / "config.yaml"
        else:
            path = config_read_path()
        config = _load_yaml(str(path))
        raw = config.get("port")
        if raw is None:
            raw = _deep_get(config, "proxy.port")
        if isinstance(raw, (str, int)) and not isinstance(raw, bool):
            port = int(raw)
            if 1 <= port <= 65535:
                return port
    except Exception:
        # A malformed configuration must not prevent doctor/status from
        # running their own diagnostics.
        return None
    return None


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
