"""Keep the failed coverage report available while preserving the gate."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash
from tests.ci._steps import refusing_step

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/integration.yml"
REPORT = "coverage-combined.xml"
BASH = workflow_bash()
RESULTS = ("success", "failure", "cancelled", "skipped", "")


def test_coverage_gate_preserves_the_report_on_failure() -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    gate = workflow["jobs"]["coverage-gate"]
    required = workflow["jobs"]["integration-required"]
    (results,) = required["steps"]
    checkout, refuse, setup, install, coverage, patch, kept, artifact = gate["steps"]
    assert refuse == refusing_step(REPORT)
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
        ("actions/upload-artifact", kept),
        ("actions/upload-artifact", artifact),
    ):
        name, _, sha = step["uses"].partition("@")
        assert name == action
        assert len(sha) == 40 and all(char in "0123456789abcdef" for char in sha)

    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    assert gate == {
        "name": "Full package coverage",
        "runs-on": "ubuntu-latest",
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
    assert kept == {
        "name": "Keep combined coverage for the upload",
        "uses": kept["uses"],
        "with": {"name": "codecov-combined", "path": REPORT, "retention-days": "1"},
    }


@pytest.mark.parametrize(
    ("name", "needs", "reports"),
    [
        (
            "integration.yml",
            ["integration", "chaos", "coverage-gate"],
            {
                "Upload integration coverage": ("integration", "coverage-integration.xml"),
                "Upload chaos coverage": ("chaos", "coverage-chaos.xml"),
                "Upload combined coverage": ("combined", REPORT),
            },
        ),
        (
            "python-unit.yml",
            "test",
            {"Upload coverage (Tier-1)": ("phase2-coverage", "coverage.xml", "coverage-tier1.xml")},
        ),
    ],
)
def test_one_job_without_package_code_signs_in_to_codecov(name, needs, reports) -> None:
    path = WORKFLOW.with_name(name)
    jobs = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    job = jobs["coverage-upload"]
    actions = [step["uses"].partition("@") for step in job["steps"]]
    assert all(len(sha) == 40 and set(sha) <= set("0123456789abcdef") for _, _, sha in actions)
    checkout, download, *uploads = [step["uses"] for step in job["steps"]]
    assert [action for action, _, _ in actions] == [
        "actions/checkout",
        "actions/download-artifact",
        *["codecov/codecov-action"] * len(reports),
    ]
    assert job == {
        "name": "Upload coverage",
        "needs": needs,
        "if": "${{ !cancelled() }}",
        "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read", "id-token": "write"},
        "timeout-minutes": "10",
        "steps": [
            {"uses": checkout, "with": {"persist-credentials": "false"}},
            {
                "uses": download,
                "with": {"pattern": "codecov-*", "path": "coverage", "merge-multiple": "true"},
            },
            *(
                {
                    "name": title,
                    "if": f"${{{{ hashFiles('coverage/{files[-1]}') != '' }}}}",
                    "uses": action,
                    "with": {
                        "files": ",".join(f"coverage/{file}" for file in files),
                        "flags": flag,
                        "disable_search": "true",
                        "fail_ci_if_error": "false",
                        "use_oidc": "true",
                    },
                }
                for action, (title, (flag, *files)) in zip(uploads, reports.items(), strict=True)
            ),
        ],
    }
    # Each report that this job sends is one that another job keeps for it.
    kept = [
        step["with"]["path"].split()
        for other in jobs.values()
        for step in other["steps"]
        if step.get("with", {}).get("name", "").startswith("codecov-")
    ]
    assert kept == [files for _, *files in reports.values()]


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
