"""Changed Python statements are covered and strict typing can only improve."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from scripts.ci import patch_checks as gates

NAME = "tokenpak/module.py"
RANGE = ("a" * 40, "b" * 40)
EXISTING = (NAME, 2, "return-value", "Incorrect result")


def test_only_distributed_python_is_measured(monkeypatch):
    def diff(*args):
        if args[0] == "cat-file":
            assert args[1] == "blob" and args[2] in (f"HEAD:{NAME}", f"{RANGE[0]}:{NAME}")
            return b"run()\n" * 9
        assert args[0] == "diff" and "--no-renames" in args
        assert args[-3:-1] == ("HEAD", "--")
        if "--name-only" in args:
            return (
                NAME + "\0tokenpak/x/tests/a.py\0tokenpak/tests/b.py\0tokenpak/x.csv\0"
            ).encode()
        assert args[-1] == NAME and "--unified=0" in args
        return (
            b"@@ -1 +1 @@\n-previous\n+replacement\n@@ -3 +4,2 @@ fn\n+a\n+b\n@@ -8 +8,0 @@\n-old\n"
        )

    monkeypatch.setattr(gates, "git", diff)
    assert gates.changed_lines(RANGE[0]) == {NAME: {1, 4, 5}}


CALL = "first()\nsecond(\n    1,\n    2,\n)\nthird()\n"
TWICE = CALL + CALL.replace("    2,\n", "")
TEXT = 'def f():\n    """\n    run()\n    """\n'
METHOD = "class A:\n    @first\n    @second\n    def f(self):\n        return 1\n"
BRANCH = "if a:\n    first()\nelse:\n    second()\n    third()\n"


@pytest.mark.parametrize(
    "before,after,expected",
    [
        (CALL, CALL.replace("    2,\n", ""), {2}),
        (CALL, CALL.replace("first()\n", ""), None),
        (CALL, CALL.replace("third()\n", ""), None),
        (CALL.replace("    2,\n", "    # Two\n    2,\n"), CALL, None),
        (CALL + "third()\n", CALL, None),
        (TEXT, TEXT.replace('    """\n', ""), {2}),
        (TEXT + "run()\n", TEXT.replace('    """\n', "") + "run()\n", {2}),
        (TEXT, TEXT.replace('    """\n', "    # Text\n"), {2, 3, 4}),
        ("value = \\\n    1\nrun()\n", "    1\nrun()\n".lstrip(), {1}),
        (CALL, "import a\n\n" + CALL.replace("    2,\n", ""), {1, 2, 4}),
        (TWICE, CALL.replace("    2,\n", "") + CALL, {2, 9}),
        (METHOD, METHOD.replace("    @first\n    @second\n", ""), {2}),
        (METHOD, METHOD.replace("    @second\n", ""), {3}),
        (METHOD, METHOD.replace("    @first\n", ""), {3}),
        (METHOD.replace("    @first\n", ""), METHOD, {2, 4}),
        (METHOD, METHOD.replace("return 1", "return 2"), {5}),
        (BRANCH, BRANCH.replace("else:\n", ""), {3, 4}),
        (BRANCH, BRANCH.replace("else:", "elif b:"), {3}),
        (BRANCH, BRANCH.replace("if a:", "if b:"), {1}),
        (BRANCH, BRANCH.replace("if a:", "if b:").replace("else:\n", ""), {1, 3, 4}),
        (BRANCH, BRANCH.replace("if a:", "if b:").replace("else:", "elif c:"), {1, 3}),
        (BRANCH.replace("else:", "if b:"), BRANCH.replace("else:\n", ""), {3, 4}),
        (BRANCH, BRANCH.replace("    first()\nelse:\n", "    # None\n"), {2, 3, 4}),
        (None, "", None),
        (None, "run()\n", {1}),
        ("", "run()\n", {1}),
    ],
    ids=[
        "argument",
        "statement-before",
        "statement-after",
        "comment",
        "duplicate",
        "text-to-code",
        "text-to-known-code",
        "text-to-code-with-an-added-line",
        "continued-line",
        "argument-after-a-new-first-line",
        "argument-moved-to-an-equal-statement",
        "decorators",
        "decorator-nearest",
        "decorator-first",
        "new-decorator",
        "decorators-kept",
        "branch",
        "branch-with-another-test",
        "first-test",
        "first-test-and-branch",
        "both-tests",
        "two-blocks-in-one",
        "branch-with-an-added-line",
        "new-empty-file",
        "new-file",
        "empty-file",
    ],
)
def test_a_deletion_can_change_a_statement(monkeypatch, tmp_path, before, after, expected):
    # Use Git itself. It gives no added line for most of these changes.
    monkeypatch.chdir(tmp_path)
    identity = ("-c", "user.name=Test", "-c", "user.email=fixture")
    settings = ("-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *identity)

    def git(*args):
        subprocess.run(["git", *settings, *args], check=True, capture_output=True, timeout=25)

    module = tmp_path / NAME
    module.parent.mkdir()
    git("init", "--quiet")
    for source in (before, after):
        if source is not None:
            module.write_bytes(source.encode())
        git("add", "--all")
        git("commit", "--quiet", "--allow-empty", "--message", "Change")
    assert gates.changed_lines("HEAD~1") == ({NAME: expected} if expected else {})


def test_coverage_requires_every_measured_change(monkeypatch, tmp_path):
    monkeypatch.setattr(gates, "git", lambda *_: b"run()\n" * 9)
    report = tmp_path / "report.json"
    data = {
        "executed_lines": [2, 4],
        "missing_lines": [7],
        "excluded_lines": [8],
        "summary": {"num_statements": 3},
    }

    def write():
        report.write_text(json.dumps({"files": {NAME: data}}))

    write()
    assert gates.check_coverage({NAME: {1, 2, 3, 4}}, report)
    assert not gates.check_coverage({NAME: {2, 7}}, report)
    assert not gates.check_coverage({NAME: {8}}, report)
    windows = NAME.replace("/", "\\")
    report.write_text(json.dumps({"files": {windows: data}}))
    assert gates.check_coverage({NAME: {2}}, report)
    assert not gates.check_coverage({NAME: {7}}, report)
    report.write_text(json.dumps({"files": {windows: data, NAME: data}}))
    with pytest.raises(ValueError, match="Ambiguous"):
        gates.check_coverage({NAME: {2}}, report)
    write()
    with pytest.raises(KeyError):
        gates.check_coverage({"tokenpak/unknown.py": {2}}, report)
    data["missing_lines"] = [2]
    write()
    with pytest.raises(ValueError):
        gates.check_coverage({NAME: {2}}, report)


STANDARD = "from typing import TYPE_CHECKING\n"
GUARDED = STANDARD + "if TYPE_CHECKING:\n    from a import B\n"


@pytest.mark.parametrize(
    "source,expected",
    [
        pytest.param(GUARDED, {2, 3}, id="name"),
        pytest.param(
            "import typing\nif typing.TYPE_CHECKING:\n    import a\n    import b\n",
            {2, 3, 4},
            id="attribute",
        ),
        pytest.param(STANDARD + "if TYPE_CHECKING: import a\n", {2}, id="one-line"),
        pytest.param(
            STANDARD + "def f():\n    if TYPE_CHECKING:  # Hints only\n        import a\n",
            {3, 4},
            id="inside-a-function",
        ),
        pytest.param(
            STANDARD + "if TYPE_CHECKING:\n    from a import (\n        B,\n    )\n\n"
            "    Alias = dict[str, B]\n    name: str\n\n    class C:\n        size: int\n\n"
            "        def f(self) -> int: ...\nrun()\n",
            set(range(2, 14)),
            id="type-declarations",
        ),
        pytest.param(GUARDED + '__all__ = ["TYPE_CHECKING"]\n', {2, 3}, id="exported"),
        pytest.param(GUARDED + '__all__ = ("TYPE_CHECKING",)\n', {2, 3}, id="exported-tuple"),
        pytest.param(GUARDED + "else:\n    B = None\n", {2, 3}, id="else"),
        pytest.param(GUARDED + "elif ready:\n    import a\n", {2, 3}, id="elif-after"),
        pytest.param(
            STANDARD + "if ready:\n    pass\nelif TYPE_CHECKING:\n    import a\n",
            set(),
            id="elif",
        ),
        pytest.param(
            STANDARD + "if not TYPE_CHECKING:\n    import a\nelse:\n    import b\n",
            set(),
            id="inverted",
        ),
        pytest.param(STANDARD + "if TYPE_CHECKING or ready:\n    import a\n", set(), id="or"),
        pytest.param(
            GUARDED.replace("CHECKING:", "CHECKING:  # pragma: no cover"), set(), id="pragma"
        ),
        pytest.param(
            GUARDED.replace("B\n", "B  # pragma: no cover\n"), set(), id="pragma-in-the-block"
        ),
        pytest.param(
            STANDARD + "def f():  # pragma: no cover\n    return 1\n", set(), id="pragma-only"
        ),
        pytest.param(GUARDED + "    run()\n", set(), id="call"),
        pytest.param(GUARDED + "    value = run()\n", set(), id="assigned-call"),
        pytest.param(GUARDED + "    value: int = 1\n", set(), id="annotated-value"),
        pytest.param(
            GUARDED + "    def f():\n        return 1\n", set(), id="function-with-a-body"
        ),
        pytest.param(GUARDED + "    class C:\n        size = f()\n", set(), id="class-with-a-call"),
        pytest.param(GUARDED + "    @run\n    def f(): ...\n", set(), id="decorator"),
        pytest.param(GUARDED + "    @run\n    class C: ...\n", set(), id="class-decorator"),
        pytest.param(GUARDED + "    def f(a=run()): ...\n", set(), id="default-value"),
        pytest.param(GUARDED + "    class C(run()): ...\n", set(), id="base-class"),
        pytest.param(GUARDED + "    class C(metaclass=run()): ...\n", set(), id="class-keyword"),
        pytest.param(GUARDED + "    name: run()\n", set(), id="annotation"),
        pytest.param(
            GUARDED + "    class C:\n        @run\n        def f(self): ...\n", set(), id="method"
        ),
        pytest.param("if TYPE_CHECKING:\n    import a\n", set(), id="unknown-name"),
        pytest.param("TYPE_CHECKING = True\n" + GUARDED, set(), id="new-value"),
        pytest.param(GUARDED + "def f(TYPE_CHECKING): pass\n", set(), id="argument"),
        pytest.param(
            GUARDED.replace("from typing", "from .typing"), set(), id="another-typing-module"
        ),
        pytest.param(
            GUARDED.replace("import TYPE_CHECKING", "import Any as TYPE_CHECKING"),
            set(),
            id="another-constant",
        ),
        pytest.param("from settings import *\n" + GUARDED, set(), id="star-import"),
        pytest.param(
            "def f(ready):\n    if ready:\n        import typing\n"
            "    if typing.TYPE_CHECKING:\n        import a\n",
            set(),
            id="import-in-a-function",
        ),
        pytest.param(
            "if ready:\n    from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import a\n",
            set(),
            id="import-under-a-condition",
        ),
        pytest.param(
            "def f():\n    if TYPE_CHECKING:\n        import a\n" + STANDARD,
            set(),
            id="import-below-the-block",
        ),
        pytest.param(
            "import typing\ntyping.TYPE_CHECKING = True\nif typing.TYPE_CHECKING:\n    import a\n",
            set(),
            id="new-attribute-value",
        ),
        pytest.param(
            GUARDED + "globals().update(TYPE_CHECKING=True)\n", set(), id="new-value-by-keyword"
        ),
        pytest.param(
            GUARDED + 'globals()["TYPE_CHECKING"] = True\n', set(), id="new-value-by-string"
        ),
        pytest.param(
            "import typing\nglobals()['typing'] = run()\nif typing.TYPE_CHECKING:\n    import a\n",
            set(),
            id="new-module-by-string",
        ),
        pytest.param(
            "import typing\nsetattr(typing, 'TYPE_CHECKING', True)\n"
            "if typing.TYPE_CHECKING:\n    import a\n",
            set(),
            id="new-attribute-value-by-string",
        ),
        pytest.param(
            "import settings as typing\nif typing.TYPE_CHECKING:\n    import a\n",
            set(),
            id="another-module-alias",
        ),
        pytest.param(
            "from settings import typing\nif typing.TYPE_CHECKING:\n    import a\n",
            set(),
            id="another-module-name",
        ),
        pytest.param(
            "import typing\nif typing.TYPING:\n    import a\n", set(), id="another-attribute"
        ),
    ],
)
def test_only_a_proven_type_checking_block_needs_no_run(source, expected):
    assert gates.type_checking_lines(source.encode()) == expected
    assert gates.type_checking_lines(source.replace("\n", "\r\n").encode()) == expected


def measure(monkeypatch, tmp_path, source):
    """Run the source as a package file and keep the report of the coverage tool."""
    pytest.importorskip("coverage")  # The slim environment does not have it
    module = tmp_path / NAME
    module.parent.mkdir()
    module.write_bytes(source.encode())
    report = tmp_path / "report.json"
    # A separate process keeps an active coverage run of this suite intact.
    for command in (["run", f"--include={NAME}", NAME], ["json", "-o", str(report)]):
        subprocess.run(
            [sys.executable, "-m", "coverage", command[0], f"--rcfile={os.devnull}", *command[1:]],
            cwd=tmp_path,
            env={k: v for k, v in os.environ.items() if not k.startswith(("COV", "PYTEST"))},
            check=True,
            capture_output=True,
            timeout=25,
        )

    def blob(*args):
        assert args == ("cat-file", "blob", f"HEAD:{NAME}")
        return source.encode()

    monkeypatch.setattr(gates, "git", blob)
    return report


@pytest.mark.parametrize("ran", [True, False], ids=["ran", "missing"])
@pytest.mark.parametrize(
    "body,line",
    [
        ("if a:\n    b()\nelse:\n    c()\n", 3),
        ("for b in a:\n    b()\nelse:\n    c()\n", 3),
        ("try:\n    b()\nexcept OSError:\n    pass\nelse:\n    c()\n", 5),
        ("try:\n    b()\nfinally:\n    c()\n", 3),
        ("if a:\n    b()\nelse:\n    try:\n        c()\n    finally:\n        b()\n", 3),
        ("if a:\n    b()\nelse:\n    text: str\n    text = c()\n", 3),
        ("global STATE\nSTATE = c()\n", 1),
        ("text: str\ntext = c()\n", 1),
        ("if TYPE_CHECKING:\n    import a\nc()\n", 1),
        ("if a:\n    b()\nelse:\n    if TYPE_CHECKING:\n        import a\n    c()\n", 3),
    ],
    ids=[
        "if",
        "for",
        "try",
        "finally",
        "nested",
        "declaration",
        "global",
        "annotation",
        "type-checking-test",
        "type-checking-block",
    ],
)
def test_code_without_a_result_uses_the_next_result(monkeypatch, tmp_path, body, line, ran):
    body = "".join(f"    {text}\n" for text in body.splitlines())
    source = f"{STANDARD}def f(a, b, c):\n{body}" + "f((), bool, bool)\n" * ran
    report = measure(monkeypatch, tmp_path, source)
    assert gates.check_coverage({NAME: {line + 2}}, report) is ran


@pytest.mark.parametrize(
    "body,line",
    [
        ("if a:\n    if TYPE_CHECKING:\n        import a\nc()\n", 2),
        ("if not a:\n    b()\nelse:\n    c()  # pragma: no cover\nc()\n", 3),
        ("if not a:\n    b()\nelse:\n    text: str\nc()\n", 3),
        ("c()\nif TYPE_CHECKING:\n    import a\n", 2),
    ],
    ids=["other-branch", "excluded-body", "declaration-body", "end"],
)
def test_only_a_result_in_the_same_block_counts(monkeypatch, tmp_path, body, line):
    body = "".join(f"    {text}\n" for text in body.splitlines())
    source = f"{STANDARD}def f(a, b, c):\n{body}f((), bool, bool)\n"
    report = measure(monkeypatch, tmp_path, source)
    assert not gates.check_coverage({NAME: {line + 2}}, report)


def test_the_body_of_a_type_checking_block_needs_no_run(monkeypatch, tmp_path):
    source = f"{STANDARD}def f():\n    if TYPE_CHECKING:\n        import a\n    return 1\n"
    report = measure(monkeypatch, tmp_path, source)
    assert gates.check_coverage({NAME: {4}}, report)
    assert not gates.check_coverage({NAME: {3}}, report)


def test_blank_lines_and_comments_between_statements_need_no_run(monkeypatch, tmp_path):
    source = f"{STANDARD}\n# Types\n\nif TYPE_CHECKING:\n    import a\n\nSTATE = None\n"
    report = measure(monkeypatch, tmp_path, source)
    assert gates.check_coverage({NAME: set(range(1, 9))}, report)
    data = json.loads(report.read_bytes())
    data["files"] = {n.replace("\\", "/"): entry for n, entry in data["files"].items()}
    data["files"][NAME]["excluded_lines"] = [2, 3, 4, 5, 6]  # As coverage 7.18 can report
    report.write_text(json.dumps(data))
    assert gates.check_coverage({NAME: set(range(1, 9))}, report)


@pytest.mark.parametrize(
    "text",
    [
        # Coverage leaves out all of a docstring that has an ellipsis on its own line.
        '    """Text.\n\n    ...\n    """\n',
        '    (\n        "Text.\\n"\n        R"\\n"\n    )\n',
    ],
    ids=["ellipsis", "parentheses"],
)
def test_a_changed_docstring_needs_no_run(monkeypatch, tmp_path, text):
    report = measure(monkeypatch, tmp_path, f"def f():\n{text}    return 1\n")
    assert gates.check_coverage({NAME: {2, 3, 4, 5}}, report)
    assert not gates.check_coverage({NAME: {6}}, report)


def test_a_guard_that_coverage_measures_must_run(monkeypatch, tmp_path):
    source = STANDARD + "def f():\n    if (\n        TYPE_CHECKING\n    ):\n        import a\n"
    report = measure(monkeypatch, tmp_path, source)
    assert not gates.check_coverage({NAME: {3, 4, 5, 6}}, report)


def test_an_f_string_is_not_only_text(monkeypatch, tmp_path):
    report = measure(monkeypatch, tmp_path, "def f():\n    f'{run()}'\n")
    assert not gates.check_coverage({NAME: {2}}, report)


@pytest.mark.parametrize(
    "tail,line",
    [
        ("else:\n    B = None  # pragma: no cover\n", 6),
        ("if not TYPE_CHECKING:  # pragma: no cover\n    import json\n", 5),
        ("if len(STATE) > 1:\n    pass\nelif TYPE_CHECKING:\n    import json\n", 8),
        ("def f():  # pragma: no cover\n    return 1\n", 6),
        ("if STATE:\n    STATE.clear()\n", 6),
    ],
    ids=["else", "inverted", "elif", "pragma", "missing"],
)
def test_a_real_report_exempts_the_block_and_nothing_else(monkeypatch, tmp_path, tail, line):
    # Use the coverage tool itself. Its own exclusions are what the gate must judge.
    source = STANDARD + "STATE = []\nif TYPE_CHECKING:\n    from a import B\n"
    if tail.startswith("else"):
        source = source.replace("STATE = []\n", "") + tail
        line -= 1
    else:
        source += tail
    source += "STATE = None\n"  # This line shows that the test of the block ran
    report = measure(monkeypatch, tmp_path, source)
    block = source.splitlines().index("if TYPE_CHECKING:") + 1
    assert gates.check_coverage({NAME: {block, block + 1}}, report)
    assert not gates.check_coverage({NAME: {line}}, report)


@pytest.mark.parametrize(
    "source,line,passes",
    [
        ("def f():\n    return dict(\n        a=1,\n    )\n", 3, False),
        ("def f():\n    return dict(\n        a=1,  # pragma: no cover\n    )\n", 3, False),
        ("def f():\n    return dict(\n        a=1,\n    )\n\n\nf()\n", 3, True),
        ("def f(\n    a=1,\n):\n    return a\n", 2, True),
        ("def f(a):\n    if (\n        a\n        or 1\n    ):\n        return a\n", 4, False),
        (
            "def f():\n    try:\n        g()\n    except (\n        OSError,\n    ):\n        pass\n",
            5,
            False,
        ),
        ("def f():\n    @g(\n        1,\n    )\n    def h():\n        pass\n", 3, False),
        (
            "def f(a):\n    match a:\n        case (\n            1\n            | 2\n        ):\n            pass\n",
            5,
            False,
        ),
        ('def f():\n    return """\n    text\n    """\n', 3, False),
    ],
    ids=["unrun", "excluded", "run", "signature", "if", "except", "decorator", "case", "string"],
)
def test_every_line_of_a_statement_counts(monkeypatch, tmp_path, source, line, passes):
    # Coverage names a statement by its first line. A change can be on any other line.
    report = measure(monkeypatch, tmp_path, source)
    assert gates.check_coverage({NAME: {line}}, report) is passes


@pytest.mark.parametrize(
    "source,line,passes",
    [
        ("def f(): return 1\n", 1, False),
        ("def f(\n    a=1,\n): return a\n", 2, False),
        ("def f(): \\\n    return 1\n", 2, False),
        ("if len('a') > 1: pass\nelif len('a') > 2: print()\n", 2, False),
        ("def f(): ...\n", 1, False),
        ("def f():\n    return 1\n\n\nf()\n", 1, True),
    ],
    ids=["def", "signature", "backslash", "elif", "ellipsis", "own-line"],
)
def test_a_body_on_the_line_of_its_header_is_unproven(monkeypatch, tmp_path, source, line, passes):
    report = measure(monkeypatch, tmp_path, source)
    assert gates.check_coverage({NAME: {line}}, report) is passes


def test_an_encoding_that_can_hide_a_line_end_holds_the_gate():
    assert gates.first_lines(b"# coding: utf-8\nf(\n    1,\n)\n") == {2: 2, 3: 2, 4: 2}
    assert gates.first_lines(b"\xef\xbb\xbff(\n    1)\n") == {1: 1, 2: 1}
    with pytest.raises(ValueError, match="encoding"):
        gates.first_lines(b"# coding: utf-7\nx = 1  # +AAo-run()\n")


def test_line_ends_that_git_does_not_count_hold_the_gate(monkeypatch, tmp_path):
    # Git sees one line here, but Python sees three.
    data = {"executed_lines": [1], "missing_lines": [2, 3], "excluded_lines": []}
    data["summary"] = {"num_statements": 3}
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"files": {NAME: data}}))
    monkeypatch.setattr(gates, "git", lambda *_: b"first()\rsecond()\rthird()\n")
    with pytest.raises(ValueError, match="count"):
        gates.check_coverage({NAME: {1}}, report)
    monkeypatch.setattr(gates, "git", lambda *_: b"first()\r\nsecond()\r\nthird()\r\n")
    assert gates.check_coverage({NAME: {1}}, report)


def test_line_shifts_are_fine_but_an_error_on_a_changed_line_is_blocking():
    moved = (NAME, 3, *EXISTING[2:])
    assert gates.check_types({NAME: {1}}, [EXISTING], [moved])
    assert not gates.check_types({NAME: {3}}, [EXISTING], [moved])
    assert not gates.check_types({}, [EXISTING], [moved, moved])
    assert not gates.check_types({}, [EXISTING], [("tokenpak/other.py", *EXISTING[1:])])
    assert not gates.check_types({}, [EXISTING], [(NAME, 2, "arg-type", "Different")])
    assert gates.check_types({}, [EXISTING], [])


@pytest.mark.parametrize("status,has_error", [(0, True), (1, False), (2, True), (2, False)])
def test_an_incomplete_checker_is_not_a_clean_baseline(monkeypatch, tmp_path, status, has_error):
    def command(args, **opts):
        assert "--strict" in args and "--config-file=" in args and "--output=json" in args
        assert opts["timeout"] and opts["capture_output"] and opts["cwd"] == tmp_path
        diagnostic = json.dumps(
            dict(zip(("file", "line", "code", "message"), EXISTING), severity="error")
        ).encode()
        return subprocess.CompletedProcess(args, status, diagnostic if has_error else b"")

    monkeypatch.setattr(gates.subprocess, "run", command)
    with pytest.raises(ValueError):
        gates.diagnostics(tmp_path)


def test_grade_only_the_declared_merge(monkeypatch, tmp_path):
    event = tmp_path / "event"
    event.write_text(
        json.dumps({"pull_request": dict(zip(("base", "head"), [{"sha": n} for n in RANGE]))})
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(gates, "git", lambda *_: " ".join(RANGE).encode())
    assert gates.parents() == RANGE
    monkeypatch.setattr(gates, "git", lambda *_: RANGE[1].encode())
    monkeypatch.setattr(sys, "argv", ["check", "coverage"])
    assert gates.main() == 1


def test_broken_report_holds_the_gate(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gates, "parents", lambda: RANGE)
    monkeypatch.setattr(gates, "changed_lines", lambda *_: {NAME: {1}})
    monkeypatch.setattr(sys, "argv", ["check", "coverage"])
    for value in (None, "{", "{}", '{"files": {}}'):
        if value:
            (tmp_path / "coverage-combined.json").write_text(value)
        assert gates.main() == 1
