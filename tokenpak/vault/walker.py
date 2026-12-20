"""Directory walker with file type detection.

No index holds a file with secrets, such as ``.env`` or a private key, a file
outside the indexed folder that a link leads to, or a file that ``.gitignore``
or TokenPak's own ignore file names. Each builder of an index uses :class:`_IndexFilter`.
"""

import fnmatch
import logging
import os
import re
import sqlite3
import stat
import sys
import typing
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Callable, Collection, Iterable, List, Mapping, NamedTuple, Tuple

from tokenpak.vault.config import _IGNORE_FILES

if typing.TYPE_CHECKING:
    from tokenpak.core.registry import BlockRegistry

logger = logging.getLogger(__name__)

# Supported file extensions → type mapping
FILE_TYPES = {
    ".md": "text",
    ".txt": "text",
    ".html": "text",
    ".htm": "text",
    ".rst": "text",
    ".adoc": "text",
    ".py": "code",
    ".js": "code",
    ".ts": "code",
    ".jsx": "code",
    ".tsx": "code",
    ".go": "code",
    ".rs": "code",
    ".rb": "code",
    ".java": "code",
    ".c": "code",
    ".cpp": "code",
    ".h": "code",
    ".sh": "code",
    ".bash": "code",
    ".sql": "code",
    ".css": "code",
    ".json": "data",
    ".csv": "data",
    ".tsv": "data",
    ".yaml": "data",
    ".yml": "data",
    ".toml": "data",
    ".env": "data",
    ".cfg": "data",
    ".ini": "data",
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".flac": "audio",
    ".ogg": "audio",
    ".mp4": "video",
    ".mkv": "video",
    ".avi": "video",
    ".mov": "video",
    ".webm": "video",
}

# Basename-based mappings for dotfiles with no "suffix" via pathlib.
FILE_NAME_TYPES = {
    ".env": "data",
}

# Directories to always skip
SKIP_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    ".env",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
    ".cargo",
}

# Files that no index holds, whatever the ignore files say. Lower case.
_NEVER_INDEXED = (
    ".env*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*.secret*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.ico",
)
# The same, but not for source code and guides about secrets.
_SECRET_DATA = (
    "*.env.*",
    "secret.*",
    "secrets.*",
    "credentials.*",
    "*[-_]credentials.*",
    "*secrets.json",
    "*credentials.json",
    "*accesskeys.csv",
    "*.key.txt",
    "*.pem.txt",
    "rootkey*.csv",
    "serviceaccount*.json",
    "kubeconfig*",
)
# `prod-secret.yaml`, `credentials-prod.json`: the word stands alone in the name. A text
# such as `the-secret-garden.txt` is one only with the word at its end.
_SECRET_WORD = (
    r"(?:.*[-_.])?(?:(?:secrets?|credentials?|service[-_]account)(?:[-_.].*)?"
    r"\.(?:json|ya?ml|toml|ini|cfg|csv|tsv|xml)|(?:secrets?|credentials?)(?:[-_]keys?)?\.txt)\Z"
)
_CODE = ".py .js .ts .jsx .tsx .go .rs .rb .java .c .cpp .cc .h .hpp .cs .kt .kts .php .proto"
_GUIDES = ".scala .svelte .swift .tf .vue .css .sql .md .rst .adoc .html .htm"
_CODE_OR_GUIDE = tuple(f"{_CODE} {_GUIDES}".split())


def _any_of(patterns: Iterable[str]) -> "re.Pattern[str]":
    return re.compile("|".join(fnmatch.translate(pattern) for pattern in patterns))


_NEVER_INDEXED_NAME = _any_of(_NEVER_INDEXED)
_SECRET_DATA_NAME = re.compile(f"{_any_of(_SECRET_DATA).pattern}|{_SECRET_WORD}")

# Max file size to process (10MB)
MAX_FILE_SIZE = 10 * 1024 * 1024


def _never_indexed(path: str) -> bool:
    """Whether the name of *path* is the one of an image or a file with secrets."""
    written = re.split(r"[\\/]", str(path))[-1]
    name = written.lower()
    if _NEVER_INDEXED_NAME.match(name):
        return True
    if name.endswith(_CODE_OR_GUIDE):
        return False
    words = re.sub("(?<=[a-z0-9])(?=[A-Z])", "-", written).lower()  # clientSecret.json
    return any(map(_SECRET_DATA_NAME.match, (name, words)))


_IGNORE_TOKEN = re.compile(
    r"\*+|\[(?P<not>[!^]?)(?P<set>\]?(?:\\.|[^]\\])*)\]|\\?.",
    re.DOTALL,
)


def _name_pattern(name: str) -> "re.Pattern[str]":
    """One name of a line in an ignore file. Raises ValueError when it is not complete."""
    pieces: "list[list[str]]" = [[]]  # What is between the stars
    for token in _IGNORE_TOKEN.finditer(name):
        text = token[0]
        if text[0] == "*":
            pieces.append([])
        elif text == "?":
            pieces[-1].append(".")
        elif token["set"]:
            chars = re.sub(r"\\(.)|([\[&~|])", lambda m: re.escape(m[1] or m[2]), token["set"])
            pieces[-1].append(f"[{'^' if token['not'] else ''}{chars}]")
        elif text in ("[", "\\"):
            raise ValueError(name)
        else:
            pieces[-1].append(re.escape(text[-1]))
    chunks = ["".join(piece) for piece in pieces]
    first, *middle, last = chunks if len(chunks) > 1 else (chunks[0], "")
    # The first place that fits is enough for each chunk but the last. Without
    # this, "a*a*a*a*b" tries every combination of places.
    out = first + "".join(
        f"(?=(?P<c{number}>.*?{chunk}))(?P=c{number})" for number, chunk in enumerate(middle)
    )
    flags = re.IGNORECASE if sys.platform in ("win32", "darwin") else 0
    return re.compile(out + (".*" if len(chunks) > 1 else "") + last, flags | re.DOTALL)


class _IgnoreRule(NamedTuple):
    """One line of an ignore file."""

    names: "list[re.Pattern[str] | None]"  # None is "**": any number of folders
    in_any_folder: bool
    again: bool  # The line starts with "!", so it includes files again.
    only_folders: bool

    @classmethod
    def of(cls, line: str) -> "_IgnoreRule | None":
        """The rule of a line, or None for a comment or a line that Git ignores."""
        text = line.rstrip(" ")
        if len(text) < len(line) and (len(text) - len(text.rstrip("\\"))) % 2:
            text += " "  # "\\ " is a space of the name.
        line = text
        again = line.startswith("!")
        path = line[again:].removesuffix("/")
        if not path or line.startswith("#"):
            return None
        # A slash at the start or in the middle binds the line to its folder.
        bound = "/" in path
        names = path.removeprefix("/").split("/")
        try:
            return cls(
                [
                    None if bound and len(name) > 1 and not name.strip("*") else _name_pattern(name)
                    for name in names
                ],
                not bound,
                again,
                line.endswith("/"),
            )
        except (ValueError, re.error):
            return None

    def fits(self, parts: "tuple[str, ...]", is_folder: bool) -> bool:
        if self.only_folders and not is_folder:
            return False
        if self.in_any_folder:
            parts = parts[-1:]
        places = {0}  # How many parts the names until now can take
        for position, name in enumerate(self.names):
            if name is None:
                least = min(places) + (position == len(self.names) - 1)
                places = set(range(least, len(parts) + 1))
            else:
                places = {n + 1 for n in places if n < len(parts) and name.fullmatch(parts[n])}
            if not places:
                return False
        return len(parts) in places


class _IndexFilter:
    """Which files below a folder can be in an index.

    A walk does not go into hidden folders and *skip_dirs*. None is for a check
    of an index: the user can have indexed such a folder by its own name.
    """

    def __init__(
        self,
        root: "str | os.PathLike[str]",
        ignore_files: Iterable[str] = _IGNORE_FILES,
        skip_dirs: "Collection[str] | None" = SKIP_DIRS,
    ):
        self.root = os.path.abspath(root)
        self._skip_dirs = skip_dirs
        self._ignore_files = tuple(ignore_files)
        # One object serves one walk or one batch of events, so nothing here gets old.
        self._rules = lru_cache(maxsize=None)(self._read_rules)
        self.folder = lru_cache(maxsize=None)(self._folder)

    @cached_property
    def _real_root(self) -> str:
        return os.path.realpath(self.root)

    @cached_property
    def _for_targets(self) -> "_IndexFilter":
        """The filter for the file that a link leads to: always the one of a walk."""
        if self._skip_dirs is not None:
            return self
        return _IndexFilter(self.root, self._ignore_files)

    def _read_rules(self, folder: str) -> "list[_IgnoreRule]":
        rules = []
        for name in self._ignore_files:
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8-sig", errors="replace") as file:
                    rules += [
                        rule for line in file.read().split("\n") if (rule := _IgnoreRule.of(line))
                    ]
            except (OSError, ValueError) as exc:
                if os.path.isfile(path):
                    logger.warning("%s has no effect, it cannot be read: %s", path, exc)
        return rules

    def parts(self, path: str) -> "tuple[str, ...] | None":
        """The parts of *path* below the folder, or None when it is not below it."""
        for root in dict.fromkeys((self.root, self._real_root)):
            try:
                parts = Path(os.path.relpath(path, root)).parts
            except ValueError:  # Another drive.
                continue
            if parts and parts[0] != os.pardir:
                return parts
        return None

    def ignored(self, parts: "tuple[str, ...]", is_folder: bool = False) -> bool:
        """Whether the ignore files name this path. The last line that matches counts."""
        ignored, folder = False, self.root
        for depth, part in enumerate(parts):
            for rule in self._rules(folder):
                if rule.fits(parts[depth:], is_folder):
                    ignored = not rule.again
            folder = os.path.join(folder, part)
        return ignored

    def below_ignored(self, parts: "tuple[str, ...]") -> bool:
        """Whether the ignore files name this file or a folder that it is in."""
        folders = (parts[:depth] for depth in range(1, len(parts)))
        return any(self.ignored(folder, True) for folder in folders) or self.ignored(parts)

    def _folder(self, path: str) -> bool:
        """Whether a walk goes into this folder. Its parents are allowed already."""
        parts = self.parts(path)
        if parts is None:
            return False
        if self._skip_dirs is not None:
            if parts[-1].startswith(".") or parts[-1] in self._skip_dirs:
                return False
        if self.ignored(parts, True):
            return False
        # Not into a link or, on Windows, a junction.
        expected = os.path.join(self._real_root, *parts)
        return os.path.normcase(os.path.realpath(path)) == os.path.normcase(expected)

    def file(self, path: str) -> bool:
        """Whether this file can be in the index. Its folders are allowed already."""
        parts = self.parts(path)
        if parts is None or _never_indexed(path) or self.ignored(parts):
            return False
        if not os.path.islink(path):
            return True
        target = os.path.realpath(path)
        return not os.path.islink(target) and self._for_targets.path(target)

    def path(self, path: str) -> bool:
        """The same for a path that does not come from a walk."""
        parts = self.parts(path)
        if parts is None:
            return False
        folders = (os.path.join(self.root, *parts[:depth]) for depth in range(1, len(parts)))
        return all(map(self.folder, folders)) and self.file(path)


def _not_for_index(
    filters: "Iterable[_IndexFilter]", others: "Iterable[_IndexFilter]" = ()
) -> "Callable[[str], bool]":
    """A check for the paths of an index that must go.

    These are files with secrets, in any folder, and below the folders of
    *filters* also the files that are deleted or that these filters refuse.
    A file that one of the *others* allows stays: the index can hold a folder
    and another one inside of it.
    """
    folders = [each for each in filters if os.path.isdir(each.root)]
    allowing = [*folders, *others]

    def check(path: str) -> bool:
        if _never_indexed(path):
            return True
        if all(each.parts(path) is None for each in folders):
            return False
        return not (os.path.exists(path) and any(each.path(path) for each in allowing))

    return check


def _remove_rows(
    registry: "BlockRegistry", must_go: "Callable[[str], bool]", clean: bool = True
) -> int:
    """Remove the files that *must_go* names from the registry. Return their number.

    SQLite can leave the text of a deleted row in its file until it writes the
    file anew. That takes time for a large file, so without *clean* it happens
    now only for a file with secrets. ``user_version`` is 0 until it is done,
    also when the program ends in the middle of it.
    """
    removed = []
    with registry.batch_transaction() as conn:
        for (stored,) in conn.execute("SELECT path FROM blocks").fetchall():
            path = registry._decode_path(stored)
            if isinstance(path, str) and must_go(path):
                conn.execute("DELETE FROM blocks WHERE path = ?", (stored,))
                removed.append(path)
        if removed:
            conn.execute("PRAGMA user_version = 0")
    if clean or any(map(_never_indexed, removed)):
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("PRAGMA temp_store = FILE")  # It can be larger than the memory.
                conn.execute("VACUUM")
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                pages = "SELECT page_count * page_size FROM pragma_page_count, pragma_page_size"
                # Windows does not shorten a file that another program has open.
                if busy or os.path.getsize(registry.db_path) > conn.execute(pages).fetchone()[0]:
                    raise sqlite3.OperationalError("another program has it open")
                conn.execute("PRAGMA user_version = 1")
        except sqlite3.Error as exc:
            logger.warning(
                "%s can still hold text of files that are no longer in the index: %s. "
                "The next `tokenpak index` tries again.",
                registry.db_path,
                exc,
            )
        finally:
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA busy_timeout = 30000")
    return len(removed)


def _secret_entry(block_id: str, entry: "Mapping[str, object]") -> bool:
    """Whether an entry of a vault index is a file with secrets.

    An older version can have made the index. Nothing may load such an entry,
    also before `tokenpak vault repair` takes it out.
    """
    return (entry.get("source_type") or "filesystem") == "filesystem" and _never_indexed(
        str(entry.get("source_path") or block_id)
    )


def _vault_files(blocks: "Mapping[str, object]") -> "dict[str, str]":
    """The path of each block that is a file of the vault, not the text of an adapter."""
    return {
        block_id: str(entry["source_path"])
        for block_id, entry in blocks.items()
        if isinstance(entry, dict)
        and (entry.get("source_type") or "filesystem") == "filesystem"
        and entry.get("source_path")
    }


def _remove_block_files(blocks_dir: Path, old: Iterable[str], new: Iterable[str]) -> None:
    """Delete the texts of the *old* blocks that are not in *new*.

    Also the ones of files with secrets that no index names any more.
    """
    for file in _unused_block_files(blocks_dir, old, new):
        try:
            file.unlink()
        except FileNotFoundError:
            continue
        except OSError:  # On Windows also a file that is only for reading.
            try:
                file.chmod(stat.S_IWRITE | stat.S_IREAD)
                file.unlink()
            except OSError as exc:
                logger.warning("%s is not in the index, but stays: %s", file, exc)


def _unused_block_files(blocks_dir: Path, old: Iterable[str], new: Iterable[str]) -> "list[Path]":
    # A file system can treat Notes.md.txt and notes.md.txt as one file.
    gone, used = set(old), {block_id.lower() for block_id in new}
    # A link can lead to a folder with other files of the user.
    here = os.path.join(os.path.realpath(blocks_dir.parent), blocks_dir.name)
    own_folder = os.path.normcase(os.path.realpath(blocks_dir)) == os.path.normcase(here)
    unused = []
    for file in blocks_dir.glob("*.txt"):
        block_id = file.name[:-4]
        if block_id.lower() in used:
            continue
        # A block id has dots for slashes, and a dot at its start can be missing.
        parts = block_id.split(".")
        names = (".".join(parts[start:]) for start in range(len(parts)))
        if block_id in gone or (
            own_folder and any(_never_indexed(n) or _never_indexed("." + n) for n in names)
        ):
            unused.append(file)
    return unused


def walk_directory(root: str, max_size: int = MAX_FILE_SIZE) -> List[Tuple[str, str, int]]:
    """
    Recursively walk a directory and return processable files.

    Not in the result: files with secrets, images, files that ``.gitignore`` or
    TokenPak's own ignore file names, and links that lead out of *root*.

    Returns:
        List of (absolute_path, file_type, size_bytes) tuples.
    """
    root = os.path.abspath(root)
    results = []
    allowed = _IndexFilter(root)

    for dirpath, dirnames, filenames in os.walk(root):
        # Prune skip directories (in-place modification)
        dirnames[:] = [d for d in dirnames if allowed.folder(os.path.join(dirpath, d))]

        for filename in filenames:
            filepath = os.path.join(dirpath, filename)
            file_type = detect_file_type(filepath)
            if file_type is None or not allowed.file(filepath):
                continue

            try:
                size = os.path.getsize(filepath)
            except OSError:
                continue

            if size == 0 or size > max_size:
                continue

            results.append((filepath, file_type, size))

    return sorted(results, key=lambda x: x[0])


def detect_file_type(path: str) -> str | None:
    """Detect file type from extension."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext in FILE_TYPES:
        return FILE_TYPES[ext]
    return FILE_NAME_TYPES.get(p.name.lower())
