# SPDX-License-Identifier: Apache-2.0
"""The Windows launcher artifact names the merge commit and the pull request head."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._steps import NO_OUTPUTS, refusing_step

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/windows-launcher-smoke.yml"
BUILD = "      - name: Build wheel from checked-out commit\n"
UPLOAD = "      - name: Upload wheel and native execution evidence\n"
RECORD = "if ($env:PR_HEAD_SHA) { $env:PR_HEAD_SHA | Out-File dist/pr-head-sha.txt }"
SOURCE = "git rev-parse HEAD | Out-File dist/source-sha.txt"


def _load(text: str) -> dict:
    return yaml.load(text, Loader=yaml.BaseLoader)


def _assert_artifact_contract(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "permissions", "concurrency", "jobs"}
    assert workflow["on"]["pull_request"] == ""
    job = workflow["jobs"]["windows-launchers"]
    assert job["runs-on"] == "windows-latest"
    assert job["strategy"] == {
        "fail-fast": "false",
        "matrix": {"python-version": ["3.11", "3.12", "3.13"]},
    }
    assert set(job) == {"name", "runs-on", "timeout-minutes", "strategy", "defaults", "steps"}
    assert job["defaults"] == {"run": {"shell": "pwsh"}}
    checkout, refuse, setup, build, *others, upload = job["steps"]
    assert refuse == refusing_step("dist", shell="bash")
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout == {"uses": checkout["uses"], "with": {"persist-credentials": "false"}}
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup["uses"])
    assert set(build) == {"name", "env", "run"}
    assert build["env"] == {"PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}"}
    lines = [line for line in build["run"].splitlines() if not line.lstrip().startswith("#")]
    assert lines[-3:] == [SOURCE, "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }", RECORD]
    assert build["run"].count("PR_HEAD_SHA") == 2
    # No later step changes the two records before the upload.
    assert not [step for step in others if re.search(r"-sha\.txt|uses", str(step))]
    assert re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", upload["uses"])
    assert upload == {
        "name": "Upload wheel and native execution evidence",
        "if": f"always() && {NO_OUTPUTS}",
        "uses": upload["uses"],
        "with": {
            "name": "windows-launchers-py${{ matrix.python-version }}",
            "path": "dist/",
            "if-no-files-found": "warn",
            "retention-days": "14",
        },
    }


def test_artifact_records_the_pull_request_head() -> None:
    _assert_artifact_contract(_load(WORKFLOW.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (RECORD, ""),
        ("['3.11', '3.12', '3.13']", "['3.11', '3.13']"),
        ("windows-latest", "ubuntu-latest"),
        (RECORD, "git rev-parse HEAD | Out-File dist/pr-head-sha.txt"),
        (SOURCE, "$env:PR_HEAD_SHA = $null\n          " + SOURCE),
        ("github.event.pull_request.head.sha", "github.sha"),
        (BUILD, BUILD + "        continue-on-error: true\n"),
        (BUILD, BUILD + "        if: github.event_name == 'push'\n"),
        ("        shell: pwsh\n", "        shell: pwsh -command \". '{0}'; exit 0\"\n"),
        ("persist-credentials: false", "persist-credentials: false\n          ref: main"),
        (UPLOAD, "      - run: Remove-Item dist/pr-head-sha.txt\n" + UPLOAD),
        ("          path: dist/\n", "          path: dist/*.whl\n"),
        ("  pull_request:\n", "  pull_request:\n    paths: [docs/**]\n"),
    ],
)
def test_artifact_contract_rejects_a_lost_record(old: str, new: str) -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert old in source
    with pytest.raises(AssertionError):
        _assert_artifact_contract(_load(source.replace(old, new, 1)))


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell 7")
@pytest.mark.parametrize("sha", ["", "a" * 40])
def test_record_exists_only_for_a_pull_request(tmp_path, sha) -> None:
    (tmp_path / "dist").mkdir()
    subprocess.run(
        ["pwsh", "-NoProfile", "-Command", f"$env:PR_HEAD_SHA = '{sha}'\n{RECORD}"],
        cwd=tmp_path,
        check=True,
        timeout=25,
    )
    record = tmp_path / "dist/pr-head-sha.txt"
    assert record.is_file() == bool(sha)
    if sha:
        assert record.read_text(encoding="utf-8").strip() == sha
