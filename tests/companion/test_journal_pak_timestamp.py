# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for timestamps read from a SQLite journal."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.companion.journal.pak_aware import (
    journal_entry_to_pak_stub,
    list_promotion_candidates,
)
from tokenpak.companion.journal.store import JournalStore

EPOCH = "1970-01-01T00:00:00+00:00"
UNKNOWN = "unknown time"


def _stored_entries(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT *, typeof(timestamp) FROM entries ORDER BY id").fetchall()


@pytest.mark.parametrize(
    ("timestamp", "title_time", "source_date"),
    [
        pytest.param("damaged", UNKNOWN, EPOCH, id="text"),
        pytest.param("", UNKNOWN, EPOCH, id="empty-text"),
        pytest.param(b"0", UNKNOWN, EPOCH, id="numeric-blob"),
        pytest.param(b"", UNKNOWN, EPOCH, id="empty-blob"),
        pytest.param(float("inf"), UNKNOWN, EPOCH, id="positive-infinity"),
        pytest.param(-float("inf"), UNKNOWN, EPOCH, id="negative-infinity"),
        pytest.param(1e300, UNKNOWN, EPOCH, id="positive-overflow"),
        pytest.param(-1e300, UNKNOWN, EPOCH, id="negative-overflow"),
        pytest.param(253402300800, UNKNOWN, EPOCH, id="after-year-9999"),
        pytest.param(-62135596801, UNKNOWN, EPOCH, id="before-year-1"),
        pytest.param(0, EPOCH, EPOCH, id="real-epoch"),
        pytest.param(-1, "1969-12-31T23:59:59+00:00", "1969-12-31T23:59:59+00:00", id="pre-epoch"),
        pytest.param(
            946684800, "2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00", id="historical"
        ),
        pytest.param(
            946684800.25,
            "2000-01-01T00:00:00.250000+00:00",
            "2000-01-01T00:00:00.250000+00:00",
            id="fractional",
        ),
        # REAL affinity turns numeric text and bound booleans into numeric seconds.
        pytest.param("0", EPOCH, EPOCH, id="numeric-text"),
        pytest.param(True, "1970-01-01T00:00:01+00:00", "1970-01-01T00:00:01+00:00", id="boolean"),
    ],
)
def test_journal_pak_timestamp(tmp_path, timestamp, title_time, source_date):
    db = tmp_path / "journal.db"
    JournalStore(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO sessions (session_id, started_at) VALUES ('synthetic', 0)")
        conn.execute(
            "INSERT INTO entries (session_id, timestamp, entry_type, content, metadata_json) "
            "VALUES ('synthetic', ?, 'auto', 'synthetic entry', ?)",
            (timestamp, '{"is_promotion_candidate": true}'),
        )

    before = _stored_entries(db)
    (entry,) = list_promotion_candidates(db, session_id="synthetic")
    pak = journal_entry_to_pak_stub(entry)

    assert pak.title == f"Journal entry [auto] @ {title_time}"
    assert pak.source.created_at == source_date
    assert _stored_entries(db) == before
