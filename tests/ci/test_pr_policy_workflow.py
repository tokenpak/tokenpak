"""The public PR check runs on edits and uses a read-only test merge."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

PATH = Path(__file__).resolve().parents[2] / ".github/workflows/pull-request-policy.yml"


def _policy():
    return yaml.load(PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _verify(policy):
    steps = policy["jobs"]["policy"]["steps"]
    checkout, python, node = (steps[i]["uses"] for i in (0, 1, 3))
    for name, action in [("checkout", checkout), ("setup-python", python), ("setup-node", node)]:
        assert re.fullmatch(f"actions/{name}@[a-f0-9]{{40}}", action)
    assert policy == {
        "name": "Pull request policy",
        "on": {
            "pull_request": {
                "branches": ["main", "develop"],
                "types": [
                    "opened",
                    "synchronize",
                    "reopened",
                    "edited",
                    "ready_for_review",
                    "converted_to_draft",
                ],
            }
        },
        "permissions": {"contents": "read"},
        "concurrency": {
            "group": "pr-policy-${{ github.event.pull_request.number }}",
            "cancel-in-progress": "true",
        },
        "jobs": {
            "policy": {
                "name": "Pull request policy",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": "45",
                "steps": [
                    {
                        "uses": checkout,
                        "with": {
                            "fetch-depth": "0",
                            "persist-credentials": "false",
                            "ref": "${{ github.sha }}",
                        },
                    },
                    {"uses": python, "with": {"python-version": "3.11"}},
                    {
                        "name": "Check change scope and regression evidence",
                        "id": "policy",
                        "run": "python -m scripts.ci.pr_policy",
                    },
                    {
                        "uses": node,
                        "if": "steps.policy.outputs.kind == 'javascript'",
                        "with": {"node-version": "22.18.0", "package-manager-cache": "false"},
                    },
                    {
                        "name": "Replay the changed test on the base and proposed merge",
                        "if": "steps.policy.outputs.kind != 'none'",
                        "run": "python -m scripts.ci.pr_policy --replay",
                    },
                ],
            }
        },
    }


def test_pr_policy_is_required_on_revision_and_metadata_changes():
    _verify(_policy())


@pytest.mark.parametrize(
    "where,key,value",
    [
        ("workflow", "permissions", {"contents": "write"}),
        ("workflow", "on", {"pull_request": {}}),
        ("workflow", "defaults", {"run": {"shell": "sh"}}),
        ("job", "env", {"PYTEST_ADDOPTS": "-k smoke"}),
        ("job", "if", "false"),
        ("job", "continue-on-error", "true"),
        (0, "with", {"ref": "main"}),
        (1, "uses", "actions/setup-python@v5"),
        (2, "run", "python -m scripts.ci.pr_policy || true"),
        (2, "shell", "bash"),
        (3, "if", "false"),
        (4, "run", "python -m scripts.ci.pr_policy --replay; exit 0"),
        (4, "working-directory", "scripts"),
        (4, "continue-on-error", "true"),
    ],
)
def test_pr_policy_refuses_weakened_execution(where, key, value):
    policy = _policy()
    job = policy["jobs"]["policy"]
    target = policy if where == "workflow" else job if where == "job" else job["steps"][where]
    target[key] = value
    with pytest.raises(AssertionError):
        _verify(policy)
