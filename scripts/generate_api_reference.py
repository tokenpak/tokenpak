#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Generate the Python SDK reference without importing providers or starting services."""

from __future__ import annotations

import argparse
import ast
import html
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "tokenpak"
OUT = ROOT / "docs" / "API_REFERENCE.md"
Function = ast.FunctionDef | ast.AsyncFunctionDef
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

# The public SDK draws on a subset of the main package. Walking the server,
# CLI and test trees used to document unrelated classes and stale imports.
CORE = (
    "compression/pack.py",
    "compression/report.py",
    "core/tokens.py",
    "compression/engines/__init__.py",
    "compression/engines/base.py",
    "compression/engines/heuristic.py",
    "compression/engines/llmlingua.py",
    "compression/recipes.py",
    "compression/recipe_sdk.py",
    "compression/wire.py",
    "core/validator.py",
    "core/registry/__init__.py",
    "cache/cache_manager.py",
    "cache/stable_cache.py",
    "cache/volatile_cache.py",
    "telemetry/__init__.py",
    "telemetry/collector.py",
    "telemetry/cost_tracker.py",
    "telemetry/budgeter.py",
    "telemetry/budget_allocator.py",
    "orchestration/handoff.py",
    "proxy/reroute.py",
)

INTRO = """# Python SDK reference

Start with [SDK workflows](guides/sdk-workflows.md) for a runnable debugging example
or [Recipe SDK](guides/recipe-sdk.md) for local transformations.

| Task | Common imports |
| --- | --- |
| Build and measure a prompt | ``from tokenpak import ContextPack, PackBlock, count_tokens, pack_prompt`` |
| Preview a recipe | ``from tokenpak.compression.recipe_sdk import RecipeSDK`` |
| Select a bundled rule | ``from tokenpak.compression.recipes import get_oss_engine`` |
| Contact the proxy | ``from tokenpak.sdk import TokenPakClient, AsyncTokenPakClient`` |
| Connect a native client | ``from tokenpak.sdk import wrap_openai, wrap_anthropic`` |
| Handle an HTTP 402 pause | ``from tokenpak.sdk import SpendGuardBlockedError, SessionRerouteError`` |
| Exchange agent context | ``from tokenpak import HandoffManager, HandoffWire`` |

This page lists the modules where SDK functions and classes are defined.
Class sections show declared methods and annotated data fields. Inherited
methods appear on their base classes. Examples and optional framework
packages have their own guides. Regenerate with
`python scripts/generate_api_reference.py`."""


def discover(folder: str) -> list[Path]:
    return sorted(
        path
        for path in (SRC / folder).rglob("*.py")
        if not {"examples", "tests", "__pycache__"}.intersection(path.relative_to(SRC).parts)
        and not path.name.startswith("_")
        and path.stem != "openclaw"
    )


def summary(node: Function | ast.ClassDef) -> str:
    """Keep a complete first sentence without rendering docstring examples as markup."""
    doc = ast.get_docstring(node)
    if not doc:
        return ""
    first = " ".join(doc.split("\n\n", 1)[0].split())
    sentence = first.partition(". ")[0].rstrip(".")
    if len(sentence) > 190 or ">>>" in sentence or not sentence or sentence.endswith(":"):
        return ""
    sentence = sentence.replace(":class:", "").replace(":meth:", "")
    return html.escape(sentence, quote=False).replace("``", "`") + "."


def signature(node: Function) -> str:
    """Display keyword-only, positional-only, variadic and asynchronous parameters."""
    decorators = [ast.unparse(d) for d in node.decorator_list]
    labels = [
        f"@{d}"
        for d in decorators
        if d in ("classmethod", "staticmethod", "property") or d.endswith(".setter")
    ]
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    result = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return "\n".join([*labels, f"{prefix}def {node.name}({ast.unparse(node.args)}){result}: ..."])


def class_section(node: ast.ClassDef) -> list[str]:
    bases = ", ".join(
        ast.unparse(base) for base in node.bases if not ast.unparse(base).startswith("_")
    )
    title = f"{node.name}({bases})" if bases else node.name
    lines = [f"#### `{title}`", ""]
    doc = summary(node)
    if doc:
        lines += [doc, ""]
    signatures = []
    for member in node.body:
        if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
            if not member.target.id.startswith("_"):
                signatures.append(ast.unparse(member))
        elif isinstance(member, FUNCTIONS):
            if member.name == "__init__" or not member.name.startswith("_"):
                signatures.append(signature(member))
    # Include user-facing methods inherited from internal implementation
    # classes that have no separate page in the public reference.
    private_bases = {
        "_MemoryCache": ("cache/_memory.py", "_MemoryCache"),
        "_WireHandoff": ("sdk/crewai/_wire.py", "TokenPakHandoff"),
    }
    declared = {member.name for member in node.body if isinstance(member, FUNCTIONS)}
    for base in node.bases:
        origin = private_bases.get(ast.unparse(base))
        if origin is None:
            continue
        path, name = origin
        tree = ast.parse((SRC / path).read_text(encoding="utf-8-sig"))
        parent = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == name)
        for method in parent.body:
            if (
                isinstance(method, FUNCTIONS)
                and not method.name.startswith("_")
                and method.name not in declared
            ):
                signatures.append(signature(method))
    if signatures:
        lines += ["```python", *signatures, "```", ""]
    return lines


def module_section(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    module = ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
    public = [
        item
        for item in tree.body
        if isinstance(item, (*FUNCTIONS, ast.ClassDef)) and not item.name.startswith("_")
    ]
    if not public:
        return []
    lines = [f"### `{module}`", ""]
    for item in public:
        if isinstance(item, ast.ClassDef):
            lines.extend(class_section(item))
        else:
            lines += ["```python", signature(item), "```", ""]
            doc = summary(item)
            if doc:
                lines += [doc, ""]
    return lines


def build_markdown() -> str:
    lines = [INTRO, ""]
    for category, paths in (
        ("Clients and integrations", discover("sdk")),
        ("Prompts, data and workflow support", [SRC / path for path in CORE]),
        ("TIP contracts", discover("tip")),
    ):
        lines += [f"## {category}", ""]
        for path in paths:
            lines.extend(module_section(path))
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail when the checked-in reference is stale"
    )
    args = parser.parse_args()
    page = build_markdown()
    if args.check:
        if not OUT.is_file() or page != OUT.read_text(encoding="utf-8"):
            raise SystemExit(
                "Run python scripts/generate_api_reference.py to update the SDK reference."
            )
        print("Python SDK reference is current.")
    else:
        OUT.write_text(page, encoding="utf-8", newline="\n")
        print(f"Wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
