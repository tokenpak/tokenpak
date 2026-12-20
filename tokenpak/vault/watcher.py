"""TokenPak Agent Vault File Watcher — auto re-indexing on file changes.

Implements `tokenpak index --watch` (task 1.5).

Usage::

    from tokenpak.vault.watcher import VaultWatcher, WatcherConfig

    config = WatcherConfig(watch_paths=["~/myproject"])
    watcher = VaultWatcher(config)
    watcher.start(blocking=True)  # Ctrl+C to stop
"""

from __future__ import annotations

import ctypes
import fnmatch
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Protocol, cast

from tokenpak.vault.config import _IGNORE_FILES, _registered_vault_paths
from tokenpak.vault.walker import (
    _IndexFilter,
    _never_indexed,
    _not_for_index,
    _remove_rows,
)

if TYPE_CHECKING:
    # Forward-ref only — actual import is delayed inside the start() path
    # behind a watchdog-availability guard (see line ~99).
    from watchdog.events import FileSystemEvent
    from watchdog.observers.api import BaseObserver

    from tokenpak.core.registry import BlockRegistry

logger = logging.getLogger(__name__)


def _long_path(path: str) -> str:
    """*path* without the short names of Windows, such as ``CREDEN~1.INI``."""
    windll = getattr(ctypes, "windll", None)
    if "~" not in path or windll is None:
        return path
    buffer = ctypes.create_unicode_buffer(32768)
    # 0 for a path that does not exist any more.
    size = windll.kernel32.GetLongPathNameW(path, buffer, len(buffer))
    return buffer.value if 0 < size < len(buffer) else path


class _TextProcessor(Protocol):
    def process(self, content: str, path: str = "") -> str: ...


DEFAULT_IGNORE_PATTERNS = [
    "*.pyc",
    "*.pyo",
    "__pycache__",
    ".git",
    ".svn",
    "*.swp",
    "*.swo",
    "*.tmp",
    ".DS_Store",
    "node_modules",
    ".tox",
    ".venv",
    "venv",
    "*.egg-info",
    "dist",
    "build",
]


@dataclass
class WatcherConfig:
    """Configuration for the file watcher."""

    watch_paths: list[str]
    debounce_ms: int = 500
    recursive: bool = True
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS))
    db_path: Optional[str] = None
    use_gitignore: bool = True
    use_tokenpakignore: bool = True


@dataclass
class WatcherStats:
    events_received: int = 0
    reindexes_triggered: int = 0
    files_reindexed: int = 0
    started_at: float = field(default_factory=time.time)

    def uptime_seconds(self) -> float:
        return time.time() - self.started_at


class VaultWatcher:
    """Watch directories and trigger re-indexing on file changes.

    Features:
    - watchdog-based filesystem events (inotify/FSEvents)
    - Debounced re-indexing: coalesces rapid bursts into one reindex
    - Pattern filtering (ignore __pycache__, .git, etc.)
    - Status / stats reporting
    - Graceful Ctrl+C handling when blocking=True
    """

    def __init__(
        self, config: WatcherConfig, on_change: Optional[Callable[[str], None]] = None
    ) -> None:
        self.config = config
        self.on_change = on_change
        self._running = False
        self._stats = WatcherStats()
        self._pending: Dict[str, float] = {}
        self._debounce_lock = threading.Lock()
        self._debounce_thread: Optional[threading.Thread] = None
        self._observer: BaseObserver | None = None
        self._filters: List[_IndexFilter] = []
        self._checks: List[_IndexFilter] = []
        self._index_checked = False
        self._load_ignore_files()

    def start(self, blocking: bool = False) -> None:
        """Start watching. If blocking=True, run until Ctrl+C."""
        watched = self._resolve_watch_paths()
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            raise RuntimeError("watchdog is required: pip install watchdog")

        self._stats = WatcherStats()
        self._running = True
        watcher_ref = self

        class _Handler(FileSystemEventHandler):
            def on_any_event(self, event: FileSystemEvent) -> None:
                # The watcher itself opens and reads the files.
                if event.event_type in ("opened", "closed_no_write"):
                    return
                # A folder that is moved away can give one event for all its files.
                if event.is_directory and event.event_type != "deleted":
                    return
                # A moved file has a second path: the one that it has now.
                for name in ("src_path", "dest_path"):
                    path = getattr(event, name, None)
                    if path and not watcher_ref._should_ignore(path):
                        watcher_ref._on_fs_event(path)

        observer: BaseObserver = Observer()
        for watch_dir in watched:
            observer.schedule(_Handler(), watch_dir, recursive=self.config.recursive)
            logger.info("Watching: %s", watch_dir)

        observer.start()
        self._observer = observer

        self._debounce_thread = threading.Thread(
            target=self._debounce_loop, daemon=True, name="tp-watcher-debounce"
        )
        self._debounce_thread.start()

        if blocking:
            self._run_blocking()

    def stop(self) -> None:
        """Stop watching gracefully."""
        self._running = False
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=5)
            self._observer = None

    @property
    def is_running(self) -> bool:
        return self._running

    def status(self) -> dict[str, object]:
        """Return a status/stats dict."""
        s = self._stats
        watched = self._resolve_watch_paths()
        return {
            "running": self._running,
            "watched_paths": watched,
            "debounce_ms": self.config.debounce_ms,
            "uptime_seconds": round(s.uptime_seconds(), 1),
            "events_received": s.events_received,
            "reindexes_triggered": s.reindexes_triggered,
            "files_reindexed": s.files_reindexed,
        }

    def _resolve_watch_paths(self) -> list[str]:
        """Resolve OS-supported paths or report the offending configuration entry."""
        watched = []
        for raw_path in self.config.watch_paths:
            try:
                watched.append(str(Path(raw_path).expanduser().resolve(strict=True)))
            except (OSError, ValueError, RuntimeError) as exc:
                # ValueError includes UnicodeError; POSIX surrogateescape paths
                # remain valid when the filesystem can actually resolve them.
                raise ValueError(
                    f"Cannot resolve watch_paths entry {raw_path!a}: {ascii(str(exc))}. "
                    "Choose an existing path supported by the filesystem."
                ) from exc
        return watched

    def _load_ignore_files(self) -> None:
        """Take the rules of the .gitignore and .tokenpakignore files as they are now."""
        wanted = (self.config.use_gitignore, self.config.use_tokenpakignore)
        names = [name for name, use in zip(_IGNORE_FILES, wanted) if use]
        self._resolve_watch_paths()  # The check that they exist
        # The folder as the user named it: so `tokenpak index` writes the paths.
        paths = [os.path.expanduser(path) for path in self.config.watch_paths]
        self._filters = [_IndexFilter(path, names) for path in paths]
        self._checks = [_IndexFilter(path, names, None) for path in paths]

    def _path_in_index(self, path: str) -> str:
        """The path of an event as it is in the index.

        An event can have the target of a watched link, and on Windows a short
        name such as ``CREDEN~1.INI``.
        """
        path = _long_path(path)
        for each in self._filters:
            below = each.parts(path)
            if below is not None:
                return os.path.join(each.root, *below)
        return path

    def _should_ignore(self, path: str) -> bool:
        """Whether an event of this path is of no interest.

        True for the ignore patterns of the configuration, the names in the
        ignore files, and files that no index holds, such as ``.env``.
        """
        if _never_indexed(path):
            return True
        parts = Path(path).parts
        for pattern in self.config.ignore_patterns or []:
            # Directory pattern (trailing slash) — match against path parts
            if pattern.endswith("/"):
                dir_pattern = pattern.rstrip("/")
                if any(fnmatch.fnmatch(part, dir_pattern) for part in parts):
                    return True
            # Pattern with slash = relative path match
            elif "/" in pattern:
                # Match against the full path string
                if fnmatch.fnmatch(path, f"*{pattern}") or fnmatch.fnmatch(path, pattern):
                    return True
            # Simple name/extension pattern — match against each path component
            elif any(fnmatch.fnmatch(part, pattern) for part in parts):
                return True
        below = [(each, each.parts(path)) for each in self._filters]
        ignored = [each.below_ignored(parts) for each, parts in below if parts is not None]
        return bool(ignored) and all(ignored)

    def _on_fs_event(self, path: str) -> None:
        self._stats.events_received += 1
        with self._debounce_lock:
            self._pending[path] = time.monotonic()

    def _debounce_loop(self) -> None:
        debounce_s = self.config.debounce_ms / 1000.0
        while self._running:
            time.sleep(max(debounce_s / 4, 0.05))
            now = time.monotonic()
            ready: list[str] = []
            with self._debounce_lock:
                for path, ts in list(self._pending.items()):
                    if now - ts >= debounce_s:
                        ready.append(path)
                for path in ready:
                    del self._pending[path]
            if ready:
                self._reindex(ready)

    def _check_index(self, registry: BlockRegistry) -> None:
        """The first time, take out all files that may not be in the index."""
        if not self._index_checked:
            others = [_IndexFilter(path) for path in _registered_vault_paths()]
            _remove_rows(registry, _not_for_index(self._checks, others))
            self._index_checked = True

    @staticmethod
    def _gone(path: str) -> bool:
        """Whether the index must not have this file, or the files of this folder, any more."""
        # SQLite makes and deletes such files each time the index is opened.
        sqlite_file = path.endswith(("-wal", "-shm", "-journal"))
        return _never_indexed(path) or not (sqlite_file or os.path.exists(path))

    def _reindex(self, changed_paths: list[str]) -> None:
        self._stats.reindexes_triggered += 1
        reindexed = 0
        registry = None
        try:
            import hashlib

            from tokenpak.compression.processors import get_processor
            from tokenpak.core.registry import Block, BlockRegistry
            from tokenpak.core.tokens import count_tokens
            from tokenpak.vault.walker import FILE_TYPES

            db = self.config.db_path or None
            self._load_ignore_files()
            changed_paths = list(dict.fromkeys(map(self._path_in_index, changed_paths)))
            new_rules = any(Path(path).name in _IGNORE_FILES for path in changed_paths)
            self._index_checked &= not new_rules
            gone = {path for path in changed_paths if self._gone(path)}
            if gone or new_rules:
                registry = BlockRegistry(db)
                self._check_index(registry)
                folders = tuple(path + os.sep for path in gone)
                _remove_rows(
                    registry, lambda row: row in gone or row.startswith(folders), clean=False
                )

            for path in changed_paths:
                p = Path(path)
                if path in gone:
                    continue
                if not any(each.path(path) for each in self._filters):
                    continue
                ext = p.suffix.lower()
                file_type = FILE_TYPES.get(ext)
                if file_type not in ("code", "text", "data"):
                    continue
                try:
                    content = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue

                # Open the index only for a file it tracks. Opening it changes the
                # index's own -wal and -shm files, which may sit inside a watched
                # directory; those events alone must not reopen it.
                if registry is None:
                    registry = BlockRegistry(db)
                    self._check_index(registry)
                if not registry.has_changed(str(p), content):
                    continue

                processor = get_processor(file_type)
                if processor is None:
                    continue
                compressed = cast(_TextProcessor, processor).process(content, str(p))

                block = Block(
                    path=str(p),
                    content_hash=hashlib.sha256(content.encode()).hexdigest(),
                    version=1,
                    file_type=file_type,
                    raw_tokens=count_tokens(content),
                    compressed_tokens=count_tokens(compressed),
                    compressed_content=compressed,
                )
                registry.add_block(block)
                reindexed += 1
                logger.debug("Re-indexed: %s", path)

                if self.on_change:
                    try:
                        self.on_change(path)
                    except Exception:
                        pass

        except Exception as exc:
            logger.error("Reindex error: %s", exc)
            return
        finally:
            if registry is not None:
                registry.close()

        self._stats.files_reindexed += reindexed
        if reindexed:
            logger.info(
                "Re-indexed %d file(s) | total reindexes=%d files=%d",
                reindexed,
                self._stats.reindexes_triggered,
                self._stats.files_reindexed,
            )

    def _run_blocking(self) -> None:
        try:
            watched = self._resolve_watch_paths()
        except ValueError:
            self.stop()
            raise
        print(f"[tokenpak] Watching {len(watched)} path(s) — press Ctrl+C to stop")
        for p in watched:
            print(f"  → {p.encode('utf-8', 'backslashreplace').decode('utf-8')}")
        print(f"  debounce: {self.config.debounce_ms}ms | recursive: {self.config.recursive}")
        print()

        def _handle_signal(sig: int, frame: FrameType | None) -> None:
            print("\n[tokenpak] Stopping watcher…")
            self.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        last_status = 0
        while self._running:
            time.sleep(1)
            uptime = int(self._stats.uptime_seconds())
            if uptime > 0 and uptime - last_status >= 60:
                last_status = uptime
                s = self._stats
                print(
                    f"[tokenpak] uptime={uptime}s events={s.events_received} "
                    f"reindexes={s.reindexes_triggered} files={s.files_reindexed}"
                )
