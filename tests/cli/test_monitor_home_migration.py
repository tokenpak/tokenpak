# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home migrate`` merges request ledgers of different versions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from itertools import product

import pytest

from tests.cli.test_home_migrate import homes as homes
from tests.cli.test_home_migrate import run, tree_hash
from tokenpak.cli.exit_codes import EXIT_FAILURE
from tokenpak.proxy import monitor

#: How many columns an older version did not know.
VERSIONS = {"today": 0, "1.40": 1, "1.36": 3, "older": 9}


def ledger(path, version, models):
    """Make a ledger as *version* did, with one answered request for each model."""
    path.parent.mkdir(parents=True, exist_ok=True)
    migrations = monitor._REQUEST_MIGRATIONS
    known = migrations[: len(migrations) - VERSIONS[version]]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(monitor, "_REQUEST_MIGRATIONS", known)
        monitor.Monitor(str(path))
    with closing(sqlite3.connect(path)) as conn:
        if version == "older":
            conn.execute("DROP TABLE cache_invalidator_events")
        conn.executemany(
            "INSERT INTO requests (timestamp, model, input_tokens, status_code)"
            " VALUES ('2026-12-01T10:00:00', ?, 10, 200)",
            [(model,) for model in models],
        )
        conn.commit()


def rows(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM requests ORDER BY model")]


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
@pytest.mark.parametrize("theirs", VERSIONS)
@pytest.mark.parametrize("ours", VERSIONS)
def test_no_row_is_lost_between_two_versions(homes, capsys, theirs, ours):
    legacy, canonical = homes
    ledger(legacy / "monitor.db", theirs, ["a", "b", "c"])
    ledger(canonical / "monitor.db", ours, ["b", "d"])
    before = tree_hash(legacy.parent)

    assert run(as_json=True) == 0  # The dry run
    plan = json.loads(capsys.readouterr().out)["items"]
    assert [(item["path"], item["action"], item["rows"]) for item in plan] == [
        ("monitor.db", "MERGE", 2)
    ]
    assert tree_hash(legacy.parent) == before

    legacy_before = tree_hash(legacy)
    assert run(apply=True) == 0
    merged = rows(canonical / "monitor.db")
    assert [row["model"] for row in merged] == ["a", "b", "c", "d"]
    if theirs != ours:
        assert {row["proxy_overhead_ms"] for row in merged} == {None}
        assert {row["proxy_compressed_tokens"] for row in merged} == {None}
    assert tree_hash(legacy) == legacy_before

    # A start of this version, and a second run, add nothing.
    monitor.Monitor(str(canonical / "monitor.db"))
    assert run(apply=True) == 0
    assert len(rows(canonical / "monitor.db")) == 4


WORDS = "CREATE VIRTUAL TABLE words USING fts5(word)"
CHANGES = [
    "ALTER TABLE requests ADD COLUMN of_another_program TEXT",
    "CREATE TABLE of_another_program (a)",
    "ALTER TABLE requests RENAME COLUMN model TO name",
    "DROP TABLE requests; CREATE TABLE requests (id INTEGER PRIMARY KEY, junk TEXT)",
    WORDS,
]


@pytest.mark.parametrize(
    ("broken", "change"),
    [*product(["legacy", "canonical"], CHANGES), ("legacy canonical", WORDS)],
)
def test_another_schema_is_a_conflict_and_changes_nothing(homes, capsys, broken, change):
    legacy, canonical = homes
    ledger(legacy / "monitor.db", "older", ["a"])
    ledger(canonical / "monitor.db", "1.36", ["b"])
    for name, home in (("legacy", legacy), ("canonical", canonical)):
        if name in broken:
            with closing(sqlite3.connect(home / "monitor.db")) as conn:
                conn.executescript(change)
    before = (canonical / "monitor.db").read_bytes()
    assert run(apply=True) == EXIT_FAILURE
    output = capsys.readouterr().out
    assert "nothing copied" in output or "virtual tables cannot be merged" in output
    assert (canonical / "monitor.db").read_bytes() == before


@pytest.mark.parametrize("text", [True, False])
@pytest.mark.parametrize("damaged", ["legacy", "canonical"])
def test_a_damaged_ledger_changes_nothing_and_stops_nothing(homes, capsys, damaged, text):
    legacy, canonical = homes
    ledger(legacy / "monitor.db", "older", [f"m{number}" for number in range(3000)])
    ledger(canonical / "monitor.db", "1.36", [f"n{number}" for number in range(3000)])
    (legacy / "templates").mkdir()
    (legacy / "templates" / "t.md").write_text("mine")
    path = (legacy if damaged == "legacy" else canonical) / "monitor.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        if text:
            conn.execute("UPDATE requests SET model = CAST(x'6dff' AS TEXT) WHERE id = 1500")
    if not text:
        with path.open("r+b") as file:
            file.seek(pages // 2 * size)
            file.write(b"\xff" * size * 3)
    before = (canonical / "monitor.db").read_bytes()

    assert run(as_json=True) == 0  # The dry run
    actions = {i["path"]: i["action"] for i in json.loads(capsys.readouterr().out)["items"]}
    assert actions["monitor.db"] == "CONFLICT"
    run(apply=True)
    assert (canonical / "monitor.db").read_bytes() == before
    assert (canonical / "templates" / "t.md").read_text() == "mine"


def test_columns_of_another_type_are_a_conflict(homes, capsys):
    """The order of the columns does not matter, but their types do."""
    legacy, canonical = homes
    for home, kind in ((legacy, "TEXT"), (canonical, "INTEGER")):
        home.mkdir(exist_ok=True)
        with closing(sqlite3.connect(home / "other.db")) as conn:
            conn.execute(f"CREATE TABLE t (a TEXT, b {kind})")
            conn.execute("INSERT INTO t VALUES ('x', 1)")
            conn.commit()
    (legacy / "other.db").rename(legacy / "telemetry.db")
    (canonical / "other.db").rename(canonical / "telemetry.db")
    assert run(apply=True) == EXIT_FAILURE
    assert "schema differs in table t" in capsys.readouterr().out
