"""Code that does not need the names that the standard library got in Python 3.11.

TokenPak supports Python 3.11 and later. Each test takes the name away in a new
interpreter, so it checks the fallback on each supported Python version.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(code: str, *args: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_teacher_pack_builds_without_datetime_utc(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "guide.md").write_text("deploy the release", encoding="utf-8")
    (tmp_path / "commands").mkdir()
    (tmp_path / "commands" / "deploy.py").write_text("", encoding="utf-8")
    code = """
import datetime, sys
vars(datetime).pop("UTC", None)
from tokenpak.compression.teacher import build_teacher_pack
from tokenpak.compression.teacher.builder import UTC
assert UTC is datetime.timezone.utc
root = sys.argv[1]
print(build_teacher_pack([root + "/notes"], [root + "/commands"], root + "/out").recipes_path)
"""
    recipes = Path(_run(code, str(tmp_path)).strip())
    document = json.loads(recipes.read_text(encoding="utf-8"))
    assert document["generated_at"].endswith("+00:00")
    assert [recipe["intent"] for recipe in document["recipes"]] == ["deploy"]


def test_toml_schema_without_tomllib() -> None:
    code = """
import sys, types
import tomllib as parser
sys.modules["tomllib"] = None
sys.modules["tomli"] = parser
from tokenpak.compression.processors.data import DataProcessor
print(DataProcessor()._process_toml("[tool]\\nname = 'x'\\n"))
"""
    assert _run(code).startswith("[TOML Schema]")
