# SPDX-License-Identifier: Apache-2.0
"""A TokenPak home for the tests of ``tokenpak cleanup``."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

DAY = 86_400


def age(path: Path, days: float) -> None:
    """Make *path* and everything in it look *days* old."""
    when = time.time() - days * DAY
    for place in [*path.rglob("*"), path]:
        os.utime(place, (when, when))


def folder(home: Path, name: str, *, days: float = 0, lease: object = None) -> Path:
    """A launch folder with files. *lease* goes into its lease as it is."""
    place = home / "companion" / "run" / name
    (place / "plugin").mkdir(parents=True)
    (place / "settings.json").write_bytes(b"x" * 1000)
    (place / "plugin" / "hooks.json").write_bytes(b"y" * 500)
    if lease is not None:
        text = lease if isinstance(lease, str) else json.dumps(lease)
        (place / ".lease.json").write_text(text, encoding="utf-8")
    age(place, days)
    return place


def database(path: Path, *, free: int = 0, rows: int = 10, table: str = "t") -> Path:
    """A database in WAL mode with *rows* rows and about *free* free bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, text)")
        if path.name == "monitor.db":
            connection.execute("CREATE TABLE requests(timestamp)")
        connection.execute("BEGIN")
        connection.executemany(
            f"INSERT INTO {table}(text) VALUES (?)", [(f"row {n}",) for n in range(rows)]
        )
        connection.execute("COMMIT")
        if free:
            connection.execute("CREATE TABLE big(blob)")
            connection.execute("INSERT INTO big VALUES (zeroblob(?))", (free,))
            connection.execute("DROP TABLE big")
    return path


def ledger(path: Path, stamps: list[object], *, free: int = 0) -> Path:
    """A request ledger with one request for each time in *stamps*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        for table in ("requests", "mutation_audit", "cache_invalidator_events"):
            connection.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, timestamp)")
            connection.executemany(
                f"INSERT INTO {table}(timestamp) VALUES (?)", [(stamp,) for stamp in stamps]
            )
        connection.execute("CREATE TABLE budget_alerts(id INTEGER PRIMARY KEY, timestamp)")
        connection.execute("INSERT INTO budget_alerts(timestamp) VALUES ('2001-01-01')")
        connection.execute("CREATE TABLE filler(blob)")
        if free:
            connection.execute("INSERT INTO filler VALUES (zeroblob(?))", (free,))
            connection.execute("DELETE FROM filler")
    return path


def stamps(path: Path, table: str = "requests") -> list[object]:
    with closing(sqlite3.connect(path)) as connection:
        return [row[0] for row in connection.execute(f"SELECT timestamp FROM {table} ORDER BY id")]


def handoff(home: Path, name: str, status: str, *, hours: float) -> Path:
    """A handoff whose time ends in *hours* hours."""
    place = home / "handoffs" / f"{name}.json"
    place.parent.mkdir(parents=True, exist_ok=True)
    item = {
        "id": name,
        "from_agent": "a",
        "to_agent": "b",
        "status": status,
        "context_refs": [],
        "created_at": time.time() - 100 * 3600,
        "expires_at": time.time() + hours * 3600,
    }
    place.write_text(json.dumps(item))
    return place


def picture(home: Path) -> dict[str, object]:
    """All files and folders of *home*, with content and time."""
    return {
        str(path.relative_to(home)): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in sorted(home.rglob("*"))
    }
