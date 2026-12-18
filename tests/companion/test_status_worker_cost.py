# SPDX-License-Identifier: Apache-2.0
"""Work-count regressions for the launch-local status writer."""

import socket
from pathlib import Path

import pytest

from tokenpak.status import binding, snapshot, worker
from tokenpak.status.snapshot import StatusSnapshot


@pytest.fixture
def bound(tmp_path, monkeypatch):
    monkeypatch.setenv(binding.ENV, str(tmp_path))
    binding.write_session("session-one")
    monkeypatch.setattr(worker, "pending_version", lambda: "")
    monkeypatch.setattr(worker, "fetch_snapshot", lambda sid, *a, **kw: StatusSnapshot(sid, 100))
    return tmp_path


@pytest.mark.parametrize("entries", [0, 1000])
def test_refresh_does_not_enumerate_run_or_cache(bound, monkeypatch, entries):
    """Regression: each tick scanned every disposable-cache directory entry."""
    cache = bound / "status"
    cache.mkdir()
    for number in range(entries):
        (cache / f"unrelated-{number}.txt").touch()
    calls = []
    original = Path.iterdir

    def counted(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", counted)
    worker.refresh(bound, "http://127.0.0.1:1", "unknown")
    worker.refresh(bound, "http://127.0.0.1:1", "unknown")
    assert calls == []
    assert (cache / "session-one.json").is_file()


def test_refresh_removes_only_its_previous_session_pair(bound):
    worker.refresh(bound, "http://127.0.0.1:1", "unknown")
    cache = bound / "status"
    (cache / "other.json").write_text("retained")
    binding.write_session("session-two")
    worker.refresh(bound, "http://127.0.0.1:1", "unknown")
    assert not (cache / "session-one.json").exists()
    assert not (cache / "session-one.line").exists()
    assert (cache / "other.json").read_text() == "retained"
    assert (cache / "session-two.line").is_file()


@pytest.mark.parametrize("answered, reads", [(False, 1), (True, 6)])
def test_failed_read_waits_for_the_deadline(bound, monkeypatch, answered, reads):
    """Regression: a timed-out read started another one at the next activity."""
    calls = []

    def fetch(session, proxy, **kwargs):
        calls.append(session)
        if answered:
            return StatusSnapshot(session, 100)
        return snapshot.fetch_snapshot(session, proxy, timeout=0.05)

    polls = iter(range(6))
    stamps = iter(range(100))
    monkeypatch.setattr(worker, "fetch_snapshot", fetch)
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(worker.signal, "signal", lambda *args: None)
    monkeypatch.setattr(worker.os, "getppid", lambda: 4242)
    monkeypatch.setattr(worker.InputWatch, "stamp", lambda self: (next(stamps),))
    monkeypatch.setattr(worker.SessionLifetime, "alive", lambda self: next(polls, None) is not None)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        monkeypatch.setenv("TOKENPAK_FORECAST_PROXY", f"http://127.0.0.1:{silent.getsockname()[1]}")
        assert worker.main() == 0
    assert len(calls) == reads


def test_retry_starts_at_the_deadline(bound, monkeypatch):
    calls = []

    def fetch(session, *args, **kwargs):
        calls.append(session)
        return StatusSnapshot(session, 100, failed=len(calls) == 1)

    polls = iter(range(3))
    monkeypatch.setattr(worker, "fetch_snapshot", fetch)
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(worker, "IDLE_REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(worker.signal, "signal", lambda *args: None)
    monkeypatch.setattr(worker.os, "getppid", lambda: 4242)
    monkeypatch.setattr(worker.SessionLifetime, "alive", lambda self: next(polls, None) is not None)
    assert worker.main() == 0
    assert len(calls) == 3


def test_unanswered_read_is_marked_failed():
    with socket.create_server(("127.0.0.1", 0)) as silent:
        proxy = f"http://127.0.0.1:{silent.getsockname()[1]}"
        result = snapshot.fetch_snapshot("session-one", proxy, timeout=0.05)
    assert result.failed is True
    assert result.reason == "unavailable"
    assert "failed" not in result.to_dict()
    # Waiting for a session is not a failure: the first one shows at once.
    assert snapshot.fetch_snapshot("", proxy).failed is False
