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


LATER_GATEWAY = "https://later-gateway.example.invalid"
PRIOR_GATEWAY = "https://prior-gateway.example.invalid"
CUSTOM_PROXY = "https://proxy.example.invalid:9443"
ROUTE = "Un-route Claude Code settings.json [active → un-route]"
KEPT = "ANTHROPIC_BASE_URL stays: TokenPak did not set its current value"
# Where install and integrate record the Anthropic URL they wrote.
RECORD = "TOKENPAK_INSTALLED_BASE_URL"


def _route(router, proxy_url):
    if router == "install":
        install.configure_settings(proxy_url=proxy_url)
    else:
        result = integrate._apply_claude_code(proxy_url)
        assert result.ok, result.error


def _plan_then_uninstall(settings_path, capsys):
    """Return the dry-run and real settings steps, checking the dry run wrote nothing."""
    before = settings_path.read_bytes()
    assert uninstall.run_uninstall(soft=True, dry_run=True, output_json=True) == 0
    plan = json.loads(capsys.readouterr().out)["operations"][0]
    assert settings_path.read_bytes() == before
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    step = json.loads(capsys.readouterr().out)["operations"][0]
    assert step["op"] == plan["op"]
    return plan, step


def _assert_reported(plan, step, settings_path, kept):
    assert plan["op"] == ROUTE
    assert step["outcome"] == "done"
    done = f"removed TokenPak routing ({settings_path})"
    if kept:
        assert plan["detail"] == KEPT
        assert step["detail"] == f"{done}; {KEPT}"
    else:
        assert plan["detail"] == ""
        assert step["detail"] == done


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("prior", [None, PRIOR_GATEWAY])
@pytest.mark.parametrize("proxy_url", [install.PROXY_URL, CUSTOM_PROXY])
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


@pytest.mark.parametrize("backup_name", [None, "settings.json.bak", "settings.json.bak.1"])
@pytest.mark.parametrize("url", ["http://127.0.0.1:8766", "http://localhost:8766", CUSTOM_PROXY])
def test_soft_uninstall_settings_routed_before_the_record(settings_path, url, backup_name, capsys):
    if backup_name is not None:
        settings_path.with_name(backup_name).write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY}})
        )
    # What install and integrate wrote before they recorded their endpoint.
    install._atomic_write_settings({"env": {"ANTHROPIC_BASE_URL": url, "TOKENPAK_PROFILE": "safe"}})

    plan, step = _plan_then_uninstall(settings_path, capsys)
    if url == CUSTOM_PROXY:
        # A custom proxy URL and the user's own gateway look the same here: keep it.
        expected = {"ANTHROPIC_BASE_URL": url}
    else:
        expected = {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY} if backup_name else {}
    assert install._load_settings_for_update() == {"env": expected}
    _assert_reported(plan, step, settings_path, kept=url == CUSTOM_PROXY)


@pytest.mark.parametrize("record_first_route", [False, True])
def test_soft_uninstall_walks_back_by_recorded_endpoints(settings_path, record_first_route):
    install._atomic_write_settings({"env": {"ANTHROPIC_BASE_URL": PRIOR_GATEWAY}})
    install.configure_settings(proxy_url=CUSTOM_PROXY)
    live = install._load_settings_for_update()
    if record_first_route:
        # A gateway set between two routings is the user's and comes back.
        live["env"]["ANTHROPIC_BASE_URL"] = LATER_GATEWAY
        expected = LATER_GATEWAY
    else:
        # An install from before the record: the later record vouches for its URL.
        live["env"].pop(RECORD, None)
        expected = PRIOR_GATEWAY
    install._atomic_write_settings(live)
    install.configure_settings(proxy_url=CUSTOM_PROXY)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert install._load_settings_for_update() == {"env": {"ANTHROPIC_BASE_URL": expected}}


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
