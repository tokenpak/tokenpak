# SPDX-License-Identifier: Apache-2.0
"""A total that is too large for a number is null in the telemetry HTTP answers.

``sum_sql`` gives infinity for such a total. JSON has no infinity: a strict reader
refuses the literal, and the framework can answer with status 500 instead.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi", reason="fastapi is an optional dependency")

from fastapi.testclient import TestClient

from tests.json_strict import loads_strict
from tokenpak import _json_output
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry import api, server
from tokenpak.telemetry.cache import get_cache
from tokenpak.telemetry.storage import TelemetryDB

BIG = sys.float_info.max
MODEL = "claude-sonnet-4-6"
API = "/api/v1/telemetry"


def seed(path, amount):
    """Two requests of ``amount`` dollars and saved dollars in each store."""
    Monitor(db_path=path)
    TelemetryDB(path).close()
    now = time.time() - 60
    day = datetime.fromtimestamp(now, timezone.utc)
    with closing(sqlite3.connect(path)) as conn, conn:
        for number in range(2):
            conn.execute(
                "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, "
                "estimated_cost, compressed_tokens, status_code) VALUES (?, ?, 1000, 100, ?, 0, 200)",
                (datetime.fromtimestamp(now).isoformat(), MODEL, amount),
            )
            conn.execute(
                "INSERT INTO tp_events (trace_id, ts, event_type, provider, model, agent_id) "
                "VALUES (?, ?, 'request_end', 'anthropic', ?, 'agent')",
                (str(number), now, MODEL),
            )
            conn.execute(
                "INSERT INTO tp_costs (trace_id, cost_total, savings_total) VALUES (?, ?, ?)",
                (str(number), amount, amount),
            )
            for kind in ("model", "provider"):
                conn.execute(
                    f"INSERT INTO tp_rollup_daily_{kind} "
                    f"(date, {kind}, total_requests, total_cost, total_savings) "
                    "VALUES (?, ?, 50, ?, ?)",
                    (day.strftime("%Y-%m-%d"), f"name-{number}", amount, amount),
                )
        # The period before, so that the insights have a change to report.
        conn.execute(
            "INSERT INTO tp_rollup_daily_model "
            "(date, model, total_requests, total_cost, total_savings) VALUES (?, 'old', 50, 1, 1)",
            ((day - timedelta(days=9)).strftime("%Y-%m-%d"),),
        )


@pytest.fixture()
def fetch(tmp_path, monkeypatch):
    path = str(tmp_path / "ledger.db")
    monkeypatch.setattr(api, "_get_db_path", lambda: path)

    def get(url):
        get_cache().clear()
        app = api.create_app() if url.startswith(API) else server.create_app(db_path=path)
        with TestClient(app, raise_server_exceptions=False) as client:
            return client.get(url)

    yield path, get
    get_cache().clear()


def at(answer, *keys):
    for key in keys:
        answer = answer[key]
    return answer


TOTALS = {
    "/v1/summary": [
        ("summary", "totals", "total_cost"),
        ("summary", "totals", "total_savings"),
        ("summary", "by_provider", 0, "cost"),
        ("summary", "by_model", 0, "savings"),
        ("summary", "by_agent", 0, "savings"),
    ],
    "/v1/timeseries?metric=cost": [("data", 0, "value")],
    "/v1/timeseries?metric=savings&interval=day": [("data", 0, "value")],
    "/v1/insights": [("insights", 0, "delta")],
    "/v1/rollups/consistency": [("raw_total_cost",), ("rollup_total_cost",), ("delta_cost",)],
    f"{API}/cost-summary": [
        ("total_cost",),
        ("by_model", MODEL),
        ("by_provider", "anthropic"),
        ("daily", 0, "cost"),
    ],
    f"{API}/savings": [("total_cost",)],
    f"{API}/daily-trend": [(0, "cost")],
    f"{API}/savings/summary": [
        ("lifetime_savings",),
        ("savings_30d",),
        ("savings_7d",),
    ],
    f"{API}/savings/history": [(0, "daily_savings"), (0, "cumulative_savings")],
}


@pytest.mark.parametrize("url", TOTALS)
def test_a_total_that_is_too_large_is_null(fetch, url):
    path, get = fetch
    seed(path, BIG)
    response = get(url)
    assert response.status_code == 200, response.text
    answer = loads_strict(response.content)
    assert [at(answer, *keys) for keys in TOTALS[url]] == [None] * len(TOTALS[url])


def test_model_usage_with_too_many_tokens_is_null(fetch):
    path, get = fetch
    seed(path, 0.25)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE requests SET input_tokens = ?", (BIG,))
    response = get(f"{API}/model-usage")
    assert response.status_code == 200, response.text
    (usage,) = loads_strict(response.content)
    assert usage["total_input_tokens"] is None
    assert usage["total_output_tokens"] == 200


def test_the_cached_summary_is_strict_json_too(fetch):
    path, _ = fetch
    seed(path, BIG)
    get_cache().clear()
    with TestClient(server.create_app(db_path=path)) as client:
        first, second = client.get("/v1/summary"), client.get("/v1/summary")
    assert (first.headers["X-Cache"], second.headers["X-Cache"]) == ("MISS", "HIT")
    assert first.content == second.content
    assert loads_strict(second.content)["summary"]["totals"]["total_savings"] is None


@pytest.mark.parametrize("url", [*TOTALS, f"{API}/model-usage"])
def test_a_normal_answer_keeps_its_bytes(fetch, monkeypatch, url):
    path, get = fetch
    seed(path, 0.25)

    def body():
        response = get(url)
        assert response.status_code == 200, response.text
        return re.sub(rb'"generated_at":"[^"]*"', b"", response.content)

    normalized = body()
    monkeypatch.setattr(_json_output, "finite_or_none", lambda value: value)
    monkeypatch.setattr(_json_output, "dumps", json.dumps)
    assert body() == normalized
