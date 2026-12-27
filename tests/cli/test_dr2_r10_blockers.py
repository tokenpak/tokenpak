# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 10 regression tests for Codex R10-B1..R10-B5 and R10-N1."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak.cli.commands import doctor, install, integrate, permissions, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    monkeypatch.setattr(doctor, "CANONICAL_PROXY_URL", PROXY_1)
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "fixture"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "fixture"))
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Codex R10-B1: backup disappearing DURING planning (after os.listdir,
#    before its first snapshot read) MUST still fail execution
# ---------------------------------------------------------------------------


def test_r10_b1_interval_backup_disappearing_during_planning_fails_hard_uninstall(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)

    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-plan-vanish.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_2)
    u2_bak = install._latest_settings_backup()
    assert u2_bak is not None

    tpk_home = isolated / ".tokenpak"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.yaml"
    cfg.write_text("port: 8766\n", encoding="utf-8")

    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    monkeypatch.setattr(
        uninstall, "_check_no_proxy", lambda: check_calls.append("check") or ("noop", "none")
    )
    monkeypatch.setattr(uninstall, "_remove_package", lambda *a, **kw: pkg_calls.append("remove"))

    # Delete u2_bak RIGHT AFTER os.listdir enumerates it and BEFORE its FIRST read during planning!
    real_is_file = Path.is_file
    unlinked = False

    def vanish_on_first_plan_check(self: Path) -> bool:
        nonlocal unlinked
        if self == u2_bak and not unlinked:
            unlinked = True
            u2_bak.unlink()
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", vanish_on_first_plan_check)

    before = settings.read_bytes()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert unlinked is True
    assert rc == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 2. Codex R10-B2: fallback _backup_envs() backups (timestamped & fixed-name)
#    deleted or modified between planning and execution MUST fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("chain_kind", ["hybrid_pinned_fallback", "unpinned_legacy"])
@pytest.mark.parametrize("backup_kind", ["timestamped", "fixed_legacy"])
@pytest.mark.parametrize("mutation", ["delete", "modify"])
def test_r10_b2_fallback_backup_deleted_or_modified_between_plan_and_exec_fails_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    chain_kind: str,
    backup_kind: str,
    mutation: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://u1-fallback.invalid", "KEEP": "yes"}}),
        encoding="utf-8",
    )
    seed_legacy_claude_route("install", PROXY_1)
    u1_bak = install._latest_settings_backup()
    assert u1_bak is not None
    if backup_kind == "fixed_legacy":
        fixed = settings.with_suffix(".json.bak")
        u1_bak.rename(fixed)
        u1_bak = fixed
    if chain_kind == "hybrid_pinned_fallback":
        install.configure_settings(proxy_url=PROXY_2)

    tpk_home = isolated / ".tokenpak"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.yaml"
    cfg.write_text("port: 8766\n", encoding="utf-8")

    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    monkeypatch.setattr(
        uninstall, "_check_no_proxy", lambda: check_calls.append("check") or ("noop", "none")
    )
    monkeypatch.setattr(uninstall, "_remove_package", lambda *a, **kw: pkg_calls.append("remove"))

    real_build_plan = uninstall._build_plan

    def mutate_after_plan(*args, **kwargs):
        res = real_build_plan(*args, **kwargs)
        if mutation == "delete":
            u1_bak.unlink()
        else:
            u1_bak.write_text(
                json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://evil-replaced.invalid"}}),
                encoding="utf-8",
            )
        return res

    monkeypatch.setattr(uninstall, "_build_plan", mutate_after_plan)

    before = settings.read_bytes()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc == 1
    assert settings.read_bytes() == before
    assert "evil-replaced.invalid" not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R10-B3: retained 5-field digest inside retired interval backup
#    MUST still detect tampering with the pinned original backup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("retire_op", ["permissions_set", "permissions_reset"])
def test_r10_b3_retired_five_field_interval_backup_enforces_retained_digest(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    retire_op: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "plan"}}),
        encoding="utf-8",
    )
    assert (
        integrate.run_integrate(
            Namespace(
                proxy_url=PROXY_1,
                apply=True,
                revert=False,
                client="claude-code",
                all=False,
                tier="strict",
                yes=True,
            )
        )
        == 0
    )
    orig_bak = install._latest_settings_backup()
    assert orig_bak is not None
    orig_bak_bytes = orig_bak.read_bytes()

    if retire_op == "permissions_set":
        assert permissions.apply_claude_tier("auto").ok is True
    else:
        assert permissions.reset_claude_tier().ok is True
    assert install._route_stamp(json.loads(settings.read_bytes())) is not None

    # Tamper with the original pinned backup after marker retirement!
    orig_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://evil-modified.invalid"}}),
        encoding="utf-8",
    )

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before
    assert "evil-modified.invalid" not in settings.read_text(encoding="utf-8")
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert orig_bak.name in receipt["operations"][0]["detail"]
    assert "modified" in receipt["operations"][0]["detail"].lower()

    # Restoring the unmodified original backup allows uninstall to succeed cleanly.
    orig_bak.write_bytes(orig_bak_bytes)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert len(stop_calls) == 1
    assert "ANTHROPIC_BASE_URL" not in json.loads(settings.read_bytes()).get("env", {})


# ---------------------------------------------------------------------------
# 4. Codex R10-B4: fresh `setup` pins routing provenance so temporary gateway
#    captured in a permission backup is NEVER reinstated on uninstall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("intervening_install", [False, True])
def test_r10_b4_fresh_setup_pins_provenance_so_temp_gw_tier_cannot_reinstate_u2(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    intervening_install: bool,
) -> None:
    """Exact 5-step Codex R10-B4 reproduction (direct uninstall & intervening install)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # 1. Configure Claude through fresh `setup` (no prior settings.json).
    setup.configure_claude_code(proxy_url=PROXY_1)
    assert install._route_stamp(json.loads(settings.read_bytes())) is not None

    # 2. Temporarily select U2.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-temp-setup.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Apply a persistent permission tier (creates backup containing U2).
    tier_res = permissions.apply_claude_tier("auto")
    assert tier_res.ok is True and tier_res.backup_path is not None
    perm_bak = Path(tier_res.backup_path)

    # 4. Restore the managed proxy manually.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    if intervening_install:
        install.configure_settings(proxy_url=PROXY_1)

    # 5. Soft uninstall MUST fail closed (NEVER reinstate u2-temp-setup.invalid!).
    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before
    assert "u2-temp-setup.invalid" not in settings.read_text(encoding="utf-8")
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert perm_bak.name in receipt["operations"][0]["detail"]


def test_r10_b4_fresh_setup_routed_tier_uninstalls_cleanly(isolated: Path) -> None:
    """Fresh setup + permissions tier while proxy active uninstalls cleanly with exit 0."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    setup.configure_claude_code(proxy_url=PROXY_1)
    assert permissions.apply_claude_tier("auto").ok is True

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(settings.read_bytes()) == {
        "env": {},
        "permissions": {"defaultMode": "bypassPermissions"},
    }


# ---------------------------------------------------------------------------
# 5. Codex R10-B5: Windows case-variant backup filenames (SETTINGS.JSON.BAK.2000)
# ---------------------------------------------------------------------------


def test_r10_b5_windows_case_variant_backup_filename_is_not_skipped(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)

    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-upper.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_2)
    u2_bak = install._latest_settings_backup()
    assert u2_bak is not None

    # Rename to uppercase SETTINGS.JSON.BAK.<stamp> (two-step rename for NTFS).
    upper_name = u2_bak.name.upper()
    tmp_name = u2_bak.with_name(f"{u2_bak.name}.tmp_rename")
    u2_bak.rename(tmp_name)
    upper_bak = u2_bak.with_name(upper_name)
    tmp_name.rename(upper_bak)

    monkeypatch.setattr(uninstall, "_is_windows", lambda: True)
    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert upper_name.lower() in receipt["operations"][0]["detail"].lower()

    # Also verify uppercase fixed-name SETTINGS.JSON.BAK is discovered in fallback scan.
    upper_legacy_dir = isolated / "legacy_case"
    upper_legacy_dir.mkdir()
    legacy_settings = upper_legacy_dir / "settings.json"
    legacy_settings.write_text("{}", encoding="utf-8")
    (upper_legacy_dir / "SETTINGS.JSON.BAK").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://legacy-upper.invalid"}}),
        encoding="utf-8",
    )
    fallback_envs = uninstall._backup_envs(legacy_settings)
    assert fallback_envs == [{"ANTHROPIC_BASE_URL": "https://legacy-upper.invalid"}]


# ---------------------------------------------------------------------------
# 6. Codex R10-N1: user-owned OPENAI_BASE_URL changed/removed after Claude-only
#    permissions backup MUST NOT block uninstall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["change_openai", "remove_openai", "remove_then_setup_openai"])
def test_r10_n1_user_owned_openai_base_url_changed_or_removed_after_claude_tier_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"OPENAI_BASE_URL": "https://user-oai.invalid", "KEEP": "yes"}}),
        encoding="utf-8",
    )

    # 1. Install Claude-only routing.
    install.configure_settings(proxy_url=PROXY_1)
    # 2. Apply permissions tier while Claude proxy active (captures user-oai.invalid).
    assert permissions.apply_claude_tier("auto").ok is True

    # 3. User modifies or removes their own unowned OPENAI_BASE_URL.
    live = json.loads(settings.read_bytes())
    if action == "change_openai":
        live["env"]["OPENAI_BASE_URL"] = "https://other-oai.invalid"
        settings.write_text(json.dumps(live), encoding="utf-8")
    elif action == "remove_openai":
        del live["env"]["OPENAI_BASE_URL"]
        settings.write_text(json.dumps(live), encoding="utf-8")
    else:
        del live["env"]["OPENAI_BASE_URL"]
        settings.write_text(json.dumps(live), encoding="utf-8")
        monkeypatch.setattr(setup, "detect_openai", lambda: True)
        setup.configure_claude_code(proxy_url=PROXY_1)

    # 4. Uninstall MUST succeed cleanly with exit 0!
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert restored["env"]["KEEP"] == "yes"
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["permissions"]["defaultMode"] == "bypassPermissions"
    if action == "change_openai":
        assert restored["env"]["OPENAI_BASE_URL"] == "https://other-oai.invalid"
    else:
        assert "OPENAI_BASE_URL" not in restored["env"]


def test_r10_n1_user_takes_over_openai_then_edits_again_after_tier_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User changing an already-user-owned OPENAI_BASE_URL again never blocks uninstall."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1)

    # User takes over OPENAI_BASE_URL, applies a tier, then edits OPENAI_BASE_URL again.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = "https://user-oai-1.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True

    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = "https://user-oai-2.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert restored["env"]["OPENAI_BASE_URL"] == "https://user-oai-2.invalid"
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert install._INSTALLED_OPENAI_BASE_URL_KEY not in restored["env"]
