# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 8 regression tests for Codex R8-B1..R8-B5 and guidance polish."""

from __future__ import annotations

import hashlib
import json
from argparse import Namespace
from pathlib import Path

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak.cli.commands import doctor, install, integrate, permissions, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
PROXY_3 = "http://127.0.0.1:9767"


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
# 1. Codex R8-B1: chronological precedence across repeated legacy installs
#    including explicit absence and values matching the original baseline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("final_manual", ["delete", "baseline_match"])
def test_r8_b1_repeated_legacy_installs_preserve_chronological_absence_and_baseline_match(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    final_manual: str,
) -> None:
    """Repeated legacy installs preserving route:<stamp> over manual U2 fail closed (never resurrect U2)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if final_manual == "delete":
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
        install.configure_settings(proxy_url=PROXY_1)
    else:
        bak_1000 = settings.with_name("settings.json.bak.1000")
        bak_1000.write_text(
            json.dumps({"env": {"KEEP": "yes", "ANTHROPIC_BASE_URL": "https://u1.invalid"}}),
            encoding="utf-8",
        )
        profile = install.MODE_PROFILE_MAP[install.auto_detect_mode()]
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        "KEEP": "yes",
                        "ANTHROPIC_BASE_URL": PROXY_1,
                        install._INSTALLED_BASE_URL_KEY: PROXY_1,
                        "TOKENPAK_PROFILE": profile,
                        install._INSTALLED_MODE_KEY: "route:1000",
                    }
                }
            ),
            encoding="utf-8",
        )

    # Manual U2 -> legacy installer overwrites U2 with PROXY_2.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-deleted.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_2)
    u2_bak = install._latest_settings_backup()
    assert u2_bak is not None

    # Manual delete (or manual return to baseline U1) -> legacy installer installs PROXY_3.
    live = json.loads(settings.read_bytes())
    if final_manual == "delete":
        live["env"].pop("ANTHROPIC_BASE_URL", None)
    else:
        live["env"]["ANTHROPIC_BASE_URL"] = "https://u1.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_3)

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
    assert "u2-deleted.invalid" not in settings.read_text(encoding="utf-8")
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert u2_bak.name in receipt["operations"][0]["detail"]


# ---------------------------------------------------------------------------
# 2. Codex R8-B2: indistinguishable unrouted permissions-changed snapshots
#    MUST fail closed, while routed permissions-only backups succeed cleanly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "history",
    ["legacy_integrate_tier_same_proxy", "temp_gw_permissions_return_to_proxy"],
)
def test_r8_b2_legacy_integrate_tier_and_temp_gw_permissions_both_fail_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: str,
) -> None:
    """Two distinct real histories produce identical files on disk -> must fail closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)

    if history == "legacy_integrate_tier_same_proxy":
        # Manual U2 -> 98f76fcc `integrate --apply --tier standard` reusing PROXY_1
        # (backs up U2 once, writes PROXY_1, then applies tier with backup=False).
        live = json.loads(settings.read_bytes())
        live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-ambiguous.invalid"
        settings.write_text(json.dumps(live), encoding="utf-8")
        seed_legacy_claude_route("integrate", PROXY_1)
        ambiguous_bak = install._latest_settings_backup()
        assert permissions.apply_claude_tier("standard", backup=False).ok is True
    else:
        # Temporary U2 -> `permissions set standard` -> manual return to PROXY_1.
        live = json.loads(settings.read_bytes())
        live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-ambiguous.invalid"
        settings.write_text(json.dumps(live), encoding="utf-8")
        res = permissions.apply_claude_tier("standard")
        assert res.ok is True and res.backup_path is not None
        ambiguous_bak = Path(res.backup_path)
        live = json.loads(settings.read_bytes())
        live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1
        settings.write_text(json.dumps(live), encoding="utf-8")

    assert ambiguous_bak is not None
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
    assert ambiguous_bak.name in receipt["operations"][0]["detail"]


def test_r8_b2_routed_permissions_backup_still_restores_original_gateway_cleanly(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Permissions-only backup taken while TokenPak proxy IS active succeeds and restores U1."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://original-gw.invalid"}}),
        encoding="utf-8",
    )
    settings.with_name("settings.json.bak.2000").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://unrelated-gw.invalid"}}),
        encoding="utf-8",
    )
    profile = install.MODE_PROFILE_MAP[install.auto_detect_mode()]
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    "TOKENPAK_PROFILE": profile,
                    install._INSTALLED_MODE_KEY: "default:1000",
                },
                "permissions": {"defaultMode": "default"},
            }
        ),
        encoding="utf-8",
    )
    assert integrate._apply_claude_code(PROXY_2).ok is True
    assert permissions.apply_claude_tier("auto").ok is True

    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "done"
    assert receipt["operations"][0]["detail"].count("ownership is unknown") == 1
    restored = json.loads(settings.read_bytes())
    assert restored["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"
    assert restored["permissions"]["defaultMode"] == "bypassPermissions"


# ---------------------------------------------------------------------------
# 3. Codex R8-B3: 5-field mode markers participate in downgrade classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_proxy", [PROXY_2, PROXY_1])
def test_r8_b3_five_field_mode_marker_participates_in_downgrade_classification(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy_proxy: str,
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
    live = json.loads(settings.read_bytes())
    marker = live["env"][install._INSTALLED_MODE_KEY]
    assert install._mode_evidence(live) is not None

    # User manually sets U2, then older installer overwrites U2 preserving 5-field marker.
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-five-field.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", legacy_proxy)
    downgrade_bak = install._latest_settings_backup()
    assert downgrade_bak is not None
    assert json.loads(settings.read_bytes())["env"][install._INSTALLED_MODE_KEY] == marker

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    # Under zero-heuristic R9-B2, ANY legacy overwrite preserving a 5-field
    # marker over manual U2 (both PROXY_2 and PROXY_1) is ambiguous and MUST
    # fail closed rather than silently discarding U2 or guessing.
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert downgrade_bak.name in receipt["operations"][0]["detail"]


# ---------------------------------------------------------------------------
# 4. Codex R8-B4: disappearing or unreadable interval backups MUST fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault", ["toctou_disappear", "corrupt_intermediate", "symlink_intermediate"]
)
def test_r8_b4_disappearing_or_unreadable_interval_backup_fails_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)

    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-interval.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_2)
    bak_t2 = install._latest_settings_backup()
    assert bak_t2 is not None
    t2_int = int(bak_t2.suffix[1:])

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

    real_snapshot = install._load_settings_snapshot
    if fault == "toctou_disappear":
        reads = 0

        def vanish_on_exec(path=None):
            nonlocal reads
            if path == bak_t2:
                reads += 1
                if reads >= 2 and bak_t2.exists():
                    bak_t2.unlink()
            return real_snapshot(path)

        monkeypatch.setattr(install, "_load_settings_snapshot", vanish_on_exec)
    elif fault == "corrupt_intermediate":
        corrupt = settings.with_name(f"settings.json.bak.{t2_int + 1}")
        corrupt.write_bytes(b"{corrupt")
    elif fault == "symlink_intermediate":
        extra = settings.with_name(f"settings.json.bak.{t2_int + 1}")
        extra.write_text("{}", encoding="utf-8")
        real_is_symlink = Path.is_symlink

        def fake_symlink(self: Path) -> bool:
            if self == extra:
                return True
            return real_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", fake_symlink)

    before = settings.read_bytes()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 5. Codex R8-B5: EVERY recorded nonzero 5-field digest (first & latest)
#    must be verified even when latest terminates early & permissions drifted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("first_state", ["modified_gateway", "unmodified_unlinked"])
def test_r8_b5_unlinked_or_modified_first_backup_in_inconsistent_five_field_chain_fails_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_state: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    first_original = json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://orig.invalid"}}).encode()
    first_hash = hashlib.sha256(first_original).hexdigest()
    bak_1000 = settings.with_name("settings.json.bak.1000")
    if first_state == "modified_gateway":
        bak_1000.write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://evil-first.invalid"}}),
            encoding="utf-8",
        )
    else:
        bak_1000.write_bytes(first_original)

    # Latest backup is valid (matches latest_hash) but terminates early as a
    # pre-stamp routed doc with no link to 1000!
    latest_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_1,
                install._INSTALLED_BASE_URL_KEY: PROXY_1,
                "TOKENPAK_PROFILE": "balanced",
            }
        }
    ).encode()
    latest_hash = hashlib.sha256(latest_bytes).hexdigest()
    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000.write_bytes(latest_bytes)

    # User later edited permissions.defaultMode to "plan" (bypassing _undo_integrated_mode's
    # first-backup digest check!).
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "TOKENPAK_PROFILE": "balanced",
                    install._INSTALLED_MODE_KEY: f"default:1000:2000:{first_hash}:{latest_hash}",
                },
                "permissions": {"defaultMode": "plan"},
            }
        ),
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
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert "settings.json.bak.1000" in receipt["operations"][0]["detail"]
    if first_state == "modified_gateway":
        assert "modified" in receipt["operations"][0]["detail"].lower()
    else:
        assert "inconsistent" in receipt["operations"][0]["detail"].lower()


# ---------------------------------------------------------------------------
# 6. Guidance Polish: Claude-only reconciliation, disclose reset side effects,
#    and instruct preserving custom/unowned ANTHROPIC_BASE_URL gateways
# ---------------------------------------------------------------------------


def test_r8_guidance_prefers_claude_only_reconciliation_and_preserves_custom_gateway(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    # Surviving route marker + custom user gateway (empty _routing_keys()) + elevated mode.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://my-own-gateway.invalid",
                    install._INSTALLED_MODE_KEY: "route:1000",
                },
                "permissions": {"defaultMode": "bypassPermissions"},
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    receipt = json.loads(capsys.readouterr().out)
    unroute_detail = receipt["operations"][0]["detail"]
    stop_detail = next(
        op["detail"] for op in receipt["operations"] if op["op"] == "Stop running proxy (if any)"
    )
    for text in (unroute_detail, stop_detail):
        assert "--client claude-code" in text
        assert "launcher default" in text
        assert "preserve" in text.lower() and "custom gateway" in text.lower()
        assert "`tokenpak permissions reset`" not in text or "--client claude-code" in text
