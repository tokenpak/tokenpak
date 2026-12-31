"""The bundled recipes shorten ordinary files and change only what they say."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError, _apply_operations
from tokenpak.compression.recipes import _OSS_RECIPES_DIR

ROOT = Path(__file__).resolve().parents[1]


def _operations(name: str) -> list[dict]:
    path = Path(_OSS_RECIPES_DIR) / f"{name}.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["action"]["operations"]


def _run(name: str, text: str) -> str:
    return _apply_operations(text, _operations(name))[0]


LONG = "a" * 130
PYTHON = (
    "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\n# Copyright\nurl = 'a # b'  # don't\n"
    "import x  # noqa: F401\nn = f()  # type: ignore\n\n\f\n# fmt: off\n# why\ndef é(a, b):\n"
    '    # deep\n    return """x\n  # y\n"""  # end\n'
)

# Recipe: an ordinary input, its exact output, and an input that stays as it is.
CASES = {
    "py-comment-density-reduction": (
        PYTHON,
        "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\nurl = 'a # b'\n"
        "import x  # noqa: F401\nn = f()  # type: ignore\n\n\f\n# fmt: off\ndef é(a, b):\n"
        '    return """x\n  # y\n"""\n',
        'm = "first \\\nsecond # literal"\n',
    ),
    "py-docstring-to-signature": (
        '"""Mod.\n\nMore."""\nclass A:\n    def é(self) -> "Node":  # 音\n        """Copy.\n\n'
        '        More.\n        """\n\n\f\ndef g():\n    r\'\'\'Say "a".\n    b\'\'\'\n    return """x\ny"""\n',
        '"""Mod."""\nclass A:\n    def é(self) -> "Node":  # 音\n        """Copy."""\n\n\f\n'
        'def g():\n    r\'\'\'Say "a".\'\'\'\n    return """x\ny"""\n',
        "q = {\n    1:\n        '''SELECT name\nFROM c'''\n        .strip(),\n}\n",
    ),
    "cfg-toml-comment-stripping": (
        '# a\r\n[t]\r\n  # b\r\nx = "# c" # d\r\ny = [\r\n  # e\r\n  1,\r\n]\r\n# f',
        '[t]\r\nx = "# c" # d\r\ny = [\r\n  1,\r\n]\r\n',
        "a = '''\n# text\n'''\n# b\n",
    ),
    "cp-ansi-escape-stripping": (
        "\x1b]0;title\x07\x1b[1;32mPASS\x1b[0m a[0m\r\r\nb\n",
        "PASS a[0m\nb\n",
        "50%\r100%\n",
    ),
    "cfg-lockfile-trimming": (
        f"# yarn\n\n\na@1:\n  integrity sha512-{'A' * 86}==\n  resolved x#{'0a' * 20}\n",
        "\na@1:\n  integrity sha512-…\n  resolved x#…\n",
        'a@1:\n  version "1.0.0"\n',
    ),
    "cp-html-to-text": (
        "<!DOCTYPE html>\n<!-- a > b --><TITLE>Prices</TITLE><style>p { }</style>\n"
        "<script>if (a) { go('<b>') }</script><tr><td>10</td><td>20</td></tr>\n\n\n\n"
        "<p>a &lt; b &amp;&amp; c &amp;lt; caf&eacute;&nbsp;<b>bo</b>ld 3 < 4</p>",
        "\n Prices \n  10  20  \n\n a < b && c &lt; caf&eacute; bold 3 < 4 ",
        "if a < b and c > d: 3 <4\n",
    ),
    "cp-notebook-output-stripping": (
        json.dumps(
            {
                "cells": [
                    {"source": ['x = "image/png"\n', "a  =  1"], "execution_count": 7},
                    {
                        "outputs": [
                            {"data": {"image/png": "iVBO" + "B" * 80 + "\n"}, "t": "A" * 600}
                        ]
                    },
                ]
            },
            indent=1,
        ),
        '{"cells":[{"source":["x = \\"image/png\\"\\n","a  =  1"],"execution_count":null},'
        '{"outputs":[{"data":{"image/png":"\\u2026"},"t":"\\u2026"}]}]}',
        "[" * 50_000,
    ),
    "cp-xml-attribute-pruning": (
        '<a style="x: 1"\n  href="b" data-n-1="2" aria-label="c" id="0a1b2c3d"><b id="main"/></a>',
        '<a href="b"><b id="main"/></a>'.replace("<a ", "<a\n  "),
        "<a data-style='x' title=\"mystyle\">a style = b</a>",
    ),
    "gen-excessive-newline-collapsing": (
        "a\r\n\r\n\r\n\r\nb\n\n\n\nc\n",
        "a\r\n\r\nb\n\nc\n",
        "a\n\nb\n",
    ),
    "gen-whitespace-normalization": (
        "def f():  \r\n\t\treturn  1,\t\t2\n        x  =  1 \n   \n",
        "def f():\r\n\t\treturn 1,\t2\n        x = 1\n\n",
        "    a b\n\tc\td\n",
    ),
}

# One text with much that simple rules do not know: a string, a raw string, nested
# fences, a long path, typographic quotes, a form feed and a here-document.
PATH = "/Users/Alice/Projects2026/CustomerBillingReconciliationIntegrationTests/src/module"
HOSTILE_TEXT = (
    f's = \'a  # b\'\nr = r"""c\\\n# d\n"""\n````markdown\n```text\nClearly, A   B ***x***\n```\n'
    f"#No\n````\n'{PATH}'\nShe said “red   stop.”\n\f\ncat <<'END OF FILE'\n# e\n\n\n\nEND OF FILE\n"
    f"t = 'Use style=\"bold\" <b>here</b> &amp; https://example.com/a?b={LONG}'\n\x1b[1m\n"
)
HOSTILE_CHANGES = {
    "cp-ansi-escape-stripping": [("\x1b[1m", "")],
    "cfg-lockfile-trimming": [
        (LONG, "…"),
        ("# d\n", ""),
        ("#No\n", ""),
        ("# e\n", ""),
        ("\n\n\n\n", "\n"),
    ],
    "cp-html-to-text": [
        ("<<'END OF FILE'\n# e\n\n\n\nEND", "<<'END OF FILE'\n# e\n\nEND"),
        ("<b>here</b> &amp;", "here &"),
    ],
    "cp-xml-attribute-pruning": [(' style="bold"', "")],
    "gen-excessive-newline-collapsing": [("\n\n\n\n", "\n\n")],
    "gen-whitespace-normalization": [("a  #", "a #"), ("A   B", "A B"), ("red   stop", "red stop")],
}


@pytest.mark.parametrize("name", CASES)
def test_useful_result_and_safe_refusal(name):
    text, expected, stays = CASES[name]
    assert _run(name, text) == expected
    assert _run(name, stays) == stays
    assert RecipeSDK().validate(Path(_OSS_RECIPES_DIR) / f"{name}.yaml") == []


@pytest.mark.parametrize("name", CASES)
def test_one_hostile_text_through_every_recipe(name):
    expected = HOSTILE_TEXT
    for old, new in HOSTILE_CHANGES.get(name, []):
        assert old in expected
        expected = expected.replace(old, new)
    assert _run(name, HOSTILE_TEXT) == expected


@pytest.mark.parametrize(
    "text",
    [
        'async def f():\n    pass\ndef g():\n    """A.\n    B."""\n    return await f()  # c\n',
        'def f():\n    """A.\n\n    B."""\n    x = 1  # c\n  bad\n',
        'def f():\n    """A.\n    B."""\n    return 1  # c\nreturn 2\n',
        '"""A.\nB."""\nx = "\x00"  # c\n',
        '"""A.\nB."""\nx = ' + "(" * 5000 + ")" * 5000 + "  # c\n",
        '"""A.\nB."""\nx = (  # c\n',
        '\ufeff"""A.\nB."""\nx = 1  # c\n',  # a byte order mark
    ],
)
def test_python_that_does_not_compile_stays(text):
    assert _run("py-comment-density-reduction", text) == text
    assert _run("py-docstring-to-signature", text) == text


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_python_recipes_keep_the_code(newline):
    text = PYTHON.replace("\n", newline)
    result = _run("py-comment-density-reduction", text)
    assert result == CASES["py-comment-density-reduction"][1].replace("\n", newline)
    assert ast.dump(ast.parse(result)) == ast.dump(ast.parse(text))
    ops = [{"type": "python_docstring_compress", "mode": "remove"}]
    text = 'def f():\n    """A.\n    B."""\n    pass\n\f\nx = """c"""\n'.replace("\n", newline)
    expected = 'def f():\n    """"""\n    pass\n\f\nx = """c"""\n'.replace("\n", newline)
    assert _apply_operations(text, ops)[0] == expected


@pytest.mark.parametrize("newline", ["\n", "\r"])
def test_python_recipes_keep_the_active_encoding(newline):
    text = '# Copyright\n# License\n# coding: latin-1\nprint("é")\n'.replace("\n", newline)
    assert _run("py-comment-density-reduction", text) == text
    text = '#!/bin/python\n# coding: latin-1\n# b\nprint("é")\n'.replace("\n", newline)
    expected = text.replace("# b" + newline, "")
    assert _run("py-comment-density-reduction", text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("<style-switcher>Dark</style-switcher><p>Keep</p>", "Dark Keep "),
        ("<script-a src='b'>Dark</script-a><pre-x>Keep</pre-x>", "DarkKeep"),
        ("<script>a()<p>Keep</p>", "a() Keep "),
        ("<style>a{}</style ><STYLE x>b{}<p>Keep</p>", "b{} Keep "),
        ("<p>a</p><!-- b <i>c</i> d", " a  b c d"),
        ("<script/x>a('<b>')</script>Keep<!-- <!-- a --> b", "Keep  b"),
    ],
)
def test_html_keeps_the_text_of_the_page(text, expected):
    assert _run("cp-html-to-text", text) == expected


def test_docstring_summary_stays_a_string():
    ops = [{"type": "python_docstring_compress"}]
    for text, expected in (
        ('"""\\\nA "b"\nc"""\n', '"""A "b" """\n'),
        ('"""A \\\nb"""\n', '"""A \\ """\n'),
        ('"""A""" """b\nc"""\n', '"""A""" """b\nc"""\n'),
        ('"A\\nb"\n', '"A\\nb"\n'),
    ):
        assert _apply_operations(text, ops)[0] == expected


def test_strip_comments_without_a_language_is_as_before():
    text = 'a = """\n# b\n"""\n\n  # c\nd = 1  # e\n'
    assert _apply_operations(text, [{"type": "strip_comments"}])[0] == 'a = """\n"""\nd = 1  # e\n'


def _user_recipe(folder: Path, operation: dict) -> Path:
    path = folder / "own.yaml"
    recipe = {
        "name": "own",
        "category": "general",
        "description": "Own",
        "pattern": {"match": "any"},
        "action": {"operations": [operation]},
    }
    path.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    return path


@pytest.mark.parametrize("replacement", ["\\1", "a\\g<2>", "\\g<name>"])
@pytest.mark.parametrize("action", ["validate", "test", "benchmark"])
def test_a_wrong_group_reference_is_a_recipe_error(tmp_path, action, replacement):
    operation = {"type": "regex_replace", "pattern": "[ ]{2,}", "replacement": replacement}
    with pytest.raises(RecipeValidationError, match="group"):
        getattr(RecipeSDK(), action)(_user_recipe(tmp_path, operation))


def test_an_unknown_comment_language_is_a_warning(tmp_path):
    path = _user_recipe(tmp_path, {"type": "strip_comments", "language": "cobol"})
    assert "cobol" in RecipeSDK().validate(path)[0]


@pytest.mark.parametrize("text", ["1" * 5000, "[" * 50_000, "{"])
def test_json_that_cannot_be_read_stays(text):
    assert _apply_operations(text, [{"type": "json_compact"}])[0] == text


def test_no_request_path_carries_out_recipe_operations():
    """Only the recipe SDK runs the operations, and only the command line uses the SDK."""
    word = re.compile(r"(?m)^\s*(?:from|import)\b.*\brecipe_sdk\b|_apply_operations\(")
    users = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tokenpak").rglob("*.py")
        if word.search(path.read_text(encoding="utf-8"))
    }
    assert users == {"tokenpak/_cli_core.py", "tokenpak/compression/recipe_sdk.py"}


# Text that made a pattern slow, or that nearly matches again and again.
SLOW = [
    " ", "\t", "\n", "\r", "\r\n", "#", "*", "`", "'", '"', "(", "[", "<", ">", "&", "-", "=", "A", "0",
    "a ", "  a", "a1B/", "# a\n", "\n#", "/* a */\n", "```\n", '"""', "'''", "http://a", "http://a?",
    "http://a?b,", "https://a.b/c?d ", "\x1b", "\x1b[", "\x1b[1;", "\x1b]", "<a ", '<a style="', ' style="',
    ' style="b"', " data-", ' id="0', "<p>", "<p ", "<script", "<script>", "</script", "<!--", "&lt;",
    '"image/png": "', '"image/png": "A', "sha512-", "a = 1  # b\n", "x = (\n", "def f():\n  '''a\n  b'''\n",
]  # fmt: skip
FUNCTIONS = "def f():\n  '''a\n  b'''\n"
COMPILING = ("py-comment-density-reduction", "py-docstring-to-signature")
TIMER = """
import json, sys, time
from tokenpak.compression.recipe_sdk import _apply_operations
operations, units = json.load(sys.stdin)
for unit in units:
    times = []
    for size in (50_000, 100_000, 200_000):
        text = unit * (size // len(unit))
        start = time.perf_counter()
        _apply_operations(text, operations)
        times.append(round(time.perf_counter() - start, 4))
    print(json.dumps([unit, times]), flush=True)
"""


@pytest.mark.parametrize("name", CASES)
def test_time_grows_with_the_size_of_the_text(name):
    """In a child process, so that a hang is a failure and does not block the run."""
    units = list(SLOW)
    if name in COMPILING and sys.version_info < (3, 12):
        units.remove(FUNCTIONS)  # The compiler of Python is slow there; see the next test.
    result = subprocess.run(
        [sys.executable, "-c", TIMER],
        input=json.dumps([_operations(name), units]),
        capture_output=True,
        text=True,
        timeout=40,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(rows) == len(units)
    # Quadratic growth is a factor of four; short times are only noise.
    assert not [row for row in rows if row[1][2] > 0.5 and row[1][2] > 3.2 * row[1][1]]


COMPARE = """
import json, sys, time
from tokenpak.compression.recipe_sdk import _apply_operations
operations, text = json.load(sys.stdin)
def best(call):
    times = []
    for _ in range(3):
        start = time.perf_counter()
        call()
        times.append(time.perf_counter() - start)
    return min(times)
print(best(lambda: _apply_operations(text, operations)), best(lambda: compile(text, "x", "exec")))
"""


@pytest.mark.parametrize("name", COMPILING)
def test_thousands_of_functions_take_a_few_times_as_long_as_the_compiler(name):
    """Before Python 3.12 the compiler needs four times as long for twice as many functions."""
    result = subprocess.run(
        [sys.executable, "-c", COMPARE],
        input=json.dumps([_operations(name), FUNCTIONS * 4000]),
        capture_output=True,
        text=True,
        timeout=40,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert result.returncode == 0, result.stderr
    recipe, compiler = map(float, result.stdout.split())
    assert recipe < 0.5 + 10 * compiler


@pytest.mark.parametrize("name", ["py-comment-density-reduction", "py-docstring-to-signature"])
def test_python_with_a_very_long_line_stays_as_it_is(name):
    """The parser needs seconds for one long line of quotation marks."""
    code = 'def f():\n    """Do it.\n\n    More.\n    """\n    return 1  # one\n'
    long = f"x = '{'a' * 10_000}'\n"
    assert _run(name, code) != code
    assert _run(name, code + long) == code + long
