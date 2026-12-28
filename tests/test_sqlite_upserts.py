# SPDX-License-Identifier: Apache-2.0
"""SQLite before 3.35, which Python 3.10 still meets, needs the target of an upsert."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import tokenpak


def test_every_upsert_names_its_conflict_target():
    found = [
        f"{path.name}:{node.lineno}"
        for path in Path(tokenpak.__file__).parent.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.search(r"ON\s+CONFLICT\s+DO\s+UPDATE", node.value, re.IGNORECASE)
    ]
    assert found == []
