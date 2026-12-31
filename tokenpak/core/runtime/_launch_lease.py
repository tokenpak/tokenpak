# SPDX-License-Identifier: Apache-2.0
"""Which process uses a launch folder.

Each ``tokenpak claude``, ``codex`` or ``gemini`` makes a folder with the settings
of this one start. A small file in it names the process, so ``tokenpak cleanup``
keeps the folder of a client that still runs. The system gives the number of an
ended process to a new one, so the file also has the time of the start.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from tokenpak.platform import process

NAME = ".lease.json"
#: The session in the ``codex.pid`` of an uninstall. A launch without that file waits for it.
UNINSTALL = "uninstall"
_LONGEST = 4096

RUNNING = "running"
ENDED = "ended"
#: Another computer or container made the folder. Its processes are not visible here.
ELSEWHERE = "elsewhere"
#: No lease that can be read, or one from before the last start of this computer.
UNKNOWN = "unknown"


def hold(folder: Path, codex_home: Path | None = None) -> None:
    """Note that this process uses *folder*, also after an ``exec``.

    *codex_home* is for a Codex that uses this home without a file of ours in it.

    Never raise: without this note the folder is kept for longer, and the client
    starts as usual.
    """
    try:
        pid = os.getpid()
        lease = {
            "version": 1,
            "pid": pid,
            "start": _start(pid),
            "boot": _boot(),
            "computer": _computer(),
        }
        if codex_home is not None:
            lease["codex_home"] = os.path.abspath(codex_home)
        (folder / NAME).write_text(json.dumps(lease), encoding="utf-8")
    except Exception:
        pass


def add_client(folder: Path | None, pid: int) -> None:
    """Also name the client that this launch has started. It can live longer than the launch.

    Never raise: without this, the folder is free when the launch has ended.
    """
    try:
        start = _start(pid)
        if folder is None or not start:  # A number alone can mean another process later.
            return
        lease = json.loads((folder / NAME).read_text(encoding="utf-8"))
        lease.update(client=pid, client_start=start)
        whole = folder / f"{NAME}.new"
        whole.write_text(json.dumps(lease), encoding="utf-8")
        for left in range(50 if os.name == "nt" else 0, -1, -1):
            try:
                os.replace(whole, folder / NAME)  # Nobody reads a part of it.
                break
            except PermissionError:  # Windows refuses it while somebody reads the file.
                if not left:
                    raise
                time.sleep(0.02)
    except Exception:
        pass


def use(folder: Path) -> tuple[str, int]:
    """``RUNNING``, ``ENDED``, ``ELSEWHERE`` or ``UNKNOWN`` for the process of *folder*.

    The second value is the number of the process, or 0. When the launch has ended, the
    client that it named counts, but only if it is surely the same process.
    """
    try:
        with (folder / NAME).open(encoding="utf-8") as stream:
            lease = json.loads(stream.read(_LONGEST))
        pid, start, boot, computer = (lease[key] for key in ("pid", "start", "boot", "computer"))
        client, client_start = lease.get("client"), lease.get("client_start")
    except Exception:
        return UNKNOWN, 0
    if type(pid) is not int or not 0 < pid < 2**31:
        return UNKNOWN, 0
    if computer != _computer():
        return ELSEWHERE, pid
    if boot != _boot():
        return UNKNOWN, pid
    if process.pid_alive(pid):
        now = _start(pid)
        if not (start and now and start != now):
            return RUNNING, pid
    if client_start and type(client) is int and process.pid_alive(client):
        if _start(client) == client_start:
            return RUNNING, client
    return ENDED, pid


def codex_launchers(places: Iterable[Path], home: Path) -> Iterator[int]:
    """The processes of the running launches whose Codex uses *home*."""
    for folder in (each for place in places for each in place.glob("session-*")):
        try:
            with (folder / NAME).open(encoding="utf-8") as stream:
                used = json.loads(stream.read(_LONGEST))["codex_home"]
            same = os.path.samefile(used, home)
        except Exception:
            continue
        state, pid = use(folder)
        if same and state == RUNNING:
            yield pid


def _computer() -> str:
    """This computer and, on Linux, the container. Process numbers count only there."""
    try:
        container = os.readlink("/proc/self/ns/pid")
    except OSError:
        container = ""
    return " ".join(filter(None, (sys.platform, socket.gethostname(), container)))


def _boot() -> str:
    """On Linux, start times count from the start of the computer. Empty elsewhere."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _start(pid: int) -> str | None:
    """When *pid* was started, as a text to compare. ``None`` when it is not known."""
    if process.is_windows():
        started = process.started_at(pid)
        return None if started is None else repr(started)
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return fields[19].decode("ascii")
    except (OSError, IndexError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            # The text of the time must not depend on the shell.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return " ".join(result.stdout.split()) or None
