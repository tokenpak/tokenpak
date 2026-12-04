"""tests/proxy/test_db_schema.py

Acceptance tests: session_id column + mutation_audit table.

Coverage:
  1. Fresh DB: ensure_schema creates requests (with session_id) + mutation_audit
  2. Migration from old schema: session_id added, existing rows untouched
  3. Idempotent: calling ensure_schema twice raises no error
  4. mutation_audit insert and query round-trip
  5. Monitor._init_db on a fresh path creates mutation_audit
  6. Monitor._init_db on a legacy DB (no session_id) migrates without data loss
"""

import sqlite3
from datetime import datetime

import pytest


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    """Keep runtime profile state in a disposable directory on every platform."""
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("TOKENPAK_HOME", str(profile / ".tokenpak"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fresh_conn(tmp_path, name="test.db"):
    """Return an open connection to a new temp DB file (not :memory: so Monitor
    can reopen it)."""
    return sqlite3.connect(str(tmp_path / name))


def _create_legacy_requests(conn):
    """Seed a requests table that looks like the legacy schema (no session_id)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL,
            model           TEXT NOT NULL,
            request_type    TEXT,
            input_tokens    INTEGER,
            output_tokens   INTEGER,
            estimated_cost  REAL,
            latency_ms      INTEGER,
            status_code     INTEGER,
            endpoint        TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO requests (timestamp, model, request_type) VALUES (?, ?, ?)",
        (datetime.now().isoformat(), "claude-sonnet-4-6", "chat"),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Unit tests — db.ensure_schema in isolation
# ---------------------------------------------------------------------------


class TestEnsureSchemaFreshDB:
    def test_mutation_audit_table_created(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        # Fresh DB has no requests table yet; ensure_schema only adds session_id
        # to an existing requests table, but must still create mutation_audit.
        # Create a minimal requests table first (Monitor._init_db order).
        conn.execute(
            """CREATE TABLE IF NOT EXISTS requests (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               timestamp TEXT NOT NULL, model TEXT NOT NULL
            )"""
        )
        conn.commit()
        ensure_schema(conn)
        conn.commit()

        pragma = conn.execute("PRAGMA table_info(mutation_audit)").fetchall()
        col_names = [row[1] for row in pragma]
        assert col_names == [
            "id",
            "request_id",
            "session_id",
            "timestamp",
            "pre_hash",
            "post_hash",
            "rules_applied",
            "cache_risk",
            "rollback_possible",
            "mode",
        ]
        assert [row[2] for row in pragma] == [
            "INTEGER",
            "INTEGER",
            "TEXT",
            "TEXT",
            "TEXT",
            "TEXT",
            "TEXT",
            "TEXT",
            "INTEGER",
            "TEXT",
        ]
        assert [row[1] for row in pragma if row[3]] == ["timestamp"]
        assert [row[1] for row in pragma if row[5]] == ["id"]
        conn.close()

    def test_session_id_added_to_requests(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
        conn.commit()
        ensure_schema(conn)
        conn.commit()

        col_names = [row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()]
        assert "session_id" in col_names
        conn.close()

    def test_indexes_created(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
        conn.commit()
        ensure_schema(conn)
        conn.commit()

        indexes = {
            row[1]
            for row in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_ma_session_id" in indexes
        assert "idx_ma_request_id" in indexes
        conn.close()


class TestEnsureSchemaIdempotent:
    def test_double_call_does_not_raise(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
        conn.commit()
        ensure_schema(conn)
        conn.commit()
        # Second call must not raise
        ensure_schema(conn)
        conn.commit()
        conn.close()

    def test_schema_unchanged_after_double_call(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
        conn.commit()
        ensure_schema(conn)
        conn.commit()
        ensure_schema(conn)
        conn.commit()

        col_names = [row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()]
        assert col_names.count("session_id") == 1, "session_id must appear exactly once"
        conn.close()


class TestEnsureSchemaMigrationFromLegacy:
    def test_session_id_added_to_existing_table(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        _create_legacy_requests(conn)

        # Confirm session_id absent before migration
        col_names_before = [
            row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()
        ]
        assert "session_id" not in col_names_before

        ensure_schema(conn)
        conn.commit()

        col_names_after = [row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()]
        assert "session_id" in col_names_after
        conn.close()

    def test_existing_rows_preserved_after_migration(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        _create_legacy_requests(conn)  # inserts 1 row

        row_count_before = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        assert row_count_before == 1

        ensure_schema(conn)
        conn.commit()

        row_count_after = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        assert row_count_after == 1, "existing rows must survive migration"

    def test_existing_row_session_id_is_null_after_migration(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        _create_legacy_requests(conn)
        ensure_schema(conn)
        conn.commit()

        row = conn.execute("SELECT session_id FROM requests LIMIT 1").fetchone()
        assert row is not None
        assert row[0] is None, "pre-existing rows should have NULL session_id"
        conn.close()


# ---------------------------------------------------------------------------
# mutation_audit insert / query
# ---------------------------------------------------------------------------


class TestMutationAuditInsert:
    def _setup(self, tmp_path):
        from tokenpak.proxy.db import ensure_schema

        conn = _fresh_conn(tmp_path)
        conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
        conn.commit()
        ensure_schema(conn)
        conn.commit()
        return conn

    def test_insert_returns_rowid(self, tmp_path):
        from tokenpak.proxy.db import insert_mutation_audit

        conn = self._setup(tmp_path)
        rowid = insert_mutation_audit(
            conn,
            timestamp=datetime.now().isoformat(),
            session_id="sess-abc",
            request_id=1,
            pre_hash="before",
            post_hash="after",
            rules_applied='["deduplicate"]',
            cache_risk="low",
            rollback_possible=1,
            mode="safe",
        )
        conn.commit()
        assert isinstance(rowid, int)
        assert rowid >= 1
        assert conn.execute(
            "SELECT id, request_id FROM mutation_audit WHERE id = ?", (rowid,)
        ).fetchone() == (rowid, 1)
        conn.close()

    def test_inserted_row_queryable(self, tmp_path):
        from tokenpak.proxy.db import insert_mutation_audit

        conn = self._setup(tmp_path)
        ts = datetime.now().isoformat()
        rowid = insert_mutation_audit(
            conn,
            timestamp=ts,
            session_id="sess-xyz",
            request_id=2,
            pre_hash="original-hash",
            post_hash="compressed-hash",
            rules_applied='["deduplicate", "trim_whitespace"]',
            cache_risk="high",
            rollback_possible=0,
            mode="aggressive",
        )
        conn.commit()
        conn.close()
        conn = _fresh_conn(tmp_path)  # Verify the committed row survives reopening.
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM mutation_audit WHERE request_id = ?", (2,)).fetchone()
        assert row is not None
        assert dict(row) == {
            "id": rowid,
            "request_id": 2,
            "session_id": "sess-xyz",
            "timestamp": ts,
            "pre_hash": "original-hash",
            "post_hash": "compressed-hash",
            "rules_applied": '["deduplicate", "trim_whitespace"]',
            "cache_risk": "high",
            "rollback_possible": 0,
            "mode": "aggressive",
        }
        conn.close()

    def test_nullable_fields_accept_none(self, tmp_path):
        from tokenpak.proxy.db import insert_mutation_audit

        conn = self._setup(tmp_path)
        rowid = insert_mutation_audit(
            conn,
            timestamp=datetime.now().isoformat(),
        )
        conn.commit()
        row = conn.execute(
            "SELECT session_id, request_id, pre_hash, post_hash, rules_applied, "
            "cache_risk, rollback_possible, mode "
            "FROM mutation_audit WHERE id = ?",
            (rowid,),
        ).fetchone()
        assert row == (None,) * 8
        conn.close()

    def test_multiple_rows_for_same_session(self, tmp_path):
        from tokenpak.proxy.db import insert_mutation_audit

        conn = self._setup(tmp_path)
        ts = datetime.now().isoformat()
        rowids = []
        for i in range(3):
            rowid = insert_mutation_audit(
                conn,
                timestamp=ts,
                session_id="sess-multi",
                request_id=i,
                pre_hash=f"before-{i}",
                post_hash=f"after-{i}",
                rollback_possible=1,
            )
            rowids.append(rowid)
        conn.commit()

        rows = conn.execute(
            "SELECT id, request_id, pre_hash, post_hash, rollback_possible "
            "FROM mutation_audit WHERE session_id = ? ORDER BY id",
            ("sess-multi",),
        ).fetchall()
        assert len(set(rowids)) == 3
        assert rows == [(rowids[i], i, f"before-{i}", f"after-{i}", 1) for i in range(3)]
        conn.close()


# ---------------------------------------------------------------------------
# Integration — Monitor._init_db wires up ensure_schema
# ---------------------------------------------------------------------------


class TestMonitorInitDB:
    def test_fresh_monitor_creates_mutation_audit(self, tmp_path):
        from tokenpak.proxy.monitor import Monitor

        db_path = str(tmp_path / "monitor_fresh.db")
        Monitor(db_path)

        conn = sqlite3.connect(db_path)
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        conn.close()
        assert "mutation_audit" in tables, "Monitor._init_db must create mutation_audit"

    def test_fresh_monitor_requests_has_session_id(self, tmp_path):
        from tokenpak.proxy.monitor import Monitor

        db_path = str(tmp_path / "monitor_fresh2.db")
        Monitor(db_path)

        conn = sqlite3.connect(db_path)
        col_names = [row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()]
        conn.close()
        assert "session_id" in col_names

    def test_legacy_monitor_db_migrated_without_data_loss(self, tmp_path):
        """Simulate an old monitor.db (no session_id) and verify Monitor migrates it."""
        db_path = str(tmp_path / "monitor_legacy.db")
        # Seed old-style DB with one request row
        conn = sqlite3.connect(db_path)
        conn.execute(
            """CREATE TABLE requests (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               timestamp TEXT NOT NULL,
               model TEXT NOT NULL,
               input_tokens INTEGER, output_tokens INTEGER,
               estimated_cost REAL, latency_ms INTEGER, status_code INTEGER,
               endpoint TEXT, compilation_mode TEXT, protected_tokens INTEGER,
               compressed_tokens INTEGER, injected_tokens INTEGER DEFAULT 0,
               injected_sources TEXT DEFAULT '', cache_read_tokens INTEGER DEFAULT 0,
               cache_creation_tokens INTEGER DEFAULT 0, would_have_saved INTEGER DEFAULT 0
            )"""
        )
        conn.execute(
            "INSERT INTO requests (timestamp, model) VALUES (?, ?)",
            (datetime.now().isoformat(), "claude-sonnet-4-6"),
        )
        conn.commit()
        conn.close()

        # Monitor should migrate the existing DB
        from tokenpak.proxy.monitor import Monitor

        Monitor(db_path)

        conn2 = sqlite3.connect(db_path)
        # Data preserved
        count = conn2.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        assert count == 1
        # session_id column present
        col_names = [row[1] for row in conn2.execute("PRAGMA table_info(requests)").fetchall()]
        assert "session_id" in col_names
        # mutation_audit table present
        tables = {
            row[0]
            for row in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "mutation_audit" in tables
        conn2.close()

    def test_monitor_init_db_idempotent(self, tmp_path):
        """Calling Monitor twice on the same DB must not raise."""
        from tokenpak.proxy.monitor import Monitor

        db_path = str(tmp_path / "monitor_idem.db")
        Monitor(db_path)
        Monitor(db_path)  # second init — no-op expected
