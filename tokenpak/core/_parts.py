# SPDX-License-Identifier: Apache-2.0
"""Unfinished copies of a file that TokenPak changes for the user.

A new text is written beside the file and then takes its place in one step. A program that
is ended in between leaves this copy, which can have all settings of the user in it.

The name of a copy says that TokenPak wrote it, and which process. Up to 1.40 the names
were general. The user or another program can have such a file too, also with the same text.
So nothing deletes these files, and an uninstall names them.

Some files cannot be replaced, for example a hard link. Then the file itself gets the text, and
a stop can leave a part of it there. The copy of such a write has all of the text.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import IO

#: The names since 1.41. A copy with ``.new`` has all of the text of a write into the file itself.
OWN = r"\.{name}\.tpk-([0-9]+)-[a-z0-9_]{8}\.(tmp|new)"

#: The names up to 1.40, which each program can use.
HIDDEN = r"\.{name}\.([a-z0-9_]{8}(\.tmp)?|[0-9a-f]{32}\.tmp)"
GENERAL = r"tmp[a-z0-9_]{8}\.tmp"

#: A write that pauses for longer than this in another container is not protected.
_REST_SECONDS = 2.0

#: A write into the file itself follows directly after its copy. A later change is of the user.
_WRITE_NS = 10_000_000_000


def prefix(file: Path) -> str:
    """The first part of the name of a new copy. Eight characters and ``.tmp`` complete it."""
    return f".{file.name}.tpk-{os.getpid()}-"


def named(file: Path, pattern: str) -> list[Path]:
    """The regular files beside *file* whose name is *pattern*, with ``{name}`` for its name."""
    name = re.compile(pattern.replace("{name}", re.escape(file.name)))
    try:
        with os.scandir(file.parent) as beside:
            return sorted(
                file.with_name(entry.name)
                for entry in beside
                if name.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
            )
    except OSError:
        return []


def _ended(copy: Path) -> bool:
    """Whether the process in the name of *copy* is not running, or has our own number."""
    from tokenpak.platform.process import pid_alive

    pid = int(copy.name.rpartition(".tpk-")[2].partition("-")[0])
    return pid == os.getpid() or not pid_alive(pid)


def _at_rest(copy: Path) -> bool:
    """Whether nothing has changed *copy* for two seconds. A younger one gets this time."""
    before = copy.stat()
    # A writer can give its copy the older time of another file, but not the other time.
    age = time.time() - max(before.st_mtime, before.st_ctime)
    if age >= _REST_SECONDS:
        return True
    time.sleep(min(_REST_SECONDS - age, _REST_SECONDS))
    after = copy.stat()
    return (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )


def write_in_place(file: Path, data: bytes) -> None:
    """Write *data* into *file* itself, which keeps its owner and its hard links.

    At each moment, all of the old or the new text is in the file or in a copy beside it. After
    a stop, :func:`clear` completes the file.
    """
    with open(file, "r+b") as stream:  # Without the right to write, nothing is changed.
        info = os.fstat(stream.fileno())
    part = file.with_name(f"{prefix(file)}{uuid.uuid4().hex[:8]}.tmp")
    copy = part.with_suffix(".new")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        with open(os.open(part, flags, stat.S_IMODE(info.st_mode)), "wb") as new:
            _fill(new, data)
            if hasattr(os, "fchown"):  # After a command with sudo, the user can read it too.
                with contextlib.suppress(OSError):
                    os.fchown(new.fileno(), info.st_uid, info.st_gid)
        os.rename(part, copy)  # Only a complete copy gets this name.
        _sync_folder(file.parent)
    finally:
        with contextlib.suppress(OSError):
            part.unlink()
    try:
        target = open(file, "wb")
    except OSError:
        copy.unlink()  # The file is as it was.
        raise
    _complete(target, data, copy)


def _fill(stream: IO[bytes], data: bytes) -> None:
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def _sync_folder(folder: Path) -> None:
    """Keep the new name in *folder* after a loss of power, where the system can do this."""
    with contextlib.suppress(OSError):  # Windows cannot open a folder.
        number = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(number)
        finally:
            os.close(number)


def _complete(stream: IO[bytes], data: bytes, copy: Path) -> None:
    """Write *data* into the file of *stream*. Directly after that, nobody needs *copy*."""
    try:
        with stream:
            _fill(stream, data)
            with contextlib.suppress(OSError):
                copy.unlink()
    except OSError as exc:
        raise OSError(exc.errno, f"{exc.strerror}. All of the text is in {copy}") from exc


def _is_needed(copy: Path, file: Path) -> bool:
    """Whether *copy* has a text that *file* does not have. Complete a write that was stopped.

    Only the first part of the text is a stopped write. The user can delete the end of the file
    too, or all of it. Only the time of the last change says who did this.
    """
    if copy.suffix != ".new":
        return False
    data, now = copy.read_bytes(), file.read_bytes()
    if now == data:
        return False
    after = file.stat().st_mtime_ns - copy.stat().st_mtime_ns
    if not data.startswith(now) or not 0 <= after <= _WRITE_NS:
        return True  # The write did not begin, or the user has changed the file since then.
    _complete(open(file, "wb"), data, copy)
    return False


def clear(file: Path) -> list[Path]:
    """Delete the copies of *file* that an ended process left. Only TokenPak uses these names.

    If the process was writing into the file itself, complete the file first.

    Another container can share the folder. The number of its process says nothing here, and
    it can be our own. So the copy must be at rest too. Call this with the lock of *file*, if
    its writers use one, and before you read *file*, because it can wait.
    """
    deleted = []
    for copy in filter(_ended, named(file, OWN)):
        with contextlib.suppress(OSError):  # Its writer can finish while we wait.
            if _at_rest(copy) and not _is_needed(copy, file):
                copy.unlink(missing_ok=True)
                deleted.append(copy)
    return deleted


def older(file: Path) -> str:
    """The names that copies of a file of Codex or Gemini had up to 1.40."""
    return f"{HIDDEN}|{GENERAL}" if file.suffix == ".toml" else HIDDEN


def stays(copy: Path) -> str:
    """What an uninstall says about a *copy* that it does not delete."""
    if copy.suffix == ".new" and _ended(copy):
        return (
            f"left {copy}: a TokenPak command that was stopped wanted to write this text. If the "
            "file beside it is correct, delete the copy yourself"
        )
    if ".tpk-" in copy.name:
        return f"left {copy}: a TokenPak command can still use it"
    return f"left {copy}: it can be yours. If you do not need it, delete it yourself"


def report(
    file: Path,
    older: str,
    lock: Callable[[], AbstractContextManager[object]] = contextlib.nullcontext,
) -> Iterator[tuple[bool, str]]:
    """Clear the copies of *file* for an uninstall, and name each that stays.

    Yield ``(deleted, detail)``. *older* is the pattern of the names of earlier versions, and
    *lock* makes the lock of the writers. It makes files, so it is taken only for a copy.
    """
    if own := list(filter(_ended, named(file, OWN))):
        with contextlib.suppress(OSError, RuntimeError, ValueError):  # The lock is in use.
            with lock():
                clear(file)
    for copy in own:
        if not os.path.lexists(copy):
            if copy.suffix == ".new":
                yield True, f"completed a change of {file} that was stopped"
            else:
                yield True, f"deleted an unfinished copy: {copy}"
    for copy in named(file, f"{older}|{OWN}"):
        yield False, stays(copy)


__all__: list[str] = []
