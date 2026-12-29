"""Contracts for the scheduled npm audit and its severity threshold."""

import gzip
import json
import re
import shlex
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from os.path import lexists
from pathlib import Path
from threading import Thread

import pytest
import yaml

from scripts.ci.classify_changes import ChangedPath, classify_changes, github_outputs

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/javascript-dependency-audit.yml"
PACKAGE_DIRECTORIES = ("sdk", "packages/tokenpak-js")
LOCKFILES = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock"}
AUDIT_COMMAND = "npm audit --package-lock-only --include=dev --audit-level=high"
AUDIT_NAME = "Audit production and development dependencies"
AUDIT_STEP = f"      - name: {AUDIT_NAME}\n"


@pytest.fixture
def workflow():
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_schedule_runs_both_lockfiles_without_javascript_changes(workflow):
    summary = classify_changes([ChangedPath("M", "README.md")])
    assert github_outputs(summary)["run_javascript_sdk"] == "false"
    _assert_audit_topology(workflow)
    _assert_audit_inputs(ROOT)


def _assert_audit_topology(workflow):
    steps = workflow["jobs"]["audit"]["steps"]
    checkout, setup_node = steps[0]["uses"], steps[1]["uses"]
    assert re.fullmatch(r"actions/checkout@[0-9a-fA-F]{40}", checkout)
    assert re.fullmatch(r"actions/setup-node@[0-9a-fA-F]{40}", setup_node)
    assert workflow == {
        "name": "JavaScript dependency audit",
        "on": {"schedule": [{"cron": "23 10 * * *"}], "workflow_dispatch": ""},
        "permissions": {"contents": "read"},
        "jobs": {
            "audit": {
                "name": "JavaScript dependency audit (${{ matrix.package-directory }})",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": "10",
                "strategy": {
                    "fail-fast": "false",
                    "matrix": {"package-directory": list(PACKAGE_DIRECTORIES)},
                },
                "defaults": {"run": {"working-directory": "${{ matrix.package-directory }}"}},
                "steps": [
                    {"uses": checkout, "with": {"persist-credentials": "false"}},
                    {
                        "uses": setup_node,
                        "with": {"node-version": "22.18.0", "package-manager-cache": "false"},
                    },
                    {"name": AUDIT_NAME, "run": AUDIT_COMMAND},
                ],
            },
        },
    }


def _assert_audit_inputs(root):
    for directory in PACKAGE_DIRECTORIES:
        package = root / directory
        assert (package / "package-lock.json").is_file()
        for filename in (".npmrc", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock"):
            path = package / filename
            assert not lexists(path), path


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        pytest.param(AUDIT_COMMAND, AUDIT_COMMAND + " || true", id="or-true"),
        pytest.param(AUDIT_COMMAND, AUDIT_COMMAND + "; exit 0", id="exit-zero"),
        pytest.param(AUDIT_COMMAND, AUDIT_COMMAND + " --omit=dev", id="omit-dev"),
        pytest.param(AUDIT_COMMAND, AUDIT_COMMAND + " --audit-level=none", id="audit-level"),
        pytest.param(AUDIT_COMMAND, AUDIT_COMMAND.replace(" --include=dev", ""), id="missing-flag"),
        pytest.param(AUDIT_STEP, AUDIT_STEP + "        continue-on-error: true\n", id="step-mask"),
        pytest.param("  audit:\n", "  audit:\n    continue-on-error: true\n", id="job-mask"),
        pytest.param(AUDIT_STEP, AUDIT_STEP + "        if: ${{ false }}\n", id="step-condition"),
        pytest.param(AUDIT_STEP, AUDIT_STEP + "        shell: bash {0}\n", id="step-shell"),
        pytest.param(
            AUDIT_STEP, AUDIT_STEP + "        working-directory: sdk\n", id="step-directory"
        ),
        pytest.param(
            AUDIT_STEP, AUDIT_STEP + "        env: {NPM_CONFIG_OMIT: dev}\n", id="step-env"
        ),
        pytest.param("  audit:\n", "  audit:\n    env: {NPM_CONFIG_OMIT: dev}\n", id="job-env"),
        pytest.param("jobs:\n", "env: {NPM_CONFIG_OMIT: dev}\njobs:\n", id="workflow-env"),
        pytest.param(
            "working-directory: ${{ matrix.package-directory }}",
            "working-directory: sdk",
            id="job-directory",
        ),
        pytest.param("      run:\n", "      run:\n        shell: bash {0}\n", id="job-shell"),
        pytest.param(
            "jobs:\n",
            "defaults: {run: {shell: 'bash {0}', working-directory: sdk}}\njobs:\n",
            id="workflow-defaults",
        ),
        pytest.param("ubuntu-latest", "windows-latest", id="runner"),
        pytest.param("  audit:\n", "  audit:\n    container: node:22\n", id="container"),
        pytest.param("  audit:\n", "  audit:\n    concurrency: shared\n", id="concurrency"),
        pytest.param("[sdk, packages/tokenpak-js]", "[sdk]", id="matrix-drop"),
        pytest.param("    - cron:", "    - paths: [sdk/**]\n      cron:", id="schedule-path"),
        pytest.param("  workflow_dispatch:\n", "", id="manual-trigger"),
        pytest.param("  contents: read", "  contents: write", id="permissions"),
        pytest.param(
            "          persist-credentials: false",
            "          persist-credentials: false\n          ref: other-branch",
            id="checkout-input",
        ),
        pytest.param(
            "          package-manager-cache: false",
            "          package-manager-cache: false\n          registry-url: https://example.invalid",
            id="setup-node-input",
        ),
        pytest.param("actions/checkout@", "other/checkout@", id="checkout-action"),
        pytest.param("actions/setup-node@", "other/setup-node@", id="setup-node-action"),
        pytest.param(
            AUDIT_STEP,
            "      - uses: other/action@" + "a" * 40 + "\n" + AUDIT_STEP,
            id="added-action",
        ),
        pytest.param(
            AUDIT_STEP,
            '      - run: echo NPM_CONFIG_OMIT=dev >> "$GITHUB_ENV"\n' + AUDIT_STEP,
            id="github-env",
        ),
        pytest.param(
            AUDIT_STEP,
            '      - run: echo /tmp/bin >> "$GITHUB_PATH"\n' + AUDIT_STEP,
            id="github-path",
        ),
    ],
)
def test_audit_topology_rejects_workflow_mutations(original, replacement):
    source = WORKFLOW.read_text(encoding="utf-8")
    assert original in source
    mutated = yaml.load(source.replace(original, replacement, 1), Loader=yaml.BaseLoader)
    with pytest.raises(AssertionError):
        _assert_audit_topology(mutated)


@pytest.mark.parametrize("step", [0, 1])
@pytest.mark.parametrize("ref", ["v7", "a" * 39, "g" * 40])
def test_audit_topology_requires_full_commit_sha(workflow, step, ref):
    action = workflow["jobs"]["audit"]["steps"][step]
    action["uses"] = action["uses"].split("@")[0] + "@" + ref
    with pytest.raises(AssertionError):
        _assert_audit_topology(workflow)


def test_audit_topology_accepts_updated_action_shas(workflow):
    for step in workflow["jobs"]["audit"]["steps"][:2]:
        step["uses"] = step["uses"].split("@")[0] + "@" + "a" * 40
    _assert_audit_topology(workflow)


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize(
    "filename", [".npmrc", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock"]
)
def test_audit_inputs_reject_extra_config_or_lockfiles(tmp_path, directory, filename):
    for package in PACKAGE_DIRECTORIES:
        (tmp_path / package).mkdir(parents=True)
        (tmp_path / package / "package-lock.json").touch()
    (tmp_path / directory / filename).touch()
    with pytest.raises(AssertionError, match=re.escape(filename)):
        _assert_audit_inputs(tmp_path)


def _assert_lockfiles_audited(root):
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    lockfiles = {path for path in listed if path.rsplit("/", 1)[-1] in LOCKFILES}
    assert lockfiles == {f"{directory}/package-lock.json" for directory in PACKAGE_DIRECTORIES}


def test_every_committed_lockfile_is_audited():
    _assert_lockfiles_audited(ROOT)


@pytest.mark.parametrize("path", ["package-lock.json", "examples/app/yarn.lock"])
def test_a_lockfile_outside_the_audit_is_reported(tmp_path, path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name in (*(f"{directory}/package-lock.json" for directory in PACKAGE_DIRECTORIES), path):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
        if name == path:
            _assert_lockfiles_audited(tmp_path)
        subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
    with pytest.raises(AssertionError, match=re.escape(path)):
        _assert_lockfiles_audited(tmp_path)


@pytest.mark.parametrize("directory", PACKAGE_DIRECTORIES)
@pytest.mark.parametrize(
    ("severity", "status"), [(None, 0), ("moderate", 0), ("high", 1), ("critical", 1)]
)
def test_npm_audit_severity(workflow, directory, severity, status, tmp_path):
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if npm is None:
        pytest.skip("npm is required to exercise the audit command")

    package = tmp_path / directory
    package.mkdir(parents=True)
    for filename in ("package.json", "package-lock.json"):
        shutil.copyfile(ROOT / directory / filename, package / filename)
    lock = json.loads((package / "package-lock.json").read_text(encoding="utf-8"))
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
            if self.path != "/-/npm/v1/security/advisories/bulk" or version not in payload.get(
                "typescript", []
            ):
                self.send_error(400)
                return
            self.send_json({"typescript": [advisory]} if severity else {})

        def do_GET(self):
            if self.path != "/typescript":
                self.send_error(404)
                return
            self.send_json({"name": "typescript", "versions": {version: {"version": version}}})

    command = shlex.split(workflow["jobs"]["audit"]["steps"][-1]["run"])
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
    assert result.returncode == status, output
    if severity:
        assert "Synthetic audit advisory" in output
        assert f"Severity: {severity}" in output
    else:
        assert "found 0 vulnerabilities" in output
