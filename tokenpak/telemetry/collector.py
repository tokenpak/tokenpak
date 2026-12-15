"""TokenPak Telemetry Collector — watches session files and sends to ingest API."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from tokenpak.core._limits import check_count

# Re-export RequestStats for tests that import from this module
from tokenpak.telemetry.proxy_collector import RequestStats as RequestStats  # noqa: F401

logger = logging.getLogger(__name__)


@dataclass
class CollectorConfig:
    """Configuration for the TelemetryCollector file watcher."""

    watch_paths: list[Path] = field(default_factory=list)
    ingest_url: str = "http://localhost:17888/v1/telemetry/ingest"
    batch_size: int = 10
    batch_timeout_seconds: float = 5.0
    file_patterns: list[str] = field(default_factory=lambda: ["*.jsonl", "*.json"])
    backfill_on_start: bool = False
    state_file: Optional[Path] = None


@dataclass
class FileState:
    """Tracks last-seen mtime and size of a watched file."""

    path: Path
    last_position: int = 0
    last_modified: float = 0.0
    events_sent: int = 0


class TelemetryCollector:
    """Deliver JSONL records and single-object JSON files to the configured ingest service.

    A checkpoint contains file offsets, never event bodies. Delivery is at least
    once when retained source files are replayed after a crash or partial batch.
    """

    def __init__(self, config: CollectorConfig):
        check_count(config.batch_size, "batch_size")
        if not 1 <= config.batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100")
        timeout = config.batch_timeout_seconds
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (float, int))
            or not 0 < timeout <= threading.TIMEOUT_MAX
        ):
            raise ValueError("batch_timeout_seconds must be a positive, finite timeout")
        self.config = config
        self.file_states: dict[str, FileState] = {}
        self.pending_events: list[dict[str, Any]] = []
        self._offsets: list[tuple[str, int]] = []
        self._deferred: set[Path] = set()
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self.last_flush_time = time.monotonic()
        self.observer: Optional[BaseObserver] = None
        self._running = False
        if config.state_file and config.state_file.exists():
            self._load_state()

    def start(self, blocking: bool = True) -> None:
        """Start the file watcher and flush partial batches even in background mode."""
        if self._running:
            raise RuntimeError("Collector is already running")
        self._shutdown.clear()
        observer = Observer()
        handler = _FileEventHandler(self._on_file_change)
        for watch_path in self.config.watch_paths:
            if watch_path.is_dir():
                observer.schedule(handler, str(watch_path), recursive=True)
        observer.start()
        self.observer = observer
        self._running = True
        try:
            if self.config.backfill_on_start:
                self.backfill()
            if blocking:
                self._run()
            else:
                self._worker = threading.Thread(
                    target=self._run, daemon=True, name="tokenpak-flush"
                )
                self._worker.start()
        except KeyboardInterrupt:
            self.stop()
        except Exception:
            self.stop()
            raise

    def _run(self) -> None:
        while not self._shutdown.wait(self.config.batch_timeout_seconds):
            self._check_flush_timeout()

    def stop(self) -> None:
        """Stop the watcher, drain accepted batches and checkpoint retry positions."""
        self._running = False
        self._shutdown.set()
        if self.observer:
            self.observer.stop()
            self.observer.join()
            self.observer = None
        if self._worker and self._worker.is_alive():
            self._worker.join()
        self._worker = None
        self._drain()

    def backfill(self, paths: Optional[list[Path]] = None) -> None:
        """Read available records, resuming from the last saved offset."""
        for base_path in self.config.watch_paths if paths is None else paths:
            if not base_path.is_dir():
                continue
            for pattern in self.config.file_patterns:
                for path in sorted(base_path.rglob(pattern)):
                    if path.is_file():
                        self._process_file(path)
        self._drain()

    def _on_file_change(self, event: FileSystemEvent) -> None:
        file_path = Path(os.fsdecode(event.src_path))
        if any(file_path.match(p) for p in self.config.file_patterns):
            self._process_file(file_path)

    def _process_file(self, file_path: Path, from_start: bool = False) -> None:
        """Track byte offsets so split UTF-8 writes can be retried without skipping data."""
        checkpoint = self.config.state_file
        if checkpoint and file_path.resolve() == checkpoint.resolve():
            return
        key = str(file_path)
        with self._lock:
            state = self.file_states.setdefault(key, FileState(path=file_path))
            if len(self.pending_events) >= self.config.batch_size:
                self._deferred.add(file_path)
                return
            try:
                with file_path.open("rb") as stream:
                    if from_start or stream.seek(0, os.SEEK_END) < state.last_position:
                        state.last_position = 0
                    stream.seek(state.last_position)
                    read = stream.read if file_path.suffix == ".json" else stream.readline
                    while line := read():
                        start = state.last_position
                        if line.strip():
                            try:
                                event = json.loads(line)
                            except (ValueError, UnicodeError):
                                if file_path.suffix == ".json" or not line.endswith(b"\n"):
                                    break  # The writer may still be completing this record.
                                logger.warning(
                                    "Skipping malformed telemetry record at byte %s", start
                                )
                            else:
                                if isinstance(event, dict):
                                    self.pending_events.append(event)
                                    self._offsets.append((key, start))
                        state.last_position = stream.tell()
                        if (
                            len(self.pending_events) >= self.config.batch_size
                            and not self._flush_batch()
                        ):
                            self._deferred.add(file_path)
                            break
                    state.last_modified = time.time()
            except OSError as exc:
                logger.warning("Could not read telemetry input: %s", exc)

    def _check_flush_timeout(self) -> None:
        if (self.pending_events or self._deferred) and (
            time.monotonic() - self.last_flush_time >= self.config.batch_timeout_seconds
        ):
            self._drain()

    def _drain(self) -> None:
        with self._lock:
            if self._flush_batch(force=True) and self._deferred:
                paths, self._deferred = self._deferred, set()
                for path in sorted(paths):
                    self._process_file(path)
                self._flush_batch(force=True)
            self._save_state()

    def _flush_batch(self, force: bool = False) -> bool:
        """Only retire acknowledged events. A failed batch ends this attempt."""
        self.last_flush_time = time.monotonic()
        while self.pending_events:
            batch = self.pending_events[: self.config.batch_size]
            try:
                response = requests.post(self.config.ingest_url, json={"events": batch}, timeout=30)
                response.raise_for_status()
                body = {"success": True} if response.status_code == 204 else response.json()
                accepted = _accepted_indices(body, len(batch))
            except (requests.RequestException, ValueError, TypeError) as exc:
                logger.warning("Telemetry delivery failed: %s", exc)
                return False
            for index in sorted(accepted, reverse=True):
                key, _ = self._offsets.pop(index)
                self.file_states[key].events_sent += 1
                del self.pending_events[index]
            if len(accepted) != len(batch):
                logger.warning(
                    "Telemetry service accepted %d of %d events", len(accepted), len(batch)
                )
                return False
            if not force:
                break
        return True

    def _load_state(self) -> None:
        state_file = self.config.state_file
        if state_file is None:
            return
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            for key, row in data["file_states"].items():
                offset, sent = row.get("last_position", 0), row.get("events_sent", 0)
                check_count(offset, "last_position")
                check_count(sent, "events_sent")
                self.file_states[key] = FileState(
                    path=Path(key),
                    last_position=offset,
                    last_modified=row.get("last_modified", 0.0),
                    events_sent=sent,
                )
        except (OSError, AttributeError, TypeError, ValueError, KeyError) as exc:
            logger.warning("Cannot load telemetry checkpoint: %s", exc)

    def _save_state(self) -> None:
        state_file = self.config.state_file
        if not state_file:
            return
        retry = {key: offset for key, offset in reversed(self._offsets)}
        data = {
            "file_states": {
                key: {
                    "path": str(s.path),
                    "last_position": retry.get(key, s.last_position),
                    "last_modified": s.last_modified,
                    "events_sent": s.events_sent,
                }
                for key, s in self.file_states.items()
            }
        }
        tmp = None
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=state_file.parent, delete=False, suffix=".tmp"
            ) as f:
                tmp = Path(f.name)
                json.dump(data, f, indent=2)
            tmp.replace(state_file)
        except OSError as exc:
            logger.warning("Cannot save telemetry checkpoint: %s", exc)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def _accepted_indices(body: Any, size: int) -> set[int]:
    """Check the ingest service's per-event acknowledgements, including partial failures."""
    if not isinstance(body, dict):
        return set()
    results = body.get("results")
    if results is None:
        return set(range(size)) if body.get("success") is True else set()
    if not isinstance(results, list):
        return set()
    seen: set[int] = set()
    accepted = set()
    for item in results:
        index = item.get("index") if isinstance(item, dict) else None
        if type(index) is not int or not 0 <= index < size or index in seen:
            return set()
        seen.add(index)
        if item.get("success") is True:
            accepted.add(index)
    return accepted


class _FileEventHandler(FileSystemEventHandler):
    def __init__(self, callback: Callable[[FileSystemEvent], None]) -> None:
        self.callback = callback

    def on_modified(self, event: FileSystemEvent) -> None:
        """Called by watchdog when a watched file changes."""
        if not event.is_directory:
            self.callback(event)

    def on_created(self, event: FileSystemEvent) -> None:
        """Called by watchdog when a new file is created in the watched directory."""
        if not event.is_directory:
            self.callback(event)


def create_collector(
    watch_paths: list[str],
    ingest_url: str = "http://localhost:17888/v1/telemetry/ingest",
    backfill: bool = False,
    state_file: Optional[str] = None,
) -> TelemetryCollector:
    """Factory: create a TelemetryCollector from a config dict."""
    return TelemetryCollector(
        CollectorConfig(
            watch_paths=[Path(p) for p in watch_paths],
            ingest_url=ingest_url,
            backfill_on_start=backfill,
            state_file=Path(state_file) if state_file else None,
        )
    )


__all__ = ["CollectorConfig", "FileState", "RequestStats", "TelemetryCollector", "create_collector"]
