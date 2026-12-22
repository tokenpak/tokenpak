# SPDX-License-Identifier: Apache-2.0
"""User text below TokenPak's section in the AGENTS.md of Codex survives each TokenPak command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tokenpak.companion.codex import agents_md
from tokenpak.companion.codex.uninstall import clean_agents_md

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "codex_agents_md_texts.json"
#: The section of each earlier version, the newest one last.
OLD_SECTIONS = json.loads(_FIXTURE.read_text(encoding="utf-8"))["texts"]
USER_TEXT = "\n## My rules\n\n- Always run the linter.\n\nA last line without a heading.\n"


@pytest.fixture
def file(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_COMPANION_STYLE", raising=False)
    return tmp_path / "AGENTS.md"


def _add_user_text(file):
    with file.open("ab") as opened:
        opened.write(USER_TEXT.encode())


@pytest.mark.parametrize("style", ["standard", "lean"])
def test_refresh_keeps_user_text(file, monkeypatch, style):
    monkeypatch.setenv("TOKENPAK_COMPANION_STYLE", style)
    agents_md.install_agents_md()
    _add_user_text(file)
    before = file.read_bytes()
    for _ in range(2):
        agents_md.install_agents_md()
        assert file.read_bytes() == before


@pytest.mark.parametrize("old", range(len(OLD_SECTIONS)))
def test_upgrade_keeps_user_text(file, old):
    file.write_bytes((OLD_SECTIONS[old] + USER_TEXT).encode())
    agents_md.install_agents_md()
    assert file.read_bytes().endswith(USER_TEXT.encode())
    assert file.read_bytes().count(b"# TokenPak Companion") == 1


@pytest.mark.parametrize("mine_before", ["", "# Mine\n\n- before\n"], ids=["below", "around"])
def test_uninstall_keeps_the_file_and_user_text(file, mine_before):
    if mine_before:
        file.write_bytes(mine_before.encode())
    agents_md.install_agents_md()
    _add_user_text(file)
    assert clean_agents_md()[0] is True
    assert file.exists()
    left = file.read_bytes().decode()
    assert left.startswith(mine_before)
    assert left.endswith(USER_TEXT)
    assert "TokenPak Companion" not in left
