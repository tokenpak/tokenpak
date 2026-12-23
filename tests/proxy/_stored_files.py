"""Read what a proxy left on disk."""

from __future__ import annotations

from pathlib import Path


def read_files(home: Path) -> dict[Path, bytes]:
    """The content of each file below *home*.

    SQLite moves its log into the database and deletes it when the last connection
    closes. Then this reads all files again: the text of the log can be in a file
    that was read before.
    """
    for _ in range(50):
        # The whole list first: a log that goes after the first read must raise.
        paths = [path for path in home.rglob("*") if path.is_file()]
        try:
            return {path: path.read_bytes() for path in paths}
        except FileNotFoundError:
            continue
    raise AssertionError("files kept disappearing while they were read")
