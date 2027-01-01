"""Replay one changed test without accepting commands from the pull request text."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# These errors can mean that the test needs a name or a file that only the new code has.
PYTEST_MISSING = re.compile(
    r"NameError|ImportError|ModuleNotFoundError|FileNotFoundError|SyntaxError|IndentationError|\[XPASS"
    # A call on the wrong type of value is behavior.
    r"|AttributeError: (?!'(?:NoneType|str|bytes|int|float|bool|list|dict|tuple|set)' object)"
    r"|TypeError: .*(?:keyword argument|keyword-only argument|positional argument|multiple values for"
    r"|(?:takes|expected) (?:no|exactly|at (?:most|least)|\d+) .*argument)"
)
JEST_MISSING = re.compile(
    r"ReferenceError|SyntaxError|(?:Error: )?ENOENT|TypeError: .+ is not a (?:function|constructor)"
)
TEST_FOLDERS = {"tests", "__tests__"}


class EvidenceError(RuntimeError):
    """A fixed, public-safe message for the check summary."""


@dataclass(frozen=True)
class Outcome:
    state: str
    failed: Counter[str] = field(default_factory=Counter)
    passed: Counter[str] = field(default_factory=Counter)


def _run(directory: Path, args: list[str], *, check: bool = True, tools: str = "") -> int:
    path = os.pathsep.join(filter(None, [tools, os.environ.get("PATH")]))
    return subprocess.run(
        args,
        cwd=directory,
        env={**os.environ, "PATH": path},
        check=check,
        timeout=600,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode


def _inside(place: str, root: Path) -> str:
    """A test that changes its folder gets full paths. Name places in the tree from its root."""
    path = Path(place)
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else place


def _in_product(locations: list[str]) -> bool:
    """The last place inside the project is not a test, so the base causes the error itself."""
    for location in reversed(locations):
        parts = re.split(r"[\\/]", location)
        if {"", "..", "node_modules", "site-packages"}.intersection(parts) or ":" in location:
            continue  # A library or the interpreter. The project called it.
        if location.startswith("<"):
            continue
        return not (
            TEST_FOLDERS.intersection(parts) or re.search(r"^test_|\.(?:test|spec)\.", parts[-1])
        )
    return False


def _missing(pattern: re.Pattern[str], message: str, root: Path) -> bool:
    """The test can need something that the base lacks. A file outside the tree is no such thing."""
    file = re.search(r"o such file or directory(?:: |, \w+ )'(.+?)'", message)
    written = file and Path(file[1]).is_absolute() and not Path(file[1]).is_relative_to(root)
    return bool(pattern.match(message)) and not written


def _outcome(status: int, results: list[tuple[str, str]]) -> Outcome:
    """Combine the test runner's exit status with each case it reported."""
    states = {state for _, state in results}
    # Cases can share one name. Count all of them, so that none can disappear behind another.
    broken = {name for name, state in results if state == "failed"}
    failed = Counter(name for name, _ in results if name in broken)
    passed = Counter(name for name, state in results if state == "passed")
    if not results or not states <= {"passed", "failed", "skipped", "unreached"}:
        return Outcome("invalid")
    if status == 1 and "unreached" in states:
        return Outcome("unreached")
    if status == 1 and failed:
        return Outcome("failed", failed, passed)
    if status == 0 and not failed and "unreached" not in states:
        return Outcome("passed" if passed else "skipped", failed, passed)
    return Outcome("invalid")


def _pytest_result(report: Path, status: int, root: Path) -> Outcome:
    if not report.is_file():  # The tests did not load.
        return Outcome("invalid")
    results = []
    for case in ET.parse(report).iter("testcase"):
        state = "passed"
        for child in case:
            if child.tag == "failure":
                # Lines of this form name each place on the way to the error.
                found = re.findall(r"^(\S[^\n]*?):\d+: (?:\w|$)", child.text or "", re.M)
                places = [_inside(place, root) for place in found]
                missing = _missing(PYTEST_MISSING, child.get("message", ""), root)
                state = "unreached" if missing and not _in_product(places) else "failed"
            elif child.tag == "skipped" and child.get("type") == "pytest.skip":
                state = "skipped"
            elif child.tag in ("error", "skipped"):
                state = "invalid"
        results.append((f"{case.get('classname')}::{case.get('name')}", state))
    return _outcome(status, results)


def _jest_state(test: dict[str, Any], root: Path) -> str:
    if test["status"] != "failed":
        return {"pending": "skipped", "disabled": "skipped"}.get(test["status"], test["status"])
    for message in test["failureMessages"]:
        places = []
        # The first line of a stack is the last place.
        for place in re.findall(r"^ +at (?:.*\()?(.+?):\d+:\d+\)?$", message, re.M)[::-1]:
            if Path(place).is_relative_to(root):
                places.append(Path(place).relative_to(root).as_posix())
        if _missing(JEST_MISSING, message, root) and not _in_product(places):
            return "unreached"
    return "failed"


def _jest_result(report: Path, status: int, root: Path) -> Outcome:
    if not report.is_file():
        return Outcome("invalid")
    data = json.loads(report.read_text(encoding="utf-8"))
    tests = [test for file in data["testResults"] for test in file["assertionResults"]]
    if (
        data["numRuntimeErrorTestSuites"]
        or data["success"] is not (status == 0)
        or len(tests) != data["numTotalTests"]
    ):
        return Outcome("invalid")
    return _outcome(status, [(test["fullName"], _jest_state(test, root)) for test in tests])


def _project(tree: Path, folder: str, everything: bool) -> list[str]:
    """Install the project with its test libraries or with all its optional libraries."""
    groups = ["dev"]
    if everything:
        data = tomllib.loads((tree / folder / "pyproject.toml").read_text(encoding="utf-8"))
        groups = sorted(data["project"]["optional-dependencies"])
    return ["-e", f"{folder}[{','.join(groups)}]"]


def _test(tree: Path, kind: str, selector: str, report: Path, everything: bool) -> Outcome:
    if kind == "python":
        projects = _project(tree, ".", everything)
        if selector.startswith("packages/"):  # It is published separately and needs the core.
            projects += _project(tree, "./" + "/".join(selector.split("/")[:2]), everything)
        # A library of the other checkout could hide that this one lacks it.
        home = report.with_suffix(".python")
        _run(tree, [sys.executable, "-m", "venv", str(home)])
        tools = home / ("Scripts" if os.name == "nt" else "bin")  # A test can call a command.
        python = [str(tools / "python"), "-m"]
        _run(tree, [*python, "pip", "install", *projects], tools=str(tools))
        result = _run(
            tree,
            [*python, "pytest", "--junitxml", str(report), "-q", selector],
            check=False,
            tools=str(tools),
        )
        return _pytest_result(report, result, tree.resolve())
    if kind != "javascript":
        raise ValueError("Unknown test runner")
    package = Path("sdk" if selector.startswith("sdk/") else "packages/tokenpak-js")
    directory = tree / package
    filename = Path(selector).relative_to(package).as_posix()
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm is unavailable")
    _run(directory, [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"])
    result = _run(
        directory,
        [
            npm,
            "test",
            "--",
            "--runInBand",
            "--runTestsByPath",
            filename,
            "--json",
            "--outputFile",
            str(report),
        ],
        check=False,
    )
    return _jest_result(report, result, tree.resolve())


def _check_base(result: Outcome, platform: str) -> None:
    messages = {
        "passed": "The test already passes on the base, so it does not show the fault. If this change "
        "repairs only tests, use a title that starts with test:, leave Bug fix unchecked and write "
        "Changelog: none.",
        "unreached": "On the base, the test itself stops at a missing name, import, attribute, "
        "argument or file. Use code that the base has, keep test data in a test folder and assert "
        "the right result.",
        "skipped": "The test is skipped here. Let it run on Linux with this Python version. If the "
        "fault needs another system or a newer Python, add a line like Platform: Windows, "
        "Platform: macOS or Platform: Python 3.12.",
    }
    if result.state != "failed" and not (platform and result.state == "skipped"):
        raise EvidenceError(
            messages.get(
                result.state,
                "The test must run and fail on the base. Errors while it loads or in a fixture do not "
                "count. Skip a test for another system with pytest.mark.skipif.",
            )
        )


def _check_merge(before: Outcome, after: Outcome, platform: str) -> None:
    if before.state == "skipped":
        if after.state != "skipped":
            raise EvidenceError("The test is skipped on the base but not on the proposed merge.")
        print(f"::warning::The regression test runs only on {platform}. Review its {platform} job.")
    elif after.state != "passed":
        raise EvidenceError("The test must run and pass on the proposed merge.")
    elif any(before.failed[name] > after.passed[name] for name in before.failed):
        raise EvidenceError(
            "Each case that fails on the base, and each other case with its name, must pass on the "
            "proposed merge."
        )


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL).decode()


def _test_files(base: str, filename: Path) -> tuple[list[str], list[str]]:
    """The test and what this change adds or updates in test folders, and what it deletes there."""
    found = []
    for kinds in ("AMT", "D"):
        names = _git(
            "diff", "--name-only", "--no-renames", f"--diff-filter={kinds}", "-z", base, "HEAD"
        ).split("\0")
        found.append({name for name in names if TEST_FOLDERS.intersection(Path(name).parts[:-1])})
    kept, gone = found
    if any(Path(name).is_symlink() or not Path(name).is_file() for name in kept):
        raise EvidenceError(
            "A changed link in a test folder cannot be copied to the base. Use a regular file."
        )
    return sorted(kept | {filename.as_posix()}), sorted(gone)


def _checkout(tree: Path, commit: str) -> Path:
    # Without --local, which stops if the temporary folder is on another disk and cannot get links.
    _run(Path.cwd(), ["git", "clone", "--quiet", "--no-checkout", ".", str(tree)])
    _run(tree, ["git", "checkout", "--quiet", "--detach", commit])
    return tree


def replay(base: str, kind: str, selector: str, platform: str = "") -> None:
    kept, gone = _test_files(base, Path(selector.split("::", 1)[0]))
    merge = _git("rev-parse", "HEAD").strip()
    reason = None
    for everything in (False, True):  # All libraries are large, so they come second.
        # What one test run installs or writes in its checkout cannot reach another one.
        with tempfile.TemporaryDirectory(
            prefix="pr-regression-", ignore_cleanup_errors=True
        ) as work:
            scratch = Path(work)
            old, new = _checkout(scratch / "base", base), _checkout(scratch / "merge", merge)
            # The test with its data and helpers. The base must keep its own implementation.
            exact = ["git", "--literal-pathspecs"]  # A name can have brackets.
            if gone:
                _run(old, [*exact, "rm", "--quiet", "--", *gone])
            restore = [*exact, "restore", f"--source={merge}", "--staged", "--worktree"]
            _run(old, [*restore, "--", *kept])
            try:
                print("Checking the base tree. The test must fail.", flush=True)
                before = _test(old, kind, selector, scratch / "base.report", everything)
                _check_base(before, platform)
                # All libraries take several gigabytes, and the merge gets its own.
                shutil.rmtree(scratch / "base.python", ignore_errors=True)
                print("Checking the proposed merge. The test must pass.", flush=True)
                after = _test(new, kind, selector, scratch / "merge.report", everything)
                _check_merge(before, after, platform)
                return
            except EvidenceError as error:
                if kind != "python" or everything:
                    raise
                # The test or the code can need an optional library.
                print(f"{error} Trying again with all optional libraries.", flush=True)
                reason = error
            except subprocess.SubprocessError:
                if not reason:
                    raise
                raise reason from None  # It says more than a failed installation.
