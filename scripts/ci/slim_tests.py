"""Exercise changed test modules with the dependencies used by slim releases."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import PurePosixPath


def select(paths: list[str]) -> list[str]:
    # Keep real OSS assertions even for docs-only PRs or optional-only selections.
    selected = {"tests/ci/test_lossless_contract.py"}
    for name in paths:
        path = PurePosixPath(name)
        if not path.match("test_*.py"):
            continue
        if not path.is_relative_to("tests") or ".." in path.parts or "::" in name:
            raise ValueError("Expected a repository test file")
        # Explicit pytest arguments bypass norecursedirs. Honor the same exclusions
        # as the release discovery pass. Optional modules must still collect.
        if path.parts[1] in {"archive", "_internal"} or any(
            part in {".git", "__pycache__", "dist", "build"} or part.endswith(".egg-info")
            for part in path.parts[:-1]
        ):
            continue
        selected.add(name)
    return sorted(selected)


def main() -> int:
    try:
        base, head = os.environ["BASE_SHA"], os.environ["HEAD_SHA"]
        if not all(re.fullmatch("[a-f0-9]{40}", sha) for sha in (base, head)):
            raise ValueError("Invalid revision")
        parents = subprocess.check_output(["git", "show", "-s", "--format=%P", "HEAD"])
        if parents.decode().split() != [base, head]:
            raise ValueError("Not the expected test merge")
        raw = subprocess.check_output(
            [
                "git",
                "diff",
                "--no-renames",
                "--diff-filter=AMT",
                "--name-only",
                "-z",
                base,
                "HEAD",
                "--",
                "tests/",
            ]
        )
        modules = select(raw.decode().split("\0"))
        print(f"Checking {len(modules)} test modules under the slim install.", flush=True)
        return subprocess.call(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "(oss) and not needs_fast_host",
                "--continue-on-collection-errors",
                "-q",
                "--tb=short",
                "--",
                *modules,
            ]
        )
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        print("::error::Could not verify the slim test selection.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
