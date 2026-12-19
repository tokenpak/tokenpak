# SPDX-License-Identifier: Apache-2.0
"""Work-count regressions for the launch-local status writer."""

import socket
from pathlib import Path
from urllib.error import URLError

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


@pytest.fixture
def run_worker(bound, monkeypatch):
    """Run the writer loop for some polls with new activity before each one."""
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(worker.signal, "signal", lambda *args: None)
    monkeypatch.setattr(worker.os, "getppid", lambda: 4242)

    def run(sessions, fetch):
        polls = iter(sessions)
        current = []
        calls = []

        def alive(self):
            session = next(polls, None)
            if session is None:
                return False
            current[:] = [session]
            binding.write_session(session)
            return True

        def counted(session, proxy, **kwargs):
            calls.append(session)
            return fetch(session, proxy)

        activity = iter(range(100))
        monkeypatch.setattr(worker.SessionLifetime, "alive", alive)
        monkeypatch.setattr(worker.InputWatch, "stamp", lambda self: (*current, next(activity)))
        monkeypatch.setattr(worker, "fetch_snapshot", counted)
        assert worker.main() == 0
        return calls

    return run


@pytest.fixture
def silent_proxy():
    """Accepts requests and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"http://127.0.0.1:{server.getsockname()[1]}"


def test_timed_out_reads_wait_for_the_deadline(run_worker, silent_proxy):
    """Regression: each new activity started another read of a busy proxy."""

    def fetch(session, proxy):
        return snapshot.fetch_snapshot(session, silent_proxy, timeout=0.05)

    # One retry at once, because the first read after a proxy start is slow.
    assert run_worker(["one"] * 8, fetch) == ["one"] * 2


def test_new_session_does_not_wait_for_the_old_deadline(run_worker, silent_proxy):
    def fetch(session, proxy):
        return snapshot.fetch_snapshot(session, silent_proxy, timeout=0.05)

    assert run_worker(["one"] * 4 + ["two"] * 4, fetch) == ["one"] * 2 + ["two"] * 2


def test_answered_reads_follow_each_activity(run_worker):
    assert len(run_worker(["one"] * 6, lambda session, proxy: StatusSnapshot(session, 100))) == 6


def test_stopped_proxy_is_read_again_at_the_next_activity(run_worker, monkeypatch):
    """A refused connection costs the proxy nothing, so there is no wait."""

    class _Refused:
        def open(self, *args, **kwargs):
            raise URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(snapshot, "build_opener", lambda *args: _Refused())

    def fetch(session, proxy):
        return snapshot.fetch_snapshot(session, "http://127.0.0.1:9")

    assert len(run_worker(["one"] * 6, fetch)) == 6


def test_retry_starts_again_at_the_deadline(run_worker, silent_proxy, monkeypatch):
    monkeypatch.setattr(worker, "IDLE_REFRESH_SECONDS", 0.0)

    def fetch(session, proxy):
        return snapshot.fetch_snapshot(session, silent_proxy, timeout=0.05)

    assert len(run_worker(["one"] * 4, fetch)) == 4


def test_only_an_unanswered_read_is_timed_out(silent_proxy):
    result = snapshot.fetch_snapshot("session-one", silent_proxy, timeout=0.05)
    assert result.timed_out is True
    assert result.reason == "unavailable"
    assert "timed_out" not in result.to_dict()
    assert snapshot.fetch_snapshot("", silent_proxy).timed_out is False
    assert snapshot.fetch_snapshot("session-one", "https://example.test").timed_out is False
