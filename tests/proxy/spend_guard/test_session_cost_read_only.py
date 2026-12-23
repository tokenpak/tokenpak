# SPDX-License-Identifier: Apache-2.0
"""Reading the cost of a session never makes a database."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tokenpak.proxy.tokenpak_guard.session_state import session_cumulative_cost


def test_file_that_goes_before_the_read_is_not_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "monitor.db"
    monkeypatch.setattr(Path, "exists", lambda _self: True)  # It was there a moment ago.
    # Nobody measured a cost of zero here, so the cap refuses this request.
    with pytest.raises(sqlite3.OperationalError):
        session_cumulative_cost("s", monitor_db_path=str(path))
    monkeypatch.undo()
    assert not path.exists()
    assert session_cumulative_cost("s", monitor_db_path=str(path)) == 0.0
