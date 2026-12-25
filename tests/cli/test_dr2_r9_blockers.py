# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 9 regression tests for Codex R9-B1..R9-B4 and R9-N1."""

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
# 1. Codex R9-B1: retiring a 5-field marker via permissions set/reset MUST NOT
#    hide earlier same-provenance 5-field snapshots carrying U2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_proxy", [PROXY_2, PROXY_1])
@pytest.mark.parametrize("retire_op", ["permissions_set", "permissions_reset"])
def test_r9_b1_retiring_five_field_marker_still_detects_ambiguous_u2_snapshot(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy_proxy: str,
    retire_op: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "plan"}}),
        encoding="utf-8",
    )

    # 1. Integrate proxy A with --tier strict -> creates 5-field marker.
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
    assert install._mode_evidence(json.loads(settings.read_bytes())) is not None

    # 2. User manually selects gateway U2.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-retired.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Older 98f76fcc installer runs with legacy_proxy, preserving 5-field marker.
    seed_legacy_claude_route("install", legacy_proxy)
    u2_bak = install._latest_settings_backup()
    assert u2_bak is not None

    # 4. permissions set auto or permissions reset converts 5-field marker -> route:<stamp>.
    if retire_op == "permissions_set":
        assert permissions.apply_claude_tier("auto").ok is True
    else:
        assert permissions.reset_claude_tier().ok is True
    assert install._route_stamp(json.loads(settings.read_bytes())) is not None

    # 5. Uninstall MUST fail closed (never silently discard U2).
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


# ---------------------------------------------------------------------------
# 2. Codex R9-B2: paired bit-for-bit identical histories (legacy reapply A vs
#    temp U2 + permissions auto + restore pre-B backup) MUST BOTH fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "history",
    ["legacy_reapply_a", "temp_gw_auto_then_restore_pre_b"],
)
def test_r9_b2_paired_indistinguishable_histories_both_fail_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # Shared prefix: modern install A -> legacy install B -> manual U2.
    install.configure_settings(proxy_url=PROXY_1)
    seed_legacy_claude_route("install", PROXY_2)
    pre_b_bak = install._latest_settings_backup()
    assert pre_b_bak is not None
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-paired.invalid"
    settings.write_text(json.dumps(live), encoding="utf-8")

    if history == "legacy_reapply_a":
        seed_legacy_claude_route("install", PROXY_1)
        u2_bak = install._latest_settings_backup()
    else:
        res = permissions.apply_claude_tier("auto")
        assert res.ok is True and res.backup_path is not None
        u2_bak = Path(res.backup_path)
        settings.write_bytes(pre_b_bak.read_bytes())

    assert u2_bak is not None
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


# ---------------------------------------------------------------------------
# 3. Codex R9-B3: os.listdir PermissionError, plan-to-apply backup disappearance,
#    and empty-check_keys interval validation
# ---------------------------------------------------------------------------


def test_r9_b3_listdir_permission_error_fails_closed_on_hard_uninstall(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)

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

    real_listdir = uninstall.os.listdir

    def deny_claude_dir(path):
        if Path(path) == settings.parent:
            raise PermissionError("simulated EACCES on ~/.claude")
        return real_listdir(path)

    monkeypatch.setattr(uninstall.os, "listdir", deny_claude_dir)

    before = settings.read_bytes()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


@pytest.mark.parametrize("bak_kind", ["routed_permissions_bak", "ambiguous_u2_bak", "corrupt_bak"])
def test_r9_b3_interval_backup_removed_between_plan_and_exec_fails_closed(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bak_kind: str,
) -> None:
    """Deleting ANY previously observed interval backup between plan and exec must fail closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)
    stamp = install._routing_backup_stamp(json.loads(settings.read_bytes()))
    assert stamp is not None and stamp != "0"

    if bak_kind == "routed_permissions_bak":
        tier_res = permissions.apply_claude_tier("auto")
        assert tier_res.ok is True and tier_res.backup_path is not None
        interval_bak = Path(tier_res.backup_path)
    elif bak_kind == "ambiguous_u2_bak":
        live = json.loads(settings.read_bytes())
        live["env"]["ANTHROPIC_BASE_URL"] = "https://u2-vanishing.invalid"
        settings.write_text(json.dumps(live), encoding="utf-8")
        seed_legacy_claude_route("install", PROXY_2)
        interval_bak = install._latest_settings_backup()
        assert interval_bak is not None
    else:
        interval_bak = settings.with_name(f"settings.json.bak.{int(stamp) + 1}")
        interval_bak.write_bytes(b"{corrupt")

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

    # Delete interval_bak RIGHT AFTER _build_plan() completes and BEFORE _unroute_settings() runs!
    real_build_plan = uninstall._build_plan

    def build_plan_then_unlink(*args, **kwargs):
        res = real_build_plan(*args, **kwargs)
        if interval_bak.exists():
            interval_bak.unlink()
        return res

    monkeypatch.setattr(uninstall, "_build_plan", build_plan_then_unlink)

    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc == 1
    assert settings.read_bytes() == before
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert interval_bak.name in receipt["operations"][0]["detail"]


def test_r9_b3_empty_check_keys_still_validates_corrupt_interval_backup(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Surviving mode/route marker with empty routing keys must still validate active intervals."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8"
    )
    # Corrupt backup inside active interval (ts > 1000).
    settings.with_name("settings.json.bak.1001").write_bytes(b"{corrupt")
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://user-owned.invalid",
                    install._INSTALLED_MODE_KEY: "route:1000",
                }
            }
        ),
        encoding="utf-8",
    )

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    assert uninstall._routing_keys(json.loads(before)["env"]) == []
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before


# ---------------------------------------------------------------------------
# 4. Codex R9-B4: adding OpenAI routing after a permissions tier MUST NOT
#    break ordinary Claude uninstall
# ---------------------------------------------------------------------------


def test_r9_b4_adding_openai_routing_after_permissions_tier_uninstalls_cleanly(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exact 4-step Codex R9-B4 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Install Claude routing.
    install.configure_settings(proxy_url=PROXY_1)
    # 2. Apply a permissions tier while the proxy is active (Claude-only backup).
    assert permissions.apply_claude_tier("auto").ok is True
    # 3. Run setup with OpenAI detected, acquiring OpenAI routing ownership.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1)
    routed = json.loads(settings.read_bytes())
    assert routed["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert routed["env"]["OPENAI_BASE_URL"] == setup.OPENAI_PROXY_URL
    assert routed["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] == setup.OPENAI_PROXY_URL

    # 4. Uninstall MUST succeed cleanly and remove both Claude and OpenAI routing.
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "done"
    restored = json.loads(settings.read_bytes())
    assert restored == {
        "env": {"KEEP": "yes"},
        "permissions": {"defaultMode": "bypassPermissions"},
    }
    # Repeat uninstall is an idempotent no-op.
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "noop"


# ---------------------------------------------------------------------------
# 5. Codex R9-N1: scoped reset guidance discloses clearing BOTH clients'
#    launcher defaults while limiting persistent tier reset to Claude Code
# ---------------------------------------------------------------------------


def test_r9_n1_guidance_discloses_scoped_reset_clears_both_clients_launcher_defaults(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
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
        assert "edit `permissions.defaultMode` directly" in text
        assert "--client claude-code" in text
        assert "launcher defaults for both Claude Code and Codex" in text
