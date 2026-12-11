"""Keep the failed coverage report available while preserving the gate."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/integration.yml"
REPORT = "coverage-combined.xml"


def test_coverage_gate_preserves_the_report_on_failure() -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    gate = workflow["jobs"]["coverage-gate"]
    checkout, setup, install, coverage, codecov, artifact = gate["steps"]
    assert artifact == {
        "name": "Preserve failed combined coverage report",
        "if": (
            "${{ failure() && !cancelled() && (steps.combined-coverage.outcome == 'failure' "
            "|| steps.upload-combined-coverage.outcome == 'failure') "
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
        "name": "Coverage Gate (≥80%)",
        "runs-on": "ubuntu-latest",
        "needs": ["integration", "chaos"],
        "steps": gate["steps"],
    }
    assert checkout == {"uses": checkout["uses"]}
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
        "name": "Full test suite with combined coverage",
        "id": "combined-coverage",
        "run": (
            "pytest tests/ -q --tb=short \\\n"
            "  --cov=tokenpak \\\n"
            f"  --cov-report=xml:{REPORT} \\\n"
            "  --cov-report=term-missing \\\n"
            "  --cov-precision=12 \\\n"
            "  --cov-fail-under=56\n"
        ),
    }
    assert codecov == {
        "name": "Upload combined coverage",
        "id": "upload-combined-coverage",
        "uses": codecov["uses"],
        "with": {
            "files": REPORT,
            "flags": "combined",
            "fail_ci_if_error": "false",
            "use_oidc": "true",
        },
    }
