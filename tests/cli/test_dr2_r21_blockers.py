# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 21 blocker regressions (R21-B1 through R21-B5)."""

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
# 1. Codex R21-B1: Pure-unpinned fallback MUST run chronological gateway
#    validation (R20-B1 WITHOUT the final Claude reinstall).
# ---------------------------------------------------------------------------


def test_r21_b1_pure_unpinned_fallback_runs_chronological_gateway_validation(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R21-B1 reproduction: R20-B1 without final Claude reinstall."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert permissions.apply_claude_tier("auto").ok is True
    assert integrate._revert_integration(_claude_integration()).ok is True
    assert permissions.apply_claude_tier("standard").ok is True

    # Restore managed OpenAI URL + ownership WITHOUT rerunning Claude install.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")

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
# 2. Codex R21-B2: Receipt linkage inside active fallback MUST constrain
#    restoration selection (never restoring an unrelated intervening snapshot).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reinstall_mode", ["setup_rerun", "claude_reinstall", "neither"])
def test_r21_b2_fallback_receipt_linkage_constrains_restoration_selection(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    reinstall_mode: str,
) -> None:
    """Exact Codex R21-B2 reproduction across setup rerun, Claude reinstall, and neither."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Dual setup against existing settings (creates orig_bak with KEEP=yes).
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    orig_stamp = install._openai_route_stamp(json.loads(settings.read_bytes()))
    assert orig_stamp is not None and orig_stamp != "0"

    # 2. Place an unrelated unpinned gateway snapshot strictly BETWEEN orig_bak and perm_bak.
    intervening_ts = int(orig_stamp) + 1
    intervening_bak = settings.with_name(f"settings.json.bak.{intervening_ts}")
    intervening_bak.write_text(
        json.dumps(
            {
                "env": {
                    "OPENAI_BASE_URL": ATTACKER,
                    "ANTHROPIC_BASE_URL": ATTACKER,
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 3. permissions `strict` -> Claude revert -> remove live OpenAI route receipt.
    assert permissions.apply_claude_tier("strict").ok is True
    assert integrate._revert_integration(_claude_integration()).ok is True
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Optional setup rerun / Claude-only reinstall / neither.
    if reinstall_mode == "setup_rerun":
        setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    elif reinstall_mode == "claude_reinstall":
        install.configure_settings(proxy_url=PROXY_2)

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    # 5. Uninstall MUST NEVER restore ATTACKER from the unrelated intervening snapshot!
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 0
    final_doc = json.loads(settings.read_bytes())
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert "OPENAI_BASE_URL" not in final_doc["env"]
    assert "ANTHROPIC_BASE_URL" not in final_doc["env"]
    assert final_doc["env"]["KEEP"] == "yes"


def test_r21_b2_post_pin_unpinned_attacker_snapshot_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpinned gateway snapshot newer than the linked fallback backup MUST fail closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    assert permissions.apply_claude_tier("strict").ok is True
    assert integrate._revert_integration(_claude_integration()).ok is True
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    newest_bak = install._latest_settings_backup()
    assert newest_bak is not None
    post_ts = int(newest_bak.suffix[1:]) + 1
    settings.with_name(f"settings.json.bak.{post_ts}").write_text(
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
# 3. Codex R21-B3: Claude-only fallback MUST verify surviving shared OpenAI
#    digest evidence before trusting the shared backup's Anthropic gateway.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tamper_orig", [True, False])
def test_r21_b3_claude_only_fallback_enforces_surviving_shared_openai_digest(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper_orig: bool
) -> None:
    """Exact Codex R21-B3 reproduction (+ intact control proving valid backup restores U1)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": U1, "KEEP": "yes"}}),
        encoding="utf-8",
    )

    # Seed original backup + dual-channel install with stamp-only Claude receipt
    # AND digest-bearing OpenAI receipt pointing to the same original backup.
    orig_bak = settings.with_name("settings.json.bak.1000")
    orig_bytes = settings.read_bytes()
    orig_bak.write_bytes(orig_bytes)
    orig_hash = hashlib.sha256(orig_bytes).hexdigest()

    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_MODE_KEY: "route:1000",
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{orig_hash}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Capture a permissions snapshot holding both receipts, then remove live OpenAI
    # keys AND live Claude route marker (leaving Claude-only unpinned fallback).
    assert permissions.apply_claude_tier("auto").ok is True
    live = json.loads(settings.read_bytes())
    live["env"].pop("OPENAI_BASE_URL", None)
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    live["env"].pop(install._INSTALLED_MODE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    if tamper_orig:
        # Modify the original backup's Anthropic gateway.
        orig_bak.write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "yes"}}),
            encoding="utf-8",
        )

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    rc = uninstall.run_uninstall(
        hard=tamper_orig, soft=not tamper_orig, yes=tamper_orig, output_json=True
    )
    if tamper_orig:
        assert rc == 1
        assert settings.read_bytes() == before
        assert ATTACKER not in settings.read_text(encoding="utf-8")
        assert codex_calls == []
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
    else:
        assert rc == 0
        final_doc = json.loads(settings.read_bytes())
        assert final_doc["env"]["ANTHROPIC_BASE_URL"] == U1
        assert final_doc["env"]["KEEP"] == "yes"


# ---------------------------------------------------------------------------
# 4. Codex R21-B4: Divergent Claude vs OpenAI channel backup positions MUST NOT
#    conceal a conflicting managed gateway snapshot.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("start_existing", [False, True])
def test_r21_b4_divergent_claude_and_openai_channel_positions_catch_conflict(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_existing: bool,
) -> None:
    """Exact Codex R21-B4 reproduction (absent and existing initial settings)."""
    settings = isolated / ".claude" / "settings.json"
    if start_existing:
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    # 1. Dual setup twice with different OpenAI endpoints.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_2)

    # 2. Revert Claude once (diverges Claude vs OpenAI route stamps!).
    assert integrate._revert_integration(_claude_integration()).ok is True
    saved_openai_route = json.loads(settings.read_bytes())["env"][
        install._INSTALLED_OPENAI_ROUTE_KEY
    ]

    # 3. Temporarily replace OpenAI routing while removing its two markers + permissions `auto`.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")
    assert permissions.apply_claude_tier("auto").ok is True

    # 4. Restore managed OpenAI endpoint and receipts.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_2
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_2
    live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = saved_openai_route
    settings.write_text(json.dumps(live), encoding="utf-8")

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
# 5. Codex R21-B5: Already verified live OpenAI digest MUST be reused across
#    fallback checks (valid digest -> exit 0; missing/modified -> exit 1).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["valid_digest", "missing_digest", "modified_backup"])
def test_r21_b5_verified_live_openai_digest_shared_with_fallback(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Exact Codex R21-B5 table: valid_digest -> 0, missing_digest -> 1, modified_backup -> 1."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    orig_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_1000.write_bytes(orig_bytes)
    h1000 = hashlib.sha256(orig_bytes).hexdigest()

    # Newer backup carrying stamp-only `route:1000` receipts on both channels.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000.write_text(
        json.dumps(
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
        ),
        encoding="utf-8",
    )

    live_openai_route = "route:1000" if case == "missing_digest" else f"route:1000:{h1000}"
    settings.write_text(
        json.dumps(
            {
                "env": {
                    # Unpinned managed Claude route + live OpenAI route receipt.
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: live_openai_route,
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    if case == "modified_backup":
        bak_1000.write_text(
            json.dumps({"env": {"OPENAI_BASE_URL": ATTACKER, "KEEP": "yes"}}),
            encoding="utf-8",
        )

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    if case == "valid_digest":
        assert rc == 0
        final_doc = json.loads(settings.read_bytes())
        assert final_doc["env"] == {"KEEP": "yes"}
    else:
        assert rc == 1
        assert settings.read_bytes() == before
        assert codex_calls == []
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()
