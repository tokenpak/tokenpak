# SPDX-License-Identifier: Apache-2.0
"""Source-aware Python excerpts. Never import or run the input module."""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from typing import Any, cast

_Op = dict[str, Any]
_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type != tokenize.COMMENT:
            continue
        i, col = tok.start
        prefix = lines[i - 1][:col].rstrip()
        if prefix and not re.match(
            r"#(?:[:!]|[ \t]*(?:type:|noqa|pragma|fmt:|pyright:))", tok.string
        ):
            lines[i - 1] = prefix + lines[i - 1][tok.end[1] :]
    return "".join(lines)


def _import_key(node: ast.Import | ast.ImportFrom, order: list[str]) -> tuple[int, str]:
    if isinstance(node, ast.ImportFrom):
        if node.module == "__future__":
            return -1, ""
        if node.level:
            return order.index("local"), node.module or ""
        name = node.module or ""
    else:
        name = node.names[0].name
    group = "stdlib" if name.split(".")[0] in sys.stdlib_module_names else "third_party"
    return order.index(group), name


def _imports(text: str, tree: ast.Module, op: _Op) -> str:
    """Only move contiguous module-level imports. Leave directives and comments in place."""
    lines = text.splitlines(keepends=True)
    runs: list[list[ast.Import | ast.ImportFrom]] = []
    for stmt in tree.body:
        if not isinstance(stmt, (ast.Import, ast.ImportFrom)) or stmt.lineno != stmt.end_lineno:
            continue
        raw = lines[stmt.lineno - 1].rstrip("\n\r")
        if ";" in raw or "#" in raw:
            continue
        if not runs or runs[-1][-1].lineno + 1 != stmt.lineno:
            runs.append([])
        runs[-1].append(stmt)
    order = op.get("order", ["stdlib", "third_party", "local"])
    for run in reversed(runs):
        start, end = run[0].lineno - 1, run[-1].lineno
        tail = "\n" if lines[end - 1].endswith("\n") else ""
        if op["type"] == "python_import_sort":
            run.sort(key=lambda node: _import_key(node, order))
        new = [lines[node.lineno - 1].rstrip("\n\r") for node in run]
        if op["type"] == "python_import_dedup":
            new = list(dict.fromkeys(new))
        lines[start:end] = ["\n".join(new) + tail]
    return "".join(lines)


def _stub_function(node: _Function, op: _Op) -> str:
    """Re-render only the selected declaration when dropping annotations or decorators."""
    if not op.get("keep_type_hints", True):
        node.returns = None
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                arg.annotation = None
    node.decorator_list = []
    node.body = ast.parse(op.get("stub_body", "...").strip()).body
    return ast.unparse(node).replace("\n", "\n" + " " * node.col_offset)


def _structure(text: str, tree: ast.Module, op: _Op) -> str:
    """Use byte offsets from Python's AST to keep unaffected text byte-for-byte."""
    kind = op["type"]
    src = text.encode("utf-8")
    offsets = [0]
    for match in re.finditer(b"\n", src):
        offsets.append(match.end())
    edits: list[tuple[int, int, bytes]] = []

    def edit(first: Any, last: Any, replacement: str, decorated: bool = False) -> None:
        start = offsets[first.lineno - 1] + first.col_offset
        if decorated and getattr(first, "decorator_list", None):
            start = offsets[first.decorator_list[0].lineno - 1] + first.col_offset
        end = offsets[last.end_lineno - 1] + last.end_col_offset
        edits.append((start, end, replacement.encode("utf-8")))

    def visit(node: ast.AST, parent: ast.AST | None = None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            selected = kind == "python_stub_functions" and re.search(
                op.get("function_pattern", ""), "def " + node.name
            )
            method = (
                kind == "python_class_stub"
                and isinstance(parent, ast.ClassDef)
                and op.get("stub_methods", True)
            )
            if selected or method:
                if not op.get("keep_type_hints", True) or not op.get("keep_decorators", True):
                    edit(node, node, _stub_function(node, op), not op.get("keep_decorators", True))
                else:
                    edit(node.body[0], node.body[-1], op.get("stub_body", "...").strip(), True)
                return
        if kind == "python_compress_except_blocks" and isinstance(node, ast.ExceptHandler):
            skip = int(op.get("keep_first_line", True))
            if len(node.body) > skip:
                edit(node.body[skip], node.body[-1], op.get("stub_body", "...").strip(), True)
            return
        if (
            kind == "python_docstring_compress"
            and isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        ) or (
            kind == "python_class_stub"
            and isinstance(node, ast.ClassDef)
            and not op.get("keep_class_docstring", True)
        ):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                first = node.body[0]
                mode = "remove" if kind == "python_class_stub" else op.get("mode", "keep_summary")
                kept = (
                    doc.strip().split("\n", 1)[0] if mode == "keep_summary" else doc.strip()[:160]
                )
                if mode == "remove":
                    edit(first, first, "..." if len(node.body) == 1 else "''")
                elif kept != doc:
                    edit(first, first, repr(kept))
        if (
            kind == "python_init_dedup_all_entries"
            and isinstance(node, (ast.Assign, ast.AnnAssign))
            and isinstance(parent, ast.Module)
        ):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if (
                isinstance(target, ast.Name)
                and target.id == "__all__"
                and isinstance(node.value, (ast.List, ast.Tuple))
            ):
                items = node.value.elts
                if all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in items):
                    unique = list(dict.fromkeys(cast(ast.Constant, v).value for v in items))
                    if len(unique) < len(items):
                        edit(
                            node.value,
                            node.value,
                            repr(tuple(unique) if isinstance(node.value, ast.Tuple) else unique),
                        )
        if kind == "python_fstring_hint" and isinstance(node, ast.JoinedStr):
            fields = [v for v in node.values if isinstance(v, ast.FormattedValue)]
            if (
                len(fields) == 1
                and isinstance(fields[0].value, ast.Name)
                and fields[0].conversion == -1
                and fields[0].format_spec is None
            ):
                lo = offsets[node.lineno - 1] + node.col_offset
                hi = offsets[cast(int, node.end_lineno) - 1] + cast(int, node.end_col_offset)
                raw = src[lo:hi].decode()
                if re.fullmatch(
                    r"""[fF](?:"[^"{}]*\{\w+\}[^"{}]*"|'[^'{}]*\{\w+\}[^'{}]*')""", raw
                ):
                    edit(node, node, raw[1:])
            return
        for child in ast.iter_child_nodes(node):
            visit(child, node)

    visit(tree)
    if not edits:
        return text
    parts: list[bytes] = []
    previous = 0
    for start, end, value in sorted(edits):
        if start < previous:
            raise ValueError("overlapping Python edits")
        parts.extend((src[previous:start], value))
        previous = end
    parts.append(src[previous:])
    return b"".join(parts).decode("utf-8")


def _python(text: str, op: _Op) -> str:
    tree = ast.parse(text)
    kind = op["type"]
    if kind == "python_remove_inline_comments":
        output = _comments(text)
    elif kind in ("python_import_dedup", "python_import_sort"):
        output = _imports(text, tree, op)
    else:
        output = _structure(text, tree, op)
    if output != text:
        ast.parse(output)
    return output


OPERATIONS = dict.fromkeys(
    (
        "python_stub_functions",
        "python_compress_except_blocks",
        "python_class_stub",
        "python_docstring_compress",
        "python_init_dedup_all_entries",
        "python_import_dedup",
        "python_import_sort",
        "python_remove_inline_comments",
        "python_fstring_hint",
    ),
    _python,
)
