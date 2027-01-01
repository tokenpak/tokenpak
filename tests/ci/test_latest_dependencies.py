"""Contracts for testing the newest allowed dependency releases."""

from __future__ import annotations

import copy
import os
import re
import subprocess
from functools import cache
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/latest-dependencies.yml"
RISK = ROOT / ".github/workflows/risk-selected-ci.yml"
SUMMARY = "echo 'A test failed with the newest dependency releases. The list of installed versions is in this run. The fix is a code change or a version limit in pyproject.toml.' >> \"$GITHUB_STEP_SUMMARY\""


def _load(path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


@cache
def _expected():
    jobs = _load(RISK)["jobs"]
    versions = jobs["full_python"]["strategy"]["matrix"]["python-version"]
    tests = [
        next(s for s in jobs[j]["steps"] if "python -m pytest tests/" in s.get("run", ""))
        for j in ("full_python", "integration_chaos")
    ]
    tests[1]["if"] = "${{ !cancelled() && steps.setup_complete.outcome == 'success' }}"
    return {
        "name": "Latest dependency releases",
        "on": {"schedule": [{"cron": "37 9 * * *"}], "workflow_dispatch": "null"},
        "permissions": {"contents": "read"},
        "jobs": {
            "latest": {
                "runs-on": "ubuntu-latest",
                "timeout-minutes": "120",
                "strategy": {
                    "fail-fast": "false",
                    "matrix": {"python-version": [versions[0], versions[-1]]},
                },
                "steps": [
                    {
                        "uses": "actions/checkout@" + "0" * 40,
                        "with": {"persist-credentials": "false"},
                    },
                    {
                        "uses": "actions/setup-python@" + "0" * 40,
                        "with": {"python-version": "${{ matrix.python-version }}"},
                    },
                    {
                        "name": "Install latest dependency releases",
                        "run": 'python -m pip install -e ".[dev]"',
                    },
                    {
                        "name": "List installed versions",
                        "id": "setup_complete",
                        "run": "python -m pip list",
                    },
                    *tests,
                    {
                        "name": "Explain dependency test failure",
                        "if": "${{ failure() }}",
                        "run": SUMMARY,
                    },
                ],
            }
        },
    }


def _assert_workflow(workflow):
    candidate = copy.deepcopy(workflow)
    try:
        steps = candidate["jobs"]["latest"]["steps"]
        for index, action in enumerate(("actions/checkout", "actions/setup-python")):
            assert re.fullmatch(re.escape(action) + r"@[0-9a-fA-F]{40}", steps[index]["uses"])
            steps[index]["uses"] = action + "@" + "0" * 40
    except (KeyError, IndexError, TypeError) as exc:
        raise AssertionError(
            "Workflow must have the expected mapping, steps, and action strings"
        ) from exc
    assert candidate == _expected()


def test_latest_dependency_contract():
    _assert_workflow(_load(WORKFLOW))


@pytest.mark.parametrize("level", ["workflow", "job", *range(7)])
@pytest.mark.parametrize(
    "key,value",
    [
        ("env", {"PYTEST_ADDOPTS": "-k nothing"}),
        ("shell", "bash {0}"),
        ("working-directory", "/tmp"),
        ("defaults", {"run": {"shell": "bash {0}"}}),
        ("continue-on-error", "true"),
        ("container", {"image": "python:3.10"}),
        ("concurrency", "cancel-tests"),
        ("unknown", "value"),
    ],
)
def test_context_overrides_are_rejected(level, key, value):
    workflow = _load(WORKFLOW)
    job = workflow["jobs"]["latest"]
    target = workflow if level == "workflow" else job if level == "job" else job["steps"][level]
    target[key] = value
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


@pytest.mark.parametrize(
    "suffix",
    [
        " || true",
        "; exit 0",
        " -k nothing",
        " --deselect tests/a.py",
        " --ignore tests/",
        " --no-cov",
        " -m slow",
        " extra.py",
        " -c constraints.txt",
        " --constraint constraints.txt",
        " pytest==7",
    ],
)
@pytest.mark.parametrize("index", [2, 4, 5])
def test_command_changes_are_rejected(index, suffix):
    workflow = _load(WORKFLOW)
    workflow["jobs"]["latest"]["steps"][index]["run"] += suffix
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


@pytest.mark.parametrize("trigger", ["push", "pull_request"])
def test_other_triggers_are_rejected(trigger):
    workflow = _load(WORKFLOW)
    workflow["on"][trigger] = ""
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


@pytest.mark.parametrize(
    "step",
    [
        {"run": "uv sync --frozen"},
        {"run": 'echo PYTEST_ADDOPTS=-k nothing >> "$GITHUB_ENV"'},
        {"run": 'echo /tmp >> "$GITHUB_PATH"'},
        {"uses": "example/action@" + "a" * 40},
    ],
)
def test_earlier_steps_are_rejected(step):
    workflow = _load(WORKFLOW)
    workflow["jobs"]["latest"]["steps"].insert(2, step)
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


@pytest.mark.parametrize("index", [0, 1])
def test_action_inputs_are_rejected(index):
    workflow = _load(WORKFLOW)
    workflow["jobs"]["latest"]["steps"][index]["with"]["unexpected"] = "true"
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


def test_summary_write_failure_is_not_masked(tmp_path):
    bash = workflow_bash()
    assert bash
    env = dict(os.environ, GITHUB_STEP_SUMMARY=str(tmp_path / "missing" / "summary"))
    assert subprocess.run([bash, "-e", "-c", SUMMARY], env=env, capture_output=True).returncode != 0
    target = tmp_path / "summary"
    env["GITHUB_STEP_SUMMARY"] = str(target)
    assert subprocess.run([bash, "-e", "-c", SUMMARY], env=env, capture_output=True).returncode == 0
    assert "newest dependency releases" in target.read_text()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("reference", ["main", "v7", "0" * 39, "z" * 40])
def test_unpinned_actions_are_rejected(index, reference):
    workflow = _load(WORKFLOW)
    step = workflow["jobs"]["latest"]["steps"][index]
    step["uses"] = step["uses"].split("@")[0] + "@" + reference
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


@pytest.mark.parametrize("index", [4, 5])
def test_omitted_test_paths_are_rejected(index):
    workflow = _load(WORKFLOW)
    step = workflow["jobs"]["latest"]["steps"][index]
    step["run"] = step["run"].replace("tests/", "")
    with pytest.raises(AssertionError):
        _assert_workflow(workflow)


def _nodes(value, path=()):
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _nodes(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _nodes(child, (*path, index))


def _replace(workflow, path, replacement):
    if not path:
        return replacement
    target = workflow
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = replacement
    return workflow


@pytest.mark.parametrize("path", [path for path, _ in _nodes(_load(WORKFLOW))])
def test_every_field_rejects_malformed_shapes(path):
    original = _load(WORKFLOW)
    invalid = [
        None,
        [],
        {},
        "unknown",
        "",
        "0",
        0,
        -1,
        0.5,
        True,
        False,
        float("nan"),
        float("inf"),
        -float("inf"),
        10**400,
        object(),
    ]
    for value in invalid:
        candidate = _replace(copy.deepcopy(original), path, value)
        with pytest.raises(AssertionError):
            _assert_workflow(candidate)


def test_every_field_is_required_and_unknown_keys_are_rejected():
    original = _load(WORKFLOW)
    for path, value in _nodes(original):
        if isinstance(value, dict):
            for key in value:
                replacement = copy.deepcopy(value)
                del replacement[key]
                with pytest.raises(AssertionError):
                    _assert_workflow(_replace(copy.deepcopy(original), path, replacement))
            replacement = copy.deepcopy(value)
            replacement["unexpected"] = "value"
            with pytest.raises(AssertionError):
                _assert_workflow(_replace(copy.deepcopy(original), path, replacement))
        elif isinstance(value, list):
            for index in range(len(value)):
                replacement = copy.deepcopy(value)
                del replacement[index]
                with pytest.raises(AssertionError):
                    _assert_workflow(_replace(copy.deepcopy(original), path, replacement))


def test_action_updates_accept_any_full_sha():
    workflow = _load(WORKFLOW)
    for step in workflow["jobs"]["latest"]["steps"][:2]:
        step["uses"] = step["uses"].split("@")[0] + "@" + "a" * 40
    _assert_workflow(workflow)


@pytest.mark.parametrize("setup", ["success", "failure", "skipped", "cancelled"])
@pytest.mark.parametrize("first_failed", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_partition_outcomes(setup, first_failed, cancelled):
    """Exercise the status expression, including the implicit success default."""
    steps = _load(WORKFLOW)["jobs"]["latest"]["steps"]
    expression = steps[5].get("if", "success()")
    expression = expression.removeprefix("${{").removesuffix("}}").strip()
    expression = expression.replace("!cancelled()", repr(not cancelled))
    expression = expression.replace("steps.setup_complete.outcome", repr(setup))
    expression = expression.replace("success()", repr(setup == "success" and not first_failed))
    expression = expression.replace("&&", " and ")
    assert eval(expression, {"__builtins__": {}}) == (setup == "success" and not cancelled)
    assert steps[3]["id"] == "setup_complete"
    assert "if" not in steps[4]
    assert all("continue-on-error" not in step for step in steps)
