"""Edge cases for local previews of multi-line, structured and source data."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest
import yaml

from tokenpak.compression import recipe_sdk
from tokenpak.compression._recipe_ops import OPERATIONS, apply_operation, validate_operation
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError

ROOT = Path(recipe_sdk.__file__).resolve().parents[1] / "recipes_oss"


def _apply(name, text, **params):
    op = {"type": name, **params}
    validate_operation(op)
    return apply_operation(text, op)


def test_fixture_recipes_exercise_all_operation_handlers():
    declared = {
        op["type"]
        for file in ROOT.glob("*.yaml")
        for op in yaml.safe_load(file.read_text(encoding="utf-8"))["action"]["operations"]
    }
    assert set(OPERATIONS) <= declared


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("env_dedup_keys", {"keep": "some"}),
        ("remove_lines", {}),
        ("remove_lines", {"condition": "everything"}),
        ("dedup_repeated_lines", {"min_run": -1}),
        ("dedup_repeated_lines", {"annotation": "\ud800"}),
        ("dedup_paragraphs", {"similarity_threshold": float("nan")}),
        ("dedup_paragraphs", {"similarity_threshold": float("inf")}),
        ("dedup_paragraphs", {"similarity_threshold": 10**400}),
        ("dedup_paragraphs", {"similarity_threshold": True}),
        ("dedup_consecutive_lines", {"strip_before_compare": 0}),
        ("git_diff_compress", {"context_lines": 0.5}),
        ("truncate_after", {"patterns": ["("]}),
        ("truncate_after", {"patterns": [{}]}),
        ("truncate_stack_trace", {"keep_frames": False}),
        ("remove_block", {"start_patterns": [], "end_pattern": "^$"}),
        ("csv_keep_head", {"max_rows": -1}),
        ("csv_keep_head", {"max_rows": []}),
        ("csv_keep_head", {"keep_header": "yes"}),
        ("yaml_normalize_indentation", {"indent": 1}),
        ("yaml_collapse_run_blocks", {"max_lines_per_run": None}),
        ("json_minify", {"indent": 10**400}),
        ("json_array_truncate", {"max_items": True}),
        ("json_array_truncate", {"ellipsis_element": {"oops": float("nan")}}),
        ("json_array_dedup_objects", {"annotation": []}),
        ("json_string_truncate", {"max_length": -1}),
        ("json_keep_keys", {"keys": []}),
        ("json_keep_keys", {"keys": [None]}),
        ("json_keep_keys", {"keys": ["\ud800"]}),
        ("sql_uppercase_keywords", {"strip_comments": 0}),
        ("md_consolidate_links", {"min_occurrences": None}),
        ("md_dedup_list_items", {"scope": "other"}),
        ("md_truncate_code_blocks", {"max_lines": 0}),
        ("python_import_sort", {"order": ["local", "local", "stdlib"]}),
        ("python_stub_functions", {"function_pattern": "("}),
        ("python_class_stub", {"stub_body": "# comment"}),
        ("python_class_stub", {"stub_body": "def ("}),
        ("js_stub_functions", {"pattern": None}),
        ("ts_keep_interfaces_and_types", {"unknown": 1}),
    ],
)
def test_invalid_operation_options_surface_at_validation(tmp_path, name, options):
    path = tmp_path / "recipe.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "check",
                "description": "fixture",
                "category": "general",
                "pattern": {"match": "any"},
                "action": {"operations": [{"type": name, **options}]},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RecipeValidationError, match=r"action.operations\[0\]"):
        RecipeSDK().validate(path)


def test_structure_preserving_json_transforms():
    data = {"label": "αβγδε", "nested": {"items": [1, 2, 3, 4]}, "ok": True}
    preview = _apply("json_array_truncate", json.dumps(data), max_items=2)
    parsed = json.loads(_apply("json_string_truncate", preview, max_length=4, suffix="…"))
    assert parsed == {
        "label": "αβγ…",
        "nested": {"items": [1, 2, {"_truncated": True}]},
        "ok": True,
    }
    assert json.loads(_apply("json_keep_keys", preview, keys=["ok"])) == {"ok": True}
    assert _apply("json_keep_keys", "[1,2]", keys=["ok"]) is None


def test_json_deduplicates_only_equivalent_objects():
    data = [{"k": 1, "t": "a"}, 1, 1, {"k": True, "t": "a"}, {"t": "a", "k": 1}]
    parsed = json.loads(_apply("json_array_dedup_objects", json.dumps(data)))
    assert parsed[1] == {"_deduped": True, "original_count": 2}
    assert parsed[0] == data[0] and parsed[-1]["k"] is True
    assert parsed[2:4] == [1, 1]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("cp-api-response-trimming", '{"items":['),
        ("cfg-yaml-comment-stripping", "key: ["),
        ("py-test-skeleton", "def test_broken(:"),
        ("js-test-skeleton", "test('incomplete', () => {"),
        ("cp-csv-sample-only", 'label,quoted\nA,"open'),
        ("cp-sql-normalization", "select 'unclosed"),
    ],
)
def test_unparseable_samples_stay_visible_and_report_skipped_steps(name, source):
    result = RecipeSDK().test(ROOT / (name + ".yaml"), input_text=source)
    assert result["output_preview"] == source
    assert result["ops_applied"] == []
    assert result["warnings"] and "Skipped" in result["warnings"][0]


def test_csv_counts_records_and_preserves_multiline_quoting():
    text = 'name,message\r\nA,"hello,\r\nworld"\r\nB,second\r\nC,third\r\n'
    assert _apply("csv_keep_head", text, max_rows=1) == (
        'name,message\r\nA,"hello,\r\nworld"\r\n# ... (3 rows total)'
    )
    assert _apply("csv_keep_head", text, max_rows=3) == text
    assert (
        _apply("csv_keep_head", "x\ny\n", keep_header=False, max_rows=1)
        == "x\n# ... (2 rows total)"
    )


def test_yaml_keeps_types_block_scalars_and_aliases():
    source = 'on: "push"\nsteps: &a\n  - run: |\n      # actual command\n      echo yes\n  - name: "# tag" # comment\ncopy: *a\n'
    result = _apply("yaml_strip_comments", source)
    assert yaml.safe_load(result) == yaml.safe_load(source)
    assert "# actual command" in result and "# comment" not in result


def test_sql_protects_literals_identifiers_and_comments():
    source = "select 'a--b  from', \"where\", 'it''s select', $$drop -- table$$ from x -- removed\n where a is null;"
    assert _apply(
        "sql_uppercase_keywords", source, strip_comments=True, collapse_whitespace=True
    ) == (
        "SELECT 'a--b  from', \"where\", 'it''s select', $$drop -- table$$ FROM x WHERE a IS NULL;"
    )


def test_markdown_respects_fences_references_and_sibling_depth():
    protected = "~~~~text\n# untouched\n- a\n- a\n~~~~\n"
    text = "# A\n#### B\n#### C\n" + protected
    assert _apply("md_normalize_heading_levels", text) == "# A\n## B\n## C\n" + protected
    assert _apply("md_dedup_list_items", protected) == protected
    assert (
        _apply("md_truncate_code_blocks", protected[:-5], min_block_lines=1, max_lines=1)
        == protected[:-5]
    )
    links = "[tp-1]: https://prior.test\n[a](https://a.test) [b](https://a.test)\n"
    result = _apply("md_consolidate_links", links)
    assert "[a][tp-2] [b][tp-2]" in result
    assert result.count("https://a.test") == 1


def test_markdown_tables_preserve_nonempty_cells_and_escaped_pipes():
    source = "| label | spare | note |\n| --- | --- | --- |\n| left\\|right | | last |\n"
    out = _apply("md_prune_empty_table_columns", source)
    assert "left\\|right" in out and "last" in out and "spare" not in out


def test_python_edits_respect_byte_offsets_and_surrounding_code(tmp_path):
    marker = tmp_path / "should-not-run"
    source = (
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "def helper(): return 3\n\nclass Suite:\n    @cached\n    async def test_é(self, x: int) -> int:\n"
        "        def nested(): return 42\n        return nested()\n"
        "# unrelated note\nname = '東京'\n"
    )
    out = _apply("python_stub_functions", source, function_pattern="def test_")
    ast.parse(out)
    assert "def helper(): return 3" in out and "nested" not in out
    assert "async def test_é(self, x: int) -> int:" in out and "@cached" in out
    assert out.endswith("# unrelated note\nname = '東京'\n")
    assert not marker.exists()


def test_python_ignores_dynamic_exports_and_does_not_sort_across_statements():
    source = "from __future__ import annotations\nimport sys\nimport abc\ncall()\nfrom . import helper\nimport os\n"
    assert _apply("python_import_sort", source) == (
        "from __future__ import annotations\nimport abc\nimport sys\ncall()\nimport os\nfrom . import helper\n"
    )
    out = _apply("python_init_dedup_all_entries", "__all__ = ['x', *others, 'x', 'y']\n")
    assert ast.unparse(ast.parse(out)) == "__all__ = ['x', *others, 'y']"


def test_javascript_skips_braces_in_comments_quotes_and_templates():
    snippet = 'const keep = "function Outer() { test(); }";\nfunction App({p}) { /* } */ return `hi ${p}`; }\nconst tail = 2;'
    out = _apply("js_stub_functions", snippet)
    assert (
        out
        == 'const keep = "function Outer() { test(); }";\nfunction App({p}) { /* ... */ }\nconst tail = 2;'
    )
    assert (
        _apply("js_stub_arrow_components", "const Card = ({id}) => (<span>{id}</span>);")
        == "const Card = ({id}) => null /* ... */;"
    )


def test_diff_and_trailing_markers_keep_changes_and_intermediate_sections():
    source = "@@ -1,4 +1,4 @@\n-removed\n+added\n old context\n"
    out = _apply("git_diff_compress", source, context_lines=0)
    assert "-removed\n+added" in out and "old context" not in out
    full = "a\n---\n" + "data\n" * 9
    assert _apply("truncate_after", full, patterns=["^---$"]) == full
    assert (
        _apply("remove_block", "header\nimportant", start_patterns=["header"], end_pattern="^$")
        == "header\nimportant"
    )


def test_short_base64_and_existing_markdown_heading_are_unchanged():
    for name, source in (
        ("cp-base64-truncation", '"' + "A" * 64 + '"'),
        ("gen-markdown-formatting-normalization", "## Valid"),
    ):
        assert (
            RecipeSDK().test(ROOT / (name + ".yaml"), input_text=source)["output_preview"] == source
        )


# ── Ambiguous JSON stays unchanged ────────────────────────────────────────────

_JSON_OPS = (
    "json_minify",
    "json_array_truncate",
    "json_string_truncate",
    "json_array_dedup_objects",
    "json_keep_keys",
)
_AMBIGUOUS_JSON = (
    '[{"k":1.0000000000000001},{"k":1.0}]',
    '{"a":1,"a":2}',
    '{"x":{"a":1,"a":1}}',
    '[{"a":1,"a":1},{"a":1}]',
    '{"a":123456789012345678901.0}',
    '{"a":1e400}',
    '{"a":-1e400}',
    '{"a":1e-400}',
    '{"a":1e-99999999999999999999999}',
    '{"a":0e-99999999999999999999999}',
    '{"a":1e99999999999999999999999}',
    '{"a":NaN}',
    '{"a":Infinity}',
    '{"a":-Infinity}',
)


@pytest.mark.parametrize("source", _AMBIGUOUS_JSON)
@pytest.mark.parametrize("name", _JSON_OPS)
def test_ambiguous_json_is_left_unchanged(name, source):
    options = {"keys": ["a", "k"]} if name == "json_keep_keys" else {}
    assert _apply(name, source, **options) is None


@pytest.mark.parametrize("source", _AMBIGUOUS_JSON)
def test_ambiguous_json_is_unchanged_with_a_warning_through_the_sdk(tmp_path, source):
    path = tmp_path / "recipe.yaml"
    operations = [{"type": name} for name in _JSON_OPS if name != "json_keep_keys"]
    operations += [{"type": "json_keep_keys", "keys": ["a", "k"]}, {"type": "json_compact"}]
    path.write_text(
        yaml.safe_dump(
            {
                "name": "check",
                "description": "fixture",
                "category": "json",
                "pattern": {"match": "any"},
                "action": {"operations": operations},
            }
        ),
        encoding="utf-8",
    )
    result = RecipeSDK().test(path, input_text=source)
    assert result["output_preview"] == source
    assert result["ops_applied"] == []
    skipped = [w for w in result["warnings"] if w.startswith("Skipped")]
    assert len(skipped) == len(operations)
    assert RecipeSDK().benchmark(path, samples=[source], runs=1)["compression"]["mean"] == 0


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('{"a": 0.1}', {"a": 0.1}),
        ('{"a": 1.50, "b": 1e2, "c": -0.0}', {"a": 1.5, "b": 100.0, "c": -0.0}),
        ('{"a": 12345678901234567890123}', {"a": 12345678901234567890123}),
        ('[{"k": 1}, {"k": 1.0}, {"k": true}]', [{"k": 1}, {"k": 1.0}, {"k": True}]),
    ],
)
def test_exact_json_numbers_still_compact(source, expected):
    for name in ("json_minify", "json_array_dedup_objects"):
        assert json.loads(_apply(name, source)) == expected
    result = recipe_sdk._apply_operations(source, [{"type": "json_compact"}])
    assert result[1] == ["json_compact"] and json.loads(result[0]) == expected


# ── Markdown list items respect nesting ───────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("- A\n  - x\n- x\n", "- A\n  - x\n- x\n"),
        ("- A\n  - B\n    - x\n  - x\n", "- A\n  - B\n    - x\n  - x\n"),
        ("* x\n- x\n", "* x\n- x\n"),
        ("- x\n- y\n- x\n", "- x\n- y\n"),
        ("- x\n- x  \n", "- x\n"),
        ("- A\n  - x\n- B\n  - x\n", "- A\n  - x\n- B\n  - x\n"),
    ],
)
def test_markdown_list_dedup_compares_items_at_one_level(source, expected):
    assert _apply("md_dedup_list_items", source) == expected


# ── Python edits map AST lines to the same source lines ───────────────────────


@pytest.mark.parametrize("separator", ["\x0c", "\u2028", "\x85", "\x0b", "\x1c"])
def test_python_imports_ignore_characters_that_are_not_python_line_breaks(separator):
    source = f"# page{separator}break\nimport sys\nimport abc\nimport sys\n"
    sorted_source = f"# page{separator}break\nimport abc\nimport sys\nimport sys\n"
    assert _apply("python_import_sort", source) == sorted_source
    deduped = f"# page{separator}break\nimport sys\nimport abc\n"
    assert _apply("python_import_dedup", source) == deduped
    in_string = f"s = 'a{separator}b'\nimport sys\nimport abc\n"
    assert (
        _apply("python_import_sort", in_string) == f"s = 'a{separator}b'\nimport abc\nimport sys\n"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_python_edits_keep_each_line_ending(newline):
    source = newline.join(["import sys", "import abc", "import sys", "x = 1", ""])
    assert _apply("python_import_sort", source) == newline.join(
        ["import abc", "import sys", "import sys", "x = 1", ""]
    )
    assert _apply("python_import_dedup", source) == newline.join(
        ["import sys", "import abc", "x = 1", ""]
    )
    stub = newline.join(["x = 1", "def f():", "    return 2", "y = 3", ""])
    out = _apply("python_stub_functions", stub, function_pattern="def f")
    assert out == newline.join(["x = 1", "def f():", "    ...", "y = 3", ""])
    ast.parse(out)


def test_python_form_feed_before_an_import_is_kept():
    source = "\x0cimport sys\nimport abc\n"
    out = _apply("python_import_sort", source)
    ast.parse(out)
    assert out.count("\x0c") == 1 and "import abc" in out and "import sys" in out


# ── Invalid settings fail validation; accepted extremes run ───────────────────

_WRONG = {
    bool: [0, 1, "true", None, [], {}],
    int: [True, 1.5, float("nan"), float("inf"), "2", None, [], {}, -1],
    str: [None, 1, True, [], {}, "", "\ud800"],
    list: [[], [""], [None], [1], "x", {}, ["\ud800"], None],
    dict: [[], {}, "x", None, {"a": float("nan")}, {"a": "\ud800"}, {"a": object()}],
}


def _invalid_settings():
    for kind, (_, defaults) in sorted(OPERATIONS.items()):
        yield kind, {"surprise": 1}
        for key, default in defaults.items():
            if default is ...:
                yield kind, {key: ...}
            if key in ("keep", "scope", "condition"):
                values = ["other", None, [], 1]
            elif key == "indent":
                values = [True, 1.5, -1, 10, 10**400, "2", None if kind != "json_minify" else []]
            elif key == "similarity_threshold":
                values = [0, -0.5, 1.01, float("nan"), float("inf"), 10**400, True, "0.5", None]
            elif key == "order":
                values = [[], ["stdlib"], ["stdlib", "stdlib", "local"], "stdlib", None]
            elif default is ... and key in ("patterns", "start_patterns", "keys"):
                values = _WRONG[list] + ([["("]] if key != "keys" else [])
            elif default is ... and key == "end_pattern":
                values = _WRONG[str] + ["("]
            elif default is ...:
                values = [None, [], 1]
            else:
                values = _WRONG[type(default)]
                if key in ("function_pattern", "pattern"):
                    values = values + ["("]
                if type(default) is int and key not in _ZERO_OK:
                    values = values + [0]
            required = {k: _VALID_REQUIRED[kind][k] for k, v in defaults.items() if v is ...}
            for value in values:
                yield kind, {**required, key: value}


_ZERO_OK = {"context_lines", "max_trailing_lines", "min_block_lines"}
_VALID_REQUIRED = {
    "remove_lines": {"condition": "blank_only"},
    "remove_block": {"start_patterns": ["^a"], "end_pattern": "^$"},
    "truncate_after": {"patterns": ["^---$"]},
    "json_keep_keys": {"keys": ["a"]},
}
_VALID_REQUIRED.update({kind: {} for kind in OPERATIONS if kind not in _VALID_REQUIRED})


@pytest.mark.parametrize(("name", "options"), list(_invalid_settings()))
def test_every_invalid_setting_is_refused(name, options):
    options = {k: v for k, v in options.items() if v is not ...}
    with pytest.raises(ValueError, match=name):
        validate_operation({"type": name, **options})


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("truncate_after", {"patterns": [" "]}),
        ("truncate_after", {"patterns": ["\t", "x"]}),
        ("remove_block", {"start_patterns": [" "], "end_pattern": " "}),
        ("python_stub_functions", {"function_pattern": " "}),
        ("js_stub_functions", {"pattern": "\t"}),
        ("json_keep_keys", {"keys": [" "]}),
    ],
)
def test_whitespace_only_patterns_and_keys_are_valid(name, options):
    validate_operation({"type": name, **options})


def _extreme_settings():
    for kind, (_, defaults) in sorted(OPERATIONS.items()):
        required = _VALID_REQUIRED[kind]
        for key, default in defaults.items():
            if key == "indent":
                low = None if kind == "json_minify" else 2
                for value in (low, 0 if kind == "json_minify" else 2, 9):
                    yield kind, {**required, key: value}
            elif type(default) is int:
                minimum = 0 if key in _ZERO_OK else 1
                for value in (minimum, 10**400, sys.maxsize + 1):
                    yield kind, {**required, key: value}
            elif key == "similarity_threshold":
                for value in (1, 0.5, 1e-300, 5e-324):
                    yield kind, {**required, key: value}


_SAMPLES = {
    "line_preview": "a\na\na\na\n" + "word " * 30 + "\n\n" + "word " * 30 + "\n---\nb\n",
    "csv_preview": "h\n1\n2\n3\n",
    "yaml_preview": "steps:\n  - run: |\n      a\n      b\n",
    "json_preview": '{"a":[1,2,3],"s":"' + "x" * 30 + '"}',
    "sql_preview": "select 1 -- c\n from x",
    "markdown_preview": "# A\n### B\n- x\n- x\n```\ncode\n```\n",
    "python_preview": "import sys\nimport abc\ndef f():\n    try:\n        a()\n        b()\n    except E:\n        c()\n        d()\n",
    "script_preview": "function App() { return 1; }\ntry { await x; } catch (e) { y(); }\n",
}


@pytest.mark.timeout(30)
@pytest.mark.parametrize(("name", "options"), list(_extreme_settings()))
def test_accepted_extreme_settings_run_through_each_handler(name, options):
    op = {"type": name, **options}
    validate_operation(op)
    handler = OPERATIONS[name][0]
    result = apply_operation(_SAMPLES[handler.__name__], op)
    assert result is None or isinstance(result, str)


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("csv_keep_head", {"max_rows": 1.5}),
        ("dedup_paragraphs", {"similarity_threshold": float("nan")}),
        ("json_keep_keys", {"keys": ["\ud800"]}),
        ("remove_block", {"start_patterns": ["("], "end_pattern": "^$"}),
        ("md_dedup_list_items", {"scope": "file"}),
    ],
)
def test_invalid_settings_stop_every_sdk_command(tmp_path, name, options):
    path = tmp_path / "recipe.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "check",
                "description": "fixture",
                "category": "general",
                "pattern": {"match": "any"},
                "action": {"operations": [{"type": name, **options}]},
            }
        ),
        encoding="utf-8",
    )
    sdk = RecipeSDK()
    for call in (
        sdk.validate,
        lambda p: sdk.test(p, input_text="x"),
        lambda p: sdk.benchmark(p, samples=["x"], runs=1),
    ):
        with pytest.raises(RecipeValidationError, match=r"action.operations\[0\]"):
            call(path)
