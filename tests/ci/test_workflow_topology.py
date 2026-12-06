"""Mechanical contracts for risk-selected topology and workflow action pins."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci.classify_changes import CATEGORY_NAMES
from scripts.ci.verify_selected_jobs import JOB_NAMES

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "risk-selected-ci.yml"
WORKFLOWS = ROOT / ".github" / "workflows"
MAKEFILE = ROOT / "Makefile"
GITHUB_RELEASE_DOWNLOAD = re.compile(r"https://github\.com/[^\s\"']+/[^\s\"']+/releases/download/")
CHECKSUM_COMMAND = re.compile(r"\bsha256sum\s+(?:--check|-c)\b")
FETCH_COMMAND = re.compile(r"^\s*(?:curl|wget)\b")
FETCH_OUTPUT = re.compile(r"(?:^|\s)(?:-o|--output)\s+(?P<path>\"[^\"]+\"|'[^']+'|\S+)")
FETCH_OUTPUT_EQUALS = re.compile(r"(?:^|\s)--output=(?P<path>\"[^\"]+\"|'[^']+'|\S+)")
ARCHIVE_CONSUMER = re.compile(r"^\s*(?:sudo\s+)?(?:tar|unzip|install|chmod)\b")


def _workflow() -> dict:
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _commands(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_changes_job_exports_complete_classifier_contract() -> None:
    jobs = _workflow()["jobs"]
    outputs = jobs["changes"]["outputs"]
    expected = {
        "base",
        "head",
        "uv_lock_changed",
        "classifier_ok",
        *CATEGORY_NAMES,
        "shared_core",
        "large_diff",
        "multi_surface",
        "full_conservative",
        *(f"run_{name}" for name in JOB_NAMES),
    }

    assert set(outputs) == expected
    assert all(
        any(f"steps.{step}.outputs" in value for step in ("classify", "range", "lock"))
        for value in outputs.values()
    )


def test_manual_dispatch_requires_a_real_ancestor_range_and_forces_full_coverage() -> None:
    workflow = _workflow()
    commands = _commands(workflow["jobs"]["changes"])

    dispatch = workflow["on"]["workflow_dispatch"]
    assert dispatch["inputs"]["base_sha"]["required"] == "true"
    assert 'base="${{ inputs.base_sha }}"' in commands
    assert 'base" == "$head' in commands
    assert "^[0-9a-fA-F]{40}$" in commands
    assert "git merge-base --is-ancestor" in commands
    assert "--force-full-conservative" in commands


def test_pull_request_range_uses_the_feature_heads_merge_base() -> None:
    commands = _commands(_workflow()["jobs"]["changes"])

    assert 'base_tip="${{ github.event.pull_request.base.sha }}"' in commands
    assert 'base="$(git merge-base "$base_tip" "$head")"' in commands


def test_trust_baseline_is_always_on_and_runs_canonical_baselines() -> None:
    job = _workflow()["jobs"]["trust_baseline"]
    commands = _commands(job)

    assert job["needs"] == "changes"
    assert job["if"] == "${{ always() }}"
    assert 'python -m pip install -e ".[dev]"' in commands
    assert "scripts/ci/trust_baseline.py" in commands
    assert "scripts/release_check/release_check.py" in commands
    assert "public_safety_scan.py" in commands
    assert "license_policy_scan.py" in commands
    assert "gitleaks detect" in commands


def test_every_selectable_job_uses_a_job_level_condition() -> None:
    jobs = _workflow()["jobs"]
    for name in JOB_NAMES:
        job = jobs[name]
        assert job["needs"] == "changes"
        assert job["if"] == ("${{ always() && needs.changes.outputs.run_" + name + " == 'true' }}")


def test_aggregator_depends_on_and_verifies_every_job() -> None:
    job = _workflow()["jobs"]["ci_required"]
    assert job["if"] == "${{ always() }}"
    assert set(job["needs"]) == {
        "changes",
        "trust_baseline",
        "frozen_root_dependencies",
        "frozen_optional_integrations",
        *JOB_NAMES,
    }

    env = job["steps"][-1]["env"]
    for name in JOB_NAMES:
        key = name.upper()
        assert env[f"SELECTED_{key}"] == f"${{{{ needs.changes.outputs.run_{name} }}}}"
        assert env[f"RESULT_{key}"] == f"${{{{ needs.{name}.result }}}}"
    assert job["steps"][-1]["run"] == "python3 scripts/ci/verify_selected_jobs.py"


def test_lockfile_selects_frozen_integrations_at_supported_python_endpoints() -> None:
    jobs = _workflow()["jobs"]
    changes = jobs["changes"]
    detector = next(step for step in changes["steps"] if step.get("id") == "lock")
    assert changes["outputs"]["uv_lock_changed"] == "${{ steps.lock.outputs.changed }}"
    assert detector["env"] == {
        "BASE": "${{ steps.range.outputs.base }}",
        "HEAD": "${{ steps.range.outputs.head }}",
    }
    assert 'git diff --name-only --no-renames "$BASE" "$HEAD" -- uv.lock' in detector["run"]

    frozen = jobs["frozen_optional_integrations"]
    assert frozen["needs"] == "changes"
    assert frozen["if"] == "${{ needs.changes.outputs.uv_lock_changed == 'true' }}"
    supported = jobs["full_python"]["strategy"]["matrix"]["python-version"]
    assert frozen["strategy"]["matrix"]["python-version"] == [supported[0], supported[-1]]
    assert "uv sync --frozen" in _commands(frozen)
    assert "uv run --no-sync python -m pytest" in _commands(frozen)

    result_check = jobs["ci_required"]["steps"][-2]
    assert result_check["env"] == {
        "LOCK_CHANGED": "${{ needs.changes.outputs.uv_lock_changed }}",
        "RESULT": "${{ needs.frozen_optional_integrations.result }}",
    }
    assert "true:success|false:skipped" in result_check["run"]


def test_lockfile_requires_frozen_root_tests_on_every_supported_python() -> None:
    jobs = _workflow()["jobs"]
    root = jobs["frozen_root_dependencies"]
    commands = _commands(root)
    supported = re.findall(
        r'^\s*"Programming Language :: Python :: (3\.\d+)",$',
        (ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )

    assert root["needs"] == "changes"
    assert root["if"] == "${{ needs.changes.outputs.uv_lock_changed == 'true' }}"
    assert root["strategy"]["matrix"]["python-version"] == supported
    assert root["strategy"]["fail-fast"] == "false"
    assert root.get("continue-on-error", "false") == "false", (
        "Frozen root dependencies must fail when a matrix job fails"
    )
    assert root["steps"][0]["with"]["ref"] == "${{ needs.changes.outputs.head }}"
    assert 'uv sync --frozen --python "${{ matrix.python-version }}" --extra dev' in commands
    assert "uv pip check" in commands

    runtime_check = next(
        step
        for step in root["steps"]
        if step.get("name") == "Exercise the locked CLI and proxy runtime"
    )
    assert "if" not in runtime_check, "Frozen root runtime checks must run after setup succeeds"
    assert runtime_check.get("continue-on-error", "false") == "false", (
        "Frozen root runtime checks must propagate failures"
    )
    runtime_commands = re.sub(r"\\\n[ \t]*", "", runtime_check["run"]).strip().splitlines()
    assert runtime_commands[:1] == ["uv run --no-sync python -m tokenpak --version"], (
        "Frozen root dependencies must check the CLI version"
    )
    assert runtime_commands[1:] == [
        "uv run --no-sync python -m pytest -q --tb=short "
        "tests/test_cli_serve_smoke.py tests/test_core_runtime_proxy_compat.py"
    ], "Frozen root dependencies must run the complete pytest command"

    result_check = next(
        step
        for step in jobs["ci_required"]["steps"]
        if step.get("name") == "Verify frozen root dependencies result"
    )
    assert "if" not in result_check, "Frozen root result must be checked after checkout succeeds"
    assert result_check.get("continue-on-error", "false") == "false", (
        "Frozen root result check must propagate failures"
    )
    assert result_check["env"] == {
        "LOCK_CHANGED": "${{ needs.changes.outputs.uv_lock_changed }}",
        "RESULT": "${{ needs.frozen_root_dependencies.result }}",
    }
    assert "true:success|false:skipped" in result_check["run"]
    assert "exit 1" in result_check["run"]


AUDIT_COMMAND = "npm audit --include=dev --audit-level=high"
AUDIT_DIRECTORIES = ("sdk", "packages/tokenpak-js")
# sdk/dist is committed (sdk/package.json "main": "dist/index.js"); packages/tokenpak-js
# commits no build output, so only the sdk matrix entry rebuilds and compares.
COMMITTED_BUILD_CONDITION = "${{ matrix.package-directory == 'sdk' }}"
CLEAN_STEP_NAME = "Remove committed build before rebuilding"
# The workflow removes dist itself instead of running the package's clean script
# (`rm -rf dist/`), so a script change cannot keep stale files, and without a
# trailing slash rm removes a committed dist symlink instead of emptying its target.
CLEAN_RUN = "rm -rf dist"
BUILD_CHECK_NAME = "Verify committed build matches a fresh build"
BUILD_CHECK_MESSAGE = (
    "::error::sdk/dist does not match a fresh build of sdk/src; "
    "run `npm run build` in `sdk/` and commit `sdk/dist`."
)
CHANGES_HEADER = "Files that differ from a fresh build:"
NOT_FILES_HEADER = "Committed entries in sdk/dist that are not plain files (mode 100644):"
EMPTY_DIST = "(sdk/dist has no committed files)"
BUILD_CHECK_RUN = r"""# The whole repository, so build output that tsconfig sends outside dist
# is compared too; only the installed dependencies are left out.
changes="$(git status --porcelain --ignored --untracked-files=all -- ':(top)' ':(top,exclude)sdk/node_modules')"
entries="$(git ls-files --stage --full-name -- dist)"
# git status does not look inside a gitlink, so dist must hold plain files.
not_files="$(printf '%s\n' "$entries" | awk '$1 != "100644"')"
if [ -z "$entries" ]; then
  not_files="(sdk/dist has no committed files)"
fi
if [ -n "$changes" ]; then
  echo "Files that differ from a fresh build:"
  printf '%s\n' "$changes"
fi
if [ -n "$not_files" ]; then
  echo "Committed entries in sdk/dist that are not plain files (mode 100644):"
  printf '%s\n' "$not_files"
fi
if [ -n "$changes$not_files" ]; then
  echo "::error::sdk/dist does not match a fresh build of sdk/src; run \`npm run build\` in \`sdk/\` and commit \`sdk/dist\`."
  exit 1
fi
"""


RISK_SELECTED_CONTEXT = {
    "name": "Risk-selected CI",
    "on": {
        "pull_request": {"branches": ["main", "develop"]},
        "push": {"branches": ["main", "develop"]},
        "workflow_dispatch": {
            "inputs": {
                "base_sha": {
                    "description": "Exact ancestor commit for delta trust and secret scans",
                    "required": "true",
                    "type": "string",
                }
            }
        },
    },
    "concurrency": {
        "group": "risk-selected-${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": "true",
    },
    "permissions": {"contents": "read"},
}


def _assert_pr_audit_topology(workflow: dict) -> None:
    assert {key: value for key, value in workflow.items() if key != "jobs"} == (
        RISK_SELECTED_CONTEXT
    ), "PR audit workflow context changed"

    job = workflow["jobs"]["javascript_sdk"]
    checkout, setup_node = (step.get("uses", "") for step in job["steps"][:2])
    assert re.fullmatch(r"actions/checkout@[0-9a-fA-F]{40}", checkout)
    assert re.fullmatch(r"actions/setup-node@[0-9a-fA-F]{40}", setup_node)
    assert job == {
        "name": "JavaScript SDK frozen install and audit (${{ matrix.package-name }})",
        "needs": "changes",
        "if": "${{ always() && needs.changes.outputs.run_javascript_sdk == 'true' }}",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "30",
        "strategy": {
            "fail-fast": "false",
            "matrix": {
                "include": [
                    {
                        "package-name": directory.rsplit("/", 1)[-1],
                        "package-directory": directory,
                        "lockfile": f"{directory}/package-lock.json",
                    }
                    for directory in AUDIT_DIRECTORIES
                ],
            },
        },
        "defaults": {"run": {"working-directory": "${{ matrix.package-directory }}"}},
        "steps": [
            {"uses": checkout, "with": {"ref": "${{ github.sha }}"}},
            {
                "uses": setup_node,
                "with": {
                    "node-version": "22.18.0",
                    "cache": "npm",
                    "cache-dependency-path": "${{ matrix.lockfile }}",
                },
            },
            {
                "name": "Verify manifest and lock exist",
                "run": "test -f package.json && test -f package-lock.json",
            },
            {"name": "Frozen dependency install", "run": "npm ci"},
            {
                "name": CLEAN_STEP_NAME,
                "if": COMMITTED_BUILD_CONDITION,
                "run": CLEAN_RUN,
            },
            {"name": "Build and typecheck", "run": "npm run build"},
            {
                "name": BUILD_CHECK_NAME,
                "if": COMMITTED_BUILD_CONDITION,
                "run": BUILD_CHECK_RUN,
            },
            {"name": "Run SDK tests", "run": "npm test -- --runInBand"},
            {"name": "Audit production and development dependencies", "run": AUDIT_COMMAND},
        ],
    }, "javascript_sdk audit job context changed"


def _assert_pr_audit_inputs(root: Path) -> None:
    for directory in AUDIT_DIRECTORIES:
        package = root / directory
        lockfile = package / "package-lock.json"
        assert lockfile.is_file(), lockfile
        for filename in (".npmrc", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock"):
            path = package / filename
            assert not path.exists() and not path.is_symlink(), path


def test_pr_audit_topology() -> None:
    _assert_pr_audit_topology(_workflow())
    _assert_pr_audit_inputs(ROOT)


@pytest.mark.parametrize("pull_request", [True, False], ids=["pull-request", "push-or-dispatch"])
def test_javascript_audit_checkout(tmp_path: Path, pull_request: bool) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "commit.gpgSign=false", *args], cwd=tmp_path, text=True
        ).strip()

    def write_lockfiles(version: str) -> None:
        for directory in AUDIT_DIRECTORIES:
            package = tmp_path / directory
            package.mkdir(parents=True, exist_ok=True)
            lock = {
                "name": "synthetic",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "packages": {
                    "": {
                        "name": "synthetic",
                        "version": "1.0.0",
                        "devDependencies": {"fixture-dependency": "*"},
                    },
                    "node_modules/fixture-dependency": {"version": version, "dev": True},
                },
            }
            (package / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")

    git("init", "--initial-branch=main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    write_lockfiles("1.0.0")
    git("add", ".")
    git("commit", "-m", "Initial lockfiles")
    git("branch", "feature")
    write_lockfiles("2.0.0")
    git("commit", "-am", "Advance base lockfiles")
    git("checkout", "feature")
    (tmp_path / "sdk" / "feature.js").touch()
    git("add", ".")
    git("commit", "-m", "Change SDK source on feature branch")
    feature = git("rev-parse", "HEAD")
    git("merge", "--no-edit", "main")
    merge = git("rev-parse", "HEAD")

    checkout = _workflow()["jobs"]["javascript_sdk"]["steps"][0]
    ref = checkout["with"]["ref"]
    # A PR event's github.sha is the synthetic merge. A push or dispatch
    # event's github.sha is the commit that triggered the workflow.
    revisions = {
        "${{ github.sha }}": merge if pull_request else feature,
        "${{ needs.changes.outputs.head }}": feature,
    }
    git("checkout", "--detach", revisions[ref])
    expected = "2.0.0" if pull_request else "1.0.0"
    for directory in AUDIT_DIRECTORIES:
        lockfile = tmp_path / directory / "package-lock.json"
        packages = json.loads(lockfile.read_text(encoding="utf-8"))["packages"]
        assert packages["node_modules/fixture-dependency"]["version"] == expected


@pytest.mark.parametrize(
    ("level", "key", "value"),
    [
        ("workflow", "env", {"NPM_CONFIG_REGISTRY": "https://example.invalid"}),
        ("workflow", "defaults", {"run": {"shell": "bash {0}", "working-directory": "sdk"}}),
        ("workflow", "on", {"push": {"branches": ["main"]}}),
        ("job", "env", {"NPM_CONFIG_REGISTRY": "https://example.invalid"}),
        ("job", "continue-on-error", "true"),
        ("job", "if", "false"),
        ("job", "runs-on", "windows-latest"),
        ("job", "container", {"image": "node:22"}),
        ("job", "concurrency", {"group": "audit", "cancel-in-progress": "true"}),
        ("job-defaults", "shell", "bash {0}"),
        ("job-defaults", "working-directory", "sdk"),
        ("matrix", "include", [{"package-directory": "sdk"}]),
        ("audit", "env", {"NPM_CONFIG_REGISTRY": "https://example.invalid"}),
        ("audit", "shell", "bash {0}"),
        ("audit", "working-directory", "sdk"),
        ("audit", "continue-on-error", "true"),
        ("audit", "if", "false"),
        ("audit", "run", AUDIT_COMMAND + " || true"),
        ("audit", "run", AUDIT_COMMAND + "; exit 0"),
        ("audit", "run", AUDIT_COMMAND + " --registry=https://example.invalid"),
        ("audit", "run", AUDIT_COMMAND + " --omit=dev"),
        ("audit", "run", AUDIT_COMMAND + " --audit-level=none"),
        ("audit", "run", AUDIT_COMMAND.replace(" --include=dev", "")),
        ("checkout-inputs", "ref", "other-branch"),
        ("checkout-inputs", "ref", "${{ needs.changes.outputs.head }}"),
        ("checkout-inputs", "path", "other-directory"),
        ("setup-inputs", "registry-url", "https://example.invalid"),
        ("install", "run", 'echo "NPM_CONFIG_OMIT=dev" >> "$GITHUB_ENV"'),
        ("build", "run", 'echo "/tmp/bin" >> "$GITHUB_PATH"'),
    ],
    ids=[
        "workflow-env",
        "workflow-defaults",
        "missing-pr-trigger",
        "job-env",
        "job-mask",
        "job-condition",
        "runner",
        "container",
        "concurrency",
        "job-shell",
        "job-directory",
        "matrix-drop",
        "audit-registry",
        "audit-shell",
        "audit-directory",
        "audit-mask",
        "audit-condition",
        "or-true",
        "exit-zero",
        "registry-flag",
        "omit-dev",
        "audit-level",
        "missing-flag",
        "checkout-ref",
        "checkout-feature-head",
        "checkout-path",
        "setup-registry",
        "github-env",
        "github-path",
    ],
)
def test_pr_audit_rejects_context_overrides(level: str, key: str, value: object) -> None:
    workflow = _workflow()
    _override_target(workflow, level)[key] = value

    with pytest.raises(AssertionError, match="audit .*context changed"):
        _assert_pr_audit_topology(workflow)


def _override_target(workflow: dict, level: str) -> dict:
    job = workflow["jobs"]["javascript_sdk"]
    steps = job["steps"]
    targets = {
        "workflow": lambda: workflow,
        "job": lambda: job,
        "job-defaults": lambda: job["defaults"]["run"],
        "matrix": lambda: job["strategy"]["matrix"],
        "sdk-entry": lambda: job["strategy"]["matrix"]["include"][0],
        "audit": lambda: steps[-1],
        "checkout-inputs": lambda: steps[0]["with"],
        "setup-inputs": lambda: steps[1]["with"],
        "install": lambda: steps[_step_index(steps, "Frozen dependency install")],
        "clean": lambda: steps[_step_index(steps, CLEAN_STEP_NAME)],
        "build": lambda: steps[_step_index(steps, "Build and typecheck")],
        "check": lambda: steps[_step_index(steps, BUILD_CHECK_NAME)],
    }
    return targets[level]()


# Each case is one way to keep a stale sdk/dist from failing the job.
@pytest.mark.parametrize(
    ("level", "key", "value"),
    [
        pytest.param("sdk-entry", "package-directory", "./sdk", id="sdk-directory"),
        pytest.param("clean", "if", "false", id="clean-condition"),
        pytest.param(
            "clean",
            "if",
            "${{ matrix.package-directory == 'packages/tokenpak-js' }}",
            id="clean-other-package",
        ),
        pytest.param("clean", "continue-on-error", "true", id="clean-mask"),
        pytest.param("clean", "working-directory", "packages/tokenpak-js", id="clean-directory"),
        pytest.param("clean", "shell", "true {0}", id="clean-shell"),
        pytest.param("clean", "env", {"PATH": "/nonexistent"}, id="clean-env"),
        pytest.param("clean", "run", "true", id="clean-skipped"),
        pytest.param("clean", "run", "npm run clean", id="clean-package-script"),
        pytest.param("clean", "run", "rm -rf dist/", id="clean-follows-symlink"),
        pytest.param("build", "if", "false", id="build-condition"),
        pytest.param("build", "continue-on-error", "true", id="build-mask"),
        pytest.param("build", "working-directory", "packages/tokenpak-js", id="build-directory"),
        pytest.param("build", "shell", "true {0}", id="build-shell"),
        pytest.param("build", "env", {"NODE_OPTIONS": "--require ./restore.js"}, id="build-env"),
        pytest.param("build", "run", "npm run build; git checkout -- dist", id="build-restore"),
        pytest.param("check", "if", "false", id="check-condition"),
        pytest.param(
            "check", "if", "${{ matrix.package-name == 'tokenpak-js' }}", id="check-other-package"
        ),
        pytest.param("check", "continue-on-error", "true", id="check-mask"),
        pytest.param("check", "env", {"GIT_DIR": "/tmp/empty"}, id="check-git-dir"),
        pytest.param("check", "shell", "bash {0}", id="check-shell-without-errexit"),
        pytest.param("check", "working-directory", "packages/tokenpak-js", id="check-directory"),
        pytest.param(
            "check", "run", BUILD_CHECK_RUN.replace("exit 1", "exit 0"), id="check-exit-zero"
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace("node_modules')\"", "node_modules' || true)\""),
            id="check-status-or-true",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace('-name -- dist)"', '-name -- dist || true)"'),
            id="check-ls-files-or-true",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace('[ -n "$changes$not_files" ]', '[ -n "$changes" ]'),
            id="check-ignores-entries",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace('$1 != "100644"', '$1 != "100644" && $1 != "160000"'),
            id="check-accepts-gitlinks",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace('not_files="(sdk/dist has no committed files)"', ":"),
            id="check-accepts-empty-dist",
        ),
        pytest.param(
            "check", "run", BUILD_CHECK_RUN.replace("--ignored ", ""), id="check-without-ignored"
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace("--untracked-files=all", "--untracked-files=no"),
            id="check-without-untracked",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace("':(top)' ':(top,exclude)sdk/node_modules'", "dist"),
            id="check-dist-only",
        ),
        pytest.param(
            "check",
            "run",
            BUILD_CHECK_RUN.replace('[ -n "$changes$not_files" ]', '[ -z "$changes$not_files" ]'),
            id="check-inverted",
        ),
        pytest.param("check", "run", "git diff --exit-code -- dist\n", id="check-diff-only"),
    ],
)
def test_committed_build_steps_reject_overrides(level: str, key: str, value: object) -> None:
    workflow = _workflow()
    _override_target(workflow, level)[key] = value

    with pytest.raises(AssertionError, match="audit job context changed"):
        _assert_pr_audit_topology(workflow)


def _step_index(steps: list[dict], name: str) -> int:
    (index,) = (i for i, step in enumerate(steps) if step.get("name") == name)
    return index


def _drop_step(steps: list[dict], name: str) -> None:
    del steps[_step_index(steps, name)]


def _move_step_after(steps: list[dict], name: str, anchor: str) -> None:
    step = steps.pop(_step_index(steps, name))
    steps.insert(_step_index(steps, anchor) + 1, step)


def _move_step_before(steps: list[dict], name: str, anchor: str) -> None:
    step = steps.pop(_step_index(steps, name))
    steps.insert(_step_index(steps, anchor), step)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda steps: _drop_step(steps, CLEAN_STEP_NAME),
        lambda steps: _drop_step(steps, BUILD_CHECK_NAME),
        lambda steps: _move_step_after(steps, CLEAN_STEP_NAME, "Build and typecheck"),
        lambda steps: _move_step_before(steps, BUILD_CHECK_NAME, "Build and typecheck"),
        lambda steps: _move_step_after(steps, BUILD_CHECK_NAME, "Run SDK tests"),
        lambda steps: steps.insert(
            _step_index(steps, BUILD_CHECK_NAME),
            {"name": "Commit fresh build", "run": "git add -A dist && git commit -qm build"},
        ),
    ],
    ids=[
        "drop-clean",
        "drop-check",
        "clean-after-build",
        "check-before-build",
        "check-after-tests",
        "commit-before-check",
    ],
)
def test_pr_audit_rejects_moved_or_dropped_build_check(mutate) -> None:
    workflow = _workflow()
    mutate(workflow["jobs"]["javascript_sdk"]["steps"])
    with pytest.raises(AssertionError, match="audit job context changed"):
        _assert_pr_audit_topology(workflow)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "commit.gpgSign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


FRESH_BUILD = {
    "sdk/dist/client.js": "exports.timeout = 30;\n",
    "sdk/dist/index.js": 'require("./client");\n',
}
SOURCES = {"sdk/src/client.ts": "export const timeout = 30;\n"}


def _build_check_repository(root: Path, committed: dict[str, str] = FRESH_BUILD) -> Path:
    shutil.copyfile(ROOT / ".gitignore", root / ".gitignore")
    _write_files(root, {**SOURCES, **committed})
    _git(root, "init", "--initial-branch=main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "--force", ".gitignore", "sdk", *{name.split("/")[0] for name in committed})
    _git(root, "commit", "-m", "Committed build")
    return root / "sdk"


def _run_step(package: Path, name: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    steps = _workflow()["jobs"]["javascript_sdk"]["steps"]
    # GitHub runs a step without a shell key as `bash -e {0}`.
    return subprocess.run(
        ["bash", "-e", "-c", steps[_step_index(steps, name)]["run"]],
        cwd=package,
        check=False,
        capture_output=True,
        text=True,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param("none", [], id="none"),
        pytest.param("source-only", [], id="source-only"),
        pytest.param("installed-dependencies", [], id="installed-dependencies"),
        pytest.param("changed", [CHANGES_HEADER, " M sdk/dist/client.js"], id="changed"),
        pytest.param("removed", [CHANGES_HEADER, " D sdk/dist/client.js"], id="removed"),
        pytest.param("added", [CHANGES_HEADER, "?? sdk/dist/extra.js"], id="added"),
        pytest.param(
            "added-nested", [CHANGES_HEADER, "?? sdk/dist/nested/extra.js.map"], id="added-nested"
        ),
        pytest.param("added-ignored", [CHANGES_HEADER, "!! sdk/dist/extra.js"], id="added-ignored"),
        pytest.param(
            "changed-in-package", [CHANGES_HEADER, " M sdk/types/client.d.ts"], id="declaration-dir"
        ),
        pytest.param(
            "changed-outside-package",
            [CHANGES_HEADER, " M types/client.d.ts"],
            id="out-dir-outside-package",
        ),
        pytest.param(
            "added-outside-package", [CHANGES_HEADER, "?? out/client.js"], id="new-output-folder"
        ),
        pytest.param("moved", [NOT_FILES_HEADER, EMPTY_DIST], id="dist-moved-away"),
        pytest.param(
            "executable",
            [NOT_FILES_HEADER, "100755 {client} 0\tsdk/dist/client.js"],
            id="executable-file",
        ),
        pytest.param("gitlink", [NOT_FILES_HEADER, "160000 {head} 0\tsdk/dist"], id="gitlink"),
    ],
)
def test_committed_build_check_names_each_difference(
    tmp_path: Path, change: str, expected: list[str]
) -> None:
    committed = {**FRESH_BUILD, "sdk/types/client.d.ts": "", "types/client.d.ts": ""}
    package = _build_check_repository(tmp_path, committed)
    dist = package / "dist"
    head = _git(tmp_path, "rev-parse", "HEAD").strip()
    client = _git(tmp_path, "rev-parse", "HEAD:sdk/dist/client.js").strip()
    if change == "source-only":
        # The check itself does not build: a committed source change with the old
        # build passes here, and fails in CI once the build step rewrites dist.
        (package / "src" / "client.ts").write_text("export const timeout = 60;\n", encoding="utf-8")
        _git(tmp_path, "commit", "-qam", "Change the source only")
    elif change == "installed-dependencies":
        _write_files(package, {"node_modules/axios/index.js": "module.exports = {};\n"})
    elif change == "changed":
        (dist / "client.js").write_text("exports.timeout = 60;\n", encoding="utf-8")
    elif change == "removed":
        (dist / "client.js").unlink()
    elif change == "added":
        (dist / "extra.js").write_text("exports.extra = 1;\n", encoding="utf-8")
    elif change == "added-nested":
        _write_files(dist, {"nested/extra.js.map": "{}\n"})
    elif change == "added-ignored":
        exclude = tmp_path / ".git" / "info" / "exclude"
        exclude.write_text("sdk/dist/extra.js\n", encoding="utf-8")
        (dist / "extra.js").write_text("exports.extra = 1;\n", encoding="utf-8")
    elif change == "changed-in-package":
        _write_files(package, {"types/client.d.ts": "export declare const timeout = 60;\n"})
    elif change == "changed-outside-package":
        _write_files(tmp_path, {"types/client.d.ts": "export declare const timeout = 60;\n"})
    elif change == "added-outside-package":
        _write_files(tmp_path, {"out/client.js": "exports.timeout = 60;\n"})
    elif change == "moved":
        _git(tmp_path, "mv", "sdk/dist", "sdk/lib")
        _git(tmp_path, "commit", "-m", "Move the build out of dist")
    elif change == "executable":
        (dist / "client.js").chmod(0o755)
        _git(tmp_path, "update-index", "--chmod=+x", "sdk/dist/client.js")
        _git(tmp_path, "commit", "-m", "Mark the build executable")
    elif change == "gitlink":
        # A gitlink hides the folder from git status even when it holds files.
        _git(tmp_path, "rm", "-r", "-q", "--cached", "sdk/dist")
        _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},sdk/dist")
        _git(tmp_path, "commit", "-m", "Track the build as a gitlink")
        assert _git(tmp_path, "status", "--porcelain", "--ignored", "--", "sdk/dist") == ""

    result = _run_step(package, BUILD_CHECK_NAME)

    if not expected:
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    else:
        assert result.returncode == 1, result
        lines = [line.format(head=head, client=client) for line in expected]
        assert result.stdout.splitlines() == [*lines, BUILD_CHECK_MESSAGE]


@pytest.mark.parametrize(
    ("committed", "link", "build", "expected"),
    [
        pytest.param(
            {**FRESH_BUILD, "sdk/dist/removed.js": "exports.removed = 1;\n"},
            False,
            FRESH_BUILD,
            {" D sdk/dist/removed.js"},
            id="build-of-a-removed-source",
        ),
        pytest.param(
            {**FRESH_BUILD, "sdk/dist/client.js": "exports.timeout = 60;\n"},
            True,
            FRESH_BUILD,
            {" D sdk/dist", "?? sdk/dist/client.js", "?? sdk/dist/index.js"},
            id="stale-build-behind-a-dist-link",
        ),
        pytest.param(
            {"sdk/lib/client.js": "exports.timeout = 60;\n"},
            False,
            {"sdk/lib/client.js": "exports.timeout = 30;\n"},
            {" M sdk/lib/client.js", EMPTY_DIST},
            id="stale-build-moved-by-out-dir",
        ),
        pytest.param(
            FRESH_BUILD,
            False,
            {},
            {" D sdk/dist/client.js", " D sdk/dist/index.js"},
            id="build-wrote-nothing",
        ),
    ],
)
def test_clean_build_and_check_reject_stale_committed_build(
    tmp_path: Path, committed: dict[str, str], link: bool, build: dict[str, str], expected: set
) -> None:
    package = _build_check_repository(tmp_path, committed)
    if link:
        _git(tmp_path, "mv", "sdk/dist", "sdk/dist-copy")
        (package / "dist").symlink_to("dist-copy", target_is_directory=True)
        _git(tmp_path, "add", "sdk/dist")
        _git(tmp_path, "commit", "-m", "Link the build folder")

    clean = _run_step(package, CLEAN_STEP_NAME)
    assert clean.returncode == 0, clean
    # Stand-in for `npm run build`: tsc writes each output of the current sources.
    _write_files(tmp_path, build)
    result = _run_step(package, BUILD_CHECK_NAME)

    assert result.returncode == 1, result
    lines = result.stdout.splitlines()
    assert lines[0] in (CHANGES_HEADER, NOT_FILES_HEADER)
    assert lines[-1] == BUILD_CHECK_MESSAGE
    assert expected <= set(lines), lines


def test_committed_build_check_fails_when_git_fails(tmp_path: Path) -> None:
    package = _build_check_repository(tmp_path)
    shutil.rmtree(tmp_path / ".git")
    result = _run_step(
        package,
        BUILD_CHECK_NAME,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)},
    )
    assert result.returncode != 0
    assert "fresh build" not in result.stdout


def test_committed_build_check_fails_when_only_git_status_fails(tmp_path: Path) -> None:
    package = _build_check_repository(tmp_path)
    (package / "dist" / "client.js").write_text("exports.timeout = 60;\n", encoding="utf-8")
    # git status needs the commit's tree; git ls-files reads only the index.
    tree = _git(tmp_path, "rev-parse", "HEAD^{tree}").strip()
    (tmp_path / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    assert _git(tmp_path, "ls-files", "--", "sdk/dist")

    result = _run_step(package, BUILD_CHECK_NAME)

    assert result.returncode not in (0, 1), result
    assert "fresh build" not in result.stdout


def test_committed_build_steps_run_only_for_the_package_with_a_committed_build() -> None:
    job = _workflow()["jobs"]["javascript_sdk"]
    steps = job["steps"]
    entries = job["strategy"]["matrix"]["include"]
    committed = [
        directory
        for directory in AUDIT_DIRECTORIES
        if _git(ROOT, "ls-files", "--", f"{directory}/dist")
    ]
    assert committed == ["sdk"]
    condition = re.compile(r"\$\{\{ matrix\.(?P<key>[a-z-]+) == '(?P<value>[a-z/-]+)' \}\}")
    for name in (CLEAN_STEP_NAME, BUILD_CHECK_NAME):
        match = condition.fullmatch(steps[_step_index(steps, name)]["if"])
        assert match, name
        selected = [
            entry["package-directory"]
            for entry in entries
            if entry.get(match["key"]) == match["value"]
        ]
        assert selected == committed, name


def test_sdk_build_writes_lf_line_endings() -> None:
    # Without newLine, tsc writes CRLF on Windows and the build check fails in CI.
    config = json.loads((ROOT / "sdk" / "tsconfig.json").read_text(encoding="utf-8"))
    assert config["compilerOptions"]["newLine"] == "lf"


def test_gitignore_lets_git_add_take_new_sdk_build_files(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    shutil.copyfile(ROOT / ".gitignore", tmp_path / ".gitignore")
    for path in (
        "sdk/dist/new.js",
        "sdk/dist/nested/new.d.ts.map",
        "dist/tokenpak.whl.txt",
        "packages/tokenpak-js/dist/index.js",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("build output\n", encoding="utf-8")
    git("init", "--initial-branch=main")
    git("add", "sdk/dist")

    assert git("ls-files").splitlines() == ["sdk/dist/nested/new.d.ts.map", "sdk/dist/new.js"]
    status = git("status", "--porcelain", "--ignored", "--untracked-files=all").splitlines()
    assert "!! dist/tokenpak.whl.txt" in status
    assert "!! packages/tokenpak-js/dist/index.js" in status


def test_pr_audit_rejects_added_action() -> None:
    workflow = _workflow()
    workflow["jobs"]["javascript_sdk"]["steps"].insert(2, {"uses": "example/action@" + "a" * 40})
    with pytest.raises(AssertionError, match="audit job context changed"):
        _assert_pr_audit_topology(workflow)


@pytest.mark.parametrize("step_index", [0, 1])
@pytest.mark.parametrize("action,ref", [("example/action", "a" * 40), ("", "v7"), ("", "a" * 39)])
def test_pr_audit_requires_expected_sha_pinned_actions(
    step_index: int, action: str, ref: str
) -> None:
    workflow = _workflow()
    step = workflow["jobs"]["javascript_sdk"]["steps"][step_index]
    action = action or step["uses"].split("@")[0]
    step["uses"] = f"{action}@{ref}"
    with pytest.raises(AssertionError, match="fullmatch"):
        _assert_pr_audit_topology(workflow)


def test_pr_audit_accepts_action_sha_updates() -> None:
    workflow = _workflow()
    for step in workflow["jobs"]["javascript_sdk"]["steps"][:2]:
        step["uses"] = step["uses"].split("@")[0] + "@" + "a" * 40
    _assert_pr_audit_topology(workflow)


@pytest.mark.parametrize("directory", AUDIT_DIRECTORIES)
@pytest.mark.parametrize(
    "filename",
    [".npmrc", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "package-lock.json"],
)
def test_pr_audit_requires_unambiguous_lockfile(
    tmp_path: Path, directory: str, filename: str
) -> None:
    for package in AUDIT_DIRECTORIES:
        (tmp_path / package).mkdir(parents=True)
        (tmp_path / package / "package-lock.json").touch()

    path = tmp_path / directory / filename
    if filename == "package-lock.json":
        path.unlink()
    else:
        path.touch()

    with pytest.raises(AssertionError, match=re.escape(filename)):
        _assert_pr_audit_inputs(tmp_path)


def test_workflow_release_job_carries_the_required_commands() -> None:
    jobs = _workflow()["jobs"]
    workflow = _commands(jobs["workflow_release"])
    assert any(
        step.get("uses", "").startswith("actions/setup-go@")
        for step in jobs["workflow_release"]["steps"]
    )
    for command in ("actionlint", "check-action-pins.sh", "tests/ci/"):
        assert command in workflow
    assert re.search(
        r"go run github\.com/rhysd/actionlint/cmd/actionlint@[0-9a-f]{40}",
        workflow,
    )


def test_every_third_party_action_in_every_workflow_uses_a_full_sha() -> None:
    full_sha = re.compile(r"^[0-9a-f]{40}$")
    action = re.compile(
        r"^\s*-?\s*uses:\s*([A-Za-z0-9_.-]+/[^@\s]+)@([^\s#]+)",
        re.MULTILINE,
    )
    refs: list[tuple[str, str, str]] = []
    for workflow in sorted((*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml"))):
        for name, ref in action.findall(workflow.read_text(encoding="utf-8")):
            refs.append((workflow.name, name, ref))

    assert refs
    assert all(full_sha.fullmatch(ref) for _workflow_name, _action, ref in refs), refs


def test_every_external_github_release_download_is_digest_verified_before_use() -> None:
    observed: set[tuple[str, str, str]] = set()

    for workflow in sorted((*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml"))):
        data = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for job_name, job in data.get("jobs", {}).items():
            for step in job.get("steps", []):
                run = step.get("run", "")
                downloads = GITHUB_RELEASE_DOWNLOAD.findall(run)
                if not downloads:
                    continue

                assert len(downloads) == 1, (workflow.name, job_name, step.get("name"))
                env = step.get("env", {})
                digest_names = {
                    name
                    for name, value in env.items()
                    if name.endswith("_SHA256") and re.fullmatch(r"[0-9a-f]{64}", value)
                }
                assert digest_names, (workflow.name, job_name, step.get("name"))

                lines = run.splitlines()
                fetch_index = next(
                    index for index, line in enumerate(lines) if FETCH_COMMAND.search(line)
                )
                output_match = FETCH_OUTPUT.search(
                    lines[fetch_index]
                ) or FETCH_OUTPUT_EQUALS.search(lines[fetch_index])
                assert output_match is not None, (workflow.name, job_name, step.get("name"))
                output_path = output_match.group("path").strip("\"'")

                checksum_index = next(
                    index
                    for index, line in enumerate(lines[fetch_index + 1 :], start=fetch_index + 1)
                    if CHECKSUM_COMMAND.search(line)
                )
                consumers = [
                    index
                    for index, line in enumerate(lines[fetch_index + 1 :], start=fetch_index + 1)
                    if ARCHIVE_CONSUMER.search(line)
                ]
                assert not consumers or checksum_index < min(consumers), (
                    workflow.name,
                    job_name,
                    step.get("name"),
                )
                checksum_line = lines[checksum_index]
                assert output_path in checksum_line
                assert any(
                    f"${name}" in checksum_line or f"${{{name}}}" in checksum_line
                    for name in digest_names
                )
                observed.add((workflow.name, job_name, step.get("name", "")))

    assert observed == {
        ("risk-selected-ci.yml", "trust_baseline", "Install gitleaks"),
        ("secret-scan.yml", "gitleaks", "Install gitleaks"),
    }


@pytest.mark.parametrize(
    ("workflow_run", "expected_error"),
    [
        (
            'url="https://github.com/example/tool/releases/download/v1/tool.tar.gz"\n'
            'curl -sSfL "$url" -o /tmp/tool.tar.gz\n'
            "tar -xzf /tmp/tool.tar.gz -C /tmp\n",
            "no literal 64-character *_SHA256 declaration",
        ),
        (
            'url="https://github.com/example/tool/releases/download/v1/tool.tar.gz"\n'
            'curl -sSfL "$url" -o /tmp/tool.tar.gz\n'
            "tar -xzf /tmp/tool.tar.gz -C /tmp\n"
            "printf '%s  %s\\n' \"$TOOL_SHA256\" /tmp/tool.tar.gz | sha256sum --check -\n",
            "digest check occurs after archive use",
        ),
    ],
)
def test_action_pin_checker_rejects_unverified_release_fetches(
    tmp_path: Path,
    workflow_run: str,
    expected_error: str,
) -> None:
    script_dir = tmp_path / "scripts"
    workflow_dir = tmp_path / ".github" / "workflows"
    script_dir.mkdir()
    workflow_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "check-action-pins.sh", script_dir)
    digest_env = (
        "        env:\n"
        "          TOOL_SHA256: "
        '"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"\n'
        if "TOOL_SHA256" in workflow_run
        else ""
    )
    indented_run = "\n".join(f"          {line}" for line in workflow_run.splitlines())
    (workflow_dir / "unsafe.yml").write_text(
        "name: Unsafe external fetch fixture\n"
        "on: workflow_dispatch\n"
        "jobs:\n"
        "  fetch:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Download tool\n"
        f"{digest_env}"
        "        run: |\n"
        f"{indented_run}\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(script_dir / "check-action-pins.sh")],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert expected_error in result.stderr


def test_packaging_job_installs_the_backend_used_by_no_isolation_checks() -> None:
    commands = _commands(_workflow()["jobs"]["packaging_dependencies"])

    assert '"setuptools>=64"' in commands
    assert "scripts/check-dist-contents.py" in commands


def test_release_check_jobs_fetch_the_comparison_history() -> None:
    jobs = _workflow()["jobs"]

    for name, job in jobs.items():
        if "scripts/release_check/release_check.py" not in _commands(job):
            continue
        checkout = next(
            step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout.get("with", {}).get("fetch-depth") == "0", name


def test_python_proxy_job_uses_current_partitions_not_legacy_trees() -> None:
    commands = _commands(_workflow()["jobs"]["python_proxy"])

    assert "tokenpak/tests/ tests/proxy/" not in commands
    assert "tests/_internal/" not in commands
    for path in (
        "tokenpak/tests/test_custom_providers.py",
        "tokenpak/tests/test_proxy_config.py",
        "tests/proxy/",
        "tests/config/",
        "tests/services/",
    ):
        assert path in commands


def test_full_and_long_running_python_jobs_partition_all_applicable_tests() -> None:
    jobs = _workflow()["jobs"]
    full_python = _commands(jobs["full_python"])
    long_running = _commands(jobs["integration_chaos"])

    assert "not integration and not chaos and not slow and not needs_fast_host" in full_python
    assert "tests/" in long_running
    assert "(integration or chaos or slow) and not needs_fast_host" in long_running
    assert "tests/integrations/" not in long_running
    assert "tests/chaos/" not in long_running


def test_release_umbrella_quarantines_only_runner_sensitive_timing() -> None:
    source = MAKEFILE.read_text(encoding="utf-8")
    recipe = source.split("test-release-applicable:", 1)[1].split("\n\n", 1)[0]
    release_rule = next(line for line in source.splitlines() if line.startswith("release-check:"))

    assert "RELEASE_APPLICABLE_MARKERS := not needs_fast_host" in source
    assert 'tests/ -m "$(RELEASE_APPLICABLE_MARKERS)"' in recipe
    for retained_partition in ("integration", "chaos", "slow"):
        assert f"not {retained_partition}" not in recipe
    assert "test-release-applicable" in release_rule
    assert " format-check test " not in release_rule


# ── Benchmark and trust-conformance gates ────────────────────────────────────
#
# The pins below hold each gate's job through its checked step, so a context
# change (a mask, a skip, an override, an earlier step) fails a test. The step
# runs below execute the checked `run` bodies as GitHub does: a step without a
# `shell` key runs as `bash -e {0}`, with workflow, job and step `env` merged.

BENCHMARKS_WORKFLOW = WORKFLOWS / "benchmarks.yml"
SHA_PIN = r"@[0-9a-f]{40}"
COMPILE_STEP = "Run compile benchmarks"
REGRESSION_STEP = "Regression detection vs baseline"
TRUST_STEP = "Trust conformance"
COMPILE_RUN = """set -o pipefail
pytest tests/benchmarks/ \\
  -v \\
  --benchmark-json=benchmark.json \\
  --benchmark-min-rounds=50 \\
  --benchmark-sort=mean \\
  --tb=short \\
  2>&1 | tee benchmark_output.txt
"""
REGRESSION_RUN = """set -o pipefail
if [ -f "baseline/benchmark.json" ]; then
  echo "Comparing against baseline..."
  # The comparison runs only with a baseline that pytest-benchmark
  # reads as intended: a JSON object with a machine_info object and
  # a non-empty benchmarks list, each benchmark an object with a
  # unique UTF-8 fullname without control characters and stats that
  # hold only the keys pytest-benchmark writes, each of its type:
  # timings that are finite numbers of 0 or more (mean above 0),
  # whole counts (rounds and iterations 1 or more), outliers as
  # "<count>;<count>" and data as a list of timings. pytest-benchmark
  # copies every stats key into its report, so any other key or
  # value stops here.
  checked=0
  python - baseline/benchmark.json <<'PY' || checked=$?
import json
import math
import re
import sys
import unicodedata

TIMINGS = ("min", "max", "mean", "stddev", "median", "iqr")
OPTIONAL_TIMINGS = ("q1", "q3", "ld15iqr", "hd15iqr", "ops", "total")
COUNTS = {"rounds": 1, "iterations": 1, "iqr_outliers": 0, "stddev_outliers": 0}
REQUIRED = {*TIMINGS, "rounds", "iterations", "outliers"}
KEYS = {*TIMINGS, *OPTIONAL_TIMINGS, *COUNTS, "outliers", "data"}


def number(value, whole=False):
    kinds = int if whole else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def timing(value):
    return number(value) and value >= 0


def problem(path):
    # A file that cannot be opened or read is not caught here: the
    # check then exits 1 and the step reports that it could not run.
    with open(path, "rb") as handle:
        raw = handle.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as error:  # UnicodeDecodeError is a ValueError
        return f"it is not UTF-8 JSON ({error})"
    if not isinstance(data, dict) or not isinstance(data.get("machine_info"), dict):
        return "it has no machine_info object"
    benchmarks = data.get("benchmarks")
    if not isinstance(benchmarks, list) or not benchmarks:
        return "it has no benchmarks"
    names = set()
    for index, bench in enumerate(benchmarks):
        name = bench.get("fullname") if isinstance(bench, dict) else None
        if not isinstance(name, str) or not name:
            return f"benchmark {index} has no fullname"
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            return f"benchmark {index} has a fullname that is not UTF-8 text"
        if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in name):
            return f"benchmark {index} has a fullname with a control character"
        if name in names:
            return f"{name} appears twice"
        names.add(name)
        stats = bench.get("stats")
        if not isinstance(stats, dict):
            return f"{name} has no stats"
        if set(stats) - KEYS:
            return f"{name} stats has keys pytest-benchmark does not write: {sorted(set(stats) - KEYS)!a}"
        if REQUIRED - set(stats):
            return f"{name} stats lacks {sorted(REQUIRED - set(stats))}"
        for key in (*TIMINGS, *OPTIONAL_TIMINGS):
            if key in stats and not timing(stats[key]):
                return f"{name} stats.{key} is not a finite number of 0 or more"
        if stats["mean"] <= 0:
            return f"{name} stats.mean is not above 0"
        for key, least in COUNTS.items():
            if key in stats and (not number(stats[key], whole=True) or stats[key] < least):
                return f"{name} stats.{key} is not a whole number of {least} or more"
        outliers = stats["outliers"]
        if not isinstance(outliers, str) or not re.fullmatch(r"[0-9]+;[0-9]+", outliers, re.ASCII):
            return f"{name} stats.outliers is not <count>;<count>"
        if "data" in stats and not (
            isinstance(stats["data"], list) and all(timing(value) for value in stats["data"])
        ):
            return f"{name} stats.data is not a list of finite numbers of 0 or more"
    return None


reason = problem(sys.argv[1])
if reason:
    print(f"::error::Could not load baseline/benchmark.json: {reason}, so no regression comparison ran")
    sys.exit(3)
PY
  # Exit 3 is a refused baseline, already reported; any other
  # failure (an uncaught exception exits 1) means the check broke.
  if [ "$checked" -ne 0 ]; then
    [ "$checked" -eq 3 ] || echo "::error::Could not check baseline/benchmark.json (exit $checked), so no regression comparison ran"
    exit 1
  fi
  if ! : > regression_output.txt; then
    echo "::error::Could not write regression_output.txt, so no regression comparison ran"
    exit 1
  fi
  status=0
  pytest tests/benchmarks/ \\
    --benchmark-json=benchmark.json \\
    --benchmark-compare=baseline/benchmark.json \\
    --benchmark-compare-fail=mean:5% \\
    --color=no --no-header -q 2>&1 | tee regression_output.txt | tail -20 || status=$?
  if [ "$status" -ne 0 ]; then
    echo "::group::Full output of the comparison run"
    cat regression_output.txt
    echo "::endgroup::"
    # pytest exits 1 for a regression and for a failed test, so each
    # message comes from what pytest and pytest-benchmark printed.
    reported=0
    if grep -q -e 'requires valid --benchmark-compare' regression_output.txt; then
      sed -n -e '/Failed to load/p' regression_output.txt
      echo "::error::Could not load baseline/benchmark.json, so no regression comparison ran (exit $status)"
      reported=1
    fi
    if grep -q -e 'Performance has regressed:' regression_output.txt; then
      sed -n -e '/Performance has regressed:/,/^---/p' regression_output.txt
      echo "::error::Regression detected vs baseline (>5% mean latency increase)"
      reported=1
    fi
    if grep -q -E '^(FAILED|ERROR) ' regression_output.txt; then
      echo "::error::Benchmark tests failed during the baseline comparison (exit $status)"
      reported=1
    fi
    if [ "$reported" -eq 0 ]; then
      echo "::error::The baseline comparison run failed without a regression report or a failed test (exit $status); see its full output above"
    fi
    exit 1
  fi
  # pytest-benchmark compares only the benchmarks that the baseline
  # has, and says nothing about the others.
  python - baseline/benchmark.json benchmark.json <<'PY'
import json
import sys

names = []
for path in sys.argv[1:]:
    with open(path, encoding="utf-8") as handle:
        names.append([bench["fullname"] for bench in json.load(handle)["benchmarks"]])
for name in names[1]:
    if name not in names[0]:
        print(f"::notice::{name!a} has no baseline entry, so it was not compared")
PY
else
  echo "No baseline found — skipping regression comparison"
fi
"""
TRUST_RUN = """set -o pipefail
python3 -m scripts.release_gate.trust_conformance \\
  --scope public --mode enforcing --json | tee trust-conformance.json
"""
# Steps after each gate that keep running when the gate step fails.
BENCHMARK_FOLLOW_UP = (
    "Format PR comment",
    "Post comment on PR",
    "Upload benchmark results",
    "Save baseline (main branch only)",
)
TRUST_FOLLOW_UP = ("Install gitleaks", "Scan incoming commits for secrets", "Upload trust evidence")
# The changes job step whose output names the commit that the trust gate checks out.
RANGE_RUN = """set -euo pipefail
event="${{ github.event_name }}"
head="${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}"
if [[ "$event" == "pull_request" ]]; then
  # A PR base tip can advance without being present in the feature
  # head.  The merge base is the exact ancestor that owns the PR
  # delta; comparing the two tips would also pull unrelated base-side
  # commits into classification and trust scans.
  base_tip="${{ github.event.pull_request.base.sha }}"
  base="$(git merge-base "$base_tip" "$head")"
elif [[ "$event" == "push" ]]; then
  base="${{ github.event.before }}"
  if [[ -z "$base" || "$base" == "0000000000000000000000000000000000000000" ]]; then
    base="$(git rev-parse "${head}^")"
  fi
else
  # Manual dispatches must name their exact audit range.  Guessing a
  # base (or using base == head) would make the enforcing delta
  # public-safety, license, and secret scans silently inspect zero
  # incoming commits.
  base="${{ inputs.base_sha }}"
  if [[ -z "$base" || "$base" == "$head" ]]; then
    echo "manual dispatch requires base_sha to name a distinct ancestor of $head" >&2
    exit 1
  fi
  if [[ ! "$base" =~ ^[0-9a-fA-F]{40}$ ]]; then
    echo "manual dispatch base_sha must be one full commit SHA" >&2
    exit 1
  fi
fi
git cat-file -e "${base}^{commit}"
git cat-file -e "${head}^{commit}"
if ! git merge-base --is-ancestor "$base" "$head"; then
  echo "comparison base $base is not an ancestor of head $head" >&2
  exit 1
fi
echo "base=$base" >> "$GITHUB_OUTPUT"
echo "head=$head" >> "$GITHUB_OUTPUT"
"""
REGRESSION_ERROR = "::error::Regression detected vs baseline (>5% mean latency increase)"
BASELINE_ERROR = "::error::Could not load baseline/benchmark.json"
TEST_ERROR = "::error::Benchmark tests failed during the baseline comparison"
RUN_ERROR = (
    "::error::The baseline comparison run failed without a regression report or a failed test"
)
WRITE_ERROR = "::error::Could not write regression_output.txt, so no regression comparison ran"
SKIP_NOTE = "No baseline found — skipping regression comparison"
CHECK_ERROR = "::error::Could not check baseline/benchmark.json"
ALL_ERRORS = (REGRESSION_ERROR, BASELINE_ERROR, TEST_ERROR, RUN_ERROR, WRITE_ERROR, CHECK_ERROR)


def _benchmarks_workflow() -> dict:
    return yaml.load(BENCHMARKS_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _assert_action(step: dict, action: str) -> str:
    uses = step.get("uses", "")
    assert re.fullmatch(re.escape(action) + SHA_PIN, uses), f"gate job context changed: {uses}"
    return uses


def _assert_benchmark_gate_topology(workflow: dict) -> None:
    assert {key: value for key, value in workflow.items() if key != "jobs"} == {
        "name": "Performance Benchmarks",
        "on": {
            "pull_request": {"branches": ["main", "develop"]},
            "workflow_dispatch": "",
            "schedule": [{"cron": "37 7 * * *"}],
        },
        "concurrency": {"group": "benchmarks-${{ github.ref }}", "cancel-in-progress": "true"},
        "permissions": {"contents": "read", "pull-requests": "write"},
    }, "benchmark gate job context changed: workflow"

    job = workflow["jobs"]["benchmark"]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": "Compile Latency (Python 3.12)",
        "runs-on": "ubuntu-latest",
    }, "benchmark gate job context changed: job"
    steps = job["steps"]
    checked = [step.get("name") for step in steps].index(REGRESSION_STEP) + 1
    checkout = _assert_action(steps[0], "actions/checkout")
    setup = _assert_action(steps[1], "actions/setup-python")
    download = _assert_action(steps[3], "dawidd6/action-download-artifact")
    assert steps[:checked] == [
        {"uses": checkout},
        {"name": "Set up Python 3.12", "uses": setup, "with": {"python-version": "3.12"}},
        {
            "name": "Install dependencies",
            "run": 'pip install -e ".[dev]"\npip install pytest-benchmark\n',
        },
        {
            "name": "Download baseline benchmarks",
            "uses": download,
            "if": "github.event_name == 'pull_request'",
            "with": {
                "name": "benchmark-baseline",
                "branch": "${{ github.base_ref }}",
                "workflow": "benchmarks.yml",
                "if_no_artifact_found": "warn",
                "path": "baseline/",
            },
            "continue-on-error": "true",
        },
        {"name": COMPILE_STEP, "id": "compile", "run": COMPILE_RUN},
        {
            "name": "Check latency thresholds",
            "id": "thresholds",
            "if": "${{ !cancelled() && steps.compile.outcome != 'skipped' }}",
            "run": "python scripts/check_benchmark_thresholds.py benchmark.json\n"
            'echo "✅ All compile-time thresholds passed"\n',
        },
        {
            "name": "Generate benchmark report",
            "id": "report",
            "if": "${{ !cancelled() && steps.thresholds.outcome == 'success' }}",
            "run": "python scripts/generate_benchmarks_report.py\n"
            "test -f docs/BENCHMARKS.md\n"
            "test -f artifacts/benchmark-summary.json\n",
        },
        {
            "name": REGRESSION_STEP,
            "if": "${{ !cancelled() && github.event_name == 'pull_request'"
            " && steps.report.outcome == 'success' }}",
            "run": REGRESSION_RUN,
        },
    ], "benchmark gate job context changed: steps"
    # After a failed gate step the PR comment, the uploads and the main-branch baseline
    # run in the same cases as when its failure was masked.
    names = [step.get("name") for step in steps]
    assert [name for name in names[checked:] if name in BENCHMARK_FOLLOW_UP] == list(
        BENCHMARK_FOLLOW_UP
    ), "benchmark gate job context changed: later steps"
    later = {name: steps[names.index(name)] for name in BENCHMARK_FOLLOW_UP}
    comment = _assert_action(later["Post comment on PR"], "marocchino/sticky-pull-request-comment")
    upload = _assert_action(later["Upload benchmark results"], "actions/upload-artifact")
    save = _assert_action(later["Save baseline (main branch only)"], "actions/upload-artifact")
    assert later == {
        "Format PR comment": {
            "name": "Format PR comment",
            "id": "comment",
            "if": "${{ !cancelled() && github.event_name == 'pull_request'"
            " && steps.report.outcome == 'success' }}",
            "run": "COMPARE_FLAG=()\n"
            'if [ -f "baseline/benchmark.json" ]; then\n'
            "  COMPARE_FLAG=(--compare baseline/benchmark.json)\n"
            "fi\n"
            'python scripts/benchmark_comment.py benchmark.json "${COMPARE_FLAG[@]}"'
            " > pr_comment.md\n"
            "cat pr_comment.md\n",
        },
        "Post comment on PR": {
            "name": "Post comment on PR",
            "if": "${{ !cancelled() && github.event_name == 'pull_request'"
            " && steps.comment.outcome == 'success' }}",
            "uses": comment,
            "with": {"header": "tokenpak-benchmarks", "path": "pr_comment.md"},
        },
        "Upload benchmark results": {
            "name": "Upload benchmark results",
            "uses": upload,
            "if": "always()",
            "with": {
                "name": "benchmark-results",
                "path": "benchmark.json\n"
                "benchmark_output.txt\n"
                "artifacts/benchmark-summary.json\n"
                "docs/BENCHMARKS.md\n",
            },
        },
        "Save baseline (main branch only)": {
            "name": "Save baseline (main branch only)",
            "uses": save,
            "if": "${{ !cancelled() && (github.ref == 'refs/heads/main'"
            " || github.ref == 'refs/heads/develop') && steps.report.outcome == 'success' }}",
            "with": {"name": "benchmark-baseline", "path": "benchmark.json", "overwrite": "true"},
        },
    }, "benchmark gate job context changed: later steps"


def _assert_trust_gate_topology(workflow: dict) -> None:
    assert {key: value for key, value in workflow.items() if key != "jobs"} == (
        RISK_SELECTED_CONTEXT
    ), "trust gate job context changed: workflow"

    job = workflow["jobs"]["trust_baseline"]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": "Always-on trust baseline",
        "needs": "changes",
        "if": "${{ always() }}",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "15",
    }, "trust gate job context changed: job"
    steps = job["steps"]
    checked = [step.get("name") for step in steps].index(TRUST_STEP) + 1
    checkout = _assert_action(steps[0], "actions/checkout")
    setup = _assert_action(steps[1], "actions/setup-python")
    assert steps[:checked] == [
        {
            "name": "Checkout exact change head",
            "uses": checkout,
            "with": {"fetch-depth": "0", "ref": "${{ needs.changes.outputs.head || github.sha }}"},
        },
        {"name": "Set up Python", "uses": setup, "with": {"python-version": "3.11"}},
        {"name": "Install trust-test dependencies", "run": 'python -m pip install -e ".[dev]"'},
        {
            "name": "Structural identity, layout, and repository hygiene",
            "env": {"BRANCH_NAME": "${{ github.head_ref || github.ref_name }}"},
            "run": "python3 scripts/ci/trust_baseline.py \\\n"
            '  --base "${{ needs.changes.outputs.base }}" \\\n'
            '  --head "${{ needs.changes.outputs.head }}" \\\n'
            '  --branch "$BRANCH_NAME"\n',
        },
        {
            "name": "Always-on release trust gates",
            "run": "python3 scripts/release_check/release_check.py",
        },
        {
            "name": "Enforcing changed-file public-safety scan",
            "run": "python3 scripts/release_gate/public_safety_scan.py \\\n"
            "  --paths-from changed-files.txt \\\n"
            "  --root . \\\n"
            "  --profile release \\\n"
            "  --annotation error\n",
        },
        {
            "name": "Full-tree public baseline scan",
            "run": "python3 scripts/release_gate/public_safety_scan.py \\\n"
            "  --git-tracked . \\\n"
            "  --profile baseline \\\n"
            "  --annotation warning \\\n"
            "  --recommended\n",
        },
        {
            "name": "License declaration policy",
            "run": "python3 scripts/release_gate/license_policy_scan.py \\\n"
            "  --paths-from changed-files.txt \\\n"
            "  --root . \\\n"
            "  --ledger decisions/ledger/license.md \\\n"
            "  --annotation error\n",
        },
        {"name": TRUST_STEP, "id": "trust_conformance", "run": TRUST_RUN},
    ], "trust gate job context changed: steps"
    # A failed trust conformance run still gets the secret scan and the evidence upload.
    names = [step.get("name") for step in steps]
    assert names[checked : checked + len(TRUST_FOLLOW_UP)] == list(TRUST_FOLLOW_UP), (
        "trust gate job context changed: later steps"
    )
    install, scan, evidence = steps[checked : checked + len(TRUST_FOLLOW_UP)]
    assert install == {
        "name": "Install gitleaks",
        "id": "install_gitleaks",
        "if": "${{ !cancelled() && steps.trust_conformance.outcome != 'skipped' }}",
        "env": {
            "GITLEAKS_VERSION": "8.18.4",
            "GITLEAKS_SHA256": "ba6dbb656933921c775ee5a2d1c13a91046e7952e9d919f9bac4cec61d628e7d",
        },
        "run": "set -euo pipefail\n"
        'url="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}'
        '/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"\n'
        'curl -sSfL "$url" -o /tmp/gitleaks.tar.gz\n'
        "printf '%s  %s\\n' \"$GITLEAKS_SHA256\" /tmp/gitleaks.tar.gz | sha256sum --check -\n"
        "tar -xzf /tmp/gitleaks.tar.gz -C /tmp gitleaks\n"
        "sudo install /tmp/gitleaks /usr/local/bin/gitleaks\n"
        "gitleaks version\n",
    }, "trust gate job context changed: later steps"
    assert scan == {
        "name": "Scan incoming commits for secrets",
        "if": "${{ !cancelled() && steps.trust_conformance.outcome != 'skipped'"
        " && steps.install_gitleaks.outcome == 'success' }}",
        "run": "gitleaks detect \\\n"
        "  --source . \\\n"
        '  --log-opts="${{ needs.changes.outputs.base }}..${{ needs.changes.outputs.head }}" \\\n'
        "  --redact --no-banner --exit-code 1 \\\n"
        "  --report-format sarif --report-path gitleaks-report.sarif\n",
    }, "trust gate job context changed: later steps"
    assert evidence == {
        "name": "Upload trust evidence",
        "if": "always()",
        "uses": _assert_action(evidence, "actions/upload-artifact"),
        "with": {
            "name": "risk-selected-trust-baseline",
            "path": "trust-baseline.json\ntrust-conformance.json\ngitleaks-report.sarif\n",
            "if-no-files-found": "warn",
            "retention-days": "30",
        },
    }, "trust gate job context changed: later steps"

    # The commit that the gate checks out: the changes job's head output, from its range step.
    changes = workflow["jobs"]["changes"]
    assert changes["outputs"]["base"] == "${{ steps.range.outputs.base }}", (
        "trust gate job context changed: base output"
    )
    assert changes["outputs"]["head"] == "${{ steps.range.outputs.head }}", (
        "trust gate job context changed: head output"
    )
    assert {key: value for key, value in changes.items() if key not in ("steps", "outputs")} == {
        "name": "Changed-surface classifier",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "10",
    }, "trust gate job context changed: changes job"
    head = "${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}"
    assert changes["steps"][:3] == [
        {
            "name": "Checkout exact change head",
            "uses": _assert_action(changes["steps"][0], "actions/checkout"),
            "with": {"fetch-depth": "0", "ref": head},
        },
        {
            "name": "Set up Python",
            "uses": _assert_action(changes["steps"][1], "actions/setup-python"),
            "with": {"python-version": "3.11"},
        },
        {
            "name": "Resolve exact comparison range",
            "id": "range",
            "shell": "bash",
            "run": RANGE_RUN,
        },
    ], "trust gate job context changed: changes job steps"


def test_benchmark_and_trust_gate_topology() -> None:
    _assert_benchmark_gate_topology(_benchmarks_workflow())
    _assert_trust_gate_topology(_workflow())


def _gate_target(workflow: dict, gate: str, level: str) -> dict:
    job = workflow["jobs"]["benchmark" if gate == "benchmark" else "trust_baseline"]
    steps = job["steps"]
    named = {step.get("name"): step for step in steps}
    targets = {
        "workflow": lambda: workflow,
        "job": lambda: job,
        "compile": lambda: named[COMPILE_STEP],
        "regression": lambda: named[REGRESSION_STEP],
        "trust": lambda: named[TRUST_STEP],
        "install": lambda: steps[2],
        "checkout-inputs": lambda: steps[0].setdefault("with", {}),
        "setup-inputs": lambda: steps[1]["with"],
        "download-inputs": lambda: named["Download baseline benchmarks"]["with"],
    }
    return targets[level]()


def _replaced(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


GATE_CONTEXT_OVERRIDES = [
    # Workflow and job context of each gate.
    ("benchmark", "workflow", "env", {"PYTEST_ADDOPTS": "--deselect tests/benchmarks"}),
    ("benchmark", "workflow", "defaults", {"run": {"shell": "bash {0}"}}),
    ("benchmark", "workflow", "on", {"push": {"branches": ["main"]}}),
    ("benchmark", "job", "env", {"PYTEST_ADDOPTS": "-k nothing"}),
    ("benchmark", "job", "defaults", {"run": {"working-directory": "docs"}}),
    ("benchmark", "job", "continue-on-error", "true"),
    ("benchmark", "job", "if", "false"),
    ("benchmark", "job", "runs-on", "windows-latest"),
    ("benchmark", "job", "container", {"image": "python:3.12", "env": {"PYTEST_ADDOPTS": "-x"}}),
    ("benchmark", "job", "concurrency", {"group": "bench", "cancel-in-progress": "true"}),
    ("benchmark", "job", "strategy", {"matrix": {"python": ["3.12"]}}),
    ("trust", "workflow", "env", {"PYTHONPATH": "/tmp/stub"}),
    ("trust", "workflow", "defaults", {"run": {"shell": "bash {0}"}}),
    ("trust", "workflow", "on", {"push": {"branches": ["main"]}}),
    ("trust", "job", "env", {"PYTHONPATH": "/tmp/stub"}),
    ("trust", "job", "defaults", {"run": {"working-directory": "docs"}}),
    ("trust", "job", "continue-on-error", "true"),
    ("trust", "job", "if", "false"),
    ("trust", "job", "runs-on", "windows-latest"),
    ("trust", "job", "container", {"image": "python:3.11"}),
    ("trust", "job", "concurrency", {"group": "trust", "cancel-in-progress": "true"}),
    ("trust", "job", "strategy", {"matrix": {"python": ["3.11"]}}),
    # Step context of each checked step.
    ("benchmark", "compile", "continue-on-error", "true"),
    ("benchmark", "compile", "if", "false"),
    ("benchmark", "compile", "shell", "bash {0}"),
    ("benchmark", "compile", "env", {"PYTEST_ADDOPTS": "--deselect tests/benchmarks"}),
    ("benchmark", "compile", "working-directory", "docs"),
    ("benchmark", "regression", "continue-on-error", "true"),
    ("benchmark", "regression", "if", "false"),
    ("benchmark", "regression", "shell", "bash {0}"),
    ("benchmark", "regression", "env", {"PYTEST_ADDOPTS": "--benchmark-disable"}),
    ("benchmark", "regression", "working-directory", "docs"),
    ("trust", "trust", "continue-on-error", "true"),
    ("trust", "trust", "if", "false"),
    ("trust", "trust", "shell", "bash {0}"),
    ("trust", "trust", "env", {"PYTHONPATH": "/tmp/stub"}),
    ("trust", "trust", "working-directory", "docs"),
    # Earlier steps and action inputs.
    ("benchmark", "install", "run", 'echo "PYTEST_ADDOPTS=-k nothing" >> "$GITHUB_ENV"'),
    ("benchmark", "install", "run", 'echo "/tmp/bin" >> "$GITHUB_PATH"'),
    ("benchmark", "checkout-inputs", "ref", "main"),
    ("benchmark", "setup-inputs", "python-version", "3.10"),
    ("benchmark", "download-inputs", "path", "elsewhere/"),
    ("trust", "install", "run", 'echo "PYTHONPATH=/tmp/stub" >> "$GITHUB_ENV"'),
    ("trust", "install", "run", 'echo "/tmp/bin" >> "$GITHUB_PATH"'),
    ("trust", "checkout-inputs", "ref", "main"),
    ("trust", "setup-inputs", "python-version", "3.10"),
    # Other keys of the workflow, the jobs and the checked steps.
    ("benchmark", "workflow", "permissions", {"contents": "write"}),
    ("trust", "workflow", "permissions", {"contents": "write"}),
    ("benchmark", "job", "timeout-minutes", "1"),
    ("trust", "job", "timeout-minutes", "1"),
    ("benchmark", "job", "environment", "other"),
    ("trust", "job", "needs", ["other"]),
    ("trust", "job", "services", {"stub": {"image": "python:3.11"}}),
    ("benchmark", "compile", "timeout-minutes", "1"),
    ("benchmark", "regression", "timeout-minutes", "1"),
    ("trust", "trust", "timeout-minutes", "1"),
    ("trust", "trust", "id", "trust"),
]


@pytest.mark.parametrize(("gate", "level", "key", "value"), GATE_CONTEXT_OVERRIDES)
def test_gate_topology_rejects_context_overrides(
    gate: str, level: str, key: str, value: object
) -> None:
    workflow = _benchmarks_workflow() if gate == "benchmark" else _workflow()
    _gate_target(workflow, gate, level)[key] = value
    check = _assert_benchmark_gate_topology if gate == "benchmark" else _assert_trust_gate_topology

    with pytest.raises(AssertionError, match="gate job context changed"):
        check(workflow)


GATE_RUN_MUTATIONS = [
    pytest.param("benchmark", "compile", "set -o pipefail\n", "", id="compile-no-pipefail"),
    pytest.param(
        "benchmark",
        "compile",
        "set -o pipefail\n",
        "set -o pipefail\nset +o pipefail\n",
        id="compile-pipefail-off",
    ),
    pytest.param(
        "benchmark",
        "compile",
        "tee benchmark_output.txt\n",
        "tee benchmark_output.txt || true\n",
        id="compile-or-true",
    ),
    pytest.param(
        "benchmark",
        "compile",
        "tee benchmark_output.txt\n",
        "tee benchmark_output.txt\nexit 0\n",
        id="compile-exit-zero",
    ),
    pytest.param("benchmark", "compile", "  -v \\\n", "  -v -k nothing \\\n", id="compile-k"),
    pytest.param(
        "benchmark",
        "compile",
        "  -v \\\n",
        "  -v --deselect tests/benchmarks \\\n",
        id="compile-deselect",
    ),
    pytest.param(
        "benchmark",
        "compile",
        "pytest tests/benchmarks/",
        "pytest tests/benchmarks/ --ignore=x",
        id="compile-ignore",
    ),
    pytest.param("benchmark", "regression", "set -o pipefail\n", "", id="regression-no-pipefail"),
    pytest.param("benchmark", "regression", "|| status=$?", "|| true", id="regression-or-true"),
    pytest.param(
        "benchmark",
        "regression",
        "    exit 1\n  fi\n  # pytest-benchmark compares",
        "    exit 0\n  fi\n  # pytest-benchmark compares",
        id="regression-exit-zero",
    ),
    pytest.param("benchmark", "regression", "mean:5%", "mean:10%", id="regression-threshold"),
    pytest.param(
        "benchmark",
        "regression",
        "--benchmark-compare-fail=mean:5% \\\n",
        "",
        id="regression-no-compare-fail",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    -k nothing --color=no",
        id="regression-k",
    ),
    pytest.param("benchmark", "compile", "  -v \\\n", "  -v -m nothing \\\n", id="compile-m"),
    pytest.param(
        "benchmark",
        "compile",
        "  -v \\\n",
        "  -v --benchmark-disable \\\n",
        id="compile-benchmark-disable",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    --deselect tests/benchmarks --color=no",
        id="regression-deselect",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    --ignore=tests/benchmarks --color=no",
        id="regression-ignore",
    ),
    pytest.param(
        "benchmark", "regression", "    --color=no", "    -m nothing --color=no", id="regression-m"
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    --benchmark-disable --color=no",
        id="regression-benchmark-disable",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    --benchmark-skip --color=no",
        id="regression-benchmark-skip",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    -p no:benchmark --color=no",
        id="regression-no-plugin",
    ),
    pytest.param("benchmark", "regression", "    --color=no", "    ", id="regression-color"),
    pytest.param(
        "benchmark",
        "regression",
        'if [ "$checked" -ne 0 ]; then',
        "if false; then",
        id="regression-ignores-baseline-check",
    ),
    pytest.param(
        "benchmark",
        "compile",
        "pytest tests/benchmarks/ \\\n",
        "pytest tests/benchmarks/test_compile_probe.py \\\n",
        id="compile-narrowed-path",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "pytest tests/benchmarks/ \\\n",
        "pytest tests/benchmarks/test_compile_probe.py \\\n",
        id="regression-narrowed-path",
    ),
    pytest.param(
        "benchmark",
        "regression",
        '[ -f "baseline/benchmark.json" ]',
        '[ -f "baseline/other.json" ]',
        id="regression-baseline-path",
    ),
    pytest.param("benchmark", "regression", "mean:5%", "min:5%", id="regression-min-field"),
    pytest.param(
        "benchmark",
        "regression",
        "    --color=no",
        "    --collect-only --color=no",
        id="regression-collect-only",
    ),
    pytest.param("trust", "trust", "--scope public", "--scope staging", id="trust-scope"),
    pytest.param("trust", "trust", "set -o pipefail\n", "", id="trust-no-pipefail"),
    pytest.param(
        "trust",
        "trust",
        "tee trust-conformance.json\n",
        "tee trust-conformance.json; exit 0\n",
        id="trust-exit-zero",
    ),
    pytest.param("trust", "trust", "--mode enforcing", "--mode advisory", id="trust-advisory"),
    pytest.param(
        "trust",
        "trust",
        "tee trust-conformance.json\n",
        "tee trust-conformance.json || true\n",
        id="trust-or-true",
    ),
]


@pytest.mark.parametrize(("gate", "level", "old", "new"), GATE_RUN_MUTATIONS)
def test_gate_topology_rejects_weakened_commands(gate: str, level: str, old: str, new: str) -> None:
    workflow = _benchmarks_workflow() if gate == "benchmark" else _workflow()
    step = _gate_target(workflow, gate, level)
    step["run"] = _replaced(step["run"], old, new)
    check = _assert_benchmark_gate_topology if gate == "benchmark" else _assert_trust_gate_topology

    with pytest.raises(AssertionError, match="gate job context changed"):
        check(workflow)


@pytest.mark.parametrize(
    ("gate", "mutate"),
    [
        ("benchmark", lambda steps: steps.insert(4, {"uses": "actions/cache@" + "0" * 40})),
        ("benchmark", lambda steps: steps.pop(4)),
        ("benchmark", lambda steps: steps.insert(7, steps.pop(4))),
        ("trust", lambda steps: steps.insert(7, {"name": "Stub", "run": "true"})),
        ("trust", lambda steps: steps.pop(7)),
        ("trust", lambda steps: steps.insert(7, {"uses": "actions/cache@" + "0" * 40})),
    ],
    ids=[
        "benchmark-added-action",
        "benchmark-dropped",
        "benchmark-moved",
        "trust-added",
        "trust-dropped",
        "trust-added-action",
    ],
)
def test_gate_topology_rejects_added_moved_or_dropped_steps(gate: str, mutate) -> None:
    workflow = _benchmarks_workflow() if gate == "benchmark" else _workflow()
    mutate(workflow["jobs"]["benchmark" if gate == "benchmark" else "trust_baseline"]["steps"])
    check = _assert_benchmark_gate_topology if gate == "benchmark" else _assert_trust_gate_topology

    with pytest.raises(AssertionError, match="gate job context changed"):
        check(workflow)


def _named_step(workflow: dict, job: str, name: str) -> dict:
    return next(step for step in workflow["jobs"][job]["steps"] if step.get("name") == name)


def _set_key(workflow: dict, job: str, name: str, key: str, value: str | None) -> None:
    step = _named_step(workflow, job, name)
    if value is None:
        del step[key]
    else:
        step[key] = value


def _move_step(workflow: dict, job: str, name: str, before: str) -> None:
    steps = workflow["jobs"][job]["steps"]
    step = steps.pop(steps.index(_named_step(workflow, job, name)))
    steps.insert(steps.index(_named_step(workflow, job, before)), step)


BASE_COMMENT_IF = "github.event_name == 'pull_request'"


@pytest.mark.parametrize(
    ("gate", "mutate"),
    [
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Format PR comment", "if", BASE_COMMENT_IF),
            id="comment-skipped-after-a-failure",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Post comment on PR", "if", BASE_COMMENT_IF),
            id="post-skipped-after-a-failure",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Format PR comment", "id", None),
            id="comment-id-dropped",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Generate benchmark report", "id", None),
            id="report-id-dropped",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Upload benchmark results", "if", "success()"),
            id="upload-skipped-after-a-failure",
        ),
        pytest.param(
            "benchmark",
            lambda w: _move_step(w, "benchmark", "Format PR comment", REGRESSION_STEP),
            id="comment-moved-before-the-gate",
        ),
        pytest.param(
            "benchmark",
            lambda w: w["jobs"]["benchmark"]["steps"].remove(
                _named_step(w, "benchmark", "Post comment on PR")
            ),
            id="post-dropped",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", "Install gitleaks", "if", None),
            id="gitleaks-install-skipped-after-a-failure",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(
                w, "trust_baseline", "Scan incoming commits for secrets", "if", None
            ),
            id="gitleaks-scan-skipped-after-a-failure",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(
                w, "trust_baseline", "Scan incoming commits for secrets", "if", "${{ always() }}"
            ),
            id="gitleaks-scan-after-a-failed-install",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", "Install gitleaks", "id", None),
            id="gitleaks-install-id-dropped",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", "Upload trust evidence", "if", "success()"),
            id="evidence-skipped-after-a-failure",
        ),
        pytest.param(
            "trust",
            lambda w: _move_step(w, "trust_baseline", "Install gitleaks", TRUST_STEP),
            id="gitleaks-moved-before-the-gate",
        ),
        pytest.param(
            "trust",
            lambda w: w["jobs"]["changes"]["outputs"].update(
                head="${{ steps.range.outputs.base }}"
            ),
            id="head-output-names-the-base",
        ),
        pytest.param(
            "trust",
            lambda w: w["jobs"]["changes"]["outputs"].update(
                base="${{ steps.range.outputs.head }}"
            ),
            id="base-output-names-the-head",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Check latency thresholds", "if", None),
            id="thresholds-skipped-after-a-failed-compile",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Generate benchmark report", "if", None),
            id="report-skipped-after-a-failed-compile",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", REGRESSION_STEP, "if", BASE_COMMENT_IF),
            id="comparison-skipped-after-a-failed-compile",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(
                w,
                "benchmark",
                "Save baseline (main branch only)",
                "if",
                "github.ref == 'refs/heads/main' || github.ref == 'refs/heads/develop'",
            ),
            id="baseline-save-skipped-after-a-failed-compile",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", COMPILE_STEP, "id", None),
            id="compile-id-dropped",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(
                w,
                "changes",
                "Resolve exact comparison range",
                "run",
                RANGE_RUN.replace('echo "head=$head"', 'echo "head=$base"'),
            ),
            id="range-head-is-the-base",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(
                w,
                "changes",
                "Checkout exact change head",
                "with",
                {"fetch-depth": "0", "ref": "${{ github.event.pull_request.base.sha }}"},
            ),
            id="changes-checks-out-the-base",
        ),
        pytest.param(
            "trust",
            lambda w: w["jobs"]["changes"]["steps"].insert(
                2, {"name": "Stub", "run": 'echo "head=0" >> "$GITHUB_OUTPUT"'}
            ),
            id="changes-step-added-before-range",
        ),
    ],
)
def test_gate_topology_pins_follow_up_steps_and_the_checked_commit(gate: str, mutate) -> None:
    workflow = _benchmarks_workflow() if gate == "benchmark" else _workflow()
    mutate(workflow)
    check = _assert_benchmark_gate_topology if gate == "benchmark" else _assert_trust_gate_topology

    with pytest.raises(AssertionError, match="gate job context changed"):
        check(workflow)


@pytest.mark.parametrize("gate", ["benchmark", "trust"])
def test_gate_topology_accepts_action_sha_updates(gate: str) -> None:
    workflow = _benchmarks_workflow() if gate == "benchmark" else _workflow()
    job = workflow["jobs"]["benchmark" if gate == "benchmark" else "trust_baseline"]
    for step in job["steps"]:
        if "uses" in step:
            step["uses"] = step["uses"].split("@")[0] + "@" + "a" * 40
    check = _assert_benchmark_gate_topology if gate == "benchmark" else _assert_trust_gate_topology
    check(workflow)


# The files from which `pytest tests/benchmarks/` can take its configuration:
# the first of these names in tests/benchmarks, tests or the root, then every
# conftest.py on the way to and under tests/benchmarks.
PYTEST_CONFIG_NAMES = (
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


def test_benchmark_runs_read_only_the_configuration_the_probes_copy() -> None:
    found = {
        f"{directory}/{name}".lstrip("./")
        for directory in ("tests/benchmarks", "tests", ".")
        for name in PYTEST_CONFIG_NAMES
        if (ROOT / directory / name).exists()
    }
    found |= {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests" / "benchmarks").rglob("conftest.py")
    }
    found |= {name for name in ("conftest.py", "tests/conftest.py") if (ROOT / name).exists()}

    assert found == {"pyproject.toml", "tests/conftest.py", "tests/benchmarks/conftest.py"}
    assert found <= set(PYTEST_CONFIGURATION)


def test_code_run_before_the_gates_does_not_write_step_environment() -> None:
    # The earlier steps of both gate jobs install the package, run scripts
    # from the repository and, in the compile step, the benchmark tests with
    # their conftest files. A write to GITHUB_ENV or GITHUB_PATH there would
    # change the environment or the commands of the checked steps. This finds
    # the names as written; a name built at run time is not found.
    files = [
        path
        for top in ("scripts", "tokenpak", "tests/benchmarks")
        for path in (ROOT / top).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    files += [ROOT / name for name in ("pyproject.toml", "tests/__init__.py", "tests/conftest.py")]
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in files
        if b"GITHUB_ENV" in path.read_bytes() or b"GITHUB_PATH" in path.read_bytes()
    ]

    assert offenders == []


# A benchmark whose timer is its own clock: each round lasts exactly
# PROBE_DURATION seconds on every runner, so a run 4, 5 or 6 percent slower
# than a baseline of 100 is exactly that.
PROBE_BENCHMARK = """import os

import pytest

if os.environ.get("PROBE_IMPORT_ERROR") == "1":
    raise ImportError("probe import error requested")

_clock = [0.0]


def _timer():
    return _clock[0]


def _work():
    _clock[0] += float(os.environ.get("PROBE_DURATION", "100"))


@pytest.mark.benchmark(timer=_timer, warmup=False)
def test_probe(benchmark):
    benchmark.pedantic(_work, rounds=5, iterations=1, warmup_rounds=0)
    assert os.environ.get("PROBE_FAIL") != "1", "probe failure requested"
"""

# The real trust gate with its checks replaced, because they need a full
# checkout: the probe check reports as many errors and warnings as asked.
TRUST_MODULE = ROOT / "scripts" / "release_gate" / "trust_conformance.py"
TRUST_MAIN_GUARD = 'if __name__ == "__main__":\n'
TRUST_PROBE_CHECKS = """import os as _probe_os


def _probe_check(root, report):
    for index in range(int(_probe_os.environ.get("PROBE_TRUST_ERRORS", "0"))):
        report.add(SEVERITY_ERROR, "probe", f"probe error {index}")
    for index in range(int(_probe_os.environ.get("PROBE_TRUST_WARNINGS", "0"))):
        report.add(SEVERITY_WARN, "probe", f"probe warning {index}")


CHECKS = (_probe_check,)


"""

# Stands in for `python` and `python3` on the runner. With
# PROBE_BASELINE_CHECK_EXIT set, the baseline check (`python -`) exits with
# that status whatever it reads: 0 lets a baseline reach pytest-benchmark as
# it would without the check, and other values stand for a broken check.
PROBE_PYTHON = """#!/bin/sh
if [ -n "$PROBE_BASELINE_CHECK_EXIT" ] && [ "$1" = - ]; then
  cat > /dev/null
  exit "$PROBE_BASELINE_CHECK_EXIT"
fi
exec "{python}" "$@"
"""

# The repository files that the benchmark pytest run reads as configuration.
PYTEST_CONFIGURATION = (
    "pyproject.toml",
    "tests/__init__.py",
    "tests/conftest.py",
    "tests/benchmarks/__init__.py",
    "tests/benchmarks/conftest.py",
)


def _write_executable(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))
    path.chmod(0o755)


def _gate_tree(root: Path) -> Path:
    """A working directory with the repository's pytest configuration and probe inputs."""
    for name in PYTEST_CONFIGURATION:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, root / name)
    (root / "tests" / "benchmarks" / "test_gate_probe.py").write_text(
        PROBE_BENCHMARK, encoding="utf-8"
    )
    package = root / "scripts" / "release_gate"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    trust = TRUST_MODULE.read_text(encoding="utf-8")
    assert trust.count(TRUST_MAIN_GUARD) == 1
    (package / "trust_conformance.py").write_text(
        trust.replace(TRUST_MAIN_GUARD, TRUST_PROBE_CHECKS + TRUST_MAIN_GUARD), encoding="utf-8"
    )
    bin_dir = root / ".probe-bin"
    bin_dir.mkdir()
    python = PROBE_PYTHON.replace("{python}", Path(sys.executable).as_posix())
    _write_executable(bin_dir / "python", python)
    _write_executable(bin_dir / "python3", python)
    _write_executable(
        bin_dir / "pytest", f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" -m pytest "$@"\n'
    )
    return root


def _probe_env(**values: str) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "CDPATH"}
        and name not in {"PY_COLORS", "FORCE_COLOR", "NO_COLOR"}
        and not name.startswith(("PYTEST_", "PROBE_", "GITHUB_"))
    }
    # What a hosted runner sets for every step.
    env.update({"CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request"})
    env.update(values)
    return env


class StepResult:
    def __init__(self, process: subprocess.CompletedProcess[str], masked: bool) -> None:
        self.returncode = process.returncode
        self.output = process.stdout
        # GitHub keeps a failed step with `continue-on-error` from failing the job.
        self.conclusion = "success" if process.returncode == 0 or masked else "failure"


def _run_gate_step(
    workflow: dict, job_name: str, step_name: str, root: Path, **values: str
) -> StepResult:
    job = workflow["jobs"][job_name]
    step = next(step for step in job["steps"] if step.get("name") == step_name)
    for scope in (workflow, job, step):
        assert "shell" not in scope and "working-directory" not in scope, scope.get("name")
        assert "defaults" not in scope, scope.get("name")
    env = _probe_env(GITHUB_WORKFLOW=workflow["name"], GITHUB_JOB=job_name, **values)
    for scope in (workflow, job, step):
        env.update(scope.get("env", {}))
    env["PATH"] = str(root / ".probe-bin") + os.pathsep + env.get("PATH", "")
    script = root / ".probe-step.sh"
    script.write_bytes(step["run"].encode("utf-8"))
    bash = shutil.which("bash")
    assert bash, "bash is required to run workflow steps"
    process = subprocess.run(
        [bash, "-e", str(script)],
        cwd=root,
        env=env,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    masked = "true" in (job.get("continue-on-error"), step.get("continue-on-error"))
    return StepResult(process, masked)


@pytest.fixture(scope="module")
def baseline_json(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    root = _gate_tree(tmp_path_factory.mktemp("baseline"))
    process = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/benchmarks/", "-q", "--benchmark-json=out.json"],
        cwd=root,
        env=_probe_env(PROBE_DURATION="100"),
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    return (root / "out.json").read_bytes()


@pytest.mark.parametrize("case", ["clean", "failed", "unwritable-output", "unwritable-json"])
def test_compile_benchmark_step_fails_the_job_on_a_failed_pytest(tmp_path: Path, case: str) -> None:
    root = _gate_tree(tmp_path)
    if case == "unwritable-output":
        (root / "benchmark_output.txt").mkdir()
    if case == "unwritable-json":
        (root / "benchmark.json").mkdir()
    result = _run_gate_step(
        _benchmarks_workflow(),
        "benchmark",
        COMPILE_STEP,
        root,
        PROBE_FAIL="1" if case == "failed" else "0",
    )

    failed_line = "FAILED tests/benchmarks/test_gate_probe.py::test_probe"
    if case == "unwritable-output":
        assert (result.returncode, result.conclusion) == (1, "failure"), result.output
        assert "tee: benchmark_output.txt" in result.output
        assert "1 passed" in result.output
        return
    saved = (root / "benchmark_output.txt").read_text(encoding="utf-8", errors="replace")
    if case == "unwritable-json":
        assert result.returncode != 0 and result.conclusion == "failure", result.output
        assert "benchmark.json" in saved
        return
    if case == "failed":
        assert (result.returncode, result.conclusion) == (1, "failure"), result.output
        assert failed_line in result.output and failed_line in saved
        assert "probe failure requested" in saved
    else:
        assert (result.returncode, result.conclusion) == (0, "success"), result.output
        assert "1 passed" in saved and failed_line not in saved
        assert (root / "benchmark.json").is_file()


@pytest.mark.parametrize(
    ("errors", "warnings", "unwritable", "returncode"),
    [(0, 0, False, 0), (2, 0, False, 1), (0, 3, False, 0), (1, 1, False, 1), (0, 0, True, 1)],
    ids=["clean", "errors", "warnings-only", "errors-and-warnings", "unwritable-report"],
)
def test_trust_conformance_step_fails_the_job_on_enforcing_errors(
    tmp_path: Path, errors: int, warnings: int, unwritable: bool, returncode: int
) -> None:
    root = _gate_tree(tmp_path)
    if unwritable:
        (root / "trust-conformance.json").mkdir()
    result = _run_gate_step(
        _workflow(),
        "trust_baseline",
        TRUST_STEP,
        root,
        PROBE_TRUST_ERRORS=str(errors),
        PROBE_TRUST_WARNINGS=str(warnings),
    )

    assert result.returncode == returncode, result.output
    assert result.conclusion == ("success" if returncode == 0 else "failure")
    if unwritable:
        assert "tee: trust-conformance.json" in result.output
        return
    report = json.loads((root / "trust-conformance.json").read_text(encoding="utf-8"))
    assert {key: report[key] for key in ("scope", "mode", "errors", "warnings")} == {
        "scope": "public",
        "mode": "enforcing",
        "errors": errors,
        "warnings": warnings,
    }
    assert [finding["severity"] for finding in report["findings"]] == ["ERROR"] * errors + [
        "WARN"
    ] * warnings
    assert '"mode": "enforcing"' in result.output


PROBE_NAME = "tests/benchmarks/test_gate_probe.py::test_probe"
NOT_COMPARED = "has no baseline entry, so it was not compared"
REGRESSED = "Field 'mean' has failed PercentageRegressionCheck: 6.000000000 > 5.000000000"
GROUP = "::group::Full output of the comparison run"


@pytest.mark.parametrize(
    ("baseline", "values", "conclusion", "expected"),
    [
        pytest.param(None, {}, "success", [SKIP_NOTE], id="missing-baseline"),
        pytest.param("valid", {"PROBE_DURATION": "104"}, "success", [], id="below-5-percent"),
        pytest.param("valid", {"PROBE_DURATION": "105"}, "success", [], id="exactly-5-percent"),
        pytest.param(
            "valid",
            {"PROBE_DURATION": "106"},
            "failure",
            ["Performance has regressed:", REGRESSED, REGRESSION_ERROR],
            id="above-5-percent",
        ),
        pytest.param(
            "valid",
            {"PROBE_DURATION": "106", "PY_COLORS": "1", "FORCE_COLOR": "1"},
            "failure",
            ["Performance has regressed:", REGRESSED, REGRESSION_ERROR],
            id="above-5-percent-color-forced",
        ),
        pytest.param(
            "renamed",
            {"PROBE_DURATION": "106"},
            "success",
            [f"::notice::'{PROBE_NAME}' has no baseline entry, so it was not compared"],
            id="benchmark-not-in-baseline",
        ),
        pytest.param(
            "valid",
            {"PROBE_EXTRA_FILE": "test_gate_probe_é.py"},
            "success",
            [
                "::notice::'tests/benchmarks/test_gate_probe_\\xe9.py::test_probe'"
                " has no baseline entry, so it was not compared"
            ],
            id="benchmark-with-non-ascii-path-not-in-baseline",
        ),
        pytest.param(
            "valid",
            {"PROBE_FAIL": "1"},
            "failure",
            ["FAILED tests/benchmarks/test_gate_probe.py::test_probe", TEST_ERROR + " (exit 1)"],
            id="pytest-error",
        ),
        pytest.param(
            "valid",
            {"PROBE_FAIL": "1", "PY_COLORS": "1", "FORCE_COLOR": "1"},
            "failure",
            ["FAILED tests/benchmarks/test_gate_probe.py::test_probe", TEST_ERROR + " (exit 1)"],
            id="pytest-error-color-forced",
        ),
        pytest.param(
            "valid",
            {"PROBE_IMPORT_ERROR": "1"},
            "failure",
            ["ERROR tests/benchmarks/test_gate_probe.py", TEST_ERROR + " (exit 2)"],
            id="collection-error",
        ),
        pytest.param(
            "valid",
            {"PROBE_DURATION": "106", "PROBE_FAIL": "1"},
            "failure",
            [REGRESSED, REGRESSION_ERROR, TEST_ERROR + " (exit 1)"],
            id="regression-and-pytest-error",
        ),
        pytest.param(
            "not-json",
            {"PROBE_BASELINE_CHECK_EXIT": "0"},
            "failure",
            [
                "Failed to load baseline",
                BASELINE_ERROR + ", so no regression comparison ran (exit 4)",
            ],
            id="baseline-load-error-in-pytest",
        ),
        pytest.param(
            "not-json",
            {"PROBE_BASELINE_CHECK_EXIT": "0", "PROBE_FAIL": "1"},
            "failure",
            [
                BASELINE_ERROR + ", so no regression comparison ran (exit 4)",
                TEST_ERROR + " (exit 4)",
            ],
            id="baseline-load-error-and-pytest-error",
        ),
        pytest.param(
            "no-machine-info",
            {"PROBE_BASELINE_CHECK_EXIT": "0"},
            "failure",
            ["INTERNALERROR", RUN_ERROR + " (exit 3)"],
            id="internal-error",
        ),
        pytest.param(
            "valid",
            {"PROBE_BASELINE_CHECK_EXIT": "1"},
            "failure",
            [CHECK_ERROR + " (exit 1), so no regression comparison ran"],
            id="baseline-check-crashed",
        ),
        pytest.param(
            "valid",
            {"PROBE_BASELINE_CHECK_EXIT": "127"},
            "failure",
            [CHECK_ERROR + " (exit 127), so no regression comparison ran"],
            id="baseline-check-not-run",
        ),
        pytest.param(
            "valid",
            {"PROBE_OUTPUT": "unwritable"},
            "failure",
            [WRITE_ERROR],
            id="unwritable-output",
        ),
        pytest.param(
            "valid",
            {"PROBE_OUTPUT": "unwritable", "PROBE_DURATION": "106"},
            "failure",
            [WRITE_ERROR],
            id="unwritable-output-with-regression",
        ),
        pytest.param(
            "valid",
            {"PROBE_OUTPUT": "unwritable-json"},
            "failure",
            [RUN_ERROR],
            id="unwritable-benchmark-json",
        ),
    ],
)
def test_regression_step_reports_each_outcome(
    tmp_path: Path,
    baseline_json: bytes,
    baseline: str | None,
    values: dict[str, str],
    conclusion: str,
    expected: list[str],
) -> None:
    root = _gate_tree(tmp_path)
    if baseline is not None:
        data = json.loads(baseline_json)
        if baseline == "renamed":
            data["benchmarks"][0]["fullname"] += "_renamed"
        if baseline == "no-machine-info":
            data = {"benchmarks": []}
        content = b"{not json" if baseline == "not-json" else json.dumps(data).encode()
        (root / "baseline").mkdir()
        (root / "baseline" / "benchmark.json").write_bytes(content)
    if "PROBE_EXTRA_FILE" in values:
        (root / "tests" / "benchmarks" / values["PROBE_EXTRA_FILE"]).write_text(
            PROBE_BENCHMARK, encoding="utf-8"
        )
    if values.get("PROBE_OUTPUT") == "unwritable":
        (root / "regression_output.txt").mkdir()
    if values.get("PROBE_OUTPUT") == "unwritable-json":
        (root / "benchmark.json").mkdir()

    result = _run_gate_step(_benchmarks_workflow(), "benchmark", REGRESSION_STEP, root, **values)

    assert result.conclusion == conclusion, result.output
    assert result.returncode == (0 if conclusion == "success" else 1), result.output
    for text in expected:
        assert text in result.output, (text, result.output)
    for text in (*ALL_ERRORS, NOT_COMPARED):
        if not any(text in shown for shown in expected):
            assert text not in result.output, (text, result.output)
    ran = (
        baseline is not None
        and values.get("PROBE_OUTPUT") != "unwritable"
        and values.get("PROBE_BASELINE_CHECK_EXIT", "0") == "0"
    )
    # A missing baseline, a broken check or an unwritable output skips the comparison run,
    # which writes benchmark.json; the full output is shown when it fails.
    if not ran:
        assert not (root / "benchmark.json").is_file()
    elif conclusion == "success":
        assert (root / "benchmark.json").is_file()
    assert (GROUP in result.output) == (ran and conclusion == "failure")
    if GROUP in result.output:
        # The whole run is in the log, not only the last 20 lines.
        saved = (root / "regression_output.txt").read_text(encoding="utf-8", errors="replace")
        assert saved.strip() in result.output
        # The lines that explain each reported cause also follow the collapsed group.
        after = result.output.split("::endgroup::", 1)[1]
        if any(REGRESSION_ERROR in text for text in expected):
            assert "Performance has regressed:" in after and REGRESSED in after, after
        if any(text.startswith(BASELINE_ERROR + ", so") for text in expected):
            assert "Failed to load" in after, after
    if baseline is not None:
        assert "Comparing against baseline..." in result.output


def _bench(data: dict) -> dict:
    return data["benchmarks"][0]


def _stats(data: dict) -> dict:
    return data["benchmarks"][0]["stats"]


def _set(target, key, value):
    def change(data: dict) -> None:
        target(data)[key] = value

    return change


def _drop(target, key):
    def change(data: dict) -> None:
        del target(data)[key]

    return change


def _replace(value):
    return ("replace", value)


def _top(data: dict) -> dict:
    return data


# Each malformed baseline shape, with the reason the step names for it.
REJECTED_BASELINES = [
    ("empty", b"", "it is not UTF-8 JSON"),
    ("bom-only", b"\xef\xbb\xbf", "it is not UTF-8 JSON"),
    ("bom-then-valid", "bom", "it is not UTF-8 JSON"),
    ("prefix-only", b'{"benchmarks": [', "it is not UTF-8 JSON"),
    ("not-utf8", b'{"machine_info": "\xff"}', "it is not UTF-8 JSON"),
    ("null", _replace(None), "it has no machine_info object"),
    ("list", _replace([]), "it has no machine_info object"),
    ("empty-object", _replace({}), "it has no machine_info object"),
    ("no-machine-info", _drop(_top, "machine_info"), "it has no machine_info object"),
    ("machine-info-list", _set(_top, "machine_info", []), "it has no machine_info object"),
    ("no-benchmarks", _drop(_top, "benchmarks"), "it has no benchmarks"),
    ("benchmarks-null", _set(_top, "benchmarks", None), "it has no benchmarks"),
    ("benchmarks-object", _set(_top, "benchmarks", {}), "it has no benchmarks"),
    ("benchmarks-text", _set(_top, "benchmarks", "probe"), "it has no benchmarks"),
    ("benchmarks-filled-object", _set(_top, "benchmarks", {"0": {}}), "it has no benchmarks"),
    ("benchmarks-empty", _set(_top, "benchmarks", []), "it has no benchmarks"),
    ("benchmark-number", _set(_top, "benchmarks", [1]), "benchmark 0 has no fullname"),
    ("benchmark-empty", _set(_top, "benchmarks", [{}]), "benchmark 0 has no fullname"),
    ("fullname-missing", _drop(_bench, "fullname"), "benchmark 0 has no fullname"),
    ("fullname-empty", _set(_bench, "fullname", ""), "benchmark 0 has no fullname"),
    ("fullname-number", _set(_bench, "fullname", 5), "benchmark 0 has no fullname"),
    ("fullname-surrogate", _set(_bench, "fullname", "probe\ud800"), "is not UTF-8 text"),
    ("fullname-newline", _set(_bench, "fullname", "probe\n::notice::forged"), "control character"),
    ("fullname-return", _set(_bench, "fullname", "probe\r::notice::forged"), "control character"),
    ("fullname-line-separator", _set(_bench, "fullname", "probe x"), "control character"),
    ("stats-missing", _drop(_bench, "stats"), "has no stats"),
    ("stats-list", _set(_bench, "stats", []), "has no stats"),
    (
        "stats-name",
        _set(_stats, "name", 5),
        "stats has keys pytest-benchmark does not write: ['name']",
    ),
    ("stats-group", _set(_stats, "group", "g"), "stats has keys pytest-benchmark does not write"),
    (
        "stats-non-ascii-key",
        _set(_stats, "naïve", 1),
        "stats has keys pytest-benchmark does not write: ['na\\xefve']",
    ),
    ("mean-missing", _drop(_stats, "mean"), "stats lacks ['mean']"),
    ("mean-null", _set(_stats, "mean", None), "stats.mean is not a finite number of 0 or more"),
    ("mean-text", _set(_stats, "mean", "100"), "stats.mean is not a finite number of 0 or more"),
    ("mean-boolean", _set(_stats, "mean", True), "stats.mean is not a finite number of 0 or more"),
    ("mean-nan", _set(_stats, "mean", float("nan")), "stats.mean is not a finite number"),
    ("mean-infinity", _set(_stats, "mean", float("inf")), "stats.mean is not a finite number"),
    ("mean-huge", _set(_stats, "mean", 10**400), "stats.mean is not a finite number"),
    ("mean-negative", _set(_stats, "mean", -1.0), "stats.mean is not a finite number of 0 or more"),
    ("mean-zero", _set(_stats, "mean", 0), "stats.mean is not above 0"),
    ("mean-object", _set(_stats, "mean", {"value": 100}), "stats.mean is not a finite number"),
    ("min-missing", _drop(_stats, "min"), "stats lacks ['min']"),
    ("max-missing", _drop(_stats, "max"), "stats lacks ['max']"),
    ("stddev-negative", _set(_stats, "stddev", -0.5), "stats.stddev is not a finite number"),
    ("median-missing", _drop(_stats, "median"), "stats lacks ['median']"),
    ("iqr-missing", _drop(_stats, "iqr"), "stats lacks ['iqr']"),
    ("ops-text", _set(_stats, "ops", "fast"), "stats.ops is not a finite number"),
    ("q1-negative", _set(_stats, "q1", -1), "stats.q1 is not a finite number of 0 or more"),
    ("total-nan", _set(_stats, "total", float("nan")), "stats.total is not a finite number"),
    ("rounds-zero", _set(_stats, "rounds", 0), "stats.rounds is not a whole number of 1 or more"),
    ("rounds-fraction", _set(_stats, "rounds", 1.5), "stats.rounds is not a whole number"),
    ("rounds-boolean", _set(_stats, "rounds", True), "stats.rounds is not a whole number"),
    ("rounds-text", _set(_stats, "rounds", "5"), "stats.rounds is not a whole number"),
    ("rounds-missing", _drop(_stats, "rounds"), "stats lacks ['rounds']"),
    ("iterations-missing", _drop(_stats, "iterations"), "stats lacks ['iterations']"),
    (
        "iterations-zero",
        _set(_stats, "iterations", 0),
        "stats.iterations is not a whole number of 1",
    ),
    (
        "iqr-outliers-fraction",
        _set(_stats, "iqr_outliers", 1.5),
        "stats.iqr_outliers is not a whole number of 0 or more",
    ),
    (
        "stddev-outliers-negative",
        _set(_stats, "stddev_outliers", -1),
        "stats.stddev_outliers is not a whole number of 0 or more",
    ),
    ("outliers-missing", _drop(_stats, "outliers"), "stats lacks ['outliers']"),
    ("outliers-number", _set(_stats, "outliers", 3), "stats.outliers is not <count>;<count>"),
    ("outliers-words", _set(_stats, "outliers", "many"), "stats.outliers is not <count>;<count>"),
    (
        "outliers-newline",
        _set(_stats, "outliers", "0;0\n::notice::forged"),
        "stats.outliers is not <count>;<count>",
    ),
    ("data-text", _set(_stats, "data", "fast"), "stats.data is not a list of finite numbers"),
    (
        "data-nan",
        _set(_stats, "data", [float("nan")]),
        "stats.data is not a list of finite numbers",
    ),
    ("data-negative", _set(_stats, "data", [-1.0]), "stats.data is not a list of finite numbers"),
    ("data-empty-object", _set(_stats, "data", {}), "stats.data is not a list of finite numbers"),
    ("data-empty-text", _set(_stats, "data", ""), "stats.data is not a list of finite numbers"),
    ("deeply-nested", b"[" * 200000 + b"]" * 200000, "it is not UTF-8 JSON"),
    ("duplicate", "duplicate", "appears twice"),
]

# Shapes that the check accepts, each compared as pytest-benchmark compares it.
ACCEPTED_BASELINES = [
    ("ops-missing", _drop(_stats, "ops")),
    ("data-missing", _drop(_stats, "data")),
    ("data-empty", _set(_stats, "data", [])),
    ("optional-timings-missing", "optional"),
    ("integer-timings", _set(_stats, "mean", 100)),
    ("fractional-mean", _set(_stats, "mean", 100.5)),
    ("zero-stddev", _set(_stats, "stddev", 0)),
    ("extra-keys", _set(_top, "comment", {"note": "kept"})),
    ("extra-benchmark", "extra"),
]


def _baseline_bytes(baseline_json: bytes, shape: object) -> bytes:
    if isinstance(shape, bytes):
        return shape
    data = json.loads(baseline_json)
    if shape == "bom":
        return b"\xef\xbb\xbf" + baseline_json
    if shape == "duplicate":
        data["benchmarks"].append(data["benchmarks"][0])
    elif shape == "optional":
        for key in ("q1", "q3", "ld15iqr", "hd15iqr", "ops", "total", "iqr_outliers"):
            del data["benchmarks"][0]["stats"][key]
        del data["benchmarks"][0]["stats"]["stddev_outliers"]
    elif shape == "extra":
        data["benchmarks"].append({**data["benchmarks"][0], "fullname": "tests/other.py::test"})
    elif isinstance(shape, tuple):
        data = shape[1]
    else:
        shape(data)
    return json.dumps(data).encode("utf-8")


@pytest.mark.parametrize(
    ("shape", "reason"),
    [pytest.param(shape, reason, id=name) for name, shape, reason in REJECTED_BASELINES],
)
def test_regression_step_refuses_a_malformed_baseline(
    tmp_path: Path, baseline_json: bytes, shape: object, reason: str
) -> None:
    root = _gate_tree(tmp_path)
    (root / "baseline").mkdir()
    (root / "baseline" / "benchmark.json").write_bytes(_baseline_bytes(baseline_json, shape))

    result = _run_gate_step(_benchmarks_workflow(), "benchmark", REGRESSION_STEP, root)

    assert (result.returncode, result.conclusion) == (1, "failure"), result.output
    assert BASELINE_ERROR + ": " in result.output and reason in result.output, result.output
    assert ", so no regression comparison ran" in result.output
    assert CHECK_ERROR not in result.output, result.output
    assert not (root / "benchmark.json").exists() and not (root / "regression_output.txt").exists()
    # Text from the baseline never starts a workflow command line of its own.
    assert not [line for line in result.output.splitlines() if line.startswith("::notice::")]


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs a user that file modes can stop"
)
def test_regression_step_reports_an_unreadable_baseline_as_an_unrun_check(
    tmp_path: Path, baseline_json: bytes
) -> None:
    root = _gate_tree(tmp_path)
    (root / "baseline").mkdir()
    baseline = root / "baseline" / "benchmark.json"
    baseline.write_bytes(baseline_json)
    baseline.chmod(0)
    try:
        result = _run_gate_step(_benchmarks_workflow(), "benchmark", REGRESSION_STEP, root)
    finally:
        baseline.chmod(0o644)

    assert (result.returncode, result.conclusion) == (1, "failure"), result.output
    assert CHECK_ERROR + " (exit 1), so no regression comparison ran" in result.output
    assert BASELINE_ERROR + ":" not in result.output
    assert not (root / "benchmark.json").exists()


@pytest.mark.parametrize(
    "shape", [pytest.param(shape, id=name) for name, shape in ACCEPTED_BASELINES]
)
@pytest.mark.parametrize("duration", ["100", "106"], ids=["unchanged", "6-percent-slower"])
def test_regression_step_compares_with_each_accepted_baseline(
    tmp_path: Path, baseline_json: bytes, shape: object, duration: str
) -> None:
    root = _gate_tree(tmp_path)
    (root / "baseline").mkdir()
    (root / "baseline" / "benchmark.json").write_bytes(_baseline_bytes(baseline_json, shape))

    result = _run_gate_step(
        _benchmarks_workflow(), "benchmark", REGRESSION_STEP, root, PROBE_DURATION=duration
    )

    assert BASELINE_ERROR not in result.output, result.output
    assert NOT_COMPARED not in result.output, result.output
    if duration == "100":
        assert (result.returncode, result.conclusion) == (0, "success"), result.output
    else:
        assert (result.returncode, result.conclusion) == (1, "failure"), result.output
        assert REGRESSION_ERROR in result.output
