"""Keep the pre-push wrapper's arguments in sync with the CI lint job."""

from collections import Counter

import yaml

from scripts import ci_ruff


def test_wrapper_checks_match_ci_lint_commands() -> None:
    workflow = yaml.load(ci_ruff.WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    (step,) = (
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if step["name"] == "Lint and format with pinned Ruff"
    )
    # CI and the wrapper run the checks in different orders. Compare complete
    # lines so omitted paths, extra flags, and shell suffixes are visible.
    ci_commands = Counter(line.strip() for line in step["run"].splitlines() if line.strip())
    wrapper_commands = Counter(" ".join(("ruff", *check)) for check in ci_ruff.CHECKS)
    assert wrapper_commands == ci_commands


def _ci_commands(text: str) -> Counter:
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    (step,) = (
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if step["name"] == "Lint and format with pinned Ruff"
    )
    return Counter(line.strip() for line in step["run"].splitlines() if line.strip())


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
    (step,) = (s for s in job["steps"] if s["name"].startswith("Run the Ruff wrapper"))
    # Get-Command lists every python on the runner PATH; one path is needed.
    assert "Get-Command python -CommandType Application | Select-Object -First 1)" in step["run"]
