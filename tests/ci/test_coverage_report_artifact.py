"""Pin coverage jobs and keep external uploads out of the coverage workflows."""

import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
FILENAMES = ("ci.yml", "integration.yml")

# Reviewed workflow contracts. Action names are fixed and their commit pins may
# advance independently. Keep literal run scripts, including their newlines.
CONTRACTS = {
    "ci.yml": r"""
name: CI — Lint & Test

on:
  push:
    branches: [main, develop]
    paths:
      - 'tokenpak/**'
      - 'tests/**'
      - '.github/workflows/ci.yml'
      - 'pyproject.toml'
      - 'docs/cli-reference.md'
      - 'scripts/generate-cli-docs.py'
      - 'scripts/slim-install-smoke.sh'
      - '.importlinter'
      - 'docs/import-debt-ledger.md'
  pull_request:
    branches: [main, develop]
    paths:
      - 'tokenpak/**'
      - 'tests/**'
      - '.github/workflows/ci.yml'
      - 'pyproject.toml'
      - 'docs/cli-reference.md'
      - 'scripts/generate-cli-docs.py'
      - 'scripts/slim-install-smoke.sh'
      - '.importlinter'
      - 'docs/import-debt-ledger.md'
  workflow_dispatch:

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  test:
    name: Test (Python ${{ matrix.python-version }})
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        python-version: ["3.10", "3.11", "3.12", "3.13"]
    steps:
      - name: Checkout repository
        uses: actions/checkout

      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python
        with:
          python-version: ${{ matrix.python-version }}
          cache: 'pip'

      - name: Install dependencies
        run: |
          python -m pip install --upgrade pip
          pip install -e ".[dev]"

      - name: Run unit tests
        run: |
          python -m pytest tests/ -v --tb=short \
            -m "not integration and not chaos and not slow and not needs_fast_host" \
            --junitxml=reports/test-results-py${{ matrix.python-version }}.xml \
            --cov=tokenpak \
            --cov-report=xml \
            --cov-report=term-missing

      - name: Run Phase 2 coverage tests (Tier-1 modules)
        if: matrix.python-version == '3.11'
        run: |
          python -m pytest tests/test_validation*.py tests/test_error*.py tests/test_cache*.py \
            -v --tb=short \
            --junitxml=reports/test-results-phase2-py${{ matrix.python-version }}.xml \
            --cov=tokenpak.core.validation \
            --cov=tokenpak.core.error_handling \
            --cov=tokenpak.cache \
            --cov-report=xml:coverage-tier1.xml \
            --cov-report=term-missing \
            -o addopts=""

      - name: Check Tier-1 coverage gate (minimum 50%)
        if: matrix.python-version == '3.11'
        run: |
          # Run pytest-cov on Tier-1 modules only, then enforce gate
          pytest tests/test_validation*.py tests/test_error*.py tests/test_cache*.py \
            --cov=tokenpak.core.validation \
            --cov=tokenpak.core.error_handling \
            --cov=tokenpak.cache \
            --cov-report=term-missing \
            -q --tb=no
          python -m coverage report \
            --include='*/tokenpak/core/validation*,*/tokenpak/core/error_handling*,*/tokenpak/cache*' \
            --fail-under=50 || {
            echo "::error::Tier-1 coverage below 50% — Phase 2 coverage gate FAILED"
            exit 1
          }

      - name: Check overall coverage (minimum 45%)
        if: matrix.python-version == '3.11'
        run: |
          python -m coverage report --fail-under=45 || {
            echo "::warning::Overall coverage below 45% baseline — monitoring (non-blocking)"
            exit 0
          }

      - name: Upload test results
        if: always()
        uses: actions/upload-artifact
        with:
          name: test-results-py${{ matrix.python-version }}
          path: reports/test-results-py${{ matrix.python-version }}.xml
          retention-days: 30

      - name: Upload Phase 2 test results
        if: always() && matrix.python-version == '3.11'
        uses: actions/upload-artifact
        with:
          name: test-results-phase2-py${{ matrix.python-version }}
          path: reports/test-results-phase2-py${{ matrix.python-version }}.xml
          retention-days: 30
""",
    "integration.yml": r"""
name: Integration & Chaos Tests

on:
  push:
    branches: [main, develop]
  pull_request:
    branches: [main, develop]

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  integration:
    name: Integration Tests (Python ${{ matrix.python-version }})
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        python-version: ["3.10", "3.11", "3.12"]

    steps:
      - uses: actions/checkout

      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python
        with:
          python-version: ${{ matrix.python-version }}

      - name: Install dependencies
        run: pip install -e ".[dev]"

      - name: Run integration tests
        run: |
          pytest tests/integrations/ -v --tb=short \
            -m integration \
            --cov=tokenpak \
            --cov-report=xml:coverage-integration.xml \
            --cov-report=term-missing
        env:
          # No real API keys — tests use mocks only
          TOKENPAK_TEST_MODE: "1"
  chaos:
    name: Chaos Tests (Python ${{ matrix.python-version }})
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        python-version: ["3.10", "3.11", "3.12"]

    steps:
      - uses: actions/checkout

      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python
        with:
          python-version: ${{ matrix.python-version }}

      - name: Install dependencies
        run: pip install -e ".[dev]"

      - name: Run chaos tests
        run: |
          pytest tests/chaos/ -v --tb=short \
            -m chaos \
            --cov=tokenpak \
            --cov-report=xml:coverage-chaos.xml \
            --cov-report=term-missing
        env:
          TOKENPAK_TEST_MODE: "1"
  coverage-gate:
    name: Coverage Gate (≥80%)
    runs-on: ubuntu-latest
    needs: [integration, chaos]

    steps:
      - uses: actions/checkout

      - name: Set up Python 3.12
        uses: actions/setup-python
        with:
          python-version: "3.12"

      - name: Install dependencies (full extras for accurate coverage)
        run: pip install -e ".[dev,full]"

      - name: Full test suite with combined coverage
        id: combined-coverage
        run: |
          pytest tests/ -q --tb=short \
            --cov=tokenpak \
            --cov-report=xml:coverage-combined.xml \
            --cov-report=term-missing \
            --cov-precision=12 \
            --cov-fail-under=56

      - name: Preserve failed combined coverage report
        if: ${{ failure() && !cancelled() && steps.combined-coverage.outcome == 'failure' && hashFiles('coverage-combined.xml') != '' }}
        uses: actions/upload-artifact
        with:
          name: coverage-combined
          path: coverage-combined.xml
          if-no-files-found: ignore
""",
}


def load_yaml(text):
    return yaml.load(text, Loader=yaml.BaseLoader)


def assert_no_codecov(workflow):
    for job_id, job in workflow["jobs"].items():
        assert "codecov" not in job.get("uses", "").lower(), (job_id, job["uses"])
        for step in job.get("steps", []):
            assert "codecov" not in step.get("uses", "").lower(), (job_id, step)
            assert "codecov" not in step.get("run", "").lower(), (job_id, step)


def assert_workflow_permissions(workflow):
    assert workflow.get("permissions") == {"contents": "read"}


def assert_workflow_context(workflow, expected):
    metadata = {"permissions", "jobs"}
    assert {key: value for key, value in workflow.items() if key not in metadata} == {
        key: value for key, value in expected.items() if key not in metadata
    }


def assert_coverage_job(job, expected):
    actual = deepcopy(job)
    for step, expected_step in zip(actual["steps"], expected["steps"]):
        if "uses" in expected_step:
            name = expected_step["uses"]
            assert re.fullmatch(re.escape(name) + r"@[0-9a-f]{40}", step.get("uses", "")), step
            step["uses"] = name
    assert actual == expected


@pytest.fixture(params=FILENAMES)
def workflow_pair(request):
    filename = request.param
    return (
        load_yaml((WORKFLOWS / filename).read_text(encoding="utf-8")),
        load_yaml(CONTRACTS[filename]),
    )


def test_workflow_has_no_codecov_uploads(workflow_pair):
    workflow, _ = workflow_pair
    assert_no_codecov(workflow)


def test_coverage_workflow_has_read_only_permissions(workflow_pair):
    workflow, _ = workflow_pair
    assert_workflow_permissions(workflow)


def test_coverage_workflow_context(workflow_pair):
    workflow, expected = workflow_pair
    assert_workflow_context(workflow, expected)


COVERAGE_JOBS = (
    ("ci.yml", "test"),
    ("integration.yml", "integration"),
    ("integration.yml", "chaos"),
    ("integration.yml", "coverage-gate"),
)


@pytest.mark.parametrize("filename,job_id", COVERAGE_JOBS)
def test_coverage_job_contract(filename, job_id):
    actual = load_yaml((WORKFLOWS / filename).read_text(encoding="utf-8"))
    expected = load_yaml(CONTRACTS[filename])
    assert_coverage_job(actual["jobs"][job_id], expected["jobs"][job_id])


CODECOV_MUTATIONS = (
    (
        "restored-uploader",
        "step",
        "uses",
        "codecov/codecov-action@303a32d7a59b442fa8d48b6a1cc6825c09c847a5",
    ),
    ("cli", "step", "run", "pip install codecov-cli && codecovcli upload-process -f coverage.xml"),
    (
        "curl",
        "step",
        "run",
        "curl -Os https://cli.codecov.io/latest/linux/codecov && ./codecov upload-process",
    ),
    ("test-results-action", "step", "uses", "codecov/test-results-action@" + "a" * 40),
    ("local-wrapper", "step", "uses", "./.github/actions/CoDeCoV"),
    ("docker-action", "step", "uses", "docker://codecov/codecov-cli:latest"),
    (
        "reusable-workflow",
        "job",
        "uses",
        "CODECOV/CODECOV-ACTION/.github/workflows/upload.yml@" + "a" * 40,
    ),
    ("mixed-case-script", "step", "run", "printf '%s' CoDeCoV"),
)


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize(
    "case,scope,key,value", CODECOV_MUTATIONS, ids=[case[0] for case in CODECOV_MUTATIONS]
)
def test_rejects_codecov_reference(filename, case, scope, key, value):
    workflow = load_yaml(CONTRACTS[filename])
    assert_no_codecov(workflow)
    workflow["jobs"]["added-job"] = {key: value} if scope == "job" else {"steps": [{key: value}]}
    with pytest.raises(AssertionError):
        assert_no_codecov(workflow)


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize(
    "permissions", [{"contents": "read", "id-token": "write"}, {"contents": "write"}, {}, []]
)
def test_rejects_permissions_changes(filename, permissions):
    workflow = load_yaml(CONTRACTS[filename])
    assert_workflow_permissions(workflow)
    workflow["permissions"] = permissions
    with pytest.raises(AssertionError):
        assert_workflow_permissions(workflow)


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize(
    "key,value",
    [
        ("env", {"PYTEST_ADDOPTS": "--no-cov"}),
        ("defaults", {"run": {"shell": "bash {0}", "working-directory": "tests"}}),
        ("concurrency", {"group": "coverage", "cancel-in-progress": "false"}),
        ("on", {"workflow_dispatch": ""}),
        ("name", "Different workflow"),
    ],
)
def test_rejects_workflow_context_changes(filename, key, value):
    expected = load_yaml(CONTRACTS[filename])
    actual = {**expected, key: value}
    assert_workflow_context(expected, expected)
    with pytest.raises(AssertionError):
        assert_workflow_context(actual, expected)


PYTEST_FLAGS = (
    "|| true",
    "; exit 0",
    "-k nothing",
    "-m never",
    "--deselect tests/example.py",
    "--ignore tests/unit",
    "--no-cov",
    "--maxfail=1",
    "--cov-config=other.ini",
    "--confcutdir=tests/unit",
)
JOB_CHANGES = [
    ("job", "env", {"PYTEST_ADDOPTS": "--no-cov"}),
    ("job", "defaults", {"run": {"shell": "bash {0}"}}),
    ("job", "container", {"image": "python:3.12"}),
    ("job", "runs-on", "windows-latest"),
    ("job", "if", "false"),
    ("job", "concurrency", "coverage"),
    ("job", "permissions", {"id-token": "write"}),
    ("job", "timeout-minutes", "1"),
    ("job", "name", "Different check"),
    ("test", "env", {"PYTEST_ADDOPTS": "--no-cov"}),
    ("test", "shell", "bash {0}"),
    ("test", "working-directory", "tests"),
    ("test", "continue-on-error", "true"),
    ("test", "if", "false"),
    ("checkout", "with", {"ref": "main"}),
    ("setup", "with", {"python-version": "3.9"}),
    ("checkout", "uses", "actions/checkout@v7"),
    ("checkout", "uses", "actions/checkout@" + "g" * 40),
    ("checkout", "uses", "other/checkout@" + "a" * 40),
    ("checkout", "uses", "actions/checkout@" + "a" * 39),
    ("install", "run", "pip install -e ."),
    ("insert", "run", 'echo "PYTEST_ADDOPTS=--no-cov" >> "$GITHUB_ENV"'),
    ("insert", "run", 'echo "/custom/bin" >> "$GITHUB_PATH"'),
    ("insert", "uses", "./.github/actions/setup"),
    ("reorder", "steps", None),
    ("omit", "path", None),
    *(("append", "run", flag) for flag in PYTEST_FLAGS),
]


def pinned_job(expected):
    actual = deepcopy(expected)
    for step in actual["steps"]:
        if "uses" in step:
            step["uses"] += "@" + "a" * 40
    return actual


@pytest.mark.parametrize("filename,job_id", COVERAGE_JOBS)
@pytest.mark.parametrize(
    "scope,key,value",
    JOB_CHANGES,
    ids=[f"{scope}-{key}-{i}" for i, (scope, key, _) in enumerate(JOB_CHANGES)],
)
def test_rejects_coverage_job_changes(filename, job_id, scope, key, value):
    expected = load_yaml(CONTRACTS[filename])["jobs"][job_id]
    actual = pinned_job(expected)
    assert_coverage_job(actual, expected)
    steps = actual["steps"]
    test_step = steps[3]
    if scope == "job":
        actual[key] = value
    elif scope == "insert":
        steps.insert(3, {key: value})
    elif scope == "reorder":
        steps[2], steps[3] = steps[3], steps[2]
    elif scope == "append":
        test_step["run"] = test_step["run"].rstrip() + f" {value}\n"
    elif scope == "omit":
        test_step["run"] = re.sub(r" tests/\S*", "", test_step["run"], count=1)
    else:
        target = {"checkout": steps[0], "setup": steps[1], "install": steps[2], "test": test_step}
        target[scope][key] = value
    with pytest.raises(AssertionError):
        assert_coverage_job(actual, expected)


@pytest.mark.parametrize(
    "filename,job_id,index,key,value",
    [
        ("ci.yml", "test", 4, "if", "false"),
        ("ci.yml", "test", 5, "run", "coverage report --fail-under=0"),
        ("ci.yml", "test", 6, "run", "coverage report --fail-under=46"),
        ("ci.yml", "test", 7, "with", {"path": "different.xml"}),
        ("ci.yml", "test", 8, "if", "success()"),
        ("integration.yml", "coverage-gate", 3, "id", "other-step"),
        ("integration.yml", "coverage-gate", 4, "if", "success()"),
        ("integration.yml", "coverage-gate", 4, "with", {"path": "different.xml"}),
    ],
)
def test_rejects_gate_or_artifact_changes(filename, job_id, index, key, value):
    expected = load_yaml(CONTRACTS[filename])["jobs"][job_id]
    actual = pinned_job(expected)
    actual["steps"][index][key] = value
    with pytest.raises(AssertionError):
        assert_coverage_job(actual, expected)


@pytest.mark.parametrize("filename,job_id", COVERAGE_JOBS)
def test_rejects_coverage_job_dependency_or_matrix_changes(filename, job_id):
    expected = load_yaml(CONTRACTS[filename])["jobs"][job_id]
    actual = pinned_job(expected)
    if "needs" in actual:
        actual["needs"].remove("chaos")
    else:
        actual["strategy"]["matrix"]["python-version"].pop()
    with pytest.raises(AssertionError):
        assert_coverage_job(actual, expected)
