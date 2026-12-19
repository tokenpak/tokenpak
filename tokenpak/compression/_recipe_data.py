"""Local data previews. Parse structure before deciding which fields to elide."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from decimal import Decimal
from typing import Any, NoReturn

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _exact_float(text: str) -> float:
    # A float that writes back as a different decimal (too many digits, an
    # overflow to infinity or an underflow to zero) would change the data.
    value = float(text)
    try:
        exact = math.isfinite(value) and Decimal(repr(value)) == Decimal(text)
    except ArithmeticError:  # An exponent beyond the decimal module's range.
        exact = False
    if not exact:
        raise ValueError(f"JSON number {text[:40]} has no exact float form")
    return value


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not a JSON value")


def load_exact_json(text: str) -> Any:
    """Parse JSON whose values survive a parse and dump unchanged.

    Raise ``ValueError`` for a duplicate key in any object, a number that a
    float cannot hold exactly, and NaN or Infinity. Previews leave such input
    unchanged, because dropping a key or rounding a number changes the data.
    """
    return json.loads(
        text,
        object_pairs_hook=_unique_keys,
        parse_float=_exact_float,
        parse_constant=_no_constant,
    )


def _compact(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _dedup(items: list[Any], annotation: dict[str, Any]) -> list[Any]:
    # Sort only the comparison key. Preserve the first occurrence's field order
    # and never merge scalar entries or objects with different values.
    keys = [
        json.dumps(x, sort_keys=True, ensure_ascii=False) if isinstance(x, dict) else None
        for x in items
    ]
    counts: dict[str, int] = {}
    for key in keys:
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
    result = []
    for item, key in zip(items, keys):
        if key is None:
            result.append(item)
            continue
        count = counts.pop(key, 0)
        if count:
            result.append(item)
        if count > 1:
            result.append({k: count if v == "{count}" else v for k, v in annotation.items()})
    return result


def json_preview(text: str, op: dict[str, Any]) -> str | None:
    kind = op["type"]

    def visit(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: visit(item) for key, item in value.items()}
        if isinstance(value, list):
            if kind == "json_array_truncate" and len(value) > op["max_items"]:
                return [visit(x) for x in value[: op["max_items"]]] + [op["ellipsis_element"]]
            if kind == "json_array_dedup_objects":
                value = _dedup(value, op["annotation"])
            return [visit(x) for x in value]
        if (
            kind == "json_string_truncate"
            and isinstance(value, str)
            and len(value) > op["max_length"]
        ):
            limit = op["max_length"]
            suffix = op["suffix"][:limit]
            return value[: limit - len(suffix)] + suffix
        return value

    try:
        value = load_exact_json(text)
        if kind == "json_keep_keys":
            if not isinstance(value, dict):
                return None
            value = {k: v for k, v in value.items() if k in op["keys"]}
        elif kind == "json_minify":
            if op["indent"] is not None:
                pretty = json.dumps(value, indent=op["indent"], ensure_ascii=False, allow_nan=False)
                pretty.encode("utf-8")
                return pretty
        else:
            value = visit(value)
        result = _compact(value)
        result.encode("utf-8")
        return result
    except (ValueError, RecursionError, OverflowError):
        return None


def csv_preview(text: str, op: dict[str, Any]) -> str | None:
    # line_num counts physical lines, so quoted newlines never split a record.
    lines = io.StringIO(text, newline="")
    first_line = text.partition("\n")[0]
    delimiter = "\t" if "\t" in first_line and "," not in first_line else ","
    reader = csv.reader(lines, delimiter=delimiter, strict=True)
    limit = op["max_rows"] + int(op["keep_header"])
    kept = rows = 0
    try:
        for row in reader:
            if row:
                rows += 1
            if rows <= limit:
                kept = lines.tell()
    except csv.Error:
        return None
    if rows <= limit:
        return text
    total = rows - int(op["keep_header"])
    return text[:kept] + str(op["ellipsis_row"]).replace("{total}", str(total))


def yaml_preview(text: str, op: dict[str, Any]) -> str | None:
    # Work on the syntax tree rather than constructing and dumping Python
    # objects. Keep quoted hashes, literal blocks, key order, aliases and tags.
    seen: set[int] = set()

    def shorten(node: Node) -> None:
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, MappingNode):
            for key, child in node.value:
                if (
                    isinstance(key, ScalarNode)
                    and key.value == "run"
                    and isinstance(child, ScalarNode)
                ):
                    lines = child.value.splitlines()
                    limit = op["max_lines_per_run"]
                    if len(lines) > limit:
                        child.value = (
                            "\n".join(lines[:limit]) + f"\n# ... {len(lines) - limit} more lines\n"
                        )
                        child.style = "|"
                else:
                    shorten(child)
        elif isinstance(node, SequenceNode):
            for item in node.value:
                shorten(item)

    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        if root is None:
            return None
        if op["type"] == "yaml_collapse_run_blocks":
            shorten(root)
        result: str = yaml.serialize(
            root, Dumper=yaml.SafeDumper, indent=op.get("indent", 2), allow_unicode=True
        )
        return result
    except (yaml.YAMLError, ValueError, RecursionError):
        return None


_SQL_WORDS = frozenset(
    "select insert into update set delete from where order by group having asc desc limit offset "
    "as on and or not in is null true false like exists between distinct all any with recursive "
    "join left right outer inner cross full natural using union except intersect case when then "
    "else end values returning create drop alter table index view primary key references default "
    "count sum min max avg over partition cast if coalesce fetch first rows only".split()
)
_SQL_TOKENS = re.compile(
    r"""'(?:''|[^'])*'|"(?:""|[^"])*"|\x60[^\x60]*\x60|\[[^\]]*\]|"""
    r"\$(?P<tag>\w*)\$[\s\S]*?\$(?P=tag)\$|/\*[\s\S]*?\*/|--[^\r\n]*|[a-zA-Z_]\w*|\s+|."
)


def sql_preview(text: str, op: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for match in _SQL_TOKENS.finditer(text):
        token = match[0]
        if (
            token in {"'", '"', chr(96), "["}
            or text.startswith("/*", match.start())
            and token == "/"
        ):
            return None  # Unclosed quote or comment.
        if token.startswith("--") and op["strip_comments"]:
            continue
        if token.isspace() and op["collapse_whitespace"]:
            if parts and parts[-1] != " ":
                # Retained line comments must still end at a newline.
                parts.append("\n" if parts[-1].startswith("--") else " ")
            continue
        parts.append(token.upper() if token.lower() in _SQL_WORDS else token)
    return "".join(parts).rstrip()
