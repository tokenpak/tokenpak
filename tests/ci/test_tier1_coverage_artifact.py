"""Pin the Tier-1 coverage job through its failure-only artifact upload."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"

EXPECTED = r"""
name: CI — Lint & Test
'on':
  push:
    branches:
    - main
    - develop
    paths:
    - tokenpak/**
    - tests/**
    - .github/workflows/ci.yml
    - pyproject.toml
    - docs/cli-reference.md
    - scripts/generate-cli-docs.py
    - scripts/ci_ruff.py
    - scripts/slim-install-smoke.sh
    - .importlinter
    - docs/import-debt-ledger.md
  pull_request:
    branches:
    - main
    - develop
    paths:
    - tokenpak/**
    - tests/**
    - .github/workflows/ci.yml
    - pyproject.toml
    - docs/cli-reference.md
    - scripts/generate-cli-docs.py
    - scripts/ci_ruff.py
    - scripts/slim-install-smoke.sh
    - .importlinter
    - docs/import-debt-ledger.md
  workflow_dispatch: ''
concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: 'true'
permissions:
  contents: read
  id-token: write
test:
  name: Test (Python ${{ matrix.python-version }})
  runs-on: ubuntu-latest
  strategy:
    fail-fast: 'false'
    matrix:
      python-version:
      - '3.10'
      - '3.11'
      - '3.12'
      - '3.13'
  steps:
  - name: Checkout repository
    uses: actions/checkout
  - name: Set up Python ${{ matrix.python-version }}
    uses: actions/setup-python
    with:
      python-version: ${{ matrix.python-version }}
      cache: pip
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
  - name: Upload coverage (Tier-1)
    uses: codecov/codecov-action
    if: matrix.python-version == '3.11'
    with:
      files: ./coverage.xml,./coverage-tier1.xml
      fail_ci_if_error: 'false'
      flags: phase2-coverage
      use_oidc: 'true'
  - name: Preserve failed Tier-1 coverage report
    if: ${{ failure() && !cancelled() && matrix.python-version == '3.11' && hashFiles('coverage-tier1.xml') != '' }}
    uses: actions/upload-artifact
    with:
      name: coverage-tier1
      path: coverage-tier1.xml
      if-no-files-found: ignore
"""


def test_tier1_coverage_preserves_the_report_on_failure() -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow.pop("jobs")["test"]
    artifact_name = "Preserve failed Tier-1 coverage report"
    artifact_steps = [step for step in job["steps"] if step.get("name") == artifact_name]
    assert len(artifact_steps) == 1, "Expected one failed Tier-1 coverage artifact upload"
    job["steps"] = job["steps"][: job["steps"].index(artifact_steps[0]) + 1]

    for step in job["steps"]:
        if "uses" in step:
            action, _, sha = step["uses"].partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", sha)
            step["uses"] = action

    assert {**workflow, "test": job} == yaml.load(EXPECTED, Loader=yaml.BaseLoader)
