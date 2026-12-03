# SPDX-License-Identifier: Apache-2.0
"""Regression tests for uninstalling Claude Code routing in a fake home."""

import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, setup, uninstall


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "test"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "test"))
    path = install._settings_path()
    path.parent.mkdir()
    return path


@pytest.mark.parametrize("backup_kind", ["timestamped", "legacy"])
def test_soft_uninstall_after_two_installs(settings_path, backup_kind, capsys):
    original = {
        "env": {
            "ANTHROPIC_BASE_URL": "https://anthropic.example",
            "OPENAI_BASE_URL": "https://openai.example",
            "USER_SETTING": "before",
        },
        "theme": "dark",
    }
    install._atomic_write_settings(original)
    install.configure_settings(proxy_url="http://localhost:9000")
    first_backup = install._latest_settings_backup()
    if backup_kind == "legacy":
        first_backup.rename(settings_path.with_suffix(".json.bak"))
    install.configure_settings(proxy_url="http://localhost:9001")
    newest = install._latest_settings_backup()
    assert json.loads(newest.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == "http://localhost:9000"
    if backup_kind == "legacy":
        # A broken snapshot must not hide an earlier usable one.
        invalid = newest.with_name(f"{settings_path.name}.bak.{int(newest.suffix[1:]) + 1}")
        invalid.write_bytes(b"{")
    backups = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}

    live = install._load_settings_for_update()
    live["model"] = "example-model"
    del live["theme"]
    live["env"]["USER_SETTING"] = "after"
    install._atomic_write_settings(live)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "done"
    assert install._load_settings_for_update() == {
        "model": "example-model",
        "env": {**original["env"], "USER_SETTING": "after"},
    }
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == backups
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "noop"
    assert list(settings_path.parent.glob("*.tmp")) == []


def test_soft_uninstall_without_backup(settings_path, monkeypatch):
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {}}


@pytest.mark.parametrize("backup_name", ["settings.json.bak", "settings.json.bak.1"])
@pytest.mark.parametrize("repeat_install", [False, True])
def test_soft_uninstall_after_install_creates_settings(settings_path, backup_name, repeat_install):
    old_backup = settings_path.with_name(backup_name)
    original = b'{"env": {"ANTHROPIC_BASE_URL": "https://old-gateway.invalid"}}'
    old_backup.write_bytes(original)
    assert not settings_path.exists()

    install.configure_settings(proxy_url="http://localhost:9000")
    if repeat_install:
        install.configure_settings(proxy_url="http://localhost:9001")

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {}}
    assert old_backup.read_bytes() == original


def test_soft_uninstall_after_clock_rollback(settings_path, monkeypatch):
    monkeypatch.setattr(install.time, "time_ns", lambda: 100)
    old_backup = settings_path.with_name("settings.json.bak.200")
    original = b'{"env":{"ANTHROPIC_BASE_URL":"https://old-gateway.invalid"}}'
    old_backup.write_bytes(original)
    assert not settings_path.exists()

    install.configure_settings(proxy_url="http://localhost:9000")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert old_backup.read_bytes() == original
    assert install._load_settings_for_update() == {"env": {}}

    # A later install must still restore its own settings while the clock is behind.
    current = {"env": {"ANTHROPIC_BASE_URL": "https://current-gateway.invalid"}}
    install._atomic_write_settings(current)
    install.configure_settings(proxy_url="http://localhost:9001")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == current
    assert old_backup.read_bytes() == original


def test_failed_uninstall_write_preserves_live_settings(settings_path, monkeypatch):
    install.configure_settings()
    before = settings_path.read_bytes()

    def fail_replace(*args):
        raise PermissionError("synthetic replace failure")

    monkeypatch.setattr(install.os, "replace", fail_replace)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings_path.read_bytes() == before
    assert list(settings_path.parent.glob("*.tmp")) == []
