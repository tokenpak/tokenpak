"""Reversible text templates for repeated records with fixed separators."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from itertools import groupby
from typing import Any


def _expand_rows(wire: str) -> list[dict[str, Any]]:
    data = json.loads(wire)
    if "schemas" in data:
        return [
            dict(zip(data["schemas"][index], values, strict=True))
            for index, *values in data["records"]
        ]
    rebuilt = []
    for group, records in data["groups"]:
        for values in records:
            row = dict(zip(data["fields"], values, strict=True))
            row[data["group_by"]] = group
            rebuilt.append({key: row[key] for key in data["keys"]})
    return rebuilt


def patterned_rows(
    source: str, rows: list[Any], render: Callable[[list[dict[str, Any]]], str]
) -> str | None:
    """Preserve omitted columns and the exact input key order in each record."""
    if not 4 <= len(rows) <= 20000 or any(
        not isinstance(row, dict) or not 1 <= len(row) <= 64 for row in rows
    ):
        return None
    layouts = dict.fromkeys(tuple(row) for row in rows)
    data: dict[str, Any]
    if len(layouts) > 1:
        if len(layouts) > min(64, len(rows) // 2):
            return None
        positions = {keys: i for i, keys in enumerate(layouts)}
        data = {
            "format": "Each record begins with a zero-based schema index followed by values in that key order.",
            "schemas": list(layouts),
            "records": [[positions[tuple(row)], *row.values()] for row in rows],
        }
    else:
        keys = list(rows[0])
        # Use one repeated string column. Preserve adjacency, including
        # non-contiguous groups which happen to have equal values.
        savings = {}
        for key in keys:
            if not all(isinstance(row[key], str) for row in rows):
                continue
            runs = 1
            repeated = 0
            for i in range(1, len(rows)):
                if rows[i][key] == rows[i - 1][key]:
                    repeated += len(rows[i][key])
                else:
                    runs += 1
            if 1 < runs <= len(rows) // 2:
                savings[key] = repeated
        if not savings:
            return None
        key = max(savings, key=savings.__getitem__)
        fields = [k for k in keys if k != key]
        data = {
            "format": "Each group contains the shared value followed by records in field order.",
            "keys": keys,
            "group_by": key,
            "fields": fields,
            "groups": [
                [value, [[row[k] for k in fields] for row in group]]
                for value, group in groupby(rows, key=lambda record: record[key])
            ],
        }
    wire = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    try:
        wire.encode()
    except UnicodeEncodeError:
        return None
    return wire if render(_expand_rows(wire)) == source else None


def _render(wire: str) -> str:
    data = json.loads(wire)
    literals = data["literals"]
    return (
        data.get("separator", "\n").join(
            literals[0]
            + "".join(value + suffix for value, suffix in zip(row, literals[1:], strict=True))
            for row in data["rows"]
        )
        + data["suffix"]
    )


def repeated_blocks(source: str) -> Iterator[str]:
    """Factor literal spans only when every record has the same structure.

    Keep the order and exact spelling of all varying strings. No numeric
    coercion, sequence inference, deduplication or newline normalization.
    """
    if len(source) < 512 or source.count("\n") > 40000:
        return
    suffix = "\r\n" if source.endswith("\r\n") else "\n" if source.endswith("\n") else ""
    content = source.removesuffix(suffix)
    separator = "\r\n" if content.count("\r\n") == content.count("\n") else "\n"
    lines = content.split(separator)
    for height in (1, 2, 3, 4, 5, 6, 8, 10, 12, 16):
        count, rest = divmod(len(lines), height)
        if rest or not 4 <= count <= 10000:
            continue
        first = separator.join(lines[:height])
        if len(first) > 8192:
            continue
        template = re.split(r"(\w+)", first)
        if not 3 <= len(template) <= 257 or len(template) * count > 300000:
            continue
        records = [template]
        for i in range(height, len(lines), height):
            block = separator.join(lines[i : i + height])
            if len(block) > 8192:
                break
            chunks = re.split(r"(\w+)", block)
            if chunks[::2] != template[::2]:
                break
            records.append(chunks)
        if len(records) != count:
            continue
        fields = [
            i for i in range(1, len(template), 2) if any(row[i] != template[i] for row in records)
        ]
        if not 1 <= len(fields) <= 64:
            continue
        literals = []
        start = 0
        for field in fields:
            literals.append("".join(template[start:field]))
            start = field + 1
        literals.append("".join(template[start:]))
        data = {
            "format": "Interleave literals with each row starting with a literal. Join records with LF and append suffix.",
            "literals": literals,
            "rows": [[r[j] for j in fields] for r in records],
            "suffix": suffix,
        }
        if separator != "\n":
            data["format"] = data["format"].replace("with LF", "with CRLF")
            data["separator"] = separator
        wire = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if _render(wire) == source:
            yield wire
        # A larger multiple of this layout would replicate the same
        # literals, often with many more columns and less legible rows.
        return
