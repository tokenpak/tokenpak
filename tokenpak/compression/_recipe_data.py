# SPDX-License-Identifier: Apache-2.0
"""Structural data transformations for local recipe previews."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

import yaml

_Op = dict[str, Any]


def _json_value(value: Any, op: _Op) -> Any:
    """Walk only the retained portion. Markers are not recursively transformed."""
    kind = op["type"]
    if isinstance(value, dict):
        return {k: _json_value(v, op) for k, v in value.items()}
    if isinstance(value, str) and kind == "json_string_truncate":
        limit = op.get("max_length", 200)
        if len(value) > limit:
            return value[:limit] + op.get("suffix", "...")
    if not isinstance(value, list):
        return value
    if kind == "json_array_truncate":
        limit = op.get("max_items", 3)
        kept = [_json_value(v, op) for v in value[:limit]]
        if len(value) > limit:
            kept.append(op.get("ellipsis_element", {"_truncated": True}))
        return kept
    if kind == "json_array_dedup_objects":
        # Detect repeats before recursively reducing nested values. A reduction
        # may make originally distinct objects look identical.
        seen: set[str] = set()
        result = []
        for item in value:
            if isinstance(item, dict):
                key = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if key in seen:
                    continue
                seen.add(key)
            result.append(_json_value(item, op))
        if len(result) < len(value) and op.get("annotation") is not None:
            marker = op["annotation"]
            result.append({k: len(value) if v == "{count}" else v for k, v in marker.items()})
        return result
    return [_json_value(item, op) for item in value]


def _notebook(data: dict[str, Any]) -> None:
    """Reduce rich output objects without rewriting source strings."""
    for cell in data.get("cells", [data]):
        if not isinstance(cell, dict):
            continue
        if "execution_count" in cell:
            cell["execution_count"] = None
        for output in cell.get("outputs") or []:
            if not isinstance(output, dict):
                continue
            if "execution_count" in output:
                output["execution_count"] = None
            mime = output.get("data", output)
            if isinstance(mime, dict):
                for key in mime:
                    if key.startswith("image/"):
                        mime[key] = "…"


def _json(text: str, op: _Op) -> str:
    kind = op["type"]
    lines = False
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        if kind != "json_array_dedup_objects":
            raise
        value = [json.loads(s) for s in text.splitlines() if s.strip()]
        if not value or not all(isinstance(row, dict) for row in value):
            raise ValueError("expected JSON objects, one per line")
        lines = True
    if kind in ("json_compact", "json_minify") and op.get("indent") is None:
        # Keep the original spelling of numbers and duplicate keys. Only
        # remove whitespace outside string tokens after validating JSON.
        return re.sub(r'"(?:[^"\\]|\\.)*"|\s+', lambda m: m[0] if m[0][0] == '"' else "", text)
    if kind in ("json_keep_keys", "notebook_strip_outputs"):
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        if kind == "json_keep_keys":
            names = set(op["keys"])
            value = {k: v for k, v in value.items() if k in names}
        else:
            _notebook(value)
    elif kind != "json_minify":
        value = _json_value(value, op)
    if lines:
        return "\n".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in value
        )
    return json.dumps(value, indent=op.get("indent"), ensure_ascii=False, separators=(",", ":"))


def _csv(text: str, op: _Op) -> str:
    """Keep logical records, including quoted newlines, in their original dialect."""
    first = text.partition("\n")[0]
    delimiter = "\t" if first.count("\t") > first.count(",") else ","
    stream = io.StringIO(text, newline="")
    rows = csv.reader(stream, delimiter=delimiter, strict=True)
    header = int(op.get("keep_header", True))
    stop = op.get("max_rows", 5) + header
    count = end = 0
    for count, _ in enumerate(rows, 1):
        if count == stop:
            end = stream.tell()
    if count <= stop:
        return text
    marker: str = op.get("ellipsis_row", "").replace("{total}", str(count - header))
    return text[:end] + marker


def _yaml(text: str, op: _Op) -> str:
    # Operate on nodes, not Python values. Prevent conversion of values such
    # as an unquoted workflow key 'on' to True when round-tripping.
    roots = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    if not roots:
        return ""
    if op["type"] == "yaml_collapse_run_blocks":
        pending = roots.copy()
        seen = set()
        limit = op.get("max_lines_per_run", 3)
        while pending:
            node = pending.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, yaml.MappingNode):
                for key, value in node.value:
                    if key.value == "run" and isinstance(value, yaml.ScalarNode):
                        lines = value.value.splitlines()
                        if len(lines) > limit:
                            value.value = "\n".join([*lines[:limit], "# …"]) + "\n"
                    pending.append(value)
            elif isinstance(node, yaml.SequenceNode):
                pending.extend(node.value)
    out: str = yaml.serialize_all(
        roots,
        Dumper=yaml.SafeDumper,
        allow_unicode=True,
        width=1_000_000,
        indent=op.get("indent", 2),
    )
    return out


def _env(text: str, op: _Op) -> str:
    rows = text.splitlines(keepends=True)
    seen: set[str] = set()
    order = range(len(rows))
    for i in order if op.get("keep") == "first" else reversed(order):
        key = re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=", rows[i])
        if key:
            if key[1] in seen:
                rows[i] = ""
            else:
                seen.add(key[1])
    return "".join(rows)


_SQL_KEYWORDS = frozenset(
    "select distinct from where having order group by limit offset returning as and or not null"
    " insert delete into values create table view drop alter with update set inner outer left right"
    " full cross join on union all case when then else end is in like asc desc between exists".split()
)
_SQL_TOKENS = re.compile(
    r"""'(?:''|[^'])*'|"(?:""|[^"])*"|/\*[\s\S]*?\*/|--[^\n]*|\b\w+\b|[ \t]+"""
)


def _sql(text: str, op: _Op) -> str:
    def rewrite(m: re.Match[str]) -> str:
        token = m[0]
        if token.startswith("--") and op.get("strip_line_comments"):
            return ""
        if token.isspace() and op.get("collapse_whitespace"):
            return " "
        return token.upper() if token.lower() in _SQL_KEYWORDS else token

    return _SQL_TOKENS.sub(rewrite, text)


OPERATIONS = {
    "json_array_truncate": _json,
    "json_string_truncate": _json,
    "json_keep_keys": _json,
    "json_array_dedup_objects": _json,
    "json_minify": _json,
    "json_compact": _json,
    "notebook_strip_outputs": _json,
    "yaml_strip_comments": _yaml,
    "yaml_collapse_run_blocks": _yaml,
    "yaml_normalize_indentation": _yaml,
    "csv_keep_head": _csv,
    "env_dedup_keys": _env,
    "sql_uppercase_keywords": _sql,
}
