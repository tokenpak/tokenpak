# SPDX-License-Identifier: Apache-2.0
"""SQLite before 3.35, which Python 3.10 still meets, needs the target of an upsert."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import tokenpak


def test_every_upsert_names_its_conflict_target():
    texts = {
        path: path.read_text(encoding="utf-8")
        for path in Path(tokenpak.__file__).parent.rglob("*.py")
    }
    # Few files have the word. To parse all of them takes most of the time.
    texts = {path: text for path, text in texts.items() if "conflict" in text.lower()}
    assert texts
    found = [
        f"{path.name}:{node.lineno}"
        for path, text in texts.items()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.search(r"ON\s+CONFLICT\s+DO\s+UPDATE", node.value, re.IGNORECASE)
    ]
    assert found == []
