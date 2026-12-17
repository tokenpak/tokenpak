# SPDX-License-Identifier: Apache-2.0
"""A local count and either forecast should describe the same text."""

import io
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tokenpak.proxy import config, token_cache
from tokenpak.proxy import forecast_endpoint as forecast
from tokenpak.proxy.reroute import RerouteConfig, decompose_request_tokens, evaluate_reroute
from tokenpak.proxy.server import ForwardProxyHandler


def invoke(method, data, status=200):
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
    assert statuses == [status]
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
    reroute, third = invoke(ForwardProxyHandler._handle_session_reroute, body)
    assert third["X-TokenPak-Token-Counter"] == "test-estimate"
    assert reroute["tokens"]["total_input"] == expected
    assert decompose_request_tokens(body) == (
        len('Sgetfind{"type":"object"}'),
        len('Higet{"k":"東京"}'),
        len("énote"),
        True,
    )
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


def test_responses_items_count_tools_and_ignore_opaque_content(tmp_path, monkeypatch):
    db = tmp_path / "missing.db"
    monkeypatch.setattr(config, "MONITOR_DB", db)
    monkeypatch.setattr(token_cache, "count_tokens", len)
    params = {"type": "object", "title": "資料"}
    body = {
        "model": "gpt-4o",
        "instructions": "Look up weather.",
        "input": [
            {"role": "developer", "content": "Use Celsius."},
            {"role": "user", "content": [{"type": "input_text", "text": "Hello."}]},
            {"type": "reasoning", "encrypted_content": "A" * 5000},
            {"type": "function_call", "name": "get", "arguments": '{"city": "東京"}'},
            {
                "type": "function_call_output",
                "output": [
                    {"type": "input_text", "text": "18°C"},
                    {"type": "input_image", "image_url": "data:image/png;base64," + "Z" * 8000},
                ],
            },
            {"role": "assistant", "content": [{"type": "output_text", "text": "Mild."}]},
            {"role": "user", "content": [{"type": "input_text", "text": "And Paris?"}]},
        ],
        "tools": [
            {"type": "function", "name": "get", "description": "Lookup", "parameters": params}
        ],
        "max_output_tokens": 17,
    }
    original = deepcopy(body)
    expected = (
        len('Look up weather.Use Celsius.getLookup{"type":"object","title":"資料"}'),
        len('Hello.get{"city": "東京"}18°CMild.'),
        len("And Paris?"),
    )
    assert decompose_request_tokens(body) == (*expected, False)
    total = sum(expected)
    decision = evaluate_reroute(body, config=RerouteConfig(), include_handoff=False)
    assert decision.total_input_tokens == total
    assert decision.output_tokens_p50 == 17
    assert decision.topic_drift.reason != "insufficient_history"
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, body)
    report, _ = invoke(ForwardProxyHandler._handle_cost_forecast, body)
    reroute, _ = invoke(ForwardProxyHandler._handle_session_reroute, body)
    assert (
        report["input_tokens"] == count["input_tokens"] == reroute["tokens"]["total_input"] == total
    )
    assert report["breakdown"]["output_estimate"] == reroute["tokens"]["output_p50"] == 17
    details = forecast.build_calibrated_request_forecast(body, db)
    assert details["input_tokens"] == total
    assert details["output_tokens_p90"] == 17
    assert body == original
    assert not db.exists()


def test_chat_tools_are_counted_once_and_system_is_fixed(tmp_path, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    req = {
        "messages": [
            {"role": "system", "content": "Rules"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"type": "function", "function": {"name": "get", "arguments": '{"x":1}'}},
                    {"type": "function", "function": {"name": "save", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "content": "ok"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get",
                    "description": "look",
                    "parameters": {"type": "object"},
                },
            }
        ],
        "max_completion_tokens": 31,
    }
    counts = (len('Rulesgetlook{"type":"object"}'), len('get{"x":1}save{}'), 2)
    assert decompose_request_tokens(req) == (*counts, False)
    report = forecast.build_forecast_response(req, tmp_path / "missing.db")
    assert report["input_tokens"] == sum(counts)
    assert report["breakdown"]["output_estimate"] == 31


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"input": "Hi"}, (0, 0, 2)),
        (
            {
                "input": [
                    {"type": "custom_tool_call", "name": "sh", "input": "pwd"},
                    {"type": "custom_tool_call_output", "output": "/tmp"},
                ]
            },
            (0, 5, 4),
        ),
        ({"messages": [{"role": "user", "content": "abc"}], "input": "ignored"}, (0, 0, 3)),
        (
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "step", "signature": "T" * 2000},
                            {"type": "redacted_thinking", "data": "T" * 3000},
                            {
                                "type": "document",
                                "source": {
                                    "type": "content",
                                    "content": [
                                        {"type": "text", "text": "note"},
                                        {"type": "image", "data": "T" * 3000},
                                    ],
                                },
                            },
                        ],
                    }
                ]
            },
            (0, 0, 8),
        ),
    ],
)
def test_supported_request_shapes(data, expected, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    assert decompose_request_tokens(data) == (*expected, False)
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, data)
    assert count["input_tokens"] == sum(expected)


@pytest.mark.parametrize("data", [None, {}, {"input": 2}, {"messages": "bad", "input": "ignored"}])
@pytest.mark.parametrize(
    "method",
    [
        ForwardProxyHandler._handle_count_tokens,
        ForwardProxyHandler._handle_cost_forecast,
        ForwardProxyHandler._handle_session_reroute,
    ],
)
def test_request_shape_errors_remain_local(method, data):
    result, _ = invoke(method, data, status=400)
    assert result["error"]["type"] == "invalid_request_error"
    assert "messages" in result["error"]["message"]
    assert "input" in result["error"]["message"]
