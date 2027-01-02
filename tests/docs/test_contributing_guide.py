# SPDX-License-Identifier: Apache-2.0
"""Keep the contributor-facing coverage table aligned with executable CI flags."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_contributor_coverage_matches_ci() -> None:
    guide = (ROOT / "docs/contributing.md").read_text(encoding="utf-8")
    integration = (WORKFLOWS / "integration.yml").read_text(encoding="utf-8")
    unit = (WORKFLOWS / "python-unit.yml").read_text(encoding="utf-8")
    (package,) = re.findall(r"^\s*--cov-fail-under=(\d+)\s*$", integration, re.MULTILINE)
    gates = [step for step in unit.split("      - name:") if "--fail-under=" in step]
    tier_step, advisory_step = gates
    for step in gates:
        assert "if: matrix.python-version == '3.11'" in step
    assert "exit 1" in tier_step
    assert "exit 0" in advisory_step
    tier, advisory = re.findall(r"--fail-under=(\d+) \|\| \{", unit)

    for scope, percent, outcome in (
        ("Full package", package, "Required"),
        ("Tier 1", tier, "Required"),
        ("Follow-up report", advisory, "Advisory"),
    ):
        assert f"| {scope} | {percent}% | {outcome} |" in guide
    assert "100% of changed executable statements" in guide
    assert 'patch_checks.py" coverage' in integration
    assert "python scripts/ci_ruff.py" in guide
    assert "--cov-fail-under=" not in guide
