# SPDX-License-Identifier: Apache-2.0
"""A cleanup sees every running proxy of its home, also one without a PID file."""

import contextlib
import errno
import http.client
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.cli.commands import cleanup, uninstall
from tokenpak.core.runtime import _running_proxy
from tokenpak.platform import process
from tokenpak.proxy.tokenpak_guard.reservation import Projection, ReservationStore

ROOT = Path(__file__).resolve().parents[2]
#: `tokenpak serve --port N` in a process that can reach only this computer.
SERVE = """
import os, pathlib, socket, sys

def only_loopback(owner, name, host_of):
    real = getattr(owner, name)
    def call(*args, **kwargs):
        if host_of(args) not in ("127.0.0.1", b"127.0.0.1", "::1", "localhost"):
            raise OSError("this test allows loopback only")
        return real(*args, **kwargs)
    setattr(owner, name, call)

only_loopback(socket.socket, "connect", lambda args: args[1][0])
only_loopback(socket.socket, "connect_ex", lambda args: args[1][0])
only_loopback(socket, "getaddrinfo", lambda args: args[0])
pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))
sys.argv = ["tokenpak", "serve", "--port", sys.argv[2]]
from tokenpak._cli_core import main
main()
"""
UPSTREAMS = ("ANTHROPIC", "OPENAI", "OPENAI_CHAT", "OPENAI_RESPONSES", "OPENAI_CODEX")


def _free_port():
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _until(condition, what):
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.1)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_PORT", str(_free_port()))  # No proxy uses the usual port.
    for name in ("CONFIG", "DB", "MONITOR_DB", "GUARD_AUDIT_DB", "SPEND_GUARD_AUDIT_DB"):
        monkeypatch.delenv(f"TOKENPAK_{name}", raising=False)
    return home


@pytest.fixture
def old_record(home):
    from tests.proxy.spend_guard.test_durable_reservations import _reserve
    from tokenpak.proxy import monitor as module

    assert module._stop_db_write_queue(timeout=3)
    monitor = module.Monitor(home / "monitor.db")
    assert monitor.stop(timeout=3)
    store = ReservationStore(home / "spend_guard.db", monitor.db_path)
    assert _reserve(store, Projection(4.0, 3, 2, 1))[0]
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE budget_reservations SET expires_at=?", (time.time() - 40 * 86_400,))

    def count():
        with closing(sqlite3.connect(store.path)) as db:
            return db.execute("SELECT COUNT(*) FROM budget_reservations").fetchone()[0]

    return count


@pytest.fixture
def serve(home, tmp_path):
    """Start real proxies. Each is a second process."""
    started = []

    def start():
        port, pid_path = _free_port(), tmp_path / f"pid-{len(started)}"
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
        env |= {f"TOKENPAK_UPSTREAM_{name}": "http://127.0.0.1:9" for name in UPSTREAMS}
        env |= {"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
        env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(tmp_path / "journal")
        with open(tmp_path / f"proxy-{len(started)}.log", "wb") as log:
            child = subprocess.Popen(
                [sys.executable, "-c", SERVE, str(pid_path), str(port)],
                env=env,
                cwd=tmp_path,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        started.append((child, pid_path))

        def ready():
            assert child.poll() is None, "the proxy ended"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", "/health")
                return connection.getresponse().status == 200
            except OSError:
                return False
            finally:
                connection.close()

        _until(ready, "the proxy did not start")
        return int(pid_path.read_text())

    yield start
    for child, pid_path in started:
        if child.poll() is None and pid_path.exists():
            _end(int(pid_path.read_text()))
        if child.poll() is None:
            child.kill()
        child.wait(30)


def _end(pid):
    """End the process at once, without its exit code. A venv of Windows starts a second one."""
    if process.pid_alive(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        else:
            os.kill(pid, 9)


def _clean(capsys):
    options = {"apply": True, "yes": True, "older_than": None, "output_json": False}
    code = cleanup.run_cleanup(**options, unfinished_spending=True)
    return code, "".join(capsys.readouterr())


def test_a_proxy_on_another_port_stops_each_cleanup(home, old_record, serve, capsys):
    first, second = serve(), serve()
    assert not (home / "proxy.pid").exists()
    code, out = _clean(capsys)
    assert code == 1 and "proxy of this home runs" in out and old_record() == 1
    assert uninstall._check_no_proxy()[0] == uninstall._OUTCOME_FAIL
    assert uninstall._check_recorded_proxy_alive()[0] == uninstall._OUTCOME_FAIL
    _end(first)
    time.sleep(1)
    assert _clean(capsys)[0] == 1 and old_record() == 1  # The second one still runs.
    _end(second)
    _until(lambda: cleanup._busy_proxy() is None, "the sign is still there")
    code, out = _clean(capsys)
    assert code == 0 and old_record() == 0, out


def test_the_sign_ends_with_a_stop_and_with_a_failed_start(home):
    from tokenpak.proxy.server import ProxyServer

    assert cleanup._busy_proxy() is None
    proxy = ProxyServer(host="127.0.0.1", port=0)
    proxy.start(blocking=False)
    try:
        assert "proxy of this home runs" in cleanup._busy_proxy()
        with closing(socket.socket()) as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            other = ProxyServer(host="127.0.0.1", port=taken.getsockname()[1])
            with pytest.raises(OSError):
                other.start(blocking=False)
            assert other._home_sign is None
            other.stop()
        assert "proxy of this home runs" in cleanup._busy_proxy()
    finally:
        proxy.stop()
    assert cleanup._busy_proxy() is None


def _no_new_file(home, monkeypatch):
    """The folder takes no new file, for the proxy and for the cleanup."""
    if os.name != "nt" and os.geteuid():
        (home / "run").mkdir()
        (home / "run").chmod(0o500)
        return
    real = os.open

    def refuse(file, flags, *args, **options):
        if str(file).endswith("proxy.lock") and flags & os.O_CREAT:
            raise PermissionError(13, "synthetic", str(file))
        return real(file, flags, *args, **options)

    monkeypatch.setattr(_running_proxy.os, "open", refuse)


def test_without_a_lock_that_it_can_make_the_cleanup_deletes_nothing(
    home, old_record, monkeypatch, capsys
):
    _no_new_file(home, monkeypatch)
    closed = open(os.devnull, "w")
    closed.close()
    with contextlib.redirect_stderr(closed):
        assert _running_proxy.hold() is None  # as in a proxy, which starts nevertheless
    code, out = _clean(capsys)
    assert code == 1 and "cannot tell whether a proxy" in out and "proxy.lock" in out
    assert old_record() == 1


def test_a_look_makes_no_file_and_a_deletion_does(home, old_record, capsys):
    options = {"apply": False, "yes": False, "older_than": None, "output_json": False}
    assert cleanup.run_cleanup(**options, unfinished_spending=True) == 0
    assert not (home / "run").exists()
    assert _clean(capsys)[0] == 0 and old_record() == 0
    assert (home / "run" / "proxy.lock").exists() and cleanup._busy_proxy() is None


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
def test_a_lock_file_that_can_only_be_read_is_enough(home):
    (home / "run").mkdir()
    file = home / "run" / "proxy.lock"
    file.touch(mode=0o400)
    sign = _running_proxy.hold()
    assert _running_proxy.runs(home)
    sign.end()
    assert not _running_proxy.runs(home, create=True)


@pytest.fixture
def nfs4(monkeypatch):
    """A file system that gives the whole lock only to a file that is open for writing."""
    real_open, real_lock, writable = os.open, _running_proxy._lock_whole, {}

    def opened(file, flags, *args, **options):
        fd = real_open(file, flags, *args, **options)
        writable[fd] = bool(flags & (os.O_RDWR | os.O_WRONLY))
        return fd

    def refuse(fd):
        if not writable[fd]:
            raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(_running_proxy.os, "open", opened)
    if os.name == "nt":  # no flock here, so the refusal is one step above it
        monkeypatch.setattr(_running_proxy, "_lock_whole", lambda fd: refuse(fd) or real_lock(fd))
        return
    import fcntl

    real_flock = fcntl.flock

    def flock(fd, how):
        if how & fcntl.LOCK_EX:
            refuse(fd)
        return real_flock(fd, how)

    monkeypatch.setattr(fcntl, "flock", flock)


def test_a_home_on_nfs4_can_be_cleaned(home, old_record, nfs4, capsys):
    sign = _running_proxy.hold()
    code, out = _clean(capsys)
    assert code == 1 and "proxy of this home runs" in out and old_record() == 1
    sign.end()
    code, out = _clean(capsys)
    assert code == 0 and old_record() == 0, out
    assert uninstall._check_no_proxy()[0] != uninstall._OUTCOME_FAIL


@pytest.mark.parametrize("reason", [errno.EACCES, errno.EPERM, errno.EROFS])
def test_a_lock_file_without_the_right_to_write(home, monkeypatch, request, reason):
    """It is read instead. Only NFSv4 then gives no answer."""
    _running_proxy.hold().end()
    real = os.open

    def refuse(file, flags, *args, **options):
        if str(file).endswith("proxy.lock") and flags & os.O_RDWR:
            raise OSError(reason, "synthetic", str(file))
        return real(file, flags, *args, **options)

    monkeypatch.setattr(_running_proxy.os, "open", refuse)
    assert cleanup._busy_proxy() is None
    sign = _running_proxy.hold()
    assert "proxy of this home runs" in cleanup._busy_proxy()
    sign.end()
    request.getfixturevalue("nfs4")
    assert "cannot tell whether a proxy" in cleanup._busy_proxy()


def test_two_starts_at_once_leave_no_sign_behind(home, monkeypatch):
    from tokenpak.proxy.server import ProxyServer

    real, taken = _running_proxy.hold, []

    def slow():
        time.sleep(0.2)
        taken.append(real())
        return taken[-1]

    monkeypatch.setattr(_running_proxy, "hold", slow)
    proxy, errors = ProxyServer(host="127.0.0.1", port=0), []

    def start():
        try:
            proxy.start(blocking=False)
        except RuntimeError as error:
            errors.append(error)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(errors) == len(taken) == 1 and _running_proxy.runs(home)
    proxy.stop()
    assert not _running_proxy.runs(home)


def test_a_sign_that_cannot_be_read_stops_the_cleanup(home):
    (home / "run" / "proxy.lock").mkdir(parents=True)
    assert "cannot tell whether a proxy" in cleanup._busy_proxy()
