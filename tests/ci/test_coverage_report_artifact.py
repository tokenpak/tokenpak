"""Pin coverage jobs and keep external uploads out of the coverage workflows."""

import hashlib
import os
import re
import shutil
import stat
import sys
import textwrap
import types
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

if sys.version_info < (3, 11):
    import tomli as tomllib
else:
    import tomllib

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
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


def codecov_locations(node, path=(), ancestors=()):
    """Return each mapping key and text value that names Codecov, in any case.

    The scan starts at the parsed document root and reads every mapping key,
    mapping value and sequence item. BaseLoader gives only text, lists and
    mappings with text keys, plus None for an empty document. Any other node
    fails the scan, and so does a container that contains itself.
    """
    if node is None or isinstance(node, str):
        return [("value", path)] if node and "codecov" in node.casefold() else []
    if not isinstance(node, (dict, list)):
        raise AssertionError(
            f"unsupported YAML node {type(node).__name__} at {format_location(path)}"
        )
    if any(node is ancestor for ancestor in ancestors):
        raise AssertionError(f"recursive YAML node at {format_location(path)}")
    ancestors = (*ancestors, node)
    found = []
    if isinstance(node, list):
        for index, item in enumerate(node):
            found += codecov_locations(item, (*path, index), ancestors)
        return found
    for key, value in node.items():
        if not isinstance(key, str):
            raise AssertionError(
                f"unsupported mapping key {type(key).__name__} at {format_location(path)}"
            )
        if "codecov" in key.casefold():
            found.append(("key", (*path, key)))
        found += codecov_locations(value, (*path, key), ancestors)
    return found


def format_location(path):
    return (
        "".join(f"[{part}]" if isinstance(part, int) else f"[{part!r}]" for part in path)
        or "<root>"
    )


def assert_no_codecov(workflow, filename):
    found = codecov_locations(workflow)
    assert not found, f"{filename}: Codecov in " + "; ".join(
        f"mapping key {format_location(path)}"
        if kind == "key"
        else f"value {format_location(path)}"
        for kind, path in found
    )


def assert_workflow_permissions(workflow):
    assert workflow.get("permissions") == {"contents": "read"}
    # No job widens the workflow grant: a job-level `permissions` replaces it.
    for job_id, job in workflow["jobs"].items():
        assert "permissions" not in job, (job_id, job["permissions"])


# Repository configuration that the pinned pytest and coverage commands read.
# The commands run from the repository root on paths under tests/, so pytest
# takes its settings from the first of these it finds from tests/ upward, and
# coverage reads its settings from the root.
PYTEST_SETTINGS = {
    "testpaths": ["tests"],
    "python_files": ["test_*.py"],
    "norecursedirs": [
        "tests/archive",
        "tests/_internal",
        ".git",
        "__pycache__",
        "*.egg-info",
        "dist",
        "build",
    ],
    "timeout": 30,
}
COVERAGE_SETTINGS = {"run": {"omit": ["tokenpak/**/tests/*"]}}
# Files that pytest 9 (pytest.toml to setup.cfg) or coverage 7 (.coveragerc to
# setup.cfg) read in place of, or before, pyproject.toml.
CONFIG_FILENAMES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "tox.ini",
    "setup.cfg",
    ".coveragerc",
    ".coveragerc.toml",
)
BUILD_SYSTEM = {"requires": ["setuptools>=64"], "build-backend": "setuptools.build_meta"}
SETUPTOOLS_DYNAMIC = {"version": {"attr": "tokenpak.__version__"}}
# `python -m pytest` and `python -m coverage` import from the repository root
# first, so the root holds no modules and only these packages.
ROOT_PACKAGES = {"tests", "tokenpak"}
# Import suffixes on every platform: source, bytecode, Windows and Unix extensions.
MODULE_SUFFIXES = (".py", ".pyw", ".pyc", ".pyd", ".so")
# SHA-256 of each conftest.py under tests/, with line endings read as LF. A
# change to one of them must be reviewed for its effect on the coverage runs.
CONFTEST_SHA256 = {
    "tests/benchmarks/conftest.py": "043c78ee5bec758f68cd619ccb569d2f31496beaebd9556e9e0d752b45442f20",
    "tests/companion/conftest.py": "279be73d020743aeb3a39bebfd2ac6f5d944a65340e1fb5ce0f01682d5825be2",
    "tests/companion/recall/conftest.py": "01edc168885f98a944593bbefe4e093db2d37c9abe2a35a7c39f803d527d60e6",
    "tests/conftest.py": "589e6a57929afb6cc112538847eed5addd4279b7f797ec8ae75a147d817a73e3",
    "tests/integration/conftest.py": "562349c1c1ae47c24dd8b2650c215e9040b5e9f425f9249748c82f6c4157ba31",
    "tests/orchestration/dispatch/conftest.py": "f3b54b14d43c5cc8d90e2bced9ba254fdedeafbb0aa9f776dd638c246beceae5",
    "tests/proxy/conftest.py": "583927ec1bf8e81ad6487922d4067869639852004d6811a9d060aaf50ec68e21",
    "tests/proxy/spend_guard/conftest.py": "3e96301133ce76804ca2531880cd22ca55e867c780265b8a65e978aa15b8325a",
    "tests/services/optimization/conftest.py": "77123fdf1880ba0be1de6249a19556c678727e585ef2596ffc42fac02fc17c58",
}


def is_junction(path):
    if hasattr(path, "is_junction"):
        return path.is_junction()
    # Python 3.10 and 3.11 have no Path.is_junction; a junction is a reparse point.
    attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def is_link(path):
    return path.is_symlink() or is_junction(path)


def walk_tests_dir(root):
    """Every path under tests/. A link fails, because pytest follows it and a walk may not."""
    paths = []
    for directory, dirnames, filenames in os.walk(root / "tests"):
        for name in (*dirnames, *filenames):
            path = Path(directory) / name
            assert not is_link(path), path.relative_to(root).as_posix()
            paths.append(path)
    return paths


def root_imports(root):
    """Modules and regular packages that the repository root provides to `python -m`."""
    found = set()
    for path in root.iterdir():
        if path.is_file() and path.name.endswith(MODULE_SUFFIXES):
            found.add(path.name)
        elif path.is_dir() and any(
            init.name.endswith(MODULE_SUFFIXES) for init in path.glob("__init__.*")
        ):
            found.add(path.name)
    return found


def assert_coverage_config(root):
    """Pin the pytest and coverage settings that the coverage commands read."""
    for name in (*CONFIG_FILENAMES, "conftest.py"):
        assert not (root / name).exists(), name
    assert root_imports(root) == ROOT_PACKAGES
    tree = walk_tests_dir(root)
    found = sorted(
        path.relative_to(root).as_posix()
        for path in tree
        if path.name in (*CONFIG_FILENAMES, "pyproject.toml")
    )
    assert not found, found
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["build-system"] == BUILD_SYSTEM
    assert "pytest11" not in pyproject["project"].get("entry-points", {})
    # setuptools can also read entry points from a file named under dynamic.
    assert pyproject["project"].get("dynamic") == ["version"]
    assert pyproject["tool"]["setuptools"].get("dynamic") == SETUPTOOLS_DYNAMIC
    tool = pyproject["tool"]
    assert set(tool["pytest"]) == {"ini_options"}, tool["pytest"]
    settings = dict(tool["pytest"]["ini_options"])
    markers = settings.pop("markers", [])
    assert isinstance(markers, list) and all(isinstance(marker, str) for marker in markers)
    assert settings == PYTEST_SETTINGS
    assert tool["coverage"] == COVERAGE_SETTINGS
    conftests = {
        path.relative_to(root).as_posix(): hashlib.sha256(
            path.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        for path in tree
        if path.name == "conftest.py"
    }
    assert conftests == CONFTEST_SHA256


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


@pytest.mark.parametrize("filename", FILENAMES)
def test_workflow_has_no_codecov_uploads(filename):
    assert_no_codecov(load_yaml((WORKFLOWS / filename).read_text(encoding="utf-8")), filename)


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


def codecov_case(case, place, snippet, *found, control=None):
    """A YAML snippet added to a workflow, where it names Codecov, and its control.

    A "job" snippet is added under `jobs:` and a "root" snippet at the top level.
    Without an explicit control, the control spells "coverage" in place of each
    Codecov spelling, so it parses to the same shape without the reference.
    """
    snippet = textwrap.dedent(snippet)
    if control is None:
        control = re.sub("codecov", "coverage", snippet, flags=re.IGNORECASE)
    else:
        control = textwrap.dedent(control)
    return pytest.param(place, snippet, control, found, id=case)


def job_path(*parts):
    return ("jobs", "extra", *parts)


SHA = "a" * 40
CODECOV_CASES = (
    codecov_case(
        "step-uses-restored-uploader",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: CodeCov/codecov-action@303a32d7a59b442fa8d48b6a1cc6825c09c847a5
        """,
        ("value", job_path("steps", 0, "uses")),
    ),
    codecov_case(
        "step-run-cli",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: pip install codecov-cli && CODECOVCLI upload-process -f coverage.xml
        """,
        ("value", job_path("steps", 0, "run")),
    ),
    codecov_case(
        "step-run-curl-block",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: |
                curl -Os https://cli.Codecov.io/latest/linux/uploader
                ./uploader upload-process
        """,
        ("value", job_path("steps", 0, "run")),
    ),
    codecov_case(
        "step-run-mixed-case-folded",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: >
                printf '%s'
                CoDeCoV
        """,
        ("value", job_path("steps", 0, "run")),
    ),
    codecov_case(
        "step-uses-test-results-action",
        "job",
        f"""
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: codecov/Test-Results-Action@{SHA}
        """,
        ("value", job_path("steps", 0, "uses")),
    ),
    codecov_case(
        "step-uses-local-wrapper",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: ./.github/actions/CoDeCoV
        """,
        ("value", job_path("steps", 0, "uses")),
    ),
    codecov_case(
        "step-uses-docker-action",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: docker://CODECOV/codecov-cli:latest
        """,
        ("value", job_path("steps", 0, "uses")),
    ),
    codecov_case(
        "job-uses-reusable-workflow",
        "job",
        f"""
        extra:
          uses: CODECOV/CODECOV-ACTION/.github/workflows/upload.yml@{SHA}
        """,
        ("value", job_path("uses")),
    ),
    codecov_case(
        "step-with-value",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: ./.github/actions/upload
              with:
                service: cOdEcOv
        """,
        ("value", job_path("steps", 0, "with", "service")),
    ),
    codecov_case(
        "step-with-key",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - uses: ./.github/actions/upload
              with:
                Codecov_Token: placeholder
        """,
        ("key", job_path("steps", 0, "with", "Codecov_Token")),
    ),
    codecov_case(
        "reusable-job-with",
        "job",
        """
        extra:
          uses: ./.github/workflows/upload.yml
          with:
            service: CodeCov
        """,
        ("value", job_path("with", "service")),
    ),
    codecov_case(
        "reusable-job-secrets-value",
        "job",
        """
        extra:
          uses: ./.github/workflows/upload.yml
          secrets:
            token: ${{ secrets.CODECOV_TOKEN }}
        """,
        ("value", job_path("secrets", "token")),
    ),
    codecov_case(
        "reusable-job-secrets-key",
        "job",
        """
        extra:
          uses: ./.github/workflows/upload.yml
          secrets:
            codeCOV_token: ${{ secrets.TOKEN }}
        """,
        ("key", job_path("secrets", "codeCOV_token")),
    ),
    codecov_case(
        "job-container",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          container:
            image: Codecov/codecov-cli:latest
          steps:
            - run: echo done
        """,
        ("value", job_path("container", "image")),
    ),
    codecov_case(
        "job-services-value",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          services:
            uploader:
              image: CODECOV/cli
          steps:
            - run: echo done
        """,
        ("value", job_path("services", "uploader", "image")),
    ),
    codecov_case(
        "job-services-key",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          services:
            CoDecov:
              image: busybox
          steps:
            - run: echo done
        """,
        ("key", job_path("services", "CoDecov")),
    ),
    codecov_case(
        "step-env-value",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: echo "$UPLOADER"
              env:
                UPLOADER: CoDeCoV
        """,
        ("value", job_path("steps", 0, "env", "UPLOADER")),
    ),
    codecov_case(
        "step-env-key",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: echo done
              env:
                CODECOV_TOKEN: placeholder
        """,
        ("key", job_path("steps", 0, "env", "CODECOV_TOKEN")),
    ),
    codecov_case(
        "step-shell",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: echo done
              shell: codecov-shell {0}
        """,
        ("value", job_path("steps", 0, "shell")),
    ),
    codecov_case(
        "job-env",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          env:
            UPLOAD: codeCOV
          steps:
            - run: echo done
        """,
        ("value", job_path("env", "UPLOAD")),
    ),
    codecov_case(
        "job-defaults",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          defaults:
            run:
              working-directory: ./CoDeCoV
          steps:
            - run: echo done
        """,
        ("value", job_path("defaults", "run", "working-directory")),
    ),
    codecov_case(
        "step-name",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - name: Upload to CodeCov
              run: echo done
        """,
        ("value", job_path("steps", 0, "name")),
    ),
    codecov_case(
        "step-id",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - id: coDECOv
              run: echo done
        """,
        ("value", job_path("steps", 0, "id")),
    ),
    codecov_case(
        "step-if",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - if: contains(github.ref, 'CODECOV')
              run: echo done
        """,
        ("value", job_path("steps", 0, "if")),
    ),
    codecov_case(
        "step-working-directory",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: echo done
              working-directory: ./codeCov
        """,
        ("value", job_path("steps", 0, "working-directory")),
    ),
    codecov_case(
        "job-id-key",
        "job",
        """
        Codecov-upload:
          runs-on: ubuntu-latest
          steps:
            - run: echo done
        """,
        ("key", ("jobs", "Codecov-upload")),
    ),
    codecov_case(
        "nested-sequences",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          strategy:
            matrix:
              include:
                - uploader: [first, [second, CoDeCoV]]
          steps:
            - run: echo done
        """,
        ("value", job_path("strategy", "matrix", "include", 0, "uploader", 1, 1)),
    ),
    codecov_case(
        "reused-alias",
        "job",
        """
        extra:
          runs-on: ubuntu-latest
          steps:
            - run: echo one
              env: &shared
                SERVICE: CodeCOV
            - run: echo two
              env: *shared
        """,
        ("value", job_path("steps", 0, "env", "SERVICE")),
        ("value", job_path("steps", 1, "env", "SERVICE")),
    ),
    codecov_case(
        "double-quoted-escape",
        "job",
        r"""
        extra:
          runs-on: ubuntu-latest
          steps:
            - name: "Upload to \x43odecov"
              run: echo done
        """,
        ("value", job_path("steps", 0, "name")),
        control=r"""
        extra:
          runs-on: ubuntu-latest
          steps:
            - name: "Upload to \x43overage"
              run: echo done
        """,
    ),
    codecov_case(
        "root-env-key",
        "root",
        """
        env:
          CodeCov_Token: placeholder
        """,
        ("key", ("env", "CodeCov_Token")),
    ),
    codecov_case(
        "root-key",
        "root",
        """
        x-CODECOV: [enabled]
        """,
        ("key", ("x-CODECOV",)),
    ),
)


def add_snippet(text, place, snippet):
    if place == "job":
        snippet = textwrap.indent(snippet, "  ")
    return text + snippet


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize("place,snippet,control,found", CODECOV_CASES)
def test_rejects_codecov_reference(filename, place, snippet, control, found):
    text = CONTRACTS[filename]
    assert_no_codecov(load_yaml(text), filename)
    controlled = load_yaml(add_snippet(text, place, control))
    assert codecov_locations(controlled) == []
    mutated = load_yaml(add_snippet(text, place, snippet))
    assert codecov_locations(mutated) == list(found)
    with pytest.raises(AssertionError) as error:
        assert_no_codecov(mutated, filename)
    assert str(error.value).startswith(f"{filename}: Codecov in ")
    for _, path in found:
        assert format_location(path) in str(error.value)


@pytest.mark.parametrize(
    "node,found",
    [
        (None, []),
        ("", []),
        ({"jobs": {"empty": "", "steps": [], "with": {}}}, []),
        ("code cov", []),
        ("c-o-d-e-c-o-v", []),
        ("CODECOV", [("value", ())]),
        (["", {"": "CoDeCoV"}], [("value", (1, ""))]),
    ],
)
def test_codecov_scan_handles_empty_and_scalar_nodes(node, found):
    assert codecov_locations(node) == found


@pytest.mark.parametrize(
    "node",
    [
        {"jobs": 1},
        {"jobs": True},
        {"jobs": 1.5},
        {"jobs": ("codecov",)},
        {"jobs": b"codecov"},
        {"jobs": object()},
        {1: "x"},
        {("codecov",): "x"},
    ],
    ids=["int", "bool", "float", "tuple", "bytes", "object", "int-key", "tuple-key"],
)
def test_codecov_scan_rejects_unsupported_nodes(node):
    with pytest.raises(AssertionError, match="unsupported"):
        codecov_locations(node)


def test_codecov_scan_rejects_recursive_nodes():
    node = {"jobs": []}
    node["jobs"].append(node)
    with pytest.raises(AssertionError, match="recursive YAML node at \\['jobs'\\]\\[0\\]"):
        codecov_locations(node)
    with pytest.raises(yaml.constructor.ConstructorError, match="recursive"):
        load_yaml("jobs: &loop [*loop]\n")


PERMISSIONS = (
    {"contents": "read", "id-token": "write"},
    {"id-token": "write"},
    {"contents": "write"},
    {"contents": "read"},
    {},
    [],
    "write-all",
    "read-all",
    "",
)


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize("permissions", [p for p in PERMISSIONS if p != {"contents": "read"}])
def test_rejects_permissions_changes(filename, permissions):
    workflow = load_yaml(CONTRACTS[filename])
    assert_workflow_permissions(workflow)
    workflow["permissions"] = permissions
    with pytest.raises(AssertionError):
        assert_workflow_permissions(workflow)


@pytest.mark.parametrize("filename", FILENAMES)
@pytest.mark.parametrize("permissions", PERMISSIONS)
@pytest.mark.parametrize("where", ["added-job", "coverage-job"])
def test_rejects_job_permissions(filename, permissions, where):
    workflow = load_yaml(CONTRACTS[filename])
    assert_workflow_permissions(workflow)
    if where == "added-job":
        workflow["jobs"]["extra"] = {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}
        assert_workflow_permissions(workflow)
        job = workflow["jobs"]["extra"]
    else:
        job = next(iter(workflow["jobs"].values()))
    job["permissions"] = permissions
    with pytest.raises(AssertionError):
        assert_workflow_permissions(workflow)


def test_coverage_config_is_pinned():
    assert_coverage_config(ROOT)


@pytest.fixture
def config_copy(tmp_path):
    shutil.copy(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    for name in (*CONFTEST_SHA256, "tests/__init__.py", "tokenpak/__init__.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    assert_coverage_config(tmp_path)
    return tmp_path


def edit_pyproject(root, old, new):
    path = root / "pyproject.toml"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


# Each file name is written out, so that a name dropped from CONFIG_FILENAMES fails.
CONFIG_INI = "[pytest]\naddopts = --no-cov\n"
CONFIG_CHANGES = [
    ("root-pytest.toml", "pytest.toml", CONFIG_INI),
    ("root-.pytest.toml", ".pytest.toml", CONFIG_INI),
    ("root-pytest.ini", "pytest.ini", CONFIG_INI),
    ("root-.pytest.ini", ".pytest.ini", CONFIG_INI),
    ("root-tox.ini", "tox.ini", CONFIG_INI),
    ("root-setup.cfg", "setup.cfg", CONFIG_INI),
    ("root-.coveragerc", ".coveragerc", CONFIG_INI),
    ("root-.coveragerc.toml", ".coveragerc.toml", CONFIG_INI),
    ("root-conftest", "conftest.py", "def pytest_configure(config):\n    pass\n"),
    ("tests-pytest.toml", "tests/pytest.toml", CONFIG_INI),
    ("tests-.pytest.toml", "tests/.pytest.toml", CONFIG_INI),
    ("tests-pytest.ini", "tests/pytest.ini", CONFIG_INI),
    ("tests-.pytest.ini", "tests/.pytest.ini", CONFIG_INI),
    ("tests-tox.ini", "tests/tox.ini", CONFIG_INI),
    ("tests-setup.cfg", "tests/setup.cfg", CONFIG_INI),
    ("tests-.coveragerc", "tests/.coveragerc", CONFIG_INI),
    ("tests-.coveragerc.toml", "tests/.coveragerc.toml", CONFIG_INI),
    ("nested-pytest-toml", "tests/integrations/.pytest.toml", '[pytest]\naddopts = ["--no-cov"]\n'),
    ("root-module", "pytest.py", "raise SystemExit(0)\n"),
    ("root-setup-py", "setup.py", "import setuptools\n"),
    ("root-bytecode", "coverage.pyc", ""),
    ("root-extension", "coverage.cpython-312-x86_64-linux-gnu.so", ""),
    ("root-windows-extension", "coverage.cp312-win_amd64.pyd", ""),
    ("root-windowed-module", "pytest.pyw", ""),
    ("root-extension-package", "pytest/__init__.abi3.so", ""),
    ("root-package", "coverage/__init__.py", ""),
    ("root-bytecode-package", "pytest/__init__.pyc", ""),
    (
        "build-backend",
        None,
        (
            'build-backend = "setuptools.build_meta"',
            'build-backend = "backend"\nbackend-path = ["."]',
        ),
    ),
    (
        "dynamic-entry-points",
        None,
        ('dynamic = ["version"]', 'dynamic = ["version", "entry-points"]'),
    ),
    (
        "setuptools-dynamic-entry-points",
        None,
        (
            'version = {attr = "tokenpak.__version__"}\n',
            'version = {attr = "tokenpak.__version__"}\nentry-points = {file = ["entry_points.cfg"]}\n',
        ),
    ),
    (
        "pytest11-entry-point",
        None,
        (
            "[project.urls]\n",
            '[project.entry-points.pytest11]\nnocov = "tokenpak.nocov"\n\n[project.urls]\n',
        ),
    ),
    (
        "nested-pyproject",
        "tests/integrations/pyproject.toml",
        '[tool.pytest.ini_options]\naddopts = "--no-cov"\n',
    ),
    ("added-conftest", "tests/chaos/conftest.py", "collect_ignore = ['test_chaos.py']\n"),
    ("edited-conftest", "tests/conftest.py", "\npytest_plugins = []\n"),
    ("addopts", None, ("timeout = 30\n", 'timeout = 30\naddopts = "--no-cov"\n')),
    ("timeout", None, ("timeout = 30\n", "timeout = 1\n")),
    ("testpaths", None, ('testpaths = [\n    "tests",\n', 'testpaths = [\n    "tests/unit",\n')),
    (
        "norecursedirs",
        None,
        ('    "tests/archive",\n', '    "tests/archive",\n    "tests/chaos",\n'),
    ),
    ("python-files", None, ('    "test_*.py",\n', '    "test_*.py",\n    "check_*.py",\n')),
    ("markers-type", None, ("markers = [", "markers = 0\nunused = [")),
    ("markers-item-type", None, ("markers = [", "markers = [1,")),
    (
        "coverage-omit",
        None,
        ('    "tokenpak/**/tests/*",\n', '    "tokenpak/**/tests/*",\n    "tokenpak/*",\n'),
    ),
    (
        "coverage-report",
        None,
        (
            "[tool.coverage.run]\n",
            '[tool.coverage.report]\nexclude_lines = ["return"]\n\n[tool.coverage.run]\n',
        ),
    ),
    (
        "native-pytest-table",
        None,
        ("[tool.black]\n", '[tool.pytest]\naddopts = ["--no-cov"]\n\n[tool.black]\n'),
    ),
]


@pytest.mark.parametrize(
    "case,path,change", CONFIG_CHANGES, ids=[case[0] for case in CONFIG_CHANGES]
)
def test_rejects_coverage_config_changes(config_copy, case, path, change):
    if path is None:
        edit_pyproject(config_copy, *change)
    else:
        target = config_copy / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as file:
            file.write(change)
    with pytest.raises(AssertionError):
        assert_coverage_config(config_copy)


@pytest.mark.parametrize("markers,accepted", [("[]", True), ('"x"', False), ("{}", False)])
def test_coverage_config_markers_must_be_a_list_of_text(config_copy, markers, accepted):
    path = config_copy / "pyproject.toml"
    text, count = re.subn(
        r"^markers = \[.*?^\]$",
        f"markers = {markers}",
        path.read_text(encoding="utf-8"),
        flags=re.DOTALL | re.MULTILINE,
    )
    assert count == 1
    path.write_text(text, encoding="utf-8")
    if accepted:
        assert_coverage_config(config_copy)
    else:
        with pytest.raises(AssertionError):
            assert_coverage_config(config_copy)


def make_link(target, link):
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        if sys.platform != "win32" or not target.is_dir():
            pytest.skip("this account cannot create a symbolic link")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_coverage_config_rejects_links_under_tests(config_copy, kind):
    target = config_copy / "vendor"
    target.mkdir()
    (target / "pytest.ini").write_text("[pytest]\naddopts = --no-cov\n", encoding="utf-8")
    (target / "conftest.py").write_text("collect_ignore = []\n", encoding="utf-8")
    if kind == "directory":
        make_link(target, config_copy / "tests/linked")
    else:
        make_link(target / "conftest.py", config_copy / "tests/linked_conftest.py")
    with pytest.raises(AssertionError) as error:
        assert_coverage_config(config_copy)
    # The link itself is refused, whether or not the walk would enter it.
    assert str(error.value).startswith(
        "tests/linked\n" if kind == "directory" else "tests/linked_conftest.py\n"
    )


class FakePath:
    def __init__(self, symlink, junction):
        self.symlink, self.junction = symlink, junction

    def is_symlink(self):
        return self.symlink

    def is_junction(self):
        return self.junction


@pytest.mark.parametrize(
    "symlink,junction,expected",
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_is_link_detects_symlinks_and_junctions(symlink, junction, expected):
    assert is_link(FakePath(symlink, junction)) is expected


class OldPath:
    def is_symlink(self):
        return False


@pytest.mark.parametrize(
    "attributes,expected", [(stat.FILE_ATTRIBUTE_REPARSE_POINT, True), (0, False), (None, False)]
)
def test_is_link_reads_reparse_points_without_is_junction(monkeypatch, attributes, expected):
    result = (
        types.SimpleNamespace()
        if attributes is None
        else types.SimpleNamespace(st_file_attributes=attributes)
    )
    monkeypatch.setattr(os, "lstat", lambda path: result)
    assert is_link(OldPath()) is expected


def test_coverage_config_allows_other_root_directories(config_copy):
    (config_copy / "docs").mkdir()
    (config_copy / "docs/notes.md").write_text("notes\n", encoding="utf-8")
    (config_copy / "scripts").mkdir()
    (config_copy / "scripts/tool.py").write_text("print()\n", encoding="utf-8")
    assert_coverage_config(config_copy)


def test_coverage_config_rejects_a_missing_conftest(config_copy):
    (config_copy / "tests/proxy/conftest.py").unlink()
    with pytest.raises(AssertionError):
        assert_coverage_config(config_copy)


def test_coverage_config_reads_crlf_conftest_as_lf(config_copy):
    path = config_copy / "tests/conftest.py"
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert_coverage_config(config_copy)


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
    ("job", "continue-on-error", "true"),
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
    ("checkout", "uses", "actions/checkout@" + "a" * 41),
    ("checkout", "uses", "actions/checkout@" + "a" * 40 + " # v7"),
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


def test_coverage_job_matches_action_names_literally():
    expected = {"steps": [{"uses": "actions/set.up"}]}
    assert_coverage_job({"steps": [{"uses": "actions/set.up@" + "a" * 40}]}, expected)
    with pytest.raises(AssertionError):
        assert_coverage_job({"steps": [{"uses": "actions/setxup@" + "a" * 40}]}, expected)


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
