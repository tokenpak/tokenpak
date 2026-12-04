# SPDX-License-Identifier: Apache-2.0
"""Regression tests for uninstalling Claude Code routing in a fake home."""

import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, integrate, setup, uninstall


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


CUSTOM_GATEWAY = "https://gateway.example.invalid"


@pytest.mark.parametrize("backup_kind", ["timestamped", "legacy"])
@pytest.mark.parametrize("router", ["install", "setup"])
def test_soft_uninstall_restores_gateway_from_mixed_backup(
    settings_path, monkeypatch, backup_kind, router, capsys
):
    # Setup with an OpenAI key routes both providers and, with no file yet, leaves no backup.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code()
    assert list(settings_path.parent.glob("settings.json.bak*")) == []
    # The user then points Claude Code at their own gateway and routes again.
    mixed = install._load_settings_for_update()
    mixed["env"].update(ANTHROPIC_BASE_URL=CUSTOM_GATEWAY, USER_SETTING="before")
    install._atomic_write_settings(mixed)
    if router == "install":
        install.configure_settings(proxy_url="http://localhost:9000")
    else:
        setup.configure_claude_code()

    [backup] = settings_path.parent.glob("settings.json.bak*")
    assert json.loads(backup.read_bytes()) == mixed
    assert mixed["env"]["OPENAI_BASE_URL"] == setup.OPENAI_PROXY_URL
    if backup_kind == "legacy":
        backup = backup.rename(settings_path.with_suffix(".json.bak"))
    backup_bytes = backup.read_bytes()
    live = install._load_settings_for_update()
    live["model"] = "example-model"
    live["env"]["USER_SETTING"] = "after"
    install._atomic_write_settings(live)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "done"
    assert install._load_settings_for_update() == {
        "env": {"ANTHROPIC_BASE_URL": CUSTOM_GATEWAY, "USER_SETTING": "after"},
        "model": "example-model",
    }
    assert backup.read_bytes() == backup_bytes
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "noop"


@pytest.mark.parametrize("cycle_boundary", [False, True])
def test_soft_uninstall_walks_each_route_back_on_its_own(settings_path, cycle_boundary):
    older = {
        "env": {
            "ANTHROPIC_BASE_URL": "https://older-gateway.invalid",
            "OPENAI_BASE_URL": "https://openai.example.invalid",
        }
    }
    settings_path.with_name("settings.json.bak.1").write_text(json.dumps(older))
    if cycle_boundary:
        # The snapshot an install records when it found no settings file.
        settings_path.with_name("settings.json.bak.2").write_bytes(b"{}")
    mixed = {
        "env": {"ANTHROPIC_BASE_URL": CUSTOM_GATEWAY, "OPENAI_BASE_URL": "http://127.0.0.1:8767"}
    }
    install._atomic_write_settings(mixed)
    install.configure_settings()

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    # The newest snapshot that does not route a key decides that key alone.
    expected = {"ANTHROPIC_BASE_URL": CUSTOM_GATEWAY}
    if not cycle_boundary:
        expected["OPENAI_BASE_URL"] = older["env"]["OPENAI_BASE_URL"]
    assert install._load_settings_for_update() == {"env": expected}


def test_soft_uninstall_without_backup(settings_path, monkeypatch):
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {}}


@pytest.mark.parametrize("backup_name", ["settings.json.bak", "settings.json.bak.1"])
@pytest.mark.parametrize("repeat_install", [False, True])
@pytest.mark.parametrize("router", ["install", "setup", "integrate"])
def test_soft_uninstall_after_routing_creates_settings(
    settings_path, monkeypatch, backup_name, repeat_install, router
):
    old_backup = settings_path.with_name(backup_name)
    original = b'{"env": {"ANTHROPIC_BASE_URL": "https://old-gateway.invalid"}}'
    old_backup.write_bytes(original)
    assert not settings_path.exists()

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://process-gateway.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    if router == "setup":
        setup.configure_claude_code()
    elif router == "integrate":
        result = integrate._apply_claude_code("http://localhost:9000")
        assert result.ok, result.error
    else:
        install.configure_settings(proxy_url="http://localhost:9000")
    boundary = install._latest_settings_backup()
    if repeat_install:
        install.configure_settings(proxy_url="http://localhost:9001")

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {}}
    assert old_backup.read_bytes() == original
    assert boundary.read_bytes() == b"{}"


@pytest.mark.parametrize("router", ["setup", "integrate"])
def test_soft_uninstall_restores_user_edit_matching_older_gateway(
    settings_path, monkeypatch, router
):
    older = {"env": {"ANTHROPIC_BASE_URL": CUSTOM_GATEWAY}}
    settings_path.with_suffix(".json.bak").write_text(json.dumps(older), encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", CUSTOM_GATEWAY)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if router == "setup":
        setup.configure_claude_code()
    else:
        assert integrate._apply_claude_code("http://localhost:9000").ok

    # The user replaces the managed routing settings with their own gateway.
    install._atomic_write_settings(older)
    install.configure_settings(proxy_url="http://localhost:9001")

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == older


@pytest.mark.parametrize("router", ["setup", "integrate"])
def test_failed_routing_creation_preserves_earlier_backup(settings_path, monkeypatch, router):
    older = settings_path.with_suffix(".json.bak")
    original = b'{"env":{"ANTHROPIC_BASE_URL":"https://old-gateway.invalid"}}'
    older.write_bytes(original)

    def fail_replace(*args):
        raise PermissionError("synthetic replace failure")

    monkeypatch.setattr(install.os, "replace", fail_replace)
    if router == "setup":
        with pytest.raises(PermissionError, match="synthetic replace failure"):
            setup.configure_claude_code()
    else:
        result = integrate._apply_claude_code("http://localhost:9000")
        assert not result.ok
        assert result.error == "synthetic replace failure"
        assert result.backup_path is None

    assert list(settings_path.parent.iterdir()) == [older]
    assert older.read_bytes() == original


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


@pytest.mark.parametrize("content", [b'{"env": {"ANTHROPIC_BASE_URL": "x",}', b"[]"])
def test_unreadable_settings_named_in_plan_and_preserved(settings_path, content, capsys):
    settings_path.write_bytes(content)

    assert uninstall.run_uninstall(soft=True, dry_run=True) == 0
    plan = capsys.readouterr().out
    assert "settings.json [unreadable → left unchanged]" in plan
    assert f"{settings_path} could not be parsed" in plan
    assert "not routed" not in plan

    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    step = json.loads(capsys.readouterr().out)["operations"][0]
    assert step["op"] == "Un-route Claude Code settings.json [unreadable → left unchanged]"
    assert step["outcome"] == "fail"
    assert step["detail"].startswith(f"{settings_path} could not be parsed")
    assert settings_path.read_bytes() == content
    assert sorted(p.name for p in settings_path.parent.iterdir()) == ["settings.json"]


@pytest.mark.parametrize(
    ("settings", "note"),
    [
        ("routed", "active → un-route"),
        ({"env": {"ANTHROPIC_BASE_URL": "https://anthropic.example"}}, "not routed (idempotent)"),
        (None, "not routed (idempotent)"),
    ],
)
def test_plan_note_for_readable_or_absent_settings(settings_path, settings, note, capsys):
    if settings == "routed":
        install.configure_settings()
    elif settings is not None:
        install._atomic_write_settings(settings)
    before = settings_path.read_bytes() if settings_path.exists() else None

    assert uninstall.run_uninstall(soft=True, dry_run=True, output_json=True) == 0
    step = json.loads(capsys.readouterr().out)["operations"][0]
    assert step == {
        "phase": "soft",
        "op": f"Un-route Claude Code settings.json [{note}]",
        "outcome": "skip",
        "detail": "",
    }
    assert (settings_path.read_bytes() if settings_path.exists() else None) == before
