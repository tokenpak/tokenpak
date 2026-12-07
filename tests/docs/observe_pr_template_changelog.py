# SPDX-License-Identifier: Apache-2.0
"""Require the anchor tests to pass in the normal docs pytest run."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
DOCS_ARGS = (
    "tests/docs/",
    "tests/benchmarks/test_headline_claim.py",
    "-q",
    "--tb=short",
    "--continue-on-collection-errors",
)
LINK_MODULE = "tests/docs/test_pr_template_changelog_links.py"
REQUIRED = (
    f"{LINK_MODULE}::test_changelog_guidance_link_opens_its_heading[CONTRIBUTING.md#submitting-changes]",
    f"{LINK_MODULE}::test_changelog_guidance_link_opens_its_heading[AGENTS.md#changelog-entries]",
    f"{LINK_MODULE}::test_every_same_repository_link_in_the_template_resolves",
)
PASS_REPORTS = [[stage, "passed", False] for stage in ("setup", "call", "teardown")]


class Evidence:
    def __init__(self):
        self.selected = []
        self.reports = {node: [] for node in REQUIRED}

    def pytest_collection_finish(self, session):
        self.selected = [item.nodeid for item in session.items if item.nodeid in REQUIRED]

    def pytest_runtest_logreport(self, report):
        if report.nodeid in self.reports:
            self.reports[report.nodeid].append(
                [report.when, report.outcome, hasattr(report, "wasxfail")]
            )


def run_pytest(path: Path) -> int:
    # Match the import path of `python -m pytest` from the repository root.
    sys.path[0] = str(ROOT)
    import pytest

    evidence = Evidence()
    status = pytest.main(list(DOCS_ARGS), plugins=[evidence])
    if status:
        return int(status)
    with path.open("x", encoding="utf-8") as stream:
        json.dump([sorted(evidence.selected), evidence.reports], stream)
    return 0


def read_evidence(path: Path) -> None:
    def unique_keys(pairs):
        mapping = dict(pairs)
        if len(mapping) != len(pairs):
            raise ValueError("duplicate evidence keys")
        return mapping

    receipt = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(receipt, list) or len(receipt) != 2:
        raise ValueError("invalid evidence structure")
    selected, reports = receipt
    if selected != sorted(REQUIRED):
        raise ValueError(f"expected each required anchor test once, selected {selected!r}")
    if not isinstance(reports, dict) or reports.keys() != set(REQUIRED):
        raise ValueError("invalid set of required anchor reports")
    for node, phases in reports.items():
        # Compare JSON to distinguish a boolean from a numerically equal value.
        if json.dumps(phases) != json.dumps(PASS_REPORTS):
            raise ValueError(
                f"{node} did not pass setup, call and teardown exactly once: {phases!r}"
            )


def observe() -> int:
    with TemporaryDirectory(prefix="changelog-evidence-") as directory:
        path = Path(directory) / "pytest.json"
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--pytest-child", str(path)],
            cwd=ROOT,
        )
        if child.returncode < 0 and os.name == "posix":
            number = -child.returncode
            if number != signal.SIGKILL and number != signal.SIGSTOP:
                signal.signal(number, signal.SIG_DFL)
            os.kill(os.getpid(), number)
        if child.returncode:
            return child.returncode
        read_evidence(path)
    print("All required PR template changelog tests passed.")
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 1:
            sys.exit(observe())
        if len(sys.argv) == 3 and sys.argv[1] == "--pytest-child":
            sys.exit(run_pytest(Path(sys.argv[2])))
        sys.exit("usage: python tests/docs/observe_pr_template_changelog.py")
    except (OSError, ValueError, RecursionError) as error:
        sys.exit(f"PR template changelog execution evidence: {error}")
