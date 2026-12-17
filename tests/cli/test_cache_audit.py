"""Unit and CLI tests for ``tokenpak cache-audit``."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tokenpak.cli.commands.cache_audit import cmd_cache_audit, run_cache_audit


def _seed_cache_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE requests (
               id INTEGER PRIMARY KEY,
               model TEXT,
               session_id TEXT,
               status_code INTEGER,
               input_tokens INTEGER,
               output_tokens INTEGER,
               cache_read_tokens INTEGER,
               cache_creation_tokens INTEGER,
               ttfb_ms REAL,
               stream_duration_ms REAL,
               timestamp TEXT
           )"""
    )
    conn.execute(
        """CREATE TABLE cache_invalidations (
               id INTEGER PRIMARY KEY,
               session_id TEXT,
               event_type TEXT,
               estimated_lost_savings_usd REAL,
               timestamp TEXT
           )"""
    )
    for i in range(10):
        cr = 80_000 if i < 8 else 0
        cc = 10_000 if i >= 8 else 500
        conn.execute(
            """INSERT INTO requests
               (model, session_id, status_code, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens, ttfb_ms, stream_duration_ms, timestamp)
               VALUES (?, ?, 200, ?, ?, ?, ?, ?, ?, datetime('now', '-1 hour'))""",
            # The monitor records the full input, cache reads and writes included.
            ("claude-sonnet-4-6", "sess-1", 85_000, 300, cr, cc, 1200.0 + i * 10, 2400.0),
        )
    conn.execute(
        """INSERT INTO cache_invalidations
           (session_id, event_type, estimated_lost_savings_usd, timestamp)
           VALUES ('sess-1', 'mcp_server_added', 1.45, datetime('now', '-1 hour'))"""
    )
    conn.execute(
        """INSERT INTO cache_invalidations
           (session_id, event_type, estimated_lost_savings_usd, timestamp)
           VALUES ('sess-1', 'tools_changed', 0.80, datetime('now', '-1 hour'))"""
    )
    conn.commit()
    conn.close()


def test_run_cache_audit_missing_db(tmp_path: Path) -> None:
    rep = run_cache_audit(tmp_path / "missing.db")
    assert rep["summary"]["requests"] == 0
    assert rep["recommendations"]


def test_run_cache_audit_computes_hits_savings_and_invalidations(tmp_path: Path) -> None:
    db = tmp_path / "monitor.db"
    _seed_cache_db(db)
    rep = run_cache_audit(db, hours=24)

    s = rep["summary"]
    assert s["requests"] == 10
    assert s["cache_hit_requests"] == 8
    assert s["cache_hit_rate"] == 0.8
    assert s["cache_read_tokens"] == 640_000
    assert s["cache_saved_usd"] > 0
    assert s["net_cache_savings_usd"] > 0

    assert len(rep["models"]) == 1
    m = rep["models"][0]
    assert m["model"] == "claude-sonnet-4-6"
    assert m["ttfb_p50_ms"] is not None and 1200 <= m["ttfb_p50_ms"] <= 1300
    assert m["median_cache_read_share"] > 0.9

    inv_types = {i["event_type"] for i in rep["invalidations"]}
    assert inv_types == {"mcp_server_added", "tools_changed"}
    assert any("Tool/MCP schema churn" in r for r in rep["recommendations"])


def test_cmd_cache_audit_json_and_text(tmp_path: Path, capsys) -> None:
    db = tmp_path / "monitor.db"
    _seed_cache_db(db)

    args_json = type(
        "A",
        (),
        {
            "db": str(db),
            "hours": 24,
            "all_time": False,
            "model": "",
            "session": "",
            "json_out": True,
        },
    )()
    cmd_cache_audit(args_json)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["requests"] == 10

    args_txt = type(
        "A",
        (),
        {
            "db": str(db),
            "hours": 24,
            "all_time": False,
            "model": "",
            "session": "",
            "json_out": False,
        },
    )()
    cmd_cache_audit(args_txt)
    out = capsys.readouterr().out
    assert "Prompt-Cache Audit" in out
    assert "mcp_server_added" in out
