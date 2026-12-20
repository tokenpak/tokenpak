# SPDX-License-Identifier: Apache-2.0
"""What the prompt and tool hooks of all clients need for the daily budget."""

from __future__ import annotations

__all__: list[str] = []

import datetime
import math
import os

from tokenpak.companion import _sqlite
from tokenpak.companion import config as _config


def daily_budget() -> tuple[float, str]:
    """The daily budget in USD, 0 for no limit, and what is wrong with the setting."""
    raw = os.environ.get("TOKENPAK_COMPANION_BUDGET", "").strip()
    try:
        value = float(raw or 0)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        return 0.0, f"TOKENPAK_COMPANION_BUDGET is not an amount, so there is no limit: {raw!r}"
    return value, ""


def lock_wait_ms() -> int:
    """How long a hook waits for another writer. The client stops a slow hook."""
    raw = os.environ.get("TOKENPAK_COMPANION_SQLITE_BUSY_MS", "")
    return min(int(raw), 4000) if raw.isascii() and raw.isdecimal() else 1000


def spent_today() -> float:
    """Cost of all sessions today: the recorded cost of a session, or its estimate."""
    directory = _config.journal_write_dir()
    older = []
    if not os.environ.get("TOKENPAK_HOME", "").strip():
        # An older installation has its history in the old home directory.
        older = [path / "budget.db" for path in _config.journal_read_dirs() if path != directory]
    return _sqlite.daily_spend_with_pending(
        directory / "budget.db", directory, datetime.date.today().isoformat(), older=older
    )


def exceeded(spent: float, budget: float) -> str:
    return f"tokenpak: budget exceeded (${spent:.2f} / ${budget:.2f} daily)"
