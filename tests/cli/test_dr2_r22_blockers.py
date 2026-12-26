# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 22 blocker regressions (R22-B1 through R22-B4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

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
# 1. Codex R22-B1: Shared stamp-only OpenAI receipts MUST be enforced across
#    Claude traversal even when live OpenAI keys are absent.
# ---------------------------------------------------------------------------


def test_r22_b1_claude_traversal_enforces_shared_stamp_only_openai_receipt(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R22-B1 reproduction: 1000(gw) -> 2000(dual stamp-only route:1000) -> live(Claude-only route:2000:h2000)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": U1, "KEEP": "yes"}}),
        encoding="utf-8",
    )

    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_2,
                install._INSTALLED_BASE_URL_KEY: PROXY_2,
                "OPENAI_BASE_URL": PROXY_1,
                install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_MODE_KEY: "route:1000",
                install._INSTALLED_OPENAI_ROUTE_KEY: "route:1000",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")
    bak_2000.write_bytes(bak_2000_bytes)
    h2000 = hashlib.sha256(bak_2000_bytes).hexdigest()

    # Live settings retain ONLY managed Claude routing with valid digest for 2000.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Change the gateway in backup 1000 and uninstall.
    bak_1000.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}),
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
# 2. Codex R22-B2: Fallback handoff MUST NOT cross an authoritative `{}`
#    empty-cycle boundary (both Anthropic & OpenAI, both pure & hybrid).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("channel", ["anthropic", "openai"])
@pytest.mark.parametrize("fallback_kind", ["pure", "hybrid"])
def test_r22_b2_fallback_handoff_respects_empty_cycle_boundary(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
    fallback_kind: str,
) -> None:
    """Exact Codex R22-B2 reproduction across Anthropic/OpenAI and pure/hybrid fallback."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    url_key = "ANTHROPIC_BASE_URL" if channel == "anthropic" else "OPENAI_BASE_URL"
    inst_key = (
        install._INSTALLED_BASE_URL_KEY
        if channel == "anthropic"
        else install._INSTALLED_OPENAI_BASE_URL_KEY
    )
    route_key = (
        install._INSTALLED_MODE_KEY
        if channel == "anthropic"
        else install._INSTALLED_OPENAI_ROUTE_KEY
    )
    proxy = PROXY_2 if channel == "anthropic" else PROXY_1

    # 1000: previous-cycle gateway
    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000_bytes = json.dumps({"env": {url_key: U1}}).encode("utf-8")
    bak_1000.write_bytes(bak_1000_bytes)
    h1000 = hashlib.sha256(bak_1000_bytes).hexdigest()

    # 2000: authoritative empty-cycle boundary
    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")

    # 3000: managed route with a valid receipt pointing across `{}` to 1000
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    url_key: proxy,
                    inst_key: proxy,
                    route_key: f"route:1000:{h1000}",
                }
            }
        ),
        encoding="utf-8",
    )

    if fallback_kind == "pure":
        settings.write_text(
            json.dumps({"env": {url_key: proxy, inst_key: proxy}}),
            encoding="utf-8",
        )
    else:
        bak_4000 = settings.with_name("settings.json.bak.4000")
        bak_4000_bytes = json.dumps({"env": {url_key: proxy, inst_key: proxy}}).encode("utf-8")
        bak_4000.write_bytes(bak_4000_bytes)
        h4000 = hashlib.sha256(bak_4000_bytes).hexdigest()
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        url_key: proxy,
                        inst_key: proxy,
                        route_key: f"route:4000:{h4000}",
                    }
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert U1 not in settings.read_text(encoding="utf-8")
    assert url_key not in final_doc.get("env", {})


def test_r22_b2_wrong_digest_pointing_at_empty_boundary_itself_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt pointing directly AT the `{}` boundary snapshot (2000) still verifies its digest."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")
    wrong_hash = "a" * 64
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:2000:{wrong_hash}",
                }
            }
        ),
        encoding="utf-8",
    )
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                }
            }
        ),
        encoding="utf-8",
    )

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R22-B3: Cross-channel closure MUST transitively follow receipt
#    references of matched interval snapshots (both final-revert conflict
#    AND two-install/two-revert deeper-backup tampering).
# ---------------------------------------------------------------------------


def test_r22_b3_cross_channel_closure_catches_linked_conflict_after_final_revert(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R22-B3 Variant 1: dual setup -> Claude revert -> perm capture -> temp OpenAI -> Claude install -> restore OpenAI receipt -> perm capture -> final Claude revert."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # 1. Dual setup -> save original OpenAI receipt -> Claude revert.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    saved_openai_route = json.loads(settings.read_bytes())["env"][
        install._INSTALLED_OPENAI_ROUTE_KEY
    ]
    assert integrate._revert_integration(_claude_integration()).ok is True

    # 2. Permissions capture (`auto`) -> replace OpenAI with temporary gateway U2.
    assert permissions.apply_claude_tier("auto").ok is True
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Claude installation (captures U2 in a Claude-pinned backup!).
    install.configure_settings(proxy_url=PROXY_2)

    # 4. Restore managed OpenAI endpoint & original OpenAI receipt -> permissions capture (`strict`).
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = saved_openai_route
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True

    # 5. Final Claude revert!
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


def test_r22_b3_cross_channel_closure_catches_tampered_deeper_referenced_backup_after_two_reverts(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R22-B3 Variant 2: two Claude installs and two reverts with deeper referenced backup modified."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # 1. Dual setup -> save OpenAI receipt -> revert Claude.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    saved_openai_route = json.loads(settings.read_bytes())["env"][
        install._INSTALLED_OPENAI_ROUTE_KEY
    ]
    assert integrate._revert_integration(_claude_integration()).ok is True

    # 2. Permissions capture -> remove OpenAI markers temporarily -> two Claude installs!
    assert permissions.apply_claude_tier("auto").ok is True
    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # First Claude install creates deeper_bak (referenced by second Claude install's backup).
    install.configure_settings(proxy_url=PROXY_1)
    deeper_bak = install._latest_settings_backup()
    assert deeper_bak is not None

    # Second Claude install creates mid_bak pointing to deeper_bak.
    install.configure_settings(proxy_url=PROXY_2)

    # 3. Restore original OpenAI receipt -> permissions capture (linking to mid_bak!) -> TWO Claude reverts!
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = saved_openai_route
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("strict").ok is True

    assert integrate._revert_integration(_claude_integration()).ok is True
    assert integrate._revert_integration(_claude_integration()).ok is True

    # 4. Tamper the deeper referenced backup and hard-uninstall!
    deeper_bak.write_text(
        json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "TAMPERED": "1"}}),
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
# 4. Codex R22-B4: Deep alternating unpinned/pinned fallback chain (505 pairs)
#    MUST succeed iteratively without RecursionError.
# ---------------------------------------------------------------------------


def test_r22_b4_deep_alternating_unpinned_and_pinned_fallback_avoids_recursion_error(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R22-B4 reproduction: 505 alternating pairs of unpinned & digest-bearing pinned backups."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # Base unrouted original settings at timestamp 1000.
    base_bak = settings.with_name("settings.json.bak.1000")
    base_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    base_bak.write_bytes(base_bytes)
    prev_ts = 1000
    prev_hash = hashlib.sha256(base_bytes).hexdigest()

    # Build 505 alternating pairs: (pinned -> prev_ts) then (unpinned routed).
    for i in range(505):
        pinned_ts = prev_ts + 1
        pinned_bak = settings.with_name(f"settings.json.bak.{pinned_ts}")
        pinned_bytes = json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:{prev_ts}:{prev_hash}",
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        pinned_bak.write_bytes(pinned_bytes)

        unpinned_ts = pinned_ts + 1
        unpinned_bak = settings.with_name(f"settings.json.bak.{unpinned_ts}")
        unpinned_bytes = json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        unpinned_bak.write_bytes(unpinned_bytes)
        prev_ts = unpinned_ts
        prev_hash = hashlib.sha256(unpinned_bytes).hexdigest()

    # Live settings pins the final unpinned backup.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:{prev_ts}:{prev_hash}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert final_doc["env"] == {"KEEP": "yes"}
