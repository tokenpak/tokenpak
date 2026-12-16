"""Explicit, local task views and byte-verified encodings of UTF-8 text."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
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


def _pointer_body(source: str, pointer: str) -> str:
    """Render only the selected subtree, preserving original JSON number tokens."""
    if not pointer.startswith("/") or re.search("~(?![01])", pointer):
        raise ValueError("invalid pointer")

    class Number(str):
        """A number token validated by the JSON decoder, never a quoted string."""

    value = json.loads(
        source,
        object_pairs_hook=_unique,
        parse_constant=_finite,
        parse_float=Number,
        parse_int=Number,
    )
    for segment in pointer[1:].split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif (
            isinstance(value, list)
            and re.fullmatch(r"0|[1-9][0-9]*", key)
            and int(key) < len(value)
        ):
            value = value[int(key)]
        else:
            raise ValueError("missing value")

    # Iterators avoid spending extra Python call frames per level on
    # documents the JSON decoder was able to read.
    parts = []
    stack = []
    while True:
        if isinstance(value, (dict, list)):
            obj = isinstance(value, dict)
            parts.append("{" if obj else "[")
            entries = value.items() if obj else enumerate(value)
            stack.append((obj, enumerate(entries)))
        else:
            parts.append(str(value) if isinstance(value, Number) else _wire(value))
        while stack:
            obj, entries = stack[-1]
            entry = next(entries, None)
            if entry is None:
                parts.append("}" if obj else "]")
                stack.pop()
                continue
            index, (key, value) = entry
            if index:
                parts.append(",")
            if obj:
                parts.append(_wire(key) + ":")
            break
        else:
            return "".join(parts)


def recover(source: str, sha256: str) -> str:
    if digest(source) != sha256:
        raise ValueError("source changed")
    return source


def _json_candidates(source: str, *, patterns: bool = False) -> list[tuple[str, str | None]]:
    if not source.startswith(("[\n ", "{\n ", "[{")):
        return []
    indent = None if source.startswith("[{") else (4 if source[2:6] == "    " else 2)
    try:
        rows = parse_json(source)
        # Use ASCII escapes for exact re-expansion, including JSON escapes
        # that would be invalid standalone UTF-8.
        compact = json.dumps(rows, separators=(",", ":"))
        if indent is None:
            if compact != source:
                return []
        elif json.dumps(parse_json(compact), indent=indent) != source:
            return []
        choices: list[tuple[str, str | None]] = []
        if indent is not None:
            choices.append((f"json_indent_{indent}", compact))
        if isinstance(rows, list) and len(source) >= 512:
            method = {None: "indexed_compact", 2: "indexed_table", 4: "indexed_indent_4"}[indent]

            def render(records: list[dict[str, Any]]) -> str:
                if indent is None:
                    return json.dumps(records, separators=(",", ":"))
                return json.dumps(records, indent=indent)

            choices.append((method, _table(source, rows, render)))
            if patterns:
                from .pattern_view import patterned_rows

                choices.append(("pattern_rows", patterned_rows(source, rows, render)))
        return choices
    except (ValueError, RecursionError):
        return []


def _table(
    source: str, rows: list[Any], render: Callable[[list[dict[str, Any]]], str]
) -> str | None:
    if not isinstance(rows, list) or not 3 <= len(rows) <= 20000 or not isinstance(rows[0], dict):
        return None
    keys = list(rows[0])
    if not 1 <= len(keys) <= 64 or not all(
        isinstance(row, dict) and list(row) == keys for row in rows
    ):
        return None
    # Only encode a layout we can reproduce byte for byte. Keep each
    # varying identifier alongside its values, without inferred sequences.
    # In Python True == 1, even inside lists. Keep nested and float
    # values in their original rows, including differently signed zeros.
    constants = {
        k: rows[0][k]
        for k in keys
        if type(rows[0][k]) in (str, int, bool, type(None))
        and all(type(row[k]) is type(rows[0][k]) and row[k] == rows[0][k] for row in rows)
    }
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
    return wire if render(rebuilt) == source else None


def _delimited(source: str) -> str | None:
    head = source.partition("\n")[0].removesuffix("\r")
    if not re.fullmatch(r"[A-Za-z_]\w*(?:,[A-Za-z_]\w*){1,63}", head):
        return None
    header = head.split(",")
    if len(set(header)) != len(header):
        return None
    reader = csv.reader(io.StringIO(source, newline=""), strict=True)
    rows = []
    try:
        next(reader)
        for row in reader:
            if len(row) != len(header) or len(rows) >= 20000:
                return None
            rows.append(dict(zip(header, row, strict=True)))
    except csv.Error:
        return None

    def render(records: list[dict[str, Any]]) -> str:
        buf = io.StringIO(newline="")
        newline = "\r\n" if "\r\n" in source else "\n"
        writer = csv.DictWriter(buf, fieldnames=list(records[0]), lineterminator=newline)
        writer.writeheader()
        writer.writerows(records)
        data = buf.getvalue()
        return data if source.endswith(newline) else data.removesuffix(newline)

    return _table(source, rows, render)


def _search(source: str, lines: list[str]) -> str | None:
    """Group only contiguous file hits. Preserve order and exact line endings."""
    if not lines or not 3 <= len(lines) <= 20000:
        return None
    prev = ""
    parts = []
    for line in lines:
        hit = re.fullmatch(r"((?:[A-Za-z]:)?[^:\r\n]+):([0-9]+:[^\r\n]*(?:\r?\n)?)", line)
        if not hit or not any(c in hit[1] for c in (".", "/", "\\")):
            return None
        if hit[1] != prev:
            prev = hit[1]
            parts.append("file: " + prev + "\n")
        parts.append(hit[2])
    wire = "".join(parts)
    path = ""
    rebuilt = []
    for item in wire.splitlines(keepends=True):
        if item.startswith("file: "):
            path = item[6:-1]
        else:
            rebuilt.append(path + ":" + item)
    return wire if "".join(rebuilt) == source else None


def _events(source: str, lines: list[str]) -> str | None:
    """Only single-line ISO timestamped, space-separated key=value events."""
    if not 3 <= len(lines) <= 20000 or not re.match(r"\d{4}-\d\d-\d\dT", source):
        return None
    rows = []
    for line in lines:
        fields = line.removesuffix("\n").removesuffix("\r").split(" ")
        if (
            len(fields) < 3
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT[0-9:.+Z-]+", fields[0])
            or not re.fullmatch(r"[A-Z]+", fields[1])
        ):
            return None
        row = {"timestamp": fields[0], "level": fields[1]}
        for pair in fields[2:]:
            key, sep, val = pair.partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_][\w.-]*", key) or key in row:
                return None
            row[key] = val
        rows.append(row)

    def render(records: list[dict[str, Any]]) -> str:
        newline = "\r\n" if "\r\n" in source else "\n"
        return newline.join(
            " ".join(
                [row["timestamp"], row["level"], *(k + "=" + v for k, v in list(row.items())[2:])]
            )
            for row in records
        ) + (newline if source.endswith("\n") else "")

    return _table(source, rows, render)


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
    patterns: bool = False,
) -> dict[str, Any]:
    """Compare full wire sizes. Never broaden an explicit field request."""
    if contract is not None and mode != "select":
        raise ValueError("unexpected selector")
    if patterns and mode != "auto":
        raise ValueError("patterns require automatic selection")
    unit = "bytes" if count is None else "tokens"
    measure = count or (lambda s: len(s.encode()))
    initial = measure(source)
    method = mode
    if mode == "auto":
        method = "original"
        body = source
        best = initial
        lines = source.splitlines(keepends=True)
        for kind, candidate in (
            *_json_candidates(source, patterns=patterns),
            ("runs", _runs(lines)),
            ("search_hits", _search(source, lines)),
            ("csv_table", _delimited(source)),
            ("log_table", _events(source, lines)),
        ):
            if candidate is not None and (size := measure(candidate)) < best:
                method, body, best = kind, candidate, size
        if patterns:
            from .pattern_view import repeated_blocks

            for candidate in repeated_blocks(source):
                if (size := measure(candidate)) < best:
                    method, body, best = "repeated_blocks", candidate, size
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
