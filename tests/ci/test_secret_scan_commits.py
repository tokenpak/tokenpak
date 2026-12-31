# SPDX-License-Identifier: Apache-2.0
"""The secret scans read every incoming commit, merge commits included.

The tests run the real workflow steps on a small repository. A stand-in for
gitleaks reads the same ``git log -p -U0`` patches and looks for a marker.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash

ROOT = Path(__file__).resolve().parents[2]
BASH = workflow_bash()
MARKER = "leaked-marker\n"
SCANS = {
    "secret-scan.yml": ("gitleaks", ["Resolve commit range", "Detect secrets"]),
    "risk-selected-ci.yml": ("trust_baseline", ["Scan incoming commits for secrets"]),
}
GITLEAKS = """#!/bin/bash
opts=
for arg; do case "$arg" in --log-opts=*) opts="${arg#--log-opts=}" ;; esac; done
patches="$(git log -p -U0 $opts)" || exit 0  # gitleaks can also hide a git error
! grep -q '^+leaked-marker' <<<"$patches"
"""


def _git(repo: Path, *args: str, check: bool = True) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=check, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, **files: str) -> None:
    for name, text in files.items():
        (repo / f"{name}.txt").write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "change")


def _history(repo: Path, case: str) -> tuple[str, str]:
    """Return the base tip and the pull request head of one history."""
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, shared="root\n")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, shared="feature\n")
    if case.startswith("commit"):
        _commit(repo, secret=MARKER)
    if case.startswith(("merge", "octopus", "clean")):
        _git(repo, "checkout", "-q", "main")
        _commit(repo, **({"shared": "main\n"} if case == "merge-conflict" else {"other": "x\n"}))
        _git(repo, "checkout", "-q", "-b", "extra", "main~1")
        _commit(repo, extra="x\n")
        _git(repo, "checkout", "-q", "feature")
        parents = ["main", "extra"] if case == "octopus" else ["main"]
        _git(repo, "merge", "-q", "--no-ff", "--no-commit", *parents, check=False)
        if case == "merge-conflict":
            _commit(repo, shared=MARKER)
        else:
            _commit(repo, **({} if case in ("clean", "octopus") else {"secret": MARKER}))
    if case.endswith("removed"):
        (repo / "secret.txt").unlink()
        _commit(repo)
    return _git(repo, "rev-parse", "main"), _git(repo, "rev-parse", "HEAD")


def _scan(tmp_path: Path, workflow: str, base: str, head: str) -> subprocess.CompletedProcess:
    job, names = SCANS[workflow]
    source = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8")
    steps = yaml.load(source, Loader=yaml.BaseLoader)["jobs"][job]["steps"]
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "gitleaks").write_text(GITLEAKS, encoding="utf-8", newline="\n")
    (tools / "gitleaks").chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    values = {
        "github.event_name": "pull_request",
        "github.event.pull_request.base.sha": base,
        "github.event.pull_request.head.sha": head,
        "needs.changes.outputs.base": base,
        "needs.changes.outputs.head": head,
    }
    for name in names:
        (step,) = [step for step in steps if step.get("name") == name]
        for line in output.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            values[f"steps.range.outputs.{key}"] = value
        run = re.sub(r"\$\{\{ (.*?) \}\}", lambda match: values.get(match[1], ""), step["run"])
        result = subprocess.run(
            [BASH, "-e", "-c", 'PATH="$(cd "$TOOLS" && pwd):$PATH"\n' + run],
            cwd=tmp_path / "repo",
            env={**os.environ, "GITHUB_OUTPUT": output.as_posix(), "TOOLS": tools.as_posix()},
            capture_output=True,
            text=True,
        )
        if result.returncode:
            break
    return result


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize("workflow", SCANS)
@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("clean", 0),
        ("commit", 1),
        ("commit-removed", 1),
        ("merge", 1),
        ("merge-removed", 1),
        ("merge-conflict", 1),
    ],
)
def test_scan_finds_a_secret_in_any_commit(tmp_path, workflow, case, status) -> None:
    base, head = _history(tmp_path / "repo", case)
    result = _scan(tmp_path, workflow, base, head)
    assert result.returncode == status, result.stdout + result.stderr


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize("workflow", SCANS)
def test_scan_refuses_what_it_cannot_read(tmp_path, workflow) -> None:
    base, head = _history(tmp_path / "repo", "octopus")
    result = _scan(tmp_path, workflow, base, head)
    assert result.returncode == 1
    assert "more than two parents" in result.stderr


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize("workflow", SCANS)
def test_scan_fails_on_an_unknown_base(tmp_path, workflow) -> None:
    _, head = _history(tmp_path / "repo", "clean")
    assert _scan(tmp_path, workflow, "a" * 40, head).returncode != 0


def test_required_scan_context_is_unchanged() -> None:
    source = (ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8")
    workflow = yaml.load(source, Loader=yaml.BaseLoader)
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    assert workflow["on"] == {
        "push": {"branches": ["main", "develop"]},
        "pull_request": {"branches": ["main", "develop"]},
    }
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["gitleaks"]
    assert set(job) == {"name", "runs-on", "steps"}
    assert job["name"] == "Scan for committed secrets"
    checkout, install, resolve, detect, upload, rules = job["steps"]
    assert rules == {
        "name": "Check that the scan finds each key form",
        "run": "python3 scripts/release_gate/check_secret_rules.py",
    }
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout == {"uses": checkout["uses"], "with": {"fetch-depth": "0"}}
    assert set(install) == {"name", "env", "run"}
    assert set(resolve) == {"name", "id", "run"}
    assert set(detect) == {"name", "run"}
    assert detect["run"].count("--redact --no-banner --exit-code 1") == 2
    assert not re.search(
        r"\|\||exit 0|set \+e", resolve["run"].replace("] || [", "") + detect["run"]
    )
