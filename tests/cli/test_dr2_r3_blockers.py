# SPDX-License-Identifier: Apache-2.0
"""Failing-first regression tests for DR-2 Round 3 findings (R3-1..R3-3, R3-B1..R3-B6, notes)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _offline_repair as repair
from tokenpak import _repair_inventory as inventory_mod
from tokenpak.cli.commands import install, integrate, permissions
from tokenpak.companion.codex import launcher as codex_launcher
from tokenpak.companion.codex import mcp_config as codex_mcp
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
# 1. Claude R3-1: stale mode retirement without UnboundLocalError on bak
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("second_tier", [None, "standard"])
def test_r3_1_reapply_after_manual_mode_edit_retires_stale_record_cleanly(
    isolated: Path, second_tier: str | None
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[2]

    # User manually edits permissions.defaultMode to acceptEdits (matching tier="standard").
    edited = json.loads(settings.read_bytes())
    edited["permissions"]["defaultMode"] = "acceptEdits"
    settings.write_text(json.dumps(edited), encoding="utf-8")

    # Reapply with same proxy (no tier OR tier matching the user's new mode):
    # mode_retired=True, needs_advance=False — must NOT raise UnboundLocalError on bak.
    res = integrate._apply_claude_code(PROXY_1, tier=second_tier)
    assert res.ok is True
    assert res.error is None
    after = json.loads(settings.read_bytes())
    assert after["permissions"]["defaultMode"] == "acceptEdits"
    assert install._mode_record(after) is None
    assert install._route_stamp(after) == first_stamp


# ---------------------------------------------------------------------------
# 2. Claude R3-2 + Codex R3-B1: single-lock CAS across revert fallback & restore_backup
# ---------------------------------------------------------------------------


def test_r3_b1_claude_revert_holds_single_lock_across_surgical_and_fallback(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    # Seed a legacy routing-only backup where _surgical_revert_claude_code returns None
    # on an empty {} target so the full-copy fallback runs.
    routed_backup = {
        "env": {
            "ANTHROPIC_BASE_URL": PROXY_1,
            install._INSTALLED_BASE_URL_KEY: PROXY_1,
            "TOKENPAK_PROFILE": "balanced",
        }
    }
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps(routed_backup), encoding="utf-8"
    )
    settings.write_text("{}", encoding="utf-8")

    intervening = b'{"theme": "concurrent-user-edit"}\n'
    lock_acquisitions = 0
    real_lock = install._claude_settings_lock

    from contextlib import contextmanager

    @contextmanager
    def counting_lock(path=None):
        nonlocal lock_acquisitions
        lock_acquisitions += 1
        with real_lock(path):
            yield

    monkeypatch.setattr(install, "_claude_settings_lock", counting_lock)

    # Inject an intervening edit right after _surgical_revert_claude_code returns None.
    real_surgical = integrate._surgical_revert_claude_code

    def surgical_with_intervening_edit(*args, **kwargs):
        result = real_surgical(*args, **kwargs)
        if result is None:
            settings.write_bytes(intervening)
        return result

    monkeypatch.setattr(integrate, "_surgical_revert_claude_code", surgical_with_intervening_edit)

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False
    assert lock_acquisitions == 1
    assert settings.read_bytes() == intervening


def test_r3_b1_restore_backup_performs_cas_and_supports_already_locked(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b'{"version": 1}\n')
    bak = settings.with_name("settings.json.bak.1000")
    bak.write_bytes(b'{"version": 0}\n')

    # (a) Concurrent edit during restore_backup staging must abort via CAS without clobbering.
    intervening = b'{"version": 2, "user": true}\n'
    real_copyfile = install.shutil.copyfile

    def edit_during_copy(src, dst, *args, **kwargs):
        real_copyfile(src, dst, *args, **kwargs)
        settings.write_bytes(intervening)

    monkeypatch.setattr(install.shutil, "copyfile", edit_during_copy)
    with pytest.raises(install._SettingsChangedError):
        install.restore_backup(bak)
    assert settings.read_bytes() == intervening

    # (b) _restore_backup_atomic called while _claude_settings_lock is already held succeeds with _already_locked=True.
    monkeypatch.setattr(install.shutil, "copyfile", real_copyfile)
    with install._claude_settings_lock(settings):
        assert install._restore_backup_atomic(bak, _already_locked=True) is True
    assert settings.read_bytes() == bak.read_bytes()


# ---------------------------------------------------------------------------
# 3. Claude R3-3 + Codex R3-B2: legacy routing provenance vs permission ownership & fallback guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_record", ["default:1000", "default:1000:1000"])
def test_r3_b2_legacy_record_pins_referenced_backup_over_unrelated_newer_backup(
    isolated: Path, legacy_record: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    # .1000 is the true pre-install backup (original user gateway).
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://original-gw.invalid"}}),
        encoding="utf-8",
    )
    # .2000 is an unrelated newer backup that MUST NOT be selected.
    settings.with_name("settings.json.bak.2000").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://unrelated-gw.invalid"}}),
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

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is True
    after = json.loads(settings.read_bytes())
    assert after["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"
    assert after["permissions"]["defaultMode"] == "default"
    assert any("ownership is unknown" in c for c in rev.changes)


@pytest.mark.parametrize("legacy_record", ["default:1000", "default:1000:1000"])
def test_r3_b2_legacy_record_identical_reapply_preserves_record_and_creates_no_backup(
    isolated: Path, legacy_record: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8"
    )
    profile = install.MODE_PROFILE_MAP[install.auto_detect_mode()]
    initial = {
        "env": {
            "ANTHROPIC_BASE_URL": PROXY_1,
            install._INSTALLED_BASE_URL_KEY: PROXY_1,
            "TOKENPAK_PROFILE": profile,
            install._INSTALLED_MODE_KEY: legacy_record,
        },
        "permissions": {"defaultMode": "default"},
    }
    raw = json.dumps(initial).encode("utf-8")
    settings.write_bytes(raw)

    res = integrate._apply_claude_code(PROXY_1, tier="strict")
    assert res.ok is True
    assert settings.read_bytes() == raw
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak*")) == [
        "settings.json.bak.1000"
    ]
    assert "ownership is unknown" in res.permission_warning

    # One revert removes routing using .1000 while keeping defaultMode for manual review.
    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is True
    after = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in after.get("env", {})
    assert after["permissions"]["defaultMode"] == "default"


@pytest.mark.parametrize("legacy_record", ["default:1000", "default:1000:1000"])
def test_r3_b2_legacy_record_missing_referenced_backup_fails_with_warning(
    isolated: Path, legacy_record: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    raw = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_1,
                install._INSTALLED_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_MODE_KEY: legacy_record,
            },
            "permissions": {"defaultMode": "default"},
        }
    ).encode("utf-8")
    settings.write_bytes(raw)

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False
    assert "settings.json.bak.1000" in (rev.error or "")
    assert "ownership is unknown" in (rev.error or "")
    assert settings.read_bytes() == raw


def test_r3_3_full_copy_fallback_refuses_unverified_backup_with_mode_record_or_permissions(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    tampered_bak = settings.with_name("settings.json.bak.1000")
    tampered_bak.write_text(
        json.dumps(
            {
                "env": {install._INSTALLED_MODE_KEY: "default:1000"},
                "permissions": {"defaultMode": "bypassPermissions"},
            }
        ),
        encoding="utf-8",
    )
    settings.write_text("{}", encoding="utf-8")

    # Force surgical revert to return None while supplying validated backup bytes so
    # we directly exercise the full-copy fallback's mode/permissions rejection guard.
    def fake_surgical(*args, _validated_backup_out=None, **kwargs):
        if _validated_backup_out is not None:
            raw = tampered_bak.read_bytes()
            _validated_backup_out.append((raw, json.loads(raw)))
        return None

    monkeypatch.setattr(integrate, "_surgical_revert_claude_code", fake_surgical)

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False
    assert rev.error == "manual_review"
    assert json.loads(settings.read_bytes()) == {}


# ---------------------------------------------------------------------------
# 4. Codex R3-B3 + Claude Note 7: interrupted repair consistency & _original_backup ValueError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "recorded_changes", "recorded_unresolved"),
    [
        ("routes_still_installed", 0, 0),
        ("edited_route_unresolved", 1, 0),
    ],
)
def test_r3_b3_interrupted_repair_rejects_inconsistent_counts_and_retains_evidence(
    isolated: Path, case: str, recorded_changes: int, recorded_unresolved: int
) -> None:
    conf = isolated / ".aider.conf.yml"
    prior = b"# mine\nmodel: sonnet\n"
    conf.write_bytes(prior)
    assert integrate._apply_aider(PROXY_1).ok
    target, receipt = repair._paths("aider")
    meta = json.loads(receipt.read_bytes())

    if case == "routes_still_installed":
        # Both Aider routes remain installed in target.
        current = target.read_bytes()
    else:
        # Remove openai route, leave Anthropic route user-edited (1 unresolved item).
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
        edited_lines = [
            'set-env: ["ANTHROPIC_API_BASE=https://user-choice.invalid"]\n'
            if line.startswith("set-env:")
            else line
            for line in lines
            if not line.startswith("openai-api-base:")
        ]
        current = "".join(edited_lines).encode("utf-8")
        target.write_bytes(current)

    inconsistent = {
        **{k: v for k, v in meta.items() if k != "state"},
        "state": "repairing",
        "input": meta["after"],
        "result": repair._hash(current),
        "changes": recorded_changes,
        "unresolved": recorded_unresolved,
    }
    raw_inconsistent = repair._json(inconsistent)
    receipt.write_bytes(raw_inconsistent)

    with pytest.raises(ValueError):
        repair._plan("aider")

    # Recovery evidence must stay preserved — never overwritten with "restored"!
    assert receipt.read_bytes() == raw_inconsistent


def test_r3_note7_original_backup_raises_value_error_on_missing_or_bad_backup_field(
    isolated: Path,
) -> None:
    target = isolated / ".aider.conf.yml"
    with pytest.raises(ValueError):
        repair._original_backup(target, {"before": repair._hash(b"")})
    with pytest.raises(ValueError):
        repair._original_backup(target, {"backup": 123, "before": repair._hash(b"")})


# ---------------------------------------------------------------------------
# 5. Codex R3-B4: reject non-string/null permissions.defaultMode before backup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_mode", [None, "", "   ", 123, []])
def test_r3_b4_invalid_default_mode_rejected_before_backup_on_integrate_and_permissions(
    isolated: Path, bad_mode: object
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    raw = json.dumps({"env": {"KEEP": "yes"}, "permissions": {"defaultMode": bad_mode}}).encode()
    settings.write_bytes(raw)

    res = integrate._apply_claude_code(PROXY_1, tier="auto")
    assert res.ok is False
    assert res.backup_path is None
    assert settings.read_bytes() == raw
    assert list(settings.parent.iterdir()) == [settings]

    perm_res = permissions.apply_claude_tier("auto")
    assert perm_res.ok is False
    assert perm_res.backup_path is None
    assert settings.read_bytes() == raw
    assert list(settings.parent.iterdir()) == [settings]


# ---------------------------------------------------------------------------
# 6. Codex R3-B5 + Claude Note 9: receipt-only Codex routing, attached -c perms, Windows --
# ---------------------------------------------------------------------------


def test_r3_b5_receipt_only_codex_routing_checks_default_home_when_codex_home_unset(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    default_codex = isolated / ".codex"
    default_codex.mkdir(parents=True, exist_ok=True)
    (default_codex / "config.toml").write_text(
        'model_provider = "enterprise"\n\n'
        '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: pytest.fail("must not probe")
    )
    # Direct call with CODEX_HOME unset & config_path=None must inspect default ~/.codex/config.toml.
    argv, routed = codex_launcher._with_tokenpak_proxy_route(["exec", "hi"])
    assert routed is False
    assert argv == ["exec", "hi"]


def test_r3_b5_attached_short_c_permission_override_suppresses_launcher_default() -> None:
    # Attached -capproval_policy=on-request must suppress stored full-bypass / approval-bypass.
    argv, flags, skip_reason, _mode = codex_launcher._apply_launcher_mode(
        ["-capproval_policy=on-request", "exec", "hi"],
        "full-bypass",
    )
    assert flags == ()
    assert skip_reason is not None
    assert argv == ["-capproval_policy=on-request", "exec", "hi"]

    argv2, flags2, skip_reason2, _mode2 = codex_launcher._apply_launcher_mode(
        ["-csandbox_mode=read-only", "exec", "hi"],
        "sandbox-bypass",
    )
    assert flags2 == ()
    assert skip_reason2 is not None
    assert argv2 == ["-csandbox_mode=read-only", "exec", "hi"]

    # Attached -c AFTER `--` is a literal argument, NOT a config override!
    argv3, flags3, skip_reason3, _mode3 = codex_launcher._apply_launcher_mode(
        ["exec", "--", "-capproval_policy=on-request"],
        "approval-bypass",
    )
    assert skip_reason3 is None
    assert flags3 == codex_launcher._APPROVAL_ARGS
    assert argv3[:2] == list(codex_launcher._APPROVAL_ARGS)


def test_r3_note9_windows_split_overrides_stops_at_double_dash_with_attached_c() -> None:
    overrides, forwarded = codex_win_launcher.split_overrides(
        ["-cmodel_provider=corp", "exec", "--", "-cmodel_provider=literal"]
    )
    assert overrides == ["-cmodel_provider=corp"]
    assert forwarded == ["exec", "--", "-cmodel_provider=literal"]
    assert codex_win_launcher._has_terminal_title_override(["-ctui.terminal_title=[]"]) is True
    assert (
        codex_win_launcher._has_terminal_title_override(["exec", "--", "-ctui.terminal_title=[]"])
        is False
    )


# ---------------------------------------------------------------------------
# 7. Codex R3-B6 + Claude Note 6: server-specific MCP absence, post-remove verify, CWD hijack
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Error: No MCP server named 'tokenpak-companion' found.", codex_mcp.MCP_STATUS_ABSENT),
        ("No MCP server named 'different' found", codex_mcp.MCP_STATUS_UNAVAILABLE),
        ("tokenpak-companion: configuration directory not found", codex_mcp.MCP_STATUS_UNAVAILABLE),
    ],
)
def test_r3_b6_mcp_absence_requires_exact_server_specific_diagnostic(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, stderr: str, expected: str
) -> None:
    def run(cmd, **kwargs):
        if cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        return subprocess.CompletedProcess(cmd, 1, "", "list unavailable")

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "/usr/bin/codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._query_registration(isolated / ".codex") == expected


def test_r3_b6_post_remove_unreadable_config_reports_unavailable_not_removed(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    codex_home = isolated / ".codex"
    codex_home.mkdir(parents=True)
    cfg = codex_home / "config.toml"

    def run(cmd, **kwargs):
        if cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        if cmd[1:3] == ["mcp", "remove"]:
            # Corrupt config.toml so post-remove verification cannot read it!
            cfg.write_text("[mcp_servers\nbroken toml", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(cmd)

    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "/usr/bin/codex")
    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._unregister_status(codex_home) == codex_mcp.MCP_STATUS_UNAVAILABLE
    assert "not checked" in capsys.readouterr().err.lower()


def test_r3_note6_windows_codex_executable_ignores_planted_cwd_shim(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = isolated / "untrusted_repo"
    work.mkdir()
    planted = work / "codex.cmd"
    planted.write_text("@echo evil\n", encoding="utf-8")
    monkeypatch.chdir(work)
    monkeypatch.setattr(codex_mcp, "_is_windows", lambda: True)
    monkeypatch.setenv("PATH", str(isolated / "empty_bin"))
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: str(planted))

    # Must refuse the CWD-planted shim rather than executing it!
    assert codex_mcp._codex_executable() is None
    assert codex_mcp._query_registration(isolated / ".codex") == codex_mcp.MCP_STATUS_UNAVAILABLE


# ---------------------------------------------------------------------------
# 8. Claude Notes 1, 2 + test gaps: lock safety, relative XDG_CONFIG_HOME, valid deleted Cursor restored
# ---------------------------------------------------------------------------


def test_r3_note1_lock_rejects_symlink_dir_wrong_owner_and_hardlink(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}", encoding="utf-8")

    # (a) Root-owned ~/.cache parent (0o755) is allowed, while wrong-owner locks subdir is rejected.
    lock_dir = isolated / ".cache" / "tokenpak" / "locks"
    lock_dir.mkdir(parents=True)
    if os.name != "nt":
        os.chmod(lock_dir, 0o700)
    real_lstat = Path.lstat

    def fake_parent_root_owner(self):
        st = real_lstat(self)
        if self == isolated / ".cache":
            return os.stat_result(
                (0o40755, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, 0, 0, 0)
            )
        if self == isolated / ".cache" / "tokenpak":
            return os.stat_result(
                (0o40755, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, 0, 0, 0)
            )
        if self == lock_dir:
            return os.stat_result(
                (0o40700, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        return st

    monkeypatch.setattr(install, "_geteuid", lambda: 1000)
    monkeypatch.setattr(Path, "lstat", fake_parent_root_owner)
    assert install._claude_lock_dir() == lock_dir

    # Wrong owner on locks subdir itself MUST fail even when parents are root-owned.
    monkeypatch.setattr(install, "_geteuid", lambda: 2000)
    with pytest.raises(install._SettingsChangedError, match="not owned"):
        install._claude_lock_dir()

    # (b) Symlink locks directory MUST fail.
    def fake_symlink_locks(self):
        st = real_lstat(self)
        if self == lock_dir:
            return os.stat_result((0o120755, st.st_ino, st.st_dev, 1, 2000, 2000, 0, 0, 0, 0))
        return st

    monkeypatch.setattr(Path, "lstat", fake_symlink_locks)
    with pytest.raises(install._SettingsChangedError, match="Unsafe lock directory"):
        install._claude_lock_dir()

    # (c) Hard-linked lock file (st_nlink > 1) MUST fail.
    monkeypatch.setattr(Path, "lstat", real_lstat)
    monkeypatch.setattr(install, "_geteuid", lambda: None)
    with install._claude_settings_lock(settings):
        pass
    [lock_file] = list(lock_dir.glob("claude-settings-*.lock"))
    os.link(lock_file, isolated / "extra-hardlink.lock")
    with pytest.raises(install._SettingsChangedError, match="Unsafe lock file"):
        with install._claude_settings_lock(settings):
            pass


def test_r3_note2_relative_xdg_config_home_is_ignored_per_xdg_spec(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inventory_mod.sys, "platform", "linux")
    monkeypatch.chdir(isolated)
    rel_cfg = isolated / "rel_xdg" / "Cursor" / "User" / "settings.json"
    rel_cfg.parent.mkdir(parents=True)
    rel_cfg.write_bytes(b'{"editor.fontSize": 14}\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel_xdg")

    # Per XDG Base Directory Spec, relative XDG_CONFIG_HOME must be ignored.
    assert inventory_mod.cursor_settings_path() is None


def test_r3_gap_valid_canonical_restored_receipt_with_deleted_cursor_target_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor_path = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    _, receipt_path = repair._paths("cursor", target=cursor_path)
    receipt_path.write_bytes(
        repair._json({"client": "cursor", "state": "restored", "current": "a" * 64})
    )
    monkeypatch.setattr(
        integrate,
        "_latest_file_backup",
        lambda _p: pytest.fail("_latest_file_backup must not run for valid restored receipt"),
    )

    rev = integrate._revert_integration(integrate._find("cursor"))
    assert rev.ok is True
    assert not cursor_path.exists()
