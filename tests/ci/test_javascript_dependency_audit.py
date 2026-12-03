"""Contracts for the scheduled npm audit and its severity threshold."""

import gzip
import json
import shlex
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml

from scripts.ci.classify_changes import ChangedPath, classify_changes, github_outputs

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/javascript-dependency-audit.yml"
PACKAGE_DIRECTORIES = ("sdk", "packages/tokenpak-js")


@pytest.fixture
def workflow():
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_schedule_runs_both_lockfiles_without_javascript_changes(workflow):
    summary = classify_changes([ChangedPath("M", "README.md")])
    assert github_outputs(summary)["run_javascript_sdk"] == "false"
    assert workflow["on"]["schedule"][0]["cron"]
    assert "paths" not in workflow["on"]["schedule"][0]
    job = workflow["jobs"]["audit"]
    assert "if" not in job
    assert "needs" not in job
    assert job["strategy"]["fail-fast"] == "false"
    assert tuple(job["strategy"]["matrix"]["package-directory"]) == PACKAGE_DIRECTORIES
    assert job["defaults"]["run"]["working-directory"] == "${{ matrix.package-directory }}"
    assert "continue-on-error" not in job
    assert "continue-on-error" not in job["steps"][-1]
    for directory in PACKAGE_DIRECTORIES:
        assert (ROOT / directory / "package-lock.json").is_file()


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
