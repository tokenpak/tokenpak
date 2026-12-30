# SPDX-License-Identifier: Apache-2.0
"""Only a request of which nothing left this host is recorded as unsent."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

from .test_gpt_reservations import home, monitor  # noqa: F401

NOT_REACHED = httpx.ConnectError("refused"), None
NO_TIME = httpx.ConnectTimeout("no connection"), None
UNKNOWN = httpx.ReadTimeout("no answer"), None
LOST = httpx.ReadError("lost"), None
# With an answer the same type of error came later, so the provider got the request.
ANSWERED = httpx.ConnectError("late"), httpx.Response(200)
REFUSED = None  # An answer such as HTTP 429: no error.


@pytest.mark.parametrize(
    "sends,row,hold",
    [
        ([], (0, "unsent"), "released"),
        ([NOT_REACHED], (0, "unsent"), "released"),
        ([NOT_REACHED, NO_TIME], (0, "unsent"), "released"),
        ([UNKNOWN], (1, "awaiting_usage"), "active"),
        ([ANSWERED], (1, "awaiting_usage"), "active"),
        ([NOT_REACHED, LOST], (2, "awaiting_usage"), "active"),
        # The provider got the first one. The hold ends as before, and the count stays.
        ([REFUSED, NOT_REACHED], (2, "awaiting_usage"), "released"),
        ([REFUSED], (1, "awaiting_usage"), "active"),
    ],
)
def test_a_sent_request_is_never_recorded_as_unsent(home, monitor, sends, row, hold):  # noqa: F811
    guard = home / "guard.db"
    (home / "config.yaml").write_text(
        f"tokenpak_guard: {{reservations_enabled: true, "
        f"audit_db_path: {json.dumps(str(guard))}}}\n",
        encoding="utf-8",
    )
    owner = SimpleNamespace(
        _guard_serving_basis=None, _guard_snapshot_owner_id="owner", monitor=monitor
    )
    accounting = RequestAccounting(owner, {"X-TokenPak-Session": "s"})
    body = {"model": "gpt-4o", "max_output_tokens": 9, "input": "hello"}
    refusal = accounting.admit(
        json.dumps(body).encode(), "gpt-4o", "r", {"X-TokenPak-Session": "s"}
    )
    assert refusal is None
    for failure in sends:
        accounting.before_send()
        if failure is not None:
            accounting.send_failed(*failure)
    accounting.finish()
    accounting.finish()
    with closing(sqlite3.connect(guard)) as conn:
        found = conn.execute("SELECT attempts, state FROM budget_guard_coverage").fetchall()
        holds = conn.execute("SELECT status FROM budget_reservations").fetchall()
    assert (found, holds) == ([row], [(hold,)])
