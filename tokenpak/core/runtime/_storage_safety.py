# SPDX-License-Identifier: Apache-2.0
"""Which files belong to one database, and how a command deletes files safely.

SQLite keeps committed rows in ``<name>-wal`` until a connection moves them
into the database. So the files of a database are kept together, or they are
deleted together, the database first. A link (a symbolic link or an NTFS
junction) can point at anything, so :func:`delete` refuses it, and a link inside
a folder goes without what it points at.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path

#: The files that SQLite and TokenPak keep beside a database.
SIDECARS = ("-wal", "-shm", "-journal", ".nonempty")

_DATABASE = re.compile(r"(.+?\.(?:db3?|sqlite3?))(?:[-.].*)?", re.IGNORECASE)


def database_of(name: str) -> str | None:
    """The database that a file belongs to: ``a.db`` for ``a.db``, ``a.db-wal``, ``a.db.bak``."""
    found = _DATABASE.fullmatch(name)
    return found[1] if found else None


def is_link(path: Path) -> bool:
    """Whether *path* is a symbolic link or, on Windows, a junction."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        # A path below a file is not there. Windows says so with ``FileNotFoundError``.
        return False
    junction = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return stat.S_ISLNK(info.st_mode) or (
        junction is not None and getattr(info, "st_reparse_tag", 0) == junction
    )


def delete(path: Path) -> bool:
    """Delete a file, a folder, or a database with its files.

    Return whether something was there. Raise ``OSError`` if *path* is a link or
    cannot be deleted. A link inside a folder goes, what it points at stays.
    """
    files = [path]
    if database_of(path.name) == path.name:
        files += [path.with_name(path.name + ending) for ending in SIDECARS]
    for file in files:
        if is_link(file):
            raise OSError(f"{file} is a link")
    found = False
    for file in files:
        try:
            if stat.S_ISDIR(os.lstat(file).st_mode):
                shutil.rmtree(file)
            else:
                file.unlink()
            found = True
        except FileNotFoundError:
            pass
    return found
