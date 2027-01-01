"""Check changed, distributed Python statements against the actual PR merge.

Use the same strict type checker and environment on the base and proposed
merge. The historical error list is computed on demand, never checked in.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
from collections import Counter
from pathlib import Path
from typing import NamedTuple

PRAGMA = re.compile(rb"pragma[:\s]?\s*no\s*cover", re.I)
HUNK = re.compile(rb"^@@ -[0-9]+(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@", re.M)
TEXT = re.compile(r"[()]|[bru]*[\"']", re.I)  # A word of a statement that is only text
LAYOUT = {tokenize.COMMENT, tokenize.DEDENT, tokenize.INDENT, tokenize.NL}
Changes = dict[str, set[int]]
Error = tuple[str, int, str, str]


class Statement(NamedTuple):
    lines: range
    column: int
    words: tuple[str, ...]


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


def blob(revision: str, name: str) -> bytes:
    return git("cat-file", "blob", f"{revision}:{name}")


def statements(source: bytes) -> list[Statement]:
    """Each statement or header with its lines and its words, without comments."""
    result: list[Statement] = []
    words: list[str] = []
    first = column = 0
    for token in tokenize.tokenize(io.BytesIO(source).readline):
        if token.type == tokenize.ENCODING:
            if token.string != "utf-8":  # Another codec can hide a line end from Git
                raise ValueError("Unsupported source encoding")
        elif token.type == tokenize.NEWLINE:
            result.append(Statement(range(first, token.end[0] + 1), column, tuple(words)))
            words = []
        elif token.type not in LAYOUT:
            if not words:
                first, column = token.start
            words.append(token.string)
    return result


def outline(source: bytes) -> dict[int, tuple[tuple[str, ...], int]]:
    """For each first line, the words and the line of the block's header.

    The words of a definition begin with those of its decorators.
    """
    result: dict[int, tuple[tuple[str, ...], int]] = {}
    headers: list[tuple[int, int]] = []
    words: tuple[str, ...] = ()
    for (line, *_), column, own in statements(source):
        headers = [header for header in headers if header[1] < column]
        words += own
        decorator = own[0] == "@"
        result[line] = own if decorator else words, headers[-1][0] if headers else 0
        if own[-1] == ":":
            headers.append((line, column))
        if not decorator:
            words = ()
    return result


def changed_lines(base: str) -> Changes:
    """Added and replaced lines, and each statement that a deletion alone has changed."""
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    files = git(*diff, "--name-only", "-z", "--diff-filter=ACMT", base, "HEAD", "--", "tokenpak")
    result: Changes = {}
    for raw in files.split(b"\0"):
        name = raw.decode()
        if not name.endswith(".py") or "tests" in name.split("/"):
            continue
        patch = git(*diff, "--text", "--unified=0", base, "HEAD", "--", name)
        lines: set[int] = set()
        hunks = [[int(number or b"1") for number in hunk] for hunk in HUNK.findall(patch)]
        for _, first, added in hunks:
            lines.update(range(first, first + added))
        # Without an added line, a deletion can still shorten a statement, turn text
        # into code, or take away a decorator or the header of a block. Look for
        # each other statement at its previous place.
        source = blob("HEAD", name)
        now = outline(source)
        kept = [s.lines.start for s in statements(source) if lines.isdisjoint(s.lines)]
        before = outline(blob(base, name)) if kept else {}
        place = {
            line: line + sum(removed - added for removed, first, added in hunks if first < line)
            for line in {0, *now}
        }
        deletions = set()
        # Each block with its previous header. A changed header has the one of the
        # first statement that stays in its block.
        blocks = {line: old for line, old in place.items() if line not in lines}
        for line in kept:
            words, header = now[line]
            old_words, old_header = before.get(place[line], ((), 0))
            if old_words != words or blocks.setdefault(header, old_header) != old_header:
                deletions.add(line)
        if lines or deletions:
            result[name] = lines | deletions
    return result


def location(name: str, line: int) -> str:
    # Never print arbitrary branch-controlled text to the runner's command stream.
    if not re.fullmatch(r"tokenpak/[\w./-]+\.py", name, re.ASCII):
        return "package file"
    return f"{name}:{line}"


def first_lines(source: bytes) -> dict[int, int]:
    """The line that coverage reports for each line of a statement or header.

    Coverage names code that spans several lines by its first line alone.
    """
    return {line: s.lines.start for s in statements(source) for line in s.lines}


def shared_lines(source: bytes, first: dict[int, int]) -> set[int]:
    """Lines with a statement after a header or after another statement.

    Coverage reports one result for the line, so it cannot show that this
    statement ran. An ellipsis does nothing and needs no result of its own.
    """
    text = source.splitlines()
    result: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.Expr(value=ast.Constant(value=value)) if value is ...:
                continue
            case ast.stmt(lineno=line, col_offset=column):
                if first[line] != line or text[line - 1][:column].strip():
                    result.add(first[line])
    return result


def type_only(statement: ast.stmt) -> bool:
    """Whether a statement only declares something for the type checker."""
    # A decorator, default value, base class or annotation can run code as well.
    if getattr(statement, "decorator_list", None) or any(
        isinstance(node, ast.Call) for node in ast.walk(statement)
    ):
        return False
    match statement:
        case ast.Import() | ast.ImportFrom() | ast.Pass() | ast.AnnAssign(value=None):
            return True
        case ast.Expr(value=ast.Constant()):
            return True
        case ast.Assign(targets=[ast.Name()]):  # A type alias
            return True
        case ast.FunctionDef() | ast.AsyncFunctionDef():
            return all(isinstance(s, (ast.Expr, ast.Pass)) and type_only(s) for s in statement.body)
        case ast.ClassDef():
            return all(type_only(s) for s in statement.body)
    return False


def constant_guards(module: ast.Module) -> dict[str, int]:
    """Guard names that come from typing and from nowhere else, with their import line."""
    standard = {("", "typing"): "typing", ("typing", "TYPE_CHECKING"): "TYPE_CHECKING"}
    taken: dict[str, int] = {}
    other: set[str | None] = set()
    exported: list[ast.expr] = []
    for node in ast.walk(module):  # A parent always comes before its children
        match node:
            case ast.Assign(
                targets=[ast.Name(id="__all__")],
                value=ast.List(elts=names) | ast.Tuple(elts=names),
            ):
                exported = names
            case ast.Import() | ast.ImportFrom():
                origin = ""
                if isinstance(node, ast.ImportFrom):
                    origin = "." * node.level + (node.module or "")
                for item in node.names:
                    local = item.asname or item.name.split(".")[0]
                    # An import in a function or under a condition may not have run.
                    if node in module.body and standard.get((origin, item.name)) == local:
                        taken.setdefault(local, node.lineno)
                    else:
                        other.add(local)
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()):
                other.add(name)
            case ast.Attribute(attr=name, ctx=ast.Store() | ast.Del()):
                other.add(name)
            case (
                ast.Constant(value="TYPE_CHECKING" | "typing" as name)
                | ast.keyword(arg="TYPE_CHECKING" | "typing" as name)
            ):
                if node not in exported:  # For example setattr() or globals().update()
                    other.add(name)
            case ast.alias() | ast.keyword():
                pass
            case _:  # Functions, classes, arguments, handlers and match patterns
                other.update(getattr(node, field, None) for field in ("name", "arg", "rest"))
    # A star import or a new value for the constant leaves nothing proven.
    if other & {"*", "TYPE_CHECKING"}:
        return {}
    return {name: line for name, line in taken.items() if name not in other}


def type_checking_lines(source: bytes) -> set[int]:
    """Lines of the `if TYPE_CHECKING:` blocks that can never run.

    Coverage leaves these blocks out by their text alone. Accept one only when
    the syntax tree proves that the constant is the one from typing and that
    the block holds only imports and type declarations. An else or elif branch,
    an inverted test and a block with a manual exclusion stay measured.
    """
    module = ast.parse(source)
    guards = constant_guards(module)
    text = source.splitlines()
    result: set[int] = set()
    for node in ast.walk(module):
        match node:
            case ast.If(test=ast.Name(id="TYPE_CHECKING" as guard)):
                pass
            case ast.If(test=ast.Attribute(value=ast.Name(id="typing" as guard), attr=attr)):
                if attr != "TYPE_CHECKING":
                    continue
            case _:
                continue
        lines = range(node.lineno, (node.body[-1].end_lineno or 0) + 1)
        if (
            guards.get(guard, node.lineno) < node.lineno  # Code above the import can run first
            and text[node.lineno - 1][node.col_offset :].startswith(b"if")  # Not elif
            and all(type_only(statement) for statement in node.body)
            and not any(PRAGMA.search(text[line - 1]) for line in lines)
        ):
            result.update(lines)
    return result


def next_results(
    changed: set[int], known: set[int], exempt: set[int], source: bytes
) -> tuple[set[int], set[int]]:
    """The lines that answer for changed code without a result, and code with no answer.

    Coverage has no result for else, finally, global, a declaration in a function
    or the test of a type-checking block. The next result in the same block answers
    for it. The body of a type-checking block never runs.
    """
    answers: set[int] = set()
    unproven: set[int] = set()
    waiting: list[tuple[int, int]] = []  # Lines, each with the first column of its block
    for (line, *_), column, words in statements(source):
        unproven.update(start for start, block in waiting if column < block)
        waiting = [(start, block) for start, block in waiting if column >= block]
        if line in known:
            answers.update([line] if waiting else [])
            waiting = []
        elif line in changed and (words[0] == "if" or line not in exempt):
            waiting.append((line, column + (line not in exempt and words[-1] == ":")))
    return answers, unproven.union(start for start, _ in waiting)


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
        # Missing files and new exclusions never count as covered. The only lines
        # that need no run are those of a proven type-checking block.
        data = files[path]
        executed = set(data["executed_lines"])
        missing = set(data["missing_lines"])
        excluded = set(data["excluded_lines"])
        if executed & missing or len(executed | missing) != data["summary"]["num_statements"]:
            raise ValueError("Inconsistent report")
        source = blob("HEAD", path)
        if b"\r" in source.replace(b"\r\n", b""):
            raise ValueError("Git and Python count these lines differently")
        first = first_lines(source)
        # Blank lines, comments and text such as a docstring do nothing. Coverage can
        # leave them out, for example the blank lines above a type-checking block.
        text = {s.lines.start for s in statements(source) if all(map(TEXT.match, s.words))}
        lines = {
            n for line in lines if first.get(line, 0) not in {0, *text} for n in (line, first[line])
        }
        exempt = excluded & type_checking_lines(source)
        borrowed, unproven = next_results(lines, executed | missing, exempt, source)
        lines |= borrowed
        measured += len(lines & (executed | missing))
        flagged = lines & (missing | excluded | shared_lines(source, first))
        for line in sorted(flagged - exempt | unproven):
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
    except (
        LookupError,
        MemoryError,
        OSError,
        RecursionError,
        SyntaxError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        tokenize.TokenError,
    ):
        print("::error::Cannot verify the merge, type checker or coverage report.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
