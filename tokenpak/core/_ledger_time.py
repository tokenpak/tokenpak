# SPDX-License-Identifier: Apache-2.0
"""How to read ``requests.timestamp`` in ``monitor.db``.

Every TokenPak release stamps a request with ``datetime.now().isoformat()``:
the local wall clock, a ``T`` separator and no zone. SQLite's own
``datetime('now')`` is UTC with a space separator, and a value with ``Z`` or
an offset names its zone. Comparing one shape with the clock of another moves
a time window by the UTC offset of the host, so each reader that filters or
ages requests goes through this module.

A local wall clock repeats one hour when daylight saving time ends. Rows from
that hour cannot be told apart and are read as the first pass.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

# Python cannot convert local times close to the epoch on every platform, and
# no request is older. An earlier cutoff selects the whole history.
_EARLIEST = 86_400.0


def request_epoch(value: object) -> float | None:
    """Return the Unix time of a recorded timestamp, or ``None`` if unreadable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if parsed.tzinfo is None and text[10:11] == " ":
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def requests_since(
    seconds: float, *, column: str = "timestamp", now: float | None = None
) -> tuple[str, list[str]]:
    """Return an SQL condition and its parameters for the last ``seconds``.

    The first comparison is a plain lower bound, so an index on the column
    still limits the scan. The second one applies the exact cutoff for the
    shape of each row.
    """
    try:
        cutoff = float((time.time() if now is None else now) - seconds)
    except OverflowError:
        cutoff = 0.0
    if not cutoff > _EARLIEST:
        return f"{column} IS NOT NULL", []
    local = datetime.fromtimestamp(cutoff).strftime("%Y-%m-%dT%H:%M:%S")
    utc = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    condition = (
        f"({column} >= ? AND {column} >= CASE WHEN SUBSTR({column}, 11, 1) = 'T' THEN ? ELSE ? END)"
    )
    return condition, [min(local, utc), local, utc]
