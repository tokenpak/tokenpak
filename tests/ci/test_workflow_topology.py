"""Mechanical contracts for risk-selected topology and workflow action pins."""

from __future__ import annotations

import json
import os
import random
import re
import shlex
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


PR_SECRET_SCAN_RANGE = (
    "set -euo pipefail\n"
    'if [ "${{ github.event_name }}" = "pull_request" ]; then\n'
    '  head="${{ github.event.pull_request.head.sha }}"\n'
    '  base_tip="refs/remotes/origin/$BASE_REF"\n'
    '  git fetch --no-tags origin "+refs/heads/$BASE_REF:$base_tip"\n'
    '  base="$(git rev-parse "$base_tip^{commit}")"\n'
    "  # Exclude all target ancestors and include only merge resolution changes.\n"
    '  merge_diff=" --remerge-diff"\n'
    "  # Remerge diffs cover two parents; reconstruct larger merges pairwise.\n"
    '  merges="$(git rev-list --min-parents=3 "$base..$head")"\n'
    "  for merge in $merges; do\n"
    '    parents="$(git show -s --format=%P "$merge")"\n'
    '    read -r -a parents <<< "$parents"\n'
    '    merged="${parents[0]}"\n'
    '    for parent in "${parents[@]:1}"; do\n'
    "      status=0\n"
    '      result="$(git merge-tree --write-tree --allow-unrelated-histories "$merged" "$parent")" || status=$?\n'
    "      # Exit 1 provides a conflict tree, just as a two-parent remerge does.\n"
    '      if [ "$status" -gt 1 ]; then\n'
    '        echo "::error::Cannot reconstruct incoming merge $merge" >&2\n'
    '        exit "$status"\n'
    "      fi\n"
    "      tree=\"${result%%$'\\n'*}\"\n"
    '      git cat-file -e "$tree^{tree}"\n'
    '      merged="$(git -c user.name=TokenPak -c user.email=hello@tokenpak.ai commit-tree "$tree" -p "$merged" -p "$parent" -m \'Secret scan automatic merge\')"\n'
    "    done\n"
    "    # Detached synthetic roots must not exclude any original incoming parent.\n"
    '    expected="$(git -c user.name=TokenPak -c user.email=hello@tokenpak.ai commit-tree "$tree" -m \'Secret scan expected tree\')"\n'
    '    actual="$(git rev-parse "$merge^{tree}")"\n'
    '    resolution="$(git -c user.name=TokenPak -c user.email=hello@tokenpak.ai commit-tree "$actual" -p "$expected" -m "Secret scan resolution for $merge")"\n'
    '    merge_diff="$merge_diff $expected..$resolution"\n'
    "  done\n"
    "  # Gitleaks can log a Git error yet return success; require patch generation.\n"
    '  git log -p --full-history "$base..$head" $merge_diff > /dev/null\n'
    "else\n"
)
SECRET_SCAN_ENV = {"BASE_REF": "${{ github.base_ref }}"}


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
# Each gate step records the exit status of its run as a step output and
# fails only where it did before, so the later steps run in the same cases;
# the last step of its job fails the job on a recorded failure. The pins
# below hold each gate job whole, so a context change (a mask, a skip, an
# override, an added or moved step) fails a test. The step runs below
# execute the `run` bodies as GitHub does: a step without a `shell` key runs
# as `bash -e {0}`, with workflow, job and step `env` merged, and a
# `${{ steps.<id>.outputs.<name> }}` value comes from that step's
# GITHUB_OUTPUT file.

BENCHMARKS_WORKFLOW = WORKFLOWS / "benchmarks.yml"
SHA_PIN = r"@[0-9a-f]{40}"
COMPILE_STEP = "Run compile benchmarks"
REGRESSION_STEP = "Regression detection vs baseline"
TRUST_STEP = "Trust conformance"
BENCHMARK_FINAL_STEP = "Fail on a failed benchmark run"
TRUST_FINAL_STEP = "Fail on enforcing trust conformance errors"
COMPILE_RUN = """pytest tests/benchmarks/ \\
  -v \\
  --benchmark-json=benchmark.json \\
  --benchmark-min-rounds=50 \\
  --benchmark-sort=mean \\
  --tb=short \\
  2>&1 | tee benchmark_output.txt
status=${PIPESTATUS[0]}
echo "--- BENCHMARK EXIT CODE: $status ---"
echo "status=$status" >> "$GITHUB_OUTPUT"
"""
REGRESSION_RUN = """if [ -f "baseline/benchmark.json" ]; then
  echo "Comparing against baseline..."
  status=0
  output=$(pytest tests/benchmarks/ \\
    --benchmark-json=benchmark.json \\
    --benchmark-compare=baseline/benchmark.json \\
    --benchmark-compare-fail=mean:5% \\
    --no-header -q 2>&1) || status=$?
  printf '%s\\n' "$output" | tail -20
  if [ "$status" -eq 0 ] && grep -q -F -e "Can't compare. No benchmark files in" <<< "$output"; then
    # pytest-benchmark warns when it cannot load the baseline, and
    # exits 0 when no benchmark ran to compare with it.
    echo "::group::Full output of the comparison run"
    printf '%s\\n' "$output"
    echo "::endgroup::"
    echo "::error::pytest-benchmark could not load baseline/benchmark.json and compared nothing, although its run exited 0; see its warning above"
    status=1
  elif [ "$status" -ne 0 ]; then
    # pytest exits 1 for a regression and for a failed test, and
    # pytest-benchmark names a regression in its output.
    echo "::group::Full output of the comparison run"
    printf '%s\\n' "$output"
    echo "::endgroup::"
    if grep -q -e 'Performance has regressed:' <<< "$output"; then
      echo "::error::Regression detected vs baseline (>5% mean latency increase)"
    fi
    echo "::error::The baseline comparison run (pytest tests/benchmarks/ --benchmark-compare=baseline/benchmark.json) failed with exit $status; see its output above"
  fi
  echo "status=$status" >> "$GITHUB_OUTPUT"
else
  echo "No baseline found — skipping regression comparison"
fi
"""
TRUST_RUN = """python3 -m scripts.release_gate.trust_conformance \\
  --scope public --mode enforcing --json | tee trust-conformance.json
echo "status=${PIPESTATUS[0]}" >> "$GITHUB_OUTPUT"
"""
BENCHMARK_FINAL_RUN = """failed=0
if [ "${COMPILE_STATUS:-0}" != 0 ]; then
  echo "::error::Run compile benchmarks: pytest tests/benchmarks/ failed with exit $COMPILE_STATUS"
  failed=1
fi
if [ "${COMPARISON_STATUS:-0}" != 0 ]; then
  echo "::error::Regression detection vs baseline recorded status $COMPARISON_STATUS; see the errors in that step"
  failed=1
fi
exit "$failed"
"""
TRUST_FINAL_RUN = """if [ "${TRUST_STATUS:-0}" != 0 ]; then
  echo "::error::Trust conformance: the enforcing run failed with exit $TRUST_STATUS"
  exit 1
fi
"""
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
RUN_ERROR = (
    "::error::The baseline comparison run (pytest tests/benchmarks/"
    " --benchmark-compare=baseline/benchmark.json) failed with exit"
)
COMPILE_FAILED = "::error::Run compile benchmarks: pytest tests/benchmarks/ failed with exit"
COMPARISON_FAILED = "::error::Regression detection vs baseline recorded status"
UNLOADED = (
    "::error::pytest-benchmark could not load baseline/benchmark.json and compared nothing,"
    " although its run exited 0; see its warning above"
)
TRUST_FAILED = "::error::Trust conformance: the enforcing run failed with exit"
SKIP_NOTE = "No baseline found — skipping regression comparison"
ALL_ERRORS = (REGRESSION_ERROR, RUN_ERROR, UNLOADED, COMPILE_FAILED, COMPARISON_FAILED)
PULL_REQUEST = "github.event_name == 'pull_request'"
NOT_CANCELLED = "${{ !cancelled() }}"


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
    assert len(steps) == 13, "benchmark gate job context changed: steps"
    uses = [
        _assert_action(steps[index], action)
        for index, action in (
            (0, "actions/checkout"),
            (1, "actions/setup-python"),
            (3, "dawidd6/action-download-artifact"),
            (9, "marocchino/sticky-pull-request-comment"),
            (10, "actions/upload-artifact"),
            (11, "actions/upload-artifact"),
        )
    ]
    checkout, setup, download, comment, upload, save = uses
    # The steps after the gates keep their `if` conditions from before the
    # gates could fail, and the last step fails the job on a recorded failure.
    assert steps == [
        {"uses": checkout},
        {"name": "Set up Python 3.12", "uses": setup, "with": {"python-version": "3.12"}},
        {
            "name": "Install dependencies",
            "run": 'pip install -e ".[dev]"\npip install pytest-benchmark\n',
        },
        {
            "name": "Download baseline benchmarks",
            "uses": download,
            "if": PULL_REQUEST,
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
            "run": "python scripts/check_benchmark_thresholds.py benchmark.json\n"
            'echo "✅ All compile-time thresholds passed"\n',
        },
        {
            "name": "Generate benchmark report",
            "run": "python scripts/generate_benchmarks_report.py\n"
            "test -f docs/BENCHMARKS.md\n"
            "test -f artifacts/benchmark-summary.json\n",
        },
        {"name": REGRESSION_STEP, "id": "comparison", "if": PULL_REQUEST, "run": REGRESSION_RUN},
        {
            "name": "Format PR comment",
            "if": PULL_REQUEST,
            "run": "COMPARE_FLAG=()\n"
            'if [ -f "baseline/benchmark.json" ]; then\n'
            "  COMPARE_FLAG=(--compare baseline/benchmark.json)\n"
            "fi\n"
            'python scripts/benchmark_comment.py benchmark.json "${COMPARE_FLAG[@]}"'
            " > pr_comment.md\n"
            "cat pr_comment.md\n",
        },
        {
            "name": "Post comment on PR",
            "if": PULL_REQUEST,
            "uses": comment,
            "with": {"header": "tokenpak-benchmarks", "path": "pr_comment.md"},
        },
        {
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
        {
            "name": "Save baseline (main branch only)",
            "uses": save,
            "if": "github.ref == 'refs/heads/main' || github.ref == 'refs/heads/develop'",
            "with": {"name": "benchmark-baseline", "path": "benchmark.json", "overwrite": "true"},
        },
        {
            "name": BENCHMARK_FINAL_STEP,
            "if": NOT_CANCELLED,
            "env": {
                "COMPILE_STATUS": "${{ steps.compile.outputs.status }}",
                "COMPARISON_STATUS": "${{ steps.comparison.outputs.status }}",
            },
            "run": BENCHMARK_FINAL_RUN,
        },
    ], "benchmark gate job context changed: steps"


GITLEAKS_INSTALL_STEP = {
    "name": "Install gitleaks",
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
}


def _assert_secret_scan_topology(workflow: dict) -> None:
    assert {key: value for key, value in workflow.items() if key != "jobs"} == {
        "name": "Secret Scan",
        "on": {
            "push": {"branches": ["main", "develop"]},
            "pull_request": {"branches": ["main", "develop"]},
        },
        "concurrency": {
            "group": "${{ github.workflow }}-${{ github.ref }}",
            "cancel-in-progress": "true",
        },
        "permissions": {"contents": "read"},
    }
    job = workflow["jobs"]["gitleaks"]
    assert {key: value for key, value in job.items() if key != "steps"} == {
        "name": "Scan for committed secrets",
        "runs-on": "ubuntu-latest",
    }
    steps = job["steps"]
    assert steps[:4] == [
        {
            "uses": _assert_action(steps[0], "actions/checkout"),
            "with": {"fetch-depth": "0"},
        },
        GITLEAKS_INSTALL_STEP,
        {
            "name": "Resolve commit range",
            "id": "range",
            "env": SECRET_SCAN_ENV,
            "run": PR_SECRET_SCAN_RANGE
            + (
                '  base="${{ github.event.before }}"\n'
                '  head="${{ github.sha }}"\n'
                '  merge_diff=""\n'
                "fi\n"
                "# First push to a new branch reports an all-zero base; fall back to a\n"
                "# full scan in that case.\n"
                'if [ -z "$base" ] || [ "$base" = "0000000000000000000000000000000000000000" ]; then\n'
                '  echo "log_opts=" >> "$GITHUB_OUTPUT"\n'
                "else\n"
                '  echo "log_opts=${base}..${head}${merge_diff}" >> "$GITHUB_OUTPUT"\n'
                "fi\n"
            ),
        },
        {
            "name": "Detect secrets",
            "run": (
                "set -euo pipefail\n"
                "# New secrets in the pushed / PR commits fail the job. Scoping to the\n"
                "# incoming range avoids re-flagging pre-existing test fixtures while\n"
                "# still blocking any newly introduced credential.\n"
                'if [ -n "${{ steps.range.outputs.log_opts }}" ]; then\n'
                "  gitleaks detect \\\n"
                "    --source . \\\n"
                '    --log-opts="${{ steps.range.outputs.log_opts }}" \\\n'
                "    --redact --no-banner --exit-code 1 \\\n"
                "    --report-format sarif --report-path gitleaks-report.sarif\n"
                "else\n"
                "  gitleaks detect \\\n"
                "    --source . \\\n"
                "    --redact --no-banner --exit-code 1 \\\n"
                "    --report-format sarif --report-path gitleaks-report.sarif\n"
                "fi\n"
            ),
        },
    ]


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
    assert len(steps) == 13, "trust gate job context changed: steps"
    checkout = _assert_action(steps[0], "actions/checkout")
    setup = _assert_action(steps[1], "actions/setup-python")
    evidence = _assert_action(steps[11], "actions/upload-artifact")
    # The secret scan and the evidence upload keep their `if` conditions from
    # before the gate could fail, and the last step fails the job on a
    # recorded failure.
    assert steps == [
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
        GITLEAKS_INSTALL_STEP,
        {
            "name": "Scan incoming commits for secrets",
            "env": SECRET_SCAN_ENV,
            "run": PR_SECRET_SCAN_RANGE
            + (
                '  base="${{ needs.changes.outputs.base }}"\n'
                '  head="${{ needs.changes.outputs.head }}"\n'
                '  merge_diff=""\n'
                "fi\n"
                "gitleaks detect \\\n"
                "  --source . \\\n"
                '  --log-opts="$base..$head$merge_diff" \\\n'
                "  --redact --no-banner --exit-code 1 \\\n"
                "  --report-format sarif --report-path gitleaks-report.sarif\n"
            ),
        },
        {
            "name": "Upload trust evidence",
            "if": "always()",
            "uses": evidence,
            "with": {
                "name": "risk-selected-trust-baseline",
                "path": "trust-baseline.json\ntrust-conformance.json\ngitleaks-report.sarif\n",
                "if-no-files-found": "warn",
                "retention-days": "30",
            },
        },
        {
            "name": TRUST_FINAL_STEP,
            "if": NOT_CANCELLED,
            "env": {"TRUST_STATUS": "${{ steps.trust_conformance.outputs.status }}"},
            "run": TRUST_FINAL_RUN,
        },
    ], "trust gate job context changed: steps"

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


def _secret_scan_workflow() -> dict:
    return yaml.load(
        (WORKFLOWS / "secret-scan.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )


def test_secret_scan_topology() -> None:
    _assert_secret_scan_topology(_secret_scan_workflow())


@pytest.fixture(params=["standalone", "trust"])
def secret_entry(request):
    return request.param


def _scan_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=20
    ).stdout.strip()


def _scan_commit(repo: Path, label: str, parents: list[str], files: dict[str, str]) -> str:
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
    _scan_git(repo, "add", ".")
    tree = _scan_git(repo, "write-tree")
    arguments = ["commit-tree", tree, "-m", label]
    for parent in parents:
        arguments.extend(["-p", parent])
    return _scan_git(repo, *arguments)


def _scan_history(tmp_path: Path, kind: str, finding: str = "clean") -> dict:
    repo = tmp_path / "history"
    repo.mkdir()
    _scan_git(repo, "init", "-q")
    _scan_git(repo, "config", "user.name", "Test")
    _scan_git(repo, "config", "user.email", "test@example.invalid")
    for name in (".gitleaks.toml", ".gitleaksignore"):
        shutil.copyfile(ROOT / name, repo / name)
    # Generated only in a disposable repository, never in the source tree.
    characters = list("0123456789abcdef" * 4)
    random.Random(696).shuffle(characters)
    credential = 'api_key = "' + "".join(characters) + '"\n'
    root = _scan_commit(repo, "root", [], {"conflict.txt": "root\n"})
    left = _scan_commit(
        repo, "left", [root], {"conflict.txt": credential if finding == "ordinary" else "left\n"}
    )
    _scan_git(repo, "checkout", "--detach", "--force", root)
    right = _scan_commit(
        repo,
        "right",
        [root],
        {
            "conflict.txt": "right\n",
            "target.txt": credential if finding == "target" else "target\n",
        },
    )
    if kind == "ordinary":
        head, target, incoming = left, right, {left}
    else:
        resolved = {"conflict.txt": credential if finding == "resolution" else "resolved\n"}
        parents = [left, right]
        extra = []
        if kind in {"octopus", "four-parent", "unrelated-octopus"}:
            count = 2 if kind == "four-parent" else 1
            for index in range(count):
                _scan_git(repo, "checkout", "--detach", "--force", root)
                files = {f"extra-{index}.txt": "extra\n"}
                if finding == "last-target" and index == count - 1:
                    files["target.txt"] = credential
                    resolved["target.txt"] = credential
                extra.append(
                    _scan_commit(
                        repo,
                        "extra parent",
                        [] if kind == "unrelated-octopus" else [root],
                        files,
                    )
                )
                resolved[f"extra-{index}.txt"] = "extra\n"
            _scan_git(repo, "checkout", "--detach", "--force", right)
            parents.extend(extra)
        head = _scan_commit(repo, "incoming merge", parents, resolved)
        target = right
        incoming = {left, head, *extra}
        if finding == "last-target":
            target = extra[-1]
            incoming = {left, right, head, *extra[:-1]}
        if kind == "criss-cross":
            target = _scan_commit(repo, "target merge", [right, left], resolved)
            incoming = {head}
    _scan_git(repo, "update-ref", "refs/heads/target", target)
    _scan_git(repo, "update-ref", "refs/remotes/origin/target", root)
    _scan_git(repo, "remote", "add", "origin", str(repo))
    _scan_git(repo, "checkout", "--detach", "--force", head)
    return {"repo": repo, "root": root, "head": head, "target": target, "incoming": incoming}


def _run_secret_entry(
    history: dict,
    entry: str,
    *,
    event: str = "pull_request",
    real: bool = False,
    output: Path | None = None,
    git_failure: str | None = None,
    git_failure_output: str = "",
    git_failure_status: int = 128,
) -> tuple[int, list[str], str]:
    repo = history["repo"]
    workflow = _secret_scan_workflow() if entry == "standalone" else _workflow()
    job = workflow["jobs"]["gitleaks" if entry == "standalone" else "trust_baseline"]
    output = output or repo / "github-output"
    arguments = repo / "scanner-arguments"
    values = {
        "github.event_name": event,
        "github.event.pull_request.head.sha": history["head"],
        "github.event.pull_request.base.sha": history["root"],
        "github.event.before": history["root"],
        "github.sha": history["head"],
        "needs.changes.outputs.base": history["root"],
        "needs.changes.outputs.head": history["head"],
    }
    env = {**os.environ, "BASE_REF": "target", "GITHUB_OUTPUT": str(output)}
    # Record the production arguments; real probes delegate unchanged to the pinned scanner.
    prefix = 'gitleaks() { printf "%s\\0" "$@" > ' + shlex.quote(str(arguments)) + "; "
    prefix += 'command gitleaks "$@"; }\n' if real else "return 0; }\n"
    if git_failure:
        prefix += (
            'git() { case " $* " in *'
            + shlex.quote(" " + git_failure + " ")
            + '*) echo "injected Git failure" >&2; printf "%s\\n" '
            + shlex.quote(git_failure_output)
            + f'; return {git_failure_status};; esac; command git "$@"; }}\n'
        )
    status, stderr = 0, ""
    for step in job["steps"]:
        if step.get("name") not in {
            "Resolve commit range",
            "Detect secrets",
            "Scan incoming commits for secrets",
        }:
            continue
        script = step["run"]
        for key, value in values.items():
            script = script.replace("${{ " + key + " }}", value)
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", prefix + script],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        status = result.returncode
        stderr += result.stderr
        if status:
            break
        if output.is_file():
            for line in output.read_text().splitlines():
                key, value = line.split("=", 1)
                values["steps.range.outputs." + key] = value
    args = arguments.read_text().rstrip("\0").split("\0") if arguments.exists() else []
    return status, args, stderr


@pytest.mark.parametrize("kind", ["ordinary", "merge", "criss-cross"])
@pytest.mark.parametrize("target_ref", ["stale", "missing", "current"])
def test_secret_scan_exact_incoming_commits(tmp_path, secret_entry, kind, target_ref):
    history = _scan_history(tmp_path, kind)
    repo = history["repo"]
    if target_ref == "missing":
        _scan_git(repo, "update-ref", "-d", "refs/remotes/origin/target")
    elif target_ref == "current":
        _scan_git(repo, "update-ref", "refs/remotes/origin/target", history["target"])
    status, args, stderr = _run_secret_entry(history, secret_entry)
    assert status == 0, stderr
    opts = next(arg.removeprefix("--log-opts=") for arg in args if arg.startswith("--log-opts="))
    actual = set(
        _scan_git(repo, "log", *shlex.split(opts), "--format=%H", "--no-patch").splitlines()
    )
    assert actual == history["incoming"], {
        "actual": sorted(actual),
        "expected": sorted(history["incoming"]),
    }
    assert not actual.intersection(_scan_git(repo, "rev-list", history["target"]).splitlines())


@pytest.mark.parametrize("target_ref", ["missing", "stale", "current"])
def test_secret_scan_failed_target_acquisition(tmp_path, secret_entry, target_ref):
    history = _scan_history(tmp_path, "ordinary")
    repo = history["repo"]
    if target_ref == "missing":
        _scan_git(repo, "update-ref", "-d", "refs/remotes/origin/target")
    elif target_ref == "current":
        _scan_git(repo, "update-ref", "refs/remotes/origin/target", history["target"])
    _scan_git(repo, "remote", "set-url", "origin", str(tmp_path / "absent"))
    status, args, _ = _run_secret_entry(history, secret_entry)
    assert status != 0
    assert args == []


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_secret_scan_non_pr_range_parity(tmp_path, secret_entry, event):
    history = _scan_history(tmp_path, "ordinary")
    _scan_git(history["repo"], "remote", "remove", "origin")
    status, args, stderr = _run_secret_entry(history, secret_entry, event=event)
    assert status == 0, stderr
    assert "--log-opts=" + history["root"] + ".." + history["head"] in args
    assert not any("remerge" in arg for arg in args)


def test_secret_scan_range_output_failure(tmp_path):
    history = _scan_history(tmp_path, "ordinary")
    status, args, _ = _run_secret_entry(history, "standalone", output=tmp_path)
    assert status != 0
    assert args == []


@pytest.mark.parametrize("zero", ["", "0" * 40])
def test_secret_scan_first_push_parity(tmp_path, zero):
    history = _scan_history(tmp_path, "ordinary")
    history["root"] = zero
    status, args, stderr = _run_secret_entry(history, "standalone", event="push")
    assert status == 0, stderr
    assert not any(arg.startswith("--log-opts") for arg in args)


SECRET_CONTEXT_MUTATIONS = [
    ("workflow", "env", {"GITLEAKS_CONFIG": "empty.toml"}),
    ("workflow", "env", {"PYTEST_ADDOPTS": "--ignore=tests"}),
    ("workflow", "defaults", {"run": {"shell": "true {0}"}}),
    ("workflow", "on", {"push": None}),
    ("workflow", "concurrency", {"group": "cancel-scans", "cancel-in-progress": "true"}),
    ("job", "env", {"GITLEAKS_CONFIG_TOML": "[extend]"}),
    ("job", "env", {"PYTEST_ADDOPTS": "--no-cov"}),
    ("job", "defaults", {"run": {"working-directory": "docs"}}),
    ("job", "container", {"image": "empty"}),
    ("job", "strategy", {"matrix": {"include": []}}),
    ("job", "runs-on", "windows-latest"),
    ("job", "if", "false"),
    ("job", "continue-on-error", "true"),
    ("job", "concurrency", "cancel-scans"),
    ("scan", "env", {"GITLEAKS_CONFIG": "empty.toml"}),
    ("scan", "env", {"PYTEST_ADDOPTS": "-k nothing"}),
    ("scan", "shell", "true {0}"),
    ("scan", "working-directory", "docs"),
    ("scan", "if", "false"),
    ("scan", "continue-on-error", "true"),
    ("checkout", "with", {"fetch-depth": "1", "ref": "main"}),
    ("install", "env", {"GITLEAKS_VERSION": "8.0.0"}),
    ("prefix", "run", 'echo "GITLEAKS_CONFIG=empty.toml" >> "$GITHUB_ENV"'),
    ("prefix", "run", 'echo /tmp/empty >> "$GITHUB_PATH"'),
    ("prefix", "uses", "example/action@" + "a" * 40),
]


def _secret_topology_target(entry):
    workflow = _secret_scan_workflow() if entry == "standalone" else _workflow()
    check = _assert_secret_scan_topology if entry == "standalone" else _assert_trust_gate_topology
    job = workflow["jobs"]["gitleaks" if entry == "standalone" else "trust_baseline"]
    scan = next(
        step
        for step in job["steps"]
        if step.get("name")
        == ("Detect secrets" if entry == "standalone" else "Scan incoming commits for secrets")
    )
    return workflow, check, job, scan


@pytest.mark.parametrize("level,key,value", SECRET_CONTEXT_MUTATIONS)
def test_secret_scan_rejects_context_mutations(secret_entry, level, key, value):
    workflow, check, job, scan = _secret_topology_target(secret_entry)
    if level == "prefix":
        job["steps"].insert(1, {key: value})
    else:
        target = {
            "workflow": workflow,
            "job": job,
            "scan": scan,
            "checkout": job["steps"][0],
            "install": next(
                step for step in job["steps"] if step.get("name") == "Install gitleaks"
            ),
        }[level]
        target[key] = value
    with pytest.raises(AssertionError):
        check(workflow)


@pytest.mark.parametrize(
    "old,new",
    [
        ("--exit-code 1", "--exit-code 0"),
        ("--source .", "--source docs"),
        ("--redact", "--config empty.toml --redact"),
        ("--redact", "--enable-rule nonexistent --redact"),
        ("--redact", "--ignore-gitleaks-allow --redact"),
        ("--redact", "--log-level fatal --redact"),
        ("--redact", "--redact -k nothing"),
        ("--redact", "--redact -m nothing"),
        ("--redact", "--redact --deselect all"),
        ("--redact", "--redact --ignore all"),
        ("--redact", "--redact --no-cov"),
        ("--report-path gitleaks-report.sarif", "--report-path gitleaks-report.sarif || true"),
        ("--report-path gitleaks-report.sarif", "--report-path gitleaks-report.sarif; exit 0"),
        ("gitleaks detect", "true"),
    ],
)
def test_secret_scan_rejects_command_mutations(secret_entry, old, new):
    workflow, check, _, scan = _secret_topology_target(secret_entry)
    assert old in scan["run"]
    scan["run"] = scan["run"].replace(old, new)
    with pytest.raises(AssertionError):
        check(workflow)


@pytest.mark.parametrize(
    "old,new",
    [
        (
            'base="$(git rev-parse "$base_tip^{commit}")"',
            'base="$(git merge-base "$base_tip" "$head")"',
        ),
        ('merge_diff=" --remerge-diff"', 'merge_diff=""'),
        ("--min-parents=3", "--min-parents=4"),
        ('"$base..$head")"', '"$head")"'),
        ('for parent in "${parents[@]:1}"', 'for parent in "${parents[@]:1:1}"'),
        ("--allow-unrelated-histories", ""),
        ('if [ "$status" -gt 1 ]', 'if [ "$status" -gt 128 ]'),
        ('git cat-file -e "$tree^{tree}"', ":"),
        ("-m 'Secret scan expected tree'", "-p \"$merged\" -m 'Secret scan expected tree'"),
        ('commit-tree "$actual" -p "$expected"', 'commit-tree "$tree" -p "$expected"'),
        ('merge_diff="$merge_diff $expected..$resolution"', ":"),
        ('git log -p --full-history "$base..$head" $merge_diff > /dev/null', ":"),
        ('git fetch --no-tags origin "+refs/heads/$BASE_REF:$base_tip"', ":"),
        (
            'git fetch --no-tags origin "+refs/heads/$BASE_REF:$base_tip"',
            'git fetch --no-tags origin "+refs/heads/missing:$base_tip" || true',
        ),
    ],
)
def test_secret_scan_rejects_range_mutations(secret_entry, old, new):
    workflow, check, job, scan = _secret_topology_target(secret_entry)
    if secret_entry == "standalone":
        scan = next(step for step in job["steps"] if step.get("name") == "Resolve commit range")
    scan["run"] = _replaced(scan["run"], old, new)
    with pytest.raises(AssertionError):
        check(workflow)


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="requires the workflow-pinned Gitleaks"
)
@pytest.mark.parametrize(
    "kind,finding",
    [
        ("ordinary", "clean"),
        ("ordinary", "ordinary"),
        ("merge", "resolution"),
        ("merge", "target"),
        ("criss-cross", "clean"),
        ("octopus", "clean"),
        ("octopus", "resolution"),
        ("octopus", "target"),
        ("octopus", "ordinary"),
        ("octopus", "last-target"),
        ("four-parent", "clean"),
        ("four-parent", "resolution"),
        ("four-parent", "target"),
        ("four-parent", "last-target"),
        ("unrelated-octopus", "clean"),
        ("unrelated-octopus", "resolution"),
        ("unrelated-octopus", "target"),
    ],
)
def test_secret_scan_real_workflow_behavior(tmp_path, secret_entry, kind, finding):
    version = subprocess.run(
        ["gitleaks", "version"], check=True, capture_output=True, text=True, timeout=10
    )
    assert version.stdout.strip() == GITLEAKS_INSTALL_STEP["env"]["GITLEAKS_VERSION"]
    history = _scan_history(tmp_path, kind, finding)
    status, _, stderr = _run_secret_entry(history, secret_entry, real=True)
    assert status == (1 if finding in {"ordinary", "resolution"} else 0), stderr
    report = json.loads((history["repo"] / "gitleaks-report.sarif").read_text())
    results = report["runs"][0]["results"]
    assert bool(results) == (finding in {"ordinary", "resolution"})
    if results:
        assert {result["ruleId"] for result in results} == {"generic-api-key"}


@pytest.mark.parametrize(
    "operation",
    [
        "rev-list",
        "show",
        "rev-parse",
        "merge-tree",
        "cat-file",
        "commit-tree",
        "Secret scan expected tree",
        "Secret scan resolution for",
        "log",
    ],
)
def test_secret_scan_git_patch_failure(tmp_path, secret_entry, operation):
    history = _scan_history(tmp_path, "octopus")
    status, args, _ = _run_secret_entry(history, secret_entry, git_failure=operation)
    assert status != 0
    assert args == []


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="requires the workflow-pinned Gitleaks"
)
def test_secret_scan_real_git_log_failure(tmp_path, secret_entry, monkeypatch):
    history = _scan_history(tmp_path, "merge")
    shim = tmp_path / "bin"
    shim.mkdir()
    git = shim / "git"
    git.write_text(
        '#!/bin/sh\nif [ "$1" = log ]; then exit 128; fi\nexec '
        + shlex.quote(shutil.which("git"))
        + ' "$@"\n'
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    status, _, _ = _run_secret_entry(history, secret_entry, real=True)
    assert status != 0


@pytest.mark.parametrize("status,valid_tree", [(2, True), (128, True), (0, False), (1, False)])
def test_secret_scan_invalid_merge_tree(tmp_path, secret_entry, status, valid_tree):
    history = _scan_history(tmp_path, "octopus")
    tree = _scan_git(history["repo"], "rev-parse", history["head"] + "^{tree}")
    code, args, _ = _run_secret_entry(
        history,
        secret_entry,
        git_failure="merge-tree",
        git_failure_output=tree if valid_tree else "",
        git_failure_status=status,
    )
    assert code != 0
    assert args == []


@pytest.mark.parametrize("kind", ["octopus", "four-parent", "unrelated-octopus"])
def test_secret_scan_multiparent_commit_set(tmp_path, secret_entry, kind):
    history = _scan_history(tmp_path, kind)
    repo = history["repo"]
    refs = _scan_git(repo, "show-ref")
    status, args, stderr = _run_secret_entry(history, secret_entry)
    assert status == 0, stderr
    opts = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--log-opts="))
    actual = set(
        _scan_git(
            repo, "log", *shlex.split(opts), "--no-diff-merges", "--format=%H", "--no-patch"
        ).splitlines()
    )
    original = set(_scan_git(repo, "rev-list", history["head"]).splitlines())
    assert actual & original == history["incoming"]
    assert not actual.intersection(_scan_git(repo, "rev-list", history["target"]).splitlines())
    synthetic = actual - original
    assert len(synthetic) == 1
    resolution = synthetic.pop()
    assert _scan_git(repo, "rev-parse", resolution + "^{tree}") == _scan_git(
        repo, "rev-parse", history["head"] + "^{tree}"
    )
    assert history["head"] in _scan_git(repo, "show", "-s", "--format=%B", resolution)
    # Acquiring the target is the only ref write; no synthetic ref is published.
    assert _scan_git(repo, "rev-parse", "HEAD") == history["head"]
    assert len(_scan_git(repo, "show-ref").splitlines()) == len(refs.splitlines())


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="requires the workflow-pinned Gitleaks"
)
def test_secret_scan_report_failure(tmp_path, secret_entry):
    history = _scan_history(tmp_path, "ordinary")
    (history["repo"] / "gitleaks-report.sarif").mkdir()
    status, _, _ = _run_secret_entry(history, secret_entry, real=True)
    assert status != 0


@pytest.mark.parametrize(
    ("load", "check", "job", "step_name", "stale_base"),
    [
        (
            _secret_scan_workflow,
            _assert_secret_scan_topology,
            "gitleaks",
            "Resolve commit range",
            "${{ github.event.pull_request.base.sha }}",
        ),
        (
            _workflow,
            _assert_trust_gate_topology,
            "trust_baseline",
            "Scan incoming commits for secrets",
            "${{ needs.changes.outputs.base }}",
        ),
    ],
)
def test_secret_scan_topology_rejects_a_stale_pull_request_base(
    load, check, job: str, step_name: str, stale_base: str
) -> None:
    workflow = load()
    step = _named_step(workflow, job, step_name)
    step["run"] = _replaced(
        step["run"],
        'base="$(git rev-parse "$base_tip^{commit}")"',
        f'base="{stale_base}"',
    )
    with pytest.raises(AssertionError):
        check(workflow)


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
        "final": lambda: named[BENCHMARK_FINAL_STEP if gate == "benchmark" else TRUST_FINAL_STEP],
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
    ("benchmark", "final", "continue-on-error", "true"),
    ("benchmark", "final", "if", "false"),
    ("benchmark", "final", "if", "success()"),
    ("benchmark", "final", "shell", "bash {0}"),
    ("benchmark", "final", "env", {"COMPILE_STATUS": "0", "COMPARISON_STATUS": "0"}),
    ("benchmark", "final", "working-directory", "docs"),
    ("trust", "trust", "continue-on-error", "true"),
    ("trust", "trust", "if", "false"),
    ("trust", "trust", "shell", "bash {0}"),
    ("trust", "trust", "env", {"PYTHONPATH": "/tmp/stub"}),
    ("trust", "trust", "working-directory", "docs"),
    ("trust", "final", "continue-on-error", "true"),
    ("trust", "final", "if", "false"),
    ("trust", "final", "if", "success()"),
    ("trust", "final", "shell", "bash {0}"),
    ("trust", "final", "env", {"TRUST_STATUS": "0"}),
    ("trust", "final", "working-directory", "docs"),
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
    ("benchmark", "final", "timeout-minutes", "1"),
    ("trust", "trust", "timeout-minutes", "1"),
    ("trust", "final", "timeout-minutes", "1"),
    ("benchmark", "compile", "id", "other"),
    ("benchmark", "regression", "id", "other"),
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


RECORD = 'echo "status=$status" >> "$GITHUB_OUTPUT"'
GATE_RUN_MUTATIONS = [
    # A recorded status that is not the pytest exit status.
    pytest.param(
        "benchmark", "compile", "status=${PIPESTATUS[0]}", "status=$?", id="compile-tee-status"
    ),
    pytest.param(
        "benchmark",
        "compile",
        "status=${PIPESTATUS[0]}",
        "status=${PIPESTATUS[1]}",
        id="compile-second-status",
    ),
    pytest.param("benchmark", "compile", "status=${PIPESTATUS[0]}", "status=0", id="compile-zero"),
    pytest.param(
        "benchmark", "compile", RECORD, RECORD.replace("$status", "0"), id="compile-records-zero"
    ),
    pytest.param("benchmark", "compile", RECORD + "\n", "", id="compile-not-recorded"),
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
        "compile",
        "pytest tests/benchmarks/ \\\n",
        "pytest tests/benchmarks/test_compile_probe.py \\\n",
        id="compile-narrowed-path",
    ),
    pytest.param("benchmark", "regression", "|| status=$?", "|| true", id="regression-or-true"),
    pytest.param(
        "benchmark", "regression", "|| status=$?", "|| status=0", id="regression-status-zero"
    ),
    pytest.param(
        "benchmark",
        "regression",
        "  " + RECORD,
        "  " + RECORD.replace("$status", "0"),
        id="regression-records-zero",
    ),
    pytest.param(
        "benchmark", "regression", "  " + RECORD + "\n", "  exit 0\n", id="regression-exit-zero"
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
        "    --no-header -q",
        "    -k nothing --no-header -q",
        id="regression-k",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    --deselect tests/benchmarks --no-header -q",
        id="regression-deselect",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    --ignore=tests/benchmarks --no-header -q",
        id="regression-ignore",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    -m nothing --no-header -q",
        id="regression-m",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    --benchmark-disable --no-header -q",
        id="regression-benchmark-disable",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    --benchmark-skip --no-header -q",
        id="regression-benchmark-skip",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "    --no-header -q",
        "    -p no:benchmark --no-header -q",
        id="regression-no-plugin",
    ),
    pytest.param(
        "benchmark",
        "regression",
        "output=$(pytest tests/benchmarks/ \\\n",
        "output=$(pytest tests/benchmarks/test_compile_probe.py \\\n",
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
        "    --no-header -q",
        "    --collect-only --no-header -q",
        id="regression-collect-only",
    ),
    pytest.param("benchmark", "final", 'exit "$failed"', "exit 0", id="final-exit-zero"),
    pytest.param(
        "benchmark",
        "final",
        '"${COMPILE_STATUS:-0}" != 0',
        '"${COMPILE_STATUS:-0}" = 2',
        id="final-compile-status-two-only",
    ),
    pytest.param(
        "benchmark",
        "final",
        '"${COMPARISON_STATUS:-0}" != 0',
        '"${COMPARISON_STATUS:-0}" = 2',
        id="final-comparison-status-two-only",
    ),
    pytest.param("trust", "trust", "--scope public", "--scope staging", id="trust-scope"),
    pytest.param("trust", "trust", "--mode enforcing", "--mode advisory", id="trust-advisory"),
    pytest.param(
        "trust",
        "trust",
        "tee trust-conformance.json\n",
        "tee trust-conformance.json || true\n",
        id="trust-or-true",
    ),
    pytest.param(
        "trust",
        "trust",
        "tee trust-conformance.json\n",
        "tee trust-conformance.json; exit 0\n",
        id="trust-exit-zero",
    ),
    pytest.param(
        "trust", "trust", "${PIPESTATUS[0]}", "${PIPESTATUS[1]}", id="trust-second-status"
    ),
    pytest.param("trust", "trust", "${PIPESTATUS[0]}", "$?", id="trust-tee-status"),
    pytest.param("trust", "trust", "${PIPESTATUS[0]}", "0", id="trust-records-zero"),
    pytest.param("trust", "final", "  exit 1\n", "  exit 0\n", id="trust-final-exit-zero"),
    pytest.param(
        "trust",
        "final",
        '"${TRUST_STATUS:-0}" != 0',
        '"${TRUST_STATUS:-0}" = 2',
        id="trust-final-status-two-only",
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
        ("benchmark", lambda steps: steps.pop()),
        ("benchmark", lambda steps: steps.insert(10, steps.pop())),
        ("benchmark", lambda steps: steps.append({"name": "Stub", "run": "true"})),
        ("trust", lambda steps: steps.insert(7, {"name": "Stub", "run": "true"})),
        ("trust", lambda steps: steps.pop(7)),
        ("trust", lambda steps: steps.insert(7, {"uses": "actions/cache@" + "0" * 40})),
        ("trust", lambda steps: steps.pop()),
        ("trust", lambda steps: steps.insert(9, steps.pop())),
        ("trust", lambda steps: steps.append({"name": "Stub", "run": "true"})),
    ],
    ids=[
        "benchmark-added-action",
        "benchmark-dropped",
        "benchmark-moved",
        "benchmark-final-dropped",
        "benchmark-final-moved",
        "benchmark-added-after-final",
        "trust-added",
        "trust-dropped",
        "trust-added-action",
        "trust-final-dropped",
        "trust-final-moved",
        "trust-added-after-final",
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


def _set_key(workflow: dict, job: str, name: str, key: str, value: object) -> None:
    step = _named_step(workflow, job, name)
    if value is None:
        del step[key]
    else:
        step[key] = value


AFTER_A_FAILURE = "${{ !cancelled() && github.event_name == 'pull_request' }}"


@pytest.mark.parametrize(
    ("gate", "mutate"),
    [
        # A later step that runs in more or fewer cases than before the gates could fail.
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Check latency thresholds", "if", NOT_CANCELLED),
            id="thresholds-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Generate benchmark report", "if", NOT_CANCELLED),
            id="report-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", REGRESSION_STEP, "if", AFTER_A_FAILURE),
            id="comparison-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Format PR comment", "if", AFTER_A_FAILURE),
            id="comment-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Post comment on PR", "if", AFTER_A_FAILURE),
            id="post-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(
                w,
                "benchmark",
                "Save baseline (main branch only)",
                "if",
                "${{ !cancelled() && (github.ref == 'refs/heads/main'"
                " || github.ref == 'refs/heads/develop') }}",
            ),
            id="baseline-save-after-a-failed-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", "Upload benchmark results", "if", "success()"),
            id="upload-skipped-after-a-failure",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", "Install gitleaks", "if", NOT_CANCELLED),
            id="gitleaks-install-after-a-failed-step",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(
                w, "trust_baseline", "Scan incoming commits for secrets", "if", "always()"
            ),
            id="gitleaks-scan-after-a-failed-step",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", "Upload trust evidence", "if", "success()"),
            id="evidence-skipped-after-a-failure",
        ),
        # The recorded status of each gate, and the steps that read it.
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", COMPILE_STEP, "id", None),
            id="compile-id-dropped",
        ),
        pytest.param(
            "benchmark",
            lambda w: _set_key(w, "benchmark", REGRESSION_STEP, "id", None),
            id="comparison-id-dropped",
        ),
        pytest.param(
            "trust",
            lambda w: _set_key(w, "trust_baseline", TRUST_STEP, "id", None),
            id="trust-id-dropped",
        ),
        pytest.param(
            "benchmark",
            lambda w: _named_step(w, "benchmark", BENCHMARK_FINAL_STEP)["env"].update(
                COMPILE_STATUS="${{ steps.thresholds.outputs.status }}"
            ),
            id="final-reads-another-step",
        ),
        pytest.param(
            "benchmark",
            lambda w: _named_step(w, "benchmark", BENCHMARK_FINAL_STEP)["env"].pop(
                "COMPARISON_STATUS"
            ),
            id="final-ignores-the-comparison",
        ),
        pytest.param(
            "trust",
            lambda w: _named_step(w, "trust_baseline", TRUST_FINAL_STEP)["env"].update(
                TRUST_STATUS="${{ steps.trust.outputs.status }}"
            ),
            id="trust-final-reads-another-step",
        ),
        # The commit that the trust gate checks out.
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
if os.environ.get("PROBE_SKIP") == "1":
    pytest.skip("probe skip requested", allow_module_level=True)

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

# Stands in for `python` and `python3` on the runner.
PROBE_PYTHON = """#!/bin/sh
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


STEP_OUTPUT = re.compile(r"\$\{\{ steps\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+) \}\}")
# The `if` values that these runs evaluate; a step with any other value is skipped.
RUNS_AFTER_A_FAILURE = (NOT_CANCELLED, "always()", "${{ always() }}")


class JobResult:
    def __init__(self, job: dict) -> None:
        self.masked = job.get("continue-on-error") == "true"
        self.steps: dict[str, str] = {}
        self.outputs: dict[str, dict[str, str]] = {}
        self.output = ""
        self.failed = False

    @property
    def conclusion(self) -> str:
        # GitHub keeps a failed job with `continue-on-error` from failing the run.
        return "failure" if self.failed and not self.masked else "success"


def _step_runs(step: dict, failed: bool) -> bool:
    condition = step.get("if")
    if condition is None:
        return not failed
    if condition == PULL_REQUEST:
        return not failed  # the probe event is a pull request
    return condition in RUNS_AFTER_A_FAILURE


def _run_gate_steps(
    workflow: dict, job_name: str, step_names: list[str], root: Path, **values: str
) -> JobResult:
    """Run the named steps of a job in order, as GitHub runs them."""
    job = workflow["jobs"][job_name]
    steps = [step for step in job["steps"] if step.get("name") in step_names]
    # A step that the job does not have is not run, so the same cases can run
    # against the workflows from before the gates could fail.
    assert [step["name"] for step in steps] == [
        name for name in step_names if name in {step["name"] for step in steps}
    ]
    assert steps and steps[0]["name"] == step_names[0], step_names
    result = JobResult(job)
    bash = shutil.which("bash")
    assert bash, "bash is required to run workflow steps"
    for index, step in enumerate(steps):
        for scope in (workflow, job, step):
            assert "shell" not in scope and "working-directory" not in scope, scope.get("name")
            assert "defaults" not in scope, scope.get("name")
        if not _step_runs(step, result.failed):
            result.steps[step["name"]] = "skipped"
            continue
        env = _probe_env(GITHUB_WORKFLOW=workflow["name"], GITHUB_JOB=job_name, **values)
        for scope in (workflow, job, step):
            for name, value in scope.get("env", {}).items():
                value = STEP_OUTPUT.sub(
                    lambda match: result.outputs.get(match[1], {}).get(match[2], ""), value
                )
                assert "${{" not in value, value
                env[name] = value
        env["PATH"] = str(root / ".probe-bin") + os.pathsep + env.get("PATH", "")
        outputs = root / f".probe-output-{index}"
        outputs.write_bytes(b"")
        env["GITHUB_OUTPUT"] = outputs.as_posix()
        script = root / f".probe-step-{index}.sh"
        script.write_bytes(step["run"].encode("utf-8"))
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
        result.output += process.stdout
        if "id" in step:
            lines = outputs.read_text(encoding="utf-8").splitlines()
            result.outputs[step["id"]] = dict(line.split("=", 1) for line in lines)
        if process.returncode == 0:
            result.steps[step["name"]] = "success"
        elif step.get("continue-on-error") == "true":
            # GitHub keeps a failed step with `continue-on-error` from failing the job.
            result.steps[step["name"]] = "success"
        else:
            result.steps[step["name"]] = "failure"
            result.failed = True
    return result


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


# A failed pytest run leaves the compile step passing, as before, so that the
# later steps run in the same cases; the last step of the job fails it. Only
# an unwritable log fails the compile step, as it did before.
@pytest.mark.parametrize("case", ["clean", "failed", "unwritable-output", "unwritable-json"])
def test_compile_benchmark_step_fails_the_job_on_a_failed_pytest(tmp_path: Path, case: str) -> None:
    root = _gate_tree(tmp_path)
    if case == "unwritable-output":
        (root / "benchmark_output.txt").mkdir()
    if case == "unwritable-json":
        (root / "benchmark.json").mkdir()
    result = _run_gate_steps(
        _benchmarks_workflow(),
        "benchmark",
        [COMPILE_STEP, BENCHMARK_FINAL_STEP],
        root,
        PROBE_FAIL="1" if case == "failed" else "0",
    )

    failed_line = "FAILED tests/benchmarks/test_gate_probe.py::test_probe"
    if case == "unwritable-output":
        assert result.steps[COMPILE_STEP] == "failure", result.output
        assert result.conclusion == "failure"
        # GNU tee prefixes its message with `tee: `; the hosted runner's tee does not.
        assert "benchmark_output.txt: Is a directory" in result.output
        assert "1 passed" in result.output
        assert result.outputs.get("compile", {}) == {}
        assert COMPILE_FAILED not in result.output
        return
    assert result.steps[COMPILE_STEP] == "success", result.output
    saved = (root / "benchmark_output.txt").read_text(encoding="utf-8", errors="replace")
    if case == "clean":
        assert result.conclusion == "success", result.output
        assert result.outputs.get("compile", {}) in ({}, {"status": "0"})
        assert "--- BENCHMARK EXIT CODE: 0 ---" in result.output
        assert "1 passed" in saved and failed_line not in saved
        assert (root / "benchmark.json").is_file()
        assert COMPILE_FAILED not in result.output
        return
    status = result.outputs["compile"]["status"]
    assert status != "0" and result.conclusion == "failure", result.output
    assert f"--- BENCHMARK EXIT CODE: {status} ---" in result.output
    assert result.steps[BENCHMARK_FINAL_STEP] == "failure"
    assert f"{COMPILE_FAILED} {status}" in result.output
    if case == "unwritable-json":
        assert "benchmark.json" in saved
    else:
        assert status == "1"
        assert failed_line in result.output and failed_line in saved
        assert "probe failure requested" in saved


@pytest.mark.parametrize(
    ("errors", "warnings", "unwritable", "conclusion"),
    [
        (0, 0, False, "success"),
        (2, 0, False, "failure"),
        (0, 3, False, "success"),
        (1, 1, False, "failure"),
        (0, 0, True, "failure"),
    ],
    ids=["clean", "errors", "warnings-only", "errors-and-warnings", "unwritable-report"],
)
def test_trust_conformance_step_fails_the_job_on_enforcing_errors(
    tmp_path: Path, errors: int, warnings: int, unwritable: bool, conclusion: str
) -> None:
    root = _gate_tree(tmp_path)
    if unwritable:
        (root / "trust-conformance.json").mkdir()
    result = _run_gate_steps(
        _workflow(),
        "trust_baseline",
        [TRUST_STEP, TRUST_FINAL_STEP],
        root,
        PROBE_TRUST_ERRORS=str(errors),
        PROBE_TRUST_WARNINGS=str(warnings),
    )

    assert result.conclusion == conclusion, result.output
    if unwritable:
        # As before, an unwritable report fails the step, which skips the secret scan.
        assert result.steps[TRUST_STEP] == "failure", result.output
        # GNU tee prefixes its message with `tee: `; the hosted runner's tee does not.
        assert "trust-conformance.json: Is a directory" in result.output
        assert result.outputs.get("trust_conformance", {}) == {}
        assert TRUST_FAILED not in result.output
        return
    # Enforcing errors leave the step passing, as before, so that the secret scan runs.
    assert result.steps[TRUST_STEP] == "success", result.output
    if errors:
        assert result.outputs["trust_conformance"] == {"status": "1"}
    else:
        assert result.outputs.get("trust_conformance", {}) in ({}, {"status": "0"})
    assert (TRUST_FAILED + " 1" in result.output) == bool(errors), result.output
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


FAILED_LINE = "FAILED tests/benchmarks/test_gate_probe.py::test_probe"
REGRESSED = "Field 'mean' has failed PercentageRegressionCheck: 6.000000000 > 5.000000000"
GROUP = "::group::Full output of the comparison run\n"
END_GROUP = "::endgroup::\n"
LOAD_FAILURE = "--benchmark-compare-fail requires valid --benchmark-compare"
CANT_COMPARE = "Can't compare. No benchmark files in"


@pytest.mark.parametrize(
    ("baseline", "values", "status", "expected"),
    [
        pytest.param(None, {}, None, [SKIP_NOTE], id="missing-baseline"),
        pytest.param("valid", {"PROBE_DURATION": "104"}, 0, [], id="below-5-percent"),
        pytest.param("valid", {"PROBE_DURATION": "105"}, 0, [], id="exactly-5-percent"),
        pytest.param(
            "valid",
            {"PROBE_DURATION": "106"},
            1,
            ["Performance has regressed:", REGRESSED, REGRESSION_ERROR],
            id="above-5-percent",
        ),
        # pytest-benchmark compares only the benchmarks that the baseline has.
        pytest.param("renamed", {"PROBE_DURATION": "106"}, 0, [], id="benchmark-not-in-baseline"),
        pytest.param(
            "valid",
            {"PROBE_FAIL": "1"},
            1,
            [FAILED_LINE, "probe failure requested"],
            id="pytest-error",
        ),
        pytest.param(
            "valid",
            {"PROBE_IMPORT_ERROR": "1"},
            2,
            ["ERROR tests/benchmarks/test_gate_probe.py"],
            id="collection-error",
        ),
        pytest.param(
            "valid",
            {"PROBE_DURATION": "106", "PROBE_FAIL": "1"},
            1,
            [FAILED_LINE, REGRESSED, REGRESSION_ERROR],
            id="regression-and-pytest-error",
        ),
        # pytest-benchmark's loader reports a baseline it cannot load and exits 4.
        pytest.param("not-json", {}, 4, ["Failed to load", LOAD_FAILURE], id="baseline-load-error"),
        pytest.param(
            "not-json",
            {"PROBE_FAIL": "1"},
            4,
            ["Failed to load", LOAD_FAILURE, FAILED_LINE],
            id="baseline-load-error-and-pytest-error",
        ),
        pytest.param("no-machine-info", {}, 3, ["INTERNALERROR"], id="internal-error"),
        # With no benchmark run, pytest-benchmark warns about a baseline it
        # cannot load and exits 0; the step records a failure.
        pytest.param(
            "not-json",
            {"PROBE_SKIP": "1"},
            1,
            ["Failed to load", CANT_COMPARE, UNLOADED],
            id="baseline-load-error-without-benchmarks",
        ),
        pytest.param("valid", {"PROBE_SKIP": "1"}, 0, [], id="no-benchmarks-valid-baseline"),
        pytest.param(
            "valid",
            {"PROBE_OUTPUT": "unwritable-json"},
            1,
            [],
            id="unwritable-benchmark-json",
        ),
    ],
)
def test_regression_step_reports_each_outcome(
    tmp_path: Path,
    baseline_json: bytes,
    baseline: str | None,
    values: dict[str, str],
    status: int | None,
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
    if values.get("PROBE_OUTPUT") == "unwritable-json":
        (root / "benchmark.json").mkdir()
    if values.get("PROBE_SKIP") == "1":
        # The benchmarks skip, as a failed `importorskip` makes them, and another test passes.
        (root / "tests" / "benchmarks" / "test_gate_plain.py").write_text(
            "def test_plain():\n    pass\n", encoding="utf-8"
        )

    result = _run_gate_steps(
        _benchmarks_workflow(), "benchmark", [REGRESSION_STEP, BENCHMARK_FINAL_STEP], root, **values
    )

    # The comparison step passes, as before, so that the PR comment runs; the
    # last step of the job fails it on a failed comparison run.
    assert result.steps[REGRESSION_STEP] == "success", result.output
    assert result.conclusion == ("success" if not status else "failure"), result.output
    if status is None:
        assert result.outputs.get("comparison", {}) == {}
        assert not (root / "benchmark.json").exists()
    elif status == 0:
        assert result.outputs.get("comparison", {}) in ({}, {"status": "0"})
        assert "Comparing against baseline..." in result.output
    else:
        assert result.outputs["comparison"] == {"status": str(status)}
        assert "Comparing against baseline..." in result.output
    if status:
        expected = [*expected, f"{COMPARISON_FAILED} {status};"]
    if status and UNLOADED not in expected:
        expected = [*expected, f"{RUN_ERROR} {status};"]
    for text in expected:
        assert text in result.output, (text, result.output)
    # Only a regression that pytest-benchmark reports is called one.
    for text in ALL_ERRORS:
        if not any(text in shown for shown in expected):
            assert text not in result.output, (text, result.output)
    assert (GROUP in result.output) == bool(status)
    if status:
        # The whole run is in the log, not only its last 20 lines.
        shown, group = result.output.split(GROUP)
        full = group.split(END_GROUP)[0]
        last = shown.split("Comparing against baseline...\n")[1]
        assert full.endswith(last) and len(full.splitlines()) >= len(last.splitlines())
        for text in expected:
            if not text.startswith("::error::"):
                assert text in full, (text, full)
    elif status == 0:
        # pytest-benchmark writes no report when no benchmark ran.
        assert (root / "benchmark.json").is_file() == (values.get("PROBE_SKIP") != "1")
        assert CANT_COMPARE not in result.output


def test_repository_configuration_does_not_narrow_the_benchmark_runs(tmp_path: Path) -> None:
    # The probes above run one probe file under the repository's pytest
    # configuration. The real runs collect tests/benchmarks/ under it, so an
    # ignore list, a conftest hook or `addopts` there that drops a benchmark
    # would pass the probes: the real collection must match one that reads
    # no repository configuration.
    empty = tmp_path / "pytest.ini"
    empty.write_text("[pytest]\n", encoding="utf-8")

    def collected(*options: str) -> list[str]:
        process = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/benchmarks/", "--collect-only", "-q"]
            + ["-p", "no:cacheprovider", *options],
            cwd=ROOT,
            env=_probe_env(),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        assert process.returncode == 0, process.stdout + process.stderr
        return sorted(line for line in process.stdout.splitlines() if "::" in line)

    configured = collected()
    plain = collected("--noconftest", "-c", str(empty), "--rootdir", str(ROOT))

    assert configured, "no benchmarks collected"
    assert configured == plain
