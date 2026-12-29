"""The repaired bundled recipes give a correct result in the local preview."""

from __future__ import annotations

from pathlib import Path

import pytest

from tokenpak.compression.recipe_sdk import RecipeSDK
from tokenpak.compression.recipes import _OSS_RECIPES_DIR

HEADINGS = "gen-markdown-formatting-normalization"
FSTRING = "py-fstring-simplification"

# Recipe, input, exact output.
CASES = [
    (HEADINGS, "#Title\n\n## Valid\n\nsee issue #12", "# Title\n\n## Valid\n\nsee issue #12"),
    (HEADINGS, "#Title\r\ntext\r\nC#", "# Title\r\ntext\r\nC#"),
    (HEADINGS, "[a](page.md#Part) and `x #Y`", "[a](page.md#Part) and `x #Y`"),
    (HEADINGS, "#tag #other\n\n#12 is done\n", "#tag #other\n\n#12 is done\n"),
    (HEADINGS, "```sh\n#!/bin/sh\n```\n\n~~~c\n#Note\n#include <a.h>\n~~~\n", None),
    (FSTRING, 'x = f"hello {name}"\ny = 1\n', 'x = "hello {name}" # f-str\ny = 1\n'),
    (FSTRING, 'x = f"hello {name}"\r\ny = 1\r\n', 'x = "hello {name}" # f-str\r\ny = 1\r\n'),
    (FSTRING, 'print(f"hello {name}")\n', None),
    (FSTRING, 'a = f"x {b}"; save(a)\n', None),
    (FSTRING, 'a = f"x {b}" + \\\n    c\n', None),
    (FSTRING, 'a = "self"\nb = {c}\nd = "e"\n', None),
    (FSTRING, 'x = f"""{d}"""\ny = \'f"{e}"\'\n', None),
]


@pytest.mark.parametrize("name, text, expected", CASES)
def test_preview_changes_only_what_it_should(name, text, expected):
    path = Path(_OSS_RECIPES_DIR) / f"{name}.yaml"
    result = RecipeSDK().test(path, input_text=text)
    assert result["output_preview"] == (text if expected is None else expected)
