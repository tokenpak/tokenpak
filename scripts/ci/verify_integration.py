#!/usr/bin/env python3
"""Fail closed on incomplete integration jobs or a lowered coverage floor."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Mapping

import yaml

JOB_NAMES = ("integration", "chaos", "coverage-gate")
WORKFLOW_PATH = ".github/workflows/integration.yml"
COVERAGE_STEP = "Full test suite with combined coverage"
MINIMUM_FLOOR = Decimal("56")


def verify_results(results: Mapping[str, str]) -> list[str]:
    """Missing, skipped, cancelled and failed jobs are all failures."""
    return [
        f"{job}: expected explicit success, got {results.get(job)!r}"
        for job in JOB_NAMES
        if results.get(job) != "success"
    ]


def coverage_floor(source: str) -> Decimal:
    """Read the literal pytest floor from the coverage job, never execute YAML.

    Keep the accepted command shape deliberately narrow: changes to how the
    floor is supplied must update this verifier rather than evade the ratchet.
    This also reads the pre-verifier workflow on the trusted base branch.
    """
    try:
        workflow = yaml.safe_load(source)
        job = workflow["jobs"]["coverage-gate"]
        steps = [step for step in job["steps"] if step.get("name") == COVERAGE_STEP]
        if len(steps) != 1:
            raise ValueError("expected one combined coverage step")
        step = steps[0]
        # The literal command is only meaningful in its expected context.
        # Pin the existing absence of overrides, including inherited defaults;
        # new context must be reviewed here instead of silently changing pytest.
        for scope, config, keys in (
            ("workflow", workflow, ("env", "defaults")),
            ("coverage job", job, ("env", "defaults")),
            ("coverage step", step, ("env", "shell", "working-directory")),
        ):
            if any(key in config for key in keys):
                raise ValueError(f"unexpected execution context override in {scope}")
        if job.get("continue-on-error") or step.get("continue-on-error") or step.get("if"):
            raise ValueError("coverage must be enforced unconditionally within the job")
        command = step["run"].replace("\\\n", "").strip()
        if any(char in command for char in "\n;&|`$"):
            raise ValueError("coverage must use a single literal pytest command")
        args = shlex.split(command)
        expected = [
            "pytest",
            "tests/",
            "-q",
            "--tb=short",
            "--cov=tokenpak",
            "--cov-report=xml:coverage-combined.xml",
            "--cov-report=term-missing",
            "--cov-precision=12",
        ]
        if args[:-1] != expected:
            raise ValueError("expected the exact unfiltered full-suite coverage command")
        if not re.fullmatch(r"--cov-fail-under=[0-9]+(?:\.[0-9]+)?", args[-1]):
            raise ValueError("expected exactly one literal numeric coverage floor")
        floor = Decimal(args[-1].split("=", 1)[1])
        if not 0 <= floor <= 100:
            raise ValueError("coverage floor must be between 0 and 100")
        return floor
    except (yaml.YAMLError, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"missing or malformed coverage configuration: {exc}") from exc


def check_ratchet(current_source: str, base_source: str) -> tuple[Decimal, Decimal]:
    current = coverage_floor(current_source)
    base = coverage_floor(base_source)
    if current < MINIMUM_FLOOR:
        raise ValueError(f"coverage floor {current} is below the minimum {MINIMUM_FLOOR}")
    if current < base:
        raise ValueError(f"coverage floor decreased from trusted base {base} to {current}")
    return current, base


def trusted_base_workflow(env: Mapping[str, str]) -> str:
    """Use the event's base-repository commit, never a PR-controlled branch name.

    Checkout fetch-depth: 0 makes the base commit available. Missing history,
    first-push zero SHAs and unavailable workflows fail closed; no fallback to
    the candidate's floor is allowed. All context is data in subprocess argv.
    """
    event = env.get("EVENT_NAME")
    if event == "pull_request":
        sha = env.get("PR_BASE_SHA", "")
    elif event == "push":
        sha = env.get("PUSH_BEFORE_SHA", "")
    else:
        raise ValueError("cannot establish trusted coverage base for this event")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha) or sha == "0" * 40:
        raise ValueError("trusted base SHA is missing or malformed")
    try:
        kind = subprocess.check_output(
            ["git", "cat-file", "-t", sha], text=True, stderr=subprocess.PIPE
        )
        if kind.strip() != "commit":
            raise ValueError("trusted base SHA does not identify a commit")
        return subprocess.check_output(
            ["git", "show", f"{sha}:{WORKFLOW_PATH}"], text=True, stderr=subprocess.PIPE
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("trusted base commit or coverage workflow is unavailable") from exc


def main() -> int:
    results = {
        job: os.environ.get("RESULT_" + job.upper().replace("-", "_"), "") for job in JOB_NAMES
    }
    errors = verify_results(results)
    floors = {}
    try:
        current, base = check_ratchet(
            Path(WORKFLOW_PATH).read_text(encoding="utf-8"), trusted_base_workflow(os.environ)
        )
        floors = {"current": str(current), "base": str(base)}
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    # JSON escapes untrusted values rather than emitting workflow commands.
    print(
        json.dumps(
            {"ok": not errors, "results": results, "floors": floors, "errors": errors}, indent=2
        )
    )
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
