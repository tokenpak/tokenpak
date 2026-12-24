# SPDX-License-Identifier: Apache-2.0
"""Failing-first regression tests for DR-2 Round 1 blockers B1-B9."""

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
# B1: Cursor revert enforces ownership independently of backup discovery
# ---------------------------------------------------------------------------


def test_b1_cursor_first_install_without_backup_reverts_owned_routing(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    # First install when settings.json did not exist -> receipt has backup=None.
    res = integrate._apply_cursor(PROXY_1)
    assert res.ok and res.backup_path is None
    assert repair.has_managed_route("cursor", cursor_path.read_bytes())

    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is True
    assert "Nothing to revert" not in rev.summary
    assert not repair.has_managed_route("cursor", cursor_path.read_bytes())


def test_b1_cursor_missing_receipt_fails_closed_even_with_backup(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    prior = b'{"editor.fontSize": 14}\n'
    cursor_path.with_name("settings.json.bak.1000").write_bytes(prior)
    applied = repair.installed("cursor", prior, PROXY_1)
    cursor_path.write_bytes(applied)

    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is False and rev.error == "manual_review"
    assert cursor_path.read_bytes() == applied


def test_b1_cursor_deleted_target_is_preserved_not_restored_from_backup(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    cursor_path.write_bytes(b'{"editor.fontSize": 14}\n')
    assert integrate._apply_cursor(PROXY_1).ok
    cursor_path.unlink()

    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is True
    assert not cursor_path.exists()


# ---------------------------------------------------------------------------
# B2: Claude OpenAI gateway requires affirmative ownership evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "existing", ["http://127.0.0.1:8767", "http://127.0.0.1:8766", "http://localhost:8766/v1"]
)
def test_b2_unreceipted_default_port_openai_gateway_cannot_be_replaced(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture")
    raw = json.dumps({"env": {"OPENAI_BASE_URL": existing}}).encode()
    settings.write_bytes(raw)

    with pytest.raises(ValueError, match="OPENAI_BASE_URL"):
        setup.configure_claude_code(openai_proxy_url=PROXY_2, claude_dir=settings.parent)
    assert settings.read_bytes() == raw
    assert list(settings.parent.iterdir()) == [settings]


def test_b2_identical_unreceipted_openai_endpoint_is_noop_without_acquiring_ownership(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture")
    raw = json.dumps({"env": {"OPENAI_BASE_URL": PROXY_1}}).encode()
    settings.write_bytes(raw)

    setup.configure_claude_code(
        proxy_url=PROXY_1, openai_proxy_url=PROXY_1, claude_dir=settings.parent
    )
    after = json.loads(settings.read_bytes())
    assert after["env"]["OPENAI_BASE_URL"] == PROXY_1
    assert install._INSTALLED_OPENAI_BASE_URL_KEY not in after["env"]

    # Because ownership was never acquired, a later attempt to change it must still refuse.
    with pytest.raises(ValueError, match="OPENAI_BASE_URL"):
        setup.configure_claude_code(
            proxy_url=PROXY_1, openai_proxy_url=PROXY_2, claude_dir=settings.parent
        )


# ---------------------------------------------------------------------------
# B3: Codex gateway detection resolves effective profile configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("toml_text", "cli_args"),
    [
        (
            'profile = "corp"\n\n[profiles.corp]\nmodel_provider = "gateway"\n\n'
            '[model_providers.gateway]\nbase_url = "https://corp-gw.invalid/v1"\n',
            ["exec", "hi"],
        ),
        (
            'profile = "corp"\n\n[profiles.corp]\nopenai_base_url = "https://corp-gw.invalid/v1"\n',
            ["exec", "hi"],
        ),
        (
            '[profiles.work]\nmodel_provider = "enterprise"\n\n'
            '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n',
            ["--profile", "work", "exec", "hi"],
        ),
        (
            '[profiles.work]\nopenai_base_url = "https://ent-gw.invalid/v1"\n',
            ["-p", "work", "exec", "hi"],
        ),
        (
            'profile = "missing_profile"\n',
            ["exec", "hi"],
        ),
        (
            'model = "gpt-5"\n',
            ["-p", "nonexistent", "exec", "hi"],
        ),
    ],
)
def test_b3_codex_profile_gateway_and_ambiguous_profile_prevent_override(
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

    # Windows launcher must also resolve -p/--profile from full argv and preserve native routing.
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
    assert not any("tokenpak_local" in a or "model_provider" in a for a in win_calls[0])


# ---------------------------------------------------------------------------
# B4: Claude permission restoration rejects modified backup contents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("undo", ["revert", "uninstall"])
def test_b4_modified_backup_cannot_escalate_or_restore_permissions(
    isolated: Path, undo: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    original = {"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "plan"}}
    settings.write_text(json.dumps(original), encoding="utf-8")

    args = Namespace(
        client="claude-code",
        proxy_url=PROXY_1,
        apply=True,
        revert=False,
        all=False,
        tier="strict",
        yes=True,
    )
    assert integrate.run_integrate(args) == 0
    backup = install._latest_settings_backup()
    assert backup is not None
    original_bak_bytes = backup.read_bytes()

    # Tamper with the backup to valid JSON holding bypassPermissions!
    tampered = json.loads(original_bak_bytes)
    tampered["permissions"]["defaultMode"] = "bypassPermissions"
    backup.write_text(json.dumps(tampered), encoding="utf-8")

    if undo == "revert":
        assert (
            integrate.run_integrate(
                Namespace(
                    client="claude-code", proxy_url=PROXY_1, apply=False, revert=True, all=False
                )
            )
            == 1
        )
        live = json.loads(settings.read_bytes())
        assert live["permissions"]["defaultMode"] == "default"
        assert install._mode_record(live) is not None
    else:
        outcome, detail = uninstall._unroute_settings()
        assert outcome == "fail"
        assert "modified" in detail.lower() or "backup" in detail.lower()
        live = json.loads(settings.read_bytes())
        assert live["permissions"]["defaultMode"] == "default"
        assert install._mode_record(live) is not None

    # Once the unmodified original backup is restored, recovery succeeds cleanly.
    backup.write_bytes(original_bak_bytes)
    if undo == "revert":
        assert (
            integrate.run_integrate(
                Namespace(
                    client="claude-code", proxy_url=PROXY_1, apply=False, revert=True, all=False
                )
            )
            == 0
        )
    else:
        assert uninstall._unroute_settings()[0] == "done"
    assert json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "plan"


# ---------------------------------------------------------------------------
# B5: Claude writes detect intervening edits & bind route+tier atomically
# ---------------------------------------------------------------------------


def test_b5_claude_integrate_apply_with_tier_is_single_atomic_write(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    writes = 0
    real_write = install._atomic_write_settings

    def count_writes(*args, **kwargs):
        nonlocal writes
        writes += 1
        return real_write(*args, **kwargs)

    monkeypatch.setattr(install, "_atomic_write_settings", count_writes)
    args = Namespace(
        client="claude-code",
        proxy_url=PROXY_1,
        apply=True,
        revert=False,
        all=False,
        tier="strict",
        yes=True,
    )
    assert integrate.run_integrate(args) == 0
    assert writes == 1
    data = json.loads(settings.read_bytes())
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert data["permissions"]["defaultMode"] == "default"


@pytest.mark.parametrize(
    "writer", ["configure", "setup", "integrate", "permissions_set", "uninstall"]
)
def test_b5_intervening_user_edit_aborts_claude_write_without_clobbering(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    if writer == "uninstall":
        assert integrate._apply_claude_code(PROXY_1).ok
    else:
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    intervening = json.dumps({"env": {"KEEP": "yes", "USER_EDIT": "keep-me"}}).encode()
    injected = False

    # Inject the user edit right before CAS revalidation inside _atomic_write_settings
    # by hooking json.dump (which runs while staging the temp file, before CAS check!).
    real_dump = install.json.dump

    def edit_during_stage(obj, fp, *args, **kwargs):
        nonlocal injected
        real_dump(obj, fp, *args, **kwargs)
        if not injected:
            injected = True
            settings.write_bytes(intervening)

    monkeypatch.setattr(install.json, "dump", edit_during_stage)

    if writer == "configure":
        with pytest.raises(ValueError, match="changed"):
            install.configure_settings(proxy_url=PROXY_1)
    elif writer == "setup":
        with pytest.raises(ValueError, match="changed"):
            setup.configure_claude_code(proxy_url=PROXY_1)
    elif writer == "integrate":
        res = integrate._apply_claude_code(PROXY_1)
        assert not res.ok
    elif writer == "permissions_set":
        res = permissions.apply_claude_tier("strict")
        assert not res.ok
    else:
        outcome, detail = uninstall._unroute_settings()
        assert outcome == "fail"
        assert "changed" in detail.lower()

    assert settings.read_bytes() == intervening


# ---------------------------------------------------------------------------
# B6: Offline repair enforces full-ancestor & UNC/network path checks
# ---------------------------------------------------------------------------


def test_b6_unc_appdata_for_cursor_never_accesses_filesystem(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inventory_mod.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", r"\\remote-server\share\AppData")

    def forbid_lstat(self):
        if str(self).startswith("\\\\") or "remote-server" in str(self):
            pytest.fail(f"Must never stat UNC path: {self}")
        return (
            Path.lstat.__wrapped__(self) if hasattr(Path.lstat, "__wrapped__") else os.lstat(self)
        )

    monkeypatch.setattr(Path, "lstat", forbid_lstat)
    with pytest.raises(ValueError):
        repair._cursor_settings_path()


def test_b6_symlink_home_ancestor_is_rejected_by_offline_repair(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = repair._paths("aider")
    target.write_bytes(b"model: sonnet\n")
    real_lstat = Path.lstat

    def fake_symlink_home(self):
        if self == isolated:
            return os.stat_result((0o120755, 1, 2, 1, 1, 1, 0, 0, 0, 0))
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_symlink_home)
    with pytest.raises(ValueError):
        repair._paths("aider")


# ---------------------------------------------------------------------------
# B7: Default offline inventory explicitly reports unreceipted & inaccessible Cursor
# ---------------------------------------------------------------------------


def test_b7_default_repair_reports_unreceipted_cursor_and_sets_partial(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    cursor_path.write_bytes(b'{"cursor.general.anthropicBaseUrl": "http://127.0.0.1:8766"}\n')
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(inventory_mod, "cursor_settings_path", lambda: cursor_path)

    code = repair.main([])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verification"] == "partial"
    cursor_rows = [r for r in report["routes"] if r["client"] == "cursor"]
    assert len(cursor_rows) == 1
    assert cursor_rows[0]["status"] == "unverified"
    assert "cursor" in report["manual_checks"]


def test_b7_default_repair_reports_inaccessible_unc_cursor_explicitly(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(inventory_mod.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", r"\\remote-server\share\AppData")

    code = repair.main([])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["verification"] == "partial"
    cursor_rows = [r for r in report["routes"] if r["client"] == "cursor"]
    assert len(cursor_rows) == 1
    assert cursor_rows[0]["status"] == "partial"


# ---------------------------------------------------------------------------
# B8: Partial repair preserves original evidence & is idempotent
# ---------------------------------------------------------------------------


def test_b8_partial_repair_preserves_evidence_and_reports_idempotent_manual_review(
    isolated: Path, capsys
) -> None:
    conf = isolated / ".aider.conf.yml"
    prior = b"# mine\nmodel: sonnet\n"
    conf.write_bytes(prior)
    assert integrate._apply_aider(PROXY_1).ok
    target, receipt = repair._paths("aider")
    original_meta = json.loads(receipt.read_bytes())

    # User edits one of the two routes -> repair removes the other and becomes partial.
    edited = target.read_bytes().replace(
        f"anthropic-api-base: {PROXY_1}".encode(),
        b"anthropic-api-base: https://user-choice.invalid",
    )
    target.write_bytes(edited)

    preview = repair._inspect("aider")
    assert preview["status"] == "preview" and preview["changes"] == 1 and preview["unresolved"] == 1
    first = repair._inspect("aider", preview["confirmation"])
    assert first["status"] == "partial" and first["unresolved"] == 1

    # Receipt MUST retain original backup, before, after, proxy, and unresolved evidence!
    saved = json.loads(receipt.read_bytes())
    assert saved["state"] == "partial"
    assert saved["backup"] == original_meta["backup"]
    assert saved["before"] == original_meta["before"]
    assert saved["after"] == original_meta["after"]
    assert saved["proxy"] == original_meta["proxy"]
    assert saved["unresolved"] == 1

    # Subsequent inspection is idempotent and reports manual-review-only (not "Preview again").
    code = repair.main(["--client", "aider"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    row = out["routes"][0]
    assert row["status"] == "partial"
    assert row["unresolved"] == 1
    assert row.get("manual_review_only") is True
    assert "Preview again" not in row.get("reason", "")


# ---------------------------------------------------------------------------
# B9: Codex MCP distinguishes absence, removal, failed removal, unavailable
# ---------------------------------------------------------------------------


def test_b9_codex_missing_binary_is_unavailable_not_confirmed_absent(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def missing(*args, **kwargs):
        raise FileNotFoundError("codex not found")

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=missing, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._is_registered(isolated / ".codex") is None
    assert codex_mcp.unregister() is False
    assert "not checked" in capsys.readouterr().err.lower()

    # Standalone codex uninstall must preserve non-zero incomplete exit status while cleaning local state.
    cleaned = []
    monkeypatch.setattr(
        codex_uninstall,
        "clean_rates_snapshot",
        lambda: (cleaned.append("rates") or True, "removed"),
    )
    monkeypatch.setattr(codex_uninstall, "uninstall_skills", lambda: [])
    rc = codex_uninstall.run()
    assert cleaned == ["rates"]
    assert rc != 0


def test_b9_codex_failed_remove_is_error_not_skip(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def fail_remove(cmd, **kwargs):
        if cmd[2] == "get":
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        return subprocess.CompletedProcess(cmd, 1, "", "permission denied")

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=fail_remove, TimeoutExpired=subprocess.TimeoutExpired),
    )
    monkeypatch.setattr(codex_uninstall, "uninstall_skills", lambda: [])
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "fixture"))

    assert codex_uninstall.run() == 1
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    codex_row = next(r for r in receipt["operations"] if "Codex" in r["op"])
    assert codex_row["outcome"] == "fail"
