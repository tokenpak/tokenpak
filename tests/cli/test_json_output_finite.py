"""Machine-readable CLI output uses null for non-finite floats."""

import io
import json
import sqlite3
import urllib.request
from datetime import datetime
from types import SimpleNamespace

import pytest

from tests.json_strict import loads_strict

NONFINITE = [float("nan"), float("inf"), float("-inf")]
HUGE = 10**400


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))


def printed(capsys):
    return loads_strict(capsys.readouterr().out)


# -- the shared writer --------------------------------------------------------


@pytest.mark.parametrize(("opening", "closing"), [("[", "]"), ('{"nested":', "}")])
@pytest.mark.parametrize(("leaf", "expected_leaf"), [("0", "0"), ("Infinity", "null")])
def test_raw_formatter_keeps_deep_containers(opening, closing, leaf, expected_leaf):
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    payload = {"value": json.loads(opening * 650 + leaf + closing * 650)}
    expected = {"value": json.loads(opening * 650 + expected_leaf + closing * 650)}
    assert formatter.raw(payload) == json.dumps(expected, indent=2, sort_keys=True)


def test_raw_formatter_writes_null(capsys):
    from tokenpak._formatting import OutputFormatter, OutputMode

    formatter = OutputFormatter("Status", mode=OutputMode.RAW)
    shared = [1.5, *NONFINITE]
    payload = {"list": shared, "tuple": tuple(shared), "again": shared, "text": "NaN", "n": HUGE}
    row = [1.5, None, None, None]
    assert loads_strict(formatter.raw(payload)) == {
        "list": row,
        "tuple": row,
        "again": row,
        "text": "NaN",
        "n": HUGE,
    }
    assert shared[1] != shared[1]  # The payload of the caller is not changed.


@pytest.mark.parametrize("container", [dict, list])
def test_circular_reference_is_a_value_error(container):
    from tokenpak import _json_output

    cycle = container()
    if isinstance(cycle, dict):
        cycle["cycle"] = cycle
    else:
        cycle.append(cycle)
    with pytest.raises(ValueError, match="Circular reference detected"):
        _json_output.dumps({"value": cycle})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("default_value", [False, True])
def test_strict_encoder_still_refuses(stream, default_value):
    from tokenpak import _json_output

    value = object() if default_value else {float("inf"): 1}
    options = {"default": lambda value: float("inf")} if default_value else {}
    with pytest.raises(ValueError, match="Out of range float values"):
        if stream:
            _json_output.dump(value, io.StringIO(), **options)
        else:
            _json_output.dumps(value, **options)


# -- the reports --------------------------------------------------------------


@pytest.mark.parametrize("full", [False, True], ids=["json", "full-raw"])
def test_status(monkeypatch, capsys, full):
    from tokenpak.cli.commands import status

    monkeypatch.setattr(status, "_fetch", lambda url: {"values": NONFINITE})
    monkeypatch.setattr(status, "_calculate_fleet_savings", lambda **kwargs: {})
    monkeypatch.setattr(status, "_query_tip_cache_attribution", lambda **kwargs: {})
    monkeypatch.setattr(status, "_session_economics_json", lambda proxy: {})
    if full:
        status.run_full(raw=True)
        health = printed(capsys)["health"]
    else:
        status.run(as_json=True)
        health = printed(capsys)["proxy"]["health"]
    assert health == {"values": [None] * 3}


@pytest.mark.parametrize("mode", ["summary", "by_model", "by_agent", "model"])
def test_cost(monkeypatch, capsys, mode):
    from tokenpak.cli.commands import cost

    row = dict(zip(("cost_usd", "input_cost_usd", "output_cost_usd"), NONFINITE))
    monkeypatch.setattr(cost, "query_summary", lambda *args, **kwargs: row)
    monkeypatch.setattr(cost, "query_by_model", lambda period: [row])
    monkeypatch.setattr(cost, "query_by_agent", lambda period: [row])
    cost.run_cost_cmd(SimpleNamespace(raw=True, **{mode: "example" if mode == "model" else True}))
    expected = dict.fromkeys(row)
    assert printed(capsys) == ([expected] if mode in {"by_model", "by_agent"} else expected)


def test_budget_status(monkeypatch, capsys):
    from tokenpak.cli.commands import budget

    nan, positive, negative = NONFINITE
    spent = {"daily": positive, "monthly": negative}
    monkeypatch.setattr(budget, "_load_config", lambda: {"alert_at_percent": nan})
    monkeypatch.setattr(budget, "_get_spent", lambda period, snapshot=None: spent[period])
    budget.print_budget_status(raw=True)
    payload = printed(capsys)
    assert payload["daily"]["alert_at_percent"] is None
    assert payload["daily"]["spent_usd"] is None
    assert payload["monthly"]["spent_usd"] is None


@pytest.mark.parametrize(
    ("command", "source", "is_list"),
    [
        ("alerts", "_get_recent_budget_alerts", True),
        ("history", "_budget_history", True),
        ("forecast", "_budget_forecast", False),
    ],
)
def test_budget_report(monkeypatch, capsys, command, source, is_list):
    from tokenpak.cli.commands import budget

    row = dict(zip(("a", "b", "c"), NONFINITE))
    monkeypatch.setattr(budget, "_load_config", dict)
    monkeypatch.setattr(budget, source, lambda *args, **kwargs: [row] if is_list else row)
    getattr(budget, f"print_budget_{command}")(raw=True)
    expected = dict.fromkeys(row)
    assert printed(capsys) == ([expected] if is_list else expected)


def test_last(monkeypatch, capsys):
    from tokenpak.cli.commands import last

    request = dict(zip(("tokens_saved", "percent_saved", "cost_saved"), NONFINITE))
    response = json.dumps({"request": request}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(response))
    last.run(json_output=True)
    assert printed(capsys)["request"] == dict.fromkeys(request)


def test_metrics(monkeypatch, capsys):
    from tokenpak.cli.commands import metrics
    from tokenpak.telemetry import anon_metrics

    store = SimpleNamespace(daily_summary=lambda days: [{"values": NONFINITE}])
    monkeypatch.setattr(anon_metrics, "get_store", lambda: store)
    metrics.cmd_history(SimpleNamespace(raw=True))
    assert printed(capsys) == [{"values": [None] * 3}]


def test_dashboard(monkeypatch, capsys):
    from tokenpak.cli.commands import dashboard

    row = dict(zip(("cost_dollars", "saved_dollars", "request_rate"), NONFINITE))
    monkeypatch.setattr(dashboard, "collect_dashboard_snapshot", lambda layout: row)
    dashboard.run_dashboard(json_export=True)
    assert printed(capsys) == dict.fromkeys(row)


# -- status --fleet, from the database to the output --------------------------


def seed(db, source, *, cost=1.25, saved=0):
    columns = (
        "agent_id TEXT, host TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
        "cache_read_tokens INTEGER, cache_creation_tokens INTEGER, estimated_cost REAL, "
        "would_have_saved INTEGER"
    )
    row = ("worker", "local", "claude-sonnet-4-6", 5, 2, 0, 0, cost, saved)
    now = datetime.now()
    conn = sqlite3.connect(db)
    conn.execute(f"CREATE TABLE requests (timestamp TEXT, {columns})")
    marks = ", ".join("?" * len(row))
    if source == "rollup_daily":
        conn.execute(f"CREATE TABLE rollup_daily (date TEXT, requests INTEGER, {columns})")
        conn.execute(
            f"INSERT INTO rollup_daily VALUES (?, 1, {marks})", (now.date().isoformat(), *row)
        )
    else:
        conn.execute(f"INSERT INTO requests VALUES (?, {marks})", (now.isoformat(), *row))
    conn.commit()
    conn.close()


def fleet(capsys, db, as_json):
    from tokenpak.cli.commands import status

    status.run(fleet=True, as_json=as_json, db_path=str(db))
    return capsys.readouterr().out


@pytest.mark.parametrize("source", ["rollup_daily", "live_requests"])
@pytest.mark.parametrize("value", NONFINITE[1:])
@pytest.mark.parametrize("field", ["cost", "saved"])
def test_fleet_nonfinite(capsys, tmp_path, source, value, field):
    db = tmp_path / "monitor.db"
    seed(db, source, **{field: value})
    payload = loads_strict(fleet(capsys, db, True))
    assert payload["source"] == source
    (row,) = payload["rows"]
    assert row["estimated_cost"] == (None if field == "cost" else 1.25)
    assert row["would_have_saved"] == (0 if field == "cost" else None)
    assert row["saved_pct"] == "n/a"
    table = fleet(capsys, db, False)
    total = "n/a" if field == "cost" else "$1.25"
    assert f"1 rows | 1 total requests | {total} total cost" in table


@pytest.mark.parametrize("field", ["cost", "saved"])
def test_fleet_null_in_rollup(capsys, tmp_path, field):
    # SQLite stores NaN as NULL.
    db = tmp_path / "monitor.db"
    seed(db, "rollup_daily", **{field: float("nan")})
    (row,) = loads_strict(fleet(capsys, db, True))["rows"]
    assert row["estimated_cost" if field == "cost" else "would_have_saved"] is None
    assert row["saved_pct"] == "n/a"
    assert "n/a" in fleet(capsys, db, False)


@pytest.mark.parametrize(
    ("fields", "saved", "pct"),
    [
        ({}, 0, "0.0%"),
        ({"would_have_saved": -7}, -7, "0.0%"),
        ({"would_have_saved": 7.9}, 7, "0.0%"),
        ({"would_have_saved": "7"}, 7, "0.0%"),
        ({"would_have_saved": 1_000_000, "estimated_cost": 3.0}, 1_000_000, "50.0%"),
        ({"would_have_saved": 7, "estimated_cost": 0}, 7, "TBD"),
        ({"would_have_saved": HUGE}, HUGE, "n/a"),
    ],
)
def test_fleet_savings_values(capsys, fields, saved, pct):
    from tokenpak.cli import _impl

    row = {"model": "claude-sonnet-4-6", "estimated_cost": 1.25, **fields}
    _impl._print_fleet_json([row], 7, False)
    (out,) = printed(capsys)["rows"]
    assert out["estimated_cost"] == row["estimated_cost"]
    assert (out["would_have_saved"], out["saved_pct"]) == (saved, pct)
    assert out["would_have_saved_usd"] == (
        None if saved == HUGE else round(max(saved, 0) * 0.000003, 6)
    )
    _impl._print_fleet_table([row], 7, False)
    assert pct in capsys.readouterr().out


@pytest.mark.parametrize("cost", [HUGE, -HUGE])
def test_fleet_cost_beyond_float(capsys, cost):
    from tokenpak.cli import _impl

    _impl._print_fleet_json([{"estimated_cost": cost}], 7, False)
    assert printed(capsys)["rows"][0]["estimated_cost"] is None
    _impl._print_fleet_table([{"estimated_cost": cost}], 7, False)
    assert "n/a total cost" in capsys.readouterr().out


@pytest.mark.parametrize("value", [[], {}, "bad", "7.5"])
def test_fleet_invalid_savings_still_raise(value):
    from tokenpak.cli import _impl

    with pytest.raises((TypeError, ValueError)):
        _impl._print_fleet_json([{"would_have_saved": value}], 7, False)
