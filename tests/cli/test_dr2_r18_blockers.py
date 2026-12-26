# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 18 blocker regressions (R18-B1 through R18-B8)."""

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
from tokenpak.core.harness import HarnessRegistry, HarnessTrustStore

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
# 1. Codex R18-B1: Direct uninstall (no revert) after R12 setup + temp OpenAI
#    U2 with ownership key removed + Claude auto + restore OpenAI MUST fail closed.
# ---------------------------------------------------------------------------


def test_r18_b1_direct_uninstall_rejects_unreceipted_temp_openai_gateway(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B1 5-step reproduction (R12 setup, direct hard-uninstall)."""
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

    # 5. Hard-uninstall WITHOUT reverting Claude first -> MUST fail closed!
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
# 2. Codex R18-B2: Uninstall MUST reject unverifiable genuine R13 stamp-only
#    OpenAI receipts (matching R17-B3 enforcement on revert).
# ---------------------------------------------------------------------------


def test_r18_b2_uninstall_rejects_unverifiable_r13_stamp_only_openai_backup(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B2 reproduction: genuine R13 dual-channel stamp-only setup -> modify backup -> hard uninstall."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # Genuine R13 setup writes stamp-only receipts on BOTH channels (no digests).
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    orig_stamp = install._openai_route_stamp(live)
    assert orig_stamp is not None and orig_stamp != "0"
    live["env"][install._INSTALLED_MODE_KEY] = f"route:{orig_stamp}"
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{orig_stamp}"
    settings.write_text(json.dumps(live), encoding="utf-8")

    # Modify the original backup.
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
# 3. Codex R18-B3: Applied harness teardown MUST NOT execute when Claude
#    recovery preflight already failed (plan_error).
# ---------------------------------------------------------------------------


def test_r18_b3_harness_teardown_skipped_when_claude_recovery_preflight_fails(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B3 reproduction: real applied harness + corrupt pinned Claude backup -> soft uninstall."""
    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir(parents=True, exist_ok=True)
    created_client = tmp_path / "harness_client" / "config.json"

    # 1. Apply a real harness adapter via CLI (`integrate --default on`).
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="r18-harness", target_file=created_client))
    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_apply = integrate.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "r18-harness",
                    "--default",
                    "on",
                    "--proxy-url",
                    PROXY_1,
                    "--json",
                ]
            )
        )
    assert rc_apply == 0
    assert created_client.is_file()
    harness_manifest = tpk_home / "companion" / "harnesses" / "applied" / "r18-harness.json"
    assert harness_manifest.is_file()
    client_bytes_before = created_client.read_bytes()
    manifest_bytes_before = harness_manifest.read_bytes()

    # 2. Configure Claude and corrupt its pinned backup so planning records plan_error.
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_1)
    stamp = install._route_stamp(json.loads(settings.read_bytes()))
    assert stamp is not None and stamp != "0"
    pinned_bak = settings.with_name(f"settings.json.bak.{stamp}")
    pinned_bak.write_bytes(b"{corrupt")

    # 3. Soft uninstall MUST fail closed (exit 1) and leave harness file + manifest 100% untouched!
    codex_calls, stop_calls, check_calls, pkg_calls, _cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    settings_before = settings.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert settings.read_bytes() == settings_before
    assert created_client.is_file()
    assert created_client.read_bytes() == client_bytes_before
    assert harness_manifest.is_file()
    assert harness_manifest.read_bytes() == manifest_bytes_before
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []


# ---------------------------------------------------------------------------
# 4. Codex R18-B4: Shared backup digest verification MUST re-read fresh bytes
#    from disk (never trusting stale initial backup_bytes) for 3-field & 5-field
#    OpenAI receipts.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("receipt_kind", ["three_field", "five_field"])
def test_r18_b4_shared_backup_mutation_after_initial_read_blocks_revert(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, receipt_kind: str
) -> None:
    """Exact Codex R18-B4 reproduction: mutate shared backup immediately after its first read."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    first_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
    assert first_stamp is not None and first_stamp != "0"
    first_bak = settings.with_name(f"settings.json.bak.{first_stamp}")
    first_hash = hashlib.sha256(first_bak.read_bytes()).hexdigest()

    if receipt_kind == "five_field":
        setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_2)
        shared_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
        assert shared_stamp is not None and shared_stamp != first_stamp
        shared_bak = settings.with_name(f"settings.json.bak.{shared_stamp}")
        shared_hash = hashlib.sha256(shared_bak.read_bytes()).hexdigest()
        live = json.loads(settings.read_bytes())
        live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = (
            f"route:{shared_stamp}:{shared_hash}:{first_stamp}:{first_hash}"
        )
        settings.write_text(json.dumps(live), encoding="utf-8")
    else:
        shared_stamp = first_stamp
        shared_bak = first_bak

    # Mutate shared_bak immediately AFTER its very first read_bytes() during revert.
    real_read_bytes = Path.read_bytes
    mutated = False

    def mutate_after_first_read(self: Path) -> bytes:
        nonlocal mutated
        data = real_read_bytes(self)
        if self == shared_bak and not mutated:
            mutated = True
            self.write_text(
                json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
                encoding="utf-8",
            )
        return data

    monkeypatch.setattr(Path, "read_bytes", mutate_after_first_read)

    before = settings.read_bytes()
    res = integrate._revert_integration(_claude_integration())
    assert mutated is True
    assert res.ok is False
    assert settings.read_bytes() == before


# ---------------------------------------------------------------------------
# 5. Codex R18-B5: Default 8766 Claude proxy (which omits TOKENPAK_INSTALLED_BASE_URL)
#    MUST catch conflicting temporary Anthropic gateway in interval history.
# ---------------------------------------------------------------------------


def test_r18_b5_default_8766_claude_proxy_catches_conflicting_interval_history(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B5 reproduction: default 8766 setup -> temp Anthropic -> auto -> delete URL -> rerun setup -> hard uninstall."""
    settings = isolated / ".claude" / "settings.json"

    setup.configure_claude_code(proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    assert install._INSTALLED_BASE_URL_KEY not in live["env"]

    # Temporary Anthropic gateway + permissions tier auto.
    live["env"]["ANTHROPIC_BASE_URL"] = U2
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("auto").ok is True

    # Delete Anthropic URL and rerun default 8766 setup.
    live = json.loads(settings.read_bytes())
    live["env"].pop("ANTHROPIC_BASE_URL", None)
    settings.write_text(json.dumps(live), encoding="utf-8")
    setup.configure_claude_code(proxy_url=PROXY_1)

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
# 6. Codex R18-B6: User-owned OpenAI gateway deleted BEFORE first OpenAI setup
#    must NOT block uninstall after a later endpoint deletion + rerun setup.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("claude_installs_before_openai", [1, 2])
def test_r18_b6_pre_openai_deleted_user_gateway_does_not_block_reconfigured_uninstall(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    claude_installs_before_openai: int,
) -> None:
    """Exact Codex R18-B6 reproduction (1 or 2 Claude-only installs before first OpenAI setup)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"OPENAI_BASE_URL": U1, "KEEP": "yes"}}),
        encoding="utf-8",
    )

    install.configure_settings(proxy_url=PROXY_1)
    if claude_installs_before_openai == 2:
        install.configure_settings(proxy_url=PROXY_2)

    # User deletes their own unowned OpenAI gateway BEFORE first OpenAI setup.
    live = json.loads(settings.read_bytes())
    del live["env"]["OPENAI_BASE_URL"]
    settings.write_text(json.dumps(live), encoding="utf-8")

    # First OpenAI setup.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)

    # Later clean endpoint deletion + rerun OpenAI setup.
    live = json.loads(settings.read_bytes())
    del live["env"]["OPENAI_BASE_URL"]
    settings.write_text(json.dumps(live), encoding="utf-8")
    setup.configure_claude_code(proxy_url=PROXY_1, openai_proxy_url=PROXY_1)

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in final_doc["env"]
    assert "OPENAI_BASE_URL" not in final_doc["env"]
    assert final_doc["env"]["KEEP"] == "yes"


# ---------------------------------------------------------------------------
# 7. Codex R18-B7: Legacy empty snapshot marking a new install cycle MUST
#    terminate prior gateway history cleanly.
# ---------------------------------------------------------------------------


def test_r18_b7_legacy_empty_snapshot_terminates_prior_gateway_cycle(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B7 reproduction: old cycle gateway -> legacy empty {} snapshot -> new cycle -> uninstall."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # Old cycle backup strictly predating the new cycle.
    old_bak = settings.with_name("settings.json.bak.1000")
    old_bak.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}), encoding="utf-8")

    # New cycle starts from absent settings.json: legacy installer records empty {} snapshot.
    seed_legacy_claude_route("install", PROXY_1)
    empty_bak = install._latest_settings_backup()
    assert empty_bak is not None and json.loads(empty_bak.read_bytes()) == {}

    # Modern upgrade pins the pre-stamp routed backup (triggering fallback past min_stamp).
    install.configure_settings(proxy_url=PROXY_2)

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert "ANTHROPIC_BASE_URL" not in final_doc.get("env", {})


# ---------------------------------------------------------------------------
# 8. Codex R18-B8: Legitimate legacy Anthropic gateway MUST NOT be rejected
#    solely because its fallback snapshot contains managed OpenAI routing.
# ---------------------------------------------------------------------------


def test_r18_b8_legitimate_legacy_anthropic_gateway_not_tainted_by_managed_openai(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R18-B8 reproduction: legacy Anthropic gateway in fallback alongside managed OpenAI."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # Start with legitimate user Anthropic gateway U1 AND managed OpenAI routing.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": U1,
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )
    # Legacy installer captures that snapshot in fallback, then modern installer upgrades Claude.
    seed_legacy_claude_route("install", PROXY_1)
    install.configure_settings(proxy_url=PROXY_2)

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert final_doc["env"]["ANTHROPIC_BASE_URL"] == U1
    assert final_doc["env"]["KEEP"] == "yes"
