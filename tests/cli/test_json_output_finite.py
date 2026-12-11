"""Machine-readable CLI output uses null for non-finite floats."""

import io
import json
import sqlite3
import sys
import urllib.request
from types import SimpleNamespace

import pytest

from tests.json_strict import loads_strict

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))


@pytest.fixture
def numbers():
    return [float("nan"), float("inf"), float("-inf")]


def run_cli(monkeypatch, capsys, *args):
    from tokenpak import _cli_core

    monkeypatch.setattr(sys, "argv", ["tokenpak", *args])
    _cli_core.main()
    return loads_strict(capsys.readouterr().out)


@pytest.mark.parametrize("by_model", [False, True], ids=["summary", "by-model"])
def test_live_cost(monkeypatch, capsys, numbers, by_model):
    from tokenpak import _cli_core

    rows = [{"model": str(i), "cost_usd": value} for i, value in enumerate(numbers)]
    limits = dict(zip(("percent_used", "limit_usd", "remaining_usd"), numbers))
    tracker = SimpleNamespace(
        by_model_summary=lambda period: rows,
        total_spent=lambda period: 0,
        get_status=lambda period: SimpleNamespace(to_dict=lambda: limits),
    )
    monkeypatch.setattr(_cli_core, "_budget_tracker", lambda: tracker)
    monkeypatch.setattr(_cli_core, "_monitor_db_cost", lambda period: numbers[1])
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda path: None)
    argv = ["cost", "--json"]
    if by_model:
        argv.append("--by-model")
    payload = run_cli(monkeypatch, capsys, *argv)
    assert payload["section"] == "cost"
    assert payload["period"] == "daily"
    if by_model:
        assert payload["by_model"] == [dict(row, cost_usd=None) for row in rows]
        assert payload["total_cost_usd"] is None
    else:
        assert payload["available"] is True
        assert payload["spent_usd"] is None
        assert payload["budget"] == dict.fromkeys(("daily", "monthly"), dict.fromkeys(limits))


def test_status_rollup(monkeypatch, capsys, numbers):
    from tokenpak.cli import _impl

    rows = [{"model": "example", "estimated_cost": n} for n in numbers]
    monkeypatch.setattr(_impl, "_resolve_db_path", lambda path: ":memory:")
    monkeypatch.setattr(_impl, "_open_db", sqlite3.connect)
    monkeypatch.setattr(_impl, "_query_rollup", lambda conn, since_days: rows)
    payload = run_cli(monkeypatch, capsys, "status", "--fleet", "--json")
    assert payload["since_days"] == 7
    assert payload["source"] == "rollup_daily"
    assert [row["estimated_cost"] for row in payload["rows"]] == [None] * 3


def test_status_raw(monkeypatch, capsys, numbers):
    from tokenpak import _cli_core

    responses = {
        "/health": {"values": numbers.copy()},
        "/stats": {"session": {"values": numbers}},
        "/cache-stats": {"values": numbers},
    }
    monkeypatch.setattr(_cli_core, "_proxy_get", responses.__getitem__)
    _cli_core._cmd_status_legacy(SimpleNamespace(output="raw"))
    payload = loads_strict(capsys.readouterr().out)
    assert payload["section"] == "status"
    for key in ("proxy", "stats", "cache"):
        assert payload[key]["values"] == [None] * 3


def test_raw_formatter(numbers):
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    assert loads_strict(formatter.raw({"proxy": numbers})) == {"proxy": [None] * 3}


@pytest.mark.parametrize(("opening", "closing"), [("[", "]"), ('{"nested":', "}")])
@pytest.mark.parametrize(("leaf", "expected_leaf"), [("0", "0"), ("Infinity", "null")])
def test_raw_formatter_preserves_deep_containers(opening, closing, leaf, expected_leaf):
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    payload = {"value": json.loads(opening * 650 + leaf + closing * 650)}
    expected = {"value": json.loads(opening * 650 + expected_leaf + closing * 650)}
    assert formatter.raw(payload) == json.dumps(expected, indent=2, sort_keys=True)


@pytest.mark.parametrize("container", [dict, list], ids=["mapping", "array"])
def test_raw_formatter_reports_circular_reference(container):
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    cycle = container()
    if isinstance(cycle, dict):
        cycle["cycle"] = cycle
    else:
        cycle.append(cycle)
    with pytest.raises(ValueError, match="Circular reference detected"):
        formatter.raw({"value": cycle})


def test_raw_formatter_reports_unsupported_value():
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    with pytest.raises(TypeError, match="Object of type object is not JSON serializable"):
        formatter.raw({"value": object()})


@pytest.mark.parametrize("full", [False, True], ids=["json", "full-raw"])
def test_status(monkeypatch, capsys, numbers, full):
    from tokenpak.cli.commands import status

    monkeypatch.setattr(status, "_fetch", lambda url: {"values": numbers})
    monkeypatch.setattr(status, "_calculate_fleet_savings", lambda **kwargs: {})
    monkeypatch.setattr(status, "_query_tip_cache_attribution", lambda **kwargs: {})
    monkeypatch.setattr(status, "_session_economics_json", lambda proxy: {})
    if full:
        status.run_full(raw=True)
        payload = loads_strict(capsys.readouterr().out)
        assert payload["health"]["values"] == [None] * 3
    else:
        payload = run_cli(monkeypatch, capsys, "status", "--json")
        assert payload["proxy"]["health"]["values"] == [None] * 3


@pytest.mark.parametrize("mode", ["summary", "by_model", "by_agent", "model"])
def test_cost(monkeypatch, capsys, numbers, mode):
    from tokenpak.cli.commands import cost

    row = dict(zip(("cost_usd", "input_cost_usd", "output_cost_usd"), numbers))
    monkeypatch.setattr(cost, "query_summary", lambda *args, **kwargs: row)
    monkeypatch.setattr(cost, "query_by_model", lambda period: [row])
    monkeypatch.setattr(cost, "query_by_agent", lambda period: [row])
    args = SimpleNamespace(raw=True)
    setattr(args, mode, "example" if mode == "model" else True)
    cost.run_cost_cmd(args)
    expected = dict.fromkeys(row)
    if mode in {"by_model", "by_agent"}:
        expected = [expected]
    assert loads_strict(capsys.readouterr().out) == expected


def test_budget_status(monkeypatch, capsys, numbers):
    from tokenpak.cli.commands import budget

    nan, positive, negative = numbers
    monkeypatch.setattr(budget, "_load_config", lambda: {"alert_at_percent": nan})
    monkeypatch.setattr(budget, "_get_spent", {"daily": positive, "monthly": negative}.__getitem__)
    budget.print_budget_status(raw=True)
    payload = loads_strict(capsys.readouterr().out)
    assert payload["daily"]["alert_at_percent"] is None
    assert payload["daily"]["spent_usd"] is None
    assert payload["monthly"]["spent_usd"] is None


@pytest.mark.parametrize(
    ("command", "source", "fields", "is_list"),
    [
        ("alerts", "_get_recent_budget_alerts", ("spent_usd", "limit_usd", "percent"), True),
        ("history", "_budget_history", ("spent_usd", "daily_limit_usd", "percent"), True),
        (
            "forecast",
            "_budget_forecast",
            ("daily_avg_usd", "already_spent_usd", "projected_total_usd"),
            False,
        ),
    ],
)
def test_budget_report(monkeypatch, capsys, numbers, command, source, fields, is_list):
    from tokenpak.cli.commands import budget

    row = dict(zip(fields, numbers))
    monkeypatch.setattr(budget, "_load_config", dict)
    monkeypatch.setattr(budget, source, lambda *args, **kwargs: [row] if is_list else row)
    getattr(budget, f"print_budget_{command}")(raw=True)
    expected = dict.fromkeys(fields)
    assert loads_strict(capsys.readouterr().out) == ([expected] if is_list else expected)


@pytest.mark.parametrize("dispatch", [False, True], ids=["printer", "cli"])
def test_budget_intelligence(monkeypatch, capsys, numbers, dispatch):
    from tokenpak.cli.commands import budget

    fields = ("daily_avg_7d", "weekly_avg", "monthly_projection")
    burn = dict(zip(fields, numbers), trend_7d_pct=0.0)
    monkeypatch.setattr(budget, "_load_config", dict)
    monkeypatch.setattr(budget, "_get_spent", lambda period: 0.0)
    monkeypatch.setattr(budget, "_calc_burn_rate", lambda: burn)
    monkeypatch.setattr(budget, "_get_model_daily_avg", lambda days: [])
    if dispatch:
        payload = run_cli(monkeypatch, capsys, "budget", "intelligence", "--raw")
    else:
        budget.print_budget_intelligence(raw=True)
        payload = loads_strict(capsys.readouterr().out)
    assert payload["burn_rate"] == dict.fromkeys(fields)


def test_last(monkeypatch, capsys, numbers):
    from tokenpak.cli.commands import last

    request = dict(zip(("tokens_saved", "percent_saved", "cost_saved"), numbers))
    response = json.dumps({"request": request}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(response))
    last.run(json_output=True)
    assert loads_strict(capsys.readouterr().out)["request"] == dict.fromkeys(request)


def test_metrics(monkeypatch, capsys, numbers):
    from tokenpak.cli.commands import metrics
    from tokenpak.telemetry import anon_metrics

    store = SimpleNamespace(daily_summary=lambda days: [{"values": numbers}])
    monkeypatch.setattr(anon_metrics, "get_store", lambda: store)
    metrics.cmd_history(SimpleNamespace(raw=True))
    assert loads_strict(capsys.readouterr().out) == [{"values": [None] * 3}]


def test_dashboard(monkeypatch, capsys, numbers):
    from tokenpak.cli.commands import dashboard

    row = dict(zip(("cost_dollars", "saved_dollars", "request_rate"), numbers))
    monkeypatch.setattr(dashboard, "collect_dashboard_snapshot", lambda layout: row)
    assert run_cli(monkeypatch, capsys, "dashboard", "--json") == dict.fromkeys(row)


# Exercise the integer conversions before the JSON serializer, including the
# database and HTTP readers used by the registered CLI commands.
@pytest.fixture
def proxy_stats(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    payload = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("TOKENPAK_PORT", str(server.server_port))
    try:
        yield payload
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_cost_saved_tokens_live_nonfinite(monkeypatch, capsys, proxy_stats, value):
    proxy_stats["session"] = {"cost": 1.25, "cost_saved": 0.5, "saved_tokens": value}
    assert run_cli(monkeypatch, capsys, "cost", "--json") == {
        "section": "cost",
        "period": "daily",
        "available": False,
        "spent_usd": None,
        "live_session": {"cost_usd": 1.25, "cost_saved_usd": 0.5, "saved_tokens": None},
        "budget": {"daily": None, "monthly": None},
    }


def seed_rollup(tmp_path, monkeypatch, value, source):
    db = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_DB", str(db))
    with sqlite3.connect(db) as conn:
        columns = (
            "agent_id TEXT, host TEXT, model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cache_read_tokens INTEGER, "
            "cache_creation_tokens INTEGER, estimated_cost REAL, would_have_saved INTEGER"
        )
        conn.execute(f"CREATE TABLE requests (timestamp TEXT, {columns})")
        if source == "rollup_daily":
            conn.execute(f"CREATE TABLE rollup_daily (date TEXT, requests INTEGER, {columns})")
            conn.execute(
                "INSERT INTO rollup_daily VALUES "
                "(date('now'), 1, 'worker', 'local', 'claude-sonnet-4-6', 5, 2, 0, 0, 1.25, ?)",
                (value,),
            )
        else:
            conn.execute(
                "INSERT INTO requests VALUES "
                "(datetime('now'), 'worker', 'local', 'claude-sonnet-4-6', 5, 2, 0, 0, 1.25, ?)",
                (value,),
            )


@pytest.mark.parametrize("source", ["rollup_daily", "live_requests"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
def test_rollup_saved_live_nonfinite(monkeypatch, capsys, tmp_path, source, value, human):
    from tokenpak import _cli_core

    seed_rollup(tmp_path, monkeypatch, value, source)
    if human:
        monkeypatch.setattr(sys, "argv", ["tokenpak", "status", "--fleet"])
        _cli_core.main()
        output = capsys.readouterr().out
        assert "1 rows | 1 total requests | $1.25 total cost" in output
        assert "n/a" in output
    else:
        payload = run_cli(monkeypatch, capsys, "status", "--fleet", "--json")
        from datetime import datetime, timezone

        assert payload == {
            "since_days": 7,
            "source": source,
            "row_count": 1,
            "rows": [
                {
                    "date": datetime.now(timezone.utc).date().isoformat(),
                    "agent_id": "worker",
                    "host": "local",
                    "model": "claude-sonnet-4-6",
                    "requests": 1,
                    "input_tokens": 5,
                    "output_tokens": 2,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "estimated_cost": 1.25,
                    "would_have_saved": None,
                    "would_have_saved_unit": "tokens",
                    "would_have_saved_usd": None,
                    "saved_pct": "n/a",
                }
            ],
        }


@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
@pytest.mark.parametrize("value", [float("nan"), None, float("inf"), float("-inf")])
def test_rollup_saved_writer_nonfinite(capsys, value, human):
    from tokenpak.cli import _impl

    writer = _impl._print_fleet_table if human else _impl._print_fleet_json
    writer([{"estimated_cost": 1.25, "would_have_saved": value}], 7, False)
    output = capsys.readouterr().out
    if human:
        assert "1 rows | 0 total requests | $1.25 total cost" in output
        assert "n/a" in output
    else:
        row = loads_strict(output)["rows"][0]
        assert row["would_have_saved"] is None
        assert row["would_have_saved_usd"] is None
        assert row["saved_pct"] == "n/a"


@pytest.mark.parametrize("source", ["rollup_daily", "live_requests"])
def test_rollup_sqlite_nan(monkeypatch, capsys, tmp_path, source):
    seed_rollup(tmp_path, monkeypatch, float("nan"), source)
    payload = run_cli(monkeypatch, capsys, "status", "--fleet", "--json")
    # SQLite stores NaN as NULL; live aggregation's existing COALESCE is kept.
    assert payload["rows"][0]["would_have_saved"] == (None if source == "rollup_daily" else 0)


SAVED_VALUES = [
    pytest.param({}, 0, id="missing"),
    pytest.param({"would_have_saved": 0}, 0, id="zero"),
    pytest.param({"would_have_saved": -7}, -7, id="negative"),
    pytest.param({"would_have_saved": 7.9}, 7, id="fraction"),
    pytest.param({"would_have_saved": -7.9}, -7, id="negative-fraction"),
    pytest.param({"would_have_saved": True}, 1, id="true"),
    pytest.param({"would_have_saved": False}, 0, id="false"),
    pytest.param({"would_have_saved": "7"}, 7, id="text"),
    pytest.param({"would_have_saved": "0"}, 0, id="text-zero"),
    pytest.param({"would_have_saved": "-0"}, 0, id="text-negative-zero"),
    pytest.param({"would_have_saved": " 0 "}, 0, id="text-padded-zero"),
]


@pytest.mark.parametrize("fields,expected", SAVED_VALUES)
@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
def test_rollup_saved_preserved(capsys, fields, expected, human):
    from tokenpak.cli import _impl

    row = {"model": "claude-sonnet-4-6", "estimated_cost": 1.25, **fields}
    writer = _impl._print_fleet_table if human else _impl._print_fleet_json
    writer([row], 7, False)
    output = capsys.readouterr().out
    if human:
        assert "1 rows | 0 total requests | $1.25 total cost" in output
        assert "0.0%" in output
    else:
        assert loads_strict(output) == {
            "since_days": 7,
            "source": "rollup_daily",
            "row_count": 1,
            "rows": [
                {
                    "date": None,
                    "agent_id": None,
                    "host": None,
                    "model": "claude-sonnet-4-6",
                    "requests": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "estimated_cost": 1.25,
                    "would_have_saved": expected,
                    "would_have_saved_unit": "tokens",
                    "would_have_saved_usd": round(max(expected, 0) * 0.000003, 6),
                    "saved_pct": "0.0%",
                }
            ],
        }


@pytest.mark.parametrize("value", [None, [], {}, object(), "bad", "\ud800", "7.5"])
@pytest.mark.parametrize("field", ["cost", "cost_saved", "saved_tokens"])
def test_cost_scalar_defaults_preserved(monkeypatch, capsys, value, field):
    from tokenpak import _cli_core

    session = {"cost": 1.25, "cost_saved": 0.5, "saved_tokens": 7}
    session[field] = value
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda path: {"session": session})
    payload = run_cli(monkeypatch, capsys, "cost", "--json")
    expected = {"cost_usd": 1.25, "cost_saved_usd": 0.5, "saved_tokens": 7}
    key = {"cost": "cost_usd", "cost_saved": "cost_saved_usd", "saved_tokens": "saved_tokens"}[
        field
    ]
    expected[key] = (
        7.5 if value == "7.5" and field != "saved_tokens" else (0.0 if field == "cost" else None)
    )
    assert payload["live_session"] == expected


@pytest.mark.parametrize(
    "stats", [None, {}, {"session": None}, {"session": []}, {"session": {}}, {"session": "unknown"}]
)
def test_cost_absent_session_preserved(monkeypatch, capsys, stats):
    from tokenpak import _cli_core

    monkeypatch.setattr(_cli_core, "_proxy_get", lambda path: stats)
    assert run_cli(monkeypatch, capsys, "cost", "--json")["live_session"] is None


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, None),
        (-7, None),
        (7.9, 7),
        (-7.9, None),
        (True, None),
        (False, None),
        ("7", 7),
        ("0", None),
        ("-0", None),
        (" 0 ", None),
        (10**400, 10**400),
    ],
)
def test_cost_saved_conversion_preserved(monkeypatch, capsys, value, expected):
    from tokenpak import _cli_core

    monkeypatch.setattr(
        _cli_core, "_proxy_get", lambda path: {"session": {"cost": 1.25, "saved_tokens": value}}
    )
    assert run_cli(monkeypatch, capsys, "cost", "--json")["live_session"] == {
        "cost_usd": 1.25,
        "cost_saved_usd": None,
        "saved_tokens": expected,
    }


@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
@pytest.mark.parametrize("value", [[], {}, object(), "bad", "\ud800", "7.5"])
def test_rollup_saved_invalid_preserved(capsys, human, value):
    from tokenpak.cli import _impl

    writer = _impl._print_fleet_table if human else _impl._print_fleet_json
    with pytest.raises((TypeError, ValueError)):
        writer([{"would_have_saved": value}], 7, False)


@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
def test_rollup_large_saved(capsys, human):
    from tokenpak.cli import _impl

    writer = _impl._print_fleet_table if human else _impl._print_fleet_json
    writer([{"would_have_saved": 10**400, "estimated_cost": 1.25}], 7, False)
    output = capsys.readouterr().out
    if human:
        assert "n/a" in output
        assert "1 rows | 0 total requests | $1.25 total cost" in output
    else:
        row = loads_strict(output)["rows"][0]
        assert row["would_have_saved"] == 10**400
        assert row["would_have_saved_usd"] is None
        assert row["saved_pct"] == "n/a"


@pytest.mark.parametrize("field", ["cost", "cost_saved"])
@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_cost_large_float_input(monkeypatch, capsys, field, value):
    from tokenpak import _cli_core

    session = {"cost": 1.25, "cost_saved": 0.5, "saved_tokens": 7}
    session[field] = value
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda path: {"session": session})
    result = run_cli(monkeypatch, capsys, "cost", "--json")["live_session"]
    assert result["cost_usd" if field == "cost" else "cost_saved_usd"] is None
    assert result["saved_tokens"] == 7


@pytest.mark.parametrize("value", [10**400, -(10**400)])
@pytest.mark.parametrize("human", [False, True], ids=["json", "human"])
def test_rollup_large_cost(capsys, value, human):
    from tokenpak.cli import _impl

    writer = _impl._print_fleet_table if human else _impl._print_fleet_json
    writer([{"estimated_cost": value}], 7, False)
    output = capsys.readouterr().out
    if human:
        assert "1 rows | 0 total requests" in output
    else:
        assert loads_strict(output)["rows"][0]["estimated_cost"] is None


@pytest.mark.parametrize("field", ["cost", "cost_saved", "saved_tokens"])
def test_cost_missing_scalar_preserved(monkeypatch, capsys, field):
    from tokenpak import _cli_core

    session = {"cost": 1.25, "cost_saved": 0.5, "saved_tokens": 7}
    del session[field]
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda path: {"session": session})
    expected = {"cost_usd": 1.25, "cost_saved_usd": 0.5, "saved_tokens": 7}
    key = {"cost": "cost_usd", "cost_saved": "cost_saved_usd", "saved_tokens": "saved_tokens"}[
        field
    ]
    expected[key] = 0.0 if field == "cost" else None
    assert run_cli(monkeypatch, capsys, "cost", "--json")["live_session"] == expected


@pytest.mark.parametrize("cost", [0, -1.25, 1.25, True, False, "1.25", "0", "-0", " 0 "])
def test_rollup_cost_conversion_preserved(capsys, cost):
    from tokenpak.cli import _impl

    _impl._print_fleet_json([{"estimated_cost": cost}], 7, False)
    assert loads_strict(capsys.readouterr().out)["rows"][0]["estimated_cost"] == float(cost)


@pytest.mark.parametrize("source", [False, True])
def test_rollup_empty_preserved(capsys, source):
    from tokenpak.cli import _impl

    _impl._print_fleet_json([], 7, source)
    assert loads_strict(capsys.readouterr().out) == {
        "since_days": 7,
        "source": "live_requests" if source else "rollup_daily",
        "row_count": 0,
        "rows": [],
    }
    _impl._print_fleet_table([], 7, source)
    assert "No data found." in capsys.readouterr().out


@pytest.mark.parametrize("value", ["\ud800", [], {}, None, True, 0, -1.25, 10**400])
def test_rollup_passthrough_preserved(capsys, value):
    from tokenpak.cli import _impl

    # These columns are copied by the JSON writer without numeric coercion.
    fields = (
        "date",
        "agent_id",
        "host",
        "requests",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
    )
    _impl._print_fleet_json([dict.fromkeys(fields, value)], 7, False)
    output = capsys.readouterr().out
    output.encode("utf-8")
    row = loads_strict(output)["rows"][0]
    assert {key: row[key] for key in fields} == dict.fromkeys(fields, value)


def test_rollup_large_saved_zero_cost_human_preserved(capsys):
    from tokenpak.cli import _impl

    _impl._print_fleet_table([{"would_have_saved": 10**400}], 7, False)
    assert "TBD" in capsys.readouterr().out


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("default_value", [False, True])
def test_strict_encoder_rejections_preserved(stream, default_value):
    from tokenpak import _json_output

    value = object() if default_value else {float("inf"): 1}
    options = {"default": lambda value: float("inf")} if default_value else {}
    with pytest.raises(ValueError, match="Out of range float values"):
        if stream:
            _json_output.dump(value, io.StringIO(), **options)
        else:
            _json_output.dumps(value, **options)


def test_strict_stream_write_failure_preserved():
    from tokenpak import _json_output

    class Unwritable:
        def write(self, value):
            raise OSError("output unavailable")

    with pytest.raises(OSError, match="output unavailable"):
        _json_output.dump({"value": 1}, Unwritable())
