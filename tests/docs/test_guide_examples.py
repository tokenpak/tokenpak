# SPDX-License-Identifier: Apache-2.0
"""The commands and Python examples of the main guides work as written."""

from __future__ import annotations

import importlib
import re
import runpy
import shlex
import textwrap
from pathlib import Path

import pytest

from tokenpak._cli_core import build_parser

DOCS = Path(__file__).resolve().parents[2] / "docs"


def _fences(page, *languages):
    source = (DOCS / page).read_text(encoding="utf-8")
    for match in re.finditer(r"^ *```(\w*)[^\n]*\n(.*?)^ *``` *$", source, re.M | re.S):
        if match[1] in languages:
            yield textwrap.dedent(match[2])


@pytest.mark.parametrize("page", ["index.md", "cache.md", "MIGRATION_GUIDE.md"])
def test_commands_are_accepted(page):
    parser = build_parser()
    checked = 0
    for body in _fences(page, "bash", "console"):
        for line in body.splitlines():
            if not line.startswith("tokenpak "):
                continue
            argv = shlex.split(line, comments=True)[1:]
            try:
                parser.parse_args(argv)
            except SystemExit as exc:
                pytest.fail(f"{page} rejects tokenpak {shlex.join(argv)} ({exc.code})")
            checked += 1
    assert checked


@pytest.mark.parametrize("page", ["compression.md", "guides/recipes.md", "guides/recipe-sdk.md"])
def test_recipe_examples_are_valid(page, tmp_path):
    from tokenpak.compression.recipe_sdk import RecipeSDK

    examples = [body for body in _fences(page, "yaml") if re.search(r"^name:", body, re.M)]
    assert examples
    for number, body in enumerate(examples):
        recipe = tmp_path / f"example_{number}.yaml"
        recipe.write_text(body, encoding="utf-8")
        assert RecipeSDK().validate(recipe) == []


@pytest.mark.parametrize(
    "page",
    [
        "index.md",
        "cache.md",
        "MIGRATION_GUIDE.md",
        "compression.md",
        "recipe-sdk.md",
        "guides/recipe-sdk.md",
    ],
)
def test_python_examples_run(page, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    # A block without a TokenPak import shows data or a signature, not a program.
    snippets = [
        body
        for body in _fences(page, "python")
        if re.search(r"^(from|import) tokenpak", body, re.M)
    ]
    assert snippets
    for number, body in enumerate(snippets):
        script = tmp_path / f"example_{number}.py"
        script.write_text(body, encoding="utf-8")
        runpy.run_path(str(script))


# The API reference is generated, and release logs describe old versions.
_IMPORT_PAGES = sorted(
    page.relative_to(DOCS).as_posix()
    for page in DOCS.rglob("*.md")
    if page.name != "API_REFERENCE.md" and "release-log" not in page.parts
)
_IMPORT = re.compile(
    r"\bfrom (tokenpak[\w.]*) import (\([^)]*\)|[\w ,]+)|(?:^\s*|[;\"'] ?)import (tokenpak[\w.]*)",
    re.M,
)


def _imports(page):
    """Each ``tokenpak`` import in a code block, also in shell commands."""
    source = (DOCS / page).read_text(encoding="utf-8")
    for match in re.finditer(r"^ *```[^\n]*\n(.*?)^ *``` *$", source, re.M | re.S):
        body = re.sub(r"#[^\n]*", "", textwrap.dedent(match[1]))
        body = re.sub(r"^ *(>>>|\.\.\.) ", "", body, flags=re.M)
        for found in _IMPORT.finditer(body):
            if found[3]:
                yield found[3], None
                continue
            for name in found[2].strip("()").split(","):
                if name.strip():
                    yield found[1], name.split()[0]


def test_every_tokenpak_import_in_the_docs_exists():
    missing = []
    checked = 0
    for page in _IMPORT_PAGES:
        for module, name in _imports(page):
            checked += 1
            try:
                loaded = importlib.import_module(module)
                if name and not hasattr(loaded, name):
                    importlib.import_module(f"{module}.{name}")
            except ImportError:
                missing.append(f"{page}: {module} {name or ''}")
    assert checked
    assert not missing, "\n".join(missing)
