"""Cheap process-local descriptor pressure check for the health endpoint."""

from __future__ import annotations

import errno
import os
import sys


def descriptor_pressure() -> bool:
    """Report pressure at 90% of the process's finite descriptor soft limit.

    Linux procfs and macOS devfs include the directory descriptor used during
    enumeration; subtract that temporary descriptor. Windows has no Unix FD
    limit, so it keeps the existing health behavior. An unavailable probe is
    not evidence of exhaustion, but EMFILE/ENFILE is.
    """
    if sys.platform not in ("linux", "darwin"):
        return False
    try:
        import resource

        limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if limit == resource.RLIM_INFINITY:
            return False
        directory = "/proc/self/fd" if sys.platform == "linux" else "/dev/fd"
        count = max(0, len(os.listdir(directory)) - 1)
        return count * 10 >= limit * 9
    except OSError as exc:
        return exc.errno in (errno.EMFILE, errno.ENFILE)
    except ImportError:
        return False
