"""Tests for OSS budget intelligence: burn rate, ETA, trend, suggestions."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import tokenpak
from tokenpak._cli_core import main
from tokenpak.cli.commands.budget import (
    _calc_burn_rate,
    _calc_depletion_eta,
    _generate_suggestions,
    print_budget_intelligence,
    run_budget_cmd,
)
from tokenpak.models import _registry


@pytest.fixture(autouse=True)
def isolated_oss_home(tmp_path, monkeypatch):
    """Keep command state and license discovery inside a disposable home."""
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_LICENSE_FILE"):
        monkeypatch.delenv(key, raising=False)


def test_budget_intelligence_cli_raw(tmp_path, monkeypatch, capsys):
    (tmp_path / "budget_config.yaml").write_text("monthly_limit_usd: 42\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["tokenpak", "budget", "intelligence", "--raw"])

    main()

    captured = capsys.readouterr()
    assert not captured.err
    result = json.loads(captured.out)
    assert result["monthly_budget_usd"] == 42
    assert result["spent_mtd_usd"] == 0
    assert result["remaining_usd"] == 42


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_history(n_days: int, daily_cost: float) -> list[dict]:
    """Synthetic daily history with fixed cost per day."""
    today = date.today()
    return [
        {"day": (today - timedelta(days=i)).isoformat(), "requests": 10, "cost_usd": daily_cost}
        for i in range(n_days - 1, -1, -1)
    ]


# ---------------------------------------------------------------------------
# Burn rate calculation
# ---------------------------------------------------------------------------


def test_burn_rate_daily_avg():
    """Daily avg from 7d history should equal total / days."""
    history_7d = _make_history(7, 1.00)  # $1/day → avg = $1
    history_30d = _make_history(30, 1.00)
    with patch(
        "tokenpak.cli.commands.budget._budget_history",
        side_effect=lambda days=30: history_7d if days == 7 else history_30d,
    ):
        burn = _calc_burn_rate()
    assert abs(burn["daily_avg_7d"] - 1.0) < 0.001
    assert abs(burn["weekly_avg"] - 7.0) < 0.001


def test_burn_rate_trend_increasing():
    """If last 7d spend is higher than prior 7d, trend should be positive."""
    today = date.today()

    # Last 7 days: $2/day; Prior 7 days: $1/day
    def fake_history(days=30):
        rows = []
        for i in range(days - 1, -1, -1):
            d = today - timedelta(days=i)
            cost = 2.0 if i < 7 else 1.0
            rows.append({"day": d.isoformat(), "requests": 5, "cost_usd": cost})
        return rows

    with patch("tokenpak.cli.commands.budget._budget_history", side_effect=fake_history):
        burn = _calc_burn_rate()
    assert burn["trend_7d_pct"] > 0, "Trend should be positive (increasing spend)"


def test_burn_rate_trend_decreasing():
    """If last 7d spend is lower than prior 7d, trend should be negative."""
    today = date.today()

    def fake_history(days=30):
        rows = []
        for i in range(days - 1, -1, -1):
            d = today - timedelta(days=i)
            cost = 0.50 if i < 7 else 2.0
            rows.append({"day": d.isoformat(), "requests": 5, "cost_usd": cost})
        return rows

    with patch("tokenpak.cli.commands.budget._budget_history", side_effect=fake_history):
        burn = _calc_burn_rate()
    assert burn["trend_7d_pct"] < 0, "Trend should be negative (decreasing spend)"


# ---------------------------------------------------------------------------
# ETA calculation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("day", [9, 10])
def test_eta_calculation_correct(day):
    """ETA should reflect remaining spend and display the day without padding."""
    burn = {
        "daily_avg_7d": 2.0,
        "trend_7d_pct": 0.0,
        "weekly_avg": 14.0,
        "monthly_projection": 60.0,
        "last7_total": 14.0,
        "prior7_total": 14.0,
        "today_usd": 2.0,
    }
    monthly_limit = 50.0
    with (
        patch("tokenpak.cli.commands.budget._get_spent", return_value=10.0),
        patch("tokenpak.cli.commands.budget.date") as budget_date,
    ):
        budget_date.today.return_value = date(2026, 2, day) - timedelta(days=20)
        eta = _calc_depletion_eta(monthly_limit, burn)
    # remaining = 40, daily = 2.0 → 20 days
    assert eta == {
        "days_remaining": 20.0,
        "eta_date": f"{date(2026, 2, day):%b} {day}",
        "eta_iso": f"2026-02-{day:02d}",
        "remaining_usd": 40.0,
    }


def test_eta_returns_none_when_no_limit():
    """Without a monthly limit, ETA should be None."""
    burn = {"daily_avg_7d": 1.0, "trend_7d_pct": 0.0}
    eta = _calc_depletion_eta(None, burn)
    assert eta is None


def test_eta_zero_burn_rate():
    """Zero burn rate should not raise, should return days_remaining=None."""
    burn = {"daily_avg_7d": 0.0, "trend_7d_pct": 0.0}
    with patch("tokenpak.cli.commands.budget._get_spent", return_value=5.0):
        eta = _calc_depletion_eta(50.0, burn)
    assert eta is not None
    assert eta["days_remaining"] is None


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


def test_suggestions_generated_for_expensive_model():
    """Expensive model in breakdown should trigger a switch suggestion."""
    burn = {"daily_avg_7d": 0.50, "trend_7d_pct": 5.0}
    model_breakdown = [
        {"model": "claude-sonnet-4-6", "requests": 100, "total_cost": 3.50, "daily_avg": 0.50}
    ]
    suggestions = _generate_suggestions(burn, model_breakdown)
    assert len(suggestions) >= 1
    assert any("haiku" in s.lower() for s in suggestions)


def test_suggestions_trend_warning():
    """High trend spike should generate a warning suggestion."""
    burn = {"daily_avg_7d": 0.10, "trend_7d_pct": 35.0}
    suggestions = _generate_suggestions(burn, [])
    assert any("35.0%" in s or "trend" in s.lower() or "up" in s.lower() for s in suggestions)


def test_suggestions_max_three():
    """Never return more than 3 suggestions."""
    burn = {"daily_avg_7d": 1.0, "trend_7d_pct": 50.0}
    model_breakdown = [
        {"model": f"claude-opus-{i}", "requests": 50, "total_cost": 2.0, "daily_avg": 0.30}
        for i in range(10)
    ]
    suggestions = _generate_suggestions(burn, model_breakdown)
    assert len(suggestions) <= 3


# ---------------------------------------------------------------------------
# print_budget_intelligence — available without a license
# ---------------------------------------------------------------------------


def test_intelligence_without_license_or_history(capsys):
    print_budget_intelligence()
    out = capsys.readouterr().out
    assert "Budget Intelligence" in out
    assert "not set" in out
    assert "$0.0000/day" in out
    assert "No suggestions" in out

    print_budget_intelligence(raw=True)
    data = json.loads(capsys.readouterr().out)
    assert data["monthly_budget_usd"] is None
    assert data["spent_mtd_usd"] == 0
    assert data["remaining_usd"] is None
    assert data["burn_rate"] == {"daily_avg_7d": 0.0, "weekly_avg": 0.0, "monthly_projection": 0.0}
    assert data["depletion_eta"] is None
    assert data["trend_7d_pct"] == 0
    assert data["suggestions"] == []


def test_intelligence_json_output(capsys):
    """--json mode should produce parseable JSON with required keys."""
    burn = {
        "daily_avg_7d": 1.0,
        "weekly_avg": 7.0,
        "monthly_projection": 30.0,
        "trend_7d_pct": 5.0,
        "last7_total": 7.0,
        "prior7_total": 6.65,
        "today_usd": 1.0,
    }
    with (
        patch("tokenpak.cli.commands.budget._load_config", return_value={"monthly_limit_usd": 50}),
        patch("tokenpak.cli.commands.budget._get_spent", return_value=10.0),
        patch("tokenpak.cli.commands.budget._calc_burn_rate", return_value=burn),
        patch("tokenpak.cli.commands.budget._get_model_daily_avg", return_value=[]),
        patch("tokenpak.cli.commands.budget.date") as budget_date,
        patch(
            "tokenpak.cli.commands.budget._generate_suggestions", return_value=["test suggestion"]
        ),
    ):
        budget_date.today.return_value = date(2026, 1, 1)
        print_budget_intelligence(raw=True)
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["monthly_budget_usd"] == 50
    assert data["spent_mtd_usd"] == 10
    assert data["remaining_usd"] == 40
    assert data["burn_rate"] == {"daily_avg_7d": 1.0, "weekly_avg": 7.0, "monthly_projection": 30.0}
    assert data["depletion_eta"] == {
        "days_remaining": 40.0,
        "eta_date": f"{date(2026, 2, 10):%b} 10",
        "eta_iso": "2026-02-10",
        "remaining_usd": 40.0,
    }
    assert data["suggestions"] == ["test suggestion"]
    assert data["trend_7d_pct"] == 5.0


_BUDGET_CHILD = """
import sys
from pathlib import Path
from types import SimpleNamespace
from tokenpak.cli.commands.budget import run_budget_cmd
from tokenpak.models import _registry

_registry._SEED_CATALOG_PATH = Path(sys.argv[1])
_registry._instance = _registry.ModelRegistry()
run_budget_cmd(SimpleNamespace(budget_cmd="intelligence", raw=True))
"""


def _run_budget_with_catalog(
    tmp_path, monkeypatch, capsys, models, requested=(("gpt-source-1", 7.0),), in_child=False
):
    for row in models.values():
        if isinstance(row, dict):
            row["provider"] = "openai"
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"models": models}), encoding="utf-8")
    if not in_child:
        monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", catalog)
        monkeypatch.setattr(_registry, "_instance", _registry.ModelRegistry())

    db = tmp_path / "monitor.db"
    if not db.exists():
        monkeypatch.setenv("TOKENPAK_DB", str(db))
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE requests (model TEXT, timestamp TEXT, estimated_cost REAL)")
            conn.executemany(
                "INSERT INTO requests VALUES (?, ?, ?)",
                [(model, date.today().isoformat(), cost) for model, cost in requested],
            )
        conn.close()

    if in_child:
        return json.loads(_run_child(_BUDGET_CHILD, [catalog]))["suggestions"]
    run_budget_cmd(SimpleNamespace(budget_cmd="intelligence", raw=True))
    return json.loads(capsys.readouterr().out)["suggestions"]


@pytest.mark.parametrize(
    ("status_fields", "eligible"),
    [
        ({}, True),
        ({"price_status": None}, True),
        ({"price_status": "official"}, True),
        ({"price_status": "historical"}, True),
        ({"price_status": "estimate"}, False),
        ({"price_status": "Official"}, False),
        ({"price_status": "HISTORICAL"}, False),
        ({"price_status": "Estimate"}, False),
        ({"price_status": "estimated"}, False),
        ({"price_status": "historic"}, False),
        ({"price_status": "official_estimate"}, False),
        ({"price_status": " official"}, False),
        ({"price_status": "historical "}, False),
        ({"price_status": ""}, False),
        ({"price_status": True}, False),
        ({"price_status": False}, False),
        ({"price_status": 0}, False),
        ({"price_status": 1}, False),
        ({"price_status": 1.5}, False),
        ({"price_status": []}, False),
        ({"price_status": ["official"]}, False),
        ({"price_status": {}}, False),
    ],
)
def test_budget_candidate_price_status(tmp_path, monkeypatch, capsys, status_fields, eligible):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20, "price_status": "estimate"},
        "gpt-tested-1": {"tier": 2, "input": 8, "output": 18, **status_fields},
    }
    suggestions = _run_budget_with_catalog(tmp_path, monkeypatch, capsys, models)
    if eligible:
        assert len(suggestions) == 1 and "→ gpt-tested-1 " in suggestions[0]
        return

    models["gpt-eligible-1"] = {"tier": 2, "input": 5, "output": 10}
    with_fallback = _run_budget_with_catalog(tmp_path, monkeypatch, capsys, models)
    assert not any(suggestion.startswith("Switch ") for suggestion in suggestions)
    assert with_fallback == [
        "Switch gpt-source-1 → gpt-eligible-1 on low-priority queries (-$0.50/day)"
    ]


@pytest.mark.parametrize(
    "case", ["retired", "negative-savings", "missing-rate", "bad-retirement", "oversized-source"]
)
def test_budget_intelligence_suggests_an_eligible_model(tmp_path, monkeypatch, capsys, case):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20},
        "gpt-rejected-1": {"tier": 2, "input": 8, "output": 18},
        "gpt-eligible-1": {"tier": 2, "input": 5, "output": 10},
    }
    if case == "retired":
        models["gpt-rejected-1"]["retired_on"] = "2000-01-01"
    elif case == "negative-savings":
        models["gpt-rejected-1"]["input"] = 12
    elif case == "missing-rate":
        del models["gpt-rejected-1"]["output"]
    elif case == "bad-retirement":
        models["gpt-rejected-1"]["retired_on"] = "2027-02-29"
    elif case == "oversized-source":
        models["gpt-source-1"]["input"] = 10**310
        models["gpt-rejected-1"].update(input=10**309, output=21)
        models["gpt-eligible-1"]["input"] = 0.5
    suggestions = _run_budget_with_catalog(tmp_path, monkeypatch, capsys, models)
    if case == "oversized-source":
        assert not any("Switch" in suggestion for suggestion in suggestions)
        return
    assert suggestions == [
        "Switch gpt-source-1 → gpt-eligible-1 on low-priority queries (-$0.50/day)"
    ]


_NO_TIER = object()
# A catalog tier is a whole number from 1 (budget) to 4 (frontier).
_TIER_SHAPES = [
    _NO_TIER,
    None,
    "2",
    "",
    [],
    {},
    1.0,
    2.0,
    2.5,
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    0,
    -1,
    5,
    10**18,
    10**400,
    1,
    2,
    3,
    4,
]
_TIER_IDS = [
    "missing",
    "null",
    "text",
    "empty-text",
    "list",
    "object",
    "float-1",
    "float-2",
    "fraction",
    "nan",
    "inf",
    "-inf",
    "true",
    "false",
    "zero",
    "negative",
    "above-frontier",
    "oversized",
    "oversized-float-overflow",
    "valid-1",
    "valid-2",
    "valid-3",
    "valid-4",
]


def _with_tier(row, tier):
    if tier is not _NO_TIER:
        row["tier"] = tier
    return row


def _is_tier(value, *tiers):
    return type(value) is int and value in tiers


# A source tier this large made the suggestion search count down from it one
# tier at a time and never return, so these cases run in a child process.
_OVERSIZED_TIERS = (10**18, 10**400)
# Time a child process may take to start Python and run the command.
_CHILD_SECONDS = 15


def _is_oversized(tier):
    return type(tier) is int and tier in _OVERSIZED_TIERS


def _run_child(script, args, seconds=_CHILD_SECONDS):
    """Run *script* in a child Python process and return what it prints.

    A call that never returns cannot be stopped in a thread, and a pytest
    timeout on Windows ends the whole run, so a child that runs longer than
    *seconds* is killed and reaped and the test fails.
    """
    root = Path(tokenpak.__file__).resolve().parents[1]
    path = os.pathsep.join(filter(None, (str(root), os.environ.get("PYTHONPATH"))))
    child = subprocess.Popen(
        [sys.executable, "-c", script, *map(str, args)],
        cwd=root,
        env={**os.environ, "PYTHONPATH": path, "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    try:
        out, err = child.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        out, err = None, None
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert child.poll() is not None
    assert out is not None, f"the command did not finish within {seconds}s; the child was killed"
    assert child.returncode == 0, err
    return out


@pytest.mark.parametrize("tier", _TIER_SHAPES, ids=_TIER_IDS)
def test_budget_source_tier(tmp_path, monkeypatch, capsys, tier):
    models = {
        "gpt-source-1": _with_tier({"input": 10, "output": 20}, tier),
        "gpt-valid-source-1": {"tier": 3, "input": 10, "output": 20},
        "gpt-eligible-1": {"tier": 1, "input": 5, "output": 10},
    }
    requested = (("gpt-source-1", 7.0), ("gpt-valid-source-1", 3.5))
    suggestions = _run_budget_with_catalog(
        tmp_path, monkeypatch, capsys, models, requested, in_child=_is_oversized(tier)
    )
    neighbour = "Switch gpt-valid-source-1 → gpt-eligible-1 on low-priority queries (-$0.25/day)"
    tested = "Switch gpt-source-1 → gpt-eligible-1 on low-priority queries (-$0.50/day)"
    switches = [suggestion for suggestion in suggestions if suggestion.startswith("Switch ")]
    assert switches == ([tested, neighbour] if _is_tier(tier, 2, 3, 4) else [neighbour])


@pytest.mark.parametrize("tier", _TIER_SHAPES, ids=_TIER_IDS)
def test_budget_candidate_tier(tmp_path, monkeypatch, capsys, tier):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20},
        # Priced above the eligible row, so it wins tier 2 when its tier is 2.
        "gpt-tested-1": _with_tier({"input": 8, "output": 16}, tier),
        "gpt-eligible-1": {"tier": 2, "input": 5, "output": 10},
    }
    suggestions = _run_budget_with_catalog(tmp_path, monkeypatch, capsys, models)
    if _is_tier(tier, 2):
        expected = "Switch gpt-source-1 → gpt-tested-1 on low-priority queries (-$0.20/day)"
    else:
        expected = "Switch gpt-source-1 → gpt-eligible-1 on low-priority queries (-$0.50/day)"
    assert [s for s in suggestions if s.startswith("Switch ")] == [expected]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("row", v) for v in (None, 5, 1.5, True, "gpt-eligible-1", [], [{"tier": 2}])),
        *(("aliases", v) for v in (None, 5, 1.5, True, "abc", {}, {"a": 1})),
        *(("alias", v) for v in (None, 5, 1.5, float("nan"), True, "", [], ["x"], {"a": 1})),
    ],
)
def test_budget_suggestion_survives_malformed_catalog_parts(
    tmp_path, monkeypatch, capsys, field, value
):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20},
        "gpt-tested-1": {"tier": 2, "input": 4, "output": 8, "aliases": ["gpt-tested-alias"]},
        "gpt-eligible-1": {"tier": 2, "input": 5, "output": 10, "aliases": ["gpt-eligible-alias"]},
    }
    if field == "row":
        models["gpt-tested-1"] = value
    elif field == "aliases":
        models["gpt-tested-1"]["aliases"] = value
    else:
        models["gpt-tested-1"]["aliases"].append(value)
    suggestions = _run_budget_with_catalog(tmp_path, monkeypatch, capsys, models)
    assert [s for s in suggestions if s.startswith("Switch ")] == [
        "Switch gpt-source-1 → gpt-eligible-1 on low-priority queries (-$0.50/day)"
    ]
    assert _registry.get_registry().resolve("gpt-eligible-alias").model_id == "gpt-eligible-1"
