# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 11 blocker regressions (R11-B1 through R11-B6)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak.cli.commands import install, integrate, permissions, setup, uninstall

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
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    return home


def _claude_integration() -> integrate.Integration:
    return next(i for i in integrate.INTEGRATIONS if i.key == "claude-code")


def _stub_hard_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], list[str], list[str], Path]:
    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []
    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.json"
    cfg.write_text('{"keep": true}', encoding="utf-8")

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
    return stop_calls, check_calls, pkg_calls, cfg


# ---------------------------------------------------------------------------
# 1. Codex R11-B1: integrate --revert must preserve routing provenance when
#    leaving a managed setup route active
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preexisting", [False, True])
def test_r11_b1_revert_preserves_setup_provenance_while_managed_route_remains_active(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preexisting: bool,
) -> None:
    """Exact Codex R11-B1 reproduction: fresh setup -> U2 -> tier -> default proxy -> revert -> uninstall."""
    settings = isolated / ".claude" / "settings.json"
    if preexisting:
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Configure Claude via setup (default proxy, no TOKENPAK_INSTALLED_BASE_URL).
    setup.configure_claude_code(proxy_url=PROXY_1)
    expected_stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert expected_stamp is not None

    # 2. Temporarily select U2.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Apply a persistent permission tier (creates backup containing U2 + route:<stamp>).
    assert permissions.apply_claude_tier("strict").ok is True

    # 4. Restore the managed proxy manually.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 5. Run integrate claude-code --revert.
    claude_integ = _claude_integration()
    rev = integrate._revert_integration(claude_integ)
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert install._route_stamp(after_revert) == expected_stamp

    # 6. Run soft uninstall — MUST fail closed and NEVER reinstate U2!
    stop_calls, _check_calls, _pkg_calls, _cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []


# ---------------------------------------------------------------------------
# 2. Codex R11-B2: newly appearing fallback backups between planning and
#    execution MUST fail closed (including from an initially empty backup set)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    ["unpinned_with_existing", "hybrid_pinned_fallback", "unpinned_empty", "pinned_route0_empty"],
)
def test_r11_b2_newly_appearing_backup_between_plan_and_exec_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if scenario == "unpinned_with_existing":
        settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
        seed_legacy_claude_route("install", PROXY_1)
        new_bak = settings.with_name("settings.json.bak.9999999999999999999")
    elif scenario == "hybrid_pinned_fallback":
        settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
        seed_legacy_claude_route("install", PROXY_1)
        (first_bak,) = list(settings.parent.glob("settings.json.bak.*"))
        first_ts = int(first_bak.suffix[1:])
        install.configure_settings(proxy_url=PROXY_2)
        modern_stamp = int(install._route_stamp(json.loads(settings.read_bytes())))
        # Create an intermediate older backup ts between first_ts and modern_stamp after planning.
        mid_ts = first_ts + 1
        assert mid_ts < modern_stamp or modern_stamp == first_ts + 1
        if mid_ts == modern_stamp:
            # Rename first_bak older to guarantee a strict gap before modern_stamp.
            older = settings.with_name(f"settings.json.bak.{first_ts - 10}")
            first_bak.rename(older)
            mid_ts = first_ts - 5
        new_bak = settings.with_name(f"settings.json.bak.{mid_ts}")
    elif scenario == "unpinned_empty":
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": PROXY_1,
                        install._INSTALLED_BASE_URL_KEY: PROXY_1,
                        "TOKENPAK_PROFILE": "hybrid",
                    }
                }
            ),
            encoding="utf-8",
        )
        new_bak = settings.with_name("settings.json.bak.200")
    else:
        # Fresh pinned route:0 with zero backups on disk.
        settings.unlink(missing_ok=True)
        setup.configure_claude_code(proxy_url=PROXY_1)
        assert install._route_stamp(json.loads(settings.read_bytes())) == "0"
        new_bak = settings.with_name("settings.json.bak.200")

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    real_build_plan = uninstall._build_plan

    def inject_new_backup_after_plan(*args, **kwargs):
        ops = real_build_plan(*args, **kwargs)
        new_bak.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U2}}), encoding="utf-8")
        return ops

    monkeypatch.setattr(uninstall, "_build_plan", inject_new_backup_after_plan)

    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R11-B3: live settings.json provenance swap (route:0 -> route:100),
#    disappearance, or appearance between planning and execution fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutation", ["swap_route0_to_route100", "delete_live", "create_live"])
def test_r11_b3_live_settings_change_or_disappearance_between_plan_and_exec_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    if mutation == "swap_route0_to_route100":
        setup.configure_claude_code(proxy_url=PROXY_1)
        assert install._route_stamp(json.loads(settings.read_bytes())) == "0"
        settings.with_name("settings.json.bak.100").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": U2}}), encoding="utf-8"
        )
    elif mutation == "delete_live":
        setup.configure_claude_code(proxy_url=PROXY_1)
    else:
        settings.parent.mkdir(parents=True, exist_ok=True)
        assert not settings.exists()

    real_build_plan = uninstall._build_plan

    def mutate_after_plan(*args, **kwargs):
        ops = real_build_plan(*args, **kwargs)
        if mutation == "swap_route0_to_route100":
            live = json.loads(settings.read_bytes())
            live["env"][install._INSTALLED_MODE_KEY] = "route:100"
            settings.write_text(json.dumps(live), encoding="utf-8")
        elif mutation == "delete_live":
            settings.unlink()
        else:
            settings.write_text(
                json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY_1}}), encoding="utf-8"
            )
        return ops

    monkeypatch.setattr(uninstall, "_build_plan", mutate_after_plan)

    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    if mutation == "swap_route0_to_route100":
        after = json.loads(settings.read_bytes())
        assert after["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 4. Codex R11-B4: single os.listdir() call derives both stamped and fixed-name
#    legacy backups so settings.json.bak cannot vanish between two listings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["unpinned_legacy", "hybrid_pinned"])
def test_r11_b4_single_listdir_and_fixed_name_backup_vanish_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_1)
    (stamped_bak,) = list(settings.parent.glob("settings.json.bak.*"))
    fixed_bak = settings.with_name("settings.json.bak")
    stamped_bak.rename(fixed_bak)

    if mode == "hybrid_pinned":
        install.configure_settings(proxy_url=PROXY_2)

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    real_listdir = os.listdir
    listdir_calls = 0

    def spy_listdir(path):
        nonlocal listdir_calls
        names = real_listdir(path)
        if Path(path) == settings.parent:
            listdir_calls += 1
            if listdir_calls == 1 and fixed_bak.exists():
                # Simulate removing settings.json.bak immediately after the first listing.
                fixed_bak.unlink()
        return names

    monkeypatch.setattr(os, "listdir", spy_listdir)

    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()

    # Also verify a clean run performs at most ONE os.listdir on settings.parent during planning
    # and ONE during execution (2 total, never 4+ split listings).
    fixed_bak.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    clean_calls = 0

    def count_listdir(path):
        nonlocal clean_calls
        if Path(path) == settings.parent:
            clean_calls += 1
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", count_listdir)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert clean_calls == 2
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == U1


# ---------------------------------------------------------------------------
# 5. Codex R11-B5: same-route reapplication after manual permission edit
#    preserves the 5-field backup digest across install and integrate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reapplier", ["install", "integrate"])
@pytest.mark.parametrize("recovery", ["uninstall", "revert"])
def test_r11_b5_same_route_reapply_after_manual_mode_edit_preserves_digest(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reapplier: str,
    recovery: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Tiered integration pins original backup with 5-field SHA-256 digest.
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    original_first_bytes = first_bak.read_bytes()

    # 2. User manually edits permissions.defaultMode.
    live = json.loads(settings.read_bytes())
    live["permissions"]["defaultMode"] = "plan"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Reapply the SAME unchanged route (retires 5-field marker -> route:<first_stamp>).
    if reapplier == "install":
        install.configure_settings(proxy_url=PROXY_1)
    else:
        assert integrate._apply_claude_code(PROXY_1).ok is True

    after_reapply = json.loads(settings.read_bytes())
    assert install._mode_record(after_reapply) is None
    assert install._route_stamp(after_reapply) == first_stamp

    # 4. Tamper with the original pinned backup.
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()

    if recovery == "uninstall":
        stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
        assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
        assert settings.read_bytes() == before
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
    else:
        rev = integrate._revert_integration(_claude_integration())
        assert rev.ok is False
        assert settings.read_bytes() == before

    # 5. Restoring authentic original backup allows clean recovery preserving user's "plan".
    first_bak.write_bytes(original_first_bytes)
    if recovery == "uninstall":
        assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    else:
        assert integrate._revert_integration(_claude_integration()).ok is True
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["env"]["KEEP"] == "yes"
    assert restored["permissions"]["defaultMode"] == "plan"


# ---------------------------------------------------------------------------
# 6. Codex R11-B6: integrate claude-code --revert enforces retained routing
#    digests independently of current permission ownership
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transition", ["permissions_set", "permissions_reset", "manual_edit"])
def test_r11_b6_surgical_revert_enforces_retained_digests_without_permission_ownership(
    isolated: Path, transition: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    original_first_bytes = first_bak.read_bytes()

    if transition == "permissions_set":
        assert permissions.apply_claude_tier("auto").ok is True
    elif transition == "permissions_reset":
        assert permissions.reset_claude_tier().ok is True
    else:
        live = json.loads(settings.read_bytes())
        live["permissions"]["defaultMode"] = "plan"
        settings.write_text(json.dumps(live), encoding="utf-8")

    # Tamper with the original pinned backup.
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()

    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is False
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")

    # Restore authentic backup -> revert succeeds cleanly.
    first_bak.write_bytes(original_first_bytes)
    rev_ok = integrate._revert_integration(_claude_integration())
    assert rev_ok.ok is True
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["env"]["KEEP"] == "yes"


def test_r11_b6_two_step_revert_enforces_retained_digests_on_each_step(isolated: Path) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    first_bytes = first_bak.read_bytes()

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True
    second_stamp = install._mode_record(json.loads(settings.read_bytes()))[2]
    second_bak = settings.with_name(f"settings.json.bak.{second_stamp}")
    second_bytes = second_bak.read_bytes()

    assert permissions.reset_claude_tier().ok is True

    # Tampering second backup blocks first revert.
    second_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert settings.read_bytes() == before

    # Restoring second backup and tampering first backup: first revert succeeds (to PROXY_1),
    # second revert MUST fail closed (never restoring tampered first_bak).
    second_bak.write_bytes(second_bytes)
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    assert integrate._revert_integration(_claude_integration()).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    before_second_revert = settings.read_bytes()
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert settings.read_bytes() == before_second_revert

    # Restoring authentic first backup lets second revert restore original cleanly.
    first_bak.write_bytes(first_bytes)
    assert integrate._revert_integration(_claude_integration()).ok is True
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["env"]["KEEP"] == "yes"
