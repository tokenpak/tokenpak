"""Explicit, local task views and byte-verified encodings of UTF-8 text."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from collections.abc import Callable
from itertools import groupby
from typing import Any


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate property")
    return data


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("invalid number")
    return number


def parse_json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)


def _wire(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def recover(source: str, sha256: str) -> str:
    if digest(source) != sha256:
        raise ValueError("source changed")
    return source


def _json_candidates(source: str) -> list[tuple[str, str | None]]:
    if not source.startswith(("[\n ", "{\n ")):
        return []
    indent = 4 if source[2:6] == "    " else 2
    try:
        rows = parse_json(source)
        # Use ASCII escapes for exact re-expansion, including JSON escapes
        # that would be invalid standalone UTF-8.
        compact = json.dumps(rows, separators=(",", ":"))
        if json.dumps(parse_json(compact), indent=indent) != source:
            return []
        choices: list[tuple[str, str | None]] = [(f"json_indent_{indent}", compact)]
        if indent == 2 and isinstance(rows, list) and len(source) >= 512:
            choices.append(("indexed_table", _table(source, rows)))
        return choices
    except (ValueError, RecursionError):
        return []


def _table(source: str, rows: list[Any]) -> str | None:
    if not isinstance(rows, list) or not 3 <= len(rows) <= 20000 or not isinstance(rows[0], dict):
        return None
    keys = list(rows[0])
    if not 1 <= len(keys) <= 64 or not all(
        isinstance(row, dict)
        and list(row) == keys
        and all(type(x) in (str, int) for x in row.values())
        for row in rows
    ):
        return None
    # Only encode a layout we can reproduce byte for byte. Keep each
    # varying identifier alongside its values, without inferred sequences.
    constants = {k: rows[0][k] for k in keys if all(row[k] == rows[0][k] for row in rows)}
    fields = [key for key in keys if key not in constants]
    wire = _wire(
        dict(
            keys=keys,
            constant=constants,
            fields=fields,
            records=[[row[k] for k in fields] for row in rows],
        )
    )
    wire.encode()
    data = parse_json(wire)
    rebuilt = []
    for record in data["records"]:
        values = {**data["constant"], **dict(zip(data["fields"], record, strict=True))}
        rebuilt.append({k: values[k] for k in data["keys"]})
    return wire if json.dumps(rebuilt, indent=2) == source else None


def _runs(lines: list[str]) -> str | None:
    if not any(a == b for a, b in zip(lines, lines[1:])):
        return None
    pairs = [[sum(1 for _ in items), line] for line, items in groupby(lines)]
    wire = _wire({"count_then_line": pairs})
    restored = "".join(line * n for n, line in parse_json(wire)["count_then_line"])
    return wire if restored == "".join(lines) else None


def _rows(source: str, contract: dict[str, Any]) -> str:
    if set(contract) - {"output"} != {"id", "field", "keys"} or contract.get(
        "output", "records"
    ) not in ("records", "pairs", "values"):
        raise ValueError("expected id, field and keys")
    ident, field, keys = contract["id"], contract["field"], contract["keys"]
    if (
        not isinstance(ident, str)
        or not ident
        or not isinstance(field, str)
        or not field
        or field == ident
        or not isinstance(keys, list)
        or not keys
    ):
        raise ValueError("invalid selector")
    csv_input = not source.lstrip().startswith("[")
    if csv_input:
        reader = csv.reader(io.StringIO(source, newline=""), strict=True)
        header = next(reader, [])
        if not header or "" in header or len(header) != len(set(header)):
            raise ValueError("ambiguous header")
        rows = [dict(zip(header, row, strict=True)) for row in reader]
    else:
        rows = parse_json(source)
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected rows")

    def label(x: Any) -> str | int:
        if type(x) not in (str, int) or (csv_input and x == ""):
            raise ValueError("invalid key")
        return str(x) if csv_input else x

    index = {}
    for row in rows:
        if not isinstance(row, dict) or field not in row or ident not in row:
            raise ValueError("missing column")
        key = label(row[ident])
        if key in index or type(row[field]) not in (int, str, bool):
            raise ValueError("duplicate key or unsupported value")
        index[key] = row[field]
    requested = [label(x) for x in keys]
    if len(set(requested)) != len(keys) or any(x not in index for x in requested):
        raise ValueError("unresolved or repeated key")
    pairs = [[k, index[k]] for k in requested]
    payload: Any = {"fields": [ident, field], "records": pairs}
    if contract.get("output") == "values":
        payload = [index[k] for k in requested]
    elif contract.get("output") == "pairs":
        payload = pairs
    wire = _wire(payload)
    if parse_json(wire) != payload:
        raise ValueError("selection mismatch")
    return wire


def _failures(source: str, mode: str) -> str:
    # Explicit line grammars only. An unclassified line could be a
    # continuation of a failure. Don't silently discard it.
    levels = {"ERROR"} if mode == "errors" else {"ERROR", "FAILED", "FAIL", "FATAL"}
    allowed = levels | {"INFO", "WARN", "WARNING", "DEBUG", "TRACE"}
    if mode == "build":
        allowed |= {"PASS", "PASSED", "SKIPPED", "OK"}
    failures = []
    for i, line in enumerate(source.splitlines(), 1):
        level, sep, message = line.partition(" ")
        if level not in allowed or not sep or not message.strip():
            raise ValueError("unknown log format")
        if level in levels:
            failures.append([i, line])
    if not failures:
        raise ValueError("no matching failures")
    return _wire({"line_then_message": failures})


def view(
    source: str,
    *,
    mode: str = "auto",
    contract: dict[str, Any] | None = None,
    count: Callable[[str], int] | None = None,
) -> dict[str, Any]:
    """Compare full wire sizes. Never broaden an explicit field request."""
    if contract is not None and mode != "select":
        raise ValueError("unexpected selector")
    unit = "bytes" if count is None else "tokens"
    measure = count or (lambda s: len(s.encode()))
    initial = measure(source)
    method = mode
    if mode == "auto":
        method = "original"
        body = source
        best = initial
        for kind, candidate in (
            *_json_candidates(source),
            ("runs", _runs(source.splitlines(keepends=True))),
        ):
            if candidate is not None and (size := measure(candidate)) < best:
                method, body, best = kind, candidate, size
    elif mode == "select" and isinstance(contract, dict):
        body = _rows(source, contract)
    elif mode in ("errors", "build"):
        body = _failures(source, mode)
    elif mode == "changes":
        from .diff_view import changed_files

        body = _wire(changed_files(source))
    else:
        raise ValueError("unknown mode or missing contract")
    body.encode()
    size = measure(body)
    return {
        "mode": mode,
        "method": method,
        "sha256": digest(source),
        "unit": unit,
        "before": initial,
        "after": size,
        "smaller": size < initial,
        "scope": "complete" if mode == "auto" else "partial",
        "body": body,
    }
