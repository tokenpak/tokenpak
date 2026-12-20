# SPDX-License-Identifier: Apache-2.0
"""Which texts does code use that the program can reach?

A setting has an effect only when some code that can run reads its name. Each
function, class and constant of the package is one part. A part counts when the
code of a module itself, or another part that counts, uses its name. An import
alone is no use. Two functions with one name can make a part count by mistake;
``LOOKALIKES`` names those.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import tokenpak

ROOT = Path(tokenpak.__file__).parent
#: The code that reads the file and describes it knows each name.
DESCRIPTIONS = {"core/config_loader.py", "core/config_schema_validator.py", "config/check.py"}
#: These only show or check settings, or copy them.
SHOW = {
    "ProxyConfig",
    "_build_legacy_health_payload",
    "_configured_validation_gate_cap",
    "load_failover_config",
    "load_settings_context",
    "run_doctor",
    "use_profile",
}
#: ``EntityExtractor.compact_text`` is used, the function in this file is not.
LOOKALIKES = {("compression/pipeline.py", "compact_text")}
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class Part(NamedTuple):
    file: str
    names: frozenset[str]
    words: frozenset[object]


@lru_cache(maxsize=1)
def trees() -> dict[str, ast.Module]:
    files = (path for path in ROOT.rglob("*.py") if "tests" not in path.relative_to(ROOT).parts)
    return {path.relative_to(ROOT).as_posix(): ast.parse(path.read_text("utf-8")) for path in files}


def _statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements of a module or class, also the ones below ``if`` and ``try``."""
    for node in body:
        yield node
        if not isinstance(node, _DEFINITIONS):
            for field in ("body", "orelse", "finalbody"):
                yield from _statements(getattr(node, field, []))
            for handler in getattr(node, "handlers", []):
                yield from _statements(handler.body)


def _part(file: str, *nodes: ast.AST) -> Part:
    """The names that *nodes* use, and the texts that they look up."""
    names: set[str] = set()
    words: set[object] = set()
    for node in (inner for outer in nodes for inner in ast.walk(outer)):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            names.add(node.attr)
        elif isinstance(node, ast.Call):
            texts = [arg.value for arg in node.args[:2] if isinstance(arg, ast.Constant)]
            words.update(texts)
            if getattr(node.func, "id", "") == "getattr":
                names.update(text for text in texts if isinstance(text, str))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            if isinstance(node.slice, ast.Constant):
                words.add(node.slice.value)
    if len(nodes) == 1 and isinstance(nodes[0], ast.Constant):
        words.add(nodes[0].value)  # NAME = "TOKENPAK_…"
    return Part(file, frozenset(names), frozenset(words))


def _collect() -> tuple[
    dict[tuple[str, str], list[Part]], dict[tuple[str, str], tuple], list[Part]
]:
    parts: dict[tuple[str, str], list[Part]] = defaultdict(list)
    imports: dict[tuple[str, str], tuple[str | None, str]] = {}
    always: list[Part] = []

    def add(file: str, body: list[ast.stmt], owner: str = "") -> None:
        for node in _statements(body):
            if isinstance(node, ast.ClassDef):
                part = _part(file, *node.bases)
                parts[file, node.name].append(part._replace(names=part.names | {f"{node.name}()"}))
                add(file, node.body, node.name)
            elif isinstance(node, _DEFINITIONS):
                part = _part(file, node)
                parts[file, node.name].append(part)
                if owner and node.name.startswith(("__", "do_")):
                    parts[file, f"{owner}()"].append(part)
                if any(not isinstance(decorator, ast.Name) for decorator in node.decorator_list):
                    always.append(part)  # @router.get(…), @main.command(…)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if not isinstance(target, ast.Name):
                        always.append(_part(file, node))
                    elif target.id != "__all__":
                        parts[file, target.id].append(_part(file, node.value))
            elif not isinstance(node, (ast.Import, ast.ImportFrom)):
                direct = [getattr(node, field, None) for field in ("test", "iter", "value", "exc")]
                always.append(_part(file, *(value for value in direct if value is not None)))

    for file, tree in trees().items():
        if file in DESCRIPTIONS:
            continue
        add(file, tree.body)
        folder = ["tokenpak", *file.split("/")[:-1]]
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                start = folder[: len(folder) - node.level + 1] if node.level else []
                path = "/".join([*start, *(node.module or "").split(".")][1:]).rstrip("/")
                sources = (f"{path}.py", f"{path}/__init__.py".lstrip("/"))
                source = next((name for name in sources if name in trees()), None)
                for name in node.names:
                    imports[file, name.asname or name.name] = (source, name.name)
    return parts, imports, always


@lru_cache(maxsize=1)
def reachable() -> list[Part]:
    """Each part of the package that the program can reach."""
    parts, imports, always = _collect()
    files = defaultdict(list)
    for file, name in parts:
        files[name].append(file)

    def find(file: str, name: str, steps: int = 0) -> list[tuple[str, str]]:
        if (file, name) in parts:
            return [(file, name)]
        if (file, name) not in imports:
            return [(other, name) for other in files[name]]
        source, real = imports[file, name]
        return find(source, real, steps + 1) if source and steps < 9 else []

    found, seen, todo = list(always), set(), list(always)
    while todo:
        part = todo.pop()
        for name in part.names:
            for key in find(part.file, name):
                if key not in seen and key not in LOOKALIKES and name not in SHOW:
                    seen.add(key)
                    found += parts[key]
                    todo += parts[key]
    return found
