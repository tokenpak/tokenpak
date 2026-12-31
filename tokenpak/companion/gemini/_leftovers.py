# SPDX-License-Identifier: Apache-2.0
"""Clear what a removal left behind when it was ended in the middle of a change.

Such a stop can leave the ownership record of a configuration file, or an unfinished
copy of it beside the file.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path

from tokenpak.core import _parts

from ._atomic_io import (
    _RECORD_SUFFIX,
    locked,
    resolve_write_target,
    state_dir_for,
)


def names_tokenpak(file: Path) -> bool:
    """Whether the text of *file* names TokenPak, also if nothing else can read it."""
    try:
        data = file.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return b"tokenpak" in data.replace(b"\0", b"").lower()  # A UTF-16 text has zero bytes.


def _record(target: Path) -> Path:
    """The ownership record of *target*, in TokenPak's own folder."""
    return state_dir_for(target) / f"{target.name}{_RECORD_SUFFIX}"


def _has_record(target: Path) -> bool:
    record = _record(target)
    return record.is_file() and not record.is_symlink() and not record.parent.is_symlink()


def has_leftovers(file: Path) -> bool:
    """Whether a stopped removal left something that the next one can delete.

    Nothing is changed. For the copies that always stay see ``retained_copies``.
    """
    target = resolve_write_target(file)
    return _has_record(target) or any(
        _parts.named(path, _parts.OWN) for path in (target, _record(target))
    )


def retained_copies(file: Path) -> list[str]:
    """A line for each copy of *file* and of its record that a removal only names.

    Nothing is changed and no lock file is made.
    """
    try:
        target = resolve_write_target(file)
    except (OSError, RuntimeError, ValueError):
        return []  # A link that leads nowhere has no copies beside its file.
    return [
        _parts.stays(copy)
        for path in (target, _record(target))
        for copy in _parts.named(path, f"{_parts.HIDDEN}|{_parts.OWN}")
    ]


def report_copies(file: Path) -> Iterator[tuple[bool, str]]:
    """Clear the unfinished copies of *file* and of its record, and name each that stays."""
    target = resolve_write_target(file)  # They are beside the file that a link names.
    for path in (target, _record(target)):
        yield from _parts.report(path, _parts.HIDDEN, partial(locked, file))


def clear_records(file: Path) -> Iterator[tuple[bool, str]]:
    """After the removal: delete the record if nothing of TokenPak is in *file*."""
    if not _has_record(resolve_write_target(file)):
        return
    with locked(file) as real:
        record = _record(real)
        if names_tokenpak(real):
            yield False, f"left {record}: {file} still names TokenPak"
        elif _has_record(real):
            record.unlink()
            yield True, f"deleted the record of an earlier removal: {record}"
