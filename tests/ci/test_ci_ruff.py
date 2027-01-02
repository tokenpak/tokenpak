# SPDX-License-Identifier: Apache-2.0
"""Keep CI, the dev extra and the pre-push wrapper on one Ruff version."""

import re
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from scripts import ci_ruff

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
LINT = "      - name: Lint and format with pinned Ruff\n"
COMMAND = "python scripts/ci_ruff.py 2>&1"
PIPEFAIL = f"          set -eo pipefail\n          env -u PRIVATE_TERMS {COMMAND}"


def _load(text: str) -> dict:
    return yaml.load(text, Loader=yaml.BaseLoader)


def _masked(command: str, python: str = "python3") -> dict:
    """The log does not show the names of private files that Ruff prints."""
    return {
        "env": {"PRIVATE_TERMS": "${{ secrets.PRIVATE_TERMS }}"},
        "run": "set -eo pipefail\n"
        f"env -u PRIVATE_TERMS {command} 2>&1 \\\n"
        f"  | {python} -S scripts/release_gate/private_terms.py --mask\n",
    }


def _assert_lint_job(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    for event in ("push", "pull_request"):
        paths = workflow["on"][event]["paths"]
        assert {"tokenpak/**", "tests/**", "pyproject.toml", "scripts/ci_ruff.py"} <= set(paths)
        assert not [path for path in paths if path.startswith("!")]
    job = workflow["jobs"]["lint"]
    uses = [step.get("uses", "") for step in job["steps"][:2]]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", uses[0])
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", uses[1])
    assert job == {
        "name": "Lint (Ruff)",
        "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read"},
        "steps": [
            {"name": "Checkout repository", "uses": uses[0]},
            {
                "name": "Set up Python",
                "uses": uses[1],
                "with": {"python-version": "3.11", "cache": "pip"},
            },
            {
                "name": "Lint and format with pinned Ruff",
                **_masked("python scripts/ci_ruff.py"),
            },
        ],
    }


def test_lint_job_runs_the_wrapper() -> None:
    _assert_lint_job(_load(WORKFLOW.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (COMMAND, f"{COMMAND} || true"),
        (COMMAND, f"{COMMAND}; exit 0"),
        (COMMAND, "ruff check tokenpak/ 2>&1"),
        (PIPEFAIL, PIPEFAIL.replace("set -eo pipefail", "set -e")),
        (LINT, LINT + "        continue-on-error: true\n"),
        (LINT, LINT + "        if: ${{ false }}\n"),
        (LINT, LINT + "        shell: bash {0}\n"),
        (LINT, LINT + "        working-directory: docs\n"),
        ("pins.\n        env:\n", "pins.\n        env:\n          PATH: /tmp\n"),
        (LINT, '      - run: echo /tmp >> "$GITHUB_PATH"\n' + LINT),
        ("  lint:\n", "  lint:\n    continue-on-error: true\n"),
        ("  lint:\n", "  lint:\n    if: ${{ false }}\n"),
        ("    permissions:\n      contents: read\n", ""),
        ("  lint:\n", "  lint:\n    defaults: {run: {shell: 'bash {0}'}}\n"),
        ("jobs:\n", "env: {PATH: /tmp}\njobs:\n"),
        ("jobs:\n", "defaults: {run: {shell: 'bash {0}'}}\njobs:\n"),
        ("      - 'scripts/ci_ruff.py'\n", ""),
        ("      - 'pyproject.toml'\n", "      - '!pyproject.toml'\n"),
    ],
)
def test_lint_contract_rejects_a_weaker_job(old: str, new: str) -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert old in source
    with pytest.raises(AssertionError):
        _assert_lint_job(_load(source.replace(old, new, 1)))


def _assert_wrapper_job(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    job = workflow["jobs"]["ruff-wrapper"]
    uses = [step.get("uses", "") for step in job["steps"][:2]]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", uses[0])
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", uses[1])
    assert job == {
        "name": "Ruff wrapper (${{ matrix.os }})",
        "runs-on": "${{ matrix.os }}",
        "timeout-minutes": "10",
        "permissions": {"contents": "read"},
        "strategy": {
            "fail-fast": "false",
            "matrix": {"os": ["ubuntu-latest", "windows-latest"]},
        },
        "steps": [
            {"name": "Checkout repository", "uses": uses[0]},
            {"name": "Set up Python", "uses": uses[1], "with": {"python-version": "3.11"}},
            {
                "name": "Run the wrapper with a temporary environment",
                "shell": "bash",
                **_masked("python scripts/ci_ruff.py --runner venv", "python"),
            },
            {"name": "Install uv", "run": 'python -m pip install "uv==0.9.30"'},
            {
                "name": "Run the wrapper with uvx",
                "shell": "bash",
                **_masked("python scripts/ci_ruff.py --runner uvx", "python"),
            },
        ],
    }


def test_wrapper_runs_on_linux_and_windows() -> None:
    _assert_wrapper_job(_load(WORKFLOW.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("os: [ubuntu-latest, windows-latest]", "os: [ubuntu-latest]"),
        ("--runner venv 2>&1", "--runner venv 2>&1 || true"),
        ("--runner uvx 2>&1", "--runner uvx 2>&1; exit 0"),
        ("--runner uvx 2>&1", "--runner venv 2>&1"),
        ("  ruff-wrapper:\n", "  ruff-wrapper:\n    continue-on-error: true\n"),
        ("  ruff-wrapper:\n", "  ruff-wrapper:\n    if: ${{ false }}\n"),
        ("jobs:\n", "defaults: {run: {shell: 'bash {0}'}}\njobs:\n"),
    ],
)
def test_wrapper_contract_rejects_a_weaker_job(old: str, new: str) -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert old in source
    with pytest.raises(AssertionError):
        _assert_wrapper_job(_load(source.replace(old, new, 1)))


@pytest.mark.parametrize("uvx", [None, "uvx"])
@pytest.mark.parametrize("runner", ["uvx", "venv"])
def test_wrapper_uses_only_the_requested_runner(monkeypatch, runner, uvx) -> None:
    commands = []

    def run(command, **_kwargs):
        commands.append([str(part) for part in command])
        return CompletedProcess(command, 1 if command[0] == "uvx" else 0)

    monkeypatch.setattr(ci_ruff.shutil, "which", lambda _name: uvx)
    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    if runner == "uvx":
        # A missing or failing uvx must not pass through the other way.
        with pytest.raises(SystemExit, match="uvx is missing or could not run"):
            ci_ruff.main(runner)
        assert all(command[0] == "uvx" for command in commands)
    else:
        assert ci_ruff.main(runner) == 0
        assert [command[1:3] for command in commands[:2]] == [["-m", "venv"], ["-m", "pip"]]
        assert len(commands) == 2 + len(ci_ruff.CHECKS)


def test_wrapper_keeps_the_complete_checks() -> None:
    assert sorted(ci_ruff.CHECKS) == [
        (
            "check",
            "tokenpak/",
            "tests/",
            "--select=E,F,W,I",
            "--ignore=E501,E701,E702,E402,E741,F841",
        ),
        ("format", "--check", "tokenpak/", "tests/"),
    ]


def test_wrapper_runs_the_version_of_the_dev_extra(monkeypatch) -> None:
    if sys.version_info < (3, 11):
        import tomli as tomllib
    else:
        import tomllib
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (pin,) = [
        item
        for item in project["project"]["optional-dependencies"]["dev"]
        if re.match(r"ruff\b(?!-)", item)
    ]
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(ci_ruff.shutil, "which", lambda _name: "uvx")
    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    assert ci_ruff.main() == 0
    assert commands == [
        ["uvx", "--from", pin, "ruff", *arguments]
        for arguments in (("--version",), *ci_ruff.CHECKS)
    ]


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ['"ruff>=0.17.6",'],
        ['"ruff==0.17.*",'],
        ['"ruff==0.17.6",', '"ruff==0.16.0",'],
        ['"ruff==0.17.6",', '"ruff",'],
        ['"ruff-lsp==0.0.62",'],
    ],
)
def test_wrapper_refuses_an_unclear_pin(monkeypatch, tmp_path, lines) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text("dev = [\n" + "".join(f"    {line}\n" for line in lines) + "]\n")
    monkeypatch.setattr(ci_ruff, "PROJECT", project)
    monkeypatch.setattr(ci_ruff.subprocess, "run", lambda *_a, **_k: pytest.fail("Ruff ran"))
    with pytest.raises(SystemExit, match="exact Ruff pin"):
        ci_ruff.main()
