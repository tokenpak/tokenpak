# SPDX-License-Identifier: Apache-2.0
"""The block document schema ships in the package, equal to the published file."""

from __future__ import annotations

from pathlib import Path

from tokenpak.core import validator

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python <3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[2]


def test_validator_schema_path_is_a_copy_of_the_published_schema() -> None:
    assert validator._SCHEMA_PATH.is_file()
    published = ROOT / "schemas" / "tokenpak-v1.0.json"
    assert validator._SCHEMA_PATH.read_bytes() == published.read_bytes()


def test_schema_is_declared_as_package_data() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package = ROOT / "tokenpak"
    declared = {
        path
        for pattern in pyproject["tool"]["setuptools"]["package-data"]["tokenpak"]
        for path in package.glob(pattern)
    }
    assert validator._SCHEMA_PATH in declared
