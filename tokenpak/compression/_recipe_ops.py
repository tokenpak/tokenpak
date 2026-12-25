"""Registry and option checks for the local catalog preview engine.

Only explicitly registered operations run. Custom engine extensions can
coexist in the YAML and are reported by the SDK as unsupported locally.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable
from typing import Any

from tokenpak.compression._recipe_data import csv_preview, json_preview, sql_preview, yaml_preview
from tokenpak.compression._recipe_markdown import markdown_preview
from tokenpak.compression._recipe_python import python_preview
from tokenpak.compression._recipe_script import script_preview
from tokenpak.compression._recipe_text import line_preview

_Handler = Callable[[str, dict[str, Any]], str | None]
# The second item contains defaults. Ellipsis marks a required recipe setting.
OPERATIONS: dict[str, tuple[_Handler, dict[str, Any]]] = {
    "remove_lines": (line_preview, {"condition": ...}),
    "env_dedup_keys": (line_preview, {"keep": "last"}),
    "dedup_repeated_lines": (line_preview, {"min_run": 3, "annotation": " (×{count})"}),
    "dedup_consecutive_lines": (line_preview, {"strip_before_compare": True}),
    "dedup_paragraphs": (line_preview, {"min_length": 80, "similarity_threshold": 0.95}),
    "remove_block": (line_preview, {"start_patterns": ..., "end_pattern": ..., "max_lines": 30}),
    "truncate_after": (
        line_preview,
        {"patterns": ..., "keep_marker": False, "max_trailing_lines": 5},
    ),
    "truncate_stack_trace": (line_preview, {"keep_frames": 5, "keep_error_line": True}),
    "git_diff_compress": (line_preview, {"context_lines": 2, "keep_headers": True}),
    "csv_keep_head": (
        csv_preview,
        {"keep_header": True, "max_rows": 5, "ellipsis_row": "# ... ({total} rows total)"},
    ),
    "yaml_strip_comments": (yaml_preview, {}),
    "yaml_collapse_run_blocks": (yaml_preview, {"max_lines_per_run": 3}),
    "yaml_normalize_indentation": (yaml_preview, {"indent": 2}),
    "json_minify": (json_preview, {"indent": None}),
    "json_array_truncate": (
        json_preview,
        {"max_items": 3, "ellipsis_element": {"_truncated": True}},
    ),
    "json_string_truncate": (json_preview, {"max_length": 200, "suffix": "..."}),
    "json_array_dedup_objects": (
        json_preview,
        {"annotation": {"_deduped": True, "original_count": "{count}"}},
    ),
    "json_keep_keys": (json_preview, {"keys": ...}),
    "sql_uppercase_keywords": (
        sql_preview,
        {"strip_comments": False, "collapse_whitespace": False},
    ),
    "md_consolidate_links": (markdown_preview, {"min_occurrences": 2}),
    "md_dedup_list_items": (markdown_preview, {"scope": "same_block"}),
    "md_normalize_heading_levels": (markdown_preview, {}),
    "md_prune_empty_table_columns": (markdown_preview, {}),
    "md_truncate_code_blocks": (
        markdown_preview,
        {"max_lines": 20, "ellipsis": "# ... (truncated)", "min_block_lines": 50},
    ),
    "python_class_stub": (
        python_preview,
        {"keep_class_docstring": True, "stub_methods": True, "stub_body": "..."},
    ),
    "python_compress_except_blocks": (
        python_preview,
        {"keep_first_line": True, "stub_body": "..."},
    ),
    "python_import_dedup": (python_preview, {}),
    "python_import_sort": (python_preview, {"order": ["stdlib", "third_party", "local"]}),
    "python_init_dedup_all_entries": (python_preview, {}),
    "python_stub_functions": (
        python_preview,
        {
            "keep_decorators": True,
            "keep_type_hints": True,
            "function_pattern": "def ",
            "stub_body": "...",
        },
    ),
    "js_compress_try_catch": (
        script_preview,
        {"keep_await_line": True, "stub_catch": "catch (e) { /* ... */ }"},
    ),
    "js_import_dedup": (script_preview, {}),
    "js_require_dedup": (script_preview, {}),
    "js_stub_arrow_components": (script_preview, {"stub_body": "=> null /* ... */"}),
    "js_stub_functions": (
        script_preview,
        {"pattern": r"function\s+[A-Z]", "stub_body": "{ /* ... */ }"},
    ),
    "js_stub_test_bodies": (
        script_preview,
        {"keep_describe_structure": True, "stub_body": "{ /* test body */ }"},
    ),
    "ts_keep_interfaces_and_types": (
        script_preview,
        {"keep_enums": True, "stub_class_bodies": True},
    ),
}

_CHOICES = {
    "keep": ("first", "last"),
    "scope": ("same_block",),
    "condition": ("comment_only", "blank_only"),
}
# Regexes and JSON keys are used as written: a space or a tab is a real value,
# so only the empty string counts as missing. Other text must be visible.
_LITERAL_TEXT = frozenset(
    {"keys", "patterns", "start_patterns", "end_pattern", "function_pattern", "pattern"}
)


def _check_option(kind: str, key: str, value: Any, default: Any) -> None:
    if value is ...:
        raise ValueError(f"{key} is required")
    if key in _CHOICES:
        if value not in _CHOICES[key]:
            raise ValueError(f"invalid {key}, expected one of {_CHOICES[key]}")
    elif key in {"order", "keys", "patterns", "start_patterns"}:
        if (
            not isinstance(value, list)
            or not value
            or not all(
                isinstance(v, str) and (v if key in _LITERAL_TEXT else v.strip()) for v in value
            )
        ):
            raise ValueError(f"{key} needs a non-empty list of strings")
        if key == "order" and sorted(value) != sorted(default):
            raise ValueError("order needs each import group once")
        for item in value:
            item.encode("utf-8")
            if key in {"patterns", "start_patterns"}:
                re.compile(item)
    elif key == "indent":
        if value is None and kind == "json_minify":
            return
        minimum = 2 if kind.startswith("yaml_") else 0
        if type(value) is not int or not minimum <= value <= 9:
            raise ValueError(f"indent must be an integer from {minimum} to 9")
    elif key == "similarity_threshold":
        if type(value) not in (float, int) or not 0 < value <= 1:
            raise ValueError("similarity_threshold must be a number above 0 and at most 1")
    elif type(default) is bool:
        if type(value) is not bool:
            raise ValueError(f"{key} must be a boolean")
    elif type(default) is int:
        minimum = 0 if key in {"context_lines", "max_trailing_lines", "min_block_lines"} else 1
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} must be an integer >= {minimum}")
    elif isinstance(default, dict):
        if not isinstance(value, dict) or not value or not all(isinstance(k, str) for k in value):
            raise ValueError(f"{key} must be a non-empty JSON object")
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    else:
        if not isinstance(value, str) or not (value if key in _LITERAL_TEXT else value.strip()):
            raise ValueError(f"{key} must be a non-empty string")
        value.encode("utf-8")
        if key in {"function_pattern", "end_pattern", "pattern"}:
            re.compile(value)
        if key == "stub_body" and kind.startswith("python_"):
            if not ast.parse(value.strip()).body:
                raise ValueError("stub_body must contain a Python statement")


def validate_operation(op: dict[str, Any]) -> None:
    kind = op["type"]
    _, defaults = OPERATIONS[kind]
    for key in op:
        if key != "type" and key not in defaults:
            raise ValueError(f"unknown {kind} option {key!r}")
    for key, default in defaults.items():
        try:
            _check_option(kind, key, op.get(key, default), default)
        except (TypeError, ValueError, OverflowError, SyntaxError, re.error, RecursionError) as exc:
            raise ValueError(f"{kind}.{key}: {exc}") from exc


def apply_operation(text: str, op: dict[str, Any]) -> str | None:
    handler, defaults = OPERATIONS[op["type"]]
    return handler(text, {**defaults, **op})
