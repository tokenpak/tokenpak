# SPDX-License-Identifier: Apache-2.0
"""A change of some lines of a ``config.toml`` never reaches into a value of the user."""

from __future__ import annotations

import random

import pytest

from tokenpak.core.managed_sections import (
    edit_top_level,
    end_of_setting,
    hide_toml_values,
    toml_lines_of,
    without_setting,
)

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

EXAMPLE = '\nlog_dir = "an example"\n[table]\n'
VALUES = {
    "basic text": f'"""{EXAMPLE}"""',
    "literal text": f"'''{EXAMPLE}'''",
    "quotes at the end": f'"""{EXAMPLE}"""""',
    "quotes at the start": f"''''a{EXAMPLE}'''",
    "escaped quotes": f'"""\\"""{EXAMPLE}\\\\"""',
    "one line": "\"'''\"",
    "one literal line": '\'"""\'',
    "list": '[\n["log_dir"], # ]\n"""\nlog_dir = 1\n""",\n]',
    "number": "1 # [ \"\"\" '''",
}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("own", ["log_dir = 'x'\n", ' "log_dir"="""\n[x]\n""" # mine\n', ""])
@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES)
def test_only_a_real_setting_is_found(value: str, own: str, newline: str) -> None:
    before, after = f"mine = {value}\n", f"other = {value}\n"
    tables = f"[table]\nlog_dir = {value}\n"
    text = (before + own + after + tables).replace("\n", newline)
    lines = toml_lines_of(text)
    assert "".join(lines) == text
    assert len(lines) == (6 if own else 5) - 1, "a value of many lines is one line"

    seen: list[tuple[str, str]] = []
    head, tail, found = edit_top_level(
        text, ["log_dir", "sqlite_home"], lambda key, line: seen.append((key, line)) or ""
    )
    assert seen == ([("log_dir", own.replace("\n", newline))] if own else [])
    assert found == ({"log_dir"} if own else set())
    assert head == (before + after).replace("\n", newline)
    assert tail == tables.replace("\n", newline)


@pytest.mark.parametrize("end", ["", "\n", "\r\n", "  \r\n", "#a\n", ' \t# it\'s "mine" [ # \r\n'])
@pytest.mark.parametrize("value", [value for name, value in VALUES.items() if name != "number"])
def test_the_comment_behind_a_value_is_of_the_user(value: str, end: str) -> None:
    line = f" log_dir = {value}{end}"
    assert toml_lines_of(line) == [line]
    assert end_of_setting(line) == end
    assert without_setting("log_dir", line) == (end.lstrip() if "#" in end else "")


def test_a_search_by_line_finds_no_example() -> None:
    text = f"log_dir = 1\nmine = '''{EXAMPLE}''' # [\n[table]\n"
    hidden = hide_toml_values(text)
    assert len(hidden) == len(text)
    assert [line for line in hidden.split("\n") if line.strip(".")] == [
        "log_dir = 1",
        "mine = '''",
        "[table]",
    ]


def test_random_texts_have_the_lines_that_the_parser_finds() -> None:
    """Each line of a readable text is readable alone, and together they have each key once."""
    choice = random.Random(141).choice
    parts = ['"', '""', "'", "''", "\\\\", '\\"', "\n", "\r\n", "[t]", "\nlog_dir = 1\n", "#", "{"]
    checked = 0
    for _ in range(6000):
        pieces = []
        for _ in range(3):
            quotes = choice(['"""', "'''", '"', "'"])
            value = quotes + "".join(choice(parts) for _ in range(4)) + quotes
            pieces.append(f"{choice(['a', 'b', 'c', 'log_dir'])} = {choice([value, f'[{value}]'])}")
        text = "\n".join([*pieces, "[t]\nlog_dir = 1\n"])
        try:
            settings = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            continue
        checked += 1
        assert "".join(toml_lines_of(text)) == text
        names = [name for line in toml_lines_of(text) for name in tomllib.loads(line)]
        assert names == [*settings, "log_dir"], text
        head, tail, found = edit_top_level(text, ["log_dir"], lambda *_: "")
        assert found == {"log_dir"} & settings.keys(), text
        settings.pop("log_dir", None)
        assert tomllib.loads(head + tail) == settings, text
    assert checked > 200
