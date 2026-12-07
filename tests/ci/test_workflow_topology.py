"""Mechanical contracts for risk-selected topology and workflow action pins."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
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


def test_windows_launcher_artifact_distinguishes_pr_head_from_build_source() -> None:
    path = WORKFLOWS / "windows-launcher-smoke.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["windows-launchers"]["steps"]
    build = next(
        step for step in steps if step.get("name") == "Build wheel from checked-out commit"
    )
    upload = next(
        step for step in steps if step.get("name") == "Upload wheel and native execution evidence"
    )

    assert build["env"] == {"PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}"}
    assert build["run"].endswith(
        "git rev-parse HEAD | Out-File dist/source-sha.txt\n"
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        "if ($env:PR_HEAD_SHA) {\n"
        "  $env:PR_HEAD_SHA | Out-File dist/pr-head-sha.txt\n"
        "}\n"
    )
    assert steps.index(build) < steps.index(upload)
    assert upload["with"]["path"] == "dist/"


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


def _assert_pr_audit_topology(workflow: dict) -> None:
    assert {key: value for key, value in workflow.items() if key != "jobs"} == {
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
    }, "PR audit workflow context changed"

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
