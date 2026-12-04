"""Contracts for the scheduled npm audit and its severity threshold."""

import gzip
import json
import re
import shlex
import shutil
import subprocess
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from threading import Thread

import pytest
import yaml

from scripts.ci.classify_changes import ChangedPath, classify_changes, github_outputs

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/javascript-dependency-audit.yml"
PACKAGE_DIRECTORIES = ("sdk", "packages/tokenpak-js")
AUDIT_COMMAND = "npm audit --package-lock-only --include=dev --audit-level=high"
DAILY_SCHEDULE = [{"cron": "23 10 * * *"}]
# The lockfiles that `npm audit --package-lock-only` reads, as named by the
# JavaScript surface in scripts/ci/classify_changes.py.
NPM_LOCKFILES = frozenset({"package-lock.json", "npm-shrinkwrap.json"})
# Every JavaScript lockfile name in scripts/release_gate/license_policy_scan.py.
# A committed lockfile of another package manager is not covered by npm audit,
# so it fails the matrix check until the audit can read it.
JAVASCRIPT_LOCKFILES = NPM_LOCKFILES | {"pnpm-lock.yaml", "yarn.lock"}
AUDIT_RUN = f"        run: {AUDIT_COMMAND}\n"
JOB_TIMEOUT = "    timeout-minutes: 10\n"


def _load(text):
    return yaml.load(text, Loader=yaml.BaseLoader)


@pytest.fixture
def workflow():
    return _load(WORKFLOW.read_text(encoding="utf-8"))


def _tracked_files(root):
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git ls-files needs a git checkout")
    return {PurePosixPath(path) for path in listed.split("\0") if path}


def _audit_step(workflow):
    run_steps = [step for step in workflow["jobs"]["audit"]["steps"] if "run" in step]
    assert len(run_steps) == 1, (
        f"The audit job must have exactly one run step, the npm audit: {run_steps}"
    )
    return run_steps[0]


def assert_triggers(workflow):
    triggers = workflow.get("on")
    assert isinstance(triggers, dict), f"Unexpected trigger configuration: {triggers!r}"
    assert triggers.get("schedule") == DAILY_SCHEDULE, (
        f"The audit must keep its daily schedule {DAILY_SCHEDULE}: {triggers.get('schedule')!r}"
    )
    assert "workflow_dispatch" in triggers, "The audit must keep manual dispatch"
    assert set(triggers) == {"schedule", "workflow_dispatch"}, (
        "The only triggers are the daily schedule and manual dispatch, so no push or "
        f"pull_request path filter decides whether the audit runs: {sorted(triggers)}"
    )


def assert_audit_job_always_runs(workflow):
    job = workflow["jobs"]["audit"]
    assert "env" not in workflow, "The audit workflow must not set env"
    assert "env" not in job, "The audit job must not set env"
    for key in ("if", "needs"):
        assert key not in job, f"The audit job must not set {key}, which can skip the audit"
    assert "continue-on-error" not in job, (
        "The audit job must not set continue-on-error, which hides audit failures"
    )
    assert "defaults" not in workflow, "Workflow defaults must not change the audit shell"
    assert job["defaults"] == {"run": {"working-directory": "${{ matrix.package-directory }}"}}, (
        f"Job defaults may only set the working directory: {job['defaults']}"
    )
    strategy = job["strategy"]
    assert strategy["fail-fast"] == "false"
    assert set(strategy["matrix"]) == {"package-directory"}, (
        "Matrix include or exclude entries can drop or change an audited directory: "
        f"{sorted(strategy['matrix'])}"
    )
    assert tuple(strategy["matrix"]["package-directory"]) == PACKAGE_DIRECTORIES, (
        "The npm severity tests must exercise every audited directory"
    )


def assert_audit_step(workflow):
    step = _audit_step(workflow)
    assert step["run"].strip() == AUDIT_COMMAND, (
        f"The audit step must run exactly {AUDIT_COMMAND!r} with no other shell text, "
        f"which can hide its exit status: {step['run']!r}"
    )
    for key in ("if", "continue-on-error"):
        assert key not in step, f"The audit step must not set {key}"
    assert set(step) == {"name", "run"}, (
        f"The audit step must not change how it runs: {sorted(set(step) - {'name', 'run'})}"
    )
    steps = workflow["jobs"]["audit"]["steps"]
    assert len(steps) == 3, "Expected ordered steps: checkout, setup-node, npm audit"
    for setup, (action, inputs) in zip(
        steps[:2],
        (
            ("actions/checkout", {"persist-credentials": "false"}),
            ("actions/setup-node", {"node-version": "22.18.0", "package-manager-cache": "false"}),
        ),
    ):
        assert re.fullmatch(rf"{action}@[0-9a-fA-F]{{40}}", setup.get("uses", "")), (
            f"Expected {action} pinned to a 40-hex commit SHA: {setup}"
        )
        assert setup == {"uses": setup["uses"], "with": inputs}, (
            f"Expected {action} with exact inputs {inputs} and no step overrides: {setup}"
        )
    assert steps[-1] == step, "Expected npm audit as the final step"


def assert_lockfiles_covered(workflow, tracked):
    directories = {
        PurePosixPath(directory)
        for directory in workflow["jobs"]["audit"]["strategy"]["matrix"]["package-directory"]
    }
    lockfiles = sorted(path for path in tracked if path.name in JAVASCRIPT_LOCKFILES)
    assert lockfiles, "git ls-files found no committed JavaScript lockfile"
    missing = [str(path) for path in lockfiles if path.parent not in directories]
    assert not missing, f"Committed JavaScript lockfiles missing from the audit matrix: {missing}"
    locked = {path.parent for path in lockfiles if path.name in NPM_LOCKFILES}
    manifests = {path.parent for path in tracked if path.name == "package.json"}
    unaudited = sorted(str(path) for path in directories - (locked & manifests))
    assert not unaudited, (
        f"Audit matrix directories without a committed package.json and npm lockfile: {unaudited}"
    )
    npm_configs = sorted(
        str(directory / ".npmrc") for directory in directories if directory / ".npmrc" in tracked
    )
    assert not npm_configs, f"Audit directories contain committed npm configuration: {npm_configs}"
    # npm-shrinkwrap.json takes precedence; npm ignores package-lock.json when
    # both exist. Directory membership alone does not prove a lockfile is audited.
    audited = {
        directory: next(
            directory / name
            for name in ("npm-shrinkwrap.json", "package-lock.json")
            if directory / name in tracked
        )
        for directory in directories
    }
    unread = sorted(str(path) for path in set(lockfiles) - set(audited.values()))
    assert not unread, (
        f"Committed lockfiles not read by npm audit (unsupported or shadowed): {unread}"
    )
    return audited


def _assert_repository_lockfiles_covered(workflow):
    assert_lockfiles_covered(workflow, _tracked_files(ROOT))


def test_schedule_runs_both_lockfiles_without_javascript_changes(workflow):
    summary = classify_changes([ChangedPath("M", "README.md")])
    assert github_outputs(summary)["run_javascript_sdk"] == "false"
    assert_triggers(workflow)
    assert_audit_job_always_runs(workflow)


def test_audit_step_runs_the_complete_command(workflow):
    assert_audit_step(workflow)


def test_matrix_covers_every_committed_javascript_lockfile(workflow):
    _assert_repository_lockfiles_covered(workflow)


def _mutation(name, old, new, check, message):
    return pytest.param(old, new, check, message, id=name)


@pytest.mark.parametrize(
    ("old", "new", "check", "message"),
    [
        _mutation(
            "audit-or-true",
            AUDIT_RUN,
            f"        run: {AUDIT_COMMAND} || true\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-semicolon-exit-0",
            AUDIT_RUN,
            f"        run: {AUDIT_COMMAND}; exit 0\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-or-echo",
            AUDIT_RUN,
            f"        run: {AUDIT_COMMAND} || echo audit failed\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-multiline-exit-0",
            AUDIT_RUN,
            f"        run: |\n          set +e\n          {AUDIT_COMMAND}\n          exit 0\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-multiline-warning",
            AUDIT_RUN,
            f"        run: |\n          if ! {AUDIT_COMMAND}; then\n"
            "            echo '::warning::npm audit failed'\n          fi\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-replaced-by-echo",
            AUDIT_RUN,
            "        run: echo audit skipped\n",
            assert_audit_step,
            "must run exactly",
        ),
        _mutation(
            "audit-step-removed",
            "      - name: Audit production and development dependencies\n" + AUDIT_RUN,
            "",
            assert_audit_step,
            "exactly one run step",
        ),
        _mutation(
            "audit-step-continue-on-error",
            AUDIT_RUN,
            AUDIT_RUN + "        continue-on-error: true\n",
            assert_audit_step,
            "must not set continue-on-error",
        ),
        _mutation(
            "audit-step-if-dispatch-only",
            AUDIT_RUN,
            AUDIT_RUN + "        if: github.event_name == 'workflow_dispatch'\n",
            assert_audit_step,
            "must not set if",
        ),
        _mutation(
            "audit-step-if-false",
            AUDIT_RUN,
            AUDIT_RUN + "        if: ${{ false }}\n",
            assert_audit_step,
            "must not set if",
        ),
        _mutation(
            "audit-step-shell-without-errexit",
            AUDIT_RUN,
            AUDIT_RUN + "        shell: bash {0}\n",
            assert_audit_step,
            "must not change how it runs",
        ),
        _mutation(
            "audit-step-env",
            AUDIT_RUN,
            AUDIT_RUN + "        env:\n          NPM_CONFIG_OFFLINE: true\n",
            assert_audit_step,
            "must not change how it runs",
        ),
        _mutation(
            "job-continue-on-error",
            JOB_TIMEOUT,
            JOB_TIMEOUT + "    continue-on-error: true\n",
            assert_audit_job_always_runs,
            "must not set continue-on-error",
        ),
        _mutation(
            "job-if-dispatch-only",
            JOB_TIMEOUT,
            JOB_TIMEOUT + "    if: github.event_name == 'workflow_dispatch'\n",
            assert_audit_job_always_runs,
            "must not set if",
        ),
        _mutation(
            "job-default-shell-without-errexit",
            "        working-directory: ${{ matrix.package-directory }}\n",
            "        working-directory: ${{ matrix.package-directory }}\n        shell: bash {0}\n",
            assert_audit_job_always_runs,
            "may only set the working directory",
        ),
        _mutation(
            "matrix-exclude",
            "        package-directory: [sdk, packages/tokenpak-js]\n",
            "        package-directory: [sdk, packages/tokenpak-js]\n"
            "        exclude:\n          - package-directory: sdk\n",
            assert_audit_job_always_runs,
            "include or exclude",
        ),
        _mutation(
            "schedule-removed",
            "  schedule:\n    - cron: '23 10 * * *'\n",
            "",
            assert_triggers,
            "daily schedule",
        ),
        _mutation(
            "schedule-weekly",
            "'23 10 * * *'",
            "'23 10 * * 1'",
            assert_triggers,
            "daily schedule",
        ),
        _mutation(
            "workflow-dispatch-removed",
            "  workflow_dispatch:\n",
            "",
            assert_triggers,
            "manual dispatch",
        ),
        _mutation(
            "path-filtered-pull-request",
            "  workflow_dispatch:\n",
            "  workflow_dispatch:\n  pull_request:\n    paths: ['sdk/**']\n",
            assert_triggers,
            "path filter",
        ),
    ],
)
def test_contracts_reject_weakened_workflow(old, new, check, message):
    source = WORKFLOW.read_text(encoding="utf-8")
    assert source.count(old) == 1, f"Mutation anchor is not unique: {old!r}"
    check(_load(source))
    with pytest.raises(AssertionError, match=message):
        check(_load(source.replace(old, new)))


@pytest.mark.parametrize("scope", ["workflow", "job"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("NPM_CONFIG_OFFLINE", "true"),
        ("NPM_CONFIG_REGISTRY", "https://registry.example.invalid"),
        ("NPM_CONFIG_USERCONFIG", "/example/npmrc"),
        ("BASH_ENV", "/example/bash-env"),
        ("NODE_OPTIONS", "--require=/example/node-options.cjs"),
    ],
    ids=["npm-offline", "npm-registry", "npm-userconfig", "bash-env", "node-options"],
)
def test_inherited_environment_is_rejected(workflow, scope, key, value):
    assert_audit_job_always_runs(workflow)
    target = workflow if scope == "workflow" else workflow["jobs"]["audit"]
    target["env"] = {key: value}
    with pytest.raises(AssertionError, match=f"{scope}.*env"):
        assert_audit_job_always_runs(workflow)


@pytest.mark.parametrize(
    ("scope", "key", "value", "message"),
    [
        pytest.param(
            "workflow",
            "defaults",
            {"run": {"shell": "bash {0}"}},
            "Workflow defaults",
            id="workflow-defaults",
        ),
        pytest.param("job", "needs", ["other-job"], "must not set needs", id="job-needs"),
    ],
)
def test_inherited_job_controls_are_rejected(workflow, scope, key, value, message):
    assert_audit_job_always_runs(workflow)
    target = workflow if scope == "workflow" else workflow["jobs"]["audit"]
    target[key] = value
    with pytest.raises(AssertionError, match=message):
        assert_audit_job_always_runs(workflow)


@pytest.mark.parametrize(
    "extra_step",
    [
        pytest.param({"uses": "example-org/example-action@" + "a" * 40}, id="remote-action"),
        pytest.param({"uses": "./.github/actions/example"}, id="local-action"),
        pytest.param(
            {
                "uses": "example-org/example-action@" + "a" * 40,
                "with": {"export-environment": "true"},
            },
            id="environment-export-action",
        ),
    ],
)
def test_extra_action_is_rejected(workflow, extra_step):
    assert_audit_step(workflow)
    workflow["jobs"]["audit"]["steps"].insert(2, extra_step)
    with pytest.raises(AssertionError, match="ordered steps"):
        assert_audit_step(workflow)


@pytest.mark.parametrize(
    ("index", "key", "value"),
    [
        pytest.param(0, "ref", "example", id="checkout-ref"),
        pytest.param(0, "repository", "example-org/example", id="checkout-repository"),
        pytest.param(0, "persist-credentials", "true", id="checkout-credentials"),
        pytest.param(1, "registry-url", "https://registry.example.invalid", id="setup-registry"),
        pytest.param(1, "node-version", "20.0.0", id="setup-node-version"),
        pytest.param(1, "package-manager-cache", "true", id="setup-cache"),
    ],
)
def test_setup_input_change_is_rejected(workflow, index, key, value):
    assert_audit_step(workflow)
    workflow["jobs"]["audit"]["steps"][index]["with"][key] = value
    with pytest.raises(AssertionError, match="exact inputs"):
        assert_audit_step(workflow)


@pytest.mark.parametrize("index", [0, 1], ids=["checkout", "setup-node"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("if", "${{ false }}", id="condition"),
        pytest.param("continue-on-error", "true", id="continue-on-error"),
        pytest.param("env", {"NPM_CONFIG_OFFLINE": "true"}, id="env"),
    ],
)
def test_setup_step_override_is_rejected(workflow, index, key, value):
    assert_audit_step(workflow)
    workflow["jobs"]["audit"]["steps"][index][key] = value
    with pytest.raises(AssertionError, match="no step overrides"):
        assert_audit_step(workflow)


def test_setup_actions_accept_updated_shas(workflow):
    for step in workflow["jobs"]["audit"]["steps"][:2]:
        action = step["uses"].split("@")[0]
        step["uses"] = f"{action}@{'0123456789abcdef' * 2}01234567"
    assert_audit_step(workflow)


@pytest.mark.parametrize("index", [0, 1], ids=["checkout", "setup-node"])
@pytest.mark.parametrize("ref", ["v7", "a" * 39, "g" * 40], ids=["tag", "short-sha", "non-hex-sha"])
def test_setup_action_requires_full_sha(workflow, index, ref):
    assert_audit_step(workflow)
    step = workflow["jobs"]["audit"]["steps"][index]
    action = step["uses"].split("@")[0]
    step["uses"] = f"{action}@{ref}"
    with pytest.raises(AssertionError, match="40-hex commit SHA"):
        assert_audit_step(workflow)


@pytest.mark.parametrize("index", [0, 1], ids=["checkout", "setup-node"])
def test_setup_action_identity_is_required(workflow, index):
    assert_audit_step(workflow)
    step = workflow["jobs"]["audit"]["steps"][index]
    step["uses"] = "example-org/example-action@" + "a" * 40
    with pytest.raises(AssertionError, match="40-hex commit SHA"):
        assert_audit_step(workflow)


@pytest.mark.parametrize("index", [0, 1], ids=["checkout", "setup-node"])
def test_required_setup_action_cannot_be_removed(workflow, index):
    assert_audit_step(workflow)
    del workflow["jobs"]["audit"]["steps"][index]
    with pytest.raises(AssertionError, match="ordered steps"):
        assert_audit_step(workflow)


@pytest.mark.parametrize(
    "order", [(1, 0, 2), (0, 2, 1)], ids=["setup-before-checkout", "audit-before-setup"]
)
def test_audit_step_order_is_required(workflow, order):
    assert_audit_step(workflow)
    steps = workflow["jobs"]["audit"]["steps"]
    steps[:] = [steps[index] for index in order]
    with pytest.raises(AssertionError, match="40-hex commit SHA"):
        assert_audit_step(workflow)


def _assert_matrix_drop_rejected(workflow, root, directory):
    tracked = _tracked_files(root)
    audited = assert_lockfiles_covered(workflow, tracked)
    dropped_lockfile = str(audited[PurePosixPath(directory)])
    weakened = deepcopy(workflow)
    weakened["jobs"]["audit"]["strategy"]["matrix"]["package-directory"].remove(directory)
    message = f"Committed JavaScript lockfiles missing from the audit matrix: {[dropped_lockfile]}"
    with pytest.raises(AssertionError) as failure:
        assert_lockfiles_covered(weakened, tracked)
    assert str(failure.value).splitlines()[0] == message


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
def test_matrix_drop_reports_active_lockfile(workflow, directory):
    """Regression: matrix-drop diagnostics must follow the active npm lockfile."""
    _assert_matrix_drop_rejected(workflow, ROOT, directory)


@pytest.fixture
def repository(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required to discover committed lockfiles")

    def commit(*paths):
        for path in paths:
            target = tmp_path / path
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("{}\n", encoding="utf-8")
        for args in (
            ("add", "--", *paths),
            (
                "-c",
                "user.name=Audit fixture",
                "-c",
                "user.email=audit-fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--quiet",
                "--no-verify",
                "--message",
                "fixture",
            ),
        ):
            subprocess.run([git, "-C", str(tmp_path), *args], check=True, capture_output=True)

    subprocess.run([git, "init", "--quiet", str(tmp_path)], check=True, capture_output=True)
    commit(
        *(
            f"{directory}/{name}"
            for directory in PACKAGE_DIRECTORIES
            for name in ("package.json", "package-lock.json")
        )
    )
    return tmp_path, commit


def test_fixture_with_only_audited_lockfiles_is_covered(workflow, repository):
    root, _commit = repository
    assert_lockfiles_covered(workflow, _tracked_files(root))


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize(
    "config",
    ["offline=true\n", "registry=https://registry.example.invalid\n"],
    ids=["offline", "registry"],
)
def test_tracked_project_npmrc_is_rejected(workflow, repository, directory, config):
    root, commit = repository
    npmrc = f"{directory}/.npmrc"
    (root / npmrc).write_text(config, encoding="utf-8")
    assert_lockfiles_covered(workflow, _tracked_files(root))
    commit(npmrc)
    with pytest.raises(AssertionError, match=f"committed npm configuration.*{re.escape(npmrc)}"):
        assert_lockfiles_covered(workflow, _tracked_files(root))


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
def test_matrix_directory_needs_a_tracked_package_manifest(workflow, repository, directory):
    root, _commit = repository
    manifest = f"{directory}/package.json"
    subprocess.run(
        ["git", "-C", str(root), "rm", "--cached", "--quiet", manifest],
        check=True,
        capture_output=True,
    )
    assert (root / manifest).is_file()
    tracked = _tracked_files(root)
    assert PurePosixPath(directory) / "package-lock.json" in tracked
    with pytest.raises(
        AssertionError, match=rf"without a committed .*\['{re.escape(directory)}'\]"
    ):
        assert_lockfiles_covered(workflow, tracked)


@pytest.mark.parametrize("lockfile", sorted(JAVASCRIPT_LOCKFILES))
def test_new_committed_lockfile_must_join_the_matrix(workflow, repository, lockfile):
    root, commit = repository
    commit(f"examples/web/{lockfile}")
    with pytest.raises(
        AssertionError, match=f"missing from the audit matrix.*{re.escape(lockfile)}"
    ):
        assert_lockfiles_covered(workflow, _tracked_files(root))


def test_untracked_and_ignored_lockfiles_do_not_drive_coverage(workflow, repository):
    root, commit = repository
    (root / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    commit(".gitignore")
    for path in ("examples/web/package-lock.json", "ignored/yarn.lock"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("{}\n", encoding="utf-8")
    assert_lockfiles_covered(workflow, _tracked_files(root))


def test_matrix_directory_needs_a_committed_lockfile(workflow, repository):
    root, _commit = repository
    subprocess.run(
        ["git", "-C", str(root), "rm", "--cached", "--quiet", "sdk/package-lock.json"],
        check=True,
        capture_output=True,
    )
    assert (root / "sdk/package-lock.json").is_file()
    with pytest.raises(AssertionError, match=r"without a committed .*\['sdk'\]"):
        assert_lockfiles_covered(workflow, _tracked_files(root))


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize("lockfile", ["pnpm-lock.yaml", "yarn.lock", "npm-shrinkwrap.json"])
def test_extra_lockfile_in_matrix_directory_is_not_covered(
    workflow, repository, directory, lockfile, tmp_path
):
    root, commit = repository
    commit(f"{directory}/{lockfile}")
    unread = "package-lock.json" if lockfile == "npm-shrinkwrap.json" else lockfile
    message = f"not read by npm audit.*{re.escape(directory + '/' + unread)}"
    with pytest.raises(AssertionError, match=message):
        assert_lockfiles_covered(workflow, _tracked_files(root))
    with pytest.raises(AssertionError, match=message):
        _assert_npm_audit_severity(workflow, root, directory, "high", 1, tmp_path / "audit")


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize("lockfile", sorted(NPM_LOCKFILES))
def test_single_npm_lockfile_is_selected(workflow, repository, directory, lockfile):
    root, commit = repository
    if lockfile == "npm-shrinkwrap.json":
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "mv",
                f"{directory}/package-lock.json",
                f"{directory}/{lockfile}",
            ],
            check=True,
            capture_output=True,
        )
        commit(f"{directory}/{lockfile}")
    audited = assert_lockfiles_covered(workflow, _tracked_files(root))
    assert audited[PurePosixPath(directory)] == PurePosixPath(directory) / lockfile
    _assert_matrix_drop_rejected(workflow, root, directory)


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize(
    ("severity", "status"), [(None, 0), ("moderate", 0), ("high", 1), ("critical", 1)]
)
def test_npm_audit_severity(workflow, directory, severity, status, tmp_path):
    _assert_npm_audit_severity(workflow, ROOT, directory, severity, status, tmp_path)


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize("lockfile", sorted(NPM_LOCKFILES))
@pytest.mark.parametrize(
    ("severity", "status"), [(None, 0), ("moderate", 0), ("high", 1), ("critical", 1)]
)
def test_single_npm_lockfile_audit_severity(
    workflow, repository, directory, lockfile, severity, status, tmp_path
):
    root, commit = repository
    package = root / directory
    shutil.copyfile(ROOT / directory / "package.json", package / "package.json")
    source_lock = assert_lockfiles_covered(workflow, _tracked_files(ROOT))[PurePosixPath(directory)]
    lock = json.loads((ROOT / source_lock).read_text(encoding="utf-8"))
    # Make the active lock distinguishable from the repository lockfile.
    lock["packages"]["node_modules/typescript"]["version"] = "5.0.0"
    (package / lockfile).write_text(json.dumps(lock), encoding="utf-8")
    if lockfile == "npm-shrinkwrap.json":
        subprocess.run(
            ["git", "-C", str(root), "rm", "--quiet", f"{directory}/package-lock.json"],
            check=True,
            capture_output=True,
        )
    commit(f"{directory}/package.json", f"{directory}/{lockfile}")
    _assert_npm_audit_severity(workflow, root, directory, severity, status, tmp_path / "audit")


def _assert_npm_audit_severity(workflow, root, directory, severity, status, tmp_path):
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if npm is None:
        pytest.skip("npm is required to exercise the audit command")

    audited = assert_lockfiles_covered(workflow, _tracked_files(root))
    lockfile = audited[PurePosixPath(directory)].name
    package = tmp_path / directory
    package.mkdir(parents=True)
    for filename in ("package.json", lockfile):
        shutil.copyfile(root / directory / filename, package / filename)
    lock = json.loads((package / lockfile).read_text(encoding="utf-8"))
    typescript = lock["packages"]["node_modules/typescript"]
    assert typescript["dev"] is True
    version = typescript["version"]
    advisory = {
        "id": 1,
        "title": "Synthetic audit advisory",
        "url": "https://example.invalid/audit-advisory",
        "severity": severity,
        "vulnerable_versions": version,
    }

    audit_requests = []

    class Registry(BaseHTTPRequestHandler):
        def send_json(self, payload):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            payload = json.loads(body)
            audit_requests.append(payload)
            if self.path != "/-/npm/v1/security/advisories/bulk" or payload.get("typescript") != [
                version
            ]:
                self.send_error(400)
                return
            self.send_json({"typescript": [advisory]} if severity else {})

        def do_GET(self):
            if self.path != "/typescript":
                self.send_error(404)
                return
            self.send_json({"name": "typescript", "versions": {version: {"version": version}}})

    command = shlex.split(_audit_step(workflow)["run"])
    assert command[0] == "npm"
    with ThreadingHTTPServer(("127.0.0.1", 0), Registry) as registry:
        thread = Thread(target=registry.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [
                    npm,
                    *command[1:],
                    f"--registry=http://127.0.0.1:{registry.server_port}",
                    f"--cache={tmp_path / 'cache'}",
                    "--fetch-retries=0",
                    "--no-update-notifier",
                    "--color=false",
                ],
                cwd=package,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            registry.shutdown()
            thread.join()

    output = result.stdout + result.stderr
    assert audit_requests, output
    assert all(payload.get("typescript") == [version] for payload in audit_requests), output
    assert result.returncode == status, output
    if severity:
        assert "Synthetic audit advisory" in output
        assert f"Severity: {severity}" in output
    else:
        assert "found 0 vulnerabilities" in output
