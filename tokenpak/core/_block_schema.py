# SPDX-License-Identifier: Apache-2.0
"""Check a block document against the packaged v1.0 JSON Schema.

This reads the subset of Draft-07 that ``tokenpak-v1.0.json`` uses, so the
profiles of the validator need no optional dependency. It is stricter than a
plain Draft-07 run in three points: a number must be finite, ``date-time`` must
be an RFC 3339 timestamp with a UTC offset, and a pattern has the ECMA 262
meaning (``$`` does not match before a final newline, ``\\d`` is ASCII only).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any, NamedTuple, cast

ASSERTIONS = frozenset(
    {
        "$ref",
        "additionalProperties",
        "enum",
        "format",
        "items",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "pattern",
        "properties",
        "required",
        "type",
        "uniqueItems",
    }
)

_TYPE_NAMES = {
    "array": "an array",
    "boolean": "a boolean",
    "integer": "an integer",
    "number": "a finite number",
    "object": "an object",
    "string": "a string",
}
_DATE_TIME = re.compile(
    r"(\d{4}-\d\d-\d\d)[Tt](\d\d:\d\d:\d\d)(?:\.\d+)?([Zz]|[+-]\d\d:[0-5]\d)", re.ASCII
)
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:[^\s]+")


class Finding(NamedTuple):
    """One difference from the schema."""

    field: str  # "blocks[0].type"; for a missing key, the object that lacks it
    keyword: str
    message: str
    key: str = ""  # the missing or undeclared key


Schema = Mapping[str, object]


def join(path: str, key: object) -> str:
    return f"{path}.{key}" if path else f"{key}"


def parse_date_time(value: str) -> datetime | None:
    """The time in an RFC 3339 timestamp to the second, or None. A leap second gives None."""
    match = _DATE_TIME.fullmatch(value)
    if match is None:
        return None
    date, time, offset = match.groups()
    try:
        return datetime.fromisoformat(f"{date}T{time}{'+00:00' if offset in 'Zz' else offset}")
    except ValueError:
        return None


def _has_type(value: object, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isfinite(value) and (name == "number" or value.is_integer())
    return isinstance(value, int)


def findings(
    value: object, schema: Schema, root: Schema | None = None, path: str = ""
) -> Iterator[Finding]:
    """Yield each difference between *value* and *schema*."""
    root = schema if root is None else root
    if "$ref" in schema:
        name = str(schema["$ref"]).removeprefix("#/definitions/")
        schema = cast("Mapping[str, Schema]", root["definitions"])[name]

    def found(keyword: str, message: str) -> Finding:
        return Finding(path, keyword, message)

    expected = cast("str | None", schema.get("type"))
    if expected is not None and not _has_type(value, expected):
        yield found("type", f"Must be {_TYPE_NAMES[expected]}.")
        return
    allowed = cast("list[object] | None", schema.get("enum"))
    if allowed is not None and value not in allowed:
        yield found("enum", f"Must be one of: {', '.join(map(str, allowed))}.")

    if isinstance(value, dict):
        yield from _object_findings(value, schema, root, path)
    elif isinstance(value, list):
        yield from _array_findings(value, schema, root, path)
    elif isinstance(value, str):
        if len(value) < cast(int, schema.get("minLength", 0)):
            yield found("minLength", f"Must have at least {schema['minLength']} character(s).")
        if "maxLength" in schema and len(value) > cast(int, schema["maxLength"]):
            yield found("maxLength", f"Must have at most {schema['maxLength']} characters.")
        if "pattern" in schema:
            pattern = str(schema["pattern"])
            if not re.search(re.sub(r"\$$", r"\\Z", pattern), value, re.ASCII):
                yield found("pattern", f"Must match {pattern}")
        if schema.get("format") == "date-time" and parse_date_time(value) is None:
            yield found("format", "Must be an RFC 3339 timestamp with a UTC offset.")
        if schema.get("format") == "uri" and not _URI.fullmatch(value):
            yield found("format-uri", "Must be an absolute URI.")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < cast(float, schema["minimum"]):
            yield found("minimum", f"Must be at least {schema['minimum']}.")
        if "maximum" in schema and value > cast(float, schema["maximum"]):
            yield found("maximum", f"Must be at most {schema['maximum']}.")


def _object_findings(
    value: dict[object, object], schema: Schema, root: Schema, path: str
) -> Iterator[Finding]:
    for name in cast("list[str]", schema.get("required", [])):
        if name not in value:
            yield Finding(path, "required", f"Missing required field '{name}'.", name)
    declared = cast("Mapping[object, Schema]", schema.get("properties", {}))
    other = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in declared:
            yield from findings(item, declared[key], root, join(path, key))
        elif other is False:
            message = f"Key '{key}' is not declared in the v1.0 schema."
            yield Finding(join(path, key), "additionalProperties", message, f"{key}")
        elif isinstance(other, Mapping):
            yield from findings(item, other, root, join(path, key))


def _array_findings(
    value: list[object], schema: Schema, root: Schema, path: str
) -> Iterator[Finding]:
    if len(value) < cast(int, schema.get("minItems", 0)):
        yield Finding(path, "minItems", f"Must have at least {schema['minItems']} item(s).")
    if "maxItems" in schema and len(value) > cast(int, schema["maxItems"]):
        yield Finding(path, "maxItems", f"Must have at most {schema['maxItems']} items.")
    if schema.get("uniqueItems"):
        # The schema asks for unique items only where each item is a string.
        texts = [item for item in value if isinstance(item, str)]
        if len(set(texts)) != len(texts):
            yield Finding(path, "uniqueItems", "Each item must be unique.")
    if "items" in schema:
        for index, item in enumerate(value):
            yield from findings(item, cast(Schema, schema["items"]), root, f"{path}[{index}]")


def non_finite_paths(value: object) -> Iterator[str]:
    """The path of each NaN or infinity, also where the schema has no rule."""
    # Each entry links to its parent, so a deep document does not copy long paths.
    stack: list[tuple[object, Any]] = [(value, None)]
    seen: set[int] = set()
    while stack:
        item, link = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            parts: list[str] = []
            while link is not None:
                link, part = link
                parts.append(part)
            yield "".join(reversed(parts)).removeprefix(".")
        elif isinstance(item, (dict, list)) and id(item) not in seen:
            seen.add(id(item))
            if isinstance(item, dict):
                stack.extend((child, (link, f".{key}")) for key, child in item.items())
            else:
                stack.extend((child, (link, f"[{i}]")) for i, child in enumerate(item))
