# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 7 regression tests for Codex R7-B1..R7-B4."""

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
# 1. Codex R7-B1: same-marker snapshots across downgrade + tier apply
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prior_gw", [None, "https://u1-original.invalid"])
@pytest.mark.parametrize("tier_method", ["permissions_set", "integrate_tier"])
def test_r7_b1_older_installer_proxy_b_over_manual_gateway_then_tier_restores_u2(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tier_method: str,
    prior_gw: str | None,
) -> None:
    """98f76fcc installer changing proxy_A -> proxy_B over manual U2 + tier MUST fail closed (R9-B2)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    if prior_gw is None:
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
        # 1. Modern install proxy_A -> writes route:<t1>.
        install.configure_settings(proxy_url=PROXY_1)
    else:
        bak_1000 = settings.with_name("settings.json.bak.1000")
        bak_1000.write_text(
            json.dumps({"env": {"KEEP": "yes", "ANTHROPIC_BASE_URL": prior_gw}}),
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
    live = json.loads(settings.read_bytes())
    marker = live["env"][install._INSTALLED_MODE_KEY]
    assert marker.startswith("route:")

    # 2. User manually selects gateway U2.
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-gateway.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Older 98f76fcc installer runs with proxy_B, preserving route:<t1>.
    seed_legacy_claude_route("install", PROXY_2)
    u2_bak = install._latest_settings_backup()
    assert u2_bak is not None
    after_old = json.loads(settings.read_bytes())
    assert after_old["env"][install._INSTALLED_MODE_KEY] == marker
    assert after_old["env"]["ANTHROPIC_BASE_URL"] == PROXY_2

    # 4. Apply a permissions tier.
    if tier_method == "permissions_set":
        assert permissions.apply_claude_tier("auto").ok is True
    else:
        assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 5. Uninstall MUST fail closed (never silently discard U2 or guess across ambiguous history).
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
    assert u2_bak.name in receipt["operations"][0]["detail"]


@pytest.mark.parametrize("with_tier", [False, True])
def test_r7_b1_older_installer_same_proxy_over_manual_gateway_fails_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_tier: bool,
) -> None:
    """Older installer reusing same proxy_A over manual U2 cannot be proven vs permissions snapshot."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    install.configure_settings(proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-same-proxy.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    seed_legacy_claude_route("install", PROXY_1)
    conflict_bak = install._latest_settings_backup()
    assert conflict_bak is not None
    if with_tier:
        assert permissions.apply_claude_tier("auto").ok is True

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
    assert conflict_bak.name in receipt["operations"][0]["detail"]


@pytest.mark.parametrize("return_method", ["tier_set", "manual_edit"])
def test_r7_b1_downgrade_with_permissions_returning_to_earlier_value_ignores_permissions_snapshot(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    return_method: str,
) -> None:
    """Ambiguous unrouted permissions snapshot on temporary-gw must fail closed (never restore temp-gw)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "default"}}),
        encoding="utf-8",
    )

    install.configure_settings(proxy_url=PROXY_1)
    # Step 2: temporarily select temporary-gw and apply auto tier (indistinguishable from
    # legacy integrate --apply --tier auto reusing PROXY_1 over manual U2; Codex R8-B2).
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://temporary-gw.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")
    tier_res = permissions.apply_claude_tier("auto")
    assert tier_res.ok is True and tier_res.backup_path is not None
    ambiguous_bak = Path(tier_res.backup_path)

    # Step 3: return to proxy_1, then older 98f76fcc installer changes proxy_1 -> proxy_2.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")
    seed_legacy_claude_route("install", PROXY_2)

    # Step 4: permissions return to "default" (matching the earlier snapshot).
    if return_method == "tier_set":
        assert permissions.apply_claude_tier("strict").ok is True
    else:
        live = json.loads(settings.read_bytes())
        live["permissions"]["defaultMode"] = "default"
        settings.write_text(json.dumps(live), encoding="utf-8")

    # Step 5: uninstall MUST fail closed (preserve settings untouched, skip proxy stop,
    # never silently restore temporary-gw.invalid or guess across ambiguous history).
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


# ---------------------------------------------------------------------------
# 2. Codex R7-B2: TOCTOU disappearing pinned backup + surviving marker with no routing keys
# ---------------------------------------------------------------------------


def test_r7_b2_toctou_disappearing_pinned_backup_fails_closed_not_empty(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backup vanishing between existence check and snapshot read must fail closed, never return {}."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"TOKENPAK_PROFILE": "my-custom-profile"}}),
        encoding="utf-8",
    )
    install.configure_settings(proxy_url=PROXY_1)

    stamp = install._routing_backup_stamp(json.loads(settings.read_bytes()))
    assert stamp is not None and stamp != "0"
    bak = settings.with_name(f"settings.json.bak.{stamp}")
    bak_bytes = bak.read_bytes()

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

    # Simulate TOCTOU: planning succeeds (1st call), then during execution (2nd call)
    # the backup vanishes RIGHT BEFORE _load_settings_snapshot reads it!
    real_snapshot = install._load_settings_snapshot
    bak_reads = 0

    def vanish_on_exec_read(path=None):
        nonlocal bak_reads
        if path == bak:
            bak_reads += 1
            if bak_reads >= 2 and bak.exists():
                bak.unlink()
        return real_snapshot(path)

    monkeypatch.setattr(install, "_load_settings_snapshot", vanish_on_exec_read)

    before = settings.read_bytes()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file(), "hard purge must not run when pinned backup disappeared"

    # Restore backup and retry -> custom profile is recovered cleanly.
    monkeypatch.setattr(install, "_load_settings_snapshot", real_snapshot)
    bak.write_bytes(bak_bytes)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(settings.read_bytes()) == {"env": {"TOKENPAK_PROFILE": "my-custom-profile"}}


@pytest.mark.parametrize("marker_kind", ["route", "legacy_default", "five_field"])
def test_r7_b2_surviving_route_marker_without_routing_keys_still_validates_pinned_chain(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, marker_kind: str
) -> None:
    """Surviving route/mode marker with no routing keys must still validate pinned backup."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    fake_hash = "a" * 64
    marker = {
        "route": "route:1000",
        "legacy_default": "default:1000",
        "five_field": f"bypassPermissions:1000:1000:{fake_hash}:{fake_hash}",
    }[marker_kind]
    doc = {"env": {install._INSTALLED_MODE_KEY: marker}}
    if marker_kind != "route":
        doc["permissions"] = {
            "defaultMode": "bypassPermissions" if marker_kind == "five_field" else "default"
        }
    settings.write_text(json.dumps(doc), encoding="utf-8")

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    note, detail = uninstall._routing_status()
    assert note == "routing recovery incomplete"
    assert "settings.json.bak.1000" in detail

    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before


# ---------------------------------------------------------------------------
# 3. Codex R7-B3: 5-field mode record must validate latest/first backup digests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tamper", ["modified_gateway", "replaced_empty"])
def test_r7_b3_five_field_intermediate_backup_digest_validated_during_uninstall(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tamper: str,
) -> None:
    """Modified or emptied intermediate 5-field backup must fail closed on uninstall."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"TOKENPAK_PROFILE": "orig-profile"}}),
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
    assert (
        integrate.run_integrate(
            Namespace(
                proxy_url=PROXY_2,
                apply=True,
                revert=False,
                client="claude-code",
                all=False,
                tier="auto",
                yes=True,
            )
        )
        == 0
    )

    ev = install._mode_evidence(json.loads(settings.read_bytes()))
    assert ev is not None
    _mode, first_stamp, latest_stamp, _first_hash, _latest_hash = ev
    assert first_stamp != latest_stamp
    bak_latest = settings.with_name(f"settings.json.bak.{latest_stamp}")
    original_latest_bytes = bak_latest.read_bytes()

    if tamper == "modified_gateway":
        bak_latest.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://evil-tampered.invalid",
                        "TOKENPAK_PROFILE": "evil-profile",
                    }
                }
            ),
            encoding="utf-8",
        )
    else:
        bak_latest.write_text("{}", encoding="utf-8")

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
    assert bak_latest.name in receipt["operations"][0]["detail"]
    assert "modified" in receipt["operations"][0]["detail"].lower()

    # Restoring the unmodified intermediate backup lets uninstall recover everything cleanly.
    bak_latest.write_bytes(original_latest_bytes)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert len(stop_calls) == 1
    restored = json.loads(settings.read_bytes())
    assert restored == {"env": {"TOKENPAK_PROFILE": "orig-profile"}}


# ---------------------------------------------------------------------------
# 4. Codex R7-B4: manual recovery guidance must not strand elevated permissions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("output_json", [False, True])
def test_r7_b4_missing_backup_guidance_protects_elevated_permissions_from_stranding(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_json: bool,
) -> None:
    """Guidance must distinguish routing cleanup from permissions.defaultMode reconciliation."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}}),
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
                tier="auto",
                yes=True,
            )
        )
        == 0
    )
    bak = install._latest_settings_backup()
    assert bak is not None
    bak.unlink()

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=output_json)
    out = capsys.readouterr().out

    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before

    if output_json:
        receipt = json.loads(out)
        unroute_detail = receipt["operations"][0]["detail"]
        stop_detail = next(
            op["detail"]
            for op in receipt["operations"]
            if op["op"] == "Stop running proxy (if any)"
        )
        combined = f"{unroute_detail}\n{stop_detail}"
    else:
        combined = out

    assert bak.name in combined
    assert "permissions.defaultMode" in combined
    assert "TOKENPAK_INSTALLED_CLAUDE_MODE" in combined
    assert "tokenpak permissions reset" in combined
    assert "remove ANTHROPIC_BASE_URL and TokenPak env keys" not in combined
