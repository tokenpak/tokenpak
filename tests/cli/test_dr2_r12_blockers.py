# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 12 blocker regressions (R12-B1 through R12-B6)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak.cli.commands import install, integrate, permissions, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
OPENAI_PROXY = "http://127.0.0.1:8766"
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
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", OPENAI_PROXY)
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
# 1. Codex R12-B1: revert preserves provenance for ANY surviving managed route
#    (legacy default-proxy setup AND managed OpenAI with original "" / null)
# ---------------------------------------------------------------------------


def test_r12_b1_legacy_default_proxy_setup_then_integrate_temp_u2_revert_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R12-B1(a) reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Legacy default-proxy setup (no route stamp, no TOKENPAK_INSTALLED_BASE_URL).
    seed_legacy_claude_route("setup", PROXY_1)

    # 2. Modern integration over the legacy default-proxy setup.
    assert integrate._apply_claude_code(PROXY_1).ok is True

    # 3. Temporary gateway selection + permission change + restore managed proxy.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Revert Claude integration -> default proxy stays active; provenance MUST survive!
    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert install._route_stamp(after_revert) is not None

    # 5. Soft uninstall MUST fail closed and NEVER reinstate U2!
    stop_calls, _check_calls, _pkg_calls, _cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []


@pytest.mark.parametrize("orig_openai", ["", None])
def test_r12_b1_managed_openai_survives_revert_when_original_was_empty_or_null(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orig_openai: str | None,
) -> None:
    """Exact Codex R12-B1(b) reproduction: original OPENAI_BASE_URL was '' or null."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"OPENAI_BASE_URL": orig_openai, "KEEP": "yes"}}), encoding="utf-8"
    )

    # Setup adds both Claude (custom proxy -> has _INSTALLED_BASE_URL_KEY) and OpenAI.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=OPENAI_PROXY)

    # Temporarily select U2 on OpenAI, apply tier, restore OpenAI proxy.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = OPENAI_PROXY
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Revert Claude integration -> Claude route removed, OpenAI stays active with its provenance!
    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in after_revert["env"]
    assert after_revert["env"]["OPENAI_BASE_URL"] == OPENAI_PROXY
    assert install._openai_route_stamp(after_revert) is not None

    # Uninstall MUST fail closed and NEVER reinstate U2!
    stop_calls, _check_calls, _pkg_calls, _cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []


# ---------------------------------------------------------------------------
# 2. Codex R12-B2: clean fresh setup -> setup+OpenAI -> revert -> uninstall
#    MUST succeed cleanly with exit 0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("claude_proxy", [PROXY_1, PROXY_2])
def test_r12_b2_clean_setup_then_setup_openai_then_revert_then_uninstall_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, claude_proxy: str
) -> None:
    """Exact Codex R12-B2 4-step reproduction (default and custom Claude proxy)."""
    settings = isolated / ".claude" / "settings.json"

    # 1. Fresh setup (Claude only).
    setup.configure_claude_code(proxy_url=claude_proxy, openai_proxy_url=OPENAI_PROXY)

    # 2. Setup again with OpenAI detection enabled.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=claude_proxy, openai_proxy_url=OPENAI_PROXY)
    after_openai_stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert after_openai_stamp is not None and after_openai_stamp != "0"

    # 3. Revert Claude integration.
    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["OPENAI_BASE_URL"] == OPENAI_PROXY
    assert install._openai_route_stamp(after_revert) == after_openai_stamp

    # 4. Soft uninstall MUST succeed cleanly with exit 0!
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored.get("env", {})
    assert "OPENAI_BASE_URL" not in restored.get("env", {})
    assert install._INSTALLED_MODE_KEY not in restored.get("env", {})


def test_r12_b2_tiered_integrate_then_setup_openai_then_revert_preserves_perm_ownership(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reverting when OpenAI survives unreverted does not discard active tier ownership."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="strict").ok is True
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=OPENAI_PROXY)

    assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert install._mode_evidence(after_revert) is not None
    assert after_revert["env"]["OPENAI_BASE_URL"] == OPENAI_PROXY

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert restored == {"env": {"KEEP": "yes"}}


# ---------------------------------------------------------------------------
# 3. Codex R12-B3: malformed fallback backup disappearing during read_bytes()
#    OR mutating malformed bytes between planning and execution fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["unpinned_legacy", "hybrid_pinned"])
def test_r12_b3_malformed_fallback_disappearing_during_exec_read_bytes_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_1)
    (good_bak,) = list(settings.parent.glob("settings.json.bak.*"))
    bad_bak = settings.with_name(f"settings.json.bak.{int(good_bak.suffix[1:]) - 1}")
    bad_bak.write_bytes(b"{not-valid-json")

    if mode == "hybrid_pinned":
        install.configure_settings(proxy_url=PROXY_2)

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    real_read_bytes = Path.read_bytes
    bad_reads = 0

    def vanish_during_second_read(self: Path) -> bytes:
        nonlocal bad_reads
        if self == bad_bak:
            bad_reads += 1
            if bad_reads >= 2 and bad_bak.exists():
                bad_bak.unlink()
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", vanish_during_second_read)

    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


def test_r12_b3_malformed_fallback_mutating_bytes_between_plan_and_exec_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_1)
    (good_bak,) = list(settings.parent.glob("settings.json.bak.*"))
    bad_bak = settings.with_name(f"settings.json.bak.{int(good_bak.suffix[1:]) - 1}")
    bad_bak.write_bytes(b"{corrupt-v1")

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    real_build_plan = uninstall._build_plan

    def mutate_bad_bak(*args, **kwargs):
        ops = real_build_plan(*args, **kwargs)
        bad_bak.write_bytes(b"{corrupt-v2")
        return ops

    monkeypatch.setattr(uninstall, "_build_plan", mutate_bad_bak)

    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 4. Codex R12-B4: absent settings.json check MUST execute under shared lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("race", ["lock_held_by_setup", "setup_commits_before_lock_acquired"])
def test_r12_b4_absent_settings_check_acquires_shared_lock_before_noop(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    assert not settings.exists()

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    lock_entered = False
    real_lock = install._claude_settings_lock

    if race == "lock_held_by_setup":

        @contextmanager
        def contended_lock(path=None):
            nonlocal lock_entered
            lock_entered = True
            raise install._SettingsChangedError(
                "Claude Code settings.json is being modified by another TokenPak process; "
                "no changes were written."
            )
            yield  # pragma: no cover

        monkeypatch.setattr(install, "_claude_settings_lock", contended_lock)
    else:

        @contextmanager
        def setup_commits_then_unlocks(path=None):
            nonlocal lock_entered
            lock_entered = True
            if not settings.exists():
                settings.parent.mkdir(parents=True, exist_ok=True)
                settings.write_text(
                    json.dumps(
                        {
                            "env": {
                                "ANTHROPIC_BASE_URL": PROXY_1,
                                install._INSTALLED_MODE_KEY: "route:0",
                            }
                        }
                    ),
                    encoding="utf-8",
                )
            with real_lock(path):
                yield

        monkeypatch.setattr(install, "_claude_settings_lock", setup_commits_then_unlocks)

    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert lock_entered is True
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 5. Codex R12-B5: surgical revert preserves distinguishing ownership record
#    for a user-selected default loopback endpoint (9766 -> manual 8766)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user_loopback", ["http://127.0.0.1:8766", "http://LOCALHOST:8766/"])
def test_r12_b5_revert_preserves_distinguishing_record_for_user_default_loopback(
    isolated: Path, user_loopback: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Integrate on custom port 9766.
    assert integrate._apply_claude_code(PROXY_2).ok is True

    # 2. User manually selects default loopback port 8766.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = user_loopback
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Revert Claude integration -> keeps user's 8766 AND its distinguishing record!
    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["ANTHROPIC_BASE_URL"] == user_loopback
    assert after_revert["env"][install._INSTALLED_BASE_URL_KEY] == PROXY_2
    assert "TOKENPAK_PROFILE" not in after_revert["env"]

    # 4. Subsequent uninstall MUST preserve the user's 8766 endpoint!
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    after_uninstall = json.loads(settings.read_bytes())
    assert after_uninstall["env"]["ANTHROPIC_BASE_URL"] == user_loopback
    assert after_uninstall["env"][install._INSTALLED_BASE_URL_KEY] == PROXY_2
    assert after_uninstall["env"]["KEEP"] == "yes"


# ---------------------------------------------------------------------------
# 6. Codex R12-B6: apply_claude_tier(..., backup=False) MUST preserve backup
#    digests when retiring a verified 5-field mode record
# ---------------------------------------------------------------------------


def test_r12_b6_apply_claude_tier_backup_false_preserves_digest_for_revert_and_uninstall(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Tiered integration writes verified 5-field record with original backup digest.
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    original_first_bytes = first_bak.read_bytes()

    # 2. Retire 5-field record via public permissions API with backup=False!
    res = permissions.apply_claude_tier("auto", backup=False)
    assert res.ok is True
    assert res.backup_path is None
    after_tier = json.loads(settings.read_bytes())
    assert after_tier["permissions"]["defaultMode"] == "bypassPermissions"
    assert install._mode_record(after_tier) is None
    assert install._route_stamp(after_tier) == first_stamp

    # 3. Tamper with the original pinned backup.
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()

    # 4. Both integrate --revert AND hard uninstall MUST fail closed!
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert settings.read_bytes() == before

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()

    # 5. Restoring authentic backup allows clean uninstall preserving user's auto tier.
    first_bak.write_bytes(original_first_bytes)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["env"]["KEEP"] == "yes"
    assert restored["permissions"]["defaultMode"] == "bypassPermissions"


def test_r12_b6_two_step_backup_false_preserves_both_first_and_latest_digests(
    isolated: Path,
) -> None:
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

    assert permissions.apply_claude_tier("standard", backup=False).ok is True

    # Tampering second backup blocks revert #1 and uninstall.
    second_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    before = settings.read_bytes()
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings.read_bytes() == before

    # Restoring second backup and tampering first backup: uninstall fails closed immediately,
    # revert #1 restores PROXY_1, and revert #2 fails closed!
    second_bak.write_bytes(second_bytes)
    first_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}), encoding="utf-8"
    )
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert integrate._revert_integration(_claude_integration()).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    before_revert_2 = settings.read_bytes()
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert settings.read_bytes() == before_revert_2

    # Restoring authentic first backup lets revert #2 succeed cleanly.
    first_bak.write_bytes(first_bytes)
    assert integrate._revert_integration(_claude_integration()).ok is True
    restored = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in restored["env"]
    assert restored["env"]["KEEP"] == "yes"
