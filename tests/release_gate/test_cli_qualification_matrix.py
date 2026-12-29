# SPDX-License-Identifier: Apache-2.0
"""The CLI qualification script stops on an incomplete setup and records real outcomes."""

import os
import subprocess
from pathlib import Path

import pytest

from tests.ci._bash import workflow_bash

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/release/cli_qualification/run-matrix.sh"
BASH = workflow_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")
CLIENT = "venv-client/bin/tokenpak"
GUARD = "guard/sitecustomize.py"


@pytest.fixture
def work(tmp_path) -> Path:
    root = tmp_path / "work dir"
    for name in ("venv-client/bin", "guard", "home/.tokenpak", "evidence"):
        (root / name).mkdir(parents=True)
    (root / GUARD).touch()
    _client(root, "exit 0")
    return root


def _client(root: Path, body: str) -> None:
    client = root / CLIENT
    client.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8", newline="\n")
    client.chmod(0o755)


def _run(work: str, phase: str = "A", cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, SCRIPT.as_posix(), *phase.split()],
        cwd=cwd,
        env={**os.environ, "QUAL_WORK": work},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(("phase", "cases"), [("A", 5), ("B", 4)])
def test_a_complete_phase_records_every_case(work, phase, cases) -> None:
    _client(work, 'echo "$*"; [ "$1" != activate ]')
    # A relative path with a space, from the directory of the caller.
    result = _run(work.name, phase, cwd=work.parent)
    assert result.returncode == 0, result.stderr
    lines = (work / "evidence/matrix.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == cases
    assert [line.split()[1] for line in lines if " activate " in line] == ["exit=1"]
    assert (work / f"evidence/{phase}{2 if phase == 'B' else 1}-version.out").read_text(
        encoding="utf-8"
    ).strip() == "--version"
    marks = (work / "evidence/sentinels.txt").read_text(encoding="utf-8").splitlines()
    assert [mark.split()[0] for mark in marks] == ["before", f"after-{phase}"]
    assert all(len(part) == 64 for mark in marks for part in mark.split()[1:])


@pytest.mark.parametrize("missing", [CLIENT, GUARD, "home/.tokenpak", "evidence"])
def test_a_missing_part_stops_before_the_first_case(work, missing) -> None:
    path = work / missing
    path.rmdir() if path.is_dir() else path.unlink()
    result = _run(work.as_posix())
    assert result.returncode == 1
    assert missing in result.stderr and "Set up step" in result.stderr
    assert result.stdout == ""
    assert not (work / "evidence/matrix.txt").exists()


@pytest.mark.parametrize("value", ["", "does-not-exist"])
def test_a_bad_work_directory_is_named(value, tmp_path) -> None:
    result = _run(value, cwd=tmp_path)
    assert result.returncode == 1
    assert "QUAL_WORK" in result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("phase", ["", "a", "C"])
def test_an_unknown_phase_runs_no_case(work, phase) -> None:
    result = _run(work.as_posix(), phase)
    assert result.returncode == 2
    assert "usage" in result.stderr
    assert not (work / "evidence/matrix.txt").exists()


@pytest.mark.parametrize("name", ["matrix.txt", "sentinels.txt", "A2-license-json.out"])
def test_evidence_that_cannot_be_written_fails(work, name) -> None:
    (work / "evidence" / name).mkdir()
    result = _run(work.as_posix())
    assert result.returncode == 1
    assert name in result.stderr
    assert "exit=1" not in result.stdout


def test_a_client_that_does_not_start_fails_the_phase(work) -> None:
    _client(work, "exit 127")
    result = _run(work.as_posix())
    assert result.returncode == 1
    assert "did not start" in result.stderr
    assert (work / "evidence/matrix.txt").read_text(encoding="utf-8").count("ERROR ") == 5
