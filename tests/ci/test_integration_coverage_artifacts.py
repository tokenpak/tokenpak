"""Check that failed matrix suites retain coverage and still fail CI."""

import os
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from tests.ci._steps import refusing_step

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/integration.yml"
MATRIX_VERSION = "${{ matrix.python-version }}"
SUITES = [
    ("integration", "Integration", "integrations"),
    ("chaos", "Chaos", "chaos"),
]


def test_matrix_contract_runs_without_repository_pytest_configuration():
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["breaking-change-detection"]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": "Breaking Change Detection",
        "runs-on": "ubuntu-latest",
        "if": "github.event_name == 'pull_request'",
        "permissions": {"contents": "read"},
        "timeout-minutes": "30",
    }
    checkout, setup, install, contract = job["steps"][:4]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup["uses"])
    assert checkout == {
        "uses": checkout["uses"],
        "with": {"fetch-depth": "0", "persist-credentials": "false"},
    }
    assert setup == {
        "name": "Set up Python 3.12",
        "uses": setup["uses"],
        "with": {"python-version": "3.12"},
    }
    assert install == {"name": "Install dependencies", "run": 'pip install -e ".[dev]"'}
    assert contract == {
        "name": "Check matrix coverage contract",
        "run": (
            "python -m pytest -c /dev/null --noconftest -q "
            "tests/ci/test_integration_coverage_artifacts.py"
        ),
        "env": {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    }
    assert job["steps"][4:] == [
        {
            "name": "Replay the fixed corpus and run the parser properties",
            "env": {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            "run": 'git worktree add --quiet --detach "$RUNNER_TEMP/pr-base" HEAD^1\n'
            'python -I -B "$RUNNER_TEMP/pr-base/scripts/ci/lossless_replay.py" "$RUNNER_TEMP/pr-base" .\n'
            'python -m pip install -r "$RUNNER_TEMP/pr-base/tests/ci/requirements-properties.txt"\n'
            "python -c 'import hypothesis'\n"
            'python -m pytest --import-mode=importlib -c /dev/null --noconftest -q "$RUNNER_TEMP/pr-base/tests/ci/test_parser_properties.py"\n',
        },
        {"name": "Check config schema version", "run": "python scripts/check_schema_version.py"},
        {
            "name": "Detect CLI command renames (deprecation check)",
            "run": "python scripts/check_cli_compat.py",
        },
        {
            "name": "Detect required config field additions (migration check)",
            "run": "python scripts/check_config_migration.py",
        },
        {
            "name": "Enforce formatting, lint and import boundaries",
            "env": {"PRIVATE_TERMS": "${{ secrets.PRIVATE_TERMS }}"},
            "run": "set -eo pipefail\n"
            "{\n"
            "  unset PRIVATE_TERMS  # Only the mask needs it.\n"
            "  python scripts/ci_ruff.py\n"
            "  lint-imports\n"
            "} 2>&1 | python3 -S scripts/release_gate/private_terms.py --mask\n",
        },
        {
            "name": "Require strict typing on changes and no new diagnostics",
            "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
            "run": "python -m pip install mypy==2.5.0\n"
            'printf \'{"pull_request":{"base":{"sha":"%s"},"head":{"sha":"%s"}}}\' '
            '"$(git rev-parse HEAD^1)" "$HEAD_SHA" > "$RUNNER_TEMP/event.json"\n'
            'GITHUB_EVENT_PATH="$RUNNER_TEMP/event.json" '
            'python -I -B "$RUNNER_TEMP/pr-base/scripts/ci/patch_checks.py" types\n',
        },
    ]


@pytest.mark.parametrize(
    ("suite", "label", "directory"),
    SUITES,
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
        "permissions": {"contents": "read"},
    }

    job = workflow["jobs"][suite]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": f"{label} Tests (Python {MATRIX_VERSION})",
        "runs-on": "ubuntu-latest",
        "strategy": {
            "fail-fast": "false",
            "matrix": {"python-version": ["3.11", "3.12", "3.13"]},
        },
    }

    assert len(job["steps"]) == 7, f"{suite} is missing its failed coverage artifact step"
    checkout, refuse, setup, install, tests, kept, artifact = job["steps"]
    assert refuse == refusing_step(f"coverage-{suite}.xml")
    for action, step in (
        ("actions/checkout", checkout),
        ("actions/setup-python", setup),
        ("actions/upload-artifact", kept),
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
    assert kept == {
        "name": f"Keep {suite} coverage for the upload",
        "uses": kept["uses"],
        "if": "matrix.python-version == '3.12'",
        "with": {"name": f"codecov-{suite}", "path": report, "retention-days": "1"},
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
            "retention-days": "30",
        },
    }


@pytest.mark.parametrize(("suite", "_label", "directory"), SUITES)
@pytest.mark.parametrize("should_fail", [False, True], ids=["passing", "failing"])
def test_matrix_pytest_exit_status_and_xml(tmp_path, suite, _label, directory, should_fail):
    pytest.importorskip("pytest_cov")
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step = workflow["jobs"][suite]["steps"][4]
    command = shlex.split(step["run"].replace("\\\n", ""))

    # Keep the project's pytest and coverage configuration, including conftest
    # discovery, while substituting a tiny test and measured package.
    suite_path = Path("tests") / directory
    config_names = (
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "tox.ini",
        "setup.cfg",
        ".coveragerc",
        "conftest.py",
    )
    probe_paths = {suite_path}
    for fixture in (ROOT / suite_path).rglob("conftest.py"):
        relative = fixture.relative_to(ROOT)
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixture, target)
        probe_paths.add(relative.parent)
    for folder in (Path("."), Path("tests"), suite_path):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        for name in config_names:
            source = ROOT / folder / name
            if source.is_file():
                shutil.copyfile(source, tmp_path / folder / name)

    package = tmp_path / "tokenpak"
    package.mkdir()
    (package / "coverage_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "__init__.py").touch()
    for folder in probe_paths:
        (tmp_path / folder / "test_coverage_probe.py").write_text(
            "import pytest\n"
            "from tokenpak.coverage_probe import VALUE\n\n"
            f"@pytest.mark.{suite}\n"
            "def test_coverage_probe():\n"
            f"    assert VALUE == {2 if should_fail else 1}\n",
            encoding="utf-8",
        )

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTEST_PLUGINS"}
        and not key.startswith(("COVERAGE_", "COV_CORE_"))
    }
    env.update(step["env"])
    result = subprocess.run(
        [sys.executable, "-m", *command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    output = result.stdout + result.stderr
    count = len(probe_paths)
    assert result.returncode == int(should_fail), output
    assert f"{count} {'failed' if should_fail else 'passed'}" in output, output

    report = tmp_path / f"coverage-{suite}.xml"
    assert report.is_file(), output
    assert (
        ET.parse(report).find(".//class[@filename='coverage_probe.py']/lines/line[@hits='1']")
        is not None
    )
