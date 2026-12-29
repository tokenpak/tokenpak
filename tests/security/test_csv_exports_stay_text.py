# SPDX-License-Identifier: Apache-2.0
"""A name in a CSV export must not start as a formula in a spreadsheet program.

A program that sends requests chooses the names of models, agents, providers and sessions.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import pytest

from tokenpak import _cli_core
from tokenpak.cli.commands import cost as cost_command
from tokenpak.cli.commands.telemetry import cmd_telemetry_export
from tokenpak.dashboard.export_api import ExportAPI
from tokenpak.telemetry import dashboard as dashboard_package
from tokenpak.telemetry.budget import BudgetTracker
from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage
from tokenpak.telemetry.request_audit import RequestAudit, RequestAuditor
from tokenpak.telemetry.storage import TelemetryDB

DASHBOARD = Path(dashboard_package.__file__).parent
AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
GUARDED = [
    '=HYPERLINK("http://evil.test","x")',
    "=1+2",
    "+1+2",
    "-1+2",
    "@SUM(1,2)",
    "\t=1",
    "\tname",
    "\rname",
    "  =1+2",
    "  \tname",
    "\n=1",
    "\x00=1",
    "\ufeff=1",
    "\u00a0=1",
    "\u3000\uff1d1",
    "\uff1d1+2",
    "\uff0b1+2",
    "\uff0d1+2",
    "\uff20SUM(1)",
    "-",
    "-1-1",
    "+cmd|' /C calc'!A0",
    "-0.5.1",
    "--5",
    "\t-5",
]
KEPT = [
    "claude-sonnet-4-6",
    "a=1+2",
    "x,=1+2",
    'say "=1"',
    "x\r=1+2",
    "x\n=1+2",
    "'=1+2",
    "агент",
    "",
    "-0.5",
    "+3",
    "-1e-05",
    " -5 ",
    "-1,234.50",
    "-12.3%",
    "-.5",
]
NAMES = GUARDED + KEPT
EXPECTED = ["'" + name for name in GUARDED] + KEPT
# The proxy and the ledgers keep these names; an empty name has its own meaning in some.
STORED = [name for name in NAMES if name]
STORED_EXPECTED = [name for name in EXPECTED if name]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME", "TOKENPAK_COMPANION_JOURNAL_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda *args: None)
    return tmp_path


def read(text):
    return list(csv.DictReader(io.StringIO(text, newline="")))


def requests_db(home, names, amount=0.25):
    with closing(sqlite3.connect(home / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
            "estimated_cost REAL, status_code INTEGER, cost_basis TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, agent_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO requests(timestamp, model, estimated_cost, status_code, cost_basis, "
            "input_tokens, output_tokens, agent_id) VALUES(?, ?, ?, 200, '', 7, 2, ?)",
            [(date.today().isoformat(), name, amount, name) for name in names],
        )


def store(path, names, status="ok", keys=()):
    db = TelemetryDB(path)
    for number, name in enumerate(names):
        key = keys[number] if keys else f"-{number}+{name}"
        event = TelemetryEvent(
            trace_id=key,
            request_id=key,
            event_type="request_end",
            ts=time.time() - number,
            provider=name,
            model=name,
            agent_id=name,
            status=status,
        )
        usage = Usage(trace_id=key, input_billed=7, output_billed=1)
        db.insert_trace(event, usage, Cost(trace_id=key, cost_total=-0.5), [])
    return db


def cost(capfd, *options):
    parser = argparse.ArgumentParser()
    _cli_core._build_cost_parser(parser.add_subparsers())
    args = parser.parse_args(["cost", "--export-csv", *options])
    args.func(args)
    return capfd.readouterr().out


# -- Python writers ------------------------------------------------------------------------


@pytest.mark.parametrize("options", [(), ("--by-model",)], ids=["entries", "by-model"])
def test_cost_export(home, options, monkeypatch):
    requests_db(home, STORED)
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
    monkeypatch.setattr("sys.stdout", out)
    parser = argparse.ArgumentParser()
    _cli_core._build_cost_parser(parser.add_subparsers())
    args = parser.parse_args(["cost", "--export-csv", *options])
    args.func(args)
    out.flush()
    rows = read(out.buffer.getvalue().decode("utf-8"))
    assert sorted(row["model"] for row in rows) == sorted(STORED_EXPECTED)
    if not options:
        assert sorted(row["agent"] for row in rows) == sorted(STORED_EXPECTED)
    assert {row["cost_usd"] for row in rows} == {"0.25"}


def test_the_other_cost_export(home):
    requests_db(home, NAMES, -0.5)
    rows = read(cost_command.export_csv_data("today"))
    assert sorted(row["model"] for row in rows) == sorted(EXPECTED)
    assert {(row["estimated_cost"], row["input_tokens"]) for row in rows} == {("-0.5", "7")}


def test_telemetry_export(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.db"
    store(str(path), NAMES).close()
    out = io.StringIO(newline="")
    monkeypatch.setattr("sys.stdout", out)
    cmd_telemetry_export(
        argparse.Namespace(format="csv", since=None, until=None, provider=None, _db_path=path)
    )
    rows = read(out.getvalue().split("# summary")[0])
    for field in ("provider", "model", "agent_id"):
        assert sorted(row[field] for row in rows) == sorted(EXPECTED)
    assert all(row["trace_id"].startswith("'-") for row in rows)
    assert {(row["cost_usd"], row["input_tokens"]) for row in rows} == {("-0.5", "7")}


def test_budget_export(home):
    with closing(BudgetTracker(db_path=str(home / "budget.db"))) as tracker:
        for n, name in enumerate(NAMES):
            tracker.record_spend(0.25, model=name, agent=name, request_id=f"={n}+2", tokens_input=n)
        rows = read(tracker.export_csv())
    for field in ("model", "agent"):
        assert sorted(row[field] for row in rows) == sorted(EXPECTED)
    assert {(row["request_id"], row["cost_usd"]) for row in rows} == {
        (f"'={n}+2", "0.25") for n in range(len(NAMES))
    }


class _Proxy:
    """The parts of the proxy that the export route reads."""

    def __init__(self):
        self.trace_storage = self

    def get_all(self):
        return [self._Trace(name) for name in NAMES]

    class _Trace:
        def __init__(self, name):
            self.name = name

        def to_dict(self):
            return {
                "request_id": self.name,
                "timestamp": "2026-01-02",
                "model": self.name,
                "status": self.name,
                "input_tokens": 7,
                "cost_saved": -0.5,
                "stages": [{"name": self.name}],
            }

    def session_stats(self):
        return {**dict.fromkeys(NAMES, "=1+2"), "saved": -0.5, "added": +3}


def proxy_export(monkeypatch, **body):
    pytest.importorskip("starlette", reason="starlette is optional (install [serve])")
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from tokenpak.proxy import server_async

    monkeypatch.setattr(server_async, "_ps", _Proxy)
    route = Route("/v1/export/csv", server_async.handle_export_csv, methods=["POST"])
    answer = TestClient(Starlette(routes=[route])).post("/v1/export/csv", json=body)
    assert answer.status_code == 200
    return read(answer.content.decode("utf-8"))


@pytest.mark.parametrize("fmt", ["full", "simplified"])
def test_proxy_export_of_traces(monkeypatch, fmt):
    rows = proxy_export(monkeypatch, format=fmt)
    fields = ["model", "status"] + (["request_id", "stages_summary"] if fmt == "full" else [])
    for field in fields:
        assert [row[field] for row in rows] == EXPECTED
    assert {row["cost_saved"] for row in rows} == {"-0.5"}


def test_proxy_export_of_statistics(monkeypatch):
    rows = proxy_export(monkeypatch, data_type="stats")
    assert [row["metric"] for row in rows] == [*EXPECTED, "saved", "added"]
    assert [row["value"] for row in rows] == ["'=1+2"] * len(EXPECTED) + ["-0.5", "3"]


def test_dashboard_export():
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.server import create_app

    storage = store(":memory:", NAMES, status="=1+2")
    with TestClient(create_app(storage=storage)) as client:
        text = client.get("/dashboard/export/csv").content.decode("utf-8")
    rows = read(text[text.index("trace_id") :])
    for field in ("provider", "model"):
        assert sorted(row[field] for row in rows) == sorted(EXPECTED)
    assert all(row["trace_id"].startswith("'-") for row in rows)
    assert {row["status"] for row in rows} == {"'=1+2"}


def test_dashboard_export_keeps_a_number():
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from tokenpak.telemetry.dashboard.dashboard import _build_csv_export

    event = {"cost_usd": -0.5, "savings_usd": "-0.25", "duration_ms": -3}
    text = _build_csv_export([event], {})
    (row,) = read(text[text.index("trace_id") :])
    found = [row[field] for field in ("actual_cost", "savings", "latency_ms")]
    assert found == ["-0.5", "-0.25", "-3"]


def test_usage_entries_export(home, monkeypatch):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.dashboard.app import create_combined_app
    from tokenpak.telemetry.query import api

    monkeypatch.setattr(api, "VAULT_ENTRIES_DIR", home / "entries")
    (home / "entries").mkdir()
    fields = ("agent", "model", "provider", "session_id")
    lines = [
        json.dumps({"id": f"-{n}x", "tokens": 7, "cost": -0.5, **dict.fromkeys(fields, name)})
        for n, name in enumerate(NAMES)
    ]
    (home / "entries" / "2026-01-02.jsonl").write_text("\n".join(lines), encoding="utf-8")
    with TestClient(create_combined_app()) as client:
        dates = {"start_date": "2026-01-02", "end_date": "2026-01-02"}
        answer = client.post("/query/export", json=dates)
    assert answer.status_code == 200
    rows = read(answer.content.decode("utf-8"))
    for field in fields:
        assert [row[field] for row in rows] == EXPECTED
    assert [row["id"] for row in rows] == [f"'-{n}x" for n in range(len(NAMES))]
    assert {(row["tokens"], row["cost"]) for row in rows} == {("7", "-0.5")}


def test_request_audit_export():
    auditor = RequestAuditor()
    for name in NAMES:
        auditor.record(RequestAudit(request_id=name, model=name, timestamp=1.0, input_tokens=-7))
    rows = read(auditor.to_csv())
    for field in ("request_id", "model"):
        assert [row[field] for row in rows] == EXPECTED
    assert {(row["input_tokens"], row["cache_hit"]) for row in rows} == {("-7", "False")}
    auditor = RequestAuditor()
    auditor.record(RequestAudit(request_id="r", model="m", timestamp=1.0))
    head, line = auditor.to_csv().split("\n")
    assert head.startswith("request_id,timestamp,") and line.startswith("r,1.0,m,0,0,0,0,False,")


def spend_text(home, name, capfd, monkeypatch, *options):
    requests_db(home, [name])
    return cost(capfd, *options)


def by_model_text(home, name, capfd, monkeypatch):
    return spend_text(home, name, capfd, monkeypatch, "--by-model")


def other_cost_text(home, name, capfd, monkeypatch):
    requests_db(home, [name])
    return cost_command.export_csv_data("today")


def telemetry_text(home, name, capfd, monkeypatch):
    store(str(home / "telemetry.db"), [name], keys=["t"]).close()
    args = argparse.Namespace(format="csv", since=None, until=None, provider=None)
    args._db_path = home / "telemetry.db"
    cmd_telemetry_export(args)
    return capfd.readouterr().out


def budget_text(home, name, capfd, monkeypatch):
    with closing(BudgetTracker(db_path=str(home / "budget.db"))) as tracker:
        tracker.record_spend(0.25, model=name, agent=name, request_id="r")
        return tracker.export_csv()


def proxy_text(home, name, capfd, monkeypatch):
    body, status, _headers = ExportAPI.handle(b"{}", [{"model": name, "status": name}])
    assert status == 200
    return body.decode("utf-8")


def dashboard_text(home, name, capfd, monkeypatch):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from tokenpak.telemetry.dashboard.dashboard import _build_csv_export

    text = _build_csv_export([{"model": name, "provider": name, "status": name}], {})
    return text[text.index("trace_id") :]


def entries_text(home, name, capfd, monkeypatch):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.query import api

    monkeypatch.setattr(api, "VAULT_ENTRIES_DIR", home)
    entry = {"id": "e", "agent": name, "model": name, "provider": name}
    (home / "2026-01-02.jsonl").write_text(json.dumps(entry), encoding="utf-8")
    dates = {"start_date": "2026-01-02", "end_date": "2026-01-02"}
    with TestClient(api.create_query_app()) as client:
        return client.post("/query/export", json=dates).text


def request_audit_text(home, name, capfd, monkeypatch):
    auditor = RequestAuditor()
    auditor.record(RequestAudit(request_id="r", model=name, timestamp=1.0))
    return auditor.to_csv()


WRITERS = [
    spend_text,
    by_model_text,
    other_cost_text,
    telemetry_text,
    budget_text,
    proxy_text,
    dashboard_text,
    entries_text,
    request_audit_text,
]
HIDDEN = "[REDACTED:aws-access-key]"


@pytest.mark.parametrize("write", WRITERS, ids=lambda write: write.__name__)
def test_a_secret_is_hidden_before_the_apostrophe(home, capfd, monkeypatch, write):
    text = write(home, f"={AWS}", capfd, monkeypatch)
    leaked = AWS in text  # A failure must not print the text.
    assert not leaked
    (row,) = read(text.split("# summary")[0])
    fields = {"model", "agent", "agent_id", "provider", "status"} & set(row)
    if write is entries_text or write is telemetry_text:
        fields -= {"status"}
    assert {row[field] for field in fields} == {f"'={HIDDEN}"}


# -- Browser writers -----------------------------------------------------------------------

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js")
DRIVER = r"""
const [scripts, chart, table, how] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const listeners = [];
let saved;
global.window = global;
global.Blob = class { constructor(parts) { saved = parts.join(''); } };
URL.createObjectURL = () => 'blob:x';
URL.revokeObjectURL = () => {};
global.Chart = { getChart: () => chart };
const cell = text => ({ textContent: text });
global.document = {
  readyState: 'loading', createElement: () => ({ click() {} }),
  addEventListener(kind, found) { if (kind === 'click') listeners.push(found); },
  getElementById: () => ({ querySelectorAll: () =>
    table.map(row => ({ querySelectorAll: () => row.map(cell) })) }),
};
for (const script of scripts) (0, eval)(script);
if (how === 'factory') {
  const button = { dataset: { action: 'csv', chartId: 'c' } };
  listeners.forEach(found => found({ target: { closest: () => button } }));
} else if (how === 'polish') {
  const name = chart.data.datasets[0].label;
  window.TokenPakPolish.exportChartCSV(chart, 'T', { provider: 'x,' + name, model: name });
} else window.exportTableCSV('t', 'f.csv');
console.log(JSON.stringify(saved));
process.exit(0);
"""


def browser(how, chart=None, table=None):
    scripts = [(DASHBOARD / "static/js/charts/chart-factory.js").read_text(encoding="utf-8")]
    if how == "polish":
        scripts.append((DASHBOARD / "static/js/chart-polish.js").read_text(encoding="utf-8"))
    if how == "table":
        page = (DASHBOARD / "templates/finops_partial.html").read_text(encoding="utf-8")
        (part,) = re.findall(
            r"<script>((?:(?!</script>).)*exportTableCSV = .*?)</script>", page, re.S
        )
        scripts.append(part)
    done = subprocess.run(
        [NODE, "-e", DRIVER],
        input=json.dumps([scripts, chart, table, how]).encode(),
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout)


def cells(text):
    return list(csv.reader(io.StringIO(text, newline="")))


@needs_node
@pytest.mark.parametrize("how", ["factory", "polish"])
def test_chart_export_in_the_browser(how):
    names = STORED
    sets = [{"label": name, "data": [-0.5, None, 1e-7]} for name in names]
    chart = {"data": {"labels": ["=1+2", "2026-01-02", "-3"], "datasets": sets}}
    text = browser(how, chart)
    if how == "polish":
        head, text = text.split("\n\n", 1)
        (provider,) = [row for row in cells(head) if row[0].startswith("# Provider")]
        assert provider == [f"# Provider: x,{names[0]}"]
    head, *rows = cells(text)
    assert head == ["Date", *STORED_EXPECTED]
    size = len(names)
    assert rows == [
        ["'=1+2", *["-0.5"] * size],
        ["2026-01-02", *[""] * size],
        ["-3", *["1e-7"] * size],
    ]


@needs_node
def test_a_plain_chart_export_is_the_same_as_before():
    chart = {"data": {"labels": ["a", "b"], "datasets": [{"label": "", "data": [-0.5, None]}]}}
    assert browser("factory", chart) == "Date,Value\na,-0.5\nb,"


@needs_node
def test_table_export_in_the_browser():
    names = [name for name in NAMES if name == name.strip(" \t\r\n\u00a0\u3000\ufeff")]
    expected = [cell for name, cell in zip(NAMES, EXPECTED) if name in names]
    text = browser("table", table=[["Model \u25b2", "=x"], *[[name, "$0.50"] for name in names]])
    assert cells(text) == [["Model", "'=x"], *[[name, "$0.50"] for name in expected]]


@needs_node
def test_the_browser_and_python_have_the_same_rule():
    from tokenpak.core._csv_cells import _csv_cell

    points = [*range(0x300), *range(0x2000, 0x2070), 0x1680, 0x3000, 0xFEFF, *range(0xFF00, 0xFF66)]
    texts = [part for c in map(chr, points) for part in (c, f"{c}1", f"{c}=1", f" {c}x")]
    chart = {"data": {"labels": texts, "datasets": []}}
    found = [row[0] if row else "" for row in cells(browser("factory", chart))[1:]]
    assert found == [_csv_cell(text) for text in texts]


class Tables(HTMLParser):
    """The text of the cells of each table with an ID."""

    def __init__(self, text):
        super().__init__()
        self.found, self.rows, self.cell = {}, None, None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.rows = self.found.setdefault(dict(attrs).get("id"), [])
        elif tag == "tr" and self.rows is not None:
            self.rows.append([])
        elif tag in ("td", "th") and self.rows:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.rows[-1].append("".join(self.cell))
            self.cell = None


@needs_node
def test_a_secret_is_hidden_in_the_page_and_in_the_exports_of_the_browser():
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.server import create_app

    other = "AKIA" + "QZ7RTYLK3MNBV8WY"
    names = [f"={AWS}", f"={other}", "=1+2"]
    storage = store(":memory:", names, keys=["a", "b", "c"])
    with TestClient(create_app(storage=storage)) as client:
        days = [time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400)) for n in (-1, 1)]
        params = {"from_date": days[0], "to_date": days[1]}
        assert client.post("/v1/rollups/rebuild", params=params).status_code == 200
        pages = {
            name: client.get(f"/dashboard/{name}{part}").text
            for name in ("finops", "engineering", "audit")
            for part in ("?partial=1", "")
        }
    leaked = [name for name, text in pages.items() if AWS in text or other in text]
    assert leaked == []
    stored = storage._conn.execute(
        "SELECT COUNT(DISTINCT model) FROM tp_events WHERE model != ?", ("",)
    )
    assert stored.fetchone()[0] == 3

    # Two names that look the same after the redaction are still two rows.
    expected = sorted([f"'={HIDDEN}", f"'={HIDDEN}", "'=1+2"])
    tables = Tables(pages["finops"]).found | Tables(pages["engineering"]).found
    for key in ("tbl-provider", "tbl-model", "tbl-agent", "tbl-eng-agent"):
        rows = cells(browser("table", table=tables[key]))
        assert sorted(row[0] for row in rows[1:-1]) == expected
        requests = rows[0].index("Requests")
        assert [row[requests] for row in rows[1:]] == ["1", "1", "1", "3"]
    for field, name in (("provider", "byProvider"), ("model", "byModel"), ("agent_id", "byAgent")):
        (data,) = re.findall(rf"const {name} += (.*);", pages["finops"])
        labels = [row[field] for row in json.loads(data)]
        chart = {"data": {"labels": labels, "datasets": []}}
        assert sorted(row[0] for row in cells(browser("factory", chart))[1:]) == expected
