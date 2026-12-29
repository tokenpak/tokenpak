# SPDX-License-Identifier: Apache-2.0
"""Two ``tokenpak home migrate --apply`` runs at the same time."""

from __future__ import annotations

import argparse
import errno
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_FAILURE

LOCK = ".home-migrate.lock"
ORIGINAL = b'{"id":"canonical"}\r\n'
SOURCE = b'{"id":"canonical"}\n{"id":"legacy"}\n'

#: Runs one apply; with ``pause`` it stops between its backup and its append.
CHILD = r"""
import argparse, sys
from pathlib import Path
from tokenpak.cli.commands import home_migrate as migration

root, caller, pause = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "pause"
Path.home = lambda: root
migration.busy_reasons = lambda *a, **k: []
backup = migration._backup

def paused(dest, ctx):
    backup(dest, ctx)
    if pause:
        (root / "ready").touch()
        sys.stdin.readline()

migration._backup = paused
try:
    if caller == "build":
        migration.build(root / ".tokenpak", root / ".tpk", apply=True)
        sys.exit(0)
    sys.exit(migration.run(argparse.Namespace(apply=True, as_json=True)))
except migration._Busy:
    sys.exit(9)
"""


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    legacy, canonical = tmp_path / ".tokenpak", tmp_path / ".tpk"
    legacy.mkdir()
    canonical.mkdir()
    (legacy / "requests.jsonl").write_bytes(SOURCE)
    (canonical / "requests.jsonl").write_bytes(ORIGINAL)
    return legacy, canonical


def apply() -> int:
    return cmd_home_migrate(argparse.Namespace(apply=True, as_json=True))


def files(root: Path) -> dict[str, bytes]:
    """Every file except the lock, which Windows does not let others read."""
    found = (p for p in root.rglob("*") if p.is_file() and p.name != LOCK)
    return {str(p.relative_to(root)): p.read_bytes() for p in found}


@pytest.mark.parametrize(("first", "second"), [("run", "run"), ("build", "run"), ("run", "build")])
def test_second_process_is_refused_and_records_stay_single(homes, tmp_path, first, second):
    legacy, canonical = homes
    target = canonical / "requests.jsonl"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    argv = [sys.executable, "-c", CHILD, str(tmp_path)]
    child = subprocess.Popen(
        [*argv, first, "pause"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env
    )
    try:
        deadline = time.monotonic() + 20
        while not (tmp_path / "ready").exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        before = files(canonical)
        refused = subprocess.run(
            [*argv, second, "go"], capture_output=True, text=True, env=env, timeout=20
        )
        during = files(canonical)
        child.communicate(b"\n", timeout=20)
        assert child.returncode == 0
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
    assert target.read_bytes() == ORIGINAL + b'{"id":"legacy"}\r\n'
    assert refused.returncode == EXIT_BUSY, refused.stderr
    assert during == before
    assert {p.name for p in tmp_path.iterdir()} == {".tokenpak", ".tpk", "ready"}
    assert not (canonical / LOCK).exists()
    # The lock goes with the process, and a later run changes no record.
    again = subprocess.run([*argv, second, "go"], capture_output=True, env=env, timeout=20)
    assert again.returncode == 0
    assert target.read_bytes() == ORIGINAL + b'{"id":"legacy"}\r\n'
    assert files(legacy) == {"requests.jsonl": SOURCE}


def test_second_thread_is_refused(homes, capsys):
    legacy, canonical = homes
    entered, release = threading.Event(), threading.Event()

    def hold():
        with home_migrate._apply_lock(canonical):
            entered.set()
            release.wait(10)

    before = files(canonical)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(5)
        assert apply() == EXIT_BUSY
    finally:
        release.set()
        thread.join(5)
    assert "another home migration is running" in capsys.readouterr().err
    assert files(canonical) == before
    assert apply() == 0


@pytest.mark.parametrize("occupant", ["directory", "dangling-link"])
def test_lock_that_cannot_be_taken_changes_nothing(homes, tmp_path, capsys, occupant):
    legacy, canonical = homes
    (canonical / "home-migrated.json").write_bytes(b'{"status":"complete"}')
    lock = canonical / LOCK
    if occupant == "directory":
        lock.mkdir()
    else:
        try:
            lock.symlink_to(tmp_path / "missing")
        except OSError:
            pytest.skip("symbolic links are not available")
    before = files(canonical), files(legacy)
    assert apply() == EXIT_BUSY
    assert str(lock) in capsys.readouterr().err
    assert (files(canonical), files(legacy)) == before
    assert not (tmp_path / "missing").exists()


def test_home_that_takes_no_new_file_is_still_tried(homes, monkeypatch, capsys):
    """Its folders can be writable, so the run goes on and reports what it cannot write."""
    _, canonical = homes
    lock, real = canonical / LOCK, os.open

    def denied(path, *args, **kwargs):
        if path == lock:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    assert apply() == 0
    [note] = capsys.readouterr().err.splitlines()
    assert note.startswith("Note: ") and "takes no new files" in note
    assert (canonical / "requests.jsonl").read_bytes() == ORIGINAL + b'{"id":"legacy"}\r\n'


def test_lock_is_released_after_a_failure(homes, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(home_migrate, "_process", lambda *a: (_ for _ in ()).throw(OSError("full")))
        assert apply() == EXIT_FAILURE
    assert apply() == 0


def test_no_lock_file_without_a_write(homes, tmp_path, capsys):
    legacy, _ = homes
    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    (legacy / "requests.jsonl").unlink()
    legacy.rmdir()
    capsys.readouterr()
    assert apply() == 0
    assert json.loads(capsys.readouterr().out)["message"] == "nothing to migrate"
    assert not (tmp_path / ".tpk" / LOCK).exists()


def test_refused_run_does_not_leave_a_new_home(homes, tmp_path, monkeypatch):
    """An existing but empty ``~/.tpk`` would move the reads of a legacy install there."""
    legacy, canonical = homes
    (canonical / "requests.jsonl").unlink()
    canonical.rmdir()
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: ["in use"])
    assert apply() == EXIT_BUSY
    assert [p.name for p in tmp_path.iterdir()] == [legacy.name]
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    assert apply() == 0
    assert files(canonical)["requests.jsonl"] == SOURCE
    assert not (canonical / LOCK).exists()


def test_lock_file_of_a_dead_run_is_used_again(homes):
    legacy, canonical = homes
    (canonical / LOCK).touch()
    (legacy / LOCK).touch()
    assert apply() == 0
    assert not (canonical / LOCK).exists() and (legacy / LOCK).exists()


def test_foreign_file_in_the_place_of_the_lock_is_kept(homes):
    _, canonical = homes
    (canonical / LOCK).write_bytes(b"mine")
    assert apply() == 0
    assert (canonical / LOCK).read_bytes() == b"mine"


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP])
def test_file_system_without_locks_still_migrates(homes, monkeypatch, capsys, code):
    _, canonical = homes

    def refuse(fd):
        raise OSError(code, "no locks")

    monkeypatch.setattr(home_migrate, "_lock_file", refuse)
    assert apply() == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["outcome"] == "complete"
    [note] = err.splitlines()
    assert note.startswith("Note: this file system has no locks")
    assert (canonical / "requests.jsonl").read_bytes() == ORIGINAL + b'{"id":"legacy"}\r\n'
    assert not (canonical / LOCK).exists()


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be removed on Windows")
def test_lock_on_a_removed_file_is_taken_again(homes, monkeypatch):
    """The last holder can remove the file between the open and the lock of the next run."""
    _, canonical = homes
    path = canonical / LOCK
    real, taken = home_migrate._lock_file, []

    def lock(fd):
        real(fd)
        if not taken:
            path.unlink()
        taken.append(fd)

    monkeypatch.setattr(home_migrate, "_lock_file", lock)
    with home_migrate._apply_lock(canonical):
        assert len(taken) == 2 and path.exists()
