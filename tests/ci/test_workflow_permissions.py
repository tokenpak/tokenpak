# SPDX-License-Identifier: Apache-2.0
"""A workflow can only read. A job that needs to write names the right itself."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

# Every right of a job that is not reading, and what the job does with it.
WRITES = {
    ("release.yml", "release"): {"contents": "write"},  # creates the release
    ("release.yml", "release-manifest"): {"contents": "write"},  # adds a file to the release
    ("release.yml", "publish"): {"id-token": "write"},  # signs in to PyPI, signs the files
    ("benchmarks.yml", "benchmark"): {"pull-requests": "write"},  # writes one comment
    # These two sign in to Codecov. The other three call the second one.
    ("integration.yml", "coverage-upload"): {"id-token": "write"},
    ("python-unit.yml", "coverage-upload"): {"id-token": "write"},
    ("ci.yml", "test"): {"id-token": "write"},
    ("risk-selected-ci.yml", "pr_python"): {"id-token": "write"},
    ("risk-selected-ci.yml", "push_python"): {"id-token": "write"},
}


def _workflows() -> dict[str, dict]:
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {p.name: yaml.load(p.read_text(encoding="utf-8"), Loader=yaml.BaseLoader) for p in paths}


def _wrong(name: str, workflow: dict) -> list[str]:
    """The places with a right that has no reason, or without a declaration."""
    top = workflow.get("permissions")
    wrong = [] if isinstance(top, dict) and not _writes(top) else ["workflow"]
    for job, content in workflow["jobs"].items():
        own = content.get("permissions", {})
        allowed = WRITES.get((name, job), {})
        if not isinstance(own, dict) or not _writes(own).items() <= allowed.items():
            wrong.append(job)
    return wrong


def _writes(rights: dict) -> dict:
    return {scope: value for scope, value in rights.items() if value not in ("read", "none")}


def test_only_the_named_jobs_can_write() -> None:
    workflows = _workflows()
    assert len(workflows) > 20
    assert {name: found for name, w in workflows.items() if (found := _wrong(name, w))} == {}
    for (name, job), rights in WRITES.items():
        assert _writes(workflows[name]["jobs"][job]["permissions"]) == rights


@pytest.mark.parametrize("name", ["release.yml", "secret-scan.yml", "repo-hygiene.yml"])
@pytest.mark.parametrize("rights", [None, "write-all", "read-all", {"contents": "write"}, [], ""])
def test_a_right_for_the_whole_workflow_is_found(name, rights) -> None:
    workflow = _workflows()[name]
    del workflow["permissions"]
    if rights is not None:
        workflow["permissions"] = rights
    assert _wrong(name, workflow) == ["workflow"]


@pytest.mark.parametrize(
    "rights",
    ["write-all", {"contents": "write"}, {"contents": "read", "packages": "write"}, {"x": "admin"}],
)
def test_a_right_for_another_job_is_found(rights) -> None:
    workflow = _workflows()["release.yml"]
    workflow["jobs"]["build"]["permissions"] = rights
    assert _wrong("release.yml", workflow) == ["build"]


@pytest.mark.parametrize(
    "name,job",
    [(n, j) for (n, j), rights in WRITES.items() if n != "release.yml" and "id-token" in rights],
)
def test_a_sign_in_for_a_job_that_runs_code_is_found(name, job) -> None:
    workflow = _workflows()[name]
    steps = workflow["jobs"][job].get("steps", [])
    assert not [step for step in steps if "run" in step]
    workflow["jobs"]["other"] = {"permissions": {"id-token": "write"}}
    assert _wrong(name, workflow) == ["other"]
    workflow["permissions"] = {"contents": "read", "id-token": "write"}
    assert _wrong(name, workflow) == ["workflow", "other"]


def test_one_more_right_for_a_job_that_writes_is_found() -> None:
    workflow = _workflows()["release.yml"]
    workflow["jobs"]["publish"]["permissions"]["contents"] = "write"
    assert _wrong("release.yml", workflow) == ["publish"]
