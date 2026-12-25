# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 19 blocker regressions (R19-B1 through R19-B7)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.cli.test_harness_cli_integration import _DemoHarnessAdapter
from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tokenpak._cli_core import build_parser
from tokenpak.cli.commands import install, integrate, permissions, setup, uninstall
from tokenpak.core.harness import HarnessRegistry, HarnessTrustStore, revert_adapter_state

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
# 1. Codex R19-B1: Upgrading R12 history (R18-B1 + current setup, OR + Claude
#    standard + revert) must NOT let openai_only=True miss pre-R13 temp U2.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("upgrade_path", ["current_setup", "standard_then_revert"])
def test_r19_b1_upgraded_r12_history_still_rejects_temp_openai_gateway(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upgrade_path: str,
) -> None:
    """Exact Codex R19-B1 reproduction across both upgrade paths."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # 1. R12 setup (no TOKENPAK_INSTALLED_OPENAI_ROUTE).
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)

    # 2. Select temporary OpenAI gateway U2 AND remove its ownership key.
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Integrate Claude with tier `auto`.
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 4. Restore managed OpenAI URL and ownership key.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 5. Upgrade via current setup (same endpoints) OR Claude standard + revert.
    if upgrade_path == "current_setup":
        setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    else:
        assert integrate._apply_claude_code(PROXY_2, tier="standard").ok is True
        assert integrate._revert_integration(_claude_integration()).ok is True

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
# 2. Codex R19-B2: Unverified R13 stamp-only OpenAI receipt encountered via
#    Claude traversal (live TOKENPAK_INSTALLED_OPENAI_ROUTE removed) MUST fail closed.
# ---------------------------------------------------------------------------


def test_r19_b2_unverified_r13_openai_receipt_rejected_through_claude_traversal(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R19-B2 4-step reproduction."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Create genuine R13 dual-channel stamp-only receipts.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    orig_stamp = install._openai_route_stamp(live)
    assert orig_stamp is not None and orig_stamp != "0"
    live["env"][install._INSTALLED_MODE_KEY] = f"route:{orig_stamp}"
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{orig_stamp}"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 2. Apply current Claude `auto` integration.
    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True

    # 3. Remove ONLY live TOKENPAK_INSTALLED_OPENAI_ROUTE (forces Claude traversal).
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Modify original backup's OpenAI gateway and hard-uninstall.
    orig_bak = settings.with_name(f"settings.json.bak.{orig_stamp}")
    orig_bak.write_text(
        json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
        encoding="utf-8",
    )

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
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
# 3. Codex R19-B3: Earlier managed OpenAI snapshot latches openai_ever_managed=True
#    so a later marker-free absent snapshot CANNOT discard a conflicting temp U2.
# ---------------------------------------------------------------------------


def test_r19_b3_marker_free_absent_hop_cannot_discard_earlier_managed_openai_conflict(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R19-B3 reproduction: dual setup -> strict -> temp U2 clearing OpenAI markers -> auto -> delete U2 -> dual setup x2."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # 1. Configure both channels, integrate Claude `strict` (backup proves OpenAI managed).
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    assert integrate._apply_claude_code(PROXY_2, tier="strict").ok is True

    # 2. Select temporary OpenAI gateway U2 while clearing BOTH OpenAI markers.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Integrate Claude `auto` (backup captures U2 without OpenAI markers).
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # 4. Delete U2 and rerun dual setup twice.
    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
    settings.write_text(json.dumps(live), encoding="utf-8")
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)

    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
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
# 4. Codex R19-B4: Shared backup mutating DURING pre-retirement backup creation
#    OR AFTER staging right before `before_replace` MUST abort revert atomically.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutation_window", ["during_pre_retirement_backup", "before_replace"])
def test_r19_b4_shared_backup_mutation_in_late_commit_windows_aborts_revert(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, mutation_window: str
) -> None:
    """Exact Codex R19-B4 reproduction across BOTH late mutation windows."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    live = json.loads(settings.read_bytes())
    shared_stamp = install._mode_record(live)[2]
    shared_bak = settings.with_name(f"settings.json.bak.{shared_stamp}")
    shared_hash = hashlib.sha256(shared_bak.read_bytes()).hexdigest()
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{shared_stamp}:{shared_hash}"
    if mutation_window == "during_pre_retirement_backup":
        # Force Branch A (which creates a pre-retirement backup before atomic write).
        live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    mutated = False
    if mutation_window == "during_pre_retirement_backup":
        real_backup = install._backup_settings

        def mutate_during_backup(*args, **kwargs):
            nonlocal mutated
            bak = real_backup(*args, **kwargs)
            mutated = True
            shared_bak.write_text(
                json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
                encoding="utf-8",
            )
            return bak

        monkeypatch.setattr(install, "_backup_settings", mutate_during_backup)
    else:
        real_atomic_replacement = install._atomic_replacement

        from contextlib import contextmanager

        @contextmanager
        def mutate_after_staging(path, *, before_replace=None):
            nonlocal mutated

            def wrapped_before_replace():
                nonlocal mutated
                if path == settings and not mutated:
                    mutated = True
                    shared_bak.write_text(
                        json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
                        encoding="utf-8",
                    )
                if before_replace is not None:
                    before_replace()

            with real_atomic_replacement(path, before_replace=wrapped_before_replace) as tmp:
                yield tmp

        monkeypatch.setattr(install, "_atomic_replacement", mutate_after_staging)

    before = settings.read_bytes()
    baks_before = sorted(p.name for p in settings.parent.glob("settings.json.bak.*"))
    res = integrate._revert_integration(_claude_integration())
    assert mutated is True
    assert res.ok is False
    assert settings.read_bytes() == before
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak.*")) == baks_before


# ---------------------------------------------------------------------------
# 5. Codex R19-B5: Real preserved harness entry MUST NOT mask a Claude
#    preflight failure (exit 1, errors >= 1 on BOTH soft and hard uninstall).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hard", [False, True])
def test_r19_b5_preserved_harness_does_not_mask_claude_preflight_failure(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hard: bool,
) -> None:
    """Exact Codex R19-B5 reproduction: real preserved harness + corrupt pinned Claude backup."""
    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir(parents=True, exist_ok=True)
    client_file = tmp_path / "harness_client" / "config.json"

    # 1. Apply a real harness adapter, edit the client file, and revert to create a preserved entry.
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="r19-harness", target_file=client_file))
    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "r19-harness",
                        "--default",
                        "on",
                        "--proxy-url",
                        PROXY_1,
                        "--json",
                    ]
                )
            )
            == 0
        )
    # User edits client file so adapter revert preserves it.
    client_file.write_text(json.dumps({"base_url": PROXY_1, "user_edit": True}), encoding="utf-8")
    manifest_dir = tpk_home / "companion" / "harnesses" / "applied"
    rev = revert_adapter_state("r19-harness", manifest_dir=manifest_dir)
    assert any(o.status == "preserved" for o in rev.outcomes)
    client_bytes_before = client_file.read_bytes()

    # 2. Configure Claude and corrupt its pinned backup.
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)
    stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert stamp is not None and stamp != "0"
    settings.with_name(f"settings.json.bak.{stamp}").write_bytes(b"{corrupt")

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    settings_before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=not hard, hard=hard, yes=hard, output_json=True)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert payload["errors"] >= 1
    assert settings.read_bytes() == settings_before
    assert client_file.read_bytes() == client_bytes_before
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 6. Codex R19-B6: R12 unified history — Claude-only -> user adds U1 ->
#    permissions auto -> user deletes U1 -> first R12 OpenAI setup -> uninstall
#    MUST succeed cleanly (exit 0).
# ---------------------------------------------------------------------------


def test_r19_b6_r12_unified_pre_openai_user_gateway_deleted_before_first_setup_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R19-B6 reproduction using R12 unified (no OPENAI_ROUTE) markers."""
    settings = isolated / ".claude" / "settings.json"

    # 1. R12 Claude-only setup (`route:0`, no OPENAI_ROUTE).
    setup.configure_claude_code(proxy_url=PROXY_1)

    # 2. User adds their own unowned OpenAI gateway U1, then applies permissions `auto`.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U1
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("auto").ok is True

    # 3. User deletes U1 before first OpenAI setup.
    live = json.loads(settings.read_bytes())
    del live["env"]["OPENAI_BASE_URL"]
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. R12 first OpenAI setup (writes OPENAI_BASE_URL + INSTALLED_OPENAI, no OPENAI_ROUTE).
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in final_doc.get("env", {})
    assert "OPENAI_BASE_URL" not in final_doc.get("env", {})


# ---------------------------------------------------------------------------
# 7. Codex R19-B7: Obsolete malformed Claude/OpenAI receipts strictly older
#    than an authoritative empty `{}` cycle boundary must NOT block uninstall.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malformed_key",
    [install._INSTALLED_MODE_KEY, install._INSTALLED_OPENAI_ROUTE_KEY],
)
def test_r19_b7_empty_cycle_boundary_stops_obsolete_malformed_receipt_validation(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, malformed_key: str
) -> None:
    """Exact Codex R19-B7 reproduction: older-cycle backup has malformed Claude/OpenAI marker."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # Obsolete older-cycle backup containing a malformed provenance marker.
    old_bak = settings.with_name("settings.json.bak.1000")
    old_bak.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": U1, malformed_key: "route:notadigit"}}),
        encoding="utf-8",
    )

    # New cycle starts from absent settings.json -> authoritative empty `{}` snapshot.
    seed_legacy_claude_route("install", PROXY_1)
    empty_bak = install._latest_settings_backup()
    assert empty_bak is not None and json.loads(empty_bak.read_bytes()) == {}

    # Modern upgrade pins pre-stamp routed backup (triggering fallback past min_stamp).
    install.configure_settings(proxy_url=PROXY_2)

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in final_doc.get("env", {})
