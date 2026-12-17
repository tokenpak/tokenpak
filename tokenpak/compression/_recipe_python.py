"""Syntax-aware Python recipe previews. Never import or execute the sample."""

from __future__ import annotations

import ast
import copy
import re
import sys
from typing import Any


def _stub(node: ast.FunctionDef | ast.AsyncFunctionDef, op: dict[str, Any]) -> None:
    node.body = ast.parse(op["stub_body"].strip()).body
    if not op.get("keep_decorators", True):
        node.decorator_list = []
    if not op.get("keep_type_hints", True):
        node.returns = None
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                arg.annotation = None


def _simplify_class(node: ast.ClassDef, op: dict[str, Any]) -> None:
    body: list[ast.stmt] = []
    if op["keep_class_docstring"] and ast.get_docstring(node):
        body.append(node.body[0])
    if op["stub_methods"]:
        for method in node.body:
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _stub(method, op)
                body.append(method)
    node.body = body or [ast.Expr(value=ast.Constant(value=Ellipsis))]


def _dedup_all(node: ast.Assign | ast.AnnAssign) -> bool:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if not any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
        return False
    if not isinstance(node.value, (ast.List, ast.Tuple)):
        return False
    seen: set[str] = set()
    keep: list[ast.expr] = []
    for element in node.value.elts:
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            if element.value in seen:
                continue
            seen.add(element.value)
        keep.append(element)
    if len(keep) == len(node.value.elts):
        return False
    node.value.elts = keep
    return True


def _imports(tree: ast.Module, text: str, op: dict[str, Any]) -> str:
    # Sort only adjacent module-level single-line imports. Comments, aliases,
    # conditional imports, future directives and unrelated statements retain
    # their boundaries.
    lines = text.splitlines(keepends=True)
    groups: list[list[tuple[int, str, str]]] = []
    last = -1
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or node.end_lineno != node.lineno:
            continue
        line = lines[node.lineno - 1]
        if ";" in line or "#" in line:
            continue
        if isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            name = "." * node.level + (node.module or "")
        else:
            name = node.names[0].name
        if node.lineno != last + 1:
            groups.append([])
        group = (
            "local"
            if name.startswith(".")
            else ("stdlib" if name.split(".")[0] in sys.stdlib_module_names else "third_party")
        )
        groups[-1].append((node.lineno - 1, group, line.rstrip("\r\n")))
        last = node.lineno
    for rows in reversed(groups):
        start, end = rows[0][0], rows[-1][0] + 1
        if op["type"] == "python_import_dedup":
            values = list(dict.fromkeys(r[2] for r in rows))
        else:
            values = [
                r[2] for r in sorted(rows, key=lambda row: (op["order"].index(row[1]), row[2]))
            ]
        if values != [r[2] for r in rows]:
            trailing = "\n" if lines[end - 1].endswith("\n") else ""
            lines[start:end] = ["\n".join(values) + trailing]
    return "".join(lines)


def python_preview(text: str, op: dict[str, Any]) -> str | None:
    """Replace only the chosen nodes. AST column offsets are UTF-8 byte counts."""
    try:
        tree = ast.parse(text)
        kind = op["type"]
        if kind in ("python_import_dedup", "python_import_sort"):
            return _imports(tree, text, op)
        data = text.encode("utf-8")
        starts = [0]
        starts.extend(match.end() for match in re.finditer(b"\n", data))
        edits: list[tuple[int, int, bytes]] = []
        for original in ast.walk(tree):
            replacement: ast.AST
            if kind == "python_stub_functions" and isinstance(
                original, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                if not re.search(op["function_pattern"], f"def {original.name}"):
                    continue
                fn = copy.deepcopy(original)
                _stub(fn, op)
                replacement = fn
            elif kind == "python_class_stub" and isinstance(original, ast.ClassDef):
                cls = copy.deepcopy(original)
                _simplify_class(cls, op)
                replacement = cls
            elif kind == "python_compress_except_blocks" and isinstance(
                original, ast.ExceptHandler
            ):
                if len(original.body) <= int(op["keep_first_line"]):
                    continue
                handler = copy.deepcopy(original)
                handler.body = (
                    handler.body[: int(op["keep_first_line"])]
                    + ast.parse(op["stub_body"].strip()).body
                )
                replacement = handler
            elif kind == "python_init_dedup_all_entries" and isinstance(
                original, (ast.Assign, ast.AnnAssign)
            ):
                assignment = copy.deepcopy(original)
                if not _dedup_all(assignment):
                    continue
                replacement = assignment
            else:
                continue
            if original.end_lineno is None or original.end_col_offset is None:
                return None
            first_line = original.lineno
            if (
                isinstance(original, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and original.decorator_list
            ):
                first_line = original.decorator_list[0].lineno
            start = starts[first_line - 1] + original.col_offset
            end = starts[original.end_lineno - 1] + original.end_col_offset
            prefix = data[starts[first_line - 1] : start]
            rendered = ast.unparse(replacement).encode("utf-8").replace(b"\n", b"\n" + prefix)
            edits.append((start, end, rendered))
        if not edits:
            return text
        # An outer function may contain another target. Its stub covers both.
        result = bytearray()
        cursor = 0
        for left, right, body in sorted(edits):
            if left >= cursor:
                result.extend(data[cursor:left])
                result.extend(body)
                cursor = right
        result.extend(data[cursor:])
        candidate = result.decode("utf-8")
        ast.parse(candidate)
        return candidate
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None
