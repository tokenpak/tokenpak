# SPDX-License-Identifier: Apache-2.0
"""Whether a proxy runs on a TokenPak home, whatever started it and on whatever port.

Each proxy holds a lock on one file of its home from its start to its end. The system
ends the lock with the process, also when that is killed, so nothing goes stale. More
than one proxy can hold it. The file itself is empty and stays. ``proxy.pid`` names one
proxy, and only for a start that writes it; ``tokenpak serve`` does not.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import time
from contextlib import suppress
from pathlib import Path

from tokenpak import _paths

#: Windows has no shared lock here, so each proxy locks one byte of these.
_PLACES = 64
_BUSY = {errno.EACCES, errno.EAGAIN}
_READ_ONLY = {errno.EACCES, errno.EPERM, errno.EROFS}


def path(home: Path) -> Path:
    return home / "run" / "proxy.lock"


class Sign:
    """The lock of one proxy, until :meth:`end` or the end of the process."""

    def __init__(self, fd: int):
        self._fd: int | None = fd

    def end(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


def hold() -> Sign | None:
    """Show that a proxy uses the home of this process.

    A home that takes no lock does not stop the proxy. It gets ``None`` and a warning.
    """
    try:
        fd = _create(path(_paths.write_home()))
        try:
            # A cleanup that looks at this moment has the whole file for an instant.
            for attempt in range(40):
                if attempt:
                    time.sleep(0.05)
                if _lock_as_proxy(fd):
                    return Sign(fd)
            raise OSError(errno.EAGAIN, "its lock is taken")
        except BaseException:
            os.close(fd)
            raise
    except OSError as error:
        with suppress(Exception):  # stderr can be closed
            print(
                f"TokenPak: cannot mark this home as in use ({error}). Do not run `tokenpak "
                "cleanup` or `tokenpak uninstall` while this proxy runs.",
                file=sys.stderr,
            )
        return None


def runs(home: Path, *, create: bool = False) -> bool:
    """Whether a proxy holds the lock of *home*. ``OSError``: it cannot be told.

    A missing file can also be one that the proxy could not make. With *create* it is
    made here, so where that is not possible either, there is no answer.
    """
    file = path(home)
    try:
        fd = _create(file) if create else _open(file)
    except FileNotFoundError:
        if create:
            raise
        return False
    try:
        # Another look has the lock for an instant only. A proxy keeps it.
        for attempt in range(3):
            if attempt:
                time.sleep(0.05)
            if _lock_whole(fd):
                return False
        return True
    finally:
        os.close(fd)


def _create(file: Path) -> int:
    with suppress(FileNotFoundError):
        return _open(file)
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _open(file, os.O_CREAT)


def _open(file: Path, flags: int = 0) -> int:
    for name in ("O_NOFOLLOW", "O_NONBLOCK"):
        flags |= getattr(os, name, 0)
    try:
        # NFSv4 gives the whole lock (LOCK_EX) only to a file that is open for writing.
        fd = os.open(file, os.O_RDWR | flags, 0o600)
    except OSError as error:
        if error.errno not in _READ_ONLY:
            raise
        # On other file systems reading is enough, as for a file of another user. On NFSv4
        # the lock then fails with EBADF, and the caller cannot tell whether a proxy runs.
        fd = os.open(file, os.O_RDONLY | flags, 0o600)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    raise OSError(errno.EINVAL, "it is not a regular file")


def _lock_as_proxy(fd: int) -> bool:
    if os.name != "nt":
        import fcntl

        return _taken(lambda: fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB))
    return any(_lock_bytes(fd, place, 1) for place in range(_PLACES))


def _lock_whole(fd: int) -> bool:
    if os.name != "nt":
        import fcntl

        return _taken(lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB))
    return _lock_bytes(fd, 0, _PLACES)


def _lock_bytes(fd: int, start: int, count: int) -> bool:
    import msvcrt

    os.lseek(fd, start, os.SEEK_SET)
    return _taken(lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, count))


def _taken(lock) -> bool:
    try:
        lock()
    except OSError as error:
        if error.errno in _BUSY:
            return False
        raise
    return True
