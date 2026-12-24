# SPDX-License-Identifier: Apache-2.0
"""Backup-preservation and surgical-revert safety tests for `tokenpak integrate`.

Covers:
  - Cursor, Aider, and Continue use unique timestamped ``<file>.bak.<ns>``
    backups (never single-slot ``.bak`` overwrites) and fall back to legacy
    ``.bak`` files when present.
  - Idempotent re-apply performs zero writes and creates zero extra backups.
  - Malformed or non-object configs fail before creating any backup and leave
    existing backups byte-for-byte untouched.
  - ``--revert`` for Cursor, Aider, Continue, and Claude Code surgically
    restores only TokenPak-managed keys/entries without clobbering intervening
    user edits.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from tokenpak.cli.commands import integrate as integrate_mod
from tokenpak.cli.commands.integrate import (
    _apply_aider,
    _apply_claude_code,
    _apply_continue,
    _apply_cursor,
    _bak_aider,
    _bak_continue,
    _bak_cursor,
    _find,
    _revert_integration,
    _target_from_backup,
)

PROXY_1 = "http://localhost:8766"
PROXY_2 = "http://localhost:9766"


@pytest.fixture()
def tmp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    return tmp_path


@pytest.fixture()
def cursor_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    settings = tmp_path / "Cursor" / "User" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(integrate_mod, "_cursor_settings_path", lambda: settings)
    return settings


# ---------------------------------------------------------------------------
# Filename helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bak_name", "expected"),
    [
        ("settings.json.bak.1730000000123", "settings.json"),
        ("settings.json.bak", "settings.json"),
        (".aider.conf.yml.bak.1730000000123", ".aider.conf.yml"),
        (".aider.conf.yml.bak", ".aider.conf.yml"),
        ("config.json.bak.42", "config.json"),
        ("config.json.bak", "config.json"),
    ],
)
def test_target_from_backup(tmp_path: Path, bak_name: str, expected: str) -> None:
    assert _target_from_backup(tmp_path / bak_name) == tmp_path / expected


# ---------------------------------------------------------------------------
# Cursor: timestamped backups, no-op safety, parse failure, surgical revert
# ---------------------------------------------------------------------------


def test_cursor_timestamped_backups_never_overwrite_earlier_snapshots(
    cursor_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_bytes = json.dumps({"editor.fontSize": 14}, indent=2).encode("utf-8")
    cursor_settings.write_bytes(original_bytes)
    legacy = cursor_settings.with_name("settings.json.bak")
    legacy.write_bytes(b'{"legacy": true}\n')
    assert _bak_cursor() == legacy

    monkeypatch.setattr(integrate_mod.time, "time_ns", lambda: 1000)

    r1 = _apply_cursor(PROXY_1)
    assert r1.ok is True
    assert r1.backup_path == str(cursor_settings.with_name("settings.json.bak.1000"))
    assert Path(r1.backup_path).read_bytes() == original_bytes
    assert legacy.read_bytes() == b'{"legacy": true}\n'

    # Idempotent second apply creates zero new backups.
    r2 = _apply_cursor(PROXY_1)
    assert r2.ok is True
    assert "no changes" in r2.summary.lower()
    backups_after_noop = sorted(cursor_settings.parent.glob("settings.json.bak.*"))
    assert [b.name for b in backups_after_noop] == ["settings.json.bak.1000"]

    # Applying a different URL creates a second distinct snapshot without overwriting the first.
    first_applied_bytes = cursor_settings.read_bytes()
    r3 = _apply_cursor(PROXY_2)
    assert r3.ok is True
    backups = sorted(cursor_settings.parent.glob("settings.json.bak.*"))
    assert [b.name for b in backups] == ["settings.json.bak.1000", "settings.json.bak.1001"]
    assert backups[0].read_bytes() == original_bytes
    assert backups[1].read_bytes() == first_applied_bytes
    assert _bak_cursor() == backups[1]

    if os.name != "nt":
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600


@pytest.mark.parametrize("raw", [b"{bad json", b'["not", "an", "object"]'])
def test_cursor_malformed_or_non_dict_fails_without_writing_backup(
    cursor_settings: Path, raw: bytes
) -> None:
    cursor_settings.write_bytes(raw)
    existing_bak = cursor_settings.with_name("settings.json.bak")
    existing_bak.write_bytes(b'{"good": true}\n')

    res = _apply_cursor(PROXY_1)
    assert res.ok is False
    assert res.backup_path is None
    assert cursor_settings.read_bytes() == raw
    assert existing_bak.read_bytes() == b'{"good": true}\n'
    assert list(cursor_settings.parent.glob("settings.json.bak.*")) == []


def test_cursor_revert_preserves_intervening_user_edits(cursor_settings: Path) -> None:
    from tokenpak import _offline_repair as repair

    prior = json.dumps(
        {
            "editor.fontSize": 14,
            "cursor.general.openaiBaseUrl": "https://custom-gateway.example/v1",
        },
        indent=2,
    ).encode("utf-8")
    cursor_settings.write_bytes(prior)
    # TRU-02: new installs refuse overwriting an unowned Cursor gateway.
    assert _apply_cursor(PROXY_1).ok is False
    assert cursor_settings.read_bytes() == prior

    # Legacy recovery fixture: pre-TRU-02 backup + applied state still reverts cleanly.
    bak = cursor_settings.with_name("settings.json.bak.1000")
    bak.write_bytes(prior)
    applied = repair.installed("cursor", prior, PROXY_1)
    cursor_settings.write_bytes(applied)
    receipt = cursor_settings.with_name(cursor_settings.name + ".tokenpak-repair.json")
    receipt.write_bytes(
        repair._json(repair._entry("cursor", bak, PROXY_1, applied, target=cursor_settings))
    )

    # User edits Cursor settings after --apply.
    cur = json.loads(cursor_settings.read_text(encoding="utf-8"))
    cur["editor.fontSize"] = 18
    cur["workbench.colorTheme"] = "Default Dark Modern"
    cursor_settings.write_text(json.dumps(cur, indent=2), encoding="utf-8")

    integ = _find("cursor")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is True

    after = json.loads(cursor_settings.read_text(encoding="utf-8"))
    assert after["editor.fontSize"] == 18
    assert after["workbench.colorTheme"] == "Default Dark Modern"
    # Pre-existing custom OpenAI URL restored; TokenPak-added Anthropic URL removed.
    assert after["cursor.general.openaiBaseUrl"] == "https://custom-gateway.example/v1"
    assert "cursor.general.anthropicBaseUrl" not in after


def test_cursor_revert_refuses_corrupt_target_without_clobbering(cursor_settings: Path) -> None:
    cursor_settings.write_text('{"editor.fontSize": 14}\n', encoding="utf-8")
    assert _apply_cursor(PROXY_1).ok is True

    jsonc = b'{\n  // user comment\n  "editor.fontSize": 18,\n}\n'
    cursor_settings.write_bytes(jsonc)

    integ = _find("cursor")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is False
    assert rev.backup_path is not None
    assert cursor_settings.read_bytes() == jsonc


def test_cursor_revert_restores_deleted_target(cursor_settings: Path) -> None:
    original = '{"editor.fontSize": 14}\n'
    cursor_settings.write_text(original, encoding="utf-8")
    assert _apply_cursor(PROXY_1).ok is True
    cursor_settings.unlink()

    integ = _find("cursor")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is True
    assert cursor_settings.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Aider: timestamped backups, no-op safety, surgical revert
# ---------------------------------------------------------------------------


def test_aider_timestamped_backups_and_noop(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_home / ".aider.conf.yml"
    original = "# user config\nmodel: claude-sonnet-4-6\n"
    conf.write_text(original, encoding="utf-8")
    monkeypatch.setattr(integrate_mod.time, "time_ns", lambda: 2000)

    r1 = _apply_aider(PROXY_1)
    assert r1.ok is True
    assert r1.backup_path == str(tmp_home / ".aider.conf.yml.bak.2000")
    assert Path(r1.backup_path).read_text(encoding="utf-8") == original

    # Re-apply with identical proxy URL: zero new backups.
    r2 = _apply_aider(PROXY_1)
    assert r2.ok is True
    assert "no changes" in r2.summary.lower()
    assert [p.name for p in sorted(tmp_home.glob(".aider.conf.yml.bak.*"))] == [
        ".aider.conf.yml.bak.2000"
    ]

    # Re-apply with new URL: second timestamped backup created; first untouched.
    r3 = _apply_aider(PROXY_2)
    assert r3.ok is True
    baks = sorted(tmp_home.glob(".aider.conf.yml.bak.*"))
    assert [p.name for p in baks] == [".aider.conf.yml.bak.2000", ".aider.conf.yml.bak.2001"]
    assert baks[0].read_text(encoding="utf-8") == original
    assert _bak_aider() == baks[1]


def test_aider_revert_preserves_intervening_edits_and_crlf(tmp_home: Path) -> None:
    from tokenpak import _offline_repair as repair

    conf = tmp_home / ".aider.conf.yml"
    prior = b"# keep me\r\nmodel: gpt-4o\r\nopenai-api-base: https://custom.example/v1\r\n"
    conf.write_bytes(prior)
    # TRU-02: new installs refuse overwriting an unowned Aider gateway.
    assert _apply_aider(PROXY_1).ok is False
    assert conf.read_bytes() == prior

    # Legacy recovery fixture: pre-TRU-02 backup + receipt still reverts cleanly.
    bak = conf.with_name(conf.name + ".bak.1000")
    bak.write_bytes(prior)
    applied = repair.installed("aider", prior, PROXY_1)
    conf.write_bytes(applied)
    _, receipt = repair._paths("aider")
    receipt.write_bytes(repair._json(repair._entry("aider", bak, PROXY_1, applied)))

    # User edits Aider config after --apply (preserving CRLF).
    text = conf.read_bytes().decode("utf-8")
    text = text.replace("model: gpt-4o", "model: claude-opus-4-7") + "dark-mode: true\r\n"
    conf.write_bytes(text.encode("utf-8"))

    integ = _find("aider")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is True

    raw = conf.read_bytes()
    assert b"\r\n" in raw
    assert b"\r\r\n" not in raw
    lines = raw.decode("utf-8").splitlines()
    assert "# keep me" in lines
    assert "model: claude-opus-4-7" in lines
    assert "dark-mode: true" in lines
    assert "openai-api-base: https://custom.example/v1" in lines
    assert not any(ln.startswith("anthropic-api-base:") for ln in lines)


# ---------------------------------------------------------------------------
# Continue.dev: timestamped backups, parse failure, surgical revert
# ---------------------------------------------------------------------------


def test_continue_timestamped_backups_and_parse_failure(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_home / ".continue" / "config.json"
    cfg.parent.mkdir(parents=True)
    original = json.dumps(
        {
            "allowAnonymousTelemetry": False,
            "models": [{"title": "my-local", "provider": "ollama", "model": "llama3"}],
        },
        indent=2,
    )
    cfg.write_text(original, encoding="utf-8")
    monkeypatch.setattr(integrate_mod.time, "time_ns", lambda: 3000)

    r1 = _apply_continue(PROXY_1)
    assert r1.ok is True
    assert r1.backup_path == str(cfg.with_name("config.json.bak.3000"))

    # No-op second apply creates no extra backup.
    r2 = _apply_continue(PROXY_1)
    assert r2.ok is True
    assert "no changes" in r2.summary.lower()
    assert [p.name for p in sorted(cfg.parent.glob("config.json.bak.*"))] == [
        "config.json.bak.3000"
    ]

    # Different URL creates new timestamped backup, preserving first.
    r3 = _apply_continue(PROXY_2)
    assert r3.ok is True
    baks = sorted(cfg.parent.glob("config.json.bak.*"))
    assert [p.name for p in baks] == ["config.json.bak.3000", "config.json.bak.3001"]
    assert _bak_continue() == baks[1]

    # Corrupt file fails before creating a third backup.
    cfg.write_bytes(b"{broken")
    r4 = _apply_continue(PROXY_1)
    assert r4.ok is False
    assert r4.backup_path is None
    assert [p.name for p in sorted(cfg.parent.glob("config.json.bak.*"))] == [
        "config.json.bak.3000",
        "config.json.bak.3001",
    ]


def test_continue_revert_preserves_intervening_user_models_and_settings(tmp_home: Path) -> None:
    from tokenpak import _offline_repair as repair

    cfg = tmp_home / ".continue" / "config.json"
    cfg.parent.mkdir(parents=True)
    prior = json.dumps(
        {
            "allowAnonymousTelemetry": False,
            "models": [
                {"title": "my-local", "provider": "ollama", "model": "llama3"},
                {
                    "title": "tokenpak-gpt4o",
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "apiBase": "https://old.example/v1",
                },
            ],
        },
        indent=2,
    ).encode("utf-8")
    cfg.write_bytes(prior)
    # TRU-02: new installs refuse overwriting an unowned tokenpak-* Continue entry.
    assert _apply_continue(PROXY_1).ok is False
    assert cfg.read_bytes() == prior

    # Legacy recovery fixture: pre-TRU-02 backup + receipt still reverts cleanly.
    bak = cfg.with_name(cfg.name + ".bak.1000")
    bak.write_bytes(prior)
    applied = repair.installed("continue", prior, PROXY_1)
    cfg.write_bytes(applied)
    _, receipt = repair._paths("continue")
    receipt.write_bytes(repair._json(repair._entry("continue", bak, PROXY_1, applied)))

    # User adds a model and edits top-level config after --apply.
    cur = json.loads(cfg.read_text(encoding="utf-8"))
    cur["models"].append({"title": "added-later", "provider": "openai", "model": "o3"})
    cur["tabAutocompleteModel"] = {"title": "starcoder", "provider": "ollama"}
    cfg.write_text(json.dumps(cur, indent=2), encoding="utf-8")

    integ = _find("continue")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is True

    after = json.loads(cfg.read_text(encoding="utf-8"))
    assert after["allowAnonymousTelemetry"] is False
    assert after["tabAutocompleteModel"] == {"title": "starcoder", "provider": "ollama"}
    titles = [m["title"] for m in after["models"]]
    assert titles == ["my-local", "tokenpak-gpt4o", "added-later"]
    restored_gpt4o = next(m for m in after["models"] if m["title"] == "tokenpak-gpt4o")
    assert restored_gpt4o["apiBase"] == "https://old.example/v1"


# ---------------------------------------------------------------------------
# Claude Code: surgical revert preserves intervening user edits
# ---------------------------------------------------------------------------


def test_claude_code_revert_preserves_intervening_user_edits(tmp_home: Path) -> None:
    settings = tmp_home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"theme": "dark", "env": {"KEEP_ME": "1"}}, indent=2),
        encoding="utf-8",
    )
    assert _apply_claude_code(PROXY_1).ok is True

    # User edits settings.json after --apply.
    cur = json.loads(settings.read_text(encoding="utf-8"))
    cur["theme"] = "light"
    cur["model"] = "claude-opus-4-7"
    cur["env"]["USER_ADDED"] = "hello"
    cur["permissions"] = {"allow": ["Bash(git status)"], "defaultMode": "acceptEdits"}
    settings.write_text(json.dumps(cur, indent=2), encoding="utf-8")

    integ = _find("claude-code")
    assert integ is not None
    rev = _revert_integration(integ)
    assert rev.ok is True

    after = json.loads(settings.read_text(encoding="utf-8"))
    assert after["theme"] == "light"
    assert after["model"] == "claude-opus-4-7"
    assert after["env"] == {"KEEP_ME": "1", "USER_ADDED": "hello"}
    assert after["permissions"] == cur["permissions"]
