# SPDX-License-Identifier: Apache-2.0
"""Read and write the files that TokenPak shares with Codex and with the user.

Codex reads these files as UTF-8. Python uses the code page of Windows by default, and
there a curly quote in ``config.toml`` ended the setup with an error.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import time
import uuid
from codecs import BOM_UTF8
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

_T = TypeVar("_T")


def read_text(path: Path) -> str:
    """The text of *path*. Bytes that are not UTF-8 stay as they are in :func:`write_text`."""
    return plain_text(read_bytes(path).decode("utf-8-sig", "surrogateescape"))


def plain_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_bytes(path: Path) -> bytes:
    return _patient(path.read_bytes)


def write_text(path: Path, text: str, *, keep_mark: bool = True) -> None:
    """Write *text* in one step. The line ends stay, and with *keep_mark* a byte order mark."""
    try:
        old = read_bytes(path)
    except FileNotFoundError:
        old = b""
    line_end = "\r\n" if b"\r\n" in old else "\n" if b"\n" in old else os.linesep
    data = text.replace("\n", line_end).encode("utf-8", "surrogateescape")
    if keep_mark and old.startswith(BOM_UTF8):
        data = BOM_UTF8 + data
    write_bytes(path, data)


def write_bytes(path: Path, data: bytes) -> None:
    """Write *data* in one step, so that Codex never reads a part of the file."""
    target = path.resolve() if path.is_symlink() else path
    try:
        before = target.stat()
    except FileNotFoundError:
        target.write_bytes(data)
        return
    other_owner = hasattr(os, "geteuid") and before.st_uid != os.geteuid()
    if other_owner or before.st_nlink > 1 or not os.access(target, os.W_OK):
        # A new file would belong to another user (sudo), cut a hard link, or ignore the
        # write protection.
        target.write_bytes(data)
        return
    part = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    mode = stat.S_IMODE(before.st_mode)
    try:
        with open(os.open(part, flags, mode), "wb") as stream:
            stream.write(data)
        os.chmod(part, mode)
        _patient(lambda: os.replace(part, target))
        return
    except OSError as error:
        # Without space, the file must stay as it is.
        if error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
            raise
    finally:
        with contextlib.suppress(OSError):
            part.unlink()
    # For example a file that a container mounts alone, or a folder without write access.
    target.write_bytes(data)


def _patient(call: Callable[[], _T]) -> _T:
    """*call*, again for a short time if Windows refuses it while another program has the file."""
    for _ in range(50 if os.name == "nt" else 0):
        try:
            return call()
        except PermissionError:
            time.sleep(0.02)
    return call()
