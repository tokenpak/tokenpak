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
COMMAND = "run: python scripts/ci_ruff.py\n"


def _load(text: str) -> dict:
    return yaml.load(text, Loader=yaml.BaseLoader)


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
        "steps": [
            {"name": "Checkout repository", "uses": uses[0]},
            {
                "name": "Set up Python",
                "uses": uses[1],
                "with": {"python-version": "3.11", "cache": "pip"},
            },
            {"name": "Lint and format with pinned Ruff", "run": "python scripts/ci_ruff.py"},
        ],
    }


def test_lint_job_runs_the_wrapper() -> None:
    _assert_lint_job(_load(WORKFLOW.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (COMMAND, COMMAND.replace("\n", " || true\n")),
        (COMMAND, COMMAND.replace("\n", "; exit 0\n")),
        (COMMAND, "run: ruff check tokenpak/\n"),
        (LINT, LINT + "        continue-on-error: true\n"),
        (LINT, LINT + "        if: ${{ false }}\n"),
        (LINT, LINT + "        shell: bash {0}\n"),
        (LINT, LINT + "        working-directory: docs\n"),
        (LINT, LINT + "        env: {PATH: /tmp}\n"),
        (LINT, '      - run: echo /tmp >> "$GITHUB_PATH"\n' + LINT),
        ("  lint:\n", "  lint:\n    continue-on-error: true\n"),
        ("  lint:\n", "  lint:\n    if: ${{ false }}\n"),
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
