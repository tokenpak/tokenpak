# SPDX-License-Identifier: Apache-2.0
"""Compression, automatic failover and the semantic cache need no license."""

from __future__ import annotations

import argparse
import json

import pytest

from tokenpak import licensing
from tokenpak.agent.license.validator import TIER_FEATURES, LicenseTier
from tokenpak.cli.commands import features, license_cmd

FREE = ["C3_code_compression", "C5_log_compression", "C6_json_yaml_compression"]
FREE += ["R15_failover_engine"]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_LICENSE_FILE", str(tmp_path / "license.json"))


@pytest.mark.parametrize("feature", FREE)
@pytest.mark.parametrize("status", ["active", "expired", "revoked", "unverified"])
def test_free_with_every_license(feature, status, capsys):
    assert licensing.is_feature_enabled(feature, lic=licensing.License(status=status))
    assert features.cmd_features_explain(argparse.Namespace(feature=feature, as_json=True)) == 0
    answer = json.loads(capsys.readouterr().out)
    assert (answer["required_tier"], answer["state"]) == ("free", "active")


def test_no_gate_or_text_sells_them(capsys):
    words = ("compression", "failover", "semantic")
    assert not [name for name in licensing._GATES if any(word in name for word in words)]
    plans = {plan["tier"]: plan for plan in licensing.discover_plans()}
    assert not any(word in plans["pro"]["blurb"].lower() for word in words)
    assert plans["pro"]["feature_count"] == len(licensing._GATES) == len(plans["pro"]["features"])
    assert not set(FREE) & set(plans["pro"]["features"])
    assert license_cmd.run_plan(argparse.Namespace()) == 0
    assert f"({len(licensing._GATES)} gated features)" in capsys.readouterr().out


def test_other_gates_stay():
    for name in ("X1_ab_testing", "C12_query_rewriting", "R4_smart_routing"):
        assert not licensing.is_feature_enabled(name, lic=licensing.License())
    # TokenPak Pro reads this table.
    assert "compression_advanced" in TIER_FEATURES[LicenseTier.PRO]
