"""Regression cases for explicit-success aggregation and the coverage ratchet."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/verify_integration.py"
WORKFLOW = ROOT / ".github/workflows/integration.yml"
JOBS = ("integration", "chaos", "coverage-gate")


@pytest.fixture
def verifier():
    assert SCRIPT.is_file(), "The explicit-success verifier is missing"
    spec = importlib.util.spec_from_file_location("verify_integration", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workflow(floor="56"):
    return yaml.safe_dump(
        {
            "jobs": {
                "coverage-gate": {
                    "steps": [
                        {
                            "name": "Full test suite with combined coverage",
                            "run": (
                                "pytest tests/ -q --tb=short --cov=tokenpak "
                                "--cov-report=xml:coverage-combined.xml --cov-report=term-missing "
                                "--cov-precision=12 --cov-fail-under=" + floor
                            ),
                        }
                    ]
                }
            }
        }
    )


def test_all_jobs_must_explicitly_succeed(verifier):
    assert verifier.verify_results(dict.fromkeys(JOBS, "success")) == []


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize(
    "result", ["skipped", "cancelled", "failure", None, "", "SUCCESS", "success ", "unknown"]
)
def test_each_job_rejects_every_non_success(verifier, job, result):
    results = dict.fromkeys(JOBS, "success")
    if result is None:
        del results[job]
    else:
        results[job] = result
    errors = verifier.verify_results(results)
    assert len(errors) == 1
    assert job in errors[0]


def test_reports_all_missing_jobs(verifier):
    assert len(verifier.verify_results({})) == 3


@pytest.mark.parametrize(
    "current,base,accept",
    [
        ("56", "56", True),
        ("57", "56", True),
        ("56", "57", False),
        ("56", "55", True),
        ("55", "55", False),
        ("56.01", "56", True),
        ("56", "56.01", False),
    ],
)
def test_ratchet_same_higher_and_lower_floors(verifier, current, base, accept):
    if accept:
        verifier.check_ratchet(workflow(current), workflow(base))
    else:
        with pytest.raises(ValueError):
            verifier.check_ratchet(workflow(current), workflow(base))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "null",
        "[",
        "jobs: {}",
        "jobs: []",
        workflow(""),
        workflow("NaN"),
        workflow("inf"),
        workflow("-1"),
        workflow("101"),
        workflow("${FLOOR}"),
        workflow("56 --cov-fail-under=0"),
        workflow("56").replace("--cov-fail-under=56", ""),
        workflow("56").replace("--cov-precision=12", "--cov-precision=0"),
        workflow("56 --cov-precision=0"),
        workflow("56 || true"),
        workflow("56").replace("pytest tests/", "echo"),
    ],
)
@pytest.mark.parametrize("side", ["current", "base"])
def test_ratchet_rejects_missing_and_malformed_inputs(verifier, bad, side):
    args = (bad, workflow()) if side == "current" else (workflow(), bad)
    with pytest.raises(ValueError):
        verifier.check_ratchet(*args)


@pytest.mark.parametrize(
    "old,new",
    [
        ("--cov=tokenpak", ""),
        ("--cov=tokenpak", "--cov"),
        ("--cov=tokenpak", "--cov=tokenpak.version"),
        ("--cov=tokenpak", "--cov=tokenpak --cov=tests"),
        ("--cov=tokenpak", "--cov tokenpak"),
        ("tests/", "tests/ci/"),
        ("tests/", "tests/ tests/ci/test_verify_integration.py"),
        ("--cov-fail-under=56", "--cov-fail-under=56 -k selected"),
        ("--cov-fail-under=56", "--cov-fail-under=56 -m unit"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --collect-only"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --co"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --no-cov"),
        ("--cov-fail-under=56", "--cov-fail-under=56 -p no:pytest_cov"),
        ("--cov-fail-under=56", "--cov-fail-under=56 -c alternate.ini"),
        ("--cov-fail-under=56", "--cov-fail-under=56 -o addopts=--no-cov"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --cov-config=alternate.ini"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --ignore=tests/integration"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --deselect=tests/test_example.py"),
        ("--cov-fail-under=56", "--cov-fail-under=56 --help"),
        ("--cov-precision=12", ""),
        ("--cov-report=xml:coverage-combined.xml", "--cov-report=xml:other.xml"),
        ("--cov-report=term-missing", ""),
        ("-q --tb=short", ""),
    ],
)
@pytest.mark.parametrize("side", ["current", "base"])
def test_ratchet_rejects_incompatible_commands(verifier, old, new, side):
    bad = workflow().replace(old, new)
    args = (bad, workflow()) if side == "current" else (workflow(), bad)
    with pytest.raises(ValueError):
        verifier.check_ratchet(*args)


@pytest.mark.parametrize("side", ["current", "base"])
@pytest.mark.parametrize(
    "scope,key,value",
    [
        (scope, "env", env)
        for scope in ("workflow", "job", "step")
        for env in (
            {"PYTEST_ADDOPTS": "--no-cov"},
            {"COVERAGE_RCFILE": "alternate.ini"},
            {"PATH": "/tmp/alternate-bin"},
        )
    ]
    + [
        ("step", "shell", "bash -c 'exit 0' {0}"),
        ("step", "working-directory", "alternate"),
    ]
    + [
        (scope, "defaults", {"run": override})
        for scope in ("workflow", "job")
        for override in (
            {"shell": "bash -c 'exit 0' {0}"},
            {"working-directory": "alternate"},
        )
    ],
)
def test_ratchet_rejects_execution_context_overrides(
    verifier, monkeypatch, side, scope, key, value
):
    def forbidden_execution(*args, **kwargs):
        pytest.fail("workflow context validation must not execute commands")

    monkeypatch.setattr(subprocess, "Popen", forbidden_execution)
    monkeypatch.setattr(os, "system", forbidden_execution)
    document = yaml.safe_load(workflow())
    job = document["jobs"]["coverage-gate"]
    target = {"workflow": document, "job": job, "step": job["steps"][0]}[scope]
    target[key] = value
    bad = yaml.safe_dump(document)
    args = (bad, workflow()) if side == "current" else (workflow(), bad)
    with pytest.raises(ValueError, match="execution context"):
        verifier.check_ratchet(*args)


def test_real_workflow_command_matches_fixture(verifier):
    assert verifier.check_ratchet(WORKFLOW.read_text(), workflow()) == (56, 56)
    assert verifier.check_ratchet(workflow(), WORKFLOW.read_text()) == (56, 56)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "config", "user.name", "Fixture")
    path = tmp_path / ".github/workflows/integration.yml"
    path.parent.mkdir(parents=True)
    path.write_text(workflow())
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "--quiet", "-m", "base")
    return tmp_path


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_trusted_base_reads_committed_file_not_worktree(verifier, repo, monkeypatch, event):
    monkeypatch.chdir(repo)
    base = git(repo, "rev-parse", "HEAD")
    (repo / ".github/workflows/integration.yml").write_text(workflow("1"))
    env = {"EVENT_NAME": event, "PR_BASE_SHA": base, "PUSH_BEFORE_SHA": base}
    assert verifier.trusted_base_workflow(env) == workflow()


@pytest.mark.parametrize(
    "event,missing_key,other_key",
    [
        ("pull_request", "PR_BASE_SHA", "PUSH_BEFORE_SHA"),
        ("push", "PUSH_BEFORE_SHA", "PR_BASE_SHA"),
    ],
)
def test_does_not_fall_back_to_other_event_base(
    verifier, repo, monkeypatch, event, missing_key, other_key
):
    monkeypatch.chdir(repo)
    env = {"EVENT_NAME": event, missing_key: "", other_key: git(repo, "rev-parse", "HEAD")}
    with pytest.raises(ValueError):
        verifier.trusted_base_workflow(env)


@pytest.mark.parametrize(
    "sha", ["", "0" * 40, "f" * 40, "main", "-HEAD", "$(touch injected)", "a" * 39]
)
def test_missing_invalid_or_unavailable_base_fails_closed(verifier, repo, monkeypatch, sha):
    monkeypatch.chdir(repo)
    with pytest.raises(ValueError):
        verifier.trusted_base_workflow({"EVENT_NAME": "pull_request", "PR_BASE_SHA": sha})
    assert not (repo / "injected").exists()


@pytest.mark.parametrize("event", ["", "workflow_dispatch", "pull_request_target"])
def test_unknown_event_fails_closed(verifier, event):
    with pytest.raises(ValueError):
        verifier.trusted_base_workflow({"EVENT_NAME": event})


def test_base_blob_is_not_a_commit(verifier, repo, monkeypatch):
    monkeypatch.chdir(repo)
    blob = git(repo, "rev-parse", "HEAD:.github/workflows/integration.yml")
    with pytest.raises(ValueError):
        verifier.trusted_base_workflow({"EVENT_NAME": "push", "PUSH_BEFORE_SHA": blob})


def test_base_missing_workflow_fails_closed(verifier, repo, monkeypatch):
    monkeypatch.chdir(repo)
    git(repo, "rm", ".github/workflows/integration.yml")
    git(repo, "commit", "--quiet", "-m", "missing workflow")
    with pytest.raises(ValueError):
        verifier.trusted_base_workflow(
            {"EVENT_NAME": "push", "PUSH_BEFORE_SHA": git(repo, "rev-parse", "HEAD")}
        )


@pytest.mark.parametrize(
    "bad_result,base_floor,expected", [(None, "56", 0), ("skipped", "56", 1), (None, "57", 1)]
)
def test_cli_exit_and_report(repo, bad_result, base_floor, expected):
    path = repo / ".github/workflows/integration.yml"
    path.write_text(workflow(base_floor))
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "--allow-empty", "-m", "trusted floor")
    base = git(repo, "rev-parse", "HEAD")
    path.write_text(workflow())
    env = {
        **os.environ,
        "EVENT_NAME": "pull_request",
        "PR_BASE_SHA": base,
        "RESULT_INTEGRATION": "success",
        "RESULT_CHAOS": "success",
        "RESULT_COVERAGE_GATE": bad_result or "success",
    }
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=repo, env=env, capture_output=True, text=True
    )
    assert result.returncode == expected, result.stderr
    assert json.loads(result.stdout)["ok"] is (expected == 0)


def test_workflow_verifier_always_runs_with_complete_inputs():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    job = jobs["integration-required"]
    assert job["if"] == "${{ always() }}"
    assert set(job["needs"]) == set(JOBS)
    assert not job.get("continue-on-error", False)
    checkout = job["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    step = job["steps"][-1]
    for name in JOBS:
        assert (
            step["env"]["RESULT_" + name.upper().replace("-", "_")]
            == "${{ needs." + name + ".result }}"
        )
    assert step["env"]["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert step["env"]["PUSH_BEFORE_SHA"] == "${{ github.event.before }}"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["run"] == "python3 scripts/ci/verify_integration.py"
    assert all("${{" not in s.get("run", "") for j in jobs.values() for s in j["steps"])
