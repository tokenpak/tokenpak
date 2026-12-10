"""Keep the pre-push wrapper's arguments in sync with the CI lint job."""

import re
from collections import Counter
from copy import deepcopy

import pytest
import yaml

from scripts import ci_ruff


def test_wrapper_checks_match_ci_lint_commands() -> None:
    workflow = yaml.load(ci_ruff.WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    (step,) = (
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if "run" in step and "ruff check" in step["run"]
    )
    # CI and the wrapper run the checks in different orders. Compare complete
    # lines so omitted paths, extra flags, and shell suffixes are visible.
    ci_commands = Counter(_run_lines(step["run"]))
    wrapper_commands = Counter(" ".join(("ruff", *check)) for check in ci_ruff.CHECKS)
    assert wrapper_commands == ci_commands


def _ci_commands(text: str) -> Counter:
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    (step,) = (
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if "run" in step and "ruff check" in step["run"]
    )
    return Counter(_run_lines(step["run"]))


def _wrapper_commands() -> Counter:
    return Counter(" ".join(("ruff", *check)) for check in ci_ruff.CHECKS)


def test_drift_check_detects_changed_ci_paths_and_flags() -> None:
    text = ci_ruff.WORKFLOW.read_text(encoding="utf-8")
    assert _ci_commands(text) == _wrapper_commands()
    for old, new in (
        ("ruff format --check tokenpak/ tests/", "ruff format --check tokenpak/"),
        ("--select=E,F,W,I", "--select=E,F,W"),
        ("--ignore=E501,E701,E702,E402,E741,F841", "--ignore=E501,E701,E702,E402,E741"),
        ("ruff check tokenpak/ tests/", "ruff check tokenpak/ tests/ scripts/"),
    ):
        assert text.count(old) == 1, old
        assert _ci_commands(text.replace(old, new)) != _wrapper_commands(), old


def test_wrapper_job_picks_one_python_on_every_runner() -> None:
    workflow = yaml.load(ci_ruff.WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["ruff-wrapper"]
    assert job["strategy"]["matrix"] == {
        "os": ["ubuntu-latest", "windows-latest"],
        "mode": ["uvx", "venv"],
    }
    (step,) = (s for s in job["steps"] if "scripts/ci_ruff.py" in s.get("run", ""))
    # Get-Command lists every python on the runner PATH; one path is needed.
    assert "Get-Command python -CommandType Application | Select-Object -First 1)" in step["run"]


# Explicit execution contract, independent of the workflow under test. Only
# presentation names, whole-line shell comments and action SHA values may vary.
_EXPECTED = """
on:
  push:
    branches: [main, develop]
    paths: &paths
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
    branches: [main, develop]
    paths: *paths
  workflow_dispatch:
concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true
permissions:
  contents: read
  id-token: write
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@SHA
      - uses: actions/setup-python@SHA
        with:
          python-version: '3.11'
          cache: pip
      - run: |
          python -m pip install --upgrade pip
          pip install "ruff==0.16.0"
      - run: |
          ruff check tokenpak/ tests/ --select=E,F,W,I --ignore=E501,E701,E702,E402,E741,F841
          ruff format --check tokenpak/ tests/
  ruff-wrapper:
    runs-on: ${{ matrix.os }}
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, windows-latest]
        mode: [uvx, venv]
    steps:
      - uses: actions/checkout@SHA
      - uses: actions/setup-python@SHA
        with:
          python-version: '3.11'
      - if: matrix.mode == 'uvx'
        run: python -m pip install "uv==0.9.30"
      - shell: pwsh
        env:
          RUFF_WRAPPER_MODE: ${{ matrix.mode }}
        run: |
          $python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
          if ($env:RUFF_WRAPPER_MODE -eq 'venv') {
            $env:PATH = Split-Path -Parent $python
          }
          $output = & $python scripts/ci_ruff.py
          $status = $LASTEXITCODE
          $output | Write-Output
          Write-Output "Ruff wrapper exit code: $status"
          if ($status -ne 0) { exit $status }
          if ($output -cnotcontains "Ruff runner: $env:RUFF_WRAPPER_MODE") {
            throw "Expected Ruff runner: $env:RUFF_WRAPPER_MODE"
          }
"""


def _run_lines(script):
    return [
        line.strip()
        for line in script.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _assert_workflow_contract(workflow):
    expected = yaml.load(_EXPECTED, Loader=yaml.BaseLoader)
    actual = deepcopy(workflow)
    actual.pop("name", None)
    actual["jobs"] = {key: actual["jobs"][key] for key in expected["jobs"]}
    for job in actual["jobs"].values():
        job.pop("name", None)
        for step in job["steps"]:
            step.pop("name", None)
            if "uses" in step:
                action, separator, sha = step["uses"].partition("@")
                assert separator and re.fullmatch(r"[0-9a-fA-F]{40}", sha), step
                step["uses"] = action + "@SHA"
    for document in (actual, expected):
        for job in document["jobs"].values():
            for step in job["steps"]:
                if "run" in step:
                    step["run"] = _run_lines(step["run"])
    assert actual == expected


def _workflow():
    return yaml.load(ci_ruff.WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_workflow_execution_contract():
    _assert_workflow_contract(_workflow())


def _mutations():
    """Each case changes only one execution control in a fresh workflow."""
    cases = []

    def set_value(name, path, value):
        cases.append(pytest.param(path, value, id=name))

    def run_change(name, job, old, new):
        script = yaml.load(_EXPECTED, Loader=yaml.BaseLoader)["jobs"][job]["steps"][3]["run"]
        assert script.count(old) == 1, name
        set_value(name, ("jobs", job, "steps", 3, "run"), script.replace(old, new))

    wrapper = ("jobs", "ruff-wrapper")
    set_value("fail_fast_true", (*wrapper, "strategy", "fail-fast"), "true")
    for name, old, new in (
        (
            "remove_mode_validation",
            'if ($output -cnotcontains "Ruff runner: $env:RUFF_WRAPPER_MODE") {\n  throw "Expected Ruff runner: $env:RUFF_WRAPPER_MODE"\n}',
            "",
        ),
        ("case_insensitive_validation", "-cnotcontains", "-notcontains"),
        (
            "mask_wrapper_failure",
            "if ($status -ne 0) { exit $status }",
            "if ($status -ne 0) { exit 0 }",
        ),
        (
            "remove_venv_path",
            "$env:PATH = Split-Path -Parent $python",
            "# PATH restriction removed",
        ),
        ("multiple_python_paths", " | Select-Object -First 1", ""),
        (
            "late_status_capture",
            "$status = $LASTEXITCODE\n$output | Write-Output",
            "$output | Write-Output\n$status = $LASTEXITCODE",
        ),
        ("remove_exit_check", "if ($status -ne 0) { exit $status }", ""),
        ("remove_invocation", "$output = & $python scripts/ci_ruff.py", ""),
        ("wrong_mode_branch", "-eq 'venv'", "-eq 'uvx'"),
    ):
        run_change(name, "ruff-wrapper", old, new)
    for job in ("lint", "ruff-wrapper"):
        prefix = ("jobs", job)
        for key, value in (
            ("if", "false"),
            ("continue-on-error", "true"),
            ("env", {"PYTEST_ADDOPTS": "-k nothing"}),
            ("defaults", {"run": {"shell": "bash {0}"}}),
            ("concurrency", "all-branches"),
            ("container", "python:3.11"),
            ("needs", "docs-audit"),
        ):
            set_value(f"{job}_{key}", (*prefix, key), value)
        set_value(f"{job}_checkout_ref", (*prefix, "steps", 0, "with"), {"ref": "main"})
        for index in range(4):
            for key, value in (
                ("if", "false"),
                ("continue-on-error", "true"),
                ("env", {"PATH": "/tmp"}),
                ("shell", "bash {0}"),
                ("working-directory", "/tmp"),
            ):
                set_value(f"{job}_step{index}_{key}", (*prefix, "steps", index, key), value)
        for index, action in ((0, "actions/checkout"), (1, "actions/setup-python")):
            for label, pin in (
                ("tag", "v7"),
                ("short", "a" * 39),
                ("long", "a" * 41),
                ("non_hex", "g" * 40),
                ("unicode", "１" * 40),
                ("prefix", "x" + "a" * 40),
                ("suffix", "a" * 40 + "\n"),
            ):
                set_value(
                    f"{job}_action{index}_{label}",
                    (*prefix, "steps", index, "uses"),
                    action + "@" + pin,
                )
            set_value(
                f"{job}_action{index}_identity",
                (*prefix, "steps", index, "uses"),
                "other/action@" + "a" * 40,
            )
    set_value("wrapper_wrong_runner", (*wrapper, "runs-on"), "ubuntu-latest")
    set_value("workflow_wrong_cwd", ("defaults",), {"run": {"working-directory": "/tmp"}})
    set_value("wrapper_wrong_shell", (*wrapper, "steps", 3, "shell"), "bash")
    set_value("wrapper_mode_env", (*wrapper, "steps", 3, "env"), {"RUFF_WRAPPER_MODE": "uvx"})
    set_value("wrapper_python_version", (*wrapper, "steps", 1, "with", "python-version"), "3.10")
    set_value("uv_guard_disabled", (*wrapper, "steps", 2, "if"), "false")
    set_value(
        "uv_version_changed", (*wrapper, "steps", 2, "run"), 'python -m pip install "uv==0.9.29"'
    )
    expected = yaml.load(_EXPECTED, Loader=yaml.BaseLoader)
    for event in ("push", "pull_request"):
        set_value(
            f"{event}_filter_omits_wrapper",
            ("on", event, "paths"),
            [p for p in expected["on"][event]["paths"] if p != "scripts/ci_ruff.py"],
        )
        set_value(f"{event}_branch_omits_main", ("on", event, "branches"), ["develop"])
    set_value("workflow_concurrency_changed", ("concurrency", "group"), "all-branches")
    set_value("workflow_env", ("env",), {"PYTEST_ADDOPTS": "-k nothing"})
    set_value("workflow_permissions", ("permissions",), {})
    set_value(
        "matrix_exclude", (*wrapper, "strategy", "matrix", "exclude"), [{"os": "windows-latest"}]
    )
    for job in ("lint", "ruff-wrapper"):
        for name, step in (
            ("path", {"name": "Prepare PATH", "run": 'echo /tmp >> "$GITHUB_PATH"'}),
            ("env", {"run": 'echo PYTEST_ADDOPTS=-k nothing >> "$GITHUB_ENV"'}),
            ("action", {"uses": "other/action@" + "a" * 40}),
        ):
            steps = deepcopy(expected["jobs"][job]["steps"])
            for s in steps:
                if "uses" in s:
                    s["uses"] = s["uses"].replace("@SHA", "@" + "a" * 40)
            steps.insert(2, step)
            set_value(f"{job}_injected_{name}", ("jobs", job, "steps"), steps)
    for name, old, new in (
        (
            "control_format_path",
            "ruff format --check tokenpak/ tests/",
            "ruff format --check tokenpak/",
        ),
        ("control_select_flag", "--select=E,F,W,I", "--select=E,F,W"),
        (
            "ignore_flag",
            "--ignore=E501,E701,E702,E402,E741,F841",
            "--ignore=E501,E701,E702,E402,E741",
        ),
        ("extra_path", "ruff check tokenpak/ tests/", "ruff check tokenpak/ tests/ scripts/"),
        (
            "mask_or_true",
            "ruff format --check tokenpak/ tests/",
            "ruff format --check tokenpak/ tests/ || true",
        ),
        (
            "mask_exit_zero",
            "ruff format --check tokenpak/ tests/",
            "ruff format --check tokenpak/ tests/; exit 0",
        ),
    ):
        run_change(name, "lint", old, new)
    return cases


@pytest.mark.parametrize("path,value", _mutations())
def test_workflow_rejects_execution_mutation(path, value):
    candidate = _workflow()
    target = candidate
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(AssertionError):
        _assert_workflow_contract(candidate)


@pytest.mark.parametrize("change", ["names", "comments", "action_shas", "unrelated_job"])
def test_workflow_accepts_presentation_and_action_pin_updates(change, tmp_path, monkeypatch):
    candidate = _workflow()
    if change == "names":
        candidate.pop("name", None)
    for job in candidate["jobs"].values():
        if change == "names":
            job["name"] = "New display name"
        for step in job["steps"]:
            if change == "names":
                step.pop("name", None)
            if change == "comments" and "run" in step:
                step["run"] = "# harmless comment\n" + step["run"] + "\n# another comment\n"
            if change == "action_shas" and "uses" in step:
                step["uses"] = step["uses"].split("@")[0] + "@" + "ABCDEF0123" * 4
    if change == "unrelated_job":
        candidate["jobs"]["docs-audit"]["name"] = "Unrelated display change"
        candidate["jobs"]["docs-audit"]["if"] = "false"
    _assert_workflow_contract(candidate)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(yaml.safe_dump(candidate), encoding="utf-8")
    monkeypatch.setattr(ci_ruff, "WORKFLOW", fixture)
    test_wrapper_checks_match_ci_lint_commands()
    test_drift_check_detects_changed_ci_paths_and_flags()
    test_wrapper_job_picks_one_python_on_every_runner()
