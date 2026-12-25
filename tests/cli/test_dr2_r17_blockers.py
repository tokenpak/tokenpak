# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 17 blocker regressions (R17-B1 through R17-B4, teardown guard, unattended mode)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, integrate, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
U1 = "https://original-gw.invalid"
U2 = "https://temporary-gw.invalid"
ATTACKER = "https://attacker-gw.invalid"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(install, "PROXY_URL", PROXY_1)
    monkeypatch.setattr(install, "auto_detect_mode", lambda: "cli")
    monkeypatch.setattr(setup, "PROXY_URL", PROXY_1)
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", PROXY_1)
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    return home


def _claude_integration() -> integrate.Integration:
    return next(i for i in integrate.INTEGRATIONS if i.key == "claude-code")


def _stub_all_destructive_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], list[str], list[str], list[str], Path]:
    """Record EVERY destructive/mutating uninstall callback (including _teardown_codex)."""
    codex_calls: list[str] = []
    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []
    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.json"
    cfg.write_text('{"keep": true}', encoding="utf-8")

    monkeypatch.setattr(
        uninstall,
        "_teardown_codex",
        lambda: (codex_calls.append("codex"), ("done", "removed codex"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_stop_proxy",
        lambda: (stop_calls.append("stop"), ("done", "stopped"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_check_no_proxy",
        lambda: (check_calls.append("check"), ("done", "verified"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_remove_package",
        lambda receipt, pkg: pkg_calls.append(getattr(pkg, "text", "pkg")),
    )
    return codex_calls, stop_calls, check_calls, pkg_calls, cfg


# ---------------------------------------------------------------------------
# 1. Codex R17-B1 + Item 5: Revert must NOT conceal conflicting OpenAI history
#    across missing ownership / fallback boundary, and ZERO destructive
#    callbacks (including _teardown_codex) may run on fail-closed abort.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revert_count", [0, 1, 2])
def test_r17_b1_revert_does_not_conceal_conflicting_openai_history_and_skips_codex_teardown(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revert_count: int,
) -> None:
    """Exact Codex R17-B1 5-step reproduction (R12 setup, drop both OpenAI keys, revert 0/1/2)."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # 1. Round 12 setup (no TOKENPAK_INSTALLED_OPENAI_ROUTE), then select temp OpenAI U2.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 2. Integrate Claude with `auto` (backup captures U2).
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 3. Remove BOTH OpenAI URL and ownership keys.
    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Integrate Claude with `standard`, then restore managed OpenAI URL + ownership key.
    assert integrate._apply_claude_code(PROXY_2, tier="standard").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 5. Revert Claude 0, 1, or 2 times and hard-uninstall.
    for _ in range(revert_count):
        assert integrate._revert_integration(_claude_integration()).ok is True

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    companion_calls: list[str] = []
    extra_companion = uninstall.Companion(
        name="Extra",
        installed=lambda: True,
        remove=lambda: (companion_calls.append("extra"), 0)[1],
    )
    before = settings.read_bytes()
    baks_before = {p.name: p.read_bytes() for p in settings.parent.glob("settings.json.bak*")}

    assert (
        uninstall.run_uninstall(hard=True, yes=True, output_json=True, teardowns=(extra_companion,))
        == 1
    )
    assert settings.read_bytes() == before
    assert {p.name: p.read_bytes() for p in settings.parent.glob("settings.json.bak*")} == (
        baks_before
    )
    assert U2 not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert companion_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


def test_r17_b1_interval_temp_openai_gateway_behind_absent_setup_hop_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modern setup -> temp U2 -> Claude auto -> remove both OpenAI keys -> setup OpenAI -> uninstall."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 2. Codex R17-B2: Revert must verify EVERY surviving nonzero OpenAI digest
#    (including the first digest in a five-field OpenAI route marker) BEFORE
#    either atomic write or pre-retirement backup creation.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("drop_installed_base", [False, True])
def test_r17_b2_revert_verifies_all_five_field_openai_digests_before_write_or_backup(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, drop_installed_base: bool
) -> None:
    """Exact Codex R17-B2 reproduction: tamper ONLY first backup of a two-digest OpenAI receipt."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    # Create two genuine setup backups to build a valid five-field OpenAI route marker.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    first_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
    assert first_stamp is not None and first_stamp != "0"
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    first_hash = hashlib.sha256(first_bak.read_bytes()).hexdigest()

    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_2)
    second_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
    assert second_stamp is not None and second_stamp != first_stamp
    second_bak = settings.with_name(f"settings.json.bak.{second_stamp}")
    second_hash = hashlib.sha256(second_bak.read_bytes()).hexdigest()

    # Apply Claude `auto` and attach the valid two-digest five-field OpenAI route receipt.
    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    live = json.loads(settings.read_bytes())
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = (
        f"route:{second_stamp}:{second_hash}:{first_stamp}:{first_hash}"
    )
    if drop_installed_base:
        live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Tamper ONLY the first backup (leaving the second backup intact).
    tampered = json.loads(first_bak.read_bytes())
    tampered["env"]["OPENAI_BASE_URL"] = ATTACKER
    first_bak.write_text(json.dumps(tampered), encoding="utf-8")

    before = settings.read_bytes()
    baks_before = sorted(p.name for p in settings.parent.glob("settings.json.bak.*"))
    res = integrate._revert_integration(_claude_integration())
    assert res.ok is False
    assert settings.read_bytes() == before
    assert json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "bypassPermissions"
    # Zero pre-retirement backup created on failure in either branch!
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak.*")) == baks_before


# ---------------------------------------------------------------------------
# 3. Codex R17-B3: Genuine dual-channel stamp-only R13 history MUST NOT leave
#    an unverified stamp-only OpenAI receipt able to restore a tampered backup.
# ---------------------------------------------------------------------------


def test_r17_b3_genuine_dual_channel_stamp_only_r13_history_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R17-B3 reproduction: R13 stamp-only Claude+OpenAI -> auto -> temp U2 -> revert."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Simulate genuine Round 13 setup: stamp-only receipts on BOTH channels (NO digests).
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    orig_stamp = install._openai_route_stamp(live)
    assert orig_stamp is not None and orig_stamp != "0"
    live["env"][install._INSTALLED_MODE_KEY] = f"route:{orig_stamp}"
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{orig_stamp}"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 2. Apply current Claude `auto` integration (creates a newer backup holding stamp-only R13).
    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True

    # 3. Select temporary OpenAI gateway U2 and attempt Claude revert.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    before_revert = settings.read_bytes()
    res = integrate._revert_integration(_claude_integration())
    # Must refuse automatic recovery fail-closed because no verified digest
    # exists for the surviving stamp-only OpenAI backup!
    assert res.ok is False
    assert settings.read_bytes() == before_revert


# ---------------------------------------------------------------------------
# 4. Codex R17-B4: Clean endpoint reconfiguration (deleting ONLY OPENAI_BASE_URL
#    or ONLY ANTHROPIC_BASE_URL and rerunning setup) must uninstall cleanly (exit 0).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("removed_key", ["OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"])
@pytest.mark.parametrize("proxy_url", [PROXY_1, PROXY_2])
@pytest.mark.parametrize("start_existing", [False, True])
def test_r17_b4_clean_endpoint_reconfiguration_uninstalls_cleanly(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    removed_key: str,
    proxy_url: str,
    start_existing: bool,
) -> None:
    """Exact Codex R17-B4 reproduction: setup -> delete one URL -> rerun setup -> uninstall."""
    settings = isolated / ".claude" / "settings.json"
    if start_existing:
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    setup.configure_claude_code(proxy_url=proxy_url, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(removed_key, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    setup.configure_claude_code(proxy_url=proxy_url, openai_proxy_url=PROXY_1)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in final_doc.get("env", {})
    assert "OPENAI_BASE_URL" not in final_doc.get("env", {})
    if start_existing:
        assert final_doc["env"]["KEEP"] == "yes"


# ---------------------------------------------------------------------------
# 5. Delivery Monitor Item 7 (9211c30d / R12-N1): Unattended mode detection
#    enabled (os.isatty(0) == False -> auto_detect_mode() == "cron") works
#    safely and deterministically across install, integrate, revert, uninstall.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reapplier", ["install_auto", "install_default_cli", "integrate"])
@pytest.mark.parametrize("recovery", ["uninstall", "revert"])
def test_unattended_mode_detection_install_and_recovery_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reapplier: str,
    recovery: str,
) -> None:
    """Verify install/integrate/revert/uninstall with real unattended auto_detect_mode() enabled."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(install, "PROXY_URL", PROXY_1)
    # Explicitly simulate non-TTY unattended stdin WITHOUT overriding auto_detect_mode().
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    assert install.auto_detect_mode() == "cron"

    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Tiered integration in unattended mode selects cron -> aggressive profile.
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    live = json.loads(settings.read_bytes())
    assert live["env"]["TOKENPAK_PROFILE"] == install.MODE_PROFILE_MAP["cron"]
    first_stamp = install._mode_record(live)[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    original_first_bytes = first_bak.read_bytes()

    # 2. User manually edits permissions.defaultMode.
    live["permissions"]["defaultMode"] = "plan"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Reapply via unattended auto-detect, default CLI install, or integrate.
    if reapplier == "install_auto":
        install.configure_settings(mode=None, proxy_url=PROXY_1)
        assert install._route_stamp(json.loads(settings.read_bytes())) == first_stamp
    elif reapplier == "install_default_cli":
        install.configure_settings(proxy_url=PROXY_1)
    else:
        assert integrate._apply_claude_code(PROXY_1).ok is True
        assert install._route_stamp(json.loads(settings.read_bytes())) == first_stamp

    # 4. Tamper the original pinned backup -> MUST fail closed on BOTH uninstall and revert!
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()
    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )

    if recovery == "uninstall":
        assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
        assert settings.read_bytes() == before
        assert codex_calls == []
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
    else:
        if reapplier == "install_default_cli":
            # Profile switch created an intact intermediate step (T2 -> T1):
            # revert 1 undoes the intact profile-switch step, and revert 2 MUST
            # fail closed on the tampered first_bak (matching R11-B6/R12-B6).
            assert integrate._revert_integration(_claude_integration()).ok is True
            before_step2 = settings.read_bytes()
            assert integrate._revert_integration(_claude_integration()).ok is False
            assert settings.read_bytes() == before_step2
        else:
            assert integrate._revert_integration(_claude_integration()).ok is False
            assert settings.read_bytes() == before

    # 5. Restore the original pinned backup -> clean recovery succeeds and preserves user's edit!
    first_bak.write_bytes(original_first_bytes)
    if recovery == "uninstall":
        assert uninstall.run_uninstall(soft=True, output_json=True) == 0
        final_doc = json.loads(settings.read_bytes())
        assert final_doc["env"] == {"KEEP": "yes"}
        assert final_doc["permissions"]["defaultMode"] == "plan"
    else:
        assert integrate._revert_integration(_claude_integration()).ok is True
        final_doc = json.loads(settings.read_bytes())
        assert final_doc["env"] == {"KEEP": "yes"}
        assert final_doc["permissions"]["defaultMode"] == "plan"
