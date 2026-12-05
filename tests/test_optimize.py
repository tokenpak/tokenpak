"""Tests for tokenpak optimize command."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

import tokenpak
from tokenpak.cli.commands.optimize import (
    _analyze_compression,
    _build_recommendations,
    _model_cost_per_request,
    run_optimize,
)
from tokenpak.models import _registry


@pytest.fixture(autouse=True)
def isolated_oss_home(tmp_path, monkeypatch):
    """Keep command state and license discovery inside a disposable home."""
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_LICENSE_FILE"):
        monkeypatch.delenv(key, raising=False)


class TestCompressionAnalysis(unittest.TestCase):
    """Test _analyze_compression with various session states."""

    def test_no_compression(self):
        session = {"tokens_raw": 10000, "tokens_saved": 0, "avg_savings_pct": 0.0}
        result = _analyze_compression(session)
        self.assertEqual(result["current_pct"], 0.0)
        self.assertEqual(result["current_mode"], "none")
        self.assertGreater(result["additional_savings_pct"], 0)

    def test_balanced_compression(self):
        session = {"tokens_raw": 10000, "tokens_saved": 3500, "avg_savings_pct": 35.0}
        result = _analyze_compression(session)
        self.assertEqual(result["current_pct"], 35.0)
        self.assertEqual(result["current_mode"], "balanced")
        self.assertGreater(result["optimal_pct"], 35.0)

    def test_already_aggressive(self):
        session = {"tokens_raw": 10000, "tokens_saved": 5000, "avg_savings_pct": 50.0}
        result = _analyze_compression(session)
        self.assertEqual(result["additional_savings_pct"], 0)
        self.assertEqual(result["current_mode"], "aggressive")

    def test_tokens_preserved(self):
        session = {"tokens_raw": 8000, "tokens_saved": 2000, "avg_savings_pct": 25.0}
        result = _analyze_compression(session)
        self.assertEqual(result["tokens_raw"], 8000)
        self.assertEqual(result["tokens_saved"], 2000)


class TestModelCostCalc(unittest.TestCase):
    """Test model cost-per-request calculations."""

    def test_known_model(self):
        cost = _model_cost_per_request("claude-opus-4-6", avg_input=1000, avg_output=500)
        # (1000 * 5.00 + 500 * 25.00) / 1_000_000 = 0.0175
        self.assertAlmostEqual(cost, 0.0175, places=4)

    def test_fallback_model(self):
        model = "unknown-model-xyz"
        # Unknown models use $3 per million input tokens and $15 per million output tokens.
        self.assertAlmostEqual(_model_cost_per_request(model, 1000, 0), 0.003, places=7)
        self.assertAlmostEqual(_model_cost_per_request(model, 0, 500), 0.0075, places=7)
        self.assertAlmostEqual(_model_cost_per_request(model, 1000, 500), 0.0105, places=7)

    def test_haiku_cheaper_than_opus(self):
        opus = _model_cost_per_request("claude-opus-4-6", 1000, 500)
        haiku = _model_cost_per_request("claude-haiku-4-5", 1000, 500)
        self.assertLess(haiku, opus)


class TestBuildRecommendations(unittest.TestCase):
    """Test recommendation generation."""

    def _make_compression(
        self, current=25.0, optimal=39.0, extra=14.0, mode="balanced", opt_mode="aggressive"
    ):
        return {
            "current_pct": current,
            "current_mode": mode,
            "optimal_pct": optimal,
            "optimal_mode": opt_mode,
            "tokens_raw": 5000,
            "tokens_saved": 1250,
            "additional_savings_pct": extra,
        }

    def _make_model(
        self, current="claude-opus-4-6", cost=0.05, alt="claude-haiku-4-5", alt_cost=0.003, pct=80
    ):
        return {
            "current_model": current,
            "cost_per_request": cost,
            "avg_input_tokens": 1000,
            "avg_output_tokens": 500,
            "best_alternative": alt,
            "alt_cost_per_request": alt_cost,
            "alt_savings_pct": pct,
            "alt_reason": "good for simple tasks",
        }

    def _make_redundancy(self, dup=3, stale=2, total=5, tokens=2100):
        return {
            "duplicate_memory_blocks": dup,
            "expired_telemetry_caches": stale,
            "total_redundant_blocks": total,
            "redundant_tokens": tokens,
        }

    def test_full_recommendations_has_three(self):
        recs = _build_recommendations(
            self._make_compression(),
            self._make_model(),
            self._make_redundancy(),
        )
        self.assertEqual(len(recs), 3)

    def test_recs_are_numbered(self):
        recs = _build_recommendations(
            self._make_compression(),
            self._make_model(),
            self._make_redundancy(),
        )
        for i, r in enumerate(recs, 1):
            self.assertEqual(r["n"], i)

    def test_no_recs_when_optimal(self):
        compression = self._make_compression(
            current=50.0, optimal=50.0, extra=0.0, mode="aggressive", opt_mode="aggressive"
        )
        model_data = self._make_model(alt=None, pct=0)
        model_data["best_alternative"] = None
        redundancy = self._make_redundancy(dup=0, stale=0, total=0, tokens=0)
        recs = _build_recommendations(compression, model_data, redundancy)
        self.assertEqual(len(recs), 1)
        self.assertIn("No significant", recs[0]["label"])

    def test_compression_rec_has_apply_cmd(self):
        recs = _build_recommendations(
            self._make_compression(),
            self._make_model(alt=None),
            self._make_redundancy(dup=0, stale=0, total=0, tokens=0),
        )
        comp_rec = recs[0]
        self.assertIn("tokenpak config set compression", comp_rec["apply_cmd"])

    def test_redundancy_rec_has_prune_cmd(self):
        model_data = self._make_model(alt=None)
        model_data["best_alternative"] = None
        recs = _build_recommendations(
            self._make_compression(
                current=50.0, optimal=50.0, extra=0.0, mode="aggressive", opt_mode="aggressive"
            ),
            model_data,
            self._make_redundancy(),
        )
        prune_rec = recs[0]
        self.assertIn("prune", prune_rec["apply_cmd"])


@pytest.mark.parametrize(
    "session",
    [
        None,
        {
            "tokens_raw": 10000,
            "tokens_saved": 3500,
            "avg_savings_pct": 35.0,
            "session_requests": 5,
            "total_cost": 0.25,
        },
    ],
)
def test_optimize_json_without_license_or_database(session, capsys):
    # Only the proxy boundary is substituted; analysis and DB discovery are real.
    with patch("tokenpak.cli.commands.optimize._proxy_get", return_value=session) as proxy:
        run_optimize(as_json=True)
    proxy.assert_called_once_with("/stats/session")
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"compression", "model", "redundancy", "recommendations"}
    assert data["compression"]["tokens_raw"] == (10000 if session else 0)
    assert data["compression"]["tokens_saved"] == (3500 if session else 0)
    assert data["compression"]["current_pct"] == (35.0 if session else 0.0)
    assert data["model"]["current_model"] is None
    assert data["model"]["best_alternative"] is None
    assert data["model"]["cost_per_request"] == (0.05 if session else 0.0)
    assert data["redundancy"]["total_redundant_blocks"] == 0
    assert data["redundancy"]["redundant_tokens"] == 0
    assert len(data["recommendations"]) == 1
    assert data["recommendations"][0]["apply_cmd"] == "tokenpak config set compression aggressive"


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
                ("gpt-source-1", date.today().isoformat(), input_tokens, 1000, 0.02),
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
        assert model["alt_savings_pct"] == 0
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
        assert (model["best_alternative"], model["alt_savings_pct"]) == (None, 0)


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
