"""Check changed, distributed Python statements against the actual PR merge.

Use the same strict type checker and environment on the base and proposed
merge. The historical error list is computed on demand, never checked in.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HUNK = re.compile(rb"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,([0-9]+))? @@", re.M)
Changes = dict[str, set[int]]
Error = tuple[str, int, str, str]


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--literal-pathspecs", *args], stderr=subprocess.DEVNULL, timeout=120
    )


def parents() -> tuple[str, str]:
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["pull_request"]
    base, head = (pr[side]["sha"] for side in ("base", "head"))
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, head)):
        raise ValueError("Invalid range")
    if git("show", "-s", "--format=%P", "HEAD").decode().split() != [base, head]:
        raise ValueError("Wrong merge")
    return base, head


def changed_lines(base: str) -> Changes:
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    files = git(*diff, "--name-only", "-z", "--diff-filter=ACMT", base, "HEAD", "--", "tokenpak")
    result: Changes = {}
    for raw in files.split(b"\0"):
        name = raw.decode()
        if not name.endswith(".py") or "tests" in name.split("/"):
            continue
        patch = git(*diff, "--text", "--unified=0", base, "HEAD", "--", name)
        lines: set[int] = set()
        for first, count in HUNK.findall(patch):
            lines.update(range(int(first), int(first) + int(count or b"1")))
        if lines:
            result[name] = lines
    return result


def location(name: str, line: int) -> str:
    # Never print arbitrary branch-controlled text to the runner's command stream.
    if not re.fullmatch(r"tokenpak/[\w./-]+\.py", name, re.ASCII):
        return "package file"
    return f"{name}:{line}"


def check_coverage(changes: Changes, report: Path) -> bool:
    entries = json.loads(report.read_bytes())["files"]
    if not isinstance(entries, dict):
        raise ValueError("Invalid report")
    # Git emits repository-relative POSIX paths on all runners. Coverage uses
    # native paths. A collision is ambiguous and cannot be used as evidence.
    files = {name.replace("\\", "/"): data for name, data in entries.items()}
    if len(files) != len(entries):
        raise ValueError("Ambiguous coverage paths")
    passed = True
    measured = 0
    for path, lines in changes.items():
        # Missing files and new exclusions never count as covered.
        data = files[path]
        executed = set(data["executed_lines"])
        missing = set(data["missing_lines"])
        excluded = set(data["excluded_lines"])
        if executed & missing or len(executed | missing) != data["summary"]["num_statements"]:
            raise ValueError("Inconsistent report")
        measured += len(lines & (executed | missing))
        for line in sorted(lines & (missing | excluded)):
            print(f"Uncovered or excluded change at {location(path, line)}")
            passed = False
    print(f"Checked {measured} changed executable statements.")
    return passed


def diagnostics(directory: Path) -> list[Error]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--config-file=",
            "--no-incremental",
            "--cache-dir",
            os.devnull,
            "--output=json",
            "--no-error-summary",
            "--exclude",
            r"(^|/)tests/",
            "tokenpak",
        ],
        cwd=directory,
        capture_output=True,
        timeout=480,
    )
    errors = []
    for line in result.stdout.splitlines():
        item = json.loads(line)
        if item["severity"] == "note":
            continue
        if item["severity"] != "error":
            raise ValueError("Unexpected diagnostic")
        path = Path(item["file"]).as_posix()
        errors.append((path, int(item["line"]), item["code"], item["message"]))
    if result.returncode != int(bool(errors)):
        raise ValueError("The type checker did not finish")
    return errors


def check_types(changes: Changes, previous: list[Error], current: list[Error]) -> bool:
    # A reduction in one module cannot offset a new error elsewhere.
    allowed = Counter((name, code, message) for name, _, code, message in previous)
    failures = 0
    for path, line, code, message in current:
        key = (path, code, message)
        if line in changes.get(path, set()) or not allowed[key]:
            label = code if code and re.fullmatch("[a-z0-9-]+", code) else "type error"
            print(f"Strict typing failed at {location(path, line)} ({label})")
            failures += 1
        else:
            allowed[key] -= 1
    print(f"Checked strict typing against the base. Blocking diagnostics = {failures}.")
    return failures == 0


def main() -> int:
    try:
        base, _ = parents()
        changes = changed_lines(base)
        if sys.argv[1:] == ["coverage"]:
            return int(not check_coverage(changes, Path("coverage-combined.json")))
        if sys.argv[1:] != ["types"]:
            raise ValueError("Expected types or coverage")
        with tempfile.TemporaryDirectory(prefix="type-baseline-") as tmp:
            prior = Path(tmp) / "base"
            git("clone", "--local", "--no-checkout", "--quiet", ".", str(prior))
            git("-C", str(prior), "checkout", "--quiet", "--detach", base)
            return int(not check_types(changes, diagnostics(prior), diagnostics(Path.cwd())))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("::error::Cannot verify the merge, type checker or coverage report.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
