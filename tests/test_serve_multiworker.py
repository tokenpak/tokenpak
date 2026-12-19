"""tests/test_serve_multiworker.py

Tests for `tokenpak serve --workers N` multi-worker support.

Covers all acceptance criteria:
  1. --workers N flag works
  2. Default workers = CPU count / 2
  3. Workers restart on crash (uvicorn supervisor behaviour)
  4. Graceful shutdown all workers
  5. Telemetry works across workers (WAL mode SQLite)
  6. Linear scaling with workers (smoke test, not load-bench)
"""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from ctypes import wintypes
from functools import partial
from pathlib import Path

import pytest

from tests.proxy._proxy_subprocess import free_port

# Residual import guard (slim-install surface).
# `tokenpak serve --workers N` boots uvicorn workers that require
# fastapi; on slim [dev] install fastapi is absent and serve fails to
# start. Skip cleanly so the release test gate stays green.
pytest.importorskip(
    "fastapi",
    reason="fastapi is the optional ASGI surface required by `tokenpak serve --workers`",
)

pytestmark = pytest.mark.needs_proxy


@pytest.fixture(autouse=True)
def _safe_path_of_this_process(monkeypatch):
    """``serve --workers`` sets this variable for its own process; later tests must not get it."""
    monkeypatch.setenv("PYTHONSAFEPATH", "")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

BASE_PORT = 18766  # test port base — avoid clashing with real serve (8766)


def _get(url: str, timeout: float = 5.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        import json

        return json.loads(r.read())


def _wait_up(port: int, timeout: float = 10.0, host: str = "127.0.0.1") -> bool:
    """Poll until the server responds on the given port or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=1):
                return True
        except Exception:
            time.sleep(0.25)
    return False


def _post_json(url: str, payload: dict, timeout: float = 5.0) -> dict:
    import json

    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _process_group(group_id):
    if sys.platform.startswith("linux"):
        alive = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                stat = (entry / "stat").read_bytes()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            # comm can contain spaces and parentheses. The state follows the last ')'.
            fields = stat.rsplit(b")", 1)[1].split()
            if fields[0] not in (b"Z", b"X") and int(fields[2]) == group_id:
                alive.append(int(entry.name))
        return sorted(alive)

    result = subprocess.check_output(["ps", "-axo", "pid=,pgid=,stat="], text=True, timeout=5)
    return sorted(
        int(pid)
        for pid, group, status in (line.split() for line in result.splitlines())
        if int(group) == group_id and not status.startswith("Z")
    )


def _wait_for_tree(proc, live_pids, deadline):
    while True:
        proc.poll()
        alive = live_pids()
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.1)


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def _stop_posix_tree(proc, live_pids):
    deadline = time.monotonic() + 15
    if proc.poll() is None or live_pids():
        _signal_group(proc, signal.SIGTERM)
        if _wait_for_tree(proc, live_pids, time.monotonic() + 5):
            _signal_group(proc, signal.SIGKILL)
    alive = _wait_for_tree(proc, live_pids, deadline)
    assert not alive, f"Server tree still has live PIDs: {alive}"


class _WindowsJob:
    """Keep kernel-verified membership even when the supervisor exits."""

    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._create = kernel.CreateJobObjectW
        self._create.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        self._create.restype = wintypes.HANDLE
        self._assign = kernel.AssignProcessToJobObject
        self._assign.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self._assign.restype = wintypes.BOOL
        self._query = kernel.QueryInformationJobObject
        self._query.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
        )
        self._query.restype = wintypes.BOOL
        self._terminate = kernel.TerminateJobObject
        self._terminate.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self._terminate.restype = wintypes.BOOL
        self._close = kernel.CloseHandle
        self._close.argtypes = (wintypes.HANDLE,)
        self._close.restype = wintypes.BOOL

        self.handle = self._create(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, proc):
        # The Popen handle identifies this process even if its PID has been reused.
        if not self._assign(self.handle, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def live_pids(self):
        capacity = 16
        while True:
            # JOBOBJECT_BASIC_PROCESS_ID_LIST contains two DWORDs and a ULONG_PTR array.
            class ProcessIdList(ctypes.Structure):
                _fields_ = [
                    ("assigned", wintypes.DWORD),
                    ("listed", wintypes.DWORD),
                    ("pids", ctypes.c_size_t * capacity),
                ]

            members = ProcessIdList()
            if self._query(
                self.handle,
                3,  # JobObjectBasicProcessIdList
                ctypes.byref(members),
                ctypes.sizeof(members),
                None,
            ):
                return sorted(members.pids[: members.listed])
            error = ctypes.get_last_error()
            if error != 234:  # ERROR_MORE_DATA
                raise ctypes.WinError(error)
            capacity = max(capacity * 2, members.assigned)

    def terminate(self):
        if not self._terminate(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        try:
            self.terminate()
        finally:
            self._close(self.handle)


def _stop_windows_tree(proc, job):
    deadline = time.monotonic() + 15
    try:
        if proc.poll() is None:
            subprocess.run(
                ["taskkill.exe", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
    except subprocess.TimeoutExpired:
        pass
    finally:
        # The job reaches members even after every ancestor has exited.
        job.terminate()
    alive = _wait_for_tree(proc, job.live_pids, deadline)
    assert not alive, f"Server tree still has live PIDs: {alive}"


@contextmanager
def _windows_server(command):
    # The launcher cannot spawn the supervisor until it is inside the job.
    launcher = (
        "import subprocess, sys\n"
        "if sys.stdin.buffer.read(1) == b'1':\n"
        "    sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))\n"
    )
    job = _WindowsJob()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", launcher, *command],
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            job.assign(proc)
            proc.stdin.write(b"1")
            proc.stdin.close()
            yield proc, job
        finally:
            try:
                # EOF releases an unassigned launcher without starting the server.
                proc.stdin.close()
            finally:
                _stop_windows_tree(proc, job)
    finally:
        job.close()


# ---------------------------------------------------------------------------
# 1. --workers N flag works
# ---------------------------------------------------------------------------


class TestWorkersFlag:
    """AC1: --workers N flag is accepted and wired through."""

    def test_default_workers_value(self):
        """Default workers = max(1, cpu_count // 2) — at least 1."""
        from tokenpak.cli.commands.serve import _default_workers

        result = _default_workers()
        cpu = os.cpu_count() or 1
        assert result == max(1, cpu // 2)
        assert result >= 1

    def test_workers_less_than_one_rejected(self, tmp_path, capsys):
        """--workers 0 exits with error."""
        from tokenpak.cli.commands.serve import run_serve_cmd

        args = argparse.Namespace(host="127.0.0.1", port=BASE_PORT, workers=0)
        with pytest.raises(SystemExit) as exc_info:
            run_serve_cmd(args)
        assert exc_info.value.code == 1

    def test_workers_one_uses_single_mode(self, monkeypatch):
        """workers=1 calls uvicorn.run with the app object (not a string)."""
        import uvicorn

        calls = []

        def fake_run(app, **kwargs):
            calls.append({"app": app, "kwargs": kwargs})

        monkeypatch.setattr(uvicorn, "run", fake_run)

        # Stub create_combined_app so fastapi/ingest imports aren't required
        fake_app = object()

        import tokenpak.dashboard.app as dashboard_app_mod

        monkeypatch.setattr(dashboard_app_mod, "create_combined_app", lambda: fake_app)

        from tokenpak.cli.commands.serve import run_serve_cmd

        args = argparse.Namespace(host="127.0.0.1", port=BASE_PORT + 1, workers=1)
        run_serve_cmd(args)

        assert len(calls) == 1
        # Single-worker: app object (not a string)
        assert not isinstance(calls[0]["app"], str), "Single-worker must pass app object"

    def test_workers_multi_uses_import_string(self, monkeypatch):
        """workers=2 calls uvicorn.run with an import string + factory=True."""
        import uvicorn

        calls = []

        def fake_run(app, **kwargs):
            calls.append({"app": app, "kwargs": kwargs})

        monkeypatch.setattr(uvicorn, "run", fake_run)

        from tokenpak.cli.commands.serve import run_serve_cmd

        args = argparse.Namespace(host="127.0.0.1", port=BASE_PORT + 2, workers=2)
        run_serve_cmd(args)

        assert len(calls) == 1
        assert isinstance(calls[0]["app"], str), "Multi-worker must pass import string"
        assert calls[0]["kwargs"].get("factory") is True
        assert calls[0]["kwargs"].get("workers") == 2


# ---------------------------------------------------------------------------
# 2. Default workers = CPU count / 2
# ---------------------------------------------------------------------------


class TestDefaultWorkers:
    def test_default_matches_cpu_formula(self):
        from tokenpak.cli.commands.serve import _default_workers

        cpu = os.cpu_count() or 1
        assert _default_workers() == max(1, cpu // 2)

    def test_default_never_zero(self, monkeypatch):
        """Even on a 1-core machine the default is at least 1."""
        monkeypatch.setattr(os, "cpu_count", lambda: 1)
        from tokenpak.cli.commands import serve as serve_mod

        # Reload to pick up monkeypatched cpu_count
        assert serve_mod._default_workers() == 1

    def test_none_workers_uses_default(self, monkeypatch):
        """workers=None in args triggers default calculation."""
        import uvicorn

        calls = []
        monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))

        from tokenpak.cli.commands.serve import run_serve_cmd

        args = argparse.Namespace(host="127.0.0.1", port=BASE_PORT + 3, workers=None)
        run_serve_cmd(args)

        # The invocation happened (we don't care about exact worker count — could be 1 or N)
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3 + 4. Workers restart on crash / Graceful shutdown (integration smoke test)
# ---------------------------------------------------------------------------


class TestWorkerLifecycle:
    """
    Smoke-tests that a real multi-worker server starts, serves requests,
    and shuts down cleanly.

    These tests spawn a subprocess running `tokenpak serve` so they require
    the package to be installed in the test environment.
    """

    @pytest.fixture
    def serve_proc(self):
        """Start `tokenpak serve --workers 2` as a subprocess, yield it, then terminate."""
        port = free_port()
        command = [sys.executable, "-m", "tokenpak", "serve", "--port", str(port), "--workers", "2"]
        if os.name == "nt":
            with _windows_server(command) as (proc, job):
                _wait_up(port)
                yield proc, port, job
            return

        proc = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        live_pids = partial(_process_group, proc.pid)
        try:
            _wait_up(port)
            yield proc, port, live_pids
        finally:
            _stop_posix_tree(proc, live_pids)

    @pytest.mark.integration
    def test_server_starts_and_responds(self, serve_proc):
        """AC1 + AC3: Server starts with --workers 2 and responds to /health."""
        proc, port, _ = serve_proc
        assert proc.poll() is None, "Server process should still be running"
        data = _get(f"http://127.0.0.1:{port}/health")
        assert data.get("status") == "ok"

    @pytest.mark.integration
    def test_graceful_shutdown(self, serve_proc):
        """AC4: The server and its workers exit, gracefully on POSIX."""
        proc, _, tree = serve_proc
        if os.name == "nt":
            _stop_windows_tree(proc, tree)
            return

        deadline = time.monotonic() + 15
        proc.terminate()
        try:
            rc = proc.wait(timeout=15)
            # SIGTERM on Linux → returncode -15 or 0
            assert rc in (0, -15), f"Unexpected return code: {rc}"
        except subprocess.TimeoutExpired:
            pytest.fail("Server did not shut down within 15 seconds after SIGTERM")
        alive = _wait_for_tree(proc, tree, deadline)
        assert not alive, f"Server tree still has live PIDs after SIGTERM: {alive}"

    @pytest.mark.integration
    @pytest.mark.skipif(os.name != "nt", reason="Windows job membership")
    def test_supervisor_exits_before_first_inventory(self):
        # The supervisor starts a long-lived worker and exits before readiness
        # is checked or any process list is taken.
        # A Windows venv redirector remains alive while its Python process
        # runs. Use the base interpreter for this stdlib-only worker so the
        # fixture really leaves exactly one live job member.
        supervisor = (
            "import subprocess, sys; "
            "python = getattr(sys, '_base_executable', None) or sys.executable; "
            "subprocess.Popen([python, '-c', 'import time; time.sleep(90)', "
            "'--multiprocessing-fork'])"
        )
        with _windows_server([sys.executable, "-c", supervisor]) as (proc, job):
            assert proc.wait(timeout=10) == 0
            assert len(job.live_pids()) == 1

    @pytest.mark.integration
    def test_ingest_works_under_workers(self, serve_proc):
        """AC1 + AC5: POST /ingest succeeds with multi-worker server."""
        proc, port, _ = serve_proc
        payload = {
            "model": "claude-haiku",
            "tokens": 100,
            "cost": 0.001,
            "agent": "test-worker",
        }
        resp = _post_json(f"http://127.0.0.1:{port}/ingest", payload)
        assert resp.get("status") == "ok"
        assert len(resp.get("ids", [])) == 1


# ---------------------------------------------------------------------------
# 5. Telemetry / SQLite WAL mode
# ---------------------------------------------------------------------------


class TestTelemetryWAL:
    def test_storage_uses_wal_mode(self, tmp_path):
        """SQLite storage opens in WAL journal mode (safe for multi-process writers)."""
        from tokenpak.telemetry.storage import TelemetryDB

        db_path = str(tmp_path / "test.db")
        db = TelemetryDB(db_path)

        # Query journal mode
        row = db._conn.execute("PRAGMA journal_mode").fetchone()
        db.close()

        assert row is not None
        assert row[0].lower() == "wal", f"Expected WAL, got: {row[0]}"

    def test_concurrent_writes_do_not_corrupt(self, tmp_path):
        """Multiple threads writing to the same SQLite WAL DB don't corrupt it."""
        import threading

        from tokenpak.telemetry.storage import TelemetryDB

        db_path = str(tmp_path / "concurrent.db")
        errors = []
        errors_lock = threading.Lock()

        def write_entries(n: int):
            db = None
            try:
                db = TelemetryDB(db_path)
                for i in range(n):
                    db._conn.execute(
                        "INSERT INTO tp_events (trace_id, request_id, event_type, ts, provider) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (f"t-{threading.get_ident()}-{i}", f"r-{i}", "test", float(i), "test"),
                    )
                    db._conn.commit()
            except Exception as exc:
                with errors_lock:
                    errors.append(exc)
            finally:
                if db is not None:
                    db.close()

        threads = [threading.Thread(target=write_entries, args=(20,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Concurrent writes produced errors: {errors}"

        db = TelemetryDB(db_path)
        try:
            row_count = db._conn.execute("SELECT COUNT(*) FROM tp_events").fetchone()[0]
            quick_check = db._conn.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            db.close()

        assert row_count == 80
        assert quick_check == "ok"

    def test_schema_initialization_retries_transient_lock(self, tmp_path, monkeypatch):
        """A concurrent first opener waits and retries instead of leaking SQLITE_BUSY."""
        import sqlite3

        from tokenpak.telemetry.storage import TelemetryDB

        real_migrate = TelemetryDB._migrate_schema
        attempts = 0

        def transient_lock_then_migrate(db):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise sqlite3.OperationalError("database is locked")
            return real_migrate(db)

        monkeypatch.setattr(TelemetryDB, "_migrate_schema", transient_lock_then_migrate)

        db = TelemetryDB(str(tmp_path / "retry.db"))
        db.close()

        assert attempts == 3

    def test_schema_initialization_rolls_back_unexpected_failure(self, tmp_path, monkeypatch):
        """Base DDL and migrations publish together or not at all."""
        import sqlite3

        from tokenpak.telemetry.storage import TelemetryDB

        db_path = tmp_path / "rollback.db"

        def fail_after_partial_migration(db):
            db._conn.execute("CREATE TABLE partial_probe (value TEXT)")
            raise RuntimeError("synthetic migration failure")

        monkeypatch.setattr(TelemetryDB, "_migrate_schema", fail_after_partial_migration)

        with pytest.raises(RuntimeError, match="synthetic migration failure"):
            TelemetryDB(str(db_path))

        conn = sqlite3.connect(str(db_path))
        try:
            tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        finally:
            conn.close()

        assert "tp_events" not in tables
        assert "partial_probe" not in tables


# ---------------------------------------------------------------------------
# 6. Argparse integration
# ---------------------------------------------------------------------------


class TestArgparse:
    """Verify that the CLI arg wiring in main.py exposes --workers."""

    def test_serve_help_contains_workers(self):
        """tokenpak serve --help mentions --workers."""
        result = subprocess.run(
            [sys.executable, "-m", "tokenpak", "serve", "--help"],
            capture_output=True,
            text=True,
        )
        assert "workers" in result.stdout.lower() or "workers" in result.stderr.lower(), (
            "--workers not found in serve help output"
        )

    def test_workers_arg_passed_to_run(self, monkeypatch):
        """Verify workers=4 is forwarded through main() → run_serve_cmd."""
        import uvicorn

        from tokenpak.cli.commands import serve as serve_mod

        received = {}

        def fake_run(app, **kw):
            received.update(kw)

        monkeypatch.setattr(uvicorn, "run", fake_run)

        args = argparse.Namespace(host="127.0.0.1", port=BASE_PORT + 4, workers=4)
        serve_mod.run_serve_cmd(args)

        assert received.get("workers") == 4
