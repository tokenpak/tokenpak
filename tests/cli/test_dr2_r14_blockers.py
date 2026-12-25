# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 14 blocker regressions (R14-B1 through R14-B6)."""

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
# 1. Codex R14-B1: OpenAI backup digest protection survives Claude revert
# ---------------------------------------------------------------------------


def test_r14_b1_openai_backup_digest_enforced_after_claude_revert(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R14-B1 5-step reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    # 1. Integrate Claude on 9766 with tier auto.
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 2. Setup on 8766 with OpenAI enabled.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    openai_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
    assert openai_stamp is not None and openai_stamp != "0"
    openai_bak = settings.with_name(f"settings.json.bak.{openai_stamp}")
    original_openai_bak_bytes = openai_bak.read_bytes()

    # 3. Revert Claude once.
    assert integrate._revert_integration(_claude_integration()).ok is True

    # 4. Tamper the surviving OpenAI pinned backup to inject an attacker OpenAI gateway.
    tampered = json.loads(original_openai_bak_bytes)
    tampered["env"]["OPENAI_BASE_URL"] = ATTACKER
    openai_bak.write_text(json.dumps(tampered), encoding="utf-8")

    # 5. Hard uninstall MUST fail closed (exit 1) and skip all destructive callbacks!
    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()

    # Restoring authentic backup allows clean soft uninstall.
    openai_bak.write_bytes(original_openai_bak_bytes)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    restored = json.loads(settings.read_bytes())
    assert restored == {"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}


# ---------------------------------------------------------------------------
# 2. Codex R14-B2: shared backup mutated right after first planning read MUST
#    NOT be masked by observed_out.update(observed)
# ---------------------------------------------------------------------------


def test_r14_b2_shared_backup_mutated_between_claude_and_openai_planning_walks_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R14-B2 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # Setup writes both Claude and OpenAI pointing to the SAME pinned backup.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    shared_stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert shared_stamp is not None and shared_stamp != "0"
    shared_bak = settings.with_name(f"settings.json.bak.{shared_stamp}")

    # Strip inline digest from OPENAI_ROUTE so digest-only check doesn't mask R14-B2's
    # evidence-map overwrite bug (simulate pre-digest or plain route:<stamp> shared hop).
    live = json.loads(settings.read_bytes())
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{shared_stamp}"
    settings.write_text(json.dumps(live), encoding="utf-8")

    stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)

    real_snapshot = install._load_settings_snapshot
    shared_reads = 0

    def mutate_after_first_read(path=None):
        nonlocal shared_reads
        res = real_snapshot(path)
        if path == shared_bak:
            shared_reads += 1
            if shared_reads == 1:
                shared_bak.write_text(
                    json.dumps({"env": {"ANTHROPIC_BASE_URL": U2, "KEEP": "yes"}}),
                    encoding="utf-8",
                )
        return res

    monkeypatch.setattr(install, "_load_settings_snapshot", mutate_after_first_read)

    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U2 not in settings.read_text(encoding="utf-8")
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R14-B3: pre-R13 unpinned managed OpenAI route surviving Claude
#    revert MUST backfill TOKENPAK_INSTALLED_OPENAI_ROUTE even when previous
#    backup had the same OpenAI endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revert_count", [1, 2])
def test_r14_b3_pre_r13_openai_route_backfilled_across_claude_only_integrate_and_revert(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revert_count: int,
) -> None:
    """Exact Codex R14-B3 pre-R13 4-step reproduction."""
    settings = isolated / ".claude" / "settings.json"

    # 1. Simulate pre-R13 setup (no TOKENPAK_INSTALLED_OPENAI_ROUTE):
    #    OpenAI 8766 -> change managed OpenAI to 9766.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_2)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")
    for b in settings.parent.glob("settings.json.bak.*"):
        doc = json.loads(b.read_bytes())
        if isinstance(doc.get("env"), dict) and install._INSTALLED_OPENAI_ROUTE_KEY in doc["env"]:
            del doc["env"][install._INSTALLED_OPENAI_ROUTE_KEY]
            b.write_text(json.dumps(doc), encoding="utf-8")

    # 2. Apply a Claude-only integration (creates backup whose OpenAI endpoint is ALSO 9766!).
    assert integrate._apply_claude_code(PROXY_1).ok is True

    # 3. Temporarily select another OpenAI gateway, change permissions, restore 9766.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_2
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Revert Claude once or twice -> surviving OpenAI provenance MUST stay anchored!
    for _ in range(revert_count):
        assert integrate._revert_integration(_claude_integration()).ok is True
    after_revert = json.loads(settings.read_bytes())
    assert after_revert["env"]["OPENAI_BASE_URL"] == PROXY_2
    assert install._openai_route_stamp(after_revert) is not None

    # 5. Hard uninstall MUST still fail closed (exit 1) and skip all destructive callbacks!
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
# 4. Codex R14-B4: malformed provenance marker inside fallback backup MUST
#    fail closed (both unpinned legacy and hybrid pinned fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["unpinned_legacy", "hybrid_pinned"])
def test_r14_b4_malformed_provenance_in_fallback_backup_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Exact Codex R14-B4 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_1)
    (fallback_bak,) = list(settings.parent.glob("settings.json.bak.*"))

    # Plant a malformed provenance marker and temporary gateway inside the fallback backup.
    fallback_bak.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": U2,
                    install._INSTALLED_MODE_KEY: "route:notadigit",
                }
            }
        ),
        encoding="utf-8",
    )

    if mode == "hybrid_pinned":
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
# 5. Codex R14-B5: zero-stamp revert (route:0) MUST still validate interval
#    receipts and fail closed when an interval backup has malformed provenance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corruption", ["bad_stamp", "truncated_digest"])
def test_r14_b5_zero_stamp_revert_rejects_malformed_interval_backup(
    isolated: Path, corruption: str
) -> None:
    """Exact Codex R14-B5 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    assert not settings.exists()

    # Fresh integration -> route:0 (no pre-existing settings.json).
    assert integrate._apply_claude_code(PROXY_1).ok is True
    assert install._route_stamp(json.loads(settings.read_bytes())) == "0"

    # Permission change produces an interval backup (ts > 0).
    tier_res = permissions.apply_claude_tier("strict")
    assert tier_res.ok is True
    assert tier_res.backup_path is not None
    interval_bak = Path(tier_res.backup_path)

    # Corrupt that interval backup's provenance marker.
    doc = json.loads(interval_bak.read_bytes())
    if corruption == "bad_stamp":
        doc["env"][install._INSTALLED_MODE_KEY] = "route:notadigit"
    else:
        doc["env"][install._INSTALLED_MODE_KEY] = "route:1000:" + ("a" * 63)
    interval_bak.write_text(json.dumps(doc), encoding="utf-8")

    # Revert MUST fail closed (NOT clear route:0)!
    before = settings.read_bytes()
    assert integrate._revert_integration(_claude_integration()).ok is False
    assert settings.read_bytes() == before


# ---------------------------------------------------------------------------
# 6. Codex R14-B6: impossible 5-field stamp chronology (nonzero first with
#    zero latest, or first > latest) MUST fail closed on revert and uninstall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_chronology", ["nonzero_first_zero_latest", "first_gt_latest"])
@pytest.mark.parametrize("recovery", ["revert", "uninstall"])
def test_r14_b6_impossible_five_field_chronology_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_chronology: str,
    recovery: str,
) -> None:
    """Exact Codex R14-B6 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    first_stamp = install._mode_record(json.loads(settings.read_bytes()))[1]
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    first_hash = hashlib.sha256(first_bak.read_bytes()).hexdigest()

    live = json.loads(settings.read_bytes())
    if bad_chronology == "nonzero_first_zero_latest":
        live["env"][install._INSTALLED_MODE_KEY] = (
            f"bypassPermissions:{first_stamp}:0:{first_hash}:0"
        )
    else:
        older_stamp = str(int(first_stamp) - 1)
        older_bak = settings.with_name(f"settings.json.bak.{older_stamp}")
        older_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
        older_bak.write_bytes(older_bytes)
        older_hash = hashlib.sha256(older_bytes).hexdigest()
        live["env"][install._INSTALLED_MODE_KEY] = (
            f"bypassPermissions:{first_stamp}:{older_stamp}:{first_hash}:{older_hash}"
        )
    settings.write_text(json.dumps(live), encoding="utf-8")

    before = settings.read_bytes()
    if recovery == "revert":
        assert integrate._revert_integration(_claude_integration()).ok is False
        assert settings.read_bytes() == before
        assert (
            json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "bypassPermissions"
        )
    else:
        stop_calls, check_calls, pkg_calls, cfg = _stub_hard_side_effects(tmp_path, monkeypatch)
        assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
        assert settings.read_bytes() == before
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
