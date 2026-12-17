"""Edge cases for local previews of multi-line, structured and source data."""

from __future__ import annotations

import ast
import json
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
