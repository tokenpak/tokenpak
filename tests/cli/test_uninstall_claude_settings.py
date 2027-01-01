# SPDX-License-Identifier: Apache-2.0
"""Regression tests for uninstalling Claude Code routing in a fake home."""

import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from tokenpak.cli.commands import doctor, install, integrate, permissions, setup, uninstall

DEFAULT_PROXY = "http://127.0.0.1:8766"


def seed_legacy_claude_route(router, url):
    """Create the before/after data that older installs left over a user gateway.

    New installers refuse this transition. The old snapshots still need to
    uninstall correctly, including when their recorded route was malformed.
    """
    data = install._load_settings_for_update()
    install._backup_settings(record_missing=True)
    env = data.setdefault("env", {})
    env["ANTHROPIC_BASE_URL"] = url
    if router != "setup":
        env["TOKENPAK_PROFILE"] = "balanced" if router == "install" else "aggressive"
        env["TOKENPAK_INSTALLED_BASE_URL"] = url
    elif url in {DEFAULT_PROXY, "http://localhost:8766"} or not setup._is_http_url(url):
        env.pop("TOKENPAK_INSTALLED_BASE_URL", None)
    else:
        env["TOKENPAK_INSTALLED_BASE_URL"] = url
    install._atomic_write_settings(data)


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(doctor, "CANONICAL_PROXY_URL", DEFAULT_PROXY)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "test"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "test"))
    # It would ask the default port of this computer, where a real proxy can run.
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "test"))
    path = install._settings_path()
    path.parent.mkdir()
    return path


def _apply_tier(tier):
    args = Namespace(
        proxy_url=DEFAULT_PROXY,
        apply=True,
        revert=False,
        client="claude-code",
        all=False,
        tier=tier,
        yes=True,
    )
    assert integrate.run_integrate(args) == 0


@pytest.mark.parametrize("tier", ["strict", "standard", "auto"])
@pytest.mark.parametrize("prior", [None, "plan"])
def test_soft_uninstall_restores_only_installed_mode(settings_path, prior, tier):
    original = {"env": {"KEEP": "yes"}}
    if prior:
        original["permissions"] = {"defaultMode": prior}
    install._atomic_write_settings(original)
    _apply_tier(tier)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == original


def test_soft_uninstall_preserves_new_rules_and_removes_only_mode(settings_path):
    _apply_tier("standard")
    live = install._load_settings_for_update()
    live["permissions"]["deny"] = ["WebFetch"]
    install._atomic_write_settings(live)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == {"deny": ["WebFetch"]}


@pytest.mark.parametrize("newer", ["default", "plan", None])
def test_soft_uninstall_preserves_user_mode_change(settings_path, newer):
    install._atomic_write_settings({"permissions": {"defaultMode": "custom"}})
    _apply_tier("standard")
    live = install._load_settings_for_update()
    live["permissions"] = {"defaultMode": newer} if newer else {}
    install._atomic_write_settings(live)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == live["permissions"]


def test_repeated_apply_restores_pre_install_mode(settings_path):
    install._atomic_write_settings({"permissions": {"defaultMode": "plan"}})
    _apply_tier("strict")
    _apply_tier("standard")
    _apply_tier("standard")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == {"defaultMode": "plan"}
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == {"defaultMode": "plan"}


def test_new_explicit_choice_after_apply_belongs_to_user(settings_path):
    _apply_tier("strict")
    assert permissions.apply_claude_tier("strict").ok
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == {"defaultMode": "default"}


def test_later_tier_starts_over_after_user_change(settings_path):
    _apply_tier("standard")
    current = install._load_settings_for_update()
    current["permissions"]["defaultMode"] = "plan"
    install._atomic_write_settings(current)
    _apply_tier("strict")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update()["permissions"] == {"defaultMode": "plan"}


@pytest.mark.parametrize("damage", ["unreadable", "unavailable"])
def test_unreadable_mode_backup_does_not_guess(settings_path, damage):
    install._atomic_write_settings({"permissions": {"defaultMode": "plan"}})
    _apply_tier("auto")
    backup = install._latest_settings_backup()
    recoverable = backup.read_bytes()
    if damage == "unreadable":
        backup.write_bytes(b"{")
    else:
        backup.unlink()
    before = settings_path.read_bytes()
    assert damage in uninstall._routing_status()[1]
    assert settings_path.read_bytes() == before
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings_path.read_bytes() == before
    live = install._load_settings_for_update()
    assert live["permissions"] == {"defaultMode": "bypassPermissions"}
    assert install._INSTALLED_MODE_KEY in live["env"]
    assert live["env"]["ANTHROPIC_BASE_URL"] == DEFAULT_PROXY
    backup.write_bytes(recoverable)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = install._load_settings_for_update()
    assert restored["permissions"] == {"defaultMode": "plan"}
    assert "ANTHROPIC_BASE_URL" not in restored.get("env", {})
    assert install._INSTALLED_MODE_KEY not in restored.get("env", {})


def test_hard_uninstall_keeps_recovery_command_on_missing_backup(
    settings_path, capsys, monkeypatch
):
    install._atomic_write_settings({"permissions": {"defaultMode": "plan"}})
    _apply_tier("strict")
    install._latest_settings_backup().unlink()
    monkeypatch.setattr(
        uninstall, "_remove_package", lambda *_: pytest.fail("removed recovery command")
    )
    capsys.readouterr()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    receipt = json.loads(capsys.readouterr().out)
    package = next(op for op in receipt["operations"] if op["phase"] == "package")
    assert package["outcome"] == "skip"
    assert "retry" in package["detail"]
    assert install._INSTALLED_MODE_KEY in install._load_settings_for_update()["env"]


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
    seed_legacy_claude_route("install", "http://localhost:9000")
    first_backup = install._latest_settings_backup()
    if backup_kind == "legacy":
        first_backup.rename(settings_path.with_suffix(".json.bak"))
    install.configure_settings(proxy_url="http://localhost:9001")
    newest = install._latest_settings_backup()
    assert json.loads(newest.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == "http://localhost:9000"
    if backup_kind == "legacy":
        # A broken pre-stamp snapshot must not hide an earlier usable legacy backup.
        invalid = newest.with_name(f"{settings_path.name}.bak.{int(newest.suffix[1:]) - 1}")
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


def test_soft_uninstall_after_two_installs_later_corrupt_backup_fails_closed(
    settings_path, monkeypatch, capsys
):
    """A corrupt backup one tick AFTER newest on legacy soft uninstall must fail closed."""
    original = {
        "env": {
            "ANTHROPIC_BASE_URL": "https://anthropic.example",
            "OPENAI_BASE_URL": "https://openai.example",
            "USER_SETTING": "before",
        },
        "theme": "dark",
    }
    install._atomic_write_settings(original)
    seed_legacy_claude_route("install", "http://localhost:9000")
    first_backup = install._latest_settings_backup()
    first_backup.rename(settings_path.with_suffix(".json.bak"))
    install.configure_settings(proxy_url="http://localhost:9001")
    newest = install._latest_settings_backup()
    assert json.loads(newest.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == "http://localhost:9000"

    # Place a corrupt backup one tick AFTER the newest pinned backup (inside the active interval).
    later_corrupt = newest.with_name(f"{settings_path.name}.bak.{int(newest.suffix[1:]) + 1}")
    later_corrupt.write_bytes(b"{")
    before_settings = settings_path.read_bytes()
    backups = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}

    stop_calls: list[str] = []
    codex_calls: list[str] = []
    monkeypatch.setattr(
        uninstall,
        "_stop_proxy",
        lambda: (stop_calls.append("stop"), ("done", "stopped"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_teardown_codex",
        lambda: (codex_calls.append("codex"), ("done", "removed"))[1],
    )

    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["operations"][0]["outcome"] == "fail"
    assert settings_path.read_bytes() == before_settings
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == backups
    assert stop_calls == []
    assert codex_calls == []
    assert list(settings_path.parent.glob("*.tmp")) == []


CUSTOM_GATEWAY = "https://gateway.example.invalid"


@pytest.mark.parametrize("backup_kind", ["timestamped", "legacy"])
@pytest.mark.parametrize("router", ["install", "setup"])
def test_soft_uninstall_restores_gateway_from_mixed_backup(
    settings_path, monkeypatch, backup_kind, router, capsys
):
    # Older pre-stamp setup with an OpenAI key routed both providers with no backup.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    seed_legacy_claude_route("setup", DEFAULT_PROXY)
    mixed = install._load_settings_for_update()
    mixed["env"]["OPENAI_BASE_URL"] = setup.OPENAI_PROXY_URL
    mixed["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = setup.OPENAI_PROXY_URL
    install._atomic_write_settings(mixed)
    assert list(settings_path.parent.glob("settings.json.bak*")) == []
    # The user then points Claude Code at their own gateway and routes again.
    mixed = install._load_settings_for_update()
    mixed["env"].update(ANTHROPIC_BASE_URL=CUSTOM_GATEWAY, USER_SETTING="before")
    install._atomic_write_settings(mixed)
    seed_legacy_claude_route(
        router, "http://localhost:9000" if router == "install" else DEFAULT_PROXY
    )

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
        "env": {
            "ANTHROPIC_BASE_URL": CUSTOM_GATEWAY,
            "OPENAI_BASE_URL": "http://127.0.0.1:8767",
            install._INSTALLED_OPENAI_BASE_URL_KEY: "http://127.0.0.1:8767",
        }
    }
    install._atomic_write_settings(mixed)
    seed_legacy_claude_route("install", DEFAULT_PROXY)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    # The newest snapshot that does not route a key decides that key alone.
    expected = {"ANTHROPIC_BASE_URL": CUSTOM_GATEWAY}
    if not cycle_boundary:
        expected["OPENAI_BASE_URL"] = older["env"]["OPENAI_BASE_URL"]
    assert install._load_settings_for_update() == {"env": expected}


def test_soft_uninstall_without_backup(settings_path, monkeypatch):
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=DEFAULT_PROXY)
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

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    if router == "setup":
        setup.configure_claude_code(proxy_url=DEFAULT_PROXY)
    elif router == "integrate":
        result = integrate._apply_claude_code("http://localhost:9000")
        assert result.ok, result.error
    else:
        install.configure_settings(proxy_url="http://localhost:9000")
    boundary = install._latest_settings_backup()
    if repeat_install and router == "setup":
        # Older setup wrote no ownership record for the default endpoint.
        before = settings_path.read_bytes()
        with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL"):
            install.configure_settings(proxy_url="http://localhost:9001")
        assert settings_path.read_bytes() == before
        assert install._latest_settings_backup() == boundary
        seed_legacy_claude_route("install", "http://localhost:9001")
    elif repeat_install:
        install.configure_settings(proxy_url="http://localhost:9001")

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://process-gateway.invalid")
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
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if router == "setup":
        setup.configure_claude_code(proxy_url=DEFAULT_PROXY)
    else:
        assert integrate._apply_claude_code("http://localhost:9000").ok

    # The user replaces the managed routing settings with their own gateway.
    install._atomic_write_settings(older)
    seed_legacy_claude_route("install", "http://localhost:9001")

    monkeypatch.setenv("ANTHROPIC_BASE_URL", CUSTOM_GATEWAY)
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
            setup.configure_claude_code(proxy_url=DEFAULT_PROXY)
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
    seed_legacy_claude_route("install", "http://localhost:9001")
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == current
    assert old_backup.read_bytes() == original


def test_failed_uninstall_write_preserves_live_settings(settings_path, monkeypatch):
    install.configure_settings(proxy_url=DEFAULT_PROXY)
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
        install.configure_settings(proxy_url=DEFAULT_PROXY)
    elif settings is not None:
        install._atomic_write_settings(settings)
    before = settings_path.read_bytes() if settings_path.exists() else None

    assert uninstall.run_uninstall(soft=True, dry_run=True, output_json=True) == 0
    step = json.loads(capsys.readouterr().out)["operations"][0]
    assert step == {
        "phase": "soft",
        "op": f"Un-route Claude Code settings.json [{note}]",
        "outcome": "skip",
        "detail": KEPT if isinstance(settings, dict) else "",
    }
    assert (settings_path.read_bytes() if settings_path.exists() else None) == before


LATER_GATEWAY = "https://later-gateway.example.invalid"
PRIOR_GATEWAY = "https://prior-gateway.example.invalid"
CUSTOM_PROXY = "https://proxy.example.invalid:9443"
ROUTE = "Un-route Claude Code settings.json [active → un-route]"
KEPT = "ANTHROPIC_BASE_URL stays: TokenPak has no record of setting its current value"
SAME = "ANTHROPIC_BASE_URL stays: an earlier settings backup has the same value"
KEPT_RECORD = (
    "TOKENPAK_INSTALLED_BASE_URL is kept so that a later uninstall also keeps ANTHROPIC_BASE_URL"
)
# Where routing commands record the Anthropic URL they wrote.
RECORD = "TOKENPAK_INSTALLED_BASE_URL"
MISSING = object()


@pytest.mark.parametrize("extra", ['"theme": "dark", "theme": "light"', '"limit": 1e999'])
def test_the_removal_stops_if_a_value_would_get_lost(settings_path, extra, capsys):
    """Of two equal keys, a program that writes the file again keeps only the last one."""
    install.configure_settings(proxy_url=DEFAULT_PROXY)
    text = settings_path.read_text(encoding="utf-8").rstrip()
    settings_path.write_text(text.removesuffix("}") + ", " + extra + "}", encoding="utf-8")
    content = settings_path.read_bytes()
    for options in ({"dry_run": True}, {}, {"hard": True}):
        hard = options.get("hard", False)
        uninstall.run_uninstall(**options, soft=not hard, yes=hard, output_json=True)
        step = json.loads(capsys.readouterr().out)["operations"][0]
        assert "still has the TokenPak settings" in step["detail"]
        assert step["outcome"] == ("skip" if "dry_run" in options else "fail")
        assert settings_path.read_bytes() == content
    # Without a setting of TokenPak, nothing has to be written.
    settings_path.write_text("{" + extra + "}", encoding="utf-8")
    assert _uninstall(capsys)["outcome"] == "noop"


def _route(router, proxy_url):
    env = install._load_settings_for_update().get("env", {})
    if "ANTHROPIC_BASE_URL" in env and env["ANTHROPIC_BASE_URL"] != env.get(RECORD):
        seed_legacy_claude_route(router, proxy_url)
        return
    if router == "install":
        install.configure_settings(proxy_url=proxy_url)
    else:
        result = integrate._apply_claude_code(proxy_url)
        assert result.ok, result.error


def _uninstall(capsys, *, hard=False, dry_run=False):
    """Run one uninstall and return its settings step."""
    code = uninstall.run_uninstall(
        soft=not hard, hard=hard, yes=hard, dry_run=dry_run, output_json=True
    )
    assert code == 0
    return json.loads(capsys.readouterr().out)["operations"][0]


def _plan_then_uninstall(settings_path, capsys, *, hard=False):
    """Return the dry-run and real settings steps, checking the dry run wrote nothing."""
    before = settings_path.read_bytes()
    snapshots = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}
    plan = _uninstall(capsys, hard=hard, dry_run=True)
    assert settings_path.read_bytes() == before
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == snapshots
    step = _uninstall(capsys, hard=hard)
    assert step["op"] == plan["op"]
    return plan, step


def _assert_reported(plan, step, settings_path, kept, note=KEPT):
    assert plan["op"] == ROUTE
    assert step["outcome"] == "done"
    done = f"removed TokenPak routing ({settings_path})"
    if kept:
        assert plan["detail"] == note
        assert step["detail"] == f"{done}; {note}"
    else:
        assert plan["detail"] == ""
        assert step["detail"] == done


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("prior", [None, PRIOR_GATEWAY])
@pytest.mark.parametrize("proxy_url", [DEFAULT_PROXY, CUSTOM_PROXY])
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_soft_uninstall_keeps_gateway_set_after_routing(
    settings_path, router, proxy_url, prior, edited, capsys
):
    expected = {}
    if prior is not None:
        expected = {"ANTHROPIC_BASE_URL": prior, "ANTHROPIC_AUTH_TOKEN": "dummy-token"}
        install._atomic_write_settings({"env": dict(expected)})
    _route(router, proxy_url)
    if edited:
        # The user points Claude Code at their own gateway after routing.
        live = install._load_settings_for_update()
        live["env"]["ANTHROPIC_BASE_URL"] = LATER_GATEWAY
        install._atomic_write_settings(live)
        expected["ANTHROPIC_BASE_URL"] = LATER_GATEWAY

    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert install._load_settings_for_update() == {"env": expected}
    _assert_reported(plan, step, settings_path, kept=edited)
    after = settings_path.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "noop"
    assert settings_path.read_bytes() == after


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(MISSING, id="no-record"),
        pytest.param(None, id="null-record"),
        pytest.param(8766, id="number-record"),
        pytest.param({"url": DEFAULT_PROXY}, id="object-record"),
    ],
)
@pytest.mark.parametrize("backup_name", [None, "settings.json.bak", "settings.json.bak.1"])
@pytest.mark.parametrize("url", ["http://127.0.0.1:8766", "http://localhost:8766", CUSTOM_PROXY])
def test_soft_uninstall_settings_routed_before_the_record(
    settings_path, url, backup_name, record, capsys
):
    if backup_name is not None:
        settings_path.with_name(backup_name).write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY}})
        )
    # What install and integrate wrote before they recorded their endpoint, or
    # the same with a record that is not a string.
    env = {"ANTHROPIC_BASE_URL": url, "TOKENPAK_PROFILE": "safe"}
    if record is not MISSING:
        env[RECORD] = record
    install._atomic_write_settings({"env": env})

    plan, step = _plan_then_uninstall(settings_path, capsys)
    if url == CUSTOM_PROXY:
        # A custom proxy URL and the user's own gateway look the same here: keep it.
        expected = {"ANTHROPIC_BASE_URL": url}
    else:
        expected = {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY} if backup_name else {}
    assert install._load_settings_for_update() == {"env": expected}
    _assert_reported(plan, step, settings_path, kept=url == CUSTOM_PROXY)


@pytest.mark.parametrize("record_first_route", [False, True])
def test_soft_uninstall_walks_back_by_recorded_endpoints(settings_path, record_first_route, capsys):
    install._atomic_write_settings({"env": {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY}})
    seed_legacy_claude_route("install", CUSTOM_PROXY)
    live = install._load_settings_for_update()
    if record_first_route:
        # A gateway set between two routings is the user's and comes back.
        live["env"]["ANTHROPIC_BASE_URL"] = LATER_GATEWAY
        expected = LATER_GATEWAY
    else:
        # An install from before the record. The newer record belongs to the
        # newer install only: the older snapshot does not show that TokenPak
        # set its custom URL, so that value comes back.
        live["env"].pop(RECORD, None)
        expected = CUSTOM_PROXY
    install._atomic_write_settings(live)
    seed_legacy_claude_route("install", CUSTOM_PROXY)

    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": expected}}
    # The value restored from the older snapshot is the live one: say why it stays.
    _assert_reported(plan, step, settings_path, kept=not record_first_route, note=SAME)


@pytest.mark.parametrize("value", [None, 8766, ["http://127.0.0.1:8766"], {"url": CUSTOM_PROXY}])
def test_soft_uninstall_keeps_malformed_endpoint(settings_path, value, capsys):
    install._atomic_write_settings(
        {
            "env": {
                "ANTHROPIC_BASE_URL": value,
                RECORD: value,
                "TOKENPAK_PROFILE": "balanced",
            }
        }
    )

    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": value}}
    _assert_reported(plan, step, settings_path, kept=True)


OTHER_PROXY = "https://other-proxy.example.invalid:9443"
# What TOKENPAK_PROXY_URL holds for the process that runs uninstall.
PROCESS_PROXY = "https://process-proxy.example.invalid"
LOOPBACK_URLS = ("http://127.0.0.1:8766", "http://localhost:8766")
PRIOR = {"ANTHROPIC_AUTH_TOKEN": "dummy-token"}


@pytest.fixture
def process_proxy(monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", PROCESS_PROXY)
    monkeypatch.setattr(install, "PROXY_URL", PROCESS_PROXY)
    monkeypatch.setattr(setup, "PROXY_URL", PROCESS_PROXY)


def _set_endpoint(url):
    live = install._load_settings_for_update()
    live["env"]["ANTHROPIC_BASE_URL"] = url
    install._atomic_write_settings(live)


def _repeat_uninstall(capsys):
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    return json.loads(capsys.readouterr().out)["operations"][0]["outcome"]


@pytest.mark.parametrize("edit", [CUSTOM_PROXY, *LOOPBACK_URLS, PROCESS_PROXY])
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_soft_uninstall_live_record_outranks_other_matches(
    settings_path, process_proxy, router, edit, capsys
):
    install._atomic_write_settings({"env": dict(PRIOR)})
    _route(router, CUSTOM_PROXY)
    _route(router, OTHER_PROXY)
    # The live record names OTHER_PROXY. The user then points Claude Code at the
    # first proxy, at a conventional loopback URL, or at the URL this process
    # is configured with. None of those shows that TokenPak set the value.
    _set_endpoint(edit)
    backups = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}

    plan, step = _plan_then_uninstall(settings_path, capsys)
    kept = {"env": {**PRIOR, "ANTHROPIC_BASE_URL": edit}}
    note = KEPT
    if edit in LOOPBACK_URLS:
        # Without its record this URL looks like a route that setup wrote, so
        # the record stays to keep the edit through a repeat uninstall.
        kept["env"][RECORD] = OTHER_PROXY
        note = f"{KEPT}; {KEPT_RECORD}"
    assert install._load_settings_for_update() == kept
    _assert_reported(plan, step, settings_path, kept=True, note=note)

    after = settings_path.read_bytes()
    assert _repeat_uninstall(capsys) == "noop"
    assert settings_path.read_bytes() == after
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == backups


@pytest.mark.parametrize(
    "history", ["unrecorded-snapshot", "snapshot-records-other-url", "stale-record-elsewhere"]
)
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_soft_uninstall_judges_each_snapshot_by_its_own_record(
    settings_path, router, history, capsys
):
    if history == "unrecorded-snapshot":
        # The user's gateway, from before any routing, is the URL TokenPak installs.
        install._atomic_write_settings({"env": {**PRIOR, "ANTHROPIC_BASE_URL": CUSTOM_GATEWAY}})
        seed_legacy_claude_route(router, CUSTOM_GATEWAY)
    elif history == "snapshot-records-other-url":
        install._atomic_write_settings({"env": dict(PRIOR)})
        seed_legacy_claude_route(router, CUSTOM_PROXY)
        _set_endpoint(CUSTOM_GATEWAY)
        seed_legacy_claude_route(router, CUSTOM_GATEWAY)
    else:
        # Each snapshot records a different URL. The user's gateway, set between
        # two routings, matches the record of an older, unrelated snapshot.
        install._atomic_write_settings({"env": dict(PRIOR)})
        seed_legacy_claude_route(router, CUSTOM_GATEWAY)
        seed_legacy_claude_route(router, CUSTOM_PROXY)
        _set_endpoint(CUSTOM_GATEWAY)
        seed_legacy_claude_route(router, OTHER_PROXY)

    plan, step = _plan_then_uninstall(settings_path, capsys)
    restored = {"env": {**PRIOR, "ANTHROPIC_BASE_URL": CUSTOM_GATEWAY}}
    assert install._load_settings_for_update() == restored
    # The value stays when the snapshot it comes from has the live one.
    same = history != "stale-record-elsewhere"
    _assert_reported(plan, step, settings_path, kept=same, note=SAME)
    assert _repeat_uninstall(capsys) == "noop"
    assert install._load_settings_for_update() == restored


@pytest.mark.parametrize("profile", [None, "balanced"])
def test_soft_uninstall_process_proxy_url_is_not_ownership(
    settings_path, process_proxy, profile, capsys
):
    env = {"ANTHROPIC_BASE_URL": PROCESS_PROXY}
    if profile is not None:
        env["TOKENPAK_PROFILE"] = profile
    install._atomic_write_settings({"env": env})

    if profile is None:
        before = settings_path.read_bytes()
        plan, step = _plan_then_uninstall(settings_path, capsys)
        assert plan["detail"] == KEPT
        assert step["outcome"] == "noop"
        assert KEPT in step["detail"]
        assert settings_path.read_bytes() == before
        return
    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": PROCESS_PROXY}}
    _assert_reported(plan, step, settings_path, kept=True)
    assert _repeat_uninstall(capsys) == "noop"


@pytest.fixture
def no_pip(monkeypatch):
    monkeypatch.setattr(uninstall, "_remove_package", lambda *_: None)


@pytest.mark.parametrize(
    ("first", "second"), [("soft", "soft"), ("soft", "hard"), ("hard", "soft")]
)
@pytest.mark.parametrize("prior", [None, PRIOR_GATEWAY])
@pytest.mark.parametrize("edit", LOOPBACK_URLS)
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_repeat_uninstall_keeps_loopback_edit(
    settings_path, no_pip, router, edit, prior, first, second, capsys
):
    expected = {}
    if prior is not None:
        # The backup taken by routing holds this gateway.
        expected = {**PRIOR, "ANTHROPIC_BASE_URL": prior}
        install._atomic_write_settings({"env": dict(expected)})
    _route(router, CUSTOM_PROXY)
    _set_endpoint(edit)
    backups = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}

    plan, step = _plan_then_uninstall(settings_path, capsys, hard=first == "hard")
    kept = {"env": {**expected, "ANTHROPIC_BASE_URL": edit, RECORD: CUSTOM_PROXY}}
    assert install._load_settings_for_update() == kept
    _assert_reported(plan, step, settings_path, kept=True, note=f"{KEPT}; {KEPT_RECORD}")

    # Neither a soft nor a full uninstall may delete the edit or restore the
    # backed-up gateway over it later.
    after = settings_path.read_bytes()
    plan, step = _plan_then_uninstall(settings_path, capsys, hard=second == "hard")
    assert plan["op"] == "Un-route Claude Code settings.json [not routed (idempotent)]"
    assert plan["detail"] == ""
    assert step["outcome"] == "noop"
    assert settings_path.read_bytes() == after
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == backups


@pytest.mark.parametrize(
    "reroute", ["same-proxy", "other-proxy", "same-loopback", "other-loopback", "unrecorded"]
)
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_reinstall_after_kept_loopback_edit(settings_path, router, reroute, capsys):
    edit = "http://localhost:8766"
    install._atomic_write_settings({"env": dict(PRIOR)})
    _route(router, CUSTOM_PROXY)
    _set_endpoint(edit)
    _plan_then_uninstall(settings_path, capsys)
    kept = {"env": {**PRIOR, "ANTHROPIC_BASE_URL": edit, RECORD: CUSTOM_PROXY}}
    assert install._load_settings_for_update() == kept

    url = {
        "same-proxy": CUSTOM_PROXY,
        "other-proxy": OTHER_PROXY,
        "same-loopback": edit,
        "other-loopback": "http://127.0.0.1:8766",
        "unrecorded": "http://127.0.0.1:8766",
    }[reroute]
    _route(router, url)
    routed = install._load_settings_for_update()["env"]
    assert routed["ANTHROPIC_BASE_URL"] == routed[RECORD] == url
    assert routed["TOKENPAK_PROFILE"] in install.MODE_PROFILE_MAP.values()
    if reroute == "unrecorded":
        # A route from a version that did not write the record.
        del routed[RECORD]
        install._atomic_write_settings({"env": routed})

    plan, step = _plan_then_uninstall(settings_path, capsys)
    # The snapshot taken by the reinstall shows the edit is not TokenPak's.
    assert install._load_settings_for_update() == kept
    note = f"{SAME}; {KEPT_RECORD}" if url == edit else KEPT_RECORD
    _assert_reported(plan, step, settings_path, kept=True, note=note)
    assert _repeat_uninstall(capsys) == "noop"
    assert install._load_settings_for_update() == kept


@pytest.mark.parametrize("prior", [None, PRIOR_GATEWAY])
@pytest.mark.parametrize("url", LOOPBACK_URLS)
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_managed_loopback_route_still_uninstalls(settings_path, router, url, prior, capsys):
    expected = {}
    if prior is not None:
        expected = {**PRIOR, "ANTHROPIC_BASE_URL": prior}
        install._atomic_write_settings({"env": dict(expected)})

    for _cycle in range(2):
        # A later reinstall routes again and uninstalls the same way.
        _route(router, url)
        routed = install._load_settings_for_update()["env"]
        assert routed["ANTHROPIC_BASE_URL"] == routed[RECORD] == url
        plan, step = _plan_then_uninstall(settings_path, capsys)
        assert install._load_settings_for_update() == {"env": expected}
        _assert_reported(plan, step, settings_path, kept=False)
        assert _repeat_uninstall(capsys) == "noop"


@pytest.mark.parametrize(
    ("edited_host", "setup_host"), [("localhost", "127.0.0.1"), ("127.0.0.1", "localhost")]
)
@pytest.mark.parametrize("router", ["install", "integrate"])
def test_setup_after_kept_loopback_edit(
    settings_path, monkeypatch, router, edited_host, setup_host, capsys
):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    edited_url = f"http://{edited_host}:8766"
    setup_url = f"http://{setup_host}:8766"
    original = {"theme": "dark", "env": {**PRIOR, "ANTHROPIC_BASE_URL": PRIOR_GATEWAY}}
    install._atomic_write_settings(original)
    _route(router, CUSTOM_PROXY)
    _set_endpoint(edited_url)

    def backups():
        return {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}

    earlier = backups()
    assert _uninstall(capsys)["outcome"] == "done"
    kept = install._load_settings_for_update()
    assert kept["env"]["ANTHROPIC_BASE_URL"] == edited_url
    assert "TOKENPAK_PROFILE" not in kept["env"]
    assert backups() == earlier

    kept_bytes = settings_path.read_bytes()
    setup.configure_claude_code(proxy_url=edited_url)
    assert settings_path.read_bytes() == kept_bytes
    assert backups() == earlier

    with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL"):
        setup.configure_claude_code(proxy_url=setup_url)
    seed_legacy_claude_route("setup", setup_url)
    assert doctor._route_state() == ("active", setup_url)
    routed = settings_path.read_bytes()
    assert RECORD not in json.loads(routed)["env"]
    snapshots = backups()
    [snapshot] = snapshots.keys() - earlier.keys()
    assert snapshots == {**earlier, snapshot: kept_bytes}

    setup.configure_claude_code(proxy_url=setup_url)
    assert settings_path.read_bytes() == routed
    assert backups() == snapshots

    plan = _uninstall(capsys, dry_run=True)
    assert settings_path.read_bytes() == routed
    assert backups() == snapshots
    assert plan["op"] == ROUTE
    step = _uninstall(capsys)
    assert step["op"] == plan["op"]
    assert step["outcome"] == "done"
    assert install._load_settings_for_update() == kept
    assert kept == {
        **original,
        "env": {**original["env"], "ANTHROPIC_BASE_URL": edited_url, RECORD: CUSTOM_PROXY},
    }
    after = settings_path.read_bytes()
    assert _uninstall(capsys)["outcome"] == "noop"
    assert settings_path.read_bytes() == after
    assert backups() == snapshots
    assert list(settings_path.parent.glob("*.tmp")) == []


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.parametrize("edit", [None, LATER_GATEWAY, CUSTOM_PROXY.upper(), DEFAULT_PROXY])
def test_custom_setup_uninstall_roundtrip(settings_path, no_pip, capsys, edit, hard):
    original = {"env": {**PRIOR, "ANTHROPIC_BASE_URL": PRIOR_GATEWAY}, "theme": "dark"}
    install._atomic_write_settings(original)
    seed_legacy_claude_route("setup", CUSTOM_PROXY)
    routed = settings_path.read_bytes()
    setup.configure_claude_code(proxy_url=CUSTOM_PROXY)
    assert settings_path.read_bytes() == routed
    assert json.loads(routed)["env"][RECORD] == CUSTOM_PROXY
    assert len(list(settings_path.parent.glob("settings.json.bak.*"))) == 1

    if edit is not None:
        _set_endpoint(edit)
    plan, step = _plan_then_uninstall(settings_path, capsys, hard=hard)
    expected = original
    if edit is not None:
        env = {**PRIOR, "ANTHROPIC_BASE_URL": edit}
        if edit == DEFAULT_PROXY:
            env[RECORD] = CUSTOM_PROXY
        expected = {**original, "env": env}
    assert install._load_settings_for_update() == expected
    if edit == DEFAULT_PROXY:
        assert step["outcome"] == "noop"
    else:
        _assert_reported(plan, step, settings_path, kept=edit is not None)
    assert _repeat_uninstall(capsys) == "noop"
    assert install._load_settings_for_update() == expected


def test_setup_command_uses_process_proxy_override(settings_path, capsys, tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from types import SimpleNamespace; "
            "from tokenpak.cli.commands.setup import run_setup_cmd; "
            "run_setup_cmd(SimpleNamespace(claude_dir=sys.argv[1]))",
            str(settings_path.parent),
        ],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "TOKENPAK_PROXY_URL": CUSTOM_PROXY,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    saved = install._load_settings_for_update()
    assert saved["env"]["ANTHROPIC_BASE_URL"] == CUSTOM_PROXY
    assert saved["env"][RECORD] == CUSTOM_PROXY
    assert install._route_stamp(saved) is not None
    assert set(saved["env"]) == {
        "ANTHROPIC_BASE_URL",
        RECORD,
        install._INSTALLED_MODE_KEY,
    }
    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert install._load_settings_for_update() == {"env": {}}
    _assert_reported(plan, step, settings_path, kept=False)


def test_custom_setup_judges_each_backup_by_its_own_record(settings_path, capsys):
    original = {"env": {**PRIOR, "ANTHROPIC_BASE_URL": CUSTOM_PROXY}}
    install._atomic_write_settings(original)
    seed_legacy_claude_route("setup", LATER_GATEWAY)
    setup.configure_claude_code(proxy_url=PROCESS_PROXY)
    plan, step = _plan_then_uninstall(settings_path, capsys)
    _assert_reported(plan, step, settings_path, kept=False)
    assert install._load_settings_for_update() == original
    assert _repeat_uninstall(capsys) == "noop"


def test_setup_does_not_record_non_url_input(settings_path, capsys):
    setup.configure_claude_code(proxy_url=CUSTOM_PROXY)
    with pytest.raises(ValueError, match="HTTP"):
        setup.configure_claude_code(proxy_url="not-a-url")
    # Simulate an older pre-stamp setup that wrote a non-URL without a route marker.
    settings_path.unlink()
    seed_legacy_claude_route("setup", "not-a-url")
    before = settings_path.read_bytes()
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": "not-a-url"}}
    assert _repeat_uninstall(capsys) == "noop"
    assert settings_path.read_bytes() == before


@pytest.mark.parametrize("record", [MISSING, None, False, 0, -1, 0.5, [], {}, 10**400])
def test_unusable_record_keeps_legacy_custom_setup(settings_path, capsys, record):
    env = {"ANTHROPIC_BASE_URL": CUSTOM_PROXY}
    install._atomic_write_settings({"env": env})
    before = settings_path.read_bytes()
    setup.configure_claude_code(proxy_url=CUSTOM_PROXY)
    assert settings_path.read_bytes() == before
    assert not list(settings_path.parent.glob("settings.json.bak*"))
    if record is not MISSING:
        install._atomic_write_settings({"env": {**env, RECORD: record}})
    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert plan["detail"] == KEPT
    assert KEPT in step["detail"]
    assert step["outcome"] == ("noop" if record is MISSING else "done")
    assert install._load_settings_for_update() == {"env": env}


@pytest.mark.parametrize(
    "value",
    [
        "",
        "8766",
        "NaN",
        "Infinity",
        "not-a-url",
        "https://",
        "http://[",
        "http://x:bad",
        "http://two words.invalid",
        "http://x.invalid/a\tb",
        "http://x.invalid/a\x01b",
        "http://x.invalid/a\x7fb",
        "ftp://proxy.invalid",
        "https://route.invalid/a%zz",
        "https://route.invalid/?q=%0",
        "https://route.invalid/#%",
        "https://u%xx@route.invalid/",
        "https://route%.invalid/",
        r"https://bad\host.invalid/v1",
        "https://[::1]junk:9443",
        "https://[::gg]:9443",
        "https://[:::1]:9443",
        "https://[v1.]:9443",
        "https://[v1.%41]:9443",
        "https://[fe80::1%25eth0]:9443",
        "https://::1:9443",
        "https://a@b@route.invalid/",
        "https://user[info]@route.invalid/",
        "https://:9443/",
        "https://route.invalid:65536/",
        "https://route.invalid:100000/",
        "https://route.invalid:+9443/",
        "https://route.invalid:９４４３/",
        "https://route.invalid/<raw>",
        "https://route.invalid/?q=[raw]",
        "https://route.invalid/#one#two",
        "https://route.invalid/café",
        "https://route.invalid/\u212a",
    ],
)
@pytest.mark.parametrize("source", ["setup", "live", "backup"])
def test_malformed_url_record_cannot_claim_equal_value(settings_path, capsys, value, source):
    if source == "setup":
        with pytest.raises(ValueError, match="HTTP"):
            setup.configure_claude_code(proxy_url=value)
        assert not settings_path.exists()
        seed_legacy_claude_route("setup", value)
        assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": value}}
        assert _repeat_uninstall(capsys) == "noop"
        assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": value}}
        return
    env = {"ANTHROPIC_BASE_URL": value, RECORD: value}
    install._atomic_write_settings({"env": env})
    if source == "backup":
        seed_legacy_claude_route("setup", CUSTOM_PROXY)
    plan, step = _plan_then_uninstall(settings_path, capsys)
    assert step["outcome"] == "done"
    assert plan["detail"] == ("" if source == "backup" else KEPT)
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": value}}
    assert _repeat_uninstall(capsys) == "noop"


@pytest.mark.parametrize(
    "value",
    [
        "HtTpS://pr%6Fxy.invalid:/",
        "https://user%40site:pass%3A@[2001:db8::1]:65535/v1",
        "http://[::ffff:192.0.2.1]:00080/",
        "https://[vF.a:~!$:]/",
        "https://xn--bcher-kva.invalid:0//v1:@!$&'()*+,;=%5B?q=%3C/%ff?x#%23/?",
        "http://route.invalid/?#",
        " https://route.invalid:09443/a ",
    ],
)
def test_valid_custom_setup_url_with_uri_components(settings_path, capsys, value):
    if any(char in value for char in "@?#"):
        with pytest.raises(ValueError, match="HTTP"):
            setup.configure_claude_code(proxy_url=value)
        assert not settings_path.exists()
        seed_legacy_claude_route("setup", value)
        assert install._load_settings_for_update() == {
            "env": {"ANTHROPIC_BASE_URL": value, RECORD: value}
        }
    else:
        setup.configure_claude_code(proxy_url=value)
        saved = install._load_settings_for_update()
        assert saved["env"]["ANTHROPIC_BASE_URL"] == value
        assert saved["env"][RECORD] == value
        assert install._route_stamp(saved) is not None
        assert set(saved["env"]) == {
            "ANTHROPIC_BASE_URL",
            RECORD,
            install._INSTALLED_MODE_KEY,
        }
    plan, step = _plan_then_uninstall(settings_path, capsys)
    _assert_reported(plan, step, settings_path, kept=False)
    assert install._load_settings_for_update() == {"env": {}}


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(MISSING, id="absent"),
        pytest.param("not-a-url", id="unusable"),
        pytest.param(CUSTOM_PROXY, id="valid-mismatch"),
    ],
)
@pytest.mark.parametrize("source", ["live", "backup"])
@pytest.mark.parametrize(
    ("endpoint", "valid"),
    [
        pytest.param("http://local\thost:8766", False, id="tab-in-host"),
        pytest.param("http://127.0.0.1:87\n66", False, id="newline-in-port"),
        pytest.param("http://localhost:8766/\r/", False, id="carriage-return-in-path"),
        pytest.param("\x00http://localhost:8766", False, id="leading-nul"),
        pytest.param(DEFAULT_PROXY, True, id="canonical"),
        pytest.param(" HTTP://LOCALHOST:8766// ", True, id="supported-alias"),
    ],
)
def test_uninstall_validates_default_loopback_fallback(
    settings_path, capsys, endpoint, valid, source, record
):
    env = {"ANTHROPIC_BASE_URL": endpoint, "USER_SETTING": "keep"}
    if record is not MISSING:
        env[RECORD] = record
    install._atomic_write_settings({"env": env})
    if source == "backup":
        seed_legacy_claude_route("setup", CUSTOM_PROXY)
    snapshots = {path: path.read_bytes() for path in settings_path.parent.glob("*.bak.*")}

    plan, step = _plan_then_uninstall(settings_path, capsys)
    expected = {"USER_SETTING": "keep"}
    protected = valid and isinstance(record, str)
    if not valid or protected:
        expected["ANTHROPIC_BASE_URL"] = endpoint
    if protected:
        expected[RECORD] = record

    assert plan["outcome"] == "skip"
    expected_outcome = "done"
    if source == "live" and (protected or (not valid and record is MISSING)):
        expected_outcome = "noop"
    if protected:
        assert plan["detail"] == (KEPT_RECORD if source == "backup" else "")
        assert (KEPT_RECORD in step["detail"]) == (source == "backup")
    assert step["outcome"] == expected_outcome
    assert install._load_settings_for_update() == {"env": expected}
    assert _repeat_uninstall(capsys) == "noop"
    assert install._load_settings_for_update() == {"env": expected}
    assert {path: path.read_bytes() for path in settings_path.parent.glob("*.bak.*")} == snapshots


@pytest.mark.parametrize("router", ["install", "integrate"])
@pytest.mark.parametrize("edit", LOOPBACK_URLS)
@pytest.mark.parametrize("record", ["not-a-url", "https://route.invalid/a%zz"])
@pytest.mark.parametrize("history", ["live-without-gateway", "live-with-gateway", "snapshot"])
def test_soft_uninstall_preserves_default_edit_with_malformed_record(
    settings_path, capsys, router, edit, record, history
):
    initial = {"theme": "dark", "env": {"USER_SETTING": "keep"}}
    if history != "live-without-gateway":
        initial["env"]["ANTHROPIC_BASE_URL"] = PRIOR_GATEWAY
        initial["env"]["OPENAI_BASE_URL"] = LATER_GATEWAY
    install._atomic_write_settings(initial)
    seed_legacy_claude_route(router, record)
    assert install._load_settings_for_update()["env"][RECORD] == record
    _set_endpoint(edit)
    live = install._load_settings_for_update()
    live["env"]["OPENAI_BASE_URL"] = setup.OPENAI_PROXY_URL
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = setup.OPENAI_PROXY_URL
    install._atomic_write_settings(live)
    if history == "snapshot":
        _route(router, OTHER_PROXY)
        assert install._load_settings_for_update()["env"][RECORD] == OTHER_PROXY

    snapshots = {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")}
    plan, step = _plan_then_uninstall(settings_path, capsys)
    note = KEPT_RECORD if history == "snapshot" else f"{KEPT}; {KEPT_RECORD}"
    _assert_reported(plan, step, settings_path, kept=True, note=note)
    expected = {**initial, "env": {**initial["env"], "ANTHROPIC_BASE_URL": edit, RECORD: record}}
    assert install._load_settings_for_update() == expected
    after = settings_path.read_bytes()
    setup.configure_claude_code(proxy_url=edit)
    assert settings_path.read_bytes() == after
    assert _repeat_uninstall(capsys) == "noop"
    assert settings_path.read_bytes() == after
    assert {p: p.read_bytes() for p in settings_path.parent.glob("settings.json.bak*")} == snapshots


def test_a_stopped_uninstall_has_named_the_permission_that_stays(
    settings_path, monkeypatch, capsys
):
    """The settings are written and then the run is stopped. The next run cannot know it any more."""
    seed_legacy_claude_route("integrate", DEFAULT_PROXY)
    data = install._load_settings_for_update()
    data["permissions"] = {"defaultMode": "acceptEdits"}  # Without a record, as 1.38 wrote it.
    install._atomic_write_settings(data)
    write = install._atomic_write_settings

    def stopped(*args, **kwargs):
        write(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(install, "_atomic_write_settings", stopped)
        with pytest.raises(KeyboardInterrupt):
            uninstall.run_uninstall(soft=True, output_json=True)
    after = install._load_settings_for_update()
    assert "ANTHROPIC_BASE_URL" not in after["env"]
    assert after["permissions"] == {"defaultMode": "acceptEdits"}
    said = capsys.readouterr()
    assert install._UNKNOWN_MODE_NOTE in said.err and not said.out
    assert uninstall.run_uninstall(soft=True) == 0
    said = capsys.readouterr()
    assert install._UNKNOWN_MODE_NOTE not in said.out + said.err
    assert install._load_settings_for_update() == after


def test_an_uninstall_that_removes_the_permission_has_no_warning(settings_path, capsys):
    _apply_tier("auto")
    capsys.readouterr()
    assert uninstall.run_uninstall(soft=True) == 0
    said = capsys.readouterr()
    assert install._UNKNOWN_MODE_NOTE not in said.out + said.err
