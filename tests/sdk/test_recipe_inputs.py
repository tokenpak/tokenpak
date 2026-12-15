# SPDX-License-Identifier: Apache-2.0
"""Each recipe field that RecipeSDK.apply reads is refused by name when malformed."""

import errno
import importlib.util
import math
from pathlib import Path

import pytest
import yaml

from tokenpak.compression import recipe_sdk, recipes
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError
from tokenpak.compression.recipes import CompressionRecipe

HAS_TS = importlib.util.find_spec("tree_sitter_typescript") is not None


def _data(operations, *, pattern=None, **fields):
    return {
        "name": "example",
        "category": "general",
        "description": "Test",
        "pattern": {"match": "any"} if pattern is None else pattern,
        "action": {"operations": operations},
        **fields,
    }


def _apply(operations, text="a\na\na\nb\n", **fields):
    record = CompressionRecipe.from_dict(_data(operations, **fields), source="test")
    return RecipeSDK().apply(record, input_text=text, filename_hint="x.txt")


BAD_OPERATIONS = [
    # Counts: integers at or above their minimum, never booleans or fractions.
    ({"type": "truncate_lines", "max_length": True}, "max_length"),
    ({"type": "truncate_lines", "max_length": 1.5}, "max_length"),
    ({"type": "truncate_lines", "max_length": -1}, "max_length"),
    ({"type": "truncate_lines", "max_length": "80"}, "max_length"),
    ({"type": "truncate_lines", "max_length": math.nan}, "max_length"),
    ({"type": "truncate_stack_trace", "keep_frames": 0}, "keep_frames"),
    # Flags: true or false only.
    ({"type": "git_diff_compress", "keep_headers": "yes"}, "keep_headers"),
    ({"type": "git_diff_compress", "keep_headers": 1}, "keep_headers"),
    ({"type": "truncate_after", "patterns": ["x"], "keep_marker": None}, "keep_marker"),
    # Text parameters.
    ({"type": "json_string_truncate", "suffix": 5}, "suffix"),
    ({"type": "json_array_truncate", "ellipsis": ["..."]}, "ellipsis"),
    ({"type": "csv_keep_head", "ellipsis_row": None}, "ellipsis_row"),
    ({"type": "python_stub_functions", "stub_body": 1}, "stub_body"),
    ({"type": "js_compress_try_catch", "stub_catch": False}, "stub_catch"),
    ({"type": "regex_replace", "pattern": "a", "replacement": 5}, "replacement"),
    # Indentation.
    ({"type": "json_minify", "indent": True}, "indentation"),
    ({"type": "json_minify", "indent": "2"}, "indentation"),
    ({"type": "json_minify", "indent": 10}, "indentation"),
    ({"type": "json_minify", "indent": -1}, "indentation"),
    ({"type": "yaml_normalize_indentation", "indent": 1}, "indentation"),
    # Regular expressions.
    ({"type": "regex_replace", "pattern": "a", "replacement_fn": "upper"}, "replacement_fn"),
    ({"type": "regex_replace", "pattern": "a", "scope": "file"}, "scope"),
    ({"type": "regex_replace", "pattern": "a", "flags": {"IGNORECASE": True}}, "flags"),
    ({"type": "regex_replace", "pattern": "a", "flags": 2}, "flags"),
    ({"type": "regex_replace", "pattern": "a", "flags": "BOGUS"}, "flag"),
    ({"type": "regex_replace", "pattern": "a", "flags": ["BOGUS"]}, "flag"),
    ({"type": "regex_replace", "pattern": "a", "flags": [5]}, "flag"),
    ({"type": "regex_replace"}, "pattern"),
    ({"type": "regex_replace", "pattern": ""}, "pattern"),
    ({"type": "regex_replace", "pattern": 5}, "pattern"),
    ({"type": "regex_replace", "pattern": "("}, "operations\\[0\\]"),
    ({"type": "remove_block", "start_patterns": ["("]}, "operations\\[0\\]"),
    ({"type": "python_stub_functions", "function_pattern": "("}, "operations\\[0\\]"),
    # Lists of keys and keywords.
    ({"type": "keyword_filter", "keep_keywords": []}, "keep_keywords"),
    ({"type": "keyword_filter", "keep_keywords": "ERROR"}, "keep_keywords"),
    ({"type": "keyword_filter", "keep_keywords": [5]}, "keep_keywords"),
    ({"type": "keyword_filter", "keep_keywords": [""]}, "keep_keywords"),
    ({"type": "json_keep_keys", "keys": []}, "keys"),
    # Thresholds.
    ({"type": "dedup_paragraphs", "similarity_threshold": True}, "similarity_threshold"),
    ({"type": "dedup_paragraphs", "similarity_threshold": "0.5"}, "similarity_threshold"),
    ({"type": "dedup_paragraphs", "similarity_threshold": 1.5}, "similarity_threshold"),
    ({"type": "dedup_paragraphs", "similarity_threshold": -0.1}, "similarity_threshold"),
    ({"type": "dedup_paragraphs", "similarity_threshold": math.nan}, "similarity_threshold"),
    # Annotations rendered into the output.
    ({"type": "dedup_repeated_lines", "annotation": 5}, "annotation"),
    ({"type": "dedup_consecutive_lines", "annotation": 5}, "annotation"),
    ({"type": "dedup_consecutive_lines", "annotation": None}, "annotation"),
    ({"type": "json_array_dedup_objects", "annotation": "x"}, "annotation"),
    # Fixed sets.
    ({"type": "remove_lines"}, "condition"),
    ({"type": "remove_lines", "condition": "bogus"}, "condition"),
    ({"type": "strip_comments", "condition": "bogus"}, "condition"),
    ({"type": "strip_comments", "condition": None}, "condition"),
    ({"type": "env_dedup_keys", "keep": "middle"}, "keep"),
    ({"type": "python_docstring_compress", "mode": "shorten"}, "docstring mode"),
    ({"type": "python_import_sort", "order": "stdlib"}, "order"),
    ({"type": "python_import_sort", "order": ["stdlib", "stdlib", "local"]}, "order"),
    ({"type": "python_import_sort", "order": ["stdlib", "third_party"]}, "order"),
    ({"type": "python_import_sort", "order": ("local", "stdlib", "third_party")}, "order"),
    ({"type": "python_import_sort", "order": {"local": 1, "stdlib": 2, "third_party": 3}}, "order"),
    # The operation itself.
    ({"type": 5}, "operation type"),
    ({"type": ""}, "operation type"),
    ({"type": "   "}, "operation type"),
    ({}, "operation type"),
    (5, "expected a mapping"),
]


@pytest.mark.parametrize(("operation", "message"), BAD_OPERATIONS)
def test_malformed_operations_are_refused_by_name(operation, message):
    with pytest.raises(RecipeValidationError, match=message):
        _apply([operation])


@pytest.mark.parametrize(
    ("operation", "text", "expected"),
    [
        ({"type": "strip_comments"}, "# c\nx\n\n", "x\n\n"),
        ({"type": "strip_comments", "condition": "blank_only"}, "# c\nx\n\n", "# c\nx\n"),
        ({"type": "dedup_consecutive_lines", "annotation": " (x{count})"}, "a\na\na\n", None),
        ({"type": "truncate_lines", "max_length": 10**400}, "abc\n", "abc\n"),
        ({"type": "git_diff_compress", "keep_headers": False}, "plain\n", None),
        ({"type": "regex_replace", "pattern": "A", "flags": "IGNORECASE"}, "a\n", "\n"),
        ({"type": "regex_replace", "pattern": "A", "flags": ["i"]}, "a\n", "\n"),
        # Each fixed set belongs to its own operation; other operations ignore the key.
        ({"type": "truncate_lines", "condition": "other"}, "abc\n", "abc\n"),
        ({"type": "truncate_lines", "keep": "middle"}, "abc\n", "abc\n"),
        ({"type": "truncate_lines", "mode": "shorten"}, "abc\n", "abc\n"),
    ],
)
def test_accepted_values_run(operation, text, expected):
    result = _apply([operation], text=text)
    assert result["ops_applied"] == [operation["type"]]
    if expected is not None:
        assert result["output"] == expected


def test_custom_operations_keep_their_own_parameters():
    result = _apply([{"type": "custom_brand_rule", "max_length": "any", "flags": {"x": 1}}])
    assert result["ops_skipped"][0]["type"] == "custom_brand_rule"
    assert result["output"] == "a\na\na\nb\n"


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ({"match": "extension", "extensions": ".py"}, "pattern.extensions"),
        ({"match": "extension", "extensions": [5]}, "pattern.extensions"),
        ({"match": "extension", "extensions": [""]}, "pattern.extensions"),
        ({"match": "extension", "extensions": []}, "pattern.extensions"),
        ({"match": "extension"}, "pattern.extensions"),
        ({"match": "bogus"}, "pattern.match"),
        ({"match": ["extension"]}, "pattern.match"),
        ({"match": {"extension": 1}}, "pattern.match"),
        ({"match": 5}, "pattern.match"),
        ({}, "pattern.match"),
    ],
)
def test_malformed_patterns_are_refused_by_name(pattern, message):
    with pytest.raises(RecipeValidationError, match=message):
        _apply([], pattern=pattern)


@pytest.mark.parametrize("action", [["x"], "x", None, 5])
def test_non_mapping_action_is_refused(tmp_path, action):
    data = _data([])
    data["action"] = action
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="mappings"):
        RecipeSDK().apply(path, input_text="x")


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"name": "bad\ud800"}, "name"),
        ({"category": "\ud800"}, "category"),
        ({"description": "d\ud800"}, "description"),
        ({"action": {"operations": [{"type": "custom\ud800"}]}}, "action.operations\\[0\\].type"),
        (
            {
                "action": {
                    "operations": [
                        {"type": "regex_replace", "pattern": "a", "replacement": "\ud800"}
                    ]
                }
            },
            "action.operations\\[0\\].replacement",
        ),
        (
            {
                "action": {
                    "operations": [
                        {"type": "dedup_repeated_lines", "annotation": " \ud800 {count}"}
                    ]
                }
            },
            "action.operations\\[0\\].annotation",
        ),
        (
            {"action": {"operations": [{"type": "json_string_truncate", "suffix": "\udcff"}]}},
            "action.operations\\[0\\].suffix",
        ),
        (
            {"pattern": {"match": "content", "keywords": ["ok", "\ud800"]}},
            "pattern.keywords\\[1\\]",
        ),
        ({"action": {"operations": [], "\ud800": 1}}, "action"),
    ],
)
def test_text_that_is_not_utf8_is_refused_before_output(change, field):
    data = {**_data([]), **change}
    record = CompressionRecipe.from_dict(data, source="test")
    with pytest.raises(RecipeValidationError, match=f"{field} must be valid UTF-8"):
        RecipeSDK().apply(record, input_text="a\na\na\n")


def test_record_object_needs_string_fields():
    record = CompressionRecipe.from_dict(_data([]), source="test")
    broken = CompressionRecipe(
        name=5,
        category=record.category,
        description=record.description,
        pattern=record.pattern,
        action=record.action,
    )
    with pytest.raises(RecipeValidationError, match="string name, category and description"):
        RecipeSDK().apply(broken, input_text="x")


@pytest.mark.parametrize(
    "name", ["../cp-log-output-compression", "CP-LOG", "a/b", "a.yaml", "", " x"]
)
def test_builtin_names_are_not_paths(name):
    with pytest.raises(RecipeValidationError, match="not a file path"):
        RecipeSDK().apply_builtin(name, input_text="x")


def test_packaged_file_must_hold_the_named_record(tmp_path, monkeypatch):
    (tmp_path / "renamed.yaml").write_text(
        yaml.safe_dump(_data([], name="other")), encoding="utf-8"
    )
    monkeypatch.setattr(recipes, "_OSS_RECIPES_DIR", tmp_path)
    recipe_sdk._builtin_recipe.cache_clear()
    try:
        with pytest.raises(RecipeValidationError, match="name mismatch"):
            RecipeSDK().apply_builtin("renamed", input_text="x")
    finally:
        recipe_sdk._builtin_recipe.cache_clear()


@pytest.mark.parametrize(
    ("operation", "text"),
    [
        ({"type": "json_keep_keys", "keys": ["a"]}, "[1, 2]"),
        ({"type": "json_keep_keys", "keys": ["a"]}, '"text"'),
        ({"type": "notebook_strip_outputs"}, "[1]"),
        ({"type": "json_array_dedup_objects"}, "   \n"),
        ({"type": "json_array_dedup_objects"}, "1\n[2]\n"),
        ({"type": "json_array_dedup_objects"}, '{"a": 1}\n\n[2]\n'),
        ({"type": "json_minify"}, '{"a": 1}\n{"a": 2}\n'),
        ({"type": "json_compact"}, '{"a": 1}\n{"a": 2}\n'),
    ],
)
def test_json_operations_keep_other_shapes_and_explain(operation, text):
    result = _apply([operation], text=text)
    assert result["output"] == text
    (skipped,) = result["ops_skipped"]
    assert skipped["reason"].startswith("could not transform input")


def test_json_lines_objects_are_deduplicated():
    text = '{"a": 1}\n{"a": 1}\n{"a": 2}\n'
    result = _apply([{"type": "json_array_dedup_objects"}], text=text)
    assert result["output"] == '{"a":1}\n{"a":2}'


@pytest.mark.skipif(not HAS_TS, reason="tree-sitter-typescript is not installed")
def test_unparseable_script_is_kept_and_explained():
    result = _apply([{"type": "js_stub_functions"}], text="function (")
    assert result["output"] == "function ("


def _stat_fails_for(monkeypatch, name, error):
    """Make Path.stat raise ``error`` for one packaged file only."""
    real = Path.stat

    def stat(path, *args, **kwargs):
        if path.name == f"{name}.yaml":
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)


def _windows_error(code, message):
    error = OSError(errno.EINVAL, message)
    error.winerror = code
    return error


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENAMETOOLONG, "File name too long"),
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
        NotADirectoryError(errno.ENOTDIR, "Not a directory"),
        _windows_error(123, "The filename, directory name, or volume label syntax is incorrect"),
        _windows_error(206, "The filename or extension is too long"),
    ],
)
def test_builtin_names_the_file_system_does_not_hold_are_unknown(monkeypatch, error):
    with pytest.raises(RecipeValidationError, match="Unknown built-in recipe"):
        RecipeSDK().apply_builtin("a" * 300, input_text="x")
    _stat_fails_for(monkeypatch, "b" * 300, error)
    recipe_sdk._builtin_recipe.cache_clear()
    try:
        with pytest.raises(RecipeValidationError, match="Unknown built-in recipe 'b{300}'"):
            RecipeSDK().apply_builtin("b" * 300, input_text="x")
    finally:
        recipe_sdk._builtin_recipe.cache_clear()


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        OSError(errno.EIO, "Input/output error"),
        OSError(errno.ELOOP, "Too many levels of symbolic links"),
        OSError("no errno"),
        _windows_error(21, "The device is not ready"),
        _windows_error(1921, "The name of the file cannot be resolved by the system"),
    ],
)
def test_builtin_lookup_that_cannot_run_is_not_called_unknown(monkeypatch, error):
    _stat_fails_for(monkeypatch, "cp-log-output-compression", error)
    recipe_sdk._builtin_recipe.cache_clear()
    try:
        with pytest.raises(
            RecipeValidationError, match="Cannot read built-in recipe 'cp-log-output-compression'"
        ) as caught:
            RecipeSDK().apply_builtin("cp-log-output-compression", input_text="x")
        assert caught.value.__cause__ is error
    finally:
        recipe_sdk._builtin_recipe.cache_clear()
    monkeypatch.undo()
    out = RecipeSDK().apply_builtin("cp-log-output-compression", input_text="x\n")
    assert out["output"] == "x\n"


def test_builtin_lookup_reads_the_real_file_status(monkeypatch, tmp_path):
    """A directory is not a recipe, and a symlink loop is not a missing file."""
    (tmp_path / "folder.yaml").mkdir()
    monkeypatch.setattr(recipes, "_OSS_RECIPES_DIR", tmp_path)
    recipe_sdk._builtin_recipe.cache_clear()
    try:
        for name in ("folder", "missing"):
            with pytest.raises(RecipeValidationError, match=f"Unknown built-in recipe '{name}'"):
                RecipeSDK().apply_builtin(name, input_text="x")
        try:
            (tmp_path / "loop.yaml").symlink_to(tmp_path / "loop.yaml")
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks are not available here: {exc}")
        with pytest.raises(RecipeValidationError, match="Cannot read built-in recipe 'loop'"):
            RecipeSDK().apply_builtin("loop", input_text="x")
    finally:
        recipe_sdk._builtin_recipe.cache_clear()
