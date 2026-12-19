# SPDX-License-Identifier: Apache-2.0
"""Forecasts and reroute recommendations need only completed usage metadata."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tokenpak.proxy import forecast_endpoint as forecast
from tokenpak.proxy import reroute

MODEL = "claude-sonnet-4-5"


def _monitor(path, *, provider="anthropic", provider_input=1000, source="provider_usage_object"):
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TABLE requests (
            id INTEGER PRIMARY KEY, session_id TEXT, model TEXT, timestamp TEXT DEFAULT (datetime('now')),
            status_code INTEGER, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_creation_tokens INTEGER, provider_usage_source TEXT, provider_usage_provider TEXT,
            provider_input_tokens INTEGER, provider_cache_read_tokens INTEGER,
            provider_cache_creation_tokens INTEGER, ttfb_ms REAL, stream_duration_ms REAL, latency_ms REAL,
            request_body TEXT, response_body TEXT)""")
        db.executemany(
            """INSERT INTO requests (
            session_id, model, status_code, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
            provider_usage_source, provider_usage_provider, provider_input_tokens, provider_cache_read_tokens,
            provider_cache_creation_tokens, ttfb_ms, stream_duration_ms, latency_ms, request_body, response_body)
            VALUES (?, ?, 200, 10000, 320, 8000, 1000, ?, ?, ?, 8000, 1000, 330, 1200, 1530,
                    CAST(x'ff' AS TEXT), zeroblob(2048))""",
            [(sid, MODEL, source, provider, provider_input) for sid in ("s", "s ", "s", "s")],
        )
        db.commit()


def test_forecast_and_reroute_never_select_payloads(tmp_path, monkeypatch):
    path = tmp_path / "usage.db"
    _monitor(path)
    connect = sqlite3.connect
    blocked = []
    monkeypatch.setattr(forecast, "_forecast_latencies", [])

    def authorize(op, table, column, db, caller):
        if (
            op == sqlite3.SQLITE_READ
            and table == "requests"
            and column in {"request_body", "response_body"}
        ):
            blocked.append(column)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def guarded(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(sqlite3, "connect", guarded)
    body = {"model": MODEL, "messages": [{"role": "user", "content": "what did we spend?"}]}
    for session in ("", "s"):
        result = forecast.build_calibrated_request_forecast(body, path, session_id=session)
        assert result["calibration"]["cache_read_share"] == 0.8
        assert result["output_tokens_p50"] == 320
        assert result["ttfb_estimate_ms"] == 330
        other = forecast.build_forecast_response(body, path, session_id=session)
        assert other["breakdown"]["output_estimate"] == 320
        assert other["cache_hit_likelihood"] == 1.0

    assert reroute._read_session_cache_context(path, "s")[2:4] == (10000, MODEL)
    decision = reroute.evaluate_reroute(body, db_path=path, session_id="s", include_handoff=False)
    assert decision.output_tokens_p50 == 320
    for hours in (24, 0):
        scan = reroute.scan_recent_reroute_opportunities(path, hours=hours)
        assert scan["sessions_scanned"] == 2
        assert {row["session_id"]: row["turns"] for row in scan["sessions"]} == {"s": 3, "s ": 1}
    assert blocked == []


@pytest.mark.parametrize(
    ("provider", "total", "source"),
    [
        ("anthropic", 1000, "provider_usage_object"),
        ("openai", 10000, "provider_usage_object"),
        ("anthropic", None, "estimate"),
    ],
)
def test_observed_and_estimated_full_inputs_do_not_add_cached_tokens_twice(
    tmp_path, provider, total, source
):
    path = tmp_path / "usage.db"
    _monitor(path, provider=provider, provider_input=total, source=source)
    assert forecast.estimate_cache_read_share(MODEL, path) == 0.8
    assert forecast.estimate_cache_read_share(MODEL, path, session_id="s") == 0.8


def test_pre_provider_schema_without_cache_writes_or_explicit_id(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE requests (model TEXT, input_tokens INTEGER, cache_read_tokens INTEGER)"
        )
        db.execute("INSERT INTO requests VALUES (?,2000,8000)", (MODEL,))
        db.commit()
    assert forecast.estimate_cache_hit_likelihood(MODEL, path) == 1.0
    assert forecast.estimate_cache_read_share(MODEL, path) == 0.8


def test_missing_bad_and_failed_samples_do_not_erase_other_history(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    _monitor(path)
    monkeypatch.setattr(forecast, "_forecast_latencies", [])
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE requests SET status_code=500, provider_cache_read_tokens=0 WHERE id=1")
        db.execute("""UPDATE requests SET output_tokens='unknown', ttfb_ms='n/a', latency_ms='n/a',
                      stream_duration_ms='n/a', provider_cache_read_tokens='unknown' WHERE id=2""")
        db.execute("UPDATE requests SET provider_cache_read_tokens=0 WHERE id=3")
        db.commit()
    assert forecast.estimate_cache_hit_likelihood(MODEL, path) == 0.5
    assert forecast.estimate_cache_read_share(MODEL, path) == 0.8
    assert forecast.estimate_output_tokens(MODEL, None, path)[:3] == (320, 320, 2)
    assert forecast.estimate_request_timing(MODEL, 3000, 320, 320, path)["ttfb_p50_ms"] == 330


@pytest.mark.parametrize(
    ("model", "session", "field"),
    [("\ud800", "", "model"), (MODEL, "\udcff", "session_id"), ("a\ud800", "\ud800", "model")],
)
def test_text_utf8_cannot_encode_is_a_named_validation_error(tmp_path, model, session, field):
    path = tmp_path / "usage.db"
    _monitor(path)
    body = {"model": model, "messages": [{"role": "user", "content": "hello"}]}
    message = f"{field} must be text that UTF-8 can encode"
    for db in (path, tmp_path / "absent.db"):
        with pytest.raises(ValueError, match=message):
            forecast.estimate_cache_hit_likelihood(model, db, session_id=session)
        with pytest.raises(ValueError, match=message):
            forecast.build_forecast_response(body, db, session_id=session)
        with pytest.raises(ValueError, match=message):
            forecast.build_calibrated_request_forecast(body, db, session_id=session)


def _post_forecast(monkeypatch, db, body: bytes, session: str = ""):
    import io
    from types import SimpleNamespace

    from tokenpak.proxy import config
    from tokenpak.proxy import server as proxy_server

    monkeypatch.setattr(config, "MONITOR_DB", str(db))
    handler = object.__new__(proxy_server._ProxyHandler)
    handler.headers = {"Content-Length": str(len(body)), "x-claude-code-session-id": session}
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda code, *a, **k: setattr(handler, "status", code)
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda: None
    handler.server = SimpleNamespace()
    proxy_server._ProxyHandler._handle_cost_forecast(handler)
    return handler.status, json.loads(handler.wfile.getvalue())


def test_forecast_endpoint_rejects_a_model_utf8_cannot_encode(tmp_path, monkeypatch):
    path = tmp_path / "usage.db"
    _monitor(path)
    template = '{"model": "%s", "messages": [{"role": "user", "content": "hello"}]}'
    status, data = _post_forecast(monkeypatch, path, (template % "\\ud800").encode())
    assert status == 400
    assert data["error"]["message"] == "forecast error: model must be text that UTF-8 can encode"
    status, data = _post_forecast(monkeypatch, path, (template % MODEL).encode(), session="s")
    assert status == 200 and data["model"] == MODEL
    assert data["cache_hit_likelihood"] == 1.0


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-sonnet-4-5", 75.0),
        ("anthropic/claude-sonnet-4-5[1m]", 15.0),
        ("unknown-model-example", None),
    ],
)
def test_reroute_reports_context_usage_from_the_same_model_registry(model, expected):
    result = reroute.evaluate_reroute(
        {"model": model, "messages": []},
        config=reroute.RerouteConfig(),
        history_tokens_override=147000,
        system_tokens_override=2000,
        current_turn_tokens_override=1000,
        include_handoff=False,
    )
    assert result.to_dict()["economics"]["context_utilization_pct"] == expected
    assert any(item.startswith("high_context_utilization") for item in result.reasons) == (
        expected == 75
    )
