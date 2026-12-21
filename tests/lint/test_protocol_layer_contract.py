# SPDX-License-Identifier: Apache-2.0
"""Verify protocol contracts depend only on core/stdlib, never on services."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tokenpak.core._verified_json import digest, parse_json
from tokenpak.services.optimization import verified_context

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTOCOL_DIR = REPO_ROOT / "tokenpak" / "protocol"
TIP_DIR = REPO_ROOT / "tokenpak" / "tip"


def test_verified_context_reexports_core_json_primitives() -> None:
    assert verified_context.digest is digest
    assert verified_context.parse_json is parse_json
    assert digest("hello") == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert parse_json('{"a": 1}') == {"a": 1}
    with pytest.raises(ValueError, match="duplicate property"):
        parse_json('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="invalid number"):
        parse_json('{"a": NaN}')


def test_protocol_and_tip_packages_have_no_upward_imports() -> None:
    forbidden_common = ("tokenpak.services", "tokenpak.proxy", "tokenpak.cli", "tokenpak.companion")
    offenders: list[str] = []
    for pkg_dir, extra_forbidden in (
        (PROTOCOL_DIR, ("tokenpak.tip",)),
        (TIP_DIR, ()),
    ):
        forbidden = forbidden_common + extra_forbidden
        for py_file in sorted(pkg_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(forbidden):
                            offenders.append(
                                f"{pkg_dir.name}/{py_file.name}:{node.lineno}: import {alias.name}"
                            )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith(forbidden):
                        offenders.append(
                            f"{pkg_dir.name}/{py_file.name}:{node.lineno}: from {node.module}"
                        )
    assert offenders == []
