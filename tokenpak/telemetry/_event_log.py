# SPDX-License-Identifier: Apache-2.0
"""Shared access to the active compression event log."""

from __future__ import annotations

import importlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def event_writer(path: Path) -> Iterator[None]:
    """Serialize demo changes and shutdown appends, including across replacements."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The lock stays at a stable path while the log itself can rotate. The OS
    # releases it when the handle closes, even if the writer exits unexpectedly.
    with path.with_name(f".{path.name}.lock").open("a+b") as lock:
        if os.name == "nt":
            windows = importlib.import_module("msvcrt")
            lock.seek(0)
            windows.locking(lock.fileno(), windows.LK_LOCK, 1)
        else:
            posix = importlib.import_module("fcntl")
            posix.flock(lock, posix.LOCK_EX)
        yield


def decode_event(line: bytes) -> dict[str, Any] | None:
    """Return a JSON object, leaving malformed and non-object records unclassified."""
    try:
        event = json.loads(line.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def model_events(path: Path, *, demo_only: bool) -> Iterator[dict[str, Any]]:
    """Keep fixtures separate from measured data and skip shutdown summaries."""
    try:
        source = path.open("rb")
    except FileNotFoundError:
        return
    with source:
        for line in source:
            row = decode_event(line)
            if row is None or (row.get("is_demo") is True) != demo_only:
                continue
            name = row.get("model")
            if not isinstance(name, str) or not name.strip():
                continue
            if row.get("event") == "shutdown" or row.get("type") == "shutdown":
                continue
            yield row
