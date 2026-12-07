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
