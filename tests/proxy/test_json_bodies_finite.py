# SPDX-License-Identifier: Apache-2.0
"""Response writers emit strict JSON even when stored statistics are not finite."""

import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.json_strict import loads_strict
from tokenpak.proxy.server import ForwardProxyHandler
from tokenpak.proxy.stats_api import StatsAPI
from tokenpak.telemetry.monitoring.server import MonitorHandler
from tokenpak.telemetry.storage import TelemetryDB


@pytest.fixture
def fastapi_test_client():
    try:
        from fastapi.testclient import TestClient
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi":
            raise
        pytest.skip("FastAPI is required for HTTP tests")

    return TestClient


@pytest.fixture(params=[float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "neg_inf"])
def nonfinite(request):
    return request.param


def _handler(cls=ForwardProxyHandler):
    handler = cls.__new__(cls)
    handler.wfile = io.BytesIO()
    handler.wfile.close = Mock()  # SSE closes the connection after its last event.
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    return handler


def _payload(value):
    return {"score": value, "nested": [{"cost": value}], "finite": 1.25, "empty": None}


def _assert_payload(body):
    assert loads_strict(body) == {
        "score": None,
        "nested": [{"cost": None}],
        "finite": 1.25,
        "empty": None,
    }


def test_proxy_send_json(nonfinite):
    handler = _handler()
    handler._send_json(_payload(nonfinite))
    body = handler.wfile.getvalue()
    _assert_payload(body)
    handler.send_response.assert_called_once_with(200)
    handler.send_header.assert_any_call("Content-Length", str(len(body)))


def test_cost_forecast(nonfinite, monkeypatch):
    from tokenpak.proxy import forecast_endpoint

    build = Mock(return_value=_payload(nonfinite))
    monkeypatch.setattr(forecast_endpoint, "build_calibrated_request_forecast", build)
    handler = _handler()
    body = b'{"messages": []}'
    handler.headers = {"Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    handler._handle_cost_forecast()
    build.assert_called_once()
    _assert_payload(handler.wfile.getvalue())
    handler.send_response.assert_called_once_with(200)


def test_local_backend_sse(nonfinite):
    handler = _handler()
    handler._send_claude_code_sse(
        {
            "content": [{"type": "text", "text": "hello"}],
            "usage": {
                "input_tokens": nonfinite,
                "output_tokens": nonfinite,
                "cache_creation_input_tokens": nonfinite,
                "cache_read_input_tokens": nonfinite,
            },
        }
    )
    lines = handler.wfile.getvalue().decode().splitlines()
    events = [
        loads_strict(line[6:])
        for line in lines
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert len(events) == 6
    assert events[0]["message"]["usage"] == {
        "input_tokens": None,
        "output_tokens": 0,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None,
    }
    assert events[4]["usage"]["output_tokens"] is None
    assert events[2]["delta"]["text"] == "hello"


@pytest.mark.parametrize("path", ["/stats/last", "/stats/session"])
def test_stats_response(nonfinite, monkeypatch, path):
    from tokenpak.proxy import stats_api

    storage = SimpleNamespace(
        get_last_with_session=lambda: _payload(nonfinite),
        get_session=lambda: SimpleNamespace(to_dict=lambda: _payload(nonfinite)),
    )
    monkeypatch.setattr(stats_api, "get_stats_storage", lambda: storage)
    body, headers = StatsAPI.route(path)
    assert headers["Content-Type"] == "application/json"
    _assert_payload(body)


@pytest.mark.parametrize("path", ["/api/stats", "/api/errors"])
def test_monitor_response(nonfinite, monkeypatch, path):
    from tokenpak.telemetry.monitoring import server

    monkeypatch.setattr(server, "_fetch_stats", lambda: _payload(nonfinite))
    monkeypatch.setattr(server, "_fetch_errors", lambda **kwargs: [_payload(nonfinite)])
    handler = _handler(MonitorHandler)
    handler.headers = {"Host": "127.0.0.1"}
    handler.client_address = ("127.0.0.1", 1)
    handler.path = path
    handler.do_GET()
    result = loads_strict(handler.wfile.getvalue())
    if path == "/api/errors":
        assert result["count"] == 1
        result = result["errors"][0]
    assert result == {"score": None, "nested": [{"cost": None}], "finite": 1.25, "empty": None}


def test_telemetry_trace_export(nonfinite, monkeypatch, fastapi_test_client):
    from tokenpak.telemetry.server import create_app

    storage = TelemetryDB(":memory:")
    monkeypatch.setattr(
        storage,
        "get_trace",
        lambda trace_id: {
            "event": {"trace_id": trace_id},
            "cost": _payload(nonfinite),
            "usage": {"tokens": 12},
            "segments": [],
        },
    )
    try:
        with fastapi_test_client(create_app(storage=storage)) as client:
            response = client.get("/v1/exports/trace/trace-1")
        assert response.status_code == 200
        result = loads_strict(response.content)
        assert result["cost"]["score"] is None
        assert result["cost"]["nested"][0]["cost"] is None
        assert result["cost"]["finite"] == 1.25
        assert result["usage"]["tokens"] == 12
    finally:
        storage.close()


@pytest.mark.parametrize("mounted", [False, True], ids=["router", "telemetry-app"])
@pytest.mark.parametrize("path", ["/dashboard/export/json", "/dashboard/export/trace/trace-1"])
def test_dashboard_exports(nonfinite, monkeypatch, mounted, path, fastapi_test_client):
    from fastapi import FastAPI

    from tokenpak.telemetry.dashboard.dashboard import create_dashboard_router
    from tokenpak.telemetry.server import create_app

    trace = {
        "trace_id": "trace-1",
        "cost_usd": nonfinite,
        "savings_pct": nonfinite,
        "duration_ms": nonfinite,
        "baseline_cost_usd": 1.25,
        "output_tokens": 12,
    }
    storage = TelemetryDB(":memory:")
    monkeypatch.setattr(storage, "get_trace", lambda trace_id: trace)
    monkeypatch.setattr(storage, "list_traces", lambda **kwargs: [trace])
    try:
        if mounted:
            app = create_app(storage=storage)
        else:
            app = FastAPI()
            app.include_router(create_dashboard_router(storage, Mock()))
        with fastapi_test_client(app) as client:
            response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        result = loads_strict(response.content)
        exported = result["data"][0] if path.endswith("/json") else result["trace"]
        assert exported["cost"]["actual"] is None
        assert exported["cost"]["savings_pct"] is None
        assert exported["latency_ms"] is None
        assert exported["cost"]["baseline"] == 1.25
        assert exported["tokens"]["output"] == 12
    finally:
        storage.close()


@pytest.mark.parametrize("factory", ["create_dashboard_app", "create_combined_app"])
@pytest.mark.parametrize(
    "path,field",
    [
        ("/dashboard/time-series", "tokens_data"),
        ("/dashboard/time-series", "cache_data"),
        ("/dashboard/time-series", "requests_data"),
        ("/dashboard/timeline", "chart_costs"),
        ("/dashboard/timeline", "chart_requests"),
        ("/dashboard/audit", "models_costs"),
        ("/dashboard/audit", "models_pcts"),
        ("/dashboard/audit", "features_costs"),
        ("/dashboard/audit", "features_pcts"),
    ],
)
def test_dashboard_chart_json(nonfinite, monkeypatch, factory, path, field, fastapi_test_client):
    import tokenpak.dashboard.app as dashboard

    monkeypatch.setattr(
        dashboard,
        "_store",
        SimpleNamespace(
            read_entries=lambda *args: [],
            compute_rollups=lambda *args, **kwargs: [
                {
                    "timestamp": "2026-01-01",
                    "total_tokens": nonfinite,
                    "cache_tokens": nonfinite,
                    "request_count": nonfinite,
                }
            ],
        ),
    )
    monkeypatch.setattr(
        dashboard,
        "_timeline",
        SimpleNamespace(
            hourly_buckets=lambda *args, **kwargs: [
                {"hour": "12:00", "cost": nonfinite, "requests": nonfinite}
            ],
        ),
    )
    monkeypatch.setattr(
        dashboard,
        "_audit",
        SimpleNamespace(
            session_audit=lambda entries: {
                "total_spend": 1.25,
                "request_count": 1,
                "avg_cost_per_request": 1.25,
                "models": {"model": {"cost": nonfinite, "percentage": nonfinite}},
                "features": {"feature": {"cost": nonfinite, "percentage": nonfinite}},
            }
        ),
    )
    with fastapi_test_client(getattr(dashboard, factory)()) as client:
        response = client.get(path)
    assert response.status_code == 200
    # These strings are the JSON chart inputs passed to the HTML template.
    assert loads_strict(response.context[field]) == [None]
