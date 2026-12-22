# SPDX-License-Identifier: Apache-2.0
"""Cross-platform process lifecycle adapters.

Replaces unguarded POSIX-only assumptions (``os.kill(pid, 0)`` as a liveness
probe, ``pkill``/``ss`` shellouts, ``start_new_session`` detach, ``Path.home() /
"tokenpak"`` cwd fallbacks) with helpers that behave correctly — or report an
honest unsupported result — on Linux, macOS, and native Windows.

Dispatch is on :func:`current_platform`, which reads ``sys.platform`` at call
time so behavior can be exercised under simulated platforms in tests.

Nothing here is public API: ``__all__`` is empty so the module contributes no
symbols to the public-API snapshot. Consumers import this module and call
through the module qualifier (e.g. ``process.pid_alive(pid)``).
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

__all__: list[str] = []


# Windows process-creation flags. Referenced via getattr so this module imports
# on POSIX (where the subprocess constants are absent); the literal fallbacks
# match the Win32 values so the dispatched value is correct even when the code
# path is exercised under a simulated platform on a POSIX host.
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_EVENT_MODIFY_STATE = 0x0002
_WINDOWS_SYNCHRONIZE = 0x00100000
_WINDOWS_WAIT_TIMEOUT = 258
_WINDOWS_WAIT_FOREVER = 0xFFFFFFFF
_WINDOWS_EPOCH_S = 11_644_473_600  # From 1601-01-01 to 1970-01-01.


def current_platform() -> str:
    """Return a normalized platform label: ``linux`` / ``macos`` / ``windows`` / ``other``.

    Reads ``sys.platform`` live so tests can simulate platforms via monkeypatch.
    """
    plat = sys.platform
    if plat.startswith("linux"):
        return "linux"
    if plat == "darwin":
        return "macos"
    if plat in ("win32", "cygwin") or plat.startswith("win"):
        return "windows"
    return "other"


def is_windows() -> bool:
    return current_platform() == "windows"


def is_macos() -> bool:
    return current_platform() == "macos"


def is_linux() -> bool:
    return current_platform() == "linux"


def is_posix() -> bool:
    """True on Linux/macOS (and other POSIX), False on native Windows."""
    return not is_windows()


def pid_alive(pid: int) -> bool:
    """Return True iff a process with ``pid`` currently exists.

    POSIX uses ``os.kill(pid, 0)`` (a no-op signal that only probes existence).
    On native Windows ``os.kill(pid, 0)`` is NOT a liveness probe — Python maps
    arbitrary signals to ``TerminateProcess``, so it would try to *kill* the
    process. Windows therefore uses an ``OpenProcess`` / ``WaitForSingleObject``
    probe via ctypes instead.
    """
    if pid is None or not 0 < pid < 2**31:  # The system cuts a larger number.
        return False
    if is_windows():
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by another user / not signalable.
        return True
    except OSError:
        return False
    return not _is_zombie(pid)


def _is_zombie(pid: int) -> bool:
    """True for a process that has ended and whose parent has not asked for its result.

    In a container, PID 1 often never asks. On macOS, ``tokenpak menu`` is the
    parent of a proxy that it started.
    """
    if not is_linux():
        return (_ps(pid, "stat=") or "").startswith("Z")
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    return stat.rpartition(b")")[2].split()[:1] == [b"Z"]


def _ps(pid: int, column: str) -> Optional[str]:
    """One column of ``ps`` for *pid*; ``None`` when it is not known."""
    try:
        result = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", column],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _windows_api() -> Any:
    """kernel32 with the types that its 64-bit handles need."""
    import ctypes  # noqa: PLC0415 — Windows-only, imported lazily
    from ctypes import wintypes  # noqa: PLC0415

    api = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined,unused-ignore]
    handle, number, flag = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    api.OpenProcess.argtypes = (number, flag, number)
    api.OpenProcess.restype = handle
    api.GetExitCodeProcess.argtypes = (handle, ctypes.POINTER(number))
    api.GetProcessTimes.argtypes = (handle, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    api.CreateEventW.argtypes = (ctypes.c_void_p, flag, flag, wintypes.LPCWSTR)
    api.CreateEventW.restype = handle
    api.OpenEventW.argtypes = (number, flag, wintypes.LPCWSTR)
    api.OpenEventW.restype = handle
    api.SetEvent.argtypes = api.CloseHandle.argtypes = (handle,)
    api.WaitForSingleObject.argtypes = (handle, number)
    api.WaitForSingleObject.restype = number
    return api


def _pid_alive_windows(pid: int) -> bool:
    """Whether the process object of *pid* still waits for its end.

    Its exit code is set earlier, while it can still have files open. The exit
    code decides only where the system does not allow to wait for the process.

    Returns False (rather than raising) if the Win32 APIs are unavailable, so a
    degraded host never crashes a caller's stale-PID handling.
    """
    try:
        import ctypes  # noqa: PLC0415 — Windows-only, imported lazily

        api = _windows_api()
        handle = api.OpenProcess(_WINDOWS_SYNCHRONIZE, False, int(pid))
        if handle:
            try:
                return bool(api.WaitForSingleObject(handle, 0) == _WINDOWS_WAIT_TIMEOUT)
            finally:
                api.CloseHandle(handle)
        handle = api.OpenProcess(_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = api.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == _WINDOWS_STILL_ACTIVE)
        finally:
            api.CloseHandle(handle)
    except Exception:
        return False


def _stop_event_name(pid: int) -> str:
    # "Global": also for a process of another session of the same user, such as SSH.
    return f"Global\\tokenpak-stop-{pid}"


_stop_callback: Callable[[], None] | None = None


def on_stop_request(callback: Callable[[], None]) -> None:
    """Call *callback* in a thread each time :func:`request_stop` names this process.

    A second call replaces the callback.

    Windows has no signal that one process can send to another: ``os.kill``
    ends the process at once. A named event takes the place of ``SIGTERM``. Only
    the same user and administrators can open it. POSIX needs nothing here,
    because the process handles ``SIGTERM`` itself.
    """
    global _stop_callback
    if not is_windows():
        return
    waits = _stop_callback is not None
    _stop_callback = callback
    if waits:
        return
    api = _windows_api()
    event = api.CreateEventW(None, False, False, _stop_event_name(os.getpid()))
    if not event:
        _stop_callback = None
        return  # A stop then ends the process at once, as without this function.

    def wait() -> None:
        # The system resets the event for each wait that it ends.
        while api.WaitForSingleObject(event, _WINDOWS_WAIT_FOREVER) == 0:
            if _stop_callback is not None:
                _stop_callback()

    threading.Thread(target=wait, name="tokenpak-stop-request", daemon=True).start()


def request_stop(pid: int) -> bool:
    """Ask *pid* to end in order; ``False`` when it cannot be asked.

    Raises what ``os.kill`` raises on POSIX.
    """
    if not is_windows():
        os.kill(pid, signal.SIGTERM)
        return True
    api = _windows_api()
    event = api.OpenEventW(_WINDOWS_EVENT_MODIFY_STATE, False, _stop_event_name(pid))
    if not event:
        return False
    try:
        return bool(api.SetEvent(event))
    finally:
        api.CloseHandle(event)


def started_at(pid: int) -> Optional[float]:
    """When *pid* was started on Windows (as ``time.time()``); ``None`` when it is not known."""
    if not is_windows():
        return None
    from ctypes import wintypes  # noqa: PLC0415 — Windows-only, imported lazily

    api = _windows_api()
    handle = api.OpenProcess(_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(handle, *times):
            return None
    finally:
        api.CloseHandle(handle)
    ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return float(ticks / 1e7 - _WINDOWS_EPOCH_S)


def command_line(pid: int) -> Optional[str]:
    """The command line of *pid* on POSIX; ``None`` when it is not known."""
    if is_windows():
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() or None
    except OSError:
        pass
    return _ps(pid, "command=")


def table() -> dict[int, tuple[int, str]]:
    """The parent and the program name of each process; empty when it is not known."""
    try:
        if is_windows():
            return _windows_table()
        if is_linux():
            return _proc_table()
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,comm="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
        rows = (line.split(maxsplit=2) for line in result.stdout.splitlines())
        return {int(r[0]): (int(r[1]), r[2].rpartition("/")[2]) for r in rows if len(r) == 3}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def _proc_table() -> dict[int, tuple[int, str]]:
    processes = {}
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            head, _, tail = (folder / "stat").read_bytes().rpartition(b")")
        except OSError:
            continue  # It has ended.
        try:
            # The file also tells a script from the program that runs it.
            name = os.readlink(folder / "exe").removesuffix(" (deleted)").rpartition("/")[2]
        except OSError:
            name = head.partition(b"(")[2].decode("utf-8", "replace")
        processes[int(folder.name)] = int(tail.split()[1]), name
    return processes


def _windows_table() -> dict[int, tuple[int, str]]:
    import ctypes  # noqa: PLC0415 — Windows-only, imported lazily
    from ctypes import wintypes  # noqa: PLC0415

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    api = _windows_api()
    api.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    api.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    api.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    api.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    snapshot = api.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        return {}
    processes = {}
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        more = api.Process32FirstW(snapshot, entry)
        while more:
            processes[entry.pid] = entry.parent, entry.name
            more = api.Process32NextW(snapshot, entry)
    finally:
        api.CloseHandle(snapshot)
    return processes


def terminate(pid: int, *, force: bool = False) -> bool:
    """Terminate ``pid`` in a platform-safe way.

    Returns True if the signal was delivered or the process was already gone
    (idempotent stop), False on any other failure. POSIX sends ``SIGTERM``
    (or ``SIGKILL`` when ``force``); native Windows routes through ``os.kill``,
    which maps to ``TerminateProcess`` there.
    """
    if pid is None or not 0 < pid < 2**31:  # The system cuts a larger number.
        return False
    try:
        if is_windows():
            # On Windows os.kill with a non-CTRL signal calls TerminateProcess.
            os.kill(int(pid), signal.SIGTERM)
        else:
            os.kill(int(pid), signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        return True  # already gone — treat as a successful stop
    except OSError:
        return False
    return True


def start_background(
    cmd: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
) -> subprocess.Popen:
    """Launch a detached background process with platform-appropriate semantics.

    POSIX detaches via ``start_new_session=True`` (setsid), which Windows
    ignores. There, ``CREATE_NO_WINDOW`` gives the process a hidden console of
    its own: Ctrl+C in the terminal and closing the terminal do not reach it, and
    the programs that it starts open no window.

    ``cwd`` defaults to None (inherit) — callers should NOT pass a guessed
    ``~/tokenpak`` directory; module execution (``-m tokenpak.proxy``) resolves
    the installed package regardless of the working directory.
    """
    popen_kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout,
        "stderr": stderr,
    }
    if is_windows():
        popen_kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    return subprocess.Popen(list(cmd), **popen_kwargs)


def port_in_use(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """Return True iff a TCP connection to ``host:port`` succeeds.

    Pure-socket replacement for ``ss -tlnp`` — works identically on every
    platform and needs no external binary.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False


def kill_by_pattern(patterns: Sequence[str]) -> tuple[bool, str]:
    """Best-effort kill of processes whose command line matches any pattern.

    POSIX (with ``pkill`` available) uses ``pkill -f`` to preserve existing Linux
    behavior. Native Windows — and any host lacking ``pkill`` — returns
    ``(False, <reason>)`` so the caller can fall back to PID-file-based
    termination rather than shelling out to a missing binary.
    """
    if is_windows():
        return (False, "kill-by-pattern unsupported on windows; use PID-file termination")
    if not shutil.which("pkill"):
        return (False, "pkill not available on this host")
    killed_any = False
    for pat in patterns:
        try:
            result = subprocess.run(["pkill", "-f", pat], timeout=5)
            if result.returncode in (0, 1):  # 0=killed, 1=no match
                killed_any = killed_any or result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            continue
    return (True, "pkill")


def read_pid_file(pid_path: Path) -> Optional[int]:
    """Read an integer PID from ``pid_path``; return None if absent/invalid."""
    try:
        if not pid_path.exists():
            return None
        return int(pid_path.read_text().strip())
    except (OSError, ValueError):
        return None
