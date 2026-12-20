"""Tests for tokenpak optimize command."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import tokenpak
from tokenpak.cli.commands.optimize import run_optimize
from tokenpak.models import _registry


@pytest.fixture(autouse=True)
def isolated_oss_home(tmp_path, monkeypatch):
    """Keep command state and license discovery inside a disposable home."""
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_LICENSE_FILE"):
        monkeypatch.delenv(key, raising=False)


PROXY = "tokenpak.cli.commands.optimize._proxy_get"
MILLION = 1_000_000


def review(capsys, session=None, **options):
    """What the command says. Only the proxy is replaced."""
    with patch(PROXY, return_value=session) as proxy:
        run_optimize(**options)
    proxy.assert_called_once_with("/stats/session")
    text = capsys.readouterr().out
    if options.get("as_json"):
        return json.loads(text)
    return [" ".join(line.split()) for line in text.splitlines()]


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Write rows to the request ledger. Each row starts one minute before now."""
    path = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_DB", str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp TEXT, model TEXT, status_code INTEGER,"
            " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
            " cache_creation_tokens INTEGER, cache_creation_ephemeral_1h_tokens INTEGER,"
            " cache_creation_ephemeral_5m_tokens INTEGER, estimated_cost REAL)"
        )

    def add(model, *tokens, count=1, age=timedelta(minutes=1), status=200):
        row = [(datetime.now() - age).isoformat(), model, status, *tokens, *[0] * 6][:9]
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executemany(
                "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 99.0)", [row] * count
            )

    return add


NOTHING = {
    "current_model": None,
    "requests": None,
    "count_sources": None,
    "cost_per_request": None,
    "avg_input_tokens": None,
    "avg_cache_read_tokens": None,
    "avg_cache_creation_tokens": None,
    "avg_output_tokens": None,
    "best_alternative": None,
    "alt_cost_per_request": None,
    "alt_savings_pct": None,
    "alt_reason": None,
}


def test_nothing_is_measured_without_a_proxy_and_a_ledger(capsys):
    assert review(capsys, as_json=True) == {
        "compression": {"current_pct": None, "tokens_raw": None, "tokens_saved": None},
        "model": NOTHING,
        "redundancy": None,
        "recommendations": [],
    }
    lines = review(capsys)
    assert "Removed by compression: not available (no proxy, or no request yet)" in lines
    assert "Most used model: not available (no answered request in the ledger)" in lines
    assert not any("$" in line or "%" in line for line in lines)


@pytest.mark.parametrize(
    ("raw", "saved", "share"),
    [
        (10_000, 0, 0.0),
        (10_000, 2_500, 25.0),
        (10_000, 5_000, 50.0),
        (0, 0, None),
        ("10000", 2_500, None),
        (10_000, None, None),
        (-1, 5, None),
        (True, True, None),
    ],
)
def test_the_share_that_compression_removed(capsys, raw, saved, share):
    """Without a guess of how much more it could remove."""
    session = {"tokens_raw": raw, "tokens_saved": saved}
    found = review(capsys, session, as_json=True)
    assert found["compression"]["current_pct"] == share
    assert set(found["compression"]) == {"current_pct", "tokens_raw", "tokens_saved"}
    lines = review(capsys, session)
    expected = (
        "not available (no proxy, or no request yet)"
        if share is None
        else f"{saved:,} of {raw:,} input tokens ({share}%, estimated from the text)"
    )
    assert f"Removed by compression: {expected}" in lines


@pytest.mark.parametrize(
    ("session", "cost"),
    [
        ({"session_requests": 5, "total_cost": 0.25}, 0.05),
        ({"session_requests": 5, "refused_requests": 4, "total_cost": 0.25}, 0.25),
        ({"session_requests": 4, "refused_requests": 4, "total_cost": 0.0}, None),
        ({"session_requests": 5}, None),
        ({"session_requests": "5", "total_cost": 0.25}, None),
    ],
)
def test_the_cost_of_a_request_without_a_ledger(capsys, session, cost):
    assert review(capsys, session, as_json=True)["model"] == {**NOTHING, "cost_per_request": cost}
    said = any("(all models since the proxy started)" in line for line in review(capsys, session))
    assert said == (cost is not None)


def test_the_most_used_model_and_the_same_tokens_with_a_cheaper_one(capsys, ledger):
    """claude-opus-4-6 costs 5 / 0.5 / 25 USD, claude-sonnet-4-6 3 / 0.3 / 15 USD."""
    ledger("claude-opus-4-6", 1_000, 500, 100_000, 20_000, 20_000, count=3)
    ledger("claude-opus-4-6", 3_000, 900)
    ledger("claude-haiku-4-5", 7, 7, count=3)
    ledger("claude-haiku-4-5", 7, 7, count=9, status=429)
    ledger("claude-haiku-4-5", 7, 7, count=9, age=timedelta(days=2))
    ledger("", 7, 7, count=9)
    model = review(capsys, as_json=True)["model"]
    tokens = (1_500, 75_000, 15_000, 600)
    per_request = sum(n * rate for n, rate in zip(tokens, (5, 0.5, 10, 25))) / MILLION
    cheaper = model["best_alternative"]
    assert model == {
        "current_model": "claude-opus-4-6",
        "requests": 4,
        "count_sources": {"provider": 0, "estimate": 4, "unknown": 0},
        "cost_per_request": pytest.approx(per_request),
        "avg_input_tokens": tokens[0],
        "avg_cache_read_tokens": tokens[1],
        "avg_cache_creation_tokens": tokens[2],
        "avg_output_tokens": tokens[3],
        "best_alternative": cheaper,
        "alt_cost_per_request": model["alt_cost_per_request"],
        "alt_savings_pct": round((1 - model["alt_cost_per_request"] / per_request) * 100),
        "alt_reason": "the same tokens at the list price of this model",
    }
    assert cheaper.startswith("claude-sonnet-") and model["alt_savings_pct"] > 0

    lines = review(capsys)
    assert "Last 24 hours, claude-opus-4-6 (the most used model)" in lines
    assert "Answered requests: 4" in lines
    assert f"Average cost: ${per_request:.4f} per request" in lines
    assert any(line.startswith(f"The same tokens with: {cheaper}: $") for line in lines)
    assert any("Nobody measured the quality" in line for line in lines)
    assert "Average cache read: 75,000 tokens" in review(capsys, verbose=True)


def test_an_unknown_count_is_not_zero(capsys, ledger):
    ledger("claude-opus-4-6", 1_000, 500)
    ledger("claude-opus-4-6", 1_000, None, count=2)
    ledger("claude-opus-4-6", None, 9)
    ledger("claude-opus-4-6", "many", 9)
    model = review(capsys, as_json=True)["model"]
    assert model["count_sources"] == {"provider": 0, "estimate": 1, "unknown": 4}
    assert (model["requests"], model["avg_output_tokens"]) == (5, 500)
    assert model["cost_per_request"] == pytest.approx((1_000 * 5 + 500 * 25) / MILLION)
    lines = review(capsys)
    assert "Answered requests: 5" in lines
    assert "Their token counts: 1 estimated, 4 unknown" in lines


def test_a_ledger_without_any_count(capsys, ledger):
    ledger("claude-opus-4-6", None, None, None, None)
    model = review(capsys, as_json=True)["model"]
    assert (model["requests"], model["cost_per_request"], model["avg_input_tokens"]) == (
        1,
        None,
        None,
    )
    lines = review(capsys, verbose=True)
    assert "Average cost: not available (no counts)" in lines
    assert "Average output: not available" in lines and "Cheaper model: not available" in lines


def test_the_counts_of_the_provider_have_their_name(tmp_path, monkeypatch, capsys):
    """The table of the current version, and a row without an answer of the provider."""
    path = tmp_path / "own.db"
    monkeypatch.setenv("TOKENPAK_DB", str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (timestamp TEXT, model TEXT, status_code INTEGER,"
            " input_tokens INTEGER, output_tokens INTEGER, provider_input_tokens INTEGER,"
            " provider_output_tokens INTEGER, provider_cache_read_tokens INTEGER,"
            " provider_cache_creation_tokens INTEGER, provider_usage_source TEXT,"
            " provider_usage_provider TEXT)"
        )
        now = datetime.now().isoformat()
        counted = (40, 500, 1_000, 500, 9_000, 0, "provider_usage_object", "anthropic")
        guessed = (40, 75, None, None, None, None, None, None)
        conn.executemany(
            "INSERT INTO requests VALUES (?, 'claude-opus-4-6', 200, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(now, *counted), (now, *guessed)],
        )
    model = review(capsys, as_json=True)["model"]
    assert model["count_sources"] == {"provider": 1, "estimate": 1, "unknown": 0}
    assert (model["avg_input_tokens"], model["avg_cache_read_tokens"]) == (520, 9_000)
    assert "Their token counts: 1 from the provider, 1 estimated" in review(capsys)
    with closing(sqlite3.connect(path)) as conn, conn:  # One count of two is measured.
        half = (40, 75, 500, None, 0, 0, "provider_usage_object", "anthropic")
        conn.execute(
            "INSERT INTO requests VALUES (?, 'claude-opus-4-6', 200, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, *half),
        )
    model = review(capsys, as_json=True)["model"]
    assert model["count_sources"] == {"provider": 1, "estimate": 2, "unknown": 0}


def test_equal_requests_and_old_ones_are_not_a_problem_to_repair(capsys, ledger):
    """They were reported as "duplicate memory blocks" and "expired telemetry caches"."""
    ledger("claude-haiku-4-5", 70, 7, count=20)
    ledger("claude-haiku-4-5", 70, 7, count=300, age=timedelta(days=30))
    session = {"tokens_raw": 1_000, "tokens_saved": 250, "session_requests": 20, "total_cost": 1.0}
    data = review(capsys, session, as_json=True)
    assert (data["redundancy"], data["recommendations"]) == (None, [])
    text = "\n".join(review(capsys, session, apply=True, verbose=True)).lower()
    for claim in ("duplicate", "redundan", "expired", "optimal", "optimized", "aggressive", "+14"):
        assert claim not in text
    assert "tokenpak config" not in text and "maintenance" not in text


def test_a_cheaper_model_must_be_cheaper_for_these_tokens(tmp_path, monkeypatch, capsys, ledger):
    """The next model costs less for new tokens, but more for tokens from the cache."""
    prices = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20, "cache_read": 0.1},
        "gpt-other-1": {"tier": 2, "input": 5, "output": 10, "cache_read": 0.5},
    }
    catalog = tmp_path / "catalog.json"
    rows = {name: {"provider": "openai", **row} for name, row in prices.items()}
    catalog.write_text(json.dumps({"models": rows}), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", catalog)
    monkeypatch.setattr(_registry, "_instance", _registry.ModelRegistry())
    ledger("gpt-source-1", 1_000, 100, 1_000_000)
    model = review(capsys, as_json=True)["model"]
    assert (model["cost_per_request"], model["best_alternative"]) == (pytest.approx(0.112), None)
    assert "Cheaper model: none found for these tokens" in review(capsys)
    ledger("gpt-source-1", 100_000, 100, count=20)
    model = review(capsys, as_json=True)["model"]
    assert (model["best_alternative"], model["requests"]) == ("gpt-other-1", 21)


def test_a_model_without_a_price(capsys, ledger):
    ledger("someone-elses-model", 1_000, 500)
    model = review(capsys, as_json=True)["model"]
    assert (model["current_model"], model["requests"]) == ("someone-elses-model", 1)
    assert (model["cost_per_request"], model["best_alternative"]) == (None, None)
    assert "Average cost: not available (no price for this model)" in review(capsys)


_OPTIMIZE_CHILD = """
import sys
from pathlib import Path
from unittest.mock import patch
from tokenpak.cli.commands.optimize import run_optimize
from tokenpak.models import _registry

_registry._SEED_CATALOG_PATH = Path(sys.argv[1])
_registry._instance = _registry.ModelRegistry()
with patch("tokenpak.cli.commands.optimize._proxy_get", return_value=None):
    run_optimize(as_json=True)
"""


def _run_optimize_with_catalog(
    tmp_path, monkeypatch, capsys, models, input_tokens=0, in_child=False
):
    for row in models.values():
        if isinstance(row, dict):
            row["provider"] = "openai"
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"models": models}), encoding="utf-8")
    if not in_child:
        monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", catalog)
        monkeypatch.setattr(_registry, "_instance", _registry.ModelRegistry())

    # Imported rows without an input token count use the registry savings directly.
    db = tmp_path / "monitor.db"
    if not db.exists():
        monkeypatch.setenv("TOKENPAK_DB", str(db))
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE requests (model TEXT, timestamp TEXT, input_tokens INTEGER, "
                "output_tokens INTEGER, estimated_cost REAL)"
            )
            conn.execute(
                "INSERT INTO requests VALUES (?, ?, ?, ?, ?)",
                ("gpt-source-1", datetime.now().isoformat(), input_tokens, 1000, 0.02),
            )
        conn.close()

    if in_child:
        return json.loads(_run_child(_OPTIMIZE_CHILD, [catalog]))["model"]
    with patch("tokenpak.cli.commands.optimize._proxy_get", return_value=None):
        run_optimize(as_json=True)
    return json.loads(capsys.readouterr().out)["model"]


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
def test_optimize_candidate_price_status(tmp_path, monkeypatch, capsys, status_fields, eligible):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20, "price_status": "estimate"},
        "gpt-tested-1": {"tier": 2, "input": 8, "output": 18, **status_fields},
    }
    model = _run_optimize_with_catalog(tmp_path, monkeypatch, capsys, models)
    if eligible:
        assert model["best_alternative"] == "gpt-tested-1"
        return

    models["gpt-eligible-1"] = {"tier": 2, "input": 5, "output": 10}
    with_fallback = _run_optimize_with_catalog(tmp_path, monkeypatch, capsys, models)
    assert (model["best_alternative"], with_fallback["best_alternative"]) == (
        None,
        "gpt-eligible-1",
    )


@pytest.mark.parametrize(
    "case",
    [
        "retired",
        "negative-savings",
        "missing-rate",
        "bad-retirement",
        "oversized-source",
        "oversized-input",
        "oversized-output",
    ],
)
def test_optimize_suggests_an_eligible_model(tmp_path, monkeypatch, capsys, case):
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
    else:
        field = case.removeprefix("oversized-")
        models["gpt-source-1"][field] = 10**311
        models["gpt-rejected-1"][field] = 10**310
    input_tokens = 1000 if case in ("oversized-input", "oversized-output") else 0
    model = _run_optimize_with_catalog(
        tmp_path, monkeypatch, capsys, models, input_tokens=input_tokens
    )
    assert model["current_model"] == "gpt-source-1"
    if case.startswith("oversized-"):
        assert model["best_alternative"] is None
        assert model["alt_savings_pct"] is None
        return
    assert model["best_alternative"] == "gpt-eligible-1"
    assert model["alt_savings_pct"] == 50
    assert model["alt_cost_per_request"] == 0.01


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
def test_optimize_source_tier(tmp_path, monkeypatch, capsys, tier):
    models = {
        "gpt-source-1": _with_tier({"input": 10, "output": 20}, tier),
        "gpt-eligible-1": {"tier": 1, "input": 5, "output": 10},
    }
    model = _run_optimize_with_catalog(
        tmp_path, monkeypatch, capsys, models, in_child=_is_oversized(tier)
    )
    assert model["current_model"] == "gpt-source-1"
    if _is_tier(tier, 2, 3, 4):
        assert (model["best_alternative"], model["alt_savings_pct"]) == ("gpt-eligible-1", 50)
    else:
        assert (model["best_alternative"], model["alt_savings_pct"]) == (None, None)


@pytest.mark.parametrize("tier", _TIER_SHAPES, ids=_TIER_IDS)
def test_optimize_candidate_tier(tmp_path, monkeypatch, capsys, tier):
    models = {
        "gpt-source-1": {"tier": 3, "input": 10, "output": 20},
        # Priced above the eligible row, so it wins tier 2 when its tier is 2.
        "gpt-tested-1": _with_tier({"input": 8, "output": 16}, tier),
        "gpt-eligible-1": {"tier": 2, "input": 5, "output": 10},
    }
    model = _run_optimize_with_catalog(tmp_path, monkeypatch, capsys, models)
    if _is_tier(tier, 2):
        assert (model["best_alternative"], model["alt_savings_pct"]) == ("gpt-tested-1", 20)
    else:
        assert (model["best_alternative"], model["alt_savings_pct"]) == ("gpt-eligible-1", 50)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("row", v) for v in (None, 5, 1.5, True, "gpt-eligible-1", [], [{"tier": 2}])),
        *(("aliases", v) for v in (None, 5, 1.5, True, "abc", {}, {"a": 1})),
        *(("alias", v) for v in (None, 5, 1.5, float("nan"), True, "", [], ["x"], {"a": 1})),
    ],
)
def test_optimize_suggestion_survives_malformed_catalog_parts(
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
    model = _run_optimize_with_catalog(tmp_path, monkeypatch, capsys, models)
    assert (model["best_alternative"], model["alt_savings_pct"]) == ("gpt-eligible-1", 50)
