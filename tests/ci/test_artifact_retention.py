# SPDX-License-Identifier: Apache-2.0
"""Reports and logs of a run are kept for 30 days at most. The files of a release stay longer."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
# The files that a release gives to its next jobs. A job can run again later.
RELEASE_FILES = {("release.yml", name) for name in ("dist", "checksums", "artifact-docs-manifest")}
# Still kept for the default time of the repository.
LATER = {
    ("ci.yml", "coverage-tier1"),
    ("python-unit.yml", "coverage-tier1"),
    ("integration.yml", "coverage-integration-${{ matrix.python-version }}"),
    ("integration.yml", "coverage-chaos-${{ matrix.python-version }}"),
    ("integration.yml", "coverage-combined"),
    ("macos-smoke.yml", "upgrade-rehearsal-${{ runner.os }}-py${{ matrix.python-version }}"),
}


def _uploads() -> dict[tuple[str, str], dict]:
    found = {}
    for path in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/upload-artifact@"):
                    inputs = step["with"]
                    assert (path.name, inputs["name"]) not in found
                    found[path.name, inputs["name"]] = inputs
    return found


def _too_long(inputs: dict) -> bool:
    days = inputs.get("retention-days")
    return type(days) is not int or not 1 <= days <= 30


def test_reports_are_kept_for_30_days_at_most() -> None:
    uploads = _uploads()
    assert RELEASE_FILES <= set(uploads)
    too_long = {key for key, inputs in uploads.items() if _too_long(inputs)}
    assert too_long - LATER == RELEASE_FILES


@pytest.mark.parametrize("days", [None, 0, 31, 90, "30", "${{ vars.DAYS }}"])
def test_another_time_is_found(days) -> None:
    assert _too_long({} if days is None else {"retention-days": days})
