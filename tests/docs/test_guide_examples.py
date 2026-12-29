# SPDX-License-Identifier: Apache-2.0
"""The commands and Python examples of the main guides work as written."""

from __future__ import annotations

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


@pytest.mark.parametrize("page", ["index.md", "cache.md", "MIGRATION_GUIDE.md"])
def test_python_examples_run(page, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    snippets = list(_fences(page, "python"))
    assert snippets
    for number, body in enumerate(snippets):
        script = tmp_path / f"example_{number}.py"
        script.write_text(body, encoding="utf-8")
        runpy.run_path(str(script))


def test_install_check_imports_exist():
    text = "\n".join(_fences("install-guide.md", "bash"))
    imports = re.findall(r"^from (tokenpak[\w.]*) import (\w+)$", text, re.M)
    assert imports
    for module, name in imports:
        assert hasattr(__import__(module, fromlist=[name]), name), f"{module}.{name}"
