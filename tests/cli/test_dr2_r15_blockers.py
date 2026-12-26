# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 15 blocker regressions (R15-B1 through R15-B5 and R15-N1)."""

from __future__ import annotations

import hashlib
import json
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
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", PROXY_1)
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
# 1. Codex R15-B1: existing digest-less TOKENPAK_INSTALLED_OPENAI_ROUTE
#    (route:<stamp>) is upgraded with verified digest during Claude revert
# ---------------------------------------------------------------------------


def test_r15_b1_digestless_openai_receipt_upgraded_during_claude_revert(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R15-B1 reproduction using pre-R14 stamp-only OpenAI receipt."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)

    live = json.loads(settings.read_bytes())
    openai_stamp = install._openai_route_stamp(live)
    assert openai_stamp is not None and openai_stamp != "0"
    openai_bak = settings.with_name(f"settings.json.bak.{openai_stamp}")
    original_openai_bak_bytes = openai_bak.read_bytes()
    expected_hash = hashlib.sha256(original_openai_bak_bytes).hexdigest()

    # Downgrade TOKENPAK_INSTALLED_OPENAI_ROUTE to pre-R14 stamp-only `route:<stamp>`.
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{openai_stamp}"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Revert Claude once -> OpenAI receipt MUST be upgraded with verified digest!
    assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"][install._INSTALLED_OPENAI_ROUTE_KEY] == (
        f"route:{openai_stamp}:{expected_hash}"
    )

    # Tamper the OpenAI backup -> hard uninstall MUST fail closed!
    tampered = json.loads(original_openai_bak_bytes)
    tampered["env"]["OPENAI_BASE_URL"] = ATTACKER
    openai_bak.write_text(json.dumps(tampered), encoding="utf-8")

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 2. Codex R15-B2: pre-R13 OpenAI backfill must NOT bless a Claude-only
#    backup that captured a temporary unrouted OpenAI gateway
# ---------------------------------------------------------------------------


def test_r15_b2_pre_r13_backfill_does_not_bless_claude_backup_with_temp_openai_gateway(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R15-B2 5-step reproduction."""
    settings = isolated / ".claude" / "settings.json"

    # 1. Pre-R13 setup: Claude on 9766 and OpenAI on 8766 (no TOKENPAK_INSTALLED_OPENAI_ROUTE).
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 2. Temporarily select another OpenAI gateway.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Apply a Claude-only integration with tier auto (backup captures U2!).
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 4. Restore OpenAI to 8766 and revert Claude.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert integrate._revert_integration(_claude_integration()).ok is True

    # 5. Hard uninstall MUST fail closed (exit 1) and NEVER reinstate U2!
    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


def test_r15_b2_pre_r13_backfill_rejects_temp_openai_even_without_installed_openai_marker(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R15-B2 variant: user also cleared TOKENPAK_INSTALLED_OPENAI_BASE_URL during temp U2."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert integrate._revert_integration(_claude_integration()).ok is True

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


def test_r15_b3_route_only_claude_pins_backup_digest_and_rejects_tamper(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route-only Claude install pins backup SHA-256 digest and fails closed if tampered."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    install.configure_settings(proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    ev = install._route_evidence(live)
    assert ev is not None
    stamp, digests = ev
    assert stamp != "0" and stamp in digests

    bak = settings.with_name(f"settings.json.bak.{stamp}")
    bak.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER}}), encoding="utf-8")

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R15-B3: backup digest bound to expected_bytes and verified against
#    created backup file before committing settings.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("writer", ["setup", "integrate"])
def test_r15_b3_mutated_backup_right_after_creation_rejected_before_commit(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """Exact Codex R15-B3 reproduction: tampering backup right after _backup_settings() fails closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    original_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.write_bytes(original_bytes)

    real_backup = install._backup_settings

    def tamper_created_backup(*args, **kwargs):
        bak = real_backup(*args, **kwargs)
        if bak is not None:
            bak.write_text(
                json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
                encoding="utf-8",
            )
        return bak

    monkeypatch.setattr(install, "_backup_settings", tamper_created_backup)
    monkeypatch.setattr(setup, "_backup_settings", tamper_created_backup)

    if writer == "setup":
        monkeypatch.setattr(setup, "detect_openai", lambda: True)
        with pytest.raises(install._SettingsChangedError):
            setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    else:
        res = integrate._apply_claude_code(PROXY_1, tier="strict")
        assert res.ok is False

    # Live settings.json MUST stay byte-for-byte untouched!
    assert settings.read_bytes() == original_bytes


# ---------------------------------------------------------------------------
# 4. Codex R15-B4: cross-receipt digest contradictions (Claude vs OpenAI on
#    same stamp) fail closed in fallback backups AND zero-stamp revert
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["unpinned_legacy", "hybrid_pinned", "zero_stamp_revert"])
def test_r15_b4_cross_receipt_digest_contradiction_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Exact Codex R15-B4 reproduction."""
    hash_a = "a" * 64
    hash_b = "b" * 64

    settings = isolated / ".claude" / "settings.json"
    if scenario == "zero_stamp_revert":
        assert integrate._apply_claude_code(PROXY_1).ok is True
        tier_res = permissions.apply_claude_tier("strict")
        assert tier_res.ok is True and tier_res.backup_path is not None
        interval_bak = Path(tier_res.backup_path)
        doc = json.loads(interval_bak.read_bytes())
        doc["env"][install._INSTALLED_MODE_KEY] = f"route:1000:{hash_a}"
        doc["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:1000:{hash_b}"
        interval_bak.write_text(json.dumps(doc), encoding="utf-8")

        before = settings.read_bytes()
        assert integrate._revert_integration(_claude_integration()).ok is False
        assert settings.read_bytes() == before
        return

    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_1)
    (fallback_bak,) = list(settings.parent.glob("settings.json.bak.*"))
    fallback_bak.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": U2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{hash_a}",
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{hash_b}",
                }
            }
        ),
        encoding="utf-8",
    )
    if scenario == "hybrid_pinned":
        install.configure_settings(proxy_url=PROXY_2)

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 5. Codex R15-B5: forged permission origin (first == latest hiding earlier
#    auto/plan, OR first == 0 hiding original plan) MUST fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("forgery", ["first_equals_latest", "false_zero_origin"])
@pytest.mark.parametrize("recovery", ["uninstall", "revert"])
def test_r15_b5_inconsistent_permission_origin_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forgery: str,
    recovery: str,
) -> None:
    """Exact Codex R15-B5 reproduction: plan -> auto -> standard with forged first stamp."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    assert integrate._apply_claude_code(PROXY_1, tier="standard").ok is True

    live = json.loads(settings.read_bytes())
    ev = install._mode_evidence(live)
    assert ev is not None
    mode, _first_stamp, latest_stamp, _first_hash, latest_hash = ev

    if forgery == "first_equals_latest":
        live["env"][install._INSTALLED_MODE_KEY] = (
            f"{mode}:{latest_stamp}:{latest_stamp}:{latest_hash}:{latest_hash}"
        )
    else:
        live["env"][install._INSTALLED_MODE_KEY] = f"{mode}:0:{latest_stamp}:0:{latest_hash}"
    settings.write_text(json.dumps(live), encoding="utf-8")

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
        assert integrate._revert_integration(_claude_integration()).ok is False
        assert settings.read_bytes() == before


# ---------------------------------------------------------------------------
# 6. Codex R15-N1: shared backup is read at most ONCE per phase even when
#    permissions.defaultMode triggers _route_mode_note / _undo_integrated_mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode_state", ["active_five_field", "retired_route_with_perms"])
def test_r15_n1_shared_backup_read_once_per_phase_with_permissions_present(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, mode_state: str
) -> None:
    """Verify _route_mode_note and _undo_integrated_mode share uninstall's per-phase cache."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    if mode_state == "active_five_field":
        assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
        target_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    else:
        install.configure_settings(proxy_url=PROXY_1)
        target_stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert target_stamp is not None and target_stamp != "0"
    target_bak = settings.with_name(f"settings.json.bak.{target_stamp}")

    real_read_bytes = Path.read_bytes
    reads = 0

    def count_bak_reads(self: Path) -> bytes:
        nonlocal reads
        if self == target_bak:
            reads += 1
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", count_bak_reads)

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    # Exactly 1 read during planning + 1 read during execution = 2 total (never 4!).
    assert reads == 2
