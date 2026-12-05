"""Keep every Ruff entry point on the dev extra's pin."""

import re
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from scripts import ci_ruff

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "python scripts/ci_ruff.py"


def test_lint_job_uses_shared_runner():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert workflow.keys().isdisjoint({"env", "defaults"})
    job = workflow["jobs"]["lint"]
    assert job.keys() == {"name", "runs-on", "steps"}
    assert job["runs-on"] == "ubuntu-latest"
    checkout, setup, lint = job["steps"]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout.pop("uses"))
    assert checkout == {"name": "Checkout repository"}
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup.pop("uses"))
    assert setup == {"name": "Set up Python", "with": {"python-version": "3.11", "cache": "pip"}}
    assert lint == {"name": "Lint and format with pinned Ruff", "run": COMMAND}


def test_pre_commit_uses_shared_runner():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [
        (repo["repo"], hook)
        for repo in config["repos"]
        for hook in repo["hooks"]
        if hook["id"] in {"ruff", "ruff-format"} or repo["repo"].endswith("/ruff-pre-commit")
    ]
    assert hooks == [
        (
            "local",
            {
                "id": hook_id,
                "name": f"ruff {name}",
                "language": "system",
                "entry": f"{COMMAND} {command}",
                "require_serial": True,
                "types_or": ["python", "pyi"],
            },
        )
        for hook_id, name, command in (
            ("ruff", "lint", "check"),
            ("ruff-format", "format", "format"),
        )
    ]


def test_make_uses_shared_runner():
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^pre-push-ruff:[^\n]*\n\t\$\(PYTHON\) scripts/ci_ruff\.py$", makefile, re.M)


@pytest.mark.parametrize("args", [[], ["check", "example.py"], ["format", "example.py"]])
@pytest.mark.parametrize("uvx", [False, True])
def test_runner_passes_dev_pin_to_ruff(tmp_path, monkeypatch, args, uvx):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project.optional-dependencies]\ndev = ["ruff==99.98.97"]\n', encoding="utf-8"
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(ci_ruff, "ROOT", tmp_path)
    monkeypatch.setattr(ci_ruff.shutil, "which", lambda name: name if uvx else None)
    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["ci_ruff.py", *args])

    assert ci_ruff.main() == 0
    if uvx:
        assert len(calls) == (2 if args else 3)
        assert all(command[:4] == ["uvx", "--from", "ruff==99.98.97", "ruff"] for command in calls)
    else:
        venv, install, *checks = calls
        assert venv[:3] == [sys.executable, "-m", "venv"]
        assert install[1:] == [
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "ruff==99.98.97",
        ]
        assert len(checks) == (1 if args else 2)
        assert all(command[:4] == [install[0], "-I", "-m", "ruff"] for command in checks)
    if args:
        command, filename = args
        flags = ["--fix", "--exit-non-zero-on-fix"] if command == "check" else []
        assert calls[-1][4:] == [command, "--force-exclude", *flags, "--", filename]


def test_project_has_exact_dev_pin():
    ci_ruff.ruff_pin(ROOT / "pyproject.toml")
