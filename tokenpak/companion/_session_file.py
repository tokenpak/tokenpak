# SPDX-License-Identifier: Apache-2.0
"""Read the session file of a client, from the place where the last read ended.

Clients write one JSON record for each line and only add to the file. A hook
has only seconds, so it reads only the new lines, and of a very large file
only a part; its next call goes on there.

The caller keeps a state for each file. This module uses three keys of it:
``head`` (hash of the first line, to notice another file), ``offset`` (the
first byte that was not read) and ``partial`` (there is more to read).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

MAX_LINE_BYTES = 4 * 1024 * 1024
HOOK_READ_BYTES = 256 * 1024 * 1024
_YEAR_3000 = 32_503_680_000


def time_of(stamp: object) -> float:
    """The time of a record. A time that has no local day on this system is an error."""
    if not isinstance(stamp, str):
        raise ValueError("the record has no time")
    try:
        seconds = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (OSError, OverflowError):
        seconds = -1
    if not 0 <= seconds < _YEAR_3000:
        raise ValueError("the record has a wrong time")
    return seconds


@contextmanager
def open_file(path: Path) -> Iterator[BinaryIO]:
    """Open a regular file for reading. A link or a pipe is refused."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("a session file must be a regular file")
        yield handle


def start(handle: BinaryIO, state: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """The place for this read, and whether *state* belongs to this file.

    A client can write a file anew, also with more in it than before.
    """
    handle.seek(0)
    head = hashlib.sha256(handle.readline(MAX_LINE_BYTES)).hexdigest()
    offset = (state or {}).get("offset")
    goes_on = False
    if state and state.get("head") == head and type(offset) is int and offset > 0:
        handle.seek(offset - 1)
        goes_on = handle.read(1) == b"\n"
    return {"head": head, "offset": offset if goes_on else 0, "partial": False}, goes_on


def new_lines(
    handle: BinaryIO,
    state: dict[str, Any],
    skip: Callable[[bytes], bool],
    *,
    most: int = HOOK_READ_BYTES,
    longest: int = MAX_LINE_BYTES,
    strict: bool = False,
) -> Iterator[bytes]:
    """Each complete new line that *skip* does not leave out.

    *skip* gets the first *longest* bytes of a line. A longer line that it
    wants is left out too, or an error with *strict*. The place in *state*
    moves behind a line when the caller asks for the next one.
    """
    handle.seek(state["offset"])
    end = state["offset"] + most
    while raw := handle.readline(longest + 1):
        if state["offset"] >= end:
            state["partial"] = True
            return
        length = len(raw)
        left_out = skip(raw)
        if not left_out and length > longest:
            if strict:
                raise ValueError("a line of the session file exceeds the read limit")
            left_out = True
        while left_out and not raw.endswith(b"\n"):
            raw = handle.readline(longest + 1)  # Large text, read in parts.
            if not raw:
                break
            length += len(raw)
        if not raw.endswith(b"\n"):
            return  # The client may not have finished the last line.
        if not left_out:
            yield raw
        state["offset"] += length
