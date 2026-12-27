# SPDX-License-Identifier: Apache-2.0
"""Which folder a record comes from, as a keyed ID. A folder in doubt has no ID.

Off: nothing in TokenPak calls this module. No path is returned, logged or put in an
error. See docs/companion-task-events.md.
"""

from __future__ import annotations

import os
import platform
import stat
import sys
from collections.abc import Callable, Collection
from pathlib import Path

from ._task_capture import _digest

__all__: list[str] = []

# FS_IOC_GETVERSION of 64-bit x86 and ARM. Other processors can use another number.
_GENERATION = 0x80087601


def _number(folder: Path) -> tuple[tuple[int, ...], str] | None:
    """What no other folder has, also after this one is deleted, and its mount on Linux.

    The first number is the disk. None if in doubt.
    """
    if sys.platform == "win32":
        import ctypes

        name = str(folder)
        if name.startswith("\\\\") and not (name.startswith("\\\\?\\") and name[5:6] == ":"):
            return None  # A network path has the number of the same local folder.
        volume, system = (ctypes.create_unicode_buffer(size) for size in (len(name) + 2, 64))
        call = ctypes.WinDLL("kernel32")
        if not (
            call.GetVolumePathNameW(name, volume, len(volume))
            and call.GetVolumeInformationW(volume, None, 0, None, None, None, system, len(system))
            and system.value == "NTFS"
        ):
            return None
        found = os.stat(folder)
        # Python before 3.12 has only these 32 bits of the disk number.
        number = found.st_dev & 0xFFFFFFFF, found.st_ino
        return (number, "") if stat.S_ISDIR(found.st_mode) else None
    if sys.platform == "linux" and platform.machine() in ("x86_64", "aarch64"):
        import fcntl

        try:
            file = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                found = os.fstat(file)
                # A deleted folder's number is used again at once, with another generation.
                made = fcntl.ioctl(file, _GENERATION, bytes(8))[:4]
                # A bind mount has the same disk number, so only this tells it.
                with open(f"/proc/self/fdinfo/{file}", encoding="ascii") as info:
                    mount = next((line for line in info if line.startswith("mnt_id:")), "")
            finally:
                os.close(file)
        except OSError:  # Also a folder above the home folder can be one of those.
            return None
        number = found.st_dev, found.st_ino, int.from_bytes(made, sys.byteorder)
        return (number, mount) if mount else None
    return None


def _first(path: str | Path, key: bytes, chosen: Callable[[str, bool], bool]) -> str | None:
    """The ID of the first folder, from *path* up, that is *chosen*. A doubt ends the search."""
    if type(key) is not bytes or len(key) != 32:
        raise ValueError("Expected a 32-byte key")
    try:
        if not Path(path).is_absolute():  # An empty path is the current folder.
            return None
        folder, home = (Path(item).resolve(strict=True) for item in (path, Path.home()))
        above = (home, *home.parents)  # By name too, because a number can be missing.
        refused = {item[0] for item in map(_number, above) if item}
        mounts = set()
        while folder != folder.parent and folder not in above:
            git = _has_git(folder)  # First, so that a folder that goes away has no number.
            known = _number(folder)
            if known is None or known[0] in refused:
                return None
            number, mount = known
            mounts.add((number[0], mount))
            if len(mounts) > 1:  # What is mounted in a project can belong to another one.
                return None
            found = _digest(key, "folder", *number)
            if chosen(found, git):
                return found
            folder = folder.parent
    except (OSError, RuntimeError, ValueError):  # Without the path that they can have.
        pass
    return None


def _has_git(folder: Path) -> bool:
    try:
        os.lstat(folder / ".git")
    except FileNotFoundError:
        return False
    return True


def root_id(path: str | Path, key: bytes) -> str | None:
    """The ID of exactly this folder, for the list of the host."""
    return _first(path, key, lambda found, git: True)


def folder_id(path: str | Path, key: bytes, listed: Collection[str]) -> str | None:
    """The ID of the project folder of a record: the first that is listed or has ``.git``.

    The home folder, all folders above it and a root are never one.
    """
    return _first(path, key, lambda found, git: git or found in listed)
