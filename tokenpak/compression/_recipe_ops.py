# SPDX-License-Identifier: Apache-2.0
"""One operation registry for validation, preview, execution and measurement."""

from __future__ import annotations

import csv
import re
import tokenize
from typing import Any

import yaml

from . import _recipe_data, _recipe_js, _recipe_markdown, _recipe_python, _recipe_text

OPERATIONS = {
    **_recipe_data.OPERATIONS,
    **_recipe_js.OPERATIONS,
    **_recipe_markdown.OPERATIONS,
    **_recipe_python.OPERATIONS,
    **_recipe_text.OPERATIONS,
}
MATCH_KEYS = {
    "extension": "extensions",
    "filename": "filenames",
    "content": "keywords",
    "path_pattern": "path_patterns",
}


def _strings(items: Any, label: str) -> None:
    if not isinstance(items, list) or not items or not all(isinstance(s, str) and s for s in items):
        raise ValueError(f"{label} must be a nonempty list of nonempty strings")


def _validate_operation(op: dict[str, Any]) -> None:
    kind = op.get("type")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("missing operation type")
    if kind not in OPERATIONS:
        # Custom engines have independent parameters. Local execution reports
        # custom operations as skipped and never tries to load arbitrary code.
        return
    for key in (
        "max_length",
        "max_consecutive",
        "max_rows",
        "max_lines_per_run",
        "max_items",
        "max_lines",
        "min_block_lines",
        "min_length",
        "max_trailing_lines",
        "keep_frames",
        "min_occurrences",
        "min_run",
        "context_lines",
    ):
        if key in op:
            minimum = 1 if key in {"keep_frames", "max_lines", "min_occurrences", "min_run"} else 0
            if type(op[key]) is not int or op[key] < minimum:
                raise ValueError(f"{key} must be an integer >= {minimum}")
    for key in (
        "keep_marker",
        "keep_header",
        "strip_before_compare",
        "keep_await_line",
        "keep_describe_structure",
        "keep_first_line",
        "keep_class_docstring",
        "stub_methods",
        "keep_type_hints",
        "keep_decorators",
        "keep_enums",
        "stub_class_bodies",
        "strip_line_comments",
        "collapse_whitespace",
        "keep_headers",
    ):
        if key in op and not isinstance(op[key], bool):
            raise ValueError(f"{key} must be true or false")
    for key in ("suffix", "ellipsis", "ellipsis_row", "stub_body", "stub_catch", "replacement"):
        if key in op and not isinstance(op[key], str):
            raise ValueError(f"{key} must be a string")
    if "indent" in op and op["indent"] is not None:
        indent = op["indent"]
        if (
            type(indent) is not int
            or not 0 <= indent <= 9
            or (kind == "yaml_normalize_indentation" and indent < 2)
        ):
            raise ValueError("expected an integer indentation between 0 and 9 (2 to 9 for YAML)")
    if kind == "regex_replace":
        if op.get("replacement_fn") not in (None, "add_space_after_hash"):
            raise ValueError("unsupported replacement_fn")
        if op.get("scope") not in (None, "inline", "line"):
            raise ValueError("invalid regex scope")
        compiled = _recipe_text.compile_replace(op)
        compiled.sub(op.get("replacement", ""), "")
    if kind in ("js_stub_functions", "python_stub_functions"):
        key = "pattern" if kind == "js_stub_functions" else "function_pattern"
        if key in op:
            re.compile(op[key])
    if kind in ("remove_block", "truncate_after"):
        key = "start_patterns" if kind == "remove_block" else "patterns"
        _strings(op.get(key), key)
        for pattern in op[key]:
            re.compile(pattern)
        if "end_pattern" in op:
            re.compile(op["end_pattern"])
    if kind in ("keyword_filter", "json_keep_keys"):
        key = "keys" if kind == "json_keep_keys" else "keep_keywords"
        _strings(op.get(key), key)
    if kind == "dedup_paragraphs" and "similarity_threshold" in op:
        value = op["similarity_threshold"]
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError("similarity_threshold must be in [0, 1]")
    # Both run-folding operations render the annotation into the output.
    if kind in ("dedup_consecutive_lines", "dedup_repeated_lines") and not isinstance(
        op.get("annotation", ""), str
    ):
        raise ValueError("line annotation must be a string")
    if kind == "json_array_dedup_objects" and not isinstance(op.get("annotation", {}), dict):
        raise ValueError("JSON annotation must be an object")
    if kind == "remove_lines" and op.get("condition") not in ("comment_only", "blank_only"):
        raise ValueError("condition must be comment_only or blank_only")
    # strip_comments shares the implementation; its condition is optional.
    if kind == "strip_comments" and op.get("condition", "comment_only") not in (
        "comment_only",
        "blank_only",
    ):
        raise ValueError("condition must be comment_only or blank_only")
    if kind == "env_dedup_keys" and op.get("keep", "last") not in ("first", "last"):
        raise ValueError("keep must be first or last")
    if kind == "python_docstring_compress" and op.get("mode", "keep_summary") not in (
        "keep_summary",
        "trim",
        "remove",
    ):
        raise ValueError("unknown docstring mode")
    if kind == "python_import_sort" and "order" in op:
        if not isinstance(op["order"], list) or sorted(op["order"]) != [
            "local",
            "stdlib",
            "third_party",
        ]:
            raise ValueError("order must list stdlib, third_party and local once each")


def validate(pattern: Any, action: Any) -> None:
    if not isinstance(pattern, dict) or not isinstance(action, dict):
        raise ValueError("pattern and action must be mappings")
    mode = pattern.get("match")
    if mode != "any":
        if not isinstance(mode, str) or mode not in MATCH_KEYS:
            raise ValueError("invalid or missing pattern.match")
        key = MATCH_KEYS[mode]
        _strings(pattern.get(key), f"pattern.{key}")
        if mode == "path_pattern":
            try:
                for value in pattern[key]:
                    re.compile(value)
            except (re.error, OverflowError) as exc:
                raise ValueError(f"invalid path pattern: {exc}") from exc
    hint = action.get("compression_hint", 0.0)
    if type(hint) not in (int, float) or not 0 <= hint <= 1:
        raise ValueError("action.compression_hint must be a number in [0, 1]")
    ops = action.get("operations")
    if not isinstance(ops, list):
        raise ValueError("action.operations must be a list")
    for i, op in enumerate(ops):
        try:
            if not isinstance(op, dict):
                raise ValueError("expected a mapping")
            _validate_operation(op)
        except (ValueError, TypeError, OverflowError, re.error, IndexError) as exc:
            raise ValueError(f"action.operations[{i}]: {exc}") from exc


def execute(
    text: str, operations: list[dict[str, Any]]
) -> tuple[str, list[str], list[str], list[dict[str, Any]]]:
    """Track attempted and effective operations separately for useful diagnostics."""
    applied = []
    changed = []
    skipped = []
    for i, op in enumerate(operations):
        name = op["type"]
        fn = OPERATIONS.get(name)
        if fn is None:
            skipped.append(
                {"index": i, "type": name, "reason": "custom operation has no local implementation"}
            )
            continue
        try:
            result = fn(text, op)
        except (
            ValueError,
            TypeError,
            RecursionError,
            SyntaxError,
            tokenize.TokenError,
            yaml.YAMLError,
            csv.Error,
        ) as exc:
            # Avoid carrying sample data (e.g. a YAML parser excerpt) into a
            # report. Missing parsers need a specific, actionable explanation.
            reason = (
                'install "tree-sitter>=0.23,<0.27" and "tree-sitter-typescript>=0.23,<0.24" '
                "to enable syntax-aware JS and TS"
                if isinstance(exc.__cause__, ImportError)
                else f"could not transform input ({type(exc).__name__})"
            )
            skipped.append({"index": i, "type": name, "reason": reason})
            continue
        applied.append(name)
        if result != text:
            changed.append(name)
            text = result
    return text, applied, changed, skipped
