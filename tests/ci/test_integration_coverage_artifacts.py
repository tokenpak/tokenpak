"""Check that failed matrix suites retain coverage and still fail CI."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/integration.yml"
MATRIX_VERSION = "${{ matrix.python-version }}"


@pytest.mark.parametrize(
    ("suite", "label", "directory"),
    [
        ("integration", "Integration", "integrations"),
        ("chaos", "Chaos", "chaos"),
    ],
)
def test_failed_matrix_suite_preserves_coverage(suite, label, directory):
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert {key: value for key, value in workflow.items() if key != "jobs"} == {
        "name": "Integration & Chaos Tests",
        "on": {
            "push": {"branches": ["main", "develop"]},
            "pull_request": {"branches": ["main", "develop"]},
        },
        "concurrency": {
            "group": "${{ github.workflow }}-${{ github.ref }}",
            "cancel-in-progress": "true",
        },
        "permissions": {"contents": "read", "id-token": "write"},
    }

    job = workflow["jobs"][suite]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": f"{label} Tests (Python {MATRIX_VERSION})",
        "runs-on": "ubuntu-latest",
        "strategy": {
            "fail-fast": "false",
            "matrix": {"python-version": ["3.10", "3.11", "3.12"]},
        },
    }

    assert len(job["steps"]) == 6, f"{suite} is missing its failed coverage artifact step"
    checkout, setup, install, tests, codecov, artifact = job["steps"]
    for action, step in (
        ("actions/checkout", checkout),
        ("actions/setup-python", setup),
        ("codecov/codecov-action", codecov),
        ("actions/upload-artifact", artifact),
    ):
        assert re.fullmatch(re.escape(action) + r"@[0-9a-f]{40}", step["uses"])

    assert checkout == {"uses": checkout["uses"]}
    assert setup == {
        "name": f"Set up Python {MATRIX_VERSION}",
        "uses": setup["uses"],
        "with": {"python-version": MATRIX_VERSION},
    }
    assert install == {"name": "Install dependencies", "run": 'pip install -e ".[dev]"'}
    report = f"coverage-{suite}.xml"
    assert tests == {
        "name": f"Run {suite} tests",
        "id": f"{suite}-tests",
        "run": " \\\n  ".join(
            (
                f"pytest tests/{directory}/ -v --tb=short",
                f"-m {suite}",
                "--cov=tokenpak",
                f"--cov-report=xml:{report}",
                "--cov-report=term-missing\n",
            )
        ),
        "env": {"TOKENPAK_TEST_MODE": "1"},
    }
    assert codecov == {
        "name": f"Upload {suite} coverage",
        "uses": codecov["uses"],
        "if": "matrix.python-version == '3.12'",
        "with": {
            "files": report,
            "flags": suite,
            "fail_ci_if_error": "false",
            "use_oidc": "true",
        },
    }
    assert artifact == {
        "name": f"Preserve failed {suite} coverage report",
        "if": (
            "${{ failure() && !cancelled() && "
            f"steps.{suite}-tests.outcome == 'failure' && hashFiles('{report}') != '' "
            "}}"
        ),
        "uses": artifact["uses"],
        "with": {
            "name": f"coverage-{suite}-{MATRIX_VERSION}",
            "path": report,
            "if-no-files-found": "ignore",
        },
    }
