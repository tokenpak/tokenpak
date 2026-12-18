"""Keep the qualification matrix tied to the checked-in client lock."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ".github/workflows/qualification-client-lock.yml"
LOCK = "scripts/release/cli_qualification/requirements-client.lock.txt"
INSTALL = (
    '"$client_python" -m pip install --require-hashes --only-binary=:all: --no-deps -r ' + LOCK
)


def _load_workflow():
    return yaml.load((ROOT / WORKFLOW).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _assert_lock_matrix(workflow):
    versions = re.findall(
        r'^\s*"Programming Language :: Python :: (3\.\d+)",$',
        (ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    trigger = {"branches": ["main", "develop"], "paths": [WORKFLOW, "pyproject.toml", LOCK]}
    steps = workflow["jobs"]["qualification_client_lock"]["steps"]
    for step in steps[:2]:
        action, _, pin = step["uses"].partition("@")
        assert re.fullmatch(r"[0-9a-f]{40}", pin)
        step["uses"] = action

    assert workflow == {
        "name": "Qualification client lock",
        "on": {"pull_request": trigger, "push": trigger, "workflow_dispatch": ""},
        "permissions": {"contents": "read"},
        "jobs": {
            "qualification_client_lock": {
                "name": "Qualification client lock (Python ${{ matrix.python-version }})",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": "15",
                "strategy": {"fail-fast": "false", "matrix": {"python-version": versions}},
                "steps": [
                    {"uses": "actions/checkout"},
                    {
                        "uses": "actions/setup-python",
                        "with": {"python-version": "${{ matrix.python-version }}"},
                    },
                    {
                        "name": "Install and exercise the locked qualification client",
                        "shell": "bash",
                        "run": (
                            'python -m venv "$RUNNER_TEMP/qualification-client"\n'
                            'client_python="$RUNNER_TEMP/qualification-client/bin/python"\n'
                            f"{INSTALL}\n"
                            '"$client_python" -m pip install --no-deps .\n'
                            '"$client_python" -m pip check\n'
                            'cd "$RUNNER_TEMP"\n'
                            '"$client_python" -m tokenpak --version\n'
                        ),
                    },
                ],
            }
        },
    }


def test_qualification_client_lock_matrix():
    _assert_lock_matrix(_load_workflow())


JOB = ("jobs", "qualification_client_lock")
STEPS = (*JOB, "steps")


@pytest.mark.parametrize(
    ("path", "key", "value"),
    [
        (("on", "pull_request"), "paths", [WORKFLOW]),
        (("on", "push"), "paths", [WORKFLOW]),
        ((), "env", {"PIP_REQUIRE_HASHES": "0"}),
        (JOB, "env", {"PIP_NO_DEPS": "0"}),
        ((*STEPS, 2), "env", {"PIP_NO_BINARY": ":all:"}),
        ((), "defaults", {"run": {"working-directory": "/tmp"}}),
        (JOB, "defaults", {"run": {"shell": "sh"}}),
        ((), "concurrency", {"group": "shared", "cancel-in-progress": "true"}),
        (JOB, "concurrency", {"group": "shared", "cancel-in-progress": "true"}),
        (JOB, "if", "${{ false }}"),
        (JOB, "continue-on-error", "true"),
        (JOB, "runs-on", "windows-latest"),
        (JOB, "container", "python:3.13"),
        ((*JOB, "strategy", "matrix"), "python-version", ["3.13"]),
        ((*STEPS, 0), "with", {"ref": "main"}),
        ((*STEPS, 1, "with"), "python-version", "3.13"),
        ((*STEPS, 1, "with"), "cache", "pip"),
        ((*STEPS, 2), "continue-on-error", "true"),
        ((*STEPS, 2), "if", "${{ false }}"),
        ((*STEPS, 2), "shell", "sh"),
        ((*STEPS, 2), "working-directory", "/tmp"),
    ],
)
def test_lock_matrix_rejects_changed_controls(path, key, value):
    workflow = _load_workflow()
    target = workflow
    for part in path:
        target = target[part]
    target[key] = value
    with pytest.raises(AssertionError):
        _assert_lock_matrix(workflow)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (INSTALL, INSTALL + " || true"),
        (INSTALL, INSTALL + "; exit 0"),
        (INSTALL, INSTALL + " --upgrade"),
        (INSTALL, INSTALL.replace(" --require-hashes", "")),
        (INSTALL, INSTALL.replace(" --only-binary=:all:", "")),
        (INSTALL, INSTALL.replace(" --no-deps", "")),
        (INSTALL, INSTALL.replace(f" -r {LOCK}", " certifi")),
        ("pip install --no-deps .", "pip install ."),
        ('"$client_python" -m pip check\n', ""),
        ('"$client_python" -m tokenpak --version\n', ""),
    ],
)
def test_lock_matrix_rejects_weakened_commands(original, replacement):
    workflow = _load_workflow()
    step = workflow["jobs"]["qualification_client_lock"]["steps"][2]
    assert original in step["run"]
    step["run"] = step["run"].replace(original, replacement)
    with pytest.raises(AssertionError):
        _assert_lock_matrix(workflow)


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/github-script@" + "a" * 40},
        {"run": 'echo "PIP_CONFIG_FILE=/tmp/pip.conf" >> "$GITHUB_ENV"'},
        {"run": 'echo "/tmp/bin" >> "$GITHUB_PATH"'},
    ],
)
def test_lock_matrix_rejects_inserted_setup(step):
    workflow = _load_workflow()
    workflow["jobs"]["qualification_client_lock"]["steps"].insert(2, step)
    with pytest.raises(AssertionError):
        _assert_lock_matrix(workflow)
