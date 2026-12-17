# SPDX-License-Identifier: Apache-2.0
"""A local count and either forecast should describe the same text."""

import io
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tokenpak.proxy import config, token_cache
from tokenpak.proxy import forecast_endpoint as forecast
from tokenpak.proxy.server import ForwardProxyHandler


def invoke(method, data):
    payload = json.dumps(data).encode()
    headers = {}
    statuses = []
    req = SimpleNamespace(
        headers={"Content-Length": str(len(payload))},
        rfile=io.BytesIO(payload),
        wfile=io.BytesIO(),
        send_response=statuses.append,
        send_header=headers.__setitem__,
        end_headers=lambda: None,
    )
    method(req)
    body = req.wfile.getvalue()
    assert int(headers["Content-Length"]) == len(body)
    assert statuses == [200]
    return json.loads(body), headers


def test_handler_tool_calls_results_and_cache_marks(tmp_path, monkeypatch):
    db = tmp_path / "unused #資料.db"
    monkeypatch.setattr(config, "MONITOR_DB", db)
    monkeypatch.setattr(token_cache, "count_tokens", len)
    monkeypatch.setattr(token_cache, "counter_name", lambda: "test-estimate")
    marker = {"type": "ephemeral"}
    system = [{"type": "text", "text": "S", "cache_control": marker}]
    body = {
        "system": system,
        "messages": [
            {"role": "user", "content": "Hi"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "get", "input": {"k": "東京"}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "A",
                        "cache_control": marker,
                        "content": [
                            {"type": "text", "text": "é"},
                            {"type": "image", "source": {"type": "base64", "data": "x" * 4000}},
                            {"type": "document", "source": {"type": "text", "data": "note"}},
                        ],
                    }
                ],
            },
        ],
        "tools": [{"name": "get", "description": "find", "input_schema": {"type": "object"}}],
        "model": "claude-sonnet-4-6",
    }
    expected = len("SHi" + 'get{"k":"東京"}' + "énote" + 'getfind{"type":"object"}')
    count, first = invoke(ForwardProxyHandler._handle_count_tokens, body)
    report, second = invoke(ForwardProxyHandler._handle_cost_forecast, body)
    calibrated = forecast.build_calibrated_request_forecast(body, db)
    assert count == {"input_tokens": expected}
    assert (
        first["X-TokenPak-Token-Counter"] == second["X-TokenPak-Token-Counter"] == "test-estimate"
    )
    for result in [report, calibrated]:
        assert result["input_tokens"] == result["breakdown"]["input_tokens"] == expected
        assert result["breakdown"]["cache_creates_estimate"] == len("Sénote")
    assert not db.exists()


def test_null_optional_fields_and_non_text_blocks(monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    req = {
        "messages": [
            {
                "content": [
                    None,
                    {"type": "image", "data": "a" * 500},
                    {"type": "text", "text": "ok"},
                ]
            }
        ],
        "tools": None,
        "system": None,
    }
    assert forecast.count_request_tokens(req) == 2
    req["tools"] = [None, {"name": None, "description": 42, "input_schema": None}]
    assert forecast.count_request_tokens(req) == 2


def test_missing_history_has_no_filesystem_side_effects(tmp_path):
    db = tmp_path / "file.db"
    assert forecast.resolve_default_session_id(db)[0] == ""
    assert forecast.estimate_cache_hit_likelihood("a", db) == 0
    assert not list(tmp_path.iterdir())


def test_history_reads_are_query_only_even_for_unusual_filenames(tmp_path):
    db = tmp_path / "usage #99% 記事.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, "
            "session_id TEXT, status_code INTEGER)"
        )
        conn.execute("INSERT INTO requests VALUES(1, '2026-01-01', 'a', 200)")
        conn.commit()
    assert forecast.resolve_default_session_id(db)[0] == "a"
    conn, _ = forecast._open_history_ro(db)
    with closing(conn):
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO requests DEFAULT VALUES")
