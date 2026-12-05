# SPDX-License-Identifier: Apache-2.0
"""Doctor's cached update-state branches."""

import pytest

from tokenpak import _update_cache
from tokenpak.cli.commands import doctor as doc
from tokenpak.core import _update_check
from tokenpak.core.runtime import update_pending


@pytest.fixture(autouse=True)
def no_pending_update(monkeypatch):
    monkeypatch.setattr(update_pending, "detect", lambda: update_pending.PendingUpdate())


def test_update_state_unknown_when_no_cache(monkeypatch):
    """AC-L4-3: empty cache → 'unknown' (no fabricated 'up to date')."""
    monkeypatch.setattr(_update_cache, "_update_nudge_opted_out", lambda: False)
    monkeypatch.setattr(_update_cache, "_read_update_cache", lambda: (0.0, None))
    state, latest = doc._update_state()
    assert state == "unknown"
    assert latest is None


def test_update_state_unknown_when_opted_out(monkeypatch):
    monkeypatch.setattr(_update_cache, "_update_nudge_opted_out", lambda: True)
    # Even if a cache exists, opt-out short-circuits to unknown (no probe).
    monkeypatch.setattr(_update_cache, "_read_update_cache", lambda: (1.0, "99.0.0"))
    state, _ = doc._update_state()
    assert state == "unknown"


def test_update_state_available_from_cache(monkeypatch):
    monkeypatch.setattr(_update_cache, "_update_nudge_opted_out", lambda: False)
    monkeypatch.setattr(_update_cache, "_read_update_cache", lambda: (1.0, "99.0.0"))
    state, latest = doc._update_state()
    assert state == "available"
    assert latest == "99.0.0"


def test_update_state_current_from_cache(monkeypatch):
    from tokenpak import __version__ as cur

    monkeypatch.setattr(_update_cache, "_update_nudge_opted_out", lambda: False)
    monkeypatch.setattr(_update_cache, "_read_update_cache", lambda: (1.0, cur))
    state, latest = doc._update_state()
    assert state == "current"
    assert latest == cur


def test_update_state_never_calls_network(monkeypatch):
    """The doctor update field must NOT issue a fresh blocking PyPI probe."""
    calls = []

    def _boom(*a, **k):  # pragma: no cover — must never be reached
        calls.append(True)
        raise AssertionError("_update_state issued a live network call")

    monkeypatch.setattr(_update_check, "fetch_latest_pypi_version", _boom)
    monkeypatch.setattr(_update_cache, "_update_nudge_opted_out", lambda: False)
    monkeypatch.setattr(_update_cache, "_read_update_cache", lambda: (1.0, "1.0.0"))
    # Should resolve from cache alone without raising.
    state, _ = doc._update_state()
    assert state in {"available", "current", "unknown"}
    assert calls == []
