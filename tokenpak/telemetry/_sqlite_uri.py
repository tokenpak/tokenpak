"""Read-only SQLite URIs that name the same file as a native open."""

from __future__ import annotations

import os
from urllib.parse import quote


def readonly_uri(path: str | os.PathLike[str]) -> str:
    """Return a ``mode=ro`` SQLite URI for the file ``sqlite3.connect(path)`` opens.

    ``Path.as_uri()`` turns Windows extended-length (``\\\\?\\C:\\...``) and UNC
    (``\\\\server\\share\\...``) paths into URI authorities that SQLite rejects or
    reads as a local path, and an unencoded ``file:`` string ends the path at
    ``?`` or ``#``. Percent-encoding every byte of the absolute native path
    leaves nothing for SQLite to parse: it decodes the bytes back to that path.
    """
    native = os.fsencode(os.path.abspath(os.fspath(path)))
    return f"file:{quote(native, safe='')}?mode=ro"
