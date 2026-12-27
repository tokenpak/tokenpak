# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 16 blocker regressions (R16-B1 through R16-B4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, integrate, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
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
) -> tuple[list[str], list[str], list[str], list[str], Path]:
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


def _seed_r16_b1_longer_chain(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Seed Codex R16-B1: pre-R13 setup -> temp U2 -> auto -> restore 8766 -> standard."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="standard").ok is True
    return settings


# ---------------------------------------------------------------------------
# 1. Codex R16-B1: longer Claude chain with intermediate temporary OpenAI
#    gateway fails closed on BOTH revert+uninstall AND direct uninstall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revert_count", [0, 1, 2])
def test_r16_b1_longer_claude_chain_temp_openai_gateway_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revert_count: int,
) -> None:
    """Exact Codex R16-B1 reproduction across direct uninstall, 1 revert, and 2 reverts."""
    settings = _seed_r16_b1_longer_chain(isolated, monkeypatch)

    for _ in range(revert_count):
        assert integrate._revert_integration(_claude_integration()).ok is True

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(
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
# 2. Codex R16-B2: revert must validate combined post-revert receipts BEFORE
#    either atomic write (refusing contradictory Claude + OpenAI digests)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("drop_installed_base", [False, True])
def test_r16_b2_revert_rejects_combined_contradictory_receipts_before_write(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, drop_installed_base: bool
) -> None:
    """Exact Codex R16-B2 reproduction: auto -> OpenAI -> standard + conflicting OpenAI digest."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    assert integrate._apply_claude_code(PROXY_1, tier="standard").ok is True

    live = json.loads(settings.read_bytes())
    openai_stamp = install._openai_route_stamp(live)
    assert openai_stamp is not None and openai_stamp != "0"

    # Introduce a conflicting OpenAI digest for the intermediate stamp while
    # keeping live settings.json AND the backup file individually valid.
    live_digests = install._all_recorded_digests(live)
    assert openai_stamp not in live_digests
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{openai_stamp}:{'f' * 64}"
    if drop_installed_base:
        live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Confirm the live settings document itself passes _malformed_provenance_marker.
    assert install._malformed_provenance_marker(live) is None

    before = settings.read_bytes()
    baks_before = sorted(p.name for p in settings.parent.glob("settings.json.bak.*"))
    res = integrate._revert_integration(_claude_integration())
    assert res.ok is False
    assert settings.read_bytes() == before
    assert json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "acceptEdits"
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak.*")) == baks_before


# ---------------------------------------------------------------------------
# 3. Codex R16-B3: temporary OpenAI gateway during Claude revert must NOT
#    prevent upgrading surviving stamp-only TOKENPAK_INSTALLED_OPENAI_ROUTE
# ---------------------------------------------------------------------------


def test_r16_b3_temp_openai_gateway_during_claude_revert_still_upgrades_receipt(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R16-B3 reproduction: R15-B1 with temporary OpenAI gateway selected during revert."""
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

    # Pre-R14 stamp-only OpenAI receipt + temporary OpenAI gateway during Claude revert.
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{openai_stamp}"
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"][install._INSTALLED_OPENAI_ROUTE_KEY] == (
        f"route:{openai_stamp}:{expected_hash}"
    )

    # Restore managed OpenAI endpoint and tamper the OpenAI backup.
    after_revert["env"]["OPENAI_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(after_revert), encoding="utf-8")
    tampered = json.loads(original_openai_bak_bytes)
    tampered["env"]["OPENAI_BASE_URL"] = ATTACKER
    openai_bak.write_text(json.dumps(tampered), encoding="utf-8")

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


def test_r16_b3_temp_openai_gateway_during_pre_r13_claude_revert_still_backfills(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-R13 OpenAI receipt (no TOKENPAK_INSTALLED_OPENAI_ROUTE) with temp U2 during revert."""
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

    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"][install._INSTALLED_OPENAI_ROUTE_KEY] == (
        f"route:{openai_stamp}:{expected_hash}"
    )

    after_revert["env"]["OPENAI_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(after_revert), encoding="utf-8")
    tampered = json.loads(original_openai_bak_bytes)
    tampered["env"]["OPENAI_BASE_URL"] = ATTACKER
    openai_bak.write_text(json.dumps(tampered), encoding="utf-8")

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 4. Codex R16-B4: pre-retirement backup created during surgical revert must
#    pass _verified_backup_digest() before committing live settings.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tamper_kind", ["unlink", "modify"])
def test_r16_b4_pre_retirement_backup_verification_blocks_revert_commit(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, tamper_kind: str
) -> None:
    """Exact Codex R16-B4 reproduction: disappearing or modified pre-retirement backup fails closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    real_backup = install._backup_settings

    def tamper_pre_retirement_backup(*args, **kwargs):
        bak = real_backup(*args, **kwargs)
        if bak is not None:
            if tamper_kind == "unlink":
                bak.unlink()
            else:
                bak.write_text(
                    json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER}}), encoding="utf-8"
                )
        return bak

    monkeypatch.setattr(install, "_backup_settings", tamper_pre_retirement_backup)

    before = settings.read_bytes()
    res = integrate._revert_integration(_claude_integration())
    assert res.ok is False
    assert settings.read_bytes() == before
