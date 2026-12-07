"""Check coverage report handling in the embedded benchmark workflow."""

import re
import shlex
import subprocess
import sys
from xml.etree import ElementTree

import pytest
import yaml

from tokenpak.orchestration.benchmark import BUILTIN_SAMPLES


@pytest.fixture
def workflow():
    sample = next(sample for sample in BUILTIN_SAMPLES if sample["name"] == "ci_yaml")
    return yaml.load(sample["content"], Loader=yaml.BaseLoader)


def test_sample_pytest_writes_coverage_for_a_failing_test(workflow, tmp_path):
    steps = workflow["jobs"]["test"]["steps"]
    coverage = next(step for step in steps if step["name"] == "Run tests with coverage")
    command, *args = shlex.split(coverage["run"])
    assert command == "pytest"

    child_pytest = [sys.executable, "-m", command]
    help_result = subprocess.run(
        [*child_pytest, "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert help_result.returncode == 0, help_result.stdout + help_result.stderr
    if not re.search(r"^\s+--cov(?:[= ,]|$)", help_result.stdout, re.MULTILINE):
        pytest.skip("child pytest does not load pytest-cov")

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").touch()
    (tmp_path / "src" / "fixture_source.py").write_text(
        "def answer():\n    return 42\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fixture.py").write_text(
        "from src.fixture_source import answer\n\ndef test_answer():\n    assert answer() == 0\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [*child_pytest, *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "assert 42 == 0" in result.stdout

    report = tmp_path / "coverage.xml"
    assert report.stat().st_size > 0
    root = ElementTree.parse(report).getroot()
    assert root.tag == "coverage"
    source = root.find(".//class[@name='fixture_source.py']")
    assert source is not None
    assert source.find("./lines/line[@number='2'][@hits='1']") is not None


def test_sample_preserves_only_failed_pytest_coverage(workflow):
    assert set(workflow) == {"name", "on", "jobs"}
    assert set(workflow["jobs"]) == {"lint", "test"}
    job = workflow["jobs"]["test"]
    steps = job["steps"]
    assert len(steps) == 6, "Expected the failed coverage artifact step"
    checkout, setup, install, coverage, artifact, codecov = steps
    assert job == {
        "name": "Unit Tests",
        "runs-on": "ubuntu-latest",
        "needs": "lint",
        "strategy": {"matrix": {"python-version": ["3.10", "3.11", "3.12"]}},
        "steps": steps,
    }
    assert checkout == {"name": "Checkout repository", "uses": "actions/checkout@v4"}
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup["uses"])
    assert setup == {
        "name": "Set up Python ${{ matrix.python-version }}",
        "uses": setup["uses"],
        "with": {"python-version": "${{ matrix.python-version }}", "cache": "pip"},
    }
    assert install == {
        "name": "Install dependencies",
        "run": "python -m pip install --upgrade pip\npip install -r requirements.txt -r requirements-dev.txt\n",
    }
    assert coverage == {
        "name": "Run tests with coverage",
        "id": "pytest",
        "run": "pytest tests/ --cov=src --cov-report=xml --cov-report=term-missing\n",
    }
    assert re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", artifact["uses"])
    assert artifact == {
        "name": "Preserve failed coverage report",
        "if": (
            "${{ failure() && !cancelled() && steps.pytest.outcome == 'failure' "
            "&& hashFiles('coverage.xml') != '' }}"
        ),
        "uses": artifact["uses"],
        "with": {
            "name": "coverage-python-${{ matrix.python-version }}",
            "path": "coverage.xml",
            "if-no-files-found": "ignore",
        },
    }
    assert codecov == {
        "name": "Upload coverage report",
        "uses": "codecov/codecov-action@v3",
        "with": {"files": "./coverage.xml", "fail_ci_if_error": "false"},
    }
