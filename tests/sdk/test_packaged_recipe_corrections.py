# SPDX-License-Identifier: Apache-2.0
"""Packaged recipes whose shipped operations are wrong run corrected ones.

``RecipeSDK.apply`` and ``apply_builtin`` replace the operations of a packaged
record that still carries exactly the shipped operations. The packaged YAML,
the catalog engine and ``RecipeSDK.test`` keep their behavior. The expected
outputs below are the outputs of tokenpak/tokenpak#739 at 4e60d768, whose
packaged YAML carries the corrected operations.
"""

import ast
import copy
import dataclasses
import json
from pathlib import Path

import pytest
import yaml

from tokenpak.compression import recipes
from tokenpak.compression.recipe_sdk import RecipeSDK

ROOT = Path(recipes._OSS_RECIPES_DIR)
MIRROR = Path(__file__).resolve().parents[2] / "recipes" / "oss"
B64 = "QUJD" * 40
P = "p" * 130
NOTEBOOK = json.dumps(
    {
        "cells": [
            {
                "cell_type": "code",
                "execution_count": 7,
                "source": ["print(42)"],
                "outputs": [
                    {"output_type": "display_data", "data": {"image/png": "A" * 600}},
                    {"output_type": "stream", "text": ["42\n"]},
                ],
            }
        ]
    },
    indent=1,
)

# name: (filename hint, [(input, output, ops_applied, ops_changed)])
CASES = {
    "cp-base64-truncation": (
        "app.txt",
        [
            (
                '{"a": "' + B64 + '==", "b": "' + B64 + '"}',
                '{"a": "' + B64[:64] + '...", "b": "' + B64[:64] + '..."}',
                ["regex_replace"],
                ["regex_replace"],
            ),
            (
                '"' + "A" * 67 + '" "' + "A" * 68 + '"',
                '"' + "A" * 67 + '" "' + "A" * 64 + '..."',
                ["regex_replace"],
                ["regex_replace"],
            ),
            (
                "plain text: no payload here\n",
                "plain text: no payload here\n",
                ["regex_replace"],
                [],
            ),
        ],
    ),
    "py-fstring-simplification": (
        "app.py",
        [
            (
                'print(f"total {amount}", file=out)\n',
                'print("total {amount}", file=out)\n',
                ["python_fstring_hint"],
                ["python_fstring_hint"],
            ),
            (
                'call(f"n {v}", g(f"m {w}"))\nx = [f\'a {b}\', f"{c}"]\n',
                'call("n {v}", g("m {w}"))\nx = [\'a {b}\', "{c}"]\n',
                ["python_fstring_hint"],
                ["python_fstring_hint"],
            ),
            (
                'msg = f"{a} and {b}"\nraw = f"{x!r}"\nfmt = f"{y:>10}"\nobj = f"{o.attr}"\n',
                'msg = f"{a} and {b}"\nraw = f"{x!r}"\nfmt = f"{y:>10}"\nobj = f"{o.attr}"\n',
                ["python_fstring_hint"],
                [],
            ),
        ],
    ),
    "py-comment-density-reduction": (
        "app.py",
        [
            (
                "s = '# not a comment'  # real\nx = 1  # type: int\ny = 2  # noqa: E1\n",
                "s = '# not a comment'\nx = 1  # type: int\ny = 2  # noqa: E1\n",
                ["python_remove_inline_comments"],
                ["python_remove_inline_comments"],
            )
        ],
    ),
    "py-init-dedup": (
        "__init__.py",
        [
            (
                "import os\nimport os\nfrom a import b\nfrom a import b\n__all__ = ['x', 'x', 'y']\n",
                "import os\nfrom a import b\n__all__ = ['x', 'y']\n",
                ["python_import_dedup", "python_init_dedup_all_entries"],
                ["python_import_dedup", "python_init_dedup_all_entries"],
            )
        ],
    ),
    "cp-sql-normalization": (
        "q.sql",
        [
            (
                "select id  from tasks -- noise\nwhere name = 'a -- b'\n",
                "SELECT id FROM tasks \nWHERE name = 'a -- b'\n",
                ["sql_uppercase_keywords"],
                ["sql_uppercase_keywords"],
            )
        ],
    ),
    "gen-empty-block-pruning": (
        "notes.txt",
        [
            (
                "alpha\n\n\n\n\nbeta\n  \n\ngamma\n",
                "alpha\nbeta\ngamma\n",
                ["remove_lines"],
                ["remove_lines"],
            )
        ],
    ),
    "gen-long-url-shortening": (
        "notes.txt",
        [
            (
                "Read https://example.test/" + P + "?q=1#frag and https://short.test/x?y=1\n",
                "Read https://example.test/" + P + " and https://short.test/x?y=1\n",
                ["regex_replace"],
                ["regex_replace"],
            ),
            (
                "Path https://example.test/" + P + " end\n",
                "Path https://example.test/" + P + " end\n",
                ["regex_replace"],
                [],
            ),
        ],
    ),
    "gen-markdown-formatting-normalization": (
        "README.md",
        [
            (
                "##Title\n***bold***\n#tag in text\n```\n#keep\n```\n",
                "## Title\n**bold**\n# tag in text\n```\n#keep\n```\n",
                ["md_normalize_formatting"],
                ["md_normalize_formatting"],
            )
        ],
    ),
    "js-console-log-removal": (
        "app.js",
        [
            (
                "console.log('a');\nconsole.warn('b');\nconsole.info(x); y();\nkeep();\n",
                "\nconsole.warn('b');\nconsole.info(x); y();\nkeep();\n",
                ["regex_replace"],
                ["regex_replace"],
            )
        ],
    ),
    "md-heading-hierarchy-normalization": (
        "README.md",
        [
            (
                "# A\n#### B\ntext\n### C\n",
                "# A\n## B\ntext\n### C\n",
                ["md_normalize_heading_levels"],
                ["md_normalize_heading_levels"],
            )
        ],
    ),
    "cp-notebook-output-stripping": (
        "nb.ipynb",
        [
            (
                NOTEBOOK,
                '{"cells":[{"cell_type":"code","execution_count":null,"source":["print(42)"],'
                '"outputs":[{"output_type":"display_data","data":{"image/png":"…"}},'
                '{"output_type":"stream","text":["42\\n"]}]}]}',
                ["notebook_strip_outputs", "json_compact"],
                ["notebook_strip_outputs"],
            )
        ],
    ),
}
ORDINARY = "Plain status line: tests passed.\n"


def _shipped(name, root=ROOT):
    return yaml.safe_load((root / f"{name}.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("name", "index"),
    [(name, i) for name, (_, rows) in sorted(CASES.items()) for i in range(len(rows))],
)
def test_packaged_recipe_gives_the_corrected_output(name, index):
    hint, rows = CASES[name]
    text, output, applied, changed = rows[index]
    record = recipes.get_oss_engine().get_recipe(name)
    report = RecipeSDK().apply_builtin(name, input_text=text, filename_hint=hint)
    assert report["output"] == output
    assert (report["ops_applied"], report["ops_changed"]) == (applied, changed)
    assert report["pattern_match"] and not report["warnings"] and not report["ops_skipped"]
    assert report["compression_hint"] == _shipped(name)["action"]["compression_hint"]
    assert RecipeSDK().apply(record, input_text=text, filename_hint=hint) == report
    assert RecipeSDK().apply(ROOT / f"{name}.yaml", input_text=text, filename_hint=hint) == report
    if name.startswith("py-"):
        ast.parse(report["output"])


@pytest.mark.parametrize("name", sorted(set(CASES) - {"cp-sql-normalization"}))
def test_corrected_recipes_leave_ordinary_text_unchanged(name):
    # SQL keyword case is normalized in prose too, as in #739.
    report = RecipeSDK().apply_builtin(name, input_text=ORDINARY, require_match=False)
    assert report["output"] == ORDINARY and not report["ops_changed"]


def test_corrections_name_exactly_the_shipped_operations():
    from tokenpak.compression import _recipe_packaged
    from tokenpak.compression._recipe_ops import OPERATIONS, validate

    assert sorted(_recipe_packaged.CORRECTIONS) == sorted(CASES)
    for name, (shipped, corrected) in _recipe_packaged.CORRECTIONS.items():
        data = _shipped(name)
        assert data["action"]["operations"] == shipped
        if MIRROR.is_dir():
            assert _shipped(name, MIRROR) == data
        validate(data["pattern"], {**data["action"], "operations": corrected})
        assert all(op["type"] in OPERATIONS for op in corrected)
        assert corrected != shipped


@pytest.mark.parametrize(
    ("name", "text", "legacy"),
    [
        ("cp-base64-truncation", '"' + "A" * 80 + '"', '"' + "A" * 80 + '[:64]..."'),
        (
            "py-fstring-simplification",
            'print(f"total {amount}", file=out)\n',
            'print("total {amount}" # f-str, file=out)\n',
        ),
    ],
)
def test_catalog_engine_and_legacy_test_keep_the_shipped_operations(name, text, legacy):
    # Behavior that this change keeps: it also holds on the base commit.
    for path in (ROOT / f"{name}.yaml", *([MIRROR / f"{name}.yaml"] if MIRROR.is_dir() else [])):
        report = RecipeSDK().test(path, input_text=text, filename_hint="app.py")
        assert report["output_preview"] == legacy
        assert report["ops_applied"] == ["regex_replace"]
    record = recipes.get_oss_engine().get_recipe(name)
    assert record.action == _shipped(name)["action"]


def test_apply_leaves_the_caller_record_and_the_table_unchanged():
    from tokenpak.compression import _recipe_packaged

    table = copy.deepcopy(_recipe_packaged.CORRECTIONS)
    name = "cp-base64-truncation"
    text = '"' + "A" * 80 + '"'
    record = recipes.get_oss_engine().get_recipe(name)
    before = copy.deepcopy(record.action)
    assert RecipeSDK().apply(record, input_text=text)["output"] == '"' + "A" * 64 + '..."'
    assert RecipeSDK().apply_builtin(name, input_text=text)["output"] == '"' + "A" * 64 + '..."'
    assert record.action == before == _shipped(name)["action"]
    assert recipes.get_oss_engine().get_recipe(name).action == before
    assert _recipe_packaged.CORRECTIONS == table


def test_records_that_differ_from_the_shipped_ones_run_as_written(tmp_path):
    name = "cp-base64-truncation"
    text = '"' + "A" * 80 + '"'
    record = recipes.get_oss_engine().get_recipe(name)
    shipped = record.action["operations"]
    edited = copy.deepcopy(shipped)
    edited[0]["replacement"] = r"\1!"
    variants = [
        dataclasses.replace(record, action={**record.action, "operations": edited}),
        dataclasses.replace(record, name="my-base64"),
        dataclasses.replace(
            record,
            action={
                **record.action,
                "operations": [
                    *copy.deepcopy(shipped),
                    {"type": "regex_replace", "pattern": "zzz", "replacement": ""},
                ],
            },
        ),
    ]
    outputs = [RecipeSDK().apply(v, input_text=text)["output"] for v in variants]
    assert outputs == [
        '"' + "A" * 80 + '!"',
        '"' + "A" * 80 + '[:64]..."',
        '"' + "A" * 80 + '[:64]..."',
    ]
    data = _shipped(name)
    data["name"] = "my-base64"
    path = tmp_path / "my-base64.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert RecipeSDK().apply(path, input_text=text)["output"] == '"' + "A" * 80 + '[:64]..."'


@pytest.mark.parametrize("name", sorted(CASES))
def test_corrected_records_are_fresh_for_every_call(name):
    hint, rows = CASES[name]
    text = rows[0][0]
    first = RecipeSDK().apply_builtin(name, input_text=text, filename_hint=hint)
    first["ops_applied"].append("caller edit")
    first["warnings"].append("caller edit")
    again = RecipeSDK().apply_builtin(name, input_text=text, filename_hint=hint)
    assert again["ops_applied"] == rows[0][2] and not again["warnings"]
