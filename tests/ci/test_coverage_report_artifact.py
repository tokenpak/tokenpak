"""Keep the failed coverage report available while preserving the gate."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/integration.yml"
REPORT = "coverage-combined.xml"
BASH = workflow_bash()
RESULTS = ("success", "failure", "cancelled", "skipped", "")


def test_coverage_gate_preserves_the_report_on_failure() -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    gate = workflow["jobs"]["coverage-gate"]
    required = workflow["jobs"]["integration-required"]
    (results,) = required["steps"]
    checkout, setup, install, coverage, patch, codecov, artifact = gate["steps"]
    assert artifact == {
        "name": "Preserve failed combined coverage report",
        "if": (
            "${{ failure() && !cancelled() && steps.combined-coverage.outcome == 'failure' "
            "&& hashFiles('coverage-combined.xml') != '' }}"
        ),
        "uses": artifact["uses"],
        "with": {
            "name": "coverage-combined",
            "path": REPORT,
            "if-no-files-found": "ignore",
            "retention-days": "30",
        },
    }
    for action, step in (
        ("actions/checkout", checkout),
        ("actions/setup-python", setup),
        ("codecov/codecov-action", codecov),
        ("actions/upload-artifact", artifact),
    ):
        name, _, sha = step["uses"].partition("@")
        assert name == action
        assert len(sha) == 40 and all(char in "0123456789abcdef" for char in sha)

    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    assert gate == {
        "name": "Full package coverage",
        "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read", "id-token": "write"},
        "steps": gate["steps"],
    }
    assert required == {
        "name": "Integration and coverage required",
        "runs-on": "ubuntu-latest",
        "permissions": {},
        "timeout-minutes": "5",
        "needs": ["integration", "chaos", "coverage-gate"],
        "if": "${{ always() }}",
        "steps": [results],
    }
    assert set(results) == {"name", "env", "run"}
    assert results["env"] == {
        "INTEGRATION": "${{ needs.integration.result }}",
        "CHAOS": "${{ needs.chaos.result }}",
        "COVERAGE": "${{ needs.coverage-gate.result }}",
    }
    assert checkout == {
        "uses": checkout["uses"],
        "with": {"fetch-depth": "2", "persist-credentials": "false"},
    }
    assert setup == {
        "name": "Set up Python 3.12",
        "uses": setup["uses"],
        "with": {"python-version": "3.12"},
    }
    assert install == {
        "name": "Install dependencies (full extras for accurate coverage)",
        "run": 'pip install -e ".[dev,full]"',
    }
    assert coverage == {
        "name": "Full test suite with 56 percent package coverage floor",
        "id": "combined-coverage",
        "run": (
            "pytest tests/ -q --tb=short \\\n"
            "  --cov=tokenpak \\\n"
            f"  --cov-report=xml:{REPORT} \\\n"
            "  --cov-report=json:coverage-combined.json \\\n"
            "  --cov-report=term-missing \\\n"
            "  --cov-precision=12 \\\n"
            "  --cov-fail-under=56\n"
        ),
    }
    assert patch == {
        "name": "Require coverage of every changed executable package line",
        "if": "github.event_name == 'pull_request'",
        "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
        "run": 'git show HEAD^1:scripts/ci/patch_checks.py > "$RUNNER_TEMP/patch_checks.py"\n'
        'printf \'{"pull_request":{"base":{"sha":"%s"},"head":{"sha":"%s"}}}\' '
        '"$(git rev-parse HEAD^1)" "$HEAD_SHA" > "$RUNNER_TEMP/event.json"\n'
        'GITHUB_EVENT_PATH="$RUNNER_TEMP/event.json" '
        'python -I -B "$RUNNER_TEMP/patch_checks.py" coverage\n',
    }
    assert codecov == {
        "name": "Upload combined coverage",
        "uses": codecov["uses"],
        "with": {
            "files": REPORT,
            "flags": "combined",
            "fail_ci_if_error": "false",
            "use_oidc": "true",
        },
    }


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize(
    ("integration", "chaos", "coverage"),
    [(a, b, "success") for a in RESULTS for b in RESULTS]
    + [("success", "success", c) for c in RESULTS if c != "success"],
)
def test_coverage_gate_fails_when_a_suite_did_not_succeed(integration, chaos, coverage) -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step = workflow["jobs"]["integration-required"]["steps"][0]
    result = subprocess.run(
        [BASH, "-e", "-c", step["run"]],
        env={**os.environ, "INTEGRATION": integration, "CHAOS": chaos, "COVERAGE": coverage},
        capture_output=True,
        text=True,
    )
    assert result.returncode == int((integration, chaos, coverage) != ("success",) * 3)
