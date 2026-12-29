"""The pages name the Python that each TokenPak version needs."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_adapter_rows_name_the_python_of_their_version() -> None:
    rows = re.findall(
        r"^\| (v1\S+) \| [^|]+ \| (\S+) \|",
        _read("docs/adapter-compatibility-matrix.md"),
        re.MULTILINE,
    )
    needs = tomllib.loads(_read("pyproject.toml"))["project"]["requires-python"]
    now = needs.removeprefix(">=") + "+"
    assert rows and {version for version, _ in rows} == {"v1.40+", "v1.0–v1.39"}
    assert {python for version, python in rows if version == "v1.40+"} == {now}
    assert {python for version, python in rows if version != "v1.40+"} == {"3.10+"}


@pytest.mark.parametrize(
    "page", ["docs/faq.md", "docs/install-guide.md", "docs/adapter-compatibility-matrix.md"]
)
def test_python_310_users_learn_that_an_upgrade_needs_the_option(page: str) -> None:
    text = " ".join(_read(page).split())
    assert "new installation with `" in text
    start = text.index("existing installation keeps its version")
    assert "pip install --upgrade tokenpak`" in text[start : start + 200]
