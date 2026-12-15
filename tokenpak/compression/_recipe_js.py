# SPDX-License-Identifier: Apache-2.0
"""Optional syntax-aware TS, TSX and JavaScript snippets for local recipes."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any


@lru_cache(maxsize=1)
def _languages() -> tuple[Any, Any]:
    # Grammars are immutable. Parsers carry per-parse state, so do not share them.
    try:
        from tree_sitter import Language
        from tree_sitter_typescript import language_tsx, language_typescript
    except ImportError as exc:
        raise ValueError(
            'install "tree-sitter>=0.23,<0.27" and "tree-sitter-typescript>=0.23,<0.24" '
            "for structured JS and TS recipes"
        ) from exc
    return Language(language_tsx()), Language(language_typescript())


def _parse(src: bytes) -> Any:
    languages = _languages()
    from tree_sitter import Parser

    for language in languages:
        root = Parser(language).parse(src).root_node
        if not root.has_error:
            return root
    raise ValueError("unable to parse complete TypeScript, TSX or JavaScript source")


def _dedup(root: Any, kind: str, src: bytes) -> bytes:
    seen = set()
    out = []
    start = 0
    for stmt in root.named_children:
        target = (
            stmt.type == "import_statement"
            if kind == "js_import_dedup"
            else (
                stmt.type in ("expression_statement", "lexical_declaration", "variable_declaration")
                and re.fullmatch(
                    rb"""(?:(?:const|let|var)\s+[\w$]+\s*=\s*)?require\(\s*['"][^'"]+['"]\s*\);?""",
                    stmt.text,
                )
            )
        )
        if not target:
            continue
        key = stmt.text.strip()
        if key in seen:
            out.append(src[start : stmt.start_byte])
            start = stmt.end_byte + int(src[stmt.end_byte : stmt.end_byte + 1] == b"\n")
        seen.add(key)
    out.append(src[start:])
    return b"".join(out)


def _types(root: Any, op: dict[str, Any], src: bytes) -> bytes:
    result = []
    keep = {
        "interface_declaration",
        "type_alias_declaration",
        "import_statement",
        "ambient_declaration",
    }
    if op.get("keep_enums", True):
        keep.add("enum_declaration")
    for statement in root.named_children:
        node = (
            statement.child_by_field_name("declaration")
            if statement.type == "export_statement"
            else statement
        )
        if node is None:
            continue
        if node.type in keep:
            result.append(statement.text)
        elif node.type in ("class_declaration", "abstract_class_declaration") and op.get(
            "stub_class_bodies", True
        ):
            body = node.child_by_field_name("body")
            if body:
                result.append(src[statement.start_byte : body.start_byte] + b"{ /* ... */ }")
    return b"\n".join(result) if result else src


def _test_function(node: Any, op: dict[str, Any]) -> bool:
    if node.type not in ("arrow_function", "function_expression"):
        return False
    args = node.parent
    if args.type != "arguments" or args.parent.type != "call_expression":
        return False
    callee = args.parent.child_by_field_name("function")
    names: tuple[bytes, ...] = (b"it", b"test", b"specify")
    if not op.get("keep_describe_structure", True):
        names += (b"describe",)
    return bool(callee and callee.text.split(b".", 1)[0] in names)


def _rewrite(root: Any, op: dict[str, Any], src: bytes) -> bytes:
    """Select whole syntax nodes and splice non-overlapping byte ranges in source order."""
    kind = op["type"]
    stack = [root]
    pieces: list[bytes] = []
    start = 0
    while stack:
        node = stack.pop()
        target = None
        replacement = op.get("stub_body", "{ /* ... */ }")
        if kind == "js_stub_functions" and node.type == "function_declaration":
            body = node.child_by_field_name("body")
            decl = node.parent if node.parent.type == "export_statement" else node
            if body and re.search(
                op.get("pattern", ""), src[decl.start_byte : body.start_byte].decode()
            ):
                target = body
        elif (
            kind == "js_stub_arrow_components"
            and node.type == "arrow_function"
            and node.parent.type == "variable_declarator"
        ):
            name = node.parent.child_by_field_name("name")
            if name and name.text[:1].isupper():
                target = node.child_by_field_name("body")
                replacement = op.get("stub_body", "=> null").removeprefix("=>").strip()
        elif kind == "js_stub_test_bodies" and _test_function(node, op):
            target = node.child_by_field_name("body")
        elif kind == "js_compress_try_catch" and node.type == "try_statement":
            body = node.child_by_field_name("body")
            handler = node.child_by_field_name("handler")
            if handler is not None and body and re.search(rb"\bawait\b", body.text):
                target = handler
                replacement = op.get("stub_catch", "catch { /* ... */ }")
                if not op.get("keep_await_line", True):
                    pieces.extend((src[start : body.start_byte], b"{ /* ... */ }"))
                    start = body.end_byte
        if target is not None:
            pieces.extend((src[start : target.start_byte], replacement.encode()))
            start = target.end_byte
        else:
            stack.extend(reversed(node.named_children))
    pieces.append(src[start:])
    return b"".join(pieces)


def _javascript(text: str, op: dict[str, Any]) -> str:
    src = text.encode()
    root = _parse(src)
    if op["type"] in ("js_import_dedup", "js_require_dedup"):
        out = _dedup(root, op["type"], src)
    elif op["type"] == "ts_keep_interfaces_and_types":
        out = _types(root, op, src)
    else:
        out = _rewrite(root, op, src)
    if out != src:
        _parse(out)
    return out.decode()


OPERATIONS = dict.fromkeys(
    (
        "js_import_dedup",
        "js_require_dedup",
        "js_stub_functions",
        "js_stub_arrow_components",
        "js_stub_test_bodies",
        "js_compress_try_catch",
        "ts_keep_interfaces_and_types",
    ),
    _javascript,
)
