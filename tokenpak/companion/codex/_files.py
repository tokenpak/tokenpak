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
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar

from tokenpak.core import _parts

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


def _real(path: Path) -> Path:
    return path.resolve() if path.is_symlink() else path


def _places(path: Path) -> list[Path]:
    """*path*, and the file that it names if it is a link: some writers replace the link."""
    return [path, _real(path)] if path.is_symlink() else [path]


def clear(path: Path) -> None:
    """Delete the unfinished copies of *path* that an ended TokenPak left beside it.

    The writers have no lock for these files. So do this before you read *path*.
    """
    for file in _places(path):
        _parts.clear(file)


def report(path: Path) -> Iterator[tuple[bool, str]]:
    """The same for an uninstall, which also names the copies that stay."""
    for file in _places(path):
        yield from _parts.report(file, _parts.older(path))


def write_bytes(path: Path, data: bytes) -> None:
    """Write *data* in one step, so that Codex never reads a part of the file.

    If the file itself must get the text, a complete copy is beside it until it has all of it.
    Without a place for this copy, the file stays as it is.
    """
    target = _real(path)
    before = None
    with contextlib.suppress(FileNotFoundError):
        before = target.stat()
    if before:
        other_owner = hasattr(os, "geteuid") and before.st_uid != os.geteuid()
        if other_owner or before.st_nlink > 1 or not os.access(target, os.W_OK):
            # A new file would belong to another user (sudo), cut a hard link, or ignore the
            # write protection.
            _parts.write_in_place(target, data)
            return
    part = target.with_name(f"{_parts.prefix(target)}{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    mode = stat.S_IMODE(before.st_mode) if before else 0o666  # The system limits a new file.
    try:
        with open(os.open(part, flags, mode), "wb") as stream:
            _parts._fill(stream, data)
        if before:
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
    # For example a file that a container mounts alone. A stop leaves an empty new file and the
    # complete copy.
    if not before:
        with open(target, "xb"):
            pass
    _parts.write_in_place(target, data)


def _patient(call: Callable[[], _T]) -> _T:
    """*call*, again for a short time if Windows refuses it while another program has the file."""
    for _ in range(50 if os.name == "nt" else 0):
        try:
            return call()
        except PermissionError:
            time.sleep(0.02)
    return call()
