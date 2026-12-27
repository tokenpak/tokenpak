# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 13 blocker regressions (R13-B1 through R13-B6)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak.cli.commands import install, integrate, permissions, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
U2 = "https://temporary-gw.invalid"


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
# 1. Codex R13-B1: repeated revert after setup with OpenAI restores original
#    defaultMode=plan instead of stranding bypassPermissions
# ---------------------------------------------------------------------------


def test_r13_b1_repeated_revert_after_setup_openai_restores_plan(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R13-B1 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    # 1. Integrate on port 9766 with tier auto (bypassPermissions).
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True
    assert json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "bypassPermissions"

    # 2. Setup on port 8766 with OpenAI enabled.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)

    # 3. Revert #1 restores 9766 (and moves Claude undo position back to the first step).
    rev1 = integrate._revert_integration(_claude_integration())
    assert rev1.ok is True
    after1 = json.loads(settings.read_bytes())
    assert after1["env"]["ANTHROPIC_BASE_URL"] == PROXY_2
    assert after1["env"]["OPENAI_BASE_URL"] == PROXY_1
    assert after1["permissions"]["defaultMode"] == "bypassPermissions"

    # 4. Revert #2 MUST restore permissions.defaultMode=plan and remove Claude routing!
    rev2 = integrate._revert_integration(_claude_integration())
    assert rev2.ok is True
    after2 = json.loads(settings.read_bytes())
    assert after2["permissions"]["defaultMode"] == "plan"
    assert "ANTHROPIC_BASE_URL" not in after2["env"]
    assert after2["env"]["OPENAI_BASE_URL"] == PROXY_1

    # 5. Soft uninstall cleanly removes surviving OpenAI routing and preserves plan.
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final = json.loads(settings.read_bytes())
    assert final == {"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}


# ---------------------------------------------------------------------------
# 2. Codex R13-B2: revert preserves restored active 5-field permission record
#    when TOKENPAK_INSTALLED_BASE_URL was removed
# ---------------------------------------------------------------------------


def test_r13_b2_revert_preserves_restored_permission_ownership_without_installed_url_key(
    isolated: Path,
) -> None:
    """Exact Codex R13-B2 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True

    # Remove only TOKENPAK_INSTALLED_BASE_URL.
    live = json.loads(settings.read_bytes())
    del live["env"][install._INSTALLED_BASE_URL_KEY]
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Revert restores bypassPermissions AND MUST preserve its verified 5-field ownership record!
    rev = integrate._revert_integration(_claude_integration())
    assert rev.ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["permissions"]["defaultMode"] == "bypassPermissions"
    assert install._mode_evidence(after_revert) is not None

    # Soft uninstall MUST restore plan (never stranding bypassPermissions)!
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final = json.loads(settings.read_bytes())
    assert final["permissions"]["defaultMode"] == "plan"
    assert "ANTHROPIC_BASE_URL" not in final["env"]


# ---------------------------------------------------------------------------
# 3. Codex R13-B3: OpenAI port change + temp gateway + revert MUST still be
#    refused by hard uninstall (never rolling provenance back to route:0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revert_count", [1, 2])
def test_r13_b3_openai_port_change_temp_gateway_survives_revert_and_blocks_hard_uninstall(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revert_count: int,
) -> None:
    """Exact Codex R13-B3 reproduction."""
    settings = isolated / ".claude" / "settings.json"

    # 1. Configure Claude on 9766 and OpenAI on 8766.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)

    # 2. Change managed OpenAI endpoint from 8766 to 9766.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_2)

    # 3. Temporarily select another OpenAI gateway, apply tier, then restore 9766.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_2
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Run revert once or twice -> OpenAI remains on 9766 with its provenance intact!
    for _ in range(revert_count):
        assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["OPENAI_BASE_URL"] == PROXY_2

    # 5. Hard uninstall MUST refuse (exit 1) and skip proxy stop / check / purge / package removal!
    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 4. Codex R13-B4: contradictory digests (first_stamp == latest_stamp with
#    first_hash != latest_hash) MUST fail closed on both uninstall and revert
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("recovery", ["uninstall", "revert"])
def test_r13_b4_conflicting_digests_on_same_stamp_fail_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recovery: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    real_hash = hashlib.sha256(first_bak.read_bytes()).hexdigest()
    bogus_hash = ("0" if real_hash[0] != "0" else "1") + real_hash[1:]

    # Retire the live marker via permissions set, then plant contradictory hashes
    # (first_stamp == latest_stamp, first_hash == real_hash != latest_hash == bogus_hash)
    # in the retained interval backup!
    tier_res = permissions.apply_claude_tier("auto")
    assert tier_res.ok is True
    assert tier_res.backup_path is not None
    perm_bak = Path(tier_res.backup_path)
    perm_doc = json.loads(perm_bak.read_bytes())
    perm_doc["env"][install._INSTALLED_MODE_KEY] = (
        f"default:{first_stamp}:{first_stamp}:{real_hash}:{bogus_hash}"
    )
    perm_bak.write_text(json.dumps(perm_doc), encoding="utf-8")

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
# 5. Codex R13-B5: malformed provenance receipts (e.g. 63-char truncated digest)
#    MUST fail closed instead of falling back to unpinned backups
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corruption", ["truncate_digest_1char", "bad_stamp", "empty_string"])
@pytest.mark.parametrize("recovery", ["uninstall", "revert"])
def test_r13_b5_malformed_retired_marker_fails_closed_never_reinstates_temp_gateway(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
    recovery: str,
) -> None:
    """Exact Codex R13-B5 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Tiered integration + retire via backup=False.
    assert integrate._apply_claude_code(PROXY_1, tier="strict").ok is True
    assert permissions.apply_claude_tier("auto", backup=False).ok is True

    # 2. Temporary gateway -> permission backup -> restore managed proxy.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("standard").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1

    # 3. Corrupt the retired provenance marker on live settings.json.
    marker = live["env"][install._INSTALLED_MODE_KEY]
    if corruption == "truncate_digest_1char":
        live["env"][install._INSTALLED_MODE_KEY] = marker[:-1]
    elif corruption == "bad_stamp":
        live["env"][install._INSTALLED_MODE_KEY] = "route:notadigit"
    else:
        live["env"][install._INSTALLED_MODE_KEY] = ""
    settings.write_text(json.dumps(live), encoding="utf-8")

    before = settings.read_bytes()
    if recovery == "uninstall":
        stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
        assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
        assert settings.read_bytes() == before
        assert U2 not in settings.read_text(encoding="utf-8")
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
    else:
        assert integrate._revert_integration(_claude_integration()).ok is False
        assert settings.read_bytes() == before
        assert U2 not in settings.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 6. Codex R13-B6: revert MUST NOT resurrect deleted settings.json when file
#    disappears between target.exists() and read_bytes()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backup_kind", ["timestamped_prestamp", "fixed_bak"])
def test_r13_b6_revert_never_resurrects_settings_vanishing_before_read_bytes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, backup_kind: str
) -> None:
    """Exact Codex R13-B6 reproduction with both timestamped and fixed-name backups."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    if backup_kind == "timestamped_prestamp":
        seed_legacy_claude_route("install", PROXY_1)
        # Seed a routing-only pre-stamp backup that would match legacy fallback if current == {}.
        (bak,) = list(settings.parent.glob("settings.json.bak.*"))
        bak.write_text(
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
    else:
        settings.with_name("settings.json.bak").write_text(
            json.dumps({"theme": "dark"}), encoding="utf-8"
        )

    real_read_bytes = Path.read_bytes
    unlinked = False

    def vanish_on_live_read(self: Path) -> bytes:
        nonlocal unlinked
        if self == settings and not unlinked:
            unlinked = True
            settings.unlink()
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", vanish_on_live_read)

    integrate._revert_integration(_claude_integration())
    assert not settings.exists(), "revert must NEVER resurrect a deleted settings.json"
