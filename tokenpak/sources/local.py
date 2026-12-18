"""Local filesystem connector."""

import fnmatch
import os
from datetime import datetime
from pathlib import Path
from stat import S_ISREG
from typing import Iterator, Optional

from .base import Connector, RemoteFile

# fnmatch compares names through os.path.normcase, which on Windows treats "\"
# and "/" alike. Elsewhere a backslash is an ordinary file name character, so a
# filter keeps it literal there.
_BACKSLASH_SEPARATES = os.sep == "\\"


def _matches(path: str, pattern: str) -> bool:
    """Keep shell-style filters and let a leading or inner **/ match no directory."""
    if _BACKSLASH_SEPARATES:
        pattern = pattern.replace("\\", "/")
    if fnmatch.fnmatch(path, pattern):
        return True
    if "**/" not in pattern:
        return False
    # fnmatch("file.md", "**/*.md") misses files in the root. Walk pattern
    # segments without enumerating every combination of optional directories.
    parts = path.split("/")
    segments = pattern.split("/")
    offsets = {0}
    for index, segment in enumerate(segments):
        if segment == "**":
            # A final ** needs at least one more component, as with fnmatch:
            # "**/build/**" matches files inside build/, not a file named build.
            final = index == len(segments) - 1
            offsets = set(range(min(offsets) + int(final), len(parts) + 1))
        else:
            offsets = {
                i + 1 for i in offsets if i < len(parts) and fnmatch.fnmatch(parts[i], segment)
            }
        if not offsets:
            return False
    return len(parts) in offsets


class LocalConnector(Connector):
    """
    Connector for local directories.

    Free tier — no authentication required.
    """

    name = "local"
    tier = "free"

    def connect(self) -> bool:
        """Verify source path exists."""
        return Path(self.config.source_path).is_dir()

    def list_files(self, since: Optional[str] = None) -> Iterator[RemoteFile]:
        """Yield regular files with portable relative names and native source IDs.

        A link to a regular file is listed under the link's own path. Links to
        directories are not followed.
        """
        root = Path(self.config.source_path).resolve()
        since_ts = None
        if since:
            # Python 3.10's fromisoformat does not recognize a UTC Z suffix.
            stamp = since[:-1] + "+00:00" if since.endswith("Z") else since
            since_ts = datetime.fromisoformat(stamp).timestamp()

        max_size = self.config.max_file_size_mb * 1024 * 1024

        for directory, subdirs, filenames in os.walk(root, followlinks=False):
            # Sort per directory to keep sync results repeatable without
            # loading the whole vault into memory.
            subdirs.sort()
            for name in sorted(filenames):
                path = Path(directory, name)
                rel_path = path.relative_to(root).as_posix()
                if any(_matches(rel_path, p) for p in self.config.exclude_patterns):
                    continue
                if not any(_matches(rel_path, p) for p in self.config.include_patterns):
                    continue
                try:
                    # Follow a link to a file, as is_file() and stat() did before:
                    # the link keeps its own relative path and source ID, and the
                    # size and time come from the target. A dangling or looping
                    # link raises here and is skipped. The walk lists a link to a
                    # directory under subdirs and does not descend into it.
                    info = os.stat(path)
                except OSError:
                    continue
                if not S_ISREG(info.st_mode) or info.st_size > max_size:
                    continue
                if since_ts is not None and info.st_mtime < since_ts:
                    continue

                yield RemoteFile(
                    path=rel_path,
                    source_id=str(path),
                    size_bytes=info.st_size,
                    modified_at=datetime.fromtimestamp(info.st_mtime).isoformat(),
                    file_type=path.suffix.lower().lstrip("."),
                )

    def get_content(self, file: RemoteFile) -> bytes:
        """Read file content."""
        return Path(file.source_id).read_bytes()
