# SPDX-License-Identifier: Apache-2.0
"""An export of the dashboard has the stored values, and no 0 for a missing one."""

from __future__ import annotations

import csv
import io
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser

import pytest

pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")

from starlette.testclient import TestClient  # noqa: E402

from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage  # noqa: E402
from tokenpak.telemetry.server import create_app  # noqa: E402
from tokenpak.telemetry.storage import TelemetryDB  # noqa: E402

COLUMNS = (
    "trace_id,timestamp,provider,model,raw_input_tokens,compressed_input_tokens,output_tokens,"
    "baseline_cost,actual_cost,savings,savings_pct,latency_ms,status,data_source"
).split(",")
NUMBERS = COLUMNS[4:12]
NOW = int(time.time())


class Cells(HTMLParser):
    """The text of each cell, for each row of each table."""

    def __init__(self, text):
        super().__init__()
        self.tables, self.cell = {}, None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.rows = self.tables.setdefault(dict(attrs).get("id"), [])
        elif tag == "tr" and self.tables:
            self.rows.append([])
        elif tag == "td" and self.tables:
            self.rows[-1].append("")
            self.cell = True

    def handle_endtag(self, tag):
        if tag == "td":
            self.cell = None

    def handle_data(self, text):
        if self.cell:
            self.rows[-1][-1] += text.strip()


def event(key, model="m", **more):
    return {
        "trace_id": key,
        "provider": "anthropic",
        "model": model,
        "agent_id": "a",
        "ingress_ts": NOW,
        **more,
    }


def usage(raw, output, total=None):
    cost = {} if total is None else {"cost": {"total": total}}
    return {"input_tokens": raw, "output_tokens": output, **cost}


@pytest.fixture
def storage(tmp_path):
    db = TelemetryDB(str(tmp_path / "telemetry.db"))
    yield db
    db.close()


@pytest.fixture
def client(storage):
    events = [
        event("full", usage=usage(1200, 300, 0.0081), duration_ms=850),
        event("free", usage=usage(40, 0)),
        event("bare"),
        event("other", "n", usage=usage(7, 5, 0.25)),
    ]
    with TestClient(create_app(storage=storage)) as test_client:
        answer = test_client.post("/v1/telemetry/ingest", json={"events": events})
        assert answer.json()["processed"] == 4
        # The ingest writes no savings, so this trace comes from the storage.
        storage.insert_trace(
            TelemetryEvent(trace_id="saved", request_id="r", ts=NOW, provider="openai", model="m"),
            Usage(trace_id="saved", input_billed=60, output_billed=9),
            Cost(
                trace_id="saved",
                cost_total=0.03,
                cost_source="estimated",
                baseline_cost=0.04,
                savings_total=0.01,
                actual_input_tokens=50,
            ),
        )
        yield test_client


def from_csv(client, **filters):
    text = client.get("/dashboard/export/csv", params=filters).text
    rows = list(csv.DictReader(io.StringIO(text[text.index("trace_id") :], newline="")))
    assert all(list(row) == COLUMNS for row in rows)
    return {row["trace_id"]: row for row in rows}


def flat(trace):
    assert list(trace) == [
        *("trace_id", "timestamp", "provider", "model", "tokens", "cost"),
        *("latency_ms", "status", "data_source"),
    ]
    assert list(trace["tokens"]) == ["raw_input", "compressed_input", "output"]
    assert list(trace["cost"]) == ["baseline", "actual", "savings", "savings_pct"]
    return [*trace["tokens"].values(), *trace["cost"].values(), trace["latency_ms"]]


def test_each_export_has_the_stored_values(client):
    expected = {
        "full": [1200, None, 300, None, 0.0081, None, None, 850.0],
        "free": [40, None, 0, None, None, None, None, None],
        "bare": [None] * 8,
        "other": [7, None, 5, None, 0.25, None, None, None],
        "saved": [60, 50, 9, 0.04, 0.03, 0.01, 25.0, None],
    }
    rows = from_csv(client)
    listed = {row["trace_id"]: row for row in client.get("/dashboard/export/json").json()["data"]}
    assert rows.keys() == listed.keys() == expected.keys()
    for key, values in expected.items():
        one = client.get(f"/dashboard/export/trace/{key}").json()["trace"]
        assert one == listed[key]
        assert flat(one) == values, key
        cells = ["" if value is None else str(value) for value in values]
        assert [rows[key][name] for name in NUMBERS] == cells, key
        shown = datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        assert one["timestamp"] == rows[key]["timestamp"] == shown


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ({"input_tokens": 1200}, [1200, None]),
        ({"output_tokens": 300}, [None, 300]),
        ({"input_tokens": 1200, "output_tokens": 0}, [1200, 0]),
        ({"input_tokens": 0, "output_tokens": 300}, [0, 300]),
        ({"input_tokens": 0, "output_tokens": 0}, [0, 0]),
        ({"input_tokens": 0}, [0, None]),
        ({"input_tokens": 1200, "output_tokens": None}, [1200, None]),
        ({"input": 7}, [7, None]),
        ({"input": 7, "output": 0}, [7, 0]),
        ({}, [None, None]),
    ],
)
@pytest.mark.parametrize("provider", ["anthropic", "openai", "other"])
def test_a_count_that_the_client_did_not_send_is_missing(client, provider, sent, expected):
    if provider == "openai":
        names = {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens"}
        sent = {names.get(key, key): value for key, value in sent.items()}
    if provider == "anthropic" and "input" in sent:
        # The ingest does not read these names for this provider, so it stores no count.
        expected = [None, 0 if "output" in sent else None]
    events = [{**event("one", usage=sent), "provider": provider}]
    answer = client.post("/v1/telemetry/ingest", json={"events": events}).json()
    if answer["processed"] != 1:
        assert None in sent.values()  # The ingest does not take a null.
        return
    one = client.get("/dashboard/export/trace/one").json()["trace"]
    (listed,) = [
        row
        for row in client.get("/dashboard/export/json").json()["data"]
        if row["trace_id"] == "one"
    ]
    row = from_csv(client)["one"]
    assert [one["tokens"]["raw_input"], one["tokens"]["output"]] == expected
    assert listed == one
    cells = ["" if value is None else str(value) for value in expected]
    assert [row["raw_input_tokens"], row["output_tokens"]] == cells


@pytest.mark.parametrize("raw", ["", "no json", "[0]", "[" * 100_000, '{"input_tokens": {}}'])
def test_a_damaged_usage_record_does_not_stop_an_export(client, storage, raw):
    storage._conn.execute(
        "UPDATE tp_usage SET provider_usage_raw = ? WHERE trace_id = 'free'", (raw,)
    )
    storage._conn.commit()
    assert flat(client.get("/dashboard/export/trace/free").json()["trace"])[:3] == [40, None, None]


@pytest.mark.parametrize(
    ("cost", "expected"),
    [
        ({"cost": {"total": 0}}, 0.0),
        ({"cost": {"total": 0.0, "input": 0}}, 0.0),
        ({"cost": {"total": 0.25}}, 0.25),
        ({"cost": {"total": None}}, None),
        ({"cost": {}}, None),
        ({"cost": {"input": 0}}, None),
        ({}, None),
    ],
)
@pytest.mark.parametrize("output", [0, 9])
def test_a_cost_of_zero_that_the_client_sent_stays(client, storage, cost, expected, output):
    sent = {"input_tokens": 40, "output_tokens": output, **cost}
    events = [event("zero", usage=sent)]
    answer = client.post("/v1/telemetry/ingest", json={"events": events}).json()
    assert answer["processed"] == 1
    for recalculated in (0, 0.5):
        storage._conn.execute(
            "UPDATE tp_costs SET actual_cost = ? WHERE trace_id = 'zero'", (recalculated,)
        )
        storage._conn.commit()
        one = client.get("/dashboard/export/trace/zero").json()["trace"]
        data = client.get("/dashboard/export/json").json()["data"]
        assert one in data and one["cost"]["actual"] == expected
        cell = "" if expected is None else str(expected)
        assert from_csv(client)["zero"]["actual_cost"] == cell


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ({"duration_ms": 0}, 0.0),
        ({"latency_ms": 0}, 0.0),
        ({"duration_ms": 0.0, "latency_ms": None}, 0.0),
        ({"duration_ms": 0, "latency_ms": 12}, 12.0),
        ({"duration_ms": 850}, 850.0),
        ({"duration_ms": None}, None),
        ({"duration_ms": False}, None),
        ({}, None),
    ],
)
def test_a_latency_of_zero_that_the_client_sent_stays(client, sent, expected):
    answer = client.post("/v1/telemetry/ingest", json={"events": [event("quick", **sent)]})
    assert answer.json()["processed"] == 1
    one = client.get("/dashboard/export/trace/quick").json()["trace"]
    assert one in client.get("/dashboard/export/json").json()["data"]
    assert one["latency_ms"] == expected
    cell = "" if expected is None else str(expected)
    assert from_csv(client)["quick"]["latency_ms"] == cell


@pytest.mark.parametrize(
    "payload", ["", "no json", "[]", "{}", '{"raw": 7}', '{"raw": {"duration_ms": {}}}']
)
def test_a_damaged_event_has_no_latency(client, storage, payload):
    storage._conn.execute("UPDATE tp_events SET payload = ? WHERE trace_id = 'free'", (payload,))
    storage._conn.commit()
    assert client.get("/dashboard/export/trace/free").json()["trace"]["latency_ms"] is None


@pytest.mark.parametrize("damaged", ["false", "true", "1e999", "NaN", "1" + "0" * 400, '"x"', "[]"])
def test_a_value_that_is_no_number_is_missing(client, storage, damaged):
    raw = f'{{"output_tokens": {damaged}, "cost": {{"total": {damaged}}}}}'
    storage._conn.execute(
        "UPDATE tp_usage SET provider_usage_raw = ? WHERE trace_id = 'free'", (raw,)
    )
    storage._conn.execute("UPDATE tp_costs SET savings_total = 9e999 WHERE trace_id = 'free'")
    storage._conn.commit()
    one = client.get("/dashboard/export/trace/free").json()["trace"]
    assert flat(one)[:6] == [40, None, None, None, None, None]
    assert from_csv(client)["free"]["output_tokens"] == ""


def test_a_baseline_that_is_not_stored_is_missing(client, storage):
    storage.insert_trace(
        TelemetryEvent(trace_id="part", request_id="r", ts=NOW, provider="openai", model="m"),
        Usage(trace_id="part", input_billed=60, output_billed=9),
        Cost(trace_id="part", cost_total=0.5, savings_total=0.25),
    )
    one = client.get("/dashboard/export/trace/part").json()["trace"]
    assert one["cost"] == {"baseline": None, "actual": 0.5, "savings": 0.25, "savings_pct": None}
    row = from_csv(client)["part"]
    assert [row[name] for name in COLUMNS[7:11]] == ["", "0.5", "0.25", ""]


def test_an_unknown_trace_has_no_export(client):
    answer = client.get("/dashboard/export/trace/none")
    assert (answer.status_code, answer.json()) == (404, {"error": "Trace not found"})


def number(text):
    return float(re.sub(r"[+$,]", "", text).replace("—", "0"))


@pytest.mark.parametrize(
    ("filters", "count"),
    [({}, 5), ({"model": "m"}, 4), ({"provider": "anthropic"}, 4), ({"agent": "a"}, 4)],
)
def test_the_sums_are_those_of_the_page(client, filters, count):
    """The audit page and the exports have the same rows, and the same sum of each column."""
    page = client.get("/dashboard/audit", params=filters).text
    table = [row for row in Cells(page).tables["trace-table"] if len(row) >= 12]
    exports = [
        list(from_csv(client, **filters).values()),
        [
            dict(zip(NUMBERS, flat(row)))
            for row in client.get("/dashboard/export/json", params=filters).json()["data"]
        ],
    ]
    for rows in exports:
        assert len(rows) == len(table) == count
        columns = {5: "raw_input_tokens", 6: "output_tokens", 8: "actual_cost", 9: "savings"}
        for column, name in columns.items():
            shown = sum(number(row[column]) for row in table)
            assert sum(float(row[name] or 0) for row in rows) == pytest.approx(shown), name


def test_the_costs_are_those_of_the_finops_page(client):
    today = datetime.fromtimestamp(NOW, timezone.utc).date().isoformat()
    dates = {"from_date": today, "to_date": today}
    assert client.post("/v1/rollups/rebuild", params=dates).status_code == 200
    tables = Cells(client.get("/dashboard/finops").text).tables
    shown = {row[0]: row for row in tables["tbl-provider"] if row}
    for provider in ("anthropic", "openai"):
        rows = from_csv(client, provider=provider).values()
        for column, name in ((3, "actual_cost"), (4, "savings")):
            total = sum(float(row[name] or 0) for row in rows)
            assert total == pytest.approx(number(shown[provider][column])), (provider, name)


def test_a_recalculated_cost_is_not_exported_as_zero(client, storage):
    """The recalculation writes no new total, so the page and the export have none."""
    storage._conn.execute(
        "UPDATE tp_costs SET actual_cost = 0.5, cost_source = 'estimated' WHERE trace_id = 'free'"
    )
    storage._conn.commit()
    trace = client.get("/dashboard/export/trace/free").json()["trace"]
    assert trace["cost"]["actual"] is None
