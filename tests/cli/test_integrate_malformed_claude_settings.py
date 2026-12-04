# SPDX-License-Identifier: Apache-2.0
"""`tokenpak integrate claude-code` must not replace an unparseable settings.json.

The Claude Code applier read settings through a helper that answers ``{}`` for
a file it cannot parse — the same answer it gives for a missing file — and
wrote that dict back. One stray comma in a hand-edited
``~/.claude/settings.json`` was enough for ``--apply`` to replace the whole
file with two routing keys and report "Applied".

These assert the bytes on disk and the reported failure, not output shape.
Every path lives under ``tmp_path``; nothing here resolves the real home.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from tokenpak.cli.commands import integrate as integrate_mod
from tokenpak.cli.commands.integrate import (
    _apply_claude_code,
    _find,
    _preview_claude_code,
    _run_guided_form,
    run_integrate,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROXY = "http://localhost:8766"

# CRLF line endings, a comment and a trailing comma: what a hand edit on
# Windows leaves behind. Compared byte-for-byte, never re-serialised.
MALFORMED_SETTINGS = (
    b'{\r\n  // hand-edited\r\n  "env": {"KEEP_ME": "yes",},\r\n'
    b'  "permissions": {"allow": ["Bash(git status)"]}\r\n}\r\n'
)
VALID_SETTINGS = b'{\n  "theme": "dark",\n  "env": {"KEEP_ME": "yes"}\n}\n'


def _json_error(raw: bytes) -> str:
    """The parse error json itself reports for *raw* (stable across versions)."""
    with pytest.raises(json.JSONDecodeError) as excinfo:
        json.loads(raw)
    return str(excinfo.value)


@pytest.fixture()
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    return tmp_path


@pytest.fixture()
def malformed_settings(tmp_home):
    p = tmp_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True)
    p.write_bytes(MALFORMED_SETTINGS)
    return p


def _args(**kwargs) -> argparse.Namespace:
    defaults = {
        "proxy_url": PROXY,
        "apply": True,
        "revert": False,
        "client": "claude-code",
        "all": False,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def _assert_untouched(settings_file: Path) -> None:
    assert settings_file.read_bytes() == MALFORMED_SETTINGS
    # No backup, no temp file, nothing else written next to it.
    assert sorted(p.name for p in settings_file.parent.iterdir()) == ["settings.json"]


# ---------------------------------------------------------------------------
# Unparseable settings.json — failure before any write
# ---------------------------------------------------------------------------


def test_apply_returns_failure_naming_file_and_parse_error(malformed_settings):
    result = _apply_claude_code(PROXY)

    assert result.ok is False
    assert result.error is not None
    assert str(malformed_settings) in result.error
    assert _json_error(MALFORMED_SETTINGS) in result.error
    assert result.backup_path is None
    assert result.changes == []
    _assert_untouched(malformed_settings)


def test_apply_leaves_an_earlier_backup_alone(malformed_settings):
    """The .bak from a previous good apply is the user's way back; a refused
    run must not replace it with a copy of the broken file."""
    bak = malformed_settings.with_suffix(".json.bak")
    bak.write_bytes(VALID_SETTINGS)

    result = _apply_claude_code(PROXY)

    assert result.ok is False
    assert bak.read_bytes() == VALID_SETTINGS
    assert malformed_settings.read_bytes() == MALFORMED_SETTINGS


def test_run_integrate_apply_exits_nonzero_and_prints_the_reason(malformed_settings, capsys):
    rc = run_integrate(_args())

    out = capsys.readouterr().out
    assert rc == 1
    assert "Applied" not in out
    assert str(malformed_settings) in out
    assert _json_error(MALFORMED_SETTINGS) in out
    _assert_untouched(malformed_settings)


def test_run_integrate_apply_does_not_go_on_to_write_the_tier(malformed_settings, capsys):
    """With --tier the tier step writes settings.json too; it must not run
    after the base apply was refused."""
    with mock.patch.object(integrate_mod, "_apply_tier_and_render") as tier_step:
        rc = run_integrate(_args(tier="standard", yes=False))

    assert rc == 1
    tier_step.assert_not_called()
    _assert_untouched(malformed_settings)


def test_guided_form_previews_the_problem_and_fails_on_confirm(malformed_settings, capsys):
    integration = _find("claude-code")
    assert integration is not None
    with mock.patch.object(integrate_mod, "_tty_confirm", return_value=True):
        rc = _run_guided_form(integration, PROXY)

    out = capsys.readouterr().out
    assert rc == 1
    assert "Cannot apply" in out
    assert str(malformed_settings) in out
    _assert_untouched(malformed_settings)


def test_preview_does_not_describe_a_change_it_will_refuse(malformed_settings):
    preview = _preview_claude_code(PROXY)

    assert "Cannot apply" in preview
    assert str(malformed_settings) in preview
    assert _json_error(MALFORMED_SETTINGS) in preview
    assert "(unset)" not in preview
    _assert_untouched(malformed_settings)


def test_cli_apply_exits_nonzero_and_preserves_the_file(tmp_path):
    """End to end through the real parser, with the home redirected by env."""
    settings_file = tmp_path / ".claude" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_bytes(MALFORMED_SETTINGS)

    env = {
        k: v for k, v in os.environ.items() if not k.upper().startswith(("TOKENPAK", "OPENCLAW"))
    }
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        NO_COLOR="1",
        TERM="dumb",
        PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak.cli", "integrate", "claude-code", "--apply"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        env=env,
        timeout=180,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1, combined
    assert str(settings_file) in combined, combined
    assert _json_error(MALFORMED_SETTINGS) in combined, combined
    _assert_untouched(settings_file)


# ---------------------------------------------------------------------------
# Valid and missing files — unchanged behavior
# ---------------------------------------------------------------------------


def test_valid_settings_are_still_updated_and_backed_up(tmp_home):
    p = tmp_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True)
    p.write_bytes(VALID_SETTINGS)

    result = _apply_claude_code(PROXY)

    assert result.ok is True
    data = json.loads(p.read_text())
    assert data["theme"] == "dark"
    assert data["env"]["KEEP_ME"] == "yes"
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY
    (bak,) = p.parent.glob("settings.json.bak.*")
    assert bak.suffix[1:].isdigit()
    assert result.backup_path == str(bak)
    assert bak.read_bytes() == VALID_SETTINGS


def test_missing_settings_are_still_created_without_a_backup(tmp_home):
    result = _apply_claude_code(PROXY)

    p = tmp_home / ".claude" / "settings.json"
    assert result.ok is True
    assert result.backup_path is None
    assert json.loads(p.read_text())["env"]["ANTHROPIC_BASE_URL"] == PROXY
    assert sorted(f.name for f in p.parent.iterdir()) == ["settings.json"]
