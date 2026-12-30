# SPDX-License-Identifier: Apache-2.0
"""Tests for the shrink-only naming-conformance release gate."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release_gate" / "naming_conformance.py"

sys.path.insert(0, str(SCRIPT.parent))
import naming_conformance as nc  # noqa: E402


@pytest.mark.parametrize(
    ("text", "expected_rule"),
    [
        ("import tokenpak.ica.ctp", "ica_module_or_cli"),
        ("Run tokenpak ica status", "ica_module_or_cli"),
        ("Use PulseGuard here", "pulse_guard"),
        ("raise CTPError('bad')", "ctp_error"),
        ("class HybridPack:", "hybrid_pack"),
        ("Spec PLAN-CTX-1 draft", "plan_ctx_1"),
        ("Open the Flight Recorder view", "flight_recorder"),
        ("TokenPak is a universal content compiler", "universal_content_compiler"),
        ("Enable MultiPak recall", "multipak_brand"),
        ("Run tokenpak pakplan preview", "pakplan_brand"),
        ("See PAKPlan docs", "pakplan_brand"),
        ("pip install tokenpak-pro", "tokenpak_pro_pkg"),
        ("TokenPak packs every AI request before it ships.", "packs_every_request"),
        ("Configure Spend Guard thresholds", "spend_guard"),
        ("from tokenpak.proxy.spend_guard import policy", "spend_guard"),
        ("from tokenpak.tip import pak", "tip_protocol"),
        ("Run tokenpak tip conformance", "tip_protocol"),
        ("Wire contract TIP-1.0", "tip_protocol"),
        ("[TIP: allow=once]", "tip_protocol"),
    ],
)
def test_rules_detect_retired_and_conflicting_names(text: str, expected_rule: str) -> None:
    hits = nc.scan_text(text)
    assert expected_rule in hits
    assert hits[expected_rule] >= 1


def test_canonical_names_pass_cleanly() -> None:
    clean = (
        "TokenPak is the open, local logistics layer for AI context. "
        "Use TokenPakGuard (tokenpak.proxy.tokenpak_guard), "
        "TokenPak Protocol (TPK-1.0) via tokenpak.protocol and [TPK: allow=once], "
        "PakRecall with tokenpak pak plan, TokenPak Context Toolkit (tokenpak.context, "
        "HybridPak, EnvelopeGuard, HandoffCodecError), Request Log, and tokenpak-paid."
    )
    assert nc.scan_text(clean) == {}


def test_scanned_path_boundaries() -> None:
    assert nc.is_scanned_path("README.md")
    assert nc.is_scanned_path("pyproject.toml")
    assert nc.is_scanned_path("tokenpak/proxy/router.py")
    assert nc.is_scanned_path("docs/index.md")
    assert nc.is_scanned_path("schemas/foo.json")
    # Excluded scopes: historical release logs, legacy tests, snapshots, self.
    assert not nc.is_scanned_path("CHANGELOG.md")
    assert not nc.is_scanned_path("docs/release-log/v1.36.0.md")
    assert not nc.is_scanned_path("tokenpak/tests/test_legacy.py")
    assert not nc.is_scanned_path("tokenpak/_snapshots/public-api.json")
    assert not nc.is_scanned_path("scripts/release_gate/naming_conformance.py")
    assert not nc.is_scanned_path("scripts/release_gate/naming_baseline.json")
    assert not nc.is_scanned_path("tests/release_gate/test_naming_conformance.py")


def test_ratchet_blocks_new_files_and_increased_counts() -> None:
    baseline = {"spend_guard": {"tokenpak/proxy/server.py": 2}}
    # Shrinking or matching passes.
    assert nc.check_counts({"spend_guard": {"tokenpak/proxy/server.py": 2}}, baseline) == []
    assert nc.check_counts({"spend_guard": {"tokenpak/proxy/server.py": 1}}, baseline) == []
    assert nc.check_counts({}, baseline) == []

    # Increasing count in an existing file fails.
    inc = nc.check_counts({"spend_guard": {"tokenpak/proxy/server.py": 3}}, baseline)
    assert len(inc) == 1
    assert inc[0].rule_id == "spend_guard"
    assert inc[0].actual == 3
    assert inc[0].allowed == 2

    # Adding a brand-new file fails.
    added = nc.check_counts({"pulse_guard": {"tokenpak/new_mod.py": 1}}, baseline)
    assert len(added) == 1
    assert added[0].rule_id == "pulse_guard"
    assert added[0].allowed == 0


def test_write_and_load_baseline_round_trip(tmp_path: Path) -> None:
    out = tmp_path / "baseline.json"
    counts = {"spend_guard": {"b.py": 2, "a.py": 1}, "pulse_guard": {}}
    nc.write_baseline(counts, out)
    loaded = nc.load_baseline(out)
    assert loaded == {"spend_guard": {"a.py": 1, "b.py": 2}}


def test_compat_shim_allowlist_exempts_only_own_rule(tmp_path: Path) -> None:
    shim_dir = tmp_path / "tokenpak" / "proxy" / "spend_guard"
    shim_dir.mkdir(parents=True)
    shim = shim_dir / "policy.py"
    shim.write_text(
        '"tokenpak.proxy.spend_guard.policy is deprecated; import from tokenpak.proxy.tokenpak_guard.policy."\n',
        encoding="utf-8",
    )
    counts = nc.scan_repo(tmp_path, files=["tokenpak/proxy/spend_guard/policy.py"])
    assert "spend_guard" not in counts

    # Other rules still apply inside shim files.
    shim.write_text('"tokenpak.proxy.spend_guard.policy PulseGuard"\n', encoding="utf-8")
    counts2 = nc.scan_repo(tmp_path, files=["tokenpak/proxy/spend_guard/policy.py"])
    assert "spend_guard" not in counts2
    assert counts2.get("pulse_guard") == {"tokenpak/proxy/spend_guard/policy.py": 1}


@pytest.mark.timeout(120)  # Reads each file: more than 30 seconds on a busy computer.
def test_tracked_repository_has_no_naming_regressions() -> None:
    res = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
