# SPDX-License-Identifier: Apache-2.0
"""Tests for `tokenpak integrate <client> --apply --tier ...`.

Covers:
  - --tier writes the per-client mapping additively (backup first,
    unrelated keys untouched)
  - --apply leaves permissions alone unless the user chooses a tier
  - --tier auto prints a warning and requires explicit opt-in
  - --tier fleet prints a warning, requires explicit opt-in (--yes when
    non-interactive), sets launcher state, and never persists bypass
    values into client config
  - legacy callers whose namespace has no `tier` attribute keep the exact
    pre-tier behavior (no tier keys written)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import permissions as perms
from tokenpak.cli.commands.integrate import run_integrate

PROXY = "http://localhost:8766"


@pytest.fixture()
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    return tmp_path


def _args(**kwargs) -> argparse.Namespace:
    defaults = {
        "proxy_url": PROXY,
        "apply": True,
        "revert": False,
        "client": "claude-code",
        "all": False,
        "tier": None,
        "yes": False,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def _seed_claude(home: Path) -> Path:
    p = home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["mcp__example__*"], "deny": ["WebFetch"]},
                "env": {"KEEP": "yes"},
            }
        )
    )
    return p


def _seed_codex(home: Path) -> Path:
    p = home / ".codex" / "config.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('# keep this comment\nmodel = "gpt-5"\n\n[profiles.work]\nmodel = "o4"\n')
    return p


# ---------------------------------------------------------------------------
# Claude Code --apply --tier
# ---------------------------------------------------------------------------


def test_apply_tier_standard_claude(tmp_home, capsys):
    p = _seed_claude(tmp_home)
    original = p.read_bytes()
    rc = run_integrate(_args(tier="standard"))
    assert rc == 0
    data = json.loads(p.read_text())
    assert data["permissions"]["defaultMode"] == "acceptEdits"
    # All other keys untouched
    assert data["permissions"]["allow"] == ["mcp__example__*"]
    assert data["permissions"]["deny"] == ["WebFetch"]
    assert data["env"]["KEEP"] == "yes"
    # The timestamped backup holds the pre-apply state.
    (backup,) = p.parent.glob("settings.json.bak.*")
    assert backup.suffix[1:].isdigit()
    assert backup.read_bytes() == original
    bak = json.loads(backup.read_text())
    assert "defaultMode" not in bak.get("permissions", {})
    assert "ANTHROPIC_BASE_URL" not in bak.get("env", {})
    out = capsys.readouterr().out
    assert "tier: standard" in out


def test_apply_tier_auto_claude(tmp_home):
    p = _seed_claude(tmp_home)
    rc = run_integrate(_args(tier="auto", yes=True))
    assert rc == 0
    data = json.loads(p.read_text())
    assert data["permissions"]["defaultMode"] == "bypassPermissions"
    assert data["permissions"]["allow"] == ["mcp__example__*"]


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_the_tier_auto_needs_a_yes(tmp_home, capsys, client):
    """Without it, not even the settings that ``--apply`` writes for each tier are written."""
    files = {path: path.read_bytes() for path in (_seed_claude(tmp_home), _seed_codex(tmp_home))}
    assert run_integrate(_args(client=client, tier="auto")) == 1
    captured = capsys.readouterr()
    assert "integrate: the tier auto needs --yes" in captured.err
    assert f"[{client} / auto]" in captured.err and "✅" not in captured.out
    assert {path: path.read_bytes() for path in tmp_home.rglob("*") if path.is_file()} == files


@pytest.mark.parametrize("answer", ["\n", "", "n\n", "auto\n"])
def test_auto_from_the_list_is_also_a_question(tmp_home, monkeypatch, capsys, answer):
    files = {path: path.read_bytes() for path in (_seed_claude(tmp_home),)}
    answers = iter(["3\n", answer])
    monkeypatch.setattr("tokenpak.cli.commands.integrate._is_interactive", lambda: True)
    for name in ("CI", "TOKENPAK_NONINTERACTIVE", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.stdin.readline", lambda: next(answers))
    assert run_integrate(_args(tier=None)) == 1
    assert "nothing was changed" in capsys.readouterr().out
    assert {path: path.read_bytes() for path in tmp_home.rglob("*") if path.is_file()} == files


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("prior", [None, "plan"])
def test_apply_no_tier_preserves_mode(tmp_home, monkeypatch, terminal, prior):
    p = _seed_claude(tmp_home)
    original = json.loads(p.read_bytes())
    if prior:
        original["permissions"]["defaultMode"] = prior
        p.write_text(json.dumps(original))
    monkeypatch.setattr("tokenpak.cli.commands.integrate._is_interactive", lambda: terminal)
    for name in ("CI", "TOKENPAK_NONINTERACTIVE", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.stdin.readline", lambda: "\n" if terminal else pytest.fail("prompt"))
    assert run_integrate(_args(tier=None, yes=True)) == 0
    data = json.loads(p.read_text())
    assert data["permissions"] == original["permissions"]
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY
    assert perms.get_last_set_tier("claude-code") is None


def test_codex_without_tier_preserves_file(tmp_home, monkeypatch):
    p = _seed_codex(tmp_home)
    before = p.read_bytes()
    monkeypatch.setattr("tokenpak.cli.commands.integrate._is_interactive", lambda: False)
    assert run_integrate(_args(client="codex", tier=None)) == 0
    assert p.read_bytes() == before
    assert perms.get_last_set_tier("codex") is None


def test_interactive_tier_choice_applies_and_reverts(tmp_home, monkeypatch):
    p = _seed_claude(tmp_home)
    original = json.loads(p.read_bytes())
    monkeypatch.setattr("tokenpak.cli.commands.integrate._is_interactive", lambda: True)
    for name in ("CI", "TOKENPAK_NONINTERACTIVE", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.stdin.readline", lambda: "1\n")
    assert run_integrate(_args()) == 0
    assert json.loads(p.read_bytes())["permissions"]["defaultMode"] == "default"
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert json.loads(p.read_bytes()) == original


@pytest.mark.parametrize("remove", ["route", "env", "replace"])
def test_revert_never_restores_over_later_edits(tmp_home, remove):
    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="standard")) == 0
    current = json.loads(path.read_bytes())
    if remove == "route":
        del current["env"]["TOKENPAK_INSTALLED_BASE_URL"]
    elif remove == "env":
        del current["env"]
    else:
        current["env"] = {"USER": "new"}
    current["theme"] = "light"
    current["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(current))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    after = json.loads(path.read_bytes())
    assert after["theme"] == "light"
    assert after["permissions"] == current["permissions"]
    assert after.get("env", {}).get("USER") == current.get("env", {}).get("USER")


def test_mode_uses_its_own_marker_after_route_marker_removal(tmp_home):
    path = _seed_claude(tmp_home)
    previous = json.loads(path.read_bytes())["permissions"]
    assert run_integrate(_args(tier="strict")) == 0
    current = json.loads(path.read_bytes())
    del current["env"]["TOKENPAK_INSTALLED_BASE_URL"]
    current["env"]["USER"] = "new"
    path.write_text(json.dumps(current))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    after = json.loads(path.read_bytes())
    assert after["permissions"] == previous
    assert after["env"]["USER"] == "new"


@pytest.mark.parametrize("undo", ["revert", "uninstall"])
def test_legacy_permission_ownership_is_not_inferred(tmp_home, undo, capsys):
    from tokenpak.cli.commands import install, uninstall

    # Older integrated tiers and a later manual edit have the same on-disk shape.
    path = _seed_claude(tmp_home)
    original = json.loads(path.read_bytes())
    original["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(original))
    install._backup_settings()
    live = json.loads(path.read_bytes())
    live["env"].update(
        ANTHROPIC_BASE_URL=PROXY, TOKENPAK_INSTALLED_BASE_URL=PROXY, TOKENPAK_PROFILE="balanced"
    )
    live["permissions"]["defaultMode"] = "acceptEdits"
    path.write_text(json.dumps(live))
    if undo == "revert":
        assert run_integrate(_args(apply=False, revert=True)) == 0
        note = capsys.readouterr().out
    else:
        outcome, note = uninstall._unroute_settings()
        assert outcome == "done"
    assert "ownership" in note
    assert "defaultMode" in note
    assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == "acceptEdits"


@pytest.mark.parametrize("step", ["apply", "guided", "fleet", "preview", "uninstall", "revert"])
@pytest.mark.parametrize("reroute", [False, True])
def test_route_only_reapply_reports_legacy_permission_uncertainty(
    tmp_home, capsys, monkeypatch, step, reroute
):
    from tokenpak.cli.commands import install, integrate, uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    install._backup_settings()
    data["permissions"]["defaultMode"] = "acceptEdits"
    data["env"].update(
        ANTHROPIC_BASE_URL=PROXY, TOKENPAK_INSTALLED_BASE_URL=PROXY, TOKENPAK_PROFILE="balanced"
    )
    path.write_text(json.dumps(data))
    assert run_integrate(_args()) == 0
    capsys.readouterr()
    args = _args(proxy_url="http://localhost:9901" if reroute else PROXY)
    if step == "guided":
        args.apply = False
        monkeypatch.setattr(integrate, "_is_interactive", lambda: True)
        monkeypatch.setattr(integrate, "_is_no_tui", lambda: False)
        monkeypatch.setattr(integrate, "_tty_confirm", lambda prompt: True)
        monkeypatch.setattr(integrate._find("claude-code"), "detector", lambda: None)
    elif step == "fleet":
        args.tier, args.yes = "fleet", True
        monkeypatch.setattr(perms, "set_fleet_mode", lambda *args: None)
    assert run_integrate(args) == 0
    note = capsys.readouterr().out
    before = path.read_bytes()
    if step == "preview":
        note = uninstall._routing_status()[1]
        assert path.read_bytes() == before
    elif step == "uninstall":
        status, note = uninstall._unroute_settings()
        assert status == "done"
    elif step == "revert":
        assert run_integrate(_args(apply=False, revert=True)) == 0
        note = capsys.readouterr().out
    after = json.loads(path.read_bytes())
    assert after["permissions"] == data["permissions"]
    assert after["env"]["KEEP"] == "yes"
    assert install._mode_record(after) is None
    assert "permissions.defaultMode" in note and "ownership is unknown" in note
    assert "backup" in note


@pytest.mark.parametrize("choice", ["edit", "delete", "tier"])
def test_legacy_reapply_respects_a_later_choice(tmp_home, choice, capsys):
    from tokenpak.cli.commands import uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "acceptEdits"
    data["env"].update(ANTHROPIC_BASE_URL=PROXY, TOKENPAK_INSTALLED_BASE_URL=PROXY)
    path.write_text(json.dumps(data))
    assert run_integrate(_args()) == 0
    capsys.readouterr()
    if choice == "tier":
        assert run_integrate(_args(tier="strict")) == 0
        assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == "default"
        assert "ownership is unknown" not in capsys.readouterr().out
    else:
        live = json.loads(path.read_bytes())
        if choice == "delete":
            live["permissions"].pop("defaultMode")
        else:
            live["permissions"]["defaultMode"] = "plan"
        data["permissions"] = live["permissions"]
        path.write_text(json.dumps(live))
    status, note = uninstall._unroute_settings()
    assert status == "done" and "ownership is unknown" not in note
    assert json.loads(path.read_bytes())["permissions"] == data["permissions"]


@pytest.mark.parametrize("state", ["missing", "invalid", "cycle"])
@pytest.mark.timeout(5)
def test_unavailable_route_history_cannot_silently_clear_a_permission(tmp_home, state):
    from tokenpak.cli.commands import install, uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    assert run_integrate(_args()) == 0
    stamp = install._route_stamp(json.loads(path.read_bytes()))
    assert stamp and stamp != "0"
    linked = path.with_name(f"{path.name}.bak.{stamp}")
    if state == "missing":
        linked.unlink()
    elif state == "invalid":
        linked.write_text("{")
    else:
        linked.write_bytes(path.read_bytes())
    before = path.read_bytes()
    plan_note, plan_detail = uninstall._routing_status()
    assert plan_note == "routing recovery incomplete"
    assert linked.name in plan_detail
    assert path.read_bytes() == before
    status, note = uninstall._unroute_settings()
    assert status == "fail" and linked.name in note
    assert path.read_bytes() == before
    assert json.loads(path.read_bytes())["permissions"] == data["permissions"]


@pytest.mark.parametrize("backup", ["missing", "legacy"])
def test_bad_backup_cannot_trigger_a_tier_write(tmp_home, backup, monkeypatch):
    from tokenpak.cli.commands import install

    path = _seed_claude(tmp_home)
    original = path.read_bytes()
    bad = path.with_suffix(".json.bak") if backup == "legacy" else None
    monkeypatch.setattr(install, "_backup_settings", lambda *args, **kwargs: bad)
    assert run_integrate(_args(tier="standard")) == 1
    assert path.read_bytes() == original


def test_malformed_revert_backup_cannot_replace_live_settings(tmp_home):
    from tokenpak.cli.commands import install

    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="standard")) == 0
    before = path.read_bytes()
    install._latest_settings_backup().write_bytes(b"{")
    assert run_integrate(_args(apply=False, revert=True)) == 1
    assert path.read_bytes() == before


def test_legacy_namespace_without_tier_attr_writes_no_tier(tmp_home):
    """Callers predating the tier flag keep the exact pre-tier behavior."""
    p = _seed_claude(tmp_home)
    legacy = argparse.Namespace(
        proxy_url=PROXY,
        apply=True,
        revert=False,
        client="claude-code",
        all=False,
    )
    rc = run_integrate(legacy)
    assert rc == 0
    data = json.loads(p.read_text())
    assert "defaultMode" not in data["permissions"]


# ---------------------------------------------------------------------------
# Codex --apply --tier
# ---------------------------------------------------------------------------


def test_apply_tier_auto_codex(tmp_home, capsys):
    p = _seed_codex(tmp_home)
    rc = run_integrate(_args(client="codex", tier="auto", yes=True))
    assert rc == 0
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    text = p.read_text()
    cfg = tomllib.loads(text)
    assert cfg["approval_policy"] == "never"
    assert cfg["sandbox_mode"] == "workspace-write"
    # Unrelated keys + comments untouched
    assert cfg["model"] == "gpt-5"
    assert cfg["profiles"]["work"]["model"] == "o4"
    assert "# keep this comment" in text
    # Backup created before the write
    assert (tmp_home / ".codex" / "config.toml.bak").exists()
    out = capsys.readouterr().out
    assert "tier: auto" in out


def test_apply_tier_strict_codex(tmp_home):
    p = _seed_codex(tmp_home)
    rc = run_integrate(_args(client="codex", tier="strict"))
    assert rc == 0
    cfg = perms._read_codex_config()
    assert cfg["approval_policy"] == "on-request"
    assert cfg["sandbox_mode"] == "read-only"


# ---------------------------------------------------------------------------
# --tier fleet via integrate
# ---------------------------------------------------------------------------


def test_apply_tier_fleet_with_yes(tmp_home, capsys):
    """Fleet: warning printed, persistent tier left alone, launcher
    state enabled, and no bypass values persisted into client config."""
    claude_p = _seed_claude(tmp_home)
    rc = run_integrate(_args(tier="fleet", yes=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert "fleet mode" in out
    assert "enabled" in out
    # Launcher state set
    assert perms.fleet_mode_enabled() is True
    data = json.loads(claude_p.read_text())
    assert "defaultMode" not in data["permissions"]
    # Fleet never leaks bypass values into client config
    assert "bypassPermissions" not in claude_p.read_text()


def test_apply_tier_fleet_leaves_existing_tier_unchanged(tmp_home, capsys):
    claude_p = _seed_claude(tmp_home)
    assert perms.apply_claude_tier("auto").ok
    rc = run_integrate(_args(tier="fleet", yes=True))
    assert rc == 0
    data = json.loads(claude_p.read_text())
    assert data["permissions"]["defaultMode"] == "bypassPermissions"  # auto, unchanged
    assert perms.fleet_mode_enabled() is True
    assert "unchanged" in capsys.readouterr().out


def test_apply_tier_fleet_without_yes_non_tty_refuses(tmp_home, capsys):
    claude_p = _seed_claude(tmp_home)
    before = claude_p.read_text()
    rc = run_integrate(_args(tier="fleet", yes=False))
    assert rc == 1
    assert perms.fleet_mode_enabled() is False
    assert claude_p.read_text() == before
    assert "--yes" in capsys.readouterr().out


def test_apply_tier_fleet_codex_no_bypass_leak(tmp_home):
    codex_p = _seed_codex(tmp_home)
    before = codex_p.read_text()
    rc = run_integrate(_args(client="codex", tier="fleet", yes=True))
    assert rc == 0
    text = codex_p.read_text()
    assert text == before
    assert perms.fleet_mode_enabled() is True


# ---------------------------------------------------------------------------
# Additive invariants through the integrate path
# ---------------------------------------------------------------------------


def test_integrate_tier_preserves_allow_deny_ask(tmp_home):
    p = tmp_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "permissions": {
                    "allow": ["a", "b"],
                    "deny": ["c"],
                    "ask": ["d"],
                    "additionalDirectories": ["/srv/data"],
                },
                "hooks": {"SessionStart": []},
            }
        )
    )
    rc = run_integrate(_args(tier="auto", yes=True))
    assert rc == 0
    data = json.loads(p.read_text())
    assert data["permissions"]["allow"] == ["a", "b"]
    assert data["permissions"]["deny"] == ["c"]
    assert data["permissions"]["ask"] == ["d"]
    assert data["permissions"]["additionalDirectories"] == ["/srv/data"]
    assert data["hooks"] == {"SessionStart": []}
    assert data["permissions"]["defaultMode"] == "bypassPermissions"


@pytest.mark.parametrize("tier", ["auto", "strict", "standard"])
def test_first_apply_reverts_without_preexisting_file(tmp_home, tier):
    path = tmp_home / ".claude" / "settings.json"
    assert run_integrate(_args(tier=tier, yes=True)) == 0
    live = json.loads(path.read_bytes())
    live["theme"] = "dark"
    path.write_text(json.dumps(live))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert json.loads(path.read_bytes()) == {"theme": "dark"}


@pytest.mark.parametrize("stale", [False, True])
def test_missing_apply_backup_refuses_unrelated_cycle(tmp_home, stale):
    from tokenpak.cli.commands import install

    path = _seed_claude(tmp_home)
    original = json.loads(path.read_bytes())
    original["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(original))
    if stale:
        path.with_suffix(".json.bak.1").write_text(
            json.dumps({"permissions": {"defaultMode": "bypassPermissions"}})
        )
    assert run_integrate(_args(tier="strict")) == 0
    current = path.read_bytes()
    backup = install._latest_settings_backup()
    backup.unlink()
    assert run_integrate(_args(apply=False, revert=True)) == 1
    assert path.read_bytes() == current
    backup.write_text(json.dumps(original))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert json.loads(path.read_bytes()) == original


@pytest.mark.parametrize("tier", ["standard", "strict", None])
def test_repeated_revert_uses_previous_apply_each_time(tmp_home, tier):
    path = _seed_claude(tmp_home)
    original = json.loads(path.read_bytes())
    original["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(original))
    assert run_integrate(_args(tier="strict")) == 0
    first = json.loads(path.read_bytes())
    assert run_integrate(_args(tier=tier, yes=True)) == 0
    if tier == "standard":
        # Changing tiers pushes a distinct undo step: first revert restores strict, second restores original.
        assert run_integrate(_args(apply=False, revert=True)) == 0
        assert json.loads(path.read_bytes()) == first
        assert run_integrate(_args(apply=False, revert=True)) == 0
        assert json.loads(path.read_bytes()) == original
    else:
        # Identical reapply (same tier or no-op route reapply) must NOT push a no-op revert point.
        assert json.loads(path.read_bytes()) == first
        assert run_integrate(_args(apply=False, revert=True)) == 0
        assert json.loads(path.read_bytes()) == original


@pytest.mark.parametrize("edit", ["clear", "replace", "remove"])
def test_revert_preserves_user_gateway_or_cleared_settings(tmp_home, edit, capsys):
    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="strict")) == 0
    current = json.loads(path.read_bytes())
    if edit == "replace":
        current["env"]["ANTHROPIC_BASE_URL"] = "https://u:DEMO_A@changed.invalid/DEMO_B?k=DEMO_C"
    elif edit == "remove":
        del current["env"]["ANTHROPIC_BASE_URL"]
    else:
        current = {}
    path.write_text(json.dumps(current))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    output = capsys.readouterr().out
    assert "DEMO_" not in output and ("changed.invalid" in output) == (edit == "replace")
    after = json.loads(path.read_bytes())
    if edit == "clear":
        assert after == {}
    else:
        assert after["env"].get("ANTHROPIC_BASE_URL") == current["env"].get("ANTHROPIC_BASE_URL")
        assert "defaultMode" not in after["permissions"]


@pytest.mark.parametrize("undo", ["revert", "uninstall"])
def test_restoring_unset_mode_does_not_report_external_drift(tmp_home, undo):
    from tokenpak.cli.commands import uninstall

    _seed_claude(tmp_home)
    assert run_integrate(_args(tier="strict")) == 0
    if undo == "revert":
        assert run_integrate(_args(apply=False, revert=True)) == 0
    else:
        assert uninstall._unroute_settings()[0] == "done"
    assert perms.read_claude_tier()[0] == "standard"
    assert perms.doctor_rows()[1] is False


@pytest.mark.parametrize("bad", [None, [], 1, "broken", {"defaultMode": []}])
@pytest.mark.parametrize("undo", ["revert", "uninstall"])
def test_corrupt_nested_permissions_do_not_lose_recovery_state(tmp_home, bad, undo):
    from tokenpak.cli.commands import install, uninstall

    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="strict")) == 0
    backup = install._latest_settings_backup()
    original = backup.read_bytes()
    backup.write_text(json.dumps({"permissions": bad}))
    if undo == "revert":
        assert run_integrate(_args(apply=False, revert=True)) == 1
    else:
        assert uninstall._unroute_settings()[0] == "fail"
    state = json.loads(path.read_bytes())
    assert state["permissions"]["defaultMode"] == "default"
    assert install._INSTALLED_MODE_KEY in state["env"]
    backup.write_bytes(original)
    assert uninstall._unroute_settings()[0] == "done"
    assert "defaultMode" not in json.loads(path.read_bytes())["permissions"]


@pytest.mark.parametrize("delete_first", [False, True])
def test_route_reapply_after_user_mode_edit_undoes_just_that_route(tmp_home, delete_first):
    from tokenpak.cli.commands import install

    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="standard")) == 0
    first = install._latest_settings_backup()
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    assert run_integrate(_args(proxy_url="http://localhost:9999", yes=True)) == 0
    if delete_first:
        first.unlink()
    assert run_integrate(_args(apply=False, revert=True)) == 0
    reverted = json.loads(path.read_bytes())
    assert reverted["env"]["ANTHROPIC_BASE_URL"] == PROXY
    assert reverted["permissions"]["defaultMode"] == "plan"
    assert install._mode_record(reverted) is None
    assert install._route_stamp(reverted) == first.suffix[1:]


def test_no_tier_revert_skips_spurious_legacy_note(tmp_home, capsys):
    path = _seed_claude(tmp_home)
    settings = json.loads(path.read_bytes())
    settings["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(settings))
    assert run_integrate(_args(yes=True)) == 0
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert "ownership is unknown" not in capsys.readouterr().out
    assert json.loads(path.read_bytes()) == settings


@pytest.mark.parametrize("action", ["tier_revert", "configure", "setup"])
@pytest.mark.parametrize("edit", ["plan", None])
def test_route_writers_never_revive_permission_ownership(tmp_home, action, edit):
    from tokenpak.cli.commands import install, setup, uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "bypassPermissions"
    path.write_text(json.dumps(data))
    assert run_integrate(_args(tier="strict")) == 0
    data = json.loads(path.read_bytes())
    if edit is None:
        del data["permissions"]["defaultMode"]
    else:
        data["permissions"]["defaultMode"] = edit
    path.write_text(json.dumps(data))
    changed = "http://localhost:9999"
    if action == "tier_revert":
        assert run_integrate(_args(tier="standard", proxy_url=changed)) == 0
        assert run_integrate(_args(apply=False, revert=True)) == 0
    elif action == "configure":
        install.configure_settings(proxy_url=changed)
    else:
        setup.configure_claude_code(proxy_url=changed)
    data = json.loads(path.read_bytes())
    assert data["permissions"].get("defaultMode") == edit
    data["permissions"]["defaultMode"] = "default"
    path.write_text(json.dumps(data))
    assert uninstall._unroute_settings()[0] == "done"
    assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == "default"
    assert install._mode_record(data) is None
    assert install._route_stamp(data) is not None


@pytest.mark.parametrize("action", ["configure", "setup"])
def test_route_writer_updates_only_latest_undo_step(tmp_home, action):
    from tokenpak.cli.commands import install, setup

    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="strict")) == 0
    changed = "http://localhost:9999"
    if action == "configure":
        install.configure_settings(proxy_url=changed)
    else:
        setup.configure_claude_code(proxy_url=changed)
    assert run_integrate(_args(apply=False, revert=True)) == 0
    data = json.loads(path.read_bytes())
    assert data["permissions"]["defaultMode"] == "default"
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert "defaultMode" not in json.loads(path.read_bytes())["permissions"]


def test_launcher_alias_leaves_unrecognized_claude_mode_alone(tmp_home):
    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    assert run_integrate(_args(tier="fleet", yes=True)) == 0
    assert json.loads(path.read_bytes())["permissions"] == data["permissions"]


def test_first_no_tier_apply_can_be_reverted_without_a_backup(tmp_home):
    path = tmp_home / ".claude/settings.json"
    assert not path.exists()
    assert run_integrate(_args(yes=True)) == 0
    assert run_integrate(_args(apply=False, revert=True)) == 0
    assert not json.loads(path.read_bytes()).get("env")


@pytest.mark.parametrize("choice", ["unset", "manual"])
def test_unmodified_mode_does_not_report_unknown_ownership_on_uninstall(tmp_home, choice):
    from tokenpak.cli.commands import uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    if choice == "unset":
        assert run_integrate(_args(yes=True)) == 0
    else:
        assert run_integrate(_args(tier="standard")) == 0
        assert perms.apply_claude_tier("strict").ok
    assert "ownership is unknown" not in uninstall._routing_status()[1]
    status, note = uninstall._unroute_settings()
    assert status == "done" and "ownership is unknown" not in note
    assert uninstall._unroute_settings()[0] == "noop"
    assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == (
        "plan" if choice == "unset" else "default"
    )


def test_legacy_warning_alone_does_not_rewrite_user_settings(tmp_home, monkeypatch):
    from tokenpak.cli.commands import install, uninstall

    path = _seed_claude(tmp_home)
    original = {
        "env": {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8766",
            install._INSTALLED_BASE_URL_KEY: "http://localhost:9999",
        },
        "permissions": {"defaultMode": "acceptEdits"},
    }
    path.write_text(json.dumps(original))

    def forbidden(*args):
        pytest.fail("warning alone must not write")

    monkeypatch.setattr(install, "_atomic_write_settings", forbidden)
    assert "active" not in uninstall._routing_status()[0]
    status, detail = uninstall._unroute_settings()
    assert status == "noop" and "ownership is unknown" in detail


@pytest.mark.parametrize("edit", ["delete", "profile"])
def test_revert_preserves_removed_file_or_user_profile(tmp_home, edit):
    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="standard")) == 0
    if edit == "delete":
        path.unlink()
    else:
        data = json.loads(path.read_bytes())
        data["env"]["TOKENPAK_PROFILE"] = "personal"
        path.write_text(json.dumps(data))
    assert run_integrate(_args(apply=False, revert=True)) == 0
    if edit == "delete":
        assert not path.exists()
    else:
        assert json.loads(path.read_bytes())["env"]["TOKENPAK_PROFILE"] == "personal"


@pytest.mark.parametrize("edit", ["key", "section"])
def test_permission_reset_after_deletion_does_not_revive_old_mode(tmp_home, edit):
    from tokenpak.cli.commands import install, uninstall

    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "bypassPermissions"
    path.write_text(json.dumps(data))
    assert run_integrate(_args(tier="strict")) == 0
    data = json.loads(path.read_bytes())
    if edit == "key":
        del data["permissions"]["defaultMode"]
    else:
        del data["permissions"]
    path.write_text(json.dumps(data))
    assert perms.reset_claude_tier().ok
    after = json.loads(path.read_bytes())
    after.setdefault("permissions", {})["defaultMode"] = "default"
    path.write_text(json.dumps(after))
    assert uninstall._unroute_settings()[0] == "done"
    assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == "default"
    assert install._mode_record(after) is None


@pytest.mark.parametrize("edit", ["set", "reset", "manual", "stale_before", "no_tier"])
def test_permission_edits_cannot_reorder_route_recovery(tmp_home, edit):
    from tokenpak.cli.commands import install

    path = _seed_claude(tmp_home)
    assert run_integrate(_args(tier="strict")) == 0
    if edit in ("stale_before", "no_tier"):
        data = json.loads(path.read_bytes())
        data["permissions"]["defaultMode"] = "plan"
        path.write_text(json.dumps(data))
    assert (
        run_integrate(
            _args(
                tier=None if edit == "no_tier" else "auto",
                yes=True,
                proxy_url="http://localhost:9999",
            )
        )
        == 0
    )
    if edit == "set":
        assert perms.apply_claude_tier("standard").ok
    elif edit == "reset":
        assert perms.reset_claude_tier().ok
    elif edit == "manual":
        data = json.loads(path.read_bytes())
        data["permissions"]["defaultMode"] = "plan"
        path.write_text(json.dumps(data))
    install._backup_settings()
    for expected in (PROXY, None):
        assert run_integrate(_args(apply=False, revert=True)) == 0
        after = json.loads(path.read_bytes())
        assert after.get("env", {}).get("ANTHROPIC_BASE_URL") == expected
        assert after["permissions"].get("defaultMode") == {"reset": None, "set": "acceptEdits"}.get(
            edit, "plan"
        )
        assert install._mode_record(after) is None


def test_unchanged_setup_retires_user_changed_mode(tmp_home, monkeypatch):
    from tokenpak.cli.commands import install, setup, uninstall

    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    path = _seed_claude(tmp_home)
    data = json.loads(path.read_bytes())
    data["permissions"]["defaultMode"] = "bypassPermissions"
    path.write_text(json.dumps(data))
    assert run_integrate(_args(tier="strict")) == 0
    data = json.loads(path.read_bytes())
    first = install._mode_record(data)[2]
    data["permissions"]["defaultMode"] = "plan"
    path.write_text(json.dumps(data))
    setup.configure_claude_code(proxy_url=PROXY)
    data = json.loads(path.read_bytes())
    assert install._route_stamp(data) == first
    data["permissions"]["defaultMode"] = "default"
    path.write_text(json.dumps(data))
    assert uninstall._unroute_settings()[0] == "done"
    assert json.loads(path.read_bytes())["permissions"]["defaultMode"] == "default"


def test_setup_return_to_default_retains_prior_undo(tmp_home, monkeypatch):
    from tokenpak.cli.commands import setup

    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    path = _seed_claude(tmp_home)
    gateway = "http://localhost:9999"
    assert run_integrate(_args(tier="strict", proxy_url=gateway)) == 0
    setup.configure_claude_code(proxy_url=PROXY)
    for expected in (gateway, None):
        assert run_integrate(_args(apply=False, revert=True)) == 0
        assert json.loads(path.read_bytes())["env"].get("ANTHROPIC_BASE_URL") == expected


@pytest.mark.parametrize("client", [None, "claude-code", "cursor", "aider", "continue", "cline"])
def test_no_output_shows_the_credential_of_the_proxy_url(tmp_home, monkeypatch, capsys, client):
    url = "https://user:DEMO_A@proxy.invalid/DEMO_B?key=DEMO_C"
    monkeypatch.setenv("TOKENPAK_PROXY_URL", url)
    for apply in (False, True):
        run_integrate(_args(client=client, proxy_url=url, apply=apply))
    printed = capsys.readouterr()
    assert "DEMO_" not in printed.out + printed.err
