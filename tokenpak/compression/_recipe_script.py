"""Conservative previews for common JS, JSX and TypeScript declarations.

Mask strings and comments before matching signatures. An incomplete block
leaves the original input intact. The output is a context preview. Keep the
original program as the executable source.
"""

from __future__ import annotations

import re
from typing import Any

# Preserve offsets into the original text, including newlines in block comments.
_LITERAL = re.compile(
    r"""'(?:\\[\s\S]|[^'\\])*'|"(?:\\[\s\S]|[^"\\])*"|"""
    r"`(?:\\[\s\S]|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/"
)
_OPEN = {"(": ")", "[": "]", "{": "}"}
_CLOSED = set(_OPEN.values())


def _structure(text: str) -> tuple[str, dict[int, int]] | None:
    masked = _LITERAL.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
    stack: list[int] = []
    pairs = {}
    for i, ch in enumerate(masked):
        if ch in _OPEN:
            stack.append(i)
        elif ch in _CLOSED:
            if not stack or _OPEN[masked[stack[-1]]] != ch:
                return None
            pairs[stack.pop()] = i
    if stack or re.search(r"""["'`]|/\*""", masked):
        return None
    return masked, pairs


def _expression_end(source: str, start: int, pairs: dict[int, int], bound: int) -> int:
    i = start
    while i < bound:
        if source[i] == ";" or (
            source[i] == "\n" and not source[i + 1 :].lstrip().startswith(("|", "&"))
        ):
            break
        i = pairs.get(i, i) + 1
    return i


def _typescript(text: str, source: str, pairs: dict[int, int], op: dict[str, Any]) -> str | None:
    definition = re.compile(
        r"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?"
        r"(interface|type|enum|class)\s+[A-Za-z_$][\w$]*"
    )
    pieces = []
    cursor = 0
    for match in definition.finditer(source):
        if match.start() < cursor:
            continue
        kind = match[1]
        if kind == "type":
            equals = source.find("=", match.end())
            if equals < 0:
                return None
            start = equals + 1
            while start < len(source) and source[start] in " \t\n":
                start += 1
            end = _expression_end(source, start, pairs, len(source))
            if end < len(source) and source[end] == ";":
                end += 1
            pieces.append(text[match.start() : end].strip())
            cursor = end
            continue
        left = source.find("{", match.end())
        if left not in pairs or ";" in source[match.end() : left]:
            return None
        cursor = pairs[left] + 1
        if kind == "class":
            if op["stub_class_bodies"]:
                pieces.append(text[match.start() : left].strip() + " { /* ... */ }")
        elif kind != "enum" or op["keep_enums"]:
            pieces.append(text[match.start() : cursor].strip())
    return "\n".join(pieces) if pieces else None


def _imports(text: str, source: str, kind: str) -> str:
    marked = set()
    output = []
    offset = 0
    for line in text.splitlines(keepends=True):
        visual = source[offset : offset + len(line)]
        offset += len(line)
        key = line.strip()
        if kind == "js_import_dedup":
            matches = re.match(r"^\s*import\b(?!\s*\()", visual)
        else:
            matches = re.match(r"^\s*(?:(?:var|const|let)\s+.+?=\s*)?require\s*\(", visual)
        if matches and re.search(r"""['"]""", key) and ";" not in key.rstrip(";"):
            if key in marked:
                continue
            marked.add(key)
        output.append(line)
    return "".join(output)


def script_preview(text: str, op: dict[str, Any]) -> str | None:
    structure = _structure(text)
    if structure is None:
        return None
    source, pairs = structure
    kind = op["type"]
    if kind == "ts_keep_interfaces_and_types":
        return _typescript(text, source, pairs, op)
    if kind in ("js_import_dedup", "js_require_dedup"):
        return _imports(text, source, kind)

    edits: list[tuple[int, int, str]] = []
    if kind == "js_stub_functions":
        for m in re.finditer(op["pattern"], source):
            params = source.find("(", m.start())
            if params not in pairs or re.search(r"[;{}]", source[m.start() : params]):
                continue
            after = pairs[params] + 1
            match = re.match(r"\s*(?::\s*[\w.$<>\[\] |]+)?\s*(\{)", source[after:])
            if match:
                left = after + match.start(1)
                edits.append((left, pairs[left] + 1, op["stub_body"]))
    elif kind == "js_stub_arrow_components":
        declaration = re.compile(r"\b(?:const|let|var)\s+[A-Z][\w$]*\s*=\s*(?:async\s+)?")
        for m in declaration.finditer(source):
            pos = m.end()
            if pos in pairs and source[pos] == "(":
                pos = pairs[pos] + 1
            else:
                arg = re.match(r"[\w$]+", source[pos:])
                if not arg:
                    continue
                pos += arg.end()
            arrow = re.match(r"\s*(=>)\s*", source[pos:])
            if not arrow:
                continue
            left = pos + arrow.start(1)
            start = pos + arrow.end()
            if start in pairs:
                end = pairs[start] + 1
            else:
                end = _expression_end(source, start, pairs, len(source))
            if end > start:
                edits.append((left, end, op["stub_body"]))
    elif kind == "js_stub_test_bodies":
        for m in re.finditer(r"\b(it|test|describe)(?:\.(?:skip|only|todo))?\s*\(", source):
            if m[1] == "describe" and op["keep_describe_structure"]:
                continue
            stop = pairs[m.end() - 1]
            callback = re.search(
                r",\s*(?:async\s+)?(?:function(?:\s+\w+)?\s*\([^()]*\)|(?:\([^()]*\)|\w+)\s*=>)\s*(\{)",
                source[m.end() : stop],
            )
            if callback:
                left = m.end() + callback.start(1)
                edits.append((left, pairs[left] + 1, op["stub_body"]))
    elif kind == "js_compress_try_catch":
        for m in re.finditer(r"\btry\s*\{", source):
            right = pairs[m.end() - 1]
            caught = re.match(r"\s*catch\s*(?:\([^)]*\)\s*)?(\{)", source[right + 1 :])
            if not caught:
                continue
            awaited = re.search(r"\bawait\b", source[m.end() : right])
            if not awaited:
                continue
            pos = m.end() + awaited.start()
            start = max(source.rfind(";", m.end(), pos) + 1, m.end())
            end = _expression_end(source, pos, pairs, right)
            if end < right and source[end] == ";":
                end += 1
            statement = text[start:end].strip() if op["keep_await_line"] else "/* ... */"
            left = right + 1 + caught.start(1)
            edits.append(
                (m.start(), pairs[left] + 1, "try { " + statement + " } " + op["stub_catch"])
            )

    pieces = []
    cursor = 0
    for start, end, replacement in sorted(edits):
        if start >= cursor:
            pieces.extend([text[cursor:start], replacement])
            cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)
