# SPDX-License-Identifier: Apache-2.0
"""Failing-first regression tests for DR-2 Round 2 findings (D1, D2, B1-B9, V1-V5)."""

from __future__ import annotations

import json
import os
import subprocess
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _offline_repair as repair
from tokenpak import _repair_inventory as inventory_mod
from tokenpak import _repair_routes as repair_routes
from tokenpak.cli.commands import install, integrate, permissions, setup, uninstall
from tokenpak.companion.codex import launcher as codex_launcher
from tokenpak.companion.codex import mcp_config as codex_mcp
from tokenpak.companion.codex import uninstall as codex_uninstall
from tokenpak.companion.codex import windows_launcher as codex_win_launcher

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_API_BASE",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_OPENAI_PROXY_URL",
        "TOKENPAK_PORT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(integrate, "_is_interactive", lambda: False)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Claude D1 + V4: no-op --tier reapply & explicit JSON "permissions": null
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", ["strict", "standard", "auto"])
def test_r2_d1_repeated_same_tier_apply_reverts_in_one_step(isolated: Path, tier: str) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    original = {"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "plan"}}
    settings.write_text(json.dumps(original), encoding="utf-8")

    apply_args = Namespace(
        client="claude-code",
        proxy_url=PROXY_1,
        apply=True,
        revert=False,
        all=False,
        tier=tier,
        yes=True,
    )
    assert integrate.run_integrate(apply_args) == 0
    backups_after_first = sorted(p.name for p in settings.parent.glob("settings.json.bak*"))
    bytes_after_first = settings.read_bytes()
    # V4: integrated tier must not leave a last_set_tier preference behind.
    assert permissions.get_last_set_tier("claude-code") is None

    # Identical reapply must NOT create a new backup or push a no-op revert point.
    assert integrate.run_integrate(apply_args) == 0
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak*")) == backups_after_first
    assert settings.read_bytes() == bytes_after_first

    # One single --revert must remove routing AND restore original permissions!
    revert_args = Namespace(
        client="claude-code",
        proxy_url=PROXY_1,
        apply=False,
        revert=True,
        all=False,
    )
    assert integrate.run_integrate(revert_args) == 0
    reverted = json.loads(settings.read_bytes())
    assert reverted == original
    assert "ANTHROPIC_BASE_URL" not in reverted.get("env", {})


def test_r2_d1_explicit_json_null_permissions_rejected_before_backup(isolated: Path) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    raw = b'{"env": {"KEEP": "yes"}, "permissions": null}\n'
    settings.write_bytes(raw)

    res = integrate._apply_claude_code(PROXY_1, tier="strict")
    assert res.ok is False
    assert res.error == "permissions_not_dict"
    assert res.backup_path is None
    assert settings.read_bytes() == raw
    assert list(settings.parent.iterdir()) == [settings]


# ---------------------------------------------------------------------------
# 2. Claude D2 + Codex B3: attached short flags, conflicting profiles, whole-table overrides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("toml_text", "cli_args"),
    [
        # Attached short flag -p<val>
        (
            '[profiles.work]\nmodel_provider = "enterprise"\n\n'
            '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n',
            ["-pwork", "exec", "hi"],
        ),
        # Attached short flag -c<val>
        (
            'model = "gpt-5"\n',
            ["-cmodel_provider=corp", "exec", "hi"],
        ),
        (
            'model = "gpt-5"\n',
            ["-copenai_base_url=https://corp.invalid/v1", "exec", "hi"],
        ),
        # Conflicting -p and -c profile=
        (
            '[profiles.corp]\nmodel_provider = "enterprise"\n\n'
            '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n\n'
            '[profiles.clean]\nmodel = "gpt-5"\n',
            ["-p", "corp", "-c", "profile=clean", "exec", "hi"],
        ),
        # Conflicting multiple -p flags
        (
            '[profiles.corp]\nmodel_provider = "enterprise"\n\n'
            '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n\n'
            '[profiles.clean]\nmodel = "gpt-5"\n',
            ["-p", "corp", "-p", "clean", "exec", "hi"],
        ),
        # Whole-table overrides via -c
        (
            'model = "gpt-5"\n',
            ["-c", 'profiles.work={model_provider="corp"}', "exec", "hi"],
        ),
        (
            'model = "gpt-5"\n',
            ["-c", 'profiles={work={model_provider="corp"}}', "exec", "hi"],
        ),
        (
            'model = "gpt-5"\n',
            ["-c", 'model_providers={openai={base_url="https://corp.invalid/v1"}}', "exec", "hi"],
        ),
        (
            '[profiles.clean]\nmodel = "gpt-5"\n',
            ["-c", 'profile="clean"', "exec", "hi"],
        ),
    ],
)
def test_r2_d2_b3_codex_attached_conflicting_and_table_overrides_fail_closed_both_launchers(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, toml_text: str, cli_args: list[str]
) -> None:
    codex_home = isolated / ".codex"
    codex_home.mkdir(parents=True)
    cfg = codex_home / "config.toml"
    cfg.write_text(toml_text, encoding="utf-8")

    monkeypatch.setattr(
        codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: pytest.fail("must not probe")
    )
    argv, routed = codex_launcher._with_tokenpak_proxy_route(cli_args, config_path=cfg)
    assert routed is False
    assert argv == cli_args

    # Windows launcher parity: must also preserve native routing without injecting tokenpak_local.
    fake_codex = isolated / "codex.exe"
    fake_codex.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(fake_codex))
    monkeypatch.setattr(codex_win_launcher._paths, "home", lambda: isolated / ".tpk")
    monkeypatch.setattr(codex_win_launcher, "_has_mcp_server", lambda *a, **kw: False)
    monkeypatch.setattr(codex_win_launcher, "_repair_hooks", lambda *a, **kw: None)
    win_calls: list[list[str]] = []
    monkeypatch.setattr(
        codex_win_launcher.subprocess,
        "call",
        lambda cmd, **kw: win_calls.append(list(cmd)) or 0,
    )
    assert codex_win_launcher.main(cli_args) == 0
    assert len(win_calls) == 1
    assert not any("tokenpak_local" in a for a in win_calls[0])


def test_r2_d2_b3_extract_cli_profile_unit_cases() -> None:
    assert codex_launcher._extract_cli_profile(["-pwork", "exec"]) == ("work", False)
    assert codex_launcher._extract_cli_profile(["-p", "corp", "-c", "profile=clean"]) == (
        None,
        True,
    )
    assert codex_launcher._extract_cli_profile(["-p", "a", "-p", "b"]) == (None, True)
    assert codex_launcher._extract_cli_profile(["-pwork", "-p", "work"]) == ("work", False)
    assert codex_launcher._extract_cli_profile(["-cprofile=work"]) == ("work", False)
    assert codex_launcher._extract_cli_profile(["--", "-pwork"]) == (None, False)
    assert codex_launcher._has_model_route_override(["-cmodel_provider=corp"]) is True
    assert codex_launcher._has_model_route_override(["-c", "profiles.work={}"]) is True
    assert codex_launcher._has_model_route_override(["-c", "profiles={}"]) is True
    assert codex_launcher._has_model_route_override(["-c", "model_providers={}"]) is True
    assert codex_launcher._has_model_route_override(["--", "-cmodel_provider=corp"]) is False


# ---------------------------------------------------------------------------
# 3. Codex B1 & B6 + Claude N1: revert order, restored receipt schema, no legacy discovery on refusal
# ---------------------------------------------------------------------------


def test_r2_b1_cursor_revert_does_not_discover_legacy_backups_before_receipt(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)
    assert integrate._apply_cursor(PROXY_1).ok

    monkeypatch.setattr(
        integrate,
        "_latest_file_backup",
        lambda _p: pytest.fail("_latest_file_backup must not run before receipt verification"),
    )
    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is True
    assert not repair.has_managed_route("cursor", cursor_path.read_bytes())


@pytest.mark.parametrize(
    "bad_receipt",
    [
        {"state": "restored", "client": "aider", "current": "a" * 64},
        {"state": "restored", "client": "cursor", "current": "not-a-hex-digest"},
        {"state": "restored", "client": "cursor", "current": "a" * 64, "extra": 1},
        {"state": "restored"},
    ],
)
def test_r2_b1_cursor_deleted_target_rejects_malformed_restored_receipt(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, bad_receipt: dict
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)
    _, receipt_path = repair._paths("cursor", target=cursor_path)
    receipt_path.write_bytes(repair._json(bad_receipt))

    monkeypatch.setattr(
        integrate,
        "_latest_file_backup",
        lambda _p: pytest.fail("_latest_file_backup must not run on invalid receipt"),
    )
    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is False and rev.error == "manual_review"


def test_r2_n1_cursor_no_receipt_no_backup_with_managed_keys_returns_manual_review(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    raw = repair.installed("cursor", b'{"editor.fontSize": 14}\n', PROXY_1)
    cursor_path.write_bytes(raw)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is False and rev.error == "manual_review"
    assert cursor_path.read_bytes() == raw


@pytest.mark.parametrize("client", ["aider", "continue"])
def test_r2_b6_refused_path_validation_never_invokes_legacy_backup_locator(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    integration = integrate._find(client)
    assert integration is not None

    monkeypatch.setattr(
        repair,
        "_revert_owned",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("Indirect location")),
    )
    called_backup_locator = False

    def forbidden_locator():
        nonlocal called_backup_locator
        called_backup_locator = True
        pytest.fail("backup_locator must not run after refused path validation")

    patched = integrate.Integration(**{**integration.__dict__, "backup_locator": forbidden_locator})
    rev = integrate._revert_integration(patched)
    assert rev.ok is False and rev.error == "manual_review"
    assert called_backup_locator is False


# ---------------------------------------------------------------------------
# 4. Codex B2 + Claude N7: uninstall requires affirmative OPENAI_BASE_URL ownership
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "addr",
    ["http://127.0.0.1:8767", "http://127.0.0.1:8766", "http://127.0.0.1:8766/v1"],
)
def test_r2_b2_uninstall_preserves_unreceipted_openai_base_url_even_on_default_ports(
    isolated: Path, addr: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    original = {
        "env": {
            "ANTHROPIC_BASE_URL": PROXY_1,
            install._INSTALLED_BASE_URL_KEY: PROXY_1,
            "OPENAI_BASE_URL": addr,
        }
    }
    settings.write_text(json.dumps(original), encoding="utf-8")

    outcome, _detail = uninstall._unroute_settings()
    assert outcome == "done"
    after = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in after["env"]
    assert after["env"]["OPENAI_BASE_URL"] == addr


# ---------------------------------------------------------------------------
# 5. Codex B4 + Claude N6 & N10: reject digest-less legacy 2/3-field mode records
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_record", ["default:1000", "default:1000:1000"])
@pytest.mark.parametrize("undo", ["revert", "uninstall"])
def test_r2_b4_digestless_legacy_mode_record_never_auto_restores_permissions(
    isolated: Path, legacy_record: str, undo: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    # Tampered/mutable backup holding bypassPermissions!
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}),
        encoding="utf-8",
    )
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_MODE_KEY: legacy_record,
                },
                "permissions": {"defaultMode": "default"},
            }
        ),
        encoding="utf-8",
    )

    assert install._mode_evidence(json.loads(settings.read_bytes())) is None
    if undo == "uninstall":
        outcome, detail = uninstall._unroute_settings()
        assert outcome == "done"
        assert "ownership is unknown" in detail
    else:
        rev = integrate._revert_integration(integrate._find("claude-code"))
        assert rev.ok is True
        assert any("ownership is unknown" in c for c in rev.changes)

    after = json.loads(settings.read_bytes())
    assert after["permissions"]["defaultMode"] == "default"
    assert after["env"][install._INSTALLED_MODE_KEY] == legacy_record


def test_r2_n10_surgical_revert_preserves_trailing_newline(isolated: Path) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b'{"env": {"KEEP": "yes"}}\n')
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok
    assert integrate._revert_integration(integrate._find("claude-code")).ok
    assert settings.read_bytes().endswith(b"\n")


# ---------------------------------------------------------------------------
# 6. Codex B5 + Claude N4: per-user canonical lock independent of TMPDIR & case
# ---------------------------------------------------------------------------


def test_r2_b5_claude_settings_lock_ignores_tmpdir_and_canonicalizes_case(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}", encoding="utf-8")

    # Two processes with different TMPDIR/TEMP targeting the same file must contend on ONE lock!
    monkeypatch.setenv("TMPDIR", str(isolated / "tmp_a"))
    monkeypatch.setenv("TEMP", str(isolated / "tmp_a"))
    monkeypatch.setenv("TMP", str(isolated / "tmp_a"))
    with install._claude_settings_lock(settings):
        monkeypatch.setenv("TMPDIR", str(isolated / "tmp_b"))
        monkeypatch.setenv("TEMP", str(isolated / "tmp_b"))
        monkeypatch.setenv("TMP", str(isolated / "tmp_b"))
        # Different path spelling (relative segment) and case variant on Windows must hit same lock!
        alt_spelling = settings.parent / "." / "settings.json"
        if os.name == "nt":
            alt_spelling = Path(str(alt_spelling).swapcase())
        with pytest.raises(install._SettingsChangedError, match="another TokenPak process"):
            with install._claude_settings_lock(alt_spelling):
                pass
    # Lock files must NOT be placed inside ~/.claude/
    assert list(settings.parent.iterdir()) == [settings]


# ---------------------------------------------------------------------------
# 7. Codex B7 + Claude V1/V2/N12: Linux Cursor discovery, V1 empty host, V2 ValueError callers
# ---------------------------------------------------------------------------


def test_r2_b7_linux_empty_uppercase_cursor_does_not_shadow_lowercase_settings(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inventory_mod.sys, "platform", "linux")
    # Distinct empty XDG dir must NOT shadow existing settings under ~/.config/cursor/User
    # (works identically on case-insensitive Windows NTFS and case-sensitive Linux!).
    xdg = isolated / "empty_xdg"
    (xdg / "Cursor" / "User").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    (isolated / ".config" / "Cursor" / "User").mkdir(parents=True)
    lower = isolated / ".config" / "cursor" / "User" / "settings.json"
    lower.parent.mkdir(parents=True, exist_ok=True)
    lower.write_bytes(b'{"cursor.general.anthropicBaseUrl": "http://127.0.0.1:8766"}\n')

    resolved = inventory_mod.cursor_settings_path()
    assert resolved is not None and resolved.is_file()
    assert resolved.parent.parent.parent == isolated / ".config"
    if os.path.normcase("Cursor") != os.path.normcase("cursor"):
        assert resolved == lower


def test_r2_b7_linux_xdg_config_home_and_ambiguous_multi_cursor_reported_partial(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(inventory_mod.sys, "platform", "linux")
    xdg = isolated / "custom_xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    xdg_cfg = xdg / "Cursor" / "User" / "settings.json"
    xdg_cfg.parent.mkdir(parents=True)
    xdg_cfg.write_bytes(b'{"editor.fontSize": 12}\n')

    # Single active config in XDG_CONFIG_HOME resolves cleanly!
    assert inventory_mod.cursor_settings_path() == xdg_cfg

    # Adding a second distinct config under ~/.config makes it ambiguous -> raises ValueError -> partial!
    home_cfg = isolated / ".config" / "Cursor" / "User" / "settings.json"
    home_cfg.parent.mkdir(parents=True)
    home_cfg.write_bytes(b'{"editor.fontSize": 14}\n')

    with pytest.raises(ValueError, match="[Aa]mbiguous"):
        inventory_mod.cursor_settings_path()

    code = repair.main([])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verification"] == "partial"
    cursor_rows = [r for r in report["routes"] if r["client"] == "cursor"]
    assert len(cursor_rows) == 1 and cursor_rows[0]["status"] == "partial"


def test_r2_v1_host_without_cursor_exits_zero_and_omits_cursor(isolated: Path, capsys) -> None:
    # No Cursor directory exists anywhere in isolated home/APPDATA.
    assert inventory_mod.cursor_settings_path() is None
    code = repair.main([])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert all(r["client"] != "cursor" for r in report["routes"])
    assert "cursor" not in report["manual_checks"]


def test_r2_v2_every_cursor_caller_handles_value_error_gracefully(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> Path | None:
        raise ValueError("Indirect or network location")

    monkeypatch.setattr(integrate, "_cursor_settings_path", boom)

    apply_res = integrate._apply_cursor(PROXY_1)
    assert apply_res.ok is False
    assert integrate._bak_cursor() is None
    preview = integrate._preview_cursor(PROXY_1)
    assert "Cannot apply" in preview
    ok, msg = integrate._verify_cursor(PROXY_1)
    assert ok is False and msg
    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is False and rev.error == "manual_review"


# ---------------------------------------------------------------------------
# 8. Claude V3: partial receipt core derived from _entry and bounded by MAX_MANAGED_ITEMS
# ---------------------------------------------------------------------------


def test_r2_v3_partial_receipt_bounds_enforced_per_client(isolated: Path) -> None:
    assert repair_routes.MAX_MANAGED_ITEMS == {"aider": 2, "continue": 3, "cursor": 2}
    conf = isolated / ".aider.conf.yml"
    conf.write_bytes(b"model: sonnet\n")
    assert integrate._apply_aider(PROXY_1).ok
    target, receipt = repair._paths("aider")
    meta = json.loads(receipt.read_bytes())

    # Aider only has 2 managed keys; unresolved=3 must be rejected by _verified!
    bad_partial = {
        **meta,
        "state": "partial",
        "current": repair._hash(target.read_bytes()),
        "unresolved": 3,
    }
    with pytest.raises(ValueError, match="partial"):
        repair._verified("aider", bad_partial, target=target)


# ---------------------------------------------------------------------------
# 9. Codex B9 + Claude N8: affirmative absence / JSON list fallback & shutil.which
# ---------------------------------------------------------------------------


def test_r2_b9_unrecognized_exit_1_diagnostic_reports_unavailable_not_absent(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def run(cmd, **kwargs):
        if cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 1, "", "opaque failure diagnostic")
        if cmd[1:4] == ["mcp", "list", "--json"]:
            return subprocess.CompletedProcess(cmd, 1, "", "list also unavailable")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._query_registration(isolated / ".codex") == codex_mcp.MCP_STATUS_UNAVAILABLE
    assert codex_mcp.unregister() is False
    assert "not checked" in capsys.readouterr().err.lower()


def test_r2_b9_structured_json_list_affirmatively_confirms_absence(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def run(cmd, **kwargs):
        if cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 1, "", "unrecognized get output")
        if cmd[1:4] == ["mcp", "list", "--json"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"name": "other-server"}]), "")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._query_registration(isolated / ".codex") == codex_mcp.MCP_STATUS_ABSENT
    assert codex_mcp.unregister() is True
    assert "not checked" not in capsys.readouterr().err.lower()


def test_r2_n8_shutil_which_resolves_windows_codex_cmd(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda name: r"C:\npm\codex.cmd")

    def run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._query_registration(isolated / ".codex") == "registered"
    assert seen == [[r"C:\npm\codex.cmd", "mcp", "get", codex_mcp.SERVER_NAME]]
