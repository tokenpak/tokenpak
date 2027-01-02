# SPDX-License-Identifier: Apache-2.0
"""A workflow can read the files of the repository. A job that needs another right names it."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
READ = {"contents": "read"}
SIGN_IN = {"contents": "read", "id-token": "write"}

# The rights of each job that has others than READ, with the reason for what it can read.
RIGHTS = {
    # No right to read: it compares the results of other jobs and reads no file.
    ("integration.yml", "integration-required"): {},
    # No right to read: it takes the files of the job "build", and has no checkout.
    ("release.yml", "publish"): {"id-token": "write"},
    # The right to write includes reading.
    ("release.yml", "release"): {"contents": "write"},
    ("release.yml", "release-manifest"): {"contents": "write"},
    ("benchmarks.yml", "benchmark"): {"contents": "read", "pull-requests": "write"},
    ("integration.yml", "coverage-upload"): SIGN_IN,
    ("python-unit.yml", "coverage-upload"): SIGN_IN,
    ("ci.yml", "test"): SIGN_IN,
    ("risk-selected-ci.yml", "pr_python"): SIGN_IN,
    ("risk-selected-ci.yml", "push_python"): SIGN_IN,
}
STABLE = (
    "${{ github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') "
    "&& !contains(github.ref, 'rc') && !contains(github.ref, 'alpha') "
    "&& !contains(github.ref, 'beta') }}"
)
RELEASED = (
    "${{ !cancelled() && github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') "
    "&& needs.build.result == 'success' && (needs.publish.result == 'success' "
    "|| (needs.publish.result == 'skipped' && (contains(github.ref, 'rc') "
    "|| contains(github.ref, 'alpha') || contains(github.ref, 'beta')))) }}"
)
CODECOV = "codecov/codecov-action with use_oidc"
PYTHON_UNIT = "./.github/workflows/python-unit.yml"
# For each job that can write: its condition, and what uses the right with its own condition.
USES = {
    ("release.yml", "publish"): (STABLE, {"pypa/gh-action-pypi-publish": None}),
    ("release.yml", "release"): (RELEASED, {"softprops/action-gh-release": None}),
    ("release.yml", "release-manifest"): (
        None,  # The job "release" has to pass first.
        {
            'gh release upload "$GITHUB_REF_NAME" '
            "docs-manifest/artifact-docs-manifest.json --clobber": None
        },
    ),
    ("benchmarks.yml", "benchmark"): (
        None,
        {"marocchino/sticky-pull-request-comment": "github.event_name == 'pull_request'"},
    ),
    ("integration.yml", "coverage-upload"): (
        "${{ !cancelled() }}",
        {CODECOV: "${{ hashFiles('coverage/coverage-integration.xml') != '' }}"},
    ),
    ("python-unit.yml", "coverage-upload"): (
        "${{ !cancelled() }}",
        {CODECOV: "${{ hashFiles('coverage/coverage-tier1.xml') != '' }}"},
    ),
    # These three call the workflow with the sign-in above.
    ("ci.yml", "test"): (
        "${{ github.event_name == 'workflow_dispatch' }}",
        {PYTHON_UNIT: None},
    ),
    ("risk-selected-ci.yml", "pr_python"): (
        "${{ github.event_name == 'pull_request' }}",
        {PYTHON_UNIT: None},
    ),
    ("risk-selected-ci.yml", "push_python"): (
        "${{ always() && github.event_name == 'push' "
        "&& needs.changes.outputs.run_full_python == 'true' }}",
        {PYTHON_UNIT: None},
    ),
}


def _workflows() -> dict[str, dict]:
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {p.name: yaml.load(p.read_text(encoding="utf-8"), Loader=yaml.BaseLoader) for p in paths}


def _condition(item: dict) -> str | None:
    return " ".join(item["if"].split()) if "if" in item else None


def _used(job: dict) -> list[tuple]:
    """Each action, command or called workflow of a job, with the condition of its step."""
    if "uses" in job:
        return [(job["uses"], None)]
    used = []
    for step in job["steps"]:
        what = step["uses"].split("@")[0] if "uses" in step else step["run"].strip()
        if step.get("with", {}).get("use_oidc") == "true":
            what += " with use_oidc"
        used.append((what, _condition(step)))
    return used


def _wrong(name: str, workflow: dict) -> list[str]:
    """The places with other rights than the lists above, or with a right that has no use."""
    wrong = [] if workflow.get("permissions") == READ else ["workflow"]
    for job, content in workflow["jobs"].items():
        condition, uses = USES.get((name, job), (_condition(content), {}))
        if (
            content.get("permissions", READ) != RIGHTS.get((name, job), READ)
            or _condition(content) != condition
            or not uses.items() <= set(_used(content))
        ):
            wrong.append(job)
    return wrong


def test_each_job_has_the_rights_of_the_list() -> None:
    workflows = _workflows()
    assert len(workflows) > 20
    assert {name: found for name, w in workflows.items() if (found := _wrong(name, w))} == {}
    # No row without its job, and each right to write has a use.
    assert set(RIGHTS) <= {(name, job) for name, w in workflows.items() for job in w["jobs"]}
    assert set(USES) == {key for key, rights in RIGHTS.items() if "write" in rights.values()}


@pytest.mark.parametrize("name", ["release.yml", "secret-scan.yml", "license-check.yml"])
@pytest.mark.parametrize(
    "rights",
    [None, "write-all", "read-all", {"contents": "write"}, {"packages": "read"}, [], "", {}]
    + [{**READ, "pull-requests": "read"}, {**READ, "actions": "read"}],
)
def test_a_right_for_the_whole_workflow_is_found(name, rights) -> None:
    workflow = _workflows()[name]
    del workflow["permissions"]
    if rights is not None:
        workflow["permissions"] = rights
    assert _wrong(name, workflow) == ["workflow"]


@pytest.mark.parametrize(
    "rights",
    [
        "write-all",
        {"contents": "write"},
        {**READ, "packages": "write"},
        {**READ, "packages": "read"},
    ]
    + [{"x": "admin"}, SIGN_IN, {}],
)
def test_another_right_for_any_job_is_found(rights) -> None:
    for name, workflow in _workflows().items():
        for job, content in workflow["jobs"].items():
            if rights != RIGHTS.get((name, job), READ):
                before = content.get("permissions")
                content["permissions"] = rights
                assert _wrong(name, workflow) == [job]
                content["permissions"] = READ if before is None else before


@pytest.mark.parametrize(("name", "job"), RIGHTS)
def test_a_row_of_a_right_that_is_gone_is_found(name, job) -> None:
    workflow = _workflows()[name]
    del workflow["jobs"][job]["permissions"]
    assert _wrong(name, workflow) == [job]


@pytest.mark.parametrize(("name", "job"), [key for key in RIGHTS if RIGHTS[key] == SIGN_IN])
def test_a_job_with_a_sign_in_runs_no_command(name, job) -> None:
    steps = _workflows()[name]["jobs"][job].get("steps", [])
    assert not [step for step in steps if "run" in step]


@pytest.mark.parametrize("change", ["no use", "off", "never", "job off"])
@pytest.mark.parametrize(("name", "job"), USES)
def test_a_right_without_its_use_is_found(name, job, change) -> None:
    workflow = _workflows()[name]
    content = workflow["jobs"][job]
    _, uses = USES[name, job]
    if change == "job off" or "uses" in content and change != "no use":
        content["if"] = "false" if change == "off" else "${{ github.event_name == 'never' }}"
    for step in content.get("steps", [content]) if change != "job off" else ():
        text = step.get("uses", "").split("@")[0] or step.get("run", "").strip()
        if any(text and use.startswith(text) for use in uses):
            if change == "no use":
                step.pop("run", None)
                step["uses"] = "./.github/workflows/other.yml"
            elif "steps" in content:
                step["if"] = "false" if change == "off" else "${{ github.event_name == 'never' }}"
    assert _wrong(name, workflow) == [job]


@pytest.mark.parametrize("before", ["exit 0\n", "echo ", "# "])
def test_a_command_that_does_not_run_is_found(before) -> None:
    workflow = _workflows()["release.yml"]
    (step,) = [s for s in workflow["jobs"]["release-manifest"]["steps"] if "gh release" in str(s)]
    step["run"] = before + step["run"]
    assert _wrong("release.yml", workflow) == ["release-manifest"]


def test_codecov_without_the_sign_in_is_found() -> None:
    workflow = _workflows()["python-unit.yml"]
    for step in workflow["jobs"]["coverage-upload"]["steps"]:
        step.get("with", {}).pop("use_oidc", None)
    assert _wrong("python-unit.yml", workflow) == ["coverage-upload"]
