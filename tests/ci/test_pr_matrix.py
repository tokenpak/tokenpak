"""PRs run the supported Python matrix against GitHub's test merge."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.ci import classify_changes as classifier
from scripts.ci import verify_selected_jobs as verifier
from tests.ci._bash import workflow_bash
from tests.ci._steps import NO_OUTPUTS

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/risk-selected-ci.yml"
BASH = workflow_bash()
TINY_TEST = "import pytest\n\n\n@pytest.mark.oss\ndef test_run():\n    pass\n"


@pytest.mark.parametrize("path", ["docs/usage.md", "sdk/src/index.ts", "tokenpak/formatting.py"])
def test_pull_request_adds_matrix_to_selected_partition(monkeypatch, tmp_path, path):
    change = classifier.ChangedPath("M", path)
    monkeypatch.setattr(classifier, "changes_from_git", lambda *_: ([change], 1, 0))
    dest = tmp_path / "plan.json"
    outputs = tmp_path / "outputs"
    args = ["--base", "a" * 40, "--head", "b" * 40, "--output-json", str(dest)]
    assert classifier.main(args) == 0
    default = json.loads(dest.read_text())["selections"]
    assert not default["full_python"]
    assert classifier.main([*args, "--push"]) == 0
    assert json.loads(dest.read_text())["selections"] == {
        **default,
        "full_python": path.startswith("tokenpak/"),
    }
    assert classifier.main([*args, "--pull-request", "--github-output", str(outputs)]) == 0
    assert json.loads(dest.read_text())["selections"] == {**default, "full_python": True}
    assert "run_full_python=true" in outputs.read_text().splitlines()


def test_push_includes_the_unit_paths_and_all_risk_selections():
    paths = _load("ci.yml")["on"]["push"]["paths"]
    assert set(paths) == set(classifier.PUSH_UNIT_PATHS)
    for pattern in paths + ["packaging/other", ".github/workflows/release.yml"]:
        path = pattern.replace("**", "subfolder/example.py")
        for status, old, new in [
            ("A", None, path),
            ("D", None, path),
            ("R", path, "docs/usage.md"),
            ("R", "docs/usage.md", path),
        ]:
            changes = [classifier.ChangedPath(status, new, old)]
            previous = classifier.classify_changes(changes)["selections"]
            got = classifier.classify_changes(changes, push=True)["selections"]
            assert got == {**previous, "full_python": True}


def test_pr_verifier_refuses_an_omitted_or_skipped_matrix(monkeypatch):
    for name in verifier.JOB_NAMES:
        monkeypatch.setenv("SELECTED_" + name.upper(), "false")
        monkeypatch.setenv("RESULT_" + name.upper(), "skipped")
    for name, result in {
        "CLASSIFIER_OK": "true",
        "FULL_CONSERVATIVE": "false",
        "UNKNOWN": "false",
        "CHANGES_RESULT": "success",
        "TRUST_BASELINE_RESULT": "success",
        "GITHUB_EVENT_NAME": "push",
    }.items():
        monkeypatch.setenv(name, result)
    assert verifier.main() == 0
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert verifier.main() == 1
    monkeypatch.setenv("SELECTED_FULL_PYTHON", "true")
    for status in ("failure", "cancelled", "skipped", "", "unknown"):
        monkeypatch.setenv("RESULT_FULL_PYTHON", status)
        assert verifier.main() == 1
    monkeypatch.setenv("RESULT_FULL_PYTHON", "success")
    assert verifier.main() == 0


def _assert_matrix(workflow):
    assert workflow["on"]["pull_request"] == {"branches": ["main", "develop"]}
    assert not ({"env", "defaults"} & workflow.keys())
    changes = workflow["jobs"]["changes"]
    classify = next(s for s in changes["steps"] if s.get("id") == "classify")
    assert (
        'elif [[ "${{ github.event_name }}" == "pull_request" ]]; then\n  classifier_args+=(--pull-request)'
        in classify["run"]
    )
    assert (
        'elif [[ "${{ github.event_name }}" == "push" ]]; then\n  classifier_args+=(--push)'
        in classify["run"]
    )
    assert "full_python" in workflow["jobs"]["ci_required"]["needs"]
    job = workflow["jobs"]["full_python"]
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    versions = [
        v.rsplit(" ", 1)[-1]
        for v in project["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", v)
    ]
    assert versions == ["3.11", "3.12", "3.13"]
    checkout, setup = (step["uses"] for step in job["steps"][:2])
    assert re.fullmatch(r"actions/checkout@[a-f0-9]{40}", checkout)
    assert re.fullmatch(r"actions/setup-python@[a-f0-9]{40}", setup)
    assert job == {
        "name": "Full Python matrix (${{ matrix.python-version }})",
        "needs": "changes",
        "if": "${{ always() && github.event_name == 'workflow_dispatch' && needs.changes.outputs.run_full_python == 'true' }}",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "150",
        "strategy": {"fail-fast": "false", "matrix": {"python-version": versions}},
        "steps": [
            {"uses": checkout, "with": {"ref": "${{ needs.changes.outputs.head }}"}},
            {
                "uses": setup,
                "with": {"python-version": "${{ matrix.python-version }}", "cache": "pip"},
            },
            {"name": "Install development shape", "run": 'python -m pip install -e ".[dev]"'},
            {
                "name": "Run full applicable Python suite",
                "run": "python -m pytest tests/ -q --tb=short \\\n"
                "  --continue-on-collection-errors \\\n"
                '  -m "not integration and not chaos and not slow and not needs_fast_host"\n',
            },
        ],
    }


def test_pr_matrix_contract():
    _assert_matrix(yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))


@pytest.mark.parametrize(
    "change",
    [
        lambda j: j["steps"][0]["with"].update(ref="main"),
        lambda j: j.update(
            {"if": "${{ always() && needs.changes.outputs.run_full_python == 'true' }}"}
        ),
        lambda j: j["strategy"]["matrix"]["python-version"].pop(),
        lambda j: j.update(env={"PYTEST_ADDOPTS": "-k smoke"}),
        lambda j: j.update(defaults={"run": {"shell": "sh"}}),
        lambda j: j["steps"][-1].update({"continue-on-error": "true"}),
        lambda j: j["steps"][-1].update(run=j["steps"][-1]["run"] + " || true"),
        lambda j: j["steps"].insert(2, {"run": "echo test >> $GITHUB_ENV"}),
    ],
)
def test_pr_matrix_rejects_a_weaker_job(change):
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    change(workflow["jobs"]["full_python"])
    with pytest.raises(AssertionError):
        _assert_matrix(workflow)


SHARED = "./.github/workflows/python-unit.yml"
PR_RESULT = (
    "${{ github.event_name == 'pull_request' && needs.pr_python.result || "
    "github.event_name == 'push' && needs.push_python.result || needs.full_python.result }}"
)


def _load(filename):
    return yaml.load(
        (WORKFLOW.parent / filename).read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )


def _assert_callers(risk, ci):
    # Manual CI keeps its matrix. Automatic events use the required aggregate.
    trigger = {
        "branches": ["main", "develop"],
        "paths": [
            "tokenpak/**",
            "tests/**",
            ".github/workflows/ci.yml",
            ".github/workflows/python-unit.yml",
            "pyproject.toml",
            "docs/cli-reference.md",
            "scripts/generate-cli-docs.py",
            "scripts/ci_ruff.py",
            "scripts/slim-install-smoke.sh",
            ".importlinter",
            "docs/import-debt-ledger.md",
        ],
    }
    assert {k: v for k, v in ci.items() if k != "jobs"} == {
        "name": "CI — Lint & Test",
        "on": {"push": trigger, "pull_request": trigger, "workflow_dispatch": ""},
        "concurrency": {
            "group": "${{ github.workflow }}-${{ github.ref }}",
            "cancel-in-progress": "true",
        },
        "permissions": {"contents": "read"},
    }
    assert ci["jobs"]["test"] == {
        "name": "Manual Python tests",
        "if": "${{ github.event_name == 'workflow_dispatch' }}",
        "permissions": {"contents": "read", "id-token": "write"},
        "uses": SHARED,
    }
    assert risk["jobs"]["pr_python"] == {
        "name": "Pull request Python",
        "if": "${{ github.event_name == 'pull_request' }}",
        "permissions": {"contents": "read", "id-token": "write"},
        "uses": SHARED,
    }
    assert risk["on"]["push"] == {"branches": ["main", "develop"]}
    assert risk["jobs"]["push_python"] == {
        "name": "Push Python",
        "needs": "changes",
        "if": "${{ always() && github.event_name == 'push' && needs.changes.outputs.run_full_python == 'true' }}",
        "permissions": {"contents": "read", "id-token": "write"},
        "uses": SHARED,
    }
    required = risk["jobs"]["ci_required"]
    assert {"pr_python", "push_python", "full_python"} <= set(required["needs"])
    assert required["steps"][-1]["env"]["RESULT_FULL_PYTHON"] == PR_RESULT
    for workflow, names in ((risk, {"pr_python", "push_python"}), (ci, {"test"})):
        assert {
            name for name, job in workflow["jobs"].items() if job.get("uses") == SHARED
        } == names


def test_single_instrumented_matrix_supplies_pr_evidence():
    risk, ci = _load("risk-selected-ci.yml"), _load("ci.yml")
    _assert_callers(risk, ci)
    called = _load("python-unit.yml")
    assert called["on"] == {"workflow_call": ""}
    assert set(called["jobs"]) == {"test", "slim", "coverage-upload"}
    job = called["jobs"]["test"]
    assert job["strategy"] == risk["jobs"]["full_python"]["strategy"]
    assert "if" not in job and "continue-on-error" not in job
    reports = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(reports) == 4
    for step in reports:
        assert re.fullmatch(r"actions/upload-artifact@[a-f0-9]{40}", step["uses"])
    assert [(s["if"], s["with"]) for s in reports[2:]] == [
        (
            f"always() && {NO_OUTPUTS}",
            {
                "name": "test-results-py${{ matrix.python-version }}",
                "path": "reports/test-results-py${{ matrix.python-version }}.xml",
                "retention-days": "30",
            },
        ),
        (
            f"always() && matrix.python-version == '3.11' && {NO_OUTPUTS}",
            {
                "name": "test-results-phase2-py${{ matrix.python-version }}",
                "path": "reports/test-results-phase2-py${{ matrix.python-version }}.xml",
                "retention-days": "30",
            },
        ),
    ]


@pytest.mark.parametrize(
    "change",
    [
        lambda risk, ci: ci["test"].pop("if"),
        lambda risk, ci: ci["test"].pop("permissions"),
        lambda risk, ci: risk["pr_python"].update(secrets="inherit"),
        lambda risk, ci: risk["pr_python"].update(uses="./.github/workflows/other.yml"),
        lambda risk, ci: risk["pr_python"].update({"if": "false"}),
        lambda risk, ci: risk["push_python"].update({"if": "true"}),
        lambda risk, ci: risk["push_python"].update(secrets="inherit"),
        lambda risk, ci: risk["ci_required"]["needs"].remove("push_python"),
        lambda risk, ci: ci["test"].update({"if": "${{ github.event_name != 'pull_request' }}"}),
        lambda risk, ci: risk["ci_required"]["needs"].remove("pr_python"),
        lambda risk, ci: risk["ci_required"]["steps"][-1]["env"].update(
            RESULT_FULL_PYTHON="success"
        ),
        lambda risk, ci: ci.update(second={"uses": SHARED}),
    ],
)
def test_duplicate_or_unchecked_pr_matrix_is_rejected(change):
    risk, ci = _load("risk-selected-ci.yml"), _load("ci.yml")
    change(risk["jobs"], ci["jobs"])
    with pytest.raises(AssertionError):
        _assert_callers(risk, ci)


def test_slim_matrix_matches_the_actual_release_environment():
    jobs = _load("python-unit.yml")["jobs"]
    release = _load("release.yml")["jobs"]["test"]
    release_commands = "\n".join(step.get("run", "") for step in release["steps"])
    install = "pip install -e . pytest pytest-asyncio pytest-benchmark pytest-mock"
    assert f"slim) {install} ;;" in release_commands
    assert 'slim) MARKERS="oss" ;;' in release_commands
    assert (
        jobs["test"]["strategy"]["matrix"]["python-version"]
        == release["strategy"]["matrix"]["python-version"]
    )
    steps = jobs["test"]["steps"]
    assert jobs["slim"] == {
        "name": "Changed slim tests (Python ${{ matrix.python-version }})",
        "if": "${{ github.event_name == 'pull_request' }}",
        "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read"},
        "timeout-minutes": "90",
        "strategy": jobs["test"]["strategy"],
        "steps": [
            {
                "uses": steps[0]["uses"],
                "with": {
                    "ref": "${{ github.sha }}",
                    "fetch-depth": "2",
                    "persist-credentials": "false",
                },
            },
            {
                "uses": steps[2]["uses"],
                "with": {"python-version": "${{ matrix.python-version }}", "cache": "pip"},
            },
            {
                "name": "Check changed tests in a clean slim install",
                "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
                "run": 'python -m venv "$RUNNER_TEMP/slim"\n'
                'source "$RUNNER_TEMP/slim/bin/activate"\n'
                "python -m pip install --upgrade pip\n"
                f"{install}\n"
                "# The event can retain an older base. Use the first parent of the merge.\n"
                'BASE_SHA="$(git rev-parse HEAD^1)" python -I -B scripts/ci/slim_tests.py\n',
            },
        ],
    }


@pytest.mark.parametrize("status", [0, 1, 2, 5])
def test_slim_tests_use_merged_paths_and_propagate_failures(monkeypatch, status):
    from scripts.ci import slim_tests

    base, head = "a" * 40, "b" * 40
    monkeypatch.setenv("BASE_SHA", base)
    monkeypatch.setenv("HEAD_SHA", head)

    def git(args):
        if args[1] == "show":
            return f"{base} {head}".encode()
        assert args == [
            "git",
            "diff",
            "--no-renames",
            "--diff-filter=AMT",
            "--name-only",
            "-z",
            base,
            "HEAD",
            "--",
            "tests/",
        ]
        return (
            b"tests/test_root.py\0tests/cli/test_new file.py\0tests/lib.py\0"
            b"tests/archive/test_old.py\0tests/_internal/test_demo.py\0"
            b"tests/ci/test_lossless_contract.py\0tests/optional/test_new.py\0"
        )

    def run(args):
        assert args == [
            slim_tests.sys.executable,
            "-m",
            "pytest",
            "-m",
            "(oss) and not needs_fast_host",
            "--continue-on-collection-errors",
            "-q",
            "--tb=short",
            "--",
            "tests/ci/test_lossless_contract.py",
            "tests/cli/test_new file.py",
            "tests/optional/test_new.py",
            "tests/test_root.py",
        ]
        return status

    monkeypatch.setattr(slim_tests.subprocess, "check_output", git)
    monkeypatch.setattr(slim_tests.subprocess, "call", run)
    assert slim_tests.main() == status


def test_slim_tests_cover_an_empty_diff_and_reject_the_wrong_revision(monkeypatch):
    from scripts.ci import slim_tests

    assert slim_tests.select([]) == ["tests/ci/test_lossless_contract.py"]
    monkeypatch.setenv("BASE_SHA", "a" * 40)
    monkeypatch.setenv("HEAD_SHA", "b" * 40)
    monkeypatch.setattr(slim_tests.subprocess, "check_output", lambda _: b"other parent")
    assert slim_tests.main() == 1
    with pytest.raises(ValueError):
        slim_tests.select(["tests/test_module.py::test_one.py"])


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize("head,status", [("feature", 0), ("main", 1)])
@pytest.mark.parametrize(
    "workflow,job,step,line",
    [
        ("integration.yml", "coverage-gate", "Require coverage of every changed", 0),
        ("python-unit.yml", "slim", "Check changed tests in a clean slim install", -1),
    ],
    ids=["coverage", "slim"],
)
def test_merge_checks_accept_an_event_with_an_older_base(
    tmp_path, workflow, job, step, line, head, status
):
    # GitHub keeps the first base in the event when main moves on.
    repo = tmp_path / "repo"
    runner = tmp_path / "runner"
    runner.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV", "GIT_", "PYTEST"))}
    identity = ("-c", "user.name=Test", "-c", "user.email=fixture", "-c", "commit.gpgsign=false")

    def git(*args):
        command = ["git", "-c", "core.autocrlf=false", *identity, *args]
        result = subprocess.run(command, cwd=repo, env=env, capture_output=True, check=True)
        return result.stdout.decode().strip()

    def commit(name, content):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8", newline="\n")
        git("add", "--all")
        git("commit", "--quiet", "--message", "Change")
        return git("rev-parse", "HEAD")

    repo.mkdir()
    git("init", "--quiet", "--initial-branch=main")
    for name in ("patch_checks.py", "slim_tests.py"):
        script = (ROOT / "scripts/ci" / name).read_text(encoding="utf-8")
        commit(f"scripts/ci/{name}", script)
    commit("tests/ci/test_lossless_contract.py", TINY_TEST)
    older = commit("tokenpak/module.py", "print()\n")
    git("switch", "--quiet", "--create", "feature")
    heads = {"feature": commit("tokenpak/module.py", "print(1)\n")}
    git("switch", "--quiet", "main")
    heads["main"] = commit("tokenpak/other.py", "print()\n")
    git("merge", "--quiet", "--no-ff", "--message", "Merge", "feature")
    report = {
        "tokenpak/module.py": {
            "executed_lines": [1],
            "missing_lines": [],
            "excluded_lines": [],
            "summary": {"num_statements": 1},
        }
    }
    (repo / "coverage-combined.json").write_text(json.dumps({"files": report}))
    event = {"pull_request": {"base": {"sha": older}, "head": {"sha": heads["feature"]}}}
    (tmp_path / "event.json").write_text(json.dumps(event))
    (run,) = [
        item["run"]
        for item in _load(workflow)["jobs"][job]["steps"]
        if item.get("name", "").startswith(step)
    ]
    env |= {
        "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
        "HEAD_SHA": heads[head],
        "PATH": os.pathsep.join([os.path.dirname(sys.executable), env["PATH"]]),
        "RUNNER_TEMP": runner.as_posix(),
    }
    result = subprocess.run(
        [BASH, "-e", "-c", "\n".join(run.splitlines()[line:])],
        cwd=repo,
        env=env,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == status, result.stderr.decode()
