# SPDX-License-Identifier: Apache-2.0
"""The secret scans read every incoming commit, merge commits included.

The tests run the real workflow steps on a small repository. A stand-in for
gitleaks reads the same ``git log -p -U0`` patches and looks for a marker. Like
gitleaks, it reads its rules and exceptions from the folder where it runs.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash
from tests.ci._steps import NO_OUTPUTS, refusing_step

ROOT = Path(__file__).resolve().parents[2]
BASH = workflow_bash()
MARKER = "leaked-marker\n"
SCANS = {
    "secret-scan.yml": ("gitleaks", ["Resolve commit range", "Detect secrets"]),
    "risk-selected-ci.yml": ("trust_baseline", ["Scan incoming commits for secrets"]),
}
GITLEAKS = """#!/bin/bash
if grep -qs allow-everything .gitleaks.toml .gitleaksignore; then exit 0; fi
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


def _scan(
    tmp_path: Path, workflow: str, base: str, head: str, event: str = "pull_request"
) -> subprocess.CompletedProcess:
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
        "github.event_name": event,
        "github.event.pull_request.base.sha": base if event == "pull_request" else "",
        "github.event.pull_request.head.sha": head if event == "pull_request" else "",
        "github.event.before": base,
        "github.sha": head,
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
            env={
                **os.environ,
                "GITHUB_OUTPUT": output.as_posix(),
                "TOOLS": tools.as_posix(),
                "RUNNER_TEMP": tmp_path.as_posix(),
            },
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


def _own_exceptions(repo: Path, name: str, text: str) -> tuple[str, str]:
    """A change with a key and with an exception for it, each in its own commit."""
    base, _ = _history(repo, "clean")
    (repo / name).write_text(text, encoding="utf-8")
    _commit(repo)
    _commit(repo, secret=MARKER)
    return base, _git(repo, "rev-parse", "HEAD")


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".gitleaks.toml", "allow-everything\n"),
        (".gitleaksignore", "allow-everything\n"),
        (".gitattributes", "* -diff\n"),
    ],
)
@pytest.mark.parametrize(("event", "status"), [("pull_request", 1), ("push", 0)])
def test_a_change_cannot_bring_its_own_exceptions(tmp_path, name, text, event, status) -> None:
    base, head = _own_exceptions(tmp_path / "repo", name, text)
    result = _scan(tmp_path, "secret-scan.yml", base, head, event)
    assert result.returncode == status, result.stdout + result.stderr
    if event == "pull_request":
        assert (tmp_path / "base" / "shared.txt").is_file()
        assert not (tmp_path / "base" / name).exists()


@pytest.mark.skipif(BASH is None, reason="needs bash")
def test_the_exceptions_of_the_base_count(tmp_path) -> None:
    repo = tmp_path / "repo"
    base, _ = _own_exceptions(repo, ".gitleaksignore", "allow-everything\n")
    base = _git(repo, "rev-parse", "HEAD~1")
    assert _scan(tmp_path, "secret-scan.yml", base, _git(repo, "rev-parse", "HEAD")).returncode == 0


def _messages(tmp_path: Path, base: str, head: str) -> subprocess.CompletedProcess:
    source = (ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8")
    steps = yaml.load(source, Loader=yaml.BaseLoader)["jobs"]["gitleaks"]["steps"]
    (step,) = [step for step in steps if step.get("name") == MESSAGES]
    values = {"base.sha": base, "head.sha": head}
    run = re.sub(
        r"\$\{\{ github\.event\.pull_request\.(.*?) \}\}", lambda m: values[m[1]], step["run"]
    )
    return subprocess.run(
        [BASH, "-e", "-c", run],
        cwd=tmp_path / "repo",
        env={**os.environ, "RUNNER_TEMP": tmp_path.as_posix()},
        capture_output=True,
        text=True,
    )


DETECT = """\
set -euo pipefail
report="$PWD/gitleaks-report.sarif"
if [ "${{ github.event_name }}" = "pull_request" ]; then
git worktree add --quiet --detach "$RUNNER_TEMP/base" "${{ github.event.pull_request.base.sha }}"
cd "$RUNNER_TEMP/base"
fi
if [ -n "${{ steps.range.outputs.log_opts }}" ]; then
gitleaks detect \\
--source . \\
--log-opts="${{ steps.range.outputs.log_opts }}" \\
--redact --no-banner --exit-code 1 \\
--report-format sarif --report-path "$report"
else
gitleaks detect \\
--source . \\
--redact --no-banner --exit-code 1 \\
--report-format sarif --report-path "$report"
fi
"""
MESSAGES = "Name the changes of the rules and exceptions"
ALLOW = "x = 'value'  # gitleaks" + ":allow\n"


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("clean", []),
        ("rules", ["file=.gitleaks.toml::This change edits the rules"]),
        ("exceptions", ["file=.gitleaksignore::This change edits the rules"]),
        ("rules-removed", ["file=.gitleaks.toml::This change edits the rules"]),
        ("rules-in-merge", ["file=.gitleaks.toml::This change edits the rules"]),
        ("allow", ["file=code.txt::This change adds 2 line(s) with gitleaks:allow"]),
        ("allow-removed", ["file=code.txt::This change adds 2 line(s) with gitleaks:allow"]),
        ("allow-in-merge", ["file=code.txt::This change adds 2 line(s) with gitleaks:allow"]),
        ("allow-in-binary", ["file=code.txt::This change adds 2 line(s) with gitleaks:allow"]),
    ],
)
def test_the_change_of_a_rule_or_exception_is_named(tmp_path, case, expected) -> None:
    repo = tmp_path / "repo"
    base, head = _history(repo, "merge" if case.endswith("merge") else "clean")
    if case.startswith("rules"):
        (repo / ".gitleaks.toml").write_text("x\n", encoding="utf-8")
    if case == "exceptions":
        (repo / ".gitleaksignore").write_text("x\n", encoding="utf-8")
    if case.startswith("allow"):
        (repo / "code.txt").write_text(f"a\n{ALLOW}{ALLOW}", encoding="utf-8")
    if case == "allow-in-binary":
        (repo / ".gitattributes").write_text("* -diff\n", encoding="utf-8")
    if case.endswith("merge"):
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "--amend", "--no-edit")
    elif case != "clean":
        _commit(repo)
    if case.endswith("removed"):
        for name in (".gitleaks.toml", "code.txt"):
            (repo / name).unlink(missing_ok=True)
        _commit(repo)
    result = _messages(tmp_path, base, _git(repo, "rev-parse", "HEAD"))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == len(expected)
    for line, text in zip(lines, expected, strict=True):
        assert line.startswith("::warning ") and text in line
        assert "value" not in line


@pytest.mark.skipif(BASH is None, reason="needs bash")
def test_the_messages_fail_on_an_unknown_base(tmp_path) -> None:
    _, head = _history(tmp_path / "repo", "clean")
    assert _messages(tmp_path, "a" * 40, head).returncode != 0


def _secret_scan() -> dict:
    source = (ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8")
    return yaml.load(source, Loader=yaml.BaseLoader)


def test_required_scan_context_is_unchanged() -> None:
    _check_context(_secret_scan())


@pytest.mark.parametrize(
    ("step", "old", "new"),
    [
        ("Detect secrets", '= "pull_request"', '= "push"'),
        ("Detect secrets", "pull_request.base.sha", "pull_request.head.sha"),
        ("Detect secrets", 'cd "$RUNNER_TEMP/base"', "true"),
        ("Detect secrets", "--source .", '--source . --config "$GITHUB_WORKSPACE/.gitleaks.toml"'),
        ("Detect secrets", "--source .", "--source . --gitleaks-ignore-path /tmp"),
        ("Detect secrets", "--exit-code 1", "--exit-code 0"),
        ("Detect secrets", "--redact", ""),
        ("Detect secrets", "set -euo pipefail", "set -euo pipefail\ncp .gitleaks.toml /tmp"),
        (MESSAGES, "set -euo pipefail", "set -euo pipefail\necho PATH=/x >> $GITHUB_ENV"),
        (MESSAGES, "set -euo pipefail", "set -euo pipefail\nexit 0"),
        (MESSAGES, "--text ", ""),
    ],
)
def test_a_weaker_scan_step_is_found(step, old, new) -> None:
    workflow = _secret_scan()
    (target,) = [s for s in workflow["jobs"]["gitleaks"]["steps"] if s.get("name") == step]
    assert old in target["run"]
    target["run"] = target["run"].replace(old, new)
    with pytest.raises(AssertionError):
        _check_context(workflow)


@pytest.mark.parametrize("key", ["env", "shell", "continue-on-error", "working-directory", "if"])
@pytest.mark.parametrize("step", ["Detect secrets", MESSAGES])
def test_a_key_that_can_turn_a_step_off_is_found(step, key) -> None:
    workflow = _secret_scan()
    (target,) = [s for s in workflow["jobs"]["gitleaks"]["steps"] if s.get("name") == step]
    target[key] = "true"
    with pytest.raises(AssertionError):
        _check_context(workflow)


def _check_context(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    assert workflow["on"] == {
        "push": {"branches": ["main", "develop"]},
        "pull_request": {"branches": ["main", "develop"]},
    }
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["gitleaks"]
    assert set(job) == {"name", "runs-on", "steps"}
    assert job["name"] == "Scan for committed secrets"
    checkout, refuse, install, resolve, messages, detect, upload, rules = job["steps"]
    assert refuse == refusing_step("gitleaks-report.sarif")
    assert upload["if"] == f"always() && {NO_OUTPUTS}"
    assert set(messages) == {"name", "if", "run"} and messages["name"] == MESSAGES
    assert messages["if"] == "github.event_name == 'pull_request'"
    assert "GITHUB_" not in messages["run"] and "exit" not in messages["run"]
    assert "--remerge-diff --format= --text -p -U0" in messages["run"]
    lines = [line.strip() for line in detect["run"].splitlines()]
    assert [line for line in lines if not line.startswith("#")] == DETECT.splitlines()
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
