import hashlib
import posixpath
import re
import shlex
from pathlib import Path, PurePosixPath

import pytest
import yaml

WORKFLOW_PATH = Path(".github/workflows/risk-selected-ci.yml")
LIST_PATH = Path("tests/lint/uncollected_test_files.txt")
MAX_UNCOLLECTED_FILES = 148
COMMAND_PREFIXES = (
    ("pytest",),
    ("python", "-m", "pytest"),
    ("uv", "run", "--no-sync", "python", "-m", "pytest"),
)
VALUE_OPTIONS = {"--tb", "--rootdir", "-m", "--ignore", "--deselect"}
FLAG_OPTIONS = {"-q", "--continue-on-collection-errors"}
INVENTORY_LINE = re.compile(r"([0-9a-f]{64})  (tokenpak/tests/(?:[^/]+/)*test_[^/]*\.py)")
HEREDOC = re.compile(r"<<(-?)\s*['\"]?(\w+)['\"]?\s*$")
PLACEMENT = (
    "tokenpak/tests/ is not collected by CI (pyproject.toml testpaths). "
    "Put this test under tests/, or name the file in the python_proxy job "
    "of .github/workflows/risk-selected-ci.yml after it passes there."
)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def pytest_files(command: str, legacy_files: set[str]) -> set[str]:
    """Read explicit file arguments in the workflow's standalone pytest commands."""
    heredoc = None
    continued = ""
    named = set()
    for line in command.replace("\\\n", "").splitlines():
        if heredoc:
            strip_tabs, end = heredoc.groups()
            if (line.lstrip("\t") if strip_tabs else line) == end:
                heredoc = None
            continue
        if not continued and (not line.strip() or line.lstrip().startswith("#")):
            continue
        heredoc = HEREDOC.search(line) if not continued else None
        if heredoc:
            continue

        line = continued + line
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            words = tuple(lexer)
        except ValueError:
            continued = line + "\n"
            continue
        continued = ""
        for prefix in COMMAND_PREFIXES:
            if words[: len(prefix)] == prefix:
                named.update(pytest_arguments(words[len(prefix) :], legacy_files))
                break
    return named


def pytest_arguments(arguments: tuple[str, ...], legacy_files: set[str]) -> set[str]:
    named = set()
    excluded = set()
    words = iter(arguments)
    for word in words:
        if word in FLAG_OPTIONS:
            continue
        option, equals, value = word.partition("=")
        if option in VALUE_OPTIONS:
            if not equals:
                value = next(words, "")
            if not value or value.startswith("-"):
                return set()
            if option in {"--ignore", "--deselect"}:
                excluded.add(posixpath.normpath(value.split("::", 1)[0]))
        elif re.fullmatch(r"[\w./-]+", word) and not word.startswith("-"):
            path = posixpath.normpath(word)
            if path in legacy_files:
                named.add(path)
        else:
            # Shell operators and unrecognized options do not establish coverage.
            return set()
    return {
        path
        for path in named
        if not excluded.intersection({path, *(str(p) for p in PurePosixPath(path).parents)})
    }


def workflow_files(root: Path, legacy_files: set[str]) -> set[str]:
    workflow = yaml.load((root / WORKFLOW_PATH).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return {
        path
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        for path in pytest_files(step.get("run", ""), legacy_files)
    }


def check_uncollected_files(root: Path) -> list[str]:
    legacy = {
        path.relative_to(root).as_posix()
        for path in (root / "tokenpak/tests").rglob("test_*.py")
        if path.is_file()
    }
    named = workflow_files(root, legacy)
    inventory = {}
    errors = []
    entry_count = 0
    for number, line in enumerate((root / LIST_PATH).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        entry_count += 1
        match = INVENTORY_LINE.fullmatch(line)
        if not match:
            errors.append(
                f"{LIST_PATH.as_posix()} line {number}: expected a SHA-256 and a test path"
            )
            continue
        digest, path = match.groups()
        if path in inventory:
            errors.append(f"{path}: duplicate entry in {LIST_PATH.as_posix()}")
        inventory[path] = digest
    if entry_count > MAX_UNCOLLECTED_FILES:
        errors.append(f"{LIST_PATH.as_posix()} may have at most {MAX_UNCOLLECTED_FILES} entries")
    for path in sorted(inventory.keys() - legacy):
        errors.append(f"{path}: file is gone. Remove its line from {LIST_PATH.as_posix()}.")
    for path in sorted(inventory.keys() & named):
        errors.append(
            f"{path}: workflow names this file. Remove its line from {LIST_PATH.as_posix()}."
        )
    for path in sorted(legacy - named):
        digest = file_digest(root / path)
        if path not in inventory:
            errors.append(f"{path}: new uncollected file. {PLACEMENT}")
        elif digest != inventory[path]:
            errors.append(
                f"{path}: changed uncollected file. {PLACEMENT}\n"
                "If the edit adds no test and changes no test, replace the line of this file in "
                f"{LIST_PATH.as_posix()} with:\n{digest}  {path}"
            )
    return errors


def test_uncollected_legacy_files_match_inventory():
    errors = check_uncollected_files(Path(__file__).resolve().parents[2])
    assert not errors, "\n" + "\n".join(errors)


LEGACY_TEST = "tokenpak/tests/test_example.py"


def write_workflow(root, command):
    workflow = root / WORKFLOW_PATH
    workflow.parent.mkdir(parents=True, exist_ok=True)
    run = "\n".join(f"          {line}" for line in command.splitlines())
    workflow.write_text(f"jobs:\n  example:\n    steps:\n      - run: |\n{run}\n", encoding="utf-8")


@pytest.fixture
def legacy_tree(tmp_path):
    legacy = tmp_path / LEGACY_TEST
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"def test_example():\n    pass\n")
    inventory = tmp_path / LIST_PATH
    inventory.parent.mkdir(parents=True)
    inventory.write_text(f"{file_digest(legacy)}  {LEGACY_TEST}\n", encoding="utf-8")
    write_workflow(tmp_path, "python -m pytest tests/")
    return tmp_path


def test_new_file(legacy_tree):
    inventory = legacy_tree / LIST_PATH
    inventory.write_text("", encoding="utf-8")
    [error] = check_uncollected_files(legacy_tree)
    assert LEGACY_TEST in error
    assert "Put this test under tests/" in error
    assert file_digest(legacy_tree / LEGACY_TEST) not in error


def test_changed_file(legacy_tree):
    legacy = legacy_tree / LEGACY_TEST
    legacy.write_bytes(b"def test_example():\n    assert True\n")
    [error] = check_uncollected_files(legacy_tree)
    assert "Put this test under tests/" in error
    assert "If the edit adds no test and changes no test" in error
    assert f"{file_digest(legacy)}  {LEGACY_TEST}" in error


def test_removed_file(legacy_tree):
    (legacy_tree / LEGACY_TEST).unlink()
    [error] = check_uncollected_files(legacy_tree)
    assert f"{LEGACY_TEST}: file is gone" in error


@pytest.mark.parametrize(
    "invocation", ["pytest", "python -m pytest", "uv run --no-sync python -m pytest"]
)
def test_named_file(legacy_tree, invocation):
    write_workflow(legacy_tree, f'{invocation} \\\n  "./{LEGACY_TEST}" -q')
    [error] = check_uncollected_files(legacy_tree)
    assert f"{LEGACY_TEST}: workflow names this file" in error


@pytest.mark.parametrize(
    "command",
    [
        "# python -m pytest {path}",
        "python -m pytest tests/ # {path}",
        "echo python -m pytest {path}",
        "printf '%s' 'text\npython -m pytest {path}\nmore text'",
        "python - <<'PY'\npython -m pytest {path}\nPY",
        "python -m pytest --rootdir {path} tests/",
        "python -m pytest {path} --ignore {path}",
        "python -m pytest {path} --ignore=./tokenpak/tests/",
        "python -m pytest {path} --deselect {path}::test_example",
        "python -m pytest {path} --deselect=./{path}",
        "python -m pytest {path} -k no_tests_match",
        "python -m pytest {path} || true",
        "python -m pytest {path}; exit 0",
    ],
)
def test_workflow_does_not_name_file(legacy_tree, command):
    write_workflow(legacy_tree, command.format(path=LEGACY_TEST))
    assert check_uncollected_files(legacy_tree) == []


def test_duplicate_line(legacy_tree):
    inventory = legacy_tree / LIST_PATH
    line = inventory.read_text(encoding="utf-8")
    inventory.write_text(line * 2, encoding="utf-8")
    [error] = check_uncollected_files(legacy_tree)
    assert f"{LEGACY_TEST}: duplicate entry" in error


def test_list_cannot_grow(legacy_tree):
    inventory = legacy_tree / LIST_PATH
    paths = [LEGACY_TEST]
    for index in range(MAX_UNCOLLECTED_FILES):
        path = f"tokenpak/tests/test_{index:03}.py"
        (legacy_tree / path).touch()
        paths.append(path)
    inventory.write_text(
        "".join(f"{file_digest(legacy_tree / path)}  {path}\n" for path in sorted(paths)),
        encoding="utf-8",
    )
    [error] = check_uncollected_files(legacy_tree)
    assert f"at most {MAX_UNCOLLECTED_FILES} entries" in error


def test_crlf_file(legacy_tree):
    legacy = legacy_tree / LEGACY_TEST
    legacy.write_bytes(legacy.read_bytes().replace(b"\n", b"\r\n"))
    assert check_uncollected_files(legacy_tree) == []


def test_list_can_shrink(legacy_tree):
    (legacy_tree / LEGACY_TEST).unlink()
    (legacy_tree / LIST_PATH).write_text("# Legacy test inventory\n", encoding="utf-8")
    assert check_uncollected_files(legacy_tree) == []


@pytest.mark.parametrize("line", ["not a record", "a" * 63 + f"  {LEGACY_TEST}"])
def test_inventory_rejects_malformed_line(legacy_tree, line):
    inventory = legacy_tree / LIST_PATH
    with inventory.open("a", encoding="utf-8") as stream:
        stream.write(f"{line}\n")
    [error] = check_uncollected_files(legacy_tree)
    assert "line 2: expected a SHA-256 and a test path" in error
