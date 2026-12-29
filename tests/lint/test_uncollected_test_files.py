# SPDX-License-Identifier: Apache-2.0
"""Report a new or changed test in tokenpak/tests/ that CI never runs.

pytest collects ``tests/`` only. Of the old tree ``tokenpak/tests/``, CI runs
the files that the python_proxy job names. Every other file there is listed in
uncollected_test_files.txt with its digest, and the list may only get shorter.
"""

import hashlib
import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(".github/workflows/risk-selected-ci.yml")
INVENTORY = Path("tests/lint/uncollected_test_files.txt")
MAX_ENTRIES = 145
ADVICE = (
    "CI does not run this file. Put the test under tests/, or name the file in the "
    f"python_proxy job of {WORKFLOW.as_posix()} once it passes."
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _files_run_by_ci(root: Path) -> set[str]:
    workflow = yaml.safe_load((root / WORKFLOW).read_text(encoding="utf-8"))
    (step,) = [
        step
        for step in workflow["jobs"]["python_proxy"]["steps"]
        if step.get("name") == "Run Python and proxy partitions"
    ]
    words = shlex.split(step["run"], comments=True)
    return {word for word in words if word.startswith("tokenpak/tests/")}


def _problems(root: Path) -> list[str]:
    files = {
        path.relative_to(root).as_posix() for path in (root / "tokenpak/tests").rglob("test_*.py")
    }
    run = _files_run_by_ci(root)
    lines = (root / INVENTORY).read_text(encoding="utf-8").splitlines()
    entries = [line.split("  ", 1) for line in lines if line and not line.startswith("#")]
    listed = {path: digest for digest, path in entries}
    problems = []
    if len(entries) > MAX_ENTRIES or len(entries) != len(listed):
        problems.append(f"{INVENTORY.as_posix()}: no new and no double lines")
    for path in sorted(listed):
        if path not in files or path in run:
            problems.append(f"{path}: the file is gone or CI runs it. Remove its line.")
    for path in sorted(files - run):
        digest = _digest(root / path)
        if path not in listed:
            problems.append(f"{path}: new. {ADVICE}")
        elif listed[path] != digest:
            problems.append(
                f"{path}: changed. {ADVICE} If the edit changes no test, replace its line in "
                f"{INVENTORY.as_posix()} with:\n{digest}  {path}"
            )
    return problems


def test_no_new_or_changed_test_is_outside_ci() -> None:
    problems = _problems(ROOT)
    assert not problems, "\n" + "\n".join(problems)


def _tree(root: Path, listed: str = "test_old.py") -> Path:
    folder = root / "tokenpak/tests"
    folder.mkdir(parents=True)
    for name in ("test_old.py", "test_run.py"):
        (folder / name).write_text("def test_it():\n    pass\n", encoding="utf-8")
    (root / WORKFLOW).parent.mkdir(parents=True)
    run = "# tokenpak/tests/test_old.py\npython -m pytest \\\n  tokenpak/tests/test_run.py -q\n"
    steps = [{"name": "Run Python and proxy partitions", "run": run}]
    (root / WORKFLOW).write_text(yaml.safe_dump({"jobs": {"python_proxy": {"steps": steps}}}))
    (root / INVENTORY).parent.mkdir(parents=True)
    line = f"{_digest(folder / listed)}  tokenpak/tests/{listed}\n"
    (root / INVENTORY).write_text("# comment\n" + line, encoding="utf-8")
    return folder


def test_an_unchanged_tree_passes(tmp_path) -> None:
    folder = _tree(tmp_path)
    assert _problems(tmp_path) == []
    # A checkout with Windows line ends is the same file.
    (folder / "test_old.py").write_bytes(b"def test_it():\r\n    pass\r\n")
    assert _problems(tmp_path) == []


def test_a_new_file_is_reported(tmp_path) -> None:
    (_tree(tmp_path) / "sub").mkdir()
    (tmp_path / "tokenpak/tests/sub/test_new.py").touch()
    (problem,) = _problems(tmp_path)
    assert problem.startswith("tokenpak/tests/sub/test_new.py: new.")


def test_a_changed_file_is_reported_with_its_new_line(tmp_path) -> None:
    changed = _tree(tmp_path) / "test_old.py"
    changed.write_text("def test_it():\n    assert True\n", encoding="utf-8")
    (problem,) = _problems(tmp_path)
    assert "changed." in problem
    assert problem.endswith(f"\n{_digest(changed)}  tokenpak/tests/test_old.py")


def test_a_line_for_a_file_that_ci_runs_is_reported(tmp_path) -> None:
    _tree(tmp_path, listed="test_run.py")
    assert [problem.split(":")[0] for problem in _problems(tmp_path)] == [
        "tokenpak/tests/test_run.py",
        "tokenpak/tests/test_old.py",
    ]


def test_a_removed_file_and_a_double_line_are_reported(tmp_path) -> None:
    folder = _tree(tmp_path)
    inventory = tmp_path / INVENTORY
    inventory.write_text(inventory.read_text(encoding="utf-8") * 2, encoding="utf-8")
    (folder / "test_old.py").unlink()
    double, gone = _problems(tmp_path)
    assert "double" in double
    assert "gone" in gone
